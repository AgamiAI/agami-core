"""#595: the receipt's fan-trap check follows join chains, and a key join compared under another
collation is not taken on trust.

1. The check used to look only at one-to-many edges touching the measured table, so
   `accounts -> users -> sessions` reported a `SUM(accounts.balance)` the sessions join multiplies as
   `not_multiplied`. It now walks the to-one joins the statement wrote and flags a fan leaving them.
2. A key is unique under the collation it was enforced with. Joined from a column that compares
   case-insensitively, a case-sensitive key holding `'a'` and `'A'` matches both, while the join was
   labelled many-to-one. The model now records a column's own collation where the engine compares
   mixed collations silently (SQLite, DuckDB), and such a join is `undetermined`, not clean.

Every inflated number is checked on a real database first, so each test is about a real fan.
"""

from __future__ import annotations

import sqlite3
import sys
import threading
from pathlib import Path

import pytest

pytest.importorskip("pydantic")
pytest.importorskip("sqlglot")
pytest.importorskip("yaml")

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "plugins" / "agami" / "scripts"))

from semantic_model import dialects as D  # noqa: E402
from semantic_model import introspect as I  # noqa: E402
from semantic_model import loader as L  # noqa: E402
from semantic_model import models as m  # noqa: E402
from semantic_model import runtime as rt  # noqa: E402

_SALES = """
CREATE TABLE regions(id INTEGER PRIMARY KEY, name TEXT);
CREATE TABLE stores(id INTEGER PRIMARY KEY, region_id INTEGER REFERENCES regions(id));
CREATE TABLE customers(id INTEGER PRIMARY KEY, region_id INTEGER REFERENCES regions(id));
CREATE TABLE orders(id INTEGER PRIMARY KEY, customer_id INTEGER REFERENCES customers(id),
                    region_id INTEGER REFERENCES regions(id), total NUMERIC);
CREATE TABLE line_items(id INTEGER PRIMARY KEY, order_id INTEGER REFERENCES orders(id), qty NUMERIC);
CREATE TABLE tickets(id INTEGER PRIMARY KEY, customer_id INTEGER REFERENCES customers(id), cost NUMERIC);
CREATE TABLE users(id INTEGER PRIMARY KEY);
CREATE TABLE accounts(id INTEGER PRIMARY KEY, user_id INTEGER UNIQUE REFERENCES users(id), balance NUMERIC);
CREATE TABLE sessions(id INTEGER PRIMARY KEY, user_id INTEGER REFERENCES users(id));
INSERT INTO regions VALUES (1, 'east'), (2, 'west');
INSERT INTO stores VALUES (1, 1), (2, 1), (3, 2);
INSERT INTO customers VALUES (1, 1), (2, 2);
INSERT INTO orders VALUES (1, 1, 1, 10), (2, 2, 2, 20);
INSERT INTO line_items VALUES (1, 1, 1), (2, 1, 2), (3, 2, 4);
INSERT INTO tickets VALUES (1, 1, 5), (2, 1, 5), (3, 2, 5);
INSERT INTO users VALUES (1), (2);
INSERT INTO accounts VALUES (1, 1, 100), (2, 2, 50);
INSERT INTO sessions VALUES (1, 1), (2, 1), (3, 1), (4, 2);
"""


def _runner(db: Path):
    def run(sql: str) -> list[dict]:
        con = sqlite3.connect(db)
        con.row_factory = sqlite3.Row
        try:
            return [
                {k: "" if r[k] is None else str(r[k]) for k in r.keys()} for r in con.execute(sql)
            ]
        finally:
            con.close()

    return run


def _sqlite_model(tmp_path: Path, script: str) -> tuple[sqlite3.Connection, m.Datasource]:
    path = tmp_path / "acme.db"
    con = sqlite3.connect(path)
    con.executescript(script)
    con.commit()
    I.introspect("acme", "sqlite", runner=_runner(path), artifacts_dir=tmp_path / "art")
    return con, L.load_datasource(tmp_path / "art" / "acme")


@pytest.fixture
def sales(tmp_path) -> tuple[sqlite3.Connection, m.Datasource]:
    return _sqlite_model(tmp_path, _SALES)


def _statuses(org: m.Datasource, sql: str) -> list[tuple[str, list[str]]]:
    items = rt.assemble_receipt(org, sql)["aggregates"]["items"]
    pre = [
        (r.status, sorted(f.risk for f in r.findings))
        for r in rt.pre_flight_check(sql, org).aggregates
    ]
    out = [(it["status"], sorted(f["risk"] for f in it["findings"])) for it in items]
    assert out == pre  # the receipt and the pre-flight read one statement one way
    return out


