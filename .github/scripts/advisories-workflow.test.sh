#!/usr/bin/env bash
set -euo pipefail

repo_root=$(cd "$(dirname "$0")/../.." && pwd)
workflow=$repo_root/.github/workflows/advisories.yml

fail() {
  echo "FAIL: $*" >&2
  exit 1
}

[[ -f $workflow ]] || fail "missing $workflow"

scan_jobs=$(
  grep -E '^  [a-zA-Z0-9_-]+:$' "$workflow" | grep -v '^  track' | wc -l
)
# Expect separate JS and Python scan jobs (not one combined job).
[[ $scan_jobs -ge 2 ]] || fail "expected at least two scan jobs, found $scan_jobs"

grep -q '^  js-advisory-scan:$' "$workflow" || fail "missing js-advisory-scan job"
grep -q '^  py-advisory-scan:$' "$workflow" || fail "missing py-advisory-scan job"
grep -q '^  track-advisory-failure:$' "$workflow" || fail "missing track-advisory-failure job"

if awk '/^permissions:/{p=1; next} p && /^[a-z]/{exit} p' "$workflow" | grep -q 'issues: write'; then
  fail "workflow-level permissions must not include issues: write"
fi

awk '/^  track-advisory-failure:/{p=1} p && /^  [a-zA-Z0-9_-]+:$/ && !/^  track-advisory-failure:/{exit} p' "$workflow" |
  grep -q 'issues: write' ||
  fail "track-advisory-failure job must grant issues: write"

grep -q 'advisory-pip-audit-locks.sh' "$workflow" ||
  fail "Python scan must use advisory-pip-audit-locks.sh for all lockfiles"
grep -q 'advisory-pip-audit-locks.test.sh' "$workflow" ||
  fail "pull requests must run advisory-pip-audit-locks.test.sh"
grep -q 'advisories-workflow.test.sh' "$workflow" ||
  fail "pull requests must run advisories-workflow.test.sh"

grep -q 'needs:.*js-advisory-scan' "$workflow" ||
  fail "track job must need js-advisory-scan to read outcomes"
grep -q 'needs:.*py-advisory-scan' "$workflow" ||
  fail "track job must need py-advisory-scan to read outcomes"

echo "advisories-workflow structure: ok"
