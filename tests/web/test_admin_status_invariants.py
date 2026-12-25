"""Admin status-chip migration invariants."""

from __future__ import annotations

import re
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
ADMIN_HTML = REPO_ROOT / "mammamiradio" / "web" / "templates" / "admin.html"
BASE_CSS = REPO_ROOT / "mammamiradio" / "web" / "static" / "base.css"
_ADMIN_HTML_TEXT = ADMIN_HTML.read_text(encoding="utf-8")
CANONICAL_STATUS_STATES = {"ready", "working", "degraded", "blocked", "idle"}


def _read_admin_html() -> str:
    return _ADMIN_HTML_TEXT


def _function_block(html: str, name: str) -> str:
    start = html.find(f"function {name}")
    assert start != -1, f"could not locate {name}() in admin.html"
    next_function = re.search(r"\n(?:async\s+)?function\s+", html[start + 1 :])
    next_function_start = start + 1 + next_function.start() if next_function is not None else len(html)
    return html[start:next_function_start]


def _class_tokens(html: str) -> set[str]:
    tokens: set[str] = set()
    for match in re.finditer(r"""class=(["'])(.*?)\1""", html, re.DOTALL):
        tokens.update(match.group(2).split())
    return tokens


def _css_selectors(html: str) -> set[str]:
    return set(re.findall(r"(?<![-\w])\.([a-zA-Z][-\w]*)(?![-\w])", html))


def _literal_status_states(html: str) -> list[str]:
    states: list[str] = []
    for helper in ("statusChip", "statusInline"):
        states.extend(re.findall(rf"{helper}\('([^']+)'", html))
    states.extend(re.findall(r"statusRow\('[^']+'\s*,\s*'([^']+)'", html))
    return states


def test_legacy_status_pill_classes_are_gone_from_admin_html() -> None:
    html = _read_admin_html()

    assert not re.search(r"(?<![-\w])\.chip(?![-\w])", html), (
        "admin.html must not keep a standalone .chip CSS selector; use .status-chip."
    )
    assert "chip" not in _class_tokens(html), (
        "admin.html must not emit class token 'chip'; btn-chip/pl-chips remain separate patterns."
    )
    for legacy in ("now-type-pill", "seg-pill", "lr-pill"):
        assert legacy not in _class_tokens(html), f"admin.html must not emit legacy {legacy} class tokens."
        assert legacy not in _css_selectors(html), f"admin.html must not keep legacy .{legacy} CSS selectors."

    assert "btn-chip" in html
    assert "pl-chips" in html
    assert "sourceChip(" in html


def test_status_helpers_emit_canonical_classes_and_aria_labels() -> None:
    html = _read_admin_html()

    assert "const STATUS_STATES=['ready','working','degraded','blocked','idle']" in html
    assert "function statusState(state)" in html
    assert "function statusChip(state,label,title='')" in html
    assert "_statusSpan('status-chip',state,label,title)" in html
    assert "function statusInline(state,label,title='')" in html
    assert "_statusSpan('status-inline',state,label,title)" in html
    assert 'aria-label="${esc(label)}: status ${esc(safeState)}"' in html
    assert 'aria-label="status: ${esc(state)}"' not in html


def test_status_helper_call_sites_use_canonical_literal_states() -> None:
    states = _literal_status_states(_read_admin_html())
    unknown = sorted(set(states) - CANONICAL_STATUS_STATES)

    assert states, "expected status helper call sites in admin.html"
    assert not unknown, f"Unknown status helper states in admin.html: {unknown}"


def test_media_and_setup_statuses_have_one_css_owned_glyph() -> None:
    html = _read_admin_html()
    media = _function_block(html, "mediaSourceStatusChip")
    jamendo = _function_block(html, "jamendoStatusChip")
    strip = _function_block(html, "renderGuidedSetupStrip")
    mapping = _function_block(html, "setupStripVisualState")

    assert "chip.textContent=word" in media and ".shape" not in media
    assert "return mediaSourceStatusChip(presentation.state,presentation.chipWord)" in jamendo
    assert "item.shape" not in strip and "aria-label=" not in strip
    assert "setup-strip-chip status-inline ${state}" in strip
    for expected in ("ready')return'ready", "checking')return'working", "not_configured')return'idle"):
        assert expected in mapping
    assert "state==='blocked'||state==='rejected')return'blocked'" in mapping
    assert "return'degraded'" in mapping


def test_record_hunt_card_has_phase_copy_and_wrapping_guard() -> None:
    html = _read_admin_html()
    block = _function_block(html, "updateHeadingBanner")
    card = re.search(r"\.record-hunt\s*\{([^}]*)\}", html, re.DOTALL)
    status = re.search(r"\.record-hunt-status-copy\s*\{([^}]*)\}", html, re.DOTALL)

    assert card is not None
    assert "background: var(--surface-strong)" in card.group(1)
    assert status is not None
    assert "min-width: 0" in status.group(1)
    assert "overflow-wrap: break-word" in status.group(1)
    assert 'class="record-hunt-status-copy" id="courseBanner"' in html
    assert 'class="record-hunt-truth" id="recordHuntTruth"' in html
    assert 'class="record-hunt-stage" id="recordHuntStage" aria-hidden="true"' in html
    assert "Auto rotation is ready for a new direction." in html
    assert "Record Hunt:" in block
    assert "Hunting for" in block
    assert "Steering toward" in block
    assert "Hunt pick" in block
    assert "played through. Back on auto." in block
    assert "Course:" not in block


def test_record_hunt_pulse_is_scoped_without_overriding_global_status_pulse() -> None:
    """Record Hunt must not redefine the animation used by global status chips."""
    html = _read_admin_html()
    base_css = BASE_CSS.read_text(encoding="utf-8")

    assert ".record-hunt-status-shape.working { animation: record-hunt-pulse" in html
    assert "@keyframes record-hunt-pulse" in html
    assert "@keyframes status-pulse" not in html
    assert "@keyframes status-pulse" in base_css
    assert "0%, 100% { opacity: 0.4; }" in base_css


def test_record_hunt_reset_is_active_only_and_survives_status_renders() -> None:
    html = _read_admin_html()
    desk = _function_block(html, "renderRecordHuntDesk")

    assert 'id="clearHeadingBtn" onclick="clearHeading(this)" hidden>Back to auto</button>' in html
    assert "const reset=document.getElementById('clearHeadingBtn');" in desk
    assert "if(reset)reset.hidden=!active;" in desk
    assert "banner.innerHTML" not in desk
    assert ".record-hunt-reset[hidden] { display: none; }" in html


