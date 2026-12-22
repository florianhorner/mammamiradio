"""FFmpeg checks that a starter air window leaves out silence only."""

from __future__ import annotations

import shutil
import subprocess
from array import array

import pytest

from mammamiradio.media.starter import CATALOG_PATH, load_starter_air_windows, load_starter_catalog
from mammamiradio.web.mp3_frames import _skip_id3_and_xing_header, constant_frame_air_window

pytestmark = pytest.mark.requires_ffmpeg

SAMPLE_RATE = 48000
FRAME = 1152
FRAME_SECONDS = FRAME / SAMPLE_RATE
SOUND_SWING = 2 * 32768 * 10 ** (-70 / 20)
FILE_END_SECONDS = 0.1


def _decode(data: bytes) -> array:
    if not shutil.which("ffmpeg"):
        pytest.skip("ffmpeg not installed")
    pcm = subprocess.run(
        ["ffmpeg", "-v", "error", "-f", "mp3", "-i", "pipe:0", "-f", "s16le", "-ac", "1", "-ar", str(SAMPLE_RATE), "-"],
        input=data,
        capture_output=True,
        check=True,
    ).stdout
    samples = array("h")
    samples.frombytes(pcm[: len(pcm) - len(pcm) % 2])
    return samples


def _frames_with_sound(samples: array) -> list[bool]:
    """Judge each frame by how far the signal swings, so a constant offset counts as silence."""
    return [
        max(samples[i : i + FRAME]) - min(samples[i : i + FRAME]) > SOUND_SWING
        for i in range(0, len(samples) - FRAME + 1, FRAME)
    ]


def test_everything_a_window_leaves_out_is_silence() -> None:
    windows = load_starter_air_windows()
    assert windows
    for path, window in windows.items():
        flags = _frames_with_sound(_decode(path.read_bytes()))
        start = int(window.start_seconds / FRAME_SECONDS)
        end = int(window.end_seconds / FRAME_SECONDS)
        file_end = len(flags) - round(FILE_END_SECONDS / FRAME_SECONDS)
        assert file_end - end > 25 / FRAME_SECONDS, path.name
        assert not any(flags[:start]), path.name
        assert not any(flags[end:file_end]), path.name
        last_sound = max(i for i in range(end) if flags[i])
        assert 0.1 < (end - last_sound) * FRAME_SECONDS < 0.5, path.name


def test_the_shortened_song_airs_every_sound_and_no_long_silence() -> None:
    windows = load_starter_air_windows()
    catalog = load_starter_catalog(CATALOG_PATH, require_complete=True)
    for entry in catalog.entries:
        if entry.path not in windows:
            continue
        window = windows[entry.path]
        data = entry.path.read_bytes()
        with entry.path.open("rb") as handle:
            _skip_id3_and_xing_header(handle)
            bounds = constant_frame_air_window(handle, window.start_seconds, window.end_seconds)
        assert bounds is not None
        whole = _frames_with_sound(_decode(data))
        aired = _frames_with_sound(_decode(data[bounds[0] : bounds[1]]))
        file_end = len(whole) - round(FILE_END_SECONDS / FRAME_SECONDS)
        assert abs(sum(aired) - sum(whole[:file_end])) <= 2
        assert aired[::-1].index(True) * FRAME_SECONDS < 0.5
