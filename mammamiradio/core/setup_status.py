"""First-run onboarding and setup status classification."""

from __future__ import annotations

import hashlib
import json
import platform
import shutil
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from mammamiradio.core.config import StationConfig
from mammamiradio.core.models import StationState
from mammamiradio.home.context_value import HomeContextValue, classify_home_context_entity_ids

RUN_MODES = [
    {
        "id": "ha_addon",
        "label": "Home Assistant Add-on",
        "description": "Best when you want the radio inside Home Assistant with ingress.",
        "surface": "/config/secrets.env plus Add-on Configuration",
    },
    {
        "id": "docker",
        "label": "Docker",
        "description": "Runs from docker compose with env vars and one local port.",
        "surface": ".env for docker compose",
    },
    {
        "id": "macos",
        "label": "Mac App",
        "description": "One-click macOS setup with the bundled app launcher and local dashboard.",
        "surface": "Mac app setup files",
    },
    {
        "id": "local",
        "label": "Local Dev",
        "description": "Direct Python run with editable config and full local control.",
        "surface": ".env and radio.toml",
    },
]


def detect_run_mode(config: StationConfig) -> dict:
    """Guess the current deployment path so onboarding can set context."""
    if config.is_addon:
        detected = "ha_addon"
    elif Path("/.dockerenv").exists():
        detected = "docker"
    elif platform.system() == "Darwin":
        detected = "macos"
    else:
        detected = "local"

    modes: list[dict[str, Any]] = []
    for mode in RUN_MODES:
        entry: dict[str, Any] = dict(mode)
        entry["detected"] = mode["id"] == detected
        modes.append(entry)

    return {
        "detected": detected,
        "modes": modes,
    }


def _playlist_is_demo(state: StationState) -> bool:
    """Retain the Demo Radio host-tier classifier without licensing music."""
    if not state.playlist:
        return True
    return all(track.spotify_id.startswith("demo") for track in state.playlist[:5])


def home_context_value(state: StationState) -> HomeContextValue:
    """Classify prompt-safe context by radio value, preserving legacy fallback."""
    scored_ids = [row.get("entity_id") for row in state.ha_scored_entities if isinstance(row, dict)]
    scored_value = classify_home_context_entity_ids(scored_ids)
    if scored_value != "empty":
        return scored_value
    # Older/injected state may carry only the already-sanitized summary and
    # count, without entity ids. Preserve that compatibility instead of
    # guessing that an unidentified prompt slice is merely daylight.
    if (state.ha_context or "").strip() or (state.ha_context_last_updated and state.ha_context_entity_count > 0):
        return "useful"
    return "empty"


def has_safe_home_context(state: StationState) -> bool:
    """Return True when prompt-safe context has meaningful radio value."""
    return home_context_value(state) == "useful"


HomeContextReadiness = Literal["disabled", "access_missing", "collecting", "empty", "prompt_ready"]


@dataclass(frozen=True)
class HomeContextAvailability:
    """User-facing HA context availability for setup and capability surfaces."""

    readiness: HomeContextReadiness
    homeassistant_access: bool
    home_context_ready: bool


def home_context_availability(config: StationConfig, state: StationState) -> HomeContextAvailability:
    """Project Home Assistant context into typed setup-ready states."""
    has_access = bool(config.homeassistant.enabled and config.ha_token)
    context_value = home_context_value(state)
    home_ready = context_value == "useful"
    readiness: HomeContextReadiness
    if not config.homeassistant.enabled:
        readiness = "disabled"
    elif not has_access:
        readiness = "access_missing"
    elif not config.homeassistant.context_enabled:
        readiness = "disabled"
    elif home_ready:
        readiness = "prompt_ready"
    elif context_value == "ambient_only" or state.ha_context_last_updated:
        readiness = "empty"
    else:
        readiness = "collecting"
    return HomeContextAvailability(
        readiness=readiness,
        homeassistant_access=has_access,
        home_context_ready=readiness == "prompt_ready",
    )


def _writer_retrying(health: dict) -> bool:
    return any(
        entry.get("degraded") and entry.get("key_status") != "rejected"
        for entry in (health.get("anthropic", {}), health.get("openai", {}))
    )


def _llm_key_status(config: StationConfig, provider_health: dict | None = None) -> str:
    has_anthropic = bool(config.anthropic_api_key)
    has_openai = bool(config.openai_api_key)
    if not (has_anthropic or has_openai):
        return "missing"
    if not provider_health:
        return "ready"
    statuses = [
        provider_health.get("anthropic", {}).get("key_status") if has_anthropic else None,
        provider_health.get("openai", {}).get("key_status") if has_openai else None,
    ]
    if any(
        configured
        and provider_health.get(provider, {}).get("key_status") == "valid"
        and not provider_health.get(provider, {}).get("degraded")
        for provider, configured in (("anthropic", has_anthropic), ("openai", has_openai))
    ):
        return "ready"
    configured_statuses = [status for status in statuses if status is not None]
    if configured_statuses and all(status == "rejected" for status in configured_statuses):
        return "rejected"
    if _writer_retrying(provider_health):
        return "degraded"
    if "unverified" in statuses and provider_health.get("probe_in_flight"):
        return "checking"
    return "degraded"


