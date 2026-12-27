"""A missing voice need not interrupt programme audio already in the queue."""

from __future__ import annotations

import asyncio
import subprocess
import threading
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from mammamiradio.audio import admission, tts
from mammamiradio.core.config import load_config
from mammamiradio.core.models import Segment, SegmentType, StationState
from mammamiradio.core.spoken_assets import _mp3_duration_seconds, declared_spoken_asset_entries
from mammamiradio.media.starter import load_starter_tracks, starter_source
from mammamiradio.scheduling import producer, scheduler
from mammamiradio.web import streamer


@pytest.fixture()
def station(tmp_path: Path, monkeypatch):
    config = load_config(str(Path(__file__).resolve().parents[2] / "radio.toml"))
    config.homeassistant.enabled = False
    config.audio.boundary_imaging = False
    config.cache_dir = tmp_path
    config.tmp_dir = tmp_path / "scratch"
    config.tmp_dir.mkdir()
    config.pacing.lookahead_segments = 2
    tracks = load_starter_tracks()
    state = StationState(playlist=tracks, playlist_source=starter_source(len(tracks)), segments_produced=8)
    hub = streamer.LiveStreamHub(listener_queue_size=0)
    hub.bind_state(state)
    _, listener = hub.subscribe()
    monkeypatch.setattr(scheduler, "random", SimpleNamespace(random=lambda: 0.0, randint=lambda *_: 0))
    monkeypatch.setattr(producer, "_last_music_file", None)
    monkeypatch.setattr(producer, "_canned_clip_cache", {})
    monkeypatch.setattr(producer, "RUNWAY_FLOOR_SECONDS", 240)
    return SimpleNamespace(
        station_state=state,
        config=config,
        queue=asyncio.Queue(maxsize=2),
        stream_hub=hub,
        listener=listener,
        skip_event=asyncio.Event(),
    )


def _queue_news(station) -> Segment:
    entry = declared_spoken_asset_entries("news")[0]
    path = producer._DEMO_ASSETS_DIR / entry.relative_path
    item = Segment(SegmentType.NEWS_FLASH, path, duration_sec=_mp3_duration_seconds(path), ephemeral=False)
    station.queue.put_nowait(item)
    station.station_state.queued_segments.append(producer._queue_shadow_entry(item))
    return item


async def _fill(station, kind: SegmentType) -> list[Segment]:
    state = station.station_state
    state.segments_since_station_id = 6 if kind is SegmentType.STATION_ID else 2
    state.segments_since_time_check = 8
    task = asyncio.create_task(producer.run_producer(station.queue, state, station.config))
    try:
        async with asyncio.timeout(8):
            while not station.queue.full():
                if task.done():
                    await task
                await asyncio.sleep(0.01)
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
    return list(station.queue._queue)


@pytest.mark.parametrize("kind", [SegmentType.STATION_ID, SegmentType.TIME_CHECK])
async def test_failed_natural_announcement_keeps_programme_and_reports_voice_loss(station, kind):
    head = _queue_news(station)
    state = station.station_state
    queued, following = await _fill(station, kind)
    assert queued is head
    assert following.type is SegmentType.MUSIC and not following.metadata.get("rescue")
    assert tts.edge_has_failed_voices()
    assert state.segments_produced == 9
    assert getattr(state, f"segments_since_{kind.value}") == 1
    assert [row["id"] for row in state.queued_segments] == [item.metadata["queue_id"] for item in (head, following)]
    assert set(state.music_admission_reservations) == {following.metadata["queue_id"]}
    assert not list(station.config.tmp_dir.glob("*.mp3"))

    with head.path.open("rb") as source:
        streamer._skip_id3_and_xing_header(source)
        expected = source.read()
    station.stream_pacer_factory = lambda rate: streamer.StreamPacer(rate, target_lead_seconds=100_000.0)
    playback = asyncio.create_task(streamer.run_playback_loop(SimpleNamespace(state=station)))
    try:
        heard = bytearray()
        async with asyncio.timeout(8):
            while len(heard) <= len(expected):
                heard.extend(await station.listener.get())
        assert heard[: len(expected)] == expected
        assert state.active_playback_segment is following or following.released
        assert not state.music_admission_reservations
        assert not state.queued_segments
    finally:
        playback.cancel()
        await asyncio.gather(playback, return_exceptions=True)


@pytest.mark.parametrize("kind", [SegmentType.STATION_ID, SegmentType.TIME_CHECK])
@pytest.mark.parametrize("operator", [False, True])
async def test_forced_announcement_retains_emergency_response(station, kind, operator):
    head = _queue_news(station)
    state = station.station_state
    state.set_force_next(kind)
    if operator:
        state.operator_force_pending = kind
    items = await _fill(station, kind)
    assert items[0 if operator else 1].metadata["error_recovery"]
    assert items[1 if operator else 0] is head
    assert state.operator_force_pending is None
    assert state.segments_produced == 8


