"""Guards for the Quality workflow permission boundary and lane split."""

from __future__ import annotations

import re
from pathlib import Path

import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]
WORKFLOW = REPO_ROOT / ".github" / "workflows" / "quality.yml"


def _workflow_text() -> str:
    return WORKFLOW.read_text()


def _job_block(text: str, job_name: str) -> str:
    match = re.search(rf"\n  {re.escape(job_name)}:\n((?:    .+\n|\n)*)", text)
    assert match, f"Could not locate `{job_name}:` job in quality.yml"
    return match.group(1)


def _workflow() -> dict:
    document = yaml.safe_load(_workflow_text())
    assert isinstance(document, dict)
    return document


def test_quality_workflow_cancels_superseded_pr_runs_and_serializes_main() -> None:
    concurrency = _workflow()["concurrency"]
    assert concurrency["group"] == "${{ github.workflow }}-${{ github.event.pull_request.number || github.ref }}"
    assert concurrency["cancel-in-progress"] == "${{ github.event_name == 'pull_request' }}"


def test_quality_workflow_pr_job_is_read_only() -> None:
    text = _workflow_text()
    top_permissions = re.search(r"^permissions:\n((?:  .+\n)*)", text, re.MULTILINE)
    assert top_permissions and "contents: read" in top_permissions.group(1)

    quality_block = _job_block(text, "quality")
    assert "contents: read" in quality_block
    assert "contents: write" not in quality_block
    assert "python scripts/coverage-ratchet.py check" not in quality_block


def test_quality_aggregator_requires_every_lane() -> None:
    quality = _workflow()["jobs"]["quality"]
    assert quality["if"] == "${{ always() && !cancelled() }}"
    assert quality["needs"] == ["changes", "lint", "types", "tests", "invariants", "browser-smoke", "media-report"]
    assert quality["timeout-minutes"] == 5
    assert _workflow()["jobs"]["test-shard"]["timeout-minutes"] == 30
    assert _workflow()["jobs"]["tests"]["timeout-minutes"] == 15
    assert _workflow()["jobs"]["browser-smoke"]["timeout-minutes"] == 15


def test_quality_aggregator_accepts_skipped_optional_lanes() -> None:
    quality_block = _job_block(_workflow_text(), "quality")
    assert "require_ok browser-smoke" in quality_block
    assert "require_ok media-report" in quality_block
    assert "require_success tests" in quality_block
    assert "require_success lint" in quality_block


def test_quality_path_gates_expensive_jobs() -> None:
    jobs = _workflow()["jobs"]
    assert jobs["browser-smoke"]["if"] == "needs.changes.outputs.browser == 'true'"
    assert jobs["media-report"]["if"] == "needs.changes.outputs.media == 'true'"
    assert jobs["browser-smoke"]["needs"] == ["changes"]
    assert jobs["media-report"]["needs"] == ["changes"]
    assert jobs["invariants"]["needs"] == ["changes"]
    assert "if: needs.changes.outputs.workflows == 'true'" in _job_block(_workflow_text(), "invariants")


def test_quality_workflow_fetches_history_for_pinned_audio_provenance() -> None:
    def checkout_fetch_depth(job_name: str) -> object:
        steps = _workflow()["jobs"][job_name]["steps"]
        checkout = next(step for step in steps if str(step.get("uses", "")).startswith("actions/checkout@"))
        return checkout.get("with", {}).get("fetch-depth")

    tests_block = _job_block(_workflow_text(), "test-shard")
    assert checkout_fetch_depth("media-report") == 0
    assert checkout_fetch_depth("invariants") == 0
    assert checkout_fetch_depth("test-shard") == 0
    assert "pinned in the provenance manifest" in tests_block


def _steps(job_name: str) -> list[dict]:
    return _workflow()["jobs"][job_name]["steps"]


def test_quality_lint_has_full_history_for_the_admin_standards_diff() -> None:
    # A private copy cannot fetch its own base branch without credentials, which
    # the checkout does not keep; the checkout itself must bring origin/<base>.
    checkout = next(step for step in _steps("lint") if str(step.get("uses", "")).startswith("actions/checkout@"))
    # Public repository: 1 (shallow, its own anonymous fetch works); any copy: 0.
    assert checkout["with"]["fetch-depth"] == "${{ github.repository == 'florianhorner/mammamiradio' && 1 || 0 }}"
    assert checkout["with"]["persist-credentials"] is False
    admin = next(step for step in _steps("lint") if step.get("name") == "Admin panel standards check")
    assert admin["run"] == "bash scripts/check-admin-standards.sh"


def test_quality_workflow_fetches_provenance_tags_in_copies_before_the_pack_is_read() -> None:
    for job_name in ("test-shard", "media-report"):
        steps = _steps(job_name)
        names = [step.get("name") for step in steps]
        fetch_index = names.index("Fetch pinned provenance tags")
        fetch = steps[fetch_index]
        # Skipped upstream, where the checkout already carries every tag; runs in
        # any other repository, including a copy whose name is not this one.
        assert fetch["if"] == "github.repository != 'florianhorner/mammamiradio'"
        assert fetch["run"] == "bash scripts/fetch-provenance-tags.sh"
        assert "continue-on-error" not in fetch
        checkout_index = next(
            index for index, step in enumerate(steps) if str(step.get("uses", "")).startswith("actions/checkout@")
        )
        first_python_step = next(
            index
            for index, step in enumerate(steps)
            if "pytest" in str(step.get("run", "")) or "media-proof" in str(step.get("run", ""))
        )
        assert checkout_index < fetch_index < first_python_step


