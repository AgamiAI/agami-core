"""Tests for plugins/agami/scripts/render_model_explorer.py.

build_manifest now reads the semantic model (subject areas → the explorer's
top-level groups, tables → tables, columns → fields), with include_rejected=True
so excluded entries show (toggleable in the UI). These tests build a small model
on disk and assert the manifest + render output.

(The legacy apply_model_exclusions.py tests were retired — the model explorer now
applies exclude/include via semantic_model.curate; see test_semantic_model_curate.py.)
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

pytest.importorskip("pydantic")
yaml = pytest.importorskip("yaml")

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "plugins" / "agami" / "scripts"))

from render_model_explorer import build_manifest, render  # noqa: E402


@pytest.fixture
def profile_dir(tmp_path):
    """A small model: area 'sales' with two tables; customers excluded, and
    orders.customer_id excluded."""
    root = tmp_path / "test"
    (root / "datasources" / "c").mkdir(parents=True)
    (root / "subject_areas" / "sales" / "tables").mkdir(parents=True)
    (root / "subject_areas" / "sales" / "metrics").mkdir(parents=True)
    (root / "datasource.yaml").write_text(yaml.safe_dump({
        "datasource": "test", "version": 1,
        "storage_connections": [{"name": "c", "ref": "datasources/c/storage.yaml"}],
        "subject_areas": ["subject_areas/sales"],
    }))
    (root / "datasources" / "c" / "storage.yaml").write_text(
        yaml.safe_dump({"name": "c", "storage_type": "PostgreSQL"}))
    (root / "subject_areas" / "sales" / "subject_area.yaml").write_text(yaml.safe_dump({
        "name": "sales",
        "tables": [{"storage_connection": "c", "schema": "public", "table": "orders"},
                   {"storage_connection": "c", "schema": "public", "table": "customers"}],
    }))
    (root / "subject_areas" / "sales" / "tables" / "orders.yaml").write_text(yaml.safe_dump({
        "name": "orders", "schema": "public", "storage_connection": "c", "grain": ["id"],
        "description": "orders",
        "columns": [{"name": "id", "type": "integer", "primary_key": True},
                    {"name": "customer_id", "type": "integer", "review_state": "rejected"},
                    {"name": "total", "type": "decimal"}],
    }))
    (root / "subject_areas" / "sales" / "tables" / "customers.yaml").write_text(yaml.safe_dump({
        "name": "customers", "schema": "public", "storage_connection": "c", "grain": ["id"],
        "description": "customers", "review_state": "rejected",
        "columns": [{"name": "id", "type": "integer", "primary_key": True},
                    {"name": "name", "type": "string"}],
    }))
    (root / "subject_areas" / "sales" / "metrics" / "order_count.yaml").write_text(yaml.safe_dump({
        "name": "order_count", "calculation": "count of orders",
        "bindings": {"PostgreSQL": "COUNT(*)"}, "source_tables": ["orders"]}))
    return root


def test_manifest_captures_areas_tables_fields(profile_dir):
    m = build_manifest(profile_dir, "test")
    assert m["totals"]["schemas"] == 1
    assert m["totals"]["tables"] == 2
    assert m["totals"]["fields"] == 5  # 3 in orders + 2 in customers


def test_manifest_excluded_table_flagged(profile_dir):
    m = build_manifest(profile_dir, "test")
    customers = next(t for t in m["schemas"][0]["tables"] if t["name"] == "customers")
    assert customers["excluded"] is True and customers["review_state"] == "rejected"


def test_manifest_excluded_column_flagged(profile_dir):
    m = build_manifest(profile_dir, "test")
    orders = next(t for t in m["schemas"][0]["tables"] if t["name"] == "orders")
    cid = next(f for f in orders["fields"] if f["name"] == "customer_id")
    assert cid["excluded"] is True and cid["review_state"] == "rejected"
    for f in orders["fields"]:
        if f["name"] != "customer_id":
            assert f["excluded"] is False


def test_manifest_totals_excluded_counts(profile_dir):
    m = build_manifest(profile_dir, "test")
    assert m["totals"]["excluded_tables"] == 1
    assert m["totals"]["excluded_fields"] == 1


def test_manifest_qnames_use_area(profile_dir):
    m = build_manifest(profile_dir, "test")
    orders = next(t for t in m["schemas"][0]["tables"] if t["name"] == "orders")
    assert orders["qname"] == "sales.orders"
    cid = next(f for f in orders["fields"] if f["name"] == "customer_id")
    assert cid["qname"] == "sales.orders.customer_id"


def test_manifest_collects_metrics(profile_dir):
    m = build_manifest(profile_dir, "test")
    assert m["totals"]["metrics"] == 1
    met = m["metrics"][0]
    assert met["name"] == "order_count"
    assert "calculation" in met and "bindings" in met  # full metric fields, not just a name


def test_manifest_surfaces_full_model(profile_dir):
    # the comprehensive explorer needs everything in the manifest, not just tables
    area = profile_dir / "subject_areas" / "sales"
    (area / "entities").mkdir(parents=True, exist_ok=True)
    (area / "entities" / "customer.yaml").write_text(yaml.safe_dump({
        "name": "customer", "plural": "customers",
        "maps_to": [{"table": "customers", "column": "id", "primary": True}],
        "confidence": "inferred", "review_state": "unreviewed"}))
    (profile_dir / "prompt_examples" / "sales").mkdir(parents=True, exist_ok=True)
    (profile_dir / "prompt_examples" / "sales" / "examples.yaml").write_text(yaml.safe_dump([
        {"question": "how many orders", "sql": "SELECT COUNT(*) FROM orders", "source": "seed"}]))
    (profile_dir / "datasource.md").write_text("# About\nA shop. MRR = monthly recurring revenue.")
    (area / "relationships.yaml").write_text(yaml.safe_dump({"relationships": [
        {"from_table": "orders", "from_column": "customer_id", "to_table": "customers",
         "to_column": "id", "relationship": "many_to_one", "review_state": "approved",
         "confidence": "confirmed", "signed_off_by": "agami_introspect",
         "signed_off_role": "system", "signed_off_at": "t"}]}))
    m = build_manifest(profile_dir, "test")
    assert "MRR = monthly recurring revenue" in m["datasource_md"]
    assert any(e["name"] == "customer" and e["maps_to"] == ["customers.id"] for e in m["entities"])
    assert any(x["question"] == "how many orders" for x in m["examples"])
    # the fixture's orders→customers FK relationship is surfaced
    assert any(r["from_table"] == "orders" and r["to_table"] == "customers" for r in m["relationships"])


def test_render_embeds_manifest_and_substitutes(profile_dir):
    import re
    m = build_manifest(profile_dir, "test")
    html = render(title="Model explorer · test", profile="test", manifest=m)
    assert not re.search(r"\{\{[A-Z_]+\}\}", html)  # all placeholders substituted
    assert "orders" in html and "order_count" in html


def test_sensitive_column_surfaced(profile_dir):
    p = profile_dir / "subject_areas" / "sales" / "tables" / "orders.yaml"
    doc = yaml.safe_load(p.read_text())
    doc["columns"].append({"name": "ssn", "type": "string", "sensitive": True})
    p.write_text(yaml.safe_dump(doc))
    m = build_manifest(profile_dir, "test")
    orders = next(t for t in m["schemas"][0]["tables"] if t["name"] == "orders")
    ssn = next(f for f in orders["fields"] if f["name"] == "ssn")
    assert ssn["sensitive"] is True


def test_manifest_carries_table_description_source_ai_unknown(tmp_path):
    # an opaque TABLE (agami couldn't describe it) must surface description_source in the manifest
    # so the explorer's "couldn't read" pile can include whole tables, not just columns.
    root = tmp_path / "p"
    (root / "datasources" / "c").mkdir(parents=True)
    (root / "subject_areas" / "s" / "tables").mkdir(parents=True)
    (root / "datasource.yaml").write_text(yaml.safe_dump({
        "datasource": "p", "version": 1,
        "storage_connections": [{"name": "c", "ref": "datasources/c/storage.yaml"}],
        "subject_areas": ["subject_areas/s"]}))
    (root / "datasources" / "c" / "storage.yaml").write_text(
        yaml.safe_dump({"name": "c", "storage_type": "PostgreSQL"}))
    (root / "subject_areas" / "s" / "subject_area.yaml").write_text(yaml.safe_dump({
        "name": "s", "tables": [{"storage_connection": "c", "schema": "public", "table": "xyz"}]}))
    (root / "subject_areas" / "s" / "tables" / "xyz.yaml").write_text(yaml.safe_dump({
        "name": "xyz", "schema": "public", "storage_connection": "c", "grain": ["id"],
        "description": "", "description_source": "ai_unknown",
        "columns": [{"name": "id", "type": "integer", "primary_key": True}]}))
    m = build_manifest(root, "p")
    t = m["schemas"][0]["tables"][0]
    assert t["description_source"] == "ai_unknown"


def test_tables_offer_a_move_to_area_control_that_queues_a_move_op(profile_dir):
    # #513: the explorer queues the curate `move` op, after the ops naming the table's current area
    html = render(title="t", profile="test", manifest=build_manifest(profile_dir, "test"))
    assert "function moveSelect(table)" in html and "actions.appendChild(moveSelect(table))" in html
    assert "{ op: 'move', kind: 'table', area: table.area, name: table.name, to_area: to }" in html
    assert html.index("Object.entries(edits).forEach(([qname, e])") < html.index(
        "Object.values(moves).forEach(o => opList.push(o))")


def test_subject_areas_are_not_called_schemas(profile_dir, tmp_path, monkeypatch, capsys):
    # #527: the manifest's `schemas` key holds subject areas; "schema" reads as a database schema
    import render_model_explorer as R
    out = tmp_path / "explorer.html"
    monkeypatch.setattr(sys, "argv", ["render_model_explorer.py", "--profile", profile_dir.name,
                                      "--artifacts-dir", str(profile_dir.parent), "--out", str(out)])
    assert R.main() == 0
    counts = capsys.readouterr().out.split("(", 1)[1]   # past the output path, which can say anything
    assert counts.startswith("1 subject area ·") and "schema" not in counts
    assert "plural(t.schemas || 0, 'subject area')" in out.read_text(encoding="utf-8")


# --- found in a live run: the saved sign-off, the metric wording, the review sub-tab ---

from render_model_explorer import saved_signoff  # noqa: E402

TEMPLATE = REPO_ROOT / "plugins" / "agami" / "shared" / "model-explorer-template.html"


def test_saved_signoff_reads_the_identity_the_cards_saved(tmp_path):
    (tmp_path / "local").mkdir()
    (tmp_path / "local" / ".config").write_text(
        '{"active_profile": "demo", "reviewer_email": "you@example.com", "reviewer_role": "Data Lead"}'
    )
    assert saved_signoff(tmp_path) == {"email": "you@example.com", "role": "Data Lead"}


@pytest.mark.parametrize("config", [None, "not json", "[1]", '{"reviewer_email": ""}'])
def test_saved_signoff_is_empty_when_nothing_usable_is_saved(tmp_path, config):
    if config is not None:
        (tmp_path / "local").mkdir()
        (tmp_path / "local" / ".config").write_text(config)
    assert saved_signoff(tmp_path) == {}


def test_the_page_says_an_unsigned_metric_still_answers():
    text = TEMPLATE.read_text()
    assert "refuse to answer" not in text
    assert "before agami will use it" not in text
    assert "is still answered, with a warning on the answer, until you approve it" in text


def test_the_review_tab_opens_where_the_items_are():
    # The badge counts every open item; an empty "Needs your eyes" next to "Review 3" read as a bug.
    text = TEMPLATE.read_text()
    # Unreadable columns and placeholder findings sit under "Needs your eyes" too, counted apart from
    # its items: the tab stays there while any of the three has something.
    assert "!reviewSubTabChosen && reviewSubTab === 'eyes' && !groups.eyes.items.length && !unknown.length && !placeholders.length && groups.looks.items.length" in text
    assert "manifest.signoff && manifest.signoff.email" in text


# --- "Questions with more than one meaning" (the declared ambiguities, read-only) ------------------

AMBIGUITIES = [
    {"name": "Revenue", "when": "Someone asks for revenue without saying whether refunds come off.",
     "behaviour": "answer_and_offer", "metrics": ["order_count"],
     "options": [{"label": "Gross, before refunds", "how": "Use the revenue metric.", "default": True},
                 {"label": "Net, after refunds", "how": "Subtract refunds."}]},
    {"name": "Active customer", "when": "Someone asks how many customers are active.",
     "options": [{"label": "Ordered in the last 90 days", "how": "Orders in 90 days."},
                 {"label": "Holds a subscription", "how": "Active subscriptions."}]},
]


def _declare(profile_dir: Path, ambiguities: list[dict]) -> None:
    ds = yaml.safe_load((profile_dir / "datasource.yaml").read_text())
    ds["ambiguities"] = ambiguities
    (profile_dir / "datasource.yaml").write_text(yaml.safe_dump(ds))


def test_manifest_carries_the_ambiguities_and_the_areas_they_show_on(profile_dir):
    _declare(profile_dir, AMBIGUITIES)
    m = build_manifest(profile_dir, "test")
    assert m["totals"]["ambiguities"] == 2
    assert m["ambiguities"][0] == {
        "name": "Revenue", "when": "Someone asks for revenue without saying whether refunds come off.",
        "behaviour": "answer_and_offer", "metrics": ["order_count"], "tables": [], "columns": [],
        "column_groups": [], "areas": ["sales"],  # tied to one of sales' metrics
        "options": [{"label": "Gross, before refunds", "how": "Use the revenue metric.", "default": True},
                    {"label": "Net, after refunds", "how": "Subtract refunds.", "default": False}]}
    assert m["ambiguities"][1]["behaviour"] == "ask"  # the model's default
    assert m["ambiguities"][1]["areas"] == []  # tied to nothing: the whole datasource, no area page


@pytest.mark.parametrize("tie, shows", [
    ({"applies_to": ["public.orders"]}, True),       # a table the area defines, schema-qualified
    ({"columns": ["orders.total"]}, True),           # a column in a group the area exposes
    ({"column_groups": ["orders.basic"]}, True),     # a group the area exposes
    ({"columns": ["orders.secret"]}, False),         # a column only in a group the area hides
    ({"column_groups": ["orders.private"]}, False),  # a group the area hides
    ({"metrics": ["order_count"]}, True),            # one of the area's metrics
    ({"applies_to": ["elsewhere"]}, False),          # a table the area does not have
])
def test_an_ambiguity_shows_on_an_area_exactly_when_core_serves_it_there(profile_dir, tie, shows):
    # The area page's list and what core hands the agent for that area must agree, so the page's
    # answer is checked against core's own reply, and against the expected one in case both drift.
    sa = profile_dir / "subject_areas" / "sales"
    t = yaml.safe_load((sa / "tables" / "orders.yaml").read_text())
    t["columns"].append({"name": "secret", "type": "string"})
    t["column_groups"] = {"basic": ["id", "total"], "private": ["secret"]}
    (sa / "tables" / "orders.yaml").write_text(yaml.safe_dump(t))
    area = yaml.safe_load((sa / "subject_area.yaml").read_text())
    area["tables"][0]["expose_column_groups"] = ["basic"]
    (sa / "subject_area.yaml").write_text(yaml.safe_dump(area))
    _declare(profile_dir, [{"name": "x", "when": "w", **tie,
                            "options": [{"label": "a", "how": "a"}, {"label": "b", "how": "b"}]}])
    import tools
    from render_model_explorer import ambiguity_areas
    from semantic_model import loader

    org = loader.load_datasource(profile_dir, include_rejected=True)
    scope = tools.Scope(level="area", area="sales", tables=())
    reply: dict = {}
    tools._add_ambiguities(reply, org, scope, tools._scoped_metrics(org, tools._all_metrics(org), scope))
    served = any(s["name"] == "x" for s in reply.get("ambiguity_signposts", []))
    assert served is shows
    assert ambiguity_areas(org).get("x", []) == (["sales"] if shows else [])


def test_manifest_has_no_ambiguities_when_none_are_declared(profile_dir):
    m = build_manifest(profile_dir, "test")
    assert m["ambiguities"] == [] and m["totals"]["ambiguities"] == 0


def test_manifest_names_the_storage_connections_and_nothing_of_their_config(profile_dir):
    m = build_manifest(profile_dir, "test")
    assert m["storage_connections"] == [{"name": "c", "storage_type": "PostgreSQL"}]
    assert m["datasource_name"] == "test"


# The overview drawn in Node with the small DOM the page tests share: each section's title, and the
# ambiguity section's text, read back from the nodes the page built.
OVERVIEW = r"""
function sections() { return document.getElementById('tab-content').walk([]).filter(n => n.tagName === 'SECTION'); }
function titleOf(s) { return s.children[0].children[0]._text; }
function amb() { return sections().find(s => s.attrs['data-section'] === 'ambiguities'); }
function cls(n) { return (n.attrs.class || '').split(' '); }
activeTab = 'datasource'; __SETUP__ renderAll();
const a = amb();
const items = a ? a.walk([]).filter(n => n.tagName === 'LI' && cls(n).includes('amb')) : [];
console.log(JSON.stringify({
  titles: sections().map(titleOf),
  count: a ? a.children[0].children[1].textContent : null,
  text: a ? a.textContent : null,
  html: a ? a.walk([]).map(n => n._html || '').join('') : null,
  items: items.map(li => ({
    options: li.walk([]).filter(n => cls(n).includes('amb-option'))
      .map(o => { const line = o.children[0].children[0];
        return { label: line.children[0].textContent, isDefault: cls(o).includes('is-default'), tag: line.textContent }; }),
    meta: li.walk([]).find(n => cls(n).includes('amb-meta')).textContent,
    ties: li.walk([]).filter(n => cls(n).includes('pp-chip')).map(n => n.textContent),
  })),
  empty: a ? a.walk([]).filter(n => cls(n).includes('pp-empty')).map(n => n.textContent) : null,
}));
"""


def _overview(profile_dir: Path, setup: str = "") -> dict:
    from test_model_explorer_bulk_reject import DOM, NODE

    if NODE is None:
        pytest.skip("node is not installed")
    import subprocess

    html = render(title="t", profile="test", manifest=build_manifest(profile_dir, "test"))
    script = html.rsplit("<script>", 1)[1].split("</script>", 1)[0]
    proc = subprocess.run([NODE, "-"], input=DOM + script + "\n" + OVERVIEW.replace("__SETUP__", setup),
                          capture_output=True, text=True, timeout=60)
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout.strip().splitlines()[-1])


def test_the_overview_uses_the_admin_explorers_sections_in_its_order(profile_dir):
    _declare(profile_dir, AMBIGUITIES)
    out = _overview(profile_dir)
    admin = ["Subject areas", "What your company calls things", "Metrics across every area",
             "Questions with more than one meaning", "Storage connections"]
    assert [t for t in out["titles"] if t in admin] == admin


def test_each_ambiguity_shows_its_options_with_the_default_marked_and_says_what_agami_does(profile_dir):
    _declare(profile_dir, AMBIGUITIES)
    out = _overview(profile_dir)
    assert out["count"] == "2"
    assert "Someone asks for revenue without saying whether refunds come off." in out["text"]
    revenue, active = out["items"]
    assert revenue["options"] == [
        {"label": "Gross, before refunds", "isDefault": True, "tag": "Gross, before refundsDefault"},
        {"label": "Net, after refunds", "isDefault": False, "tag": "Net, after refunds"}]
    assert not any(o["isDefault"] for o in active["options"])  # no default declared, none marked
    assert "Answers with the default and offers the others" in revenue["meta"]
    assert "Asks the person first" in active["meta"]
    assert revenue["ties"] == ["Metricsorder_count"]  # labelled chips for what it is tied to
    assert active["ties"] == ["Any question on this datasource"]
    # on the overview each option's guidance shows under it
    assert "Use the revenue metric." in out["text"] and "Subtract refunds." in out["text"]
    # plain English only: the stored behaviour value never reaches the page
    for internal in ("answer_and_offer", "behaviour"):
        assert internal not in out["text"]


def test_an_area_page_lists_only_its_ambiguities_compactly_after_metrics(profile_dir):
    _declare(profile_dir, AMBIGUITIES)
    out = _overview(profile_dir, "activeTab = 'area'; activeArea = 'sales';")
    assert out["titles"][:3] == ["Tables", "Metrics", "Questions with more than one meaning"]
    assert out["count"] == "1" and len(out["items"]) == 1  # Revenue only; Active customer is datasource-wide
    assert "Subtract refunds." not in out["text"]  # no option guidance on an area page


def test_an_area_pages_header_counts_what_its_lists_show(profile_dir):
    # A rejected entity or join is left out of the lists, so the figures above them leave it out too.
    area = profile_dir / "subject_areas" / "sales"
    (area / "entities").mkdir()
    for name, state in (("customer", "unreviewed"), ("buyer", "rejected")):
        (area / "entities" / f"{name}.yaml").write_text(yaml.safe_dump({
            "name": name, "maps_to": [{"table": "customers", "column": "id", "primary": True}],
            "confidence": "inferred", "review_state": state}))
    (area / "relationships.yaml").write_text(yaml.safe_dump({"relationships": [
        {"from_table": "orders", "from_column": "customer_id", "to_table": "customers", "to_column": "id",
         "relationship": "many_to_one", "review_state": "rejected", "confidence": "inferred"}]}))
    from test_model_explorer_bulk_reject import DOM, NODE

    if NODE is None:
        pytest.skip("node is not installed")
    import subprocess

    html = render(title="t", profile="test", manifest=build_manifest(profile_dir, "test"))
    script = html.rsplit("<script>", 1)[1].split("</script>", 1)[0]
    probe = """activeTab = 'area'; activeArea = 'sales'; renderAll();
