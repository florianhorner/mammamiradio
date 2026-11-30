#!/usr/bin/env bash
# Make the generator commits pinned by the imaging manifest available in a
# private copy or fork of the repository.
#
# The audio-pack validator reads generator inputs at the exact Git revision the
# manifest pins (`generator.revision`). That revision may be reachable only
# through a `provenance/audio-pack-<first 8 hex>` tag (docs/release-process.md,
# "Provenance tags"), and tags of this repository are not copied into a private
# copy or a fork. This script fetches each missing tag from the public
# repository over anonymous HTTPS; a copy's own remote may need credentials that
# a CI job does not keep.
#
# It never skips the proof. A revision that is already present is left alone;
# one that cannot be fetched, or whose tag does not lead to that exact commit,
# fails with exit 1, and the validator still checks every generated-source blob
# against the pinned commit afterwards.
#
# The default URL names the public repository literally; it changes together
# with a rename or transfer (see tests/repo/test_workflow_repository_guards.py).
#
# Env (for tests): PROVENANCE_MANIFEST, PROVENANCE_UPSTREAM_URL.

set -euo pipefail

MANIFEST="${PROVENANCE_MANIFEST:-mammamiradio/assets/imaging/manifest.json}"
UPSTREAM="${PROVENANCE_UPSTREAM_URL:-https://github.com/florianhorner/mammamiradio.git}"

REVISIONS=$(jq -r '[.sources[]? | .generator? | .revision? // empty] | unique | .[]' "$MANIFEST")

if [[ -z "$REVISIONS" ]]; then
  echo "No generator revision is pinned in $MANIFEST - nothing to fetch."
  exit 0
fi

while IFS= read -r revision; do
  if [[ ! "$revision" =~ ^[0-9a-f]{40}$ ]]; then
    echo "::error::Pinned generator revision '$revision' is not a full lowercase Git SHA."
    exit 1
  fi
  if git cat-file -e "${revision}^{commit}" 2>/dev/null; then
    echo "Generator revision $revision is already present."
    continue
  fi
  tag="provenance/audio-pack-${revision:0:8}"
  echo "Fetching tag $tag from $UPSTREAM"
  if ! git fetch --no-tags --quiet "$UPSTREAM" "refs/tags/${tag}:refs/tags/${tag}"; then
    echo "::error::Could not fetch tag '$tag' from the public repository, so generator revision $revision is not available."
    exit 1
  fi
  if ! git cat-file -e "${revision}^{commit}" 2>/dev/null; then
    echo "::error::Tag '$tag' was fetched but does not lead to generator revision $revision."
    exit 1
  fi
  echo "Generator revision $revision is now present."
done <<< "$REVISIONS"
