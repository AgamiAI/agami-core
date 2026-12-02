"""Launch review B2, S2, P3 and Part 2 — what the connector transport says in the server log.

- A call to the removed `select_organization` gets a plain "remove and add Agami again" tool error,
  and a WARNING naming the client, instead of the SDK's bare "Unknown tool".
- A call the org resolver refuses (`org_required`) logs one WARNING line.
- Every tool call logs one INFO line: tool, org, client, outcome, latency. Never arguments.
- A /mcp request the SDK transport rejects with 400 logs why, without any secret.

Needs the [server] extra; skipped cleanly without it.
"""

from __future__ import annotations

import json
import logging
import re
from dataclasses import replace

import pytest

pytest.importorskip("mcp")
pytest.importorskip("starlette")

import mcp_http  # noqa: E402
from ports import Org, OrgRefused  # noqa: E402
from starlette.testclient import TestClient  # noqa: E402

BASE = "https://demo.example.com"
ACME = Org(id="org-acme", name="Acme")
DEMO = Org(id="org-demo", name="Demo")
UA = "openai-mcp/1.0.0 (+https://example.com)"


@pytest.fixture
def base_url(monkeypatch):
    monkeypatch.setenv("PUBLIC_BASE_URL", BASE)
    monkeypatch.delenv("AGAMI_SIGNING_SECRET", raising=False)
    monkeypatch.setattr(mcp_http, "record_tool_call", lambda **kw: None)
    return BASE


class _Principal:
    def __init__(self, subject: str) -> None:
        self.subject = subject
        self.session_id = "one-connector"


class _Auth:
    def validate_token(self, token):
        token = (token or "").strip()
        return _Principal(token) if token else None


class _Resolver:
    REACH = {"both@example.com": [ACME, DEMO], "solo@example.com": [ACME]}

    def resolve_org(self, ctx=None) -> Org:
        return Org(id="request-level")

    def resolve_call_org(self, principal, requested_org_id):
        reach = self.REACH.get(getattr(principal, "subject", None), [])
        if requested_org_id is None:
            if len(reach) == 1:
                return reach[0]
            raise OrgRefused("org_required", "you reach several organizations", "pass org_id")
        for org in reach:
            if org.id == requested_org_id:
                return org
        raise PermissionError("unreachable")


def _probe(handler):
    return {
        "handler": handler,
        "description": "probe",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
    }


def _app(extra_tools, resolver=True):
    adapters = replace(mcp_http.default_adapters(), auth_provider=_Auth())
    if resolver:
        adapters = replace(adapters, org_resolver=_Resolver())
    return mcp_http.create_app(extra_tools=extra_tools, adapters=adapters)


def _headers(bearer: str, **extra) -> dict:
    return {
        "Authorization": f"Bearer {bearer}",
        "Content-Type": "application/json",
        "Accept": "application/json, text/event-stream",
        "User-Agent": UA,
        **extra,
    }


def _post(c, bearer, method, params=None, rid=1, **headers):
    body = {"jsonrpc": "2.0", "id": rid, "method": method}
    if params is not None:
        body["params"] = params
    return c.post("/mcp", headers=_headers(bearer, **headers), json=body)


def _rpc(c, bearer, method, params=None, rid=1):
    r = _post(c, bearer, method, params, rid)
    assert r.status_code == 200, r.text
    return json.loads(re.search(r"\{.*\}", r.text, re.DOTALL).group(0))


def _handshake(c, bearer):
    _rpc(
        c,
        bearer,
        "initialize",
        {
            "protocolVersion": "2025-06-18",
            "capabilities": {},
            "clientInfo": {"name": "t", "version": "1"},
        },
    )


def _call(c, bearer, name, arguments, rid=2):
    return _rpc(c, bearer, "tools/call", {"name": name, "arguments": arguments}, rid=rid)["result"]


def _lines(caplog, prefix: str) -> list[logging.LogRecord]:
    return [r for r in caplog.records if r.name == "mcp_http" and r.getMessage().startswith(prefix)]


# --- B2: the removed tool -------------------------------------------------------------------------


def test_a_call_to_the_removed_select_organization_says_to_reconnect(base_url, caplog):
    with caplog.at_level(logging.INFO, logger="mcp_http"):
        with TestClient(_app({"probe": _probe(lambda a: "{}")})) as c:
            _handshake(c, "both@example.com")
            result = _call(c, "both@example.com", "select_organization", {"org_id": "org-acme"})

    assert result["isError"] is True
    assert result["content"][0]["text"] == mcp_http.STALE_CONNECTION_MESSAGE
    assert "Remove Agami from your apps and add it again" in mcp_http.STALE_CONNECTION_MESSAGE
    warned = _lines(caplog, "call to removed tool")
    assert len(warned) == 1 and warned[0].levelno == logging.WARNING
    assert "openai-mcp/1.0.0" in warned[0].getMessage()
    assert "example.com)" not in warned[0].getMessage(), "only the UA's product token is kept"
    (info,) = _lines(caplog, "mcp tool call:")
    assert "outcome=unknown_tool" in info.getMessage()


def test_any_other_unknown_tool_still_reads_unknown(base_url):
    with TestClient(_app({"probe": _probe(lambda a: "{}")})) as c:
        _handshake(c, "solo@example.com")
        result = _call(c, "solo@example.com", "no_such_tool", {})
    assert result["isError"] is True
    assert result["content"][0]["text"] == "Unknown tool: no_such_tool"


