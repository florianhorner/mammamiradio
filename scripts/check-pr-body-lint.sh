#!/usr/bin/env bash
# PR-body editorial lint: applies the shared LINT_PATTERNS to a PR body file.
#
# Reuses the same patterns banned in public changelogs. Catches internal sprint
# labels, AI tool provenance, planning vocabulary, contributor archaeology, and
# process narrative in pull-request descriptions. Also applies PR_BODY_PATTERNS,
# which only the PR text check reads.
#
# Run locally:    bash scripts/check-pr-body-lint.sh <body-file>
# CI does not run this script: .github/workflows/pr-body-lint.yml gives
# scripts/lint-patterns.sh to the shared check in florianhorner/gh-workflows.
# Local hook:     an optional local pre-PR hook may chain this in when present
#                 in the project's scripts/ directory at gh pr create time.

set -euo pipefail

if [ "$#" -ne 1 ]; then
  echo "Usage: $0 <body-file>" >&2
  exit 2
fi

BODY_FILE="$1"

if [ ! -f "$BODY_FILE" ]; then
  echo "ERROR: body file '$BODY_FILE' not found." >&2
  exit 2
fi

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# A broken pattern source is a gate error (exit 2) — never a violation (1),
# never clean (0). The readability check must come first: bash aborts a
# non-interactive shell outright when source targets a missing file, so an
# if-guard alone can never catch that case.
if [ ! -r "$SCRIPT_DIR/lint-patterns.sh" ]; then
  echo "ERROR: pattern source '$SCRIPT_DIR/lint-patterns.sh' is missing or unreadable." >&2
  exit 2
fi
# lint-patterns.sh adds PR_BODY_PATTERNS for this target.
# shellcheck disable=SC2034
TARGET="pr-body"
# shellcheck source=scripts/lint-patterns.sh
if ! source "$SCRIPT_DIR/lint-patterns.sh"; then
  echo "ERROR: could not load '$SCRIPT_DIR/lint-patterns.sh'." >&2
  exit 2
fi
if [ "${#LINT_PATTERNS[@]}" -eq 0 ]; then
  echo "ERROR: LINT_PATTERNS is empty — nothing would be linted." >&2
  exit 2
fi

# Leave out the footer that Claude's cloud sessions add at the very end, as the
# shared check does. Only trailing lines go, so line numbers stay correct.
LINT_FILE="$(mktemp)" || { echo "ERROR: could not create a temporary file." >&2; exit 2; }
trap 'rm -f "$LINT_FILE"' EXIT
if ! FOOTER_RULE="$LINT_PLATFORM_FOOTER_RULE" FOOTER_LINE="$LINT_PLATFORM_FOOTER_LINE" awk '
  { raw[NR] = $0; line = $0; sub(/\r$/, "", line); text[NR] = line }
  END {
    n = NR
    while (n > 0 && text[n] ~ /^[[:space:]]*$/) n--
    last = NR
    if (n > 1 && text[n] ~ ENVIRON["FOOTER_LINE"] && text[n - 1] ~ ENVIRON["FOOTER_RULE"]) last = n - 2
    for (i = 1; i <= last; i++) print raw[i]
  }' < "$BODY_FILE" > "$LINT_FILE"; then
  echo "ERROR: could not read '$BODY_FILE'." >&2
  exit 2
fi

FAIL=0
HITS=0

for PAT in "${LINT_PATTERNS[@]}"; do
  # grep exit codes: 0 = match, 1 = no match, >1 = error. Only 1 may pass
  # silently — a pattern or read error must fail loudly, never read as clean.
  GREP_RC=0
  MATCHES=$(grep -nE "$PAT" "$LINT_FILE") || GREP_RC=$?
  if [ "$GREP_RC" -eq 1 ]; then
    continue
  fi
  if [ "$GREP_RC" -gt 1 ]; then
    echo "ERROR: pattern '$PAT' failed against '$BODY_FILE' (grep exit $GREP_RC)." >&2
    exit 2
  fi
  while IFS= read -r line; do
    echo "FAIL: PR body:${line%%:*}  [pattern: $PAT]"
    HITS=$((HITS + 1))
  done <<< "$MATCHES"
  FAIL=1
done

if [ "$FAIL" -ne 0 ]; then
  echo ""
  echo "Found $HITS editorial violation(s). PR bodies must not contain internal"
  echo "sprint labels, agent tool provenance, private links, planning vocabulary,"
  echo "contributor archaeology, process narrative, or notes about unfinished"
  echo "checks. Rewrite the body to describe user-visible outcomes only. See"
  echo "CLAUDE.md \"Changelog editorial boundary\"."
  exit 1
fi

echo "PR body lint clean."
exit 0
