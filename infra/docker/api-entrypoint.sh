#!/bin/sh
# Interim reader-smoke bootstrap until object storage lands (#427). Configure
# both URL and SHA256 for the public filing bundle and a dedicated storage dir.
set -eu

if [ -n "${FEL_EVIDENCE_BUNDLE_URL:-}${FEL_EVIDENCE_BUNDLE_SHA256:-}" ]; then
export FEL_STORAGE_DIR="${FEL_STORAGE_DIR:-/var/tmp/fel-evidence}"
python - <<'PYEOF'
import gzip
import hashlib
import http.client
import io
import os
import re
import signal
import sys
import tarfile
import tempfile
from contextlib import closing
from pathlib import Path

# The initial bundle is 1.9 MiB compressed, 7 MiB expanded, 31 members.
MIB = 1024 * 1024
HOST = "raw.githubusercontent.com"
MARKER = ".reader-smoke-target"
root = Path(os.environ["FEL_STORAGE_DIR"])
target = os.environ.get("FEL_READER_SMOKE_TARGET", "")
expected = os.environ.get("FEL_EVIDENCE_BUNDLE_SHA256", "")
url = os.environ.get("FEL_EVIDENCE_BUNDLE_URL", "")


def download():
    # Only the dedicated public artifact. Do not follow redirects, pass
    # credentials or report URLs in logs. Bound the whole bootstrap as well
    # as individual socket operations.
    path = url.removeprefix(f"https://{HOST}")
    if not url.startswith(f"https://{HOST}/") or not re.fullmatch(
        r"/wilsonhj/Agentic-Financial-Evidence-Lab/"
        r"(?:evidence-bundle-neon-live-demo|[a-f0-9]{40})/fel-evidence-bundle\.tar\.gz",
        path,
    ):
        sys.exit("invalid evidence bundle URL")
    if not re.fullmatch(r"[a-fA-F0-9]{64}", expected):
        sys.exit("evidence bundle requires a SHA256 pin")
    if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_-]{2,79}", target):
        sys.exit("invalid reader smoke target")
    with closing(http.client.HTTPSConnection(HOST, timeout=15)) as connection:
        connection.request("GET", path)
        with connection.getresponse() as response:
            if response.status != 200:
                sys.exit("evidence bundle download failed")
            data = response.read(8 * MIB + 1)
    if len(data) > 8 * MIB:
        sys.exit("evidence bundle download too large")
    if hashlib.sha256(data).hexdigest() != expected.lower():
        sys.exit("evidence bundle sha256 mismatch")
    # Include tar headers, padding and extension records in the expansion cap.
    with gzip.GzipFile(fileobj=io.BytesIO(data)) as compressed:
        raw = compressed.read(32 * MIB + 1)
    if len(raw) > 32 * MIB:
        sys.exit("expanded evidence bundle too large")
    return raw


def validate(raw):
    files = {}
    with tarfile.open(mode="r:", fileobj=io.BytesIO(raw)) as archive:
        for count, member in enumerate(archive, 1):
            if count > 128:
                sys.exit("too many evidence bundle entries")
            name = member.name.removeprefix("./")
            if member.isdir() and name in {".", "text", "text/sha256"}:
                continue
            if (
                not member.isfile()
                or member.issparse()
                or name in files
                or not 0 < member.size <= 16 * MIB
            ):
                sys.exit("invalid evidence bundle entry")
            if name != MARKER and not re.fullmatch(r"text/sha256/[a-f0-9]{64}", name):
                sys.exit("unexpected evidence bundle path")
            with archive.extractfile(member) as source:
                data = source.read()
            if name == MARKER:
                if data != target.encode("ascii"):
                    sys.exit("evidence bundle target mismatch")
            elif name != "text/sha256/" + hashlib.sha256(data).hexdigest():
                sys.exit("invalid evidence content hash")
            data.decode("utf-8")  # The reader decodes canonical files as UTF-8.
            files[name] = data
    if MARKER not in files or len(files) < 2:
        sys.exit("incomplete evidence bundle")
    return files


def publish(files):
    # Never apply tar metadata or overwrite existing evidence. Reuse a populated
    # directory on restart only if it already holds the verified files.
    if root.is_symlink():
        sys.exit("invalid evidence directory")
    if root.exists() and any(root.iterdir()):
        if {p.relative_to(root).as_posix() for p in root.rglob("*")} != (
            set(files) | {"text", "text/sha256"}
        ):
            sys.exit("unexpected files in existing evidence directory")
        for name, data in files.items():
            path = root / name
            if (
                path.resolve() != root.resolve() / name
                or not path.is_file()
                or path.stat().st_size != len(data)
                or path.read_bytes() != data
            ):
                sys.exit("existing storage does not match the evidence bundle")
        return
    root.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=root.parent) as staging:
        stage = Path(staging)
        (stage / "text/sha256").mkdir(parents=True)
        for name, data in files.items():
            (stage / name).write_bytes(data)
        stage.rename(root)


signal.alarm(60)
try:
    publish(validate(download()))
except (OSError, EOFError, tarfile.TarError, http.client.HTTPException, ValueError):
    sys.exit("evidence bundle bootstrap failed")
print("evidence bundle verified", file=sys.stderr)
PYEOF
fi

exec uvicorn app.main:app --host 0.0.0.0 --port "${PORT}" "$@"
