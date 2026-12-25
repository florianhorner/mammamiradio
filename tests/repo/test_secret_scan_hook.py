"""The optional pre-push secret scan in .capy/gitleaks.sh, run through real pushes to local repositories.

gitleaks itself is replaced by a stand-in that reads the same commits and looks for one marker word,
so these tests run offline and cover what the script decides: which commits are scanned and when a push stops.
"""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / ".capy" / "gitleaks.sh"
KEY = "made-up-key"

STAND_IN = f"""#!/bin/sh
for arg in "$@"; do
  case "$arg" in --log-opts=*) range="${{arg#--log-opts=}}" ;; esac
  source="$arg"
done
echo "$range" >> "$SCAN_LOG"
[ -z "${{SCANNER_BROKEN:-}}" ] || exit 2
# shellcheck disable=SC2086
patch="$(git --git-dir="$source" log -p $range)" || exit 2
if printf '%s\\n' "$patch" | grep -q '^+.*{KEY}'; then exit 3; fi
"""


class Checkout:
    """One contributor's repository with the hook installed, plus the environment it runs in."""

    def __init__(self, path: Path, env: dict[str, str]) -> None:
        self.path = path
        self.env = env

    def run(self, *cmd: str, **extra_env: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            cmd, cwd=self.path, env={**self.env, **extra_env}, capture_output=True, text=True, check=False
        )

    def git(self, *args: str) -> str:
        result = self.run("git", *args)
        assert result.returncode == 0, result.stderr
        return result.stdout.strip()

    def commit(self, name: str, text: str, message: str = "change") -> str:
        (self.path / name).write_text(text + "\n")
        self.git("add", name)
        self.git("commit", "-q", "-m", message)
        return self.git("rev-parse", "HEAD")

    def push(self, *args: str, **extra_env: str) -> subprocess.CompletedProcess[str]:
        return self.run("git", "push", *args, **extra_env)

    def scanned(self) -> list[str]:
        """The commits each scan covered since the last call, as `git log` ranges."""
        log = Path(self.env["SCAN_LOG"])
        ranges = log.read_text().splitlines() if log.exists() else []
        log.unlink(missing_ok=True)
        return ranges


@pytest.fixture
def checkout(tmp_path: Path) -> Checkout:
    # Git variables from outside (GIT_DIR in a hook, for example) would point these commands at another repository.
    env = {key: value for key, value in os.environ.items() if not key.startswith(("GIT_", "SCANNER_"))}
    env.update(
        HOME=str(tmp_path),
        GIT_CONFIG_GLOBAL=os.devnull,
        GIT_CONFIG_NOSYSTEM="1",
        SCAN_LOG=str(tmp_path / "scans.log"),
    )
    stand_in = tmp_path / ".local" / "bin" / "gitleaks"
    stand_in.parent.mkdir(parents=True)
    stand_in.write_text(STAND_IN)
    stand_in.chmod(0o755)

    path = tmp_path / "checkout"
    path.mkdir()
    repo = Checkout(path, env)
    repo.git("init", "-q", "-b", "main")
    repo.git("config", "user.email", "tests@example.com")
    repo.git("config", "user.name", "Test User")
    repo.git("config", "commit.gpgsign", "false")
    repo.commit("start.txt", "start")
    repo.git("remote", "add", "origin", _bare(repo, "origin"))
    repo.git("push", "-q", "origin", "main")
    installed = repo.run("sh", str(SCRIPT), "install-hook")
    assert installed.returncode == 0, installed.stderr
    return repo


def _bare(repo: Checkout, name: str) -> str:
    path = repo.path.parent / f"{name}.git"
    repo.git("init", "-q", "--bare", "-b", "main", str(path))
    return str(path)


def _tip(repo: Checkout, remote_path: str, branch: str) -> str:
    result = repo.run("git", f"--git-dir={remote_path}", "rev-parse", "-q", "--verify", f"refs/heads/{branch}")
    return result.stdout.strip()


