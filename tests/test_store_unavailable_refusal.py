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
