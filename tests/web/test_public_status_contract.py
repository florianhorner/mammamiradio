"""Cross-page contract tests for /public-status vs /status.

The CRITICAL INVARIANT: any field present in BOTH endpoints must hold the
same value at the same time. This prevents the bug class where admin
says 'Waiting for signal…' while listener
says 'IN ONDA' — different code paths producing different state).

Contract:
- Strict subset: every field in /public-status must also exist in /status
- Bytes-identical for shared fields: capabilities dict, brand dict, uptime,
  tracks_played, rotation_track_count, session_stopped, now_streaming, upcoming/upcoming_mode,
  runtime_health, playback_actions, ha_moments
- Exception: runtime_health.ha_publish is admin-only diagnostics and is
  excluded from /public-status entirely; the byte-identity rule applies to
  every other runtime_health leaf.
- Shape snapshot: catches accidental field additions on the listener side
"""

from __future__ import annotations

import json
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import httpx
import pytest

from mammamiradio.core import config as config_module
from mammamiradio.core.config import JAMENDO_ACK_REVISION
from mammamiradio.core.models import PlaylistSource, Segment, SegmentLogEntry, SegmentType
from mammamiradio.web import status_payload
from tests.web.test_streamer_routes import _make_test_app


@pytest.mark.asyncio
async def test_music_folder_path_stays_on_operator_status_surfaces(monkeypatch):
    monkeypatch.setattr(status_payload, "_golden_path_cache", None)
    monkeypatch.delenv("MAMMAMIRADIO_ALLOW_YTDLP", raising=False)
    app = _make_test_app()
    app.state.config.music_dir = Path("/media/private-crate")
    app.state.station_state.switch_playlist([], None)
    transport = httpx.ASGITransport(app=app, client=("127.0.0.1", 12345))

    with patch("mammamiradio.web.status_payload._has_any_mp3", return_value=False):
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            public = (await client.get("/public-status")).json()
            admin = (await client.get("/status")).json()
            capabilities = (await client.get("/api/capabilities")).json()

    assert public["golden_path"]["stage"] == "needs_music_source"
    assert public["golden_path"]["steps"][1] == "Add files in the configured music folder."
    assert admin["golden_path"] == public["golden_path"]
    assert "/media/private-crate" not in json.dumps(public)
    assert admin["local_library"]["place"] == "Media → private-crate"
    assert capabilities["golden_path"]["steps"][1] == "Add files in Media → private-crate."


@pytest.mark.asyncio
async def test_render_timings_are_admin_only():
    app = _make_test_app()
    app.state.station_state.record_render_timing(
        kind="banter",
        outcome="discarded",
        reason="stale_playlist",
        total_elapsed_ms=262000,
        stages_ms={"script": 18000, "tts": 121000},
        timestamp=1.0,
    )
    transport = httpx.ASGITransport(app=app, client=("127.0.0.1", 12345))
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        public = (await client.get("/public-status")).json()
        admin = (await client.get("/status")).json()

    assert "render_timings" not in public
    timings = admin["runtime_status"]["render_timings"]
    assert timings["retention"] == 20
    assert timings["recent"][0]["stages_ms"] == {"script": 18000, "tts": 121000}


@pytest.mark.asyncio
async def test_rescue_rotation_is_admin_only():
    """The rescue-rotation diagnostics live inside admin runtime_status only; the
    listener payload never carries the cooldown bookkeeping."""
    app = _make_test_app()
    transport = httpx.ASGITransport(app=app, client=("127.0.0.1", 12345))
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        public = (await client.get("/public-status")).json()
        admin = (await client.get("/status")).json()

    assert "rescue_rotation" not in public
    rr = admin["runtime_status"]["rescue_rotation"]
    assert rr["cooldown_seconds"] == 3600.0
    assert rr["tracked"] == 0
    assert rr["cooling"] == 0
    assert rr["most_recent"] == ""


@pytest.mark.asyncio
async def test_public_status_returns_brand_block():
    """Public listener payload must include the brand-fiction layer."""
    app = _make_test_app()
    transport = httpx.ASGITransport(app=app, client=("127.0.0.1", 12345))
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        resp = await client.get("/public-status")
    assert resp.status_code == 200
    body = resp.json()
    assert "brand" in body
    brand = body["brand"]
    # Required fields present
    for field in ("station_name", "hosts", "theme"):
        assert field in brand, f"brand missing field: {field}"
    # Theme has all six tokens
    theme = brand["theme"]
    for token in ("primary_color", "accent_color", "background_color", "display_font", "body_font", "mono_font"):
        assert token in theme, f"theme missing token: {token}"


