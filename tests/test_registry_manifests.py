"""The MCP registry manifests launch a command the package actually installs, with a driver.

server.json (the official MCP registry) starts the stdio server as `agami-core` through uvx, and
mcpb/manifest.json (the MCPB bundle Smithery and Claude Desktop install) starts it through
`uv run`. If the console script, the registry name, the versions or the driver extras drift apart,
every listing breaks at install time, after the listing is already public.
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


def _server_json() -> dict:
    return json.loads((REPO_ROOT / "server.json").read_text())


def _manifest() -> dict:
    return json.loads(MANIFEST.read_text())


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


# The hosted Agami Public Data server: a second listing in the same `ai.agami/` namespace, published by
# hand from release-mcp-registry.yml. It is remote-only, so it names no package and keeps its own version.
PUBLIC_DATA = REPO_ROOT / "registry" / "public-data.server.json"
PUBLIC_DATA_URL = "https://public.agami.ai/mcp"
# The top-level keys the 2025-12-11 server.json schema defines (it allows no others to mean anything).
SERVER_JSON_KEYS = set(
    "$schema _meta name title description version websiteUrl repository icons packages remotes".split()
)


def _public_data() -> dict:
    return json.loads(PUBLIC_DATA.read_text())


def test_public_data_manifest_is_a_remote_only_listing():
    server = _public_data()
    assert set(server) <= SERVER_JSON_KEYS, set(server) - SERVER_JSON_KEYS
    assert server["$schema"] == _server_json()["$schema"]
    assert server["name"] == "ai.agami/public-data"
    assert server["name"].split("/")[0] == REGISTRY_NAME.split("/")[0], "same DNS-proven namespace"
    assert server["title"] == "Agami Public Data"
    assert 1 <= len(server["description"]) <= 100
    assert re.fullmatch(r"\d+\.\d+\.\d+", server["version"]), server["version"]
    assert server["websiteUrl"] == "https://public.agami.ai"
    assert server["remotes"] == [{"type": "streamable-http", "url": PUBLIC_DATA_URL}]
    # No package, so the registry runs no package-ownership check and no release bumps it. No
    # repository either: the hosted server's own code is not this repo, so pointing there would mislead.
    assert "packages" not in server and "repository" not in server


def test_public_data_manifest_names_only_the_public_url():
    urls = re.findall(r"https?://[^\s\"]+", PUBLIC_DATA.read_text())
    schema = "https://static.modelcontextprotocol.io/schemas/"
    others = [u for u in urls if not u.startswith(schema) and u != ICON_URL]
    assert others and all(u.split("/")[2] == "public.agami.ai" for u in others), others


@pytest.mark.parametrize("path", ["server.json", "registry/public-data.server.json"])
def test_listing_states_the_bird_result_as_claimed(path):
    # The claim is #2 on BIRD LiveSQLBench's Large set, and nothing stronger.
    description = json.loads((REPO_ROOT / path).read_text())["description"]
    assert "#2 on BIRD LiveSQLBench Large" in description, description
    assert not re.search(r"#1\b|verified| of \d+", description, re.I), description


# The icon both listings show. Directories that mirror the registry (mcptry, Serverdex, PulseMCP)
# draw it beside the name. It is the plugin's own icon, served from main, so the URL holds as long
# as the file stays where it is; the tests below fail if it moves.
ICON_PATH = "plugins/agami/.claude-plugin/icon.png"
ICON_URL = f"https://raw.githubusercontent.com/AgamiAI/agami-core/main/{ICON_PATH}"
ICONS = [{"src": ICON_URL, "mimeType": "image/png", "sizes": ["1024x1024"]}]
MANIFESTS = ["server.json", "registry/public-data.server.json"]

# The Icon definition from the registry's 2025-12-11 server.json schema, as of registry v1.8.20
# (internal/validators/schemas/2025-12-11.json), descriptions dropped. A copy rather than a fetch:
# the tests make no network calls.
ICON_SCHEMA = {
    "type": "object",
    "required": ["src"],
    "properties": {
        "src": {"type": "string", "format": "uri", "maxLength": 255},
        "mimeType": {
            "type": "string",
            "enum": ["image/png", "image/jpeg", "image/jpg", "image/svg+xml", "image/webp"],
        },
        "sizes": {"type": "array", "items": {"type": "string", "pattern": r"^(\d+x\d+|any)$"}},
        "theme": {"type": "string", "enum": ["light", "dark"]},
    },
}


@pytest.mark.parametrize("path", MANIFESTS)
def test_listing_carries_the_agami_icon(path):
    assert json.loads((REPO_ROOT / path).read_text())["icons"] == ICONS


@pytest.mark.parametrize("path", MANIFESTS)
def test_listing_icons_pass_the_registry_checks(path):
    jsonschema = pytest.importorskip("jsonschema")
    schema = {"type": "array", "items": ICON_SCHEMA}
    icons = json.loads((REPO_ROOT / path).read_text())["icons"]
    jsonschema.validate(icons, schema, format_checker=jsonschema.FormatChecker())
    for icon in icons:
        # The registry's own validator also refuses a relative src and any scheme but https.
        assert icon["src"].startswith("https://"), icon["src"]


def test_icon_url_points_at_the_png_in_this_repo():
    icon = REPO_ROOT / ICON_PATH
    data = icon.read_bytes()
    assert data[:8] == b"\x89PNG\r\n\x1a\n", "the listing says image/png"
    width, height = int.from_bytes(data[16:20], "big"), int.from_bytes(data[20:24], "big")
    assert [f"{width}x{height}"] == ICONS[0]["sizes"]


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
