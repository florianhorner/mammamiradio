"""Split the test suite into CI shards by test file.

``CI_TEST_SHARD=2/4`` keeps only the test files assigned to shard 2 of 4 and
deselects the rest. Unset, nothing changes: a local ``pytest tests/`` runs the
whole suite.

The split must be identical in every shard and every xdist worker, or a file
could run twice or never. So it depends only on the set of collected file paths
and the committed weights, never on collection order (pytest-randomly shuffles
that) or on anything random:

* files are weighed by ``tests/ci-shard-weights.json`` (seconds per file); a
  file missing from it is estimated from its test count;
* files are placed heaviest first, ties broken by path, each on the currently
  lightest shard, ties broken by the lowest shard number.

Stale weights only make shards uneven. They never drop a test.

``CI_TEST_SHARD_MANIFEST=<path>`` writes what this shard saw and kept, so the
job that merges the shards can prove that every file ran exactly once
(``python -m tests.ci_shard verify <manifests...>``).
"""

from __future__ import annotations

import hashlib
import json
import os
import sys
from collections import defaultdict
from pathlib import Path

WEIGHTS_FILE = Path(__file__).resolve().parent / "ci-shard-weights.json"
# Average seconds per test across the suite, for files with no recorded weight.
DEFAULT_SECONDS_PER_TEST = 0.08
# Prefix of the one log line each shard prints with its seconds per test file,
# so the weights can be refreshed from CI logs alone (python -m tests.ci_shard weights).
LOG_PREFIX = "ci-shard-seconds: "


def parse_shard(raw: str) -> tuple[int, int]:
    """Parse ``index/total`` (1-based). Anything else is a hard error."""
    try:
        index_text, total_text = raw.split("/")
        index, total = int(index_text), int(total_text)
    except ValueError as exc:
        raise ValueError(f"CI_TEST_SHARD must look like 2/4, got {raw!r}") from exc
    if total < 1 or not 1 <= index <= total:
        raise ValueError(f"CI_TEST_SHARD {raw!r} is out of range")
    return index, total


def load_weights(path: Path = WEIGHTS_FILE) -> dict[str, float]:
    if not path.exists():
        return {}
    data = json.loads(path.read_text())
    if not isinstance(data, dict):
        raise ValueError(f"{path} must hold an object of file path -> seconds")
    return {str(name): float(seconds) for name, seconds in data.items()}


def assign(test_counts: dict[str, int], total: int, weights: dict[str, float]) -> dict[str, int]:
    """Map each test file to a shard number (1-based), deterministically."""

    def weight(name: str) -> float:
        if name in weights:
            return weights[name]
        return test_counts[name] * DEFAULT_SECONDS_PER_TEST

    loads = [0.0] * total
    placement: dict[str, int] = {}
    for name in sorted(test_counts, key=lambda n: (-weight(n), n)):
        shard = min(range(total), key=lambda i: (loads[i], i))
        loads[shard] += weight(name)
        placement[name] = shard + 1
    return placement


def files_digest(files: list[str]) -> str:
    return hashlib.sha256("\n".join(sorted(files)).encode()).hexdigest()


def select(config, items) -> None:
    """pytest hook body: deselect every test outside this shard."""
    # Read once, then drop from the environment: a test that starts its own
    # pytest in a subprocess must run its whole target, not a shard of it.
    raw = os.environ.pop("CI_TEST_SHARD", "").strip()
    manifest = os.environ.pop("CI_TEST_SHARD_MANIFEST", "").strip()
    if not raw:
        return
    index, total = parse_shard(raw)

    counts: dict[str, int] = defaultdict(int)
    for item in items:
        counts[item.nodeid.split("::", 1)[0]] += 1
    placement = assign(dict(counts), total, load_weights())

    config._ci_shard_active = True
    kept: list = []
    dropped: list = []
    for item in items:
        (kept if placement[item.nodeid.split("::", 1)[0]] == index else dropped).append(item)
    if dropped:
        config.hook.pytest_deselected(items=dropped)
        items[:] = kept

    worker = getattr(config, "workerinput", {}).get("workerid")
    if manifest and worker in (None, "gw0"):
        mine = sorted(name for name, shard in placement.items() if shard == index)
        Path(manifest).write_text(
            json.dumps(
                {
                    "shard": index,
                    "total": total,
                    "all_files_sha256": files_digest(list(placement)),
                    "all_files_count": len(placement),
                    "files": mine,
                    "tests": sum(counts[name] for name in mine),
                },
                indent=2,
            )
            + "\n"
        )


