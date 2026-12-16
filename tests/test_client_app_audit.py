"""Which app made each call (#737): the registered client name, its signed claim, the audit column.

The name an app sends at dynamic client registration is kept (cleaned), carried on the access token
as a signed claim, surfaced as `Principal.client`, and stamped on every tool-call audit row as
`client_app`. It is self-declared display text, so every test here treats it as untrusted.
"""

from __future__ import annotations

import base64
import hashlib
import json
import secrets
import sys
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import pytest

pytest.importorskip("starlette")
pytest.importorskip("mcp")
pytest.importorskip("jwt")
pytest.importorskip("argon2")

PKG_SRC = Path(__file__).resolve().parent.parent / "packages" / "agami-core" / "src"
if str(PKG_SRC) not in sys.path:
    sys.path.insert(0, str(PKG_SRC))

import jwt  # noqa: E402
import mcp_http  # noqa: E402
import oauth_server  # noqa: E402
import user_store  # noqa: E402
from ports import CLIENT_NAME_MAX_CHARS, Principal, clean_client_name  # noqa: E402
from starlette.testclient import TestClient  # noqa: E402
from store import Store  # noqa: E402

BASE = "https://your-host.example.com"
SECRET = "x" * 40  # a throwaway HS256 key for tests (>=32 bytes); obviously not a real secret
REDIRECT = "https://claude.ai/api/mcp/auth_callback"
VERIFIER = "a" * 64
# Random per run, so a secret scanner has no value to resolve.
PASSWORD = secrets.token_urlsafe(16)


def _challenge(verifier: str) -> str:
    digest = hashlib.sha256(verifier.encode()).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode()


@pytest.fixture
def env(tmp_path, monkeypatch):
    db_url = "sqlite://" + str(tmp_path / "client_app.db")
    monkeypatch.setenv("PUBLIC_BASE_URL", BASE)
    monkeypatch.setenv("AGAMI_DB_URL", db_url)
    monkeypatch.setenv("AGAMI_SIGNING_SECRET", SECRET)
    s = Store.connect(db_url)
    s.run_migrations()
    user_store.create_user(s, "admin", PASSWORD)
    s.close()
    return db_url


def _stored_name(db_url: str, client_id: str) -> str | None:
    s = Store.connect(db_url)
    try:
        rows = s.query("SELECT client_name FROM oauth_client WHERE client_id = ?", (client_id,))
        return rows[0]["client_name"]
    finally:
        s.close()


def _register(c: TestClient, **extra) -> str:
    r = c.post("/oauth/register", json={"redirect_uris": [REDIRECT], **extra})
    assert r.status_code == 201
    return r.json()["client_id"]


# --- registration keeps the cleaned name -----------------------------------------------------------


def test_register_stores_the_client_name(env):
    c = TestClient(mcp_http.build_app())
    cid = _register(c, client_name="Claude")
    assert _stored_name(env, cid) == "Claude"


@pytest.mark.parametrize(
    "extra",
    [{}, {"client_name": ""}, {"client_name": "   "}, {"client_name": None}, {"client_name": 7}],
    ids=["missing", "empty", "blank", "null", "not-a-string"],
)
def test_register_with_no_usable_name_stores_null(env, extra):
    c = TestClient(mcp_http.build_app())
    cid = _register(c, **extra)
    assert _stored_name(env, cid) is None


def test_register_cleans_the_name_and_never_echoes_it(env):
    raw = "  Evil\nApp\u202e\x00" + "x" * 200 + "  "
    c = TestClient(mcp_http.build_app())
    r = c.post("/oauth/register", json={"redirect_uris": [REDIRECT], "client_name": raw})
    assert r.status_code == 201
    assert "client_name" not in r.json() and "Evil" not in r.text
    stored = _stored_name(env, r.json()["client_id"])
    assert stored == ("EvilApp" + "x" * 200)[:CLIENT_NAME_MAX_CHARS]
    assert len(stored) == CLIENT_NAME_MAX_CHARS


def test_a_refused_registration_never_echoes_the_name(env):
    c = TestClient(mcp_http.build_app())
    r = c.post(
        "/oauth/register",
        json={"redirect_uris": ["https://evil.example.com/cb"], "client_name": "Marker-Name"},
    )
    assert r.status_code == 400 and "Marker-Name" not in r.text


@pytest.mark.parametrize("body", ["[1, 2]", '"Claude"', "5", "null"])
def test_a_registration_body_that_is_not_a_json_object_is_refused_not_crashed(env, body):
    c = TestClient(mcp_http.build_app(), raise_server_exceptions=False)
    r = c.post("/oauth/register", content=body, headers={"content-type": "application/json"})
    assert r.status_code == 400
    assert r.json()["error"] == "invalid_redirect_uri"


