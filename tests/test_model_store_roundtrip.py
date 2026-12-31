"""Serve the model from the DB — golden parity with the file loader (Slice C).

Two proofs: (1) writing then loading a Datasource through the DB is lossless for every object
type; (2) a model loaded from YAML files, seeded to the DB, and re-loaded from a *fresh* connection
yields the identical Datasource — and tools._load_org / get_datasource_schema serve from the DB
(files absent) when AGAMI_DB_URL is set.
"""

from __future__ import annotations

import json

import pytest

pytest.importorskip("pydantic")

import model_store  # noqa: E402
import tools  # noqa: E402
from semantic_model import loader as L  # noqa: E402
from semantic_model.models import Datasource  # noqa: E402
from store import Store  # noqa: E402

FULL_ORG = {
    "datasource": "acme",
    "version": 1,
    "description": "Acme Inc.",
    "fiscal_year_start_month": 4,
    "key_terminology": {"MRR": "monthly recurring revenue"},
    "storage_connections": [{"name": "c", "storage_type": "PostgreSQL"}],
    "subject_areas": [
        {
            "name": "sales",
            "description": "Orders + revenue",
            "default_time_window": "last_90_days",
            "tables": [{"storage_connection": "c", "schema": "public", "table": "orders"}],
            "tables_defined": [
                {
                    "name": "orders",
                    "schema": "public",
                    "storage_connection": "c",
                    "grain": ["id"],
                    "description": "one row per order",
                    "columns": [
                        {"name": "id", "type": "integer", "primary_key": True},
                        {"name": "amount", "type": "decimal"},
                    ],
                    "performance_hints": {"estimated_row_count": 2_000_000},
                },
            ],
            "metrics": [
                {"name": "revenue", "calculation": "sum of amount", "other_names": ["sales"]}
            ],
            "entities": [{"name": "customer", "value_pattern": "^C[0-9]+$"}],
            "relationships": [
                {
                    "from_table": "orders",
                    "from_column": "customer_id",
                    "to_table": "customers",
                    "to_column": "id",
                    "relationship": "many_to_one",
                    "confidence": "inferred",
                    "review_state": "unreviewed",
                }
            ],
        }
    ],
}


def test_db_roundtrip_is_lossless_for_every_object_type():
    org = Datasource.model_validate(FULL_ORG)
    s = Store.connect("sqlite://")
    s.run_migrations()
    model_store.write_datasource(s, "main", org)
    rebuilt = model_store.load_datasource(s, "main")
    assert rebuilt is not None
    assert rebuilt.model_dump(mode="json") == org.model_dump(mode="json")
    s.close()


def test_load_missing_datasource_returns_none():
    s = Store.connect("sqlite://")
    s.run_migrations()
    assert model_store.load_datasource(s, "nope") is None
    s.close()


def test_reseed_replaces_rows():
    s = Store.connect("sqlite://")
    s.run_migrations()
    org = Datasource.model_validate(FULL_ORG)
    model_store.write_datasource(s, "main", org)
    model_store.write_datasource(s, "main", org)  # idempotent re-seed, not a duplicate
    assert len(s.query("SELECT name FROM subject_area WHERE datasource='main'")) == 1
    s.close()


def _roundtrip_relationships(relationships):
    """Write a subject area holding `relationships`, read it back, return what survived.

    Through `load_datasource` rather than a row count, deliberately. A count of two also passes if a
    later change folds two joins into one — the same lost edge, wearing the shape of a successful
    load. Reading them back is what says both survived intact.
    """
    doc = json.loads(json.dumps(FULL_ORG))
    doc["subject_areas"][0]["relationships"] = relationships
    org = Datasource.model_validate(doc)
    s = Store.connect("sqlite://")
    s.run_migrations()
    model_store.write_datasource(s, "main", org)
    rebuilt = model_store.load_datasource(s, "main")
    s.close()
    assert rebuilt is not None
    return rebuilt.subject_areas[0].relationships


