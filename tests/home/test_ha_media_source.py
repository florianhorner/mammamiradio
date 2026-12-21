"""Contract tests for the HACS media-source glue.

Home Assistant is not installed in the repo test environment, so these tests
load the integration module with minimal HA stubs and exercise its behavior.
"""

from __future__ import annotations

import asyncio
import importlib.util
import json
import re
import sys
import tomllib
import types
from dataclasses import dataclass
from html import unescape
from pathlib import Path
from typing import Any

import aiohttp
import pytest
from aiohttp import web as aiohttp_web

from mammamiradio.core.first_listen_show import ADMIN_FIRST_LISTEN_SHOW_RELATIVE_PATH

ROOT = Path(__file__).resolve().parents[2]
COMPONENT = ROOT / "custom_components" / "mammamiradio"
MEDIA_SOURCE = COMPONENT / "media_source.py"
CONST = COMPONENT / "const.py"
DOC = ROOT / "docs" / "integrations" / "ha-integration.md"
ADMIN_TEMPLATE = ROOT / "mammamiradio" / "web" / "templates" / "admin.html"
SPOKEN_ASSETS = ROOT / "mammamiradio" / "assets" / "demo" / "spoken_assets.json"

# An attribute only that First Listen button carries in admin.html. The install
# docs must quote the text the button shows.
FIRST_LISTEN_BUTTONS = {
    "start": 'id="firstListenPlayBtn"',
    "heard": 'id="firstListenHeardBtn"',
    "not_heard": 'id="firstListenNotYetBtn"',
    "hear_evening": 'data-household-example="quiet"',
    "skip_example": 'id="firstListenProofSkipBtn"',
    "set_up": 'id="firstListenMakeYoursBtn"',
    "choose_home": 'id="firstListenConnectionNext"',
    "skip_ai": 'id="firstListenConnectionSkip"',
    "keep_private": 'id="firstListenKeepOffBtn"',
    "preview": 'id="firstListenPreviewBtn"',
    "share": 'id="firstListenEnableContextBtn"',
    "listen": 'id="firstListenListenerBtn"',
    "save_check": 'id="firstListenSaveAttemptBtn"',
}
# Buttons whose text the page script also sets. A rename made only in the script
# would leave the markup agreeing with stale docs, so the script must still
# contain each of these labels as a string.
FIRST_LISTEN_SCRIPT_SET = ("start", "choose_home", "keep_private", "preview", "share", "listen", "save_check")
# Which buttons each install doc walks the reader through ("controls" is the
# finish screen's unlabelled Open station controls button).
FIRST_LISTEN_INSTALL_DOCS = {
    "README.md": (
        "start",
        "heard",
        "not_heard",
        "hear_evening",
        "skip_example",
        "set_up",
        "choose_home",
        "skip_ai",
        "keep_private",
        "preview",
        "share",
        "listen",
        "controls",
    ),
    "ha-addon/README.md": (
        "start",
        "heard",
        "not_heard",
        "skip_example",
        "set_up",
        "choose_home",
        "skip_ai",
        "keep_private",
        "preview",
        "share",
    ),
    "ha-addon/mammamiradio/DOCS.md": (
        "start",
        "heard",
        "not_heard",
        "skip_example",
        "set_up",
        "choose_home",
        "skip_ai",
        "keep_private",
        "preview",
        "share",
    ),
    "docs/integrations/ha-integration.md": (
        "start",
        "set_up",
        "choose_home",
        "skip_ai",
        "keep_private",
        "preview",
        "share",
        "save_check",
    ),
}
# Labels First Listen used to show. A doc that still names one sends readers
# looking for a button that no longer exists.
RETIRED_FIRST_LISTEN_LABELS = (
    "Play my station",
    "I hear you",
    "No sound yet",
    "Yes, I hear it",
    "Not yet",
    "Finish with Home private",
    "Add live host writing",
    "See what the hosts would receive",
    "Let Marco and Giulia use these details",
    "Optional enhancement",
    "Set up new conversations",
)