def test_record_hunt_matches_are_visible_in_rotation_rows() -> None:
    html = _read_admin_html()
    block = _function_block(html, "updatePl")

    assert "const activeHeadingId=_st?.heading?.active?_st.heading.id:''" in block
    assert "t.heading_id" in block
    assert "record-hunt-match" in block
    assert "Hunt pick" in block
    assert "Favored for the current Record Hunt" in block
    assert ".pl-row.record-hunt-match" in html
    assert ".pl-row.record-hunt-match .pl-a { opacity: 1; }" in html


def test_record_hunt_busywork_rotates_fake_back_room_status() -> None:
    html = _read_admin_html()

    for line in (
        "shopping for records...",
        "undusting the LPs...",
        "buying a new CD-RW writer...",
        "checking the bargain bin...",
        "reading suspicious liner notes...",
        "arguing with the jukebox...",
        "rewinding a mixtape nobody asked for...",
        "pricing imports with a tiny sticker gun...",
        "borrowing a crate from the night host...",
        "testing whether the B-side still has magic...",
    ):
        assert line in html
    assert "setInterval(()=>{" in html
    assert "},1800)" in html
    assert "prefers-reduced-motion: reduce" in html


def test_record_hunt_pending_guard_blocks_stale_auto_rotation_poll() -> None:
    block = _function_block(_read_admin_html(), "updateHeadingBanner")

    assert "}else if(_recordHuntOptimistic.active){" in block
    assert "Hunting for <b>${esc(_recordHuntOptimistic.label||'that vibe')}</b>" in block
    assert "renderRecordHuntDesk(false,'Auto rotation is ready for a new direction.')" in block
    assert block.index("_recordHuntOptimistic.active") < block.index("Auto rotation is ready for a new direction.")


def test_failed_direction_clears_pending_record_hunt_before_refresh() -> None:
    block = _function_block(_read_admin_html(), "setDirectionText")

    assert (
        "if(!r.ok){\n"
        "      clearRecordHuntOptimistic();\n"
        "      toast(r.message||wayOut('shape that set'));\n"
        "      await refreshFast();\n"
        "      return;\n"
        "    }"
    ) in block


def test_direction_timeout_clears_stale_pending_record_hunt_before_refresh() -> None:
    block = _function_block(_read_admin_html(), "setDirectionText")

    assert (
        "if(e&&e.name==='AbortError'){\n"
        "      clearRecordHuntOptimistic();\n"
        "      toast('Still hunting records - check the banner in a moment.');\n"
        "      try{await refreshFast();}catch(_){}\n"
        "    }"
    ) in block


def test_pipeline_status_uses_canonical_status_chips() -> None:
    html = _read_admin_html()
    block = _function_block(html, "updatePipelineStatus")
    hosts = _function_block(html, "pipelineHostStatus")

    assert 'class="chip ${state}"' not in block
    for expected in (
        "statusChip('working','Checking…')",
        "statusChip('idle','HA: off')",
    ):
        assert expected in block
    assert "const hosts=pipelineHostStatus(c)" in block
    assert "statusChip(hosts.state,hosts.label,hosts.detail)" in block
    assert "statusChip(stream.state,'Stream Engine · '+stream.label,stream.detail)" in block
    assert "statusChip('ready','Stream')" not in block
    for expected in (
        "state:'ready',",
        "label:'Demo Radio · ready'",
        "label:'AI hosts · ready'",
        "state:'degraded'",
        "label:'AI hosts · backup active'",
        "state:'working'",
        "label:'Checking AI hosts'",
        "state:'blocked'",
        "label:'AI key needs attention'",
    ):
        assert expected in hosts
    assert "statuses.length&&statuses.every(status=>status==='rejected')" in hosts
    # A known-degraded, non-rejected Anthropic must win outright before any pending-probe
    # check — otherwise an UNRELATED provider's own still-resolving probe (e.g. OpenAI
    # sitting at 'unverified' because it hasn't been checked yet) masks a fact we already
    # know. This is why the degraded-and-not-rejected check runs FIRST, ahead of both the
    # pending-probe check and the rejected check below it.
    assert "anthropicConfigured&&c.anthropic_degraded&&anthropicStatus!=='rejected'" in hosts
    # A provider's own probe still pending wins ("checking") only when that provider
    # ISN'T the one already known to be degraded (circuit breaker tripped) — an
    # inconclusive probe never overwrites the prior status (see provider_verdict.py),
    # so anthropic can sit at its default 'unverified' indefinitely while backup
    # content is actually airing. That known fact must not be masked by a status
    # that never really resolves.
    assert "anthropicStatus==='unverified'&&!c.anthropic_degraded" in hosts
    assert "openaiStatus==='unverified'" in hosts
    assert hosts.index("anthropicConfigured&&c.anthropic_degraded&&anthropicStatus!=='rejected'") < hosts.index(
        "anthropicPendingUnresolved||openaiPendingUnresolved"
    )
    assert hosts.index("anthropicPendingUnresolved||openaiPendingUnresolved") < hosts.index(
        "statuses.length&&statuses.every(status=>status==='rejected')"
    )
    assert "usableOpenAi||usableAnthropic" in hosts
    assert "openaiStatus==='valid'&&!c.openai_degraded" in hosts
    assert "c.provider_probe_in_flight&&(anthropicPendingUnresolved||openaiPendingUnresolved)" in hosts
    assert "label:'AI connection needs a check'" in hosts
    assert 'id="pipelineAiCheck"' in html
    assert 'onclick="checkAiConnection(this)"' in html


def test_admin_declares_dark_controls_and_readable_host_prose() -> None:
    html = _read_admin_html()

    assert re.search(r"html\s*\{[^}]*color-scheme:\s*dark", html, re.DOTALL)
    host_style = re.search(r"\.host-style\s*\{([^}]*)\}", html)
    assert host_style is not None
    declarations = host_style.group(1)
    assert "font-size: 14px" in declarations
    assert "line-height: 1.5" in declarations
    assert "max-width: 72ch" in declarations


