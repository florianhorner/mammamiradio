"""Song rounds and stock news when nothing is usable, and after a stopped restart."""

from __future__ import annotations

import asyncio
import time
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
from fastapi import FastAPI

import mammamiradio.hosts.scriptwriter as scriptwriter_module
from mammamiradio.core.config import load_config
from mammamiradio.core.models import Segment, SegmentType, StationState
from mammamiradio.core.packaged_assets import DEMO_ASSETS_DIR
from mammamiradio.hosts.scriptwriter import is_stock_news_flash
from mammamiradio.media.starter import StarterCatalogError, load_starter_tracks, starter_source
from mammamiradio.scheduling.producer import run_producer
from mammamiradio.web.mp3_frames import (
    _skip_id3_and_xing_header,
    build_playable_mpeg1_layer3_frame_index,
    mpeg1_l3_bitrate_kbps,
)
from mammamiradio.web.streamer import LiveStreamHub, StreamPacer, _audio_generator, router

TOML_PATH = str(Path(__file__).resolve().parents[2] / "radio.toml")
PRODUCER_MODULE = "mammamiradio.scheduling.producer"


@pytest.fixture(autouse=True)
def _fresh_news(monkeypatch):
    monkeypatch.setattr(scriptwriter_module, "_news_flash_bag", {})
    monkeypatch.setattr(scriptwriter_module, "_news_flash_last", {})


@pytest.fixture()
def config(tmp_path: Path):
    cfg = load_config(TOML_PATH)
    cfg.anthropic_api_key = ""
    cfg.openai_api_key = ""
    cfg.admin_password = ""
    cfg.admin_token = ""
    cfg.is_addon = False
    cfg.party_mode = None
    cfg.homeassistant.enabled = False
    cfg.audio.boundary_imaging = False
    cfg.pacing.lookahead_segments = 1
    cfg.cache_dir = tmp_path
    cfg.tmp_dir = tmp_path / "scratch"
    cfg.tmp_dir.mkdir()
    return cfg


def _state(**fields) -> StationState:
    tracks = load_starter_tracks()
    return StationState(playlist=tracks, playlist_source=starter_source(len(tracks)), listeners_active=1, **fields)


def _empty_container(due: SegmentType) -> ExitStack:
    """No packaged clip and no cached song; conftest already keeps every voice offline."""
    stack = ExitStack()
    stack.enter_context(patch(f"{PRODUCER_MODULE}.next_segment_type", return_value=due))
    stack.enter_context(patch(f"{PRODUCER_MODULE}._pick_canned_clip", return_value=None))
    stack.enter_context(patch(f"{PRODUCER_MODULE}._recorded_news_flash", return_value=None))
    stack.enter_context(patch(f"{PRODUCER_MODULE}.select_norm_cache_rescue", return_value=None))
    return stack


def _working_voice(spoken: list[str]) -> ExitStack:
    async def _speak(text: str, _voice: str, path: Path, **_kwargs) -> Path:
        spoken.append(text)
        path.write_bytes(b"\0" * 2048)
        return path

    async def _dry(path: Path, *_args, **_kwargs) -> Path:
        return path

    stack = ExitStack()
    stack.enter_context(patch(f"{PRODUCER_MODULE}.synthesize", side_effect=_speak))
    stack.enter_context(patch(f"{PRODUCER_MODULE}._try_crossfade", side_effect=_dry))
    stack.enter_context(patch(f"{PRODUCER_MODULE}._apply_and_adopt_talk_bed", side_effect=_dry))
    stack.enter_context(patch(f"{PRODUCER_MODULE}._probe_segment_duration", return_value=6.0))
    return stack


async def _produce(state: StationState, config, *, resume: bool = False) -> Segment:
    """Run the real producer loop until it queues a segment."""
    queue: asyncio.Queue[Segment] = asyncio.Queue(maxsize=8)
    task = asyncio.create_task(run_producer(queue, state, config))
    try:
        if resume:
            await asyncio.sleep(0.05)
            assert queue.empty()
            state.session_stopped = False
            state.resume_event.set()
        return await asyncio.wait_for(queue.get(), timeout=8)
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


