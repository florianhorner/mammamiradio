"""Guards for the CI test-shard split (tests/ci_shard.py)."""

from __future__ import annotations

import json
import random
from types import SimpleNamespace

import pytest

from tests import ci_shard


class _Hook:
    def __init__(self) -> None:
        self.deselected: list = []

    def pytest_deselected(self, items) -> None:
        self.deselected.extend(items)


def _config(workerid: str | None = None):
    config = SimpleNamespace(hook=_Hook())
    if workerid is not None:
        config.workerinput = {"workerid": workerid}
    return config


def _items(files: dict[str, int]) -> list:
    return [SimpleNamespace(nodeid=f"{name}::test_{n}") for name, count in files.items() for n in range(count)]


FILES = {
    "tests/a/test_heavy.py": 40,
    "tests/a/test_light.py": 3,
    "tests/b/test_mid.py": 12,
    "tests/b/test_other.py": 12,
    "tests/c/test_one.py": 1,
    "tests/c/test_two.py": 7,
    "tests/test_root.py": 5,
}


@pytest.mark.parametrize("raw", ["", "1", "0/4", "5/4", "1/0", "a/b", "1/2/3"])
def test_parse_shard_rejects_malformed_values(raw: str) -> None:
    with pytest.raises(ValueError):
        ci_shard.parse_shard(raw)


def test_parse_shard_accepts_index_over_total() -> None:
    assert ci_shard.parse_shard("3/4") == (3, 4)


def test_assign_places_every_file_once_and_ignores_input_order() -> None:
    weights = {"tests/a/test_heavy.py": 9.0, "tests/b/test_mid.py": 4.0}
    baseline = ci_shard.assign(FILES, 3, weights)
    assert set(baseline) == set(FILES)
    assert set(baseline.values()) <= {1, 2, 3}
    names = list(FILES)
    for seed in range(5):
        random.Random(seed).shuffle(names)
        assert ci_shard.assign({name: FILES[name] for name in names}, 3, weights) == baseline


def test_assign_balances_by_weight_not_file_count() -> None:
    weights = {"tests/a/test_heavy.py": 100.0}
    placement = ci_shard.assign(FILES, 2, weights)
    heavy_shard = placement["tests/a/test_heavy.py"]
    # The heavy file outweighs everything else, so it sits alone.
    assert [name for name, shard in placement.items() if shard == heavy_shard] == ["tests/a/test_heavy.py"]


def test_select_without_shard_env_changes_nothing(monkeypatch) -> None:
    monkeypatch.delenv("CI_TEST_SHARD", raising=False)
    items = _items(FILES)
    before = list(items)
    config = _config()
    ci_shard.select(config, items)
    assert items == before
    assert config.hook.deselected == []