const stats = document.getElementById('tab-content').walk([]).filter(n => (n.attrs.class || '') === 'pp-stat');
console.log(JSON.stringify(Object.fromEntries(stats.map(s => [s.children[0].textContent, s.children[1].textContent]))));"""
    proc = subprocess.run([NODE, "-"], input=DOM + script + "\n" + probe,
                          capture_output=True, text=True, timeout=60)
    assert proc.returncode == 0, proc.stderr
    stats = json.loads(proc.stdout.strip().splitlines()[-1])
    assert stats["Entities"] == "1" and stats["Joins"] == "0"


def test_an_area_with_no_ambiguities_leaves_the_section_out(profile_dir):
    _declare(profile_dir, AMBIGUITIES[1:])
    out = _overview(profile_dir, "activeTab = 'area'; activeArea = 'sales';")
    assert "Questions with more than one meaning" not in out["titles"]


def test_no_ambiguities_is_one_quiet_line(profile_dir):
    out = _overview(profile_dir)
    assert "Questions with more than one meaning" in out["titles"]
    assert out["empty"] == ["None declared yet."] and out["items"] == []


def test_ambiguity_text_is_shown_as_text_never_as_markup(profile_dir):
    hostile = '<img src=x onerror="alert(1)"></script><b>bold</b>'
    _declare(profile_dir, [{"name": hostile, "when": hostile, "metrics": [hostile],
                            "options": [{"label": hostile, "how": "x", "default": True},
                                        {"label": "plain", "how": "y"}]}])
    m = build_manifest(profile_dir, "test")
    html = render(title="t", profile="test", manifest=m)
    # the manifest cannot close the script that holds it
    assert html.count("</script>") == TEMPLATE.read_text(encoding="utf-8").count("</script>")
    out = _overview(profile_dir)
    assert out["text"].count(hostile) == 4  # name, when, option and the metric chip, verbatim
    assert out["html"] == ""  # built from text nodes; nothing in the section was set as HTML


# --- review fixes -----------------------------------------------------------------------------------

def test_a_rejected_metric_does_not_put_an_ambiguity_on_an_area_page(profile_dir):
    # The page loads the model with rejected entries so they can be toggled; the server does not, so
    # an ambiguity tied only to a rejected metric never reaches the area's schema reply.
    metric = profile_dir / "subject_areas" / "sales" / "metrics" / "order_count.yaml"
    doc = yaml.safe_load(metric.read_text())
    doc["review_state"] = "rejected"
    metric.write_text(yaml.safe_dump(doc))
    _declare(profile_dir, AMBIGUITIES[:1])
    m = build_manifest(profile_dir, "test")
    assert m["ambiguities"][0]["areas"] == []


@pytest.mark.parametrize("month, confirmed, shown", [
    (7, None, 7),      # a non-January month on file counts as stated, flag or not (core's rule)
    (1, None, None),   # January without the flag is what older builds wrote unasked
    (1, True, 1),      # a confirmed calendar year is stated
    (None, None, None),
])
def test_the_overview_fiscal_year_follows_cores_rule_for_a_stated_month(profile_dir, month, confirmed, shown):
    ds = yaml.safe_load((profile_dir / "datasource.yaml").read_text())
    if month is not None:
        ds["fiscal_year_start_month"] = month
    if confirmed is not None:
        ds["fiscal_year_start_confirmed"] = confirmed
    (profile_dir / "datasource.yaml").write_text(yaml.safe_dump(ds))
    assert build_manifest(profile_dir, "test")["fiscal_year_start_month"] == shown


def test_a_table_defined_by_sql_carries_its_defining_sql_and_a_stored_one_none(profile_dir):
    tables = profile_dir / "subject_areas" / "sales" / "tables"
    doc = yaml.safe_load((tables / "orders.yaml").read_text())
    doc.update({"source_type": "sql", "sql": "SELECT id, customer_id, total FROM raw.orders"})
    (tables / "orders.yaml").write_text(yaml.safe_dump(doc))
    by_name = {t["name"]: t for t in build_manifest(profile_dir, "test")["schemas"][0]["tables"]}
    assert by_name["orders"]["defining_sql"] == "SELECT id, customer_id, total FROM raw.orders"
    assert by_name["customers"]["defining_sql"] == ""


def _run_page(profile_dir: Path, probe: str) -> object:
    from test_model_explorer_bulk_reject import DOM, NODE

    if NODE is None:
        pytest.skip("node is not installed")
    import subprocess

    html = render(title="t", profile="test", manifest=build_manifest(profile_dir, "test"))
    script = html.rsplit("<script>", 1)[1].split("</script>", 1)[0]
    proc = subprocess.run([NODE, "-"], input=DOM + script + "\n" + probe,
                          capture_output=True, text=True, timeout=60)
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout.strip().splitlines()[-1])


def test_a_table_card_lists_a_join_declared_in_an_area_that_only_references_it(profile_dir):
    # `ops` references sales' orders without defining it and declares a join to it; the orders card is
    # drawn only under sales, so that is where the join must show. A join in an area with its OWN
    # orders table is about that table, not this one.
    probe = r"""
