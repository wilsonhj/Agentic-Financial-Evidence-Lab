"""Exercise startup offline, with an in-memory public filing and a stub API."""

import gzip
import hashlib
import io
import subprocess
import sys
import tarfile
from pathlib import Path

import pytest

SCRIPT = Path(__file__).parents[1] / "api-entrypoint.sh"
URL = (
    "https://raw.githubusercontent.com/wilsonhj/Agentic-Financial-Evidence-Lab/"
    "evidence-bundle-neon-live-demo/fel-evidence-bundle.tar.gz"
)
TARGET = "neon-live-demo"
TEXT = b"canonical filing"
KEY = "text/sha256/" + hashlib.sha256(TEXT).hexdigest()
MARKER = ".reader-smoke-target"


def bundle(*files: tuple[str, bytes], link: bool = False) -> bytes:
    stream = io.BytesIO()
    with tarfile.open(mode="w:gz", fileobj=stream) as archive:
        for name in (".", "./text", "./text/sha256"):
            directory = tarfile.TarInfo(name)
            directory.type = tarfile.DIRTYPE
            archive.addfile(directory)
        for name, contents in files:
            member = tarfile.TarInfo("./" + name)
            member.size = len(contents)
            archive.addfile(member, io.BytesIO(contents))
        if link:
            alias = tarfile.TarInfo("./text/sha256/" + "a" * 64)
            alias.type = tarfile.SYMTYPE
            alias.linkname = KEY
            archive.addfile(alias)
    return stream.getvalue()


VALID = bundle((KEY, TEXT), (MARKER, TARGET.encode()))


def run_api(tmp_path: Path, **env: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["/bin/sh", str(SCRIPT), "--proxy-headers", "--no-server-header"],
        env={"PATH": str(tmp_path), "PORT": "8080", **env},
        capture_output=True,
        text=True,
        timeout=10,
    )


@pytest.fixture
def api(tmp_path: Path) -> None:
    server = tmp_path / "uvicorn"
    server.write_text('#!/bin/sh\nprintf "%s\\n" "$FEL_STORAGE_DIR" "$*"\n')
    server.chmod(0o700)


@pytest.mark.usefixtures("api")
@pytest.mark.parametrize(
    ("storage", "expected"),
    [(None, "/var/tmp/fel-evidence"), ("", "/var/tmp/fel-evidence"), ("/custom", "/custom")],
)
def test_bundle_bootstrap_and_api_share_storage(
    tmp_path: Path, storage: str | None, expected: str
) -> None:
    stub = tmp_path / "python"
    stub.write_text('#!/bin/sh\nprintf "%s\\n" "$FEL_STORAGE_DIR"\n')
    stub.chmod(0o700)
    env = {"FEL_EVIDENCE_BUNDLE_URL": URL, "FEL_EVIDENCE_BUNDLE_SHA256": "a" * 64}
    if storage is not None:
        env["FEL_STORAGE_DIR"] = storage
    result = run_api(tmp_path, **env)
    result.check_returncode()
    assert result.stdout.splitlines()[:2] == [expected, expected]


@pytest.mark.usefixtures("api")
def test_starts_without_bundle_or_python(tmp_path: Path) -> None:
    result = run_api(tmp_path)
    result.check_returncode()
    assert result.stdout.splitlines() == [
        "",
        "app.main:app --host 0.0.0.0 --port 8080 --proxy-headers --no-server-header",
    ]


@pytest.fixture
def offline(tmp_path: Path, api: None) -> None:
    (tmp_path / "python").symlink_to(sys.executable)
    # Execute the real entrypoint, replacing just the network boundary. Any
    # accidental attempt to reach a real network fails before opening a socket.
    (tmp_path / "sitecustomize.py").write_text("""import http.client, os, socket
from pathlib import Path

def request(self, method, path):
    assert self.host == 'raw.githubusercontent.com' and method == 'GET'
    assert 'https://' + self.host + path == os.environ['FEL_EVIDENCE_BUNDLE_URL']
    Path(os.environ['PYTHONPATH'], 'requested').touch()

def response(self):
    stream = Path(os.environ['PYTHONPATH'], 'payload').open('rb')
    stream.status = int(os.environ.get('STATUS', '200'))
    return stream

def forbidden(*args, **kwargs):
    raise AssertionError('unexpected socket')

socket.getaddrinfo = forbidden
http.client.HTTPSConnection.request = request
http.client.HTTPSConnection.getresponse = response
""")


