"""Unit tests for semantic_model/dialects.py — catalog SQL + type maps per dialect.

These verify the *generated SQL* (canonical aliases present, right catalog objects,
correct quoting / row-limit syntax) and the native-type → ColumnType maps. No live
DB — only PostgreSQL + Snowflake are live-verified elsewhere; the other ten are
catalog-implemented + unit-tested here against their generated SQL.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

pytest.importorskip("pydantic")

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "plugins" / "agami" / "scripts"))

from semantic_model import dialects as D  # noqa: E402

ALL = ["postgres", "supabase", "redshift", "mysql", "snowflake", "bigquery",
       "sqlite", "sqlserver", "databricks", "trino", "oracle", "duckdb"]


@pytest.mark.parametrize("key", ALL)
def test_dialect_resolves(key):
    d = D.get_dialect(key)
    assert d.name in (
        "PostgreSQL", "MySQL", "Snowflake", "BigQuery", "Redshift", "SQLite",
        "DuckDB", "SQLServer", "Databricks", "Trino", "Oracle",
    )


@pytest.mark.parametrize("key", ALL)
def test_columns_sql_has_canonical_aliases(key):
    d = D.get_dialect(key)
    sql = d.sql_columns("S", "T")
    assert "column_name" in sql and "data_type" in sql


@pytest.mark.parametrize("key", ALL)
def test_header_is_universal_where_1_0(key):
    d = D.get_dialect(key)
    assert "WHERE 1=0" in d.header_sql("S", "T")


def test_unknown_dialect_raises():
    with pytest.raises(ValueError):
        D.get_dialect("cassandra")


def test_supabase_maps_to_postgres():
    assert D.get_dialect("supabase").name == "PostgreSQL"


# --- quoting ---


def test_quoting_per_family():
    assert D.get_dialect("postgres").quote_ident("x") == '"x"'
    assert D.get_dialect("mysql").quote_ident("x") == "`x`"
    assert D.get_dialect("databricks").quote_ident("x") == "`x`"
    assert D.get_dialect("sqlserver").quote_ident("x") == "[x]"


@pytest.mark.parametrize("key", ["mysql", "snowflake", "bigquery", "databricks", "redshift"])
def test_a_trailing_backslash_cannot_end_the_literal_where_it_escapes(key):
    """These engines read `\\` as an escape inside a string literal, so `'acme\\'` would leave the
    literal open (#439)."""
    d = D.get_dialect(key)
    assert d.quote_lit("acme\\") == "'acme\\\\'"
    assert d.quote_lit("orders\\") in d.sql_columns("SALES_DATA", "orders\\")


@pytest.mark.parametrize("key", ["mysql", "snowflake", "redshift"])
def test_a_quote_is_doubled_where_the_engine_reads_a_doubled_quote(key):
    assert D.get_dialect(key).quote_lit("it's\\") == "'it''s\\\\'"


@pytest.mark.parametrize("key", ["bigquery", "databricks"])
def test_a_quote_is_written_in_octal_where_a_doubled_quote_is_two_literals(key):
    """Neither engine reads `''` as a quote, and the read-only gate refuses `\\'` on every engine,
    since it cannot know whether a backslash before a quote escapes it. `\\047` is a quote to both
    and puts no quote after a backslash."""
    assert D.get_dialect(key).quote_lit("it's\\") == "'it\\047s\\\\'"


_ROUND_TRIP_VALUES = ["it's", "ends\\", "a\\'b", "\\\\", "", "a\\047b", "'1", "''", "x'''y"]


@pytest.mark.parametrize("value", _ROUND_TRIP_VALUES, ids=repr)
@pytest.mark.parametrize("key", ALL)
def test_a_quoted_value_reads_back_as_one_literal_equal_to_it(key, value):
    """A value taken from the data and put into a literal must stay one literal: escaped the wrong
    way for the engine, the literal ends early or runs on, and the text after it is read as SQL."""
    sqlglot = pytest.importorskip("sqlglot")
    from semantic_model import sql_dialect

    d = D.get_dialect(key)
    lit = d.quote_lit(value)
    read = sql_dialect.sqlglot_dialect(d.name)
    tree = sqlglot.parse_one(f"SELECT {lit} AS x, 'next' AS y", read=read)
    assert len(tree.expressions) == 2, lit
    first = tree.expressions[0].this
    assert isinstance(first, sqlglot.exp.Literal) and first.is_string, lit
    assert first.this == value, lit


@pytest.mark.parametrize("value", ["it's", "a'b'1"], ids=repr)
@pytest.mark.parametrize("key", ALL)
def test_a_value_carrying_a_quote_passes_the_read_only_gate(key, value):
    """The gate refuses a quote after an odd run of backslashes on every engine, so an escape that
    wrote one would lose every probe of a value carrying a quote. (A backslash before a quote, and
    three quotes in a row, are refused there by design, so values that need them are not tried.)"""
    from sql_guard import check_read_only

    lit = D.get_dialect(key).quote_lit(value)
    assert check_read_only(f"SELECT {lit} AS x") is None, lit


@pytest.mark.parametrize("key", ["postgres", "sqlite", "sqlserver", "duckdb", "trino", "oracle"])
def test_a_backslash_stays_literal_where_it_does_not_escape(key):
    """Doubling it here would change the name being looked up."""
    assert D.get_dialect(key).quote_lit("acme\\") == "'acme\\'"


# --- row-limit syntax ---


def test_limit_syntax():
    assert "LIMIT 5" in D.get_dialect("postgres").sample_sql("s", "t", 5)
    assert "TOP 5" in D.get_dialect("sqlserver").sample_sql("s", "t", 5)
    assert "FETCH FIRST 5 ROWS ONLY" in D.get_dialect("oracle").sample_sql("s", "t", 5)


# --- catalog-source specifics ---


def test_sqlite_uses_pragma_not_information_schema():
    d = D.get_dialect("sqlite")
    assert "pragma_table_info" in d.sql_columns("main", "t")
    assert "information_schema" not in d.sql_columns("main", "t").lower()
    assert "pragma_foreign_key_list" in d.sql_foreign_keys_for_table("t")


def test_oracle_uses_data_dictionary():
    d = D.get_dialect("oracle")
    assert "all_tab_columns" in d.sql_columns("S", "T").lower()
    assert "all_constraints" in d.sql_foreign_keys("S").lower()


def test_bigquery_regioned_information_schema():
    d = D.get_dialect("bigquery")
    assert "INFORMATION_SCHEMA.SCHEMATA" in d.sql_schemas()
    assert "region-" in d.sql_schemas()


def test_mysql_fk_uses_referenced_columns():
    d = D.get_dialect("mysql")
    assert "referenced_table_name" in d.sql_foreign_keys("s")


@pytest.mark.parametrize("key", ["postgres", "supabase"])
def test_postgres_keys_read_pg_constraint_not_information_schema(key):
    # information_schema hides constraints from a SELECT-only role; pg_constraint does not.
    d = D.get_dialect(key)
    pk, fk = d.sql_primary_keys("s", "t"), d.sql_foreign_keys("s")
    for sql in (pk, fk):
        assert "pg_constraint" in sql and "information_schema" not in sql.lower()
    assert "contype = 'p'" in pk and "column_name" in pk and "ORDER BY k.ord" in pk
    assert "contype = 'f'" in fk
    for alias in ("from_table", "from_column", "from_schema", "to_table", "to_column", "to_schema"):
        assert f"AS {alias}" in fk
    assert "nspname = 's'" in pk and "relname = 't'" in pk and "nspname = 's'" in fk


def test_redshift_keeps_information_schema_keys():
    # No LATERAL or unnest ... WITH ORDINALITY on Redshift, so it must not inherit the pg_constraint form.
    d = D.get_dialect("redshift")
    assert "information_schema.table_constraints" in d.sql_primary_keys("s", "t")
    assert "information_schema.table_constraints" in d.sql_foreign_keys("s")
    assert "pg_constraint" not in d.sql_primary_keys("s", "t") + d.sql_foreign_keys("s")


def test_redshift_reads_columns_from_svv_columns():
    # A late-binding view's columns are absent from information_schema.columns, so a schema of such
    # views introspected as columnless tables. svv_columns lists them, under the same field names.
    d = D.get_dialect("redshift")
    one, bulk = d.sql_columns("s", "t"), d.sql_columns_bulk(["s"])
    for sql in (one, bulk):
        assert "FROM svv_columns" in sql and "information_schema.columns" not in sql
    assert "table_schema = 's'" in one and "table_name = 't'" in one
    assert "table_schema IN ('s')" in bulk
    assert d.sql_columns_bulk([]) is None
    # PostgreSQL itself keeps the standard catalog.
    assert "information_schema.columns" in D.get_dialect("postgres").sql_columns("s", "t")


def test_redshift_lists_schemas_the_user_may_use_not_only_owns():
    # information_schema.schemata lists only owned schemas on Redshift, so a read-only role listed
    # none and discovery found no tables (#558).
    d = D.get_dialect("redshift")
    sql = d.sql_schemas()
    assert "FROM pg_namespace" in sql and "information_schema.schemata" not in sql
    assert "has_schema_privilege(nspname, 'USAGE')" in sql
    assert "'information_schema', 'pg_catalog'" in sql and "LEFT(nspname, 3) <> 'pg_'" in sql
    assert "AS schema_name" in sql
    # PostgreSQL itself keeps the standard view, which lists schemas the user has any privilege on.
    assert "information_schema.schemata" in D.get_dialect("postgres").sql_schemas()


def test_redshift_discovery_finds_tables_for_a_role_that_owns_no_schema():
    from semantic_model import introspect as I

    d = D.get_dialect("redshift")

    def runner(sql: str) -> list[dict]:
        if "information_schema.schemata" in sql:
            return []  # what a role that owns nothing sees on Redshift
        if "FROM pg_namespace" in sql:
            return [{"schema_name": "sales"}]
        if "information_schema.tables" in sql and "'sales'" in sql:
            return [{"schema_name": "sales", "table_name": "orders_v", "table_type": "VIEW"}]
        return []

    report = I.IntrospectReport(profile="p", db_type="redshift", out_dir="o", dry_run=True)
    assert I._discover_tables(d, runner, None, report) == [("sales", "orders_v")]
    assert report.mode_per_capability["tables"] == "catalog"


def test_unenforced_fk_dialects_flagged():
    assert D.get_dialect("redshift").fk_enforced is False
    assert D.get_dialect("databricks").fk_enforced is False
    assert D.get_dialect("trino").fk_enforced is False
    assert D.get_dialect("postgres").fk_enforced is True


# --- type maps ---


@pytest.mark.parametrize("raw,scale,expected", [
    ("INT64", None, "integer"),
    ("STRING", None, "string"),
    ("FLOAT64", None, "float"),
    ("NUMERIC", None, "decimal"),
    ("BOOL", None, "boolean"),
    ("TIMESTAMP", None, "timestamp"),
    ("DATE", None, "date"),
    ("BYTES", None, "bytes"),
    ("STRUCT<x INT64>", None, "array"),
    ("NUMBER", 0, "integer"),
    ("NUMBER", 2, "decimal"),
    ("nvarchar", None, "string"),
    ("uniqueidentifier", None, "uuid"),
    ("bit", None, "boolean"),
    ("VARCHAR2", None, "string"),
    ("jsonb", None, "json"),
])
def test_type_normalization(raw, scale, expected):
    assert D.normalize_type(raw, numeric_scale=scale) == expected
