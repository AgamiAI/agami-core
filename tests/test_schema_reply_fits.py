"""A schema reply arrives whole: the size that is measured is the size that is sent (#747).

A client that replaces a long tool result with a preview loses everything in it. So the budget covers
the whole reply, domain context included, and a table reply gives up what its SQL doesn't need before
it gives up arriving. Synthetic, generic names only.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest
import yaml

pytest.importorskip("pydantic")
pytest.importorskip("sqlglot")

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "packages" / "agami-core" / "src"))

import tools  # noqa: E402
from contracts import DatasourceSchemaResult  # noqa: E402

FAR = [f"far_{i}" for i in range(12)]
GROUPS = {
    "small": ["s_0", "s_1"],
    "large": [f"a_rather_long_column_name_{i}" for i in range(30)],
}


def _table(name, columns, **more):
    return {
        "name": name,
        "schema": "public",
        "storage_connection": "c",
        "grain": ["id"],
        "description": f"one row per {name}",
        "columns": [{"name": c, "type": "integer", "description": c} for c in ["id", *columns]],
        **more,
    }


@pytest.fixture
def model(tmp_path, monkeypatch):
    """`hub` joins `near` and a dozen tables nobody asks for, and has a small and a large group."""
    root = tmp_path / "acme"
    area = root / "subject_areas" / "sales"
    (area / "tables").mkdir(parents=True)
    (root / "datasources" / "c").mkdir(parents=True)

    def write(path, doc):
        path.write_text(yaml.safe_dump(doc, sort_keys=False))

    write(root / "datasources" / "c" / "storage.yaml", {"name": "c", "storage_type": "PostgreSQL"})
    hub = _table(
        "hub",
        [c for cols in GROUPS.values() for c in cols],
        column_groups=GROUPS,
        column_group_descriptions={g: f"the {g} columns" for g in GROUPS},
    )
    near = _table(
        "near",
        ["hub_id", *GROUPS["large"]],
        column_groups={"large": GROUPS["large"]},
        column_group_descriptions={"large": "the large columns"},
    )
    tables = [hub, near, *(_table(t, ["hub_id"]) for t in FAR)]
    # One table of another schema, whose name alone would not say which.
    tables[-1]["schema"] = "archive"
    for t in tables:
        write(area / "tables" / f"{t['name']}.yaml", t)
    edges = [
        {
            "from_table": t,
            "from_column": "hub_id",
            "to_table": "hub",
            "to_column": "id",
            "relationship": "many_to_one",
            **({"from_schema": "archive", "to_schema": "public"} if t == FAR[-1] else {}),
        }
        for t in ["near", *FAR]
    ]
    write(area / "relationships.yaml", {"relationships": edges})
    refs = [{"storage_connection": "c", "schema": t["schema"], "table": t["name"]} for t in tables]
    write(area / "subject_area.yaml", {"name": "sales", "description": "Sales", "tables": refs})
    write(
        root / "datasource.yaml",
        {
            "datasource": "acme",
            "version": 1,
            "storage_connections": [{"name": "c", "ref": "datasources/c/storage.yaml"}],
            "subject_areas": ["subject_areas/sales"],
        },
    )
    (root / "datasource.md").write_text("Always exclude drafts. " * 400)
    monkeypatch.setenv("AGAMI_ARTIFACTS_DIR", str(tmp_path))
    return root


def _raw(**args):
    return tools.tool_get_datasource_schema({"datasource": "acme", **args})


def _budget(monkeypatch, size):
    monkeypatch.setattr(tools, "_SCHEMA_CHAR_BUDGET", size)


# What a shortened reply adds to say what it left out. The gap between the budget and the size
# clients cut at has to cover it.
NOTICE = 600


def test_the_budget_leaves_room_under_the_size_clients_cut_at():
    assert tools._SCHEMA_CHAR_BUDGET + NOTICE < 50_000


def test_a_reply_that_fits_is_not_shortened(model):
    reply = json.loads(_raw(dataset_names=["hub", "near"]))
    assert "truncated" not in reply and "next_action" not in reply
    assert {j["table"] for j in reply["joins_to_other_tables"]} == set(FAR)
    assert all("keys" in j for j in reply["joins_to_other_tables"])
    assert reply["tables"]["hub"]["column_groups"]["large"]["columns"] == GROUPS["large"]


def test_joins_nobody_asked_for_go_first_and_keep_their_names(model, monkeypatch):
    whole = _raw(dataset_names=["hub", "near"])
    _budget(monkeypatch, len(whole) - 1)
    sent = _raw(dataset_names=["hub", "near"])
    short, full = json.loads(sent), json.loads(whole)
    assert len(sent) < len(whole)
    (listed,) = short["joins_to_other_tables"]
    assert listed["from"] == "hub"
    assert set(listed["tables"]) == {*FAR[:-1], f"archive.{FAR[-1]}"}
    assert short["truncated"] is True and "`dataset_names`" in short["next_action"]
    # Nothing else moved, and what a wrong answer would come from is all still there.
    for key in ("tables", "relationships", "metrics", "domain_context", "model_version"):
        assert short[key] == full[key]
    DatasourceSchemaResult.model_validate(short)


def test_then_the_largest_unopened_group_gives_up_its_names(model, monkeypatch):
    _budget(monkeypatch, len(_raw(dataset_names=["hub"])) - 1)
    _budget(monkeypatch, len(_raw(dataset_names=["hub"])) - 800)
    sent = _raw(dataset_names=["hub"])
    reply = json.loads(sent)
    groups = reply["tables"]["hub"]["column_groups"]
    assert groups["large"] == {"description": "the large columns", "column_count": 30}
    assert groups["small"]["columns"] == GROUPS["small"], "it stops as soon as the reply fits"
    assert "never guess a name" in reply["next_action"]
    assert len(sent) <= tools._SCHEMA_CHAR_BUDGET + NOTICE


def test_a_group_opened_on_one_table_is_kept_there_and_shortened_elsewhere(model, monkeypatch):
    _budget(monkeypatch, 10)
    reply = json.loads(_raw(dataset_names=["hub", "near"], column_groups=["hub.large"]))
    hub, near = reply["tables"]["hub"], reply["tables"]["near"]
    assert hub["column_groups"]["large"]["columns"] == GROUPS["large"]
    assert set(GROUPS["large"]) <= {c["name"] for c in hub["columns"]}
    assert hub["column_groups"]["small"]["column_count"] == 2
    assert near["column_groups"]["large"]["column_count"] == 30


def test_a_reply_with_nothing_to_shorten_does_not_say_it_was(model, monkeypatch):
    _budget(monkeypatch, 10)
    (model / "subject_areas" / "sales" / "relationships.yaml").unlink()
    reply = json.loads(_raw(dataset_names=[FAR[0]]))
    assert "truncated" not in reply and "next_action" not in reply


def test_an_area_call_names_its_tables_however_short_the_reply(model, monkeypatch):
    """Its advice is to ask for a table by name, so it has to have named them."""
    reply = json.loads(_raw(area="sales", mode="index"))
    assert "tables" not in reply["subject_areas"][0], "asked for at its shortest, it stays so"
    _budget(monkeypatch, len(json.dumps(reply)) + 500)
    short = json.loads(_raw(area="sales", mode="full"))
    assert short["mode"] == "index" and short["truncated"] is True
    (area,) = short["subject_areas"]
    assert {t["name"] for t in area["tables"]} == {"hub", "near", *FAR}
    DatasourceSchemaResult.model_validate(short)
    # Too wide to list even by name: the count still arrives.
    _budget(monkeypatch, 10)
    (area,) = json.loads(_raw(area="sales"))["subject_areas"]
    assert "tables" not in area and area["table_count"] == 14


def test_two_areas_of_one_name_are_both_listed(model, monkeypatch):
    """Two areas can share a name (the model index supports it), and the reply carries both."""
    load = tools.get_cached_org

    def doubled(profile):
        org = load(profile)
        return org.model_copy(update={"subject_areas": org.subject_areas * 2})

    monkeypatch.setattr(tools, "get_cached_org", doubled)
    _budget(monkeypatch, len(_raw(area="sales", mode="index")) + 1000)
    short = json.loads(_raw(area="sales", mode="full"))
    assert short["mode"] == "index" and len(short["subject_areas"]) == 2
    assert all("hub" in {t["name"] for t in a["tables"]} for a in short["subject_areas"])


def test_a_join_already_naming_its_schema_is_not_given_it_twice():
    joins = [{"table": "archive.notes", "schema": "archive", "from": "hub"}]
    reply = {"joins_to_other_tables": joins, "tables": {}}
    tools._shorten_table_reply(reply, lambda _reply: False)
    assert reply["joins_to_other_tables"] == [{"from": "hub", "tables": ["archive.notes"]}]


def test_the_unknown_metric_report_is_measured_and_kept(model, monkeypatch):
    _budget(monkeypatch, len(_raw(dataset_names=["hub"])) + 50)
    asked = [f"no_such_metric_{i}" for i in range(20)]
    reply = json.loads(_raw(dataset_names=["hub"], metric_names=asked))
    assert [m["name"] for m in reply["unknown_metric_names"]] == asked
    assert reply["truncated"] is True, "the report is what pushed it over"


def test_the_domain_context_counts_towards_an_overviews_size(model, monkeypatch):
    whole = _raw()
    assert json.loads(whole)["mode"] == "full"
    context = len(json.dumps(json.loads(whole)["domain_context"]))
    # Fits without the domain context, and not with it: what used to be sent whole and then lost.
    _budget(monkeypatch, len(whole) - context + 50)
    reply = json.loads(_raw())
    assert reply["mode"] != "full" and reply["truncated"] is True
    assert "Always exclude drafts." in reply["domain_context"]