class _BrowseError(Exception):
    pass


class _UnresolvableError(Exception):
    pass


class _MediaClass:
    DIRECTORY = "directory"
    MUSIC = "music"


class _MediaType:
    MUSIC = "music"


class _HomeAssistantView:
    pass


class _MediaSource:
    name: str | None = None

    def __init__(self, domain: str) -> None:
        self.domain = domain
        if self.name is None:
            self.name = domain


class _BrowseMediaSource:
    def __init__(
        self,
        *,
        domain: str,
        identifier: str | None,
        media_class: str,
        media_content_type: str,
        title: str,
        can_play: bool,
        can_expand: bool,
        thumbnail: str | None = None,
        children_media_class: str | None = None,
        children: list[Any] | None = None,
    ) -> None:
        self.domain = domain
        self.identifier = identifier
        self.media_content_id = f"media-source://{domain}"
        if identifier:
            self.media_content_id += f"/{identifier}"
        self.media_class = media_class
        self.media_content_type = media_content_type
        self.title = title
        self.can_play = can_play
        self.can_expand = can_expand
        self.thumbnail = thumbnail
        self.children_media_class = children_media_class
        self.children = children


@dataclass
class _MediaSourceItem:
    hass: Any
    domain: str | None
    identifier: str
    target_media_player: str | None


@dataclass
class _PlayMedia:
    url: str
    mime_type: str


@dataclass
class _ConfigEntry:
    data: dict[str, Any]


class _ConfigEntries:
    def __init__(self, entries: list[_ConfigEntry] | None = None) -> None:
        self._entries = entries or []

    def async_entries(self, domain: str) -> list[_ConfigEntry]:
        assert domain == "mammamiradio"
        return self._entries


class _Http:
    def __init__(self) -> None:
        self.views: list[Any] = []

    def register_view(self, view: Any) -> None:
        self.views.append(view)


class _Hass:
    def __init__(
        self,
        entries: list[_ConfigEntry] | None = None,
        session: Any = None,
    ) -> None:
        self.config_entries = _ConfigEntries(entries)
        self.data: dict[str, Any] = {}
        self.http = _Http()
        self.session: Any = session


def _install_homeassistant_stubs(monkeypatch: pytest.MonkeyPatch) -> None:
    modules = {
        "homeassistant": types.ModuleType("homeassistant"),
        "homeassistant.components": types.ModuleType("homeassistant.components"),
        "homeassistant.components.http": types.ModuleType("homeassistant.components.http"),
        "homeassistant.components.media_player": types.ModuleType("homeassistant.components.media_player"),
        "homeassistant.components.media_source": types.ModuleType("homeassistant.components.media_source"),
        "homeassistant.const": types.ModuleType("homeassistant.const"),
        "homeassistant.core": types.ModuleType("homeassistant.core"),
        "homeassistant.helpers": types.ModuleType("homeassistant.helpers"),
        "homeassistant.helpers.aiohttp_client": types.ModuleType("homeassistant.helpers.aiohttp_client"),
    }

    modules["homeassistant.components.http"].HomeAssistantView = _HomeAssistantView  # type: ignore[attr-defined]
    modules["homeassistant.components.media_player"].BrowseError = _BrowseError  # type: ignore[attr-defined]
    modules["homeassistant.components.media_player"].MediaClass = _MediaClass  # type: ignore[attr-defined]
    modules["homeassistant.components.media_player"].MediaType = _MediaType  # type: ignore[attr-defined]
    modules["homeassistant.components.media_source"].BrowseMediaSource = _BrowseMediaSource  # type: ignore[attr-defined]
    modules["homeassistant.components.media_source"].MediaSource = _MediaSource  # type: ignore[attr-defined]
    modules["homeassistant.components.media_source"].MediaSourceItem = _MediaSourceItem  # type: ignore[attr-defined]
    modules["homeassistant.components.media_source"].PlayMedia = _PlayMedia  # type: ignore[attr-defined]
    modules["homeassistant.components.media_source"].Unresolvable = _UnresolvableError  # type: ignore[attr-defined]
    modules["homeassistant.const"].CONF_HOST = "host"  # type: ignore[attr-defined]
    modules["homeassistant.const"].CONF_PORT = "port"  # type: ignore[attr-defined]
    modules["homeassistant.core"].HomeAssistant = object  # type: ignore[attr-defined]
    modules["homeassistant.helpers.aiohttp_client"].async_get_clientsession = lambda hass: hass.session  # type: ignore[attr-defined]

    for name, module in modules.items():
        monkeypatch.setitem(sys.modules, name, module)