def test_clean_push_goes_through(checkout: Checkout) -> None:
    before = checkout.git("rev-parse", "HEAD")
    after = checkout.commit("note.txt", "hello")

    result = checkout.push("origin", "main")

    assert result.returncode == 0, result.stderr
    assert _tip(checkout, checkout.git("remote", "get-url", "origin"), "main") == after
    assert [scan.split()[-1] for scan in checkout.scanned()] == [f"{before}..{after}"]


@pytest.mark.parametrize("branch", ["main", "new-branch"])
def test_key_in_an_earlier_commit_stops_the_push(checkout: Checkout, branch: str) -> None:
    origin = checkout.git("remote", "get-url", "origin")
    before = _tip(checkout, origin, branch)
    checkout.commit("key.txt", KEY)
    checkout.git("rm", "-q", "key.txt")
    checkout.git("commit", "-q", "-m", "remove it again")

    result = checkout.push("origin", f"HEAD:refs/heads/{branch}")

    assert result.returncode != 0
    assert "possible secret" in result.stderr
    assert _tip(checkout, origin, branch) == before


@pytest.mark.parametrize("setting", ["color.ui", "color.diff"])
def test_forced_git_colours_do_not_hide_a_key(checkout: Checkout, setting: str) -> None:
    checkout.git("config", setting, "always")
    checkout.commit("key.txt", KEY)

    assert checkout.push("origin", "main").returncode != 0


def test_source_with_spaces_is_scanned(checkout: Checkout) -> None:
    checkout.commit("key.txt", KEY, message="release 0 candidate")

    result = checkout.push("origin", ":/release 0 candidate:refs/heads/test")

    assert result.returncode != 0
    assert "possible secret" in result.stderr

    checkout.git("reset", "-q", "--hard", "HEAD~1")
    checkout.commit("note.txt", "hello", message="clean 0 words")
    result = checkout.push("origin", ":/clean 0 words:refs/heads/test")
    assert result.returncode == 0, result.stderr


def test_deleting_a_branch_needs_no_scan(checkout: Checkout) -> None:
    checkout.git("push", "-q", "origin", "main:refs/heads/old")
    checkout.scanned()

    result = checkout.push("origin", ":old")

    assert result.returncode == 0, result.stderr
    assert checkout.scanned() == []


def test_new_branch_scans_only_what_the_remote_does_not_have(checkout: Checkout) -> None:
    checkout.commit("key.txt", KEY)
    checkout.git("push", "-q", "--no-verify", "origin", "main")
    checkout.commit("note.txt", "hello")

    result = checkout.push("origin", "HEAD:refs/heads/feature")

    assert result.returncode == 0, result.stderr


def test_key_added_only_while_merging_stops_the_push(checkout: Checkout) -> None:
    checkout.git("switch", "-q", "-c", "side")
    checkout.commit("side.txt", "side")
    checkout.git("switch", "-q", "main")
    checkout.commit("note.txt", "hello")
    checkout.git("merge", "-q", "--no-commit", "side")
    checkout.commit("key.txt", KEY, message="merge side")
    assert len(checkout.git("log", "-1", "--format=%P").split()) == 2

    assert checkout.push("origin", "main").returncode != 0


def test_key_in_a_file_marked_binary_stops_the_push(checkout: Checkout) -> None:
    checkout.commit(".gitattributes", "*.lock binary")
    checkout.commit("deps.lock", KEY)

    assert checkout.push("origin", "main").returncode != 0


@pytest.mark.parametrize("change", ["pushurl", "second-url", "set-url", "rewritten", "remote-name"])
def test_key_known_only_to_another_address_stops_the_push(checkout: Checkout, change: str) -> None:
    checkout.commit("key.txt", KEY)
    checkout.git("push", "-q", "--no-verify", "origin", "main")
    origin = checkout.git("remote", "get-url", "origin")
    public = _bare(checkout, "public")
    if change == "pushurl":
        checkout.git("remote", "set-url", "--push", "origin", public)
    elif change == "second-url":
        checkout.git("remote", "set-url", "--add", "origin", public)
    elif change == "set-url":
        checkout.git("remote", "set-url", "origin", public)
    elif change == "rewritten":
        # Asking for the address git reports would lead back to the first one.
        checkout.git("config", f"url.{public}.pushInsteadOf", origin)
        checkout.git("config", f"url.{origin}.insteadOf", public)
    else:
        checkout.git("remote", "set-url", "--push", "origin", "../public.git")
        checkout.git("config", "remote.../public.git.url", origin)

    result = checkout.push("origin", "HEAD:refs/heads/feature")

    assert result.returncode != 0
    assert "possible secret" in result.stderr
    assert _tip(checkout, public, "feature") == ""


