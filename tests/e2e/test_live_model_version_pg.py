"""The live model version, read from a real Postgres (#364).

The bug this pins only exists on Postgres. `ORDER BY created_at DESC` puts NULLs FIRST there and last
on SQLite, so a store holding one undated row from before #364 reported that row as the live version
in production while every SQLite test passed. A test of the fix has to run where the bug did, which is
why this lives in the directory the Postgres job runs.

It writes the application's own tables, so it works in a schema of its own that is dropped at the end.
The corpus database's `public` schema is what the read-only role is granted, and the app tables do not
belong beside the warehouse the role-floor test reasons about.
"""

from __future__ import annotations

import sys
import threading
import time
import uuid
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))

import itdeps  # noqa: E402

itdeps.importorfail("psycopg2")

import harness  # noqa: E402

if not harness.PG_ENABLED:
    itdeps.skip_or_fail(
        "set AGAMI_IT_PG_PASSWORD to read the live model version from the compose fixture",
        module_level=True,
    )

import model_store  # noqa: E402
import psycopg2  # noqa: E402
from semantic_model import models as m  # noqa: E402
from store import Store  # noqa: E402

UNDATED_OLD = "ffff00000000"
DATED_LIVE = "1111aaaabbbb"


@pytest.fixture()
def store():
    """A migrated store in a throwaway schema, as the owner the fixture seeds with."""
    # The same guard `seed_postgres` applies: this creates and drops a schema, so only locally.
    assert harness.PG_HOST in harness.LOOPBACK_HOSTS
    schema = f"mv_{uuid.uuid4().hex[:12]}"
    owner = harness.pg_dsn(harness.PG_USER, harness.PG_PASSWORD)
    admin = psycopg2.connect(owner)
    admin.autocommit = True
    try:
        with admin.cursor() as cur:
            cur.execute(f"CREATE SCHEMA {schema}")
        s = Store.connect(f"{owner}?options=-csearch_path%3D{schema}")
        try:
            s.run_migrations()
            yield s
        finally:
            s.close()
    finally:
        with admin.cursor() as cur:
            cur.execute(f"DROP SCHEMA {schema} CASCADE")
        admin.close()


def _insert(store: Store, version: str, created_at: str | None) -> None:
    store.execute(
        "INSERT INTO model_version (org_id, datasource, version, created_at) VALUES (?, ?, ?, ?)",
        ("local", "main", version, created_at),
    )
    store.commit()


def test_an_undated_row_does_not_outrank_a_dated_one_on_postgres(store):
    _insert(store, UNDATED_OLD, None)
    _insert(store, DATED_LIVE, "2026-09-16T00:00:00.000000+00:00")
    # The control: the ordering the store used before #364 does pick the undated row on this
    # engine. Without it, a fixture that sorted NULLs last would let this test pass on nothing.
    before = store.query(
        "SELECT version FROM model_version WHERE org_id = ? AND datasource = ? "
        "ORDER BY created_at DESC, version DESC",
        ("local", "main"),
    )
    assert before[0]["version"] == UNDATED_OLD
    assert model_store.newest_model_version(store, "main") == DATED_LIVE


def test_writing_a_version_leaves_one_dated_row_on_postgres(store):
    _insert(store, UNDATED_OLD, None)
    model_store.write_model_version(store, "main", DATED_LIVE)
    rows = store.query("SELECT version, created_at FROM model_version WHERE datasource = 'main'")
    assert [r["version"] for r in rows] == [DATED_LIVE]
    assert rows[0]["created_at"]


# --- overlapping deploys (#784) ------------------------------------------------------------------
# Only here can two deploys of one datasource overlap: SQLite admits one writer at a time.


def _model(table: str) -> m.Datasource:
    column = m.Column(name="id", type="integer")
    declared = m.Table(
        name=table,
        schema="public",
        storage_connection="c",
        grain=["id"],
        description=table,
        columns=[column],
    )
    return m.Datasource(
        datasource="Shop",
        storage_connections=[m.StorageConnection(name="c", storage_type="PostgreSQL")],
        subject_areas=[m.SubjectArea(name="sales", tables_defined=[declared])],
    )


class _Deploy:
    """One writer call on its own connection and thread, optionally held just before it commits."""

    def __init__(self, store: Store, write, *args, hold: bool = False) -> None:
        self.store = Store.connect(store._url)
        self.pid = self.store.query("SELECT pg_backend_pid() AS pid")[0]["pid"]
        self.store.rollback()
        self.at_commit, self.go = threading.Event(), threading.Event()
        self.error: Exception | None = None
        if hold:
            commit = self.store.commit

            def held() -> None:
                self.at_commit.set()
                self.go.wait(30)
                commit()

            self.store.commit = held

        def run() -> None:
            try:
                write(self.store, "main", *args)
            except Exception as exc:  # noqa: BLE001 — reported by `finish`, on the test's thread
                self.error = exc

        self.thread = threading.Thread(target=run, daemon=True)
        self.thread.start()

    def settle(self, watcher: Store) -> None:
        """Until the call is over, or waiting for another deploy."""
        deadline = time.monotonic() + 30
        while self.thread.is_alive():
            blocked = watcher.query(
                "SELECT cardinality(pg_blocking_pids(?)) AS n", (self.pid,)
            )[0]["n"]
            watcher.rollback()
            if blocked:
                return
            assert time.monotonic() < deadline, "the deploy neither finished nor waited"
            time.sleep(0.02)

    def finish(self) -> None:
        self.go.set()
        self.thread.join(30)
        self.store.close()
        assert not self.thread.is_alive()
        assert self.error is None, self.error


def test_overlapping_first_deploys_never_change_the_rows_under_a_live_version(store):
    # With no version yet there is nothing to re-date. If the other deploy could record its version
    # meanwhile, a server would keep the model it read then after these rows had replaced it.
    model_store.write_datasource(store, "main", _model("secrets"))
    second = _Deploy(store, model_store.write_datasource, _model("orders"), hold=True)
    assert second.at_commit.wait(30)
    first = _Deploy(store, model_store.write_model_version, DATED_LIVE)
    first.settle(store)
    before = model_store.live_model_pin(store, "main")
    store.rollback()

    second.finish()
    first.finish()

    after = model_store.live_model_pin(store, "main")
    assert after[0] == DATED_LIVE
    assert before == (None, None) or before != after


def test_overlapping_deploys_leave_one_model_not_a_mix_of_both(store):
    model_store.write_datasource(store, "main", _model("customers"))
    first = _Deploy(store, model_store.write_datasource, _model("secrets"), hold=True)
    assert first.at_commit.wait(30)
    second = _Deploy(store, model_store.write_datasource, _model("orders"))
    second.settle(store)

    first.finish()
    second.finish()

    tables = store.query("SELECT name FROM model_table WHERE datasource = 'main'")
    assert [t["name"] for t in tables] == ["orders"]
