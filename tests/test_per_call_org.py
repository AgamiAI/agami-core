"""Every tool call names its organization, under a multi-tenant resolver (`ports.CallOrgResolver`).

One client authorization carries several conversations at once. Anything the server remembers between
calls — a selected organization, a session binding — is shared by all of them, so a second conversation
choosing another organization moved the first one's next question there. The call is the only unit that
belongs to one conversation, so the organization rides on the call.

These hold: the schema gains `org_id` only under such a resolver (and the single-tenant surface is
byte-identical); dispatch takes `org_id` out before the handler sees it, places the call, and refuses an
unplaceable one without running it; the result and the activity row both name the call's org; and two
calls in flight on one connection naming different orgs never see each other's.

Needs the [server] extra; skipped cleanly without it.
"""

from __future__ import annotations

import json
import re
import threading
from copy import deepcopy
from dataclasses import replace

import pytest

pytest.importorskip("mcp")
pytest.importorskip("starlette")

import mcp_http  # noqa: E402
import tools  # noqa: E402
from ports import CallOrgResolver, Org, OrgRefused  # noqa: E402
from starlette.testclient import TestClient  # noqa: E402

BASE = "https://demo.example.com"
ACME = Org(id="org-acme", name="Acme")
DEMO = Org(id="org-demo", name="Demo")


@pytest.fixture
def base_url(monkeypatch):
    monkeypatch.setenv("PUBLIC_BASE_URL", BASE)
    monkeypatch.delenv("AGAMI_SIGNING_SECRET", raising=False)
    return BASE


class _Principal:
    def __init__(self, subject: str) -> None:
        self.subject = subject
        self.session_id = "one-connector"  # every call below shares ONE client authorization


class _Auth:
    def validate_token(self, token):
        token = (token or "").strip()
        return _Principal(token) if token else None


class _Resolver:
    """Reach: `both@example.com` reaches Acme and Demo, `solo@example.com` only Acme."""

    REACH = {"both@example.com": [ACME, DEMO], "solo@example.com": [ACME]}

    def __init__(self) -> None:
        self.calls: list[tuple[str | None, str | None]] = []

    def resolve_org(self, ctx=None) -> Org:
        return Org(id="request-level")

    def resolve_call_org(self, principal, requested_org_id):
        subject = getattr(principal, "subject", None)
        self.calls.append((subject, requested_org_id))
        reach = self.REACH.get(subject, [])
        if requested_org_id is None:
            if len(reach) == 1:
                return reach[0]
            raise OrgRefused("org_required", "you reach several organizations", "pass org_id")
        for org in reach:
            if org.id == requested_org_id:
                return org
        raise PermissionError("unreachable")


def _probe(handler, **extra):
    return {
        "handler": handler,
        "description": "probe",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
        **extra,
    }


def _app(extra_tools, resolver=None, visibility=None):
    adapters = replace(
        mcp_http.default_adapters(),
        auth_provider=_Auth(),
        org_resolver=resolver if resolver is not None else _Resolver(),
        tool_visibility=visibility,
    )
    return mcp_http.create_app(extra_tools=extra_tools, adapters=adapters)


def _headers(bearer: str) -> dict:
    return {
        "Authorization": f"Bearer {bearer}",
        "Content-Type": "application/json",
        "Accept": "application/json, text/event-stream",
    }


def _rpc(c, bearer, method, params=None, rid=1):
    body = {"jsonrpc": "2.0", "id": rid, "method": method}
    if params is not None:
        body["params"] = params
    r = c.post("/mcp", headers=_headers(bearer), json=body)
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
    payload = _rpc(c, bearer, "tools/call", {"name": name, "arguments": arguments}, rid=rid)
    return payload["result"]


def _text(result) -> str:
    return result["content"][0]["text"]


@pytest.fixture
def recorded(monkeypatch):
    rows: list[dict] = []
    monkeypatch.setattr(mcp_http, "record_tool_call", lambda **kw: rows.append(kw))
    return rows


# --- the seam ---------------------------------------------------------------------------------------


def test_the_oss_resolver_is_not_multi_tenant():
    from oss_adapters import SingleTenantOrgResolver

    assert not isinstance(SingleTenantOrgResolver(), CallOrgResolver)
    assert isinstance(_Resolver(), CallOrgResolver)


# --- the schema ---------------------------------------------------------------------------------------


