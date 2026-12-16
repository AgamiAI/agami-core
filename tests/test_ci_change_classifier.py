"""The `what changed` classifier in ci.yml decides whether a PR runs its tests.

It is shell inside YAML, so nothing else executes it: a quoting or regex slip could quietly mark a code
PR `tests=false`, and the required `lint + test` checks would then pass without running anything. These
run the script itself, the way the runner does, against a throwaway repository.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

yaml = pytest.importorskip("yaml")

REPO_ROOT = Path(__file__).resolve().parent.parent
WORKFLOW = REPO_ROOT / ".github" / "workflows" / "ci.yml"

VERSIONED = {
    ".claude-plugin/marketplace.json": json.dumps(
        {"metadata": {"version": "1.0.0"}, "plugins": [{"name": "demo", "version": "1.0.0"}]},
        indent=2,
    ),
    "plugins/agami/.claude-plugin/plugin.json": json.dumps(
        {"name": "demo", "version": "1.0.0"}, indent=2
    ),
    # The same plugin's Agent Plugins and Open Plugins manifests, for hosts other than Claude Code.
    "plugins/agami/plugin.json": json.dumps(
        {"$schema": "https://agent-plugins.org/schemas/1.0.0/plugin.schema.json", "name": "demo",
         "version": "1.0.0"},
        indent=2,
    ),
    "plugins/agami/.plugin/plugin.json": json.dumps({"name": "demo", "version": "1.0.0"}, indent=2),
    "packages/agami-core/pyproject.toml": '[project]\nname = "demo"\nversion = "1.0.0"\n',
    # The registry listings carry the version too, and move with it in the release PR.
    "server.json": json.dumps(
        {
            "name": "demo",
            "version": "1.0.0",
            "packages": [
                {
                    "identifier": "demo",
                    "version": "1.0.0",
                    "runtimeArguments": [{"name": "--with", "value": "demo[model,{database}]"}],
                }
            ],
        },
        indent=2,
    ),
    "mcpb/manifest.json": json.dumps({"name": "demo", "version": "1.0.0"}, indent=2),
    # The Gemini CLI extension manifest, whose version the gallery compares with the release tag.
    "gemini-extension.json": json.dumps(
        {
            "name": "demo",
            "version": "1.0.0",
            "mcpServers": {"demo": {"command": "uvx", "args": ["--with", "demo[model]", "demo"]}},
        },
        indent=2,
    ),
}


def _classifier() -> str:
    steps = yaml.safe_load(WORKFLOW.read_text())["jobs"]["changes"]["steps"]
    return next(step for step in steps if step.get("id") == "classify")["run"]


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-c", "user.name=ci", "-c", "user.email=ci@example.com", *args],
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


def _commit(repo: Path, files: dict[str, str]) -> str:
    for path, text in files.items():
        target = repo / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "change")
    return _git(repo, "rev-parse", "HEAD")


@pytest.fixture
def repo(tmp_path: Path) -> tuple[Path, str]:
    root = tmp_path / "repo"
    root.mkdir()
    _git(root, "init", "-q")
    base = _commit(
        root,
        {
            **VERSIONED,
            "CHANGELOG.md": "# Changelog\n\n## [Unreleased]\n",
            "packages/agami-core/src/tools.py": "x = 1\n",
        },
    )
    return root, base


def _classify(
    repo: Path, base: str, head: str, *, event: str = "pull_request", draft: str = "false"
) -> str:
    output = repo.parent / "github_output"
    output.write_text("")
    env = {
        **os.environ,
        "EVENT": event,
        "DRAFT": draft,
        "BASE": base,
        "HEAD": head,
        "GITHUB_OUTPUT": str(output),
    }
    # The runner's own shell flags for `run:` steps, so a pipeline that fails there fails here too.
    subprocess.run(
        ["bash", "--noprofile", "--norc", "-eo", "pipefail", "-c", _classifier()],
        cwd=repo,
        env=env,
        check=True,
        capture_output=True,
        text=True,
    )
    return output.read_text().strip()


def _bumped() -> dict[str, str]:
    # Only the version values: the Agent Plugins `$schema` URL names the spec's 1.0.0, not ours.
    return {
        path: text.replace('"version": "1.0.0"', '"version": "1.0.1"').replace(
            'version = "1.0.0"', 'version = "1.0.1"'
        )
        for path, text in VERSIONED.items()
    }


def test_a_push_to_main_always_runs_the_tests(repo):
    root, base = repo
    assert _classify(root, base, base, event="push") == "tests=true"


def test_a_draft_runs_no_tests(repo):
    root, base = repo
    head = _commit(root, {"packages/agami-core/src/tools.py": "x = 2\n"})
    assert _classify(root, base, head, draft="true") == "tests=false"


def test_a_code_change_runs_the_tests(repo):
    root, base = repo
    head = _commit(root, {"packages/agami-core/src/tools.py": "x = 2\n"})
    assert _classify(root, base, head) == "tests=true"


def test_a_release_pr_runs_no_tests(repo):
    root, base = repo
    head = _commit(root, {**_bumped(), "CHANGELOG.md": "# Changelog\n\n## [1.0.1]\n"})
    assert _classify(root, base, head) == "tests=false"


@pytest.mark.parametrize(
    "files",
    [
        pytest.param(
            {"CHANGELOG.md": "# Changelog\n\n## [1.0.1]\n"}, id="changelog_without_a_bump"
        ),
        pytest.param(
            {**_bumped(), "packages/agami-core/src/tools.py": "x = 2\n"},
            id="release_files_beside_code",
        ),
        pytest.param(
            {
                **_bumped(),
                "packages/agami-core/pyproject.toml": (
                    '[project]\nname = "demo"\nversion = "1.0.1"\ndependencies = ["sqlglot"]\n'
                ),
            },
            id="a_non_version_line_in_a_versioned_file",
        ),
        pytest.param(
            {
                **_bumped(),
                "server.json": _bumped()["server.json"].replace("demo[model,", "demo[server,"),
            },
            id="a_non_version_line_in_a_registry_manifest",
        ),
        pytest.param(
            {
                **_bumped(),
                "gemini-extension.json": _bumped()["gemini-extension.json"].replace(
                    "demo[model]", "demo[model,postgres]"
                ),
            },
            id="a_non_version_line_in_the_gemini_manifest",
        ),
    ],
)
def test_anything_short_of_a_pure_release_runs_the_tests(repo, files):
    root, base = repo
    head = _commit(root, files)
    assert _classify(root, base, head) == "tests=true"


def _versions_agree() -> str:
    steps = yaml.safe_load(WORKFLOW.read_text())["jobs"]["changes"]["steps"]
    return next(step for step in steps if step.get("name") == "release versions agree")["run"]


def _check_versions(root: Path) -> subprocess.CompletedProcess:
    if sys.version_info < (3, 11):
        pytest.skip("the step reads pyproject with tomllib, as the runner's 3.11+ python3 does")
    # This interpreter rather than whatever `python3` is on PATH, so the step runs on the version
    # this leg tests.
    script = _versions_agree().replace("python3 -", f'"{sys.executable}" -', 1)
    return subprocess.run(
        ["bash", "--noprofile", "--norc", "-eo", "pipefail", "-c", script],
        cwd=root, capture_output=True, text=True, check=False,
    )


def test_the_version_check_passes_when_every_file_agrees(repo):
    root, _ = repo
    result = _check_versions(root)
    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize(
    "path",
    [
        "server.json",
        "mcpb/manifest.json",
        "plugins/agami/plugin.json",
        "plugins/agami/.plugin/plugin.json",
        "gemini-extension.json",
    ],
)
def test_the_version_check_fails_a_release_that_skipped_a_registry_manifest(repo, path):
    # Every other file bumped, this one left behind: the exact release that used to merge green.
    root, _ = repo
    _commit(root, {p: t for p, t in _bumped().items() if p != path})
    result = _check_versions(root)
    assert result.returncode != 0
    assert "release versions disagree" in result.stderr + result.stdout
