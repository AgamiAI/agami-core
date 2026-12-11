"""The forked transport relays only the child's own config-error text, never the stream around it (#592).

Exits 2 (`dsn`) and 3 (`driver_missing`) carry this module's authored remediation, so the parent
relays it. It used to relay the child's WHOLE stderr for them, and stderr is shared: a Python warning
or a library log line written before the failure line, or anything written at shutdown after it,
reached `failure.message`. The served child now writes the authored message as one framed line, and
the parent relays that line's message and nothing else.
"""

from __future__ import annotations

import json
import logging
import os
import subprocess
import sys
from pathlib import Path

import execute_sql
import pytest
import tools

_SRC = Path(execute_sql.__file__).resolve().parent
_WARNING = "/srv/app/vendor/demo_driver.py:42: DeprecationWarning: demo driver deprecation"
_SHUTDOWN = "[demo] shutdown notice for /srv/app/settings.yaml"
_NO_CREDS = (
    "No warehouse credentials for profile [acme]. Set DATASOURCE_URL (or DATASOURCE_URL__ACME) in "
    "the environment.\nNever type credentials into chat — they belong in the environment or the file."
)
_NO_DRIVER = "snowflake-connector-python not installed. Run: pip install snowflake-connector-python"


def _framed(message: str) -> str:
    """What the served child writes for an authored failure: the line `main` writes."""
    return json.dumps({"failure": {"message": message}})


@pytest.mark.parametrize(
    ("code", "message"), [(2, _NO_CREDS), (3, _NO_DRIVER)], ids=["dsn", "driver"]
)
@pytest.mark.parametrize(
    ("before", "after"),
    [("", ""), (f"{_WARNING}\n", ""), ("", f"\n{_SHUTDOWN}"), (f"{_WARNING}\n", f"\n{_SHUTDOWN}")],
    ids=["alone", "noise before", "noise after", "noise both sides"],
)
def test_only_the_framed_message_reaches_the_caller(code, message, before, after) -> None:
    stderr = f"{before}{_framed(message)}{after}\n"
    assert tools._child_failure_message(code, stderr) == message


@pytest.mark.parametrize("code", [2, 3])
def test_unframed_text_is_never_relayed(code, caplog) -> None:
    """Bare text on an authored code is not the child's failure line, whatever it says: a child
    that framed nothing died before `main` wrote one, so the stream is whatever was on the way out."""
    stderr = f"{_WARNING}\n{_NO_CREDS}\n"
    with caplog.at_level(logging.ERROR):
        message = tools._child_failure_message(code, stderr)
    assert message == execute_sql.UNEXPECTED_FAILURE_MESSAGE
    # Kept for the operator, as for any stream the parent will not relay.
    assert any(_WARNING in r.getMessage() for r in caplog.records if r.name == "tools")


@pytest.mark.parametrize(
    "line",
    [
        json.dumps({"failure": {"message": 3}}),
        json.dumps({"failure": {"message": "   "}}),
        json.dumps({"failure": "No warehouse credentials"}),
        json.dumps({"refusal": {"message": _NO_CREDS}}),
        '{"failure": {"message": "truncated',
    ],
    ids=["not a string", "blank", "not an object", "another key", "not json"],
)
def test_a_malformed_frame_is_not_relayed(line) -> None:
    assert tools._child_failure_message(2, f"{line}\n") == execute_sql.UNEXPECTED_FAILURE_MESSAGE


@pytest.mark.parametrize("code", [4, 5, 7, 8, 9, 10])
def test_a_frame_never_relays_on_a_sanitized_code(code) -> None:
    """The frame is honoured on the authored codes only: on a driver-originated code the sentence is
    still rebuilt from the code, so a framed line there cannot carry driver text out."""
    kind = execute_sql.EXIT_TO_FAILURE_KIND[code]
    stderr = f"{_framed('HINT: column orders.internal_ref')}\n"
    assert tools._child_failure_message(code, stderr) == execute_sql._ERROR_MESSAGES[kind]


