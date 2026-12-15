import math
import time
from decimal import Decimal
from pathlib import Path
from subprocess import check_output
from sys import executable

import httpx
import pytest

from mammamiradio.home.authorization import HomeAuthorization
from mammamiradio.home.moment_receipts import MomentStore
from tests.home_fixtures import SYNTHETIC_BINDINGS
from tests.web.test_route_smoke import _make_app


async def _get_public_status(app, headers=None):
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver") as client:
        return await client.get("/public-status", headers=headers)


def test_public_status_etag_is_stable_for_unordered_segment_metadata():
    script = """from mammamiradio.web.status_payload import _public_segment_metadata,public_status_etag
m=_public_segment_metadata({'x':{('a',frozenset({'jazz','pop'})),('b',frozenset({1,'1',None}))}})
print(public_status_etag({'now_streaming':{'metadata':m}}))"""

    def etag(seed):
        return check_output([executable, "-c", script], env={"PYTHONHASHSEED": seed}, text=True)

    assert etag("1") == etag("2")


@pytest.mark.asyncio
async def test_public_status_response_has_etag_and_cache_control():
    app = _make_app()
    app.state.config.identity.station_name = "Radio Città"
    app.state.station_state.now_streaming = {
        "label": "Città",
        "started": time.time() - 1,
        "duration_sec": math.inf,
        "metadata": {"public_asset": Path("music/citta.mp3"), "analysis": [math.nan, Decimal("NaN")]},
    }
    resp = await _get_public_status(app)
    assert resp.status_code == 200 and resp.headers["ETag"].startswith('W/"')
    assert {"public", "max-age=1"} <= {part.strip() for part in resp.headers["Cache-Control"].split(",")}
    assert "Radio Città" in resp.text and b"Radio Citt\\u00e0" not in resp.content
    assert b"Infinity" not in resp.content and b"NaN" not in resp.content
    streaming = resp.json()["now_streaming"]
    assert streaming["metadata"] == {"public_asset": "music/citta.mp3", "analysis": [None, None]}
    assert streaming["duration_sec"] is None and resp.json()["current_duration_sec"] is None


@pytest.mark.asyncio
@pytest.mark.parametrize("validator_kind", ["weak", "strong", "list", "wildcard"])
async def test_public_status_if_none_match_uses_weak_comparison(validator_kind):
    app = _make_app()
    app.state.station_state.now_streaming = {"started": time.time() - 12, "metadata": {"duration_ms": 180_000}}
    first = await _get_public_status(app)
    etag = first.headers["ETag"]
    strong = etag.removeprefix("W/")
    validators = {"weak": etag, "strong": strong, "list": f'W/"stale", {strong}', "wildcard": "*"}
    second = await _get_public_status(app, {"If-None-Match": validators[validator_kind]})
    assert second.status_code == 304 and second.content == b""
    assert second.headers["ETag"] == etag and second.headers["Cache-Control"] == "public, max-age=1"


@pytest.mark.asyncio
@pytest.mark.parametrize("validator", ['W/"other"', 'W/"unterminated', '*, W/"other"', ""])
async def test_public_status_malformed_or_stale_validator_returns_200(validator):
    app = _make_app()
    response = await _get_public_status(app, {"If-None-Match": validator})
    assert response.status_code == 200 and response.json()["session_stopped"] is False