@pytest.mark.asyncio
async def test_ad_experiment_is_empty_on_fresh_state_and_identical_across_status_surfaces():
    app = _make_test_app()
    transport = httpx.ASGITransport(app=app, client=("127.0.0.1", 12345))
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        public = (await client.get("/public-status")).json()
        admin = (await client.get("/status")).json()

    expected = {
        "scope": "runtime",
        "completed_breaks": 0,
        "completed_spots": 0,
        "brands": [],
    }
    assert public["ad_experiment"] == expected
    assert admin["ad_experiment"] == expected


@pytest.mark.asyncio
async def test_ad_experiment_payload_reports_runtime_counts_with_status_parity():
    app = _make_test_app()
    state = app.state.station_state
    state.record_completed_ad_break(["Prezzoforte", "TeleCuore"])
    state.record_completed_ad_break(["Prezzoforte"])
    transport = httpx.ASGITransport(app=app, client=("127.0.0.1", 12345))
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        public = (await client.get("/public-status")).json()
        admin = (await client.get("/status")).json()

    expected = {
        "scope": "runtime",
        "completed_breaks": 2,
        "completed_spots": 3,
        "brands": [
            {"brand": "Prezzoforte", "completed_airings": 2},
            {"brand": "TeleCuore", "completed_airings": 1},
        ],
    }
    assert public["ad_experiment"] == expected
    assert admin["ad_experiment"] == expected


@pytest.mark.asyncio
async def test_public_status_returns_resolved_identity(monkeypatch):
    """Chosen station identity must agree across legacy and additive fields."""
    monkeypatch.setenv("STATION_NAME", "Radio Test")
    app = _make_test_app()
    transport = httpx.ASGITransport(app=app, client=("127.0.0.1", 12345))
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        public = (await client.get("/public-status")).json()
        admin = (await client.get("/status")).json()

    for body in (public, admin):
        assert body["station"] == "Radio Test"
        assert body["brand"]["station_name"] == "Radio Test"
        assert body["identity"]["station_name"] == "Radio Test"
        assert body["identity"]["source"] == "env"
        assert body["identity"]["preview"]["heard_on_air"].startswith("Radio Test")


@pytest.mark.asyncio
async def test_public_status_returns_capabilities():
    """Listener page reads capabilities every poll for client-side feature gating."""
    app = _make_test_app()
    transport = httpx.ASGITransport(app=app, client=("127.0.0.1", 12345))
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        resp = await client.get("/public-status")
    body = resp.json()
    assert "capabilities" in body
    caps = body["capabilities"]
    # Boolean flags present (values depend on test env, but keys must exist)
    for flag in ("llm", "anthropic_key", "openai", "ha", "anthropic_degraded"):
        assert flag in caps, f"capabilities missing flag: {flag}"
        assert isinstance(caps[flag], bool), f"capability {flag} must be bool"
    assert "openai_degraded" not in caps
    assert "provider_probe_in_flight" not in caps
    assert "provider_health" not in body


