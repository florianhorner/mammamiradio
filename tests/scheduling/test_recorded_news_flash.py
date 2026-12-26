"""Stock news flashes play Marco's and Giulia's recordings, and no line is lost unheard."""

from __future__ import annotations

import asyncio
import hashlib
import shutil
from collections.abc import Callable
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest

import mammamiradio.hosts.scriptwriter as scriptwriter_module
from mammamiradio.audio.tts import TTSUnavailableError
from mammamiradio.core.config import load_config
from mammamiradio.core.models import GenerationWasteReason, Segment, SegmentType, StationState
from mammamiradio.core.packaged_assets import DEMO_ASSETS_DIR
from mammamiradio.core.spoken_assets import approved_spoken_asset_entries
from mammamiradio.hosts.scriptwriter import _NEWS_FLASH_STOCK
from mammamiradio.media.starter import load_starter_tracks, starter_source
from mammamiradio.scheduling import producer
from mammamiradio.scheduling.producer import run_producer
from mammamiradio.scheduling.queue_mutations import discard_queued_segment

TOML_PATH = str(Path(__file__).resolve().parents[2] / "radio.toml")
PRODUCER_MODULE = "mammamiradio.scheduling.producer"
SCRIPTWRITER_MODULE = "mammamiradio.hosts.scriptwriter"
RECORDINGS = {entry.transcript: entry for entry in approved_spoken_asset_entries("news")}


@pytest.fixture(autouse=True)
def _fresh_news(monkeypatch):
    monkeypatch.setattr(scriptwriter_module, "_news_flash_bag", {})
    monkeypatch.setattr(scriptwriter_module, "_news_flash_last", {})
    monkeypatch.setattr(producer, "_canned_clip_cache", {})
    monkeypatch.setattr(producer, "RUNWAY_FLOOR_SECONDS", 0)


@pytest.fixture(params=["en", "it"])
def language(request) -> str:
    return request.param


@pytest.fixture()
def config(tmp_path: Path, language: str):
    cfg = load_config(TOML_PATH)
    cfg.anthropic_api_key = ""
    cfg.openai_api_key = ""
    cfg.is_addon = False
    cfg.party_mode = None
    cfg.homeassistant.enabled = False
    cfg.pacing.lookahead_segments = 1
    cfg.super_italian_mode = language == "it"
    cfg.station.language = "it"
    cfg.cache_dir = tmp_path
    cfg.tmp_dir = tmp_path / "scratch"
    cfg.tmp_dir.mkdir()
    return cfg


@pytest.fixture()
def state() -> StationState:
    tracks = load_starter_tracks()
    return StationState(playlist=tracks, playlist_source=starter_source(len(tracks)), listeners_active=1)


@pytest.fixture()
def voiced():
    """Record every line sent to a live voice; the voice itself always works."""
    lines: list[str] = []

    async def _speak(text: str, _voice: str, path: Path, **_kwargs) -> Path:
        lines.append(text)
        path.write_bytes(b"\0" * 2048)
        return path

    async def _dry(path: Path, *_args, **_kwargs) -> Path:
        return path

    with (
        patch(f"{PRODUCER_MODULE}.next_segment_type", return_value=SegmentType.NEWS_FLASH),
        patch(f"{PRODUCER_MODULE}.synthesize", side_effect=_speak),
        patch(f"{PRODUCER_MODULE}._try_crossfade", side_effect=_dry),
        patch(f"{PRODUCER_MODULE}._apply_and_adopt_talk_bed", side_effect=_dry),
        patch(f"{PRODUCER_MODULE}._probe_segment_duration", return_value=6.0),
    ):
        yield lines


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
        state.queued_segments.clear()


async def _until(done: Callable[[], object]) -> None:
    async with asyncio.timeout(8):
        while not done():
            await asyncio.sleep(0.01)


def _line(state: StationState) -> str:
    return state.last_banter_script[0]["text"]


def _unused(language: str) -> list[str]:
    return scriptwriter_module._news_flash_bag[language]


