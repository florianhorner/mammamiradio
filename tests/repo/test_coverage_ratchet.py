"""Unit guards for coverage-ratchet artifact snapshots."""

from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
SCRIPT = REPO_ROOT / "scripts" / "coverage-ratchet.py"


def _load_coverage_ratcheter():
    spec = importlib.util.spec_from_file_location("coverage_ratchet", SCRIPT)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _snapshot(tmp_path, payload) -> Path:
    snap = tmp_path / "coverage-ratchet-current.json"
    snap.write_text(payload if isinstance(payload, str) else json.dumps(payload))
    return snap


@pytest.mark.parametrize(("raw_total", "expected"), [(92.62, 92), (93.0, 93), (99.99, 99), (100, 100)])
def test_run_coverage_ratchets_only_a_supported_aggregate_floor(tmp_path, monkeypatch, raw_total, expected):
    module = _load_coverage_ratcheter()
    snapshot = tmp_path / "snapshot.json"
    monkeypatch.setattr(module, "COVERAGE_SNAPSHOT", snapshot)

    def run(command, **kwargs):
        for argument in command:
            if argument.startswith("--cov-report=json:"):
                Path(argument.removeprefix("--cov-report=json:")).write_text(
                    json.dumps({"totals": {"percent_covered": raw_total}})
                )
        return subprocess.CompletedProcess(
            command, 0, "mammamiradio/core/config.py 100 7 0 0 93%\nTOTAL 100 7 0 0 93%\n", ""
        )

    monkeypatch.setattr(module, "_run_streaming", run)
    assert module.run_coverage() == ({"mammamiradio.core.config": 93}, expected)
    assert json.loads(snapshot.read_text())["total_pct"] == expected
    # The artifact consumer must promote the same safe floor as the fresh run.
    monkeypatch.setattr(module, "COVERAGE_INPUT", snapshot)
    monkeypatch.setattr(module, "FLOORS_FILE", tmp_path / "floors.json")
    project = tmp_path / "pyproject.toml"
    project.write_text("[tool.coverage.report]\nfail_under = 92\n")
    monkeypatch.setattr(module, "PYPROJECT", project)
    assert module.cmd_update() == 0
    assert module.get_aggregate_threshold() == max(92, expected)


def test_run_coverage_does_not_publish_a_failed_test_run(tmp_path, monkeypatch):
    module = _load_coverage_ratcheter()
    snapshot = tmp_path / "snapshot.json"
    monkeypatch.setattr(module, "COVERAGE_SNAPSHOT", snapshot)
    monkeypatch.setattr(
        module,
        "_run_streaming",
        lambda *args, **kwargs: subprocess.CompletedProcess(args, 7, "TOTAL 100 0 0 0 100%\n", "test failed"),
    )
    with pytest.raises(SystemExit, match="7"):
        module.run_coverage()
    assert not snapshot.exists()


def test_coverage_ratchet_loads_snapshot_input(tmp_path, monkeypatch) -> None:
    snapshot = _snapshot(tmp_path, {"modules": {"mammamiradio.core.config": 91}, "total_pct": 82})

    module = _load_coverage_ratcheter()
    monkeypatch.setattr(module, "COVERAGE_INPUT", snapshot)

    modules, total_pct = module.current_coverage()

    assert modules == {"mammamiradio.core.config": 91}
    assert total_pct == 82


def test_streaming_runner_emits_heartbeat_and_retains_output(capsys) -> None:
    module = _load_coverage_ratcheter()
    command = [
        sys.executable,
        "-c",
        "import time; print('start', flush=True); time.sleep(0.08); print('done')",
    ]

    result = module._run_streaming(command, heartbeat_seconds=0.02)

    assert result.returncode == 0
    assert result.stdout == "start\ndone\n"
    captured = capsys.readouterr().out
    assert "start" in captured
    assert "pytest still running" in captured
    assert "done" in captured


def test_streaming_runner_preserves_child_exit_status() -> None:
    module = _load_coverage_ratcheter()

    result = module._run_streaming([sys.executable, "-c", "raise SystemExit(7)"])

    assert result.returncode == 7


def test_streaming_runner_kills_child_and_propagates_reader_failure(monkeypatch, capsys) -> None:
    module = _load_coverage_ratcheter()

    class BrokenOutput:
        def __iter__(self):
            yield "partial output\n"
            raise UnicodeDecodeError("utf-8", b"\xff", 0, 1, "invalid start byte")

    class Process:
        stdout = BrokenOutput()
        killed = False
        waited = False

        def poll(self):
            return None

        def kill(self):
            self.killed = True

        def wait(self):
            self.waited = True
            return -9

    process = Process()
    monkeypatch.setattr(module.subprocess, "Popen", lambda *args, **kwargs: process)

    with pytest.raises(UnicodeDecodeError, match="invalid start byte"):
        module._run_streaming(["pytest"])

    assert process.killed is True
    assert process.waited is True
    assert capsys.readouterr().out == "partial output\n"


