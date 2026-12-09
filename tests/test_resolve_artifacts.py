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


# A parser error can quote the line it choked on, and in the credentials file that line can hold a
# secret. Whatever goes wrong reading a file, the JSON names the file and says what kind of failure it
# was, and carries nothing from inside it.
CANARY = "canary-host-value"


def _creds(art: Path, raw: bytes) -> Path:
    (art / "local").mkdir(parents=True, exist_ok=True)
    path = art / "local" / "credentials"
    path.write_bytes(raw)
    return path


@pytest.mark.parametrize(
    "raw",
    [
        # a key before any [section]: MissingSectionHeaderError quotes the line
        f"host = {CANARY}\n[acme]\ntype = sqlite\n".encode(),
        # a duplicate key: DuplicateOptionError names it and its value's line
        f"[acme]\nhost = {CANARY}\nhost = {CANARY}\n".encode(),
        # a line that is neither a key nor a section: ParsingError quotes it
        f"[acme]\n  {CANARY}\n= {CANARY}\n".encode(),
    ],
)
def test_a_malformed_credentials_file_never_echoes_its_contents(isolated, monkeypatch, raw):
    art = isolated / "art"
    _model(art, "acme")
    _creds(art, raw)
    monkeypatch.setenv("AGAMI_ARTIFACTS_DIR", str(art))
    out = RA.resolve()
    assert CANARY not in json.dumps(out)
    [anomaly] = out["anomalies"]
    assert anomaly == {
        "kind": "credentials_unparseable",
        "where": str(art.resolve() / "local" / "credentials"),
        "detail": RA.CREDENTIALS_PARSE_ERROR,
    }
    assert out["data"]["credentials_present"] is False


def test_credentials_that_are_not_utf8_are_a_clean_anomaly(isolated, monkeypatch):
    art = isolated / "art"
    _model(art, "acme")
    _creds(art, b"[acme]\nhost = \xff\xfe" + CANARY.encode() + b"\n")
    monkeypatch.setenv("AGAMI_ARTIFACTS_DIR", str(art))
    out = RA.resolve()
    assert CANARY not in json.dumps(out)
    assert [(a["kind"], a["detail"]) for a in out["anomalies"]] == [
        ("credentials_unparseable", RA.CREDENTIALS_DECODE_ERROR)
    ]
    assert out["data"]["status"] == "ready"


@pytest.mark.skipif(
    os.name == "nt" or (hasattr(os, "geteuid") and os.geteuid() == 0),
    reason="needs POSIX permissions that bind",
)
def test_unreadable_credentials_are_a_clean_anomaly_not_silently_skipped(isolated, monkeypatch):
    art = isolated / "art"
    _model(art, "acme")
    path = _creds(art, f"[acme]\nhost = {CANARY}\n".encode())
    path.chmod(0)
    monkeypatch.setenv("AGAMI_ARTIFACTS_DIR", str(art))
    try:
        out = RA.resolve()
    finally:
        path.chmod(0o600)
    assert CANARY not in json.dumps(out)
    assert [(a["kind"], a["detail"]) for a in out["anomalies"]] == [
        ("credentials_unreadable", RA.CREDENTIALS_READ_ERROR)
    ]
    assert out["data"]["credentials_present"] is False


@pytest.mark.parametrize(
    "raw",
    [
        b"{not json " + CANARY.encode(),
        b'{"active_profile": "\xff' + CANARY.encode() + b'"}',
        b'["' + CANARY.encode() + b'"]',  # valid JSON, but not an object
    ],
)
def test_a_broken_config_never_echoes_its_contents(isolated, monkeypatch, raw):
    art = isolated / "art"
    _model(art, "acme")
    (art / "local").mkdir()
    (art / "local" / ".config").write_bytes(raw)
    monkeypatch.setenv("AGAMI_ARTIFACTS_DIR", str(art))
    out = RA.resolve()
    assert CANARY not in json.dumps(out)
    assert [(a["kind"], a["detail"]) for a in out["anomalies"]] == [
        ("config_unreadable", RA.CONFIG_UNREADABLE)
    ]
    assert out["data"]["status"] == "ready"  # the only model is still found


