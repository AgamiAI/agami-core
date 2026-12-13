"""The local pages: text nobody vetted cannot change a page's code, and a page is not readable by
another user on the same machine.

Three shapes, each checked on every renderer it applies to:

* a placeholder name written into the data (a model description, a question, a section title) is
  shown as text, and the page's JSON still parses;
* a title or a profile name holding `"`, `<` and `</script>` lands as text, in the HTML and in a
  script;
* the rendered file is owner-only, and the view-only server answers only under a random token.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import urllib.error
import urllib.request
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS = REPO_ROOT / "plugins" / "agami" / "scripts"
SHARED = REPO_ROOT / "plugins" / "agami" / "shared"
sys.path.insert(0, str(SCRIPTS))

import _page_fill  # noqa: E402
import render_chart  # noqa: E402
import render_examples_validation  # noqa: E402
import render_golden_datasets  # noqa: E402
import render_golden_run  # noqa: E402
import render_reconcile_intake  # noqa: E402
import render_reconcile_report  # noqa: E402

HOSTILE = 'a"b<i>&amp;</script><script>alert(1)//'
_TEMPLATES = (
    "chart-template.html",
    "examples-validation-template.html",
    "golden-datasets-template.html",
    "golden-run-template.html",
    "model-explorer-template.html",
    "reconcile-intake-template.html",
    "reconcile-report-template.html",
)
# Every placeholder any page template uses, so whichever one a renderer would rescan is in the text.
EVERY_PLACEHOLDER = " ".join(
    sorted(
        {
            m
            for name in _TEMPLATES
            for m in re.findall(r"\{\{[A-Z_]+\}\}", (SHARED / name).read_text(encoding="utf-8"))
        }
    )
)


def _literal(page: str, prefix: str):
    """The JSON literal that follows `prefix` in `page`, decoded; it must parse."""
    at = page.index(prefix) + len(prefix)
    value, _ = json.JSONDecoder().raw_decode(page, at)
    return value


def _model_explorer():
    pytest.importorskip("pydantic")
    pytest.importorskip("yaml")
    import render_model_explorer

    return render_model_explorer


# --- 1. a placeholder name in the data is text ---------------------------------------------------


def test_the_text_holds_every_placeholder_name():
    assert "{{THEME_CSS}}" in EVERY_PLACEHOLDER and "{{AGAMI_LOGO_DARK_TEXT}}" in EVERY_PLACEHOLDER


def test_examples_page_shows_a_placeholder_in_a_question_as_text():
    page = render_examples_validation.render(
        title="t",
        profile="demo",
        items=[{"question": EVERY_PLACEHOLDER, "sql": "SELECT 1 -- " + EVERY_PLACEHOLDER}],
    )
    items = _literal(page, "const items = ")
    assert items[0]["question"] == EVERY_PLACEHOLDER
    assert items[0]["sql"] == "SELECT 1 -- " + EVERY_PLACEHOLDER


def test_model_explorer_shows_a_placeholder_in_a_description_as_text():
    rme = _model_explorer()
    page = rme.render(title="t", profile="demo", manifest={"description": EVERY_PLACEHOLDER})
    assert _literal(page, "const manifest = ") == {"description": EVERY_PLACEHOLDER}


def test_chart_shows_a_placeholder_in_a_section_as_text():
    page = render_chart.render(
        title=EVERY_PLACEHOLDER,
        summary=EVERY_PLACEHOLDER,
        sections=[
            {
                "title": EVERY_PLACEHOLDER,
                "table_headers": ["a"],
                "table_rows": [[EVERY_PLACEHOLDER]],
            }
        ],
    )
    sections = _literal(page, "const sections = ")
    assert sections[0]["title"] == EVERY_PLACEHOLDER
    assert sections[0]["table_rows"] == [[EVERY_PLACEHOLDER]]
    assert _literal(page, "const reportTitle = ") == EVERY_PLACEHOLDER
    assert _literal(page, "const reportSummary = ") == EVERY_PLACEHOLDER
    library = render_chart.CHARTJS_PATH.read_text(encoding="utf-8")
    assert page.count(library) == 1  # the library went in once, not again for the title


def test_golden_run_shows_a_placeholder_in_the_title_as_text():
    page = render_golden_run.render(
        title=EVERY_PLACEHOLDER,
        profile=EVERY_PLACEHOLDER,
        run={"run_id": "r", "dataset": "d", "items": []},
    )
    # The title's own `{{THEME_CSS}}` is not filled with the stylesheet a second time.
    theme = (SHARED / "theme.css").read_text(encoding="utf-8")
    assert page.count(theme) == 1
    assert _literal(page, "const RUN = ")["dataset"] == "d"


def test_golden_datasets_shows_a_placeholder_in_the_title_as_text():
    page = render_golden_datasets.render(
        title=EVERY_PLACEHOLDER, profile=EVERY_PLACEHOLDER, payload={"datasets": [], "totals": {}}
    )
    theme = (SHARED / "theme.css").read_text(encoding="utf-8")
    assert page.count(theme) == 1
    assert _literal(page, "const DATA = ") == {"datasets": [], "totals": {}}


def test_fill_does_not_rescan_what_it_inserted():
    out = _page_fill.fill("{{A}}|{{B}}|{{UNKNOWN}}", {"A": "{{B}}", "B": "b"})
    assert out == "{{B}}|b|{{UNKNOWN}}"


# --- 2. a title or a profile is text --------------------------------------------------------------


def _assert_text_in_html(page: str, value: str) -> None:
    assert value not in page, "the value went into the page unescaped"
    assert _page_fill.html_text(value) in page


def test_examples_page_escapes_the_title_and_the_profile_in_its_script():
    page = render_examples_validation.render(
        title=HOSTILE, profile=HOSTILE, items=[{"question": "q"}]
    )
    _assert_text_in_html(page, HOSTILE)
    assert _literal(page, "const profile = ") == HOSTILE
    assert 'const profile = "' + HOSTILE not in page


def test_model_explorer_escapes_the_title_and_the_profile():
    rme = _model_explorer()
    page = rme.render(title=HOSTILE, profile=HOSTILE, manifest={})
    _assert_text_in_html(page, HOSTILE)
    assert f"<code>{_page_fill.html_text(HOSTILE)}</code>" in page


def test_chart_escapes_the_title():
    page = render_chart.render(title=HOSTILE, summary=HOSTILE, sections=[{"title": "s"}])
    _assert_text_in_html(page, HOSTILE)
    assert _literal(page, "const reportTitle = ") == HOSTILE


@pytest.mark.parametrize(
    "render",
    [
        lambda: render_golden_run.render(
            title=HOSTILE, profile=HOSTILE, run={"run_id": "r", "dataset": "d", "items": []}
        ),
        lambda: render_golden_datasets.render(
            title=HOSTILE, profile=HOSTILE, payload={"datasets": [], "totals": {}}
        ),
    ],
    ids=["golden_run", "golden_datasets"],
)
def test_golden_pages_escape_the_title_and_the_profile(render):
    page = render()
    _assert_text_in_html(page, HOSTILE)
    assert f"<code>{_page_fill.html_text(HOSTILE)}</code>" in page


def test_reconcile_pages_escape_the_title_profile_and_run():
    for page in (
        render_reconcile_intake.render(title=HOSTILE, profile=HOSTILE, run=HOSTILE, items=[]),
        render_reconcile_report.render(title=HOSTILE, profile=HOSTILE, run=HOSTILE, items=[]),
    ):
        _assert_text_in_html(page, HOSTILE)
        assert _literal(page, "{ profile: ") == HOSTILE


def test_script_json_cannot_end_or_comment_out_a_script():
    text = _page_fill.script_json("</script><!--<script>")
    assert "<" not in text and json.loads(text) == "</script><!--<script>"


# --- 2b. model text cannot keep a script block open ------------------------------------------------

# An unbalanced `<!--` then `<script` takes the tokenizer to script-data-double-escaped, where the
# block's own `</script>` no longer closes it: escaping only `</` leaves the page dead on load.
TRAP = "x <!--<script> y </script> z"


def _block_intact(page: str, benign: str, prefix: str):
    """The literal after `prefix`, decoded, after checking it holds no `<` at all and that the page
    has exactly as many script tags and comment openers as the same page rendered with benign text."""
    at = page.index(prefix) + len(prefix)
    value, end = json.JSONDecoder().raw_decode(page, at)
    assert "<" not in page[at:end], "a `<` reached the script block"
    for tag in ("<script", "</script>", "<!--"):
        assert page.count(tag) == benign.count(tag), tag
    return value


def test_examples_page_keeps_its_script_block_closed():
    def page(text):
        return render_examples_validation.render(
            title="t", profile="demo", items=[{"question": text, "sql": "SELECT 1 -- " + text}]
        )

    items = _block_intact(page(TRAP), page("q"), "const items = ")
    assert (items[0]["question"], items[0]["sql"]) == (TRAP, "SELECT 1 -- " + TRAP)


def test_model_explorer_keeps_its_script_block_closed():
    rme = _model_explorer()

    def page(text):
        return rme.render(title="t", profile="demo", manifest={"description": text})

    assert _block_intact(page(TRAP), page("q"), "const manifest = ") == {"description": TRAP}


def test_chart_keeps_its_script_blocks_closed():
    def page(text):
        return render_chart.render(
            title="t",
            summary=text,
            sections=[{"title": text, "table_headers": ["a"], "table_rows": [[text]]}],
        )

    trap, benign = page(TRAP), page("q")
    sections = _block_intact(trap, benign, "const sections = ")
    assert sections[0]["title"] == TRAP and sections[0]["table_rows"] == [[TRAP]]
    assert _block_intact(trap, benign, "const reportSummary = ") == TRAP


def test_golden_run_keeps_its_script_block_closed():
    def page(text):
        return render_golden_run.render(
            title="t",
            profile="demo",
            run={"run_id": "r", "dataset": text, "items": [{"item_key": "k", "question": text}]},
        )

    run = _block_intact(page(TRAP), page("q"), "const RUN = ")
    assert run["dataset"] == TRAP and run["items"][0]["question"] == TRAP


def test_golden_datasets_keeps_its_script_block_closed():
    def page(text):
        return render_golden_datasets.render(
            title="t", profile="demo", payload={"datasets": [{"name": text}], "totals": {}}
        )

    data = _block_intact(page(TRAP), page("q"), "const DATA = ")
    assert data == {"datasets": [{"name": TRAP}], "totals": {}}


# --- 3. owner-only files, and a token in the view-only URL ----------------------------------------

posix_only = pytest.mark.skipif(os.name == "nt", reason="POSIX permission bits")


def _mode(path: Path) -> int:
    return path.stat().st_mode & 0o777


def _run(script: str, *args: str) -> None:
    r = subprocess.run(
        [sys.executable, str(SCRIPTS / script), *args], capture_output=True, text=True
    )
    assert r.returncode == 0, r.stderr


@posix_only
def test_rendered_pages_are_owner_only(tmp_path):
    old = os.umask(0o022)  # the default that made them 0644
    try:
        sections = tmp_path / "s.json"
        sections.write_text(json.dumps([{"title": "s"}]))
        _run(
            "render_chart.py",
            "--title",
            "t",
            "--sections-file",
            str(sections),
            "--out",
            str(tmp_path / "chart.html"),
        )
        run = tmp_path / "r.json"
        run.write_text(json.dumps({"run_id": "r", "dataset": "d", "items": []}))
        _run(
            "render_golden_run.py",
            "--title",
            "t",
            "--profile",
            "demo",
            "--items-file",
            str(run),
            "--out",
            str(tmp_path / "run.html"),
        )
        items = tmp_path / "e.json"
        items.write_text(json.dumps([{"question": "q"}]))
        _run(
            "render_examples_validation.py",
            "--title",
            "t",
            "--profile",
            "demo",
            "--items-file",
            str(items),
            "--out",
            str(tmp_path / "examples.html"),
        )
        empty = tmp_path / "empty.json"
        empty.write_text("[]")
        _run(
            "render_reconcile_intake.py",
            "--title",
            "t",
            "--profile",
            "demo",
            "--run",
            "r",
            "--items-file",
            str(empty),
            "--out",
            str(tmp_path / "intake.html"),
        )
        _run(
            "render_reconcile_report.py",
            "--title",
            "t",
            "--profile",
            "demo",
            "--run",
            "r",
            "--items-file",
            str(empty),
            "--out",
            str(tmp_path / "report.html"),
        )
    finally:
        os.umask(old)
    for name in ("chart.html", "run.html", "examples.html", "intake.html", "report.html"):
        assert _mode(tmp_path / name) == 0o600, name


def _start(page: Path) -> tuple[subprocess.Popen, str]:
    proc = subprocess.Popen(
        [sys.executable, str(SCRIPTS / "serve_page.py"), str(page), "--minutes", "1"],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    line = proc.stdout.readline()
    assert line, proc.stderr.read()
    return proc, json.loads(line)["url"]


def _get(url: str) -> int:
    try:
        with urllib.request.urlopen(url, timeout=5) as r:
            return r.status
    except urllib.error.HTTPError as e:
        return e.code


def test_view_only_page_is_served_only_under_a_random_token(tmp_path):
    (tmp_path / "page.html").write_text("<p>x</p>", encoding="utf-8")
    (tmp_path / "app.css").write_text("p{}", encoding="utf-8")
    proc, url = _start(tmp_path / "page.html")
    try:
        assert re.fullmatch(r"http://localhost:\d+/[A-Za-z0-9_-]{43}/page\.html", url)
        origin, token = url.rsplit("/", 2)[0], url.rsplit("/", 2)[1]
        assert _get(url) == 200
        assert _get(f"{origin}/{token}/app.css") == 200  # an asset beside the page, under the token
        assert _get(f"{origin}/page.html") == 404  # the bare name
        assert _get(f"{origin}/app.css") == 404
        assert _get(f"{origin}/{'A' * 43}/page.html") == 404  # a wrong token
        assert _get(f"{origin}/{token}") == 404
        assert _get(f"{origin}/{token}page.html") == 404
    finally:
        proc.kill()
        proc.wait()
    # A second server gets a different token.
    proc2, url2 = _start(tmp_path / "page.html")
    try:
        assert url2.rsplit("/", 2)[1] != token
    finally:
        proc2.kill()
        proc2.wait()