def test_junit_args_are_opt_in(monkeypatch) -> None:
    module = _load_coverage_ratcheter()
    monkeypatch.delenv("COVERAGE_RATCHET_JUNIT", raising=False)
    assert module.junit_args() == []

    monkeypatch.setenv("COVERAGE_RATCHET_JUNIT", "pytest-results.xml")
    assert module.junit_args() == ["--junitxml=pytest-results.xml"]


def test_coverage_command_requests_slow_test_report(tmp_path, monkeypatch) -> None:
    module = _load_coverage_ratcheter()
    monkeypatch.setattr(module, "COVERAGE_SNAPSHOT", None)
    seen: list[str] = []

    def run(command, **kwargs):
        seen.extend(command)
        report_arg = next(argument for argument in command if argument.startswith("--cov-report=json:"))
        Path(report_arg.removeprefix("--cov-report=json:")).write_text(
            json.dumps({"totals": {"percent_covered": 93.0}})
        )
        return subprocess.CompletedProcess(
            command, 0, "mammamiradio/core/config.py 100 7 0 0 93%\nTOTAL 100 7 0 0 93%\n", ""
        )

    monkeypatch.setattr(module, "_run_streaming", run)
    monkeypatch.setenv("COVERAGE_RATCHET_JUNIT", str(tmp_path / "pytest.xml"))

    module.run_coverage()

    assert "--durations=20" in seen
    assert "--durations-min=1.0" in seen
    assert f"--junitxml={tmp_path / 'pytest.xml'}" in seen


# ---------------------------------------------------------------------------
# Snapshot validation — the catastrophic case is an empty/garbage snapshot
# silently wiping every floor on the main-push write job (#616).
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "payload",
    [
        pytest.param({"modules": {}, "total_pct": 82}, id="empty-modules"),
        pytest.param({"modules": {"m": 91}, "total_pct": True}, id="bool-total"),
        pytest.param({"modules": {"m": False}, "total_pct": 82}, id="bool-module-pct"),
        pytest.param({"modules": {"m": 91}, "total_pct": 999}, id="total-over-100"),
        pytest.param({"modules": {"m": -1}, "total_pct": 82}, id="module-below-0"),
        pytest.param({"modules": {"m": 101}, "total_pct": 82}, id="module-over-100"),
        pytest.param({"modules": {"": 91}, "total_pct": 82}, id="empty-module-key"),
        pytest.param({"modules": {"m": 91}}, id="missing-total"),
        pytest.param({"total_pct": 82}, id="missing-modules"),
        pytest.param({"modules": [], "total_pct": 82}, id="modules-not-a-dict"),
        pytest.param("[1, 2, 3]", id="top-level-not-a-dict"),
        pytest.param("{not valid json", id="malformed-json"),
    ],
)
def test_load_coverage_input_rejects_bad_snapshot(tmp_path, monkeypatch, payload) -> None:
    snapshot = _snapshot(tmp_path, payload)
    module = _load_coverage_ratcheter()
    monkeypatch.setattr(module, "COVERAGE_INPUT", snapshot)

    with pytest.raises(ValueError):
        module.load_coverage_input()


def test_load_coverage_input_accepts_boundary_percentages(tmp_path, monkeypatch) -> None:
    """0 and 100 are valid — the bounds are inclusive."""
    snapshot = _snapshot(tmp_path, {"modules": {"a": 0, "b": 100}, "total_pct": 0})
    module = _load_coverage_ratcheter()
    monkeypatch.setattr(module, "COVERAGE_INPUT", snapshot)

    modules, total_pct = module.load_coverage_input()
    assert modules == {"a": 0, "b": 100}
    assert total_pct == 0


# ---------------------------------------------------------------------------
# Floors file validation — a corrupt committed baseline must not poison checks.
# ---------------------------------------------------------------------------


def test_load_floors_rejects_corrupt_baseline(tmp_path, monkeypatch) -> None:
    floors = tmp_path / ".coverage-floors.json"
    floors.write_text(json.dumps({"mammamiradio.core.config": 150}))  # out of range
    module = _load_coverage_ratcheter()
    monkeypatch.setattr(module, "FLOORS_FILE", floors)

    with pytest.raises(ValueError):
        module.load_floors()


def test_load_floors_allows_empty_and_missing(tmp_path, monkeypatch) -> None:
    module = _load_coverage_ratcheter()
    missing = tmp_path / "nope.json"
    monkeypatch.setattr(module, "FLOORS_FILE", missing)
    assert module.load_floors() == {}

    empty = tmp_path / ".coverage-floors.json"
    empty.write_text("{}")
    monkeypatch.setattr(module, "FLOORS_FILE", empty)
    assert module.load_floors() == {}


