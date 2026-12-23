"""A reachable but unmigrated audit store refuses; a failed audit write never relays driver text.

`test_ace097_recording_mandatory.py` pins the gate for a store that cannot be OPENED. This file pins
the two cases that sat beside it:

  1. **A store that opens but cannot hold the record.** A fresh database, or one part-way through
     its migrations, opens fine — so a gate that only opens the store let the statement run, and the
     recording INSERT then failed on the missing table. It now refuses with the same
     `audit_unavailable` refusal as the unreachable case, before the executor is reached.
  2. **A recording write that fails anyway.** The store can still break between the gate and the
     write. The caller then gets a classified sentence; the driver's own words, which quote our
     INSERT and name our tables, go to the server log only.

The warehouse is a SQLite file that does not exist until something connects to it, so its absence
after a call proves nothing executed, on either side of a process boundary. Every refusal test has a
control in this file that does execute, so a gate that always refused could not pass here.
"""

from __future__ import annotations

import io
import json
import shutil
import sqlite3
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

pytest.importorskip("pydantic")
pytest.importorskip("sqlglot")
pytest.importorskip("yaml")

REPO_ROOT = Path(__file__).resolve().parent.parent
PKG_SRC = REPO_ROOT / "packages" / "agami-core" / "src"
if str(PKG_SRC) not in sys.path:
    sys.path.insert(0, str(PKG_SRC))

import execute_sql  # noqa: E402
import guardrail  # noqa: E402
import mcp_harness  # noqa: E402
import store as store_module  # noqa: E402
import tools  # noqa: E402
from store import Store  # noqa: E402

PROFILE = "acme"
# Unsupported on purpose, as in the sibling file: `Store.connect` raises on it before any driver.
BROKEN_DB_URL = "mysql://not-a-supported-scheme/agami"
# Words that only reach a response if the driver's message, or our own SQL, was relayed into it.
DRIVER_WORDS = ("INSERT", "query_executions", "tool_calls", "no such table", "schema_migrations")


@pytest.fixture(autouse=True)
def _isolate():
    tools.set_injected_executor(None)
    yield
    tools.set_injected_executor(None)


def _write_model(root: Path) -> None:
    """A real one-table model, so a refusal here is the audit gate's and not `model_unavailable`."""
    import yaml

    (root / "subject_areas" / "sales" / "tables").mkdir(parents=True)
    (root / "datasource.yaml").write_text(
        yaml.safe_dump(
            {
                "datasource": "Shop",
                "version": 1,
                "storage_connections": [{"name": "c", "storage_type": "SQLite"}],
                "subject_areas": ["subject_areas/sales"],
            }
        )
    )
    (root / "subject_areas" / "sales" / "subject_area.yaml").write_text(
        yaml.safe_dump(
            {
                "name": "sales",
                "tables": [{"storage_connection": "c", "schema": "public", "table": "orders"}],
            }
        )
    )
    (root / "subject_areas" / "sales" / "tables" / "orders.yaml").write_text(
        yaml.safe_dump(
            {
                "name": "orders",
                "schema": "public",
                "storage_connection": "c",
                "grain": ["id"],
                "description": "orders",
                "columns": [{"name": "id", "type": "integer", "primary_key": True}],
            }
        )
    )


def _seed_warehouse(path: Path) -> None:
    con = sqlite3.connect(path)
    con.execute("CREATE TABLE orders (id INTEGER)")
    con.executemany("INSERT INTO orders (id) VALUES (?)", [(1,), (2,)])
    con.commit()
    con.close()