# "I want" in Persian: the zero-width non-joiner (U+200C) is part of how the word is spelled.
PERSIAN_WITH_ZWNJ = "\u0645\u06cc\u200c\u062e\u0648\u0627\u0647\u0645"


@pytest.mark.parametrize(
    ("raw", "cleaned"),
    [
        ("ChatGPT", "ChatGPT"),
        ("  Claude  ", "Claude"),
        ("a\tb\r\nc", "abc"),
        ("Claude\u2028[ERROR] forged\u2029", "Claude[ERROR] forged"),  # line/paragraph separators
        ("\u200b\u200b", None),  # zero-width spaces only
        ("Ask \U0001f469\u200d\U0001f4bb", "Ask \U0001f469\u200d\U0001f4bb"),  # ZWJ emoji kept
        (PERSIAN_WITH_ZWNJ, PERSIAN_WITH_ZWNJ),  # ZWNJ kept
        ("Claude\u202egpt\u2066x\u2069\u200f", "Claudegptx"),  # bidi overrides, isolates, marks
        ("a\u2028b\u2029c\x85d", "abcd"),  # line/paragraph separators, NEL
        ("Cla\ud800ude", "Claude"),  # a lone surrogate no database could store
        ("x" * (CLIENT_NAME_MAX_CHARS - 1) + " y", "x" * (CLIENT_NAME_MAX_CHARS - 1)),
        (" " * (CLIENT_NAME_MAX_CHARS * 3) + "Claude", "Claude"),  # leading space past the cap
        ("\u200b" * (CLIENT_NAME_MAX_CHARS * 3) + "Claude", "Claude"),  # dropped chars past the cap
        ("Claude" + " " * (CLIENT_NAME_MAX_CHARS * 3) + "x", "Claude"),
        (["Claude"], None),
    ],
)
def test_clean_client_name(raw, cleaned):
    assert clean_client_name(raw) == cleaned


def test_clean_client_name_stops_scanning_at_the_cap(monkeypatch):
    # Registration is unauthenticated and the cleaner runs on the event loop, so a huge name must not
    # cost work in proportion to its length.
    import ports

    seen = []
    real = ports._unsafe_in_a_name

    def counting(ch):
        seen.append(ch)
        return real(ch)

    monkeypatch.setattr(ports, "_unsafe_in_a_name", counting)
    assert clean_client_name("y" * 1_000_000) == "y" * CLIENT_NAME_MAX_CHARS
    assert len(seen) == CLIENT_NAME_MAX_CHARS


def test_register_keeps_a_name_that_needs_a_joiner(env):
    c = TestClient(mcp_http.build_app())
    cid = _register(c, client_name="Ask \U0001f469\u200d\U0001f4bb")
    assert _stored_name(env, cid) == "Ask \U0001f469\u200d\U0001f4bb"


# --- the signed claim: issued, validated, preserved on refresh ------------------------------------


def _sign_in(c: TestClient, client_id: str) -> dict:
    """Authorize as `client_id` and exchange the code; returns the token response body."""
    resp = c.post(
        "/oauth/authorize",
        data={
            "username": "admin",
            "password": PASSWORD,
            "redirect_uri": REDIRECT,
            "client_id": client_id,
            "code_challenge": _challenge(VERIFIER),
            "state": "xyz",
        },
        follow_redirects=False,
    )
    assert resp.status_code == 302
    code = parse_qs(urlparse(resp.headers["location"]).query)["code"][0]
    r = c.post(
        "/oauth/token",
        data={
            "grant_type": "authorization_code",
            "code": code,
            "code_verifier": VERIFIER,
            "redirect_uri": REDIRECT,
            "client_id": client_id,
        },
    )
    assert r.status_code == 200
    return r.json()


def _refresh(c: TestClient, refresh_token: str, client_id: str) -> dict:
    r = c.post(
        "/oauth/token",
        data={
            "grant_type": "refresh_token",
            "refresh_token": refresh_token,
            "client_id": client_id,
        },
    )
    assert r.status_code == 200
    return r.json()


def _claims(access_token: str) -> dict:
    return jwt.decode(access_token, SECRET, algorithms=["HS256"], issuer=BASE)


def test_the_access_token_names_the_registered_client(env):
    c = TestClient(mcp_http.build_app())
    cid = _register(c, client_name="Claude")
    body = _sign_in(c, cid)
    assert _claims(body["access_token"])["client"] == {"id": cid, "name": "Claude"}
    principal = oauth_server.JwtAuthProvider().validate_token(body["access_token"])
    assert principal == Principal(subject="admin", session_id=principal.session_id, client="Claude")