# ---------------------------------------------------------------------------
# cmd_update must refuse to ratchet on an empty coverage map — the wipe path.
# ---------------------------------------------------------------------------


def test_cmd_update_refuses_to_wipe_floors_on_empty_coverage(tmp_path, monkeypatch) -> None:
    floors = tmp_path / ".coverage-floors.json"
    original = {"mammamiradio.core.config": 91, "mammamiradio.web.streamer": 80}
    floors.write_text(json.dumps(original, indent=2, sort_keys=True) + "\n")

    module = _load_coverage_ratcheter()
    monkeypatch.setattr(module, "FLOORS_FILE", floors)
    # Simulate a coverage run that produced zero modules but a valid total.
    monkeypatch.setattr(module, "current_coverage", lambda: ({}, 82))

    rc = module.cmd_update()

    assert rc == 1  # refused, job fails — no silent wipe
    # The floors file is untouched: every original floor survives.
    assert json.loads(floors.read_text()) == original


def test_cmd_init_refuses_empty_coverage(tmp_path, monkeypatch) -> None:
    """cmd_init has the same wipe risk as cmd_update — guard the sibling path."""
    floors = tmp_path / ".coverage-floors.json"
    module = _load_coverage_ratcheter()
    monkeypatch.setattr(module, "FLOORS_FILE", floors)
    monkeypatch.setattr(module, "current_coverage", lambda: ({}, 82))

    assert module.cmd_init() == 1
    assert not floors.exists()  # nothing written


def test_main_reports_corrupt_snapshot_cleanly(tmp_path, monkeypatch) -> None:
    """A corrupt snapshot must fail the job (rc 1) via main()'s ValueError guard,
    not crash with an uncaught traceback."""
    snapshot = _snapshot(tmp_path, {"modules": {}, "total_pct": 82})
    module = _load_coverage_ratcheter()
    monkeypatch.setattr(module, "COVERAGE_INPUT", snapshot)
    monkeypatch.setattr(module.sys, "argv", ["coverage-ratchet.py", "update"])

    assert module.main() == 1


# ---------------------------------------------------------------------------
# cmd_update must only delete a floor when the source file is actually gone —
# a module absent from coverage but still on disk keeps its floor (#636).
# ---------------------------------------------------------------------------


def test_cmd_update_keeps_floor_when_source_file_still_exists(tmp_path, monkeypatch) -> None:
    """A module missing from coverage (excluded / 0% / fully skipped) but whose
    .py still exists must NOT have its floor deleted — that would retire a guard."""
    floors_file = tmp_path / ".coverage-floors.json"
    floors_file.write_text(json.dumps({"mammamiradio.audio.normalizer": 88}) + "\n")

    # The source file still exists under SOURCE_ROOT.
    src = tmp_path / "mammamiradio" / "audio" / "normalizer.py"
    src.parent.mkdir(parents=True)
    src.write_text("# still here\n")

    module = _load_coverage_ratcheter()
    monkeypatch.setattr(module, "FLOORS_FILE", floors_file)
    monkeypatch.setattr(module, "SOURCE_ROOT", tmp_path)
    # Coverage run produced a real total but no row for this module.
    monkeypatch.setattr(module, "current_coverage", lambda: ({"mammamiradio.core.config": 91}, 82))

    rc = module.cmd_update()

    assert rc == 0
    assert json.loads(floors_file.read_text())["mammamiradio.audio.normalizer"] == 88


def test_cmd_update_removes_floor_when_source_file_deleted(tmp_path, monkeypatch) -> None:
    """When a module is absent from coverage AND its .py is gone, the floor is dropped."""
    floors_file = tmp_path / ".coverage-floors.json"
    floors_file.write_text(json.dumps({"mammamiradio.audio.gone_module": 88}) + "\n")
    # Deliberately do NOT create the source file under SOURCE_ROOT (tmp_path).

    module = _load_coverage_ratcheter()
    monkeypatch.setattr(module, "FLOORS_FILE", floors_file)
    monkeypatch.setattr(module, "SOURCE_ROOT", tmp_path)
    monkeypatch.setattr(module, "current_coverage", lambda: ({"mammamiradio.core.config": 91}, 82))

    rc = module.cmd_update()

    assert rc == 0
    assert "mammamiradio.audio.gone_module" not in json.loads(floors_file.read_text())