def test_pipeline_stream_status_is_driven_by_fast_runtime_truth() -> None:
    html = _read_admin_html()
    block = _function_block(html, "stationRuntimeVerdict")
    pipeline = _function_block(html, "pipelineStreamStatus")
    refresh = _function_block(html, "refreshFast")

    assert "const runtime=st?.runtime_status||{}" in block
    assert "const fastGoldenPath=st?.golden_path" in block
    assert "const goldenPath=fastGoldenPath||caps?.golden_path||{}" in block
    assert "st?.session_stopped===true" in block
    assert "runtime.recovering===true" in block
    assert "runtime.health_state==='blocked'" in block
    assert "runtime.station_on_air===true" in block
    assert "goldenPath.blocking===true" in block
    assert "activeListenerCount(st)>0" in block
    assert "guidedStream.status==='ready'||fastGoldenPath?.blocking===false" in block
    for state in ("'idle'", "'blocked'", "'degraded'", "'ready'", "'working'"):
        assert state in block
    assert "return stationRuntimeVerdict(st,caps)" in pipeline
    assert "updatePipelineStatus(_caps,_st)" in refresh


def test_runtime_status_surfaces_share_one_pause_first_verdict() -> None:
    html = _read_admin_html()
    verdict = _function_block(html, "stationRuntimeVerdict")
    pipeline = _function_block(html, "pipelineStreamStatus")
    runtime = _function_block(html, "updateRuntimeStatus")

    assert "st?.session_stopped===true" in verdict
    assert "runtime.recovering===true" in verdict
    assert "runtime.health_state==='blocked'" in verdict
    assert verdict.index("st?.session_stopped===true") < verdict.index("runtime.health_state==='blocked'")
    # `blocked` outranks `recovering`. force_recovery_active clears only when a
    # listener accepts audio, so a rebuild that never succeeds holds the flag
    # forever — ranking it first rendered indefinite dead air, and even a dead
    # runtime task, as a benign "Starting". A deliberate pause still wins over
    # both, because a paused station is not a failure.
    assert verdict.index("runtime.health_state==='blocked'") < verdict.index("runtime.recovering===true")
    assert "stationRuntimeVerdict(st,caps)" in pipeline
    assert "stationRuntimeVerdict(st,_caps)" in runtime
    assert "guidedStream.status==='stopped'" not in pipeline


def test_metadata_only_admin_mutations_distinguish_pause_from_epoch_race() -> None:
    html = _read_admin_html()
    helper = _function_block(html, "metadataOnlyMutationCopy")

    assert "response?.metadata_only!==true" in helper
    assert "response?.resume_required===true" in helper
    assert "saved. Nothing new will air until you press Start." in helper
    assert "saved without interrupting the current audio." in helper
    for name in ("enrichPlaylistSource", "setHeading", "setDirectionText"):
        block = _function_block(html, name)
        assert "metadataOnlyMutationCopy(" in block
        assert block.index("metadataOnlyMutationCopy(") < block.rindex("await refreshFast()")


def test_resume_offers_force_start_only_after_confirmed_assetless_refusal() -> None:
    html = _read_admin_html()
    block = _function_block(html, "doResume")

    normal_request = "apiResponse('POST','/api/resume')"
    force_request = "apiResponse('POST','/api/resume?force=true')"
    force_gate = "response.status===503&&payload?.force_available===true"
    assert normal_request in block
    assert force_gate in block
    assert "window.confirm(FORCE_RESUME_CONFIRM_COPY)" in block
    assert force_request in block
    assert block.index(normal_request) < block.index(force_gate)
    assert block.index(force_gate) < block.index("window.confirm(FORCE_RESUME_CONFIRM_COPY)")
    assert block.index("window.confirm(FORCE_RESUME_CONFIRM_COPY)") < block.index(force_request)
    assert block.count(force_request) == 1
    assert (
        'const FORCE_RESUME_CONFIRM_COPY="No audio is ready to play. Force-start with a host break anyway? '
        'The station may be quiet briefly while the studio rebuilds.";'
    ) in html
    assert "Station remains paused." in block
    assert "Station is recovering. A host break is being prepared." in block


def test_setup_keys_banner_distinguishes_voice_from_ai_host_credentials() -> None:
    html = _read_admin_html()
    block = _function_block(html, "renderFirstListenConnection")
    setup = _function_block(html, "renderSetup")
    writing = _function_block(html, "firstListenConnectionEvidence")
    voices = _function_block(html, "firstListenVoiceEvidence")

    # One receipt owns both status and the edit form; setup polling must not
    # overwrite its evidence with a second configured-means-connected banner.
    assert "Provider keys configured" not in html
    assert "stage==='voices'?firstListenVoiceEvidence():firstListenConnectionEvidence()" in block
    for element_id in ("setupKeysLabel", "setupKeysDetail", "setupKeysConfigured", "setupKeysForm"):
        assert f"getElementById('{element_id}')" in block
        assert f"getElementById('{element_id}')" not in setup
    assert "getElementById('setupKeysDetail').textContent=evidence.detail" in block
    assert "getElementById('setupKeysConfigured').dataset.state=evidence.state" in block
    assert "getElementById('setupKeysConfigured').style.display=evidence.state==='idle'?'none':'block'" in block
    assert "const hasDraft=firstListenKeyValues().some(Boolean)" in block
    assert "const showForm=voices||evidence.state!=='ready'||_keysEditMode||hasDraft" in block
    assert "getElementById('setupKeysForm').style.display=showForm?'block':'none'" in block
    # The glyphs are load-bearing, not decoration: red-green colorblind
    # operators must read this banner, so every state pairs its colour with a shape.
    assert "({ready:'✓ ',working:'○ ',blocked:'✗ ',degraded:'△ '}[evidence.state]||'')+evidence.label" in block

    assert "[['ANTHROPIC_API_KEY','anthropic_key_status'],['OPENAI_API_KEY','openai_key_status']]" in writing
    assert "caps[field]||'unverified'" in writing
    assert "keys.has('OPENAI_API_KEY')&&caps.openai_key_status==='valid'&&!caps.openai_degraded" in writing
    assert "keys.has('ANTHROPIC_API_KEY')&&caps.anthropic_key_status==='valid'&&!caps.anthropic_degraded" in writing
    assert "if(workingOpenai||workingAnthropic)return{state:'ready',label:'Writing connected'" in writing
    assert "if(_firstListenUi.connectionCheckFailed)return{state:'degraded'" in writing
    assert "if(statuses.every(status=>status==='rejected'))return{state:'blocked'" in writing
    assert "if(caps.provider_probe_in_flight)return{state:'working',label:'Checking connection'" in writing
    assert "return{state:'degraded',label:'Key saved · not confirmed yet'" in writing
    assert "if(_firstListenUi.keySaving)return{state:'working'" in writing
    assert "if(_firstListenUi.keySaveUnconfirmed)return{state:'degraded'" in writing

    for provider in (
        "['ELEVENLABS_API_KEY','elevenlabs']",
        "['OPENAI_API_KEY','openai_speech']",
        "['AZURE_SPEECH_KEY','azure_speech']",
    ):
        assert provider in voices
    # An OpenAI key is a writing key first; it voices nothing without a pinned
    # speech model, which the provider health snapshot reports as `configured`.
    assert "name!=='openai_speech'||_caps?.provider_health?.openai_speech?.configured===true" in voices
    assert "keys.has('AZURE_SPEECH_KEY')!==keys.has('AZURE_SPEECH_REGION')" in voices
    assert "state:'degraded',label:'Azure setup is incomplete'" in voices
    assert "_caps?.provider_health?.[name]||{}" in voices
    assert "h.key_status==='rejected'||h.disabled||h.cooldown||h.quota_exhausted||Number(h.failed_voices)>0" in voices
    assert "if(failed)return{state:'degraded'" in voices
    assert "return{state:'working',label:'Voice settings saved'" in voices
    assert "state:'ready'" not in voices


