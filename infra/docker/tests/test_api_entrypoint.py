"""Exercise the API entrypoint's process environment without a network or server."""

import subprocess
from pathlib import Path

import pytest


@pytest.mark.parametrize(
    ("storage", "expected"),
    [(None, "/var/tmp/fel-evidence"), ("", "/var/tmp/fel-evidence"), ("/custom", "/custom")],
)
def test_bundle_bootstrap_and_api_share_storage(tmp_path: Path, storage: str | None, expected: str):
    for command in ("python", "uvicorn"):
        stub = tmp_path / command
        stub.write_text('#!/bin/sh\nprintf "%s\\n" "$FEL_STORAGE_DIR"\n')
        stub.chmod(0o700)

    env = {"PATH": str(tmp_path), "PORT": "8080", "FEL_EVIDENCE_BUNDLE_URL": "file:///bundle"}
    if storage is not None:
        env["FEL_STORAGE_DIR"] = storage
    script = Path(__file__).parents[1] / "api-entrypoint.sh"
    result = subprocess.run(
        ["/bin/sh", str(script)], env=env, check=True, capture_output=True, text=True
    )
    assert result.stdout.splitlines() == [expected, expected]