def _play_round(state: StationState) -> list[str]:
    played = []
    for index in range(len(state.playlist)):
        track = state.select_next_track()
        assert state.reserve_music_admission(f"round-{index}", track) is True
        assert state.commit_music_admission(f"round-{index}") is True
        played.append(track.cache_key)
    return played


def _queue_rest_of_round(state: StationState) -> list[str]:
    queued = []
    for index in range(len(state.playlist) - 1):
        track = state.select_next_track()
        assert state.reserve_music_admission(f"rest-{index}", track) is True
        queued.append(track.cache_key)
    return queued


@pytest.mark.asyncio
@pytest.mark.parametrize("voice", ["working", "offline"])
async def test_new_round_without_a_usable_song_airs_recovery_audio_and_loses_no_song(config, voice) -> None:
    """Empty-fallback scenario: the round is over and no built-in song can be read."""
    state = _state()
    round_one = _play_round(state)
    sweeper = config.tmp_dir / "sweeper.mp3"
    sweeper.write_bytes(b"\0" * 2048)

    with (
        _empty_container(SegmentType.MUSIC),
        patch("mammamiradio.media.starter.resolve_starter_track", side_effect=StarterCatalogError("unreadable")),
        patch(
            f"{PRODUCER_MODULE}._render_sweeper_audio",
            new_callable=AsyncMock,
            return_value=sweeper,
            side_effect=None if voice == "working" else RuntimeError("no voice"),
        ),
        patch(f"{PRODUCER_MODULE}.validate_segment_audio"),
        patch(f"{PRODUCER_MODULE}._probe_segment_duration", return_value=2.0),
    ):
        recovery = await _produce(state, config)

    assert recovery.metadata["rescue"] is True
    assert recovery.duration_sec == 2.0
    if voice == "working":
        assert recovery.path == sweeper
    else:
        assert recovery.metadata["audio_source"] == "emergency_tone"
        assert recovery.path.is_file()
    assert state.starter_cycle_remaining == set(round_one)
    assert state.music_admission_reservations == {}

    with _empty_container(SegmentType.MUSIC):
        song = await _produce(state, config)
    opener = state.music_admission_reservations[song.metadata["queue_id"]].cache_key
    assert opener != round_one[-1]
    assert sorted([opener, *_queue_rest_of_round(state)]) == sorted(round_one)


@pytest.mark.asyncio
@pytest.mark.parametrize("available", [True, False], ids=["continuity", "last-resort"])
@pytest.mark.parametrize("resume", [False, True], ids=["running", "stopped-restart"])
async def test_recovery_keeps_the_stream_format(config, available, resume) -> None:
    state = _state(session_stopped=resume)
    with (
        patch(f"{PRODUCER_MODULE}.next_segment_type", return_value=SegmentType.MUSIC)
        if available
        else _empty_container(SegmentType.MUSIC),
        patch("mammamiradio.media.starter.resolve_starter_track", side_effect=StarterCatalogError("unreadable")),
    ):
        recovery = await _produce(state, config, resume=resume)

    expected = "continuity_1.mp3" if available else "emergency_tone.mp3"
    assert recovery.path == DEMO_ASSETS_DIR / "recovery" / expected
    assert recovery.metadata["rescue"] is True

    opening = DEMO_ASSETS_DIR / "first_listen" / "first_listen_show.mp3"
    stream = bytearray()
    for path in (opening, recovery.path, opening):
        with path.open("rb") as source:
            _skip_id3_and_xing_header(source)
            stream.extend(source.read())
    data = bytes(stream)
    index = build_playable_mpeg1_layer3_frame_index(data)
    assert index.sample_rate == config.audio.sample_rate
    for frame in index.frames:
        header = data[frame.byte_start : frame.byte_start + 4]
        assert header[3] >> 6 != 3, "mono frame in a stereo stream"
        assert mpeg1_l3_bitrate_kbps(header) == config.audio.bitrate