@pytest.fixture
def home_app(monkeypatch):
    now = 1_800_000_000.0
    monkeypatch.setattr(time, "time", lambda: now)
    app = _make_app()
    state, config = app.state.station_state, app.state.config
    config.homeassistant.context_enabled = config.homeassistant.enabled = True
    config.ha_token = "test-token"
    state.ha_context = "enabled"
    state.home_authorization = HomeAuthorization.legacy(SYNTHETIC_BINDINGS)
    state.moment_store = MomentStore()
    state.ha_last_event_label = "Porta ingresso"
    state.ha_last_event_ts = now - 30
    for _ in range(3):
        state.moment_store.record(lane="interrupt", family="arrival", public_label="Rientro", status="aired")
    return app


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["dropped", "aired", "timestamp", "token", "endpoint", "no_token"])
async def test_identical_public_moments_keep_the_same_validator(home_app, change):
    state, config = home_app.state.station_state, home_app.state.config
    if change == "no_token":
        config.ha_token = ""
    first = await _get_public_status(home_app)
    assert first.status_code == 200
    moments = first.json()["ha_moments"]
    assert moments["last_event_ago_min"] == 1
    if change != "no_token":
        assert moments["recent"] == [{"label": "Rientro", "ago_min": 1, "status": "aired"}] * 3

    if change in {"dropped", "aired"}:
        state.moment_store.record(lane="interrupt", family="arrival", public_label="Rientro", status=change)
    elif change == "token":
        config.ha_token = "other-token"
    elif change == "endpoint":
        config.homeassistant.url = "https://example.invalid"
    else:
        state.ha_last_event_ts += 1

    current = await _get_public_status(home_app)
    assert current.json() == first.json()
    assert current.headers["ETag"] == first.headers["ETag"]
    conditional = await _get_public_status(home_app, {"If-None-Match": first.headers["ETag"]})
    assert conditional.status_code == 304 and conditional.content == b""
    assert conditional.headers["ETag"] == first.headers["ETag"]


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["event_age", "recent_age", "label", "disappear", "finalize"])
async def test_visible_moment_changes_refresh_the_validator(home_app, change):
    state = home_app.state.station_state
    if change == "event_age":
        state.ha_last_event_ts = time.time() - 180
    elif change == "recent_age":
        for row in state.moment_store.rows:
            row.ts = time.time() - 180
    elif change == "finalize":
        moment_id = state.moment_store.record(lane="interrupt", family="arrival", public_label="Rientro")
        state.moment_store.mark_airing(moment_id)
        state.now_streaming = {"metadata": {"ritual_moment_id": moment_id}}

    first = await _get_public_status(home_app)
    if change == "event_age":
        state.ha_last_event_ts = time.time()
    elif change == "recent_age":
        state.moment_store.record(lane="interrupt", family="arrival", public_label="Rientro", status="aired")
    elif change == "label":
        state.ha_last_event_label = "Musica"
    elif change == "disappear":
        state.ha_last_event_ts = 0
    else:
        state.moment_store.finalize(moment_id, "aired")

    current = await _get_public_status(home_app, {"If-None-Match": first.headers["ETag"]})
    assert current.status_code == 200 and current.headers["ETag"] != first.headers["ETag"]
    assert current.json()["ha_moments"] != first.json()["ha_moments"]


@pytest.mark.asyncio
async def test_public_status_if_none_match_state_change_returns_200_with_new_etag():
    app = _make_app()
    first = await _get_public_status(app)
    app.state.station_state.session_stopped = True
    app.state.station_state.last_state_change_at = time.time()
    second = await _get_public_status(app, {"If-None-Match": first.headers["ETag"]})
    assert second.status_code == 200 and second.headers["ETag"] != first.headers["ETag"]
    assert second.json()["session_stopped"] is True


@pytest.mark.asyncio
async def test_public_status_does_not_serialize_private_profile_identity():
    from dataclasses import replace

    app = _make_app()
    bindings = replace(SYNTHETIC_BINDINGS, identity="private-profile-identity-canary")
    app.state.station_state.home_authorization = HomeAuthorization.legacy(bindings)
    app.state.station_state.home_compatibility_status = "verified"
    response = await _get_public_status(app)
    assert response.status_code == 200
    assert "private-profile-identity-canary" not in response.text
    assert "home_compatibility_status" not in response.text
    assert "resident_returns" not in response.text
    assert all(row.entity_id not in response.text for row in bindings.entities)