def _triggers(org: m.Datasource, sql: str) -> list[list[str]]:
    return [
        [j for f in it["findings"] for j in f["triggering_joins"]]
        for it in rt.assemble_receipt(org, sql)["aggregates"]["items"]
    ]


def _value(con, sql: str):
    return con.execute(sql).fetchone()[0]


# --- 1. join chains ------------------------------------------------------------------------------

_ACCOUNTS_THROUGH_USERS = (
    "SELECT SUM(a.balance) AS b FROM accounts a JOIN users u ON a.user_id = u.id "
    "JOIN sessions s ON s.user_id = u.id"
)


def test_a_fan_past_a_one_to_one_join_is_reported(sales):
    con, org = sales
    # The issue's example, on real rows: user 1 has three sessions, so 100 counts three times.
    assert _value(con, _ACCOUNTS_THROUGH_USERS) == 350
    assert _value(con, "SELECT SUM(balance) FROM accounts") == 150
    assert _statuses(org, _ACCOUNTS_THROUGH_USERS) == [(rt.MULTIPLIED, ["fan_trap"])]
    assert _triggers(org, _ACCOUNTS_THROUGH_USERS) == [["users (1) <- sessions (N)"]]
    reason = rt.assemble_receipt(org, _ACCOUNTS_THROUGH_USERS)["aggregates"]["items"][0][
        "findings"
    ][0]["reason"]
    assert reason == (
        "fan trap: aggregating 'accounts', which reaches 'users' (one side) through "
        "to-one joins, across a join to ['sessions'] (many side)."
    )


def test_a_fan_two_hops_out_through_many_to_one_joins_is_reported(sales):
    con, org = sales
    sql = (
        "SELECT SUM(li.qty) AS q FROM line_items li JOIN orders o ON li.order_id = o.id "
        "JOIN customers c ON o.customer_id = c.id JOIN tickets t ON t.customer_id = c.id"
    )
    assert (_value(con, sql), _value(con, "SELECT SUM(qty) FROM line_items")) == (10, 7)
    assert _statuses(org, sql) == [(rt.MULTIPLIED, ["fan_trap"])]
    assert _triggers(org, sql) == [["customers (1) <- tickets (N)"]]


def test_a_fan_three_hops_out_is_reported_and_the_chain_before_it_is_clean(sales):
    con, org = sales
    chain = (
        "SELECT SUM(li.qty) AS q FROM line_items li JOIN orders o ON li.order_id = o.id "
        "JOIN customers c ON o.customer_id = c.id JOIN regions r ON c.region_id = r.id"
    )
    assert _value(con, chain) == 7
    assert _statuses(org, chain) == [(rt.NOT_MULTIPLIED, [])]
    fanned = chain + " JOIN stores s ON s.region_id = r.id"
    assert _value(con, fanned) == 10  # region 1 has two stores
    assert _statuses(org, fanned) == [(rt.MULTIPLIED, ["fan_trap"])]
    assert _triggers(org, fanned) == [["regions (1) <- stores (N)"]]


def test_a_mixed_chain_of_one_to_one_and_many_to_one_joins(sales):
    con, org = sales
    # accounts one-to-one users is a hop like any to-one one; orders many-to-one customers too.
    sql = (
        "SELECT SUM(o.total) AS t FROM orders o JOIN customers c ON o.customer_id = c.id "
        "JOIN regions r ON c.region_id = r.id JOIN stores s ON s.region_id = r.id"
    )
    assert (_value(con, sql), _value(con, "SELECT SUM(total) FROM orders")) == (40, 30)
    assert _statuses(org, sql) == [(rt.MULTIPLIED, ["fan_trap"])]
    clean = "SELECT SUM(a.balance) AS b FROM accounts a JOIN users u ON a.user_id = u.id"
    assert _statuses(org, clean) == [(rt.NOT_MULTIPLIED, [])]


def test_a_plain_many_to_one_join_stays_clean(sales):
    _con, org = sales
    sql = "SELECT SUM(o.total) AS t FROM orders o JOIN customers c ON o.customer_id = c.id"
    assert _statuses(org, sql) == [(rt.NOT_MULTIPLIED, [])]


@pytest.mark.parametrize("on", ["o.region_id = r.id", "c.region_id = r.id"])
def test_a_snowflaked_dimension_beside_a_direct_one_stays_clean(sales, on):
    con, org = sales
    # The model also declares `customers -> regions` and `orders -> regions`; whichever one the
    # statement wrote, every join is to-one and nothing repeats an order.
    sql = (
        "SELECT SUM(o.total) AS t FROM orders o JOIN customers c ON o.customer_id = c.id "
        f"JOIN regions r ON {on}"
    )
    assert _value(con, sql) == 30
    assert _statuses(org, sql) == [(rt.NOT_MULTIPLIED, [])]


