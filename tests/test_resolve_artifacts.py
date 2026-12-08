"""resolve_artifacts.py — the one step every skill runs before it reads a model or credentials.

The bug it closes (#644): agami-query and agami-reconcile checked `<artifacts_dir>/local/credentials`
before working out where the artifacts folder was, so `AGAMI_ARTIFACTS_DIR` was ignored, and reconcile
then searched the home folder and wrote into another model's folder. These pin the precedence the
skills now take from this script and nothing else.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS = REPO_ROOT / "plugins" / "agami" / "scripts"
sys.path.insert(0, str(SCRIPTS))

import resolve_artifacts as RA  # noqa: E402


@pytest.fixture
def isolated(monkeypatch, tmp_path):
    """No env var, no pointer, a default folder under tmp: each test adds what it needs."""
    for k in ("AGAMI_ARTIFACTS_DIR", "AGAMI_PROFILE"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setattr(
        RA.agami_paths, "POINTER_PATH", tmp_path / "home" / ".config" / "agami" / "path"
    )
    monkeypatch.setattr(
        RA.agami_paths, "DEFAULT_ARTIFACTS_DIR", tmp_path / "home" / "agami-artifacts"
    )
    return tmp_path


def _model(art: Path, profile: str) -> Path:
    (art / profile).mkdir(parents=True, exist_ok=True)
    (art / profile / "datasource.yaml").write_text("name: demo\n", encoding="utf-8")
    return art / profile


def _active(art: Path, profile: str) -> None:
    (art / "local").mkdir(parents=True, exist_ok=True)
    (art / "local" / ".config").write_text(
        json.dumps({"active_profile": profile}), encoding="utf-8"
    )


def _pointer(to: Path) -> None:
    RA.agami_paths.POINTER_PATH.parent.mkdir(parents=True, exist_ok=True)
    RA.agami_paths.POINTER_PATH.write_text(str(to) + "\n", encoding="utf-8")


def _data(profile: str | None = None) -> dict:
    return RA.resolve(profile)["data"]


def test_env_var_wins_over_the_pointer_and_the_default(isolated, monkeypatch):
    env_art, saved, default = (
        isolated / "from_env",
        isolated / "saved",
        RA.agami_paths.DEFAULT_ARTIFACTS_DIR,
    )
    for art, name in ((env_art, "acme"), (saved, "other"), (default, "stray")):
        _model(art, name)
    _pointer(saved)
    monkeypatch.setenv("AGAMI_ARTIFACTS_DIR", str(env_art))
    data = _data()
    assert data["artifacts_dir"] == str(env_art.resolve())
    assert data["artifacts_dir_source"] == "env"
    # only the env folder's model is seen: the pointer's and the default's are other folders
    assert data["models"] == ["acme"]
    assert (data["status"], data["profile"], data["profile_source"]) == (
        "ready",
        "acme",
        "only_model",
    )
    assert data["credentials_path"] == str(env_art.resolve() / "local" / "credentials")


def test_pointer_is_used_when_no_env_var(isolated):
    saved = isolated / "saved"
    _model(saved, "acme")
    _model(RA.agami_paths.DEFAULT_ARTIFACTS_DIR, "stray")
    _pointer(saved)
    data = _data()
    assert data["artifacts_dir"] == str(saved.resolve())
    assert data["artifacts_dir_source"] == "pointer"
    assert data["models"] == ["acme"]


def test_default_folder_when_neither_is_set(isolated):
    default = RA.agami_paths.DEFAULT_ARTIFACTS_DIR
    _model(default, "acme")
    data = _data()
    assert data["artifacts_dir"] == str(default.resolve())
    assert data["artifacts_dir_source"] == "default"
    assert data["status"] == "ready"


def test_an_empty_folder_is_no_model_and_says_which_folder(isolated, monkeypatch):
    art = isolated / "empty"
    art.mkdir()
    # a model elsewhere under the home folder is never picked up
    _model(RA.agami_paths.DEFAULT_ARTIFACTS_DIR, "stray")
    monkeypatch.setenv("AGAMI_ARTIFACTS_DIR", str(art))
    data = _data()
    assert data["status"] == "no_model"
    assert data["profile"] is None and data["profile_dir"] is None
    assert data["models"] == []
    assert str(art.resolve()) in data["detail"]
    assert data["credentials_present"] is False


def test_a_folder_that_does_not_exist_is_no_model_too(isolated, monkeypatch):
    monkeypatch.setenv("AGAMI_ARTIFACTS_DIR", str(isolated / "nowhere"))
    data = _data()
    assert data["status"] == "no_model"
    assert str((isolated / "nowhere").resolve()) in data["detail"]


def test_several_models_and_none_active_asks_which(isolated, monkeypatch):
    art = isolated / "art"
    _model(art, "acme")
    _model(art, "demo")
    monkeypatch.setenv("AGAMI_ARTIFACTS_DIR", str(art))
    data = _data()
    assert data["status"] == "choose_profile"
    assert data["profile"] is None
    assert data["models"] == ["acme", "demo"]
    assert "acme, demo" in data["detail"]
    # the card's pick comes back as --profile
    picked = _data("demo")
    assert (picked["status"], picked["profile"], picked["profile_source"]) == (
        "ready",
        "demo",
        "explicit",
    )
    assert picked["profile_dir"] == str(art.resolve() / "demo")


def test_active_profile_and_agami_profile_choose_among_several(isolated, monkeypatch):
    art = isolated / "art"
    _model(art, "acme")
    _model(art, "demo")
    _active(art, "acme")
    monkeypatch.setenv("AGAMI_ARTIFACTS_DIR", str(art))
    assert (_data()["profile"], _data()["profile_source"]) == ("acme", "active_profile")
    monkeypatch.setenv("AGAMI_PROFILE", "demo")
    assert (_data()["profile"], _data()["profile_source"]) == ("demo", "env")


def test_agami_profile_naming_a_missing_model_says_so(isolated, monkeypatch):
    art = isolated / "art"
    _model(art, "acme")
    monkeypatch.setenv("AGAMI_ARTIFACTS_DIR", str(art))
    monkeypatch.setenv("AGAMI_PROFILE", "main")
    data = _data()
    assert data["status"] == "no_model"
    assert (
        "AGAMI_PROFILE" in data["detail"]
        and "'main'" in data["detail"]
        and "acme" in data["detail"]
    )
    assert str(art.resolve()) in data["detail"]


def test_an_active_profile_without_a_model_is_no_model(isolated, monkeypatch):
    art = isolated / "art"
    _model(art, "acme")
    _active(art, "gone")
    monkeypatch.setenv("AGAMI_ARTIFACTS_DIR", str(art))
    data = _data()
    assert (data["status"], data["profile"]) == ("no_model", "gone")
    assert "'gone'" in data["detail"] and "acme" in data["detail"]


def test_credentials_present_reads_only_the_resolved_folder(isolated, monkeypatch):
    art = isolated / "art"
    _model(art, "acme")
    monkeypatch.setenv("AGAMI_ARTIFACTS_DIR", str(art))
    # a section in the default folder's credentials is another folder's and does not count
    default_local = RA.agami_paths.DEFAULT_ARTIFACTS_DIR / "local"
    default_local.mkdir(parents=True)
    (default_local / "credentials").write_text("[acme]\ntype = sqlite\n", encoding="utf-8")
    assert _data()["credentials_present"] is False
    (art / "local").mkdir(exist_ok=True)
    (art / "local" / "credentials").write_text(
        "[acme]\ntype = sqlite\nhost = canary-host-value\n", encoding="utf-8"
    )
    out = RA.resolve()
    assert out["data"]["credentials_present"] is True
    assert "canary-host-value" not in json.dumps(
        out
    )  # only whether the section is there, never a value


def test_unreadable_files_are_anomalies_not_crashes(isolated, monkeypatch):
    art = isolated / "art"
    _model(art, "acme")
    (art / "local").mkdir()
    (art / "local" / ".config").write_text("{not json", encoding="utf-8")
    (art / "local" / "credentials").write_text("no section header\n", encoding="utf-8")
    monkeypatch.setenv("AGAMI_ARTIFACTS_DIR", str(art))
    out = RA.resolve()
    kinds = {a["kind"] for a in out["anomalies"]}
    assert kinds == {"config_unreadable", "credentials_unparseable"}
    assert out["data"]["status"] == "ready"  # the only model is still found


def test_runs_as_a_script_and_prints_json(isolated, tmp_path):
    art = tmp_path / "art"
    _model(art, "acme")
    env = {**os.environ, "AGAMI_ARTIFACTS_DIR": str(art), "HOME": str(tmp_path / "home")}
    env.pop("AGAMI_PROFILE", None)
    r = subprocess.run(
        [sys.executable, str(SCRIPTS / "resolve_artifacts.py"), "--profile", "acme"],
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    assert r.returncode == 0, r.stderr
    data = json.loads(r.stdout)["data"]
    assert (data["status"], data["profile"], data["artifacts_dir"]) == (
        "ready",
        "acme",
        str(art.resolve()),
    )
