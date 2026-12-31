"""#784 — the hosted safety pass shares the server's in-memory model instead of rebuilding it per query.

The same cache already served the schema and the receipt (`tools.get_cached_org`). What must survive
the sharing is everything the per-query read used to give for free: the request's own org, the model
that is live NOW, and a refusal when the store cannot be asked.
"""

from __future__ import annotations

import sqlite3
import sys
import threading
import time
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
import tools  # noqa: E402
from semantic_model import models as m  # noqa: E402
from store import Store  # noqa: E402


def _model(table: str) -> m.Datasource:
    """A model declaring one table, so which model the guard used shows in what it lets through."""
    return m.Datasource(
        datasource="Shop",
        storage_connections=[m.StorageConnection(name="c", storage_type="PostgreSQL")],
        subject_areas=[
            m.SubjectArea(
                name="sales",
                tables_defined=[
                    m.Table(
                        name=table,
                        schema="public",
                        storage_connection="c",
                        grain=["id"],
                        description=table,
                        columns=[m.Column(name="id", type="integer")],
                    )
                ],
            )
        ],
    )


def _write_rows(url: str, table: str, org_id: str = "local") -> None:
    """The first half of a deploy: the model rows, committed before the version is."""
    store = Store.connect(url)
    try:
        model_store.write_datasource(store, "acme", _model(table), org_id=org_id)
    finally:
        store.close()


def _write_version(url: str, version: str, org_id: str = "local") -> None:
    """The second half of a deploy: the version row, which marks it complete."""
    store = Store.connect(url)
    try:
        model_store.write_model_version(store, "acme", version, org_id=org_id)
    finally:
        store.close()


def _deploy(url: str, table: str, version: str, org_id: str = "local") -> None:
    _write_rows(url, table, org_id)
    _write_version(url, version, org_id)


@pytest.fixture
def hosted(tmp_path, monkeypatch):
    """A served deployment with a migrated, empty store and nothing on disk to fall back on."""
    url = "sqlite://" + str(tmp_path / "model.db")
    store = Store.connect(url)
    store.run_migrations()
    store.close()
    monkeypatch.setenv("AGAMI_DB_URL", url)
    monkeypatch.setenv("AGAMI_ARTIFACTS_DIR", str(tmp_path / "no_disk"))
    monkeypatch.delenv("AGAMI_ORG_ID", raising=False)
    monkeypatch.setattr(execute_sql, "_STORE_RETRY_DELAY_S", 0)
    return url


@pytest.fixture
def builds(monkeypatch):
    """One entry per model rebuilt from the store, by whichever caller; the rebuild itself is real."""
    real = model_store.load_datasource
    seen: list[str] = []

    def load(*args, **kwargs):
        seen.append(kwargs.get("org_id", "local"))
        return real(*args, **kwargs)

    monkeypatch.setattr(model_store, "load_datasource", load)
    return seen


def _rule(table: str) -> str | None:
    """The rule that refused a query on `table`, or None when the safety pass let it through."""
    _, verdict = execute_sql._model_safety(f"SELECT id FROM {table}", "acme", None)
    return verdict.rule if verdict is not None else None


def test_two_queries_on_one_version_build_the_model_once(hosted, builds):
    _deploy(hosted, "orders", "v1")

    assert _rule("orders") is None
    assert _rule("refunds") == guardrail.RULE_TABLE_SCOPE
    assert len(builds) == 1


def test_the_guard_and_the_schema_share_one_copy(hosted, builds):
    _deploy(hosted, "orders", "v1")

    served = tools.get_cached_org("acme")
    assert execute_sql._resolve_guard_model("acme") is served
    assert len(builds) == 1


def test_a_new_version_applies_to_the_next_query(hosted, builds):
    _deploy(hosted, "orders", "v1")
    assert _rule("orders") is None

    _deploy(hosted, "refunds", "v2")

    assert _rule("orders") == guardrail.RULE_TABLE_SCOPE
    assert _rule("refunds") is None
    assert len(builds) == 2


def test_a_restored_version_is_not_served_from_a_copy_read_mid_deploy(hosted):
    """v1 is live, v2's rows are in but its version is not, and a query lands: what it reads is v2's
    model under v1's name. Putting v1 back must not bring that copy back with it."""
    _write_version(hosted, "v1")
    _write_rows(hosted, "refunds")
    assert _rule("refunds") is None
    _write_version(hosted, "v2")

    # Restored before this process served anything under v2, so nothing evicted the copy above.
    _deploy(hosted, "orders", "v1")

    assert _rule("refunds") == guardrail.RULE_TABLE_SCOPE
    assert _rule("orders") is None


def test_two_orgs_with_one_datasource_name_never_share_a_model(hosted):
    """The same version string too, so the org is the only thing telling the two apart."""
    _deploy(hosted, "orders", "v1", org_id="org-a")
    _deploy(hosted, "refunds", "v1", org_id="org-b")

    for _ in range(2):  # cold, then warm
        tools._current_org_ctx.set("org-a")
        assert _rule("orders") is None
        assert _rule("refunds") == guardrail.RULE_TABLE_SCOPE
        tools._current_org_ctx.set("org-b")
        assert _rule("refunds") is None
        assert _rule("orders") == guardrail.RULE_TABLE_SCOPE


def test_a_store_failure_refuses_even_with_the_model_in_memory(hosted, monkeypatch):
    _deploy(hosted, "orders", "v1")
    assert _rule("orders") is None

    def down(cls, url):
        raise sqlite3.OperationalError("could not connect")

    monkeypatch.setattr(Store, "connect", classmethod(down))
    assert _rule("orders") == guardrail.RULE_STORE_UNAVAILABLE


def test_a_model_removed_from_the_store_is_unavailable_not_busy(hosted):
    """`None` is never kept, and a missing model is still told apart from a failed store."""
    _write_version(hosted, "v1")
    assert _rule("orders") == guardrail.RULE_MODEL_UNAVAILABLE

    _write_rows(hosted, "orders")
    assert _rule("orders") is None


def test_with_no_version_recorded_every_query_reads_the_model(hosted, builds):
    """Nothing says when such a model changes, so keeping it could serve an old one for good."""
    _write_rows(hosted, "orders")
    assert _rule("orders") is None

    _write_rows(hosted, "refunds")
    assert _rule("refunds") is None
    assert len(builds) == 2


def test_queries_arriving_together_build_the_model_once(hosted, monkeypatch):
    _deploy(hosted, "orders", "v1")
    real = model_store.load_datasource
    builds: list[int] = []

    def slow(*args, **kwargs):
        builds.append(1)
        time.sleep(0.2)  # wide enough that every thread below arrives while the first is building
        return real(*args, **kwargs)

    monkeypatch.setattr(model_store, "load_datasource", slow)
    start = threading.Barrier(5)
    rules: list[str | None] = []

    def query() -> None:
        start.wait()
        rules.append(_rule("orders"))

    threads = [threading.Thread(target=query) for _ in range(5)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert rules == [None] * 5
    assert len(builds) == 1
