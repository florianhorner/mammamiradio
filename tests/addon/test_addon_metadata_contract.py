"""User-facing Home Assistant catalog claims for stable and Edge."""

from __future__ import annotations

import re
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
STABLE_CONFIG = ROOT / "ha-addon" / "mammamiradio" / "config.yaml"
EDGE_CONFIG = ROOT / "ha-addon" / "mammamiradio-edge" / "config.yaml"
STABLE_CHANGELOG = ROOT / "ha-addon" / "mammamiradio" / "CHANGELOG.md"


def _description(path: Path) -> str:
    config = yaml.safe_load(path.read_text(encoding="utf-8"))
    return str(config["description"])


def test_stable_catalog_lists_only_packaged_music_sources() -> None:
    description = _description(STABLE_CONFIG).casefold()
    assert "offline music collection" in description
    assert "jamendo" in description
    assert "live italian charts" not in description
    assert "youtube" not in description
    assert "yt-dlp" not in description
    assert "local file" not in description


def test_edge_catalog_describes_the_deliberate_release_pin() -> None:
    description = _description(EDGE_CONFIG).casefold()
    assert "deliberately cut" in description
    assert "may trail main" in description
    assert "always the latest" not in description


def _changelog_head(text: str) -> tuple[list[str], str]:
    """Split a changelog into what renders above its first ``## `` heading and that heading.

    The first list holds every non-blank line before the heading except one ``# Changelog``
    title, fenced code and any other ``# `` heading included, because all of it shows on
    the update page. The heading comes back with brackets and any date removed, or empty
    when there is none.
    """
    preamble: list[str] = []
    fence = ""
    title_seen = False
    for line in text.splitlines():
        marker = re.match(r"^ {0,3}(`{3,}|~{3,})", line)
        if fence:
            if marker and marker[1][0] == fence[0] and len(marker[1]) >= len(fence):
                fence = ""
        elif marker:
            fence = marker[1]
        else:
            heading = re.match(r"^ {0,3}##[ \t]+(\S+)", line)
            if heading:
                return preamble, heading[1].strip("[]")
            if not title_seen and re.fullmatch(r" {0,3}#[ \t]+Changelog[ \t]*", line):
                title_seen = True
                continue
        if line.strip():
            preamble.append(line.strip())
    return preamble, ""


def _assert_321_update_layout(changelog: str) -> None:
    """Keep the browser recovery tip visible before the 3.2.1 changes."""
    release = re.search(r"^## 3\.2\.1(?: - [^\n]+)?\n(.*?)(?=^## |\Z)", changelog, re.M | re.S)
    assert release, "Missing 3.2.1 update notes"
    parts = re.split(r"^### (.+)$", release[1], flags=re.M)
    assert parts[1::2] == ["Before you update", "What's new"]
    artwork, tip, changes = parts[::2]
    assert re.fullmatch(
        r"!\[[^\n\]]+\]\(https://raw\.githubusercontent\.com/florianhorner/mammamiradio/"
        r"1bdfa39c8c3e2ae3f19eb34e6f6ea91536265660/docs/release-assets/3\.2\.1\.webp\)",
        artwork.strip(),
    )
    assert re.search(r"\bbrowser\b.*?\bPause\b.*?\bListen\s+Now\b", tip, re.S)
    assert not re.search(r"\bListen\s+Now\b", changes)


def test_stable_changelog_opens_with_the_offered_version() -> None:
    """Home Assistant shows this file from main on the update page of the offered version.

    Anything above the offered version's heading, such as an Unreleased section, reads
    as part of that update even though the image does not contain it. Pending notes
    live only in the root CHANGELOG.md until the release cut copies them here.
    """
    offered = str(yaml.safe_load(STABLE_CONFIG.read_text(encoding="utf-8"))["version"])
    changelog = STABLE_CHANGELOG.read_text(encoding="utf-8")
    preamble, first = _changelog_head(changelog)
    fix = (
        "Keep pending notes in the root CHANGELOG.md under [Unreleased] and add them here "
        "only in the release cut, under the new version's heading."
    )
    assert first == offered, (
        f"The add-on changelog starts with '## {first or '<none>'}', but Home Assistant offers "
        f"{offered}, so the update page would promise changes that version does not contain. {fix}"
    )
    assert not preamble, (
        f"The add-on changelog has extra text above '## {offered}', which the update page shows "
        f"as part of that version: {preamble!r}. {fix}"
    )
    _assert_321_update_layout(changelog)


@pytest.mark.parametrize(
    ("text", "preamble", "heading"),
    [
        ("# Changelog\n\nDates.\n\n## [3.1.0] - 2026-12-10\n", ["Dates."], "3.1.0"),
        ("## Unreleased\n\n## 3.1.0\n", [], "Unreleased"),
        ("## [Unreleased]\n## 3.1.0\n", [], "Unreleased"),
        ("## 3.2.0\n## 3.1.0\n", [], "3.2.0"),
        ("# Changelog\r\n\r\n## 3.1.0 - d\r\n", [], "3.1.0"),
        ("# Changelog\n\n# Coming soon\n- x\n\n## 3.1.0\n", ["# Coming soon", "- x"], "3.1.0"),
        ("# Coming soon\n\n## 3.1.0\n", ["# Coming soon"], "3.1.0"),
        ("# Changelog\n# Changelog\n## 3.1.0\n", ["# Changelog"], "3.1.0"),
        ("##\t3.1.0\n", [], "3.1.0"),
        ("## 3.1.0-rc1\n", [], "3.1.0-rc1"),
        ("", [], ""),
        ("# Changelog\n\n### Pending\n- x\n\n## 3.1.0\n", ["### Pending", "- x"], "3.1.0"),
        ("**Unreleased**\n\n## 3.1.0\n", ["**Unreleased**"], "3.1.0"),
        ("~~~\n## 3.2.0\n~~~\n## 3.1.0\n", ["~~~", "## 3.2.0", "~~~"], "3.1.0"),
        ("```\n## 3.2.0\n", ["```", "## 3.2.0"], ""),
    ],
)
def test_changelog_head_reports_everything_above_the_first_release(
    text: str, preamble: list[str], heading: str
) -> None:
    assert _changelog_head(text) == (preamble, heading)
