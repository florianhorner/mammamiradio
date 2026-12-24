from __future__ import annotations

import json
from pathlib import Path

import pytest

from mammamiradio.media import starter
from mammamiradio.media.starter import (
    AIR_WINDOW_PATH,
    CATALOG_PATH,
    StarterCatalogError,
    load_starter_air_windows,
    load_starter_catalog,
    starter_air_window,
)
from mammamiradio.web.mp3_frames import _skip_id3_and_xing_header, constant_frame_air_window

WINDOWED_TITLES = {"Smallest - Stories"}


def _table() -> dict:
    return json.loads(AIR_WINDOW_PATH.read_text(encoding="utf-8"))


def test_every_window_names_an_approved_file_and_fits_it_on_whole_frames() -> None:
    catalog = load_starter_catalog(CATALOG_PATH, require_complete=True, verify_all=True)
    by_path = {entry.path: entry for entry in catalog.entries}
    windows = load_starter_air_windows()

    assert {by_path[path].title for path in windows} == WINDOWED_TITLES
    for path, window in windows.items():
        entry = by_path[path]
        assert 0 <= window.start_seconds < window.end_seconds <= entry.duration_seconds
        with path.open("rb") as handle:
            _skip_id3_and_xing_header(handle)
            bounds = constant_frame_air_window(handle, window.start_seconds, window.end_seconds)
        assert bounds is not None, entry.title
        start, end = bounds
        assert (end - start) % 576 == 0
        assert end < entry.byte_size, f"{entry.title} keeps its silent tail"


def test_only_the_end_of_a_song_is_left_out() -> None:
    """The music credits say the silence "at the end" is not played."""
    assert all(window.start_seconds == 0 for window in load_starter_air_windows().values())


def test_rows_name_their_track() -> None:
    catalog = load_starter_catalog(CATALOG_PATH, require_complete=True)
    titles = {entry.sha256: entry.title for entry in catalog.entries}
    for row in _table()["windows"]:
        assert row["title"] == titles[row["sha256"]]


def test_a_song_without_a_row_has_no_window(monkeypatch) -> None:
    monkeypatch.setattr(starter, "_air_windows", None)
    catalog = load_starter_catalog(CATALOG_PATH, require_complete=True)
    unwindowed = [entry for entry in catalog.entries if entry.title not in WINDOWED_TITLES]
    assert len(unwindowed) == 11
    assert all(starter_air_window(entry.path) is None for entry in unwindowed)
    windowed = next(entry for entry in catalog.entries if entry.title in WINDOWED_TITLES)
    assert starter_air_window(windowed.path) is not None


def _write(tmp_path: Path, rows: list[dict], **extra) -> Path:
    path = tmp_path / "air_window.json"
    path.write_text(json.dumps({"schema_version": 1, "windows": rows, **extra}), encoding="utf-8")
    return path


def _first_row() -> dict:
    return dict(_table()["windows"][0])


@pytest.mark.parametrize(
    ("mutate", "message"),
    [
        (lambda row: row.update(sha256="0" * 64), "names no approved starter file"),
        (lambda row: row.update(start_seconds=-1), "start_seconds must be zero or more"),
        (lambda row: row.update(start_seconds=True), "start_seconds must be zero or more"),
        (lambda row: row.update(end_seconds=row["start_seconds"]), "end_seconds must follow"),
        (lambda row: row.update(end_seconds=10_000), "lies past the end"),
        (lambda row: row.update(start_seconds=float("nan")), "start_seconds must be zero or more"),
        (lambda row: row.update(end_seconds=float("nan")), "end_seconds must follow"),
    ],
)
def test_loader_rejects_rows_that_do_not_fit_an_approved_file(tmp_path: Path, mutate, message: str) -> None:
    row = _first_row()
    mutate(row)
    with pytest.raises(StarterCatalogError, match=message):
        load_starter_air_windows(_write(tmp_path, [row]))


def test_loader_rejects_a_repeated_file_and_bad_shapes(tmp_path: Path) -> None:
    row = _first_row()
    with pytest.raises(StarterCatalogError, match="repeats a starter file"):
        load_starter_air_windows(_write(tmp_path, [row, row]))
    bad_version = tmp_path / "v.json"
    bad_version.write_text(json.dumps({"schema_version": 2, "windows": []}), encoding="utf-8")
    with pytest.raises(StarterCatalogError, match="schema_version 1"):
        load_starter_air_windows(bad_version)
    no_list = tmp_path / "l.json"
    no_list.write_text(json.dumps({"schema_version": 1, "windows": {}}), encoding="utf-8")
    with pytest.raises(StarterCatalogError, match="windows list"):
        load_starter_air_windows(no_list)
    with pytest.raises(StarterCatalogError, match="unreadable"):
        load_starter_air_windows(tmp_path / "missing.json")


def test_unusable_table_falls_back_to_whole_files(monkeypatch, caplog) -> None:
    def _broken() -> dict:
        raise StarterCatalogError("broken")

    monkeypatch.setattr(starter, "_air_windows", None)
    monkeypatch.setattr(starter, "load_starter_air_windows", _broken)
    entry = load_starter_catalog(CATALOG_PATH, require_complete=True).entries[0]
    assert starter_air_window(entry.path) is None
    assert "play in full" in caplog.text