@pytest.mark.asyncio
async def test_jamendo_status_is_admin_only_and_now_playing_exposes_only_safe_attribution(monkeypatch):
    # Pin bundled access so this payload-shape test stays stable.
    monkeypatch.setattr(config_module, "BUNDLED_JAMENDO_CLIENT_ID", "station-bundled-id")
    app = _make_test_app()
    app.state.config.playlist.jamendo_enabled = True
    app.state.config.playlist.jamendo_client_id = "private_client_123"
    # Keep the ID and source marker consistent with runtime state.
    app.state.config.playlist.jamendo_client_id_source = "operator"
    app.state.config.playlist.jamendo_noncommercial_acknowledged = True
    app.state.config.playlist.jamendo_ack_revision = JAMENDO_ACK_REVISION
    app.state.jamendo_provider = SimpleNamespace(
        status=lambda: {
            "state": "ready",
            "ready": True,
            "in_flight": False,
            "last_success_age_sec": 4,
            "last_failure_code": None,
            "rejected_count": 2,
            "stream_url": "https://storage.jamendo.com/file.mp3?token=private",
            "filesystem_path": "/tmp/jamendo/private/normalized.mp3",
            "boot_id": "private-boot",
            "operation_id": "private-operation",
            "lease_id": "private-lease",
        }
    )
    attribution = {
        "provider": "jamendo",
        "license_id": "CC-BY-4.0",
        "license_url": "https://creativecommons.org/licenses/by/4.0/",
        "source_url": "https://www.jamendo.com/track/12345/example",
        "credit": "Artist - Track, provided by Jamendo, CC-BY-4.0",
        "modified": True,
        "basis": "provider_reported",
    }
    app.state.station_state.now_streaming = {
        "type": "music",
        "label": "Artist - Track",
        "started": 1.0,
        "duration_sec": 180.0,
        "metadata": {
            "title": "Artist - Track",
            "artist": "Artist",
            "source_kind": "jamendo",
            "provider_track_id": "12345",
            "operation_id": "private-operation",
            "lease_id": "private-lease",
            "artifact_path": "/tmp/jamendo/private/normalized.mp3",
            "music_attribution": attribution,
        },
    }

    transport = httpx.ASGITransport(app=app, client=("127.0.0.1", 12345))
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        public_response = await client.get("/public-status")
        admin_response = await client.get("/status")

    public = public_response.json()
    admin = admin_response.json()
    assert "jamendo" not in public
    assert public["now_streaming"]["metadata"] == {
        "title": "Artist - Track",
        "artist": "Artist",
        "source_kind": "jamendo",
        "music_attribution": attribution,
    }
    assert admin["now_streaming"] == public["now_streaming"]
    assert admin["jamendo"] == {
        "enabled": True,
        "state": "ready",
        "client_id_configured": True,
        # These fields remain inside the admin-only Jamendo block.
        "client_id_source": "operator",
        "shared_access_available": True,
        "noncommercial_acknowledged": True,
        "terms_scope": "noncommercial_api_use",
        # Stays "pending" even with noncommercial_acknowledged=True: it reports
        # Jamendo's clearance of the station model, not the operator's tick.
        "provider_confirmation": "pending",
        "ready": True,
        "in_flight": False,
        "standby": False,
        "last_success_age_sec": 4,
        "last_failure_code": None,
        "rejected_count": 2,
        "rejected_this_attempt": 0,
        "dominant_failure_code_this_attempt": None,
        "attempt_rejections": {},
    }
    for private_value in (
        "private_client_123",
        "token=private",
        "/tmp/jamendo/private",
        "private-boot",
        "private-operation",
        "private-lease",
    ):
        assert private_value not in public_response.text
        assert private_value not in admin_response.text


@pytest.mark.asyncio
async def test_admin_status_reports_playing_until_disabled_jamendo_track_finishes():
    app = _make_test_app()
    app.state.config.playlist.jamendo_enabled = False
    app.state.config.playlist.jamendo_client_id = "private_client_123"
    app.state.config.playlist.jamendo_noncommercial_acknowledged = True
    app.state.config.playlist.jamendo_ack_revision = JAMENDO_ACK_REVISION
    app.state.jamendo_provider = SimpleNamespace(
        status=lambda: {
            "state": "playing",
            "ready": False,
            "in_flight": False,
            "last_success_age_sec": 4,
            "last_failure_code": None,
            "rejected_count": 0,
        }
    )

    transport = httpx.ASGITransport(app=app, client=("127.0.0.1", 12345))
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        public = (await client.get("/public-status")).json()
        admin = (await client.get("/status")).json()

    assert "jamendo" not in public
    assert admin["jamendo"]["enabled"] is False
    assert admin["jamendo"]["state"] == "playing"
    assert admin["jamendo"]["ready"] is False
    assert admin["jamendo"]["in_flight"] is False


@pytest.mark.asyncio
async def test_public_status_exposes_only_coarse_ritual_family_labels():
    app = _make_test_app()
    state = app.state.station_state
    state.ha_ritual_public_families = ["Kitchen ritual"]
    state.ha_ritual_matches = [
        {"recipe_id": "fridge_freezer_raid", "entity_id": "binary_sensor.example_kitchen_fridge_door"}
    ]

    transport = httpx.ASGITransport(app=app, client=("127.0.0.1", 12345))
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        public = (await client.get("/public-status")).json()
        admin = (await client.get("/status")).json()

    assert public["ha_moments"] == {
        "connected": True,
        "mood": None,
        "weather": None,
        "ritual_families": ["Kitchen ritual"],
    }
    assert "ha_details" not in public
    assert "binary_sensor.example_kitchen_fridge_door" not in str(public["ha_moments"])
    assert admin["ha_details"]["rituals"]["matches"][0]["entity_id"] == "binary_sensor.example_kitchen_fridge_door"


