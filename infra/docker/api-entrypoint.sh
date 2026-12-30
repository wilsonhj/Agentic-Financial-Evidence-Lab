#!/bin/sh
# API container entrypoint: optionally bootstrap evidence blobs into the local
# storage directory, then serve uvicorn. Interim mechanism until object storage
# lands behind the StorageProvider seam (#427); the bundle carries only
# canonical text derived from public SEC filings plus the deployment-mode
# marker file, never credentials.
set -eu

if [ -n "${FEL_EVIDENCE_BUNDLE_URL:-}" ]; then
export FEL_STORAGE_DIR="${FEL_STORAGE_DIR:-/var/tmp/fel-evidence}"
python - <<'PYEOF'
import hashlib
import os
import sys
import tarfile
import tempfile
import urllib.request

url = os.environ["FEL_EVIDENCE_BUNDLE_URL"]
root = os.environ["FEL_STORAGE_DIR"]
expected = os.environ.get("FEL_EVIDENCE_BUNDLE_SHA256") or None
os.makedirs(root, exist_ok=True)

with urllib.request.urlopen(url, timeout=300) as response, tempfile.NamedTemporaryFile(
    suffix=".tar.gz"
) as tmp:
    while True:
        chunk = response.read(1 << 20)
        if not chunk:
            break
        tmp.write(chunk)
    tmp.flush()

    if expected is not None:
        digest = hashlib.sha256()
        with open(tmp.name, "rb") as stream:
            for block in iter(lambda: stream.read(1 << 20), b""):
                digest.update(block)
        if digest.hexdigest() != expected:
            print("evidence bundle sha256 mismatch; refusing to start", file=sys.stderr)
            sys.exit(1)

    with tarfile.open(tmp.name) as archive:
        archive.extractall(root, filter="data")

print(f"evidence bundle extracted into {root}", file=sys.stderr)
PYEOF
fi

exec uvicorn app.main:app --host 0.0.0.0 --port "${PORT}" --proxy-headers --no-server-header