# Three shapes where one pair of tables is joined twice. Each one collided on
# PRIMARY KEY (org_id, datasource, area, name) under some earlier version of the key, and a
# collision is not a lost edge — the INSERT raises mid-write, nothing commits, and the deployment
# serves NO model. They are listed together because the lesson is that they are the same bug: a key
# assembled from whichever fields looked discriminating misses the shape its author did not picture.


def test_a_table_pair_joined_on_two_column_pairs_survives_the_roundtrip():
    """The simple form — an employee row pointing at another as its manager, and as its mentor.

    Self-referencing tables make this ordinary rather than exotic. It collided when the key was the
    table pair alone.
    """
    kept = _roundtrip_relationships(
        [
            {
                "from_table": "employee",
                "from_column": "manager_id",
                "to_table": "employee",
                "to_column": "id",
                "relationship": "many_to_one",
            },
            {
                "from_table": "employee",
                "from_column": "mentor_id",
                "to_table": "employee",
                "to_column": "id",
                "relationship": "many_to_one",
            },
        ]
    )
    assert {(r.from_column, r.to_column) for r in kept} == {
        ("manager_id", "id"),
        ("mentor_id", "id"),
    }


def test_a_table_pair_joined_by_two_on_expressions_survives_the_roundtrip():
    """The `on:` escape hatch — where BOTH columns are None, so a column-aware key does not separate
    them either. Two function-based joins between one pair of tables are two edges."""
    kept = _roundtrip_relationships(
        [
            {
                "from_table": "orders",
                "to_table": "customers",
                "on": "orders.customer_id = customers.id",
                "relationship": "many_to_one",
            },
            {
                "from_table": "orders",
                "to_table": "customers",
                "on": "CAST(orders.legacy_customer AS INTEGER) = customers.id",
                "relationship": "many_to_one",
            },
        ]
    )
    assert {r.on for r in kept} == {
        "orders.customer_id = customers.id",
        "CAST(orders.legacy_customer AS INTEGER) = customers.id",
    }


def test_same_named_tables_in_two_schemas_survive_the_roundtrip():
    """Schema-qualified endpoints exist so two schemas holding a same-named table are not conflated
    (see `Relationship.from_schema`). A key that drops the schema conflates them again."""
    kept = _roundtrip_relationships(
        [
            {
                "from_table": "orders",
                "from_schema": "sales",
                "from_column": "customer_id",
                "to_table": "customers",
                "to_schema": "sales",
                "to_column": "id",
                "relationship": "many_to_one",
            },
            {
                "from_table": "orders",
                "from_schema": "archive",
                "from_column": "customer_id",
                "to_table": "customers",
                "to_schema": "archive",
                "to_column": "id",
                "relationship": "many_to_one",
            },
        ]
    )
    assert {(r.from_schema, r.to_schema) for r in kept} == {
        ("sales", "sales"),
        ("archive", "archive"),
    }


# --- file → DB parity + tools wiring ---------------------------------------


def _write_file_model(root):
    import yaml

    (root / "datasources" / "c").mkdir(parents=True)
    (root / "datasources" / "c" / "storage.yaml").write_text(
        yaml.safe_dump({"name": "c", "storage_type": "PostgreSQL"})
    )
    a = root / "subject_areas" / "sales"
    (a / "tables").mkdir(parents=True)
    (a / "metrics").mkdir()
    (a / "subject_area.yaml").write_text(
        yaml.safe_dump(
            {
                "name": "sales",
                "description": "Orders",
                "tables": [{"storage_connection": "c", "schema": "public", "table": "orders"}],
            }
        )
    )
    (a / "tables" / "orders.yaml").write_text(
        yaml.safe_dump(
            {
                "name": "orders",
                "schema": "public",
                "storage_connection": "c",
                "grain": ["id"],
                "description": "o",
                "columns": [
                    {"name": "id", "type": "integer", "primary_key": True},
                    {"name": "amount", "type": "decimal"},
                ],
            }
        )
    )
    (a / "metrics" / "revenue.yaml").write_text(
        yaml.safe_dump(
            {
                "name": "revenue",
                # Described, or #406 leaves it out of metric_index and the parity check below
                # compares two empty indexes.
                "description": "Order amounts booked in the period",
                "calculation": "sum of amount",
                "confidence": "proposed",
                "review_state": "unreviewed",
            }
        )
    )
    (root / "datasource.yaml").write_text(
        yaml.safe_dump(
            {
                "datasource": "acme",
                "version": 1,
                "storage_connections": [{"name": "c", "ref": "datasources/c/storage.yaml"}],
                "subject_areas": ["subject_areas/sales"],
            }
        )
    )


