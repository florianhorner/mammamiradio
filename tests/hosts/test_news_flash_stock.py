"""Stock news lines: several per language, each aired once before a repeat."""

from __future__ import annotations

import itertools
from unittest.mock import AsyncMock, patch

import pytest

import mammamiradio.hosts.scriptwriter as scriptwriter_module
from mammamiradio.core.config import load_config
from mammamiradio.core.listener_truth import find_unsafe_listener_claim
from mammamiradio.core.models import StationState, Track
from mammamiradio.core.spoken_assets import approved_spoken_asset_entries
from mammamiradio.hosts.scriptwriter import (
    _NEWS_FLASH_STOCK,
    _news_flash_fallback,
    _normal_mode_language_ok,
    is_stock_news_flash,
    return_news_flash_line,
    write_news_flash,
)


@pytest.fixture(autouse=True)
def _fresh_bag(monkeypatch):
    monkeypatch.setattr(scriptwriter_module, "_news_flash_bag", {})
    monkeypatch.setattr(scriptwriter_module, "_news_flash_last", {})


@pytest.fixture()
def config():
    cfg = load_config()
    cfg.anthropic_api_key = ""
    cfg.openai_api_key = ""
    return cfg


@pytest.fixture()
def state():
    return StationState(playlist=[Track(title="Test", artist="Artist", duration_ms=1000, spotify_id="test1")])


def _italian(config) -> None:
    config.super_italian_mode = True
    config.station.language = "it"


def test_each_language_has_twelve_distinct_lines() -> None:
    for language in ("en", "it"):
        lines = _NEWS_FLASH_STOCK[language]
        assert len(lines) == 12
        assert len(set(lines)) == 12


@pytest.mark.parametrize("language", ["en", "it"])
def test_every_line_has_one_recording_that_says_exactly_that(config, language) -> None:
    recordings = [entry for entry in approved_spoken_asset_entries("news") if entry.language == language]

    assert sorted(entry.transcript for entry in recordings) == sorted(_NEWS_FLASH_STOCK[language])
    assert {entry.cast for entry in recordings} == {("Marco",), ("Giulia",)}
    assert {"Marco", "Giulia"} <= {host.name for host in config.hosts}


@pytest.mark.parametrize("language", ["en", "it"])
@pytest.mark.parametrize("finished", [False, True])
def test_a_returned_line_airs_at_the_end_of_the_same_round(config, language, finished) -> None:
    if language == "it":
        _italian(config)
    lines = _NEWS_FLASH_STOCK[language]
    returned = _news_flash_fallback(config)
    return_news_flash_line(returned, finished=finished)
    return_news_flash_line(returned, finished=finished)

    drawn = [_news_flash_fallback(config) for _ in lines]

    assert sorted(drawn) == sorted(lines)
    assert drawn[-1] == returned


def test_a_dropped_flash_still_completes_its_round(config) -> None:
    lines = _NEWS_FLASH_STOCK["en"]
    last = [_news_flash_fallback(config) for _ in lines][-1]
    for _ in range(3):
        return_news_flash_line(last, finished=True)
        assert _news_flash_fallback(config) == last

    drawn = [_news_flash_fallback(config) for _ in lines]
    assert sorted(drawn) == sorted(lines)
    assert drawn[0] != last


def test_a_last_line_that_cannot_be_voiced_does_not_hold_up_the_others(config) -> None:
    lines = _NEWS_FLASH_STOCK["en"]
    last = [_news_flash_fallback(config) for _ in lines][-1]
    return_news_flash_line(last, finished=False)

    assert _news_flash_fallback(config) == last
    return_news_flash_line(last, finished=False)
    drawn = [_news_flash_fallback(config) for _ in lines]

    assert sorted(drawn) == sorted(lines)
    assert drawn[-1] == last


def test_a_line_returned_after_the_next_round_began_is_not_doubled(config) -> None:
    lines = _NEWS_FLASH_STOCK["en"]
    last = [_news_flash_fallback(config) for _ in lines][-1]
    opener = _news_flash_fallback(config)
    return_news_flash_line(last, finished=True)

    rest = [_news_flash_fallback(config) for _ in lines[1:]]
    assert sorted([opener, *rest]) == sorted(lines)


@pytest.mark.parametrize("language", ["en", "it"])
def test_every_line_airs_once_before_any_repeats(config, language) -> None:
    if language == "it":
        _italian(config)
    lines = set(_NEWS_FLASH_STOCK[language])

    drawn = [_news_flash_fallback(config) for _ in range(3 * len(lines))]

    for start in range(0, len(drawn), len(lines)):
        assert set(drawn[start : start + len(lines)]) == lines
    assert all(first != second for first, second in itertools.pairwise(drawn))


def test_a_new_round_does_not_start_with_the_line_that_just_aired(config) -> None:
    lines = _NEWS_FLASH_STOCK["en"]
    with patch("mammamiradio.hosts.scriptwriter.random.shuffle"):
        first_round = [_news_flash_fallback(config) for _ in lines]
    last = first_round[-1]

    with patch(
        "mammamiradio.hosts.scriptwriter.random.shuffle",
        side_effect=lambda bag: bag.sort(key=lambda line: line == last),
    ):
        assert _news_flash_fallback(config) != last


def test_italian_lines_only_for_a_super_italian_station_that_speaks_italian(config) -> None:
    config.super_italian_mode = True
    config.station.language = "de"
    assert _news_flash_fallback(config) in _NEWS_FLASH_STOCK["en"]
    config.station.language = "it"
    assert _news_flash_fallback(config) in _NEWS_FLASH_STOCK["it"]
    config.super_italian_mode = False
    assert _news_flash_fallback(config) in _NEWS_FLASH_STOCK["en"]


def test_lines_pass_the_language_check_and_claim_nothing_about_the_listener(config) -> None:
    for line in _NEWS_FLASH_STOCK["en"]:
        assert _normal_mode_language_ok([line], config), line
    for line in (*_NEWS_FLASH_STOCK["en"], *_NEWS_FLASH_STOCK["it"]):
        assert find_unsafe_listener_claim(line) is None, line
        assert "{" not in line


def test_stock_check_does_not_draw(config) -> None:
    for line in (*_NEWS_FLASH_STOCK["en"], *_NEWS_FLASH_STOCK["it"]):
        assert is_stock_news_flash(line)
    assert not is_stock_news_flash("Breaking: the studio cat has learned to whistle.")
    assert scriptwriter_module._news_flash_bag == {}


@pytest.mark.asyncio
async def test_first_three_keyless_flashes_are_three_different_breaking_lines(config, state) -> None:
    flashes = [await write_news_flash(state, config) for _ in range(3)]

    assert len({text for _host, text, _category in flashes}) == 3
    assert all(category == "breaking" for _host, _text, category in flashes)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("response", "language_ok"),
    [
        (Exception("network error"), [True]),
        ({"text": ""}, [True]),
        ({"text": "Something the guard turns back."}, [False]),
    ],
)
async def test_keyed_failure_paths_draw_from_the_same_pool(config, state, response, language_ok) -> None:
    config.anthropic_api_key = "test-key"
    effect = response if isinstance(response, Exception) else None
    with (
        patch(
            "mammamiradio.hosts.scriptwriter._generate_json_response",
            new_callable=AsyncMock,
            side_effect=effect,
            return_value=None if effect else response,
        ),
        patch("mammamiradio.hosts.scriptwriter._normal_mode_language_ok", side_effect=language_ok * 4),
    ):
        _host, text, _category = await write_news_flash(state, config, category="breaking")

    assert text in _NEWS_FLASH_STOCK["en"]
