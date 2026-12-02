"""Launch review I2 — a model-store failure is refused as `store_unavailable`, not `model_unavailable`.

The guard's model read used to swallow every exception and fall through to "no semantic model could
be resolved", so a burst that filled the database's connection slots told the reader to deploy a
model that was already deployed. Now a database error is retried once, its class (never its text) is
logged, and a second failure is its own rule saying the service is busy. A model that is simply not
deployed is still `model_unavailable`.
"""

from __future__ import annotations

import logging
import sqlite3
import sys
from pathlib import Path

import pytest

pytest.importorskip("pydantic")
pytest.importorskip("sqlglot")

REPO_ROOT = Path(__file__).resolve().parent.parent
PKG_SRC = REPO_ROOT / "packages" / "agami-core" / "src"
if str(PKG_SRC) not in sys.path:
    sys.path.insert(0, str(PKG_SRC))

import execute_sql  # noqa: E402
import guardrail  # noqa: E402
import model_store  # noqa: E402
from semantic_model import models as m  # noqa: E402
from store import Store  # noqa: E402


def _org() -> m.Datasource:
    table = m.Table(
        name="orders",
        schema="public",
        storage_connection="c",
        grain=["id"],
        description="orders",
        columns=[m.Column(name="id", type="integer")],
    )
    return m.Datasource(
        datasource="Shop",
        storage_connections=[m.StorageConnection(name="c", storage_type="PostgreSQL")],
        subject_areas=[m.SubjectArea(name="sales", tables_defined=[table])],
    )


@pytest.fixture
def hosted(tmp_path, monkeypatch):
    """A served deployment whose store holds a model for `acme`, and nothing on disk to fall back on."""
    url = "sqlite://" + str(tmp_path / "model.db")
    s = Store.connect(url)
    s.run_migrations()
    model_store.write_datasource(s, "acme", _org())
    s.close()
    monkeypatch.setenv("AGAMI_DB_URL", url)
    monkeypatch.setenv("AGAMI_ARTIFACTS_DIR", str(tmp_path / "no_disk"))
    monkeypatch.setattr(execute_sql, "_STORE_RETRY_DELAY_S", 0)
    return url


def _failing_connect(monkeypatch, failures: int) -> list[int]:
    """Make the first `failures` store connects raise a driver error; count every attempt."""
    real = Store.connect.__func__
    calls: list[int] = []

    def connect(cls, url):
        calls.append(1)
        if len(calls) <= failures:
            raise sqlite3.OperationalError("could not connect: secret-host password=hunter2")
        return real(cls, url)

    monkeypatch.setattr(Store, "connect", classmethod(connect))
    return calls


def test_a_store_that_fails_twice_is_refused_as_busy_not_as_no_model(hosted, monkeypatch, caplog):
    calls = _failing_connect(monkeypatch, failures=2)

    with caplog.at_level(logging.WARNING):
        _, verdict = execute_sql._model_safety("SELECT id FROM orders", "acme", None)

    assert isinstance(verdict, guardrail.Refusal)
    assert verdict.rule == guardrail.RULE_STORE_UNAVAILABLE
    assert verdict.detail == "The service is busy — try again in a moment."
    assert verdict.reason == "undetermined"
    assert len(calls) == 2, "retried exactly once"
    lines = [r.getMessage() for r in caplog.records if "model store read failed" in r.getMessage()]
    assert lines and all("OperationalError" in line for line in lines)
    # The class only: a driver message can carry the DSN.
    assert "hunter2" not in caplog.text and "secret-host" not in caplog.text


def test_one_failure_then_success_is_retried_and_the_guard_runs(hosted, monkeypatch):
    calls = _failing_connect(monkeypatch, failures=1)

    _, verdict = execute_sql._model_safety("SELECT id FROM orders", "acme", None)
    assert verdict is None
    assert len(calls) == 2

    # The model really was read: an undeclared table is refused by scope, not by the store.
    _failing_connect(monkeypatch, failures=0)
    _, verdict = execute_sql._model_safety("SELECT id FROM secret", "acme", None)
    assert verdict.rule == guardrail.RULE_TABLE_SCOPE


def test_a_datasource_with_no_model_is_still_model_unavailable(hosted):
    _, verdict = execute_sql._model_safety("SELECT id FROM orders", "not_deployed", None)
    assert verdict.rule == guardrail.RULE_MODEL_UNAVAILABLE


