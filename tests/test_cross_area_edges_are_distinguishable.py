"""The schema payload's cross-area block must say WHICH tables bridge two areas, once each.

It used to project `{from, to, for_questions_about}`, and nothing anywhere populates
`for_questions_about` — it was `setdefault`-ed empty when an edge was generated and never filled,
including in the sample model this product ships. So each entry was a bare pair of AREA names, and
a model whose `sales` area reaches `people` through a dozen different columns (assigned_to,
created_by, approved_by, …) emitted `sales → people` a dozen identical times.

Naming the endpoint tables fixed that for edges between DIFFERENT table pairs. It did not fix the
several edges that reach the SAME pair through different columns: the column is the only thing
telling those apart and this tier carries no columns, so they still serialized identically. An
adjacency map states each bridge once.

It carries the bridges and nothing else: a `{table: subject_area}` half rode here briefly and
was removed (#402) — the routing answer an agent acts on is a table name, which `dataset_names`
takes, and the one parameter an area would serve is one the instructions tell clients to omit.

The join mechanics stay off this tier on purpose — a `dataset_names` call returns each edge in full
(columns, `on`, cardinality, trust block) via `loader._relationships_among`. This tier answers the
routing question: which table do I ask for next.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

pytest.importorskip("pydantic")

import tools  # noqa: E402


def _model(root: Path) -> None:
    """Two areas; two edges to distinct tables, and three that reach ONE pair by three columns."""
    import yaml

    (root / "datasources" / "c").mkdir(parents=True)
    (root / "datasources" / "c" / "storage.yaml").write_text(
        yaml.safe_dump({"name": "c", "storage_type": "PostgreSQL"}))
    for area, tables in (("sales", ["orders", "returns"]), ("people", ["users"]),
                         ("finance", ["ledger", "budgets"])):
        adir = root / "subject_areas" / area
        (adir / "tables").mkdir(parents=True)
        for t in tables:
            (adir / "tables" / f"{t}.yaml").write_text(yaml.safe_dump({
                "name": t, "schema": "public", "storage_connection": "c", "grain": ["id"],
                "description": f"{t} table",
                "columns": [{"name": "id", "type": "integer", "primary_key": True},
                            {"name": "assigned_to", "type": "integer"},
                            {"name": "created_by", "type": "integer"},
                            {"name": "approved_by", "type": "integer"}]}))
        (adir / "subject_area.yaml").write_text(yaml.safe_dump({
            "name": area, "description": f"{area} area",
            "tables": [{"storage_connection": "c", "schema": "public", "table": t}
                       for t in tables]}))

    def _edge(from_table, column):
        return {"from_table": from_table, "to_table": "users", "from_column": column,
                "to_column": "id", "from_schema": "public", "to_schema": "public",
                "join_type": "LEFT", "relationship": "many_to_one",
                "confidence": "proposed", "review_state": "unreviewed",
                "from_subject_area": "sales", "to_subject_area": "people"}

    (root / "datasource.yaml").write_text(yaml.safe_dump({
        "datasource": "acme", "version": 1,
        "storage_connections": [{"name": "c", "ref": "datasources/c/storage.yaml"}],
        "subject_areas": ["subject_areas/sales", "subject_areas/people",
                          "subject_areas/finance"],
        # orders→users three times, by three different columns: the case that repeated. The
        # finance edge touches neither of the other areas, so an area scope has something to drop.
        "cross_subject_area_relationships": [_edge("orders", "assigned_to"),
                                             _edge("orders", "created_by"),
                                             _edge("orders", "approved_by"),
                                             _edge("returns", "created_by"),
                                             {"from_table": "budgets", "to_table": "ledger",
                                              "from_schema": "public", "to_schema": "public",
                                              "from_column": "assigned_to", "to_column": "id",
                                              "join_type": "LEFT",
                                              "relationship": "many_to_one",
                                              "confidence": "proposed",
                                              "review_state": "unreviewed",
                                              "from_subject_area": "finance",
                                              "to_subject_area": "finance"}]}))


@pytest.fixture()
def profile(tmp_path, monkeypatch):
    art = tmp_path / "art"
    _model(art / "acme")
    monkeypatch.setenv("AGAMI_ARTIFACTS_DIR", str(art))
    return "acme"


def _block(profile: str) -> dict:
    out = tools.tool_get_datasource_schema({"datasource": profile, "mode": "index"})
    return json.JSONDecoder().raw_decode(out)[0]["cross_area_relationships"]


def test_each_bridge_is_named_once(profile):
    assert _block(profile) == {"budgets": ["ledger"], "orders": ["users"], "returns": ["users"]}


def test_five_declared_edges_collapse_to_three_bridges(profile):
    """Three of the five reach orders→users by different columns. The routing answer is one."""
    assert sum(len(v) for v in _block(profile).values()) == 3, \
        "edges differing only by join column must not repeat the bridge they name"


def test_an_area_scope_drops_a_bridge_that_touches_neither_end(tmp_path, monkeypatch):
    """The finance bridge touches neither `people` nor `sales`, so scoping to `people` must lose
    it. Without an edge outside the scoped pair this assertion holds whatever the filter does."""
    art = tmp_path / "art"
    _model(art / "acme")
    monkeypatch.setenv("AGAMI_ARTIFACTS_DIR", str(art))
    out = tools.tool_get_datasource_schema(
        {"datasource": "acme", "mode": "index", "area": "people"})
    block = json.JSONDecoder().raw_decode(out)[0]["cross_area_relationships"]
    assert block == {"orders": ["users"], "returns": ["users"]}
    assert "budgets" not in block


def test_an_ambiguous_name_is_published_qualified_and_resolves_back_to_that_table(
        tmp_path, monkeypatch):
    """Where one name is declared under two schemas, each node is `schema.table`, and passing it
    back as `dataset_names` returns that table and never the other (#258). Published bare, both
    tables' edges landed on one node, and the qualified spelling used to resolve first-match.
    """
    import yaml

    art = tmp_path / "art"
    root = art / "acme"
    _model(root)
    fin = root / "subject_areas" / "finance"
    (fin / "tables" / "orders.yaml").write_text(yaml.safe_dump({
        "name": "orders", "schema": "archive", "storage_connection": "c", "grain": ["id"],
        "description": "archived orders",
        "columns": [{"name": "id", "type": "integer", "primary_key": True},
                    {"name": "assigned_to", "type": "integer"}]}))
    sa = yaml.safe_load((fin / "subject_area.yaml").read_text())
    sa["tables"].append({"storage_connection": "c", "schema": "archive", "table": "orders"})
    (fin / "subject_area.yaml").write_text(yaml.safe_dump(sa))
    doc = yaml.safe_load((root / "datasource.yaml").read_text())
    doc["cross_subject_area_relationships"].append({
        "from_table": "orders", "from_schema": "archive", "to_table": "ledger",
        "to_schema": "public", "from_column": "assigned_to", "to_column": "id",
        "join_type": "LEFT", "relationship": "many_to_one", "confidence": "proposed",
        "review_state": "unreviewed",
        "from_subject_area": "finance", "to_subject_area": "finance"})
    (root / "datasource.yaml").write_text(yaml.safe_dump(doc))
    monkeypatch.setenv("AGAMI_ARTIFACTS_DIR", str(art))

    joins = _block("acme")
    assert joins["archive.orders"] == ["ledger"]
    assert joins["public.orders"] == ["users"]
    assert "orders" not in joins, "a bare node would put both tables' edges on one name"
    for node, schema in (("archive.orders", "archive"), ("public.orders", "public")):
        out = tools.tool_get_datasource_schema({"datasource": "acme", "dataset_names": [node]})
        tables = json.JSONDecoder().raw_decode(out)[0]["tables"]
        assert [t["schema"] for t in tables.values()] == [schema], node


def test_every_published_name_is_one_dataset_names_accepts(profile):
    """The property the whole block exists for. Asserted by round trip rather than by reading:
    every node is passed back and must return a table."""
    for node in _block(profile):
        out = tools.tool_get_datasource_schema(
            {"datasource": profile, "dataset_names": [node]})
        tables = json.JSONDecoder().raw_decode(out)[0].get("tables") or {}
        assert tables, f"{node!r} was published but resolves to no table"


def test_an_unambiguous_name_is_not_needlessly_qualified(profile):
    """The counterpart: qualifying every name would be noise, and the model's own convention is
    that an author need not qualify what is unambiguous."""
    joins = _block(profile)
    assert joins.get("orders") == ["users"]
    assert not any("." in k for k in joins)


def test_the_areas_half_is_gone(profile):
    """#402. It reported where each table is defined, and nothing read it — `dataset_names` takes
    a table name, and `area` is a parameter the instructions tell clients to omit."""
    block = _block(profile)
    assert isinstance(block, dict)
    assert all(isinstance(v, list) for v in block.values()), "values are bridge lists, not areas"


def test_the_dead_field_is_no_longer_projected(profile):
    assert "for_questions_about" not in json.dumps(_block(profile))


def test_a_model_still_loads_when_it_declares_the_deprecated_field(tmp_path, monkeypatch):
    """The field stays DECLARED on the model. These models `forbid` unknown keys, and generation
    wrote `for_questions_about: []` into edges on disk — the shipped sample carries it twelve times
    — so removing it would fail every such model at load. Dropping it needs a format migration."""
    import yaml
    from semantic_model import loader as L

    art = tmp_path / "art"
    root = art / "acme"
    _model(root)
    doc = yaml.safe_load((root / "datasource.yaml").read_text())
    for rel in doc["cross_subject_area_relationships"]:
        rel["for_questions_about"] = []
    (root / "datasource.yaml").write_text(yaml.safe_dump(doc))
    org = L.load_datasource(root)
    assert len(org.cross_subject_area_relationships) == 5


def test_a_table_many_tables_join_is_said_once_as_a_hub(monkeypatch):
    """`user` joined from twelve tables: listed once with its count, not under all twelve (#747)."""
    joins = {f"t{i:02}": ["user"] for i in range(12)}
    joins["t00"] = ["accounts", "user"]
    monkeypatch.setattr(tools, "_cross_area_map", lambda org, scope: joins)
    out = tools._cross_area_fields(None, None)
    assert out["cross_area_relationships"] == {"t00": ["accounts"]}
    assert out["cross_area_hubs"]["joined_from"] == {"user": 12}
    assert "dataset_names" in out["cross_area_hubs"]["note"]


def test_below_the_hub_threshold_the_map_is_unchanged(monkeypatch):
    joins = {f"t{i}": ["user"] for i in range(tools._CROSS_AREA_HUB_MIN - 1)}
    monkeypatch.setattr(tools, "_cross_area_map", lambda org, scope: joins)
    assert tools._cross_area_fields(None, None) == {"cross_area_relationships": joins}