def test_cmd_update_ratchets_floor_up_for_present_module(tmp_path, monkeypatch) -> None:
    """The core ratchet-up invariant: a module present in coverage with higher
    coverage than its floor raises the floor (never lowers it). Guards against the
    deletion-predicate change accidentally skipping the normal ratchet path."""
    floors_file = tmp_path / ".coverage-floors.json"
    floors_file.write_text(json.dumps({"mammamiradio.core.config": 80}) + "\n")

    module = _load_coverage_ratcheter()
    monkeypatch.setattr(module, "FLOORS_FILE", floors_file)
    monkeypatch.setattr(module, "SOURCE_ROOT", tmp_path)
    monkeypatch.setattr(module, "current_coverage", lambda: ({"mammamiradio.core.config": 91}, 82))

    rc = module.cmd_update()

    assert rc == 0
    assert json.loads(floors_file.read_text())["mammamiradio.core.config"] == 91


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("", []),
        ("off", []),
        ("0", []),
        ("auto", ["-n", "auto"]),
        ("AUTO", ["-n", "auto"]),
        ("²", []),
        ("  auto  ", ["-n", "auto"]),
        ("4", ["-n", "4"]),
        ("nope", []),
    ],
)
def test_xdist_args_from_env(monkeypatch, value: str, expected: list[str]) -> None:
    module = _load_coverage_ratcheter()
    monkeypatch.setenv("COVERAGE_RATCHET_XDIST", value)
    assert module.xdist_args() == expected


def test_xdist_args_defaults_to_serial_when_unset(monkeypatch) -> None:
    module = _load_coverage_ratcheter()
    monkeypatch.delenv("COVERAGE_RATCHET_XDIST", raising=False)
    assert module.xdist_args() == []


def test_combine_shards_fails_without_data_and_ignores_the_floors_file(tmp_path, monkeypatch) -> None:
    module = _load_coverage_ratcheter()
    (tmp_path / ".coverage-floors.json").write_text("{}")
    calls: list[tuple] = []

    def run(*args, **kwargs):
        calls.append(args)

    monkeypatch.setattr(module.subprocess, "run", run)

    result = module.combine_shards(tmp_path, tmp_path / "report.json")

    assert result.returncode == 1
    assert calls == []


def test_combine_shards_merges_only_coverage_data_files(tmp_path, monkeypatch) -> None:
    module = _load_coverage_ratcheter()
    (tmp_path / "coverage-shard-1").mkdir()
    (tmp_path / "coverage-shard-1" / ".coverage.shard-1").write_text("")
    (tmp_path / "coverage-shard-1" / "shard-manifest.json").write_text("{}")
    (tmp_path / ".coverage-floors.json").write_text("{}")
    commands: list[list[str]] = []

    def run(command, **kwargs):
        commands.append(command)
        return subprocess.CompletedProcess(command, 0, "", "")

    monkeypatch.setattr(module.subprocess, "run", run)
    monkeypatch.setattr(module, "_run_streaming", lambda command: subprocess.CompletedProcess(command, 0, "", ""))

    assert module.combine_shards(tmp_path, tmp_path / "report.json").returncode == 0
    combine = commands[0]
    assert combine[:5] == [sys.executable, "-m", "coverage", "combine", "--keep"]
    assert combine[5:] == [str(tmp_path / "coverage-shard-1" / ".coverage.shard-1")]


def test_combine_shards_stops_on_a_failed_combine(tmp_path, monkeypatch) -> None:
    module = _load_coverage_ratcheter()
    (tmp_path / ".coverage.shard-1").write_text("")
    monkeypatch.setattr(
        module.subprocess, "run", lambda command, **kwargs: subprocess.CompletedProcess(command, 1, "", "")
    )
    streamed = []
    monkeypatch.setattr(module, "_run_streaming", lambda command: streamed.append(command))

    assert module.combine_shards(tmp_path, tmp_path / "report.json").returncode == 1
    assert streamed == []


def test_run_coverage_fails_when_merged_shards_fail(tmp_path, monkeypatch) -> None:
    module = _load_coverage_ratcheter()
    monkeypatch.setattr(module, "COMBINE_DIR", tmp_path)
    monkeypatch.setattr(
        module, "combine_shards", lambda directory, report: subprocess.CompletedProcess([], 2, "TOTAL 91%", "")
    )
    with pytest.raises(SystemExit) as exc:
        module.run_coverage()
    assert exc.value.code == 2


def test_shard_mode_requires_a_shard_and_skips_the_aggregate_floor(monkeypatch) -> None:
    module = _load_coverage_ratcheter()
    monkeypatch.delenv("CI_TEST_SHARD", raising=False)
    assert module.cmd_shard() == 1

    monkeypatch.setenv("CI_TEST_SHARD", "2/4")
    seen: list[list[str]] = []

    def stream(command):
        seen.append(command)
        return subprocess.CompletedProcess(command, 3, "", "")

    monkeypatch.setattr(module, "_run_streaming", stream)
    assert module.cmd_shard() == 3
    assert "--cov-fail-under=0" in seen[0]
    assert "--cov-report=" in seen[0]
