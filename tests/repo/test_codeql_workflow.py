"""Guards for the CodeQL workflow that pull requests to main depend on.

The rules for ``main`` hold back a pull request without a CodeQL result. A
trigger or condition that skips some pull requests leaves them waiting for a
result that never comes.
"""

from __future__ import annotations

from pathlib import Path

import yaml

GITHUB = Path(__file__).resolve().parents[2] / ".github"
DOCUMENT = yaml.safe_load((GITHUB / "workflows" / "codeql.yml").read_text(encoding="utf-8"))
TRIGGERS = DOCUMENT[True]  # an unquoted `on:` parses as the boolean True
JOB = DOCUMENT["jobs"]["analyze"]


def _step_inputs(action: str) -> dict:
    [step] = [step for step in JOB["steps"] if step.get("uses", "").startswith(f"{action}@")]
    return step["with"]


def test_no_pull_request_to_main_is_skipped() -> None:
    assert TRIGGERS["pull_request"] == {"branches": ["main"]}, "a path or type filter leaves pull requests unscanned"
    assert JOB["if"] == "github.repository == 'florianhorner/mammamiradio'", "a further condition could skip forks"
    assert all(set(step) == {"uses", "with"} for step in JOB["steps"]), "a condition on a step could skip the upload"
    assert "continue-on-error" not in JOB, "a scan that failed must not look finished"


def test_main_is_scanned_on_every_push_and_on_a_schedule() -> None:
    assert TRIGGERS["push"] == {"branches": ["main"]}
    assert TRIGGERS["schedule"]
    assert "github.run_id" in DOCUMENT["concurrency"]["group"], "pushes to main must not cancel each other's scan"


def test_code_from_a_fork_gets_no_extra_rights() -> None:
    assert set(TRIGGERS) == {"push", "pull_request", "schedule"}, "pull_request_target would hand forks a write token"
    assert JOB["permissions"] == {"contents": "read", "security-events": "write"}
    assert _step_inputs("actions/checkout") == {"persist-credentials": False}


def test_every_language_is_scanned_with_the_default_queries() -> None:
    assert JOB["strategy"]["matrix"] == {"language": ["actions", "javascript-typescript", "python"]}
    assert _step_inputs("github/codeql-action/init") == {"languages": "${{ matrix.language }}", "build-mode": "none"}
    assert _step_inputs("github/codeql-action/analyze") == {"category": "/language:${{ matrix.language }}"}


def test_dependabot_updates_the_codeql_steps_together() -> None:
    # Dependabot opens one pull request per pinned path, and the analyze step
    # refuses to run after an init step of another version.
    updates = yaml.safe_load((GITHUB / "dependabot.yml").read_text(encoding="utf-8"))["updates"]
    [actions] = [update for update in updates if update["package-ecosystem"] == "github-actions"]
    assert actions["groups"]["codeql-action"] == {"patterns": ["github/codeql-action*"]}