@pytest.mark.asyncio
async def test_public_status_current_source_is_loaded_playlist_source():
    """`current_source` is the loaded playlist source, not the on-air segment."""
    app = _make_test_app()
    app.state.station_state.playlist_source = PlaylistSource(
        kind="charts",
        source_id="apple_music_it_top_100",
        label="Italian charts",
        track_count=75,
        selected_at=1234.0,
    )

    transport = httpx.ASGITransport(app=app, client=("127.0.0.1", 12345))
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        body = (await client.get("/public-status")).json()

    assert body["current_source"] == {
        "kind": "charts",
        "source_id": "apple_music_it_top_100",
        "url": "",
        "label": "Italian charts",
        "track_count": 75,
        "selected_at": 1234.0,
    }


@pytest.mark.asyncio
async def test_public_status_does_not_expose_admin_cost_breakdown():
    app = _make_test_app()
    state = app.state.station_state
    state.record_llm_usage("script_banter", "gpt-5.4-mini", 1000, 500)
    state.record_tts_usage(250)

    transport = httpx.ASGITransport(app=app, client=("127.0.0.1", 12345))
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        public_resp = await client.get("/public-status")
        admin_resp = await client.get("/status")

    assert public_resp.status_code == 200
    assert admin_resp.status_code == 200
    public = public_resp.json()
    admin = admin_resp.json()
    assert "consumption" not in public
    assert "cost_breakdown" not in str(public)
    assert admin["consumption"]["cost_breakdown"]["available"] is True


@pytest.mark.asyncio
async def test_public_status_does_not_expose_operator_song_preferences():
    app = _make_test_app()
    app.state.station_state.song_preferences = {
        ("modugno", "volare"): {
            "score": 1,
            "display": "Modugno - Volare",
            "updated_at": 1.0,
            "updated_by": "operator",
        }
    }

    transport = httpx.ASGITransport(app=app, client=("127.0.0.1", 12345))
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        public_resp = await client.get("/public-status")
        admin_resp = await client.get("/status")
        preferences_resp = await client.get("/api/track/preferences")

    public = public_resp.json()
    admin = admin_resp.json()
    preferences = preferences_resp.json()
    assert "song_preferences" not in public
    assert "current_track_preference" not in public
    assert admin["song_preferences"]["count"] == 1
    assert "preferences" not in admin["song_preferences"]
    assert "current_track_preference" in admin
    assert preferences["count"] == 1


@pytest.mark.asyncio
async def test_public_status_returns_uptime_and_tracks():
    """Cross-page invariant facts that must match admin /status."""
    app = _make_test_app()
    transport = httpx.ASGITransport(app=app, client=("127.0.0.1", 12345))
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        resp = await client.get("/public-status")
    body = resp.json()
    assert "uptime_sec" in body
    assert "tracks_played" in body
    assert "rotation_track_count" in body
    assert isinstance(body["uptime_sec"], int)
    assert isinstance(body["tracks_played"], int)
    assert isinstance(body["rotation_track_count"], int)
    assert body["tracks_played"] >= 0
    assert body["rotation_track_count"] == len(app.state.station_state.playlist)


@pytest.mark.asyncio
async def test_public_status_rotation_count_follows_live_playlist_mutations():
    """The listener count follows the active pool, not stale source metadata."""
    app = _make_test_app()
    state = app.state.station_state
    state.playlist_source = PlaylistSource(
        kind="local",
        label="Local music",
        track_count=len(state.playlist),
    )
    transport = httpx.ASGITransport(app=app, client=("127.0.0.1", 12345))
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        before = (await client.get("/public-status")).json()
        added = await client.post(
            "/api/playlist/add",
            json={"title": "Fresh Song", "artist": "Fresh Artist", "duration_ms": 180_000},
        )
        after = (await client.get("/public-status")).json()

    assert added.status_code == 200
    assert after["rotation_track_count"] == before["rotation_track_count"] + 1
    assert after["rotation_track_count"] == len(state.playlist)