manifest.schemas.push({ name: 'ops', tables: [{ name: 'shipments', fields: [] }] });
manifest.schemas.push({ name: 'other', tables: [{ name: 'orders', fields: [] }, { name: 'refunds', fields: [] }] });
manifest.relationships.push(
  { area: 'ops', from_table: 'shipments', to_table: 'orders', from_column: 'order_id', to_column: 'id', excluded: false },
  { area: 'other', from_table: 'refunds', to_table: 'orders', from_column: 'order_id', to_column: 'id', excluded: false });
const orders = manifest.schemas[0].tables.find(t => t.name === 'orders');
console.log(JSON.stringify(tableJoins(orders).map(r => r.area + ':' + r.from_table)));
"""
    assert _run_page(profile_dir, probe) == ["ops:shipments"]


def test_opening_a_table_from_an_area_page_clears_a_status_filter_that_would_hide_it(profile_dir):
    probe = r"""
activeTab = 'tables'; activeFilter = 'excluded'; renderAll();
openTable('sales', 'orders');
const card = document.getElementById('tab-content').walk([]).find(n => n.getAttribute && n.getAttribute('data-qname') === 'sales.orders');
console.log(JSON.stringify({ tab: activeTab, filter: activeFilter, q: searchQ,
  hidden: card ? card.classList.contains('hidden') : null }));
