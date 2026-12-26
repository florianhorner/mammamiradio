"""Playback loop: a starter song airs only its window."""

from __future__ import annotations

import asyncio
import time
from pathlib import Path
from typing import Literal
from unittest.mock import patch

import pytest
from fastapi import FastAPI

from mammamiradio.core.config import load_config
from mammamiradio.core.models import Segment, SegmentType, StationState, Track
from mammamiradio.media import starter
from mammamiradio.media.starter import StarterAirWindow, load_starter_air_windows
from mammamiradio.web.mp3_frames import _skip_id3_and_xing_header, constant_frame_air_window
from mammamiradio.web.streamer import LiveStreamHub, StreamPacer, router, run_playback_loop

TOML_PATH = str(Path(__file__).resolve().parents[2] / "radio.toml")
FRAME_BYTES = 576
FRAME_SECONDS = 1152 / 48000


class UnpacedPacer(StreamPacer):
    """Never sleeps, so a full-length starter file plays in test time."""

    def __init__(self, rate: float) -> None:
        super().__init__(rate, target_lead_seconds=100_000.0)


def _frames(count: int, *, first: int = 0) -> list[bytes]:
    header = bytes((0xFF, 0xFB, (11 << 4) | (1 << 2), 0x00))
    frames = []
    for ordinal in range(first, first + count):
        payload = b"\0\0" + f"F{ordinal:05d}".encode()
        frames.append(header + payload + b"\0" * (FRAME_BYTES - 4 - len(payload)))
    return frames


def _app() -> FastAPI:
    app = FastAPI()
    app.include_router(router)
    config = load_config(TOML_PATH)
    config.admin_password = ""
    config.admin_token = ""
    config.is_addon = False
    config.audio.boundary_imaging = False
    state = StationState(playlist=[Track(title="S", artist="A", duration_ms=180_000)])
    app.state.queue = asyncio.Queue()
    app.state.skip_event = asyncio.Event()
    app.state.station_state = state
    app.state.config = config
    app.state.start_time = time.time()
    app.state.clip_ring_buffer = []
    hub = LiveStreamHub()
    hub.bind_state(state)
    app.state.stream_hub = hub
    app.state.stream_pacer_factory = UnpacedPacer
    return app


def _music(path: Path, **metadata) -> Segment:
    return Segment(type=SegmentType.MUSIC, path=path, metadata=metadata, ephemeral=False)


async def _play(app: FastAPI, segments: list[Segment], *, skip_after_chunks: int | None = None) -> bytes:
    listener_id, listener_queue = app.state.stream_hub.subscribe()
    for segment in segments:
        app.state.queue.put_nowait(segment)
    if skip_after_chunks is not None:
        original = app.state.stream_hub.broadcast
        sent = 0

        async def _broadcast(chunk: bytes) -> int:
            nonlocal sent
            sent += 1
            if sent == skip_after_chunks:
                app.state.skip_event.set()
            return await original(chunk)

        app.state.stream_hub.broadcast = _broadcast
    task = asyncio.create_task(run_playback_loop(app))
    try:
        await asyncio.wait_for(app.state.queue.join(), timeout=10)
        chunks: list[bytes] = []
        while not listener_queue.empty():
            chunks.append(listener_queue.get_nowait())
        return b"".join(chunks)
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        app.state.stream_hub.unsubscribe(listener_id)


@pytest.fixture
def windows(monkeypatch):
    table: dict[Path, StarterAirWindow] = {}
    monkeypatch.setattr(starter, "_air_windows", table)
    return table


@pytest.mark.asyncio
async def test_windowed_song_airs_only_its_window_and_counts_as_complete(tmp_path: Path, windows):
    frames = _frames(40)
    song = tmp_path / "song.mp3"
    song.write_bytes(b"".join(frames))
    windows[song] = StarterAirWindow(start_seconds=3 * FRAME_SECONDS, end_seconds=31 * FRAME_SECONDS)
    app = _app()

    with patch("mammamiradio.web.streamer._validated_starter_share_snapshot", return_value={"shared": True}) as share:
        heard = await _play(app, [_music(song)])

    assert heard == b"".join(frames[3:31])
    outcome = app.state.station_state.stream_outcome_history[-1]
    assert outcome["bytes_sent"] == 28 * FRAME_BYTES
    share.assert_called_once()
    assert app.state.last_shareworthy_starter == {"shared": True}


