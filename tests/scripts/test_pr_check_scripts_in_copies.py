"""Pull-request checks must work in a private copy or fork of the repository.

A copy carries the same files and history as ``main`` but none of its tags, and
its own remote needs credentials that a CI job does not keep. These tests run
the two scripts the Quality workflow depends on against local repositories built
to look like that, with the network replaced by local paths.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
ADMIN_SCRIPT = REPO_ROOT / "scripts" / "check-admin-standards.sh"
FETCH_SCRIPT = REPO_ROOT / "scripts" / "fetch-provenance-tags.sh"
ADMIN_FILE = "mammamiradio/web/templates/admin.html"

pytestmark = pytest.mark.skipif(shutil.which("jq") is None, reason="the scripts need jq")


def _env(**extra: str) -> dict[str, str]:
    env = {
        key: value for key, value in os.environ.items() if not key.startswith("GIT_") and not key.startswith("GITHUB_")
    }
    env.update(
        GIT_CONFIG_GLOBAL=os.devnull,
        GIT_CONFIG_SYSTEM=os.devnull,
        GIT_TERMINAL_PROMPT="0",
        LC_ALL="C",
        GIT_AUTHOR_NAME="t",
        GIT_AUTHOR_EMAIL="t@example.invalid",
        GIT_COMMITTER_NAME="t",
        GIT_COMMITTER_EMAIL="t@example.invalid",
    )
    env.update(extra)
    return env


def _git(cwd: Path, *args: str) -> str:
    done = subprocess.run(["git", *args], cwd=cwd, env=_env(), check=True, capture_output=True, text=True)
    return done.stdout.strip()


def _commit(repo: Path, name: str, content: str) -> str:
    path = repo / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content)
    _git(repo, "add", name)
    _git(repo, "commit", "-q", "-m", f"change {name}")
    return _git(repo, "rev-parse", "HEAD")


def _init(path: Path) -> Path:
    path.mkdir(parents=True)
    _git(path, "init", "-q", "-b", "main")
    return path


# --- scripts/check-admin-standards.sh ------------------------------------------------------------


def _pull_request_checkout(tmp_path: Path, *, full_history: bool, admin_changed: bool) -> Path:
    """A checkout shaped like a pull request in a copy: ``origin`` cannot be fetched from.

    ``full_history`` is ``fetch-depth: 0`` (every branch of ``origin`` is a
    remote-tracking ref); otherwise it is the default one-commit checkout.
    """
    upstream = _init(tmp_path / "upstream")
    _commit(upstream, "README.md", "base\n")
    _commit(upstream, ADMIN_FILE, "<html>base</html>\n")
    _git(upstream, "checkout", "-q", "-b", "pr")
    _commit(upstream, ADMIN_FILE if admin_changed else "docs/other.md", "changed\n")

    work = tmp_path / "work"
    if full_history:
        _git(tmp_path, "clone", "-q", str(upstream), str(work))
        _git(work, "checkout", "-q", "pr")
    else:
        _git(tmp_path, "clone", "-q", "--depth", "1", "--branch", "pr", upstream.as_uri(), str(work))
    # The copy's remote needs credentials the job does not keep.
    _git(work, "remote", "set-url", "origin", str(tmp_path / "no-such-remote"))
    return work


def _run_admin_check(work: Path, tmp_path: Path, body: str) -> subprocess.CompletedProcess[str]:
    event = tmp_path / "event.json"
    event.write_text(json.dumps({"pull_request": {"body": body}}))
    return subprocess.run(
        ["bash", str(ADMIN_SCRIPT)],
        cwd=work,
        env=_env(GITHUB_BASE_REF="main", GITHUB_EVENT_PATH=str(event)),
        capture_output=True,
        text=True,
    )


def test_admin_check_sees_the_change_with_full_history_when_origin_cannot_be_fetched(tmp_path: Path) -> None:
    # What `fetch-depth: 0` on the lint job gives: origin/main exists locally.
    work = _pull_request_checkout(tmp_path, full_history=True, admin_changed=True)

    unchecked = _run_admin_check(work, tmp_path, "no checklist")
    checked = _run_admin_check(work, tmp_path, "- [x] reviewed")

    assert f"Detected change to {ADMIN_FILE}" in unchecked.stdout
    assert unchecked.returncode == 1
    assert checked.returncode == 0, checked.stdout + checked.stderr


def test_admin_check_skips_when_no_admin_file_changed_with_full_history(tmp_path: Path) -> None:
    work = _pull_request_checkout(tmp_path, full_history=True, admin_changed=False)

    result = _run_admin_check(work, tmp_path, "no checklist")

    assert result.returncode == 0, result.stdout + result.stderr
    assert "standards check skipped" in result.stdout


def test_admin_check_cannot_work_from_a_one_commit_checkout_when_origin_cannot_be_fetched(tmp_path: Path) -> None:
    # The reason the lint job needs full history: with a one-commit checkout and an
    # origin that cannot be fetched, neither origin/main nor HEAD~1 exists.
    work = _pull_request_checkout(tmp_path, full_history=False, admin_changed=True)

    result = _run_admin_check(work, tmp_path, "- [x] reviewed")

    assert result.returncode != 0
    assert "HEAD~1" in result.stderr


# --- scripts/fetch-provenance-tags.sh ------------------------------------------------------------


def _copy_with_manifest(tmp_path: Path, revisions: list[str | None]) -> tuple[Path, Path]:
    """A repository without tags, and a manifest whose sources pin ``revisions``.

    ``None`` is a source with no generator (a recorded master).
    """
    work = _init(tmp_path / "copy")
    _commit(work, "README.md", "x\n")
    sources: list[dict] = [
        {"id": f"s{index}"} if revision is None else {"id": f"s{index}", "generator": {"revision": revision}}
        for index, revision in enumerate(revisions)
    ]
    manifest = tmp_path / "manifest.json"
    manifest.write_text(json.dumps({"sources": sources}))
    return work, manifest


def _run_fetch(work: Path, manifest: Path, upstream: Path | str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["bash", str(FETCH_SCRIPT)],
        cwd=work,
        env=_env(PROVENANCE_MANIFEST=str(manifest), PROVENANCE_UPSTREAM_URL=str(upstream)),
        capture_output=True,
        text=True,
    )


def _unreachable_tagged_commit(upstream: Path) -> str:
    """A commit that no branch reaches, kept fetchable only by its provenance tag."""
    _git(upstream, "checkout", "-q", "-b", "gen")
    revision = _commit(upstream, "generator/input.txt", "pinned\n")
    _git(upstream, "tag", f"provenance/audio-pack-{revision[:8]}")
    _git(upstream, "checkout", "-q", "main")
    _git(upstream, "branch", "-q", "-D", "gen")
    return revision


def _has_commit(repo: Path, revision: str) -> bool:
    return (
        subprocess.run(
            ["git", "cat-file", "-e", f"{revision}^{{commit}}"], cwd=repo, env=_env(), capture_output=True
        ).returncode
        == 0
    )


def test_fetch_brings_in_a_missing_pinned_commit_through_its_tag(tmp_path: Path) -> None:
    upstream = _init(tmp_path / "upstream")
    _commit(upstream, "README.md", "x\n")
    revision = _unreachable_tagged_commit(upstream)
    work, manifest = _copy_with_manifest(tmp_path, [revision, None, revision])
    assert not _has_commit(work, revision)

    result = _run_fetch(work, manifest, upstream)

    assert result.returncode == 0, result.stdout + result.stderr
    assert _has_commit(work, revision)
    assert result.stdout.count("Fetching tag") == 1  # one fetch for a revision pinned twice


def test_fetch_leaves_a_present_commit_alone_without_touching_the_network(tmp_path: Path) -> None:
    work, manifest = _copy_with_manifest(tmp_path, [])
    head = _git(work, "rev-parse", "HEAD")
    manifest.write_text(json.dumps({"sources": [{"generator": {"revision": head}}]}))

    result = _run_fetch(work, manifest, tmp_path / "no-such-remote")

    assert result.returncode == 0, result.stdout + result.stderr
    assert "already present" in result.stdout
    assert "Fetching" not in result.stdout


def test_fetch_fails_when_the_public_repository_has_no_such_tag(tmp_path: Path) -> None:
    upstream = _init(tmp_path / "upstream")
    _commit(upstream, "README.md", "x\n")
    revision = "1" * 40
    work, manifest = _copy_with_manifest(tmp_path, [revision])

    result = _run_fetch(work, manifest, upstream)

    assert result.returncode == 1
    assert "provenance/audio-pack-11111111" in result.stdout
    assert not _has_commit(work, revision)


def test_fetch_fails_when_the_tag_leads_to_a_different_commit(tmp_path: Path) -> None:
    upstream = _init(tmp_path / "upstream")
    _commit(upstream, "README.md", "x\n")
    _git(upstream, "tag", "provenance/audio-pack-22222222")  # a real commit, not the pinned one
    revision = "2" * 40
    work, manifest = _copy_with_manifest(tmp_path, [revision])

    result = _run_fetch(work, manifest, upstream)

    assert result.returncode == 1
    assert "does not lead to generator revision" in result.stdout
    assert not _has_commit(work, revision)


def test_fetch_fails_when_the_public_repository_cannot_be_reached(tmp_path: Path) -> None:
    work, manifest = _copy_with_manifest(tmp_path, ["3" * 40])

    result = _run_fetch(work, manifest, tmp_path / "no-such-remote")

    assert result.returncode == 1
    assert "Could not fetch tag 'provenance/audio-pack-33333333'" in result.stdout


@pytest.mark.parametrize("revision", ["abc123", "a" * 12, "a" * 39, "A" * 40, "1" * 39 + "g"])
def test_fetch_rejects_a_revision_that_is_not_a_full_lowercase_sha(tmp_path: Path, revision: str) -> None:
    work, manifest = _copy_with_manifest(tmp_path, [revision])

    result = _run_fetch(work, manifest, tmp_path / "no-such-remote")

    assert result.returncode == 1
    assert "not a full lowercase Git SHA" in result.stdout


def test_fetch_has_nothing_to_do_without_a_pinned_revision(tmp_path: Path) -> None:
    work, manifest = _copy_with_manifest(tmp_path, [None])

    result = _run_fetch(work, manifest, tmp_path / "no-such-remote")

    assert result.returncode == 0
    assert "nothing to fetch" in result.stdout


def test_the_real_manifest_pins_a_revision_the_script_can_read() -> None:
    revisions = subprocess.run(
        [
            "jq",
            "-r",
            "[.sources[]? | .generator? | .revision? // empty] | unique | .[]",
            str(REPO_ROOT / "mammamiradio/assets/imaging/manifest.json"),
        ],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.split()

    assert revisions, "the manifest pins no generator revision; the fetch step would be dead"


def test_the_default_upstream_is_the_public_repository() -> None:
    text = FETCH_SCRIPT.read_text()

    assert 'UPSTREAM="${PROVENANCE_UPSTREAM_URL:-https://github.com/florianhorner/mammamiradio.git}"' in text
