"""#784 — the hosted safety pass shares the server's in-memory model instead of rebuilding it per query.

The same cache already served the schema and the receipt (`tools.get_cached_org`). What must survive
the sharing is everything the per-query read used to give for free: the request's own org, the model
that is live NOW, and a refusal when the store cannot be asked.
"""

from __future__ import annotations

import json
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


def test_a_deploy_that_dies_before_its_version_still_applies_to_the_next_query(hosted):
    """Its rows are what the store serves. A copy in memory that outlived them would go on allowing a
    table the deploy was taking out of scope."""
    _deploy(hosted, "payroll", "v1")
    assert _rule("payroll") is None

    _write_rows(hosted, "orders")

    assert _rule("payroll") == guardrail.RULE_TABLE_SCOPE
    assert _rule("orders") is None


def test_two_orgs_with_one_datasource_name_never_share_a_model(hosted, builds):
    """One version string and one date between them, so the org is all that tells the two apart."""
    for org_id, table in (("org-a", "orders"), ("org-b", "refunds")):
        _write_rows(hosted, table, org_id)
        store = Store.connect(hosted)
        model_store.write_model_version(store, "acme", "v1", "2026-01-01T00:00:00", org_id=org_id)
        store.close()

    for _ in range(2):  # cold, then warm
        tools._current_org_ctx.set("org-a")
        assert _rule("orders") is None
        assert _rule("refunds") == guardrail.RULE_TABLE_SCOPE
        tools._current_org_ctx.set("org-b")
        assert _rule("refunds") is None
        assert _rule("orders") == guardrail.RULE_TABLE_SCOPE
    assert sorted(builds) == ["org-a", "org-b"]


def test_a_store_failure_refuses_even_with_the_model_in_memory(hosted, monkeypatch):
    _deploy(hosted, "orders", "v1")
    assert _rule("orders") is None

    def down(cls, url):
        raise sqlite3.OperationalError("could not connect")

    monkeypatch.setattr(Store, "connect", classmethod(down))
    assert _rule("orders") == guardrail.RULE_STORE_UNAVAILABLE


def test_a_model_removed_from_the_store_is_refused_even_with_a_copy_in_memory(hosted):
    """Its version row outlives it, so the version alone would keep answering for a model that is
    gone."""
    _deploy(hosted, "orders", "v1")
    assert _rule("orders") is None

    store = Store.connect(hosted)
    store.execute("DELETE FROM datasource_model")
    store.commit()
    store.close()

    assert _rule("orders") == guardrail.RULE_MODEL_UNAVAILABLE


def test_a_missing_model_is_looked_for_again_on_the_next_query(hosted):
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
    start = threading.Barrier(5, timeout=10)
    rules: list[str | None] = []

    def query() -> None:
        start.wait()
        rules.append(_rule("orders"))

    threads = [threading.Thread(target=query) for _ in range(5)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=10)

    assert rules == [None] * 5
    assert len(builds) == 1


def _model_of(*areas: tuple[str, str]) -> m.Datasource:
    """`_model`, with one (area, table) pair per subject area."""
    model = _model("placeholder")
    model.subject_areas = [
        m.SubjectArea(name=area, tables_defined=_model(table).subject_areas[0].tables_defined)
        for area, table in areas
    ]
    return model