@pytest.mark.asyncio
async def test_admin_listener_facts_agree():
    """THE cross-page invariant: shared facts must hold the same value at the same time.

    This catches the bug class where admin says 'Waiting for signal…'
    while listener says 'IN ONDA'. Both endpoints must read from the SAME state
    object via the SAME helper (_public_status_payload), and never compute their
    own divergent values.
    """
    app = _make_test_app()
    transport = httpx.ASGITransport(app=app, client=("127.0.0.1", 12345))
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        # Admin /status on loopback bypasses auth (no admin password set in test app)
        admin_resp = await client.get("/status")
        public_resp = await client.get("/public-status")
    assert admin_resp.status_code == 200
    assert public_resp.status_code == 200
    admin = admin_resp.json()
    public = public_resp.json()

    # Bytes-identical shared fields
    assert admin["uptime_sec"] == public["uptime_sec"]
    assert admin["tracks_played"] == public["tracks_played"]
    assert admin["rotation_track_count"] == public["rotation_track_count"]
    assert admin["session_stopped"] == public["session_stopped"]
    assert admin.get("now_streaming") == public.get("now_streaming")
    assert admin["brand"] == public["brand"]
    assert admin["identity"] == public["identity"]
    assert admin["capabilities"] == public["capabilities"]
    assert admin["upcoming"] == public["upcoming"]
    assert admin["upcoming_mode"] == public["upcoming_mode"]
    admin_health = dict(admin["runtime_health"])
    ha_publish = admin_health.pop("ha_publish", None)
    assert ha_publish is not None
    assert "ha_publish" not in public["runtime_health"]
    assert admin_health == public["runtime_health"]
    assert admin["playback_actions"] == public["playback_actions"]
    assert admin.get("ha_moments") == public.get("ha_moments")


@pytest.mark.asyncio
async def test_public_status_exposes_truthful_current_duration_and_progress():
    app = _make_test_app()
    state = app.state.station_state
    state.listeners_active = 1
    state.on_stream_segment(
        Segment(
            type=SegmentType.BANTER,
            path=Path("/tmp/brief-silence.mp3"),
            duration_sec=5.0,
            metadata={"title": "Brief silence", "error": "recovering"},
        )
    )

    transport = httpx.ASGITransport(app=app, client=("127.0.0.1", 12345))
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        public = (await client.get("/public-status")).json()
        admin = (await client.get("/status")).json()

    assert public["now_streaming"]["duration_sec"] == 5.0
    assert public["current_duration_sec"] == 5.0
    assert public["current_progress_sec"] >= 0
    assert admin["current_duration_sec"] == public["current_duration_sec"]
    assert admin["current_progress_sec"] >= public["current_progress_sec"]


@pytest.mark.asyncio
async def test_public_status_reads_resting_when_idle_with_a_stale_track():
    """After the last listener leaves, the last song must not read as still playing."""
    app = _make_test_app()
    state = app.state.station_state
    state.on_stream_segment(
        Segment(
            type=SegmentType.MUSIC,
            path=Path("/tmp/in-tune.mp3"),
            duration_sec=347.0,
            metadata={"title": "In Tune", "artist": "Kellee Maize"},
        )
    )
    state.now_streaming["started"] = time.time() - 3316
    state.listeners_active = 0

    transport = httpx.ASGITransport(app=app, client=("127.0.0.1", 12345))
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        idle = await client.get("/public-status")
        state.listeners_active = 1
        live = await client.get("/public-status")
        state.listeners_active = 0
        state.session_stopped = True
        stopped = (await client.get("/public-status")).json()

    idle_body = idle.json()
    assert idle_body["station_resting"] is True
    assert idle_body["current_progress_sec"] is None
    assert idle_body["current_duration_sec"] == 347.0

    live_body = live.json()
    assert live_body["station_resting"] is False
    # Live but 3316 s into a 347 s track: stale timing is not reported.
    assert live_body["current_progress_sec"] is None
    # Listeners polling with If-None-Match must see the switch back to playing.
    assert idle.headers["etag"] != live.headers["etag"]

    # A stopped session keeps its own state; resting never overrides it.
    assert stopped["station_resting"] is False