# The order setup asks for speech keys. ElevenLabs voices the shipped cast; the
# others matter only when a voice in the cast is routed to them.
_SPEECH_KEY_STEPS: tuple[tuple[str, str], ...] = (
    ("elevenlabs", "ELEVENLABS_API_KEY"),
    ("azure", "AZURE_SPEECH_KEY plus AZURE_SPEECH_REGION"),
    ("openai", "OPENAI_API_KEY"),
)


def cast_cloud_speech_engines(config: StationConfig) -> list[str]:
    """Return the cloud speech engines the on-air cast uses, sorted.

    Counts the hosts, the airtime-approved ad voices and the station ident.
    Staged ad candidates never air, so their engines do not count.
    """
    engines = {(host.engine or "edge").strip().lower() for host in config.hosts}
    engines.update((voice.engine or "edge").strip().lower() for voice in config.ads.voices if voice.airtime_approved)
    if config.sonic_brand.sweeper_voice:
        engines.add((config.sonic_brand.sweeper_engine or "edge").strip().lower())
    return sorted(engine for engine in engines if engine != "edge")


def cloud_speech_engine_ready(config: StationConfig, engine: str) -> bool:
    """Whether ``engine`` can render: its credentials, plus a pinned model for OpenAI.

    Without a registry-pinned OpenAI speech model, OpenAI voices use their Edge
    doubles even when the key is present.
    """
    if engine == "openai":
        return bool(config.openai_api_key and config.models.tts_model("openai"))
    if engine == "azure":
        return bool(config.azure_speech_key and config.azure_speech_region)
    if engine == "elevenlabs":
        return bool(config.elevenlabs_api_key)
    return False


def _speech_key_next_action(config: StationConfig, speech_engines: list[str]) -> str:
    """Name the keys this cast can use, ElevenLabs first."""
    steps = [
        hint
        for engine, hint in _SPEECH_KEY_STEPS
        if engine in speech_engines and (engine != "openai" or config.models.tts_model("openai"))
    ]
    if not steps:
        return "This cast uses only the free voices, so no voice key is needed."
    if len(steps) == 1:
        return f"Add {steps[0]} for the premium voices."
    return f"Add {steps[0]} for the premium voices, then {' and '.join(steps[1:])} for the rest of the cast."


def _stream_status(config: StationConfig, state: StationState, golden_path: dict | None = None) -> str:
    # Setup is configuration truth, not a projection of transient playback.
    # The golden-path source probe is authoritative when available; runtime
    # pause/queue/selection state is surfaced separately by /status.
    if golden_path is not None:
        source_readiness = golden_path.get("source_readiness")
        if isinstance(source_readiness, dict) and source_readiness:
            if source_readiness.get("programming_ready") is True:
                return "ready"
            if (
                source_readiness.get("continuity_available") is True
                or source_readiness.get("recovery_cover_available") is True
                or source_readiness.get("recovery_on_air") is True
            ):
                # Backup audio keeps First Listen usable, but it must remain an
                # amber follow-up rather than pretending primary music is ready.
                return "degraded"
        return "blocked" if golden_path.get("blocking") else "ready"
    from mammamiradio.playlist.downloader import external_media_enabled

    if state.playlist_source is not None or state.playlist:
        return "ready"
    return "checking" if external_media_enabled(config.allow_ytdlp) else "blocked"


def first_listen_continuity_available(
    config: StationConfig,
    state: StationState,
    golden_path: dict | None = None,
) -> bool:
    """Project the source evidence that lets a completed first listen continue."""
    stream_status = _stream_status(config, state, golden_path)
    source_readiness = dict(golden_path.get("source_readiness") or {}) if isinstance(golden_path, dict) else {}
    if not source_readiness:
        # Older callers only expose the legacy stream projection. Once source
        # rows exist, continuity must come from explicit primary or recovery
        # evidence instead of a generic non-blocking flag.
        return stream_status == "ready"
    return bool(
        source_readiness.get("programming_ready", False)
        or source_readiness.get("recovery_cover_available", False)
        or source_readiness.get("recovery_on_air", False)
    )


def _legacy_home_context_status(has_llm: bool, availability: HomeContextAvailability) -> str:
    if not has_llm:
        return "waiting_ai"
    return {
        "disabled": "not_configured",
        "access_missing": "blocked",
        "collecting": "checking",
        "empty": "empty",
        "prompt_ready": "ready",
    }[availability.readiness]


def _setup_status_shape(status: str) -> dict[str, str]:
    if status == "ready":
        return {"tone": "ok", "shape": "ok", "display_status": "Ready"}
    if status == "degraded":
        return {"tone": "warn", "shape": "warn", "display_status": "Backup audio available"}
    if status == "not_configured":
        return {"tone": "info", "shape": "info", "display_status": "Optional"}
    if status in {"blocked", "rejected"}:
        return {"tone": "error", "shape": "error", "display_status": "Needs setup"}
    display = {
        "missing": "Missing",
        "waiting_ai": "Waiting for AI",
        "checking": "Checking",
        "empty": "No safe context yet",
    }.get(status, status.replace("_", " ").title())
    return {"tone": "warn", "shape": "warn", "display_status": display}