def _load_media_source_module(monkeypatch: pytest.MonkeyPatch) -> types.ModuleType:
    _install_homeassistant_stubs(monkeypatch)

    package_name = f"_mammamiradio_media_source_test_{id(monkeypatch)}"
    package = types.ModuleType(package_name)
    package.__path__ = [str(COMPONENT)]
    monkeypatch.setitem(sys.modules, package_name, package)

    const_spec = importlib.util.spec_from_file_location(f"{package_name}.const", CONST)
    assert const_spec is not None
    const_module = importlib.util.module_from_spec(const_spec)
    monkeypatch.setitem(sys.modules, f"{package_name}.const", const_module)
    assert const_spec.loader is not None
    const_spec.loader.exec_module(const_module)

    source_spec = importlib.util.spec_from_file_location(f"{package_name}.media_source", MEDIA_SOURCE)
    assert source_spec is not None
    source_module = importlib.util.module_from_spec(source_spec)
    monkeypatch.setitem(sys.modules, f"{package_name}.media_source", source_module)
    assert source_spec.loader is not None
    source_spec.loader.exec_module(source_module)
    return source_module


def _item(module: types.ModuleType, identifier: str) -> Any:
    return module.MediaSourceItem(None, module.DOMAIN, identifier, None)


def test_async_get_media_source_registers_stream_proxy_once(monkeypatch: pytest.MonkeyPatch) -> None:
    module = _load_media_source_module(monkeypatch)
    hass = _Hass()

    source = asyncio.run(module.async_get_media_source(hass))
    asyncio.run(module.async_get_media_source(hass))

    assert source.domain == "mammamiradio"
    assert len(hass.http.views) == 1
    assert hass.http.views[0].url == "/api/mammamiradio/stream"
    assert hass.http.views[0].requires_auth is True
    head = asyncio.run(hass.http.views[0].head(None))
    assert head.content_type == "audio/mpeg"


def test_browse_and_resolve_live_stream_use_audio_mpeg_proxy(monkeypatch: pytest.MonkeyPatch) -> None:
    module = _load_media_source_module(monkeypatch)
    source = module.MammaRadioMediaSource(_Hass())

    root = asyncio.run(source.async_browse_media(_item(module, "")))
    child = root.children[0]
    live = asyncio.run(source.async_browse_media(_item(module, "live")))
    playable = asyncio.run(source.async_resolve_media(_item(module, "live")))

    assert root.media_content_id == "media-source://mammamiradio"
    assert root.title == "Mamma Mi Radio"
    assert child.media_content_id == "media-source://mammamiradio/live"
    assert child.title == "Mamma Mi Radio Live"
    assert child.can_play is True
    assert child.can_expand is False
    assert child.media_content_type == "audio/mpeg"
    assert live.media_content_type == "audio/mpeg"
    assert playable == _PlayMedia("/api/mammamiradio/stream", "audio/mpeg")


def test_stream_proxy_fetches_configured_entry_or_defaults(monkeypatch: pytest.MonkeyPatch) -> None:
    module = _load_media_source_module(monkeypatch)

    configured = module.MammaRadioMediaSource(_Hass([_ConfigEntry({"host": "radio.local", "port": 9000})]))
    fallback = module.MammaRadioMediaSource(_Hass())

    assert configured._stream_url() == "http://radio.local:9000/stream"
    assert fallback._stream_url() == "http://local-mammamiradio:8000/stream"


