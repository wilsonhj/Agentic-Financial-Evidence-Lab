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
export GH_REPO=example/test PR=12 HEAD_SHA=abcdef0123456789
export RESULT='{"verdict":"NOTES","summary":"Check this change."}'
export RUNNER_TEMP
RUNNER_TEMP=$(mktemp -d)
trap 'rm -rf "$RUNNER_TEMP"' EXIT

gh() {
  case "$*" in
    "pr view "*) echo "$current" ;;
    "api repos/$GH_REPO/issues/$PR/comments?"*" --paginate --jq "*)
      # Two pages: a human copying the marker, and an unrelated, newer bot comment.
      jq -r "$5" <<< "$comments"
      ;;
    "api --method "*)
      jq -e '.body | startswith("<!-- fel:claude-review -->\n**Claude review: NOTES** (advisory, `abcdef0`)\n\nCheck this change.")' >/dev/null
      echo "$3 $4"
      ;;
    *) echo "Unexpected gh command: $*" >&2; return 1 ;;
  esac
}

current=$HEAD_SHA
comments='[{"id":10,"user":{"login":"alice"},"body":"<!-- fel:claude-review -->\ncopy"}]
[{"id":14,"user":{"login":"github-actions[bot]"},"body":"Deployment complete"}]'
post() {
  current="$current" comments="$comments" bash -c "$(declare -f gh)
$step"
}
actual=$(post)
[[ $actual == "POST repos/$GH_REPO/issues/$PR/comments" ]]
comments='[{"id":11,"user":{"login":"github-actions[bot]"},"body":"<!-- fel:claude-review -->\nold"}]
'"$comments"
actual=$(post)
[[ $actual == "PATCH repos/$GH_REPO/issues/comments/11" ]]
current=def456
actual=$(post)
[[ -z $actual ]]
current=$HEAD_SHA
for RESULT in '{}' '{"verdict":"PASS","summary":"   "}' \
    '{"verdict":"GOOD","summary":"not a verdict"}' \
    '{"verdict":"NOTES","summary":"Check this change.","extra":true}' \
    "$RESULT $RESULT"; do
  if actual=$(post); then
    echo "Invalid review unexpectedly succeeded" >&2
    exit 1
  fi
  [[ -z $actual ]]
done
echo 'Claude review summary: ok'