"""
    assert _run_page(profile_dir, probe) == {"tab": "tables", "filter": "all", "q": "sales.orders", "hidden": False}


# --- what a demo rehearsal on a 31-table model found: the sidebar, the review grouping, the labels ---


@pytest.fixture
def book(tmp_path):
    """Area `order_book` (an underscore name): orders + customers, one proposed metric and one proposed
    join waiting for review, no entities."""
    root = tmp_path / "demo"
    area = root / "subject_areas" / "order_book"
    (root / "datasources" / "c").mkdir(parents=True)
    (area / "tables").mkdir(parents=True)
    (area / "metrics").mkdir(parents=True)
    (root / "datasource.yaml").write_text(yaml.safe_dump({
        "datasource": "demo", "version": 1,
        "storage_connections": [{"name": "c", "ref": "datasources/c/storage.yaml"}],
        "subject_areas": ["subject_areas/order_book"]}))
    (root / "datasources" / "c" / "storage.yaml").write_text(
        yaml.safe_dump({"name": "c", "storage_type": "PostgreSQL"}))
    (area / "subject_area.yaml").write_text(yaml.safe_dump({
        "name": "order_book",
        "tables": [{"storage_connection": "c", "schema": "public", "table": "orders"},
                   {"storage_connection": "c", "schema": "public", "table": "customers"}]}))
    (area / "tables" / "orders.yaml").write_text(yaml.safe_dump({
        "name": "orders", "schema": "public", "storage_connection": "c", "grain": ["id"], "description": "orders",
        "columns": [{"name": "id", "type": "integer", "primary_key": True},
                    {"name": "customer_id", "type": "integer"}]}))
    (area / "tables" / "customers.yaml").write_text(yaml.safe_dump({
        "name": "customers", "schema": "public", "storage_connection": "c", "grain": ["id"],
        "description": "customers", "columns": [{"name": "id", "type": "integer", "primary_key": True}]}))
    (area / "metrics" / "order_count.yaml").write_text(yaml.safe_dump({
        "name": "order_count", "calculation": "count of orders", "bindings": {"PostgreSQL": "COUNT(*)"},
        "source_tables": ["orders"], "primary_table": "orders", "confidence": "proposed",
        "review_state": "unreviewed"}))
    (area / "relationships.yaml").write_text(yaml.safe_dump({"relationships": [
        {"from_table": "orders", "from_column": "customer_id", "to_table": "customers", "to_column": "id",
         "relationship": "many_to_one", "confidence": "proposed", "review_state": "unreviewed"}]}))
    return root


SIDEBAR = r"""
function navButtons() { return document.getElementById('tab-bar').walk([]).filter(n => n.tagName === 'BUTTON'); }
function cls(n) { return (n.attrs.class || '').split(' '); }
function current() {
  return navButtons().filter(b => cls(b).includes('active') || b.attrs['aria-current'] === 'page')
    .map(b => ({ text: b.textContent, active: cls(b).includes('active'), aria: b.attrs['aria-current'] || null }));
}
function entry(prefix) { return navButtons().find(b => b.textContent.startsWith(prefix)); }
"""


def _book_page(root: Path, probe: str, read_only: bool = False) -> object:
    from test_model_explorer_bulk_reject import DOM, NODE

    if NODE is None:
        pytest.skip("node is not installed")
    import subprocess

    dom = DOM + ("document.body = { classList: { contains: c => c === 'agami-read-only' } };\n" if read_only else "")
    html = render(title="t", profile="demo", manifest=build_manifest(root, "demo"))
    script = html.rsplit("<script>", 1)[1].split("</script>", 1)[0]
    proc = subprocess.run([NODE, "-"], input=dom + script + "\n" + SIDEBAR + probe,
                          capture_output=True, text=True, timeout=60)
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout.strip().splitlines()[-1])


def test_exactly_one_sidebar_entry_is_current_wherever_you_are(book):
    _declare(book, AMBIGUITIES[1:])
    out = _book_page(book, r"""
