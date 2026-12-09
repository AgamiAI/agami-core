"""Every skill resolves the artifacts folder before it touches anything in it, and none goes looking
for a model outside it (#644).

agami-query and agami-reconcile read `<artifacts_dir>/local/credentials` before the line that applied
`AGAMI_ARTIFACTS_DIR`, so a run pointed at one folder checked `~/agami-artifacts`, and reconcile then
searched the home folder and wrote into whichever model it found. That order lives only in the skills'
words, so it is pinned here.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from skill_docs import PLUGIN, SKILLS_DIR, skill_docs, skill_text

RESOLVER = "resolve_artifacts.py"

# Every skill that reads a model or credentials from <artifacts_dir> and starts with the shared resolver.
# agami-connect and agami-deploy start with connect_resolve.py instead, which shares its folder logic.
RESOLVING_SKILLS = [
    "agami-query",
    "agami-reconcile",
    "agami-eval",
    "agami-serve",
    "agami-model",
    "agami-save-correction",
    "agami-save-golden",
]
CONNECT_RESOLVE_SKILLS = ["agami-connect", "agami-deploy"]

# What a skill reads in the folder before it should have resolved it: a path inside it, the model file,
# or the credentials check.
_TOUCHES_FOLDER = re.compile(
    r"<artifacts_dir>/|credentials_present|Credentials present|datasource\.yaml"
)


def _body(name: str) -> str:
    """The skill past its frontmatter: the description names paths, it does not read them."""
    text = skill_text(name)
    return text.split("\n---\n", 1)[1] if text.startswith("---\n") else text


def _phases(name: str) -> str:
    """The skill's steps, from its first phase on. The overview above them says where things live, it
    reads nothing."""
    body = _body(name)
    start = body.find("\n## Phase")
    return body[start:] if start >= 0 else body


@pytest.mark.parametrize("name", RESOLVING_SKILLS)
def test_the_resolver_runs_before_anything_reads_the_folder(name):
    steps = _phases(name)
    assert RESOLVER in steps, f"{name} never runs {RESOLVER}"
    first_touch = _TOUCHES_FOLDER.search(steps)
    assert first_touch, f"{name} reads nothing in the folder; drop it from RESOLVING_SKILLS"
    assert steps.index(RESOLVER) < first_touch.start(), (
        f"{name} reaches {first_touch.group(0)!r} before it runs {RESOLVER}: "
        f"{steps[max(0, first_touch.start() - 80) : first_touch.end() + 40]!r}"
    )


def _resolve_step(name: str) -> str:
    """The skill's resolve step: the paragraph or list item that runs the resolver, and the one after
    it (agami-model says what to do on `no_model` in the next bullet)."""
    steps = _phases(name)
    start = steps.rfind("\n", 0, steps.index(RESOLVER)) + 1
    end = steps.find("\n\n", steps.index(RESOLVER))
    nxt = steps.find("\n", end + 2) if end >= 0 else -1
    return steps[start : nxt if nxt >= 0 else len(steps)]


@pytest.mark.parametrize("name", RESOLVING_SKILLS)
def test_a_stale_active_profile_offers_the_existing_models(name):
    """`.config` pointing at a model that is gone is `choose_profile`, not `no_model`: the skill offers
    `data.models` on the card and never starts a new connection from it."""
    step = _resolve_step(name)
    choose = step[step.index("On `choose_profile`") :]
    choose = choose[: choose.index(".", choose.index("--profile")) + 1]
    for needle in (
        "stale_active_profile",
        "data.models",
        "--profile",
        "never start a new connection",
    ):
        assert needle in choose, f"{name}'s choose_profile handling lacks {needle!r}: {choose!r}"


@pytest.mark.parametrize("name", RESOLVING_SKILLS)
def test_agami_profile_naming_a_missing_model_still_stops(name):
    step = _resolve_step(name)
    assert re.search(r"`AGAMI_PROFILE`[^.]*no model[^.]*(?:\.[^.]*)?\bstop\b", step), (
        f"{name} does not stop on an AGAMI_PROFILE with no model: {step!r}"
    )
    if re.search(r"invoke `/?agami-connect`", step):
        assert "without connecting" in step, f"{name} may connect for a missing AGAMI_PROFILE"


def test_the_shared_resolve_section_covers_a_stale_active_profile():
    text = " ".join((PLUGIN / "shared" / "file-layout.md").read_text(encoding="utf-8").split())
    section = text[text.index("### Resolve first") : text.index("### When `AGAMI_PROFILE`")]
    choose = section[section.index("**`choose_profile`**") : section.index("**`no_model`**")]
    assert "stale_active_profile" in choose and "data.models" in choose
    assert "Never start a new connection" in choose
    no_model = section[section.index("**`no_model`**") :]
    assert "never swapped" in no_model and "without connecting" in no_model


@pytest.mark.parametrize("name", ["agami-query", "agami-reconcile"])
def test_query_and_reconcile_check_credentials_only_after_resolving(name):
    """The issue's two skills, by the step that checks credentials rather than the first mention."""
    steps = _phases(name)
    check = re.search(r"credentials check|Credentials present", steps)
    assert check, f"{name} has no credentials check step"
    assert RESOLVER in steps and steps.index(RESOLVER) < check.start()
    # and the check reads the resolver's answer, not a path worked out again by hand
    step = steps[check.start() : check.start() + 400]
    assert "credentials_present" in step, step