def test_quality_workflow_scopes_write_to_main_ratchet_job() -> None:
    text = _workflow_text()
    quality_block = _job_block(text, "quality")
    tests_block = _job_block(text, "tests")
    ratchet_block = _job_block(text, "coverage-ratchet")

    assert text.count("contents: write") == 1
    assert "contents: write" in ratchet_block
    assert "contents: write" not in quality_block
    assert "contents: write" not in tests_block
    assert "needs: quality" in ratchet_block
    assert "github.ref == 'refs/heads/main'" in ratchet_block
    assert "github.event_name == 'push'" in ratchet_block
    assert "python scripts/coverage-ratchet.py update" in ratchet_block
    assert "git add .coverage-floors.json pyproject.toml" in ratchet_block


def test_quality_workflow_passes_coverage_snapshot_by_artifact() -> None:
    text = _workflow_text()
    tests_block = _job_block(text, "tests")
    ratchet_block = _job_block(text, "coverage-ratchet")

    shard_block = _job_block(text, "test-shard")

    assert "COVERAGE_RATCHET_SNAPSHOT: coverage-ratchet-current.json" in tests_block
    assert "COVERAGE_RATCHET_COMBINE_DIR: shards" in tests_block
    assert "COVERAGE_RATCHET_XDIST: auto" in shard_block
    assert "COVERAGE_RATCHET_JUNIT: pytest-results.xml" in shard_block
    assert "python scripts/coverage-ratchet.py shard" in shard_block
    assert "python scripts/coverage-ratchet.py check" in tests_block
    assert re.search(r"actions/upload-artifact@", tests_block) is not None
    assert "name: coverage-ratchet-current" in tests_block
    assert "name: Upload pytest results" in shard_block
    assert "if: always()" in shard_block
    assert "path: pytest-results.xml" in shard_block
    assert re.search(r"actions/download-artifact@", ratchet_block) is not None
    assert "name: coverage-ratchet-current" in ratchet_block
    assert "COVERAGE_RATCHET_INPUT: coverage-ratchet-current.json" in ratchet_block


def test_quality_lanes_use_shared_python_setup() -> None:
    jobs = _workflow()["jobs"]
    for name in ("lint", "types", "test-shard", "tests", "invariants", "browser-smoke", "media-report"):
        uses = [str(step.get("uses", "")) for step in jobs[name]["steps"]]
        assert "./.github/actions/setup-python-ci" in uses, f"{name} must use the shared Python CI setup"


def test_browser_smoke_caches_playwright_browsers() -> None:
    action = (REPO_ROOT / ".github" / "actions" / "setup-python-ci" / "action.yml").read_text()
    assert "cache-playwright" in action
    assert "hashFiles('.playwright-cli-version')" in action
    assert "actions/cache@0057852bfaa89a56745cba8c7296529d2fc39830" in action

    browser_block = _job_block(_workflow_text(), "browser-smoke")
    assert 'cache-playwright: "true"' in browser_block


def test_quality_workflow_uses_shared_deterministic_pre_lint() -> None:
    lint_block = _job_block(_workflow_text(), "lint")
    script = (REPO_ROOT / "scripts" / "pre-lint.sh").read_text()

    assert "Deterministic pre-lint" in lint_block
    assert "bash scripts/pre-lint.sh" in lint_block
    assert "koalaman/shellcheck@sha256:" in script
    assert "0.11.0" in script
    assert "scripts/*.sh" in script


def test_quality_workflow_emits_strict_media_proof_on_prs_and_main() -> None:
    media_block = _job_block(_workflow_text(), "media-report")

    assert "python scripts/media-proof.py --quick --output media-proof.json" in media_block
    assert "name: Upload strict media proof" in media_block
    assert "if: always()" in media_block
    assert "name: media-proof-quality-${{ github.sha }}" in media_block
    assert "path: media-proof.json" in media_block
    assert "if-no-files-found: error" in media_block


def test_quality_tests_run_as_shards_merged_by_the_tests_job() -> None:
    jobs = _workflow()["jobs"]
    shard = jobs["test-shard"]
    assert shard["strategy"]["matrix"]["shard"] == [1, 2, 3, 4]
    assert shard["strategy"]["fail-fast"] is False
    run_step = next(step for step in shard["steps"] if step.get("name") == "Tests for this shard")
    # The split size in the env must match the matrix, or files would be dropped.
    assert run_step["env"]["CI_TEST_SHARD"] == "${{ matrix.shard }}/4"
    assert run_step["env"]["CI_TEST_SHARD_MANIFEST"] == "shard-manifest.json"
    upload = next(step for step in shard["steps"] if step.get("name") == "Upload shard coverage data")
    assert upload["with"]["include-hidden-files"] is True
    assert upload["with"]["if-no-files-found"] == "error"
    assert "shard-manifest.json" in upload["with"]["path"]

    merge = jobs["tests"]
    assert merge["needs"] == ["test-shard"]
    names = [step.get("name") for step in merge["steps"]]
    verify = names.index("Shards covered the whole suite")
    gate = names.index("Coverage gate (merged shards + per-module floors)")
    assert verify < gate
    assert merge["steps"][verify]["run"] == "python -m tests.ci_shard verify shards/*/shard-manifest.json"