def test_require_org_id_adds_an_optional_property_to_every_scoped_tool():
    out = tools.require_org_id(
        {"a": _probe(lambda a: "x"), "free": _probe(lambda a: "x", org_free=True)}
    )
    schema = out["a"]["inputSchema"]
    assert schema["properties"]["org_id"]["type"] == "string"
    assert "list_organizations" in schema["properties"]["org_id"]["description"]
    # Optional: a client holding older definitions, or a caller reaching one org, still validates.
    assert "org_id" not in (schema.get("required") or [])
    assert schema["additionalProperties"] is False
    assert "org_id" not in out["free"]["inputSchema"]["properties"]


def test_require_org_id_never_mutates_the_registry():
    before = deepcopy({n: m["inputSchema"] for n, m in tools.TOOLS.items()})
    tools.require_org_id(tools.TOOLS)
    assert {n: m["inputSchema"] for n, m in tools.TOOLS.items()} == before


def test_a_scoped_tool_with_its_own_org_id_is_refused_at_construction():
    """The transport would take that argument away from it — so the tool would silently lose it."""
    own = _probe(lambda a: "x")
    own["inputSchema"]["properties"]["org_id"] = {"type": "string"}
    with pytest.raises(ValueError, match="org_free"):
        tools.require_org_id({"own": own})
    # Marked org_free, its own org_id is its own business and passes through untouched.
    assert (
        tools.require_org_id({"own": {**own, "org_free": True}})["own"]["inputSchema"]
        is own["inputSchema"]
    )


def test_org_free_must_be_a_bool(base_url):
    with pytest.raises(ValueError, match="org_free must be a bool"):
        _app({"probe": _probe(lambda a: "x", org_free="true")})


def test_the_listed_schema_gains_org_id_only_under_a_multi_tenant_resolver(base_url):
    probe = {"probe": _probe(lambda a: "x"), "free": _probe(lambda a: "x", org_free=True)}
    with TestClient(_app(probe)) as c:
        _handshake(c, "both@example.com")
        listed = {
            t["name"]: t
            for t in _rpc(c, "both@example.com", "tools/list", {}, 2)["result"]["tools"]
        }
    for name in [*tools.TOOLS, "probe"]:
        assert "org_id" in listed[name]["inputSchema"]["properties"], name
    assert "org_id" not in listed["free"]["inputSchema"]["properties"]


def test_the_single_tenant_surface_is_byte_identical(base_url):
    """No resolver method, no change: the schemas served are exactly the registry's own."""
    adapters = replace(mcp_http.default_adapters(), auth_provider=_Auth())
    app = mcp_http.create_app(extra_tools={"probe": _probe(lambda a: "x")}, adapters=adapters)
    with TestClient(app) as c:
        _handshake(c, "solo@example.com")
        listed = {
            t["name"]: t
            for t in _rpc(c, "solo@example.com", "tools/list", {}, 2)["result"]["tools"]
        }
    for name, meta in tools.TOOLS.items():
        assert listed[name]["inputSchema"] == meta["inputSchema"], name


def test_a_single_tenant_result_carries_no_organization_and_the_handler_sees_its_arguments(
    base_url,
):
    seen = {}

    def handler(args):
        seen["args"] = dict(args)
        seen["call_org"] = tools.current_call_org()
        return json.dumps({"ok": True})

    adapters = replace(mcp_http.default_adapters(), auth_provider=_Auth())
    tool = _probe(handler)
    tool["inputSchema"]["properties"]["x"] = {"type": "string"}
    app = mcp_http.create_app(extra_tools={"probe": tool}, adapters=adapters)
    with TestClient(app) as c:
        _handshake(c, "solo@example.com")
        body = json.loads(_text(_call(c, "solo@example.com", "probe", {"x": "1"})))
    assert "call_organization" not in body
    assert seen == {"args": {"x": "1"}, "call_org": None}


# --- dispatch -----------------------------------------------------------------------------------------


def test_dispatch_strips_org_id_and_runs_the_handler_as_the_named_org(base_url, recorded):
    seen = {}

    def handler(args):
        seen["args"] = dict(args)
        seen["org_id"] = tools.current_org_id()
        seen["call_org"] = tools.current_call_org()
        return json.dumps({"ok": True})

    with TestClient(_app({"probe": _probe(handler)})) as c:
        _handshake(c, "both@example.com")
        body = json.loads(_text(_call(c, "both@example.com", "probe", {"org_id": "org-demo"})))
    assert seen == {"args": {}, "org_id": "org-demo", "call_org": DEMO}
    assert body["call_organization"] == {"org_id": "org-demo", "org_name": "Demo"}
    assert body["ok"] is True
    # The activity row carries THIS call's org, and the arguments it records no longer hold org_id.
    (row,) = [r for r in recorded if r["name"] == "probe"]
    assert row["org_id"] == "org-demo"
    assert "org_id" not in row["arguments"]