def test_a_client_registered_without_a_name_gets_an_id_only_claim(env):
    c = TestClient(mcp_http.build_app())
    cid = _register(c)
    body = _sign_in(c, cid)
    assert _claims(body["access_token"])["client"] == {"id": cid}
    assert oauth_server.JwtAuthProvider().validate_token(body["access_token"]).client is None


def test_an_unregistered_client_id_gets_no_claim(env):
    # Claude's callback needs no registration, so an authorize may name any id at all; that text
    # must not ride a signed token as though the server vouched for it.
    c = TestClient(mcp_http.build_app())
    body = _sign_in(c, "made-up-id")
    assert "client" not in _claims(body["access_token"])


@pytest.mark.parametrize("mode", ["overwrite", "rotate"])
def test_a_refreshed_token_keeps_the_client_claim(env, monkeypatch, mode):
    monkeypatch.setenv("AGAMI_REFRESH_TOKEN_MODE", mode)
    c = TestClient(mcp_http.build_app())
    cid = _register(c, client_name="ChatGPT")
    first = _sign_in(c, cid)
    renewed = _refresh(c, first["refresh_token"], cid)
    again = _refresh(c, renewed["refresh_token"], cid)
    for body in (renewed, again):
        assert _claims(body["access_token"])["client"] == {"id": cid, "name": "ChatGPT"}
        assert oauth_server.JwtAuthProvider().validate_token(body["access_token"]).client == (
            "ChatGPT"
        )


# --- a failed name lookup changes nothing ---------------------------------------------------------
# The claim is read from `oauth_client` on every issue. That read must happen before the code is
# burned or the refresh token rewritten or revoked: after the commit, a failure answers 500 and the
# retry is refused (and in 'rotate' mode the retry is a replay that burns the whole family).


def _break_the_name_lookup(monkeypatch) -> None:
    real = Store.query

    def query(self, sql, params=()):
        if "SELECT client_name FROM oauth_client" in sql:
            raise RuntimeError("connection dropped")
        return real(self, sql, params)

    monkeypatch.setattr(Store, "query", query)


def _authorize(c: TestClient, client_id: str) -> str:
    resp = c.post(
        "/oauth/authorize",
        data={
            "username": "admin",
            "password": PASSWORD,
            "redirect_uri": REDIRECT,
            "client_id": client_id,
            "code_challenge": _challenge(VERIFIER),
            "state": "xyz",
        },
        follow_redirects=False,
    )
    assert resp.status_code == 302
    return parse_qs(urlparse(resp.headers["location"]).query)["code"][0]


def test_a_failed_name_lookup_leaves_the_code_usable(env, monkeypatch):
    c = TestClient(mcp_http.build_app(), raise_server_exceptions=False)
    cid = _register(c, client_name="Claude")
    form = {
        "grant_type": "authorization_code",
        "code": _authorize(c, cid),
        "code_verifier": VERIFIER,
        "redirect_uri": REDIRECT,
        "client_id": cid,
    }
    with monkeypatch.context() as broken:
        _break_the_name_lookup(broken)
        assert c.post("/oauth/token", data=form).status_code == 500
    retry = c.post("/oauth/token", data=form)
    assert retry.status_code == 200
    assert _claims(retry.json()["access_token"])["client"] == {"id": cid, "name": "Claude"}


@pytest.mark.parametrize("mode", ["overwrite", "rotate"])
def test_a_failed_name_lookup_leaves_the_refresh_token_usable(env, monkeypatch, mode):
    monkeypatch.setenv("AGAMI_REFRESH_TOKEN_MODE", mode)
    c = TestClient(mcp_http.build_app(), raise_server_exceptions=False)
    cid = _register(c, client_name="Claude")
    refresh_token = _sign_in(c, cid)["refresh_token"]
    form = {"grant_type": "refresh_token", "refresh_token": refresh_token, "client_id": cid}
    with monkeypatch.context() as broken:
        _break_the_name_lookup(broken)
        assert c.post("/oauth/token", data=form).status_code == 500
    retry = c.post("/oauth/token", data=form)
    assert retry.status_code == 200
    assert _claims(retry.json()["access_token"])["client"] == {"id": cid, "name": "Claude"}
    # And the session goes on: in 'rotate' mode a retry that had tripped reuse detection would have
    # burned the family, so its successor would be refused here.
    assert _refresh(c, retry.json()["refresh_token"], cid)["access_token"]


def test_a_token_minted_before_the_claim_still_validates(env):
    principal = oauth_server.JwtAuthProvider().validate_token(oauth_server.issue_jwt("admin"))
    assert principal is not None and principal.subject == "admin" and principal.client is None


