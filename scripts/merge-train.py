#!/usr/bin/env python3
"""Merge train: keep exactly one armed PR moving toward main at a time.

main requires branches to be up to date. Without a train, every merge makes
every other open PR "behind", each gets updated, and each restarts its full CI,
though only one of them can merge next. The train updates only the oldest
armed PR that is behind and leaves every other PR alone.

One pass, run on every push to main, on arming, and on a schedule:

1. Candidates: open, non-draft PRs into main with auto-merge armed, opened by
   a person (bot and Dependabot PRs keep their own merge path), without the
   `hold`, `manual-land` or `skip-queue` label. Oldest first.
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
RED = {"failure", "timed_out", "cancelled", "action_required", "startup_failure", "stale"}
# mergeable_state values that mean "up to date and GitHub would merge it now".
MERGEABLE = {"clean", "unstable", "has_hooks"}

GhApi = Callable[..., Any]


@dataclass
class Decision:
    action: str  # "update", "wait" or "idle"
    pr: int | None
    why: str
    notes: list[str] = field(default_factory=list)


def gh_api(path: str, *, method: str = "GET", fields: dict[str, str] | None = None) -> Any:
    command = ["gh", "api", "-X", method, path, "-H", "Accept: application/vnd.github+json"]
    for key, value in (fields or {}).items():
        command += ["-f", f"{key}={value}"]
    result = subprocess.run(command, capture_output=True, text=True, check=False)
    if result.returncode != 0:
        raise RuntimeError(f"gh api {method} {path} failed: {result.stderr.strip() or result.stdout.strip()}")
    return json.loads(result.stdout) if result.stdout.strip() else None


def required_contexts(api: GhApi, repo: str) -> set[str]:
    rules = api(f"repos/{repo}/rules/branches/{BASE}")
    contexts: set[str] = set()
    for rule in rules if isinstance(rules, list) else []:
        if rule.get("type") == "required_status_checks":
            for check in rule.get("parameters", {}).get("required_status_checks", []):
                contexts.add(check["context"])
    if not contexts:
        raise RuntimeError(f"no required status checks found on {BASE}; refusing to judge PRs without them")
    return contexts


def checks_state(api: GhApi, repo: str, sha: str, required: set[str]) -> str:
    """'green', 'pending' or 'red' for the required checks on one commit."""
    runs = api(f"repos/{repo}/commits/{sha}/check-runs?per_page=100")
    statuses = api(f"repos/{repo}/commits/{sha}/status")
    latest: dict[str, tuple[str, str | None]] = {}
    for run in sorted(runs.get("check_runs", []), key=lambda r: r.get("started_at") or ""):
        latest[run["name"]] = (run["status"], run.get("conclusion"))
    for status in statuses.get("statuses", []):
        state = status["state"]
        latest.setdefault(
            status["context"],
            ("completed" if state != "pending" else "in_progress", "success" if state == "success" else state),
        )
    seen_pending = False
    for name in required:
        if name not in latest:
            seen_pending = True
            continue
        status, conclusion = latest[name]
        if status != "completed":
            seen_pending = True
        elif conclusion in RED or conclusion in {"error", "failure"}:
            return "red"
    return "pending" if seen_pending else "green"


def candidates(api: GhApi, repo: str) -> list[dict]:
    pulls = api(f"repos/{repo}/pulls?state=open&base={BASE}&sort=created&direction=asc&per_page=100")
    chosen = []
    for pr in pulls if isinstance(pulls, list) else []:
        labels = {label["name"] for label in pr.get("labels", [])}
        if pr.get("draft") or not pr.get("auto_merge"):
            continue
        if pr["user"].get("type") == "Bot" or labels & SKIP_LABELS:
            continue
        chosen.append(pr)
    return sorted(chosen, key=lambda pr: (pr["created_at"], pr["number"]))


def decide(api: GhApi, repo: str) -> Decision:
    required = required_contexts(api, repo)
    queue = candidates(api, repo)
    if not queue:
        return Decision("idle", None, "no armed PR is waiting")

    notes: list[str] = []
    next_behind: dict | None = None
    for summary in queue:
        number = summary["number"]
        pr = api(f"repos/{repo}/pulls/{number}")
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
    return Decision("update", number, f"#{number} is the oldest armed PR behind {BASE}", notes)


def run(api: GhApi, repo: str, *, dry_run: bool) -> Decision:
    decision = decide(api, repo)
    if decision.action == "update" and not dry_run:
        pr = api(f"repos/{repo}/pulls/{decision.pr}")
        api(
            f"repos/{repo}/pulls/{decision.pr}/update-branch",
            method="PUT",
            fields={"expected_head_sha": pr["head"]["sha"]},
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
