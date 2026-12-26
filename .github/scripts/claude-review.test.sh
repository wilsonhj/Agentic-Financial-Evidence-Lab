#!/usr/bin/env bash
# Exercise the actual summary step without credentials or network access.
set -euo pipefail
cd "$(dirname "$0")/../.."
workflow=.github/workflows/claude-review.yml
step=$(awk '/^      - name: Post the summary$/ {found=1; next}
  found && /^        run: \|$/ {emit=1; next}
  emit && /^          / {print substr($0,11); next}
  emit && NF {exit}' "$workflow")
[[ -n $step ]]
export GH_REPO=example/test PR=12 HEAD_SHA=abcdef0123456789 BASE_REF=main
export RESULT='{"verdict":"NOTES","summary":"Check this change."}'
export RUNNER_TEMP
RUNNER_TEMP=$(mktemp -d)
trap 'rm -rf "$RUNNER_TEMP"' EXIT

gh() {
  case "$*" in
    "pr view "*) [[ -n $current ]] && echo "$current" ;;
    "api repos/$GH_REPO/issues/$PR/comments?"*" --paginate --jq "*)
      # Two pages: a human copying the marker, and an unrelated, newer bot comment.
      jq -r "$5" <<< "$comments"
      ;;
    "api --method "*)
      echo "$3 $4 $(jq -c .body)"
      ;;
    *) echo "Unexpected gh command: $*" >&2; return 1 ;;
  esac
}

notes='"<!-- fel:claude-review -->\n**Claude review: NOTES** (advisory, `abcdef0`)\n\nCheck this change."'
unusable='"<!-- fel:claude-review -->\n**Claude review: INCOMPLETE** (advisory, `abcdef0`)\n\nThe review returned no usable result. See the workflow run."'
current="$HEAD_SHA main"
comments='[{"id":10,"user":{"login":"alice"},"body":"<!-- fel:claude-review -->\ncopy"}]
[{"id":14,"user":{"login":"github-actions[bot]"},"body":"Deployment complete"}]'
post() {
  current="$current" comments="$comments" bash -c "$(declare -f gh)
$step"
}
actual=$(post)
[[ $actual == "POST repos/$GH_REPO/issues/$PR/comments $notes" ]]
comments='[{"id":11,"user":{"login":"github-actions[bot]"},"body":"<!-- fel:claude-review -->\nold"}]
'"$comments"
actual=$(post)
[[ $actual == "PATCH repos/$GH_REPO/issues/comments/11 $notes" ]]
# A newer commit, or a new base for the same commit.
for current in "def456 main" "$HEAD_SHA release"; do
  actual=$(post)
  [[ -z $actual ]]
done
# A failed lookup is an error, not a newer commit.
current=
if post; then
  echo "A failed head lookup unexpectedly succeeded" >&2
  exit 1
fi
current="$HEAD_SHA main"
# An unusable result must replace the earlier verdict.
for RESULT in '' '{}' '{"verdict":"PASS","summary":"   "}' \
    '{"verdict":"GOOD","summary":"not a verdict"}' \
    '{"verdict":"NOTES","summary":"Check this change.","extra":true}' \
    "$RESULT $RESULT"; do
  actual=$(post)
  [[ $actual == "PATCH repos/$GH_REPO/issues/comments/11 $unusable" ]]
done
echo 'Claude review summary: ok'
