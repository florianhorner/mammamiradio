#!/bin/sh
# Opt-in secret scan for commits that leave this checkout. Nothing runs until you install it.
#   sh .capy/gitleaks.sh install           install the pinned gitleaks into ~/.local/bin
#   sh .capy/gitleaks.sh install-hook      pin a copy of this script and install the pre-push hook that runs it
#   sh .capy/gitleaks.sh hook-wrapper      print the exact pre-push hook install-hook writes
#   sh .capy/gitleaks.sh scan <range>      scan the commits in a git revision range
#   sh .capy/gitleaks.sh pre-push <remote> <address>  hook entry point (reads git's pre-push stdin)
set -eu

VERSION=8.30.1
BIN_DIR="$HOME/.local/bin"
REQUIRED_MARKER="$HOME/.config/secret-scan/required"
LEAK_EXIT=3

is_zero() { case "$1" in *[!0]*) return 1 ;; *) return 0 ;; esac; }

die() { echo "secret-scan: $*" >&2; exit 1; }

checksum_for() {
  case "$1" in
    linux_x64) echo 551f6fc83ea457d62a0d98237cbad105af8d557003051f41f3e7ca7b3f2470eb ;;
    linux_arm64) echo e4a487ee7ccd7d3a7f7ec08657610aa3606637dab924210b3aee62570fb4b080 ;;
    darwin_arm64) echo b40ab0ae55c505963e365f271a8d3846efbc170aa17f2607f13df610a9aeb6a5 ;;
    *) die "no pinned gitleaks build for $1" ;;
  esac
}

platform() {
  os=$(uname -s | tr '[:upper:]' '[:lower:]')
  case "$(uname -m)" in
    x86_64|amd64) arch=x64 ;;
    aarch64|arm64) arch=arm64 ;;
    *) die "unsupported CPU $(uname -m)" ;;
  esac
  echo "${os}_${arch}"
}

sha256() {
  if command -v sha256sum >/dev/null 2>&1; then sha256sum "$1" | cut -d' ' -f1
  else shasum -a 256 "$1" | cut -d' ' -f1; fi
}

find_gitleaks() {
  if [ -x "$BIN_DIR/gitleaks" ]; then echo "$BIN_DIR/gitleaks"; return 0; fi
  command -v gitleaks 2>/dev/null || return 1
}

mark_required() { mkdir -p "$(dirname "$REQUIRED_MARKER")" && : > "$REQUIRED_MARKER"; }

install() {
  if [ -x "$BIN_DIR/gitleaks" ] && "$BIN_DIR/gitleaks" version 2>/dev/null | grep -qx "$VERSION"; then
    echo "secret-scan: gitleaks $VERSION already installed"
    mark_required
    return 0
  fi
  p=$(platform)
  want=$(checksum_for "$p")
  tmp=$(mktemp -d)
  trap 'rm -rf "$tmp"' EXIT
  tarball="gitleaks_${VERSION}_${p}.tar.gz"
  curl -fsSL --retry 3 -o "$tmp/$tarball" \
    "https://github.com/gitleaks/gitleaks/releases/download/v${VERSION}/${tarball}" \
    || die "download of $tarball failed"
  got=$(sha256 "$tmp/$tarball")
  [ "$got" = "$want" ] || die "checksum mismatch for $tarball"
  tar -xzf "$tmp/$tarball" -C "$tmp" gitleaks
  mkdir -p "$BIN_DIR"
  mv "$tmp/gitleaks" "$BIN_DIR/gitleaks.partial"
  chmod 755 "$BIN_DIR/gitleaks.partial"
  mv "$BIN_DIR/gitleaks.partial" "$BIN_DIR/gitleaks"
  mark_required
  echo "secret-scan: installed gitleaks $VERSION to $BIN_DIR"
}

realdir() { (cd "$1" 2>/dev/null && pwd -P); }

