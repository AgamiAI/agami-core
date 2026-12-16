"""Guard: the MCP registry workflow publishes server.json only for a version PyPI serves, with a pinned tool.

`.github/workflows/release-mcp-registry.yml` only runs on a GitHub release or a manual dispatch, so no
other test exercises it. A registry listing is permanent once published, and the job holds the DNS
signing key for the whole `ai.agami/` namespace, so this locks the invariants it promises: the
triggers, a pinned and checksum-verified mcp-publisher, a checkout that leaves no token behind, the
key reaching the tool only through env from its secret, and the PyPI gate running before any login.
A dispatch can instead publish the hosted Public Data listing, which has no package and so no PyPI
gate; a release can never pick it, and a hand run of either publishes only from main.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

import yaml

WORKFLOWS = Path(__file__).resolve().parent.parent / ".github" / "workflows"
WORKFLOW = WORKFLOWS / "release-mcp-registry.yml"
SECRET = "secrets.MCP_REGISTRY_PRIVATE_KEY"
PUBLIC_DATA = "registry/public-data.server.json"


def _load():
    wf = yaml.safe_load(WORKFLOW.read_text())
    # YAML 1.1 parses the bare key `on:` as the boolean True, so the trigger block lives under wf[True].
    triggers = wf.get("on", wf.get(True))
    return wf, triggers


def _job() -> dict:
    wf, _ = _load()
    return wf["jobs"]["publish-mcp-registry"]


def _step_index(steps: list[dict], needle: str) -> int:
    hits = [i for i, s in enumerate(steps) if needle in str(s.get("run", ""))]
    assert len(hits) == 1, f"expected exactly one step running {needle!r}, found {len(hits)}"
    return hits[0]


def test_triggers_are_release_and_dispatch():
    _, triggers = _load()
    assert set(triggers) == {"release", "workflow_dispatch"}, triggers
    assert triggers["release"]["types"] == ["published"], triggers


def test_a_dispatch_picks_the_listing_and_defaults_to_agami_core():
    _, triggers = _load()
    manifest = triggers["workflow_dispatch"]["inputs"]["manifest"]
    assert manifest["type"] == "choice", manifest
    assert manifest["options"] == ["agami-core", "public-data"], manifest
    assert manifest["default"] == "agami-core", manifest


def test_only_a_dispatch_can_publish_the_public_data_listing():
    chosen = _job()["env"]["REGISTRY_MANIFEST"]
    # A release has no inputs, so it must fall through to server.json; the event check makes that
    # explicit rather than relying on an empty input.
    assert "github.event_name == 'workflow_dispatch'" in chosen, chosen
    assert "inputs.manifest == 'public-data'" in chosen, chosen
    assert f"'{PUBLIC_DATA}'" in chosen, chosen
    assert chosen.rstrip(" }").endswith("|| 'server.json'"), chosen
    assert (WORKFLOW.parent.parent.parent / PUBLIC_DATA).is_file()


def test_least_privilege_permissions():
    # The registry is authenticated by the DNS key, so the job needs no GitHub write and no OIDC token.
    assert _job()["permissions"] == {"contents": "read"}, _job()["permissions"]


def test_mcp_publisher_is_pinned_by_version_and_checksum():
    job = _job()
    env = job["env"]
    assert re.fullmatch(r"v\d+\.\d+\.\d+", env["MCP_PUBLISHER_VERSION"]), env
    assert re.fullmatch(r"[0-9a-f]{64}", env["MCP_PUBLISHER_SHA256"]), env

    install = job["steps"][_step_index(job["steps"], "mcp-publisher_linux_amd64.tar.gz")]["run"]
    assert "releases/download/${MCP_PUBLISHER_VERSION}/" in install, install
    assert "sha256sum --check --strict" in install, install
    assert "${MCP_PUBLISHER_SHA256}" in install, install
    # The checksum is checked before the archive is unpacked, and nothing is piped into a shell.
    assert install.index("sha256sum") < install.index("tar xzf"), install
    raw = WORKFLOW.read_text()
    assert not re.search(r"\|\s*(sudo\s+)?(sh|bash)\b", raw), "no curl-pipe-to-shell install"
    assert "@latest" not in raw and "releases/latest" not in raw, "no unpinned `latest` download"


def test_checkout_leaves_no_token():
    steps = _job()["steps"]
    checkouts = [s for s in steps if str(s.get("uses", "")).startswith("actions/checkout@")]
    assert len(checkouts) == 1, steps
    assert checkouts[0]["with"]["persist-credentials"] is False, checkouts[0]


def test_every_action_is_pinned_by_sha():
    for step in _job()["steps"]:
        uses = step.get("uses")
        if uses:
            assert re.fullmatch(r"[\w.-]+/[\w.-]+@[0-9a-f]{40}", uses), uses


def test_the_key_reaches_the_tool_only_through_env():
    steps = _job()["steps"]
    holders = [s for s in steps if SECRET in json.dumps(s)]
    # One step checks the secret is set; the other is the login. No other step ever sees it.
    assert len(holders) == 2, holders
    for step in holders:
        assert step["env"]["MCP_PRIVATE_KEY"] == "${{ " + SECRET + " }}", step
        assert SECRET not in step["run"], "the secret must never be interpolated into a command"
        assert 'echo "$MCP_PRIVATE_KEY' not in step["run"], "the key must never be printed"

    login = steps[_step_index(steps, "login dns")]
    assert login["run"].strip().endswith(
        'MCP_PRIVATE_KEY="$seed" ./mcp-publisher login dns --domain agami.ai'
    ), login
    # The secret may be a PEM; the tool only ever gets the normalised hex seed, masked first.
    assert 'seed="$(bash .github/scripts/mcp-registry-key.sh)"' in login["run"], login
    assert 'echo "::add-mask::$seed"' in login["run"], login
    # mcp-publisher reads MCP_PRIVATE_KEY itself, so no flag puts the key on the command line.
    assert "--private-key" not in login["run"], login
    # The job-level env carries no secret, or every step would inherit it.
    assert SECRET not in json.dumps(_job()["env"]), _job()["env"]


def test_a_missing_key_fails_the_run():
    steps = _job()["steps"]
    # The first step that reads the key (the login reads it again).
    check = next(i for i, s in enumerate(steps) if "mcp-registry-key.sh" in str(s.get("run", "")))
    assert SECRET in steps[check]["env"]["MCP_PRIVATE_KEY"], steps[check]
    gate = _step_index(steps, "https://pypi.org/pypi/agami-core/")
    install = _step_index(steps, "mcp-publisher_linux_amd64.tar.gz")
    assert check < gate < install, "the key check must come before the PyPI gate and any download"
    # Only the checkout precedes it, so a bad key fails the run before anything else happens.
    assert all("uses" in s for s in steps[:check]), steps[:check]


def test_pypi_gate_runs_before_login_and_publish():
    steps = _job()["steps"]
    gate = _step_index(steps, "https://pypi.org/pypi/agami-core/")
    login = _step_index(steps, "login dns")
    publish = _step_index(steps, "./mcp-publisher publish")
    assert gate < login < publish, (gate, login, publish)

    gate_run = steps[gate]["run"]
    # A dispatch must not list a version PyPI doesn't have; a release waits for release-pypi.yml.
    assert 'server["version"]' in gate_run, gate_run
    assert 'pkg["version"] != version' in gate_run, gate_run
    assert "GITHUB_REF_NAME" in gate_run, "a release must match its tag"
    assert '!= "refs/heads/main"' in gate_run, "a dispatch publishes only main's server.json"
    assert "attempts = 40 if" in gate_run and "else 1" in gate_run, gate_run
    # The PyPI gate is agami-core's: it reads server.json, so it runs only when that is the manifest.
    assert steps[gate]["if"] == "env.REGISTRY_MANIFEST == 'server.json'", steps[gate]


def test_public_data_gate_runs_before_login_and_holds_main_only():
    steps = _job()["steps"]
    gate = _step_index(steps, "ai.agami/public-data")
    install = _step_index(steps, "mcp-publisher_linux_amd64.tar.gz")
    login = _step_index(steps, "login dns")
    assert gate < install < login, (gate, install, login)
    assert steps[gate]["if"] == f"env.REGISTRY_MANIFEST == '{PUBLIC_DATA}'", steps[gate]
    gate_run = steps[gate]["run"]
    assert '!= "refs/heads/main"' in gate_run, "a hand run publishes only main's manifest"
    assert 'server.get("packages")' in gate_run, "the remote-only listing must carry no package"
    assert '["https://public.agami.ai/mcp"]' in gate_run, gate_run
    assert SECRET not in json.dumps(steps[gate]), steps[gate]


def test_publish_sends_the_chosen_manifest():
    steps = _job()["steps"]
    publish = steps[_step_index(steps, "./mcp-publisher publish")]["run"]
    assert publish.strip() == './mcp-publisher publish "$REGISTRY_MANIFEST"', publish


def test_pypi_publish_stays_in_its_own_workflow():
    # The registry key and the PyPI OIDC token never share a workflow, and this one never uploads.
    pypi = (WORKFLOWS / "release-pypi.yml").read_text()
    assert "MCP_REGISTRY_PRIVATE_KEY" not in pypi
    assert "gh-action-pypi-publish" not in WORKFLOW.read_text()
