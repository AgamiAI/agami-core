"""A table reply lists the tables a requested one could also join by name only (#477, #747).

How to join them was most of a `dataset_names` reply on a hub table. The call that names one of them
returns the join with its columns. Synthetic, generic names only.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

pytest.importorskip("pydantic")

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "packages" / "agami-core" / "src"))

import tools  # noqa: E402


def _edge(frm, to, fc, tc, **extra):
    return {
        "from_table": frm,
        "to_table": to,
        "from_column": fc,
        "to_column": tc,
        "from_schema": "public",
        "to_schema": "public",
        "join_type": "LEFT",
        "relationship": "many_to_one",
        **extra,
    }


REQ = {"orders", "customers"}
SCHEMAS = {"orders": "public", "customers": "public"}


def _split(edges):
    return tools._split_other_joins(edges, REQ, SCHEMAS)


def test_a_join_between_two_requested_tables_stays_in_full():
    edge = _edge("orders", "customers", "customer_id", "id", description="who ordered")
    kept, other = _split([edge])
    assert kept == [edge] and other == []


def test_another_table_is_listed_once_however_many_joins_lead_to_it():
    merged = {k: v for k, v in _edge("orders", "dates", None, None).items() if "column" not in k}
    merged["column_pairs"] = [["ordered_on", "date_key"], ["shipped_on", "date_key"]]
    cond = "orders.due = dates.date_key AND dates.current_flag = 'Y'"
    kept, other = _split(
        [
            _edge("orders", "dates", "ordered_on", "date_key"),
            merged,
            _edge("orders", "dates", "due", "date_key", on=cond),
        ]
    )
    assert kept == []
    assert other == [{"from": "orders", "tables": ["dates"]}]


def test_each_requested_table_lists_its_own_from_either_end_of_the_join():
    _, other = _split(
        [
            _edge("lines", "orders", "order_id", "id"),
            _edge("orders", "dates", "ordered_on", "date_key"),
            _edge("customers", "dates", "joined_on", "date_key"),
        ]
    )
    assert other == [
        {"from": "orders", "tables": ["lines", "dates"]},
        {"from": "customers", "tables": ["dates"]},
    ]


def test_a_join_that_runs_elsewhere_is_left_whole():
    edge = _edge("orders", "far", "f", "id", executable="split")
    kept, other = _split([edge])
    assert kept == [edge] and other == []


def test_a_table_in_another_schema_is_listed_by_the_name_that_opens_it():
    _, other = _split(
        [
            _edge("orders", "dates", "a", "k"),
            _edge("orders", "regions", "b", "k", to_schema="ref"),
            _edge("orders", "ref.places", "c", "k", to_schema="ref"),
            _edge("archive.notes", "orders", "order_id", "id", from_schema="archive"),
        ]
    )
    (listed,) = other
    assert listed["tables"] == ["dates", "ref.regions", "ref.places", "archive.notes"]


def test_a_name_declared_under_two_schemas_is_listed_with_its_own():
    """`customers` in both `public` and `archive`: a bare name passed back would return both."""
    edge = _edge("orders", "customers", "customer_id", "id")
    _, other = tools._split_other_joins([edge], REQ - {"customers"}, SCHEMAS)
    assert other == [{"from": "orders", "tables": ["customers"]}]
    _, other = tools._split_other_joins(
        [edge], REQ - {"customers"}, SCHEMAS, frozenset({"customers"}))
    assert other == [{"from": "orders", "tables": ["public.customers"]}]


def test_the_shared_contract_declares_it():
    import contracts

    assert "joins_to_other_tables" in contracts.DatasourceSchemaResult.model_fields