def test_runtime_status_header_uses_shared_runtime_verdict() -> None:
    block = _function_block(_read_admin_html(), "updateRuntimeStatus")

    assert "const verdict=stationRuntimeVerdict(st,_caps)" in block
    assert "const stationOnAir=rs.station_on_air===true" in block
    assert "const headerState=verdict.state" in block
    assert "const headerLabel=verdict.label" in block
    assert "const headerDetail=verdict.detail" in block
    assert "header.className='status-dot '+headerState" in block
    assert "header.setAttribute('aria-label',headerDetail)" in block
    assert "header.innerHTML='<span class=\"dot\"></span>'+esc(headerLabel)" in block
    assert "statusRow('Current health',headerState,headerLabel,headerDetail)" in block
    assert "const state=rs.health_state||'ready'" not in block


def test_runtime_status_card_renders_queue_rescue_from_bridge_health() -> None:
    """#547: the Runtime Status card adds a Queue rescue row driven by
    rs.bridge_health, flipping to the colorblind-safe 'degraded' state when the
    station is running on rescue."""
    block = _function_block(_read_admin_html(), "updateRuntimeStatus")

    assert "const bh=rs.bridge_health" in block
    assert "statusRow('Queue rescue'" in block
    # Warning state must be the canonical (yellow) 'degraded', never green.
    assert "const rescueState=bh.unhealthy?'degraded':'ready'" in block
    assert "Running on rescue" in block
    # Row is wired into the rendered card array.
    assert "rescueRow," in block


def test_runtime_status_card_renders_cached_rotation_from_rotation_status() -> None:
    """The admin card exposes the cached-music rest window, not just raw JSON."""
    block = _function_block(_read_admin_html(), "updateRuntimeStatus")

    assert "const rr=rs.rescue_rotation" in block
    assert "statusRow('Cached rotation'" in block
    assert "No cached music rescue has reached a listener this session" in block
    assert "Rotating" in block
    assert "rotationRow," in block


def test_runtime_status_card_projects_capacity_exempt_continuity() -> None:
    """The safety slot is visible to admins without joining the real queue shadow."""
    block = _function_block(_read_admin_html(), "updateRuntimeStatus")

    assert "const continuity=rs.continuity_slot" in block
    assert "statusRow('Protected continuity'" in block
    assert "No out-of-band safety audio reserved" in block
    assert "continuityRow," in block


def test_runtime_status_card_renders_generated_waste_from_generation_waste() -> None:
    """#397: the Runtime Status card adds a Generated waste row driven by
    rs.generation_waste, flipping to the colorblind-safe 'degraded' state when
    recent discards exceed the threshold."""
    block = _function_block(_read_admin_html(), "updateRuntimeStatus")

    assert "const gw=rs.generation_waste" in block
    assert "statusRow('Generated waste'" in block
    assert "const wasteState=gw.degraded?'degraded':'ready'" in block
    assert "listener_request_reserved:'held for its dedication'" in block
    assert "playback_file_error:'audio unavailable before air'" in block
    assert "wasteRow," in block


def test_runtime_provider_row_handles_recovery_mode() -> None:
    html = _read_admin_html()
    block = _function_block(html, "runtimeProviderRow")
    runtime = _function_block(html, "updateRuntimeStatus")

    assert "const latest=item?.latest_observation||null" in block
    assert "const operational=latest||item" in block
    assert "operational?.recovery_mode==='circuit_breaker'||operational?.recovery_mode==='action_required'" in block
    assert "state='degraded'" in block
    assert "label='Backup active'" in block
    assert "operational?.recovery_mode==='transient'" in block
    assert "state='working'" in block
    assert "label='Auto-recovering'" in block
    assert "const observationLabel=stationOnAir?'Current on air':'Last heard'" in block
    assert "const currentReason=item?.current_reason||''" in block
    assert "'Latest studio observation: '" in block
    assert "const guidanceLine=operational?.action_guidance||''" in block
    assert "action_guidance||item?.switch_reason" not in block
    assert "const retrySeconds=Math.max(0,Number(operational?.retry_in_seconds)||0)" in block
    assert "retrySeconds<60?retrySeconds+' sec':Math.ceil(retrySeconds/60)+' min'" in block
    assert "const switchLine=item?.last_switch_timestamp" in block
    assert "'Last switch: '+fmtRuntimeTs(item.last_switch_timestamp)" in block
    assert "item?.switch_reason||''" in block
    assert "currentReason" in block
    assert "latestLine" in block
    assert "guidanceLine" in block
    assert "retryLine" in block
    for title in ("Audio source", "Script provider", "TTS provider"):
        assert f"runtimeProviderRow('{title}',providers." in runtime
    assert runtime.count(",stationOnAir)") == 2
    assert "providers.tts_provider,stationOnAir,rs.presentation_reason==='keyless_edge')" in runtime
    assert "label='Free voices · Edge'" in block


def test_stop_and_resume_require_http_and_json_success_then_refresh() -> None:
    html = _read_admin_html()
    response_helper = _function_block(html, "apiResponse")

    assert "const response=await fetch(_base+p,options)" in response_helper
    assert "payload=await response.json()" in response_helper
    assert "return {response,payload}" in response_helper

    for name, endpoint, success_copy, failure_constant in (
        ("doStop", "/api/stop", "Station paused", "STOP_FAILURE_COPY"),
        ("doResume", "/api/resume", "Station resumed", "RESUME_FAILURE_COPY"),
    ):
        block = _function_block(html, name)
        assert f"apiResponse('POST','{endpoint}')" in block
        assert "response.ok&&payload?.ok===true" in block
        assert f"toast('{success_copy}')" in block
        # A refusal shows the station's own reason; the generic line is only the
        # fallback, and the transport-error catch has nothing better to offer.
        assert f"toast(transportFailureCopy(payload,{failure_constant}))" in block
        assert block.count(f"toast({failure_constant})") == 1
        assert "}finally{" in block
        assert "await refreshFast()" in block
        assert "updateStopState(" not in block

    assert "Give the studio a few seconds, then press Stop again." in html
    assert "Give the studio a few seconds, then press Start again." in html


