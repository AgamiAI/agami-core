"""A metric written inside rounding or a numeric cast is still the metric on the receipt.

The `columns` section credits a signed-off metric when an output column computes its binding. A
rate is rarely shown raw: Postgres has no ROUND(double precision, int), so it is written
`ROUND(<binding>::numeric, 3)`, and the receipt used to report that column as computed differently,
losing the sign-off on the most ordinary way of showing a rate. Only value-preserving presentation
is looked through — ROUND with constant places, a cast to a decimal or floating type, parentheses —
and anything else (arithmetic, another function, a ROUND mode, an integer cast) still does not credit.
"""

from __future__ import annotations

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
from semantic_model import runtime as rt  # noqa: E402

RATE = "AVG(CASE WHEN close_code = 'Resolved by caller' THEN 1.0 ELSE 0.0 END)"
PAID = "SUM(amount) FILTER (WHERE status = 'paid')"
METRICS = {"caller_resolved_rate": RATE, "total_amount": "SUM(amount)", "paid_amount": PAID,
           "avg_team_amount": "AVG({total_amount})"}
SECOND_ORDER = {"avg_team_amount": {"base_metrics": ["total_amount"], "inner_grain": ["team"]}}
ENGINES = ["PostgreSQL", "DuckDB", "SQLite", "Snowflake", "SQLServer"]


def _org(tmp_path: Path, storage_type: str, extra: "dict | None" = None):
    root = tmp_path / storage_type
    (root / "subject_areas" / "s" / "tables").mkdir(parents=True)
    (root / "subject_areas" / "s" / "metrics").mkdir(parents=True)
    (root / "datasource.yaml").write_text(yaml.safe_dump({
        "datasource": "acme", "version": 1,
        "storage_connections": [{"name": "c", "storage_type": storage_type}],
        "subject_areas": ["subject_areas/s"],
    }))
    (root / "subject_areas" / "s" / "subject_area.yaml").write_text(yaml.safe_dump({
        "name": "s", "tables": [{"storage_connection": "c", "schema": "public", "table": "tickets"}],
    }))
    cols = [("id", "integer"), ("close_code", "string"), ("status", "string"), ("amount", "decimal"),
            ("team", "string")]
    (root / "subject_areas" / "s" / "tables" / "tickets.yaml").write_text(yaml.safe_dump({
        "name": "tickets", "schema": "public", "storage_connection": "c", "grain": ["id"],
        "description": "tickets",
        "columns": [{"name": c, "type": t, **({"primary_key": True} if c == "id" else {})}
                    for c, t in cols],
    }))
    for name, binding in {**METRICS, **(extra or {})}.items():
        (root / "subject_areas" / "s" / "metrics" / f"{name}.yaml").write_text(yaml.safe_dump({
            "name": name, "calculation": name, "description": name,
            "bindings": {storage_type: binding}, "source_tables": ["tickets"],
            "confidence": "confirmed", "review_state": "approved",
            "signed_off_by": "you@example.com", "signed_off_role": "data_owner",
            "signed_off_at": "2026-01-01T00:00:00Z",
            **SECOND_ORDER.get(name, {}),
        }))
    return L.load_datasource(root)


def _item(org, sql: str) -> dict:
    (item,) = [i for i in rt.assemble_receipt(org, sql)["columns"]["items"]
               if i["kind"] == "output" and i["column"].lower() == "n"]
    return item


# Written the way each engine accepts it; every one presents the metric unchanged.
CREDITED = {
    "PostgreSQL": [f"ROUND({RATE}, 3)", f"ROUND({RATE})", f"ROUND(({RATE})::numeric, 3)",
                   f"ROUND(CAST({RATE} AS NUMERIC), 3)", f"CAST({RATE} AS DECIMAL(10, 4))",
                   f"({RATE})::float8", f"ROUND({RATE}, -1)"],
    "DuckDB": [f"ROUND({RATE}, 3)", f"ROUND(CAST({RATE} AS DECIMAL(10, 4)), 3)",
               f"CAST({RATE} AS DOUBLE)",
               f"CAST({RATE} AS DECIMAL)"],               # DuckDB's default is DECIMAL(18, 3)
    "SQLite": [f"ROUND({RATE}, 3)", f"ROUND(CAST({RATE} AS REAL), 3)", f"CAST({RATE} AS REAL)"],
    "Snowflake": [f"ROUND({RATE}, 3)", f"ROUND(({RATE})::number(10, 4), 3)",
                  f"CAST({RATE} AS FLOAT)"],
    "SQLServer": [f"ROUND({RATE}, 3)", f"CAST({RATE} AS FLOAT)", f"CAST({RATE} AS DECIMAL(10, 4))"],
}


