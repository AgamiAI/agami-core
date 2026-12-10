"""A tool call whose arguments do not fit the tool's `inputSchema` still writes its activity row.

Over HTTP these calls are refused before any handler runs: a `mode` outside its enum, an `area` sent
as a list, a key the schema does not declare, a required key left out. They are the commonest
mistake a client makes with these tools, and they used to leave no `tool_calls` row at all, because
the MCP SDK refused them before the transport's recording code was reached.

Driven over the real HTTP transport and read back from the row, for the reason
`test_tool_call_facts` gives: the recording happens only on that path.

Synthetic throughout: agami-core is public.
"""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path

import pytest

pytest.importorskip("pydantic")
pytest.importorskip("sqlglot")
pytest.importorskip("yaml")
pytest.importorskip("mcp")

REPO_ROOT = Path(__file__).resolve().parent.parent
PKG_SRC = REPO_ROOT / "packages" / "agami-core" / "src"
if str(PKG_SRC) not in sys.path:
    sys.path.insert(0, str(PKG_SRC))

import tools  # noqa: E402

from test_tool_call_facts import (  # noqa: E402, F401 — `served` and `_isolate` are fixtures
    ACTOR,
    PROFILE,
    _isolate,
    _one,
    _rows,
    served,
)

SCHEMA_INVALID = "schema_invalid"


def _call(calls, *, executor=None) -> list[dict]:
    """Each `(tool, arguments)` over the authenticated HTTP transport; the whole `result` received,
    so a test can read `isError` as well as the text. `executor`, when given, replaces the one
    `create_app` installs."""
    import mcp_http
    from oauth_server import issue_jwt
    from starlette.testclient import TestClient

    headers = {
        "Authorization": f"Bearer {issue_jwt(ACTOR)}",
        "Content-Type": "application/json",
        "Accept": "application/json, text/event-stream",
    }
    results = []
    with TestClient(mcp_http.create_app()) as client:
        if executor is not None:
            tools.set_injected_executor(executor)
        client.post(
            "/mcp",
            headers=headers,
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2025-06-18",
                    "capabilities": {},
                    "clientInfo": {"name": "t", "version": "1"},
                },
            },
        )
        for i, (name, arguments) in enumerate(calls):
            resp = client.post(
                "/mcp",
                headers=headers,
                json={
                    "jsonrpc": "2.0",
                    "id": 10 + i,
                    "method": "tools/call",
                    "params": {"name": name, "arguments": arguments},
                },
            )
            assert resp.status_code == 200, resp.text
            results.append(resp.json()["result"])
    return results


def _refused(result: dict) -> str:
    """The text of a schema refusal, after checking it is one."""
    assert result["isError"] is True
    text = result["content"][0]["text"]
    assert text.startswith("Input validation error: "), text
    return text


REJECTED = [
    pytest.param(
        "get_datasource_schema",
        {"datasource": PROFILE, "mode": "sumary"},
        {"mode": "sumary"},
        id="enum",
    ),
    pytest.param(
        "get_datasource_schema",
        {"datasource": PROFILE, "area": ["sales"]},
        {"area": ["sales"]},
        id="wrong-type",
    ),
    pytest.param(
        "get_prompt_examples",
        {"datasource": PROFILE, "top_k": "three"},
        {"top_k": "three"},
        id="integer-as-string",
    ),
    # The undeclared key is not recorded: on a core tool only what core declares is (#625).
    pytest.param("list_datasources", {"bogus": 1}, None, id="extra-key"),
    pytest.param("execute_sql", {"datasource": PROFILE}, None, id="missing-required"),
]


@pytest.mark.parametrize("name, arguments, recorded", REJECTED)
def test_a_schema_rejected_call_writes_one_failed_row(served, name, arguments, recorded):  # noqa: F811
    (result,) = _call([(name, arguments)])

    text = _refused(result)
    row = _one(served)
    assert (row["tool_name"], row["success"], row["error_kind"]) == (name, 0, SCHEMA_INVALID)
    assert row["actor"] == ACTOR
    stored = json.loads(row["arguments"]) if row["arguments"] else None
    assert (stored["values"] if stored else None) == recorded
    # The client received the refusal's text, so its size is recorded like any other reply's.
    assert row["result_chars"] == len(text)
    # No statement ran, so nothing points at one.
    assert row["audit_id"] is None and row["row_count"] is None