def test_a_pointer_that_is_not_utf8_is_a_clean_failure(isolated):
    RA.agami_paths.POINTER_PATH.parent.mkdir(parents=True, exist_ok=True)
    RA.agami_paths.POINTER_PATH.write_bytes(b"/tmp/\xff" + CANARY.encode())
    out = RA.resolve()
    assert CANARY not in json.dumps(out)
    assert out["ok"] is False and out["data"] is None
    assert [(a["kind"], a["detail"]) for a in out["anomalies"]] == [
        ("pointer_unreadable", RA.POINTER_UNREADABLE)
    ]


@pytest.mark.parametrize("bad", [7, 1.5, True, ["acme"], {"name": "acme"}, "../acme", "a/b", ".."])
def test_an_active_profile_that_is_not_a_name_is_reported_not_joined(isolated, monkeypatch, bad):
    art = isolated / "art"
    _model(art, "acme")
    (art / "local").mkdir()
    (art / "local" / ".config").write_text(json.dumps({"active_profile": bad}), encoding="utf-8")
    monkeypatch.setenv("AGAMI_ARTIFACTS_DIR", str(art))
    out = RA.resolve()
    assert [(a["kind"], a["detail"]) for a in out["anomalies"]] == [
        ("config_invalid", RA.ACTIVE_PROFILE_INVALID)
    ]
    # ignored as if unset: the only model is still used
    assert (out["data"]["status"], out["data"]["profile_source"]) == ("ready", "only_model")


@pytest.mark.parametrize("bad", ["../acme", "a/b", "..", "."])
def test_a_named_profile_that_is_not_a_name_is_no_model_without_a_path(isolated, monkeypatch, bad):
    art = isolated / "art"
    _model(art, "acme")
    monkeypatch.setenv("AGAMI_ARTIFACTS_DIR", str(art))
    for data in (_data(bad), _env_data(monkeypatch, bad)):
        assert data["status"] == "no_model"
        assert data["profile_dir"] is None
        assert "not a database name" in data["detail"]


def _env_data(monkeypatch, profile: str) -> dict:
    monkeypatch.setenv("AGAMI_PROFILE", profile)
    try:
        return _data()
    finally:
        monkeypatch.delenv("AGAMI_PROFILE")


def test_a_stale_active_profile_offers_the_models_that_exist(isolated, monkeypatch):
    art = isolated / "art"
    _model(art, "acme")
    _model(art, "demo")
    _active(art, "gone")
    monkeypatch.setenv("AGAMI_ARTIFACTS_DIR", str(art))
    data = _data()
    assert data["status"] == "choose_profile"
    assert data["profile"] is None and data["profile_dir"] is None
    assert data["stale_active_profile"] == "gone"
    assert data["models"] == ["acme", "demo"]
    assert "'gone'" in data["detail"] and "acme, demo" in data["detail"]


def test_a_stale_active_profile_with_one_other_model_still_asks(isolated, monkeypatch):
    art = isolated / "art"
    _model(art, "acme")
    _active(art, "gone")
    monkeypatch.setenv("AGAMI_ARTIFACTS_DIR", str(art))
    data = _data()
    assert (data["status"], data["stale_active_profile"], data["models"]) == (
        "choose_profile",
        "gone",
        ["acme"],
    )


def test_a_stale_active_profile_in_an_empty_folder_is_no_model(isolated, monkeypatch):
    art = isolated / "art"
    art.mkdir()
    _active(art, "gone")
    monkeypatch.setenv("AGAMI_ARTIFACTS_DIR", str(art))
    data = _data()
    assert (data["status"], data["stale_active_profile"]) == ("no_model", None)


def test_a_named_target_stays_authoritative_and_agami_profile_still_stops(isolated, monkeypatch):
    art = isolated / "art"
    _model(art, "acme")
    _active(art, "gone")
    monkeypatch.setenv("AGAMI_ARTIFACTS_DIR", str(art))
    # an explicit --profile with no model is that profile's no_model, never a card
    explicit = _data("missing")
    assert (explicit["status"], explicit["profile"], explicit["stale_active_profile"]) == (
        "no_model",
        "missing",
        None,
    )
    # AGAMI_PROFILE naming a missing model wins over the stale active_profile and still stops
    monkeypatch.setenv("AGAMI_PROFILE", "main")
    env = _data()
    assert (env["status"], env["profile_source"], env["stale_active_profile"]) == (
        "no_model",
        "env",
        None,
    )
    assert "AGAMI_PROFILE" in env["detail"]