def bootstrap(
    tmp_path: Path, payload: bytes = VALID, **options: str
) -> subprocess.CompletedProcess[str]:
    (tmp_path / "payload").write_bytes(payload)
    env = {
        "PYTHONPATH": str(tmp_path),
        "FEL_EVIDENCE_BUNDLE_URL": URL,
        "FEL_EVIDENCE_BUNDLE_SHA256": hashlib.sha256(payload).hexdigest(),
        "FEL_STORAGE_DIR": str(tmp_path / "storage"),
        "FEL_READER_SMOKE_TARGET": TARGET,
        "FEL_DEPLOYMENT_MODE": "reader-smoke",
    }
    return run_api(tmp_path, **(env | options))


@pytest.mark.usefixtures("offline")
def test_valid_pinned_bundle_and_restart(tmp_path: Path) -> None:
    for _ in range(2):
        result = bootstrap(tmp_path)
        assert result.returncode == 0, result.stderr
        assert result.stdout.splitlines()[0] == str(tmp_path / "storage")
        assert (tmp_path / "storage" / KEY).read_bytes() == TEXT
        assert (tmp_path / "storage" / MARKER).read_text() == TARGET


@pytest.mark.usefixtures("offline")
@pytest.mark.parametrize(
    "options",
    [
        {"FEL_EVIDENCE_BUNDLE_URL": ""},
        {"FEL_EVIDENCE_BUNDLE_SHA256": ""},
        {"FEL_EVIDENCE_BUNDLE_SHA256": "not-a-sha"},
        {"FEL_EVIDENCE_BUNDLE_URL": URL.replace("https:", "http:")},
        {"FEL_EVIDENCE_BUNDLE_URL": URL + "?sensitive-query"},
        {"FEL_EVIDENCE_BUNDLE_URL": "https://other.example/bundle"},
    ],
)
def test_bad_config_refused_before_download(tmp_path: Path, options: dict[str, str]) -> None:
    result = bootstrap(tmp_path, VALID, **options)
    assert result.returncode != 0 and not result.stdout
    assert "sensitive-query" not in result.stderr
    assert not (tmp_path / "requested").exists()
    assert not (tmp_path / "storage").exists()


@pytest.mark.usefixtures("offline")
@pytest.mark.parametrize(
    ("payload", "options"),
    [
        (VALID, {"FEL_EVIDENCE_BUNDLE_SHA256": "0" * 64}),
        (VALID, {"STATUS": "302"}),
        (VALID, {"FEL_READER_SMOKE_TARGET": "other"}),
        (b"bad-gzip", {}),
        (b"x" * (8 * 1024 * 1024 + 1), {}),
        (gzip.compress(bytes(32 * 1024 * 1024 + 1)), {}),
        (bundle((KEY, TEXT)), {}),
        (bundle((MARKER, TARGET.encode())), {}),
        (bundle((MARKER, TARGET.encode()), (KEY, b"wrong")), {}),
        (bundle((MARKER, TARGET.encode()), (KEY, TEXT), (KEY, TEXT)), {}),
        (bundle((MARKER, TARGET.encode()), (KEY, TEXT), ("../escape", b"x")), {}),
        (bundle((MARKER, TARGET.encode()), (KEY, TEXT), link=True), {}),
    ],
    ids=[
        "wrong-pin",
        "redirect",
        "wrong-target",
        "gzip",
        "compressed-limit",
        "expanded-limit",
        "missing-marker",
        "missing-file",
        "wrong-content-key",
        "duplicate",
        "path",
        "link",
    ],
)
def test_bad_bundle_never_published_or_served(
    tmp_path: Path, payload: bytes, options: dict[str, str]
) -> None:
    result = bootstrap(tmp_path, payload, **options)
    assert result.returncode != 0 and not result.stdout
    assert not (tmp_path / "storage").exists()
    assert not (tmp_path / "escape").exists()
    assert "Traceback" not in result.stderr
    assert (tmp_path / "requested").exists()


@pytest.mark.usefixtures("offline")
def test_existing_storage_never_overwritten(tmp_path: Path) -> None:
    bootstrap(tmp_path).check_returncode()
    existing = tmp_path / "storage" / KEY
    existing.write_bytes(b"other evidence")
    result = bootstrap(tmp_path)
    assert result.returncode != 0 and not result.stdout
    assert existing.read_bytes() == b"other evidence"