def test_failover_line_names_providers_in_words() -> None:
    """The failover line is operator copy, not a dump of provider keys.

    It used to render "audio_source: charts → norm_cache"; raw snake_case keys
    are machine words and belong in logs.
    """

    html = _read_admin_html()
    assert "lastFailover.provider_class_label||'Provider'" in html
    assert "lastFailover.from_provider_label||'—'" in html
    assert "lastFailover.to_provider_label||'—'" in html
    assert "lastFailover.provider_class||" not in html
    assert "lastFailover.from_provider||" not in html
    assert "lastFailover.to_provider||" not in html


def test_transport_failures_prefer_the_stations_own_reason() -> None:
    """The backend names the exact way out; the admin must not overwrite it."""

    html = _read_admin_html()
    helper = _function_block(html, "transportFailureCopy")

    assert "typeof payload?.error==='string'" in helper
    assert "payload.error.trim()" in helper
    assert "return reported||fallback" in helper


def test_failed_fast_refresh_marks_last_snapshot_stale_and_success_clears_it() -> None:
    html = _read_admin_html()
    stale = _function_block(html, "markFastStatusStale")
    fresh = _function_block(html, "markFastStatusFresh")
    refresh = _function_block(html, "refreshFast")

    assert 'id="statusFreshness" role="status" aria-live="polite" aria-atomic="true" hidden' in html
    assert 'id="statusFreshnessText"' in html
    assert "let _lastFastStatusSuccessAt=null" in html
    assert "String(part).padStart(2,'0')" in html
    assert "?formatFastStatusSuccessAt(_lastFastStatusSuccessAt)" in stale
    # Names the problem AND the next step ("still trying" = wait, don't go hunting),
    # and never prints a placeholder where a timestamp belongs.
    assert "'Status may be out of date — still trying. Last updated '+lastUpdated" in stale
    assert "'Status may be out of date — still trying.'" in stale
    assert "'unknown'" not in stale
    assert "freshness.hidden=false" in stale
    assert "_lastFastStatusSuccessAt=Date.now()" in fresh
    assert "freshness.hidden=true" in fresh
    assert "markFastStatusStale()" in refresh
    assert "_st=nextStatus;\n  markFastStatusFresh();" in refresh

    failure_start = refresh.index("}catch(e){", refresh.index("nextStatus=await"))
    failure_end = refresh.index("\n  }\n\n  if(generation!==_fastPollGeneration)return;", failure_start)
    failure_block = refresh[failure_start:failure_end]
    assert "_st=" not in failure_block, "a failed poll must retain the last authoritative snapshot"


def test_fast_poll_cadence_remains_three_seconds() -> None:
    html = _read_admin_html()

    assert "const FAST_POLL_INTERVAL_MS=3000" in html
    assert "setInterval(refreshFast,FAST_POLL_INTERVAL_MS)" in html


def test_segment_labels_use_canonical_status_surfaces() -> None:
    html = _read_admin_html()

    assert "function segmentInline(type)" in html
    assert "function segmentClass(type)" in html
    assert 'class="segment-inline segment-${sKey}"' in html  # sKey = segmentClass(typeKey), not esc()-wrapped
    assert 'aria-label="segment: ${esc(sText)}"' in html
    assert ".segment-inline { color: var(--muted); }" in html
    assert ".a-now-compact .segment-inline {" in html
    assert (
        "text-transform: uppercase"
        in html[html.index(".a-now-compact .segment-inline {") : html.index(".a-now-compact .title")]
    )
    assert "statusInline('idle',segmentBadge(typeKey)" not in html
    assert "segmentInline(typeKey)" in _function_block(html, "renderProgramme")
    # Archivio rendering split out of updateLog into _renderArchivio (T6).
    assert "segmentInline(typeKey)" in _function_block(html, "_renderArchivio")


def test_now_type_status_does_not_mark_stopped_or_skipping_ready() -> None:
    html = _read_admin_html()
    block = _function_block(html, "nowTypeStatus")
    update_now = _function_block(html, "updateNow")

    assert "typeKey==='stopped'" in block
    assert "cls:'status-chip idle'" in block
    assert "typeKey==='skipping'" in block
    assert "cls:'status-chip working'" in block
    assert "segment-stopped" not in block
    assert "segment-skipping" not in block
    # playing segments use segment-inline, not status-chip
    assert "segment-inline segment-" in block
    assert "nowTypeStatus(typeKey)" in update_now
    assert "ty.className=typeStatus.cls" in update_now
    assert "ty.setAttribute('aria-label',typeStatus.ariaLabel)" in update_now
    # label must not include the segment glyph (no double-glyph with ::before)
    assert "segmentBadge(typeKey)" in block  # badge text is the word only; the icon comes from CSS
    assert "segmentBadge" not in update_now.replace("nowTypeStatus", "")