@pytest.mark.parametrize("engine,projection",
                         [(e, p) for e, ps in CREDITED.items() for p in ps])
def test_rounded_or_cast_metric_is_credited(tmp_path, engine, projection):
    item = _item(_org(tmp_path, engine), f"SELECT {projection} AS n FROM tickets")
    assert (item["status"], item["name"], item["review_state"]) == (
        rt.MATCHED, "caller_resolved_rate", "approved"), projection
    # The item shows the signed-off binding, not the caller's wrapper around it.
    assert item["expression"] == RATE


@pytest.mark.parametrize("engine", ENGINES)
def test_rounded_metric_is_credited_per_group(tmp_path, engine):
    item = _item(_org(tmp_path, engine),
                 f"SELECT team, ROUND(CAST({RATE} AS DECIMAL(10, 4)), 3) AS n FROM tickets GROUP BY team")
    assert (item["status"], item["name"]) == (rt.MATCHED, "caller_resolved_rate")


@pytest.mark.parametrize("engine", ENGINES)
def test_a_rounded_metric_with_its_own_condition_keeps_it(tmp_path, engine):
    """The metric's FILTER sits inside the wrapper, and is still read as its own condition."""
    item = _item(_org(tmp_path, engine),
                 f"SELECT ROUND(CAST({PAID} AS DECIMAL(12, 2)), 2) AS n FROM tickets")
    assert (item["status"], item["name"], item["restrictions"]) == (rt.MATCHED, "paid_amount", [])


def test_a_rounded_metric_inside_a_step_is_credited(tmp_path):
    item = _item(_org(tmp_path, "PostgreSQL"),
                 f"WITH x AS (SELECT ROUND(({RATE})::numeric, 3) AS n FROM tickets) SELECT n FROM x")
    assert (item["status"], item["name"]) == (rt.MATCHED, "caller_resolved_rate")


NOT_CREDITED = {
    "PostgreSQL": [
        f"{RATE} * 100",                                  # arithmetic changes the number
        f"ROUND({RATE} * 100, 1)",                        # ... rounding it does not undo that
        f"ROUND(({RATE})::numeric * 100, 1)",
        f"CAST({RATE} AS INTEGER)",                       # an integer cast truncates or rounds
        f"({RATE})::text",                                # not a number any more
        f"({RATE})::money",
        f"({RATE})::real",                                # single precision
        f"({RATE})::numeric(10)",                         # scale 0
        f"ROUND({RATE}, id)",                             # places from a column
        f"ABS({RATE})",                                   # another function
        f"COALESCE({RATE}, 0)",
        "ROUND(AVG(CASE WHEN close_code = 'Resolved' THEN 1.0 ELSE 0.0 END), 3)",  # changed argument
        "ROUND(AVG(amount), 3)",
    ],
    "DuckDB": [f"TRY_CAST({RATE} AS DOUBLE)", f"ROUND({RATE} * 100, 1)",
               f"CAST({RATE} AS FLOAT)"],                 # single precision here
    "Redshift": [f"ROUND(({RATE})::numeric, 3)",          # NUMERIC(18, 0): the rate becomes 0 or 1
                 f"CAST({RATE} AS DECIMAL(10, 0))"],
    "SQLite": [f"ROUND({RATE} * 100, 1)", f"CAST({RATE} AS INTEGER)"],
    "Snowflake": [f"ROUND({RATE}, 3, 'HALF_TO_EVEN')", f"ROUND({RATE} * 100, 1)",
                  f"TRY_CAST(({RATE})::varchar AS FLOAT)",
                  f"({RATE})::number",                   # NUMBER(38, 0)
                  f"CAST({RATE} AS DECIMAL(10, 0))"],
    "SQLServer": [f"ROUND({RATE}, 3, 1)",                # truncates
                  f"CAST({RATE} AS FLOAT(24))"],         # single precision
}


@pytest.mark.parametrize("engine,projection",
                         [(e, p) for e, ps in NOT_CREDITED.items() for p in ps])
def test_anything_but_presentation_is_not_credited(tmp_path, engine, projection):
    item = _item(_org(tmp_path, engine), f"SELECT {projection} AS n FROM tickets")
    assert item["status"] != rt.MATCHED, projection
    assert item["name"] is None