install_hook() {
  top=$(git rev-parse --show-toplevel)
  hooks=$(git rev-parse --git-path hooks)
  mkdir -p "$hooks"
  hooks_real=$(realdir "$hooks")
  # Husky 9 points core.hooksPath at .husky/_, whose stubs run the tracked .husky/<hook>.
  if [ "$hooks_real" = "$(realdir "$top/.husky/_" || true)" ]; then
    if [ -f "$hooks/pre-push" ] && grep -qs "gitleaks.sh pre-push" "$top/.husky/pre-push"; then
      echo "secret-scan: husky runs .husky/pre-push, which runs the scan"
      return 0
    fi
    die "husky owns the hooks here; add 'sh .capy/gitleaks.sh pre-push \"\$@\"' to .husky/pre-push"
  fi
  # A hooks directory outside this repository (a global core.hooksPath) is shared; never write there.
  case "$hooks_real/" in
    "$(realdir "$top")"/*|"$(realdir "$(git rev-parse --git-common-dir)")"/*) ;;
    *) die "core.hooksPath points outside this repository ($hooks_real); add 'sh .capy/gitleaks.sh pre-push \"\$@\"' to its pre-push by hand" ;;
  esac
  hook="$hooks/pre-push"
  marker="# secret-scan pre-push hook"
  if [ -f "$hook" ] && ! grep -q "$marker" "$hook"; then
    die "$hook exists and is not ours; add 'sh .capy/gitleaks.sh pre-push \"\$@\"' to it by hand"
  fi
  # The hook runs a copy pinned in the git directory, never the checkout's script, so a branch cannot change it.
  self="$0"
  [ -f "$self" ] || die "cannot find this script to pin it; run it as: sh .capy/gitleaks.sh install-hook"
  pinned=$(git rev-parse --path-format=absolute --git-common-dir)/secret-scan
  if [ -L "$pinned" ] || [ -L "$pinned/gitleaks.sh" ]; then die "$pinned is a link; remove it"; fi
  mkdir -p "$pinned"
  cp "$self" "$pinned/gitleaks.sh.partial"
  chmod 644 "$pinned/gitleaks.sh.partial"
  mv "$pinned/gitleaks.sh.partial" "$pinned/gitleaks.sh"
  hook_wrapper > "$hook.partial"
  chmod 755 "$hook.partial"
  mv "$hook.partial" "$hook"
  echo "secret-scan: pre-push hook installed at $hook (runs $pinned/gitleaks.sh)"
}

hook_wrapper() {
  cat <<'EOF'
#!/bin/sh
# secret-scan pre-push hook
s="$(git rev-parse --path-format=absolute --git-common-dir)/secret-scan/gitleaks.sh"
[ -f "$s" ] || { echo "secret-scan: pinned scanner $s missing; push blocked (run: sh .capy/gitleaks.sh install-hook)" >&2; exit 1; }
exec sh "$s" pre-push "$@"
EOF
}

scan() {
  g=$(find_gitleaks) || die "gitleaks not found; run: sh .capy/gitleaks.sh install"
  # gitleaks exits 0 on a range git cannot resolve, so resolve it first (word splitting is intended).
  set -f
  # shellcheck disable=SC2086
  git rev-list $1 -- >/dev/null 2>&1 || die "cannot resolve commit range $1"
  # Default rules only: a .gitleaks.toml or gitleaks:allow comment in the scanned commits cannot
  # switch the scan off. The source is the git directory, not the worktree, because gitleaks
  # always reads <source>/.gitleaksignore. -m adds merge commits' own changes; --text keeps
  # files that .gitattributes marks binary or -diff in the scanned patch.
  src=$(git rev-parse --absolute-git-dir)
  cfg=$(mktemp -d)
  printf '[extend]\nuseDefault = true\n' > "$cfg/gitleaks.toml"
  : > "$cfg/.gitleaksignore"
  rc=0
  "$g" git --no-banner --verbose --redact --exit-code "$LEAK_EXIT" --ignore-gitleaks-allow \
    --config "$cfg/gitleaks.toml" --gitleaks-ignore-path "$cfg" --log-opts="-m --text --no-color $1" "$src" || rc=$?
  rm -rf "$cfg"
  case "$rc" in
    0) ;;
    "$LEAK_EXIT") die "possible secret in commits $1 (remove it from those commits; the finding above is redacted)" ;;
    *) die "gitleaks failed (exit $rc) while scanning $1; this is a scanner error, not a finding" ;;
  esac
}

# Prints what to leave out of a scan: the branch tips the push address holds right now, whatever this copy believes.
# Limit: with well over 3,000 branches there, the list gets too long for one command and the push is refused.
known_at() {
  # Ask through an alias: git would rewrite the bare address again, or read it as the name of a remote.
  # (--config-env takes an address with "=" in it, -c does not.)
  alias="url.$1.insteadOf=PUSH_ADDRESS"
  export PUSH_ADDRESS=push-address:
  tips=$(git --config-env="$alias" ls-remote --heads -- push-address: 2>/dev/null | cut -f1)
  [ -n "$tips" ] || return 0
  # Get the tips this copy lacks, so an address that is ahead does not force a scan of the whole history.
  # shellcheck disable=SC2086
  git --config-env="$alias" fetch --quiet --no-tags --no-write-fetch-head -- push-address: $tips >/dev/null 2>&1 || :
  tips=$(echo "$tips" | GIT_NO_LAZY_FETCH=1 git cat-file --batch-check='%(objecttype) %(objectname)' \
    | sed -n 's/^commit//p' | tr -d '\n')
  [ -z "$tips" ] || echo " --not$tips"
}

pre_push() {
  remote="${1:-}"
  address="${2:-}"
  unset held
  if ! find_gitleaks >/dev/null; then
    # Fail closed where `install` ran (it leaves a marker); warn elsewhere.
    if [ -f "$REQUIRED_MARKER" ]; then die "gitleaks missing but required here; run: sh .capy/gitleaks.sh install"; fi
    echo "secret-scan: gitleaks not installed, skipping the pre-push scan" >&2
    exit 0
  fi
  while read -r line; do
    # The source can contain spaces (git push origin ':/some words:refs/heads/x'), so split from the right.
    remote_sha=${line##* }; line=${line% *}; line=${line% *}; local_sha=${line##* }
    is_zero "$local_sha" && continue
    if ! is_zero "$remote_sha" && git cat-file -e "$remote_sha^{commit}" 2>/dev/null; then
      range="$remote_sha..$local_sha"
    elif [ -n "$remote" ] && git remote | grep -qxF -- "$remote"; then
      # A new ref, or a tip never fetched: skip only what the push address holds. Ask it once per push.
      [ -n "${held+asked}" ] || held=$(known_at "$address" </dev/null)
      range="$local_sha$held"
    else
      # Push to a URL, not a named remote: nothing is known to be there, so scan the whole history.
      range="$local_sha"
    fi
    scan "$range"
  done
}

case "${1:-}" in
  install) install ;;
  install-hook) install_hook ;;
  hook-wrapper) hook_wrapper ;;
  scan) [ $# -eq 2 ] || die "usage: scan <range>"; scan "$2" ;;
  pre-push) shift; pre_push "$@" ;;
  *) die "usage: install | install-hook | hook-wrapper | scan <range> | pre-push <remote>" ;;
esac
