"""Segment production pipeline for music, banter, and ad breaks."""

from __future__ import annotations

import asyncio
import contextlib
import copy
import datetime
import logging
import math
import os
import random
import re
import shutil
import time
from collections import deque
from collections.abc import Awaitable, Callable, Collection, Iterator, Sequence
from dataclasses import dataclass, replace
from functools import partial
from pathlib import Path
from typing import Any, Literal, NamedTuple, cast
from uuid import uuid4

import httpx

import mammamiradio.hosts.scriptwriter as _sw
from mammamiradio.audio.audio_quality import AudioQualityError, AudioToolError, validate_segment_audio
from mammamiradio.audio.imaging import ImagingLibrary, reserve_unique_recipe_foreground_sources
from mammamiradio.audio.norm_cache import (
    is_listener_reserved_cache_file,
    norm_cache_origin_is_eligible,
    select_norm_cache_rescue,
)
from mammamiradio.audio.normalizer import (
    apply_broadcast_chain,
    broadcast_chain_version,
    concat_files,
    crossfade_voice_over_tail,
    generate_bumper_jingle,  # noqa: F401  test seam — recovery/ad tests patch this name
    generate_station_id_bed,  # noqa: F401  test seam — station-id tests patch this name
    generate_tone,  # noqa: F401  test seam — recovery tests patch this name
    humanize_norm_filename,
    load_track_cache_source,
    load_track_metadata,
    mix_oneshot_sfx,
    mix_quiet_bleed,
    mix_voice_with_bed,
    mix_voice_with_sting,
    norm_cache_duration_sec,
    normalize,
    probe_duration_sec,
    reconcile_cached_music,
    refresh_track_metadata,
    save_track_metadata,
)
from mammamiradio.audio.tts import TTSUnavailableError, synthesize, synthesize_ad, synthesize_dialogue
from mammamiradio.core.config import AudioSection, RadioEventRule, StationConfig
from mammamiradio.core.listener_session import (
    ListenerSessionCueClaim,
    ListenerSessionCueState,
    persona_session_id,
)
from mammamiradio.core.listener_truth import contains_unsafe_listener_claims
from mammamiradio.core.models import (
    AIR_NEXT_PREDECESSOR_EPOCH_KEY,
    LISTENER_REQUEST_HANDOFF_ADMITTED_KEY,
    LISTENER_REQUEST_HANDOFF_TOKEN_KEY,
    LISTENER_REQUEST_PIN_REVISION_KEY,
    SEGMENT_PLAYLIST_SOURCE_KIND_KEY,
    URGENT_INTERRUPT_PRIORITY_KEY,
    AdHistoryEntry,
    ChaosSubtype,
    DialogueLine,
    GenerationWasteReason,
    HostPersonality,
    InterruptSpec,
    MediaAttribution,
    Segment,
    SegmentType,
    SourceReadinessEvidence,
    StarterCycleReservationPendingError,
    StationState,
    Track,
    canonical_source_readiness_kind,
    segment_track_key,
)
from mammamiradio.core.packaged_assets import DEMO_ASSETS_DIR as _DEMO_ASSETS_DIR
from mammamiradio.core.packaged_assets import is_packaged_asset
from mammamiradio.core.path_safety import safe_path_within
from mammamiradio.core.segment_status import is_fallback_active
from mammamiradio.core.song_identity import normalize_song_identity_key, song_identity_key_is_blocklisted
from mammamiradio.core.spoken_assets import (
    PACKAGED_BANTER_PREDECESSOR_STARTER_ID_KEY,
    SpokenAssetEntry,
    approved_spoken_asset_entry,
    declared_spoken_asset_entries,
    is_approved_packaged_audio_asset,
    is_approved_spoken_asset,
    shipped_host_voices,
)
from mammamiradio.home.authorization import (
    HomeAuthorization,
    HomeAuthorizationMode,
    expand_muted_with_ambient_sources,
)
from mammamiradio.home.catalog import schedule_label_generation
from mammamiradio.home.context_director import DirectorObservation, PromptFact
from mammamiradio.home.entity_policy import (
    load_entity_policy,
    muted_entity_ids,
)
from mammamiradio.home.ha_context import (
    HomeContext,
    _fetch_home_context_outcome,
    _HomeContextFetchOutcome,
    _publish_home_context_outcome,
    apply_entity_mute_policy,
    check_reactive_triggers,
    discard_home_context_entities,
    fetch_home_context,
    get_cached_home_context,
    home_context_invalidation_generation,
    push_state_to_ha,
    revalidate_home_context_outcome_mutes,
    run_ha_publish_heartbeat,
)
from mammamiradio.home.ha_enrichment import HomeEvent
from mammamiradio.home.radio_events import RadioEventMatch, commit_radio_event_directive
from mammamiradio.home.ritual_recipes import RitualRecipeMatch, commit_ritual_recipe_match
from mammamiradio.home.scene_namer import resolve_home_mood
from mammamiradio.hosts.ad_creative import (
    AdBrand,
    AdScript,
    AdVoice,
    SonicWorld,
    _cast_voices,
    _pick_brand,
    _select_ad_creative,
)
from mammamiradio.hosts.context_cues import generate_impossible_line
from mammamiradio.hosts.station_name_guard import strip_foreign_station_name
from mammamiradio.playlist.downloader import (
    VALIDATION_PROBE_START_FAILURE_PREFIX,
    VALIDATION_PROBE_TIMEOUT_REASON,
    accept_recovered_download,
    download_track,
    evict_cache_lru,
    external_media_enabled,
    has_fresh_concrete_track_source,
    is_rejected_cache_key,
    reject_cached_download,
    validate_download,
)
from mammamiradio.playlist.jamendo_transient import JamendoStreamProvider
from mammamiradio.playlist.music_admission import (
    build_music_admission_envelope,
    classify_youtube_candidate,
    is_youtube_music_candidate,
)
from mammamiradio.playlist.playlist import fetch_chart_refresh, filter_blocklisted, normalized_track_key
from mammamiradio.playlist.track_rationale import classify_track_crate, generate_track_rationale
from mammamiradio.restart_handoff import RestartHandoffCandidate, try_write_restart_handoff_spool
from mammamiradio.scheduling.handoff import (
    PreparedMusicHandoff,
    commit_music_handoff,
    discard_prepared_music_handoff,
    handoff_original_paths,
    is_protected_handoff_successor,
    peek_music_handoff_candidate,
    reconcile_handoff_queue_items,
)
from mammamiradio.scheduling.queue_mutations import (
    discard_continuity_slot,
    drop_matching_segments,
    park_continuity_slot,
    settle_listener_request_queue_dependencies,
)
from mammamiradio.scheduling.scheduler import buffered_audio_seconds, next_segment_type
from mammamiradio.web.mp3_frames import (
    _parse_mpeg1_l3_header,
    _skip_id3_and_xing_header,
    mpeg1_l3_bitrate_kbps,
    split_mpeg1_l3_handoff,
)

logger = logging.getLogger(__name__)


async def _gather_all_settled(
    *awaitables: Awaitable[object],
    scratch: set[Path] | None = None,
    cancel_children_on_parent_cancel: bool = False,
) -> tuple[object | BaseException, ...]:
    """Await every sibling before exposing the first failure to its caller.

    ``asyncio.gather`` normally returns as soon as one sibling raises while the
    remaining executor-backed work keeps running.  Audio renderers must not
    clean their shared scratch directory until those siblings have really
    settled, otherwise an FFmpeg worker can publish a file after cleanup.
    Shielding the group also lets an orderly producer cancellation wait for the
    already-started workers before the surrounding ``finally`` blocks unlink
    their paths.
    """

    if not awaitables:
        return ()
    group = asyncio.gather(*awaitables, return_exceptions=True)
    try:
        results = tuple(await asyncio.shield(group))
    except asyncio.CancelledError:
        if cancel_children_on_parent_cancel:
            # Script/provider coroutines do not own render scratch. Let shutdown
            # cancel them cooperatively instead of waiting forever on an
            # unbounded provider call. File-producing sibling groups keep the
            # default drain-to-settlement behavior below.
            group.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await group
            raise
        # Keep draining even if shutdown issues a second cancellation while an
        # executor-backed renderer is still writing its output.
        while not group.done():
            try:
                await asyncio.shield(group)
            except asyncio.CancelledError:
                continue
        results = tuple(group.result())
        if scratch is not None:
            _remember_settled_audio_paths(results, scratch)
        raise
    if scratch is not None:
        _remember_settled_audio_paths(results, scratch)
    return results


def _raise_first_settled_error(results: tuple[object | BaseException, ...]) -> None:
    """Raise the most important error from an all-settled result tuple.

    Cancellation must retain control-flow priority.  A total required-voice
    outage comes next so a simultaneous decorative renderer failure cannot
    hide it and leave scheduler due-state stuck on the same spoken segment.
    """

    for result in results:
        if isinstance(result, BaseException) and not isinstance(result, Exception):
            raise result
    for result in results:
        if isinstance(result, TTSUnavailableError):
            raise result
    for result in results:
        if isinstance(result, Exception):
            raise result


def _remember_settled_audio_paths(value: object, scratch: set[Path]) -> None:
    """Collect successful sibling outputs so a later failure can remove them."""

    if isinstance(value, Path):
        scratch.add(value)
    elif isinstance(value, list | tuple | set):
        for item in value:
            _remember_settled_audio_paths(item, scratch)


def _unlink_render_paths(*paths: Path) -> None:
    """Best-effort removal that preserves the caller's active failure."""

    for path in paths:
        try:
            path.unlink(missing_ok=True)
        except OSError as exc:
            # Cleanup must not mask the TTS outage/cancellation that caused it
            # or prevent the producer from entering its recovery ladder.
            logger.warning("Could not remove render scratch file %s: %s", path, exc)


def _unlink_render_scratch(scratch: set[Path]) -> None:
    """Remove every registered render partial after its workers have settled."""

    _unlink_render_paths(*scratch)
    scratch.clear()


def _reset_due_counters_after_tts_failure(state: StationState, seg_type: SegmentType) -> None:
    """Release scheduler due-state after required speech cannot be rendered.

    This is intentionally narrower than the success callbacks: recovery audio
    is not a successful news flash, ident, or ad, but retrying the same due item
    on the very next cycle would create a tight failure loop.
    """

    # Ads retain their owed break; the producer defers retries until music.
    if seg_type == SegmentType.NEWS_FLASH:
        state.songs_since_news = 0
        state.songs_since_banter = 0
    elif seg_type == SegmentType.BANTER:
        state.songs_since_banter = 0
    elif seg_type == SegmentType.STATION_ID:
        state.segments_since_station_id = 0
    elif seg_type == SegmentType.TIME_CHECK:
        state.segments_since_time_check = 0


def _direct_campaign_default_voice(brand: AdBrand, voices: dict[str, AdVoice]) -> AdVoice | None:
    """Keep roleless fallback copy on the selected campaign character."""

    campaign = brand.campaign
    direct_name = campaign.spokesperson_voice.strip() if campaign and campaign.spokesperson_voice else ""
    if not direct_name:
        return None
    return next((voice for voice in voices.values() if voice.name.strip() == direct_name), None)


def _safe_ad_promo_voice(voices: list[AdVoice]) -> AdVoice | None:
    """Return a house voice that may speak a break-level promo tag.

    The tag is not part of any campaign. It must therefore never consume a
    staged, quarantined, supporting-only, or campaign-reserved character.
    """

    return next(
        (
            voice
            for voice in voices
            if voice.airtime_approved
            and not voice.direct_identity_quarantined
            and not voice.secondary_only
            and not voice.reserved_for
        ),
        None,
    )


def _select_safe_ad_spot(
    brands: list[AdBrand],
    ad_history: list[AdHistoryEntry],
    state: StationState,
    voices: list[AdVoice],
    hosts: list[HostPersonality],
) -> tuple[AdBrand, str, SonicWorld, dict[str, AdVoice]] | None:
    """Choose one ad slot, retrying another campaign if direct casting rejects it."""

    remaining = list(brands)
    # Pending audition candidates must not make a duo format look safe before
    # they are eligible to be cast. ``_cast_voices`` applies the same gate;
    # keeping the count aligned avoids selecting a multi-voice format whose
    # second identity is only present on paper.
    num_voices = sum(voice.airtime_approved for voice in voices) or 1
    while remaining:
        try:
            brand = _pick_brand(remaining, ad_history)
        except ValueError:
            logger.warning("No safe ad campaign is available for this spot")
            return None
        try:
            ad_format, sonic, roles_needed = _select_ad_creative(brand, state, num_voices)
            voice_map = _cast_voices(brand, voices, hosts, roles_needed)
        except ValueError as exc:
            logger.warning("Skipping unsafe ad campaign %s for this spot: %s", brand.name, exc)
            remaining = [candidate for candidate in remaining if candidate is not brand]
            continue
        return brand, ad_format, sonic, voice_map
    logger.warning("No safe ad campaign remains after cast validation")
    return None


# Kept as a module-level compatibility seam for existing downstream test
# fixtures.  The producer's live path uses _fetch_home_context_outcome above.
_LEGACY_FETCH_HOME_CONTEXT = fetch_home_context
_REAL_ASYNCIO_SLEEP = asyncio.sleep


class _UnverifiedMusicCacheError(AudioToolError):
    """Keep an unverified derivative out of this attempt's recovery audio."""

    def __init__(self, path: Path, reason: str) -> None:
        super().__init__(reason)
        self.path = path


CHAOS_AUDIO_FAILURE_BACKOFF_SECONDS = 0.5
CHAOS_AUDIO_FAILURE_LIMIT = 5

MUSIC_SELECTION_RETRIES = 20
MUSIC_QUALITY_GATE_REJECTION_LIMIT = 3
CACHE_EVICTION_INTERVAL_SECONDS = 3600
PLAYLIST_REFRESH_INTERVAL_SECONDS = 5400.0
RECOVERY_SWEEPER_TIMEOUT_SECONDS = 3.0
RECOVERY_SWEEPER_LINES = (
    "{station} resta in onda. La musica sta tornando.",
    "Restate con noi. Stiamo rimettendo la puntina al posto giusto.",
    "Un attimo in cabina. La musica torna tra pochissimo.",
    "Respiriamo un secondo e ripartiamo. Sempre qui su {station}.",
)


@contextlib.contextmanager
def _timed_render_stage(state: StationState | None, stage: str) -> Iterator[None]:
    """Measure one real producer boundary without letting diagnostics affect audio."""
    if state is None:
        yield
        return
    started = time.monotonic()
    try:
        yield
    finally:
        state.add_render_stage_timing(stage, (time.monotonic() - started) * 1000)


_RUNWAY_GOVERNED_TYPES = {
    SegmentType.BANTER,
    SegmentType.AD,
    SegmentType.NEWS_FLASH,
    SegmentType.STATION_ID,
    SegmentType.TIME_CHECK,
}
_HOME_CONTEXT_RENDER_TYPES = {
    SegmentType.BANTER,
    SegmentType.AD,
    SegmentType.NEWS_FLASH,
}
RUNWAY_FLOOR_SECONDS = 240
FIRST_HOME_CONTEXT_MOMENT_DIRECTIVE = (
    "FIRST CONNECTED HOME MOMENT: Use one or two concrete home details naturally. "
    "Do not list sensors. Make it feel like a host casually noticing the home."
)
FIRST_HOME_CONTEXT_MIN_ENTITIES = 3
# The one-time cold HA warm-up (states + registry websocket snapshot + weather,
# all on a cache miss) legitimately takes far longer than a steady-state refresh.
# Budgeting that first load at the tight context_refresh_timeout would cancel the
# registry websocket every time on a sluggish HA, so the device-label catalog
# would never populate. Give the first load (no usable cache yet) this longer
# budget — still bounded so a fully-hung HA can't block production forever — and
# apply the tight steady-state budget to every refresh after.
_HA_CONTEXT_COLD_LOAD_TIMEOUT = 20.0
# The foreground deadline protects the audio path.  It intentionally does not
# cancel the owned HA request: a late result can still improve the *next* safe
# prompt boundary, but never a segment already being rendered or queued.
_HA_CONTEXT_BACKGROUND_TIMEOUT = 30.0
_HA_CONTEXT_MIN_STALE_SECONDS = 120.0
# These directives are created outside Home context and may survive a Home
# privacy cutover. Every other source, including timer, HA entity, blank, and
# unknown legacy values, fails closed as Home-owned.
_PRIVACY_INDEPENDENT_DIRECTIVE_SOURCES = frozenset({"operator", "skip_bit"})


def _home_owned_directive_source(source: str) -> bool:
    """Fail closed: every provenance outside the studio-owned set is Home-owned.

    The single predicate for tagging, retirement, and state clearing, so a
    blank or unknown source can never be tagged by one rule and retired by
    another.
    """
    return source not in _PRIVACY_INDEPENDENT_DIRECTIVE_SOURCES


def _home_context_generation_is_current(
    state: StationState,
    config: StationConfig,
    segment: Segment,
) -> bool:
    """Whether a Home-capable render still belongs to the active privacy era.

    Untagged segments were produced without Home context and remain valid when
    the feature is off. Tagged segments fail closed on malformed generations,
    a global disable, or any later disable/re-enable cutover.
    """
    metadata = segment.metadata if isinstance(segment.metadata, dict) else {}
    if "home_context_generation" not in metadata:
        return True
    captured = metadata.get("home_context_generation")
    return bool(
        isinstance(captured, int)
        and not isinstance(captured, bool)
        and config.homeassistant.context_enabled
        and captured == state.home_context_policy_generation
    )


def _legacy_mock_home_context(value: object) -> HomeContext:
    """Normalize older producer-fixture returns into the typed outcome contract.

    Production always calls ``_fetch_home_context_outcome``.  This small
    compatibility seam keeps third-party/test fixtures that historically
    replaced the producer-local ``fetch_home_context`` dependency from turning
    into an untyped background task; it is inactive unless that dependency was
    explicitly rebound.
    """
    if isinstance(value, HomeContext):
        return value

    def _text(name: str) -> str:
        candidate = getattr(value, name, "")
        return candidate if isinstance(candidate, str) else ""

    def _mapping(name: str) -> dict:
        candidate = getattr(value, name, {})
        return dict(candidate) if isinstance(candidate, dict) else {}

    def _list(name: str) -> list:
        candidate = getattr(value, name, [])
        return list(candidate) if isinstance(candidate, list | tuple) else []

    raw_events = getattr(value, "events", ())
    events = (
        deque(raw_events, maxlen=getattr(raw_events, "maxlen", None) or 20)
        if isinstance(raw_events, deque | list | tuple)
        else deque(maxlen=20)
    )
    raw_timestamp = getattr(value, "timestamp", 0.0)
    timestamp = (
        float(raw_timestamp) if isinstance(raw_timestamp, int | float) and not isinstance(raw_timestamp, bool) else 0.0
    )
    raw_catalog_hit_rate = getattr(value, "catalog_hit_rate", 0.0)
    catalog_hit_rate = (
        float(raw_catalog_hit_rate)
        if isinstance(raw_catalog_hit_rate, int | float) and not isinstance(raw_catalog_hit_rate, bool)
        else 0.0
    )
    return HomeContext(
        raw_states=_mapping("raw_states"),
        summary=_text("summary"),
        events=events,
        radio_events=_list("radio_events"),
        ritual_recipe_matches=_list("ritual_recipe_matches"),
        ritual_public_families=_list("ritual_public_families"),
        ritual_recipe_audit=_list("ritual_recipe_audit"),
        events_summary=_text("events_summary"),
        timestamp=timestamp,
        mood=_text("mood"),
        weather_arc=_text("weather_arc"),
        mood_en=_text("mood_en"),
        weather_arc_en=_text("weather_arc_en"),
        events_summary_en=_text("events_summary_en"),
        last_event_label_en=_text("last_event_label_en"),
        scored=_list("scored"),
        catalog_hit_rate=catalog_hit_rate,
        label_stats=_mapping("label_stats"),
        registry_source=_text("registry_source"),
        denylist_hits=_mapping("denylist_hits"),
    )


def _uses_injected_legacy_fetch() -> bool:
    """Whether an embedding replaced the historical producer fetch seam."""
    return fetch_home_context is not _LEGACY_FETCH_HOME_CONTEXT


async def _fetch_producer_context_outcome(
    *,
    ha_url: str,
    ha_token: str,
    poll_interval: float,
    cache: HomeContext | None,
    cache_dir: Path,
    radio_event_rules: list[RadioEventRule] | None,
    authorization: HomeAuthorization | None = None,
    observed_entity_ids_callback: Callable[[frozenset[str]], None] | None = None,
    stage_callback: Callable[[str], None] | None = None,
) -> _HomeContextFetchOutcome:
    """Fetch the typed mailbox outcome, preserving the legacy injected seam."""
    if not _uses_injected_legacy_fetch():
        return await _fetch_home_context_outcome(
            ha_url=ha_url,
            ha_token=ha_token,
            poll_interval=poll_interval,
            _cache=cache,
            cache_dir=cache_dir,
            radio_event_rules=radio_event_rules,
            authorization=authorization,
            # The real producer defers observation bookkeeping until the
            # coordinator drains and accepts this inert candidate.
            observed_entity_ids_callback=None,
            stage_callback=stage_callback,
        )

    started_at = time.time()
    started_monotonic = time.monotonic()
    invalidation_generation = home_context_invalidation_generation()
    context = _legacy_mock_home_context(
        await fetch_home_context(
            ha_url=ha_url,
            ha_token=ha_token,
            poll_interval=poll_interval,
            _cache=cache,
            cache_dir=cache_dir,
            radio_event_rules=radio_event_rules,
            authorization=authorization,
            observed_entity_ids_callback=observed_entity_ids_callback,
        )
    )
    # Fixture contexts sometimes omit a timestamp.  It is still a completed
    # injected fetch, so give the synthetic source snapshot an adoption stamp.
    snapshot_timestamp = max(context.timestamp, time.time())
    if context.timestamp <= 0:
        context = replace(context, timestamp=snapshot_timestamp)
    return _HomeContextFetchOutcome(
        kind="fresh",
        context=context,
        snapshot_timestamp=snapshot_timestamp,
        attempt_started_at=started_at,
        attempt_finished_at=time.time(),
        duration_seconds=max(0.0, time.monotonic() - started_monotonic),
        invalidation_generation=invalidation_generation,
    )


# The replay picker must distinguish a known station-owned spoken run from any
# audio that could carry commercial music.  These values are written by the
# producer while it still knows how a segment was rendered, then frozen into a
# playback mark by the streamer.  Do not infer this from SegmentType: a
# BANTER/NEWS_FLASH may contain a real-song crossfade or music-queue talk bed.
ClipAudioClass = Literal["speech", "station_bed", "commercial_music", "unknown"]
_CLIP_AUDIO_CLASS_SPEECH: ClipAudioClass = "speech"
_CLIP_AUDIO_CLASS_STATION_BED: ClipAudioClass = "station_bed"
_CLIP_AUDIO_CLASS_COMMERCIAL_MUSIC: ClipAudioClass = "commercial_music"
_CLIP_AUDIO_CLASS_UNKNOWN: ClipAudioClass = "unknown"


def _normalize_clip_audio_class(value: object) -> ClipAudioClass:
    """Return a conservative producer-owned replay provenance class.

    The timeline consumes this field as a safety boundary, so stale/foreign
    metadata must fail closed rather than accidentally becoming eligible voice
    context.  Keep the accepted values explicit instead of treating an
    arbitrary truthy string as safe.
    """
    if value == _CLIP_AUDIO_CLASS_SPEECH:
        return _CLIP_AUDIO_CLASS_SPEECH
    if value == _CLIP_AUDIO_CLASS_STATION_BED:
        return _CLIP_AUDIO_CLASS_STATION_BED
    if value == _CLIP_AUDIO_CLASS_COMMERCIAL_MUSIC:
        return _CLIP_AUDIO_CLASS_COMMERCIAL_MUSIC
    return _CLIP_AUDIO_CLASS_UNKNOWN


@dataclass(frozen=True)
class _PendingRitualInterrupt:
    match: RitualRecipeMatch
    spec: InterruptSpec


@dataclass(frozen=True)
class RenderedMusicTrack:
    track: Track
    path: Path
    cache_path: Path
    cache_hit: bool


class PreparedStarterRunway(NamedTuple):
    segment: Segment
    track: Track
    rendered: RenderedMusicTrack


def _is_session_rejected_without_concrete_source(track: Track, config: StationConfig) -> bool:
    """Keep failed remote sources excluded unless concrete recovery media appeared."""
    cache_dir = getattr(config, "cache_dir", Path("cache"))
    return is_rejected_cache_key(track.cache_key) and not has_fresh_concrete_track_source(
        track, cache_dir, config.music_dir
    )


def _select_accepted_music_track(
    state: StationState,
    config: StationConfig,
    queue: asyncio.Queue[Segment],
    *,
    consumed_force_clear_revision: int | None = None,
    restrict_to_source: str | None = None,
) -> Track | None:
    handoff = state.listener_request_handoff
    if handoff is not None and _is_session_rejected_without_concrete_source(handoff.track, config):
        # A session-denied source has no media left to retry. Release this
        # in-memory owner so it cannot suppress every later listener request,
        # and make an exact-source duplicate acknowledge unavailability rather
        # than promising the same unusable recording again.
        for request in state.pending_requests:
            request_track = request.get("song_track_obj")
            if request.get("song_found") and isinstance(request_track, Track) and handoff.matches_track(request_track):
                request["song_found"] = False
                request["song_error"] = True
                request["song_error_reason"] = "download_failed"
                request["song_pinned"] = False
                request[LISTENER_REQUEST_PIN_REVISION_KEY] = None
        if handoff.dedication_queue_id:
            # The request itself was archived when this dedication entered the
            # queue, so updating pending duplicates is not enough: the already-
            # rendered announcement would otherwise promise a source we now know
            # cannot play. Settle the linked queue pair through the shared
            # no-await mutation boundary before releasing the handoff owner.
            dedication_queue_id = handoff.dedication_queue_id
            dropped = drop_matching_segments(
                queue,
                state,
                should_drop=lambda segment: str(segment.metadata.get("queue_id") or "") == dedication_queue_id,
                reason=GenerationWasteReason.PLAYBACK_FILE_ERROR,
            )
            if dropped:
                logger.info("Removed an unheard listener dedication after its promised source became unavailable")
        if (
            state.listener_request_handoff is handoff
            and handoff.pin_revision is not None
            and state.pinned_track is not None
            and handoff.matches_track(state.pinned_track)
        ):
            state.clear_pinned_track(
                expected_revision=handoff.pin_revision,
                expected_track=state.pinned_track,
            )
        if state.listener_request_handoff is handoff:
            state.clear_listener_request_handoff(handoff.track)
        handoff = None
    # A queued dedication is stronger than reservations created by later
    # listeners asking for the same recording. Reclaim its exact pin after a
    # failed render; an unrelated operator pin keeps the current turn and the
    # handoff retries on the following forced MUSIC cycle.
    if handoff is not None and state.pinned_track is None:
        pin_revision = state.set_pinned_track(handoff.track)
        state.listener_request_handoff = replace(handoff, pin_revision=pin_revision)
        handoff = state.listener_request_handoff
    rejected_keys = {
        track.cache_key for track in state.playlist if _is_session_rejected_without_concrete_source(track, config)
    }
    if state.pinned_track is not None and _is_session_rejected_without_concrete_source(state.pinned_track, config):
        rejected_keys.add(state.pinned_track.cache_key)

    # Candidate counts come from source metadata; they do not prove that any
    # candidate can become audio. Project terminal source truth only here,
    # where the session denylist and every active candidate are visible
    # together. A partial failure remains candidates-only, and one exhausted
    # source cannot hide an eligible track from another source.
    source_groups: dict[str, set[str]] = {}
    for track in state.playlist:
        group_kind = canonical_source_readiness_kind(track.source) or str(track.source or "").strip().lower()
        if group_kind:
            source_groups.setdefault(group_kind, set()).add(track.cache_key)
    for group_kind, group_keys in source_groups.items():
        if group_keys and group_keys.issubset(rejected_keys):
            state.source_readiness.mark_exhausted(
                group_kind,
                "No found track could be prepared as playable audio.",
            )
        else:
            state.source_readiness.clear_exhausted(group_kind)

    reservations = state.listener_track_reservations()
    reserved_listener_keys = {track.cache_key for track in state.playlist if reservations.reserves_track(track)}
    if state.pinned_track is not None and reservations.reserves_track(state.pinned_track):
        reserved_listener_keys.add(state.pinned_track.cache_key)
    handoff_pin = (
        state.pinned_track
        if handoff is not None and state.pinned_track is not None and handoff.matches_track(state.pinned_track)
        else None
    )
    if handoff is not None:
        # Remove only the recording already promised by the admitted dedication.
        # Every other pending-request identity remains excluded.
        reserved_listener_keys.discard(handoff.track.cache_key)
        if handoff_pin is not None:
            reserved_listener_keys.discard(handoff_pin.cache_key)
    excluded_keys = rejected_keys | reserved_listener_keys
    # ``StationState.select_next_track`` consumes a pin before applying its
    # exclusion set. Temporarily lift a listener-reserved pin out of that call
    # so it cannot air anonymously (or be silently discarded) before the
    # request planner transfers it into its own announced handoff. While an
    # older handoff is active, put its exact source in that temporary slot so
    # ordinary rotation cannot delay a promise that has already been spoken.
    held_listener_pin = (
        state.pinned_track
        if state.pinned_track is not None and handoff_pin is None and reservations.reserves_track(state.pinned_track)
        else None
    )
    held_listener_pin_revision = state.pinned_track_revision
    handoff_selection_exclusive = bool(
        handoff is not None
        and handoff.music_selection_exclusive
        and (
            held_listener_pin is not None
            or (
                handoff_pin is not None
                and handoff.pin_revision is not None
                and handoff.pin_revision == state.pinned_track_revision
            )
        )
    )
    borrowed_handoff_pin = bool(
        handoff is not None
        and not handoff_selection_exclusive
        and handoff_pin is not None
        and handoff.matches_track(handoff_pin)
    )
    if held_listener_pin is not None and handoff is None and state.force_next is None:
        # The consumed MUSIC force could not safely honor this pin yet. Put the
        # dedication planning turn next; _plan_listener_request_block then
        # transfers the held recording and forces its one announced music turn.
        state.set_force_next(SegmentType.BANTER)
    try:
        if held_listener_pin is not None:
            state.pinned_track = handoff.track if handoff is not None else None
        try:
            candidate = state.select_next_track(
                repeat_cooldown=config.playlist.repeat_cooldown,
                artist_cooldown=config.playlist.artist_cooldown,
                excluded_cache_keys=excluded_keys,
                restrict_to_source=restrict_to_source,
            )
        finally:
            if held_listener_pin is not None:
                state.pinned_track = held_listener_pin
                # The temporary swap above has no await and is invisible outside
                # this selector. Restore the persistent owner's revision too.
                state.pinned_track_revision = held_listener_pin_revision
    except StarterCycleReservationPendingError:
        raise
    except RuntimeError as exc:
        if not state.playlist or str(exc) == "Playlist is empty":
            raise
        if excluded_keys:
            logger.debug(
                "No eligible music tracks remain after excluding session-rejected or listener-reserved cache keys"
            )
            return None
        raise
    if handoff is not None and candidate is not None and handoff.matches_track(candidate):
        current_handoff = state.listener_request_handoff
        if current_handoff is not None and current_handoff.token == handoff.token:
            state.listener_request_handoff = replace(
                current_handoff,
                music_selection_exclusive=handoff_selection_exclusive,
                borrowed_pin_clear_revision=(state.pinned_track_revision if borrowed_handoff_pin else None),
                borrowed_force_clear_revision=(consumed_force_clear_revision if borrowed_handoff_pin else None),
            )
    return candidate


def _arm_accepted_heading_announcement(state: StationState, track: Track) -> None:
    state._arm_heading_announcement_if_needed(track)


def _probe_segment_duration(path: Path, *, rescue: bool = False) -> float:
    """Run ffprobe on path and return duration in seconds; 0.0 if probe fails.

    ``rescue`` routes the probe through the bounded rescue ffmpeg slot —
    bridge and error-recovery fills must never queue behind ordinary
    normalization jobs holding both plain slots (#2 INSTANT AUDIO).
    """
    return probe_duration_sec(path, rescue=rescue) or 0.0


def _is_packaged_asset(path: Path) -> bool:
    return is_packaged_asset(path, _DEMO_ASSETS_DIR)


def _is_direct_attributed_music_metadata(metadata: dict) -> bool:
    """Return whether music facts identify a direct-only provider artifact."""
    return metadata.get("source_kind") in {"starter", "jamendo"} or metadata.get("audio_source") in {
        "starter",
        "jamendo",
    }


def _is_direct_attributed_music(segment: Segment) -> bool:
    """Return whether a provider/manifest artifact must air without derivatives."""
    return segment.type is SegmentType.MUSIC and _is_direct_attributed_music_metadata(segment.metadata)


def _jamendo_track_from_segment(segment: Segment) -> Track:
    """Build in-memory scheduling state from listener-safe lease facts only."""
    metadata = segment.metadata
    raw_attribution = metadata.get("music_attribution")
    if not isinstance(raw_attribution, dict):
        raise ValueError("Jamendo segment is missing attribution")
    attribution = MediaAttribution(
        provider=str(raw_attribution.get("provider") or ""),
        license_id=str(raw_attribution.get("license_id") or ""),
        license_url=str(raw_attribution.get("license_url") or ""),
        source_url=str(raw_attribution.get("source_url") or ""),
        credit=str(raw_attribution.get("credit") or ""),
        modified=bool(raw_attribution.get("modified")),
        basis="provider_reported",
    )
    return Track(
        title=str(metadata.get("title_only") or ""),
        artist=str(metadata.get("artist") or ""),
        duration_ms=int(metadata.get("duration_ms") or round(segment.duration_sec * 1000)),
        source="jamendo",
        provider_track_id=str(metadata.get("provider_track_id") or ""),
        attribution=attribution,
    )


@dataclass(frozen=True, repr=False)
class _MusicPlaybackAdmission:
    state: StationState
    reservation_id: str
    provider_start: Callable[[], bool] | None

    def __call__(self) -> bool:
        if self.provider_start is not None and self.provider_start() is not True:
            return False
        return self.state.commit_music_admission(self.reservation_id)


def _reserve_music_segment(state: StationState, track: Track, segment: Segment) -> None:
    """Bind queue reservation accounting to the segment playback lifecycle."""
    reservation_id = str(segment.metadata.get("queue_id") or "").strip()
    if not reservation_id:
        raise RuntimeError("music segment is missing its queue reservation identity")
    if segment.metadata.get("music_reservation_id") == reservation_id:
        if reservation_id in state.music_admission_reservations:
            return
        raise RuntimeError("music segment reservation is no longer active")

    provider_start = segment.playback_start_callback
    provider_release = segment.release_callback
    if not state.reserve_music_admission(reservation_id, track):
        raise RuntimeError("music queue reservation rejected")

    def _release_reservation() -> None:
        try:
            state.rollback_music_admission(reservation_id)
        finally:
            if provider_release is not None:
                provider_release()

    try:
        segment.metadata["music_reservation_id"] = reservation_id
        segment.playback_start_callback = _MusicPlaybackAdmission(state, reservation_id, provider_start)
        segment.release_callback = _release_reservation
    except BaseException:
        state.rollback_music_admission(reservation_id)
        raise


def _is_tmp_render(segment: Segment, tmp_dir: Path) -> bool:
    if _is_packaged_asset(segment.path):
        return False
    if segment.ephemeral:
        return True
    return safe_path_within(segment.path, tmp_dir) is not None


def _unlink_if_tmp_render(segment: Segment, tmp_dir: Path) -> None:
    segment.release()
    if _is_tmp_render(segment, tmp_dir):
        segment.path.unlink(missing_ok=True)


def _record_generated_waste(
    state: StationState,
    seg_type: SegmentType,
    path: Path,
    reason: str,
    duration_sec: float = 0.0,
    *,
    ephemeral: bool = True,
) -> None:
    """Record a render dropped before broadcast as generation waste (#397).

    ``record_discard`` only reads a Segment's type/duration, so build a minimal
    one at quality-gate reject sites that drop a render before a full Segment
    object exists. Best-effort — never gates the audio path.
    """
    state.record_discard(
        Segment(type=seg_type, path=path, duration_sec=duration_sec, ephemeral=ephemeral),
        reason=reason,
    )


def _is_under(path: Path, directory: Path) -> bool:
    """True when ``path`` resolves to a location inside ``directory`` (best-effort)."""
    return safe_path_within(path, directory) is not None


def _normalized_cache_path(track: Track, config: StationConfig) -> Path:
    return config.cache_dir / f"norm_{track.cache_key}_{config.audio.bitrate}k.mp3"


def _norm_cache_bridge_payload(
    norm_path: Path,
    bridge_flag: str,
    station_name: str,
    *,
    bitrate_kbps: int | float | None = None,
) -> tuple[dict, str]:
    _meta = load_track_metadata(norm_path) or {}
    sidecar_title = str(_meta.get("title") or "")
    raw_title = sidecar_title or humanize_norm_filename(norm_path.name)
    # Illusion guard: a poisoned sidecar (a foreign "Radio X" station name) must
    # never surface as the now-playing artist/title on the listener UI / Music
    # Assistant provider. Strip the artist (drop to title-only) and prefix-strip
    # the title ("Radio X - Song" -> "Song", but keep a song really titled
    # "Radio Ga Ga") — mirroring the streamer rescue paths and the HA now-playing
    # path, so every sidecar->metadata source scrubs at its origin instead of one
    # surface getting protected while a sibling bridge leaks.
    title = strip_foreign_station_name(raw_title, station_name, prefix_only=True) or raw_title
    artist = strip_foreign_station_name(str(_meta.get("artist") or ""), station_name)
    duration_sec = norm_cache_duration_sec(norm_path, bitrate_kbps=bitrate_kbps)
    duration_fields = {"duration_ms": round(duration_sec * 1000)} if duration_sec > 0 else {}
    # Origin guard: the restart-handoff spool and its boot-time admission both
    # gate on a known source_kind. Rescue selection already vetted this file's
    # origin sidecar, so the fact must ride the segment metadata — dropping it
    # here would silently exclude every cache bridge from restart continuity.
    source_kind = str(_meta.get("source_kind") or "").strip()
    origin_fields = {"source_kind": source_kind} if source_kind else {}
    detail = f"{artist} - {title}" if artist else title
    # Stamp the bare title whenever the SIDECAR supplied it. Without it an
    # artist-less rescue is keyed off `title` alone, and every consumer that
    # splits a label (Ban/Like, the listener strip, the admin card) invents an
    # artist out of a real title containing " - ". Only a sidecar title earns
    # this: a humanized filename is not a trustworthy bare title, which is why
    # the sibling rescue path in web/streamer.py leaves it unset without one.
    title_only_fields = {"title_only": title} if sidecar_title else {}
    return (
        {
            "title": title,
            "artist": artist,
            **title_only_fields,
            **duration_fields,
            **origin_fields,
            bridge_flag: True,
            "rescue": True,
            "audio_source": "norm_cache",
        },
        f"{norm_path.name} ({detail})",
    )


def _duration_sec_from_metadata(metadata: dict) -> float:
    duration_ms = metadata.get("duration_ms")
    if isinstance(duration_ms, bool):
        return 0.0
    if isinstance(duration_ms, int | float) and duration_ms > 0:
        return float(duration_ms) / 1000.0
    return 0.0


def _record_bridge_fire(state: StationState, bridge_type: str, source: str) -> None:
    """Record a producer rescue-bridge fire and emit a structured log event.

    Wraps ``StationState.record_bridge_fire`` (#547 observability) and logs a
    ``producer_bridge_fire`` event in the same ``extra={"event": ...}`` house
    style as ``provider_health_state``. Best-effort: a telemetry failure must
    never break the audio path, so everything is contained.
    """
    try:
        state.record_bridge_fire(bridge_type, source)
        logger.info(
            "producer_bridge_fire",
            extra={"event": "producer_bridge_fire", "bridge_type": bridge_type, "source": source},
        )
    except Exception:  # pragma: no cover - telemetry must never kill the producer
        logger.debug("bridge fire telemetry failed", exc_info=True)


async def _render_music_track(
    track: Track,
    config: StationConfig,
    *,
    temp_prefix: str,
    context: str,
    cache_write_required: bool = False,
    background: bool = False,
    playlist: list[Track] | None = None,
    timing_state: StationState | None = None,
    source_readiness: SourceReadinessEvidence | None = None,
    _reuse_normalized: bool = True,
) -> RenderedMusicTrack | None:
    """Download, validate, normalize, and cache one music track."""
    if track.source == "starter":
        # The catalog artifact is already normalized and approved byte-for-byte.
        # Resolve it again at the playback boundary so a mutated path, manifest,
        # attribution, or file cannot enter the generic downloader/cache path.
        from mammamiradio.media.starter import resolve_starter_track

        entry = await asyncio.to_thread(resolve_starter_track, track)
        return RenderedMusicTrack(
            track=track,
            path=entry.path,
            cache_path=entry.path,
            cache_hit=True,
        )
    # A source switch replaces ``StationState.source_readiness``.  Main-loop
    # callers pass the evidence object captured with their source revision so a
    # late failure can update only that retired object, never the new source's
    # operator-facing readiness.  Direct helper callers retain the historical
    # timing-state fallback.
    readiness = source_readiness
    if readiness is None and timing_state is not None:
        readiness = timing_state.source_readiness
    # Only tracks yt-dlp may fetch are judged against the station's music
    # window; local and demo renders skip the whole-rotation pass.
    youtube_candidate = is_youtube_music_candidate(track)
    envelope_playlist: list[Track] = []
    longform_threshold_sec: float | None = None
    if youtube_candidate:
        track_key = track.cache_key
        envelope_playlist = [candidate for candidate in playlist or () if candidate.cache_key != track_key]
        longform_threshold_sec = build_music_admission_envelope(envelope_playlist, config.pacing).longform_threshold_sec
    loop = asyncio.get_running_loop()
    norm_cached = _normalized_cache_path(track, config)
    cached_audio = False
    # Originals are evicted before processed audio. A finished, source-admitted
    # copy must not depend on downloading its original again. Unknown/retired
    # origins and session-rejected media still require ordinary source admission.
    allow_external = external_media_enabled(config.allow_ytdlp)
    if (
        _reuse_normalized
        and norm_cached.is_file()
        and not is_rejected_cache_key(track.cache_key)
        and load_track_cache_source(norm_cached) == track.source
        and norm_cache_origin_is_eligible(norm_cached, allow_external_media=allow_external)
        and (not youtube_candidate or allow_external)
    ):
        validate_fn = partial(validate_download, norm_cached, background=background, min_size_bytes=1)
        cached_audio, reason = await loop.run_in_executor(None, validate_fn)
        if not cached_audio:
            if reason == VALIDATION_PROBE_TIMEOUT_REASON or reason.startswith(VALIDATION_PROBE_START_FAILURE_PREFIX):
                # A missing or busy probe cannot establish corruption. Refuse
                # admission while retaining prepared bytes for a later retry.
                raise _UnverifiedMusicCacheError(norm_cached, reason)
            # A damaged derivative can be rebuilt from a good original. Do not
            # denylist the whole recording before that source gets its chance.
            logger.warning("Removing invalid normalized cache (%s): %s", reason, norm_cached.name)
            norm_cached.unlink(missing_ok=True)

    with _timed_render_stage(timing_state if not _reuse_normalized else None, "source"):
        if cached_audio:
            audio_path = norm_cached
        else:
            try:
                audio_path = await download_track(
                    track,
                    config.cache_dir,
                    music_dir=config.music_dir,
                    background=background,
                    longform_threshold_sec=longform_threshold_sec,
                )
            except Exception:
                if readiness is not None:
                    readiness.mark_failure(track.source, "A source candidate could not be prepared")
                raise
            validate_fn = partial(validate_download, audio_path, background=background)
            ok, reason = await loop.run_in_executor(None, validate_fn)
            if not ok:
                reject_cached_download(config.cache_dir, track.cache_key, reason)
                if readiness is not None:
                    readiness.mark_failure(track.source, "A source candidate could not be prepared")
                logger.warning("Skipping %s track due to invalid download (%s): %s", context, track.display, reason)
                return None

        try:
            should_probe_actual = audio_path.exists()
        except OSError:
            should_probe_actual = False
        actual_duration_ms: int | None = None
        if should_probe_actual and youtube_candidate:
            actual_duration_sec = await loop.run_in_executor(None, _probe_segment_duration, audio_path)
            if actual_duration_sec > 0:
                actual_duration_ms = round(actual_duration_sec * 1000)
            # Enrichment can change the rotation while the download is in flight.
            envelope_playlist = [candidate for candidate in playlist or () if candidate.cache_key != track_key]
            verdict = classify_youtube_candidate(
                track,
                envelope_playlist,
                config.pacing,
                actual_duration_sec=actual_duration_sec if actual_duration_sec > 0 else None,
            )
            if not verdict.accepted:
                reject_cached_download(config.cache_dir, track.cache_key, verdict.reason)
                if readiness is not None:
                    readiness.mark_failure(track.source, "A source candidate did not pass audio checks")
                logger.warning(
                    "Skipping %s track held out of rotation (%s): %s",
                    context,
                    verdict.reason,
                    track.display,
                )
                return None
            if actual_duration_ms is not None:
                track.duration_ms = actual_duration_ms

        # A concrete local/cache fallback is allowed through the selection gate
        # while still session-denied, then clears that denial only after the full
        # source admission above succeeds. This avoids retry loops yet lets a newly
        # synced recovery file heal a transient source failure without a restart.
        if is_rejected_cache_key(track.cache_key):
            accept_recovered_download(config.cache_dir, track.cache_key)

    # The producer's existing ``finding`` phase owns source/download timing.
    # Close it before normalization so a slow Pi encode cannot be misreported as
    # source latency. Direct helper callers omit timing_state and stay unchanged.
    if timing_state is not None:
        timing_state.end_gen(ok=True)

    with _timed_render_stage(timing_state, "normalize"):
        if cached_audio and norm_cached.exists():
            logger.debug("Normalization cache hit%s: %s", f" ({context})" if context else "", norm_cached.name)
            # A cache hit skips normalize() + its reconcile pass, so a file produced
            # before reconciliation existed would air at its old level. Reconcile it on
            # hit (off the event loop) so every song lands at the target; skipped once
            # the sidecar marks it done, so steady-state cache hits stay instant.
            reconcile_fn = partial(reconcile_cached_music, norm_cached, background=background)
            await loop.run_in_executor(None, reconcile_fn)
            await loop.run_in_executor(
                None,
                partial(
                    refresh_track_metadata,
                    norm_cached,
                    track.title,
                    track.artist,
                    duration_ms=track.duration_ms,
                    source_kind=track.source,
                ),
            )
            if norm_cached.is_file():
                return RenderedMusicTrack(track=track, path=norm_cached, cache_path=norm_cached, cache_hit=True)

        if not cached_audio:
            # Source admission succeeded; the old derivative must not survive an encode failure.
            norm_cached.unlink(missing_ok=True)
            norm_path = config.tmp_dir / f"{temp_prefix}_{uuid4().hex[:8]}.mp3"
            _norm_fn = partial(
                normalize,
                audio_path,
                norm_path,
                config,
                loudnorm=True,
                music_eq=True,
                background=background,
            )
            await loop.run_in_executor(None, _norm_fn)
            try:
                await loop.run_in_executor(None, shutil.copy2, str(norm_path), str(norm_cached))
            except OSError as exc:
                logger.warning(
                    "Normalization cache write failed%s %s -> %s: %s",
                    f" ({context})" if context else "",
                    norm_path,
                    norm_cached,
                    exc,
                )
                # copy2 can leave a partial norm_cached behind. Remove it on every
                # failure so a corrupt file can never be selected for recovery or
                # continuity playback, not only on the cache-required path.
                with contextlib.suppress(OSError):
                    norm_cached.unlink(missing_ok=True)
                if cache_write_required:
                    norm_path.unlink(missing_ok=True)
                    raise
            else:
                save_track_metadata(
                    norm_cached,
                    track.title,
                    track.artist,
                    duration_ms=track.duration_ms,
                    source_kind=track.source,
                )
            return RenderedMusicTrack(track=track, path=norm_path, cache_path=norm_cached, cache_hit=False)

    # Eviction can race either validation or reconciliation. Retry the
    # original once, with this shortcut disabled, rather than normalize
    # the vanished derivative or loop on another cache arrival.
    return await _render_music_track(
        track,
        config,
        temp_prefix=temp_prefix,
        context=context,
        cache_write_required=cache_write_required,
        background=background,
        playlist=playlist,
        timing_state=timing_state,
        source_readiness=readiness,
        _reuse_normalized=False,
    )


_RECOVERY_CLIP_SUBDIRS = ("recovery",)


def _pick_recovery_clip(state: StationState) -> Path | None:
    """Pick a packaged continuity clip for recovery ladders."""
    for subdir in _RECOVERY_CLIP_SUBDIRS:
        clip = _pick_canned_clip(subdir, state=state)
        if clip:
            return clip
    return None


async def _recover_local_rotation(state: StationState, config: StationConfig) -> bool:
    """Load operator MP3s into an empty crate without claiming bundled rights."""
    from mammamiradio.playlist.playlist import load_operator_local_tracks, local_source

    music_dir = getattr(config, "music_dir", None)
    if music_dir is None:
        return False
    try:
        # Directory scan runs off the event loop: an empty crate condition can
        # persist for as long as the operator has no music, and this check
        # re-runs on every generation cycle until it does — a blocking scan
        # here would stall concurrent playback/stream coroutines.
        tracks = await asyncio.to_thread(load_operator_local_tracks, config, blocklist=state.blocklist)
    except OSError:
        logger.warning("Could not recover local music from %s", music_dir, exc_info=True)
        return False
    if not tracks:
        return False
    # Re-check right before committing: the scan above ran off the event loop
    # (asyncio.to_thread), so an admin source switch could have repopulated
    # state.playlist while it was in flight. restore_playlist_if_still_empty
    # backs off rather than clobbering a switch that landed in the meantime.
    if not state.restore_playlist_if_still_empty(tracks, local_source(len(tracks))):
        return False
    logger.info("Recovered %d local track(s) into the empty rotation", len(tracks))
    return True


_AUDIBLE_PROVIDER_CLASSES = frozenset({"script_provider", "tts_provider"})


def _attach_runtime_provider_observations(
    segment: Segment,
    state: StationState,
    observation_token: str,
) -> None:
    """Carry only this render's provider truth to listener-audible commit."""
    render_observations = state.take_runtime_provider_observations(observation_token)
    metadata = segment.metadata if isinstance(segment.metadata, dict) else {}
    if metadata.get("rescue") or metadata.get("error") or metadata.get("canned"):
        return
    segment.runtime_provider_observations = {
        provider_class: observation
        for provider_class, observation in render_observations.items()
        if provider_class in _AUDIBLE_PROVIDER_CLASSES or provider_class.startswith("tts:")
    }


async def _queue_continuity_bridge(
    queue_segment: Callable[..., Awaitable[bool]],
    state: StationState,
    config: StationConfig,
    *,
    bridge_type: str,
    bridge_flag: str,
    canned_title: str,
    canned_metadata: dict | None = None,
    music_runway: bool = False,
    starter_catalog_runway: bool = False,
    recovery_needed: Callable[[Segment | None], bool] | None = None,
) -> bool:
    """Queue the best available producer-side continuity bridge.

    Cached music comes FIRST. It is both the better listener experience (a real
    song instead of a canned line in a voice that belongs to neither host) and
    the faster one: the norm-cache payload derives its duration from the sidecar,
    while the packaged clip pays an ffprobe in a worker thread before it can be
    queued. When ``starter_catalog_runway`` is set, a verified starter song sits
    between a cold cache and that clip so a fresh install resumes into music.
    """
    # Re-armed before each rung rather than captured once for the whole ladder.
    # A rung that awaits (the packaged clip pays an ffprobe) must still be
    # discarded if the epoch moved under it — but the rungs BELOW it are fresh
    # work against the new timeline. Capturing once meant a single control
    # action mid-bridge rejected every remaining rung down to the emergency
    # tone, disarming the whole dead-air ladder in one go.
    bridge_continuity_epoch = state.continuity_epoch
    admitting: Segment | None = None

    async def _admit(segment: Segment, **kwargs: Any) -> bool:
        nonlocal admitting
        admitting = segment
        try:
            return await queue_segment(segment, **kwargs)
        finally:
            admitting = None

    def _arm_bridge_rung() -> None:
        nonlocal bridge_continuity_epoch
        bridge_continuity_epoch = state.continuity_epoch

    def _bridge_stale_reason() -> str | None:
        if recovery_needed is not None and not recovery_needed(admitting):
            return GenerationWasteReason.STALE_CONTINUITY
        if state.continuity_epoch == bridge_continuity_epoch:
            return None
        logger.warning(
            "%s bridge discarded after continuity epoch changed captured_epoch=%d current_epoch=%d",
            bridge_type.capitalize(),
            bridge_continuity_epoch,
            state.continuity_epoch,
            extra={
                "bridge_type": bridge_type,
                "captured_continuity_epoch": bridge_continuity_epoch,
                "continuity_epoch": state.continuity_epoch,
            },
        )
        return GenerationWasteReason.STALE_CONTINUITY

    if recovery_needed is not None and not recovery_needed(admitting):
        return False
    _arm_bridge_rung()
    if music_runway and await _queue_norm_cache_bridge_segment(
        _admit,
        state,
        config,
        bridge_type=bridge_type,
        bridge_flag=bridge_flag,
        # Strict: the packaged clip and the emergency tone sit below this call,
        # so re-airing the song currently on air is never the best option here.
        # Without this a one-song warm cache queued that song back-to-back with
        # nothing in between — a worse repeat than the one this rescue avoids.
        allow_recent_repeat=False,
        stale_check=_bridge_stale_reason,
    ):
        _record_bridge_fire(state, bridge_type, "norm_cache")
        return True

    if recovery_needed is not None and not recovery_needed(admitting):
        return False
    _arm_bridge_rung()
    if starter_catalog_runway and await _queue_starter_catalog_bridge_segment(
        _admit,
        state,
        config,
        bridge_type=bridge_type,
        bridge_flag=bridge_flag,
        stale_check=_bridge_stale_reason,
    ):
        _record_bridge_fire(state, bridge_type, "starter_catalog")
        return True

    if recovery_needed is not None and not recovery_needed(admitting):
        return False
    fallback = _pick_recovery_clip(state)
    if fallback:
        _arm_bridge_rung()
        duration_sec = await asyncio.to_thread(_probe_segment_duration, fallback, rescue=True)
        duration_fields = {"duration_ms": round(duration_sec * 1000)} if duration_sec > 0 else {}
        metadata = {
            "type": "banter",
            "canned": True,
            bridge_flag: True,
            "rescue": True,
            "title": canned_title,
            "clip_audio_class": _CLIP_AUDIO_CLASS_UNKNOWN,
            **duration_fields,
        }
        if canned_metadata:
            protected_keys = {"type", "canned", bridge_flag, "rescue", "title", "duration_ms", "clip_audio_class"}
            metadata.update({key: value for key, value in canned_metadata.items() if key not in protected_keys})
        logger.warning("%s bridge: inserting packaged recovery clip", bridge_type.capitalize())
        ok = await _admit(
            Segment(
                type=SegmentType.BANTER,
                path=fallback,
                duration_sec=duration_sec,
                metadata=metadata,
                ephemeral=False,
            ),
            stale_check=_bridge_stale_reason,
        )
        if ok:
            _record_bridge_fire(state, bridge_type, "canned")
            if music_runway:
                # Cause-neutral on purpose. The music-first attempt above already
                # ran, but a False from it covers two different worlds: no
                # eligible cache file at all, AND an eligible file that
                # ``queue_segment`` then refused (bounded queue full, session
                # stopped, blocklist gate). Naming one of them here would be a
                # guess — the clip is queued either way and that is what matters.
                logger.info(
                    "%s bridge: no %s queued behind the canned clip",
                    bridge_type.capitalize(),
                    "music runway" if starter_catalog_runway else "cache music",
                )
            return True
        if state.continuity_epoch == bridge_continuity_epoch:
            # A capacity or admission refusal is still authoritative for this
            # timeline. Only an epoch-stale rung is allowed to re-arm below.
            return False

    # No packaged clip. Retry the cache PERMISSIVELY before the tone: at this
    # depth the only thing left is 2 seconds of emergency tone, so a song the
    # listener heard recently genuinely beats it. Every real caller passes
    # music_runway=True, so gating this rung on `not music_runway` made it dead
    # code and dropped a warm-cache station straight to the tone.
    if recovery_needed is not None and not recovery_needed(admitting):
        return False
    _arm_bridge_rung()
    ok = await _queue_norm_cache_bridge_segment(
        _admit,
        state,
        config,
        bridge_type=bridge_type,
        bridge_flag=bridge_flag,
        allow_recent_repeat=True,
        stale_check=_bridge_stale_reason,
    )
    if ok:
        _record_bridge_fire(state, bridge_type, "norm_cache")
        return ok

    if recovery_needed is not None and not recovery_needed(admitting):
        return False
    tone_path = _DEMO_ASSETS_DIR / "recovery" / "emergency_tone.mp3"
    if not is_approved_packaged_audio_asset(tone_path, assets_root=_DEMO_ASSETS_DIR):
        logger.error("%s bridge: packaged emergency tone is missing or unapproved", bridge_type.capitalize())
        return False
    logger.error(
        "%s bridge: no canned clips or norm cache available — inserting packaged emergency tone",
        bridge_type.capitalize(),
    )
    # Last rung. The tone is the floor between the listener and dead air, so it
    # is armed against the current timeline no matter what happened above it.
    _arm_bridge_rung()
    ok = await _admit(
        Segment(
            type=SegmentType.MUSIC,
            path=tone_path,
            duration_sec=2.0,
            metadata={
                "title": "Station continuity",
                "artist": "",
                "duration_ms": 2000,
                bridge_flag: True,
                "rescue": True,
                "audio_source": "emergency_tone",
                "clip_audio_class": _CLIP_AUDIO_CLASS_UNKNOWN,
            },
            ephemeral=False,
        ),
        stale_check=_bridge_stale_reason,
    )
    if ok:
        _record_bridge_fire(state, bridge_type, "emergency_tone")
    return ok


async def _queue_norm_cache_bridge_segment(
    queue_segment: Callable[..., Awaitable[bool]],
    state: StationState,
    config: StationConfig,
    *,
    bridge_type: str,
    bridge_flag: str,
    allow_recent_repeat: bool,
    stale_check: Callable[[], bool | str | None] | None = None,
) -> bool:
    norm_path = select_norm_cache_rescue(
        config.cache_dir,
        state,
        allow_recent_repeat=allow_recent_repeat,
        require_known_origin=True,
        allow_external_media=external_media_enabled(config.allow_ytdlp),
    )
    if not norm_path:
        return False
    metadata, log_label = _norm_cache_bridge_payload(
        norm_path,
        bridge_flag,
        config.display_station_name,
        bitrate_kbps=config.audio.bitrate,
    )
    metadata["clip_audio_class"] = _CLIP_AUDIO_CLASS_UNKNOWN
    logger.warning(
        "%s bridge: inserting norm-cache bridge: %s",
        bridge_type.capitalize(),
        log_label,
    )
    return await queue_segment(
        Segment(
            type=SegmentType.MUSIC,
            path=norm_path,
            duration_sec=_duration_sec_from_metadata(metadata),
            metadata=metadata,
            ephemeral=False,
        ),
        stale_check=stale_check,
    )


def _starter_catalog_track_still_eligible(
    state: StationState,
    track: Track,
    *,
    captured_source_revision: int,
) -> bool:
    """Return whether a prepared starter candidate may still be admitted.

    Selection happens before verification. Verification awaits, so a ban,
    dedication, source switch, or cycle reservation can land under it. Resume
    and idle bridges must not air that stale choice.
    """
    source = state.playlist_source
    if source is None or source.kind != "starter" or track.source != "starter" or not state.playlist:
        return False
    if state.listener_request_handoff is not None:
        return False
    if captured_source_revision != state.source_revision:
        return False
    track_key = track.normalized_key
    if not any(candidate is track or candidate.normalized_key == track_key for candidate in state.playlist):
        return False
    if song_identity_key_is_blocklisted(normalized_track_key(track), state.blocklist):
        return False
    if state.listener_track_reservations().reserves_track(track):
        return False
    state._sync_starter_cycle()
    return track.cache_key in state.starter_cycle_remaining and track.cache_key not in state.starter_cycle_reserved


def _starter_catalog_runway_segment(state: StationState, rendered: RenderedMusicTrack) -> Segment:
    """Build the listener-facing starter runway without admitting it."""
    track = rendered.track
    source = state.playlist_source
    playlist_index = next((index for index, candidate in enumerate(state.playlist) if candidate is track), -1)
    if playlist_index < 0:
        # Eligibility accepts the same recording by normalized key, because a
        # crate refresh can replace the Track object under the verify await.
        # Resolve the index the same way so the admin can still locate the row.
        track_key = track.normalized_key
        playlist_index = next(
            (index for index, candidate in enumerate(state.playlist) if candidate.normalized_key == track_key),
            -1,
        )
    rationale = generate_track_rationale(track, source=source, listener=state.listener)
    crate = classify_track_crate(track, source)
    return Segment(
        type=SegmentType.MUSIC,
        path=rendered.path,
        duration_sec=(track.duration_ms or 0) / 1000.0,
        metadata={
            "title": track.display,
            "artist": track.artist,
            "title_only": track.title,
            "youtube_id": track.youtube_id,
            "spotify_id": track.spotify_id,
            "album_art": track.album_art,
            "duration_ms": track.duration_ms,
            "provider_track_id": track.provider_track_id,
            "music_attribution": track.attribution.to_dict() if track.attribution else None,
            "rationale": rationale,
            "crate": crate,
            "audio_source": "starter",
            "clip_audio_class": _CLIP_AUDIO_CLASS_COMMERCIAL_MUSIC,
            "playlist_index": playlist_index,
            "source_kind": track.source,
            "heading_id": track.heading_id,
        },
        ephemeral=False,
    )


async def _prepare_starter_catalog_runway(
    state: StationState,
    config: StationConfig,
    *,
    context: str,
) -> PreparedStarterRunway | None:
    """Select and verify one starter song off the event loop without admitting it."""
    source = state.playlist_source
    if source is None or source.kind != "starter" or not state.playlist or state.listener_request_handoff is not None:
        return None

    captured_source_revision = state.source_revision
    source_readiness = state.source_readiness
    # Recovery must not consume an operator/listener pin merely by asking the
    # canonical selector for an automatic starter candidate. This call has no
    # await, so temporarily hiding and restoring the pin is atomic to the event
    # loop and preserves both the value and its ownership revision.
    held_pin = state.pinned_track
    held_pin_revision = state.pinned_track_revision
    try:
        # Listener handoffs are excluded before entering this helper, which is
        # the only selector branch that mutates the supplied queue. The remaining
        # acceptance rules live in StationState and its reservation ledger, so a
        # private empty queue is enough to reuse the canonical selector without
        # widening every continuity-bridge call signature.
        # Restrict this rung to starter media even when the
        # global weighted selector would prefer the operator's local base.
        if held_pin is not None:
            state.pinned_track = None
        try:
            track = _select_accepted_music_track(state, config, asyncio.Queue(), restrict_to_source="starter")
        finally:
            if held_pin is not None:
                state.pinned_track = held_pin
                state.pinned_track_revision = held_pin_revision
    except StarterCycleReservationPendingError:
        logger.info("%s: starter cycle is waiting for queued reservations", context)
        return None
    except RuntimeError:
        logger.info("%s: no starter-catalog track is currently eligible", context)
        return None
    if track is None or track.source != "starter":
        return None

    try:
        rendered = await _render_music_track(
            track,
            config,
            temp_prefix="starter_bridge",
            context=context,
            playlist=state.playlist,
            source_readiness=source_readiness,
        )
    except Exception:
        source_readiness.mark_failure(track.source, "A starter track could not be verified for recovery")
        logger.warning(
            "%s: starter-catalog verification failed for %s",
            context,
            track.display,
            exc_info=True,
        )
        return None
    if rendered is None:
        source_readiness.mark_failure(track.source, "A starter track could not be prepared for recovery")
        return None
    if not _starter_catalog_track_still_eligible(
        state,
        track,
        captured_source_revision=captured_source_revision,
    ):
        logger.info("%s: starter-catalog candidate became ineligible before admission", context)
        return None
    return PreparedStarterRunway(
        segment=_starter_catalog_runway_segment(state, rendered),
        track=track,
        rendered=rendered,
    )


async def _queue_starter_catalog_bridge_segment(
    queue_segment: Callable[..., Awaitable[bool]],
    state: StationState,
    config: StationConfig,
    *,
    bridge_type: str,
    bridge_flag: str,
    stale_check: Callable[[], bool | str | None] | None = None,
) -> bool:
    """Queue one verified starter song when a continuity bridge cannot see cache music."""
    try:
        prepared = await _prepare_starter_catalog_runway(state, config, context=f"{bridge_type} bridge")
    except Exception:
        # The canned clip and the emergency tone sit below this rung in
        # ``_queue_continuity_bridge``. An unexpected raise from selection,
        # rationale, crate classification, or manifest resolution must fall
        # through to them rather than escape the ladder: a malformed starter row
        # is not a reason for a drain or an idle wake to end in silence.
        logger.warning(
            "%s bridge: starter-catalog preparation failed; continuing down the ladder",
            bridge_type.capitalize(),
            exc_info=True,
        )
        return False
    if prepared is None:
        return False
    segment = prepared.segment
    track = prepared.track
    segment.metadata[bridge_flag] = True
    captured_playlist_revision = state.playlist_revision
    captured_source_revision = state.source_revision

    def _starter_stale_reason() -> bool | str | None:
        if stale_check is not None:
            verdict = stale_check()
            if verdict:
                return verdict
        if captured_source_revision != state.source_revision:
            return GenerationWasteReason.STALE_SOURCE
        if captured_playlist_revision != state.playlist_revision and _music_segment_left_rotation(state, segment):
            return GenerationWasteReason.STALE_PLAYLIST
        return None

    logger.warning(
        "%s bridge: inserting verified starter-catalog runway: %s",
        bridge_type.capitalize(),
        track.display,
    )
    queued = await queue_segment(
        segment,
        shadow_entry=_queue_shadow_entry(segment),
        stale_check=_starter_stale_reason,
        admission_callback=partial(_reserve_music_segment, state, track),
    )
    if not queued:
        return False

    state.source_readiness.mark_playable(track.source)
    _arm_accepted_heading_announcement(state, track)
    state.after_music(track)
    _remember_rendered_music(prepared.rendered, state)
    return True


def _verify_queued_audio(path: Path, kind: SegmentType, track: Track | None, audio: AudioSection) -> bool:
    if track is not None and track.source == "starter":
        from mammamiradio.media.starter import resolve_starter_track

        if resolve_starter_track(track).path != path:
            return False
    elif _is_packaged_asset(path):
        if not is_approved_spoken_asset(path, assets_root=_DEMO_ASSETS_DIR):
            return False
    else:
        validate_segment_audio(path, kind)

    frames = 0
    with path.open("rb") as source:
        _skip_id3_and_xing_header(source)
        while header := source.read(4):
            layout = _parse_mpeg1_l3_header(header)
            if layout is None or layout[1] != audio.sample_rate:
                return False
            channels = 1 if header[3] >> 6 == 3 else 2
            if channels != audio.channels or mpeg1_l3_bitrate_kbps(header) != audio.bitrate:
                return False
            payload_size = layout[0] - len(header)
            if len(source.read(payload_size)) != payload_size:
                return False
            frames += 1
    return frames >= 2


async def _queued_programme_ready(queue: asyncio.Queue[Segment], state: StationState, config: StationConfig) -> bool:
    """Verify the next programme item without claiming playback or consuming its reservation."""
    from mammamiradio.web.streamer import _segment_is_immediately_playable

    def _head() -> Segment | None:
        return next(iter(getattr(queue, "_queue", ())), None)

    head = _head()
    if not isinstance(head, Segment) or state.session_stopped:
        return False
    try:
        path, kind, guard = head.path, head.type, head.playback_start_callback
        track = None
        if kind is SegmentType.MUSIC:
            if (
                not isinstance(guard, _MusicPlaybackAdmission)
                or guard.provider_start is not None
                or guard.state is not state
            ):
                return False
            track = state.music_admission_reservations.get(guard.reservation_id)
            if track is None or track.source == "jamendo":
                return False
        elif guard is not None and not isinstance(guard, _PackagedAdPlaybackCheck):
            return False
        if not _segment_is_immediately_playable(state, head):
            return False
        before = path.stat()
        async with asyncio.timeout(1.0):
            verified = await asyncio.to_thread(_verify_queued_audio, path, kind, track, config.audio)
        if isinstance(guard, _MusicPlaybackAdmission) and (
            state.music_admission_reservations.get(guard.reservation_id) is not track
            or guard.reservation_id != head.metadata.get("queue_id")
            or guard.reservation_id != head.metadata.get("music_reservation_id")
            or track is None
            or segment_track_key(head) != normalized_track_key(track)
        ):
            return False
        return (
            verified
            and not state.session_stopped
            and _head() is head
            and head.type is kind
            and head.path == path
            and path.stat().st_ctime_ns == before.st_ctime_ns
            and not is_fallback_active(head.metadata)
            and "error" not in head.metadata
            and not head.handoff_id
            and math.isfinite(head.duration_sec)
            and head.duration_sec > 0
            and head.playback_start_callback is guard
            and (not isinstance(guard, _PackagedAdPlaybackCheck) or guard.is_current())
            and _segment_is_immediately_playable(state, head)
            and _home_context_generation_is_current(state, config, head)
        )
    except Exception:
        logger.debug("Could not verify queued programme after voice failure", exc_info=True)
        return False


async def _producer_error_recovery_segment(
    state: StationState, config: StationConfig, *, excluded_paths: tuple[Path, ...] = ()
) -> Segment | None:
    """Build the best non-silent segment for broad producer exception recovery."""
    fallback_path = _pick_recovery_clip(state)
    if fallback_path:
        duration_sec = await asyncio.to_thread(_probe_segment_duration, fallback_path, rescue=True)
        duration_fields = {"duration_ms": round(duration_sec * 1000)} if duration_sec > 0 else {}
        logger.info("Error recovery: using packaged recovery clip")
        return Segment(
            type=SegmentType.BANTER,
            path=fallback_path,
            duration_sec=duration_sec,
            metadata={
                "type": "banter",
                "canned": True,
                "error_recovery": True,
                "rescue": True,
                "title": "Station continuity",
                "clip_audio_class": _CLIP_AUDIO_CLASS_UNKNOWN,
                **duration_fields,
            },
            ephemeral=False,
        )

    # Permissive on purpose: the rung directly below this one is
    # _blocklist_safe_last_music, which recycles the last-known-good song — a
    # guaranteed 100% repeat. Refusing a recent cache pick here would trade a
    # possibly-different song for a certainly-identical one.
    norm_path = select_norm_cache_rescue(
        config.cache_dir,
        state,
        allow_recent_repeat=True,
        require_known_origin=True,
        allow_external_media=external_media_enabled(config.allow_ytdlp),
        excluded_paths=excluded_paths,
    )
    if norm_path:
        metadata, log_label = _norm_cache_bridge_payload(norm_path, "error_recovery", config.display_station_name)
        metadata["clip_audio_class"] = _CLIP_AUDIO_CLASS_UNKNOWN
        logger.warning("Error recovery: using norm-cache rescue instead of silence: %s", log_label)
        return Segment(
            type=SegmentType.MUSIC,
            path=norm_path,
            duration_sec=_duration_sec_from_metadata(metadata),
            metadata=metadata,
            ephemeral=False,
        )

    last_good_payload = _blocklist_safe_last_music(state, purpose="error recovery")
    if last_good_payload is not None and last_good_payload.path in excluded_paths:
        last_good_payload = None
    last_good = last_good_payload.path if last_good_payload is not None else None
    last_good_title = ""
    last_good_artist = ""
    if last_good_payload is not None:
        last_good_meta = last_good_payload.metadata
        last_good_raw_title = str(last_good_meta.get("title") or "").strip()
        last_good_raw_artist = str(last_good_meta.get("artist") or "").strip()
        if last_good_raw_title:
            last_good_title = strip_foreign_station_name(
                last_good_raw_title, config.display_station_name, prefix_only=True
            )
        else:
            last_good_title = last_good_payload.path.name
        last_good_artist = strip_foreign_station_name(last_good_raw_artist, config.display_station_name)
    if last_good:
        duration_sec = await asyncio.to_thread(_probe_segment_duration, last_good, rescue=True)
        logger.warning(
            "Error recovery: no packaged recovery clips or norm cache — recycling last-known-good music: %s",
            last_good.name,
        )
        return Segment(
            type=SegmentType.MUSIC,
            path=last_good,
            duration_sec=duration_sec,
            metadata={
                "type": "music",
                "recycled": True,
                "error_recovery": True,
                "rescue": True,
                "title": last_good_title or last_good.name,
                "artist": last_good_artist,
                "title_only": last_good_title or last_good.name,
                "audio_source": "last_known_good",
                "clip_audio_class": _CLIP_AUDIO_CLASS_UNKNOWN,
            },
            ephemeral=False,
        )

    try:
        logger.warning(
            "No packaged recovery clips, norm cache, or last-known-good music available — inserting recovery sweeper"
        )
        return await asyncio.wait_for(
            _build_recovery_sweeper_segment(config, state),
            timeout=RECOVERY_SWEEPER_TIMEOUT_SECONDS,
        )
    except Exception as sweeper_err:
        logger.warning("Recovery sweeper failed — inserting emergency tone: %s", sweeper_err)

    tone_path = _DEMO_ASSETS_DIR / "recovery" / "emergency_tone.mp3"
    logger.error(
        "No packaged recovery clips, norm cache, or recovery sweeper available — inserting packaged emergency tone"
    )
    if not is_approved_packaged_audio_asset(tone_path, assets_root=_DEMO_ASSETS_DIR):
        logger.error("Packaged emergency tone recovery asset is missing or unapproved")
        return None
    return Segment(
        type=SegmentType.MUSIC,
        path=tone_path,
        duration_sec=2.0,
        metadata={
            "title": "Station continuity",
            "artist": "",
            "duration_ms": 2000,
            "error_recovery": True,
            "rescue": True,
            "audio_source": "emergency_tone",
            "clip_audio_class": _CLIP_AUDIO_CLASS_UNKNOWN,
        },
        ephemeral=False,
    )


async def _queue_drain_recovery_bridge(
    queue_segment: Callable[..., Awaitable[bool]],
    state: StationState,
    config: StationConfig,
    *,
    recovery_needed: Callable[[Segment | None], bool] | None = None,
) -> bool:
    """Queue a drain bridge with cache or verified starter music runway."""
    return await _queue_continuity_bridge(
        queue_segment,
        state,
        config,
        bridge_type="drain",
        bridge_flag="queue_drain_recovery",
        canned_title="Station continuity",
        music_runway=True,
        starter_catalog_runway=True,
        recovery_needed=recovery_needed,
    )


def _banter_hosts(script: list[dict] | None, host_order: list[str] | None = None) -> list[str]:
    """Unique host names that speak in a BANTER script.

    Derived from the script's per-line ``host`` fields, so a host who is on the
    roster but silent in this exchange is never listed. ``host_order`` pins the
    order to the config host list, so adjacent segments show the same canonical
    ordering regardless of which host the LLM chose to open with.
    """
    hosts: list[str] = []
    for line in script or []:
        name = (line or {}).get("host", "").strip() if isinstance(line, dict) else ""
        if name and name not in hosts:
            hosts.append(name)
    if hosts and host_order:
        rank = {h: i for i, h in enumerate(host_order)}
        hosts.sort(key=lambda h: rank.get(h, len(host_order)))
    return hosts


def _banter_title(script: list[dict] | None, *, canned: bool, host_order: list[str] | None = None) -> str:
    """Produce a user-facing label for a BANTER segment.

    Prefers unique host names from the script (joined with ' & '). Falls back
    to "Pre-recorded banter" when the audio came from a canned clip with no
    script attached, and finally to a generic label. The goal is that queue
    rows never render a bare "banter" type name to operators or listeners.
    """
    if canned:
        return "Pre-recorded banter"
    hosts = _banter_hosts(script, host_order)
    if hosts:
        return " & ".join(hosts[:2])
    return "Banter"


def _expected_banter_duration_sec(texts: list[str]) -> float | None:
    """Conservative floor for generated multi-line host exchanges."""
    if len(texts) <= 1:
        return None
    word_count = sum(len(re.findall(r"\w+", text)) for text in texts)
    return 0.8 * max(len(texts) * 2.0, word_count * 0.22)


def _ad_title(brands: list[str] | None) -> str:
    """Produce a user-facing label for an AD break.

    One brand → brand name. Multiple brands → "BrandA +N more". Empty list
    falls back to "Ad break" so the row never shows the bare "ad" type.
    """
    clean = [b.strip() for b in (brands or []) if b and b.strip()]
    if not clean:
        return "Ad break"
    if len(clean) == 1:
        return f"Ad: {clean[0]}"
    return f"Ad: {clean[0]} +{len(clean) - 1} more"


async def _record_motif(state: StationState, track, config=None, *, listen_duration_s: float | None = None) -> None:
    """Record a completed streamed track in persona memory and play history."""
    persona_store = getattr(state, "persona_store", None)
    if not persona_store:
        return
    try:
        await persona_store.record_motif(track.artist, track.title)
        # Also record to play_history for cross-session anthem/skip detection
        yt_id = getattr(track, "youtube_id", "") or ""
        if yt_id:
            await persona_store.record_play(
                yt_id,
                persona_store._session_id,
                skipped=False,
                listen_duration_s=listen_duration_s,
            )
            if config:
                from mammamiradio.playlist.song_cues import detect_anthem

                db_path = config.cache_dir / "mammamiradio.db"
                persona_cfg = getattr(config, "persona", None)
                anthem_t = persona_cfg.anthem_threshold if persona_cfg else 3
                await detect_anthem(db_path, yt_id, threshold=anthem_t)
    except Exception:
        logger.warning("Failed to record motif", exc_info=True)


def _sync_listener_session_persona(state: StationState) -> None:
    """Schedule the pending station-epoch persona receipt off the hub edge.

    Hub membership changes are synchronous and must stay free of SQLite I/O.
    The producer owns this bounded fire-and-forget task; a failed commit leaves
    the epoch pending so a later producer boundary retries it.
    """
    persona_store = getattr(state, "persona_store", None)
    if not persona_store:
        return
    tasks = getattr(state, "listener_session_tasks", None)
    if tasks is None:
        tasks = set()
        state.listener_session_tasks = tasks
    for task in list(tasks):
        if task.done():
            tasks.discard(task)

    session_state = state.listener_session
    if tasks:
        return
    now = session_state.monotonic_now()
    if now < float(getattr(state, "listener_session_persona_retry_at", 0.0) or 0.0):
        return

    epoch = session_state.oldest_pending_persona_epoch
    if epoch is None:
        return
    session_id = persona_session_id(epoch)

    def _schedule_retry() -> None:
        attempts = min(int(getattr(state, "listener_session_persona_retry_attempts", 0) or 0) + 1, 16)
        state.listener_session_persona_retry_attempts = attempts
        state.listener_session_persona_retry_at = session_state.monotonic_now() + min(60.0, 2.0 ** (attempts - 1))

    async def _commit() -> None:
        try:
            committed = await persona_store.start_session(session_id)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Listener session receipt task failed (%s)", session_id)
            _schedule_retry()
            return
        if committed:
            session_state.mark_persona_recorded(epoch)
            state.listener_session_persona_retry_attempts = 0
            state.listener_session_persona_retry_at = 0.0
            logger.info("Listener session persona receipt acknowledged (epoch=%d)", epoch)
        elif not committed:
            _schedule_retry()
            logger.warning("Listener session persona receipt pending retry (epoch=%d)", epoch)

    task = asyncio.create_task(_commit())
    tasks.add(task)
    task.add_done_callback(tasks.discard)


def _abandon_unowned_companionship_attempt(state: StationState) -> bool:
    """Settle a producer-owned claim that never became an admitted segment."""

    session = state.listener_session
    if session.companionship_cue_state is not ListenerSessionCueState.ATTEMPTED:
        return False
    return session.abandon_companionship(session.epoch)


def _companionship_banter_eligible(
    state: StationState,
    *,
    natural_banter: bool,
    chaos_subtype: ChaosSubtype | None,
    is_operator_forced: bool,
    prompt_fact: PromptFact | None,
    script_llm_available: bool,
    special_mode_active: bool = False,
) -> bool:
    """Return whether this is a plain naturally scheduled ambient break."""

    if (
        not natural_banter
        or chaos_subtype is not None
        or is_operator_forced
        or not script_llm_available
        or special_mode_active
    ):
        return False
    if prompt_fact is not None:
        return False
    if (
        state.ha_pending_directive
        or state.pending_requests
        or state.heading_pending_announcement
        or state.ha_running_gag
        or state.operator_force_pending is not None
    ):
        return False
    campaign = state.release_campaign
    if campaign is not None and bool(getattr(campaign, "enabled", False)):
        try:
            if campaign.is_due():
                return False
        except Exception:
            return False
    return True


def _companionship_metadata_for_generated_banter(
    state: StationState,
    claim: ListenerSessionCueClaim | None,
    commit: object | None,
) -> dict[str, str | int]:
    """Transfer a valid generated cue claim onto its eventual Segment."""

    if claim is None:
        return {}
    marker = getattr(commit, "companionship", None)
    marker_bucket = getattr(marker, "duration_bucket", None)
    session = state.listener_session
    if (
        marker_bucket != claim.prompt_context.duration_bucket
        or session.epoch != claim.epoch
        or session.active_count <= 0
        or session.companionship_cue_state is not ListenerSessionCueState.ATTEMPTED
    ):
        session.abandon_companionship(claim.epoch)
        return {}
    return {
        "listener_session_epoch": claim.epoch,
        "listener_session_cue": "companionship",
    }


def _companionship_admission_stale_reason(state: StationState, segment: Segment | None) -> str | None:
    """Fence an attempted cue at every producer admission check."""

    if segment is None or not isinstance(segment.metadata, dict):
        return None
    if segment.metadata.get("listener_session_cue") != "companionship":
        return None
    epoch = segment.metadata.get("listener_session_epoch")
    session = state.listener_session
    if (
        not isinstance(epoch, int)
        or isinstance(epoch, bool)
        or epoch != session.epoch
        or session.active_count <= 0
        or session.companionship_cue_state is not ListenerSessionCueState.ATTEMPTED
    ):
        return GenerationWasteReason.LISTENER_SESSION_STALE
    return None


def _mark_companionship_segment_queued(state: StationState, segment: Segment) -> None:
    """Commit QUEUED synchronously inside the queue-admission boundary."""

    metadata = segment.metadata if isinstance(segment.metadata, dict) else {}
    if metadata.get("listener_session_cue") != "companionship":
        return
    epoch = metadata.get("listener_session_epoch")
    if (
        not isinstance(epoch, int)
        or isinstance(epoch, bool)
        or not state.listener_session.mark_companionship_queued(epoch)
    ):
        raise RuntimeError("companionship cue admission lost its listener-session claim")


async def _consume_queued_banter_milestone(state: StationState, commit: object | None) -> None:
    """Persist a milestone only after the truth-safe banter enters the queue."""

    consume_milestone = getattr(commit, "consume_queued_milestone", None)
    if callable(consume_milestone):
        await consume_milestone(state)


def _dialogue_line_text(line: DialogueLine | tuple[HostPersonality, str]) -> str:
    """Return canonical spoken text from new lines and legacy test fixtures."""
    return line.text if isinstance(line, DialogueLine) else line[1]


def _as_dialogue_lines(lines: Sequence[DialogueLine | tuple[HostPersonality, str]]) -> list[DialogueLine]:
    """Normalize legacy pairs while preserving clean text and semantic delivery.

    The producer remains compatible with test/mocked writers that still return
    pairs. Real scriptwriter output is already ``DialogueLine``.
    """
    return [line if isinstance(line, DialogueLine) else DialogueLine(line[0], line[1]) for line in lines]


def _neutral_dialogue_lines(lines: Sequence[DialogueLine | tuple[HostPersonality, str]]) -> list[DialogueLine]:
    """Drop performance direction when copy is repaired or replaced for safety."""
    return [
        DialogueLine(line.host, line.text) if isinstance(line, DialogueLine) else DialogueLine(*line) for line in lines
    ]


async def _listener_truth_guard(
    state: StationState,
    config: StationConfig,
    lines: Sequence[DialogueLine | tuple[HostPersonality, str]],
    *,
    transition_text: str | None = None,
    playback_tracks: tuple[Track, ...] | None = None,
) -> tuple[list[DialogueLine], str | None, bool, bool]:
    """Validate the final spoken copy and perform one bounded repair.

    Returns ``(lines, transition, changed, transition_replaced)``.  The check is
    deliberately after transition and banter assembly, immediately before TTS.
    """
    dialogue_lines = _as_dialogue_lines(lines)
    assembled = ([transition_text] if transition_text is not None else []) + [line.text for line in dialogue_lines]
    return_authority = state.last_banter_return_authority
    unsafe_without_authority = contains_unsafe_listener_claims(assembled)
    if not contains_unsafe_listener_claims(assembled, return_authority=return_authority):
        if not unsafe_without_authority:
            state.last_banter_return_authority = None
        return dialogue_lines, transition_text, False, False

    logger.warning("Discarding listener-arrival wording at final banter boundary; attempting one repair")
    # No deferred state from the rejected exchange may travel with the repair.
    state.pending_verbal_gag = None
    state.last_banter_home_fact = None
    state.last_banter_return_authority = None
    # The rejected exchange's line accounting describes copy that is about to be
    # thrown away; leaving it set would attach it to the repair's ledger row.
    state.last_banter_line_loss = None
    repaired_lines = await _sw.repair_banter_without_listener_context(state, config, playback_tracks=playback_tracks)
    if repaired_lines is None or contains_unsafe_listener_claims(_dialogue_line_text(line) for line in repaired_lines):
        logger.error("Listener-truth repair remained unsafe; abandoning generated banter")
        repaired_lines = _sw._banter_fallback_pools(config)[0]
    else:
        # A replacement exchange must never inherit a theatrical cue from the
        # rejected one, even if a mocked/legacy repair source supplied it.
        repaired_lines = _neutral_dialogue_lines(repaired_lines)

    repaired_transition = transition_text
    transition_replaced = False
    if repaired_transition is not None and contains_unsafe_listener_claims(repaired_transition):
        repaired_transition = _sw.listener_truth_safe_transition_text(config, "banter")
        transition_replaced = True

    final_texts = ([repaired_transition] if repaired_transition is not None else []) + [
        _dialogue_line_text(line) for line in repaired_lines
    ]
    if contains_unsafe_listener_claims(final_texts):
        # This is a deterministic last fence, not another generation attempt.
        repaired_lines = _sw._banter_fallback_pools(config)[0]
        if repaired_transition is not None:
            repaired_transition = _sw.listener_truth_safe_transition_text(config, "banter")
            transition_replaced = True
    return repaired_lines, repaired_transition, True, transition_replaced


# Global cooldown for interrupt firing — kept separate from per-entity
# spec.cooldown so a timer configured with cooldown=300 doesn't suppress a
# different timer's interrupt for 5 minutes.
_GLOBAL_INTERRUPT_COOLDOWN_SECONDS = 60
InterruptFireOutcome = Literal["fired", "cooldown", "bridge_unavailable", "queue_drain_failed"]


def _interrupt_fire_result(
    outcome: InterruptFireOutcome,
    *,
    return_outcome: bool,
) -> bool | InterruptFireOutcome:
    return outcome if return_outcome else outcome == "fired"


def _mark_moment_dropped(state: StationState, moment_id: str, reason: str, context: str) -> None:
    """Best-effort receipt demotion; never lets receipt bookkeeping affect audio."""
    if not moment_id or state.moment_store is None:
        return
    try:
        state.moment_store.mark_dropped(moment_id, reason)
    except Exception:  # pragma: no cover - receipts must never break production
        logger.debug("Moment receipt %s drop failed", context, exc_info=True)


def _drop_segment_moment_receipts(state: StationState, segment: Segment, reason: str, context: str) -> None:
    metadata = segment.metadata if isinstance(segment.metadata, dict) else {}
    for key in ("ritual_moment_id", "gag_moment_id"):
        moment_id = str(metadata.get(key) or "")
        if (
            key == "ritual_moment_id"
            and state.urgent_interrupt_force_next_revision is not None
            and moment_id == state.ha_pending_directive_moment_id
        ):
            # A pre-admission urgent render may be stale while its lifecycle is
            # still live. Preserve the elected receipt for the retry that keeps
            # the same directive; terminal controls clear the owner first and
            # therefore still demote their discarded segment normally.
            continue
        _mark_moment_dropped(state, moment_id, reason, f"{context}:{key}")


# Legacy process-local cache used only by ``_latest_music_file`` as a tmp-directory
# scan shortcut. The post-admission writers ``_remember_rendered_music`` and
# ``_remember_enqueued`` intentionally keep it synchronized with
# ``StationState.last_music_file``. Recovery and speech-bed selection must read only
# the state-scoped value so a replacement station cannot inherit another's audio.
_last_music_file: Path | None = None

_MUSIC_TYPES = {SegmentType.MUSIC}


def _set_last_music_file(path: Path) -> None:
    """Update the cached last music file (called after each music segment)."""
    global _last_music_file
    _last_music_file = path


def _remember_rendered_music(rendered: RenderedMusicTrack, state: StationState) -> None:
    """Remember a playable music path, even if cache copy failed."""
    if rendered.track.source in {"jamendo", "starter"}:
        # Transient provider audio must never become rescue/bed state. Starter
        # artifacts also air directly under their manifest modification notice,
        # so they are not reused to generate talk beds or cached derivatives.
        return
    path = rendered.cache_path if rendered.cache_path.exists() else rendered.path
    _set_last_music_file(path)
    state.last_music_file = path
    duration_sec = max(0.0, float(rendered.track.duration_ms or 0) / 1000)
    if duration_sec > 0:
        state.immediate_audio_index[path] = duration_sec


def _adjacency_type_for(segment: Segment) -> SegmentType | None:
    """The tail-adjacency classification of a queued segment — the SINGLE rule shared by the
    enqueue funnel, the air-next tail recompute, and the producer-start seed.

    Returns ``None`` for a continuity BREAK — a failed render, synthetic
    emergency tone, or direct-only starter/Jamendo artifact — so later speech
    cannot reuse stale music across a segment whose bytes may not enter beds or
    transitions. Otherwise returns the segment's real type.
    """
    if "error" in segment.metadata:
        return None
    if segment.type == SegmentType.MUSIC and segment.metadata.get("audio_source") == "emergency_tone":
        return None
    if _is_direct_attributed_music(segment):
        return None
    return segment.type


def _seed_adjacency_type(
    queue: asyncio.Queue[Segment], state: StationState, inferred: SegmentType | None
) -> SegmentType | None:
    """Startup value for ``last_enqueued_type``, applying the same continuity-break rule as the
    funnel on BOTH inference paths: a queued tail (inspect the segment) and the
    now-streaming/current-track inference (inspect ``now_streaming.metadata``). A
    tone, error, or direct-only music artifact is not an adjacent reusable song,
    so it must not let a stale ``last_music_file`` bleed under the first speech
    segment after a restart (#641).
    """
    queued = list(getattr(queue, "_queue", ()))
    if queued:
        return _adjacency_type_for(queued[-1])
    now_meta = state.now_streaming.get("metadata") or {}
    if (
        "error" in now_meta
        or now_meta.get("audio_source") == "emergency_tone"
        or (inferred is SegmentType.MUSIC and _is_direct_attributed_music_metadata(now_meta))
    ):
        return None
    return inferred


def _remember_enqueued(state: StationState, segment: Segment, source_path: Path) -> None:
    """Record the program-order tail and safe music-recovery candidates.

    Two pieces of state are maintained here at the single enqueue chokepoint:

    * ``last_enqueued_type`` — the type of the segment now at the queue tail, used for
      safe transition-sting decisions and compatibility diagnostics.
    * ``last_music_file`` — a CLEAN recovery candidate for rescue & recycled fills.
      Normally-rendered music records it in
      the music ``success_callback`` (after a successful queue commit), via
      ``_remember_rendered_music``, using the clean render path — never the sting-merged /
      FM-baked aired path.
      The funnel must not overwrite that value at enqueue time with ``segment.path``.
      Rescue & recycled fills never run ``_remember_rendered_music`` and are queued before
      the sting stage, so the funnel is the only place that records their clean recovery
      source — ``source_path`` is their pre-egress path.

    Front-insert is intentionally excluded by the caller: air-next changes head order, while
    tail classification follows normal tail appends. A continuity-break fill (recovery audio
    or the emergency tone) resolves to ``None`` via ``_adjacency_type_for``.
    ``prev_seg_type`` uses the same classifier at queue-time updates so transition
    stingers do not treat a rescue tone as real music either.
    """
    adj = _adjacency_type_for(segment)
    state.last_enqueued_type = adj
    if _is_direct_attributed_music(segment):
        # Jamendo is transient-only. Starter audio plays directly from its
        # canonical package path and must not become an unverified reuse index.
        return
    if (
        adj == SegmentType.MUSIC
        and (segment.metadata.get("rescue") or segment.metadata.get("recycled"))
        and source_path.exists()
    ):
        state.last_music_file = source_path
        _set_last_music_file(source_path)
    if adj == SegmentType.MUSIC and source_path.exists() and segment.duration_sec > 0:
        state.immediate_audio_index[source_path] = float(segment.duration_sec)


def _release_campaign_should_force_first_banter(state: StationState) -> bool:
    campaign = getattr(state, "release_campaign", None)
    if campaign is None:
        return False
    ledger = getattr(campaign, "ledger", None)
    if ledger is None or getattr(ledger, "aired_count", 0) > 0:
        return False
    if state.ha_pending_directive:
        return False
    try:
        return bool(campaign.is_due())
    except Exception:
        logger.warning("Release campaign due check failed", exc_info=True)
        return False


def _release_beat_commit_from_banter(commit):
    return getattr(commit, "release_beat", None)


def _release_beat_metadata_from_commit(commit) -> dict:
    release_commit = _release_beat_commit_from_banter(commit)
    if release_commit is None:
        return {}
    try:
        return release_commit.segment_metadata()
    except Exception:
        logger.warning("Release beat metadata extraction failed", exc_info=True)
        return {}


def _memory_extraction_metadata_from_commit(commit, script_lines: list[dict]) -> dict:
    memory_commit = getattr(commit, "memory_extraction", None)
    if memory_commit is None:
        return {}
    try:
        final_commit = replace(
            memory_commit,
            script_lines=[dict(line) for line in script_lines if isinstance(line, dict)],
        )
        payload = final_commit.to_metadata()
        if not payload.get("script_lines"):
            return {}
        return {"memory_extraction": payload}
    except Exception:
        logger.warning("Memory extraction metadata extraction failed", exc_info=True)
        return {}


def _abandon_banter_commit(state: StationState, commit) -> None:
    """Restore listener and release-beat state owned by rejected banter."""

    # Listener request planning may synchronously claim the song pin before a
    # slow LLM/TTS/egress render. Any path that abandons the rendered banter must
    # restore that marker as well as the release-beat attempt, otherwise the next
    # truthful request plan believes the rejected dedication already owns a pin.
    try:
        _sw.abandon_listener_request_plan(commit, state)
    except Exception:
        logger.warning("Listener request plan restore failed", exc_info=True)

    release_commit = _release_beat_commit_from_banter(commit)
    if release_commit is None:
        return
    try:
        release_commit.abandon(state)
    except Exception:
        logger.warning("Release beat attempt restore failed", exc_info=True)


def _listener_request_plan_stale_reason(state: StationState, commit: object) -> str | None:
    """Fence generated listener copy against a changed outcome or matched pin."""

    try:
        if _sw.listener_request_plan_is_current(commit, state):
            return None
    except Exception:
        # A validation failure must fail closed: stale listener promises are a
        # worse broadcast outcome than regenerating one banter segment.
        logger.warning("Listener request plan validation failed", exc_info=True)
    return GenerationWasteReason.EGRESS_STALE


def _release_campaign_abandon_in_flight(state: StationState) -> None:
    """Commit-free safety net: un-strand a begun-but-never-queued release beat.

    Covers producer paths that raise after begin_attempt() but before enqueue
    where no commit object survives (e.g. a sibling task failing inside the
    transition+banter asyncio.gather). Only touches QUEUED_ATTEMPT.
    """
    campaign = getattr(state, "release_campaign", None)
    if campaign is None:
        return
    try:
        campaign.abandon_in_flight()
    except Exception:
        logger.warning("Release campaign in-flight abandon failed", exc_info=True)


def _schedule_restart_handoff_spool(state: StationState, config: StationConfig, segment: Segment) -> None:
    if segment.type is not SegmentType.MUSIC:
        return
    # A reserved handoff head is intentionally only the streamed first part of
    # a song. Restart recovery must retain the original full item (spooled at
    # ordinary admission), never overwrite that manifest with a truncated head
    # whose private successor cannot survive a restart.
    if segment.handoff_id:
        return
    metadata = segment.metadata if isinstance(segment.metadata, dict) else {}
    source_kind = str(metadata.get("source_kind") or "").strip().casefold()
    if source_kind in {"jamendo", "starter"} or metadata.get("audio_source") == "jamendo":
        return
    if source_kind not in {"classic", "local", "youtube"}:
        return
    if source_kind in {"classic", "youtube"} and not external_media_enabled(config.allow_ytdlp):
        return
    if metadata.get("youtube_id"):
        duration_sec = (
            segment.duration_sec
            if segment.duration_sec and segment.duration_sec > 0
            else _duration_sec_from_metadata(metadata)
        )
        track = Track(
            title=str(metadata.get("title_only") or metadata.get("title") or "Music"),
            artist=str(metadata.get("artist") or ""),
            duration_ms=round(duration_sec * 1000) if duration_sec > 0 else 0,
            youtube_id=str(metadata.get("youtube_id") or ""),
            album_art=str(metadata.get("album_art") or ""),
            source="youtube",
        )
        verdict = classify_youtube_candidate(
            track,
            [candidate for candidate in state.playlist if candidate.cache_key != track.cache_key],
            config.pacing,
            actual_duration_sec=duration_sec if duration_sec > 0 else None,
        )
        if not verdict.accepted:
            logger.info(
                "Skipping restart handoff spool for held music segment: %s (%s)",
                track.display,
                verdict.reason,
            )
            return
    try:
        candidate = RestartHandoffCandidate.from_segment(segment)
    except Exception:
        logger.debug("Restart handoff candidate creation failed", exc_info=True)
        return
    tasks = getattr(state, "_restart_handoff_tasks", None)
    if tasks is None:
        tasks = set()
        state._restart_handoff_tasks = tasks
    # Snapshot the still-admitted handoff files on the loop and protect them from
    # the spool prune — the background write replaces the manifest with this one
    # candidate, and the prune would otherwise delete startup-admitted files that
    # are still sitting unplayed in the live queue (dead air on the cold open).
    protected = frozenset(getattr(state, "restart_handoff_admitted_paths", None) or ())
    task = asyncio.create_task(
        asyncio.to_thread(
            try_write_restart_handoff_spool,
            config.cache_dir,
            [candidate],
            blocklist=state.blocklist,
            clear_when_empty=bool(metadata.get(LISTENER_REQUEST_HANDOFF_ADMITTED_KEY)),
            protected_paths=protected,
        )
    )
    tasks.add(task)
    task.add_done_callback(tasks.discard)


def _latest_music_file(tmp_dir: Path) -> Path | None:
    """Return the most recently written music_*.mp3, using cached path when available."""
    if _last_music_file and _last_music_file.exists():
        return _last_music_file
    # Fallback: scan directory (only on first call or after cache invalidation)
    files = list(tmp_dir.glob("music_*.mp3"))
    if not files:
        return None
    return max(files, key=lambda p: p.stat().st_mtime)


def _get_last_music_file(state: StationState) -> Path | None:
    """Return a playable last-known-good music file for recovery paths.

    The candidate belongs to this station state. Falling back to the process-level
    cache would let a freshly constructed station recycle audio admitted by a
    previous state, including after a cutover or test/runtime reinitialization.
    """
    candidate = state.last_music_file
    if candidate and candidate.exists():
        return candidate
    return None


class LastGoodMusic(NamedTuple):
    """A resolved, blocklist-safe last-known-good music file and its sidecar."""

    path: Path
    metadata: dict[str, str | int]


def _blocklist_safe_last_music(
    state: StationState,
    *,
    purpose: str,
) -> LastGoodMusic | None:
    """Resolve state-owned last-known-good music through its durable identity.

    A populated blocklist or pending listener-song reservation makes the
    norm-cache sidecar mandatory: without both artist and title there is no
    canonical identity proving that the audio is still eligible. Recovery and
    speech-bed reuse share this fail-closed gate so neither can reintroduce a
    banned song or air a requested song before its dedication.
    """
    candidate = _get_last_music_file(state)
    if candidate is None:
        return None

    metadata = load_track_metadata(candidate) or {}
    reservations = state.listener_track_reservations()
    if not state.blocklist and not (reservations.cache_keys or reservations.track_keys):
        return LastGoodMusic(candidate, metadata)

    if is_listener_reserved_cache_file(candidate, reservations, sidecar=metadata):
        logger.info(
            "%s: holding listener-requested last-known-good music for its dedication: %s",
            purpose.capitalize(),
            candidate.name,
        )
        return None

    title = str(metadata.get("title") or "").strip()
    artist = str(metadata.get("artist") or "").strip()
    # Fail closed: without a durable identity we cannot prove the song is not
    # banned. (Degrades a metadata-poor bed to dry voice while any ban is active
    # — loosening it would mean bypassing that identity contract.)
    #
    # An empty artist alone is NOT missing identity: an untagged local file is
    # legitimately ("", title). Refusing on that alone made every banter and ad
    # air dry for an operator whose library is untagged MP3s the moment they
    # banned one song — permanent, not "safe and rare".
    #
    # This gate stays stricter than `norm_cache._is_blocklisted` in the one case
    # that matters: a title that collides with a banned title while the artist is
    # missing is plausibly the banned recording wearing a stripped sidecar, and
    # this decides whether audio is reused as a bed UNDER speech. Refuse that;
    # allow the rest. Dead air is never a risk here either way.
    if not title:
        logger.warning(
            "%s: skipping unidentified last-known-good music while an identity gate is active: %s",
            purpose.capitalize(),
            candidate.name,
        )
        return None

    identity = normalized_track_key(Track(title=title, artist=artist, duration_ms=0))
    if not artist and any(
        normalize_song_identity_key(blocked)[1] == normalize_song_identity_key(identity)[1]
        for blocked in state.blocklist
    ):
        logger.warning(
            "%s: skipping artist-less last-known-good music whose title collides with a ban: %s",
            purpose.capitalize(),
            title,
        )
        return None
    if song_identity_key_is_blocklisted(identity, state.blocklist):
        logger.warning(
            "%s: skipping blocklisted last-known-good music: %s - %s",
            purpose.capitalize(),
            artist,
            title,
        )
        return None
    return LastGoodMusic(candidate, metadata)


def _make_imaging_lib(config: StationConfig) -> ImagingLibrary:
    """Construct a station ImagingLibrary from config."""
    return ImagingLibrary(
        config.sonic_brand.motif_notes,
        config.tmp_dir,
        bed_volume_db=config.imaging.bed_volume_db,
        assets_dir=Path(config.imaging.assets_dir) if config.imaging.assets_dir else None,
        cache_dir=config.cache_dir,
    )


def _adjacent_music_source(state: StationState) -> Path | None:
    """Return a legacy, adjacency-checked recovery candidate.

    Exact-once handoffs do not feed this path into a speech renderer: live music
    can enter a host transition only through a frame-reserved tail. Keeping the
    adjacency rule here preserves recovery/diagnostic callers and ensures they
    still cannot reach a song after an intervening speech/control segment.

    This is the single adjacency rule, layered on the shared durable-identity
    gate used by recovery paths.
    """
    if state.last_enqueued_type not in _MUSIC_TYPES:
        return None
    reservations = state.listener_track_reservations()
    if not state.blocklist and not (reservations.cache_keys or reservations.track_keys):
        return _get_last_music_file(state)
    candidate = _blocklist_safe_last_music(state, purpose="speech-bed adjacency")
    return candidate.path if candidate is not None else None


def _segment_type_from_value(value: object) -> SegmentType | None:
    if isinstance(value, SegmentType):
        return value
    if isinstance(value, str):
        try:
            return SegmentType(value)
        except ValueError:
            return None
    return None


def _initial_previous_segment_type(queue: asyncio.Queue[Segment], state: StationState) -> SegmentType | None:
    """Infer the last audible segment when producer starts after prewarm/playback."""
    queued = list(getattr(queue, "_queue", ()))
    if queued:
        return _adjacency_type_for(queued[-1])
    now_type = _segment_type_from_value(state.now_streaming.get("type"))
    if now_type is not None:
        now_meta = state.now_streaming.get("metadata") or {}
        if "error" in now_meta or (
            now_type == SegmentType.MUSIC
            and (now_meta.get("audio_source") == "emergency_tone" or _is_direct_attributed_music_metadata(now_meta))
        ):
            return None
        return now_type
    if state.current_track is not None:
        if state.current_track.source in {"jamendo", "starter"}:
            return None
        return SegmentType.MUSIC
    return None


def _queue_shadow_entry(segment: Segment, *, reason: str | None = None) -> dict:
    """Create the admin-visible record for audio admitted to playback.

    Scaletta is an honest projection of the real queue, not a scheduler preview.
    Stamp the identity before egress so the eventual queue row can always remove
    the matching segment, including startup prewarms and continuity bridges.
    ``reason`` overrides the default for callers outside the normal egress funnel
    (e.g. restart-handoff admission), so every shadow row shares one dict shape.
    """
    queue_id = str(segment.metadata.get("queue_id") or uuid4().hex)
    segment.metadata["queue_id"] = queue_id
    return {
        "id": queue_id,
        "type": segment.type.value,
        "label": segment.metadata.get("title", segment.type.value),
        "spotify_id": segment.metadata.get("spotify_id", ""),
        "reason": reason or segment.metadata.get("queue_reason", "Rendered and queued for playback."),
        "playlist_index": segment.metadata.get("playlist_index", -1),
        "source_kind": segment.metadata.get("source_kind", ""),
        "duration_sec": round(segment.duration_sec or 0, 1),
    }


def _air_next_has_preceding_speech(queue: asyncio.Queue[Segment], state: StationState) -> bool:
    # These commitments can put speech between the audible song and an Air Next request.
    items = getattr(queue, "_queue", ())
    return bool(items and items[0].metadata.get(URGENT_INTERRUPT_PRIORITY_KEY)) or any(
        is_protected_handoff_successor(state, item) for item in items
    )


def _front_insert_queue_and_shadow(
    queue: asyncio.Queue[Segment],
    state: StationState,
    segment: Segment,
    shadow_entry: dict,
    *,
    settle_operator_force: bool = True,
) -> bool:
    """Air a priority segment NEXT instead of behind the buffered
    lookahead. Synchronously drains the queue, puts the segment in priority order, and
    repushes — no await between draining the real queue and updating the shadow, so
    the streamer cannot interleave (mirrors ``_purge_queue_and_shadow`` and the
    ``/api/queue/remove`` critical section). Drops the furthest-future tail if the
    bounded queue would otherwise overflow ``maxsize`` (which would raise QueueFull
    and risk dead air). Also drops the queue head outright when it carries a
    ``transition_track_ref`` (a "just finished playing X" claim baked into its
    audio) — front-inserting anything breaks that adjacency claim unconditionally.
    Dropped renders are re-produced on a later cycle. Returns False (dropping the
    segment) if the session was stopped mid-build.
    """
    if state.session_stopped:
        state.record_discard(segment, reason=GenerationWasteReason.SESSION_STOPPED)
        segment.release()
        if segment.ephemeral and not _is_packaged_asset(segment.path):
            segment.path.unlink(missing_ok=True)
        # The forced render is abandoned — release the one-at-a-time guard so the
        # operator can retry after resume instead of being locked out until restart.
        if settle_operator_force:
            state.operator_force_pending = None
        logger.info("Discarding forced %s because the session is stopped", segment.type.value)
        return False
    items: list[Segment] = []
    while not queue.empty():
        try:
            items.append(queue.get_nowait())
            queue.task_done()
        except asyncio.QueueEmpty:
            break
    rows_by_segment = {
        id(item): state.queued_segments[index] for index, item in enumerate(items) if index < len(state.queued_segments)
    }
    incoming_urgent = bool(segment.metadata.get(URGENT_INTERRUPT_PRIORITY_KEY))
    # A second air-next render should normally be impossible because the operator
    # one-at-a-time guard stays armed until admission. Keep the queue safe even if
    # a race or an internal caller violates that assumption: when every occupied
    # slot is already air-next, reject the newcomer instead of deleting an earlier
    # operator promise merely to make room for the newer one.
    if (
        not incoming_urgent
        and queue.maxsize
        and len(items) >= queue.maxsize
        and items
        and all(item.metadata.get("air_next") for item in items)
    ):
        for item in items:
            queue.put_nowait(item)
        state.record_discard(segment, reason=GenerationWasteReason.AIR_NEXT_OVERFLOW)
        segment.release()
        if segment.ephemeral and not _is_packaged_asset(segment.path):
            segment.path.unlink(missing_ok=True)
        if settle_operator_force:
            state.operator_force_pending = None
        logger.info("Air-next: rejected %s because every queue slot is already air-next", segment.type.value)
        return False
    # A speech segment at the insertion point that carries a "just finished
    # playing X" claim
    # (baked into its audio, crossfaded over X's fade) has that claim unconditionally
    # broken the moment anything gets wedged ahead of it — X is no longer what plays
    # right before it. Drop it here rather than airing a now-false claim; a fresh,
    # accurate one is produced on the next normal cycle (see #641 for the sibling
    # audio-level version of this problem).
    insert_index = 0
    if not incoming_urgent:
        while insert_index < len(items) and items[insert_index].metadata.get(URGENT_INTERRUPT_PRIORITY_KEY):
            insert_index += 1
    stale_head: Segment | None = None
    if (
        insert_index < len(items)
        and items[insert_index].metadata.get("transition_track_ref")
        and not is_protected_handoff_successor(state, items[insert_index])
    ):
        stale_head = items.pop(insert_index)
    segment.metadata["air_next"] = True
    items.insert(insert_index, segment)
    dropped: list[Segment] = []
    while queue.maxsize and len(items) > queue.maxsize:
        # A continuity reservation is the listener-safety tail. A ready
        # operator pick remains air-next, but it may not silently evict the
        # only recovery runway merely because the count-bound queue is full.
        evict_index = next(
            (
                index
                for index in range(len(items) - 1, 0, -1)
                if not items[index].metadata.get("continuity_reservation")
                and not items[index].metadata.get("air_next")
                and not is_protected_handoff_successor(state, items[index])
            ),
            None,
        )
        if evict_index is not None:
            dropped.append(items.pop(evict_index))
            continue
        # There is no ordinary tail to evict. Preserve one protected clip in
        # the capacity-exempt slot; playback serves it only after real queue
        # audio, so it cannot displace the operator's ready air-next segment.
        protected_index = next(
            (index for index in range(len(items) - 1, 0, -1) if items[index].metadata.get("continuity_reservation")),
            None,
        )
        if protected_index is not None:
            # This loop can park more than once; each park displaces the last.
            # The displaced item has already left ``items``, so release it.
            park_continuity_slot(state, items.pop(protected_index))
            continue
        # A safety warning outranks ordinary Air Next promises. If all queue
        # slots are already priority entries, evict only the furthest-future
        # non-urgent one; an existing urgent warning is never displaced.
        evict_air_next_index = (
            next(
                (
                    index
                    for index in range(len(items) - 1, -1, -1)
                    if items[index] is not segment
                    and items[index].metadata.get("air_next")
                    and not items[index].metadata.get(URGENT_INTERRUPT_PRIORITY_KEY)
                ),
                None,
            )
            if incoming_urgent
            else None
        )
        if evict_air_next_index is not None:
            dropped.append(items.pop(evict_air_next_index))
            continue
        # Only already-admitted air-next entries remain. Never evict an older
        # urgent promise to make a newer request fit; reject the newcomer and
        # preserve the established queue order.
        newcomer_index = next(index for index, item in enumerate(items) if item is segment)
        items.pop(newcomer_index)
        state.record_discard(segment, reason=GenerationWasteReason.AIR_NEXT_OVERFLOW)
        segment.release()
        if segment.ephemeral and not _is_packaged_asset(segment.path):
            segment.path.unlink(missing_ok=True)
        if settle_operator_force:
            state.operator_force_pending = None
        for item in items:
            queue.put_nowait(item)
        state.queued_segments = [rows_by_segment.get(id(item)) or _queue_shadow_entry(item) for item in items]
        logger.info("Air-next: rejected %s rather than evict an earlier urgent segment", segment.type.value)
        return False
    dependency_drops = ([stale_head] if stale_head is not None else []) + dropped
    dependency_drops, items = settle_listener_request_queue_dependencies(dependency_drops, items, state=state)
    dropped = [item for item in dependency_drops if item is not stale_head]
    # A front insertion can evict either member of a committed head/tail pair.
    # Reconcile against the *final* queue topology — after listener-request
    # dependents have followed their dedication out — so an unstarted
    # predecessor is restored to its complete source, while an orphaned speech
    # successor is discarded with the other overflow work below.
    for orphaned in reconcile_handoff_queue_items(state, items):
        if not any(existing is orphaned for existing in dropped):
            dropped.append(orphaned)
    for item in items:
        queue.put_nowait(item)
    # Rebuild the operator projection from the final real queue. This is a little
    # more deliberate than tail slicing because protected entries may survive an
    # air-next insertion while a different ordinary tail is dropped.
    if shadow_entry.get("id"):
        segment.metadata["queue_id"] = str(shadow_entry["id"])
    prior_rows = {str(row.get("id")): row for row in state.queued_segments if row.get("id")}
    prior_rows[str(shadow_entry.get("id"))] = shadow_entry
    if stale_head is not None:
        state.revoke_listener_request_handoff_for_discarded_dedication(stale_head)
        state.record_discard(
            stale_head, reason=GenerationWasteReason.STALE_PLAYED_TRACK_REF, already_counted_in_produced=True
        )
        _drop_segment_moment_receipts(
            state, stale_head, GenerationWasteReason.STALE_PLAYED_TRACK_REF, "air-next-stale-transition"
        )
        stale_head.release()
        if getattr(stale_head, "ephemeral", False) and not _is_packaged_asset(stale_head.path):
            stale_head.path.unlink(missing_ok=True)
    for seg in dropped:
        state.revoke_listener_request_handoff_for_discarded_dedication(seg)
        state.record_discard(seg, reason=GenerationWasteReason.AIR_NEXT_OVERFLOW, already_counted_in_produced=True)
        _drop_segment_moment_receipts(state, seg, GenerationWasteReason.AIR_NEXT_OVERFLOW, "air-next-overflow")
        seg.release()
        if getattr(seg, "ephemeral", False) and not _is_packaged_asset(seg.path):
            seg.path.unlink(missing_ok=True)
    state.queued_segments = [
        shadow_entry
        if item is segment
        else rows_by_segment.get(id(item))
        or prior_rows.get(str(item.metadata.get("queue_id")))
        or _queue_shadow_entry(item)
        for item in items
    ]
    # Recompute the tail-adjacency basis from the ACTUAL new queue tail. Air-next puts the
    # segment at the HEAD, but it only leaves tail adjacency unchanged when buffered music
    # still sits behind it. When the queue was empty (the inserted speech segment becomes the
    # real tail) or a full-queue overflow dropped the buffered music tail, leaving a stale
    # last_enqueued_type=MUSIC would bed a song that no longer airs adjacent to the next
    # generated segment (#641). A cache-backed dropped/removed song stays on disk, so the
    # existence check alone would not catch it.
    new_tail = items[-1] if items else None
    if new_tail is None:
        state.last_enqueued_type = None
    elif dropped and _adjacency_type_for(new_tail) == SegmentType.MUSIC:
        # An overflow drop removed buffered music; the remaining music tail's bed source is
        # uncertain (the dropped song may have been its basis) → no adjacent song.
        state.last_enqueued_type = None
    else:
        # Unchanged buffered tail (no drop), or a non-music remaining tail. Use the shared
        # continuity-break rule so a tone/errored MUSIC tail is not mistaken for a song.
        state.last_enqueued_type = _adjacency_type_for(new_tail)
    # The operator's pick is now queued — the trigger is fulfilled. Clearing the
    # in-flight guard HERE (not at render-start) is what makes "one at a time" hold
    # through a slow render: a second tap stays rejected until this pick airs, so it
    # can never be front-inserted ahead of it.
    if settle_operator_force:
        state.operator_force_pending = None
    logger.info(
        "Air-next: front-inserted %s%s%s",
        segment.type.value,
        f" (dropped {len(dropped)} buffered tail segment(s))" if dropped else "",
        " (dropped stale transition-claim head)" if stale_head is not None else "",
    )
    return True


# Metadata flag, stamped at construction by every emergency / bridge / rescue fill,
# marking a segment that must SKIP the egress FX pass. These fills exist to kill dead
# air the instant the queue runs dry (leadership principle #2, INSTANT AUDIO); a clean
# transmitter sound is never worth a beat of silence, so a rescue is never delayed by
# an extra ffmpeg encode.
#
# This is a single explicit flag set where each rescue is BUILT — deliberately NOT an
# allowlist of other metadata keys. The old allowlist keyed off ``canned``, but that
# key is overloaded: normal-rotation shareware / Demo-mode banter is also a canned
# clip (``canned=True``) yet is NOT a rescue and MUST still be coloured — otherwise
# the first host break a new user hears airs studio-clean next to FM-coloured music,
# the exact seam this stage removes. Rescue-ness is a property of WHY a segment was
# made, which only the construction site knows; inferring it from key presence rots (a
# new bridge marker silently misses the skip) and mis-fires (rotation-canned banter).
_RESCUE_FLAG = "rescue"


def _is_rescue_fill(segment: Segment) -> bool:
    """True when the segment is an emergency / bridge / rescue fill that must skip the
    egress pass. Driven by the explicit ``rescue`` marker the construction site
    stamps — never by sniffing overloaded keys like ``canned``."""
    return bool(segment.metadata.get(_RESCUE_FLAG))


async def _bake_cached_egress(segment: Segment, source: Path, config: StationConfig) -> Segment:
    """Colour a cache-file source once and reuse the baked render on later plays.

    A norm-cache music hit is a stable file that can air many times; the FM pass is a
    full re-encode, expensive on the Pi, and re-running it every replay is wasted work.
    Bake the coloured render into the cache keyed by source identity + chain version, so a
    replay reuses it with no encode, a chain change re-bakes (new key), and stale bakes
    fall out by normal LRU eviction. The baked file is published atomically (encode to a
    staging name, then ``os.replace``) so a reader never sees a half-written file.
    Best-effort: any failure airs the source un-coloured this play and retries next time.

    The key includes the source's mtime+size, not just its name: a norm file can be
    rewritten in place at the same path — ``reconcile_cached_music()`` re-levels it after a
    LUFS-target change, or eviction drops it and it is regenerated — and keying on the name
    alone would serve the stale bake (old/quieter colour) instead of re-baking the updated
    source. A content change moves the key, so the stale bake is orphaned and LRU-evicted.
    """
    chain_ver = broadcast_chain_version()
    if chain_ver is None:  # chain disabled — nothing to colour
        return segment
    try:
        st = source.stat()
    except OSError:
        return segment  # source vanished (e.g. evicted mid-flight) — leave it to the caller
    src_tag = f"{st.st_mtime_ns}_{st.st_size}"  # busts the bake when the source is rewritten
    baked = config.cache_dir / f"fm_{source.stem}_{chain_ver}_{src_tag}.mp3"
    if baked.exists() and baked.stat().st_size > 0:  # cache hit — no re-encode
        return replace(segment, path=baked, ephemeral=False)
    staging = config.cache_dir / f"fm_{source.stem}_{chain_ver}_{src_tag}.staging_{uuid4().hex[:8]}.mp3"
    try:
        applied = await _run_owned_thread(apply_broadcast_chain, source, staging)
    except Exception:
        logger.debug("Egress bake failed (non-fatal), airing source clean", exc_info=True)
        with contextlib.suppress(OSError):
            staging.unlink(missing_ok=True)
        return segment
    except BaseException:
        with contextlib.suppress(OSError):
            staging.unlink(missing_ok=True)
        raise
    if not applied:
        with contextlib.suppress(OSError):
            staging.unlink(missing_ok=True)
        return segment
    try:
        os.replace(staging, baked)  # atomic publish within cache_dir
    except OSError:
        logger.debug("Egress bake publish failed (non-fatal), airing source clean", exc_info=True)
        with contextlib.suppress(OSError):
            staging.unlink(missing_ok=True)
        return segment
    return replace(segment, path=baked, ephemeral=False)


async def _apply_egress(segment: Segment, config: StationConfig) -> Segment:
    """Run the outgoing egress FX pipeline on a finished segment.

    Returns the processed segment (a baked cache render or a fresh ephemeral tmp render)
    or the original, unchanged, when no stage applied. The FM broadcast chain is the
    optional final stage — "the transmitter" (default off — studio-clean; opt-in); the
    chaos (#482) and interference (#483)
    content stages will slot in BEFORE it so effects colour the content and the broadcast
    chain colours the channel last. Emergency / bridge / rescue fills skip the pipeline
    entirely (see ``_is_rescue_fill``). Best-effort: a stage failure leaves the prior
    audio in place and never raises, so the listener never hits dead air.

    A cache-file source (a norm-cache music hit) is colour-baked once and reused (see
    ``_bake_cached_egress``); an ephemeral one-shot render (fresh voice/music) is
    coloured to a per-play tmp.
    """
    if _is_rescue_fill(segment):
        return segment
    source = segment.path
    if not segment.ephemeral and _is_under(source, config.cache_dir):
        return await _bake_cached_egress(segment, source, config)
    out = config.tmp_dir / f"egress_{uuid4().hex[:8]}.mp3"
    try:
        applied = await _run_owned_thread(apply_broadcast_chain, source, out)
    except Exception:
        logger.debug("Egress broadcast chain failed (non-fatal), airing clean", exc_info=True)
        with contextlib.suppress(OSError):
            out.unlink(missing_ok=True)
        return segment
    except BaseException:
        # Cancellation/shutdown landed mid-encode: don't leak the half-written egress
        # tmp, then let the cancellation propagate (the pre-egress render is untouched).
        # Suppress an unlink error so it can never mask the CancelledError we re-raise.
        with contextlib.suppress(OSError):
            out.unlink(missing_ok=True)
        raise
    if not applied:
        with contextlib.suppress(OSError):
            out.unlink(missing_ok=True)
        return segment
    pre_segment = segment
    segment = replace(segment, path=out, ephemeral=True)
    # Drop the pre-egress tmp render; a cache file (norm-cache music, ephemeral=False)
    # is left in place so the cache is never corrupted by the colouring pass.
    _unlink_if_tmp_render(pre_segment, config.tmp_dir)
    return segment


StaleCheck = Callable[[], bool | str | None]


def _stale_check_reason(stale_check: StaleCheck | None) -> str | None:
    """Return the caller's concrete stale reason, with boolean compatibility."""
    if stale_check is None:
        return None
    verdict = stale_check()
    if not verdict:
        return None
    if isinstance(verdict, str):
        return verdict
    return GenerationWasteReason.EGRESS_STALE


def _enqueue_rejection_reason(
    state: StationState,
    segment: Segment,
    stale_check: StaleCheck | None,
) -> str | None:
    """Classify the current enqueue rejection without storing mutable side state."""
    if state.session_stopped:
        return GenerationWasteReason.SESSION_STOPPED
    if (
        segment.type == SegmentType.MUSIC
        and state.blocklist
        and song_identity_key_is_blocklisted(segment_track_key(segment), state.blocklist)
    ):
        return GenerationWasteReason.BLOCKLIST_GATE
    if (
        segment.type == SegmentType.MUSIC
        and state.listener_track_reservations().reserves_segment(segment)
        and not state.listener_request_handoff_authorizes(segment)
    ):
        return GenerationWasteReason.LISTENER_REQUEST_RESERVED
    return _stale_check_reason(stale_check)


def _music_segment_left_rotation(state: StationState, segment: Segment) -> bool:
    """Return whether a rendered segment's song is genuinely gone from rotation.

    ``playlist_revision`` bumps on ANY in-place edit — add, shuffle, move,
    enrich, direction retag.  Only a REMOVAL actually invalidates a finished
    render: ``/api/playlist/remove`` and ``/api/track/ban`` both drop the row
    from ``state.playlist``, as does a dismissed listener request.  A pool that
    merely grew leaves the rendered song exactly as playable as when the render
    started, and binning it costs minutes of Pi CPU for nothing.

    Non-music segments are never bound to a playlist row — the scriptwriter
    reads ``current_track``, played history, and HA context, never the pool — so
    a pool edit cannot make a banter/ad/news/station-id stale.  Rescue fills are
    pool-independent by construction: they exist precisely because the pool
    could not supply audio.
    """
    if segment.type is not SegmentType.MUSIC:
        return False
    metadata = segment.metadata if isinstance(segment.metadata, dict) else {}
    if metadata.get("rescue"):
        return False
    if not state.playlist:
        # An empty pool means "no rotation right now", not "this song was
        # removed". Reading it as removal would bin finished audio during any
        # future clear-then-repopulate window.
        return False
    key = segment_track_key(segment)
    # any() short-circuits and Track.normalized_key is a cached_property, so
    # this stays a tuple compare per track. Materializing a set would cost more
    # in allocation on the Pi than the scan it saves.
    return not any(track.normalized_key == key for track in state.playlist)


def _discard_rejected_admission(state: StationState, segment: Segment, reason: str, *, phase: str) -> None:
    """Record and clean one segment rejected by an enqueue gate."""
    logger.info("Discarding %s: %s (%s)", segment.type.value, reason, phase)
    state.record_discard(segment, reason=reason)
    segment.release()
    if segment.ephemeral and not _is_packaged_asset(segment.path):
        segment.path.unlink(missing_ok=True)


def _remove_exact_queued_segment(
    queue: asyncio.Queue[Segment],
    target: Segment,
    state: StationState | None = None,
) -> bool:
    """Synchronously remove one identity-matching item while preserving queue order.

    ``asyncio.Queue.put`` may block for capacity. Once it resumes, a live action
    can already have invalidated the render. Draining, filtering, and rebuilding
    here has no await point, so playback cannot observe the stale admission and
    the unfinished-task counter remains balanced.
    """
    items: list[Segment] = []
    removed = False
    while not queue.empty():
        try:
            item = queue.get_nowait()
            queue.task_done()
        except asyncio.QueueEmpty:
            break
        if item is target and not removed:
            removed = True
        else:
            items.append(item)
    if state is not None:
        # This helper normally retracts only a just-admitted ordinary segment,
        # but keep the generic queue-rewrite invariant here as well: a future
        # caller must not accidentally leave a handoff successor behind after
        # synchronously removing its predecessor.
        for orphaned in reconcile_handoff_queue_items(state, items):
            state.record_discard(
                orphaned,
                reason=GenerationWasteReason.EGRESS_STALE,
                already_counted_in_produced=True,
            )
            _drop_segment_moment_receipts(state, orphaned, GenerationWasteReason.EGRESS_STALE, "queue-retraction")
            if orphaned.ephemeral and not _is_packaged_asset(orphaned.path):
                orphaned.path.unlink(missing_ok=True)
    for item in items:
        queue.put_nowait(item)
    return removed


async def _enqueue_with_egress(
    queue: asyncio.Queue[Segment],
    state: StationState,
    config: StationConfig,
    segment: Segment,
    *,
    front_insert: bool = False,
    settle_operator_force_on_front_insert: bool = True,
    shadow_entry: dict | None = None,
    stale_check: StaleCheck | None = None,
    admission_callback: Callable[[Segment], None] | None = None,
    ownership_transfer: Callable[[], None] | None = None,
) -> bool:
    """The single funnel every segment passes through on its way to the playback queue.

    The outgoing egress FX pipeline (the optional FM broadcast chain, default off; the
    chaos and interference stages slot in later) runs here, so music, dialogue, ads and
    bridges all leave through one chokepoint — the audio equivalent of the
    transmitter every signal passes through last. Operator air-next still routes
    through the synchronous front-insert critical section, just behind this one
    entry point. FX run BEFORE the front-insert critical section so it stays a
    no-await drain→prepend→repush.
    """
    metadata = segment.metadata if isinstance(segment.metadata, dict) else {}
    if (
        segment.type is SegmentType.MUSIC
        and state.playlist_source is not None
        and SEGMENT_PLAYLIST_SOURCE_KIND_KEY not in metadata
        and not is_fallback_active(metadata)
    ):
        # Bind ordinary music to the source that rendered it before the first
        # gate or await. A metadata-only source load may deliberately preserve
        # this queued audio while changing ``state.playlist_source``.
        metadata[SEGMENT_PLAYLIST_SOURCE_KIND_KEY] = state.playlist_source.kind
    # A capture mark must never treat a legacy, recovery, or external segment as
    # safe context merely because it has a voice-shaped SegmentType. Known render
    # paths stamp this field at construction; every other producer path is
    # normalized here to the fail-closed value before it can enter playback.
    metadata["clip_audio_class"] = _normalize_clip_audio_class(metadata.get("clip_audio_class"))

    # Final pre-egress gate: stop, blocklist, and captured cutover state are all
    # reclassified by the same pure helper used after each subsequent await.
    rejection_reason = _enqueue_rejection_reason(state, segment, stale_check)
    if rejection_reason is not None:
        _discard_rejected_admission(state, segment, rejection_reason, phase="pre-egress enqueue gate")
        return False

    # Validate the front-insert contract BEFORE any egress work so a programming error
    # never leaves a coloured egress tmp render orphaned on disk.
    if front_insert and shadow_entry is None:  # operator air-next must always supply a shadow entry
        raise ValueError("front_insert enqueue requires a shadow_entry")
    if not front_insert and shadow_entry is None:
        shadow_entry = _queue_shadow_entry(segment)
    pre_egress_path = segment.path  # clean source for speech-bed reuse (see _remember_enqueued)
    egressed_owned = False
    try:
        egress_started = time.monotonic()
        if not _is_direct_attributed_music(segment) and not _is_packaged_ad_segment(segment):
            segment = await _apply_egress(segment, config)
            egressed_owned = True
        state.add_render_stage_timing("egress", (time.monotonic() - egress_started) * 1000)
        # Post-egress staleness re-check (when the caller captured generation state). The
        # egress encode can be slow (the FM broadcast chain is a full extra FFmpeg pass),
        # and a source switch landing DURING it would purge the queue before this put.
        # Prewarm and normal producer paths pass stale_check so a now-stale segment is
        # dropped at the last moment instead of put into the freshly-purged queue (#665).
        # Direct recovery paths that have no captured generation may omit it by design.
        rejection_reason = _enqueue_rejection_reason(state, segment, stale_check)
        if rejection_reason is not None:
            _discard_rejected_admission(state, segment, rejection_reason, phase="post-egress enqueue gate")
            return False
        admission_started = time.monotonic()
        if front_insert:
            assert shadow_entry is not None  # narrowed by the guard above (mypy)
            if admission_callback is not None:
                try:
                    admission_callback(segment)
                except Exception:
                    _discard_rejected_admission(
                        state,
                        segment,
                        GenerationWasteReason.LISTENER_SESSION_STALE,
                        phase="front-insert admission callback",
                    )
                    state.add_render_stage_timing("admission", (time.monotonic() - admission_started) * 1000)
                    return False
            admitted = _front_insert_queue_and_shadow(
                queue,
                state,
                segment,
                shadow_entry,
                settle_operator_force=settle_operator_force_on_front_insert,
            )
            if admitted:
                egressed_owned = False
                if ownership_transfer is not None:
                    ownership_transfer()
            state.add_render_stage_timing("admission", (time.monotonic() - admission_started) * 1000)
            return admitted
        await queue.put(segment)
        # ``queue.put`` is an await when capacity is full. Revalidate after that wait,
        # then synchronously retract the exact admitted object before publishing its
        # shadow row or any queue-commit side effect. This closes the cutover race in
        # which a purge/source/chaos action lands after the post-egress check.
        rejection_reason = _enqueue_rejection_reason(state, segment, stale_check)
        if rejection_reason is not None:
            removed = _remove_exact_queued_segment(queue, segment, state)
            if removed:
                _discard_rejected_admission(state, segment, rejection_reason, phase="post-capacity enqueue gate")
            else:  # Defensive: impossible without a new await/consumer interleaving above.
                logger.error("Stale %s escaped atomic queue retraction", segment.type.value)
            state.add_render_stage_timing("admission", (time.monotonic() - admission_started) * 1000)
            return False
        if admission_callback is not None:
            try:
                admission_callback(segment)
            except Exception:
                removed = _remove_exact_queued_segment(queue, segment, state)
                if removed:
                    _discard_rejected_admission(
                        state,
                        segment,
                        GenerationWasteReason.LISTENER_SESSION_STALE,
                        phase="queue admission callback",
                    )
                else:  # pragma: no cover - no await permits a consumer interleave
                    logger.error("Queue admission callback failed after segment escaped")
                state.add_render_stage_timing("admission", (time.monotonic() - admission_started) * 1000)
                return False
        # The post-capacity gate (and any admission callback) accepted the exact
        # queued object. Transfer all attempt artifacts synchronously before
        # shadow/bookkeeping can fail.
        egressed_owned = False
        if ownership_transfer is not None:
            ownership_transfer()
        assert shadow_entry is not None
        state.queued_segments.append(shadow_entry)
        _remember_enqueued(state, segment, pre_egress_path)
        _schedule_restart_handoff_spool(state, config, segment)
        state.add_render_stage_timing("admission", (time.monotonic() - admission_started) * 1000)
        return True
    finally:
        if egressed_owned:
            _unlink_if_tmp_render(segment, config.tmp_dir)


def _unlink_path_best_effort(path: Path) -> None:
    """Remove one owned scratch path without letting cleanup break audio."""

    try:
        path.unlink(missing_ok=True)
    except OSError:
        logger.debug("Scratch audio cleanup failed: %s", path, exc_info=True)


def _discard_prepared_handoff(prepared: PreparedMusicHandoff) -> None:
    """Discard every producer-owned artifact for an uncommitted handoff.

    ``discard_prepared_music_handoff`` remains the cross-module ownership API.
    Newer frame splitters may additionally publish a decoder-preroll artifact;
    keep that compatibility detail local until ownership transfers to the queue.
    """

    discard_prepared_music_handoff(prepared)
    decode_path = getattr(prepared.split, "tail_decode_path", None)
    if isinstance(decode_path, Path) and decode_path != prepared.split.tail_path:
        _unlink_path_best_effort(decode_path)


@dataclass
class _HandoffPreparationAttempt:
    """Own the predictable scratch namespace of one frame-split attempt."""

    head_path: Path
    tail_path: Path
    extra_paths: set[Path]
    transferred: bool = False

    @classmethod
    def create(cls, source_path: Path, output_dir: Path) -> tuple[_HandoffPreparationAttempt, str]:
        stem = f"{source_path.stem}_handoff_{uuid4().hex}"
        return (
            cls(
                head_path=output_dir / f"{stem}_head.mp3",
                tail_path=output_dir / f"{stem}_tail.mp3",
                extra_paths=set(),
            ),
            stem,
        )

    def observe_split(self, split: object) -> None:
        decode_path = getattr(split, "tail_decode_path", None)
        if isinstance(decode_path, Path):
            self.extra_paths.add(decode_path)

    def transfer(self, prepared: PreparedMusicHandoff) -> PreparedMusicHandoff:
        self.transferred = True
        return prepared

    def discard(self) -> None:
        if self.transferred:
            return
        for path in {self.head_path, self.tail_path, *self.extra_paths}:
            _unlink_path_best_effort(path)


async def _drain_shielded_task_after_cancellation(task: asyncio.Task):
    """Wait for shielded thread work to settle despite repeated cancellation.

    Python cannot stop a running ``to_thread`` callable. Returning from its
    coroutine before the worker publishes its known outputs would race cleanup,
    so cancellation drains the worker first and lets the attempt owner unlink
    whatever it produced.
    """

    while not task.done():
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            continue
        except BaseException:
            break
    try:
        return task.result()
    except BaseException:
        return None


async def _run_owned_thread(function: Callable, /, *args, **kwargs):
    """Run bounded scratch-producing work without abandoning its thread."""

    task = asyncio.create_task(asyncio.to_thread(function, *args, **kwargs))
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        await _drain_shielded_task_after_cancellation(task)
        raise


def _discard_owned_render_result(
    result: object,
    tmp_dir: Path,
    *,
    preserve_paths: set[Path] | None = None,
) -> None:
    """Release successful child-task results that their failed group cannot adopt."""

    if isinstance(result, PreparedMusicHandoff):
        _discard_prepared_handoff(result)
        return
    if isinstance(result, Path):
        if preserve_paths is not None and result in preserve_paths:
            return
        is_owned = safe_path_within(result, tmp_dir) is not None
        if is_owned:
            _unlink_path_best_effort(result)
        return
    if isinstance(result, tuple | list | set):
        for value in result:
            _discard_owned_render_result(value, tmp_dir, preserve_paths=preserve_paths)


async def _settle_child_tasks_without_cancelling(
    tasks: list[asyncio.Task],
) -> tuple[list[object], asyncio.CancelledError | None]:
    """Shield a child group and let every task reach a natural terminal state.

    Cancelling a coroutine suspended in ``run_in_executor`` only detaches its
    Task; the worker keeps running and may publish after cleanup. The group is
    therefore shielded from outer cancellation and uses ``return_exceptions``
    so one child failure never cancels or abandons its siblings.
    """

    group = asyncio.gather(*tasks, return_exceptions=True)
    outer_cancellation: asyncio.CancelledError | None = None
    while not group.done():
        try:
            await asyncio.shield(group)
        except asyncio.CancelledError as exc:
            if outer_cancellation is None:
                outer_cancellation = exc
            continue
    return list(group.result()), outer_cancellation


async def _gather_owned_child_tasks(
    tasks: list[asyncio.Task],
    tmp_dir: Path,
    *,
    preserve_paths: set[Path] | None = None,
) -> list[object]:
    """Settle an owned group, cleaning successes before propagating failure."""

    results, outer_cancellation = await _settle_child_tasks_without_cancelling(tasks)
    # Failure priority mirrors _raise_first_settled_error: cancellation first,
    # then a total required-voice outage (so a simultaneous decorative renderer
    # failure cannot hide it and leave scheduler due-state stuck), then the rest.
    failure = next(
        (result for result in results if isinstance(result, BaseException) and not isinstance(result, Exception)),
        None,
    )
    if failure is None:
        failure = next((result for result in results if isinstance(result, TTSUnavailableError)), None)
    if failure is None:
        failure = next((result for result in results if isinstance(result, BaseException)), None)
    if outer_cancellation is not None or failure is not None:
        for result in results:
            if not isinstance(result, BaseException):
                _discard_owned_render_result(result, tmp_dir, preserve_paths=preserve_paths)
        if outer_cancellation is not None:
            raise outer_cancellation
        assert isinstance(failure, BaseException)
        raise failure
    return results


async def _drain_and_discard_child_tasks(tasks: list[asyncio.Task], tmp_dir: Path) -> None:
    """Settle an already-unadopted group and discard every successful result."""

    results, outer_cancellation = await _settle_child_tasks_without_cancelling(tasks)
    for result in results:
        if not isinstance(result, BaseException):
            _discard_owned_render_result(result, tmp_dir)
    if outer_cancellation is not None:
        raise outer_cancellation


async def _discard_prepared_handoff_task(task: asyncio.Task[PreparedMusicHandoff | None], tmp_dir: Path) -> None:
    """Drain an unadopted preparation task and discard a completed result."""

    await _drain_and_discard_child_tasks([task], tmp_dir)


@dataclass
class _ProducerAttemptOwnership:
    """Idempotent owner for one render attempt until queue admission.

    Branch-local cleanup still handles ordinary degradation immediately. This
    owner is the cancellation/finally backstop spanning every later await —
    quality, stings, probes, egress, and admission. ``transfer`` is synchronous
    and must run immediately after the queue accepts the attempt.
    """

    tmp_dir: Path
    paths: set[Path]
    prepared_handoffs: list[PreparedMusicHandoff]
    segments: list[Segment]
    active: bool = False
    news_line: str = ""

    @classmethod
    def create(cls, tmp_dir: Path) -> _ProducerAttemptOwnership:
        return cls(tmp_dir=tmp_dir, paths=set(), prepared_handoffs=[], segments=[])

    def begin(self) -> None:
        self.discard()
        self.active = True

    def own_path(self, path: Path | None) -> None:
        if self.active and isinstance(path, Path):
            self.paths.add(path)

    def own_paths(self, *paths: Path | None) -> None:
        for path in paths:
            self.own_path(path)

    def own_segment(self, segment: Segment) -> None:
        if not self.active:
            return
        if not any(owned is segment for owned in self.segments):
            self.segments.append(segment)
        # Direct attributed music keeps provider ownership of its only artifact.
        # Cancellation must invoke its idempotent release hook, never unlink the
        # file behind that hook or create a derivative in the attempt namespace.
        if _is_direct_attributed_music(segment):
            return
        # Segment.ephemeral is the ownership contract. Cache and other shared
        # audio can legitimately live under tmp_dir in tests or deployments;
        # directory containment alone must never make it attempt-private.
        if segment.ephemeral and _is_tmp_render(segment, self.tmp_dir):
            self.own_path(segment.path)

    def own_prepared(self, prepared: PreparedMusicHandoff | None) -> None:
        if not self.active or prepared is None:
            return
        if not any(owned is prepared for owned in self.prepared_handoffs):
            self.prepared_handoffs.append(prepared)

    def own_news_line(self, line: str) -> None:
        """Give a drawn stock news line back if this attempt never queues its flash."""
        if self.active:
            self.news_line = line

    def transfer(self) -> None:
        """Atomically relinquish all artifacts after successful admission."""

        self.paths.clear()
        self.prepared_handoffs.clear()
        self.segments.clear()
        self.news_line = ""
        self.active = False

    def discard(self) -> None:
        """Release every still-private artifact; safe to call repeatedly."""

        if self.news_line:
            _sw.return_news_flash_line(self.news_line, finished=False)
            self.news_line = ""

        for segment in self.segments:
            segment.release()
        for prepared in self.prepared_handoffs:
            _discard_prepared_handoff(prepared)
        for path in self.paths:
            is_owned = safe_path_within(path, self.tmp_dir) is not None
            if is_owned and not _is_packaged_asset(path):
                _unlink_path_best_effort(path)
        self.paths.clear()
        self.prepared_handoffs.clear()
        self.segments.clear()
        self.active = False


async def _enqueue_handoff_with_egress(
    queue: asyncio.Queue[Segment],
    state: StationState,
    config: StationConfig,
    segment: Segment,
    *,
    prepared: PreparedMusicHandoff,
    shadow_entry: dict,
    stale_check: StaleCheck | None = None,
    ownership_transfer: Callable[[], None] | None = None,
) -> Segment | None:
    """Egress a prepared speech successor then atomically commit its handoff.

    Unlike ordinary enqueue, this never waits for queue capacity after the
    egress pass.  The predecessor must still be the exact queue tail and one
    slot must be free, otherwise the caller uses its already-rendered dry
    fallback while the untouched song remains whole.
    """

    prepared_owned = True
    egressed: Segment | None = None
    egressed_owned = False
    try:
        # Handoff admission bypasses ``_enqueue_with_egress``. Preserve the
        # same fail-closed provenance boundary before this successor reaches a
        # playback mark.
        segment.metadata["clip_audio_class"] = _normalize_clip_audio_class(segment.metadata.get("clip_audio_class"))
        rejection_reason = _enqueue_rejection_reason(state, segment, stale_check)
        if rejection_reason is not None:
            _discard_rejected_admission(state, segment, rejection_reason, phase="pre-egress handoff gate")
            return None

        pre_egress_path = segment.path
        egress_started = time.monotonic()
        egressed = await _apply_egress(segment, config)
        egressed_owned = True
        state.add_render_stage_timing("egress", (time.monotonic() - egress_started) * 1000)
        rejection_reason = _enqueue_rejection_reason(state, egressed, stale_check)
        if rejection_reason is not None:
            _discard_rejected_admission(state, egressed, rejection_reason, phase="post-egress handoff gate")
            return None

        admission_started = time.monotonic()
        if not commit_music_handoff(queue, state, prepared, egressed, shadow_entry):
            _unlink_if_tmp_render(egressed, config.tmp_dir)
            state.add_render_stage_timing("admission", (time.monotonic() - admission_started) * 1000)
            return None

        # The queue reservation owns the shortened head from this exact point.
        # Any later bookkeeping failure must not let this call's finalizer delete
        # audio that has already become visible to playback.
        prepared_owned = False
        egressed_owned = False
        if ownership_transfer is not None:
            ownership_transfer()
        _remember_enqueued(state, egressed, pre_egress_path)
        state.add_render_stage_timing("admission", (time.monotonic() - admission_started) * 1000)
        return egressed
    finally:
        if egressed_owned and egressed is not None:
            _unlink_if_tmp_render(egressed, config.tmp_dir)
        if prepared_owned:
            _discard_prepared_handoff(prepared)


async def _apply_talk_bed(
    audio_path: Path,
    config: StationConfig,
    state: StationState,
    *,
    prefix: str,
) -> Path:
    """Mix a quiet music bed under a generated spoken segment.

    Generated breaks always use the imaging library's packaged or synthetic
    bed. The outgoing song is never accepted here: its final frames, when
    eligible, are already owned by the explicit handoff successor mix.
    """
    bed_path = config.tmp_dir / f"{prefix}_bed_{uuid4().hex[:8]}.mp3"
    bedded_path = config.tmp_dir / f"{prefix}_bedded_{uuid4().hex[:8]}.mp3"
    completed = False
    try:
        with _timed_render_stage(state, "mix"):
            duration = await _run_owned_thread(_probe_segment_duration, audio_path)
            imaging_lib = _make_imaging_lib(config)
            await _run_owned_thread(imaging_lib.pick_talk_bed, duration, bed_path, None)
            await _run_owned_thread(
                mix_voice_with_bed,
                audio_path,
                bed_path,
                bedded_path,
                config.imaging.bed_volume_db,
            )
        completed = True
        return bedded_path
    finally:
        _unlink_path_best_effort(bed_path)
        if not completed:
            _unlink_path_best_effort(bedded_path)


async def _apply_and_adopt_talk_bed(
    audio_path: Path,
    config: StationConfig,
    state: StationState,
    *,
    prefix: str,
) -> Path:
    """Replace one dry render only after its bed transform succeeds."""

    replacement = await _apply_talk_bed(audio_path, config, state, prefix=prefix)
    if replacement != audio_path:
        _unlink_path_best_effort(audio_path)
    return replacement


async def _apply_paired_talk_beds(
    audio_path: Path,
    fallback_audio_path: Path,
    config: StationConfig,
    state: StationState,
    *,
    primary_prefix: str,
    fallback_prefix: str,
) -> tuple[Path, Path]:
    """Transform a tail-bearing render and its dry fallback transactionally.

    ``_apply_talk_bed`` deliberately leaves its input untouched.  Both child
    transforms settle before either source is consumed, so one failed FFmpeg
    job can never strand the caller with a variable that names a deleted file.
    """

    primary_task = asyncio.create_task(_apply_talk_bed(audio_path, config, state, prefix=primary_prefix))
    fallback_task = asyncio.create_task(_apply_talk_bed(fallback_audio_path, config, state, prefix=fallback_prefix))
    results = await _gather_owned_child_tasks(
        [primary_task, fallback_task],
        config.tmp_dir,
        preserve_paths={audio_path, fallback_audio_path},
    )

    primary_result, fallback_result = results
    assert isinstance(primary_result, Path)
    assert isinstance(fallback_result, Path)
    if primary_result != audio_path:
        _unlink_path_best_effort(audio_path)
    if fallback_result != fallback_audio_path:
        _unlink_path_best_effort(fallback_audio_path)
    return primary_result, fallback_result


async def _prepare_music_handoff(
    queue: asyncio.Queue[Segment],
    config: StationConfig,
    *,
    tail_seconds: float,
) -> PreparedMusicHandoff | None:
    """Build frame-aligned handoff artifacts without mutating the live queue.

    The final no-await admission revalidates the same ``Segment`` object.  A
    music item that begins playing while this file work runs simply makes the
    later commit fail closed to dry/generic speech.
    """

    candidate = peek_music_handoff_candidate(queue)
    if candidate is None or _is_direct_attributed_music(candidate):
        return None
    source_path = candidate.path
    attempt, artifact_stem = _HandoffPreparationAttempt.create(source_path, config.tmp_dir)
    split_task: asyncio.Task | None = None
    try:
        before = source_path.stat()
        split_task = asyncio.create_task(
            asyncio.to_thread(
                split_mpeg1_l3_handoff,
                source_path,
                config.tmp_dir,
                tail_seconds,
                stem=artifact_stem,
            )
        )
        try:
            split = await asyncio.shield(split_task)
        except asyncio.CancelledError:
            late_split = await _drain_shielded_task_after_cancellation(split_task)
            if late_split is not None:
                attempt.observe_split(late_split)
            raise
        attempt.observe_split(split)
        after = source_path.stat()
        if before.st_size != after.st_size or before.st_mtime_ns != after.st_mtime_ns:
            logger.info("Music handoff source changed during frame split; using dry speech")
            return None
        return attempt.transfer(
            PreparedMusicHandoff(
                music_segment=candidate,
                source_path=source_path,
                split=split,
                source_size=after.st_size,
                source_mtime_ns=after.st_mtime_ns,
            )
        )
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        logger.info("Music handoff unavailable; using dry speech: %s", exc)
        return None
    finally:
        attempt.discard()


async def _try_crossfade(
    voice_path: Path,
    config: StationConfig,
    output_path: Path,
    music_tail: PreparedMusicHandoff | Path | None,
    tail_seconds: float = 8.0,
    music_fade_volume: float = 0.5,
    *,
    keep_voice: bool = False,
) -> Path:
    """Mix voice over a pre-reserved tail, otherwise keep the dry voice.

    A ``PreparedMusicHandoff`` is the only live-path input.  ``Path`` remains a
    narrow test/compatibility seam and is treated as an already-cropped tail,
    never as a full song to seek from.
    """

    tail_path: Path | None
    duration: float
    decoder_preroll_samples: int
    tail_sample_count: int | None
    if isinstance(music_tail, PreparedMusicHandoff):
        tail_path = getattr(music_tail.split, "tail_decode_path", None) or music_tail.split.tail_path
        duration = music_tail.split.tail_duration_sec
        decoder_preroll_samples = getattr(music_tail.split, "tail_preroll_samples", 0)
        tail_sample_count = getattr(music_tail.split, "tail_sample_count", 0) or None
    else:
        tail_path = music_tail
        duration = tail_seconds
        decoder_preroll_samples = 0
        tail_sample_count = None
    if not tail_path or not tail_path.exists():
        _unlink_path_best_effort(output_path)
        if isinstance(music_tail, PreparedMusicHandoff):
            _discard_prepared_handoff(music_tail)
        return voice_path
    try:
        await _run_owned_thread(
            crossfade_voice_over_tail,
            tail_path,
            voice_path,
            output_path,
            tail_duration_sec=duration,
            decoder_preroll_samples=decoder_preroll_samples,
            tail_sample_count=tail_sample_count,
            voice_volume=1.0,
            music_fade_volume=music_fade_volume,
        )
        if isinstance(music_tail, PreparedMusicHandoff):
            _unlink_path_best_effort(music_tail.split.tail_path)
            decode_path = getattr(music_tail.split, "tail_decode_path", None)
            if isinstance(decode_path, Path) and decode_path != music_tail.split.tail_path:
                _unlink_path_best_effort(decode_path)
        if not keep_voice:
            voice_path.unlink(missing_ok=True)
        logger.info("Crossfade over reserved tail %s", tail_path.name)
        return output_path
    except asyncio.CancelledError:
        # ``_run_owned_thread`` has already drained the uncancellable worker,
        # so no late FFmpeg write can race these final ownership releases.
        _unlink_path_best_effort(output_path)
        if isinstance(music_tail, PreparedMusicHandoff):
            _discard_prepared_handoff(music_tail)
        raise
    except Exception as exc:
        logger.warning("Crossfade failed, using standalone: %s", exc)
        _unlink_path_best_effort(output_path)
        if isinstance(music_tail, PreparedMusicHandoff):
            _discard_prepared_handoff(music_tail)
        return voice_path


async def _synthesize_impossible_moment(
    line: str,
    config: StationConfig,
    state: StationState,
    music_tail: PreparedMusicHandoff | Path | None = None,
    *,
    return_fallback: bool = False,
) -> Path | tuple[Path, Path | None, PreparedMusicHandoff | None]:
    """Synthesize an impossible-moment line with an optional reserved tail.

    ``return_fallback`` keeps the dry voice alive until final queue admission,
    so a stale predecessor never turns into a replay or a rendering gap.
    """
    host = random.choice(_sw._regular_hosts(config))
    imp_path = config.tmp_dir / f"impossible_{uuid4().hex[:8]}.mp3"
    xfade_out = config.tmp_dir / f"impossible_xf_{uuid4().hex[:8]}.mp3"
    try:
        with _timed_render_stage(state, "tts"):
            synth_task = asyncio.create_task(
                synthesize(
                    line,
                    host.voice,
                    imp_path,
                    engine=host.engine,
                    edge_fallback_voice=host.edge_fallback_voice,
                    voice_settings=host.voice_settings,
                    elevenlabs_model=host.elevenlabs_model,
                    delivery_profile=host.delivery_profile,
                    host_name=host.name,
                    state=state,
                )
            )
            await _gather_owned_child_tasks([synth_task], config.tmp_dir)
        with _timed_render_stage(state, "mix"):
            audio_path = await _try_crossfade(imp_path, config, xfade_out, music_tail, keep_voice=return_fallback)
        state.last_banter_script = [{"host": host.name, "text": line, "type": "impossible"}]
        if return_fallback:
            prepared = music_tail if isinstance(music_tail, PreparedMusicHandoff) and audio_path == xfade_out else None
            return audio_path, imp_path if prepared is not None else None, prepared
        return audio_path
    except BaseException:
        _unlink_path_best_effort(imp_path)
        _unlink_path_best_effort(xfade_out)
        if isinstance(music_tail, PreparedMusicHandoff):
            _discard_prepared_handoff(music_tail)
        raise


_recently_played_clips: deque[str] = deque(maxlen=50)

# Cache validated manifest entries for demo clips (avoid repeated inventory work).
_canned_clip_cache: dict[str, list[SpokenAssetEntry]] = {}
_known_invalid_packaged_ads: set[str] = set()

SHAREWARE_CANNED_LIMIT = 21
PACKAGED_BANTER_SPECIAL_CHANCE = 0.1


def _clip_is_serviceable(path: Path) -> bool:
    """Cheap liveness check for a cached clip Path — no ffprobe on rescue paths."""
    try:
        return path.is_file() and path.stat().st_size > 1024
    except OSError:
        return False


def _producer_buffered_seconds(
    queue: asyncio.Queue[Segment], state: StationState, *, before_air_next: bool = False
) -> float:
    """Sum queued seconds up to the insertion point, excluding stale speech credits."""
    durations = []
    previous = state._last_audible_stream
    starter_id = (
        _starter_id_for_segment_metadata(previous.get("metadata"))
        if previous.get("type") == SegmentType.MUSIC.value
        else ""
    )
    for segment in getattr(queue, "_queue", None) or ():
        if before_air_next and not segment.metadata.get(URGENT_INTERRUPT_PRIORITY_KEY):
            break
        required_starter_id = segment.metadata.get(PACKAGED_BANTER_PREDECESSOR_STARTER_ID_KEY)
        if required_starter_id and required_starter_id != starter_id:
            continue
        if state.air_next_predecessor_is_current(segment):
            durations.append(segment.duration_sec)
            starter_id = _starter_id_for_segment_metadata(segment.metadata) if segment.type is SegmentType.MUSIC else ""
    return buffered_audio_seconds(durations)


def _on_air_remaining_seconds(state: StationState, now_ts: float) -> float:
    """Seconds left of the segment on air, or 0.0 when that is not known.

    ``now_streaming`` carries the selection timestamp and the segment's probed
    duration. Placeholder rows (stopped, skipping) and segments with an unknown
    duration have no usable remainder, so they contribute nothing.
    """
    now_streaming = state.now_streaming if isinstance(state.now_streaming, dict) else {}
    try:
        started = float(now_streaming.get("started") or 0.0)
        duration = float(now_streaming.get("duration_sec") or 0.0)
    except (TypeError, ValueError):
        return 0.0
    if started <= 0 or duration <= 0 or not math.isfinite(started) or not math.isfinite(duration):
        return 0.0
    return min(max(started + duration - now_ts, 0.0), duration)


def _time_check_lead_seconds(
    queue: asyncio.Queue[Segment],
    state: StationState,
    *,
    air_next: bool,
    now_ts: float,
) -> float:
    """Seconds of audio that will air before a time check rendered right now.

    A natural time check is appended behind everything already queued. An
    operator Air Next pick is front-inserted, so only urgent warnings already
    at the head (which keep their place) air before it. Both wait for the rest
    of the segment on air.
    """
    on_air = _on_air_remaining_seconds(state, now_ts)
    return on_air + _producer_buffered_seconds(queue, state, before_air_next=air_next)


def _projected_air_time(now: datetime.datetime, lead_seconds: float) -> datetime.datetime:
    """Clock time at which audio queued ``lead_seconds`` behind the air point plays."""
    if not math.isfinite(lead_seconds) or lead_seconds <= 0:
        return now
    return now + datetime.timedelta(seconds=lead_seconds)


def _time_check_text(air_time: datetime.datetime, station_name: str) -> str:
    """Spoken time-check line for the minute the listener hears it."""
    hour = air_time.hour
    minute = air_time.minute
    # Italian grammar: "È l'una" for 1:00/13:00, "Sono le N" otherwise
    hour_str = "È l'una" if hour in (1, 13) else f"Sono le {hour}"
    if minute == 0:
        return f"{hour_str} su {station_name}."
    return f"{hour_str} e {minute} su {station_name}."


def _max_observable_runway_slots(queue: asyncio.Queue[Segment], lookahead_segments: int) -> int:
    """Slots the producer can see filled immediately before a natural decision."""
    maxsize = int(getattr(queue, "maxsize", 0) or 0)
    if maxsize > 0:
        return max(0, maxsize - 1)
    return max(0, int(lookahead_segments) - 1)


def _runway_fill_needed(queue: asyncio.Queue[Segment], state: StationState) -> bool:
    """Whether the producer should keep filling past lookahead to build seconds runway."""
    if RUNWAY_FLOOR_SECONDS <= 0 or _producer_buffered_seconds(queue, state) >= RUNWAY_FLOOR_SECONDS:
        return False
    maxsize = int(getattr(queue, "maxsize", 0) or 0)
    return maxsize > 0 and queue.qsize() < maxsize


def _should_defer_for_runway(
    queue: asyncio.Queue[Segment], state: StationState, lookahead_segments: int
) -> tuple[bool, float]:
    """Return whether optional speech should yield to music, plus observed seconds."""
    buffered = _producer_buffered_seconds(queue, state)
    if RUNWAY_FLOOR_SECONDS <= 0 or buffered >= RUNWAY_FLOOR_SECONDS:
        return False, buffered

    # The producer only makes a natural pacing decision when it is below the
    # bounded queue's hard cap. If the observed queue is already as full as it
    # can get before this decision, the fixed seconds floor is unreachable with
    # the current content mix; let the due speech air instead of starving it.
    observable_slots = _max_observable_runway_slots(queue, lookahead_segments)
    if observable_slots == 0 or queue.qsize() >= observable_slots:
        return False, buffered
    return True, buffered


def _forget_banter_round(names: set[str]) -> None:
    """Drop one mode's packaged breaks from the no-repeat memory, keeping the rest."""
    kept = [name for name in _recently_played_clips if name not in names]
    logger.info("Packaged host breaks start a new round after %d picks", len(_recently_played_clips) - len(kept))
    _recently_played_clips.clear()
    _recently_played_clips.extend(kept)


def _pick_canned_clip(
    subdir: str,
    *,
    state: StationState | None = None,
    mode: Literal["normal", "super_italian"] = "normal",
    previous_starter_id: str = "",
    allow_special: bool = True,
) -> Path | None:
    """Pick reviewed, content-addressed recovery or neutral banter speech."""

    # Welcome globs were connection-edge speech sources and remain disabled.
    # Neutral banter may participate only when its transcript and hash are
    # explicitly present in the fail-closed spoken-asset manifest.
    if subdir not in {"recovery", "banter"}:
        return None
    if subdir == "banter" and state is not None and state.canned_clips_streamed >= SHAREWARE_CANNED_LIMIT:
        return None
    if subdir not in _canned_clip_cache:
        _canned_clip_cache[subdir] = declared_spoken_asset_entries(subdir, assets_root=_DEMO_ASSETS_DIR)
    entries = _canned_clip_cache[subdir]
    if not entries:
        return None

    if subdir == "banter":
        entries = [entry for entry in entries if entry.mode == mode]
        exact = [
            entry
            for entry in entries
            if entry.required_previous_starter_id
            and entry.required_previous_starter_id == previous_starter_id
            and not entry.special
        ]
        evergreen = [entry for entry in entries if not entry.required_previous_starter_id and not entry.special]
        specials = [entry for entry in entries if not entry.required_previous_starter_id and entry.special]
    else:
        exact = []
        evergreen = entries
        specials = []
    select_special = allow_special and bool(specials) and random.random() < PACKAGED_BANTER_SPECIAL_CHANCE

    def _fresh(candidates: list[SpokenAssetEntry], used: Collection[str]) -> list[SpokenAssetEntry]:
        return [
            entry
            for entry in candidates
            if (subdir != "banter" or Path(entry.relative_path).name not in used)
            and _clip_is_serviceable(_DEMO_ASSETS_DIR / entry.relative_path)
        ]

    def _eligible_pool(used: Collection[str]) -> list[SpokenAssetEntry]:
        exact_fresh = _fresh(exact, used)
        if exact_fresh:
            # A verified exact predecessor is a one-shot adjacency opportunity.
            return exact_fresh
        evergreen_fresh = _fresh(evergreen, used)
        special_fresh = _fresh(specials, used) if allow_special else []
        if special_fresh and select_special:
            return special_fresh
        return evergreen_fresh

    eligible = _eligible_pool(_recently_played_clips)
    finished_round: set[str] = set()
    if not eligible and subdir == "banter":
        names = {Path(entry.relative_path).name for entry in entries}
        latest = next((name for name in reversed(_recently_played_clips) if name in names), None)
        if latest is not None:
            # Only this first pick leaves out the latest break. The rest of the
            # round may use it, so every break airs once before the next round.
            # A lone usable break may return once another mode's break came after it.
            finished_round = names
            eligible = _eligible_pool({latest}) or _eligible_pool({_recently_played_clips[-1]})
    if not eligible:
        return None
    entry = random.choice(eligible)
    pick = _DEMO_ASSETS_DIR / entry.relative_path
    # Hash only the selected declaration after consulting the metadata cache.
    # A changed packaged byte still fails closed without reading the entire
    # banter bank on the producer event loop.
    if not is_approved_spoken_asset(pick, assets_root=_DEMO_ASSETS_DIR):
        logger.warning("Rejecting packaged %s clip after manifest/hash admission failed: %s", subdir, pick)
        _canned_clip_cache.pop(subdir, None)
        return None
    if subdir == "banter":
        if finished_round:
            _forget_banter_round(finished_round)
        _recently_played_clips.append(pick.name)
    return pick


AdProgrammeBlock = Literal["no_ad_brands", "no_ad_route", "no_ai_key"]


def _active_spoken_mode(config: StationConfig) -> Literal["normal", "super_italian"]:
    return "super_italian" if config.super_italian_mode else "normal"


def _packaged_ad_entries(config: StationConfig) -> list[SpokenAssetEntry]:
    """Return cheap, policy-valid candidates for the active language mode."""

    if "ads" not in _canned_clip_cache:
        _canned_clip_cache["ads"] = declared_spoken_asset_entries("ads", assets_root=_DEMO_ASSETS_DIR)
    mode = _active_spoken_mode(config)
    return [
        entry
        for entry in _canned_clip_cache["ads"]
        if entry.mode == mode
        and entry.relative_path not in _known_invalid_packaged_ads
        and _clip_is_serviceable(_DEMO_ASSETS_DIR / entry.relative_path)
    ]


def packaged_ad_programme_available(config: StationConfig) -> bool:
    """Whether an active-mode packaged bank has at least one usable declaration."""

    return bool(_packaged_ad_entries(config))


def _live_ad_programme_block(config: StationConfig, state: StationState | None = None) -> AdProgrammeBlock | None:
    """Name what stops live ad writing without considering packaged audio."""

    if not any(brand.cast_eligible for brand in config.ads.brands):
        return "no_ad_brands"
    if not config.anthropic_api_key and not config.openai_api_key:
        return "no_ai_key"
    if not _sw.has_script_llm(config, caller="ad"):
        return "no_ad_route"
    if state is not None and _every_writing_key_refused(config, state):
        return "no_ai_key"
    return None


def _packaged_ad_fingerprint(path: Path) -> tuple[tuple[int, ...], ...] | None:
    try:
        return tuple(
            (s.st_dev, s.st_ino, s.st_size, s.st_mtime_ns, s.st_ctime_ns)
            for s in (path.stat(), (_DEMO_ASSETS_DIR / "spoken_assets.json").stat())
        )
    except OSError:
        return None


def _packaged_ad_shuffle_deferred(bank: list[SpokenAssetEntry], heard: list[str]) -> set[str]:
    """Spread a shared sentence without changing any recording's chance at each position.

    If K of N spots share a line, play at most one of them in the first
    N // K slots. After j other picks, keep K of N - K*j equally
    likely choices in contention for that line, so its marginal stays K / N.
    Deferred spots remain available if the preferred ones fail admission.
    """
    if not heard or len(heard) >= len(bank) // 2:
        return set()
    by_line: dict[str, set[str]] = {}
    for spot in bank:
        for line in re.split(r"(?<=[.!?])\s+", spot.transcript):
            by_line.setdefault(line, set()).add(spot.relative_path)
    overlaps = {frozenset(paths) for paths in by_line.values() if len(paths) > 1}
    if len(overlaps) != 1:
        return set()
    shared = overlaps.pop()
    if len(heard) >= len(bank) // len(shared):
        return set()
    if not shared.isdisjoint(heard):
        return set(shared)
    others = [
        spot.relative_path for spot in bank if spot.relative_path not in shared and spot.relative_path not in heard
    ]
    random.shuffle(others)
    return set(others[-len(heard) * (len(shared) - 1) :])


async def _select_packaged_ad_entry(
    config: StationConfig,
    state: StationState,
) -> tuple[SpokenAssetEntry, tuple[tuple[int, ...], ...]] | None:
    """Try unheard spots first, then start a different order if the bank allows it."""

    mode = _active_spoken_mode(config)
    reserved = set(state.ad_break_reservations.values())
    bank = _packaged_ad_entries(config)
    candidates = [entry for entry in bank if entry.relative_path not in reserved]
    if not candidates:
        return None
    most_recent = state.packaged_ad_history[-1] if state.packaged_ad_history else ""
    fresh = [entry for entry in candidates if entry.relative_path != most_recent]
    if fresh:
        candidates = fresh
    random.shuffle(candidates)
    heard = state.packaged_ad_rounds.get(mode)
    if heard:
        deferred = _packaged_ad_shuffle_deferred(bank, heard)
        candidates.sort(
            key=lambda entry: (
                entry.relative_path in heard,
                entry.relative_path == heard[-1],
                entry.relative_path == heard[0],
                entry.relative_path in deferred,
            )
        )
    for entry in candidates:
        path = _DEMO_ASSETS_DIR / entry.relative_path
        fingerprint = _packaged_ad_fingerprint(path)
        approved = await asyncio.to_thread(approved_spoken_asset_entry, path, assets_root=_DEMO_ASSETS_DIR)
        if approved != entry or fingerprint is None or _packaged_ad_fingerprint(path) != fingerprint:
            _known_invalid_packaged_ads.add(entry.relative_path)
            logger.warning("Rejecting packaged ad after manifest/hash admission failed: %s", path)
            continue
        if _active_spoken_mode(config) != mode:
            return None
        return approved, fingerprint
    return None


@dataclass(frozen=True, repr=False)
class _PackagedAdPlaybackCheck:
    config: StationConfig
    mode: str
    path: Path
    fingerprint: tuple[tuple[int, ...], ...]

    def is_current(self) -> bool:
        return _active_spoken_mode(self.config) == self.mode and _packaged_ad_fingerprint(self.path) == self.fingerprint

    def __call__(self) -> bool:
        return self.is_current()


async def _packaged_ad_segment(config: StationConfig, state: StationState) -> Segment | None:
    """Build a direct, zero-render segment from the reviewed active-mode bank."""

    selected = await _select_packaged_ad_entry(config, state)
    if selected is None:
        return None
    entry, fingerprint = selected
    path = _DEMO_ASSETS_DIR / entry.relative_path
    mode = entry.mode
    segment = Segment(
        type=SegmentType.AD,
        path=path,
        duration_sec=entry.duration_seconds,
        ephemeral=False,
        metadata={
            "type": "ad_break",
            "brands": [entry.title],
            "spots": 1,
            "title": entry.title,
            "cast": list(entry.cast),
            "roles_used": list(entry.cast),
            "transcript": entry.transcript,
            "packaged": True,
            "provenance": "packaged",
            "generation_cost_usd": 0.0,
            "mode": entry.mode,
            "language": entry.language,
            "duration_seconds": entry.duration_seconds,
            "duration_ms": round(entry.duration_seconds * 1000),
            "packaged_ad_id": entry.relative_path,
            "has_music_tail": False,
            "transition_track_ref": "",
            "clip_audio_class": _CLIP_AUDIO_CLASS_SPEECH,
        },
    )
    # Hash off-loop, then reject any file/approval change before playback.
    segment.playback_start_callback = _PackagedAdPlaybackCheck(config, mode, path, fingerprint)
    state.last_ad_script = {
        "brands": list(segment.metadata["brands"]),
        "texts": [entry.transcript],
        "summaries": [entry.transcript],
        "formats": ["packaged"],
        "spots": 1,
        "sonic_worlds": [],
        "roles_used": [list(entry.cast)],
        "packaged": True,
    }
    return segment


def _packaged_ad_aired_callback(state: StationState, segment: Segment) -> Callable[[], None]:
    """Build the history/pacing commit for one packaged spot."""

    metadata = segment.metadata
    mode = str(metadata["mode"])
    identity = str(metadata["packaged_ad_id"])
    title = str(metadata.get("title") or "Packaged advertisement")
    transcript = str(metadata.get("transcript") or "")

    def _commit() -> None:
        heard = state.packaged_ad_rounds.setdefault(mode, [])
        if identity in heard:
            heard.clear()
        heard.append(identity)
        state.after_ad(brands=[title])
        state.record_ad_spot(brand=title, summary=transcript)

    return _commit


async def _recorded_news_flash(line: str, config: StationConfig) -> SpokenAssetEntry | None:
    """Return the intact recording of a stock news line, or None to have it voiced live.

    With a script LLM the station's own hosts voice their breaks live, so a
    recording airs there only while its host still has the shipped name and voice.
    """

    if "news" not in _canned_clip_cache:
        _canned_clip_cache["news"] = declared_spoken_asset_entries("news", assets_root=_DEMO_ASSETS_DIR)
    entry = next((item for item in _canned_clip_cache["news"] if item.transcript == line), None)
    if entry is None:
        return None
    if _sw.has_script_llm(config):
        reader = entry.cast[0]
        shipped_voice = shipped_host_voices(assets_root=_DEMO_ASSETS_DIR).get(reader)
        if not any(host.name == reader and host.voice == shipped_voice for host in config.hosts):
            return None
    path = _DEMO_ASSETS_DIR / entry.relative_path
    if await asyncio.to_thread(approved_spoken_asset_entry, path, assets_root=_DEMO_ASSETS_DIR) != entry:
        logger.warning("Recorded news flash is missing or changed, voicing it live: %s", path)
        return None
    return entry


def _use_news_line_when_heard(segment: Segment, line: str) -> None:
    """Count a queued stock news line as used only once a listener hears it."""

    heard = False

    def _mark_heard() -> None:
        nonlocal heard
        heard = True

    def _return_unheard() -> None:
        if not heard:
            _sw.return_news_flash_line(line, finished=True)

    segment.audible_callback = _mark_heard
    segment.release_callback = _return_unheard


def _is_packaged_ad_segment(segment: Segment) -> bool:
    return segment.type is SegmentType.AD and bool(segment.metadata.get("packaged"))


def _packaged_ad_mode_is_current(config: StationConfig, segment: Segment) -> bool:
    return not _is_packaged_ad_segment(segment) or segment.metadata.get("mode") == _active_spoken_mode(config)


def ad_programme_block(config: StationConfig, state: StationState | None = None) -> AdProgrammeBlock | None:
    """Name what stops the station making a real advertisement, or ``None``."""

    if packaged_ad_programme_available(config):
        return None
    return _live_ad_programme_block(config, state)


def _every_writing_key_refused(config: StationConfig, state: StationState) -> bool:
    """Whether every keyed provider with an ad route was definitively refused."""

    statuses = []
    if config.anthropic_api_key and _sw.resolve_model(config.models, "ad", "anthropic"):
        statuses.append(state.anthropic_key_status)
    if config.openai_api_key and _sw.resolve_model(config.models, "ad", "openai"):
        statuses.append(state.openai_key_status)
    return bool(statuses) and all(status == "rejected" for status in statuses)


def ad_programme_available(config: StationConfig, state: StationState | None = None) -> bool:
    """Whether the station can currently produce a real advertisement."""

    return ad_programme_block(config, state) is None


def next_segment_type_for(state: StationState, config: StationConfig) -> SegmentType:
    """Choose what can air now, holding an unavailable ad at its due threshold."""

    state.ad_programme_available = ad_programme_available(config, state)
    if not state.ad_programme_available:
        state.songs_since_ad = min(state.songs_since_ad, config.pacing.songs_between_ads)
    if state.ad_break_reservations and state.force_next is not SegmentType.AD:
        # Keep the counter owed while preventing the same natural break from
        # filling every lookahead slot before its first listener-audible chunk.
        owed = state.songs_since_ad
        state.songs_since_ad = min(owed, max(config.pacing.songs_between_ads - 1, 0))
        try:
            return next_segment_type(state, config.pacing)
        finally:
            state.songs_since_ad = owed
    return next_segment_type(state, config.pacing)


def _drop_unmakeable_forced_ad(state: StationState, config: StationConfig) -> bool:
    """Drop a forced ad the station cannot make before any branch consumes it."""

    if state.force_next is not SegmentType.AD or ad_programme_available(config, state):
        return False
    state.clear_force_next()
    displaced_operator_pick = state.operator_force_pending
    if displaced_operator_pick is SegmentType.AD:
        state.operator_force_pending = None
    elif displaced_operator_pick is not None:
        state.set_force_next(displaced_operator_pick)
    logger.info("Dropped a forced ad: the station cannot write one right now")
    return True


def _queued_predecessor_starter_id(queue: asyncio.Queue[Segment]) -> str:
    """Return a proven adjacent starter id, or empty when adjacency is uncertain."""

    # asyncio.Queue has no public snapshot API. This synchronous peek is safe in
    # the producer's event-loop turn and fails closed to evergreen copy if a
    # future implementation stops exposing its deque.
    internal = getattr(queue, "_queue", None)
    if not internal:
        return ""
    predecessor = list(internal)[-1]
    if predecessor.type != SegmentType.MUSIC:
        return ""
    return _starter_id_for_segment_metadata(predecessor.metadata)


def _starter_id_for_segment_metadata(metadata: object) -> str:
    if not isinstance(metadata, dict):
        return ""
    source_kind = str(
        metadata.get(SEGMENT_PLAYLIST_SOURCE_KIND_KEY)
        or metadata.get("source_kind")
        or metadata.get("audio_source")
        or ""
    )
    if source_kind != "starter":
        return ""
    return str(metadata.get("provider_track_id") or "")


def _pick_packaged_banter_clip(
    queue: asyncio.Queue[Segment],
    state: StationState,
    config: StationConfig,
    *,
    contextual: bool,
) -> Path | None:
    """Pick mode-safe banter; admit track-bound or special copy only naturally."""

    mode: Literal["normal", "super_italian"] = "super_italian" if config.super_italian_mode else "normal"
    previous_starter_id = _queued_predecessor_starter_id(queue) if contextual else ""
    return _pick_canned_clip(
        "banter",
        state=state,
        mode=mode,
        previous_starter_id=previous_starter_id,
        allow_special=contextual,
    )


def _canned_clip_required_previous_starter_id(path: Path | None) -> str:
    """Return the exact-track dependency carried by a selected packaged clip."""

    if path is None:
        return ""
    try:
        relative_path = Path(path).resolve().relative_to(_DEMO_ASSETS_DIR.resolve()).as_posix()
    except (OSError, RuntimeError, ValueError):
        return ""
    for entry in _canned_clip_cache.get("banter", ()):
        if entry.relative_path == relative_path:
            return entry.required_previous_starter_id
    return ""


def _resolve_sweeper_voice(config: StationConfig) -> tuple[str, str, str, HostPersonality | None]:
    """Return sweeper routing plus the host when a host supplies the voice.

    A configured sonic-brand voice remains its own V2-compatible route.  When
    the station falls back to Marco or Giulia, retain the full host object so
    plain non-banter speech still reaches that host's selected V3 model.
    """
    sb = config.sonic_brand
    sweeper_voice = sb.sweeper_voice
    sweeper_engine = sb.sweeper_engine
    sweeper_fallback = sb.sweeper_edge_fallback_voice
    sweeper_host: HostPersonality | None = None
    if not sweeper_voice:
        sweeper_host = random.choice(_sw._regular_hosts(config))
        sweeper_voice = sweeper_host.voice
        sweeper_engine = sweeper_host.engine
        sweeper_fallback = sweeper_host.edge_fallback_voice
    return sweeper_voice, sweeper_engine, sweeper_fallback, sweeper_host


def _host_tts_kwargs(host: HostPersonality | None) -> dict[str, Any]:
    """Return the non-delivery TTS routing fields owned by a host, if any."""
    if host is None:
        return {}
    return {
        "voice_settings": host.voice_settings,
        "elevenlabs_model": host.elevenlabs_model,
        "delivery_profile": host.delivery_profile,
        "host_name": host.name,
    }


async def _render_sweeper_audio(
    text: str,
    config: StationConfig,
    state: StationState,
    *,
    prefix: str,
    validate_dry: bool = False,
) -> Path:
    """Render a short station-imaging sweeper with the configured voice and sting."""
    sweeper_voice, sweeper_engine, sweeper_fallback, sweeper_host = _resolve_sweeper_voice(config)
    audio_path = config.tmp_dir / f"{prefix}_{uuid4().hex[:8]}.mp3"
    with _timed_render_stage(state, "tts"):
        await synthesize(
            text,
            sweeper_voice,
            audio_path,
            engine=sweeper_engine,
            edge_fallback_voice=sweeper_fallback,
            **_host_tts_kwargs(sweeper_host),
            state=state,
        )
    if validate_dry:
        try:
            with _timed_render_stage(state, "quality"):
                await asyncio.to_thread(validate_segment_audio, audio_path, SegmentType.SWEEPER)
        except (AudioQualityError, AudioToolError):
            audio_path.unlink(missing_ok=True)
            raise
    loop = asyncio.get_running_loop()
    sting_path = config.tmp_dir / f"{prefix}_sting_{uuid4().hex[:8]}.mp3"
    mixed_path = config.tmp_dir / f"{prefix}_mixed_{uuid4().hex[:8]}.mp3"
    dry_sweeper_path = audio_path
    try:
        with _timed_render_stage(state, "mix"):
            imaging_lib = _make_imaging_lib(config)
            await loop.run_in_executor(None, imaging_lib.pick_sweeper_sting, sting_path)
            await loop.run_in_executor(None, mix_voice_with_sting, audio_path, sting_path, mixed_path)
    except Exception:
        mixed_path.unlink(missing_ok=True)
        dry_sweeper_path.unlink(missing_ok=True)
        raise
    finally:
        sting_path.unlink(missing_ok=True)
    dry_sweeper_path.unlink(missing_ok=True)
    return mixed_path


async def _build_recovery_sweeper_segment(config: StationConfig, state: StationState) -> Segment:
    """Build a branded rescue sweeper before falling through to emergency tone."""
    station_name = config.display_station_name or config.station.name
    sweeper_text = random.choice(RECOVERY_SWEEPER_LINES).format(station=station_name)
    audio_path = await _render_sweeper_audio(
        sweeper_text,
        config,
        state,
        prefix="recovery_sweeper",
        validate_dry=True,
    )
    try:
        await asyncio.to_thread(validate_segment_audio, audio_path, SegmentType.SWEEPER)
    except (AudioQualityError, AudioToolError):
        audio_path.unlink(missing_ok=True)
        raise
    return Segment(
        type=SegmentType.SWEEPER,
        path=audio_path,
        metadata={
            "type": "sweeper",
            "text": sweeper_text,
            "title": "Recovery sweeper",
            "error_recovery": True,
            "rescue": True,
            "clip_audio_class": _CLIP_AUDIO_CLASS_UNKNOWN,
        },
        ephemeral=True,
    )


async def _prefetch_next(
    state: StationState,
    config: StationConfig,
    _failed_keys: set[str] | None = None,
) -> None:
    """Pre-normalize the predicted next music track into the norm cache.

    Fires as a background task immediately after a music segment is queued so
    that slow-hardware normalization (~75s on Pi) completes during the current
    track's playback (~3-4 min) rather than after the queue drains.

    Uses a non-mutating peek: finds the first accepted track outside the
    repeat-cooldown window without calling select_next_track (which has
    weighted-random side effects). Falls back to the first accepted track if all
    accepted tracks are in cooldown.
    Non-fatal — any failure is swallowed after a DEBUG log.

    _failed_keys: caller-owned set; on failure the candidate's cache_key is added
    so the caller can skip it on the next cycle, preventing repeated retries of
    the same broken track on slow hardware.
    """
    norm_path: Path | None = None
    candidate_key: str | None = None
    try:
        if not state.playlist:
            return
        cooldown = config.playlist.repeat_cooldown
        recent_keys = {t.cache_key for t in list(state.played_tracks)[-cooldown:]}
        eligible_tracks = [
            t
            for t in state.playlist
            if not _is_session_rejected_without_concrete_source(t, config)
            and (_failed_keys is None or t.cache_key not in _failed_keys)
        ]
        if not eligible_tracks:
            logger.debug("Prefetch: no accepted music candidates remain")
            return
        candidate = next(
            (t for t in eligible_tracks if t.cache_key not in recent_keys),
            eligible_tracks[0],
        )
        candidate_key = candidate.cache_key
        norm_cached = _normalized_cache_path(candidate, config)
        if norm_cached.exists():
            logger.debug("Prefetch: norm already cached for %s", candidate.display)
            return
        logger.info("Prefetch: pre-normalizing %s in background", candidate.display)
        rendered = await _render_music_track(
            candidate,
            config,
            temp_prefix="prefetch",
            context="prefetch",
            cache_write_required=True,
            background=True,
            playlist=state.playlist,
        )
        if rendered is None:
            logger.debug("Prefetch: skipping invalid download for %s", candidate.display)
            return
        norm_path = None if rendered.cache_hit else rendered.path
        logger.info("Prefetch: cached norm for %s", candidate.display)
    except asyncio.CancelledError:
        logger.debug("Prefetch task cancelled")
        raise
    except Exception as exc:
        logger.debug("Prefetch failed (non-fatal): %s", exc)
        if _failed_keys is not None and candidate_key is not None:
            _failed_keys.add(candidate_key)
    finally:
        if norm_path is not None:
            norm_path.unlink(missing_ok=True)


async def queue_first_listen_banter(
    queue: asyncio.Queue[Segment],
    state: StationState,
    config: StationConfig,
    *,
    stale_check: StaleCheck,
) -> bool:
    """Admit the reviewed invitation once, between the two startup songs."""
    relative = "banter/20-special-third-chair.mp3"
    if _stale_check_reason(stale_check) is not None:
        return False
    try:
        entry = next(
            (
                item
                for item in declared_spoken_asset_entries("banter", assets_root=_DEMO_ASSETS_DIR)
                if item.relative_path == relative
            ),
            None,
        )
        if (
            entry is None
            or entry.kind != "speech"
            or entry.language != "en"
            or entry.mode != "normal"
            or not entry.special
            or entry.required_previous_starter_id
        ):
            return False
        path = _DEMO_ASSETS_DIR / relative
        if not await asyncio.to_thread(is_approved_spoken_asset, path, assets_root=_DEMO_ASSETS_DIR):
            return False
        duration = await asyncio.to_thread(_probe_segment_duration, path)
        if not math.isfinite(duration) or duration <= 0:
            return False
        lines = [{"host": "Radio", "text": "(pre-recorded banter)"}]
        segment = Segment(
            type=SegmentType.BANTER,
            path=path,
            duration_sec=duration,
            ephemeral=False,
            metadata={
                "type": "banter",
                "title": "The third chair",
                "canned": True,
                "host": "",
                "lines": lines,
                "has_music_tail": False,
                "transition_track_ref": "",
                "clip_audio_class": _CLIP_AUDIO_CLASS_UNKNOWN,
            },
        )
        if not await _enqueue_with_egress(queue, state, config, segment, stale_check=stale_check):
            return False
        state.after_banter()
        state.last_banter_script = lines
        state.last_state_change_at = time.time()
        _recently_played_clips.append(path.name)
        logger.info("Queued First Listen host break: %s", path.name)
        return True
    except Exception:
        logger.warning("First Listen host break unavailable; keeping music moving", exc_info=True)
        return False


async def prewarm_first_segment(
    queue: asyncio.Queue[Segment],
    state: StationState,
    config: StationConfig,
    *,
    stale_check: StaleCheck | None = None,
) -> bool:
    """Pre-produce one music segment at startup so audio is ready before any listener connects.

    Returns True if a segment was queued, False on failure (non-fatal).

    ``stale_check`` lets a caller that owns a bounded startup sequence fence this
    admission with its own revocation rule. The First Listen opening needs it:
    its wait is shielded, so an in-flight render outlives the timeout and would
    otherwise land after ordinary production has already started. Cancellation
    alone cannot guarantee that, because work can outlive its awaiter — the
    fence at the admission boundary is the guarantee.
    """
    # Settle capability before early returns so the first schedule preview
    # cannot promise an ad the station cannot make.
    state.ad_programme_available = ad_programme_available(config, state)
    if not state.playlist:
        return False
    if state.session_stopped:
        logger.info("Skipping prewarm: session is stopped")
        return False
    # Gate on source_revision (a true source switch via switch_playlist), NOT the broad
    # playlist_revision: a benign in-place edit (shuffle/add/move/enrich) bumps
    # playlist_revision but leaves the prewarmed song on the current source, so it must
    # keep the instant-audio pre-roll rather than throw it away.
    generation_source_revision = state.source_revision
    generation_source_readiness = state.source_readiness
    generation_chaos_epoch = state.chaos_cutover_epoch
    generation_continuity_epoch = state.continuity_epoch

    def _prewarm_stale_reason() -> str | None:
        if stale_check is not None:
            owner_reason = stale_check()
            if owner_reason:
                return owner_reason if isinstance(owner_reason, str) else GenerationWasteReason.STALE_CONTINUITY
        if state.session_stopped:
            return GenerationWasteReason.SESSION_STOPPED
        if state.source_revision != generation_source_revision:
            return GenerationWasteReason.STALE_SOURCE
        if state.chaos_cutover_epoch != generation_chaos_epoch:
            return GenerationWasteReason.STALE_CHAOS
        if state.continuity_epoch != generation_continuity_epoch:
            return GenerationWasteReason.STALE_CONTINUITY
        return None

    try:
        track = _select_accepted_music_track(state, config, queue)
        if track is None:
            return False
        logger.info("Pre-warming first track: %s", track.display)
        rendered = await _render_music_track(
            track,
            config,
            temp_prefix="music",
            context="prewarm",
            playlist=state.playlist,
            source_readiness=generation_source_readiness,
        )
        if rendered is None:
            generation_source_readiness.mark_failure(track.source, "A source candidate could not be prepared")
            return False
        loop = asyncio.get_running_loop()
        norm_path = rendered.path
        if track.source != "starter" and not os.environ.get("MAMMAMIRADIO_SKIP_QUALITY_GATE"):
            try:
                await loop.run_in_executor(None, validate_segment_audio, norm_path, SegmentType.MUSIC)
            except AudioToolError as exc:
                logger.warning("Audio tool unavailable, skipping prewarm quality check: %s", exc)
            except AudioQualityError as exc:
                generation_source_readiness.mark_failure(
                    track.source,
                    "A source candidate did not pass audio checks",
                )
                logger.warning("Prewarm quality gate rejected track (%s): %s", norm_path.name, exc)
                _record_generated_waste(
                    state,
                    SegmentType.MUSIC,
                    norm_path,
                    GenerationWasteReason.QUALITY_GATE_REJECT,
                    duration_sec=(track.duration_ms or 0) / 1000.0,
                    ephemeral=not rendered.cache_hit,
                )
                # A quality rejection means this normalization is not safe
                # recovery media either. Remove the cache copy as well as the
                # transient render so a later rescue path cannot select it.
                rendered.cache_path.unlink(missing_ok=True)
                if not rendered.cache_hit:
                    norm_path.unlink(missing_ok=True)
                return False
        if generation_source_revision != state.source_revision:
            logger.info("Discarding stale prewarm segment after source switch")
            prewarm_segment = Segment(
                type=SegmentType.MUSIC,
                path=norm_path,
                duration_sec=(track.duration_ms or 0) / 1000.0,
                ephemeral=not rendered.cache_hit,
            )
            state.record_discard(prewarm_segment, reason=GenerationWasteReason.STALE_SOURCE)
            if not rendered.cache_hit:
                norm_path.unlink(missing_ok=True)
            return False
        if generation_chaos_epoch != state.chaos_cutover_epoch:
            logger.info("Discarding stale prewarm segment after chaos cutover")
            prewarm_segment = Segment(
                type=SegmentType.MUSIC,
                path=norm_path,
                duration_sec=(track.duration_ms or 0) / 1000.0,
                ephemeral=not rendered.cache_hit,
            )
            state.record_discard(prewarm_segment, reason=GenerationWasteReason.STALE_CHAOS)
            if not rendered.cache_hit:
                norm_path.unlink(missing_ok=True)
            return False
        if generation_continuity_epoch != state.continuity_epoch:
            logger.info(
                "Discarding stale prewarm segment after continuity epoch changed captured_epoch=%d current_epoch=%d",
                generation_continuity_epoch,
                state.continuity_epoch,
            )
            prewarm_segment = Segment(
                type=SegmentType.MUSIC,
                path=norm_path,
                duration_sec=(track.duration_ms or 0) / 1000.0,
                ephemeral=not rendered.cache_hit,
            )
            state.record_discard(prewarm_segment, reason=GenerationWasteReason.STALE_CONTINUITY)
            if not rendered.cache_hit:
                norm_path.unlink(missing_ok=True)
            return False
        rationale = generate_track_rationale(track, source=state.playlist_source, listener=state.listener)
        crate = classify_track_crate(track, state.playlist_source)
        segment = Segment(
            type=SegmentType.MUSIC,
            path=norm_path,
            duration_sec=(track.duration_ms or 0) / 1000.0,
            metadata={
                "title": track.display,
                "artist": track.artist,
                "title_only": track.title,
                "youtube_id": track.youtube_id,
                "spotify_id": track.spotify_id,
                "album_art": track.album_art,
                "duration_ms": track.duration_ms,
                "provider_track_id": track.provider_track_id,
                "music_attribution": track.attribution.to_dict() if track.attribution else None,
                "rationale": rationale,
                "crate": crate,
                "audio_source": "starter" if track.source == "starter" else "prewarm",
                "source_kind": track.source,
                "clip_audio_class": _CLIP_AUDIO_CLASS_COMMERCIAL_MUSIC,
                "heading_id": track.heading_id,
            },
            ephemeral=not rendered.cache_hit,
        )
        if track.source != "starter":
            segment.duration_sec = await loop.run_in_executor(None, _probe_segment_duration, norm_path)
        # Post-egress stale check: the egress encode (FM broadcast chain) runs inside the
        # funnel before queue.put, and a source switch, chaos cutover, or continuity
        # reservation landing during it
        # would purge the queue first — then this put would land a stale pre-roll. Re-check
        # at the last moment so a switch during egress discards the pre-roll instead (#665).
        if not await _enqueue_with_egress(
            queue,
            state,
            config,
            segment,
            stale_check=_prewarm_stale_reason,
            admission_callback=partial(_reserve_music_segment, state, track),
        ):
            return False
        generation_source_readiness.mark_playable(track.source)
        _arm_accepted_heading_announcement(state, track)
        state.after_music(track)
        _remember_rendered_music(rendered, state)
        logger.info("Pre-warmed first segment: %s (ready for instant playback)", track.display)
        return True
    except Exception:
        logger.warning("Pre-warm failed (non-fatal, producer will generate normally)", exc_info=True)
        return False


async def _fire_interrupt(
    state: StationState,
    spec: InterruptSpec,
    queue: asyncio.Queue[Segment],
    skip_event: asyncio.Event | None,
    *,
    enforce_global_cooldown: bool = False,
    bridge_tmp_dir: Path | None = None,
    directive_source: str = "ha",
    return_outcome: bool = False,
) -> bool | InterruptFireOutcome:
    """Immediately interrupt the stream with bridge audio + pissed banter.

    Uses the manifest-validated packaged emergency tone as the bridge clip,
    drains the lookahead queue, injects the directive, and fires ``skip_event``
    to cut the current segment. Every interrupt source uses the same packaged
    tone regardless of ``spec.urgency``. Failed validation preserves playback.

    Returns a boolean by default. ``return_outcome=True`` distinguishes a fired
    interrupt from cooldown, bridge-validation, and queue-drain failures.
    Per-entity cooldowns are enforced upstream by ``check_reactive_triggers``.
    """
    # Retained as a call-site-compatible diagnostic hook; bridge generation no
    # longer writes a temporary file because the fallback is bundled.
    _ = bridge_tmp_dir
    now = time.time()
    if enforce_global_cooldown:
        elapsed = now - state.last_interrupt_ts
        if elapsed < _GLOBAL_INTERRUPT_COOLDOWN_SECONDS:
            logger.info(
                "Interrupt suppressed — global cooldown %ds remaining",
                int(_GLOBAL_INTERRUPT_COOLDOWN_SECONDS - elapsed),
            )
            return _interrupt_fire_result("cooldown", return_outcome=return_outcome)
    # Validate the replacement before changing cooldown, continuity, or prior
    # interrupt state. An unavailable bridge must leave playback untouched.
    emergency_tone = _DEMO_ASSETS_DIR / "recovery" / "emergency_tone.mp3"
    if not is_approved_packaged_audio_asset(emergency_tone, assets_root=_DEMO_ASSETS_DIR):
        logger.error("Interrupt bridge assets are unavailable; aborting interrupt to preserve current audio")
        return _interrupt_fire_result("bridge_unavailable", return_outcome=return_outcome)

    state.last_interrupt_ts = now

    # Release any bridge clip a prior interrupt generated but never played.
    if (
        state.interrupt_slot_ephemeral
        and state.interrupt_slot is not None
        and not _is_packaged_asset(state.interrupt_slot)
    ):
        state.interrupt_slot.unlink(missing_ok=True)
    state.interrupt_slot = None
    state.interrupt_slot_ephemeral = False
    state.interrupt_slot_source = ""
    state.interrupt_slot_home_context_generation = None
    # A hard interrupt supersedes every prior continuity reservation. Clear the
    # out-of-band slot before committing the interrupt bridge so playback cannot
    # serve stale control audio between that bridge and the urgent banter.
    discard_continuity_slot(state)

    # Commit the bridge before touching the ready queue. This synchronous step
    # cannot expose a drained queue to playback.
    state.interrupt_slot = emergency_tone
    state.interrupt_slot_source = directive_source
    if _home_owned_directive_source(directive_source):
        # Blank or unknown provenance fails closed as Home-owned, matching the
        # retirement rule: only proven studio sources may cross a Home privacy
        # cutover untagged.
        state.interrupt_slot_home_context_generation = state.home_context_policy_generation

    # Drain through the shared queue-mutation boundary so every segment is
    # settled even if one temporary-file unlink fails.  In particular, a
    # queued companionship cue must be abandoned before the interrupt fires,
    # and asyncio.Queue task accounting must stay balanced.
    purged = drop_matching_segments(
        queue,
        state,
        should_drop=lambda _segment: True,
        reason=GenerationWasteReason.INTERRUPT,
    )

    # A non-standard/broken queue can refuse a complete synchronous drain.
    # Retract whatever remains item by item — the urgent cut must not leak
    # buffered audio between the bridge and its banter, and a stranded handoff
    # successor must not survive its purged head.
    for residual_item in list(getattr(queue, "_queue", ())):
        try:
            removed = _remove_exact_queued_segment(queue, residual_item, state)
        except Exception:
            logger.error("Interrupt could not retract a residual queued segment", exc_info=True)
            removed = False
        # Retraction can also remove a handoff successor from this snapshot.
        if not any(item is residual_item for item in getattr(queue, "_queue", ())):
            residual_item.release()
        if not removed:
            continue
        try:
            state.record_discard(
                residual_item,
                reason=GenerationWasteReason.INTERRUPT,
                already_counted_in_produced=True,
            )
        except Exception:
            logger.warning("Interrupt accounting failed for %s; continuing cleanup", residual_item.path, exc_info=True)
        try:
            if residual_item.ephemeral and not _is_packaged_asset(residual_item.path):
                _unlink_path_best_effort(residual_item.path)
        except Exception:
            logger.warning("Interrupt file cleanup failed for %s; continuing", residual_item.path, exc_info=True)
        purged += 1

    residual = list(getattr(queue, "_queue", ()))
    if residual:
        # Preserve the remaining audio and abort before the bridge/Skip becomes
        # visible; otherwise those survivors would leak between the urgent cut
        # and its banter while the shadow falsely claimed an empty queue.
        state.queued_segments = [_queue_shadow_entry(segment) for segment in residual]
        state.interrupt_slot = None
        logger.error("Interrupt aborted because %d buffered segment(s) could not be drained", len(residual))
        return _interrupt_fire_result("queue_drain_failed", return_outcome=return_outcome)

    state.urgent_interrupt_drained_audio = purged > 0
    if purged:
        logger.info("Interrupt: purged %d buffered segments", purged)
    state.queued_segments.clear()
    state.continuity_epoch += 1
    # An urgent interrupt is a hard continuity break: the buffered tail is gone and the
    # current segment is cut below. Clear music adjacency so the urgent banter doesn't bed
    # a purged/cut song (the same stale-bleed class as the front-insert tail drop, #641).
    state.last_enqueued_type = None

    # Inject directive + cut the current segment. The bridge was already
    # committed above, so this remains immediate even under render pressure.
    # An interrupt clobbers whatever directive was pending. If that directive
    # carried an elected Moment Receipt (same-poll directive+interrupt election,
    # or a timer-poll interrupt landing on a waiting ritual directive), demote
    # it honestly — its recipe cooldown is already spent and it can never air.
    _mark_moment_dropped(
        state,
        state.ha_pending_directive_moment_id,
        "interrupt_override",
        "interrupt-override",
    )
    state.ha_pending_directive = spec.directive
    # Reactive-trigger interrupts carry no receipt; the ritual caller overwrites
    # this with its row id right after a successful fire.
    state.ha_pending_directive_moment_id = ""
    state.ha_pending_directive_source = directive_source
    state.chaos_pending = ChaosSubtype.URGENT_INTERRUPT
    # The interrupt supersedes any queued or in-flight operator Air Next. Its
    # continuity cut invalidates that render, so retaining attribution would
    # strand the one-at-a-time trigger guard after urgent cleanup.
    state.operator_force_pending = None
    # Safety belt if another path races the dedicated chaos-pending slot.
    state.urgent_interrupt_force_next_revision = state.set_force_next(SegmentType.BANTER)
    state.chaos_cutover_epoch += 1
    if skip_event is not None:
        skip_event.set()

    logger.info(
        "Interrupt fired: directive=%r urgency=%r bridge=%s",
        spec.directive,
        spec.urgency,
        state.interrupt_slot,
    )
    return _interrupt_fire_result("fired", return_outcome=return_outcome)


def _select_ad_wrapper_text(config: StationConfig, selector_name: str, legacy_name: str) -> str:
    """Select mode-aware ad-break wrapper copy through the host facade.

    Ad assembly runs in the producer, but the spoken-mode copy belongs to the
    host fallback catalog.  Resolve the selector at call time so hot reloads
    are observed and old third-party scriptwriter facades remain compatible
    while they are upgraded.  The legacy list is only a final safety net.
    """
    # ``station.language`` is an identity setting; only a Super Italian
    # Italian station should select the all-Italian wrapper inventory.  This
    # mirrors the host fallback language seam and keeps a non-Italian station
    # from receiving Italian ad packaging merely because the personality flag
    # is enabled.
    spoken_super_italian = bool(config.super_italian_mode and config.station.language == "it")
    selector = getattr(_sw, selector_name, None)
    if callable(selector):
        try:
            text = selector(spoken_super_italian)
        except Exception:  # pragma: no cover - fallback must never block audio
            text = ""
        if isinstance(text, str) and text.strip():
            return text.strip()

    # During a partial hot-reload the facade can briefly lag the extracted
    # fallback module.  Look it up dynamically before falling back to the
    # compatibility constants exported by scriptwriter.
    try:
        from mammamiradio.hosts import fallbacks as _fallbacks

        selector = getattr(_fallbacks, selector_name, None)
        if callable(selector):
            text = selector(spoken_super_italian)
            if isinstance(text, str) and text.strip():
                return text.strip()
    except Exception:  # pragma: no cover - compatibility path is best effort
        pass

    # A partial reload can leave only the historical Italian lists on the
    # facade. Never use those as a Normal Mode fallback: the language invariant
    # must survive even when the selector seam is temporarily unavailable.
    if spoken_super_italian:
        legacy = getattr(_sw, legacy_name, ())
        if isinstance(legacy, list | tuple) and legacy:
            return str(random.choice(legacy)).strip()

    normal_legacy_name = {
        "select_ad_break_intro": "AD_BREAK_NORMAL_INTROS",
        "select_ad_break_outro": "AD_BREAK_NORMAL_OUTROS",
    }.get(selector_name)
    if normal_legacy_name:
        normal_legacy = getattr(_sw, normal_legacy_name, ())
        if isinstance(normal_legacy, list | tuple) and normal_legacy:
            return str(random.choice(normal_legacy)).strip()
    if spoken_super_italian:
        return {
            "select_ad_break_intro": "E ora... un messaggio dai nostri sponsor!",
            "select_ad_break_outro": "Bene, siamo tornati!",
            "select_ad_promo_tag": "Messaggio promozionale.",
        }.get(selector_name, "Messaggio promozionale.")
    return {
        "select_ad_break_intro": "And now... a word from our sponsors, amici!",
        "select_ad_break_outro": "We're back, amici — right into the music!",
        "select_ad_promo_tag": "A word from our sponsors, amici.",
    }.get(selector_name, "A word from our sponsors, amici.")


def _select_ad_promo_tag(config: StationConfig) -> str:
    """Return the compliance tag for the active spoken mode."""
    # Keep this as a named seam separate from intro/outro selection: promo tags
    # are part of the final ad transcript and are measured as spoken content.
    return _select_ad_wrapper_text(config, "select_ad_promo_tag", "AD_PROMO_TAGS") or (
        "Messaggio promozionale."
        if config.super_italian_mode and config.station.language == "it"
        else "A word from our sponsors."
    )


def _best_effort_language_assessment(texts: list[str], config: StationConfig) -> dict | None:
    """Ask the shared language policy for non-blocking ledger telemetry."""
    assessor = getattr(_sw, "assess_spoken_texts", None)
    assessor_accepts_config = True
    if not callable(assessor):
        assessor = getattr(_sw, "assess_language", None)
        assessor_accepts_config = False
    if not callable(assessor):
        try:
            from mammamiradio.hosts import language_policy as _language_policy

            assessor = getattr(_language_policy, "assess_spoken_texts", None)
            assessor_accepts_config = True
            if not callable(assessor):
                assessor = getattr(_language_policy, "assess_language", None)
                assessor_accepts_config = False
        except Exception:  # pragma: no cover - policy module is optional during reload
            assessor = None
    if not callable(assessor):
        return None

    try:
        result = assessor(texts, config) if assessor_accepts_config else assessor(texts)
    except TypeError:
        if not assessor_accepts_config:
            return None
        try:
            result = assessor(texts, super_italian=bool(config.super_italian_mode))
        except Exception:  # pragma: no cover - telemetry must not affect audio
            return None
    except Exception:  # pragma: no cover - telemetry must not affect audio
        return None

    if isinstance(result, dict):
        return dict(result)
    # Dataclass-like assessments can be made JSON-safe without importing or
    # coupling the producer to the policy module's concrete result type.
    values = getattr(result, "__dict__", None)
    if isinstance(values, dict):
        assessment = {key: value for key, value in values.items() if isinstance(key, str)}
        for name in ("classified_tokens", "english_share", "italian_share", "is_short"):
            value = getattr(result, name, None)
            if isinstance(value, bool | int | float | str):
                assessment[name] = value
        return assessment
    # ``LanguageAssessment`` is a frozen, slotted dataclass, so it has no
    # ``__dict__``.  Copy its scalar fields explicitly without importing the
    # concrete class (the producer remains independent of policy internals).
    assessment = {}
    for name in (
        "total_tokens",
        "english_tokens",
        "italian_tokens",
        "unclassified_tokens",
        "classified_tokens",
        "english_share",
        "italian_share",
        "is_short",
        "is_empty",
    ):
        value = getattr(result, name, None)
        if isinstance(value, bool | int | float | str):
            assessment[name] = value
    if assessment:
        return assessment
    return None


def _shape_fields_from_commit(commit: object | None) -> tuple[str | None, str | None]:
    if commit is None:
        return None, None
    shape_id = getattr(commit, "exchange_shape_id", None)
    skip_reason = getattr(commit, "exchange_shape_skip_reason", None)
    return (
        shape_id if isinstance(shape_id, str) else None,
        skip_reason if isinstance(skip_reason, str) else None,
    )


def _shape_fields_for_final_banter(
    commit: object | None,
    *,
    truth_changed: bool,
) -> tuple[str | None, str | None]:
    """Expose shape intent only when the final dialogue used that directive."""

    if truth_changed:
        return None, "listener_truth_repair"
    if commit is None:
        # Normal shaped generations always return a commit carrying either the
        # selected shape or an explicit exclusion.  A missing commit means the
        # writer caught a generation failure and substituted stock dialogue.
        return None, "script_fallback"
    shape_id, skip_reason = _shape_fields_from_commit(commit)
    if shape_id is None and skip_reason is None:
        # Demo/no-LLM listener-request copy can carry its own deferred lifecycle
        # commit without ever entering the shape selector. Keep Tier-2 evidence
        # explicit instead of leaving an aired generated row ambiguous.
        return None, "script_fallback"
    return shape_id, skip_reason


def _banter_ledger_segment_id(
    attempt_id: str,
    *,
    canned: object | None,
    impossible_tts: bool,
) -> str | None:
    """Join Tier 3 only to the generated dialogue that actually reached audio."""

    if canned is not None or impossible_tts:
        return None
    return attempt_id or None


def _emit_segment_prepared(
    state,
    *,
    segment_id: str,
    role: str,
    final_script: list[str],
    collector,
    exchange_lines: list[dict[str, str]] | None = None,
    language_assessment: dict | None = None,
    line_accounting: dict | None = None,
    exchange_shape_id: str | None = None,
    exchange_shape_skip_reason: str | None = None,
) -> None:
    """Tier-2: record the FINAL spoken script (post-processing) for one segment.

    Joins back to the Tier-1 ``llm_call`` rows via ``llm_call_refs`` (the ids the
    collector accumulated while the segment's calls fanned out) and forward to the
    Tier-3 ``stream_result`` row via the shared ``segment_id``. Enabled-check first;
    never raises into the producer.
    """
    led = getattr(state, "ledger", None)
    if led is None or not led.enabled:
        return
    try:
        import time as _time

        from mammamiradio.core.ledger import SCHEMA_VERSION

        row = {
            "schema_version": SCHEMA_VERSION,
            "ts": _time.time(),
            "record": "segment_prepared",
            "segment_id": segment_id,
            "role": role,
            "final_script": final_script,
            "llm_call_refs": [c.get("llm_call_id") for c in collector.calls] if collector else [],
        }
        # Language policy telemetry is deliberately best-effort.  Keep it as a
        # structured child field so existing Tier-2 consumers can continue to
        # join on the stable row shape while the assessor evolves independently.
        if isinstance(language_assessment, dict):
            row["language_assessment"] = language_assessment
        # Present only when lines were actually lost, so its absence means a full
        # exchange rather than an unwritten field. Without it a short break and a
        # healthy one are indistinguishable on this row: `final_script` carries
        # the survivors, never the authored count.
        if isinstance(line_accounting, dict):
            row["line_accounting"] = line_accounting
        if exchange_lines is not None:
            row["exchange_lines"] = [dict(line) for line in exchange_lines]
        if exchange_shape_id is not None:
            row["exchange_shape_id"] = exchange_shape_id
        if exchange_shape_skip_reason is not None:
            row["exchange_shape_skip_reason"] = exchange_shape_skip_reason
        led.record(row)
    except Exception as exc:  # pragma: no cover - provenance must never break audio
        logger.debug("Provenance Tier-2 emit failed: %s", exc)


def _observe_home_context_director(state: StationState, config: StationConfig, context: HomeContext) -> None:
    """Refresh the director's strict projection without adding HA polling."""
    director = state.home_context_director
    if director is None:
        return
    observations: list[DirectorObservation] = []
    for entity in context.scored:
        try:
            observation = DirectorObservation.from_home_assistant_state(
                entity.entity_id,
                entity.raw_state,
                score=entity.score,
                area=entity.area,
            )
        except Exception:
            observation = None
        if observation is not None:
            observations.append(observation)
    try:
        # One load: policy_revision/muted/personal_moment_opt_ins are all slices
        # of the same normalized policy dict — three helper calls would re-lock
        # and re-stat the same file per HA refresh.
        policy = load_entity_policy(config.cache_dir)
        muted = policy.get("muted", {})
        opt_ins = policy.get("personal_moment_opt_ins", {})
        # Narrow-mode observations carry the synthetic ambient id, but an operator
        # may mute the real HA source. Expand so a muted real source suppresses its
        # synthetic projection the same way the fetch layer already does.
        muted_ids = expand_muted_with_ambient_sources(
            set(muted) if isinstance(muted, dict) else set(),
            context.ambient_sources,
        )
        director.observe(
            observations,
            policy_revision=int(policy.get("policy_revision", 0) or 0),
            muted_entity_ids=muted_ids,
            personal_moment_opt_ins=set(opt_ins) if isinstance(opt_ins, dict) else set(),
        )
    except Exception:
        logger.debug("Home context director observation failed", exc_info=True)


def _home_context_ready_for_first_moment(ha_cache: HomeContext) -> bool:
    if len(ha_cache.scored) < FIRST_HOME_CONTEXT_MIN_ENTITIES:
        return False
    if not (ha_cache.summary or "").strip():
        return False
    return any(
        any(str(getattr(entity, field, "") or "").strip() for field in ("area", "label_en", "label_it"))
        for entity in ha_cache.scored
    )


def _has_refresh_budget_context(ctx: HomeContext | None) -> bool:
    """True only for a genuinely populated context — not the empty timeout fallback.

    A successful fetch stamps ``timestamp`` (and usually fills ``scored``/``summary``);
    the empty ``HomeContext()`` we air on after a timeout has none of these. Gating
    the cold-vs-warm budget on this prevents the empty fallback from poisoning the
    cache state: without it, one cold timeout would store an empty context, and the
    next refresh would see "a cache" and drop to the tight budget — so a healthy-but-
    slow registry/weather warm-up could time out forever until restart.
    """
    return ctx is not None and (ctx.timestamp > 0 or bool(ctx.scored) or bool((ctx.summary or "").strip()))


def _has_real_home_context(ctx: HomeContext | None) -> bool:
    """Backward-compatible alias for refresh-budget context readiness."""
    return _has_refresh_budget_context(ctx)


class _HAContextRefreshCoordinator:
    """Producer-owned single-flight mailbox for HA prompt context.

    The foreground deadline is deliberately a *wait* deadline rather than a
    request deadline.  When it expires, production continues with the last
    prompt-safe snapshot while the one retained request may finish in the
    background.  Only this coordinator reads its result and mutates producer
    refresh telemetry, so a late task can never update a prompt or event
    baseline in the middle of a render.
    """

    def __init__(self, config: StationConfig, state: StationState) -> None:
        self._config = config
        self._state = state
        # An explicitly injected legacy fetch owns its synthetic snapshot; do
        # not let a previous module cache turn that test/integration response
        # into an accidental stale-gap resynchronization.
        self._context = (
            None
            if _uses_injected_legacy_fetch() or not config.homeassistant.context_enabled
            else get_cached_home_context(config.cache_dir, authorization=state.home_authorization)
        )
        self._task: asyncio.Task[_HomeContextFetchOutcome] | None = None
        self._task_generation: int | None = None
        self._attempt_baseline_timestamp = 0.0
        self._attempt_started_at = 0.0
        self._attempt_started_monotonic = 0.0
        self._attempt_finished_monotonic = 0.0
        self._attempt_started_after_stale_gap = False
        self._foreground_timed_out = False
        self._home_event_handoffs_allowed = True
        self._next_retry_not_before = 0.0
        self._closed = False
        # Global privacy revocation is reversible for the running producer, but
        # it must be stronger than the ordinary context_enabled caller guard:
        # an already-waiting prompt boundary can otherwise adopt a late reply.
        self._suspended = not config.homeassistant.context_enabled
        self._attempt_generation = 0
        self._state.ha_context_refresh_stale_after_seconds = self.stale_threshold_seconds
        self._state.ha_context_refresh_configured = self._is_configured()
        # Status serialization may inspect this private mailbox read-only to
        # distinguish a still-running request from a completed reply awaiting
        # adoption. No completion callback writes StationState.
        self._state.ha_context_refresh_mailbox = self
        self._state.set_ha_context_refresh_stage("idle")
        self._sync_freshness()

    def _set_refresh_stage(self, stage: str, generation: int) -> None:
        """Accept coarse stage writes only from the currently owned request."""
        if generation != self._attempt_generation:
            return
        if self._suspended and stage != "idle":
            return
        if self._closed and stage != "idle":
            return
        self._state.set_ha_context_refresh_stage(stage)

    def _refresh_generation_is_active(self, generation: int | None) -> bool:
        """Whether a refresh still belongs to the publishable privacy era."""
        return (
            generation is not None
            and not self._closed
            and not self._suspended
            and generation == self._attempt_generation
        )

    def _is_configured(self) -> bool:
        return bool(
            self._config.homeassistant.enabled
            and self._config.homeassistant.context_enabled
            and self._config.ha_token
            and self._config.homeassistant.url
        )

    @property
    def current_context(self) -> HomeContext | None:
        """The most recently adopted source snapshot (diagnostic only)."""
        return self._context

    @property
    def home_event_handoffs_allowed(self) -> bool:
        """Whether the ledger may offer home-event material to a prompt."""
        return self._home_event_handoffs_allowed

    def invalidate_muted_entities(self, entity_ids: set[str]) -> None:
        """Forget muted state before a later unmute can replay its transition."""
        self._context = discard_home_context_entities(self._context, entity_ids)

    @property
    def in_flight_task(self) -> asyncio.Task[_HomeContextFetchOutcome] | None:
        """Test-visible retained task; production code never exposes this."""
        return self._task

    def read_refresh_mailbox_status(self) -> dict[str, object]:
        """Return read-only terminal detail for the authenticated status view.

        A completed task can be waiting for the next safe producer boundary.
        The admin serializer needs to distinguish an adoptable fresh reply from
        a failed/expired request during that small window, without a completion
        callback mutating ``StationState``.  Calling ``Task.result()`` here is
        safe because the task is already done and the producer will still drain
        the same result at its next preparation boundary.
        """
        task = self._task
        if task is None:
            return {
                "in_flight": False,
                "adoption_pending": False,
                "last_result": None,
                "last_result_duration_ms": None,
                "last_result_used_background": False,
            }
        if not task.done():
            return {
                "in_flight": True,
                "adoption_pending": False,
                "last_result": None,
                "last_result_duration_ms": None,
                "last_result_used_background": False,
            }

        finished_at = self._attempt_finished_monotonic or time.monotonic()
        duration_ms = round(max(0.0, finished_at - self._attempt_started_monotonic) * 1000)
        used_background = self._foreground_timed_out
        try:
            outcome = task.result()
        except asyncio.CancelledError:
            result = "failed"
        except TimeoutError:
            result = "background_timeout"
        except Exception:
            result = "failed"
        else:
            duration_ms = round(max(0.0, outcome.duration_seconds) * 1000)
            if not outcome.is_adoptable_from(self._attempt_baseline_timestamp):
                result = "failed"
            elif self._is_stale(outcome.context):
                # A reply can finish fresh enough for the request but wait in
                # the mailbox until it is too old for prompt use. It is not
                # ready to adopt merely because the task completed.
                result = "stale"
            else:
                return {
                    "in_flight": False,
                    "adoption_pending": True,
                    "last_result": "success",
                    "last_result_duration_ms": duration_ms,
                    "last_result_used_background": used_background,
                }
        return {
            "in_flight": False,
            "adoption_pending": False,
            "last_result": result,
            "last_result_duration_ms": duration_ms,
            "last_result_used_background": used_background,
        }

    @property
    def stale_threshold_seconds(self) -> float:
        return max(2.0 * float(self._config.homeassistant.poll_interval), _HA_CONTEXT_MIN_STALE_SECONDS)

    @property
    def _poll_interval_seconds(self) -> float:
        return max(0.01, float(self._config.homeassistant.poll_interval))

    def _is_stale(self, context: HomeContext | None = None) -> bool:
        snapshot = self._context if context is None else context
        return bool(
            snapshot is not None and snapshot.timestamp > 0 and snapshot.age_seconds > self.stale_threshold_seconds
        )

    def _sync_freshness(self) -> None:
        # No task callback writes state.  This method is called only by the
        # producer at a safe preparation boundary (or explicit shutdown).
        self._state.ha_context_refresh_stale = self._is_stale()

    def _suppress_stale_handoffs(self) -> None:
        """Drop not-yet-rendered HA event material once its source is over-age."""
        directive_source = self._state.ha_pending_directive_source
        if directive_source == "ha" or directive_source.startswith("ha:"):
            _mark_moment_dropped(
                self._state,
                self._state.ha_pending_directive_moment_id,
                "stale_context",
                "stale-home-directive",
            )
            self._state.ha_pending_directive = ""
            self._state.ha_pending_directive_moment_id = ""
            self._state.ha_pending_directive_source = ""

        # EveningLedger is exclusively home-event material. Do not let an old
        # bucket bypass the blank stale prompt view as a running gag.
        if self._state.ha_running_gag or self._state.ha_running_gag_key or self._state.ha_running_gag_moment_id:
            _mark_moment_dropped(
                self._state,
                self._state.ha_running_gag_moment_id,
                "stale_context",
                "stale-home-gag",
            )
            self._state.ha_running_gag = ""
            self._state.ha_running_gag_key = ""
            self._state.ha_running_gag_moment_id = ""

    def suppress_stale_handoffs(self) -> None:
        """Clear prompt artifacts that cannot safely outlive a stale snapshot."""
        self._suppress_stale_handoffs()

    def _fallback_prompt_context(self) -> HomeContext:
        """Return a safe context without consuming any one-shot handoffs."""
        self._sync_freshness()
        authorization = self._state.home_authorization or HomeAuthorization.narrow()
        if self._context is None:
            return HomeContext()
        if not _uses_injected_legacy_fetch() and (
            self._context.authorization_mode,
            self._context.bindings.identity,
        ) != (authorization.mode.value, authorization.bindings.identity):
            self._context = None
            self._suppress_stale_handoffs()
            return HomeContext()
        if self._is_stale():
            # Retain the real source timestamp for operator diagnostics, but
            # withhold every ambient detail from future prompt construction.
            self._suppress_stale_handoffs()
            return HomeContext(timestamp=self._context.timestamp)
        # Cache fallback is a repeatable prompt view: it re-applies live mutes
        # and deliberately clears radio/ritual one-shots.
        return apply_entity_mute_policy(self._context, self._config.cache_dir)

    @staticmethod
    def _without_delayed_one_shots(context: HomeContext) -> HomeContext:
        """Keep ambient state after a stale gap, never replay delayed events."""
        return replace(
            context,
            events=deque(maxlen=context.events.maxlen),
            radio_events=[],
            ritual_recipe_matches=[],
            ritual_public_families=[],
            ritual_recipe_audit=[],
            events_summary="",
            events_summary_en="",
            last_event_label_en="",
        )

    def _start_attempt(self) -> None:
        if self._closed or self._suspended or self._task is not None:
            return

        self._attempt_baseline_timestamp = self._context.timestamp if self._context is not None else 0.0
        self._attempt_started_at = time.time()
        self._attempt_started_monotonic = time.monotonic()
        self._attempt_finished_monotonic = 0.0
        self._attempt_started_after_stale_gap = self._is_stale()
        self._foreground_timed_out = False
        self._attempt_generation += 1
        attempt_generation = self._attempt_generation
        self._set_refresh_stage("states_request", attempt_generation)

        async def _bounded_fetch() -> _HomeContextFetchOutcome:
            # This is the sole total-request timeout.  The foreground wait uses
            # shield() below, so it cannot cancel this request at two seconds.
            # Keep the actual request as its own task so expiry and producer
            # shutdown both explicitly cancel *and await* it.  ``wait_for``
            # alone would cancel implicitly, which makes the ownership and
            # cleanup boundary needlessly opaque.
            request = asyncio.create_task(
                _fetch_producer_context_outcome(
                    ha_url=self._config.homeassistant.url,
                    ha_token=self._config.ha_token,
                    poll_interval=self._poll_interval_seconds,
                    cache=self._context,
                    cache_dir=self._config.cache_dir,
                    radio_event_rules=self._config.radio_events,
                    authorization=self._state.home_authorization,
                    stage_callback=lambda stage: self._set_refresh_stage(stage, attempt_generation),
                ),
                name="ha-context-fetch",
            )
            try:
                return await asyncio.wait_for(
                    asyncio.shield(request),
                    timeout=_HA_CONTEXT_BACKGROUND_TIMEOUT,
                )
            finally:
                # A foreground timeout never reaches here: it awaits the
                # coordinator task through shield(). This finalizer is solely
                # for the total cap or producer shutdown, and leaves no late
                # request able to write after the retained runner is gone.
                if not request.done():
                    request.cancel()
                    with contextlib.suppress(asyncio.CancelledError, Exception):
                        await request
                # Private timing only: no task callback writes StationState.
                if attempt_generation == self._attempt_generation:
                    self._attempt_finished_monotonic = time.monotonic()
                self._set_refresh_stage("idle", attempt_generation)

        self._task = asyncio.create_task(_bounded_fetch(), name="ha-context-refresh")
        self._task_generation = attempt_generation
        self._state.ha_context_refresh_in_flight = True
        self._state.ha_context_refresh_last_attempt_at = self._attempt_started_at
        self._state.ha_context_refresh_active_foreground_timed_out = False

    def _record_terminal_result(self, result: str, duration_seconds: float, *, used_background: bool) -> None:
        self._state.ha_context_refresh_in_flight = False
        self._state.ha_context_refresh_active_foreground_timed_out = False
        self._state.ha_context_refresh_last_result = result
        self._state.ha_context_refresh_last_result_duration_ms = round(max(0.0, duration_seconds) * 1000)
        self._state.ha_context_refresh_last_result_used_background = used_background
        self._state.set_ha_context_refresh_stage("idle")
        self._sync_freshness()

    async def _drain_completed_result(self) -> tuple[HomeContext, bool] | None:
        """Adopt a completed fresh result only at this safe producer boundary."""
        task = self._task
        if task is None or not task.done():
            return None

        task_generation = self._task_generation
        self._task = None
        self._task_generation = None
        if not self._refresh_generation_is_active(task_generation):
            # A privacy cutover invalidates even a request that completed just
            # before suspend(). Consume its terminal state without adopting any
            # context, observer side effect, or module-level event baselines.
            with contextlib.suppress(asyncio.CancelledError, Exception):
                task.result()
            return None

        used_background = self._foreground_timed_out
        finished_at = self._attempt_finished_monotonic or time.monotonic()
        duration_seconds = max(0.0, finished_at - self._attempt_started_monotonic)
        self._next_retry_not_before = self._attempt_started_at + self._poll_interval_seconds

        try:
            outcome = task.result()
        except asyncio.CancelledError:
            self._record_terminal_result("failed", duration_seconds, used_background=used_background)
            return None
        except TimeoutError:
            self._record_terminal_result("background_timeout", duration_seconds, used_background=used_background)
            logger.warning(
                "HA context refresh exceeded %.1fs total cap — keeping the last safe snapshot",
                _HA_CONTEXT_BACKGROUND_TIMEOUT,
            )
            return None
        except Exception:
            self._record_terminal_result("failed", duration_seconds, used_background=used_background)
            logger.warning("HA context refresh task failed (non-fatal)", exc_info=True)
            return None

        duration_seconds = outcome.duration_seconds
        if not outcome.is_adoptable_from(self._attempt_baseline_timestamp):
            # Cached/failed outcomes and snapshots no newer than the request's
            # starting baseline must not overwrite a safe adopted snapshot.
            self._record_terminal_result("failed", duration_seconds, used_background=used_background)
            return None

        active_authorization = self._state.home_authorization or HomeAuthorization.narrow()
        active_mode = active_authorization.mode.value
        # The injected-legacy fetch seam (tests/embedding) normalizes a mocked
        # context through _legacy_mock_home_context and does not preserve the
        # authorization stamp; it is trusted test input and never active in
        # production, where the real fetch always stamps the requested mode.
        if not _uses_injected_legacy_fetch() and (
            outcome.context.authorization_mode,
            outcome.context.bindings.identity,
        ) != (active_mode, active_authorization.bindings.identity):
            # Authorization is install-scoped: a fetch that returns a context
            # stamped for the other mode (a bug or a reused cross-mode cache)
            # must never be adopted. Fail closed to the last safe snapshot.
            logger.error(
                "HA context authorization mismatch (%s != %s); discarding refreshed context",
                outcome.context.authorization_mode,
                active_mode,
            )
            self._record_terminal_result("failed", duration_seconds, used_background=used_background)
            return None

        # Keep the generation fence adjacent to every externally visible
        # adoption side effect. The method has no await below this point, but
        # these checks also fail closed if a synchronous policy callback ever
        # introduces a re-entrant cutover.
        if not self._refresh_generation_is_active(task_generation):
            return None

        # A request that *started* while the prior snapshot was safe keeps its
        # legitimate one-shots when it is adopted promptly, even if the prior
        # snapshot crossed the threshold in flight. A reply that itself has
        # aged past the threshold while waiting in the mailbox is different:
        # it must never become prompt input.
        was_stale_gap = self._attempt_started_after_stale_gap
        accepted_outcome = revalidate_home_context_outcome_mutes(outcome, self._config.cache_dir)
        adopted = accepted_outcome.context
        if not self._refresh_generation_is_active(task_generation):
            return None
        stale_at_adoption = self._is_stale(adopted)
        if was_stale_gap or stale_at_adoption:
            self._suppress_stale_handoffs()
            # The next normal poll re-establishes event continuity. Until then,
            # do not let a pre-gap EveningLedger bucket leak as a new prompt gag.
            self._home_event_handoffs_allowed = False
            adopted = self._without_delayed_one_shots(adopted)
        else:
            self._home_event_handoffs_allowed = True

        # Publish both the accepted snapshot and its event-matcher baselines as
        # one producer-owned handoff.  No background-task callback can do this.
        if not self._refresh_generation_is_active(task_generation):
            return None
        if not _uses_injected_legacy_fetch():
            _publish_home_context_outcome(replace(accepted_outcome, context=adopted))
        if not self._refresh_generation_is_active(task_generation):
            return None
        self._context = adopted
        self._record_terminal_result(
            "stale" if stale_at_adoption else "success",
            duration_seconds,
            used_background=used_background,
        )
        if stale_at_adoption:
            return self._fallback_prompt_context(), False
        return adopted, not was_stale_gap

    def _refresh_is_due(self) -> bool:
        if self._context is None:
            return True
        return self._context.age_seconds >= self._poll_interval_seconds

    def _foreground_budget_seconds(self) -> float:
        have_context = _has_refresh_budget_context(self._context)
        if have_context:
            return float(self._config.homeassistant.context_refresh_timeout)
        return max(float(self._config.homeassistant.context_refresh_timeout), _HA_CONTEXT_COLD_LOAD_TIMEOUT)

    async def prepare_for_segment(self) -> tuple[HomeContext, bool]:
        """Return prompt context and whether this boundary owns fresh one-shots.

        Call only immediately before prompt construction for BANTER, AD, or
        NEWS_FLASH.  ``True`` means the returned context was freshly adopted
        at this boundary and its event/directive handoffs may be consumed once.
        """
        if self._closed or self._suspended:
            # A revoked snapshot is never a fallback source.  Returning an
            # empty value keeps audio generation fail-soft while the segment's
            # generation fence prevents any pre-revocation render admission.
            if self._suspended:
                return HomeContext(), False
            return self._fallback_prompt_context(), False

        adopted = await self._drain_completed_result()
        if adopted is not None:
            return adopted

        now = time.time()
        # A rebound legacy dependency is an explicit injected fetch (used by
        # older embedding/test callers), so honor it even if a prior module
        # cache is still within its poll interval.
        refresh_due = self._refresh_is_due() or _uses_injected_legacy_fetch()
        if self._task is None and refresh_due and now >= self._next_retry_not_before:
            self._start_attempt()

        task = self._task
        if task is None:
            return self._fallback_prompt_context(), False

        # After the foreground wait has already expired, later eligible
        # segments must never each pay another two-second wait. They reuse the
        # last safe view until this same task finishes and is drained above.
        if self._foreground_timed_out:
            if task.done():
                adopted = await self._drain_completed_result()
                if adopted is not None:
                    return adopted
            return self._fallback_prompt_context(), False

        try:
            # Shield is the key recovery seam: the foreground deadline returns
            # audio production to the caller without cancelling the owned task.
            await asyncio.wait_for(asyncio.shield(task), timeout=self._foreground_budget_seconds())
        except asyncio.CancelledError:
            # revoke() cancels the retained mailbox task while the producer may
            # be shield-waiting on it.  That cancellation is a privacy cutover,
            # not producer shutdown.  Preserve genuine producer cancellation.
            if self._suspended:
                return HomeContext(), False
            raise
        except TimeoutError:
            self._foreground_timed_out = True
            self._state.ha_context_refresh_active_foreground_timed_out = True
            self._sync_freshness()
            logger.warning(
                "HA context foreground wait exceeded %.1fs — continuing audio while the refresh catches up",
                self._foreground_budget_seconds(),
            )
            return self._fallback_prompt_context(), False

        adopted = await self._drain_completed_result()
        if adopted is not None:
            return adopted
        return self._fallback_prompt_context(), False

    def _clear_revoked_handoffs(self) -> None:
        """Clear producer-owned prompt handoffs that can carry Home details."""
        source = str(self._state.ha_pending_directive_source or "")
        if _home_owned_directive_source(source):
            self._state.ha_pending_directive = ""
            self._state.ha_pending_directive_moment_id = ""
            self._state.ha_pending_directive_source = ""
        self._state.ha_running_gag = ""
        self._state.ha_running_gag_key = ""
        self._state.ha_running_gag_moment_id = ""
        self._state.last_banter_ritual_moment_id = ""
        self._state.last_banter_home_fact = None
        self._state.last_banter_return_authority = None

    def suspend(self) -> None:
        """Synchronously close prompt ownership at a privacy cutover.

        The route calls this before any bounded cleanup awaits.  ``revoke``
        then drains the already-cancelled request, but a producer paused in
        ``prepare_for_segment`` sees the suspended generation immediately and
        can never publish the retained result in that cleanup window.
        """
        if self._closed:
            return
        if not self._suspended:
            self._suspended = True
            self._attempt_generation += 1
        task = self._task
        if task is not None and not task.done():
            task.cancel()
        self._context = None
        self._home_event_handoffs_allowed = False
        self._clear_revoked_handoffs()
        self._state.ha_context_refresh_in_flight = False
        self._state.ha_context_refresh_active_foreground_timed_out = False
        self._state.ha_context_refresh_configured = False
        self._state.set_ha_context_refresh_stage("idle")

    async def revoke(self) -> None:
        """Drain the request synchronously suspended by a privacy cutover.

        This is intentionally reusable (unlike close): the privacy choice can
        be changed again without restarting the station. Cancellation is
        explicitly awaited so no late mailbox reply can be adopted afterward.
        """
        if self._closed:
            return
        self.suspend()
        revocation_generation = self._attempt_generation
        task = self._task
        self._task = None
        self._task_generation = None
        # A concurrent enable may deliberately establish a newer control
        # generation while the old request drains. The generation check below
        # prevents this older revoke from clearing that new request's status.
        if task is not None:
            if not task.done():
                task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task

        if revocation_generation != self._attempt_generation or not self._suspended:
            return
        self._attempt_baseline_timestamp = 0.0
        self._attempt_started_at = 0.0
        self._attempt_started_monotonic = 0.0
        self._attempt_finished_monotonic = 0.0
        self._attempt_started_after_stale_gap = False
        self._foreground_timed_out = False
        self._next_retry_not_before = 0.0
        self._state.ha_context_refresh_last_attempt_at = 0.0
        self._state.ha_context_refresh_last_result = ""
        self._state.ha_context_refresh_last_result_duration_ms = None
        self._state.ha_context_refresh_last_result_used_background = False
        self._state.ha_context_refresh_stale = False
        self._state.ha_context_refresh_configured = False
        self._state.set_ha_context_refresh_stage("idle")

    def enable(self) -> None:
        """Re-open future refreshes without resurrecting a revoked snapshot."""
        if self._closed:
            return
        if self._suspended:
            self._attempt_generation += 1
        self._suspended = False
        self._home_event_handoffs_allowed = True
        self._next_retry_not_before = 0.0
        self._state.ha_context_refresh_configured = self._is_configured()
        self._state.set_ha_context_refresh_stage("idle")
        self._sync_freshness()

    async def close(self) -> None:
        """Explicitly cancel and await the retained request during producer exit."""
        self._closed = True
        self._attempt_generation += 1
        task = self._task
        self._task = None
        self._task_generation = None
        if task is not None:
            if not task.done():
                task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task
        self._state.ha_context_refresh_in_flight = False
        self._state.ha_context_refresh_active_foreground_timed_out = False
        self._state.set_ha_context_refresh_stage("idle")
        if self._state.ha_context_refresh_mailbox is self:
            self._state.ha_context_refresh_mailbox = None


def _apply_radio_event_matches(state: StationState, matches: list[RadioEventMatch]) -> list[HomeEvent]:
    """Apply configured HA radio-event matches to existing producer handoff paths."""
    gag_events: list[HomeEvent] = []
    for match in matches:
        if match.mode == "gag":
            gag_events.append(match.event)
            continue
        if match.mode != "directive" or not match.directive:
            continue
        if state.ha_pending_directive:
            continue
        state.ha_pending_directive = match.directive
        # Radio-event directives have no Moment Receipt in v1 — clear any stale
        # ritual id so it cannot attach to the wrong banter.
        state.ha_pending_directive_moment_id = ""
        state.ha_pending_directive_source = "ha"
        commit_radio_event_directive(match)
    return gag_events


def _record_ritual_moment(
    state: StationState,
    match: RitualRecipeMatch,
    *,
    lane: str,
    status: str = "elected",
    drop_reason: str = "",
) -> str:
    """Best-effort Moment Receipt row for a ritual match. Never raises.

    Returns the row id ("" when the store is absent or the write failed) so
    callers can thread it toward the consuming segment's metadata.
    """
    store = state.moment_store
    if store is None:
        return ""
    try:
        return store.record(
            lane=lane,
            family=match.recipe.family,
            public_label=match.recipe.public_family_label,
            entity_id=match.entity_id,
            confidence=match.confidence,
            status=status,
            drop_reason=drop_reason,
        )
    except Exception as exc:  # pragma: no cover - receipts must never break production
        logger.debug("Moment receipt record failed: %s", exc)
        return ""


def _apply_ritual_recipe_matches(
    state: StationState,
    matches: list[RitualRecipeMatch],
) -> tuple[list[HomeEvent], _PendingRitualInterrupt | None]:
    """Apply bundled ritual recipe matches to existing delivery lanes."""
    gag_events: list[HomeEvent] = []
    interrupt: _PendingRitualInterrupt | None = None
    for match in matches:
        lane = match.recipe.delivery_lane
        if lane == "running_gag":
            gag_events.append(match.to_home_event())
            continue
        if lane == "ambient_context":
            continue
        if lane == "interrupt":
            if (
                interrupt is not None
                or state.chaos_pending is not None
                or state.operator_force_pending is not None
                or state.force_next is not None
            ):
                # Cleared the matcher but lost the slot — visible in the admin
                # Moments panel so "why did nothing happen" has an answer.
                _record_ritual_moment(state, match, lane=lane, status="dropped", drop_reason="interrupt_slot_busy")
                continue
            interrupt = _PendingRitualInterrupt(
                match=match,
                spec=InterruptSpec(
                    directive=match.recipe.directive,
                    urgency=match.recipe.interrupt_urgency,
                    cooldown=match.recipe.cooldown_seconds,
                ),
            )
            continue
        if lane != "directive" or not match.recipe.directive:
            continue
        if state.ha_pending_directive:
            _record_ritual_moment(state, match, lane=lane, status="dropped", drop_reason="directive_slot_busy")
            continue
        state.ha_pending_directive = match.recipe.directive
        # The receipt id travels WITH the directive: the scriptwriter hands it
        # off to the segment build, and confirmed-air flips it to aired.
        state.ha_pending_directive_moment_id = _record_ritual_moment(state, match, lane=lane)
        state.ha_pending_directive_source = "ha"
        commit_ritual_recipe_match(match)
    return gag_events, interrupt


def _maybe_arm_first_home_context_moment(
    state: StationState,
    ha_cache: HomeContext,
    seg_type: SegmentType,
    *,
    can_generate_banter: bool = True,
) -> None:
    if state.ha_first_home_context_moment_fired:
        return
    if not can_generate_banter:
        return
    if state.ha_pending_directive or state.chaos_pending is not None or state.operator_force_pending is not None:
        return
    if state.force_next is not None:
        return
    if not _home_context_ready_for_first_moment(ha_cache):
        return

    state.ha_pending_directive = FIRST_HOME_CONTEXT_MOMENT_DIRECTIVE
    state.ha_pending_directive_moment_id = ""  # not a ritual moment — no receipt
    state.ha_pending_directive_source = "ha"
    if seg_type != SegmentType.BANTER:
        state.set_force_next(SegmentType.BANTER)


def _cache_eviction_protected_paths(queue: asyncio.Queue[Segment], state: StationState) -> set[Path]:
    """Paths an LRU cache eviction pass must never remove.

    The real playback queue, capacity-exempt continuity slot, and hidden full
    sources owned by committed handoffs all remain delivery dependencies.
    Evicting any of them can turn a later restore or playback into dead air.
    """
    protected = {seg.path for seg in list(getattr(queue, "_queue", ())) if seg.path}
    protected.update(handoff_original_paths(state))
    if state.continuity_slot is not None and state.continuity_slot.path:
        protected.add(state.continuity_slot.path)
    return protected


async def run_producer(
    queue: asyncio.Queue[Segment],
    state: StationState,
    config: StationConfig,
    skip_event: asyncio.Event | None = None,
    jamendo_provider: JamendoStreamProvider | None = None,
) -> None:
    """Run production with explicit ownership of any late HA refresh request."""
    context_coordinator = _HAContextRefreshCoordinator(config, state)
    attempt_owner = _ProducerAttemptOwnership.create(config.tmp_dir)
    try:
        await _run_producer_inner(
            queue,
            state,
            config,
            skip_event,
            context_coordinator=context_coordinator,
            attempt_owner=attempt_owner,
            jamendo_provider=jamendo_provider,
        )
    finally:
        _abandon_unowned_companionship_attempt(state)
        # Synchronous scratch cleanup runs before the HA coordinator awaits, so
        # cancellation cannot leave a private handoff/render alive during close.
        attempt_owner.discard()
        # This finally covers cancellation anywhere in the producer loop, not
        # just the HA preparation await.  A late task therefore cannot write
        # state after producer shutdown.
        await context_coordinator.close()


async def _run_producer_inner(
    queue: asyncio.Queue[Segment],
    state: StationState,
    config: StationConfig,
    skip_event: asyncio.Event | None = None,
    *,
    context_coordinator: _HAContextRefreshCoordinator,
    attempt_owner: _ProducerAttemptOwnership,
    jamendo_provider: JamendoStreamProvider | None = None,
) -> None:
    """Keep the lookahead queue filled with rendered segments for live playback."""
    prev_seg_type = _initial_previous_segment_type(queue, state)
    state.last_enqueued_type = _seed_adjacency_type(queue, state, prev_seg_type)
    observed_continuity_epoch = state.continuity_epoch
    logger.info("Producer started. Playlist: %d tracks", len(state.playlist))

    producer_task = asyncio.current_task()
    if producer_task is not None:

        def _close_timing_on_producer_exit(task: asyncio.Task) -> None:
            # Cancellation or an unexpected task exit can land inside any awaited
            # render stage. Close the in-memory diagnostic after task completion
            # so idle time is never charged to a later attempt.
            if not state._render_timing_started:
                return
            reason = "cancelled" if task.cancelled() else "producer_error" if task.exception() else "producer_exit"
            state.end_gen(ok=False)
            state.finish_render_timing("failed", reason=reason)

        producer_task.add_done_callback(_close_timing_on_producer_exit)

    def _home_fact_policy_is_current(segment: Segment) -> bool:
        if not _home_context_generation_is_current(state, config, segment):
            return False
        metadata = segment.metadata if isinstance(segment.metadata, dict) else {}
        fact_id = metadata.get("home_fact_id")
        if not fact_id:
            return True
        revision = metadata.get("home_fact_policy_revision")
        entity_id = metadata.get("home_fact_entity_id")
        # One load: the revision and the mute set both come from the same policy
        # dict, so read them off a single normalized load instead of two.
        policy = load_entity_policy(config.cache_dir)
        muted = policy.get("muted", {})
        muted_ids = set(muted) if isinstance(muted, dict) else set()
        # A narrow break is tagged with the synthetic ambient id; expand the muted
        # set with the synthetic projection of any muted real source (cheap raw
        # module-cache read, no-op in legacy mode where ambient_sources is empty)
        # so muting the real HA source rejects the break at admission too.
        if muted_ids:
            cached = get_cached_home_context(authorization=state.home_authorization)
            ambient_sources = getattr(cached, "ambient_sources", None) if cached is not None else None
            if ambient_sources:
                muted_ids = expand_muted_with_ambient_sources(muted_ids, ambient_sources)
        return (
            isinstance(revision, int)
            and not isinstance(revision, bool)
            and revision == int(policy.get("policy_revision", 0) or 0)
            and isinstance(entity_id, str)
            and entity_id not in muted_ids
        )

    async def _queue_segment(
        segment: Segment,
        *,
        shadow_entry: dict | None = None,
        stale_check: StaleCheck | None = None,
        admission_callback: Callable[[Segment], None] | None = None,
    ) -> bool:
        """Queue a segment unless the operator stopped the session mid-generation."""
        nonlocal prev_seg_type
        if state.session_stopped:
            state.record_discard(segment, reason=GenerationWasteReason.SESSION_STOPPED)
            segment.release()
            if segment.ephemeral and not _is_packaged_asset(segment.path):
                segment.path.unlink(missing_ok=True)
            logger.info("Discarding %s because the session is stopped", segment.type.value)
            return False
        if not _home_fact_policy_is_current(segment):
            state.record_discard(segment, reason=GenerationWasteReason.OPERATOR_PURGE)
            _unlink_if_tmp_render(segment, config.tmp_dir)
            return False

        def _home_fact_is_stale(_segment: Segment = segment) -> bool:
            return not _home_fact_policy_is_current(_segment)

        def _combined_stale_check() -> bool | str | None:
            # Discard if EITHER the caller's staleness gate (continuity epoch,
            # source/playlist/chaos) OR the home-fact policy check fires.
            if stale_check is not None:
                verdict = stale_check()
                if verdict:
                    return verdict
            return True if _home_fact_is_stale() else None

        if not await _enqueue_with_egress(
            queue,
            state,
            config,
            segment,
            shadow_entry=shadow_entry,
            stale_check=_combined_stale_check,
            admission_callback=admission_callback,
            ownership_transfer=attempt_owner.transfer,
        ):
            return False
        prev_seg_type = _adjacency_type_for(segment)
        return True

    # The coordinator owns the adopted snapshot and the one in-flight request.
    # This local only feeds the existing prompt/status projection below.
    ha_cache: HomeContext | None = context_coordinator.current_context

    _music_qg_rejections = 0  # consecutive music quality gate rejections (circuit breaker)
    _loop = asyncio.get_running_loop()
    _last_cache_eviction = 0.0  # epoch time of last eviction check
    _cache_eviction_interval = CACHE_EVICTION_INTERVAL_SECONDS  # run eviction at most once per hour
    _last_playlist_refresh = _loop.time()  # monotonic time of last chart refresh
    _playlist_refresh_interval = PLAYLIST_REFRESH_INTERVAL_SECONDS  # refresh charts every 90 minutes
    _humanity_event_fired = False  # one-shot studio humanity event per session
    _segments_produced = 0  # count for humanity event gating
    _producer_idle_logged = False
    _was_idle = False
    _idle_audible_epoch = state.audible_playback_epoch
    _was_stopped = state.session_stopped  # True when transitioning out of a stopped state
    _prefetch_task: asyncio.Task[None] | None = None  # background norm prefetch for next track
    _drain_guard_queued = False  # True after a drain-recovery clip is inserted, until a real segment lands
    _defer_natural_ad_until_music = False
    _prefetch_failed_keys: set[str] = set()  # tracks whose prefetch failed — skip until playlist rotates
    _ha_tasks: set[asyncio.Task[Any]] = set()

    def _track_ha_task(task: asyncio.Task[Any]) -> None:
        _ha_tasks.add(task)
        task.add_done_callback(_ha_tasks.discard)

    home_authorization = state.home_authorization or HomeAuthorization.narrow()
    if config.homeassistant.enabled and config.ha_token and config.homeassistant.url:

        async def _ha_heartbeat() -> None:
            async def _push() -> bool | None:
                return await push_state_to_ha(
                    ha_url=config.homeassistant.url,
                    ha_token=config.ha_token,
                    now_streaming=copy.deepcopy(state.now_streaming),
                    current_track=state.current_track,
                    listeners_active=state.listeners_active,
                    session_stopped=state.session_stopped,
                    queue_depth=len(state.queued_segments),
                    station_name=config.display_station_name,
                    artwork_url=config.brand.artwork_url,
                )

            await run_ha_publish_heartbeat(
                _push,
                lambda: bool(config.homeassistant.enabled and config.ha_token and config.homeassistant.url),
            )

        _ha_heartbeat_task = asyncio.create_task(_ha_heartbeat())
        _track_ha_task(_ha_heartbeat_task)
        producer_task = asyncio.current_task()
        if producer_task is not None:
            producer_task.add_done_callback(lambda _task: _ha_heartbeat_task.cancel())

        # Lightweight timer interrupt poll — runs every timer_poll_interval seconds.
        # Only fetches the timer entity states, not the full 200+ entity context.
        if config.homeassistant.timer_interrupts:
            _timer_entity_ids = {t.entity_id for t in config.homeassistant.timer_interrupts}
            # Pre-populate old_states for timer entities with "idle" so the first
            # active→idle transition is detected correctly (cold-start fix).
            _timer_old_states: dict[str, dict] = {eid: {"state": "idle"} for eid in _timer_entity_ids}

            async def _timer_poll_loop() -> None:
                poll_interval = max(1.0, float(config.homeassistant.timer_poll_interval))
                client = httpx.AsyncClient(timeout=5.0)
                observed_policy_generation = state.home_context_policy_generation

                def _reset_timer_baseline() -> None:
                    _timer_old_states.clear()
                    _timer_old_states.update({eid: {"state": "idle"} for eid in _timer_entity_ids})

                try:
                    while True:
                        await asyncio.sleep(poll_interval)
                        if observed_policy_generation != state.home_context_policy_generation:
                            # A disable/re-enable can happen entirely between two
                            # polls.  The generation edge still resets the
                            # baseline, so a finish that happened while off is
                            # never replayed after context is enabled again.
                            observed_policy_generation = state.home_context_policy_generation
                            _reset_timer_baseline()
                        if (
                            state.session_stopped
                            or not config.homeassistant.context_enabled
                            or not (state.home_authorization or HomeAuthorization.narrow()).allows_household_moments
                        ):
                            continue
                        poll_generation = state.home_context_policy_generation
                        try:
                            base = config.homeassistant.url.rstrip("/")
                            headers = {
                                "Authorization": f"Bearer {config.ha_token}",
                                "Content-Type": "application/json",
                            }
                            timer_states: dict[str, dict] = {}
                            muted_ids = muted_entity_ids(config.cache_dir)
                            for muted_id in muted_ids:
                                _timer_old_states.pop(muted_id, None)
                            for eid in _timer_entity_ids:
                                if eid in muted_ids:
                                    continue
                                r = await client.get(f"{base}/api/states/{eid}", headers=headers)
                                if (
                                    not config.homeassistant.context_enabled
                                    or not (
                                        state.home_authorization or HomeAuthorization.narrow()
                                    ).allows_household_moments
                                    or poll_generation != state.home_context_policy_generation
                                ):
                                    timer_states.clear()
                                    break
                                if r.status_code == 200:
                                    timer_states[eid] = r.json()
                                else:
                                    logger.warning(
                                        "Timer poll skipped %s — HA returned %s",
                                        eid,
                                        r.status_code,
                                    )
                            if (
                                not config.homeassistant.context_enabled
                                or not (state.home_authorization or HomeAuthorization.narrow()).allows_household_moments
                                or poll_generation != state.home_context_policy_generation
                            ):
                                _reset_timer_baseline()
                                continue
                            from mammamiradio.home.ha_enrichment import diff_states

                            timer_events = diff_states(
                                _timer_old_states,
                                timer_states,
                                None,
                                entity_labels={eid: eid for eid in _timer_entity_ids},
                                state_translations={},
                                now=time.time(),
                            )
                            if muted_ids:
                                timer_events = deque(
                                    (event for event in timer_events if event.entity_id not in muted_ids),
                                    maxlen=timer_events.maxlen,
                                )
                            _timer_old_states.update(timer_states)
                            if timer_events:
                                result = check_reactive_triggers(
                                    timer_events,
                                    timer_states,
                                    config.homeassistant.timer_interrupts,
                                    bindings=(state.home_authorization or HomeAuthorization.narrow()).bindings,
                                )
                                if (
                                    isinstance(result, InterruptSpec)
                                    and config.homeassistant.context_enabled
                                    and poll_generation == state.home_context_policy_generation
                                ):
                                    await _fire_interrupt(
                                        state,
                                        result,
                                        queue,
                                        skip_event,
                                        enforce_global_cooldown=True,
                                        bridge_tmp_dir=config.tmp_dir,
                                        directive_source="timer",
                                    )
                        except asyncio.CancelledError:
                            raise
                        except Exception:
                            logger.debug("Timer poll error (non-fatal)", exc_info=True)
                finally:
                    await client.aclose()

            _timer_poll_task = asyncio.create_task(_timer_poll_loop())
            _track_ha_task(_timer_poll_task)
            if producer_task is not None:
                producer_task.add_done_callback(lambda _task: _timer_poll_task.cancel())

    # Streamer owns the queue/slot playability rules and active playback object.
    # Import at runtime to keep the producer/route module initialization acyclic.
    from mammamiradio.web.streamer import _recovery_runway_owned

    while True:
        if state.home_bindings_adopter is not None:
            state.home_bindings_adopter()
        home_authorization = state.home_authorization or HomeAuthorization.narrow()
        boundary_audible_epoch = state.audible_playback_epoch
        # The producer idles with a full queue or no listeners, sometimes for
        # minutes. Refreshing here, not only at a pacing decision, keeps the
        # schedule preview honest after an AI key is saved or cleared mid-session.
        state.ad_programme_available = ad_programme_available(config, state)

        def _recovery_needed(admitting: Segment | None = None, *, since_epoch: int = boundary_audible_epoch) -> bool:
            return not state.session_stopped and not _recovery_runway_owned(
                queue, state, since_audible_epoch=since_epoch, exclude_segment=admitting
            )

        # Any ATTEMPTED cue reaching a new producer cycle failed before queue
        # ownership transferred. Settle it before considering another break.
        _abandon_unowned_companionship_attempt(state)
        _sync_listener_session_persona(state)
        # Close the previous iteration's private ownership before any stopped,
        # idle, recovery-bridge, or full-queue path can enqueue and transfer an
        # unrelated Segment. A real render activates a fresh owner below, after
        # bridge-only admissions have had a chance to transfer their own audio.
        attempt_owner.discard()
        if observed_continuity_epoch != state.continuity_epoch:
            # A control's reservation may have finished before this producer
            # wakes. Acknowledge it once, even if Stop itself was never observed.
            _drain_guard_queued = _recovery_runway_owned(queue, state, since_audible_epoch=-1)
            if _drain_guard_queued:
                _was_idle = False
            # A streamer control rebuilt the queue outside this coroutine. Re-read
            # its final tail before producing again so a removed song cannot lend
            # a talk bed or transition sting to the next speech segment.
            queued = list(getattr(queue, "_queue", ()))
            prev_seg_type = _adjacency_type_for(queued[-1]) if queued else None
            state.last_enqueued_type = prev_seg_type
            observed_continuity_epoch = state.continuity_epoch
        if state.session_stopped:
            if not _was_stopped and config.homeassistant.enabled and config.ha_token and config.homeassistant.url:

                async def _push_stopped_state() -> None:
                    await push_state_to_ha(
                        ha_url=config.homeassistant.url,
                        ha_token=config.ha_token,
                        now_streaming={},
                        current_track=None,
                        listeners_active=state.listeners_active,
                        session_stopped=True,
                        queue_depth=0,
                        station_name=config.display_station_name,
                        artwork_url=config.brand.artwork_url,
                    )

                _track_ha_task(asyncio.create_task(_push_stopped_state()))
            # Deliberately NOT cancelled: .cancel() only detaches the asyncio.Task
            # wrapper, it can't interrupt the in-flight executor ffmpeg (same
            # limitation the relaunch guard below is built around). Cancelling
            # here would flip _prefetch_task.done() to True while the executor
            # thread keeps running, so the relaunch guard would launch a SECOND
            # prefetch on resume — the duplicate-background-work race the
            # relaunch guard exists to prevent. Left running, it finishes on its own (or is
            # still in flight, in which case the guard correctly skips a relaunch).
            _was_stopped = True
            try:
                await asyncio.wait_for(state.resume_event.wait(), timeout=1.0)
            except TimeoutError:
                pass
            state.resume_event.clear()
            continue

        # Normal admin/HA Resume reserves its own audio before publishing the
        # running state. Consuming that reservation is not a new recovery gap.
        if _was_stopped:
            _was_stopped = False
            if _recovery_runway_owned(queue, state, since_audible_epoch=-1):
                _drain_guard_queued = True

        # Explicit forced start is the exception: it has no reserved runway.
        if state.force_recovery_active and not _drain_guard_queued and _recovery_needed():
            _drain_guard_queued = await _queue_continuity_bridge(
                _queue_segment,
                state,
                config,
                bridge_type="resume",
                bridge_flag="resume_bridge",
                canned_title="Resume bridge",
                music_runway=True,
                starter_catalog_runway=True,
                recovery_needed=_recovery_needed,
            )

        if state.listeners_active == 0:
            if not _was_idle:
                _idle_audible_epoch = state.audible_playback_epoch
            if not _producer_idle_logged:
                logger.info("Producer idle: no listeners connected")
                _producer_idle_logged = True
            _was_idle = True
            await asyncio.sleep(1)
            continue

        if _was_idle:
            logger.info("Producer resuming (%d listener(s) connected)", state.listeners_active)
            if _recovery_runway_owned(queue, state, since_audible_epoch=_idle_audible_epoch):
                _drain_guard_queued = True
            # Queue is empty after idle — immediately seed audio so the listener hears
            # something while the producer generates real content.
            if not _drain_guard_queued and _recovery_needed():
                # idle_bridge marks canned warm-up clips as rescue audio so the
                # fallback classifier does not report them as the primary station.
                _drain_guard_queued = await _queue_continuity_bridge(
                    _queue_segment,
                    state,
                    config,
                    bridge_type="idle",
                    bridge_flag="idle_bridge",
                    canned_title="Station warm-up",
                    canned_metadata={"warmup": True, "rescue": True},
                    music_runway=True,
                    starter_catalog_runway=True,
                    recovery_needed=_recovery_needed,
                )
            _was_idle = False
        _producer_idle_logged = False

        # Mid-playback drain guard: if the queue hits zero after this producer
        # admitted audio, or an urgent interrupt actually purged buffered audio,
        # seed recovery before a slow render. Interrupt discard accounting also
        # covers startup prewarm and restart-handoff segments purged before this
        # producer has admitted its first segment.
        # _drain_guard_queued prevents re-firing until a real segment lands.
        # A listener handoff is the one exception: once its dedication has been
        # queued, the promised song owns this producer boundary even if playback
        # has just claimed fallback audio. The continuity slot and playback
        # recovery ladder still cover a render that cannot finish in time.
        if (
            queue.empty()
            and (
                _segments_produced > 0
                or (state.chaos_pending is ChaosSubtype.URGENT_INTERRUPT and state.urgent_interrupt_drained_audio)
            )
            and not _drain_guard_queued
            and state.listener_request_handoff is None
            and _recovery_needed()
            and await _queue_drain_recovery_bridge(_queue_segment, state, config, recovery_needed=_recovery_needed)
        ):
            _drain_guard_queued = True

        if (
            queue.qsize() >= config.pacing.lookahead_segments
            and not _runway_fill_needed(queue, state)
            and state.force_next is None
            and state.chaos_pending is None
            and state.urgent_interrupt_force_next_revision is None
        ):
            # Periodically evict stale cache files while the producer is idle
            now = asyncio.get_running_loop().time()
            if now - _last_cache_eviction >= _cache_eviction_interval:
                _last_cache_eviction = now
                # Protect norm files currently in the playback queue — and the
                # capacity-exempt continuity slot — from eviction. Evicting ready
                # audio would break delivery mid-stream.
                # Housekeeping runs outside the per-segment recovery try and nothing
                # restarts this task, so a failure here must never end the loop.
                try:
                    queued_paths = _cache_eviction_protected_paths(queue, state)
                    await asyncio.to_thread(
                        evict_cache_lru,
                        config.cache_dir,
                        config.max_cache_size_mb,
                        queued_paths,
                    )
                except Exception:
                    logger.warning("Cache eviction failed; retrying at the next interval", exc_info=True)
            # Periodically refresh the chart playlist mid-session so long-running
            # stations don't loop the same 50 tracks after ~3 hours.  Only merges
            # tracks not already in the playlist — played_tracks history is preserved.
            if (
                state.playlist_source is not None
                and state.playlist_source.kind == "charts"
                and now - _last_playlist_refresh >= _playlist_refresh_interval
            ):
                _last_playlist_refresh = now
                # Same rule as the eviction above: a failed refresh keeps the current
                # playlist and is retried at the next interval.
                try:
                    refresh_source_revision = state.source_revision
                    refresh_source_readiness = state.source_readiness
                    existing_ids = {t.spotify_id for t in state.playlist}
                    new_tracks = await asyncio.to_thread(fetch_chart_refresh, existing_ids)
                    if (
                        refresh_source_revision != state.source_revision
                        or state.playlist_source is None
                        or state.playlist_source.kind != "charts"
                    ):
                        logger.info("Discarding chart refresh completed after playlist source switch")
                    else:
                        # Doorway: a banned song must not slip back in via the mid-session
                        # chart refresh either (no restart needed to reintroduce it).
                        new_tracks = filter_blocklisted(new_tracks, state.blocklist)
                        if new_tracks:
                            state.playlist.extend(new_tracks)
                            refresh_source_readiness.observe_tracks(new_tracks)
                            logger.info(
                                "Chart refresh: merged %d new track(s) into playlist (%d total)",
                                len(new_tracks),
                                len(state.playlist),
                            )
                except Exception:
                    logger.warning("Chart refresh failed; keeping the current playlist", exc_info=True)
            await asyncio.sleep(0.5)
            continue

        # Chaos enable flow:
        # /api/chaos -> purge prebuffer + bump epoch
        # producer sees chaos_pending -> queues BANTER
        # stale in-flight segments fail the epoch check below.
        #
        # Epoch is captured BEFORE reading chaos_pending so that a disable call
        # between the two reads increments the epoch and causes the epoch check
        # to discard the in-flight chaos segment correctly.
        generation_chaos_epoch = state.chaos_cutover_epoch
        chaos_subtype: ChaosSubtype | None = None
        urgent_interrupt_cycle = False
        is_operator_forced = False  # operator /api/trigger -> air-next (front-insert)
        consumed_force_clear_revision: int | None = None
        natural_banter_candidate = False
        natural_announcement = False
        # An admitted promised song whose file failed before playback retains
        # its request-owned handoff. Promote the oldest retry before arming the
        # next music cycle so a newer request cannot strand the earlier promise.
        state.promote_listener_request_retry_handoff()
        _drop_unmakeable_forced_ad(state, config)
        # A failed promised-song render retains its request-owned handoff. Arm
        # the retry at the cycle boundary, where consuming the force and later
        # queue admission cannot erase a newer operator directive mid-render.
        if state.listener_request_handoff is not None and state.force_next is None:
            state.force_listener_request_handoff_music()
        if state.chaos_pending is not None:
            chaos_subtype = state.chaos_pending
            urgent_interrupt_cycle = chaos_subtype is ChaosSubtype.URGENT_INTERRUPT
            state.chaos_last_degraded_reason = ""
            seg_type = SegmentType.BANTER
            logger.info("Chaos first-strike: %s", chaos_subtype.value)
        elif state.urgent_interrupt_force_next_revision is not None:
            # The owner is a dedicated priority slot, not merely the current
            # value of force_next. A later operator directive can replace that
            # shared slot while an urgent attempt renders; keep it intact and
            # deliver the warning first. Consume only the original safety force.
            urgent_interrupt_cycle = True
            seg_type = SegmentType.BANTER
            state.clear_force_next(
                expected_revision=state.urgent_interrupt_force_next_revision,
                expected_type=SegmentType.BANTER,
            )
            logger.info("Urgent interrupt safety retry")
        elif state.force_next is not None:
            seg_type = state.force_next
            if state.clear_force_next():
                consumed_force_clear_revision = state.force_next_revision
            # An operator trigger (not the 60s-silence rescue or other internal
            # forces) gets air-next: it is front-inserted so it airs at the next
            # boundary instead of behind the buffered lookahead.
            pending_operator_force = state.operator_force_pending
            is_operator_forced = pending_operator_force is seg_type
            if pending_operator_force is not None and not is_operator_forced:
                # A playlist move can replace force_next while an earlier Air
                # Next render is still guarded. Keep the operator pick queued,
                # but do not give the replacement segment front-insert status.
                state.set_force_next(pending_operator_force)
            # Keep operator_force_pending set through the whole render (cleared only
            # when the segment actually queues, in _front_insert_queue_and_shadow, or
            # on a discard below). That makes the second-trigger rejection hold for the
            # full render, so a later tap can't be front-inserted ahead of this pick.
            # The panel's "Triggered" row is suppressed once production.current shows
            # this kind building, so there is no duplicate row.
            logger.info("Forced trigger: %s (air-next=%s)", seg_type.value, is_operator_forced)
        elif _release_campaign_should_force_first_banter(state):
            seg_type = SegmentType.BANTER
            logger.info("Release campaign first airing: forcing a safe banter slot")
        elif _defer_natural_ad_until_music:
            seg_type = SegmentType.MUSIC
            logger.info("Deferring failed ad retry until real music lands")
        else:
            seg_type = next_segment_type_for(state, config)
            natural_banter_candidate = seg_type == SegmentType.BANTER
            if seg_type in _RUNWAY_GOVERNED_TYPES:
                should_defer, buffered = _should_defer_for_runway(queue, state, config.pacing.lookahead_segments)
                if should_defer:
                    logger.info(
                        "Runway governor: %.0fs buffered < %ds floor; airing music instead of %s",
                        buffered,
                        RUNWAY_FLOOR_SECONDS,
                        seg_type.value,
                    )
                    seg_type = SegmentType.MUSIC
            natural_announcement = seg_type in (SegmentType.STATION_ID, SegmentType.TIME_CHECK)
        if seg_type is SegmentType.BANTER and state.urgent_interrupt_force_next_revision is not None:
            urgent_interrupt_cycle = True
        if seg_type == SegmentType.MUSIC and not state.playlist and await _recover_local_rotation(state, config):
            natural_banter_candidate = False
        segment: Segment | None = None
        companionship_claim: ListenerSessionCueClaim | None = None
        audio_path: Path | None = None
        prepared_handoff: PreparedMusicHandoff | None = None
        fallback_segment: Segment | None = None
        fallback_audio_path: Path | None = None
        fallback_clip_audio_class: ClipAudioClass | None = None
        rendered_handoff_tail = False
        attempt_owner.begin()

        playback_tracks: tuple[Track, ...] | None = None
        predecessor_epoch = None
        if (is_operator_forced or urgent_interrupt_cycle) and seg_type in (
            SegmentType.BANTER,
            SegmentType.NEWS_FLASH,
            SegmentType.AD,
        ):
            # Snapshot once so all writers in this break describe the same delivered audio.
            playback_tracks = ()
            if not urgent_interrupt_cycle:
                predecessor_epoch = 0  # Snapshot found no identifiable song immediately ahead.
            if not urgent_interrupt_cycle and not _air_next_has_preceding_speech(queue, state):
                audible_track = state.audible_music_for_air_next()
                if audible_track is not None:
                    playback_tracks = (audible_track,)
                    predecessor_epoch = state.audible_playback_epoch

        def _discard_uncommitted_handoff_artifacts() -> None:
            """Release a rendered-but-unadmitted handoff and its dry fallback.

            The original queued song has not changed until
            ``commit_music_handoff`` succeeds, so every stale/quality/render
            exit before that point must delete only private split/render files.
            """

            nonlocal prepared_handoff, fallback_segment, fallback_audio_path, rendered_handoff_tail
            fallback_path: Path | None = None
            if fallback_segment is not None:
                fallback_path = fallback_segment.path
                _unlink_if_tmp_render(fallback_segment, config.tmp_dir)
                fallback_segment = None
            if fallback_audio_path is not None and fallback_audio_path != fallback_path:
                _unlink_if_tmp_render(
                    Segment(type=SegmentType.BANTER, path=fallback_audio_path, ephemeral=True),
                    config.tmp_dir,
                )
            fallback_audio_path = None
            if prepared_handoff is not None:
                _discard_prepared_handoff(prepared_handoff)
                prepared_handoff = None
            rendered_handoff_tail = False

        generation_revision = state.playlist_revision
        # source_revision bumps ONLY on a true source switch (switch_playlist),
        # while playlist_revision also bumps on benign in-place edits (shuffle/
        # add/move/enrich). Capturing both lets the stale gate tell a source
        # switch (stale_source) apart from a same-source playlist edit
        # (stale_playlist) for honest waste telemetry (#397). playlist_revision
        # is now only a cheap pre-filter: the discard itself needs
        # _music_segment_left_rotation to confirm the song is actually gone.
        generation_source_revision = state.source_revision
        generation_source_readiness = state.source_readiness
        # Live controls reserve continuity before their destructive queue change.
        # A completed render from before that change must never refill the queue
        # after the reservation has made its safety promise.
        generation_continuity_epoch = state.continuity_epoch
        # Home-capable speech captures the privacy era before its first context
        # await. A disable during fetch, script generation, TTS, egress, or a
        # full-queue wait therefore invalidates the finished render uniformly.
        generation_home_context = (
            state.home_context_policy_generation
            if (
                seg_type in _HOME_CONTEXT_RENDER_TYPES
                and config.homeassistant.enabled
                and config.homeassistant.context_enabled
                and bool(config.ha_token)
            )
            else None
        )

        def _home_submission_guard(captured_generation: int | None = generation_home_context) -> bool:
            """Fence Home-capable prompts immediately before provider submission."""
            if captured_generation is None:
                return True
            return bool(
                config.homeassistant.context_enabled and captured_generation == state.home_context_policy_generation
            )

        generation_provider_token = uuid4().hex

        success_callback: Callable[[], None] | None = None
        music_admission_track: Track | None = None
        stock_news_line = ""
        banter_commit = None
        listener_request_commit = None
        post_failure_backoff: float | None = None
        # Paths owned by this render attempt.  Parallel workers are always
        # settled before an exception reaches the outer recovery block, which
        # can then remove every partial without racing a late FFmpeg publish.
        # Successful sibling return paths are registered below; a TTS task that
        # fails before returning owns deletion of its raw/partial outputs.
        render_failure_scratch: set[Path] = set()

        if seg_type is SegmentType.MUSIC and jamendo_provider is not None and state.jamendo_insert_eligible():
            # Preparation is fully asynchronous and owns one artifact. Never
            # wait here: a miss immediately falls through to base rotation.
            transient_segment = jamendo_provider.take_ready_segment()
            if transient_segment is not None:
                try:
                    transient_track = _jamendo_track_from_segment(transient_segment)
                except (TypeError, ValueError):
                    transient_segment.release()
                    logger.warning("Rejected malformed transient Jamendo lease", exc_info=True)
                else:
                    segment = transient_segment
                    music_admission_track = transient_track

                    def _jamendo_callback(_track: Track = transient_track) -> None:
                        state.after_music(_track)

                    success_callback = _jamendo_callback
                    logger.info("Using prepared transient Jamendo track: %s", transient_track.display)

        if seg_type is SegmentType.MUSIC and segment is None and not state.playlist:
            logger.warning("Rotation pool empty; producing recovery banter until tracks are re-added")
            seg_type = SegmentType.BANTER
            natural_banter_candidate = False
            if is_operator_forced:
                state.operator_force_pending = None
                is_operator_forced = False

        async def _sleep_post_failure_backoff(delay: float | None) -> None:
            if delay is not None:
                await asyncio.sleep(delay)
                if asyncio.sleep is not _REAL_ASYNCIO_SLEEP:
                    await _REAL_ASYNCIO_SLEEP(0.02)

        # Per-iteration reset of the cross-domain-callback "landed" flag. The
        # flash/ad branches also reset it before generating, but resetting here
        # too keeps it provably scoped to one segment — a stale True from a
        # flash that failed mid-generation can never reach the next flash/ad.
        state.pending_callback_landed = False
        # Render-latency deep-dive: total wall time to build this segment, logged
        # at INFO on the Queued line below. Per-stage ffmpeg breakdown is at DEBUG
        # in audio/normalizer.py (set LOG_LEVEL=DEBUG for a soak).
        _t_render = time.monotonic()
        state.begin_render_timing(seg_type.value, started=_t_render)

        # Refresh Home Assistant context for banter/ad/news-flash segments.
        # NEWS_FLASH is included so the meteo flash grounds itself in a freshly
        # refreshed forecast (#626) — without it the weather arc was only ever
        # refreshed for banter/ad and a flash could air the startup snapshot.
        # The refresh is poll_interval-gated (cache read in the common case), and
        # the news-flash category (weather vs sports/traffic) isn't known until
        # write_news_flash runs, so the gate necessarily covers every flash, not
        # just weather. Staleness is bounded by the weather cache TTL plus one
        # poll interval, not made real-time — the TTL is deliberately unchanged.
        if (
            config.homeassistant.enabled
            and config.homeassistant.context_enabled
            and config.ha_token
            and seg_type in _HOME_CONTEXT_RENDER_TYPES
        ):
            # A foreground timeout is a wait timeout, not request cancellation.
            # The coordinator keeps exactly one request alive for up to 30s and
            # drains an accepted late result here, immediately before prompt
            # construction.  It never touches already-rendering/queued audio.
            # Authorization (narrow vs legacy) is threaded through the coordinator
            # from state.home_authorization at fetch time.
            ha_cache, fresh_one_shot_handoff = await context_coordinator.prepare_for_segment()
            if not _home_submission_guard():
                # Privacy can be revoked while prepare_for_segment is paused on
                # a foreground fetch.  The coordinator returns fail-soft audio
                # context, but this producer-owned generation fence is the last
                # check before any of that result reaches StationState.
                logger.info("Restarting producer cycle after Home-context revocation during preparation")
                state.finish_render_timing("discarded", reason=GenerationWasteReason.OPERATOR_PURGE)
                continue
            # Fail-soft: the scene namer is a mood garnish, and this block runs
            # OUTSIDE the segment-render try below — an exception here would
            # kill the producer task itself (INSTANT AUDIO). Same posture as
            # the schedule_label_generation wrap further down.
            if home_authorization.mode is HomeAuthorizationMode.NARROW:
                mood_it, mood_en = "", ""
            else:
                try:
                    mood_it, mood_en = resolve_home_mood(config, state, ha_cache)
                except Exception:
                    logger.warning("HA mood resolution failed (non-fatal)", exc_info=True)
                    mood_it, mood_en = ha_cache.mood, ha_cache.mood_en
            state.ha_context = ha_cache.summary
            state.ha_events_summary = ha_cache.events_summary
            state.ha_home_mood = mood_it
            state.ha_weather_arc = ha_cache.weather_arc
            state.ha_home_mood_en = mood_en
            state.ha_weather_arc_en = ha_cache.weather_arc_en
            state.ha_events_summary_en = ha_cache.events_summary_en
            state.ha_scored_entities = [entity.to_status_dict() for entity in ha_cache.scored]
            state.ha_denylist_hits = dict(ha_cache.denylist_hits)
            state.ha_catalog_hit_rate = ha_cache.catalog_hit_rate
            state.ha_label_stats = dict(getattr(ha_cache, "label_stats", {}) or {})
            state.ha_registry_source = str(getattr(ha_cache, "registry_source", "") or "")
            state.ha_context_entity_count = len(ha_cache.scored)
            state.ha_context_char_count = len(ha_cache.summary or "")
            _observe_home_context_director(state, config, ha_cache)
            ritual_matches = list(getattr(ha_cache, "ritual_recipe_matches", []) or [])
            state.ha_ritual_public_families = list(getattr(ha_cache, "ritual_public_families", []) or [])[:4]
            state.ha_ritual_context = ", ".join(state.ha_ritual_public_families)
            state.ha_ritual_matches = [
                match.to_status_dict() for match in ritual_matches if hasattr(match, "to_status_dict")
            ][:8]
            state.ha_ritual_recipe_audit = list(getattr(ha_cache, "ritual_recipe_audit", []) or [])[:16]
            raw_states = getattr(ha_cache, "raw_states", {})
            if isinstance(raw_states, dict) and home_authorization.mode is not HomeAuthorizationMode.NARROW:
                # Fail-soft: scheduling does synchronous preflight work before
                # creating the background task; an exception here must never
                # stop segment production (INSTANT AUDIO).
                try:
                    schedule_label_generation(
                        raw_states,
                        cache_dir=config.cache_dir,
                        config=config,
                        score_by_entity={entity.entity_id: entity.score for entity in ha_cache.scored},
                        bindings=home_authorization.bindings,
                    )
                except Exception:
                    logger.warning("HA label generation scheduling failed (non-fatal)", exc_info=True)
            timestamp = getattr(ha_cache, "timestamp", 0.0)
            state.ha_context_last_updated = timestamp if isinstance(timestamp, int | float) else 0.0
            # Dashboard HA moments: pick the most notable recent non-person event.
            # Restrict listener-visible events to the curated set: the full-snapshot
            # ingest would otherwise leak any HA entity's friendly_name (e.g.
            # binary_sensor.example_bedroom_motion, lock.example_front_door) to /public-status.
            state.ha_recent_event_count = len(ha_cache.events)
            _public_events = [
                e
                for e in ha_cache.events
                if not e.entity_id.startswith("person.") and e.entity_id in home_authorization.bindings.labels_it
            ]
            if _public_events:
                _gold_set = set(home_authorization.bindings.tier("gold"))
                best = max(
                    _public_events,
                    key=lambda e: (
                        e.entity_id in _gold_set,
                        e.timestamp,
                    ),
                )
                state.ha_last_event_label = best.label
                state.ha_last_event_ts = best.timestamp
                scored_labels_en = {entity["entity_id"]: entity["label"] for entity in state.ha_scored_entities}
                state.ha_last_event_label_en = scored_labels_en.get(
                    best.entity_id, ha_cache.last_event_label_en or best.label
                )
            else:
                state.ha_last_event_label = ""
                state.ha_last_event_ts = 0.0
                state.ha_last_event_label_en = ""
            # Reactive triggers — interrupt takes priority over ambient
            # directives.  A cached prompt view can retain recent events for
            # display, so only a just-adopted fresh handoff may consume them.
            if fresh_one_shot_handoff and not state.ha_pending_directive:
                result = check_reactive_triggers(
                    ha_cache.events,
                    ha_cache.raw_states,
                    config.homeassistant.timer_interrupts or None,
                    bindings=home_authorization.bindings,
                )
                if isinstance(result, InterruptSpec):
                    await _fire_interrupt(
                        state,
                        result,
                        queue,
                        skip_event,
                        enforce_global_cooldown=True,
                        bridge_tmp_dir=config.tmp_dir,
                    )
                elif isinstance(result, str):
                    state.ha_pending_directive = result
                    state.ha_pending_directive_moment_id = ""  # not a ritual moment
                    source_entity_id = str(getattr(result, "entity_id", "") or "")
                    state.ha_pending_directive_source = f"ha:{source_entity_id}" if source_entity_id else "ha"
            radio_gag_events: list[HomeEvent] = []
            ritual_gag_events: list[HomeEvent] = []
            ritual_interrupt: _PendingRitualInterrupt | None = None
            if fresh_one_shot_handoff:
                radio_gag_events = _apply_radio_event_matches(state, list(getattr(ha_cache, "radio_events", []) or []))
                ritual_gag_events, ritual_interrupt = _apply_ritual_recipe_matches(state, ritual_matches)
            if ritual_interrupt is not None:
                interrupt_outcome = cast(
                    InterruptFireOutcome,
                    await _fire_interrupt(
                        state,
                        ritual_interrupt.spec,
                        queue,
                        skip_event,
                        enforce_global_cooldown=True,
                        bridge_tmp_dir=config.tmp_dir,
                        return_outcome=True,
                    ),
                )
                if interrupt_outcome == "fired":
                    commit_ritual_recipe_match(ritual_interrupt.match)
                    # _fire_interrupt planted the directive (and blanked the
                    # receipt id); attach this moment's row so the urgent
                    # banter that consumes it carries the receipt to air.
                    state.ha_pending_directive_moment_id = _record_ritual_moment(
                        state, ritual_interrupt.match, lane="interrupt"
                    )
                else:
                    _record_ritual_moment(
                        state,
                        ritual_interrupt.match,
                        lane="interrupt",
                        status="dropped",
                        drop_reason={
                            "cooldown": "interrupt_cooldown",
                            "bridge_unavailable": "interrupt_bridge_unavailable",
                            "queue_drain_failed": "interrupt_queue_drain_failed",
                        }[interrupt_outcome],
                    )
            if home_authorization.mode is not HomeAuthorizationMode.NARROW:
                _maybe_arm_first_home_context_moment(
                    state,
                    ha_cache,
                    seg_type,
                    can_generate_banter=_sw.has_script_llm(config),
                )

            # Fold new events into the evening ledger
            # (watermark-deduped) and, for banter only, surface one eligible
            # running-gag. Ads stay gag-free. The ledger persists across
            # the addon's frequent restarts.
            if (
                state.evening_ledger is not None
                and home_authorization.mode is not HomeAuthorizationMode.NARROW
                and not state.ha_context_refresh_stale
                and context_coordinator.home_event_handoffs_allowed
            ):
                _now = time.time()
                state.evening_ledger.observe([*ha_cache.events, *radio_gag_events, *ritual_gag_events], now=_now)
                if seg_type == SegmentType.BANTER:
                    # Offer (don't spend) — the cooldown is marked in the banter
                    # success callback only if generated banter actually airs, so
                    # an LLM failure that falls back to a canned clip does not burn
                    # the callback.
                    offered = state.evening_ledger.offer_gag(now=_now)
                    if offered is not None:
                        state.ha_running_gag_key, state.ha_running_gag = offered
                        # Moment Receipt for ritual-sourced gags only: the
                        # bucket's ritual_family provenance (threaded in via
                        # HomeEvent) is what makes a receipt legitimate — a
                        # plain home-event gag has no ritual moment in v1.
                        state.ha_running_gag_moment_id = ""
                        if state.moment_store is not None:
                            try:
                                _bucket = state.evening_ledger.buckets.get(state.ha_running_gag_key)
                                if _bucket is not None and _bucket.ritual_family:
                                    state.ha_running_gag_moment_id = state.moment_store.record(
                                        lane="running_gag",
                                        family=_bucket.ritual_family,
                                        public_label=_bucket.label,
                                        entity_id=_bucket.entity_id,
                                        count=_bucket.count,
                                        now=_now,
                                    )
                            except Exception as exc:  # pragma: no cover - never break production
                                logger.debug("Moment receipt gag record failed: %s", exc)
                    else:
                        state.ha_running_gag = ""
                        state.ha_running_gag_key = ""
                        state.ha_running_gag_moment_id = ""
                else:
                    state.ha_running_gag = ""
                    state.ha_running_gag_key = ""
                    state.ha_running_gag_moment_id = ""
                state.evening_ledger.save_if_dirty(config.cache_dir)
            elif home_authorization.mode is HomeAuthorizationMode.NARROW:
                # A copied/restored cache can contain buckets elected by an
                # older install. Narrow mode may retain that file for explicit
                # future recovery, but it never offers or airs those callbacks.
                state.ha_running_gag = ""
                state.ha_running_gag_key = ""
                state.ha_running_gag_moment_id = ""
            elif state.evening_ledger is not None:
                # A stale/resync prompt must not bypass its blank context via a
                # previously observed home-event running gag.
                context_coordinator.suppress_stale_handoffs()
        # Flush Moment Receipts once per cycle at loop level, NOT inside the HA
        # block: streamer-side finalizes (airing → true outcome) set the dirty
        # flag from the playback loop, and must still reach disk when HA context
        # is disabled or its refresh stalls. Dirty-gated — a clean store is a
        # no-op, so this costs nothing on quiet cycles.
        if state.moment_store is not None:
            try:
                state.moment_store.save_if_dirty(config.cache_dir)
            except Exception:
                logger.debug("Moment receipt store save failed", exc_info=True)

        if generation_chaos_epoch != state.chaos_cutover_epoch:
            logger.info("Restarting producer cycle after interrupt cutover")
            state.finish_render_timing("discarded", reason=GenerationWasteReason.STALE_CHAOS)
            continue

        provider_observation_scope = state.bind_runtime_provider_observation_scope(generation_provider_token)
        try:
            if seg_type == SegmentType.MUSIC and segment is None:
                track = _select_accepted_music_track(
                    state,
                    config,
                    queue,
                    consumed_force_clear_revision=consumed_force_clear_revision,
                )
                playlist_idx: int = -1
                if track is None:
                    # Do not spin while every candidate is unavailable. Route
                    # through the same audible recovery ladder as a hard music
                    # rendering failure; the source denylist clears at restart.
                    raise RuntimeError("No eligible music tracks remain after unavailable-source rejections")
                logger.info("Producing MUSIC: %s", track.display)
                playlist_idx = next(
                    (i for i, t in enumerate(state.playlist) if t is track),
                    -1,
                )

                loop = asyncio.get_running_loop()
                state.set_gen("finding", "music", f"Finding {track.display}")
                _gen_ok = False
                try:
                    rendered = await _render_music_track(
                        track,
                        config,
                        temp_prefix="music",
                        context="music",
                        playlist=state.playlist,
                        timing_state=state,
                        source_readiness=generation_source_readiness,
                    )
                    _gen_ok = rendered is not None
                finally:
                    state.end_gen(ok=_gen_ok)
                if rendered is None:
                    state.finish_render_timing("failed", reason="render_unavailable")
                    continue
                norm_path = rendered.path
                norm_cached = rendered.cache_path
                norm_is_cached = rendered.cache_hit
                audio_source = "starter" if track.source == "starter" else "download"

                # Quality gate: reject truncated/silent downloads before queueing.
                # Circuit breaker: after MUSIC_QUALITY_GATE_REJECTION_LIMIT consecutive rejections, either serve a
                # packaged recovery clip (when the rejection is due to silence — i.e. all
                # available audio is silent and playing it would cause dead air) or
                # let the track through as-is (when rejected for other reasons such as being
                # short — silence is still worse than a slightly-short real track).
                if track.source != "starter" and not os.environ.get("MAMMAMIRADIO_SKIP_QUALITY_GATE"):
                    _music_loop = asyncio.get_running_loop()
                    try:
                        with _timed_render_stage(state, "quality"):
                            await _music_loop.run_in_executor(
                                None, validate_segment_audio, norm_path, SegmentType.MUSIC
                            )
                        _music_qg_rejections = 0
                    except AudioToolError as exc:
                        logger.warning("Audio tool unavailable, skipping music quality check: %s", exc)
                    except AudioQualityError as exc:
                        generation_source_readiness.mark_failure(
                            track.source,
                            "A source candidate did not pass audio checks",
                        )
                        _music_qg_rejections += 1
                        if _music_qg_rejections >= MUSIC_QUALITY_GATE_REJECTION_LIMIT:
                            _music_qg_rejections = 0
                            if "silence" in str(exc).lower():
                                # All available tracks are silent. Playing
                                # them would break the illusion with dead air.  Insert a
                                # packaged recovery clip instead so the stream stays alive.
                                # The rejected normalization is not safe recovery media
                                # either. Remove both its durable cache copy and its
                                # transient render before selecting a fallback.
                                norm_cached.unlink(missing_ok=True)
                                if not norm_is_cached:
                                    norm_path.unlink(missing_ok=True)
                                fallback = _pick_recovery_clip(state)
                                if fallback:
                                    logger.warning(
                                        "Quality gate circuit breaker: %d consecutive silence rejections — "
                                        "inserting packaged recovery clip to prevent dead air (%s: %s)",
                                        MUSIC_QUALITY_GATE_REJECTION_LIMIT,
                                        norm_path.name,
                                        exc,
                                    )
                                    await _queue_segment(
                                        Segment(
                                            type=SegmentType.BANTER,
                                            path=fallback,
                                            metadata={
                                                "type": "banter",
                                                "canned": True,
                                                "silence_fallback": True,
                                                "rescue": True,
                                                "title": "Station continuity",
                                            },
                                            ephemeral=False,
                                        )
                                    )
                                    state.finish_render_timing(
                                        "discarded", reason=GenerationWasteReason.QUALITY_GATE_REJECT
                                    )
                                    continue
                                # No packaged recovery clips — recycle the last known-good music
                                # norm rather than letting a silent file through.
                                last_good_payload = _blocklist_safe_last_music(
                                    state,
                                    purpose="quality gate circuit breaker",
                                )
                                if last_good_payload is not None:
                                    last_good, last_good_meta = last_good_payload.path, last_good_payload.metadata
                                else:
                                    last_good, last_good_meta = None, {}
                                if last_good and last_good != norm_cached:
                                    last_good_title = str(last_good_meta.get("title") or "").strip() or last_good.name
                                    last_good_artist = str(last_good_meta.get("artist") or "").strip()
                                    logger.warning(
                                        "Quality gate circuit breaker: silence with no banter fallback — "
                                        "recycling last-known-good music (%s: %s)",
                                        norm_path.name,
                                        exc,
                                    )
                                    queued_last_good = await _queue_segment(
                                        Segment(
                                            type=SegmentType.MUSIC,
                                            path=last_good,
                                            metadata={
                                                "type": "music",
                                                "recycled": True,
                                                "silence_fallback": True,
                                                "rescue": True,
                                                "title": last_good_title,
                                                "title_only": last_good_title,
                                                "artist": last_good_artist,
                                            },
                                            ephemeral=False,
                                        )
                                    )
                                    if queued_last_good:
                                        state.finish_render_timing(
                                            "discarded", reason=GenerationWasteReason.QUALITY_GATE_REJECT
                                        )
                                        continue
                                    logger.warning(
                                        "Quality gate circuit breaker: last-known-good music was rejected "
                                        "at queue admission — entering recovery ladder"
                                    )
                                # No eligible distinct last-known-good file, or its
                                # queue admission was rejected.
                                # Route through the broad producer recovery ladder so its
                                # sweeper and emergency-tone rungs can keep the station
                                # audible without ever queueing this rejected silent file.
                                logger.error(
                                    "Quality gate circuit breaker: silence, no banter, "
                                    "no distinct last-known-good music — entering recovery ladder (%s: %s)",
                                    norm_path.name,
                                    exc,
                                )
                                raise RuntimeError(
                                    "Music quality circuit breaker exhausted direct recovery media"
                                ) from exc
                            else:
                                # Short/quiet track — likely a real file that just barely
                                # missed the threshold.  Let it through; it's better than silence.
                                logger.warning(
                                    "Quality gate circuit breaker: %d consecutive rejections, "
                                    "allowing track through to prevent stream starvation (%s: %s)",
                                    MUSIC_QUALITY_GATE_REJECTION_LIMIT,
                                    norm_path.name,
                                    exc,
                                )
                        else:
                            # Drop the cached normalization so a poisoned output
                            # doesn't get re-served.  We intentionally do NOT
                            # session-denylist the source cache_key here: quality-gate
                            # rejections are normalization artifacts, and the
                            # circuit breaker is the
                            # right escape valve, not a per-track block.
                            norm_cached.unlink(missing_ok=True)
                            logger.warning("Quality gate rejected music track (%s): %s", norm_path.name, exc)
                            _record_generated_waste(
                                state,
                                SegmentType.MUSIC,
                                norm_path,
                                GenerationWasteReason.QUALITY_GATE_REJECT,
                                duration_sec=(track.duration_ms or 0) / 1000.0,
                                ephemeral=not norm_is_cached,
                            )
                            if not norm_is_cached:
                                norm_path.unlink(missing_ok=True)
                            state.finish_render_timing("discarded", reason=GenerationWasteReason.QUALITY_GATE_REJECT)
                            continue

                # Generate "Why this track?" rationale for listener UI
                rationale = generate_track_rationale(
                    track,
                    source=state.playlist_source,
                    listener=state.listener,
                )
                crate = classify_track_crate(track, state.playlist_source)

                # Studio bleed: mix faint prior banter under the start of the
                # music segment to create the "someone left a mic on" atmosphere.
                if track.source != "starter" and state.recent_banter_paths and random.random() < 0.35:
                    bleed_src = random.choice(list(state.recent_banter_paths))
                    if bleed_src.exists():
                        bleed_out = config.tmp_dir / f"bleed_{uuid4().hex[:8]}.mp3"
                        try:
                            with _timed_render_stage(state, "mix"):
                                await loop.run_in_executor(None, mix_quiet_bleed, norm_path, bleed_src, bleed_out)
                            if not norm_is_cached:
                                norm_path.unlink(missing_ok=True)
                            norm_path = bleed_out
                            norm_is_cached = False
                            logger.debug("Studio bleed applied to %s", norm_path.name)
                        except Exception as exc:
                            logger.debug("Studio bleed skipped: %s", exc)
                            bleed_out.unlink(missing_ok=True)

                segment = Segment(
                    type=SegmentType.MUSIC,
                    path=norm_path,
                    duration_sec=(track.duration_ms or 0) / 1000.0,
                    metadata={
                        "title": track.display,
                        "artist": track.artist,
                        "title_only": track.title,
                        "youtube_id": track.youtube_id,
                        "spotify_id": track.spotify_id,
                        "album_art": track.album_art,
                        "duration_ms": track.duration_ms,
                        "provider_track_id": track.provider_track_id,
                        "music_attribution": track.attribution.to_dict() if track.attribution else None,
                        "rationale": rationale,
                        "crate": crate,
                        "audio_source": audio_source,
                        "clip_audio_class": _CLIP_AUDIO_CLASS_COMMERCIAL_MUSIC,
                        "playlist_index": playlist_idx,
                        "source_kind": getattr(track, "source", ""),
                        "heading_id": track.heading_id,
                        **state.listener_request_handoff_metadata(track),
                    },
                    ephemeral=not norm_is_cached,
                )
                _bound_track = track
                _bound_rendered = rendered
                music_admission_track = _bound_track

                def _music_callback(
                    _t=_bound_track,
                    _r=_bound_rendered,
                    _readiness=generation_source_readiness,
                ) -> None:
                    # A finished render is not readiness proof until every
                    # source/playlist/continuity gate accepts it into the real
                    # queue. Same-source edits share this evidence object, so a
                    # ban landing mid-render must not be overwritten by the
                    # retired render just before it is discarded as stale.
                    _readiness.mark_playable(_t.source)
                    _arm_accepted_heading_announcement(state, _t)
                    state.after_music(_t)
                    _remember_rendered_music(_r, state)

                success_callback = _music_callback

            elif seg_type == SegmentType.BANTER:
                logger.info("Producing BANTER")

                # Reset the pending verbal gag — write_banter sets it ONLY on the
                # LLM success path, so a canned/failed banter never leaves a stale
                # gag for the success callback to commit (B-i).
                state.pending_verbal_gag = None
                # Reset the Moment Receipt handoff the same way: a previous cycle
                # that consumed a directive but then died before the build (TTS
                # failure, quality-gate reject, chaos discard) must not leave its
                # id behind for an unrelated banter to wear on air. Its consumed
                # directive is gone, so the elected row is demoted honestly
                # instead of reading "waiting for its break" until retention.
                if (
                    state.last_banter_ritual_moment_id
                    and state.last_banter_ritual_moment_id != state.ha_pending_directive_moment_id
                ):
                    _mark_moment_dropped(
                        state,
                        state.last_banter_ritual_moment_id,
                        "generation_failed",
                        "stale-handoff",
                    )
                state.last_banter_ritual_moment_id = ""
                state.last_banter_home_fact = None
                state.last_banter_return_authority = None
                state.last_banter_line_loss = None

                def _drop_unqueued_banter_receipts(reason: str, context: str) -> None:
                    ritual_id = state.last_banter_ritual_moment_id
                    if ritual_id and ritual_id != state.ha_pending_directive_moment_id:
                        _mark_moment_dropped(state, ritual_id, reason, f"{context}:ritual")
                    state.last_banter_ritual_moment_id = ""
                    _mark_moment_dropped(state, state.ha_running_gag_moment_id, reason, f"{context}:gag")
                    state.ha_running_gag_moment_id = ""

                impossible_tts = False
                canned = None
                banter_audio_class: ClipAudioClass = _CLIP_AUDIO_CLASS_UNKNOWN
                trans_track_ref: str | None = None
                loop = asyncio.get_running_loop()
                packaged_banter_contextual = (
                    natural_banter_candidate
                    and chaos_subtype is None
                    and not is_operator_forced
                    and not urgent_interrupt_cycle
                    and not state.pending_requests
                    and not state.ha_pending_directive
                    and config.party_mode is None
                )
                first_home_context_moment_pending = state.ha_pending_directive == FIRST_HOME_CONTEXT_MOMENT_DIRECTIVE
                home_context_director = state.home_context_director
                # A pending reactive/first-moment directive carries its own home
                # payload (and the FIRST CONNECTED HOME MOMENT directive asks the
                # host to cite concrete home details), so it must keep the legacy
                # ha_context/events/weather sections. Only director-owned casual
                # breaks suppress them, and those are the only breaks that select a
                # prompt_fact — so the flag and the selection share one condition.
                use_directed_home_context = (
                    chaos_subtype is None and home_context_director is not None and not state.ha_pending_directive
                )
                prompt_fact: PromptFact | None = None
                # Only select when real banter will actually be generated: the
                # canned/impossible no-LLM branch below never consumes a fact, and
                # selecting there would advance rotation/counters for a cue that
                # never airs.
                if use_directed_home_context and home_context_director is not None and _sw.has_script_llm(config):
                    try:
                        prompt_fact = home_context_director.select(lane="casual")
                    except Exception:
                        logger.debug("Home context director selection failed", exc_info=True)

                if _companionship_banter_eligible(
                    state,
                    natural_banter=natural_banter_candidate,
                    chaos_subtype=chaos_subtype,
                    is_operator_forced=is_operator_forced,
                    prompt_fact=prompt_fact,
                    script_llm_available=_sw.has_script_llm(config),
                    special_mode_active=config.party_mode is not None,
                ):
                    companionship_claim = state.listener_session.claim_companionship()

                if (
                    chaos_subtype is None
                    and not _sw.has_script_llm(config)
                    and not impossible_tts
                    and (is_operator_forced or not state.pending_requests)
                ):
                    # Draw unique mode-safe breaks from the 21-clip reviewed bank.
                    if state.canned_clips_streamed < SHAREWARE_CANNED_LIMIT:
                        canned = _pick_packaged_banter_clip(
                            queue,
                            state,
                            config,
                            contextual=packaged_banter_contextual,
                        )
                    if not canned:
                        line = generate_impossible_line(
                            segments_produced=state.segments_produced,
                            listener_patterns=state.listener.patterns,
                        )
                        logger.info("Impossible moment (no LLM): %s", line[:60])
                        try:
                            prepared_candidate = (
                                None
                                if is_operator_forced
                                else await _prepare_music_handoff(queue, config, tail_seconds=8.0)
                            )
                            impossible_result = await _synthesize_impossible_moment(
                                line,
                                config,
                                state,
                                prepared_candidate,
                                return_fallback=True,
                            )
                            if isinstance(impossible_result, tuple):
                                (
                                    audio_path,
                                    fallback_audio_path,
                                    prepared_handoff,
                                ) = impossible_result
                                banter_audio_class = (
                                    _CLIP_AUDIO_CLASS_COMMERCIAL_MUSIC
                                    if prepared_handoff is not None
                                    else _CLIP_AUDIO_CLASS_SPEECH
                                )
                                if prepared_handoff is not None:
                                    fallback_clip_audio_class = _CLIP_AUDIO_CLASS_SPEECH
                            else:
                                # Compatibility for patched/legacy synthesis
                                # seams that return only a path.  A reserved
                                # predecessor that the seam does not account for
                                # is never safe named context.
                                audio_path = impossible_result
                                fallback_audio_path = None
                                prepared_handoff = None
                                if prepared_candidate is not None:
                                    _discard_prepared_handoff(prepared_candidate)
                                    banter_audio_class = _CLIP_AUDIO_CLASS_COMMERCIAL_MUSIC
                                else:
                                    banter_audio_class = _CLIP_AUDIO_CLASS_SPEECH
                            attempt_owner.own_paths(audio_path, fallback_audio_path)
                            attempt_owner.own_prepared(prepared_handoff)
                            rendered_handoff_tail = prepared_handoff is not None
                            impossible_tts = True
                        except TTSUnavailableError as exc:
                            logger.warning("Impossible TTS unavailable; trying canned fallback: %s", exc)
                            canned = _pick_packaged_banter_clip(queue, state, config, contextual=False)
                            if canned is None:
                                raise
                        except Exception as exc:
                            logger.warning("Impossible TTS failed, falling back to canned: %s", exc)
                            canned = _pick_packaged_banter_clip(queue, state, config, contextual=False)

                banter_expected_min_duration_sec: float | None = None
                banter_expected_line_count: int | None = None
                _banter_attempt_id: str = ""

                if canned:
                    logger.info("Using pre-bundled banter clip: %s", canned.name)
                    audio_path = canned
                    banter_audio_class = _CLIP_AUDIO_CLASS_UNKNOWN
                    state.last_banter_script = [{"host": "Radio", "text": "(pre-recorded banter)"}]
                elif not impossible_tts:
                    banter_audio_class = _CLIP_AUDIO_CLASS_SPEECH
                    try:
                        from mammamiradio.core.provenance_ctx import (
                            CallCollector,
                            reset_collector,
                            set_collector,
                        )

                        if chaos_subtype is not None:
                            _banter_attempt_id = uuid4().hex
                            _banter_collector = CallCollector(attempt_id=_banter_attempt_id)
                            _prov_tok = set_collector(_banter_collector)
                            state.set_gen("writing", "banter", "Writing banter")
                            _gen_ok = False
                            try:
                                lines, listener_request_commit = await _sw.write_banter(
                                    state,
                                    config,
                                    chaos_subtype=chaos_subtype,
                                    include_listener_request=False,
                                    playback_tracks=playback_tracks,
                                    submission_guard=_home_submission_guard,
                                )
                                _gen_ok = True
                            finally:
                                reset_collector(_prov_tok)
                                state.end_gen(ok=_gen_ok)
                            (
                                lines,
                                _unused_transition,
                                truth_changed,
                                _transition_replaced,
                            ) = await _listener_truth_guard(state, config, lines, playback_tracks=playback_tracks)
                            if truth_changed:
                                _abandon_banter_commit(state, listener_request_commit)
                                _release_campaign_abandon_in_flight(state)
                                _drop_unqueued_banter_receipts("generation_failed", "listener-truth-repair")
                                listener_request_commit = None
                            shape_id, skip_reason = _shape_fields_for_final_banter(
                                listener_request_commit,
                                truth_changed=truth_changed,
                            )
                            line_texts = [line.text for line in lines]
                            _emit_segment_prepared(
                                state,
                                segment_id=_banter_attempt_id,
                                role="banter",
                                final_script=line_texts,
                                collector=_banter_collector,
                                exchange_lines=[{"host": line.host.name, "text": line.text} for line in lines],
                                line_accounting=state.last_banter_line_loss,
                                exchange_shape_id=shape_id,
                                exchange_shape_skip_reason=skip_reason,
                            )
                            banter_expected_min_duration_sec = _expected_banter_duration_sec(line_texts)
                            banter_expected_line_count = len(line_texts) if len(line_texts) > 1 else None
                            with _timed_render_stage(state, "tts"):
                                audio_path = await synthesize_dialogue(lines, config.tmp_dir, state=state)
                            state.last_banter_script = [
                                {
                                    "host": line.host.name,
                                    "text": line.text,
                                    "type": "chaos_banter",
                                    "chaos_subtype": chaos_subtype.value,
                                }
                                for line in lines
                            ]
                        else:
                            # Generate transition voice + banter in parallel
                            _banter_attempt_id = uuid4().hex
                            _banter_collector = CallCollector(attempt_id=_banter_attempt_id)
                            _prov_tok = set_collector(_banter_collector)
                            state.set_gen("writing", "banter", "Writing banter")
                            _gen_ok = False
                            try:
                                transition_task = _sw.write_transition(
                                    state, config, next_segment="banter", playback_tracks=playback_tracks
                                )

                                async def _write_banter_with_commit_handoff(
                                    current_playback_tracks: tuple[Track, ...] | None = playback_tracks,
                                    current_prompt_fact: PromptFact | None = prompt_fact,
                                    current_use_directed_home_context: bool = use_directed_home_context,
                                    current_companionship_claim: ListenerSessionCueClaim | None = companionship_claim,
                                    current_include_listener_request: bool = not (
                                        is_operator_forced or urgent_interrupt_cycle
                                    ),
                                ) -> tuple[list[DialogueLine], Any]:
                                    nonlocal listener_request_commit
                                    result = await _sw.write_banter(
                                        state,
                                        config,
                                        prompt_fact=current_prompt_fact,
                                        use_directed_home_context=current_use_directed_home_context,
                                        include_listener_request=current_include_listener_request,
                                        playback_tracks=current_playback_tracks,
                                        submission_guard=_home_submission_guard,
                                        companionship_context=(
                                            current_companionship_claim.prompt_context
                                            if current_companionship_claim is not None
                                            else None
                                        ),
                                    )
                                    # Capture before the sibling group exposes a
                                    # transition failure/cancellation. Planning may
                                    # already own the listener pin even when tuple
                                    # unpacking never runs in the caller.
                                    listener_request_commit = result[1]
                                    return result

                                script_results = await _gather_all_settled(
                                    transition_task,
                                    _write_banter_with_commit_handoff(),
                                    cancel_children_on_parent_cancel=True,
                                )
                                _raise_first_settled_error(script_results)
                                trans_host, trans_text, trans_track_ref = cast(
                                    tuple[HostPersonality, str, str | None], script_results[0]
                                )
                                lines, listener_request_commit = cast(tuple[list[DialogueLine], Any], script_results[1])
                                _gen_ok = True
                            finally:
                                reset_collector(_prov_tok)
                                state.end_gen(ok=_gen_ok)
                            (
                                lines,
                                guarded_transition,
                                truth_changed,
                                transition_replaced,
                            ) = await _listener_truth_guard(
                                state,
                                config,
                                lines,
                                transition_text=trans_text,
                                playback_tracks=playback_tracks,
                            )
                            assert guarded_transition is not None
                            trans_text = guarded_transition
                            if truth_changed:
                                _abandon_banter_commit(state, listener_request_commit)
                                _release_campaign_abandon_in_flight(state)
                                _drop_unqueued_banter_receipts("generation_failed", "listener-truth-repair")
                                listener_request_commit = None
                            shape_id, skip_reason = _shape_fields_for_final_banter(
                                listener_request_commit,
                                truth_changed=truth_changed,
                            )
                            if transition_replaced:
                                trans_track_ref = None
                            line_texts = [trans_text] + [line.text for line in lines]
                            _emit_segment_prepared(
                                state,
                                segment_id=_banter_attempt_id,
                                role="banter",
                                final_script=line_texts,
                                collector=_banter_collector,
                                exchange_lines=[{"host": line.host.name, "text": line.text} for line in lines],
                                line_accounting=state.last_banter_line_loss,
                                exchange_shape_id=shape_id,
                                exchange_shape_skip_reason=skip_reason,
                            )
                            banter_expected_min_duration_sec = _expected_banter_duration_sec(line_texts)
                            banter_expected_line_count = len(line_texts) if len(line_texts) > 1 else None

                            # Synthesize transition + dialogue in parallel.  The
                            # frame split only prepares artifacts; it never
                            # shortens the queued song until final admission.
                            handoff_task = asyncio.create_task(_prepare_music_handoff(queue, config, tail_seconds=8.0))
                            trans_voice_path = config.tmp_dir / f"trans_{uuid4().hex[:8]}.mp3"
                            xfade_out = config.tmp_dir / f"banter_trans_{uuid4().hex[:8]}.mp3"
                            attempt_owner.own_paths(trans_voice_path, xfade_out)
                            render_failure_scratch.update({trans_voice_path, xfade_out})
                            prosody: dict[str, str] = {}
                            if trans_host.personality.energy > 50:
                                prosody["rate"] = "+5%"

                            async def _do_transition(
                                _text=trans_text,
                                _host=trans_host,
                                _path=trans_voice_path,
                                _prosody=prosody,
                                _handoff_task=handoff_task,
                                _xfade_out=xfade_out,
                            ) -> tuple[Path, bool, PreparedMusicHandoff | None]:
                                with _timed_render_stage(state, "tts"):
                                    await synthesize(
                                        _text,
                                        _host.voice,
                                        _path,
                                        **_prosody,
                                        engine=_host.engine,
                                        edge_fallback_voice=_host.edge_fallback_voice,
                                        voice_settings=_host.voice_settings,
                                        elevenlabs_model=_host.elevenlabs_model,
                                        delivery_profile=_host.delivery_profile,
                                        host_name=_host.name,
                                        state=state,
                                    )
                                handoff = await _handoff_task
                                with _timed_render_stage(state, "mix"):
                                    result = await _try_crossfade(
                                        _path,
                                        config,
                                        _xfade_out,
                                        handoff,
                                        keep_voice=True,
                                    )
                                return result, result == _xfade_out, handoff if result == _xfade_out else None

                            async def _do_dialogue(_lines=lines, _tmp_dir=config.tmp_dir) -> Path:
                                with _timed_render_stage(state, "tts"):
                                    return await synthesize_dialogue(_lines, _tmp_dir, state=state)

                            transition_render_task = asyncio.create_task(_do_transition())
                            dialogue_render_task = asyncio.create_task(_do_dialogue())
                            try:
                                transition_result, dialogue_result = await _gather_owned_child_tasks(
                                    [transition_render_task, dialogue_render_task],
                                    config.tmp_dir,
                                )
                                tail_transition_path, rendered_handoff_tail, prepared_handoff = cast(
                                    tuple[Path, bool, PreparedMusicHandoff | None],
                                    transition_result,
                                )
                                banter_path = cast(Path, dialogue_result)
                                attempt_owner.own_paths(tail_transition_path, banter_path)
                                attempt_owner.own_prepared(prepared_handoff)
                                if rendered_handoff_tail:
                                    banter_audio_class = _CLIP_AUDIO_CLASS_COMMERCIAL_MUSIC
                            except BaseException:
                                await _discard_prepared_handoff_task(handoff_task, config.tmp_dir)
                                _unlink_path_best_effort(trans_voice_path)
                                _unlink_path_best_effort(xfade_out)
                                raise

                            # Produce a dry/generic alternative before committing
                            # the pair.  A last-moment queue/control race keeps
                            # the original full song and queues this alternative.
                            audio_path = config.tmp_dir / f"banter_full_{uuid4().hex[:8]}.mp3"
                            attempt_owner.own_path(audio_path)
                            render_failure_scratch.add(audio_path)
                            banter_concat_tasks: list[asyncio.Task] = []
                            try:
                                if rendered_handoff_tail and prepared_handoff is not None:
                                    fallback_audio_path = config.tmp_dir / f"banter_dry_{uuid4().hex[:8]}.mp3"
                                    fallback_clip_audio_class = _CLIP_AUDIO_CLASS_SPEECH
                                    attempt_owner.own_path(fallback_audio_path)
                                    render_failure_scratch.add(fallback_audio_path)
                                    banter_concat_tasks = [
                                        asyncio.create_task(
                                            _run_owned_thread(
                                                concat_files,
                                                [tail_transition_path, banter_path],
                                                audio_path,
                                                200,
                                                False,
                                                strict_duration=True,
                                            )
                                        ),
                                        asyncio.create_task(
                                            _run_owned_thread(
                                                concat_files,
                                                [trans_voice_path, banter_path],
                                                fallback_audio_path,
                                                200,
                                                False,
                                                strict_duration=True,
                                            )
                                        ),
                                    ]
                                    with _timed_render_stage(state, "mix"):
                                        await _gather_owned_child_tasks(banter_concat_tasks, config.tmp_dir)
                                else:
                                    with _timed_render_stage(state, "mix"):
                                        await _run_owned_thread(
                                            concat_files,
                                            [tail_transition_path, banter_path],
                                            audio_path,
                                            200,
                                            False,
                                            strict_duration=True,
                                        )
                            except BaseException:
                                _unlink_path_best_effort(audio_path)
                                if fallback_audio_path is not None:
                                    _unlink_path_best_effort(fallback_audio_path)
                                raise
                            finally:
                                _unlink_path_best_effort(trans_voice_path)
                                if tail_transition_path != trans_voice_path:
                                    _unlink_path_best_effort(tail_transition_path)
                                _unlink_path_best_effort(banter_path)

                            state.recent_transition_texts.append(trans_text)
                            state.last_banter_script = [
                                {"host": trans_host.name, "text": trans_text, "type": "transition"},
                            ] + [{"host": line.host.name, "text": line.text} for line in lines]
                    except TTSUnavailableError as exc:
                        if chaos_subtype is not None:
                            _unlink_render_scratch(render_failure_scratch)
                            state.chaos_audio_failures += 1
                            state.chaos_last_degraded_reason = "audio_failure"
                            logger.warning("Chaos speech unavailable; trying canned fallback: %s", exc)
                            canned = _pick_packaged_banter_clip(queue, state, config, contextual=False)
                            if canned is None:
                                if state.chaos_audio_failures >= CHAOS_AUDIO_FAILURE_LIMIT:
                                    state.chaos_pending = None
                                    state.chaos_last_degraded_reason = "strike_abandoned"
                                    logger.error(
                                        "Chaos first-strike abandoned after %d failures",
                                        state.chaos_audio_failures,
                                    )
                                raise
                            banter_expected_min_duration_sec = None
                            banter_expected_line_count = None
                            audio_path = canned
                            banter_audio_class = _CLIP_AUDIO_CLASS_UNKNOWN
                            _drop_unqueued_banter_receipts("canned_fallback", "chaos-canned-fallback")
                            state.last_banter_script = [
                                {
                                    "host": "Radio",
                                    "text": "(pre-recorded chaos fallback)",
                                    "type": "chaos_audio_fallback",
                                    "chaos_subtype": chaos_subtype.value,
                                }
                            ]
                        else:
                            _unlink_render_scratch(render_failure_scratch)
                            _abandon_banter_commit(state, listener_request_commit)
                            listener_request_commit = None
                            _drop_unqueued_banter_receipts("generation_failed", "tts-failure")
                            _release_campaign_abandon_in_flight(state)
                            raise
                    except Exception as exc:
                        _unlink_render_scratch(render_failure_scratch)
                        if chaos_subtype is not None:
                            state.chaos_audio_failures += 1
                            state.chaos_last_degraded_reason = "audio_failure"
                            logger.warning("Chaos audio generation failed; trying canned fallback: %s", exc)
                            canned = _pick_packaged_banter_clip(queue, state, config, contextual=False)
                            if canned:
                                banter_expected_min_duration_sec = None
                                banter_expected_line_count = None
                                audio_path = canned
                                banter_audio_class = _CLIP_AUDIO_CLASS_UNKNOWN
                                # This canned clip never carries the directive/gag on
                                # air (attach_moment_ids below will be False) — demote
                                # both receipts now, not just on a successful queue.
                                # Otherwise a segment that later hits the stale/chaos-
                                # cutover discard gate (which reads segment.metadata,
                                # already stripped of these ids for a canned clip)
                                # leaves the row "elected" until restart/7-day prune.
                                _drop_unqueued_banter_receipts("canned_fallback", "chaos-canned-fallback")
                                state.last_banter_script = [
                                    {
                                        "host": "Radio",
                                        "text": "(pre-recorded chaos fallback)",
                                        "type": "chaos_audio_fallback",
                                        "chaos_subtype": chaos_subtype.value,
                                    }
                                ]
                            else:
                                if state.chaos_audio_failures >= CHAOS_AUDIO_FAILURE_LIMIT:
                                    state.chaos_pending = None
                                    state.chaos_last_degraded_reason = "strike_abandoned"
                                    logger.error(
                                        "Chaos first-strike abandoned after %d failures",
                                        state.chaos_audio_failures,
                                    )
                                else:
                                    await asyncio.sleep(CHAOS_AUDIO_FAILURE_BACKOFF_SECONDS)
                                _discard_uncommitted_handoff_artifacts()
                                state.finish_render_timing("failed", reason="render_failure")
                                continue
                        else:
                            logger.warning("Banter TTS failed, skipping segment: %s", exc)
                            _abandon_banter_commit(state, listener_request_commit)
                            _drop_unqueued_banter_receipts("generation_failed", "tts-failure")
                            # Commit-free net: on a transition+banter gather failure
                            # the tuple never unpacks, so listener_request_commit is
                            # None and the abandon above is a no-op. Restore any
                            # begun-but-unqueued beat by ledger status.
                            _release_campaign_abandon_in_flight(state)
                            _discard_uncommitted_handoff_artifacts()
                            state.finish_render_timing("failed", reason="render_failure")
                            continue

                audio_path = cast(Path, audio_path)
                if not os.environ.get("MAMMAMIRADIO_SKIP_QUALITY_GATE"):
                    try:
                        expected_min_duration_sec = None if canned else banter_expected_min_duration_sec
                        expected_line_count = None if canned else banter_expected_line_count
                        with _timed_render_stage(state, "quality"):
                            await loop.run_in_executor(
                                None,
                                partial(
                                    validate_segment_audio,
                                    audio_path,
                                    SegmentType.BANTER,
                                    expected_min_duration_sec=expected_min_duration_sec,
                                    expected_line_count=expected_line_count,
                                ),
                            )
                    except AudioToolError as exc:
                        logger.warning("Audio tool unavailable, skipping banter quality check: %s", exc)
                    except AudioQualityError as exc:
                        logger.warning("Quality gate rejected banter (%s): %s", audio_path.name, exc)
                        if chaos_subtype is not None:
                            state.chaos_audio_failures += 1
                            state.chaos_last_degraded_reason = "audio_failure"
                        if canned is None:
                            _abandon_banter_commit(state, listener_request_commit)
                            _record_generated_waste(
                                state,
                                SegmentType.BANTER,
                                audio_path,
                                GenerationWasteReason.QUALITY_GATE_REJECT,
                                # Probe the real rendered length so speech waste is
                                # counted like music waste (which passes a duration).
                                # Without this, banter rejects record 0.0s and the
                                # duration-based "discarding often" gate never sees
                                # them. Best-effort helper: returns 0.0, never raises.
                                duration_sec=await loop.run_in_executor(None, _probe_segment_duration, audio_path),
                            )
                            audio_path.unlink(missing_ok=True)
                        fallback_canned = _pick_packaged_banter_clip(
                            queue,
                            state,
                            config,
                            contextual=False,
                        )
                        if fallback_canned:
                            try:
                                with _timed_render_stage(state, "quality"):
                                    await loop.run_in_executor(
                                        None, validate_segment_audio, fallback_canned, SegmentType.BANTER
                                    )
                                logger.info(
                                    "Using canned banter fallback after quality reject: %s", fallback_canned.name
                                )
                                audio_path = fallback_canned
                                if prepared_handoff is not None:
                                    _discard_prepared_handoff(prepared_handoff)
                                    prepared_handoff = None
                                if fallback_audio_path is not None:
                                    fallback_audio_path.unlink(missing_ok=True)
                                    fallback_audio_path = None
                                rendered_handoff_tail = False
                                canned = fallback_canned
                                banter_audio_class = _CLIP_AUDIO_CLASS_UNKNOWN
                                trans_track_ref = None
                                # Same as the chaos-exception fallback above: this canned
                                # clip carries neither receipt on air, so demote both now
                                # rather than leaving the gag id to leak into a later
                                # discard/enqueue-failure that can't recover it from
                                # segment.metadata (already stripped for a canned clip).
                                _drop_unqueued_banter_receipts("canned_fallback", "quality-canned-fallback")
                                fallback_text = "(pre-recorded banter)"
                                fallback_type = "banter"
                                if chaos_subtype is not None:
                                    fallback_text = "(pre-recorded chaos fallback)"
                                    fallback_type = "chaos_audio_fallback"
                                state.last_banter_script = [
                                    {
                                        "host": "Radio",
                                        "text": fallback_text,
                                        "type": fallback_type,
                                        "chaos_subtype": chaos_subtype.value if chaos_subtype else "",
                                    }
                                ]
                            except AudioToolError as fallback_tool_exc:
                                logger.warning(
                                    "Audio tool unavailable during fallback quality check: %s", fallback_tool_exc
                                )
                            except AudioQualityError as fallback_exc:
                                logger.error(
                                    "ASSET CORRUPTION: canned banter fallback also rejected (%s): %s",
                                    fallback_canned.name,
                                    fallback_exc,
                                )
                                if chaos_subtype is not None:
                                    if state.chaos_audio_failures >= CHAOS_AUDIO_FAILURE_LIMIT:
                                        state.chaos_pending = None
                                        state.chaos_last_degraded_reason = "strike_abandoned"
                                        logger.error(
                                            "Chaos first-strike abandoned after %d failures",
                                            state.chaos_audio_failures,
                                        )
                                    else:
                                        await asyncio.sleep(CHAOS_AUDIO_FAILURE_BACKOFF_SECONDS)
                                _drop_unqueued_banter_receipts("generation_failed", "fallback-quality-reject")
                                _discard_uncommitted_handoff_artifacts()
                                state.finish_render_timing(
                                    "discarded", reason=GenerationWasteReason.QUALITY_GATE_REJECT
                                )
                                continue
                        else:
                            _drop_unqueued_banter_receipts("generation_failed", "quality-reject")
                            if chaos_subtype is not None:
                                if state.chaos_audio_failures >= CHAOS_AUDIO_FAILURE_LIMIT:
                                    state.chaos_pending = None
                                    state.chaos_last_degraded_reason = "strike_abandoned"
                                    logger.error(
                                        "Chaos first-strike abandoned after %d failures",
                                        state.chaos_audio_failures,
                                    )
                                else:
                                    await asyncio.sleep(CHAOS_AUDIO_FAILURE_BACKOFF_SECONDS)
                            state.finish_render_timing("discarded", reason=GenerationWasteReason.QUALITY_GATE_REJECT)
                            _discard_uncommitted_handoff_artifacts()
                            continue

                if canned is None:
                    try:
                        if fallback_audio_path is not None and prepared_handoff is not None:
                            audio_path, fallback_audio_path = await _apply_paired_talk_beds(
                                audio_path,
                                fallback_audio_path,
                                config,
                                state,
                                primary_prefix="banter",
                                fallback_prefix="banter_dry",
                            )
                            attempt_owner.own_paths(audio_path, fallback_audio_path)
                            fallback_clip_audio_class = _CLIP_AUDIO_CLASS_STATION_BED
                        else:
                            audio_path = await _apply_and_adopt_talk_bed(
                                audio_path,
                                config,
                                state,
                                prefix="banter",
                            )
                            attempt_owner.own_path(audio_path)
                            if banter_audio_class != _CLIP_AUDIO_CLASS_COMMERCIAL_MUSIC:
                                # ``_apply_talk_bed`` passes no queue track, so
                                # its successful packaged/synthetic underlay is
                                # producer-owned station audio.
                                banter_audio_class = _CLIP_AUDIO_CLASS_STATION_BED
                    except Exception as exc:
                        logger.warning("Talk bed generation failed, using dry banter: %s", exc)

                # One-shot studio humanity event: cough, paper rustle, etc.
                # Only fires once per session, only after 15+ segments produced.
                if (
                    not _humanity_event_fired
                    and _segments_produced >= 15
                    and canned is None
                    and fallback_audio_path is None
                    and random.random() < 0.10
                ):
                    sfx_studio_dir = _DEMO_ASSETS_DIR / "sfx" / "studio"
                    if sfx_studio_dir.is_dir():
                        sfx_files = list(sfx_studio_dir.glob("*.mp3"))
                        if sfx_files:
                            sfx_pick = random.choice(sfx_files)
                            humanity_out = config.tmp_dir / f"humanity_{uuid4().hex[:8]}.mp3"
                            attempt_owner.own_path(humanity_out)
                            try:
                                with _timed_render_stage(state, "mix"):
                                    await _run_owned_thread(
                                        mix_oneshot_sfx,
                                        audio_path,
                                        sfx_pick,
                                        humanity_out,
                                        2.0,
                                        -18.0,
                                    )
                                if canned is None:
                                    _unlink_path_best_effort(audio_path)
                                audio_path = humanity_out
                                _humanity_event_fired = True
                                logger.info("Studio humanity event: %s", sfx_pick.name)
                            except Exception as exc:
                                logger.debug("Humanity event skipped: %s", exc)
                                _unlink_path_best_effort(humanity_out)
                            except BaseException:
                                _unlink_path_best_effort(humanity_out)
                                raise

                # A canned/impossible fallback carries none of the generated
                # listener promise. Restore any synchronous request pin claimed
                # while planning the discarded copy, and do not make admission
                # validate or later apply that orphaned commit against the clip.
                if (canned is not None or impossible_tts) and listener_request_commit is not None:
                    _abandon_banter_commit(state, listener_request_commit)
                    listener_request_commit = None
                banter_commit = listener_request_commit
                companionship_metadata = _companionship_metadata_for_generated_banter(
                    state,
                    companionship_claim,
                    banter_commit if canned is None and not impossible_tts else None,
                )
                release_beat_metadata = {}
                memory_extraction_metadata = {}
                if canned is None and not impossible_tts:
                    release_beat_metadata = _release_beat_metadata_from_commit(banter_commit)
                    memory_extraction_metadata = _memory_extraction_metadata_from_commit(
                        banter_commit,
                        state.last_banter_script,
                    )
                ritual_moment_id = state.last_banter_ritual_moment_id or ""
                gag_moment_id = state.ha_running_gag_moment_id or ""
                attach_moment_ids = canned is None and not impossible_tts
                if canned is not None or impossible_tts:
                    trans_track_ref = None
                    if is_operator_forced and playback_tracks and not _sw.has_script_llm(config):
                        voice_path = config.tmp_dir / f"banter_credit_{uuid4().hex[:8]}.mp3"
                        credited_path = config.tmp_dir / f"banter_credited_{uuid4().hex[:8]}.mp3"
                        attempt_owner.own_paths(voice_path, credited_path)
                        try:
                            host, text, track_ref = await _sw.write_transition(
                                state, config, next_segment="banter", playback_tracks=playback_tracks
                            )
                            if track_ref:
                                with _timed_render_stage(state, "tts"):
                                    await synthesize(
                                        text,
                                        host.voice,
                                        voice_path,
                                        engine=host.engine,
                                        edge_fallback_voice=host.edge_fallback_voice,
                                        voice_settings=host.voice_settings,
                                        elevenlabs_model=host.elevenlabs_model,
                                        delivery_profile=host.delivery_profile,
                                        host_name=host.name,
                                        state=state,
                                    )
                                with _timed_render_stage(state, "mix"):
                                    await _run_owned_thread(
                                        concat_files,
                                        [voice_path, audio_path],
                                        credited_path,
                                        200,
                                        False,
                                        strict_duration=True,
                                    )
                                if canned is None:
                                    _unlink_path_best_effort(audio_path)
                                audio_path = credited_path
                                trans_track_ref = track_ref
                                state.recent_transition_texts.append(text)
                                state.last_banter_script.insert(
                                    0, {"host": host.name, "text": text, "type": "transition"}
                                )
                        except Exception as exc:
                            logger.warning("Could not add Air Next credit to fallback banter: %s", exc)
                            _unlink_path_best_effort(credited_path)
                        finally:
                            _unlink_path_best_effort(voice_path)
                    if trans_track_ref is None:
                        predecessor_epoch = None
                home_fact = state.last_banter_home_fact if attach_moment_ids else None
                home_fact_metadata: dict[str, str | int] = home_fact.segment_metadata() if home_fact is not None else {}
                home_return_authority = state.last_banter_return_authority if attach_moment_ids else None
                home_return_metadata: dict[str, str] = (
                    {"home_return_fact_id": home_return_authority.fact_id} if home_return_authority is not None else {}
                )
                required_previous_starter_id = _canned_clip_required_previous_starter_id(canned)
                segment = Segment(
                    type=SegmentType.BANTER,
                    path=audio_path,
                    metadata={
                        "type": "banter",
                        "lines": state.last_banter_script,
                        "canned": canned is not None,
                        "title": _banter_title(
                            state.last_banter_script,
                            canned=canned is not None,
                            host_order=[h.name for h in config.hosts],
                        ),
                        # Who spoke, for the v1 contract's now_playing.host. A consumer
                        # that gets nothing here falls back to the full configured roster,
                        # which credits a host who was never in the exchange (the guest
                        # host ships on by default and was named on every break). A canned
                        # clip carries no script, so it claims nobody and the consumer's
                        # own fallback takes over.
                        "host": (
                            ""
                            if canned is not None
                            else ", ".join(_banter_hosts(state.last_banter_script, [h.name for h in config.hosts]))
                        ),
                        "chaos_subtype": chaos_subtype.value if chaos_subtype else "",
                        "chaos_degraded": state.chaos_last_degraded_reason if chaos_subtype else "",
                        # Set True only by the atomic queue-pair commit.  During
                        # rendering this remains false so status never claims a
                        # tail that a later control could invalidate.
                        "has_music_tail": False,
                        "clip_audio_class": banter_audio_class,
                        "transition_track_ref": trans_track_ref,
                        **(
                            {PACKAGED_BANTER_PREDECESSOR_STARTER_ID_KEY: required_previous_starter_id}
                            if required_previous_starter_id
                            else {}
                        ),
                        "ledger_segment_id": _banter_ledger_segment_id(
                            _banter_attempt_id,
                            canned=canned,
                            impossible_tts=impossible_tts,
                        ),
                        # Moment Receipt ids (opaque; safe to cross public payload
                        # boundaries). Generated banter only — canned fallbacks and
                        # pre-rendered impossible-moment clips never carried the
                        # directive or the gag on air. ONLY the scriptwriter's
                        # handoff slot is read (both lanes set it at directive
                        # inclusion; the stock-copy except path clears it) — never
                        # live state, which survives a stock-copy fallback and
                        # would mint a false aired receipt.
                        "ritual_moment_id": ritual_moment_id if attach_moment_ids and ritual_moment_id else None,
                        "gag_moment_id": gag_moment_id if attach_moment_ids and gag_moment_id else None,
                        **home_fact_metadata,
                        **home_return_metadata,
                        **release_beat_metadata,
                        **memory_extraction_metadata,
                        **companionship_metadata,
                    },
                    ephemeral=canned is None or trans_track_ref is not None,
                )
                if fallback_audio_path is not None and prepared_handoff is not None and rendered_handoff_tail:
                    fallback_segment = replace(
                        segment,
                        path=fallback_audio_path,
                        metadata={
                            **segment.metadata,
                            "clip_audio_class": fallback_clip_audio_class or _CLIP_AUDIO_CLASS_UNKNOWN,
                        },
                        ephemeral=True,
                    )
                # The handoff slot is single-use: consumed into this segment's
                # metadata (or intentionally not, for canned fallbacks — the
                # elected row then simply never airs and ages out honestly).
                state.last_banter_ritual_moment_id = ""
                state.last_banter_home_fact = None
                state.last_banter_return_authority = None
                state.last_banter_line_loss = None

                def _banter_callback(
                    *,
                    _listener_request_commit=listener_request_commit,
                    _used_generated_banter=(canned is None and not impossible_tts),
                    _first_home_context_moment_pending=first_home_context_moment_pending,
                    _gag_key=state.ha_running_gag_key,
                    _ritual_moment_id=ritual_moment_id,
                    _ritual_moment_attached=bool(attach_moment_ids and ritual_moment_id),
                    _gag_moment_id=gag_moment_id,
                    _gag_moment_attached=bool(attach_moment_ids and gag_moment_id),
                    _ledger=state.evening_ledger,
                    _cache_dir=config.cache_dir,
                    _vledger=state.verbal_gag_ledger,
                    _segment=segment,
                ) -> None:
                    state.after_banter()
                    if _used_generated_banter and _listener_request_commit is not None:
                        _listener_request_commit.apply(
                            state,
                            config,
                            queue_id=str(_segment.metadata.get("queue_id") or ""),
                        )
                    pending_gag = state.pending_verbal_gag
                    if (
                        _used_generated_banter
                        and _first_home_context_moment_pending
                        and state.ha_pending_directive != FIRST_HOME_CONTEXT_MOMENT_DIRECTIVE
                    ):
                        state.ha_first_home_context_moment_fired = True
                    # Spend the running-gag cooldown only when generated banter
                    # (which carried the gag) actually airs — not on canned or
                    # failed-LLM fallbacks. Honors EveningLedger.offer_gag's contract.
                    if _used_generated_banter and _ledger is not None and _gag_key:
                        _ledger.mark_spoken(_gag_key, now=time.time())
                        _ledger.save_if_dirty(_cache_dir)
                    elif _gag_moment_id and not _gag_moment_attached:
                        # The gag never rode this banter (canned clip or
                        # pre-rendered moment aired instead) — demote its
                        # receipt honestly; offer_gag can re-elect it later.
                        _mark_moment_dropped(state, _gag_moment_id, "canned_fallback", "gag-canned-fallback")
                    if _ritual_moment_id and not _ritual_moment_attached:
                        _mark_moment_dropped(
                            state,
                            _ritual_moment_id,
                            "generation_failed",
                            "ritual-canned-fallback",
                        )
                    state.ha_running_gag_key = ""
                    state.ha_running_gag_moment_id = ""
                    # Commit the banter-seeded verbal gag to the cross-domain
                    # ledger ONLY now that the banter actually queued (B-i). A
                    # discarded banter never reaches this callback, so it never
                    # plants a travelable gag whose setup the listener never heard.
                    if pending_gag and _vledger is not None:
                        _vledger.add_gag(
                            pending_gag.get("text", ""),
                            punch=pending_gag.get("punch"),
                            now=time.time(),
                        )
                    state.pending_verbal_gag = None

                success_callback = _banter_callback

            elif seg_type == SegmentType.NEWS_FLASH:
                logger.info("Producing NEWS FLASH")
                flash_path = config.tmp_dir / f"flash_{uuid4().hex[:8]}.mp3"
                render_failure_scratch.add(flash_path)
                flash_audio_class: ClipAudioClass = _CLIP_AUDIO_CLASS_SPEECH
                recorded_flash: SpokenAssetEntry | None = None

                try:
                    state.set_gen("writing", "news_flash", "Writing a news flash")
                    # Callback Director: offer at most one cross-domain verbal gag
                    # (best-effort, never raises into audio). contrasting_to is the
                    # segment domain — a host-seeded gag is eligible here.
                    state.pending_callback_landed = False
                    _cb_gag = None
                    if state.verbal_gag_ledger is not None:
                        try:
                            _cb_gag = state.verbal_gag_ledger.offer(now=time.time(), contrasting_to="news_flash")
                        except Exception:
                            _cb_gag = None
                    _gen_ok = False
                    try:
                        host, text, category = await _sw.write_news_flash(
                            state,
                            config,
                            callback_gag=(_cb_gag[1].text if _cb_gag else None),
                            playback_tracks=playback_tracks,
                            submission_guard=_home_submission_guard,
                        )
                        # The stock bulletin never refers to the preceding song.
                        if _sw.is_stock_news_flash(text):
                            predecessor_epoch = None
                            stock_news_line = text
                            attempt_owner.own_news_line(text)
                            recorded_flash = await _recorded_news_flash(text, config)
                        _gen_ok = True
                    finally:
                        state.end_gen(ok=_gen_ok)
                    flash_host = host.name
                    if recorded_flash is not None:
                        # Queue the finished recording as it is, like the packaged
                        # host breaks: the live voice chain would fade its start.
                        audio_path = _DEMO_ASSETS_DIR / recorded_flash.relative_path
                        flash_host = recorded_flash.cast[0]
                    else:
                        attempt_owner.own_path(flash_path)

                        # Keep news flashes intelligible; only traffic gets a small urgency nudge.
                        flash_rate: str | None = None
                        if category == "traffic":
                            flash_rate = "+10%"

                        with _timed_render_stage(state, "tts"):
                            flash_synth_task = asyncio.create_task(
                                synthesize(
                                    text,
                                    host.voice,
                                    flash_path,
                                    rate=flash_rate,
                                    engine=host.engine,
                                    edge_fallback_voice=host.edge_fallback_voice,
                                    voice_settings=host.voice_settings,
                                    elevenlabs_model=host.elevenlabs_model,
                                    delivery_profile=host.delivery_profile,
                                    host_name=host.name,
                                    state=state,
                                )
                            )
                            await _gather_owned_child_tasks([flash_synth_task], config.tmp_dir)

                        # Build a frame-safe handoff candidate without claiming the
                        # tail until the final queue pair commits.
                        flash_handoff = await _prepare_music_handoff(queue, config, tail_seconds=6.0)
                        attempt_owner.own_prepared(flash_handoff)
                        crossfade_out = config.tmp_dir / f"flash_transition_{uuid4().hex[:8]}.mp3"
                        attempt_owner.own_path(crossfade_out)
                        with _timed_render_stage(state, "mix"):
                            audio_path = await _try_crossfade(
                                flash_path,
                                config,
                                crossfade_out,
                                flash_handoff,
                                tail_seconds=6.0,
                                keep_voice=True,
                            )
                        if audio_path == crossfade_out and flash_handoff is not None:
                            prepared_handoff = flash_handoff
                            fallback_audio_path = flash_path
                            fallback_clip_audio_class = _CLIP_AUDIO_CLASS_SPEECH
                            attempt_owner.own_paths(audio_path, fallback_audio_path)
                            rendered_handoff_tail = True
                            flash_audio_class = _CLIP_AUDIO_CLASS_COMMERCIAL_MUSIC
                        try:
                            if fallback_audio_path is not None and prepared_handoff is not None:
                                audio_path, fallback_audio_path = await _apply_paired_talk_beds(
                                    audio_path,
                                    fallback_audio_path,
                                    config,
                                    state,
                                    primary_prefix="news",
                                    fallback_prefix="news_dry",
                                )
                                attempt_owner.own_paths(audio_path, fallback_audio_path)
                                fallback_clip_audio_class = _CLIP_AUDIO_CLASS_STATION_BED
                            else:
                                audio_path = await _apply_and_adopt_talk_bed(
                                    audio_path,
                                    config,
                                    state,
                                    prefix="news",
                                )
                                attempt_owner.own_path(audio_path)
                                if flash_audio_class != _CLIP_AUDIO_CLASS_COMMERCIAL_MUSIC:
                                    flash_audio_class = _CLIP_AUDIO_CLASS_STATION_BED
                        except Exception as exc:
                            logger.warning("Talk bed generation failed, using dry news flash: %s", exc)

                    state.last_banter_script = [{"host": flash_host, "text": text, "type": "news_flash"}]
                except TTSUnavailableError:
                    # flash_path is registered in render_failure_scratch; the outer
                    # handler sweeps it. Re-raise past the swallowing generic branch
                    # below so the outage reaches the rescue ladder.
                    raise
                except Exception as exc:
                    _unlink_render_paths(flash_path)
                    logger.warning("News flash TTS failed, skipping: %s", exc)
                    _discard_uncommitted_handoff_artifacts()
                    state.finish_render_timing("failed", reason="render_failure")
                    continue

                segment = Segment(
                    type=SegmentType.NEWS_FLASH,
                    path=audio_path,
                    metadata={
                        "type": "news_flash",
                        "category": category,
                        "host": flash_host,
                        "title": f"News flash: {category}" if category else "News flash",
                        "has_music_tail": False,
                        "clip_audio_class": flash_audio_class,
                    },
                    ephemeral=recorded_flash is None,
                )
                if fallback_audio_path is not None and prepared_handoff is not None and rendered_handoff_tail:
                    fallback_segment = replace(
                        segment,
                        path=fallback_audio_path,
                        metadata={
                            **segment.metadata,
                            "clip_audio_class": fallback_clip_audio_class or _CLIP_AUDIO_CLASS_UNKNOWN,
                        },
                        ephemeral=True,
                    )

                _bound_cat = category

                def _news_callback(_c=_bound_cat, _gag=_cb_gag, _vledger=state.verbal_gag_ledger) -> None:
                    state.after_news_flash(_c)
                    # Retire the verbal gag ONLY if the model reported it landed
                    # (queue-time != used) — a discarded segment never reaches here,
                    # and an ignored callback must not burn the gag.
                    if _gag is not None and _vledger is not None and state.pending_callback_landed:
                        _vledger.mark_spoken(_gag[0], now=time.time())

                success_callback = _news_callback

            elif seg_type == SegmentType.STATION_ID:
                logger.info("Producing STATION ID")
                sb = config.sonic_brand
                # Use full ident text, or fall back to station name
                ident_text = sb.full_ident or config.display_station_name
                voice_path = config.tmp_dir / f"stid_voice_{uuid4().hex[:8]}.mp3"
                sting_path = config.tmp_dir / f"stid_sting_{uuid4().hex[:8]}.mp3"
                audio_path = config.tmp_dir / f"stid_{uuid4().hex[:8]}.mp3"
                render_failure_scratch.update({voice_path, sting_path, audio_path})

                try:
                    # Generate voice tag + musical sting in parallel
                    # Use configured sweeper voice, or retain the selected host
                    # object so its V3 model is not lost on an ID route.
                    sweeper_voice, sweeper_engine, sweeper_fallback, sweeper_host = _resolve_sweeper_voice(config)
                    loop = asyncio.get_running_loop()

                    async def _build_station_voice(
                        _text=ident_text,
                        _voice=sweeper_voice,
                        _path=voice_path,
                        _engine=sweeper_engine,
                        _fallback=sweeper_fallback,
                        _host=sweeper_host,
                    ) -> None:
                        with _timed_render_stage(state, "tts"):
                            await synthesize(
                                _text,
                                _voice,
                                _path,
                                engine=_engine,
                                edge_fallback_voice=_fallback,
                                **_host_tts_kwargs(_host),
                                state=state,
                            )

                    imaging_lib = _make_imaging_lib(config)

                    async def _build_station_sting(
                        _loop=loop,
                        _path=sting_path,
                        _imaging_lib=imaging_lib,
                    ) -> None:
                        with _timed_render_stage(state, "mix"):
                            await _loop.run_in_executor(
                                None,
                                _imaging_lib.pick_station_id_bed,
                                _path,
                                3.0,
                            )

                    station_results = await _gather_all_settled(
                        _build_station_voice(),
                        _build_station_sting(),
                        scratch=render_failure_scratch,
                    )
                    _raise_first_settled_error(station_results)

                    # Mix voice over sting
                    with _timed_render_stage(state, "mix"):
                        mix_results = await _gather_all_settled(
                            loop.run_in_executor(None, mix_voice_with_sting, voice_path, sting_path, audio_path),
                            scratch=render_failure_scratch,
                        )
                        _raise_first_settled_error(mix_results)
                except TTSUnavailableError:
                    # audio_path is registered in render_failure_scratch; the outer
                    # handler sweeps it. Re-raise past the swallowing generic branch
                    # below so the outage reaches the rescue ladder.
                    raise
                except Exception as exc:
                    _unlink_render_paths(audio_path)
                    logger.warning("Station ID generation failed: %s", exc)
                    state.finish_render_timing("failed", reason="render_failure")
                    continue
                finally:
                    _unlink_render_paths(voice_path, sting_path)

                segment = Segment(
                    type=SegmentType.STATION_ID,
                    path=audio_path,
                    metadata={"type": "station_id", "text": ident_text, "title": "Station ID"},
                )
                success_callback = state.after_station_id

            elif seg_type == SegmentType.SWEEPER:
                logger.info("Producing SWEEPER")
                sb = config.sonic_brand

                try:
                    sweeper_text = random.choice(sb.sweepers) if sb.sweepers else config.display_station_name
                    audio_path = await _render_sweeper_audio(sweeper_text, config, state, prefix="sweeper")
                except TTSUnavailableError:
                    # Fail closed to the recovery ladder like every other required
                    # speech segment (tested in test_required_imaging_voice_failure_
                    # uses_recovery_not_local_bed). Re-raise past the swallowing
                    # generic branch below.
                    raise
                except Exception as exc:
                    logger.warning("Sweeper generation failed: %s", exc)
                    state.finish_render_timing("failed", reason="render_failure")
                    continue

                segment = Segment(
                    type=SegmentType.SWEEPER,
                    path=audio_path,
                    metadata={"type": "sweeper", "text": sweeper_text, "title": "Station sweeper"},
                )
                success_callback = state.after_sweeper

            elif seg_type == SegmentType.TIME_CHECK:
                logger.info("Producing TIME CHECK")
                # The line is frozen into audio now but heard only after the
                # segment on air and the audio queued ahead of it, so announce
                # the minute it airs, not the minute it was rendered.
                time_text = _time_check_text(
                    _projected_air_time(
                        datetime.datetime.now(),
                        _time_check_lead_seconds(queue, state, air_next=is_operator_forced, now_ts=time.time()),
                    ),
                    config.display_station_name,
                )

                voice_path = config.tmp_dir / f"time_voice_{uuid4().hex[:8]}.mp3"
                chime_path = config.tmp_dir / f"time_chime_{uuid4().hex[:8]}.mp3"
                audio_path = config.tmp_dir / f"time_{uuid4().hex[:8]}.mp3"
                render_failure_scratch.update({voice_path, chime_path, audio_path})
                try:
                    host = random.choice(_sw._regular_hosts(config))
                    loop = asyncio.get_running_loop()

                    # Voice + chime run in parallel, but retain their distinct
                    # diagnostic ownership: provider voice vs local imaging.
                    async def _build_time_voice(
                        _text=time_text,
                        _host=host,
                        _path=voice_path,
                    ) -> None:
                        with _timed_render_stage(state, "tts"):
                            await synthesize(
                                _text,
                                _host.voice,
                                _path,
                                engine=_host.engine,
                                edge_fallback_voice=_host.edge_fallback_voice,
                                voice_settings=_host.voice_settings,
                                elevenlabs_model=_host.elevenlabs_model,
                                delivery_profile=_host.delivery_profile,
                                host_name=_host.name,
                                state=state,
                            )

                    imaging_lib = _make_imaging_lib(config)

                    async def _build_time_chime(
                        _loop=loop,
                        _path=chime_path,
                        _imaging_lib=imaging_lib,
                    ) -> None:
                        with _timed_render_stage(state, "mix"):
                            await _loop.run_in_executor(None, _imaging_lib.pick_time_check_sting, _path)

                    time_results = await _gather_all_settled(
                        _build_time_voice(),
                        _build_time_chime(),
                        scratch=render_failure_scratch,
                    )
                    _raise_first_settled_error(time_results)
                    with _timed_render_stage(state, "mix"):
                        concat_results = await _gather_all_settled(
                            loop.run_in_executor(None, concat_files, [chime_path, voice_path], audio_path, 200, False),
                            scratch=render_failure_scratch,
                        )
                        _raise_first_settled_error(concat_results)
                except TTSUnavailableError:
                    # audio_path is registered in render_failure_scratch; the outer
                    # handler sweeps it. Re-raise past the swallowing generic branch
                    # below so the outage reaches the rescue ladder.
                    raise
                except Exception as exc:
                    _unlink_render_paths(audio_path)
                    logger.warning("Time check generation failed: %s", exc)
                    state.finish_render_timing("failed", reason="render_failure")
                    continue
                finally:
                    _unlink_render_paths(chime_path, voice_path)

                segment = Segment(
                    type=SegmentType.TIME_CHECK,
                    path=audio_path,
                    metadata={"type": "time_check", "time": time_text, "title": f"Time check — {time_text}"},
                )
                success_callback = state.after_time_check

            elif seg_type == SegmentType.AD and _live_ad_programme_block(config, state) is not None:
                predecessor_epoch = None
                segment = await _packaged_ad_segment(config, state)
                if segment is None:
                    state.ad_programme_available = ad_programme_available(config, state)
                    _defer_natural_ad_until_music = True
                    if is_operator_forced:
                        state.operator_force_pending = None
                    state.finish_render_timing("discarded", reason="packaged_ad_unavailable")
                    continue
                success_callback = _packaged_ad_aired_callback(state, segment)
                logger.info("Using approved packaged ad: %s", segment.metadata["title"])

            elif seg_type == SegmentType.AD:
                if not config.ads.brands:
                    logger.warning("No brands configured — skipping ad, resetting ad pacing counter")
                    state.songs_since_ad = 0
                    state.finish_render_timing("discarded", reason="no_ad_brands")
                    continue

                num_spots = max(1, config.pacing.ad_spots_per_break)
                logger.info("Producing AD BREAK: %d spot(s)", num_spots)
                common_break_parts: list[Path] = []
                break_brands: list[str] = []
                break_summaries: list[str] = []
                break_texts: list[str] = []
                break_sonic_worlds: list[str] = []
                break_history: list[dict[str, str]] = []
                loop = asyncio.get_running_loop()
                imaging_lib = _make_imaging_lib(config)
                reserved_recipe_foreground_sources = set(imaging_lib.core_break_foreground_source_ids())
                configured_sfx_dir = Path(config.ads.sfx_dir) if config.ads.sfx_dir else None
                sfx_dir = imaging_lib.ad_sfx_dir(configured_sfx_dir)
                bed_assets_dir = imaging_lib.ad_beds_dir()

                # ── Pre-compute brand selections (pure sync, no I/O) ──
                used_brands_this_break: list[str] = []
                break_formats: list[str] = []
                break_roles: list[list[str]] = []
                spot_params = []
                for spot_idx in range(num_spots):
                    selection = _select_safe_ad_spot(
                        config.ads.brands,
                        list(state.ad_history)
                        + [AdHistoryEntry(brand=b, summary="", timestamp=0) for b in used_brands_this_break],
                        state,
                        config.ads.voices,
                        _sw._regular_hosts(config),
                    )
                    if selection is None:
                        logger.warning("Skipping unavailable ad slot %d/%d", spot_idx + 1, num_spots)
                        break
                    brand, ad_format, sonic, voice_map = selection
                    used_brands_this_break.append(brand.name)
                    recipe = (
                        imaging_lib.resolve_ad_recipe(
                            sonic.recipe_id,
                            variant_key=f"{brand.name}:{spot_idx}:{len(state.ad_history)}",
                        )
                        if sonic.recipe_id
                        else None
                    )
                    if recipe is not None:
                        recipe, suppressed_cues = reserve_unique_recipe_foreground_sources(
                            recipe,
                            reserved_recipe_foreground_sources,
                        )
                        if suppressed_cues:
                            logger.info(
                                "Suppressed %d repeated foreground cue(s) from ad recipe %s in spot %d",
                                len(suppressed_cues),
                                recipe.id,
                                spot_idx + 1,
                            )
                    render_sonic = sonic
                    if sonic.recipe_id and recipe is None:
                        logger.warning(
                            "Ad recipe %s for %s is unavailable; restoring the legacy sonic path",
                            sonic.recipe_id,
                            brand.name,
                        )
                        # Recipe mode suppresses generated accents. Only the
                        # producer knows whether the configured recipe actually
                        # resolved, so turn it off before the script is written.
                        render_sonic = replace(sonic, recipe_id="")
                    logger.info(
                        "  Spot %d/%d: %s (format=%s, recipe=%s, roles=%s)",
                        spot_idx + 1,
                        num_spots,
                        brand.name,
                        ad_format,
                        recipe.id if recipe is not None else "compatibility",
                        list(voice_map.keys()),
                    )
                    spot_params.append((brand, ad_format, render_sonic, voice_map, recipe))

                if not spot_params:
                    raise _sw.AdGenerationUnavailableError("No safe ad campaigns configured")
                # A single invalid direct campaign must not kill the preceding
                # safe spots in this break. Downstream fan-out and metadata
                # reflect the actual number of slots we will air.
                num_spots = len(spot_params)

                # ── PHASE 1: Fan out intro pipeline + all LLM calls + bumpers in parallel ──
                # These are all independent: intro doesn't need scripts, scripts don't need bumpers

                ad_handoff_task = asyncio.create_task(_prepare_music_handoff(queue, config, tail_seconds=8.0))
                ad_intro_path = config.tmp_dir / f"ad_intro_{uuid4().hex[:8]}.mp3"
                ad_transition_path = config.tmp_dir / f"ad_trans_{uuid4().hex[:8]}.mp3"
                ad_promo_path = config.tmp_dir / f"promo_tag_{uuid4().hex[:8]}.mp3"
                attempt_owner.own_paths(ad_intro_path, ad_transition_path, ad_promo_path)
                render_failure_scratch.update({ad_intro_path, ad_transition_path, ad_promo_path})

                async def _build_intro(
                    _playback_tracks=playback_tracks,
                    _handoff_task=ad_handoff_task,
                    _ipath=ad_intro_path,
                    _xout=ad_transition_path,
                    _ppath=ad_promo_path,
                ):
                    """Intro: transition LLM → TTS → reserved tail + promo tag."""
                    extra_parts: list[Path] = []
                    try:
                        with _timed_render_stage(state, "script"):
                            ihost, itext, itrack_ref = await _sw.write_transition(
                                state, config, next_segment="ad", playback_tracks=_playback_tracks
                            )
                    except Exception:
                        ihost = random.choice(_sw._regular_hosts(config))
                        itext = _select_ad_wrapper_text(config, "select_ad_break_intro", "AD_BREAK_INTROS")
                        itrack_ref = None
                    with _timed_render_stage(state, "tts"):
                        await synthesize(
                            itext,
                            ihost.voice,
                            _ipath,
                            engine=ihost.engine,
                            edge_fallback_voice=ihost.edge_fallback_voice,
                            voice_settings=ihost.voice_settings,
                            elevenlabs_model=ihost.elevenlabs_model,
                            delivery_profile=ihost.delivery_profile,
                            host_name=ihost.name,
                            state=state,
                        )
                    handoff = await _handoff_task
                    with _timed_render_stage(state, "mix"):
                        tail_intro = await _try_crossfade(_ipath, config, _xout, handoff, keep_voice=True)
                    prepared = handoff if tail_intro == _xout else None
                    dry_intro = _ipath
                    # Promo compliance tag.  This is part of the spoken ad
                    # transcript and therefore follows the active host mode.
                    # Keep the transcript empty if its TTS render fails: a
                    # wrapper that was never appended to ``extra_parts`` was not
                    # actually heard and must not appear in Tier-2 provenance.
                    promo_text = ""
                    try:
                        promo_text = _select_ad_promo_tag(config)
                        promo_voice = _safe_ad_promo_voice(config.ads.voices)
                        if promo_voice is not None:
                            pvoice = promo_voice.voice
                            pengine = promo_voice.engine
                            pfallback = promo_voice.edge_fallback_voice
                            pvoice_settings = promo_voice.voice_settings
                            pmodel = "eleven_multilingual_v2"
                            pdelivery_profile = "none"
                            phost_name = promo_voice.name
                        else:
                            pvoice = ihost.voice
                            pengine = ihost.engine
                            pfallback = ihost.edge_fallback_voice
                            pvoice_settings = ihost.voice_settings
                            pmodel = ihost.elevenlabs_model
                            pdelivery_profile = ihost.delivery_profile
                            phost_name = ihost.name
                        with _timed_render_stage(state, "tts"):
                            await synthesize(
                                promo_text,
                                pvoice,
                                _ppath,
                                rate="+40%",
                                pitch="-10Hz",
                                engine=pengine,
                                edge_fallback_voice=pfallback,
                                voice_settings=pvoice_settings,
                                elevenlabs_model=pmodel,
                                delivery_profile=pdelivery_profile,
                                host_name=phost_name,
                                state=state,
                            )
                        extra_parts.append(_ppath)
                    except Exception:
                        _unlink_path_best_effort(_ppath)
                        promo_text = ""
                    return tail_intro, dry_intro, extra_parts, itext, promo_text, prepared, itrack_ref

                bumper_in_path = config.tmp_dir / f"bumper_in_{uuid4().hex[:8]}.mp3"
                mid_bumper_paths = [
                    config.tmp_dir / f"bumper_mid_{uuid4().hex[:8]}.mp3"
                    for _ in range(max(0, num_spots - 1))
                    if random.random() < 0.25
                ]
                attempt_owner.own_paths(bumper_in_path, *mid_bumper_paths)
                render_failure_scratch.update({bumper_in_path, *mid_bumper_paths})

                async def _build_bumpers(
                    _num_spots=num_spots,
                    _loop=loop,
                    _scratch=render_failure_scratch,
                    _imaging_lib=imaging_lib,
                ):
                    """Opening bumper + sparse mid-spot bumpers.

                    Mid-bumpers only play ~25% of the time to avoid harsh
                    synthetic SFX overwhelming the ad break.
                    """
                    bumper_in = config.tmp_dir / f"bumper_in_{uuid4().hex[:8]}.mp3"
                    # One neutral mid cue is enough even in the longest break.
                    # Repeating the same mid asset between several spots would
                    # recreate the foreground-source repetition this role split
                    # is designed to remove.
                    mid_bumpers = (
                        [config.tmp_dir / f"bumper_mid_{uuid4().hex[:8]}.mp3"]
                        if _num_spots > 1 and random.random() < 0.25
                        else []
                    )
                    _scratch.update({bumper_in, *mid_bumpers})
                    tasks = [
                        _loop.run_in_executor(
                            None,
                            partial(_imaging_lib.pick_ad_bumper, bumper_in, role="in"),
                        )
                    ]
                    for mb in mid_bumpers:
                        tasks.append(
                            _loop.run_in_executor(
                                None,
                                partial(_imaging_lib.pick_ad_bumper, mb, 0.8, role="mid"),
                            )
                        )
                    with _timed_render_stage(state, "mix"):
                        bumper_results = await _gather_all_settled(*tasks)
                        _raise_first_settled_error(bumper_results)
                    return bumper_in, mid_bumpers

                # Fan out: intro + LLM scripts + bumpers all in parallel
                from mammamiradio.core.provenance_ctx import (
                    CallCollector,
                    reset_collector,
                    set_collector,
                )

                _ad_attempt_id = uuid4().hex
                _ad_collector = CallCollector(attempt_id=_ad_attempt_id, ad_break_id=_ad_attempt_id)
                _ad_prov_tok = set_collector(_ad_collector)
                # Use the brand NAME, never the AdBrand object — f-stringing the
                # object leaks its repr ("AdBrand(name='Gelato Infinito', ...)")
                # into the admin In-Produzione feed (machine words on a human screen).
                _ad_brand = spot_params[0][0].name if spot_params else ""
                state.set_gen(
                    "writing",
                    "ad",
                    f"Writing the {_ad_brand} spot" if _ad_brand else "Writing an ad break",
                    track_timing=False,
                )
                # Callback Director: offer one cross-domain verbal gag for the
                # break, handed to the FIRST spot only (at most one callback per
                # break). Best-effort; never raises into audio.
                state.pending_callback_landed = False
                _cb_gag = None
                if state.verbal_gag_ledger is not None:
                    try:
                        _cb_gag = state.verbal_gag_ledger.offer(now=time.time(), contrasting_to="ad")
                    except Exception:
                        _cb_gag = None
                _cb_gag_text = _cb_gag[1].text if _cb_gag else None

                async def _write_ad_scripts(
                    _playback_tracks=playback_tracks,
                    _spot_params=tuple(spot_params),
                    _callback_gag_text=_cb_gag_text,
                ) -> list[AdScript]:
                    with _timed_render_stage(state, "script"):
                        script_results = await _gather_all_settled(
                            *(
                                _sw.write_ad(
                                    brand,
                                    vm,
                                    state,
                                    config,
                                    ad_format=af,
                                    sonic=sn,
                                    spot_index=i,
                                    callback_gag=(_callback_gag_text if i == 0 else None),
                                    playback_tracks=_playback_tracks,
                                    submission_guard=_home_submission_guard,
                                    require_generated=True,
                                )
                                for i, (brand, af, sn, vm, _recipe) in enumerate(_spot_params)
                            )
                        )
                    _raise_first_settled_error(script_results)
                    # Runtime mocks and alternate scriptwriter implementations
                    # can be structurally compatible without being the concrete
                    # dataclass.  Error filtering above is the runtime contract;
                    # the cast only restores the static type after all-settled.
                    return [cast(AdScript, result) for result in script_results]

                _gen_ok = False
                try:
                    intro_task = asyncio.create_task(_build_intro())
                    scripts_task = asyncio.create_task(_write_ad_scripts())
                    bumpers_task = asyncio.create_task(_build_bumpers())
                    try:
                        intro_result, scripts_result, bumpers_result = await _gather_owned_child_tasks(
                            [intro_task, scripts_task, bumpers_task],
                            config.tmp_dir,
                        )
                        (
                            tail_intro,
                            dry_intro,
                            intro_extra_parts,
                            intro_text,
                            promo_text,
                            prepared_handoff,
                            intro_track_ref,
                        ) = cast(
                            tuple[Path, Path, list[Path], str, str, PreparedMusicHandoff | None, str | None],
                            intro_result,
                        )
                        scripts = cast(list[AdScript], scripts_result)
                        bumper_in, mid_bumpers = cast(tuple[Path, list[Path]], bumpers_result)
                    except BaseException:
                        await _discard_prepared_handoff_task(ad_handoff_task, config.tmp_dir)
                        for owned_path in (
                            ad_intro_path,
                            ad_transition_path,
                            ad_promo_path,
                            bumper_in_path,
                            *mid_bumper_paths,
                        ):
                            _unlink_path_best_effort(owned_path)
                        raise
                    _gen_ok = True
                finally:
                    reset_collector(_ad_prov_tok)
                    state.end_gen(ok=_gen_ok)
                attempt_owner.own_prepared(prepared_handoff)
                attempt_owner.own_paths(
                    tail_intro,
                    dry_intro,
                    *intro_extra_parts,
                    bumper_in,
                    *mid_bumpers,
                )
                rendered_handoff_tail = prepared_handoff is not None

                # ── PHASE 2: Fan out all ad TTS synthesis in parallel ──
                with _timed_render_stage(state, "tts"):
                    ad_results = await _gather_all_settled(
                        *(
                            synthesize_ad(
                                script,
                                vm,
                                config.tmp_dir,
                                sfx_dir,
                                state=state,
                                cache_dir=config.cache_dir,
                                default_voice=_direct_campaign_default_voice(brand, vm),
                                bed_assets_dir=bed_assets_dir,
                                recipe=recipe,
                            )
                            for script, (brand, _, _, vm, recipe) in zip(scripts, spot_params, strict=False)
                        ),
                        scratch=render_failure_scratch,
                    )
                _raise_first_settled_error(ad_results)
                ad_paths = [cast(Path, ad_result) for ad_result in ad_results]
                assert all(isinstance(path, Path) for path in ad_paths)
                attempt_owner.own_paths(*ad_paths)

                # ── PHASE 3: Assemble break_parts in order ──
                if intro_text:
                    state.recent_transition_texts.append(intro_text)
                common_break_parts.extend(intro_extra_parts)
                common_break_parts.append(bumper_in)

                for spot_idx, (script, ad_path) in enumerate(zip(scripts, ad_paths, strict=False)):
                    brand = spot_params[spot_idx][0]
                    common_break_parts.append(ad_path)
                    break_brands.append(brand.name)
                    break_summaries.append(script.summary)
                    break_formats.append(script.format)
                    break_sonic_worlds.append(script.sonic.music_bed if script.sonic else "")
                    break_roles.append(script.roles_used or [])
                    full_text = " ".join(p.text for p in script.parts if p.type == "voice" and p.text)
                    break_texts.append(full_text)
                    break_history.append(
                        {
                            "brand": brand.name,
                            "summary": script.summary,
                            "format": script.format,
                            "sonic_signature": brand.campaign.sonic_signature if brand.campaign else "",
                            "environment": script.sonic.environment if script.sonic else "",
                            "music_bed": script.mood or (script.sonic.music_bed if script.sonic else ""),
                            "transition_motif": script.sonic.transition_motif if script.sonic else "",
                        }
                    )
                    if spot_idx < num_spots - 1 and spot_idx < len(mid_bumpers):
                        common_break_parts.append(mid_bumpers[spot_idx])

                # ── PHASE 4: Closing bumper + outro in parallel ──
                bumper_out = config.tmp_dir / f"bumper_out_{uuid4().hex[:8]}.mp3"
                outro_host = random.choice(_sw._regular_hosts(config))
                outro_path = config.tmp_dir / f"ad_outro_{uuid4().hex[:8]}.mp3"
                render_failure_scratch.update({bumper_out, outro_path})
                outro_text = _select_ad_wrapper_text(config, "select_ad_break_outro", "AD_BREAK_OUTROS")
                attempt_owner.own_paths(bumper_out, outro_path)

                async def _build_closing_bumper(
                    _loop=loop,
                    _path=bumper_out,
                    _imaging_lib=imaging_lib,
                ) -> None:
                    with _timed_render_stage(state, "mix"):
                        await _loop.run_in_executor(
                            None,
                            partial(_imaging_lib.pick_ad_bumper, _path, role="out"),
                        )

                async def _build_outro_voice(
                    _text=outro_text,
                    _host=outro_host,
                    _path=outro_path,
                ) -> None:
                    with _timed_render_stage(state, "tts"):
                        await synthesize(
                            _text,
                            _host.voice,
                            _path,
                            engine=_host.engine,
                            edge_fallback_voice=_host.edge_fallback_voice,
                            voice_settings=_host.voice_settings,
                            elevenlabs_model=_host.elevenlabs_model,
                            delivery_profile=_host.delivery_profile,
                            host_name=_host.name,
                            state=state,
                        )

                closing_bumper_task = asyncio.create_task(_build_closing_bumper())
                outro_voice_task = asyncio.create_task(_build_outro_voice())
                await _gather_owned_child_tasks(
                    [closing_bumper_task, outro_voice_task],
                    config.tmp_dir,
                )
                common_break_parts.append(bumper_out)
                common_break_parts.append(outro_path)

                # Tier-2 must describe the complete spoken break in playback
                # order.  Keep ``break_texts`` spot-only for existing dashboard
                # consumers, but include intro/promo/outro in the provenance
                # transcript and assess that final surface when the policy is
                # available.  Assessment is non-blocking telemetry.
                final_break_script = [
                    text
                    for text in (intro_text, promo_text, *break_texts, outro_text)
                    if isinstance(text, str) and text.strip()
                ]
                _emit_segment_prepared(
                    state,
                    segment_id=_ad_attempt_id,
                    role="ad_break",
                    final_script=final_break_script,
                    collector=_ad_collector,
                    language_assessment=_best_effort_language_assessment(final_break_script, config),
                )

                # ── PHASE 5: Final concat (skip loudnorm — all parts pre-normalized) ──
                tail_break_parts = [tail_intro, *common_break_parts]
                dry_break_parts = [dry_intro, *common_break_parts]
                ad_break_path = config.tmp_dir / f"adbreak_{uuid4().hex[:8]}.mp3"
                attempt_owner.own_path(ad_break_path)
                render_failure_scratch.add(ad_break_path)
                concat_tasks: list[asyncio.Task] = []
                try:
                    if prepared_handoff is not None:
                        fallback_audio_path = config.tmp_dir / f"adbreak_dry_{uuid4().hex[:8]}.mp3"
                        attempt_owner.own_path(fallback_audio_path)
                        concat_tasks = [
                            asyncio.create_task(
                                _run_owned_thread(
                                    concat_files,
                                    tail_break_parts,
                                    ad_break_path,
                                    300,
                                    False,
                                )
                            ),
                            asyncio.create_task(
                                _run_owned_thread(
                                    concat_files,
                                    dry_break_parts,
                                    fallback_audio_path,
                                    300,
                                    False,
                                )
                            ),
                        ]
                        with _timed_render_stage(state, "mix"):
                            await _gather_owned_child_tasks(concat_tasks, config.tmp_dir)
                    else:
                        with _timed_render_stage(state, "mix"):
                            await _run_owned_thread(
                                concat_files,
                                tail_break_parts,
                                ad_break_path,
                                300,
                                False,
                            )
                except BaseException:
                    raise
                finally:
                    for path in set(tail_break_parts + dry_break_parts):
                        _unlink_path_best_effort(path)

                if not os.environ.get("MAMMAMIRADIO_SKIP_QUALITY_GATE"):
                    try:
                        with _timed_render_stage(state, "quality"):
                            await loop.run_in_executor(None, validate_segment_audio, ad_break_path, SegmentType.AD)
                    except AudioToolError as exc:
                        logger.warning("Audio tool unavailable, skipping ad quality check: %s", exc)
                    except AudioQualityError as exc:
                        logger.warning("Quality gate rejected ad break (%s): %s", ad_break_path.name, exc)
                        _record_generated_waste(
                            state,
                            SegmentType.AD,
                            ad_break_path,
                            GenerationWasteReason.QUALITY_GATE_REJECT,
                            # Probe the real rendered length so ad-break waste is
                            # counted like music waste; best-effort, returns 0.0.
                            duration_sec=await loop.run_in_executor(None, _probe_segment_duration, ad_break_path),
                        )
                        ad_break_path.unlink(missing_ok=True)
                        if fallback_audio_path is not None:
                            fallback_audio_path.unlink(missing_ok=True)
                            fallback_audio_path = None
                        if prepared_handoff is not None:
                            _discard_prepared_handoff(prepared_handoff)
                            prepared_handoff = None
                        rendered_handoff_tail = False
                        raise

                # Dashboard display: show all brands in the break
                state.last_ad_script = {
                    "brands": break_brands,
                    "texts": break_texts,
                    "summaries": break_summaries,
                    "formats": break_formats,
                    "spots": num_spots,
                    "sonic_worlds": break_sonic_worlds,
                    "roles_used": break_roles,
                }
                segment = Segment(
                    type=SegmentType.AD,
                    path=ad_break_path,
                    metadata={
                        "type": "ad_break",
                        "brands": break_brands,
                        "spots": num_spots,
                        "formats": break_formats,
                        "sonic_worlds": break_sonic_worlds,
                        "roles_used": break_roles,
                        "title": _ad_title(break_brands),
                        "has_music_tail": False,
                        "transition_track_ref": intro_track_ref,
                        "ledger_segment_id": _ad_attempt_id,
                    },
                )
                if fallback_audio_path is not None and prepared_handoff is not None and rendered_handoff_tail:
                    fallback_segment = replace(segment, path=fallback_audio_path, ephemeral=True)
                _bound_brands = break_brands

                def _ad_callback(
                    _b=_bound_brands,
                    _history=tuple(break_history),
                    _gag=_cb_gag,
                    _vledger=state.verbal_gag_ledger,
                    _landed=state.pending_callback_landed,
                ) -> None:
                    state.after_ad(brands=_b)
                    for history_entry in _history:
                        state.record_ad_spot(**history_entry)
                    # Retire the verbal gag ONLY if the model reported it landed
                    # — a discarded or unheard break never reaches here.
                    if _gag is not None and _vledger is not None and _landed:
                        _vledger.mark_spoken(_gag[0], now=time.time())

                success_callback = _ad_callback

        except StarterCycleReservationPendingError:
            state.finish_render_timing("discarded", reason="starter_cycle_reserved")
            await state.wait_for_music_admission_change()
            continue
        except Exception as e:
            # Recoverable: network/ffmpeg/disk/httpx errors — use non-silent continuity audio.
            predecessor_epoch = None
            _unlink_render_scratch(render_failure_scratch)
            logger.error("Failed to produce %s segment: %s", seg_type.value, e)
            # A recovery segment must not inherit queue/playback accounting from
            # the failed music or speech attempt it replaces.
            success_callback = None
            music_admission_track = None
            if companionship_claim is not None:
                state.listener_session.abandon_companionship(companionship_claim.epoch)
                companionship_claim = None
            _abandon_banter_commit(
                state,
                banter_commit if banter_commit is not None else listener_request_commit,
            )
            _discard_uncommitted_handoff_artifacts()
            attempt_owner.discard()
            # Commit-free: banter_commit may still be None here (e.g. a sibling
            # task raised inside the transition+banter gather before the tuple
            # unpacked), so restore any begun-but-unqueued beat by ledger status.
            _release_campaign_abandon_in_flight(state)
            packaged_fallback = await _packaged_ad_segment(config, state) if seg_type is SegmentType.AD else None
            if packaged_fallback is not None:
                segment = packaged_fallback
                success_callback = _packaged_ad_aired_callback(state, segment)
                attempt_owner.begin()
                logger.info("Live ad generation failed; using approved packaged ad: %s", segment.metadata["title"])
            else:
                if isinstance(e, TTSUnavailableError):
                    _reset_due_counters_after_tts_failure(state, seg_type)
                if seg_type is SegmentType.AD:
                    _defer_natural_ad_until_music = True
                state.finish_render_timing("failed", reason="render_failure")
                state.failed_segments += 1
                # Backoff on persistent failures to avoid CPU-burning tight loop
                consecutive = state.failed_segments
                if consecutive > 1:
                    post_failure_backoff = min(30.0, 2.0 ** min(consecutive, 5))
                    logger.warning(
                        "Consecutive failures: %d, backing off %.0fs before retry",
                        consecutive,
                        post_failure_backoff,
                    )
                if (
                    natural_announcement
                    and isinstance(e, TTSUnavailableError)
                    and await _queued_programme_ready(queue, state, config)
                ):
                    logger.info("Omitting unavailable %s; continuing queued programme", seg_type.value)
                    await _sleep_post_failure_backoff(post_failure_backoff)
                    continue
                if isinstance(e, _UnverifiedMusicCacheError):
                    segment = await _producer_error_recovery_segment(state, config, excluded_paths=(e.path,))
                else:
                    segment = await _producer_error_recovery_segment(state, config)
                if segment is None:
                    state.take_runtime_provider_observations(generation_provider_token)
                    await asyncio.sleep(0.5)
                    await _sleep_post_failure_backoff(post_failure_backoff)
                    continue
                attempt_owner.begin()
                # Do NOT advance state counters — failed segment doesn't count
        except BaseException:
            # Cancellation is not recoverable audio work, but all-settled
            # fan-outs have finished their executor-backed siblings by here.
            # Remove their outputs before preserving cancellation semantics.
            _unlink_render_scratch(render_failure_scratch)
            _abandon_banter_commit(
                state,
                banter_commit if banter_commit is not None else listener_request_commit,
            )
            state.take_runtime_provider_observations(generation_provider_token)
            raise
        finally:
            state.reset_runtime_provider_observation_scope(provider_observation_scope)
            if segment is None:
                state.take_runtime_provider_observations(generation_provider_token)

        if segment:
            if (
                generation_home_context is not None
                and segment.type in _HOME_CONTEXT_RENDER_TYPES
                and not segment.metadata.get("error")
                and not segment.metadata.get("rescue")
            ):
                segment.metadata["home_context_generation"] = generation_home_context
            _attach_runtime_provider_observations(segment, state, generation_provider_token)
            attempt_owner.own_segment(segment)
            if natural_announcement and segment.metadata.get("error_recovery"):
                if not segment.metadata.get("canned") or segment.duration_sec <= 0:
                    segment.duration_sec = await asyncio.to_thread(_probe_segment_duration, segment.path, rescue=True)
            elif not _is_direct_attributed_music(segment) and not _is_packaged_ad_segment(segment):
                # Boundary stings belong to playback so the live dial also
                # applies to audio already waiting in the queue.
                segment.duration_sec = await asyncio.to_thread(_probe_segment_duration, segment.path)
            elif segment.duration_sec <= 0:
                raise RuntimeError("direct attributed music is missing a validated duration")
            # A source switch is checked unconditionally: gating it behind a
            # playlist_revision bump let a switch that somehow did not bump the
            # broad counter slip through entirely.
            stale_reason: str | None = None
            if generation_source_revision != state.source_revision:
                logger.info("Discarding stale %s segment after playlist source switch", seg_type.value)
                stale_reason = GenerationWasteReason.STALE_SOURCE
            elif (listener_request_stale := _listener_request_plan_stale_reason(state, banter_commit)) is not None:
                logger.info("Discarding stale %s segment after listener request outcome changed", seg_type.value)
                stale_reason = listener_request_stale
            elif generation_revision != state.playlist_revision and _music_segment_left_rotation(state, segment):
                # playlist_revision is only a cheap pre-filter here. Ten of the
                # thirteen sites that bump it are benign (add / shuffle / move /
                # enrich), and binning a finished render for those cost minutes
                # of Pi CPU and opened the very gap the rescue ladder then had
                # to cover.
                logger.info(
                    "Discarding %s segment: %s left the rotation during the render",
                    seg_type.value,
                    (segment.metadata or {}).get("title") or "the song",
                )
                stale_reason = GenerationWasteReason.STALE_PLAYLIST
            elif not _packaged_ad_mode_is_current(config, segment):
                logger.info("Discarding packaged ad after spoken mode changed")
                stale_reason = GenerationWasteReason.EGRESS_STALE
            if stale_reason is not None:
                state.record_discard(segment, reason=stale_reason)
                _drop_segment_moment_receipts(state, segment, str(stale_reason), "stale-discard")
                _abandon_banter_commit(state, banter_commit)
                _unlink_if_tmp_render(segment, config.tmp_dir)
                _discard_uncommitted_handoff_artifacts()
                state.finish_render_timing("discarded", reason=stale_reason)
                if is_operator_forced:
                    state.operator_force_pending = None  # render abandoned — let the operator retry
                await _sleep_post_failure_backoff(post_failure_backoff)
                continue
            if generation_chaos_epoch != state.chaos_cutover_epoch:
                logger.info("Discarding stale %s segment after chaos cutover", seg_type.value)
                state.record_discard(segment, reason=GenerationWasteReason.STALE_CHAOS)
                _drop_segment_moment_receipts(state, segment, GenerationWasteReason.STALE_CHAOS, "chaos-discard")
                _abandon_banter_commit(state, banter_commit)
                _unlink_if_tmp_render(segment, config.tmp_dir)
                _discard_uncommitted_handoff_artifacts()
                state.finish_render_timing("discarded", reason=GenerationWasteReason.STALE_CHAOS)
                if is_operator_forced:
                    state.operator_force_pending = None  # render abandoned — let the operator retry
                await _sleep_post_failure_backoff(post_failure_backoff)
                continue
            if generation_continuity_epoch != state.continuity_epoch:
                logger.info(
                    "Discarding stale %s segment after continuity epoch changed captured_epoch=%d current_epoch=%d",
                    seg_type.value,
                    generation_continuity_epoch,
                    state.continuity_epoch,
                )
                state.record_discard(segment, reason=GenerationWasteReason.STALE_CONTINUITY)
                _drop_segment_moment_receipts(
                    state, segment, GenerationWasteReason.STALE_CONTINUITY, "continuity-discard"
                )
                _abandon_banter_commit(state, banter_commit)
                _unlink_if_tmp_render(segment, config.tmp_dir)
                _discard_uncommitted_handoff_artifacts()
                state.finish_render_timing("discarded", reason=GenerationWasteReason.STALE_CONTINUITY)
                if is_operator_forced:
                    state.operator_force_pending = None
                await _sleep_post_failure_backoff(post_failure_backoff)
                continue
            if not _home_fact_policy_is_current(segment):
                logger.info("Discarding stale %s after Home Context policy change", segment.type.value)
                state.record_discard(segment, reason=GenerationWasteReason.OPERATOR_PURGE)
                _drop_segment_moment_receipts(state, segment, GenerationWasteReason.OPERATOR_PURGE, "home-fact-policy")
                _abandon_banter_commit(state, banter_commit)
                _unlink_if_tmp_render(segment, config.tmp_dir)
                _discard_uncommitted_handoff_artifacts()
                state.finish_render_timing("discarded", reason=GenerationWasteReason.OPERATOR_PURGE)
                if is_operator_forced:
                    state.operator_force_pending = None
                await _sleep_post_failure_backoff(post_failure_backoff)
                continue

            def _enqueue_stale_reason(
                captured_segment: Segment = segment,
                captured_revision: int = generation_revision,
                captured_source_revision: int = generation_source_revision,
                captured_chaos_epoch: int = generation_chaos_epoch,
                captured_continuity_epoch: int = generation_continuity_epoch,
                captured_banter_commit: object = banter_commit,
            ) -> str | None:
                if state.session_stopped:
                    return GenerationWasteReason.SESSION_STOPPED
                if captured_source_revision != state.source_revision:
                    return GenerationWasteReason.STALE_SOURCE
                # Must stay identical to the render epilogue's predicate above —
                # a benign pool edit is not a reason to drop finished audio at
                # admission either. `test_epilogue_and_admission_stale_predicates_agree`
                # pins the two together.
                if captured_revision != state.playlist_revision and _music_segment_left_rotation(
                    state, captured_segment
                ):
                    return GenerationWasteReason.STALE_PLAYLIST
                if captured_chaos_epoch != state.chaos_cutover_epoch:
                    return GenerationWasteReason.STALE_CHAOS
                if captured_continuity_epoch != state.continuity_epoch:
                    return GenerationWasteReason.STALE_CONTINUITY
                if listener_request_stale := _listener_request_plan_stale_reason(state, captured_banter_commit):
                    return listener_request_stale
                if not _home_context_generation_is_current(state, config, captured_segment):
                    return GenerationWasteReason.OPERATOR_PURGE
                if not _packaged_ad_mode_is_current(config, captured_segment):
                    return GenerationWasteReason.EGRESS_STALE
                return _companionship_admission_stale_reason(state, captured_segment)

            # Stable per-segment id: the shared queue publication helper stamps
            # this on both the audio and its Scaletta row before admission.
            if urgent_interrupt_cycle:
                # Preserve the safety warning at the front even if a newer
                # operator force finishes rendering before playback reaches it.
                segment.metadata[URGENT_INTERRUPT_PRIORITY_KEY] = True
            shadow_entry = _queue_shadow_entry(segment)
            listener_handoff_music = bool(
                segment.type is SegmentType.MUSIC and segment.metadata.get(LISTENER_REQUEST_HANDOFF_TOKEN_KEY)
            )
            # Reserve the ambient home fact (if any) BEFORE admission. A rejected
            # reservation means the topic is already queued ahead or resting on
            # cooldown, so airing this segment would double the same cue on-air —
            # drop it here instead of after it is already in the queue. This reads
            # only segment metadata, so it is a safe no-op on non-home segments.
            _seg_metadata = segment.metadata if isinstance(segment.metadata, dict) else {}
            _home_fact_id = str(_seg_metadata.get("home_fact_id") or "")
            _home_fact_director = state.home_context_director
            _home_fact_queue_id = str(_seg_metadata.get("queue_id") or "")
            if (
                _home_fact_id
                and _home_fact_director is not None
                and not _home_fact_director.reserve_by_id(_home_fact_queue_id, _home_fact_id)
            ):
                logger.info("Discarding banter: home fact reservation rejected (topic already queued or resting)")
                state.record_discard(segment, reason=GenerationWasteReason.OPERATOR_PURGE)
                _drop_segment_moment_receipts(
                    state, segment, GenerationWasteReason.OPERATOR_PURGE, "home-fact-reserve-rejected"
                )
                _abandon_banter_commit(state, banter_commit)
                _unlink_if_tmp_render(segment, config.tmp_dir)
                _discard_uncommitted_handoff_artifacts()
                await _sleep_post_failure_backoff(post_failure_backoff)
                continue

            _music_track_for_admission = music_admission_track
            _companionship_admission = segment.metadata.get("listener_session_cue") == "companionship"
            _listener_handoff_admission = bool(segment.metadata.get(LISTENER_REQUEST_HANDOFF_TOKEN_KEY))
            _ad_air_callback = success_callback if segment.type is SegmentType.AD else None
            _news_line_admission = stock_news_line if segment.type is SegmentType.NEWS_FLASH else ""
            _segment_admission_callback: Callable[[Segment], None] | None = None
            if (
                _music_track_for_admission is not None
                or _companionship_admission
                or _listener_handoff_admission
                or _ad_air_callback is not None
                or _news_line_admission
            ):

                def _admit_queued_segment(
                    queued_segment: Segment,
                    *,
                    _track: Track | None = _music_track_for_admission,
                    _companionship: bool = _companionship_admission,
                    _listener_handoff: bool = _listener_handoff_admission,
                    _ad_commit: Callable[[], None] | None = _ad_air_callback,
                    _news_line: str = _news_line_admission,
                ) -> None:
                    if _track is not None:
                        _reserve_music_segment(state, _track, queued_segment)
                    # The dedication claims its promise only once this exact
                    # segment is admitted. A raise here retracts the segment,
                    # and the release callback rolls the music reservation back.
                    if _listener_handoff:
                        state.admit_listener_request_handoff(queued_segment)
                    if _companionship:
                        _mark_companionship_segment_queued(state, queued_segment)
                    if _news_line:
                        _use_news_line_when_heard(queued_segment, _news_line)
                    if _ad_commit is not None:
                        metadata = queued_segment.metadata
                        reservation_id = str(metadata.get("queue_id") or "")
                        identity = str(metadata.get("packaged_ad_id") or "")
                        if not state.reserve_ad_break(reservation_id, identity):
                            raise RuntimeError("ad break reservation rejected")
                        prior_release = queued_segment.release_callback

                        def _release_ad_reservation(
                            _reservation_id: str = reservation_id,
                            _prior_release: Callable[[], None] | None = prior_release,
                        ) -> None:
                            state.release_ad_break(_reservation_id)
                            if _prior_release is not None:
                                _prior_release()

                        def _commit_ad_on_air(
                            _reservation_id: str = reservation_id,
                            _callback: Callable[[], None] = _ad_commit,
                        ) -> None:
                            if state.commit_ad_break(_reservation_id) is not None:
                                _callback()
                                # Music queued behind this ad already advanced pacing.
                                state.songs_since_ad = sum(
                                    item.type is SegmentType.MUSIC
                                    and not item.released
                                    and "error" not in item.metadata
                                    and (
                                        not item.metadata.get("rescue")
                                        or item.metadata.get("music_reservation_id")
                                        in state.music_admission_reservations
                                    )
                                    for item in list(getattr(queue, "_queue", ()))
                                )

                        queued_segment.release_callback = _release_ad_reservation
                        queued_segment.audible_callback = _commit_ad_on_air

                _segment_admission_callback = _admit_queued_segment

            # Priority-next: both operator Air Next and an urgent retry must
            # cross the buffered lookahead at the next boundary. The urgent
            # path preserves a newer operator guard/directive for its turn.
            # Request-promised music is excluded: it stays behind its spoken
            # dedication and crosses the handoff admission callback instead.
            front_insert_admission = (is_operator_forced or urgent_interrupt_cycle) and not listener_handoff_music

            handoff_committed = False
            if prepared_handoff is not None and fallback_segment is not None and not front_insert_admission:
                committed_segment = await _enqueue_handoff_with_egress(
                    queue,
                    state,
                    config,
                    segment,
                    prepared=prepared_handoff,
                    shadow_entry=shadow_entry,
                    stale_check=_enqueue_stale_reason,
                    ownership_transfer=attempt_owner.transfer,
                )
                if committed_segment is not None:
                    # The queue reservation owns the head/successor before any
                    # best-effort fallback cleanup or bookkeeping can fail.
                    attempt_owner.transfer()
                    if fallback_segment.ephemeral and not _is_packaged_asset(fallback_segment.path):
                        _unlink_path_best_effort(fallback_segment.path)
                    segment = committed_segment
                    fallback_segment = None
                    prepared_handoff = None
                    handoff_committed = True
                    prev_seg_type = _adjacency_type_for(segment)
                    # Pair admission has the same no-await bookkeeping boundary.
                    if _segment_admission_callback is not None:
                        _segment_admission_callback(segment)
                else:
                    # The song remained whole; queue the pre-rendered dry path
                    # for playback rather than emitting a stale tail.
                    segment = fallback_segment
                    fallback_segment = None
                    prepared_handoff = None
                    rendered_handoff_tail = False
                    attempt_owner.own_segment(segment)
                    segment.duration_sec = await asyncio.to_thread(_probe_segment_duration, segment.path)
                    shadow_entry = _queue_shadow_entry(segment)

            if not handoff_committed and prepared_handoff is not None and fallback_segment is None:
                # Defensive fail-closed path: never enqueue a crossfaded render
                # without the dry alternative needed if the pair has gone stale.
                _discard_prepared_handoff(prepared_handoff)
                _unlink_if_tmp_render(segment, config.tmp_dir)
                state.record_discard(segment, reason=GenerationWasteReason.STALE_PLAYED_TRACK_REF)
                state.finish_render_timing("discarded", reason=GenerationWasteReason.STALE_PLAYED_TRACK_REF)
                await _sleep_post_failure_backoff(post_failure_backoff)
                continue

            if handoff_committed:
                pass
            elif front_insert_admission:
                # Air-next: front-insert past the buffered lookahead so the operator
                # hears their pick at the next boundary, never minutes later.
                if prepared_handoff is not None:
                    # Air-next intentionally changes order, so it can never own
                    # real-song tail audio.  Prefer the pre-rendered dry path.
                    _discard_prepared_handoff(prepared_handoff)
                    if fallback_segment is not None:
                        _unlink_if_tmp_render(segment, config.tmp_dir)
                        segment = fallback_segment
                        fallback_segment = None
                        attempt_owner.own_segment(segment)
                        segment.duration_sec = await asyncio.to_thread(_probe_segment_duration, segment.path)
                        shadow_entry = _queue_shadow_entry(segment)
                    prepared_handoff = None
                    rendered_handoff_tail = False

                if predecessor_epoch is not None:
                    segment.metadata[AIR_NEXT_PREDECESSOR_EPOCH_KEY] = predecessor_epoch
                    segment.air_next_force_revision = consumed_force_clear_revision
                    if isinstance(banter_commit, _sw.BanterCommit):
                        segment.restore_air_next_directive = banter_commit.restore_air_next_directive

                def _front_insert_stale_check(_segment: Segment = segment) -> str | None:
                    if reason := _enqueue_stale_reason():
                        return reason
                    if not _home_fact_policy_is_current(_segment):
                        return GenerationWasteReason.OPERATOR_PURGE
                    if _air_next_has_preceding_speech(queue, state):
                        predecessor_is_current = not _segment.metadata.get(AIR_NEXT_PREDECESSOR_EPOCH_KEY)
                    else:
                        predecessor_is_current = state.air_next_predecessor_is_current(_segment)
                    if not predecessor_is_current:
                        return GenerationWasteReason.STALE_PLAYED_TRACK_REF
                    return None

                if not await _enqueue_with_egress(
                    queue,
                    state,
                    config,
                    segment,
                    front_insert=True,
                    settle_operator_force_on_front_insert=is_operator_forced,
                    shadow_entry=shadow_entry,
                    stale_check=_front_insert_stale_check,
                    ownership_transfer=attempt_owner.transfer,
                    admission_callback=_segment_admission_callback,
                ):
                    if _home_fact_id and _home_fact_director is not None:
                        _home_fact_director.release(_home_fact_queue_id, fact_id=_home_fact_id or None)
                    _abandon_banter_commit(state, banter_commit)
                    reason = _enqueue_rejection_reason(state, segment, _front_insert_stale_check)
                    if is_operator_forced and state.operator_force_pending is seg_type:
                        if reason == GenerationWasteReason.STALE_PLAYED_TRACK_REF:
                            state.retry_stale_air_next(segment, admitted=False)
                        # A background download can claim the vacant force slot
                        # while this render is in flight. Let its pinned music take
                        # the slot; the producer then re-arms the pending Air Next.
                        if state.force_next is not seg_type and not (
                            state.force_next is SegmentType.MUSIC and state.pinned_track is not None
                        ):
                            state.operator_force_pending = None
                    _drop_segment_moment_receipts(state, segment, "generation_failed", "front-insert-failed")
                    state.finish_render_timing("discarded", reason=reason or GenerationWasteReason.AIR_NEXT_OVERFLOW)
                    await _sleep_post_failure_backoff(post_failure_backoff)
                    continue
                # Queue-tail adjacency lives in _remember_enqueued; this head-order value drives stings.
                prev_seg_type = _adjacency_type_for(segment)
            else:
                if not await _queue_segment(
                    segment,
                    shadow_entry=shadow_entry,
                    stale_check=_enqueue_stale_reason,
                    admission_callback=_segment_admission_callback,
                ):
                    if _home_fact_id and _home_fact_director is not None:
                        _home_fact_director.release(_home_fact_queue_id, fact_id=_home_fact_id or None)
                    _drop_segment_moment_receipts(state, segment, "generation_failed", "enqueue-failed")
                    _abandon_banter_commit(state, banter_commit)
                    if is_operator_forced:
                        state.operator_force_pending = None
                    state.finish_render_timing(
                        "discarded",
                        reason=_enqueue_rejection_reason(state, segment, _enqueue_stale_reason)
                        or GenerationWasteReason.EGRESS_STALE,
                    )
                    await _sleep_post_failure_backoff(post_failure_backoff)
                    continue
                if is_operator_forced:
                    # A MUSIC Air Next may coincide with the request-owned pin.
                    # That exact recording fulfills the operator's music action,
                    # but it must queue behind its dedication and cross the
                    # handoff admission callback above rather than front-insert
                    # anonymously. Settle the one-at-a-time operator guard only
                    # after that atomic admission succeeds.
                    state.operator_force_pending = None
            # Queue admission now owns the selected segment (and, for a music
            # handoff, its committed head/successor reservation). No later
            # cancellation in bookkeeping or backoff may delete those files.
            attempt_owner.transfer()
            if chaos_subtype is not None and state.chaos_pending == chaos_subtype:
                state.chaos_pending = None
            if urgent_interrupt_cycle:
                # An interrupt banter that fell back to stock copy queued WITHOUT
                # its receipt id (the scriptwriter's except path cleared the
                # handoff) — and the directive is consumed right here, so there
                # is no retry. Demote the elected row honestly instead of leaving
                # it "waiting for its break" until retention ages it out.
                if (
                    state.ha_pending_directive_moment_id
                    and not segment.metadata.get("ritual_moment_id")
                    and state.moment_store is not None
                ):
                    _mark_moment_dropped(
                        state,
                        state.ha_pending_directive_moment_id,
                        "generation_failed",
                        "interrupt-stock-copy",
                    )
                state.ha_pending_directive = ""
                state.ha_pending_directive_moment_id = ""
                state.ha_pending_directive_source = ""
                # Whether the chaos slot or its safety-belt retry produced this
                # banter, settle the same urgent lifecycle only after admission.
                urgent_force_revision = state.urgent_interrupt_force_next_revision
                if urgent_force_revision is not None:
                    state.clear_force_next(
                        expected_revision=urgent_force_revision,
                        expected_type=SegmentType.BANTER,
                    )
                state.urgent_interrupt_force_next_revision = None
            _segments_produced += 1
            # Queue appended → up_next changed → integration consumers polling
            # ``changed_at`` need to see this even without a segment transition.
            state.last_state_change_at = time.time()
            if "error" not in segment.metadata and not segment.metadata.get("rescue"):
                if segment.type is SegmentType.MUSIC:
                    _defer_natural_ad_until_music = False
                if success_callback and segment.type is not SegmentType.AD:
                    success_callback()
                if (
                    segment.type == SegmentType.BANTER
                    and not segment.metadata.get("canned")
                    and banter_commit is not None
                ):
                    await _consume_queued_banter_milestone(state, banter_commit)
                state.failed_segments = 0  # Reset backoff on success
                _drain_guard_queued = False  # Real segment landed — allow drain guard to fire again if needed
                # #144/#146: Launch background normalization of the predicted next music track.
                # By the time the current track finishes playing (~3-4 min), the next norm
                # is already cached — avoids the 75-second Pi stall when the queue drains.
                # Let a running prefetch finish instead of cancel-and-replace:
                # cancelling can't stop its in-flight executor ffmpeg, which keeps
                # holding the background admission slot — a replacement would only
                # park another shared executor thread behind it. The next music
                # segment retries with a fresh candidate.
                if (
                    segment.type == SegmentType.MUSIC
                    and state.force_next is None
                    and state.playlist
                    and (_prefetch_task is None or _prefetch_task.done())
                ):
                    _prefetch_task = asyncio.create_task(
                        _prefetch_next(state, config, _prefetch_failed_keys),
                        name="prefetch-norm",
                    )
            logger.info(
                "Queued %s in %.1fs (queue size: %d)",
                segment.type.value,
                time.monotonic() - _t_render,
                queue.qsize(),
            )
            state.finish_render_timing("produced")
            await _sleep_post_failure_backoff(post_failure_backoff)