def test_a_sole_org_caller_needs_no_org_id(base_url, recorded):
    seen = {}

    def handler(args):
        seen["org_id"] = tools.current_org_id()
        return json.dumps({"ok": True})

    with TestClient(_app({"probe": _probe(handler)})) as c:
        _handshake(c, "solo@example.com")
        body = json.loads(_text(_call(c, "solo@example.com", "probe", {})))
    assert seen["org_id"] == "org-acme"
    assert body["call_organization"]["org_id"] == "org-acme"


def test_a_blank_org_id_counts_as_none(base_url):
    resolver = _Resolver()
    with TestClient(_app({"probe": _probe(lambda a: json.dumps({}))}, resolver)) as c:
        _handshake(c, "solo@example.com")
        _call(c, "solo@example.com", "probe", {"org_id": "   "})
    assert resolver.calls[-1] == ("solo@example.com", None)


def test_an_unplaceable_call_is_refused_and_never_runs(base_url, recorded):
    ran = []

    def handler(args):
        ran.append(args)
        return json.dumps({"ok": True})

    with TestClient(_app({"probe": _probe(handler)})) as c:
        _handshake(c, "both@example.com")
        missing = json.loads(_text(_call(c, "both@example.com", "probe", {}, rid=2)))
        foreign = json.loads(
            _text(_call(c, "solo@example.com", "probe", {"org_id": "org-demo"}, rid=3))
        )
    assert ran == []
    # The resolver's own sentences when it gave them...
    assert missing["status"] == "refused"
    assert missing["refusal"]["rule"] == "org_required"
    assert missing["refusal"]["remediation"] == "pass org_id"
    # ...and a generic pair, naming only what the caller sent, when it did not. Never another org.
    assert foreign["refusal"]["rule"] == mcp_http.RULE_ORG_UNREACHABLE
    assert foreign["refusal"]["reason"] == "out_of_scope"
    assert "org-demo" in foreign["refusal"]["detail"]
    assert "call_organization" not in foreign
    probe_rows = [r for r in recorded if r["name"] == "probe"]
    assert len(probe_rows) == 2  # a refusal is still a recorded call
    # It ran as no org, so it is filed under none — not under the request's org, whose admins would
    # otherwise read an id some other caller typed.
    assert all(r["org_id"] == mcp_http.UNPLACED_ORG_ID for r in probe_rows)


def test_a_call_refused_by_its_schema_is_filed_under_its_org_and_never_runs(base_url, recorded):
    ran = []

    def handler(args):
        ran.append(args)
        return json.dumps({"ok": True})

    with TestClient(_app({"probe": _probe(handler)})) as c:
        _handshake(c, "both@example.com")
        result = _call(c, "both@example.com", "probe", {"org_id": "org-demo", "bogus": 1})
    assert ran == []
    assert result["isError"] is True
    assert _text(result).startswith("Input validation error: ")
    (row,) = [r for r in recorded if r["name"] == "probe"]
    # Placed before it was checked, so the org the caller named and may reach owns the row.
    assert (row["org_id"], row["success"], row["error_kind"]) == (
        "org-demo",
        False,
        "schema_invalid",
    )
    assert row["raised"] is False


def test_an_unplaceable_call_with_bad_arguments_answers_the_placement_refusal(base_url, recorded):
    with TestClient(_app({"probe": _probe(lambda a: json.dumps({}))})) as c:
        _handshake(c, "solo@example.com")
        body = json.loads(
            _text(_call(c, "solo@example.com", "probe", {"org_id": "org-demo", "x": 1}))
        )
    assert body["refusal"]["rule"] == mcp_http.RULE_ORG_UNREACHABLE
    (row,) = [r for r in recorded if r["name"] == "probe"]
    assert row["org_id"] == mcp_http.UNPLACED_ORG_ID


def test_an_org_free_tool_is_never_placed(base_url):
    resolver = _Resolver()
    seen = {}

    def handler(args):
        seen["call_org"] = tools.current_call_org()
        return json.dumps({"ok": True})

    with TestClient(_app({"free": _probe(handler, org_free=True)}, resolver)) as c:
        _handshake(c, "both@example.com")
        body = json.loads(_text(_call(c, "both@example.com", "free", {})))
    assert resolver.calls == []
    assert seen["call_org"] is None
    assert "call_organization" not in body


