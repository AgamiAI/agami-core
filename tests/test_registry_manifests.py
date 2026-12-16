"""The MCP registry manifests launch a command the package actually installs, with a driver.

server.json (the official MCP registry) starts the stdio server as `agami-core` through uvx,
mcpb/manifest.json (the MCPB bundle Smithery and Claude Desktop install) starts it through
`uv run`, and gemini-extension.json (the Gemini CLI extension gallery) starts it through uvx. If the
console script, the registry name, the versions or the driver extras drift apart, every listing
breaks at install time, after the listing is already public.
"""

from __future__ import annotations

import json
import re
import sys
import zipfile
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
PACKAGE = REPO_ROOT / "packages" / "agami-core"
PYPROJECT = PACKAGE / "pyproject.toml"
MANIFEST = REPO_ROOT / "mcpb" / "manifest.json"
GEMINI_MANIFEST = REPO_ROOT / "gemini-extension.json"

sys.path.insert(0, str(REPO_ROOT / "dev"))
import build_mcpb  # noqa: E402

# The official registry name. It is permanent once published, and it decides how the publisher
# proves ownership: `ai.agami/...` needs a DNS TXT record on agami.ai. Changing it is this line,
# plus the two places the registry itself reads it from (server.json `name` and the PyPI README's
# `mcp-name` marker), which the tests below hold to it.
REGISTRY_NAME = "ai.agami/agami-core"

# The uvx argument: the model extra plus the user's database driver, and NO version. A registry
# client appends `<identifier>==<version>` after the runtime arguments, which pins the release; a
# version here would be one more line a release PR has to change, and ci.yml would then no longer
# read that PR as release-only. `--with`, not `--from`: `uvx --from X agami-core==1.2.3` reads the
# appended spec as an executable name.
LAUNCH_WITH = "agami-core[model,{database}]"

# Gemini CLI expands `${VAR:-default}` in an extension's `args` from the extension's own settings, so
# the database setting picks the driver extra and an empty one falls back to Postgres. A version here
# would make the release PR change a non-version line; uvx resolves the newest release instead.
GEMINI_LAUNCH_WITH = "agami-core[model,${AGAMI_DATABASE:-postgres}]"


def _server_json() -> dict:
    return json.loads((REPO_ROOT / "server.json").read_text())


def _manifest() -> dict:
    return json.loads(MANIFEST.read_text())


def _gemini() -> dict:
    return json.loads(GEMINI_MANIFEST.read_text())


def _pyproject_field(table: str, key: str) -> str:
    # A text scan rather than tomllib, which 3.10 does not have.
    section = re.search(
        rf"^\[{re.escape(table)}\]\n(.*?)(?=^\[|\Z)", PYPROJECT.read_text(), re.M | re.S
    )
    assert section, f"pyproject.toml has no [{table}] table"
    value = re.search(rf'^{re.escape(key)} = "([^"]+)"', section.group(1), re.M)
    assert value, f"[{table}] has no {key}"
    return value.group(1)


def _driver_extras() -> list[str]:
    return build_mcpb.driver_extras(PYPROJECT.read_text())


def test_console_script_points_at_the_stdio_server():
    import mcp_harness

    module, func = _pyproject_field("project.scripts", "agami-core").split(":")
    assert module == "mcp_harness"
    assert callable(getattr(mcp_harness, func))


def test_server_json_carries_the_registry_name():
    assert _server_json()["name"] == REGISTRY_NAME


def test_pypi_readme_claims_the_registry_name():
    # The registry proves PyPI ownership by finding `mcp-name: <name>` in the package README,
    # followed by a boundary (whitespace or the comment close).
    readme = (PACKAGE / "README.md").read_text()
    assert re.search(rf"mcp-name: {re.escape(REGISTRY_NAME)}(\s|-->)", readme)
    assert len(re.findall(r"mcp-name:", readme)) == 1, (
        "one registry name, or ownership is ambiguous"
    )


def test_every_manifest_is_at_the_package_version():
    # Exactly, not "this release or the next": the release PR bumps these with the other version
    # strings, and ci.yml's "release versions agree" step fails a release that skipped one.
    version = _pyproject_field("project", "version")
    server = _server_json()
    assert server["version"] == version
    assert [p["version"] for p in server["packages"]] == [version]
    assert _manifest()["version"] == version
    assert _gemini()["version"] == version


def test_server_json_installs_the_package_with_a_driver_the_user_picks():
    package = _server_json()["packages"][0]
    assert package["identifier"] == _pyproject_field("project", "name")
    assert package["runtimeHint"] == "uvx"
    (arg,) = package["runtimeArguments"]
    assert (arg["type"], arg["name"], arg["value"]) == ("named", "--with", LAUNCH_WITH)
    database = arg["variables"]["database"]
    assert database["choices"] == _driver_extras()
    assert database["default"] in database["choices"]
    assert not re.search(r"\d+\.\d+\.\d+", json.dumps(package["runtimeArguments"])), (
        "a pinned version in an argument makes the release PR change a non-version line"
    )


def test_server_json_description_fits_the_registry_cap():
    # The registry caps the description at 100 characters and rejects the publish otherwise.
    assert len(_server_json()["description"]) <= 100


def test_every_driver_the_executor_names_is_an_extra():
    # A driver_missing message names the extra to launch with, so it has to exist.
    source = (PACKAGE / "src" / "execute_sql.py").read_text()
    named = set(re.findall(r'_driver_missing\("[^"]+", "[^"]+", "([a-z]+)"\)', source))
    assert named, "found no _driver_missing call: this test is reading the wrong file"
    assert named <= set(_driver_extras()), named - set(_driver_extras())