@pytest.mark.parametrize("name", CONNECT_RESOLVE_SKILLS)
def test_connect_and_deploy_start_their_preflight_with_connect_resolve(name):
    # connect's preflight opens with its hard rules, which name the credentials file as the only source
    # of a connection; a rule is not a read, so the order is held on the preflight's first step
    preflight = _body(name).split("## Phase 0", 1)[1]
    step = re.search(r"^1\. \*\*Resolve the environment\*\*[^\n]*", preflight, re.M)
    assert step and "connect_resolve.py" in step.group(0)
    assert not re.search(r"Credentials present|credentials check", preflight[: step.start()])


def test_every_skill_that_reads_the_folder_resolves_it():
    """A new skill that reads credentials or a model must start with a resolver too."""
    known = set(RESOLVING_SKILLS) | set(CONNECT_RESOLVE_SKILLS)
    readers = {
        p.parent.name for p in skill_docs() if _TOUCHES_FOLDER.search(_phases(p.parent.name))
    }
    assert readers - known == set(), (
        f"skills that read <artifacts_dir> without a listed resolver: {readers - known}"
    )


def test_no_skill_works_out_the_folder_by_hand():
    """`.config` has not held the folder since the pointer took over; a chain naming it is stale prose."""
    docs = [*skill_docs(), *(PLUGIN / "shared").glob("*.md")]
    stale = [
        str(p.relative_to(PLUGIN))
        for p in docs
        if ".config.artifacts_dir" in p.read_text(encoding="utf-8")
    ]
    assert stale == []


# A search of the home folder (or the whole disk) for a model: `find ~ … datasource.yaml`, a glob or walk
# from the home folder, a recursive `~/**` pattern, or a `-name datasource.yaml` search anywhere.
_HOME = r"""(?:~|"?\$HOME|"?\$\{HOME\}|/home\b|/Users\b)"""
HOME_SEARCH = [
    re.compile(rf"\bfind\s+(?:-\S+\s+)*{_HOME}"),
    re.compile(r"\bfind\s+/(?:\s|$)"),
    re.compile(rf"\bls\s+(?:-\S+\s+)*{_HOME}/?(?:[\s\"'`]|$)"),
    re.compile(rf"{_HOME}/\*\*"),
    re.compile(r"-i?name\s+['\"]?datasource\.yaml"),
    re.compile(r"Path\.home\(\)[^\n]*\.(?:r?glob|iterdir|walk)\("),
    re.compile(
        r"(?:glob|os\.walk|os\.scandir|os\.listdir)\([^)\n]*(?:expanduser|Path\.home|HOME|['\"]~)"
    ),
]


def _shipped_text_files() -> list[Path]:
    """Everything a skill reads or runs: the skills, the shared docs, the scripts and the bundled lib."""
    out = [*SKILLS_DIR.rglob("*.md"), *(PLUGIN / "shared").glob("*.md")]
    for d in (PLUGIN / "scripts", PLUGIN / "lib"):
        out += [
            p for p in d.iterdir() if p.is_file() and (p.suffix in {".py", ".sh"} or not p.suffix)
        ]
    return sorted(out)


def _home_searches(text: str) -> list[str]:
    hits = []
    for n, line in enumerate(text.splitlines(), 1):
        # agami's own hard rules forbid `find /` by name; naming the forbidden command is not running it
        if re.search(r"\b(?:no|never|forbidden)\b[^\n]*`find /`", line, re.I):
            continue
        hits += [f"{n}: {line.strip()[:120]}" for rx in HOME_SEARCH if rx.search(line)]
    return hits


def test_no_skill_or_script_searches_the_home_folder_for_a_model():
    files = _shipped_text_files()
    assert len(files) > 20
    offenders = {
        str(p.relative_to(PLUGIN)): hits
        for p in files
        if (hits := _home_searches(p.read_text(encoding="utf-8", errors="replace")))
    }
    assert offenders == {}


@pytest.mark.parametrize(
    "line",
    [
        "find ~ -maxdepth 4 -name datasource.yaml",  # the search the issue saw
        'find "$HOME" -name datasource.yaml',
        "ls ~ ",
        "glob.glob(os.path.expanduser('~/**/datasource.yaml'), recursive=True)",
        "for p in Path.home().rglob('datasource.yaml'):",
        "Look through `~/**/datasource.yaml` for the model.",
    ],
)
def test_the_home_search_check_catches_the_shapes_it_names(line):
    assert _home_searches(line)


@pytest.mark.parametrize(
    "line",
    [
        'artifacts_dir="${artifacts_dir:-$HOME/agami-artifacts}"',
        "3. **Never scan or guess.** No `pgrep`, no `ps`, no `find /`, no `ls /Applications`.",
        "find \"<artifacts_dir>/local\" -maxdepth 1 -name '.duckdb_init_*.sql' -mmin +60 -delete",
        "ls <artifacts_dir>/<profile>/golden_datasets/",
    ],
)
def test_the_home_search_check_leaves_ordinary_lines_alone(line):
    assert _home_searches(line) == []