def file_seconds(reports) -> dict[str, float]:
    """Sum setup, call and teardown seconds per test file from pytest reports."""
    seconds: dict[str, float] = defaultdict(float)
    for report in reports:
        nodeid = getattr(report, "nodeid", "")
        # Only test reports carry a phase; the "deselected" group holds bare items.
        if "::" in nodeid and getattr(report, "when", None):
            seconds[nodeid.split("::", 1)[0]] += float(getattr(report, "duration", 0) or 0)
    return {name: round(value, 2) for name, value in sorted(seconds.items())}


def summary_line(terminalreporter) -> str | None:
    """The LOG_PREFIX line for this shard, or None when the run was not sharded."""
    config = terminalreporter.config
    # Under xdist only the workers collect, so the controller still holds the env var.
    if not (getattr(config, "_ci_shard_active", False) or os.environ.get("CI_TEST_SHARD", "").strip()):
        return None
    reports = [report for group in terminalreporter.stats.values() for report in group]
    return LOG_PREFIX + json.dumps(file_seconds(reports), separators=(",", ":"))


def weights_from_logs(paths: list[str]) -> dict[str, float]:
    """Seconds per test file from CI job logs that contain LOG_PREFIX lines.

    Logs from several runs may be passed together: a file seen in more than one
    run gets its mean, which smooths out runner-to-runner noise.
    """
    samples: dict[str, list[float]] = {}
    for path in paths:
        for line in Path(path).read_text(errors="replace").splitlines():
            index = line.find(LOG_PREFIX)
            if index >= 0:
                for name, value in json.loads(line[index + len(LOG_PREFIX) :]).items():
                    samples.setdefault(name, []).append(float(value))
    return {name: round(sum(values) / len(values), 2) for name, values in sorted(samples.items())}


def verify(paths: list[str]) -> list[str]:
    """Return problems with a set of shard manifests; empty means complete."""
    manifests = [json.loads(Path(p).read_text()) for p in paths]
    if not manifests:
        return ["no shard manifests found"]
    problems: list[str] = []
    total = manifests[0]["total"]
    if sorted(m["shard"] for m in manifests) != list(range(1, total + 1)):
        problems.append(f"expected shards 1..{total}, got {sorted(m['shard'] for m in manifests)}")
    if len({m["all_files_sha256"] for m in manifests}) != 1 or len({m["total"] for m in manifests}) != 1:
        problems.append("shards collected different test files")
    seen: dict[str, int] = {}
    for m in manifests:
        for name in m["files"]:
            if name in seen:
                problems.append(f"{name} ran in shard {seen[name]} and shard {m['shard']}")
            seen[name] = m["shard"]
    if len(seen) != manifests[0]["all_files_count"]:
        problems.append(f"{len(seen)} files ran, {manifests[0]['all_files_count']} were collected")
    elif files_digest(list(seen)) != manifests[0]["all_files_sha256"]:
        problems.append("the files that ran are not the files that were collected")
    return problems


def weights_from_junit(paths: list[str]) -> dict[str, float]:
    """Seconds per test file from JUnit XML reports (pytest --junitxml)."""
    import xml.etree.ElementTree as ET

    root = Path(__file__).resolve().parent.parent
    seconds: dict[str, float] = defaultdict(float)
    for path in paths:
        for case in ET.parse(path).iter("testcase"):
            module = case.get("classname", "").split(".")
            # classname is the dotted module path, plus the class for class-based tests.
            for end in range(len(module), 0, -1):
                candidate = Path(*module[:end]).with_suffix(".py")
                if (root / candidate).exists():
                    seconds[candidate.as_posix()] += float(case.get("time") or 0)
                    break
    return {name: round(value, 2) for name, value in sorted(seconds.items())}


def main(argv: list[str]) -> int:
    if len(argv) >= 2 and argv[0] == "verify":
        problems = verify(argv[1:])
        for problem in problems:
            print(f"shard check: {problem}", file=sys.stderr)
        if not problems:
            print(f"shard check: {len(argv) - 1} shards cover every collected test file exactly once")
        return 1 if problems else 0
    if len(argv) >= 2 and argv[0] == "weights":
        sources = argv[1:]
        junit = [path for path in sources if path.endswith(".xml")]
        logs = [path for path in sources if not path.endswith(".xml")]
        weights = {**weights_from_junit(junit), **weights_from_logs(logs)}
        if not weights:
            print("no test timings found in the given files", file=sys.stderr)
            return 1
        WEIGHTS_FILE.write_text(json.dumps(weights, indent=2) + "\n")
        print(f"wrote {WEIGHTS_FILE}")
        return 0
    print("usage: python -m tests.ci_shard verify MANIFEST...  |  weights JUNIT.xml|JOB.log...", file=sys.stderr)
    return 2


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