def test_file_model_seeds_to_db_and_tools_serve_from_it(tmp_path, monkeypatch):
    art = tmp_path / "art"
    _write_file_model(art / "main")
    file_org = L.load_datasource(art / "main")

    db_url = "sqlite://" + str(tmp_path / "agami.db")
    s = Store.connect(db_url)
    s.run_migrations()
    model_store.write_datasource(s, "main", file_org)
    s.commit()
    s.close()

    # a fresh connection (a "second instance") rebuilds the identical Datasource
    s2 = Store.connect(db_url)
    db_org = model_store.load_datasource(s2, "main")
    s2.close()
    assert db_org.model_dump(mode="json") == file_org.model_dump(mode="json")

    # tools._load_org serves from the DB when AGAMI_DB_URL is set
    monkeypatch.setenv("AGAMI_DB_URL", db_url)
    assert tools._load_org("main").model_dump(mode="json") == file_org.model_dump(mode="json")

    # get_datasource_schema's structured head is identical DB-served vs file-served
    monkeypatch.setenv("AGAMI_ARTIFACTS_DIR", str(art))
    db_head = json.JSONDecoder().raw_decode(
        tools.tool_get_datasource_schema({"datasource": "main"})
    )[0]
    monkeypatch.delenv("AGAMI_DB_URL")
    file_head = json.JSONDecoder().raw_decode(
        tools.tool_get_datasource_schema({"datasource": "main"})
    )[0]
    assert db_head["mode"] == file_head["mode"]
    assert db_head["subject_areas"] == file_head["subject_areas"]
    assert db_head["metric_index"] == file_head["metric_index"] == {
        "revenue": "Order amounts booked in the period"
    }


def test_memory_and_model_version_round_trip():
    s = Store.connect("sqlite://")
    s.run_migrations()
    model_store.write_memory(
        s, "main", datasource_doc="# About\nAcme sells widgets.", user="prefer USD"
    )
    model_store.write_model_version(s, "main", "v-abc123", created_at="2026-06-25T00:00:00Z")
    assert model_store.load_memory(s, "main") == {
        "datasource": "# About\nAcme sells widgets.",
        "user": "prefer USD",
    }
    assert model_store.newest_model_version(s, "main") == "v-abc123"
    s.close()


def test_writing_a_version_replaces_the_datasources_other_rows():
    # #364: putting an older version back is the case that matters — the live row is whatever was
    # written last, never whichever version sorts newest.
    s = Store.connect("sqlite://")
    s.run_migrations()
    model_store.write_model_version(s, "main", "aaaa11112222")
    model_store.write_model_version(s, "main", "bbbb33334444")
    model_store.write_model_version(s, "main", "aaaa11112222")
    model_store.write_model_version(s, "other", "cccc55556666")
    model_store.write_model_version(s, "main", "dddd77778888", org_id="another-org")
    main = s.query("SELECT version, created_at FROM model_version WHERE datasource = 'main' "
                   "AND org_id = 'local'")
    assert [r["version"] for r in main] == ["aaaa11112222"]
    assert main[0]["created_at"]  # dated even though no caller passed a time
    assert model_store.newest_model_version(s, "main") == "aaaa11112222"
    assert model_store.newest_model_version(s, "other") == "cccc55556666"
    assert model_store.newest_model_version(s, "main", org_id="another-org") == "dddd77778888"
    s.close()