def test_select_shards_partition_the_suite_and_agree_on_the_manifest(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(ci_shard, "load_weights", lambda: {})
    total = 3
    all_items = _items(FILES)
    kept_ids: list[str] = []
    manifests = []
    for index in range(1, total + 1):
        items = list(all_items)
        # Each shard sees its own shuffled order, as pytest-randomly gives it.
        random.Random(index).shuffle(items)
        manifest = tmp_path / f"m{index}.json"
        monkeypatch.setenv("CI_TEST_SHARD", f"{index}/{total}")
        monkeypatch.setenv("CI_TEST_SHARD_MANIFEST", str(manifest))
        config = _config()
        ci_shard.select(config, items)
        assert len(items) + len(config.hook.deselected) == len(all_items)
        kept_ids.extend(item.nodeid for item in items)
        manifests.append(str(manifest))
    assert sorted(kept_ids) == sorted(item.nodeid for item in all_items)
    assert ci_shard.verify(manifests) == []


def test_select_clears_the_shard_env_for_nested_pytest_runs(tmp_path, monkeypatch) -> None:
    import os

    monkeypatch.setenv("CI_TEST_SHARD", "1/2")
    monkeypatch.setenv("CI_TEST_SHARD_MANIFEST", str(tmp_path / "m.json"))
    ci_shard.select(_config(), _items(FILES))
    assert "CI_TEST_SHARD" not in os.environ
    assert "CI_TEST_SHARD_MANIFEST" not in os.environ


def test_only_the_first_xdist_worker_writes_the_manifest(tmp_path, monkeypatch) -> None:
    manifest = tmp_path / "m.json"
    monkeypatch.setenv("CI_TEST_SHARD", "1/2")
    monkeypatch.setenv("CI_TEST_SHARD_MANIFEST", str(manifest))
    ci_shard.select(_config("gw1"), _items(FILES))
    assert not manifest.exists()
    monkeypatch.setenv("CI_TEST_SHARD", "1/2")
    monkeypatch.setenv("CI_TEST_SHARD_MANIFEST", str(manifest))
    ci_shard.select(_config("gw0"), _items(FILES))
    assert json.loads(manifest.read_text())["shard"] == 1


def _manifests(tmp_path, monkeypatch, total: int) -> list[str]:
    monkeypatch.setattr(ci_shard, "load_weights", lambda: {})
    paths = []
    for index in range(1, total + 1):
        path = tmp_path / f"m{index}.json"
        monkeypatch.setenv("CI_TEST_SHARD", f"{index}/{total}")
        monkeypatch.setenv("CI_TEST_SHARD_MANIFEST", str(path))
        ci_shard.select(_config(), _items(FILES))
        paths.append(str(path))
    return paths


def test_verify_fails_when_a_shard_is_missing(tmp_path, monkeypatch) -> None:
    paths = _manifests(tmp_path, monkeypatch, 3)
    problems = ci_shard.verify(paths[:2])
    assert any("expected shards 1..3" in problem for problem in problems)
    assert any("files ran" in problem for problem in problems)


def test_verify_fails_when_a_file_runs_twice(tmp_path, monkeypatch) -> None:
    paths = _manifests(tmp_path, monkeypatch, 2)
    first = json.loads(open(paths[0]).read())
    second = json.loads(open(paths[1]).read())
    second["files"].append(first["files"][0])
    open(paths[1], "w").write(json.dumps(second))
    assert any("ran in shard 1 and shard 2" in problem for problem in ci_shard.verify(paths))


def test_verify_fails_when_shards_collected_different_files(tmp_path, monkeypatch) -> None:
    paths = _manifests(tmp_path, monkeypatch, 2)
    second = json.loads(open(paths[1]).read())
    second["all_files_sha256"] = "0" * 64
    open(paths[1], "w").write(json.dumps(second))
    assert "shards collected different test files" in ci_shard.verify(paths)


def test_verify_fails_with_no_manifests() -> None:
    assert ci_shard.verify([]) == ["no shard manifests found"]


def test_weights_from_junit_sums_seconds_per_existing_file(tmp_path) -> None:
    report = tmp_path / "junit.xml"
    report.write_text(
        "<testsuites><testsuite>"
        '<testcase classname="tests.repo.test_ci_shard" name="a" time="1.5"/>'
        '<testcase classname="tests.repo.test_ci_shard.TestThing" name="b" time="0.5"/>'
        '<testcase classname="tests.nowhere.test_gone" name="c" time="9"/>'
        "</testsuite></testsuites>"
    )
    assert ci_shard.weights_from_junit([str(report)]) == {"tests/repo/test_ci_shard.py": 2.0}


def test_committed_weights_name_real_test_files() -> None:
    weights = ci_shard.load_weights()
    assert weights, "tests/ci-shard-weights.json is missing or empty"
    root = ci_shard.WEIGHTS_FILE.parent.parent
    assert all(seconds >= 0 for seconds in weights.values())
    # A stale name only unbalances shards; most names must still be live files.
    live = sum((root / name).exists() for name in weights)
    assert live >= 0.8 * len(weights)


def _report(nodeid, duration, when="call"):
    return SimpleNamespace(nodeid=nodeid, duration=duration, when=when)


def test_file_seconds_sums_phases_and_ignores_bare_items() -> None:
    reports = [
        _report("tests/a/test_x.py::t1", 1.0, "setup"),
        _report("tests/a/test_x.py::t1", 2.0),
        _report("tests/b/test_y.py::t2", 0.5),
        SimpleNamespace(nodeid="tests/c/test_z.py::deselected"),
    ]
    assert ci_shard.file_seconds(reports) == {"tests/a/test_x.py": 3.0, "tests/b/test_y.py": 0.5}


def test_summary_line_only_for_sharded_runs(monkeypatch) -> None:
    monkeypatch.delenv("CI_TEST_SHARD", raising=False)
    reporter = SimpleNamespace(config=SimpleNamespace(), stats={"passed": [_report("tests/a/test_x.py::t", 1.25)]})
    assert ci_shard.summary_line(reporter) is None
    # An xdist controller never collects, so it recognises the shard by its env var.
    monkeypatch.setenv("CI_TEST_SHARD", "1/4")
    assert ci_shard.summary_line(reporter) == 'ci-shard-seconds: {"tests/a/test_x.py":1.25}'


def test_weights_from_logs_reads_every_shard_line(tmp_path) -> None:
    one = tmp_path / "shard1.log"
    two = tmp_path / "shard2.log"
    one.write_text('2026-12-17T08:00:00Z noise\n2026-12-17T08:00:01Z ci-shard-seconds: {"tests/a.py":2.5}\n')
    two.write_text('2026-12-17T08:00:02Z ci-shard-seconds: {"tests/b.py":1.0}\n')
    assert ci_shard.weights_from_logs([str(one), str(two)]) == {"tests/a.py": 2.5, "tests/b.py": 1.0}


def test_weights_from_logs_of_several_runs_take_the_mean(tmp_path) -> None:
    first = tmp_path / "run1.log"
    second = tmp_path / "run2.log"
    first.write_text('ci-shard-seconds: {"tests/a.py":280.0,"tests/b.py":1.0}\n')
    second.write_text('ci-shard-seconds: {"tests/a.py":160.0}\n')
    assert ci_shard.weights_from_logs([str(first), str(second)]) == {"tests/a.py": 220.0, "tests/b.py": 1.0}
