#!/usr/bin/env bash
# Audit all Python lockfiles; run every scan even when one fails (exit 1 if any failed).
set -euo pipefail

fail=0
pip-audit -r requirements.lock || fail=1
pip-audit -r requirements-dev.lock || fail=1
pip-audit -r scripts/runtime/build.lock || fail=1
pip-audit -r scripts/runtime/image-tools.lock || fail=1
exit "$fail"
