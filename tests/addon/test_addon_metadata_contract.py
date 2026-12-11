"""User-facing Home Assistant catalog claims for stable and Edge."""

from __future__ import annotations

import re
from pathlib import Path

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


def _first_changelog_heading(text: str) -> str:
    """Return the first ``## `` heading outside fenced code, with brackets and date removed."""
    fence = ""
    for line in text.splitlines():
        marker = re.match(r"^ {0,3}(`{3,}|~{3,})", line)
        if fence:
            if marker and marker[1][0] == fence[0] and len(marker[1]) >= len(fence):
                fence = ""
            continue
        if marker:
            fence = marker[1]
            continue
        heading = re.match(r"^ {0,3}##[ \t]+(\S+)", line)
        if heading:
            return heading[1].strip("[]")
    return ""


def test_stable_changelog_opens_with_the_offered_version() -> None:
    """Home Assistant shows this file from main on the update page of the offered version.

    Anything above the offered version's heading, such as an Unreleased section, reads
    as part of that update even though the image does not contain it. Pending notes
    live only in the root CHANGELOG.md until the release cut copies them here.
    """
    offered = str(yaml.safe_load(STABLE_CONFIG.read_text(encoding="utf-8"))["version"])
    first = _first_changelog_heading(STABLE_CHANGELOG.read_text(encoding="utf-8"))
    assert first == offered, (
        f"The add-on changelog starts with '## {first or '<none>'}', but Home Assistant offers "
        f"{offered}, so the update page would promise changes that version does not contain. "
        "Keep pending notes in the root CHANGELOG.md under [Unreleased] and add them here "
        "only in the release cut, under the new version's heading."
    )


def test_first_changelog_heading_reads_past_fenced_examples() -> None:
    text = "# Changelog\n\n```\n## Unreleased\n```\n\n## [3.1.0] - 2026-12-10\n"
    assert _first_changelog_heading(text) == "3.1.0"
    assert _first_changelog_heading("## Unreleased\n\n## 3.1.0\n") == "Unreleased"
