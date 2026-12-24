#!/usr/bin/env python3
"""Merge train: keep exactly one armed PR moving toward main at a time.

main requires branches to be up to date. Without a train, every merge makes
every other open PR "behind", each gets updated, and each restarts its full CI,
though only one of them can merge next. The train updates only the oldest
armed PR that is behind and leaves every other PR alone.

One pass, run on every push to main, on arming, and on a schedule:

1. Candidates: open, non-draft PRs into main with auto-merge armed, opened by
   a person, without the `hold`, `manual-land` or `skip-queue` label. A PR
   opened by capy-ai[bot] counts too, but only if a person or capy-ai[bot]
   itself armed it. All other bot PRs, Dependabot included, keep their own
   merge path. Oldest first.
2. If a candidate is already up to date and its required checks are still
   running, or it is ready to merge, that PR is in flight: do nothing.
3. Otherwise update the oldest candidate that is behind, has no conflict and
   no red required check, pinned to the head it inspected.

Candidates that are up to date but red, blocked on review threads, or in
conflict are skipped and reported: only their owner can move them, and they
must not hold up the PRs behind them.

Fail-closed: any GitHub error stops the pass without acting. A state GitHub
has not computed yet ("unknown") counts as in flight, so the next pass decides.

Usage: scripts/merge-train.py [--dry-run]   (needs gh, GH_TOKEN, GH_REPO)
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

BASE = "main"
SKIP_LABELS = {"hold", "manual-land", "skip-queue"}
# The one bot whose PRs the train may update, and only if a person or this bot
# itself armed them.
CAPY_LOGIN = "capy-ai[bot]"
# Safety limit for paginated listings (100 per page); beyond it the train stops instead of guessing.
MAX_PAGES = 50
# The release freeze (scripts/dependabot-window-hold.sh freeze) disables this
# workflow; while it is not active the train makes no update, so no armed PR is
# carried onto main during a release cut.
FREEZE_WORKFLOW = "dependabot-automerge.yml"
# Branches cut-edge-release.sh pushes: they land through the Edge lane, whose
# image-pin drift check (scripts/edge-select.sh) a plain branch update would skip.
EDGE_PREFIX = "edge-release/"
RED = {"failure", "timed_out", "cancelled", "action_required", "startup_failure", "stale", "error"}
# mergeable_state values that mean "up to date and GitHub would merge it now".
MERGEABLE = {"clean", "unstable", "has_hooks"}

GhApi = Callable[..., Any]


@dataclass
class Decision:
    action: str  # "update", "wait" or "idle"
    pr: int | None
    why: str
    notes: list[str] = field(default_factory=list)
    # The head whose state was judged; the update is pinned to it, so a push
    # after the decision makes GitHub refuse the update instead of moving an
    # uninspected head.
    head: str | None = None


def gh_api(path: str, *, method: str = "GET", fields: dict[str, str] | None = None) -> Any:
    command = ["gh", "api", "-X", method, path, "-H", "Accept: application/vnd.github+json"]
    for key, value in (fields or {}).items():
        command += ["-f", f"{key}={value}"]
    result = subprocess.run(command, capture_output=True, text=True, check=False)
    if result.returncode != 0:
        raise RuntimeError(f"gh api {method} {path} failed: {result.stderr.strip() or result.stdout.strip()}")
    return json.loads(result.stdout) if result.stdout.strip() else None


def required_contexts(api: GhApi, repo: str) -> set[str]:
    """Required check names from the rulesets AND classic branch protection.

    Both endpoints are readable with plain repository read access (no
    administration permission), and GitHub enforces the union of the two.
    """
    rules = api(f"repos/{repo}/rules/branches/{BASE}")
    contexts: set[str] = set()
    for rule in rules if isinstance(rules, list) else []:
        if rule.get("type") == "required_status_checks":
            for check in rule.get("parameters", {}).get("required_status_checks", []):
                contexts.add(check["context"])
    branch = api(f"repos/{repo}/branches/{BASE}") or {}
    classic = (branch.get("protection") or {}).get("required_status_checks") or {}
    contexts.update(classic.get("contexts") or [])
    contexts.update(check["context"] for check in classic.get("checks") or [])
    if not contexts:
        raise RuntimeError(f"no required status checks found on {BASE}; refusing to judge PRs without them")
    return contexts


def checks_state(api: GhApi, repo: str, sha: str, required: set[str]) -> str:
    """'green', 'pending' or 'red' for the required checks on one commit.

    A context can be reported both as a check run and as a commit status; every
    result for a required name must pass, as GitHub requires. For check runs
    only the newest run of each name counts (a re-run replaces the old one).
    """
    runs = _all_pages(api, f"repos/{repo}/commits/{sha}/check-runs?per_page=100", "check_runs")
    statuses = _all_pages(api, f"repos/{repo}/commits/{sha}/status?per_page=100", "statuses")
    results: dict[str, list[str]] = {}
    newest_run: dict[str, dict] = {}
    for run in runs:
        if run["name"] not in newest_run or (run.get("started_at") or "") >= (
            newest_run[run["name"]].get("started_at") or ""
        ):
            newest_run[run["name"]] = run
    for name, run in newest_run.items():
        if run["status"] != "completed":
            results.setdefault(name, []).append("pending")
        else:
            results.setdefault(name, []).append("red" if run.get("conclusion") in RED else "green")
    for status in statuses:
        state = status["state"]
        verdict = "green" if state == "success" else "pending" if state == "pending" else "red"
        results.setdefault(status["context"], []).append(verdict)

    verdicts = [verdict for name in required for verdict in results.get(name, ["pending"])]
    if "red" in verdicts:
        return "red"
    return "pending" if "pending" in verdicts else "green"


def _all_pages(api: GhApi, path: str, key: str | None = None) -> list[dict]:
    """Every item of a paginated listing; refuses to act on a partial one."""
    items: list[dict] = []
    for page in range(1, MAX_PAGES + 1):
        answer = api(f"{path}&page={page}")
        batch = answer if key is None else (answer or {}).get(key)
        if not isinstance(batch, list):
            raise RuntimeError(f"unexpected answer reading {path}")
        items.extend(batch)
        if len(batch) < 100:
            return items
    raise RuntimeError(f"{path} has more than {MAX_PAGES * 100} entries; refusing to act on a partial list")


def _is_capy(account: dict) -> bool:
    """True only for capy-ai[bot] itself: login and account type must both match."""
    return account.get("login") == CAPY_LOGIN and account.get("type") == "Bot"


def _author_may_ride(pr: dict) -> bool:
    """True for a person's PR, and for a capy-ai[bot] PR that a person or
    capy-ai[bot] itself armed.

    GitHub names who armed a PR in auto_merge.enabled_by. If that is missing or
    is any other account, the capy-ai[bot] PR is left alone.
    """
    author = pr["user"]
    if author.get("type") == "User":
        return True
    armed_by = (pr.get("auto_merge") or {}).get("enabled_by") or {}
    return _is_capy(author) and (armed_by.get("type") == "User" or _is_capy(armed_by))


def eligible(pr: dict, repo: str) -> bool:
    """An open, non-draft, armed PR into BASE from a branch of this repository,
    whose author may ride the train, not an Edge release and not held back."""
    labels = {label["name"] for label in pr.get("labels", [])}
    if pr.get("state", "open") != "open" or pr.get("base", {}).get("ref", BASE) != BASE:
        return False
    head = pr.get("head", {})
    if str(head.get("ref", "")).startswith(EDGE_PREFIX):
        return False
    # A fork's branch cannot be updated with this repository's App token.
    if (head.get("repo") or {}).get("full_name", repo) != repo:
        return False
    if pr.get("draft") or not pr.get("auto_merge"):
        return False
    return _author_may_ride(pr) and not labels & SKIP_LABELS


def candidates(api: GhApi, repo: str) -> list[dict]:
    pulls = _all_pages(api, f"repos/{repo}/pulls?state=open&base={BASE}&sort=created&direction=asc&per_page=100")
    chosen = [pr for pr in pulls if eligible(pr, repo)]
    return sorted(chosen, key=lambda pr: (pr["created_at"], pr["number"]))


def release_frozen(api: GhApi, repo: str) -> bool:
    workflow = api(f"repos/{repo}/actions/workflows/{FREEZE_WORKFLOW}") or {}
    return workflow.get("state") != "active"


def decide(api: GhApi, repo: str) -> Decision:
    if release_frozen(api, repo):
        return Decision("idle", None, "a release freeze is on; the train waits for the thaw")
    required = required_contexts(api, repo)
    queue = candidates(api, repo)
    if not queue:
        return Decision("idle", None, "no armed PR is waiting")

    notes: list[str] = []
    next_behind: dict | None = None
    for summary in queue:
        number = summary["number"]
        pr = api(f"repos/{repo}/pulls/{number}")
        if not eligible(pr, repo):
            notes.append(f"#{number} skipped: no longer armed, open and free of hold labels")
            continue
        state = pr["mergeable_state"]
        head = pr["head"]["sha"]
        if state == "unknown":
            return Decision("wait", number, f"#{number}: GitHub has not computed its merge state yet", notes)
        if state == "dirty":
            notes.append(f"#{number} skipped: merge conflict, its owner must resolve it")
            continue
        if state == "behind":
            if checks_state(api, repo, head, required) == "red":
                notes.append(f"#{number} skipped: a required check is red on its head; fix it before it can ride")
                continue
            if next_behind is None:
                next_behind = pr
            continue
        if state in MERGEABLE:
            if checks_state(api, repo, head, required) == "red":
                notes.append(f"#{number} skipped: up to date but a required check is red")
                continue
            return Decision("wait", number, f"#{number} is up to date and mergeable; auto-merge is landing it", notes)
        # "blocked": up to date, but something required is not satisfied yet.
        checks = checks_state(api, repo, head, required)
        if checks == "pending":
            return Decision("wait", number, f"#{number} is up to date and its required checks are running", notes)
        if checks == "red":
            notes.append(f"#{number} skipped: up to date but a required check is red")
        else:
            notes.append(f"#{number} skipped: checks green but still blocked (review threads or approvals)")

    if next_behind is None:
        return Decision("idle", None, "no armed PR can move without its owner", notes)
    number = next_behind["number"]
    return Decision(
        "update", number, f"#{number} is the oldest armed PR behind {BASE}", notes, next_behind["head"]["sha"]
    )


def run(api: GhApi, repo: str, *, dry_run: bool) -> Decision:
    decision = decide(api, repo)
    if decision.action == "update" and not dry_run:
        if not decision.head:
            raise RuntimeError(f"no inspected head recorded for #{decision.pr}")
        # Recheck right before writing: the scan after choosing this PR takes
        # time, and a freeze, hold label or disarm in between must still win.
        if release_frozen(api, repo):
            return Decision("idle", None, "a release freeze started; no update made", decision.notes)
        current = api(f"repos/{repo}/pulls/{decision.pr}")
        if not eligible(current, repo) or current["head"]["sha"] != decision.head:
            return Decision(
                "wait", decision.pr, f"#{decision.pr} changed while the train looked; next pass decides", decision.notes
            )
        api(
            f"repos/{repo}/pulls/{decision.pr}/update-branch",
            method="PUT",
            fields={"expected_head_sha": decision.head},
        )
    return decision


def main(argv: list[str]) -> int:
    dry_run = "--dry-run" in argv
    repo = os.environ.get("GH_REPO", "").strip()
    if not repo:
        print("merge-train: GH_REPO is not set", file=sys.stderr)
        return 2
    try:
        decision = run(gh_api, repo, dry_run=dry_run)
    except (RuntimeError, KeyError, TypeError, ValueError) as exc:
        print(f"merge-train: stopped without acting: {exc}", file=sys.stderr)
        return 1
    verb = {"update": "would update" if dry_run else "updated", "wait": "waiting on", "idle": "idle"}
    target = f" #{decision.pr}" if decision.pr else ""
    print(f"merge-train: {verb[decision.action]}{target}: {decision.why}")
    for note in decision.notes:
        print(f"  - {note}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