def test_select_organization_is_not_served_as_a_tool(base_url):
    """The compatibility tool would bring back one org shared by every chat — not reintroduced."""
    with TestClient(_app({"probe": _probe(lambda a: "{}")})) as c:
        _handshake(c, "solo@example.com")
        names = [
            t["name"]
            for t in _rpc(c, "solo@example.com", "tools/list", {}, rid=3)["result"]["tools"]
        ]
    assert "select_organization" not in names


# --- S2: the org_required refusal -----------------------------------------------------------------


def test_an_org_required_refusal_logs_one_warning(base_url, caplog):
    with caplog.at_level(logging.INFO, logger="mcp_http"):
        with TestClient(_app({"probe": _probe(lambda a: "{}")})) as c:
            _handshake(c, "both@example.com")
            body = json.loads(_call(c, "both@example.com", "probe", {})["content"][0]["text"])

    assert body["refusal"]["rule"] == "org_required"
    (warned,) = _lines(caplog, "tool call refused placement")
    assert warned.levelno == logging.WARNING
    assert "rule=org_required" in warned.getMessage()
    assert "org_id_sent=False" in warned.getMessage()
    (info,) = _lines(caplog, "mcp tool call:")
    assert "org=unplaced" in info.getMessage()
    assert "outcome=refused:org_required" in info.getMessage()


# --- Part 2: one INFO line per call ---------------------------------------------------------------


def test_every_call_logs_tool_org_client_outcome_and_latency(base_url, caplog):
    secret = "an argument value that must never reach the log"
    probe = _probe(lambda a: json.dumps({"ok": True}))
    probe["inputSchema"] = {**probe["inputSchema"], "properties": {"note": {"type": "string"}}}
    with caplog.at_level(logging.INFO, logger="mcp_http"):
        with TestClient(_app({"probe": probe})) as c:
            _handshake(c, "both@example.com")
            _call(c, "both@example.com", "probe", {"org_id": "org-demo", "note": secret})

    (line,) = _lines(caplog, "mcp tool call:")
    text = line.getMessage()
    assert line.levelno == logging.INFO
    assert "tool='probe'" in text and "org=org-demo" in text
    assert "client='openai-mcp/1.0.0'" in text
    assert "outcome=ok" in text
    assert re.search(r"latency_ms=\d+", text)
    assert secret not in caplog.text


@pytest.mark.parametrize(
    ("body", "outcome"),
    [
        ({"status": "refused", "refusal": {"rule": "column_scope"}}, "refused:column_scope"),
        ({"status": "failed", "failure": {"kind": "timeout"}}, "failed:timeout"),
        ({"error": {"kind": "not_found"}}, "failed:not_found"),
        (
            {"status": "refused", "refusal": {"rule": "x\nmcp tool call: forged"}},
            "refused:xmcptoolcallforged",
        ),
    ],
)
def test_the_outcome_is_read_from_the_body(base_url, caplog, body, outcome):
    with caplog.at_level(logging.INFO, logger="mcp_http"):
        with TestClient(_app({"probe": _probe(lambda a: json.dumps(body))}, resolver=False)) as c:
            _handshake(c, "solo@example.com")
            _call(c, "solo@example.com", "probe", {})
    (line,) = _lines(caplog, "mcp tool call:")
    assert f"outcome={outcome} " in line.getMessage()


def test_a_handler_that_raises_logs_exception(base_url, caplog):
    def boom(_args):
        raise RuntimeError("handler broke")

    with caplog.at_level(logging.INFO, logger="mcp_http"):
        with TestClient(_app({"probe": _probe(boom)}, resolver=False)) as c:
            _handshake(c, "solo@example.com")
            _call(c, "solo@example.com", "probe", {})
    (line,) = _lines(caplog, "mcp tool call:")
    assert "outcome=exception" in line.getMessage()


# --- P3: why a /mcp request was rejected ----------------------------------------------------------


def test_an_unsupported_protocol_version_is_logged_with_its_reason(base_url, caplog):
    with caplog.at_level(logging.WARNING, logger="mcp_http"):
        with TestClient(_app({"probe": _probe(lambda a: "{}")})) as c:
            r = _post(
                c,
                "solo@example.com",
                "tools/list",
                {},
                rid=5,
                **{"MCP-Protocol-Version": "2099-01-01"},
            )
    assert r.status_code == 400
    (line,) = _lines(caplog, "mcp request rejected")
    text = line.getMessage()
    assert "status=400" in text and "reason=unsupported_protocol_version" in text
    assert "protocol_version='2099-01-01'" in text
    assert "solo@example.com" not in text, "never the bearer"


def test_a_successful_request_logs_no_rejection(base_url, caplog):
    with caplog.at_level(logging.WARNING, logger="mcp_http"):
        with TestClient(_app({"probe": _probe(lambda a: "{}")})) as c:
            _handshake(c, "solo@example.com")
    assert _lines(caplog, "mcp request rejected") == []


@pytest.mark.parametrize(
    ("message", "reason"),
    [
        ("Bad Request: Missing session ID", "missing_session_id"),
        ("Not Found: Invalid or expired session ID", "unknown_session"),
        ("Parse error: Expecting value", "parse_error"),
        ("Validation error: something quoting the request", "invalid_message"),
        ("Something new", "other"),
    ],
)
def test_rejection_reasons_are_classified_not_copied(message, reason):
    body = json.dumps({"jsonrpc": "2.0", "id": "x", "error": {"code": -1, "message": message}})
    assert mcp_http._rejection_reason(body.encode()) == reason
    assert mcp_http._rejection_reason(b"not json") == "other"