def test_tsql_truncating_round_is_not_presentation():
    """T-SQL's third ROUND argument truncates instead of rounding: not looked through."""
    from sqlglot import parse_one
    assert rt._presentation_operand(parse_one("ROUND(x, 2, 1)", read="tsql"), "tsql") is None
    assert rt._presentation_operand(parse_one("ROUND(x, 2)", read="tsql"), "tsql") is not None


AVG_PER_TEAM = "WITH d AS (SELECT team, SUM(amount) AS t FROM tickets GROUP BY team) SELECT {} AS n FROM d"


@pytest.mark.parametrize("outer", ["AVG(t)", "ROUND(AVG(t), 2)", "ROUND(AVG(t)::numeric, 2)",
                                   "CAST(AVG(t) AS DECIMAL(12, 2))"])
def test_a_rounded_second_order_metric_is_credited(tmp_path, outer):
    item = _item(_org(tmp_path, "PostgreSQL"), AVG_PER_TEAM.format(outer))
    assert (item["status"], item["name"]) == (rt.MATCHED, "avg_team_amount"), outer


@pytest.mark.parametrize("outer", ["ROUND(AVG(t), COUNT(*))", "AVG(t) * 100", "CAST(AVG(t) AS INTEGER)"])
def test_a_second_order_metric_under_anything_else_is_not_credited(tmp_path, outer):
    item = _item(_org(tmp_path, "PostgreSQL"), AVG_PER_TEAM.format(outer))
    assert item["status"] != rt.MATCHED, outer


def test_tsql_truncating_round_is_not_presentation_on_the_second_order_path():
    from sqlglot import parse_one
    assert rt._presentation_operand(parse_one("ROUND(AVG(t), 0, 1)", read="tsql"), "tsql") is None


PER_TEAM = "WITH d AS (SELECT team, {} AS t FROM tickets GROUP BY team) SELECT {} AS n FROM d"


@pytest.mark.parametrize("inner", ["CAST(SUM(amount) AS DECIMAL(12, 1))", "ROUND(SUM(amount), 1)",
                                   "SUM(amount)::float8"])
def test_a_per_group_number_rounded_before_it_is_aggregated_is_not_the_second_order_metric(
        tmp_path, inner):
    """Rounding each team's total, then averaging, moves the average: ten thousand teams of 0.04
    each average 0 at one decimal place. Only presentation around the FINAL aggregate is looked
    through, never one between the two."""
    org = _org(tmp_path, "PostgreSQL")
    item = _item(org, PER_TEAM.format(inner, "AVG(t)"))
    assert item["status"] != rt.MATCHED, inner
    assert item["name"] is None
    # The same per-team number, shown rather than aggregated again, is still the metric per team.
    shown = _item(org, f"SELECT team, {inner} AS n FROM tickets GROUP BY team")
    assert (shown["status"], shown["name"]) == (rt.MATCHED, "total_amount"), inner
    # And the cast moved outside the average is credited.
    outer = _item(org, PER_TEAM.format("SUM(amount)", "CAST(AVG(t) AS DECIMAL(12, 1))"))
    assert (outer["status"], outer["name"]) == (rt.MATCHED, "avg_team_amount")


def test_an_ineligible_wrapped_binding_does_not_hide_the_metric_inside_it(tmp_path):
    """A binding declared with the cast around it is found first, and fails its condition here: the
    plain metric inside the cast is still the one the column computes."""
    org = _org(tmp_path, "PostgreSQL",
               {"paid_numeric": "CAST(SUM(amount) FILTER (WHERE status = 'paid') AS NUMERIC)"})
    item = _item(org, "SELECT CAST(SUM(amount) AS NUMERIC) AS n FROM tickets")
    assert (item["status"], item["name"]) == (rt.MATCHED, "total_amount")
    # Where the wrapped binding does fit, it is the most complete match and wins.
    paid = _item(org, "SELECT CAST(SUM(amount) FILTER (WHERE status = 'paid') AS NUMERIC) AS n "
                      "FROM tickets")
    assert (paid["status"], paid["name"]) == (rt.MATCHED, "paid_numeric")


def test_a_binding_declared_with_its_rounding_wins_over_the_one_inside_it(tmp_path):
    org = _org(tmp_path, "PostgreSQL", {"total_amount_rounded": "ROUND(SUM(amount), 2)"})
    item = _item(org, "SELECT ROUND(SUM(amount), 2) AS n FROM tickets")
    assert (item["status"], item["name"]) == (rt.MATCHED, "total_amount_rounded")
