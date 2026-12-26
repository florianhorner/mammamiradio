"""FFmpeg checks that every bundled song keeps to the limits in the air window table."""

from __future__ import annotations

import json
import shutil
import subprocess
from array import array
from functools import cache
from itertools import accumulate
from pathlib import Path

import pytest

from mammamiradio.media.starter import (
    AIR_WINDOW_PATH,
    CATALOG_PATH,
    StarterEntry,
    load_starter_air_windows,
    load_starter_catalog,
)
from mammamiradio.web.mp3_frames import _skip_id3_and_xing_header, constant_frame_air_window

pytestmark = pytest.mark.requires_ffmpeg

SAMPLE_RATE = 48000
FRAME = 1152
FRAME_SECONDS = FRAME / SAMPLE_RATE
SOUND_SWING = 2 * 32768 * 10 ** (-70 / 20)
FILE_END_SECONDS = 0.1
LEVEL_WINDOW = SAMPLE_RATE // 10
LEVEL_HOP = SAMPLE_RATE // 100
EDGE = 60 * SAMPLE_RATE
TOLERANCE_SECONDS = 0.05
LIMITS = json.loads(AIR_WINDOW_PATH.read_text(encoding="utf-8"))["limits"]
SILENT_ENDINGS = {"Smallest - Stories"}
ENTRIES = load_starter_catalog(CATALOG_PATH, require_complete=True, verify_all=False).entries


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


@cache
def _whole_and_aired(path: Path) -> tuple[array, array, int, int]:
    """Decode the whole song and the part that airs, plus the frames left out before and after."""
    data = path.read_bytes()
    window = load_starter_air_windows().get(path)
    with path.open("rb") as handle:
        _skip_id3_and_xing_header(handle)
        audio_start = handle.tell()
        bounds = (audio_start, len(data))
        if window is not None:
            fitted = constant_frame_air_window(handle, window.start_seconds, window.end_seconds)
            assert fitted is not None, path.name
            bounds = fitted
    whole = _decode(data[audio_start:])
    if bounds == (audio_start, len(data)):
        return whole, whole, 0, 0
    aired = _decode(data[bounds[0] : bounds[1]])
    return whole, aired, (bounds[0] - audio_start) // 576, (len(data) - bounds[1]) // 576


def _almost_silent_seconds(samples: array) -> float:
    """Seconds before the first tenth of a second that reaches the limit level."""
    edge = samples[:EDGE]
    energy = [0, *accumulate(value * value for value in edge)]
    loud = LEVEL_WINDOW * (32768 * 10 ** (LIMITS["almost_silent_below_dbfs"] / 20)) ** 2
    for start in range(0, len(edge) - LEVEL_WINDOW + 1, LEVEL_HOP):
        if energy[start + LEVEL_WINDOW] - energy[start] >= loud:
            return start / SAMPLE_RATE
    return len(edge) / SAMPLE_RATE


def _frames_with_sound(samples: array) -> list[bool]:
    """Judge each frame by how far the signal swings, so a constant offset counts as silence."""
    return [
        max(samples[i : i + FRAME]) - min(samples[i : i + FRAME]) > SOUND_SWING
        for i in range(0, len(samples) - FRAME + 1, FRAME)
    ]


@pytest.mark.parametrize("entry", ENTRIES, ids=lambda entry: entry.title)
def test_no_song_airs_a_longer_almost_silent_start_or_ending_than_allowed(entry: StarterEntry) -> None:
    whole, aired, before, after = _whole_and_aired(entry.path)
    start = _almost_silent_seconds(aired)
    ending = _almost_silent_seconds(aired[::-1])
    first = max(0.0, _almost_silent_seconds(whole) - LIMITS["start_seconds"])
    last = len(whole) / SAMPLE_RATE - max(0.0, _almost_silent_seconds(whole[::-1]) - LIMITS["ending_seconds"])
    needed = f"{entry.title} needs an air window of about {first:.3f} to {last:.3f} s"
    assert start <= LIMITS["start_seconds"] + TOLERANCE_SECONDS, needed
    assert ending <= LIMITS["ending_seconds"] + TOLERANCE_SECONDS, needed
    assert abs(before * FRAME_SECONDS - first) <= TOLERANCE_SECONDS, needed
    if entry.title not in SILENT_ENDINGS:
        assert abs(len(whole) / SAMPLE_RATE - after * FRAME_SECONDS - last) <= TOLERANCE_SECONDS, needed


@pytest.mark.parametrize("title", sorted(SILENT_ENDINGS))
def test_an_ending_cut_below_the_limit_leaves_out_total_silence_only(title: str) -> None:
    entry = next(entry for entry in ENTRIES if entry.title == title)
    whole, aired, before, after = _whole_and_aired(entry.path)
    flags = _frames_with_sound(whole)
    end = len(flags) - after
    file_end = len(flags) - round(FILE_END_SECONDS / FRAME_SECONDS)
    assert before == 0
    assert file_end - end > 25 / FRAME_SECONDS
    assert not any(flags[end:file_end])
    last_sound = max(i for i in range(end) if flags[i])
    assert 0.1 < (end - last_sound) * FRAME_SECONDS < 0.5
    aired_flags = _frames_with_sound(aired)
    assert abs(sum(aired_flags) - sum(flags[:file_end])) <= 2
    assert aired_flags[::-1].index(True) * FRAME_SECONDS < 0.5