def test_a_non_config_failure_is_unchanged(caplog) -> None:
    """Exit 6 (`other`) is rebuilt, as before: the frame changes nothing for it."""
    stderr = f"{_WARNING}\n{execute_sql.UNEXPECTED_FAILURE_MESSAGE}\n"
    with caplog.at_level(logging.ERROR):
        assert tools._child_failure_message(6, stderr) == execute_sql.UNEXPECTED_FAILURE_MESSAGE


@pytest.mark.parametrize("after", ["", f"{_SHUTDOWN}\n"], ids=["alone", "noise after"])
def test_the_frame_starts_its_own_line_after_unterminated_text(capsys, after) -> None:
    """A library can leave stderr mid-line (a progress dot, a prompt with no newline). The frame
    must not be appended to that text, or the parent would not find it and would relay the generic
    sentence instead of the remediation."""
    sys.stderr.write("[demo] connecting to your-cluster.example.com ...")
    execute_sql._write_authored_failure(_NO_CREDS)
    sys.stderr.write(after)
    stderr = capsys.readouterr().err
    assert tools._child_failure_message(2, stderr) == _NO_CREDS


def _run_child(
    tmp_path: Path, env_extra: dict[str, str], prefix: str = ""
) -> subprocess.CompletedProcess[str]:
    """The executor CLI as the MCP tool forks it, with a stand-in driver that warns on import and,
    when `prefix` is given, also leaves that text on stderr with no newline after it."""
    site = tmp_path / "site"
    site.mkdir()
    (site / "sitecustomize.py").write_text(
        "import sys, warnings\n"
        "warnings.warn_explicit('demo driver deprecation', DeprecationWarning,\n"
        "                       '/srv/app/vendor/demo_driver.py', 42)\n"
        f"sys.stderr.write({prefix!r})\n",
        encoding="utf-8",
    )
    env = {
        k: v
        for k, v in os.environ.items()
        if not k.startswith("DATASOURCE_URL") and k != execute_sql.SERVED_CHILD_ENV
    }
    env.update(
        PYTHONPATH=os.pathsep.join([str(site), str(_SRC)]),
        PYTHONWARNINGS="always",
        AGAMI_ARTIFACTS_DIR=str(tmp_path / "artifacts"),
        **env_extra,
    )
    return subprocess.run(
        [sys.executable, "-m", "execute_sql", "--profile", "acme", "--sql", "SELECT 1"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        env=env,
        timeout=60,
        check=False,
    )


def test_a_real_child_frames_its_config_error(tmp_path) -> None:
    """End to end over a real fork: the warning is on the stream, and not in the message."""
    proc = _run_child(tmp_path, {execute_sql.SERVED_CHILD_ENV: "1"})
    assert proc.returncode == 2
    assert "demo_driver.py" in proc.stderr
    message = tools._child_failure_message(proc.returncode, proc.stderr)
    assert message.startswith("No warehouse credentials for profile [acme].")
    assert "demo_driver" not in message and "DeprecationWarning" not in message


def test_a_real_child_frames_after_an_unterminated_prefix(tmp_path) -> None:
    """End to end: a library's unterminated write before the failure still leaves the frame
    readable, and the prefix is not relayed."""
    proc = _run_child(tmp_path, {execute_sql.SERVED_CHILD_ENV: "1"}, prefix="[demo] loading")
    assert proc.returncode == 2
    assert "[demo] loading" in proc.stderr
    message = tools._child_failure_message(proc.returncode, proc.stderr)
    assert message.startswith("No warehouse credentials for profile [acme].")
    assert "[demo]" not in message


def test_a_command_line_child_still_writes_bare_text(tmp_path) -> None:
    """The frame is the served child's only: a person at their own command line, and the skill
    reading the CLI, still get the documented bare message."""
    proc = _run_child(tmp_path, {})
    assert proc.returncode == 2
    assert '{"failure"' not in proc.stderr
    assert "No warehouse credentials for profile [acme]." in proc.stderr
