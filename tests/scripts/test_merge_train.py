"""Decision guards for the merge train (scripts/merge-train.py)."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts" / "merge-train.py"
WORKFLOW = ROOT / ".github" / "workflows" / "merge-train.yml"
REPO = "owner/repo"
REQUIRED = ["quality", "pi-smoke"]


def _load():
    spec = importlib.util.spec_from_file_location("merge_train", SCRIPT)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    # dataclasses resolve their module through sys.modules.
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


train = _load()


def _pr(number, state, *, created, checks="green", labels=(), bot=False, draft=False, armed=True):
    return {
        "number": number,
        "created_at": created,
        "draft": draft,
        "auto_merge": {"merge_method": "squash"} if armed else None,
        "labels": [{"name": name} for name in labels],
        "user": {"type": "Bot" if bot else "User"},
        "mergeable_state": state,
        "head": {"sha": f"sha{number}"},
        "_checks": checks,
    }


class FakeGitHub:
    def __init__(
        self, prs, *, required=REQUIRED, statuses=None, details=None, extra_runs=0, classic=(), freeze_state="active"
    ):
        self.prs = {pr["number"]: pr for pr in prs}
        # State of the Dependabot workflow the release freeze disables.
        self.freeze_state = freeze_state
        # Check names required only by classic branch protection, not by a ruleset.
        self.classic = list(classic)
        # What GET pulls/N answers, when it differs from the listing (a label added in between).
        self.details = details or {}
        self.required = required
        self.statuses = statuses or []
        # Unrelated check runs listed before the required ones, to push them onto later pages.
        self.extra_runs = extra_runs
        self.writes: list[tuple[str, dict]] = []
        self.pages: list[int] = []

    def __call__(self, path, *, method="GET", fields=None):
        if method != "GET":
            self.writes.append((path, fields or {}))
            return {}
        if "/actions/workflows/" in path:
            return {"state": self.freeze_state}
        if path.endswith("/rules/branches/main"):
            checks = [{"context": name} for name in self.required]
            return [{"type": "required_status_checks", "parameters": {"required_status_checks": checks}}]
        if path.endswith("/branches/main"):
            contexts = {"contexts": self.classic} if self.classic else None
            return {"protection": {"required_status_checks": contexts}}
        page = int(path.rsplit("&page=", 1)[1]) if "&page=" in path else 1
        if "/pulls?" in path:
            self.pages.append(page)
            return _page(list(self.prs.values()), page)
        if "/pulls/" in path:
            number = int(path.rsplit("/", 1)[1])
            return self.details.get(number, self.prs[number])
        if "/status?" in path:
            return {"statuses": _page(self.statuses, page)}
        if "/check-runs" in path:
            sha = path.split("/commits/")[1].split("/")[0]
            pr = next(pr for pr in self.prs.values() if pr["head"]["sha"] == sha)
            noise = [_run(f"other-{n}", "green") for n in range(self.extra_runs)]
            runs = noise + [_run(name, pr["_checks"]) for name in self.required]
            return {"check_runs": _page(runs, page)}
        raise AssertionError(f"unexpected call {path}")


def _page(items, page):
    return items[(page - 1) * 100 : page * 100]


def _run(name, checks):
    if checks == "pending":
        return {"name": name, "status": "in_progress", "conclusion": None, "started_at": "t"}
    conclusion = "failure" if checks == "red" else "success"
    return {"name": name, "status": "completed", "conclusion": conclusion, "started_at": "t"}


def test_updates_only_the_oldest_behind_pr() -> None:
    api = FakeGitHub(
        [
            _pr(3, "behind", created="2026-12-03"),
            _pr(1, "behind", created="2026-12-01"),
            _pr(2, "behind", created="2026-12-02"),
        ]
    )
    decision = train.run(api, REPO, dry_run=False)
    assert (decision.action, decision.pr) == ("update", 1)
    assert api.writes == [(f"repos/{REPO}/pulls/1/update-branch", {"expected_head_sha": "sha1"})]


def test_waits_while_an_up_to_date_pr_is_still_running_its_checks() -> None:
    api = FakeGitHub(
        [_pr(1, "behind", created="2026-12-01"), _pr(2, "blocked", created="2026-12-02", checks="pending")]
    )
    decision = train.run(api, REPO, dry_run=False)
    assert (decision.action, decision.pr) == ("wait", 2)
    assert api.writes == []


@pytest.mark.parametrize("state", ["clean", "unstable", "has_hooks", "unknown"])
def test_waits_when_a_pr_is_landing_or_not_computed(state) -> None:
    api = FakeGitHub([_pr(1, state, created="2026-12-01"), _pr(2, "behind", created="2026-12-02")])
    decision = train.run(api, REPO, dry_run=False)
    assert decision.action == "wait"
    assert api.writes == []


def test_skips_stuck_prs_instead_of_stalling_the_train() -> None:
    api = FakeGitHub(
        [
            _pr(1, "dirty", created="2026-12-01"),
            _pr(2, "blocked", created="2026-12-02", checks="red"),
            _pr(3, "blocked", created="2026-12-03", checks="green"),
            _pr(4, "behind", created="2026-12-04", checks="red"),
            _pr(5, "behind", created="2026-12-05"),
        ]
    )
    decision = train.run(api, REPO, dry_run=False)
    assert (decision.action, decision.pr) == ("update", 5)
    assert [note.split(" ")[0] for note in decision.notes] == ["#1", "#2", "#3", "#4"]


def test_leaves_unarmed_draft_bot_and_held_prs_alone() -> None:
    api = FakeGitHub(
        [
            _pr(1, "behind", created="2026-12-01", armed=False),
            _pr(2, "behind", created="2026-12-02", draft=True),
            _pr(3, "behind", created="2026-12-03", bot=True),
            _pr(4, "behind", created="2026-12-04", labels=("hold",)),
            _pr(5, "behind", created="2026-12-05", labels=("manual-land",)),
            _pr(6, "behind", created="2026-12-06", labels=("skip-queue",)),
        ]
    )
    decision = train.run(api, REPO, dry_run=False)
    assert decision.action == "idle"
    assert api.writes == []


def _bot_pr(number, login, *, armed_by, **kwargs):
    """A bot's PR as GitHub returns it; armed_by is auto_merge.enabled_by, the account that armed it."""
    pr = _pr(number, "behind", bot=True, **kwargs)
    pr["user"]["login"] = login
    if pr["auto_merge"]:
        pr["auto_merge"]["enabled_by"] = armed_by
    return pr


