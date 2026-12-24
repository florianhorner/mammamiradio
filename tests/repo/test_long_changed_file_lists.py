from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]


@pytest.mark.parametrize(
    ("script", "first", "last", "status", "expected"),
    [
        ("check-version-sync.sh", "ha-addon/mammamiradio/config.yaml", "", 1, "Version mismatch"),
        ("check-changelog-sync.sh", "pyproject.toml", "", 1, "requires staged CHANGELOG.md update"),
        ("check-changelog-sync.sh", "CHANGELOG.md\nha-addon/mammamiradio/CHANGELOG.md", "pyproject.toml", 0, ""),
        ("check-admin-standards.sh", "mammamiradio/web/templates/admin.html", "", 1, "no checked items"),
    ],
)
def test_checks_detect_early_matches_in_long_file_lists(
    tmp_path: Path, script: str, first: str, last: str, status: int, expected: str
) -> None:
    if script == "check-admin-standards.sh" and shutil.which("jq") is None:
        pytest.skip("the admin check needs jq")

    changed = tmp_path / "changed"
    changed.write_text(
        f"{first}\n"
        + "".join(f"docs/generated/example/long-changed-file-list/page-{i:06d}.md\n" for i in range(24_000))
        + f"{last}\n"
    )
    git = tmp_path / "git"
    git.write_text(
        """#!/usr/bin/env bash
case "$*" in
    diff*) cat "$TEST_CHANGED_PATHS" ;;
    'show :ha-addon/mammamiradio/config.yaml') echo 'version: 2.0.0' ;;
    'show :pyproject.toml') echo 'version = "2.0.0"' ;;
    'show :custom_components/mammamiradio/manifest.json') echo '{"version": "1.0.0"}' ;;
    'show HEAD:ha-addon/mammamiradio/config.yaml') echo 'version: 1.0.0' ;;
    'show HEAD:pyproject.toml') echo 'version = "1.0.0"' ;;
    *) exit 2 ;;
esac
"""
    )
    git.chmod(0o755)
    event = tmp_path / "event.json"
    event.write_text(json.dumps({"pull_request": {"body": "No checklist"}}))
    result = subprocess.run(
        ["bash", str(ROOT / "scripts" / script)],
        cwd=tmp_path,
        env={
            **os.environ,
            "PATH": f"{tmp_path}{os.pathsep}{os.environ['PATH']}",
            "TEST_CHANGED_PATHS": str(changed),
            "GITHUB_BASE_REF": "",
            "GITHUB_EVENT_PATH": str(event),
        },
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == status, result.stdout + result.stderr
    if expected:
        assert expected in result.stdout