def test_a_left_join_chain_fans_too(sales):
    con, org = sales
    sql = _ACCOUNTS_THROUGH_USERS.replace(" JOIN ", " LEFT JOIN ")
    assert _value(con, sql) == 350
    assert _statuses(org, sql) == [(rt.MULTIPLIED, ["fan_trap"])]


def test_an_aggregate_a_fan_cannot_move_reads_fan_out_invariant(sales):
    con, org = sales
    sql = _ACCOUNTS_THROUGH_USERS.replace("SUM(a.balance)", "MAX(a.balance)")
    assert _value(con, sql) == 100
    assert _statuses(org, sql) == [(rt.MULTIPLIED, ["fan_out_invariant"])]


def test_a_value_at_the_far_tables_grain_is_not_reported(sales):
    _con, org = sales
    # A sessions column on the value path makes the number one per session by definition.
    sql = _ACCOUNTS_THROUGH_USERS.replace("SUM(a.balance)", "SUM(a.balance * s.id)")
    assert _statuses(org, sql) == [(rt.NOT_MULTIPLIED, [])]


def test_a_chain_broken_by_an_aggregate_step_stays_clean(sales):
    con, org = sales
    sql = (
        "WITH s AS (SELECT user_id, COUNT(*) AS n FROM sessions GROUP BY user_id) "
        "SELECT SUM(a.balance) AS b FROM accounts a JOIN users u ON a.user_id = u.id "
        "JOIN s ON s.user_id = u.id"
    )
    assert _value(con, sql) == 150
    assert _statuses(org, sql) == [(rt.NOT_MULTIPLIED, [])]
    # A step that keeps every session row still fans, and the chain still finds it.
    rows = (
        "WITH s AS (SELECT * FROM sessions) SELECT SUM(a.balance) AS b FROM accounts a "
        "JOIN users u ON a.user_id = u.id JOIN s ON s.user_id = u.id"
    )
    assert _value(con, rows) == 350
    assert _statuses(org, rows) == [(rt.MULTIPLIED, ["fan_trap"])]
    # The same as a derived table: one this layer does not read is not called clean.
    derived = (
        "SELECT SUM(a.balance) AS b FROM accounts a JOIN users u ON a.user_id = u.id "
        "JOIN (SELECT user_id, COUNT(*) AS n FROM sessions GROUP BY user_id) s ON s.user_id = u.id"
    )
    assert _value(con, derived) == 150
    assert _statuses(org, derived) != [(rt.MULTIPLIED, ["fan_trap"])]


def test_a_chain_is_walked_only_through_joins_the_statement_wrote(sales):
    _con, org = sales
    # `orders -> regions` is declared, but this statement reaches regions only through stores, one
    # of the many stores per region: walking the declared edge would hide that fan. The stores
    # join writes no key, so the number is not called clean either way.
    sql = (
        "SELECT SUM(o.total) AS t FROM orders o JOIN customers c ON o.customer_id = c.id "
        "CROSS JOIN stores s JOIN regions r ON s.region_id = r.id"
    )
    assert _statuses(org, sql)[0][0] != rt.NOT_MULTIPLIED


def test_a_chasm_is_one_finding_not_a_chasm_and_a_fan(sales):
    _con, org = sales
    sql = (
        "SELECT SUM(o.total) AS t, SUM(t.cost) AS c FROM orders o "
        "JOIN customers c ON o.customer_id = c.id JOIN tickets t ON t.customer_id = c.id"
    )
    assert _statuses(org, sql) == [(rt.MULTIPLIED, ["chasm_trap"])] * 2


def test_a_chain_on_both_sides_of_a_shared_dimension_flags_both_numbers(sales):
    con, org = sales
    sql = (
        "SELECT SUM(li.qty) AS q, SUM(t.cost) AS c FROM line_items li "
        "JOIN orders o ON li.order_id = o.id JOIN customers c ON o.customer_id = c.id "
        "JOIN tickets t ON t.customer_id = c.id"
    )
    assert con.execute(sql).fetchone() == (10, 25)
    assert _statuses(org, sql) == [(rt.MULTIPLIED, ["fan_trap"])] * 2


