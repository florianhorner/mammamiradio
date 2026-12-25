#!/usr/bin/env bash
# Shared editorial pattern source for changelog, PR-body, and public-doc lints.
#
# Sourced by:
#   - scripts/check-changelog-lint.sh   (CHANGELOG.md, ha-addon/.../CHANGELOG.md)
#   - scripts/check-pr-body-lint.sh     (PR body, before you publish it)
#   - scripts/check-issue-body-lint.sh  (issue body, before you publish it)
#   - the shared body lint in CI        (PR and issue bodies, see below)
#   - scripts/check-docs-safety.sh      (public install and operator guides)
#
# Each pattern is a POSIX extended regex (grep -E). Patterns are word-anchored or
# specific multi-word phrases to minimize false positives on legitimate text.
#
# These are mammamiradio's OWN patterns. The shared baseline lives in
# florianhorner/gh-workflows and adds the classes every repo needs — review
# archaeology, operator telemetry, process tallies — matched by grammatical
# SHAPE rather than literal phrase, so paraphrase does not walk through. CI
# passes this file to the reusable body-lint workflow as `extra_patterns` and
# the two sets are unioned.
#
# Overlap with the baseline is deliberate and must not be "cleaned up". The
# local check-*-lint.sh scripts source THIS FILE ALONE, so deleting a pattern
# because the baseline also has it silently drops changelog and issue coverage.
# That regression was caught by tests/workflows/test_issue_body_lint.sh.
#
# POSIX ERE only: identical behaviour required under BSD grep (macOS, local
# hook) and GNU grep (ubuntu-latest, CI). No lookahead, no non-capturing groups
# — a `(?:...)` construct sat on line 22 of this file for four months.

# shellcheck disable=SC2034  # consumed by sourcing scripts (check-changelog-lint.sh, check-pr-body-lint.sh, check-issue-body-lint.sh)
LINT_PATTERNS=(
  # Internal sprint / workstream labels
  'PR-[A-Z][0-9/]*[A-Z0-9]*'      # PR-A, PR-B/5, PR-C, PR-D/5, PR-F
  '\bWS[0-9]+(-[A-Z0-9]+)?'       # WS2, WS3, WS3-A, WS3-B, WS5, WS6
  '\b[Ff]inding #[0-9]+'          # finding #8, finding #11, Finding #1
  '\b[Ii]tem [0-9]+'              # Item 1, Item 19, Item 21
  '\bP[0-9]-[0-9]+\b'             # P0-1, P1-2, P1-3
  '\b[HM][0-9]+/[HM][0-9]+\b'     # H2/H3
  '\([HM][0-9]+\)'                # (M1), (M4), (H2/H3)
  '\bsoak window\b'
  '\blive session\b'
  '\b[Aa]pproach [A-Z]\b'         # Approach A, Approach B
  '\bConcept [A-Z][a-z]'          # Concept A Time-Horizon Stack
  '\bphase [A-Z]\b'               # phase A, phase B (lowercase)
  '\bPhase [A-Z][0-9]?\b'         # Phase A, Phase B1
  '\bPhase [0-9]+\b'              # Phase 1, Phase 2
  '\bTrack [A-Z]\b'               # Track A, Track B
  '\bleadership principles?\b'

  # Agent / tool provenance
  '/autoplan'
  '\bcodex review\b'
  '\bcodex independent review\b'
  '\bClaude review\b'
  '\bClaude Code\b'
  '\bConductor agent\b'
  '\bConductor session\b'
  '\boperator-honesty\b'

  # Cathedral / sacred vocabulary
  '\bcathedral\b'
  '\bsacred files?\b'
  '\bdomain naves?\b'
  '\bgod[- ]module\b'
  '\bnave\b'

  # Contributor archaeology
  '\bfirst outside contribution\b'
  '\bwork was superseded\b'
  '\bred tests ride green\b'
  '\binformed the later\b'
  '\bsuperseded\b'
  '\bConductor setup fails\b'
  '\bCLAUDE\.md\b'

  # Process narrative (PR-body specific — observed in PR #422)
  '\b[0-9]+ commits ahead\b'      # "32 commits ahead — picked up cleanly"
  '\bpicked up cleanly\b'
  '\bauto-decided\b'              # "auto-decided during review"
  '\bsoak verification\b'         # "soak verification on edge addon after merge"
  '\bdual-voice review\b'
  '🤖 Generated with'             # Claude Code / Conductor / Codex footers

  # Workspace / process archaeology (observed leaking to the public issue
  # tracker: post-mortem material about local machine state and review runs)
  'stash@\{'                      # git stash refs (stash@{0})
  '[Cc][Oo][Nn][Dd][Uu][Cc][Tt][Oo][Rr]-[Ww][Oo][Rr][Kk][Ss][Pp][Aa][Cc][Ee]-[Ll][Ii][Nn][Kk]'  # app-added private workspace footer
  '[Aa][Pp][Pp]\.[Cc][Oo][Nn][Dd][Uu][Cc][Tt][Oo][Rr]\.[Bb][Uu][Ii][Ll][Dd]/workspace([/?#]|$)'
  '[Cc][Oo][Nn][Dd][Uu][Cc][Tt][Oo][Rr]://'  # deep links embed prompts and local paths
  # Links into someone's Claude projects and sessions, and the lines Claude adds
  # around them. The product page claude.ai/code passes, and so does a
  # contributor with a full name such as Claude Example.
  '[Cc][Ll][Aa][Uu][Dd][Ee]\.[Aa][Ii]/+(code/*[/?][[:alnum:]]|project|session|chat/)'
  '[Cc]laude-projects-attribution'
  '[Rr]equested by .*[Pp]roject thread'
  '[Cc]o-[Aa]uthored-[Bb]y:[[:space:]]*[Cc]laude([[:space:]]*($|[<([,])|[[:space:]]+([0-9]|(Opus|Sonnet|Haiku|Fable)\b))'
  '[Cc]o-[Aa]uthored-[Bb]y:.*noreply@anthropic\.com'
  '[Cc]laude-[Ss]ession:'
  '\blocal-only\b'
  "\\bFlorian['’]?s( local)? machine\\b"
  '\babandoned (attempt|stash|design|branch)'
  '\badversarial(ly)? verif'      # review-squad lingo (adversarially verified)
  '\bfindings (raised|confirmed|refuted)\b'
  '\buntracked (code|files)\b'
)

