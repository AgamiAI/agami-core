"""The receipt lists a column read only as a `JOIN ... USING` key, and a NATURAL JOIN's keys (#626).

`SELECT t.x FROM public.t t JOIN public.u u USING (id)` reads `id` on both tables, but the
receipt's `columns.items` named only `public.t.x`: the walk read `exp.Column` nodes, and a USING
key is a bare identifier on the join. Anything deciding from the receipt whether a statement touched
a `sensitive: true` column missed it. A USING key is now listed for each side of the join it
resolves to, as `ON t.id = u.id` would be. A NATURAL JOIN lists the columns both sides share when
the model declares both sides, and says on the section's marker when it cannot tell.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

pytest.importorskip("pydantic")
pytest.importorskip("sqlglot")
yaml = pytest.importorskip("yaml")

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "plugins" / "agami" / "scripts"))

from semantic_model import loader as L  # noqa: E402
from semantic_model import models as m  # noqa: E402
from semantic_model import runtime as rt  # noqa: E402


def _table(name: str, columns: list[dict]) -> dict:
    return {
        "name": name,
        "schema": "public",
        "storage_connection": "c",
        "grain": [columns[0]["name"]],
        "description": name,
        "columns": columns,
    }


@pytest.fixture()
def org(tmp_path):
    p = tmp_path / "p"
    (p / "datasources" / "c").mkdir(parents=True)
    tables = p / "subject_areas" / "s" / "tables"
    tables.mkdir(parents=True)
    (p / "datasource.yaml").write_text(
        yaml.safe_dump(
            {
                "datasource": "p",
                "version": 1,
                "storage_connections": [{"name": "c", "ref": "datasources/c/storage.yaml"}],
                "subject_areas": ["subject_areas/s"],
            }
        )
    )
    (p / "datasources" / "c" / "storage.yaml").write_text(
        yaml.safe_dump({"name": "c", "storage_type": "PostgreSQL"})
    )
    (p / "subject_areas" / "s" / "subject_area.yaml").write_text(
        yaml.safe_dump(
            {
                "name": "s",
                "tables": [
                    {"storage_connection": "c", "schema": "public", "table": n}
                    for n in ("t", "u", "v")
                ],
            }
        )
    )
    (tables / "t.yaml").write_text(
        yaml.safe_dump(
            _table(
                "t",
                [
                    {"name": "id", "type": "integer", "primary_key": True},
                    {"name": "x", "type": "integer"},
                    {"name": "cat", "type": "string"},
                    {"name": "email", "type": "string", "sensitive": True},
                ],
            )
        )
    )
    (tables / "u.yaml").write_text(
        yaml.safe_dump(
            _table(
                "u",
                [
                    {"name": "id", "type": "integer", "primary_key": True},
                    {"name": "t_id", "type": "integer"},
                    {"name": "y", "type": "integer"},
                    {"name": "email", "type": "string", "sensitive": True},
                ],
            )
        )
    )
    (tables / "v.yaml").write_text(
        yaml.safe_dump(
            _table(
                "v",
                [
                    {"name": "vid", "type": "integer", "primary_key": True},
                    {"name": "y", "type": "integer"},
                    {"name": "z", "type": "integer"},
                ],
            )
        )
    )
    (p / "subject_areas" / "s" / "relationships.yaml").write_text(
        yaml.safe_dump(
            {
                "relationships": [
                    {
                        "from_table": "u",
                        "from_column": "t_id",
                        "to_table": "t",
                        "to_column": "id",
                        "from_schema": "public",
                        "to_schema": "public",
                        "relationship": "many_to_one",
                        "confidence": "confirmed",
                    }
                ]
            }
        )
    )
    return L.load_datasource(p)


def _columns(org, sql: str) -> dict:
    return rt.assemble_receipt(org, sql)["columns"]


def _references(org, sql: str) -> set[str]:
    # Folded: a reference keeps the spelling the statement wrote, and these tests are about whether
    # a column is listed at all.
    return {i["column"].lower() for i in _columns(org, sql)["items"] if i["kind"] == "reference"}


def test_a_using_key_is_listed_for_both_joined_tables_like_an_on_join(org):
    on = _references(org, "SELECT t.x FROM public.t t JOIN public.u u ON t.id = u.id")
    using = _references(org, "SELECT t.x FROM public.t t JOIN public.u u USING (id)")
    assert using == on == {"public.t.id", "public.t.x", "public.u.id"}


def test_every_column_of_a_multi_column_using_is_listed(org):
    refs = _references(org, "SELECT t.x FROM public.t t JOIN public.u u USING (id, email)")
    assert {"public.t.id", "public.u.id", "public.t.email", "public.u.email"} <= refs


@pytest.mark.parametrize("side", ["LEFT", "RIGHT", "FULL", "LEFT OUTER", "INNER"])
def test_an_outer_or_inner_using_join_lists_the_key_on_both_sides(org, side):
    refs = _references(org, f"SELECT t.x FROM public.t t {side} JOIN public.u u USING (id)")
    assert {"public.t.id", "public.u.id"} <= refs


def test_unaliased_schema_qualified_tables(org):
    refs = _references(org, "SELECT x FROM public.t JOIN public.u USING (id)")
    assert {"public.t.id", "public.u.id"} <= refs


def test_an_upper_case_or_quoted_key_is_listed(org):
    assert {"public.t.id", "public.u.id"} <= _references(
        org, "SELECT t.x FROM public.t t JOIN public.u u USING (ID)"
    )
    assert {"public.t.id", "public.u.id"} <= _references(
        org, 'SELECT t.x FROM public.t t JOIN public.u u USING ("id")'
    )


def test_a_using_join_inside_a_subquery_or_a_cte_is_listed(org):
    sub = "SELECT s.x FROM (SELECT t.x FROM public.t t JOIN public.u u USING (id)) s"
    cte = "WITH s AS (SELECT t.x FROM public.t t JOIN public.u u USING (id)) SELECT s.x FROM s"
    assert {"public.t.id", "public.u.id"} <= _references(org, sub)
    assert {"public.t.id", "public.u.id"} <= _references(org, cte)


def test_a_chained_using_resolves_against_every_table_to_its_left_that_has_the_column(org):
    # After `t JOIN u USING (id)` the two `id`s are one merged column, so a second USING (id) reads
    # both; `y` is declared on `v` and not on `t`, so only `v` holds it.
    both = "SELECT t.x FROM public.t t JOIN public.u u USING (id) JOIN public.u w USING (id)"
    assert {"public.t.id", "public.u.id"} <= _references(org, both)
    one = "SELECT t.x FROM public.t t JOIN public.v v ON t.id = v.vid JOIN public.u u USING (y)"
    refs = _references(org, one)
    assert {"public.v.y", "public.u.y"} <= refs
    assert "public.t.y" not in refs


def test_a_using_key_through_a_derived_table_names_the_table_behind_it(org):
    refs = _references(
        org, "SELECT t.x FROM public.t t JOIN (SELECT id, y FROM public.u) s USING (id)"
    )
    assert {"public.t.id", "public.u.id"} <= refs


def test_a_using_key_on_an_undeclared_table_keeps_the_written_name(org):
    refs = _references(org, "SELECT t.x FROM public.t t JOIN other o USING (id)")
    assert {"public.t.id", "other.id"} <= refs


def test_a_using_key_that_cannot_be_attributed_is_counted_on_the_marker(org):
    # Neither table left of the USING is declared, so which of them holds `id` is not known.
    cols = _columns(org, "SELECT 1 FROM a CROSS JOIN b JOIN public.u u USING (id)")
    assert "public.u.id" in {i["column"] for i in cols["items"] if i["kind"] == "reference"}
    assert cols["undetermined"] and "USING" in cols["undetermined"]


def test_a_using_join_leaves_the_marker_null_when_every_key_is_attributed(org):
    assert (
        _columns(org, "SELECT t.x FROM public.t t JOIN public.u u USING (id)")["undetermined"]
        is None
    )


def test_a_natural_join_lists_the_columns_both_declared_tables_share(org):
    cols = _columns(org, "SELECT t.x FROM public.t t NATURAL JOIN public.u u")
    refs = {i["column"] for i in cols["items"] if i["kind"] == "reference"}
    assert {"public.t.id", "public.u.id", "public.t.email", "public.u.email"} <= refs
    assert "public.t.cat" not in refs and "public.u.y" not in refs
    assert cols["undetermined"] is None


def test_a_natural_join_the_model_cannot_read_marks_the_section_incomplete(org):
    cols = _columns(
        org, "WITH s AS (SELECT * FROM public.u) SELECT t.x FROM public.t t NATURAL JOIN s"
    )
    assert cols["undetermined"] and "NATURAL" in cols["undetermined"]


def test_a_sensitive_column_read_only_as_a_using_key_is_in_the_receipt(org):
    # The consumer this bug hurt: deciding from the receipt whether a statement touched a column the
    # model marks sensitive.
    sensitive = {
        f"public.{t}.{c}" for t, cols in rt._sensitive_by_table(org)[0].items() for c in cols
    }
    refs = _references(org, "SELECT t.x FROM public.t t JOIN public.u u USING (email)")
    assert {"public.t.email", "public.u.email"} <= refs & sensitive


def test_a_sensitive_using_key_projected_unqualified_is_flagged_sensitive(org):
    # The merged USING column is the only column called `email` the SELECT can see, so projecting
    # it returns the raw value; before, the ambiguous name resolved to no table and nothing was flagged.
    items = _columns(org, "SELECT email FROM public.t t JOIN public.u u USING (email)")["items"]
    flagged = {i["column"] for i in items if i["kind"] == "reference" and i.get("sensitive")}
    assert {"public.t.email", "public.u.email"} <= flagged


def test_a_using_key_also_held_by_an_undeclared_table_on_the_left_is_counted(org):
    # `public.t` is known to hold `id`, but `a` is undeclared and may hold it too: `t.id` is listed
    # and the read the model cannot place is counted, not dropped.
    cols = _columns(org, "SELECT 1 FROM a JOIN public.t t ON a.k = t.x JOIN public.u u USING (id)")
    refs = {i["column"] for i in cols["items"] if i["kind"] == "reference"}
    assert {"public.t.id", "public.u.id"} <= refs
    assert cols["undetermined"] and "USING" in cols["undetermined"]


def test_a_using_key_a_declared_table_on_the_left_does_not_hold_leaves_the_marker_null(org):
    # `public.v` is declared without `id`, so only `t` can hold it: nothing is left to count.
    cols = _columns(
        org, "SELECT 1 FROM public.v v JOIN public.t t ON v.y = t.x JOIN public.u u USING (id)"
    )
    refs = {i["column"] for i in cols["items"] if i["kind"] == "reference"}
    assert {"public.t.id", "public.u.id"} <= refs and "public.v.id" not in refs
    assert cols["undetermined"] is None


def _metric_org(org, tmp_path):
    metrics = tmp_path / "p" / "subject_areas" / "s" / "metrics"
    metrics.mkdir()
    (metrics / "x_total.yaml").write_text(
        yaml.safe_dump(
            {
                "name": "x_total",
                "calculation": "x_total",
                "description": "x_total",
                "bindings": {"PostgreSQL": "SUM(x)"},
                "source_tables": ["t"],
                "confidence": "confirmed",
                "review_state": "approved",
                "signed_off_by": "you@example.com",
                "signed_off_role": "data_owner",
                "signed_off_at": "2026-01-01T00:00:00Z",
            }
        )
    )
    return L.load_datasource(tmp_path / "p")


@pytest.mark.parametrize(
    "join",
    ["NATURAL JOIN public.u u", "JOIN public.u u USING (email)"],
)
def test_a_sensitive_join_key_withholds_values_in_a_subquery_condition(org, tmp_path, join):
    # `public.t` and `public.u` share the sensitive `email`, which a NATURAL JOIN reads under no
    # column name: the statement read a sensitive column, so a condition holding a subquery keeps
    # its values out of the receipt, as it does for a USING key or an explicit reference.
    sql = (
        f"SELECT SUM(t.x) AS n FROM public.t t {join} "
        "WHERE t.cat IN (SELECT cat FROM public.v WHERE z = 7)"
    )
    (item,) = [
        i for i in _columns(_metric_org(org, tmp_path), sql)["items"] if i["kind"] == "output"
    ]
    assert "z = <withheld>" in item["restrictions"][0]


def test_a_natural_join_without_a_sensitive_key_still_shows_values(org, tmp_path):
    # `public.t` and `public.v` share no column, so nothing sensitive is read and the value stays.
    sql = (
        "SELECT SUM(t.x) AS n FROM public.t t NATURAL JOIN public.v v "
        "WHERE t.cat IN (SELECT cat FROM public.v WHERE z = 7)"
    )
    (item,) = [
        i for i in _columns(_metric_org(org, tmp_path), sql)["items"] if i["kind"] == "output"
    ]
    assert "z = 7" in item["restrictions"][0]


def _schema_table(schema: str, name: str, columns: list[str]) -> "m.Table":
    return m.Table(
        name=name,
        schema=schema,
        storage_connection="c",
        grain=[columns[0]],
        columns=[m.Column(name=c, type="integer") for c in columns],
    )


def test_a_natural_join_reads_the_columns_of_the_schema_it_names():
    # Two tables called `t`: `public.t` shares `id` and `email` with `public.u`, `sales.t` shares
    # `id` and `y`. A NATURAL JOIN on `sales.t` must not borrow `public.t`'s columns.
    org = m.Datasource(
        datasource="acme",
        subject_areas=[
            m.SubjectArea(
                name="s",
                tables_defined=[
                    _schema_table("public", "t", ["id", "x", "email"]),
                    _schema_table("sales", "t", ["id", "y"]),
                    _schema_table("public", "u", ["id", "y", "email"]),
                ],
            )
        ],
    )
    sales = _references(org, "SELECT 1 FROM sales.t s NATURAL JOIN public.u u")
    assert {"public.u.id", "public.u.y"} <= sales and "public.u.email" not in sales
    public = _references(org, "SELECT 1 FROM public.t p NATURAL JOIN public.u u")
    assert {"public.u.id", "public.u.email"} <= public and "public.u.y" not in public
    # Unqualified, `t` could be either: the join is counted, not read off one of them.
    cols = _columns(org, "SELECT 1 FROM t NATURAL JOIN public.u u")
    assert cols["undetermined"] and "NATURAL" in cols["undetermined"]