def test_reached_to_one_walks_only_written_to_one_steps():
    def rel(f: str, card: str, t: str) -> m.Relationship:
        return m.Relationship(
            from_table=f, to_table=t, from_column="x", to_column="y", relationship=card
        )

    rels = [
        rel("a", "many_to_one", "b"),
        rel("b", "one_to_one", "c"),
        rel("c", "one_to_many", "d"),
        rel("e", "many_to_one", "c"),
    ]
    joined = {frozenset(p) for p in (("a", "b"), ("b", "c"), ("c", "d"), ("c", "e"))}
    assert rt._reached_to_one(rels, "a", joined) == {"a", "b", "c"}
    assert rt._reached_to_one(rels, "a", joined - {frozenset(("b", "c"))}) == {"a", "b"}
    assert rt._reached_to_one(rels, "e", joined) == {"e", "c", "b"}


# --- 2. collation on key joins -------------------------------------------------------------------

_CASE_PAIR = """
CREATE TABLE parent(code TEXT PRIMARY KEY, label TEXT);
CREATE TABLE child(id INTEGER PRIMARY KEY, code TEXT COLLATE NOCASE REFERENCES parent(code), amount NUMERIC);
INSERT INTO parent VALUES ('a', 'x'), ('A', 'y'), ('b', 'z');
INSERT INTO child VALUES (1, 'a', 10), (2, 'b', 20);
"""
_CHILD_TO_PARENT = "SELECT SUM(c.amount) AS s FROM child c JOIN parent p ON c.code = p.code"


def test_a_declared_join_from_a_nocase_column_to_a_case_sensitive_key_is_not_clean(tmp_path):
    con, org = _sqlite_model(tmp_path, _CASE_PAIR)
    (rel,) = [r for sa in org.subject_areas for r in sa.relationships]
    assert (rel.from_table, rel.relationship, rel.to_table) == ("child", "many_to_one", "parent")
    # 'a' matches 'a' and 'A' under the child's NOCASE: the 10 counts twice.
    assert (_value(con, _CHILD_TO_PARENT), _value(con, "SELECT SUM(amount) FROM child")) == (40, 30)
    assert _statuses(org, _CHILD_TO_PARENT) == [(rt.UNDETERMINED, [])]
    (item,) = rt.assemble_receipt(org, _CHILD_TO_PARENT)["aggregates"]["items"]
    assert (
        item["reason"]
        == "a join's cardinality isn't established, so it may repeat rows: child → parent"
    )


def test_an_undeclared_keyed_join_across_collations_is_not_clean(tmp_path):
    con, org = _sqlite_model(
        tmp_path,
        """
        CREATE TABLE parent(id INTEGER PRIMARY KEY, code TEXT UNIQUE);
        CREATE TABLE child(id INTEGER PRIMARY KEY, code TEXT COLLATE NOCASE UNIQUE, amount NUMERIC);
        INSERT INTO parent VALUES (1, 'a'), (2, 'A'), (3, 'b');
        INSERT INTO child VALUES (1, 'a', 10), (2, 'b', 20);""",
    )
    assert [j["status"] for j in rt.assemble_receipt(org, _CHILD_TO_PARENT)["joins"]["items"]] == [
        rt.UNDECLARED
    ]
    assert _value(con, _CHILD_TO_PARENT) == 40
    assert _statuses(org, _CHILD_TO_PARENT) == [(rt.UNDETERMINED, [])]


def test_sqlite_keys_compared_under_their_own_collation_stay_clean(tmp_path):
    # SQLite enforces a key under its column's collation, so a NOCASE key holds only one of 'a'/'A',
    # and a join from either a NOCASE or a default column matches it at most once.
    con, org = _sqlite_model(
        tmp_path,
        """
        CREATE TABLE parent(code TEXT COLLATE NOCASE PRIMARY KEY, label TEXT);
        CREATE TABLE child(id INTEGER PRIMARY KEY, code TEXT COLLATE NOCASE REFERENCES parent(code),
                           amount NUMERIC);
        CREATE TABLE plain(id INTEGER PRIMARY KEY, code TEXT REFERENCES parent(code), amount NUMERIC);
        INSERT INTO parent VALUES ('a', 'x'), ('b', 'z');
        INSERT INTO child VALUES (1, 'A', 10), (2, 'b', 20);
        INSERT INTO plain VALUES (1, 'A', 10), (2, 'b', 20);""",
    )
    with pytest.raises(sqlite3.IntegrityError):
        con.execute("INSERT INTO parent VALUES ('A', 'y')")
    assert _value(con, _CHILD_TO_PARENT) == 30
    assert _statuses(org, _CHILD_TO_PARENT) == [(rt.NOT_MULTIPLIED, [])]
    sql = "SELECT SUM(c.amount) AS s FROM plain c JOIN parent p ON c.code = p.code"
    assert _statuses(org, sql) == [(rt.NOT_MULTIPLIED, [])]