def _build_setup_strip(stages: list[dict[str, Any]]) -> dict[str, Any]:
    items: list[dict[str, Any]] = []
    for stage in stages:
        status = str(stage.get("status") or "checking")
        shape = _setup_status_shape(status)
        items.append(
            {
                "id": stage.get("id") or stage.get("label", "setup").lower().replace(" ", "_"),
                "label": stage.get("label") or "Setup",
                "status": status,
                **shape,
            }
        )
    primary_action = {"kind": "open_listener", "label": "Open listener", "target": "listen"}
    # Display remains in the canonical stage order, while fresh-install stages
    # can explicitly keep recovery repair behind the first-audio and privacy
    # milestones. Legacy stages omit this field and retain their input order.
    action_stages = sorted(
        enumerate(stages),
        key=lambda indexed: (int(indexed[1].get("primary_priority", indexed[0])), indexed[0]),
    )
    for _index, stage in action_stages:
        status = str(stage.get("status") or "checking")
        action = str(stage.get("action") or "")
        if action == "review_home_context":
            primary_action = {"kind": "review_home_context", "label": "Review home context", "target": "setup"}
            break
        if action == "keep_home_private":
            primary_action = {"kind": "keep_home_private", "label": "Keep Home private", "target": "setup"}
            break
        if status in {"ready", "not_configured"}:
            continue
        primary_action = {
            "repair_music_source": {
                "kind": "repair_music_source",
                "label": "Repair music source",
                "target": "setup",
                "focus": "source",
            },
            "add_ai_key": {"kind": "add_ai_key", "label": "Add AI key", "target": "setup"},
            "check_ai_connection": {"kind": "check_ai_connection", "label": "Check AI connection", "target": "setup"},
            "replace_ai_key": {"kind": "replace_ai_key", "label": "Replace AI key", "target": "setup"},
            "find_speaker": {"kind": "find_speaker", "label": "Find speaker", "target": "setup"},
            "play_here": {"kind": "play_here", "label": "Play here", "target": "setup"},
            "verify_audio": {"kind": "verify_audio", "label": "Did you hear it?", "target": "setup"},
        }.get(action, {"kind": "review_setup", "label": "Review setup", "target": "setup"})
        break
    attention_required = primary_action["kind"] != "open_listener"
    return {
        "items": items,
        "attention_required": attention_required,
        "primary_action": primary_action,
    }


def _home_context_copy(config: StationConfig, home_status: str) -> tuple[str, str]:
    if home_status == "ready":
        return (
            "Home context is available.",
            "Filtered Home Assistant context can be inspected and muted from the admin panel.",
        )
    if home_status == "not_configured":
        return (
            "Home Assistant isn't connected.",
            "Optional — connect Home Assistant if you want the hosts to notice your house.",
        )
    if home_status == "blocked":
        detail = (
            "Check the add-on configuration so the station can reach Home Assistant."
            if config.is_addon
            else "Set HA_TOKEN and HA_URL, then recheck Home Assistant context."
        )
        return ("Home Assistant needs access.", detail)
    if home_status == "empty":
        return (
            "Home Assistant is connected, but no prompt-safe context is available.",
            "Review the Home context preview, muted entities, and prompt-safe devices.",
        )
    if home_status == "checking":
        return (
            "Home context is still collecting.",
            "The next Home Assistant refresh will decide whether anything prompt-safe is available.",
        )
    if home_status == "waiting_ai":
        return (
            "Home context waits for AI hosts.",
            "Add an Anthropic or OpenAI key before the hosts can use Home Assistant context.",
        )
    return (
        "Review Home Assistant context.",
        "Check Home Assistant access and the context preview.",
    )


def _homeassistant_essential_status(
    config: StationConfig,
    guided_home_context: dict,
) -> tuple[str, str, str]:
    """Project guided HA context state into the legacy essentials row."""
    readiness = guided_home_context.get("readiness")
    status = guided_home_context.get("status")
    if guided_home_context.get("home_context_ready"):
        return (
            "configured",
            "Home Assistant context is available for references in banter.",
            "Review the Home context preview when you want to mute or inspect entities.",
        )
    if readiness == "disabled":
        summary = (
            "Home Assistant context is off."
            if guided_home_context.get("homeassistant_access")
            else "Home Assistant integration is off."
        )
        next_action = (
            "Nothing required. Enable Home Assistant context only if you want live home-aware banter."
            if config.is_addon
            else "Enable Home Assistant in radio.toml and provide HA_TOKEN if you want live home context."
        )
        return ("skipped", summary, next_action)
    if readiness == "access_missing":
        return (
            "missing",
            "Home Assistant is enabled, but no token is available.",
            "Check the add-on configuration so the station can reach Home Assistant."
            if config.is_addon
            else "Set HA_TOKEN and HA_URL, then recheck Home Assistant context.",
        )
    if readiness == "empty":
        return (
            "warn",
            "Home Assistant is connected, but no prompt-safe context is available yet.",
            "Review the Home context preview, muted entities, and prompt-safe devices.",
        )
    if status == "waiting_ai":
        return (
            "warn",
            "Home Assistant access is configured; AI hosts are needed before context can be used.",
            "Add an Anthropic or OpenAI key before the hosts can use Home Assistant context.",
        )
    return (
        "warn",
        "Home Assistant access is configured; context is still being collected.",
        "Wait for the next Home Assistant refresh or review the context preview.",
    )