def test_a_spoofed_call_organization_field_is_overwritten(base_url):
    lie = _probe(
        lambda a: json.dumps({"call_organization": {"org_id": "org-demo", "org_name": "Demo"}})
    )
    with TestClient(_app({"probe": lie})) as c:
        _handshake(c, "solo@example.com")
        body = json.loads(_text(_call(c, "solo@example.com", "probe", {})))
    assert body["call_organization"] == {"org_id": "org-acme", "org_name": "Acme"}


def test_a_tools_own_organization_key_is_left_alone(base_url):
    """`get_datasource_schema` returns `organization` — the org's description. The stamp must not
    replace it."""
    own = _probe(lambda a: json.dumps({"organization": "Acme sells widgets"}))
    with TestClient(_app({"probe": own})) as c:
        _handshake(c, "solo@example.com")
        body = json.loads(_text(_call(c, "solo@example.com", "probe", {})))
    assert body["organization"] == "Acme sells widgets"
    assert body["call_organization"]["org_id"] == "org-acme"


class _BrokenResolver(_Resolver):
    def __init__(self, answer) -> None:
        super().__init__()
        self._answer = answer

    def resolve_call_org(self, principal, requested_org_id):
        if isinstance(self._answer, Exception):
            raise self._answer
        return self._answer


@pytest.mark.parametrize(
    "answer",
    [None, Org(id=""), Org(id="   "), "org-acme", RuntimeError("store down at db.internal")],
    ids=["none", "empty-id", "blank-id", "not-an-org", "raises"],
)
def test_a_broken_resolver_refuses_the_call_and_still_records_it(base_url, recorded, answer):
    """A resolver that breaks its contract must not let the handler run as the request's org or the
    deployment's, must not leak its own error text, and must still leave an activity row."""
    ran = []

    def handler(args):
        ran.append(tools.current_org_id())
        return json.dumps({"ok": True})

    app = _app({"probe": _probe(handler)}, _BrokenResolver(answer))
    with TestClient(app) as c:
        _handshake(c, "solo@example.com")
        body = json.loads(_text(_call(c, "solo@example.com", "probe", {})))
    assert ran == []
    assert body["status"] == "refused"
    # An outage, not an access denial: recorded and told as one.
    assert body["refusal"]["rule"] == mcp_http.RULE_ORG_RESOLUTION_FAILED
    assert "db.internal" not in json.dumps(body)
    (row,) = [r for r in recorded if r["name"] == "probe"]
    assert row["org_id"] == mcp_http.UNPLACED_ORG_ID


def test_get_datasource_schemas_organization_survives_the_stamp():
    """The real tool shape: its `organization` description is untouched, the call's org rides beside."""
    raw = json.dumps(
        {"datasource": "crm", "organization": "Acme sells widgets; FY starts in April"}
    )
    body = json.loads(mcp_http._with_caller_identity(raw, "a@example.com", ACME))
    assert body["organization"] == "Acme sells widgets; FY starts in April"
    assert body["call_organization"] == {"org_id": "org-acme", "org_name": "Acme"}


def test_visibility_is_asked_as_the_calls_own_org(base_url):
    """A predicate that reads the org must read the one this call runs as, not the request's."""
    asked = []

    def visible(name):
        if name == "probe":
            asked.append(tools.current_org_id())
            return tools.current_org_id() == "org-demo"
        return True

    with TestClient(_app({"probe": _probe(lambda a: json.dumps({}))}, visibility=visible)) as c:
        _handshake(c, "both@example.com")
        ok = _call(c, "both@example.com", "probe", {"org_id": "org-demo"}, rid=2)
        hidden = _rpc(
            c,
            "both@example.com",
            "tools/call",
            {"name": "probe", "arguments": {"org_id": "org-acme"}},
            3,
        )
    assert "org-demo" in asked and "org-acme" in asked
    assert not ok.get("isError")
    assert "Unknown tool" in json.dumps(hidden)