const seen = {};
for (const [name, go] of [['overview', () => navTo('datasource')], ['review', () => navTo('review')],
    ['tables', () => navTo('tables')], ['area', () => navTo('area', 'order_book')],
    ['ambiguities', () => openAmbiguities()], ['queued', () => navTo('queued')]]) { go(); renderAll(); seen[name] = current(); }
console.log(JSON.stringify(seen));
""")
    for name, cur in out.items():
        assert len(cur) == 1, (name, cur)
        assert cur[0]["active"] and cur[0]["aria"] == "page", (name, cur)
    assert out["overview"][0]["text"] == "Overview"
    assert out["ambiguities"][0]["text"].startswith("Ambiguous questions")  # not Overview as well
    assert out["area"][0]["text"].startswith("order book")


def test_hovering_a_sidebar_entry_never_paints_the_current_entrys_fill():
    css = TEMPLATE.read_text(encoding="utf-8")
    hover = css.split(".sidebar .tab-bar button:hover {", 1)[1].split("}", 1)[0]
    assert "background: transparent" in hover and "--nav-active" not in hover


def test_review_puts_each_kind_under_its_own_header(book):
    out = _book_page(book, r"""
activeTab = 'review'; reviewSubTab = 'eyes'; reviewSubTabChosen = true; renderAll();
const grid = document.getElementById('tab-content').walk([]).find(n => n.tagName === 'TABLE');
const order = grid.walk([]).filter(n => n.tagName === 'TR' && (cls(n).includes('group-row') || cls(n).includes('row')))
  .map(tr => cls(tr).includes('group-row') ? 'head:' + tr.textContent.split(/\d/)[0].trim() : 'row:' + tr.attrs['data-kind']);