def test_engine_room_capability_lines_use_status_helpers() -> None:
    block = _function_block(_read_admin_html(), "updateEngineRoom")

    assert "anthropicLine=statusInline('degraded','suspended'+retry" in block
    assert "Temporarily unavailable; OpenAI fallback" in block
    assert "Auth failed; OpenAI fallback" not in block
    assert "anthropicLine=statusInline('ready','connected')" in block
    assert "anthropicLine=statusInline('idle','not configured')" in block
    # Auth-rejected key reads as a persistent not-working state (red ✗ blocked chip),
    # for both Anthropic and OpenAI — distinct from the transient amber "suspended".
    assert "anthropicLine=statusInline('blocked','key not working'" in block
    assert "openaiLine=statusInline('blocked','key not working'" in block
    assert "openaiLine=statusInline('ready','connected')" in block
    assert "openaiLine=statusInline('degraded','temporarily unavailable'+retry" in block
    assert "OpenAI: '+openaiLine" in block
    assert "'Voices: '+voicesLine" in block
    assert "statusInline('idle','Edge only')" in block
    assert "['openai_speech','OpenAI']" in block
    assert "p.quota_exhausted" in block
    assert "statusInline('blocked','quota exhausted'" in block
    assert "p.cooldown" in block
    assert "statusInline('degraded','retrying'" in block
    assert "p.failed_voices>0" in block
    assert "voiceCount" in block
    assert "statusInline('idle','configured'" in block
    assert "p.last_error" not in block
    assert "Temporary provider trouble; will retry automatically" in block
    assert "First Listen → Review AI setup → " in block
    assert "Check the configured provider voice, model, and region settings" in block
    assert 'data-tab="setup">First Listen' in _read_admin_html()
    assert (
        'id="setupKeysEditBtn" data-stopped-exempt onclick="openFirstListenKeyEditor(this)">Change key</button>'
        in _read_admin_html()
    )
    assert "<summary>Other voice setups</summary>" in _read_admin_html()
    assert "restart the add-on" not in block
    assert "Home Assistant: '+statusInline(c.ha?'ready':'idle'" in block
    assert "'Voices: '+voicesLine" in block
    assert "homePublishPresentation(pub)" in block
    assert "Publishing: '+statusInline(publish.state,publish.label)" in block
    assert "esc(publish.detail)" in block
    assert "esc(publish.nextStep)" in block
    assert "const pub=st.runtime_health&&st.runtime_health.ha_publish" in block
    assert "if(pub||hd)" in block
    assert "haCard.style.display='none'" in block


def test_engine_room_publishing_states_are_plain_and_escaped() -> None:
    html = _read_admin_html()
    presentation = _function_block(html, "homePublishPresentation")
    engine = _function_block(html, "updateEngineRoom")

    assert "if(status==='disabled')return{state:'idle',label:'off'" in presentation
    assert "if(status==='unconfigured')return{state:'idle',label:'not configured'" in presentation
    assert "if(status==='idle')return{state:'idle',label:'not tested yet'" in presentation
    assert (
        "if(status==='ok'){\n"
        "    if(pub.last_failure_at)return{state:'ready',label:'recovered',detail:message,nextStep};\n"
        "    return{state:'ready',label:'working',detail:message,nextStep};\n"
        "  }"
    ) in presentation
    assert "if(reason==='auth_denied')return{state:'blocked',label:'token rejected'" in presentation
    assert "if(status==='degraded')return{state:'degraded',label:'retrying'" in presentation
    assert "esc(publish.detail)" in engine
    assert "esc(publish.nextStep)" in engine
    assert "st.runtime_health&&st.runtime_health.ha_publish" in engine
    assert "statusInline('idle','Edge only')" in engine


def test_engine_room_ha_observability_escapes_home_assistant_values() -> None:
    block = _function_block(_read_admin_html(), "updateEngineRoom")

    assert "Array.isArray(hd.scored_entities)" in block
    assert "esc(e.label||e.entity_id||'Entity')" in block
    assert "hd.denylist_hits&&Object.keys(hd.denylist_hits).length" in block
    assert "esc(k)+': <strong>'" in block


def test_engine_room_ha_refresh_states_are_truthful_and_human() -> None:
    html = _read_admin_html()
    presentation = _function_block(html, "homeSnapshotPresentation")
    refresh_result = _function_block(html, "homeRefreshResultLine")
    engine = _function_block(html, "updateEngineRoom")

    assert "function formatHomeSnapshotAge" in html
    assert "function formatHomeSnapshotTimestamp" in html
    for state in ("'fresh'", "'stale'", "'working'", "'degraded'", "'idle'"):
        assert state in presentation
    for phrase in ("current", "catching up", "waiting for its first update"):
        assert phrase in presentation
    assert "background_timeout:'took too long to finish'" in refresh_result
    assert "stale:'arrived too late to use'" in refresh_result
    assert "continued after the audio deadline" in refresh_result
    assert "if(r.adoption_pending)" in _function_block(html, "homeSnapshotPresentation")
    assert "update ready" in _function_block(html, "homeSnapshotPresentation")
    assert presentation.index("if(r.adoption_pending)") < presentation.index("if(r.freshness==='stale')")
    assert presentation.index("if(r.freshness==='stale')") < presentation.index("if(r.in_flight)")
    assert "The old snapshot is withheld; hosts are waiting for its replacement." in presentation
    assert "Hosts are using a snapshot from '+age+'." in presentation
    assert "const refresh=hd.refresh||{}" in engine
    assert "homeSnapshotPresentation(refresh)" in engine
    assert "formatHomeSnapshotTimestamp(refresh.last_success_at)" in engine
    assert "formatHomeSnapshotAge(refresh.age_seconds)" in engine
    assert "homeRefreshResultLine(refresh)" in engine
    assert "statusInline(snapshot.state,snapshot.label)" in engine


def test_system_health_rows_use_canonical_status_helpers() -> None:
    html = _read_admin_html()
    status_row = _function_block(html, "statusRow")
    update_systems = _function_block(html, "updateSystems")

    assert 'class="status-chip ${state}"' not in status_row
    assert "statusChip(state,label)" in status_row
    assert "const hosts=pipelineHostStatus(c)" in update_systems
    assert "const aiState=hosts.state" in update_systems
    assert "c.script_llm===false&&c.anthropic_key===false&&c.openai===false" in update_systems
    assert "recorded?'Recorded hosts':hosts.label" in update_systems
    assert "api_calls" not in update_systems
    assert "musicState='ready'" in update_systems
    assert "musicState='working'" in update_systems
    assert "musicState='blocked'" in update_systems
    assert "const gp=st?.golden_path||caps?.golden_path||{}" in update_systems
    assert "const gp=caps?.golden_path||st?.golden_path||{}" not in update_systems
    assert "const needsMusicSource=gp.stage==='needs_music_source'" in update_systems
    assert "const hasMusicSource=!needsMusicSource&&!!(st?.current_source||st?.playlist_source)" in update_systems
    assert "if(needsMusicSource||!hasMusicSource)" in update_systems
    assert "musicLabel='Needs source'" in update_systems
    assert "Add a source from Rotazione to build the rundown." in update_systems
    assert "else if(st?.session_stopped===true)" in update_systems
    assert "else if(st?.upcoming_mode==='building')" in update_systems
    assert update_systems.index("st?.session_stopped===true") < update_systems.index("st?.upcoming_mode==='building'")
    assert "statusRow('AI writing',aiState,aiLabel,aiDetail)" in update_systems
    assert "statusRow('Music sources',musicState,musicLabel,musicDetail)" in update_systems