@pytest.mark.asyncio
async def test_stream_log_serializes_real_duration_when_available():
    app = _make_test_app()
    app.state.station_state.stream_log.append(
        SegmentLogEntry(
            type="banter",
            label="Brief silence",
            timestamp=1700000000.0,
            metadata={"title": "Brief silence"},
            duration_sec=5.0,
        )
    )

    transport = httpx.ASGITransport(app=app, client=("127.0.0.1", 12345))
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        body = (await client.get("/public-status")).json()

    entry = body["stream_log"][-1]
    assert entry["duration_sec"] == 5.0
    assert entry["duration_ms"] == 5000


@pytest.mark.asyncio
async def test_status_payloads_redact_internal_memory_extraction_metadata():
    app = _make_test_app()
    state = app.state.station_state
    private_memory = {
        "script_lines": [{"host": "Marco", "text": "Aired text"}],
        "persona_context": {"Marco": "private host note"},
        "interaction_context": {"home_state": "private room context"},
    }
    metadata = {
        "title": "Aired banter",
        "artist": "Marco",
        "album_art": "https://example.test/art.jpg",
        "host": "Marco",
        "source_kind": "generated_banter",
        "duration_ms": 5000,
        "memory_extraction": private_memory,
    }
    state.on_stream_segment(
        Segment(
            type=SegmentType.BANTER,
            path=Path("/tmp/banter.mp3"),
            duration_sec=5.0,
            metadata=metadata,
        )
    )

    transport = httpx.ASGITransport(app=app, client=("127.0.0.1", 12345))
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        public = (await client.get("/public-status")).json()
        admin = (await client.get("/status")).json()

    for body in (public, admin):
        now_metadata = body["now_streaming"]["metadata"]
        assert "memory_extraction" not in now_metadata
        assert now_metadata["title"] == "Aired banter"
        assert now_metadata["artist"] == "Marco"
        assert now_metadata["album_art"] == "https://example.test/art.jpg"
        assert now_metadata["host"] == "Marco"
        assert now_metadata["source_kind"] == "generated_banter"

        log_metadata = body["stream_log"][-1]["metadata"]
        assert "memory_extraction" not in log_metadata
        assert log_metadata["title"] == "Aired banter"
        assert log_metadata["duration_ms"] == 5000

    assert state.now_streaming["metadata"]["memory_extraction"] is private_memory
    assert state.stream_log[-1].metadata["memory_extraction"] is private_memory


@pytest.mark.asyncio
async def test_public_status_strict_subset_of_admin():
    """Every field in /public-status must also exist in /status.

    The listener can never invent fields the admin doesn't see. Prevents
    drift where listener.html depends on a field that admin doesn't expose.
    """
    app = _make_test_app()
    transport = httpx.ASGITransport(app=app, client=("127.0.0.1", 12345))
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        admin = (await client.get("/status")).json()
        public = (await client.get("/public-status")).json()
    public_keys = set(public.keys())
    admin_keys = set(admin.keys())
    listener_only_keys = public_keys - admin_keys
    assert not listener_only_keys, (
        f"Listener payload has keys admin doesn't expose: {listener_only_keys}. "
        "/public-status must be a strict subset of /status for shared fields."
    )


@pytest.mark.asyncio
async def test_listener_session_diagnostics_are_admin_only_and_legacy_counts_stay_stable():
    app = _make_test_app()
    hub = app.state.stream_hub
    listener_id, _queue = hub.subscribe()
    transport = httpx.ASGITransport(app=app, client=("127.0.0.1", 12345))
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        public = (await client.get("/public-status")).json()
        admin = (await client.get("/status")).json()
    hub.unsubscribe(listener_id)

    assert "listener_session" not in public
    assert "connections_total" not in public
    assert admin["listeners"] == {"active": 1, "peak": 1, "total": 1}
    assert admin["connections_total"] == 1
    assert admin["listener_session"]["epoch"] == 1
    assert admin["listener_session"]["phase"] == "active"


@pytest.mark.asyncio
async def test_public_status_no_admin_secrets_leak():
    """Listener payload must NOT contain admin-only fields (queue_depth, costs, etc)."""
    app = _make_test_app()
    transport = httpx.ASGITransport(app=app, client=("127.0.0.1", 12345))
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        resp = await client.get("/public-status")
    body = resp.json()
    # Admin-only fields that must NOT leak to listener
    forbidden = {
        "queue_depth",
        "consumption",
        "produced_log",
        "ha_details",
        "homeassistant_context_candidates",
        "context_candidates",
        "entity_policy",
        "muted_entities",
        "scored_entities",
        "denylist_hits",
        "catalog_hit_rate",
        "last_banter_script",
        "last_ad_script",
        "playlist",
        "pacing",
    }
    leaked = forbidden & set(body.keys())
    assert not leaked, f"Listener payload leaks admin-only fields: {leaked}"


