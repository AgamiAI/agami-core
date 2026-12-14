"""One question, several datasources: the most careful instruction wins (#475).

Two datasources of one organization can declare the same question and disagree about it. Each schema
reply then carries both readings, and asks if either would. Synthetic, generic names only.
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

import model_store  # noqa: E402
import tools  # noqa: E402
from semantic_model import introspect as I  # noqa: E402
from semantic_model.loader import load_datasource  # noqa: E402
from store import Store  # noqa: E402

from catalog_helpers import col, make_catalog_runner  # noqa: E402

_runner = make_catalog_runner(
    tables=["orders", "customers"],
    columns={
        "orders": [col("id", "integer", nullable=False), col("amount", "numeric")],
        "customers": [col("id", "integer", nullable=False)],
    },
)


def _entry(name="sales", behaviour="ask", options=("Ordered", "Paid"), default="Ordered", **more):
    return {
        "name": name,
        "when": f"a question about {name}",
        "behaviour": behaviour,
        "options": [
            {"label": o, "how": f"SUM of {o}", **({"default": True} if o == default else {})}
            for o in options
        ],
        **more,
    }


@pytest.fixture(params=["local", "served"])
def deploy(request, tmp_path, monkeypatch):
    """Serve the given `{datasource: [entries]}`, from files and from the store alike."""

    def _deploy(models):
        artifacts = tmp_path / "artifacts"
        for name, entries in models.items():
            I.introspect(name, "postgres", runner=_runner, artifacts_dir=artifacts)
            path = artifacts / name / "datasource.yaml"
            doc = yaml.safe_load(path.read_text())
            doc["ambiguities"] = entries
            path.write_text(yaml.safe_dump(doc, sort_keys=False))
        monkeypatch.setenv("AGAMI_ARTIFACTS_DIR", str(artifacts))
        if request.param == "served":
            url = f"sqlite://{tmp_path / 'app.db'}"
            store = Store.connect(url)
            store.run_migrations()
            for name in models:
                model_store.write_datasource(
                    store, name, load_datasource(artifacts / name), org_id=tools.current_org_id()
                )
            store.commit()
            store.close()
            monkeypatch.setenv("AGAMI_DB_URL", url)
        return artifacts

    return _deploy


def _ask(datasource, **args):
    out, _ = json.JSONDecoder().raw_decode(
        tools.tool_get_datasource_schema({"datasource": datasource, **args})
    )
    return out


def _one(reply):
    (entry,) = reply["ambiguities"]
    return entry


def _default(entry):
    return [o["label"] for o in entry["options"] if o.get("default")]


def test_ask_wins_whichever_datasource_is_opened(deploy):
    deploy(
        {
            "crm": [_entry(behaviour="ask")],
            "ledger": [
                _entry(
                    behaviour="answer_and_offer", options=("Invoiced", "Paid"), default="Invoiced"
                )
            ],
        }
    )
    for datasource, other, theirs in (("crm", "ledger", "Invoiced"), ("ledger", "crm", "Ordered")):
        reply = _ask(datasource)
        entry = _one(reply)
        assert entry["behaviour"] == "ask"
        assert entry["also_declared_by"] == [other]
        assert {o["label"] for o in entry["options"]} == {"Ordered", "Invoiced", "Paid"}
        # Only what this datasource can't answer names another one.
        assert {o["label"]: o["datasource"] for o in entry["options"] if "datasource" in o} == {
            theirs: other
        }
        assert _default(entry) == [], "they disagree, so neither is the default"
        assert "several datasources" in reply["ambiguities_note"]


def test_two_that_answer_with_different_defaults_ask(deploy):
    offer = {"behaviour": "answer_and_offer"}
    deploy(
        {"crm": [_entry(default="Ordered", **offer)], "ledger": [_entry(default="Paid", **offer)]}
    )
    assert _one(_ask("crm"))["behaviour"] == "ask"


def test_two_that_agree_keep_answering(deploy):
    """The merge must not turn every shared question into a clarifying question."""
    same = _entry(behaviour="answer_and_offer")
    deploy({"crm": [same], "ledger": [same]})
    entry = _one(_ask("crm"))
    assert entry["behaviour"] == "answer_and_offer" and _default(entry) == ["Ordered"]
    assert len(entry["options"]) == 2 and entry["when"] == same["when"]


def test_names_and_labels_match_whatever_their_spelling(deploy):
    deploy(
        {
            "crm": [_entry("net sales", behaviour="answer_and_offer")],
            "ledger": [_entry("Net_Sales", options=("ordered", "paid"), default="ordered")],
        }
    )
    entry = _one(_ask("crm"))
    assert entry["name"] == "net sales" and entry["behaviour"] == "ask"
    assert [o["label"] for o in entry["options"]] == ["Ordered", "Paid"]


def test_an_ask_only_another_datasource_declares_is_signposted_to_it(deploy):
    deploy({"crm": [_entry()], "ledger": []})
    for reply in (_ask("ledger"), _ask("ledger", dataset_names=["orders"])):
        assert "ambiguities" not in reply
        (post,) = reply["ambiguity_signposts"]
        assert post["name"] == "sales" and post["open"] == {
            "datasource": "crm",
            "ambiguity_names": ["sales"],
        }
    assert _one(_ask(**post["open"]))["behaviour"] == "ask"
    # Asked for here by name, it still leads there rather than reading as a misspelling.
    for reply in (
        _ask("ledger", ambiguity_names=["sales"]),
        _ask("ledger", ambiguity_names=["sales"], dataset_names=["orders"]),
    ):
        assert reply["ambiguity_signposts"] == [post] and "unknown_ambiguity_names" not in reply


def test_another_datasources_answer_and_offer_stays_there(deploy):
    deploy({"crm": [_entry(behaviour="answer_and_offer")], "ledger": []})
    reply = _ask("ledger")
    assert not {"ambiguities", "ambiguity_signposts", "ambiguities_note"} & set(reply)


def test_a_shared_question_is_signposted_even_where_its_table_is_out_of_scope(deploy):
    deploy(
        {
            "crm": [_entry()],
            "ledger": [_entry(behaviour="answer_and_offer", applies_to=["orders"])],
        }
    )
    away = _ask("ledger", dataset_names=["customers"])
    assert "ambiguities" not in away
    (post,) = away["ambiguity_signposts"]
    assert post["open"] == {"datasource": "ledger", "ambiguity_names": ["sales"]}
    assert _one(_ask(**post["open"]))["behaviour"] == "ask"
    assert _one(_ask("ledger", dataset_names=["orders"]))["behaviour"] == "ask"


def test_the_cached_model_is_not_changed(deploy):
    deploy({"crm": [_entry()], "ledger": [_entry(behaviour="answer_and_offer", default="Paid")]})
    assert _ask("ledger")["ambiguities"] == _ask("ledger")["ambiguities"]
    (own,) = tools.get_cached_org("ledger").ambiguities
    assert own.behaviour == "answer_and_offer" and len(own.options) == 2


def test_a_neighbour_is_read_not_loaded(deploy, monkeypatch):
    """Loading a wide neighbour takes tens of seconds, on a reply that needs a few lines of it."""
    deploy({"crm": [_entry(behaviour="answer_and_offer")], "ledger": [_entry()]})
    loaded, load = [], tools._load_org
    monkeypatch.setattr(tools, "_load_org", lambda p: loaded.append(p) or load(p))
    assert _one(_ask("crm"))["behaviour"] == "ask"
    assert set(loaded) <= {"crm"}


def test_an_unreadable_neighbour_never_breaks_a_reply(tmp_path, monkeypatch):
    for name in ("crm", "ledger"):
        I.introspect(name, "postgres", runner=_runner, artifacts_dir=tmp_path)
    (tmp_path / "ledger" / "datasource.yaml").write_text("ambiguities: [unclosed")
    monkeypatch.setenv("AGAMI_ARTIFACTS_DIR", str(tmp_path))
    assert _ask("crm")["datasource"] == "crm"


def test_the_store_skips_a_bad_entry_and_never_crosses_organizations(tmp_path):
    store = Store.connect(f"sqlite://{tmp_path / 'app.db'}")
    store.run_migrations()
    rows = [
        ("acme", "crm", json.dumps({"ambiguities": [_entry(), {"name": "half an entry"}]})),
        ("acme", "broken", "{not json"),
        ("demo", "other", json.dumps({"ambiguities": [_entry("secret")]})),
    ]
    for org_id, datasource, doc in rows:
        store.execute(
            "INSERT INTO datasource_model (org_id, datasource, description, doc) VALUES (?, ?, '', ?)",
            (org_id, datasource, doc),
        )
    found = model_store.declared_ambiguities(store, org_id="acme")
    store.close()
    assert {ds: [a.name for a in entries] for ds, entries in found.items()} == {"crm": ["sales"]}