def test_variables_from_outside_do_not_switch_the_scan_off(checkout: Checkout) -> None:
    checkout.commit("key.txt", KEY)

    assert checkout.push("origin", "HEAD:refs/heads/feature", held=" --not --all").returncode != 0


def test_address_with_an_equals_sign_can_be_asked(checkout: Checkout) -> None:
    tip = checkout.commit("note.txt", "hello")
    odd = _bare(checkout, "a=b")
    checkout.git("push", "-q", "--no-verify", odd, "main")
    checkout.git("remote", "set-url", "origin", odd)

    assert checkout.push("origin", "HEAD:refs/heads/feature").returncode == 0
    assert checkout.scanned()[0].split()[-2:] == ["--not", tip]


@pytest.mark.parametrize("fork_is", ["behind", "ahead"])
def test_fork_accepts_a_clean_branch(checkout: Checkout, fork_is: str) -> None:
    """Old findings upstream must not stop a contributor, even if the fork's main is not the one they know."""
    checkout.commit("key.txt", KEY)
    fork = _bare(checkout, "fork")
    older = checkout.git("rev-parse", "HEAD")
    newer = checkout.commit("upstream.txt", "newer work upstream")
    known, fork_main = (newer, older) if fork_is == "behind" else (older, newer)
    checkout.git("push", "-q", "--no-verify", "origin", f"{known}:refs/heads/main")
    checkout.git("push", "-q", "--no-verify", fork, f"{fork_main}:refs/heads/main")

    contributor = Checkout(checkout.path.parent / "contributor", checkout.env)
    checkout.git("clone", "-q", "file://" + checkout.git("remote", "get-url", "origin"), str(contributor.path))
    contributor.git("config", "user.email", "tests@example.com")
    contributor.git("config", "user.name", "Test User")
    contributor.git("remote", "set-url", "--push", "origin", fork)
    assert contributor.run("sh", str(SCRIPT), "install-hook").returncode == 0
    contributor.commit("note.txt", "hello")
    contributor.scanned()

    result = contributor.push("origin", "HEAD:refs/heads/feature", "HEAD:refs/heads/second")

    assert result.returncode == 0, result.stderr
    assert [scan.split()[-2:] for scan in contributor.scanned()] == [["--not", fork_main]] * 2


def test_broken_scanner_stops_the_push(checkout: Checkout) -> None:
    checkout.commit("note.txt", "hello")

    result = checkout.push("origin", "main", SCANNER_BROKEN="1")

    assert result.returncode != 0
    assert "scanner error" in result.stderr


@pytest.mark.parametrize("required", [False, True])
def test_missing_gitleaks_stops_the_push_only_where_it_was_installed(
    checkout: Checkout, tmp_path: Path, required: bool
) -> None:
    (tmp_path / ".local" / "bin" / "gitleaks").unlink()
    if required:
        marker = tmp_path / ".config" / "secret-scan" / "required"
        marker.parent.mkdir(parents=True)
        marker.touch()
    # Hide a gitleaks that this machine may have on its own PATH.
    tools = tmp_path / "tools"
    tools.mkdir()
    for name in ("sh", "cat"):
        found = shutil.which(name)
        assert found
        (tools / name).symlink_to(found)

    result = checkout.run("sh", "-c", f"sh '{SCRIPT}' pre-push origin address </dev/null", PATH=str(tools))

    assert (result.returncode != 0) is required, result.stderr
    assert "gitleaks" in result.stderr
