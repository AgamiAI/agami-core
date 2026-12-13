"""The MCP registry manifests launch a command the package actually installs.

server.json and smithery.yaml start the stdio server as `agami-core` (via uvx). If the console
script, the module function it points at, the registry name or the manifest versions drift apart,
every registry listing breaks at install time, after the listing is already public.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
PACKAGE = REPO_ROOT / "packages" / "agami-core"
PYPROJECT = PACKAGE / "pyproject.toml"

# The official registry name. It is permanent once published, and it decides how the publisher
# proves ownership: `ai.agami/...` needs a DNS TXT record on agami.ai, `io.github.agamiai/...`
# needs only a GitHub sign-in as an AgamiAI org member. Changing it is this line, plus the two
# places the registry itself reads it from (server.json `name` and the PyPI README's `mcp-name`
# marker), which the tests below hold to it.
REGISTRY_NAME = "ai.agami/agami-core"

# A launch command pins the release the manifest names, with the extra the server needs to load a
# semantic model. `--with`, not `--from`: a registry client appends `<identifier>==<version>` after
# the runtime arguments, and `uvx --from X agami-core==1.2.3` reads that as an executable name.
LAUNCH_FROM = "agami-core[model]=={version}"


def _server_json() -> dict:
    return json.loads((REPO_ROOT / "server.json").read_text())


def _pyproject_field(table: str, key: str) -> str:
    # A text scan rather than tomllib, which 3.10 does not have.
    section = re.search(
        rf"^\[{re.escape(table)}\]\n(.*?)(?=^\[|\Z)", PYPROJECT.read_text(), re.M | re.S
    )
    assert section, f"pyproject.toml has no [{table}] table"
    value = re.search(rf'^{re.escape(key)} = "([^"]+)"', section.group(1), re.M)
    assert value, f"[{table}] has no {key}"
    return value.group(1)


def _version(text: str) -> tuple[int, int, int]:
    major, minor, patch = (int(part) for part in text.split("."))
    return major, minor, patch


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


def test_server_json_pins_this_release_or_the_next():
    # The command first reaches PyPI in the release after it merges, so between that merge and the
    # release PR the manifest is one patch ahead of pyproject. Any further drift means a release
    # went out without its manifest: bump server.json and smithery.yaml with the version strings.
    manifest = _server_json()
    package = manifest["packages"][0]
    current = _version(_pyproject_field("project", "version"))
    pinned = _version(manifest["version"])
    assert pinned in (current, (current[0], current[1], current[2] + 1)), (
        f"server.json pins {manifest['version']} but pyproject is at {'.'.join(map(str, current))}"
    )
    assert package["identifier"] == _pyproject_field("project", "name")
    assert package["version"] == manifest["version"]
    with_arg = [a["value"] for a in package["runtimeArguments"] if a["name"] == "--with"]
    assert with_arg == [LAUNCH_FROM.format(version=manifest["version"])]
    assert not [a for a in package["runtimeArguments"] if a["name"] == "--from"]
    # The registry caps the description at 100 characters and rejects the publish otherwise.
    assert len(manifest["description"]) <= 100


def test_smithery_launches_the_same_pinned_command():
    version = _server_json()["version"]
    text = (REPO_ROOT / "smithery.yaml").read_text()
    assert "command: 'uvx'" in text
    assert (
        f"args: ['--with', '{LAUNCH_FROM.format(version=version)}', 'agami-core=={version}']"
        in text
    )


def test_glama_lists_maintainers():
    glama = json.loads((REPO_ROOT / "glama.json").read_text())
    assert glama["$schema"] == "https://glama.ai/mcp/schemas/server.json"
    assert glama["maintainers"] and all(isinstance(m, str) and m for m in glama["maintainers"])
