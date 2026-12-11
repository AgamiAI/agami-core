"""#720 — a share written the way its metric's calculation describes is credited as that metric.

A share metric declares one binding, the whole-result window form
`100.0 * SUM(x) / NULLIF(SUM(SUM(x)) OVER (), 0)`. Its definition is met as plainly by two other
forms: the window partitioned by a group (a share within each `g`), and one slice's share of each
group, `100.0 * SUM(x) FILTER (WHERE p = 'paid') / NULLIF(SUM(x), 0)`. The receipt used to read
the FILTER form `unmatched` ("not the agreed definition") and every window form, the declared one
included, as a window it could not compare.

Pinned here: each form is matched, the slice a FILTER form picks rides the item as a restriction,
the FILTER form returns the same numbers as the window form it is matched as, and a share that is
a different number — another aggregate, the ratio upside down, a running total, a distinct count,
an integer division on Postgres, a window under a HAVING — is still not matched.
"""

from __future__ import annotations

import sqlite3
import sys
from pathlib import Path

import pytest

pytest.importorskip("pydantic")
pytest.importorskip("sqlglot")
pytest.importorskip("yaml")

REPO_ROOT = Path(__file__).resolve().parent.parent
PKG_SRC = REPO_ROOT / "packages" / "agami-core" / "src"
if str(PKG_SRC) not in sys.path:
    sys.path.insert(0, str(PKG_SRC))

from semantic_model import runtime as rt  # noqa: E402

from test_receipt_equivalent_spellings import _ROWS, _org, _postgres, _run  # noqa: E402

SHARE = "100.0 * SUM(x) / NULLIF(SUM(SUM(x)) OVER (), 0)"
COUNT_SHARE = "100.0 * COUNT(*) / NULLIF(SUM(COUNT(*)) OVER (), 0)"


def _item(
    tmp_path: Path,
    binding: str,
    sql: str,
    extra: dict[str, str] | None = None,
    storage_type: str = "PostgreSQL",
) -> dict:
    section = rt.assemble_receipt(_org(tmp_path, binding, extra, storage_type), sql)["columns"]
    return next(i for i in section["items"] if i["kind"] == "output" and i["column"] == "v")


# (binding, statement, the restrictions the matched item carries)
MATCHED = [
    (SHARE, f"SELECT p, {SHARE} AS v FROM t GROUP BY p", []),
    (
        SHARE,
        "SELECT g, p, 100.0 * SUM(x) / NULLIF(SUM(SUM(x)) OVER (PARTITION BY g), 0) AS v "
        "FROM t GROUP BY g, p",
        [],
    ),
    (
        SHARE,
        "SELECT g, 100.0 * SUM(x) FILTER (WHERE p = 'paid') / NULLIF(SUM(x), 0) AS v "
        "FROM t GROUP BY g",
        ["p = 'paid'"],
    ),
    (
        SHARE,
        "SELECT g, 100.0 * SUM(CASE WHEN p = 'paid' THEN x END) / NULLIF(SUM(x), 0) AS v "
        "FROM t GROUP BY g",
        ["p = 'paid'"],
    ),
    (
        SHARE,
        "SELECT g, SUM(x) FILTER (WHERE p = 'paid') * 100.0 / NULLIF(SUM(x), 0) AS v "
        "FROM t GROUP BY g",
        ["p = 'paid'"],
    ),
    (
        SHARE,
        "SELECT g, ROUND(100.0 * SUM(x) FILTER (WHERE p = 'paid') / NULLIF(SUM(x), 0), 1) AS v "
        "FROM t GROUP BY g",
        ["p = 'paid'"],
    ),
    # Over the whole table rather than per group: one slice's share of the total.
    (
        SHARE,
        "SELECT 100.0 * SUM(x) FILTER (WHERE p = 'paid') / NULLIF(SUM(x), 0) AS v FROM t",
        ["p = 'paid'"],
    ),
    (
        COUNT_SHARE,
        "SELECT g, 100.0 * COUNT(*) FILTER (WHERE p = 'paid') / NULLIF(COUNT(*), 0) AS v "
        "FROM t GROUP BY g",
        ["p = 'paid'"],
    ),
    (
        COUNT_SHARE,
        "SELECT g, 100.0 * COUNT(CASE WHEN p = 'paid' THEN 1 END) / NULLIF(COUNT(*), 0) AS v "
        "FROM t GROUP BY g",
        ["p = 'paid'"],
    ),
    # A model declaring the FILTER form is met by the window form's slice the same way.
    (
        "100.0 * SUM(x) FILTER (WHERE p = 'paid') / NULLIF(SUM(x), 0)",
        "SELECT g, 100.0 * SUM(CASE WHEN p = 'paid' THEN x END) / NULLIF(SUM(x), 0) AS v "
        "FROM t GROUP BY g",
        [],
    ),
]


