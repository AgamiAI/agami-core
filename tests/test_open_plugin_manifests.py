"""The plugin is discoverable by hosts and directories that follow the Agent Plugins standard.

Claude Code reads `plugins/agami/.claude-plugin/plugin.json` and `.claude-plugin/marketplace.json`.
Other hosts read the vendor-neutral manifests instead: `plugin.json` at the plugin root (Agent
Plugins 1.0.0, https://agent-plugins.org) and `.plugin/plugin.json` (the earlier Open Plugins layout
that the `plugins` installer and some plugin directories still scan for), found from the repo root
through `marketplace.json`. They describe one plugin, so these hold them to the Claude manifest
rather than letting a copy drift.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
PLUGIN = REPO_ROOT / "plugins" / "agami"
PYPROJECT = REPO_ROOT / "packages" / "agami-core" / "pyproject.toml"

AGENT_PLUGINS_SCHEMA = "https://agent-plugins.org/schemas/1.0.0/plugin.schema.json"
# Agent Plugins 1.0.0 §5.2: the manifest schema is closed to exactly these top-level fields.
AGENT_PLUGINS_FIELDS = {
    "$schema",
    "name",
    "version",
    "description",
    "author",
    "homepage",
    "repository",
    "license",
    "keywords",
    "extensions",
}
# §5.5, as the published schema writes it.
NAME_PATTERN = r"^(?!.*(?:--|\.\.))[a-z0-9](?:[a-z0-9.-]*[a-z0-9])?$"
SHARED_FIELDS = ("name", "version", "description", "author", "homepage", "repository", "license")


def _json(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def _claude_manifest() -> dict:
    return _json(PLUGIN / ".claude-plugin" / "plugin.json")


def _package_version() -> str:
    # A text scan rather than tomllib, which 3.10 does not have.
    match = re.search(r'^\[project\]\n(?:.*\n)*?version = "([^"]+)"', PYPROJECT.read_text(), re.M)
    assert match, "pyproject.toml has no [project] version"
    return match.group(1)


@pytest.mark.parametrize("manifest", ["plugin.json", ".plugin/plugin.json"])
def test_every_portable_manifest_matches_the_claude_manifest(manifest):
    portable = _json(PLUGIN / manifest)
    claude = _claude_manifest()
    assert {f: portable.get(f) for f in SHARED_FIELDS} == {f: claude.get(f) for f in SHARED_FIELDS}


@pytest.mark.parametrize("manifest", ["plugin.json", ".plugin/plugin.json"])
def test_every_portable_manifest_is_at_the_package_version(manifest):
    # ci.yml's "release versions agree" step fails a release that skipped one of these.
    assert _json(PLUGIN / manifest)["version"] == _package_version()


def test_the_agent_plugins_manifest_fits_the_closed_1_0_0_schema():
    manifest = _json(PLUGIN / "plugin.json")
    assert manifest["$schema"] == AGENT_PLUGINS_SCHEMA
    # Any field outside the closed set is reported and ignored by a host, so it would silently
    # stop meaning anything; author is closed too, and a stray key there rejects the plugin.
    assert set(manifest) <= AGENT_PLUGINS_FIELDS, set(manifest) - AGENT_PLUGINS_FIELDS
    assert set(manifest["author"]) <= {"name", "email", "url"}
    assert re.fullmatch(NAME_PATTERN, manifest["name"]) and len(manifest["name"]) <= 64
    for field in ("version", "description", "homepage", "repository", "license"):
        assert isinstance(manifest[field], str)


def test_no_portable_mcp_config_ships_with_the_plugin():
    # The plugin works through Claude's Bash/Read/Write tools and starts no MCP server; the local
    # server is opt-in (/agami-serve) and needs a database driver and a connected profile. A
    # plugin-root `.mcp.json` would make Claude Code start it for every install, and `mcp.json`
    # would do the same in Agent Plugins hosts, before /agami-connect has made anything to serve.
    assert not (PLUGIN / ".mcp.json").exists()
    assert not (PLUGIN / "mcp.json").exists()


def test_every_skill_is_named_for_its_directory():
    # Agent Plugins hosts skip a skill that does not conform to the Agent Skills spec, which
    # requires the frontmatter name to equal the directory name.
    skills = sorted(p for p in (PLUGIN / "skills").iterdir() if (p / "SKILL.md").is_file())
    assert skills
    for skill in skills:
        front = (skill / "SKILL.md").read_text(encoding="utf-8").split("---")[1]
        assert re.search(rf"^name: {re.escape(skill.name)}\s*$", front, re.M), skill.name


def _resolved_sources(marketplace: dict) -> list[Path]:
    # How an Open Plugins reader resolves a source: under metadata.pluginRoot when set, whatever
    # the source's own prefix. Claude Code ignores pluginRoot for a `./` source, so a pluginRoot
    # beside `./plugins/agami` reads fine there and points every other reader at plugins/plugins.
    root = marketplace.get("metadata", {}).get("pluginRoot", ".")
    return [REPO_ROOT / root / entry["source"] for entry in marketplace["plugins"]]


@pytest.mark.parametrize("index", ["marketplace.json", ".claude-plugin/marketplace.json"])
def test_every_marketplace_source_resolves_to_the_plugin(index):
    marketplace = _json(REPO_ROOT / index)
    for entry in marketplace["plugins"]:
        assert entry["source"].startswith("./")
    assert [p.resolve() for p in _resolved_sources(marketplace)] == [PLUGIN.resolve()]


def test_the_root_marketplace_lists_what_the_claude_marketplace_lists():
    root = _json(REPO_ROOT / "marketplace.json")
    claude = _json(REPO_ROOT / ".claude-plugin" / "marketplace.json")
    assert (root["name"], root["owner"]) == (claude["name"], claude["owner"])
    assert root["metadata"]["description"] == claude["metadata"]["description"]
    keep = ("name", "source", "description", "keywords")
    assert [{k: e[k] for k in keep} for e in root["plugins"]] == [
        {k: e[k] for k in keep} for e in claude["plugins"]
    ]
    assert [e["name"] for e in root["plugins"]] == [_claude_manifest()["name"]]


def test_the_root_marketplace_carries_no_version():
    # A reader falls back to the plugin manifest's version, so there is nothing here for a release
    # PR to bump, or to forget.
    root = _json(REPO_ROOT / "marketplace.json")
    assert "version" not in root.get("metadata", {})
    assert all("version" not in entry for entry in root["plugins"])


# --- directory listings ------------------------------------------------------------------------
# Claude's plugin directory shows the plugin folder's README as the listing's description and takes
# its icon from `.claude-plugin/icon.png`; the display name and the listing links are entered in the
# developer portal's own form, not in the manifest (see the closed key set below).

GITHUB_BLOB = "https://github.com/AgamiAI/agami-core/blob/main/"
# The Claude manifest's top-level keys, closed. Claude Code 2.1.75 and earlier (back to at least
# 2.0.76) reject a manifest with any key they don't know, `displayName` and `icon` included, and then
# load no plugin at all: everyone on those versions who updated would lose every skill with no
# error. Newer clients strip unknown keys, so only an old client shows the break. A key is added
# here only once the oldest client we support accepts it.
CLAUDE_MANIFEST_FIELDS = {
    "name",
    "version",
    "description",
    "author",
    "homepage",
    "repository",
    "license",
    "keywords",
}


def _png_size(path: Path) -> tuple[int, int]:
    # The IHDR chunk is always first: width and height are the two big-endian ints after its tag.
    head = path.read_bytes()[:24]
    assert head[:8] == b"\x89PNG\r\n\x1a\n" and head[12:16] == b"IHDR", f"{path} is not a PNG"
    return int.from_bytes(head[16:20], "big"), int.from_bytes(head[20:24], "big")


def test_the_claude_manifest_carries_only_keys_every_supported_client_accepts():
    manifest = _claude_manifest()
    assert set(manifest) <= CLAUDE_MANIFEST_FIELDS, set(manifest) - CLAUDE_MANIFEST_FIELDS
    assert set(manifest["author"]) <= {"name", "email", "url"}


def test_the_icon_is_a_square_png_the_directory_accepts():
    # `claude plugin validate` asks for a square PNG of 512 to 2048 px under 2 MB at
    # .claude-plugin/icon.png; SVG and WebP are refused.
    icon = PLUGIN / ".claude-plugin" / "icon.png"
    assert icon.stat().st_size < 2 * 1024 * 1024
    width, height = _png_size(icon)
    assert width == height and 512 <= width <= 2048, (width, height)


def test_every_manifest_and_marketplace_entry_carries_the_same_keywords():
    claude = _claude_manifest()["keywords"]
    assert claude and all(k == k.lower() for k in claude)
    assert _json(PLUGIN / "plugin.json")["keywords"] == claude
    for index in ("marketplace.json", ".claude-plugin/marketplace.json"):
        (entry,) = _json(REPO_ROOT / index)["plugins"]
        assert entry["keywords"] == claude, index


def test_the_plugin_folder_has_a_readme_a_listing_can_show():
    # Claude's pre-submission checklist blocks a plugin folder whose README has fewer than 40 words
    # outside code blocks. The plugin folder is all an installer gets, so its links are absolute.
    text = (PLUGIN / "README.md").read_text(encoding="utf-8")
    prose = re.sub(r"```.*?```", "", text, flags=re.S)
    assert len(prose.split()) >= 40
    assert GITHUB_BLOB + "docs/privacy.md" in text
    assert "https://github.com/AgamiAI/agami-core/issues" in text
    assert "governance layer" in text and "trust layer" not in text
    assert not re.search(r"\]\((?!https://)", text), "relative link in the plugin README"


def test_the_plugin_has_no_top_level_bin_directory():
    # claude.ai and Cowork refuse to install a plugin with a top-level bin/.
    assert not (PLUGIN / "bin").exists()
