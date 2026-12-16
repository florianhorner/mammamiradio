"""Every external GitHub Action and reusable workflow is pinned to a commit SHA."""

from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
_USES = re.compile(r"^\s*(?:-\s*)?uses:\s*['\"]?([^\s'\"#]+)", re.MULTILINE)
_PINNED = re.compile(r"@[0-9a-f]{40}$")


def _workflow_files() -> list[Path]:
    github = ROOT / ".github"
    return sorted(
        path
        for pattern in ("workflows/*.yml", "workflows/*.yaml", "actions/**/*.yml", "actions/**/*.yaml")
        for path in github.glob(pattern)
    )


def test_external_actions_are_pinned_to_a_commit_sha() -> None:
    files = _workflow_files()
    assert files, "no workflow files found"
    floating = [
        f"{path.relative_to(ROOT)}: {ref}"
        for path in files
        for ref in _USES.findall(path.read_text(encoding="utf-8"))
        if not ref.startswith(("./", "docker://")) and not _PINNED.search(ref)
    ]
    assert not floating, "pin these actions to a full commit SHA with a version comment:\n" + "\n".join(floating)