@pytest.mark.asyncio
async def test_the_page_shows_how_long_the_window_lasts(tmp_path: Path, windows):
    song = tmp_path / "song.mp3"
    song.write_bytes(b"".join(_frames(40)))
    windows[song] = StarterAirWindow(start_seconds=3 * FRAME_SECONDS, end_seconds=31 * FRAME_SECONDS)
    whole = tmp_path / "whole.mp3"
    whole.write_bytes(b"".join(_frames(40, first=100)))
    app = _app()
    shown: list[float] = []
    original = app.state.station_state.on_stream_segment_selected

    def _selected(segment: Segment) -> int:
        epoch = original(segment)
        shown.append(app.state.station_state.now_streaming["duration_sec"])
        return epoch

    app.state.station_state.on_stream_segment_selected = _selected
    segments = [_music(song), _music(whole)]
    for segment in segments:
        segment.duration_sec = 40 * FRAME_SECONDS

    await _play(app, segments)

    assert shown == pytest.approx([28 * FRAME_SECONDS, 40 * FRAME_SECONDS])


@pytest.mark.asyncio
async def test_song_without_a_window_plays_in_full(tmp_path: Path, windows):
    frames = _frames(12)
    song = tmp_path / "song.mp3"
    song.write_bytes(b"".join(frames))
    other = tmp_path / "other.mp3"
    windows[other] = StarterAirWindow(start_seconds=0.0, end_seconds=2 * FRAME_SECONDS)

    heard = await _play(_app(), [_music(song)])

    assert heard == b"".join(frames)


@pytest.mark.asyncio
async def test_window_outside_the_file_plays_in_full(tmp_path: Path, windows, caplog):
    frames = _frames(10)
    song = tmp_path / "song.mp3"
    song.write_bytes(b"".join(frames))
    windows[song] = StarterAirWindow(start_seconds=12 * FRAME_SECONDS, end_seconds=20 * FRAME_SECONDS)

    heard = await _play(_app(), [_music(song)])

    assert heard == b"".join(frames)
    assert "playing the whole file" in caplog.text


@pytest.mark.asyncio
async def test_speech_on_a_windowed_path_is_never_cut(tmp_path: Path, windows):
    frames = _frames(10)
    clip = tmp_path / "talk.mp3"
    clip.write_bytes(b"".join(frames))
    windows[clip] = StarterAirWindow(start_seconds=2 * FRAME_SECONDS, end_seconds=4 * FRAME_SECONDS)

    heard = await _play(_app(), [Segment(type=SegmentType.BANTER, path=clip, metadata={}, ephemeral=False)])

    assert heard == b"".join(frames)


@pytest.mark.asyncio
async def test_back_to_back_windowed_songs_join_without_their_silence(tmp_path: Path, windows):
    first = _frames(20)
    second = _frames(20, first=100)
    a = tmp_path / "a.mp3"
    b = tmp_path / "b.mp3"
    a.write_bytes(b"".join(first))
    b.write_bytes(b"".join(second))
    windows[a] = StarterAirWindow(start_seconds=0.0, end_seconds=15 * FRAME_SECONDS)
    windows[b] = StarterAirWindow(start_seconds=4 * FRAME_SECONDS, end_seconds=20 * FRAME_SECONDS)

    heard = await _play(_app(), [_music(a), _music(b)])

    assert heard == b"".join(first[:15] + second[4:])


@pytest.mark.asyncio
async def test_skip_inside_a_window_still_skips(tmp_path: Path, windows):
    frames = _frames(400)
    song = tmp_path / "song.mp3"
    song.write_bytes(b"".join(frames))
    windows[song] = StarterAirWindow(start_seconds=10 * FRAME_SECONDS, end_seconds=390 * FRAME_SECONDS)
    after = _frames(5, first=900)
    next_song = tmp_path / "next.mp3"
    next_song.write_bytes(b"".join(after))
    app = _app()

    with patch("mammamiradio.web.streamer._validated_starter_share_snapshot", return_value={"shared": True}) as share:
        heard = await _play(app, [_music(song), _music(next_song)], skip_after_chunks=1)

    assert heard.startswith(frames[10])
    assert heard.endswith(b"".join(after))
    assert len(heard) < 380 * FRAME_BYTES
    assert share.call_count == 1  # only the song that finished, never the skipped one