def test_invalid_media_identifiers_raise_home_assistant_contract_errors(monkeypatch: pytest.MonkeyPatch) -> None:
    module = _load_media_source_module(monkeypatch)
    source = module.MammaRadioMediaSource(_Hass())

    with pytest.raises(module.Unresolvable):
        asyncio.run(source.async_resolve_media(_item(module, "missing")))

    with pytest.raises(module.BrowseError):
        asyncio.run(source.async_browse_media(_item(module, "missing")))


def test_ha_docs_no_longer_defer_media_source() -> None:
    doc = DOC.read_text(encoding="utf-8")
    assert "media-source://mammamiradio/live" in doc
    assert "Home Assistant stream proxy" in doc
    assert "Follow Me Music" in doc
    assert "`media_source.py` (casting the stream to other HA speakers)" not in doc


def test_first_listen_funnel_documents_firsthand_stream_proof_then_privacy_choice() -> None:
    """First Listen must prove local audio before privacy; HA speakers stay optional."""
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    doc = DOC.read_text(encoding="utf-8")
    rendered_doc = " ".join(doc.split())

    section_start = readme.lower().index("## first listen")
    section_end = readme.find("\n## ", section_start + 3)
    first_listen = readme[section_start : section_end if section_end >= 0 else None]
    rendered_first_listen = " ".join(first_listen.split())
    lowered_first_listen = rendered_first_listen.lower()

    stream_proof = rendered_first_listen.index("`/stream?first_listen=1`")
    human_confirmation = rendered_first_listen.index("**I can hear it**")
    privacy_choice = rendered_first_listen.index("**Keep Home private**")
    assert stream_proof < human_confirmation < privacy_choice
    assert "**Start my station**" in rendered_first_listen
    assert "**I can't hear you**" in rendered_first_listen
    assert "**Set up AI and Home**" in rendered_first_listen
    assert "about 15 seconds" in first_listen
    assert "Start sound check" not in first_listen
    assert "Yes, I hear it" not in first_listen
    assert "current device" in lowered_first_listen or "device in front of you" in lowered_first_listen
    assert any(route in first_listen for route in ("Bluetooth", "AirPlay"))
    assert "**Preview my Home**" in rendered_first_listen
    assert "**Share these details**" in rendered_first_listen
    assert "**Let the hosts use daylight only**" in rendered_first_listen
    assert "only generic daylight and no usable weather" in rendered_first_listen
    assert "No HACS integration" in first_listen

    admin_default = first_listen.index("producer desk")
    admin_route = first_listen.index("`/admin`", admin_default)
    listener_seam = first_listen.index("`/listen` station page")
    assert admin_default < admin_route < listener_seam
    assert "**Listen to the station**" in first_listen
    assert "**Open station controls**" in first_listen
    assert "Open full listener" not in first_listen
    assert "preserves the audio already playing" in rendered_first_listen

    assert "This integration is optional" in doc
    assert "First Listen flow, `/listen` page, and `/stream` work without HACS" in rendered_doc
    assert "## Let the HACS integration own the media player (optional)" in doc
    hacs_install = doc.index("## Install the HACS integration for HA-native playback")
    speaker_heading = doc.index("## Optional: play it on a Home Assistant speaker")
    speaker_section = doc[speaker_heading:]
    assert "current device" in speaker_section
    assert "firsthand confirmation" in speaker_section
    assert hacs_install < speaker_heading


def _normalized_doc_text(text: str) -> str:
    """Collapse wrapping and typographic apostrophes the way a reader sees them."""
    return " ".join(text.replace("’", "'").split())


def _button_text(html: str, attribute: str, start: int = 0) -> str | None:
    """Text of the first button at or after ``start`` carrying ``attribute``."""
    tag = re.compile(rf"<button\b(?=[^>]*(?<![\w-]){re.escape(attribute)})[^>]*>([^<]+)</button>")
    match = tag.search(html, start)
    return " ".join(unescape(match.group(1)).split()) if match else None