async def test_non_voice_error_retries_before_voice_exhaustion(station, monkeypatch):
    head = _queue_news(station)
    voice = AsyncMock(side_effect=[OSError("scratch write failed"), tts.TTSUnavailableError("offline")])
    monkeypatch.setattr(producer, "synthesize", voice)
    queued, following = await _fill(station, SegmentType.STATION_ID)
    assert voice.await_count == 2
    assert queued is head and following.type is SegmentType.MUSIC
    assert station.station_state.segments_produced == 9


@pytest.mark.parametrize(
    "damage", ["missing", "empty", "one_byte", "header", "released", "stale", "conditional", "rescue", "unknown_length"]
)
async def test_uncertain_queue_head_still_gets_emergency_cover(station, damage, tmp_path):
    head = _queue_news(station)
    guard = Mock(return_value=False)
    if damage == "released":
        head.release()
    elif damage == "conditional":
        head.playback_start_callback = guard
    elif damage == "stale":
        head.metadata["home_context_generation"] = -1
    elif damage == "rescue":
        head.metadata["rescue"] = True
    elif damage == "unknown_length":
        head.duration_sec = 0
    else:
        head.path = tmp_path / "broken.mp3"
        if damage != "missing":
            head.path.write_bytes({"empty": b"", "one_byte": b"x", "header": b"ID3\x04" + b"\0" * 6}[damage])
    queued, cover = await _fill(station, SegmentType.STATION_ID)
    assert queued is head and cover.metadata["error_recovery"]
    assert station.station_state.segments_produced == 8
    guard.assert_not_called()


@pytest.mark.requires_ffmpeg
@pytest.mark.parametrize(
    ("container", "rate", "channels", "bitrate", "playable"),
    [
        ("mp3", 48000, 2, 192, True),
        ("wav", 48000, 2, 192, False),
        ("mp3", 24000, 1, 96, False),
        ("mp3", 44100, 2, 192, False),
        ("mp3", 48000, 1, 192, False),
        ("mp3", 48000, 2, 128, False),
    ],
)
async def test_decodable_render_must_match_the_stream(station, tmp_path, container, rate, channels, bitrate, playable):
    head = _queue_news(station)
    render = tmp_path / "news.mp3"
    subprocess.run(
        [
            "ffmpeg",
            "-nostdin",
            "-loglevel",
            "error",
            "-i",
            str(head.path),
            "-ar",
            str(rate),
            "-ac",
            str(channels),
            "-b:a",
            f"{bitrate}k",
            "-f",
            container,
            str(render),
        ],
        check=True,
        timeout=10,
    )
    head.path = render
    producer.validate_segment_audio(render, head.type)
    queued, following = await _fill(station, SegmentType.STATION_ID)
    assert queued is head
    if playable:
        assert following.type is SegmentType.MUSIC and not following.metadata.get("rescue")
    else:
        assert following.metadata["error_recovery"]


async def test_incomplete_last_frame_keeps_emergency_cover(station, tmp_path, monkeypatch):
    head = _queue_news(station)
    render = tmp_path / "truncated.mp3"
    render.write_bytes(head.path.read_bytes()[:-1])
    head.path = render
    monkeypatch.setattr(producer, "validate_segment_audio", Mock())
    queued, following = await _fill(station, SegmentType.TIME_CHECK)
    assert queued is head and following.metadata["error_recovery"]


async def test_unavailable_announcement_without_any_assets_never_counts_as_a_play(station, tmp_path, monkeypatch):
    station.queue = asyncio.Queue(maxsize=1)
    station.config.pacing.lookahead_segments = 1
    monkeypatch.setattr(producer, "_DEMO_ASSETS_DIR", tmp_path / "empty")
    sweeper = AsyncMock(side_effect=tts.TTSUnavailableError("offline"))
    monkeypatch.setattr(producer, "_build_recovery_sweeper_segment", sweeper)
    state = station.station_state
    state.playlist.clear()
    state.segments_since_station_id = state.segments_since_time_check = 8
    task = asyncio.create_task(producer.run_producer(station.queue, state, station.config))
    try:
        async with asyncio.timeout(5):
            while not sweeper.await_count:
                await asyncio.sleep(0.01)
        assert state.failed_segments == 1 and state.segments_produced == 8
        assert station.queue.empty() and not state.queued_segments
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


def _queue_song(station, guard=None):
    state = station.station_state
    track = max(state.playlist, key=lambda entry: entry.duration_ms)
    assert track.local_path
    rendered = producer.RenderedMusicTrack(track, track.local_path, track.local_path, True)
    song = producer._starter_catalog_runway_segment(state, rendered)
    song.playback_start_callback = guard
    station.queue.put_nowait(song)
    state.queued_segments.append(producer._queue_shadow_entry(song))
    producer._reserve_music_segment(state, track, song)
    return track, song


