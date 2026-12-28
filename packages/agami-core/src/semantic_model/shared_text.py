"""How much hand-written background text every schema reply carries, and what in it is said twice (#747).

`get_datasource_schema` sends the company summary, the company narrative (`organization.md`),
`USER_MEMORY.md` and the datasource's own `datasource.md` with every reply, because a conversation can
reach SQL without the overview call and a rule in them can change a number. So a fact written into
three of those files reaches the model three times on every call. Nothing in the build notices: each
file is valid on its own. This module measures the files and finds sentences repeated word for word
across them, for `sm context-check` and the deploy warning. A fact restated in other words is left to
the person tidying the text: a wording match would either miss it or flag different facts.

No network egress — pure local file I/O.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

# Above this many characters, the text every reply carries is worth a look. Measured on a three-system
# demo organization whose shared text could say everything it needed in about 3,500.
SHARED_TEXT_TARGET = 4_000
# The same for one datasource's own narrative, which rides on every reply about that datasource.
SOURCE_TEXT_TARGET = 4_000
# A shorter "sentence" is a heading or a label, and repeating one costs nothing.
_MIN_SENTENCE = 40


def _uncommented(text: str) -> str:
    return re.sub(r"<!--.*?-->", "", text or "", flags=re.DOTALL)


def _plain(text: str) -> str:
    return re.sub(r"\s+", " ", _uncommented(text)).strip()


def _sentences(text: str) -> list[str]:
    """Each sentence of a Markdown text, folded for comparison: no markup, one space, one case."""
    # A sentence wrapped over two lines is still one sentence, so lines are joined into blocks first.
    # A blank line, a heading, a list item, a quote or a table row starts a new block.
    blocks: list[str] = []
    joinable = False
    for line in _uncommented(text).splitlines():
        starts_block = re.match(r"^\s*(#+|[-*+]|\d+[.)]|>|\|)\s", line) is not None
        if line.strip() and joinable and not starts_block:
            blocks[-1] += " " + line.strip()
        else:
            blocks.append(line)
        # A heading or a table row is whole on its line; text after one starts its own block.
        joinable = bool(line.strip()) and not re.match(r"^\s*(#+\s|\|)", line)
    out: list[str] = []
    for line in blocks:
        line = re.sub(r"^\s*(#+|[-*+]|\d+[.)]|>)\s*", "", line)
        line = re.sub(r"[*_`]", "", line)
        for s in re.split(r"(?<=[.!?])\s+", line):
            folded = re.sub(r"\s+", " ", s).strip().rstrip(".!?").casefold()
            if len(folded) >= _MIN_SENTENCE:
                out.append(folded)
    return out


def summary_is_repeated(description: str | None, narrative: str) -> bool:
    """Whether the company narrative already says the record's one-line summary, word for word.

    Onboarding writes the person's answer to both, so without this check every reply carried it twice.
    Whole words only, and never a summary short enough to turn up by chance: "Retail" is not said by
    "we sell to retailers", and dropping it would lose the only place it is said."""
    summary = _plain(description or "").casefold()
    if len(summary) < _MIN_SENTENCE:
        return False
    return re.search(rf"(?<!\w){re.escape(summary)}(?!\w)", _plain(narrative).casefold()) is not None


def _read(path: Path) -> str:
    # `replace`, not strict: a file that won't decode is still measured, and this check must never be
    # what fails a deploy.
    return path.read_text(encoding="utf-8", errors="replace") if path.is_file() else ""


def check(artifacts_dir: str | Path) -> dict[str, Any]:
    """Sizes of the text each reply carries and the sentences written more than once.

    `shared_chars` counts what every reply on every datasource carries: the company summary (unless the
    narrative already holds it), `organization.md` and `USER_MEMORY.md`. Each datasource's own
    `datasource.md` is measured on its own."""
    from . import org_record as OR

    art = Path(artifacts_dir)
    record = OR.load_org_record(art)
    files: dict[str, str] = {}
    company_md = _read(OR.narrative_path(art))
    if record and record.description and not summary_is_repeated(record.description, company_md):
        files["organization.yaml (description)"] = record.description
    # The company narrative is deployed only beside a company record, so only then is it sent.
    files["organization.md"] = company_md if record else ""
    files["USER_MEMORY.md"] = _read(art / "USER_MEMORY.md")
    shared = sum(len(_plain(t)) for t in files.values())
    sources: dict[str, int] = {}
    # Skips `local/` as model_deploy does: it holds secrets, never a datasource.
    for prof in sorted(p for p in art.iterdir() if p.is_dir() and p.name != "local"
                       and (p / "datasource.yaml").exists()):
        text = _read(prof / "datasource.md")
        files[f"{prof.name}/datasource.md"] = text
        sources[prof.name] = len(_plain(text))

    seen: dict[str, list[str]] = {}
    for name, text in files.items():
        for s in _sentences(text):
            seen.setdefault(s, []).append(name)
    repeated = [{"sentence": s, "files": where} for s, where in seen.items() if len(where) > 1]

    warnings: list[str] = []
    if shared > SHARED_TEXT_TARGET:
        warnings.append(
            f"The company text every reply carries is {shared:,} characters (organization.md, "
            f"USER_MEMORY.md and the company summary); aim for under {SHARED_TEXT_TARGET:,}. "
            "Say each fact once: /agami-model can tidy it.")
    for name, size in sources.items():
        if size > SOURCE_TEXT_TARGET:
            warnings.append(
                f"{name}/datasource.md is {size:,} characters and rides on every reply about {name}; "
                f"aim for under {SOURCE_TEXT_TARGET:,}.")
    if repeated:
        warnings.append(
            f"{len(repeated)} sentence{'s are' if len(repeated) != 1 else ' is'} written more than once "
            "across the background files, and each copy is sent on every reply.")
    return {"shared_chars": shared, "shared_target": SHARED_TEXT_TARGET, "datasource_chars": sources,
            "datasource_target": SOURCE_TEXT_TARGET, "repeated": repeated, "warnings": warnings}
