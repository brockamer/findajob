#!/usr/bin/env bash
# The "Action required" lines of a release page (#1434), for create-release.yml.
#
#   action_required.sh PREV CURRENT < labelled.tsv
#
# stdin: every merged PR labelled migration-required, one "<merge commit><TAB><number><TAB><title>"
# per line, with the full commit id.
# stdout: "- #<number> <title>" for each PR whose merge commit is in PREV..CURRENT, in stdin order.
# An empty PREV means a first release: the whole history of CURRENT counts.
#
# The commits decide. A date does not: a tag on a maintenance branch can be newer than PRs that
# merged to main and that this release is the first to ship. A commit subject does not either: some
# end with the issue's number instead of the PR's.
# tests/test_release_action_list.py runs this script.
set -euo pipefail

if [ "$#" -ne 2 ] || [ -z "$2" ]; then
  echo "usage: action_required.sh PREV CURRENT < labelled.tsv" >&2
  exit 2
fi

in_range=$(git rev-list "${1:+$1..}$2" --)

while IFS=$'\t' read -r commit number title; do
  if grep -qxF -- "$commit" <<<"$in_range"; then
    printf -- '- #%s %s\n' "$number" "$title"
  fi
done