def test_an_undated_row_left_by_an_older_writer_never_outranks_a_dated_one():
    # Rows written before #364 are undated and can sit beside a dated one until the next deploy.
    # `DESC` alone orders NULLs differently on SQLite and Postgres; the reader must not depend on it.
    s = Store.connect("sqlite://")
    s.run_migrations()
    s.execute(
        "INSERT INTO model_version (org_id, datasource, version, created_at) VALUES (?, ?, ?, ?)",
        ("local", "main", "ffff00000000", None),
    )
    s.execute(
        "INSERT INTO model_version (org_id, datasource, version, created_at) VALUES (?, ?, ?, ?)",
        ("local", "main", "1111aaaabbbb", "2026-09-16T00:00:00.000000+00:00"),
    )
    s.commit()
    assert model_store.newest_model_version(s, "main") == "1111aaaabbbb"
    s.close()


def test_replacing_the_rows_redates_the_live_version_and_no_other():
    # The date is how a server sees that the rows changed before the new version is written (#784).
    # Dating the older rows with it would let one of them become the live version.
    s = Store.connect("sqlite://")
    s.run_migrations()
    for version, created_at in (("ffff00000000", None), ("1111aaaabbbb", "2026-09-16T00:00:00")):
        s.execute(
            "INSERT INTO model_version (org_id, datasource, version, created_at) "
            "VALUES (?, ?, ?, ?)",
            ("local", "main", version, created_at),
        )
    s.commit()

    model_store.write_datasource(s, "main", Datasource.model_validate(FULL_ORG))

    version, created_at = model_store.live_model_pin(s, "main")
    assert version == "1111aaaabbbb" and created_at > "2026-09-16T00:00:00"
    undated = s.query("SELECT version FROM model_version WHERE created_at IS NULL")
    assert [r["version"] for r in undated] == ["ffff00000000"]
    s.close()


def test_the_redate_follows_a_version_another_deploy_replaced_meanwhile(monkeypatch):
    # Two deploys can overlap. The version read here can be gone by the time its date is moved, and
    # moving nothing would leave servers on the copy they hold while the rows underneath changed.
    s = Store.connect("sqlite://")
    s.run_migrations()
    model_store.write_model_version(s, "main", "v2", "2026-01-01T00:00:00")
    real = model_store.live_model_pin
    answers = [("v1", "2025-01-01T00:00:00")]  # what was live before the other deploy committed
    monkeypatch.setattr(
        model_store,
        "live_model_pin",
        lambda *a, **k: answers.pop() if answers else real(*a, **k),
    )

    model_store.write_datasource(s, "main", Datasource.model_validate(FULL_ORG))

    version, created_at = real(s, "main")
    assert version == "v2" and created_at > "2026-01-01T00:00:00"
    s.close()


def test_rows_never_land_without_their_redate(tmp_path, monkeypatch):
    # One transaction: rows committed under an unmoved date are what a server would not notice.
    url = f"sqlite:///{tmp_path / 'store.db'}"
    s = Store.connect(url)
    s.run_migrations()

    def dies(*args, **kwargs):
        raise RuntimeError("the deploy died here")

    monkeypatch.setattr(model_store, "_redate_live_version", dies)
    with pytest.raises(RuntimeError):
        model_store.write_datasource(s, "main", Datasource.model_validate(FULL_ORG))
    s.close()

    s = Store.connect(url)
    assert model_store.load_datasource(s, "main") is None
    s.close()


def test_tools_serve_memory_and_version_from_db_no_files(tmp_path, monkeypatch):
    # The spec's "no tool reads a file at runtime": domain context + the receipt version pin come
    # from the DB, with NO artifacts dir on disk.
    db_url = "sqlite://" + str(tmp_path / "agami.db")
    s = Store.connect(db_url)
    s.run_migrations()
    model_store.write_memory(
        s, "main", datasource_doc="# Acme\nWidgets co.", user="exclude test users"
    )
    model_store.write_model_version(s, "main", "v-deadbeef")
    s.close()

    monkeypatch.setenv("AGAMI_DB_URL", db_url)
    monkeypatch.setenv("AGAMI_ARTIFACTS_DIR", str(tmp_path / "does-not-exist"))
    assert tools._model_version("main") == "v-deadbeef"
    datasource_md, user_md, _, _, _ = tools._context_sources("main", tools._current_org_id())
    assert "Widgets co." in datasource_md and user_md == "exclude test users"