def test_listener_request_statuses_map_to_canonical_states() -> None:
    block = _function_block(_read_admin_html(), "updateListenerRequests")

    for expected in (
        "statusInline('ready',r.song_track||'ready')",  # no ▶ prefix — ::before adds ✓
        "statusInline('blocked',listenerSongErrorLabel(r.song_error_reason))",
        "statusInline('working','searching…')",
        "statusInline('working','Waiting for hosts')",
        "Prepared — airtime unconfirmed",
        "r.status==='source_changed'",
        "Music changed — submit again",
        "Dismissed — resubmit if still wanted",
        "listenerSongErrorBadge(r.song_error_reason)",
    ):
        assert expected in block
    html = _read_admin_html()
    for actionable_label in (
        "needs exact title + artist",
        "too long — choose one song",
        "not playable — choose another",
        "blocked — unban or choose another",
        "song requests are off — enable them",
        "catalogue unavailable — retry later",
        "no catalogue answer — retry",
        "music changed — submit again",
        "could not prepare track — retry or add it",
        "preparation stopped — retry",
    ):
        assert actionable_label in html
    for implementation_label in (
        "song lookup unavailable",
        "lookup failed",
        "lookup timed out",
        "download failed",
        "download cancelled",
    ):
        assert implementation_label not in html
    # ensure double-glyph pattern is gone
    assert "'▶ '" not in block


def test_all_segment_types_have_css_rules() -> None:
    """Every SegmentType enum value must have a .segment-inline.segment-* CSS rule."""
    from mammamiradio.core.models import SegmentType

    html = _read_admin_html()
    missing = []
    for seg in SegmentType:
        css_class = seg.value.replace("-", "_").lower()
        rule = f".segment-inline.segment-{css_class}"
        if rule not in html:
            missing.append(rule)
    assert not missing, f"Missing CSS rules in admin.html: {missing}"


def test_production_feed_surfaces_operator_trigger() -> None:
    """The trigger row reads the operator-attributed field (set only by
    /api/trigger), so internal forces — the 60s-silence rescue, stop/skip/resume —
    never false-light "Triggered" during an incident. Pins the full guard so a
    reorder/inversion breaks the test (no JS runtime in this repo).
    """
    block = _function_block(_read_admin_html(), "renderProduction")

    assert "const fp=st&&st.operator_force_pending;" in block
    # Must NOT key off the un-attributed force_next mirror, or rescue/internal
    # forces would falsely render as operator triggers.
    assert "st.force_pending" not in block
    # Full conditional pinned: dedup guard against double-rendering while the
    # trigger hands off to the live "building" row.
    assert "if(fp&&!(p.current&&segmentTypeKey(p.current.kind)===segmentTypeKey(fp))){" in block
    assert "Triggered — building next" in block
    # Reuses the canonical (colorblind-safe) status pill, not a bespoke color.
    assert "statusInline('working','',segmentText(segmentTypeKey(fp)))" in block


def test_production_unavailable_uses_approved_update_delayed_copy() -> None:
    """The status fallback must use the approved 'update delayed' copy, keep the old
    producer-jargon copy gone, announce politely on entry only, and wire a retry
    control to the existing refreshFast() path that survives a paused station."""
    html = _read_admin_html()
    block = _function_block(html, "renderProductionUnavailable")

    # Exact approved strings (verbatim).
    assert "In produzione · update delayed" in block
    assert "statusInline('working','Status update delayed','Status update delayed')" in block
    assert "Can't update this panel right now. We'll keep trying automatically." in block
    assert ">Try again now</button>" in block

    # Old producer-jargon copy is gone from the whole template.
    assert "In produzione · reconnecting" not in html
    assert "The producer desk will retry automatically." not in html
    assert "Producer desk reconnecting" not in html
    assert "Reconnecting" not in block

    # A persistent polite atomic region exists before the outage; populating it on
    # entry is reliable across screen readers and avoids repeated poll announcements.
    live_region = (
        'id="productionStatusAnnouncement" class="sr-only" role="status" aria-live="polite" aria-atomic="true"'
    )
    assert live_region in html
    assert "const alreadyUnavailable=_productionUnavailable" in block
    assert "let _productionRetryInFlight=false" in html
    assert "if(!alreadyUnavailable){" in block
    assert "const announcement=document.getElementById('productionStatusAnnouncement')" in block
    announcement_copy = (
        "announcement.textContent=\"Status update delayed. Can't update this panel "
        "right now. We'll keep trying automatically.\""
    )
    assert announcement_copy in block

    # Retry control reuses the existing poll path with a visible pending/busy state.
    assert 'onclick="retryProductionNow(this)"' in block
    retry = _function_block(html, "retryProductionNow")
    assert "await refreshFast()" in retry
    assert "if(_productionRetryInFlight)return" in retry
    assert "_productionRetryInFlight=true" in retry
    assert "_productionRetryInFlight=false" in retry
    busy = _function_block(html, "_setProductionRetryBusy")
    assert "btn.disabled=busy" in busy
    assert "'Trying…'" in busy

    # A successfully rendered poll clears the latch so a later outage re-announces.
    refresh_fast = _function_block(html, "refreshFast")
    assert refresh_fast.index("renderProduction(_st);") < refresh_fast.index("_productionUnavailable=false")
    assert "_productionUnavailable=false" in refresh_fast
    assert "productionAnnouncement.textContent=''" in refresh_fast

    # The retry button is NOT a producer-action control, so it stays available while
    # the station is paused (updateStopState only inerts the producer-action set).
    update_stop = _function_block(html, "updateStopState")
    assert "prod-retry" not in update_stop
    assert "productionRetryBtn" not in update_stop


def test_unrenderable_production_status_replaces_stale_rows_with_fallback() -> None:
    """A malformed production block must never leave an older live-work row visible."""
    refresh_fast = _function_block(_read_admin_html(), "refreshFast")
    production_guard = refresh_fast[
        refresh_fast.index("try{\n      renderProduction(_st);") : refresh_fast.index("if (_st.station)")
    ]

    assert "console.error('refreshFast production',e);" in production_guard
    assert "renderProductionUnavailable();" in production_guard
    assert production_guard.index("console.error('refreshFast production',e);") < production_guard.index(
        "renderProductionUnavailable();"
    )