@pytest.fixture
def env(tmp_path, monkeypatch):
    """A served install whose app database exists and opens, but has never been migrated."""
    app_path = tmp_path / "app.db"
    sqlite3.connect(app_path).close()  # reachable: the file is there and opens
    app_db = "sqlite://" + str(app_path)

    artifacts = tmp_path / "artifacts"
    _write_model(artifacts / PROFILE)
    warehouse = tmp_path / "warehouse.db"

    monkeypatch.setenv("AGAMI_DB_URL", app_db)
    monkeypatch.delenv("APP_DATABASE_URL", raising=False)
    monkeypatch.setenv("AGAMI_ARTIFACTS_DIR", str(artifacts))
    monkeypatch.setenv("DATASOURCE_URL__ACME", f"sqlite:///{warehouse}")
    monkeypatch.delenv("AGAMI_ORG_ID", raising=False)
    return SimpleNamespace(app_db=app_db, tmp=tmp_path, warehouse=warehouse)


def _migrate(app_db: str, migrations_dir: Path | None = None) -> None:
    store = Store.connect(app_db)
    try:
        store.run_migrations(migrations_dir, overlay_dirs=[])
    finally:
        store.close()


def _executions(app_db: str) -> list[dict]:
    store = Store.connect(app_db)
    try:
        return store.query("SELECT status, sql FROM query_executions")
    finally:
        store.close()


class _SpyExecutor:
    """Records being asked, and fails the test loudly if it ever is."""

    def __init__(self) -> None:
        self.called = False

    def execute(self, sql, creds, *, profile=None, **kwargs):
        self.called = True
        raise AssertionError("the executor was reached with an audit store that cannot record")


def _stdio_call(capsys, arguments: dict) -> dict:
    """One `tools/call` through the stdio server, returning the JSON-RPC result it wrote."""
    capsys.readouterr()
    mcp_harness._handle_tools_call(7, {"name": "execute_sql", "arguments": arguments})
    return json.loads(capsys.readouterr().out)["result"]


# ---------------------------------------------------------------------------
# 1. A store that opens but cannot hold the record is refused before execution
# ---------------------------------------------------------------------------


def test_an_unmigrated_store_is_refused_before_the_executor(env):
    spy = _SpyExecutor()

    envelope = execute_sql.execute_guarded("SELECT id FROM orders", PROFILE, "sales", executor=spy)

    assert envelope.status == "refused"
    assert envelope.refusal.rule == guardrail.RULE_AUDIT_UNAVAILABLE
    assert spy.called is False


def test_a_partially_migrated_store_is_refused_too(env):
    """Only the first migration applied: `schema_migrations` exists, `query_executions` does not.

    The table being present is not the bar either — a later migration adds columns the writer fills,
    so a store missing any core migration cannot take the row.
    """
    first_only = env.tmp / "first_only"
    first_only.mkdir()
    first = sorted(store_module.MIGRATIONS_DIR.glob("*.sql"))[0]
    shutil.copy(first, first_only / first.name)
    _migrate(env.app_db, first_only)
    spy = _SpyExecutor()

    envelope = execute_sql.execute_guarded("SELECT id FROM orders", PROFILE, "sales", executor=spy)

    assert envelope.refusal.rule == guardrail.RULE_AUDIT_UNAVAILABLE
    assert spy.called is False


def test_the_refusal_reads_exactly_like_the_unreachable_one(env, monkeypatch):
    """One caller-facing sentence for every way the store cannot record: the caller's next step is
    the same for all of them, and telling them apart is the operator's job, from the log."""
    unmigrated = execute_sql.execute_guarded(
        "SELECT id FROM orders", PROFILE, "sales", executor=_SpyExecutor()
    )
    monkeypatch.setenv("AGAMI_DB_URL", BROKEN_DB_URL)
    unreachable = execute_sql.execute_guarded(
        "SELECT id FROM orders", PROFILE, "sales", executor=_SpyExecutor()
    )

    assert unmigrated.refusal == unreachable.refusal


def test_the_operator_log_says_why(env, caplog):
    with caplog.at_level("WARNING", logger="execute_sql.raw"):
        assert execute_sql._audit_store_reachable() is False

    warnings = [r for r in caplog.records if r.name == "execute_sql.raw"]
    assert len(warnings) == 1
    assert "could not verify the audit store migrations" in warnings[0].getMessage()
    assert "no such table" in str(warnings[0].exc_info[1])  # the specific cause, for the operator