def _seed_org(tmp_path, monkeypatch, org_dict) -> None:
    db_url = "sqlite://" + str(tmp_path / "agami.db")
    s = Store.connect(db_url)
    s.run_migrations()
    model_store.write_datasource(s, "main", Datasource.model_validate(org_dict))
    s.close()
    monkeypatch.setenv("AGAMI_DB_URL", db_url)
    monkeypatch.setenv("AGAMI_ARTIFACTS_DIR", str(tmp_path / "none"))


def _schema_head(**args) -> dict:
    out = tools.tool_get_datasource_schema({"datasource": "main", **args})
    return json.JSONDecoder().raw_decode(out)[0]


def test_metric_name_collision_keeps_both_metrics(tmp_path, monkeypatch):
    # C2: two subject areas with a metric of the same name — both must survive in metric_index
    # (the never-hide contract), not silently collapse to one.
    _seed_org(
        tmp_path,
        monkeypatch,
        {
            "datasource": "acme",
            "version": 1,
            "subject_areas": [
                {"name": "sales", "metrics": [
                    {"name": "revenue", "calculation": "gross", "description": "Gross sales"}]},
                {"name": "finance", "metrics": [
                    {"name": "revenue", "calculation": "net", "description": "Net of refunds"}]},
            ],
        },
    )
    idx = _schema_head(mode="index")["metric_index"]
    assert sum(1 for k in idx if k == "revenue" or k.startswith("revenue (")) == 2


def test_index_floor_sheds_full_metrics_and_flags_truncated(tmp_path, monkeypatch):
    # C1/C3: when even `index` + the inline matched metrics blow the 60K budget, the full `metrics`
    # list is shed (metric_index still lists every metric) and `truncated` is set — never silent.
    metrics = [
        {"name": f"m{i}", "calculation": "c" * 500, "description": "short"} for i in range(200)
    ]
    _seed_org(
        tmp_path,
        monkeypatch,
        {
            "datasource": "acme",
            "version": 1,
            "subject_areas": [{"name": "a", "metrics": metrics}],
        },
    )
    head = _schema_head(mode="full", query="m")  # "m" substring-matches every m<i> → all "strong"
    assert head["truncated"] is True
    assert head["metrics"] == []  # full detail shed at the floor
    assert len(head["metric_index"]) == 200  # but every metric is still listed by name
    assert len(json.dumps(head)) <= tools._SCHEMA_CHAR_BUDGET  # shedding brought it under budget


# ---------------------------------------------------------------------------
# model_engines — the SERVED half of #405. `test_schema_dialect_rules.py` deletes AGAMI_DB_URL,
# so every assertion there runs the local `_local_engine` branch; a hosted deployment losing its
# engine and dialect rules entirely would not have failed a test.
# ---------------------------------------------------------------------------


def _seeded(*orgs) -> Store:
    s = Store.connect("sqlite://")
    s.run_migrations()
    for name, doc in orgs:
        model_store.write_datasource(s, name, Datasource.model_validate(doc))
    return s


def _with_engines(name, *engines):
    doc = dict(FULL_ORG, datasource=name)
    doc["storage_connections"] = [
        {"name": f"c{i}", "storage_type": e} for i, e in enumerate(engines)
    ]
    return name, doc


def test_model_engines_reports_one_engine_per_datasource_in_one_query():
    s = _seeded(_with_engines("main", "Redshift"), _with_engines("other", "Snowflake"))
    assert model_store.model_engines(s) == {"main": "Redshift", "other": "Snowflake"}
    s.close()


def test_model_engines_omits_a_datasource_whose_connections_disagree():
    """"Which dialect" has no single answer then, and a guess sends a client to write SQL in the
    wrong one. Omission is what makes the listing leave `engine` and `dialect_rules` out."""
    s = _seeded(_with_engines("mixed", "Redshift", "Snowflake"), _with_engines("plain", "MySQL"))
    assert model_store.model_engines(s) == {"plain": "MySQL"}
    s.close()