def _first_listen_buttons(html: str) -> dict[str, str]:
    labels: dict[str, str] = {}
    for key, attribute in FIRST_LISTEN_BUTTONS.items():
        text = _button_text(html, attribute)
        assert text, f"admin.html has no First Listen button with {attribute}; update FIRST_LISTEN_BUTTONS"
        labels[key] = text
    # The header has another button with the same handler, so read the one on
    # the finish screen, after the listen button.
    finish = html.index(FIRST_LISTEN_BUTTONS["listen"])
    controls = _button_text(html, 'onclick="openFirstListenStation()"', finish)
    assert controls, "admin.html has no openFirstListenStation() button on the finish screen"
    labels["controls"] = controls
    return labels


def test_install_docs_name_the_current_first_listen_buttons() -> None:
    """Install docs quote First Listen's buttons exactly as admin.html renders them.

    Two First Listen changes shipped while these docs still named the old
    buttons, and a literal pin in this file kept agreeing with the stale docs.
    Reading the labels from the template makes the next rename fail here.
    """
    html = ADMIN_TEMPLATE.read_text(encoding="utf-8")
    labels = _first_listen_buttons(html)
    script_renamed = [labels[key] for key in FIRST_LISTEN_SCRIPT_SET if f"'{labels[key]}'" not in html]
    assert not script_renamed, (
        f"admin.html's script no longer sets these labels; rename the markup, script and docs together: "
        f"{script_renamed}"
    )
    for relative, keys in FIRST_LISTEN_INSTALL_DOCS.items():
        doc = _normalized_doc_text((ROOT / relative).read_text(encoding="utf-8"))
        missing = [labels[key] for key in keys if f"**{_normalized_doc_text(labels[key])}**" not in doc]
        assert not missing, f"{relative} does not name these First Listen buttons: {missing}"
        retired = [label for label in RETIRED_FIRST_LISTEN_LABELS if f"**{label}**" in doc]
        assert not retired, f"{relative} still names retired First Listen buttons: {retired}"


def test_install_docs_state_the_measured_first_listen_opening_length() -> None:
    """The opening length in the docs comes from the asset First Listen plays."""
    manifest = json.loads(SPOKEN_ASSETS.read_text(encoding="utf-8"))
    served = ADMIN_FIRST_LISTEN_SHOW_RELATIVE_PATH.as_posix()
    durations = [asset["duration_seconds"] for asset in manifest["assets"] if asset.get("path") == served]
    assert durations, f"spoken_assets.json has no duration for {served}"
    seconds = round(durations[0])
    for relative in ("README.md", "ha-addon/README.md", "ha-addon/mammamiradio/DOCS.md"):
        doc = _normalized_doc_text((ROOT / relative).read_text(encoding="utf-8"))
        assert f"about {seconds} seconds" in doc, f"{relative} does not give the {seconds}-second opening length"
        assert "27-second" not in doc, f"{relative} still describes the retired 27-second opening"
    readme = _normalized_doc_text((ROOT / "README.md").read_text(encoding="utf-8"))
    claimed = re.findall(r"(\d+)-second First Listen opening", readme)
    assert claimed, "README.md no longer states the First Listen opening length in its key table"
    assert {int(value) for value in claimed} == {seconds}, f"README.md claims {claimed}-second openings, not {seconds}"


def test_first_audio_docs_keep_the_self_contained_privacy_contract() -> None:
    """The new listening seam must not weaken the zero-key, private-first promise."""
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    rendered = " ".join(readme.split())

    assert "No AI key is required for your first listen" in readme
    assert "offline, attributed twelve-track starter collection" in rendered
    assert "no provider account or network music source is required" in rendered
    assert "**Host home context** choice is omitted and remains off" in rendered
    assert "MAMMAMIRADIO_HA_CONTEXT_ENABLED=true" in readme
    assert "Previewing does not publish the snapshot into host scripts or send it to an AI provider" in rendered
    assert "spoken text also goes to the configured voice service or Edge" in rendered
    assert "no account system, central service, or project-operated analytics upload" in rendered
    assert "Edge is keyless but still online" in rendered
    assert "If you explicitly choose a Home Assistant speaker" in rendered
    project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    assert f"This README describes Stable {project['project']['version']}." in rendered
    assert "v3 is not released yet" not in rendered
    assert "## Operator checks" in readme


