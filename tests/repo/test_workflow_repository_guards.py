"""Guards that keep scheduled and publishing jobs in ``florianhorner/mammamiradio``.

A fork, or any other copy of this repository, carries the same workflow files.
Some jobs act for this repository only: they push to its image names, commit to
its ``main``, deploy its Pages site, file its issues or run on its schedule. In
a copy they would do the same against the copy, or against the names this
repository publishes under.

Two rules are checked on the parsed workflow files:

1. Every job of a workflow with a ``schedule`` trigger carries the repository
   guard.
2. Every job whose declared permissions grant ``write`` on any scope carries
   it. One case is left out: ``pull-requests: write`` in a workflow triggered
   only by ``pull_request``, where it reaches that pull request and nothing
   else.

A job may be listed in ``EXEMPT`` with the reason instead.

The guard must be a top-level ``&&`` term of the job's ``if:``. A guard inside
an ``||`` alternative, or inside parentheses, does not count.

Rule 2 reads declared permissions only. A job that declares none at workflow or
job level runs with the repository's default token rights, which this file
cannot read, so a third check requires every job to declare them.

The guard names the repository literally. After a rename or transfer every
guarded job is skipped without failing, so ``GUARD`` and the workflows have to
change together with the repository name. The same goes for the default URL in
``scripts/fetch-provenance-tags.sh``, the lint job's checkout depth, the
negated condition of the "Fetch pinned provenance tags" steps and the condition
of the "Audio-pack provenance tags on the base repository" step in
``quality.yml``.
"""

from __future__ import annotations

from pathlib import Path

import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]
WORKFLOWS = REPO_ROOT / ".github" / "workflows"

GUARD = "github.repository == 'florianhorner/mammamiradio'"

# (workflow file, job) -> why a scheduled or write-scoped job may run in a copy.
EXEMPT = {
    ("docker.yml", "build-and-push"): "publishes ghcr.io/<the running repository>, never this repository's image name",
    ("changelog-dates.yml", "audit"): (
        "read-only, and tests/scripts/test_check_changelog_dates.py forbids any condition on the job "
        "so the audit cannot be switched off quietly; a copy still runs it on schedule"
    ),
}


def _documents() -> dict[str, dict]:
    paths = sorted([*WORKFLOWS.glob("*.yml"), *WORKFLOWS.glob("*.yaml")])
    return {path.name: yaml.safe_load(path.read_text(encoding="utf-8")) for path in paths}


def _triggers(document: dict) -> set[str]:
    on = document.get(True, document.get("on"))  # an unquoted `on:` parses as the boolean True
    assert on, "workflow without an `on:` block"
    if isinstance(on, str):
        return {on}
    return set(on)


def _split_top_level(expression: str, operator: str) -> list[str]:
    """Split on ``operator`` outside parentheses and outside single-quoted strings."""
    parts, depth, quoted, start, index = [], 0, False, 0, 0
    while index < len(expression):
        char = expression[index]
        if char == "'":
            quoted = not quoted
        elif not quoted and char == "(":
            depth += 1
        elif not quoted and char == ")":
            depth -= 1
        elif not quoted and depth == 0 and expression.startswith(operator, index):
            parts.append(expression[start:index])
            index += len(operator)
            start = index
            continue
        index += 1
    parts.append(expression[start:])
    return [" ".join(part.split()) for part in parts]


def _is_guarded(condition: object) -> bool:
    text = " ".join(str(condition or "").split())
    if text.startswith("${{") and text.endswith("}}"):
        text = text[3:-2].strip()
    if len(_split_top_level(text, "||")) != 1:
        return False
    return GUARD in _split_top_level(text, "&&")


def _write_scopes(document: dict, job: dict) -> list[str]:
    declared = job.get("permissions", document.get("permissions"))
    if declared == "write-all":
        return ["write-all"]
    if not isinstance(declared, dict):
        return []
    scopes = [scope for scope, level in declared.items() if level == "write"]
    if _triggers(document) <= {"pull_request"}:
        scopes = [scope for scope in scopes if scope != "pull-requests"]
    return scopes


def test_guard_parser_accepts_only_a_top_level_and_term() -> None:
    assert _is_guarded(GUARD)
    assert _is_guarded(f"vars.LAND_QUEUE != '0' && {GUARD}")
    assert _is_guarded(f"{GUARD} && github.event_name != 'pull_request_target'")
    assert _is_guarded(f"${{{{ always() && {GUARD} }}}}")
    assert _is_guarded(f"{GUARD} && (github.event_name == 'push' || github.event_name == 'schedule')")

    assert not _is_guarded("")
    assert not _is_guarded("github.ref == 'refs/heads/main'")
    assert not _is_guarded(f"{GUARD} || github.event_name == 'workflow_dispatch'")
    assert not _is_guarded(f"github.ref == 'refs/heads/main' && ({GUARD} || always())")
    assert not _is_guarded(f"github.event.head_commit.message == '{GUARD}'")
    assert not _is_guarded("github.repository == 'florianhorner/mammamiradio-fork'")