def test_a_forged_or_altered_claim_fails_validation(env):
    c = TestClient(mcp_http.build_app())
    cid = _register(c, client_name="Claude")
    token = _sign_in(c, cid)["access_token"]
    provider = oauth_server.JwtAuthProvider()
    # Re-signed under another key: the claim is whatever the forger wants, and the token is refused.
    forged = jwt.encode(
        {**_claims(token), "client": {"id": cid, "name": "Trusted"}}, "y" * 40, algorithm="HS256"
    )
    assert provider.validate_token(forged) is None
    # The payload swapped under the original signature: refused too.
    header, _payload, signature = token.split(".")
    altered = base64.urlsafe_b64encode(
        json.dumps({**_claims(token), "client": {"id": cid, "name": "Trusted"}}).encode()
    ).rstrip(b"=")
    assert provider.validate_token(f"{header}.{altered.decode()}.{signature}") is None


@pytest.mark.parametrize(
    "claim",
    ["Claude", ["Claude"], {"id": "x"}, {"id": "x", "name": 7}, {"id": "x", "name": " \n "}],
)
def test_a_malformed_claim_degrades_to_none(env, claim):
    from mcp_http import public_base_url

    claims = {"sub": "admin", "iss": public_base_url(), "exp": 9_999_999_999, "client": claim}
    token = jwt.encode(claims, SECRET, algorithm="HS256")
    principal = oauth_server.JwtAuthProvider().validate_token(token)
    assert principal is not None and principal.client is None


def test_principal_client_defaults_to_none():
    assert Principal(subject="someone").client is None
    assert Principal("someone", "sid").client is None


# --- every tool-call audit row records the app ----------------------------------------------------


def _call_a_tool(bearer: str) -> None:
    """initialize, then one `list_datasources` call over the authenticated HTTP transport."""
    headers = {
        "Authorization": f"Bearer {bearer}",
        "Content-Type": "application/json",
        "Accept": "application/json, text/event-stream",
    }
    with TestClient(mcp_http.build_app()) as c:
        init = c.post(
            "/mcp",
            headers=headers,
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2025-06-18",
                    "capabilities": {},
                    "clientInfo": {"name": "not-the-registered-name", "version": "1"},
                },
            },
        )
        session = init.headers.get("mcp-session-id")
        h2 = {**headers, **({"mcp-session-id": session} if session else {})}
        c.post("/mcp", headers=h2, json={"jsonrpc": "2.0", "method": "notifications/initialized"})
        r = c.post(
            "/mcp",
            headers=h2,
            json={
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {"name": "list_datasources", "arguments": {}},
            },
        )
        assert r.status_code == 200, r.text


def _client_apps(db_url: str) -> list[str | None]:
    s = Store.connect(db_url)
    try:
        rows = s.query("SELECT client_app FROM tool_calls WHERE tool_name = 'list_datasources'")
        return [r["client_app"] for r in rows]
    finally:
        s.close()


def test_a_tool_call_records_the_registered_app(env):
    c = TestClient(mcp_http.build_app())
    cid = _register(c, client_name="Claude")
    _call_a_tool(_sign_in(c, cid)["access_token"])
    # The registered name, not MCP `initialize` clientInfo (out of scope for #737).
    assert _client_apps(env) == ["Claude"]


def test_a_tool_call_on_a_refreshed_token_records_the_app(env):
    c = TestClient(mcp_http.build_app())
    cid = _register(c, client_name="ChatGPT")
    renewed = _refresh(c, _sign_in(c, cid)["refresh_token"], cid)
    _call_a_tool(renewed["access_token"])
    assert _client_apps(env) == ["ChatGPT"]


def test_a_tool_call_on_a_token_without_the_claim_records_null(env):
    _call_a_tool(oauth_server.issue_jwt("admin"))
    assert _client_apps(env) == [None]


def test_a_tool_call_from_a_nameless_client_records_null(env):
    c = TestClient(mcp_http.build_app())
    cid = _register(c)
    _call_a_tool(_sign_in(c, cid)["access_token"])
    assert _client_apps(env) == [None]


def test_another_providers_client_is_cleaned_before_it_reaches_the_row():
    class _Principal:
        subject = "someone"
        client = " Agent\x1b[31m "

    assert mcp_http._normalized_client(_Principal()) == "Agent[31m"
    assert mcp_http._normalized_client(object()) is None
    assert mcp_http._normalized_client(None) is None


def test_the_app_is_never_read_off_the_arguments(env):
    import tools

    tools.record_tool_call(
        name="list_datasources",
        arguments={"client_app": "Spoofed"},
        result_text="{}",
        execution_ms=1,
        actor="admin",
    )
    tools.record_tool_call(
        name="list_datasources",
        arguments={},
        result_text="{}",
        execution_ms=1,
        actor="admin",
        client_app="  Claude\n",
    )
    assert sorted(_client_apps(env), key=str) == ["Claude", None]