@pytest.mark.asyncio
async def test_stock_news_without_a_voice_airs_recovery_audio_and_returns_later(config) -> None:
    """Empty-fallback scenario: a stock line is ready, but nothing can speak it."""
    state = _state()

    with _empty_container(SegmentType.NEWS_FLASH):
        recovery = await _produce(state, config)

    assert recovery.type is not SegmentType.NEWS_FLASH
    assert recovery.metadata["audio_source"] == "emergency_tone"
    assert recovery.duration_sec > 0
    assert recovery.path.is_file()

    spoken: list[str] = []
    with _empty_container(SegmentType.NEWS_FLASH), _working_voice(spoken):
        flash = await _produce(state, config)
    assert flash.type is SegmentType.NEWS_FLASH
    assert is_stock_news_flash(spoken[-1])


@pytest.mark.asyncio
async def test_stock_news_airs_after_a_stopped_restart(config) -> None:
    """Post-restart scenario: the producer starts stopped, then Resume lets it work."""
    state = _state(session_stopped=True)
    spoken: list[str] = []

    with _empty_container(SegmentType.NEWS_FLASH), _working_voice(spoken):
        flash = await _produce(state, config, resume=True)

    assert flash.type is SegmentType.NEWS_FLASH
    assert is_stock_news_flash(spoken[-1])


@pytest.mark.asyncio
@pytest.mark.parametrize("shuffled", [False, True])
async def test_listener_after_a_stopped_restart_hears_the_first_song_of_the_round(
    config, monkeypatch, shuffled
) -> None:
    """Post-restart scenario: the stop flag survived, a listener connects, then Start."""
    from mammamiradio import main

    app = FastAPI()
    app.include_router(router)
    app.state.queue = asyncio.Queue()
    app.state.skip_event = asyncio.Event()
    app.state.config = config
    app.state.start_time = time.time()
    app.state.stream_hub = LiveStreamHub()
    app.state.stream_pacer_factory = lambda rate: StreamPacer(rate, target_lead_seconds=0.0)
    tracks = load_starter_tracks()
    marker = config.cache_dir / "session_stopped.flag"
    marker.touch()
    monkeypatch.setattr(main, "app", app)
    monkeypatch.setattr(main, "load_config", lambda: config)
    monkeypatch.setattr(
        main, "fetch_startup_playlist", lambda *_args, **_kwargs: (tracks, starter_source(len(tracks)), "")
    )
    monkeypatch.setattr(main, "run_producer", AsyncMock())

    await main.startup()
    state = app.state.station_state
    connected = asyncio.Event()

    async def _is_disconnected() -> bool:
        connected.set()
        return False

    stream = _audio_generator(MagicMock(app=app, is_disconnected=_is_disconnected), prelude=False)
    first_bytes = asyncio.create_task(anext(stream))
    try:
        await asyncio.wait_for(connected.wait(), timeout=5)
        assert state.session_stopped and marker.exists() and not first_bytes.done()
        transport = httpx.ASGITransport(app=app, client=("127.0.0.1", 12345))
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            if shuffled:
                assert (await client.post("/api/shuffle")).json()["ok"] is True
            assert (await client.post("/api/resume")).status_code == 200
        heard = await asyncio.wait_for(first_bytes, timeout=5)
        assert not marker.exists()
        title = state.now_streaming["metadata"]["title_only"]
        opener = next(track for track in state.playlist if track.title == title)
        assert heard in opener.local_path.read_bytes()
        order = [opener.cache_key, *_queue_rest_of_round(state)]
        listed = [track.cache_key for track in state.playlist]
        assert sorted(order) == sorted(listed)
        assert order == (listed if shuffled else state.starter_lap_order)
    finally:
        first_bytes.cancel()
        await asyncio.gather(first_bytes, return_exceptions=True)
        await stream.aclose()
        await main.shutdown()
