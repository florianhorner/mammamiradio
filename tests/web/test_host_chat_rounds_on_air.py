"""Recorded host breaks on air: empty container and post-restart scenarios.

Both run the real producer, clip picker and playback loop up to a connected
listener, so a picker that hands out an unusable clip cannot hide.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import itertools
import json
import time
from collections import deque
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
from fastapi import FastAPI

from mammamiradio.audio.tts import TTSUnavailableError
from mammamiradio.core.config import load_config
from mammamiradio.core.models import SegmentType, StationState, Track
from mammamiradio.core.spoken_assets import declared_spoken_asset_entries
from mammamiradio.scheduling import producer
from mammamiradio.web.streamer import (
    LiveStreamHub,
    StreamPacer,
    _audio_generator,
    _persist_session_stopped,
    _session_stopped_flag,
    router,
    run_playback_loop,
)

TOML_PATH = str(Path(__file__).resolve().parents[2] / "radio.toml")
PRODUCER = "mammamiradio.scheduling.producer"


class UnpacedPacer(StreamPacer):
    """Never sleeps, so full-length breaks play in test time."""

    def __init__(self, rate: float) -> None:
        super().__init__(rate, target_lead_seconds=100_000.0)


@pytest.fixture(autouse=True)
def _fresh_process_memory(monkeypatch):
    monkeypatch.setattr(producer, "_recently_played_clips", deque(maxlen=50))
    monkeypatch.setattr(producer, "_canned_clip_cache", {})
    monkeypatch.setattr(producer, "_last_music_file", None)
    monkeypatch.setattr(producer, "RUNWAY_FLOOR_SECONDS", 0)


def _app(tmp_path: Path) -> FastAPI:
    """A station without an AI key, a warm cache or music it can play."""
    app = FastAPI()
    app.include_router(router)
    config = load_config(TOML_PATH)
    config.admin_password = ""
    config.admin_token = ""
    config.is_addon = False
    config.anthropic_api_key = ""
    config.openai_api_key = ""
    config.party_mode = None
    config.super_italian_mode = False
    config.homeassistant.enabled = False
    config.audio.boundary_imaging = False
    config.pacing.lookahead_segments = 3
    config.cache_dir = tmp_path / "cache"
    config.tmp_dir = tmp_path / "tmp"
    config.cache_dir.mkdir(exist_ok=True)
    config.tmp_dir.mkdir(exist_ok=True)
    state = StationState(playlist=[Track(title="S", artist="A", duration_ms=180_000)])
    state.session_stopped = _session_stopped_flag(config).exists()
    app.state.queue = asyncio.Queue(maxsize=4)
    app.state.skip_event = asyncio.Event()
    app.state.station_state = state
    app.state.config = config
    app.state.start_time = time.time()
    app.state.clip_ring_buffer = []
    hub = LiveStreamHub(listener_queue_size=0)
    hub.bind_state(state)
    app.state.stream_hub = hub
    app.state.stream_pacer_factory = UnpacedPacer
    return app


@contextlib.asynccontextmanager
async def _on_air(app: FastAPI):
    """Run the station with one connected listener; yield what that listener hears."""
    heard = bytearray()
    request = MagicMock()
    request.app = app
    request.is_disconnected = AsyncMock(return_value=False)

    async def _listen() -> None:
        async with contextlib.aclosing(_audio_generator(request)) as chunks:
            async for chunk in chunks:
                heard.extend(chunk)

    listener = asyncio.create_task(_listen())
    station = [
        asyncio.create_task(run_playback_loop(app)),
        asyncio.create_task(
            producer.run_producer(app.state.queue, app.state.station_state, app.state.config, app.state.skip_event)
        ),
    ]
    try:
        yield heard
    finally:
        # On Python 3.11, wait_for can lose a cancel that arrives together with a
        # queue item, so repeat it until both loops have ended.
        running = set(station)
        while running:
            for task in running:
                task.cancel()
            _, running = await asyncio.wait(running, timeout=0.5)
        app.state.stream_hub.close()
        await listener


async def _wait_for(condition, timeout: float = 20.0) -> None:
    async with asyncio.timeout(timeout):
        while not condition():
            await asyncio.sleep(0.01)


def _positions(heard: bytearray, mark: bytes) -> list[int]:
    found = []
    at = heard.find(mark)
    while at >= 0:
        found.append(at)
        at = heard.find(mark, at + 1)
    return found


def _bank_without_usable_audio(root: Path, damage: str) -> list[str]:
    """Declare three breaks whose files are missing, or changed since review."""
    (root / "banter").mkdir(parents=True)
    assets = []
    names = ["a.mp3", "b.mp3", "c.mp3"]
    for name in names:
        reviewed = name.encode() * 1000
        if damage == "changed":
            (root / "banter" / name).write_bytes(b"changed " * 1000)
        assets.append(
            {
                "path": f"banter/{name}",
                "sha256": hashlib.sha256(reviewed).hexdigest(),
                "kind": "speech",
                "language": "en",
                "transcript": "Studio B keeps its own careful records.",
                "mode": "normal",
                "required_previous_starter_id": "",
                "special": False,
            }
        )
    (root / "spoken_assets.json").write_text(json.dumps({"schema_version": 1, "assets": assets}), encoding="utf-8")
    return names


@pytest.mark.parametrize("damage", ["missing", "changed"])
@pytest.mark.asyncio
async def test_used_up_breaks_without_usable_files_still_give_the_listener_audio(tmp_path: Path, monkeypatch, damage):
    """Empty-fallback scenario: every break was used, no file is usable, no song
    is prepared and the spoken line fails. The listener hears the recovery sweeper."""
    bank = tmp_path / "bank"
    names = _bank_without_usable_audio(bank, damage)
    monkeypatch.setattr(producer, "_DEMO_ASSETS_DIR", bank)
    monkeypatch.setattr("mammamiradio.web.streamer._DEMO_ASSETS_DIR", bank)
    producer._recently_played_clips.extend(names)
    app = _app(tmp_path)
    sweeper = b"\xff\xfb\xb4\x00" + b"recovery sweeper" * 400

    async def _render(_text, config, _state, *, prefix, **_kwargs) -> Path:
        path = config.tmp_dir / f"{prefix}.mp3"
        path.write_bytes(sweeper)
        return path

    with (
        patch(f"{PRODUCER}.next_segment_type", return_value=SegmentType.BANTER),
        patch(f"{PRODUCER}.synthesize", new_callable=AsyncMock, side_effect=TTSUnavailableError("offline")),
        patch(f"{PRODUCER}._render_sweeper_audio", side_effect=_render),
        patch(f"{PRODUCER}.validate_segment_audio"),
    ):
        async with _on_air(app) as heard:
            await _wait_for(lambda: sweeper in heard)

    assert app.state.station_state.canned_clips_streamed == 0


@pytest.mark.asyncio
async def test_listener_after_a_stopped_restart_hears_every_break_again(tmp_path: Path, monkeypatch):
    """Post-restart scenario: all breaks were used and the stop flag survived the
    restart. A listener connects, Resume starts the audio, and the full set airs
    before a new round begins."""
    entries = [
        entry
        for entry in declared_spoken_asset_entries("banter", assets_root=producer._DEMO_ASSETS_DIR)
        if entry.mode == "normal"
    ]
    general = {
        Path(entry.relative_path).name
        for entry in entries
        if not entry.required_previous_starter_id and not entry.special
    }
    assert len(general) == 10
    marks = {}
    for entry in entries:
        data = (producer._DEMO_ASSETS_DIR / entry.relative_path).read_bytes()
        marks[Path(entry.relative_path).name] = data[len(data) // 2 :][:4096]
    monkeypatch.setenv("MAMMAMIRADIO_SKIP_QUALITY_GATE", "1")  # reviewed files; saves an FFmpeg run per break
    before = _app(tmp_path)
    for _ in general:
        assert producer._pick_canned_clip("banter", state=before.state.station_state, allow_special=False)
    _persist_session_stopped(before.state.config, True)

    # A new process starts with empty module memory; only the flag is on disk.
    producer._recently_played_clips = deque(maxlen=50)
    app = _app(tmp_path)
    state = app.state.station_state
    assert state.session_stopped is True

    def _aired(heard: bytearray) -> list[str]:
        found = [(at, name) for name, mark in marks.items() for at in _positions(heard, mark)]
        return [name for _, name in sorted(found)]

    with patch(f"{PRODUCER}.next_segment_type", return_value=SegmentType.BANTER):
        async with _on_air(app) as heard:
            await _wait_for(lambda: state.listeners_active == 1)
            await asyncio.sleep(0.2)
            assert not heard
            transport = httpx.ASGITransport(app=app, client=("127.0.0.1", 12345))
            async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
                response = await client.post("/api/resume")
            assert response.status_code == 200
            await _wait_for(lambda: len([name for name in _aired(heard) if name in general]) > len(general))
            aired = _aired(heard)

    assert not _session_stopped_flag(app.state.config).exists()
    first_round = [name for name in aired if name in general][: len(general)]
    assert set(first_round) == general
    assert all(first != second for first, second in itertools.pairwise(aired))