@pytest.mark.parametrize("shipped", ["empty", "missing"])
def test_no_shipped_migrations_to_compare_against_is_refused(env, monkeypatch, caplog, shipped):
    """A package whose core migration directory is empty or absent cannot say what "current" is.

    Comparing against nothing would call any database with a `schema_migrations` table current —
    here one recording the first migration only, which cannot take the row. So it refuses."""
    first_only = env.tmp / "first_only"
    first_only.mkdir()
    first = sorted(store_module.MIGRATIONS_DIR.glob("*.sql"))[0]
    shutil.copy(first, first_only / first.name)
    _migrate(env.app_db, first_only)
    shipped_dir = env.tmp / "shipped"
    if shipped == "empty":
        shipped_dir.mkdir()
    monkeypatch.setattr(store_module, "MIGRATIONS_DIR", shipped_dir)
    spy = _SpyExecutor()

    with caplog.at_level("WARNING", logger="execute_sql.raw"):
        envelope = execute_sql.execute_guarded(
            "SELECT id FROM orders", PROFILE, "sales", executor=spy
        )

    assert envelope.refusal.rule == guardrail.RULE_AUDIT_UNAVAILABLE
    assert spy.called is False
    raw = [r for r in caplog.records if r.name == "execute_sql.raw"]
    assert raw and raw[0].exc_info is not None
    assert "no core migrations" in str(raw[0].exc_info[1])


def test_a_read_failure_is_logged_as_unverified_not_as_unmigrated(env, monkeypatch, caplog):
    """A dropped connection or a denied read says nothing about whether the store was migrated, so
    the operator log must not send them off to run migrations. The caller's refusal is unchanged."""
    _migrate(env.app_db)

    def _read_fails(self):
        raise RuntimeError("connection reset by peer")

    monkeypatch.setattr(Store, "unapplied_core_migrations", _read_fails)
    spy = _SpyExecutor()

    with caplog.at_level("WARNING", logger="execute_sql.raw"):
        envelope = execute_sql.execute_guarded(
            "SELECT id FROM orders", PROFILE, "sales", executor=spy
        )

    assert envelope.refusal.rule == guardrail.RULE_AUDIT_UNAVAILABLE
    assert spy.called is False
    message = [r for r in caplog.records if r.name == "execute_sql.raw"][0].getMessage()
    assert "could not verify" in message
    assert "never" not in message


def test_a_migrated_store_executes_and_records(env):
    """The control. Without it every refusal above passes on a gate that always refuses."""
    _migrate(env.app_db)
    _seed_warehouse(env.warehouse)
    tools.set_injected_executor(execute_sql.BUILTIN_EXECUTOR)

    body = json.loads(
        tools.TOOLS["execute_sql"]["handler"](
            {"sql": "SELECT id FROM orders", "datasource": PROFILE}
        )
    )

    assert body["status"] == "ok"
    assert [r["status"] for r in _executions(env.app_db)] == ["ok"]


def test_the_stdio_server_refuses_and_relays_nothing(env, capsys):
    """The issue's own repro: the default stdio surface and forked execution, on a fresh store.

    The child runs the gate, so the warehouse file never coming into existence is the proof that
    nothing executed."""
    result = _stdio_call(capsys, {"sql": "SELECT id FROM orders", "datasource": PROFILE})
    text = result["content"][0]["text"]

    assert json.loads(text)["refusal"]["rule"] == guardrail.RULE_AUDIT_UNAVAILABLE
    assert not env.warehouse.exists(), "the statement reached the warehouse with nothing recorded"
    assert not any(word in text for word in DRIVER_WORDS)


# ---------------------------------------------------------------------------
# 2. A recording write that fails after execution relays no driver text
# ---------------------------------------------------------------------------