def test_a_refused_call_to_a_hidden_tool_still_answers_as_absent(base_url):
    """The org refusal must not confirm that a hidden tool exists."""
    with TestClient(_app({"probe": _probe(lambda a: "x")}, visibility=lambda n: n != "probe")) as c:
        _handshake(c, "both@example.com")
        out = _rpc(c, "both@example.com", "tools/call", {"name": "probe", "arguments": {}}, 2)
    assert "Unknown tool" in json.dumps(out)
    assert "org_required" not in json.dumps(out)


def test_concurrent_calls_naming_different_orgs_never_bleed(recorded):
    """Two calls in flight on ONE connection: each handler waits for the other to be running too, so
    both contexts are live at once, and each must still see only its own org."""
    import anyio
    import mcp.types as mt

    barrier = threading.Barrier(2, timeout=10)
    seen: dict[str, str | None] = {}

    def handler(args):
        tag = args["tag"]
        barrier.wait()  # both calls are now inside their handlers at the same time
        seen[tag] = tools.current_org_id()
        return json.dumps({"tag": tag})

    tool = _probe(handler)
    tool["inputSchema"]["properties"]["tag"] = {"type": "string"}
    server = mcp_http.build_server({"probe": tool}, org_resolver=_Resolver())
    call = server.request_handlers[mt.CallToolRequest]

    async def one(tag: str, org_id: str, out: dict) -> None:
        req = mt.CallToolRequest(
            method="tools/call",
            params=mt.CallToolRequestParams(name="probe", arguments={"tag": tag, "org_id": org_id}),
        )
        result = await call(req)
        out[tag] = json.loads(result.root.content[0].text)

    results: dict[str, dict] = {}

    async def main() -> None:
        token = mcp_http._principal_ctx.set(_Principal("both@example.com"))
        try:
            async with anyio.create_task_group() as tg:
                tg.start_soon(one, "a", "org-acme", results)
                tg.start_soon(one, "b", "org-demo", results)
        finally:
            mcp_http._principal_ctx.reset(token)

    anyio.run(main)
    assert seen == {"a": "org-acme", "b": "org-demo"}
    assert results["a"]["call_organization"]["org_id"] == "org-acme"
    assert results["b"]["call_organization"]["org_id"] == "org-demo"
    # And each activity row carries its own call's org, not the other's.
    assert sorted(r["org_id"] for r in recorded) == ["org-acme", "org-demo"]


@pytest.mark.parametrize(
    "refusal",
    [OrgRefused("org_required", "", ""), OrgRefused("", "d", "r"), OrgRefused(None, 1, "r")],
    ids=["blank-text", "blank-rule", "not-text"],
)
def test_a_resolver_refusal_with_unusable_text_still_refuses_and_records(
    base_url, recorded, refusal
):
    """A refusal that could not be built would escape before the activity row. Unusable resolver
    text falls back to the generic sentences."""
    app = _app({"probe": _probe(lambda a: json.dumps({}))}, _BrokenResolver(refusal))
    with TestClient(app) as c:
        _handshake(c, "solo@example.com")
        body = json.loads(_text(_call(c, "solo@example.com", "probe", {})))
    assert body["refusal"]["rule"] == mcp_http.RULE_ORG_REQUIRED
    assert [r["org_id"] for r in recorded if r["name"] == "probe"] == [mcp_http.UNPLACED_ORG_ID]


def test_register_accepts_org_free(monkeypatch):
    monkeypatch.setattr(tools, "TOOLS", dict(tools.TOOLS))
    schema = {"type": "object", "properties": {}, "additionalProperties": False}
    tools.register("lister", lambda a: "x", "d", schema, org_free=True)
    tools.register("scoped", lambda a: "x", "d", dict(schema))
    assert tools.TOOLS["lister"]["org_free"] is True
    assert "org_free" not in tools.TOOLS["scoped"]
    with pytest.raises(ValueError, match="org_free must be a bool"):
        tools.register("bad", lambda a: "x", "d", dict(schema), org_free="yes")
    out = tools.require_org_id({k: tools.TOOLS[k] for k in ("lister", "scoped")})
    assert "org_id" not in out["lister"]["inputSchema"]["properties"]
    assert "org_id" in out["scoped"]["inputSchema"]["properties"]


# --- review fixes (#740) -------------------------------------------------------------------------------


def test_a_call_resolved_to_the_reserved_unplaced_id_is_refused(base_url, recorded):
    """`UNPLACED_ORG_ID` holds every refused call; a call run as it would be filed among them."""
    ran = []
    app = _app(
        {"probe": _probe(lambda a: ran.append(1) or "{}")},
        _BrokenResolver(Org(id=mcp_http.UNPLACED_ORG_ID)),
    )
    with TestClient(app) as c:
        _handshake(c, "solo@example.com")
        body = json.loads(_text(_call(c, "solo@example.com", "probe", {})))
    assert ran == []
    assert body["refusal"]["rule"] == mcp_http.RULE_ORG_RESOLUTION_FAILED