def test_a_model_that_will_not_rebuild_is_not_called_busy(hosted, monkeypatch, caplog):
    """A bad stored model is not the database being down: no retry, no `store_unavailable`."""
    calls: list[int] = []

    def broken(*_a, **_k):
        calls.append(1)
        raise ValueError("model did not validate")

    monkeypatch.setattr(model_store, "load_datasource", broken)
    with caplog.at_level(logging.WARNING):
        _, verdict = execute_sql._model_safety("SELECT id FROM orders", "acme", None)

    assert verdict.rule == guardrail.RULE_MODEL_UNAVAILABLE
    assert len(calls) == 1
    assert "ValueError" in caplog.text and "did not validate" not in caplog.text


def test_store_unavailable_carries_the_before_model_receipt():
    """Its receipt must not claim "no model could be resolved" — that is the confusion it ends."""
    assert guardrail.RULE_STORE_UNAVAILABLE in guardrail.PRE_MODEL_RULES
    refusal = guardrail.refuse(guardrail.RULE_STORE_UNAVAILABLE, detail="d", remediation="r")
    receipt = execute_sql._refusal_receipt(refusal, "SELECT 1", "acme")
    assert guardrail.RECEIPT_BEFORE_MODEL in str(receipt)


def test_a_database_never_migrated_is_not_called_busy(tmp_path, monkeypatch):
    """A missing table is a deployment never set up: no retry, and still `model_unavailable`."""
    url = "sqlite://" + str(tmp_path / "unmigrated.db")
    monkeypatch.setenv("AGAMI_DB_URL", url)
    monkeypatch.setenv("AGAMI_ARTIFACTS_DIR", str(tmp_path / "no_disk"))
    calls = _failing_connect(monkeypatch, failures=0)

    _, verdict = execute_sql._model_safety("SELECT id FROM orders", "acme", None)

    assert verdict.rule == guardrail.RULE_MODEL_UNAVAILABLE
    assert len(calls) == 1


def test_a_store_that_stays_down_still_returns_the_refusal_through_the_tool(tmp_path, monkeypatch):
    """Copilot on #744: the audit preflight passes, then the store fails for both model reads and
    for the audit writes after them. The caller must get `store_unavailable`, not an error from the
    query row (`_record_execution`) or the tool-call row the transport writes (`record_tool_call`)."""
    import json

    import tools

    # A path that cannot be opened: sqlite raises "unable to open database file" on every connect.
    monkeypatch.setenv("AGAMI_DB_URL", "sqlite://" + str(tmp_path / "missing" / "app.db"))
    monkeypatch.setenv("AGAMI_ARTIFACTS_DIR", str(tmp_path / "no_disk"))
    monkeypatch.setattr(execute_sql, "_STORE_RETRY_DELAY_S", 0)
    monkeypatch.setattr(execute_sql, "_audit_store_reachable", lambda: True)

    class _Never:
        def execute(self, *a, **k):
            raise AssertionError("the statement ran with no model")

    tools.set_injected_executor(_Never())
    try:
        body = tools.tool_execute_sql({"sql": "SELECT id FROM orders", "datasource": "acme"})
        tools.record_tool_call(
            name="execute_sql",
            arguments={"sql": "SELECT id FROM orders"},
            result_text=body,
            execution_ms=1,
            actor=None,
        )
    finally:
        tools.set_injected_executor(None)

    parsed = json.loads(body)
    assert parsed["status"] == "refused"
    assert parsed["refusal"]["rule"] == guardrail.RULE_STORE_UNAVAILABLE


def test_a_store_unavailable_refusal_is_recorded_when_the_store_is_back(hosted, monkeypatch):
    """Best-effort is still an attempt: a store that recovered keeps the refusal's row."""
    import tools

    env = guardrail.Envelope(
        status="refused",
        refusal=guardrail.refuse(guardrail.RULE_STORE_UNAVAILABLE, detail="d", remediation="r"),
        audit_id="b" * 32,
    )
    tools._emit(env, sql="SELECT id FROM orders", execution_ms=None, profile="acme")

    store = Store.from_env()
    try:
        rows = store.query("SELECT rule FROM query_executions")
    finally:
        store.close()
    assert [r["rule"] for r in rows] == [guardrail.RULE_STORE_UNAVAILABLE]


def test_any_other_refusal_still_fails_loudly_when_its_row_cannot_be_written(tmp_path, monkeypatch):
    """The exemption is one rule wide: a served `read_only` refusal whose row is lost still raises."""
    import tools

    monkeypatch.setenv("AGAMI_DB_URL", "sqlite://" + str(tmp_path / "missing" / "app.db"))
    env = guardrail.Envelope(
        status="refused",
        refusal=guardrail.refuse(guardrail.RULE_READ_ONLY, detail="d", remediation="r"),
        audit_id="c" * 32,
    )
    with pytest.raises(Exception):
        tools._emit(env, sql="DROP TABLE orders", execution_ms=None, profile="acme")