def test_readme_separates_italian_hosts_from_the_default_broadcast_language() -> None:
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    opening = " ".join(readme.split("## ▶", 1)[0].split())

    assert "two Italian hosts" in opening
    assert "mostly in English" in opening
    assert "Italian radio show" not in opening


def test_readme_preserves_existing_home_use_alongside_fresh_install_privacy() -> None:
    """Keep the author's reported use, demo fixtures, and new-install grants distinct."""
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    section = readme.split("## Why it feels like radio", 1)[1].split("\n## ", 1)[0]
    rendered = " ".join(section.split())

    assert "I chose to share those details with the station" in rendered
    assert "public demos use invented data" in rendered
    assert "Existing home-aware stations already use broader household context" in rendered
    assert "Home context off under the default settings" in rendered
    assert "one unambiguous weather source" in rendered
    assert "temperature rounded to five-degree Celsius bands" in rendered
    assert "New installs cannot announce a finished timer or appliance" in rendered
    assert "Household-aware banter on existing home-aware stations" in readme


def test_optional_ha_playback_docs_keep_the_frozen_media_source_way_out() -> None:
    """HACS remains optional, but its room-playback route must stay actionable."""
    doc = DOC.read_text(encoding="utf-8")
    install_start = doc.index("## Install the HACS integration for HA-native playback")
    ownership_start = doc.index("## Let the HACS integration own the media player (optional)")
    speaker_start = doc.index("## Optional: play it on a Home Assistant speaker")
    speaker_end = doc.index("## How it works", speaker_start)
    install_section = doc[install_start:ownership_start]
    speaker_section = doc[speaker_start:speaker_end]

    assert "restart Home Assistant" in install_section
    assert install_start < ownership_start < speaker_start
    assert "Developer tools → Actions" in speaker_section
    assert "Play specified media" in speaker_section
    assert "physical `media_player`" in speaker_section
    assert "media-source://mammamiradio/live" in speaker_section
    assert "Media → Mamma Mi Radio → Mamma Mi Radio Live" in " ".join(speaker_section.split())
    assert "Confirm the room is audible yourself" in speaker_section
    assert "../troubleshooting.md#home-assistant-app" in speaker_section


# --- Stream-proxy view (MammaRadioStreamView.get) -------------------------------
#
# The proxy is the byte pipe between the add-on stream and HA speakers, so the
# project's audio-delivery rule applies: cover Normal, unavailable, and degraded.
# HA's real aiohttp web.StreamResponse needs a live transport to prepare(), so we
# swap a recording fake in for it and inject a fake client session.


class _FakeContent:
    def __init__(self, chunks: list[bytes]) -> None:
        self._chunks = chunks

    async def iter_chunked(self, _size: int) -> Any:
        for chunk in self._chunks:
            yield chunk


class _RaisingContent:
    """Yields one chunk, then drops like a client hanging up mid-stream."""

    async def iter_chunked(self, _size: int) -> Any:
        yield b"first"
        raise aiohttp.ClientError("client went away")


class _FakeUpstream:
    def __init__(
        self,
        *,
        status: int = 200,
        headers: dict[str, str] | None = None,
        content: Any = None,
    ) -> None:
        self.status = status
        self.headers = headers or {"Content-Type": "audio/mpeg"}
        self.content: Any = content if content is not None else _FakeContent([b"audio"])
        self.released = False

    def release(self) -> None:
        self.released = True