PERSON = {"login": "maintainer", "type": "User"}
CAPY = {"login": "capy-ai[bot]", "type": "Bot"}
ANOTHER_BOT = {"login": "github-actions[bot]", "type": "Bot"}


def test_updates_a_capy_pr_that_a_person_armed() -> None:
    api = FakeGitHub(
        [
            _pr(2, "behind", created="2026-12-02"),
            _bot_pr(1, "capy-ai[bot]", armed_by=PERSON, created="2026-12-01"),
        ]
    )
    decision = train.run(api, REPO, dry_run=False)
    assert (decision.action, decision.pr) == ("update", 1)
    assert api.writes == [(f"repos/{REPO}/pulls/1/update-branch", {"expected_head_sha": "sha1"})]


def test_updates_a_capy_pr_that_capy_armed_itself() -> None:
    api = FakeGitHub(
        [
            _pr(2, "behind", created="2026-12-02"),
            _bot_pr(1, "capy-ai[bot]", armed_by=CAPY, created="2026-12-01"),
        ]
    )
    decision = train.run(api, REPO, dry_run=False)
    assert (decision.action, decision.pr) == ("update", 1)
    assert api.writes == [(f"repos/{REPO}/pulls/1/update-branch", {"expected_head_sha": "sha1"})]


@pytest.mark.parametrize(
    "armed_by",
    [
        ANOTHER_BOT,
        {"login": "no-type"},
        {},
        None,
        {"login": "capy-ai-lookalike[bot]", "type": "Bot"},
        {"login": "Capy-AI[bot]", "type": "Bot"},
        {"login": "capy-ai[bot]"},
        {"login": "capy-ai[bot]", "type": "Organization"},
    ],
    ids=[
        "another-bot",
        "unknown-account-type",
        "empty",
        "missing",
        "similar-login",
        "different-case",
        "capy-login-without-type",
        "capy-login-with-wrong-type",
    ],
)
def test_leaves_a_capy_pr_alone_when_neither_a_person_nor_capy_armed_it(armed_by) -> None:
    api = FakeGitHub([_bot_pr(1, "capy-ai[bot]", armed_by=armed_by, created="2026-12-01")])
    assert train.run(api, REPO, dry_run=False).action == "idle"
    assert api.writes == []


