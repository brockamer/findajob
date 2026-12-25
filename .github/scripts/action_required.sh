#!/usr/bin/env bash
# The "Action required" lines of a release page (#1434), for create-release.yml.
#
#   action_required.sh PREV CURRENT < labelled.tsv
#
# stdin: every merged PR labelled migration-required, one "<number><TAB><title>" per line.
# stdout: "- #<number> <title>" for each PR whose commit is in PREV..CURRENT, in stdin order.
# An empty PREV means a first release: the whole history of CURRENT counts.
#
# The commits decide, never a date. A tag on a maintenance branch can be newer than PRs that
# merged to main and that this release is the first to ship.
# tests/test_release_action_list.py runs this script.
set -euo pipefail

if [ "$#" -ne 2 ] || [ -z "$2" ]; then
  echo "usage: action_required.sh PREV CURRENT < labelled.tsv" >&2
  exit 2
fi

range="${1:+$1..}$2"
# A squash commit ends with "(#N)"; a merge commit starts with "Merge pull request #N".
subjects=$(git log --format=%s "$range" --)
in_range=$(sed -nE 's/^.*\(#([0-9]+)\)$/\1/p; s/^Merge pull request #([0-9]+) .*$/\1/p' <<<"$subjects")

while IFS=$'\t' read -r number title; do
  if [ -n "$number" ] && grep -qx -- "$number" <<<"$in_range"; then
    printf -- '- #%s %s\n' "$number" "$title"
  fi
done