console.log(JSON.stringify(order));
""")
    assert out == ["head:Metrics", "row:metric", "head:Joins", "row:relationship"]


def test_a_subject_area_reads_as_words_and_keeps_its_name_where_it_is_stored(book):
    out = _book_page(book, r"""
renderAll();
const nav = entry('order book');
const metricsArea = (() => { activeTab = 'metrics'; renderAll();
  return document.getElementById('tab-content').walk([]).find(n => cls(n).includes('cell-area')); })();
console.log(JSON.stringify({ label: areaLabel('sales_and__returns'), nav: nav.children[0].textContent,
  title: nav.attrs.title, cell: metricsArea.textContent, cellTitle: metricsArea.attrs.title }));
""")
    assert out == {"label": "sales and returns", "nav": "order book", "title": "order_book",
                   "cell": "order book", "cellTitle": "order_book"}
    css = TEMPLATE.read_text(encoding="utf-8")
    nav_text = css.split(".sidebar .tab-bar button .nav-text {", 1)[1].split("}", 1)[0]
    assert "text-overflow: ellipsis" in nav_text and "white-space: nowrap" in nav_text  # truncates, titled


def test_the_ambiguities_have_a_sidebar_entry_with_their_count(book):
    _declare(book, AMBIGUITIES)
    out = _book_page(book, r"""