def test_leaves_a_capy_pr_alone_when_github_does_not_say_who_armed_it() -> None:
    pr = _bot_pr(1, "capy-ai[bot]", armed_by=PERSON, created="2026-12-01")
    del pr["auto_merge"]["enabled_by"]
    api = FakeGitHub([pr])
    assert train.run(api, REPO, dry_run=False).action == "idle"
    assert api.writes == []


@pytest.mark.parametrize(
    "held_back",
    [
        {"armed": False},
        {"draft": True},
        {"labels": ("hold",)},
        {"labels": ("manual-land",)},
        {"labels": ("skip-queue",)},
    ],
    ids=["not-armed", "draft", "hold", "manual-land", "skip-queue"],
)
def test_a_capy_pr_follows_the_same_limits_as_any_other(held_back) -> None:
    api = FakeGitHub([_bot_pr(1, "capy-ai[bot]", armed_by=PERSON, created="2026-12-01", **held_back)])
    assert train.run(api, REPO, dry_run=False).action == "idle"
    assert api.writes == []


@pytest.mark.parametrize(
    "head",
    [{"ref": "edge-release/abc1234"}, {"repo": {"full_name": "someone/fork"}}],
    ids=["edge-release", "fork"],
)
def test_a_capy_pr_from_an_edge_release_or_a_fork_is_left_alone(head) -> None:
    pr = _bot_pr(1, "capy-ai[bot]", armed_by=PERSON, created="2026-12-01")
    pr["head"].update(head)
    api = FakeGitHub([pr])
    assert train.run(api, REPO, dry_run=False).action == "idle"
    assert api.writes == []


@pytest.mark.parametrize(
    "held_back",
    [{"draft": True}, {"labels": ("hold",)}, {"labels": ("manual-land",)}, {"labels": ("skip-queue",)}],
    ids=["draft", "hold", "manual-land", "skip-queue"],
)
def test_a_capy_pr_that_capy_armed_follows_the_same_limits(held_back) -> None:
    api = FakeGitHub([_bot_pr(1, "capy-ai[bot]", armed_by=CAPY, created="2026-12-01", **held_back)])
    assert train.run(api, REPO, dry_run=False).action == "idle"
    assert api.writes == []


@pytest.mark.parametrize(
    "head",
    [{"ref": "edge-release/abc1234"}, {"repo": {"full_name": "someone/fork"}}],
    ids=["edge-release", "fork"],
)
def test_a_capy_pr_that_capy_armed_from_an_edge_release_or_a_fork_is_left_alone(head) -> None:
    pr = _bot_pr(1, "capy-ai[bot]", armed_by=CAPY, created="2026-12-01")
    pr["head"].update(head)
    api = FakeGitHub([pr])
    assert train.run(api, REPO, dry_run=False).action == "idle"
    assert api.writes == []