@pytest.mark.asyncio
@pytest.mark.parametrize("content", [None, b"{not json", b"\xff\xfe\x00", b"[" * 200_000, b"9" * 5_000])
async def test_broken_window_table_leaves_every_song_whole(tmp_path: Path, monkeypatch, caplog, content):
    """Empty-fallback scenario: no usable table means today's full-file playback."""
    monkeypatch.setattr(starter, "_air_windows", None)
    broken = tmp_path / "air_window.json"
    if content is not None:
        broken.write_bytes(content)
    original = starter.load_starter_air_windows
    monkeypatch.setattr(starter, "load_starter_air_windows", lambda: original(broken))
    frames = _frames(8)
    song = tmp_path / "song.mp3"
    song.write_bytes(b"".join(frames))

    heard = await _play(_app(), [_music(song)])

    assert heard == b"".join(frames)
    assert "starter songs play in full" in caplog.text
    assert starter._air_windows == {}


@pytest.mark.asyncio
@pytest.mark.parametrize("error", [PermissionError("denied"), ValueError("cannot convert float NaN to integer")])
async def test_failing_window_lookup_airs_the_whole_song_and_the_next_one(tmp_path: Path, monkeypatch, caplog, error):
    def _fail(_path):
        raise error

    monkeypatch.setattr(starter, "starter_air_window", _fail)
    first = _frames(8)
    second = _frames(8, first=100)
    a = tmp_path / "a.mp3"
    b = tmp_path / "b.mp3"
    a.write_bytes(b"".join(first))
    b.write_bytes(b"".join(second))

    heard = await _play(_app(), [_music(a), _music(b)])

    assert heard == b"".join(first + second)
    assert "playing the whole file" in caplog.text


@pytest.mark.asyncio
async def test_listener_after_a_stopped_restart_hears_the_window(tmp_path: Path, windows):
    """Post-restart scenario: the stop flag survived the restart, a listener
    connects, and Resume starts the song at its first audible frame."""
    frames = _frames(40)
    song = tmp_path / "song.mp3"
    song.write_bytes(b"".join(frames))
    windows[song] = StarterAirWindow(start_seconds=3 * FRAME_SECONDS, end_seconds=31 * FRAME_SECONDS)
    app = _app()
    state = app.state.station_state
    state.session_stopped = True
    entered_stopped_wait = asyncio.Event()

    class ObservedResumeEvent(asyncio.Event):
        async def wait(self) -> Literal[True]:
            entered_stopped_wait.set()
            return await super().wait()

    state.resume_event = ObservedResumeEvent()
    task = asyncio.create_task(run_playback_loop(app))
    try:
        await asyncio.wait_for(entered_stopped_wait.wait(), timeout=5)
        listener_id, listener_queue = app.state.stream_hub.subscribe()
        app.state.queue.put_nowait(_music(song))
        state.session_stopped = False
        state.resume_event.set()
        await asyncio.wait_for(app.state.queue.join(), timeout=10)
        chunks: list[bytes] = []
        while not listener_queue.empty():
            chunks.append(listener_queue.get_nowait())
        app.state.stream_hub.unsubscribe(listener_id)
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)

    assert b"".join(chunks) == b"".join(frames[3:31])


@pytest.mark.asyncio
@pytest.mark.parametrize("name", ["smallest", "stuttgart", "laserpack", "newer-wave"])
async def test_real_starter_file_airs_its_window(monkeypatch, name):
    """The packaged table finds a real starter file by path alone, with nothing cached."""
    monkeypatch.setattr(starter, "_air_windows", None)
    real = load_starter_air_windows()
    path = next(p for p in real if name in p.name)
    with open(path, "rb") as f:
        _skip_id3_and_xing_header(f)
        bounds = constant_frame_air_window(f, real[path].start_seconds, real[path].end_seconds)
    assert bounds is not None
    data = path.read_bytes()
    app = _app()
    sent: list[bytes] = []

    async def _record(chunk: bytes) -> int:
        sent.append(chunk)
        return 1

    app.state.stream_hub.broadcast = _record

    await _play(app, [_music(path)])

    assert b"".join(sent) == data[bounds[0] : bounds[1]]
    assert bounds[1] - bounds[0] < len(data) - 2 * FRAME_BYTES