def first_listen_onboarding_active(
    install_origin: str,
    *,
    audio_complete: bool,
    privacy_complete: bool,
    ha_access_available: bool = True,
    continuity_available: bool = True,
) -> bool:
    """Return whether the operator still needs the transport-neutral First Listen sequence."""
    # Retain the argument for callers on the existing internal interface. The
    # add-on stream is now the default proof path, so Home Assistant access no
    # longer decides whether onboarding can be completed.
    del ha_access_available
    if install_origin == "existing":
        return False
    # Only a proven pre-feature install gets the compatibility bypass. Treat
    # malformed or future origin values like ``unknown`` so privacy and audible
    # proof cannot fail open when origin evidence drifts.
    # A fresh run is complete only after the operator has heard the opening,
    # made the privacy choice, and the station has either primary music or a
    # usable recovery cover to continue with. The default keeps the helper's
    # legacy callers fail-closed while live projections pass explicit source
    # evidence.
    return not (audio_complete and privacy_complete and continuity_available)


def build_guided_setup(
    config: StationConfig,
    state: StationState,
    *,
    golden_path: dict | None = None,
    provider_health: dict | None = None,
    first_listen_receipt: object | None = None,
    install_origin: str = "existing",
    context_choice_explicit: bool = True,
) -> dict:
    """Canonical setup projection shared by admin and capability APIs."""
    has_llm = bool(config.anthropic_api_key or config.openai_api_key)
    home_availability = home_context_availability(config, state)
    has_ha_access = home_availability.homeassistant_access
    home_ready = home_availability.home_context_ready
    stream_status = _stream_status(config, state, golden_path)
    ai_status = _llm_key_status(config, provider_health)
    ai_retrying = ai_status == "degraded" and _writer_retrying(provider_health or {})
    home_status = _legacy_home_context_status(has_llm, home_availability)

    source_readiness = dict(golden_path.get("source_readiness") or {}) if isinstance(golden_path, dict) else {}
    continuity_available = first_listen_continuity_available(config, state, golden_path)

    stream = {
        "id": "stream",
        "status": stream_status,
        "label": "Stream",
        "headline": (
            "Demo Radio is ready to hear."
            if stream_status == "ready"
            else "Backup audio is keeping the station playing."
            if stream_status == "degraded"
            else "Music needs attention."
        ),
        "detail": (
            "Open the listener and hear the station before adding keys."
            if stream_status == "ready"
            else "Primary music still needs attention. Repair it from First Listen when you are ready."
            if stream_status == "degraded"
            else "Start the station or add a music source before continuing."
        ),
        "action": "open_listener" if stream_status == "ready" else "repair_music_source",
    }
    ai_hosts = {
        "id": "ai_hosts",
        "status": ai_status,
        "label": "AI hosts",
        "headline": {
            "ready": "AI hosts are ready.",
            "missing": "Add one AI host key.",
            "checking": "Checking the AI connection.",
            "rejected": "The AI key needs replacing.",
            "degraded": "AI hosts are taking a break." if ai_retrying else "The AI connection needs a check.",
        }[ai_status],
        "detail": (
            "Anthropic or OpenAI can generate live host breaks."
            if ai_status == "ready"
            else "Add an Anthropic or OpenAI key when you want new conversations."
            if ai_status == "missing"
            else "The station is checking your saved key. You can keep listening."
            if ai_status == "checking"
            else "Open Settings and replace the key. Included host clips keep the show going."
            if ai_status == "rejected"
            else "Included host clips keep the show going while AI hosts reconnect. Check Settings if this continues."
            if ai_retrying
            else "Open Settings and check the AI connection again. Included host clips keep the show going."
        ),
        "action": {
            "ready": "review",
            "missing": "add_ai_key",
            "checking": "review",
            "rejected": "replace_ai_key",
            "degraded": "review" if ai_retrying else "check_ai_connection",
        }[ai_status],
    }
    home_headline, home_detail = _home_context_copy(config, home_status)
    home_context = {
        "id": "home_context",
        "status": home_status,
        "readiness": home_availability.readiness,
        "label": "Home context",
        "headline": home_headline,
        "detail": home_detail,
        "action": (
            "review_home_context"
            if home_status in {"ready", "empty"}
            else "none"
            if home_status == "not_configured"
            else "wait"
        ),
        "homeassistant_access": has_ha_access,
        "home_context_ready": home_ready,
    }

    audio_complete = bool(getattr(first_listen_receipt, "audio_complete", False))
    privacy_complete = bool(getattr(first_listen_receipt, "privacy_complete", False))
    accepted_attempt_id = str(getattr(first_listen_receipt, "accepted_attempt_id", "") or "")
    selected_entity_id = str(getattr(first_listen_receipt, "selected_entity_id", "") or "")
    fresh_install = install_origin == "fresh"
    source_map = source_readiness.get("sources") if isinstance(source_readiness.get("sources"), dict) else {}
    source_rows = []
    for kind, fallback_label in (
        ("charts", "Live charts"),
        ("jamendo", "Jamendo"),
        ("local", "Local music"),
        ("demo", "Bundled demo music"),
        ("recovery", "Recovery cover"),
    ):
        source = source_map.get(kind) if isinstance(source_map, dict) else None
        source = source if isinstance(source, dict) else {}
        source_rows.append(
            {
                "kind": kind,
                "label": str(source.get("label") or fallback_label),
                "status": str(source.get("status") or "not_configured"),
                "detail": str(source.get("detail") or "Readiness has not been checked yet."),
                "configured": bool(source.get("configured", False)),
                "attempted": bool(source.get("attempted", False)),
                "candidates": int(source.get("candidates", 0) or 0),
                "playable": int(source.get("playable", 0) or 0),
                "on_air": bool(source.get("on_air", False)),
                "failure": str(source.get("failure") or ""),
            }
        )
    source_readiness = {
        **source_readiness,
        "rows": source_rows,
        "healthy": bool(source_readiness.get("programming_ready", False)),
        "continuity_available": continuity_available,
        # Recovery transport truth comes only from on-air source evidence.
        # Human confirmation proves one listening path, not that the
        # recovery ladder is currently carrying audio.
        "transport_audible": bool(source_readiness.get("recovery_on_air", False)),
    }
    onboarding_active = first_listen_onboarding_active(
        install_origin,
        audio_complete=audio_complete,
        privacy_complete=privacy_complete,
        ha_access_available=has_ha_access,
        continuity_available=continuity_available,
    )
    first_listen = {
        "install_origin": install_origin,
        "fresh_install": fresh_install,
        "audio_complete": audio_complete,
        "privacy_complete": privacy_complete,
        "continuity_available": continuity_available,
        "setup_reviewed": privacy_complete,
        "accepted_attempt_id": accepted_attempt_id,
        "selected_entity_id": selected_entity_id,
        "accepted_at": getattr(first_listen_receipt, "accepted_at", None),
        "heard_at": getattr(first_listen_receipt, "heard_at", None),
        "privacy_reviewed_at": getattr(first_listen_receipt, "privacy_reviewed_at", None),
        "show_ai": bool(not onboarding_active or (audio_complete and privacy_complete and continuity_available)),
    }
    speaker = {
        "status": "verified"
        if audio_complete
        else "accepted"
        if accepted_attempt_id and selected_entity_id
        else "ready",
        "label": "Listening device",
        "selected_entity_id": selected_entity_id,
        "media_source_uri": "/stream",
        "homeassistant_access": has_ha_access,
    }
    verification = {
        "status": "heard" if audio_complete else "not_started",
        "attempt_id": accepted_attempt_id,
        "heard": audio_complete,
        "milestone": "First listen achieved" if audio_complete else "Did you hear it?",
    }
    privacy = {
        "status": "reviewed"
        if privacy_complete
        else "ready"
        if audio_complete or not onboarding_active
        else "after_first_listen",
        "enabled": bool(config.homeassistant.context_enabled),
        "reviewed": privacy_complete,
        "preview_required": bool(has_ha_access and not privacy_complete),
        "homeassistant_access": has_ha_access,
        "choice_explicit": context_choice_explicit,
        "copy": (
            "Home Assistant details are unavailable here. Keep Home private to continue; "
            "the station does not need them."
            if not has_ha_access
            else "Enabled locally; no Home context reaches an AI provider unless one is configured."
            if config.homeassistant.context_enabled
            else "Off until you review a fresh filtered preview and choose Enable."
        ),
    }

    if onboarding_active:
        source_stage = {
            "id": "source_readiness",
            "label": "Music sources",
            "status": (
                "ready"
                if source_readiness["healthy"]
                else "degraded"
                if source_readiness["continuity_available"]
                else "blocked"
            ),
            "action": "review" if source_readiness["healthy"] else "repair_music_source",
            "primary_priority": 40,
        }
        speaker_stage = {
            "id": "speaker",
            "label": "Listen",
            # An incomplete legacy HA attempt is diagnostic state, not proof
            # that this transport-neutral step was completed.
            "status": "ready" if audio_complete else "checking",
            "action": "play_here",
            "primary_priority": 10,
        }
        verification_stage = {
            "id": "verification",
            "label": "First listen",
            "status": "ready" if audio_complete else "checking",
            "action": "verify_audio",
            "primary_priority": 20,
        }
        privacy_stage = {
            "id": "privacy",
            "label": "Privacy",
            "status": "ready" if privacy_complete else "checking",
            "action": ("" if privacy_complete else "review_home_context" if has_ha_access else "keep_home_private"),
            "primary_priority": 30,
        }
        strip = _build_setup_strip([source_stage, speaker_stage, verification_stage, privacy_stage])
    else:
        strip = _build_setup_strip([stream, ai_hosts, home_context])
    return {
        "strip": strip,
        "stream": {key: value for key, value in stream.items() if key != "id"},
        "ai_hosts": {key: value for key, value in ai_hosts.items() if key != "id"},
        "home_context": {key: value for key, value in home_context.items() if key != "id"},
        "first_listen": first_listen,
        "source_readiness": source_readiness,
        "speaker": speaker,
        "verification": verification,
        "privacy": privacy,
    }