def _assert_plays_the_recording(flash: Segment, state: StationState, language: str) -> None:
    line = _line(state)
    entry = RECORDINGS[line]
    assert line in _NEWS_FLASH_STOCK[language]
    assert flash.type is SegmentType.NEWS_FLASH
    assert flash.path == DEMO_ASSETS_DIR / entry.relative_path
    assert hashlib.sha256(flash.path.read_bytes()).hexdigest() == entry.sha256
    assert flash.ephemeral is False
    assert flash.metadata["host"] == entry.cast[0] == state.last_banter_script[0]["host"]
    assert flash.metadata["has_music_tail"] is False


@pytest.mark.asyncio
async def test_without_a_key_a_whole_round_plays_every_recording_of_the_language(
    config, state, voiced, language
) -> None:
    aired = []
    for _ in range(12):
        flash = await _produce(state, config)
        _assert_plays_the_recording(flash, state, language)
        state.on_stream_segment(flash)
        flash.release()
        aired.append(_line(state))

    assert set(aired) == set(_NEWS_FLASH_STOCK[language])
    assert voiced == []


@pytest.mark.asyncio
@pytest.mark.parametrize("answer", [RuntimeError("writer down"), {"text": ""}, {}])
async def test_a_failed_or_empty_ai_answer_plays_a_recording(config, state, voiced, language, answer) -> None:
    config.anthropic_api_key = "test-key"
    failed = isinstance(answer, Exception)
    with patch(
        f"{SCRIPTWRITER_MODULE}._generate_json_response",
        new_callable=AsyncMock,
        side_effect=answer if failed else None,
        return_value=None if failed else answer,
    ) as writer:
        flash = await _produce(state, config)

    writer.assert_awaited()
    _assert_plays_the_recording(flash, state, language)
    assert voiced == []


def _change_hosts(config, change: str) -> None:
    for host in config.hosts:
        if change == "names":
            host.name = {"Marco": "Piero", "Giulia": "Carla"}.get(host.name, host.name)
        elif change == "voices":
            host.voice = f"own-{host.voice}"


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["names", "voices"])
async def test_own_hosts_keep_reading_the_news_when_the_ai_fails(config, state, voiced, language, change) -> None:
    config.anthropic_api_key = "test-key"
    _change_hosts(config, change)
    with patch(f"{SCRIPTWRITER_MODULE}._generate_json_response", side_effect=RuntimeError("writer down")):
        flash = await _produce(state, config)

    assert voiced == [_line(state)]
    assert voiced[0] in _NEWS_FLASH_STOCK[language]
    assert flash.ephemeral is True
    assert flash.metadata["host"] in {host.name for host in config.hosts}


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["names", "voices"])
async def test_without_a_key_own_hosts_get_the_recordings_like_the_recorded_chats(
    config, state, voiced, language, change
) -> None:
    _change_hosts(config, change)
    flash = await _produce(state, config)

    _assert_plays_the_recording(flash, state, language)
    assert voiced == []


@pytest.mark.asyncio
async def test_a_host_who_stayed_keeps_the_recordings_when_the_ai_fails(config, language) -> None:
    config.anthropic_api_key = "test-key"
    giulia = next(host for host in config.hosts if host.name == "Giulia")
    giulia.voice = "own-voice"

    for line in _NEWS_FLASH_STOCK[language]:
        recording = await producer._recorded_news_flash(line, config)
        assert (recording is not None) == (RECORDINGS[line].cast == ("Marco",))


@pytest.mark.asyncio
async def test_news_written_by_the_ai_is_still_voiced_live(config, state, voiced, language) -> None:
    config.anthropic_api_key = "test-key"
    host = config.hosts[0]
    with patch(
        f"{SCRIPTWRITER_MODULE}.write_news_flash",
        new_callable=AsyncMock,
        return_value=(host, "The studio cat has learned to whistle.", "culture"),
    ):
        flash = await _produce(state, config)

    assert voiced == ["The studio cat has learned to whistle."]
    assert flash.metadata["host"] == host.name
    assert flash.ephemeral is True
    assert scriptwriter_module._news_flash_bag == {}
    flash.release()
    assert scriptwriter_module._news_flash_bag == {}