@pytest.mark.parametrize("login", ["dependabot[bot]", "github-actions[bot]", "capy-ai-lookalike[bot]"])
def test_leaves_every_other_bot_alone_even_when_a_person_armed_it(login) -> None:
    api = FakeGitHub([_bot_pr(1, login, armed_by=PERSON, created="2026-12-01")])
    assert train.run(api, REPO, dry_run=False).action == "idle"
    assert api.writes == []


@pytest.mark.parametrize("login", ["dependabot[bot]", "github-actions[bot]", "capy-ai-lookalike[bot]", "Capy-AI[bot]"])
def test_leaves_every_other_bot_alone_even_when_capy_armed_it(login) -> None:
    api = FakeGitHub([_bot_pr(1, login, armed_by=CAPY, created="2026-12-01")])
    assert train.run(api, REPO, dry_run=False).action == "idle"
    assert api.writes == []


@pytest.mark.parametrize(
    "author",
    [{"login": "capy-ai[bot]"}, {"login": "capy-ai[bot]", "type": "Organization"}],
    ids=["without-type", "wrong-type"],
)
def test_leaves_an_author_with_the_capy_login_but_not_its_account_type_alone(author) -> None:
    pr = _bot_pr(1, "capy-ai[bot]", armed_by=CAPY, created="2026-12-01")
    pr["user"] = author
    api = FakeGitHub([pr])
    assert train.run(api, REPO, dry_run=False).action == "idle"
    assert api.writes == []


@pytest.mark.parametrize("armed_by", [PERSON, CAPY], ids=["person", "capy"])
def test_a_capy_pr_that_another_bot_armed_again_is_not_updated(monkeypatch, armed_by) -> None:
    api = FakeGitHub([_bot_pr(1, "capy-ai[bot]", armed_by=armed_by, created="2026-12-01")])
    decision = train.decide(api, REPO)
    assert (decision.action, decision.pr) == ("update", 1)
    api.prs[1]["auto_merge"]["enabled_by"] = ANOTHER_BOT
    monkeypatch.setattr(train, "decide", lambda *_: decision)
    assert train.run(api, REPO, dry_run=False).action == "wait"
    assert api.writes == []


def test_dry_run_never_writes() -> None:
    api = FakeGitHub([_pr(1, "behind", created="2026-12-01")])
    decision = train.run(api, REPO, dry_run=True)
    assert (decision.action, decision.pr) == ("update", 1)
    assert api.writes == []


def test_missing_required_check_counts_as_pending_not_green() -> None:
    api = FakeGitHub([_pr(1, "blocked", created="2026-12-01")], required=REQUIRED)
    api.prs[1]["_checks"] = "green"
    original = api.__call__

    def only_quality(path, **kwargs):
        result = original(path, **kwargs)
        if "/check-runs" in path:
            result["check_runs"] = [run for run in result["check_runs"] if run["name"] == "quality"]
        return result

    assert train.checks_state(only_quality, REPO, "sha1", set(REQUIRED)) == "pending"


def test_refuses_to_judge_without_required_checks() -> None:
    api = FakeGitHub([_pr(1, "behind", created="2026-12-01")], required=[])
    with pytest.raises(RuntimeError):
        train.run(api, REPO, dry_run=False)
    assert api.writes == []


def test_main_stops_without_acting_on_a_github_error(monkeypatch, capsys) -> None:
    monkeypatch.setenv("GH_REPO", REPO)

    def broken(path, **kwargs):
        raise RuntimeError("gh api GET boom failed")

    monkeypatch.setattr(train, "gh_api", broken)
    assert train.main([]) == 1
    assert "stopped without acting" in capsys.readouterr().err