renderAll();
const navLabels = navButtons().map(b => b.textContent);
const e = entry('Ambiguous questions');
console.log(JSON.stringify({ labels: navLabels, count: e.children[1].textContent, title: e.attrs.title, empty: cls(e).includes('nav-empty') }));
""")
    labels = out["labels"]
    # under the Model group, after its other entries and before the subject areas
    assert labels.index("Ambiguous questions2") == labels.index("Cross datasource0") + 1
    assert out == {**out, "count": "2", "title": "Questions with more than one meaning", "empty": False}


def test_an_empty_part_of_the_model_stays_in_the_sidebar_but_reads_quiet(book):
    out = _book_page(book, r"""
renderAll();
const quiet = navButtons().filter(b => cls(b).includes('nav-empty')).map(b => b.textContent);
activeTab = 'entities'; renderAll();
const open = entry('Entities');
console.log(JSON.stringify({ quiet, openIsQuietToo: cls(open).includes('nav-empty'), openActive: cls(open).includes('active') }));
""")
    # no entities, no examples, no cross-datasource joins, no ambiguities; Review, PII and Queued count
    # what waits on a person, so their 0 is never drawn as emptiness
    assert out["quiet"] == ["Entities0", "Examples0", "Cross datasource0", "Ambiguous questions0"]
    assert out["openActive"]  # still reachable, and drawn current when open
    css = TEMPLATE.read_text(encoding="utf-8")
    assert ".sidebar .tab-bar button.nav-empty:not(.active) { color: var(--muted); }" in css


def test_a_read_only_table_has_no_actions_column_to_take_room(book):
    out = _book_page(book, r"""