@pytest.mark.parametrize("first_reader", ["guard", "schema"])
def test_a_deploy_landing_mid_read_never_leaves_a_mixed_model_in_memory(
    hosted, monkeypatch, first_reader
):
    """The rows are read in many statements. A deploy committing between two of them must not leave
    half of each model in memory, where every later query would be judged by it. The area is renamed
    because that mix declares no table at all, and an empty model is one table scope waves through."""
    store = Store.connect(hosted)
    store.execute("PRAGMA journal_mode = WAL")  # as Postgres: a reader does not block the writer
    model_store.write_datasource(store, "acme", _model_of(("sales", "orders")))
    model_store.write_model_version(store, "acme", "v1")
    store.close()

    real = Store.query
    landed: list[int] = []

    def query(self, sql, params=()):
        rows = real(self, sql, params)
        if "FROM subject_area" in sql and not landed:
            landed.append(1)
            writer = Store.connect(hosted)
            model_store.write_datasource(writer, "acme", _model_of(("returns", "refunds")))
            writer.close()
        return rows

    monkeypatch.setattr(Store, "query", query)
    if first_reader == "guard":
        _rule("orders")
    else:
        tools.get_cached_org("acme")
    assert landed

    assert _rule("secrets") == guardrail.RULE_TABLE_SCOPE
    # One whole model or the other, never neither and never both.
    assert sorted([_rule("orders") is None, _rule("refunds") is None]) == [False, True]


def test_one_orgs_slow_read_does_not_hold_up_another_org(hosted, monkeypatch):
    _deploy(hosted, "orders", "v1", org_id="org-a")
    _deploy(hosted, "refunds", "v1", org_id="org-b")
    real = model_store.load_datasource
    a_is_reading, b_is_done = threading.Event(), threading.Event()
    b_finished_first: list[bool] = []

    def load(*args, **kwargs):
        if kwargs["org_id"] == "org-a":
            a_is_reading.set()
            b_finished_first.append(b_is_done.wait(timeout=5))
        return real(*args, **kwargs)

    monkeypatch.setattr(model_store, "load_datasource", load)

    def ask(org_id: str, table: str) -> None:
        tools._current_org_ctx.set(org_id)
        if _rule(table) is None and org_id == "org-b":
            b_is_done.set()

    slow = threading.Thread(target=ask, args=("org-a", "orders"))
    slow.start()
    assert a_is_reading.wait(timeout=5)
    quick = threading.Thread(target=ask, args=("org-b", "refunds"))
    quick.start()
    quick.join(timeout=10)
    slow.join(timeout=10)

    assert b_finished_first == [True]


def test_a_whole_deploy_landing_mid_read_applies_to_the_next_query(hosted, monkeypatch):
    """What was read before it must not be filed under the version it wrote."""
    _deploy(hosted, "orders", "v1")
    real = model_store.load_datasource
    landed: list[int] = []

    def load(*args, **kwargs):
        model = real(*args, **kwargs)
        if not landed:
            landed.append(1)
            _deploy(hosted, "refunds", "v2")
        return model

    monkeypatch.setattr(model_store, "load_datasource", load)
    assert _rule("orders") is None  # read before the deploy landed

    assert _rule("orders") == guardrail.RULE_TABLE_SCOPE
    assert _rule("refunds") is None


def test_a_whole_tool_call_builds_the_model_once_across_every_consumer(
    hosted, builds, monkeypatch
):
    """The safety check, the engine check, the units and the receipt, through the real tool."""

    class Warehouse:
        def execute(self, sql, creds, *, profile):
            return execute_sql.ExecResult(columns=["id"], rows=[(1,)], truncated=False)

    def ask(table: str, version: str) -> dict:
        return json.loads(
            tools.tool_execute_sql(
                {"sql": f"SELECT id FROM {table}", "datasource": "acme", "model_version": version}
            )
        )

    monkeypatch.setattr(
        execute_sql, "_load_credentials", lambda profile, org_id="local": {"type": "postgres"}
    )
    monkeypatch.setattr(tools, "_INJECTED_EXECUTOR", Warehouse())
    _deploy(hosted, "orders", "v1")
    assert [ask("orders", "v1")["status"] for _ in range(2)] == ["ok", "ok"]
    assert len(builds) == 1

    _deploy(hosted, "refunds", "v2")
    assert ask("orders", "v2")["refusal"]["rule"] == guardrail.RULE_TABLE_SCOPE
    assert ask("refunds", "v2")["status"] == "ok"
    assert len(builds) == 2