@pytest.mark.asyncio
async def test_public_status_omits_generation_waste_telemetry():
    """Generated segment waste is admin-only — it must not appear on /public-status."""
    app = _make_test_app()
    app.state.station_state.record_discard(
        Segment(type=SegmentType.BANTER, path=Path("/tmp/b.mp3"), duration_sec=5.0),
        reason="operator_stop",
    )
    transport = httpx.ASGITransport(app=app, client=("127.0.0.1", 12345))
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        public_resp = await client.get("/public-status")
        admin_resp = await client.get("/status")
    assert public_resp.status_code == 200
    assert admin_resp.status_code == 200
    assert "generation_waste" not in public_resp.json()
    assert "generation_waste" in admin_resp.json()["runtime_status"]


@pytest.mark.asyncio
async def test_public_status_exposes_audio_format():
    """Integrations read stream.audio_format before declaring /stream playback.

    Defaults must match the documented MP3 contract. The legacy bitrate field
    must equal audio_format.bitrate_kbps in the same response so they cannot
    drift (cross-page invariant inside one payload).
    """
    app = _make_test_app()
    transport = httpx.ASGITransport(app=app, client=("127.0.0.1", 12345))
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        resp = await client.get("/public-status")
    body = resp.json()
    stream = body["stream"]
    assert stream["audio_format"] == {
        "codec": "mp3",
        "mime_type": "audio/mpeg",
        "bitrate_kbps": 192,
        "sample_rate_hz": 48000,
        "channels": 2,
    }
    # Legacy field must read from the same source so it cannot diverge.
    assert stream["bitrate_kbps"] == stream["audio_format"]["bitrate_kbps"]


@pytest.mark.asyncio
async def test_public_status_audio_format_reflects_non_default_config():
    """A non-default bitrate must propagate to both audio_format and the legacy field.

    Uses a test-local app instance so the config mutation cannot leak to
    other tests (no shared/global state).
    """
    app = _make_test_app()
    app.state.config.audio.bitrate = 128
    app.state.config.audio.sample_rate = 44100
    app.state.config.audio.channels = 1
    transport = httpx.ASGITransport(app=app, client=("127.0.0.1", 12345))
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        resp = await client.get("/public-status")
    body = resp.json()
    stream = body["stream"]
    assert stream["audio_format"]["bitrate_kbps"] == 128
    assert stream["audio_format"]["sample_rate_hz"] == 44100
    assert stream["audio_format"]["channels"] == 1
    assert stream["bitrate_kbps"] == 128


@pytest.mark.asyncio
async def test_public_listener_requests_endpoint():
    """Listener-safe dediche feed (filtered version of /api/listener-requests)."""
    app = _make_test_app()
    transport = httpx.ASGITransport(app=app, client=("127.0.0.1", 12345))
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        resp = await client.get("/public-listener-requests")
    assert resp.status_code == 200
    body = resp.json()
    assert "requests" in body
    assert isinstance(body["requests"], list)


@pytest.mark.asyncio
async def test_public_listener_requests_filters_sensitive_fields():
    """Listener requests endpoint must drop internal IDs and error fields."""
    from mammamiradio.core.models import StationState

    app = _make_test_app()
    state: StationState = app.state.station_state
    # Inject a request with sensitive fields
    state.pending_requests.append(
        {
            "ts": 1700000000.0,
            "name": "Marco",
            "message": "Per Lucia",
            "type": "dedica",
            "song_found": True,
            "song_track": "Vasco Rossi - Albachiara",
            "song_error": "INTERNAL_ERROR_DETAILS",  # admin-visible only
            "request_id": "admin-mutation-id",
            "public_token": "listener-visible-token",
        }
    )
    transport = httpx.ASGITransport(app=app, client=("127.0.0.1", 12345))
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        resp = await client.get("/public-listener-requests")
    body = resp.json()
    requests = body["requests"]
    if requests:
        req = requests[0]
        # Public-safe fields present
        assert req.get("name") == "Marco"
        assert req.get("message") == "Per Lucia"
        assert "song_track" in req
        assert "age_s" in req
        assert req.get("public_token") == "listener-visible-token"
        # Sensitive fields absent
        assert "id" not in req, "Internal ID must not leak to public"
        assert "request_id" not in req, "Admin mutation ID must not leak to public"
        assert "song_error" not in req, "Error details must not leak to public"
        assert "ts" not in req, "Raw timestamp must not leak (use age_s instead)"