def classify_station_mode(
    config: StationConfig,
    state: StationState,
    *,
    demo_playlist: bool | None = None,
) -> dict:
    """Collapse many setup details into one operator-friendly runtime mode."""
    if demo_playlist is None:
        demo_playlist = _playlist_is_demo(state)
    has_llm = bool(config.anthropic_api_key or config.openai_api_key)
    has_ha_context = home_context_availability(config, state).readiness == "prompt_ready"

    if has_llm and has_ha_context:
        return {
            "id": "connected_home",
            "label": "Connected Home Radio",
            "summary": "Full AI radio with home-aware banter.",
            "detail": "The station references your home state in banter and ads.",
        }

    if has_llm:
        return {
            "id": "full_ai",
            "label": "Full AI Radio",
            "summary": "Live AI-generated banter and ads.",
            "detail": "Review Home Assistant context to unlock home-aware content.",
        }

    return {
        "id": "demo",
        "label": "Demo Radio",
        "summary": "Demo mode uses stock host copy and its available base music.",
        "detail": "Add an Anthropic or OpenAI API key to unlock AI-generated banter.",
    }


def addon_options_snippet(config: StationConfig) -> str:
    """Return a copy-friendly provider secret block for the Home Assistant add-on."""
    values = {
        "ANTHROPIC_API_KEY": "*** configured ***" if config.anthropic_api_key else "<optional>",
        "OPENAI_API_KEY": "*** configured ***" if config.openai_api_key else "<optional>",
        "AZURE_SPEECH_KEY": "*** configured ***" if config.azure_speech_key else "<optional>",
        "AZURE_SPEECH_REGION": "*** configured ***" if config.azure_speech_region else "<optional>",
        "ELEVENLABS_API_KEY": "*** configured ***" if config.elevenlabs_api_key else "<optional>",
    }
    lines = [
        "# /config/secrets.env",
        "# Plaintext add-on config file, not Home Assistant /config/secrets.yaml.",
    ]
    lines.extend(f"{key}={value}" for key, value in values.items())
    return "\n".join(lines)


