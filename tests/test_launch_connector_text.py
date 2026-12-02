"""Launch review S2, C5, D-A, D-E and Part 2 — what the connector tells the model, and what the
`tools` refusal log line carries.
"""

from __future__ import annotations

import hashlib
import json
import logging
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
PKG_SRC = REPO_ROOT / "packages" / "agami-core" / "src"
if str(PKG_SRC) not in sys.path:
    sys.path.insert(0, str(PKG_SRC))

import guardrail  # noqa: E402
import tools  # noqa: E402
from semantic_model import units  # noqa: E402

# --- S2: org_id's description says what happens without it -----------------------------------------


def test_org_id_says_a_call_without_it_is_refused_and_where_to_get_it():
    text = tools._ORG_ID_PROP["description"]
    assert "refused" in text and "more than one organization" in text
    assert "call list_organizations first" in text


def test_org_id_stays_optional():
    """A description change only: the connector rules make a newly required input breaking."""
    scoped = tools.require_org_id(
        {
            "t": {
                "handler": lambda a: "{}",
                "description": "d",
                "inputSchema": {"type": "object", "properties": {}},
            }
        }
    )
    schema = scoped["t"]["inputSchema"]
    assert "org_id" in schema["properties"]
    assert "org_id" not in schema.get("required", [])


# --- C5: comparisons come from the query ------------------------------------------------------------


def test_the_instructions_forbid_mental_arithmetic_on_the_table():
    text = tools.server_instructions()
    assert "ranking, ratio, gap or difference" in text
    assert "column the query computed" in text


# --- D-A: readable headers in the markdown table only -----------------------------------------------


@pytest.mark.parametrize(
    ("raw", "shown"),
    [
        ("claim_count", "Claim count"),
        ("ARR_by_region", "ARR by region"),
        ("denial_rate_pct", "Denial rate pct"),
        ("_leading__double_", "Leading double"),
        ("total", "total"),
        ("COUNT(*)", "COUNT(*)"),
        ("SUM(amount_usd)", "SUM(amount_usd)"),
        ("'not_paid'", "'not_paid'"),
        ("o.claim_count", "o.claim_count"),
        ("2024_total", "2024_total"),
        ("___", "___"),
    ],
)
def test_humanize_header(raw, shown):
    assert units.humanize_header(raw) == shown


def test_format_table_humanizes_only_when_asked_and_keeps_units_by_alias():
    md = units.format_table(
        ["region", "claim_amount"],
        [["east", "1000"]],
        {"claim_amount": "USD"},
        humanize_headers=True,
    )
    assert md.splitlines()[0] == "| region | Claim amount |"
    assert "$1,000.00" in md  # the unit was still found under the raw alias
    plain = units.format_table(["claim_amount"], [["1"]])
    assert plain.splitlines()[0] == "| claim_amount |"


def test_the_connector_result_humanizes_markdown_but_not_columns(monkeypatch):
    monkeypatch.setattr(tools, "_resolve_units", lambda profile, sql: {})
    monkeypatch.setattr(tools, "_resolve_labels", lambda profile, sql: None)
    body = json.loads(
        tools._finalize_execution(
            ["claim_count"], [["3"]], profile="acme", sql="SELECT 1", execution_ms=1
        )
    )
    assert body["columns"] == ["claim_count"]
    assert body["markdown"].splitlines()[0] == "| Claim count |"


# --- Part 2: the refusal log line -------------------------------------------------------------------


def _refused(rule: str, detail: str) -> guardrail.Envelope:
    return guardrail.Envelope(
        status="refused",
        refusal=guardrail.refuse(rule, detail=detail, remediation="fix it"),
        audit_id="a" * 32,
    )


def test_a_scope_refusal_logs_surface_offending_names_and_a_sql_hash(caplog):
    sql = "SELECT o.secret_col FROM orders o WHERE o.note = 'a private value'"
    env = _refused(
        guardrail.RULE_COLUMN_SCOPE,
        "query references column(s) not in the semantic model: o.secret_col — only columns "
        "declared on the model's tables may be queried.",
    )
    token = tools._call_surface_ctx.set("mcp")
    try:
        with caplog.at_level(logging.WARNING, logger="tools"):
            tools._log_refusal(env, "acme", sql)
    finally:
        tools._call_surface_ctx.reset(token)

    (line,) = [r.getMessage() for r in caplog.records if r.name == "tools"]
    assert "rule=column_scope" in line and "surface=mcp" in line
    assert "offending='o.secret_col'" in line
    assert f"sql_sha256={hashlib.sha256(sql.encode()).hexdigest()[:12]}" in line
    assert "a private value" not in line and "SELECT" not in line


def test_a_rule_naming_nothing_logs_no_offending_and_an_unknown_surface(caplog):
    env = _refused(guardrail.RULE_READ_ONLY, "only a single read statement is allowed: x")
    with caplog.at_level(logging.WARNING, logger="tools"):
        tools._log_refusal(env, "acme", None)
    (line,) = [r.getMessage() for r in caplog.records if r.name == "tools"]
    assert "surface=- offending=None sql_sha256=-" in line