activeTab = 'metrics'; renderAll();
const grid = document.getElementById('tab-content').walk([]).find(n => n.tagName === 'TABLE');
const heads = grid.walk([]).filter(n => n.tagName === 'TH').map(n => n.textContent);
const cells = grid.walk([]).filter(n => n.tagName === 'TD' && cls(n).includes('col-actions')).length;
console.log(JSON.stringify({ heads, cells }));
""", read_only=True)
    assert "Actions" not in out["heads"] and out["cells"] == 0


def test_sorting_review_orders_rows_within_each_kind_and_keeps_its_bulk_buttons(book):
    # Sorting used to flatten the table, which dropped the kind headers and with them each kind's
    # "✓ Approve N / ✕ Reject N": a sorted Review could no longer decide a kind in one go.
    (book / "subject_areas" / "order_book" / "metrics" / "avg_id.yaml").write_text(yaml.safe_dump({
        "name": "avg_id", "calculation": "average id", "bindings": {"PostgreSQL": "AVG(id)"},
        "source_tables": ["orders"], "primary_table": "orders", "confidence": "proposed",
        "review_state": "unreviewed"}))
    out = _book_page(book, r"""
activeTab = 'review'; reviewSubTab = 'eyes'; reviewSubTabChosen = true; renderAll();
function order() {
  const grid = document.getElementById('tab-content').walk([]).find(n => n.tagName === 'TABLE');
  return grid.walk([]).filter(n => n.tagName === 'TR' && (cls(n).includes('group-row') || cls(n).includes('row')))
    .map(tr => cls(tr).includes('group-row') ? 'head:' + tr.textContent.split(/\d/)[0].trim() : tr.attrs['data-qname']);
}
function bulk() {
  return document.getElementById('tab-content').walk([]).filter(n => n.tagName === 'BUTTON'
    && /bulk-(approve|reject)/.test(n.attrs.class || '')).map(n => n.textContent);
}
cycleSort('review', 'item'); const asc = order(), ascBulk = bulk();
cycleSort('review', 'item'); const desc = order();
const metricHead = document.getElementById('tab-content').walk([]).find(n => n.tagName === 'BUTTON'
  && (n.attrs.class || '').includes('bulk-approve') && n.textContent === '✓ Approve 2');
if (metricHead) metricHead.click();
console.log(JSON.stringify({ asc, desc, ascBulk, approved: Object.keys(ops).sort() }));
""")
    join = "order_book.orders.customer_id->customers.id"
    assert out["asc"] == ["head:Metrics", "order_book.avg_id", "order_book.order_count", "head:Joins", join]
    assert out["desc"] == ["head:Metrics", "order_book.order_count", "order_book.avg_id", "head:Joins", join]
    assert out["ascBulk"] == ["✓ Approve 2", "✕ Reject 2", "✓ Approve 1", "✕ Reject 1"]
    # the Metrics header's button still approves exactly the metrics, never the join
    assert out["approved"] == ["order_book.avg_id", "order_book.order_count"]


def test_a_waiting_rows_confidence_keeps_its_fill_and_sorts_ahead_of_decided_rows(book):
    out = _book_page(book, r"""
activeTab = 'joins'; renderAll();
const grid = document.getElementById('tab-content').walk([]).find(n => n.tagName === 'TABLE');
const chip = grid.walk([]).find(n => (n.attrs.class || '').startsWith('conf-chip'));
const waiting = { confidence: 'confirmed', review_state: 'unreviewed' };
const decided = { confidence: 'proposed', review_state: 'approved' };
console.log(JSON.stringify({ chip: chip.attrs.class, order: confSort(waiting) < confSort(decided) }));
""")
    assert out == {"chip": "conf-chip conf-proposed tip", "order": True}
