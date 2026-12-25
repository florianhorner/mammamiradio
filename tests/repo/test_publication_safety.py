"""Public examples and publication text must not copy installation identity."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]


def _docs_check(path: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["bash", str(ROOT / "scripts/check-docs-safety.sh"), str(path)],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )


@pytest.mark.parametrize(
    "body",
    [
        "Preship V2 comes before HA runs.",
        "Finalize version, changelogs, and the V2 preship receipt\nbefore recording.",
        "Refresh the V2 review receipt before landing.",
        "Commit the V2 review receipt before landing.",
        "Run scripts/emit-review-evidence.sh before recording.",
        "Run `scripts/emit-review-evidence.sh` before recording.",
        "1. Run `scripts/emit-review-evidence.sh` before recording.",
        "The V2 review-receipt is required before release.",
        "The V2 pre-ship review receipt is required before release.",
        "A V2 preship receipt is required before release.",
        "V2 review receipts are mandatory before release.",
        "V2 review receipts are needed before release.",
        "V2 review receipts are necessary before release.",
        "V2 review receipts are obligatory before release.",
        "V2 review receipts are compulsory before release.",
        "V2 review receipts are essential before release.",
        "V2 admission is retired; however, restore the V2 receipt before release.",
        "V2 review receipts aren't required; however, refresh the V2 review receipt before release.",
        "You must no longer refresh V2 review receipts, create a V2 review receipt instead.",
        "V2 review receipts must no longer be refreshed, but a V2 review receipt is required before release.",
        "You must no longer refresh V2 review receipts and must create a V2 review receipt before release.",
        "You must no longer refresh V2 review receipts and a new V2 review receipt is required before release.",
        "You must no longer refresh V2 review receipts and a new V2 review receipt is still required before release.",
        "You must no longer refresh V2 review receipts and should create a V2 review receipt before release.",
        "| Gate | Requirement |\n|---|---|\n| V2 preship receipt | Required before HA runs |",
        "```bash\nscripts/emit-review-evidence.sh --reattest\n```",
        "```bash\nbash -e scripts/emit-review-evidence.sh --reattest\n```",
        "```bash\n/usr/bin/env bash -e ./scripts/emit-review-evidence.sh --reattest\n```",
        "The old release required V2 preship receipts, so finalize a new V2 preship receipt before recording.",
        "The old release required V2 preship receipts, so generate them before recording.",
        "The old release required V2 preship receipts, so commit them before recording.",
    ],
)
def test_release_docs_reject_retired_receipt_requirements(tmp_path: Path, body: str) -> None:
    guide = tmp_path / "release.md"
    guide.write_text(body)
    result = _docs_check(guide)
    assert result.returncode == 1, result.stdout + result.stderr
    assert "retired review-receipt requirement" in result.stdout


@pytest.mark.parametrize(
    "body",
    [
        "Historical V2 preship receipts remain readable with the standalone verifier.",
        "Historical V2 preship receipts name the reviewed commit.",
        "V2 preship receipts were required before recording.",
        "V2 preship receipts are no longer required for release.",
        "V2 review receipts must no longer be refreshed before release.",
        "You must no longer refresh V2 review receipts before release.",
        "V2 review receipts must no longer be required before release.",
        "V2 review receipts should no longer be required before release.",
        "V2 review receipts mustn't be refreshed before release.",
        "You must no longer refresh V2 review receipts and must not create a V2 review receipt.",
        "Do not create V2 review receipts or treat them as required for release.",
        "Do not create V2 review receipts or claim they are required for release.",
        "Do not create V2 review receipts or claim they must be created before release.",
        "You must no longer refresh V2 review receipts and should not create a V2 review receipt.",
        "A V2 review receipt isn't required before release.",
        "A V2 review receipt isn’t required before release.",
        "V2 review receipts aren't required before release.",
        "V2 review receipts aren’t required before release.",
        "V2 review receipts are no longer mandatory before release.",
        "V2 review receipts aren't needed before release.",
        "V2 review receipts were mandatory before release.",
        "V2 review receipts are no longer necessary before release.",
        "V2 review receipts were obligatory before release.",
        "V2 review receipts aren't compulsory before release.",
        "V2 review receipts were essential before release.",
        "No V2 preship receipt is required before recording.",
        "Do not emit or refresh V2 receipts before HA runs.",
        "Do not run `scripts/emit-review-evidence.sh` before HA runs.",
        "The old release required V2 preship receipts. That admission is retired.",
        "The old release required V2 preship receipts, and those receipts remain readable.",
        "The old release required V2 preship receipts, so run the current release check instead.",
        "HA Green receipts are required when the physical evidence gate is armed.",
        "Save the First Listen privacy-review receipt before completing setup.",
        "Run scripts/check-preship-evidence.sh to read historical receipts.",
    ],
)
def test_release_docs_preserve_history_and_other_receipts(tmp_path: Path, body: str) -> None:
    guide = tmp_path / "release.md"
    guide.write_text(body)
    result = _docs_check(guide)
    assert result.returncode == 0, result.stdout + result.stderr


@pytest.mark.parametrize(
    "domain",
    [
        "person",
        "device_tracker",
        "lock",
        "sensor",
        "binary_sensor",
        "switch",
        "light",
        "fan",
        "vacuum",
        "weather",
        "sun",
        "input_select",
        "input_button",
        "media_player",
        "climate",
        "cover",
    ],
)
def test_public_examples_require_synthetic_identity(tmp_path: Path, domain: str) -> None:
    guide = tmp_path / "example.md"
    canary = f"{domain}.recorded_household_value"
    guide.write_text(f"Use `{canary}` in this example.")
    result = _docs_check(guide)
    assert result.returncode == 1, result.stdout + result.stderr
    assert "non-synthetic household identifier" in result.stdout
    assert canary not in result.stdout + result.stderr

    guide.write_text(f"Use `{domain}.example_resident` in this example.")
    result = _docs_check(guide)
    assert result.returncode == 0, result.stdout + result.stderr


@pytest.mark.parametrize("surface", ["pr", "issue", "changelog"])
@pytest.mark.parametrize(
    "body",
    [
        "<!-- conductor-workspace-link -->",
        "<!-- CONDUCTOR-WORKSPACE-LINK -->",
        "See [workspace](https://app.conductor.build/workspace/private-canary-123).",
        "See [workspace](https://APP.CONDUCTOR.BUILD/workspace/private-canary-123).",
        "Release notes.\n\n[proof]: https://app.conductor.build/workspace/private-canary-123",
        "https://app.conductor.build/workspace?name=private-canary-123",
        "conductor://prompt=private-canary-123&path=/Users/example/private-canary-123",
        "See [workspace](conductor://prompt=private-canary-123&path=%2FUsers%2Fexample).",
        "Release notes.\n\n[proof]: conductor://prompt=private-canary-123&path=%2FUsers%2Fexample",
        "ConDuCtOr://prompt=private-canary-123&path=%2FUsers%2Fexample",
        "See [notes](https://claude.ai/code/project/private-canary-123?thread=example).",
        "https://claude.ai/code/session_private-canary-123",
        "https://CLAUDE.AI/code?session=private-canary-123",
        "https://claude.ai/project/private-canary-123",
        "https://claude.ai/session/private-canary-123",
        "https://claude.ai/chat/private-canary-123",
        '<!-- claude-projects-attribution: {"github_login":"private-canary-123"} -->',
        "_Requested by **private-canary-123** · [project thread](https://example.com)_",
        "Co-authored-by: Claude",
        "Co-Authored-By: Claude <private-canary-123@example.com>",
        *(
            f"Co-Authored-By: Claude {name} <private-canary-123@example.com>"
            for name in ("Opus 1", "Sonnet 1", "Haiku 1", "Fable 1", "1")
        ),
        "Co-Authored-By: private-canary-123 <noreply@anthropic.com>",
        "Claude-Session: private-canary-123",
    ],
)
def test_publication_checks_reject_workspace_metadata_without_echoing_it(
    tmp_path: Path, surface: str, body: str
) -> None:
    body_path = tmp_path / "body.md"
    body_path.write_text(body)
    if surface == "changelog":
        (tmp_path / "CHANGELOG.md").write_text(body)
        addon = tmp_path / "ha-addon/mammamiradio"
        addon.mkdir(parents=True)
        (addon / "CHANGELOG.md").write_text("# Release notes\n")
        command = ["bash", str(ROOT / "scripts/check-changelog-lint.sh")]
    else:
        command = ["bash", str(ROOT / f"scripts/check-{surface}-body-lint.sh"), str(body_path)]
    result = subprocess.run(command, cwd=tmp_path, capture_output=True, text=True, check=False)
    assert result.returncode == 1, result.stdout + result.stderr
    assert "private-canary-123" not in result.stdout + result.stderr


@pytest.mark.parametrize("surface", ["pr", "issue"])
def test_publication_checks_preserve_public_links_and_attribution(tmp_path: Path, surface: str) -> None:
    body = tmp_path / "body.md"
    body.write_text(
        "See https://conductor.build/docs/reference/settings.\n"
        "API guide: https://app.conductor.build/workspace-api.\n"
        "Music credit: Example Artist.\n"
        "Co-authored-by: Example Contributor <contributor@example.com>\n"
        "Co-authored-by: Claude Example <claude@example.com>\n"
        "Co-authored-by: Claude-Marie Example <claude-marie@example.com>\n"
        "Co-authored-by: claude42 <claude42@example.com>\n"
        "The hosts use Claude through Anthropic's API. I wrote this with Claude (https://claude.ai/code).\n"
        "Requested by listeners in #12.\n"
    )
    result = subprocess.run(
        ["bash", str(ROOT / f"scripts/check-{surface}-body-lint.sh"), str(body)],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr


UNFINISHED_CHECKS = [
    "- Player QA: deferred",
    "- Admin QA: deferred to release candidate",
    "- _Player QA_: **deferred** until the next build",
    "- Player QA (browser): deferred",
    "- Player QA result: deferred",
    "- Admin QA status: deferred",
    "Why this QA scope is deferred: a short run can't show it.",
    *(
        f"- Player QA: deferred {word} the next build."
        for word in ("to", "until", "for", "pending", "because of", "per", "as", "since", "before", "by")
    ),
    "- Player QA: not run, deferred",
    "QA performed: DEFERRED",
    *(
        f"Player and Admin QA {verb} deferred."
        for verb in ("is", "was", "are", "remain", "remains", "still", "has been")
    ),
    "Playback on a speaker is deferred to the release candidate.",
    "Classification: Deferred",
    "Classification: Both, deferred to the release candidate",
    "**Classification:** None (deferred)",
    "Not done yet: the slow path.",
    "- **Not done yet:** the slow path.",
    "Unverified: playback on a real speaker.",
    "- **Unverified:** playback on a real speaker.",
    "Unverified until the next build: playback on a real speaker.",
    "## Unverified",
]


@pytest.mark.parametrize("body", UNFINISHED_CHECKS)
def test_only_the_pr_check_rejects_notes_about_unfinished_checks(tmp_path: Path, body: str) -> None:
    path = tmp_path / "body.md"
    path.write_text(f"The dial no longer sticks.\n\n{body}\n")
    codes = {
        surface: subprocess.run(
            ["bash", str(ROOT / f"scripts/check-{surface}-body-lint.sh"), str(path)],
            capture_output=True,
            check=False,
        ).returncode
        for surface in ("pr", "issue")
    }
    assert codes == {"pr": 1, "issue": 0}


@pytest.mark.parametrize(
    "body",
    [
        "- Player QA: run. The deferred skip now lands after the song.",
        "- Player QA: not applicable\n- Admin QA: reused from #12",
        "Classification: Player. A deferred restart no longer cuts the song.",
        "Local folders are deferred to a later version.",
        "While the download is not done yet, the station plays another song.",
        "The key status can be `valid`, `rejected` or `unverified`:",
        "- unverified: nobody has used the key.",
        "Unverified keys show a grey dot.",
        "- Player QA: deferred skips now land after the song.",
    ],
)
def test_pr_check_accepts_the_same_words_in_ordinary_sentences(tmp_path: Path, body: str) -> None:
    path = tmp_path / "body.md"
    path.write_text(body)
    result = subprocess.run(
        ["bash", str(ROOT / "scripts/check-pr-body-lint.sh"), str(path)], capture_output=True, text=True, check=False
    )
    assert result.returncode == 0, result.stdout + result.stderr


@pytest.mark.parametrize("newline", ["\n", "\r\n"])
@pytest.mark.parametrize(
    ("footer", "code"),
    [
        ("---\n_Generated by [Claude Code](https://claude.ai/code)_\n", 0),
        ("---\n_Generated by [Claude Code](https://claude.ai/code/session_example123)_\n", 1),
        ("---\n_Generated by [Claude Code](https://claude.ai/code)_\n\nMore text.\n", 1),
        ("_Generated by [Claude Code](https://claude.ai/code)_\n", 1),
    ],
)
def test_pr_check_skips_only_the_automatic_footer_without_a_session(
    tmp_path: Path, footer: str, code: int, newline: str
) -> None:
    path = tmp_path / "body.md"
    path.write_bytes(f"The dial no longer sticks.\n\n{footer}".replace("\n", newline).encode())
    result = subprocess.run(
        ["bash", str(ROOT / "scripts/check-pr-body-lint.sh"), str(path)], capture_output=True, text=True, check=False
    )
    assert result.returncode == code, result.stdout + result.stderr


def test_pr_check_reads_a_file_name_with_an_equals_sign(tmp_path: Path) -> None:
    (tmp_path / "body=pr.md").write_text("Claude-Session: example")
    command = ["bash", str(ROOT / "scripts/check-pr-body-lint.sh"), "body=pr.md"]
    assert subprocess.run(command, cwd=tmp_path, capture_output=True, check=False).returncode == 1


def test_pr_check_reports_its_own_failure_as_an_error(tmp_path: Path) -> None:
    (tmp_path / "body.md").write_text("The dial no longer sticks.")
    command = ["bash", str(ROOT / "scripts/check-pr-body-lint.sh"), str(tmp_path / "body.md")]
    broken = tmp_path / "mktemp"
    broken.write_text("#!/bin/sh\nexit 1\n")
    broken.chmod(0o755)
    env = {**os.environ, "PATH": f"{tmp_path}{os.pathsep}{os.environ['PATH']}"}
    assert subprocess.run(command, env=env, capture_output=True, check=False).returncode == 2


def test_shared_claude_settings_turn_off_attribution() -> None:
    settings = json.loads((ROOT / ".claude/settings.json").read_text())
    assert settings["attribution"] == {"commit": "", "pr": "", "sessionUrl": False}


def test_pr_template_passes_its_own_check() -> None:
    result = subprocess.run(
        ["bash", str(ROOT / "scripts/check-pr-body-lint.sh"), str(ROOT / ".github/pull_request_template.md")],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr


# CI never runs scripts/check-pr-body-lint.sh. The shared workflow sets TARGET,
# loads its own patterns and then sources scripts/lint-patterns.sh.
@pytest.mark.parametrize(("workflow", "strict"), [("pr-body-lint", True), ("issue-body-lint", False)])
def test_shared_check_in_ci_gets_the_right_patterns(tmp_path: Path, workflow: str, strict: bool) -> None:
    text = (ROOT / f".github/workflows/{workflow}.yml").read_text()
    settings = dict(re.findall(r"^      (target|extra_patterns): (\S+)$", text, re.M))
    patterns = tmp_path / "patterns"
    script = (
        "set -euo pipefail\n"
        "LINT_PLATFORM_FOOTER_LINE='claude[.]ai/code(/session_[A-Za-z0-9]+)?'\n"
        'source "$1"\n'
        'printf "%s\\n" "${LINT_PATTERNS[@]}" > "$2"\n'
        'printf "%s" "$LINT_PLATFORM_FOOTER_LINE"'
    )
    loaded = subprocess.run(
        ["bash", "-c", script, "bash", str(ROOT / settings["extra_patterns"]), str(patterns)],
        env={**os.environ, "TARGET": settings["target"]},
        capture_output=True,
        text=True,
        check=True,
    )
    footer = "_Generated by [Claude Code](https://claude.ai/code/session_example123)_"
    assert subprocess.run(["grep", "-qE", loaded.stdout], input=footer, text=True, check=False).returncode == 1
    for body in UNFINISHED_CHECKS:
        found = subprocess.run(["grep", "-qE", "-f", str(patterns)], input=body, text=True, check=False)
        assert (found.returncode == 0) is strict, body


@pytest.mark.parametrize(
    ("path", "poison"),
    [
        ("docs/runbooks/ha-addon.md", "Refresh the V2 preship receipt before recording."),
        ("docs/release-process.md", "Preship V2 comes before HA runs."),
        ("docs/music-sources.md", "Finalize the V2 preship receipt before recording."),
        ("scripts/showreel/README.md", "Use lock.recorded_household_value."),
        ("scripts/showreel_out/door-bentornato-fable-v2-notes.md", "Use person.recorded_household_value."),
        ("scripts/showreel_out/ma-pr-3836-notes.md", "Use device_tracker.recorded_household_value."),
    ],
)
def test_default_docs_check_covers_each_publication_surface(tmp_path: Path, path: str, poison: str) -> None:
    files = [
        "CLAUDE.md",
        "README.md",
        "CONTRIBUTING.md",
        "ha-addon/README.md",
        "ha-addon/mammamiradio/README.md",
        "ha-addon/mammamiradio-edge/README.md",
        "ha-addon/mammamiradio/DOCS.md",
        "docs/REPO_MAP.md",
        "docs/agents.md",
        "docs/architecture.md",
        "docs/conductor.md",
        "docs/festival-mode.md",
        "docs/listener-qs-train.md",
        "docs/troubleshooting.md",
        "docs/operations.md",
        "docs/runbooks/parallel-workspaces.md",
        "docs/runbooks/ha-addon.md",
        "docs/release-process.md",
        "docs/music-sources.md",
        "scripts/showreel/README.md",
        "scripts/showreel_out/door-bentornato-fable-v2-notes.md",
        "scripts/showreel_out/ma-pr-3836-notes.md",
    ]
    for name in files:
        target = tmp_path / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("# Safe\n")
    for script in ("check-docs-safety.sh", "lint-patterns.sh", "docs_safety.py", "public_tree_safety.py"):
        shutil.copy2(ROOT / "scripts" / script, tmp_path / "scripts" / script)
    (tmp_path / "scripts/public-evidence-retention.json").write_text("{}")
    (tmp_path / path).write_text(poison)
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    subprocess.run(["git", "-C", str(tmp_path), "add", "."], check=True)
    result = subprocess.run(
        ["bash", str(tmp_path / "scripts/check-docs-safety.sh")],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 1, result.stdout + result.stderr
    assert path in result.stdout
    assert "missing" not in result.stdout


@pytest.mark.parametrize("name", ["sample.json", "sample.svg", "Dockerfile", "sample.py"])
def test_tracked_scanner_covers_text_surfaces_and_redacts(tmp_path: Path, name: str) -> None:
    from scripts.public_tree_safety import scan_repository

    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    (tmp_path / "scripts").mkdir()
    (tmp_path / "scripts/public-evidence-retention.json").write_text("{}")
    poison = "person." + "recorded_household_value"
    (tmp_path / name).write_text(f'"{poison}"')
    subprocess.run(["git", "-C", str(tmp_path), "add", "."], check=True)
    (tmp_path / "untracked.md").write_text(poison)
    violations = scan_repository(tmp_path)
    assert [(v.path, v.line, v.rule) for v in violations] == [(name, 1, "non-synthetic-entity")]
    assert poison not in violations[0].diagnostic()


def test_scanner_decodes_python_and_url_identifiers() -> None:
    from scripts.public_tree_safety import scan_text

    poison = "recorded_household_value"
    for body in (f'x = "person.{poison}"', f'x = "person." "{poison}"', f'x = "person%2E{poison}"'):
        assert any(v.rule == "non-synthetic-entity" for v in scan_text("example.py", body))
    assert not scan_text("example.py", "lock." + 'acquire()\nx = "lock.example_entry"\n')
    username = "fixture" + "owner"
    assert scan_text("example.py", f'x = "\\x2fUsers\\x2f{username}\\x2fprivate"')


def test_scanner_destinations_and_sample_ranges() -> None:
    from scripts.public_tree_safety import scan_text

    host = ".".join(("10", "47", "83", "19"))
    ipv6 = "fd" + "12::123"
    for value in (host, host + "/32", ipv6, ipv6 + "/128"):
        result = scan_text("example.md", value)
        assert [v.rule for v in result] == ["concrete-private-destination"]
        assert value not in result[0].diagnostic()
    assert not scan_text("example.md", "10.0.0.0/8 127.0.0.1 0.0.0.0 192.0.2.1 2001:db8::1 ::1 /Users/example/repo")
    assert scan_text("scripts/first-listen-lab.sh", host)


def test_scanner_retention_requires_bytes_and_presence(tmp_path: Path) -> None:
    import hashlib
    import json

    from scripts.public_tree_safety import scan_repository

    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    (tmp_path / "scripts").mkdir()
    name = "proof/receipt.txt"
    (tmp_path / "proof").mkdir()
    raw = ("person." + "recorded_household_value").encode()
    (tmp_path / name).write_bytes(raw)
    (tmp_path / "scripts/public-evidence-retention.json").write_text(
        json.dumps({name: hashlib.sha256(raw).hexdigest()})
    )
    subprocess.run(["git", "-C", str(tmp_path), "add", "."], check=True)
    assert not scan_repository(tmp_path)
    (tmp_path / name).write_bytes(raw + b"\n")
    assert scan_repository(tmp_path)[0].rule == "immutable-evidence-changed"
    subprocess.run(["git", "-C", str(tmp_path), "rm", "--cached", "-f", name], check=True, capture_output=True)
    (tmp_path / name).unlink()
    assert scan_repository(tmp_path)[0].rule == "immutable-evidence-untracked"


def test_scanner_git_inventory_and_symlink_targets(tmp_path: Path) -> None:
    from scripts.public_tree_safety import scan_repository

    with pytest.raises(ValueError):
        scan_repository(tmp_path)
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    (tmp_path / "scripts").mkdir()
    (tmp_path / "scripts/public-evidence-retention.json").write_text("{}")
    target = "/Users/" + "fixtureowner/private"
    (tmp_path / "odd\nname").symlink_to(target)
    subprocess.run(["git", "-C", str(tmp_path), "add", "."], check=True)
    result = scan_repository(tmp_path)
    assert len(result) == 1
    assert "\\n" in result[0].diagnostic()
    assert target not in result[0].diagnostic()


def test_install_pattern_is_portable_and_has_no_stderr() -> None:
    patterns = subprocess.run(
        ["bash", "-c", 'source scripts/lint-patterns.sh; printf "%s\\n" "${DOCS_RETIRED_INSTALL_PATTERNS[@]}"'],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=True,
    ).stdout.splitlines()
    binaries = [Path("/usr/bin/grep"), Path("/opt/homebrew/opt/grep/libexec/gnubin/grep")]
    for binary in binaries:
        if not binary.exists():
            continue
        for pattern in patterns:
            for sample in (
                "Settings → Apps → App store → Repositories",
                "Settings → Apps → Install app → ⋮ → Repositories",
            ):
                result = subprocess.run([str(binary), "-iE", pattern], input=sample, capture_output=True, text=True)
                assert result.stderr == ""
                assert result.returncode in {0, 1}
        result = subprocess.run(
            [str(binary), "-iE", patterns[-1]], input="Apps → App store", capture_output=True, text=True
        )
        assert result.returncode == 0 and result.stderr == ""


def test_release_docs_preserve_install_and_home_promises() -> None:
    for name in ("README.md", "ha-addon/README.md"):
        assert "Settings → Apps → Install app → ⋮ → Repositories" in (ROOT / name).read_text()
    docs = (ROOT / "ha-addon/mammamiradio/DOCS.md").read_text()
    assert "twelve" in docs.lower()
    assert "recorded" in docs.lower()
    assert "not part of 3.0.0" in docs
    assert "daylight" in docs and "preview" in docs and "Keep Home private" in docs
    assert "goes silent because" not in docs
    assert "falls back to stock copy or silence" not in docs
    guide = (ROOT / "docs/integrations/ha-integration.md").read_text()
    assert "2.10" in guide and "alpha" in guide and "shared Docker network" in guide
    assert "synthetic" in (ROOT / "docs/integrations/now-playing.md").read_text().lower()


@pytest.mark.parametrize(
    "domain",
    [
        "person",
        "device_tracker",
        "lock",
        "sensor",
        "binary_sensor",
        "switch",
        "light",
        "fan",
        "vacuum",
        "weather",
        "sun",
        "input_select",
        "input_button",
        "media_player",
        "climate",
        "cover",
    ],
)
@pytest.mark.parametrize(
    "name", ["docs/example.md", "tests/ordinary.py", "example.json", "template.html", "example.svg", "Dockerfile"]
)
def test_every_example_surface_requires_synthetic_entity_domains(domain, name):
    from scripts.public_tree_safety import scan_text

    poison = domain + ".recorded_household_value"
    violations = scan_text(name, repr(poison))
    assert [v.rule for v in violations] == ["non-synthetic-entity"]
    assert poison not in violations[0].diagnostic()
    assert not scan_text(name, repr(domain + ".example_device"))
    if name.endswith(".py"):
        assert not scan_text(name, domain + ".ordinary_attribute()")


@pytest.mark.parametrize("prefix,suffix", [(b"\0", b""), (b"", b"\0"), (b"\x89PNG\r\n\x1a\n\0", b"")])
@pytest.mark.parametrize("name", ["README.md", "Dockerfile", "example.py", "fake.mp3"])
def test_nul_cannot_hide_tracked_text(tmp_path, monkeypatch, prefix, suffix, name):
    from scripts import public_tree_safety as scanner

    (tmp_path / "scripts").mkdir()
    (tmp_path / "scripts/public-evidence-retention.json").write_text("{}")
    poison = "sensor." + "recorded_household_value"
    (tmp_path / name).write_bytes(prefix + repr(poison).encode() + suffix)
    monkeypatch.setattr(scanner, "tracked_paths", lambda root: [name])
    violations = scanner.scan_repository(tmp_path)
    assert {v.rule for v in violations} == {"unexpected-nul-in-text", "non-synthetic-entity"}
    assert all(poison not in v.diagnostic() for v in violations)


@pytest.mark.parametrize("encoding", ["utf-16", "utf-32"])
def test_scanner_decodes_wide_text(encoding):
    from scripts.public_tree_safety import scan_bytes

    poison = "switch." + "recorded_household_value"
    assert [v.rule for v in scan_bytes("README.md", poison.encode(encoding))] == ["non-synthetic-entity"]
    assert not scan_bytes("README.md", "switch.example_device".encode(encoding))
    assert scan_bytes("README.md", b"\xff\xfe\xff")[0].rule == "invalid-text-encoding"


@pytest.mark.parametrize(
    "name,header",
    [
        ("example.png", b"\x89PNG\r\n\x1a\n"),
        ("example.webp", b"RIFF\0\0\0\0WEBP"),
        ("example.woff2", b"wOF2"),
        ("example.mp3", b"ID3"),
        ("example.mp3", b"\xff\xfb"),
    ],
)
def test_binary_metadata_is_scanned_without_rejecting_media(name, header):
    from scripts.public_tree_safety import scan_bytes

    assert not scan_bytes(name, header + b"\0\x80\x81\0safe metadata\0")
    poison = "climate." + "recorded_household_value"
    violations = scan_bytes(name, header + b"\0\x80\x81\0" + poison.encode() + b"\0")
    assert [v.rule for v in violations] == ["non-synthetic-entity"]
    assert poison not in violations[0].diagnostic()


def test_public_functional_ids_are_exact_exceptions():
    from scripts.public_tree_safety import scan_text

    assert not scan_text("docs/example.md", "media_player.mammamiradio media_player.play_media light.turn_on sun.sun")
    assert scan_text("docs/example.md", "sensor.mammamiradio_" + "recorded_household_value")
    assert scan_text("docs/example.md", "media_player.play_media" + "_" + "recorded_household_value")


def test_encoded_and_nested_identifiers_keep_the_same_policy():
    from scripts.public_tree_safety import scan_bytes, scan_text

    poison = "sensor." + "recorded_household_value"
    assert scan_text("ordinary.py", f"body = b'{poison}'")
    assert not scan_text("ordinary.py", 'topic = "ambient.vacuum.vacuum.example_device"')
    assert scan_text("ordinary.py", f'topic = "ambient.sensor.{poison}"')
    for encoding in ("utf-16", "utf-32"):
        assert scan_bytes("README.md", ("sen\0sor." + "recorded_household_value").encode(encoding))
    for encoding in ("utf-16-le", "utf-16-be", "utf-32-le", "utf-32-be"):
        result = scan_bytes("example.mp3", b"ID3\0\xff" + poison.encode(encoding) + b"\0")
        assert {v.rule for v in result} == {"non-synthetic-entity"}


def test_explicit_document_nul_failure_is_redacted(tmp_path):
    path = tmp_path / "example.md"
    poison = "recorded_household_value"
    path.write_text("sen\0sor." + poison)
    result = _docs_check(path)
    assert result.returncode == 1
    assert "documentation file unreadable" in result.stdout
    assert poison not in result.stdout + result.stderr


@pytest.mark.parametrize("suffix", ["state", "attributes.unit_of_measurement"])
@pytest.mark.parametrize("name", ["docs/example.md", "ordinary.py", "template.html"])
def test_template_attribute_suffix_cannot_hide_entity(name, suffix):
    from scripts.public_tree_safety import scan_text

    poison = "sensor." + "recorded_household_value"
    expression = "{{ states." + poison + "." + suffix + " }}"
    assert {v.rule for v in scan_text(name, repr(expression))} == {"non-synthetic-entity"}
    assert not scan_text(name, repr(expression.replace(poison, "sensor.example_device")))
