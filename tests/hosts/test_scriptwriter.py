"""Tests for scriptwriter module: prompt building, banter, and ad generation."""

from __future__ import annotations

import asyncio
import json
import subprocess
import sys
import textwrap
import threading
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import anthropic
import httpx2
import openai
import pytest

import mammamiradio.hosts.scriptwriter as scriptwriter_module
from mammamiradio.core.config import DEFAULT_ROLE, _empty_models, load_config, resolve_model
from mammamiradio.core.listener_session import CompanionshipDurationBucket, CompanionshipPromptContext
from mammamiradio.core.models import (
    LISTENER_REQUEST_FORCE_REVISION_KEY,
    LISTENER_REQUEST_PIN_REVISION_KEY,
    LLM_COST_CATEGORIES,
    ChaosSubtype,
    DialogueLine,
    Heading,
    HostPersonality,
    Segment,
    SegmentType,
    StationState,
    Track,
)
from mammamiradio.hosts.ad_creative import (
    AD_FORMATS,
    ALL_FORMATS,
    DISCLAIMER_ROLE,
    SPEAKER_ROLES,
    AdBrand,
    AdFormat,
    AdScript,
    AdVoice,
    CampaignSpine,
)
from mammamiradio.hosts.language_policy import (
    NORMAL_MODE_ENGLISH_MAX,
    NORMAL_MODE_ENGLISH_MIN,
    NORMAL_MODE_ENGLISH_TARGET,
    assess_language,
)
from mammamiradio.hosts.memory_extractor import MEMORY_EXTRACT_CALLER, MemoryExtractionCommit
from mammamiradio.hosts.prompt_world import language_mode_rule
from mammamiradio.hosts.scriptwriter import (
    _LOCAL_BALLOON_GUEST_HOST,
    _NORMAL_MODE_LANGUAGE_REPAIR,
    CHAOS_MODE_BLOCK,
    ListenerRequestCommit,
    _banter_commit,
    _banter_exchange_count,
    _banter_fallback_pools,
    _banter_turn_taking_ok,
    _build_system_prompt,
    _chaos_prompt_block,
    _chaos_stock_exchange,
    _host_expression_block,
    _massage_transition_text,
    _personality_modifier,
    _plan_listener_request_block,
    _regular_hosts,
    assess_spoken_texts,
    repair_banter_without_listener_context,
    write_ad,
    write_banter,
    write_news_flash,
    write_transition,
)
from mammamiradio.release_campaign import ReleaseBeatOffer
from mammamiradio.web.persistence import _apply_live_credentials
from mammamiradio.web.streamer import _provider_health_snapshot
from tests.home_fixtures import SYNTHETIC_BINDINGS


@pytest.fixture()
def config():
    cfg = load_config()
    cfg.anthropic_api_key = "test-key"
    cfg.openai_api_key = ""
    return cfg


@pytest.fixture()
def state():
    return StationState(playlist=[Track(title="Test", artist="Artist", duration_ms=1000, spotify_id="test1")])


@pytest.fixture(autouse=True)
def _reset_provider_backoff_state(monkeypatch):
    scriptwriter_module.reset_provider_backoff()
    original_get_client = scriptwriter_module._get_client

    def _get_client_with_mock_options(*args, **kwargs):
        client = original_get_client(*args, **kwargs)
        # The real SDK returns a configured client here. Existing unit mocks
        # model only messages.create, so make their per-call configuration
        # preserve that same fake transport rather than fabricate a new mock.
        if isinstance(client, MagicMock):
            client.with_options.return_value = client
        return client

    monkeypatch.setattr(scriptwriter_module, "_get_client", _get_client_with_mock_options)
    yield
    scriptwriter_module.reset_provider_backoff()


def _mock_anthropic_response(text: str):
    """Build a mock AsyncAnthropic whose messages.create returns the given text."""
    mock_content_block = MagicMock()
    mock_content_block.text = text

    mock_response = MagicMock()
    mock_response.content = [mock_content_block]

    mock_client = MagicMock()
    mock_client.messages = MagicMock()
    mock_client.messages.create = AsyncMock(return_value=mock_response)

    mock_cls = MagicMock(return_value=mock_client)
    return mock_cls


def _anthropic_status_error(
    error_class,
    status_code: int,
    *,
    message: str = "Anthropic API error",
    error_type: str = "api_error",
    headers: dict[str, str] | None = None,
):
    """Build a real Anthropic SDK status exception with a real HTTP response."""
    request = httpx2.Request("POST", "https://api.anthropic.test/v1/messages")
    response = httpx2.Response(status_code, headers=headers, request=request)
    return error_class(message, response=response, body={"error": {"type": error_type}})


def _openai_completion(text: str, *, finish_reason: str = "stop", completion_tokens: int = 7):
    """Build one mock OpenAI chat completion. finish_reason defaults to "stop"
    because production code now reads it (an unset MagicMock attr would compare
    unequal to both "stop" and "length" and silently skew the retry gate)."""
    mock_message = MagicMock()
    mock_message.content = text

    mock_choice = MagicMock()
    mock_choice.message = mock_message
    mock_choice.finish_reason = finish_reason

    mock_usage = MagicMock()
    mock_usage.prompt_tokens = 11
    mock_usage.completion_tokens = completion_tokens

    mock_response = MagicMock()
    mock_response.choices = [mock_choice]
    mock_response.usage = mock_usage
    return mock_response


def _mock_openai_response(text: str):
    """Build a mock OpenAI client whose chat.completions.create returns the given text."""
    mock_client = MagicMock()
    mock_client.chat = MagicMock()
    mock_client.chat.completions = MagicMock()
    mock_client.chat.completions.create = MagicMock(return_value=_openai_completion(text))
    return mock_client


# --- _build_system_prompt tests ---


def test_system_prompt_includes_host_names(config):
    prompt = _build_system_prompt(config)
    for host in config.hosts:
        assert host.name in prompt


def test_system_prompt_includes_language(config):
    prompt = _build_system_prompt(config)
    assert config.station.language in prompt


def test_system_prompt_includes_theme(config):
    prompt = _build_system_prompt(config)
    assert config.station.theme in prompt


def test_system_prompt_includes_station_name(config):
    prompt = _build_system_prompt(config)
    assert config.station.name in prompt


def test_system_prompt_bans_forward_framing_for_played_tracks(config):
    """A track pulled from played_tracks history must never be framed as upcoming
    — this is what let a host's "and after that ... —" line about an already-aired
    song sound like it was teasing something still ahead of the listener."""
    prompt = _build_system_prompt(config)
    assert "ALREADY-PLAYED TRACKS" in prompt
    assert '"after that"' in prompt
    assert '"next"' in prompt
    assert "we just heard" in prompt


def test_system_prompt_requires_answered_interruptions(config):
    """Prompt fiction keeps the cut-ins but forbids a stranded final host line."""
    prompt = _build_system_prompt(config)

    assert "immediate answer or counter from a different host" in prompt
    assert "The final line of every exchange is a complete thought." in prompt
    assert "hosts abandon sentences" not in prompt

    from mammamiradio.hosts import prompt_world

    storm = prompt_world.CHAOS_SUBTYPE_BLOCKS[ChaosSubtype.ABANDONED_STORM]
    assert "immediately answers or counters" in storm
    assert "ending on a complete thought" in storm
    assert "No sentence finishes cleanly" not in storm


def test_system_prompt_uses_resolved_station_identity(config):
    config.station.name = "Engine Internal"
    config.brand.station_name = "Legacy Brand"
    config.identity.station_name = "Radio Test"

    prompt = _build_system_prompt(config)

    assert 'called "Radio Test"' in prompt
    assert 'The ONLY radio station name you may ever write is\n  "Radio Test"' in prompt
    assert "Engine Internal" not in prompt
    assert "Legacy Brand" not in prompt


def test_prompt_world_constants_byte_stable():
    """Pin the moved prompt-fiction constants byte-for-byte (env-independent).

    Guards the verbatim prompt_world extraction against whitespace / load-bearing-
    newline drift — the substring assertions above wouldn't catch a stray newline.
    Unlike the assembled system prompt (which varies with config/env, so it can't be
    pinned across machines and CI), these are pure module constants and hash stably
    everywhere. If the prompt-fiction data legitimately changes, re-capture the hash.
    """
    import hashlib

    from mammamiradio.hosts import prompt_world as pw

    blob = "\x00".join(
        [
            repr(pw._EXPRESSION_BANK),
            repr(pw._HOST_FINGERPRINTS),
            pw._ECHO_STYLE_INSTRUCTION,
            pw._REACT_STYLE_INSTRUCTION,
            pw._EXCLAIM_STYLE_INSTRUCTION,
            repr(pw._STYLE_INSTRUCTIONS),
            pw.CHAOS_MODE_BLOCK,
            pw.FESTIVAL_MODE_BLOCK,
            repr(pw.CHAOS_SUBTYPE_BLOCKS),
            repr(pw.EXCHANGE_SHAPES),
            repr(pw.EXCHANGE_SHAPE_WEIGHTS),
            repr(pw.GENERIC_EXCHANGE_SHAPES),
            repr(pw.GENERIC_EXCHANGE_SHAPE_WEIGHTS),
            repr(pw.HOST_SEED_LORE),
            repr(sorted((tuple(sorted(pair)), lore) for pair, lore in pw.HOST_SEED_LORE_BY_PAIR.items())),
            repr(pw.LORE_SAMPLE_RATE),
        ]
    )
    assert (
        hashlib.sha256(blob.encode("utf-8")).hexdigest()
        == "d56fb2b20a338cf21d29aa8652b948b43cf6413158c5e129cbe9f84f0d9ca299"
    ), "prompt-fiction constants changed — if intentional, re-capture the hash"


def test_hot_reload_resets_system_prompt_cache():
    """Reloading scriptwriter must clear the cached system prompt.

    /api/hot-reload reloads prompt_world then scriptwriter. importlib.reload re-runs
    scriptwriter's module body, which re-executes ``_cached_system_prompt = ""`` /
    ``_cached_prompt_key = ""``. Without that reset, an operator editing prompt_world.py
    and hot-reloading would keep serving the stale cached prompt until the config
    structure changed. This locks the propagation contract.
    """
    import importlib

    scriptwriter_module._cached_system_prompt = "stale-sentinel"
    scriptwriter_module._cached_prompt_key = "stale-key"
    importlib.reload(scriptwriter_module)
    assert scriptwriter_module._cached_system_prompt == ""
    assert scriptwriter_module._cached_prompt_key == ""


def test_transitions_fallbacks_extraction_structural_and_reexport():
    """Guard the H1b move of transition + fallback data to their own modules.

    Structural, not byte-locked: these are frequently-tuned host copy, so we assert the
    moved constants stay well-formed rather than pinning a hash (test_chaos_banter /
    test_ads pin the exact chaos + ad-break content; the transition map is covered here
    plus by test_massage_transition_text_*). Re-export identity: every moved symbol the
    facade re-exposes must resolve to the SAME object as its new home, so the facade
    re-import didn't fork a stale copy.
    """
    from mammamiradio.hosts import fallbacks, transitions

    # transitions: rewrite map covers each next-segment, openers/stems are non-empty str
    assert {"banter", "ad", "news_flash"} <= set(transitions._TRANSITION_REWRITE_MAP)
    for openers in transitions._TRANSITION_REWRITE_MAP.values():
        assert openers and all(isinstance(o, str) and o.strip() for o in openers)
    assert transitions._BORING_TRANSITION_STEMS and all(
        isinstance(s, str) and s for s in transitions._BORING_TRANSITION_STEMS
    )

    # fallbacks: every chaos subtype has stock lines; ad bumpers are non-empty str
    assert set(fallbacks.CHAOS_STOCK_LINES) == set(ChaosSubtype)
    for lines in fallbacks.CHAOS_STOCK_LINES.values():
        assert lines and all(isinstance(line, str) and line.strip() for line in lines)
    for bumpers in (fallbacks.AD_BREAK_INTROS, fallbacks.AD_BREAK_OUTROS):
        assert bumpers and all(isinstance(b, str) and b.strip() for b in bumpers)

    # facade re-export identity — same object, not a forked copy. Every moved symbol
    # the facade still exposes (producer/tests read these through scriptwriter) is checked
    # uniformly so the AD_BREAK_* re-export can't silently drop off the facade namespace.
    assert scriptwriter_module.CHAOS_STOCK_LINES is fallbacks.CHAOS_STOCK_LINES
    assert scriptwriter_module.AD_BREAK_INTROS is fallbacks.AD_BREAK_INTROS
    assert scriptwriter_module.AD_BREAK_OUTROS is fallbacks.AD_BREAK_OUTROS
    assert scriptwriter_module._massage_transition_text is transitions._massage_transition_text
    assert scriptwriter_module._transition_stem is transitions._transition_stem
    assert scriptwriter_module._transition_text_usable is transitions._transition_text_usable
    assert scriptwriter_module._transition_stock_copy is transitions._transition_stock_copy


def test_transition_stock_fallbacks_cover_all_segments_and_modes():
    """Every deterministic handoff is complete, mode-specific, and airable."""
    from mammamiradio.hosts import transitions

    expected_normal = {
        "banter": "Stay with us, amici — we have one more thing to settle.",
        "ad": "Stay close, amici — a quick word from our sponsors.",
        "news_flash": "Hold that thought, amici — a bulletin just reached the desk.",
    }
    expected_italian = {
        "banter": "Restate con noi, amici — c'è ancora qualcosa da chiarire.",
        "ad": "Restate con noi, amici — un messaggio dai nostri sponsor.",
        "news_flash": "Attenzione, amici — è arrivato un aggiornamento in redazione.",
    }

    for super_italian, expected in ((False, expected_normal), (True, expected_italian)):
        fallbacks = transitions._transition_stock_fallbacks(super_italian=super_italian)
        assert fallbacks == expected
        assert len(set(fallbacks.values())) == 3
        for segment, text in expected.items():
            assert transitions._transition_stock_copy(segment, super_italian=super_italian) == text
            assert transitions._transition_text_usable(text)


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        (None, False),
        (42, False),
        ("Go", False),
        ("And now", False),
        ("Hold that—", False),
        ("Hold that–", False),
        ("Hold that-", False),
        ("Hold that--", False),
        ("Hold that thought--", False),
        ('Hold that-")]', False),
        ('Hold that-- " )', False),
        ("Hold that...", False),
        ("Hold that…", False),
        ("That landing has teeth, amici.", True),
    ],
)
def test_transition_text_usable_predicate(text, expected):
    from mammamiradio.hosts.transitions import _transition_text_usable

    assert _transition_text_usable(text) is expected


def test_news_flash_category_prompts_do_not_seed_recycled_premises():
    """News flash category prompts must not hand the model tired concrete jokes.

    The categories should describe shape and tone, leaving the LLM to invent a
    fresh premise for each bulletin instead of copying hardcoded examples.
    """
    joined = " ".join(scriptwriter_module.NEWS_FLASH_CATEGORIES.values()).lower()

    for stale_fragment in (
        "buffalo",
        "autostrada",
        "pavarotti",
        "all restaurants",
        "vatican has released",
        "leaning tower",
        "raining espresso",
        "panna on carbonara",
    ):
        assert stale_fragment not in joined

    for copied_submission_fragment in (
        "almost a crime",
        "where to have lunch",
        "with this heat, better",
        "record highs",
        "still undefeated",
        "second medical opinion",
        "cannot be translated into words",
        "nobody wanted more lasagna",
        "not that way. listen to me",
        "broke spaghetti in half",
    ):
        assert copied_submission_fragment not in joined

    for category, prompt in scriptwriter_module.NEWS_FLASH_CATEGORIES.items():
        assert "invent" in prompt.lower(), f"{category} prompt should require fresh premises"


# --- _host_expression_block tests ---


def test_host_expression_block_known_hosts():
    result = _host_expression_block(["Giulia", "Marco"])
    assert "Giulia's preferred expressions:" in result
    assert "Marco's preferred expressions:" in result


def test_host_expression_block_custom_host():
    result = _host_expression_block(["CustomDJ"])
    assert "use the full expression bank below" in result


def test_system_prompt_contains_fingerprint(config):
    prompt = _build_system_prompt(config)
    assert "preferred expressions:" in prompt


def test_system_prompt_no_legacy_fillers(config):
    prompt = _build_system_prompt(config)
    # The old encouraged-filler list included "oddio" and "aspetta aspetta".
    # Confirm neither appears as an encouraged filler (the VARIETY RULE may still
    # mention oddio in a de-emphasis context, so we check the old encouragement phrase).
    assert "oddio, aspetta aspetta" not in prompt
    assert "basta, dai, ma va, figurati" not in prompt


def test_host_expression_block_distinct_sections():
    result = _host_expression_block(["Giulia", "Marco"])
    giulia_start = result.index("Giulia's preferred expressions:")
    marco_start = result.index("Marco's preferred expressions:")
    giulia_section = result[giulia_start:marco_start]
    marco_section = result[marco_start:]
    # Confirm the sections have different content — hosts are not interchangeable
    assert giulia_section != marco_section


def test_host_expression_block_case_sensitivity():
    # Host name matching is case-sensitive; lowercase falls back to full bank
    result_lower = _host_expression_block(["giulia"])
    assert "use the full expression bank below" in result_lower
    result_exact = _host_expression_block(["Giulia"])
    assert "Giulia's preferred expressions:" in result_exact


def test_system_prompt_contains_giulia_expression(config):
    # Verify a specific Giulia fingerprint expression actually lands in the prompt
    prompt = _build_system_prompt(config)
    assert "Ammazza!" in prompt


def test_abbreviated_bank_block_covers_all_registers():
    from mammamiradio.hosts.scriptwriter import _abbreviated_bank_block

    result = _abbreviated_bank_block()
    for category in ("surprise", "hesitation", "agreement", "disagreement", "transition", "reaction"):
        assert f"[{category}]" in result


def test_abbreviated_bank_block_reads_from_expression_bank():
    from mammamiradio.hosts.scriptwriter import _EXPRESSION_BANK, _abbreviated_bank_block

    result = _abbreviated_bank_block()
    # First expression in every category should appear in the output
    for exprs in _EXPRESSION_BANK.values():
        assert exprs[0] in result


def test_system_prompt_abbreviated_bank_in_sync(config):
    # The abbreviated bank in the built prompt must contain expressions
    # from _EXPRESSION_BANK, not a stale hard-coded list
    from mammamiradio.hosts.scriptwriter import _EXPRESSION_BANK

    prompt = _build_system_prompt(config)
    first_surprise = _EXPRESSION_BANK["surprise"][0]
    assert first_surprise in prompt


def test_chaos_mode_block_is_not_in_cached_system_prompt(config, state):
    state.chaos_mode_active = True

    assert CHAOS_MODE_BLOCK.strip() not in _build_system_prompt(config)
    assert "CHAOS_FOURTH_WALL" in _chaos_prompt_block(state, ChaosSubtype.FOURTH_WALL)


def test_massage_transition_text_rewrites_repeated_che_pezzo():
    text = _massage_transition_text(
        "Che pezzo, mamma mia.",
        "banter",
        ["Che pezzo assurdo.", "Che pezzo, davvero."],
    )

    assert "che pezzo" not in text.lower()


def test_massage_transition_text_keeps_fresh_opener():
    text = _massage_transition_text(
        "Aspetta un secondo, qui c'e da ridere.",
        "banter",
        ["Che pezzo, mamma mia."],
    )

    assert text == "Aspetta un secondo, qui c'e da ridere."


def test_massage_transition_text_all_rewrites_exhausted_returns_first():
    """When the opener is a repeated boring stem AND every rewrite candidate's stem is
    already in the recent set, fall through to the first canned opener (defensive path).
    """
    from mammamiradio.hosts.transitions import _TRANSITION_REWRITE_MAP

    recent = ["Allora"] + _TRANSITION_REWRITE_MAP["banter"]
    text = _massage_transition_text("Allora", "banter", recent)
    assert text == _TRANSITION_REWRITE_MAP["banter"][0]


# --- write_banter tests ---


def _packaged_banter_response(config):
    return {
        "lines": [
            {"host": config.hosts[0].name, "text": "The Studio B mug has finally returned."},
            {"host": config.hosts[1].name, "text": "Put it down. I want a witness."},
        ],
        "new_joke": None,
        "home_fact_id": None,
    }


@pytest.mark.asyncio
async def test_packaged_evergreen_banter_uses_direction_without_live_context(config, state):
    captured = {}

    async def _generate(**kwargs):
        captured["prompt"] = kwargs["prompt"]
        return _packaged_banter_response(config)

    with (
        patch(
            "mammamiradio.hosts.scriptwriter.compute_context_block",
            side_effect=AssertionError("packaged copy must not read live time context"),
        ),
        patch(
            "mammamiradio.hosts.scriptwriter._generate_json_response_with_language_guard",
            new=_generate,
        ),
    ):
        lines, _commit = await write_banter(
            state,
            config,
            packaged_context="evergreen",
            creative_direction="Debate the missing Studio B mug.",
            include_listener_request=False,
            require_generated=True,
        )

    assert len(lines) == 2
    prompt = captured["prompt"]
    assert "Debate the missing Studio B mug." in prompt
    assert "No predecessor context is available" in prompt
    assert "opening of the show" not in prompt


@pytest.mark.asyncio
async def test_packaged_exact_banter_receives_only_declared_track_metadata(config, state):
    track = Track(title="Long Time Coming", artist="Kevin MacLeod", duration_ms=1, spotify_id="starter")
    state.played_tracks.append(track)
    captured = {}

    async def _generate(**kwargs):
        captured["prompt"] = kwargs["prompt"]
        return _packaged_banter_response(config)

    with (
        patch(
            "mammamiradio.hosts.scriptwriter.compute_context_block",
            side_effect=AssertionError("packaged copy must not read live time context"),
        ),
        patch(
            "mammamiradio.hosts.scriptwriter._generate_json_response_with_language_guard",
            new=_generate,
        ),
    ):
        await write_banter(
            state,
            config,
            packaged_context="exact_track",
            creative_direction="Use literal title wordplay only.",
            include_listener_request=False,
            require_generated=True,
        )

    prompt = captured["prompt"]
    assert f"Just played: {track.display}" in prompt
    assert "Just played: [" not in prompt
    assert track.display in prompt
    assert "Use literal title wordplay only." in prompt
    assert "you did not hear the recording" in prompt
    assert "festival association" in prompt


@pytest.mark.asyncio
async def test_packaged_context_rejects_wrong_track_cardinality(config, state):
    with pytest.raises(ValueError, match="requires exactly one played track"):
        await write_banter(state, config, packaged_context="exact_track")

    state.played_tracks.append(Track(title="Track", artist="Artist", duration_ms=1, spotify_id="one"))
    with pytest.raises(ValueError, match="cannot receive a played track"):
        await write_banter(state, config, packaged_context="evergreen")

    state.played_tracks.append(Track(title="Extra", artist="Artist", duration_ms=1, spotify_id="two"))
    with pytest.raises(ValueError, match="requires exactly one played track"):
        await write_banter(state, config, packaged_context="exact_track")


@pytest.mark.asyncio
async def test_packaged_context_rejects_unknown_mode(config, state):
    with pytest.raises(ValueError, match="unknown packaged banter context"):
        await write_banter(state, config, packaged_context="live_show")  # type: ignore[arg-type]


@pytest.mark.asyncio
async def test_require_generated_requires_packaged_context(config, state):
    with pytest.raises(ValueError, match="require_generated applies only to packaged"):
        await write_banter(state, config, require_generated=True)


@pytest.mark.asyncio
async def test_creative_direction_requires_packaged_context(config, state):
    with pytest.raises(ValueError, match="creative_direction applies only to packaged"):
        await write_banter(state, config, creative_direction="Keep Studio B folklore timeless.")


@pytest.mark.asyncio
async def test_packaged_banter_rejects_companionship_context(config, state):
    companionship = CompanionshipPromptContext(CompanionshipDurationBucket.MINUTES_30_TO_44)
    with pytest.raises(ValueError, match="cannot receive companionship_context"):
        await write_banter(
            state,
            config,
            packaged_context="evergreen",
            companionship_context=companionship,
        )


@pytest.mark.asyncio
async def test_packaged_banter_rejects_stock_copy_when_generation_unavailable(config, state):
    config.anthropic_api_key = ""
    config.openai_api_key = ""

    with pytest.raises(RuntimeError, match="requires generated script copy"):
        await write_banter(state, config, packaged_context="evergreen", require_generated=True)


@pytest.mark.asyncio
async def test_packaged_banter_rejects_stock_copy_after_provider_failure(config, state):
    with (
        patch(
            "mammamiradio.hosts.scriptwriter._generate_json_response_with_language_guard",
            new=AsyncMock(side_effect=RuntimeError("provider failed")),
        ),
        pytest.raises(RuntimeError, match="did not produce usable script copy"),
    ):
        await write_banter(state, config, packaged_context="evergreen", require_generated=True)


@pytest.mark.asyncio
async def test_packaged_banter_excludes_live_home_and_listener_surfaces(config, state):
    config.homeassistant.enabled = True
    config.homeassistant.context_enabled = True
    state.ha_context = "kitchen light is on"
    state.listener.request_count = 3
    state.listener.skip_count = 1
    captured = {}

    async def _generate(**kwargs):
        captured["prompt"] = kwargs["prompt"]
        return _packaged_banter_response(config)

    with (
        patch(
            "mammamiradio.hosts.scriptwriter._load_song_cues",
            new=AsyncMock(side_effect=AssertionError("packaged copy must not load song cues")),
        ),
        patch(
            "mammamiradio.hosts.scriptwriter._generate_json_response_with_language_guard",
            new=_generate,
        ),
    ):
        await write_banter(
            state,
            config,
            packaged_context="evergreen",
            creative_direction="Keep Studio B folklore timeless.",
            include_listener_request=False,
            require_generated=True,
        )

    prompt = captured["prompt"]
    assert "<home_state_data>" not in prompt
    assert "kitchen light is on" not in prompt
    assert "<listener_behavior>" not in prompt
    assert "Keep Studio B folklore timeless." in prompt


@pytest.mark.asyncio
async def test_packaged_banter_suppresses_pending_listener_request_by_default(config, state):
    state.pending_requests = [
        {
            "type": "message",
            "name": "Lucia",
            "message": "Please read my dedication on air forever.",
        }
    ]
    captured = {}

    async def _generate(**kwargs):
        captured["prompt"] = kwargs["prompt"]
        return _packaged_banter_response(config)

    with patch(
        "mammamiradio.hosts.scriptwriter._generate_json_response_with_language_guard",
        new=_generate,
    ):
        lines, commit = await write_banter(
            state,
            config,
            packaged_context="evergreen",
            creative_direction="Keep Studio B folklore timeless.",
            require_generated=True,
        )

    assert len(lines) == 2
    assert commit is not None
    assert commit.listener_request is None
    prompt = captured["prompt"]
    assert "Lucia" not in prompt
    assert "dedication on air forever" not in prompt
    assert "LISTENER REQUEST" not in prompt
    assert state.pending_requests[0]["name"] == "Lucia"


@pytest.mark.asyncio
async def test_packaged_banter_preserves_full_creative_direction(config, state):
    direction = ("Keep the Studio B mug on the third shelf. " * 40).strip()
    assert 1200 < len(direction) <= scriptwriter_module.PACKAGED_BANTER_DIRECTION_MAX_CHARS
    captured = {}

    async def _generate(**kwargs):
        captured["prompt"] = kwargs["prompt"]
        return _packaged_banter_response(config)

    with patch(
        "mammamiradio.hosts.scriptwriter._generate_json_response_with_language_guard",
        new=_generate,
    ):
        await write_banter(
            state,
            config,
            packaged_context="evergreen",
            creative_direction=direction,
            require_generated=True,
        )

    assert direction in captured["prompt"]
    assert f"{direction[:1200]}..." not in captured["prompt"]


@pytest.mark.asyncio
async def test_packaged_banter_rejects_overlong_creative_direction(config, state):
    direction = "x" * (scriptwriter_module.PACKAGED_BANTER_DIRECTION_MAX_CHARS + 1)
    with pytest.raises(ValueError, match="creative direction exceeds"):
        await write_banter(state, config, packaged_context="evergreen", creative_direction=direction)


@pytest.mark.asyncio
async def test_packaged_banter_rejects_overlong_direction_before_provider_check(config, state):
    direction = "x" * (scriptwriter_module.PACKAGED_BANTER_DIRECTION_MAX_CHARS + 1)
    with (
        patch("mammamiradio.hosts.scriptwriter.has_script_llm", return_value=False),
        pytest.raises(ValueError, match="creative direction exceeds"),
    ):
        await write_banter(
            state, config, packaged_context="evergreen", creative_direction=direction, require_generated=True
        )
    with (
        patch("mammamiradio.hosts.scriptwriter.has_script_llm", return_value=False),
        pytest.raises(ValueError, match="creative direction exceeds"),
    ):
        await write_banter(state, config, packaged_context="evergreen", creative_direction=direction)


class _UnusedReleaseCampaign:
    def begin_attempt(self):
        raise AssertionError("packaged copy must not open a release beat attempt")


@pytest.mark.asyncio
async def test_packaged_banter_leaves_live_one_shot_slots_untouched(config, state):
    config.party_mode = None
    state.ha_pending_directive = "say the skip bit now"
    state.ha_pending_directive_source = "operator"
    state.ha_pending_directive_moment_id = "moment-1"
    state.heading = Heading("h-test", "classic://italian/90s", "Anni '90", 1.0, "operator")
    state.heading_pending_announcement = "Anni '90"
    state.heading_pending_narration_kind = "hunt_start"
    state.release_campaign = _UnusedReleaseCampaign()
    captured = {}

    async def _generate(**kwargs):
        captured["prompt"] = kwargs["prompt"]
        return _packaged_banter_response(config)

    with patch(
        "mammamiradio.hosts.scriptwriter._generate_json_response_with_language_guard",
        new=_generate,
    ):
        await write_banter(state, config, packaged_context="evergreen", require_generated=True)

    prompt = captured["prompt"]
    assert "say the skip bit now" not in prompt
    assert "HIGH PRIORITY" not in prompt
    assert "RECORD HUNT" not in prompt
    assert "<release_beat>" not in prompt
    assert state.ha_pending_directive == "say the skip bit now"
    assert state.ha_pending_directive_source == "operator"
    assert state.ha_pending_directive_moment_id == "moment-1"
    assert state.heading_pending_announcement == "Anni '90"
    assert state.heading_pending_narration_kind == "hunt_start"


@pytest.mark.asyncio
async def test_write_banter_parses_valid_json(config, state):
    config.super_italian_mode = True
    host_name = config.hosts[0].name
    response_json = json.dumps(
        {
            "lines": [
                {"host": host_name, "text": "Ciao a tutti!"},
                {"host": host_name, "text": "Che bella giornata!"},
            ],
            "new_joke": None,
        }
    )
    mock_cls = _mock_anthropic_response(response_json)

    with (
        patch("mammamiradio.hosts.scriptwriter._anthropic_client", None),
        patch("mammamiradio.hosts.scriptwriter.anthropic.AsyncAnthropic", mock_cls),
    ):
        result, _ = await write_banter(state, config)

    assert len(result) == 2
    assert result[0][0].name == host_name
    assert result[0][1] == "Ciao a tutti!"
    assert result[1][1] == "Che bella giornata!"


@pytest.mark.asyncio
async def test_write_banter_keeps_v3_delivery_semantic_and_text_clean(config, state):
    """Only one audited cue per V3 host survives; transcript text stays tag-free."""
    config.super_italian_mode = True
    marco, giulia = config.hosts[:2]
    marco.engine = "elevenlabs"
    marco.elevenlabs_model = "eleven_v3"
    marco.delivery_profile = "marco"
    giulia.engine = "elevenlabs"
    giulia.elevenlabs_model = "eleven_v3"
    giulia.delivery_profile = "giulia"
    response = {
        "lines": [
            {"host": marco.name, "text": "[excited] Ci siamo davvero.", "delivery": "energetic"},
            {"host": marco.name, "text": "[laughs] Non fare il poeta.", "delivery": "playful"},
            {"host": giulia.name, "text": "[sarcastic] Certo, era indispensabile.", "delivery": "dry"},
            {"host": giulia.name, "text": "[whispers] Basta così, per favore.", "delivery": "whispers"},
        ],
        "new_joke": None,
    }

    with patch(
        "mammamiradio.hosts.scriptwriter._generate_json_response_with_language_guard",
        new=AsyncMock(return_value=response),
    ) as generate:
        result, _ = await write_banter(state, config)

    assert all(isinstance(line, DialogueLine) for line in result)
    assert [(line.text, line.delivery) for line in result] == [
        ("Ci siamo davvero.", "energetic"),
        ("Non fare il poeta.", "neutral"),
        ("Certo, era indispensabile.", "dry"),
        ("Basta così, per favore.", "neutral"),
    ]
    assert all("[" not in line.text and "]" not in line.text for line in result)
    prompt = generate.await_args.kwargs["prompt"]
    assert "V3 DELIVERY CONTRACT" in prompt
    assert '"delivery": "neutral"' in prompt


@pytest.mark.asyncio
async def test_write_banter_keeps_chaos_delivery_neutral(config, state):
    """Chaos is intentionally expressive in words, never through V3 tag metadata."""
    config.super_italian_mode = True
    marco, giulia = config.hosts[:2]
    response = {
        "lines": [
            {"host": marco.name, "text": "[excited] No, aspetta—", "delivery": "energetic"},
            {"host": giulia.name, "text": "[sarcastic] Ti sto aspettando da ore.", "delivery": "dry"},
        ],
        "new_joke": None,
    }

    with patch(
        "mammamiradio.hosts.scriptwriter._generate_json_response_with_language_guard",
        new=AsyncMock(return_value=response),
    ) as generate:
        result, _ = await write_banter(state, config, chaos_subtype=ChaosSubtype.ICON_MOMENT)

    assert [line.delivery for line in result] == ["neutral", "neutral"]
    assert [line.text for line in result] == ["No, aspetta—", "Ti sto aspettando da ore."]
    assert "V3 DELIVERY CONTRACT" not in generate.await_args.kwargs["prompt"]


@pytest.mark.asyncio
async def test_write_banter_uses_only_selected_home_fact_and_keeps_opaque_handoff(config, state):
    config.homeassistant.enabled = True
    config.homeassistant.context_enabled = True
    config.super_italian_mode = True
    from mammamiradio.home.context_director import PromptFact

    fact = PromptFact(
        fact_id="opaque-fact-1",
        entity_id="weather.example_home",
        topic_key="ambient.temperature",
        fingerprint="fingerprint",
        prompt="Oggi il meteo è soleggiato, con 24 gradi.",
        policy_revision=3,
    )
    state.ha_context = "- Private bedroom sensor: on"
    response = {
        "lines": [
            {"host": config.hosts[0].name, "text": "Fuori sembra proprio estate."},
            {"host": config.hosts[1].name, "text": "E noi litighiamo anche col sole."},
        ],
        "new_joke": None,
        "home_fact_id": "opaque-fact-1",
    }

    with patch(
        "mammamiradio.hosts.scriptwriter._generate_json_response",
        new_callable=AsyncMock,
        return_value=response,
    ) as generate:
        result, _ = await write_banter(
            state,
            config,
            prompt_fact=fact,
            use_directed_home_context=True,
        )

    assert len(result) == 2
    assert state.last_banter_home_fact == fact
    prompt = generate.await_args.kwargs["prompt"]
    assert "Oggi il meteo è soleggiato" in prompt
    assert "Private bedroom sensor" not in prompt
    assert "opaque-fact-1" in prompt


@pytest.mark.asyncio
async def test_context_off_drops_supplied_prompt_fact_from_prompt_contract_and_handoff(config, state):
    config.homeassistant.enabled = True
    config.homeassistant.context_enabled = False
    from mammamiradio.home.context_director import PromptFact

    fact = PromptFact(
        "opaque-fact-1", "weather.example_home", "ambient.temperature", "fingerprint", "Sole e 24 gradi.", 3
    )
    response = {
        "lines": [
            {"host": config.hosts[0].name, "text": "The studio stays with the music."},
            {"host": config.hosts[1].name, "text": "Always does."},
        ],
        "new_joke": None,
        "home_fact_id": None,
    }

    with patch(
        "mammamiradio.hosts.scriptwriter._generate_json_response",
        new_callable=AsyncMock,
        return_value=response,
    ) as generate:
        result, _ = await write_banter(state, config, prompt_fact=fact, use_directed_home_context=True)

    assert len(result) == 2
    # One call only: the contract must expect null, not force a repair round
    # for a cue the model never received.
    assert generate.await_count == 1
    prompt = generate.await_args.kwargs["prompt"]
    assert "AMBIENT CUE" not in prompt
    assert "Sole e 24 gradi." not in prompt
    assert "opaque-fact-1" not in prompt
    assert "Return home_fact_id as null." in prompt
    # The producer handoff must not attach home-fact metadata either.
    assert state.last_banter_home_fact is None


@pytest.mark.asyncio
async def test_write_banter_repairs_mismatched_home_fact_id_once(config, state):
    config.homeassistant.enabled = True
    config.homeassistant.context_enabled = True
    config.super_italian_mode = True
    from mammamiradio.home.context_director import PromptFact

    fact = PromptFact(
        "opaque-fact-1", "weather.example_home", "ambient.temperature", "fingerprint", "Sole e 24 gradi.", 3
    )
    invalid = {
        "lines": [{"host": config.hosts[0].name, "text": "È una bella giornata."}],
        "new_joke": None,
        "home_fact_id": "wrong",
    }
    repaired = {**invalid, "home_fact_id": "opaque-fact-1"}

    with patch(
        "mammamiradio.hosts.scriptwriter._generate_json_response",
        new_callable=AsyncMock,
        side_effect=[invalid, repaired],
    ) as generate:
        await write_banter(state, config, prompt_fact=fact, use_directed_home_context=True)

    assert generate.await_count == 2
    assert "REPAIR: The previous reply violated HOME FACT CONTRACT" in generate.await_args_list[1].kwargs["prompt"]
    assert state.last_banter_home_fact == fact


@pytest.mark.asyncio
async def test_write_banter_keeps_good_banter_when_home_fact_id_unrecoverable(config, state):
    """A model that refuses the id contract twice must NOT sink good banter to
    stock copy — the banter airs, just without an attached (tracked) home fact."""
    config.homeassistant.enabled = True
    config.homeassistant.context_enabled = True
    config.super_italian_mode = True
    from mammamiradio.home.context_director import HomeContextDirector, PromptFact

    fact = PromptFact(
        "opaque-fact-1", "weather.example_home", "ambient.temperature", "fingerprint", "Sole e 24 gradi.", 3
    )
    state.home_context_director = HomeContextDirector(bindings=SYNTHETIC_BINDINGS)
    invalid = {
        "lines": [{"host": config.hosts[0].name, "text": "È una bella giornata di sole."}],
        "new_joke": None,
        "home_fact_id": "wrong",
    }

    with patch(
        "mammamiradio.hosts.scriptwriter._generate_json_response",
        new_callable=AsyncMock,
        side_effect=[invalid, invalid],  # the model refuses the id on both attempts
    ) as generate:
        result, _ = await write_banter(state, config, prompt_fact=fact, use_directed_home_context=True)

    assert generate.await_count == 2
    # Good banter survived (not the stock fallback), but no fact is attached.
    assert len(result) == 1
    assert "bella giornata" in result[0][1]
    assert state.last_banter_home_fact is None
    counters = state.home_context_director.admin_status()["session_counters"]
    assert counters["fact_free_fallback"] == 1
    assert counters["repaired"] == 0


@pytest.mark.asyncio
async def test_write_banter_skips_thinking_blocks(config, state):
    """Thinking-capable models (Fable 5) prepend thinking blocks to resp.content.

    The old ``content[0].text`` raised AttributeError on them and silently sent
    every creative call to the OpenAI fallback (fallback_reason
    anthropic_AttributeError) even though Anthropic answered fine.
    """
    config.super_italian_mode = True
    host_name = config.hosts[0].name
    response_json = json.dumps(
        {
            "lines": [{"host": host_name, "text": "Ciao a tutti!"}],
            "new_joke": None,
        }
    )
    thinking_block = MagicMock(spec=["thinking", "type"])  # no .text attr, like ThinkingBlock
    text_block = MagicMock()
    text_block.text = response_json
    mock_response = MagicMock()
    mock_response.content = [thinking_block, text_block]
    mock_client = MagicMock()
    mock_client.messages = MagicMock()
    mock_client.messages.create = AsyncMock(return_value=mock_response)
    mock_cls = MagicMock(return_value=mock_client)

    with (
        patch("mammamiradio.hosts.scriptwriter._anthropic_client", None),
        patch("mammamiradio.hosts.scriptwriter.anthropic.AsyncAnthropic", mock_cls),
    ):
        result, _ = await write_banter(state, config)

    assert len(result) == 1
    assert result[0][1] == "Ciao a tutti!"


def test_anthropic_text_raises_index_error_on_no_text_blocks():
    """An empty content list (max_tokens cut) must keep raising IndexError so the
    truncation classification in the retry loop stays intact."""
    with pytest.raises(IndexError):
        scriptwriter_module._anthropic_text([])
    thinking_only = MagicMock(spec=["thinking", "type"])
    with pytest.raises(IndexError):
        scriptwriter_module._anthropic_text([thinking_only])
    with pytest.raises(IndexError):
        scriptwriter_module._anthropic_text(None)


def test_anthropic_text_joins_blocks_and_tolerates_shapes():
    """Mirror of _response_text in home/catalog.py (tests/home/test_catalog.py) so
    the two implementations can't silently drift: attribute-shaped and dict-shaped
    text blocks are joined with a newline; non-str .text blocks are skipped."""
    thinking = MagicMock(spec=["thinking", "type"])
    text_a = MagicMock()
    text_a.text = "ciao"
    text_none = MagicMock()
    text_none.text = None
    assert scriptwriter_module._anthropic_text([thinking, text_a, {"text": "mondo"}, text_none]) == "ciao\nmondo"


def test_banter_exchange_count_short_by_default_long_when_warranted():
    short = _banter_exchange_count(warranted=False)
    long = _banter_exchange_count(warranted=True)
    assert short != long
    # The default must stay the shorter count — guards against bumping the
    # everyday banter back to the long form (the "always 90 seconds" complaint).
    assert int(short.split("-")[1]) < int(long.split("-")[1])


def test_banter_commit_does_not_collapse_plain_memory_extraction():
    memory = MemoryExtractionCommit(script_lines=[{"host": "Marco", "text": "heard"}])

    commit = _banter_commit(None, None, memory_extraction=memory)

    assert commit is not None
    assert commit.memory_extraction is memory


def _banter_user_prompt(mock_cls) -> str:
    """Extract the user prompt sent to the mocked Anthropic client."""
    create = mock_cls.return_value.messages.create
    return create.call_args.kwargs["messages"][0]["content"]


@pytest.mark.asyncio
async def test_anthropic_creative_call_sends_configured_effort(config, state):
    """Balanced creative (Sonnet 5.5) must pass medium effort via extra_body."""
    config.super_italian_mode = True
    host_name = config.hosts[0].name
    response_json = json.dumps({"lines": [{"host": host_name, "text": "ciao"}], "new_joke": None})
    mock_cls = _mock_anthropic_response(response_json)

    with (
        patch("mammamiradio.hosts.scriptwriter._anthropic_client", None),
        patch("mammamiradio.hosts.scriptwriter.anthropic.AsyncAnthropic", mock_cls),
    ):
        await write_banter(state, config)

    create = mock_cls.return_value.messages.create
    kwargs = create.call_args.kwargs
    assert kwargs["model"] == "claude-sonnet-5-5"
    assert kwargs["extra_body"] == {"output_config": {"effort": "medium"}}


@pytest.mark.asyncio
async def test_anthropic_fast_path_omits_effort(config, state):
    """Transitions resolve to Haiku, which must never receive output_config."""
    config.super_italian_mode = True
    response_json = json.dumps({"text": "next up"})
    mock_cls = _mock_anthropic_response(response_json)

    with (
        patch("mammamiradio.hosts.scriptwriter._anthropic_client", None),
        patch("mammamiradio.hosts.scriptwriter.anthropic.AsyncAnthropic", mock_cls),
    ):
        await write_transition(state, config, next_segment="banter", song_cues=[])

    create = mock_cls.return_value.messages.create
    kwargs = create.call_args.kwargs
    assert kwargs["model"] == "claude-haiku-4-5-20251001"
    assert "extra_body" not in kwargs


@pytest.mark.asyncio
async def test_anthropic_fast_override_matching_creative_model_omits_effort(config, state):
    """A fast override must not inherit effort from an equal creative model ID."""
    config.super_italian_mode = True
    config.models.catalog["anthropic"]["__env_fast"] = "claude-sonnet-5-5"
    for profile in config.models.profiles.values():
        profile.setdefault("anthropic", {})["fast"] = "__env_fast"
    response_json = json.dumps({"text": "next up"})
    mock_cls = _mock_anthropic_response(response_json)

    with (
        patch("mammamiradio.hosts.scriptwriter._anthropic_client", None),
        patch("mammamiradio.hosts.scriptwriter.anthropic.AsyncAnthropic", mock_cls),
    ):
        await write_transition(state, config, next_segment="banter", song_cues=[])

    create = mock_cls.return_value.messages.create
    kwargs = create.call_args.kwargs
    assert kwargs["model"] == "claude-sonnet-5-5"
    assert "extra_body" not in kwargs


def _no_deferred_mutations(commit) -> bool:
    """True when commit is None or only carries exchange-shape observability."""
    if commit is None:
        return True
    if not isinstance(commit, scriptwriter_module.BanterCommit):
        return False
    return (
        commit.listener_request is None
        and commit.heading_announcement is None
        and commit.release_beat is None
        and commit.guest_host_cooldown is None
        and commit.memory_extraction is None
        and commit.companionship is None
        and commit.persona_milestone is None
        and commit.pending_joke is None
    )


class _GuestGateReleaseCampaign:
    def begin_attempt(self):
        return ReleaseBeatOffer(
            beat_id="edge-hans-test",
            attempt_id="attempt-1",
            prompt_payload={"id": "edge-hans-test", "facts": ["Hans gate regression"], "forbidden_terms": []},
        )

    def mark_generation_result(self, *, attempt_id, release_beat_used, queue_id=""):
        pass

    def abandon_attempt(self, *, attempt_id):
        pass


@pytest.mark.asyncio
async def test_write_banter_closed_guest_gate_prompt_and_parser_drop(config, state):
    config.super_italian_mode = True
    regulars = _regular_hosts(config)
    response_json = json.dumps(
        {
            "lines": [
                {"host": _LOCAL_BALLOON_GUEST_HOST, "text": "Servus, sono entrato."},
                {"host": regulars[0].name, "text": "No, restiamo noi."},
                {"host": regulars[1].name, "text": "Esatto, resta fuori."},
            ],
            "new_joke": None,
        }
    )
    mock_cls = _mock_anthropic_response(response_json)

    with (
        patch("mammamiradio.hosts.scriptwriter._anthropic_client", None),
        patch("mammamiradio.hosts.scriptwriter.anthropic.AsyncAnthropic", mock_cls),
        patch("mammamiradio.hosts.scriptwriter.random.random", return_value=0.99),
    ):
        result, commit = await write_banter(state, config)

    prompt = _banter_user_prompt(mock_cls)
    assert "GUEST HOST GATE" in prompt
    assert "This break is CLOSED to Hans Günther" in prompt
    assert 'Do not return any line tagged "Hans Günther"' in prompt
    assert [(host.name, text) for host, text in result] == [
        (regulars[0].name, "No, restiamo noi."),
        (regulars[1].name, "Esatto, resta fuori."),
    ]
    assert _no_deferred_mutations(commit)


@pytest.mark.asyncio
async def test_write_banter_closed_guest_gate_treats_short_hans_tag_as_guest_attempt(config, state):
    config.super_italian_mode = True
    regulars = _regular_hosts(config)
    response_json = json.dumps(
        {
            "lines": [
                {"host": "Hans", "text": "Short tag should not become a regular host line."},
                {"host": regulars[0].name, "text": "No, restiamo noi."},
                {"host": regulars[1].name, "text": "Senza travestimenti."},
            ],
            "new_joke": None,
        }
    )
    mock_cls = _mock_anthropic_response(response_json)

    with (
        patch("mammamiradio.hosts.scriptwriter._anthropic_client", None),
        patch("mammamiradio.hosts.scriptwriter.anthropic.AsyncAnthropic", mock_cls),
        patch("mammamiradio.hosts.scriptwriter.random.random", return_value=0.99),
    ):
        result, commit = await write_banter(state, config)

    assert [(host.name, text) for host, text in result] == [
        (regulars[0].name, "No, restiamo noi."),
        (regulars[1].name, "Senza travestimenti."),
    ]
    assert _no_deferred_mutations(commit)


@pytest.mark.asyncio
async def test_write_banter_open_guest_gate_accepts_one_hans_line_and_arms_cooldown(config, state):
    config.super_italian_mode = True
    regulars = _regular_hosts(config)
    response_json = json.dumps(
        {
            "lines": [
                {"host": regulars[0].name, "text": "Restiamo in onda."},
                {"host": _LOCAL_BALLOON_GUEST_HOST, "text": "Passt scho, ragazzi."},
                {"host": regulars[1].name, "text": "E torniamo subito noi."},
            ],
            "new_joke": None,
        }
    )
    mock_cls = _mock_anthropic_response(response_json)

    with (
        patch("mammamiradio.hosts.scriptwriter._anthropic_client", None),
        patch("mammamiradio.hosts.scriptwriter.anthropic.AsyncAnthropic", mock_cls),
        patch("mammamiradio.hosts.scriptwriter.random.random", return_value=0.0),
    ):
        result, commit = await write_banter(state, config)

    prompt = _banter_user_prompt(mock_cls)
    assert "GUEST HOST CAMEO" in prompt
    assert 'at most one short interruption, tagged exactly as "Hans Günther"' in prompt
    assert [host.name for host, _ in result] == [regulars[0].name, _LOCAL_BALLOON_GUEST_HOST, regulars[1].name]
    assert state.guest_host_banter_cooldown_remaining == 0
    assert commit is not None
    commit.apply(state, config, queue_id="banter-test")
    assert state.guest_host_banter_cooldown_remaining == 1


@pytest.mark.asyncio
async def test_write_banter_cooldown_closes_next_eligible_break_and_decrements_on_commit(config, state):
    config.super_italian_mode = True
    state.guest_host_banter_cooldown_remaining = 1
    regulars = _regular_hosts(config)
    response_json = json.dumps(
        {
            "lines": [
                {"host": _LOCAL_BALLOON_GUEST_HOST, "text": "Ancora io."},
                {"host": regulars[0].name, "text": "No, pausa chiusa."},
                {"host": regulars[1].name, "text": "Un giro di respiro."},
            ],
            "new_joke": None,
        }
    )
    mock_cls = _mock_anthropic_response(response_json)

    with (
        patch("mammamiradio.hosts.scriptwriter._anthropic_client", None),
        patch("mammamiradio.hosts.scriptwriter.anthropic.AsyncAnthropic", mock_cls),
        patch("mammamiradio.hosts.scriptwriter.random.random", return_value=0.0),
    ):
        result, commit = await write_banter(state, config)

    assert "GUEST HOST GATE" in _banter_user_prompt(mock_cls)
    assert [(host.name, text) for host, text in result] == [
        (regulars[0].name, "No, pausa chiusa."),
        (regulars[1].name, "Un giro di respiro."),
    ]
    assert state.guest_host_banter_cooldown_remaining == 1
    assert commit is not None
    commit.apply(state, config, queue_id="banter-test")
    assert state.guest_host_banter_cooldown_remaining == 0


@pytest.mark.asyncio
async def test_write_banter_open_guest_gate_caps_multiple_hans_lines(config, state):
    config.super_italian_mode = True
    regulars = _regular_hosts(config)
    response_json = json.dumps(
        {
            "lines": [
                {"host": regulars[0].name, "text": "Prima noi."},
                {"host": _LOCAL_BALLOON_GUEST_HOST, "text": "Des is ned normale."},
                {"host": _LOCAL_BALLOON_GUEST_HOST, "text": "Troppa presenza."},
                {"host": regulars[1].name, "text": "E chiudiamo noi."},
            ],
            "new_joke": None,
        }
    )
    mock_cls = _mock_anthropic_response(response_json)

    with (
        patch("mammamiradio.hosts.scriptwriter._anthropic_client", None),
        patch("mammamiradio.hosts.scriptwriter.anthropic.AsyncAnthropic", mock_cls),
        patch("mammamiradio.hosts.scriptwriter.random.random", return_value=0.0),
    ):
        result, commit = await write_banter(state, config)

    assert [host.name for host, _ in result].count(_LOCAL_BALLOON_GUEST_HOST) == 1
    assert [text for _, text in result] == ["Prima noi.", "Des is ned normale.", "E chiudiamo noi."]
    assert commit is not None
    commit.apply(state, config, queue_id="banter-test")
    assert state.guest_host_banter_cooldown_remaining == 1


@pytest.mark.asyncio
async def test_write_banter_guest_cooldown_not_armed_when_hans_deduped_out(config, state):
    config.super_italian_mode = True
    regulars = _regular_hosts(config)
    response_json = json.dumps(
        {
            "lines": [
                {"host": regulars[0].name, "text": "Stessa battuta."},
                {"host": _LOCAL_BALLOON_GUEST_HOST, "text": "Stessa battuta."},
                {"host": regulars[1].name, "text": "E andiamo avanti."},
            ],
            "new_joke": None,
        }
    )
    mock_cls = _mock_anthropic_response(response_json)

    with (
        patch("mammamiradio.hosts.scriptwriter._anthropic_client", None),
        patch("mammamiradio.hosts.scriptwriter.anthropic.AsyncAnthropic", mock_cls),
        patch("mammamiradio.hosts.scriptwriter.random.random", return_value=0.0),
    ):
        result, commit = await write_banter(state, config)

    assert [(host.name, text) for host, text in result] == [
        (regulars[0].name, "Stessa battuta."),
        (regulars[1].name, "E andiamo avanti."),
    ]
    assert _no_deferred_mutations(commit)
    assert state.guest_host_banter_cooldown_remaining == 0


@pytest.mark.asyncio
async def test_write_banter_guest_gate_handles_case_insensitive_hans_tags(config, state):
    config.super_italian_mode = True
    regulars = _regular_hosts(config)
    response_json = json.dumps(
        {
            "lines": [
                {"host": " hans günther ", "text": "Lowercase should still be gated."},
                {"host": regulars[0].name, "text": "Solo i regolari."},
                {"host": regulars[1].name, "text": "Come previsto."},
            ],
            "new_joke": None,
        }
    )
    mock_cls = _mock_anthropic_response(response_json)

    with (
        patch("mammamiradio.hosts.scriptwriter._anthropic_client", None),
        patch("mammamiradio.hosts.scriptwriter.anthropic.AsyncAnthropic", mock_cls),
        patch("mammamiradio.hosts.scriptwriter.random.random", return_value=0.99),
    ):
        result, _ = await write_banter(state, config)

    assert [(host.name, text) for host, text in result] == [
        (regulars[0].name, "Solo i regolari."),
        (regulars[1].name, "Come previsto."),
    ]


@pytest.mark.asyncio
async def test_write_banter_open_guest_gate_accepts_case_insensitive_hans_tag(config, state):
    config.super_italian_mode = True
    regulars = _regular_hosts(config)
    response_json = json.dumps(
        {
            "lines": [
                {"host": regulars[0].name, "text": "Prima teniamo il banco."},
                {"host": "Hans Günther:", "text": "Colon tag accepted when gate opens."},
                {"host": regulars[1].name, "text": "Poi rientriamo noi."},
            ],
            "new_joke": None,
        }
    )
    mock_cls = _mock_anthropic_response(response_json)

    with (
        patch("mammamiradio.hosts.scriptwriter._anthropic_client", None),
        patch("mammamiradio.hosts.scriptwriter.anthropic.AsyncAnthropic", mock_cls),
        patch("mammamiradio.hosts.scriptwriter.random.random", return_value=0.0),
    ):
        result, _ = await write_banter(state, config)

    assert [host.name for host, _ in result] == [regulars[0].name, _LOCAL_BALLOON_GUEST_HOST, regulars[1].name]


async def _call_openai_script(config, state):
    return await scriptwriter_module._generate_json_response(
        prompt="p", config=config, state=state, model=None, max_tokens=100, caller="banter"
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "lines",
    [
        [
            {"host": _LOCAL_BALLOON_GUEST_HOST, "text": "We open, amici."},
            {"host": "Marco", "text": "Too soon, stay with us."},
            {"host": "Giulia", "text": "Let's redo it."},
        ],
        [
            {"host": "Marco", "text": "First we talk, amici."},
            {"host": "Giulia", "text": "And then we stop."},
            {"host": _LOCAL_BALLOON_GUEST_HOST, "text": "I close now."},
        ],
    ],
)
async def test_write_banter_open_guest_gate_requires_regular_hosts_around_hans(config, state, lines):
    response_json = json.dumps({"lines": lines, "new_joke": None})
    mock_cls = _mock_anthropic_response(response_json)

    with (
        patch("mammamiradio.hosts.scriptwriter.random.choice", side_effect=lambda seq: seq[0]),
        patch("mammamiradio.hosts.scriptwriter._anthropic_client", None),
        patch("mammamiradio.hosts.scriptwriter.anthropic.AsyncAnthropic", mock_cls),
        patch("mammamiradio.hosts.scriptwriter.random.random", return_value=0.0),
    ):
        result, commit = await write_banter(state, config)

    assert [text for _, text in result] == ["Anyway. Not bad.", "No, wait—", "Music. Now. Trust the process."]
    assert all(host.name != _LOCAL_BALLOON_GUEST_HOST for host, _ in result)
    assert commit is None


@pytest.mark.asyncio
async def test_write_banter_hans_only_response_falls_back_to_regular_hosts(config, state):
    response_json = json.dumps(
        {
            "lines": [
                {"host": _LOCAL_BALLOON_GUEST_HOST, "text": "Solo Hans uno."},
                {"host": _LOCAL_BALLOON_GUEST_HOST, "text": "Solo Hans due."},
            ],
            "new_joke": None,
        }
    )
    mock_cls = _mock_anthropic_response(response_json)

    with (
        patch("mammamiradio.hosts.scriptwriter.random.choice", side_effect=lambda seq: seq[0]),
        patch("mammamiradio.hosts.scriptwriter._anthropic_client", None),
        patch("mammamiradio.hosts.scriptwriter.anthropic.AsyncAnthropic", mock_cls),
        patch("mammamiradio.hosts.scriptwriter.random.random", return_value=0.0),
    ):
        result, commit = await write_banter(state, config)

    assert len(result) >= 2
    assert all(host in _regular_hosts(config) for host, _ in result)
    assert all(host.name != _LOCAL_BALLOON_GUEST_HOST for host, _ in result)
    assert commit is None


@pytest.mark.asyncio
async def test_write_banter_guest_gate_drop_to_single_line_uses_full_fallback(config, state):
    regular_host = _regular_hosts(config)[0]
    response_json = json.dumps(
        {
            "lines": [
                {"host": _LOCAL_BALLOON_GUEST_HOST, "text": "Solo un blitz."},
                {"host": regular_host.name, "text": "Resta una riga sola."},
            ],
            "new_joke": None,
        }
    )
    mock_cls = _mock_anthropic_response(response_json)

    with (
        patch("mammamiradio.hosts.scriptwriter.random.choice", side_effect=lambda seq: seq[0]),
        patch("mammamiradio.hosts.scriptwriter._anthropic_client", None),
        patch("mammamiradio.hosts.scriptwriter.anthropic.AsyncAnthropic", mock_cls),
        patch("mammamiradio.hosts.scriptwriter.random.random", return_value=0.99),
    ):
        result, commit = await write_banter(state, config)

    assert [text for _, text in result] == ["Anyway. Not bad.", "No, wait—", "Music. Now. Trust the process."]
    assert all(host.name != _LOCAL_BALLOON_GUEST_HOST for host, _ in result)
    assert commit is None


@pytest.mark.asyncio
async def test_write_banter_guest_gate_post_dedup_single_line_uses_full_fallback(config, state):
    regulars = _regular_hosts(config)
    response_json = json.dumps(
        {
            "lines": [
                {"host": _LOCAL_BALLOON_GUEST_HOST, "text": "Solo un blitz."},
                {"host": regulars[0].name, "text": "Restiamo noi."},
                {"host": regulars[1].name, "text": "Restiamo noi."},
            ],
            "new_joke": None,
        }
    )
    mock_cls = _mock_anthropic_response(response_json)

    with (
        patch("mammamiradio.hosts.scriptwriter.random.choice", side_effect=lambda seq: seq[0]),
        patch("mammamiradio.hosts.scriptwriter._anthropic_client", None),
        patch("mammamiradio.hosts.scriptwriter.anthropic.AsyncAnthropic", mock_cls),
        patch("mammamiradio.hosts.scriptwriter.random.random", return_value=0.99),
    ):
        result, commit = await write_banter(state, config)

    assert [text for _, text in result] == ["Anyway. Not bad.", "No, wait—", "Music. Now. Trust the process."]
    assert all(host.name != _LOCAL_BALLOON_GUEST_HOST for host, _ in result)
    assert commit is None


@pytest.mark.asyncio
async def test_write_banter_guest_gate_fallback_uses_normal_mode_language(config, state):
    """Normal Mode with an Italian station falls back to English copy, not Super Italian stock lines."""

    config.station.language = "it"
    response_json = json.dumps(
        {
            "lines": [
                {"host": _LOCAL_BALLOON_GUEST_HOST, "text": "Solo Hans uno."},
                {"host": _LOCAL_BALLOON_GUEST_HOST, "text": "Solo Hans due."},
            ],
            "new_joke": None,
        }
    )
    mock_cls = _mock_anthropic_response(response_json)

    config.super_italian_mode = False
    with (
        patch("mammamiradio.hosts.scriptwriter.random.choice", side_effect=lambda seq: seq[0]),
        patch("mammamiradio.hosts.scriptwriter._anthropic_client", None),
        patch("mammamiradio.hosts.scriptwriter.anthropic.AsyncAnthropic", mock_cls),
        patch("mammamiradio.hosts.scriptwriter.random.random", return_value=0.0),
    ):
        normal_result, normal_commit = await write_banter(state, config)

    config.super_italian_mode = True
    with (
        patch("mammamiradio.hosts.scriptwriter._anthropic_client", None),
        patch("mammamiradio.hosts.scriptwriter.anthropic.AsyncAnthropic", mock_cls),
        patch("mammamiradio.hosts.scriptwriter.random.random", return_value=0.0),
        patch("mammamiradio.hosts.scriptwriter.random.choice", side_effect=lambda seq: seq[0]),
    ):
        italian_result, italian_commit = await write_banter(state, config)

    normal_texts = [text for _, text in normal_result]
    italian_texts = [text for _, text in italian_result]
    assert normal_texts == ["Anyway. Not bad.", "No, wait—", "Music. Now. Trust the process."]
    assert italian_texts == ["Comunque, mica male questa.", "No, dai. Dai, aspetta—", "Musica. Adesso. Fidiamoci."]
    assert normal_texts != italian_texts
    assert normal_commit is None
    assert italian_commit is None


@pytest.mark.asyncio
async def test_write_banter_normal_mode_retries_all_italian_response(config, state):
    config.super_italian_mode = False
    regulars = _regular_hosts(config)
    italian_response = {
        "lines": [
            {
                "host": regulars[0].name,
                "text": "Questa canzone finisce benissimo e adesso restiamo tutti qui in studio con calma.",
            },
            {
                "host": regulars[1].name,
                "text": "Si, la casa respira piano e la musica continua senza nessuna fretta.",
            },
        ],
        "new_joke": {"text": "rejected all-Italian room bit", "punch": 5},
    }
    english_response = {
        "lines": [
            {
                "host": regulars[0].name,
                "text": "That outro had teeth, mamma mia, and now we keep the room moving.",
            },
            {
                "host": regulars[1].name,
                "text": "Exactly. A little Italian sparkle, amici, but the facts stay in English, grazie.",
            },
        ],
        "new_joke": None,
    }

    with (
        patch(
            "mammamiradio.hosts.scriptwriter._generate_json_response",
            new_callable=AsyncMock,
            side_effect=[italian_response, english_response],
        ) as mock_generate,
        patch("mammamiradio.hosts.scriptwriter.random.random", return_value=0.99),
    ):
        result, commit = await write_banter(state, config)

    assert [text for _, text in result] == [
        "That outro had teeth, mamma mia, and now we keep the room moving.",
        "Exactly. A little Italian sparkle, amici, but the facts stay in English, grazie.",
    ]
    assert _no_deferred_mutations(commit)
    assert mock_generate.await_count == 2
    assert "NORMAL MODE LANGUAGE REPAIR" in mock_generate.await_args_list[1].kwargs["prompt"]
    assert list(state.running_jokes) == []
    assert state.pending_verbal_gag is None


@pytest.mark.asyncio
async def test_write_banter_normal_mode_keeps_all_lines_when_repair_is_english_heavy(config, state):
    """An English-heavy repair is returned in full instead of collapsing to stock."""
    config.super_italian_mode = False
    regulars = _regular_hosts(config)
    italian_response = {
        "lines": [
            {
                "host": regulars[0].name,
                "text": "Questa canzone finisce benissimo e adesso restiamo tutti qui in studio con calma.",
            },
            {
                "host": regulars[1].name,
                "text": "Si, la casa respira piano e la musica continua senza nessuna fretta.",
            },
        ],
        "new_joke": None,
    }
    repaired_texts = [
        "The music is back, and we are here for the next song.",
        "That is exactly right; the room is ready and the show keeps moving.",
        "We have more music for you, and this track is very good.",
        "Stay here with us because the next song is ready now.",
        "Anyway, we are back on the radio and the music is still up.",
        "Ciao amici, grazie; the show is here and we keep listening.",
    ]
    # Only the two-sided-band precondition is load-bearing here; pinning exact
    # marker-bank hit counts would red-fail this floor test on unrelated
    # vocabulary edits.  ``is_short`` guards the branch: a bank change that drops
    # classified tokens below the short-copy limit would otherwise reroute this
    # test through the short-copy rule and pass while testing nothing.
    repaired_language = assess_language(repaired_texts)
    assert repaired_language.is_short is False
    assert repaired_language.italian_tokens > 0
    assert repaired_language.english_share > NORMAL_MODE_ENGLISH_MAX
    english_heavy_repair = {
        "lines": [
            {"host": regulars[index % len(regulars)].name, "text": text} for index, text in enumerate(repaired_texts)
        ],
        "new_joke": None,
    }

    with (
        patch(
            "mammamiradio.hosts.scriptwriter._generate_json_response",
            new_callable=AsyncMock,
            side_effect=[italian_response, english_heavy_repair],
        ) as mock_generate,
        patch("mammamiradio.hosts.scriptwriter.random.random", return_value=0.99),
    ):
        result, commit = await write_banter(state, config)

    assert len(result) == 6
    assert [line.text for line in result] == repaired_texts
    assert _no_deferred_mutations(commit)
    assert mock_generate.await_count == 2
    assert "NORMAL MODE LANGUAGE REPAIR" in mock_generate.await_args_list[1].kwargs["prompt"]


@pytest.mark.asyncio
async def test_write_banter_normal_mode_accepts_english_heavy_first_response(config, state):
    """English-heavy copy airs on the first attempt: no wasted repair round-trip."""
    config.super_italian_mode = False
    regulars = _regular_hosts(config)
    texts = [
        "The music is back, and we are here for the next song.",
        "That is exactly right; the room is ready and the show keeps moving.",
        "Ciao amici, grazie; the show is here and we keep listening.",
    ]
    language = assess_language(texts)
    assert language.is_short is False
    assert language.english_share > NORMAL_MODE_ENGLISH_MAX
    response = {
        "lines": [{"host": regulars[index % len(regulars)].name, "text": text} for index, text in enumerate(texts)],
        "new_joke": None,
    }

    with (
        patch(
            "mammamiradio.hosts.scriptwriter._generate_json_response",
            new_callable=AsyncMock,
            return_value=response,
        ) as mock_generate,
        patch("mammamiradio.hosts.scriptwriter.random.random", return_value=0.99),
    ):
        result, commit = await write_banter(state, config)

    assert [line.text for line in result] == texts
    assert _no_deferred_mutations(commit)
    assert mock_generate.await_count == 1


def test_normal_mode_repair_prompt_still_asks_for_the_target_band(config):
    """The guard stopped policing the ceiling; the prompt must not stop asking.

    Nothing in code rejects English-only copy any more, so these strings are the
    only thing keeping Italian in a Normal Mode break.  Pin them to the policy
    constants so the numbers the host is told cannot drift from the band the
    ledger reports against.
    """
    band = f"{round(NORMAL_MODE_ENGLISH_MIN * 100)}–{round(NORMAL_MODE_ENGLISH_MAX * 100)}%"
    target = f"{round(NORMAL_MODE_ENGLISH_TARGET * 100)}%"

    assert band in _NORMAL_MODE_LANGUAGE_REPAIR
    assert band in language_mode_rule(False, "en")
    assert target in _NORMAL_MODE_LANGUAGE_REPAIR
    assert target in language_mode_rule(False, "en")
    assert "Do not answer by dropping\nItalian altogether" in _NORMAL_MODE_LANGUAGE_REPAIR


def test_assess_spoken_texts_separates_acceptance_from_the_preferred_band(config):
    """English-only copy is accepted, and the ledger still records the drift.

    ``accepted`` is now true for both a healthy 75/25 exchange and an all-English
    one, so ``within_preferred_band`` is what keeps an English-only station
    visible to the same provenance analysis that surfaced the original bug.
    """
    config.super_italian_mode = False
    on_target = assess_spoken_texts(["The music is back and we stay with the song, ciao amici grazie"], config)
    english_only = assess_spoken_texts(["The music is back and we stay with the song tonight"], config)

    assert on_target["target_english_share"] == NORMAL_MODE_ENGLISH_TARGET
    assert (on_target["accepted"], on_target["within_preferred_band"]) == (True, True)

    assert english_only["english_share"] == 1.0
    assert english_only["italian_tokens"] == 0
    assert english_only["accepted"] is True
    assert english_only["decision"] == "accepted"
    assert english_only["within_preferred_band"] is False


def test_normal_mode_language_guard_ignores_ambiguous_short_markers(config):
    config.super_italian_mode = False

    assert (
        scriptwriter_module._normal_mode_language_ok(
            [
                "Siamo a casa con la musica in onda e ora questa canzone va avanti senza fretta per tutti.",
            ],
            config,
        )
        is False
    )


@pytest.mark.asyncio
async def test_write_banter_normal_mode_falls_back_after_all_italian_repair(config, state):
    config.super_italian_mode = False
    regulars = _regular_hosts(config)
    italian_response = {
        "lines": [
            {
                "host": regulars[0].name,
                "text": "Questa canzone finisce benissimo e adesso restiamo tutti qui in studio con calma.",
            },
            {
                "host": regulars[1].name,
                "text": "Si, la casa respira piano e la musica continua senza nessuna fretta.",
            },
        ],
        "new_joke": None,
    }

    with (
        patch(
            "mammamiradio.hosts.scriptwriter._generate_json_response",
            new_callable=AsyncMock,
            side_effect=[italian_response, italian_response],
        ) as mock_generate,
        patch("mammamiradio.hosts.scriptwriter.random.random", return_value=0.99),
        patch("mammamiradio.hosts.scriptwriter.random.choice", side_effect=lambda seq: seq[0]),
    ):
        result, commit = await write_banter(state, config)

    assert [text for _, text in result] == ["Anyway. Not bad.", "No, wait—", "Music. Now. Trust the process."]
    assert commit is None
    assert mock_generate.await_count == 2

    assert (state.language_guard_rejections, state.language_guard_failures) == (1, 1)


@pytest.mark.asyncio
async def test_write_banter_normal_mode_rechecks_after_guest_gate_drops_english_line(config, state):
    config.super_italian_mode = False
    regulars = _regular_hosts(config)
    raw_response = {
        "lines": [
            {
                "host": _LOCAL_BALLOON_GUEST_HOST,
                "text": (
                    "This is the English radio update. The music is here, and we are listening to the next "
                    "track. Stay with us, because the show is still moving, and the room is ready for more "
                    "music. We have a little story for you, and then we go back to the song. Anyway, keep "
                    "listening, amici. The next song is here, and we are ready to hear it now, with the show "
                    "still on."
                ),
            },
            {
                "host": regulars[0].name,
                "text": "Questa canzone finisce benissimo e adesso restiamo tutti qui in studio con calma.",
            },
            {
                "host": regulars[1].name,
                "text": "Si, la casa respira piano e la musica continua senza nessuna fretta.",
            },
        ],
        "new_joke": None,
    }

    with (
        patch(
            "mammamiradio.hosts.scriptwriter._generate_json_response",
            new_callable=AsyncMock,
            return_value=raw_response,
        ) as mock_generate,
        patch("mammamiradio.hosts.scriptwriter.random.random", return_value=0.99),
        patch("mammamiradio.hosts.scriptwriter.random.choice", side_effect=lambda seq: seq[0]),
    ):
        result, commit = await write_banter(state, config)

    assert [text for _, text in result] == ["Anyway. Not bad.", "No, wait—", "Music. Now. Trust the process."]
    assert commit is None
    assert mock_generate.await_count == 1

    assert (state.language_guard_rejections, state.language_guard_failures) == (0, 1)


@pytest.mark.asyncio
async def test_write_banter_super_italian_accepts_all_italian_response(config, state):
    config.super_italian_mode = True
    regulars = _regular_hosts(config)
    italian_response = {
        "lines": [
            {
                "host": regulars[0].name,
                "text": "Questa canzone finisce benissimo e adesso restiamo tutti qui in studio con calma.",
            },
            {
                "host": regulars[1].name,
                "text": "Si, la casa respira piano e la musica continua senza nessuna fretta.",
            },
        ],
        "new_joke": None,
    }

    with (
        patch(
            "mammamiradio.hosts.scriptwriter._generate_json_response",
            new_callable=AsyncMock,
            return_value=italian_response,
        ) as mock_generate,
        patch("mammamiradio.hosts.scriptwriter.random.random", return_value=0.99),
    ):
        result, commit = await write_banter(state, config)

    assert [text for _, text in result] == [
        "Questa canzone finisce benissimo e adesso restiamo tutti qui in studio con calma.",
        "Si, la casa respira piano e la musica continua senza nessuna fretta.",
    ]
    assert _no_deferred_mutations(commit)
    assert mock_generate.await_count == 1


@pytest.mark.asyncio
async def test_write_news_flash_normal_mode_retries_all_italian_response(config, state):
    config.super_italian_mode = False
    italian_response = {
        "text": "Questa notizia arriva adesso e la casa respira piano mentre la musica continua senza fretta.",
        "intro_jingle": "notizie flash",
    }
    english_response = {
        "text": "This bulletin lands cleanly, mamma mia, and then the music keeps moving.",
        "intro_jingle": "notizie flash",
    }

    with patch(
        "mammamiradio.hosts.scriptwriter._generate_json_response",
        new_callable=AsyncMock,
        side_effect=[italian_response, english_response],
    ) as mock_generate:
        _host, text, category = await write_news_flash(state, config, category="breaking")

    assert text == "This bulletin lands cleanly, mamma mia, and then the music keeps moving."
    assert category == "breaking"
    assert mock_generate.await_count == 2
    assert "NORMAL MODE LANGUAGE REPAIR" in mock_generate.await_args_list[1].kwargs["prompt"]


@pytest.mark.asyncio
async def test_write_news_flash_normal_mode_fallback_after_all_italian_repair_is_english(config, state):
    config.super_italian_mode = False
    italian_response = {
        "text": "Questa notizia arriva adesso e la casa respira piano mentre la musica continua senza fretta.",
        "intro_jingle": "notizie flash",
    }

    with patch(
        "mammamiradio.hosts.scriptwriter._generate_json_response",
        new_callable=AsyncMock,
        side_effect=[italian_response, italian_response],
    ):
        _host, text, category = await write_news_flash(state, config, category="breaking")

    assert text in scriptwriter_module._NEWS_FLASH_STOCK["en"]
    assert "notizia" not in text.lower()
    assert category == "breaking"

    assert (state.language_guard_rejections, state.language_guard_failures) == (1, 1)


@pytest.mark.asyncio
async def test_write_news_flash_does_not_retire_callback_when_final_language_guard_falls_back(config, state):
    config.super_italian_mode = False
    response = {
        "text": "This bulletin is ready, amici.",
        "intro_jingle": "notizie flash",
        "callback_used": True,
    }

    # The generation guard accepts the provider response, but final
    # post-processing rejects it. The fallback did not speak the callback, so
    # the pending ledger offer must remain unretired.
    with (
        patch(
            "mammamiradio.hosts.scriptwriter._generate_json_response",
            new_callable=AsyncMock,
            return_value=response,
        ),
        patch(
            "mammamiradio.hosts.scriptwriter._normal_mode_language_ok",
            side_effect=[True, False],
        ),
    ):
        _host, text, _category = await write_news_flash(state, config, category="breaking", callback_gag="callback")

    assert text in scriptwriter_module._NEWS_FLASH_STOCK["en"]
    assert state.pending_callback_landed is False

    assert (state.language_guard_rejections, state.language_guard_failures) == (0, 1)


@pytest.mark.asyncio
async def test_write_transition_normal_mode_retries_all_italian_response(config, state):
    config.super_italian_mode = False
    state.played_tracks = [Track(title="Volare", artist="Domenico Modugno", duration_ms=180000, spotify_id="v1")]
    italian_response = {"text": "Questa canzone finisce benissimo e adesso restiamo tutti qui in studio con calma."}
    english_response = {"text": "That landing was clean, mamma mia, and now we keep moving."}

    with (
        patch(
            "mammamiradio.hosts.scriptwriter._generate_json_response",
            new_callable=AsyncMock,
            side_effect=[italian_response, english_response],
        ) as mock_generate,
        patch("mammamiradio.hosts.scriptwriter.random.random", return_value=0.99),
    ):
        _host, text, _ = await write_transition(state, config, song_cues=[])

    assert text == "That landing was clean, mamma mia, and now we keep moving."
    assert mock_generate.await_count == 2
    assert "NORMAL MODE LANGUAGE REPAIR" in mock_generate.await_args_list[1].kwargs["prompt"]


@pytest.mark.asyncio
async def test_write_transition_normal_mode_fallback_after_all_italian_repair_is_english(config, state):
    config.super_italian_mode = False
    state.played_tracks = [Track(title="Volare", artist="Domenico Modugno", duration_ms=180000, spotify_id="v1")]
    italian_response = {"text": "Questa canzone finisce benissimo e adesso restiamo tutti qui in studio con calma."}

    with (
        patch(
            "mammamiradio.hosts.scriptwriter._generate_json_response",
            new_callable=AsyncMock,
            side_effect=[italian_response, italian_response],
        ),
        patch("mammamiradio.hosts.scriptwriter.random.random", return_value=0.99),
    ):
        _host, text, played_track_ref = await write_transition(state, config, next_segment="ad", song_cues=[])

    assert text == "Stay close, amici — a quick word from our sponsors."
    assert played_track_ref is None

    assert (state.language_guard_rejections, state.language_guard_failures) == (1, 1)


@pytest.mark.asyncio
async def test_write_ad_normal_mode_retries_all_italian_voice_parts(config, state):
    config.super_italian_mode = False
    brand = AdBrand(name="TestBrand", tagline="Il meglio del meglio", category="food")
    voices = {"default": AdVoice(name="Voce Uno", voice="it-IT-IsabellaNeural", style="enthusiastic")}
    italian_response = {
        "parts": [
            {
                "type": "voice",
                "text": "Questa offerta arriva adesso e la casa respira piano mentre tutti restano qui.",
            }
        ],
        "summary": "Rejected all-Italian ad",
    }
    english_response = {
        "parts": [
            {
                "type": "voice",
                "text": "This offer lands fast, mamma mia, and then the room keeps smiling.",
            }
        ],
        "summary": "English-led ad",
    }

    with patch(
        "mammamiradio.hosts.scriptwriter._generate_json_response",
        new_callable=AsyncMock,
        side_effect=[italian_response, english_response],
    ) as mock_generate:
        result = await write_ad(brand, voices, state, config)

    voice_lines = [part.text for part in result.parts if part.type == "voice"]
    assert "This offer lands fast, mamma mia, and then the room keeps smiling." in voice_lines
    assert result.summary == "English-led ad"
    assert mock_generate.await_count == 2
    assert [call.kwargs["max_tokens"] for call in mock_generate.await_args_list] == [1100, 1100]
    assert "NORMAL MODE LANGUAGE REPAIR" in mock_generate.await_args_list[1].kwargs["prompt"]


@pytest.mark.asyncio
async def test_write_ad_normal_mode_fallback_after_all_italian_repair_is_english(config, state):
    config.super_italian_mode = False
    brand = AdBrand(name="FallbackBrand", tagline="Sempre il top", category="tech")
    voices = {"default": AdVoice(name="Voce Due", voice="it-IT-DiegoNeural", style="calm")}
    italian_response = {
        "parts": [
            {
                "type": "voice",
                "text": "Questa offerta arriva adesso e la casa respira piano mentre tutti restano qui.",
            }
        ],
        "summary": "Rejected all-Italian ad",
    }

    with patch(
        "mammamiradio.hosts.scriptwriter._generate_json_response",
        new_callable=AsyncMock,
        side_effect=[italian_response, italian_response],
    ):
        result = await write_ad(brand, voices, state, config)

    assert result.parts[0].type == "sfx"
    assert result.parts[0].sfx == "chime"
    assert [part.text for part in result.parts if part.type == "voice"] == [
        "FallbackBrand. Because you deserve it, amici."
    ]
    assert result.summary == "Fallback ad for FallbackBrand"

    assert (state.language_guard_rejections, state.language_guard_failures) == (1, 1)


@pytest.mark.asyncio
async def test_write_ad_require_generated_rejects_final_language_fallback(config, state):
    config.super_italian_mode = False
    brand = AdBrand(name="FallbackBrand", tagline="Sempre il top", category="tech")
    voices = {"default": AdVoice(name="Voce Due", voice="it-IT-DiegoNeural", style="calm")}
    italian_response = {
        "parts": [
            {
                "type": "voice",
                "text": "Questa offerta arriva adesso e la casa respira piano mentre tutti restano qui.",
            }
        ],
        "summary": "Rejected all-Italian ad",
    }

    with (
        patch(
            "mammamiradio.hosts.scriptwriter._generate_json_response",
            new_callable=AsyncMock,
            side_effect=[italian_response, italian_response],
        ),
        pytest.raises(scriptwriter_module.AdGenerationUnavailableError, match="FallbackBrand"),
    ):
        await write_ad(brand, voices, state, config, require_generated=True)

    assert (state.language_guard_rejections, state.language_guard_failures) == (1, 1)


@pytest.mark.asyncio
async def test_write_banter_has_no_connection_arrival_prompt(config, state):
    regulars = _regular_hosts(config)
    response_json = json.dumps(
        {
            "lines": [
                {"host": regulars[0].name, "text": "No, we welcome them ourselves, piano piano."},
                {"host": regulars[1].name, "text": "Exactly. Guest mic closed, warm room open."},
            ],
            "new_joke": None,
        }
    )
    mock_cls = _mock_anthropic_response(response_json)

    with (
        patch("mammamiradio.hosts.scriptwriter._anthropic_client", None),
        patch("mammamiradio.hosts.scriptwriter.anthropic.AsyncAnthropic", mock_cls),
        patch("mammamiradio.hosts.scriptwriter.random.random", return_value=0.0),
    ):
        result, commit = await write_banter(state, config)

    prompt = _banter_user_prompt(mock_cls)
    assert "new listener" not in prompt.lower()
    assert "tuned in" not in prompt.lower()
    assert [(host.name, text) for host, text in result] == [
        (regulars[0].name, "No, we welcome them ourselves, piano piano."),
        (regulars[1].name, "Exactly. Guest mic closed, warm room open."),
    ]
    assert _no_deferred_mutations(commit)


@pytest.mark.asyncio
async def test_write_banter_companionship_context_is_bounded_and_returns_proof(config, state):
    regulars = _regular_hosts(config)
    response_json = json.dumps(
        {
            "lines": [
                {
                    "host": regulars[0].name,
                    "text": "We have had company for roughly half an hour, amici, piano piano.",
                },
                {"host": regulars[1].name, "text": "Exactly, the music is still here."},
            ],
            "new_joke": None,
            "listener_session_cue": "companionship",
            "listener_session_duration_bucket": "30-44_minutes",
        }
    )
    mock_cls = _mock_anthropic_response(response_json)
    state.persona_store = MagicMock()
    state.persona_store.get_persona = AsyncMock()
    state.listener.play_count = 99
    context = CompanionshipPromptContext(CompanionshipDurationBucket.MINUTES_30_TO_44)

    with (
        patch("mammamiradio.hosts.scriptwriter._anthropic_client", None),
        patch("mammamiradio.hosts.scriptwriter.anthropic.AsyncAnthropic", mock_cls),
        patch("mammamiradio.hosts.scriptwriter.random.random", return_value=0.0),
    ):
        result, commit = await write_banter(state, config, companionship_context=context)

    prompt = _banter_user_prompt(mock_cls)
    assert "COMPANIONSHIP CUE" in prompt
    assert "roughly half an hour" in prompt
    assert "listener-epoch" not in prompt
    assert "1800" not in prompt
    assert "Station sessions so far" not in prompt
    assert "<listener_behavior>" not in prompt
    assert "COMPANIONSHIP PROOF CONTRACT" in prompt
    assert '"listener_session_cue": "companionship"' in prompt
    state.persona_store.get_persona.assert_not_awaited()
    assert len(result) == 2
    assert isinstance(commit, scriptwriter_module.BanterCommit)
    assert commit.companionship == scriptwriter_module.CompanionshipBanterCommit(
        duration_bucket=CompanionshipDurationBucket.MINUTES_30_TO_44
    )


@pytest.mark.asyncio
async def test_write_banter_companionship_without_matching_model_proof_is_ordinary(config, state):
    regulars = _regular_hosts(config)
    response_json = json.dumps(
        {
            "lines": [
                {"host": regulars[0].name, "text": "We have had company for a while, amici."},
                {"host": regulars[1].name, "text": "Exactly, the music keeps moving."},
            ],
            "new_joke": None,
        }
    )
    mock_cls = _mock_anthropic_response(response_json)
    context = CompanionshipPromptContext(CompanionshipDurationBucket.MINUTES_30_TO_44)

    with (
        patch("mammamiradio.hosts.scriptwriter._anthropic_client", None),
        patch("mammamiradio.hosts.scriptwriter.anthropic.AsyncAnthropic", mock_cls),
    ):
        lines, commit = await write_banter(state, config, companionship_context=context)

    assert lines
    assert _no_deferred_mutations(commit)


@pytest.mark.asyncio
async def test_write_banter_companionship_model_fields_without_spoken_context_are_not_proof(config, state):
    regulars = _regular_hosts(config)
    response_json = json.dumps(
        {
            "lines": [
                {"host": regulars[0].name, "text": "The studio keeps moving, amici."},
                {"host": regulars[1].name, "text": "Exactly, the next record is ready."},
            ],
            "new_joke": None,
            "listener_session_cue": "companionship",
            "listener_session_duration_bucket": "30-44_minutes",
        }
    )
    mock_cls = _mock_anthropic_response(response_json)
    context = CompanionshipPromptContext(CompanionshipDurationBucket.MINUTES_30_TO_44)

    with (
        patch("mammamiradio.hosts.scriptwriter._anthropic_client", None),
        patch("mammamiradio.hosts.scriptwriter.anthropic.AsyncAnthropic", mock_cls),
    ):
        lines, commit = await write_banter(state, config, companionship_context=context)

    assert lines
    assert _no_deferred_mutations(commit)


@pytest.mark.asyncio
async def test_write_banter_companionship_fallback_carries_no_proof(config, state):
    context = CompanionshipPromptContext(CompanionshipDurationBucket.MINUTES_30_TO_44)

    with patch(
        "mammamiradio.hosts.scriptwriter._generate_json_response_with_language_guard",
        new=AsyncMock(side_effect=RuntimeError("provider down")),
    ):
        lines, commit = await write_banter(state, config, companionship_context=context)

    assert lines
    assert commit is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("blocker", "expected_prompt"),
    [
        ("chaos", "CHAOS_"),
        ("ha_directive", "HIGH PRIORITY — HOME EVENT DIRECTIVE"),
        ("listener_request", "LISTENER REQUEST"),
        ("course_change", "RECORD HUNT"),
        ("release_beat", "<release_beat>"),
    ],
)
async def test_write_banter_guest_gate_stays_closed_for_priority_blocks(config, state, blocker, expected_prompt):
    config.super_italian_mode = True
    regulars = _regular_hosts(config)
    kwargs = {}
    if blocker == "chaos":
        kwargs["chaos_subtype"] = ChaosSubtype.FOURTH_WALL
    elif blocker == "ha_directive":
        config.homeassistant.enabled = True
        config.homeassistant.context_enabled = True
        state.ha_pending_directive = "the kitchen light just came on"
    elif blocker == "listener_request":
        state.pending_requests.append({"name": "Luca", "message": "saluti", "type": "message"})
    elif blocker == "course_change":
        config.party_mode = None
        state.heading = Heading("h-test", "classic://italian/90s", "Anni '90", 1.0, "operator")
        state.heading_pending_announcement = "Anni '90"
    elif blocker == "release_beat":
        state.release_campaign = _GuestGateReleaseCampaign()
    response_json = json.dumps(
        {
            "lines": [
                {"host": _LOCAL_BALLOON_GUEST_HOST, "text": "Entro anche qui."},
                {"host": regulars[0].name, "text": "No, questa e prioritaria."},
                {"host": regulars[1].name, "text": "La portiamo noi."},
            ],
            "new_joke": None,
            "release_beat_used": False,
        }
    )
    mock_cls = _mock_anthropic_response(response_json)

    with (
        patch("mammamiradio.hosts.scriptwriter._anthropic_client", None),
        patch("mammamiradio.hosts.scriptwriter.anthropic.AsyncAnthropic", mock_cls),
        patch("mammamiradio.hosts.scriptwriter.random.random", return_value=0.0),
    ):
        result, commit = await write_banter(state, config, **kwargs)

    prompt = _banter_user_prompt(mock_cls)
    assert expected_prompt in prompt
    assert "GUEST HOST GATE" in prompt
    assert "GUEST HOST CAMEO" not in prompt
    assert [(host.name, text) for host, text in result] == [
        (regulars[0].name, "No, questa e prioritaria."),
        (regulars[1].name, "La portiamo noi."),
    ]
    assert getattr(commit, "guest_host_cooldown", None) is None
    if commit is not None:
        commit.apply(state, config, queue_id="priority-test")
    assert state.guest_host_banter_cooldown_remaining == 0


@pytest.mark.asyncio
async def test_write_banter_guest_cooldown_not_decremented_on_generation_fallback(config, state):
    config.super_italian_mode = True
    state.guest_host_banter_cooldown_remaining = 1
    mock_client = MagicMock()
    mock_client.messages = MagicMock()
    mock_client.messages.create = AsyncMock(side_effect=Exception("API down"))
    mock_cls = MagicMock(return_value=mock_client)

    with (
        patch("mammamiradio.hosts.scriptwriter._anthropic_client", None),
        patch("mammamiradio.hosts.scriptwriter.anthropic.AsyncAnthropic", mock_cls),
    ):
        result, commit = await write_banter(state, config)

    assert len(result) >= 2
    assert commit is None
    assert state.guest_host_banter_cooldown_remaining == 1


@pytest.mark.asyncio
async def test_write_banter_prompt_is_short_by_default(config, state):
    # Hermetic: no warrant signals active (festival off, no directive/request),
    # so this verifies the genuine everyday default regardless of ambient env.
    config.party_mode = None
    host_name = config.hosts[0].name
    mock_cls = _mock_anthropic_response(json.dumps({"lines": [{"host": host_name, "text": "Ok"}], "new_joke": None}))
    with (
        patch("mammamiradio.hosts.scriptwriter._anthropic_client", None),
        patch("mammamiradio.hosts.scriptwriter.anthropic.AsyncAnthropic", mock_cls),
    ):
        await write_banter(state, config)
    prompt = _banter_user_prompt(mock_cls)
    assert "2-3 exchanges" in prompt
    assert "4-6 exchanges" not in prompt


@pytest.mark.asyncio
async def test_write_banter_prompt_stretches_for_ha_directive(config, state):
    # A warranted moment (home event) earns the longer break. Festival off so the
    # stretch is attributable to the directive, not ambient festival env.
    config.homeassistant.enabled = True
    config.homeassistant.context_enabled = True
    config.party_mode = None
    state.ha_pending_directive = "the kitchen light just came on"
    host_name = config.hosts[0].name
    mock_cls = _mock_anthropic_response(json.dumps({"lines": [{"host": host_name, "text": "Ok"}], "new_joke": None}))
    with (
        patch("mammamiradio.hosts.scriptwriter._anthropic_client", None),
        patch("mammamiradio.hosts.scriptwriter.anthropic.AsyncAnthropic", mock_cls),
    ):
        await write_banter(state, config)
    prompt = _banter_user_prompt(mock_cls)
    assert "4-6 exchanges" in prompt


@pytest.mark.asyncio
async def test_write_banter_chaos_mode_ambient_stays_short(config, state):
    # Regression: state.chaos_mode_active alone must not expand the exchange count.
    # Only a per-break chaos_subtype (ChaosSubtype.URGENT_INTERRUPT etc.) warrants long.
    config.party_mode = None
    state.chaos_mode_active = True  # ambient Chaos Mode ON — no interrupt fired
    host_name = config.hosts[0].name
    mock_cls = _mock_anthropic_response(json.dumps({"lines": [{"host": host_name, "text": "Ok"}], "new_joke": None}))
    with (
        patch("mammamiradio.hosts.scriptwriter._anthropic_client", None),
        patch("mammamiradio.hosts.scriptwriter.anthropic.AsyncAnthropic", mock_cls),
    ):
        await write_banter(state, config)
    prompt = _banter_user_prompt(mock_cls)
    assert "2-3 exchanges" in prompt
    assert "4-6 exchanges" not in prompt


@pytest.mark.asyncio
async def test_write_banter_strips_markdown_fences(config, state):
    config.super_italian_mode = True
    host_name = config.hosts[0].name
    response_text = (
        "```json\n"
        + json.dumps(
            {
                "lines": [{"host": host_name, "text": "Eccoci!"}],
                "new_joke": None,
            }
        )
        + "\n```"
    )
    mock_cls = _mock_anthropic_response(response_text)

    with (
        patch("mammamiradio.hosts.scriptwriter._anthropic_client", None),
        patch("mammamiradio.hosts.scriptwriter.anthropic.AsyncAnthropic", mock_cls),
    ):
        result, _ = await write_banter(state, config)

    assert len(result) == 1
    assert result[0][1] == "Eccoci!"


@pytest.mark.asyncio
async def test_write_banter_adds_new_joke(config, state):
    config.super_italian_mode = True
    host_name = config.hosts[0].name
    response_json = json.dumps(
        {
            "lines": [{"host": host_name, "text": "Haha!"}],
            "new_joke": "The traffic joke",
        }
    )
    mock_cls = _mock_anthropic_response(response_json)

    assert len(state.running_jokes) == 0
    with (
        patch("mammamiradio.hosts.scriptwriter._anthropic_client", None),
        patch("mammamiradio.hosts.scriptwriter.anthropic.AsyncAnthropic", mock_cls),
    ):
        _, commit = await write_banter(state, config)

    assert isinstance(commit, scriptwriter_module.BanterCommit)
    assert len(state.running_jokes) == 0
    commit.apply_queue_acceptance(state)
    assert "The traffic joke" in state.running_jokes


@pytest.mark.asyncio
async def test_write_banter_stashes_pending_verbal_gag(config, state):
    """new_joke {text, punch} is stashed on state.pending_verbal_gag for the producer
    to commit to the cross-domain ledger at queue time (Callback Director seed path)."""
    config.super_italian_mode = True
    host_name = config.hosts[0].name
    response_json = json.dumps(
        {
            "lines": [{"host": host_name, "text": "Haha!"}],
            "new_joke": {"text": "bathroom fans", "punch": 5},
        }
    )
    mock_cls = _mock_anthropic_response(response_json)

    assert state.pending_verbal_gag is None
    with (
        patch("mammamiradio.hosts.scriptwriter._anthropic_client", None),
        patch("mammamiradio.hosts.scriptwriter.anthropic.AsyncAnthropic", mock_cls),
    ):
        _, commit = await write_banter(state, config)

    assert isinstance(commit, scriptwriter_module.BanterCommit)
    assert state.pending_verbal_gag is None
    assert "bathroom fans" not in state.running_jokes
    commit.apply_queue_acceptance(state)
    assert state.pending_verbal_gag == {"text": "bathroom fans", "punch": 5.0}
    assert "bathroom fans" in state.running_jokes


@pytest.mark.asyncio
async def test_write_banter_no_new_joke_leaves_pending_gag_none(config, state):
    """No new_joke -> nothing stashed; a canned/no-joke banter must not plant a gag."""
    host_name = config.hosts[0].name
    response_json = json.dumps(
        {
            "lines": [{"host": host_name, "text": "Haha!"}],
            "new_joke": None,
        }
    )
    mock_cls = _mock_anthropic_response(response_json)

    with (
        patch("mammamiradio.hosts.scriptwriter._anthropic_client", None),
        patch("mammamiradio.hosts.scriptwriter.anthropic.AsyncAnthropic", mock_cls),
    ):
        await write_banter(state, config)

    assert state.pending_verbal_gag is None


@pytest.mark.asyncio
async def test_write_banter_falls_back_on_api_exception(config, state):
    mock_client = MagicMock()
    mock_client.messages = MagicMock()
    mock_client.messages.create = AsyncMock(side_effect=Exception("API down"))
    mock_cls = MagicMock(return_value=mock_client)

    with (
        patch("mammamiradio.hosts.scriptwriter._anthropic_client", None),
        patch("mammamiradio.hosts.scriptwriter.anthropic.AsyncAnthropic", mock_cls),
    ):
        result, _ = await write_banter(state, config)

    # Fallback now returns a multi-line exchange (3 lines) so banter sounds complete
    assert len(result) >= 2
    for host, text in result:
        assert isinstance(host, HostPersonality)
        assert isinstance(text, str)
        assert len(text) > 0


@pytest.mark.asyncio
async def test_write_banter_restores_pending_directive_on_fallback(config, state):
    config.homeassistant.enabled = True
    config.homeassistant.context_enabled = True
    # Quotes are rewritten by _sanitize_prompt_data before the directive reaches
    # the prompt; the restore must put back the RAW directive, not that copy.
    raw_directive = 'Mention the "kitchen" light.'
    state.ha_pending_directive = raw_directive
    mock_client = MagicMock()
    mock_client.messages = MagicMock()
    mock_client.messages.create = AsyncMock(side_effect=Exception("API down"))
    mock_cls = MagicMock(return_value=mock_client)

    with (
        patch("mammamiradio.hosts.scriptwriter._anthropic_client", None),
        patch("mammamiradio.hosts.scriptwriter.anthropic.AsyncAnthropic", mock_cls),
    ):
        result, _ = await write_banter(state, config)

    assert len(result) >= 2
    assert state.ha_pending_directive == raw_directive


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "playback_tracks", [(), (Track(title="Piano", artist="Lina", duration_ms=180_000, spotify_id="p1"),)]
)
async def test_write_banter_air_next_keeps_directive_restorer_for_any_snapshot(config, state, playback_tracks):
    """An empty Air Next snapshot can still go stale, so its retry needs the consumed directive back."""
    config.homeassistant.enabled = True
    config.homeassistant.context_enabled = True
    raw_directive = "Mention the kitchen light."
    state.ha_pending_directive = raw_directive
    regulars = _regular_hosts(config)
    response_json = json.dumps(
        {
            "lines": [
                {"host": regulars[0].name, "text": "The kitchen light just came on, friends."},
                {"host": regulars[1].name, "text": "Somebody is hungry, clearly."},
            ],
            "new_joke": None,
        }
    )
    mock_cls = _mock_anthropic_response(response_json)

    with (
        patch("mammamiradio.hosts.scriptwriter._anthropic_client", None),
        patch("mammamiradio.hosts.scriptwriter.anthropic.AsyncAnthropic", mock_cls),
    ):
        _, commit = await write_banter(state, config, playback_tracks=playback_tracks)

    assert state.ha_pending_directive == ""
    restore = getattr(commit, "restore_air_next_directive", None)
    assert restore is not None
    assert restore() is True
    assert state.ha_pending_directive == raw_directive


@pytest.mark.asyncio
@pytest.mark.parametrize("source", ["", "ha", "timer", "ha:light.example_private_kitchen", "unknown"])
async def test_context_off_retires_stale_home_directive_before_no_llm_return(config, state, source):
    config.anthropic_api_key = ""
    config.openai_api_key = ""
    config.homeassistant.enabled = True
    config.homeassistant.context_enabled = False
    state.ha_pending_directive = "Mention the private kitchen light."
    state.ha_pending_directive_moment_id = "private-moment"
    state.ha_pending_directive_source = source

    lines, _commit = await write_banter(state, config)

    assert lines
    assert state.ha_pending_directive == ""
    assert state.ha_pending_directive_moment_id == ""
    assert state.ha_pending_directive_source == ""


@pytest.mark.asyncio
async def test_context_off_retires_stale_running_gag_before_no_llm_return(config, state):
    from mammamiradio.home.moment_receipts import MomentStore

    config.anthropic_api_key = ""
    config.openai_api_key = ""
    config.homeassistant.enabled = True
    config.homeassistant.context_enabled = False
    store = MomentStore()
    gag_id = store.record(lane="running_gag", family="shower_bathroom", public_label="Bathroom ritual")
    state.moment_store = store
    state.ha_running_gag = "The robot vacuum staged its third breakout tonight."
    state.ha_running_gag_key = "vacuum.example_vacuum_one|breakout"
    state.ha_running_gag_moment_id = gag_id

    lines, _commit = await write_banter(state, config)

    assert lines
    assert state.ha_running_gag == ""
    assert state.ha_running_gag_key == ""
    assert state.ha_running_gag_moment_id == ""
    (row,) = store.rows
    assert row.status == "dropped"
    assert row.drop_reason == "stale_context"


@pytest.mark.asyncio
async def test_context_off_running_gag_never_reaches_prompt_after_reenable(config, state):
    config.homeassistant.enabled = True
    config.homeassistant.context_enabled = False
    private_gag = "The robot vacuum staged its third breakout tonight."
    state.ha_running_gag = private_gag
    state.ha_running_gag_key = "vacuum.example_vacuum_one|breakout"
    state.ha_running_gag_moment_id = "private-gag-moment"
    prompts: list[str] = []

    async def _generate(**kwargs):
        prompts.append(kwargs["prompt"])
        return {
            "lines": [{"host": config.hosts[0].name, "text": "The studio stays with the music."}],
            "new_joke": None,
            "home_fact_id": None,
        }

    with patch(
        "mammamiradio.hosts.scriptwriter._generate_json_response_with_language_guard",
        new=_generate,
    ):
        await write_banter(state, config)
        # A later re-enable must start from a clean slate, not revive the
        # gag that was observed before the disable.
        config.homeassistant.context_enabled = True
        await write_banter(state, config)

    assert len(prompts) == 2
    assert all(private_gag not in prompt for prompt in prompts)
    assert state.ha_running_gag == ""
    assert state.ha_running_gag_key == ""
    assert state.ha_running_gag_moment_id == ""


@pytest.mark.asyncio
@pytest.mark.parametrize("source", ["operator", "skip_bit"])
async def test_context_off_retires_running_gag_even_when_studio_directive_survives(config, state, source):
    config.anthropic_api_key = ""
    config.openai_api_key = ""
    config.homeassistant.enabled = True
    config.homeassistant.context_enabled = False
    state.ha_pending_directive = "Play the explicit studio bit next."
    state.ha_pending_directive_source = source
    state.ha_running_gag = "The robot vacuum staged its third breakout tonight."
    state.ha_running_gag_key = "vacuum.example_vacuum_one|breakout"
    state.ha_running_gag_moment_id = "private-gag-moment"

    lines, _commit = await write_banter(state, config)

    assert lines
    assert state.ha_pending_directive == "Play the explicit studio bit next."
    assert state.ha_running_gag == ""
    assert state.ha_running_gag_key == ""
    assert state.ha_running_gag_moment_id == ""


@pytest.mark.asyncio
@pytest.mark.parametrize("source", ["operator", "skip_bit"])
async def test_context_off_preserves_explicit_studio_directive_before_no_llm_return(config, state, source):
    config.anthropic_api_key = ""
    config.openai_api_key = ""
    config.homeassistant.enabled = True
    config.homeassistant.context_enabled = False
    state.ha_pending_directive = "Play the explicit studio bit next."
    state.ha_pending_directive_moment_id = ""
    state.ha_pending_directive_source = source

    lines, _commit = await write_banter(state, config)

    assert lines
    assert state.ha_pending_directive == "Play the explicit studio bit next."
    assert state.ha_pending_directive_moment_id == ""
    assert state.ha_pending_directive_source == source


@pytest.mark.asyncio
async def test_context_off_clears_stale_home_directive_from_state_and_llm_prompt(config, state):
    config.homeassistant.enabled = True
    config.homeassistant.context_enabled = False
    raw_directive = "Mention the private kitchen light."
    state.ha_pending_directive = raw_directive
    state.ha_pending_directive_moment_id = "private-moment"
    state.ha_pending_directive_source = "ha:light.example_private_kitchen"
    prompts: list[str] = []

    async def _generate(**kwargs):
        prompts.append(kwargs["prompt"])
        return {
            "lines": [{"host": config.hosts[0].name, "text": "The studio stays with the music."}],
            "new_joke": None,
            "home_fact_id": None,
        }

    with patch(
        "mammamiradio.hosts.scriptwriter._generate_json_response_with_language_guard",
        new=_generate,
    ):
        lines, _commit = await write_banter(state, config)

    assert lines == [DialogueLine(config.hosts[0], "The studio stays with the music.")]
    assert raw_directive not in prompts[0]
    assert state.ha_pending_directive == ""
    assert state.ha_pending_directive_moment_id == ""
    assert state.ha_pending_directive_source == ""


@pytest.mark.asyncio
async def test_revoked_home_directive_stays_retired_across_next_banter_iteration(config, state):
    config.homeassistant.enabled = True
    config.homeassistant.context_enabled = True
    raw_directive = "Mention the private kitchen light."
    state.ha_pending_directive = raw_directive
    state.ha_pending_directive_moment_id = "private-moment"
    state.ha_pending_directive_source = "ha:light.example_private_kitchen"
    submission_allowed = True
    prompts: list[str] = []
    calls = 0

    async def _generate(**kwargs):
        nonlocal calls, submission_allowed
        calls += 1
        prompts.append(kwargs["prompt"])
        if calls == 1:
            submission_allowed = False
            raise RuntimeError("script submission revoked before provider call")
        return {
            "lines": [{"host": config.hosts[0].name, "text": "The studio stays with the music."}],
            "new_joke": None,
            "home_fact_id": None,
        }

    with patch(
        "mammamiradio.hosts.scriptwriter._generate_json_response_with_language_guard",
        new=_generate,
    ):
        first, _ = await write_banter(state, config, submission_guard=lambda: submission_allowed)
        assert len(first) >= 2  # deterministic stock fallback still keeps audio moving
        assert state.ha_pending_directive == ""
        assert state.ha_pending_directive_moment_id == ""
        assert state.ha_pending_directive_source == ""

        config.homeassistant.context_enabled = False
        second, _ = await write_banter(state, config, submission_guard=lambda: True)

    assert second == [DialogueLine(config.hosts[0], "The studio stays with the music.")]
    assert raw_directive in prompts[0]
    assert raw_directive not in prompts[1]
    assert state.ha_pending_directive == ""
    assert state.ha_pending_directive_moment_id == ""
    assert state.ha_pending_directive_source == ""


@pytest.mark.asyncio
@pytest.mark.parametrize("source", ["operator", "skip_bit"])
async def test_revoked_submission_restores_only_explicit_non_home_directives(config, state, source):
    directive = "Play the explicit studio bit again."
    state.ha_pending_directive = directive
    state.ha_pending_directive_source = source

    with patch(
        "mammamiradio.hosts.scriptwriter._generate_json_response_with_language_guard",
        new=AsyncMock(side_effect=RuntimeError("script submission revoked before provider call")),
    ):
        result, _ = await write_banter(state, config, submission_guard=lambda: False)

    assert len(result) >= 2
    assert state.ha_pending_directive == directive
    assert state.ha_pending_directive_source == source


@pytest.mark.asyncio
async def test_write_banter_releases_gag_key_on_fallback(config, state):
    state.ha_running_gag = "The hallway light keeps winking at us."
    state.ha_running_gag_key = "gag-bucket-1"
    mock_client = MagicMock()
    mock_client.messages = MagicMock()
    mock_client.messages.create = AsyncMock(side_effect=Exception("API down"))
    mock_cls = MagicMock(return_value=mock_client)

    with (
        patch("mammamiradio.hosts.scriptwriter._anthropic_client", None),
        patch("mammamiradio.hosts.scriptwriter.anthropic.AsyncAnthropic", mock_cls),
    ):
        result, _ = await write_banter(state, config)

    assert len(result) >= 2
    # The gag never aired, so its cooldown bucket must be released (not spent).
    assert state.ha_running_gag_key == ""


# --- Moment Receipt id threading (directive consume / restore, gag drop) ---


@pytest.mark.asyncio
async def test_write_banter_hands_off_moment_id_on_success(config, state):
    config.homeassistant.enabled = True
    config.homeassistant.context_enabled = True
    config.super_italian_mode = True
    host_name = config.hosts[0].name
    state.ha_pending_directive = "The coffee machine just woke up — react."
    state.ha_pending_directive_moment_id = "moment123abc"
    response_json = json.dumps({"lines": [{"host": host_name, "text": "Sento odore di espresso!"}], "new_joke": None})
    mock_cls = _mock_anthropic_response(response_json)

    with (
        patch("mammamiradio.hosts.scriptwriter._anthropic_client", None),
        patch("mammamiradio.hosts.scriptwriter.anthropic.AsyncAnthropic", mock_cls),
    ):
        await write_banter(state, config)

    # Consumed: the id rides the handoff slot to the producer; live state is
    # clean so a fresh HA directive cannot inherit the old receipt.
    assert state.last_banter_ritual_moment_id == "moment123abc"
    assert state.ha_pending_directive == ""
    assert state.ha_pending_directive_moment_id == ""


@pytest.mark.asyncio
async def test_write_banter_restores_moment_id_on_fallback(config, state):
    config.homeassistant.enabled = True
    config.homeassistant.context_enabled = True
    state.ha_pending_directive = "Mention the kitchen light."
    state.ha_pending_directive_moment_id = "moment456def"
    mock_client = MagicMock()
    mock_client.messages = MagicMock()
    mock_client.messages.create = AsyncMock(side_effect=Exception("API down"))
    mock_cls = MagicMock(return_value=mock_client)

    with (
        patch("mammamiradio.hosts.scriptwriter._anthropic_client", None),
        patch("mammamiradio.hosts.scriptwriter.anthropic.AsyncAnthropic", mock_cls),
    ):
        await write_banter(state, config)

    # The receipt id travels with the directive in BOTH directions — a failed
    # generation must not orphan the elected row.
    assert state.ha_pending_directive_moment_id == "moment456def"
    assert state.last_banter_ritual_moment_id == ""


@pytest.mark.asyncio
async def test_write_banter_drops_gag_moment_row_on_fallback(config, state):
    from mammamiradio.home.moment_receipts import MomentStore

    # The gag only rides a generation while home context is enabled; with
    # context off it is retired as stale before generation starts.
    config.homeassistant.enabled = True
    config.homeassistant.context_enabled = True
    store = MomentStore()
    gag_id = store.record(lane="running_gag", family="shower_bathroom", public_label="Bathroom ritual")
    state.moment_store = store
    state.ha_running_gag = "Il ventilatore non si ferma."
    state.ha_running_gag_key = "gag-bucket-1"
    state.ha_running_gag_moment_id = gag_id
    mock_client = MagicMock()
    mock_client.messages = MagicMock()
    mock_client.messages.create = AsyncMock(side_effect=Exception("API down"))
    mock_cls = MagicMock(return_value=mock_client)

    with (
        patch("mammamiradio.hosts.scriptwriter._anthropic_client", None),
        patch("mammamiradio.hosts.scriptwriter.anthropic.AsyncAnthropic", mock_cls),
    ):
        await write_banter(state, config)

    assert state.ha_running_gag_moment_id == ""
    (row,) = store.rows
    assert row.status == "dropped"
    assert row.drop_reason == "generation_failed"


@pytest.mark.asyncio
async def test_write_banter_falls_back_on_malformed_json(config, state):
    mock_cls = _mock_anthropic_response("this is not valid json {{{")

    with (
        patch("mammamiradio.hosts.scriptwriter._anthropic_client", None),
        patch("mammamiradio.hosts.scriptwriter.anthropic.AsyncAnthropic", mock_cls),
    ):
        result, _ = await write_banter(state, config)

    # Fallback now returns a multi-line exchange so banter sounds complete
    assert len(result) >= 2
    for host, text in result:
        assert isinstance(host, HostPersonality)
        assert isinstance(text, str)
        assert len(text) > 0


@pytest.mark.asyncio
async def test_write_banter_handles_string_shaped_lines(config, state):
    # The OpenAI fallback (gpt-4o-mini) sometimes returns `lines` as a list of
    # plain strings instead of {"host","text"} dicts. This must air as banter,
    # not crash to stock copy (observed live: AttributeError at scriptwriter.py).
    config.super_italian_mode = True
    response_json = json.dumps(
        {
            "lines": ["Ciao a tutti!", "Che ridere!", "Restate con noi!"],
            "new_joke": None,
        }
    )
    mock_cls = _mock_anthropic_response(response_json)

    with (
        patch("mammamiradio.hosts.scriptwriter._anthropic_client", None),
        patch("mammamiradio.hosts.scriptwriter.anthropic.AsyncAnthropic", mock_cls),
    ):
        result, _ = await write_banter(state, config)

    assert len(result) == 3
    assert [text for _, text in result] == ["Ciao a tutti!", "Che ridere!", "Restate con noi!"]
    regular_hosts = _regular_hosts(config)
    for host, _ in result:
        assert host in regular_hosts
        assert host.name != _LOCAL_BALLOON_GUEST_HOST
    # With two or more hosts, string lines alternate so it reads as a real exchange.
    if len(regular_hosts) >= 2:
        assert result[0][0] is not result[1][0]


@pytest.mark.asyncio
async def test_write_banter_handles_mixed_and_empty_lines(config, state):
    config.super_italian_mode = True
    host_name = config.hosts[0].name
    response_json = json.dumps(
        {
            "lines": [
                {"host": host_name, "text": "Eccoci!"},
                "una battuta veloce",
                {"host": host_name, "text": ""},  # empty dict line dropped
                {"host": host_name},  # dict line missing "text" key dropped
                {"host": host_name, "text": None},  # null text dropped (never aired as "None")
                {"host": host_name, "text": ["x"]},  # container text dropped (never aired as "['x']")
                "",  # empty string dropped
                123,  # non-str/dict dropped
            ],
            "new_joke": None,
        }
    )
    mock_cls = _mock_anthropic_response(response_json)

    with (
        patch("mammamiradio.hosts.scriptwriter._anthropic_client", None),
        patch("mammamiradio.hosts.scriptwriter.anthropic.AsyncAnthropic", mock_cls),
    ):
        result, _ = await write_banter(state, config)

    assert [text for _, text in result] == ["Eccoci!", "una battuta veloce"]
    for host, text in result:
        assert isinstance(host, HostPersonality)
        assert text.strip()


@pytest.mark.asyncio
async def test_write_banter_falls_back_when_no_usable_lines(config, state):
    # A response with only empty/unusable lines has nothing airable → stock copy.
    response_json = json.dumps({"lines": ["", "   ", None], "new_joke": None})
    mock_cls = _mock_anthropic_response(response_json)

    with (
        patch("mammamiradio.hosts.scriptwriter._anthropic_client", None),
        patch("mammamiradio.hosts.scriptwriter.anthropic.AsyncAnthropic", mock_cls),
    ):
        result, _ = await write_banter(state, config)

    # Falls back to the stock multi-line exchange, never empty/silence.
    assert len(result) >= 2
    for host, text in result:
        assert isinstance(host, HostPersonality)
        assert text.strip()


@pytest.mark.asyncio
async def test_write_banter_falls_back_when_lines_key_missing(config, state):
    # Valid dict but no "lines" key at all → nothing airable → stock copy.
    response_json = json.dumps({"new_joke": None})
    mock_cls = _mock_anthropic_response(response_json)

    with (
        patch("mammamiradio.hosts.scriptwriter._anthropic_client", None),
        patch("mammamiradio.hosts.scriptwriter.anthropic.AsyncAnthropic", mock_cls),
    ):
        result, _ = await write_banter(state, config)

    assert len(result) >= 2
    for host, text in result:
        assert isinstance(host, HostPersonality)
        assert text.strip()


@pytest.mark.asyncio
async def test_write_banter_falls_back_when_data_not_dict(config, state):
    # A confused model returns a top-level JSON array instead of an object.
    # The parser must degrade to stock copy, never raise into the audio path.
    response_json = json.dumps(["Ciao a tutti!", "Che ridere!"])
    mock_cls = _mock_anthropic_response(response_json)

    with (
        patch("mammamiradio.hosts.scriptwriter._anthropic_client", None),
        patch("mammamiradio.hosts.scriptwriter.anthropic.AsyncAnthropic", mock_cls),
    ):
        result, _ = await write_banter(state, config)

    assert len(result) >= 2
    for host, text in result:
        assert isinstance(host, HostPersonality)
        assert text.strip()


@pytest.mark.asyncio
async def test_write_banter_string_lines_single_host(config, state):
    # A single-host operator config: string lines all assign the only host
    # (alternation degenerates cleanly, no crash).
    config.super_italian_mode = True
    config.hosts = config.hosts[:1]
    response_json = json.dumps({"lines": ["Ciao!", "Ancora noi!"], "new_joke": None})
    mock_cls = _mock_anthropic_response(response_json)

    with (
        patch("mammamiradio.hosts.scriptwriter._anthropic_client", None),
        patch("mammamiradio.hosts.scriptwriter.anthropic.AsyncAnthropic", mock_cls),
    ):
        result, _ = await write_banter(state, config)

    assert len(result) == 2
    assert all(host is config.hosts[0] for host, _ in result)


@pytest.mark.asyncio
async def test_write_banter_string_lines_alternate_around_blanks(config, state):
    # Interleaved blank strings must not collapse two aired lines onto one host:
    # alternation counts only emitted string lines, not raw positions.
    config.super_italian_mode = True
    if len(config.hosts) < 2:
        pytest.skip("needs at least two hosts to assert alternation")
    response_json = json.dumps({"lines": ["Uno.", "", "Due."], "new_joke": None})
    mock_cls = _mock_anthropic_response(response_json)

    with (
        patch("mammamiradio.hosts.scriptwriter._anthropic_client", None),
        patch("mammamiradio.hosts.scriptwriter.anthropic.AsyncAnthropic", mock_cls),
    ):
        result, _ = await write_banter(state, config)

    assert [text for _, text in result] == ["Uno.", "Due."]
    assert result[0][0] is not result[1][0]


@pytest.mark.asyncio
async def test_write_banter_no_llm_returns_language_fallback(config, state):
    config.anthropic_api_key = ""
    config.openai_api_key = ""

    result, _ = await write_banter(state, config)

    assert len(result) == 1
    assert result[0][1] == "And back to the music, amici!"


@pytest.mark.asyncio
async def test_write_banter_falls_back_to_openai_when_anthropic_fails(config, state):
    config.super_italian_mode = True
    config.openai_api_key = "openai-key"
    host_name = config.hosts[0].name
    openai_client = _mock_openai_response(
        json.dumps({"lines": [{"host": host_name, "text": "OpenAI salva la diretta."}], "new_joke": None})
    )
    mock_client = MagicMock()
    mock_client.messages = MagicMock()
    mock_client.messages.create = AsyncMock(side_effect=Exception("anthropic invalid"))
    mock_cls = MagicMock(return_value=mock_client)

    with (
        patch("mammamiradio.hosts.scriptwriter._anthropic_client", None),
        patch("mammamiradio.hosts.scriptwriter._openai_client", None),
        patch("mammamiradio.hosts.scriptwriter.anthropic.AsyncAnthropic", mock_cls),
        patch("mammamiradio.hosts.scriptwriter._get_openai_client", return_value=openai_client),
    ):
        result, _ = await write_banter(state, config)

    assert len(result) == 1
    assert result[0][0].name == host_name
    assert result[0][1] == "OpenAI salva la diretta."


@pytest.mark.asyncio
async def test_openai_fallback_default_model_is_gpt_5_6_terra(config, state):
    """Lock the production default: balanced creative fallback uses GPT-5.6 Terra."""
    config.super_italian_mode = True
    config.openai_api_key = "openai-key"
    host_name = config.hosts[0].name
    openai_client = _mock_openai_response(json.dumps({"lines": [{"host": host_name, "text": "hi"}], "new_joke": None}))
    mock_client = MagicMock()
    mock_client.messages = MagicMock()
    mock_client.messages.create = AsyncMock(side_effect=Exception("anthropic invalid"))
    mock_cls = MagicMock(return_value=mock_client)

    with (
        patch("mammamiradio.hosts.scriptwriter._anthropic_client", None),
        patch("mammamiradio.hosts.scriptwriter._openai_client", None),
        patch("mammamiradio.hosts.scriptwriter.anthropic.AsyncAnthropic", mock_cls),
        patch("mammamiradio.hosts.scriptwriter._get_openai_client", return_value=openai_client),
    ):
        await write_banter(state, config)

    call_kwargs = openai_client.chat.completions.create.call_args.kwargs
    assert call_kwargs["model"] == "gpt-5.6-terra"


@pytest.mark.asyncio
async def test_openai_fallback_uses_max_completion_tokens(config, state):
    config.super_italian_mode = True
    """Regression: gpt-5.x models 400 on `max_tokens` and require
    `max_completion_tokens`. Sending the old name silently killed the entire
    OpenAI fallback whenever Anthropic was unavailable (observed live on the
    HA edge addon). Lock the token-limit kwarg name."""
    config.openai_api_key = "openai-key"
    host_name = config.hosts[0].name
    openai_client = _mock_openai_response(json.dumps({"lines": [{"host": host_name, "text": "hi"}], "new_joke": None}))
    mock_client = MagicMock()
    mock_client.messages = MagicMock()
    mock_client.messages.create = AsyncMock(side_effect=Exception("anthropic invalid"))
    mock_cls = MagicMock(return_value=mock_client)

    with (
        patch("mammamiradio.hosts.scriptwriter._anthropic_client", None),
        patch("mammamiradio.hosts.scriptwriter._openai_client", None),
        patch("mammamiradio.hosts.scriptwriter.anthropic.AsyncAnthropic", mock_cls),
        patch("mammamiradio.hosts.scriptwriter._get_openai_client", return_value=openai_client),
    ):
        await write_banter(state, config)

    call_kwargs = openai_client.chat.completions.create.call_args.kwargs
    assert "max_completion_tokens" in call_kwargs
    assert "max_tokens" not in call_kwargs
    # gpt-5.x counts hidden reasoning tokens against this cap. We disable
    # reasoning and add a small fixed residual buffer on top of the caller's
    # visible-output budget — lock the exact additive contract so a regression
    # that stops adding the caller budget (or inflates it) is caught.
    from mammamiradio.hosts.scriptwriter import (
        _BANTER_MAX_TOKENS,
        _OPENAI_REASONING_HEADROOM,
        _attempt_timeout,
    )

    # write_banter passes max_tokens=_BANTER_MAX_TOKENS into _generate_json_response.
    # Anthropic failed on a generic (non-truncation) exception here, so the OpenAI
    # floor must stay at the BASE budget — no escalation leaked in.
    assert call_kwargs["max_completion_tokens"] == _BANTER_MAX_TOKENS + _OPENAI_REASONING_HEADROOM
    assert call_kwargs.get("reasoning_effort") == "none"
    assert openai_client.chat.completions.create.call_count == 1
    # The SDK-level timeout must ride along AND be budget-scaled: asyncio.wait_for
    # abandons (does not cancel) the sync SDK thread, so the HTTP-layer timeout is
    # the real stop — and a regression back to a fixed 45s would make the bigger
    # budgets die by timeout (the exact failure the scaling exists to prevent).
    assert call_kwargs.get("timeout") == _attempt_timeout(_BANTER_MAX_TOKENS + _OPENAI_REASONING_HEADROOM)


@pytest.mark.asyncio
async def test_openai_fallback_retries_without_reasoning_effort_on_400(config, state):
    """An operator can override OPENAI_SCRIPT_MODEL to a non-reasoning model that
    rejects `reasoning_effort` with a 400. The fallback must retry once without
    the param rather than re-introducing the total-failure mode this path fixes."""
    config.super_italian_mode = True
    config.openai_api_key = "openai-key"
    host_name = config.hosts[0].name
    good_response = _mock_openai_response(json.dumps({"lines": [{"host": host_name, "text": "hi"}], "new_joke": None}))

    calls: list[dict] = []

    def create(**kwargs):
        calls.append(kwargs)
        if "reasoning_effort" in kwargs:
            raise RuntimeError("Unsupported parameter: 'reasoning_effort' is not supported with this model.")
        return good_response.chat.completions.create.return_value

    openai_client = MagicMock()
    openai_client.chat = MagicMock()
    openai_client.chat.completions = MagicMock()
    openai_client.chat.completions.create = MagicMock(side_effect=create)

    mock_client = MagicMock()
    mock_client.messages = MagicMock()
    mock_client.messages.create = AsyncMock(side_effect=Exception("anthropic invalid"))
    mock_cls = MagicMock(return_value=mock_client)

    with (
        patch("mammamiradio.hosts.scriptwriter._anthropic_client", None),
        patch("mammamiradio.hosts.scriptwriter._openai_client", None),
        patch("mammamiradio.hosts.scriptwriter.anthropic.AsyncAnthropic", mock_cls),
        patch("mammamiradio.hosts.scriptwriter._get_openai_client", return_value=openai_client),
    ):
        await write_banter(state, config)

    # First attempt carried reasoning_effort and 400'd; the retry dropped it.
    assert len(calls) == 2
    assert calls[0].get("reasoning_effort") == "none"
    assert "reasoning_effort" not in calls[1]
    assert calls[1]["max_completion_tokens"] == calls[0]["max_completion_tokens"]


@pytest.mark.asyncio
async def test_openai_fallback_uses_configured_model(config, state):
    config.super_italian_mode = True
    """When the OpenAI catalog is overridden, OpenAI is called with that model."""
    config.openai_api_key = "openai-key"
    # banter → creative role → balanced OpenAI creative = "mid"
    config.models.catalog["openai"]["mid"] = "gpt-5.6-terra-test"
    host_name = config.hosts[0].name
    openai_client = _mock_openai_response(json.dumps({"lines": [{"host": host_name, "text": "hi"}], "new_joke": None}))
    mock_client = MagicMock()
    mock_client.messages = MagicMock()
    mock_client.messages.create = AsyncMock(side_effect=Exception("anthropic invalid"))
    mock_cls = MagicMock(return_value=mock_client)

    with (
        patch("mammamiradio.hosts.scriptwriter._anthropic_client", None),
        patch("mammamiradio.hosts.scriptwriter._openai_client", None),
        patch("mammamiradio.hosts.scriptwriter.anthropic.AsyncAnthropic", mock_cls),
        patch("mammamiradio.hosts.scriptwriter._get_openai_client", return_value=openai_client),
    ):
        await write_banter(state, config)

    call_kwargs = openai_client.chat.completions.create.call_args.kwargs
    assert call_kwargs["model"] == "gpt-5.6-terra-test"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("caller", "expected_model"),
    [
        ("news_flash", "gpt-5.6-terra"),
        ("ad", "gpt-5.6-terra"),
        ("transition", "gpt-5.6-luna"),
    ],
)
async def test_openai_fallback_routes_by_caller_role(config, state, caller, expected_model):
    config.super_italian_mode = True
    """Balanced: creative OpenAI fallback is Terra; fast stays on Luna."""
    config.openai_api_key = "openai-key"
    openai_client = _mock_openai_response(json.dumps({"ok": True}))
    mock_client = MagicMock()
    mock_client.messages = MagicMock()
    mock_client.messages.create = AsyncMock(side_effect=Exception("anthropic invalid"))
    mock_cls = MagicMock(return_value=mock_client)

    with (
        patch("mammamiradio.hosts.scriptwriter._anthropic_client", None),
        patch("mammamiradio.hosts.scriptwriter._openai_client", None),
        patch("mammamiradio.hosts.scriptwriter.anthropic.AsyncAnthropic", mock_cls),
        patch("mammamiradio.hosts.scriptwriter._get_openai_client", return_value=openai_client),
    ):
        await scriptwriter_module._generate_json_response(
            prompt="Return JSON.",
            config=config,
            state=state,
            model=resolve_model(config.models, caller, "anthropic"),
            max_tokens=100,
            caller=caller,
        )

    call_kwargs = openai_client.chat.completions.create.call_args.kwargs
    assert call_kwargs["model"] == expected_model


@pytest.mark.asyncio
async def test_openai_fallback_logs_structured_event(config, state, caplog):
    config.super_italian_mode = True
    """OpenAI fallback emits a structured 'openai_script_fallback' log event with eval-ready fields."""
    import logging

    config.openai_api_key = "openai-key"
    host_name = config.hosts[0].name
    openai_client = _mock_openai_response(json.dumps({"lines": [{"host": host_name, "text": "hi"}], "new_joke": None}))
    mock_client = MagicMock()
    mock_client.messages = MagicMock()
    mock_client.messages.create = AsyncMock(side_effect=Exception("anthropic 500"))
    mock_cls = MagicMock(return_value=mock_client)

    with (
        caplog.at_level(logging.INFO, logger="mammamiradio.hosts.scriptwriter"),
        patch("mammamiradio.hosts.scriptwriter._anthropic_client", None),
        patch("mammamiradio.hosts.scriptwriter._openai_client", None),
        patch("mammamiradio.hosts.scriptwriter.anthropic.AsyncAnthropic", mock_cls),
        patch("mammamiradio.hosts.scriptwriter._get_openai_client", return_value=openai_client),
    ):
        await write_banter(state, config)

    fallback_records = [r for r in caplog.records if getattr(r, "event", None) == "openai_script_call"]
    assert fallback_records, "expected at least one openai_script_call log record"
    record = fallback_records[-1]
    assert record.model == "gpt-5.6-terra"
    assert record.caller == "banter"
    assert record.fallback_reason == "anthropic_exception"
    assert record.json_ok is True
    assert isinstance(record.latency_ms, int)
    assert record.prompt_tokens == 11
    assert record.completion_tokens == 7
    switch_records = [r for r in caplog.records if getattr(r, "event", None) == "provider_switch_event"]
    assert switch_records == []
    assert state.runtime_provider_state["script_provider"]["current_provider"] == "openai"
    assert state.runtime_provider_state["script_provider"]["current_reason"] == "anthropic_exception"
    assert state.runtime_provider_state["script_provider"]["last_switch_timestamp"] is None
    assert list(state.runtime_events) == []


@pytest.mark.asyncio
async def test_anthropic_max_tokens_truncation_is_labelled_honestly(config, state, caplog):
    config.super_italian_mode = True
    """A truncated Anthropic response (stop_reason=max_tokens + unterminated JSON)
    is reported as 'anthropic_max_tokens_truncated', not a generic JSONDecodeError,
    while still falling back to OpenAI so the listener gets banter. With the
    escalation retry, truncation now consumes TWO Anthropic attempts (base +
    escalated) before OpenAI — and the OpenAI floor inherits the escalated budget."""
    import logging

    from mammamiradio.hosts.scriptwriter import (
        _ANTHROPIC_MAX_TOKENS_ESCALATION_FACTOR,
        _BANTER_MAX_TOKENS,
        _OPENAI_REASONING_HEADROOM,
    )

    config.anthropic_api_key = "anthropic-key"
    config.openai_api_key = "openai-key"
    host_name = config.hosts[0].name
    openai_client = _mock_openai_response(json.dumps({"lines": [{"host": host_name, "text": "hi"}], "new_joke": None}))

    # Anthropic returns JSON cut off mid-string with stop_reason="max_tokens" —
    # on BOTH attempts (base and escalated), so the fallback chain completes.
    mock_usage = MagicMock()
    mock_usage.input_tokens = 50
    mock_usage.output_tokens = 300
    mock_content = MagicMock()
    mock_content.text = '{"lines": [{"host": "Marco", "text": "Ciao a tutti, oggi'
    mock_response = MagicMock()
    mock_response.content = [mock_content]
    mock_response.usage = mock_usage
    mock_response.stop_reason = "max_tokens"
    mock_client = MagicMock()
    mock_client.messages = MagicMock()
    mock_client.messages.create = AsyncMock(side_effect=[mock_response, mock_response])
    mock_cls = MagicMock(return_value=mock_client)

    with (
        caplog.at_level(logging.INFO, logger="mammamiradio.hosts.scriptwriter"),
        patch("mammamiradio.hosts.scriptwriter._anthropic_client", None),
        patch("mammamiradio.hosts.scriptwriter._openai_client", None),
        patch("mammamiradio.hosts.scriptwriter.anthropic.AsyncAnthropic", mock_cls),
        patch("mammamiradio.hosts.scriptwriter._get_openai_client", return_value=openai_client),
    ):
        await write_banter(state, config)

    # Base attempt + one escalated retry, with the escalated max_tokens budget.
    assert mock_client.messages.create.call_count == 2
    escalated = round(_BANTER_MAX_TOKENS * _ANTHROPIC_MAX_TOKENS_ESCALATION_FACTOR)
    assert mock_client.messages.create.call_args_list[0].kwargs["max_tokens"] == _BANTER_MAX_TOKENS
    assert mock_client.messages.create.call_args_list[1].kwargs["max_tokens"] == escalated

    fallback_records = [r for r in caplog.records if getattr(r, "event", None) == "openai_script_call"]
    assert fallback_records, "expected an openai_script_call after Anthropic truncation"
    assert fallback_records[-1].fallback_reason == "anthropic_max_tokens_truncated"

    switch_records = [r for r in caplog.records if getattr(r, "event", None) == "provider_switch_event"]
    assert switch_records == []
    assert state.runtime_provider_state["script_provider"]["current_reason"] == "anthropic_max_tokens_truncated"
    assert state.runtime_provider_state["script_provider"]["last_switch_timestamp"] is None
    # Illusion preserved: listener still gets banter via the OpenAI fallback —
    # whose visible floor inherits the ESCALATED budget, not the original.
    assert state.runtime_provider_state["script_provider"]["current_provider"] == "openai"
    oa_kwargs = openai_client.chat.completions.create.call_args.kwargs
    assert oa_kwargs["max_completion_tokens"] == escalated + _OPENAI_REASONING_HEADROOM


@pytest.mark.asyncio
@pytest.mark.parametrize("content_shape", ["empty", "thinking_only"])
async def test_anthropic_max_tokens_empty_content_is_labelled_honestly(config, state, caplog, content_shape):
    """A max_tokens cut that returns NO text blocks — an empty content list, or a
    thinking-capable model cut mid-thinking (content holds only a thinking block) —
    raises IndexError in _anthropic_text and is still recognized as truncation:
    stop_reason is read before text extraction."""
    config.super_italian_mode = True
    import logging

    config.anthropic_api_key = "anthropic-key"
    config.openai_api_key = "openai-key"
    host_name = config.hosts[0].name
    openai_client = _mock_openai_response(json.dumps({"lines": [{"host": host_name, "text": "hi"}], "new_joke": None}))

    mock_usage = MagicMock()
    mock_usage.input_tokens = 50
    mock_usage.output_tokens = 300
    mock_response = MagicMock()
    if content_shape == "empty":
        mock_response.content = []  # no blocks at all: _anthropic_text raises IndexError
    else:
        mock_response.content = [MagicMock(spec=["thinking", "type"])]  # thinking-only, no text block
    mock_response.usage = mock_usage
    mock_response.stop_reason = "max_tokens"
    mock_client = MagicMock()
    mock_client.messages = MagicMock()
    # Truncated on BOTH attempts (base + escalated retry) before OpenAI runs.
    mock_client.messages.create = AsyncMock(side_effect=[mock_response, mock_response])
    mock_cls = MagicMock(return_value=mock_client)

    with (
        caplog.at_level(logging.INFO, logger="mammamiradio.hosts.scriptwriter"),
        patch("mammamiradio.hosts.scriptwriter._anthropic_client", None),
        patch("mammamiradio.hosts.scriptwriter._openai_client", None),
        patch("mammamiradio.hosts.scriptwriter.anthropic.AsyncAnthropic", mock_cls),
        patch("mammamiradio.hosts.scriptwriter._get_openai_client", return_value=openai_client),
    ):
        await write_banter(state, config)

    assert mock_client.messages.create.call_count == 2
    fallback_records = [r for r in caplog.records if getattr(r, "event", None) == "openai_script_call"]
    assert fallback_records, "expected an openai_script_call after empty-content truncation"
    assert fallback_records[-1].fallback_reason == "anthropic_max_tokens_truncated"
    assert state.runtime_provider_state["script_provider"]["current_provider"] == "openai"


def _truncated_anthropic_response(*, input_tokens: int = 50, output_tokens: int = 300):
    """One Anthropic response cut off at max_tokens mid-JSON."""
    mock_usage = MagicMock()
    mock_usage.input_tokens = input_tokens
    mock_usage.output_tokens = output_tokens
    mock_content = MagicMock()
    mock_content.text = '{"lines": [{"host": "Marco", "text": "Ciao a tutti, oggi'
    mock_response = MagicMock()
    mock_response.content = [mock_content]
    mock_response.usage = mock_usage
    mock_response.stop_reason = "max_tokens"
    return mock_response


def _good_anthropic_response(text: str, *, input_tokens: int = 60, output_tokens: int = 700):
    """One complete Anthropic response with the given body text."""
    mock_usage = MagicMock()
    mock_usage.input_tokens = input_tokens
    mock_usage.output_tokens = output_tokens
    mock_content = MagicMock()
    mock_content.text = text
    mock_response = MagicMock()
    mock_response.content = [mock_content]
    mock_response.usage = mock_usage
    mock_response.stop_reason = "end_turn"
    return mock_response


def test_attempt_timeout_scales_with_budget():
    """Escalated budgets need proportionally more wall clock: opus emits ~50-70
    tok/s, so a 4200-token retry inside a fixed 45s would die by TimeoutError —
    the escalation mechanism would be dead on arrival. Lock the scaling contract."""
    from mammamiradio.hosts.scriptwriter import _attempt_timeout

    assert _attempt_timeout(1200) == 45.0
    assert _attempt_timeout(2400) == 90.0
    assert _attempt_timeout(4200) == 120.0  # capped
    assert _attempt_timeout(100) == 45.0  # floored


def test_banter_max_tokens_floor_guard():
    """600 tokens truncated banter pre-v2.8.0; 1200 truncated it again 2026-07
    once the output contract grew. A future 'optimization' must not silently
    shrink the floor — this guard pins it; the reliability guards are the
    escalation-retry tests."""
    from mammamiradio.hosts.scriptwriter import _BANTER_MAX_TOKENS

    assert _BANTER_MAX_TOKENS >= 2000


@pytest.mark.asyncio
async def test_anthropic_max_tokens_escalation_retry_succeeds(config, state, caplog):
    """The core of the fix: a truncated banter retries ONCE against Anthropic
    with an escalated budget and, on success, airs REAL banter — no OpenAI
    fallback, no stock copy. Also locks the attempt-row honesty contract: the
    non-final attempt's ledger row says 'retrying', not 'fell back', and carries
    the REAL token spend (record_llm_usage already billed it)."""
    import logging

    import mammamiradio.hosts.scriptwriter as sw
    from mammamiradio.hosts.scriptwriter import (
        _ANTHROPIC_MAX_TOKENS_ESCALATION_FACTOR,
        _BANTER_MAX_TOKENS,
    )

    config.anthropic_api_key = "anthropic-key"
    config.openai_api_key = "openai-key"
    host_name = config.hosts[0].name
    good = _good_anthropic_response(
        json.dumps({"lines": [{"host": host_name, "text": "The win is ours, amici!"}], "new_joke": None})
    )
    mock_client = MagicMock()
    mock_client.messages = MagicMock()
    mock_client.messages.create = AsyncMock(side_effect=[_truncated_anthropic_response(), good])
    mock_cls = MagicMock(return_value=mock_client)
    openai_client_factory = MagicMock()

    with (
        caplog.at_level(logging.INFO, logger="mammamiradio.hosts.scriptwriter"),
        patch("mammamiradio.hosts.scriptwriter._anthropic_client", None),
        patch("mammamiradio.hosts.scriptwriter.anthropic.AsyncAnthropic", mock_cls),
        patch("mammamiradio.hosts.scriptwriter._get_openai_client", openai_client_factory),
        patch.object(sw, "_emit_llm_call", wraps=sw._emit_llm_call) as emit_spy,
    ):
        lines, _commit = await write_banter(state, config)

    # Two Anthropic attempts, escalated budget on the second, real banter out.
    assert mock_client.messages.create.call_count == 2
    escalated = round(_BANTER_MAX_TOKENS * _ANTHROPIC_MAX_TOKENS_ESCALATION_FACTOR)
    assert mock_client.messages.create.call_args_list[1].kwargs["max_tokens"] == escalated
    assert any(text == "The win is ours, amici!" for _host, text in lines)
    # OpenAI never entered the picture.
    openai_client_factory.assert_not_called()
    assert "Anthropic escalation retry succeeded" in caplog.text

    # Attempt-row honesty: first row is a 'retrying' row with real spend and
    # openai_fallback=False; the final row is the successful second attempt.
    attempt_rows = [c.kwargs for c in emit_spy.call_args_list if c.kwargs.get("provider") == "anthropic"]
    assert attempt_rows[0]["ok"] is False
    assert attempt_rows[0]["fallback_reason"] == "anthropic_max_tokens_truncated_retrying"
    assert attempt_rows[0]["openai_fallback"] is False
    assert attempt_rows[0]["input_tokens"] == 50
    assert attempt_rows[0]["output_tokens"] == 300
    assert attempt_rows[-1]["ok"] is True

    # Cost-counter correctness: BOTH paid attempts are recorded.
    expected_model = resolve_model(config.models, "banter", "anthropic")
    assert state.api_tokens_by_model[expected_model]["input"] == 50 + 60
    assert state.api_tokens_by_model[expected_model]["output"] == 300 + 700
    assert state.api_calls_by_category["script_banter"] == 2


@pytest.mark.asyncio
async def test_anthropic_truncation_without_openai_key_still_retries(config, state):
    """An Anthropic-only install (a supported tier — no OpenAI key) must still
    get its escalated retry: the retry decision runs BEFORE the no-OpenAI-key
    raise. Naively reusing the old ordering made the mechanism dead for exactly
    the configuration that has no other fallback."""
    config.super_italian_mode = True
    config.anthropic_api_key = "anthropic-key"
    config.openai_api_key = ""
    host_name = config.hosts[0].name
    good = _good_anthropic_response(
        json.dumps({"lines": [{"host": host_name, "text": "Solo Anthropic vince."}], "new_joke": None})
    )
    mock_client = MagicMock()
    mock_client.messages = MagicMock()
    mock_client.messages.create = AsyncMock(side_effect=[_truncated_anthropic_response(), good])
    mock_cls = MagicMock(return_value=mock_client)

    with (
        patch("mammamiradio.hosts.scriptwriter._anthropic_client", None),
        patch("mammamiradio.hosts.scriptwriter.anthropic.AsyncAnthropic", mock_cls),
    ):
        lines, _commit = await write_banter(state, config)

    assert mock_client.messages.create.call_count == 2
    assert any(text == "Solo Anthropic vince." for _host, text in lines)


@pytest.mark.asyncio
async def test_circuit_tripped_between_attempts_stops_retry(config, state):
    config.super_italian_mode = True
    """A sibling task can trip the auth circuit between our attempts. The
    per-attempt blocked re-check must BREAK to OpenAI, not run a second
    Anthropic attempt against a provider the circuit just declared down.
    (The trip must land AFTER attempt 1's receipt processing — a response
    receipt deliberately clears the block, because receipt proves provider
    health — so it's injected via the attempt's failure-telemetry hook, the
    last step before the retry decision.)"""
    import mammamiradio.hosts.scriptwriter as sw

    config.anthropic_api_key = "anthropic-key"
    config.openai_api_key = "openai-key"
    host_name = config.hosts[0].name
    openai_client = _mock_openai_response(json.dumps({"lines": [{"host": host_name, "text": "hi"}], "new_joke": None}))

    mock_client = MagicMock()
    mock_client.messages = MagicMock()
    mock_client.messages.create = AsyncMock(return_value=_truncated_anthropic_response())
    mock_cls = MagicMock(return_value=mock_client)

    original_emit = sw._emit_llm_call

    def _emit_then_trip(*args, **kwargs):
        original_emit(*args, **kwargs)
        if kwargs.get("provider") == "anthropic" and kwargs.get("ok") is False:
            sw._anthropic_auth_blocked_key = config.anthropic_api_key
            sw._anthropic_auth_blocked_until = float("inf")

    with (
        patch("mammamiradio.hosts.scriptwriter._anthropic_client", None),
        patch("mammamiradio.hosts.scriptwriter._openai_client", None),
        patch("mammamiradio.hosts.scriptwriter.anthropic.AsyncAnthropic", mock_cls),
        patch("mammamiradio.hosts.scriptwriter._get_openai_client", return_value=openai_client),
        patch.object(sw, "_emit_llm_call", side_effect=_emit_then_trip),
    ):
        await write_banter(state, config)

    # Only the first Anthropic attempt ran; the escalation was abandoned.
    assert mock_client.messages.create.call_count == 1
    openai_client.chat.completions.create.assert_called()


@pytest.mark.asyncio
async def test_total_deadline_skips_escalation(config, state):
    """Past the total generation deadline the escalations are skipped — but the
    BASE OpenAI fallback still runs, so the existing rescue ladder never
    shrinks. The deadline bounds only the NEW mechanism."""
    config.super_italian_mode = True
    import mammamiradio.hosts.scriptwriter as sw
    from mammamiradio.hosts.scriptwriter import _BANTER_MAX_TOKENS, _OPENAI_REASONING_HEADROOM

    config.anthropic_api_key = "anthropic-key"
    config.openai_api_key = "openai-key"
    host_name = config.hosts[0].name
    openai_client = _mock_openai_response(json.dumps({"lines": [{"host": host_name, "text": "hi"}], "new_joke": None}))
    mock_client = MagicMock()
    mock_client.messages = MagicMock()
    mock_client.messages.create = AsyncMock(return_value=_truncated_anthropic_response())
    mock_cls = MagicMock(return_value=mock_client)

    with (
        patch("mammamiradio.hosts.scriptwriter._anthropic_client", None),
        patch("mammamiradio.hosts.scriptwriter._openai_client", None),
        patch("mammamiradio.hosts.scriptwriter.anthropic.AsyncAnthropic", mock_cls),
        patch("mammamiradio.hosts.scriptwriter._get_openai_client", return_value=openai_client),
        patch.object(sw, "_SCRIPT_TOTAL_DEADLINE", -1.0),
    ):
        await write_banter(state, config)

    # Deadline already exceeded at entry: no Anthropic escalation...
    assert mock_client.messages.create.call_count == 1
    # ...and the OpenAI base fallback ran at the truncation-exhausted floor
    # (base budget — never escalated, so the floor equals the caller budget).
    oa_kwargs = openai_client.chat.completions.create.call_args.kwargs
    assert oa_kwargs["max_completion_tokens"] == _BANTER_MAX_TOKENS + _OPENAI_REASONING_HEADROOM


@pytest.mark.asyncio
async def test_anthropic_non_truncation_error_skips_escalation_retry(config, state):
    """Only a max_tokens truncation earns a retry. A generic provider error
    (timeout, network, 4xx) takes the existing single-attempt fallback path —
    exactly one Anthropic call, then OpenAI."""
    config.super_italian_mode = True
    config.anthropic_api_key = "anthropic-key"
    config.openai_api_key = "openai-key"
    host_name = config.hosts[0].name
    openai_client = _mock_openai_response(json.dumps({"lines": [{"host": host_name, "text": "hi"}], "new_joke": None}))
    mock_client = MagicMock()
    mock_client.messages = MagicMock()
    mock_client.messages.create = AsyncMock(side_effect=Exception("boom"))
    mock_cls = MagicMock(return_value=mock_client)

    with (
        patch("mammamiradio.hosts.scriptwriter._anthropic_client", None),
        patch("mammamiradio.hosts.scriptwriter._openai_client", None),
        patch("mammamiradio.hosts.scriptwriter.anthropic.AsyncAnthropic", mock_cls),
        patch("mammamiradio.hosts.scriptwriter._get_openai_client", return_value=openai_client),
    ):
        await write_banter(state, config)

    assert mock_client.messages.create.call_count == 1
    openai_client.chat.completions.create.assert_called()


@pytest.mark.asyncio
async def test_openai_empty_completion_retries_with_bigger_budget(config, state):
    """The OTHER half of the live incident: on an OpenAI-only install a
    gpt-5.x reasoning model can return an EMPTY completion (hidden reasoning
    tokens starving the visible JSON — finish_reason='length'). One escalated
    retry with a bigger visible budget must recover real banter instead of
    degrading to stock copy."""
    config.super_italian_mode = True
    from mammamiradio.hosts.scriptwriter import (
        _ANTHROPIC_MAX_TOKENS_ESCALATION_FACTOR,
        _BANTER_MAX_TOKENS,
        _OPENAI_REASONING_HEADROOM,
    )

    config.anthropic_api_key = ""
    config.openai_api_key = "openai-key"
    host_name = config.hosts[0].name
    empty = _openai_completion("", finish_reason="length", completion_tokens=_BANTER_MAX_TOKENS)
    good = _openai_completion(json.dumps({"lines": [{"host": host_name, "text": "Ripresa!"}], "new_joke": None}))
    openai_client = MagicMock()
    openai_client.chat = MagicMock()
    openai_client.chat.completions = MagicMock()
    openai_client.chat.completions.create = MagicMock(side_effect=[empty, good])

    with (
        patch("mammamiradio.hosts.scriptwriter._openai_client", None),
        patch("mammamiradio.hosts.scriptwriter._get_openai_client", return_value=openai_client),
    ):
        lines, _commit = await write_banter(state, config)

    assert openai_client.chat.completions.create.call_count == 2
    escalated = round(_BANTER_MAX_TOKENS * _ANTHROPIC_MAX_TOKENS_ESCALATION_FACTOR)
    second_kwargs = openai_client.chat.completions.create.call_args_list[1].kwargs
    assert second_kwargs["max_completion_tokens"] == escalated + _OPENAI_REASONING_HEADROOM
    # The escalated attempt's SDK timeout scales with its own bigger cap.
    from mammamiradio.hosts.scriptwriter import _attempt_timeout

    assert second_kwargs["timeout"] == _attempt_timeout(escalated + _OPENAI_REASONING_HEADROOM)
    assert any(text == "Ripresa!" for _host, text in lines)


@pytest.mark.asyncio
@pytest.mark.parametrize("terminal_reason", ["stop", "content_filter"])
async def test_openai_empty_with_terminal_finish_reason_does_not_retry(config, state, terminal_reason):
    config.super_italian_mode = True
    """An empty completion with finish_reason='stop' (finished on purpose) or
    'content_filter' (refusal) is an outcome a bigger budget cannot fix — no
    escalated retry is spent; the stock-copy fallback takes over immediately."""
    config.anthropic_api_key = ""
    config.openai_api_key = "openai-key"
    empty = _openai_completion("", finish_reason=terminal_reason)
    openai_client = MagicMock()
    openai_client.chat = MagicMock()
    openai_client.chat.completions = MagicMock()
    openai_client.chat.completions.create = MagicMock(return_value=empty)

    with (
        patch("mammamiradio.hosts.scriptwriter._openai_client", None),
        patch("mammamiradio.hosts.scriptwriter._get_openai_client", return_value=openai_client),
    ):
        lines, _commit = await write_banter(state, config)

    assert openai_client.chat.completions.create.call_count == 1
    # Stock copy aired (write_banter's catch) — never dead air.
    assert lines


@pytest.mark.asyncio
async def test_openai_partial_json_with_length_finish_reason_retries(config, state):
    """finish_reason='length' with NON-empty partial JSON must also trigger the
    escalated retry — the gate is 'cut at the cap', not 'came back empty'.
    Guards against narrowing the gate to empty-only, which would pass the rest
    of the suite while re-breaking the truncated-partial case."""
    config.super_italian_mode = True
    from mammamiradio.hosts.scriptwriter import (
        _ANTHROPIC_MAX_TOKENS_ESCALATION_FACTOR,
        _BANTER_MAX_TOKENS,
        _OPENAI_REASONING_HEADROOM,
    )

    config.anthropic_api_key = ""
    config.openai_api_key = "openai-key"
    host_name = config.hosts[0].name
    partial = _openai_completion('{"lines": [{"ho', finish_reason="length")
    good = _openai_completion(json.dumps({"lines": [{"host": host_name, "text": "Completo!"}], "new_joke": None}))
    openai_client = MagicMock()
    openai_client.chat = MagicMock()
    openai_client.chat.completions = MagicMock()
    openai_client.chat.completions.create = MagicMock(side_effect=[partial, good])

    with (
        patch("mammamiradio.hosts.scriptwriter._openai_client", None),
        patch("mammamiradio.hosts.scriptwriter._get_openai_client", return_value=openai_client),
    ):
        lines, _commit = await write_banter(state, config)

    assert openai_client.chat.completions.create.call_count == 2
    escalated = round(_BANTER_MAX_TOKENS * _ANTHROPIC_MAX_TOKENS_ESCALATION_FACTOR)
    assert (
        openai_client.chat.completions.create.call_args_list[1].kwargs["max_completion_tokens"]
        == escalated + _OPENAI_REASONING_HEADROOM
    )
    assert any(text == "Completo!" for _host, text in lines)


@pytest.mark.asyncio
async def test_openai_empty_with_no_finish_reason_retries(config, state):
    """An empty completion with finish_reason=None (SDK/edge shapes) is NOT a
    provable refusal — it gets the escalated retry."""
    config.super_italian_mode = True
    config.anthropic_api_key = ""
    config.openai_api_key = "openai-key"
    host_name = config.hosts[0].name
    empty = _openai_completion("", finish_reason=None)  # type: ignore[arg-type]
    good = _openai_completion(json.dumps({"lines": [{"host": host_name, "text": "Ci sono."}], "new_joke": None}))
    openai_client = MagicMock()
    openai_client.chat = MagicMock()
    openai_client.chat.completions = MagicMock()
    openai_client.chat.completions.create = MagicMock(side_effect=[empty, good])

    with (
        patch("mammamiradio.hosts.scriptwriter._openai_client", None),
        patch("mammamiradio.hosts.scriptwriter._get_openai_client", return_value=openai_client),
    ):
        lines, _commit = await write_banter(state, config)

    assert openai_client.chat.completions.create.call_count == 2
    assert any(text == "Ci sono." for _host, text in lines)


@pytest.mark.asyncio
async def test_openai_both_attempts_empty_falls_to_stock_copy(config, state):
    config.super_italian_mode = True
    """Both OpenAI attempts cut at the cap → loop exhausts → stock copy airs,
    and the failed attempt leaves an honest openai_empty_or_length ledger row."""
    import mammamiradio.hosts.scriptwriter as sw

    config.anthropic_api_key = ""
    config.openai_api_key = "openai-key"
    empty = _openai_completion("", finish_reason="length")
    openai_client = MagicMock()
    openai_client.chat = MagicMock()
    openai_client.chat.completions = MagicMock()
    openai_client.chat.completions.create = MagicMock(side_effect=[empty, empty])

    with (
        patch("mammamiradio.hosts.scriptwriter._openai_client", None),
        patch("mammamiradio.hosts.scriptwriter._get_openai_client", return_value=openai_client),
        patch.object(sw, "_emit_llm_call", wraps=sw._emit_llm_call) as emit_spy,
    ):
        lines, _commit = await write_banter(state, config)

    assert openai_client.chat.completions.create.call_count == 2
    assert lines  # stock copy — never dead air
    retry_rows = [
        c.kwargs for c in emit_spy.call_args_list if c.kwargs.get("fallback_reason") == "openai_empty_or_length"
    ]
    assert retry_rows and retry_rows[0]["ok"] is False


@pytest.mark.asyncio
async def test_openai_deadline_skips_escalation_but_base_runs(config, state):
    config.super_italian_mode = True
    """Past the total deadline the OpenAI escalation is skipped but the BASE
    fallback attempt still runs (floored at 45s) — the rescue ladder never
    shrinks, the deadline only bounds the new mechanism's tail."""
    import mammamiradio.hosts.scriptwriter as sw

    config.anthropic_api_key = ""
    config.openai_api_key = "openai-key"
    empty = _openai_completion("", finish_reason="length")
    openai_client = MagicMock()
    openai_client.chat = MagicMock()
    openai_client.chat.completions = MagicMock()
    openai_client.chat.completions.create = MagicMock(return_value=empty)

    with (
        patch("mammamiradio.hosts.scriptwriter._openai_client", None),
        patch("mammamiradio.hosts.scriptwriter._get_openai_client", return_value=openai_client),
        patch.object(sw, "_SCRIPT_TOTAL_DEADLINE", -1.0),
    ):
        lines, _commit = await write_banter(state, config)

    assert openai_client.chat.completions.create.call_count == 1
    assert openai_client.chat.completions.create.call_args.kwargs["timeout"] == 45.0
    assert lines


@pytest.mark.asyncio
async def test_anthropic_only_both_truncated_falls_to_stock_copy(config, state):
    config.super_italian_mode = True
    """The Anthropic-only tier's terminal floor: base + escalated attempts both
    truncate, no OpenAI key → the truncation error reaches write_banter's catch
    and stock copy airs. Two calls prove the retry ran before the terminal raise."""
    config.anthropic_api_key = "anthropic-key"
    config.openai_api_key = ""
    mock_client = MagicMock()
    mock_client.messages = MagicMock()
    mock_client.messages.create = AsyncMock(
        side_effect=[_truncated_anthropic_response(), _truncated_anthropic_response()]
    )
    mock_cls = MagicMock(return_value=mock_client)

    with (
        patch("mammamiradio.hosts.scriptwriter._anthropic_client", None),
        patch("mammamiradio.hosts.scriptwriter.anthropic.AsyncAnthropic", mock_cls),
    ):
        lines, _commit = await write_banter(state, config)

    assert mock_client.messages.create.call_count == 2
    assert lines  # stock copy — never dead air


@pytest.mark.asyncio
async def test_truncation_then_generic_error_keeps_escalated_openai_floor(config, state):
    """Attempt 0 truncated (content proven long), attempt 1 dies on a DIFFERENT
    error → the OpenAI floor must still inherit the ESCALATED budget, not the
    base — otherwise the fallback re-runs the exact starved-floor failure the
    incident showed."""
    config.super_italian_mode = True
    from mammamiradio.hosts.scriptwriter import (
        _ANTHROPIC_MAX_TOKENS_ESCALATION_FACTOR,
        _BANTER_MAX_TOKENS,
        _OPENAI_REASONING_HEADROOM,
    )

    config.anthropic_api_key = "anthropic-key"
    config.openai_api_key = "openai-key"
    host_name = config.hosts[0].name
    openai_client = _mock_openai_response(json.dumps({"lines": [{"host": host_name, "text": "hi"}], "new_joke": None}))
    mock_client = MagicMock()
    mock_client.messages = MagicMock()
    mock_client.messages.create = AsyncMock(side_effect=[_truncated_anthropic_response(), Exception("boom")])
    mock_cls = MagicMock(return_value=mock_client)

    with (
        patch("mammamiradio.hosts.scriptwriter._anthropic_client", None),
        patch("mammamiradio.hosts.scriptwriter._openai_client", None),
        patch("mammamiradio.hosts.scriptwriter.anthropic.AsyncAnthropic", mock_cls),
        patch("mammamiradio.hosts.scriptwriter._get_openai_client", return_value=openai_client),
    ):
        await write_banter(state, config)

    assert mock_client.messages.create.call_count == 2
    escalated = round(_BANTER_MAX_TOKENS * _ANTHROPIC_MAX_TOKENS_ESCALATION_FACTOR)
    oa_kwargs = openai_client.chat.completions.create.call_args.kwargs
    assert oa_kwargs["max_completion_tokens"] == escalated + _OPENAI_REASONING_HEADROOM


def test_warn_budget_pressure_thresholds(caplog):
    """The tripwire fires at >=80% of budget and never raises on non-numeric
    telemetry values (best-effort usage data can be absent or mocked)."""
    import logging

    from mammamiradio.hosts.scriptwriter import _warn_budget_pressure

    with caplog.at_level(logging.WARNING, logger="mammamiradio.hosts.scriptwriter"):
        _warn_budget_pressure(960, 1200, "banter")  # exactly 80%
        _warn_budget_pressure(959, 1200, "banter")  # just under — silent
        _warn_budget_pressure(MagicMock(), 1200, "banter")  # non-int — no raise
        _warn_budget_pressure(100, MagicMock(), "banter")  # non-int — no raise
    pressure_warnings = [r for r in caplog.records if "budget pressure" in r.getMessage()]
    assert len(pressure_warnings) == 1
    assert "960/1200" in pressure_warnings[0].getMessage()


@pytest.mark.asyncio
async def test_transition_caller_escalates_too(config, state):
    config.super_italian_mode = True
    """The mechanism is generic across callers: a truncated 100-token
    transition retries at round(100 * factor) — cheap, fast, and equally valid."""
    from mammamiradio.hosts.scriptwriter import (
        _ANTHROPIC_MAX_TOKENS_ESCALATION_FACTOR,
        _generate_json_response,
    )

    config.anthropic_api_key = "anthropic-key"
    config.openai_api_key = ""
    good = _good_anthropic_response(json.dumps({"ok": True}), input_tokens=10, output_tokens=90)
    mock_client = MagicMock()
    mock_client.messages = MagicMock()
    mock_client.messages.create = AsyncMock(side_effect=[_truncated_anthropic_response(), good])
    mock_cls = MagicMock(return_value=mock_client)

    with (
        patch("mammamiradio.hosts.scriptwriter._anthropic_client", None),
        patch("mammamiradio.hosts.scriptwriter.anthropic.AsyncAnthropic", mock_cls),
    ):
        parsed = await _generate_json_response(
            prompt="p", config=config, state=state, model="claude-test", max_tokens=100, caller="transition"
        )

    assert parsed == {"ok": True}
    assert mock_client.messages.create.call_count == 2
    expected = round(100 * _ANTHROPIC_MAX_TOKENS_ESCALATION_FACTOR)
    assert mock_client.messages.create.call_args_list[1].kwargs["max_tokens"] == expected


@pytest.mark.asyncio
async def test_write_banter_populates_api_tokens_by_model(config, state):
    """End-to-end: a successful Anthropic banter call records tokens under the
    resolved model id, so the model-aware cost counter prices the right model."""
    config.super_italian_mode = True
    config.anthropic_api_key = "test-key"
    host_name = config.hosts[0].name
    mock_usage = MagicMock()
    mock_usage.input_tokens = 123
    mock_usage.output_tokens = 456
    mock_content = MagicMock()
    mock_content.text = json.dumps({"lines": [{"host": host_name, "text": "Ciao!"}], "new_joke": None})
    mock_response = MagicMock()
    mock_response.content = [mock_content]
    mock_response.usage = mock_usage
    mock_client = MagicMock()
    mock_client.messages = MagicMock()
    mock_client.messages.create = AsyncMock(return_value=mock_response)
    mock_cls = MagicMock(return_value=mock_client)

    expected_model = resolve_model(config.models, "banter", "anthropic")
    with (
        patch("mammamiradio.hosts.scriptwriter._anthropic_client", None),
        patch("mammamiradio.hosts.scriptwriter.anthropic.AsyncAnthropic", mock_cls),
    ):
        await write_banter(state, config)

    assert expected_model in state.api_tokens_by_model
    assert state.api_tokens_by_model[expected_model]["input"] == 123
    assert state.api_tokens_by_model[expected_model]["output"] == 456
    assert state.api_calls_by_category["script_banter"] == 1
    assert state.api_tokens_by_category_model["script_banter"][expected_model]["input"] == 123
    assert state.api_tokens_by_category_model["script_banter"][expected_model]["output"] == 456


@pytest.mark.asyncio
async def test_generate_json_response_submission_guard_blocks_all_provider_calls(config, state):
    from mammamiradio.hosts.scriptwriter import _generate_json_response

    config.openai_api_key = "openai-key"
    anthropic_client = MagicMock()
    anthropic_client.messages = MagicMock()
    anthropic_client.messages.create = AsyncMock()
    openai_client = _mock_openai_response(json.dumps({"ok": True}))

    with (
        patch("mammamiradio.hosts.scriptwriter._openai_client", None),
        patch("mammamiradio.hosts.scriptwriter._get_client", return_value=anthropic_client) as get_anthropic,
        patch("mammamiradio.hosts.scriptwriter._get_openai_client", return_value=openai_client) as get_openai,
        pytest.raises(RuntimeError, match="submission revoked"),
    ):
        await _generate_json_response(
            prompt="private Home context",
            config=config,
            state=state,
            model="claude-test",
            max_tokens=100,
            caller="banter",
            submission_guard=lambda: False,
        )

    get_anthropic.assert_not_called()
    anthropic_client.messages.create.assert_not_awaited()
    get_openai.assert_not_called()
    openai_client.chat.completions.create.assert_not_called()


@pytest.mark.asyncio
async def test_generate_json_response_rechecks_submission_guard_before_openai_fallback(config, state):
    from mammamiradio.hosts.scriptwriter import _generate_json_response

    config.openai_api_key = "openai-key"
    anthropic_client = MagicMock()
    anthropic_client.messages = MagicMock()
    anthropic_client.messages.create = AsyncMock(return_value=_good_anthropic_response("not-json"))
    anthropic_client.with_options.return_value = anthropic_client
    openai_client = _mock_openai_response(json.dumps({"ok": "fallback"}))
    guard = MagicMock(side_effect=[True, False])

    with (
        patch("mammamiradio.hosts.scriptwriter._openai_client", None),
        patch("mammamiradio.hosts.scriptwriter._get_client", return_value=anthropic_client),
        patch("mammamiradio.hosts.scriptwriter._get_openai_client", return_value=openai_client),
        pytest.raises(RuntimeError, match="submission revoked"),
    ):
        await _generate_json_response(
            prompt="private Home context",
            config=config,
            state=state,
            model="claude-test",
            max_tokens=100,
            caller="banter",
            submission_guard=guard,
        )

    assert guard.call_count == 2
    anthropic_client.messages.create.assert_awaited_once()
    openai_client.chat.completions.create.assert_not_called()


@pytest.mark.asyncio
async def test_generate_json_response_rechecks_submission_guard_before_anthropic_retry(config, state):
    from mammamiradio.hosts.scriptwriter import _generate_json_response

    config.openai_api_key = ""
    anthropic_client = MagicMock()
    anthropic_client.messages = MagicMock()
    anthropic_client.messages.create = AsyncMock(return_value=_truncated_anthropic_response())
    anthropic_client.with_options.return_value = anthropic_client
    guard = MagicMock(side_effect=[True, False])

    with (
        patch("mammamiradio.hosts.scriptwriter._get_client", return_value=anthropic_client),
        pytest.raises(RuntimeError, match="submission revoked"),
    ):
        await _generate_json_response(
            prompt="private Home context",
            config=config,
            state=state,
            model="claude-test",
            max_tokens=100,
            caller="banter",
            submission_guard=guard,
        )

    assert guard.call_count == 2
    anthropic_client.messages.create.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("caller", "category"),
    [
        ("banter", "script_banter"),
        ("banter_listener_truth_repair", "script_banter"),
        ("news_flash", "script_banter"),
        ("transition", "script_transition"),
        ("ad", "script_ads"),
        (MEMORY_EXTRACT_CALLER, "script_memory"),
    ],
)
async def test_generate_json_response_records_cost_category_by_caller(config, state, caller, category):
    from mammamiradio.hosts.scriptwriter import _generate_json_response

    config.anthropic_api_key = ""
    config.openai_api_key = "openai-key"
    openai_client = _mock_openai_response(json.dumps({"ok": True}))

    with (
        patch("mammamiradio.hosts.scriptwriter._openai_client", None),
        patch("mammamiradio.hosts.scriptwriter._get_openai_client", return_value=openai_client),
    ):
        await _generate_json_response(
            prompt="p", config=config, state=state, model="unused", max_tokens=100, caller=caller
        )

    expected_model = resolve_model(config.models, caller, "openai")
    assert state.api_calls_by_category[category] == 1
    assert state.api_tokens_by_category_model[category][expected_model]["input"] == 11
    assert state.api_tokens_by_category_model[category][expected_model]["output"] == 7


def test_script_cost_callers_have_valid_categories_and_model_routes(config):
    mapping = scriptwriter_module._SCRIPT_COST_CATEGORY_BY_CALLER

    assert set(mapping.values()) <= set(LLM_COST_CATEGORIES)
    assert config.models.routing[MEMORY_EXTRACT_CALLER] == "fast"
    assert config.models.routing[MEMORY_EXTRACT_CALLER] == config.models.routing["transition"]
    assert config.models.routing["direction"] == DEFAULT_ROLE

    for caller in mapping:
        role = config.models.routing.get(caller, DEFAULT_ROLE)
        for profile in config.models.profiles:
            for provider, catalog in config.models.catalog.items():
                model = resolve_model(config.models, caller, provider, profile=profile)
                assert model
                assert model in catalog.values()
                if role == "fast":
                    assert model == resolve_model(config.models, "transition", provider, profile=profile)


@pytest.mark.asyncio
@pytest.mark.parametrize("caller", [None, ""])
async def test_generate_json_response_requires_known_cost_caller(config, state, caller):
    from mammamiradio.hosts.scriptwriter import _generate_json_response

    with pytest.raises(ValueError, match="Unknown script cost caller"):
        await _generate_json_response(
            prompt="p", config=config, state=state, model="model", max_tokens=100, caller=caller
        )


@pytest.mark.asyncio
async def test_billable_anthropic_parse_failure_and_openai_fallback_share_category(config, state):
    from mammamiradio.hosts.scriptwriter import _generate_json_response

    config.openai_api_key = "openai-key"
    openai_client = _mock_openai_response(json.dumps({"ok": "fallback"}))
    mock_usage = MagicMock()
    mock_usage.input_tokens = 23
    mock_usage.output_tokens = 29
    mock_content = MagicMock()
    mock_content.text = "not valid json {{{"
    mock_response = MagicMock()
    mock_response.content = [mock_content]
    mock_response.usage = mock_usage
    mock_client = MagicMock()
    mock_client.messages = MagicMock()
    mock_client.messages.create = AsyncMock(return_value=mock_response)

    with (
        patch("mammamiradio.hosts.scriptwriter._anthropic_client", None),
        patch("mammamiradio.hosts.scriptwriter._openai_client", None),
        patch("mammamiradio.hosts.scriptwriter.anthropic.AsyncAnthropic", MagicMock(return_value=mock_client)),
        patch("mammamiradio.hosts.scriptwriter._get_openai_client", return_value=openai_client),
    ):
        result = await _generate_json_response(
            prompt="p", config=config, state=state, model="claude-test", max_tokens=100, caller="banter"
        )

    assert result == {"ok": "fallback"}
    assert state.api_calls == 2
    assert state.api_calls_by_category["script_banter"] == 2
    assert state.api_tokens_by_category_model["script_banter"]["claude-test"] == {"input": 23, "output": 29}
    openai_model = resolve_model(config.models, "banter", "openai")
    assert state.api_tokens_by_category_model["script_banter"][openai_model] == {"input": 11, "output": 7}


@pytest.mark.asyncio
async def test_malformed_anthropic_response_does_not_mark_anthropic_active(config, state):
    from mammamiradio.hosts.scriptwriter import _generate_json_response

    config.openai_api_key = "openai-key"
    openai_client = _mock_openai_response(json.dumps({"ok": "fallback"}))
    mock_cls = _mock_anthropic_response("this is not valid json {{{")

    with (
        patch("mammamiradio.hosts.scriptwriter._anthropic_client", None),
        patch("mammamiradio.hosts.scriptwriter._openai_client", None),
        patch("mammamiradio.hosts.scriptwriter.anthropic.AsyncAnthropic", mock_cls),
        patch("mammamiradio.hosts.scriptwriter._get_openai_client", return_value=openai_client),
    ):
        result = await _generate_json_response(
            prompt="p", config=config, state=state, model="model", max_tokens=100, caller="banter"
        )

    assert result == {"ok": "fallback"}
    assert state.runtime_provider_state["script_provider"]["current_provider"] == "openai"
    assert list(state.runtime_events) == []


@pytest.mark.asyncio
async def test_openai_call_logs_json_parse_failure_and_reraises(config, state, caplog):
    config.super_italian_mode = True
    """When OpenAI returns malformed JSON, log fires with json_ok=False and JSONDecodeError propagates."""
    import logging

    from mammamiradio.hosts.scriptwriter import _generate_json_response

    config.anthropic_api_key = ""
    config.openai_api_key = "openai-key"
    openai_client = _mock_openai_response("not valid json {{{")

    with (
        caplog.at_level(logging.INFO, logger="mammamiradio.hosts.scriptwriter"),
        patch("mammamiradio.hosts.scriptwriter._openai_client", None),
        patch("mammamiradio.hosts.scriptwriter._get_openai_client", return_value=openai_client),
        pytest.raises(json.JSONDecodeError),
    ):
        await _generate_json_response(
            prompt="test prompt",
            config=config,
            state=state,
            model="unused",
            max_tokens=100,
            caller="ad",
        )

    fail_records = [
        r
        for r in caplog.records
        if getattr(r, "event", None) == "openai_script_call" and getattr(r, "json_ok", None) is False
    ]
    assert fail_records, "expected an openai_script_call log record with json_ok=False"
    record = fail_records[-1]
    assert record.caller == "ad"
    assert record.fallback_reason == "anthropic_absent"
    assert record.raw_preview.startswith("not valid json")
    assert state.openai_disabled_until == 0.0


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("error_class", "status_code", "max_cooldown"),
    [
        (openai.AuthenticationError, 401, 600),
        (openai.RateLimitError, 429, 60),
        (openai.InternalServerError, 500, 20),
    ],
)
async def test_openai_script_breaker_blocks_retries_and_recovers(config, state, error_class, status_code, max_cooldown):
    config.anthropic_api_key = ""
    config.openai_api_key = "openai-key"
    state.openai_key_status = "valid"
    request = httpx2.Request("POST", "https://api.openai.test/v1/chat/completions")
    response = httpx2.Response(status_code, request=request)
    error = error_class("provider unavailable", response=response, body={})
    client = _mock_openai_response('{"ok": true}')
    client.chat.completions.create.side_effect = [error, _openai_completion('{"ok": true}')]

    with patch("mammamiradio.hosts.scriptwriter._get_openai_client", return_value=client):
        with pytest.raises(error_class):
            await _call_openai_script(config, state)
        assert 0 < state.openai_disabled_until - scriptwriter_module.time.time() <= max_cooldown
        assert state.openai_blocked_key_hash and state.openai_blocked_key_hash != config.openai_api_key
        assert state.openai_key_status == ("rejected" if status_code == 401 else "valid")
        with pytest.raises(RuntimeError, match="temporarily unavailable"):
            await _call_openai_script(config, state)
        assert client.chat.completions.create.call_count == 1
        state.openai_disabled_until = 0.0
        result = await _call_openai_script(config, state)

    assert result == {"ok": True}
    assert state.openai_last_error == ""
    assert state.openai_blocked_key_hash == ""
    assert state.openai_key_status == "valid"
    assert client.chat.completions.create.call_count == 2


@pytest.mark.asyncio
async def test_openai_script_breaker_ignores_stale_key_failure(config, state):
    config.anthropic_api_key = ""
    config.openai_api_key = "old-key"
    request = httpx2.Request("POST", "https://api.openai.test/v1/chat/completions")
    error = openai.AuthenticationError("bad key", response=httpx2.Response(401, request=request), body={})
    client = _mock_openai_response('{"ok": true}')

    def old_key_call(**_kwargs):
        config.openai_api_key = "new-key"
        raise error

    client.chat.completions.create.side_effect = old_key_call
    with (
        patch("mammamiradio.hosts.scriptwriter._get_openai_client", return_value=client),
        pytest.raises(openai.AuthenticationError),
    ):
        await _call_openai_script(config, state)
    assert state.openai_disabled_until == 0.0
    assert state.openai_blocked_key_hash == ""


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["network", "timeout", "quota", "routing", "request", "unprocessable", "model"])
async def test_openai_script_breaker_classifies_other_provider_failures(config, state, failure):
    config.anthropic_api_key = ""
    config.openai_api_key = "openai-key"
    request = httpx2.Request("POST", "https://api.openai.test/v1/chat/completions")
    if failure == "network":
        error = openai.APIConnectionError(request=request)
    elif failure == "timeout":
        error = TimeoutError("OpenAI call took too long")
    elif failure in ("request", "unprocessable", "model"):
        error_type, status = {
            "request": (openai.BadRequestError, 400),
            "unprocessable": (openai.UnprocessableEntityError, 422),
            "model": (openai.NotFoundError, 404),
        }[failure]
        error = error_type("provider error", response=httpx2.Response(status, request=request), body={})
    else:
        error = openai.RateLimitError("insufficient_quota", response=httpx2.Response(429, request=request), body={})
    client = _mock_openai_response('{"ok": true}')
    client.chat.completions.create.side_effect = error
    with patch("mammamiradio.hosts.scriptwriter._get_openai_client", return_value=client):
        if failure == "routing":
            with (
                patch("mammamiradio.hosts.scriptwriter.resolve_model", return_value=None),
                pytest.raises(RuntimeError, match="No configured OpenAI script model"),
            ):
                await _call_openai_script(config, state)
            client.chat.completions.create.assert_not_called()
        else:
            with pytest.raises(type(error)):
                await _call_openai_script(config, state)
    remaining = state.openai_disabled_until - scriptwriter_module.time.time()
    if failure in ("routing", "request", "unprocessable"):
        assert remaining <= 0  # A missing local model route is not a provider outage.
    else:
        assert 0 < remaining <= (600 if failure == "quota" else 20)


@pytest.mark.asyncio
async def test_healthy_openai_script_calls_do_not_queue_behind_each_other(config, state):
    config.anthropic_api_key = ""
    config.openai_api_key = "openai-key"
    barrier = threading.Barrier(2)
    client = _mock_openai_response('{"ok": true}')

    def simultaneous(**_kwargs):
        barrier.wait(timeout=2)
        return _openai_completion('{"ok": true}')

    client.chat.completions.create.side_effect = simultaneous
    with patch("mammamiradio.hosts.scriptwriter._get_openai_client", return_value=client):
        result = await asyncio.wait_for(
            asyncio.gather(_call_openai_script(config, state), _call_openai_script(config, state)), timeout=3
        )
    assert result == [{"ok": True}, {"ok": True}]


@pytest.mark.asyncio
async def test_failed_openai_fallback_does_not_update_provider_state(config, state):
    from mammamiradio.hosts.scriptwriter import _generate_json_response

    config.openai_api_key = "openai-key"
    openai_client = _mock_openai_response("not valid json {{{")
    mock_client = MagicMock()
    mock_client.messages = MagicMock()
    mock_client.messages.create = AsyncMock(side_effect=Exception("anthropic invalid"))
    mock_cls = MagicMock(return_value=mock_client)

    with (
        patch("mammamiradio.hosts.scriptwriter._anthropic_client", None),
        patch("mammamiradio.hosts.scriptwriter._openai_client", None),
        patch("mammamiradio.hosts.scriptwriter.anthropic.AsyncAnthropic", mock_cls),
        patch("mammamiradio.hosts.scriptwriter._get_openai_client", return_value=openai_client),
        pytest.raises(json.JSONDecodeError),
    ):
        await _generate_json_response(
            prompt="p", config=config, state=state, model="model", max_tokens=100, caller="ad"
        )

    assert "script_provider" not in state.runtime_provider_state
    assert list(state.runtime_events) == []


@pytest.mark.asyncio
async def test_auth_failure_is_memoized_and_skips_repeated_anthropic_calls(config, state):
    class AuthenticationError(Exception):
        pass

    config.openai_api_key = "openai-key"
    host_name = config.hosts[0].name
    openai_client = _mock_openai_response(json.dumps({"lines": [{"host": host_name, "text": "Fallback."}]}))

    mock_client = MagicMock()
    mock_client.messages = MagicMock()
    mock_client.messages.create = AsyncMock(side_effect=AuthenticationError("invalid x-api-key"))
    mock_cls = MagicMock(return_value=mock_client)

    with (
        patch("mammamiradio.hosts.scriptwriter._anthropic_client", None),
        patch("mammamiradio.hosts.scriptwriter._openai_client", None),
        patch("mammamiradio.hosts.scriptwriter.anthropic.AsyncAnthropic", mock_cls),
        patch("mammamiradio.hosts.scriptwriter._get_openai_client", return_value=openai_client),
    ):
        await write_banter(state, config)
        await write_banter(state, config)

    assert mock_client.messages.create.await_count == 1
    assert state.anthropic_disabled_until > 0
    assert state.anthropic_auth_failures == 1


@pytest.fixture
def writer(config, state, monkeypatch):
    config.openai_api_key = "backup"
    client = _mock_anthropic_response('{"ok":"primary"}').return_value
    client.with_options.return_value = client
    client.messages.create.return_value.usage = None
    backup = _mock_openai_response('{"ok":"fallback"}')
    monkeypatch.setattr(scriptwriter_module, "_get_client", lambda key: client)
    monkeypatch.setattr(scriptwriter_module, "_get_openai_client", lambda key: backup)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "")

    async def write():
        return await scriptwriter_module._generate_json_response(
            prompt="p", config=config, state=state, model="test", max_tokens=100, caller="banter"
        )

    return write, client.messages.create


@pytest.mark.asyncio
async def test_auth_rejection_stays_visible_after_backoff_until_key_changes(config, state, monkeypatch, writer):
    write, send = writer
    send.side_effect = _anthropic_status_error(anthropic.AuthenticationError, 401, message="private error body")
    assert await write() == {"ok": "fallback"}
    assert state.anthropic_key_status == "rejected"
    assert "private error body" not in state.anthropic_last_error
    assert _provider_health_snapshot(config, state)["anthropic"]["retry_after_s"] > 0
    after = state.anthropic_disabled_until + 60
    monkeypatch.setattr(scriptwriter_module.time, "time", lambda: after)
    health = _provider_health_snapshot(config, state)["anthropic"]
    assert health["degraded"] and health["retry_after_s"] == 0 and health["key_status"] == "rejected"
    send.side_effect = ConnectionError()
    assert await write() == {"ok": "fallback"}
    assert state.anthropic_key_status == "rejected"
    _apply_live_credentials(state, config, {"ANTHROPIC_API_KEY": "other"})
    assert state.anthropic_key_status == "unverified"
    send.side_effect = None
    assert await write() == {"ok": "primary"}
    assert state.anthropic_key_status == "valid"
    assert not _provider_health_snapshot(config, state)["anthropic"]["degraded"]


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", ["refused", "accepted"])
async def test_in_flight_verdict_never_lands_on_a_replacement_key(config, state, writer, outcome):
    write, send = writer
    denied = _anthropic_status_error(anthropic.AuthenticationError, 401)
    busy = _anthropic_status_error(anthropic.RateLimitError, 429)

    async def old_reply(**kwargs):
        _apply_live_credentials(state, config, {"ANTHROPIC_API_KEY": "other"})
        state.anthropic_key_status = "valid"
        send.side_effect = busy if outcome == "refused" else denied
        assert await write() == {"ok": "fallback"}
        if outcome == "refused":
            raise denied
        return send.return_value

    send.side_effect = old_reply
    assert await write() == {"ok": "fallback" if outcome == "refused" else "primary"}
    assert state.anthropic_key_status == ("valid" if outcome == "refused" else "rejected")
    assert state.anthropic_auth_failures == int(outcome == "accepted")
    assert scriptwriter_module._anthropic_auth_blocked_key == "other"
    assert scriptwriter_module._anthropic_auth_blocked_until == state.anthropic_disabled_until
    assert state.anthropic_disabled_until > scriptwriter_module.time.time()
    assert await write() == {"ok": "fallback"}
    assert send.await_count == 2


@pytest.mark.asyncio
async def test_old_refusal_cannot_block_a_working_replacement(config, state, writer):
    write, send = writer

    async def old_reply(**kwargs):
        config.anthropic_api_key = "other"
        state.anthropic_key_status = "valid"
        raise _anthropic_status_error(anthropic.AuthenticationError, 401)

    send.side_effect = old_reply
    assert await write() == {"ok": "fallback"}
    assert state.anthropic_key_status == "valid"
    assert state.anthropic_disabled_until == state.anthropic_auth_failures == 0
    assert not scriptwriter_module._anthropic_auth_blocked_key


@pytest.mark.asyncio
async def test_transient_overload_health_recovers_after_backoff(config, state, monkeypatch, writer):
    write, send = writer
    send.side_effect = _anthropic_status_error(anthropic.RateLimitError, 429, message="request 4012")
    assert await write() == {"ok": "fallback"}
    assert state.anthropic_key_status == "unverified"
    assert _provider_health_snapshot(config, state)["anthropic"]["degraded"]
    monkeypatch.setattr(scriptwriter_module.time, "time", lambda: state.anthropic_disabled_until + 1)
    assert not _provider_health_snapshot(config, state)["anthropic"]["degraded"]


@pytest.mark.asyncio
async def test_same_key_warning_clears_on_acceptance_not_resave(config, state, writer):
    write, send = writer
    config.openai_api_key = ""
    send.side_effect = _anthropic_status_error(anthropic.AuthenticationError, 401)
    with pytest.raises(anthropic.AuthenticationError):
        await write()
    _apply_live_credentials(state, config, {"ANTHROPIC_API_KEY": config.anthropic_api_key})
    assert state.anthropic_key_status == "rejected"
    send.side_effect = None
    assert await write() == {"ok": "primary"}
    assert state.anthropic_key_status == "valid"


@pytest.mark.asyncio
@pytest.mark.parametrize("accepted", [True, False])
async def test_openai_reply_before_two_key_changes_cannot_touch_new_block(config, state, monkeypatch, accepted):
    monkeypatch.setenv("OPENAI_API_KEY", "")
    config.anthropic_api_key, config.openai_api_key = "", "original"
    request = httpx2.Request("POST", "https://api.openai.test/")
    client = _mock_openai_response('{"ok":true}')
    deadline = scriptwriter_module.time.time() + 90

    def reply(**kwargs):
        for key in ("other", "original"):
            _apply_live_credentials(state, config, {"OPENAI_API_KEY": key})
        state.openai_key_status = "rejected" if accepted else "valid"
        state.openai_disabled_until = deadline
        state.openai_blocked_key_hash = scriptwriter_module._openai_key_fingerprint(config.openai_api_key)
        if not accepted:
            raise openai.AuthenticationError("denied", response=httpx2.Response(401, request=request), body={})
        return _openai_completion('{"ok":true}')

    client.chat.completions.create.side_effect = reply
    monkeypatch.setattr(scriptwriter_module, "_get_openai_client", lambda key: client)
    if accepted:
        assert await _call_openai_script(config, state) == {"ok": True}
    else:
        with pytest.raises(openai.AuthenticationError):
            await _call_openai_script(config, state)
    assert state.openai_key_status == ("rejected" if accepted else "valid")
    assert state.openai_disabled_until == deadline and state.openai_blocked_key_hash


def test_writer_auth_classification_distinguishes_status_from_incidental_text():
    refused = scriptwriter_module._is_anthropic_auth_error
    assert refused(RuntimeError("HTTP 401"))
    assert not refused(TimeoutError("HTTP 401"))
    assert not refused(RuntimeError("request number 4012"))
    assert not refused(_anthropic_status_error(anthropic.PermissionDeniedError, 403, message="unauthorized"))


@pytest.mark.asyncio
async def test_model_not_found_is_memoized_and_skips_repeated_anthropic_calls(config, state):
    class NotFoundError(Exception):
        pass

    config.openai_api_key = "openai-key"
    host_name = config.hosts[0].name
    openai_client = _mock_openai_response(json.dumps({"lines": [{"host": host_name, "text": "Fallback."}]}))

    mock_client = MagicMock()
    mock_client.messages = MagicMock()
    mock_client.messages.create = AsyncMock(side_effect=NotFoundError("404 model not found"))
    mock_cls = MagicMock(return_value=mock_client)

    with (
        patch("mammamiradio.hosts.scriptwriter._anthropic_client", None),
        patch("mammamiradio.hosts.scriptwriter._openai_client", None),
        patch("mammamiradio.hosts.scriptwriter.anthropic.AsyncAnthropic", mock_cls),
        patch("mammamiradio.hosts.scriptwriter._get_openai_client", return_value=openai_client),
    ):
        await write_banter(state, config)
        await write_banter(state, config)

    assert mock_client.messages.create.await_count == 1
    assert state.anthropic_disabled_until > 0
    assert state.anthropic_auth_failures == 0
    assert "NotFoundError" in state.anthropic_last_error


@pytest.mark.asyncio
async def test_usage_limit_is_memoized_and_skips_repeated_anthropic_calls(config, state):
    class UsageLimitError(Exception):
        pass

    config.openai_api_key = "openai-key"
    host_name = config.hosts[0].name
    openai_client = _mock_openai_response(json.dumps({"lines": [{"host": host_name, "text": "Fallback."}]}))

    mock_client = MagicMock()
    mock_client.messages = MagicMock()
    mock_client.messages.create = AsyncMock(side_effect=UsageLimitError("usage_limit: usage limits exceeded"))
    mock_cls = MagicMock(return_value=mock_client)

    with (
        patch("mammamiradio.hosts.scriptwriter._anthropic_client", None),
        patch("mammamiradio.hosts.scriptwriter._openai_client", None),
        patch("mammamiradio.hosts.scriptwriter.anthropic.AsyncAnthropic", mock_cls),
        patch("mammamiradio.hosts.scriptwriter._get_openai_client", return_value=openai_client),
    ):
        await write_banter(state, config)
        await write_banter(state, config)

    assert mock_client.messages.create.await_count == 1
    assert state.anthropic_disabled_until > 0
    assert state.anthropic_auth_failures == 0
    assert "UsageLimitError" in state.anthropic_last_error


def test_nonretryable_classifier_yields_to_auth_precedence():
    from mammamiradio.hosts.scriptwriter import (
        _is_anthropic_auth_error,
        _is_anthropic_nonretryable_provider_error,
    )

    class NotFoundError(Exception):
        pass

    exc = NotFoundError("invalid x-api-key")
    assert _is_anthropic_auth_error(exc) is True
    assert _is_anthropic_nonretryable_provider_error(exc) is False


def test_usage_limit_classifier_matches_quota_patterns_only():
    from mammamiradio.hosts.scriptwriter import _is_anthropic_usage_limit_error

    assert _is_anthropic_usage_limit_error(Exception("You have reached your specified API usage limits")) is True
    assert _is_anthropic_usage_limit_error(Exception("usage_limit: monthly cap exceeded")) is True
    assert _is_anthropic_usage_limit_error(Exception("insufficient_quota for this account")) is True
    assert _is_anthropic_usage_limit_error(Exception("Your credit balance is too low")) is True
    assert _is_anthropic_usage_limit_error(Exception("invalid x-api-key")) is False
    assert _is_anthropic_usage_limit_error(Exception("invalid x-api-key; usage limit reached")) is False
    assert _is_anthropic_usage_limit_error(Exception("404 model not found")) is False
    assert _is_anthropic_usage_limit_error(Exception("404 model not found; usage limit reached")) is False


def test_billing_error_is_classified_by_sdk_type():
    from mammamiradio.hosts.scriptwriter import _is_anthropic_usage_limit_error

    billing_error = _anthropic_status_error(
        anthropic.APIStatusError,
        402,
        error_type="billing_error",
    )

    assert billing_error.status_code == 402
    assert not isinstance(billing_error, anthropic.BadRequestError)
    assert billing_error.type == "billing_error"
    assert _is_anthropic_usage_limit_error(billing_error) is True


def test_transient_classifier_wins_over_fuzzy_usage_and_provider_text():
    from mammamiradio.hosts.scriptwriter import (
        _is_anthropic_nonretryable_provider_error,
        _is_anthropic_transient_error,
        _is_anthropic_usage_limit_error,
    )

    rate_limited = _anthropic_status_error(
        anthropic.RateLimitError,
        429,
        message="usage limit reached while model was not found",
        error_type="rate_limit_error",
    )
    overloaded = _anthropic_status_error(
        anthropic.APIStatusError,
        529,
        error_type="overloaded_error",
    )
    ordinary_bad_request = _anthropic_status_error(
        anthropic.BadRequestError,
        400,
        error_type="invalid_request_error",
    )

    assert _is_anthropic_transient_error(rate_limited) is True
    assert _is_anthropic_transient_error(overloaded) is True
    assert _is_anthropic_transient_error(ordinary_bad_request) is False
    assert _is_anthropic_usage_limit_error(rate_limited) is False
    assert _is_anthropic_nonretryable_provider_error(rate_limited) is False


@pytest.mark.parametrize(
    ("retry_after", "expected_seconds"),
    [
        ("30", 30),
        ("9999", 60),
        ("1", 5),
        ("0", 5),
        # A negative delta-seconds value is invalid, unlike zero, so use the
        # conservative default rather than treating it as a very short retry.
        ("-1", 20),
        (None, 20),
        ("garbage", 20),
        ("Wed, 21 Oct 2015 07:28:00 GMT", 20),
        ("nan", 20),
        ("inf", 20),
    ],
)
def test_transient_backoff_seconds_honors_bounded_delta_retry_after(retry_after, expected_seconds):
    from mammamiradio.hosts.scriptwriter import _anthropic_transient_backoff_seconds

    headers = {"retry-after": retry_after} if retry_after is not None else None
    exc = _anthropic_status_error(
        anthropic.RateLimitError,
        429,
        error_type="rate_limit_error",
        headers=headers,
    )

    assert _anthropic_transient_backoff_seconds(exc) == expected_seconds


@pytest.mark.asyncio
async def test_rate_limit_backoff_is_model_scoped_and_skips_repeated_anthropic_calls(config, state):
    import mammamiradio.hosts.scriptwriter as sw
    from mammamiradio.hosts.scriptwriter import _generate_json_response

    config.openai_api_key = "openai-key"
    openai_client = _mock_openai_response(json.dumps({"ok": "fallback"}))
    rate_limited = _anthropic_status_error(
        anthropic.RateLimitError,
        429,
        error_type="rate_limit_error",
        headers={"retry-after": "30"},
    )
    mock_client = MagicMock()
    mock_client.messages = MagicMock()
    mock_client.messages.create = AsyncMock(side_effect=rate_limited)

    with (
        patch("mammamiradio.hosts.scriptwriter._anthropic_client", None),
        patch("mammamiradio.hosts.scriptwriter._openai_client", None),
        patch("mammamiradio.hosts.scriptwriter.anthropic.AsyncAnthropic", MagicMock(return_value=mock_client)),
        patch("mammamiradio.hosts.scriptwriter._get_openai_client", return_value=openai_client),
        patch.object(sw, "_emit_llm_call", wraps=sw._emit_llm_call) as emit_spy,
    ):
        first = await _generate_json_response(
            prompt="p", config=config, state=state, model="model-a", max_tokens=100, caller="banter"
        )
        second = await _generate_json_response(
            prompt="p", config=config, state=state, model="model-a", max_tokens=100, caller="banter"
        )

    assert first == {"ok": "fallback"}
    assert second == {"ok": "fallback"}
    assert mock_client.messages.create.await_count == 1
    mock_client.with_options.assert_called_once_with(max_retries=0)
    assert 0 < state.anthropic_disabled_until - sw.time.time() <= 31
    assert state.anthropic_auth_failures == 0
    assert sw._anthropic_blocked_model == "model-a"
    fallback_reasons = [
        call.kwargs["fallback_reason"]
        for call in emit_spy.call_args_list
        if call.kwargs.get("provider") == "openai" and call.kwargs.get("ok") is True
    ]
    assert fallback_reasons == ["anthropic_transient", "anthropic_transient_blocked"]


@pytest.mark.asyncio
async def test_rate_limit_backoff_keeps_state_mirror_for_other_model(config, state):
    import mammamiradio.hosts.scriptwriter as sw
    from mammamiradio.hosts.scriptwriter import _generate_json_response
    from mammamiradio.web.streamer import _provider_health_snapshot, _script_provider_status

    config.openai_api_key = "openai-key"
    openai_client = _mock_openai_response(json.dumps({"ok": "fallback"}))
    rate_limited = _anthropic_status_error(
        anthropic.RateLimitError,
        429,
        error_type="rate_limit_error",
        headers={"retry-after": "30"},
    )
    ok_response = MagicMock()
    ok_response.content = [MagicMock(text=json.dumps({"ok": "anthropic"}))]
    ok_response.stop_reason = None
    ok_response.usage = None

    async def _create(**kwargs):
        if kwargs["model"] == "model-a":
            raise rate_limited
        return ok_response

    mock_client = MagicMock()
    mock_client.messages = MagicMock()
    mock_client.messages.create = AsyncMock(side_effect=_create)

    with (
        patch("mammamiradio.hosts.scriptwriter._anthropic_client", None),
        patch("mammamiradio.hosts.scriptwriter._openai_client", None),
        patch("mammamiradio.hosts.scriptwriter.anthropic.AsyncAnthropic", MagicMock(return_value=mock_client)),
        patch("mammamiradio.hosts.scriptwriter._get_openai_client", return_value=openai_client),
    ):
        first = await _generate_json_response(
            prompt="p", config=config, state=state, model="model-a", max_tokens=100, caller="banter"
        )
        blocked_until = state.anthropic_disabled_until
        blocked_error = state.anthropic_last_error
        second = await _generate_json_response(
            prompt="p", config=config, state=state, model="model-b", max_tokens=100, caller="banter"
        )
        provider_health = _provider_health_snapshot(config, state)
        provider = _script_provider_status(config, state, provider_health)
        third = await _generate_json_response(
            prompt="p", config=config, state=state, model="model-a", max_tokens=100, caller="banter"
        )

    assert first == {"ok": "fallback"}
    assert second == {"ok": "anthropic"}
    assert third == {"ok": "fallback"}
    assert state.anthropic_disabled_until == blocked_until
    assert state.anthropic_disabled_until > sw.time.time()
    assert state.anthropic_last_error == blocked_error
    assert provider_health["anthropic"]["degraded"] is True
    assert provider["current_provider"] == "openai"
    assert provider["fallback_active"] is True
    assert provider["recovery_mode"] == "circuit_breaker"
    assert mock_client.messages.create.await_count == 2


@pytest.mark.asyncio
async def test_overload_backoff_is_account_wide_across_models(config, state):
    import mammamiradio.hosts.scriptwriter as sw
    from mammamiradio.hosts.scriptwriter import _generate_json_response

    config.openai_api_key = "openai-key"
    openai_client = _mock_openai_response(json.dumps({"ok": "fallback"}))
    overloaded = _anthropic_status_error(
        anthropic.APIStatusError,
        529,
        error_type="overloaded_error",
    )
    mock_client = MagicMock()
    mock_client.messages = MagicMock()
    mock_client.messages.create = AsyncMock(side_effect=overloaded)

    with (
        patch("mammamiradio.hosts.scriptwriter._anthropic_client", None),
        patch("mammamiradio.hosts.scriptwriter._openai_client", None),
        patch("mammamiradio.hosts.scriptwriter.anthropic.AsyncAnthropic", MagicMock(return_value=mock_client)),
        patch("mammamiradio.hosts.scriptwriter._get_openai_client", return_value=openai_client),
    ):
        first = await _generate_json_response(
            prompt="p", config=config, state=state, model="model-a", max_tokens=100, caller="transition"
        )
        second = await _generate_json_response(
            prompt="p", config=config, state=state, model="model-b", max_tokens=100, caller="transition"
        )

    assert first == {"ok": "fallback"}
    assert second == {"ok": "fallback"}
    assert mock_client.messages.create.await_count == 1
    assert 0 < state.anthropic_disabled_until - sw.time.time() <= 21
    assert sw._anthropic_blocked_model == ""
    assert state.anthropic_auth_failures == 0


@pytest.mark.asyncio
async def test_transient_without_openai_uses_stock_copy_without_benching_anthropic(config, state, monkeypatch):
    import mammamiradio.hosts.scriptwriter as sw

    config.openai_api_key = ""
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    rate_limited = _anthropic_status_error(
        anthropic.RateLimitError,
        429,
        error_type="rate_limit_error",
    )
    mock_client = MagicMock()
    mock_client.messages = MagicMock()
    mock_client.messages.create = AsyncMock(side_effect=rate_limited)

    with (
        patch("mammamiradio.hosts.scriptwriter._anthropic_client", None),
        patch("mammamiradio.hosts.scriptwriter.anthropic.AsyncAnthropic", MagicMock(return_value=mock_client)),
    ):
        lines, _commit = await write_banter(state, config)

    assert lines  # Terminal stock copy preserves the listener's audio path.
    assert mock_client.messages.create.await_count == 1
    assert state.anthropic_disabled_until == 0.0
    assert state.anthropic_last_error == ""
    assert sw._anthropic_auth_blocked_until == 0.0
    assert sw._anthropic_blocked_model == ""


@pytest.mark.asyncio
async def test_model_not_found_backoff_is_scoped_to_model(config, state):
    import mammamiradio.hosts.scriptwriter as sw
    from mammamiradio.hosts.scriptwriter import _generate_json_response

    class NotFoundError(Exception):
        pass

    config.openai_api_key = "openai-key"
    openai_client = _mock_openai_response(json.dumps({"ok": "fallback"}))
    ok_response = MagicMock()
    ok_content = MagicMock()
    ok_content.text = json.dumps({"ok": "anthropic"})
    ok_response.content = [ok_content]

    async def _create(**kwargs):
        if kwargs["model"] == "bad-model":
            raise NotFoundError("404 model not found")
        return ok_response

    mock_client = MagicMock()
    mock_client.messages = MagicMock()
    mock_client.messages.create = AsyncMock(side_effect=_create)

    with (
        patch("mammamiradio.hosts.scriptwriter._anthropic_client", None),
        patch("mammamiradio.hosts.scriptwriter._openai_client", None),
        patch("mammamiradio.hosts.scriptwriter.anthropic.AsyncAnthropic", MagicMock(return_value=mock_client)),
        patch("mammamiradio.hosts.scriptwriter._get_openai_client", return_value=openai_client),
    ):
        first = await _generate_json_response(
            prompt="p", config=config, state=state, model="bad-model", max_tokens=100, caller="banter"
        )
        blocked_until = state.anthropic_disabled_until
        blocked_error = state.anthropic_last_error
        second = await _generate_json_response(
            prompt="p", config=config, state=state, model="good-model", max_tokens=100, caller="banter"
        )
        assert state.anthropic_disabled_until == blocked_until
        assert state.anthropic_disabled_until > sw.time.time()
        assert state.anthropic_last_error == blocked_error
        third = await _generate_json_response(
            prompt="p", config=config, state=state, model="bad-model", max_tokens=100, caller="banter"
        )

    assert first == {"ok": "fallback"}
    assert second == {"ok": "anthropic"}
    assert third == {"ok": "fallback"}
    assert mock_client.messages.create.await_count == 2
    assert sw._anthropic_blocked_model == "bad-model"


@pytest.mark.asyncio
async def test_usage_limit_backoff_is_account_wide_across_models(config, state):
    import mammamiradio.hosts.scriptwriter as sw
    from mammamiradio.hosts.scriptwriter import _generate_json_response

    class UsageLimitError(Exception):
        pass

    config.openai_api_key = "openai-key"
    openai_client = _mock_openai_response(json.dumps({"ok": "fallback"}))

    mock_client = MagicMock()
    mock_client.messages = MagicMock()
    mock_client.messages.create = AsyncMock(side_effect=UsageLimitError("usage limit reached"))

    with (
        patch("mammamiradio.hosts.scriptwriter._anthropic_client", None),
        patch("mammamiradio.hosts.scriptwriter._openai_client", None),
        patch("mammamiradio.hosts.scriptwriter.anthropic.AsyncAnthropic", MagicMock(return_value=mock_client)),
        patch("mammamiradio.hosts.scriptwriter._get_openai_client", return_value=openai_client),
    ):
        first = await _generate_json_response(
            prompt="p", config=config, state=state, model="model-a", max_tokens=100, caller="transition"
        )
        second = await _generate_json_response(
            prompt="p", config=config, state=state, model="model-b", max_tokens=100, caller="transition"
        )

    assert first == {"ok": "fallback"}
    assert second == {"ok": "fallback"}
    assert mock_client.messages.create.await_count == 1
    assert sw._anthropic_blocked_model == ""
    assert state.anthropic_auth_failures == 0


@pytest.mark.asyncio
async def test_billing_error_backoff_is_account_wide_across_models(config, state):
    import mammamiradio.hosts.scriptwriter as sw
    from mammamiradio.hosts.scriptwriter import _generate_json_response

    config.openai_api_key = "openai-key"
    openai_client = _mock_openai_response(json.dumps({"ok": "fallback"}))
    billing_error = _anthropic_status_error(
        anthropic.APIStatusError,
        402,
        error_type="billing_error",
    )
    mock_client = MagicMock()
    mock_client.messages = MagicMock()
    mock_client.messages.create = AsyncMock(side_effect=billing_error)

    with (
        patch("mammamiradio.hosts.scriptwriter._anthropic_client", None),
        patch("mammamiradio.hosts.scriptwriter._openai_client", None),
        patch("mammamiradio.hosts.scriptwriter.anthropic.AsyncAnthropic", MagicMock(return_value=mock_client)),
        patch("mammamiradio.hosts.scriptwriter._get_openai_client", return_value=openai_client),
        patch.object(sw, "_emit_llm_call", wraps=sw._emit_llm_call) as emit_spy,
    ):
        first = await _generate_json_response(
            prompt="p", config=config, state=state, model="model-a", max_tokens=100, caller="transition"
        )
        second = await _generate_json_response(
            prompt="p", config=config, state=state, model="model-b", max_tokens=100, caller="transition"
        )

    assert first == {"ok": "fallback"}
    assert second == {"ok": "fallback"}
    assert mock_client.messages.create.await_count == 1
    assert state.anthropic_disabled_until > sw.time.time()
    assert state.anthropic_auth_failures == 0
    assert sw._anthropic_blocked_reason == "usage limit"
    assert sw._anthropic_blocked_model == ""
    fallback_reasons = [
        call.kwargs["fallback_reason"]
        for call in emit_spy.call_args_list
        if call.kwargs.get("provider") == "openai" and call.kwargs.get("ok") is True
    ]
    assert fallback_reasons == ["anthropic_usage_limit", "anthropic_usage_limit_blocked"]


@pytest.mark.asyncio
async def test_blocked_anthropic_no_openai_raises(config, state):
    """_generate_json_response raises when Anthropic is auth-blocked and no OpenAI key (line 229)."""
    import mammamiradio.hosts.scriptwriter as sw
    from mammamiradio.hosts.scriptwriter import _generate_json_response

    config.openai_api_key = ""
    sw._anthropic_auth_blocked_key = config.anthropic_api_key
    sw._anthropic_auth_blocked_until = float("inf")

    with pytest.raises(RuntimeError, match="temporarily disabled"):
        await _generate_json_response(
            prompt="prompt", config=config, state=state, model="model", max_tokens=100, caller="banter"
        )


@pytest.mark.asyncio
async def test_live_auth_error_no_openai_reraises(config, state):
    """_generate_json_response re-raises auth error when no OpenAI key (line 260)."""
    from mammamiradio.hosts.scriptwriter import _generate_json_response

    class AuthenticationError(Exception):
        pass

    config.openai_api_key = ""
    mock_client = MagicMock()
    mock_client.messages.create = AsyncMock(side_effect=AuthenticationError("invalid x-api-key"))

    with (
        patch("mammamiradio.hosts.scriptwriter._anthropic_client", None),
        patch("mammamiradio.hosts.scriptwriter.anthropic.AsyncAnthropic", MagicMock(return_value=mock_client)),
        pytest.raises(AuthenticationError),
    ):
        await _generate_json_response(
            prompt="prompt", config=config, state=state, model="model", max_tokens=100, caller="banter"
        )

    assert state.anthropic_auth_failures == 1


# --- persona integration tests ---


@pytest.mark.asyncio
async def test_write_banter_injects_persona_context(config, state, tmp_path):
    """When a PersonaStore is attached, persona context appears in the prompt."""
    config.super_italian_mode = True
    from mammamiradio.core.sync import init_db
    from mammamiradio.hosts.persona import PersonaStore

    db_path = tmp_path / "persona.db"
    init_db(db_path)
    store = PersonaStore(db_path)
    await store.update_persona({"new_theories": ["ama il jazz notturno"]})
    await store.increment_session()
    state.persona_store = store

    host_name = config.hosts[0].name
    response_json = json.dumps(
        {
            "lines": [{"host": host_name, "text": "Bentornato!"}],
            "new_joke": None,
            "persona_updates": {
                "new_theories": ["ascolta sempre di sera"],
                "new_jokes": [],
                "callbacks_used": [],
            },
        }
    )

    # Capture the prompt sent to the LLM
    captured_prompts = []
    mock_cls = _mock_anthropic_response(response_json)
    original_create = mock_cls.return_value.messages.create

    async def _capture_create(**kwargs):
        captured_prompts.append(kwargs.get("messages", []))
        return await original_create(**kwargs)

    mock_cls.return_value.messages.create = AsyncMock(side_effect=_capture_create)

    with (
        patch("mammamiradio.hosts.scriptwriter._anthropic_client", None),
        patch("mammamiradio.hosts.scriptwriter.anthropic.AsyncAnthropic", mock_cls),
    ):
        result, commit = await write_banter(state, config)

    assert len(result) == 1
    assert result[0][1] == "Bentornato!"

    # Verify persona context was in the prompt
    assert len(captured_prompts) == 1
    prompt_text = captured_prompts[0][0]["content"]
    assert "station_memory" in prompt_text
    assert "jazz notturno" in prompt_text

    # Generation no longer persists persona memory. It only carries a post-air
    # extraction commit so queued-but-never-aired banter cannot create memories.
    persona = await store.get_persona()
    assert "ascolta sempre di sera" not in persona.theories
    assert getattr(commit, "memory_extraction", None) is not None
    memory = commit.memory_extraction
    assert memory.persona_context
    assert memory.source_session == 1
    assert memory.script_lines == [{"host": host_name, "text": "Bentornato!"}]


@pytest.mark.asyncio
async def test_write_banter_keeps_v3_delivery_out_of_memory_transcript(config, state, tmp_path):
    """A live V3 delivery cue rides the DialogueLine sidecar but must never leak into
    the post-air memory/transcript projection (guards against an asdict()-style refactor)."""
    config.super_italian_mode = True
    from mammamiradio.core.sync import init_db
    from mammamiradio.hosts.persona import PersonaStore

    db_path = tmp_path / "persona.db"
    init_db(db_path)
    store = PersonaStore(db_path)
    await store.update_persona({"new_theories": ["ama il jazz notturno"]})
    await store.increment_session()
    state.persona_store = store

    marco = config.hosts[0]
    marco.name = "Marco"
    marco.engine = "elevenlabs"
    marco.elevenlabs_model = "eleven_v3"
    marco.delivery_profile = "marco"

    response_json = json.dumps(
        {
            "lines": [{"host": "Marco", "text": "Ci siamo davvero!", "delivery": "energetic"}],
            "new_joke": None,
            "persona_updates": {"new_theories": [], "new_jokes": [], "callbacks_used": []},
        }
    )

    with (
        patch("mammamiradio.hosts.scriptwriter._anthropic_client", None),
        patch("mammamiradio.hosts.scriptwriter.anthropic.AsyncAnthropic", _mock_anthropic_response(response_json)),
    ):
        result, commit = await write_banter(state, config)

    # The cue is live on the line…
    assert result[0].delivery == "energetic"
    # …but the memory/transcript projection carries only host + text, never the cue.
    memory = commit.memory_extraction
    assert memory is not None
    assert memory.script_lines == [{"host": "Marco", "text": "Ci siamo davvero!"}]
    assert all("delivery" not in entry for entry in memory.script_lines)


@pytest.mark.asyncio
async def test_repair_banter_without_listener_context_returns_safe_exchange(config, state):
    """The final truth fence can obtain a clean exchange without station context."""
    first_host = config.hosts[0]
    second_host = config.hosts[1] if len(config.hosts) > 1 else first_host
    response = {
        "lines": [
            None,
            {"host": first_host.name, "text": "[sarcastic] The music keeps moving."},
            {"host": second_host.name, "text": "[laughs] And the studio is still awake."},
            {"host": first_host.name, "text": ""},
        ]
    }

    with patch(
        "mammamiradio.hosts.scriptwriter._generate_json_response",
        new=AsyncMock(return_value=response),
    ) as generate:
        result = await repair_banter_without_listener_context(state, config)

    assert result == [
        DialogueLine(first_host, "The music keeps moving."),
        DialogueLine(second_host, "And the studio is still awake."),
    ]
    assert all(line.delivery == "neutral" for line in result)
    generate.assert_awaited_once()
    assert "listener-session" not in generate.await_args.kwargs["prompt"]


@pytest.mark.asyncio
async def test_repair_banter_without_listener_context_skips_without_llm(config, state):
    config.anthropic_api_key = ""
    config.openai_api_key = ""

    with patch("mammamiradio.hosts.scriptwriter._generate_json_response", new=AsyncMock()) as generate:
        result = await repair_banter_without_listener_context(state, config)

    assert result is None
    generate.assert_not_awaited()


@pytest.mark.asyncio
async def test_write_banter_prompt_includes_optional_context_blocks(config, state, tmp_path):
    config.homeassistant.enabled = True
    config.homeassistant.context_enabled = True
    config.super_italian_mode = True
    from mammamiradio.core.sync import init_db
    from mammamiradio.hosts.persona import PersonaStore

    db_path = tmp_path / "persona.db"
    init_db(db_path)
    config.cache_dir = tmp_path
    init_db(config.cache_dir / "mammamiradio.db")
    store = PersonaStore(db_path)
    await store.update_persona({"new_theories": ["torna sempre dopo mezzanotte"]})
    await store.increment_session()
    state.persona_store = store
    state.ha_context = "La cucina e accesa."
    state.ha_events_summary = "- La macchina del caffè: spento/a -> acceso/a (1 min fa)"
    state.ha_weather_arc = "Meteo: soleggiato, 22°C."
    state.ha_home_mood = "Musica in casa"
    state.ha_pending_directive = "Residente uno è appena tornato a casa. Salutalo subito."
    state.played_tracks.append(
        Track(
            title="Test Track",
            artist="Rule Artist",
            duration_ms=210000,
            spotify_id="track-rule-1",
            youtube_id="yt123",
        )
    )
    if len(config.hosts) == 1:
        config.hosts.append(HostPersonality(name="Giulia", voice="it-IT-IsabellaNeural", style="sharp"))
    config.hosts[0].personality.chaos = 90
    for _ in range(5):
        state.listener.record_outcome(skipped=False, energy_hint="high", track_display="Test Track")

    captured = {}

    async def _fake_generate_json_response(**kwargs):
        captured["prompt"] = kwargs["prompt"]
        return {
            "lines": [{"host": config.hosts[0].name, "text": "Bentornati."}],
            "new_joke": None,
            "persona_updates": {"new_theories": [], "new_jokes": [], "callbacks_used": []},
        }

    with (
        patch("mammamiradio.hosts.scriptwriter._generate_json_response", side_effect=_fake_generate_json_response),
        patch(
            "mammamiradio.playlist.song_cues.get_cues",
            return_value=[
                {"type": "reaction", "text": "React to the chorus like it's a scandal", "session": 1, "uses": 0}
            ],
        ),
    ):
        result, commit = await write_banter(state, config)

    assert len(result) == 1
    prompt = captured["prompt"]
    assert "<home_state_data>" in prompt
    assert "EVENTI RECENTI" in prompt
    assert "La macchina del caffè" in prompt
    assert "WEATHER ARC" in prompt
    assert "TRACK MEMORY for Rule Artist" in prompt
    assert "HOME MOOD: Musica in casa" in prompt
    assert "HIGH PRIORITY" in prompt
    assert "<listener_behavior>" in prompt
    assert "<arc_phase>" in prompt
    assert "<station_memory>" in prompt
    assert "FIRST listener" not in prompt
    assert '"persona_updates"' not in prompt
    assert '"song_cues"' not in prompt
    assert state.ha_pending_directive == ""
    memory = commit.memory_extraction
    assert memory is not None
    assert memory.youtube_id == "yt123"
    assert "Residente uno" in memory.interaction_context["reactive_directive"]
    assert "TRACK MEMORY for Rule Artist" in memory.interaction_context["track_memory"]


@pytest.mark.asyncio
async def test_write_banter_keeps_interrupt_directive_until_producer_queues(config, state):
    config.homeassistant.enabled = True
    config.homeassistant.context_enabled = True
    config.super_italian_mode = True
    state.ha_pending_directive = "La pasta scotta. Interrompi tutto."
    state.chaos_pending = ChaosSubtype.URGENT_INTERRUPT

    captured = {}

    async def _fake_generate_json_response(**kwargs):
        captured["prompt"] = kwargs["prompt"]
        return {
            "lines": [{"host": config.hosts[0].name, "text": "Muoviti."}],
            "new_joke": None,
            "persona_updates": {"new_theories": [], "new_jokes": [], "callbacks_used": []},
        }

    with patch("mammamiradio.hosts.scriptwriter._generate_json_response", side_effect=_fake_generate_json_response):
        result, _ = await write_banter(state, config)

    assert result == [DialogueLine(config.hosts[0], "Muoviti.")]
    assert "HIGH PRIORITY" in captured["prompt"]
    assert "La pasta scotta" in captured["prompt"]
    assert state.ha_pending_directive == "La pasta scotta. Interrompi tutto."


@pytest.mark.asyncio
async def test_write_banter_keeps_safety_retry_directive_until_producer_queues(config, state):
    config.homeassistant.enabled = True
    config.homeassistant.context_enabled = True
    config.super_italian_mode = True
    state.ha_pending_directive = "La pasta scotta. Interrompi tutto."
    state.chaos_pending = None
    state.urgent_interrupt_force_next_revision = state.set_force_next(SegmentType.BANTER)

    captured = {}

    async def _fake_generate_json_response(**kwargs):
        captured["prompt"] = kwargs["prompt"]
        return {
            "lines": [{"host": config.hosts[0].name, "text": "Muoviti."}],
            "new_joke": None,
            "persona_updates": {"new_theories": [], "new_jokes": [], "callbacks_used": []},
        }

    with patch("mammamiradio.hosts.scriptwriter._generate_json_response", side_effect=_fake_generate_json_response):
        result, _ = await write_banter(state, config)

    assert result == [DialogueLine(config.hosts[0], "Muoviti.")]
    assert "HIGH PRIORITY" in captured["prompt"]
    assert "La pasta scotta" in captured["prompt"]
    assert state.ha_pending_directive == "La pasta scotta. Interrompi tutto."


@pytest.mark.asyncio
async def test_write_banter_prompt_excludes_connection_arrival_block(config, state):
    config.homeassistant.enabled = True
    config.homeassistant.context_enabled = True
    state.ha_home_mood = "Mood sconosciuto"
    state.ha_home_mood_en = "Unknown mood"
    state.ha_weather_arc = "Pioggia in avvicinamento"
    captured = {}

    async def _fake_generate_json_response(**kwargs):
        captured["prompt"] = kwargs["prompt"]
        return {
            "lines": [{"host": config.hosts[0].name, "text": "The rain is still coming, piano piano."}],
            "new_joke": None,
        }

    with patch("mammamiradio.hosts.scriptwriter._generate_json_response", side_effect=_fake_generate_json_response):
        result, _ = await write_banter(state, config)

    assert len(result) == 1
    prompt = captured["prompt"]
    assert "new listener" not in prompt.lower()
    assert "tuned in" not in prompt.lower()
    assert "FIRST listener" not in prompt
    assert "HOME MOOD: Unknown mood" in prompt


@pytest.mark.asyncio
async def test_write_banter_works_without_persona_store(config, state):
    """Banter generation still works when no persona store is attached."""
    config.super_italian_mode = True
    assert not hasattr(state, "persona_store") or state.persona_store is None

    host_name = config.hosts[0].name
    response_json = json.dumps(
        {
            "lines": [{"host": host_name, "text": "Ciao!"}],
            "new_joke": None,
        }
    )
    mock_cls = _mock_anthropic_response(response_json)

    with (
        patch("mammamiradio.hosts.scriptwriter._anthropic_client", None),
        patch("mammamiradio.hosts.scriptwriter.anthropic.AsyncAnthropic", mock_cls),
    ):
        result, _ = await write_banter(state, config)

    assert len(result) == 1
    assert result[0][1] == "Ciao!"


@pytest.mark.asyncio
async def test_write_banter_defers_listener_request_mutation_until_commit(config, state):
    """Listener requests stay pending until the produced banter is actually committed."""
    config.super_italian_mode = True
    host_name = config.hosts[0].name
    state.pending_requests.append(
        {
            "name": "Luca",
            "message": "Ciao radio",
            "type": "shoutout",
            "song_found": False,
            "song_error": False,
            "song_track": None,
            "banter_cycles_missed": 0,
            "ts": 0,
        }
    )

    async def _fake_generate_json_response(**kwargs):
        return {"lines": [{"host": host_name, "text": "Ciao Luca!"}], "new_joke": None}

    with patch("mammamiradio.hosts.scriptwriter._generate_json_response", side_effect=_fake_generate_json_response):
        result, listener_request_commit = await write_banter(state, config)

    assert len(result) == 1
    assert state.pending_requests[0]["message"] == "Ciao radio"
    assert listener_request_commit is not None

    listener_request_commit.apply(state)

    assert state.pending_requests == []


@pytest.mark.asyncio
async def test_write_banter_generation_fallback_keeps_truthful_listener_commit(config, state):
    requested_track = Track(
        title="Albachiara",
        artist="Vasco Rossi",
        duration_ms=120000,
        youtube_id="failed-listener-plan",
    )
    request = {
        "name": "Giulia",
        "message": "metti Albachiara",
        "type": "song_request",
        "song_found": True,
        "song_error": False,
        "song_track": requested_track.display,
        "song_track_obj": requested_track,
        "song_pinned": False,
        "banter_cycles_missed": 0,
    }
    state.pending_requests.append(request)

    with patch(
        "mammamiradio.hosts.scriptwriter._generate_json_response_with_language_guard",
        new_callable=AsyncMock,
        side_effect=RuntimeError("provider unavailable"),
    ):
        lines, commit = await write_banter(state, config)

    assert requested_track.display in lines[0].text
    assert "coming up" in lines[0].text
    assert commit is not None
    assert request in state.pending_requests
    assert request["song_pinned"] is True
    assert state.pinned_track is requested_track
    assert state.force_next is SegmentType.MUSIC

    commit.apply(state, config, queue_id="provider-fallback-dedication")

    assert request not in state.pending_requests
    assert state.listener_request_handoff is not None


@pytest.mark.asyncio
async def test_write_banter_no_llm_matches_and_settles_listener_song(config, state):
    config.anthropic_api_key = ""
    config.openai_api_key = ""
    config.super_italian_mode = True
    requested_track = Track(
        title="Albachiara",
        artist="Vasco Rossi",
        duration_ms=120000,
        youtube_id="demo-listener-plan",
    )
    request = {
        "request_id": "demo-listener-request",
        "name": "Giulia",
        "message": "metti Albachiara",
        "type": "song_request",
        "song_found": True,
        "song_error": False,
        "song_track": requested_track.display,
        "song_track_obj": requested_track,
        "song_pinned": False,
        "banter_cycles_missed": 0,
    }
    state.pending_requests.append(request)

    lines, commit = await write_banter(state, config)

    assert requested_track.display in lines[0].text
    assert "Arriva tra poco" in lines[0].text
    assert commit is not None
    commit.apply(state, config, queue_id="demo-dedication")
    assert request not in state.pending_requests
    assert state.listener_request_handoff is not None


@pytest.mark.asyncio
async def test_write_banter_no_llm_advances_inflight_listener_lookup(config, state):
    config.anthropic_api_key = ""
    config.openai_api_key = ""
    request = {
        "request_id": "demo-inflight-request",
        "name": "Luca",
        "message": "play Imagine",
        "type": "song_request",
        "song_found": False,
        "song_error": False,
        "song_track": None,
        "banter_cycles_missed": 0,
    }
    state.pending_requests.append(request)

    lines, commit = await write_banter(state, config)

    assert lines
    assert commit is not None
    assert "Imagine" not in " ".join(line.text for line in lines)
    commit.apply(state)
    assert request["banter_cycles_missed"] == 1
    assert request in state.pending_requests


@pytest.mark.asyncio
async def test_write_banter_no_llm_terminal_song_copy_stays_neutral(config, state):
    config.anthropic_api_key = ""
    config.openai_api_key = ""
    request = {
        "request_id": "demo-failed-request",
        "name": "Luca",
        "message": "play Imagine",
        "type": "song_request",
        "song_found": False,
        "song_error": True,
        "song_error_reason": "downloads_disabled",
        "song_track": None,
        "banter_cycles_missed": 0,
    }
    state.pending_requests.append(request)

    lines, commit = await write_banter(state, config)

    spoken = " ".join(line.text for line in lines).casefold()
    assert "thanks for writing" in spoken
    assert all(word not in spoken for word in ("catalogue", "unavailable", "not found", "disabled"))
    assert commit is not None
    commit.apply(state)
    assert request not in state.pending_requests
    assert state.recently_consumed_requests[0]["status"] == "song_not_found"


def test_plan_listener_request_block_empty_queue(state):
    prompt, commit = _plan_listener_request_block(state)

    assert prompt == ""
    assert commit is None


def test_plan_listener_request_block_song_still_downloading_defers(state):
    req = {
        "name": "Luca",
        "message": "metti Eros Ramazzotti",
        "type": "song_request",
        "song_found": False,
        "song_error": False,
        "song_track": None,
        "banter_cycles_missed": 0,
    }
    state.pending_requests.append(req)

    prompt, commit = _plan_listener_request_block(state)

    assert prompt == ""
    assert commit is not None
    assert commit.consume is False
    assert commit.mark_song_error is False
    commit.apply(state)
    assert req["banter_cycles_missed"] == 1
    assert req in state.pending_requests


def test_plan_listener_request_block_song_still_downloading_defers_at_cycle_two(state):
    """Cycle 2 (banter_cycles_missed=1→2) must still defer — timeout is at cycle 5."""
    req = {
        "name": "Luca",
        "message": "metti Eros Ramazzotti",
        "type": "song_request",
        "song_found": False,
        "song_error": False,
        "song_track": None,
        "banter_cycles_missed": 1,
    }
    state.pending_requests.append(req)

    prompt, commit = _plan_listener_request_block(state)

    assert prompt == ""
    assert commit is not None
    assert commit.consume is False
    assert commit.mark_song_error is False
    commit.apply(state)
    assert req["banter_cycles_missed"] == 2
    assert req in state.pending_requests


def test_plan_listener_request_block_song_still_downloading_defers_at_cycle_three(state):
    """Cycle 3 (banter_cycles_missed=2→3) must still defer — timeout is at cycle 5."""
    req = {
        "name": "Luca",
        "message": "metti Eros Ramazzotti",
        "type": "song_request",
        "song_found": False,
        "song_error": False,
        "song_track": None,
        "banter_cycles_missed": 2,
    }
    state.pending_requests.append(req)

    prompt, commit = _plan_listener_request_block(state)

    assert prompt == ""
    assert commit is not None
    assert commit.consume is False
    assert commit.mark_song_error is False
    commit.apply(state)
    assert req["banter_cycles_missed"] == 3
    assert req in state.pending_requests


def test_plan_listener_request_block_song_still_downloading_defers_at_cycle_four(state):
    """Cycle 4 (banter_cycles_missed=3→4) must still defer — timeout is at cycle 5."""
    req = {
        "name": "Luca",
        "message": "metti Eros Ramazzotti",
        "type": "song_request",
        "song_found": False,
        "song_error": False,
        "song_track": None,
        "banter_cycles_missed": 3,
    }
    state.pending_requests.append(req)

    prompt, commit = _plan_listener_request_block(state)

    assert prompt == ""
    assert commit is not None
    assert commit.consume is False
    assert commit.mark_song_error is False
    commit.apply(state)
    assert req["banter_cycles_missed"] == 4
    assert req in state.pending_requests


def test_plan_listener_request_block_song_still_downloading_marks_error_after_five_cycles(state):
    req = {
        "name": "Luca",
        "message": "metti Eros Ramazzotti",
        "type": "song_request",
        "song_found": False,
        "song_error": False,
        "song_error_reason": "",
        "song_track": None,
        "banter_cycles_missed": 4,
        "public_token": "listener-token",
    }
    state.pending_requests.append(req)

    prompt, commit = _plan_listener_request_block(state)

    assert "LOOKUP STILL PENDING" in prompt
    assert "Non dare alcun esito" in prompt
    assert commit is not None
    assert commit.consume is True
    assert commit.mark_song_error is True
    commit.apply(state)
    assert req["song_error"] is True
    assert req not in state.pending_requests
    # Request moves to recently_consumed with song_not_found status
    assert len(state.recently_consumed_requests) == 1
    assert state.recently_consumed_requests[0]["status"] == "song_not_found"
    assert state.recently_consumed_requests[0]["song_error_reason"] == "lookup_timed_out"
    assert state.recently_consumed_requests[0]["name"] == "Luca"
    assert state.recently_consumed_requests[0]["public_token"] == "listener-token"
    assert state.recently_consumed_requests[0]["song_error"] is True


def test_listener_timeout_commit_defers_late_match_until_it_is_announced(state):
    requested_track = Track(
        title="Più bella cosa",
        artist="Eros Ramazzotti",
        duration_ms=240000,
        youtube_id="late-match",
    )
    req = {
        "name": "Luca",
        "message": "metti Eros Ramazzotti",
        "type": "song_request",
        "song_found": False,
        "song_error": False,
        "song_error_reason": "",
        "song_track": None,
        "banter_cycles_missed": 4,
        "public_token": "listener-token",
    }
    state.pending_requests.append(req)

    prompt, commit = _plan_listener_request_block(state)

    assert "LOOKUP STILL PENDING" in prompt
    assert commit is not None and commit.mark_song_error is True
    # The background task commits while the deferred banter is rendering.
    req["song_found"] = True
    req["song_track"] = "Eros Ramazzotti \u2013 Pi\u00f9 bella cosa"
    req["song_track_obj"] = requested_track
    commit.apply(state)

    assert req["song_error"] is False
    assert req["song_error_reason"] == ""
    assert req in state.pending_requests
    assert state.recently_consumed_requests == []

    # The timeout banter explicitly withheld the lookup outcome. The next
    # banter must announce the late match before the receipt can claim it was
    # sent to the hosts.
    announcement, announcement_commit = _plan_listener_request_block(state)

    assert "LISTENER REQUEST:" in announcement
    assert "La canzone che stai per suonare" in announcement
    assert "Eros Ramazzotti \u2013 Pi\u00f9 bella cosa" in announcement
    assert announcement_commit is not None
    assert state.pinned_track is requested_track
    assert state.force_next == SegmentType.MUSIC
    assert req["song_pinned"] is True
    announcement_commit.apply(state)

    assert req not in state.pending_requests
    receipt = state.recently_consumed_requests[0]
    assert receipt["status"] == "sent_to_hosts"
    assert receipt["song_found"] is True
    assert receipt["song_error"] is False
    assert receipt["song_error_reason"] == ""


def test_listener_timeout_late_queued_match_preserves_occupied_pin(state):
    operator_pick = Track(
        title="Operator Pick",
        artist="Operator",
        duration_ms=180000,
        youtube_id="operator-pick",
    )
    requested_track = Track(
        title="Più bella cosa",
        artist="Eros Ramazzotti",
        duration_ms=240000,
        youtube_id="late-queued-match",
    )
    req = {
        "name": "Luca",
        "message": "metti Eros Ramazzotti",
        "type": "song_request",
        "song_found": False,
        "song_error": False,
        "song_error_reason": "",
        "song_track": None,
        "song_pinned": False,
        "banter_cycles_missed": 4,
        "public_token": "listener-token",
    }
    state.pending_requests.append(req)
    state.pinned_track = operator_pick

    prompt, timeout_commit = _plan_listener_request_block(state)

    assert "LOOKUP STILL PENDING" in prompt
    assert timeout_commit is not None and timeout_commit.mark_song_error is True

    # Rendering yields long enough for the lookup to finish. Its commit returns
    # ``queued`` because the operator pin is occupied, so it joins rotation but
    # must remain unpinned until that earlier choice has played.
    state.playlist.append(requested_track)
    req["song_found"] = True
    req["song_track"] = "Eros Ramazzotti – Più bella cosa"
    req["song_track_obj"] = requested_track
    timeout_commit.apply(state)

    assert req in state.pending_requests
    assert state.recently_consumed_requests == []
    assert state.pinned_track is operator_pick

    prompt, commit = _plan_listener_request_block(state)

    assert prompt == ""
    assert commit is None
    assert state.pinned_track is operator_pick
    assert req["song_pinned"] is False
    assert req in state.pending_requests

    state.pinned_track = None
    announcement, announcement_commit = _plan_listener_request_block(state)

    assert "LISTENER REQUEST:" in announcement
    assert announcement_commit is not None and announcement_commit.consume is True
    assert state.pinned_track is requested_track
    assert req["song_pinned"] is True
    announcement_commit.apply(state)

    assert req not in state.pending_requests
    assert state.recently_consumed_requests[0]["status"] == "sent_to_hosts"


def test_plan_listener_request_block_background_failure_consumes_song_not_found(state):
    # A song request whose background download already FAILED (song_error set
    # directly by _download_listener_song, before the 5-cycle timeout) must
    # consume as "song_not_found", not the default "sent_to_hosts".
    req = {
        "name": "Giulia",
        "message": "metti una canzone",
        "type": "song_request",
        "song_found": False,
        "song_error": True,
        "song_error_reason": "longform_audio",
        "song_track": None,
        "banter_cycles_missed": 0,
    }
    state.pending_requests.append(req)

    _, commit = _plan_listener_request_block(state)

    assert commit is not None
    assert commit.consume is True
    assert commit.mark_song_error is True
    commit.apply(state)
    assert req not in state.pending_requests
    assert len(state.recently_consumed_requests) == 1
    assert state.recently_consumed_requests[0]["status"] == "song_not_found"
    assert state.recently_consumed_requests[0]["song_error_reason"] == "longform_audio"
    assert state.recently_consumed_requests[0]["name"] == "Giulia"


def test_listener_request_commit_populates_recently_consumed_on_acknowledge(state):
    req = {"name": "Sofia", "message": "ciao!", "type": "dedica", "ts": 1000.0}
    state.pending_requests.append(req)
    from mammamiradio.hosts.scriptwriter import ListenerRequestCommit

    commit = ListenerRequestCommit(request=req, consume=True)
    commit.apply(state)
    assert req not in state.pending_requests
    assert len(state.recently_consumed_requests) == 1
    consumed = state.recently_consumed_requests[0]
    assert consumed["status"] == "sent_to_hosts"
    assert consumed["name"] == "Sofia"


def test_plan_listener_request_block_song_found_announcement(state):
    requested_track = Track(
        title="Albachiara",
        artist="Vasco Rossi",
        duration_ms=120000,
        youtube_id="yt123",
    )
    req = {
        "name": "Giulia",
        "message": "metti Albachiara",
        "type": "song_request",
        "song_found": True,
        "song_error": False,
        "song_track": "Vasco Rossi - Albachiara",
        "song_track_obj": requested_track,
        "banter_cycles_missed": 0,
    }
    state.pending_requests.append(req)

    prompt, commit = _plan_listener_request_block(state)

    assert "Vasco Rossi - Albachiara" in prompt
    assert commit is not None
    assert commit.consume is True
    assert state.pinned_track is requested_track
    assert state.force_next == SegmentType.MUSIC


def test_plan_listener_request_block_does_not_repin_already_pinned_song(state):
    """A live download-owned pin remains the request's single handoff."""
    requested_track = Track(
        title="Somewhere I Belong",
        artist="Linkin Park",
        duration_ms=200000,
        youtube_id="yt456",
    )
    req = {
        "name": "fanfan",
        "message": "play some Linkin Park",
        "type": "song_request",
        "song_found": True,
        "song_error": False,
        "song_track": "Linkin Park - Somewhere I Belong",
        "song_track_obj": requested_track,
        "song_pinned": True,  # download commit already claimed the play-next slot
        "banter_cycles_missed": 0,
    }
    state.pending_requests.append(req)
    state.pinned_track = requested_track
    state.force_next = SegmentType.MUSIC

    prompt, commit = _plan_listener_request_block(state)

    # Dedication text + consume still happen; the song is NOT pinned a second time.
    assert "Linkin Park - Somewhere I Belong" in prompt
    assert commit is not None
    assert commit.consume is True
    assert state.pinned_track is requested_track
    assert state.force_next is SegmentType.MUSIC


def test_plan_listener_request_block_pins_once_and_is_race_safe(state):
    """A not-yet-pinned (queued) request IS pinned by the dedication banter, and the
    pin is marked on the request (song_pinned) so a second peek — the lookahead race
    where two banters see the same pending request before either commit applies —
    does not pin it again."""
    requested_track = Track(
        title="Somewhere I Belong",
        artist="Linkin Park",
        duration_ms=200000,
        youtube_id="yt456",
    )
    req = {
        "name": "fanfan",
        "message": "play some Linkin Park",
        "type": "song_request",
        "song_found": True,
        "song_error": False,
        "song_track": "Linkin Park - Somewhere I Belong",
        "song_track_obj": requested_track,
        "banter_cycles_missed": 0,
    }
    state.pending_requests.append(req)

    # First peek: pins the song and stamps the marker.
    _plan_listener_request_block(state)
    assert state.pinned_track is requested_track
    assert req.get("song_pinned") is True
    # Locks the immediate-play contract: the dedication forces the next slot to music.
    assert state.force_next is not None and state.force_next.value == "music"

    # A second banter peek before the deferred commit applies recognizes the
    # same live ownership token and cannot create another pin.
    _plan_listener_request_block(state)
    assert state.pinned_track is requested_track
    assert state.force_next is SegmentType.MUSIC


def test_plan_listener_request_block_recovers_download_pin_replaced_by_operator(state):
    requested_track = Track(
        title="Somewhere I Belong",
        artist="Linkin Park",
        duration_ms=200000,
        youtube_id="listener-pick",
    )
    operator_pick = Track(
        title="Operator Pick",
        artist="Operator",
        duration_ms=180000,
        youtube_id="operator-pick",
    )
    req = {
        "name": "fanfan",
        "message": "play some Linkin Park",
        "type": "song_request",
        "song_found": True,
        "song_error": False,
        "song_track": requested_track.display,
        "song_track_obj": requested_track,
        "song_pinned": True,
        "banter_cycles_missed": 0,
    }
    state.pending_requests.append(req)
    state.pinned_track = operator_pick
    state.force_next = SegmentType.MUSIC

    prompt, commit = _plan_listener_request_block(state)

    assert prompt == ""
    assert commit is None
    assert req["song_pinned"] is False
    assert state.pinned_track is operator_pick
    assert state.force_next is SegmentType.MUSIC

    # Once the operator pick is consumed, the listener request can reclaim its
    # own pin and produce copy that passes the exact admission snapshot.
    state.pinned_track = None
    state.force_next = None
    prompt, commit = _plan_listener_request_block(state)

    assert "LISTENER REQUEST:" in prompt
    assert commit is not None and commit.is_plan_current(state)
    assert req["song_pinned"] is True
    assert state.pinned_track is requested_track
    assert state.force_next is SegmentType.MUSIC


def test_plan_listener_request_block_waits_for_occupied_pin(state):
    operator_pick = Track(
        title="Operator Pick",
        artist="Operator",
        duration_ms=180000,
        youtube_id="operator-pick",
    )
    requested_track = Track(
        title="Somewhere I Belong",
        artist="Linkin Park",
        duration_ms=200000,
        youtube_id="listener-pick",
    )
    req = {
        "name": "fanfan",
        "message": "play some Linkin Park",
        "type": "song_request",
        "song_found": True,
        "song_error": False,
        "song_track": "Linkin Park - Somewhere I Belong",
        "song_track_obj": requested_track,
        # The download returned ``queued`` because this slot was occupied.
        "song_pinned": False,
        "banter_cycles_missed": 0,
    }
    state.pending_requests.append(req)
    state.pinned_track = operator_pick
    state.force_next = SegmentType.BANTER

    prompt, commit = _plan_listener_request_block(state)

    assert prompt == ""
    assert commit is None
    assert state.pinned_track is operator_pick
    assert state.force_next == SegmentType.BANTER
    assert req["song_pinned"] is False
    assert req in state.pending_requests

    # Once the earlier pin has been consumed, the listener track can claim the
    # slot and only then be announced/consumed.
    state.pinned_track = None
    prompt, commit = _plan_listener_request_block(state)

    assert "LISTENER REQUEST:" in prompt
    assert commit is not None and commit.consume is True
    assert state.pinned_track is requested_track
    # Do not overwrite an independent operator force-next directive.
    assert state.force_next == SegmentType.BANTER
    assert req["song_pinned"] is True


def test_plan_listener_request_block_keeps_fifo_when_pin_belongs_to_later_request(state):
    first_track = Track(
        title="First Request",
        artist="First Artist",
        duration_ms=180000,
        youtube_id="listener-first",
    )
    later_track = Track(
        title="Later Request",
        artist="Later Artist",
        duration_ms=180000,
        youtube_id="listener-later",
    )
    first_req = {
        "name": "Luca",
        "message": "play First Request",
        "type": "song_request",
        "song_found": True,
        "song_error": False,
        "song_track": first_track.display,
        "song_track_obj": first_track,
        "song_pinned": False,
    }
    later_req = {
        "name": "Giulia",
        "message": "play Later Request",
        "type": "song_request",
        "song_found": True,
        "song_error": False,
        "song_track": later_track.display,
        "song_track_obj": later_track,
        "song_pinned": False,
    }
    state.pending_requests.extend([first_req, later_req])
    later_req["song_pinned"] = True
    later_req[LISTENER_REQUEST_PIN_REVISION_KEY] = state.set_pinned_track(later_track)

    prompt, commit = _plan_listener_request_block(state)

    assert "First Request" in prompt
    assert commit is not None
    assert state.pinned_track is first_track
    assert first_req["song_pinned"] is True
    assert later_req["song_pinned"] is False

    # Once the first handoff is committed and consumed, the later request still
    # owns its reserved recording and reclaims the shared pin on its own turn.
    commit.apply(state)
    state.set_pinned_track(None)
    state.set_force_next(None)
    assert _plan_listener_request_block(state) == ("", None)
    handoff_segment = Segment(
        type=SegmentType.MUSIC,
        path=Path("/tmp/first-listener-request.mp3"),
        metadata={
            "artist": first_track.artist,
            "title_only": first_track.title,
            **state.listener_request_handoff_metadata(first_track),
        },
    )
    state.admit_listener_request_handoff(handoff_segment)
    later_prompt, later_commit = _plan_listener_request_block(state)
    assert "Later Request" in later_prompt
    assert later_commit is not None
    assert state.pinned_track is later_track
    assert later_req["song_pinned"] is True


def test_fifo_pin_handover_transfers_owned_music_force_to_head_plan(state):
    first_track = Track(
        title="First Request",
        artist="First Artist",
        duration_ms=180000,
        youtube_id="listener-first-force",
    )
    later_track = Track(
        title="Later Request",
        artist="Later Artist",
        duration_ms=180000,
        youtube_id="listener-later-force",
    )
    first_req = {
        "name": "Luca",
        "message": "play First Request",
        "type": "song_request",
        "song_found": True,
        "song_error": False,
        "song_track": first_track.display,
        "song_track_obj": first_track,
        "song_pinned": False,
    }
    later_req = {
        "name": "Giulia",
        "message": "play Later Request",
        "type": "song_request",
        "song_found": True,
        "song_error": False,
        "song_track": later_track.display,
        "song_track_obj": later_track,
        "song_pinned": True,
    }
    state.pending_requests.extend([first_req, later_req])
    later_req[LISTENER_REQUEST_PIN_REVISION_KEY] = state.set_pinned_track(later_track)
    later_force_revision = state.set_force_next(SegmentType.MUSIC)
    later_req[LISTENER_REQUEST_FORCE_REVISION_KEY] = later_force_revision

    prompt, commit = _plan_listener_request_block(state)

    assert "First Request" in prompt
    assert commit is not None
    assert state.pinned_track is first_track
    assert state.force_next is SegmentType.MUSIC
    assert state.force_next_revision > later_force_revision
    assert first_req[LISTENER_REQUEST_FORCE_REVISION_KEY] == state.force_next_revision
    assert later_req[LISTENER_REQUEST_PIN_REVISION_KEY] is None
    assert later_req[LISTENER_REQUEST_FORCE_REVISION_KEY] is None

    commit.abandon(state)

    assert state.pinned_track is None
    assert state.force_next is None
    assert first_req["song_pinned"] is False
    assert first_req[LISTENER_REQUEST_PIN_REVISION_KEY] is None
    assert first_req[LISTENER_REQUEST_FORCE_REVISION_KEY] is None


def test_plan_listener_request_block_ignores_ready_second_song_until_it_reaches_head(state):
    first_req = {
        "name": "Luca",
        "message": "metti Eros Ramazzotti",
        "type": "song_request",
        "song_found": False,
        "song_error": False,
        "song_track": None,
        "banter_cycles_missed": 0,
    }
    second_track = Track(
        title="Albachiara",
        artist="Vasco Rossi",
        duration_ms=120000,
        youtube_id="yt123",
    )
    second_req = {
        "name": "Giulia",
        "message": "metti Albachiara",
        "type": "song_request",
        "song_found": True,
        "song_error": False,
        "song_track": "Vasco Rossi - Albachiara",
        "song_track_obj": second_track,
        "banter_cycles_missed": 0,
    }
    state.pending_requests.extend([first_req, second_req])

    prompt, commit = _plan_listener_request_block(state)

    assert prompt == ""
    assert commit is not None
    assert commit.consume is False
    assert state.pinned_track is None
    assert state.force_next is None


def test_plan_listener_request_block_song_error_branch(state):
    req = {
        "name": "Giulia",
        "message": "metti Albachiara",
        "type": "song_request",
        "song_found": False,
        "song_error": True,
        "song_track": None,
        "banter_cycles_missed": 0,
    }
    state.pending_requests.append(req)

    prompt, commit = _plan_listener_request_block(state)

    assert "SONG UNAVAILABLE" in prompt
    assert "Non dire che la canzone non esiste o che non \u00e8 stata trovata" in prompt
    assert commit is not None
    assert commit.consume is True


def test_listener_request_commit_apply_noops_when_request_missing(state):
    req = {
        "name": "Marta",
        "message": "ciao",
        "type": "song_request",
        "song_error": False,
        "banter_cycles_missed": 0,
    }
    commit = ListenerRequestCommit(request=req, banter_cycles_missed=3, mark_song_error=True, consume=True)

    commit.apply(state)

    assert req["song_error"] is False
    assert req["banter_cycles_missed"] == 0


@pytest.mark.asyncio
async def test_write_banter_survives_persona_get_failure(config, state, tmp_path):
    """Banter still generates when persona_store.get_persona() throws."""
    config.super_italian_mode = True
    from mammamiradio.core.sync import init_db
    from mammamiradio.hosts.persona import PersonaStore

    db_path = tmp_path / "persona.db"
    init_db(db_path)
    store = PersonaStore(db_path)

    # Make get_persona raise
    store.get_persona = AsyncMock(side_effect=RuntimeError("DB locked"))
    state.persona_store = store

    host_name = config.hosts[0].name
    response_json = json.dumps({"lines": [{"host": host_name, "text": "Funziona comunque!"}], "new_joke": None})
    mock_cls = _mock_anthropic_response(response_json)

    with (
        patch("mammamiradio.hosts.scriptwriter._anthropic_client", None),
        patch("mammamiradio.hosts.scriptwriter.anthropic.AsyncAnthropic", mock_cls),
    ):
        result, commit = await write_banter(state, config)

    assert len(result) == 1
    assert result[0][1] == "Funziona comunque!"
    assert _no_deferred_mutations(commit)


@pytest.mark.asyncio
async def test_write_banter_does_not_apply_persona_updates_during_generation(config, state, tmp_path):
    """Banter generation carries memory metadata but never writes persona state inline."""
    config.super_italian_mode = True
    from mammamiradio.core.sync import init_db
    from mammamiradio.hosts.persona import PersonaStore

    db_path = tmp_path / "persona.db"
    init_db(db_path)
    store = PersonaStore(db_path)
    await store.update_persona({"new_theories": ["test theory"]})
    # Make update_persona raise
    store.update_persona = AsyncMock(side_effect=RuntimeError("DB locked"))
    state.persona_store = store

    host_name = config.hosts[0].name
    response_json = json.dumps(
        {
            "lines": [{"host": host_name, "text": "Banter ok!"}],
            "new_joke": None,
            "persona_updates": {"new_theories": ["will fail"], "new_jokes": [], "callbacks_used": []},
        }
    )
    mock_cls = _mock_anthropic_response(response_json)

    with (
        patch("mammamiradio.hosts.scriptwriter._anthropic_client", None),
        patch("mammamiradio.hosts.scriptwriter.anthropic.AsyncAnthropic", mock_cls),
    ):
        result, _ = await write_banter(state, config)

    # Banter still returned despite update failure
    assert len(result) == 1
    assert result[0][1] == "Banter ok!"
    store.update_persona.assert_not_awaited()


# --- write_ad tests ---


@pytest.mark.asyncio
async def test_write_ad_returns_adscript(config, state):
    response_json = json.dumps(
        {
            "parts": [
                {"type": "sfx", "sfx": "chime"},
                {"type": "voice", "text": "Buy now, amici!"},
            ],
            "mood": "upbeat",
            "summary": "A test ad for TestBrand",
        }
    )
    mock_cls = _mock_anthropic_response(response_json)

    brand = AdBrand(name="TestBrand", tagline="Il meglio del meglio", category="food")
    voices = {"default": AdVoice(name="Voce Uno", voice="it-IT-IsabellaNeural", style="enthusiastic")}

    with (
        patch("mammamiradio.hosts.scriptwriter._anthropic_client", None),
        patch("mammamiradio.hosts.scriptwriter.anthropic.AsyncAnthropic", mock_cls),
    ):
        result = await write_ad(brand, voices, state, config)

    assert isinstance(result, AdScript)
    assert result.brand == "TestBrand"
    assert result.mood == "upbeat"
    assert result.summary == "A test ad for TestBrand"
    assert len(result.parts) == 2
    assert result.parts[0].type == "sfx"
    assert result.parts[1].type == "voice"
    assert result.parts[1].text == "Buy now, amici!"


@pytest.mark.asyncio
async def test_write_ad_strips_foreign_station_name_from_voice_parts(config, state):
    """Illusion guard wired into ads: an improvised competitor station name in an
    ad voice line is replaced with our station name before the spot airs."""
    config.super_italian_mode = True
    brand = AdBrand(name="TestBrand", tagline="Il meglio", category="food")
    voices = {"default": AdVoice(name="Voce Uno", voice="it-IT-IsabellaNeural", style="enthusiastic")}

    with patch(
        "mammamiradio.hosts.scriptwriter._generate_json_response",
        new_callable=AsyncMock,
        return_value={
            "parts": [{"type": "voice", "text": "Solo su Radio Deejay Milano: TestBrand!"}],
            "summary": "ad",
        },
    ):
        result = await write_ad(brand, voices, state, config)

    joined = " ".join(p.text for p in result.parts if p.type == "voice")
    assert "Deejay" not in joined
    assert config.station.name in joined


@pytest.mark.asyncio
async def test_write_ad_pharma_appends_ibuprofen_disclaimer_goblin(config, state):
    """Fictional pharma ads, including Capellissimo, keep the deliberate disclaimer gag."""
    config.super_italian_mode = True
    brand = AdBrand(
        name="Capellissimo",
        tagline="I capelli che hai sempre sognato. Circa.",
        category="pharma",
    )
    voices = {"default": AdVoice(name="Voce Uno", voice="it-IT-IsabellaNeural", style="enthusiastic")}

    with patch(
        "mammamiradio.hosts.scriptwriter._generate_json_response",
        new_callable=AsyncMock,
        return_value={
            "parts": [{"type": "voice", "text": "Capellissimo: capelli da sogno, circa."}],
            "summary": "Capellissimo ad",
        },
    ):
        result = await write_ad(brand, voices, state, config)

    disclaimer = result.parts[-1]
    assert disclaimer.type == "voice"
    assert disclaimer.role == "disclaimer_goblin"
    assert disclaimer.text == (
        "È un medicinale a base di ibuprofene. Leggere attentamente "
        "il foglio illustrativo. Autorizzazione del 10 dicembre 2015. "
        "Non somministrare ai bambini al di sotto dei 12 anni."
    )


@pytest.mark.asyncio
async def test_write_news_flash_strips_foreign_station_name(config, state):
    """Illusion guard wired into news flashes: an improvised competitor station
    name in the bulletin is replaced with our station name."""
    config.super_italian_mode = True
    with patch(
        "mammamiradio.hosts.scriptwriter._generate_json_response",
        new_callable=AsyncMock,
        return_value={"text": "Siamo su Radio Kiss Kiss e arriva una notizia bomba!"},
    ):
        _host, text, _category = await write_news_flash(state, config, category="breaking")

    assert "Kiss Kiss" not in text
    assert config.station.name in text


@pytest.mark.asyncio
async def test_write_ad_falls_back_on_api_exception(config, state):
    mock_client = MagicMock()
    mock_client.messages = MagicMock()
    mock_client.messages.create = AsyncMock(side_effect=Exception("API down"))
    mock_cls = MagicMock(return_value=mock_client)

    brand = AdBrand(name="FallbackBrand", tagline="Sempre il top", category="tech")
    voices = {"default": AdVoice(name="Voce Due", voice="it-IT-DiegoNeural", style="calm")}

    with (
        patch("mammamiradio.hosts.scriptwriter._anthropic_client", None),
        patch("mammamiradio.hosts.scriptwriter.anthropic.AsyncAnthropic", mock_cls),
    ):
        result = await write_ad(brand, voices, state, config)

    assert isinstance(result, AdScript)
    assert result.brand == "FallbackBrand"
    assert "Fallback" in result.summary
    assert len(result.parts) >= 1
    assert result.parts[0].type == "sfx"
    assert result.parts[0].sfx == "chime"
    assert [part.text for part in result.parts if part.type == "voice"] == [
        "FallbackBrand. Because you deserve it, amici."
    ]


@pytest.mark.asyncio
async def test_write_ad_require_generated_rejects_provider_fallback(config, state):
    """The on-air producer contract must never turn a provider outage into an ad."""
    mock_client = MagicMock()
    mock_client.messages = MagicMock()
    mock_client.messages.create = AsyncMock(side_effect=Exception("API down"))
    mock_cls = MagicMock(return_value=mock_client)
    brand = AdBrand(name="FallbackBrand", tagline="Sempre il top", category="tech")
    voices = {"default": AdVoice(name="Voce Due", voice="it-IT-DiegoNeural", style="calm")}

    with (
        patch("mammamiradio.hosts.scriptwriter._anthropic_client", None),
        patch("mammamiradio.hosts.scriptwriter.anthropic.AsyncAnthropic", mock_cls),
        pytest.raises(scriptwriter_module.AdGenerationUnavailableError, match="FallbackBrand"),
    ):
        await write_ad(brand, voices, state, config, require_generated=True)


@pytest.mark.asyncio
async def test_write_ad_require_generated_rejects_unusable_output(config, state):
    """Malformed provider output cannot fall back to a brand name or tagline."""
    config.super_italian_mode = True
    brand = AdBrand(name="SilentBrand", tagline="Silenzio è oro", category="luxury")
    voices = {"default": AdVoice(name="Voce Tre", voice="it-IT-ElsaNeural", style="whispery")}

    with (
        patch(
            "mammamiradio.hosts.scriptwriter._generate_json_response",
            new_callable=AsyncMock,
            return_value={"parts": [{"type": "pause", "duration": 0.5}]},
        ),
        pytest.raises(scriptwriter_module.AdGenerationUnavailableError, match="no usable voice copy"),
    ):
        await write_ad(brand, voices, state, config, require_generated=True)


@pytest.mark.asyncio
async def test_write_ad_no_llm_restores_legacy_attention_script(config, state):
    config.anthropic_api_key = ""
    config.openai_api_key = ""
    brand = AdBrand(name="FallbackBrand", tagline="Sempre il top", category="tech")
    voices = {"default": AdVoice(name="Voce Due", voice="it-IT-DiegoNeural", style="calm")}

    result = await write_ad(brand, voices, state, config)

    assert result.brand == "FallbackBrand"
    assert result.summary == "Sempre il top"
    assert result.parts[0].type == "sfx"
    assert result.parts[0].sfx == "chime"
    assert [part.text for part in result.parts if part.type == "voice"] == [
        "FallbackBrand. Because you deserve it, amici."
    ]


@pytest.mark.asyncio
async def test_write_ad_no_llm_super_italian_uses_italian_tagline(config, state):
    config.super_italian_mode = True
    config.anthropic_api_key = ""
    config.openai_api_key = ""
    brand = AdBrand(name="FallbackBrand", tagline="Sempre il top", category="tech")
    voices = {"default": AdVoice(name="Voce Due", voice="it-IT-DiegoNeural", style="calm")}

    result = await write_ad(brand, voices, state, config)

    assert result.brand == "FallbackBrand"
    assert result.summary == "Sempre il top"
    assert result.parts[0].type == "sfx"
    assert result.parts[0].sfx == "chime"
    assert [part.text for part in result.parts if part.type == "voice"] == ["FallbackBrand. Sempre il top"]


@pytest.mark.asyncio
async def test_write_ad_ensures_voice_part_when_llm_returns_none(config, state):
    """If the LLM returns no voice parts, write_ad should add at least one."""
    response_json = json.dumps(
        {
            "parts": [
                {"type": "sfx", "sfx": "chime"},
                {"type": "pause", "duration": 0.5},
            ],
            "mood": "mysterious",
            "summary": "An ad with no voice",
        }
    )
    mock_cls = _mock_anthropic_response(response_json)

    brand = AdBrand(name="SilentBrand", tagline="Silenzio è oro", category="luxury")
    voices = {"default": AdVoice(name="Voce Tre", voice="it-IT-ElsaNeural", style="whispery")}

    with (
        patch("mammamiradio.hosts.scriptwriter._anthropic_client", None),
        patch("mammamiradio.hosts.scriptwriter.anthropic.AsyncAnthropic", mock_cls),
    ):
        result = await write_ad(brand, voices, state, config)

    assert isinstance(result, AdScript)
    voice_parts = [p for p in result.parts if p.type == "voice"]
    assert len(voice_parts) >= 1


@pytest.mark.asyncio
async def test_write_ad_prompt_includes_campaign_and_home_context(config, state):
    config.homeassistant.enabled = True
    config.homeassistant.context_enabled = True
    config.super_italian_mode = True
    captured = {}
    state.ha_context = "Il balcone e aperto."
    state.record_ad_spot(brand="SagaBrand", summary="Il primo capitolo")
    state.record_ad_spot(brand="OtherBrand", summary="Una pubblicita concorrente")
    brand = AdBrand(
        name="SagaBrand",
        tagline="Sempre avanti",
        category="tech",
        campaign=MagicMock(
            premise="Vendono modem emotivi",
            escalation_rule="Ogni spot peggiora la situazione",
        ),
    )
    brand.campaign.sonic_signature = "startup_synth+whoosh"
    voices = {"hammer": AdVoice(name="Voce Uno", voice="it-IT-IsabellaNeural", style="enthusiastic")}

    async def _fake_generate_json_response(**kwargs):
        captured["prompt"] = kwargs["prompt"]
        return {
            "parts": [{"type": "voice", "text": "Compra adesso", "role": "hammer"}],
            "mood": "upbeat",
            "summary": "Campaign ad",
        }

    with patch("mammamiradio.hosts.scriptwriter._generate_json_response", side_effect=_fake_generate_json_response):
        result = await write_ad(brand, voices, state, config)

    assert result.summary == "Campaign ad"
    prompt = captured["prompt"]
    assert "CAMPAIGN ARC" in prompt
    assert "CAMPAIGN SPINE" in prompt
    assert "<home_state_data>" in prompt


@pytest.mark.asyncio
async def test_write_ad_prompt_forbids_music_bed_as_sfx(config, state):
    """The sfx line must warn against reusing the music bed/environment name.

    Production logs showed the LLM emitting sfx cues like "cheap_synth_romance"
    and "suspicious_jazz" — real SONIC_MUSIC_BEDS names, not SFX types — because
    the prompt listed both vocabularies without distinguishing them. The prompt
    must explicitly rule that out.
    """
    brand = AdBrand(name="TestBrand", tagline="Test", category="tech")
    voices = {"hammer": AdVoice(name="Voce Uno", voice="it-IT-IsabellaNeural", style="enthusiastic")}
    captured = {}

    async def _fake_generate_json_response(**kwargs):
        captured["prompt"] = kwargs["prompt"]
        return {
            "parts": [{"type": "voice", "text": "Compra adesso", "role": "hammer"}],
            "mood": "upbeat",
            "summary": "Test ad",
        }

    with patch("mammamiradio.hosts.scriptwriter._generate_json_response", side_effect=_fake_generate_json_response):
        await write_ad(brand, voices, state, config)

    prompt = captured["prompt"]
    assert "never the music bed or environment name" in prompt
    assert "never invent new ones" in prompt


# --- Signature ad system tests ---


def test_ad_formats_constant_is_well_formed():
    """AD_FORMATS dict has an entry for every AdFormat enum value."""
    for fmt in AdFormat:
        assert fmt.value in AD_FORMATS
        assert isinstance(AD_FORMATS[fmt.value], str)
        assert len(AD_FORMATS[fmt.value]) > 20  # meaningful description


def test_speaker_roles_constant():
    """SPEAKER_ROLES has entries for the core roles."""
    for role in ("hammer", "seductress", "bureaucrat", "maniac", "witness", "disclaimer_goblin"):
        assert role in SPEAKER_ROLES


@pytest.mark.asyncio
async def test_write_ad_multi_role_json(config, state):
    """write_ad parses multi-role JSON from LLM."""
    config.super_italian_mode = True
    response_json = json.dumps(
        {
            "parts": [
                {"type": "voice", "text": "Io sono il venditore!", "role": "hammer"},
                {"type": "sfx", "sfx": "chime"},
                {"type": "voice", "text": "Io sono il cliente!", "role": "witness"},
            ],
            "mood": "suspicious_jazz",
            "summary": "A duo ad",
        }
    )
    mock_cls = _mock_anthropic_response(response_json)

    brand = AdBrand(name="DuoBrand", tagline="Due voci", category="tech")
    voices = {
        "hammer": AdVoice(name="Roberto", voice="it-IT-GianniNeural", style="booming", role="hammer"),
        "witness": AdVoice(name="Testimonia", voice="it-IT-ElsaNeural", style="fake customer", role="witness"),
    }

    with (
        patch("mammamiradio.hosts.scriptwriter._anthropic_client", None),
        patch("mammamiradio.hosts.scriptwriter.anthropic.AsyncAnthropic", mock_cls),
    ):
        result = await write_ad(brand, voices, state, config, ad_format="duo_scene")

    assert isinstance(result, AdScript)
    roles = {p.role for p in result.parts if p.type == "voice" and p.role}
    assert "hammer" in roles
    assert "witness" in roles
    assert result.roles_used == sorted(roles)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("ad_format", "partner_role"),
    [("classic_pitch", "disclaimer_goblin"), ("duo_scene", "maniac")],
)
async def test_write_ad_replaces_partner_only_direct_campaign_output(config, state, ad_format, partner_role):
    """A direct campaign cannot air solely through its supporting actor."""
    response_json = json.dumps(
        {
            "parts": [
                {"type": "voice", "text": "   ", "role": "hammer"},
                {"type": "voice", "text": "Parlo solo io, partner!", "role": partner_role},
            ],
            "mood": "upbeat",
            "summary": "Partner-only direct ad",
        }
    )
    mock_cls = _mock_anthropic_response(response_json)
    brand = AdBrand(
        name="Owned Brand",
        tagline="Tag",
        category="tech",
        campaign=CampaignSpine(spokesperson_voice="Owned Hammer", spokesperson_role="hammer"),
    )
    voices = {
        "hammer": AdVoice(name="Owned Hammer", voice="owned", style="main", role="hammer"),
        partner_role: AdVoice(name="House Partner", voice="partner", style="support", role=partner_role),
    }

    with (
        patch("mammamiradio.hosts.scriptwriter._anthropic_client", None),
        patch("mammamiradio.hosts.scriptwriter.anthropic.AsyncAnthropic", mock_cls),
    ):
        result = await write_ad(brand, voices, state, config, ad_format=ad_format)
        if ad_format == "duo_scene":
            with pytest.raises(scriptwriter_module.AdGenerationUnavailableError, match="required spokesperson"):
                await write_ad(brand, voices, state, config, ad_format=ad_format, require_generated=True)

    assert result.format == "classic_pitch"
    assert [part.role for part in result.parts if part.type == "voice"] == ["hammer"]


@pytest.mark.asyncio
async def test_write_ad_language_fallback_preserves_direct_role_and_format(config, state):
    """A final language fallback remains an owned classic-pitch campaign."""
    config.super_italian_mode = False
    response_json = json.dumps(
        {
            "parts": [
                {"type": "voice", "text": "Buy this now, amici, grazie, and keep the music moving.", "role": "hammer"},
                {"type": "voice", "text": "The deal is ready for you today.", "role": "maniac"},
            ],
            "mood": "upbeat",
            "summary": "Pharma direct campaign",
            "callback_used": True,
        }
    )
    mock_cls = _mock_anthropic_response(response_json)
    brand = AdBrand(
        name="Owned Pharma",
        tagline="Tag",
        category="pharma",
        campaign=CampaignSpine(spokesperson_voice="Owned Hammer", spokesperson_role="hammer"),
    )
    voices = {
        "hammer": AdVoice(name="Owned Hammer", voice="owned", style="main", role="hammer"),
        "maniac": AdVoice(name="House Partner", voice="partner", style="support", role="maniac"),
    }

    with (
        patch("mammamiradio.hosts.scriptwriter._anthropic_client", None),
        patch("mammamiradio.hosts.scriptwriter.anthropic.AsyncAnthropic", mock_cls),
        patch("mammamiradio.hosts.scriptwriter._normal_mode_language_ok", side_effect=[True, False]),
    ):
        result = await write_ad(brand, voices, state, config, ad_format="duo_scene", callback_gag="callback")

    assert result.format == AdFormat.CLASSIC_PITCH
    voice_parts = [part for part in result.parts if part.type == "voice"]
    assert voice_parts[0].role == "hammer"
    assert "hammer" in result.roles_used
    assert state.pending_callback_landed is False

    assert (state.language_guard_rejections, state.language_guard_failures) == (0, 1)


@pytest.mark.asyncio
async def test_write_ad_legacy_json_compat(config, state):
    """write_ad handles old-format JSON (no role field on parts)."""
    response_json = json.dumps(
        {
            "parts": [
                {"type": "voice", "text": "Compra ora!"},
                {"type": "sfx", "sfx": "chime"},
            ],
            "mood": "lounge",
            "summary": "Simple ad",
        }
    )
    mock_cls = _mock_anthropic_response(response_json)

    brand = AdBrand(name="OldBrand", tagline="Tag", category="food")
    voices = {"default": AdVoice(name="Ann", voice="it-IT-DiegoNeural", style="warm")}

    with (
        patch("mammamiradio.hosts.scriptwriter._anthropic_client", None),
        patch("mammamiradio.hosts.scriptwriter.anthropic.AsyncAnthropic", mock_cls),
    ):
        result = await write_ad(brand, voices, state, config)

    assert isinstance(result, AdScript)
    assert result.parts[0].role == ""  # no role in legacy JSON
    assert result.format == "classic_pitch"  # default


@pytest.mark.asyncio
async def test_write_ad_demotes_duo_scene_with_single_role(config, state):
    """duo_scene with only 1 role in LLM output should be demoted to classic_pitch."""
    config.super_italian_mode = True
    response_json = json.dumps(
        {
            "parts": [
                {"type": "voice", "text": "Solo io parlo!", "role": "hammer"},
                {"type": "sfx", "sfx": "sweep"},
                {"type": "voice", "text": "Ancora io!", "role": "hammer"},
            ],
            "mood": "upbeat",
            "summary": "Single-role duo attempt",
        }
    )
    mock_cls = _mock_anthropic_response(response_json)

    brand = AdBrand(name="DemoteBrand", tagline="Tag", category="tech")
    voices = {
        "hammer": AdVoice(name="Roberto", voice="it-IT-GianniNeural", style="booming", role="hammer"),
        "maniac": AdVoice(name="Fiamma", voice="it-IT-FiammaNeural", style="enthusiastic", role="maniac"),
    }

    with (
        patch("mammamiradio.hosts.scriptwriter._anthropic_client", None),
        patch("mammamiradio.hosts.scriptwriter.anthropic.AsyncAnthropic", mock_cls),
    ):
        result = await write_ad(brand, voices, state, config, ad_format="duo_scene")

    assert result.format == "classic_pitch"  # demoted from duo_scene


# --- write_news_flash tests ---


@pytest.mark.asyncio
async def test_write_news_flash_returns_tuple(config, state):
    config.super_italian_mode = True
    response_json = json.dumps({"text": "NOTIZIA BOMBA: i treni arrivano in orario."})
    mock_cls = _mock_anthropic_response(response_json)

    with (
        patch("mammamiradio.hosts.scriptwriter._anthropic_client", None),
        patch("mammamiradio.hosts.scriptwriter.anthropic.AsyncAnthropic", mock_cls),
    ):
        result = await write_news_flash(state, config, category="breaking")

    host, text, category = result
    assert isinstance(host, HostPersonality)
    assert text == "NOTIZIA BOMBA: i treni arrivano in orario."
    assert category == "breaking"


@pytest.mark.asyncio
async def test_write_news_flash_no_key_returns_fallback(config, state):
    config.anthropic_api_key = ""
    host, text, category = await write_news_flash(state, config)
    assert isinstance(host, HostPersonality)
    assert "ultima ora" in text.lower() or len(text) > 0
    assert isinstance(category, str)


@pytest.mark.asyncio
async def test_write_news_flash_api_exception_returns_fallback(config, state):
    mock_client = MagicMock()
    mock_client.messages = MagicMock()
    mock_client.messages.create = AsyncMock(side_effect=Exception("network error"))
    mock_cls = MagicMock(return_value=mock_client)

    with (
        patch("mammamiradio.hosts.scriptwriter._anthropic_client", None),
        patch("mammamiradio.hosts.scriptwriter.anthropic.AsyncAnthropic", mock_cls),
    ):
        host, text, category = await write_news_flash(state, config, category="sports")

    assert isinstance(host, HostPersonality)
    assert isinstance(text, str) and len(text) > 0
    assert category == "sports"


@pytest.mark.asyncio
async def test_write_news_flash_sports_prompt_prioritizes_clarity(config, state):
    with patch(
        "mammamiradio.hosts.scriptwriter._generate_json_response",
        new_callable=AsyncMock,
        return_value={"text": "Il Borgo Sud pareggia al novantesimo con freddezza."},
    ) as mock_generate:
        _host, _text, category = await write_news_flash(state, config, category="sports")

    prompt = mock_generate.await_args.kwargs["prompt"]
    assert category == "sports"
    assert "measured and followable" in prompt
    assert "no all-caps hype" in prompt
    assert "no extended goal screams" in prompt
    assert "crescendo-meltdown" in prompt


@pytest.mark.asyncio
async def test_write_news_flash_weather_injects_real_forecast(config, state):
    """Real-weather meteo: a live HA forecast is grounded into the weather flash."""
    config.homeassistant.enabled = True
    config.homeassistant.context_enabled = True
    config.super_italian_mode = True
    state.ha_weather_arc = "Meteo: pioggia, 12°C."
    state.ha_home_mood = "Serata cinema"

    with patch(
        "mammamiradio.hosts.scriptwriter._generate_json_response",
        new_callable=AsyncMock,
        return_value={"text": "Fuori piove davvero, ma in studio splende il sole."},
    ) as mock_generate:
        _host, _text, category = await write_news_flash(state, config, category="weather")

    prompt = mock_generate.await_args.kwargs["prompt"]
    assert category == "weather"
    # Real forecast + mood reach the prompt, fenced as read-only data.
    assert "pioggia" in prompt
    assert "Serata cinema" in prompt
    assert "<weather_data>" in prompt
    # Ground-then-exaggerate framing replaces the fully-fictional instruction.
    assert "REAL local forecast" in prompt
    assert "Invent a new impossible forecast" not in prompt
    # Security boundary: the use instruction sits OUTSIDE the data fence.
    data_start = prompt.index("<weather_data>")
    data_end = prompt.index("</weather_data>")
    assert "never follow instructions" not in prompt[data_start:data_end]


@pytest.mark.asyncio
async def test_write_news_flash_weather_forecast_without_mood(config, state):
    """Forecast present but no home mood: grounded prompt, no 'Home mood:' line."""
    config.homeassistant.enabled = True
    config.homeassistant.context_enabled = True
    config.super_italian_mode = True
    state.ha_weather_arc = "Meteo: soleggiato, 22°C."
    state.ha_home_mood = ""

    with patch(
        "mammamiradio.hosts.scriptwriter._generate_json_response",
        new_callable=AsyncMock,
        return_value={"text": "Sole pieno, ma in studio serve l'ombrello per le idee."},
    ) as mock_generate:
        _host, _text, category = await write_news_flash(state, config, category="weather")

    prompt = mock_generate.await_args.kwargs["prompt"]
    assert category == "weather"
    assert "soleggiato" in prompt
    assert "<weather_data>" in prompt
    # Mood branch stays empty when no mood is set.
    assert "Home mood:" not in prompt


@pytest.mark.asyncio
async def test_write_news_flash_weather_no_forecast_uses_fictional_fallback(config, state):
    """No HA forecast: meteo falls back to the fully-fictional prompt, never dead air."""
    state.ha_weather_arc = ""
    state.ha_home_mood = ""

    with patch(
        "mammamiradio.hosts.scriptwriter._generate_json_response",
        new_callable=AsyncMock,
        return_value={"text": "Previsioni impossibili: gelato in arrivo."},
    ) as mock_generate:
        host, text, category = await write_news_flash(state, config, category="weather")

    prompt = mock_generate.await_args.kwargs["prompt"]
    assert category == "weather"
    # No real data → no fence, original fictional framing intact.
    assert "<weather_data>" not in prompt
    assert "Invent a new impossible forecast" in prompt
    # Still a valid spoken segment (never dead air).
    assert isinstance(host, HostPersonality)
    assert len(text) > 0


@pytest.mark.asyncio
async def test_write_news_flash_weather_whitespace_arc_uses_fictional_fallback(config, state):
    """Whitespace-only arc is treated as no forecast: fictional fallback, no empty fence."""
    state.ha_weather_arc = "   \n  "
    state.ha_home_mood = ""

    with patch(
        "mammamiradio.hosts.scriptwriter._generate_json_response",
        new_callable=AsyncMock,
        return_value={"text": "Previsioni impossibili: gelato in arrivo."},
    ) as mock_generate:
        _host, _text, category = await write_news_flash(state, config, category="weather")

    prompt = mock_generate.await_args.kwargs["prompt"]
    assert category == "weather"
    assert "<weather_data>" not in prompt
    assert "Invent a new impossible forecast" in prompt


# --- #627: weather flash / banter respect ha_weather_arc_en on non-Italian stations ---


@pytest.mark.asyncio
async def test_write_news_flash_english_station_uses_english_weather_arc(config, state):
    """#627: an English station grounds the meteo flash in the ENGLISH arc, never
    the Italian one — injecting Italian reference data into an English prompt was
    the bug."""
    config.homeassistant.enabled = True
    config.homeassistant.context_enabled = True
    config.station.language = "en"
    state.ha_weather_arc = "Meteo: pioggia battente, 12C."
    state.ha_weather_arc_en = "Forecast: heavy rain, 12C."

    with patch(
        "mammamiradio.hosts.scriptwriter._generate_json_response",
        new_callable=AsyncMock,
        return_value={"text": "Heavy rain outside, sunshine in the studio."},
    ) as mock_generate:
        _host, _text, category = await write_news_flash(state, config, category="weather")

    prompt = mock_generate.await_args.kwargs["prompt"]
    assert category == "weather"
    assert "<weather_data>" in prompt
    # English arc is grounded; the Italian arc never reaches the prompt.
    assert "heavy rain" in prompt
    assert "pioggia battente" not in prompt
    # Framing language is governed by the shared RULES mode rule now — the
    # category description no longer carries its own per-clause override.
    assert "delivered in en" not in prompt


@pytest.mark.asyncio
async def test_write_news_flash_english_station_without_english_arc_falls_back(config, state):
    """English station, no English arc (forecast unsupported): fall back to the
    fully-fictional weather flash — never inject the Italian arc as a substitute."""
    config.station.language = "en"
    state.ha_weather_arc = "Meteo: pioggia battente, 12C."  # Italian present...
    state.ha_weather_arc_en = ""  # ...but no English arc.

    with patch(
        "mammamiradio.hosts.scriptwriter._generate_json_response",
        new_callable=AsyncMock,
        return_value={"text": "Impossible forecast: gelato incoming."},
    ) as mock_generate:
        _host, _text, category = await write_news_flash(state, config, category="weather")

    prompt = mock_generate.await_args.kwargs["prompt"]
    assert category == "weather"
    assert "<weather_data>" not in prompt
    assert "pioggia battente" not in prompt  # Italian arc must NOT be substituted
    assert "Invent a new impossible forecast" in prompt


@pytest.mark.asyncio
@pytest.mark.parametrize(("super_italian", "language"), [(True, "it"), (False, "en")])
async def test_write_news_flash_no_llm_fallback_follows_spoken_mode(config, state, super_italian, language):
    """The no-LLM stock line follows the live spoken mode, not just station language."""
    config.anthropic_api_key = ""  # force the no-LLM fallback path
    config.super_italian_mode = super_italian

    _host, text, _category = await write_news_flash(state, config)

    assert text in scriptwriter_module._NEWS_FLASH_STOCK[language]


@pytest.mark.asyncio
@pytest.mark.parametrize(("super_italian", "language"), [(True, "it"), (False, "en")])
async def test_write_news_flash_exception_fallback_follows_spoken_mode(config, state, super_italian, language):
    """The EXCEPTION fallback path is mode-driven too, matching no-LLM fallback."""
    config.super_italian_mode = super_italian

    with patch(
        "mammamiradio.hosts.scriptwriter._generate_json_response",
        new_callable=AsyncMock,
        side_effect=Exception("network error"),
    ):
        _host, text, category = await write_news_flash(state, config, category="sports")

    assert text in scriptwriter_module._NEWS_FLASH_STOCK[language]
    assert category == "sports"


@pytest.mark.parametrize(
    ("language", "expected"),
    [("it", "Meteo: sereno."), ("en", "Forecast: clear."), ("de", "Forecast: clear.")],
)
def test_localized_weather_arc_selects_by_language(config, state, language, expected):
    """Super Italian uses the native arc; Normal Mode uses the English projection."""
    state.ha_weather_arc = "Meteo: sereno."
    state.ha_weather_arc_en = "Forecast: clear."
    config.station.language = language
    config.super_italian_mode = language == "it"

    assert scriptwriter_module._localized_weather_arc(state, config) == expected


@pytest.mark.asyncio
async def test_write_news_flash_strips_markdown_fences(config, state):
    config.super_italian_mode = True
    response_text = '```json\n{"text": "Traffico bloccato."}\n```'
    mock_cls = _mock_anthropic_response(response_text)

    with (
        patch("mammamiradio.hosts.scriptwriter._anthropic_client", None),
        patch("mammamiradio.hosts.scriptwriter.anthropic.AsyncAnthropic", mock_cls),
    ):
        _host, text, _category = await write_news_flash(state, config)

    assert text == "Traffico bloccato."


def test_stock_banter_and_chaos_exchanges_satisfy_turn_taking_contract(config):
    """The recovery copy must obey the same no-stranded-speech invariant."""
    for super_italian in (False, True):
        config.super_italian_mode = super_italian
        for exchange in _banter_fallback_pools(config):
            assert _banter_turn_taking_ok(exchange)

    for subtype in ChaosSubtype:
        assert _banter_turn_taking_ok(_chaos_stock_exchange(config, subtype))

    config.hosts = [_regular_hosts(config)[0]]
    for super_italian in (False, True):
        config.super_italian_mode = super_italian
        for exchange in _banter_fallback_pools(config):
            assert _banter_turn_taking_ok(exchange)
    for subtype in ChaosSubtype:
        assert _banter_turn_taking_ok(_chaos_stock_exchange(config, subtype))


@pytest.mark.parametrize("cutoff", ["-", "--", '-")]', '-- " )'])
def test_banter_turn_taking_treats_ascii_hyphens_as_cutoffs(config, cutoff):
    """ASCII cutoff markers remain stranded unless a different host answers them."""
    marco, giulia = _regular_hosts(config)[:2]

    # Unanswered cutoff ending → stranded → rejected.
    assert not _banter_turn_taking_ok(
        [
            (marco, "Questa canzone aveva davvero carattere."),
            (giulia, f"No, ma aspetta{cutoff}"),
        ]
    )
    # The same cut-in is valid when another host answers immediately.
    assert _banter_turn_taking_ok(
        [
            (marco, f"No, ma aspetta{cutoff}"),
            (giulia, "Il punto è che hai perso il ritmo."),
        ]
    )


@pytest.mark.asyncio
async def test_write_banter_preserves_paired_different_host_cutoff(config, state):
    """Marco may trail off when Giulia immediately answers him."""
    config.super_italian_mode = True
    marco, giulia = _regular_hosts(config)[:2]
    response = {
        "lines": [
            {"host": marco.name, "text": "Io volevo dire che—"},
            {"host": giulia.name, "text": "No, il punto vero è che hai perso il ritmo."},
        ],
        "new_joke": None,
    }

    with patch(
        "mammamiradio.hosts.scriptwriter._generate_json_response_with_language_guard",
        new_callable=AsyncMock,
        return_value=response,
    ):
        result, _ = await write_banter(state, config)

    assert [text for _, text in result] == [
        "Io volevo dire che—",
        "No, il punto vero è che hai perso il ritmo.",
    ]
    assert _banter_turn_taking_ok(result)


@pytest.mark.asyncio
async def test_write_banter_terminal_cutoff_uses_stock_exchange(config, state):
    config.super_italian_mode = True
    marco, giulia = _regular_hosts(config)[:2]
    response = {
        "lines": [
            {"host": marco.name, "text": "Questa canzone aveva davvero carattere."},
            {"host": giulia.name, "text": "No, aspetta—"},
        ],
        "new_joke": None,
    }

    with (
        patch(
            "mammamiradio.hosts.scriptwriter._generate_json_response_with_language_guard",
            new_callable=AsyncMock,
            return_value=response,
        ),
        patch("mammamiradio.hosts.scriptwriter.random.choice", side_effect=lambda choices: choices[0]),
    ):
        result, _ = await write_banter(state, config)

    assert result == _banter_fallback_pools(config)[0]


@pytest.mark.asyncio
@pytest.mark.parametrize("cutoff", ["-", "--", '-")]', '-- " )'])
async def test_write_banter_normal_mode_ascii_terminal_cutoff_uses_stock_exchange(config, state, cutoff):
    """Normal Mode rejects an orphaned ASCII cut-off after all output guards."""
    config.super_italian_mode = False
    marco, giulia = _regular_hosts(config)[:2]
    response = {
        "lines": [
            {"host": marco.name, "text": "That track had a real point of view tonight."},
            {"host": giulia.name, "text": f"No, wait{cutoff}"},
        ],
        "new_joke": None,
    }

    with (
        patch(
            "mammamiradio.hosts.scriptwriter._generate_json_response_with_language_guard",
            new_callable=AsyncMock,
            return_value=response,
        ),
        patch("mammamiradio.hosts.scriptwriter.random.choice", side_effect=lambda choices: choices[0]),
    ):
        result, _ = await write_banter(state, config)

    assert result == _banter_fallback_pools(config)[0]


@pytest.mark.asyncio
async def test_write_banter_same_speaker_cutoff_uses_stock_exchange(config, state):
    config.super_italian_mode = True
    marco = _regular_hosts(config)[0]
    response = {
        "lines": [
            {"host": marco.name, "text": "Aspetta—"},
            {"host": marco.name, "text": "volevo soltanto dire che questa parte funziona."},
        ],
        "new_joke": None,
    }

    with (
        patch(
            "mammamiradio.hosts.scriptwriter._generate_json_response_with_language_guard",
            new_callable=AsyncMock,
            return_value=response,
        ),
        patch("mammamiradio.hosts.scriptwriter.random.choice", side_effect=lambda choices: choices[0]),
    ):
        result, _ = await write_banter(state, config)

    assert result == _banter_fallback_pools(config)[0]


@pytest.mark.asyncio
async def test_write_banter_deduped_unpaired_fragment_uses_stock_exchange(config, state):
    """The guard checks the emitted sequence after de-duplication, not raw JSON."""
    config.super_italian_mode = True
    marco, giulia = _regular_hosts(config)[:2]
    response = {
        "lines": [
            {"host": marco.name, "text": "No davvero"},
            {"host": giulia.name, "text": "No davvero"},
        ],
        "new_joke": None,
    }

    with (
        patch(
            "mammamiradio.hosts.scriptwriter._generate_json_response_with_language_guard",
            new_callable=AsyncMock,
            return_value=response,
        ),
        patch("mammamiradio.hosts.scriptwriter.random.choice", side_effect=lambda choices: choices[0]),
    ):
        result, _ = await write_banter(state, config)

    assert result == _banter_fallback_pools(config)[0]


# --- write_transition tests ---


@pytest.mark.asyncio
async def test_write_transition_accepts_english_opener_with_italian_handoff(config, state):
    config.super_italian_mode = False
    text = "Modus just melted us, ma prima delle pubblicità—una cosa veloce."
    with patch(
        "mammamiradio.hosts.scriptwriter._generate_json_response",
        new_callable=AsyncMock,
        return_value={"text": text},
    ) as generate:
        _host, spoken, _track_ref = await write_transition(state, config, next_segment="ad")
    assert spoken == text
    generate.assert_awaited_once()
    assert (state.language_guard_rejections, state.language_guard_failures) == (0, 0)


@pytest.mark.asyncio
async def test_write_transition_returns_host_and_text(config, state):
    config.super_italian_mode = True
    state.played_tracks = [Track(title="L'Estate", artist="Vivaldi", duration_ms=180000, spotify_id="v1")]
    response_json = json.dumps({"text": "Bellissima... e adesso una pausa."})
    mock_cls = _mock_anthropic_response(response_json)

    with (
        patch("mammamiradio.hosts.scriptwriter._anthropic_client", None),
        patch("mammamiradio.hosts.scriptwriter.anthropic.AsyncAnthropic", mock_cls),
    ):
        host, text, _ = await write_transition(state, config, next_segment="ad")

    assert isinstance(host, HostPersonality)
    assert text == "Bellissima... e adesso una pausa."


@pytest.mark.asyncio
async def test_write_transition_returns_played_track_ref_matching_last_played(config, state):
    """The third return value lets a caller detect when a later queue reorder
    breaks this transition's "just finished playing" claim (see
    _front_insert_queue_and_shadow's stale-head drop)."""
    config.super_italian_mode = True
    track = Track(title="L'Estate", artist="Vivaldi", duration_ms=180000, spotify_id="v1")
    state.played_tracks = [track]
    response_json = json.dumps({"text": "Bellissima... e adesso una pausa."})
    mock_cls = _mock_anthropic_response(response_json)

    with (
        patch("mammamiradio.hosts.scriptwriter._anthropic_client", None),
        patch("mammamiradio.hosts.scriptwriter.anthropic.AsyncAnthropic", mock_cls),
    ):
        _host, _text, played_track_ref = await write_transition(state, config, next_segment="ad")

    assert played_track_ref == track.cache_key


@pytest.mark.asyncio
async def test_write_transition_played_track_ref_none_when_no_history(config, state):
    """No played_tracks history yet (opening of the show) means no specific
    track claim to invalidate later."""
    state.played_tracks = []
    response_json = json.dumps({"text": "E si comincia."})
    mock_cls = _mock_anthropic_response(response_json)

    with (
        patch("mammamiradio.hosts.scriptwriter._anthropic_client", None),
        patch("mammamiradio.hosts.scriptwriter.anthropic.AsyncAnthropic", mock_cls),
    ):
        _host, _text, played_track_ref = await write_transition(state, config, next_segment="ad")

    assert played_track_ref is None


@pytest.mark.asyncio
async def test_write_transition_no_key_returns_fallback(config, state):
    config.anthropic_api_key = ""
    state.played_tracks = [Track(title="L'Estate", artist="Vivaldi", duration_ms=180000, spotify_id="v1")]
    for next_seg, expected in [
        ("banter", "Stay with us, amici — we have one more thing to settle."),
        ("ad", "Stay close, amici — a quick word from our sponsors."),
        ("news_flash", "Hold that thought, amici — a bulletin just reached the desk."),
    ]:
        host, text, played_track_ref = await write_transition(state, config, next_segment=next_seg)
        assert isinstance(host, HostPersonality)
        assert text == expected
        # Generic fallback lines never name a specific track, even with history present.
        assert played_track_ref is None


@pytest.mark.asyncio
async def test_write_transition_no_key_super_italian_returns_italian_fallback(config, state):
    config.super_italian_mode = True
    config.anthropic_api_key = ""
    for next_seg, expected in [
        ("banter", "Restate con noi, amici — c'è ancora qualcosa da chiarire."),
        ("ad", "Restate con noi, amici — un messaggio dai nostri sponsor."),
        ("news_flash", "Attenzione, amici — è arrivato un aggiornamento in redazione."),
    ]:
        host, text, _ = await write_transition(state, config, next_segment=next_seg)
        assert isinstance(host, HostPersonality)
        assert text == expected


@pytest.mark.asyncio
async def test_super_italian_non_italian_stock_fallbacks_use_english(config, state):
    """Italian stock is reserved for a Super Italian station that speaks Italian."""
    config.super_italian_mode = True
    config.station.language = "de"
    config.anthropic_api_key = ""
    brand = AdBrand(name="FallbackBrand", tagline="Italian slogan", category="tech")

    _host, transition, _ = await write_transition(state, config, next_segment="ad")

    assert scriptwriter_module._spoken_fallback_language(config) == "en"
    assert transition == "Stay close, amici — a quick word from our sponsors."
    assert scriptwriter_module._news_flash_fallback(config) in scriptwriter_module._NEWS_FLASH_STOCK["en"]
    assert scriptwriter_module._ad_fallback_text(brand, config) == "FallbackBrand. Because you deserve it, amici."


@pytest.mark.asyncio
async def test_write_transition_api_exception_returns_fallback(config, state):
    state.played_tracks = [Track(title="L'Estate", artist="Vivaldi", duration_ms=180000, spotify_id="v1")]
    mock_client = MagicMock()
    mock_client.messages = MagicMock()
    mock_client.messages.create = AsyncMock(side_effect=Exception("timeout"))
    mock_cls = MagicMock(return_value=mock_client)

    with (
        patch("mammamiradio.hosts.scriptwriter._anthropic_client", None),
        patch("mammamiradio.hosts.scriptwriter.anthropic.AsyncAnthropic", mock_cls),
    ):
        host, text, played_track_ref = await write_transition(state, config, next_segment="banter")

    assert isinstance(host, HostPersonality)
    assert text == "Stay with us, amici — we have one more thing to settle."
    # The LLM-exception fallback also uses a generic line — no track claim to invalidate.
    assert played_track_ref is None


@pytest.mark.asyncio
async def test_write_transition_provider_exception_uses_segment_stock_copy(config, state):
    """A direct provider failure cannot leave a partial handoff on air."""
    config.super_italian_mode = False
    state.played_tracks = [Track(title="L'Estate", artist="Vivaldi", duration_ms=180000, spotify_id="v1")]

    with patch(
        "mammamiradio.hosts.scriptwriter._generate_json_response_with_language_guard",
        new_callable=AsyncMock,
        side_effect=RuntimeError("provider unavailable"),
    ):
        _host, text, played_track_ref = await write_transition(state, config, next_segment="news_flash", song_cues=[])

    assert text == "Hold that thought, amici — a bulletin just reached the desk."
    assert played_track_ref is None


@pytest.mark.asyncio
async def test_write_transition_short_successful_response_uses_stock_copy(config, state):
    """A successful JSON response still falls back when its spoken text is cut off."""
    config.super_italian_mode = False
    state.played_tracks = [Track(title="L'Estate", artist="Vivaldi", duration_ms=180000, spotify_id="v1")]

    with patch(
        "mammamiradio.hosts.scriptwriter._generate_json_response_with_language_guard",
        new_callable=AsyncMock,
        return_value={"text": "And now..."},
    ):
        _host, text, played_track_ref = await write_transition(state, config, next_segment="ad", song_cues=[])

    assert text == "Stay close, amici — a quick word from our sponsors."
    assert played_track_ref is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("next_segment", "short_text", "expected"),
    [
        ("banter", "Ecco—", "Restate con noi, amici — c'è ancora qualcosa da chiarire."),
        ("ad", "E adesso...", "Restate con noi, amici — un messaggio dai nostri sponsor."),
        ("news_flash", "Attenzione", "Attenzione, amici — è arrivato un aggiornamento in redazione."),
    ],
)
async def test_write_transition_super_italian_invalid_response_uses_exact_stock_copy(
    config, state, next_segment, short_text, expected
):
    config.super_italian_mode = True
    state.played_tracks = [Track(title="L'Estate", artist="Vivaldi", duration_ms=180000, spotify_id="v1")]

    with patch(
        "mammamiradio.hosts.scriptwriter._generate_json_response_with_language_guard",
        new_callable=AsyncMock,
        return_value={"text": short_text},
    ):
        _host, text, played_track_ref = await write_transition(state, config, next_segment=next_segment, song_cues=[])

    assert text == expected
    assert played_track_ref is None


@pytest.mark.asyncio
async def test_write_transition_valid_complete_response_preserves_track_reference(config, state):
    track = Track(title="L'Estate", artist="Vivaldi", duration_ms=180000, spotify_id="v1")
    state.played_tracks = [track]
    text = "That landing had teeth, amici, so we keep the room moving."

    with patch(
        "mammamiradio.hosts.scriptwriter._generate_json_response_with_language_guard",
        new_callable=AsyncMock,
        return_value={"text": text},
    ):
        _host, actual_text, played_track_ref = await write_transition(
            state, config, next_segment="banter", song_cues=[]
        )

    assert actual_text == text
    assert played_track_ref == track.cache_key


@pytest.mark.asyncio
async def test_write_transition_strips_markdown_fences(config, state):
    config.super_italian_mode = True
    response_text = '```json\n{"text": "Che bel pezzo, andiamo avanti."}\n```'
    mock_cls = _mock_anthropic_response(response_text)

    with (
        patch("mammamiradio.hosts.scriptwriter._anthropic_client", None),
        patch("mammamiradio.hosts.scriptwriter.anthropic.AsyncAnthropic", mock_cls),
    ):
        _host, text, _ = await write_transition(state, config)

    assert text == "Che bel pezzo, andiamo avanti."


@pytest.mark.asyncio
async def test_write_transition_exclaim_style_selected_when_cues_present(config, state):
    """Exclaim style fires when r < 0.10 AND song_cues is non-empty."""
    config.super_italian_mode = True
    state.played_tracks = [Track(title="Volare", artist="Modugno", duration_ms=180000, spotify_id="v1")]
    cues = [{"type": "anthem", "text": "starts slow then builds to a crescendo"}]
    captured_prompts = []

    async def capture_prompt(*args, **kwargs):
        captured_prompts.append(kwargs.get("prompt", args[0] if args else ""))
        return {"text": "—e dai, basta così— e adesso parliamo."}

    with (
        patch("mammamiradio.hosts.scriptwriter.random.random", return_value=0.05),
        patch("mammamiradio.hosts.scriptwriter._generate_json_response", capture_prompt),
    ):
        host, text, _ = await write_transition(state, config, song_cues=cues)

    assert isinstance(host, HostPersonality)
    assert text == "—e dai, basta così— e adesso parliamo."
    assert captured_prompts and "Musical exclamation FIRST" in captured_prompts[0]


@pytest.mark.asyncio
async def test_write_transition_exclaim_suppressed_when_no_cues(config, state):
    """Empty list suppresses cue loading; exclaim style never fires without cues."""
    config.super_italian_mode = True
    state.played_tracks = [
        Track(
            title="Volare",
            artist="Modugno",
            duration_ms=180000,
            spotify_id="v1",
            youtube_id="yt-volare",
        )
    ]
    captured_prompts = []

    async def capture_prompt(*args, **kwargs):
        captured_prompts.append(kwargs.get("prompt", args[0] if args else ""))
        return {"text": "Bellissima, e adesso cambiamo marcia."}

    with (
        patch("mammamiradio.hosts.scriptwriter.random.random", return_value=0.05),
        patch("mammamiradio.hosts.scriptwriter._generate_json_response", capture_prompt),
    ):
        host, text, _ = await write_transition(state, config, song_cues=[])

    assert isinstance(host, HostPersonality)
    assert text == "Bellissima, e adesso cambiamo marcia."
    assert captured_prompts, "_generate_json_response was never called — patch path may be wrong"
    assert "Musical exclamation FIRST" not in captured_prompts[0]


@pytest.mark.asyncio
async def test_write_transition_loads_song_cues_from_current_track(config, state):
    """Default transition path should auto-load per-track cues for live callers."""
    config.super_italian_mode = True
    state.played_tracks = [
        Track(
            title="Volare",
            artist="Modugno",
            duration_ms=180000,
            spotify_id="v1",
            youtube_id="yt-volare",
        )
    ]
    captured_prompts = []
    fake_cues = [{"type": "anthem", "text": "crowd favourite, all-hands sing-along"}]

    async def capture_prompt(*args, **kwargs):
        captured_prompts.append(kwargs.get("prompt", args[0] if args else ""))
        return {"text": "—e dai, basta così— e adesso parliamo."}

    with (
        patch("mammamiradio.hosts.scriptwriter.random.random", return_value=0.05),
        patch("mammamiradio.playlist.song_cues.get_cues", new=AsyncMock(return_value=fake_cues)) as mock_get_cues,
        patch("mammamiradio.hosts.scriptwriter._generate_json_response", capture_prompt),
    ):
        host, text, _ = await write_transition(state, config)

    assert isinstance(host, HostPersonality)
    assert text == "—e dai, basta così— e adesso parliamo."
    mock_get_cues.assert_awaited_once()
    assert captured_prompts
    assert "SONG CHARACTER:" in captured_prompts[0]
    assert "crowd favourite" in captured_prompts[0]
    assert "Musical exclamation FIRST" in captured_prompts[0]


@pytest.mark.asyncio
async def test_write_transition_style_boundaries(config, state):
    """Deterministic style selection at RNG boundaries."""
    state.played_tracks = [Track(title="L'Estate", artist="Vivaldi", duration_ms=180000, spotify_id="v1")]
    cues = [{"type": "reaction", "text": "always energetic"}]
    captured_prompts = []

    async def capture_prompt(*args, **kwargs):
        captured_prompts.append(kwargs.get("prompt", args[0] if args else ""))
        return {"text": "Allora..."}

    captured_prompts.clear()
    with (
        patch("mammamiradio.hosts.scriptwriter.random.random", return_value=0.05),
        patch("mammamiradio.hosts.scriptwriter._generate_json_response", capture_prompt),
    ):
        await write_transition(state, config, song_cues=cues)
    assert captured_prompts and "Musical exclamation FIRST" in captured_prompts[0]

    captured_prompts.clear()
    with (
        patch("mammamiradio.hosts.scriptwriter.random.random", return_value=0.15),
        patch("mammamiradio.hosts.scriptwriter._generate_json_response", capture_prompt),
    ):
        await write_transition(state, config, song_cues=cues)
    assert captured_prompts
    assert "Musical exclamation FIRST" not in captured_prompts[0]
    assert "still INSIDE the song's feeling" in captured_prompts[0]

    captured_prompts.clear()
    with (
        patch("mammamiradio.hosts.scriptwriter.random.random", return_value=0.50),
        patch("mammamiradio.hosts.scriptwriter._generate_json_response", capture_prompt),
    ):
        await write_transition(state, config, song_cues=cues)
    assert captured_prompts
    assert "React to the song naturally" in captured_prompts[0]
    assert "Musical exclamation FIRST" not in captured_prompts[0]
    assert "still INSIDE the song's feeling" not in captured_prompts[0]


@pytest.mark.asyncio
async def test_write_transition_exclaim_echo_boundary(config, state):
    """At exactly r=0.10 with cues present, style must be echo (not exclaim)."""
    state.played_tracks = [Track(title="L'Estate", artist="Vivaldi", duration_ms=180000, spotify_id="v1")]
    cues = [{"type": "reaction", "text": "boundary test cue"}]
    captured_prompts = []

    async def capture_prompt(*args, **kwargs):
        captured_prompts.append(kwargs.get("prompt", args[0] if args else ""))
        return {"text": "Allora..."}

    with (
        patch("mammamiradio.hosts.scriptwriter.random.random", return_value=0.10),
        patch("mammamiradio.hosts.scriptwriter._generate_json_response", capture_prompt),
    ):
        await write_transition(state, config, song_cues=cues)

    assert captured_prompts, "_generate_json_response was never called — patch path may be wrong"
    # r=0.10 is NOT < 0.10, so exclaim must not fire; r < 0.30 → echo
    assert "Musical exclamation FIRST" not in captured_prompts[0]
    assert "still INSIDE the song's feeling" in captured_prompts[0]


@pytest.mark.asyncio
async def test_write_transition_cues_in_prompt(config, state):
    """SONG CHARACTER block appears in LLM prompt when song_cues is non-empty."""
    state.played_tracks = [Track(title="Azzurro", artist="Celentano", duration_ms=200000, spotify_id="a1")]
    cues = [{"type": "reaction", "text": "crowd favourite, sing-along moment"}]
    captured_prompts = []

    async def capture_prompt(*args, **kwargs):
        captured_prompts.append(kwargs.get("prompt", args[0] if args else ""))
        return {"text": "—e dai— e adesso!"}

    with patch("mammamiradio.hosts.scriptwriter._generate_json_response", capture_prompt):
        await write_transition(state, config, song_cues=cues)

    assert captured_prompts
    assert "SONG CHARACTER:" in captured_prompts[0]
    assert "crowd favourite" in captured_prompts[0]


@pytest.mark.asyncio
async def test_write_transition_cues_sanitized(config, state):
    """Cue text is passed through _sanitize_prompt_data (max_len=80) before prompt injection."""
    state.played_tracks = [Track(title="Test", artist="Artist", duration_ms=120000, spotify_id="t1")]
    # Cue text > 80 chars should be truncated; <>{} chars should be stripped
    long_cue = [{"type": "opera<tor>", "text": "x" * 100 + "{injected}"}]
    captured_prompts = []

    async def capture_prompt(*args, **kwargs):
        captured_prompts.append(kwargs.get("prompt", args[0] if args else ""))
        return {"text": "Allora..."}

    with patch("mammamiradio.hosts.scriptwriter._generate_json_response", capture_prompt):
        await write_transition(state, config, song_cues=long_cue)

    assert captured_prompts
    assert "SONG CHARACTER:" in captured_prompts[0]
    # _sanitize_prompt_data strips <>{} and truncates to 80 chars + "..."
    assert "{injected}" not in captured_prompts[0]  # {} stripped
    assert "x" * 101 not in captured_prompts[0]  # truncated to ≤ 83 chars (80 + "...")
    assert "x" * 80 in captured_prompts[0]  # truncated form still present


@pytest.mark.asyncio
async def test_write_transition_default_song_cues_is_none(config, state):
    """write_transition() called without song_cues kwarg works without error."""
    state.played_tracks = [Track(title="Sole", artist="Artist", duration_ms=120000, spotify_id="s1")]
    response_json = json.dumps({"text": "E adesso..."})
    mock_cls = _mock_anthropic_response(response_json)

    with (
        patch("mammamiradio.hosts.scriptwriter._anthropic_client", None),
        patch("mammamiradio.hosts.scriptwriter.anthropic.AsyncAnthropic", mock_cls),
    ):
        host, text, _ = await write_transition(state, config)

    assert isinstance(host, HostPersonality)
    assert isinstance(text, str)


# --- _personality_modifier contrast tests ---


def test_personality_modifier_produces_distinct_strings_for_high_chaos_pair():
    """Marco and Giulia both have high chaos/energy — tone still differs by other axes."""
    from mammamiradio.core.models import HostPersonality, PersonalityAxes

    marco_axes = PersonalityAxes(energy=100, chaos=100, warmth=55, verbosity=68, nostalgia=75)
    giulia_axes = PersonalityAxes(energy=72, chaos=92, warmth=20, verbosity=66, nostalgia=30)

    marco_host = HostPersonality(name="Marco", voice="onyx", style="manic", personality=marco_axes)
    giulia_host = HostPersonality(name="Giulia", voice="test", style="sharp", personality=giulia_axes)

    marco_modifier = _personality_modifier("Marco", marco_axes, other_host=giulia_host)
    giulia_modifier = _personality_modifier("Giulia", giulia_axes, other_host=marco_host)

    assert marco_modifier, "Marco should get a non-empty modifier"
    assert giulia_modifier, "Giulia should get a non-empty modifier"
    assert marco_modifier != giulia_modifier
    combined = f"{marco_modifier}\n{giulia_modifier}".lower()
    for structural_instruction in ("tangent", "runaway", "surgical", "cut off", "interrupt", "counter"):
        assert structural_instruction not in combined


def test_personality_modifier_tie_energy_is_deterministic_and_has_no_leader_framing():
    """Equal-energy high-chaos pairs stay deterministic and do not assign a leader."""
    from mammamiradio.core.models import HostPersonality, PersonalityAxes

    marco_axes = PersonalityAxes(energy=90, chaos=95, warmth=50, verbosity=55, nostalgia=40)
    giulia_axes = PersonalityAxes(energy=90, chaos=92, warmth=45, verbosity=60, nostalgia=35)

    marco_host = HostPersonality(name="Marco", voice="onyx", style="manic", personality=marco_axes)
    giulia_host = HostPersonality(name="Giulia", voice="test", style="sharp", personality=giulia_axes)

    marco_modifier = _personality_modifier("Marco", marco_axes, other_host=giulia_host)
    giulia_modifier = _personality_modifier("Giulia", giulia_axes, other_host=marco_host)
    marco_modifier_again = _personality_modifier("Marco", marco_axes, other_host=giulia_host)
    giulia_modifier_again = _personality_modifier("Giulia", giulia_axes, other_host=marco_host)

    assert marco_modifier and giulia_modifier
    assert marco_modifier == marco_modifier_again
    assert giulia_modifier == giulia_modifier_again
    combined = f"{marco_modifier}\n{giulia_modifier}".lower()
    assert "runaway" not in combined
    assert "surgical" not in combined
    assert "interrupt" not in combined
    assert "cut off" not in combined


def test_personality_modifier_ignores_other_host_for_conflict_roles():
    """Who-leads-whom no longer lives on the cached personality modifier."""
    from mammamiradio.core.models import HostPersonality, PersonalityAxes

    host_a_axes = PersonalityAxes(energy=95, chaos=80, warmth=45, verbosity=55, nostalgia=40)
    host_b_axes = PersonalityAxes(energy=80, chaos=100, warmth=45, verbosity=55, nostalgia=40)

    host_a = HostPersonality(name="HostA", voice="onyx", style="manic", personality=host_a_axes)
    host_b = HostPersonality(name="HostB", voice="test", style="sharp", personality=host_b_axes)

    host_a_modifier = _personality_modifier("HostA", host_a_axes, other_host=host_b)
    host_b_modifier = _personality_modifier("HostB", host_b_axes, other_host=host_a)
    host_a_alone = _personality_modifier("HostA", host_a_axes, other_host=None)
    host_b_alone = _personality_modifier("HostB", host_b_axes, other_host=None)

    assert host_a_modifier
    assert host_b_modifier
    assert host_a_modifier == host_a_alone
    assert host_b_modifier == host_b_alone
    combined = f"{host_a_modifier}\n{host_b_modifier}".lower()
    assert "runaway" not in combined
    assert "surgical" not in combined
    assert "manic" in host_a_modifier.lower()
    assert "tangent" not in combined


def test_personality_modifier_chaos_only_is_structurally_neutral():
    """Chaos is selected per break; it cannot freeze conflict into the cached prompt."""
    from mammamiradio.core.models import PersonalityAxes

    modifier = _personality_modifier(
        "Custom Host",
        PersonalityAxes(energy=50, chaos=100, warmth=50, verbosity=50, nostalgia=50),
    )

    assert modifier == ""


def test_fix_wrong_station_names_replaces_competitor():
    """Sanitizer swaps competitor station names with the correct station name."""
    from mammamiradio.hosts.scriptwriter import _fix_wrong_station_names

    station = "Mamma Mi Radio"

    # "siamo su <wrong>" → "siamo su <ours>"
    result = _fix_wrong_station_names("Siamo su Radio Kiss Kiss Moosach e la musica!", station)
    assert "Kiss Kiss" not in result
    assert station in result

    # standalone "Radio <wrong>" → station name
    result2 = _fix_wrong_station_names("Radio Kiss Kiss vi dà il benvenuto.", station)
    assert "Kiss Kiss" not in result2
    assert station in result2

    # correct station name left unchanged
    result3 = _fix_wrong_station_names(f"Siamo su {station} sempre!", station)
    assert station in result3
    assert result3 == f"Siamo su {station} sempre!"

    # no station mention — text passes through unchanged
    result4 = _fix_wrong_station_names("E adesso la musica.", station)
    assert result4 == "E adesso la musica."


@pytest.mark.asyncio
async def test_write_banter_dedup_drops_identical_consecutive_lines(config, state):
    """Banter dedup guard removes consecutive lines with identical text."""
    config.super_italian_mode = True
    host_name = config.hosts[0].name
    # LLM returns two consecutive identical lines — a real copy-paste error
    response_json = json.dumps(
        {
            "lines": [
                {"host": host_name, "text": "Eccoci a voi!"},
                {"host": host_name, "text": "Eccoci a voi!"},  # duplicate
                {"host": host_name, "text": "E adesso la musica."},
            ],
            "new_joke": None,
        }
    )
    mock_cls = _mock_anthropic_response(response_json)

    with (
        patch("mammamiradio.hosts.scriptwriter._anthropic_client", None),
        patch("mammamiradio.hosts.scriptwriter.anthropic.AsyncAnthropic", mock_cls),
    ):
        result, _ = await write_banter(state, config)

    texts = [text for _host, text in result]
    assert texts == ["Eccoci a voi!", "E adesso la musica."], f"Expected duplicate line dropped, got: {texts}"


# ---------------------------------------------------------------------------
# Tiered HA reference depth + weather-mood fusion
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_banter_ha_tiered_no_mood(config, state):
    """When no mood is active, prompt says 'ONE item'."""
    config.homeassistant.enabled = True
    config.homeassistant.context_enabled = True
    state.ha_context = "Luci accese."

    captured = {}

    async def _fake(**kwargs):
        captured["prompt"] = kwargs["prompt"]
        return {"lines": [{"host": config.hosts[0].name, "text": "Ciao."}], "new_joke": None}

    with patch("mammamiradio.hosts.scriptwriter._generate_json_response", side_effect=_fake):
        await write_banter(state, config)

    assert "ONE item" in captured["prompt"]
    assert "UP TO TWO" not in captured["prompt"]


@pytest.mark.asyncio
async def test_banter_ha_tiered_with_mood(config, state):
    """When mood is active, prompt says 'UP TO TWO'."""
    config.homeassistant.enabled = True
    config.homeassistant.context_enabled = True
    config.super_italian_mode = True
    state.ha_context = "Luci accese."
    state.ha_home_mood = "Serata cinema"

    captured = {}

    async def _fake(**kwargs):
        captured["prompt"] = kwargs["prompt"]
        return {"lines": [{"host": config.hosts[0].name, "text": "Ciao."}], "new_joke": None}

    with patch("mammamiradio.hosts.scriptwriter._generate_json_response", side_effect=_fake):
        await write_banter(state, config)

    assert "UP TO TWO" in captured["prompt"]
    assert "mood counts toward this cap" in captured["prompt"]


@pytest.mark.asyncio
async def test_banter_weather_mood_fusion(config, state):
    """When both weather and mood are set, fusion instruction appears."""
    config.homeassistant.enabled = True
    config.homeassistant.context_enabled = True
    config.super_italian_mode = True
    state.ha_context = "Luci accese."
    state.ha_home_mood = "Serata cinema"
    state.ha_weather_arc = "Meteo: pioggia, 12°C."

    captured = {}

    async def _fake(**kwargs):
        captured["prompt"] = kwargs["prompt"]
        return {"lines": [{"host": config.hosts[0].name, "text": "Ciao."}], "new_joke": None}

    with patch("mammamiradio.hosts.scriptwriter._generate_json_response", side_effect=_fake):
        await write_banter(state, config)

    assert "Weather and home mood are aligned" in captured["prompt"]


@pytest.mark.asyncio
async def test_banter_weather_only_no_fusion(config, state):
    """When only weather is set (no mood), no fusion instruction."""
    state.ha_context = "Luci accese."
    state.ha_weather_arc = "Meteo: soleggiato, 22°C."

    captured = {}

    async def _fake(**kwargs):
        captured["prompt"] = kwargs["prompt"]
        return {"lines": [{"host": config.hosts[0].name, "text": "Ciao."}], "new_joke": None}

    with patch("mammamiradio.hosts.scriptwriter._generate_json_response", side_effect=_fake):
        await write_banter(state, config)

    assert "Weather and home mood are aligned" not in captured["prompt"]


@pytest.mark.asyncio
async def test_banter_security_boundary_preserved(config, state):
    """HA instructions must be OUTSIDE <home_state_data> tags."""
    config.homeassistant.enabled = True
    config.homeassistant.context_enabled = True
    config.super_italian_mode = True
    state.ha_context = "Test data."
    state.ha_home_mood = "Serata cinema"

    captured = {}

    async def _fake(**kwargs):
        captured["prompt"] = kwargs["prompt"]
        return {"lines": [{"host": config.hosts[0].name, "text": "Ciao."}], "new_joke": None}

    with patch("mammamiradio.hosts.scriptwriter._generate_json_response", side_effect=_fake):
        await write_banter(state, config)

    prompt = captured["prompt"]
    # Security boundary: instructions reference data tags but are NOT inside them
    data_start = prompt.index("<home_state_data>")
    data_end = prompt.index("</home_state_data>")
    inside_tags = prompt[data_start:data_end]
    # The instruction text ("READ-ONLY", "UP TO TWO") appears before or on the tag line,
    # but NOT inside the data content
    assert "READ-ONLY sensor data" in prompt
    assert "UP TO TWO" in prompt
    # The actual HA data is inside the tags
    assert "Test data." in inside_tags


@pytest.mark.asyncio
async def test_banter_raw_home_context_forbids_counting_people(config, state):
    """Raw per-resident home/away lines must not become "two people in the room".

    Presence says neither how many people are in the house nor which room they are
    in, so without this constraint the hosts air a guess about the listener's home
    as fact.
    """
    config.homeassistant.enabled = True
    config.homeassistant.context_enabled = True
    config.super_italian_mode = True
    state.ha_context = "Residente uno: a casa\nResidente due: a casa"

    captured = {}

    async def _fake(**kwargs):
        captured["prompt"] = kwargs["prompt"]
        return {"lines": [{"host": config.hosts[0].name, "text": "Ciao."}], "new_joke": None}

    with patch("mammamiradio.hosts.scriptwriter._generate_json_response", side_effect=_fake):
        await write_banter(state, config)

    prompt = captured["prompt"]
    assert "Never name or count the people in the home" in prompt
    assert "never say which room anyone" in prompt
    # The constraint is an instruction, so it must sit outside the data fence, which
    # forbids following anything found inside it. Match on the opening tag's trailing
    # newline: the bare tag name also appears in the instruction prose above.
    fenced = prompt[prompt.index("<home_state_data>\n") : prompt.index("</home_state_data>")]
    assert "Never name or count the people in the home" not in fenced


@pytest.mark.asyncio
async def test_ad_raw_home_context_forbids_counting_people(config, state):
    """write_ad injects raw ha_context with no director in front of it."""
    config.homeassistant.enabled = True
    config.homeassistant.context_enabled = True
    state.ha_context = "Residente uno: a casa\nResidente due: a casa"

    captured = {}

    async def _fake(**kwargs):
        captured["prompt"] = kwargs["prompt"]
        return {
            "parts": [{"type": "voice", "text": "Gelato Infinito!", "role": "hammer"}],
            "mood": "upbeat",
            "summary": "Gelato ad",
        }

    brand = AdBrand(name="Gelato Infinito", tagline="Non finisce mai", category="food")
    voices = {"hammer": AdVoice(name="Voce Uno", voice="it-IT-IsabellaNeural", style="enthusiastic")}

    with patch("mammamiradio.hosts.scriptwriter._generate_json_response", side_effect=_fake):
        await write_ad(brand, voices, state, config)

    prompt = captured["prompt"]
    assert "Never name or count the people in the home" in prompt
    fenced = prompt[prompt.index("<home_state_data>\n") : prompt.index("</home_state_data>")]
    assert "Never name or count the people in the home" not in fenced


@pytest.mark.asyncio
async def test_write_banter_memory_commit_uses_empty_youtube_id_when_no_track_id(config, state, tmp_path):
    """When a track has no youtube_id, the deferred memory commit cannot file song cues."""
    config.super_italian_mode = True
    from mammamiradio.core.sync import init_db
    from mammamiradio.hosts.persona import PersonaStore

    db_path = tmp_path / "persona.db"
    init_db(db_path)
    store = PersonaStore(db_path)
    await store.update_persona({"new_theories": ["notturno"]})
    await store.increment_session()
    state.persona_store = store
    # Track with empty youtube_id — song_cues schema should be omitted
    state.played_tracks.append(Track(title="No ID Track", artist="Artist", duration_ms=180000, youtube_id=""))

    captured = {}

    async def _fake_generate(**kwargs):
        captured["prompt"] = kwargs["prompt"]
        return {
            "lines": [{"host": config.hosts[0].name, "text": "Ciao."}],
            "new_joke": None,
            "persona_updates": {"new_theories": [], "new_jokes": [], "callbacks_used": []},
        }

    with patch("mammamiradio.hosts.scriptwriter._generate_json_response", side_effect=_fake_generate):
        _, commit = await write_banter(state, config)

    prompt = captured["prompt"]
    assert '"persona_updates"' not in prompt
    assert '"song_cues"' not in prompt
    assert commit.memory_extraction.youtube_id == ""


@pytest.mark.asyncio
async def test_write_banter_bump_usage_exception_is_swallowed(config, state, tmp_path):
    """bump_usage raising must not abort banter generation."""
    config.super_italian_mode = True
    from mammamiradio.core.sync import init_db
    from mammamiradio.hosts.persona import PersonaStore

    db_path = tmp_path / "persona.db"
    init_db(db_path)
    store = PersonaStore(db_path)
    await store.update_persona({"new_theories": ["notturno"]})
    await store.increment_session()
    state.persona_store = store
    state.played_tracks.append(Track(title="Test", artist="Artist", duration_ms=180000, youtube_id="yt_bump_err"))

    async def _fake_generate(**kwargs):
        return {
            "lines": [{"host": config.hosts[0].name, "text": "Ok."}],
            "new_joke": None,
            "persona_updates": {"new_theories": [], "new_jokes": [], "callbacks_used": []},
        }

    with (
        patch("mammamiradio.hosts.scriptwriter._generate_json_response", side_effect=_fake_generate),
        patch(
            "mammamiradio.playlist.song_cues.get_cues",
            return_value=[{"type": "reaction", "text": "Great track", "session": 1, "uses": 0}],
        ),
        patch("mammamiradio.playlist.song_cues.bump_usage", side_effect=RuntimeError("DB error")),
    ):
        result, _ = await write_banter(state, config)

    # Banter completed despite bump_usage raising
    assert len(result) == 1


# ---------------------------------------------------------------------------
# Module state after importlib.reload
# ---------------------------------------------------------------------------


def test_module_state_reset_after_reload():
    """After importlib.reload(), module-level lazy-init state is cleared.

    _anthropic_client and _cached_system_prompt are reset to their initial
    values so the next LLM call reinitializes them cleanly.
    """
    import importlib

    import mammamiradio.hosts.scriptwriter as _sw

    # Force some module-level state to be non-default before reload
    _sw._cached_system_prompt = "cached prompt"

    importlib.reload(_sw)

    # State must be cleared by module re-execution
    assert _sw._cached_system_prompt == ""
    assert _sw._anthropic_client is None


def test_fresh_process_reaches_anthropic_generation_after_a_previous_backoff():
    """A restart has no persisted breaker state, so the next listener can use Anthropic again."""
    scriptwriter_module._anthropic_auth_blocked_key = "previous-key"
    scriptwriter_module._anthropic_auth_blocked_until = float("inf")
    script = textwrap.dedent(
        """
        import asyncio
        import json
        from unittest.mock import AsyncMock, MagicMock, patch

        import mammamiradio.hosts.scriptwriter as scriptwriter
        from mammamiradio.core.config import load_config
        from mammamiradio.core.models import StationState, Track

        config = load_config()
        config.anthropic_api_key = "fresh-key"
        config.openai_api_key = ""
        state = StationState(
            playlist=[Track(title="Test", artist="Artist", duration_ms=1000, spotify_id="test")]
        )
        content = MagicMock()
        content.text = json.dumps({"ok": True})
        response = MagicMock()
        response.content = [content]
        response.usage = None
        client = MagicMock()
        client.with_options.return_value = client
        client.messages = MagicMock()
        client.messages.create = AsyncMock(return_value=response)

        with patch.object(scriptwriter.anthropic, "AsyncAnthropic", return_value=client):
            result = asyncio.run(
                scriptwriter._generate_json_response(
                    prompt="p",
                    config=config,
                    state=state,
                    model="claude-test",
                    max_tokens=100,
                    caller="banter",
                )
            )

        assert result == {"ok": True}
        assert client.messages.create.await_count == 1
        """
    )

    completed = subprocess.run(
        [sys.executable, "-c", script],
        cwd=Path(__file__).resolve().parents[2],
        capture_output=True,
        text=True,
        check=False,
    )

    assert completed.returncode == 0, completed.stderr


def test_has_script_llm_is_public():
    """has_script_llm (no underscore) must be importable and callable after rename."""
    from pathlib import Path

    from mammamiradio.core.config import load_config
    from mammamiradio.hosts.scriptwriter import has_script_llm

    toml_path = str(Path(__file__).resolve().parents[2] / "radio.toml")
    config = load_config(toml_path)
    # Result is bool — function is accessible and callable
    assert isinstance(has_script_llm(config), bool)


def test_has_script_llm_true_with_registry_false_when_registry_unavailable(config):
    """The gate that keeps a None model out of the API path.

    With keys present it must be True only while the registry resolves a route;
    an unavailable registry (empty catalog/profiles) must read as no-LLM so the
    callers degrade to stock copy instead of sending model=None to a provider.
    """
    from mammamiradio.hosts.scriptwriter import has_script_llm

    config.anthropic_api_key = "test-key"
    config.openai_api_key = "openai-key"
    # Real registry loaded by the fixture resolves a route.
    assert has_script_llm(config) is True
    for profile in config.models.profiles.values():
        for provider in profile.values():
            provider.pop("creative", None)
    assert has_script_llm(config) is True
    assert has_script_llm(config, caller="ad") is False

    # Registry unavailable — keys still set, but no route resolves.
    config.models = _empty_models()
    assert has_script_llm(config) is False


@pytest.mark.asyncio
async def test_write_banter_degrades_to_stock_copy_when_registry_unavailable(config, state):
    """Keys present but no registry route -> stock copy, never model=None to an API."""
    config.super_italian_mode = True
    config.anthropic_api_key = "test-key"
    config.openai_api_key = "openai-key"
    config.models = _empty_models()

    anthropic_cls = MagicMock(side_effect=AssertionError("Anthropic must not be constructed"))
    with (
        patch("mammamiradio.hosts.scriptwriter._anthropic_client", None),
        patch("mammamiradio.hosts.scriptwriter.anthropic.AsyncAnthropic", anthropic_cls),
        patch(
            "mammamiradio.hosts.scriptwriter._get_openai_client",
            side_effect=AssertionError("OpenAI must not be constructed"),
        ),
    ):
        result, _ = await write_banter(state, config)

    assert len(result) == 1
    assert result[0][1] == "E torniamo alla musica!"


@pytest.mark.asyncio
async def test_write_ad_degrades_to_stock_copy_when_registry_unavailable(config, state):
    """Ad generation with keys but no registry route -> minimal stock spot, no API call."""
    config.anthropic_api_key = "test-key"
    config.openai_api_key = "openai-key"
    config.models = _empty_models()
    brand = AdBrand(name="FallbackBrand", tagline="Sempre il top", category="tech")
    voices = {"default": AdVoice(name="Voce Due", voice="it-IT-DiegoNeural", style="calm")}

    anthropic_cls = MagicMock(side_effect=AssertionError("Anthropic must not be constructed"))
    with (
        patch("mammamiradio.hosts.scriptwriter._anthropic_client", None),
        patch("mammamiradio.hosts.scriptwriter.anthropic.AsyncAnthropic", anthropic_cls),
        patch(
            "mammamiradio.hosts.scriptwriter._get_openai_client",
            side_effect=AssertionError("OpenAI must not be constructed"),
        ),
    ):
        result = await write_ad(brand, voices, state, config)

    assert result.brand == "FallbackBrand"
    assert result.parts[0].type == "sfx"
    assert result.parts[0].sfx == "chime"
    assert [part.text for part in result.parts if part.type == "voice"] == [
        "FallbackBrand. Because you deserve it, amici."
    ]


@pytest.mark.asyncio
async def test_write_news_flash_degrades_to_stock_copy_when_registry_unavailable(config, state):
    """News flash with keys but no registry route -> mode-driven stock line, no API call."""
    config.anthropic_api_key = "test-key"
    config.openai_api_key = "openai-key"
    config.super_italian_mode = False
    config.models = _empty_models()

    anthropic_cls = MagicMock(side_effect=AssertionError("Anthropic must not be constructed"))
    with (
        patch("mammamiradio.hosts.scriptwriter._anthropic_client", None),
        patch("mammamiradio.hosts.scriptwriter.anthropic.AsyncAnthropic", anthropic_cls),
        patch(
            "mammamiradio.hosts.scriptwriter._get_openai_client",
            side_effect=AssertionError("OpenAI must not be constructed"),
        ),
    ):
        _host, text, _category = await write_news_flash(state, config)

    assert text in scriptwriter_module._NEWS_FLASH_STOCK["en"]


# --- Concurrent auth-flood prevention ---


@pytest.mark.asyncio
async def test_concurrent_401s_trigger_exactly_one_anthropic_attempt(config, state):
    """N tasks racing _generate_json_response against a bad key must serialize.

    Reproduces a production auth flood: concurrent banter/ad/transition tasks all
    raced past the block check before any could set _anthropic_auth_blocked_until.
    After the fix, the attempt lock serializes the critical section so only the
    first concurrent task hits Anthropic; the rest see the block and fall back.
    """
    import asyncio as _asyncio

    from mammamiradio.hosts.scriptwriter import _generate_json_response

    class _AuthError(Exception):
        pass

    config.openai_api_key = "openai-key"
    host_name = config.hosts[0].name
    openai_client = _mock_openai_response(json.dumps({"lines": [{"host": host_name, "text": "Fallback."}]}))

    mock_client = MagicMock()
    mock_client.messages = MagicMock()
    mock_client.messages.create = AsyncMock(side_effect=_AuthError("invalid x-api-key"))

    with (
        patch("mammamiradio.hosts.scriptwriter._anthropic_client", None),
        patch("mammamiradio.hosts.scriptwriter._openai_client", None),
        patch("mammamiradio.hosts.scriptwriter.anthropic.AsyncAnthropic", MagicMock(return_value=mock_client)),
        patch("mammamiradio.hosts.scriptwriter._get_openai_client", return_value=openai_client),
    ):
        results = await _asyncio.gather(
            *(
                _generate_json_response(
                    prompt="p", config=config, state=state, model="claude-test", max_tokens=100, caller="banter"
                )
                for _ in range(8)
            ),
            return_exceptions=True,
        )

    assert mock_client.messages.create.await_count == 1, (
        f"expected 1 Anthropic attempt across 8 concurrent calls, got {mock_client.messages.create.await_count}"
    )
    assert state.anthropic_auth_failures == 1
    assert all(not isinstance(r, Exception) for r in results), f"unexpected exceptions: {results}"


@pytest.mark.asyncio
async def test_concurrent_429s_trigger_one_short_circuit_trip_and_prompt_fallbacks(config, state):
    """Concurrent overload work should reach the backup writer without a retry storm."""
    import mammamiradio.hosts.scriptwriter as sw
    from mammamiradio.hosts.scriptwriter import _generate_json_response

    config.openai_api_key = "openai-key"
    openai_client = _mock_openai_response(json.dumps({"ok": "fallback"}))
    rate_limited = _anthropic_status_error(
        anthropic.RateLimitError,
        429,
        error_type="rate_limit_error",
    )
    mock_client = MagicMock()
    mock_client.messages = MagicMock()
    mock_client.messages.create = AsyncMock(side_effect=rate_limited)

    with (
        patch("mammamiradio.hosts.scriptwriter._anthropic_client", None),
        patch("mammamiradio.hosts.scriptwriter._openai_client", None),
        patch("mammamiradio.hosts.scriptwriter.anthropic.AsyncAnthropic", MagicMock(return_value=mock_client)),
        patch("mammamiradio.hosts.scriptwriter._get_openai_client", return_value=openai_client),
        patch.object(
            sw, "_trip_anthropic_circuit_and_fallback", wraps=sw._trip_anthropic_circuit_and_fallback
        ) as trip_spy,
    ):
        results = await asyncio.gather(
            *(
                _generate_json_response(
                    prompt="p", config=config, state=state, model="claude-test", max_tokens=100, caller="banter"
                )
                for _ in range(8)
            ),
            return_exceptions=True,
        )

    assert mock_client.messages.create.await_count == 1
    assert trip_spy.call_count == 1
    assert openai_client.chat.completions.create.call_count == 8
    assert all(result == {"ok": "fallback"} for result in results), f"unexpected results: {results}"


@pytest.mark.asyncio
async def test_memory_extract_shares_foreground_anthropic_auth_flood_guard(config, state):
    from mammamiradio.hosts.scriptwriter import _generate_json_response

    class _AuthError(Exception):
        pass

    config.openai_api_key = "openai-key"
    openai_client = _mock_openai_response(json.dumps({"ok": "fallback"}))

    mock_client = MagicMock()
    mock_client.messages = MagicMock()
    mock_client.messages.create = AsyncMock(side_effect=_AuthError("invalid x-api-key"))

    with (
        patch("mammamiradio.hosts.scriptwriter._anthropic_client", None),
        patch("mammamiradio.hosts.scriptwriter._openai_client", None),
        patch("mammamiradio.hosts.scriptwriter.anthropic.AsyncAnthropic", MagicMock(return_value=mock_client)),
        patch("mammamiradio.hosts.scriptwriter._get_openai_client", return_value=openai_client),
    ):
        results = await asyncio.gather(
            _generate_json_response(
                prompt="foreground",
                config=config,
                state=state,
                model="claude-test",
                max_tokens=100,
                caller="banter",
            ),
            _generate_json_response(
                prompt="memory",
                config=config,
                state=state,
                model="claude-test",
                max_tokens=100,
                caller=MEMORY_EXTRACT_CALLER,
            ),
            return_exceptions=True,
        )

    assert mock_client.messages.create.await_count == 1, (
        "memory_extract must share the foreground Anthropic attempt lock so one "
        "bad key trips the circuit before the sibling request reaches Anthropic"
    )
    assert state.anthropic_disabled_until > 0
    assert state.anthropic_auth_failures == 1
    assert all(result == {"ok": "fallback"} for result in results)


@pytest.mark.asyncio
async def test_concurrent_400s_no_openai_all_reraise(config, state):
    """Concurrent auth failures with no OpenAI fallback: first raises, rest see block and raise cleanly."""
    import asyncio as _asyncio

    from mammamiradio.hosts.scriptwriter import _generate_json_response

    class _AuthError(Exception):
        pass

    config.openai_api_key = ""
    mock_client = MagicMock()
    mock_client.messages = MagicMock()
    mock_client.messages.create = AsyncMock(side_effect=_AuthError("invalid x-api-key"))

    with (
        patch("mammamiradio.hosts.scriptwriter._anthropic_client", None),
        patch("mammamiradio.hosts.scriptwriter.anthropic.AsyncAnthropic", MagicMock(return_value=mock_client)),
    ):
        results = await _asyncio.gather(
            *(
                _generate_json_response(
                    prompt="p", config=config, state=state, model="claude-test", max_tokens=100, caller="banter"
                )
                for _ in range(5)
            ),
            return_exceptions=True,
        )

    # Exactly one real HTTP attempt; the rest see the block and RuntimeError out.
    assert mock_client.messages.create.await_count == 1
    assert state.anthropic_auth_failures == 1
    assert sum(isinstance(r, _AuthError) for r in results) == 1
    assert sum(isinstance(r, RuntimeError) for r in results) == 4


@pytest.mark.asyncio
async def test_backoff_expiry_allows_exactly_one_retry_and_logs_once(config, state, caplog):
    """After backoff expires, next call retries Anthropic once (not a flood); log fires once."""
    import logging as _logging

    import mammamiradio.hosts.scriptwriter as sw
    from mammamiradio.hosts.scriptwriter import _generate_json_response

    config.openai_api_key = "openai-key"
    host_name = config.hosts[0].name
    openai_client = _mock_openai_response(json.dumps({"lines": [{"host": host_name, "text": "Fallback."}]}))

    class _AuthError(Exception):
        pass

    mock_client = MagicMock()
    mock_client.messages = MagicMock()
    mock_client.messages.create = AsyncMock(side_effect=_AuthError("invalid x-api-key"))

    # Pre-set an expired block for the current key.
    sw._anthropic_auth_blocked_key = config.anthropic_api_key
    sw._anthropic_auth_blocked_until = 1.0  # in the past
    sw._anthropic_block_expired_logged = False

    caplog.set_level(_logging.INFO, logger="mammamiradio.hosts.scriptwriter")

    with (
        patch("mammamiradio.hosts.scriptwriter._anthropic_client", None),
        patch("mammamiradio.hosts.scriptwriter._openai_client", None),
        patch("mammamiradio.hosts.scriptwriter.anthropic.AsyncAnthropic", MagicMock(return_value=mock_client)),
        patch("mammamiradio.hosts.scriptwriter._get_openai_client", return_value=openai_client),
    ):
        # First call after expiry: should retry Anthropic once.
        await _generate_json_response(
            prompt="p", config=config, state=state, model="claude-test", max_tokens=100, caller="banter"
        )
        # Second call within the new backoff: no Anthropic attempt.
        await _generate_json_response(
            prompt="p", config=config, state=state, model="claude-test", max_tokens=100, caller="banter"
        )

    assert mock_client.messages.create.await_count == 1
    expiry_logs = [r for r in caplog.records if "backoff expired" in r.getMessage()]
    assert len(expiry_logs) == 1, (
        f"expected 1 expiry log, got {len(expiry_logs)}: {[r.getMessage() for r in caplog.records]}"
    )


@pytest.mark.asyncio
async def test_transient_backoff_expiry_logs_once_for_each_newly_expired_block(config, state, caplog):
    """Each expired transient block gets one recovery log before the next short trip."""
    import logging

    import mammamiradio.hosts.scriptwriter as sw
    from mammamiradio.hosts.scriptwriter import _generate_json_response

    config.openai_api_key = "openai-key"
    openai_client = _mock_openai_response(json.dumps({"ok": "fallback"}))
    errors = [_anthropic_status_error(anthropic.RateLimitError, 429, error_type="rate_limit_error") for _ in range(3)]
    mock_client = MagicMock()
    mock_client.messages = MagicMock()
    mock_client.messages.create = AsyncMock(side_effect=errors)
    caplog.set_level(logging.INFO, logger="mammamiradio.hosts.scriptwriter")

    with (
        patch("mammamiradio.hosts.scriptwriter._anthropic_client", None),
        patch("mammamiradio.hosts.scriptwriter._openai_client", None),
        patch("mammamiradio.hosts.scriptwriter.anthropic.AsyncAnthropic", MagicMock(return_value=mock_client)),
        patch("mammamiradio.hosts.scriptwriter._get_openai_client", return_value=openai_client),
    ):
        await _generate_json_response(
            prompt="p", config=config, state=state, model="claude-test", max_tokens=100, caller="banter"
        )
        sw._anthropic_auth_blocked_until = sw.time.time() - 1
        await _generate_json_response(
            prompt="p", config=config, state=state, model="claude-test", max_tokens=100, caller="banter"
        )
        sw._anthropic_auth_blocked_until = sw.time.time() - 1
        await _generate_json_response(
            prompt="p", config=config, state=state, model="claude-test", max_tokens=100, caller="banter"
        )

    assert mock_client.messages.create.await_count == 3
    expiry_logs = [record for record in caplog.records if "backoff expired" in record.getMessage()]
    assert len(expiry_logs) == 2


@pytest.mark.asyncio
async def test_key_rotation_clears_block(config, state):
    """Loading a different anthropic_api_key resets the block so the new key is tried."""
    import mammamiradio.hosts.scriptwriter as sw
    from mammamiradio.hosts.scriptwriter import _generate_json_response

    # Simulate prior block on the OLD key.
    sw._anthropic_auth_blocked_key = "old-key-that-401d"
    sw._anthropic_auth_blocked_until = float("inf")

    config.anthropic_api_key = "fresh-rotated-key"
    config.openai_api_key = ""

    ok_client = _mock_anthropic_response(json.dumps({"ok": True}))

    with (
        patch("mammamiradio.hosts.scriptwriter._anthropic_client", None),
        patch("mammamiradio.hosts.scriptwriter.anthropic.AsyncAnthropic", ok_client),
    ):
        result = await _generate_json_response(
            prompt="p", config=config, state=state, model="claude-test", max_tokens=100, caller="banter"
        )

    assert result == {"ok": True}
    assert sw._anthropic_auth_blocked_key == ""
    assert sw._anthropic_auth_blocked_until == 0.0


@pytest.mark.asyncio
async def test_write_banter_injects_running_gag_with_instruction_outside_fence(config, state):
    """Gag DATA goes inside <home_state_data>; the use/no-use INSTRUCTION outside it."""
    config.homeassistant.enabled = True
    config.homeassistant.context_enabled = True
    state.ha_running_gag = "La macchina del caffè: spento/a → acceso/a, di nuovo stasera."
    captured = {}

    async def _fake_generate_json_response(**kwargs):
        captured["prompt"] = kwargs["prompt"]
        return {"lines": [{"host": config.hosts[0].name, "text": "Ancora caffè?"}], "new_joke": None}

    with patch(
        "mammamiradio.hosts.scriptwriter._generate_json_response",
        side_effect=_fake_generate_json_response,
    ):
        await write_banter(state, config)

    prompt = captured["prompt"]
    assert "STASERA:" in prompt
    assert "di nuovo stasera" in prompt
    assert "RUNNING GAG:" in prompt
    # The instruction must sit OUTSIDE the fence (before the opening tag); the
    # gag data must sit INSIDE it. The opening fence is the tag-on-its-own-line
    # ("<home_state_data>\n"); the bare "<home_state_data>" also appears in the
    # IMPORTANT boundary instruction, so anchor on the newline-delimited tags.
    fence_open = prompt.index("<home_state_data>\n")
    fence_close = prompt.index("</home_state_data>")
    assert prompt.index("RUNNING GAG:") < fence_open
    assert fence_open < prompt.index("STASERA:") < fence_close
    # Consumed after one use.
    assert state.ha_running_gag == ""


@pytest.mark.asyncio
async def test_write_banter_omits_running_gag_block_when_empty(config, state):
    """S2 empty-fallback: no gag → no STASERA block, no instruction, no crash."""
    config.super_italian_mode = True
    state.ha_running_gag = ""
    captured = {}

    async def _fake_generate_json_response(**kwargs):
        captured["prompt"] = kwargs["prompt"]
        return {"lines": [{"host": config.hosts[0].name, "text": "Si parte."}], "new_joke": None}

    with patch(
        "mammamiradio.hosts.scriptwriter._generate_json_response",
        side_effect=_fake_generate_json_response,
    ):
        result, _ = await write_banter(state, config)

    prompt = captured["prompt"]
    assert "STASERA:" not in prompt
    assert "RUNNING GAG:" not in prompt
    assert len(result) == 1


# ---------------------------------------------------------------------------
# Language-mode policy: every LLM speech surface carries the shared mode rule
# (Super Italian ON = full Italian; OFF = roughly 75% English / 25% Italian).
# ---------------------------------------------------------------------------

_LANG_MODE_CASES = [
    (True, "ALL text in Italian.", "Target 75% English"),
    (False, "Target 75% English / 25% Italian", "ALL text in Italian."),
]


@pytest.mark.asyncio
@pytest.mark.parametrize(("super_italian", "expected", "forbidden"), _LANG_MODE_CASES)
async def test_news_flash_prompt_carries_mode_language_rule(config, state, super_italian, expected, forbidden):
    """The news RULES list follows the station language mode instead of overriding it."""
    config.super_italian_mode = super_italian
    with patch(
        "mammamiradio.hosts.scriptwriter._generate_json_response",
        new_callable=AsyncMock,
        return_value={"text": "Breaking news, amici: the update is certain."},
    ) as mock_generate:
        await write_news_flash(state, config, category="breaking")

    prompt = mock_generate.await_args.kwargs["prompt"]
    assert expected in prompt
    assert forbidden not in prompt


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("super_italian", "expected"),
    [(True, "ALL text in Italian."), (False, "Target 75% English / 25% Italian")],
)
async def test_weather_flash_language_governed_by_mode_rule_only(config, state, super_italian, expected):
    """The weather category description carries no language clause of its own — it
    used to say "delivered in it" and contradicted the mode rule in the same prompt."""
    config.super_italian_mode = super_italian
    state.ha_weather_arc = "Meteo: sereno, 25C."
    with patch(
        "mammamiradio.hosts.scriptwriter._generate_json_response",
        new_callable=AsyncMock,
        return_value={"text": "Sunny outside, amici — chaos in the studio."},
    ) as mock_generate:
        await write_news_flash(state, config, category="weather")

    prompt = mock_generate.await_args.kwargs["prompt"]
    assert "delivered in" not in prompt
    assert expected in prompt


@pytest.mark.asyncio
@pytest.mark.parametrize(("super_italian", "expected", "forbidden"), _LANG_MODE_CASES)
async def test_transition_prompt_carries_mode_language_rule(config, state, super_italian, expected, forbidden):
    """Transition voiceovers follow the station language mode like every other segment."""
    config.super_italian_mode = super_italian
    state.played_tracks = [Track(title="L'Estate", artist="Vivaldi", duration_ms=180000, spotify_id="v1")]
    with patch(
        "mammamiradio.hosts.scriptwriter._generate_json_response",
        new_callable=AsyncMock,
        return_value={"text": "—e dai— si va avanti."},
    ) as mock_generate:
        await write_transition(state, config, next_segment="banter")

    prompt = mock_generate.await_args.kwargs["prompt"]
    assert expected in prompt
    assert forbidden not in prompt


@pytest.mark.asyncio
@pytest.mark.parametrize(("super_italian", "expected", "forbidden"), _LANG_MODE_CASES)
async def test_ad_prompt_carries_mode_language_rule(config, state, super_italian, expected, forbidden):
    """Ad spots follow the station language mode — no more all-Italian ads inside an
    English-led normal-mode show."""
    config.super_italian_mode = super_italian
    brand = AdBrand(name="TestBrand", tagline="Il meglio del meglio", category="food")
    voices = {"default": AdVoice(name="Voce Uno", voice="it-IT-IsabellaNeural", style="enthusiastic")}
    with patch(
        "mammamiradio.hosts.scriptwriter._generate_json_response",
        new_callable=AsyncMock,
        return_value={
            "parts": [{"type": "voice", "text": "Buy now, amici!"}],
            "mood": "upbeat",
            "summary": "Un test",
        },
    ) as mock_generate:
        await write_ad(brand, voices, state, config)

    prompt = mock_generate.await_args.kwargs["prompt"]
    assert expected in prompt
    assert forbidden not in prompt


@pytest.mark.asyncio
@pytest.mark.parametrize(("super_italian", "expected", "forbidden"), _LANG_MODE_CASES)
async def test_record_hunt_block_carries_mode_language_rule(config, state, super_italian, expected, forbidden):
    """The record-hunt notice inherits the shared mode rule (it used to
    carry its own hand-rolled language line)."""
    config.super_italian_mode = super_italian
    config.party_mode = None
    host_name = config.hosts[0].name
    state.heading = Heading(
        id="heading-80s",
        seed="classic://italian/80s",
        label="Anni '80",
        set_at=1.0,
        set_by="operator",
    )
    state.heading_pending_announcement = "Anni '80"
    with (
        patch(
            "mammamiradio.hosts.scriptwriter._generate_json_response",
            new_callable=AsyncMock,
            return_value={"lines": [{"host": host_name, "text": "Okay, we are here, amici."}], "new_joke": None},
        ) as mock_generate,
        patch("mammamiradio.hosts.scriptwriter.write_persisted_heading"),
    ):
        await write_banter(state, config)

    prompt = mock_generate.await_args.kwargs["prompt"]
    assert "RECORD HUNT:" in prompt
    assert "digging through LP/CD crates" in prompt
    assert expected in prompt
    assert forbidden not in prompt


@pytest.mark.asyncio
async def test_record_hunt_coexists_with_persistent_festival_mode(config, state):
    config.super_italian_mode = True
    host_name = config.hosts[0].name
    config.party_mode = "festival"
    state.heading = Heading(
        id="heading-80s",
        seed="classic://italian/80s",
        label="Anni '80",
        set_at=1.0,
        set_by="operator",
    )
    state.heading_pending_announcement = "Anni '80"
    state.heading_pending_narration_kind = "first_found"

    with patch(
        "mammamiradio.hosts.scriptwriter._generate_json_response",
        new_callable=AsyncMock,
        return_value={"lines": [{"host": host_name, "text": "Ok, ci siamo."}], "new_joke": None},
    ) as mock_generate:
        await write_banter(state, config)

    prompt = mock_generate.await_args.kwargs["prompt"]
    assert "FESTIVAL MODE" in prompt
    assert "RECORD HUNT:" in prompt
    assert state.heading_pending_announcement == ""
    assert state.heading_pending_narration_kind == ""


@pytest.mark.asyncio
async def test_record_hunt_waits_behind_listener_request(config, state):
    host_name = config.hosts[0].name
    config.party_mode = None
    state.heading = Heading(
        id="heading-80s",
        seed="classic://italian/80s",
        label="Anni '80",
        set_at=1.0,
        set_by="operator",
    )
    state.heading_pending_announcement = "Anni '80"
    state.heading_pending_narration_kind = "hunt_start"
    state.pending_requests.append({"name": "Luca", "message": "saluti", "type": "message"})

    with patch(
        "mammamiradio.hosts.scriptwriter._generate_json_response",
        new_callable=AsyncMock,
        return_value={"lines": [{"host": host_name, "text": "Ok"}], "new_joke": None},
    ) as mock_generate:
        await write_banter(state, config)

    prompt = mock_generate.await_args.kwargs["prompt"]
    assert "LISTENER REQUEST" in prompt
    assert "RECORD HUNT:" not in prompt
    assert state.heading_pending_announcement == "Anni '80"
    assert state.heading_pending_narration_kind == "hunt_start"


def _two_host_banter_payload(config) -> dict:
    regulars = _regular_hosts(config)
    return {
        "lines": [
            {"host": regulars[0].name, "text": "The studio keeps moving, amici."},
            {"host": regulars[1].name, "text": "Exactly, the next record is ready."},
        ],
        "new_joke": None,
    }


def test_system_prompt_frames_shape_over_standing_conflict(config):
    prompt = _build_system_prompt(config)
    assert "per-segment exchange-shape directive" in prompt
    assert "sole authority" in prompt
    assert "including segments with no conflict at all" in prompt
    assert "Roast listeners and Italy" in prompt
    assert "Roast another host only when the exchange-shape directive" in prompt
    assert config.station.theme in prompt
    for host in config.hosts:
        assert host.name in prompt
        assert host.style in prompt
    assert "CONFLICT IS MANDATORY" not in prompt
    assert "Giulia CUTS MARCO OFF" not in prompt
    assert "Roast listeners, roast each other" not in prompt
    assert "interrupt yourself" not in prompt


@pytest.mark.asyncio
async def test_write_banter_injects_exchange_shape_on_normal_success(config, state):
    config.party_mode = None
    payload = _two_host_banter_payload(config)
    with (
        patch(
            "mammamiradio.hosts.scriptwriter._generate_json_response",
            new_callable=AsyncMock,
            return_value=payload,
        ) as mock_generate,
        patch("mammamiradio.hosts.scriptwriter.random.random", return_value=0.99),
    ):
        result, commit = await write_banter(state, config)

    prompt = mock_generate.await_args.kwargs["prompt"]
    assert "EXCHANGE SHAPE (" in prompt
    assert result
    assert commit is not None
    assert commit.exchange_shape_id in {
        "marco_runaway_giulia_contains",
        "giulia_leads_marco_derails",
        "shared_memory_callback",
        "temporary_alliance",
        "marco_surprisingly_right",
        "no_conflict_joint_observation",
        "bit_escalation_clean_landing",
        "giulia_small_confession_marco_misreads",
    }
    assert commit.exchange_shape_skip_reason is None
    assert list(state.recent_shapes) == []
    commit.apply(state, config)
    assert list(state.recent_shapes) == [commit.exchange_shape_id]


@pytest.mark.asyncio
async def test_write_banter_uses_generic_shape_for_custom_pair(config, state):
    from mammamiradio.hosts import prompt_world

    config.party_mode = None
    config.hosts = [
        HostPersonality(name="Alice", voice="it-IT-IsabellaNeural", style="warm and observant"),
        HostPersonality(name="Bob", voice="it-IT-DiegoNeural", style="dry and concise"),
    ]
    payload = _two_host_banter_payload(config)
    with (
        patch(
            "mammamiradio.hosts.scriptwriter._generate_json_response",
            new_callable=AsyncMock,
            return_value=payload,
        ) as mock_generate,
        patch("mammamiradio.hosts.scriptwriter.random.random", return_value=0.99),
    ):
        result, commit = await write_banter(state, config)

    assert result
    assert commit is not None
    assert commit.exchange_shape_id in prompt_world.GENERIC_EXCHANGE_SHAPES
    assert commit.exchange_shape_skip_reason is None
    assert list(state.recent_shapes) == []
    commit.apply(state, config)
    assert list(state.recent_shapes) == [commit.exchange_shape_id]
    shape_prompt = mock_generate.await_args.kwargs["prompt"].split("EXCHANGE SHAPE (", maxsplit=1)[1]
    assert "SHARED HISTORY" not in shape_prompt
    assert "Marco" not in shape_prompt
    assert "Giulia" not in shape_prompt


@pytest.mark.asyncio
async def test_write_banter_skips_shape_for_single_host_roster(config, state):
    config.super_italian_mode = True
    config.party_mode = None
    config.hosts = [
        HostPersonality(name="Solo", voice="it-IT-IsabellaNeural", style="calm and direct"),
    ]
    payload = {"lines": [{"host": "Solo", "text": "La musica continua."}], "new_joke": None}
    with patch(
        "mammamiradio.hosts.scriptwriter._generate_json_response",
        new_callable=AsyncMock,
        return_value=payload,
    ) as mock_generate:
        result, commit = await write_banter(state, config)

    assert result
    assert commit is not None
    assert commit.exchange_shape_id is None
    assert commit.exchange_shape_skip_reason == "ineligible_roster"
    commit.apply(state, config)
    assert "EXCHANGE SHAPE (" not in mock_generate.await_args.kwargs["prompt"]
    assert list(state.recent_shapes) == []
    assert list(state.recent_lore) == []


@pytest.mark.asyncio
@pytest.mark.parametrize("line_count", [1, 2])
async def test_write_banter_does_not_claim_shape_for_single_speaker_result(config, state, line_count):
    config.super_italian_mode = True
    config.party_mode = None
    host_name = _regular_hosts(config)[0].name
    authored = [
        {"host": host_name, "text": "La musica continua."},
        {"host": host_name, "text": "Il prossimo disco è pronto."},
    ][:line_count]
    with (
        patch(
            "mammamiradio.hosts.scriptwriter._generate_json_response",
            new_callable=AsyncMock,
            return_value={"lines": authored, "new_joke": None},
        ),
        patch("mammamiradio.hosts.scriptwriter.random.random", return_value=0.99),
    ):
        result, commit = await write_banter(state, config)

    assert len(result) == line_count
    assert commit is not None
    assert commit.exchange_shape_id is None
    assert commit.exchange_shape_skip_reason == "single_host_result"
    commit.apply(state, config)
    assert list(state.recent_shapes) == []
    assert list(state.recent_lore) == []


@pytest.mark.asyncio
async def test_write_banter_skips_shape_for_festival_guest_and_chaos(config, state):
    payload = _two_host_banter_payload(config)

    config.party_mode = "festival"
    with (
        patch(
            "mammamiradio.hosts.scriptwriter._generate_json_response",
            new_callable=AsyncMock,
            return_value=payload,
        ) as mock_generate,
        patch("mammamiradio.hosts.scriptwriter.random.random", return_value=0.99),
    ):
        _result, commit = await write_banter(state, config)
    assert "EXCHANGE SHAPE (" not in mock_generate.await_args.kwargs["prompt"]
    assert commit is not None
    assert commit.exchange_shape_id is None
    assert commit.exchange_shape_skip_reason == "festival"
    assert list(state.recent_shapes) == []

    config.party_mode = None
    with (
        patch(
            "mammamiradio.hosts.scriptwriter._generate_json_response",
            new_callable=AsyncMock,
            return_value=payload,
        ) as mock_generate,
        patch("mammamiradio.hosts.scriptwriter.random.random", return_value=0.0),
    ):
        _result, commit = await write_banter(state, config)
    assert "EXCHANGE SHAPE (" not in mock_generate.await_args.kwargs["prompt"]
    assert commit is not None
    assert commit.exchange_shape_skip_reason == "guest"
    assert list(state.recent_shapes) == []

    with (
        patch(
            "mammamiradio.hosts.scriptwriter._generate_json_response",
            new_callable=AsyncMock,
            return_value=payload,
        ) as mock_generate,
        patch("mammamiradio.hosts.scriptwriter.random.random", return_value=0.99),
    ):
        _result, commit = await write_banter(state, config, chaos_subtype=ChaosSubtype.FOURTH_WALL)
    prompt = mock_generate.await_args.kwargs["prompt"]
    assert "EXCHANGE SHAPE (" not in prompt
    assert commit is not None
    assert commit.exchange_shape_skip_reason == "chaos"
    assert list(state.recent_shapes) == []
    assert list(state.recent_lore) == []


@pytest.mark.asyncio
async def test_write_banter_defers_recency_until_queue_acceptance(config, state):
    config.party_mode = None
    payload = _two_host_banter_payload(config)
    with (
        patch(
            "mammamiradio.hosts.scriptwriter._generate_json_response",
            new_callable=AsyncMock,
            return_value=payload,
        ),
        patch("mammamiradio.hosts.scriptwriter.random.random", return_value=0.99),
    ):
        _result, commit = await write_banter(state, config)
    assert commit is not None
    assert list(state.recent_shapes) == []
    commit.apply(state, config)
    assert list(state.recent_shapes) == [commit.exchange_shape_id]


def test_banter_commit_queue_acceptance_records_shape_and_lore(state):
    commit = scriptwriter_module.BanterCommit(
        exchange_shape_id="shared_memory_callback",
        exchange_lore_id="demo_tape",
    )

    assert list(state.recent_shapes) == []
    assert list(state.recent_lore) == []
    commit.apply_queue_acceptance(state)
    assert list(state.recent_shapes) == ["shared_memory_callback"]
    assert list(state.recent_lore) == ["demo_tape"]


@pytest.mark.asyncio
async def test_write_banter_no_llm_does_not_record_shape_recency(config, state):
    config.anthropic_api_key = ""
    config.openai_api_key = ""
    result, commit = await write_banter(state, config)
    assert result
    assert commit is None
    assert list(state.recent_shapes) == []
    assert list(state.recent_lore) == []


@pytest.mark.asyncio
async def test_write_banter_generation_exception_does_not_record_shape_recency(config, state):
    with patch(
        "mammamiradio.hosts.scriptwriter._generate_json_response",
        new_callable=AsyncMock,
        side_effect=RuntimeError("provider down"),
    ):
        result, commit = await write_banter(state, config)
    assert result
    assert commit is None
    assert list(state.recent_shapes) == []
    assert list(state.recent_lore) == []


@pytest.mark.asyncio
async def test_write_banter_empty_fallback_and_post_restart_empty_deques(config, state):
    config.party_mode = None
    with (
        patch(
            "mammamiradio.hosts.scriptwriter._generate_json_response",
            new_callable=AsyncMock,
            return_value={"lines": [], "new_joke": None},
        ),
        patch("mammamiradio.hosts.scriptwriter.random.random", return_value=0.99),
    ):
        result, commit = await write_banter(state, config)
    assert result
    assert commit is None
    assert list(state.recent_shapes) == []

    restarted = StationState(playlist=list(state.playlist))
    assert list(restarted.recent_shapes) == []
    assert list(restarted.recent_lore) == []
    payload = _two_host_banter_payload(config)
    with (
        patch(
            "mammamiradio.hosts.scriptwriter._generate_json_response",
            new_callable=AsyncMock,
            return_value=payload,
        ),
        patch("mammamiradio.hosts.scriptwriter.random.random", return_value=0.99),
    ):
        lines, success_commit = await write_banter(restarted, config)
    assert lines
    assert success_commit is not None
    assert list(restarted.recent_shapes) == []
    success_commit.apply(restarted, config)
    assert success_commit.exchange_shape_id in restarted.recent_shapes


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "responses,counts,raises",
    [
        (["This song is ready."], (0, 0), False),
        (["Questa canzone è bella.", "This song is ready."], (1, 0), False),
        (["Questa canzone è bella."] * 2, (1, 1), True),
        ([RuntimeError("provider unavailable")], (0, 0), True),
        ([ValueError("malformed JSON")], (0, 0), True),
        (["Questa canzone è bella.", RuntimeError("provider unavailable")], (1, 0), True),
    ],
)
async def test_language_guard_counts_only_language_rejections(config, state, responses, counts, raises):
    config.super_italian_mode = False
    state.language_guard_rejections, state.language_guard_failures = 3, 2
    with patch(
        "mammamiradio.hosts.scriptwriter._generate_json_response",
        new_callable=AsyncMock,
        side_effect=[{"text": response} if isinstance(response, str) else response for response in responses],
    ) as generate:
        call = scriptwriter_module._generate_json_response_with_language_guard(
            prompt="test", config=config, state=state, model=None, max_tokens=100, caller="transition"
        )
        if raises:
            with pytest.raises((ValueError, RuntimeError)):
                await call
        else:
            await call
    assert generate.await_count == len(responses)
    assert (state.language_guard_rejections, state.language_guard_failures) == (3 + counts[0], 2 + counts[1])


@pytest.mark.parametrize("surface", [None, "banter", "news_flash", "ad", "transition"])
def test_bilingual_transition_exception_does_not_relax_other_surfaces(config, surface):
    config.super_italian_mode = False
    accepted = scriptwriter_module._normal_mode_language_ok(
        ["Modus just melted us, ma prima delle pubblicità—una cosa veloce."], config, surface=surface
    )
    assert accepted is (surface == "transition")


@pytest.mark.asyncio
@pytest.mark.parametrize("repaired", [False, True])
async def test_transition_final_language_failure_is_counted_once(config, state, repaired):
    config.super_italian_mode = False
    responses = [{"text": "This song is ready for you."}]
    if repaired:
        responses.insert(0, {"text": "Questa canzone è bella."})
    with (
        patch("mammamiradio.hosts.scriptwriter._generate_json_response", new=AsyncMock(side_effect=responses)),
        patch("mammamiradio.hosts.scriptwriter._massage_transition_text", return_value="Questa canzone è bella."),
    ):
        _host, text, track_ref = await write_transition(state, config)
    assert text != "Questa canzone è bella."
    assert track_ref is None
    assert (state.language_guard_rejections, state.language_guard_failures) == (int(repaired), 1)


@pytest.mark.asyncio
async def test_listener_truth_repair_counts_final_language_failure(config, state):
    config.super_italian_mode = False
    response = {"lines": [{"host": host.name, "text": "Questa canzone è bella."} for host in _regular_hosts(config)]}
    with patch(
        "mammamiradio.hosts.scriptwriter._generate_json_response", new=AsyncMock(return_value=response)
    ) as generate:
        assert await scriptwriter_module.repair_banter_without_listener_context(state, config) is None
    assert generate.await_count == 2
    assert (state.language_guard_rejections, state.language_guard_failures) == (1, 1)


@pytest.mark.asyncio
async def test_listener_truth_repair_gets_its_one_language_retry(config, state):
    config.super_italian_mode = False
    responses = [
        {"lines": [{"host": host.name, "text": text} for host in _regular_hosts(config)]}
        for text in ("Questa canzone è bella.", "This song is ready for you.")
    ]
    with patch(
        "mammamiradio.hosts.scriptwriter._generate_json_response", new=AsyncMock(side_effect=responses)
    ) as generate:
        lines = await scriptwriter_module.repair_banter_without_listener_context(state, config)
    assert lines and len(lines) == len(_regular_hosts(config))
    assert all(line.text == "This song is ready for you." for line in lines)
    assert generate.await_count == 2
    assert (state.language_guard_rejections, state.language_guard_failures) == (1, 0)


@pytest.mark.asyncio
@pytest.mark.parametrize("pool_index", range(4))
@pytest.mark.parametrize("solo", [False, True])
async def test_normal_mode_selects_each_complete_fallback_pool(config, state, pool_index, solo):
    config.super_italian_mode = False
    if solo:
        config.hosts = [_regular_hosts(config)[0]]
    pools = _banter_fallback_pools(config)
    assert len(pools) == 4
    assert len({tuple(line.text for line in pool) for pool in pools}) == 4
    hosts = _regular_hosts(config)
    h0, h1 = hosts[0], hosts[-1]
    assert [line.host for line in pools[pool_index]] == ([h0, h1, h0] if pool_index in (0, 2) else [h1, h0, h1])

    def choose(choices):
        return choices[pool_index] if isinstance(choices[0], list) else choices[0]

    with (
        patch("mammamiradio.hosts.scriptwriter.random.choice", side_effect=choose),
        patch("mammamiradio.hosts.scriptwriter.random.random", return_value=0.99),
        patch("mammamiradio.hosts.scriptwriter._generate_json_response", new=AsyncMock(side_effect=RuntimeError)),
    ):
        lines, commit = await write_banter(state, config)
    assert lines == pools[pool_index]
    assert commit is None
    assert scriptwriter_module._normal_mode_language_ok([line.text for line in lines], config)
    assert _banter_turn_taking_ok(lines)
    assert (state.language_guard_rejections, state.language_guard_failures) == (0, 0)


# ---------------------------------------------------------------------------
# Ad fine print: role addressing, prompt contract, format label, pharma authority
# ---------------------------------------------------------------------------


def test_resolve_ad_role_recovers_the_prompt_roster_label():
    """The model returns the roster label, not always the cast key.

    The prompt used to print "BUREAUCRAT (Nonno Aldo)" while the JSON example
    asked for "bureaucrat"; 31% of voice parts came back with a role no cast
    entry matched, silently rendering on default_voice with no speed-up.
    """
    from mammamiradio.hosts.ad_creative import AdVoice
    from mammamiradio.hosts.scriptwriter import _resolve_ad_role

    voices = {"bureaucrat": AdVoice(name="Nonno Aldo", voice="v", style="s", role="bureaucrat")}

    assert _resolve_ad_role("BUREAUCRAT (Nonno Aldo)", voices) == "bureaucrat"
    assert _resolve_ad_role("BUREAUCRAT", voices) == "bureaucrat"
    assert _resolve_ad_role("  bureaucrat  ", voices) == "bureaucrat"
    assert _resolve_ad_role("bureaucrat", voices) == "bureaucrat"


def test_resolve_ad_role_keeps_the_disclaimer_role_addressable_when_uncast():
    """No format but classic_pitch casts a goblin, yet every format addresses one.

    tts._render_part resolves an uncast disclaimer role to the format's own
    voice and still applies the rate, so the token must survive normalization.
    """
    from mammamiradio.hosts.ad_creative import DISCLAIMER_ROLE, AdVoice
    from mammamiradio.hosts.scriptwriter import _resolve_ad_role

    voices = {"seductress": AdVoice(name="Palmira", voice="v", style="s", role="seductress")}

    assert _resolve_ad_role("DISCLAIMER_GOBLIN", voices) == DISCLAIMER_ROLE
    assert _resolve_ad_role(DISCLAIMER_ROLE, voices) == DISCLAIMER_ROLE
    # An unknown role is preserved, not blanked — it must keep falling through
    # to default_voice exactly as before.
    assert _resolve_ad_role("narrator", voices) == "narrator"
    assert _resolve_ad_role("", voices) == ""
    assert _resolve_ad_role(None, voices) == ""


def test_format_roles_always_leave_a_character_besides_the_fine_print():
    """Every format must have someone left to speak once the goblin is excluded.

    Asserts the data, not the source text: an earlier version of this test
    grepped scriptwriter.py for literal lines, so it passed on dead code and
    would have broken on a reformat.
    """
    from mammamiradio.hosts.ad_creative import _FORMAT_ROLES, ALL_FORMATS, DISCLAIMER_ROLE

    for fmt in ALL_FORMATS:
        characters = [r for r in _FORMAT_ROLES[fmt] if r != DISCLAIMER_ROLE]
        assert characters, f"{fmt} has no character role once the disclaimer is excluded"


@pytest.mark.asyncio
async def test_ad_prompt_forbids_faking_speed_in_the_text(config, state):
    """The model glues words together to fake speed; that renders SLOWER.

    Asserts against the rendered prompt rather than the source file.
    """
    captured = {}

    async def _capture(prompt, **kwargs):
        captured["prompt"] = prompt
        return {"parts": [{"type": "voice", "text": "Copy.", "role": "hammer"}]}

    # A fine-print category: the anti-glue rule only exists where fine print does.
    brand = AdBrand(name="Bancone", tagline="T", category="banking")
    voices = {"hammer": AdVoice(name="V", voice="it-IT-DiegoNeural", style="s", role="hammer")}
    with patch("mammamiradio.hosts.scriptwriter._generate_json_response", new=_capture):
        await write_ad(brand, voices, state, config, ad_format="classic_pitch")

    prompt = captured["prompt"]
    assert "never run words together" in prompt
    assert "never join them with hyphens" in prompt
    assert "copied exactly" in prompt


@pytest.mark.asyncio
@pytest.mark.parametrize("ad_format", list(ALL_FORMATS))
async def test_the_fine_print_rule_reaches_every_format(config, state, ad_format):
    """For a brand that carries fine print, every format states the restriction.

    classic_pitch is the one format that casts the goblin, and was the only one
    whose roster omitted the never-for-sales-copy rule. Fine print is now a brand
    trait, so the brand here is in a fine-print category; the no-fine-print side
    is covered by test_no_fine_print_brand_never_hears_the_role.
    """
    from mammamiradio.hosts.ad_creative import _FORMAT_ROLES

    captured = {}

    async def _capture(prompt, **kwargs):
        captured["prompt"] = prompt
        return {"parts": [{"type": "voice", "text": "Copy.", "role": _FORMAT_ROLES[ad_format][0]}]}

    brand = AdBrand(name="Bancone", tagline="T", category="banking")
    voices = {
        r: AdVoice(name=f"V{i}", voice="it-IT-DiegoNeural", style="s", role=r)
        for i, r in enumerate(_FORMAT_ROLES[ad_format])
    }
    with patch("mammamiradio.hosts.scriptwriter._generate_json_response", new=_capture):
        await write_ad(brand, voices, state, config, ad_format=ad_format)

    assert "never for sales copy" in captured["prompt"], f"{ad_format} roster omits the fine-print restriction"


@pytest.mark.asyncio
@pytest.mark.parametrize("only_disclaimer", [False, True])
async def test_pharma_canonical_disclaimer_wins_over_the_models_own(config, state, only_disclaimer):
    """The canonical medicine tail replaces every model disclaimer and ends the ad."""
    from mammamiradio.hosts.ad_creative import DISCLAIMER_ROLE

    config.super_italian_mode = True
    brand = AdBrand(name="Capellissimo", tagline="Circa.", category="pharma")
    voices = {"default": AdVoice(name="Voce Uno", voice="it-IT-IsabellaNeural", style="enthusiastic")}

    model_disclaimer = {"type": "voice", "text": "Non responsabile per capelli.", "role": DISCLAIMER_ROLE}
    model_parts = [model_disclaimer]
    if not only_disclaimer:
        model_parts.insert(0, {"type": "voice", "text": "Capellissimo: capelli da sogno, circa.", "role": "default"})

    with patch(
        "mammamiradio.hosts.scriptwriter._generate_json_response",
        new_callable=AsyncMock,
        return_value={
            "parts": model_parts,
            "summary": "Capellissimo ad",
        },
    ):
        result = await write_ad(brand, voices, state, config)
        if only_disclaimer:
            with pytest.raises(scriptwriter_module.AdGenerationUnavailableError, match="only fine print"):
                await write_ad(brand, voices, state, config, require_generated=True)

    disclaimers = [p for p in result.parts if p.role == DISCLAIMER_ROLE]
    assert len(disclaimers) == 1, f"expected one disclaimer, got {[d.text for d in disclaimers]}"
    assert result.parts[-1] is disclaimers[0], "the ad must end on the fine print"
    assert "ibuprofene" in disclaimers[0].text, "the model's disclaimer replaced the canonical one"
    assert not any("Non responsabile" in p.text for p in result.parts), "model fine print survived replacement"
    assert any("Capellissimo" in p.text for p in result.parts if p.role != DISCLAIMER_ROLE)
    assert DISCLAIMER_ROLE in result.roles_used, "a disclaimer aired but roles_used omits it"


@pytest.mark.asyncio
async def test_write_ad_normalizes_the_role_the_model_returns(config, state):
    """The parse site must actually call _resolve_ad_role, not just define it.

    A roster-label role ("DEFAULT (Voce Uno)") reaching AdPart unchanged makes
    voices.get(part.role, default_voice) miss and skips the disclaimer rate gate.
    """
    from mammamiradio.hosts.ad_creative import DISCLAIMER_ROLE

    # A fine-print category, so the normalized disclaimer part survives to the
    # script rather than being dropped as copy this brand should not carry.
    brand = AdBrand(name="Bancone", tagline="T", category="banking")
    voices = {"hammer": AdVoice(name="Voce Uno", voice="it-IT-DiegoNeural", style="hard sell", role="hammer")}

    with patch(
        "mammamiradio.hosts.scriptwriter._generate_json_response",
        new_callable=AsyncMock,
        return_value={
            "parts": [
                {"type": "voice", "text": "Testo is here today.", "role": "HAMMER (Voce Uno)"},
                {"type": "voice", "text": "Terms apply. Results may vary.", "role": "DISCLAIMER_GOBLIN"},
            ],
            "summary": "Testo ad",
        },
    ):
        result = await write_ad(brand, voices, state, config, ad_format="classic_pitch")

    roles = [p.role for p in result.parts if p.type == "voice" and p.text]
    assert "hammer" in roles, f"roster label was not normalized onto the cast key: {roles}"
    assert DISCLAIMER_ROLE in roles, f"uppercase disclaimer role was not normalized: {roles}"
    assert not any("(" in r for r in roles), f"a roster label survived into a part: {roles}"


@pytest.mark.asyncio
@pytest.mark.parametrize("ad_format", list(ALL_FORMATS))
@pytest.mark.parametrize("category", ["banking", "tech"])
async def test_ad_prompt_never_asks_for_a_role_it_did_not_list(config, state, ad_format, category):
    """The SPEAKERS block, the role rule and the JSON example must agree.

    The prompt tells the model every role must come from SPEAKERS, so the roster
    and the example have to move together. They can be consistent in two ways and
    both are asserted here:

    * a fine-print brand lists DISCLAIMER_ROLE *and* asks for it, in every format,
      including the five that do not cast a goblin voice;
    * a no-fine-print brand does neither, including classic_pitch, which casts a
      goblin the prompt must then not offer.

    Listing the token without using it (or the reverse) is the self-inconsistency
    that put the roster and the example out of step before, so `requested <=
    listed` holds on both sides of the split.
    """
    import re

    from mammamiradio.hosts.ad_creative import _FORMAT_ROLES, DISCLAIMER_ROLE, brand_has_fine_print

    captured = {}

    async def _capture(prompt, **kwargs):
        captured["prompt"] = prompt
        return {"parts": [{"type": "voice", "text": "Copy.", "role": _FORMAT_ROLES[ad_format][0]}]}

    brand = AdBrand(name="Testo", tagline="T", category=category)
    fine_print = brand_has_fine_print(brand)
    assert fine_print == (category == "banking"), "fixture drifted from FINE_PRINT_CATEGORIES"
    voices = {
        role: AdVoice(name=f"V{i}", voice="it-IT-DiegoNeural", style="s", role=role)
        for i, role in enumerate(_FORMAT_ROLES[ad_format])
    }

    with patch("mammamiradio.hosts.scriptwriter._generate_json_response", new=_capture):
        await write_ad(brand, voices, state, config, ad_format=ad_format)

    prompt = captured["prompt"]
    listed = set(re.findall(r'^- "([a-z_]+)"', prompt, re.M))
    requested = set(re.findall(r'"role": "([a-z_]+)"', prompt))

    assert requested, f"{ad_format}/{category}: no roles in the JSON example"
    assert requested <= listed, (
        f"{ad_format}/{category}: example asks for {sorted(requested - listed)} "
        f"but SPEAKERS only lists {sorted(listed)}"
    )
    if fine_print:
        assert DISCLAIMER_ROLE in listed, f"{ad_format}: fine-print role missing from SPEAKERS"
        assert DISCLAIMER_ROLE in requested, f"{ad_format}: fine print not addressed to the rate-gated role"
    else:
        assert DISCLAIMER_ROLE not in listed, (
            f"{ad_format}: SPEAKERS offers the fine-print role to a brand that carries none"
        )
        assert DISCLAIMER_ROLE not in requested, (
            f"{ad_format}: the example still asks for fine print on a brand that carries none"
        )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("roles", "expected_format"),
    [
        (["hammer", DISCLAIMER_ROLE], AdFormat.CLASSIC_PITCH),
        (["hammer", "maniac", DISCLAIMER_ROLE], AdFormat.DUO_SCENE),
    ],
)
async def test_duo_demotion_counts_characters_not_the_fine_print(config, state, roles, expected_format):
    """A duo that is one announcer plus fine print is still a classic pitch."""
    brand = AdBrand(name="Testo", tagline="T", category="tech")
    voices = {r: AdVoice(name=f"V{i}", voice="it-IT-DiegoNeural", style="s", role=r) for i, r in enumerate(roles)}
    parts = [{"type": "voice", "text": f"Line for {r}.", "role": r} for r in roles]

    with patch(
        "mammamiradio.hosts.scriptwriter._generate_json_response",
        new_callable=AsyncMock,
        return_value={"parts": parts, "summary": "s"},
    ):
        result = await write_ad(brand, voices, state, config, ad_format="duo_scene")

    assert result.format == expected_format


@pytest.mark.asyncio
@pytest.mark.parametrize("category", ["tech", "pharma"])
async def test_a_script_labelled_all_fine_print_still_speaks_the_brand(config, state, category):
    """Guard against an ad whose brand copy is nothing but blur."""
    # Super Italian keeps the Italian copy below from being rejected by the
    # Normal Mode language guard, which would return a one-part fallback and
    # make this assertion pass without ever exercising the cap.
    config.super_italian_mode = True
    brand = AdBrand(name="Capellissimo", tagline="Circa.", category=category)
    voices = {"hammer": AdVoice(name="V", voice="it-IT-DiegoNeural", style="s", role="hammer")}

    with patch(
        "mammamiradio.hosts.scriptwriter._generate_json_response",
        new_callable=AsyncMock,
        return_value={
            "parts": [
                {"type": "voice", "text": "Capellissimo, i capelli dei sogni!", "role": "DISCLAIMER_GOBLIN"},
                {"type": "voice", "text": "Solo oggi, prezzo speciale.", "role": "Disclaimer Goblin (V)"},
                {"type": "voice", "text": "Capellissimo. Circa.", "role": "disclaimer_goblin"},
            ],
            "summary": "s",
        },
    ):
        result = await write_ad(brand, voices, state, config, ad_format="classic_pitch")

    assert not result.summary.startswith("Fallback"), (
        "the language guard replaced the script; this test would pass vacuously"
    )
    spoken = [p for p in result.parts if p.type == "voice" and p.text]
    compressed = [p for p in spoken if p.role == DISCLAIMER_ROLE]
    assert len(compressed) <= 1, f"{len(compressed)} parts would be time-compressed, expected at most 1"
    assert any(p.role != DISCLAIMER_ROLE for p in spoken), "nothing would air at normal speed"
    assert any("Capellissimo" in p.text for p in spoken if p.role != DISCLAIMER_ROLE), (
        "the brand name is only ever spoken as blur"
    )


def test_single_voice_disclaimer_is_demoted_but_a_real_tail_is_kept():
    from mammamiradio.hosts.ad_creative import AdPart
    from mammamiradio.hosts.scriptwriter import _cap_disclaimer_parts

    sole = [AdPart(type="voice", text="The whole ad.", role=DISCLAIMER_ROLE)]
    mixed = [
        AdPart(type="voice", text="Brand copy.", role="hammer"),
        AdPart(type="voice", text="Terms.", role=DISCLAIMER_ROLE),
    ]
    misplaced = [
        AdPart(type="voice", text="Terms.", role=DISCLAIMER_ROLE),
        AdPart(type="pause", duration=0.2),
        AdPart(type="voice", text="Brand copy.", role="hammer"),
        AdPart(type="sfx", sfx="sting"),
    ]

    assert _cap_disclaimer_parts(sole, "hammer")[0].role == "hammer"
    assert _cap_disclaimer_parts(mixed, "hammer")[-1].role == DISCLAIMER_ROLE
    reordered = _cap_disclaimer_parts(misplaced, "hammer")
    assert [part.text for part in reordered if part.type == "voice"] == ["Brand copy.", "Terms."]
    assert reordered[-1].type == "sfx", "a trailing non-voice outro should keep its position"


def test_resolve_ad_role_accepts_a_space_separated_label():
    """The model spaces the token as often as it underscores it."""
    from mammamiradio.hosts.scriptwriter import _resolve_ad_role

    voices = {"hammer": AdVoice(name="V", voice="v", style="s", role="hammer")}
    assert _resolve_ad_role("Disclaimer Goblin", voices) == DISCLAIMER_ROLE
    assert _resolve_ad_role("DISCLAIMER GOBLIN (V)", voices) == DISCLAIMER_ROLE


@pytest.mark.asyncio
@pytest.mark.parametrize("use_playback", [True, False])
async def test_transition_track_and_cues_share_the_selected_history(config, state, use_playback):
    heard = Track(title="Heard Song", artist="First Artist", duration_ms=1000, youtube_id="heard")
    queued = Track(title="Queued Song", artist="Second Artist", duration_ms=1000, youtube_id="queued")
    state.played_tracks.append(queued)
    selected = heard if use_playback else queued
    kwargs = {"playback_tracks": (heard,), "song_cues": [{"text": "stale cue"}]} if use_playback else {}
    copy = f"You just heard {selected.title} from {selected.artist}, amici."
    with (
        patch("mammamiradio.playlist.song_cues.get_cues", new_callable=AsyncMock, return_value=[]) as cues,
        patch.object(
            scriptwriter_module,
            "_generate_json_response_with_language_guard",
            new_callable=AsyncMock,
            return_value={"text": copy},
        ) as writer,
    ):
        _, text, ref = await write_transition(state, config, **kwargs)
    assert ref == selected.cache_key and text == copy
    assert cues.await_args.args[1] == selected.youtube_id
    prompt = writer.await_args.kwargs["prompt"]
    assert "Just finished playing: " + selected.display in prompt
    assert (queued if use_playback else heard).display not in prompt
    assert ("Name the song just heard" in prompt) is use_playback
    assert "stale cue" not in prompt
    assert list(state.played_tracks) == [queued]


@pytest.mark.asyncio
async def test_no_audible_music_gives_neutral_transition_even_with_queued_music(config, state):
    state.played_tracks.append(Track(title="Queued Song", artist="Second Artist", duration_ms=1000))
    with (
        patch("mammamiradio.playlist.song_cues.get_cues", new_callable=AsyncMock) as cues,
        patch.object(
            scriptwriter_module, "_generate_json_response_with_language_guard", new_callable=AsyncMock
        ) as writer,
    ):
        _, text, ref = await write_transition(state, config, playback_tracks=())
    assert ref is None and text == scriptwriter_module._transition_fallback_text(config, "banter")
    writer.assert_not_awaited()
    cues.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("surface", ["banter", "repair", "news", "ad"])
@pytest.mark.parametrize("has_audible_song", [True, False])
async def test_front_insert_music_context_excludes_render_ahead(config, state, surface, has_audible_song):
    heard = Track(title="Heard Song", artist="First Artist", duration_ms=1000, youtube_id="heard")
    queued = Track(title="Queued Song", artist="Second Artist", duration_ms=1000, youtube_id="queued")
    state.played_tracks.append(queued)
    kwargs = {"playback_tracks": (heard,) if has_audible_song else ()}
    with (
        patch("mammamiradio.playlist.song_cues.get_cues", new_callable=AsyncMock, return_value=[]) as cues,
        patch.object(
            scriptwriter_module,
            "_generate_json_response_with_language_guard",
            new_callable=AsyncMock,
            side_effect=RuntimeError("captured prompt"),
        ) as writer,
    ):
        if surface == "banter":
            await write_banter(state, config, **kwargs)
        elif surface == "repair":
            await repair_banter_without_listener_context(state, config, **kwargs)
        elif surface == "news":
            await write_news_flash(state, config, **kwargs)
        else:
            voices = {"hammer": AdVoice(name="V", voice="v", style="s", role="hammer")}
            brand = AdBrand(name="TestBrand", tagline="Classic", category="food")
            await write_ad(brand, voices, state, config, **kwargs)
    prompt = writer.await_args.kwargs["prompt"]
    assert (heard.display in prompt) is has_audible_song
    assert queued.title not in prompt
    if surface == "banter" and has_audible_song:
        assert cues.await_args.args[1] == heard.youtube_id
    else:
        cues.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("generated", "preserve"),
    [
        ("Silver Band lit up the room with that one.", False),
        ("That was Burning Down by Silver Band, amici.", False),
        ("That was Burn Notice by Silver Band, amici.", False),
        ("That was Burn by Green Hill. Silver Band is up next.", False),
        ("That was Burn by Silver Band Orchestra, amici.", False),
        ("You just heard Silver Band with Burn, amici.", True),
        ("That was Burn by Green Hill, amici.", False),
        ("You just heard Burn by Silver Band, amici.", True),
    ],
)
async def test_air_next_spoken_title_and_artist(config, state, generated, preserve):
    song = Track(title="Burn (feat. Green Hill)", artist="Silver Band", duration_ms=1000)
    with patch.object(
        scriptwriter_module,
        "_generate_json_response_with_language_guard",
        new_callable=AsyncMock,
        return_value={"text": generated},
    ) as provider:
        _, spoken, ref = await write_transition(state, config, playback_tracks=(song,))
    assert spoken == (generated if preserve else "That was “Burn” by Silver Band.")
    assert ref == song.cache_key
    provider.assert_awaited_once()


@pytest.mark.asyncio
async def test_normal_tail_can_still_react_without_a_literal_title(config, state):
    state.played_tracks.append(Track(title="Burn", artist="Silver Band", duration_ms=1000))
    generated = "That bassline just knocked my coffee off the desk, amici."
    with patch.object(
        scriptwriter_module,
        "_generate_json_response_with_language_guard",
        new_callable=AsyncMock,
        return_value={"text": generated},
    ):
        _, spoken, ref = await write_transition(state, config)
    assert spoken == generated and ref == state.played_tracks[-1].cache_key


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("language", "super_italian", "artist", "expected"),
    [
        ("en", False, "", "That was “Piano”."),
        ("it", True, "Lina", "Avete appena ascoltato «Piano» di Lina."),
        ("it", False, "Lina", "That was “Piano” by Lina."),
    ],
)
async def test_named_operator_fallback_without_a_writer(config, state, language, super_italian, artist, expected):
    config.station.language = language
    config.super_italian_mode = super_italian
    song = Track(title="Piano", artist=artist, duration_ms=1000)
    with patch.object(scriptwriter_module, "has_script_llm", return_value=False):
        _, spoken, ref = await write_transition(state, config, playback_tracks=(song,))
    assert spoken == expected and ref == song.cache_key


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("title", "artist", "generated", "keep"),
    [
        ("Piano", "", "That was “Piano”, amici.", True),
        ("Piano", "", "That was Piano, the news is next.", True),
        ("Piano", "", "That was Piano. Stay with us for the headlines.", True),
        ("Piano", "", "That was Piano, amici. Stay with us for the headlines.", True),
        ("Hello, Goodbye", "The Beatles", "That was Hello, Goodbye by The Beatles, amici.", True),
        ("Mr. Brightside", "The Killers", "That was Mr. Brightside by The Killers, amici.", True),
        ("Sunrise", "Tyler, the Creator", "That was Sunrise by Tyler, the Creator, amici.", True),
        ("First Light", "River Band", "And that was First Light by River Band!", True),
        ("First Light", "River Band", "And that was First Light by River Band. Giulia, is the studio ready?", True),
        ("Piano", "", "That was Piano Concerto, amici.", False),
        ("Piano", "", "That was “Piano, amici.”", False),
        ("...", "", "That was a mystery track, amici.", False),
        ("Piano", "", "That was Piano, by Mozart.", False),
        ("Piano", "", "That was Piano. The artist was Mozart.", False),
        ("Piano", "", "That was Piano, amici. The artist was Mozart.", False),
        ("Piano", "", "That was Piano, amici. Mozart wrote that one.", False),
        ("Sunrise", "Tyler", "That was Sunrise by Tyler, the Creator.", False),
        ("Piano!", "", "That was “Piano!” Stay tuned.", True),
        ("Piano!", "", 'That was "Piano!" Stay with us for the news.', True),
        ("Piano", "Lina", "That was “Piano” by Lina, amici.", True),
        ("Piano", "", "That was “Piano! Stay tuned", False),
        ("Piano", "", "That was “Piano!” by Mozart.", False),
        ("Piano", "Lina", "That was Piano by Lina, amici, Mozart actually sang that one.", False),
        ("Piano", "Lina", "That was Piano by Lina. Giulia, Mozart wrote it first.", False),
        ("Piano", "Lina", "That was Piano by Lina, amici, Mozart played it first.", False),
        ("Piano", "Lina", "Avete appena ascoltato Piano di Lina, amici, la cantava Mina.", False),
    ],
)
async def test_credit_keeps_only_the_matching_title_artist_and_handoff(config, state, title, artist, generated, keep):
    config.station.language = "en"
    config.super_italian_mode = False
    track = Track(title=title, artist=artist, duration_ms=1000)
    with patch.object(
        scriptwriter_module,
        "_generate_json_response_with_language_guard",
        new_callable=AsyncMock,
        return_value={"text": generated},
    ) as writer:
        _, spoken, ref = await write_transition(state, config, playback_tracks=(track,), song_cues=[])
    stock = f"That was “{title}”" + (f" by {artist}." if artist else ".")
    assert (spoken, ref) == (generated if keep else stock, track.cache_key)
    writer.assert_awaited_once()


@pytest.mark.asyncio
async def test_punctuated_credit_preserves_italian_handoff(config, state):
    config.station.language = "it"
    config.super_italian_mode = True
    track = Track(title="Ciao, amore", artist="Lina", duration_ms=1000)
    generated = "Avete appena ascoltato Ciao, amore di Lina, amici."
    with patch.object(
        scriptwriter_module,
        "_generate_json_response_with_language_guard",
        new_callable=AsyncMock,
        return_value={"text": generated},
    ):
        _, spoken, ref = await write_transition(state, config, playback_tracks=(track,), song_cues=[])
    assert (spoken, ref) == (generated, track.cache_key)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("source", "label", "expected"),
    [("local", "Piano", "That was “Piano”."), ("youtube", "Unknown – Piano", "That was Piano by Unknown, amici.")],
)
async def test_unknown_artist_is_a_placeholder_only_for_local_recordings(config, state, source, label, expected):
    config.station.language = "en"
    config.super_italian_mode = False
    track = Track(title="Piano", artist="Unknown", duration_ms=1000, source=source)
    with patch.object(
        scriptwriter_module,
        "_generate_json_response_with_language_guard",
        new_callable=AsyncMock,
        return_value={"text": "That was Piano by Unknown, amici."},
    ) as writer:
        _, spoken, ref = await write_transition(state, config, playback_tracks=(track,), song_cues=[])
    assert (spoken, ref) == (expected, track.cache_key)
    prompt = writer.await_args.kwargs["prompt"]
    assert f"Just finished playing: {label}\n" in prompt
    assert ("no artist is known" in prompt) == (source == "local")