class _FakeSession:
    def __init__(self, *, upstream: Any = None, error: Exception | None = None) -> None:
        self._upstream = upstream
        self._error = error
        self.requested_url: str | None = None

    async def get(self, url: str, *, timeout: Any) -> Any:
        self.requested_url = url
        if self._error is not None:
            raise self._error
        return self._upstream


class _FakeStreamResponse:
    def __init__(self, headers: dict[str, str] | None = None) -> None:
        self.headers: dict[str, str] = dict(headers or {})
        self.prepared = False
        self.written: list[bytes] = []

    async def prepare(self, _request: Any) -> None:
        self.prepared = True

    async def write(self, data: bytes) -> None:
        self.written.append(data)


def _patch_stream_response(monkeypatch: pytest.MonkeyPatch, module: types.ModuleType) -> None:
    """Swap the recording fake in for aiohttp's StreamResponse (keeps real errors)."""
    fake_web = types.SimpleNamespace(
        StreamResponse=_FakeStreamResponse,
        Response=aiohttp_web.Response,
        HTTPBadGateway=aiohttp_web.HTTPBadGateway,
        Request=aiohttp_web.Request,
    )
    monkeypatch.setattr(module, "web", fake_web)


def _view(module: types.ModuleType, hass: _Hass) -> Any:
    return module.MammaRadioStreamView(module.MammaRadioMediaSource(hass))


def test_stream_proxy_get_streams_chunks_and_releases(monkeypatch: pytest.MonkeyPatch) -> None:
    """Scenario 1 (normal): chunks proxy through, headers pass, connection released."""
    module = _load_media_source_module(monkeypatch)
    _patch_stream_response(monkeypatch, module)
    upstream = _FakeUpstream(
        headers={"Content-Type": "audio/mpeg; bitrate=128"},
        content=_FakeContent([b"a", b"b", b"c"]),
    )
    session = _FakeSession(upstream=upstream)
    view = _view(module, _Hass(session=session))

    response = asyncio.run(view.get(object()))

    assert isinstance(response, _FakeStreamResponse)
    assert response.prepared is True
    assert response.written == [b"a", b"b", b"c"]
    assert response.headers["Content-Type"] == "audio/mpeg"  # params stripped
    assert response.headers["Cache-Control"] == "no-store"
    assert upstream.released is True
    assert session.requested_url == "http://local-mammamiradio:8000/stream"


def test_stream_proxy_get_bad_gateway_when_addon_unreachable(monkeypatch: pytest.MonkeyPatch) -> None:
    """Scenario 2 (unavailable): a connect failure surfaces a 502, not a hang."""
    module = _load_media_source_module(monkeypatch)
    _patch_stream_response(monkeypatch, module)
    session = _FakeSession(error=aiohttp.ClientConnectionError("refused"))
    view = _view(module, _Hass(session=session))

    with pytest.raises(aiohttp_web.HTTPBadGateway):
        asyncio.run(view.get(object()))


def test_stream_proxy_get_bad_gateway_on_upstream_error_status_and_releases(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Scenario 3 (degraded): an upstream 5xx becomes a 502 and still releases."""
    module = _load_media_source_module(monkeypatch)
    _patch_stream_response(monkeypatch, module)
    upstream = _FakeUpstream(status=503)
    session = _FakeSession(upstream=upstream)
    view = _view(module, _Hass(session=session))

    with pytest.raises(aiohttp_web.HTTPBadGateway):
        asyncio.run(view.get(object()))

    assert upstream.released is True


def test_stream_proxy_get_swallows_midstream_drop_and_releases(monkeypatch: pytest.MonkeyPatch) -> None:
    """A client/upstream drop mid-stream is swallowed; the connection still releases."""
    module = _load_media_source_module(monkeypatch)
    _patch_stream_response(monkeypatch, module)
    upstream = _FakeUpstream(content=_RaisingContent())
    session = _FakeSession(upstream=upstream)
    view = _view(module, _Hass(session=session))

    response = asyncio.run(view.get(object()))  # must not raise

    assert response.written == [b"first"]
    assert upstream.released is True