async def test_post_restart_voice_outage_keeps_audio_after_explicit_resume(station):
    config, state = station.config, station.station_state
    streamer._persist_session_stopped(config, True)
    state.session_stopped = streamer._session_stopped_flag(config).exists()
    assert state.session_stopped and station.queue.empty()
    assert not await producer._queued_programme_ready(station.queue, state, config)
    app = SimpleNamespace(state=station)
    assert await streamer.resume_session(SimpleNamespace(app=app)) == {"ok": True, "recovering": False}
    assert not state.session_stopped and not streamer._session_stopped_flag(config).exists()
    after_resume = state.segments_produced
    song, following = await _fill(station, SegmentType.STATION_ID)
    assert song.type is SegmentType.MUSIC and song.metadata["rescue"]
    assert following.metadata["error_recovery"] and state.segments_produced == after_resume
    assert tts.edge_has_failed_voices()
    playback = asyncio.create_task(streamer.run_playback_loop(app))
    try:
        chunk = await asyncio.wait_for(station.listener.get(), timeout=2)
        assert chunk and chunk in song.path.read_bytes()
    finally:
        playback.cancel()
        await asyncio.gather(playback, return_exceptions=True)


async def test_timed_out_verification_does_not_hold_up_emergency_audio(station, tmp_path, monkeypatch):
    head = _queue_news(station)
    copy = tmp_path / "render.mp3"
    copy.write_bytes(head.path.read_bytes())
    head.path = copy
    busy, finish = threading.Event(), threading.Event()

    def _slow_validation(*_args):
        with admission.ffmpeg_slot():
            busy.set()
            finish.wait(timeout=6)

    def _measure(path, *, rescue=False):
        with admission.ffmpeg_slot(rescue=rescue):
            return _mp3_duration_seconds(path)

    monkeypatch.setattr(producer, "validate_segment_audio", _slow_validation)
    monkeypatch.setattr(producer, "_probe_segment_duration", _measure)
    try:
        with admission.ffmpeg_slot(background=True):
            queued, cover = await asyncio.wait_for(_fill(station, SegmentType.STATION_ID), timeout=3)
            assert busy.is_set() and queued is head and cover.metadata["error_recovery"]
            assert cover.duration_sec > 0
    finally:
        finish.set()


@pytest.mark.parametrize("conditional", [False, True])
async def test_verify_reserved_song_without_claiming_or_replaying_it(station, conditional):
    state = station.station_state
    guard = Mock(return_value=False)
    track, song = _queue_song(station, guard if conditional else None)
    reservation_id = song.metadata["music_reservation_id"]
    assert await producer._queued_programme_ready(station.queue, state, station.config) is not conditional
    guard.assert_not_called()
    assert state.music_admission_reservations[reservation_id] is track
    assert track.cache_key in state.starter_cycle_remaining
    state.blocklist[track.normalized_key] = {}
    assert not await producer._queued_programme_ready(station.queue, state, station.config)
    state.blocklist.clear()
    assert state.rollback_music_admission(reservation_id)
    assert not await producer._queued_programme_ready(station.queue, state, station.config)


async def test_verifying_recorded_break_preserves_its_playback_check(station):
    state, config = station.station_state, station.config
    item = await producer._packaged_ad_segment(config, state)
    assert item is not None
    station.queue.put_nowait(item)
    assert await producer._queued_programme_ready(station.queue, state, config)
    config.super_italian_mode = not config.super_italian_mode
    assert not await producer._queued_programme_ready(station.queue, state, config)
    assert not item.mark_playback_started()
    assert not state.ad_history


async def test_voice_outage_rechecks_queue_after_file_verification(station, monkeypatch):
    _queue_news(station)
    started = asyncio.Event()
    resume = threading.Event()
    loop = asyncio.get_running_loop()

    def _verify(*_args):
        loop.call_soon_threadsafe(started.set)
        return resume.wait(timeout=2)

    monkeypatch.setattr(producer, "_verify_queued_audio", _verify)
    check = asyncio.create_task(producer._queued_programme_ready(station.queue, station.station_state, station.config))
    try:
        await asyncio.wait_for(started.wait(), timeout=2)
        station.queue.get_nowait()
        _queue_news(station)
    finally:
        resume.set()
    assert not await check


async def test_restored_voice_queues_only_the_next_scheduled_id(station, monkeypatch):
    _queue_news(station)
    head, song = await _fill(station, SegmentType.STATION_ID)
    assert station.queue.get_nowait() is head
    state = station.station_state
    state.queued_segments.pop(0)
    assert song.type is SegmentType.MUSIC
    assert state.failed_segments == 0

    async def _available(text: str, voice: str, path: Path, **kwargs):
        assert text == station.config.sonic_brand.full_ident
        path.write_bytes(b"voice")

    def _mix(voice, sting, output):
        output.write_bytes(voice.read_bytes())

    monkeypatch.setattr(producer, "synthesize", _available)
    monkeypatch.setattr(producer, "mix_voice_with_sting", _mix)
    monkeypatch.setattr(producer, "_probe_segment_duration", lambda path: 3.0)
    queued, announcement = await _fill(station, SegmentType.STATION_ID)
    assert queued is song
    assert announcement.type is SegmentType.STATION_ID
    assert announcement.path.read_bytes() == b"voice"
    assert state.segments_produced == 10
    assert state.segments_since_station_id == 0