@pytest.mark.parametrize("binding,sql,restrictions", MATCHED, ids=[c[1] for c in MATCHED])
def test_a_share_in_any_of_its_forms_is_matched(tmp_path, binding, sql, restrictions):
    item = _item(tmp_path, binding, sql)
    assert (item["status"], item["name"]) == (rt.MATCHED, "m")
    assert item["restrictions"] == restrictions


def test_the_declared_window_form_is_matched_beside_its_base_metric(tmp_path):
    """With the share's base declared as a metric too, the share is the share, not a window over
    the base that the receipt cannot compare."""
    item = _item(tmp_path, SHARE, f"SELECT p, {SHARE} AS v FROM t GROUP BY p", {"total": "SUM(x)"})
    assert (item["status"], item["name"]) == (rt.MATCHED, "m")
    # A window over the base that is not the declared share keeps its old reading.
    other = _item(
        tmp_path,
        SHARE,
        "SELECT p, SUM(x) * 1.0 / SUM(SUM(x)) OVER () AS v FROM t GROUP BY p",
        {"total": "SUM(x)"},
    )
    assert other["status"] == rt.UNDETERMINED and "total" in other["reason"]


# (statement, why it is a different number from the declared share)
NOT_MATCHED = [
    (
        "SELECT g, 100.0 * COUNT(*) FILTER (WHERE p = 'paid') / NULLIF(COUNT(*), 0) AS v "
        "FROM t GROUP BY g",
        "a share of rows, not of x",
    ),
    (
        "SELECT g, 100.0 * SUM(x) / NULLIF(SUM(x) FILTER (WHERE p = 'paid'), 0) AS v "
        "FROM t GROUP BY g",
        "upside down",
    ),
    (
        "SELECT g, SUM(x) FILTER (WHERE p = 'paid') / NULLIF(SUM(x), 0) AS v FROM t GROUP BY g",
        "a fraction, not a percentage",
    ),
    (
        "SELECT g, 100.0 * SUM(x) FILTER (WHERE p = 'paid') / SUM(x) AS v FROM t GROUP BY g",
        "no NULLIF: DuckDB divides by zero to infinity",
    ),
    (
        "SELECT g, 100.0 * SUM(x) / NULLIF(SUM(SUM(x)) OVER (ORDER BY g), 0) AS v "
        "FROM t GROUP BY g",
        "a running total's share",
    ),
    (
        "SELECT g, 100.0 * SUM(x) FILTER (WHERE p = 'paid') / NULLIF(SUM(x) FILTER (WHERE g > 1), 0)"
        " AS v FROM t GROUP BY g",
        "the denominator is a slice too",
    ),
    (
        "SELECT g, 100.0 * AVG(x) FILTER (WHERE p = 'paid') / NULLIF(AVG(x), 0) AS v "
        "FROM t GROUP BY g",
        "an average is not the sum of its slices",
    ),
]


@pytest.mark.parametrize("sql,why", NOT_MATCHED, ids=[c[1] for c in NOT_MATCHED])
def test_a_different_share_is_not_matched(tmp_path, sql, why):
    item = _item(tmp_path, SHARE, sql)
    assert item["status"] != rt.MATCHED and item["name"] is None, why


def test_a_share_of_a_distinct_count_is_not_matched_and_is_a_different_number(tmp_path):
    """Distinct values repeat across slices, so the slices' distinct counts do not sum to the
    group's: the FILTER form and the window form return different numbers."""
    binding = "100.0 * COUNT(DISTINCT x) / NULLIF(SUM(COUNT(DISTINCT x)) OVER (), 0)"
    written = (
        "SELECT g, 100.0 * COUNT(DISTINCT x) FILTER (WHERE p = 'paid') "
        "/ NULLIF(COUNT(DISTINCT x), 0) AS v FROM t GROUP BY g"
    )
    assert _item(tmp_path, binding, written)["status"] != rt.MATCHED
    duckdb = pytest.importorskip("duckdb")
    conn = duckdb.connect()
    conn.execute("CREATE TABLE t (g INTEGER, p TEXT, x INTEGER)")
    conn.executemany(
        "INSERT INTO t VALUES (?, ?, ?)", [(1, "paid", 10), (1, "open", 10), (1, "open", 5)]
    )
    window = (
        "SELECT g, v FROM (SELECT g, p, 100.0 * COUNT(DISTINCT x) "
        "/ NULLIF(SUM(COUNT(DISTINCT x)) OVER (PARTITION BY g), 0) AS v FROM t GROUP BY g, p) "
        "WHERE p = 'paid'"
    )
    assert _run(conn, written) != _run(conn, window)


