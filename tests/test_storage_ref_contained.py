"""A path the model names (a storage connection's `ref` or name, a subject area's path) must land
inside the model folder, links resolved, whether or not the read is contained. The loader and the
listing's engine read follow the same pointer, so they must refuse the same refs: a listing that
reported an engine from a file the next load refuses would describe a model nobody can use."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

pytest.importorskip("pydantic")
yaml = pytest.importorskip("yaml")

import tools  # noqa: E402
from semantic_model import curate  # noqa: E402
from semantic_model import loader as L  # noqa: E402

SYMLINKS = pytest.mark.skipif(
    not hasattr(os, "symlink") or os.name == "nt", reason="needs POSIX links"
)


def _model(tmp_path: Path, connection: object, *, areas: list | None = None) -> Path:
    """A model at `<tmp>/acme/model` with one storage connection, and a storage file one level above
    the model folder (`<tmp>/acme/outside.yaml`), where an escaping ref would find it."""
    root = tmp_path / "acme" / "model"
    (root / "subject_areas" / "sales").mkdir(parents=True)
    # Present so `datasources/../..` resolves on the OS too, not only as text.
    (root / "datasources").mkdir()
    (root / "subject_areas" / "sales" / "subject_area.yaml").write_text(
        "name: sales\ndescription: d\n"
    )
    (tmp_path / "acme" / "outside.yaml").write_text("name: warehouse\nstorage_type: Snowflake\n")
    (root / "datasource.yaml").write_text(
        yaml.safe_dump(
            {
                "datasource": "acme",
                "storage_connections": [connection],
                "subject_areas": areas if areas is not None else ["subject_areas/sales"],
            }
        )
    )
    return root


def _link_out(tmp_path: Path) -> dict:
    """A `datasources/warehouse/storage.yaml` inside the model that is a link to the outside file."""
    d = tmp_path / "acme" / "model" / "datasources" / "warehouse"
    d.mkdir()
    (d / "storage.yaml").symlink_to(tmp_path / "acme" / "outside.yaml")
    return {"name": "warehouse", "ref": "datasources/warehouse/storage.yaml"}


def _escapes(tmp_path: Path) -> list[tuple[str, object]]:
    return [
        ("dotdot", {"name": "warehouse", "ref": "../outside.yaml"}),
        ("deep dotdot", {"name": "warehouse", "ref": "datasources/../../outside.yaml"}),
        ("absolute", {"name": "warehouse", "ref": str(tmp_path / "acme" / "outside.yaml")}),
        ("name", {"name": "../.."}),  # the bare-name form: datasources/<name>/storage.yaml
    ]


@pytest.mark.parametrize("case", ["dotdot", "deep dotdot", "absolute", "name"])
@pytest.mark.parametrize("contained", [False, True])
def test_an_escaping_ref_is_refused_by_the_loader(tmp_path, case, contained):
    connection = dict(_escapes(tmp_path))[case]
    root = _model(tmp_path, connection)
    if case == "name":
        # datasources/../../storage.yaml lands at <tmp>/acme/storage.yaml
        (tmp_path / "acme" / "storage.yaml").write_text("name: w\nstorage_type: Snowflake\n")
    with pytest.raises(L.OutsideModel) as e:
        if contained:
            with L.contained(root):
                L.load_datasource(root)
        else:
            L.load_datasource(root)
    if case != "name" and not contained:
        assert str(connection["ref"]) in str(e.value)  # names the ref the model wrote


@pytest.mark.parametrize("case", ["dotdot", "deep dotdot", "absolute", "name"])
def test_the_listing_reports_no_engine_for_an_escaping_ref(tmp_path, case):
    root = _model(tmp_path, dict(_escapes(tmp_path))[case])
    (tmp_path / "acme" / "storage.yaml").write_text("name: w\nstorage_type: Snowflake\n")
    assert tools._local_engine(root) is None


@SYMLINKS
@pytest.mark.parametrize("contained", [False, True])
def test_a_link_out_of_the_model_is_refused_by_both(tmp_path, contained):
    root = _model(tmp_path, {"name": "placeholder", "storage_type": "Snowflake"})
    doc = yaml.safe_load((root / "datasource.yaml").read_text())
    doc["storage_connections"] = [_link_out(tmp_path)]
    (root / "datasource.yaml").write_text(yaml.safe_dump(doc))
    with pytest.raises(L.OutsideModel, match="outside the model folder"):
        if contained:
            with L.contained(root):
                L.load_datasource(root)
        else:
            L.load_datasource(root)
    assert tools._local_engine(root) is None


def test_one_escaping_connection_costs_the_whole_engine_not_just_its_own(tmp_path):
    # The loader refuses the whole model, so the listing must not report the engine the model's
    # other connection declares: no call can load that model.
    root = _model(tmp_path, {"name": "warehouse", "ref": "../outside.yaml"})
    doc = yaml.safe_load((root / "datasource.yaml").read_text())
    doc["storage_connections"].insert(0, {"name": "lake", "storage_type": "BigQuery"})
    (root / "datasource.yaml").write_text(yaml.safe_dump(doc))
    with pytest.raises(L.OutsideModel):
        L.load_datasource(root)
    assert tools._local_engine(root) is None


@pytest.mark.parametrize("form", ["ref", "name", "bare"])
def test_a_ref_inside_the_model_still_loads_and_lists(tmp_path, form):
    root = _model(tmp_path, {"name": "warehouse", "storage_type": "Snowflake"})
    nested = root / "datasources" / "warehouse"
    nested.mkdir()
    (nested / "storage.yaml").write_text("name: warehouse\nstorage_type: Snowflake\n")
    connection = {
        "ref": {"name": "warehouse", "ref": "datasources/warehouse/storage.yaml"},
        # a `..` that comes back inside is still inside
        "name": {"name": "warehouse", "ref": "subject_areas/../datasources/warehouse/storage.yaml"},
        "bare": "warehouse",
    }[form]
    doc = yaml.safe_load((root / "datasource.yaml").read_text())
    doc["storage_connections"] = [connection]
    (root / "datasource.yaml").write_text(yaml.safe_dump(doc))
    for read in (lambda: L.load_datasource(root), lambda: _contained_load(root)):
        org = read()
        assert [c.storage_type for c in org.storage_connections] == ["Snowflake"]
    assert tools._local_engine(root) == "Snowflake"
    if form != "bare":  # curation's dialect read skips the bare-name form, before and after
        assert curate._model_dialect(root) == "snowflake"


def _contained_load(root: Path):
    with L.contained(root):
        return L.load_datasource(root)


@SYMLINKS
def test_a_link_that_stays_inside_the_model_still_loads(tmp_path):
    root = _model(tmp_path, {"name": "warehouse", "ref": "datasources/warehouse/storage.yaml"})
    shared = root / "shared"
    shared.mkdir()
    (shared / "storage.yaml").write_text("name: warehouse\nstorage_type: Snowflake\n")
    (root / "datasources" / "warehouse").mkdir()
    (root / "datasources" / "warehouse" / "storage.yaml").symlink_to(shared / "storage.yaml")
    assert L.load_datasource(root).storage_connections[0].storage_type == "Snowflake"
    assert tools._local_engine(root) == "Snowflake"


@pytest.mark.parametrize("area", ["../elsewhere", "{abs}", {"path": "../elsewhere"}])
def test_a_subject_area_outside_the_model_is_refused(tmp_path, area):
    elsewhere = tmp_path / "acme" / "elsewhere"
    elsewhere.mkdir(parents=True)
    (elsewhere / "subject_area.yaml").write_text("name: elsewhere\ndescription: outside\n")
    if area == "{abs}":
        area = str(elsewhere)
    root = _model(tmp_path, {"name": "warehouse", "storage_type": "Snowflake"}, areas=[area])
    with pytest.raises(L.OutsideModel):
        L.load_datasource(root)


def test_curation_refuses_an_escaping_storage_ref_too(tmp_path):
    root = _model(tmp_path, {"name": "warehouse", "ref": "../outside.yaml"})
    with pytest.raises(L.OutsideModel):
        curate._model_dialect(root)
