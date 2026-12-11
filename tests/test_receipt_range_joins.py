"""The receipt and a join declared on a range (`on: orders.order_date BETWEEN periods.start_date AND
periods.end_date`, marked many_to_one) (#483).

The receipt read only equalities out of a declared `on:`, so a range declaration was unreadable and
every statement that wrote the join exactly as declared came back `undetermined`, with every total
behind it "couldn't confirm". These pin that a written range meeting the declared one is `declared`
and its totals are weighed like a key join's, in every spelling of the same range, and that nothing
else is credited: a range over other columns, a one-sided comparison, or a range whose ends admit
rows the declared one does not.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

pytest.importorskip("pydantic")
pytest.importorskip("sqlglot")
yaml = pytest.importorskip("yaml")

REPO_ROOT = Path(__file__).resolve().parent.parent
PKG_SRC = REPO_ROOT / "packages" / "agami-core" / "src"
if str(PKG_SRC) not in sys.path:
    sys.path.insert(0, str(PKG_SRC))

from semantic_model import loader as L  # noqa: E402
from semantic_model import probes as P  # noqa: E402
from semantic_model import runtime as rt  # noqa: E402

CLOSED = "orders.order_date BETWEEN periods.start_date AND periods.end_date"
HALF_OPEN = "orders.order_date >= periods.start_date AND orders.order_date < periods.end_date"
FILTERED = f"{CLOSED} AND periods.is_adjustment = 'N'"
SECRET = "acme-calendar-7"


def _org(tmp_path, on: "str | None", *, extra=(), sensitive_code: bool = False):
    root = tmp_path / "m"
    (root / "subject_areas" / "s" / "tables").mkdir(parents=True)
    (root / "datasource.yaml").write_text(
        yaml.safe_dump(
            {
                "datasource": "acme",
                "version": 1,
                "storage_connections": [{"name": "c", "storage_type": "PostgreSQL"}],
                "subject_areas": ["subject_areas/s"],
            }
        )
    )
    tables = {
        "orders": (["id"], ["id", "order_date", "ship_date", "period_id", "amount"]),
        "periods": (
            ["period_id"],
            [
                "period_id",
                "start_date",
                "end_date",
                "open_date",
                "is_adjustment",
                "calendar_code",
                "label",
            ],
        ),
    }
    (root / "subject_areas" / "s" / "subject_area.yaml").write_text(
        yaml.safe_dump(
            {
                "name": "s",
                "tables": [
                    {"storage_connection": "c", "schema": "public", "table": t} for t in tables
                ],
            }
        )
    )
    for name, (grain, cols) in tables.items():
        columns = [{"name": c, "type": "decimal" if c == "amount" else "string"} for c in cols]
        for col in columns:
            if sensitive_code and col["name"] == "calendar_code":
                col["sensitive"] = True
        (root / "subject_areas" / "s" / "tables" / f"{name}.yaml").write_text(
            yaml.safe_dump(
                {
                    "name": name,
                    "schema": "public",
                    "storage_connection": "c",
                    "grain": grain,
                    "description": name,
                    "columns": columns,
                }
            )
        )
    rels = [] if on is None else [{"from_table": "orders", "to_table": "periods", "on": on}]
    rels += [dict(r) for r in extra]
    for rel in rels:
        rel.update(
            relationship="many_to_one",
            confidence="confirmed",
            review_state="approved",
            signed_off_by="you@example.com",
            signed_off_role="owner",
            signed_off_at="2026-01-01T00:00:00Z",
        )
    (root / "subject_areas" / "s" / "relationships.yaml").write_text(
        yaml.safe_dump({"relationships": rels})
    )
    return L.load_datasource(root)


def _sql(on: str, source: str = "FROM orders o JOIN periods p") -> str:
    return f"SELECT p.label, SUM(o.amount) AS total {source} ON {on} GROUP BY p.label"


def _statuses(org, sql: str) -> tuple[str, set]:
    r = rt.assemble_receipt(org, sql)
    (join,) = r["joins"]["items"]
    return join["status"], {a["status"] for a in r["aggregates"]["items"]}


@pytest.mark.parametrize(
    "on",
    [
        "o.order_date BETWEEN p.start_date AND p.end_date",
        "o.order_date >= p.start_date AND o.order_date <= p.end_date",
        # operands swapped, and the two bounds written in the other order
        "p.end_date >= o.order_date AND p.start_date <= o.order_date",
        # stricter ends admit fewer rows, never more: a subset of at most one is still at most one
        "o.order_date >= p.start_date AND o.order_date < p.end_date",
        "o.order_date > p.start_date AND o.order_date < p.end_date",
        # a cast on the value being placed leaves it one value
        "CAST(o.order_date AS DATE) BETWEEN p.start_date AND p.end_date",
        "o.order_date::date BETWEEN p.start_date AND p.end_date",
        # extra conditions, as for a key join
        "o.order_date BETWEEN p.start_date AND p.end_date AND p.label <> 'X'",
        "(o.order_date BETWEEN p.start_date AND p.end_date) AND o.amount > 0",
    ],
)
def test_a_written_range_meeting_the_declared_one_is_declared_and_weighed(tmp_path, on):
    status, aggs = _statuses(_org(tmp_path, CLOSED), _sql(on))
    assert status == rt.DECLARED
    assert aggs == {rt.NOT_MULTIPLIED}


@pytest.mark.parametrize(
    "sql",
    [
        _sql("x.order_date BETWEEN y.start_date AND y.end_date", "FROM orders x JOIN periods y")
        .replace("p.label", "y.label")
        .replace("o.amount", "x.amount"),
        "SELECT periods.label, SUM(orders.amount) AS total FROM orders JOIN periods "
        "ON orders.order_date BETWEEN periods.start_date AND periods.end_date GROUP BY periods.label",
        # the dimension written first: the fact is the join's right-hand side
        _sql("o.order_date BETWEEN p.start_date AND p.end_date", "FROM periods p JOIN orders o"),
        "SELECT p.label, SUM(o.amount) AS total FROM public.orders AS o JOIN PUBLIC.PERIODS AS p "
        "ON o.order_date BETWEEN p.start_date AND p.end_date GROUP BY p.label",
    ],
)
def test_the_match_holds_through_any_alias_and_either_join_order(tmp_path, sql):
    assert _statuses(_org(tmp_path, CLOSED), sql) == (rt.DECLARED, {rt.NOT_MULTIPLIED})


@pytest.mark.parametrize(
    "on",
    [
        "o.ship_date BETWEEN p.start_date AND p.end_date",  # another column placed
        "o.order_date BETWEEN p.open_date AND p.end_date",  # another start
        "o.order_date BETWEEN p.end_date AND p.start_date",  # the ends the other way round
        "o.order_date >= p.start_date",  # one-sided: places nothing
        "o.order_date <= p.end_date",
        "o.order_date >= p.start_date AND o.order_date >= p.end_date",  # two lower bounds
        "o.order_date >= p.start_date AND o.ship_date <= p.end_date",  # bounds on two columns
        "o.order_date NOT BETWEEN p.start_date AND p.end_date",
        "o.order_date BETWEEN SYMMETRIC p.start_date AND p.end_date",
        # a cast on a bound changes the ranges themselves, and may make them overlap
        "o.order_date BETWEEN CAST(p.start_date AS DATE) AND p.end_date",
        "o.order_date BETWEEN p.start_date AND p.end_date + 1",
    ],
)
def test_a_range_that_is_not_the_declared_one_is_not_credited(tmp_path, on):
    status, aggs = _statuses(_org(tmp_path, CLOSED), _sql(on))
    assert status == rt.UNDETERMINED
    assert rt.NOT_MULTIPLIED not in aggs


@pytest.mark.parametrize(
    ("on", "expected"),
    [
        ("o.order_date >= p.start_date AND o.order_date < p.end_date", rt.DECLARED),
        ("p.end_date > o.order_date AND p.start_date <= o.order_date", rt.DECLARED),
        ("o.order_date > p.start_date AND o.order_date < p.end_date", rt.DECLARED),
        # inclusive at the end: a value on a shared boundary joins two half-open ranges
        ("o.order_date BETWEEN p.start_date AND p.end_date", rt.UNDETERMINED),
        ("o.order_date >= p.start_date AND o.order_date <= p.end_date", rt.UNDETERMINED),
    ],
)
def test_a_half_open_declaration_admits_only_ranges_no_wider_than_itself(tmp_path, on, expected):
    status, aggs = _statuses(_org(tmp_path, HALF_OPEN), _sql(on))
    assert status == expected
    assert (aggs == {rt.NOT_MULTIPLIED}) == (expected == rt.DECLARED)


@pytest.mark.parametrize(
    ("on", "expected"),
    [
        ("o.order_date BETWEEN p.start_date AND p.end_date AND p.is_adjustment = 'N'", rt.DECLARED),
        (
            "p.is_adjustment = 'N' AND CAST(o.order_date AS DATE) BETWEEN p.start_date AND p.end_date",
            rt.DECLARED,
        ),
        ("o.order_date BETWEEN p.start_date AND p.end_date", rt.UNDETERMINED),  # filter left out
        (
            "o.order_date BETWEEN p.start_date AND p.end_date AND p.is_adjustment = 'Y'",
            rt.UNDETERMINED,
        ),
    ],
)
def test_a_declared_filter_on_the_range_must_be_written_too(tmp_path, on, expected):
    status, _aggs = _statuses(_org(tmp_path, FILTERED), _sql(on))
    assert status == expected


def test_a_range_join_the_model_does_not_declare_stays_undetermined(tmp_path):
    on = "o.order_date BETWEEN p.start_date AND p.end_date"
    assert _statuses(_org(tmp_path, None), _sql(on))[0] == rt.UNDETERMINED
    key = {
        "from_table": "orders",
        "from_column": "period_id",
        "to_table": "periods",
        "to_column": "period_id",
    }
    status, aggs = _statuses(_org(tmp_path / "k", None, extra=[key]), _sql(on))
    assert status == rt.UNDETERMINED and rt.NOT_MULTIPLIED not in aggs


def test_a_key_join_is_not_credited_with_a_declared_range(tmp_path):
    status, _aggs = _statuses(_org(tmp_path, CLOSED), _sql("o.period_id = p.period_id"))
    assert status == rt.UNDECLARED


def test_a_range_beside_a_key_join_matches_its_own_declaration(tmp_path):
    key = {
        "from_table": "orders",
        "from_column": "period_id",
        "to_table": "periods",
        "to_column": "period_id",
    }
    org = _org(tmp_path, CLOSED, extra=[key])
    r = rt.assemble_receipt(org, _sql("o.order_date BETWEEN p.start_date AND p.end_date"))
    (join,) = r["joins"]["items"]
    assert join["status"] == rt.DECLARED and join["on"] == CLOSED


@pytest.mark.parametrize(
    "text",
    [
        "orders.order_date >= periods.start_date",  # one bound places nothing
        f"{CLOSED} AND orders.amount > 0",  # a lone comparison beside the range
        "orders.order_date BETWEEN periods.start_date AND :period_end",
    ],
)
def test_a_declaration_that_is_more_than_a_range_is_not_read_as_one(text):
    assert rt._reduced_on(text, "postgres") is None


def test_a_declared_range_reads_to_its_exact_ends():
    (half_open,) = rt._reduced_on(HALF_OPEN, "postgres")
    (closed,) = rt._reduced_on(CLOSED, "postgres")
    assert ("periods", "~[start_date,end_date)") in half_open
    assert ("periods", "~[start_date,end_date]") in closed
    assert ("orders", "order_date") in closed


def test_a_range_on_a_sensitive_column_still_withholds_its_values(tmp_path):
    declared = f"{CLOSED} AND periods.calendar_code = '{SECRET}'"
    org = _org(tmp_path, declared, sensitive_code=True)
    r = rt.assemble_receipt(
        org,
        _sql(f"o.order_date BETWEEN p.start_date AND p.end_date AND p.calendar_code = '{SECRET}'"),
    )
    (join,) = r["joins"]["items"]
    assert join["status"] == rt.DECLARED
    assert "<withheld>" in join["predicate"] and "<withheld>" in join["on"]
    assert SECRET not in json.dumps(r)


def test_the_join_probes_read_a_declared_range_the_same_way(tmp_path):
    org = _org(tmp_path, CLOSED)
    (entry,) = P.join_probes(
        org, _sql("o.order_date >= p.start_date AND o.order_date < p.end_date")
    )["joins"]
    assert entry["status"] == rt.DECLARED
    assert [c["matched"] for c in entry["declared_cardinality"]] == [True]
    (entry,) = P.join_probes(org, _sql("o.ship_date BETWEEN p.start_date AND p.end_date"))["joins"]
    assert entry["status"] == rt.UNDETERMINED
    assert [c["matched"] for c in entry["declared_cardinality"]] == [False]