def _store_that_breaks_after_the_gate(env) -> None:
    """Migrated, then the table dropped behind the migration record's back.

    The gate reads the record and passes, so this is the residual the gate cannot close — the store
    breaking between the check and the write — produced with a real driver error, not a stub.
    """
    _migrate(env.app_db)
    con = sqlite3.connect(env.app_db[len("sqlite://") :])
    con.execute("DROP TABLE query_executions")
    con.commit()
    con.close()


def test_a_failed_recording_write_reaches_the_caller_as_a_classified_sentence(env, capsys, caplog):
    _store_that_breaks_after_the_gate(env)
    _seed_warehouse(env.warehouse)
    tools.set_injected_executor(execute_sql.BUILTIN_EXECUTOR)

    with caplog.at_level("WARNING"):
        result = _stdio_call(capsys, {"sql": "SELECT id FROM orders", "datasource": PROFILE})
    text = result["content"][0]["text"]

    assert result["isError"] is True
    error = json.loads(text)["error"]
    assert error["kind"] == guardrail.RULE_AUDIT_UNAVAILABLE
    assert error["remediation"] == tools.AUDIT_WRITE_FAILED_MESSAGE
    assert not any(word in text for word in DRIVER_WORDS), text
    # The rows were not handed over either: no record, no answer.
    assert '"rows"' not in text
    # And the operator has the driver's own words, which are what they need to act.
    raw = [r for r in caplog.records if r.name == "execute_sql.raw"]
    assert raw and raw[0].exc_info is not None
    assert "query_executions" in str(raw[0].exc_info[1])


def test_the_exception_itself_carries_only_the_sentence(env):
    """The HTTP transport's SDK turns an escaping exception into `str(exc)` for the caller, outside
    any code of ours — so the exception's own text has to be the safe one, not just our handling."""
    _store_that_breaks_after_the_gate(env)
    _seed_warehouse(env.warehouse)
    tools.set_injected_executor(execute_sql.BUILTIN_EXECUTOR)

    with pytest.raises(tools.AuditWriteFailed) as caught:
        tools.TOOLS["execute_sql"]["handler"](
            {"sql": "SELECT id FROM orders", "datasource": PROFILE}
        )

    assert str(caught.value) == tools.AUDIT_WRITE_FAILED_MESSAGE
    assert caught.value.__cause__ is not None  # chained, so a traceback still shows the cause


def test_any_other_tool_exception_relays_no_raw_text_on_stdio(monkeypatch, capsys):
    """The serialisation point is the channel, so it is closed for every exception."""

    def _raises(arguments):
        raise RuntimeError('relation "query_executions" does not exist\nLINE 1: INSERT INTO ...')

    monkeypatch.setitem(
        tools.TOOLS, "execute_sql", {**tools.TOOLS["execute_sql"], "handler": _raises}
    )
    monkeypatch.setattr(mcp_harness.sys, "stderr", io.StringIO())

    result = _stdio_call(capsys, {"sql": "SELECT 1"})
    text = result["content"][0]["text"]

    assert result["isError"] is True
    error = json.loads(text)["error"]
    assert error["kind"] == "other"
    assert error["remediation"] == mcp_harness.UNEXPECTED_TOOL_FAILURE_MESSAGE
    assert not any(word in text for word in DRIVER_WORDS)
    assert "query_executions" in mcp_harness.sys.stderr.getvalue()  # the operator's channel


def test_locally_a_failed_write_is_still_swallowed(env, monkeypatch, tmp_path):
    """No store, no change: a laptop's jsonl write stays best-effort and the answer stands."""
    monkeypatch.delenv("AGAMI_DB_URL", raising=False)
    _seed_warehouse(env.warehouse)
    tools.set_injected_executor(execute_sql.BUILTIN_EXECUTOR)
    monkeypatch.setattr(tools, "_append_jsonl", lambda path, rec: False)

    body = json.loads(
        tools.TOOLS["execute_sql"]["handler"](
            {"sql": "SELECT id FROM orders", "datasource": PROFILE}
        )
    )

    assert body["status"] == "ok"