def test_write_scope_rule_reads_every_scope() -> None:
    push_workflow = {True: {"push": None}}
    pr_workflow = {True: {"pull_request": None}}
    mixed_workflow = {True: {"pull_request": None, "workflow_dispatch": None}}

    assert _write_scopes(push_workflow, {"permissions": {"contents": "read", "id-token": "write"}}) == ["id-token"]
    assert _write_scopes(push_workflow, {"permissions": {"actions": "write"}}) == ["actions"]
    assert _write_scopes(push_workflow, {"permissions": "write-all"}) == ["write-all"]
    assert _write_scopes({**push_workflow, "permissions": {"deployments": "write"}}, {}) == ["deployments"]
    assert _write_scopes(push_workflow, {"permissions": {"contents": "read"}}) == []
    assert _write_scopes(push_workflow, {"permissions": "read-all"}) == []

    assert _write_scopes(pr_workflow, {"permissions": {"pull-requests": "write"}}) == []
    assert _write_scopes(pr_workflow, {"permissions": {"pull-requests": "write", "contents": "write"}}) == ["contents"]
    assert _write_scopes(mixed_workflow, {"permissions": {"pull-requests": "write"}}) == ["pull-requests"]
    assert _write_scopes(push_workflow, {"permissions": {"pull-requests": "write"}}) == ["pull-requests"]


def test_every_job_of_a_scheduled_workflow_is_guarded() -> None:
    unguarded = [
        f"{name}:{job_name}"
        for name, document in _documents().items()
        if "schedule" in _triggers(document)
        for job_name, job in document["jobs"].items()
        if (name, job_name) not in EXEMPT and not _is_guarded(job.get("if"))
    ]
    assert not unguarded, (
        f"scheduled jobs without `{GUARD}` as a top-level && term of `if:`: {unguarded}. "
        "A copy of this repository would run them on its own schedule. "
        "Add the guard, or list the job in EXEMPT with the reason it may run in a copy."
    )


def test_every_write_scoped_job_is_guarded_or_exempt() -> None:
    unguarded = []
    for name, document in _documents().items():
        for job_name, job in document["jobs"].items():
            scopes = _write_scopes(document, job)
            if scopes and (name, job_name) not in EXEMPT and not _is_guarded(job.get("if")):
                unguarded.append(f"{name}:{job_name} (write: {', '.join(scopes)})")
    assert not unguarded, (
        f"jobs with a write scope and without `{GUARD}` as a top-level && term of `if:`: {unguarded}. "
        "Add the guard, or list the job in EXEMPT with the reason it may run in a copy."
    )


def test_exemptions_name_jobs_that_still_need_one() -> None:
    documents = _documents()
    for (name, job_name), reason in EXEMPT.items():
        document = documents[name]
        job = document["jobs"][job_name]
        in_scope = "schedule" in _triggers(document) or _write_scopes(document, job)
        assert in_scope, f"{name}:{job_name} is neither scheduled nor write-scoped; drop the exemption"
        assert not _is_guarded(job.get("if")), f"{name}:{job_name} is guarded; drop the exemption"
        assert len(reason) >= 20, f"{name}:{job_name} needs a real reason"


def test_the_exempt_image_job_publishes_under_the_running_repository() -> None:
    # The exemption for docker.yml holds only while the image name follows the
    # repository the workflow runs in. A fixed name would publish from a copy.
    document = _documents()["docker.yml"]
    assert document["env"]["IMAGE_NAME"] == "${{ github.repository }}"


def test_addon_build_never_finishes_green_without_its_push_job() -> None:
    # scripts/edge-select.sh reads a successful run as "both images were
    # pushed". If only `push` were guarded, a copy would finish green with the
    # push skipped. The guard on the root job skips the whole run instead.
    jobs = _documents()["addon-build.yml"]["jobs"]
    assert _is_guarded(jobs["validate"]["if"]), "the root job must skip the whole run in a copy"
    assert jobs["push"]["if"] == GUARD, (
        "push must carry the repository guard and nothing else: any further term could skip the push "
        "in this repository while the run still finishes green"
    )

    def needs_of(job_name: str) -> list[str]:
        needs = jobs[job_name].get("needs", [])
        return [needs] if isinstance(needs, str) else list(needs)

    def reaches_validate(job_name: str, seen: frozenset[str] = frozenset()) -> bool:
        if job_name == "validate":
            return True
        return any(reaches_validate(parent, seen | {job_name}) for parent in needs_of(job_name) if parent not in seen)

    for job_name, job in jobs.items():
        if job_name == "validate":
            continue
        assert reaches_validate(job_name), (
            f"addon-build.yml:{job_name} does not depend on validate and would run when validate is skipped"
        )
        assert "if" not in job or job_name == "push", (
            f"addon-build.yml:{job_name} has its own `if:`; a condition such as always() would run it "
            "although validate was skipped"
        )


def test_every_job_declares_its_permissions() -> None:
    undeclared = [
        f"{name}:{job_name}"
        for name, document in _documents().items()
        for job_name, job in document["jobs"].items()
        if "permissions" not in document and "permissions" not in job
    ]
    assert not undeclared, (
        f"jobs with no `permissions:` at workflow or job level: {undeclared}. "
        "They run with the repository's default token rights, which the write-scope rule above cannot see."
    )
