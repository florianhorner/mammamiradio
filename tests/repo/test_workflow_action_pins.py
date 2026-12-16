"""Every external GitHub Action and reusable workflow is pinned to an immutable ref."""

from __future__ import annotations

import re
from collections.abc import Iterator
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]
_PINNED_ACTION = re.compile(r"@[0-9a-f]{40}$")
_PINNED_IMAGE = re.compile(r"@sha256:[0-9a-f]{64}$")


def _workflow_files() -> list[Path]:
    github = ROOT / ".github"
    return sorted(
        path
        for pattern in ("workflows/*.yml", "workflows/*.yaml", "actions/**/*.yml", "actions/**/*.yaml")
        for path in github.glob(pattern)
    )


def _uses_values(node: object) -> Iterator[str]:
    """Yield every ``uses`` value in a parsed workflow, at job or step level."""
    if isinstance(node, dict):
        for key, value in node.items():
            if key == "uses" and isinstance(value, str):
                yield value.strip()
            else:
                yield from _uses_values(value)
    elif isinstance(node, list):
        for item in node:
            yield from _uses_values(item)


def _is_pinned(ref: str) -> bool:
    if ref.startswith("./"):
        return True
    if ref.startswith("docker://"):
        return bool(_PINNED_IMAGE.search(ref))
    return bool(_PINNED_ACTION.search(ref))


def test_uses_values_are_read_from_parsed_yaml() -> None:
    parsed = yaml.safe_load(
        'jobs:\n  a:\n    steps:\n      - "uses": owner/action@v4\n  b:\n    uses: o/r/.github/workflows/w.yml@main\n'
    )
    assert sorted(_uses_values(parsed)) == ["o/r/.github/workflows/w.yml@main", "owner/action@v4"]


def test_pin_rule_rejects_floating_tags_and_images() -> None:
    assert _is_pinned("actions/checkout@" + "a" * 40)
    assert _is_pinned("./.github/actions/local")
    assert _is_pinned("docker://alpine@sha256:" + "b" * 64)
    assert not _is_pinned("actions/checkout@v7")
    assert not _is_pinned("hacs/action@main")
    assert not _is_pinned("docker://vendor/action:latest")


def test_external_actions_are_pinned_to_an_immutable_ref() -> None:
    files = _workflow_files()
    assert files, "no workflow files found"
    floating = [
        f"{path.relative_to(ROOT)}: {ref}"
        for path in files
        for ref in _uses_values(yaml.safe_load(path.read_text(encoding="utf-8")))
        if not _is_pinned(ref)
    ]
    assert not floating, (
        "pin these to a full commit SHA (actions) or an @sha256 digest (docker://), with a version comment:\n"
        + "\n".join(floating)
    )
