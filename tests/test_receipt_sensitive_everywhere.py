"""No receipt section carries a value compared with a sensitive column (#659).

The columns section's conditions withheld such a value, and the other sections that write a
condition or an expression out did not: a join's `predicate`, an aggregate's label (and the copy of
it on each finding), a matched metric's `expression`, a declared relationship's `on:` (on the join
item and in a restriction's `via …` line) and a declared filter's `expr`. Each now goes through the
same withholding: inside a condition naming a sensitive column, every leaf that is not a name is
`<withheld>`. A condition naming no sensitive column keeps its values.

The receipt is returned to the calling AI and stored with the query, so the test that matters for
each section is that the value appears nowhere in the receipt at all.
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
from semantic_model import runtime as rt  # noqa: E402

SECRET = "person@example.com"
BINDING_SECRET = "binding@example.com"
FILTER_SECRET = "filter@example.com"
REL_SECRET = "rel@example.com"

FK = {
    "from_table": "orders",
    "from_column": "customer_id",
    "to_table": "customers",
    "to_column": "id",
    "relationship": "many_to_one",
    "confidence": "confirmed",
    "review_state": "approved",
}
BILLED = {
    "from_table": "orders",
    "to_table": "customers",
    "on": f"orders.billed_to_id = customers.id AND customers.email = '{REL_SECRET}'",
    "relationship": "many_to_one",
    "confidence": "confirmed",
    "review_state": "approved",
}

METRICS = {
    "order_count": ("COUNT(*)", ["orders"]),
    "known_customers": (f"COUNT(*) FILTER (WHERE email = '{BINDING_SECRET}')", ["customers"]),
    "paid_orders": ("COUNT(*) FILTER (WHERE status = 'paid')", ["orders"]),
}


def _org(tmp_path, *, relationships=(FK,), metrics=None, customer_filters=None, extra_columns=()):
    root = tmp_path / "p"
    (root / "subject_areas" / "s" / "tables").mkdir(parents=True)
    (root / "subject_areas" / "s" / "metrics").mkdir(parents=True)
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
    names = ("orders", "customers", "leads")
    (root / "subject_areas" / "s" / "subject_area.yaml").write_text(
        yaml.safe_dump(
            {
                "name": "s",
                "tables": [
                    {"storage_connection": "c", "schema": "public", "table": t} for t in names
                ],
            }
        )
    )
    (root / "subject_areas" / "s" / "relationships.yaml").write_text(
        yaml.safe_dump({"relationships": list(relationships)})
    )

    def _table(name, columns, **kw):
        doc = {
            "name": name,
            "schema": "public",
            "storage_connection": "c",
            "grain": ["id"],
            "description": name,
            "columns": columns,
            **kw,
        }
        (root / "subject_areas" / "s" / "tables" / f"{name}.yaml").write_text(yaml.safe_dump(doc))

    _table(
        "orders",
        [
            {"name": "id", "type": "integer", "primary_key": True},
            {"name": "customer_id", "type": "integer"},
            {"name": "billed_to_id", "type": "integer"},
            {"name": "status", "type": "string"},
            {"name": "total_amount", "type": "decimal"},
        ],
    )
    _table(
        "customers",
        [
            {"name": "id", "type": "integer", "primary_key": True},
            {"name": "region", "type": "string"},
            {"name": "email", "type": "string", "sensitive": True},
            *extra_columns,
        ],
        default_filters=customer_filters or [],
    )
    _table(
        "leads",
        [
            {"name": "id", "type": "integer", "primary_key": True},
            {"name": "email", "type": "string"},
        ],
    )
    for name, (binding, sources) in (METRICS if metrics is None else metrics).items():
        (root / "subject_areas" / "s" / "metrics" / f"{name}.yaml").write_text(
            yaml.safe_dump(
                {
                    "name": name,
                    "calculation": name,
                    "description": name,
                    "bindings": {"PostgreSQL": binding},
                    "source_tables": sources,
                    "confidence": "confirmed",
                    "review_state": "approved",
                    "signed_off_by": "you@example.com",
                    "signed_off_role": "data_owner",
                    "signed_off_at": "2026-01-01T00:00:00Z",
                }
            )
        )
    return L.load_datasource(root)


@pytest.fixture()
def org(tmp_path):
    return _org(tmp_path)


def _outputs(receipt):
    return [i for i in receipt["columns"]["items"] if i["kind"] == "output"]


def _absent(receipt, *secrets):
    blob = json.dumps(receipt)
    for secret in secrets:
        assert secret not in blob, secret


# --- joins.items[].predicate -----------------------------------------------------------------------


def test_a_join_predicate_withholds_a_value_compared_with_a_sensitive_column(org):
    receipt = rt.assemble_receipt(
        org,
        "SELECT COUNT(*) AS n FROM orders o JOIN customers c "
        f"ON c.id = o.customer_id AND c.email = '{SECRET}'",
    )
    (join,) = receipt["joins"]["items"]
    assert join["predicate"] == "c.id = o.customer_id AND c.email = <withheld>"
    _absent(receipt, SECRET)


@pytest.mark.parametrize(
    "cond",
    [
        f"c.email IN ('{SECRET}', 'other@example.com')",
        f"LOWER(c.email) LIKE '%{SECRET}%'",
        f"c.email = U&'{SECRET}'",
    ],
)
def test_every_value_in_a_sensitive_join_condition_is_withheld(org, cond):
    receipt = rt.assemble_receipt(
        org,
        f"SELECT COUNT(*) AS n FROM orders o JOIN customers c ON c.id = o.customer_id AND {cond}",
    )
    assert "<withheld>" in receipt["joins"]["items"][0]["predicate"]
    _absent(receipt, SECRET, "other@example.com")


# --- aggregates.items[].aggregate ------------------------------------------------------------------


def test_an_aggregate_withholds_a_value_compared_with_a_sensitive_column(org):
    receipt = rt.assemble_receipt(
        org,
        f"SELECT SUM(CASE WHEN c.email = '{SECRET}' THEN 1 END) AS n "
        "FROM orders o JOIN customers c ON c.id = o.customer_id",
    )
    (agg,) = receipt["aggregates"]["items"]
    assert agg["aggregate"] == "SUM(CASE WHEN c.email = <withheld> THEN <withheld> END)"
    _absent(receipt, SECRET)


def test_a_findings_copy_of_the_aggregate_is_withheld_too(org):
    # Summed on the one side of the declared join, so a fan finding carries the label.
    receipt = rt.assemble_receipt(
        org,
        f"SELECT SUM(CASE WHEN c.email = '{SECRET}' THEN c.id END) AS n "
        "FROM customers c JOIN orders o ON o.customer_id = c.id",
    )
    (agg,) = receipt["aggregates"]["items"]
    assert agg["findings"], agg
    assert {f["aggregate"] for f in agg["findings"]} == {agg["aggregate"]}
    assert "<withheld>" in agg["aggregate"]
    _absent(receipt, SECRET)


# --- columns.items[].expression (a curated metric binding) -----------------------------------------


def test_a_matched_bindings_expression_withholds_a_sensitive_comparison(org):
    receipt = rt.assemble_receipt(
        org, f"SELECT COUNT(*) FILTER (WHERE email = '{BINDING_SECRET}') AS n FROM customers"
    )
    (item,) = _outputs(receipt)
    assert item["status"] == rt.MATCHED and item["name"] == "known_customers"
    assert item["expression"] == "COUNT(*) FILTER(WHERE email = <withheld>)"
    _absent(receipt, BINDING_SECRET)


# --- tables.items[].filters[].expr (a declared filter) ---------------------------------------------


def test_a_declared_filter_on_a_sensitive_column_is_withheld(tmp_path):
    org = _org(tmp_path, customer_filters=[f"{{alias}}.email <> '{FILTER_SECRET}'"])
    for sql in (
        "SELECT c.region FROM customers c",
        f"SELECT c.region FROM customers c WHERE c.email <> '{FILTER_SECRET}'",
    ):
        receipt = rt.assemble_receipt(org, sql)
        (table,) = receipt["tables"]["items"]
        assert table["filters"][0]["expr"] == "c.email <> <withheld>", sql
        _absent(receipt, FILTER_SECRET)
    # The status is still judged on the declared text, not on the withheld rendering.
    applied = rt.assemble_receipt(
        org, f"SELECT c.region FROM customers c WHERE c.email <> '{FILTER_SECRET}'"
    )
    assert applied["tables"]["items"][0]["filters"][0]["status"] == "applied"


# --- joins.items[].on and a restriction's `via …` (a declared relationship's `on:`) ----------------


def test_a_declared_relationships_on_is_withheld_where_it_is_echoed(tmp_path):
    org = _org(tmp_path, relationships=(FK, BILLED))
    receipt = rt.assemble_receipt(
        org,
        "SELECT COUNT(*) AS n FROM orders o JOIN customers c ON o.billed_to_id = c.id "
        f"AND c.email = '{REL_SECRET}' WHERE c.region = 'eu'",
    )
    (join,) = receipt["joins"]["items"]
    assert join["status"] == "declared"
    assert join["on"] == "orders.billed_to_id = customers.id AND customers.email = <withheld>"
    (item,) = _outputs(receipt)
    assert any(
        "via orders.billed_to_id = customers.id AND customers.email = <withheld>" in line
        for line in item["restrictions"] or []
    ), item["restrictions"]
    _absent(receipt, REL_SECRET)


def test_unparseable_model_text_naming_a_sensitive_column_is_withheld_whole():
    sensitive = frozenset({"email"})
    assert rt._withheld_text("email = = 'x' (", sensitive) == rt._WITHHELD
    assert rt._withheld_text("status = = 'x' (", sensitive) == "status = = 'x' ("


@pytest.mark.parametrize(
    "text",
    [
        "\"email address\" = = 'x' (",
        "`email address` = = 'x' (",
        "[email address] = = 'x' (",
        "c.\"Email Address\" = = 'x' (",
        "email address = = 'x' (",
    ],
)
def test_unparseable_text_naming_a_quoted_sensitive_column_is_withheld_whole(text):
    # The name needs quoting, so it is not one word: matching words alone returned the value.
    assert rt._withheld_text(text, frozenset({"email address"})) == rt._WITHHELD


def test_unparseable_text_naming_a_unicode_sensitive_column_is_withheld_whole():
    sensitive = frozenset({"correo_electrónico"})
    for text in ("correo_electrónico = = 'x' (", "\"CORREO_ELECTRÓNICO\" = = 'x' ("):
        assert rt._withheld_text(text, sensitive) == rt._WITHHELD, text
    # A longer name that only contains the sensitive one is a different column.
    assert rt._withheld_text("correo_electrónico_2 = = 'x' (", sensitive) != rt._WITHHELD


def test_unparseable_text_naming_no_sensitive_column_is_kept_quoted_or_not():
    sensitive = frozenset({"email address"})
    for text in ("\"home address\" = = 'x' (", "`email_address2` = = 'x' ("):
        assert rt._withheld_text(text, sensitive) == text


def test_parsed_text_naming_a_quoted_sensitive_column_with_a_space_is_withheld():
    sensitive = frozenset({"email address"})
    assert rt._withheld_text("\"email address\" = 'x'", sensitive) == (
        '"email address" = <withheld>'
    )
    assert rt._withheld_text("\"home address\" = 'x'", sensitive) == "\"home address\" = 'x'"


def test_a_join_on_a_quoted_sensitive_column_with_a_space_withholds_the_value(tmp_path):
    org = _org(
        tmp_path,
        extra_columns=[
            {"name": "email address", "type": "string", "sensitive": True},
            {"name": "home region", "type": "string"},
        ],
    )
    receipt = rt.assemble_receipt(
        org,
        "SELECT COUNT(*) AS n FROM orders o JOIN customers c "
        f"ON c.id = o.customer_id AND c.\"email address\" = '{SECRET}'",
    )
    assert receipt["joins"]["items"][0]["predicate"] == (
        'c.id = o.customer_id AND c."email address" = <withheld>'
    )
    _absent(receipt, SECRET)
    receipt = rt.assemble_receipt(
        org,
        "SELECT COUNT(*) AS n FROM orders o JOIN customers c "
        "ON c.id = o.customer_id AND c.\"home region\" = 'eu'",
    )
    assert receipt["joins"]["items"][0]["predicate"] == (
        "c.id = o.customer_id AND c.\"home region\" = 'eu'"
    )


# --- a USING key counts as naming the column, as it does for the columns section -------------------


def test_a_sensitive_using_key_makes_a_renamed_comparison_withheld(org):
    # `email` is named only as a USING key; `s.v` reads a step, so it may be any column renamed.
    sql = (
        "SELECT SUM(CASE WHEN s.v = 'secret-value' THEN 1 END) AS n "
        "FROM customers c JOIN leads l USING (email) "
        "JOIN (SELECT id, region AS v FROM customers) s ON s.id = c.id AND s.v = 'secret-value'"
    )
    receipt = rt.assemble_receipt(org, sql)
    assert receipt["aggregates"]["items"][0]["aggregate"] == (
        "SUM(CASE WHEN s.v = <withheld> THEN <withheld> END)"
    )
    assert any(
        j["predicate"] == "s.id = c.id AND s.v = <withheld>" for j in receipt["joins"]["items"]
    ), receipt["joins"]["items"]
    _absent(receipt, "secret-value")


# --- the control: nothing sensitive, nothing withheld ----------------------------------------------


def test_a_condition_naming_no_sensitive_column_keeps_its_values(org):
    receipt = rt.assemble_receipt(
        org,
        "SELECT SUM(CASE WHEN o.status = 'paid' THEN 1 END) AS n FROM orders o "
        "JOIN customers c ON c.id = o.customer_id AND c.region = 'eu'",
    )
    assert receipt["joins"]["items"][0]["predicate"] == "c.id = o.customer_id AND c.region = 'eu'"
    assert receipt["aggregates"]["items"][0]["aggregate"] == (
        "SUM(CASE WHEN o.status = 'paid' THEN 1 END)"
    )
    assert "<withheld>" not in json.dumps(receipt)


def test_a_binding_and_filter_naming_no_sensitive_column_keep_the_authors_text(tmp_path):
    org = _org(tmp_path, customer_filters=["{alias}.region <> 'test'"])
    receipt = rt.assemble_receipt(
        org, "SELECT COUNT(*) FILTER (WHERE status = 'paid') AS n FROM orders"
    )
    (item,) = _outputs(receipt)
    assert item["name"] == "paid_orders"
    assert item["expression"] == "COUNT(*) FILTER (WHERE status = 'paid')"
    receipt = rt.assemble_receipt(org, "SELECT c.id FROM customers c")
    assert receipt["tables"]["items"][0]["filters"][0]["expr"] == "c.region <> 'test'"


# --- a single candidate is still checked against the tables read -----------------------------------


@pytest.mark.parametrize("sources", [["orders"], ["public.orders"]])
def test_a_count_over_customers_never_matches_a_count_metric_on_orders(tmp_path, sources):
    org = _org(tmp_path, metrics={"order_count": ("COUNT(*)", sources)})
    (item,) = _outputs(rt.assemble_receipt(org, "SELECT COUNT(*) AS n FROM customers"))
    assert item["name"] is None and item["status"] != rt.MATCHED
    (item,) = _outputs(rt.assemble_receipt(org, "SELECT COUNT(*) AS n FROM orders"))
    assert item["name"] == "order_count" and item["status"] == rt.MATCHED