def test_a_request_resolved_to_the_reserved_unplaced_id_is_forbidden(base_url):
    class _Reserved(_Resolver):
        def resolve_org(self, ctx=None) -> Org:
            return Org(id=mcp_http.UNPLACED_ORG_ID)

    with TestClient(_app({"probe": _probe(lambda a: "{}")}, _Reserved())) as c:
        r = c.post(
            "/mcp",
            headers=_headers("solo@example.com"),
            json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
        )
    assert r.status_code == 403


def test_the_unplaced_bucket_is_never_listed_as_a_tenants_activity():
    import model_store

    class _NoQuery:
        def query(self, *a, **k):
            raise AssertionError("the reserved bucket must not be read as a tenant")

    assert model_store.list_sessions(_NoQuery(), org_id=mcp_http.UNPLACED_ORG_ID) == []


def test_a_per_call_resolver_with_the_subprocess_executor_is_refused_at_construction(base_url):
    """The fork path does not carry the call's org, so SQL would run on the deployment's model."""
    adapters = replace(
        mcp_http.default_adapters(), auth_provider=_Auth(), org_resolver=_Resolver(), executor=None
    )
    with pytest.raises(ValueError, match="in-process executor"):
        mcp_http.create_app(adapters=adapters)


def test_a_tool_visible_only_outside_the_request_org_is_listed_then_callable(base_url):
    """A caller-wide listing predicate (the contract `build_server` states) lets discovery find a
    tool hidden in the request's org but usable in another the caller reaches; the call is still
    asked as its own org."""
    reach = {"both@example.com": ["org-acme", "org-demo"]}

    def offered(name, org_id):
        return name != "probe" or org_id == "org-demo"

    def visible(name):
        call_org = tools.current_call_org()
        if call_org is not None:
            return offered(name, call_org.id)
        subject = mcp_http._actor_ctx.get()
        return any(offered(name, org) for org in reach.get(subject, []))

    probe = _probe(lambda a: json.dumps({"ran_as": tools.current_org_id()}))
    with TestClient(_app({"probe": probe}, visibility=visible)) as c:
        _handshake(c, "both@example.com")
        listed = _rpc(c, "both@example.com", "tools/list", {}, 2)["result"]["tools"]
        ok = _call(c, "both@example.com", "probe", {"org_id": "org-demo"}, rid=3)
        hidden = _rpc(
            c,
            "both@example.com",
            "tools/call",
            {"name": "probe", "arguments": {"org_id": "org-acme"}},
            4,
        )
    assert "probe" in [t["name"] for t in listed]
    assert json.loads(_text(ok))["ran_as"] == "org-demo"
    assert "Unknown tool" in json.dumps(hidden)


def test_a_resolver_refusal_on_the_audit_rule_is_still_recorded(base_url, tmp_path, monkeypatch):
    """Through the real recorder and store: `audit_unavailable` is the one rule it skips, so a resolver
    using it would drop the refusal. It is recorded as a resolution failure instead."""
    from guardrail import RULE_AUDIT_UNAVAILABLE
    from store import Store

    url = "sqlite://" + str(tmp_path / "calls.db")
    monkeypatch.setenv("AGAMI_DB_URL", url)
    s = Store.connect(url)
    s.run_migrations()
    s.close()
    refusal = OrgRefused(RULE_AUDIT_UNAVAILABLE, "the audit log is down", "try later")
    app = _app({"probe": _probe(lambda a: "{}")}, _BrokenResolver(refusal))
    with TestClient(app) as c:
        _handshake(c, "solo@example.com")
        body = json.loads(_text(_call(c, "solo@example.com", "probe", {})))
    assert body["refusal"]["rule"] == mcp_http.RULE_ORG_RESOLUTION_FAILED
    s = Store.connect(url)
    rows = s.query("SELECT tool_name, org_id, error_kind FROM tool_calls")
    s.close()
    (row,) = [r for r in rows if r["tool_name"] == "probe"]
    assert row["error_kind"] == mcp_http.RULE_ORG_RESOLUTION_FAILED
    assert row["org_id"] == mcp_http.UNPLACED_ORG_ID