def test_introspection_records_a_declared_collation_and_nothing_for_the_default(tmp_path):
    _con, org = _sqlite_model(
        tmp_path,
        """
        CREATE TABLE t(id INTEGER PRIMARY KEY, a TEXT COLLATE NOCASE, b TEXT COLLATE BINARY,
                       c TEXT COLLATE RTRIM, d TEXT);""",
    )
    (t,) = [t for sa in org.subject_areas for t in sa.tables_defined]
    assert {c.name: c.collation for c in t.columns} == {
        "id": None,
        "a": "NOCASE",
        "b": None,
        "c": "RTRIM",
        "d": None,
    }
    text = next((tmp_path / "art" / "acme").rglob("t.yaml")).read_text()
    assert text.count("collation:") == 2


def test_a_column_without_a_collation_dumps_as_before():
    col = m.Column(name="code", type="string")
    assert "collation" not in col.model_dump(exclude_none=True)
    assert m.Column(name="code", type="string", collation="NOCASE").collation == "NOCASE"


def test_a_failed_ddl_read_is_unknown_not_none():
    def failing(sql: str) -> list[dict]:
        raise RuntimeError("permission denied")

    assert I._column_collations(D.SQLite(), failing, "main", "t") is None
    assert I._column_collations(D.PostgreSQL(), failing, "public", "t") == {}


def test_a_refresh_takes_the_databases_collation_and_keeps_it_when_unread():
    old = m.Table(
        name="t",
        storage_connection="acme",
        grain=["id"],
        columns=[
            m.Column(name="id", type="integer"),
            m.Column(name="code", type="string", collation="NOCASE"),
        ],
    )
    fresh = old.model_copy(
        update={
            "columns": [m.Column(name="id", type="integer"), m.Column(name="code", type="string")]
        }
    )
    merged, change = I._merge_table(old, fresh)
    assert merged.columns[1].collation is None
    assert change["collation"] == ["code: NOCASE -> default"]
    kept, change = I._merge_table(old, fresh, keys_read=False)
    assert kept.columns[1].collation == "NOCASE" and "collation" not in change


@pytest.mark.parametrize(
    "dialect, key, other, holds",
    [
        ("sqlite", None, None, True),
        (
            "sqlite",
            None,
            "nocase",
            False,
        ),  # the issue's case: case-sensitive key, NOCASE comparison
        ("sqlite", "nocase", None, True),
        ("sqlite", "nocase", "nocase", True),
        ("sqlite", "nocase", "rtrim", False),
        ("duckdb", None, None, True),
        ("duckdb", "nocase", "nocase", False),  # DuckDB enforces the key bytewise
        ("duckdb", "nocase", None, False),
        ("postgres", "und-x-icu", "und-x-icu", False),
    ],
)
def test_key_holds(dialect, key, other, holds):
    assert rt._key_holds({key}, {other}, dialect) is holds


def test_duckdb_reads_collation_from_the_ddl_and_a_nocase_key_join_is_not_clean(tmp_path):
    duckdb = pytest.importorskip("duckdb")
    con = duckdb.connect(str(tmp_path / "acme.duckdb"))
    con.execute("CREATE TABLE parent(code VARCHAR COLLATE NOCASE PRIMARY KEY, label VARCHAR)")
    # DuckDB enforces the key bytewise, so a NOCASE key holds both spellings.
    con.execute("INSERT INTO parent VALUES ('a', 'x'), ('A', 'y'), ('b', 'z')")
    con.execute(
        "CREATE TABLE child(id INTEGER PRIMARY KEY, code VARCHAR COLLATE NOCASE "
        "REFERENCES parent(code), amount INTEGER)"
    )
    con.execute("INSERT INTO child VALUES (1, 'a', 10), (2, 'b', 20)")

    lock = threading.Lock()  # introspection reads tables on several threads; one connection

    def run(sql: str) -> list[dict]:
        with lock:
            cur = con.cursor().execute(sql)
            names = [d[0] for d in cur.description]
            return [
                {k: "" if v is None else str(v) for k, v in zip(names, row)}
                for row in cur.fetchall()
            ]

    assert I._column_collations(D.DuckDB(), run, "main", "child") == {"code": "NOCASE"}
    I.introspect("acme", "duckdb", runner=run, artifacts_dir=tmp_path / "art")
    org = L.load_datasource(tmp_path / "art" / "acme")
    assert con.execute(_CHILD_TO_PARENT).fetchone()[0] == 40
    assert _statuses(org, _CHILD_TO_PARENT) == [(rt.UNDETERMINED, [])]