def test_a_share_over_filtered_rows_names_the_metric_without_matching_it(tmp_path):
    """A WHERE restricts the total as well as the slice. That is a window over filtered rows, which
    the receipt does not compare: it says which metric the column is written as, and no more."""
    for sql in (
        "SELECT g, 100.0 * SUM(x) FILTER (WHERE p = 'paid') / NULLIF(SUM(x), 0) AS v "
        "FROM t WHERE g > 1 GROUP BY g",
        f"SELECT p, {SHARE} AS v FROM t WHERE g > 1 GROUP BY p",
    ):
        item = _item(tmp_path, SHARE, sql)
        assert item["status"] == rt.UNDETERMINED, sql
        assert item["unconfirmed"] == {"name": "m", "area": "s"}, sql


def _sqlite(rows):
    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE t (g INTEGER, p TEXT, x INTEGER)")
    conn.executemany("INSERT INTO t VALUES (?, ?, ?)", rows)
    return conn


def _duckdb(rows):
    duckdb = pytest.importorskip("duckdb")
    conn = duckdb.connect()
    conn.execute("CREATE TABLE t (g INTEGER, p TEXT, x INTEGER)")
    if rows:
        conn.executemany("INSERT INTO t VALUES (?, ?, ?)", rows)
    return conn


# The engine each executed check runs on, and the storage type its receipt is assembled for.
ENGINES = {
    "sqlite": (_sqlite, "SQLite"),
    "duckdb": (_duckdb, "DuckDB"),
    "postgres": (_postgres, "PostgreSQL"),
}


# `_ROWS` with group 1's slice made a share no integer division gives exactly: 2 rows of 6, 1 value
# of 3, 10 of 23. On even quotients Postgres's truncation would not show.
SHARE_ROWS = [*_ROWS, (1, "open", 8), (1, "open", None), (1, "open", None)]


def _rounded(rows):
    return [(g, None if v is None else round(float(v), 9)) for g, v in rows]


@pytest.mark.parametrize("engine", sorted(ENGINES))
@pytest.mark.parametrize(
    "aggregate", ["SUM(x)", "COUNT(*)", "COUNT(x)"], ids=["sum", "count-rows", "count-values"]
)
@pytest.mark.parametrize(
    "scale", ["100.0 * ", "100 * ", ""], ids=["decimal", "integer", "unscaled"]
)
def test_the_filter_form_is_matched_exactly_where_it_returns_the_window_forms_numbers(
    tmp_path, engine, aggregate, scale
):
    """The claim the match makes, executed: per group, the FILTER form is the window form's value on
    the slice's row, over data with NULL values, a group without the slice, a NULL slice, a
    group whose slice is all NULL and a share no integer division gives exactly.

    Except on Postgres with an integer dividend, where `SUM(COUNT(*))` is numeric beside a bigint
    `COUNT(*)`: the FILTER form divides integers and truncates, the window form does not, so there
    the receipt does not match the two (Copilot on #759). Postgres runs when
    `AGAMI_IT_PG_PASSWORD` is set; the receipt half is checked for it either way."""
    connect, storage_type = ENGINES[engine]
    binding = f"{scale}{aggregate} / NULLIF(SUM({aggregate}) OVER (), 0)"
    written = (
        f"SELECT g, {scale}{aggregate} FILTER (WHERE p = 'paid') / NULLIF({aggregate}, 0) AS v "
        "FROM t GROUP BY g"
    )
    alike = engine != "postgres" or scale == "100.0 * "
    item = _item(tmp_path, binding, written, storage_type=storage_type)
    assert (item["status"] == rt.MATCHED) is alike, item
    executed = written.replace(
        "GROUP BY g", "GROUP BY g HAVING COUNT(*) FILTER (WHERE p = 'paid') > 0 ORDER BY g"
    )
    window = (
        f"SELECT g, v FROM (SELECT g, p, {scale}{aggregate} "
        f"/ NULLIF(SUM({aggregate}) OVER (PARTITION BY g), 0) AS v FROM t GROUP BY g, p) w "
        "WHERE p = 'paid' ORDER BY g"
    )
    conn = connect(SHARE_ROWS)
    try:
        got, want = _run(conn, executed), _run(conn, window)
    finally:
        conn.close()
    assert not isinstance(got, str) and not isinstance(want, str), (got, want)
    assert (_rounded(got) == _rounded(want)) is alike, (got, want)


