"""Guard: the PyPI release workflow publishes via TRUSTED PUBLISHING and carries NO API token.

The workflow itself (`.github/workflows/release-pypi.yml`) isn't ruff/pytest-covered — it only runs on a
GitHub release — so this test locks the invariants the release promises: OIDC `id-token: write` (not a stored
PyPI token), the `pypa/gh-action-pypi-publish` action, a build from `packages/agami-core`, and the
release-vs-dispatch (PyPI vs TestPyPI) split. A change that reintroduces an API-token publish path or
points the build elsewhere fails here.
"""

from __future__ import annotations

import json
from pathlib import Path

import yaml

WORKFLOW = Path(__file__).resolve().parent.parent / ".github" / "workflows" / "release-pypi.yml"


def _load():
    wf = yaml.safe_load(WORKFLOW.read_text())
    # YAML 1.1 parses the bare key `on:` as the boolean True (the "Norway problem"), so the trigger block
    # lives under wf[True], not wf["on"].
    triggers = wf.get("on", wf.get(True))
    return wf, triggers


def test_triggers_are_release_and_dispatch():
    _, triggers = _load()
    assert "release" in triggers, triggers
    assert "workflow_dispatch" in triggers, triggers
    assert triggers["release"]["types"] == ["published"], triggers


def test_trusted_publishing_no_api_token():
    wf, _ = _load()
    job = wf["jobs"]["publish"]
    # OIDC token minted per-run is what replaces a stored PyPI API token.
    assert job["permissions"].get("id-token") == "write", job["permissions"]
    assert job["permissions"].get("contents") == "read", job["permissions"]

    raw = WORKFLOW.read_text()
    # No API-token publish path: the pypa action must never be handed a password. Combined with the
    # `id-token: write` permission above, this pins trusted (tokenless) publishing.
    assert "password:" not in raw, "publish must not use a password/API token"

    publish_steps = [s for s in job["steps"] if "gh-action-pypi-publish" in str(s.get("uses", ""))]
    assert publish_steps, "no pypa/gh-action-pypi-publish step found"
    # Targeted tokenless guard: no publish step may reference a repo secret (trusted publishing needs
    # none). Scoped to the publish steps so a legit `secrets.GITHUB_TOKEN` elsewhere wouldn't false-trip.
    for s in publish_steps:
        assert "secrets." not in json.dumps(s), "publish step must not reference a repo secret (tokenless)"


def test_builds_from_agami_core_package():
    wf, _ = _load()
    steps = wf["jobs"]["publish"]["steps"]
    build = next((s for s in steps if "python -m build" in str(s.get("run", ""))), None)
    assert build is not None, "no `python -m build` step"
    assert "packages/agami-core" in build["run"], build["run"]


def test_release_guards_tag_matches_version():
    # A release run must fail fast if the tag and pyproject version disagree (else PyPI records a
    # mislabeled version permanently). The guard is the release-only `run` step.
    wf, _ = _load()
    steps = wf["jobs"]["publish"]["steps"]
    guard = next(
        (s for s in steps if s.get("if") == "github.event_name == 'release'" and "run" in s), None
    )
    assert guard is not None, "no release-only tag/version guard step"
    assert "pyproject.toml" in guard["run"], guard["run"]
    assert "GITHUB_REF_NAME" in guard["run"], guard["run"]


def test_release_goes_to_pypi_dispatch_to_testpypi():
    wf, _ = _load()
    steps = wf["jobs"]["publish"]["steps"]
    publish = [s for s in steps if "gh-action-pypi-publish" in str(s.get("uses", ""))]

    dispatch = [s for s in publish if s.get("if") == "github.event_name == 'workflow_dispatch'"]
    release = [s for s in publish if s.get("if") == "github.event_name == 'release'"]
    assert len(dispatch) == 1, "expected one workflow_dispatch (TestPyPI) publish step"
    assert len(release) == 1, "expected one release (PyPI) publish step"

    # Dispatch → TestPyPI; release → default index (no repository-url override = real PyPI).
    assert "test.pypi.org" in str(dispatch[0].get("with", {}).get("repository-url", "")), dispatch[0]
    assert "repository-url" not in (release[0].get("with") or {}), release[0]


def test_the_mcpb_bundle_is_attached_only_after_a_real_publish():
    # The bundle pins agami-core to the release on PyPI, so attaching it before that publish (or on a
    # TestPyPI dispatch) would hand a registry a bundle whose install fails.
    wf, _ = _load()
    job = wf["jobs"]["mcpb-bundle"]
    assert job["needs"] == "publish", job
    assert job["if"] == "github.event_name == 'release'", job
    assert job["permissions"] == {"contents": "write"}, job["permissions"]
    runs = "\n".join(str(s.get("run", "")) for s in job["steps"])
    assert "dev/build_mcpb.py" in runs, runs
    # The official tooling validates the manifest, pinned to an exact version.
    assert "@anthropic-ai/mcpb@2.1.2 validate" in runs, runs
    assert 'gh release upload "$GITHUB_REF_NAME"' in runs, runs
    # Attaching needs only the run's own token: no stored secret.
    assert "secrets." not in json.dumps(job), "the bundle job must not reference a repo secret"


def test_the_mcpb_bundle_checkout_leaves_no_token_for_the_npx_package():
    # The job holds `contents: write` and runs a package npx fetches, so the checkout must not write
    # the run's token into .git/config, where that package could read it. The upload authenticates
    # with GH_TOKEN, and names the repository because it no longer leans on git's credentials.
    wf, _ = _load()
    job = wf["jobs"]["mcpb-bundle"]
    checkouts = [s for s in job["steps"] if str(s.get("uses", "")).startswith("actions/checkout@")]
    assert checkouts, job["steps"]
    for step in checkouts:
        assert (step.get("with") or {}).get("persist-credentials") is False, step
    upload = next(s for s in job["steps"] if "gh release upload" in str(s.get("run", "")))
    assert upload["env"]["GH_TOKEN"] == "${{ github.token }}", upload
    assert '--repo "$GITHUB_REPOSITORY"' in upload["run"], upload