def test_the_bundle_runs_the_entry_point_with_the_chosen_driver():
    manifest = _manifest()
    server = manifest["server"]
    assert server["type"] == "uv"
    assert (REPO_ROOT / "mcpb" / server["entry_point"]).is_file()
    args = server["mcp_config"]["args"]
    assert args[:3] == ["run", "--directory", "${__dirname}"]
    assert args[args.index("--extra") + 1] == "${user_config.database}"
    assert args[-1] == server["entry_point"]
    database = manifest["user_config"]["database"]
    assert database["default"] in _driver_extras()
    # MCPB has no choice list, so the description is the list; it must name every extra.
    listed = re.search(r"One of: ([a-z, ]+)\.", database["description"]).group(1).split(", ")
    assert listed == _driver_extras()


def test_the_bundle_pins_this_release_and_every_driver_extra():
    files = build_mcpb.bundle_files()
    assert sorted(files) == ["icon.png", "manifest.json", "pyproject.toml", "src/server.py"]
    version = _pyproject_field("project", "version")
    pyproject = files["pyproject.toml"].decode()
    assert f'dependencies = ["agami-core[model]=={version}"]' in pyproject
    for extra in _driver_extras():
        assert f'{extra} = ["agami-core[{extra}]=={version}"]' in pyproject


def test_the_bundle_build_is_reproducible(tmp_path):
    first = build_mcpb.write_bundle(build_mcpb.bundle_files(), tmp_path / "a" / "x.mcpb")
    second = build_mcpb.write_bundle(build_mcpb.bundle_files(), tmp_path / "b" / "x.mcpb")
    assert first.read_bytes() == second.read_bytes()
    with zipfile.ZipFile(first) as archive:
        assert archive.namelist() == sorted(archive.namelist())
        assert {info.date_time for info in archive.infolist()} == {(1980, 1, 1, 0, 0, 0)}


def test_the_bundle_build_refuses_a_stale_manifest(tmp_path, monkeypatch):
    stale = tmp_path / "mcpb"
    (stale / "src").mkdir(parents=True)
    (stale / "manifest.json").write_text(json.dumps({**_manifest(), "version": "0.0.1"}))
    (stale / "src" / "server.py").write_text("")
    monkeypatch.setattr(build_mcpb, "MCPB_DIR", stale)
    with pytest.raises(SystemExit, match="bump it with the other version strings"):
        build_mcpb.bundle_files()


def test_the_bundle_cli_writes_the_archive_and_the_stage(tmp_path, capsys):
    assert build_mcpb.main(["--out-dir", str(tmp_path / "out"), "--stage", str(tmp_path / "st")]) == 0
    version = _pyproject_field("project", "version")
    out = tmp_path / "out" / f"agami-core-{version}.mcpb"
    assert capsys.readouterr().out.strip() == str(out)
    assert (tmp_path / "st" / "manifest.json").read_bytes() == MANIFEST.read_bytes()
    with zipfile.ZipFile(out) as archive:
        assert archive.read("src/server.py") == (tmp_path / "st" / "src" / "server.py").read_bytes()


@pytest.mark.parametrize(
    "text,message",
    [
        ("[tool]\nx = 1\n", r"no \[project\] table"),
        ('[project]\nname = "x"\n', "has no version"),
    ],
)
def test_the_bundle_build_names_a_broken_pyproject(text, message):
    with pytest.raises(SystemExit, match=message):
        build_mcpb.package_version(text)


def test_glama_lists_maintainers():
    glama = json.loads((REPO_ROOT / "glama.json").read_text())
    assert glama["$schema"] == "https://glama.ai/mcp/schemas/server.json"
    assert glama["maintainers"] and all(isinstance(m, str) and m for m in glama["maintainers"])



def test_gemini_manifest_has_the_fields_the_gallery_reads():
    gemini = _gemini()
    # Gemini CLI refuses an extension without these, or with any other character in the name.
    assert gemini["name"] == _pyproject_field("project", "name")
    assert re.fullmatch(r"[a-z0-9-]+", gemini["name"])
    assert gemini["description"]
    assert (REPO_ROOT / gemini["contextFileName"]).is_file()


def test_gemini_manifest_launches_the_stdio_server_with_the_chosen_driver():
    (server,) = _gemini()["mcpServers"].values()
    assert server["command"] == "uvx"
    # The last argument is the console script, which test_console_script_points_at_the_stdio_server
    # holds to the server.
    assert server["args"] == ["--with", GEMINI_LAUNCH_WITH, "agami-core"]
    assert _pyproject_field("project.scripts", "agami-core")
    default = re.search(r"\$\{AGAMI_DATABASE:-([a-z]+)\}", server["args"][1]).group(1)
    assert default in _driver_extras()
    assert not re.search(r"\d+\.\d+\.\d+", json.dumps(server)), (
        "a pinned version in an argument makes the release PR change a non-version line"
    )


def test_gemini_settings_name_every_driver():
    settings = {s["envVar"]: s for s in _gemini()["settings"]}
    assert set(settings) == {"AGAMI_DATABASE", "AGAMI_PROFILE"}
    assert all(s["name"] and s["description"] and s["sensitive"] is False for s in settings.values())
    # Gemini CLI has no choice list, so the description is the list; it must name every extra.
    description = settings["AGAMI_DATABASE"]["description"]
    listed = re.search(r"One of: ([a-z, ]+)\.", description).group(1).split(", ")
    assert listed == _driver_extras()
    assert "Leave empty for postgres." in description, "the fallback named here is the one in args"