@pytest.mark.parametrize(
    "scale,witness",
    [("100 * ", (33, 33.333333333)), ("", (0, 0.333333333))],
    ids=["integer", "unscaled"],
)
def test_an_integer_count_share_on_postgres_is_a_different_number(tmp_path, scale, witness):
    """Copilot's case on #759: one paid row out of three. On Postgres the FILTER form returns the
    truncated quotient and the window form the exact one, so the receipt reads them as different
    numbers; DuckDB and SQLite return one number for both and match them."""
    binding = f"{scale}COUNT(*) / NULLIF(SUM(COUNT(*)) OVER (), 0)"
    written = f"SELECT {scale}COUNT(*) FILTER (WHERE p = 'paid') / NULLIF(COUNT(*), 0) AS v FROM t"
    assert _item(tmp_path, binding, written)["status"] != rt.MATCHED
    for storage_type in ("SQLite", "DuckDB"):
        assert _item(tmp_path, binding, written, storage_type=storage_type)["status"] == rt.MATCHED
    conn = _postgres([(1, "paid", 1), (1, "open", 1), (1, "open", 1)])
    try:
        got = _run(conn, written)
        want = _run(
            conn,
            f"SELECT v FROM (SELECT p, {scale}COUNT(*) / NULLIF(SUM(COUNT(*)) OVER (), 0) AS v "
            "FROM t GROUP BY p) w WHERE p = 'paid'",
        )
    finally:
        conn.close()
    assert (round(float(got[0][0]), 9), round(float(want[0][0]), 9)) == witness


PAID_OPEN = [(1, "paid", 10), (1, "open", 30)]


def test_a_window_share_under_having_is_not_matched(tmp_path):
    """A HAVING drops groups before an actual window runs, so the window totals only what is left:
    with paid 10 and open 30, `HAVING p = 'paid'` makes the paid share 100, not 25 (Copilot on
    #759). The receipt names the metric and does not match it, as for a WHERE."""
    for having in ("p = 'paid'", "SUM(x) > 0"):
        item = _item(tmp_path, SHARE, f"SELECT p, {SHARE} AS v FROM t GROUP BY p HAVING {having}")
        assert item["status"] == rt.UNDETERMINED, having
        assert item["unconfirmed"] == {"name": "m", "area": "s"}, having
    conn = _sqlite(PAID_OPEN)
    try:
        assert _run(conn, f"SELECT p, {SHARE} FROM t GROUP BY p HAVING p = 'paid'") == [
            ("paid", 100.0)
        ]
        assert _run(conn, f"SELECT p, {SHARE} FROM t GROUP BY p ORDER BY p") == [
            ("open", 75.0),
            ("paid", 25.0),
        ]
    finally:
        conn.close()


def test_a_filter_share_under_having_or_a_window_under_qualify_is_still_matched(tmp_path):
    """Where the share is complete before the condition drops rows, the condition only picks which
    rows are shown: a FILTER form's HAVING (it has no window), and a QUALIFY, which runs after the
    window."""
    filter_share = (
        "SELECT g, 100.0 * SUM(x) FILTER (WHERE p = 'paid') / NULLIF(SUM(x), 0) AS v "
        "FROM t GROUP BY g HAVING g > 1"
    )
    item = _item(tmp_path, SHARE, filter_share)
    assert (item["status"], item["name"]) == (rt.MATCHED, "m")
    qualified = f"SELECT p, {SHARE} AS v FROM t GROUP BY p QUALIFY p = 'paid'"
    item = _item(tmp_path, SHARE, qualified, storage_type="DuckDB")
    assert (item["status"], item["name"]) == (rt.MATCHED, "m")
    conn = _duckdb(PAID_OPEN)
    try:
        assert _run(conn, qualified) == [("paid", 25.0)]
    finally:
        conn.close()
