"""Guard: the registry key script turns the stored secret into the hex seed mcp-publisher reads.

`.github/scripts/mcp-registry-key.sh` runs only in the MCP registry workflow, so this exercises it
directly: the secret may be the 64-hex seed or the PEM OpenSSL wrote, with or without its line
breaks, and anything else must fail with a reason and without echoing the key.
"""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest

serialization = pytest.importorskip("cryptography.hazmat.primitives.serialization")
ed25519 = pytest.importorskip("cryptography.hazmat.primitives.asymmetric.ed25519")
rsa = pytest.importorskip("cryptography.hazmat.primitives.asymmetric.rsa")

# Assembled from parts so secret scanners don't read the fixtures as keys.
BEGIN, END = "-----BEGIN PRIVATE " + "KEY-----", "-----END PRIVATE " + "KEY-----"
SCRIPT = Path(__file__).resolve().parent.parent / ".github" / "scripts" / "mcp-registry-key.sh"
pytestmark = pytest.mark.skipif(shutil.which("bash") is None, reason="needs bash")


def _run(value: str | None) -> subprocess.CompletedProcess:
    env = {k: v for k, v in os.environ.items() if k != "MCP_PRIVATE_KEY"}
    if value is not None:
        env["MCP_PRIVATE_KEY"] = value
    return subprocess.run(["bash", str(SCRIPT)], env=env, capture_output=True, text=True, check=False)


def _pem(key) -> str:
    return key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
    ).decode()


def _seed(key) -> str:
    return key.private_bytes(
        serialization.Encoding.Raw, serialization.PrivateFormat.Raw, serialization.NoEncryption()
    ).hex()


@pytest.fixture
def key():
    return ed25519.Ed25519PrivateKey.generate()


def test_hex_seed_passes_through_lowercased(key):
    out = _run("  " + _seed(key).upper() + "\n")
    assert out.returncode == 0, out.stderr
    assert out.stdout.strip() == _seed(key)


def test_pem_becomes_the_seed(key):
    out = _run(_pem(key))
    assert out.returncode == 0, out.stderr
    assert out.stdout.strip() == _seed(key)


def test_pem_without_line_breaks_still_reads(key):
    # A one-line form field turns the PEM's newlines into spaces, or drops them.
    for flattened in (_pem(key).replace("\n", " "), _pem(key).replace("\n", "")):
        out = _run(flattened)
        assert out.returncode == 0, out.stderr
        assert out.stdout.strip() == _seed(key)


@pytest.mark.parametrize(
    "value, reason",
    [
        (None, "is not set"),
        ("   ", "is not set"),
        ("ab" * 31, "neither 64 hex characters nor a PEM"),
        ("ab" * 16 + " " + "ab" * 16, "neither 64 hex characters nor a PEM"),
        ("8c28EBC0oOjLi4MxHHvlgN/ePlVKBJ5zCGeNMjmGtpc=", "neither 64 hex characters nor a PEM"),
        (f"{BEGIN}\n!!!\n{END}", "not valid base64"),
        (f"{BEGIN}\nAAAA\n{END}", "not an Ed25519"),
    ],
)
def test_bad_values_fail_with_a_reason(value, reason):
    out = _run(value)
    assert out.returncode == 1
    assert out.stdout == "", "nothing may reach stdout, where the workflow captures the seed"
    assert "::error::" in out.stderr and reason in out.stderr, out.stderr


def test_a_non_ed25519_pem_fails_without_echoing_it():
    pem = _pem(rsa.generate_private_key(public_exponent=65537, key_size=2048))
    out = _run(pem)
    assert out.returncode == 1 and out.stdout == ""
    assert "not an Ed25519 private key" in out.stderr
    body = pem.splitlines()[1]
    assert body not in out.stderr, "the key must never be echoed"