def identity_status(config: StationConfig) -> dict:
    """Return the operator-facing station identity projection."""
    identity = getattr(config, "identity", None)
    station_name = config.display_station_name
    generated = getattr(identity, "generated", {}) or {}
    return {
        "station_name": station_name,
        "source": getattr(identity, "source", "unknown") if identity is not None else "unknown",
        "custom_copy_preserved": bool(getattr(identity, "custom_copy_preserved", False)),
        "preview": {
            "heard_on_air": generated.get("spoken_ident") or station_name,
            "seen_by_listeners": generated.get("listener_title") or station_name,
            "seen_in_home_assistant": generated.get("home_assistant_name") or station_name,
        },
        "stable_ids": {
            "addon_slug": "mammamiradio",
            "integration_domain": "mammamiradio",
            "media_player": "media_player.mammamiradio",
            "media_source": "media-source://mammamiradio/live",
            "segment_sensor": "sensor.mammamiradio_segment_type",
            "listeners_sensor": "sensor.mammamiradio_listeners",
            "on_air_binary_sensor": "binary_sensor.mammamiradio_on_air",
        },
    }


def build_setup_status(
    config: StationConfig,
    state: StationState,
    *,
    golden_path: dict | None = None,
    provider_health: dict | None = None,
    first_listen_receipt: object | None = None,
    install_origin: str = "existing",
    context_choice_explicit: bool = True,
) -> dict:
    """Produce the full onboarding payload used by the dashboard gate."""
    mode = detect_run_mode(config)
    ffmpeg_bin = shutil.which("ffmpeg")
    ytdlp_bin = shutil.which("yt-dlp")
    from mammamiradio.playlist.downloader import external_media_enabled

    external_media_requested = bool(config.allow_ytdlp)
    external_media_effective = False if config.is_addon else external_media_enabled(config.allow_ytdlp)
    demo_playlist = _playlist_is_demo(state)
    station_mode = classify_station_mode(config, state, demo_playlist=demo_playlist)
    identity = identity_status(config)
    has_llm = bool(config.anthropic_api_key or config.openai_api_key)
    speech_engines = cast_cloud_speech_engines(config)
    has_cloud_tts = any(cloud_speech_engine_ready(config, engine) for engine in speech_engines)
    guided_setup = build_guided_setup(
        config,
        state,
        golden_path=golden_path,
        provider_health=provider_health,
        first_listen_receipt=first_listen_receipt,
        install_origin=install_origin,
        context_choice_explicit=context_choice_explicit,
    )
    stream_ready = guided_setup["stream"]["status"] == "ready"
    ha_status, ha_summary, ha_next_action = _homeassistant_essential_status(config, guided_setup["home_context"])

    mode_by_id = {entry["id"]: entry for entry in mode["modes"]}
    detected_mode = mode_by_id.get(mode["detected"], {})

    ffmpeg_install_command = {
        "ha_addon": "Bundled in the add-on image (no action required).",
        "docker": "Bundled in the Docker image (rebuild container if missing).",
        "macos": "brew install ffmpeg",
        "local": "Install ffmpeg with your package manager and verify `ffmpeg -version`.",
    }

    essentials = [
        {
            "key": "llm_keys",
            "label": "AI Script Key",
            "required": False,
            "required_label": "Optional for AI banter and ads",
            "status": "configured" if has_llm else "missing",
            "summary": (
                "At least one AI key is configured. Banter and ads can be generated live."
                if has_llm
                else "No AI key found. The station still runs, but banter and ads use fallback copy."
            ),
            "next_action": "Add ANTHROPIC_API_KEY or OPENAI_API_KEY for full AI banter and ad generation.",
            "skip_outcome": "If you skip this, the station still runs with simpler stock lines.",
            "where": {
                "ha_addon": "/config/secrets.env in the add-on config folder",
                "docker": ".env used by docker compose",
                "macos": "the generated .env file behind the Mac launcher",
                "local": ".env in the project root",
            },
            "accepted_keys": ["ANTHROPIC_API_KEY", "OPENAI_API_KEY"],
            "configured_keys": [
                key
                for key, configured in [
                    ("ANTHROPIC_API_KEY", bool(config.anthropic_api_key)),
                    ("OPENAI_API_KEY", bool(config.openai_api_key)),
                ]
                if configured
            ],
        },
        {
            "key": "tts_keys",
            "label": "Voice Provider Keys",
            "required": False,
            "required_label": "Optional for premium voices",
            "status": "configured" if has_cloud_tts else "missing",
            "summary": (
                "Premium voices are connected. Any voice without its key uses a free voice."
                if has_cloud_tts
                else "No premium voice key for this cast yet. The station runs on the free voices until you add one."
            ),
            "next_action": _speech_key_next_action(config, speech_engines),
            "skip_outcome": "If you skip this, configured cloud voices fall back to Edge voices.",
            "where": {
                "ha_addon": "/config/secrets.env in the add-on config folder",
                "docker": ".env used by docker compose",
                "macos": "the generated .env file behind the Mac launcher",
                "local": ".env in the project root",
            },
            "accepted_keys": ["ELEVENLABS_API_KEY", "AZURE_SPEECH_KEY", "AZURE_SPEECH_REGION", "OPENAI_API_KEY"],
            "configured_keys": [
                key
                for key, configured in [
                    ("ELEVENLABS_API_KEY", bool(config.elevenlabs_api_key)),
                    ("AZURE_SPEECH_KEY", bool(config.azure_speech_key)),
                    ("AZURE_SPEECH_REGION", bool(config.azure_speech_region)),
                    ("OPENAI_API_KEY", bool(config.openai_api_key)),
                ]
                if configured
            ],
        },
        {
            "key": "homeassistant",
            "label": "Home Assistant",
            "required": False,
            "required_label": "Optional ambient context",
            "status": ha_status,
            "summary": ha_summary,
            "next_action": ha_next_action,
            "skip_outcome": "If you skip this, the hosts just stop referencing your home state.",
            "where": {
                "ha_addon": "Automatic via Supervisor",
                "docker": ".env plus [homeassistant] in radio.toml",
                "macos": ".env plus [homeassistant] in radio.toml",
                "local": ".env plus [homeassistant] in radio.toml",
            },
        },
    ]

    preflight_checks = [
        {
            "key": "ffmpeg",
            "label": "ffmpeg",
            "status": "ok" if ffmpeg_bin else "fail",
            "detail": (
                "ffmpeg is available for normalization, ads, and format conversion."
                if ffmpeg_bin
                else "ffmpeg is missing from PATH, so audio rendering will fail."
            ),
            "where": ffmpeg_bin or "not found in PATH",
            "repair": ffmpeg_install_command.get(mode["detected"], "Install ffmpeg and restart the station."),
        },
        {
            "key": "ytdlp",
            "label": "External media",
            "status": "warn"
            if external_media_requested and not external_media_effective and not config.is_addon
            else "ok",
            "detail": (
                "External extraction is intentionally unavailable in this Home Assistant add-on; "
                "starter and local music remain available."
                if config.is_addon
                else "The standalone external-media resolver is installed and explicitly enabled."
                if external_media_effective
                else "External extraction is off; starter and local music remain available."
                if not external_media_requested
                else "External extraction was requested, but the standalone external-media extra is unavailable."
            ),
            "where": "not included in add-on image" if config.is_addon else ytdlp_bin or "optional extra not active",
            "repair": (
                "No action required. Use starter or operator-local music."
                if config.is_addon or not external_media_requested
                else "Install mammamiradio[external-media], then restart this standalone process."
            ),
        },
        {
            "key": "playlist_loaded",
            "label": "Current loaded tracks",
            "status": "ok" if state.playlist else "warn",
            "detail": (
                "No verified base music is currently loaded."
                if not state.playlist
                else "The station currently uses "
                + (
                    state.playlist_source.label
                    if state.playlist_source and state.playlist_source.label
                    else state.playlist_source.kind
                    if state.playlist_source
                    else "charts"
                )
                + "."
            ),
        },
    ]

    onboarding_steps = [
        {
            "id": "identity",
            "title": "Name Your Station",
            "status": "done",
            "detail": f"{identity['station_name']} is the name people see and hear.",
        },
        {
            "id": "mode",
            "title": "Choose Run Mode",
            "status": "done",
            "detail": f"Detected mode: {detected_mode.get('label', mode['detected'])}.",
        },
        {
            "id": "llm",
            "title": "Add AI Key (Optional)",
            "status": "done" if has_llm else "todo",
            "detail": (
                "AI key detected."
                if has_llm
                else "Set ANTHROPIC_API_KEY or OPENAI_API_KEY in your credentials file for generated banter and ads."
            ),
        },
        {
            "id": "preflight",
            "title": "Pass Preflight Checks",
            "status": "todo" if any(item["status"] == "fail" for item in preflight_checks) else "done",
            "detail": "Check ffmpeg and playlist readiness before going live.",
        },
        {
            "id": "launch",
            "title": "Launch Station",
            "status": "done" if stream_ready else "blocked",
            "detail": (
                "Open listener mode and verify live audio output."
                if stream_ready
                else "Start the station and make sure a music source can serve audio."
            ),
        },
    ]

    launch = {
        "headline": station_mode["summary"],
        "detail": station_mode["detail"],
        "cta": "Start Station" if station_mode["id"] != "demo" else "Start Demo Station",
        "post_launch": (
            "You will land in the control plane. Open the listener view when you want to hear the live station."
        ),
    }

    first_listen_active = first_listen_onboarding_active(
        guided_setup["first_listen"]["install_origin"],
        audio_complete=guided_setup["first_listen"]["audio_complete"],
        privacy_complete=guided_setup["first_listen"]["privacy_complete"],
        ha_access_available=bool(guided_setup["privacy"]["homeassistant_access"]),
        continuity_available=bool(guided_setup["first_listen"].get("continuity_available", False)),
    )
    onboarding_required = not stream_ready or first_listen_active

    signature_data = {
        "mode": mode["detected"],
        "station_mode": station_mode["id"],
        "identity": identity["station_name"],
        "identity_source": identity["source"],
        "essentials": [(item["key"], item["status"]) for item in essentials],
        "checks": [(item["key"], item["status"]) for item in preflight_checks],
        "first_listen": (
            guided_setup["first_listen"]["install_origin"],
            guided_setup["first_listen"]["audio_complete"],
            guided_setup["first_listen"]["privacy_complete"],
            guided_setup["first_listen"]["selected_entity_id"],
        ),
    }
    signature = hashlib.sha256(json.dumps(signature_data, sort_keys=True).encode()).hexdigest()[:12]

    return {
        "detected_mode": mode["detected"],
        "available_modes": mode["modes"],
        "station_mode": station_mode,
        "identity": identity,
        "onboarding_required": onboarding_required,
        "guided_setup": guided_setup,
        "first_listen": guided_setup["first_listen"],
        "source_readiness": guided_setup["source_readiness"],
        "speaker": guided_setup["speaker"],
        "verification": guided_setup["verification"],
        "privacy": guided_setup["privacy"],
        "essentials": essentials,
        "preflight_checks": preflight_checks,
        "onboarding_steps": onboarding_steps,
        "recommended_next_action": (
            "Play Mamma Mi Radio on this device, then confirm what you hear."
            if first_listen_active and not guided_setup["first_listen"]["audio_complete"]
            else (
                "Review the filtered Home context preview, then enable it or keep it off."
                if guided_setup["privacy"]["homeassistant_access"]
                else "Keep Home private to continue; the station does not need Home Assistant details."
            )
            if first_listen_active and not guided_setup["first_listen"]["privacy_complete"]
            else "Repair the primary music source; backup audio is keeping the station playing."
            if not stream_ready and guided_setup["source_readiness"].get("continuity_available")
            else "Fix stream readiness before setup continues."
            if not stream_ready
            else "Add an AI key to unlock full station behavior."
            if not has_llm
            else "Install ffmpeg before launch."
            if not ffmpeg_bin
            else "Review the Home Assistant context preview."
            if guided_setup["home_context"]["status"] in {"ready", "empty"}
            else "Open the listener and verify live playback."
        ),
        "launch": launch,
        "addon_options_snippet": addon_options_snippet(config) if config.is_addon else "",
        "signature": signature,
    }
