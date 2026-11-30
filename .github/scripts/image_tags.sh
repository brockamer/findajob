#!/usr/bin/env bash
# Image-tag rules for the GHCR image (#1378). Kept out of the workflow YAML so
# tests can drive it without git or docker.
#
# Usage:
#   image_tags.sh latest-decision <pushed-tag>
#       stdin: the repo's release tag names, one per line (may be empty).
#       stdout: one line, "yes: <reason>" or "no: <reason>".
#       exit 0 when the decision was made (yes or no), 2 on invalid usage.
#       `:latest` moves only when <pushed-tag> is a plain vX.Y.Z and no
#       higher plain vX.Y.Z exists. The pushed tag counts as present even when
#       stdin does not list it.
#   image_tags.sh is-plain <tag>
#       exit 0 when <tag> is a plain vX.Y.Z (no pre-release suffix), 1 otherwise.
#   image_tags.sh validate-retag <tag>
#       stdin: the repo's release tag names, one per line.
#       exit 0 when <tag> is a plain vX.Y.Z, is in the list, and its image
#       exists; exit 1 with a message on stderr otherwise. Any plain release
#       is accepted, not only the highest: rollback needs older tags.
#       env IMAGE_OWNER   the registry owner (required)
#       env IMAGE_INSPECT command that tests an image reference
#                         (default: docker buildx imagetools inspect)
set -euo pipefail

PLAIN_VERSION='^v[0-9]+\.[0-9]+\.[0-9]+$'

die() {
  echo "image_tags.sh: $*" >&2
  exit 1
}

is_plain_version() {
  [[ "$1" =~ $PLAIN_VERSION ]]
}

latest_decision() {
  local pushed="${1:-}"
  if ! is_plain_version "$pushed"; then
    cat >/dev/null  # drain stdin so an upstream pipe stage does not die of SIGPIPE
    echo "no: ${pushed} is not a plain vX.Y.Z release tag"
    return 0
  fi
  local highest
  highest="$( { cat; echo "$pushed"; } | grep -E "$PLAIN_VERSION" | sort -V | tail -n 1)"
  if [[ "$highest" == "$pushed" ]]; then
    echo "yes: ${pushed} is the highest release"
  else
    echo "no: ${highest} is higher than ${pushed}"
  fi
}

validate_retag() {
  local tag="${1:-}"
  # Check the shape first: nothing below uses the value before this passes.
  is_plain_version "$tag" || die "refusing '${tag}': not a plain vX.Y.Z release tag"
  local tags
  tags="$(cat)"
  grep -qxF -- "$tag" <<<"$tags" || die "refusing '${tag}': no such tag in the repository"
  [[ -n "${IMAGE_OWNER:-}" ]] || die "IMAGE_OWNER is not set"
  local inspect="${IMAGE_INSPECT:-docker buildx imagetools inspect}"
  # shellcheck disable=SC2086  # IMAGE_INSPECT is a command with arguments
  $inspect "ghcr.io/${IMAGE_OWNER}/findajob:${tag}" >/dev/null 2>&1 \
    || die "refusing '${tag}': no image ghcr.io/${IMAGE_OWNER}/findajob:${tag}"
}

case "${1:-}" in
  is-plain) shift; is_plain_version "${1:-}" ;;
  latest-decision) shift; latest_decision "$@" ;;
  validate-retag) shift; validate_retag "$@" ;;
  *) echo "usage: image_tags.sh is-plain|latest-decision|validate-retag <tag>" >&2; exit 2 ;;
esac
