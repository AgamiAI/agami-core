"""The background text every schema reply carries is measured, and a sentence written twice is found (#747).

`organization.md`, `USER_MEMORY.md`, the company summary and each `datasource.md` ride on every reply, so a
fact written into three of them is sent three times on every call. Synthetic, generic names only.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

pytest.importorskip("pydantic")
pytest.importorskip("yaml")

PKG_SRC = Path(__file__).resolve().parent.parent / "packages" / "agami-core" / "src"
if str(PKG_SRC) not in sys.path:
    sys.path.insert(0, str(PKG_SRC))

from semantic_model import cli, shared_text  # noqa: E402
from semantic_model import org_draft as OD  # noqa: E402
from semantic_model.models import OrgRecord  # noqa: E402

SUMMARY = "Acme sells garden tools to retailers and ships them from two warehouses."
RULE = "Invoices in the billing system win whenever the two systems disagree about an amount."


def _arts(tmp_path: Path, *, description=SUMMARY, company="", memory="", sources=None) -> Path:
    art = tmp_path / "artifacts"
    art.mkdir()
    (art / "organization.yaml").write_text(
        json.dumps({"org_id": "o1", "name": "Acme", "description": description}))
    (art / "organization.md").write_text(company)
    (art / "USER_MEMORY.md").write_text(memory)
    for name, text in (sources or {}).items():
        (art / name).mkdir()
        (art / name / "datasource.yaml").write_text(f"datasource: {name}\n")
        (art / name / "datasource.md").write_text(text)
    (art / "local").mkdir()  # never read as a datasource, even with a model file in it
    (art / "local" / "datasource.yaml").write_text("datasource: local\n")
    (art / "local" / "datasource.md").write_text("w" * 9_000)
    return art


def test_a_summary_the_narrative_already_says_is_sent_once():
    record = OrgRecord(org_id="o1", name="Acme", description=SUMMARY)
    narrative = f"# About this company\n\n{SUMMARY}  It has  been   trading since 1990.\n"
    assert OD._company_block(record, narrative).count("garden tools") == 1
    other = OrgRecord(org_id="o1", name="Acme", description="A different line about Acme.")
    assert "A different line about Acme." in OD._company_block(other, narrative)
    assert OD._company_block(record, "").count("garden tools") == 1


def test_shared_text_is_measured_and_a_long_one_is_flagged(tmp_path):
    art = _arts(tmp_path, company="x" * 2_500, memory="y" * 2_000, sources={"crm": "short"})
    report = shared_text.check(art)
    assert report["shared_chars"] == len(SUMMARY) + 4_500
    assert report["datasource_chars"] == {"crm": 5}
    (warning,) = report["warnings"]
    assert "4,000" in warning and "/agami-model" in warning


def test_a_summary_inside_the_narrative_is_not_counted_twice(tmp_path):
    art = _arts(tmp_path, company=f"# About\n\n{SUMMARY}\n")
    report = shared_text.check(art)
    assert report["shared_chars"] == len(f"# About {SUMMARY}")
    assert report["repeated"] == []


def test_a_sentence_written_in_two_files_is_found_with_both(tmp_path):
    art = _arts(tmp_path, company=f"## Rules\n\n- **{RULE}**\n",
                memory=f"Remember: {RULE.upper()}  Also short.\n",
                sources={"billing": f"<!-- {RULE} -->\nOwn rules only.\n", "crm": f"> {RULE}\n"})
    report = shared_text.check(art)
    assert [r["files"] for r in report["repeated"]] == [["organization.md", "crm/datasource.md"]]
    assert any("1 sentence is written more than once" in w for w in report["warnings"])


def test_a_long_datasource_narrative_is_flagged_by_name(tmp_path):
    art = _arts(tmp_path, sources={"crm": "z" * 4_001})
    assert any(w.startswith("crm/datasource.md is 4,001") for w in shared_text.check(art)["warnings"])


def test_a_tidy_organization_gets_no_warning(tmp_path, capsys):
    art = _arts(tmp_path, company=f"{SUMMARY}\n", memory="Show amounts in USD.\n",
                sources={"crm": "Opportunities close on the last day of a quarter."})
    assert cli.main(["context-check", str(art)]) == 0
    assert json.loads(capsys.readouterr().out)["warnings"] == []


def test_a_short_summary_or_a_word_inside_another_is_not_a_repeat():
    """Dropping the summary on a chance match would lose the only place it is said."""
    long = "A regional bank serving small businesses across three states."
    assert shared_text.summary_is_repeated(long, f"About us. {long} Founded 1990.")
    assert not shared_text.summary_is_repeated(long, f"About us. Not {long[:-1]}s and more.")
    assert not shared_text.summary_is_repeated("Retail", "We sell to retailers in every state.")
    assert not shared_text.summary_is_repeated(long + "x", f"{long}xy")


def test_the_company_narrative_counts_only_beside_a_company_record(tmp_path):
    """model_deploy writes organization.md only when organization.yaml exists, so only then is it sent."""
    art = _arts(tmp_path, company="x" * 5_000)
    (art / "organization.yaml").unlink()
    assert shared_text.check(art)["shared_chars"] == 0


def test_a_file_that_will_not_decode_is_still_measured(tmp_path):
    art = _arts(tmp_path, sources={"crm": ""})
    (art / "crm" / "datasource.md").write_bytes(b"caf\xe9 " * 1_000)
    assert shared_text.check(art)["datasource_chars"]["crm"] > 4_000


def test_a_sentence_wrapped_over_two_lines_is_still_found(tmp_path):
    wrapped = "Invoices in the billing system win whenever\nthe two systems disagree about an amount.\n"
    art = _arts(tmp_path, company=f"## Rules\n{wrapped}",
                sources={"crm": f"{RULE}\n"})
    assert [r["files"] for r in shared_text.check(art)["repeated"]] == [
        ["organization.md", "crm/datasource.md"]]


def test_a_heading_list_item_or_table_row_is_never_joined_to_the_next_line():
    text = ("## A heading that is long enough to count as a sentence\nBody line one.\n"
            "- A list item that runs long enough to be counted on its own\n"
            "- Another list item that runs long enough to be counted alone\n"
            "| a table row that is long enough to be counted | x |\nTrailing prose after it.\n")
    assert shared_text._sentences(text) == [
        "a heading that is long enough to count as a sentence",
        "a list item that runs long enough to be counted on its own",
        "another list item that runs long enough to be counted alone",
        "| a table row that is long enough to be counted | x |",
    ]