def test_scaletta_runway_translates_rendered_audio_into_host_progress() -> None:
    """Scaletta turns real rendered-audio seconds into the producer-facing
    promise that the hosts are ahead, rather than exposing a cold buffer metric.
    """
    html = _read_admin_html()

    assert 'id="programmeRunway"' in html
    assert 'id="programmeAhead"' in html
    block = _function_block(html, "updateProgrammeRunway")
    assert "st.buffered_audio_sec" in block
    assert "wrap.hidden=true;ahead.textContent='';detail.textContent='';" in block
    assert "The hosts are " in block
    assert "aheadLabel+' ahead'" in block
    # Sub-minute precision: a near-starvation buffer must read in seconds, not
    # get rounded up to a falsely-reassuring "1 minute ahead".
    assert "totalSec<60" in block
    assert "totalSec+' '+(totalSec===1?'second':'seconds')" in block
    assert "The next record is already cued." in block
    assert "The next '+records+' records are already cued." in block
    assert "The next set is already cued." in block
    # Filter-aware detail: an active filter pill (Music/Banter/Ads) must narrow
    # the count instead of always reporting the total queue size.
    assert "filterActive" in block
    assert "filteredCount+' of '+records+' cued.'" in block
    # aria-live="polite" must not re-announce identical text on every ~2s poll —
    # a hash guard skips the DOM write when nothing actually changed.
    assert "_lastRunwayHash" in block
    assert "updateProgrammeRunway(_st)" in _function_block(html, "refreshFast")


def test_ready_listener_request_cannot_be_marked_done_before_dedication() -> None:
    html = _read_admin_html()
    dismissed = _function_block(html, "lrDismiss")

    assert "lrMarkHandled" not in html
    assert "action:'handled'" not in html
    assert "{id}" in dismissed


_SEGMENT_ICON_TYPES = ("music", "banter", "ad", "news_flash", "station_id", "sweeper", "time_check")


def _admin_rule(html: str, selector: str) -> str:
    """Body of the rule whose selector list ends with ``selector``."""
    match = re.search(rf"{re.escape(selector)}\s*\{{([^}}]*)\}}", html)
    assert match, f"admin.html has no rule for {selector}"
    return match.group(1)


def test_segment_badges_are_word_only_with_css_icons() -> None:
    """Segment badges carry the type as a word; the Lucide icon is a CSS mask.

    The old ♪ / 🎙 / [Ad] / [!] glyphs rendered differently per device and the
    news "[!]" read as a warning. Every segment type the station airs has an icon,
    and the icon keeps its distance from the word in inline and flex contexts.
    """
    html = _read_admin_html()
    assert "function segmentBadge(type){return segmentText(type)}" in html
    assert "SEGMENT_GLYPH" not in html
    for seg in _SEGMENT_ICON_TYPES:
        assert f".segment-inline.segment-{seg}::before {{ --seg-ic: url(" in html, f"{seg} badge needs an icon rule."
    icon = _admin_rule(html, ".segment-inline.segment-time_check::before")
    for decl in ('content: ""', "background: currentColor", "var(--seg-ic, none)", "margin-right: 0.5em"):
        assert decl in icon, f"segment icon rule must keep {decl!r}"
    layout = _admin_rule(html, ".segment-inline.segment-time_check")
    assert "display: inline-flex" in layout and "gap: 0" in layout, "spacing lives on the icon, not on gap."
    layout_selectors = html[: html.index(layout)].rsplit("}", 1)[1]
    for seg in _SEGMENT_ICON_TYPES:
        names = (f".segment-inline.segment-{seg},", f".segment-inline.segment-{seg} {{")
        assert any(name in layout_selectors for name in names), f"{seg} badge is missing the shared inline-flex layout."
    selectors = html[: html.index(icon)].rsplit("}", 1)[1]
    for seg in _SEGMENT_ICON_TYPES:
        assert f".segment-inline.segment-{seg}::before" in selectors, f"{seg} icon is missing the shared icon rule."


def test_segment_icons_survive_high_contrast_mode() -> None:
    """Forced colours repaint backgrounds, which would erase a mask icon painted with currentColor."""
    html = _read_admin_html()
    start = html.index("@media (forced-colors: active) {\n  .segment-inline")
    block = html[start : html.index("}\n}", start)]
    for seg in _SEGMENT_ICON_TYPES:
        assert f".segment-inline.segment-{seg}::before" in block, f"{seg} icon vanishes in high-contrast mode."
    assert "forced-color-adjust: none" in block and "background: CanvasText" in block


def test_admin_cards_are_lamplight_with_readable_labels() -> None:
    """Admin panels and the station card use the shared card with the soft lamp.

    Inside them --muted and --news are swapped for their -on-card colours, which
    hold 4.5:1 where the lamp is brightest; plain --muted measured 3.9:1 there
    and plain --news 4.3:1.
    """
    html = _read_admin_html()
    for selector in (".a-panel", ".a-station-card"):
        body = _admin_rule(html, f"\n{selector}")
        assert "background: var(--lamp-soft), var(--card)" in body, f"{selector} must use the soft lamp card."
        assert "border: 1px solid var(--card-line)" in body, f"{selector} keeps the copper edge."
        assert "box-shadow: var(--shadow-card)" in body, f"{selector} keeps the lit top edge."
    assert ".a-panel, .a-station-card { --muted: var(--muted-on-card); --news: var(--news-on-card); }" in html
    tokens = (REPO_ROOT / "mammamiradio" / "web" / "static" / "tokens.css").read_text(encoding="utf-8")
    card = re.search(r"--card:\s*(#[0-9A-Fa-f]{6})", tokens)
    lamp = re.search(r"--lamp-soft:\s*radial-gradient\([^,]+,\s*rgba\((\d+),\s*(\d+),\s*(\d+),\s*([\d.]+)\)", tokens)
    assert card and lamp

    def rgb(hex_value: str) -> tuple[int, ...]:
        return tuple(int(hex_value[i : i + 2], 16) for i in (1, 3, 5))

    def luminance(colour: tuple[float, ...]) -> float:
        def channel(c: float) -> float:
            c /= 255
            return c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4

        r, g, b = (channel(c) for c in colour)
        return 0.2126 * r + 0.7152 * g + 0.0722 * b

    alpha = float(lamp.group(4))
    lit = tuple(b + alpha * (int(c) - b) for b, c in zip(rgb(card.group(1)), lamp.group(1, 2, 3), strict=True))
    for token in ("--muted-on-card", "--news-on-card"):
        colour = re.search(rf"{token}:\s*(#[0-9A-Fa-f]{{6}})", tokens)
        assert colour, f"tokens.css must define {token}"
        hi, lo = sorted((luminance(rgb(colour.group(1))), luminance(lit)), reverse=True)
        assert (hi + 0.05) / (lo + 0.05) >= 4.5, f"{token} must hold 4.5:1 under the brightest lamp."
