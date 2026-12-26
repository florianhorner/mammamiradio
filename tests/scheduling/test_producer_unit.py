"""Unit tests for the producer pipeline in mammamiradio/scheduling/producer.py."""

from __future__ import annotations

import asyncio
import hashlib
import itertools
import json
import logging
import re
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from mammamiradio.audio.audio_quality import AudioQualityError
from mammamiradio.audio.normalizer import save_track_metadata
from mammamiradio.core.config import RadioEventRule, load_config
from mammamiradio.core.listener_session import ListenerSession, ListenerSessionCueState
from mammamiradio.core.models import (
    AIR_NEXT_PREDECESSOR_EPOCH_KEY,
    LISTENER_REQUEST_HANDOFF_ADMITTED_KEY,
    URGENT_INTERRUPT_PRIORITY_KEY,
    ChaosSubtype,
    DialogueLine,
    GenerationWasteReason,
    HostPersonality,
    InterruptSpec,
    PlaylistSource,
    Segment,
    SegmentLogEntry,
    SegmentType,
    StationState,
    Track,
)
from mammamiradio.home.authorization import HomeAuthorization, HomeAuthorizationMode
from mammamiradio.home.evening_memory import EveningLedger
from mammamiradio.home.ha_enrichment import HomeEvent
from mammamiradio.home.radio_events import RadioEventMatch
from mammamiradio.home.ritual_recipes import (
    RitualEvidencePattern,
    RitualRecipe,
    clear_ritual_recipe_cooldowns,
    match_ritual_recipes,
)
from mammamiradio.hosts.ad_creative import AdBrand, AdPart, AdScript, AdVoice, SonicWorld
from mammamiradio.hosts.memory_extractor import MemoryExtractionCommit
from mammamiradio.hosts.scriptwriter import (
    BanterCommit,
    CompanionshipBanterCommit,
    ListenerRequestCommit,
    _plan_listener_request_block,
)
from mammamiradio.scheduling.handoff import PreparedMusicHandoff
from mammamiradio.scheduling.producer import (
    SHAREWARE_CANNED_LIMIT,
    _apply_radio_event_matches,
    _apply_ritual_recipe_matches,
    _attach_runtime_provider_observations,
    _enqueue_with_egress,
    _home_context_generation_is_current,
    _listener_truth_guard,
    _pick_canned_clip,
    run_producer,
)
from mammamiradio.web.mp3_frames import Mp3HandoffSplit
from tests.home_fixtures import SYNTHETIC_BINDINGS

TOML_PATH = str(Path(__file__).resolve().parents[2] / "radio.toml")
PRODUCER_MODULE = "mammamiradio.scheduling.producer"
SCRIPTWRITER_MODULE = "mammamiradio.hosts.scriptwriter"


@pytest.fixture(autouse=True)
def _mock_quality_gate():
    with patch(f"{PRODUCER_MODULE}.validate_segment_audio", return_value=None):
        yield


@pytest.fixture(autouse=True)
def _mock_download_validation():
    with patch(f"{PRODUCER_MODULE}.validate_download", return_value=(True, "ok")):
        yield


@pytest.fixture(autouse=True)
def _clean_producer_globals():
    """Reset global state that leaks between tests."""
    from mammamiradio.scheduling import producer

    old_runway_floor = producer.RUNWAY_FLOOR_SECONDS
    producer.RUNWAY_FLOOR_SECONDS = 0
    # Unit scenarios default to no ad bank; packaged tests load their own manifest.
    producer._canned_clip_cache["ads"] = []
    yield
    producer._last_music_file = None
    producer._canned_clip_cache.clear()
    producer._known_invalid_packaged_ads.clear()
    producer._recently_played_clips.clear()
    producer.RUNWAY_FLOOR_SECONDS = old_runway_floor


def _make_state() -> StationState:
    return StationState(
        playlist=[
            Track(title="Canzone Uno", artist="Artista", duration_ms=200_000, spotify_id="demo1"),
            Track(title="Canzone Due", artist="Artista", duration_ms=180_000, spotify_id="demo2"),
        ],
        listeners_active=1,  # simulate a live listener so the producer gate passes
        home_authorization=HomeAuthorization.legacy(SYNTHETIC_BINDINGS),
    )


def _make_starter_state() -> StationState:
    from mammamiradio.media.starter import load_starter_tracks, starter_source

    tracks = load_starter_tracks()
    return StationState(
        playlist=tracks,
        playlist_source=starter_source(len(tracks)),
        listeners_active=1,
        home_authorization=HomeAuthorization.legacy(SYNTHETIC_BINDINGS),
    )


def _make_config():
    config = load_config(TOML_PATH)
    # Producer unit tests exercise Normal Mode unless a test opts into a
    # special mode explicitly.  Keep them deterministic when another test or
    # the invoking environment leaves the persisted festival flag enabled.
    config.party_mode = None
    # Most producer-unit scenarios exercise the live generation pipeline. Tests
    # for the no-key branch clear this explicitly through _ad_capable_config.
    config.anthropic_api_key = "test-key"
    config.pacing.lookahead_segments = 1
    config.homeassistant.enabled = False
    config.tmp_dir = Path("/tmp/mammamiradio_test")
    return config


def test_segment_carries_only_provider_observations_created_during_its_render():
    state = _make_state()
    state.observe_runtime_provider(
        "script_provider",
        current_provider="anthropic",
        primary_provider="anthropic",
        fallback_active=False,
        reason="Anthropic active",
    )
    scope = state.bind_runtime_provider_observation_scope("banter-render")
    try:
        state.observe_runtime_provider(
            "script_provider",
            current_provider="openai",
            primary_provider="anthropic",
            fallback_active=True,
            reason="anthropic_exception",
        )
        state.observe_runtime_provider(
            "tts:openai",
            current_provider="edge",
            primary_provider="openai",
            fallback_active=True,
            reason="missing_credentials",
        )
        state.observe_runtime_provider(
            "tts_provider",
            current_provider="edge",
            primary_provider="mixed_tts",
            fallback_active=True,
            reason="Cloud TTS unavailable",
        )
    finally:
        state.reset_runtime_provider_observation_scope(scope)
    segment = Segment(
        type=SegmentType.BANTER,
        path=Path("/tmp/provider-carry.mp3"),
        metadata={"title": "Rendered banter"},
    )

    _attach_runtime_provider_observations(segment, state, "banter-render")

    assert set(segment.runtime_provider_observations) == {
        "script_provider",
        "tts:openai",
        "tts_provider",
    }
    assert segment.runtime_provider_observations["script_provider"].current_provider == "openai"
    assert segment.runtime_provider_observations["tts_provider"].current_provider == "edge"
    assert segment.runtime_provider_observations["tts:openai"].current_provider == "edge"

    state.on_stream_segment_selected(segment)
    assert state.on_stream_segment_audible(segment) is True
    assert state.runtime_provider_state["tts_provider"]["last_audible_provider"] == "edge"
    assert state.runtime_provider_state["tts:openai"]["last_audible_provider"] == "edge"
    assert {event.provider_class for event in state.runtime_events} == {
        "script_provider",
        "tts:openai",
        "tts_provider",
    }


@pytest.mark.asyncio
async def test_background_provider_observation_during_music_render_is_not_attached(tmp_path):
    state = _make_state()
    state.playlist[0].youtube_id = "yt_demo1"
    state.playlist[1].youtube_id = "yt_demo2"
    config = _make_config()
    config.tmp_dir = tmp_path
    config.cache_dir = tmp_path
    queue: asyncio.Queue[Segment] = asyncio.Queue(maxsize=8)
    music_render_started = asyncio.Event()
    background_observed = asyncio.Event()
    source_audio = tmp_path / "source.mp3"
    source_audio.write_bytes(b"\x00" * 2048)

    async def _background_memory_observation() -> None:
        await music_render_started.wait()
        state.observe_runtime_provider(
            "script_provider",
            current_provider="openai",
            primary_provider="anthropic",
            fallback_active=True,
            reason="background_memory_extract",
        )
        background_observed.set()

    async def _download_during_background_observation(*_args, **_kwargs) -> Path:
        music_render_started.set()
        await background_observed.wait()
        return source_audio

    def _normalize_source(_src: Path, dst: Path, *_args, **_kwargs) -> None:
        dst.write_bytes(source_audio.read_bytes())

    # The task is born outside the render scope, as memory extraction and other
    # unrelated observers are in production. Context ownership must therefore
    # stay blank even when it completes while a music render is active.
    background = asyncio.create_task(_background_memory_observation())
    with (
        patch(f"{PRODUCER_MODULE}.next_segment_type", return_value=SegmentType.MUSIC),
        patch(
            f"{PRODUCER_MODULE}.download_track",
            new_callable=AsyncMock,
            side_effect=_download_during_background_observation,
        ),
        patch(f"{PRODUCER_MODULE}.normalize", side_effect=_normalize_source),
        patch(f"{PRODUCER_MODULE}.fetch_home_context", new_callable=AsyncMock),
        patch(f"{PRODUCER_MODULE}._probe_segment_duration", return_value=200.0),
    ):
        await _run_until_queued(queue, state, config)
        await background

    segment = queue.get_nowait()

    assert state.runtime_provider_state["script_provider"]["current_reason"] == "background_memory_extract"
    assert segment.runtime_provider_observations == {}


def test_recovery_segment_does_not_inherit_failed_render_provider_observations():
    state = _make_state()
    scope = state.bind_runtime_provider_observation_scope("failed-render")
    try:
        state.observe_runtime_provider(
            "script_provider",
            current_provider="openai",
            primary_provider="anthropic",
            fallback_active=True,
            reason="anthropic_exception",
        )
    finally:
        state.reset_runtime_provider_observation_scope(scope)
    segment = Segment(
        type=SegmentType.BANTER,
        path=Path("/tmp/provider-recovery.mp3"),
        metadata={"title": "Recovery", "rescue": True},
    )

    _attach_runtime_provider_observations(segment, state, "failed-render")

    assert segment.runtime_provider_observations == {}
    assert state.take_runtime_provider_observations("failed-render") == {}


def test_canned_fallback_does_not_claim_a_failed_tts_observation():
    state = _make_state()
    scope = state.bind_runtime_provider_observation_scope("failed-canned-render")
    try:
        state.observe_runtime_provider(
            "tts_provider",
            current_provider="edge",
            primary_provider="openai",
            fallback_active=True,
            reason="provider_error",
        )
    finally:
        state.reset_runtime_provider_observation_scope(scope)
    segment = Segment(
        type=SegmentType.BANTER,
        path=Path("/tmp/canned-fallback.mp3"),
        metadata={"title": "Canned fallback", "canned": True},
    )

    _attach_runtime_provider_observations(segment, state, "failed-canned-render")

    assert segment.runtime_provider_observations == {}
    assert state.take_runtime_provider_observations("failed-canned-render") == {}


def _manifest_recovery_clip(root: Path, name: str, payload: bytes, *, kind: str = "speech") -> Path:
    """Create one content-addressed speech or tone recovery fixture."""

    recovery = root / "recovery"
    recovery.mkdir(parents=True, exist_ok=True)
    clip = recovery / name
    clip.write_bytes(payload)
    manifest_path = root / "spoken_assets.json"
    assets: list[dict[str, str]] = []
    if manifest_path.is_file():
        existing = json.loads(manifest_path.read_text(encoding="utf-8"))
        if isinstance(existing.get("assets"), list):
            assets = [entry for entry in existing["assets"] if entry.get("path") != f"recovery/{name}"]
    assets.append(
        {
            "path": f"recovery/{name}",
            "sha256": hashlib.sha256(payload).hexdigest(),
            "kind": kind,
            "language": "none" if kind == "tone" else "en",
            "transcript": "" if kind == "tone" else "The station stays on air.",
        }
    )
    manifest_path.write_text(json.dumps({"schema_version": 1, "assets": assets}), encoding="utf-8")
    return clip


def _fake_path(*_args, **_kwargs) -> Path:
    """Return a dummy Path that satisfies type checks."""
    return Path("/tmp/mammamiradio_test/fake.mp3")


@pytest.mark.asyncio
async def test_home_context_generation_gate_rechecks_after_egress_await(tmp_path):
    """A privacy cutover during egress retracts the stale host segment."""
    state = _make_state()
    config = _make_config()
    config.tmp_dir = tmp_path
    config.cache_dir = tmp_path
    config.homeassistant.context_enabled = True
    segment = Segment(
        type=SegmentType.NEWS_FLASH,
        path=tmp_path / "pre-cutover.mp3",
        metadata={"home_context_generation": state.home_context_policy_generation},
        ephemeral=False,
    )
    queue: asyncio.Queue[Segment] = asyncio.Queue(maxsize=1)

    async def _egress_with_privacy_cutover(rendered: Segment, _config) -> Segment:
        await asyncio.sleep(0)
        _config.homeassistant.context_enabled = False
        state.home_context_policy_generation += 1
        return rendered

    def _stale_reason() -> str | None:
        if _home_context_generation_is_current(state, config, segment):
            return None
        return GenerationWasteReason.OPERATOR_PURGE

    with patch(f"{PRODUCER_MODULE}._apply_egress", side_effect=_egress_with_privacy_cutover):
        accepted = await _enqueue_with_egress(
            queue,
            state,
            config,
            segment,
            stale_check=_stale_reason,
        )

    assert not accepted
    assert queue.empty()
    assert state.discard_by_reason[GenerationWasteReason.OPERATOR_PURGE] == 1


async def _run_until_queued(queue: asyncio.Queue, state: StationState, config, timeout: float = 5.0, **producer_kwargs):
    """Run the producer, waiting until at least one segment is queued, then cancel."""
    task = asyncio.create_task(run_producer(queue, state, config, **producer_kwargs))
    try:
        # Poll until at least one segment appears
        deadline = asyncio.get_event_loop().time() + timeout
        while queue.qsize() == 0:
            if asyncio.get_event_loop().time() > deadline:
                raise TimeoutError("Producer did not queue a segment in time")
            await asyncio.sleep(0.05)
    finally:
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass


async def _run_until_queue_depth(
    queue: asyncio.Queue,
    state: StationState,
    config,
    depth: int,
    timeout: float = 5.0,
):
    """Run the producer until the queue reaches at least ``depth`` items, then cancel."""
    task = asyncio.create_task(run_producer(queue, state, config))
    try:
        deadline = asyncio.get_event_loop().time() + timeout
        while queue.qsize() < depth:
            if asyncio.get_event_loop().time() > deadline:
                raise TimeoutError(f"Producer did not reach queue depth {depth} in time")
            await asyncio.sleep(0.05)
    finally:
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass


# ---------------------------------------------------------------------------
# Music segment
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_music_segment_queued():
    """Producer queues a MUSIC segment when next_segment_type returns MUSIC."""
    state = _make_state()
    state.playlist[0].youtube_id = "yt_demo1"
    state.playlist[1].youtube_id = "yt_demo2"
    config = _make_config()
    queue: asyncio.Queue[Segment] = asyncio.Queue(maxsize=8)

    with (
        patch(f"{PRODUCER_MODULE}.next_segment_type", return_value=SegmentType.MUSIC),
        patch(f"{PRODUCER_MODULE}.download_track", new_callable=AsyncMock, return_value=_fake_path()),
        patch(f"{PRODUCER_MODULE}.normalize", side_effect=_fake_path),
        patch(f"{PRODUCER_MODULE}.shutil.copy2"),
        patch(f"{PRODUCER_MODULE}.fetch_home_context", new_callable=AsyncMock),
        patch(f"{PRODUCER_MODULE}._probe_segment_duration", return_value=200.0),
    ):
        await _run_until_queued(queue, state, config)

    assert queue.qsize() >= 1
    seg = queue.get_nowait()
    assert seg.type == SegmentType.MUSIC
    assert "title" in seg.metadata
    assert seg.metadata["youtube_id"] in {"yt_demo1", "yt_demo2"}
    assert seg.duration_sec > 0


@pytest.mark.asyncio
async def test_listener_handoff_music_does_not_inherit_displaced_air_next(tmp_path):
    requested = Track(
        title="Canzone richiesta",
        artist="Artista",
        duration_ms=180_000,
        youtube_id="listener-requested-source",
    )
    later_request = {
        "request_id": "later-request",
        "song_found": True,
        "song_track_obj": requested,
    }
    state = StationState(
        playlist=[requested],
        pending_requests=[later_request],
        listeners_active=1,
        home_authorization=HomeAuthorization.legacy(SYNTHETIC_BINDINGS),
    )
    assert state.arm_listener_request_handoff({"request_id": "admitted-request"}, requested)
    state.pinned_track = requested
    state.force_next = SegmentType.MUSIC
    state.operator_force_pending = SegmentType.BANTER
    config = _make_config()
    config.tmp_dir = tmp_path
    config.cache_dir = tmp_path
    queue: asyncio.Queue[Segment] = asyncio.Queue(maxsize=8)
    source = tmp_path / "source.mp3"
    source.write_bytes(b"audio")
    force_at_music_admission: list[SegmentType | None] = []

    def _normalize(_source, destination, *_args, **_kwargs):
        Path(destination).write_bytes(b"normalized audio")

    def _capture_restart_spool(*_args, **_kwargs):
        force_at_music_admission.append(state.force_next)

    with (
        patch(f"{PRODUCER_MODULE}.download_track", new_callable=AsyncMock, return_value=source),
        patch(f"{PRODUCER_MODULE}.normalize", side_effect=_normalize),
        patch(f"{PRODUCER_MODULE}.fetch_home_context", new_callable=AsyncMock),
        patch(f"{PRODUCER_MODULE}._schedule_restart_handoff_spool", side_effect=_capture_restart_spool),
    ):
        await _run_until_queued(queue, state, config)

    segment = queue.get_nowait()
    assert segment.type is SegmentType.MUSIC
    assert segment.metadata.get("air_next") is not True
    assert segment.metadata.get(LISTENER_REQUEST_HANDOFF_ADMITTED_KEY) is True
    assert state.listener_request_handoff is None
    assert state.operator_force_pending is SegmentType.BANTER
    assert force_at_music_admission == [SegmentType.BANTER]


@pytest.mark.asyncio
async def test_operator_music_air_next_keeps_promised_song_behind_its_dedication(tmp_path):
    requested = Track(
        title="Canzone richiesta",
        artist="Artista",
        duration_ms=180_000,
        youtube_id="listener-requested-air-next",
    )
    state = StationState(
        playlist=[requested],
        listeners_active=1,
        home_authorization=HomeAuthorization.legacy(SYNTHETIC_BINDINGS),
    )
    dedication_queue_id = "listener-dedication"
    assert state.arm_listener_request_handoff(
        {"request_id": "admitted-request"},
        requested,
        dedication_queue_id=dedication_queue_id,
    )
    state.set_pinned_track(requested)
    state.set_force_next(SegmentType.MUSIC)
    state.operator_force_pending = SegmentType.MUSIC
    config = _make_config()
    config.tmp_dir = tmp_path
    config.cache_dir = tmp_path
    config.pacing.lookahead_segments = 2
    queue: asyncio.Queue[Segment] = asyncio.Queue(maxsize=8)
    dedication_path = tmp_path / "dedication.mp3"
    dedication_path.write_bytes(b"dedication")
    dedication = Segment(
        type=SegmentType.BANTER,
        path=dedication_path,
        metadata={"queue_id": dedication_queue_id, "title": "Listener dedication"},
        ephemeral=False,
    )
    queue.put_nowait(dedication)
    state.queued_segments = [{"id": dedication_queue_id, "type": "banter", "label": "Listener dedication"}]
    source = tmp_path / "source.mp3"
    source.write_bytes(b"audio")

    def _normalize(_source, destination, *_args, **_kwargs):
        Path(destination).write_bytes(b"normalized audio")

    with (
        patch(f"{PRODUCER_MODULE}.download_track", new_callable=AsyncMock, return_value=source),
        patch(f"{PRODUCER_MODULE}.normalize", side_effect=_normalize),
        patch(f"{PRODUCER_MODULE}.fetch_home_context", new_callable=AsyncMock),
        patch(f"{PRODUCER_MODULE}._schedule_restart_handoff_spool"),
    ):
        await _run_until_queue_depth(queue, state, config, 2)

    queued = list(queue._queue)
    assert queued[0] is dedication
    promised = queued[1]
    assert promised.type is SegmentType.MUSIC
    assert promised.metadata.get("air_next") is not True
    assert promised.metadata.get(LISTENER_REQUEST_HANDOFF_ADMITTED_KEY) is True
    assert state.listener_request_handoff is None
    assert state.operator_force_pending is None


@pytest.mark.parametrize(
    "natural_type",
    [
        SegmentType.BANTER,
        SegmentType.AD,
        SegmentType.NEWS_FLASH,
        SegmentType.STATION_ID,
        SegmentType.TIME_CHECK,
    ],
)
@pytest.mark.asyncio
async def test_runway_governor_below_floor_airs_music(natural_type, tmp_path):
    """Natural non-music picks wait when the real ready-audio queue is thin."""
    state = _make_state()
    state.playlist[0].youtube_id = "yt_demo1"
    config = _make_config()
    config.tmp_dir = tmp_path
    config.cache_dir = tmp_path
    config.pacing.lookahead_segments = 4
    queue: asyncio.Queue[Segment] = asyncio.Queue(maxsize=8)
    source_audio = tmp_path / "source.mp3"
    source_audio.write_bytes(b"\x00" * 2048)

    def fake_normalize(_src: Path, dst: Path, *_args, **_kwargs) -> None:
        dst.write_bytes(b"\x00" * 2048)

    with (
        patch(f"{PRODUCER_MODULE}.RUNWAY_FLOOR_SECONDS", 240),
        patch(f"{PRODUCER_MODULE}.next_segment_type", return_value=natural_type),
        patch(f"{PRODUCER_MODULE}.download_track", new_callable=AsyncMock, return_value=source_audio),
        patch(f"{PRODUCER_MODULE}.normalize", side_effect=fake_normalize),
        patch(f"{PRODUCER_MODULE}.fetch_home_context", new_callable=AsyncMock),
        patch(f"{PRODUCER_MODULE}._probe_segment_duration", return_value=200.0),
    ):
        await _run_until_queued(queue, state, config)

    seg = queue.get_nowait()
    assert seg.type == SegmentType.MUSIC
    assert seg.duration_sec > 0


@pytest.mark.asyncio
async def test_runway_governor_boundary_allows_due_banter(tmp_path):
    """Exactly at the floor is enough runway; the check is strictly below."""
    state = _make_state()
    config = _make_config()
    config.tmp_dir = tmp_path
    config.cache_dir = tmp_path
    config.pacing.lookahead_segments = 2
    queue: asyncio.Queue[Segment] = asyncio.Queue(maxsize=8)
    runway = tmp_path / "runway.mp3"
    runway.write_bytes(b"\x00" * 2048)
    queue.put_nowait(Segment(type=SegmentType.MUSIC, path=runway, duration_sec=240.0, metadata={}, ephemeral=False))
    host = config.hosts[0]
    banter_lines = [(host, "La pista è pronta.")]

    with (
        patch(f"{PRODUCER_MODULE}.RUNWAY_FLOOR_SECONDS", 240),
        patch(f"{PRODUCER_MODULE}.next_segment_type", return_value=SegmentType.BANTER),
        patch(f"{SCRIPTWRITER_MODULE}.has_script_llm", return_value=True),
        patch(f"{SCRIPTWRITER_MODULE}.write_banter", new_callable=AsyncMock, return_value=(banter_lines, None)),
        patch(
            f"{SCRIPTWRITER_MODULE}.write_transition", new_callable=AsyncMock, return_value=(host, "Allora...", None)
        ),
        patch(f"{PRODUCER_MODULE}.synthesize", new_callable=AsyncMock, return_value=_fake_path()),
        patch(f"{PRODUCER_MODULE}.synthesize_dialogue", new_callable=AsyncMock, return_value=_fake_path()),
        patch(f"{PRODUCER_MODULE}._try_crossfade", new_callable=AsyncMock, return_value=_fake_path()),
        patch(f"{PRODUCER_MODULE}.concat_files", return_value=_fake_path()),
        patch(f"{PRODUCER_MODULE}.fetch_home_context", new_callable=AsyncMock),
    ):
        await _run_until_queue_depth(queue, state, config, 2)

    queue.get_nowait()
    seg = queue.get_nowait()
    assert seg.type == SegmentType.BANTER


@pytest.mark.asyncio
async def test_runway_governor_fills_beyond_lookahead_when_floor_is_reachable(tmp_path):
    """At lookahead count but below the floor, spare queue capacity is used for music runway."""
    state = _make_state()
    state.playlist[0].youtube_id = "yt_demo1"
    config = _make_config()
    config.tmp_dir = tmp_path
    config.cache_dir = tmp_path
    config.pacing.lookahead_segments = 2
    queue: asyncio.Queue[Segment] = asyncio.Queue(maxsize=4)
    for idx in range(2):
        path = tmp_path / f"runway_{idx}.mp3"
        path.write_bytes(b"\x00" * 2048)
        queue.put_nowait(Segment(type=SegmentType.MUSIC, path=path, duration_sec=79.0, metadata={}, ephemeral=False))
    source_audio = tmp_path / "source.mp3"
    source_audio.write_bytes(b"\x00" * 2048)

    def fake_normalize(_src: Path, dst: Path, *_args, **_kwargs) -> None:
        dst.write_bytes(b"\x00" * 2048)

    with (
        patch(f"{PRODUCER_MODULE}.RUNWAY_FLOOR_SECONDS", 240),
        patch(f"{PRODUCER_MODULE}.next_segment_type", return_value=SegmentType.BANTER),
        patch(f"{PRODUCER_MODULE}.download_track", new_callable=AsyncMock, return_value=source_audio),
        patch(f"{PRODUCER_MODULE}.normalize", side_effect=fake_normalize),
        patch(f"{PRODUCER_MODULE}.fetch_home_context", new_callable=AsyncMock),
        patch(f"{PRODUCER_MODULE}._probe_segment_duration", return_value=200.0),
    ):
        await _run_until_queue_depth(queue, state, config, 3)

    for _ in range(2):
        assert queue.get_nowait().type == SegmentType.MUSIC
    assert queue.get_nowait().type == SegmentType.MUSIC


@pytest.mark.asyncio
async def test_runway_governor_allows_optional_when_observable_queue_is_full(tmp_path):
    """Short tracks below 240s still allow speech once the producer cannot observe more runway."""
    state = _make_state()
    config = _make_config()
    config.tmp_dir = tmp_path
    config.cache_dir = tmp_path
    config.pacing.lookahead_segments = 4
    queue: asyncio.Queue[Segment] = asyncio.Queue(maxsize=4)
    for idx in range(3):
        path = tmp_path / f"runway_{idx}.mp3"
        path.write_bytes(b"\x00" * 2048)
        queue.put_nowait(Segment(type=SegmentType.MUSIC, path=path, duration_sec=79.0, metadata={}, ephemeral=False))
    host = config.hosts[0]
    banter_lines = [(host, "La pista e corta ma stabile.")]

    with (
        patch(f"{PRODUCER_MODULE}.RUNWAY_FLOOR_SECONDS", 240),
        patch(f"{PRODUCER_MODULE}.next_segment_type", return_value=SegmentType.BANTER),
        patch(f"{SCRIPTWRITER_MODULE}.has_script_llm", return_value=True),
        patch(f"{SCRIPTWRITER_MODULE}.write_banter", new_callable=AsyncMock, return_value=(banter_lines, None)),
        patch(
            f"{SCRIPTWRITER_MODULE}.write_transition", new_callable=AsyncMock, return_value=(host, "Allora...", None)
        ),
        patch(f"{PRODUCER_MODULE}.synthesize", new_callable=AsyncMock, return_value=_fake_path()),
        patch(f"{PRODUCER_MODULE}.synthesize_dialogue", new_callable=AsyncMock, return_value=_fake_path()),
        patch(f"{PRODUCER_MODULE}._try_crossfade", new_callable=AsyncMock, return_value=_fake_path()),
        patch(f"{PRODUCER_MODULE}.concat_files", return_value=_fake_path()),
        patch(f"{PRODUCER_MODULE}.fetch_home_context", new_callable=AsyncMock),
    ):
        await _run_until_queue_depth(queue, state, config, 4)

    for _ in range(3):
        assert queue.get_nowait().type == SegmentType.MUSIC
    assert queue.get_nowait().type == SegmentType.BANTER


@pytest.mark.asyncio
async def test_runway_governor_defers_banter_without_resetting_counter(tmp_path):
    """A governed host break waits; it is not silently dropped."""
    state = _make_state()
    state.segments_produced = 2
    state.songs_since_banter = 2
    state.songs_since_ad = 0
    state.playlist[0].youtube_id = "yt_demo1"
    config = _make_config()
    config.tmp_dir = tmp_path
    config.cache_dir = tmp_path
    config.pacing.songs_between_banter = 2
    config.pacing.songs_between_ads = 99
    queue: asyncio.Queue[Segment] = asyncio.Queue(maxsize=8)
    source_audio = tmp_path / "source.mp3"
    source_audio.write_bytes(b"\x00" * 2048)

    def fake_normalize(_src: Path, dst: Path, *_args, **_kwargs) -> None:
        dst.write_bytes(b"\x00" * 2048)

    with (
        patch(f"{PRODUCER_MODULE}.RUNWAY_FLOOR_SECONDS", 240),
        patch(f"{PRODUCER_MODULE}.next_segment_type", return_value=SegmentType.BANTER),
        patch(f"{PRODUCER_MODULE}.download_track", new_callable=AsyncMock, return_value=source_audio),
        patch(f"{PRODUCER_MODULE}.normalize", side_effect=fake_normalize),
        patch(f"{PRODUCER_MODULE}.fetch_home_context", new_callable=AsyncMock),
    ):
        await _run_until_queued(queue, state, config)

    assert queue.get_nowait().type == SegmentType.MUSIC
    assert state.songs_since_banter >= 3
    assert state.songs_since_banter >= config.pacing.songs_between_banter


@pytest.mark.asyncio
async def test_runway_governor_exempts_operator_force(tmp_path):
    """Operator-forced speech bypasses the natural-pacing governor."""
    state = _make_state()
    state.force_next = SegmentType.BANTER
    state.operator_force_pending = SegmentType.BANTER
    config = _make_config()
    config.tmp_dir = tmp_path
    config.cache_dir = tmp_path
    queue: asyncio.Queue[Segment] = asyncio.Queue(maxsize=8)
    host = config.hosts[0]
    banter_lines = [(host, "Subito in onda.")]

    with (
        patch(f"{PRODUCER_MODULE}.RUNWAY_FLOOR_SECONDS", 240),
        patch(f"{SCRIPTWRITER_MODULE}.has_script_llm", return_value=True),
        patch(f"{SCRIPTWRITER_MODULE}.write_banter", new_callable=AsyncMock, return_value=(banter_lines, None)),
        patch(
            f"{SCRIPTWRITER_MODULE}.write_transition", new_callable=AsyncMock, return_value=(host, "Allora...", None)
        ),
        patch(f"{PRODUCER_MODULE}.synthesize", new_callable=AsyncMock, return_value=_fake_path()),
        patch(f"{PRODUCER_MODULE}.synthesize_dialogue", new_callable=AsyncMock, return_value=_fake_path()),
        patch(f"{PRODUCER_MODULE}._try_crossfade", new_callable=AsyncMock, return_value=_fake_path()),
        patch(f"{PRODUCER_MODULE}.concat_files", return_value=_fake_path()),
        patch(f"{PRODUCER_MODULE}.fetch_home_context", new_callable=AsyncMock),
    ):
        await _run_until_queued(queue, state, config)

    assert queue.get_nowait().type == SegmentType.BANTER


@pytest.mark.asyncio
async def test_runway_governor_empty_playlist_falls_back_to_banter(tmp_path):
    """If the governor asks for music but no pool exists, the existing guard keeps audio moving."""
    state = StationState(playlist=[], listeners_active=1)
    config = _make_config()
    config.tmp_dir = tmp_path
    config.cache_dir = tmp_path
    config.music_dir = tmp_path / "empty-music"
    queue: asyncio.Queue[Segment] = asyncio.Queue(maxsize=8)
    host = config.hosts[0]
    banter_lines = [(host, "Restiamo in onda.")]

    with (
        patch(f"{PRODUCER_MODULE}.RUNWAY_FLOOR_SECONDS", 240),
        patch(f"{PRODUCER_MODULE}.next_segment_type", return_value=SegmentType.BANTER),
        patch(f"{SCRIPTWRITER_MODULE}.has_script_llm", return_value=True),
        patch(f"{SCRIPTWRITER_MODULE}.write_banter", new_callable=AsyncMock, return_value=(banter_lines, None)),
        patch(
            f"{SCRIPTWRITER_MODULE}.write_transition", new_callable=AsyncMock, return_value=(host, "Allora...", None)
        ),
        patch(f"{PRODUCER_MODULE}.synthesize", new_callable=AsyncMock, return_value=_fake_path()),
        patch(f"{PRODUCER_MODULE}.synthesize_dialogue", new_callable=AsyncMock, return_value=_fake_path()),
        patch(f"{PRODUCER_MODULE}._try_crossfade", new_callable=AsyncMock, return_value=_fake_path()),
        patch(f"{PRODUCER_MODULE}.concat_files", return_value=_fake_path()),
        patch(f"{PRODUCER_MODULE}.fetch_home_context", new_callable=AsyncMock),
    ):
        await _run_until_queued(queue, state, config, timeout=2.0)

    assert queue.get_nowait().type == SegmentType.BANTER


@pytest.mark.asyncio
async def test_empty_crate_airs_ready_jamendo_instead_of_recovery_banter(tmp_path):
    """A prepared Jamendo lease must air when there is no starter/local crate."""
    audio = tmp_path / "jamendo.mp3"
    audio.write_bytes(b"JAMENDO")
    ready = Segment(
        type=SegmentType.MUSIC,
        path=audio,
        duration_sec=181.0,
        metadata={
            "queue_id": "jamendo-ready",
            "title_only": "Transient title",
            "artist": "Provider artist",
            "provider_track_id": "12345",
            "audio_source": "jamendo",
            "music_attribution": {
                "provider": "jamendo",
                "license_id": "CC-BY-4.0",
                "license_url": "https://creativecommons.org/licenses/by/4.0/",
                "source_url": "https://www.jamendo.com/track/12345/transient-title",
                "credit": "Provider artist - Transient title, provided by Jamendo, CC-BY-4.0",
                "modified": True,
                "basis": "provider_reported",
            },
        },
        ephemeral=True,
    )
    remaining = [ready]
    provider = SimpleNamespace(take_ready_segment=lambda: remaining.pop(0) if remaining else None)
    state = StationState(playlist=[], listeners_active=1)
    config = _make_config()
    config.tmp_dir = tmp_path
    config.cache_dir = tmp_path
    config.music_dir = tmp_path / "empty-music"
    queue: asyncio.Queue[Segment] = asyncio.Queue(maxsize=8)

    with (
        patch(f"{PRODUCER_MODULE}.next_segment_type", return_value=SegmentType.MUSIC),
        patch(f"{PRODUCER_MODULE}.fetch_home_context", new_callable=AsyncMock),
    ):
        await _run_until_queued(queue, state, config, jamendo_provider=provider)

    seg = queue.get_nowait()
    assert seg.type == SegmentType.MUSIC
    assert seg.metadata.get("audio_source") == "jamendo"
    assert seg.metadata.get("title_only") == "Transient title"


async def test_empty_crate_recovers_local_files_and_airs_a_real_music_segment(tmp_path):
    """The empty-crate recovery path must end in a real playing MUSIC segment.

    A unit test on ``_recover_local_rotation`` alone only proves state.playlist
    gets repopulated — it can't prove the producer's generation loop actually
    picks up a recovered track, renders it, and queues real audio.
    """
    from mammamiradio.scheduling.producer import RenderedMusicTrack

    music_dir = tmp_path / "music"
    music_dir.mkdir()
    (music_dir / "Kevin MacLeod - Carefree.mp3").write_bytes(b"id3")

    rendered_path = tmp_path / "rendered.mp3"
    rendered_path.write_bytes(b"audio")

    async def _render_recovered_track(track, *_args, **_kwargs):
        return RenderedMusicTrack(track=track, path=rendered_path, cache_path=rendered_path, cache_hit=True)

    state = StationState(playlist=[], listeners_active=1)
    config = _make_config()
    config.tmp_dir = tmp_path
    config.cache_dir = tmp_path
    config.music_dir = music_dir
    queue: asyncio.Queue[Segment] = asyncio.Queue(maxsize=8)

    with (
        patch(f"{PRODUCER_MODULE}.next_segment_type", return_value=SegmentType.MUSIC),
        patch(f"{PRODUCER_MODULE}._render_music_track", side_effect=_render_recovered_track),
        patch(f"{PRODUCER_MODULE}._probe_segment_duration", return_value=200.0),
        patch(f"{PRODUCER_MODULE}.fetch_home_context", new_callable=AsyncMock),
    ):
        await _run_until_queued(queue, state, config)

    seg = queue.get_nowait()
    assert seg.type == SegmentType.MUSIC
    assert seg.metadata.get("title_only") == "Carefree"
    assert state.playlist_source is not None
    assert state.playlist_source.kind == "local"


async def test_recover_local_rotation_loads_operator_mp3s(tmp_path):
    from mammamiradio.scheduling.producer import _recover_local_rotation

    music_dir = tmp_path / "music"
    music_dir.mkdir()
    (music_dir / "Kevin MacLeod - Carefree.mp3").write_bytes(b"id3")
    (music_dir / "Kevin MacLeod - Allada.mp3").write_bytes(b"id3")
    config = load_config(TOML_PATH)
    config.music_dir = music_dir
    state = StationState(playlist=[])

    assert await _recover_local_rotation(state, config) is True
    assert len(state.playlist) == 2
    assert state.playlist_source is not None
    assert state.playlist_source.kind == "local"
    assert {track.title for track in state.playlist} == {"Carefree", "Allada"}
    assert {track.source for track in state.playlist} == {"local"}


async def test_recover_local_rotation_drops_blocklisted_operator_files(tmp_path):
    from mammamiradio.scheduling.producer import _recover_local_rotation

    music_dir = tmp_path / "music"
    music_dir.mkdir()
    (music_dir / "Banned Artist - Banned Song.mp3").write_bytes(b"id3")
    (music_dir / "Kevin MacLeod - Carefree.mp3").write_bytes(b"id3")
    config = load_config(TOML_PATH)
    config.music_dir = music_dir
    state = StationState(
        playlist=[],
        blocklist={("banned artist", "banned song"): {"display": "Banned Artist - Banned Song"}},
    )

    assert await _recover_local_rotation(state, config) is True
    assert [track.title for track in state.playlist] == ["Carefree"]
    assert state.playlist[0].source == "local"


async def test_recover_local_rotation_stays_empty_without_mp3s(tmp_path):
    from mammamiradio.scheduling.producer import _recover_local_rotation

    config = load_config(TOML_PATH)
    config.music_dir = tmp_path / "music"
    state = StationState(playlist=[])

    assert await _recover_local_rotation(state, config) is False
    assert state.playlist == []


async def test_recover_local_rotation_returns_false_on_oserror(tmp_path):
    """The blocking scan is offloaded via asyncio.to_thread and its OSError
    is caught without propagating into the producer loop."""
    from mammamiradio.scheduling.producer import _recover_local_rotation

    config = load_config(TOML_PATH)
    config.music_dir = tmp_path / "music"
    state = StationState(playlist=[])

    with patch("mammamiradio.playlist.playlist.load_operator_local_tracks", side_effect=OSError("boom")):
        assert await _recover_local_rotation(state, config) is False
    assert state.playlist == []


async def test_recover_local_rotation_never_clobbers_a_concurrent_source_switch(tmp_path):
    """The directory scan runs off the event loop (asyncio.to_thread). If a
    concurrent writer (e.g. an admin source switch) repopulates state.playlist
    while the scan is still in flight, recovery must back off, not overwrite
    the winner with stale recovered-local-file data."""
    from mammamiradio.core.models import PlaylistSource, Track
    from mammamiradio.scheduling.producer import _recover_local_rotation

    config = load_config(TOML_PATH)
    config.music_dir = tmp_path / "music"
    state = StationState(playlist=[])

    admin_track = Track(title="Admin Pick", artist="Admin", duration_ms=180_000, source="youtube")
    admin_source = PlaylistSource(kind="charts", source_id="apple_music_it_top_100", label="Charts", track_count=1)

    def _concurrent_switch_lands_during_scan(*_args, **_kwargs):
        # Simulates an admin source switch completing while this scan runs
        # off-loop; the recovered tracks below must lose to it.
        state.playlist = [admin_track]
        state.playlist_source = admin_source
        return [Track(title="Recovered", artist="Operator", duration_ms=180_000, source="local")]

    with patch(
        "mammamiradio.playlist.playlist.load_operator_local_tracks",
        side_effect=_concurrent_switch_lands_during_scan,
    ):
        assert await _recover_local_rotation(state, config) is False

    assert state.playlist == [admin_track]
    assert state.playlist_source is admin_source


def test_producer_buffered_seconds_uses_real_queue_and_fails_safe():
    from mammamiradio.scheduling import producer

    state = StationState()
    queue: asyncio.Queue[Segment] = asyncio.Queue()
    assert producer._producer_buffered_seconds(queue, state) == 0.0
    queue.put_nowait(Segment(type=SegmentType.MUSIC, path=Path("/tmp/a.mp3"), duration_sec=0.0))
    queue.put_nowait(Segment(type=SegmentType.MUSIC, path=Path("/tmp/b.mp3"), duration_sec=12.24))
    assert producer._producer_buffered_seconds(queue, state) == 12.2

    class QueueWithoutInternal:
        pass

    assert producer._producer_buffered_seconds(QueueWithoutInternal(), state) == 0.0  # type: ignore[arg-type]


@pytest.mark.parametrize("changed", [False, True], ids=["current-song", "changed-song"])
def test_time_check_and_runway_count_only_current_air_next_audio(changed):
    from mammamiradio.scheduling import producer

    state = StationState(audible_playback_epoch=2 if changed else 1)
    queue: asyncio.Queue[Segment] = asyncio.Queue(maxsize=8)
    queue.put_nowait(Segment(SegmentType.BANTER, Path("credit.mp3"), 30.0, {AIR_NEXT_PREDECESSOR_EPOCH_KEY: 1}))
    queue.put_nowait(Segment(SegmentType.MUSIC, Path("song.mp3"), 215.0))

    expected_seconds = 215.0 if changed else 245.0
    assert producer._time_check_lead_seconds(queue, state, air_next=False, now_ts=100.0) == expected_seconds
    assert producer._time_check_lead_seconds(queue, state, air_next=True, now_ts=100.0) == 0.0
    with patch.object(producer, "RUNWAY_FLOOR_SECONDS", 240):
        assert producer._should_defer_for_runway(queue, state, lookahead_segments=4) == (changed, expected_seconds)
        assert producer._runway_fill_needed(queue, state) is changed


@pytest.mark.parametrize("intervening_flash", [False, True])
def test_time_check_counts_packaged_credit_after_its_queued_starter(intervening_flash):
    from mammamiradio.core.spoken_assets import PACKAGED_BANTER_PREDECESSOR_STARTER_ID_KEY
    from mammamiradio.scheduling import producer

    queue: asyncio.Queue[Segment] = asyncio.Queue()
    starter = {"source_kind": "starter", "provider_track_id": "recording"}
    credit = {PACKAGED_BANTER_PREDECESSOR_STARTER_ID_KEY: "recording"}
    queue.put_nowait(Segment(SegmentType.MUSIC, Path("song.mp3"), 215.0, starter))
    if intervening_flash:
        queue.put_nowait(Segment(SegmentType.NEWS_FLASH, Path("flash.mp3"), 10.0))
    queue.put_nowait(Segment(SegmentType.BANTER, Path("credit.mp3"), 30.0, credit))
    expected = 225.0 if intervening_flash else 245.0
    assert producer._time_check_lead_seconds(queue, StationState(), air_next=False, now_ts=100.0) == expected


def test_runway_governor_defers_until_observable_queue_is_full():
    from mammamiradio.scheduling import producer

    state = StationState()
    queue: asyncio.Queue[Segment] = asyncio.Queue(maxsize=4)
    queue.put_nowait(Segment(type=SegmentType.MUSIC, path=Path("/tmp/a.mp3"), duration_sec=79.0))
    with patch.object(producer, "RUNWAY_FLOOR_SECONDS", 240):
        should_defer, buffered = producer._should_defer_for_runway(queue, state, lookahead_segments=4)
        assert should_defer is True
        assert buffered == 79.0

        queue.put_nowait(Segment(type=SegmentType.MUSIC, path=Path("/tmp/b.mp3"), duration_sec=79.0))
        queue.put_nowait(Segment(type=SegmentType.MUSIC, path=Path("/tmp/c.mp3"), duration_sec=79.0))
        should_defer, buffered = producer._should_defer_for_runway(queue, state, lookahead_segments=4)
        assert should_defer is False
        assert buffered == 237.0


def test_runway_fill_needed_uses_extra_queue_capacity():
    from mammamiradio.scheduling import producer

    state = StationState()
    queue: asyncio.Queue[Segment] = asyncio.Queue(maxsize=4)
    queue.put_nowait(Segment(type=SegmentType.MUSIC, path=Path("/tmp/a.mp3"), duration_sec=79.0))
    queue.put_nowait(Segment(type=SegmentType.MUSIC, path=Path("/tmp/b.mp3"), duration_sec=79.0))

    with patch.object(producer, "RUNWAY_FLOOR_SECONDS", 240):
        assert producer._runway_fill_needed(queue, state) is True
        queue.put_nowait(Segment(type=SegmentType.MUSIC, path=Path("/tmp/c.mp3"), duration_sec=79.0))
        queue.put_nowait(Segment(type=SegmentType.MUSIC, path=Path("/tmp/d.mp3"), duration_sec=1.0))
        assert producer._runway_fill_needed(queue, state) is False


def test_runway_governor_allows_when_floor_is_unobservable():
    from mammamiradio.scheduling import producer

    state = StationState()
    queue: asyncio.Queue[Segment] = asyncio.Queue()
    with patch.object(producer, "RUNWAY_FLOOR_SECONDS", 240):
        should_defer, buffered = producer._should_defer_for_runway(queue, state, lookahead_segments=1)
    assert should_defer is False
    assert buffered == 0.0


def test_runway_governed_types_are_exactly_natural_non_music_renders():
    from mammamiradio.scheduling import producer

    assert {
        SegmentType.BANTER,
        SegmentType.AD,
        SegmentType.NEWS_FLASH,
        SegmentType.STATION_ID,
        SegmentType.TIME_CHECK,
    } == producer._RUNWAY_GOVERNED_TYPES
    assert SegmentType.MUSIC not in producer._RUNWAY_GOVERNED_TYPES


# ---------------------------------------------------------------------------
# Banter segment
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_banter_segment_queued():
    """Producer queues a BANTER segment with synthesized dialogue."""
    state = _make_state()
    config = _make_config()
    config.anthropic_api_key = "test-key"
    queue: asyncio.Queue[Segment] = asyncio.Queue(maxsize=8)

    host = config.hosts[0] if config.hosts else HostPersonality(name="Marco", voice="it-IT-DiegoNeural", style="warm")
    banter_lines = [(host, "Che bella giornata!")]

    with (
        patch(f"{PRODUCER_MODULE}.next_segment_type", return_value=SegmentType.BANTER),
        patch(f"{SCRIPTWRITER_MODULE}.write_banter", new_callable=AsyncMock, return_value=(banter_lines, None)),
        patch(
            f"{SCRIPTWRITER_MODULE}.write_transition", new_callable=AsyncMock, return_value=(host, "Allora...", None)
        ),
        patch(f"{PRODUCER_MODULE}.synthesize", new_callable=AsyncMock, return_value=_fake_path()),
        patch(f"{PRODUCER_MODULE}.synthesize_dialogue", new_callable=AsyncMock, return_value=_fake_path()),
        patch(f"{PRODUCER_MODULE}._try_crossfade", new_callable=AsyncMock, return_value=_fake_path()),
        patch(f"{PRODUCER_MODULE}.concat_files", return_value=_fake_path()),
        patch(f"{PRODUCER_MODULE}.fetch_home_context", new_callable=AsyncMock),
    ):
        await _run_until_queued(queue, state, config)

    assert queue.qsize() >= 1
    seg = queue.get_nowait()
    assert seg.type == SegmentType.BANTER
    assert seg.metadata.get("type") == "banter"
    assert list(state.recent_banter_paths) == []


@pytest.mark.asyncio
async def test_banter_segment_carries_memory_extraction_with_final_script():
    state = _make_state()
    config = _make_config()
    config.anthropic_api_key = "test-key"
    queue: asyncio.Queue[Segment] = asyncio.Queue(maxsize=8)

    host = config.hosts[0] if config.hosts else HostPersonality(name="Marco", voice="it-IT-DiegoNeural", style="warm")
    commit = BanterCommit(
        memory_extraction=MemoryExtractionCommit(
            script_lines=[{"host": host.name, "text": "draft"}],
            persona_context="existing",
            interaction_context={"listener_request": "none"},
            youtube_id="yt-memory",
            source_session=2,
        )
    )

    with (
        patch(f"{PRODUCER_MODULE}.next_segment_type", return_value=SegmentType.BANTER),
        patch(
            f"{SCRIPTWRITER_MODULE}.write_banter",
            new_callable=AsyncMock,
            return_value=([(host, "Dedicato a te!")], commit),
        ),
        patch(
            f"{SCRIPTWRITER_MODULE}.write_transition", new_callable=AsyncMock, return_value=(host, "Allora...", None)
        ),
        patch(f"{PRODUCER_MODULE}.synthesize", new_callable=AsyncMock, return_value=_fake_path()),
        patch(f"{PRODUCER_MODULE}.synthesize_dialogue", new_callable=AsyncMock, return_value=_fake_path()),
        patch(f"{PRODUCER_MODULE}._try_crossfade", new_callable=AsyncMock, return_value=_fake_path()),
        patch(f"{PRODUCER_MODULE}.concat_files", return_value=_fake_path()),
        patch(f"{PRODUCER_MODULE}.fetch_home_context", new_callable=AsyncMock),
    ):
        await _run_until_queued(queue, state, config)

    seg = queue.get_nowait()
    payload = seg.metadata["memory_extraction"]
    assert payload["script_lines"] == [
        {"host": host.name, "text": "Allora...", "type": "transition"},
        {"host": host.name, "text": "Dedicato a te!"},
    ]
    assert payload["youtube_id"] == "yt-memory"
    assert payload["source_session"] == 2


@pytest.mark.asyncio
async def test_station_id_uses_host_engine_when_sweeper_voice_is_host_based():
    state = _make_state()
    config = _make_config()
    config.sonic_brand.sweeper_voice = ""
    host = config.hosts[0]
    queue: asyncio.Queue[Segment] = asyncio.Queue(maxsize=8)
    imaging = MagicMock()
    imaging.pick_station_id_bed.side_effect = _fake_path

    with (
        patch(f"{PRODUCER_MODULE}.next_segment_type", return_value=SegmentType.STATION_ID),
        patch(f"{PRODUCER_MODULE}.random.choice", return_value=host),
        patch(f"{PRODUCER_MODULE}.synthesize", new_callable=AsyncMock, return_value=_fake_path()) as mock_synthesize,
        patch(f"{PRODUCER_MODULE}._make_imaging_lib", return_value=imaging),
        patch(f"{PRODUCER_MODULE}.mix_voice_with_sting", side_effect=_fake_path),
        patch(f"{PRODUCER_MODULE}.fetch_home_context", new_callable=AsyncMock),
    ):
        await _run_until_queued(queue, state, config)

    seg = queue.get_nowait()
    assert seg.type == SegmentType.STATION_ID
    kwargs = mock_synthesize.call_args.kwargs
    assert kwargs["engine"] == host.engine
    assert kwargs["edge_fallback_voice"] == host.edge_fallback_voice
    assert kwargs["elevenlabs_model"] == host.elevenlabs_model
    assert kwargs["delivery_profile"] == host.delivery_profile
    assert "delivery_cue" not in kwargs


@pytest.mark.asyncio
async def test_station_id_uses_configured_sweeper_engine():
    state = _make_state()
    config = _make_config()
    config.identity.station_name = "Radio Test"
    config.sonic_brand.full_ident = ""
    config.sonic_brand.sweeper_voice = "marin"
    config.sonic_brand.sweeper_engine = "openai"
    config.sonic_brand.sweeper_edge_fallback_voice = "it-IT-GiuseppeMultilingualNeural"
    queue: asyncio.Queue[Segment] = asyncio.Queue(maxsize=8)
    imaging = MagicMock()
    imaging.pick_station_id_bed.side_effect = _fake_path

    with (
        patch(f"{PRODUCER_MODULE}.next_segment_type", return_value=SegmentType.STATION_ID),
        patch(f"{PRODUCER_MODULE}.synthesize", new_callable=AsyncMock, return_value=_fake_path()) as mock_synthesize,
        patch(f"{PRODUCER_MODULE}._make_imaging_lib", return_value=imaging),
        patch(f"{PRODUCER_MODULE}.mix_voice_with_sting", side_effect=_fake_path),
        patch(f"{PRODUCER_MODULE}.fetch_home_context", new_callable=AsyncMock),
    ):
        await _run_until_queued(queue, state, config)

    seg = queue.get_nowait()
    assert seg.type == SegmentType.STATION_ID
    assert mock_synthesize.call_args.args[0] == "Radio Test"
    kwargs = mock_synthesize.call_args.kwargs
    assert kwargs["engine"] == "openai"
    assert kwargs["edge_fallback_voice"] == "it-IT-GiuseppeMultilingualNeural"


@pytest.mark.asyncio
async def test_sweeper_uses_configured_sweeper_engine():
    state = _make_state()
    config = _make_config()
    config.identity.station_name = "Radio Test"
    config.sonic_brand.sweeper_voice = "marin"
    config.sonic_brand.sweeper_engine = "openai"
    config.sonic_brand.sweeper_edge_fallback_voice = "it-IT-GiuseppeMultilingualNeural"
    config.sonic_brand.sweepers = []
    queue: asyncio.Queue[Segment] = asyncio.Queue(maxsize=8)
    imaging = MagicMock()
    imaging.pick_sweeper_sting.side_effect = _fake_path

    with (
        patch(f"{PRODUCER_MODULE}.next_segment_type", return_value=SegmentType.SWEEPER),
        patch(f"{PRODUCER_MODULE}.synthesize", new_callable=AsyncMock, return_value=_fake_path()) as mock_synthesize,
        patch(f"{PRODUCER_MODULE}._make_imaging_lib", return_value=imaging),
        patch(f"{PRODUCER_MODULE}.mix_voice_with_sting", side_effect=_fake_path),
        patch(f"{PRODUCER_MODULE}.fetch_home_context", new_callable=AsyncMock),
    ):
        await _run_until_queued(queue, state, config)

    seg = queue.get_nowait()
    assert seg.type == SegmentType.SWEEPER
    assert mock_synthesize.call_args.args[0] == "Radio Test"
    kwargs = mock_synthesize.call_args.kwargs
    assert kwargs["engine"] == "openai"
    assert kwargs["edge_fallback_voice"] == "it-IT-GiuseppeMultilingualNeural"


@pytest.mark.asyncio
async def test_recovery_sweeper_segment_renders_tts_with_sting(tmp_path):
    from mammamiradio.scheduling import producer

    state = _make_state()
    config = _make_config()
    config.tmp_dir = tmp_path
    config.cache_dir = tmp_path
    config.sonic_brand.sweeper_voice = "marin"
    config.sonic_brand.sweeper_engine = "openai"
    config.sonic_brand.sweeper_edge_fallback_voice = "it-IT-GiuseppeMultilingualNeural"
    line = "{station} resta in onda."
    imaging = MagicMock()

    def _write_sting(output_path: Path) -> Path:
        output_path.write_bytes(b"sting")
        return output_path

    def _mix_sweeper(_voice_path: Path, _sting_path: Path, output_path: Path) -> Path:
        output_path.write_bytes(b"mixed")
        return output_path

    async def _write_voice(_text: str, _voice: str, output_path: Path, **_kwargs) -> None:
        output_path.write_bytes(b"voice")

    imaging.pick_sweeper_sting.side_effect = _write_sting
    with (
        patch(f"{PRODUCER_MODULE}.random.choice", return_value=line),
        patch(f"{PRODUCER_MODULE}._make_imaging_lib", return_value=imaging),
        patch(f"{PRODUCER_MODULE}.synthesize", new_callable=AsyncMock, side_effect=_write_voice) as mock_synthesize,
        patch(f"{PRODUCER_MODULE}.mix_voice_with_sting", side_effect=_mix_sweeper) as mock_mix,
    ):
        segment = await producer._build_recovery_sweeper_segment(config, state)

    assert segment.type == SegmentType.SWEEPER
    assert segment.ephemeral is True
    assert segment.path.name.startswith("recovery_sweeper_mixed_")
    assert segment.path.read_bytes() == b"mixed"
    assert segment.metadata == {
        "type": "sweeper",
        "text": "Mamma Mi Radio resta in onda.",
        "title": "Recovery sweeper",
        "error_recovery": True,
        "rescue": True,
        "clip_audio_class": "unknown",
    }
    mock_synthesize.assert_awaited_once()
    assert mock_synthesize.call_args.args[:2] == ("Mamma Mi Radio resta in onda.", "marin")
    assert mock_synthesize.call_args.kwargs["engine"] == "openai"
    assert mock_synthesize.call_args.kwargs["edge_fallback_voice"] == "it-IT-GiuseppeMultilingualNeural"
    assert mock_synthesize.call_args.kwargs["state"] is state
    imaging.pick_sweeper_sting.assert_called_once()
    mock_mix.assert_called_once()


_ELEVENLABS_IDENT_VOICE = "ident-voice-id"
_IDENT_EDGE_DOUBLE = "it-IT-IsabellaNeural"
_HOST_TTS_FIELDS = frozenset({"voice_settings", "elevenlabs_model", "delivery_profile", "host_name"})


def _elevenlabs_ident_config(tmp_path: Path):
    config = _make_config()
    config.tmp_dir = tmp_path
    config.cache_dir = tmp_path
    config.sonic_brand.sweeper_voice = _ELEVENLABS_IDENT_VOICE
    config.sonic_brand.sweeper_engine = "elevenlabs"
    config.sonic_brand.sweeper_edge_fallback_voice = _IDENT_EDGE_DOUBLE
    return config


@pytest.fixture
def _keyless_edge_speech(monkeypatch):
    """Run the real TTS router with no ElevenLabs key, recording Edge renders.

    A cloud client must never be built: without the key the ident goes
    straight to its declared Edge double.
    """
    import mammamiradio.audio.tts as tts_mod

    monkeypatch.delenv("ELEVENLABS_API_KEY", raising=False)
    monkeypatch.setattr(tts_mod, "_HEAVY_SEM", asyncio.Semaphore(2))
    tts_mod.reset_voice_failures()
    edge_voices: list[str] = []

    def _communicate(_text, voice, **_kwargs):
        edge_voices.append(voice)
        communicate = MagicMock()

        async def _save(path: str) -> None:
            Path(path).write_bytes(b"\x00" * 2048)

        communicate.save = _save
        return communicate

    def _normalize(_raw, output_path, *_args, **_kwargs):
        Path(output_path).write_bytes(b"\x00" * 2048)
        return output_path

    # The router turns a cloud failure into an Edge render, so a raising stub
    # would be swallowed; the tests assert this client was never built.
    cloud_client = MagicMock()
    monkeypatch.setattr(tts_mod.edge_tts, "Communicate", _communicate)
    monkeypatch.setattr(tts_mod, "normalize", _normalize)
    monkeypatch.setattr(tts_mod, "_get_elevenlabs_client", cloud_client)
    yield SimpleNamespace(edge_voices=edge_voices, cloud_client=cloud_client)
    tts_mod.reset_voice_failures()


def _write_last_path(*paths: Path) -> Path:
    """Stand in for a sting pick or a voice-over-sting mix: write the output path."""
    paths[-1].write_bytes(b"\x00" * 2048)
    return paths[-1]


def _write_station_bed(output_path: Path, _duration: float) -> Path:
    output_path.write_bytes(b"\x00" * 2048)
    return output_path


@pytest.mark.asyncio
async def test_elevenlabs_ident_renders_on_v2_without_host_settings(tmp_path):
    """Normal: a configured ElevenLabs ident is its own V2 route, not a host's voice."""
    import inspect

    from mammamiradio.audio import tts

    state = _make_state()
    config = _elevenlabs_ident_config(tmp_path)
    queue: asyncio.Queue[Segment] = asyncio.Queue(maxsize=8)
    imaging = MagicMock()
    imaging.pick_station_id_bed.side_effect = _fake_path

    with (
        patch(f"{PRODUCER_MODULE}.next_segment_type", return_value=SegmentType.STATION_ID),
        patch(f"{PRODUCER_MODULE}.synthesize", new_callable=AsyncMock, return_value=_fake_path()) as mock_synthesize,
        patch(f"{PRODUCER_MODULE}._make_imaging_lib", return_value=imaging),
        patch(f"{PRODUCER_MODULE}.mix_voice_with_sting", side_effect=_fake_path),
        patch(f"{PRODUCER_MODULE}.fetch_home_context", new_callable=AsyncMock),
    ):
        await _run_until_queued(queue, state, config)

    assert queue.get_nowait().type == SegmentType.STATION_ID
    assert mock_synthesize.call_args.args[1] == _ELEVENLABS_IDENT_VOICE
    kwargs = mock_synthesize.call_args.kwargs
    assert kwargs["engine"] == "elevenlabs"
    assert kwargs["edge_fallback_voice"] == _IDENT_EDGE_DOUBLE
    assert _HOST_TTS_FIELDS.isdisjoint(kwargs)
    # With no model passed, the router renders ElevenLabs V2 and its house settings.
    assert inspect.signature(tts.synthesize).parameters["elevenlabs_model"].default == "eleven_multilingual_v2"


@pytest.mark.asyncio
async def test_keyless_elevenlabs_ident_rescue_airs_its_edge_double_inside_the_cap(tmp_path, _keyless_edge_speech):
    """No key: the 3-second rescue sweeper still airs, on the ident's Edge double."""
    from mammamiradio.scheduling import producer

    state = _make_state()
    config = _elevenlabs_ident_config(tmp_path)
    imaging = MagicMock()
    imaging.pick_sweeper_sting.side_effect = _write_last_path

    with (
        patch(f"{PRODUCER_MODULE}._make_imaging_lib", return_value=imaging),
        patch(f"{PRODUCER_MODULE}.mix_voice_with_sting", side_effect=_write_last_path),
        patch(f"{PRODUCER_MODULE}.validate_segment_audio"),
    ):
        segment = await asyncio.wait_for(
            producer._build_recovery_sweeper_segment(config, state),
            timeout=producer.RECOVERY_SWEEPER_TIMEOUT_SECONDS,
        )

    assert segment.type == SegmentType.SWEEPER
    assert segment.path.exists()
    assert _keyless_edge_speech.edge_voices == [_IDENT_EDGE_DOUBLE]
    _keyless_edge_speech.cloud_client.assert_not_called()


@pytest.mark.asyncio
async def test_keyless_elevenlabs_ident_airs_after_restart_from_a_stopped_session(tmp_path, _keyless_edge_speech):
    """Post-restart: a session restored as stopped resumes, and its first ident airs on the Edge double."""
    state = _make_state()
    state.session_stopped = True
    config = _elevenlabs_ident_config(tmp_path)
    queue: asyncio.Queue[Segment] = asyncio.Queue(maxsize=8)
    imaging = MagicMock()
    imaging.pick_station_id_bed.side_effect = _write_station_bed
    produced: list[Segment] = []

    with (
        patch(f"{PRODUCER_MODULE}.next_segment_type", return_value=SegmentType.STATION_ID),
        patch(f"{PRODUCER_MODULE}._pick_canned_clip", return_value=None),
        patch(f"{PRODUCER_MODULE}._make_imaging_lib", return_value=imaging),
        patch(f"{PRODUCER_MODULE}.mix_voice_with_sting", side_effect=_write_last_path),
        patch(f"{PRODUCER_MODULE}.fetch_home_context", new_callable=AsyncMock),
    ):
        task = asyncio.create_task(run_producer(queue, state, config))
        try:
            await asyncio.sleep(0.05)
            state.session_stopped = False
            async with asyncio.timeout(5.0):
                while not any(item.type == SegmentType.STATION_ID for item in produced):
                    while not queue.empty():
                        produced.append(queue.get_nowait())
                    await asyncio.sleep(0.02)
        finally:
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass

    ident = next(item for item in produced if item.type == SegmentType.STATION_ID)
    assert ident.path.exists()
    assert _IDENT_EDGE_DOUBLE in _keyless_edge_speech.edge_voices
    _keyless_edge_speech.cloud_client.assert_not_called()


def _shipped_ident_config(tmp_path: Path):
    """The test config with the shipped radio.toml's ident route: free Edge, no double."""
    shipped = load_config(str(Path(__file__).resolve().parents[2] / "radio.toml")).sonic_brand
    config = _make_config()
    config.tmp_dir = tmp_path
    config.cache_dir = tmp_path
    config.sonic_brand.sweeper_voice = shipped.sweeper_voice
    config.sonic_brand.sweeper_engine = shipped.sweeper_engine
    config.sonic_brand.sweeper_edge_fallback_voice = shipped.sweeper_edge_fallback_voice
    return config


async def _rescue_sweeper(config, state) -> Segment:
    from mammamiradio.scheduling import producer

    imaging = MagicMock()
    imaging.pick_sweeper_sting.side_effect = _write_last_path
    with (
        patch(f"{PRODUCER_MODULE}._make_imaging_lib", return_value=imaging),
        patch(f"{PRODUCER_MODULE}.mix_voice_with_sting", side_effect=_write_last_path),
        patch(f"{PRODUCER_MODULE}.validate_segment_audio"),
    ):
        return await asyncio.wait_for(
            producer._build_recovery_sweeper_segment(config, state),
            timeout=producer.RECOVERY_SWEEPER_TIMEOUT_SECONDS,
        )


@pytest.mark.asyncio
async def test_shipped_edge_ident_rescue_airs_isabella_inside_the_cap(tmp_path, _keyless_edge_speech):
    """The shipped ident needs no key: the rescue sweeper airs Edge Isabella and builds no cloud client."""
    config = _shipped_ident_config(tmp_path)
    assert config.sonic_brand.sweeper_engine == "edge"

    segment = await _rescue_sweeper(config, _make_state())

    assert segment.type == SegmentType.SWEEPER
    assert segment.path.exists()
    assert _keyless_edge_speech.edge_voices == ["it-IT-IsabellaNeural"]
    _keyless_edge_speech.cloud_client.assert_not_called()


@pytest.mark.asyncio
async def test_shipped_edge_ident_airs_the_house_voice_when_isabella_fails(tmp_path, _keyless_edge_speech, monkeypatch):
    """Isabella failing is not dead air: the ident still airs, on the house voice, inside the cap."""
    import mammamiradio.audio.tts as tts_mod

    record = tts_mod.edge_tts.Communicate

    def _isabella_down(text, voice, **kwargs):
        communicate = record(text, voice, **kwargs)
        if voice == "it-IT-IsabellaNeural":
            communicate.save = AsyncMock(side_effect=ConnectionError("Isabella is down"))
        return communicate

    monkeypatch.setattr(tts_mod.edge_tts, "Communicate", _isabella_down)

    segment = await _rescue_sweeper(_shipped_ident_config(tmp_path), _make_state())

    assert segment.path.exists()
    assert _keyless_edge_speech.edge_voices == ["it-IT-IsabellaNeural", tts_mod._EDGE_DEFAULT_FALLBACK_VOICE]
    _keyless_edge_speech.cloud_client.assert_not_called()


@pytest.mark.asyncio
async def test_keyless_station_without_clips_cache_or_voices_airs_the_tone(tmp_path, _keyless_edge_speech, monkeypatch):
    """Empty fallback: nothing recorded or cached. The sweeper is tried, the tone airs and the voice fault shows."""
    import mammamiradio.audio.tts as tts_mod
    from mammamiradio.scheduling import producer

    offline = AsyncMock(side_effect=ConnectionError("offline"))
    monkeypatch.setattr(tts_mod.edge_tts, "Communicate", lambda *_args, **_kwargs: MagicMock(save=offline))
    for rung in ("_pick_recovery_clip", "select_norm_cache_rescue", "_get_last_music_file"):
        monkeypatch.setattr(producer, rung, MagicMock(return_value=None))

    segment = await producer._producer_error_recovery_segment(_make_state(), _shipped_ident_config(tmp_path))

    assert offline.await_count == 2 and tts_mod.edge_has_failed_voices()
    assert segment.path.exists() and segment.metadata["audio_source"] == "emergency_tone"


@pytest.mark.asyncio
async def test_time_check_uses_host_engine_for_tts():
    state = _make_state()
    config = _make_config()
    config.identity.station_name = "Radio Test"
    host = config.hosts[0]
    queue: asyncio.Queue[Segment] = asyncio.Queue(maxsize=8)
    imaging = MagicMock()
    imaging.pick_time_check_sting.side_effect = _fake_path

    with (
        patch(f"{PRODUCER_MODULE}.next_segment_type", return_value=SegmentType.TIME_CHECK),
        patch(f"{PRODUCER_MODULE}.random.choice", return_value=host),
        patch(f"{PRODUCER_MODULE}.synthesize", new_callable=AsyncMock, return_value=_fake_path()) as mock_synthesize,
        patch(f"{PRODUCER_MODULE}._make_imaging_lib", return_value=imaging),
        patch(f"{PRODUCER_MODULE}.concat_files", side_effect=_fake_path),
        patch(f"{PRODUCER_MODULE}.fetch_home_context", new_callable=AsyncMock),
    ):
        await _run_until_queued(queue, state, config)

    seg = queue.get_nowait()
    assert seg.type == SegmentType.TIME_CHECK
    assert "Radio Test" in mock_synthesize.call_args.args[0]
    kwargs = mock_synthesize.call_args.kwargs
    assert kwargs["engine"] == host.engine
    assert kwargs["edge_fallback_voice"] == host.edge_fallback_voice
    assert kwargs["elevenlabs_model"] == host.elevenlabs_model
    assert kwargs["delivery_profile"] == host.delivery_profile
    assert "delivery_cue" not in kwargs


@pytest.mark.asyncio
@pytest.mark.parametrize(("handoff", "quality_failure"), [(False, False), (True, False), (False, True)])
@pytest.mark.parametrize("lookahead", [False, True])
async def test_ad_promo_tag_uses_configured_ad_voice_engine(tmp_path, monkeypatch, handoff, quality_failure, lookahead):
    """The promo tag must not pass a cloud ad voice ID to edge-tts."""
    state = _make_state()
    config = _make_config()
    config.tmp_dir = config.cache_dir = tmp_path
    config.pacing.lookahead_segments = 2 if handoff else 1
    state.songs_since_ad = 7
    state.verbal_gag_ledger = MagicMock()
    state.verbal_gag_ledger.offer.return_value = ("gag-id", SimpleNamespace(text="The running joke."))
    if quality_failure:
        from mammamiradio.scheduling import producer

        _write_packaged_ad_bank(tmp_path)
        monkeypatch.setattr(producer, "_DEMO_ASSETS_DIR", tmp_path)
        producer._canned_clip_cache.clear()
    config.pacing.ad_spots_per_break = 1
    config.ads.voices = [
        AdVoice(
            name="L'Annunciatore",
            voice="elevenlabs-voice-id",
            engine="elevenlabs",
            edge_fallback_voice="it-IT-DiegoNeural",
            style="classic",
            role="hammer",
        )
    ]
    host = config.hosts[0]
    script = AdScript(
        brand=config.ads.brands[0].name,
        parts=[AdPart(type="voice", text="Compra subito.", role="hammer")],
        summary="Promo",
        format="classic_pitch",
        sonic=SonicWorld(),
        roles_used=["hammer"],
    )
    queue: asyncio.Queue[Segment] = asyncio.Queue(maxsize=8)
    prepared = _unit_prepared_handoff(tmp_path) if handoff else None
    if prepared:
        queue.put_nowait(prepared.music_segment)
    imaging = MagicMock()
    imaging.pick_ad_bumper.side_effect = _fake_path
    packaged_sfx = Path("/tmp/night-drive/sfx")
    packaged_beds = Path("/tmp/night-drive/beds")
    imaging.ad_sfx_dir.return_value = packaged_sfx
    imaging.ad_beds_dir.return_value = packaged_beds

    async def _same_intro_path(path, *_args, **_kwargs):
        if handoff:
            _args[1].write_bytes(b"crossfaded")
            return _args[1]
        return path

    async def _write_ad(*_args, **_kwargs):
        state.pending_callback_landed = True
        return script

    with (
        patch(f"{PRODUCER_MODULE}.next_segment_type", return_value=SegmentType.AD),
        patch(
            f"{SCRIPTWRITER_MODULE}.write_transition", new_callable=AsyncMock, return_value=(host, "Pubblicita.", None)
        ),
        patch(f"{SCRIPTWRITER_MODULE}.write_ad", new_callable=AsyncMock, side_effect=_write_ad) as mock_write_ad,
        patch(
            f"{PRODUCER_MODULE}._select_ad_creative",
            return_value=("classic_pitch", SonicWorld(), ["hammer"]),
        ),
        patch(f"{PRODUCER_MODULE}._try_crossfade", new_callable=AsyncMock, side_effect=_same_intro_path),
        patch(f"{PRODUCER_MODULE}._prepare_music_handoff", new_callable=AsyncMock, return_value=prepared),
        patch(
            f"{PRODUCER_MODULE}.validate_segment_audio",
            side_effect=AudioQualityError("rejected live mix") if quality_failure else None,
        ),
        patch(f"{PRODUCER_MODULE}.synthesize", new_callable=AsyncMock, return_value=_fake_path()) as mock_synthesize,
        patch(
            f"{PRODUCER_MODULE}.synthesize_ad",
            new_callable=AsyncMock,
            return_value=_fake_path(),
        ) as mock_synthesize_ad,
        patch(f"{PRODUCER_MODULE}._make_imaging_lib", return_value=imaging),
        patch(f"{PRODUCER_MODULE}.concat_files", side_effect=_fake_path),
        patch(f"{PRODUCER_MODULE}.fetch_home_context", new_callable=AsyncMock),
    ):
        await _run_until_queue_depth(queue, state, config, 2 if handoff else 1)

    if handoff:
        assert queue.get_nowait() is prepared.music_segment
    seg = queue.get_nowait()
    assert seg.type == SegmentType.AD
    assert bool(seg.metadata.get("packaged")) is quality_failure
    assert bool(state.handoff_reservations) is handoff
    assert state.ad_break_reservations
    assert state.songs_since_ad == 7 and not state.ad_history
    if lookahead:
        _queue_music_after_ad(queue, state)
    state.pending_callback_landed = False  # a later producer turn must not erase this ad's claim
    state.on_stream_segment_selected(seg)
    assert state.on_stream_segment_audible(seg) is True
    assert state.songs_since_ad == (2 if lookahead else 0) and len(state.ad_history) == 1
    assert not state.ad_break_reservations
    assert state.verbal_gag_ledger.mark_spoken.call_count == (0 if quality_failure else 1)
    # Normal Mode is English-led even though this station's identity language
    # is Italian.  The promo tag is selected through the shared fallback seam.
    promo_call = next(
        call for call in mock_synthesize.await_args_list if call.args[0] == "A word from our sponsors, amici."
    )
    assert promo_call.args[1] == "elevenlabs-voice-id"
    assert promo_call.kwargs["engine"] == "elevenlabs"
    assert promo_call.kwargs["edge_fallback_voice"] == "it-IT-DiegoNeural"
    assert mock_synthesize_ad.call_args.args[3] == packaged_sfx
    assert mock_synthesize_ad.call_args.kwargs["bed_assets_dir"] == packaged_beds
    assert mock_write_ad.await_args.kwargs["require_generated"] is True


@pytest.mark.asyncio
async def test_ad_break_requests_each_foreground_bumper_role_once():
    """A normal multi-spot break must not reuse one foreground bumper source."""
    state = _make_state()
    config = _make_config()
    config.pacing.ad_spots_per_break = 3
    host = config.hosts[0]
    script = AdScript(
        brand=config.ads.brands[0].name,
        parts=[AdPart(type="voice", text="Compra subito.", role="hammer")],
        summary="Promo",
        format="classic_pitch",
        sonic=SonicWorld(),
        roles_used=["hammer"],
    )
    queue: asyncio.Queue[Segment] = asyncio.Queue(maxsize=8)
    imaging = MagicMock()
    requested_roles: list[str] = []
    requested_files: list[tuple[str, str]] = []

    def _record_bumper(
        output_path: Path,
        _duration_sec: float = 1.5,
        *,
        role: str = "in",
    ) -> Path:
        requested_roles.append(role)
        requested_files.append((output_path.name, role))
        return output_path

    imaging.pick_ad_bumper.side_effect = _record_bumper
    imaging.ad_sfx_dir.return_value = None
    imaging.ad_beds_dir.return_value = None

    async def _same_intro_path(path, *_args, **_kwargs):
        return path

    with (
        patch(f"{PRODUCER_MODULE}.next_segment_type", return_value=SegmentType.AD),
        patch(
            f"{SCRIPTWRITER_MODULE}.write_transition",
            new_callable=AsyncMock,
            return_value=(host, "Pubblicita.", None),
        ),
        patch(f"{SCRIPTWRITER_MODULE}.write_ad", new_callable=AsyncMock, return_value=script),
        patch(f"{PRODUCER_MODULE}.random.random", return_value=0.0),
        patch(f"{PRODUCER_MODULE}._try_crossfade", new_callable=AsyncMock, side_effect=_same_intro_path),
        patch(f"{PRODUCER_MODULE}.synthesize", new_callable=AsyncMock, return_value=_fake_path()),
        patch(f"{PRODUCER_MODULE}.synthesize_ad", new_callable=AsyncMock, return_value=_fake_path()),
        patch(f"{PRODUCER_MODULE}._make_imaging_lib", return_value=imaging),
        patch(f"{PRODUCER_MODULE}.concat_files", side_effect=_fake_path),
        patch(f"{PRODUCER_MODULE}.fetch_home_context", new_callable=AsyncMock),
    ):
        await _run_until_queued(queue, state, config)

    segment = queue.get_nowait()
    assert segment.type == SegmentType.AD
    # The opening and mid bumpers render concurrently, so their call order is
    # not fixed. The closing bumper is built only after the spots.
    assert sorted(requested_roles) == ["in", "mid", "out"]
    assert requested_roles[-1] == "out"
    # The producer names each bumper file after its slot: bumper_<slot>_<id>.mp3
    role_by_slot = {name.split("_")[1]: role for name, role in requested_files}
    assert role_by_slot == {"in": "in", "mid": "mid", "out": "out"}
    assert len(set(requested_roles)) == len(requested_roles)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("spots", "mid_roll", "handoff", "promo_fails", "expected"),
    [
        pytest.param(
            3,
            0.0,
            False,
            False,
            {"adbreak_": "host-intro promo bumper-in spot-0 bumper-mid spot-1 spot-2 bumper-out host-outro"},
            id="mid-bumper-after-first-spot",
        ),
        pytest.param(
            3,
            0.99,
            False,
            False,
            {"adbreak_": "host-intro promo bumper-in spot-0 spot-1 spot-2 bumper-out host-outro"},
            id="no-mid-bumper",
        ),
        pytest.param(
            1,
            0.0,
            False,
            False,
            {"adbreak_": "host-intro promo bumper-in spot-0 bumper-out host-outro"},
            id="one-spot-gets-no-mid-bumper",
        ),
        pytest.param(
            3,
            0.99,
            False,
            True,
            {"adbreak_": "host-intro bumper-in spot-0 spot-1 spot-2 bumper-out host-outro"},
            id="failed-promo-is-left-out",
        ),
        pytest.param(
            3,
            0.0,
            True,
            False,
            {
                "adbreak_": "intro-over-song promo bumper-in spot-0 bumper-mid spot-1 spot-2 bumper-out host-outro",
                "adbreak_dry_": "host-intro promo bumper-in spot-0 bumper-mid spot-1 spot-2 bumper-out host-outro",
            },
            id="song-handoff-renders-both-versions",
        ),
    ],
)
async def test_ad_break_assembles_bumpers_around_the_spots(tmp_path, spots, mid_roll, handoff, promo_fails, expected):
    """The break plays the host intro and promo tag, the opening bumper, the spots
    in order with at most one mid bumper after the first, then the closing bumper
    and the host outro. A song handoff renders a crossfaded and a dry version."""
    state = _make_state()
    config = _make_config()
    config.tmp_dir = config.cache_dir = tmp_path
    config.pacing.ad_spots_per_break = spots
    config.pacing.lookahead_segments = 2 if handoff else 1
    host = config.hosts[0]
    queue: asyncio.Queue[Segment] = asyncio.Queue(maxsize=8)
    prepared = _unit_prepared_handoff(tmp_path) if handoff else None
    if prepared:
        queue.put_nowait(prepared.music_segment)
    imaging = MagicMock()
    imaging.pick_ad_bumper.side_effect = lambda output_path, *_args, **_kwargs: output_path
    imaging.ad_sfx_dir.return_value = None
    imaging.ad_beds_dir.return_value = None
    concat_inputs: dict[str, list[str]] = {}

    async def _write_ad(*_args, spot_index, **_kwargs):
        return AdScript(
            brand=config.ads.brands[0].name,
            parts=[AdPart(type="voice", text="Compra subito.", role="hammer")],
            summary=f"spot-{spot_index}",
            format="classic_pitch",
            sonic=SonicWorld(),
            roles_used=["hammer"],
        )

    async def _render_spot(script, *_args, **_kwargs):
        # Each spot's file is named after its script, never after call order.
        return tmp_path / f"{script.summary}.mp3"

    async def _synthesize(*_args, **kwargs):
        if promo_fails and kwargs.get("rate") == "+40%":  # only the promo tag uses this rate
            raise RuntimeError("promo voice unavailable")
        return _fake_path()

    async def _crossfade(path, *args, **_kwargs):
        if handoff:
            args[1].write_bytes(b"crossfaded")
            return args[1]
        return path

    def _record_concat(parts, output_path, *_args, **_kwargs):
        # A song handoff renders two versions of the break concurrently, so
        # record each concat by its output file instead of by call order.
        concat_inputs[Path(output_path).name] = [Path(part).name for part in parts]
        return output_path

    with (
        patch(f"{PRODUCER_MODULE}.next_segment_type", return_value=SegmentType.AD),
        patch(
            f"{SCRIPTWRITER_MODULE}.write_transition",
            new_callable=AsyncMock,
            return_value=(host, "Pubblicita.", None),
        ),
        patch(f"{SCRIPTWRITER_MODULE}.write_ad", new_callable=AsyncMock, side_effect=_write_ad),
        patch(f"{PRODUCER_MODULE}.random.random", return_value=mid_roll),
        patch(f"{PRODUCER_MODULE}._try_crossfade", new_callable=AsyncMock, side_effect=_crossfade),
        patch(f"{PRODUCER_MODULE}._prepare_music_handoff", new_callable=AsyncMock, return_value=prepared),
        patch(f"{PRODUCER_MODULE}.synthesize", new_callable=AsyncMock, side_effect=_synthesize),
        patch(f"{PRODUCER_MODULE}.synthesize_ad", new_callable=AsyncMock, side_effect=_render_spot),
        patch(f"{PRODUCER_MODULE}._make_imaging_lib", return_value=imaging),
        patch(f"{PRODUCER_MODULE}.concat_files", side_effect=_record_concat),
        patch(f"{PRODUCER_MODULE}.fetch_home_context", new_callable=AsyncMock),
    ):
        await _run_until_queue_depth(queue, state, config, 2 if handoff else 1)

    if prepared:
        assert queue.get_nowait() is prepared.music_segment
    segment = queue.get_nowait()
    assert segment.type == SegmentType.AD
    assert segment.metadata["spots"] == spots
    # A packaged fallback ad also reports one spot; this must be the live break.
    assert not segment.metadata.get("packaged")
    labels = {
        "ad_intro_": "host-intro",
        "ad_trans_": "intro-over-song",
        "promo_tag_": "promo",
        "bumper_in_": "bumper-in",
        "bumper_mid_": "bumper-mid",
        "bumper_out_": "bumper-out",
        "ad_outro_": "host-outro",
    }

    def _label(name: str) -> str:
        if name.startswith("spot-"):
            return name.removesuffix(".mp3")
        # An unexpected part keeps its file name, so a failure shows what it was.
        return next((label for prefix, label in labels.items() if name.startswith(prefix)), name)

    break_concats = {name: parts for name, parts in concat_inputs.items() if name.startswith("adbreak_")}
    assert len(break_concats) == len(expected)
    assembled = {
        ("adbreak_dry_" if name.startswith("adbreak_dry_") else "adbreak_"): [_label(part) for part in parts]
        for name, parts in break_concats.items()
    }
    assert assembled == {output: parts.split() for output, parts in expected.items()}


@pytest.mark.asyncio
async def test_ad_recipe_resolves_once_and_reaches_tts_renderer():
    """Official brand recipes cross the producer boundary without LLM SFX state."""
    from mammamiradio.audio.imaging import ResolvedAdRecipe

    state = _make_state()
    config = _make_config()
    config.pacing.ad_spots_per_break = 1
    config.ads.brands = [AdBrand(name="Vittoria", tagline="Sempre avanti", sonic_recipe="stadium_win")]
    config.ads.voices = [AdVoice(name="Ann", voice="it-IT-DiegoNeural", style="warm", role="hammer")]
    sonic = SonicWorld(recipe_id="stadium_win", transition_motif="", sonic_signature="")
    recipe = ResolvedAdRecipe(id="stadium_win", bed_path=None, bed_gain_db=0.0, cues=())
    script = AdScript(
        brand="Vittoria",
        summary="A winner",
        parts=[AdPart(type="voice", text="Una vittoria.", role="hammer")],
        sonic=sonic,
    )
    queue: asyncio.Queue[Segment] = asyncio.Queue(maxsize=8)
    imaging = MagicMock()
    imaging.pick_ad_bumper.side_effect = _fake_path
    imaging.ad_sfx_dir.return_value = Path("/tmp/recorded-sfx")
    imaging.ad_beds_dir.return_value = Path("/tmp/recorded-beds")
    imaging.resolve_ad_recipe.return_value = recipe

    async def _same_intro(path, *_args, **_kwargs):
        return path

    with (
        patch(f"{PRODUCER_MODULE}.next_segment_type", return_value=SegmentType.AD),
        patch(f"{SCRIPTWRITER_MODULE}.write_ad", new_callable=AsyncMock, return_value=script),
        patch(
            f"{PRODUCER_MODULE}._select_ad_creative",
            return_value=("classic_pitch", sonic, ["hammer"]),
        ),
        patch(f"{PRODUCER_MODULE}._try_crossfade", new_callable=AsyncMock, side_effect=_same_intro),
        patch(
            f"{PRODUCER_MODULE}.synthesize_ad", new_callable=AsyncMock, return_value=_fake_path()
        ) as mock_synthesize_ad,
        patch(f"{PRODUCER_MODULE}.synthesize", new_callable=AsyncMock, return_value=_fake_path()),
        patch(f"{PRODUCER_MODULE}._make_imaging_lib", return_value=imaging),
        patch(f"{PRODUCER_MODULE}.concat_files", side_effect=_fake_path),
        patch(f"{PRODUCER_MODULE}.fetch_home_context", new_callable=AsyncMock),
    ):
        await _run_until_queued(queue, state, config)

    imaging.resolve_ad_recipe.assert_called_once()
    assert mock_synthesize_ad.call_args.kwargs["recipe"] is recipe


async def _render_two_spot_recipe_break(recipes, *, core_foreground_source_ids=()):
    """Return the concrete recipes handed to each ad renderer in one break."""
    state = _make_state()
    config = _make_config()
    config.pacing.ad_spots_per_break = 2
    host = config.hosts[0]
    brands = [
        AdBrand(name="Prima", tagline="Prima", sonic_recipe="first"),
        AdBrand(name="Seconda", tagline="Seconda", sonic_recipe="second"),
    ]
    config.ads.brands = brands
    voice_map = {"hammer": config.ads.voices[0]}
    sonics = [
        SonicWorld(recipe_id="first", transition_motif="", sonic_signature=""),
        SonicWorld(recipe_id="second", transition_motif="", sonic_signature=""),
    ]
    selections = [
        (brands[0], "classic_pitch", sonics[0], voice_map),
        (brands[1], "classic_pitch", sonics[1], voice_map),
    ]
    scripts = [
        AdScript(
            brand=brand.name,
            parts=[AdPart(type="voice", text=f"{brand.name} parla.", role="hammer")],
            summary=brand.name,
            format="classic_pitch",
            sonic=sonic,
            roles_used=["hammer"],
        )
        for brand, sonic in zip(brands, sonics, strict=True)
    ]
    queue: asyncio.Queue[Segment] = asyncio.Queue(maxsize=8)
    imaging = MagicMock()
    imaging.pick_ad_bumper.side_effect = _fake_path
    imaging.ad_sfx_dir.return_value = None
    imaging.ad_beds_dir.return_value = None
    imaging.resolve_ad_recipe.side_effect = recipes
    imaging.core_break_foreground_source_ids.return_value = core_foreground_source_ids

    async def _same_intro(path, *_args, **_kwargs):
        return path

    with (
        patch(f"{PRODUCER_MODULE}.next_segment_type", return_value=SegmentType.AD),
        patch(f"{PRODUCER_MODULE}._select_safe_ad_spot", side_effect=selections),
        patch(
            f"{SCRIPTWRITER_MODULE}.write_transition",
            new_callable=AsyncMock,
            return_value=(host, "Pubblicita.", None),
        ),
        patch(f"{SCRIPTWRITER_MODULE}.write_ad", new_callable=AsyncMock, side_effect=scripts),
        patch(f"{PRODUCER_MODULE}.random.random", return_value=1.0),
        patch(f"{PRODUCER_MODULE}._try_crossfade", new_callable=AsyncMock, side_effect=_same_intro),
        patch(f"{PRODUCER_MODULE}.synthesize", new_callable=AsyncMock, return_value=_fake_path()),
        patch(
            f"{PRODUCER_MODULE}.synthesize_ad",
            new_callable=AsyncMock,
            return_value=_fake_path(),
        ) as mock_synthesize_ad,
        patch(f"{PRODUCER_MODULE}._make_imaging_lib", return_value=imaging),
        patch(f"{PRODUCER_MODULE}.concat_files", side_effect=_fake_path),
        patch(f"{PRODUCER_MODULE}.fetch_home_context", new_callable=AsyncMock),
    ):
        await _run_until_queued(queue, state, config)

    segment = queue.get_nowait()
    assert segment.type == SegmentType.AD
    assert segment.metadata["brands"] == ["Prima", "Seconda"]
    assert [call.args[0].brand for call in mock_synthesize_ad.await_args_list] == ["Prima", "Seconda"]
    return [call.kwargs["recipe"] for call in mock_synthesize_ad.await_args_list]


@pytest.mark.asyncio
async def test_ad_break_suppresses_only_later_recipe_cues_with_repeated_foreground_sources():
    """Two spots keep their copy/beds while the later repeated recording is removed."""
    from mammamiradio.audio.imaging import ResolvedAdRecipe, ResolvedRecipeCue

    first = ResolvedAdRecipe(
        id="first",
        bed_path=Path("/tmp/first-bed.mp3"),
        bed_gain_db=-22.0,
        cues=(
            ResolvedRecipeCue(
                "intro",
                Path("/tmp/shared-first.mp3"),
                -10.0,
                0.5,
                source_ids=("shared-recording",),
            ),
        ),
    )
    second = ResolvedAdRecipe(
        id="second",
        bed_path=Path("/tmp/second-bed.mp3"),
        bed_gain_db=-21.0,
        cues=(
            ResolvedRecipeCue(
                "intro",
                Path("/tmp/shared-later.mp3"),
                -10.0,
                0.5,
                source_ids=("shared-recording",),
            ),
            ResolvedRecipeCue(
                "outro",
                Path("/tmp/fresh-later.mp3"),
                -12.0,
                0.5,
                source_ids=("fresh-recording",),
            ),
        ),
    )

    rendered_recipes = await _render_two_spot_recipe_break([first, second])

    assert rendered_recipes[0] is first
    assert rendered_recipes[1].bed_path == second.bed_path
    assert [cue.asset_path.name for cue in rendered_recipes[1].cues] == ["fresh-later.mp3"]


@pytest.mark.asyncio
async def test_ad_break_suppresses_recipe_cues_that_repeat_core_bumpers_or_transitions():
    """Core in/mid/out and boundary foregrounds reserve their sources before spots."""
    from mammamiradio.audio.imaging import ResolvedAdRecipe, ResolvedRecipeCue

    conflicting = ResolvedAdRecipe(
        id="first",
        bed_path=Path("/tmp/first-bed.mp3"),
        bed_gain_db=-22.0,
        cues=(
            ResolvedRecipeCue(
                "intro",
                Path("/tmp/core-repeat.mp3"),
                -10.0,
                0.5,
                source_ids=("core-transition",),
            ),
        ),
    )
    fresh = ResolvedAdRecipe(
        id="second",
        bed_path=None,
        bed_gain_db=0.0,
        cues=(
            ResolvedRecipeCue(
                "outro",
                Path("/tmp/fresh.mp3"),
                -11.0,
                0.5,
                source_ids=("fresh-recording",),
            ),
        ),
    )

    rendered = await _render_two_spot_recipe_break(
        [conflicting, fresh],
        core_foreground_source_ids=("core-transition",),
    )

    assert rendered[0].bed_path == conflicting.bed_path
    assert rendered[0].cues == ()
    assert rendered[1] is fresh


@pytest.mark.asyncio
async def test_ad_break_preserves_non_overlapping_recipe_cues():
    """Unique foreground recordings cross the producer boundary unchanged."""
    from mammamiradio.audio.imaging import ResolvedAdRecipe, ResolvedRecipeCue

    first = ResolvedAdRecipe(
        id="first",
        bed_path=None,
        bed_gain_db=0.0,
        cues=(
            ResolvedRecipeCue(
                "intro",
                Path("/tmp/first.mp3"),
                -10.0,
                0.5,
                source_ids=("first-recording",),
            ),
        ),
    )
    second = ResolvedAdRecipe(
        id="second",
        bed_path=None,
        bed_gain_db=0.0,
        cues=(
            ResolvedRecipeCue(
                "outro",
                Path("/tmp/second.mp3"),
                -11.0,
                0.5,
                source_ids=("second-recording",),
            ),
        ),
    )

    rendered_recipes = await _render_two_spot_recipe_break([first, second])

    assert rendered_recipes == [first, second]
    assert rendered_recipes[0] is first
    assert rendered_recipes[1] is second


@pytest.mark.asyncio
async def test_unresolved_ad_recipe_restores_legacy_sonic_mode_before_writing():
    """Configured recipe IDs suppress accents only after they actually resolve."""
    state = _make_state()
    config = _make_config()
    config.pacing.ad_spots_per_break = 1
    config.ads.brands = [AdBrand(name="Vittoria", tagline="Sempre avanti", sonic_recipe="stadium_win")]
    config.ads.voices = [AdVoice(name="Ann", voice="it-IT-DiegoNeural", style="warm", role="hammer")]
    configured_sonic = SonicWorld(
        recipe_id="stadium_win",
        transition_motif="whoosh",
        sonic_signature="ice_clink+startup_synth",
    )
    fallback_script = AdScript(
        brand="Vittoria",
        summary="A winner",
        parts=[AdPart(type="voice", text="Una vittoria.", role="hammer")],
        sonic=SonicWorld(transition_motif="whoosh", sonic_signature="ice_clink+startup_synth"),
    )
    queue: asyncio.Queue[Segment] = asyncio.Queue(maxsize=8)
    imaging = MagicMock()
    imaging.pick_ad_bumper.side_effect = _fake_path
    imaging.ad_sfx_dir.return_value = Path("/tmp/recorded-sfx")
    imaging.ad_beds_dir.return_value = Path("/tmp/recorded-beds")
    imaging.resolve_ad_recipe.return_value = None

    async def _same_intro(path, *_args, **_kwargs):
        return path

    with (
        patch(f"{PRODUCER_MODULE}.next_segment_type", return_value=SegmentType.AD),
        patch(f"{SCRIPTWRITER_MODULE}.write_ad", new_callable=AsyncMock, return_value=fallback_script) as write_ad,
        patch(
            f"{PRODUCER_MODULE}._select_ad_creative",
            return_value=("classic_pitch", configured_sonic, ["hammer"]),
        ),
        patch(f"{PRODUCER_MODULE}._try_crossfade", new_callable=AsyncMock, side_effect=_same_intro),
        patch(f"{PRODUCER_MODULE}.synthesize_ad", new_callable=AsyncMock, return_value=_fake_path()) as synthesize_ad,
        patch(f"{PRODUCER_MODULE}.synthesize", new_callable=AsyncMock, return_value=_fake_path()),
        patch(f"{PRODUCER_MODULE}._make_imaging_lib", return_value=imaging),
        patch(f"{PRODUCER_MODULE}.concat_files", side_effect=_fake_path),
        patch(f"{PRODUCER_MODULE}.fetch_home_context", new_callable=AsyncMock),
    ):
        await _run_until_queued(queue, state, config)

    rendered_sonic = write_ad.call_args.kwargs["sonic"]
    assert rendered_sonic.recipe_id == ""
    assert rendered_sonic.transition_motif == "whoosh"
    assert rendered_sonic.sonic_signature == "ice_clink+startup_synth"
    assert synthesize_ad.call_args.kwargs["recipe"] is None


@pytest.mark.asyncio
async def test_ad_promo_failure_removes_partial_file_and_queues_break(tmp_path):
    """A failed optional promo tag cannot leak its partially written destination."""
    state = _make_state()
    config = _make_config()
    config.tmp_dir = tmp_path
    config.pacing.ad_spots_per_break = 1
    host = config.hosts[0]
    script = AdScript(
        brand=config.ads.brands[0].name,
        parts=[AdPart(type="voice", text="Compra subito.", role="hammer")],
        summary="Promo",
        format="classic_pitch",
        sonic=SonicWorld(),
        roles_used=["hammer"],
    )
    queue: asyncio.Queue[Segment] = asyncio.Queue(maxsize=8)
    imaging = MagicMock()
    imaging.pick_ad_bumper.side_effect = _fake_path
    imaging.ad_sfx_dir.return_value = None
    imaging.ad_beds_dir.return_value = None

    async def _same_intro_path(path, *_args, **_kwargs):
        return path

    async def _write_then_fail_promo(text, _voice, output_path, **_kwargs):
        # The promo compliance tag is the only intro synthesize call sped up to
        # +40%; the exact spoken text is mode-dependent (_select_ad_promo_tag).
        if _kwargs.get("rate") == "+40%":
            output_path.write_bytes(b"partial promo")
            raise RuntimeError("promo synthesis failed after publication")
        return output_path

    with (
        patch(f"{PRODUCER_MODULE}.next_segment_type", return_value=SegmentType.AD),
        patch(
            f"{SCRIPTWRITER_MODULE}.write_transition", new_callable=AsyncMock, return_value=(host, "Pubblicita.", None)
        ),
        patch(f"{SCRIPTWRITER_MODULE}.write_ad", new_callable=AsyncMock, return_value=script),
        patch(
            f"{PRODUCER_MODULE}._select_ad_creative",
            return_value=("classic_pitch", SonicWorld(), ["hammer"]),
        ),
        patch(f"{PRODUCER_MODULE}._try_crossfade", new_callable=AsyncMock, side_effect=_same_intro_path),
        patch(f"{PRODUCER_MODULE}.synthesize", new_callable=AsyncMock, side_effect=_write_then_fail_promo),
        patch(f"{PRODUCER_MODULE}.synthesize_ad", new_callable=AsyncMock, return_value=_fake_path()),
        patch(f"{PRODUCER_MODULE}._make_imaging_lib", return_value=imaging),
        patch(f"{PRODUCER_MODULE}.concat_files", side_effect=_fake_path),
        patch(f"{PRODUCER_MODULE}.fetch_home_context", new_callable=AsyncMock),
    ):
        await _run_until_queued(queue, state, config)

    assert queue.get_nowait().type == SegmentType.AD
    assert list(tmp_path.glob("promo_tag_*.mp3")) == []


# ---------------------------------------------------------------------------
# Error recovery — recovery sweeper fallback
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_error_recovery_queues_recovery_sweeper():
    """When download_track raises, producer inserts a recovery sweeper before emergency tone."""
    state = _make_state()
    config = _make_config()
    queue: asyncio.Queue[Segment] = asyncio.Queue(maxsize=8)
    recovery = Segment(
        type=SegmentType.SWEEPER,
        path=_fake_path(),
        metadata={"type": "sweeper", "rescue": True, "error_recovery": True, "title": "Recovery sweeper"},
    )

    with (
        patch(f"{PRODUCER_MODULE}.next_segment_type", return_value=SegmentType.MUSIC),
        patch(f"{PRODUCER_MODULE}.download_track", new_callable=AsyncMock, side_effect=RuntimeError("network down")),
        patch(f"{PRODUCER_MODULE}._pick_canned_clip", return_value=None),
        patch(f"{PRODUCER_MODULE}.select_norm_cache_rescue", return_value=None),
        patch(f"{PRODUCER_MODULE}._build_recovery_sweeper_segment", new_callable=AsyncMock, return_value=recovery),
        patch(
            f"{PRODUCER_MODULE}.generate_silence",
            side_effect=AssertionError("silence should never be a producer recovery fallback"),
            create=True,
        ) as mock_silence,
        patch(f"{PRODUCER_MODULE}.fetch_home_context", new_callable=AsyncMock),
    ):
        await _run_until_queued(queue, state, config)

    assert queue.qsize() >= 1
    seg = queue.get_nowait()
    mock_silence.assert_not_called()
    assert seg.type == SegmentType.SWEEPER
    assert seg.metadata.get("title") == "Recovery sweeper"
    assert seg.metadata.get("rescue") is True
    assert state.failed_segments >= 1


@pytest.mark.asyncio
async def test_unavailable_marker_exhaustion_queues_recovery_sweeper(tmp_path):
    """A tiny unavailable marker must enter recovery once it denies the final track."""
    from mammamiradio.playlist import downloader
    from mammamiradio.playlist.downloader import clear_rejected_cache_keys, is_rejected_cache_key

    state = _make_state()
    state.playlist = state.playlist[:1]
    config = _make_config()
    config.tmp_dir = tmp_path
    config.cache_dir = tmp_path
    queue: asyncio.Queue[Segment] = asyncio.Queue(maxsize=8)
    marker = tmp_path / f"_failed_{state.playlist[0].cache_key}.mp3"
    marker.write_text("yt-dlp unavailable")
    recovery = Segment(
        type=SegmentType.SWEEPER,
        path=_fake_path(),
        metadata={"type": "sweeper", "rescue": True, "error_recovery": True, "title": "Recovery sweeper"},
    )

    clear_rejected_cache_keys()
    try:
        with (
            patch(f"{PRODUCER_MODULE}.next_segment_type", return_value=SegmentType.MUSIC),
            patch(f"{PRODUCER_MODULE}.download_track", new_callable=AsyncMock, return_value=marker),
            patch(f"{PRODUCER_MODULE}.validate_download", wraps=downloader.validate_download),
            patch(f"{PRODUCER_MODULE}._pick_canned_clip", return_value=None),
            patch(f"{PRODUCER_MODULE}.select_norm_cache_rescue", return_value=None),
            patch(f"{PRODUCER_MODULE}._get_last_music_file", return_value=None),
            patch(f"{PRODUCER_MODULE}._build_recovery_sweeper_segment", new_callable=AsyncMock, return_value=recovery),
            patch(f"{PRODUCER_MODULE}.fetch_home_context", new_callable=AsyncMock),
        ):
            await _run_until_queued(queue, state, config)

        assert is_rejected_cache_key(state.playlist[0].cache_key)
        segment = queue.get_nowait()
        assert segment is recovery
        assert segment.metadata["rescue"] is True
    finally:
        clear_rejected_cache_keys()


@pytest.mark.asyncio
async def test_source_switch_discards_stale_music_segment(tmp_path):
    """A source switch should invalidate any in-flight music from the previous playlist."""
    old_track = Track(title="Old Song", artist="Old Artist", duration_ms=200_000, spotify_id="old1")
    new_track = Track(title="New Song", artist="New Artist", duration_ms=200_000, spotify_id="new1")
    state = StationState(playlist=[old_track], listeners_active=1)
    config = _make_config()
    config.tmp_dir = tmp_path
    config.cache_dir = tmp_path
    queue: asyncio.Queue[Segment] = asyncio.Queue(maxsize=8)

    first_download_started = asyncio.Event()
    allow_first_download = asyncio.Event()
    second_download_started = asyncio.Event()
    source_audio = tmp_path / "source.mp3"
    source_audio.write_bytes(b"fake audio")
    download_calls = 0

    async def fake_download(track, cache_dir, music_dir=None, **_kwargs):
        nonlocal download_calls
        download_calls += 1
        if download_calls == 1:
            assert track == old_track
            first_download_started.set()
            await allow_first_download.wait()
            return source_audio
        assert track == new_track
        second_download_started.set()
        await asyncio.Event().wait()

    def fake_normalize(src: Path, dst: Path, *_args, **_kwargs) -> None:
        dst.write_bytes(Path(src).read_bytes())

    with (
        patch(f"{PRODUCER_MODULE}.next_segment_type", return_value=SegmentType.MUSIC),
        patch(f"{PRODUCER_MODULE}.download_track", new_callable=AsyncMock, side_effect=fake_download),
        patch(f"{PRODUCER_MODULE}.normalize", side_effect=fake_normalize),
        patch(f"{PRODUCER_MODULE}.fetch_home_context", new_callable=AsyncMock),
    ):
        task = asyncio.create_task(run_producer(queue, state, config))
        try:
            await asyncio.wait_for(first_download_started.wait(), timeout=1.0)
            state.switch_playlist(
                [new_track],
                PlaylistSource(kind="playlist", source_id="new", label="New Source"),
            )
            allow_first_download.set()
            await asyncio.wait_for(second_download_started.wait(), timeout=1.0)
            assert queue.empty()
            assert len(state.played_tracks) == 0
            assert state.source_readiness.entries["charts"].playable == 0
            assert state.source_readiness.entries["charts"].failure == ""
        finally:
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass


@pytest.mark.asyncio
@pytest.mark.parametrize("fresh_continuity", [False, True], ids=["assetless", "fresh-runway"])
async def test_on_air_listener_promise_retries_after_source_switch(tmp_path, fresh_continuity):
    """The audible dedication owns its song across an in-flight source cutover."""
    from mammamiradio.core.models import (
        LISTENER_REQUEST_DEDICATION_QUEUE_ID_KEY,
        LISTENER_REQUEST_HANDOFF_TOKEN_KEY,
    )
    from mammamiradio.scheduling.producer import RenderedMusicTrack
    from mammamiradio.web.streamer import _apply_loaded_source

    seed = Track(title="Seed Song", artist="Seed Artist", duration_ms=180_000, spotify_id="seed1")
    requested = Track(
        title="Promised Song",
        artist="Requested Artist",
        duration_ms=200_000,
        spotify_id="promise1",
    )
    replacement = Track(
        title="New Source Song",
        artist="New Artist",
        duration_ms=190_000,
        spotify_id="new-source1",
    )
    state = StationState(
        playlist=[seed, requested],
        listeners_active=1,
        home_authorization=HomeAuthorization.legacy(SYNTHETIC_BINDINGS),
    )
    config = _make_config()
    config.tmp_dir = tmp_path
    config.cache_dir = tmp_path
    assert config.pacing.lookahead_segments == 1
    queue: asyncio.Queue[Segment] = asyncio.Queue(maxsize=2)
    skip_event = asyncio.Event()
    app_state = SimpleNamespace(
        queue=queue,
        station_state=state,
        config=config,
        skip_event=skip_event,
    )
    request = SimpleNamespace(app=SimpleNamespace(state=app_state))

    state.set_pinned_track(seed)
    first_promise_render_started = asyncio.Event()
    release_first_promise_render = asyncio.Event()
    retry_render_started = asyncio.Event()
    release_retry_render = asyncio.Event()
    promised_render_count = 0
    rendered_tracks: list[Track] = []

    async def fake_render(track, *_args, **_kwargs):
        nonlocal promised_render_count
        rendered_tracks.append(track)
        if track is requested:
            promised_render_count += 1
            if promised_render_count == 1:
                first_promise_render_started.set()
                await release_first_promise_render.wait()
            else:
                retry_render_started.set()
                await release_retry_render.wait()
        path = tmp_path / f"render-{len(rendered_tracks)}.mp3"
        path.write_bytes(track.display.encode())
        return RenderedMusicTrack(track=track, path=path, cache_path=path, cache_hit=True)

    fresh_path = tmp_path / "fresh-continuity.mp3"
    fresh_path.write_bytes(b"fresh continuity")
    fresh = Segment(
        type=SegmentType.BANTER,
        path=fresh_path,
        duration_sec=20.0,
        metadata={
            "queue_id": "fresh-continuity-q",
            "title": "Fresh continuity",
            "continuity_reservation": True,
        },
        ephemeral=False,
    )
    drain_bridge = AsyncMock(return_value=True)
    producer_task = None
    with (
        patch(f"{PRODUCER_MODULE}.next_segment_type", return_value=SegmentType.MUSIC),
        patch(f"{PRODUCER_MODULE}._render_music_track", new_callable=AsyncMock, side_effect=fake_render),
        patch(f"{PRODUCER_MODULE}._probe_segment_duration", return_value=180.0),
        patch(f"{PRODUCER_MODULE}._apply_egress", new_callable=AsyncMock, side_effect=lambda segment, *_: segment),
        patch(f"{PRODUCER_MODULE}._prefetch_next", new_callable=AsyncMock),
        patch(f"{PRODUCER_MODULE}._queue_drain_recovery_bridge", drain_bridge),
        patch(f"{PRODUCER_MODULE}.fetch_home_context", new_callable=AsyncMock),
        patch(
            "mammamiradio.web.streamer._continuity_reservation_segments",
            return_value=[fresh] if fresh_continuity else [],
        ),
    ):
        producer_task = asyncio.create_task(run_producer(queue, state, config))
        try:
            deadline = asyncio.get_running_loop().time() + 3.0
            while queue.qsize() < config.pacing.lookahead_segments:
                if asyncio.get_running_loop().time() > deadline:
                    raise TimeoutError("Seed segment did not fill the structural lookahead window")
                await asyncio.sleep(0.01)
            assert next(iter(queue._queue)).metadata["title_only"] == seed.title

            dedication_queue_id = "on-air-dedication-q"
            assert state.arm_listener_request_handoff(
                {"request_id": "source-switch-active-handoff"},
                requested,
                dedication_queue_id=dedication_queue_id,
            )
            state.force_listener_request_handoff_music()
            token = state.listener_request_handoff.token

            await asyncio.wait_for(first_promise_render_started.wait(), timeout=3.0)
            seed_segment = queue.get_nowait()
            queue.task_done()
            state.queued_segments.clear()
            state.now_streaming = {
                "type": SegmentType.BANTER.value,
                "label": "Listener dedication",
                "started": time.time(),
                "metadata": {"queue_id": dedication_queue_id, "title": "Listener dedication"},
            }
            active_before_switch = state.listener_request_handoff
            assert active_before_switch is not None
            assert active_before_switch.pin_revision is not None
            assert active_before_switch.force_next_revision is not None
            old_pin_revision = active_before_switch.pin_revision
            old_force_revision = active_before_switch.force_next_revision
            old_source_revision = state.source_revision
            old_continuity_epoch = state.continuity_epoch

            result = _apply_loaded_source(
                request,
                [replacement],
                PlaylistSource(kind="url", source_id="new-source", label="New source"),
            )

            assert result["skipped"] is False
            assert not skip_event.is_set()
            assert queue.empty()
            assert state.continuity_slot is (fresh if fresh_continuity else None)
            assert state.source_revision > old_source_revision
            assert (state.continuity_epoch > old_continuity_epoch) is fresh_continuity
            restored = state.listener_request_handoff
            assert restored is not None
            assert restored.token == token
            assert restored.track is requested
            assert restored.dedication_queue_id == dedication_queue_id
            assert restored.pin_revision is None
            assert restored.force_next_revision is not None
            assert restored.force_next_revision > old_force_revision
            assert restored.music_selection_exclusive is True
            assert restored.borrowed_pin_clear_revision is None
            assert restored.borrowed_force_clear_revision is None
            assert state.force_next is SegmentType.MUSIC

            # The dedication may finish before the stale render unwinds. Its
            # still-owned retry must remain ahead of another producer bridge.
            state.now_streaming = {
                "type": SegmentType.BANTER.value,
                "label": "Fallback audio",
                "started": time.time(),
                "metadata": {"queue_id": "post-dedication-fallback-q"},
            }
            release_first_promise_render.set()
            await asyncio.wait_for(retry_render_started.wait(), timeout=3.0)
            retrying = state.listener_request_handoff
            assert retrying is not None
            assert retrying.token == token
            assert retrying.pin_revision is not None
            assert retrying.pin_revision > old_pin_revision
            assert retrying.force_next_revision == restored.force_next_revision
            assert retrying.music_selection_exclusive is True
            drain_bridge.assert_not_awaited()

            release_retry_render.set()
            deadline = asyncio.get_running_loop().time() + 3.0
            while token not in state.listener_request_admitted_reservations:
                if asyncio.get_running_loop().time() > deadline:
                    raise TimeoutError("Retried promise did not reach queue admission")
                await asyncio.sleep(0.01)

            assert state.listener_request_handoff is None
            assert queue.qsize() == config.pacing.lookahead_segments
            (promised,) = list(queue._queue)
            assert promised.type is SegmentType.MUSIC
            assert promised.metadata["title_only"] == requested.title
            assert promised.metadata[LISTENER_REQUEST_HANDOFF_TOKEN_KEY] == token
            assert promised.metadata[LISTENER_REQUEST_DEDICATION_QUEUE_ID_KEY] == dedication_queue_id
            assert state.discard_by_reason[GenerationWasteReason.STALE_SOURCE] == 1
            assert state.continuity_slot is (fresh if fresh_continuity else None)
            assert rendered_tracks == [seed, requested, requested]
            assert seed_segment.metadata["title_only"] == seed.title
        finally:
            release_first_promise_render.set()
            release_retry_render.set()
            producer_task.cancel()
            try:
                await producer_task
            except asyncio.CancelledError:
                pass


@pytest.mark.asyncio
async def test_stopped_session_discards_finished_segment_without_advancing_state(tmp_path):
    """A segment finished after /stop should be dropped without mutating playback state."""
    track = Track(title="Late Song", artist="Late Artist", duration_ms=200_000, spotify_id="late1")
    state = StationState(playlist=[track], listeners_active=1)
    config = _make_config()
    config.tmp_dir = tmp_path
    config.cache_dir = tmp_path
    queue: asyncio.Queue[Segment] = asyncio.Queue(maxsize=8)

    download_started = asyncio.Event()
    allow_download_finish = asyncio.Event()
    source_audio = tmp_path / "source.mp3"
    source_audio.write_bytes(b"fake audio")

    async def fake_download(*_args, **_kwargs):
        download_started.set()
        await allow_download_finish.wait()
        return source_audio

    def fake_normalize(src: Path, dst: Path, *_args, **_kwargs) -> None:
        dst.write_bytes(Path(src).read_bytes())

    with (
        patch(f"{PRODUCER_MODULE}.next_segment_type", return_value=SegmentType.MUSIC),
        patch(f"{PRODUCER_MODULE}.download_track", new_callable=AsyncMock, side_effect=fake_download),
        patch(f"{PRODUCER_MODULE}.normalize", side_effect=fake_normalize),
        patch(f"{PRODUCER_MODULE}.fetch_home_context", new_callable=AsyncMock),
    ):
        task = asyncio.create_task(run_producer(queue, state, config))
        try:
            await asyncio.wait_for(download_started.wait(), timeout=1.0)
            state.session_stopped = True
            allow_download_finish.set()
            await asyncio.sleep(0.1)
            assert queue.empty()
            assert len(state.played_tracks) == 0
            assert state.segments_produced == 0
        finally:
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass


@pytest.mark.asyncio
async def test_stopped_session_remains_stopped_until_resume(tmp_path):
    """Producer should not clear a stopped session on its own."""
    state = _make_state()
    state.session_stopped = True
    state.now_streaming = {
        "type": "stopped",
        "label": "Session stopped",
        "started": time.time() - 60.0,
    }
    config = _make_config()
    config.tmp_dir = tmp_path
    config.cache_dir = tmp_path
    queue: asyncio.Queue[Segment] = asyncio.Queue(maxsize=8)
    source_audio = tmp_path / "source.mp3"
    source_audio.write_bytes(b"fake audio")

    def fake_normalize(src: Path, dst: Path, *_args, **_kwargs) -> None:
        dst.write_bytes(Path(src).read_bytes())

    with (
        patch(f"{PRODUCER_MODULE}.next_segment_type", return_value=SegmentType.MUSIC),
        patch(f"{PRODUCER_MODULE}.download_track", new_callable=AsyncMock, return_value=source_audio),
        patch(f"{PRODUCER_MODULE}.normalize", side_effect=fake_normalize),
        patch(f"{PRODUCER_MODULE}.fetch_home_context", new_callable=AsyncMock),
    ):
        task = asyncio.create_task(run_producer(queue, state, config))
        try:
            await asyncio.sleep(1.2)
            assert state.session_stopped is True
            assert state.now_streaming["type"] == "stopped"
            assert queue.empty()
        finally:
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass


@pytest.mark.asyncio
async def test_chart_refresh_waits_full_interval_after_startup():
    """Producer must not trigger chart refresh immediately after startup."""
    state = _make_state()
    state.playlist_source = PlaylistSource(kind="charts", source_id="it", label="Italian charts")
    config = _make_config()
    config.pacing.lookahead_segments = 1
    queue: asyncio.Queue[Segment] = asyncio.Queue(maxsize=8)
    await queue.put(
        Segment(
            type=SegmentType.BANTER,
            path=Path("/tmp/mammamiradio_test/seed.mp3"),
            metadata={"type": "banter"},
        )
    )

    fake_loop = MagicMock()
    fake_loop.time.return_value = 10_000.0

    with (
        patch(f"{PRODUCER_MODULE}.asyncio.get_running_loop", return_value=fake_loop),
        patch(f"{PRODUCER_MODULE}.fetch_chart_refresh", return_value=[]) as mock_refresh,
        patch(f"{PRODUCER_MODULE}.evict_cache_lru"),
    ):
        task = asyncio.create_task(run_producer(queue, state, config))
        try:
            await asyncio.sleep(0.1)
        finally:
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass

    mock_refresh.assert_not_called()


@pytest.mark.asyncio
async def test_chart_refresh_discards_results_after_source_switch():
    """A slow charts refresh cannot repopulate a newly selected source."""
    state = _make_state()
    state.playlist_source = PlaylistSource(kind="charts", source_id="it", label="Italian charts")
    config = _make_config()
    config.pacing.lookahead_segments = 1
    queue: asyncio.Queue[Segment] = asyncio.Queue(maxsize=8)
    await queue.put(
        Segment(
            type=SegmentType.MUSIC,
            path=Path("/tmp/mammamiradio_test/seed.mp3"),
            duration_sec=300.0,
            metadata={"type": "music"},
        )
    )
    refresh_started = threading.Event()
    allow_refresh = threading.Event()
    stale_chart_track = Track(
        title="Late Chart Song",
        artist="Late Artist",
        duration_ms=200_000,
        spotify_id="late-chart",
    )

    def slow_refresh(_existing_ids):
        refresh_started.set()
        assert allow_refresh.wait(timeout=1.0)
        return [stale_chart_track]

    with (
        patch(f"{PRODUCER_MODULE}.PLAYLIST_REFRESH_INTERVAL_SECONDS", 0),
        patch(f"{PRODUCER_MODULE}.fetch_chart_refresh", side_effect=slow_refresh),
        patch(f"{PRODUCER_MODULE}.evict_cache_lru"),
    ):
        task = asyncio.create_task(run_producer(queue, state, config))
        try:
            assert await asyncio.to_thread(refresh_started.wait, 1.0)
            replacement = Track(
                title="Local Song",
                artist="Local Artist",
                duration_ms=200_000,
                spotify_id="local-song",
                source="local",
            )
            state.switch_playlist(
                [replacement],
                PlaylistSource(kind="local", source_id="local", label="Local music"),
            )
            allow_refresh.set()
            await asyncio.sleep(0.05)

            assert state.playlist == [replacement]
            assert state.source_readiness.entries["charts"].candidates == 0
            assert state.source_readiness.entries["local"].candidates == 1
        finally:
            allow_refresh.set()
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass


@pytest.mark.asyncio
async def test_idle_housekeeping_failures_never_end_the_producer(tmp_path):
    """A failing cache eviction or chart refresh in the idle branch must not kill the producer.

    Both run outside the per-segment recovery try and nothing restarts the producer
    task, so an escape there would leave the station on looping rescue audio until a
    restart. Drive the real full-queue idle branch with both housekeeping calls
    raising, then free a queue slot and require the same task to produce again.
    """
    import http.client

    state = _make_state()
    state.playlist[0].youtube_id = "yt_demo1"
    state.playlist[1].youtube_id = "yt_demo2"
    state.playlist_source = PlaylistSource(kind="charts", source_id="it", label="Italian charts")
    config = _make_config()
    config.pacing.lookahead_segments = 1
    queue: asyncio.Queue[Segment] = asyncio.Queue(maxsize=8)
    seed = Segment(
        type=SegmentType.MUSIC,
        path=tmp_path / "seed.mp3",
        duration_sec=300.0,
        metadata={"type": "music"},
    )
    await queue.put(seed)

    evict_called = threading.Event()
    refresh_called = threading.Event()

    def raising_evict(*_args, **_kwargs):
        evict_called.set()
        raise FileNotFoundError(2, "No such file or directory", "fm_x.staging_deadbeef.mp3")

    def raising_refresh(_existing_ids):
        refresh_called.set()
        raise http.client.IncompleteRead(b"x")

    with (
        patch(f"{PRODUCER_MODULE}.PLAYLIST_REFRESH_INTERVAL_SECONDS", 0),
        patch(f"{PRODUCER_MODULE}.CACHE_EVICTION_INTERVAL_SECONDS", 0),
        patch(f"{PRODUCER_MODULE}.evict_cache_lru", side_effect=raising_evict),
        patch(f"{PRODUCER_MODULE}.fetch_chart_refresh", side_effect=raising_refresh),
        patch(f"{PRODUCER_MODULE}.next_segment_type", return_value=SegmentType.MUSIC),
        patch(f"{PRODUCER_MODULE}.download_track", new_callable=AsyncMock, return_value=_fake_path()),
        patch(f"{PRODUCER_MODULE}.normalize", side_effect=_fake_path),
        patch(f"{PRODUCER_MODULE}.shutil.copy2"),
        patch(f"{PRODUCER_MODULE}.fetch_home_context", new_callable=AsyncMock),
        patch(f"{PRODUCER_MODULE}._probe_segment_duration", return_value=200.0),
    ):
        task = asyncio.create_task(run_producer(queue, state, config))
        try:
            assert await asyncio.to_thread(evict_called.wait, 2.0)
            assert await asyncio.to_thread(refresh_called.wait, 2.0)
            await asyncio.sleep(0.1)
            assert not task.done(), task.exception()

            # Playback claims the queued song: the surviving producer must refill.
            assert queue.get_nowait() is seed
            produced = await asyncio.wait_for(queue.get(), timeout=5.0)
            assert produced.type == SegmentType.MUSIC
            assert produced.metadata["youtube_id"] in {"yt_demo1", "yt_demo2"}
            assert not task.done()
        finally:
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass


def test_cache_eviction_protects_capacity_exempt_continuity_slot(tmp_path):
    """The eviction protection set includes the out-of-band continuity slot.

    Verifies the protection contract directly through the pure helper the
    producer loop uses, rather than racing a wall clock against `run_producer`
    reaching its eviction branch — that integration race was a CI-only flake
    (evict "not called" / timeout). The loop's call site stays covered by the
    full-loop producer tests.
    """
    from mammamiradio.scheduling.producer import _cache_eviction_protected_paths

    state = _make_state()
    queue: asyncio.Queue[Segment] = asyncio.Queue(maxsize=8)
    queued_path = tmp_path / "norm_queued_192k.mp3"
    queued_path.write_bytes(b"queued")
    slot_path = tmp_path / "norm_slot_192k.mp3"
    slot_path.write_bytes(b"slot")
    queue.put_nowait(
        Segment(type=SegmentType.MUSIC, path=queued_path, duration_sec=300.0, metadata={"title": "Queued"})
    )
    state.continuity_slot = Segment(
        type=SegmentType.MUSIC,
        path=slot_path,
        duration_sec=180.0,
        metadata={"continuity_reservation": True},
        ephemeral=False,
    )

    protected = _cache_eviction_protected_paths(queue, state)

    assert queued_path in protected
    assert slot_path in protected
    # No slot reserved -> only the real queue is protected.
    state.continuity_slot = None
    assert _cache_eviction_protected_paths(queue, state) == {queued_path}


def test_cache_eviction_protects_hidden_handoff_original(tmp_path):
    """A committed pair can still restore its full source before playback."""

    from mammamiradio.scheduling.handoff import commit_music_handoff
    from mammamiradio.scheduling.producer import _cache_eviction_protected_paths

    state = _make_state()
    queue: asyncio.Queue[Segment] = asyncio.Queue(maxsize=4)
    original = tmp_path / "norm_original_192k.mp3"
    head = tmp_path / "handoff_head.mp3"
    tail = tmp_path / "handoff_tail.mp3"
    successor_path = tmp_path / "handoff_successor.mp3"
    for path in (original, head, tail, successor_path):
        path.write_bytes(path.stem.encode())
    music = Segment(type=SegmentType.MUSIC, path=original, duration_sec=180.0, metadata={"queue_id": "music"})
    successor = Segment(type=SegmentType.BANTER, path=successor_path, duration_sec=10.0)
    queue.put_nowait(music)
    state.queued_segments = [{"id": "music", "duration_sec": 180.0}]
    prepared = PreparedMusicHandoff(
        music_segment=music,
        source_path=original,
        split=Mp3HandoffSplit(
            head_path=head,
            tail_path=tail,
            playable_start_byte=0,
            head_end_byte=4,
            playable_end_byte=8,
            head_duration_sec=172.0,
            tail_duration_sec=8.0,
            source_duration_sec=180.0,
            frame_count=10,
            head_frame_count=9,
            tail_frame_count=1,
        ),
    )
    assert commit_music_handoff(queue, state, prepared, successor, {"id": "speech", "duration_sec": 10.0})

    assert _cache_eviction_protected_paths(queue, state) == {head, successor_path, original}


# ---------------------------------------------------------------------------
# Shareware trial: canned clip limit
# ---------------------------------------------------------------------------


def test_pick_canned_clip_requires_each_kind_to_be_manifested(tmp_path):
    """A recovery manifest never implicitly revives banter or welcome assets."""
    from mammamiradio.scheduling import producer

    recovery = _manifest_recovery_clip(tmp_path, "continuity.mp3", b"reviewed" * 300)

    # Temporarily override demo assets dir and clear caches
    orig = producer._DEMO_ASSETS_DIR
    producer._DEMO_ASSETS_DIR = tmp_path
    producer._recently_played_clips.clear()
    producer._canned_clip_cache.clear()

    try:
        state = StationState()

        assert _pick_canned_clip("recovery", state=state) == recovery
        assert _pick_canned_clip("banter", state=state) is None
        assert _pick_canned_clip("welcome", state=state) is None

        # The approved recovery rung is a safety asset, not shareware banter.
        state.canned_clips_streamed = SHAREWARE_CANNED_LIMIT
        assert _pick_canned_clip("banter", state=state) is None
        assert _pick_canned_clip("welcome", state=state) is None
    finally:
        producer._DEMO_ASSETS_DIR = orig
        producer._recently_played_clips.clear()
        producer._canned_clip_cache.clear()


def test_pick_canned_clip_allows_only_manifested_truth_safe_banter(tmp_path):
    """Neutral canned banter is eligible only through the reviewed manifest."""
    from mammamiradio.scheduling import producer

    banter_dir = tmp_path / "banter"
    banter_dir.mkdir()
    payload = b"reviewed neutral banter" * 200
    clip = banter_dir / "neutral.mp3"
    clip.write_bytes(payload)
    (tmp_path / "spoken_assets.json").write_text(
        json.dumps(
            {
                "schema_version": 1,
                "assets": [
                    {
                        "path": "banter/neutral.mp3",
                        "sha256": hashlib.sha256(payload).hexdigest(),
                        "kind": "speech",
                        "language": "en",
                        "transcript": "The music keeps the room warm.",
                        "mode": "normal",
                        "required_previous_starter_id": "",
                        "special": False,
                    }
                ],
            }
        ),
        encoding="utf-8",
    )

    original_root = producer._DEMO_ASSETS_DIR
    producer._DEMO_ASSETS_DIR = tmp_path
    producer._canned_clip_cache.clear()
    producer._recently_played_clips.clear()
    try:
        state = StationState()
        assert _pick_canned_clip("banter", state=state) == clip
        state.canned_clips_streamed = SHAREWARE_CANNED_LIMIT
        assert _pick_canned_clip("banter", state=state) is None
        assert _pick_canned_clip("welcome", state=StationState()) is None
    finally:
        producer._DEMO_ASSETS_DIR = original_root
        producer._canned_clip_cache.clear()
        producer._recently_played_clips.clear()


def test_pick_canned_banter_obeys_mode_context_and_special_frequency(tmp_path):
    """Normal, Italian, exact-track, and rare-special pools never cross."""
    from mammamiradio.scheduling import producer

    banter_dir = tmp_path / "banter"
    banter_dir.mkdir()
    declarations = []
    paths = {}
    cases = (
        ("normal", "normal", "", False),
        ("italian", "super_italian", "", False),
        ("exact", "normal", "TRACK-ID", False),
        ("special", "normal", "", True),
    )
    for name, mode, starter_id, special in cases:
        payload = (name.encode() + b" reviewed ") * 200
        path = banter_dir / f"{name}.mp3"
        path.write_bytes(payload)
        paths[name] = path
        declarations.append(
            {
                "path": f"banter/{name}.mp3",
                "sha256": hashlib.sha256(payload).hexdigest(),
                "kind": "speech",
                "language": "it" if mode == "super_italian" else "en",
                "transcript": "Studio B keeps its own careful records.",
                "mode": mode,
                "required_previous_starter_id": starter_id,
                "special": special,
            }
        )
    (tmp_path / "spoken_assets.json").write_text(
        json.dumps({"schema_version": 1, "assets": declarations}),
        encoding="utf-8",
    )

    original_root = producer._DEMO_ASSETS_DIR
    producer._DEMO_ASSETS_DIR = tmp_path
    producer._canned_clip_cache.clear()
    producer._recently_played_clips.clear()
    try:
        state = StationState()
        assert _pick_canned_clip("banter", state=state, mode="normal", allow_special=False) == paths["normal"]
        producer._recently_played_clips.clear()
        assert _pick_canned_clip("banter", state=state, mode="super_italian", allow_special=False) == paths["italian"]
        producer._recently_played_clips.clear()
        assert (
            _pick_canned_clip(
                "banter",
                state=state,
                mode="normal",
                previous_starter_id="TRACK-ID",
                allow_special=False,
            )
            == paths["exact"]
        )
        assert producer._canned_clip_required_previous_starter_id(paths["exact"]) == "TRACK-ID"
        assert producer._canned_clip_required_previous_starter_id(paths["normal"]) == ""
        producer._recently_played_clips.clear()
        with patch(f"{PRODUCER_MODULE}.random.random", return_value=0.0):
            assert _pick_canned_clip("banter", state=state, mode="normal") == paths["special"]
        producer._recently_played_clips.clear()
        producer._recently_played_clips.append(paths["normal"].name)
        with patch(f"{PRODUCER_MODULE}.random.random", return_value=1.0):
            assert _pick_canned_clip("banter", state=state, mode="normal") is None
        producer._recently_played_clips.clear()
        producer._recently_played_clips.append(paths["normal"].name)
        with patch(f"{PRODUCER_MODULE}.random.random", side_effect=[1.0, 0.0]) as rarity_roll:
            assert _pick_canned_clip("banter", state=state, mode="normal") is None
        rarity_roll.assert_called_once()
    finally:
        producer._DEMO_ASSETS_DIR = original_root
        producer._canned_clip_cache.clear()
        producer._recently_played_clips.clear()


def test_packaged_breaks_start_a_new_round_once_every_evergreen_break_aired():
    """Real Normal Mode bank: every round uses all ten evergreen breaks, without a back-to-back repeat."""
    from mammamiradio.scheduling import producer

    producer._canned_clip_cache.clear()
    producer._recently_played_clips.clear()
    state = StationState()
    evergreen = {
        Path(entry.relative_path).name
        for entry in producer.declared_spoken_asset_entries("banter", assets_root=producer._DEMO_ASSETS_DIR)
        if entry.mode == "normal" and not entry.required_previous_starter_id and not entry.special
    }
    assert len(evergreen) == 10

    picks = []
    for _ in range(3 * len(evergreen)):
        path = _pick_canned_clip("banter", state=state, mode="normal", allow_special=False)
        assert path is not None
        picks.append(path.name)

    rounds = [picks[:10], picks[10:20], picks[20:]]
    for round_picks in rounds:
        assert set(round_picks) == evergreen
    assert all(first != second for first, second in itertools.pairwise(picks))


def test_a_new_round_keeps_the_other_modes_memory(tmp_path, monkeypatch):
    from mammamiradio.scheduling import producer

    declarations = []
    for name, mode in (("n1.mp3", "normal"), ("n2.mp3", "normal"), ("i1.mp3", "super_italian")):
        audio = (name.encode() + b" reviewed ") * 200
        (tmp_path / "banter").mkdir(exist_ok=True)
        (tmp_path / "banter" / name).write_bytes(audio)
        declarations.append(
            {
                "path": f"banter/{name}",
                "sha256": hashlib.sha256(audio).hexdigest(),
                "kind": "speech",
                "language": "it" if mode == "super_italian" else "en",
                "transcript": "Studio B keeps its own careful records.",
                "mode": mode,
                "required_previous_starter_id": "",
                "special": False,
            }
        )
    (tmp_path / "spoken_assets.json").write_text(
        json.dumps({"schema_version": 1, "assets": declarations}), encoding="utf-8"
    )
    original_root = producer._DEMO_ASSETS_DIR
    producer._DEMO_ASSETS_DIR = tmp_path
    producer._canned_clip_cache.clear()
    producer._recently_played_clips.clear()
    try:
        producer._recently_played_clips.extend(["i1.mp3", "n1.mp3", "n2.mp3"])
        # The last pool entry is n2, so allowing the latest break would pick it.
        monkeypatch.setattr(f"{PRODUCER_MODULE}.random.choice", lambda pool: pool[-1])
        assert _pick_canned_clip("banter", state=StationState(), mode="normal", allow_special=False).name == "n1.mp3"
        assert list(producer._recently_played_clips) == ["i1.mp3", "n1.mp3"]
        assert _pick_canned_clip("banter", state=StationState(), mode="normal", allow_special=False).name == "n2.mp3"
        # The only Italian break may return after English ones, but not right after itself.
        italian = {"state": StationState(), "mode": "super_italian", "allow_special": False}
        assert _pick_canned_clip("banter", **italian).name == "i1.mp3"
        assert _pick_canned_clip("banter", **italian) is None
    finally:
        producer._DEMO_ASSETS_DIR = original_root
        producer._canned_clip_cache.clear()
        producer._recently_played_clips.clear()


def test_switching_modes_keeps_every_round_complete():
    """Real banks, alternating modes: each keeps its own full rounds and never opens one with its latest break."""
    from mammamiradio.scheduling import producer

    producer._canned_clip_cache.clear()
    producer._recently_played_clips.clear()
    entries = producer.declared_spoken_asset_entries("banter", assets_root=producer._DEMO_ASSETS_DIR)
    picks: dict[str, list[str]] = {"normal": [], "super_italian": []}
    try:
        for _ in range(20):
            for mode, names in picks.items():
                path = _pick_canned_clip("banter", state=StationState(), mode=mode, allow_special=False)
                assert path is not None
                names.append(path.name)
    finally:
        producer._canned_clip_cache.clear()
        producer._recently_played_clips.clear()

    for mode, names in picks.items():
        evergreen = {
            Path(entry.relative_path).name
            for entry in entries
            if entry.mode == mode and not entry.required_previous_starter_id and not entry.special
        }
        size = len(evergreen)
        assert all(set(names[at : at + size]) == evergreen for at in range(0, len(names), size))
        assert all(first != second for first, second in itertools.pairwise(names))


def test_a_new_round_still_stops_at_the_trial_limit():
    from mammamiradio.scheduling import producer

    producer._recently_played_clips.clear()
    state = StationState()
    state.canned_clips_streamed = SHAREWARE_CANNED_LIMIT
    assert _pick_canned_clip("banter", state=state, mode="normal", allow_special=False) is None


def test_exact_banter_requires_a_proven_queue_tail_starter():
    from mammamiradio.scheduling.producer import _queued_predecessor_starter_id

    queue: asyncio.Queue[Segment] = asyncio.Queue()
    queue.put_nowait(
        Segment(
            type=SegmentType.MUSIC,
            path=Path("/tmp/starter.mp3"),
            metadata={"source_kind": "starter", "provider_track_id": "TRACK-ID"},
        )
    )
    assert _queued_predecessor_starter_id(queue) == "TRACK-ID"

    queue.put_nowait(Segment(type=SegmentType.BANTER, path=Path("/tmp/banter.mp3")))
    assert _queued_predecessor_starter_id(queue) == ""

    external_queue: asyncio.Queue[Segment] = asyncio.Queue()
    external_queue.put_nowait(
        Segment(
            type=SegmentType.MUSIC,
            path=Path("/tmp/external.mp3"),
            metadata={"source_kind": "jamendo", "provider_track_id": "TRACK-ID"},
        )
    )
    assert _queued_predecessor_starter_id(external_queue) == ""


def test_packaged_banter_wrapper_disables_context_for_forced_paths():
    from mammamiradio.scheduling.producer import _pick_packaged_banter_clip

    queue: asyncio.Queue[Segment] = asyncio.Queue()
    queue.put_nowait(
        Segment(
            type=SegmentType.MUSIC,
            path=Path("/tmp/starter.mp3"),
            metadata={"source_kind": "starter", "provider_track_id": "TRACK-ID"},
        )
    )
    state = StationState()
    config = _make_config()

    with patch(f"{PRODUCER_MODULE}._pick_canned_clip", return_value=None) as picker:
        _pick_packaged_banter_clip(queue, state, config, contextual=False)
    picker.assert_called_once_with(
        "banter",
        state=state,
        mode="normal",
        previous_starter_id="",
        allow_special=False,
    )

    config.super_italian_mode = True
    with patch(f"{PRODUCER_MODULE}._pick_canned_clip", return_value=None) as picker:
        _pick_packaged_banter_clip(queue, state, config, contextual=True)
    picker.assert_called_once_with(
        "banter",
        state=state,
        mode="super_italian",
        previous_starter_id="TRACK-ID",
        allow_special=True,
    )


def test_pick_canned_clip_returns_none_when_dir_missing(tmp_path):
    """_pick_canned_clip returns None when the banter subdirectory does not exist."""
    from mammamiradio.scheduling import producer

    orig = producer._DEMO_ASSETS_DIR
    producer._DEMO_ASSETS_DIR = tmp_path
    producer._canned_clip_cache.clear()
    producer._recently_played_clips.clear()

    try:
        result = _pick_canned_clip("banter", state=StationState())
        assert result is None
    finally:
        producer._DEMO_ASSETS_DIR = orig
        producer._canned_clip_cache.clear()
        producer._recently_played_clips.clear()


def test_pick_canned_clip_returns_none_when_dir_empty(tmp_path):
    """_pick_canned_clip returns None when banter/ exists but contains no .mp3 files."""
    from mammamiradio.scheduling import producer

    (tmp_path / "banter").mkdir()

    orig = producer._DEMO_ASSETS_DIR
    producer._DEMO_ASSETS_DIR = tmp_path
    producer._canned_clip_cache.clear()
    producer._recently_played_clips.clear()

    try:
        result = _pick_canned_clip("banter", state=StationState())
        assert result is None
        assert producer._canned_clip_cache["banter"] == []
    finally:
        producer._DEMO_ASSETS_DIR = orig
        producer._canned_clip_cache.clear()
        producer._recently_played_clips.clear()


def test_pick_canned_clip_returns_none_when_recovery_dir_empty(tmp_path):
    """_pick_canned_clip returns None when recovery/ exists but has no .mp3 files."""
    from mammamiradio.scheduling import producer

    (tmp_path / "recovery").mkdir()

    orig = producer._DEMO_ASSETS_DIR
    producer._DEMO_ASSETS_DIR = tmp_path
    producer._canned_clip_cache.clear()
    producer._recently_played_clips.clear()

    try:
        result = _pick_canned_clip("recovery", state=StationState())
        assert result is None
        assert producer._canned_clip_cache.get("recovery") == []
    finally:
        producer._DEMO_ASSETS_DIR = orig
        producer._canned_clip_cache.clear()
        producer._recently_played_clips.clear()


@pytest.mark.asyncio
async def test_error_recovery_inserts_recovery_sweeper_when_no_canned_clips(tmp_path):
    """Outer run_producer handler falls through to recovery sweeper when demo_assets/ is empty.

    When produce_one_segment raises (music download fails), the outer handler
    tries packaged recovery clips, then norm-cache music, then synthesizes a
    branded recovery sweeper before the emergency tone last resort.

    Note: banter TTS failures use `continue` internally and never reach the outer
    handler. This test uses MUSIC (whose failures propagate out) to exercise the
    outer recovery path with no canned-clip safety net.
    """
    from mammamiradio.scheduling import producer

    (tmp_path / "recovery").mkdir()
    (tmp_path / "banter").mkdir()
    (tmp_path / "welcome").mkdir()

    state = _make_state()
    config = _make_config()
    config.cache_dir = tmp_path
    queue: asyncio.Queue[Segment] = asyncio.Queue(maxsize=8)
    recovery = Segment(
        type=SegmentType.SWEEPER,
        path=_fake_path(),
        metadata={"type": "sweeper", "rescue": True, "error_recovery": True, "title": "Recovery sweeper"},
    )

    orig = producer._DEMO_ASSETS_DIR
    producer._DEMO_ASSETS_DIR = tmp_path
    producer._canned_clip_cache.clear()
    producer._recently_played_clips.clear()

    try:
        with (
            patch(f"{PRODUCER_MODULE}.next_segment_type", return_value=SegmentType.MUSIC),
            patch(
                f"{PRODUCER_MODULE}.download_track",
                new_callable=AsyncMock,
                side_effect=RuntimeError("network down"),
            ),
            patch(f"{PRODUCER_MODULE}.select_norm_cache_rescue", return_value=None),
            patch(f"{PRODUCER_MODULE}._build_recovery_sweeper_segment", new_callable=AsyncMock, return_value=recovery),
            patch(
                f"{PRODUCER_MODULE}.generate_silence",
                side_effect=AssertionError("silence should never be a producer recovery fallback"),
                create=True,
            ) as mock_silence,
            patch(f"{PRODUCER_MODULE}.fetch_home_context", new_callable=AsyncMock),
        ):
            await _run_until_queued(queue, state, config)
    finally:
        producer._DEMO_ASSETS_DIR = orig
        producer._canned_clip_cache.clear()
        producer._recently_played_clips.clear()

    assert queue.qsize() >= 1
    seg = queue.get_nowait()
    mock_silence.assert_not_called()
    assert seg.type == SegmentType.SWEEPER
    assert seg.metadata.get("title") == "Recovery sweeper"
    assert seg.metadata.get("rescue") is True


@pytest.mark.asyncio
async def test_error_recovery_logs_missing_recovery_assets_and_uses_recovery_sweeper(caplog):
    """When approved recovery clips are unavailable, producer logs and inserts a sweeper."""
    from mammamiradio.scheduling import producer

    state = _make_state()
    config = _make_config()
    queue: asyncio.Queue[Segment] = asyncio.Queue(maxsize=8)
    picked_subdirs: list[str] = []
    recovery = Segment(
        type=SegmentType.SWEEPER,
        path=_fake_path(),
        metadata={"type": "sweeper", "rescue": True, "error_recovery": True, "title": "Recovery sweeper"},
    )

    def _pick_none(subdir: str, state=None):
        picked_subdirs.append(subdir)
        return None

    caplog.set_level(logging.WARNING, logger="mammamiradio.scheduling.producer")
    orig_last_music = producer._last_music_file
    producer._last_music_file = None
    try:
        with (
            patch(f"{PRODUCER_MODULE}.next_segment_type", return_value=SegmentType.MUSIC),
            patch(
                f"{PRODUCER_MODULE}.download_track",
                new_callable=AsyncMock,
                side_effect=RuntimeError("network down"),
            ),
            patch(f"{PRODUCER_MODULE}._pick_canned_clip", side_effect=_pick_none),
            patch(f"{PRODUCER_MODULE}.select_norm_cache_rescue", return_value=None),
            patch(f"{PRODUCER_MODULE}._build_recovery_sweeper_segment", new_callable=AsyncMock, return_value=recovery),
            patch(
                f"{PRODUCER_MODULE}.generate_silence",
                side_effect=AssertionError("silence should never be a producer recovery fallback"),
                create=True,
            ) as mock_silence,
            patch(f"{PRODUCER_MODULE}.fetch_home_context", new_callable=AsyncMock),
        ):
            await _run_until_queued(queue, state, config)
    finally:
        producer._last_music_file = orig_last_music

    assert picked_subdirs == ["recovery"]
    assert any(
        "No packaged recovery clips, norm cache, or last-known-good music available" in record.message
        for record in caplog.records
    )
    mock_silence.assert_not_called()


# ---------------------------------------------------------------------------
# Persona feedback loop in producer
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_record_motif_persists_to_persona(tmp_path):
    """_record_motif stores the played track as a motif in the persona store."""
    from mammamiradio.core.sync import init_db
    from mammamiradio.hosts.persona import PersonaStore
    from mammamiradio.scheduling.producer import _record_motif

    db_path = tmp_path / "persona.db"
    init_db(db_path)
    store = PersonaStore(db_path)
    # Seed the persona row
    await store.update_persona({})

    state = StationState()
    state.persona_store = store

    track = Track(title="Volare", artist="Domenico Modugno", duration_ms=200_000)
    await _record_motif(state, track)

    persona = await store.get_persona()
    assert "Domenico Modugno – Volare" in persona.motifs


@pytest.mark.asyncio
async def test_listener_session_receipt_increments_count(tmp_path):
    """The producer drains one pending station epoch into PersonaStore."""
    from mammamiradio.core.sync import init_db
    from mammamiradio.hosts.persona import PersonaStore
    from mammamiradio.scheduling.producer import _sync_listener_session_persona

    db_path = tmp_path / "persona.db"
    init_db(db_path)
    store = PersonaStore(db_path)
    # Seed the persona row so increment_session has a row to update
    await store.update_persona({})

    state = StationState()
    state.persona_store = store
    state.listener_session.observe_active_count(1, now=0.0)

    _sync_listener_session_persona(state)
    await asyncio.gather(*list(state.listener_session_tasks))

    persona = await store.get_persona()
    assert persona.session_count == 1


@pytest.mark.asyncio
async def test_record_motif_noop_without_store():
    """_record_motif does nothing when no persona_store is set."""
    from mammamiradio.scheduling.producer import _record_motif

    state = StationState()
    track = Track(title="Test", artist="Artist", duration_ms=1000)
    # Should not raise
    await _record_motif(state, track)


# ---------------------------------------------------------------------------
# prewarm_first_segment
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_prewarm_empty_playlist():
    """prewarm returns False immediately when playlist is empty."""
    from mammamiradio.scheduling.producer import prewarm_first_segment

    state = StationState(playlist=[])
    config = _make_config()
    queue: asyncio.Queue = asyncio.Queue()
    result = await prewarm_first_segment(queue, state, config)
    assert result is False
    assert queue.empty()


@pytest.mark.asyncio
async def test_prewarm_stopped_session():
    """prewarm returns False when session is stopped."""
    from mammamiradio.scheduling.producer import prewarm_first_segment

    state = _make_state()
    state.session_stopped = True
    config = _make_config()
    queue: asyncio.Queue = asyncio.Queue()
    result = await prewarm_first_segment(queue, state, config)
    assert result is False
    assert queue.empty()


@pytest.mark.asyncio
async def test_prewarm_owner_fence_rejects_admission_after_the_render():
    """A caller-owned revocation must be honoured at the admission boundary.

    The First Listen opening needs this: its wait is unshielded now, but a render
    already handed to a thread finishes whether or not its awaiter was cancelled.
    Checking only before generation would still let that track land after
    ordinary production started and skip the third chair. The fence is re-read
    after the awaited work, so it flips here mid-render.
    """
    from mammamiradio.scheduling.producer import prewarm_first_segment

    state = _make_state()
    config = _make_config()
    config.tmp_dir.mkdir(parents=True, exist_ok=True)
    queue: asyncio.Queue = asyncio.Queue()
    revoked = {"value": False}

    def _revoke_during_render(*_args, **_kwargs):
        revoked["value"] = True

    with (
        patch(f"{PRODUCER_MODULE}.download_track", new_callable=AsyncMock, return_value=Path("/tmp/fake.mp3")),
        patch(f"{PRODUCER_MODULE}.normalize", side_effect=_revoke_during_render),
        patch(f"{PRODUCER_MODULE}.shutil.copy2"),
        patch(f"{PRODUCER_MODULE}.validate_segment_audio"),
        patch(f"{PRODUCER_MODULE}._set_last_music_file"),
    ):
        result = await prewarm_first_segment(
            queue,
            state,
            config,
            stale_check=lambda: "stale_continuity" if revoked["value"] else None,
        )

    assert result is False
    assert queue.empty(), "a revoked opening track reached the queue"


@pytest.mark.asyncio
async def test_prewarm_owner_fence_does_not_block_an_unrevoked_opening():
    """The fence must not cost the ordinary success path its pre-roll."""
    from mammamiradio.scheduling.producer import prewarm_first_segment

    state = _make_state()
    config = _make_config()
    config.tmp_dir.mkdir(parents=True, exist_ok=True)
    queue: asyncio.Queue = asyncio.Queue()

    with (
        patch(f"{PRODUCER_MODULE}.download_track", new_callable=AsyncMock, return_value=Path("/tmp/fake.mp3")),
        patch(f"{PRODUCER_MODULE}.normalize"),
        patch(f"{PRODUCER_MODULE}.shutil.copy2"),
        patch(f"{PRODUCER_MODULE}.validate_segment_audio"),
        patch(f"{PRODUCER_MODULE}._set_last_music_file"),
    ):
        result = await prewarm_first_segment(queue, state, config, stale_check=lambda: None)

    assert result is True
    assert queue.qsize() == 1


@pytest.mark.asyncio
async def test_prewarm_happy_path():
    """prewarm downloads, normalizes, and queues a music segment."""
    from mammamiradio.scheduling.producer import prewarm_first_segment

    state = _make_state()
    config = _make_config()
    config.tmp_dir.mkdir(parents=True, exist_ok=True)
    queue: asyncio.Queue = asyncio.Queue()

    with (
        patch(f"{PRODUCER_MODULE}.download_track", new_callable=AsyncMock, return_value=Path("/tmp/fake.mp3")),
        patch(f"{PRODUCER_MODULE}.normalize"),
        patch(f"{PRODUCER_MODULE}.shutil.copy2"),
        patch(f"{PRODUCER_MODULE}.validate_segment_audio"),
        patch(f"{PRODUCER_MODULE}._set_last_music_file"),
    ):
        result = await prewarm_first_segment(queue, state, config)

    assert result is True
    assert queue.qsize() == 1
    segment = queue.get_nowait()
    assert segment.type == SegmentType.MUSIC
    assert segment.metadata["audio_source"] == "prewarm"


@pytest.mark.asyncio
async def test_prewarm_cache_copy_failure_is_non_fatal(tmp_path):
    """prewarm should still queue audio when normalization cache copy fails."""
    from mammamiradio.scheduling.producer import prewarm_first_segment

    state = _make_state()
    config = _make_config()
    config.tmp_dir = tmp_path
    config.cache_dir = tmp_path
    queue: asyncio.Queue = asyncio.Queue()
    source = tmp_path / "source.mp3"
    source.write_bytes(b"\x00" * 1000)

    def _norm(_src, dst, *_args, **_kwargs):
        dst.write_bytes(b"\x00" * 1000)

    with (
        patch(f"{PRODUCER_MODULE}.download_track", new_callable=AsyncMock, return_value=source),
        patch(f"{PRODUCER_MODULE}.normalize", side_effect=_norm),
        patch(f"{PRODUCER_MODULE}.shutil.copy2", side_effect=OSError("disk full")),
        patch(f"{PRODUCER_MODULE}.validate_segment_audio"),
        patch(f"{PRODUCER_MODULE}._set_last_music_file"),
    ):
        result = await prewarm_first_segment(queue, state, config)

    assert result is True
    assert queue.qsize() == 1
    assert queue.get_nowait().type == SegmentType.MUSIC


@pytest.mark.asyncio
async def test_prewarm_skips_invalid_download_before_normalize():
    """prewarm should reject invalid downloads without invoking normalize."""
    from mammamiradio.scheduling.producer import prewarm_first_segment

    state = _make_state()
    config = _make_config()
    config.tmp_dir.mkdir(parents=True, exist_ok=True)
    queue: asyncio.Queue = asyncio.Queue()

    with (
        patch(f"{PRODUCER_MODULE}.download_track", new_callable=AsyncMock, return_value=Path("/tmp/fake.mp3")),
        patch(f"{PRODUCER_MODULE}.validate_download", return_value=(False, "too small")) as mock_validate,
        patch(f"{PRODUCER_MODULE}.normalize") as mock_normalize,
    ):
        result = await prewarm_first_segment(queue, state, config)

    assert result is False
    assert queue.empty()
    mock_validate.assert_called_once()
    mock_normalize.assert_not_called()


@pytest.mark.asyncio
async def test_failed_download_marker_skips_normalize_and_denylists_track(tmp_path):
    """A yt-dlp failure marker is rejected before FFprobe or normalization."""
    from mammamiradio.playlist import downloader
    from mammamiradio.playlist.downloader import clear_rejected_cache_keys, is_rejected_cache_key
    from mammamiradio.scheduling.producer import _render_music_track

    config = _make_config()
    config.tmp_dir = tmp_path
    config.cache_dir = tmp_path
    track = Track(
        title="403 Probe",
        artist="Test Artist",
        duration_ms=180_000,
        youtube_id="dQw4w9WgXcQ",
        source="youtube",
    )
    marker = tmp_path / f"_failed_{track.cache_key}.mp3"
    marker.write_text("yt-dlp failed: HTTP Error 403: Forbidden")

    clear_rejected_cache_keys()
    try:
        with (
            patch(f"{PRODUCER_MODULE}.download_track", new_callable=AsyncMock, return_value=marker),
            patch(f"{PRODUCER_MODULE}.validate_download", wraps=downloader.validate_download),
            patch(f"{PRODUCER_MODULE}.normalize") as mock_normalize,
            patch("mammamiradio.playlist.downloader.subprocess.run") as mock_ffprobe,
        ):
            rendered = await _render_music_track(track, config, temp_prefix="music", context="music")

        assert rendered is None
        assert is_rejected_cache_key(track.cache_key)
        mock_normalize.assert_not_called()
        mock_ffprobe.assert_not_called()
    finally:
        clear_rejected_cache_keys()


@pytest.mark.asyncio
async def test_prewarm_skips_denylisted_track_for_playable_alternative(tmp_path):
    """Prewarm must not spend its bounded startup slots on a failed acquisition."""
    from mammamiradio.playlist.downloader import clear_rejected_cache_keys, reject_cached_download
    from mammamiradio.scheduling.producer import prewarm_first_segment

    state = _make_state()
    rejected, playable = state.playlist
    config = _make_config()
    config.tmp_dir = tmp_path
    config.cache_dir = tmp_path
    config.music_dir = tmp_path / "operator-music"
    queue: asyncio.Queue = asyncio.Queue()
    source = tmp_path / "source.mp3"
    source.write_bytes(b"downloaded audio")

    def _normalize(_source, destination, *_args, **_kwargs):
        Path(destination).write_bytes(b"normalized audio")

    clear_rejected_cache_keys()
    try:
        reject_cached_download(config.cache_dir, rejected.cache_key, "yt-dlp failed: HTTP Error 403: Forbidden")
        with (
            patch(f"{PRODUCER_MODULE}.download_track", new_callable=AsyncMock, return_value=source) as mock_download,
            patch(f"{PRODUCER_MODULE}.normalize", side_effect=_normalize),
            patch(f"{PRODUCER_MODULE}._probe_segment_duration", return_value=180.0),
        ):
            result = await prewarm_first_segment(queue, state, config)

        assert result is True
        assert mock_download.await_args.args[0] is playable
        assert mock_download.await_args.kwargs["music_dir"] == config.music_dir
        segment = queue.get_nowait()
        assert segment.metadata["title"] == playable.display
        assert segment.metadata["source_kind"] == "youtube"
        assert state.source_readiness.entries["charts"].playable == 1
    finally:
        clear_rejected_cache_keys()


def test_source_exhaustion_requires_every_candidate_in_that_source(tmp_path):
    from mammamiradio.playlist.downloader import clear_rejected_cache_keys, reject_cached_download
    from mammamiradio.scheduling.producer import _select_accepted_music_track

    state = _make_state()
    rejected, eligible = state.playlist
    config = _make_config()
    config.cache_dir = tmp_path
    config.music_dir = tmp_path / "music"

    clear_rejected_cache_keys()
    try:
        reject_cached_download(config.cache_dir, rejected.cache_key, "candidate unavailable")

        selected = _select_accepted_music_track(state, config, asyncio.Queue())

        assert selected is eligible
        assert state.source_readiness.entries["charts"].exhausted is False
    finally:
        clear_rejected_cache_keys()


def test_source_exhaustion_is_isolated_across_mixed_sources(tmp_path):
    from mammamiradio.playlist.downloader import clear_rejected_cache_keys, reject_cached_download
    from mammamiradio.scheduling.producer import _select_accepted_music_track

    chart = Track(title="Chart", artist="Artist", duration_ms=180_000, spotify_id="chart", source="youtube")
    jamendo = Track(title="CC", artist="Artist", duration_ms=180_000, spotify_id="cc", source="jamendo")
    state = StationState(playlist=[chart, jamendo])
    config = _make_config()
    config.cache_dir = tmp_path
    config.music_dir = tmp_path / "music"

    clear_rejected_cache_keys()
    try:
        reject_cached_download(config.cache_dir, chart.cache_key, "candidate unavailable")

        selected = _select_accepted_music_track(state, config, asyncio.Queue())

        assert selected is jamendo
        assert state.source_readiness.entries["charts"].exhausted is True
        assert state.source_readiness.entries["jamendo"].exhausted is False
    finally:
        clear_rejected_cache_keys()


@pytest.mark.asyncio
async def test_valid_local_recovery_reopens_a_session_denied_track(tmp_path):
    """A newly synced local file heals a denied source only after it validates."""
    import os

    from mammamiradio.playlist.downloader import (
        clear_rejected_cache_keys,
        is_rejected_cache_key,
        reject_cached_download,
    )
    from mammamiradio.scheduling.producer import _render_music_track, _select_accepted_music_track

    state = _make_state()
    state.playlist = state.playlist[:1]
    track = state.playlist[0]
    track.source = "local"
    local_file = tmp_path / "recovered.mp3"
    track.local_path = local_file
    config = _make_config()
    config.tmp_dir = tmp_path
    config.cache_dir = tmp_path
    config.music_dir = tmp_path / "music"
    state.source_readiness.mark_candidates("local", 1)
    marker = tmp_path / f"_failed_{track.cache_key}.mp3"
    marker.write_text("yt-dlp unavailable")

    def _normalize(_source, destination, *_args, **_kwargs):
        Path(destination).write_bytes(b"normalized recovered audio")

    clear_rejected_cache_keys()
    try:
        reject_cached_download(config.cache_dir, track.cache_key, "yt-dlp unavailable")
        assert _select_accepted_music_track(state, config, asyncio.Queue()) is None
        assert state.source_readiness.entries["local"].exhausted is True

        local_file.write_bytes(b"recovered audio")
        boundary_ns = 1_700_000_000_000_000_000
        os.utime(marker, ns=(boundary_ns, boundary_ns))
        os.utime(local_file, ns=(boundary_ns, boundary_ns))
        assert local_file.stat().st_mtime_ns == marker.stat().st_mtime_ns == boundary_ns
        assert _select_accepted_music_track(state, config, asyncio.Queue()) is None
        assert state.source_readiness.entries["local"].exhausted is True
        assert is_rejected_cache_key(track.cache_key)

        newer_ns = boundary_ns + 2_000_000_000
        os.utime(local_file, ns=(newer_ns, newer_ns))
        assert local_file.stat().st_mtime_ns > marker.stat().st_mtime_ns
        assert _select_accepted_music_track(state, config, asyncio.Queue()) is track
        assert state.source_readiness.entries["local"].exhausted is False
        assert is_rejected_cache_key(track.cache_key)

        with (
            patch(f"{PRODUCER_MODULE}.download_track", new_callable=AsyncMock, return_value=local_file),
            patch(f"{PRODUCER_MODULE}.normalize", side_effect=_normalize),
        ):
            rendered = await _render_music_track(track, config, temp_prefix="music", context="music")

        assert rendered is not None
        assert not is_rejected_cache_key(track.cache_key)
        assert not marker.exists()
    finally:
        clear_rejected_cache_keys()


@pytest.mark.asyncio
async def test_prewarm_returns_false_when_every_track_is_denylisted(tmp_path):
    """No eligible prewarm track must not trigger another acquisition attempt."""
    from mammamiradio.playlist.downloader import clear_rejected_cache_keys, reject_cached_download
    from mammamiradio.scheduling.producer import prewarm_first_segment
    from mammamiradio.web.status_payload import _source_readiness_status

    state = _make_state()
    config = _make_config()
    config.tmp_dir = tmp_path
    config.cache_dir = tmp_path
    config.music_dir = tmp_path / "music"
    queue: asyncio.Queue = asyncio.Queue()

    clear_rejected_cache_keys()
    try:
        for track in state.playlist:
            reject_cached_download(config.cache_dir, track.cache_key, "yt-dlp failed: HTTP Error 403: Forbidden")
        with (
            patch(f"{PRODUCER_MODULE}.download_track", new_callable=AsyncMock) as mock_download,
            patch(f"{PRODUCER_MODULE}.normalize") as mock_normalize,
        ):
            result = await prewarm_first_segment(queue, state, config)

        assert result is False
        assert queue.empty()
        assert state.source_readiness.entries["charts"].exhausted is True
        charts = _source_readiness_status(config, state)["sources"]["charts"]
        assert charts["status"] == "unavailable"
        assert charts["detail"] == "No found track could be prepared as playable audio."
        mock_download.assert_not_awaited()
        mock_normalize.assert_not_called()
    finally:
        clear_rejected_cache_keys()


@pytest.mark.asyncio
async def test_prewarm_quality_gate_rejection_purges_normalized_cache(tmp_path):
    """A rejected prewarm render cannot remain available to recovery playback."""
    from mammamiradio.audio.audio_quality import AudioQualityError
    from mammamiradio.scheduling.producer import _normalized_cache_path, prewarm_first_segment

    state = _make_state()
    config = _make_config()
    config.tmp_dir = tmp_path
    config.cache_dir = tmp_path
    queue: asyncio.Queue = asyncio.Queue()
    track = state.playlist[0]
    source = tmp_path / "source.mp3"
    source.write_bytes(b"downloaded audio")
    norm_cached = _normalized_cache_path(track, config)

    def _reject(*_a, **_kw):
        raise AudioQualityError("silent track")

    def _normalize(_source, destination, *_args, **_kwargs):
        Path(destination).write_bytes(b"silent normalized audio")

    with (
        patch.object(state, "select_next_track", return_value=track),
        patch(f"{PRODUCER_MODULE}.download_track", new_callable=AsyncMock, return_value=source),
        patch(f"{PRODUCER_MODULE}.normalize", side_effect=_normalize),
        patch(f"{PRODUCER_MODULE}.validate_segment_audio", side_effect=_reject),
    ):
        result = await prewarm_first_segment(queue, state, config)

    assert result is False
    assert queue.empty()
    assert not norm_cached.exists()
    assert not list(tmp_path.glob("music_*.mp3"))
    # The rejected prewarm render is recorded as generation waste (#397).
    assert state.discard_by_reason.get("quality_gate_reject") == 1
    assert state.discard_by_type.get("music") == 1


@pytest.mark.asyncio
async def test_prewarm_cached_quality_gate_rejection_purges_normalized_cache(tmp_path):
    """A rejected cache-hit prewarm cannot remain a recovery candidate."""
    from mammamiradio.audio.audio_quality import AudioQualityError
    from mammamiradio.scheduling.producer import _normalized_cache_path, prewarm_first_segment

    state = _make_state()
    config = _make_config()
    config.tmp_dir = tmp_path
    config.cache_dir = tmp_path
    queue: asyncio.Queue = asyncio.Queue()
    track = state.playlist[0]
    track.source = "local"
    source = tmp_path / "source.mp3"
    source.write_bytes(b"downloaded audio")
    norm_cached = _normalized_cache_path(track, config)
    norm_cached.write_bytes(b"stale silent normalized audio")
    save_track_metadata(norm_cached, track.title, track.artist, source_kind=track.source)

    def _reject(*_a, **_kw):
        raise AudioQualityError("silent track")

    with (
        patch.object(state, "select_next_track", return_value=track),
        patch(f"{PRODUCER_MODULE}.validate_download", return_value=(True, "ok")),
        patch(f"{PRODUCER_MODULE}.download_track", new_callable=AsyncMock, return_value=source),
        patch(f"{PRODUCER_MODULE}.reconcile_cached_music") as mock_reconcile,
        patch(f"{PRODUCER_MODULE}.normalize") as mock_normalize,
        patch(f"{PRODUCER_MODULE}.validate_segment_audio", side_effect=_reject),
    ):
        result = await prewarm_first_segment(queue, state, config)

    assert result is False
    assert queue.empty()
    assert not norm_cached.exists()
    mock_reconcile.assert_called_once_with(norm_cached, background=False)
    mock_normalize.assert_not_called()


@pytest.mark.asyncio
async def test_prewarm_download_exception():
    """prewarm returns False (not raises) on download failure."""
    from mammamiradio.scheduling.producer import prewarm_first_segment

    state = _make_state()
    config = _make_config()
    queue: asyncio.Queue = asyncio.Queue()

    with patch(f"{PRODUCER_MODULE}.download_track", new_callable=AsyncMock, side_effect=RuntimeError("network")):
        result = await prewarm_first_segment(queue, state, config)

    assert result is False
    assert queue.empty()


@pytest.mark.asyncio
async def test_music_segment_skips_invalid_download_before_normalize():
    """Main producer loop should skip invalid downloads before normalization."""
    state = _make_state()
    state.playlist[0].youtube_id = "yt_demo1"
    state.playlist[1].youtube_id = "yt_demo2"
    config = _make_config()
    queue: asyncio.Queue[Segment] = asyncio.Queue(maxsize=8)

    validate_results = [(False, "too small"), (True, "ok")]

    with (
        patch(f"{PRODUCER_MODULE}.next_segment_type", return_value=SegmentType.MUSIC),
        patch(f"{PRODUCER_MODULE}.download_track", new_callable=AsyncMock, return_value=_fake_path()),
        patch(f"{PRODUCER_MODULE}.validate_download", side_effect=validate_results) as mock_validate,
        patch(f"{PRODUCER_MODULE}.normalize", side_effect=_fake_path) as mock_normalize,
        patch(f"{PRODUCER_MODULE}.shutil.copy2"),
        patch(f"{PRODUCER_MODULE}.fetch_home_context", new_callable=AsyncMock),
    ):
        await _run_until_queued(queue, state, config)

    assert queue.qsize() >= 1
    seg = queue.get_nowait()
    assert seg.type == SegmentType.MUSIC
    assert mock_validate.call_count >= 2
    mock_normalize.assert_called_once()


@pytest.mark.asyncio
async def test_music_segment_cache_copy_failure_is_non_fatal(tmp_path):
    """Producer should queue music even when writing normalization cache fails."""
    state = _make_state()
    state.playlist[0].youtube_id = "yt_demo1"
    state.playlist[1].youtube_id = "yt_demo2"
    config = _make_config()
    config.tmp_dir = tmp_path
    config.cache_dir = tmp_path
    queue: asyncio.Queue[Segment] = asyncio.Queue(maxsize=8)
    source = tmp_path / "source.mp3"
    source.write_bytes(b"\x00" * 1000)

    def _norm(_src, dst, *_args, **_kwargs):
        dst.write_bytes(b"\x00" * 1000)

    with (
        patch(f"{PRODUCER_MODULE}.next_segment_type", return_value=SegmentType.MUSIC),
        patch(f"{PRODUCER_MODULE}.download_track", new_callable=AsyncMock, return_value=source),
        patch(f"{PRODUCER_MODULE}.normalize", side_effect=_norm),
        patch(f"{PRODUCER_MODULE}.shutil.copy2", side_effect=OSError("read-only cache")),
        patch(f"{PRODUCER_MODULE}.fetch_home_context", new_callable=AsyncMock),
    ):
        await _run_until_queued(queue, state, config)

    assert queue.qsize() >= 1
    assert queue.get_nowait().type == SegmentType.MUSIC


# ---------------------------------------------------------------------------
# Banter success branches — ListenerRequestCommit
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_banter_with_listener_request_commit_applies_on_queue():
    """When write_banter returns a ListenerRequestCommit, the callback applies it after queuing."""
    state = _make_state()
    config = _make_config()
    queue: asyncio.Queue[Segment] = asyncio.Queue(maxsize=8)

    req = {"type": "song_request", "name": "Alex", "song_found": True}
    state.pending_requests.append(req)
    commit = ListenerRequestCommit(request=req, consume=True)

    host = config.hosts[0] if config.hosts else HostPersonality(name="Marco", voice="it-IT-DiegoNeural", style="warm")
    banter_lines = [(host, "Dedicato a te!")]

    with (
        patch(f"{PRODUCER_MODULE}.next_segment_type", return_value=SegmentType.BANTER),
        patch(f"{SCRIPTWRITER_MODULE}.has_script_llm", return_value=True),
        patch(f"{SCRIPTWRITER_MODULE}.write_banter", new_callable=AsyncMock, return_value=(banter_lines, commit)),
        patch(
            f"{SCRIPTWRITER_MODULE}.write_transition", new_callable=AsyncMock, return_value=(host, "Allora...", None)
        ),
        patch(f"{PRODUCER_MODULE}.synthesize", new_callable=AsyncMock, return_value=_fake_path()),
        patch(f"{PRODUCER_MODULE}.synthesize_dialogue", new_callable=AsyncMock, return_value=_fake_path()),
        patch(f"{PRODUCER_MODULE}.concat_files", return_value=_fake_path()),
        patch(f"{PRODUCER_MODULE}.fetch_home_context", new_callable=AsyncMock),
    ):
        await _run_until_queued(queue, state, config)

    # success_callback fires inline before _run_until_queued returns; request must be consumed
    assert req not in state.pending_requests
    assert state.last_banter_script[0]["host"] == host.name
    assert state.last_banter_script[0]["type"] == "transition"
    assert state.last_banter_script[1]["text"] == "Dedicato a te!"


@pytest.mark.asyncio
async def test_operator_air_next_banter_leaves_listener_request_for_adjacent_break(tmp_path):
    """A front-inserted operator break cannot promise music behind the runway."""
    state = _make_state()
    config = _make_config()
    config.tmp_dir = tmp_path
    config.cache_dir = tmp_path
    queue: asyncio.Queue[Segment] = asyncio.Queue(maxsize=8)
    buffered = [
        Segment(
            type=SegmentType.MUSIC,
            path=tmp_path / f"buffered-{index}.mp3",
            duration_sec=180.0,
            metadata={"queue_id": f"buffered-{index}", "title": f"Buffered {index}"},
            ephemeral=False,
        )
        for index in range(2)
    ]
    for segment in buffered:
        segment.path.write_bytes(b"buffered")
        queue.put_nowait(segment)
    state.queued_segments = [
        {"id": segment.metadata["queue_id"], "type": "music", "label": segment.metadata["title"]}
        for segment in buffered
    ]
    requested = state.playlist[0]
    request = {
        "request_id": "forced-banter-request",
        "name": "Luca",
        "message": f"Play {requested.title}",
        "type": "song_request",
        "song_found": True,
        "song_error": False,
        "song_track": requested.display,
        "song_track_obj": requested,
        "song_pinned": False,
        "banter_cycles_missed": 0,
    }
    state.pending_requests.append(request)
    state.set_force_next(SegmentType.BANTER)
    state.operator_force_pending = SegmentType.BANTER

    with (
        patch(f"{SCRIPTWRITER_MODULE}.has_script_llm", return_value=False),
        patch(f"{PRODUCER_MODULE}.synthesize", new_callable=AsyncMock, return_value=_fake_path()),
        patch(f"{PRODUCER_MODULE}.synthesize_dialogue", new_callable=AsyncMock, return_value=_fake_path()),
        patch(f"{PRODUCER_MODULE}._try_crossfade", new_callable=AsyncMock, return_value=_fake_path()),
        patch(f"{PRODUCER_MODULE}.concat_files", return_value=_fake_path()),
        patch(f"{PRODUCER_MODULE}._apply_talk_bed", new_callable=AsyncMock, return_value=_fake_path()),
        patch(f"{PRODUCER_MODULE}.fetch_home_context", new_callable=AsyncMock),
    ):
        await _run_until_queue_depth(queue, state, config, 3)

    queued = list(queue._queue)
    assert queued[0].type is SegmentType.BANTER
    assert queued[1:] == buffered
    assert request in state.pending_requests
    assert state.listener_request_handoff is None
    assert state.pinned_track is None


@pytest.mark.parametrize(
    "scenario",
    ["delivered", "selected_only", "urgent_speech_ahead", "boundary_during_render", "first_song_during_render"],
)
@pytest.mark.asyncio
async def test_air_next_banter_uses_the_listener_audible_song(tmp_path, scenario):
    state = _make_state()
    config = _make_config()
    config.tmp_dir = config.cache_dir = tmp_path
    queue: asyncio.Queue[Segment] = asyncio.Queue(maxsize=8)
    host = config.hosts[0]
    audible, future = state.playlist

    def music(track):
        return Segment(
            type=SegmentType.MUSIC,
            path=tmp_path / f"{track.spotify_id}.mp3",
            duration_sec=track.duration_ms / 1000,
            metadata={
                "title": track.display,
                "title_only": track.title,
                "artist": track.artist,
                "spotify_id": track.spotify_id,
                "queue_id": track.spotify_id,
            },
            ephemeral=False,
        )

    opening = music(audible)
    opening_epoch = state.on_stream_segment_selected(opening)
    if scenario not in ("selected_only", "first_song_during_render"):
        state.on_stream_segment_audible(opening)
    if scenario == "urgent_speech_ahead":
        urgent = Segment(
            type=SegmentType.BANTER,
            path=tmp_path / "warning.mp3",
            metadata={URGENT_INTERRUPT_PRIORITY_KEY: True, "queue_id": "warning"},
        )
        queue.put_nowait(urgent)
        state.queued_segments.append({"id": "warning", "label": "Warning", "type": "banter"})
    buffered = music(future)
    queue.put_nowait(buffered)
    state.queued_segments.append({"id": future.spotify_id, "label": future.display, "type": "music"})
    state.after_music(future)
    state.set_force_next(SegmentType.BANTER)
    state.operator_force_pending = SegmentType.BANTER

    replacement = Track(title="Finale", artist="Trio", duration_ms=90_000, spotify_id="finale")

    def transition(*args, playback_tracks=(), **kwargs):
        track = playback_tracks[-1] if playback_tracks else None
        return host, f"That was {track.title}." if track else "Here we are.", track.cache_key if track else None

    def synthesize_dialogue(*args, **kwargs):
        if scenario in ("boundary_during_render", "first_song_during_render") and state.playback_epoch == opening_epoch:
            state.on_stream_segment(music(replacement))
        return _fake_path()

    with (
        patch(f"{SCRIPTWRITER_MODULE}.write_transition", new_callable=AsyncMock, side_effect=transition) as intro,
        patch(
            f"{SCRIPTWRITER_MODULE}.write_banter",
            new_callable=AsyncMock,
            return_value=([DialogueLine(host, "Back in the studio.")], None),
        ) as banter,
        patch(f"{PRODUCER_MODULE}.synthesize", new_callable=AsyncMock, return_value=_fake_path()),
        patch(f"{PRODUCER_MODULE}.synthesize_dialogue", new_callable=AsyncMock, side_effect=synthesize_dialogue),
        patch(f"{PRODUCER_MODULE}._try_crossfade", new_callable=AsyncMock, return_value=_fake_path()),
        patch(f"{PRODUCER_MODULE}.concat_files", return_value=_fake_path()),
        patch(f"{PRODUCER_MODULE}._apply_talk_bed", new_callable=AsyncMock, return_value=_fake_path()),
        patch(f"{PRODUCER_MODULE}.fetch_home_context", new_callable=AsyncMock),
    ):
        await _run_until_queue_depth(queue, state, config, queue.qsize() + 1)

    expected = () if scenario in ("selected_only", "urgent_speech_ahead", "first_song_during_render") else (audible,)
    assert intro.await_args_list[0].kwargs["playback_tracks"] == expected
    assert banter.await_args_list[0].kwargs["playback_tracks"] == expected
    if scenario == "urgent_speech_ahead":
        assert queue.get_nowait() is urgent
    segment = queue.get_nowait()
    assert segment.type is SegmentType.BANTER
    assert queue.get_nowait() is buffered
    if scenario in ("selected_only", "urgent_speech_ahead"):
        assert not segment.metadata.get("transition_track_ref")
        assert segment.metadata[AIR_NEXT_PREDECESSOR_EPOCH_KEY] == 0
        assert segment.air_next_force_revision == state.force_next_revision
    else:
        retried = scenario in ("boundary_during_render", "first_song_during_render")
        if retried:
            assert intro.await_args_list[1].kwargs["playback_tracks"][-1] == replacement
            assert banter.await_args_list[1].kwargs["playback_tracks"][-1] == replacement
        predecessor = replacement if retried else audible
        assert segment.metadata["transition_track_ref"] == predecessor.cache_key
        assert segment.metadata[AIR_NEXT_PREDECESSOR_EPOCH_KEY] == state.audible_playback_epoch
        assert segment.air_next_force_revision == state.force_next_revision


@pytest.mark.asyncio
@pytest.mark.parametrize("has_voice", [True, False])
async def test_no_model_air_next_credits_the_audible_song_before_stock_banter(tmp_path, has_voice):
    state = _make_state()
    config = _make_config()
    config.tmp_dir = config.cache_dir = tmp_path
    queue: asyncio.Queue[Segment] = asyncio.Queue(maxsize=8)
    stock = tmp_path / "stock.mp3"
    stock.write_bytes(b"stock banter")
    track = state.playlist[0]
    state.on_stream_segment(
        Segment(SegmentType.MUSIC, _fake_path(), metadata={"title": track.title, "artist": track.artist})
    )
    state.set_force_next(SegmentType.BANTER)
    state.operator_force_pending = SegmentType.BANTER

    def render(text, voice, path, **kwargs):
        assert track.title in text and track.artist in text
        if not has_voice:
            raise RuntimeError("voice unavailable")
        path.write_bytes(b"credit")

    def concat(paths, output, *args, **kwargs):
        output.write_bytes(b" ".join(path.read_bytes() for path in paths))

    with (
        patch(f"{SCRIPTWRITER_MODULE}.has_script_llm", return_value=False),
        patch(f"{PRODUCER_MODULE}._pick_packaged_banter_clip", return_value=stock),
        patch(f"{PRODUCER_MODULE}.synthesize", side_effect=render),
        patch(f"{PRODUCER_MODULE}.concat_files", side_effect=concat),
    ):
        await _run_until_queued(queue, state, config)

    segment = queue.get_nowait()
    if has_voice:
        assert segment.path.read_bytes() == b"credit stock banter"
        assert segment.metadata[AIR_NEXT_PREDECESSOR_EPOCH_KEY] == state.audible_playback_epoch
        assert segment.ephemeral
    else:
        assert segment.path == stock
        assert AIR_NEXT_PREDECESSOR_EPOCH_KEY not in segment.metadata
    assert stock.read_bytes() == b"stock banter"


@pytest.mark.asyncio
@pytest.mark.parametrize("superseded", [False, True])
async def test_stale_air_next_preserves_owned_request_behind_background_music_pin(tmp_path, superseded):
    state = _make_state()
    config = _make_config()
    config.tmp_dir = config.cache_dir = tmp_path
    queue: asyncio.Queue[Segment] = asyncio.Queue(maxsize=8)
    opening, pinned = state.playlist

    def play(track):
        state.on_stream_segment(
            Segment(SegmentType.MUSIC, _fake_path(), metadata={"title": track.title, "artist": track.artist})
        )

    play(opening)
    state.set_force_next(SegmentType.BANTER)
    state.operator_force_pending = SegmentType.BANTER
    source = tmp_path / "download.mp3"
    source.write_bytes(b"audio")
    forces_at_music_admission = []

    def render_banter(*args, **kwargs):
        play(pinned)
        assert state.force_next is None
        state.set_pinned_track(pinned)
        state.set_force_next(SegmentType.MUSIC)
        if superseded:
            state.operator_force_pending = None
        return _fake_path()

    def normalize(_source, destination, *_args, **_kwargs):
        Path(destination).write_bytes(b"normalized audio")

    with (
        patch(f"{SCRIPTWRITER_MODULE}.write_transition", return_value=(config.hosts[0], "Next up.", None)),
        patch(
            f"{SCRIPTWRITER_MODULE}.write_banter",
            return_value=([DialogueLine(config.hosts[0], "Back in the studio.")], None),
        ),
        patch(f"{PRODUCER_MODULE}.synthesize", return_value=_fake_path()),
        patch(f"{PRODUCER_MODULE}.synthesize_dialogue", side_effect=render_banter),
        patch(f"{PRODUCER_MODULE}._try_crossfade", return_value=_fake_path()),
        patch(f"{PRODUCER_MODULE}.concat_files", return_value=_fake_path()),
        patch(f"{PRODUCER_MODULE}._apply_talk_bed", return_value=_fake_path()),
        patch(f"{PRODUCER_MODULE}.download_track", return_value=source),
        patch(f"{PRODUCER_MODULE}.normalize", side_effect=normalize),
        patch(f"{PRODUCER_MODULE}.fetch_home_context", new_callable=AsyncMock),
        patch(
            f"{PRODUCER_MODULE}._schedule_restart_handoff_spool",
            side_effect=lambda *_a, **_kw: forces_at_music_admission.append(state.force_next),
        ),
    ):
        await _run_until_queued(queue, state, config)

    segment = queue.get_nowait()
    assert segment.type is SegmentType.MUSIC
    assert segment.metadata["title_only"] == pinned.title
    assert not segment.metadata.get("air_next")
    assert forces_at_music_admission[0] is (None if superseded else SegmentType.BANTER)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("boundary", "change"),
    [
        ("render", "none"),
        ("queue", "none"),
        ("queue", "replacement"),
        ("queue", "replacement_consumed"),
        ("queue", "revocation"),
        ("queue", "entity_mute"),
        ("queue", "superseding_force"),
    ],
)
async def test_air_next_retries_only_the_still_authorized_home_directive(tmp_path, boundary, change):
    from mammamiradio.hosts.scriptwriter import write_banter
    from mammamiradio.scheduling.queue_mutations import drop_segment_moment_receipts
    from mammamiradio.web.streamer import _clear_home_context_usage

    state = _make_state()
    config = _make_config()
    config.tmp_dir = config.cache_dir = tmp_path
    config.homeassistant.enabled = config.homeassistant.context_enabled = True
    config.ha_token = ""
    queue: asyncio.Queue[Segment] = asyncio.Queue(maxsize=8)
    store = state.moment_store = _moment_store()
    receipt = store.record(lane="next_break", family="test_event", public_label="Event")
    directive = "Cover the opening bell."
    entity_id = "binary_sensor.example_opening_bell"
    source = f"ha:{entity_id}"
    state.ha_pending_directive = directive
    state.ha_pending_directive_source = source
    state.ha_pending_directive_moment_id = receipt

    def play(track):
        state.on_stream_segment(
            Segment(SegmentType.MUSIC, _fake_path(), metadata={"title": track.title, "artist": track.artist})
        )

    play(state.playlist[0])
    state.set_force_next(SegmentType.BANTER)
    state.operator_force_pending = SegmentType.BANTER
    prompts = []

    def generate(*, prompt, **kwargs):
        prompts.append(prompt)
        return {"lines": [{"host": config.hosts[0].name, "text": "Did you hear that bell?"}]}

    def synthesize(*args, **kwargs):
        if boundary == "render" and len(prompts) == 1:
            play(state.playlist[1])
        return _fake_path()

    with (
        patch(f"{SCRIPTWRITER_MODULE}._generate_json_response_with_language_guard", side_effect=generate),
        patch(f"{SCRIPTWRITER_MODULE}.write_transition", return_value=(config.hosts[0], "Next up.", None)),
        patch(f"{PRODUCER_MODULE}.synthesize", new_callable=AsyncMock, return_value=_fake_path()),
        patch(f"{PRODUCER_MODULE}.synthesize_dialogue", new_callable=AsyncMock, side_effect=synthesize),
        patch(f"{PRODUCER_MODULE}._try_crossfade", new_callable=AsyncMock, return_value=_fake_path()),
        patch(f"{PRODUCER_MODULE}.concat_files", return_value=_fake_path()),
        patch(f"{PRODUCER_MODULE}._apply_talk_bed", new_callable=AsyncMock, return_value=_fake_path()),
    ):
        await _run_until_queued(queue, state, config)
        segment = queue.get_nowait()
        if boundary == "queue":
            assert segment.metadata["ritual_moment_id"] == receipt
            assert not state.ha_pending_directive
            play(state.playlist[1])
            if change in ("replacement", "replacement_consumed"):
                state.ha_pending_directive = "Cover a newer event."
                state.ha_pending_directive_source = "operator"
                if change == "replacement_consumed":
                    await write_banter(state, config)
                    assert "Cover a newer event." in prompts[-1]
            elif change == "revocation":
                state.home_context_policy_generation += 1
            elif change == "entity_mute":
                _clear_home_context_usage(state, config, entity_id)
            elif change == "superseding_force":
                state.operator_force_pending = SegmentType.NEWS_FLASH
                state.set_force_next(SegmentType.NEWS_FLASH)
            reason = GenerationWasteReason.STALE_PLAYED_TRACK_REF
            state.record_discard(segment, reason, already_counted_in_produced=True)
            drop_segment_moment_receipts(state, segment, reason)
            if change != "none":
                assert state.ha_pending_directive == ("Cover a newer event." if change == "replacement" else "")
                assert store.rows[0].status == "dropped"
                expected_force = SegmentType.NEWS_FLASH if change == "superseding_force" else SegmentType.BANTER
                assert state.force_next is expected_force
                return
            assert (state.ha_pending_directive, state.ha_pending_directive_source) == (directive, source)
            assert state.ha_pending_directive_moment_id == receipt
            await _run_until_queued(queue, state, config)
            segment = queue.get_nowait()

    assert len(prompts) == 2
    assert all(directive in prompt for prompt in prompts)
    assert segment.metadata["ritual_moment_id"] == receipt
    assert not state.ha_pending_directive
    assert store.rows[0].status == "elected"


@pytest.mark.asyncio
async def test_transition_failure_recovers_listener_pin_from_successful_banter_sibling():
    state = _make_state()
    config = _make_config()
    queue: asyncio.Queue[Segment] = asyncio.Queue(maxsize=8)
    requested_track = state.playlist[0]
    request = {
        "name": "Luca",
        "message": f"Play {requested_track.title}",
        "type": "song_request",
        "song_found": True,
        "song_error": False,
        "song_track": requested_track.display,
        "song_track_obj": requested_track,
        "song_pinned": False,
        "banter_cycles_missed": 0,
    }
    state.pending_requests.append(request)
    host = config.hosts[0]
    planned = asyncio.Event()

    async def _write_banter(*_args, **_kwargs):
        _, commit = _plan_listener_request_block(state)
        assert commit is not None
        assert request["song_pinned"] is True
        assert state.pinned_track is requested_track
        planned.set()
        return [(host, "Dedicato a Luca.")], commit

    async def _failed_transition(*_args, **_kwargs):
        await planned.wait()
        state.session_stopped = True
        raise RuntimeError("transition failed")

    with (
        patch(f"{PRODUCER_MODULE}.next_segment_type", return_value=SegmentType.BANTER),
        patch(f"{SCRIPTWRITER_MODULE}.has_script_llm", return_value=True),
        patch(f"{SCRIPTWRITER_MODULE}.write_banter", side_effect=_write_banter),
        patch(f"{SCRIPTWRITER_MODULE}.write_transition", side_effect=_failed_transition),
        patch(f"{PRODUCER_MODULE}.fetch_home_context", new_callable=AsyncMock),
    ):
        task = asyncio.create_task(run_producer(queue, state, config))
        try:
            await asyncio.wait_for(planned.wait(), timeout=1.0)
            deadline = asyncio.get_running_loop().time() + 1.0
            while request["song_pinned"] or state.pinned_track is not None:
                if asyncio.get_running_loop().time() >= deadline:
                    raise TimeoutError("failed sibling did not release the listener pin")
                await asyncio.sleep(0)
        finally:
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task

    assert queue.empty()
    assert request in state.pending_requests
    assert request["song_pinned"] is False
    assert state.pinned_track is None
    assert state.force_next is None


@pytest.mark.asyncio
async def test_banter_no_llm_pending_request_bypasses_canned_clip_and_applies_commit():
    state = _make_state()
    config = _make_config()
    queue: asyncio.Queue[Segment] = asyncio.Queue(maxsize=8)

    requested = state.playlist[0]
    req = {
        "request_id": "demo-producer-request",
        "type": "song_request",
        "name": "Giulia",
        "message": f"Play {requested.title}",
        "song_found": True,
        "song_error": False,
        "song_track": requested.display,
        "song_track_obj": requested,
        "song_pinned": False,
        "banter_cycles_missed": 0,
    }
    state.pending_requests.append(req)
    canned_path = _fake_path()

    async def _hold_after_queue_commit(*_args, **_kwargs):
        await asyncio.Event().wait()

    with (
        patch(f"{PRODUCER_MODULE}.next_segment_type", return_value=SegmentType.BANTER),
        patch(f"{SCRIPTWRITER_MODULE}.has_script_llm", return_value=False),
        patch(f"{PRODUCER_MODULE}._pick_canned_clip", return_value=canned_path) as pick_canned,
        patch(f"{PRODUCER_MODULE}.synthesize", new_callable=AsyncMock, return_value=_fake_path()),
        patch(f"{PRODUCER_MODULE}.synthesize_dialogue", new_callable=AsyncMock, return_value=_fake_path()),
        patch(f"{PRODUCER_MODULE}._try_crossfade", new_callable=AsyncMock, return_value=_fake_path()),
        patch(f"{PRODUCER_MODULE}.concat_files", return_value=_fake_path()),
        patch(f"{PRODUCER_MODULE}._apply_talk_bed", new_callable=AsyncMock, return_value=_fake_path()),
        patch(f"{PRODUCER_MODULE}.fetch_home_context", new_callable=AsyncMock),
        patch(f"{PRODUCER_MODULE}._consume_queued_banter_milestone", side_effect=_hold_after_queue_commit),
    ):
        await _run_until_queued(queue, state, config)

    pick_canned.assert_not_called()
    assert req not in state.pending_requests
    assert state.listener_request_handoff is not None
    seg = queue.get_nowait()
    assert requested.display in str(seg.metadata.get("lines"))
    assert "memory_extraction" not in seg.metadata


def _ha_ctx_mock():
    """A HomeContext-shaped mock with the fields the producer HA block reads."""
    ctx = MagicMock()
    ctx.authorization_mode = HomeAuthorizationMode.LEGACY.value
    ctx.summary = ""
    ctx.events_summary = ""
    ctx.events = []
    ctx.raw_states = {}
    ctx.scored = []
    ctx.timestamp = 0.0
    ctx.mood = ""
    ctx.weather_arc = ""
    ctx.mood_en = ""
    ctx.weather_arc_en = ""
    ctx.events_summary_en = ""
    ctx.last_event_label_en = ""
    ctx.radio_events = []
    ctx.ritual_recipe_matches = []
    ctx.ritual_public_families = []
    ctx.ritual_recipe_audit = []
    return ctx


def test_radio_event_directive_uses_next_break_path():
    state = _make_state()
    event = HomeEvent("script.kitchen_tts", "Kitchen TTS", "off", "on", time.time())
    match = RadioEventMatch(
        rule_id="tts_script_started",
        mode="directive",
        directive="One of the house voices just spoke.",
        event=event,
        cooldown_seconds=60,
        matched_at=time.time(),
    )

    with patch(f"{PRODUCER_MODULE}.commit_radio_event_directive") as commit:
        gag_events = _apply_radio_event_matches(state, [match])

    assert gag_events == []
    assert state.ha_pending_directive == "One of the house voices just spoke."
    commit.assert_called_once_with(match)


def test_radio_event_directive_clears_stale_ritual_receipt_id():
    state = _make_state()
    state.ha_pending_directive_moment_id = "stale-ritual-id"
    event = HomeEvent("script.kitchen_tts", "Kitchen TTS", "off", "on", time.time())
    match = RadioEventMatch(
        rule_id="tts_script_started",
        mode="directive",
        directive="One of the house voices just spoke.",
        event=event,
        cooldown_seconds=60,
        matched_at=time.time(),
    )

    with patch(f"{PRODUCER_MODULE}.commit_radio_event_directive"):
        _apply_radio_event_matches(state, [match])

    assert state.ha_pending_directive == "One of the house voices just spoke."
    assert state.ha_pending_directive_moment_id == ""


def test_radio_event_directive_does_not_override_existing_directive():
    state = _make_state()
    state.ha_pending_directive = "legacy directive"
    event = HomeEvent("script.kitchen_tts", "Kitchen TTS", "off", "on", time.time())
    match = RadioEventMatch(
        rule_id="tts_script_started",
        mode="directive",
        directive="new directive",
        event=event,
        cooldown_seconds=60,
        matched_at=time.time(),
    )

    with patch(f"{PRODUCER_MODULE}.commit_radio_event_directive") as commit:
        gag_events = _apply_radio_event_matches(state, [match])

    assert gag_events == []
    assert state.ha_pending_directive == "legacy directive"
    commit.assert_not_called()


def test_radio_event_gag_feeds_ledger_event_path():
    state = _make_state()
    event = HomeEvent(
        "binary_sensor.example_phone_charging",
        "A household device started charging",
        "off",
        "on",
        time.time(),
        force_gag_candidate=True,
        gag_cooldown_seconds=120,
    )
    match = RadioEventMatch(
        rule_id="device_charging",
        mode="gag",
        directive="",
        event=event,
        cooldown_seconds=120,
        matched_at=time.time(),
    )

    assert _apply_radio_event_matches(state, [match]) == [event]
    assert state.ha_pending_directive == ""


def _ha_state(value: object, **attrs: object) -> dict:
    return {"state": value, "attributes": attrs}


def test_ritual_recipe_directive_uses_next_break_path():
    clear_ritual_recipe_cooldowns()
    state = _make_state()
    matches = match_ritual_recipes(
        None,
        {"sensor.example_kitchen_coffee_power": _ha_state("0", friendly_name="Kitchen coffee machine power")},
        {"sensor.example_kitchen_coffee_power": _ha_state("80", friendly_name="Kitchen coffee machine power")},
        now=100.0,
    )

    with patch(f"{PRODUCER_MODULE}.commit_ritual_recipe_match") as commit:
        gag_events, interrupt = _apply_ritual_recipe_matches(state, matches)

    assert gag_events == []
    assert interrupt is None
    assert "Morning launch" in state.ha_pending_directive
    commit.assert_called_once_with(matches[0])


def test_ritual_recipe_directive_does_not_override_existing_directive():
    clear_ritual_recipe_cooldowns()
    state = _make_state()
    state.ha_pending_directive = "legacy directive"
    matches = match_ritual_recipes(
        None,
        {"sensor.example_kitchen_coffee_power": _ha_state("0", friendly_name="Kitchen coffee machine power")},
        {"sensor.example_kitchen_coffee_power": _ha_state("80", friendly_name="Kitchen coffee machine power")},
        now=100.0,
    )

    with patch(f"{PRODUCER_MODULE}.commit_ritual_recipe_match") as commit:
        gag_events, interrupt = _apply_ritual_recipe_matches(state, matches)

    assert gag_events == []
    assert interrupt is None
    assert state.ha_pending_directive == "legacy directive"
    commit.assert_not_called()


def test_ritual_recipe_gag_feeds_ledger_event_path_without_spending_recipe_cooldown():
    clear_ritual_recipe_cooldowns()
    state = _make_state()
    matches = match_ritual_recipes(
        None,
        {
            "binary_sensor.example_fridge_door": _ha_state(
                "off", device_class="door", friendly_name="Kitchen fridge door"
            )
        },
        {
            "binary_sensor.example_fridge_door": _ha_state(
                "on", device_class="door", friendly_name="Kitchen fridge door"
            )
        },
        now=200.0,
    )

    with patch(f"{PRODUCER_MODULE}.commit_ritual_recipe_match") as commit:
        gag_events, interrupt = _apply_ritual_recipe_matches(state, matches)

    assert interrupt is None
    assert state.ha_pending_directive == ""
    assert len(gag_events) == 1
    assert gag_events[0].label == "Kitchen ritual"
    assert gag_events[0].force_gag_candidate is True
    assert gag_events[0].ritual_family == matches[0].recipe.family
    commit.assert_not_called()


def test_ritual_recipe_safety_interrupt_preserves_interrupt_lane():
    clear_ritual_recipe_cooldowns()
    state = _make_state()
    matches = _interrupt_lane_matches(now=300.0)

    with patch(f"{PRODUCER_MODULE}.commit_ritual_recipe_match") as commit:
        gag_events, interrupt = _apply_ritual_recipe_matches(state, matches)

    assert gag_events == []
    assert interrupt is not None
    assert interrupt.match is matches[0]
    assert isinstance(interrupt.spec, InterruptSpec)
    assert interrupt.spec.urgency == "urgent"
    assert "Test moment" in interrupt.spec.directive
    assert state.ha_pending_directive == ""
    commit.assert_not_called()


def test_ritual_recipe_safety_interrupt_can_supersede_existing_directive():
    clear_ritual_recipe_cooldowns()
    state = _make_state()
    state.ha_pending_directive = "legacy directive"
    matches = _interrupt_lane_matches(now=310.0)

    with patch(f"{PRODUCER_MODULE}.commit_ritual_recipe_match") as commit:
        gag_events, interrupt = _apply_ritual_recipe_matches(state, matches)

    assert gag_events == []
    assert interrupt is not None
    assert interrupt.match is matches[0]
    assert interrupt.spec.urgency == "urgent"
    assert state.ha_pending_directive == "legacy directive"
    commit.assert_not_called()


@pytest.mark.asyncio
async def test_producer_commits_ritual_interrupt_cooldown_only_after_interrupt_fires():
    clear_ritual_recipe_cooldowns()
    state = _make_state()
    config = _make_config()
    config.homeassistant.enabled = True
    config.ha_token = "fake-token"
    config.homeassistant.url = "http://ha.local:8123"
    queue: asyncio.Queue[Segment] = asyncio.Queue(maxsize=8)
    matches = _interrupt_lane_matches(now=320.0)
    ha_context = _ha_ctx_mock()
    ha_context.ritual_recipe_matches = matches

    with (
        patch(f"{PRODUCER_MODULE}.next_segment_type", return_value=SegmentType.BANTER),
        patch(f"{SCRIPTWRITER_MODULE}.has_script_llm", return_value=False),
        patch(f"{PRODUCER_MODULE}._pick_canned_clip", return_value=_fake_path()),
        patch(f"{PRODUCER_MODULE}.fetch_home_context", new_callable=AsyncMock, return_value=ha_context),
        patch(f"{PRODUCER_MODULE}.check_reactive_triggers", return_value=None),
        patch(f"{PRODUCER_MODULE}._fire_interrupt", new_callable=AsyncMock, return_value="fired") as fire,
        patch(f"{PRODUCER_MODULE}.commit_ritual_recipe_match") as commit,
    ):
        await _run_until_queued(queue, state, config)

    fire.assert_awaited_once()
    assert isinstance(fire.await_args.args[1], InterruptSpec)
    commit.assert_called_once_with(matches[0])


@pytest.mark.asyncio
async def test_producer_keeps_ritual_interrupt_cooldown_when_global_cooldown_suppresses():
    clear_ritual_recipe_cooldowns()
    state = _make_state()
    config = _make_config()
    config.homeassistant.enabled = True
    config.ha_token = "fake-token"
    config.homeassistant.url = "http://ha.local:8123"
    queue: asyncio.Queue[Segment] = asyncio.Queue(maxsize=8)
    matches = _interrupt_lane_matches(now=330.0)
    ha_context = _ha_ctx_mock()
    ha_context.ritual_recipe_matches = matches

    with (
        patch(f"{PRODUCER_MODULE}.next_segment_type", return_value=SegmentType.BANTER),
        patch(f"{SCRIPTWRITER_MODULE}.has_script_llm", return_value=False),
        patch(f"{PRODUCER_MODULE}._pick_canned_clip", return_value=_fake_path()),
        patch(f"{PRODUCER_MODULE}.fetch_home_context", new_callable=AsyncMock, return_value=ha_context),
        patch(f"{PRODUCER_MODULE}.check_reactive_triggers", return_value=None),
        patch(f"{PRODUCER_MODULE}._fire_interrupt", new_callable=AsyncMock, return_value="cooldown") as fire,
        patch(f"{PRODUCER_MODULE}.commit_ritual_recipe_match") as commit,
    ):
        await _run_until_queued(queue, state, config)

    fire.assert_awaited_once()
    commit.assert_not_called()


# --- Moment Receipts wiring (elected / dropped rows per delivery lane) ---


def _moment_store():
    from mammamiradio.home.moment_receipts import MomentStore

    return MomentStore()


# The shipped catalog contains no interrupt-lane recipe. These tests pass a
# test-local recipe to exercise the retained ritual interrupt path without
# adding a shipped trigger.
_INTERRUPT_LANE_TEST_RECIPE = RitualRecipe(
    id="test_interrupt_lane",
    family="test_interrupt_lane",
    public_family_label="Test moment",
    delivery_lane="interrupt",
    privacy_class="private",
    cooldown_seconds=10 * 60,
    min_confidence=0.8,
    interrupt_urgency="urgent",
    evidence_patterns=(
        RitualEvidencePattern(
            id="test_interrupt_trigger",
            label="test interrupt trigger",
            domains=("binary_sensor",),
            device_classes=("occupancy",),
            from_states=("off",),
            to_states=("on",),
            confidence=0.95,
        ),
    ),
    directive="Test moment detected. Interrupt and react.",
    sample_host_framing=("Test department, subito.",),
)


def _interrupt_lane_matches(now: float):
    return match_ritual_recipes(
        [_INTERRUPT_LANE_TEST_RECIPE],
        {
            "binary_sensor.example_test_interrupt_source": _ha_state(
                "off", device_class="occupancy", friendly_name="Test Interrupt Source"
            )
        },
        {
            "binary_sensor.example_test_interrupt_source": _ha_state(
                "on", device_class="occupancy", friendly_name="Test Interrupt Source"
            )
        },
        now=now,
    )


def test_a_door_opening_has_no_audio_consequence():
    """An ordinary door transition must not alter playback or arm an interrupt.

    The matcher-level test covers catalog selection. This test verifies the
    resulting producer state.
    """
    clear_ritual_recipe_cooldowns()
    state = _make_state()
    entity_id = "binary_sensor.example_test_front_door"
    attrs = {"device_class": "door", "friendly_name": "Test Front Door", "area_name": "Test Hallway"}
    matches = match_ritual_recipes(
        None,
        {entity_id: {"state": "off", "attributes": dict(attrs)}},
        {entity_id: {"state": "on", "attributes": dict(attrs)}},
        now=300.0,
    )

    assert matches == [], f"door produced {[(m.recipe.id, m.recipe.delivery_lane) for m in matches]}"

    gag_events, interrupt = _apply_ritual_recipe_matches(state, matches)

    assert interrupt is None, "a door opening must never arm an interrupt"
    assert gag_events == []
    assert state.interrupt_slot is None, "no bridge audio may be armed"
    assert state.ha_pending_directive == ""
    assert state.chaos_pending is None, "a door must not seize the chaos slot"


def _coffee_directive_matches(now: float):
    return match_ritual_recipes(
        None,
        {"sensor.example_kitchen_coffee_power": _ha_state("0", friendly_name="Kitchen coffee machine power")},
        {"sensor.example_kitchen_coffee_power": _ha_state("80", friendly_name="Kitchen coffee machine power")},
        now=now,
    )


def test_ritual_directive_records_elected_moment_and_threads_id():
    clear_ritual_recipe_cooldowns()
    state = _make_state()
    state.moment_store = _moment_store()
    matches = _coffee_directive_matches(400.0)

    with patch(f"{PRODUCER_MODULE}.commit_ritual_recipe_match"):
        _apply_ritual_recipe_matches(state, matches)

    (row,) = state.moment_store.rows
    assert row.status == "elected"
    assert row.lane == "directive"
    assert row.family == "morning_launch"
    assert row.public_label == "Morning launch"
    assert row.entity_id == "sensor.example_kitchen_coffee_power"
    # The receipt id travels with the directive toward the consuming banter.
    assert state.ha_pending_directive_moment_id == row.id


def test_ritual_directive_slot_busy_records_dropped_moment():
    clear_ritual_recipe_cooldowns()
    state = _make_state()
    state.moment_store = _moment_store()
    state.ha_pending_directive = "legacy directive"
    matches = _coffee_directive_matches(410.0)

    with patch(f"{PRODUCER_MODULE}.commit_ritual_recipe_match") as commit:
        _apply_ritual_recipe_matches(state, matches)

    (row,) = state.moment_store.rows
    assert row.status == "dropped"
    assert row.drop_reason == "directive_slot_busy"
    assert state.ha_pending_directive_moment_id == ""
    commit.assert_not_called()


def test_ritual_interrupt_slot_busy_records_dropped_moment():
    clear_ritual_recipe_cooldowns()
    state = _make_state()
    state.moment_store = _moment_store()
    state.force_next = SegmentType.BANTER  # interrupt lane guard trips
    matches = _interrupt_lane_matches(now=420.0)

    gag_events, interrupt = _apply_ritual_recipe_matches(state, matches)

    assert interrupt is None
    assert gag_events == []
    (row,) = state.moment_store.rows
    assert row.status == "dropped"
    assert row.drop_reason == "interrupt_slot_busy"
    assert row.lane == "interrupt"


def test_ritual_moment_recording_survives_store_failure():
    clear_ritual_recipe_cooldowns()
    state = _make_state()
    state.moment_store = _moment_store()
    matches = _coffee_directive_matches(430.0)

    with (
        patch(f"{PRODUCER_MODULE}.commit_ritual_recipe_match"),
        patch.object(state.moment_store, "record", side_effect=RuntimeError("disk on fire")),
    ):
        _apply_ritual_recipe_matches(state, matches)

    # Recording failed silently; the directive still landed (audio-path first).
    assert "Morning launch" in state.ha_pending_directive
    assert state.ha_pending_directive_moment_id == ""


def test_ritual_lanes_work_without_a_store():
    clear_ritual_recipe_cooldowns()
    state = _make_state()
    assert state.moment_store is None
    matches = _coffee_directive_matches(440.0)

    with patch(f"{PRODUCER_MODULE}.commit_ritual_recipe_match"):
        _apply_ritual_recipe_matches(state, matches)

    assert "Morning launch" in state.ha_pending_directive
    assert state.ha_pending_directive_moment_id == ""


@pytest.mark.asyncio
async def test_producer_queues_audio_when_moment_store_save_raises():
    state = _make_state()
    state.moment_store = MagicMock()
    state.moment_store.save_if_dirty.side_effect = RuntimeError("disk full")
    config = _make_config()
    queue: asyncio.Queue[Segment] = asyncio.Queue(maxsize=8)

    with (
        patch(f"{PRODUCER_MODULE}.next_segment_type", return_value=SegmentType.BANTER),
        patch(f"{SCRIPTWRITER_MODULE}.has_script_llm", return_value=False),
        patch(f"{PRODUCER_MODULE}._pick_canned_clip", return_value=_fake_path()),
        patch(f"{PRODUCER_MODULE}.fetch_home_context", new_callable=AsyncMock),
    ):
        await _run_until_queued(queue, state, config)

    assert queue.qsize() == 1
    assert queue.get_nowait().type == SegmentType.BANTER
    state.moment_store.save_if_dirty.assert_called()


@pytest.mark.asyncio
async def test_producer_records_interrupt_moment_elected_on_fire():
    clear_ritual_recipe_cooldowns()
    state = _make_state()
    state.moment_store = _moment_store()
    config = _make_config()
    config.homeassistant.enabled = True
    config.ha_token = "fake-token"
    config.homeassistant.url = "http://ha.local:8123"
    queue: asyncio.Queue[Segment] = asyncio.Queue(maxsize=8)
    matches = _interrupt_lane_matches(now=450.0)
    ha_context = _ha_ctx_mock()
    ha_context.ritual_recipe_matches = matches

    with (
        patch(f"{PRODUCER_MODULE}.next_segment_type", return_value=SegmentType.BANTER),
        patch(f"{SCRIPTWRITER_MODULE}.has_script_llm", return_value=False),
        patch(f"{PRODUCER_MODULE}._pick_canned_clip", return_value=_fake_path()),
        patch(f"{PRODUCER_MODULE}.fetch_home_context", new_callable=AsyncMock, return_value=ha_context),
        patch(f"{PRODUCER_MODULE}.check_reactive_triggers", return_value=None),
        patch(f"{PRODUCER_MODULE}._fire_interrupt", new_callable=AsyncMock, return_value="fired"),
        patch(f"{PRODUCER_MODULE}.commit_ritual_recipe_match"),
    ):
        await _run_until_queued(queue, state, config)

    elected = [r for r in state.moment_store.rows if r.status == "elected"]
    assert len(elected) == 1
    assert elected[0].lane == "interrupt"
    assert elected[0].family == "test_interrupt_lane"
    assert state.ha_pending_directive_moment_id == elected[0].id


@pytest.mark.asyncio
async def test_fire_interrupt_demotes_clobbered_directive_receipt(tmp_path):
    """A live cut-in overwrites any pending directive; if that directive carried
    an elected receipt (its recipe cooldown already spent), the row is demoted —
    it can never air, and 'waiting for its break' would be a lie."""
    from mammamiradio.core.models import InterruptSpec as _Spec
    from mammamiradio.scheduling.producer import _fire_interrupt

    state = _make_state()
    state.moment_store = _moment_store()
    row_id = state.moment_store.record(lane="directive", family="morning_launch", public_label="Morning launch")
    state.ha_pending_directive = "React to the coffee machine."
    state.ha_pending_directive_moment_id = row_id

    fired = await _fire_interrupt(
        state,
        _Spec(directive="Leak! React NOW.", urgency="urgent", cooldown=600),
        asyncio.Queue(maxsize=4),
        None,
        bridge_tmp_dir=tmp_path,
    )

    assert fired is True
    (row,) = state.moment_store.rows
    assert row.status == "dropped"
    assert row.drop_reason == "interrupt_override"
    assert state.ha_pending_directive_moment_id == ""


@pytest.mark.asyncio
async def test_producer_records_interrupt_moment_dropped_on_cooldown_suppression():
    clear_ritual_recipe_cooldowns()
    state = _make_state()
    state.moment_store = _moment_store()
    config = _make_config()
    config.homeassistant.enabled = True
    config.ha_token = "fake-token"
    config.homeassistant.url = "http://ha.local:8123"
    queue: asyncio.Queue[Segment] = asyncio.Queue(maxsize=8)
    matches = _interrupt_lane_matches(now=460.0)
    ha_context = _ha_ctx_mock()
    ha_context.ritual_recipe_matches = matches

    with (
        patch(f"{PRODUCER_MODULE}.next_segment_type", return_value=SegmentType.BANTER),
        patch(f"{SCRIPTWRITER_MODULE}.has_script_llm", return_value=False),
        patch(f"{PRODUCER_MODULE}._pick_canned_clip", return_value=_fake_path()),
        patch(f"{PRODUCER_MODULE}.fetch_home_context", new_callable=AsyncMock, return_value=ha_context),
        patch(f"{PRODUCER_MODULE}.check_reactive_triggers", return_value=None),
        patch(f"{PRODUCER_MODULE}._fire_interrupt", new_callable=AsyncMock, return_value="cooldown"),
        patch(f"{PRODUCER_MODULE}.commit_ritual_recipe_match"),
    ):
        await _run_until_queued(queue, state, config)

    (row,) = state.moment_store.rows
    assert row.status == "dropped"
    assert row.drop_reason == "interrupt_cooldown"
    assert state.ha_pending_directive_moment_id == ""


@pytest.mark.asyncio
async def test_producer_records_interrupt_moment_dropped_when_bridge_is_unavailable():
    clear_ritual_recipe_cooldowns()
    state = _make_state()
    state.moment_store = _moment_store()
    config = _make_config()
    config.homeassistant.enabled = True
    config.ha_token = "fake-token"
    config.homeassistant.url = "http://ha.local:8123"
    queue: asyncio.Queue[Segment] = asyncio.Queue(maxsize=8)
    matches = _interrupt_lane_matches(now=470.0)
    ha_context = _ha_ctx_mock()
    ha_context.ritual_recipe_matches = matches

    with (
        patch(f"{PRODUCER_MODULE}.next_segment_type", return_value=SegmentType.BANTER),
        patch(f"{SCRIPTWRITER_MODULE}.has_script_llm", return_value=False),
        patch(f"{PRODUCER_MODULE}._pick_canned_clip", return_value=_fake_path()),
        patch(f"{PRODUCER_MODULE}.fetch_home_context", new_callable=AsyncMock, return_value=ha_context),
        patch(f"{PRODUCER_MODULE}.check_reactive_triggers", return_value=None),
        patch(
            f"{PRODUCER_MODULE}._fire_interrupt",
            new_callable=AsyncMock,
            return_value="bridge_unavailable",
        ),
        patch(f"{PRODUCER_MODULE}.commit_ritual_recipe_match"),
    ):
        await _run_until_queued(queue, state, config)

    (row,) = state.moment_store.rows
    assert row.status == "dropped"
    assert row.drop_reason == "interrupt_bridge_unavailable"
    assert state.ha_pending_directive_moment_id == ""


@pytest.mark.asyncio
async def test_producer_records_interrupt_moment_dropped_when_queue_drain_fails():
    clear_ritual_recipe_cooldowns()
    state = _make_state()
    state.moment_store = _moment_store()
    config = _make_config()
    config.homeassistant.enabled = True
    config.ha_token = "fake-token"
    config.homeassistant.url = "http://ha.local:8123"
    queue: asyncio.Queue[Segment] = asyncio.Queue(maxsize=8)
    matches = _interrupt_lane_matches(now=480.0)
    ha_context = _ha_ctx_mock()
    ha_context.ritual_recipe_matches = matches

    with (
        patch(f"{PRODUCER_MODULE}.next_segment_type", return_value=SegmentType.BANTER),
        patch(f"{SCRIPTWRITER_MODULE}.has_script_llm", return_value=False),
        patch(f"{PRODUCER_MODULE}._pick_canned_clip", return_value=_fake_path()),
        patch(f"{PRODUCER_MODULE}.fetch_home_context", new_callable=AsyncMock, return_value=ha_context),
        patch(f"{PRODUCER_MODULE}.check_reactive_triggers", return_value=None),
        patch(
            f"{PRODUCER_MODULE}._fire_interrupt",
            new_callable=AsyncMock,
            return_value="queue_drain_failed",
        ),
        patch(f"{PRODUCER_MODULE}.commit_ritual_recipe_match"),
    ):
        await _run_until_queued(queue, state, config)

    (row,) = state.moment_store.rows
    assert row.status == "dropped"
    assert row.drop_reason == "interrupt_queue_drain_failed"
    assert state.ha_pending_directive_moment_id == ""


@pytest.mark.asyncio
async def test_producer_records_gag_moment_for_ritual_sourced_bucket_only():
    from mammamiradio.home.evening_memory import EveningLedger, GagBucket

    state = _make_state()
    state.moment_store = _moment_store()
    ledger = EveningLedger()
    ledger.buckets["binary_sensor.example_fridge_door|off->on"] = GagBucket(
        entity_id="binary_sensor.example_fridge_door",
        label="Kitchen ritual",
        old_state="chiuso",
        new_state="aperto",
        count=3,
        first_ts=100.0,
        last_ts=200.0,
        ritual_family="fridge_freezer_raid",
    )
    state.evening_ledger = ledger
    config = _make_config()
    config.homeassistant.enabled = True
    config.ha_token = "fake-token"
    config.homeassistant.url = "http://ha.local:8123"
    queue: asyncio.Queue[Segment] = asyncio.Queue(maxsize=8)
    ha_context = _ha_ctx_mock()

    with (
        patch(f"{PRODUCER_MODULE}.next_segment_type", return_value=SegmentType.BANTER),
        patch(f"{SCRIPTWRITER_MODULE}.has_script_llm", return_value=False),
        patch(f"{PRODUCER_MODULE}._pick_canned_clip", return_value=_fake_path()),
        patch(f"{PRODUCER_MODULE}.fetch_home_context", new_callable=AsyncMock, return_value=ha_context),
        patch(f"{PRODUCER_MODULE}.check_reactive_triggers", return_value=None),
        patch.object(
            ledger,
            "offer_gag",
            return_value=("binary_sensor.example_fridge_door|off->on", "Il frigo, di nuovo stasera."),
        ),
    ):
        await _run_until_queued(queue, state, config)

    (row,) = state.moment_store.rows
    assert row.lane == "running_gag"
    assert row.family == "fridge_freezer_raid"
    assert row.public_label == "Kitchen ritual"
    assert row.count == 3
    # This harness has no LLM, so the banter fell back to a canned clip: the
    # elected row is honestly demoted by the queue-commit callback (the gag
    # never rode the aired banter) and the id slot is consumed.
    assert row.status == "dropped"
    assert row.drop_reason == "canned_fallback"
    assert state.ha_running_gag_moment_id == ""


@pytest.mark.asyncio
async def test_generated_running_gag_carries_receipt_until_stream_marks_airing(tmp_path):
    from mammamiradio.home.evening_memory import EveningLedger, GagBucket

    state = _make_state()
    state.moment_store = _moment_store()
    ledger = EveningLedger()
    key = "binary_sensor.example_fridge_door|off->on"
    ledger.buckets[key] = GagBucket(
        entity_id="binary_sensor.example_fridge_door",
        label="Kitchen ritual",
        old_state="chiuso",
        new_state="aperto",
        count=3,
        first_ts=100.0,
        last_ts=200.0,
        ritual_family="fridge_freezer_raid",
    )
    state.evening_ledger = ledger
    config = _make_config()
    config.homeassistant.enabled = True
    config.ha_token = "fake-token"
    config.homeassistant.url = "http://ha.local:8123"
    config.tmp_dir = tmp_path
    config.cache_dir = tmp_path
    queue: asyncio.Queue[Segment] = asyncio.Queue(maxsize=8)
    ha_context = _ha_ctx_mock()
    host = config.hosts[0]

    with (
        patch(f"{PRODUCER_MODULE}.next_segment_type", return_value=SegmentType.BANTER),
        patch(f"{SCRIPTWRITER_MODULE}.has_script_llm", return_value=True),
        patch.object(ledger, "offer_gag", return_value=(key, "Il frigo, di nuovo stasera.")),
        patch(
            f"{SCRIPTWRITER_MODULE}.write_banter", new_callable=AsyncMock, return_value=([(host, "Il frigo.")], None)
        ),
        patch(
            f"{SCRIPTWRITER_MODULE}.write_transition", new_callable=AsyncMock, return_value=(host, "Allora...", None)
        ),
        patch(f"{PRODUCER_MODULE}.synthesize", new_callable=AsyncMock, return_value=_fake_path()),
        patch(f"{PRODUCER_MODULE}.synthesize_dialogue", new_callable=AsyncMock, return_value=_fake_path()),
        patch(f"{PRODUCER_MODULE}._try_crossfade", new_callable=AsyncMock, return_value=_fake_path()),
        patch(f"{PRODUCER_MODULE}.concat_files", return_value=_fake_path()),
        patch(f"{PRODUCER_MODULE}.fetch_home_context", new_callable=AsyncMock, return_value=ha_context),
        patch(f"{PRODUCER_MODULE}.check_reactive_triggers", return_value=None),
    ):
        await _run_until_queued(queue, state, config)

    seg = queue.get_nowait()
    (row,) = state.moment_store.rows
    assert seg.metadata["gag_moment_id"] == row.id
    assert seg.metadata["ritual_moment_id"] is None
    assert row.status == "elected"
    assert row.lane == "running_gag"
    assert row.family == "fridge_freezer_raid"
    assert row.public_label == "Kitchen ritual"
    assert ledger.buckets[key].last_spoken_ts > 0
    assert state.ha_running_gag_moment_id == ""


@pytest.mark.asyncio
async def test_producer_records_no_gag_moment_for_plain_bucket():
    from mammamiradio.home.evening_memory import EveningLedger, GagBucket

    state = _make_state()
    state.moment_store = _moment_store()
    ledger = EveningLedger()
    ledger.buckets["switch.example_fan|off->on"] = GagBucket(
        entity_id="switch.example_fan",
        label="Ventilatore",
        old_state="spento",
        new_state="acceso",
        count=4,
    )
    state.evening_ledger = ledger
    config = _make_config()
    config.homeassistant.enabled = True
    config.ha_token = "fake-token"
    config.homeassistant.url = "http://ha.local:8123"
    queue: asyncio.Queue[Segment] = asyncio.Queue(maxsize=8)
    ha_context = _ha_ctx_mock()

    with (
        patch(f"{PRODUCER_MODULE}.next_segment_type", return_value=SegmentType.BANTER),
        patch(f"{SCRIPTWRITER_MODULE}.has_script_llm", return_value=False),
        patch(f"{PRODUCER_MODULE}._pick_canned_clip", return_value=_fake_path()),
        patch(f"{PRODUCER_MODULE}.fetch_home_context", new_callable=AsyncMock, return_value=ha_context),
        patch(f"{PRODUCER_MODULE}.check_reactive_triggers", return_value=None),
        patch.object(ledger, "offer_gag", return_value=("switch.example_fan|off->on", "Il ventilatore, di nuovo.")),
    ):
        await _run_until_queued(queue, state, config)

    # A plain home-event gag has no ritual moment in v1 — no receipt row.
    assert state.moment_store.rows == []
    assert state.ha_running_gag_moment_id == ""


@pytest.mark.asyncio
async def test_stock_copy_fallback_banter_never_wears_a_receipt(tmp_path):
    """REGRESSION (pre-ship audit P0): a stock-copy fallback return from
    write_banter leaves the LIVE directive id restored in state. The segment
    build must read ONLY the scriptwriter handoff slot, or the stock lines air
    wearing the moment's id and mint a false "aired" receipt."""
    state = _make_state()
    state.moment_store = _moment_store()
    row_id = state.moment_store.record(lane="directive", family="morning_launch", public_label="Morning launch")
    state.ha_pending_directive = "React to the coffee machine."
    state.ha_pending_directive_moment_id = row_id
    config = _make_config()
    config.tmp_dir = tmp_path
    config.cache_dir = tmp_path
    queue: asyncio.Queue[Segment] = asyncio.Queue(maxsize=8)
    host = config.hosts[0]
    # A plain return WITHOUT setting the handoff slot is exactly the stock-copy
    # fallback contract (the real except path clears the slot before returning).
    stock_lines = [(host, "Che serata, amici."), (host, "Davvero.")]

    with (
        patch(f"{PRODUCER_MODULE}.next_segment_type", return_value=SegmentType.BANTER),
        patch(f"{SCRIPTWRITER_MODULE}.has_script_llm", return_value=True),
        patch(f"{SCRIPTWRITER_MODULE}.write_banter", new_callable=AsyncMock, return_value=(stock_lines, None)),
        patch(
            f"{SCRIPTWRITER_MODULE}.write_transition", new_callable=AsyncMock, return_value=(host, "Allora...", None)
        ),
        patch(f"{PRODUCER_MODULE}.synthesize", new_callable=AsyncMock, return_value=_fake_path()),
        patch(f"{PRODUCER_MODULE}.synthesize_dialogue", new_callable=AsyncMock, return_value=_fake_path()),
        patch(f"{PRODUCER_MODULE}._try_crossfade", new_callable=AsyncMock, return_value=_fake_path()),
        patch(f"{PRODUCER_MODULE}.concat_files", return_value=_fake_path()),
        patch(f"{PRODUCER_MODULE}.fetch_home_context", new_callable=AsyncMock),
    ):
        await _run_until_queued(queue, state, config)

    seg = queue.get_nowait()
    assert seg.type == SegmentType.BANTER
    assert seg.metadata.get("ritual_moment_id") is None
    # The row never airs on stock copy; it stays live for the real retry.
    (row,) = state.moment_store.rows
    assert row.status == "elected"


@pytest.mark.asyncio
async def test_quality_gate_canned_fallback_demotes_consumed_directive_receipt(tmp_path):
    """If generated directive banter is replaced by a canned fallback, neither
    receipt it was carrying may stay "waiting for its break": the directive
    (and any running gag riding the same banter) was consumed and the canned
    clip cannot carry either to air. Regression coverage for a gap where only
    the ritual id was demoted inline and the gag id was left dangling until a
    successful queue (never reached if a later stale/enqueue-failure discard
    hits this same segment first)."""
    from mammamiradio.audio.audio_quality import AudioQualityError

    state = _make_state()
    state.moment_store = _moment_store()
    requested_track = state.playlist[0]
    listener_request = {
        "name": "Luca",
        "message": f"Play {requested_track.title}",
        "type": "song_request",
        "song_found": True,
        "song_error": False,
        "song_track": requested_track.display,
        "song_track_obj": requested_track,
        "song_pinned": False,
        "banter_cycles_missed": 0,
    }
    state.pending_requests.append(listener_request)
    row_id = state.moment_store.record(lane="directive", family="morning_launch", public_label="Morning launch")
    gag_row_id = state.moment_store.record(
        lane="running_gag", family="fridge_freezer_raid", public_label="Kitchen ritual"
    )
    config = _make_config()
    config.tmp_dir = tmp_path
    config.cache_dir = tmp_path
    queue: asyncio.Queue[Segment] = asyncio.Queue(maxsize=8)
    host = config.hosts[0]
    fallback = tmp_path / "canned.mp3"
    fallback.write_bytes(b"fake")

    async def _write_banter(*_args, **_kwargs):
        state.last_banter_ritual_moment_id = row_id
        state.ha_running_gag_moment_id = gag_row_id
        _, listener_commit = _plan_listener_request_block(state)
        return [(host, "La macchina del caffe si e svegliata.")], listener_commit

    quality_calls = 0

    def _quality_gate(*_args, **_kwargs):
        nonlocal quality_calls
        quality_calls += 1
        if quality_calls == 1:
            raise AudioQualityError("generated break is not airable")
        return None

    with (
        patch(f"{PRODUCER_MODULE}.next_segment_type", return_value=SegmentType.BANTER),
        patch(f"{SCRIPTWRITER_MODULE}.has_script_llm", return_value=True),
        patch(f"{SCRIPTWRITER_MODULE}.write_banter", new_callable=AsyncMock, side_effect=_write_banter),
        patch(
            f"{SCRIPTWRITER_MODULE}.write_transition", new_callable=AsyncMock, return_value=(host, "Allora...", None)
        ),
        patch(f"{PRODUCER_MODULE}.synthesize", new_callable=AsyncMock, return_value=_fake_path()),
        patch(f"{PRODUCER_MODULE}.synthesize_dialogue", new_callable=AsyncMock, return_value=_fake_path()),
        patch(f"{PRODUCER_MODULE}._try_crossfade", new_callable=AsyncMock, return_value=_fake_path()),
        patch(f"{PRODUCER_MODULE}.concat_files", return_value=_fake_path()),
        patch(f"{PRODUCER_MODULE}.validate_segment_audio", side_effect=_quality_gate),
        patch(f"{PRODUCER_MODULE}._pick_canned_clip", return_value=fallback),
        patch(f"{PRODUCER_MODULE}.fetch_home_context", new_callable=AsyncMock),
    ):
        await _run_until_queued(queue, state, config)

    seg = queue.get_nowait()
    assert seg.metadata.get("canned") is True
    assert seg.metadata.get("ritual_moment_id") is None
    assert seg.metadata.get("gag_moment_id") is None
    assert listener_request in state.pending_requests
    assert listener_request["song_pinned"] is False
    assert state.pinned_track is None
    rows_by_id = {row.id: row for row in state.moment_store.rows}
    assert rows_by_id[row_id].status == "dropped"
    assert rows_by_id[row_id].drop_reason == "canned_fallback"
    assert rows_by_id[gag_row_id].status == "dropped"
    assert rows_by_id[gag_row_id].drop_reason == "canned_fallback"
    assert state.last_banter_ritual_moment_id == ""
    assert state.ha_running_gag_moment_id == ""


@pytest.mark.asyncio
async def test_stale_discard_demotes_carried_moment_receipt(tmp_path):
    """A generated banter carrying an elected ritual receipt that loses the
    stale-playlist race in the shared discard epilogue (producer.py's
    ``_drop_segment_moment_receipts`` call at the stale-gate) must have its
    row demoted — otherwise the admin Moments panel shows it "waiting for its
    break" for up to a week for a moment that was actually discarded."""
    state = _make_state()
    state.moment_store = _moment_store()
    row_id = state.moment_store.record(lane="directive", family="morning_launch", public_label="Morning launch")
    config = _make_config()
    config.tmp_dir = tmp_path
    config.cache_dir = tmp_path
    queue: asyncio.Queue[Segment] = asyncio.Queue(maxsize=8)
    host = config.hosts[0]

    async def _write_banter(*_args, **_kwargs):
        state.last_banter_ritual_moment_id = row_id
        return [(host, "La macchina del caffe si e svegliata.")], None

    def _staling_probe(_path):
        # A source switch lands mid-build — the shared epilogue gate discards
        # this segment before it ever reaches the queue. (A same-source playlist
        # edit no longer does: speech is not bound to a rotation row, so a pool
        # that merely grew must not bin a finished render. This test is about
        # receipt demotion on discard, not about which axis triggered it.)
        state.source_revision += 1
        state.playlist_revision += 1
        return 1.0

    with (
        patch(f"{PRODUCER_MODULE}.next_segment_type", return_value=SegmentType.BANTER),
        patch(f"{SCRIPTWRITER_MODULE}.has_script_llm", return_value=True),
        patch(f"{SCRIPTWRITER_MODULE}.write_banter", new_callable=AsyncMock, side_effect=_write_banter),
        patch(
            f"{SCRIPTWRITER_MODULE}.write_transition", new_callable=AsyncMock, return_value=(host, "Allora...", None)
        ),
        patch(f"{PRODUCER_MODULE}.synthesize", new_callable=AsyncMock, return_value=_fake_path()),
        patch(f"{PRODUCER_MODULE}.synthesize_dialogue", new_callable=AsyncMock, return_value=_fake_path()),
        patch(f"{PRODUCER_MODULE}._try_crossfade", new_callable=AsyncMock, return_value=_fake_path()),
        patch(f"{PRODUCER_MODULE}.concat_files", return_value=_fake_path()),
        patch(f"{PRODUCER_MODULE}._probe_segment_duration", side_effect=_staling_probe),
        patch(f"{PRODUCER_MODULE}.fetch_home_context", new_callable=AsyncMock),
    ):
        task = asyncio.create_task(run_producer(queue, state, config))
        try:
            deadline = asyncio.get_event_loop().time() + 5.0
            while not (state.moment_store.rows and state.moment_store.rows[0].status == "dropped"):
                if asyncio.get_event_loop().time() > deadline:
                    raise TimeoutError("moment receipt was never demoted after the stale discard")
                await asyncio.sleep(0.05)
        finally:
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass

    assert queue.empty()  # discarded, never queued
    (row,) = state.moment_store.rows
    assert row.status == "dropped"
    assert row.drop_reason == "stale_source"


@pytest.mark.asyncio
async def test_enqueue_failure_demotes_carried_moment_receipt(tmp_path):
    """A generated banter carrying an elected ritual receipt whose enqueue
    fails (operator stopped the session mid-build) must have its row demoted
    at the ``_queue_segment`` failure site — the directive was already
    consumed and no retry will carry this receipt to air."""
    state = _make_state()
    state.moment_store = _moment_store()
    row_id = state.moment_store.record(lane="directive", family="morning_launch", public_label="Morning launch")
    config = _make_config()
    config.tmp_dir = tmp_path
    config.cache_dir = tmp_path
    queue: asyncio.Queue[Segment] = asyncio.Queue(maxsize=8)
    host = config.hosts[0]

    async def _write_banter(*_args, **_kwargs):
        state.last_banter_ritual_moment_id = row_id
        # Operator hit Stop while this banter was mid-build: the top-of-loop
        # gate already passed for this iteration, so this reaches the
        # _queue_segment() failure path instead of being caught earlier.
        state.session_stopped = True
        return [(host, "La macchina del caffe si e svegliata.")], None

    with (
        patch(f"{PRODUCER_MODULE}.next_segment_type", return_value=SegmentType.BANTER),
        patch(f"{SCRIPTWRITER_MODULE}.has_script_llm", return_value=True),
        patch(f"{SCRIPTWRITER_MODULE}.write_banter", new_callable=AsyncMock, side_effect=_write_banter),
        patch(
            f"{SCRIPTWRITER_MODULE}.write_transition", new_callable=AsyncMock, return_value=(host, "Allora...", None)
        ),
        patch(f"{PRODUCER_MODULE}.synthesize", new_callable=AsyncMock, return_value=_fake_path()),
        patch(f"{PRODUCER_MODULE}.synthesize_dialogue", new_callable=AsyncMock, return_value=_fake_path()),
        patch(f"{PRODUCER_MODULE}._try_crossfade", new_callable=AsyncMock, return_value=_fake_path()),
        patch(f"{PRODUCER_MODULE}.concat_files", return_value=_fake_path()),
        patch(f"{PRODUCER_MODULE}._apply_talk_bed", new_callable=AsyncMock, return_value=_fake_path()),
        patch(f"{PRODUCER_MODULE}._probe_segment_duration", return_value=1.0),
        patch(f"{PRODUCER_MODULE}.fetch_home_context", new_callable=AsyncMock),
    ):
        task = asyncio.create_task(run_producer(queue, state, config))
        try:
            deadline = asyncio.get_event_loop().time() + 5.0
            while not (state.moment_store.rows and state.moment_store.rows[0].status == "dropped"):
                if asyncio.get_event_loop().time() > deadline:
                    raise TimeoutError("moment receipt was never demoted after the enqueue failure")
                await asyncio.sleep(0.05)
        finally:
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass

    assert queue.empty()  # session stopped — never queued
    (row,) = state.moment_store.rows
    assert row.status == "dropped"
    assert row.drop_reason == "generation_failed"


@pytest.mark.asyncio
async def test_stale_handoff_id_never_leaks_onto_unrelated_banter(tmp_path):
    """REGRESSION (pre-ship audit P1): a prior cycle that consumed a directive
    but died before the build (TTS failure, quality reject) must not leave its
    handoff id behind for the NEXT, unrelated banter to wear on air."""
    state = _make_state()
    state.moment_store = _moment_store()
    state.last_banter_ritual_moment_id = "stale-id-from-dead-cycle"
    config = _make_config()
    config.tmp_dir = tmp_path
    config.cache_dir = tmp_path
    queue: asyncio.Queue[Segment] = asyncio.Queue(maxsize=8)
    host = config.hosts[0]

    with (
        patch(f"{PRODUCER_MODULE}.next_segment_type", return_value=SegmentType.BANTER),
        patch(f"{SCRIPTWRITER_MODULE}.has_script_llm", return_value=True),
        patch(
            f"{SCRIPTWRITER_MODULE}.write_banter",
            new_callable=AsyncMock,
            return_value=([(host, "Nessuna direttiva qui.")], None),
        ),
        patch(
            f"{SCRIPTWRITER_MODULE}.write_transition", new_callable=AsyncMock, return_value=(host, "Allora...", None)
        ),
        patch(f"{PRODUCER_MODULE}.synthesize", new_callable=AsyncMock, return_value=_fake_path()),
        patch(f"{PRODUCER_MODULE}.synthesize_dialogue", new_callable=AsyncMock, return_value=_fake_path()),
        patch(f"{PRODUCER_MODULE}._try_crossfade", new_callable=AsyncMock, return_value=_fake_path()),
        patch(f"{PRODUCER_MODULE}.concat_files", return_value=_fake_path()),
        patch(f"{PRODUCER_MODULE}.fetch_home_context", new_callable=AsyncMock),
    ):
        await _run_until_queued(queue, state, config)

    seg = queue.get_nowait()
    assert seg.metadata.get("ritual_moment_id") is None


@pytest.mark.asyncio
async def test_interrupt_stock_copy_demotes_receipt_at_queue_commit(tmp_path):
    """REGRESSION (pre-ship audit P0, interrupt lane): an urgent-interrupt
    banter that fell back to stock copy queues without its id AND consumes the
    directive at commit — no retry exists, so the elected row must be demoted
    honestly instead of claiming to wait for a break that will never come."""
    from mammamiradio.core.models import ChaosSubtype

    state = _make_state()
    state.moment_store = _moment_store()
    row_id = state.moment_store.record(lane="interrupt", family="safety_saves", public_label="Safety moment")
    state.ha_pending_directive = "Safety moment. React NOW."
    state.ha_pending_directive_moment_id = row_id
    state.chaos_pending = ChaosSubtype.URGENT_INTERRUPT
    config = _make_config()
    config.tmp_dir = tmp_path
    config.cache_dir = tmp_path
    queue: asyncio.Queue[Segment] = asyncio.Queue(maxsize=8)
    host = config.hosts[0]

    with (
        patch(f"{PRODUCER_MODULE}.next_segment_type", return_value=SegmentType.BANTER),
        patch(f"{SCRIPTWRITER_MODULE}.has_script_llm", return_value=True),
        # Stock-copy contract: returns lines, handoff slot NOT set.
        patch(
            f"{SCRIPTWRITER_MODULE}.write_banter",
            new_callable=AsyncMock,
            return_value=([(host, "Momento, amici...")], None),
        ),
        patch(f"{PRODUCER_MODULE}.synthesize", new_callable=AsyncMock, return_value=_fake_path()),
        patch(f"{PRODUCER_MODULE}.synthesize_dialogue", new_callable=AsyncMock, return_value=_fake_path()),
        patch(f"{PRODUCER_MODULE}._try_crossfade", new_callable=AsyncMock, return_value=_fake_path()),
        patch(f"{PRODUCER_MODULE}.concat_files", return_value=_fake_path()),
        patch(f"{PRODUCER_MODULE}.fetch_home_context", new_callable=AsyncMock),
    ):
        await _run_until_queued(queue, state, config)

    seg = queue.get_nowait()
    assert seg.metadata.get("ritual_moment_id") is None
    (row,) = state.moment_store.rows
    assert row.status == "dropped"
    assert row.drop_reason == "generation_failed"
    assert state.ha_pending_directive_moment_id == ""


@pytest.mark.asyncio
async def test_urgent_interrupt_cleanup_preserves_later_operator_banter_force(tmp_path):
    """The interrupt safety belt cannot erase a newer same-valued Air Next trigger."""
    import httpx
    from fastapi import FastAPI

    from mammamiradio.scheduling.producer import _fire_interrupt
    from mammamiradio.web.streamer import router as streamer_router

    state = _make_state()
    config = _make_config()
    config.tmp_dir = tmp_path
    config.cache_dir = tmp_path
    queue: asyncio.Queue[Segment] = asyncio.Queue(maxsize=8)
    skip_event = asyncio.Event()
    fired = await _fire_interrupt(
        state,
        InterruptSpec(directive="Safety moment. React now.", urgency="urgent", cooldown=60),
        queue,
        skip_event,
        bridge_tmp_dir=tmp_path,
    )

    assert fired is True
    assert state.chaos_pending is ChaosSubtype.URGENT_INTERRUPT
    assert state.force_next is SegmentType.BANTER
    interrupt_force_revision = state.force_next_revision

    app = FastAPI()
    app.include_router(streamer_router)
    app.state.station_state = state
    app.state.config = config
    app.state.queue = queue
    trigger_response: httpx.Response | None = None
    operator_force_revision: int | None = None
    host = config.hosts[0]
    transport = httpx.ASGITransport(app=app, client=("127.0.0.1", 12345))
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:

        async def _hold_after_queue_commit(*_args, **_kwargs):
            await asyncio.Event().wait()

        async def _write_banter(*_args, **_kwargs):
            nonlocal operator_force_revision, trigger_response
            if trigger_response is None:
                trigger_response = await client.post("/api/trigger", json={"type": "banter"})
                operator_force_revision = state.force_next_revision
            return [(host, "Momento, amici...")], BanterCommit()

        with (
            patch(f"{SCRIPTWRITER_MODULE}.has_script_llm", return_value=True),
            patch(f"{SCRIPTWRITER_MODULE}.write_banter", new_callable=AsyncMock, side_effect=_write_banter),
            patch(f"{PRODUCER_MODULE}.synthesize", new_callable=AsyncMock, return_value=_fake_path()),
            patch(f"{PRODUCER_MODULE}.synthesize_dialogue", new_callable=AsyncMock, return_value=_fake_path()),
            patch(f"{PRODUCER_MODULE}._apply_talk_bed", new_callable=AsyncMock, return_value=_fake_path()),
            patch(f"{PRODUCER_MODULE}._try_crossfade", new_callable=AsyncMock, return_value=_fake_path()),
            patch(f"{PRODUCER_MODULE}.concat_files", return_value=_fake_path()),
            patch(f"{PRODUCER_MODULE}.fetch_home_context", new_callable=AsyncMock),
            patch(f"{PRODUCER_MODULE}._consume_queued_banter_milestone", side_effect=_hold_after_queue_commit),
        ):
            await _run_until_queued(queue, state, config)

    assert trigger_response is not None
    assert trigger_response.status_code == 200
    assert trigger_response.json() == {"ok": True, "triggered": "banter"}
    assert operator_force_revision is not None
    assert operator_force_revision > interrupt_force_revision
    assert state.chaos_pending is None
    assert state.force_next is SegmentType.BANTER
    assert state.force_next_revision == operator_force_revision
    assert state.operator_force_pending is SegmentType.BANTER


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "operator_type",
    [None, SegmentType.BANTER],
    ids=["full-lookahead", "newer-operator-force"],
)
async def test_urgent_safety_owner_preempts_runway_without_erasing_newer_force(tmp_path, operator_type):
    """A claimed retry stays urgent-priority while preserving later operator work."""
    state = _make_state()
    config = _make_config()
    config.tmp_dir = tmp_path
    config.cache_dir = tmp_path
    queue: asyncio.Queue[Segment] = asyncio.Queue(maxsize=8)
    for index in range(config.pacing.lookahead_segments):
        path = tmp_path / f"buffered-{index}.mp3"
        path.write_bytes(b"buffered")
        queue.put_nowait(
            Segment(
                type=SegmentType.MUSIC,
                path=path,
                duration_sec=180.0,
                metadata={"title": f"Buffered {index}"},
            )
        )

    safety_force_revision = state.set_force_next(SegmentType.BANTER)
    state.urgent_interrupt_force_next_revision = safety_force_revision
    assert state.clear_force_next(
        expected_revision=safety_force_revision,
        expected_type=SegmentType.BANTER,
    )
    operator_force_revision = None
    if operator_type is not None:
        operator_force_revision = state.set_force_next(operator_type)
        state.operator_force_pending = operator_type

    urgent_committed = asyncio.Event()
    operator_committed = asyncio.Event()
    commit_release = asyncio.Event()
    commit_count = 0
    host = config.hosts[0]

    async def _write_urgent_banter(*_args, **_kwargs):
        return [(host, "Avviso urgente.")], BanterCommit()

    async def _hold_after_queue_commit(*_args, **_kwargs):
        nonlocal commit_count
        commit_count += 1
        if commit_count == 1:
            urgent_committed.set()
            if operator_type is None:
                await commit_release.wait()
        else:
            operator_committed.set()
            await commit_release.wait()

    producer_task = None
    try:
        with (
            patch(f"{SCRIPTWRITER_MODULE}.has_script_llm", return_value=True),
            patch(f"{SCRIPTWRITER_MODULE}.write_banter", new_callable=AsyncMock, side_effect=_write_urgent_banter),
            patch(f"{PRODUCER_MODULE}.synthesize", new_callable=AsyncMock, return_value=_fake_path()),
            patch(f"{PRODUCER_MODULE}.synthesize_dialogue", new_callable=AsyncMock, return_value=_fake_path()),
            patch(f"{PRODUCER_MODULE}._apply_talk_bed", new_callable=AsyncMock, return_value=_fake_path()),
            patch(f"{PRODUCER_MODULE}._try_crossfade", new_callable=AsyncMock, return_value=_fake_path()),
            patch(f"{PRODUCER_MODULE}.concat_files", return_value=_fake_path()),
            patch(f"{PRODUCER_MODULE}.fetch_home_context", new_callable=AsyncMock),
            patch(f"{PRODUCER_MODULE}._consume_queued_banter_milestone", side_effect=_hold_after_queue_commit),
        ):
            producer_task = asyncio.create_task(run_producer(queue, state, config))
            await asyncio.wait_for(urgent_committed.wait(), timeout=3.0)
            if operator_type is not None:
                await asyncio.wait_for(operator_committed.wait(), timeout=3.0)

            queued = list(queue._queue)
            assert queued[0].type is SegmentType.BANTER
            assert queued[0].metadata.get(URGENT_INTERRUPT_PRIORITY_KEY) is True
            assert state.urgent_interrupt_force_next_revision is None
            if operator_type is None:
                assert [segment.type for segment in queued[1:]] == [
                    SegmentType.MUSIC
                ] * config.pacing.lookahead_segments
                assert state.force_next is None
            else:
                assert queued[1].type is operator_type
                assert queued[1].metadata.get(URGENT_INTERRUPT_PRIORITY_KEY) is not True
                assert [segment.type for segment in queued[2:]] == [
                    SegmentType.MUSIC
                ] * config.pacing.lookahead_segments
                assert state.force_next is None
                assert state.force_next_revision > operator_force_revision
                assert state.operator_force_pending is None
    finally:
        if producer_task is not None:
            producer_task.cancel()
            commit_release.set()
            try:
                await producer_task
            except asyncio.CancelledError:
                pass


def test_stale_urgent_render_keeps_elected_receipt_for_retry():
    """Pre-admission staleness cannot terminalize a still-owned warning receipt."""
    from mammamiradio.scheduling.producer import _drop_segment_moment_receipts

    state = _make_state()
    store = _moment_store()
    moment_id = store.record(lane="interrupt", family="safety_saves", public_label="Safety moment")
    state.moment_store = store
    state.ha_pending_directive_moment_id = moment_id
    state.urgent_interrupt_force_next_revision = state.set_force_next(SegmentType.BANTER)
    segment = Segment(
        type=SegmentType.BANTER,
        path=_fake_path(),
        metadata={"ritual_moment_id": moment_id},
    )

    _drop_segment_moment_receipts(
        state,
        segment,
        GenerationWasteReason.STALE_SOURCE,
        "urgent-retry",
    )

    (row,) = store.rows
    assert row.status == "elected"
    assert row.drop_reason == ""

    state.urgent_interrupt_force_next_revision = None
    _drop_segment_moment_receipts(
        state,
        segment,
        GenerationWasteReason.OPERATOR_STOP,
        "urgent-terminal",
    )
    (row,) = store.rows
    assert row.status == "dropped"
    assert row.drop_reason == GenerationWasteReason.OPERATOR_STOP


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("endpoint", "drop_reason", "expected_force"),
    [
        ("/api/stop", GenerationWasteReason.OPERATOR_STOP, None),
        ("/api/panic", GenerationWasteReason.OPERATOR_PANIC, SegmentType.MUSIC),
    ],
    ids=["stop", "panic"],
)
async def test_operator_control_cancels_urgent_interrupt_during_safety_force_render(
    tmp_path,
    endpoint,
    drop_reason,
    expected_force,
):
    """A claimed retry remains urgent-owned until it queues or is superseded."""
    import httpx
    from fastapi import FastAPI

    from mammamiradio.web.streamer import router as streamer_router

    state = _make_state()
    config = _make_config()
    config.tmp_dir = tmp_path
    config.cache_dir = tmp_path
    queue: asyncio.Queue[Segment] = asyncio.Queue(maxsize=8)
    skip_event = asyncio.Event()

    store = _moment_store()
    moment_id = store.record(
        lane="interrupt",
        family="safety_saves",
        public_label="Safety moment",
    )
    bridge = tmp_path / f"urgent-safety-retry-{endpoint.rsplit('/', 1)[-1]}.mp3"
    bridge.write_bytes(b"urgent bridge")
    state.moment_store = store
    state.chaos_pending = None  # The first-strike renderer exhausted its retries.
    state.ha_pending_directive = "React to the urgent home safety event."
    state.ha_pending_directive_moment_id = moment_id
    state.ha_pending_directive_source = "ha"
    state.interrupt_slot = bridge
    state.interrupt_slot_ephemeral = True
    safety_force_revision = state.set_force_next(SegmentType.BANTER)
    state.urgent_interrupt_force_next_revision = safety_force_revision

    app = FastAPI()
    app.include_router(streamer_router)
    app.state.station_state = state
    app.state.config = config
    app.state.queue = queue
    app.state.skip_event = skip_event
    app.state.last_shareworthy_clip = None

    render_started = asyncio.Event()
    render_release = asyncio.Event()
    host = config.hosts[0]

    async def _hold_retry_render(*_args, **_kwargs):
        # Model write_banter's in-flight receipt handoff explicitly: a
        # terminal control must settle both the pending and rendered slots.
        state.last_banter_ritual_moment_id = state.ha_pending_directive_moment_id
        render_started.set()
        await render_release.wait()
        return [(host, "Momento, amici...")], BanterCommit()

    producer_task = None
    try:
        with (
            patch(f"{SCRIPTWRITER_MODULE}.has_script_llm", return_value=True),
            patch(f"{SCRIPTWRITER_MODULE}.write_banter", new_callable=AsyncMock, side_effect=_hold_retry_render),
            patch(f"{PRODUCER_MODULE}.fetch_home_context", new_callable=AsyncMock),
        ):
            producer_task = asyncio.create_task(run_producer(queue, state, config))
            await asyncio.wait_for(render_started.wait(), timeout=3.0)

            # Claiming force_next starts the render; it must not erase the only
            # marker that lets a concurrent terminal control settle the retry.
            assert state.force_next is None
            assert state.urgent_interrupt_force_next_revision == safety_force_revision

            transport = httpx.ASGITransport(app=app, client=("127.0.0.1", 12345))
            async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
                response = await client.post(endpoint)

            assert response.status_code == 200
            assert response.json()["ok"] is True
            assert state.force_next is expected_force
            assert state.urgent_interrupt_force_next_revision is None
            assert state.ha_pending_directive == ""
            assert state.ha_pending_directive_moment_id == ""
            assert state.ha_pending_directive_source == ""
            assert state.last_banter_ritual_moment_id == ""
            assert state.interrupt_slot is None
            assert state.interrupt_slot_ephemeral is False
            assert not bridge.exists()
            (row,) = store.rows
            assert row.status == "dropped"
            assert row.drop_reason == drop_reason
    finally:
        if producer_task is not None:
            render_release.set()
            producer_task.cancel()
            try:
                await producer_task
            except asyncio.CancelledError:
                pass


@pytest.mark.asyncio
async def test_chaos_banter_credits_only_the_hosts_that_spoke(tmp_path):
    """Chaos banter builds last_banter_script on its own path, bypassing the
    transition merge. It must attribute the same way the normal path does, or a
    silent roster host gets credited on every chaos break."""
    from mammamiradio.core.models import ChaosSubtype

    state = _make_state()
    state.chaos_pending = ChaosSubtype.FOURTH_WALL
    config = _make_config()
    config.tmp_dir = tmp_path
    config.cache_dir = tmp_path
    speaking = config.hosts[0]
    silent = config.hosts[-1]
    assert silent.name != speaking.name, "fixture needs at least two configured hosts"
    queue: asyncio.Queue[Segment] = asyncio.Queue(maxsize=8)

    with (
        patch(f"{PRODUCER_MODULE}.next_segment_type", return_value=SegmentType.BANTER),
        patch(f"{SCRIPTWRITER_MODULE}.has_script_llm", return_value=True),
        patch(
            f"{SCRIPTWRITER_MODULE}.write_banter",
            new_callable=AsyncMock,
            return_value=([(speaking, "Rompiamo il quarto muro.")], None),
        ),
        patch(f"{PRODUCER_MODULE}.synthesize", new_callable=AsyncMock, return_value=_fake_path()),
        patch(f"{PRODUCER_MODULE}.synthesize_dialogue", new_callable=AsyncMock, return_value=_fake_path()),
        patch(f"{PRODUCER_MODULE}._try_crossfade", new_callable=AsyncMock, return_value=_fake_path()),
        patch(f"{PRODUCER_MODULE}.concat_files", return_value=_fake_path()),
        patch(f"{PRODUCER_MODULE}.fetch_home_context", new_callable=AsyncMock),
    ):
        await _run_until_queued(queue, state, config)

    seg = queue.get_nowait()
    assert seg.metadata["host"] == speaking.name
    assert silent.name not in seg.metadata["host"]


@pytest.mark.asyncio
async def test_urgent_interrupt_retry_preserves_receipt_for_generated_banter(tmp_path):
    """A retry may enter the next loop with the same id in the stale handoff
    slot and the live urgent directive. Cleanup must not demote that receipt
    before the successful generated retry can attach it to the segment."""
    state = _make_state()
    state.moment_store = _moment_store()
    row_id = state.moment_store.record(lane="interrupt", family="safety_saves", public_label="Safety moment")
    state.ha_pending_directive = "Safety moment. React NOW."
    state.ha_pending_directive_moment_id = row_id
    state.last_banter_ritual_moment_id = row_id
    # The chaos renderer abandoned its slot; only the safety-force ownership
    # carries this urgent lifecycle into the retry cycle.
    state.chaos_pending = None
    safety_force_revision = state.set_force_next(SegmentType.BANTER)
    state.urgent_interrupt_force_next_revision = safety_force_revision
    assert state.clear_force_next(
        expected_revision=safety_force_revision,
        expected_type=SegmentType.BANTER,
    )
    config = _make_config()
    config.tmp_dir = tmp_path
    config.cache_dir = tmp_path
    queue: asyncio.Queue[Segment] = asyncio.Queue(maxsize=8)
    host = config.hosts[0]
    observed_statuses: list[str] = []

    async def _write_banter(*_args, **_kwargs):
        (row,) = state.moment_store.rows
        observed_statuses.append(row.status)
        state.last_banter_ritual_moment_id = state.ha_pending_directive_moment_id
        return [(host, "Momento, amici...")], None

    with (
        patch(f"{PRODUCER_MODULE}.next_segment_type", return_value=SegmentType.BANTER),
        patch(f"{SCRIPTWRITER_MODULE}.has_script_llm", return_value=True),
        patch(f"{SCRIPTWRITER_MODULE}.write_banter", new_callable=AsyncMock, side_effect=_write_banter),
        patch(
            f"{SCRIPTWRITER_MODULE}.write_transition",
            new_callable=AsyncMock,
            return_value=(host, "Allora...", None),
        ),
        patch(f"{PRODUCER_MODULE}.synthesize", new_callable=AsyncMock, return_value=_fake_path()),
        patch(f"{PRODUCER_MODULE}.synthesize_dialogue", new_callable=AsyncMock, return_value=_fake_path()),
        patch(f"{PRODUCER_MODULE}._try_crossfade", new_callable=AsyncMock, return_value=_fake_path()),
        patch(f"{PRODUCER_MODULE}.concat_files", return_value=_fake_path()),
        patch(f"{PRODUCER_MODULE}.fetch_home_context", new_callable=AsyncMock),
    ):
        await _run_until_queued(queue, state, config)

    seg = queue.get_nowait()
    (row,) = state.moment_store.rows
    assert observed_statuses == ["elected"]
    assert seg.metadata["ritual_moment_id"] == row_id
    assert row.status == "elected"
    assert state.ha_pending_directive == ""
    assert state.ha_pending_directive_moment_id == ""
    assert state.force_next is None
    assert state.urgent_interrupt_force_next_revision is None


@pytest.mark.asyncio
async def test_producer_passes_radio_event_rules_and_applies_directive_match():
    """Producer loop wires configured radio-event rules through HA refresh."""
    state = _make_state()
    config = _make_config()
    config.homeassistant.enabled = True
    config.ha_token = "fake-token"
    config.homeassistant.url = "http://ha.local:8123"
    config.radio_events = [
        RadioEventRule(
            id="tts_script_started",
            label="Kitchen TTS",
            mode="directive",
            entity_glob="script.*tts*",
            trigger="state",
            from_state="off",
            to_state="on",
            cooldown_seconds=60,
            directive="One of the house voices just spoke.",
        )
    ]
    queue: asyncio.Queue[Segment] = asyncio.Queue(maxsize=8)

    event = HomeEvent("script.kitchen_tts", "Kitchen TTS", "off", "on", time.time())
    match = RadioEventMatch(
        rule_id="tts_script_started",
        mode="directive",
        directive="One of the house voices just spoke.",
        event=event,
        cooldown_seconds=60,
        matched_at=time.time(),
    )
    ha_context = _ha_ctx_mock()
    ha_context.radio_events = [match]

    with (
        patch(f"{PRODUCER_MODULE}.next_segment_type", return_value=SegmentType.BANTER),
        patch(f"{SCRIPTWRITER_MODULE}.has_script_llm", return_value=False),
        patch(f"{PRODUCER_MODULE}._pick_canned_clip", return_value=_fake_path()),
        patch(f"{PRODUCER_MODULE}.fetch_home_context", new_callable=AsyncMock, return_value=ha_context) as mock_fetch,
        patch(f"{PRODUCER_MODULE}.check_reactive_triggers", return_value=None),
        patch(f"{PRODUCER_MODULE}.commit_radio_event_directive") as mock_commit,
    ):
        await _run_until_queued(queue, state, config)

    assert mock_fetch.await_args.kwargs["radio_event_rules"] == config.radio_events
    assert state.ha_pending_directive == "One of the house voices just spoke."
    mock_commit.assert_called_once_with(match)


@pytest.mark.asyncio
async def test_running_gag_marked_spoken_only_when_generated_banter_airs():
    """The evening-gag cooldown is spent only when generated banter actually airs.

    Invariant (EveningLedger.offer_gag contract): the producer offers a gag, but
    mark_spoken runs in the banter success callback — so generated banter that
    reaches air spends the cooldown.
    """
    state = _make_state()
    config = _make_config()
    config.homeassistant.enabled = True
    config.ha_token = "fake-token"
    config.homeassistant.url = "http://ha.local:8123"
    queue: asyncio.Queue[Segment] = asyncio.Queue(maxsize=8)

    ledger = MagicMock(spec=EveningLedger)
    ledger.offer_gag.return_value = ("k_coffee", "La macchina del caffè di nuovo stasera.")
    state.evening_ledger = ledger

    host = config.hosts[0]
    banter_lines = [(host, "Ancora caffè!")]

    with (
        patch(f"{PRODUCER_MODULE}.next_segment_type", return_value=SegmentType.BANTER),
        patch(f"{SCRIPTWRITER_MODULE}.has_script_llm", return_value=True),
        patch(f"{SCRIPTWRITER_MODULE}.write_banter", new_callable=AsyncMock, return_value=(banter_lines, None)),
        patch(
            f"{SCRIPTWRITER_MODULE}.write_transition", new_callable=AsyncMock, return_value=(host, "Allora...", None)
        ),
        patch(f"{PRODUCER_MODULE}.synthesize", new_callable=AsyncMock, return_value=_fake_path()),
        patch(f"{PRODUCER_MODULE}.synthesize_dialogue", new_callable=AsyncMock, return_value=_fake_path()),
        patch(f"{PRODUCER_MODULE}.concat_files", return_value=_fake_path()),
        patch(f"{PRODUCER_MODULE}._pick_canned_clip", return_value=None),
        patch(f"{PRODUCER_MODULE}.fetch_home_context", new_callable=AsyncMock, return_value=_ha_ctx_mock()),
        patch(f"{PRODUCER_MODULE}.check_reactive_triggers", return_value=None),
    ):
        await _run_until_queued(queue, state, config)

    ledger.offer_gag.assert_called()
    ledger.mark_spoken.assert_called_once()
    assert ledger.mark_spoken.call_args.args[0] == "k_coffee"


@pytest.mark.asyncio
async def test_running_gag_not_marked_on_canned_fallback():
    """A canned-clip fallback must NOT spend the gag cooldown — the gag never aired."""
    state = _make_state()
    config = _make_config()
    config.homeassistant.enabled = True
    config.ha_token = "fake-token"
    config.homeassistant.url = "http://ha.local:8123"
    queue: asyncio.Queue[Segment] = asyncio.Queue(maxsize=8)

    ledger = MagicMock(spec=EveningLedger)
    ledger.offer_gag.return_value = ("k_coffee", "La macchina del caffè di nuovo stasera.")
    state.evening_ledger = ledger

    with (
        patch(f"{PRODUCER_MODULE}.next_segment_type", return_value=SegmentType.BANTER),
        patch(f"{SCRIPTWRITER_MODULE}.has_script_llm", return_value=False),
        patch(f"{PRODUCER_MODULE}._pick_canned_clip", return_value=_fake_path()),
        patch(f"{PRODUCER_MODULE}.fetch_home_context", new_callable=AsyncMock, return_value=_ha_ctx_mock()),
        patch(f"{PRODUCER_MODULE}.check_reactive_triggers", return_value=None),
    ):
        await _run_until_queued(queue, state, config)

    ledger.offer_gag.assert_called()
    ledger.mark_spoken.assert_not_called()


@pytest.mark.asyncio
async def test_running_gag_not_marked_on_llm_stock_copy_fallback():
    """An LLM fallback to stock copy must NOT spend the gag cooldown.

    Unlike a canned-clip fallback, a stock-copy fallback keeps ``canned is None``,
    so ``_used_generated_banter`` is True. The only thing stopping the producer
    from burning the cooldown is ``write_banter`` releasing ``ha_running_gag_key``
    before the success callback captures it. This locks that ordering: capturing
    the key before ``write_banter`` ran would wrongly mark the gag spoken.
    """
    state = _make_state()
    config = _make_config()
    config.homeassistant.enabled = True
    config.ha_token = "fake-token"
    config.homeassistant.url = "http://ha.local:8123"
    queue: asyncio.Queue[Segment] = asyncio.Queue(maxsize=8)

    ledger = MagicMock(spec=EveningLedger)
    ledger.offer_gag.return_value = ("k_coffee", "La macchina del caffè di nuovo stasera.")
    state.evening_ledger = ledger

    host = config.hosts[0]

    async def _fallback_releases_gag_key(*_args, **_kwargs):
        # Mirror the real write_banter fallback: release the gag bucket and
        # return stock copy (canned stays None -> _used_generated_banter is True).
        state.ha_running_gag_key = ""
        state.ha_running_gag = ""
        return [(host, "Comunque, mica male questa.")], None

    with (
        patch(f"{PRODUCER_MODULE}.next_segment_type", return_value=SegmentType.BANTER),
        patch(f"{SCRIPTWRITER_MODULE}.has_script_llm", return_value=True),
        patch(f"{SCRIPTWRITER_MODULE}.write_banter", new_callable=AsyncMock, side_effect=_fallback_releases_gag_key),
        patch(
            f"{SCRIPTWRITER_MODULE}.write_transition", new_callable=AsyncMock, return_value=(host, "Allora...", None)
        ),
        patch(f"{PRODUCER_MODULE}.synthesize", new_callable=AsyncMock, return_value=_fake_path()),
        patch(f"{PRODUCER_MODULE}.synthesize_dialogue", new_callable=AsyncMock, return_value=_fake_path()),
        patch(f"{PRODUCER_MODULE}.concat_files", return_value=_fake_path()),
        patch(f"{PRODUCER_MODULE}._pick_canned_clip", return_value=None),
        patch(f"{PRODUCER_MODULE}.fetch_home_context", new_callable=AsyncMock, return_value=_ha_ctx_mock()),
        patch(f"{PRODUCER_MODULE}.check_reactive_triggers", return_value=None),
    ):
        await _run_until_queued(queue, state, config)

    ledger.offer_gag.assert_called()
    ledger.mark_spoken.assert_not_called()


@pytest.mark.asyncio
async def test_banter_impossible_tts_path_still_serves_when_no_request_is_pending():
    state = _make_state()
    config = _make_config()
    queue: asyncio.Queue[Segment] = asyncio.Queue(maxsize=8)

    with (
        patch(f"{PRODUCER_MODULE}.next_segment_type", return_value=SegmentType.BANTER),
        patch(f"{SCRIPTWRITER_MODULE}.has_script_llm", return_value=False),
        patch(f"{PRODUCER_MODULE}._pick_canned_clip", return_value=None),
        patch(f"{PRODUCER_MODULE}.generate_impossible_line", return_value="Linea impossibile"),
        patch(
            f"{PRODUCER_MODULE}._synthesize_impossible_moment",
            new_callable=AsyncMock,
            return_value=_fake_path(),
        ) as synthesize_impossible,
        patch(f"{PRODUCER_MODULE}.fetch_home_context", new_callable=AsyncMock),
    ):
        await _run_until_queued(queue, state, config)

    synthesize_impossible.assert_awaited_once()
    seg = queue.get_nowait()
    assert seg.type == SegmentType.BANTER
    assert "memory_extraction" not in seg.metadata


# ---------------------------------------------------------------------------
# Import refactor invariant tests (P0)
# ---------------------------------------------------------------------------


def test_producer_imports_cleanly():
    """producer.py must import without NameError after the _sw module refactor."""
    import importlib

    import mammamiradio.scheduling.producer as _prod

    importlib.reload(_prod)  # raises NameError if any bare scriptwriter ref was missed


def test_write_banter_resolves_after_scriptwriter_reload():
    """_sw.write_banter must resolve to the new function body after importlib.reload().

    Core invariant for hot-reload: producer.py references scriptwriter via module
    object (_sw), so reloading scriptwriter updates the function reference used by
    all subsequent calls in the producer loop.
    """
    import importlib

    import mammamiradio.hosts.scriptwriter as _sw

    original_fn = _sw.write_banter
    importlib.reload(_sw)
    reloaded_fn = _sw.write_banter

    # After reload the module is re-executed; the function object is new.
    assert reloaded_fn is not original_fn, (
        "write_banter should be a new function object after reload — "
        "if this fails, the producer still holds a stale name-bound reference"
    )


# ---------------------------------------------------------------------------
# _pick_canned_clip unit tests
# ---------------------------------------------------------------------------


def test_pick_canned_clip_returns_none_for_empty_dir(tmp_path):
    """_pick_canned_clip returns None when the subdir has no clips."""
    from mammamiradio.scheduling.producer import _canned_clip_cache, _pick_canned_clip

    empty_dir = tmp_path / "banter"
    empty_dir.mkdir()
    _canned_clip_cache.clear()
    with patch(f"{PRODUCER_MODULE}._DEMO_ASSETS_DIR", tmp_path):
        result = _pick_canned_clip("banter")
    assert result is None


def test_pick_canned_clip_returns_manifested_recovery_file(tmp_path):
    """_pick_canned_clip returns a reviewed, hash-valid recovery path."""
    from mammamiradio.scheduling.producer import _canned_clip_cache, _pick_canned_clip, _recently_played_clips

    clip1 = _manifest_recovery_clip(tmp_path, "clip1.mp3", b"reviewed" * 300)
    _canned_clip_cache.clear()
    _recently_played_clips.clear()
    with patch(f"{PRODUCER_MODULE}._DEMO_ASSETS_DIR", tmp_path):
        result = _pick_canned_clip("recovery")
    assert result == clip1
    assert list(_recently_played_clips) == []


def test_pick_canned_clip_rejects_deleted_cached_path(tmp_path):
    """A cached Path that vanished is skipped instead of returned."""
    from mammamiradio.scheduling.producer import _canned_clip_cache, _pick_canned_clip, _recently_played_clips

    clip = _manifest_recovery_clip(tmp_path, "gone.mp3", b"reviewed" * 300)
    _canned_clip_cache.clear()
    _recently_played_clips.clear()
    with patch(f"{PRODUCER_MODULE}._DEMO_ASSETS_DIR", tmp_path):
        assert _pick_canned_clip("recovery") == clip
        clip.unlink()
        _recently_played_clips.clear()
        assert _pick_canned_clip("recovery") is None
    assert list(_recently_played_clips) == []


def test_pick_canned_clip_rejects_tiny_cached_path(tmp_path):
    """A truncated cached clip is skipped without ffprobe work."""
    from mammamiradio.scheduling.producer import _canned_clip_cache, _pick_canned_clip, _recently_played_clips

    _manifest_recovery_clip(tmp_path, "tiny.mp3", b"x" * 1024)
    _canned_clip_cache.clear()
    _recently_played_clips.clear()
    with patch(f"{PRODUCER_MODULE}._DEMO_ASSETS_DIR", tmp_path):
        assert _pick_canned_clip("recovery") is None
    assert list(_recently_played_clips) == []


def test_recovery_pick_does_not_clear_banter_recency(tmp_path):
    """Repeatable recovery audio never erases the banter no-repeat bank."""
    from mammamiradio.scheduling.producer import _canned_clip_cache, _pick_canned_clip, _recently_played_clips

    clip1 = _manifest_recovery_clip(tmp_path, "clip1.mp3", b"reviewed" * 300)
    _canned_clip_cache.clear()
    _recently_played_clips.clear()
    _recently_played_clips.append("clip1.mp3")  # Mark the only clip as recently played
    with patch(f"{PRODUCER_MODULE}._DEMO_ASSETS_DIR", tmp_path):
        result = _pick_canned_clip("recovery")
    assert result == clip1
    assert list(_recently_played_clips) == ["clip1.mp3"]


def test_pick_canned_clip_nonexistent_dir(tmp_path):
    """_pick_canned_clip returns None when the subdir doesn't exist."""
    from mammamiradio.scheduling.producer import _canned_clip_cache, _pick_canned_clip

    _canned_clip_cache.clear()
    with patch(f"{PRODUCER_MODULE}._DEMO_ASSETS_DIR", tmp_path):
        result = _pick_canned_clip("nonexistent")
    assert result is None


def test_packaged_asset_paths_are_never_tmp_renders(tmp_path):
    """Packaged demo assets must not be classified as deletable temp renders."""
    from mammamiradio.scheduling import producer

    demo_root = tmp_path / "assets" / "demo"
    packaged = demo_root / "recovery" / "continuity_1.mp3"
    packaged.parent.mkdir(parents=True)
    packaged.write_bytes(b"\x00" * 2048)
    tmp_render = tmp_path / "tmp" / "render.mp3"
    tmp_render.parent.mkdir()
    tmp_render.write_bytes(b"\x00" * 2048)

    with patch(f"{PRODUCER_MODULE}._DEMO_ASSETS_DIR", demo_root):
        assert producer._is_packaged_asset(packaged) is True
        assert producer._is_packaged_asset(tmp_render) is False
        assert (
            producer._is_tmp_render(
                Segment(type=SegmentType.BANTER, path=packaged, ephemeral=True),
                tmp_render.parent,
            )
            is False
        )
        assert (
            producer._is_tmp_render(
                Segment(type=SegmentType.BANTER, path=tmp_render, ephemeral=True),
                tmp_render.parent,
            )
            is True
        )


def test_unlink_if_tmp_render_keeps_packaged_assets(tmp_path):
    """Even a wrongly-ephemeral packaged clip must survive cleanup."""
    from mammamiradio.scheduling import producer

    demo_root = tmp_path / "assets" / "demo"
    packaged = demo_root / "recovery" / "continuity_1.mp3"
    packaged.parent.mkdir(parents=True)
    packaged.write_bytes(b"\x00" * 2048)
    tmp_render = tmp_path / "tmp" / "render.mp3"
    tmp_render.parent.mkdir()
    tmp_render.write_bytes(b"\x00" * 2048)

    with patch(f"{PRODUCER_MODULE}._DEMO_ASSETS_DIR", demo_root):
        producer._unlink_if_tmp_render(
            Segment(type=SegmentType.BANTER, path=packaged, ephemeral=True),
            tmp_render.parent,
        )
        producer._unlink_if_tmp_render(
            Segment(type=SegmentType.BANTER, path=tmp_render, ephemeral=True),
            tmp_render.parent,
        )

    assert packaged.exists()
    assert not tmp_render.exists()


# ---------------------------------------------------------------------------
# _record_motif unit test
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_record_motif_handles_exception():
    """_record_motif catches exceptions without propagating."""
    from mammamiradio.scheduling.producer import _record_motif

    state = _make_state()
    mock_persona = AsyncMock()
    mock_persona.record_motif = AsyncMock(side_effect=RuntimeError("db error"))
    state.persona_store = mock_persona

    track = Track(title="Test", artist="Artist", duration_ms=1000, spotify_id="t1")
    # Should not raise
    await _record_motif(state, track)
    mock_persona.record_motif.assert_awaited_once()


@pytest.mark.asyncio
async def test_record_motif_skips_when_no_persona_store():
    """_record_motif returns early when no persona_store."""
    from mammamiradio.scheduling.producer import _record_motif

    state = _make_state()
    state.persona_store = None

    track = Track(title="Test", artist="Artist", duration_ms=1000, spotify_id="t1")
    await _record_motif(state, track)


# ---------------------------------------------------------------------------
# _sync_listener_session_persona unit tests
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_listener_session_receipt_no_persona_store():
    """The receipt scheduler returns early when no persona_store exists."""
    from mammamiradio.scheduling.producer import _sync_listener_session_persona

    state = _make_state()
    state.persona_store = None
    _sync_listener_session_persona(state)


@pytest.mark.asyncio
async def test_listener_session_receipt_schedules_one_pending_epoch():
    """Only the station epoch receipt, not a timer, schedules persistence."""
    from mammamiradio.scheduling.producer import _sync_listener_session_persona

    state = _make_state()
    mock_persona = MagicMock()
    mock_persona.start_session = AsyncMock(return_value=True)
    state.persona_store = mock_persona
    state.listener_session.observe_active_count(1, now=0.0)

    _sync_listener_session_persona(state)
    tasks = list(state.listener_session_tasks)
    assert len(tasks) == 1
    await asyncio.gather(*tasks)
    mock_persona.start_session.assert_awaited_once_with("listener-epoch-1")
    assert state.listener_session.pending_persona_epochs == ()


@pytest.mark.asyncio
async def test_listener_session_receipt_does_nothing_without_pending_epoch():
    """No active epoch means there is no persona receipt to schedule."""
    from mammamiradio.scheduling.producer import _sync_listener_session_persona

    state = _make_state()
    mock_persona = MagicMock()
    mock_persona.start_session = AsyncMock()
    state.persona_store = mock_persona

    _sync_listener_session_persona(state)
    mock_persona.start_session.assert_not_awaited()


@pytest.mark.asyncio
async def test_listener_session_receipt_failure_uses_capped_monotonic_backoff():
    """A failed commit stays pending without hot-looping the database."""
    from mammamiradio.core.listener_session import ListenerSession
    from mammamiradio.scheduling.producer import _sync_listener_session_persona

    clock = [0.0]
    state = _make_state()
    state.listener_session = ListenerSession(monotonic=lambda: clock[0])
    state.listener_session.observe_active_count(1)
    mock_persona = MagicMock()
    mock_persona.start_session = AsyncMock(side_effect=[False, True])
    state.persona_store = mock_persona

    _sync_listener_session_persona(state)
    await asyncio.gather(*list(state.listener_session_tasks))
    assert state.listener_session.pending_persona_epochs == (1,)
    assert state.listener_session_persona_retry_at == pytest.approx(1.0)

    _sync_listener_session_persona(state)
    assert mock_persona.start_session.await_count == 1
    clock[0] = 0.999
    _sync_listener_session_persona(state)
    assert mock_persona.start_session.await_count == 1

    clock[0] = 1.0
    _sync_listener_session_persona(state)
    await asyncio.gather(*list(state.listener_session_tasks))
    assert mock_persona.start_session.await_count == 2
    assert state.listener_session.pending_persona_epochs == ()
    assert state.listener_session_persona_retry_at == 0.0
    assert state.listener_session_persona_retry_attempts == 0


@pytest.mark.asyncio
async def test_listener_session_receipt_exception_keeps_epoch_pending():
    from mammamiradio.core.listener_session import ListenerSession
    from mammamiradio.scheduling.producer import _sync_listener_session_persona

    state = _make_state()
    state.listener_session = ListenerSession(monotonic=lambda: 10.0)
    state.listener_session.observe_active_count(1)
    mock_persona = MagicMock()
    mock_persona.start_session = AsyncMock(side_effect=RuntimeError("database unavailable"))
    state.persona_store = mock_persona

    _sync_listener_session_persona(state)
    await asyncio.gather(*list(state.listener_session_tasks))
    assert state.listener_session.pending_persona_epochs == (1,)
    assert state.listener_session_persona_retry_at == pytest.approx(11.0)


def _claimed_companionship_state():
    from mammamiradio.core.listener_session import ListenerSession

    state = _make_state()
    state.listener_session = ListenerSession(monotonic=lambda: 1_800.0)
    state.listener_session.observe_active_count(1, now=0.0)
    claim = state.listener_session.claim_companionship(now=1_800.0)
    assert claim is not None
    return state, claim


@pytest.mark.parametrize(
    "blocked_field",
    [
        "not_natural",
        "chaos",
        "operator",
        "no_llm",
        "prompt_fact",
        "directive",
        "request",
        "heading",
        "ritual_gag",
        "special_mode",
        "release_campaign",
    ],
)
def test_companionship_claim_eligibility_excludes_priority_lanes(blocked_field):
    from mammamiradio.home.context_director import PromptFact
    from mammamiradio.scheduling.producer import _companionship_banter_eligible

    state = _make_state()
    kwargs = {
        "natural_banter": True,
        "chaos_subtype": None,
        "is_operator_forced": False,
        "prompt_fact": None,
        "script_llm_available": True,
        "special_mode_active": False,
    }
    if blocked_field == "not_natural":
        kwargs["natural_banter"] = False
    elif blocked_field == "chaos":
        kwargs["chaos_subtype"] = ChaosSubtype.FOURTH_WALL
    elif blocked_field == "operator":
        kwargs["is_operator_forced"] = True
    elif blocked_field == "no_llm":
        kwargs["script_llm_available"] = False
    elif blocked_field == "prompt_fact":
        kwargs["prompt_fact"] = PromptFact("f", "weather.example_home", "weather", "x", "Rain", 1)
    elif blocked_field == "directive":
        state.ha_pending_directive = "React now"
    elif blocked_field == "request":
        state.pending_requests.append({"type": "message"})
    elif blocked_field == "heading":
        state.heading_pending_announcement = "New direction"
    elif blocked_field == "ritual_gag":
        state.ha_running_gag = "A ritual callback"
    elif blocked_field == "special_mode":
        kwargs["special_mode_active"] = True
    elif blocked_field == "release_campaign":
        state.release_campaign = SimpleNamespace(enabled=True, is_due=lambda: True)

    assert _companionship_banter_eligible(state, **kwargs) is False


def test_companionship_generated_proof_stamps_segment_and_admission_marks_queued():
    from mammamiradio.scheduling.producer import (
        _companionship_metadata_for_generated_banter,
        _mark_companionship_segment_queued,
    )

    state, claim = _claimed_companionship_state()
    commit = SimpleNamespace(
        companionship=SimpleNamespace(duration_bucket=claim.prompt_context.duration_bucket),
    )
    metadata = _companionship_metadata_for_generated_banter(state, claim, commit)
    segment = Segment(type=SegmentType.BANTER, path=Path("cue.mp3"), metadata=metadata)

    assert metadata == {"listener_session_epoch": 1, "listener_session_cue": "companionship"}
    _mark_companionship_segment_queued(state, segment)
    assert state.listener_session.companionship_cue_state.value == "queued"


@pytest.mark.asyncio
async def test_natural_banter_claims_generates_and_queues_companionship_once(tmp_path):
    """The full producer lane transfers one claim through proof to queue admission."""

    state = _make_state()
    now = [0.0]
    state.listener_session = ListenerSession(monotonic=lambda: now[0])
    state.listener_session.observe_active_count(1)
    consume_milestone = AsyncMock()
    state.persona_store = SimpleNamespace(consume_milestone=consume_milestone)
    now[0] = 1800.0
    config = _make_config()
    config.tmp_dir = tmp_path
    config.cache_dir = tmp_path
    queue: asyncio.Queue[Segment] = asyncio.Queue(maxsize=8)
    host = config.hosts[0]
    generated_audio = tmp_path / "generated.mp3"
    generated_audio.write_bytes(b"generated audio" * 200)
    seen_contexts = []

    async def _write_banter(*_args, **kwargs):
        context = kwargs.get("companionship_context")
        seen_contexts.append(context)
        assert context is not None
        return (
            [(host, "Siamo ancora qui, insieme alla musica.")],
            BanterCommit(
                companionship=CompanionshipBanterCommit(duration_bucket=context.duration_bucket),
                persona_milestone=5,
                pending_joke={"text": "the queued studio umbrella", "punch": 4.0},
            ),
        )

    with (
        patch(f"{PRODUCER_MODULE}.next_segment_type", return_value=SegmentType.BANTER),
        patch(f"{SCRIPTWRITER_MODULE}.has_script_llm", return_value=True),
        patch(f"{SCRIPTWRITER_MODULE}.write_banter", new_callable=AsyncMock, side_effect=_write_banter),
        patch(
            f"{SCRIPTWRITER_MODULE}.write_transition",
            new_callable=AsyncMock,
            return_value=(host, "Continuiamo.", None),
        ),
        patch(f"{PRODUCER_MODULE}.synthesize", new_callable=AsyncMock, return_value=generated_audio),
        patch(f"{PRODUCER_MODULE}.synthesize_dialogue", new_callable=AsyncMock, return_value=generated_audio),
        patch(f"{PRODUCER_MODULE}._try_crossfade", new_callable=AsyncMock, return_value=generated_audio),
        patch(f"{PRODUCER_MODULE}.concat_files"),
        patch(f"{PRODUCER_MODULE}._apply_talk_bed", new_callable=AsyncMock, return_value=generated_audio),
        patch(f"{PRODUCER_MODULE}.fetch_home_context", new_callable=AsyncMock),
    ):
        await _run_until_queued(queue, state, config)

    segment = queue.get_nowait()
    assert len(seen_contexts) == 1
    assert segment.metadata["listener_session_epoch"] == 1
    assert segment.metadata["listener_session_cue"] == "companionship"
    assert state.listener_session.companionship_cue_state is ListenerSessionCueState.QUEUED
    assert state.listener_session.claim_companionship() is None
    assert "the queued studio umbrella" in state.running_jokes
    consume_milestone.assert_awaited_once_with()


@pytest.mark.asyncio
async def test_companionship_stale_after_egress_records_listener_session_reason(tmp_path):
    """The main queue funnel must preserve the cue's concrete stale reason."""

    state = _make_state()
    now = [0.0]
    state.listener_session = ListenerSession(monotonic=lambda: now[0])
    state.listener_session.observe_active_count(1)
    now[0] = 1800.0
    config = _make_config()
    config.tmp_dir = tmp_path
    config.cache_dir = tmp_path
    queue: asyncio.Queue[Segment] = asyncio.Queue(maxsize=8)
    host = config.hosts[0]
    generated_audio = tmp_path / "generated.mp3"
    generated_audio.write_bytes(b"generated audio" * 200)

    async def _write_banter(*_args, **kwargs):
        context = kwargs["companionship_context"]
        return (
            [(host, "We've had company for roughly half an hour.")],
            BanterCommit(
                companionship=CompanionshipBanterCommit(duration_bucket=context.duration_bucket),
            ),
        )

    async def _disconnect_during_egress(segment, _config):
        state.listener_session.observe_active_count(0, now=1801.0)
        state.listeners_active = 0
        return segment

    with (
        patch(f"{PRODUCER_MODULE}.next_segment_type", return_value=SegmentType.BANTER),
        patch(f"{SCRIPTWRITER_MODULE}.has_script_llm", return_value=True),
        patch(f"{SCRIPTWRITER_MODULE}.write_banter", new_callable=AsyncMock, side_effect=_write_banter),
        patch(
            f"{SCRIPTWRITER_MODULE}.write_transition",
            new_callable=AsyncMock,
            return_value=(host, "The studio keeps moving.", None),
        ),
        patch(f"{PRODUCER_MODULE}.synthesize", new_callable=AsyncMock, return_value=generated_audio),
        patch(f"{PRODUCER_MODULE}.synthesize_dialogue", new_callable=AsyncMock, return_value=generated_audio),
        patch(f"{PRODUCER_MODULE}._try_crossfade", new_callable=AsyncMock, return_value=generated_audio),
        patch(f"{PRODUCER_MODULE}.concat_files"),
        patch(f"{PRODUCER_MODULE}._apply_talk_bed", new_callable=AsyncMock, return_value=generated_audio),
        patch(f"{PRODUCER_MODULE}._apply_egress", new_callable=AsyncMock, side_effect=_disconnect_during_egress),
        patch(f"{PRODUCER_MODULE}.fetch_home_context", new_callable=AsyncMock),
    ):
        task = asyncio.create_task(run_producer(queue, state, config))
        try:
            deadline = asyncio.get_running_loop().time() + 2.0
            while not state.discard_by_reason.get(GenerationWasteReason.LISTENER_SESSION_STALE):
                if asyncio.get_running_loop().time() >= deadline:
                    raise AssertionError("listener-session stale admission was not recorded")
                await asyncio.sleep(0.01)
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    assert queue.empty()
    assert state.discard_by_reason[GenerationWasteReason.LISTENER_SESSION_STALE] == 1
    assert not state.discard_by_reason.get(GenerationWasteReason.EGRESS_STALE)
    assert state.listener_session.companionship_cue_state is ListenerSessionCueState.ABANDONED


def test_companionship_fallback_without_generated_proof_abandons_and_is_not_stamped():
    from mammamiradio.scheduling.producer import _companionship_metadata_for_generated_banter

    state, claim = _claimed_companionship_state()
    assert _companionship_metadata_for_generated_banter(state, claim, None) == {}
    assert state.listener_session.companionship_cue_state.value == "abandoned"


def test_unowned_companionship_attempt_is_settled_once_and_never_reopened():
    from mammamiradio.scheduling.producer import _abandon_unowned_companionship_attempt

    state, _claim = _claimed_companionship_state()
    assert _abandon_unowned_companionship_attempt(state) is True
    assert state.listener_session.companionship_cue_state is ListenerSessionCueState.ABANDONED
    assert _abandon_unowned_companionship_attempt(state) is False
    assert state.listener_session.claim_companionship() is None


@pytest.mark.asyncio
@pytest.mark.parametrize("failed_stage", ["generation", "tts", "quality"])
async def test_companionship_generation_pipeline_failures_abandon_without_retry(tmp_path, failed_stage):
    from mammamiradio.audio.audio_quality import AudioQualityError

    state = _make_state()
    now = [0.0]
    state.listener_session = ListenerSession(monotonic=lambda: now[0])
    state.listener_session.observe_active_count(1)
    consume_milestone = AsyncMock()
    state.persona_store = SimpleNamespace(consume_milestone=consume_milestone)
    now[0] = 1800.0
    config = _make_config()
    config.tmp_dir = tmp_path
    config.cache_dir = tmp_path
    queue: asyncio.Queue[Segment] = asyncio.Queue(maxsize=8)
    host = config.hosts[0]
    generated_audio = tmp_path / "generated.mp3"
    generated_audio.write_bytes(b"generated audio" * 200)

    async def _write_banter(*_args, **kwargs):
        if failed_stage == "generation":
            raise RuntimeError("writer failed")
        context = kwargs["companionship_context"]
        return (
            [(host, "We have had company for a while, piano piano.")],
            BanterCommit(
                companionship=CompanionshipBanterCommit(duration_bucket=context.duration_bucket),
                persona_milestone=5,
                pending_joke={"text": "the unheard studio umbrella", "punch": 4.0},
            ),
        )

    async def _synthesize(*_args, **_kwargs):
        if failed_stage == "tts":
            raise RuntimeError("voice failed")
        return generated_audio

    def _quality(*_args, **_kwargs):
        if failed_stage == "quality":
            raise AudioQualityError("generated break is not airable")
        return None

    with (
        patch(f"{PRODUCER_MODULE}.next_segment_type", return_value=SegmentType.BANTER),
        patch(f"{SCRIPTWRITER_MODULE}.has_script_llm", return_value=True),
        patch(f"{SCRIPTWRITER_MODULE}.write_banter", new_callable=AsyncMock, side_effect=_write_banter),
        patch(
            f"{SCRIPTWRITER_MODULE}.write_transition",
            new_callable=AsyncMock,
            return_value=(host, "The studio keeps moving.", None),
        ),
        patch(f"{PRODUCER_MODULE}.synthesize", new_callable=AsyncMock, side_effect=_synthesize),
        patch(f"{PRODUCER_MODULE}.synthesize_dialogue", new_callable=AsyncMock, side_effect=_synthesize),
        patch(f"{PRODUCER_MODULE}._try_crossfade", new_callable=AsyncMock, return_value=generated_audio),
        patch(f"{PRODUCER_MODULE}.concat_files"),
        patch(f"{PRODUCER_MODULE}._apply_talk_bed", new_callable=AsyncMock, return_value=generated_audio),
        patch(f"{PRODUCER_MODULE}.validate_segment_audio", side_effect=_quality),
        patch(f"{PRODUCER_MODULE}._probe_segment_duration", return_value=1.0),
        patch(f"{PRODUCER_MODULE}._pick_canned_clip", return_value=None),
        patch(f"{PRODUCER_MODULE}.fetch_home_context", new_callable=AsyncMock),
    ):
        task = asyncio.create_task(run_producer(queue, state, config))
        try:
            deadline = asyncio.get_running_loop().time() + 2.0
            while state.listener_session.companionship_cue_state is not ListenerSessionCueState.ABANDONED:
                if asyncio.get_running_loop().time() >= deadline:
                    raise AssertionError(f"{failed_stage} failure did not settle the companionship cue")
                await asyncio.sleep(0.01)
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    assert queue.empty()
    assert state.listener_session.claim_companionship() is None
    assert "the unheard studio umbrella" not in state.running_jokes
    assert state.pending_verbal_gag is None
    consume_milestone.assert_not_awaited()


@pytest.mark.asyncio
async def test_companionship_quality_fallback_is_ordinary_and_does_not_reuse_failed_cue(tmp_path):
    from mammamiradio.audio.audio_quality import AudioQualityError

    state = _make_state()
    now = [0.0]
    state.listener_session = ListenerSession(monotonic=lambda: now[0])
    state.listener_session.observe_active_count(1)
    now[0] = 1800.0
    config = _make_config()
    config.tmp_dir = tmp_path
    config.cache_dir = tmp_path
    queue: asyncio.Queue[Segment] = asyncio.Queue(maxsize=8)
    host = config.hosts[0]
    generated_audio = tmp_path / "generated.mp3"
    generated_audio.write_bytes(b"generated audio" * 200)
    canned_audio = tmp_path / "canned.mp3"
    canned_audio.write_bytes(b"canned audio" * 200)

    async def _write_banter(*_args, **kwargs):
        context = kwargs["companionship_context"]
        return (
            [(host, "We have had company for a while, piano piano.")],
            BanterCommit(
                companionship=CompanionshipBanterCommit(duration_bucket=context.duration_bucket),
            ),
        )

    quality_calls = 0

    def _quality(*_args, **_kwargs):
        nonlocal quality_calls
        quality_calls += 1
        if quality_calls == 1:
            raise AudioQualityError("generated break is not airable")

    with (
        patch(f"{PRODUCER_MODULE}.next_segment_type", return_value=SegmentType.BANTER),
        patch(f"{SCRIPTWRITER_MODULE}.has_script_llm", return_value=True),
        patch(f"{SCRIPTWRITER_MODULE}.write_banter", new_callable=AsyncMock, side_effect=_write_banter),
        patch(
            f"{SCRIPTWRITER_MODULE}.write_transition",
            new_callable=AsyncMock,
            return_value=(host, "The studio keeps moving.", None),
        ),
        patch(f"{PRODUCER_MODULE}.synthesize", new_callable=AsyncMock, return_value=generated_audio),
        patch(f"{PRODUCER_MODULE}.synthesize_dialogue", new_callable=AsyncMock, return_value=generated_audio),
        patch(f"{PRODUCER_MODULE}._try_crossfade", new_callable=AsyncMock, return_value=generated_audio),
        patch(f"{PRODUCER_MODULE}.concat_files"),
        patch(f"{PRODUCER_MODULE}.validate_segment_audio", side_effect=_quality),
        patch(f"{PRODUCER_MODULE}._probe_segment_duration", return_value=1.0),
        patch(f"{PRODUCER_MODULE}._pick_canned_clip", return_value=canned_audio),
        patch(f"{PRODUCER_MODULE}.fetch_home_context", new_callable=AsyncMock),
    ):
        await _run_until_queued(queue, state, config)

    segment = queue.get_nowait()
    assert segment.path == canned_audio
    assert segment.metadata["canned"] is True
    assert "listener_session_epoch" not in segment.metadata
    assert "listener_session_cue" not in segment.metadata
    assert state.listener_session.companionship_cue_state is ListenerSessionCueState.ABANDONED
    assert state.listener_session.claim_companionship() is None


def test_companionship_admission_fence_rejects_disconnect_before_queue():
    from mammamiradio.scheduling.producer import _companionship_admission_stale_reason

    state, claim = _claimed_companionship_state()
    segment = Segment(
        type=SegmentType.BANTER,
        path=Path("cue.mp3"),
        metadata={"listener_session_epoch": claim.epoch, "listener_session_cue": "companionship"},
    )
    state.listener_session.observe_active_count(0, now=1_801.0)

    assert _companionship_admission_stale_reason(state, segment) == GenerationWasteReason.LISTENER_SESSION_STALE


@pytest.mark.parametrize(
    "reason",
    [
        GenerationWasteReason.QUALITY_GATE_REJECT,
        GenerationWasteReason.SESSION_STOPPED,
        GenerationWasteReason.STALE_SOURCE,
        GenerationWasteReason.STALE_PLAYLIST,
        GenerationWasteReason.STALE_CHAOS,
        GenerationWasteReason.STALE_CONTINUITY,
        GenerationWasteReason.AIR_NEXT_OVERFLOW,
        GenerationWasteReason.EGRESS_STALE,
        GenerationWasteReason.OPERATOR_PURGE,
        GenerationWasteReason.OPERATOR_STOP,
        GenerationWasteReason.OPERATOR_PANIC,
        GenerationWasteReason.OPERATOR_QUEUE_REMOVE,
        GenerationWasteReason.LISTENER_SESSION_STALE,
    ],
)
def test_record_discard_centrally_abandons_companionship_for_every_queue_path(reason):
    state, claim = _claimed_companionship_state()
    assert state.listener_session.mark_companionship_queued(claim.epoch) is True
    segment = Segment(
        type=SegmentType.BANTER,
        path=Path("cue.mp3"),
        metadata={"listener_session_epoch": claim.epoch, "listener_session_cue": "companionship"},
    )

    state.record_discard(segment, reason=reason)
    assert state.listener_session.companionship_cue_state.value == "abandoned"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "unsafe_text",
    [
        "Someone just tuned in, apparently.",
        "Looks like we have a new friend with us.",
        "Rieccoti con noi!",
    ],
)
async def test_listener_truth_guard_repairs_final_assembled_copy(unsafe_text):
    config = _make_config()
    state = _make_state()
    safe_lines = [(config.hosts[0], "Abbiamo compagnia da un po', ma la musica decide tutto.")]
    unsafe_lines = [(config.hosts[0], unsafe_text)]
    with patch(
        f"{PRODUCER_MODULE}._sw.repair_banter_without_listener_context",
        new=AsyncMock(return_value=safe_lines),
    ) as repair:
        lines, transition, changed, transition_replaced = await _listener_truth_guard(
            state,
            config,
            unsafe_lines,
            transition_text="And back to the music.",
            playback_tracks=(state.playlist[0],),
        )

    assert changed is True
    assert transition_replaced is False
    assert transition == "And back to the music."
    assert [(line.host, line.text) for line in lines] == safe_lines
    assert all(line.delivery == "neutral" for line in lines)
    repair.assert_awaited_once_with(state, config, playback_tracks=(state.playlist[0],))


@pytest.mark.asyncio
async def test_listener_truth_guard_clears_delivery_from_repaired_copy():
    """A safety replacement must reach TTS as clean, neutral dialogue metadata."""
    config = _make_config()
    state = _make_state()
    host = config.hosts[0]
    unsafe_lines = [DialogueLine(host, "Someone just tuned in, apparently.", "energetic")]
    repaired_lines = [DialogueLine(host, "The studio keeps moving, amici.", "playful")]

    with patch(
        f"{PRODUCER_MODULE}._sw.repair_banter_without_listener_context",
        new=AsyncMock(return_value=repaired_lines),
    ):
        lines, _transition, changed, _transition_replaced = await _listener_truth_guard(
            state,
            config,
            unsafe_lines,
        )

    assert changed is True
    assert lines == [DialogueLine(host, "The studio keeps moving, amici.")]
    assert lines[0].text == "The studio keeps moving, amici."
    assert lines[0].delivery == "neutral"


@pytest.mark.asyncio
async def test_listener_truth_guard_allows_one_fact_bound_named_resident_return():
    from mammamiradio.core.listener_truth import home_return_authority_for_directive

    config = _make_config()
    state = _make_state()
    state.last_banter_return_authority = home_return_authority_for_directive(
        "ha:person.example_resident_one",
        "Residente uno è appena tornato a casa. Un caloroso bentornato.",
        bindings=SYNTHETIC_BINDINGS,
    )
    lines = [(config.hosts[0], "Bentornato Residente uno.")]

    with patch(
        f"{PRODUCER_MODULE}._sw.repair_banter_without_listener_context",
        new=AsyncMock(),
    ) as repair:
        guarded, transition, changed, transition_replaced = await _listener_truth_guard(
            state,
            config,
            lines,
        )

    assert [(line.host, line.text) for line in guarded] == lines
    assert guarded[0].delivery == "neutral"
    assert transition is None
    assert changed is False
    assert transition_replaced is False
    assert state.last_banter_return_authority is not None
    repair.assert_not_awaited()


@pytest.mark.asyncio
async def test_listener_truth_guard_rejects_return_line_that_names_another_resident():
    from mammamiradio.core.listener_truth import home_return_authority_for_directive

    config = _make_config()
    state = _make_state()
    state.last_banter_return_authority = home_return_authority_for_directive(
        "ha:person.example_resident_one",
        "Residente uno è appena tornato a casa. Un caloroso bentornato.",
        bindings=SYNTHETIC_BINDINGS,
    )
    safe_lines = [(config.hosts[0], "The studio keeps moving, amici.")]

    with patch(
        f"{PRODUCER_MODULE}._sw.repair_banter_without_listener_context",
        new=AsyncMock(return_value=safe_lines),
    ) as repair:
        guarded, _transition, changed, _transition_replaced = await _listener_truth_guard(
            state,
            config,
            [(config.hosts[0], "Residente uno is back with Residente due.")],
        )

    assert [(line.host, line.text) for line in guarded] == safe_lines
    assert all(line.delivery == "neutral" for line in guarded)
    assert changed is True
    assert state.last_banter_return_authority is None
    repair.assert_awaited_once()


@pytest.mark.asyncio
async def test_listener_truth_guard_rejects_unbound_named_return():
    config = _make_config()
    state = _make_state()
    safe_lines = [(config.hosts[0], "The music continues, amici.")]

    with patch(
        f"{PRODUCER_MODULE}._sw.repair_banter_without_listener_context",
        new=AsyncMock(return_value=safe_lines),
    ) as repair:
        guarded, _transition, changed, _transition_replaced = await _listener_truth_guard(
            state,
            config,
            [(config.hosts[0], "Bentornato Residente uno.")],
        )

    assert [(line.host, line.text) for line in guarded] == safe_lines
    assert all(line.delivery == "neutral" for line in guarded)
    assert changed is True
    repair.assert_awaited_once()


@pytest.mark.asyncio
async def test_listener_truth_guard_abandons_second_unsafe_generation():
    config = _make_config()
    state = _make_state()
    unsafe_lines = [(config.hosts[0], "Qualcuno si è appena sintonizzato.")]
    with patch(
        f"{PRODUCER_MODULE}._sw.repair_banter_without_listener_context",
        new=AsyncMock(return_value=unsafe_lines),
    ):
        lines, transition, changed, _transition_replaced = await _listener_truth_guard(
            state,
            config,
            unsafe_lines,
        )

    from mammamiradio.core.listener_truth import contains_unsafe_listener_claims

    assert changed is True
    assert transition is None
    assert not contains_unsafe_listener_claims(text for _host, text in lines)


@pytest.mark.asyncio
async def test_listener_truth_guard_replaces_unsafe_transition():
    config = _make_config()
    state = _make_state()
    safe_lines = [(config.hosts[0], "La musica continua, e noi pure.")]
    with patch(
        f"{PRODUCER_MODULE}._sw.repair_banter_without_listener_context",
        new=AsyncMock(return_value=safe_lines),
    ):
        lines, transition, changed, transition_replaced = await _listener_truth_guard(
            state,
            config,
            safe_lines,
            transition_text="Welcome back, amici.",
        )

    assert changed is True
    assert transition_replaced is True
    assert transition is not None
    assert "Welcome back" not in transition
    assert [(line.host, line.text) for line in lines] == safe_lines
    assert all(line.delivery == "neutral" for line in lines)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("generated_text", "expected_accepted"),
    [
        ("The studio keeps moving, piano piano.", True),
        ("Someone just tuned in, apparently.", False),
    ],
)
async def test_producer_applies_banter_mutations_only_after_final_truth_acceptance(
    tmp_path,
    generated_text,
    expected_accepted,
):
    state = _make_state()
    config = _make_config()
    config.tmp_dir = tmp_path
    config.cache_dir = tmp_path
    queue: asyncio.Queue[Segment] = asyncio.Queue(maxsize=8)
    host = config.hosts[0]
    safe_repair = [(host, "The music continues without guessing who is listening.")]
    commit = BanterCommit(pending_joke={"text": "the studio umbrella", "punch": 4.0})

    with (
        patch(f"{PRODUCER_MODULE}.next_segment_type", return_value=SegmentType.BANTER),
        patch(f"{SCRIPTWRITER_MODULE}.has_script_llm", return_value=True),
        patch(
            f"{SCRIPTWRITER_MODULE}.write_banter",
            new_callable=AsyncMock,
            return_value=([(host, generated_text)], commit),
        ),
        patch(
            f"{SCRIPTWRITER_MODULE}.write_transition",
            new_callable=AsyncMock,
            return_value=(host, "The studio keeps moving.", None),
        ),
        patch(
            f"{SCRIPTWRITER_MODULE}.repair_banter_without_listener_context",
            new_callable=AsyncMock,
            return_value=safe_repair,
        ) as repair,
        patch(f"{PRODUCER_MODULE}.synthesize", new_callable=AsyncMock, return_value=_fake_path()),
        patch(f"{PRODUCER_MODULE}.synthesize_dialogue", new_callable=AsyncMock, return_value=_fake_path()),
        patch(f"{PRODUCER_MODULE}._try_crossfade", new_callable=AsyncMock, return_value=_fake_path()),
        patch(f"{PRODUCER_MODULE}.concat_files", return_value=_fake_path()),
        patch(f"{PRODUCER_MODULE}._probe_segment_duration", return_value=1.0),
        patch(f"{PRODUCER_MODULE}.fetch_home_context", new_callable=AsyncMock),
    ):
        await _run_until_queued(queue, state, config)

    assert ("the studio umbrella" in state.running_jokes) is expected_accepted
    if expected_accepted:
        repair.assert_not_awaited()
    else:
        repair.assert_awaited_once()


# ---------------------------------------------------------------------------
# _pick_brand unit tests
# ---------------------------------------------------------------------------


def test_pick_brand_avoids_recent():
    """_pick_brand avoids recently-aired brands."""
    from mammamiradio.hosts.ad_creative import AdBrand, _pick_brand

    brands = [
        AdBrand(name="BrandA", tagline="A", category="tech"),
        AdBrand(name="BrandB", tagline="B", category="food"),
    ]

    class FakeHistory:
        def __init__(self, brand_name):
            self.brand = brand_name

    # BrandA was just aired, so BrandB should be picked
    history = [FakeHistory("BrandA")]
    # Run multiple times to verify BrandA is avoided
    for _ in range(10):
        result = _pick_brand(brands, history)
        assert result.name == "BrandB"


def test_pick_brand_all_recent_allows_repeats():
    """_pick_brand allows repeats when all brands are recently aired."""
    from mammamiradio.hosts.ad_creative import AdBrand, _pick_brand

    brands = [
        AdBrand(name="BrandA", tagline="A", category="tech"),
    ]

    class FakeHistory:
        def __init__(self, brand_name):
            self.brand = brand_name

    history = [FakeHistory("BrandA")]
    result = _pick_brand(brands, history)
    assert result.name == "BrandA"


# ---------------------------------------------------------------------------
# _latest_music_file / _try_crossfade unit tests
# ---------------------------------------------------------------------------


def _unit_prepared_handoff(tmp_path: Path, *, tail_exists: bool = True) -> PreparedMusicHandoff:
    source = tmp_path / "norm_song.mp3"
    head = tmp_path / "song_head.mp3"
    tail = tmp_path / "song_tail.mp3"
    source.write_bytes(b"source")
    head.write_bytes(b"head")
    if tail_exists:
        tail.write_bytes(b"tail")
    music = Segment(type=SegmentType.MUSIC, path=source, duration_sec=120.0, ephemeral=False)
    return PreparedMusicHandoff(
        music_segment=music,
        source_path=source,
        split=Mp3HandoffSplit(
            head_path=head,
            tail_path=tail,
            playable_start_byte=0,
            head_end_byte=4,
            playable_end_byte=8,
            head_duration_sec=112.0,
            tail_duration_sec=8.0,
            source_duration_sec=120.0,
            frame_count=10,
            head_frame_count=8,
            tail_frame_count=2,
        ),
    )


def test_latest_music_file_returns_none_for_empty_dir(tmp_path):
    """_latest_music_file returns None when no music files exist."""
    from mammamiradio.scheduling import producer

    producer._last_music_file = None
    from mammamiradio.scheduling.producer import _latest_music_file

    result = _latest_music_file(tmp_path)
    assert result is None


def test_latest_music_file_returns_most_recent(tmp_path):
    """_latest_music_file returns the most recent music file."""
    import time

    from mammamiradio.scheduling import producer

    producer._last_music_file = None
    from mammamiradio.scheduling.producer import _latest_music_file

    old = tmp_path / "music_old.mp3"
    old.write_bytes(b"old")
    time.sleep(0.02)
    new = tmp_path / "music_new.mp3"
    new.write_bytes(b"new")

    result = _latest_music_file(tmp_path)
    assert result == new


def test_latest_music_file_uses_cache():
    """_latest_music_file returns cached path when available."""
    from mammamiradio.scheduling import producer
    from mammamiradio.scheduling.producer import _latest_music_file

    fake_path = Path("/tmp/music_cached.mp3")
    fake_path.parent.mkdir(parents=True, exist_ok=True)
    fake_path.write_bytes(b"cached")
    producer._last_music_file = fake_path

    result = _latest_music_file(Path("/tmp/nonexistent"))
    assert result == fake_path

    # Cleanup
    producer._last_music_file = None
    fake_path.unlink(missing_ok=True)


@pytest.mark.asyncio
async def test_try_crossfade_no_reserved_tail():
    """_try_crossfade returns voice_path when no reserved tail exists."""
    from mammamiradio.scheduling import producer
    from mammamiradio.scheduling.producer import _try_crossfade

    producer._last_music_file = None
    config = _make_config()
    config.tmp_dir = Path("/tmp/mammamiradio_test_xfade")
    config.tmp_dir.mkdir(exist_ok=True)
    voice = config.tmp_dir / "voice.mp3"
    voice.write_bytes(b"voice")
    output = config.tmp_dir / "output.mp3"

    result = await _try_crossfade(voice, config, output, None)
    assert result == voice

    # Cleanup
    voice.unlink(missing_ok=True)


@pytest.mark.asyncio
async def test_try_crossfade_success(tmp_path):
    """_try_crossfade returns output_path on successful crossfade."""
    from mammamiradio.scheduling.producer import _try_crossfade

    voice = tmp_path / "voice.mp3"
    voice.write_bytes(b"voice")
    tail = tmp_path / "reserved_tail.mp3"
    tail.write_bytes(b"tail")
    output = tmp_path / "output.mp3"

    config = _make_config()
    config.tmp_dir = tmp_path

    def fake_crossfade(*args, **kwargs):
        output.write_bytes(b"crossfaded")

    with patch(f"{PRODUCER_MODULE}.crossfade_voice_over_tail", side_effect=fake_crossfade):
        result = await _try_crossfade(voice, config, output, tail)

    assert result == output


@pytest.mark.asyncio
async def test_try_crossfade_failure_returns_voice(tmp_path):
    """_try_crossfade returns voice_path when crossfade fails."""
    from mammamiradio.scheduling.producer import _try_crossfade

    voice = tmp_path / "voice.mp3"
    voice.write_bytes(b"voice")
    tail = tmp_path / "reserved_tail.mp3"
    tail.write_bytes(b"tail")
    output = tmp_path / "output.mp3"

    config = _make_config()
    config.tmp_dir = tmp_path

    with patch(f"{PRODUCER_MODULE}.crossfade_voice_over_tail", side_effect=RuntimeError("ffmpeg failed")):
        result = await _try_crossfade(voice, config, output, tail)

    assert result == voice


@pytest.mark.asyncio
async def test_try_crossfade_missing_reserved_tail_discards_owned_head(tmp_path):
    from mammamiradio.scheduling.producer import _try_crossfade

    prepared = _unit_prepared_handoff(tmp_path, tail_exists=False)
    voice = tmp_path / "voice.mp3"
    voice.write_bytes(b"voice")
    output = tmp_path / "output.mp3"
    output.write_bytes(b"partial")
    config = _make_config()
    config.tmp_dir = tmp_path

    result = await _try_crossfade(voice, config, output, prepared)

    assert result == voice
    assert voice.exists()
    assert not output.exists()
    assert not prepared.split.head_path.exists()


def _fake_handoff_split(source: Path, output_dir: Path, _tail_seconds: float, *, stem: str) -> Mp3HandoffSplit:
    head = output_dir / f"{stem}_head.mp3"
    tail = output_dir / f"{stem}_tail.mp3"
    head.write_bytes(b"head")
    tail.write_bytes(b"tail")
    return Mp3HandoffSplit(
        head_path=head,
        tail_path=tail,
        playable_start_byte=0,
        head_end_byte=4,
        playable_end_byte=8,
        head_duration_sec=112.0,
        tail_duration_sec=8.0,
        source_duration_sec=120.0,
        frame_count=10,
        head_frame_count=8,
        tail_frame_count=2,
    )


@pytest.mark.asyncio
async def test_prepare_music_handoff_source_change_discards_split_outputs(tmp_path):
    from mammamiradio.scheduling.producer import _prepare_music_handoff

    source = tmp_path / "norm_song.mp3"
    source.write_bytes(b"original")
    music = Segment(type=SegmentType.MUSIC, path=source, duration_sec=120.0, ephemeral=False)
    queue: asyncio.Queue[Segment] = asyncio.Queue(maxsize=4)
    queue.put_nowait(music)
    config = _make_config()
    config.tmp_dir = tmp_path

    def _split_and_replace(*args, **kwargs):
        split = _fake_handoff_split(*args, **kwargs)
        source.write_bytes(b"changed-source-bytes")
        return split

    with patch(f"{PRODUCER_MODULE}.split_mpeg1_l3_handoff", side_effect=_split_and_replace):
        result = await _prepare_music_handoff(queue, config, tail_seconds=8.0)

    assert result is None
    assert list(tmp_path.glob("*_handoff_*_head.mp3")) == []
    assert list(tmp_path.glob("*_handoff_*_tail.mp3")) == []


@pytest.mark.asyncio
async def test_prepare_music_handoff_post_split_stat_failure_discards_outputs(tmp_path):
    from mammamiradio.scheduling.producer import _prepare_music_handoff

    source = tmp_path / "norm_song.mp3"
    source.write_bytes(b"source")
    music = Segment(type=SegmentType.MUSIC, path=source, duration_sec=120.0, ephemeral=False)
    queue: asyncio.Queue[Segment] = asyncio.Queue(maxsize=4)
    queue.put_nowait(music)
    config = _make_config()
    config.tmp_dir = tmp_path
    real_stat = Path.stat
    source_stat_calls = 0

    def _stat(path: Path, *args, **kwargs):
        nonlocal source_stat_calls
        if path == source:
            source_stat_calls += 1
            if source_stat_calls == 2:
                raise FileNotFoundError(source)
        return real_stat(path, *args, **kwargs)

    with (
        patch(f"{PRODUCER_MODULE}.peek_music_handoff_candidate", return_value=music),
        patch.object(Path, "stat", _stat),
        patch(f"{PRODUCER_MODULE}.split_mpeg1_l3_handoff", side_effect=_fake_handoff_split),
    ):
        result = await _prepare_music_handoff(queue, config, tail_seconds=8.0)

    assert result is None
    assert list(tmp_path.glob("*_handoff_*_head.mp3")) == []
    assert list(tmp_path.glob("*_handoff_*_tail.mp3")) == []


@pytest.mark.asyncio
async def test_prepare_music_handoff_split_failure_discards_partial_known_outputs(tmp_path):
    from mammamiradio.scheduling.producer import _prepare_music_handoff

    source = tmp_path / "norm_song.mp3"
    source.write_bytes(b"source")
    music = Segment(type=SegmentType.MUSIC, path=source, duration_sec=120.0, ephemeral=False)
    queue: asyncio.Queue[Segment] = asyncio.Queue(maxsize=4)
    queue.put_nowait(music)
    config = _make_config()
    config.tmp_dir = tmp_path

    def _partially_write_then_fail(_source, output_dir, _tail_seconds, *, stem):
        (output_dir / f"{stem}_head.mp3").write_bytes(b"partial-head")
        (output_dir / f"{stem}_tail.mp3").write_bytes(b"partial-tail")
        raise RuntimeError("split failed after publishing outputs")

    with patch(
        f"{PRODUCER_MODULE}.split_mpeg1_l3_handoff",
        side_effect=_partially_write_then_fail,
    ):
        result = await _prepare_music_handoff(queue, config, tail_seconds=8.0)

    assert result is None
    assert list(tmp_path.glob("*_handoff_*_head.mp3")) == []
    assert list(tmp_path.glob("*_handoff_*_tail.mp3")) == []


@pytest.mark.asyncio
async def test_prepare_music_handoff_cancellation_drains_thread_then_cleans_outputs(tmp_path):
    from mammamiradio.scheduling.producer import _prepare_music_handoff

    source = tmp_path / "norm_song.mp3"
    source.write_bytes(b"source")
    music = Segment(type=SegmentType.MUSIC, path=source, duration_sec=120.0, ephemeral=False)
    queue: asyncio.Queue[Segment] = asyncio.Queue(maxsize=4)
    queue.put_nowait(music)
    config = _make_config()
    config.tmp_dir = tmp_path
    started = threading.Event()
    release = threading.Event()

    def _blocking_split(*args, **kwargs):
        started.set()
        assert release.wait(timeout=2.0)
        return _fake_handoff_split(*args, **kwargs)

    with patch(f"{PRODUCER_MODULE}.split_mpeg1_l3_handoff", side_effect=_blocking_split):
        task = asyncio.create_task(_prepare_music_handoff(queue, config, tail_seconds=8.0))
        deadline = asyncio.get_running_loop().time() + 2.0
        while not started.is_set():
            if asyncio.get_running_loop().time() > deadline:
                raise AssertionError("split worker did not start")
            await asyncio.sleep(0.01)
        task.cancel()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await task

    assert list(tmp_path.glob("*_handoff_*_head.mp3")) == []
    assert list(tmp_path.glob("*_handoff_*_tail.mp3")) == []


@pytest.mark.asyncio
async def test_owned_child_group_waits_for_raw_executor_sibling_before_cleanup(tmp_path):
    """A sibling failure cannot detach an executor worker that publishes later."""
    from mammamiradio.scheduling.producer import _gather_owned_child_tasks

    late_output = tmp_path / "late_child.mp3"
    worker_started = threading.Event()
    release_worker = threading.Event()
    sibling_failed = asyncio.Event()

    def _late_publish() -> Path:
        worker_started.set()
        assert release_worker.wait(timeout=2.0)
        late_output.write_bytes(b"late")
        return late_output

    async def _raw_executor_child() -> Path:
        return await asyncio.get_running_loop().run_in_executor(None, _late_publish)

    async def _failing_child() -> None:
        while not worker_started.is_set():
            await asyncio.sleep(0.01)
        sibling_failed.set()
        raise RuntimeError("sibling failed")

    raw_task = asyncio.create_task(_raw_executor_child())
    failing_task = asyncio.create_task(_failing_child())
    group_task = asyncio.create_task(_gather_owned_child_tasks([failing_task, raw_task], tmp_path))
    try:
        await asyncio.wait_for(sibling_failed.wait(), timeout=2.0)
        await asyncio.sleep(0.02)
        assert not group_task.done()
        release_worker.set()
        with pytest.raises(RuntimeError, match="sibling failed"):
            await group_task
    finally:
        release_worker.set()
        if not group_task.done():
            group_task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await group_task

    assert not late_output.exists()


@pytest.mark.asyncio
async def test_impossible_moment_cancellation_drains_tts_before_cleanup(tmp_path):
    """Cancellation waits for late TTS publication, then removes the known path."""
    from mammamiradio.scheduling.producer import _synthesize_impossible_moment

    config = _make_config()
    config.tmp_dir = tmp_path
    state = _make_state()
    worker_started = threading.Event()
    release_worker = threading.Event()

    async def _late_synthesize(_text, _voice, output_path, **_kwargs) -> None:
        def _publish() -> None:
            worker_started.set()
            assert release_worker.wait(timeout=2.0)
            output_path.write_bytes(b"late-tts")

        await asyncio.get_running_loop().run_in_executor(None, _publish)

    with patch(f"{PRODUCER_MODULE}.synthesize", side_effect=_late_synthesize):
        task = asyncio.create_task(_synthesize_impossible_moment("Una cosa impossibile.", config, state))
        try:
            deadline = asyncio.get_running_loop().time() + 2.0
            while not worker_started.is_set():
                if asyncio.get_running_loop().time() > deadline:
                    raise AssertionError("TTS worker did not start")
                await asyncio.sleep(0.01)
            task.cancel()
            await asyncio.sleep(0.02)
            assert not task.done()
            release_worker.set()
            with pytest.raises(asyncio.CancelledError):
                await task
        finally:
            release_worker.set()

    assert list(tmp_path.glob("impossible_*.mp3")) == []
    assert list(tmp_path.glob("impossible_xf_*.mp3")) == []


@pytest.mark.asyncio
@pytest.mark.parametrize("cached", [False, True])
async def test_egress_cancellation_drains_worker_before_staging_cleanup(tmp_path, cached):
    """Fresh and cached egress workers settle before their scratch is removed."""
    from mammamiradio.scheduling.producer import _apply_egress

    config = _make_config()
    config.tmp_dir = tmp_path / "tmp"
    config.cache_dir = tmp_path / "cache"
    config.tmp_dir.mkdir()
    config.cache_dir.mkdir()
    source_dir = config.cache_dir if cached else config.tmp_dir
    source = source_dir / "source.mp3"
    source.write_bytes(b"source")
    segment = Segment(
        type=SegmentType.BANTER,
        path=source,
        ephemeral=not cached,
    )
    worker_started = threading.Event()
    release_worker = threading.Event()
    outputs: list[Path] = []

    def _late_egress(_source, output_path) -> bool:
        outputs.append(output_path)
        worker_started.set()
        assert release_worker.wait(timeout=2.0)
        output_path.write_bytes(b"late-egress")
        return True

    with (
        patch(f"{PRODUCER_MODULE}.broadcast_chain_version", return_value="test-chain"),
        patch(f"{PRODUCER_MODULE}.apply_broadcast_chain", side_effect=_late_egress),
    ):
        task = asyncio.create_task(_apply_egress(segment, config))
        try:
            deadline = asyncio.get_running_loop().time() + 2.0
            while not worker_started.is_set():
                if asyncio.get_running_loop().time() > deadline:
                    raise AssertionError("egress worker did not start")
                await asyncio.sleep(0.01)
            task.cancel()
            await asyncio.sleep(0.02)
            assert not task.done()
            release_worker.set()
            with pytest.raises(asyncio.CancelledError):
                await task
        finally:
            release_worker.set()

    assert source.read_bytes() == b"source"
    assert outputs
    assert all(not path.exists() for path in outputs)


@pytest.mark.asyncio
async def test_handoff_commit_rejection_discards_split_and_egressed_render(tmp_path):
    from mammamiradio.scheduling.producer import _enqueue_handoff_with_egress

    prepared = _unit_prepared_handoff(tmp_path)
    speech_path = tmp_path / "speech.mp3"
    speech_path.write_bytes(b"speech")
    egressed_path = tmp_path / "speech_egressed.mp3"
    egressed_path.write_bytes(b"egressed")
    segment = Segment(type=SegmentType.BANTER, path=speech_path, ephemeral=True)
    egressed = Segment(type=SegmentType.BANTER, path=egressed_path, ephemeral=True)
    queue: asyncio.Queue[Segment] = asyncio.Queue(maxsize=4)
    queue.put_nowait(prepared.music_segment)
    state = _make_state()
    config = _make_config()
    config.tmp_dir = tmp_path

    with (
        patch(f"{PRODUCER_MODULE}._apply_egress", new_callable=AsyncMock, return_value=egressed),
        patch(f"{PRODUCER_MODULE}.commit_music_handoff", return_value=False),
    ):
        result = await _enqueue_handoff_with_egress(
            queue,
            state,
            config,
            segment,
            prepared=prepared,
            shadow_entry={"id": "speech"},
        )

    assert result is None
    assert not prepared.split.head_path.exists()
    assert not prepared.split.tail_path.exists()
    assert not egressed_path.exists()


@pytest.mark.asyncio
async def test_handoff_commit_transfers_owner_before_bookkeeping(tmp_path):
    from mammamiradio.scheduling.producer import _enqueue_handoff_with_egress

    prepared = _unit_prepared_handoff(tmp_path)
    successor_path = tmp_path / "successor.mp3"
    successor_path.write_bytes(b"successor")
    successor = Segment(type=SegmentType.BANTER, path=successor_path, ephemeral=True)
    queue: asyncio.Queue[Segment] = asyncio.Queue(maxsize=4)
    queue.put_nowait(prepared.music_segment)
    state = _make_state()
    config = _make_config()
    config.tmp_dir = tmp_path
    transfer = MagicMock()

    def _fail_bookkeeping(*_args, **_kwargs):
        transfer.assert_called_once_with()
        raise RuntimeError("bookkeeping failed")

    with (
        patch(f"{PRODUCER_MODULE}._apply_egress", new_callable=AsyncMock, return_value=successor),
        patch(f"{PRODUCER_MODULE}._remember_enqueued", side_effect=_fail_bookkeeping),
        pytest.raises(RuntimeError, match="bookkeeping failed"),
    ):
        await _enqueue_handoff_with_egress(
            queue,
            state,
            config,
            successor,
            prepared=prepared,
            shadow_entry={"id": "successor"},
            ownership_transfer=transfer,
        )

    queued = list(queue._queue)
    assert queued == [prepared.music_segment, successor]
    assert prepared.music_segment.path == prepared.split.head_path
    assert prepared.split.head_path.exists()
    assert successor_path.exists()


@pytest.mark.asyncio
async def test_handoff_precommit_exception_discards_private_egress_render(tmp_path):
    """A post-egress failure cannot leak the replacement before queue commit."""
    from mammamiradio.scheduling.producer import _enqueue_handoff_with_egress

    prepared = _unit_prepared_handoff(tmp_path)
    source_path = tmp_path / "successor_source.mp3"
    source_path.write_bytes(b"source")
    egressed_path = tmp_path / "successor_egressed.mp3"
    egressed_path.write_bytes(b"egressed")
    source = Segment(type=SegmentType.BANTER, path=source_path, ephemeral=True)
    egressed = Segment(type=SegmentType.BANTER, path=egressed_path, ephemeral=True)
    queue: asyncio.Queue[Segment] = asyncio.Queue(maxsize=4)
    queue.put_nowait(prepared.music_segment)
    state = _make_state()
    config = _make_config()
    config.tmp_dir = tmp_path

    with (
        patch(f"{PRODUCER_MODULE}._apply_egress", new_callable=AsyncMock, return_value=egressed),
        patch.object(StationState, "add_render_stage_timing", side_effect=RuntimeError("timing failed")),
        pytest.raises(RuntimeError, match="timing failed"),
    ):
        await _enqueue_handoff_with_egress(
            queue,
            state,
            config,
            source,
            prepared=prepared,
            shadow_entry={"id": "successor"},
        )

    assert list(queue._queue) == [prepared.music_segment]
    assert source_path.exists()
    assert not egressed_path.exists()
    assert not prepared.split.head_path.exists()
    assert not prepared.split.tail_path.exists()


@pytest.mark.asyncio
async def test_ordinary_enqueue_transfers_owner_before_bookkeeping(tmp_path):
    """Once queue.put succeeds, later bookkeeping cannot retain caller ownership."""
    from mammamiradio.scheduling.producer import _enqueue_with_egress

    path = tmp_path / "ordinary.mp3"
    path.write_bytes(b"audio")
    segment = Segment(type=SegmentType.BANTER, path=path, ephemeral=True)
    queue: asyncio.Queue[Segment] = asyncio.Queue(maxsize=4)
    state = _make_state()
    config = _make_config()
    config.tmp_dir = tmp_path
    transfer = MagicMock()

    def _fail_bookkeeping(*_args, **_kwargs):
        transfer.assert_called_once_with()
        raise RuntimeError("bookkeeping failed")

    with (
        patch(f"{PRODUCER_MODULE}._apply_egress", new_callable=AsyncMock, return_value=segment),
        patch(f"{PRODUCER_MODULE}._remember_enqueued", side_effect=_fail_bookkeeping),
        pytest.raises(RuntimeError, match="bookkeeping failed"),
    ):
        await _enqueue_with_egress(
            queue,
            state,
            config,
            segment,
            ownership_transfer=transfer,
        )

    assert list(queue._queue) == [segment]
    assert path.read_bytes() == b"audio"


@pytest.mark.asyncio
async def test_ordinary_enqueue_keeps_owner_on_post_capacity_stale_rejection(tmp_path):
    """A stale retraction must not transfer unrelated private attempt artifacts."""
    from mammamiradio.scheduling.producer import (
        _enqueue_with_egress,
        _ProducerAttemptOwnership,
    )

    path = tmp_path / "ordinary.mp3"
    sentinel = tmp_path / "private_sentinel.mp3"
    path.write_bytes(b"audio")
    sentinel.write_bytes(b"private")
    segment = Segment(type=SegmentType.BANTER, path=path, ephemeral=True)
    queue: asyncio.Queue[Segment] = asyncio.Queue(maxsize=4)
    state = _make_state()
    config = _make_config()
    config.tmp_dir = tmp_path
    owner = _ProducerAttemptOwnership.create(tmp_path)
    owner.begin()
    owner.own_paths(path, sentinel)
    stale_results = iter((False, False, True))

    with patch(f"{PRODUCER_MODULE}._apply_egress", new_callable=AsyncMock, return_value=segment):
        result = await _enqueue_with_egress(
            queue,
            state,
            config,
            segment,
            stale_check=lambda: next(stale_results),
            ownership_transfer=owner.transfer,
        )

    assert result is False
    assert queue.empty()
    assert owner.active is True
    assert sentinel.exists()
    owner.discard()
    assert not sentinel.exists()


def test_attempt_owner_uses_ephemeral_contract_under_tmp_root(tmp_path):
    """Directory overlap never converts shared cache audio into private scratch."""
    from mammamiradio.scheduling.producer import _ProducerAttemptOwnership

    cache_path = tmp_path / "norm_shared.mp3"
    scratch_path = tmp_path / "banter_private.mp3"
    cache_path.write_bytes(b"cached")
    scratch_path.write_bytes(b"scratch")
    owner = _ProducerAttemptOwnership.create(tmp_path)
    owner.begin()
    owner.own_segment(Segment(type=SegmentType.MUSIC, path=cache_path, ephemeral=False))
    owner.own_segment(Segment(type=SegmentType.BANTER, path=scratch_path, ephemeral=True))

    owner.discard()

    assert cache_path.read_bytes() == b"cached"
    assert not scratch_path.exists()


@pytest.mark.asyncio
async def test_failed_news_attempt_is_discarded_before_forced_resume_bridge_transfer(tmp_path):
    """A later bridge cannot inherit and silently release a failed attempt."""

    state = _make_state()
    config = _make_config()
    config.tmp_dir = tmp_path
    config.cache_dir = tmp_path
    config.pacing.lookahead_segments = 2
    queue: asyncio.Queue[Segment] = asyncio.Queue(maxsize=4)
    host = config.hosts[0]
    news_failed = asyncio.Event()
    bridge_queued = asyncio.Event()
    second_news_started = threading.Event()
    release_second_news = threading.Event()
    bridge_path = tmp_path / "resume_bridge.mp3"
    synth_calls = 0

    async def _write_then_fail(_text, _voice, output_path, **_kwargs) -> None:
        nonlocal synth_calls
        synth_calls += 1
        if synth_calls == 1:
            output_path.write_bytes(b"partial-news")
            state.session_stopped = True
            news_failed.set()
            raise RuntimeError("news TTS failed after publication")

        def _late_second_news() -> None:
            second_news_started.set()
            assert release_second_news.wait(timeout=2.0)
            output_path.write_bytes(b"second-news")

        await asyncio.get_running_loop().run_in_executor(None, _late_second_news)

    async def _queue_bridge(queue_segment, *_args, **_kwargs) -> bool:
        bridge_path.write_bytes(b"bridge")
        admitted = await queue_segment(
            Segment(
                type=SegmentType.BANTER,
                path=bridge_path,
                metadata={"resume_bridge": True, "rescue": True},
                ephemeral=True,
            )
        )
        bridge_queued.set()
        return admitted

    with (
        patch(f"{PRODUCER_MODULE}.next_segment_type", return_value=SegmentType.NEWS_FLASH),
        patch(
            f"{SCRIPTWRITER_MODULE}.write_news_flash",
            new_callable=AsyncMock,
            return_value=(host, "Ultim'ora.", "general"),
        ),
        patch(f"{PRODUCER_MODULE}.synthesize", new_callable=AsyncMock, side_effect=_write_then_fail),
        patch(f"{PRODUCER_MODULE}._queue_continuity_bridge", side_effect=_queue_bridge),
        patch(f"{PRODUCER_MODULE}.fetch_home_context", new_callable=AsyncMock),
    ):
        producer_task = asyncio.create_task(run_producer(queue, state, config))
        try:
            await asyncio.wait_for(news_failed.wait(), timeout=2.0)
            # Let the producer enter its stopped-state wait so the next live
            # iteration deterministically takes the resume-bridge path.
            await asyncio.sleep(0.05)
            state.force_recovery_active = True
            state.session_stopped = False
            state.resume_event.set()
            await asyncio.wait_for(bridge_queued.wait(), timeout=2.0)
            deadline = asyncio.get_running_loop().time() + 2.0
            while not second_news_started.is_set():
                if asyncio.get_running_loop().time() > deadline:
                    raise AssertionError("post-bridge render did not start")
                await asyncio.sleep(0.01)
            producer_task.cancel()
            await asyncio.sleep(0.02)
            assert not producer_task.done()
            release_second_news.set()
            with pytest.raises(asyncio.CancelledError):
                await producer_task
        finally:
            state.session_stopped = False
            state.resume_event.set()
            release_second_news.set()
            if not producer_task.done():
                producer_task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await producer_task

    assert list(tmp_path.glob("flash_*.mp3")) == []
    assert queue._queue and next(iter(queue._queue)).path == bridge_path
    assert bridge_path.read_bytes() == b"bridge"


@pytest.mark.asyncio
async def test_apply_talk_bed_keeps_source_until_caller_adopts_replacement(tmp_path):
    from mammamiradio.scheduling.producer import _apply_talk_bed

    source = tmp_path / "dry_voice.mp3"
    source.write_bytes(b"dry")
    config = _make_config()
    config.tmp_dir = tmp_path
    imaging = MagicMock()

    def _write_bed(_duration, output_path, _source_track):
        output_path.write_bytes(b"bed")
        return output_path

    def _write_mix(_voice_path, _bed_path, output_path, _bed_db):
        output_path.write_bytes(b"mixed")
        return output_path

    imaging.pick_talk_bed.side_effect = _write_bed
    with (
        patch(f"{PRODUCER_MODULE}._probe_segment_duration", return_value=3.0),
        patch(f"{PRODUCER_MODULE}._make_imaging_lib", return_value=imaging),
        patch(f"{PRODUCER_MODULE}.mix_voice_with_bed", side_effect=_write_mix),
    ):
        result = await _apply_talk_bed(source, config, _make_state(), prefix="banter")

    assert source.read_bytes() == b"dry"
    assert result.read_bytes() == b"mixed"
    assert list(tmp_path.glob("banter_bed_*.mp3")) == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("primary_prefix", "fallback_prefix"),
    [("banter", "banter_dry"), ("news", "news_dry")],
)
@pytest.mark.parametrize("failed_side", ["primary", "fallback"])
async def test_paired_talk_bed_asymmetric_failure_keeps_both_dry_inputs(
    tmp_path,
    primary_prefix,
    fallback_prefix,
    failed_side,
):
    from mammamiradio.scheduling.producer import _apply_paired_talk_beds

    primary = tmp_path / "primary.mp3"
    fallback = tmp_path / "fallback.mp3"
    primary.write_bytes(b"primary")
    fallback.write_bytes(b"fallback")
    config = _make_config()
    config.tmp_dir = tmp_path
    failed_prefix = primary_prefix if failed_side == "primary" else fallback_prefix

    async def _transform(_path, _config, _state, *, prefix):
        if prefix == failed_prefix:
            raise RuntimeError(f"{prefix} failed")
        output = tmp_path / f"{prefix}_bedded.mp3"
        output.write_bytes(b"bedded")
        return output

    with (
        patch(f"{PRODUCER_MODULE}._apply_talk_bed", side_effect=_transform),
        pytest.raises(RuntimeError, match="failed"),
    ):
        await _apply_paired_talk_beds(
            primary,
            fallback,
            config,
            _make_state(),
            primary_prefix=primary_prefix,
            fallback_prefix=fallback_prefix,
        )

    assert primary.exists()
    assert fallback.exists()
    assert list(tmp_path.glob("*_bedded.mp3")) == []


@pytest.mark.asyncio
async def test_paired_talk_bed_does_not_consume_either_input_until_both_succeed(tmp_path):
    from mammamiradio.scheduling.producer import _apply_paired_talk_beds

    primary = tmp_path / "primary.mp3"
    fallback = tmp_path / "fallback.mp3"
    primary.write_bytes(b"primary")
    fallback.write_bytes(b"fallback")
    config = _make_config()
    config.tmp_dir = tmp_path
    primary_done = asyncio.Event()
    release_fallback = asyncio.Event()

    async def _transform(_path, _config, _state, *, prefix):
        output = tmp_path / f"{prefix}_bedded.mp3"
        output.write_bytes(b"bedded")
        if prefix == "banter":
            primary_done.set()
        else:
            await release_fallback.wait()
        return output

    with patch(f"{PRODUCER_MODULE}._apply_talk_bed", side_effect=_transform):
        task = asyncio.create_task(
            _apply_paired_talk_beds(
                primary,
                fallback,
                config,
                _make_state(),
                primary_prefix="banter",
                fallback_prefix="banter_dry",
            )
        )
        await primary_done.wait()
        assert primary.exists()
        assert fallback.exists()
        release_fallback.set()
        primary_result, fallback_result = await task

    assert not primary.exists()
    assert not fallback.exists()
    assert primary_result.exists()
    assert fallback_result.exists()


@pytest.mark.asyncio
async def test_paired_talk_bed_cancellation_discards_completed_replacement(tmp_path):
    from mammamiradio.scheduling.producer import _apply_paired_talk_beds

    primary = tmp_path / "primary.mp3"
    fallback = tmp_path / "fallback.mp3"
    primary.write_bytes(b"primary")
    fallback.write_bytes(b"fallback")
    config = _make_config()
    config.tmp_dir = tmp_path
    primary_done = asyncio.Event()
    release_fallback = asyncio.Event()

    async def _transform(_path, _config, _state, *, prefix):
        if prefix == "banter_dry":
            await release_fallback.wait()
        output = tmp_path / f"{prefix}_bedded.mp3"
        output.write_bytes(b"bedded")
        primary_done.set()
        return output

    with patch(f"{PRODUCER_MODULE}._apply_talk_bed", side_effect=_transform):
        task = asyncio.create_task(
            _apply_paired_talk_beds(
                primary,
                fallback,
                config,
                _make_state(),
                primary_prefix="banter",
                fallback_prefix="banter_dry",
            )
        )
        await primary_done.wait()
        task.cancel()
        release_fallback.set()
        with pytest.raises(asyncio.CancelledError):
            await task

    assert primary.exists()
    assert fallback.exists()
    assert list(tmp_path.glob("*_bedded.mp3")) == []


@pytest.mark.asyncio
async def test_banter_sibling_failure_drains_late_crossfade_and_handoff_artifacts(tmp_path):
    """A failed dialogue cannot strand a late FFmpeg output or prepared split."""

    state = _make_state()
    config = _make_config()
    config.tmp_dir = tmp_path
    config.cache_dir = tmp_path
    config.pacing.lookahead_segments = 2
    queue: asyncio.Queue[Segment] = asyncio.Queue(maxsize=8)
    prepared = _unit_prepared_handoff(tmp_path)
    queue.put_nowait(prepared.music_segment)
    host = config.hosts[0]
    worker_started = threading.Event()
    release_worker = threading.Event()
    dialogue_failed = asyncio.Event()
    preparation_tasks: list[asyncio.Task] = []

    async def _prepare(*_args, **_kwargs):
        preparation_tasks.append(asyncio.current_task())
        return prepared

    async def _write_voice(_text, _voice, output_path, **_kwargs):
        output_path.write_bytes(b"voice")

    def _late_crossfade(_tail, _voice, output_path, **_kwargs):
        worker_started.set()
        assert release_worker.wait(timeout=2.0)
        output_path.write_bytes(b"late-crossfade")
        return output_path

    async def _fail_dialogue(*_args, **_kwargs):
        deadline = asyncio.get_running_loop().time() + 2.0
        while not worker_started.is_set():
            if asyncio.get_running_loop().time() > deadline:
                raise AssertionError("crossfade worker did not start")
            await asyncio.sleep(0.01)
        state.session_stopped = True
        dialogue_failed.set()
        raise RuntimeError("dialogue sibling failed")

    with (
        patch(f"{SCRIPTWRITER_MODULE}.has_script_llm", return_value=True),
        patch(f"{PRODUCER_MODULE}.next_segment_type", return_value=SegmentType.BANTER),
        patch(
            f"{SCRIPTWRITER_MODULE}.write_transition",
            new_callable=AsyncMock,
            return_value=(host, "Allora.", None),
        ),
        patch(
            f"{SCRIPTWRITER_MODULE}.write_banter",
            new_callable=AsyncMock,
            return_value=([(host, "Parliamone.")], None),
        ),
        patch(f"{PRODUCER_MODULE}._prepare_music_handoff", new_callable=AsyncMock, side_effect=_prepare),
        patch(f"{PRODUCER_MODULE}.synthesize", new_callable=AsyncMock, side_effect=_write_voice),
        patch(
            f"{PRODUCER_MODULE}.synthesize_dialogue",
            new_callable=AsyncMock,
            side_effect=_fail_dialogue,
        ),
        patch(f"{PRODUCER_MODULE}.crossfade_voice_over_tail", side_effect=_late_crossfade),
        patch(f"{PRODUCER_MODULE}.fetch_home_context", new_callable=AsyncMock),
    ):
        producer_task = asyncio.create_task(run_producer(queue, state, config))
        try:
            await asyncio.wait_for(dialogue_failed.wait(), timeout=2.0)
            await asyncio.sleep(0.02)
            release_worker.set()
            deadline = asyncio.get_running_loop().time() + 2.0
            while (
                not preparation_tasks
                or not all(task.done() for task in preparation_tasks)
                or prepared.split.head_path.exists()
                or prepared.split.tail_path.exists()
                or list(tmp_path.glob("banter_trans_*.mp3"))
            ):
                if asyncio.get_running_loop().time() > deadline:
                    raise AssertionError("banter render group did not release owned artifacts")
                await asyncio.sleep(0.01)
        finally:
            release_worker.set()
            producer_task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await producer_task

    assert preparation_tasks
    assert all(task.done() for task in preparation_tasks)
    assert not prepared.split.head_path.exists()
    assert not prepared.split.tail_path.exists()
    assert list(tmp_path.glob("trans_*.mp3")) == []
    assert list(tmp_path.glob("banter_trans_*.mp3")) == []


@pytest.mark.asyncio
async def test_banter_concat_sibling_failure_drains_late_worker_and_outputs(tmp_path):
    """One failed concat cannot race cleanup with its uncancellable sibling."""

    state = _make_state()
    config = _make_config()
    config.tmp_dir = tmp_path
    config.cache_dir = tmp_path
    config.pacing.lookahead_segments = 2
    queue: asyncio.Queue[Segment] = asyncio.Queue(maxsize=8)
    prepared = _unit_prepared_handoff(tmp_path)
    queue.put_nowait(prepared.music_segment)
    host = config.hosts[0]
    late_worker_started = threading.Event()
    release_late_worker = threading.Event()
    concat_failed = threading.Event()

    async def _write_voice(_text, _voice, output_path, **_kwargs):
        output_path.write_bytes(b"voice")

    async def _write_dialogue(*_args, **_kwargs):
        output = tmp_path / "dialogue.mp3"
        output.write_bytes(b"dialogue")
        return output

    async def _crossfade(_voice, _config, output_path, _handoff, **_kwargs):
        output_path.write_bytes(b"crossfade")
        return output_path

    def _racing_concat(_inputs, output_path, *_args, **_kwargs):
        if output_path.name.startswith("banter_dry_"):
            late_worker_started.set()
            assert release_late_worker.wait(timeout=2.0)
            output_path.write_bytes(b"late-fallback")
            return output_path
        assert late_worker_started.wait(timeout=2.0)
        concat_failed.set()
        raise RuntimeError("primary concat failed")

    with (
        patch(f"{SCRIPTWRITER_MODULE}.has_script_llm", return_value=True),
        patch(f"{PRODUCER_MODULE}.next_segment_type", return_value=SegmentType.BANTER),
        patch(
            f"{SCRIPTWRITER_MODULE}.write_transition",
            new_callable=AsyncMock,
            return_value=(host, "Allora.", None),
        ),
        patch(
            f"{SCRIPTWRITER_MODULE}.write_banter",
            new_callable=AsyncMock,
            return_value=([(host, "Parliamone.")], None),
        ),
        patch(
            f"{PRODUCER_MODULE}._prepare_music_handoff",
            new_callable=AsyncMock,
            return_value=prepared,
        ),
        patch(f"{PRODUCER_MODULE}.synthesize", new_callable=AsyncMock, side_effect=_write_voice),
        patch(
            f"{PRODUCER_MODULE}.synthesize_dialogue",
            new_callable=AsyncMock,
            side_effect=_write_dialogue,
        ),
        patch(f"{PRODUCER_MODULE}._try_crossfade", new_callable=AsyncMock, side_effect=_crossfade),
        patch(f"{PRODUCER_MODULE}.concat_files", side_effect=_racing_concat),
        patch(f"{PRODUCER_MODULE}.fetch_home_context", new_callable=AsyncMock),
    ):
        producer_task = asyncio.create_task(run_producer(queue, state, config))
        try:
            deadline = asyncio.get_running_loop().time() + 2.0
            while not concat_failed.is_set():
                if asyncio.get_running_loop().time() > deadline:
                    raise AssertionError("primary concat did not fail")
                await asyncio.sleep(0.01)
            state.session_stopped = True
            await asyncio.sleep(0.02)
            release_late_worker.set()
            deadline = asyncio.get_running_loop().time() + 2.0
            while (
                prepared.split.head_path.exists()
                or prepared.split.tail_path.exists()
                or list(tmp_path.glob("banter_full_*.mp3"))
                or list(tmp_path.glob("banter_dry_*.mp3"))
            ):
                if asyncio.get_running_loop().time() > deadline:
                    raise AssertionError("banter concat group did not release owned outputs")
                await asyncio.sleep(0.01)
        finally:
            release_late_worker.set()
            producer_task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await producer_task

    assert not prepared.split.head_path.exists()
    assert not prepared.split.tail_path.exists()
    assert list(tmp_path.glob("banter_full_*.mp3")) == []
    assert list(tmp_path.glob("banter_dry_*.mp3")) == []
    assert list(tmp_path.glob("banter_trans_*.mp3")) == []
    assert list(tmp_path.glob("trans_*.mp3")) == []
    assert not (tmp_path / "dialogue.mp3").exists()


@pytest.mark.asyncio
async def test_banter_post_concat_cancellation_discards_attempt_before_admission(tmp_path):
    """Cancellation after handoff assignment releases both renders and split."""

    state = _make_state()
    config = _make_config()
    config.tmp_dir = tmp_path
    config.cache_dir = tmp_path
    config.pacing.lookahead_segments = 2
    queue: asyncio.Queue[Segment] = asyncio.Queue(maxsize=8)
    prepared = _unit_prepared_handoff(tmp_path)
    queue.put_nowait(prepared.music_segment)
    host = config.hosts[0]
    paired_bed_started = asyncio.Event()

    async def _write_voice(_text, _voice, output_path, **_kwargs):
        output_path.write_bytes(b"voice")

    async def _write_dialogue(*_args, **_kwargs):
        output = tmp_path / "dialogue.mp3"
        output.write_bytes(b"dialogue")
        return output

    async def _crossfade(_voice, _config, output_path, _handoff, **_kwargs):
        output_path.write_bytes(b"crossfade")
        return output_path

    def _concat(_inputs, output_path, *_args, **_kwargs):
        output_path.write_bytes(b"concat")
        return output_path

    async def _block_after_concat(*args, **kwargs):
        paired_bed_started.set()
        await asyncio.Event().wait()

    with (
        patch(f"{SCRIPTWRITER_MODULE}.has_script_llm", return_value=True),
        patch(f"{PRODUCER_MODULE}.next_segment_type", return_value=SegmentType.BANTER),
        patch(
            f"{SCRIPTWRITER_MODULE}.write_transition",
            new_callable=AsyncMock,
            return_value=(host, "Allora.", None),
        ),
        patch(
            f"{SCRIPTWRITER_MODULE}.write_banter",
            new_callable=AsyncMock,
            return_value=([(host, "Parliamone.")], None),
        ),
        patch(
            f"{PRODUCER_MODULE}._prepare_music_handoff",
            new_callable=AsyncMock,
            return_value=prepared,
        ),
        patch(f"{PRODUCER_MODULE}.synthesize", new_callable=AsyncMock, side_effect=_write_voice),
        patch(
            f"{PRODUCER_MODULE}.synthesize_dialogue",
            new_callable=AsyncMock,
            side_effect=_write_dialogue,
        ),
        patch(f"{PRODUCER_MODULE}._try_crossfade", new_callable=AsyncMock, side_effect=_crossfade),
        patch(f"{PRODUCER_MODULE}.concat_files", side_effect=_concat),
        patch(
            f"{PRODUCER_MODULE}._apply_paired_talk_beds",
            new_callable=AsyncMock,
            side_effect=_block_after_concat,
        ),
        patch(f"{PRODUCER_MODULE}.fetch_home_context", new_callable=AsyncMock),
    ):
        producer_task = asyncio.create_task(run_producer(queue, state, config))
        await asyncio.wait_for(paired_bed_started.wait(), timeout=2.0)
        producer_task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await producer_task

    assert not prepared.split.head_path.exists()
    assert not prepared.split.tail_path.exists()
    assert list(tmp_path.glob("banter_full_*.mp3")) == []
    assert list(tmp_path.glob("banter_dry_*.mp3")) == []
    assert list(tmp_path.glob("banter_trans_*.mp3")) == []
    assert list(tmp_path.glob("trans_*.mp3")) == []
    assert not (tmp_path / "dialogue.mp3").exists()


@pytest.mark.asyncio
async def test_handoff_commit_transfers_before_fallback_cleanup_failure(tmp_path):
    """Post-commit cleanup failure is contained and preserves queue ownership."""

    state = _make_state()
    config = _make_config()
    config.tmp_dir = tmp_path
    config.cache_dir = tmp_path
    config.pacing.lookahead_segments = 2
    queue: asyncio.Queue[Segment] = asyncio.Queue(maxsize=8)
    prepared = _unit_prepared_handoff(tmp_path)
    queue.put_nowait(prepared.music_segment)
    host = config.hosts[0]
    real_unlink = Path.unlink

    async def _write_voice(_text, _voice, output_path, **_kwargs):
        output_path.write_bytes(b"voice")

    async def _write_dialogue(*_args, **_kwargs):
        output = tmp_path / "dialogue.mp3"
        output.write_bytes(b"dialogue")
        return output

    async def _crossfade(_voice, _config, output_path, handoff, **_kwargs):
        output_path.write_bytes(b"crossfade")
        handoff.split.tail_path.unlink(missing_ok=True)
        return output_path

    def _concat(_inputs, output_path, *_args, **_kwargs):
        output_path.write_bytes(b"concat")
        return output_path

    async def _keep_dry_pair(primary, fallback, *_args, **_kwargs):
        return primary, fallback

    def _fail_fallback_unlink(path: Path, *args, **kwargs):
        if path.name.startswith("banter_dry_"):
            raise OSError("fallback cleanup failed")
        return real_unlink(path, *args, **kwargs)

    with (
        patch(f"{SCRIPTWRITER_MODULE}.has_script_llm", return_value=True),
        patch(f"{PRODUCER_MODULE}.next_segment_type", return_value=SegmentType.BANTER),
        patch(
            f"{SCRIPTWRITER_MODULE}.write_transition",
            new_callable=AsyncMock,
            return_value=(host, "Allora.", None),
        ),
        patch(
            f"{SCRIPTWRITER_MODULE}.write_banter",
            new_callable=AsyncMock,
            return_value=([(host, "Parliamone.")], None),
        ),
        patch(
            f"{PRODUCER_MODULE}._prepare_music_handoff",
            new_callable=AsyncMock,
            return_value=prepared,
        ),
        patch(f"{PRODUCER_MODULE}.synthesize", new_callable=AsyncMock, side_effect=_write_voice),
        patch(
            f"{PRODUCER_MODULE}.synthesize_dialogue",
            new_callable=AsyncMock,
            side_effect=_write_dialogue,
        ),
        patch(f"{PRODUCER_MODULE}._try_crossfade", new_callable=AsyncMock, side_effect=_crossfade),
        patch(f"{PRODUCER_MODULE}.concat_files", side_effect=_concat),
        patch(
            f"{PRODUCER_MODULE}._apply_paired_talk_beds",
            new_callable=AsyncMock,
            side_effect=_keep_dry_pair,
        ),
        patch(f"{PRODUCER_MODULE}._apply_egress", new_callable=AsyncMock, side_effect=lambda segment, _: segment),
        patch(f"{PRODUCER_MODULE}._probe_segment_duration", return_value=4.0),
        patch(f"{PRODUCER_MODULE}.fetch_home_context", new_callable=AsyncMock),
        patch.object(Path, "unlink", _fail_fallback_unlink),
    ):
        producer_task = asyncio.create_task(run_producer(queue, state, config))
        try:
            deadline = asyncio.get_running_loop().time() + 2.0
            while queue.qsize() < 2 or not state.handoff_reservations:
                if asyncio.get_running_loop().time() > deadline:
                    raise AssertionError("handoff did not commit")
                await asyncio.sleep(0.01)
        finally:
            producer_task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await producer_task

    queued = list(queue._queue)
    assert len(queued) == 2
    assert queued[0] is prepared.music_segment
    assert queued[0].path == prepared.split.head_path
    assert queued[0].path.exists()
    assert queued[1].type == SegmentType.BANTER
    assert queued[1].path.exists()
    assert state.handoff_reservations
    for fallback in tmp_path.glob("banter_dry_*.mp3"):
        real_unlink(fallback, missing_ok=True)


@pytest.mark.asyncio
async def test_ad_phase_one_sibling_failure_drains_preparation_and_render_artifacts(tmp_path):
    """A failed script sibling releases a completed intro, bumper, and handoff."""

    state = _make_state()
    config = _make_config()
    config.tmp_dir = tmp_path
    config.cache_dir = tmp_path
    config.pacing.lookahead_segments = 2
    config.pacing.ad_spots_per_break = 1
    queue: asyncio.Queue[Segment] = asyncio.Queue(maxsize=8)
    prepared = _unit_prepared_handoff(tmp_path)
    queue.put_nowait(prepared.music_segment)
    host = config.hosts[0]
    promo_done = asyncio.Event()
    script_failed = asyncio.Event()
    bumper_started = threading.Event()
    preparation_tasks: list[asyncio.Task] = []

    async def _prepare(*_args, **_kwargs):
        preparation_tasks.append(asyncio.current_task())
        return prepared

    async def _write_voice(text, _voice, output_path, **_kwargs):
        output_path.write_bytes(b"voice")
        # The promo compliance tag is the only intro synthesize call sped up to
        # +40%; the exact spoken text is mode-dependent (_select_ad_promo_tag).
        if _kwargs.get("rate") == "+40%":
            promo_done.set()

    async def _crossfade(_voice, _config, output_path, _handoff, **_kwargs):
        output_path.write_bytes(b"crossfade")
        return output_path

    async def _fail_script(*_args, **_kwargs):
        await promo_done.wait()
        state.session_stopped = True
        script_failed.set()
        raise RuntimeError("ad script sibling failed")

    def _write_bumper(output_path, *_args, **_kwargs):
        bumper_started.set()
        output_path.write_bytes(b"bumper")
        return output_path

    imaging = MagicMock()
    imaging.pick_ad_bumper.side_effect = _write_bumper
    imaging.ad_sfx_dir.return_value = None
    imaging.ad_beds_dir.return_value = None

    with (
        patch(f"{PRODUCER_MODULE}.next_segment_type", return_value=SegmentType.AD),
        patch(
            f"{SCRIPTWRITER_MODULE}.write_transition",
            new_callable=AsyncMock,
            return_value=(host, "Pubblicita.", None),
        ),
        patch(f"{SCRIPTWRITER_MODULE}.write_ad", new_callable=AsyncMock, side_effect=_fail_script),
        patch(f"{PRODUCER_MODULE}._prepare_music_handoff", new_callable=AsyncMock, side_effect=_prepare),
        patch(f"{PRODUCER_MODULE}.synthesize", new_callable=AsyncMock, side_effect=_write_voice),
        patch(f"{PRODUCER_MODULE}._try_crossfade", new_callable=AsyncMock, side_effect=_crossfade),
        patch(f"{PRODUCER_MODULE}._make_imaging_lib", return_value=imaging),
        patch(
            f"{PRODUCER_MODULE}._producer_error_recovery_segment",
            new_callable=AsyncMock,
            return_value=None,
        ),
        patch(f"{PRODUCER_MODULE}.fetch_home_context", new_callable=AsyncMock),
    ):
        producer_task = asyncio.create_task(run_producer(queue, state, config))
        try:
            await asyncio.wait_for(script_failed.wait(), timeout=2.0)
            deadline = asyncio.get_running_loop().time() + 2.0
            while state.failed_segments == 0:
                if asyncio.get_running_loop().time() > deadline:
                    raise AssertionError("ad render group did not finish failure cleanup")
                await asyncio.sleep(0.01)
        finally:
            producer_task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await producer_task

    assert bumper_started.is_set()
    assert preparation_tasks
    assert all(task.done() for task in preparation_tasks)
    assert not prepared.split.head_path.exists()
    assert not prepared.split.tail_path.exists()
    for pattern in (
        "ad_intro_*.mp3",
        "ad_trans_*.mp3",
        "promo_tag_*.mp3",
        "bumper_in_*.mp3",
        "bumper_mid_*.mp3",
    ):
        assert list(tmp_path.glob(pattern)) == []


@pytest.mark.asyncio
async def test_ad_post_phase_one_cancellation_discards_attempt_before_admission(tmp_path):
    """A completed intro handoff remains privately owned through later phases."""

    state = _make_state()
    config = _make_config()
    config.tmp_dir = tmp_path
    config.cache_dir = tmp_path
    config.pacing.lookahead_segments = 2
    config.pacing.ad_spots_per_break = 1
    queue: asyncio.Queue[Segment] = asyncio.Queue(maxsize=8)
    prepared = _unit_prepared_handoff(tmp_path)
    queue.put_nowait(prepared.music_segment)
    host = config.hosts[0]
    brand = config.ads.brands[0]
    script = AdScript(
        brand=brand.name,
        parts=[AdPart(type="voice", text="Compra subito.")],
        summary="Promo",
        format="classic_pitch",
        sonic=SonicWorld(),
        roles_used=[],
    )
    phase_two_started = threading.Event()
    release_phase_two = threading.Event()
    late_ad_path = tmp_path / "late_phase_two_ad.mp3"

    async def _write_voice(_text, _voice, output_path, **_kwargs):
        output_path.write_bytes(b"voice")

    async def _crossfade(_voice, _config, output_path, _handoff, **_kwargs):
        output_path.write_bytes(b"crossfade")
        return output_path

    def _write_bumper(output_path, *_args, **_kwargs):
        output_path.write_bytes(b"bumper")
        return output_path

    async def _block_phase_two(*_args, **_kwargs):
        def _late_publish() -> Path:
            phase_two_started.set()
            assert release_phase_two.wait(timeout=2.0)
            late_ad_path.write_bytes(b"late-ad")
            return late_ad_path

        return await asyncio.get_running_loop().run_in_executor(None, _late_publish)

    imaging = MagicMock()
    imaging.pick_ad_bumper.side_effect = _write_bumper
    imaging.ad_sfx_dir.return_value = None
    imaging.ad_beds_dir.return_value = None

    with (
        patch(f"{PRODUCER_MODULE}.next_segment_type", return_value=SegmentType.AD),
        patch(f"{PRODUCER_MODULE}._pick_brand", return_value=brand),
        patch(f"{PRODUCER_MODULE}._select_ad_creative", return_value=("classic_pitch", SonicWorld(), [])),
        patch(f"{PRODUCER_MODULE}._cast_voices", return_value={}),
        patch(
            f"{SCRIPTWRITER_MODULE}.write_transition",
            new_callable=AsyncMock,
            return_value=(host, "Pubblicita.", None),
        ),
        patch(f"{SCRIPTWRITER_MODULE}.write_ad", new_callable=AsyncMock, return_value=script),
        patch(
            f"{PRODUCER_MODULE}._prepare_music_handoff",
            new_callable=AsyncMock,
            return_value=prepared,
        ),
        patch(f"{PRODUCER_MODULE}.synthesize", new_callable=AsyncMock, side_effect=_write_voice),
        patch(f"{PRODUCER_MODULE}._try_crossfade", new_callable=AsyncMock, side_effect=_crossfade),
        patch(f"{PRODUCER_MODULE}._make_imaging_lib", return_value=imaging),
        patch(
            f"{PRODUCER_MODULE}.synthesize_ad",
            new_callable=AsyncMock,
            side_effect=_block_phase_two,
        ),
        patch(f"{PRODUCER_MODULE}.fetch_home_context", new_callable=AsyncMock),
    ):
        producer_task = asyncio.create_task(run_producer(queue, state, config))
        try:
            deadline = asyncio.get_running_loop().time() + 2.0
            while not phase_two_started.is_set():
                if asyncio.get_running_loop().time() > deadline:
                    raise AssertionError("phase-two worker did not start")
                await asyncio.sleep(0.01)
            producer_task.cancel()
            await asyncio.sleep(0.02)
            assert not producer_task.done()
            release_phase_two.set()
            with pytest.raises(asyncio.CancelledError):
                await producer_task
        finally:
            release_phase_two.set()

    assert not prepared.split.head_path.exists()
    assert not prepared.split.tail_path.exists()
    assert not late_ad_path.exists()
    for pattern in (
        "ad_intro_*.mp3",
        "ad_trans_*.mp3",
        "promo_tag_*.mp3",
        "bumper_in_*.mp3",
        "bumper_mid_*.mp3",
    ):
        assert list(tmp_path.glob(pattern)) == []


@pytest.mark.asyncio
async def test_ad_phase_two_failure_drains_late_tts_sibling_result(tmp_path):
    """One failed spot drains and deletes a late successful spot render."""

    state = _make_state()
    config = _make_config()
    config.tmp_dir = tmp_path
    config.cache_dir = tmp_path
    config.pacing.ad_spots_per_break = 2
    queue: asyncio.Queue[Segment] = asyncio.Queue(maxsize=8)
    host = config.hosts[0]
    brand = config.ads.brands[0]
    scripts = [
        AdScript(
            brand=brand.name,
            parts=[AdPart(type="voice", text=f"Spot {index}.")],
            summary=f"spot-{index}",
            format="classic_pitch",
            sonic=SonicWorld(),
            roles_used=[],
        )
        for index in range(2)
    ]
    late_started = threading.Event()
    release_late = threading.Event()
    phase_two_failed = asyncio.Event()
    late_output = tmp_path / "late_ad_spot.mp3"

    async def _write_voice(_text, _voice, output_path, **_kwargs):
        output_path.write_bytes(b"voice")

    async def _same_intro_path(voice_path, *_args, **_kwargs):
        return voice_path

    def _write_bumper(output_path, *_args, **_kwargs):
        output_path.write_bytes(b"bumper")
        return output_path

    async def _write_script(*_args, spot_index, **_kwargs):
        return scripts[spot_index]

    async def _render_spot(script, *_args, **_kwargs):
        if script.summary == "spot-1":

            def _late_publish() -> Path:
                late_started.set()
                assert release_late.wait(timeout=2.0)
                late_output.write_bytes(b"late-spot")
                return late_output

            return await asyncio.get_running_loop().run_in_executor(None, _late_publish)
        deadline = asyncio.get_running_loop().time() + 2.0
        while not late_started.is_set():
            if asyncio.get_running_loop().time() > deadline:
                raise AssertionError("late ad spot did not start")
            await asyncio.sleep(0.01)
        state.session_stopped = True
        phase_two_failed.set()
        raise RuntimeError("first spot failed")

    imaging = MagicMock()
    imaging.pick_ad_bumper.side_effect = _write_bumper
    imaging.ad_sfx_dir.return_value = None
    imaging.ad_beds_dir.return_value = None

    with (
        patch(f"{PRODUCER_MODULE}.next_segment_type", return_value=SegmentType.AD),
        patch(f"{PRODUCER_MODULE}._pick_brand", return_value=brand),
        patch(f"{PRODUCER_MODULE}._select_ad_creative", return_value=("classic_pitch", SonicWorld(), [])),
        patch(f"{PRODUCER_MODULE}._cast_voices", return_value={}),
        patch(f"{PRODUCER_MODULE}.random.random", return_value=1.0),
        patch(
            f"{SCRIPTWRITER_MODULE}.write_transition",
            new_callable=AsyncMock,
            return_value=(host, "Pubblicita.", None),
        ),
        patch(f"{SCRIPTWRITER_MODULE}.write_ad", new_callable=AsyncMock, side_effect=_write_script),
        patch(f"{PRODUCER_MODULE}._prepare_music_handoff", new_callable=AsyncMock, return_value=None),
        patch(f"{PRODUCER_MODULE}.synthesize", new_callable=AsyncMock, side_effect=_write_voice),
        patch(f"{PRODUCER_MODULE}._try_crossfade", new_callable=AsyncMock, side_effect=_same_intro_path),
        patch(f"{PRODUCER_MODULE}._make_imaging_lib", return_value=imaging),
        patch(f"{PRODUCER_MODULE}.synthesize_ad", new_callable=AsyncMock, side_effect=_render_spot),
        patch(
            f"{PRODUCER_MODULE}._producer_error_recovery_segment",
            new_callable=AsyncMock,
            return_value=None,
        ),
        patch(f"{PRODUCER_MODULE}.fetch_home_context", new_callable=AsyncMock),
    ):
        producer_task = asyncio.create_task(run_producer(queue, state, config))
        try:
            await asyncio.wait_for(phase_two_failed.wait(), timeout=2.0)
            await asyncio.sleep(0.02)
            assert state.failed_segments == 0
            release_late.set()
            deadline = asyncio.get_running_loop().time() + 2.0
            while state.failed_segments == 0:
                if asyncio.get_running_loop().time() > deadline:
                    raise AssertionError("phase-two cleanup did not finish")
                await asyncio.sleep(0.01)
        finally:
            release_late.set()
            producer_task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await producer_task

    assert not late_output.exists()
    for pattern in (
        "ad_intro_*.mp3",
        "ad_trans_*.mp3",
        "promo_tag_*.mp3",
        "bumper_in_*.mp3",
    ):
        assert list(tmp_path.glob(pattern)) == []


@pytest.mark.asyncio
async def test_ad_bumper_failure_drains_late_sibling_before_outer_cleanup(tmp_path):
    """A failed bumper waits for a late sibling before known paths are removed."""

    state = _make_state()
    config = _make_config()
    config.tmp_dir = tmp_path
    config.cache_dir = tmp_path
    config.pacing.ad_spots_per_break = 2
    queue: asyncio.Queue[Segment] = asyncio.Queue(maxsize=8)
    host = config.hosts[0]
    brand = config.ads.brands[0]
    script = AdScript(
        brand=brand.name,
        parts=[AdPart(type="voice", text="Compra subito.")],
        summary="Promo",
        format="classic_pitch",
        sonic=SonicWorld(),
        roles_used=[],
    )
    late_worker_started = threading.Event()
    release_late_worker = threading.Event()
    bumper_failed = threading.Event()

    async def _write_voice(_text, _voice, output_path, **_kwargs):
        output_path.write_bytes(b"voice")

    async def _same_intro_path(voice_path, *_args, **_kwargs):
        return voice_path

    def _racing_bumper(output_path, *_args, **_kwargs):
        if output_path.name.startswith("bumper_mid_"):
            late_worker_started.set()
            assert release_late_worker.wait(timeout=2.0)
            output_path.write_bytes(b"late-bumper")
            return output_path
        assert late_worker_started.wait(timeout=2.0)
        bumper_failed.set()
        raise RuntimeError("opening bumper failed")

    imaging = MagicMock()
    imaging.pick_ad_bumper.side_effect = _racing_bumper
    imaging.ad_sfx_dir.return_value = None
    imaging.ad_beds_dir.return_value = None

    with (
        patch(f"{PRODUCER_MODULE}.next_segment_type", return_value=SegmentType.AD),
        patch(f"{PRODUCER_MODULE}._pick_brand", return_value=brand),
        patch(f"{PRODUCER_MODULE}._select_ad_creative", return_value=("classic_pitch", SonicWorld(), [])),
        patch(f"{PRODUCER_MODULE}._cast_voices", return_value={}),
        patch(f"{PRODUCER_MODULE}.random.random", return_value=0.0),
        patch(
            f"{SCRIPTWRITER_MODULE}.write_transition",
            new_callable=AsyncMock,
            return_value=(host, "Pubblicita.", None),
        ),
        patch(f"{SCRIPTWRITER_MODULE}.write_ad", new_callable=AsyncMock, return_value=script),
        patch(f"{PRODUCER_MODULE}._prepare_music_handoff", new_callable=AsyncMock, return_value=None),
        patch(f"{PRODUCER_MODULE}.synthesize", new_callable=AsyncMock, side_effect=_write_voice),
        patch(f"{PRODUCER_MODULE}._try_crossfade", new_callable=AsyncMock, side_effect=_same_intro_path),
        patch(f"{PRODUCER_MODULE}._make_imaging_lib", return_value=imaging),
        patch(
            f"{PRODUCER_MODULE}._producer_error_recovery_segment",
            new_callable=AsyncMock,
            return_value=None,
        ),
        patch(f"{PRODUCER_MODULE}.fetch_home_context", new_callable=AsyncMock),
    ):
        producer_task = asyncio.create_task(run_producer(queue, state, config))
        try:
            deadline = asyncio.get_running_loop().time() + 2.0
            while not bumper_failed.is_set():
                if asyncio.get_running_loop().time() > deadline:
                    raise AssertionError("opening bumper did not fail")
                await asyncio.sleep(0.01)
            state.session_stopped = True
            await asyncio.sleep(0.02)
            release_late_worker.set()
            deadline = asyncio.get_running_loop().time() + 2.0
            while state.failed_segments == 0:
                if asyncio.get_running_loop().time() > deadline:
                    raise AssertionError("ad bumper group did not finish failure cleanup")
                await asyncio.sleep(0.01)
        finally:
            release_late_worker.set()
            producer_task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await producer_task

    for pattern in (
        "ad_intro_*.mp3",
        "ad_trans_*.mp3",
        "promo_tag_*.mp3",
        "bumper_in_*.mp3",
        "bumper_mid_*.mp3",
    ):
        assert list(tmp_path.glob(pattern)) == []


@pytest.mark.asyncio
async def test_ad_phase_four_failure_drains_late_closing_bumper(tmp_path):
    """Outro failure cannot return while its closing-bumper thread can publish."""

    state = _make_state()
    config = _make_config()
    config.tmp_dir = tmp_path
    config.cache_dir = tmp_path
    config.pacing.lookahead_segments = 2
    config.pacing.ad_spots_per_break = 1
    queue: asyncio.Queue[Segment] = asyncio.Queue(maxsize=8)
    prepared = _unit_prepared_handoff(tmp_path)
    queue.put_nowait(prepared.music_segment)
    host = config.hosts[0]
    brand = config.ads.brands[0]
    script = AdScript(
        brand=brand.name,
        parts=[AdPart(type="voice", text="Compra subito.")],
        summary="Promo",
        format="classic_pitch",
        sonic=SonicWorld(),
        roles_used=[],
    )
    ad_spot = tmp_path / "ad_spot.mp3"
    closing_started = threading.Event()
    release_closing = threading.Event()
    outro_failed = asyncio.Event()

    async def _write_voice(_text, _voice, output_path, **_kwargs):
        if output_path.name.startswith("ad_outro_"):
            deadline = asyncio.get_running_loop().time() + 2.0
            while not closing_started.is_set():
                if asyncio.get_running_loop().time() > deadline:
                    raise AssertionError("closing bumper did not start")
                await asyncio.sleep(0.01)
            state.session_stopped = True
            outro_failed.set()
            raise RuntimeError("outro failed")
        output_path.write_bytes(b"voice")

    async def _crossfade(_voice, _config, output_path, _handoff, **_kwargs):
        output_path.write_bytes(b"crossfade")
        return output_path

    async def _write_ad(*_args, **_kwargs):
        ad_spot.write_bytes(b"spot")
        return ad_spot

    def _write_bumper(output_path, *_args, **_kwargs):
        if output_path.name.startswith("bumper_out_"):
            closing_started.set()
            assert release_closing.wait(timeout=2.0)
            output_path.write_bytes(b"late-closing")
            return output_path
        output_path.write_bytes(b"bumper")
        return output_path

    imaging = MagicMock()
    imaging.pick_ad_bumper.side_effect = _write_bumper
    imaging.ad_sfx_dir.return_value = None
    imaging.ad_beds_dir.return_value = None

    with (
        patch(f"{PRODUCER_MODULE}.next_segment_type", return_value=SegmentType.AD),
        patch(f"{PRODUCER_MODULE}._pick_brand", return_value=brand),
        patch(f"{PRODUCER_MODULE}._select_ad_creative", return_value=("classic_pitch", SonicWorld(), [])),
        patch(f"{PRODUCER_MODULE}._cast_voices", return_value={}),
        patch(
            f"{SCRIPTWRITER_MODULE}.write_transition",
            new_callable=AsyncMock,
            return_value=(host, "Pubblicita.", None),
        ),
        patch(f"{SCRIPTWRITER_MODULE}.write_ad", new_callable=AsyncMock, return_value=script),
        patch(
            f"{PRODUCER_MODULE}._prepare_music_handoff",
            new_callable=AsyncMock,
            return_value=prepared,
        ),
        patch(f"{PRODUCER_MODULE}.synthesize", new_callable=AsyncMock, side_effect=_write_voice),
        patch(f"{PRODUCER_MODULE}._try_crossfade", new_callable=AsyncMock, side_effect=_crossfade),
        patch(f"{PRODUCER_MODULE}.synthesize_ad", new_callable=AsyncMock, side_effect=_write_ad),
        patch(f"{PRODUCER_MODULE}._make_imaging_lib", return_value=imaging),
        patch(
            f"{PRODUCER_MODULE}._producer_error_recovery_segment",
            new_callable=AsyncMock,
            return_value=None,
        ),
        patch(f"{PRODUCER_MODULE}.fetch_home_context", new_callable=AsyncMock),
    ):
        producer_task = asyncio.create_task(run_producer(queue, state, config))
        try:
            await asyncio.wait_for(outro_failed.wait(), timeout=2.0)
            await asyncio.sleep(0.02)
            release_closing.set()
            deadline = asyncio.get_running_loop().time() + 2.0
            while state.failed_segments == 0:
                if asyncio.get_running_loop().time() > deadline:
                    raise AssertionError("phase-four cleanup did not finish")
                await asyncio.sleep(0.01)
        finally:
            release_closing.set()
            producer_task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await producer_task

    assert not prepared.split.head_path.exists()
    assert not prepared.split.tail_path.exists()
    assert not ad_spot.exists()
    for pattern in (
        "ad_intro_*.mp3",
        "ad_trans_*.mp3",
        "promo_tag_*.mp3",
        "bumper_in_*.mp3",
        "bumper_out_*.mp3",
        "ad_outro_*.mp3",
    ):
        assert list(tmp_path.glob(pattern)) == []


@pytest.mark.asyncio
async def test_ad_phase_five_failure_drains_late_dry_concat(tmp_path):
    """Primary concat failure drains the late dry worker before attempt cleanup."""

    state = _make_state()
    config = _make_config()
    config.tmp_dir = tmp_path
    config.cache_dir = tmp_path
    config.pacing.lookahead_segments = 2
    config.pacing.ad_spots_per_break = 1
    queue: asyncio.Queue[Segment] = asyncio.Queue(maxsize=8)
    prepared = _unit_prepared_handoff(tmp_path)
    queue.put_nowait(prepared.music_segment)
    host = config.hosts[0]
    brand = config.ads.brands[0]
    script = AdScript(
        brand=brand.name,
        parts=[AdPart(type="voice", text="Compra subito.")],
        summary="Promo",
        format="classic_pitch",
        sonic=SonicWorld(),
        roles_used=[],
    )
    ad_spot = tmp_path / "ad_spot.mp3"
    late_worker_started = threading.Event()
    release_late_worker = threading.Event()
    concat_failed = threading.Event()

    async def _write_voice(_text, _voice, output_path, **_kwargs):
        output_path.write_bytes(b"voice")

    async def _crossfade(_voice, _config, output_path, _handoff, **_kwargs):
        output_path.write_bytes(b"crossfade")
        return output_path

    async def _write_ad(*_args, **_kwargs):
        ad_spot.write_bytes(b"spot")
        return ad_spot

    def _write_bumper(output_path, *_args, **_kwargs):
        output_path.write_bytes(b"bumper")
        return output_path

    def _racing_concat(_inputs, output_path, *_args, **_kwargs):
        if output_path.name.startswith("adbreak_dry_"):
            late_worker_started.set()
            assert release_late_worker.wait(timeout=2.0)
            output_path.write_bytes(b"late-dry")
            return output_path
        assert late_worker_started.wait(timeout=2.0)
        state.session_stopped = True
        concat_failed.set()
        raise RuntimeError("tail concat failed")

    imaging = MagicMock()
    imaging.pick_ad_bumper.side_effect = _write_bumper
    imaging.ad_sfx_dir.return_value = None
    imaging.ad_beds_dir.return_value = None

    with (
        patch(f"{PRODUCER_MODULE}.next_segment_type", return_value=SegmentType.AD),
        patch(f"{PRODUCER_MODULE}._pick_brand", return_value=brand),
        patch(f"{PRODUCER_MODULE}._select_ad_creative", return_value=("classic_pitch", SonicWorld(), [])),
        patch(f"{PRODUCER_MODULE}._cast_voices", return_value={}),
        patch(
            f"{SCRIPTWRITER_MODULE}.write_transition",
            new_callable=AsyncMock,
            return_value=(host, "Pubblicita.", None),
        ),
        patch(f"{SCRIPTWRITER_MODULE}.write_ad", new_callable=AsyncMock, return_value=script),
        patch(
            f"{PRODUCER_MODULE}._prepare_music_handoff",
            new_callable=AsyncMock,
            return_value=prepared,
        ),
        patch(f"{PRODUCER_MODULE}.synthesize", new_callable=AsyncMock, side_effect=_write_voice),
        patch(f"{PRODUCER_MODULE}._try_crossfade", new_callable=AsyncMock, side_effect=_crossfade),
        patch(f"{PRODUCER_MODULE}.synthesize_ad", new_callable=AsyncMock, side_effect=_write_ad),
        patch(f"{PRODUCER_MODULE}._make_imaging_lib", return_value=imaging),
        patch(f"{PRODUCER_MODULE}.concat_files", side_effect=_racing_concat),
        patch(
            f"{PRODUCER_MODULE}._producer_error_recovery_segment",
            new_callable=AsyncMock,
            return_value=None,
        ),
        patch(f"{PRODUCER_MODULE}.fetch_home_context", new_callable=AsyncMock),
    ):
        producer_task = asyncio.create_task(run_producer(queue, state, config))
        try:
            deadline = asyncio.get_running_loop().time() + 2.0
            while not concat_failed.is_set():
                if asyncio.get_running_loop().time() > deadline:
                    raise AssertionError("phase-five primary concat did not fail")
                await asyncio.sleep(0.01)
            await asyncio.sleep(0.02)
            release_late_worker.set()
            deadline = asyncio.get_running_loop().time() + 2.0
            while state.failed_segments == 0:
                if asyncio.get_running_loop().time() > deadline:
                    raise AssertionError("phase-five cleanup did not finish")
                await asyncio.sleep(0.01)
        finally:
            release_late_worker.set()
            producer_task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await producer_task

    assert not prepared.split.head_path.exists()
    assert not prepared.split.tail_path.exists()
    assert not ad_spot.exists()
    for pattern in (
        "ad_intro_*.mp3",
        "ad_trans_*.mp3",
        "promo_tag_*.mp3",
        "bumper_in_*.mp3",
        "bumper_out_*.mp3",
        "ad_outro_*.mp3",
        "adbreak_*.mp3",
        "adbreak_dry_*.mp3",
    ):
        assert list(tmp_path.glob(pattern)) == []


# ---------------------------------------------------------------------------
# _adjacent_music_source — the stale-bleed eligibility rule
# ---------------------------------------------------------------------------


def test_adjacent_music_source_returns_song_when_prev_is_music(tmp_path):
    from mammamiradio.scheduling import producer
    from mammamiradio.scheduling.producer import _adjacent_music_source

    song = tmp_path / "song.mp3"
    song.write_bytes(b"music")
    state = StationState()
    state.last_music_file = song
    state.last_enqueued_type = SegmentType.MUSIC
    producer._last_music_file = None
    try:
        assert _adjacent_music_source(state) == song
    finally:
        producer._last_music_file = None


@pytest.mark.parametrize(
    ("sidecar", "expected"),
    [
        (("Ordinary", "Alex Warren"), None),
        (None, None),
        (("Safe Song", "Safe Artist"), "song"),
        # An untagged local file legitimately has no artist, so a missing artist
        # alone is a real identity and does NOT disqualify the bed — refusing on
        # that alone made every banter and ad air dry, permanently, for an
        # operator with an untagged library and one banned song.
        #
        # This path stays stricter than `norm_cache._is_blocklisted` in exactly
        # one case: an artist-less sidecar whose TITLE collides with a ban is
        # plausibly the banned recording with a stripped sidecar, and this decides
        # whether audio is reused as a bed UNDER speech. That case refuses; an
        # artist-less title that collides with nothing is allowed. Keep the two
        # gates different on purpose.
        (("Ordinary", ""), None),
        (("Safe Song", ""), "song"),
    ],
    ids=["blocked", "unidentified", "identified-safe", "artist-missing-title-banned", "artist-missing-title-safe"],
)
def test_adjacent_music_source_enforces_active_blocklist_identity(tmp_path, sidecar, expected):
    """Adjacent speech beds fail closed when their durable song identity is unsafe."""
    from mammamiradio.scheduling.producer import _adjacent_music_source

    song = tmp_path / "song.mp3"
    song.write_bytes(b"music")
    if sidecar is not None:
        title, artist = sidecar
        save_track_metadata(song, title=title, artist=artist)

    state = StationState()
    state.last_music_file = song
    state.last_enqueued_type = SegmentType.MUSIC
    state.blocklist = {("alex warren", "ordinary"): {"display": "Alex Warren - Ordinary"}}

    result = _adjacent_music_source(state)

    assert result == (song if expected == "song" else None)


def test_adjacent_music_source_holds_requested_song_until_dedication_archive(tmp_path):
    from mammamiradio.scheduling.producer import _adjacent_music_source

    song = tmp_path / "song.mp3"
    song.write_bytes(b"music")
    save_track_metadata(song, title="Albachiara", artist="Vasco Rossi")
    requested = Track(
        title="Albachiara",
        artist="Vasco Rossi",
        duration_ms=240_000,
        youtube_id="listener-requested-song",
    )
    request = {
        "request_id": "listener-request",
        "type": "song_request",
        "song_found": True,
        "song_pinned": True,
        "song_track_obj": requested,
    }
    state = StationState(
        last_music_file=song,
        last_enqueued_type=SegmentType.MUSIC,
        pending_requests=[request],
    )

    assert _adjacent_music_source(state) is None

    state.archive_listener_request(request, status="sent_to_hosts")
    assert _adjacent_music_source(state) == song


@pytest.mark.parametrize(
    "prev",
    ["AD", "NEWS_FLASH", "BANTER", "STATION_ID", "SWEEPER", "TIME_CHECK", None],
)
def test_adjacent_music_source_none_when_prev_not_music(tmp_path, prev):
    """A song is stale the moment any non-music segment intervenes (or prev is
    unknown). It must never be offered as a bed/crossfade source."""
    from mammamiradio.scheduling import producer
    from mammamiradio.scheduling.producer import _adjacent_music_source

    song = tmp_path / "song.mp3"
    song.write_bytes(b"music")
    state = StationState()
    state.last_music_file = song  # song still on disk, but stale
    state.last_enqueued_type = getattr(SegmentType, prev) if prev else None
    producer._last_music_file = song
    try:
        assert _adjacent_music_source(state) is None
    finally:
        producer._last_music_file = None


# ---------------------------------------------------------------------------
# _synthesize_impossible_moment unit tests
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_synthesize_impossible_moment(tmp_path):
    """_synthesize_impossible_moment synthesizes and returns a path."""
    from mammamiradio.scheduling.producer import _synthesize_impossible_moment

    config = _make_config()
    config.tmp_dir = tmp_path
    state = _make_state()

    with (
        patch(f"{PRODUCER_MODULE}.synthesize", new_callable=AsyncMock, side_effect=lambda *a, **kw: _fake_path()),
        patch(f"{PRODUCER_MODULE}._try_crossfade", new_callable=AsyncMock, return_value=_fake_path()),
    ):
        result = await _synthesize_impossible_moment("Che succede!", config, state)

    assert result == _fake_path()
    assert len(state.last_banter_script) == 1
    assert state.last_banter_script[0]["type"] == "impossible"


@pytest.mark.asyncio
async def test_synthesize_impossible_moment_forwards_reserved_tail(tmp_path):
    """An impossible moment can only receive an already-reserved tail path."""
    from mammamiradio.scheduling.producer import _synthesize_impossible_moment

    config = _make_config()
    config.tmp_dir = tmp_path
    state = _make_state()
    tail = tmp_path / "reserved_tail.mp3"
    tail.write_bytes(b"tail")

    with (
        patch(f"{PRODUCER_MODULE}.synthesize", new_callable=AsyncMock, side_effect=lambda *a, **kw: _fake_path()),
        patch(f"{PRODUCER_MODULE}._try_crossfade", new_callable=AsyncMock, return_value=_fake_path()) as mock_xf,
    ):
        await _synthesize_impossible_moment("Che succede!", config, state, tail)

    # 4th positional arg to _try_crossfade is the reserved tail source.
    assert mock_xf.call_args.args[3] == tail


@pytest.mark.asyncio
async def test_synthesize_impossible_moment_defaults_to_no_music(tmp_path):
    """With no music passed, the crossfade gets None (dry line, no stale bleed)."""
    from mammamiradio.scheduling.producer import _synthesize_impossible_moment

    config = _make_config()
    config.tmp_dir = tmp_path
    state = _make_state()

    with (
        patch(f"{PRODUCER_MODULE}.synthesize", new_callable=AsyncMock, side_effect=lambda *a, **kw: _fake_path()),
        patch(f"{PRODUCER_MODULE}._try_crossfade", new_callable=AsyncMock, return_value=_fake_path()) as mock_xf,
    ):
        await _synthesize_impossible_moment("Che succede!", config, state)

    assert mock_xf.call_args.args[3] is None


# ---------------------------------------------------------------------------
# _pick_brand weight tests
# ---------------------------------------------------------------------------


def test_pick_brand_weights_recurring():
    """_pick_brand weights recurring brands 3x higher."""
    from mammamiradio.hosts.ad_creative import AdBrand, _pick_brand

    brands = [
        AdBrand(name="Recurring", tagline="R", category="tech", recurring=True),
        AdBrand(name="OneShot", tagline="O", category="food", recurring=False),
    ]
    # With many picks, recurring should appear ~3x more often
    picks = [_pick_brand(brands, []).name for _ in range(100)]
    assert picks.count("Recurring") > picks.count("OneShot")


# ---------------------------------------------------------------------------
# _select_ad_creative unit tests
# ---------------------------------------------------------------------------


def test_select_ad_creative_voice_count_guard():
    """_select_ad_creative excludes multi-voice formats when only 1 voice available."""
    from mammamiradio.hosts.ad_creative import AdBrand, _select_ad_creative

    brand = AdBrand(name="TestBrand", tagline="Test", category="tech")
    state = _make_state()
    config = _make_config()
    # Ensure only 1 voice
    config.ads.voices = [MagicMock(role="hammer")]

    ad_format, sonic, roles = _select_ad_creative(brand, state, len(config.ads.voices))
    assert ad_format is not None
    assert sonic is not None
    assert len(roles) >= 1


def test_select_ad_creative_no_voices():
    """_select_ad_creative handles empty voice list."""
    from mammamiradio.hosts.ad_creative import AdBrand, _select_ad_creative

    brand = AdBrand(name="TestBrand", tagline="Test", category="food")
    state = _make_state()
    config = _make_config()
    config.ads.voices = []

    ad_format, _sonic, _roles = _select_ad_creative(brand, state, len(config.ads.voices))
    assert ad_format is not None


def test_select_ad_creative_multivoice_only_fallback():
    """When format_pool is all multi-voice and only 1 voice, falls back to a 1-voice format."""
    from mammamiradio.hosts.ad_creative import AdBrand, AdFormat, CampaignSpine, _select_ad_creative

    brand = AdBrand(
        name="MultiVoiceBrand",
        tagline="Test",
        category="tech",
        campaign=CampaignSpine(format_pool=["duo_scene", "testimonial"]),
    )
    state = _make_state()
    config = _make_config()
    config.ads.voices = [MagicMock(role="hammer")]  # only 1 voice

    ad_format, _sonic, _roles = _select_ad_creative(brand, state, len(config.ads.voices))
    # CLASSIC_PITCH is now 2-voice; fallback is one of the genuine 1-voice formats
    assert AdFormat(ad_format).voice_count < 2
    assert ad_format != AdFormat.CLASSIC_PITCH


# ---------------------------------------------------------------------------
# _cast_voices unit tests
# ---------------------------------------------------------------------------


def test_cast_voices_no_voices_configured():
    """_cast_voices falls back to host when no ad voices configured."""
    from mammamiradio.hosts.ad_creative import AdBrand, _cast_voices

    brand = AdBrand(name="TestBrand", tagline="Test", category="tech")
    config = _make_config()
    config.ads.voices = []

    result = _cast_voices(brand, config.ads.voices, config.hosts, ["hammer"])
    assert "hammer" in result
    assert result["hammer"].voice is not None


def test_cast_voices_reuses_when_exhausted():
    """_cast_voices reuses voices when more roles than available voices."""
    from mammamiradio.hosts.ad_creative import AdBrand, AdVoice, _cast_voices

    brand = AdBrand(name="TestBrand", tagline="Test", category="tech")
    config = _make_config()
    config.ads.voices = [AdVoice(name="Ann", voice="it-IT-DiegoNeural", style="warm", role="hammer")]

    result = _cast_voices(brand, config.ads.voices, config.hosts, ["hammer", "maniac", "bureaucrat"])
    assert len(result) == 3
    # All three should have a voice assigned
    for role in ["hammer", "maniac", "bureaucrat"]:
        assert role in result


@pytest.mark.asyncio
async def test_record_motif_exception_is_swallowed():
    """_record_motif swallows exceptions from persona store."""
    from mammamiradio.scheduling.producer import _record_motif

    state = _make_state()
    mock_store = AsyncMock()
    mock_store.record_motif = AsyncMock(side_effect=Exception("DB error"))
    state.persona_store = mock_store
    track = Track(title="Song", artist="Artist", duration_ms=200_000, spotify_id="t1")
    # Should not raise
    await _record_motif(state, track)


@pytest.mark.asyncio
async def test_try_crossfade_success_with_reserved_tail(tmp_path):
    """_try_crossfade returns the crossfade output for a reserved tail."""
    from mammamiradio.scheduling.producer import _try_crossfade

    tail = tmp_path / "reserved_tail.mp3"
    tail.write_bytes(b"\x00" * 1000)

    voice = tmp_path / "voice.mp3"
    voice.write_bytes(b"\x00" * 500)

    output = tmp_path / "crossfade.mp3"
    config = _make_config()
    config.tmp_dir = tmp_path

    with patch(f"{PRODUCER_MODULE}.crossfade_voice_over_tail") as mock_xf:
        mock_xf.return_value = output
        output.write_bytes(b"\x00" * 800)  # simulate ffmpeg output
        result = await _try_crossfade(voice, config, output, tail)
    assert result == output
    mock_xf.assert_called_once()


@pytest.mark.asyncio
async def test_prewarm_exception_returns_false(tmp_path):
    """prewarm returns False and logs when download throws."""
    from mammamiradio.scheduling.producer import prewarm_first_segment

    state = _make_state()
    config = _make_config()
    config.tmp_dir = tmp_path
    config.cache_dir = tmp_path
    queue: asyncio.Queue = asyncio.Queue()
    with patch(f"{PRODUCER_MODULE}.download_track", side_effect=Exception("network error")):
        result = await prewarm_first_segment(queue, state, config)
    assert result is False
    assert queue.qsize() == 0


@pytest.mark.asyncio
async def test_prewarm_success(tmp_path):
    """prewarm queues a segment on success."""
    from mammamiradio.scheduling.producer import prewarm_first_segment

    state = _make_state()
    config = _make_config()
    config.tmp_dir = tmp_path
    config.cache_dir = tmp_path
    queue: asyncio.Queue = asyncio.Queue()
    fake = tmp_path / "fake.mp3"
    fake.write_bytes(b"\x00" * 500)

    with (
        patch(f"{PRODUCER_MODULE}.download_track", return_value=fake),
        patch(f"{PRODUCER_MODULE}.normalize", side_effect=lambda src, dst, *a, **kw: dst.write_bytes(b"\x00" * 500)),
        patch(f"{PRODUCER_MODULE}.generate_track_rationale", return_value="great track"),
        patch(f"{PRODUCER_MODULE}.classify_track_crate", return_value="charts"),
    ):
        result = await prewarm_first_segment(queue, state, config)
    assert result is True
    assert queue.qsize() == 1


def test_select_ad_creative_single_voice_excludes_multi():
    """_select_ad_creative excludes duo formats when only 1 voice available."""
    from mammamiradio.hosts.ad_creative import AdBrand, AdFormat, _select_ad_creative

    brand = AdBrand(name="Test", tagline="test", category="food")
    state = _make_state()

    fmt, _sonic, _roles = _select_ad_creative(brand, state, num_voices=1)

    # Should not select a format that needs 2+ voices
    assert AdFormat(fmt).voice_count < 2


# ---------------------------------------------------------------------------
# force_next bypasses queue-full gate
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_force_next_bypasses_full_queue(tmp_path):
    """force_next is consumed even when the queue is at lookahead capacity.

    Regression test for the bug where setting state.force_next while the
    queue was full caused the trigger to be silently ignored — the producer
    loop hit the queue-full gate before reaching the force_next check.
    """
    queue: asyncio.Queue = asyncio.Queue()
    state = _make_state()
    config = _make_config()
    config.pacing.lookahead_segments = 1

    # Pre-fill the queue to capacity with a dummy music segment so the
    # producer would normally skip production and sleep.
    dummy = tmp_path / "dummy.mp3"
    dummy.write_bytes(b"\x00" * 200)
    await queue.put(Segment(type=SegmentType.MUSIC, path=dummy, metadata={}))
    assert queue.qsize() == 1

    # Set a forced trigger while the queue is already full.
    state.force_next = SegmentType.BANTER

    host = config.hosts[0] if config.hosts else HostPersonality(name="Marco", voice="it-IT-DiegoNeural", style="warm")
    banter_lines = [(host, "Ciao!")]

    with (
        patch(f"{SCRIPTWRITER_MODULE}.write_banter", new_callable=AsyncMock, return_value=(banter_lines, None)),
        patch(
            f"{SCRIPTWRITER_MODULE}.write_transition", new_callable=AsyncMock, return_value=(host, "Allora...", None)
        ),
        patch(f"{PRODUCER_MODULE}.synthesize", new_callable=AsyncMock, return_value=_fake_path()),
        patch(f"{PRODUCER_MODULE}.synthesize_dialogue", new_callable=AsyncMock, return_value=_fake_path()),
        patch(f"{PRODUCER_MODULE}.concat_files", return_value=_fake_path()),
        patch(f"{PRODUCER_MODULE}.fetch_home_context", new_callable=AsyncMock),
    ):
        task = asyncio.create_task(run_producer(queue, state, config))
        try:
            # Wait until force_next is consumed (producer processed the trigger).
            deadline = asyncio.get_event_loop().time() + 5.0
            while state.force_next is not None:
                if asyncio.get_event_loop().time() > deadline:
                    raise TimeoutError("force_next was never consumed — queue-full gate blocked the trigger")
                await asyncio.sleep(0.05)
        finally:
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass

    # force_next was consumed — the trigger was not silently dropped.
    assert state.force_next is None


# ---------------------------------------------------------------------------
# Ad break metadata — sonic_worlds and roles_used
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_ad_break_sets_sonic_worlds_and_roles_in_last_ad_script():
    """last_ad_script and segment.metadata must include sonic_worlds and roles_used.

    Regression guard: ensures future refactors of the ad assembly loop
    cannot silently drop these fields from the dashboard state.
    """
    state = _make_state()

    class _Ledger:
        enabled = True

        def __init__(self):
            self.rows = []

        def record(self, row):
            self.rows.append(row)

    state.ledger = _Ledger()
    config = _make_config()
    config.pacing.ad_spots_per_break = 1
    queue: asyncio.Queue = asyncio.Queue()

    fake_script = AdScript(
        brand="Prezzoforte",
        parts=[AdPart(type="voice", text="Try Prezzoforte today.", role="hammer")],
        summary="Great deals at Prezzoforte",
        format="classic_pitch",
        sonic=SonicWorld(music_bed="cinematic", environment="piazza", transition_motif="fanfare"),
        roles_used=["hammer", "disclaimer_goblin"],
    )

    with (
        patch(f"{PRODUCER_MODULE}.next_segment_type", return_value=SegmentType.AD),
        patch(f"{SCRIPTWRITER_MODULE}.write_ad", new_callable=AsyncMock, return_value=fake_script),
        patch(f"{PRODUCER_MODULE}.synthesize_ad", new_callable=AsyncMock, return_value=_fake_path()) as mock_synth_ad,
        patch(f"{PRODUCER_MODULE}.synthesize", new_callable=AsyncMock, return_value=_fake_path()),
        patch(f"{PRODUCER_MODULE}._make_imaging_lib"),
        patch(f"{PRODUCER_MODULE}.concat_files", return_value=_fake_path()),
        patch(f"{PRODUCER_MODULE}.validate_segment_audio"),
        patch(f"{PRODUCER_MODULE}.fetch_home_context", new_callable=AsyncMock),
        patch.dict("os.environ", {"MAMMAMIRADIO_SKIP_QUALITY_GATE": "1"}),
    ):
        await _run_until_queued(queue, state, config)

    assert state.last_ad_script is not None, "last_ad_script was not set"
    assert "sonic_worlds" in state.last_ad_script, "sonic_worlds missing from last_ad_script"
    assert "roles_used" in state.last_ad_script, "roles_used missing from last_ad_script"
    assert state.last_ad_script["sonic_worlds"] == ["cinematic"]
    assert state.last_ad_script["roles_used"] == [["hammer", "disclaimer_goblin"]]
    assert mock_synth_ad.call_args.kwargs["cache_dir"] == config.cache_dir

    seg: Segment = queue.get_nowait()
    assert "sonic_worlds" in seg.metadata, "sonic_worlds missing from segment.metadata"
    assert "roles_used" in seg.metadata, "roles_used missing from segment.metadata"
    assert seg.metadata["sonic_worlds"] == ["cinematic"]
    assert seg.metadata["roles_used"] == [["hammer", "disclaimer_goblin"]]

    prepared = [row for row in state.ledger.rows if row.get("record") == "segment_prepared"]
    assert len(prepared) == 1
    final_script = prepared[0]["final_script"]
    # Tier-2 describes the complete spoken ad break, while last_ad_script/texts
    # above remains spot-only for the dashboard contract.
    assert final_script[0] == final_script[0].strip()
    assert final_script[1] == "A word from our sponsors, amici."
    assert "Great deals at Prezzoforte" not in final_script  # summary is not spoken copy
    assert final_script[-1] == final_script[-1].strip()
    assert len(final_script) == 4  # intro, promo, one spot, outro
    assert "language_assessment" in prepared[0]


# ---------------------------------------------------------------------------
# Resume bridge timing: stopped sessions stay quiet until the producer wakes
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("force", [False, True])
@pytest.mark.parametrize("observed_stop", [False, True])
async def test_producer_resume_bridge_belongs_only_to_forced_recovery(tmp_path, force, observed_stop):
    """Wake the producer fully: ordinary Resume already owns its first audio."""
    state = _make_state()
    state.session_stopped = observed_stop
    state.force_recovery_active = force
    config = _make_config()
    config.cache_dir = tmp_path
    config.tmp_dir = tmp_path
    queue: asyncio.Queue[Segment] = asyncio.Queue(maxsize=8)

    parked = asyncio.Event()

    class ObservedResume(asyncio.Event):
        async def wait(self):
            parked.set()
            return await super().wait()

    state.resume_event = ObservedResume()

    with (
        patch(f"{PRODUCER_MODULE}._queue_continuity_bridge", new=AsyncMock(return_value=True)) as bridge,
        patch(f"{PRODUCER_MODULE}.next_segment_type", side_effect=asyncio.CancelledError) as production,
        patch(f"{PRODUCER_MODULE}.fetch_home_context", new_callable=AsyncMock),
    ):
        task = asyncio.create_task(run_producer(queue, state, config))
        try:
            if observed_stop:
                await asyncio.wait_for(parked.wait(), timeout=2)
                state.session_stopped = False
                state.resume_event.set()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(task, timeout=2)
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    production.assert_called_once()
    assert bridge.await_count == int(force)


@pytest.mark.asyncio
@pytest.mark.parametrize("owner", ["queue", "slot", "active", "aired", "none"])
async def test_producer_bridge_rechecks_ownership_after_preparation(tmp_path, owner):
    from mammamiradio.scheduling import producer
    from mammamiradio.web.streamer import _recovery_runway_owned

    state = _make_state()
    config = _make_config()
    config.cache_dir = config.tmp_dir = tmp_path
    queue: asyncio.Queue[Segment] = asyncio.Queue()
    path = tmp_path / "recovery.mp3"
    path.write_bytes(b"recovery")
    started = threading.Event()
    release = threading.Event()
    before_air = state.audible_playback_epoch
    reserved = Segment(
        type=SegmentType.BANTER,
        path=path,
        duration_sec=4,
        metadata={"continuity_reservation": True, "continuity_admission_epoch": state.continuity_epoch},
        ephemeral=False,
    )

    def _probe(*_args, **_kwargs):
        started.set()
        assert release.wait(timeout=3)
        return 4

    async def _admit(segment, **kwargs):
        return await producer._enqueue_with_egress(queue, state, config, segment, **kwargs)

    def _needed(admitting):
        return not _recovery_runway_owned(queue, state, since_audible_epoch=before_air, exclude_segment=admitting)

    with (
        patch.object(producer, "_pick_recovery_clip", return_value=path),
        patch.object(producer, "_probe_segment_duration", side_effect=_probe),
    ):
        task = asyncio.create_task(
            producer._queue_continuity_bridge(
                _admit,
                state,
                config,
                bridge_type="idle",
                bridge_flag="idle_bridge",
                canned_title="Station warm-up",
                recovery_needed=_needed,
            )
        )
        try:
            assert await asyncio.to_thread(started.wait, 2)
            if owner == "queue":
                queue.put_nowait(reserved)
            elif owner == "slot":
                state.continuity_slot = reserved
            elif owner == "active":
                state.active_playback_segment = reserved
            elif owner == "aired":
                state.on_stream_segment(reserved)
                state.current_stream_audible = False  # playback finished during preparation
            release.set()
            assert await asyncio.wait_for(task, timeout=2) is (owner == "none")
        finally:
            release.set()
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    assert state.bridge_fires_total == int(owner == "none")
    assert queue.qsize() == int(owner in {"queue", "none"})


@pytest.mark.asyncio
@pytest.mark.parametrize("accepted", [False, True])
@pytest.mark.parametrize("timeline", ["current", "stale", "before_idle"])
async def test_idle_wake_acknowledges_only_new_accepted_recovery(tmp_path, accepted, timeline):
    state = _make_state()
    state.listeners_active = 0
    config = _make_config()
    config.cache_dir = config.tmp_dir = tmp_path
    queue: asyncio.Queue[Segment] = asyncio.Queue()
    idle = asyncio.Event()
    wake = asyncio.Event()
    reserved = Segment(
        type=SegmentType.BANTER,
        path=tmp_path / "already-finished.mp3",
        metadata={
            "continuity_reservation": True,
            "continuity_admission_epoch": state.continuity_epoch - int(timeline == "stale"),
        },
    )
    if timeline == "before_idle":
        state.on_stream_segment(reserved)
        state.current_stream_audible = False

    async def _idle_wait(_seconds):
        idle.set()
        await wake.wait()

    with (
        patch(f"{PRODUCER_MODULE}.asyncio.sleep", side_effect=_idle_wait),
        patch(f"{PRODUCER_MODULE}._queue_continuity_bridge", new=AsyncMock(return_value=True)) as bridge,
        patch(f"{PRODUCER_MODULE}.next_segment_type", side_effect=asyncio.CancelledError),
    ):
        task = asyncio.create_task(run_producer(queue, state, config))
        try:
            await asyncio.wait_for(idle.wait(), timeout=2)
            if timeline != "before_idle":
                state.on_stream_segment_selected(reserved)
                if accepted:
                    state.on_stream_segment_audible(reserved)
            state.current_stream_audible = False
            state.listeners_active = 1
            wake.set()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(task, timeout=2)
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
    assert bridge.await_count == int(not (accepted and timeline == "current"))


@pytest.mark.asyncio
async def test_producer_session_stopped_state_pauses_production(tmp_path):
    """While session_stopped=True, the producer loop sleeps and produces nothing.

    After a session is stopped, the producer must not add any segment to the queue
    (no bridge, no regular segment). The queue stays empty until session_stopped=False.
    """
    state = _make_state()
    state.session_stopped = True
    config = _make_config()
    config.cache_dir = tmp_path
    config.tmp_dir = tmp_path
    queue: asyncio.Queue[Segment] = asyncio.Queue(maxsize=8)

    with patch(f"{PRODUCER_MODULE}._pick_canned_clip", return_value=None):
        task = asyncio.create_task(run_producer(queue, state, config))
        try:
            # Let the producer run in stopped state for several loop iterations
            await asyncio.sleep(0.15)
            # Queue must be empty while stopped
            assert queue.empty(), (
                "Producer queued a segment while session_stopped=True; it must sleep without producing anything."
            )
        finally:
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass


# ---------------------------------------------------------------------------
# Idle bridge timing: idle sessions stay quiet until the idle poll wakes
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_idle_bridge_does_not_run_before_idle_poll_wakes(tmp_path):
    """When no canned clips exist and the idle bridge runs, the producer still
    falls through to the norm-cache path (lines ~710-727) -- but this test
    cancels the task before the 1 s idle sleep completes, so the bridge path
    never fires and no idle_bridge / norm_cache segment appears in the queue.

    The norm_file created in tmp_path (norm_test.mp3) would be eligible if the
    idle bridge ran. The test verifies behaviour within the cancellation window
    only.
    """
    state = _make_state()
    state.listeners_active = 0  # start idle
    config = _make_config()
    config.cache_dir = tmp_path
    config.tmp_dir = tmp_path
    queue: asyncio.Queue[Segment] = asyncio.Queue(maxsize=8)

    # Create a norm file that the OLD code would have used as fallback
    norm_file = tmp_path / "norm_test.mp3"
    norm_file.write_bytes(b"pre-normalized audio")

    with (
        patch(f"{PRODUCER_MODULE}._pick_canned_clip", return_value=None),
        # Prevent the producer from generating real segments so we can observe
        # the idle bridge behaviour in isolation
        patch(f"{PRODUCER_MODULE}.next_segment_type", return_value=SegmentType.MUSIC),
        patch(f"{PRODUCER_MODULE}.download_track", new_callable=AsyncMock, return_value=tmp_path / "src.mp3"),
        patch(f"{PRODUCER_MODULE}.normalize"),
        patch(f"{PRODUCER_MODULE}.shutil.copy2"),
        patch(f"{PRODUCER_MODULE}.fetch_home_context", new_callable=AsyncMock),
    ):
        task = asyncio.create_task(run_producer(queue, state, config))
        try:
            # Let the producer enter idle state
            await asyncio.sleep(0.15)
            # Simulate a listener connecting
            state.listeners_active = 1
            # Give the producer time to process the idle→active transition
            await asyncio.sleep(0.15)
        finally:
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass

    # The idle bridge must NOT have seeded the norm_cache file.
    # Any segment that ends up in the queue should NOT have idle_bridge or audio_source=norm_cache.
    norm_cache_segments = []
    while not queue.empty():
        seg = queue.get_nowait()
        if seg.metadata.get("idle_bridge") is True or seg.metadata.get("audio_source") == "norm_cache":
            norm_cache_segments.append(seg)

    assert not norm_cache_segments, (
        f"Found {len(norm_cache_segments)} norm_cache idle_bridge segment(s); "
        "the idle bridge should not fire before the idle-state wait wakes."
    )


@pytest.mark.asyncio
async def test_idle_bridge_queues_cache_music_without_a_canned_preamble(tmp_path):
    """A warm cache means the idle wake-up goes straight into a real song.

    The packaged clip is the rung BELOW cached music, not a preamble to it: a
    listener reconnecting should hear the station, not a canned line announcing
    that the station is about to happen.
    """
    state = _make_state()
    state.listeners_active = 0  # start idle
    config = _make_config()
    config.cache_dir = tmp_path
    config.tmp_dir = tmp_path
    queue: asyncio.Queue[Segment] = asyncio.Queue(maxsize=8)

    demo_root = tmp_path / "assets" / "demo"
    canned_clip = demo_root / "recovery" / "canned.mp3"
    canned_clip.parent.mkdir(parents=True)
    canned_clip.write_bytes(b"fake audio" * 256)
    norm_file = tmp_path / "norm_idle_runway.mp3"
    norm_file.write_bytes(b"pre-normalized idle runway")
    save_track_metadata(norm_file, title="Idle Runway", artist="Runway Artist", source_kind="local")

    with (
        patch(f"{PRODUCER_MODULE}._DEMO_ASSETS_DIR", demo_root),
        patch(f"{PRODUCER_MODULE}._pick_canned_clip", return_value=canned_clip),
        patch(f"{PRODUCER_MODULE}._probe_segment_duration", return_value=7.5),
    ):
        task = asyncio.create_task(run_producer(queue, state, config))
        try:
            # Let the producer enter idle state
            await asyncio.sleep(0.15)
            # Simulate a listener connecting
            state.listeners_active = 1
            deadline = asyncio.get_event_loop().time() + 3.0
            while queue.qsize() < 1:
                if asyncio.get_event_loop().time() > deadline:
                    raise TimeoutError("Idle bridge did not queue cached music")
                await asyncio.sleep(0.05)
        finally:
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass

    runway = queue.get_nowait()
    assert queue.empty(), "the packaged clip must not ride in front of cached music"
    assert runway.type == SegmentType.MUSIC
    assert runway.path == norm_file
    assert runway.metadata.get("idle_bridge") is True
    assert runway.metadata.get("audio_source") == "norm_cache"
    assert runway.metadata.get("title") == "Idle Runway"
    assert runway.metadata.get("artist") == "Runway Artist"
    # (packaged assets surviving cleanup is owned by
    # test_unlink_if_tmp_render_keeps_packaged_assets — this bridge no longer
    # queues the packaged clip when the cache is warm.)
    # The bridge is recorded once, and honestly reports what actually aired.
    assert state.bridge_fires_total >= 1
    last = state.bridge_events[-1]
    assert (last["bridge_type"], last["source"]) == ("idle", "norm_cache")


@pytest.mark.asyncio
async def test_continuity_bridge_canned_metadata_cannot_override_rescue_invariants(tmp_path):
    """Extra canned metadata may add display markers but cannot weaken bridge flags."""
    from mammamiradio.scheduling import producer

    state = _make_state()
    config = _make_config()
    config.cache_dir = tmp_path
    config.tmp_dir = tmp_path
    canned_clip = tmp_path / "canned.mp3"
    canned_clip.write_bytes(b"fake audio" * 256)
    queued: list[Segment] = []

    async def _capture(segment: Segment, **_kwargs) -> bool:
        queued.append(segment)
        return True

    with (
        patch(f"{PRODUCER_MODULE}._pick_canned_clip", return_value=canned_clip),
        patch(f"{PRODUCER_MODULE}._probe_segment_duration", return_value=6.2),
    ):
        ok = await producer._queue_continuity_bridge(
            _capture,
            state,
            config,
            bridge_type="idle",
            bridge_flag="idle_bridge",
            canned_title="Station warm-up",
            canned_metadata={
                "warmup": True,
                "type": "music",
                "canned": False,
                "idle_bridge": False,
                "rescue": False,
                "title": "Override attempt",
                "duration_ms": 1,
            },
        )

    assert ok is True
    seg = queued[0]
    assert seg.metadata["type"] == "banter"
    assert seg.metadata["canned"] is True
    assert seg.metadata["idle_bridge"] is True
    assert seg.metadata["rescue"] is True
    assert seg.metadata["title"] == "Station warm-up"
    assert seg.metadata["warmup"] is True
    assert seg.ephemeral is False
    assert seg.duration_sec == 6.2
    assert seg.metadata["duration_ms"] == 6200
    assert state.bridge_events[-1]["bridge_type"] == "idle"


@pytest.mark.asyncio
async def test_continuity_bridge_probe_spanning_stop_resume_rearms_lower_rung(tmp_path, caplog):
    """A stale canned rung falls through to a lower rung armed after Resume."""
    from mammamiradio.scheduling import producer

    state = _make_state()
    config = _make_config()
    config.cache_dir = tmp_path
    config.tmp_dir = tmp_path
    canned_clip = tmp_path / "canned.mp3"
    canned_clip.write_bytes(b"fake audio" * 256)
    norm_file = tmp_path / "norm_fresh_runway.mp3"
    norm_file.write_bytes(b"pre-normalized fresh runway")
    save_track_metadata(norm_file, title="Fresh Runway", artist="Cache Artist")
    probe_started = threading.Event()
    release_probe = threading.Event()
    queued: list[Segment] = []

    def _blocked_probe(*_args, **_kwargs) -> float:
        probe_started.set()
        if not release_probe.wait(timeout=5):
            raise TimeoutError("test did not release the recovery probe")
        return 6.2

    async def _capture(segment: Segment, *, stale_check=None, **_kwargs) -> bool:
        verdict = stale_check() if stale_check is not None else None
        if verdict:
            state.record_discard(segment, reason=str(verdict))
            return False
        queued.append(segment)
        return True

    caplog.set_level(logging.WARNING, logger=PRODUCER_MODULE)
    with (
        patch(f"{PRODUCER_MODULE}._pick_canned_clip", return_value=canned_clip),
        patch(f"{PRODUCER_MODULE}._probe_segment_duration", side_effect=_blocked_probe),
        patch(f"{PRODUCER_MODULE}.select_norm_cache_rescue", return_value=norm_file),
    ):
        bridge_task = asyncio.create_task(
            producer._queue_continuity_bridge(
                _capture,
                state,
                config,
                bridge_type="resume",
                bridge_flag="resume_bridge",
                canned_title="Resume bridge",
            )
        )
        assert await asyncio.to_thread(probe_started.wait, 2)

        # Model a fast Stop→Resume cycle while the old bridge still appears busy.
        state.session_stopped = True
        state.continuity_epoch += 1
        state.session_stopped = False
        release_probe.set()
        ok = await asyncio.wait_for(bridge_task, timeout=2)

    assert ok is True
    assert [segment.path for segment in queued] == [norm_file]
    assert queued[0].metadata.get("audio_source") == "norm_cache"
    assert state.discard_by_reason[GenerationWasteReason.STALE_CONTINUITY] == 1
    assert [(event["bridge_type"], event["source"]) for event in state.bridge_events] == [("resume", "norm_cache")]
    assert any(
        "bridge discarded after continuity epoch changed captured_epoch=0 current_epoch=1" in record.message
        for record in caplog.records
    )


@pytest.mark.asyncio
async def test_emergency_tone_rung_still_fires_after_a_mid_bridge_epoch_bump(tmp_path):
    """The tone is the floor between the listener and dead air.

    Every rung above it is unavailable here, so the bridge reaches the packaged
    emergency tone. If the tone were still armed against the epoch captured at
    the top of the bridge, one control action landing mid-ladder would reject the
    last rung too and the bridge would return False having queued nothing.
    """
    from mammamiradio.scheduling import producer

    state = _make_state()
    config = _make_config()
    config.cache_dir = tmp_path
    config.tmp_dir = tmp_path
    queued: list[Segment] = []

    async def _capture(segment: Segment, *, stale_check=None, **_kwargs) -> bool:
        verdict = stale_check() if stale_check is not None else None
        if verdict:
            state.record_discard(segment, reason=str(verdict))
            return False
        queued.append(segment)
        return True

    def _bump_then_miss(*_args, **_kwargs):
        # Model a control landing while the ladder is walking its rungs.
        state.continuity_epoch += 1
        return None

    with (
        patch(f"{PRODUCER_MODULE}.select_norm_cache_rescue", side_effect=_bump_then_miss),
        patch(f"{PRODUCER_MODULE}._pick_canned_clip", return_value=None),
        patch(f"{PRODUCER_MODULE}.is_approved_packaged_audio_asset", return_value=True),
    ):
        ok = await producer._queue_continuity_bridge(
            _capture,
            state,
            config,
            bridge_type="resume",
            bridge_flag="resume_bridge",
            canned_title="Resume bridge",
            music_runway=True,
        )

    assert state.continuity_epoch > 0, "the test must actually move the epoch mid-bridge"
    assert ok is True, "one epoch bump must not disarm the last rung before dead air"
    assert [segment.metadata.get("audio_source") for segment in queued] == ["emergency_tone"]
    assert [(event["bridge_type"], event["source"]) for event in state.bridge_events] == [("resume", "emergency_tone")]


@pytest.mark.asyncio
async def test_drain_bridge_queues_cache_music_runway_when_warm(tmp_path):
    """A warm cache means a mid-playback drain airs a real song, with no clip in front."""
    from mammamiradio.scheduling import producer

    state = _make_starter_state()
    config = _make_config()
    config.cache_dir = tmp_path
    config.tmp_dir = tmp_path
    canned_clip = tmp_path / "canned.mp3"
    canned_clip.write_bytes(b"fake audio" * 256)
    norm_file = tmp_path / "norm_drain_runway.mp3"
    norm_file.write_bytes(b"pre-normalized drain runway")
    save_track_metadata(
        norm_file,
        title="Runway Song",
        artist="Cache Artist",
        duration_ms=180_000,
        source_kind="local",
    )
    queued: list[Segment] = []

    async def _capture(segment: Segment, **_kwargs) -> bool:
        queued.append(segment)
        return True

    with (
        patch(f"{PRODUCER_MODULE}._pick_canned_clip", return_value=canned_clip),
        patch(f"{PRODUCER_MODULE}._probe_segment_duration", return_value=6.2),
    ):
        ok = await producer._queue_drain_recovery_bridge(_capture, state, config)

    assert ok is True
    assert [seg.path for seg in queued] == [norm_file]
    assert [seg.type for seg in queued] == [SegmentType.MUSIC]
    assert queued[0].metadata.get("queue_drain_recovery") is True
    assert queued[0].metadata.get("audio_source") == "norm_cache"
    assert queued[0].metadata.get("title") == "Runway Song"
    assert queued[0].metadata.get("artist") == "Cache Artist"
    assert [(event["bridge_type"], event["source"]) for event in state.bridge_events] == [("drain", "norm_cache")]


@pytest.mark.asyncio
async def test_bridge_never_repeats_the_on_air_song_back_to_back(tmp_path):
    """A one-song warm cache must not queue the song that is playing right now.

    Music-first ordering made this reachable: the bridge asks the norm cache
    first, and the cache's near-last-rung fallback will happily re-serve the only
    file it has — which is the song on air. That would air the same track
    back-to-back with NOTHING in between, a worse repeat than the incident this
    whole change exists to fix. The bridge has the packaged clip and the tone
    below it, so it asks strictly and falls through instead.
    """
    from mammamiradio.scheduling import producer

    state = _make_state()
    config = _make_config()
    config.cache_dir = tmp_path
    config.tmp_dir = tmp_path
    canned_clip = tmp_path / "canned.mp3"
    canned_clip.write_bytes(b"fake audio" * 256)
    on_air = tmp_path / "norm_on_air_192k.mp3"
    on_air.write_bytes(b"the song currently playing")
    save_track_metadata(
        on_air,
        title="Dont Lose Your Way",
        artist="Fleece",
        duration_ms=211_000,
        source_kind="local",
    )
    state.now_streaming = {
        "type": "music",
        "label": "Fleece – Dont Lose Your Way",
        "metadata": {"title_only": "Dont Lose Your Way", "artist": "Fleece"},
    }
    queued: list[Segment] = []

    async def _capture(segment: Segment, **_kwargs) -> bool:
        queued.append(segment)
        return True

    with (
        patch(f"{PRODUCER_MODULE}._pick_canned_clip", return_value=canned_clip),
        patch(f"{PRODUCER_MODULE}._probe_segment_duration", return_value=4.4),
    ):
        ok = await producer._queue_drain_recovery_bridge(_capture, state, config)

    assert ok is True
    assert on_air not in {seg.path for seg in queued}, "the on-air song must not be re-queued behind itself"
    assert [seg.path for seg in queued] == [canned_clip]


@pytest.mark.asyncio
async def test_bridge_repeats_the_on_air_song_rather_than_airing_the_tone(tmp_path):
    """The mirror of the test above: with NO packaged clip, the repeat wins.

    Same one-song warm cache, same song on air — but the packaged recovery clip
    is missing, so the only rung left below this one is two seconds of emergency
    tone. There the calculus inverts: a song the listener heard recently is
    genuinely better radio than a tone, so the last cache attempt asks
    PERMISSIVELY (``allow_recent_repeat=True``).

    This is the rung the fix revived. Gating it on ``not music_runway`` made it
    dead code and dropped a warm-cache station straight to the tone. Flipping
    that flag back to ``False`` must fail HERE — the sibling test above pins the
    strict rung, and only the pair together prove the ladder asks differently at
    different depths.
    """
    from mammamiradio.scheduling import producer

    state = _make_state()
    config = _make_config()
    config.cache_dir = tmp_path
    config.tmp_dir = tmp_path
    on_air = tmp_path / "norm_on_air_192k.mp3"
    on_air.write_bytes(b"the song currently playing")
    save_track_metadata(
        on_air,
        title="Dont Lose Your Way",
        artist="Fleece",
        duration_ms=211_000,
        source_kind="local",
    )
    state.now_streaming = {
        "type": "music",
        "label": "Fleece – Dont Lose Your Way",
        "metadata": {"title_only": "Dont Lose Your Way", "artist": "Fleece"},
    }
    queued: list[Segment] = []

    async def _capture(segment: Segment, **_kwargs) -> bool:
        queued.append(segment)
        return True

    # No packaged clip: this is the empty-container / Scenario-2 shape, where the
    # real add-on image ships only README stubs under assets/demo/banter/.
    with patch(f"{PRODUCER_MODULE}._pick_canned_clip", return_value=None):
        ok = await producer._queue_drain_recovery_bridge(_capture, state, config)

    assert ok is True
    assert [seg.path for seg in queued] == [on_air], "a recent song beats the emergency tone at this depth"
    assert queued[0].metadata.get("audio_source") != "emergency_tone"
    last = state.bridge_events[-1]
    assert (last["bridge_type"], last["source"]) == ("drain", "norm_cache")


@pytest.mark.asyncio
async def test_drain_bridge_queues_only_canned_clip_when_cache_is_cold(tmp_path):
    """A cold cache preserves the single-clip drain bridge fallback."""
    from mammamiradio.scheduling import producer

    state = _make_state()
    config = _make_config()
    config.cache_dir = tmp_path
    config.tmp_dir = tmp_path
    canned_clip = tmp_path / "canned.mp3"
    canned_clip.write_bytes(b"fake audio" * 256)
    queued: list[Segment] = []

    async def _capture(segment: Segment, **_kwargs) -> bool:
        queued.append(segment)
        return True

    with (
        patch(f"{PRODUCER_MODULE}._pick_canned_clip", return_value=canned_clip),
        patch(f"{PRODUCER_MODULE}._probe_segment_duration", return_value=6.2),
        patch(f"{PRODUCER_MODULE}.select_norm_cache_rescue", return_value=None),
    ):
        ok = await producer._queue_drain_recovery_bridge(_capture, state, config)

    assert ok is True
    assert [seg.path for seg in queued] == [canned_clip]
    assert queued[0].metadata.get("queue_drain_recovery") is True
    assert [(event["bridge_type"], event["source"]) for event in state.bridge_events] == [("drain", "canned")]


@pytest.mark.asyncio
async def test_drain_bridge_queues_starter_music_when_norm_cache_is_cold(tmp_path):
    """A safety drain sees direct starter music even though it bypasses the norm cache."""
    from mammamiradio.scheduling import producer

    state = _make_starter_state()
    state._sync_starter_cycle()
    lap_opener = state.starter_lap_order[0]
    config = _make_config()
    config.cache_dir = tmp_path
    config.tmp_dir = tmp_path
    canned_clip = tmp_path / "canned.mp3"
    canned_clip.write_bytes(b"fake audio" * 256)
    queue: asyncio.Queue[Segment] = asyncio.Queue(maxsize=8)
    for index in range(3):
        buffered = tmp_path / f"buffered-{index}.mp3"
        buffered.write_bytes(b"buffered audio")
        queue.put_nowait(
            Segment(
                type=SegmentType.MUSIC,
                path=buffered,
                duration_sec=180.0,
                metadata={"title": f"Buffered {index}"},
            )
        )
    skip_event = asyncio.Event()

    fired = await producer._fire_interrupt(
        state,
        InterruptSpec(directive="Safety moment. React now.", urgency="urgent", cooldown=60),
        queue,
        skip_event,
        bridge_tmp_dir=tmp_path,
    )

    assert fired is True
    assert queue.empty()
    assert skip_event.is_set()
    assert state.interrupt_slot is not None

    async def _enqueue(segment: Segment, **kwargs) -> bool:
        return await producer._enqueue_with_egress(queue, state, config, segment, **kwargs)

    with (
        patch(f"{PRODUCER_MODULE}._pick_canned_clip", return_value=canned_clip),
        patch(f"{PRODUCER_MODULE}._probe_segment_duration", return_value=6.2),
        patch(f"{PRODUCER_MODULE}.select_norm_cache_rescue", return_value=None),
    ):
        ok = await producer._queue_drain_recovery_bridge(_enqueue, state, config)

    assert ok is True
    assert queue.qsize() == 1
    segment = queue.get_nowait()
    assert segment.type is SegmentType.MUSIC
    assert segment.path != canned_clip
    assert segment.metadata.get("audio_source") == "starter"
    assert segment.metadata.get("queue_drain_recovery") is True
    assert segment.metadata.get("music_reservation_id") == segment.metadata.get("queue_id")
    assert state.chaos_pending is ChaosSubtype.URGENT_INTERRUPT
    assert state.interrupt_slot is not None
    assert state.played_tracks[-1].cache_key == lap_opener
    assert state.music_admission_reservations[segment.metadata["queue_id"]].cache_key == lap_opener
    assert [(event["bridge_type"], event["source"]) for event in state.bridge_events] == [("drain", "starter_catalog")]


@pytest.mark.asyncio
async def test_resume_bridge_queues_starter_music_when_norm_cache_is_cold(tmp_path):
    """Forced resume uses the same starter rung drain already has."""
    from mammamiradio.scheduling import producer

    state = _make_starter_state()
    config = _make_config()
    config.cache_dir = tmp_path
    config.tmp_dir = tmp_path
    canned_clip = tmp_path / "canned.mp3"
    canned_clip.write_bytes(b"fake audio" * 256)
    queued: list[Segment] = []

    async def _enqueue(segment: Segment, **kwargs) -> bool:
        admission = kwargs.get("admission_callback")
        if admission is not None:
            admission(segment)
        queued.append(segment)
        return True

    with (
        patch(f"{PRODUCER_MODULE}._pick_canned_clip", return_value=canned_clip),
        patch(f"{PRODUCER_MODULE}._probe_segment_duration", return_value=6.2),
        patch(f"{PRODUCER_MODULE}.select_norm_cache_rescue", return_value=None),
    ):
        ok = await producer._queue_continuity_bridge(
            _enqueue,
            state,
            config,
            bridge_type="resume",
            bridge_flag="resume_bridge",
            canned_title="Resume bridge",
            music_runway=True,
            starter_catalog_runway=True,
        )

    assert ok is True
    assert len(queued) == 1
    segment = queued[0]
    assert segment.type is SegmentType.MUSIC
    assert segment.path != canned_clip
    assert segment.metadata.get("audio_source") == "starter"
    assert segment.metadata.get("resume_bridge") is True
    assert [(event["bridge_type"], event["source"]) for event in state.bridge_events] == [("resume", "starter_catalog")]


@pytest.mark.asyncio
async def test_idle_bridge_queues_starter_music_when_norm_cache_is_cold(tmp_path):
    """Idle wake prefers bundled music over the canned warm-up line."""
    from mammamiradio.scheduling import producer

    state = _make_starter_state()
    config = _make_config()
    config.cache_dir = tmp_path
    config.tmp_dir = tmp_path
    canned_clip = tmp_path / "canned.mp3"
    canned_clip.write_bytes(b"fake audio" * 256)
    queued: list[Segment] = []

    async def _enqueue(segment: Segment, **kwargs) -> bool:
        admission = kwargs.get("admission_callback")
        if admission is not None:
            admission(segment)
        queued.append(segment)
        return True

    with (
        patch(f"{PRODUCER_MODULE}._pick_canned_clip", return_value=canned_clip),
        patch(f"{PRODUCER_MODULE}._probe_segment_duration", return_value=6.2),
        patch(f"{PRODUCER_MODULE}.select_norm_cache_rescue", return_value=None),
    ):
        ok = await producer._queue_continuity_bridge(
            _enqueue,
            state,
            config,
            bridge_type="idle",
            bridge_flag="idle_bridge",
            canned_title="Station warm-up",
            canned_metadata={"warmup": True, "rescue": True},
            music_runway=True,
            starter_catalog_runway=True,
        )

    assert ok is True
    assert len(queued) == 1
    segment = queued[0]
    assert segment.type is SegmentType.MUSIC
    assert segment.path != canned_clip
    assert segment.metadata.get("audio_source") == "starter"
    assert segment.metadata.get("idle_bridge") is True
    assert [(event["bridge_type"], event["source"]) for event in state.bridge_events] == [("idle", "starter_catalog")]


@pytest.mark.asyncio
async def test_forced_resume_bridge_queues_starter_music_from_producer_loop(tmp_path):
    """The producer call site, not only the helper, requests starter runway."""
    state = _make_starter_state()
    state.session_stopped = True
    state.force_recovery_active = True
    config = _make_config()
    config.cache_dir = tmp_path
    config.tmp_dir = tmp_path
    queue: asyncio.Queue[Segment] = asyncio.Queue(maxsize=8)
    canned_clip = tmp_path / "canned.mp3"
    canned_clip.write_bytes(b"fake audio" * 256)

    with (
        patch(f"{PRODUCER_MODULE}._pick_canned_clip", return_value=canned_clip),
        patch(f"{PRODUCER_MODULE}._probe_segment_duration", return_value=8.0),
        patch(f"{PRODUCER_MODULE}.select_norm_cache_rescue", return_value=None),
    ):
        task = asyncio.create_task(run_producer(queue, state, config))
        try:
            await asyncio.sleep(0.05)
            state.session_stopped = False
            deadline = asyncio.get_event_loop().time() + 5.0
            while queue.qsize() < 1:
                if asyncio.get_event_loop().time() > deadline:
                    raise TimeoutError("Resume bridge did not queue starter music")
                await asyncio.sleep(0.05)
        finally:
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass

    runway = queue.get_nowait()
    assert queue.empty()
    assert runway.type is SegmentType.MUSIC
    assert runway.path != canned_clip
    assert runway.metadata.get("resume_bridge") is True
    assert runway.metadata.get("audio_source") == "starter"
    assert (state.bridge_events[-1]["bridge_type"], state.bridge_events[-1]["source"]) == (
        "resume",
        "starter_catalog",
    )


@pytest.mark.asyncio
async def test_starter_prepare_rejects_a_ban_that_lands_during_verification(tmp_path):
    """A ban under the off-loop verify must not be admitted on resume/idle."""
    from mammamiradio.scheduling import producer

    state = _make_starter_state()
    config = _make_config()
    config.cache_dir = tmp_path
    config.tmp_dir = tmp_path
    track = state.playlist[0]
    rendered_path = tmp_path / "verified.mp3"
    rendered_path.write_bytes(b"verified starter")
    rendered = producer.RenderedMusicTrack(
        track=track,
        path=rendered_path,
        cache_path=rendered_path,
        cache_hit=True,
    )
    canned_clip = tmp_path / "canned.mp3"
    canned_clip.write_bytes(b"canned")
    queued: list[Segment] = []

    async def _render(selected, *_args, **_kwargs):
        state.blocklist = {selected.normalized_key: {"display": selected.display}}
        return rendered

    async def _capture(segment: Segment, **_kwargs) -> bool:
        queued.append(segment)
        return True

    with (
        patch(f"{PRODUCER_MODULE}.select_norm_cache_rescue", return_value=None),
        patch(f"{PRODUCER_MODULE}._pick_canned_clip", return_value=canned_clip),
        patch(f"{PRODUCER_MODULE}._probe_segment_duration", return_value=4.4),
        patch(f"{PRODUCER_MODULE}._select_accepted_music_track", return_value=track),
        patch(f"{PRODUCER_MODULE}._render_music_track", side_effect=_render),
    ):
        ok = await producer._queue_continuity_bridge(
            _capture,
            state,
            config,
            bridge_type="resume",
            bridge_flag="resume_bridge",
            canned_title="Resume bridge",
            music_runway=True,
            starter_catalog_runway=True,
        )

    assert ok is True
    assert [segment.path for segment in queued] == [canned_clip]
    assert [(event["bridge_type"], event["source"]) for event in state.bridge_events] == [("resume", "canned")]
    assert list(state.played_tracks) == []


@pytest.mark.asyncio
async def test_drain_bridge_falls_back_to_canned_when_starter_admission_is_rejected(tmp_path):
    """A starter admission refusal keeps the existing canned safety rung intact."""
    from mammamiradio.scheduling import producer

    state = _make_starter_state()
    config = _make_config()
    config.cache_dir = tmp_path
    config.tmp_dir = tmp_path
    canned_clip = tmp_path / "canned.mp3"
    canned_clip.write_bytes(b"fake audio" * 256)
    rejected: list[Segment] = []
    queued: list[Segment] = []

    async def _reject_starter(segment: Segment, **_kwargs) -> bool:
        if segment.metadata.get("audio_source") == "starter":
            rejected.append(segment)
            return False
        queued.append(segment)
        return True

    with (
        patch(f"{PRODUCER_MODULE}._pick_canned_clip", return_value=canned_clip),
        patch(f"{PRODUCER_MODULE}._probe_segment_duration", return_value=6.2),
        patch(f"{PRODUCER_MODULE}.select_norm_cache_rescue", return_value=None),
    ):
        ok = await producer._queue_drain_recovery_bridge(_reject_starter, state, config)

    assert ok is True
    assert len(rejected) == 1
    assert rejected[0].type is SegmentType.MUSIC
    assert [segment.path for segment in queued] == [canned_clip]
    assert list(state.played_tracks) == []
    assert state.music_admission_reservations == {}
    assert [(event["bridge_type"], event["source"]) for event in state.bridge_events] == [("drain", "canned")]


@pytest.mark.asyncio
async def test_starter_bridge_preserves_pin_and_uses_starter_from_mixed_pool(tmp_path):
    """Recovery may use starter media without consuming a later operator pin."""
    from mammamiradio.scheduling import producer

    state = _make_starter_state()
    pinned = Track(
        title="Pinned Local Song",
        artist="Local Artist",
        duration_ms=190_000,
        source="local",
    )
    state.playlist.append(pinned)
    state.playlist_revision += 1
    state.set_pinned_track(pinned)
    pinned_revision = state.pinned_track_revision
    state._sync_starter_cycle()
    starter = next(track for track in state.playlist if track.cache_key == state.starter_lap_order[0])
    rendered_path = tmp_path / "starter.mp3"
    rendered_path.write_bytes(b"verified starter")
    rendered = producer.RenderedMusicTrack(
        track=starter,
        path=rendered_path,
        cache_path=rendered_path,
        cache_hit=True,
    )
    queued: list[Segment] = []

    async def _accept(segment: Segment, *, stale_check=None, admission_callback=None, **_kwargs) -> bool:
        assert stale_check is None or not stale_check()
        if admission_callback is not None:
            admission_callback(segment)
        queued.append(segment)
        return True

    with patch(f"{PRODUCER_MODULE}._render_music_track", new_callable=AsyncMock, return_value=rendered) as render_music:
        ok = await producer._queue_starter_catalog_bridge_segment(
            _accept,
            state,
            _make_config(),
            bridge_type="drain",
            bridge_flag="queue_drain_recovery",
        )

    assert ok is True
    assert render_music.await_args is not None
    assert render_music.await_args.args[0] is starter
    assert [segment.metadata.get("audio_source") for segment in queued] == ["starter"]
    assert state.pinned_track is pinned
    assert state.pinned_track_revision == pinned_revision


@pytest.mark.asyncio
async def test_starter_bridge_asks_the_selector_for_starter_media():
    """Deterministic guard for the restrict_to_source wiring.

    The mixed-pool test above cannot do this job: without the restriction the
    weighted selector still returns a starter most of the time, so deleting the
    argument leaves it green in the large majority of runs.
    """
    from mammamiradio.scheduling import producer

    state = _make_starter_state()
    state.playlist.append(Track(title="Operator Local", artist="Operator", duration_ms=180_000, source="local"))
    state.playlist_revision += 1
    captured: dict = {}

    def _select(*_args, **kwargs):
        captured.update(kwargs)
        return None

    with patch(f"{PRODUCER_MODULE}._select_accepted_music_track", side_effect=_select):
        ok = await producer._queue_starter_catalog_bridge_segment(
            AsyncMock(return_value=True),
            state,
            _make_config(),
            bridge_type="drain",
            bridge_flag="queue_drain_recovery",
        )

    assert ok is False
    assert captured.get("restrict_to_source") == "starter"


@pytest.mark.asyncio
async def test_starter_bridge_declines_when_the_crate_holds_no_starter_media():
    """The restriction emptying the pool must fall through, not raise.

    Reachable on a starter crate the scanner overlaid with locals once the
    operator has per-row-banned every starter. Unlike the parametrized test
    below, this runs the real selector rather than injecting the error.
    """
    from mammamiradio.scheduling import producer

    state = _make_starter_state()
    state.playlist[:] = [Track(title="Operator Local", artist="Operator", duration_ms=180_000, source="local")]
    state.playlist_revision += 1

    with patch(f"{PRODUCER_MODULE}._render_music_track", new_callable=AsyncMock) as render_music:
        ok = await producer._queue_starter_catalog_bridge_segment(
            AsyncMock(return_value=True),
            state,
            _make_config(),
            bridge_type="drain",
            bridge_flag="queue_drain_recovery",
        )

    assert ok is False
    render_music.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "selection_case",
    ["reservation_pending", "runtime_error", "none", "nonstarter"],
)
async def test_starter_bridge_selection_failures_leave_recovery_to_lower_rungs(tmp_path, selection_case):
    """Every no-candidate selector outcome is a clean fallback, not a partial admission."""
    from mammamiradio.scheduling import producer

    state = _make_starter_state()
    config = _make_config()
    config.cache_dir = tmp_path
    config.tmp_dir = tmp_path
    if selection_case == "reservation_pending":
        selector_kwargs = {"side_effect": producer.StarterCycleReservationPendingError("reserved")}
    elif selection_case == "runtime_error":
        selector_kwargs = {"side_effect": RuntimeError("no eligible track")}
    elif selection_case == "none":
        selector_kwargs = {"return_value": None}
    else:
        selector_kwargs = {
            "return_value": Track(
                title="Foreign",
                artist="Source",
                duration_ms=180_000,
                source="local",
            )
        }

    render = AsyncMock()
    with (
        patch(f"{PRODUCER_MODULE}._select_accepted_music_track", **selector_kwargs),
        patch(f"{PRODUCER_MODULE}._render_music_track", render),
    ):
        ok = await producer._queue_starter_catalog_bridge_segment(
            AsyncMock(return_value=True),
            state,
            config,
            bridge_type="drain",
            bridge_flag="queue_drain_recovery",
        )

    assert ok is False
    render.assert_not_awaited()
    assert list(state.played_tracks) == []
    assert state.music_admission_reservations == {}


@pytest.mark.asyncio
@pytest.mark.parametrize("render_case", ["exception", "none"])
async def test_starter_bridge_verification_failures_leave_recovery_to_lower_rungs(tmp_path, render_case):
    """A starter that cannot be verified never becomes queued recovery audio."""
    from mammamiradio.scheduling import producer

    state = _make_starter_state()
    config = _make_config()
    config.cache_dir = tmp_path
    config.tmp_dir = tmp_path
    render_kwargs = (
        {"side_effect": RuntimeError("manifest verification failed")}
        if render_case == "exception"
        else {"return_value": None}
    )
    enqueue = AsyncMock(return_value=True)

    with (
        patch(f"{PRODUCER_MODULE}._select_accepted_music_track", return_value=state.playlist[0]),
        patch(f"{PRODUCER_MODULE}._render_music_track", new_callable=AsyncMock, **render_kwargs),
    ):
        ok = await producer._queue_starter_catalog_bridge_segment(
            enqueue,
            state,
            config,
            bridge_type="drain",
            bridge_flag="queue_drain_recovery",
        )

    assert ok is False
    enqueue.assert_not_awaited()
    assert list(state.played_tracks) == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("mutation", "expected_stale", "expected_queued"),
    [
        ("source", GenerationWasteReason.STALE_SOURCE, False),
        ("playlist_removed", GenerationWasteReason.STALE_PLAYLIST, False),
        ("playlist_retained", None, True),
    ],
)
async def test_starter_bridge_rechecks_source_and_playlist_after_verification(
    tmp_path,
    mutation,
    expected_stale,
    expected_queued,
):
    """Slow verification cannot admit a starter song from a stale rotation."""
    from mammamiradio.scheduling import producer

    state = _make_starter_state()
    config = _make_config()
    config.cache_dir = tmp_path
    config.tmp_dir = tmp_path
    track = state.playlist[0]
    rendered_path = tmp_path / "verified.mp3"
    rendered_path.write_bytes(b"verified starter")
    rendered = producer.RenderedMusicTrack(
        track=track,
        path=rendered_path,
        cache_path=rendered_path,
        cache_hit=True,
    )
    stale_results: list[bool | str | None] = []
    queued: list[Segment] = []

    async def _capture(segment: Segment, *, stale_check=None, admission_callback=None, **_kwargs) -> bool:
        if mutation == "source":
            state.source_revision += 1
        elif mutation == "playlist_removed":
            state.playlist = state.playlist[1:]
            state.playlist_revision += 1
        else:
            state.playlist_revision += 1
        verdict = stale_check() if stale_check is not None else None
        stale_results.append(verdict)
        if verdict:
            return False
        if admission_callback is not None:
            admission_callback(segment)
        queued.append(segment)
        return True

    with (
        patch(f"{PRODUCER_MODULE}._select_accepted_music_track", return_value=track),
        patch(f"{PRODUCER_MODULE}._render_music_track", new_callable=AsyncMock, return_value=rendered),
    ):
        ok = await producer._queue_starter_catalog_bridge_segment(
            _capture,
            state,
            config,
            bridge_type="drain",
            bridge_flag="queue_drain_recovery",
        )

    assert stale_results == [expected_stale]
    assert ok is expected_queued
    assert bool(queued) is expected_queued
    assert bool(state.played_tracks) is expected_queued


@pytest.mark.asyncio
async def test_drain_bridge_rearms_canned_fallback_after_starter_verification_turns_stale(tmp_path):
    """A continuity cut during starter verification rejects only that rung."""
    from mammamiradio.scheduling import producer

    state = _make_starter_state()
    config = _make_config()
    config.cache_dir = tmp_path
    config.tmp_dir = tmp_path
    track = state.playlist[0]
    rendered_path = tmp_path / "verified.mp3"
    rendered_path.write_bytes(b"verified starter")
    rendered = producer.RenderedMusicTrack(
        track=track,
        path=rendered_path,
        cache_path=rendered_path,
        cache_hit=True,
    )
    canned_clip = tmp_path / "canned.mp3"
    canned_clip.write_bytes(b"canned")
    stale_results: list[bool | str | None] = []
    queued: list[Segment] = []

    async def _capture(segment: Segment, *, stale_check=None, **_kwargs) -> bool:
        if segment.metadata.get("audio_source") == "starter":
            state.continuity_epoch += 1
        verdict = stale_check() if stale_check is not None else None
        stale_results.append(verdict)
        if verdict:
            return False
        queued.append(segment)
        return True

    with (
        patch(f"{PRODUCER_MODULE}.select_norm_cache_rescue", return_value=None),
        patch(f"{PRODUCER_MODULE}._pick_canned_clip", return_value=canned_clip),
        patch(f"{PRODUCER_MODULE}._probe_segment_duration", return_value=4.4),
        patch(f"{PRODUCER_MODULE}._select_accepted_music_track", return_value=track),
        patch(f"{PRODUCER_MODULE}._render_music_track", new_callable=AsyncMock, return_value=rendered),
    ):
        ok = await producer._queue_drain_recovery_bridge(_capture, state, config)

    assert ok is True
    assert stale_results == [GenerationWasteReason.STALE_CONTINUITY, None]
    assert [segment.path for segment in queued] == [canned_clip]
    assert [(event["bridge_type"], event["source"]) for event in state.bridge_events] == [("drain", "canned")]


@pytest.mark.asyncio
async def test_urgent_interrupt_seeds_starter_runway_before_first_producer_banter(tmp_path):
    """A purged restart handoff gets starter runway before slow urgent generation."""
    from mammamiradio.scheduling import producer

    state = _make_starter_state()
    config = _make_config()
    config.cache_dir = tmp_path
    config.tmp_dir = tmp_path
    queue: asyncio.Queue[Segment] = asyncio.Queue(maxsize=8)
    restored_path = tmp_path / "restart-handoff.mp3"
    restored_path.write_bytes(b"restored music")
    restored = Segment(
        type=SegmentType.MUSIC,
        path=restored_path,
        duration_sec=180.0,
        metadata={"title": "Restored music", "audio_source": "restart_handoff"},
        ephemeral=False,
    )
    queue.put_nowait(restored)
    state.queued_segments = [producer._queue_shadow_entry(restored)]
    skip_event = asyncio.Event()

    fired = await producer._fire_interrupt(
        state,
        InterruptSpec(directive="Safety moment. React now.", urgency="urgent", cooldown=60),
        queue,
        skip_event,
        bridge_tmp_dir=tmp_path,
    )

    assert fired is True
    assert queue.empty()
    assert state.segments_produced == 0
    assert state.urgent_interrupt_drained_audio is True
    assert state.interrupt_slot == producer._DEMO_ASSETS_DIR / "recovery" / "emergency_tone.mp3"

    track = state.playlist[0]
    rendered_path = tmp_path / "starter-runway.mp3"
    rendered_path.write_bytes(b"starter runway")
    rendered = producer.RenderedMusicTrack(
        track=track,
        path=rendered_path,
        cache_path=rendered_path,
        cache_hit=True,
    )
    render_started = asyncio.Event()
    render_release = asyncio.Event()

    async def _slow_urgent_banter(*_args, **_kwargs):
        render_started.set()
        await render_release.wait()
        return [(config.hosts[0], "Avviso urgente.")], BanterCommit()

    producer_task = None
    try:
        with (
            patch(f"{PRODUCER_MODULE}.select_norm_cache_rescue", return_value=None),
            patch(f"{PRODUCER_MODULE}._select_accepted_music_track", return_value=track),
            patch(f"{PRODUCER_MODULE}._render_music_track", new_callable=AsyncMock, return_value=rendered),
            patch(f"{SCRIPTWRITER_MODULE}.has_script_llm", return_value=True),
            patch(f"{SCRIPTWRITER_MODULE}.write_banter", new_callable=AsyncMock, side_effect=_slow_urgent_banter),
            patch(f"{PRODUCER_MODULE}.fetch_home_context", new_callable=AsyncMock),
        ):
            producer_task = asyncio.create_task(run_producer(queue, state, config, skip_event=skip_event))
            await asyncio.wait_for(render_started.wait(), timeout=3.0)

            queued = list(queue._queue)
            assert len(queued) == 1
            assert queued[0].metadata.get("audio_source") == "starter"
            assert queued[0].metadata.get("queue_drain_recovery") is True
            assert state.interrupt_slot == producer._DEMO_ASSETS_DIR / "recovery" / "emergency_tone.mp3"
    finally:
        if producer_task is not None:
            producer_task.cancel()
            render_release.set()
            await asyncio.gather(producer_task, return_exceptions=True)


@pytest.mark.asyncio
async def test_urgent_interrupt_does_not_reuse_an_older_purge_for_drain_recovery(tmp_path):
    """An empty interrupt cannot turn cumulative discard history into a fresh drain."""
    from mammamiradio.scheduling import producer

    state = _make_starter_state()
    config = _make_config()
    config.cache_dir = tmp_path
    config.tmp_dir = tmp_path
    queue: asyncio.Queue[Segment] = asyncio.Queue(maxsize=8)
    buffered_path = tmp_path / "buffered.mp3"
    buffered_path.write_bytes(b"buffered music")
    buffered = Segment(type=SegmentType.MUSIC, path=buffered_path, duration_sec=180.0)
    queue.put_nowait(buffered)
    state.queued_segments = [producer._queue_shadow_entry(buffered)]

    assert await producer._fire_interrupt(
        state,
        InterruptSpec(directive="First safety moment.", urgency="urgent", cooldown=60),
        queue,
        None,
    )
    assert state.urgent_interrupt_drained_audio is True
    assert await producer._fire_interrupt(
        state,
        InterruptSpec(directive="Second safety moment.", urgency="urgent", cooldown=60),
        queue,
        None,
    )

    assert state.discard_by_reason[GenerationWasteReason.INTERRUPT] == 1
    assert state.urgent_interrupt_drained_audio is False

    render_started = asyncio.Event()
    render_release = asyncio.Event()

    async def _slow_urgent_banter(*_args, **_kwargs):
        render_started.set()
        await render_release.wait()
        return [(config.hosts[0], "Avviso urgente.")], BanterCommit()

    bridge = AsyncMock(return_value=True)
    producer_task = None
    try:
        with (
            patch(f"{PRODUCER_MODULE}._queue_drain_recovery_bridge", bridge),
            patch(f"{SCRIPTWRITER_MODULE}.has_script_llm", return_value=True),
            patch(f"{SCRIPTWRITER_MODULE}.write_banter", new_callable=AsyncMock, side_effect=_slow_urgent_banter),
            patch(f"{PRODUCER_MODULE}.fetch_home_context", new_callable=AsyncMock),
        ):
            producer_task = asyncio.create_task(run_producer(queue, state, config))
            await asyncio.wait_for(render_started.wait(), timeout=3.0)
            bridge.assert_not_awaited()
    finally:
        if producer_task is not None:
            producer_task.cancel()
            render_release.set()
            await asyncio.gather(producer_task, return_exceptions=True)


@pytest.mark.asyncio
async def test_resume_bridge_music_runway_queues_only_canned_clip_when_cache_cold(tmp_path):
    """music_runway=True with a cold norm cache still queues just the canned clip."""
    from mammamiradio.scheduling import producer

    state = _make_starter_state()
    config = _make_config()
    config.cache_dir = tmp_path
    config.tmp_dir = tmp_path
    canned_clip = tmp_path / "canned.mp3"
    canned_clip.write_bytes(b"fake audio" * 256)
    queued: list[Segment] = []

    async def _capture(segment: Segment, **_kwargs) -> bool:
        queued.append(segment)
        return True

    with (
        patch(f"{PRODUCER_MODULE}._pick_canned_clip", return_value=canned_clip),
        patch(f"{PRODUCER_MODULE}._probe_segment_duration", return_value=8.0),
        patch(f"{PRODUCER_MODULE}.select_norm_cache_rescue", return_value=None),
    ):
        ok = await producer._queue_continuity_bridge(
            _capture,
            state,
            config,
            bridge_type="resume",
            bridge_flag="resume_bridge",
            canned_title="Resume bridge",
            music_runway=True,
        )

    assert ok is True
    assert [seg.path for seg in queued] == [canned_clip]
    assert state.bridge_events[-1]["bridge_type"] == "resume"
    assert state.bridge_events[-1]["source"] == "canned"


@pytest.mark.asyncio
async def test_idle_bridge_music_runway_queues_only_canned_clip_when_cache_cold(tmp_path):
    """music_runway=True with a cold norm cache still queues just the canned clip."""
    from mammamiradio.scheduling import producer

    state = _make_starter_state()
    config = _make_config()
    config.cache_dir = tmp_path
    config.tmp_dir = tmp_path
    canned_clip = tmp_path / "canned.mp3"
    canned_clip.write_bytes(b"fake audio" * 256)
    queued: list[Segment] = []

    async def _capture(segment: Segment, **_kwargs) -> bool:
        queued.append(segment)
        return True

    with (
        patch(f"{PRODUCER_MODULE}._pick_canned_clip", return_value=canned_clip),
        patch(f"{PRODUCER_MODULE}._probe_segment_duration", return_value=8.0),
        patch(f"{PRODUCER_MODULE}.select_norm_cache_rescue", return_value=None),
    ):
        ok = await producer._queue_continuity_bridge(
            _capture,
            state,
            config,
            bridge_type="idle",
            bridge_flag="idle_bridge",
            canned_title="Station warm-up",
            canned_metadata={"warmup": True, "rescue": True},
            music_runway=True,
        )

    assert ok is True
    assert [seg.path for seg in queued] == [canned_clip]
    assert state.bridge_events[-1]["bridge_type"] == "idle"
    assert state.bridge_events[-1]["source"] == "canned"


@pytest.mark.asyncio
async def test_continuity_bridge_falls_back_to_clip_when_cache_music_cannot_enqueue(tmp_path, caplog):
    """A rejected music enqueue (e.g. a full queue) drops to the packaged clip.

    Music is tried first now, so a rejection there must not fail the bridge and
    must not leave the listener with nothing — the clip is the rung below it, and
    exactly one bridge fire is recorded, naming what actually aired.
    """
    from mammamiradio.scheduling import producer

    state = _make_state()
    config = _make_config()
    config.cache_dir = tmp_path
    config.tmp_dir = tmp_path
    canned_clip = tmp_path / "canned.mp3"
    canned_clip.write_bytes(b"fake audio" * 256)
    norm_file = tmp_path / "norm_resume_runway.mp3"
    norm_file.write_bytes(b"pre-normalized resume runway")
    queued: list[Segment] = []
    rejected: list[Segment] = []

    async def _reject_music(segment: Segment, **_kwargs) -> bool:
        if segment.type is SegmentType.MUSIC:
            rejected.append(segment)
            return False
        queued.append(segment)
        return True

    caplog.set_level(logging.INFO, logger="mammamiradio.scheduling.producer")
    with (
        patch(f"{PRODUCER_MODULE}._pick_canned_clip", return_value=canned_clip),
        patch(f"{PRODUCER_MODULE}._probe_segment_duration", return_value=8.0),
        patch(f"{PRODUCER_MODULE}.select_norm_cache_rescue", return_value=norm_file),
    ):
        ok = await producer._queue_continuity_bridge(
            _reject_music,
            state,
            config,
            bridge_type="resume",
            bridge_flag="resume_bridge",
            canned_title="Resume bridge",
            music_runway=True,
        )

    assert ok is True
    assert [seg.path for seg in rejected] == [norm_file]
    assert [seg.path for seg in queued] == [canned_clip]
    assert state.bridge_fires_total == 1
    assert state.bridge_events[-1]["bridge_type"] == "resume"
    assert state.bridge_events[-1]["source"] == "canned"
    # The log must NOT claim "nothing eligible": this test found an eligible
    # candidate and had it refused at enqueue. Cause-neutral wording only.
    assert any("no cache music queued behind the canned clip" in record.message for record in caplog.records)
    assert not any("found nothing eligible" in record.message for record in caplog.records)


# ---------------------------------------------------------------------------
# P0: hot-reload import refactor invariants
# ---------------------------------------------------------------------------


def test_producer_imports_scriptwriter_as_module() -> None:
    """producer.py must import scriptwriter as a module object, not via name binding.

    This is the P0 invariant for hot-reload: importlib.reload(mammamiradio.scriptwriter)
    only takes effect if producer.py accesses functions via the module reference (_sw.*).
    Name-bound imports (from ... import fn) hold stale references after reload.
    """
    import mammamiradio.hosts.scriptwriter as _sw_mod
    import mammamiradio.scheduling.producer as _prod_mod

    assert hasattr(_prod_mod, "_sw"), (
        "producer.py must expose '_sw' (import mammamiradio.hosts.scriptwriter as _sw). "
        "Name-bound imports break hot-reload."
    )
    assert _prod_mod._sw is _sw_mod, "producer._sw must be the same object as mammamiradio.scriptwriter module."


def test_write_banter_resolves_via_module_after_reload() -> None:
    """After importlib.reload, _sw.write_banter must resolve to the new function body.

    This verifies that the module-reference import pattern makes hot-reload effective.
    """
    import importlib

    import mammamiradio.hosts.scriptwriter as _sw_mod
    import mammamiradio.scheduling.producer as _prod_mod

    original_fn = _sw_mod.write_banter

    # Reload the module
    importlib.reload(_sw_mod)

    # producer._sw is the same module object — its attributes now point to new functions
    assert _prod_mod._sw.write_banter is _sw_mod.write_banter, (
        "_sw.write_banter should resolve to the reloaded function via the module reference."
    )

    # Cleanup: restore original (module is now reloaded but functions are equivalent)
    _ = original_fn  # referenced to avoid unused-variable lint


# ---------------------------------------------------------------------------
# Resume bridge — restores coverage a past refactor removed
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_forced_resume_bridge_queues_cache_music_without_a_canned_preamble(tmp_path):
    """Resuming a stopped session goes straight into cached music when one is warm."""
    state = _make_state()
    state.session_stopped = True
    state.force_recovery_active = True  # only explicit forced start delegates recovery
    config = _make_config()
    config.cache_dir = tmp_path
    config.tmp_dir = tmp_path
    queue: asyncio.Queue[Segment] = asyncio.Queue(maxsize=8)

    canned_clip = tmp_path / "canned.mp3"
    canned_clip.write_bytes(b"fake audio" * 256)
    norm_file = tmp_path / "norm_resume_runway.mp3"
    norm_file.write_bytes(b"pre-normalized resume runway")
    save_track_metadata(norm_file, title="Resume Runway", artist="Runway Artist", source_kind="local")

    with (
        patch(f"{PRODUCER_MODULE}._pick_canned_clip", return_value=canned_clip),
        patch(f"{PRODUCER_MODULE}._probe_segment_duration", return_value=8.0),
    ):
        task = asyncio.create_task(run_producer(queue, state, config))
        try:
            await asyncio.sleep(0.05)
            state.session_stopped = False
            deadline = asyncio.get_event_loop().time() + 3.0
            while queue.qsize() < 1:
                if asyncio.get_event_loop().time() > deadline:
                    raise TimeoutError("Resume bridge did not queue cached music")
                await asyncio.sleep(0.05)
        finally:
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass

    runway = queue.get_nowait()
    assert queue.empty(), "the packaged clip must not ride in front of cached music"
    assert runway.type == SegmentType.MUSIC
    assert runway.path == norm_file
    assert runway.metadata.get("resume_bridge") is True
    assert runway.metadata.get("audio_source") == "norm_cache"
    assert runway.metadata.get("title") == "Resume Runway"
    assert runway.metadata.get("artist") == "Runway Artist"
    assert [row["id"] for row in state.queued_segments] == [runway.metadata["queue_id"]]
    assert [row["label"] for row in state.queued_segments] == ["Resume Runway"]
    # #547: the bridge itself is recorded once for observability.
    assert state.bridge_fires_total >= 1
    last = state.bridge_events[-1]
    assert (last["bridge_type"], last["source"]) == ("resume", "norm_cache")


@pytest.mark.asyncio
async def test_forced_resume_bridge_falls_back_to_norm_cache_when_no_canned_clips(tmp_path):
    """When no canned clips exist, the bridge seeds the first pre-normalized track
    from cache_dir so the queue isn't empty after resume."""
    state = _make_state()
    state.session_stopped = True
    state.force_recovery_active = True  # only explicit forced start delegates recovery
    config = _make_config()
    config.cache_dir = tmp_path
    config.tmp_dir = tmp_path
    queue: asyncio.Queue[Segment] = asyncio.Queue(maxsize=8)

    norm_file = tmp_path / "norm_abc123.mp3"
    norm_file.write_bytes(b"pre-normalized audio")
    # Title deliberately UNLIKE humanize_norm_filename("norm_abc123.mp3") ("Abc123"),
    # so this asserts the sidecar branch was taken. With a matching title the test
    # passes identically whether or not a title-only sidecar is readable at all.
    save_track_metadata(norm_file, title="Salvatore On Everything", artist="", source_kind="local")

    with patch(f"{PRODUCER_MODULE}._pick_canned_clip", return_value=None):
        task = asyncio.create_task(run_producer(queue, state, config))
        try:
            await asyncio.sleep(0.05)
            state.session_stopped = False
            deadline = asyncio.get_event_loop().time() + 3.0
            while queue.empty():
                if asyncio.get_event_loop().time() > deadline:
                    raise TimeoutError("Norm-cache resume bridge did not queue a segment")
                await asyncio.sleep(0.05)
        finally:
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass

    seg = queue.get_nowait()
    assert seg.type == SegmentType.MUSIC
    assert seg.metadata.get("resume_bridge") is True
    assert seg.metadata.get("audio_source") == "norm_cache"
    assert seg.path == norm_file
    assert seg.duration_sec > 0
    assert seg.metadata.get("duration_ms") == round(seg.duration_sec * 1000)
    assert seg.metadata.get("title") == "Salvatore On Everything"
    assert seg.metadata.get("artist") == ""
    # #547: the norm-cache resume bridge fire is recorded.
    assert state.bridge_fires_total >= 1
    last = state.bridge_events[-1]
    assert (last["bridge_type"], last["source"]) == ("resume", "norm_cache")


@pytest.mark.asyncio
async def test_forced_resume_bridge_uses_norm_sidecar_metadata_when_available(tmp_path):
    """Resume bridge should restore title and artist from the norm-cache sidecar."""
    state = _make_state()
    state.session_stopped = True
    state.force_recovery_active = True  # only explicit forced start delegates recovery
    config = _make_config()
    config.cache_dir = tmp_path
    config.tmp_dir = tmp_path
    queue: asyncio.Queue[Segment] = asyncio.Queue(maxsize=8)

    norm_file = tmp_path / "norm_rescue_track_192k.mp3"
    norm_file.write_bytes(b"pre-normalized audio")
    save_track_metadata(norm_file, title="Sogno Americano", artist="Artie 5ive", source_kind="local")

    with patch(f"{PRODUCER_MODULE}._pick_canned_clip", return_value=None):
        task = asyncio.create_task(run_producer(queue, state, config))
        try:
            await asyncio.sleep(0.05)
            state.session_stopped = False
            deadline = asyncio.get_event_loop().time() + 3.0
            while queue.empty():
                if asyncio.get_event_loop().time() > deadline:
                    raise TimeoutError("Norm-cache resume bridge did not queue a segment")
                await asyncio.sleep(0.05)
        finally:
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass

    seg = queue.get_nowait()
    assert seg.metadata.get("resume_bridge") is True
    assert seg.duration_sec > 0
    assert seg.metadata.get("duration_ms") == round(seg.duration_sec * 1000)
    assert seg.metadata.get("title") == "Sogno Americano"
    assert seg.metadata.get("artist") == "Artie 5ive"


@pytest.mark.asyncio
async def test_forced_resume_bridge_uses_emergency_tone_when_no_canned_clips_and_empty_norm_cache(tmp_path):
    """When neither canned clips nor pre-normalized files exist, the bridge is a
    generated rescue tone so the resumed session does not wait on real content."""
    state = _make_state()
    state.session_stopped = True
    state.force_recovery_active = True  # only explicit forced start delegates recovery
    config = _make_config()
    config.cache_dir = tmp_path
    config.tmp_dir = tmp_path
    queue: asyncio.Queue[Segment] = asyncio.Queue(maxsize=8)

    with patch(f"{PRODUCER_MODULE}._pick_canned_clip", return_value=None):
        task = asyncio.create_task(run_producer(queue, state, config))
        try:
            await asyncio.sleep(0.05)
            state.session_stopped = False
            deadline = asyncio.get_event_loop().time() + 3.0
            while queue.empty():
                if asyncio.get_event_loop().time() > deadline:
                    raise TimeoutError("Resume emergency bridge did not queue a segment")
                await asyncio.sleep(0.05)
        finally:
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass

    seg = queue.get_nowait()
    assert seg.type == SegmentType.MUSIC
    assert seg.metadata.get("resume_bridge") is True
    assert seg.metadata.get("rescue") is True
    assert seg.metadata.get("audio_source") == "emergency_tone"
    assert seg.ephemeral is False
    assert seg.path.name == "emergency_tone.mp3"
    assert seg.duration_sec == 2.0
    assert seg.metadata["duration_ms"] == 2000
    assert state.bridge_fires_total >= 1
    last = state.bridge_events[-1]
    assert (last["bridge_type"], last["source"]) == ("resume", "emergency_tone")


@pytest.mark.asyncio
async def test_forced_resume_bridge_never_airs_a_banned_norm_cache_song_after_restart(tmp_path):
    """Audio-delivery Scenario 3 (post-restart): a banned song must not re-air even
    through the norm-cache resume bridge. The only cached file on disk is banned, so
    the rescue selector returns None and the bridge falls through to emergency tone
    instead. (The selector itself is unit-tested both ways in tests/audio/test_norm_cache.py;
    this proves the blocklist filter composes with the producer's bridge guard end to end.)"""
    state = _make_state()
    state.session_stopped = True
    state.force_recovery_active = True  # only explicit forced start delegates recovery
    state.blocklist = {("alex warren", "ordinary"): {"display": "Alex Warren - Ordinary"}}
    config = _make_config()
    config.cache_dir = tmp_path
    config.tmp_dir = tmp_path
    queue: asyncio.Queue[Segment] = asyncio.Queue(maxsize=8)

    banned_file = tmp_path / "norm_banned.mp3"
    banned_file.write_bytes(b"pre-normalized banned audio")
    save_track_metadata(banned_file, title="Ordinary", artist="Alex Warren")

    def _fake_tone(path: Path, *_args, **_kwargs):
        path.write_bytes(b"tone")
        return path

    with (
        patch(f"{PRODUCER_MODULE}._pick_canned_clip", return_value=None),
        patch(f"{PRODUCER_MODULE}.generate_tone", side_effect=_fake_tone),
    ):
        task = asyncio.create_task(run_producer(queue, state, config))
        try:
            await asyncio.sleep(0.05)
            state.session_stopped = False
            deadline = asyncio.get_event_loop().time() + 3.0
            while queue.empty():
                if asyncio.get_event_loop().time() > deadline:
                    raise TimeoutError("Resume emergency bridge did not queue a segment")
                await asyncio.sleep(0.05)
        finally:
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass

    # The banned norm file must never have been queued, and no resume bridge may
    # have fired off the norm cache (the only file there was banned).
    queued = []
    while not queue.empty():
        queued.append(queue.get_nowait())
    assert all(seg.path != banned_file for seg in queued)
    assert any(seg.metadata.get("audio_source") == "emergency_tone" for seg in queued)
    assert any(seg.duration_sec == 2.0 for seg in queued)
    assert all(
        not (ev.get("bridge_type") == "resume" and ev.get("source") == "norm_cache") for ev in state.bridge_events
    )
    assert any(ev.get("bridge_type") == "resume" and ev.get("source") == "emergency_tone" for ev in state.bridge_events)


@pytest.mark.asyncio
async def test_idle_bridge_falls_back_to_norm_cache_when_no_canned_clips(tmp_path):
    """When a listener reconnects after idle and no canned clips exist, the idle
    bridge seeds a recent-aware pre-normalized track from cache_dir."""
    state = _make_state()
    state.listeners_active = 0
    state.stream_log.append(
        SegmentLogEntry(
            type=SegmentType.MUSIC.value,
            label="Alex Warren - Ordinary",
            metadata={"title": "Ordinary", "artist": "Alex Warren"},
        )
    )
    config = _make_config()
    config.cache_dir = tmp_path
    config.tmp_dir = tmp_path
    queue: asyncio.Queue[Segment] = asyncio.Queue(maxsize=8)

    recent_norm_file = tmp_path / "norm_aaa_ordinary.mp3"
    recent_norm_file.write_bytes(b"pre-normalized current idle audio")
    save_track_metadata(recent_norm_file, title="Ordinary", artist="Alex Warren", source_kind="local")
    norm_file = tmp_path / "norm_idle123.mp3"
    norm_file.write_bytes(b"pre-normalized idle audio")
    save_track_metadata(norm_file, title="Idle123", artist="", source_kind="local")

    with (
        patch(f"{PRODUCER_MODULE}._pick_canned_clip", return_value=None),
        patch("mammamiradio.audio.norm_cache.random.choice", side_effect=lambda items: items[0]),
    ):
        task = asyncio.create_task(run_producer(queue, state, config))
        try:
            await asyncio.sleep(0.15)
            state.listeners_active = 1
            deadline = asyncio.get_event_loop().time() + 3.0
            while queue.empty():
                if asyncio.get_event_loop().time() > deadline:
                    raise TimeoutError("Idle norm-cache bridge did not queue a segment")
                await asyncio.sleep(0.05)
        finally:
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass

    seg = queue.get_nowait()
    assert seg.type == SegmentType.MUSIC
    assert seg.metadata.get("idle_bridge") is True
    assert seg.metadata.get("audio_source") == "norm_cache"
    assert seg.path == norm_file
    assert seg.duration_sec > 0
    assert seg.metadata.get("duration_ms") == round(seg.duration_sec * 1000)
    assert seg.metadata.get("title") == "Idle123"
    assert seg.metadata.get("artist") == ""
    # #547: the norm-cache idle bridge fire is recorded.
    assert state.bridge_fires_total >= 1
    last = state.bridge_events[-1]
    assert (last["bridge_type"], last["source"]) == ("idle", "norm_cache")


@pytest.mark.asyncio
async def test_idle_bridge_uses_norm_sidecar_metadata_when_available(tmp_path):
    """Idle bridge should restore title and artist from the norm-cache sidecar."""
    state = _make_state()
    state.listeners_active = 0
    config = _make_config()
    config.cache_dir = tmp_path
    config.tmp_dir = tmp_path
    queue: asyncio.Queue[Segment] = asyncio.Queue(maxsize=8)

    norm_file = tmp_path / "norm_idle_rescue_track_192k.mp3"
    norm_file.write_bytes(b"pre-normalized idle audio")
    save_track_metadata(
        norm_file,
        title="Musica Leggera",
        artist="Colapesce Dimartino",
        source_kind="local",
    )

    with patch(f"{PRODUCER_MODULE}._pick_canned_clip", return_value=None):
        task = asyncio.create_task(run_producer(queue, state, config))
        try:
            await asyncio.sleep(0.15)
            state.listeners_active = 1
            deadline = asyncio.get_event_loop().time() + 3.0
            while queue.empty():
                if asyncio.get_event_loop().time() > deadline:
                    raise TimeoutError("Idle norm-cache bridge did not queue a segment")
                await asyncio.sleep(0.05)
        finally:
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass

    seg = queue.get_nowait()
    assert seg.metadata.get("idle_bridge") is True
    assert seg.duration_sec > 0
    assert seg.metadata.get("duration_ms") == round(seg.duration_sec * 1000)
    assert seg.metadata.get("title") == "Musica Leggera"
    assert seg.metadata.get("artist") == "Colapesce Dimartino"


@pytest.mark.asyncio
async def test_idle_bridge_uses_emergency_tone_when_no_canned_clips_and_empty_norm_cache(tmp_path):
    """When a listener reconnects after idle and no instant audio source exists,
    the idle bridge queues an emergency tone instead of waiting on production."""
    state = _make_state()
    state.listeners_active = 0
    config = _make_config()
    config.cache_dir = tmp_path
    config.tmp_dir = tmp_path
    queue: asyncio.Queue[Segment] = asyncio.Queue(maxsize=8)

    with patch(f"{PRODUCER_MODULE}._pick_canned_clip", return_value=None):
        task = asyncio.create_task(run_producer(queue, state, config))
        try:
            await asyncio.sleep(0.15)
            state.listeners_active = 1
            deadline = asyncio.get_event_loop().time() + 3.0
            while queue.empty():
                if asyncio.get_event_loop().time() > deadline:
                    raise TimeoutError("Idle emergency bridge did not queue a segment")
                await asyncio.sleep(0.05)
        finally:
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass

    seg = queue.get_nowait()
    assert seg.type == SegmentType.MUSIC
    assert seg.metadata.get("idle_bridge") is True
    assert seg.metadata.get("rescue") is True
    assert seg.metadata.get("audio_source") == "emergency_tone"
    assert seg.path.name == "emergency_tone.mp3"
    assert seg.ephemeral is False
    assert seg.duration_sec == 2.0
    assert seg.metadata["duration_ms"] == 2000
    assert state.bridge_fires_total >= 1
    last = state.bridge_events[-1]
    assert (last["bridge_type"], last["source"]) == ("idle", "emergency_tone")


@pytest.mark.asyncio
async def test_forced_resume_bridge_skipped_when_queue_already_has_items(tmp_path):
    """The resume bridge must NOT queue an additional segment when the queue is
    already non-empty. Seeding into a non-empty queue would cause duplicate audio."""
    state = _make_state()
    state.session_stopped = True
    state.force_recovery_active = True  # only explicit forced start delegates recovery
    config = _make_config()
    config.cache_dir = tmp_path
    config.tmp_dir = tmp_path
    queue: asyncio.Queue[Segment] = asyncio.Queue(maxsize=8)

    canned_clip = tmp_path / "canned.mp3"
    canned_clip.write_bytes(b"fake audio")

    pre_existing = Segment(
        type=SegmentType.BANTER,
        path=canned_clip,
        metadata={"type": "banter", "pre_existing": True},
    )
    queue.put_nowait(pre_existing)

    with patch(f"{PRODUCER_MODULE}._pick_canned_clip", return_value=canned_clip):
        task = asyncio.create_task(run_producer(queue, state, config))
        try:
            await asyncio.sleep(0.05)
            state.session_stopped = False
            # Wait long enough for the producer's 1s sleep to complete and check
            # queue.empty() == False (bridge skipped path).
            await asyncio.sleep(1.5)
        finally:
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass

    assert queue.qsize() == 1
    seg = queue.get_nowait()
    assert seg.metadata.get("pre_existing") is True


@pytest.mark.asyncio
async def test_forced_resume_bridge_skips_first_sorted_norm_file_when_current_or_recent(tmp_path):
    """When multiple pre-normalized files exist, resume avoids the current/recent
    song instead of blindly seeding the first sorted cache file."""
    state = _make_state()
    state.session_stopped = True
    state.force_recovery_active = True  # only explicit forced start delegates recovery
    state.now_streaming = {
        "type": "music",
        "label": "Alex Warren - Ordinary",
        "metadata": {"title": "Ordinary", "artist": "Alex Warren"},
    }
    config = _make_config()
    config.cache_dir = tmp_path
    config.tmp_dir = tmp_path
    queue: asyncio.Queue[Segment] = asyncio.Queue(maxsize=8)

    norm_aaa = tmp_path / "norm_aaa_ordinary.mp3"
    norm_aaa.write_bytes(b"first sorted current file")
    save_track_metadata(norm_aaa, title="Ordinary", artist="Alex Warren", source_kind="local")
    norm_mmm = tmp_path / "norm_mmm_alt.mp3"
    norm_mmm.write_bytes(b"middle alternative file")
    save_track_metadata(
        norm_mmm,
        title="Musica Leggera",
        artist="Colapesce Dimartino",
        source_kind="local",
    )
    norm_zzz = tmp_path / "norm_zzz_alt.mp3"
    norm_zzz.write_bytes(b"last alternative file")
    save_track_metadata(norm_zzz, title="A far l amore", artist="Raffaella Carra", source_kind="local")

    with (
        patch(f"{PRODUCER_MODULE}._pick_canned_clip", return_value=None),
        patch("mammamiradio.audio.norm_cache.random.choice", side_effect=lambda items: items[0]),
    ):
        task = asyncio.create_task(run_producer(queue, state, config))
        try:
            await asyncio.sleep(0.05)
            state.session_stopped = False
            deadline = asyncio.get_event_loop().time() + 3.0
            while queue.empty():
                if asyncio.get_event_loop().time() > deadline:
                    raise TimeoutError("Resume bridge did not queue a segment")
                await asyncio.sleep(0.05)
        finally:
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass

    seg = queue.get_nowait()
    assert seg.path == norm_mmm
    assert seg.metadata.get("resume_bridge") is True
    assert seg.metadata.get("title") == "Musica Leggera"
    assert seg.metadata.get("artist") == "Colapesce Dimartino"


@pytest.mark.asyncio
async def test_post_restart_forced_resume_still_seeds_recovery(tmp_path):
    """A restored stopped session still supports explicit forced recovery."""
    state = _make_state()
    state.session_stopped = True
    state.force_recovery_active = True
    config = _make_config()
    config.cache_dir = tmp_path
    config.tmp_dir = tmp_path
    queue: asyncio.Queue[Segment] = asyncio.Queue(maxsize=8)

    norm_file = tmp_path / "norm_startup.mp3"
    norm_file.write_bytes(b"startup track")
    save_track_metadata(norm_file, title="Startup", artist="", source_kind="local")

    with patch(f"{PRODUCER_MODULE}._pick_canned_clip", return_value=None):
        task = asyncio.create_task(run_producer(queue, state, config))
        try:
            await asyncio.sleep(0.05)
            state.session_stopped = False
            deadline = asyncio.get_event_loop().time() + 3.0
            while queue.empty():
                if asyncio.get_event_loop().time() > deadline:
                    raise TimeoutError("Forced recovery did not queue audio after restart")
                await asyncio.sleep(0.05)
        finally:
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass

    seg = queue.get_nowait()
    assert seg.metadata.get("resume_bridge") is True
    assert seg.path == norm_file
    assert seg.metadata["clip_audio_class"] == "unknown"


class TestBanterHosts:
    """Who spoke, for the v1 contract's ``now_playing.host``.

    A consumer that receives no host falls back to the full configured roster,
    which credits hosts who were never in the exchange. The guest host ships on by
    default and was being named on every break in Music Assistant.
    """

    def test_lists_only_hosts_present_in_the_script(self):
        from mammamiradio.scheduling.producer import _banter_hosts

        # Hans Günther is on the roster but silent in this exchange.
        script = [{"host": "Marco del bar", "text": "a"}, {"host": "Nonna Giulia", "text": "b"}]
        roster = ["Marco del bar", "Nonna Giulia", "Hans Günther"]

        assert _banter_hosts(script, roster) == ["Marco del bar", "Nonna Giulia"]

    def test_deduplicates_and_pins_roster_order(self):
        from mammamiradio.scheduling.producer import _banter_hosts

        script = [{"host": "Giulia", "text": "a"}, {"host": "Marco", "text": "b"}, {"host": "Giulia", "text": "c"}]

        assert _banter_hosts(script, ["Marco", "Giulia"]) == ["Marco", "Giulia"]

    def test_names_a_solo_speaker_only(self):
        from mammamiradio.scheduling.producer import _banter_hosts

        assert _banter_hosts([{"host": "Giulia", "text": "a"}], ["Marco", "Giulia"]) == ["Giulia"]

    def test_no_script_claims_nobody(self):
        from mammamiradio.scheduling.producer import _banter_hosts

        assert _banter_hosts(None, ["Marco"]) == []
        assert _banter_hosts([], ["Marco"]) == []
        assert _banter_hosts([{"text": "no host key"}], ["Marco"]) == []

    def test_keeps_every_speaker_past_the_titles_two_name_cap(self):
        from mammamiradio.scheduling.producer import _banter_hosts, _banter_title

        script = [{"host": "A", "text": "1"}, {"host": "B", "text": "2"}, {"host": "C", "text": "3"}]

        # The title caps at two for display; attribution must not drop the third speaker.
        assert _banter_title(script, canned=False) == "A & B"
        assert _banter_hosts(script) == ["A", "B", "C"]

    def test_helper_would_return_the_canned_placeholder_host(self):
        """Why the segment builder gates on ``canned`` rather than on the script.

        A canned fallback overwrites ``last_banter_script`` with a synthetic
        "Radio" host, and this helper is purely script-driven, so it would report
        that placeholder as a speaker. The call site must not reach it for canned
        audio; that end is held by
        ``test_fail_closed_tts_producer.py::test_impossible_tts_unavailable_uses_canned_or_propagates_to_recovery``.
        """
        from mammamiradio.scheduling.producer import _banter_hosts

        assert _banter_hosts([{"host": "Radio", "text": "(pre-recorded banter)"}]) == ["Radio"]


class TestBanterTitle:
    """Item #8: BANTER segments must render a meaningful label in queue rows
    rather than the bare segment-type name (e.g., "banter")."""

    def test_single_host_from_script(self):
        from mammamiradio.scheduling.producer import _banter_title

        script = [{"host": "Marco", "text": "ciao"}]
        assert _banter_title(script, canned=False) == "Marco"

    def test_two_unique_hosts_joined(self):
        from mammamiradio.scheduling.producer import _banter_title

        script = [
            {"host": "Marco", "text": "a"},
            {"host": "Luca", "text": "b"},
            {"host": "Marco", "text": "c"},
        ]
        assert _banter_title(script, canned=False) == "Marco & Luca"

    def test_three_hosts_caps_at_two(self):
        from mammamiradio.scheduling.producer import _banter_title

        script = [
            {"host": "A", "text": "1"},
            {"host": "B", "text": "2"},
            {"host": "C", "text": "3"},
        ]
        assert _banter_title(script, canned=False) == "A & B"

    def test_canned_fallback_when_script_empty(self):
        from mammamiradio.scheduling.producer import _banter_title

        assert _banter_title([], canned=True) == "Pre-recorded banter"
        assert _banter_title(None, canned=True) == "Pre-recorded banter"

    def test_canned_wins_over_sentinel_host(self):
        """When the quality-gate rescue path swaps in a canned clip it also
        overwrites `state.last_banter_script` with a synthetic `Radio` host.
        Queue label must reflect the canned nature, not the sentinel host."""
        from mammamiradio.scheduling.producer import _banter_title

        sentinel = [{"host": "Radio", "text": "(pre-recorded banter)"}]
        assert _banter_title(sentinel, canned=True) == "Pre-recorded banter"

    def test_generic_fallback_when_no_signal(self):
        from mammamiradio.scheduling.producer import _banter_title

        assert _banter_title(None, canned=False) == "Banter"
        assert _banter_title([{"text": "no host"}], canned=False) == "Banter"

    def test_host_order_sorts_to_config_order(self):
        """LLM opened with Marco but config lists Giulia first — display shows Giulia & Marco."""
        from mammamiradio.scheduling.producer import _banter_title

        script = [{"host": "Marco", "text": "Ciao"}, {"host": "Giulia", "text": "Benvenuti"}]
        assert _banter_title(script, canned=False, host_order=["Giulia", "Marco"]) == "Giulia & Marco"

    def test_host_not_in_order_sorts_to_end(self):
        """A host absent from host_order still appears, sorted after known hosts."""
        from mammamiradio.scheduling.producer import _banter_title

        script = [{"host": "Giulia", "text": "Ciao"}, {"host": "Unknown", "text": "Hey"}]
        result = _banter_title(script, canned=False, host_order=["Giulia", "Marco"])
        assert result == "Giulia & Unknown"

    def test_host_order_empty_list_falls_back_to_script_order(self):
        """Empty host_order is falsy — sorting is skipped, script order is preserved."""
        from mammamiradio.scheduling.producer import _banter_title

        script = [{"host": "Marco", "text": "Ciao"}, {"host": "Giulia", "text": "Benvenuti"}]
        assert _banter_title(script, canned=False, host_order=[]) == "Marco & Giulia"

    def test_host_order_caps_at_two_with_three_hosts(self):
        """Cap-at-2 persists even with host_order; first two in config order are shown."""
        from mammamiradio.scheduling.producer import _banter_title

        script = [
            {"host": "Marco", "text": "a"},
            {"host": "Giulia", "text": "b"},
            {"host": "Luca", "text": "c"},
        ]
        result = _banter_title(script, canned=False, host_order=["Giulia", "Luca", "Marco"])
        assert result == "Giulia & Luca"


class TestAdTitle:
    """Item #8: AD break segments must render a brand-aware label rather than
    the bare segment-type name (e.g., "ad")."""

    def test_single_brand(self):
        from mammamiradio.scheduling.producer import _ad_title

        assert _ad_title(["Barella Pasta"]) == "Ad: Barella Pasta"

    def test_two_brands_summarized(self):
        from mammamiradio.scheduling.producer import _ad_title

        assert _ad_title(["Brand A", "Brand B"]) == "Ad: Brand A +1 more"

    def test_four_brands_summarized(self):
        from mammamiradio.scheduling.producer import _ad_title

        assert _ad_title(["A", "B", "C", "D"]) == "Ad: A +3 more"

    def test_empty_brands_falls_back(self):
        from mammamiradio.scheduling.producer import _ad_title

        assert _ad_title([]) == "Ad break"
        assert _ad_title(None) == "Ad break"

    def test_whitespace_only_brand_skipped(self):
        from mammamiradio.scheduling.producer import _ad_title

        assert _ad_title(["   ", "Real Brand"]) == "Ad: Real Brand"


@pytest.mark.asyncio
async def test_enqueue_funnel_drops_a_banned_music_segment(tmp_path):
    """Final blocklist gate: a banned MUSIC segment must never reach the queue, even
    if a selection-path race (ban mid-render / zombie pin / purge-missed rescue) got
    it to the funnel. Music with a banned (artist, title) is dropped (returns False,
    queue stays empty, ephemeral render unlinked); a non-banned song still enqueues."""
    from mammamiradio.scheduling.producer import _enqueue_with_egress

    state = _make_state()
    state.blocklist = {("artista", "canzone uno"): {"display": "Artista - Canzone Uno"}}
    config = _make_config()
    queue: asyncio.Queue[Segment] = asyncio.Queue(maxsize=8)

    banned_path = tmp_path / "norm_banned.mp3"
    banned_path.write_bytes(b"x")
    banned_seg = Segment(
        type=SegmentType.MUSIC,
        path=banned_path,
        ephemeral=True,
        metadata={"artist": "Artista", "title_only": "Canzone Uno"},
    )
    # Banned: dropped before egress, queue empty, the ephemeral render cleaned up.
    assert await _enqueue_with_egress(queue, state, config, banned_seg) is False
    assert queue.empty()
    assert not banned_path.exists()
    assert state.last_enqueued_type is None
    assert state.last_music_file is None

    # Control: a non-banned song passes the gate and is queued (egress stubbed out).
    ok_path = tmp_path / "norm_ok.mp3"
    ok_path.write_bytes(b"x")  # a real queued song exists on disk (bed source must persist)
    ok_seg = Segment(
        type=SegmentType.MUSIC,
        path=ok_path,
        ephemeral=False,
        metadata={"artist": "Artista", "title_only": "Canzone Due"},
    )
    with patch(f"{PRODUCER_MODULE}._apply_egress", new_callable=AsyncMock, return_value=ok_seg):
        assert await _enqueue_with_egress(queue, state, config, ok_seg) is True
    assert queue.qsize() == 1
    # The non-banned song reaches the queue and flips the timeline-tail type. (last_music_file
    # for normally-rendered music is owned by _remember_rendered_music, not the funnel.)
    assert state.last_enqueued_type == SegmentType.MUSIC


@pytest.mark.asyncio
async def test_enqueue_funnel_drops_exact_equivalent_blocklist_identity(tmp_path):
    from mammamiradio.scheduling.producer import _enqueue_with_egress

    state = _make_state()
    state.blocklist = {("toto cutugno", "l'italiano"): {"display": "Toto Cutugno - L'Italiano"}}
    config = _make_config()
    queue: asyncio.Queue[Segment] = asyncio.Queue(maxsize=8)
    blocked_path = tmp_path / "equivalent-blocked.mp3"
    blocked_path.write_bytes(b"x")
    segment = Segment(
        type=SegmentType.MUSIC,
        path=blocked_path,
        ephemeral=True,
        metadata={"artist": "TotoCutugno", "title_only": "LItaliano"},
    )

    assert await _enqueue_with_egress(queue, state, config, segment) is False
    assert queue.empty()
    assert not blocked_path.exists()


@pytest.mark.asyncio
async def test_enqueue_funnel_holds_listener_song_until_dedication_archive(tmp_path):
    from mammamiradio.scheduling.producer import _enqueue_with_egress

    requested = Track(
        title="Albachiara",
        artist="Vasco Rossi",
        duration_ms=240_000,
        youtube_id="listener-requested-song",
    )
    request = {
        "request_id": "listener-request",
        "type": "song_request",
        "song_found": True,
        "song_pinned": True,
        "song_track_obj": requested,
    }
    state = _make_state()
    state.pending_requests.append(request)
    config = _make_config()
    queue: asyncio.Queue[Segment] = asyncio.Queue(maxsize=8)

    reserved_path = tmp_path / "preexisting-requested.mp3"
    reserved_path.write_bytes(b"requested")
    reserved = Segment(
        type=SegmentType.MUSIC,
        path=reserved_path,
        ephemeral=True,
        metadata={"artist": requested.artist, "title_only": requested.title},
    )

    assert await _enqueue_with_egress(queue, state, config, reserved) is False
    assert queue.empty()
    assert not reserved_path.exists()
    assert state.discard_by_reason == {GenerationWasteReason.LISTENER_REQUEST_RESERVED: 1}

    state.archive_listener_request(request, status="sent_to_hosts")
    released_path = tmp_path / "released-requested.mp3"
    released_path.write_bytes(b"requested")
    released = Segment(
        type=SegmentType.MUSIC,
        path=released_path,
        ephemeral=False,
        metadata={"artist": requested.artist, "title_only": requested.title},
    )
    with patch(f"{PRODUCER_MODULE}._apply_egress", new_callable=AsyncMock, return_value=released):
        assert await _enqueue_with_egress(queue, state, config, released) is True

    assert queue.get_nowait() is released
    queue.task_done()


@pytest.mark.asyncio
async def test_enqueue_funnel_blocklist_keeps_packaged_asset_even_if_ephemeral(tmp_path):
    """The blocklist discard path must not delete packaged demo assets."""
    from mammamiradio.scheduling import producer
    from mammamiradio.scheduling.producer import _enqueue_with_egress

    demo_root = tmp_path / "assets" / "demo"
    packaged = demo_root / "recovery" / "continuity_1.mp3"
    packaged.parent.mkdir(parents=True)
    packaged.write_bytes(b"\x00" * 2048)
    state = _make_state()
    state.blocklist = {("artista", "canzone uno"): {"display": "Artista - Canzone Uno"}}
    config = _make_config()
    queue: asyncio.Queue[Segment] = asyncio.Queue(maxsize=8)
    segment = Segment(
        type=SegmentType.MUSIC,
        path=packaged,
        ephemeral=True,
        metadata={"artist": "Artista", "title_only": "Canzone Uno"},
    )

    with patch.object(producer, "_DEMO_ASSETS_DIR", demo_root):
        assert await _enqueue_with_egress(queue, state, config, segment) is False

    assert packaged.exists()


@pytest.mark.asyncio
async def test_enqueue_funnel_post_egress_stale_keeps_packaged_asset_even_if_ephemeral(tmp_path):
    """The post-egress stale discard path must not delete packaged demo assets."""
    from mammamiradio.scheduling import producer
    from mammamiradio.scheduling.producer import _enqueue_with_egress

    demo_root = tmp_path / "assets" / "demo"
    packaged = demo_root / "recovery" / "continuity_1.mp3"
    packaged.parent.mkdir(parents=True)
    packaged.write_bytes(b"\x00" * 2048)
    state = _make_state()
    config = _make_config()
    queue: asyncio.Queue[Segment] = asyncio.Queue(maxsize=8)
    segment = Segment(type=SegmentType.BANTER, path=packaged, ephemeral=True, metadata={"type": "banter"})

    with (
        patch.object(producer, "_DEMO_ASSETS_DIR", demo_root),
        patch(f"{PRODUCER_MODULE}._apply_egress", new_callable=AsyncMock, return_value=segment),
    ):
        assert await _enqueue_with_egress(queue, state, config, segment, stale_check=lambda: True) is False

    assert packaged.exists()


async def test_fire_interrupt_clears_music_adjacency(tmp_path):
    """An urgent interrupt purges the buffered tail and cuts the current segment — a hard
    continuity break. The urgent banter that follows must not bed a purged/cut song, so
    music adjacency is cleared (same stale-bleed class as the front-insert tail drop, #641)."""
    from mammamiradio.core.models import InterruptSpec
    from mammamiradio.scheduling.producer import _adjacent_music_source, _fire_interrupt

    song = tmp_path / "buffered_song.mp3"
    song.write_bytes(b"MUSIC")  # cache-backed: survives the purge on disk
    state = _make_state()
    state.last_music_file = song
    state.last_enqueued_type = SegmentType.MUSIC
    queue: asyncio.Queue[Segment] = asyncio.Queue(maxsize=4)
    queue.put_nowait(Segment(type=SegmentType.MUSIC, path=song, metadata={"title": "Buffered"}, ephemeral=False))
    state.queued_segments = [{"id": "buffered", "type": "music"}]

    spec = InterruptSpec(directive="La pasta scotta!", urgency="pissed", cooldown=60)
    # Every interrupt source uses the manifest-validated packaged emergency tone.
    assert await _fire_interrupt(state, spec, queue, None, bridge_tmp_dir=tmp_path) is True

    assert queue.empty()  # buffered tail purged
    assert state.last_enqueued_type is None
    # The song file still exists, but nothing bleeds under the urgent banter.
    assert _adjacent_music_source(state) is None
    # The interrupt bridge is immediately playable packaged audio, so it cannot
    # queue behind routine FFmpeg work.
    assert state.interrupt_slot is not None
    assert state.interrupt_slot.name == "emergency_tone.mp3"
    assert state.interrupt_slot_ephemeral is False


@pytest.mark.asyncio
@pytest.mark.parametrize("residual", [False, True])
async def test_fire_interrupt_abandons_all_queued_cues_when_one_unlink_fails(tmp_path, monkeypatch, residual):
    """Cleanup failure cannot strand later cue work or corrupt queue accounting."""
    from mammamiradio.scheduling import producer
    from mammamiradio.scheduling.producer import _fire_interrupt

    state, claim = _claimed_companionship_state()
    assert state.listener_session.mark_companionship_queued(claim.epoch) is True
    bad_path = tmp_path / "locked.mp3"
    bad_path.write_bytes(b"locked")
    cue_path = tmp_path / "cue.mp3"
    cue_path.write_bytes(b"cue")
    bad = Segment(type=SegmentType.MUSIC, path=bad_path, ephemeral=True, metadata={"queue_id": "bad"})
    cue = Segment(
        type=SegmentType.BANTER,
        path=cue_path,
        ephemeral=False,
        metadata={
            "queue_id": "cue",
            "listener_session_epoch": claim.epoch,
            "listener_session_cue": "companionship",
        },
    )
    queue: asyncio.Queue[Segment] = asyncio.Queue(maxsize=4)
    queue.put_nowait(bad)
    queue.put_nowait(cue)
    state.queued_segments = [{"id": "bad"}, {"id": "cue"}]

    demo_root = tmp_path / "demo"
    _manifest_recovery_clip(demo_root, "emergency_tone.mp3", b"tone", kind="tone")
    original_unlink = Path.unlink

    def _unlink_with_one_failure(path: Path, *args, **kwargs):
        if path == bad_path:
            raise PermissionError("locked test render")
        return original_unlink(path, *args, **kwargs)

    spec = InterruptSpec(directive="Urgent update", urgency="urgent", cooldown=60)
    if residual:
        monkeypatch.setattr(producer, "drop_matching_segments", lambda *_a, **_kw: 0)
    with (
        patch.object(producer, "_DEMO_ASSETS_DIR", demo_root),
        patch.object(Path, "unlink", new=_unlink_with_one_failure),
    ):
        fired = await _fire_interrupt(state, spec, queue, None, bridge_tmp_dir=tmp_path)

    assert fired is True
    assert queue.empty()
    assert queue._unfinished_tasks == 0
    assert state.queued_segments == []
    assert state.listener_session.companionship_cue_state is ListenerSessionCueState.ABANDONED
    assert state.discard_by_reason[GenerationWasteReason.INTERRUPT] == 2
    assert bad_path.exists()
    assert bad.released and cue.released


@pytest.mark.asyncio
@pytest.mark.parametrize("residual", [False, True, "handoff"])
@pytest.mark.parametrize("accounting_error", [False, True])
async def test_fire_interrupt_keeps_packaged_asset_even_if_ephemeral(tmp_path, monkeypatch, residual, accounting_error):
    """Interrupt queue purges must not delete packaged demo assets."""
    from mammamiradio.core.models import InterruptSpec
    from mammamiradio.scheduling import producer
    from mammamiradio.scheduling.handoff import HandoffReservation
    from mammamiradio.scheduling.producer import _fire_interrupt

    demo_root = tmp_path / "assets" / "demo"
    packaged = _manifest_recovery_clip(demo_root, "continuity_1.mp3", b"\x00" * 2048)
    emergency_tone = _manifest_recovery_clip(
        demo_root,
        "emergency_tone.mp3",
        b"\x00" * 2048,
        kind="tone",
    )
    state = _make_state()
    queue: asyncio.Queue[Segment] = asyncio.Queue(maxsize=4)
    segment = Segment(type=SegmentType.AD, path=packaged, metadata={"queue_id": "asset"}, ephemeral=True)
    assert state.reserve_ad_break("asset", "packaged-ad")
    release = MagicMock(side_effect=lambda: state.release_ad_break("asset"))
    segment.release_callback = release
    if residual == "handoff":
        music = Segment(type=SegmentType.MUSIC, path=packaged, ephemeral=False)
        state.handoff_reservations["pair"] = HandoffReservation("pair", music, segment, packaged, 30, False, packaged)
        queue.put_nowait(music)
    queue.put_nowait(segment)
    state.queued_segments = [{"id": "asset", "type": "banter"}]
    spec = InterruptSpec(directive="La pasta scotta!", urgency="pissed", cooldown=60)
    if residual:
        monkeypatch.setattr(producer, "drop_matching_segments", lambda *_a, **_kw: 0)
    if accounting_error:
        monkeypatch.setattr(state, "record_discard", MagicMock(side_effect=RuntimeError("accounting failed")))

    with (
        patch.object(producer, "_DEMO_ASSETS_DIR", demo_root),
        patch("mammamiradio.scheduling.queue_mutations._DEMO_ASSETS_DIR", demo_root),
    ):
        assert await _fire_interrupt(state, spec, queue, None, bridge_tmp_dir=tmp_path) is True

    assert packaged.exists()
    assert queue.empty()
    assert queue._unfinished_tasks == 0
    assert segment.released and not state.ad_break_reservations
    if residual == "handoff":
        assert music.released and not state.handoff_reservations
    segment.release()
    release.assert_called_once()
    assert state.interrupt_slot == emergency_tone


async def test_fire_interrupt_rejects_tampered_manifested_emergency_tone(tmp_path):
    """A modified packaged tone cannot justify draining the live queue."""
    from mammamiradio.core.models import InterruptSpec
    from mammamiradio.scheduling import producer
    from mammamiradio.scheduling.producer import _fire_interrupt

    demo_root = tmp_path / "assets" / "demo"
    emergency_tone = _manifest_recovery_clip(demo_root, "emergency_tone.mp3", b"reviewed", kind="tone")
    emergency_tone.write_bytes(b"tampered")
    state = _make_state()
    buffered = Segment(type=SegmentType.MUSIC, path=tmp_path / "song.mp3", metadata={"title": "Buffered"})
    queue: asyncio.Queue[Segment] = asyncio.Queue(maxsize=4)
    queue.put_nowait(buffered)
    state.queued_segments = [{"id": "buffered", "type": "music"}]
    spec = InterruptSpec(directive="Urgent update", urgency="urgent", cooldown=60)

    with (
        patch.object(producer, "_DEMO_ASSETS_DIR", demo_root),
    ):
        fired = await _fire_interrupt(state, spec, queue, None, bridge_tmp_dir=tmp_path)

    assert fired is False
    assert list(queue._queue) == [buffered]
    assert state.interrupt_slot is None


async def test_fire_interrupt_aborts_when_no_bridge_asset_available(tmp_path):
    """A missing bridge asset must abort the interrupt, not cut to dead air.

    With the packaged emergency tone unavailable, hard-cutting would drain the
    queue and fire skip_event with nothing to air. The interrupt aborts instead,
    preserving whatever is already queued (INSTANT AUDIO).
    """
    from mammamiradio.core.models import InterruptSpec
    from mammamiradio.scheduling import producer
    from mammamiradio.scheduling.producer import _fire_interrupt

    empty_demo = tmp_path / "empty_demo"
    empty_demo.mkdir()
    state = _make_state()
    queue: asyncio.Queue[Segment] = asyncio.Queue(maxsize=4)
    buffered = Segment(
        type=SegmentType.MUSIC, path=tmp_path / "song.mp3", metadata={"title": "Buffered"}, ephemeral=False
    )
    queue.put_nowait(buffered)
    state.queued_segments = [{"id": "buffered", "type": "music"}]
    spec = InterruptSpec(directive="La pasta scotta!", urgency="pissed", cooldown=60)

    with (
        patch.object(producer, "_DEMO_ASSETS_DIR", empty_demo),
    ):
        result = await _fire_interrupt(state, spec, queue, None, bridge_tmp_dir=tmp_path)

    assert result is False
    assert list(queue._queue) == [buffered]  # queue preserved — no dead-air cut
    assert state.interrupt_slot is None


async def test_fire_interrupt_failed_bridge_validation_preserves_interrupt_state(tmp_path):
    """Bridge validation must precede cooldown and continuity mutations."""
    from mammamiradio.core.models import InterruptSpec
    from mammamiradio.scheduling import producer
    from mammamiradio.scheduling.producer import _fire_interrupt

    empty_demo = tmp_path / "empty_demo"
    empty_demo.mkdir()
    state = _make_state()
    previous_interrupt = tmp_path / "previous_interrupt.mp3"
    previous_continuity = Segment(
        type=SegmentType.MUSIC,
        path=tmp_path / "continuity.mp3",
        metadata={"title": "Continuity"},
        ephemeral=False,
    )
    previous_timestamp = time.time() - 120
    state.last_interrupt_ts = previous_timestamp
    state.interrupt_slot = previous_interrupt
    state.interrupt_slot_ephemeral = False
    state.interrupt_slot_source = "studio"
    state.interrupt_slot_home_context_generation = 7
    state.continuity_slot = previous_continuity

    buffered = Segment(
        type=SegmentType.MUSIC,
        path=tmp_path / "song.mp3",
        metadata={"title": "Buffered"},
        ephemeral=False,
    )
    queue: asyncio.Queue[Segment] = asyncio.Queue(maxsize=4)
    queue.put_nowait(buffered)
    skip_event = asyncio.Event()
    spec = InterruptSpec(directive="Test interrupt", urgency="urgent", cooldown=60)

    with patch.object(producer, "_DEMO_ASSETS_DIR", empty_demo):
        outcome = await _fire_interrupt(
            state,
            spec,
            queue,
            skip_event,
            enforce_global_cooldown=True,
            bridge_tmp_dir=tmp_path,
            return_outcome=True,
        )

    assert outcome == "bridge_unavailable"
    assert state.last_interrupt_ts == previous_timestamp
    assert state.interrupt_slot is previous_interrupt
    assert state.interrupt_slot_ephemeral is False
    assert state.interrupt_slot_source == "studio"
    assert state.interrupt_slot_home_context_generation == 7
    assert state.continuity_slot is previous_continuity
    assert list(queue._queue) == [buffered]
    assert not skip_event.is_set()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("directive_source", "expect_tagged"),
    [
        ("ha", True),
        ("timer", True),
        ("ha:binary_sensor.example_kitchen_presence", True),
        # Blank and unknown provenance fail closed as Home-owned so the
        # playback gate can drop the bridge after a Home privacy cutover.
        ("", True),
        ("legacy_unknown", True),
        # Studio-owned sources cross a cutover untagged.
        ("operator", False),
        ("skip_bit", False),
    ],
)
async def test_fire_interrupt_tags_home_context_generation_fail_closed(tmp_path, directive_source, expect_tagged):
    from mammamiradio.core.models import InterruptSpec
    from mammamiradio.scheduling.producer import _fire_interrupt

    state = _make_state()
    state.home_context_policy_generation = 7
    queue: asyncio.Queue[Segment] = asyncio.Queue(maxsize=4)
    spec = InterruptSpec(directive="La pasta scotta!", urgency="pissed", cooldown=60)

    fired = await _fire_interrupt(state, spec, queue, None, bridge_tmp_dir=tmp_path, directive_source=directive_source)

    assert fired is True
    assert state.interrupt_slot_source == directive_source
    if expect_tagged:
        assert state.interrupt_slot_home_context_generation == 7
    else:
        assert state.interrupt_slot_home_context_generation is None


def test_remember_rendered_music_populates_immediate_audio_index(tmp_path):
    """The live data source feeding the instant-audio continuity reservation must populate.

    Every continuity test injects ``immediate_audio_index`` directly, so a
    regression in the sole production writer for normally-rendered music would
    silently degrade the reservation to clip/emergency-tone only with nothing
    failing. Pin the writer, not just the consumer.
    """
    from mammamiradio.scheduling.producer import RenderedMusicTrack, _remember_rendered_music

    state = StationState(playlist=[])
    cache_path = tmp_path / "norm_rendered_128k.mp3"
    cache_path.write_bytes(b"cached")
    track = Track(title="Rendered Song", artist="Rendered Artist", duration_ms=200_000, spotify_id="r1")
    rendered = RenderedMusicTrack(track=track, path=cache_path, cache_path=cache_path, cache_hit=True)

    _remember_rendered_music(rendered, state)

    assert state.immediate_audio_index[cache_path] == pytest.approx(200.0)


def test_remember_enqueued_indexes_rescue_music_and_skips_breaks(tmp_path):
    """Rescue/recycled music tails populate the index; tones, errors, missing paths do not."""
    from mammamiradio.scheduling.producer import _remember_enqueued

    state = StationState(playlist=[])
    music_path = tmp_path / "norm_rescue_128k.mp3"
    music_path.write_bytes(b"cached")
    music = Segment(
        type=SegmentType.MUSIC,
        path=music_path,
        duration_sec=180.0,
        metadata={"rescue": True, "artist": "A", "title": "T"},
    )
    _remember_enqueued(state, music, music_path)
    assert state.immediate_audio_index[music_path] == pytest.approx(180.0)

    # Starter audio must remain direct-only; a metadata label cannot promote a
    # package path into the generic continuity/reuse index.
    starter_path = tmp_path / "starter-carefree.mp3"
    starter_path.write_bytes(b"starter")
    starter = Segment(
        type=SegmentType.MUSIC,
        path=starter_path,
        duration_sec=180.0,
        metadata={"source_kind": "starter", "rescue": True},
    )
    _remember_enqueued(state, starter, starter_path)
    assert starter_path not in state.immediate_audio_index
    assert state.last_music_file == music_path

    # An emergency-tone continuity break is not indexable music (audio_source guard).
    tone_path = tmp_path / "emergency_tone.mp3"
    tone_path.write_bytes(b"tone")
    tone = Segment(
        type=SegmentType.MUSIC,
        path=tone_path,
        duration_sec=2.0,
        metadata={"audio_source": "emergency_tone", "rescue": True},
    )
    _remember_enqueued(state, tone, tone_path)
    assert tone_path not in state.immediate_audio_index

    # A missing source path cannot be reserved later, so it is never indexed.
    missing = tmp_path / "norm_missing_128k.mp3"
    missing_music = Segment(type=SegmentType.MUSIC, path=missing, duration_sec=180.0, metadata={"rescue": True})
    _remember_enqueued(state, missing_music, missing)
    assert missing not in state.immediate_audio_index

    # A non-music tail never enters the music-only index.
    banter_path = tmp_path / "norm_banter_128k.mp3"
    banter_path.write_bytes(b"cached")
    banter = Segment(type=SegmentType.BANTER, path=banter_path, duration_sec=12.0, metadata={})
    _remember_enqueued(state, banter, banter_path)
    assert banter_path not in state.immediate_audio_index


@pytest.mark.asyncio
@pytest.mark.parametrize("bridge_type", ["resume", "idle"])
async def test_starter_bridge_failure_still_reaches_emergency_tone_with_no_canned_or_cache(tmp_path, bridge_type):
    """Scenario 2 for the starter rung: every rung above the tone is unavailable.

    Canned clips absent, norm cache empty, and starter preparation raising. The
    starter rung is an improvement on the rungs below it, never a precondition:
    the bridge must still reach the packaged emergency tone instead of raising
    past it.
    """
    from mammamiradio.scheduling import producer

    state = _make_starter_state()
    config = _make_config()
    config.cache_dir = tmp_path
    config.tmp_dir = tmp_path
    queued: list[Segment] = []

    async def _enqueue(segment: Segment, **kwargs) -> bool:
        admission = kwargs.get("admission_callback")
        if admission is not None:
            admission(segment)
        queued.append(segment)
        return True

    async def _explode(*_args, **_kwargs):
        raise TypeError("rationale generator blew up on a malformed starter row")

    with (
        patch(f"{PRODUCER_MODULE}._pick_canned_clip", return_value=None),
        patch(f"{PRODUCER_MODULE}.select_norm_cache_rescue", return_value=None),
        patch(f"{PRODUCER_MODULE}._prepare_starter_catalog_runway", side_effect=_explode),
    ):
        ok = await producer._queue_continuity_bridge(
            _enqueue,
            state,
            config,
            bridge_type=bridge_type,
            bridge_flag=f"{bridge_type}_bridge",
            canned_title="Bridge",
            music_runway=True,
            starter_catalog_runway=True,
        )

    assert ok is True
    assert [segment.metadata.get("audio_source") for segment in queued] == ["emergency_tone"]
    assert state.music_admission_reservations == {}


def test_starter_runway_segment_resolves_playlist_index_by_recording_when_object_changed():
    """A crate refresh can replace the Track object under the verify await.

    Eligibility accepts the same recording by normalized key, so the segment's
    ``playlist_index`` must resolve the same way instead of reporting -1.
    """
    import dataclasses

    from mammamiradio.scheduling import producer

    state = _make_starter_state()
    original = state.playlist[3]
    replacement = dataclasses.replace(original)
    assert replacement is not original
    state.playlist[3] = replacement
    rendered = producer.RenderedMusicTrack(
        track=original, path=Path("/tmp/starter.mp3"), cache_path=Path("/tmp/starter.mp3"), cache_hit=True
    )

    segment = producer._starter_catalog_runway_segment(state, rendered)

    assert segment.metadata["playlist_index"] == 3


@pytest.mark.asyncio
async def test_hard_interrupt_releases_the_continuity_slot_it_supersedes(tmp_path):
    """A hard interrupt clears the slot; a starter song parked there must be released."""
    from mammamiradio.scheduling import producer

    state = StationState()
    released: list[str] = []
    parked = tmp_path / "parked.mp3"
    parked.write_bytes(b"parked audio")
    slot = Segment(
        type=SegmentType.MUSIC,
        path=parked,
        duration_sec=180.0,
        metadata={"continuity_reservation": True, "audio_source": "starter"},
        ephemeral=False,
    )
    slot.release_callback = lambda: released.append("slot")
    state.continuity_slot = slot

    fired = await producer._fire_interrupt(
        state,
        InterruptSpec(directive="Safety moment. React now.", urgency="urgent", cooldown=60),
        asyncio.Queue(maxsize=8),
        asyncio.Event(),
        bridge_tmp_dir=tmp_path,
    )

    assert fired is True
    assert state.continuity_slot is None
    assert slot.released
    assert released == ["slot"]
    assert parked.exists(), "a non-ephemeral parked song must never be unlinked"


def test_every_continuity_slot_write_is_accounted_for():
    """Guard: a bare write to ``state.continuity_slot`` must be on this list.

    Dropping the slot without ``release()`` leaks a starter song's admission
    reservation and can stall the starter cycle for the session. New drop sites
    use ``queue_mutations.discard_continuity_slot`` / ``park_continuity_slot``.
    Adding a function here is a decision, not a formality: name why it is safe.
    """
    import ast

    repo = Path(__file__).resolve().parents[2]
    allowed = {
        # The helpers themselves.
        ("mammamiradio/scheduling/queue_mutations.py", "discard_continuity_slot"),
        ("mammamiradio/scheduling/queue_mutations.py", "park_continuity_slot"),
        # Hands the slot to playback to air: releasing would silence it.
        ("mammamiradio/web/streamer.py", "_claim_continuity_slot"),
        # Inside the _reserve_continuity_runway boundary, which releases every
        # superseded continuity segment and prior slot on exit.
        ("mammamiradio/web/streamer.py", "_plan_continuity_runway"),
        ("mammamiradio/web/streamer.py", "_reserve_continuity_runway_unstamped"),
        # Releases through unlink_ephemeral_best_effort on the line before.
        ("mammamiradio/web/streamer.py", "stop_session"),
    }
    found: set[tuple[str, str]] = set()
    for path in sorted((repo / "mammamiradio").rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for func in ast.walk(tree):
            if not isinstance(func, ast.FunctionDef | ast.AsyncFunctionDef):
                continue
            for node in ast.walk(func):
                targets = node.targets if isinstance(node, ast.Assign) else []
                for target in targets:
                    if isinstance(target, ast.Attribute) and target.attr == "continuity_slot":
                        found.add((path.relative_to(repo).as_posix(), func.name))

    unaccounted = sorted(found - allowed)
    assert not unaccounted, f"bare continuity_slot writes need release handling or an allowlist reason: {unaccounted}"


# --- Whether the station can produce a real advertisement -----------------------


def _ad_capable_config(*, key: bool, brands: bool):
    config = _make_config()
    config.anthropic_api_key = "test-key" if key else ""
    config.openai_api_key = ""
    config.ads.brands = [AdBrand(name="Scarpe Volanti", tagline="Perché te lo meriti.")] if brands else []
    return config


def _queue_music_after_ad(queue, state):
    from mammamiradio.scheduling.producer import _reserve_music_segment
    from mammamiradio.web.streamer import _account_starter_runway

    for index, metadata in enumerate(
        ({}, {"rescue": True}, {"rescue": True}, {"rescue": True, "music_reservation_id": "stale"}, {"error": ""})
    ):
        segment = Segment(type=SegmentType.MUSIC, path=_fake_path(), metadata=metadata)
        queue.put_nowait(segment)
        track = Track(title="Following song", artist="Test", duration_ms=1000)
        if index == 0:
            state.after_music(track)
        elif index == 1:
            segment.metadata["queue_id"] = "resume-song"
            _reserve_music_segment(state, track, segment)
            _account_starter_runway(state, track)
    released = Segment(type=SegmentType.MUSIC, path=_fake_path())
    released.release()
    queue.put_nowait(released)


def _write_packaged_ad_bank(root: Path, *, modes=("normal", "super_italian")) -> dict[str, Path]:
    ads = root / "ads"
    ads.mkdir(parents=True, exist_ok=True)
    entries = []
    paths: dict[str, Path] = {}
    for index, mode in enumerate(modes, start=1):
        language = "it" if mode == "super_italian" else "en"
        filename = f"{index:02d}-{mode}.mp3"
        payload = (f"reviewed-{mode}".encode() * 200)[:2200]
        path = ads / filename
        path.write_bytes(payload)
        paths[mode] = path
        entries.append(
            {
                "path": f"ads/{filename}",
                "sha256": hashlib.sha256(payload).hexdigest(),
                "kind": "speech",
                "language": language,
                "transcript": f"A complete fictional {language} advertisement.",
                "mode": mode,
                "duration_seconds": 30.0,
                "title": f"Studio B {mode} spot",
                "cast": ["Announcer", "Customer"],
            }
        )
    (root / "spoken_assets.json").write_text(
        json.dumps({"schema_version": 1, "assets": entries}),
        encoding="utf-8",
    )
    return paths


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("super_italian", "expected_mode", "expected_language"),
    [(False, "normal", "en"), (True, "super_italian", "it")],
)
@pytest.mark.parametrize("lookahead", [0, 1, 2])
async def test_no_key_queues_mode_safe_packaged_ad_without_rendering(
    tmp_path,
    monkeypatch,
    super_italian,
    expected_mode,
    expected_language,
    lookahead,
):
    from mammamiradio.scheduling import producer

    _write_packaged_ad_bank(tmp_path, modes=("normal", "normal", "super_italian", "super_italian"))
    monkeypatch.setattr(producer, "_DEMO_ASSETS_DIR", tmp_path)
    producer._canned_clip_cache.clear()
    config = _ad_capable_config(key=False, brands=False)
    config.super_italian_mode = super_italian
    config.tmp_dir = tmp_path
    config.cache_dir = tmp_path
    config.pacing.songs_between_ads = 1
    config.pacing.songs_between_banter = 99
    state = _make_state()
    state.segments_produced = 6
    state.songs_since_ad = 1
    state.songs_since_banter = 0
    queue: asyncio.Queue[Segment] = asyncio.Queue(maxsize=8)

    with (
        patch(f"{SCRIPTWRITER_MODULE}.write_ad", new_callable=AsyncMock) as write_ad,
        patch(f"{PRODUCER_MODULE}.synthesize", new_callable=AsyncMock) as synthesize,
        patch(f"{PRODUCER_MODULE}.synthesize_ad", new_callable=AsyncMock) as synthesize_ad,
        patch(f"{PRODUCER_MODULE}.concat_files") as concat_files,
        patch(f"{PRODUCER_MODULE}.fetch_home_context", new_callable=AsyncMock),
    ):
        await _run_until_queued(queue, state, config)
        segment = queue.get_nowait()
        pending = None
        if lookahead == 2:
            pending = segment
            state.set_force_next(SegmentType.AD)
            await _run_until_queued(queue, state, config)
            segment = queue.get_nowait()  # the newer forced ad airs first

    assert segment.type is SegmentType.AD
    assert segment.ephemeral is False
    assert segment.metadata["packaged"] is True
    assert segment.metadata["provenance"] == "packaged"
    assert segment.metadata["generation_cost_usd"] == 0.0
    assert segment.metadata["mode"] == expected_mode
    assert segment.metadata["language"] == expected_language
    assert segment.metadata["cast"] == ["Announcer", "Customer"]
    assert segment.metadata["duration_seconds"] == 30.0
    assert state.songs_since_ad == 1
    assert not state.ad_history
    assert state.ad_break_reservations
    write_ad.assert_not_awaited()
    synthesize.assert_not_awaited()
    synthesize_ad.assert_not_awaited()
    concat_files.assert_not_called()

    if lookahead:
        _queue_music_after_ad(queue, state)
    assert segment.mark_playback_started() is True
    state.on_stream_segment_selected(segment)
    assert state.on_stream_segment_audible(segment) is True
    assert state.on_stream_segment_audible(segment) is False
    assert state.songs_since_ad == (2 if lookahead else 0)
    assert len(state.ad_history) == 1
    if pending is not None:
        queue.get_nowait()  # one of the two following songs has now left lookahead
        assert pending.mark_playback_started() is True
        state.on_stream_segment_selected(pending)
        assert state.on_stream_segment_audible(pending) is True
        assert state.songs_since_ad == 1 and len(state.ad_history) == 2
        pending.release()
    assert not state.ad_break_reservations
    segment.release()


@pytest.mark.asyncio
async def test_post_restart_packaged_ad_reaches_listener_after_explicit_resume(tmp_path, monkeypatch):
    """Persisted Stop survives reconnect; explicit Resume delivers a keyless ad."""
    from mammamiradio.scheduling import producer
    from mammamiradio.web import streamer

    _write_packaged_ad_bank(tmp_path, modes=("normal",))
    recovery = _manifest_recovery_clip(tmp_path, "continuity_1.mp3", b"recovery" * 512)
    monkeypatch.setattr(producer, "_DEMO_ASSETS_DIR", tmp_path)
    monkeypatch.setattr(streamer, "_DEMO_ASSETS_DIR", tmp_path)
    producer._canned_clip_cache.clear()
    config = _ad_capable_config(key=False, brands=False)
    config.super_italian_mode = False
    config.cache_dir = config.tmp_dir = tmp_path
    config.pacing.songs_between_ads = 1
    config.pacing.songs_between_banter = 99
    streamer._persist_session_stopped(config, True)
    state = _make_state()  # new process state, restored from the prior process's marker
    state.session_stopped = streamer._session_stopped_flag(config).exists()
    state.segments_produced, state.songs_since_ad = 6, 1
    queue: asyncio.Queue[Segment] = asyncio.Queue(maxsize=8)
    hub = streamer.LiveStreamHub()
    hub.bind_state(state)
    app_state = SimpleNamespace(station_state=state, config=config, queue=queue, stream_hub=hub)
    app_state.skip_event = asyncio.Event()
    app = SimpleNamespace(state=app_state)
    request = MagicMock(app=app, is_disconnected=AsyncMock(return_value=False))
    stream = streamer._audio_generator(request, prelude=False)
    first_chunk = asyncio.create_task(anext(stream))
    tasks = [first_chunk, asyncio.create_task(run_producer(queue, state, config))]
    try:
        await asyncio.sleep(0.05)
        assert state.session_stopped and streamer._session_stopped_flag(config).exists()
        assert hub._listeners and queue.empty() and not first_chunk.done()
        assert await streamer.resume_session(request) == {"ok": True, "recovering": False}
        assert not state.session_stopped and not streamer._session_stopped_flag(config).exists()
        bridge = queue.get_nowait()  # consume Resume's separately tested continuity runway
        assert bridge.path == recovery
        queue.task_done()
        bridge.release()
        ad = await asyncio.wait_for(queue.get(), timeout=3)
        queue.task_done()
        assert ad.type is SegmentType.AD and ad.metadata["packaged"]
        tasks[1].cancel()
        await asyncio.gather(tasks[1], return_exceptions=True)
        queue.put_nowait(ad)
        tasks.append(asyncio.create_task(streamer.run_playback_loop(app)))
        chunk = await asyncio.wait_for(first_chunk, timeout=1)
        assert chunk and ad.path.read_bytes().startswith(chunk)
        assert len(state.ad_history) == 1 and state.songs_since_ad == 0
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await stream.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["writer", "no_campaign"])
async def test_live_ad_failure_falls_back_to_packaged_without_double_commit(tmp_path, monkeypatch, failure):
    from mammamiradio.scheduling import producer

    _write_packaged_ad_bank(tmp_path, modes=("normal",))
    monkeypatch.setattr(producer, "_DEMO_ASSETS_DIR", tmp_path)
    producer._canned_clip_cache.clear()
    config = _ad_capable_config(key=True, brands=True)
    config.super_italian_mode = False
    config.tmp_dir = tmp_path
    config.cache_dir = tmp_path
    state = _make_state()
    state.songs_since_ad = 7
    state.last_ad_script = {"brands": ["Stale previous ad"]}
    queue: asyncio.Queue[Segment] = asyncio.Queue(maxsize=8)
    if failure == "no_campaign":
        monkeypatch.setattr(producer, "_select_safe_ad_spot", lambda *_a, **_kw: None)

    with (
        patch(f"{PRODUCER_MODULE}.next_segment_type", return_value=SegmentType.AD),
        patch(f"{SCRIPTWRITER_MODULE}.write_transition", new_callable=AsyncMock, return_value=[]),
        patch(
            f"{SCRIPTWRITER_MODULE}.write_ad",
            new_callable=AsyncMock,
            side_effect=producer._sw.AdGenerationUnavailableError("writer offline"),
        ),
        patch(f"{PRODUCER_MODULE}.synthesize", new_callable=AsyncMock) as synthesize,
        patch(f"{PRODUCER_MODULE}.synthesize_ad", new_callable=AsyncMock) as synthesize_ad,
        patch(f"{PRODUCER_MODULE}.concat_files") as concat_files,
        patch(f"{PRODUCER_MODULE}.fetch_home_context", new_callable=AsyncMock),
    ):
        await _run_until_queued(queue, state, config)

    segment = queue.get_nowait()
    assert segment.metadata["packaged"] is True
    assert state.last_ad_script["packaged"] is True
    assert state.last_ad_script["brands"] == segment.metadata["brands"]
    assert state.last_ad_script["texts"] == [segment.metadata["transcript"]]
    assert state.songs_since_ad == 7
    assert not state.ad_history
    assert synthesize.await_count <= 2, "only the abandoned live intro/promo may have reached TTS"
    synthesize_ad.assert_not_awaited()
    concat_files.assert_not_called()

    assert segment.mark_playback_started() is True
    state.on_stream_segment_selected(segment)
    assert state.on_stream_segment_audible(segment) is True
    assert state.songs_since_ad == 0
    assert len(state.ad_history) == 1
    assert state.on_stream_segment_audible(segment) is False
    assert len(state.ad_history) == 1
    segment.release()


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["mode", "file", "manifest"])
async def test_packaged_ad_change_rejects_playback_and_releases_reservation(tmp_path, monkeypatch, change):
    from mammamiradio.scheduling import producer

    _write_packaged_ad_bank(tmp_path)
    monkeypatch.setattr(producer, "_DEMO_ASSETS_DIR", tmp_path)
    producer._canned_clip_cache.clear()
    config = _ad_capable_config(key=False, brands=False)
    config.super_italian_mode = False
    config.tmp_dir = tmp_path
    config.cache_dir = tmp_path
    state = _make_state()
    state.songs_since_ad = 7
    queue: asyncio.Queue[Segment] = asyncio.Queue(maxsize=8)

    with patch(f"{PRODUCER_MODULE}.next_segment_type", return_value=SegmentType.AD):
        await _run_until_queued(queue, state, config)

    segment = queue.get_nowait()
    assert state.ad_break_reservations
    if change == "mode":
        config.super_italian_mode = True
    elif change == "file":
        segment.path.write_bytes(b"unapproved" * 300)
    else:
        (tmp_path / "spoken_assets.json").write_text('{"schema_version": 1, "assets": []}')

    assert segment.mark_playback_started() is False
    assert not state.ad_break_reservations
    assert state.songs_since_ad == 7
    assert not state.ad_history


@pytest.mark.asyncio
@pytest.mark.parametrize("super_italian", [False, True])
async def test_packaged_ad_rounds_reach_the_listener_without_repeating_the_order(tmp_path, monkeypatch, super_italian):
    from mammamiradio.scheduling import producer
    from mammamiradio.web import streamer

    producer._canned_clip_cache.clear()
    monkeypatch.setattr(producer.random, "shuffle", lambda items: None)
    config = _ad_capable_config(key=False, brands=False)
    config.cache_dir = config.tmp_dir = tmp_path
    config.super_italian_mode = super_italian
    bank = producer._packaged_ad_entries(config)
    assert len(bank) == (4 if super_italian else 7)
    state = _make_state()
    state.segments_produced = 6
    queue: asyncio.Queue[Segment] = asyncio.Queue(maxsize=1)
    hub = streamer.LiveStreamHub(listener_queue_size=1024)
    hub.bind_state(state)
    listener, chunks = hub.subscribe()
    app = SimpleNamespace(
        state=SimpleNamespace(
            station_state=state,
            config=config,
            queue=queue,
            stream_hub=hub,
            skip_event=asyncio.Event(),
            stream_pacer_factory=lambda rate: streamer.StreamPacer(rate, target_lead_seconds=60),
        )
    )
    previous: list[bytes] = []
    for _ in range(3):
        heard: list[bytes] = []
        for _ in bank:
            state.songs_since_ad = config.pacing.songs_between_ads
            await _run_until_queued(queue, state, config)
            assert state.ad_break_reservations
            playback = asyncio.create_task(streamer.run_playback_loop(app))
            try:
                await asyncio.wait_for(queue.join(), timeout=2)
            finally:
                playback.cancel()
                await asyncio.gather(playback, return_exceptions=True)
            assert not state.ad_break_reservations and state.songs_since_ad == 0
            with (producer._DEMO_ASSETS_DIR / state.packaged_ad_history[-1]).open("rb") as audio:
                streamer._skip_id3_and_xing_header(audio)
                delivered = b"".join(chunks.get_nowait() for _ in range(chunks.qsize()))
                assert delivered == audio.read()
            heard.append(hashlib.sha256(delivered).digest())
        assert len(set(heard)) == len(bank)
        if previous:
            assert heard != previous
            assert heard[0] != previous[-1]
        previous = heard
    hub.unsubscribe(listener)


@pytest.mark.parametrize("super_italian", [False, True])
def test_packaged_ad_shuffle_preserves_each_early_slot_probability(monkeypatch, super_italian):
    from collections import defaultdict
    from fractions import Fraction

    from mammamiradio.scheduling import producer

    producer._canned_clip_cache.clear()
    config = _ad_capable_config(key=False, brands=False)
    config.super_italian_mode = super_italian
    bank = producer._packaged_ad_entries(config)
    paths = {spot.relative_path for spot in bank}
    prefixes: dict[tuple[str, ...], Fraction] = {(): Fraction(1)}
    for _ in range(len(bank) // 2):
        following: dict[tuple[str, ...], Fraction] = defaultdict(Fraction)
        odds: dict[str, Fraction] = defaultdict(Fraction)
        for prefix, probability in prefixes.items():
            shuffled: list[str] = []
            monkeypatch.setattr(producer.random, "shuffle", shuffled.extend)
            producer._packaged_ad_shuffle_deferred(bank, list(prefix))
            orders = list(itertools.permutations(shuffled))
            for order in orders:
                monkeypatch.setattr(producer.random, "shuffle", lambda items, order=order: items.sort(key=order.index))
                deferred = producer._packaged_ad_shuffle_deferred(bank, list(prefix))
                choices = paths.difference(prefix, deferred)
                for path in choices:
                    chance = probability / len(orders) / len(choices)
                    following[(*prefix, path)] += chance
                    odds[path] += chance
        assert odds == {path: Fraction(1, len(bank)) for path in paths}
        prefixes = dict(following)


@pytest.mark.asyncio
@pytest.mark.parametrize("super_italian", [False, True])
async def test_packaged_ad_reverse_order_limits_both_ads_and_spoken_lines(tmp_path, monkeypatch, super_italian):
    from collections import Counter

    from mammamiradio.scheduling import producer

    producer._canned_clip_cache.clear()
    monkeypatch.setattr(producer.random, "shuffle", lambda items: items.reverse())
    config = _ad_capable_config(key=False, brands=False)
    config.cache_dir = config.tmp_dir = tmp_path
    config.super_italian_mode = super_italian
    state = _make_state()
    state.segments_produced = 6
    queue: asyncio.Queue[Segment] = asyncio.Queue(maxsize=1)
    spots: Counter[str] = Counter()
    lines: Counter[str] = Counter()
    for _ in range(10):
        state.songs_since_ad = config.pacing.songs_between_ads
        await _run_until_queued(queue, state, config)
        segment = queue.get_nowait()
        queue.task_done()
        assert segment.mark_playback_started()
        state.on_stream_segment_selected(segment)
        assert state.on_stream_segment_audible(segment)
        segment.release()
        transcript = segment.metadata["transcript"]
        spots[transcript] += 1
        lines.update(re.split(r"(?<=[.!?])\s+", transcript))
        assert max(lines.values()) <= 3
    assert len(spots) == (4 if super_italian else 7)
    assert max(spots.values()) == (3 if super_italian else 2)


@pytest.mark.asyncio
async def test_packaged_ad_round_survives_an_unheard_pick_and_other_language_breaks(tmp_path, monkeypatch):
    from mammamiradio.scheduling import producer

    producer._canned_clip_cache.clear()
    monkeypatch.setattr(producer.random, "shuffle", lambda items: None)
    config = _ad_capable_config(key=False, brands=False)
    config.cache_dir = config.tmp_dir = tmp_path
    state = _make_state()
    state.segments_produced = 6
    queue: asyncio.Queue[Segment] = asyncio.Queue(maxsize=1)

    async def pick(italian: bool, *, skip: bool = False) -> Path:
        config.super_italian_mode = italian
        state.songs_since_ad = config.pacing.songs_between_ads
        await _run_until_queued(queue, state, config)
        segment = queue.get_nowait()
        queue.task_done()
        assert segment.metadata["language"] == ("it" if italian else "en")
        assert segment.mark_playback_started()
        state.on_stream_segment_selected(segment)
        if not skip:
            assert state.on_stream_segment_audible(segment)
            assert not state.on_stream_segment_audible(segment)
        segment.release()
        assert not state.ad_break_reservations
        return segment.path

    first = await pick(False)
    skipped = await pick(False, skip=True)
    assert state.songs_since_ad == config.pacing.songs_between_ads
    for _ in range(9):
        await pick(True)
    assert await pick(False) == skipped != first
    assert await pick(False) not in {first, skipped}


@pytest.mark.asyncio
async def test_packaged_ad_selection_skips_corrupt_candidate_and_avoids_immediate_repeat(tmp_path, monkeypatch):
    from mammamiradio.scheduling import producer

    paths = _write_packaged_ad_bank(tmp_path, modes=("normal",))
    first = paths["normal"]
    second_payload = b"second-reviewed" * 200
    second = tmp_path / "ads" / "02-normal.mp3"
    second.write_bytes(second_payload)
    manifest = json.loads((tmp_path / "spoken_assets.json").read_text(encoding="utf-8"))
    manifest["assets"].append(
        {
            "path": "ads/02-normal.mp3",
            "sha256": hashlib.sha256(second_payload).hexdigest(),
            "kind": "speech",
            "language": "en",
            "transcript": "A second complete fictional advertisement.",
            "mode": "normal",
            "duration_seconds": 30.0,
            "title": "Studio B second spot",
            "cast": ["Announcer"],
        }
    )
    (tmp_path / "spoken_assets.json").write_text(json.dumps(manifest), encoding="utf-8")
    monkeypatch.setattr(producer, "_DEMO_ASSETS_DIR", tmp_path)
    monkeypatch.setattr(producer.random, "shuffle", lambda values: None)
    producer._canned_clip_cache.clear()
    config = _ad_capable_config(key=False, brands=False)
    config.super_italian_mode = False
    state = _make_state()

    first.write_bytes(b"tampered" * 300)
    selected = await producer._select_packaged_ad_entry(config, state)
    assert selected is not None
    assert selected[0].relative_path == "ads/02-normal.mp3"

    state.packaged_ad_history.append("ads/02-normal.mp3")
    producer._known_invalid_packaged_ads.clear()
    first.write_bytes((b"reviewed-normal" * 200)[:2200])
    selected = await producer._select_packaged_ad_entry(config, state)
    assert selected is not None
    assert selected[0].relative_path == "ads/01-normal.mp3"


def test_a_station_with_an_ai_key_and_brands_can_advertise():
    from mammamiradio.scheduling.producer import ad_programme_available, ad_programme_block

    config = _ad_capable_config(key=True, brands=True)
    assert ad_programme_block(config) is None
    assert ad_programme_available(config) is True


def test_a_station_without_an_ai_key_or_packaged_bank_cannot_advertise():
    """Without either complete ad source, brand/tagline placeholders must not air."""
    from mammamiradio.scheduling.producer import ad_programme_available, ad_programme_block

    config = _ad_capable_config(key=False, brands=True)
    assert ad_programme_block(config) == "no_ai_key"
    assert ad_programme_available(config) is False


def test_missing_brands_are_named_before_a_missing_key():
    """With nothing to advertise, adding a key would not help, so say brands first."""
    from mammamiradio.scheduling.producer import ad_programme_block

    assert ad_programme_block(_ad_capable_config(key=True, brands=False)) == "no_ad_brands"
    assert ad_programme_block(_ad_capable_config(key=False, brands=False)) == "no_ad_brands"


def test_an_openai_only_station_can_advertise():
    """Availability follows the resolved script route, not one named provider."""
    from mammamiradio.scheduling.producer import ad_programme_available

    config = _ad_capable_config(key=False, brands=True)
    config.openai_api_key = "test-key"
    assert ad_programme_available(config) is True


def test_an_owed_ad_break_fires_as_soon_as_a_key_is_added_mid_session():
    from mammamiradio.scheduling.producer import next_segment_type_for

    config = _ad_capable_config(key=False, brands=True)
    config.pacing.songs_between_ads = 2
    config.pacing.songs_between_banter = 99
    state = _make_state()
    state.segments_produced = 6
    state.songs_since_ad = 2
    state.songs_since_banter = 0

    assert next_segment_type_for(state, config) == SegmentType.MUSIC
    assert state.songs_since_ad == 2, "the skipped break must not be forgiven"

    config.anthropic_api_key = "test-key"
    assert next_segment_type_for(state, config) == SegmentType.AD


def test_an_owed_ad_break_is_held_at_the_threshold_instead_of_growing():
    """The admin shows songs-since-last-ad; it must not climb past a hundred."""
    from mammamiradio.scheduling.producer import next_segment_type_for

    config = _ad_capable_config(key=False, brands=True)
    config.pacing.songs_between_ads = 4
    config.pacing.songs_between_banter = 99
    state = _make_state()
    state.segments_produced = 6
    state.songs_since_banter = 0
    state.songs_since_ad = 167

    next_segment_type_for(state, config)
    assert state.songs_since_ad == 4

    state.songs_since_ad = 2  # below the threshold is left alone
    next_segment_type_for(state, config)
    assert state.songs_since_ad == 2


@pytest.mark.asyncio
async def test_an_unfillable_ad_break_airs_real_music_through_the_producer_loop(tmp_path):
    """Scenario 2 — nothing to fall back on.

    No AI key, no packaged clips, an empty normalization cache, and an ad break
    that is due. The real scheduler and the real producer loop run; the break
    must become a real music segment, and the ad writer must never be asked.

    The runway floor is pinned to zero on purpose. An empty queue otherwise
    trips the runway governor, which turns any natural ad into music by itself,
    and this test would pass with the availability check deleted.
    """
    state = _make_state()
    state.playlist[0].youtube_id = "yt_demo1"
    state.segments_produced = 6
    state.songs_since_ad = 9
    state.songs_since_banter = 0
    config = _ad_capable_config(key=False, brands=True)
    config.tmp_dir = tmp_path
    config.cache_dir = tmp_path
    config.pacing.songs_between_ads = 4
    config.pacing.songs_between_banter = 99
    queue: asyncio.Queue[Segment] = asyncio.Queue(maxsize=8)
    source_audio = tmp_path / "source.mp3"
    source_audio.write_bytes(b"\x00" * 2048)

    def fake_normalize(_src: Path, dst: Path, *_args, **_kwargs) -> None:
        dst.write_bytes(b"\x00" * 2048)

    write_ad = AsyncMock()
    with (
        patch(f"{PRODUCER_MODULE}.RUNWAY_FLOOR_SECONDS", 0),
        patch(f"{PRODUCER_MODULE}._pick_canned_clip", return_value=None),
        patch(f"{PRODUCER_MODULE}.download_track", new_callable=AsyncMock, return_value=source_audio),
        patch(f"{PRODUCER_MODULE}.normalize", side_effect=fake_normalize),
        patch(f"{PRODUCER_MODULE}.fetch_home_context", new_callable=AsyncMock),
        patch(f"{PRODUCER_MODULE}._probe_segment_duration", return_value=200.0),
        patch(f"{SCRIPTWRITER_MODULE}.write_ad", write_ad),
    ):
        await _run_until_queued(queue, state, config)

    seg = queue.get_nowait()
    assert seg.type == SegmentType.MUSIC
    assert seg.duration_sec > 0
    write_ad.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("boot_state", ["session_stopped", "empty_playlist"])
async def test_the_first_boot_step_settles_ad_capability_before_returning(boot_state):
    """Stopped and empty-playlist boots still settle the live pacing guard."""
    from mammamiradio.scheduling.producer import prewarm_first_segment

    config = _ad_capable_config(key=False, brands=True)
    config.pacing.songs_between_ads = 1
    config.pacing.songs_between_banter = 99
    state = _make_state()
    assert state.ad_programme_available is True  # what a restart starts from
    if boot_state == "session_stopped":
        state.session_stopped = True
    else:
        state.playlist = []
    queue: asyncio.Queue[Segment] = asyncio.Queue(maxsize=8)

    assert await prewarm_first_segment(queue, state, config) is False
    assert queue.empty()
    assert state.ad_programme_available is False


def test_brands_that_cannot_be_cast_count_as_no_brands():
    """A brand failing its voice-cast check never airs, so it cannot justify an ad."""
    from mammamiradio.scheduling.producer import ad_programme_block

    config = _ad_capable_config(key=True, brands=True)
    config.ads.brands[0].cast_eligible = False
    assert ad_programme_block(config) == "no_ad_brands"


def test_a_forced_ad_the_station_cannot_make_is_dropped_and_its_guard_released():
    from mammamiradio.scheduling.producer import _drop_unmakeable_forced_ad

    config = _ad_capable_config(key=False, brands=True)
    state = _make_state()
    state.set_force_next(SegmentType.AD)
    state.operator_force_pending = SegmentType.AD

    assert _drop_unmakeable_forced_ad(state, config) is True
    assert state.force_next is None
    assert state.operator_force_pending is None, "a stuck guard refuses every later tap"


def test_dropping_a_forced_ad_restores_the_operator_pick_it_displaced():
    """Mirrors the forced branch: a replaced operator pick is re-armed, not lost."""
    from mammamiradio.scheduling.producer import _drop_unmakeable_forced_ad

    config = _ad_capable_config(key=False, brands=True)
    state = _make_state()
    state.set_force_next(SegmentType.AD)
    state.operator_force_pending = SegmentType.BANTER

    assert _drop_unmakeable_forced_ad(state, config) is True
    assert state.force_next is SegmentType.BANTER
    assert state.operator_force_pending is SegmentType.BANTER


@pytest.mark.parametrize("forced", [SegmentType.AD, SegmentType.BANTER, None])
def test_forces_the_station_can_honour_are_left_alone(forced):
    from mammamiradio.scheduling.producer import _drop_unmakeable_forced_ad

    config = _ad_capable_config(key=forced is SegmentType.AD, brands=True)
    state = _make_state()
    if forced is not None:
        state.set_force_next(forced)

    assert _drop_unmakeable_forced_ad(state, config) is False
    assert state.force_next is forced


@pytest.mark.asyncio
async def test_a_forced_ad_armed_before_the_key_was_cleared_never_reaches_the_ad_writer(tmp_path):
    """The route saw a key; by the time the producer consumes the force, it is gone."""
    state = _make_state()
    state.playlist[0].youtube_id = "yt_demo1"
    state.segments_produced = 6
    state.songs_since_banter = 0
    state.set_force_next(SegmentType.AD)
    state.operator_force_pending = SegmentType.AD
    config = _ad_capable_config(key=False, brands=True)
    config.tmp_dir = tmp_path
    config.cache_dir = tmp_path
    config.pacing.songs_between_banter = 99
    queue: asyncio.Queue[Segment] = asyncio.Queue(maxsize=8)
    source_audio = tmp_path / "source.mp3"
    source_audio.write_bytes(b"\x00" * 2048)

    def fake_normalize(_src: Path, dst: Path, *_args, **_kwargs) -> None:
        dst.write_bytes(b"\x00" * 2048)

    write_ad = AsyncMock()
    with (
        patch(f"{PRODUCER_MODULE}.RUNWAY_FLOOR_SECONDS", 0),
        patch(f"{PRODUCER_MODULE}._pick_canned_clip", return_value=None),
        patch(f"{PRODUCER_MODULE}.download_track", new_callable=AsyncMock, return_value=source_audio),
        patch(f"{PRODUCER_MODULE}.normalize", side_effect=fake_normalize),
        patch(f"{PRODUCER_MODULE}.fetch_home_context", new_callable=AsyncMock),
        patch(f"{PRODUCER_MODULE}._probe_segment_duration", return_value=200.0),
        patch(f"{SCRIPTWRITER_MODULE}.write_ad", write_ad),
    ):
        await _run_until_queued(queue, state, config)

    assert queue.get_nowait().type == SegmentType.MUSIC
    write_ad.assert_not_called()
    assert state.operator_force_pending is None


@pytest.mark.asyncio
async def test_key_cleared_after_ad_selection_queues_recovery_instead_of_placeholder(tmp_path):
    """The render boundary rechecks capability after the schedule decision."""
    state = _make_state()
    state.songs_since_ad = 7
    config = _ad_capable_config(key=True, brands=True)
    config.tmp_dir = tmp_path
    config.cache_dir = tmp_path
    config.pacing.ad_spots_per_break = 1
    config.pacing.lookahead_segments = 2
    queue: asyncio.Queue[Segment] = asyncio.Queue(maxsize=8)
    host = config.hosts[0]
    recovery = Segment(
        type=SegmentType.SWEEPER,
        path=tmp_path / "recovery.mp3",
        metadata={"type": "sweeper", "rescue": True, "error_recovery": True},
    )
    recovery.path.write_bytes(b"recovery")

    def _select_then_clear_key(*_args, **_kwargs):
        config.anthropic_api_key = ""
        config.openai_api_key = ""
        return config.ads.brands[0], "classic_pitch", SonicWorld(), {}

    async def _write_voice(_text, _voice, output_path, **_kwargs):
        output_path.write_bytes(b"voice")

    async def _keep_voice(path, *_args, **_kwargs):
        return path

    imaging = MagicMock()
    imaging.core_break_foreground_source_ids.return_value = set()
    imaging.pick_ad_bumper.side_effect = lambda output_path, *_args, **_kwargs: output_path.write_bytes(b"bumper")
    imaging.ad_sfx_dir.return_value = None
    imaging.ad_beds_dir.return_value = None

    with (
        patch(f"{PRODUCER_MODULE}.next_segment_type", return_value=SegmentType.AD),
        patch(f"{PRODUCER_MODULE}._select_safe_ad_spot", side_effect=_select_then_clear_key) as select_spot,
        patch(
            f"{SCRIPTWRITER_MODULE}.write_transition",
            new_callable=AsyncMock,
            return_value=(host, "Pubblicità.", None),
        ),
        patch(f"{PRODUCER_MODULE}._prepare_music_handoff", new_callable=AsyncMock, return_value=None),
        patch(f"{PRODUCER_MODULE}.synthesize", new_callable=AsyncMock, side_effect=_write_voice),
        patch(f"{PRODUCER_MODULE}._try_crossfade", new_callable=AsyncMock, side_effect=_keep_voice),
        patch(f"{PRODUCER_MODULE}._make_imaging_lib", return_value=imaging),
        patch(
            f"{PRODUCER_MODULE}._producer_error_recovery_segment",
            new_callable=AsyncMock,
            return_value=recovery,
        ),
        patch(f"{PRODUCER_MODULE}.synthesize_ad", new_callable=AsyncMock) as synthesize_ad,
        patch(f"{PRODUCER_MODULE}.fetch_home_context", new_callable=AsyncMock),
        patch(
            f"{PRODUCER_MODULE}._render_music_track", new_callable=AsyncMock, side_effect=RuntimeError("offline")
        ) as render_music,
    ):
        await _run_until_queue_depth(queue, state, config, 2)

    queued = queue.get_nowait()
    assert queued is recovery
    assert queued.type is SegmentType.SWEEPER
    synthesize_ad.assert_not_awaited()
    assert state.last_ad_script == {}
    assert state.songs_since_ad == 7, "the unserved natural break must remain owed"
    select_spot.assert_called_once()
    render_music.assert_awaited_once()


@pytest.mark.asyncio
async def test_an_idle_producer_still_keeps_ad_capability_current():
    """With no listeners the producer never reaches a pacing decision, for minutes."""
    state = _make_state()
    state.listeners_active = 0
    state.ad_programme_available = True
    config = _ad_capable_config(key=False, brands=True)
    queue: asyncio.Queue[Segment] = asyncio.Queue(maxsize=8)

    task = asyncio.create_task(run_producer(queue, state, config))
    try:
        deadline = asyncio.get_event_loop().time() + 2.0
        while state.ad_programme_available and asyncio.get_event_loop().time() < deadline:
            await asyncio.sleep(0.02)
    finally:
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass

    assert state.ad_programme_available is False
    assert queue.empty(), "an idle producer must not have produced anything"


def test_a_key_the_provider_refused_counts_as_no_key():
    """``write_ad`` fails on a refused key and airs the brand fallback."""
    from mammamiradio.scheduling.producer import ad_programme_block

    config = _ad_capable_config(key=True, brands=True)
    state = _make_state()
    state.anthropic_key_status = "rejected"
    assert ad_programme_block(config, state) == "no_ai_key"


def test_a_refused_key_does_not_block_ads_while_another_key_works():
    from mammamiradio.scheduling.producer import ad_programme_block

    config = _ad_capable_config(key=True, brands=True)
    config.openai_api_key = "test-key"
    state = _make_state()
    state.anthropic_key_status = "rejected"
    state.openai_key_status = "unverified"
    assert ad_programme_block(config, state) is None


def test_a_key_without_an_ad_route_does_not_mask_a_refused_ad_provider():
    from mammamiradio.scheduling.producer import ad_programme_block

    config = _ad_capable_config(key=True, brands=True)
    config.openai_api_key = "test-key"
    for profile in config.models.profiles.values():
        profile["openai"].pop("creative", None)
    state = _make_state()
    state.anthropic_key_status = "rejected"
    assert ad_programme_block(config, state) == "no_ai_key"


@pytest.mark.parametrize("status", ["unverified", "valid"])
def test_only_a_definitive_refusal_blocks_ads(status):
    """Quota, rate-limit and network trouble leave the verdict unverified, not refused."""
    from mammamiradio.scheduling.producer import ad_programme_block

    config = _ad_capable_config(key=True, brands=True)
    state = _make_state()
    state.anthropic_key_status = status
    assert ad_programme_block(config, state) is None


def test_a_forced_ad_on_a_refused_key_is_dropped():
    from mammamiradio.scheduling.producer import _drop_unmakeable_forced_ad

    config = _ad_capable_config(key=True, brands=True)
    state = _make_state()
    state.anthropic_key_status = "rejected"
    state.set_force_next(SegmentType.AD)
    state.operator_force_pending = SegmentType.AD

    assert _drop_unmakeable_forced_ad(state, config) is True
    assert state.operator_force_pending is None


# ---------------------------------------------------------------------------
# Parked Jamendo lease at the producer boundary
# ---------------------------------------------------------------------------


def _parked_jamendo_client():
    import httpx

    item = {
        "id": "12345",
        "name": "Una Canzone",
        "artist_name": "Artista Aperto",
        "duration": 180,
        "shareurl": "https://www.jamendo.com/track/12345/example",
        "audio": "https://storage.jamendo.com/download/track.mp3?token=private",
        "license_ccurl": "https://creativecommons.org/licenses/by/4.0/",
    }

    def handler(request: httpx.Request) -> httpx.Response:
        payload = {"headers": {"status": "success", "code": 0}, "results": [item]}
        return httpx.Response(200, json=payload, request=request)

    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


def _parked_jamendo_worker(candidate, operation_dir: Path, on_normalizing):
    from mammamiradio.playlist import jamendo_transient as jt

    on_normalizing()
    final = operation_dir / "normalized.mp3"
    final.write_bytes(b"normalized-jamendo-audio")
    return jt._PreparedArtifact(final, hashlib.sha256(final.read_bytes()).hexdigest(), 180.0, 4096)


async def _wait_for_jamendo_state(provider, expected: str) -> None:
    for _ in range(400):
        if provider.status()["state"] == expected:
            return
        await asyncio.sleep(0.005)
    raise AssertionError(f"provider did not reach {expected}: {provider.status()}")


async def _start_parked_jamendo(work_dir: Path, client):
    """Start a real provider, let its prepared track go unused, and park it."""
    from mammamiradio.playlist import jamendo_transient as jt

    provider = jt.JamendoStreamProvider(work_dir, lambda: 0, http_client=client, stream_worker=_parked_jamendo_worker)
    await provider.start(enabled=True, client_id="client_id_12345678", noncommercial_acknowledged=True)
    await _wait_for_jamendo_state(provider, "ready")
    # The done callback can clear the preparation task after the state reads ready.
    for _ in range(400):
        if provider._task is None:
            break
        await asyncio.sleep(0.005)
    assert provider._task is None
    lease = provider._lease
    assert lease is not None
    provider._expire_ready_lease(lease.lease_id)
    assert provider.status()["standby"] is True
    return provider


@pytest.mark.asyncio
async def test_parked_jamendo_miss_queues_base_music_and_wakes_provider(tmp_path):
    """Normal: a parked miss must air base rotation at once and start one preparation."""
    from mammamiradio.scheduling.producer import RenderedMusicTrack

    rendered_path = tmp_path / "rendered.mp3"
    rendered_path.write_bytes(b"audio")

    async def _render(track, *_args, **_kwargs):
        return RenderedMusicTrack(track=track, path=rendered_path, cache_path=rendered_path, cache_hit=True)

    client = _parked_jamendo_client()
    provider = await _start_parked_jamendo(tmp_path / "jamendo", client)
    try:
        state = StationState(
            playlist=[Track(title="Canzone Uno", artist="Artista", duration_ms=200_000, spotify_id="demo1")],
            listeners_active=1,
            jamendo_base_music_since_last=2,
        )
        assert state.jamendo_insert_eligible()
        config = _make_config()
        config.tmp_dir = tmp_path
        config.cache_dir = tmp_path
        queue: asyncio.Queue[Segment] = asyncio.Queue(maxsize=8)

        with (
            patch(f"{PRODUCER_MODULE}.next_segment_type", return_value=SegmentType.MUSIC),
            patch(f"{PRODUCER_MODULE}._render_music_track", side_effect=_render),
            patch(f"{PRODUCER_MODULE}._probe_segment_duration", return_value=200.0),
            patch(f"{PRODUCER_MODULE}.fetch_home_context", new_callable=AsyncMock),
        ):
            await _run_until_queued(queue, state, config, jamendo_provider=provider)

        seg = queue.get_nowait()
        assert seg.type == SegmentType.MUSIC
        assert seg.metadata.get("audio_source") != "jamendo_transient"
        assert seg.metadata.get("title_only") == "Canzone Uno"
        # The miss is the demand signal: the provider leaves standby and prepares.
        assert provider.status()["standby"] is False
        await _wait_for_jamendo_state(provider, "ready")
    finally:
        await provider.stop()
        await client.aclose()


@pytest.mark.asyncio
async def test_parked_jamendo_miss_with_no_usable_audio_reaches_recovery_sweeper(tmp_path):
    """Empty fallback: parked Jamendo, failed render, no canned clips, no norm cache.

    The parked miss must not stall or queue silence: the producer still reaches
    the bounded recovery sweeper, and the miss wakes Jamendo for the next slot.
    """
    from mammamiradio.scheduling import producer

    client = _parked_jamendo_client()
    provider = await _start_parked_jamendo(tmp_path / "jamendo", client)
    recovery_path = tmp_path / "recovery.mp3"
    recovery_path.write_bytes(b"recovery")
    recovery = Segment(
        type=SegmentType.SWEEPER,
        path=recovery_path,
        metadata={"type": "sweeper", "rescue": True, "error_recovery": True, "title": "Recovery sweeper"},
    )
    orig_last_music = producer._last_music_file
    producer._last_music_file = None
    try:
        state = StationState(
            playlist=[Track(title="Canzone Uno", artist="Artista", duration_ms=200_000, spotify_id="demo1")],
            listeners_active=1,
            jamendo_base_music_since_last=2,
        )
        config = _make_config()
        config.tmp_dir = tmp_path
        config.cache_dir = tmp_path
        config.music_dir = tmp_path / "empty-music"
        queue: asyncio.Queue[Segment] = asyncio.Queue(maxsize=8)

        with (
            patch(f"{PRODUCER_MODULE}.next_segment_type", return_value=SegmentType.MUSIC),
            patch(
                f"{PRODUCER_MODULE}._render_music_track", new_callable=AsyncMock, side_effect=RuntimeError("no audio")
            ),
            patch(f"{PRODUCER_MODULE}._pick_canned_clip", return_value=None),
            patch(f"{PRODUCER_MODULE}.select_norm_cache_rescue", return_value=None),
            patch(f"{PRODUCER_MODULE}._build_recovery_sweeper_segment", new_callable=AsyncMock, return_value=recovery),
            patch(
                f"{PRODUCER_MODULE}.generate_silence",
                side_effect=AssertionError("silence is never a producer recovery fallback"),
                create=True,
            ) as mock_silence,
            patch(f"{PRODUCER_MODULE}._prefetch_next", new_callable=AsyncMock),
            patch(f"{PRODUCER_MODULE}.fetch_home_context", new_callable=AsyncMock),
        ):
            await _run_until_queued(queue, state, config, jamendo_provider=provider)

        seg = queue.get_nowait()
        assert seg.type == SegmentType.SWEEPER
        assert seg.metadata.get("error_recovery") is True
        mock_silence.assert_not_called()
        assert provider.status()["standby"] is False
    finally:
        producer._last_music_file = orig_last_music
        await provider.stop()
        await client.aclose()


@pytest.mark.asyncio
async def test_parked_jamendo_after_stopped_session_resumes_with_audio(tmp_path):
    """Post-restart: a stopped session with a parked provider queues nothing until resume,
    then a reconnecting listener gets base music at once while Jamendo wakes.
    """
    from mammamiradio.scheduling.producer import RenderedMusicTrack

    rendered_path = tmp_path / "rendered.mp3"
    rendered_path.write_bytes(b"audio")

    async def _render(track, *_args, **_kwargs):
        return RenderedMusicTrack(track=track, path=rendered_path, cache_path=rendered_path, cache_hit=True)

    client = _parked_jamendo_client()
    provider = await _start_parked_jamendo(tmp_path / "jamendo", client)
    state = StationState(
        playlist=[Track(title="Canzone Uno", artist="Artista", duration_ms=200_000, spotify_id="demo1")],
        listeners_active=1,
        jamendo_base_music_since_last=2,
        session_stopped=True,
    )
    parked_on_stop = asyncio.Event()

    class ObservedResume(asyncio.Event):
        async def wait(self):
            parked_on_stop.set()
            return await super().wait()

    state.resume_event = ObservedResume()
    config = _make_config()
    config.tmp_dir = tmp_path
    config.cache_dir = tmp_path
    queue: asyncio.Queue[Segment] = asyncio.Queue(maxsize=8)

    with (
        patch(f"{PRODUCER_MODULE}.next_segment_type", return_value=SegmentType.MUSIC),
        patch(f"{PRODUCER_MODULE}._pick_canned_clip", return_value=None),
        patch(f"{PRODUCER_MODULE}._render_music_track", side_effect=_render),
        patch(f"{PRODUCER_MODULE}._probe_segment_duration", return_value=200.0),
        patch(f"{PRODUCER_MODULE}._prefetch_next", new_callable=AsyncMock),
        patch(f"{PRODUCER_MODULE}.fetch_home_context", new_callable=AsyncMock),
    ):
        task = asyncio.create_task(run_producer(queue, state, config, jamendo_provider=provider))
        try:
            await asyncio.wait_for(parked_on_stop.wait(), timeout=2)
            # Stopped: nothing queued and Jamendo stays parked (no demand yet).
            assert queue.empty()
            assert provider.status()["standby"] is True
            state.session_stopped = False
            state.resume_event.set()
            seg = await asyncio.wait_for(queue.get(), timeout=5)
            assert seg.type == SegmentType.MUSIC
            assert seg.metadata.get("audio_source") != "jamendo_transient"
            assert seg.metadata.get("title_only") == "Canzone Uno"
            assert provider.status()["standby"] is False
        finally:
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
            await provider.stop()
            await client.aclose()


@pytest.mark.asyncio
async def test_restarted_jamendo_provider_is_not_parked_and_airs(tmp_path):
    """A provider started fresh after a stop is not parked: it prepares and airs."""
    from mammamiradio.playlist import jamendo_transient as jt

    client = _parked_jamendo_client()
    parked = await _start_parked_jamendo(tmp_path / "jamendo", client)
    await parked.stop()
    restarted = jt.JamendoStreamProvider(
        tmp_path / "jamendo", lambda: 0, http_client=client, stream_worker=_parked_jamendo_worker
    )
    try:
        await restarted.start(enabled=True, client_id="client_id_12345678", noncommercial_acknowledged=True)
        await _wait_for_jamendo_state(restarted, "ready")
        assert restarted.status()["standby"] is False
        state = StationState(playlist=[], listeners_active=1)
        config = _make_config()
        config.tmp_dir = tmp_path
        config.cache_dir = tmp_path
        config.music_dir = tmp_path / "empty-music"
        queue: asyncio.Queue[Segment] = asyncio.Queue(maxsize=8)

        with (
            patch(f"{PRODUCER_MODULE}.next_segment_type", return_value=SegmentType.MUSIC),
            patch(f"{PRODUCER_MODULE}.fetch_home_context", new_callable=AsyncMock),
        ):
            await _run_until_queued(queue, state, config, jamendo_provider=restarted)

        seg = queue.get_nowait()
        assert seg.type == SegmentType.MUSIC
        assert seg.metadata.get("audio_source") == "jamendo_transient"
    finally:
        await restarted.stop()
        await client.aclose()


@pytest.mark.asyncio
async def test_parked_jamendo_miss_with_empty_playlist_airs_recovery_banter_and_wakes(tmp_path):
    """A Jamendo-only station: the parked miss airs recovery banter and wakes the provider."""
    client = _parked_jamendo_client()
    provider = await _start_parked_jamendo(tmp_path / "jamendo", client)
    try:
        state = StationState(playlist=[], listeners_active=1, jamendo_base_music_since_last=2)
        assert state.jamendo_insert_eligible()
        config = _make_config()
        config.tmp_dir = tmp_path
        config.cache_dir = tmp_path
        config.music_dir = tmp_path / "empty-music"
        queue: asyncio.Queue[Segment] = asyncio.Queue(maxsize=8)
        host = config.hosts[0]
        banter_lines = [(host, "Restiamo in onda.")]

        with (
            patch(f"{PRODUCER_MODULE}.next_segment_type", return_value=SegmentType.MUSIC),
            patch(f"{SCRIPTWRITER_MODULE}.has_script_llm", return_value=True),
            patch(f"{SCRIPTWRITER_MODULE}.write_banter", new_callable=AsyncMock, return_value=(banter_lines, None)),
            patch(
                f"{SCRIPTWRITER_MODULE}.write_transition",
                new_callable=AsyncMock,
                return_value=(host, "Allora...", None),
            ),
            patch(f"{PRODUCER_MODULE}.synthesize", new_callable=AsyncMock, return_value=_fake_path()),
            patch(f"{PRODUCER_MODULE}.synthesize_dialogue", new_callable=AsyncMock, return_value=_fake_path()),
            patch(f"{PRODUCER_MODULE}._try_crossfade", new_callable=AsyncMock, return_value=_fake_path()),
            patch(f"{PRODUCER_MODULE}.concat_files", return_value=_fake_path()),
            patch(f"{PRODUCER_MODULE}.fetch_home_context", new_callable=AsyncMock),
        ):
            await _run_until_queued(queue, state, config, jamendo_provider=provider, timeout=2.0)

        assert queue.get_nowait().type == SegmentType.BANTER
        assert provider.status()["standby"] is False
        await _wait_for_jamendo_state(provider, "ready")
    finally:
        await provider.stop()
        await client.aclose()