def test_workflow_is_off_by_default_and_never_runs_pr_code() -> None:
    workflow = yaml.safe_load(WORKFLOW.read_text())
    job = workflow["jobs"]["advance"]
    steps = {step.get("name", step.get("uses", "")): step for step in job["steps"]}
    assert steps["App token"]["if"] == "vars.MERGE_TRAIN == '1' && vars.MERGE_TRAIN_APP_ID != ''"
    run = steps["Advance the train"]["run"]
    assert "--dry-run" in run
    checkout = next(step for step in job["steps"] if str(step.get("uses", "")).startswith("actions/checkout@"))
    assert checkout["with"]["ref"] == "${{ github.event.repository.default_branch }}"
    assert checkout["with"]["persist-credentials"] is False
    # The workflow's own token stays read-only; writes need the App token.
    assert all(value in {"read"} for value in workflow["permissions"].values())
    assert workflow["concurrency"] == {"group": "merge-train", "cancel-in-progress": False}


def test_update_is_pinned_to_the_inspected_head(monkeypatch) -> None:
    api = FakeGitHub([_pr(1, "behind", created="2026-12-01")])
    train.run(api, REPO, dry_run=False)
    # GitHub refuses the update if the author pushes between this check and the write.
    assert api.writes == [(f"repos/{REPO}/pulls/1/update-branch", {"expected_head_sha": "sha1"})]


def test_a_push_after_the_decision_stops_the_update(monkeypatch) -> None:
    api = FakeGitHub([_pr(1, "behind", created="2026-12-01")])
    decision = train.decide(api, REPO)
    assert decision.head == "sha1"
    api.prs[1]["head"]["sha"] = "pushed-later"
    monkeypatch.setattr(train, "decide", lambda *_: decision)
    assert train.run(api, REPO, dry_run=False).action == "wait"
    assert api.writes == []


def test_a_release_freeze_stops_the_train() -> None:
    api = FakeGitHub([_pr(1, "behind", created="2026-12-01")], freeze_state="disabled_manually")
    decision = train.run(api, REPO, dry_run=False)
    assert decision.action == "idle" and "freeze" in decision.why
    assert api.writes == []


def test_a_freeze_that_starts_during_the_scan_stops_the_update(monkeypatch) -> None:
    api = FakeGitHub([_pr(1, "behind", created="2026-12-01")])
    decision = train.decide(api, REPO)
    api.freeze_state = "disabled_manually"
    monkeypatch.setattr(train, "decide", lambda *_: decision)
    assert train.run(api, REPO, dry_run=False).action == "idle"
    assert api.writes == []


def test_a_hold_added_after_the_decision_stops_the_update(monkeypatch) -> None:
    api = FakeGitHub([_pr(1, "behind", created="2026-12-01")])
    decision = train.decide(api, REPO)
    api.prs[1]["labels"] = [{"name": "hold"}]
    monkeypatch.setattr(train, "decide", lambda *_: decision)
    assert train.run(api, REPO, dry_run=False).action == "wait"
    assert api.writes == []


def test_edge_release_and_fork_prs_are_left_alone() -> None:
    edge = _pr(1, "behind", created="2026-12-01")
    edge["head"]["ref"] = "edge-release/abc1234"
    fork = _pr(2, "behind", created="2026-12-02")
    fork["head"]["repo"] = {"full_name": "someone/fork"}
    own = _pr(3, "behind", created="2026-12-03")
    own["head"]["repo"] = {"full_name": REPO}
    decision = train.run(FakeGitHub([edge, fork, own]), REPO, dry_run=True)
    assert (decision.action, decision.pr) == ("update", 3)


def test_a_failing_commit_status_beats_a_green_check_run_of_the_same_name() -> None:
    api = FakeGitHub(
        [_pr(1, "blocked", created="2026-12-01")],
        statuses=[{"context": "quality", "state": "failure"}],
    )
    assert train.checks_state(api, REPO, "sha1", set(REQUIRED)) == "red"


def test_mergeable_pr_with_a_red_required_check_does_not_hold_the_train() -> None:
    api = FakeGitHub([_pr(1, "unstable", created="2026-12-01", checks="red"), _pr(2, "behind", created="2026-12-02")])
    decision = train.run(api, REPO, dry_run=False)
    assert (decision.action, decision.pr) == ("update", 2)


