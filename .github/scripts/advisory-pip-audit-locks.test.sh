#!/usr/bin/env bash
set -euo pipefail

script_dir=$(cd "$(dirname "$0")" && pwd)
locks_script=$script_dir/advisory-pip-audit-locks.sh
tmpdir=$(mktemp -d)
trap 'rm -rf "$tmpdir"' EXIT

fail() {
  echo "FAIL: $*" >&2
  exit 1
}

# Mock pip-audit: first lock fails; later locks must still run.
cat >"$tmpdir/pip-audit" <<'MOCK'
#!/usr/bin/env bash
case "$2" in
  requirements.lock) echo "mock fail requirements.lock" >&2; exit 1 ;;
  requirements-dev.lock) echo "mock ok requirements-dev.lock" ;;
  scripts/runtime/build.lock) echo "mock ok build.lock" ;;
  scripts/runtime/image-tools.lock) echo "mock ok image-tools.lock" ;;
  *) echo "unexpected: $*" >&2; exit 2 ;;
esac
MOCK
chmod +x "$tmpdir/pip-audit"
export PATH="$tmpdir:$PATH"

log=$("$locks_script" 2>&1) || rc=$?
rc=${rc:-0}
[[ $rc -eq 1 ]] || fail "expected exit 1 when any lock fails, got $rc"
grep -q requirements-dev.lock <<<"$log" || fail "requirements-dev.lock audit did not run"
grep -q build.lock <<<"$log" || fail "build.lock audit did not run"
grep -q image-tools.lock <<<"$log" || fail "image-tools.lock audit did not run"

echo "advisory-pip-audit-locks: ok"