@pytest.fixture(params=["missing", "broken", "no_manifest"])
def damaged_recordings(request, tmp_path: Path, monkeypatch) -> None:
    root = tmp_path / "demo"
    shutil.copytree(DEMO_ASSETS_DIR / "news", root / "news")
    shutil.copy2(DEMO_ASSETS_DIR / "spoken_assets.json", root)
    if request.param == "no_manifest":
        (root / "spoken_assets.json").unlink()
    for recording in (root / "news").glob("*.mp3"):
        if request.param == "missing":
            recording.unlink()
        elif request.param == "broken":
            recording.write_bytes(recording.read_bytes()[:-400])
    monkeypatch.setattr(producer, "_DEMO_ASSETS_DIR", root)


@pytest.mark.asyncio
async def test_a_recording_that_cannot_play_has_the_same_line_voiced_live(
    config, state, voiced, language, damaged_recordings
) -> None:
    flash = await _produce(state, config)

    assert flash.type is SegmentType.NEWS_FLASH
    assert flash.ephemeral is True
    assert flash.path.parent == config.tmp_dir
    assert voiced == [_line(state)]
    assert voiced[0] in _NEWS_FLASH_STOCK[language]
    assert len(_unused(language)) == 11


@pytest.mark.asyncio
async def test_a_recording_plays_after_a_stopped_restart(config, state, voiced, language) -> None:
    state.session_stopped = True

    flash = await _produce(state, config, resume=True)

    _assert_plays_the_recording(flash, state, language)
    assert voiced == []


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", [TTSUnavailableError("no voice route"), RuntimeError("encoder down")])
async def test_a_line_no_voice_could_read_stays_in_the_round(
    config, state, voiced, language, damaged_recordings, failure
) -> None:
    spoken: list[str] = []

    async def _fail(text: str, *_args, **_kwargs) -> Path:
        spoken.append(text)
        state.session_stopped = True
        raise failure

    queue: asyncio.Queue[Segment] = asyncio.Queue(maxsize=8)
    with patch(f"{PRODUCER_MODULE}.synthesize", side_effect=_fail):
        task = asyncio.create_task(run_producer(queue, state, config))
        try:
            await _until(lambda: spoken)
            await asyncio.sleep(0.05)
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    assert sorted(_unused(language)) == sorted(_NEWS_FLASH_STOCK[language])
    assert _unused(language)[0] == spoken[0]


@pytest.mark.asyncio
async def test_a_flash_dropped_before_it_is_queued_keeps_its_line(config, state, voiced, language) -> None:
    drawn: list[str] = []
    find_recording = producer._recorded_news_flash

    async def _stopped_meanwhile(line: str, config):
        drawn.append(line)
        state.session_stopped = True
        return await find_recording(line, config)

    queue: asyncio.Queue[Segment] = asyncio.Queue(maxsize=8)
    with patch(f"{PRODUCER_MODULE}._recorded_news_flash", side_effect=_stopped_meanwhile):
        task = asyncio.create_task(run_producer(queue, state, config))
        try:
            await _until(lambda: state.discarded_segments_total)
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    assert queue.empty()
    assert len(drawn) == 1
    assert sorted(_unused(language)) == sorted(_NEWS_FLASH_STOCK[language])


@pytest.mark.asyncio
@pytest.mark.parametrize("air_next", [False, True])
async def test_only_a_flash_a_listener_heard_uses_up_its_line(config, state, voiced, language, air_next) -> None:
    if air_next:
        state.set_force_next(SegmentType.NEWS_FLASH)
        state.operator_force_pending = SegmentType.NEWS_FLASH
    dropped = await _produce(state, config)
    dropped_line = _line(state)
    assert dropped_line not in _unused(language)
    discard_queued_segment(state, dropped, reason=GenerationWasteReason.OPERATOR_PURGE)
    assert _unused(language)[0] == dropped_line
    assert dropped.path.is_file()

    heard = await _produce(state, config)
    heard_line = _line(state)
    state.on_stream_segment(heard)
    heard.release()
    assert sorted([heard_line, *_unused(language)]) == sorted(_NEWS_FLASH_STOCK[language])