def test_candidates_are_read_from_every_page() -> None:
    prs = [_pr(n, "behind", created=f"2026-11-{n:03d}", armed=False) for n in range(1, 151)]
    prs.append(_pr(151, "behind", created="2026-12-31"))
    api = FakeGitHub(prs)
    decision = train.run(api, REPO, dry_run=True)
    assert (decision.action, decision.pr) == ("update", 151)
    assert api.pages == [1, 2]


def test_required_checks_on_a_later_page_still_count() -> None:
    # 250 unrelated runs push the required ones to page 3: they must be read, so the
    # green-but-blocked PR is skipped and the behind PR behind it gets its turn.
    api = FakeGitHub(
        [_pr(1, "blocked", created="2026-12-01"), _pr(2, "behind", created="2026-12-02")],
        extra_runs=250,
    )
    decision = train.run(api, REPO, dry_run=True)
    assert (decision.action, decision.pr) == ("update", 2)


def test_a_listing_past_the_safety_limit_stops_the_train() -> None:
    prs = [_pr(n, "behind", created=f"2026-{n:06d}", armed=False) for n in range(1, train.MAX_PAGES * 100 + 1)]
    with pytest.raises(RuntimeError, match="partial list"):
        train.run(FakeGitHub(prs), REPO, dry_run=True)


def test_a_hold_label_added_after_listing_stops_the_update() -> None:
    listed = _pr(1, "behind", created="2026-12-01")
    refreshed = dict(listed, labels=[{"name": "hold"}])
    api = FakeGitHub([listed], details={1: refreshed})
    decision = train.run(api, REPO, dry_run=False)
    assert decision.action == "idle"
    assert api.writes == []


@pytest.mark.parametrize(
    "change",
    [{"draft": True}, {"auto_merge": None}, {"state": "closed"}, {"base": {"ref": "release"}}],
)
def test_the_refreshed_pr_must_still_be_eligible(change) -> None:
    listed = _pr(1, "behind", created="2026-12-01")
    api = FakeGitHub([listed], details={1: dict(listed, **change)})
    assert train.run(api, REPO, dry_run=False).action == "idle"
    assert api.writes == []


def test_checks_required_only_by_classic_protection_count() -> None:
    api = FakeGitHub([_pr(1, "blocked", created="2026-12-01")], required=[], classic=["quality"])
    assert train.required_contexts(api, REPO) == {"quality"}
    both = FakeGitHub([_pr(1, "blocked", created="2026-12-01")], required=["pi-smoke"], classic=["quality"])
    assert train.required_contexts(both, REPO) == {"quality", "pi-smoke"}


def test_classic_protection_checks_entries_count() -> None:
    class ChecksOnly(FakeGitHub):
        def __call__(self, path, *, method="GET", fields=None):
            if path.endswith("/branches/main") and "/rules/" not in path:
                return {"protection": {"required_status_checks": {"checks": [{"context": "pi-smoke", "app_id": 1}]}}}
            return super().__call__(path, method=method, fields=fields)

    assert train.required_contexts(ChecksOnly([], required=["quality"]), REPO) == {"quality", "pi-smoke"}


@pytest.mark.parametrize(
    ("older", "newer", "verdict"), [("failure", "success", "green"), ("success", "failure", "red")]
)
def test_only_the_newest_run_of_a_check_counts(older, newer, verdict) -> None:
    def runs(path, *, method="GET", fields=None):
        if "/check-runs" in path:
            return {
                "check_runs": [
                    {
                        "name": "quality",
                        "status": "completed",
                        "conclusion": newer,
                        "started_at": "2026-12-17T10:00:00Z",
                    },
                    {
                        "name": "quality",
                        "status": "completed",
                        "conclusion": older,
                        "started_at": "2026-12-17T09:00:00Z",
                    },
                ]
            }
        return {"statuses": []}

    assert train.checks_state(runs, REPO, "sha", {"quality"}) == verdict