# ---------------------------------------------------------------------------
# Music Assistant integration contract
#
# The mammamiradio Music Assistant provider (music-assistant/server:
# providers/mammamiradio/) polls /public-status every ~12s and maps
# now_streaming onto a StreamMetadata for MA's now-playing card. That makes
# /public-status a SECOND-CONSUMER contract beyond listener.js — renaming or
# dropping any field below silently degrades the merged MA provider with no
# other test catching it. These tests are the drift detector: keep the
# MA_CONSUMED_* tuples in sync with the MA provider's
# _segment_to_stream_metadata helper.
# ---------------------------------------------------------------------------

# Top-level keys the MA provider reads from /public-status.
MA_CONSUMED_TOP_LEVEL = ("now_streaming", "upcoming", "ha_moments", "brand")
# now_streaming keys the MA provider reads for every segment.
MA_CONSUMED_SEGMENT = ("type", "label", "started", "metadata")
# now_streaming.metadata sub-keys read for a music segment.
MA_CONSUMED_MUSIC_META = ("title", "title_only", "artist", "album_art")
# now_streaming.metadata sub-keys read for a news_flash segment.
MA_CONSUMED_NEWS_META = ("host",)


def _assert_ma_segment_contract(now: dict, metadata_keys: tuple[str, ...], *, prefix: str = "now_streaming") -> None:
    assert now is not None
    for key in MA_CONSUMED_SEGMENT:
        assert key in now, f"{prefix} missing MA-consumed key: {key}"
    for key in metadata_keys:
        assert key in now["metadata"], f"{prefix} metadata missing MA-consumed key: {key}"


@pytest.mark.asyncio
async def test_public_status_ma_top_level_keys_present():
    """The four top-level keys the MA provider polls must always be present."""
    app = _make_test_app()
    transport = httpx.ASGITransport(app=app, client=("127.0.0.1", 12345))
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        body = (await client.get("/public-status")).json()
    for key in MA_CONSUMED_TOP_LEVEL:
        assert key in body, f"/public-status missing MA-consumed key: {key}"
    # brand sub-fields the provider reads for banter artist / station name.
    assert "station_name" in body["brand"], "brand missing MA-consumed key: station_name"
    assert "hosts" in body["brand"], "brand missing MA-consumed key: hosts"


@pytest.mark.asyncio
async def test_public_status_ma_music_segment_contract():
    """A music now_streaming exposes every field the MA provider's music branch reads."""
    app = _make_test_app()
    app.state.station_state.on_stream_segment(
        Segment(
            type=SegmentType.MUSIC,
            path=Path("/tmp/volare.mp3"),
            duration_sec=210,
            metadata={
                "title": "Volare — Domenico Modugno",
                "title_only": "Volare",
                "artist": "Domenico Modugno",
                "album_art": "http://example/art.jpg",
            },
        )
    )

    transport = httpx.ASGITransport(app=app, client=("127.0.0.1", 12345))
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        body = (await client.get("/public-status")).json()
    now = body["now_streaming"]
    assert now["label"] == "Volare — Domenico Modugno"
    _assert_ma_segment_contract(now, MA_CONSUMED_MUSIC_META)


@pytest.mark.asyncio
async def test_public_status_ma_news_flash_segment_contract():
    """A news_flash now_streaming exposes metadata.host — the MA provider's artist source."""
    app = _make_test_app()
    app.state.station_state.on_stream_segment(
        Segment(
            type=SegmentType.NEWS_FLASH,
            path=Path("/tmp/news.mp3"),
            duration_sec=20,
            metadata={
                "host": "Gianni",
                "title": "News flash: sports",
            },
        )
    )

    transport = httpx.ASGITransport(app=app, client=("127.0.0.1", 12345))
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        body = (await client.get("/public-status")).json()
    now = body["now_streaming"]
    assert now["label"] == "News flash: sports"
    _assert_ma_segment_contract(now, MA_CONSUMED_NEWS_META, prefix="news_flash now_streaming")