# Notes about checks that nobody has done yet. Issues and changelogs may use
# these words, so only the PR text check reads them: scripts/check-pr-body-lint.sh
# sets TARGET, and in CI the shared body-lint workflow sets it from the `target`
# input in pr-body-lint.yml. When you update the pinned version of that workflow,
# make sure it still sets TARGET and still uses the footer line below.
PR_BODY_PATTERNS=(
  '(^|[^[:alnum:]])QA( (performed|status|result|scope))?( \([^)]*\))?[^[:alnum:].]*((not run|is|was|are|remains?|still|has been)[^[:alnum:]]+)?([Dd]eferred|DEFERRED)([[:space:]]*($|[^[:alnum:][:space:]])|[[:space:]]+(to|until|for|pending|because|per|as|since|before|by)\b)'
  'Classification[*_]*:[[:space:]*_]*((Player|Admin|Both|None)[^[:alnum:].]*)?[Dd]eferred'
  '[Dd]eferred to (the |a )?release[- ]candidate'
  'Not done yet'
  'Unverified([*_]*:|[[:space:]]+until\b)'
  '^[[:space:]>#*_-]*Unverified[[:space:]*_]*$'
)
if [ "${TARGET:-}" = "pr-body" ]; then
  LINT_PATTERNS+=("${PR_BODY_PATTERNS[@]}")
fi

# Claude's cloud sessions add these two lines to the end of a PR text on their
# own. The PR text checks skip the pair, but only with the plain product link. In
# CI this replaces the shared version of the second line, which would also skip a
# link to the session.
# shellcheck disable=SC2034  # consumed by check-pr-body-lint.sh and the shared check
LINT_PLATFORM_FOOTER_RULE='^---$'
# shellcheck disable=SC2034
LINT_PLATFORM_FOOTER_LINE='^_Generated by [[]Claude Code[]][(]https://claude[.]ai/code[)]_$'

# Home Assistant renamed the user-facing add-on store surface to Apps. Keep
# developer/API "add-on" language where it remains accurate; ban only retired UI paths.
# shellcheck disable=SC2034  # consumed by scripts/check-docs-safety.sh
DOCS_RETIRED_INSTALL_PATTERNS=(
  'Settings[[:space:]]*(→|>|&gt;)[[:space:]]*Add-ons'
  '[Aa]dd-on [Ss]tore'
  'Apps[[:space:]]*(→|>|&gt;)[[:space:]]*App store'
)

# Edge is a deliberate, manually cut channel. A merge to main may build an
# image, but Home Assistant sees no update until `make edge-release` advances
# the metadata pin. Keep this exact overclaim out of public channel copy.
# shellcheck disable=SC2016,SC2034  # literal backticks; consumed by scripts/check-docs-safety.sh
DOCS_RELEASE_TRUTH_PATTERNS=(
  '[Uu]pdates on every change merged to[[:space:]]+`?main`?'
)