def test_a_valid_call_still_writes_exactly_one_row(served):  # noqa: F811
    (result,) = _call([("get_datasource_schema", {"datasource": PROFILE, "mode": "index"})])

    assert result["isError"] is False
    row = _one(served)
    assert (row["success"], row["error_kind"]) == (1, None)


def test_rejected_and_valid_calls_each_write_their_own_row(served):  # noqa: F811
    _call(
        [
            ("get_datasource_schema", {"datasource": PROFILE, "mode": "sumary"}),
            ("get_datasource_schema", {"datasource": PROFILE, "mode": "index"}),
        ]
    )

    assert [(r["success"], r["error_kind"]) for r in _rows(served)] == [
        (0, SCHEMA_INVALID),
        (1, None),
    ]


def test_a_rejected_execute_sql_never_reaches_the_executor(served):  # noqa: F811
    """The schema is still a gate in front of the handler: recording the call must not let it run."""
    ran = []

    class _Executor:
        def execute(self, vetted_sql, creds, *, profile):
            ran.append(vetted_sql)
            raise AssertionError("a schema-rejected statement reached the executor")

    (result,) = _call(
        [("execute_sql", {"sql": ["SELECT 1 FROM orders"], "datasource": PROFILE})],
        executor=_Executor(),
    )

    _refused(result)
    assert ran == []
    row = _one(served)
    assert (row["success"], row["error_kind"]) == (0, SCHEMA_INVALID)


def test_an_own_column_value_of_the_wrong_type_is_kept_in_arguments(served):  # noqa: F811
    """`sql` and `user_question` have columns of their own, which hold text. Sent as something
    else, the columns stay NULL and the value is recorded with the other arguments rather than
    dropped, so the row still shows what was sent."""
    _call(
        [
            (
                "execute_sql",
                {"sql": ["SELECT 1"], "datasource": PROFILE, "user_question": {"q": "orders"}},
            )
        ]
    )

    row = _one(served)
    assert (row["sql"], row["user_question"], row["datasource"]) == (None, None, PROFILE)
    assert json.loads(row["arguments"])["values"] == {
        "sql": ["SELECT 1"],
        "user_question": {"q": "orders"},
    }


def test_a_rejected_call_s_arguments_are_bounded(served):  # noqa: F811
    huge = "x" * (tools.AUDIT_ARG_VALUE_MAX_CHARS * 5)
    _call([("get_datasource_schema", {"datasource": PROFILE, "mode": "sumary", "query": huge})])

    stored = json.loads(_one(served)["arguments"])
    assert stored["truncated"] is True
    assert len(stored["values"]["query"]) == tools.AUDIT_ARG_VALUE_MAX_CHARS
    assert stored["values"]["mode"] == "sumary"


def test_a_rejected_call_writes_the_log_line(served, caplog):  # noqa: F811
    import logging

    with caplog.at_level(logging.INFO, logger="mcp_http"):
        _call([("get_datasource_schema", {"datasource": PROFILE, "mode": "sumary"})])

    (line,) = [r.getMessage() for r in caplog.records if "mcp tool call:" in r.getMessage()]
    assert "outcome=refused:schema_invalid" in line


def test_a_hidden_tool_answers_as_absent_even_with_wrong_arguments():
    """A tool this caller cannot see answers `Unknown tool`, whatever arguments it was sent. The
    schema check used to run first, against a tool list shared by every caller, so a tool listed
    once for somebody allowed to see it answered a hidden caller's bad call with a schema error,
    confirming the tool exists."""
    import mcp.types as mt
    import mcp_http

    visible = {"value": True}
    server = mcp_http.build_server(
        {"get_datasource_schema": tools.TOOLS["get_datasource_schema"]},
        visibility=lambda _name: visible["value"],
    )

    async def _run():
        await server.request_handlers[mt.ListToolsRequest](mt.ListToolsRequest(method="tools/list"))
        visible["value"] = False
        request = mt.CallToolRequest(
            method="tools/call",
            params=mt.CallToolRequestParams(
                name="get_datasource_schema", arguments={"mode": "sumary"}
            ),
        )
        return await server.request_handlers[mt.CallToolRequest](request)

    result = asyncio.run(_run()).root
    assert result.isError is True
    assert result.content[0].text == "Unknown tool: get_datasource_schema"