def test_model_engines_repeats_one_engine_declared_twice():
    """Two connections onto the same engine is one answer, not an ambiguity."""
    s = _seeded(_with_engines("twice", "Redshift", "Redshift"))
    assert model_store.model_engines(s) == {"twice": "Redshift"}
    s.close()


def test_model_engines_is_scoped_to_the_org():
    s = _seeded(_with_engines("main", "Redshift"))
    assert model_store.model_engines(s, org_id="someone-else") == {}
    s.close()


def test_a_served_listing_carries_the_engine_and_its_dialect_rules(tmp_path, monkeypatch):
    """The end of the #405 path on the branch a hosted deployment actually takes."""
    import sql_dialect_rules

    db_url = "sqlite://" + str(tmp_path / "agami.db")
    s = Store.connect(db_url)
    s.run_migrations()
    model_store.write_datasource(
        s, "main", Datasource.model_validate(_with_engines("main", "Redshift")[1]))
    s.commit()
    s.close()

    monkeypatch.setenv("AGAMI_DB_URL", db_url)
    tools.resolved_org_id.cache_clear()
    entry = json.loads(tools.tool_list_datasources({}))["datasources"][0]

    assert entry["engine"] == "Redshift"
    assert entry["dialect_rules"] == sql_dialect_rules.dialect_rules_for("Redshift")


# ---------------------------------------------------------------------------
# `database_type` on the served listing (#420). It came from the connection's DSN, which ignored
# the tenant, read a Redshift warehouse behind a postgresql:// DSN as `postgres`, and had nothing to
# read at all under a per-user warehouse login. It now comes from the engine the model declares.
# ---------------------------------------------------------------------------


def _serve_one(tmp_path, monkeypatch, *engines, dsn=None):
    db_url = "sqlite://" + str(tmp_path / "agami.db")
    s = Store.connect(db_url)
    s.run_migrations()
    model_store.write_datasource(
        s, "main", Datasource.model_validate(_with_engines("main", *engines)[1]))
    s.commit()
    s.close()
    for var in ("DATASOURCE_URL", "DATASOURCE_URL__MAIN"):
        monkeypatch.delenv(var, raising=False)
    if dsn:
        monkeypatch.setenv("DATASOURCE_URL__MAIN", dsn)
    monkeypatch.setenv("AGAMI_DB_URL", db_url)
    tools.resolved_org_id.cache_clear()
    return json.loads(tools.tool_list_datasources({}))["datasources"][0]


def test_served_database_type_is_the_declared_engine_with_no_dsn_set(tmp_path, monkeypatch):
    """The per-tenant and per-user shapes: no unscoped DSN for the listing to find."""
    assert _serve_one(tmp_path, monkeypatch, "Redshift")["database_type"] == "redshift"


def test_a_postgres_scheme_dsn_does_not_relabel_a_redshift_model(tmp_path, monkeypatch):
    """Redshift is usually reached over postgresql://; the field used to report the scheme."""
    entry = _serve_one(tmp_path, monkeypatch, "Redshift", dsn="postgresql://u:p@host:5439/db")
    assert entry["database_type"] == "redshift" and entry["engine"] == "Redshift"


def test_a_model_naming_two_engines_reports_no_database_type(tmp_path, monkeypatch):
    """No single dialect, so no label: guessing one is worse than saying nothing."""
    entry = _serve_one(tmp_path, monkeypatch, "Redshift", "Snowflake")
    assert entry["database_type"] == "" and "engine" not in entry


def test_every_declarable_engine_has_a_database_type_label():
    from typing import get_args

    from semantic_model.models import StorageType

    assert set(get_args(StorageType)) == set(tools._ENGINE_DB_TYPE)
    assert tools._ENGINE_DB_TYPE["PostgreSQL"] == "postgres"
    assert tools._ENGINE_DB_TYPE["SQLServer"] == "sqlserver"
