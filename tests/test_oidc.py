"""OIDC social login — the generic client + the onboarded-only flow, with NO real egress.

Verification is exercised for real: we generate an RSA keypair in-test, sign an ID token with it, and
feed the public key in as the IdP's signing key — so `verify_id_token` runs the actual RS256 +
aud/iss/exp/nonce/email_verified checks. The network seams (discovery, token exchange, JWKS) are
monkeypatched, so the suite makes no outbound call.
"""

from __future__ import annotations

import base64
import hashlib
import sys
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import pytest

pytest.importorskip("starlette")
pytest.importorskip("mcp")
pytest.importorskip("jwt")
pytest.importorskip("argon2")
pytest.importorskip("httpx")
pytest.importorskip("cryptography")

PKG_SRC = Path(__file__).resolve().parent.parent / "packages" / "agami-core" / "src"
if str(PKG_SRC) not in sys.path:
    sys.path.insert(0, str(PKG_SRC))

import httpx  # noqa: E402
import jwt  # noqa: E402
import mcp_http  # noqa: E402
import oauth_server  # noqa: E402
import oidc  # noqa: E402
import user_store  # noqa: E402
from cryptography.hazmat.primitives import serialization  # noqa: E402
from cryptography.hazmat.primitives.asymmetric import rsa  # noqa: E402
from oauth_server import _resolve_oidc_user  # noqa: E402
from oidc import Identity  # noqa: E402
from starlette.testclient import TestClient  # noqa: E402
from store import Store  # noqa: E402

MS_TENANT = "00000000-0000-0000-0000-000000000000"  # a fake pinned tenant guid

BASE = "https://your-host.example.com"
SECRET = "x" * 40  # throwaway HS256 server secret (>=32 bytes); not real
ISSUER = "https://idp.example.com"
CLIENT_ID = "test-client-id"
REDIRECT = "https://claude.ai/api/mcp/auth_callback"
META = {
    "authorization_endpoint": f"{ISSUER}/authorize",
    "token_endpoint": f"{ISSUER}/token",
    "jwks_uri": f"{ISSUER}/jwks",
    "issuer": ISSUER,
}

VERIFIER = "v" * 64
CHALLENGE = (
    base64.urlsafe_b64encode(hashlib.sha256(VERIFIER.encode()).digest()).rstrip(b"=").decode()
)

_PRIV = rsa.generate_private_key(public_exponent=65537, key_size=2048)
_PRIV_PEM = _PRIV.private_bytes(
    serialization.Encoding.PEM,
    serialization.PrivateFormat.PKCS8,
    serialization.NoEncryption(),
)
_PUB = _PRIV.public_key()


def _id_token(**overrides) -> str:
    claims = {
        "iss": ISSUER,
        "aud": CLIENT_ID,
        "exp": 9_999_999_999,
        "sub": "google-sub-123",
        "email": "you@example.com",
        "email_verified": True,
        "nonce": "the-nonce",
        **overrides,
    }
    return jwt.encode(claims, _PRIV_PEM, algorithm="RS256", headers={"kid": "test"})


def _assert_refused_to_client(cb) -> None:
    """A refused connector sign-in goes back to the client that started it, as RFC 6749 returns an
    authorization error: `access_denied` and the client's own state, never a code and never a bare
    error page the browser cannot leave."""
    assert cb.status_code == 302
    location = cb.headers["location"]
    assert location.startswith(REDIRECT + "?")
    q = parse_qs(urlparse(location).query)
    assert q["error"] == ["access_denied"] and "code" not in q
    assert q["state"] == ["client-xyz"]


class _FakeJWKClient:
    def __init__(self, uri):  # noqa: D401 - signature parity with jwt.PyJWKClient
        pass

    def get_signing_key_from_jwt(self, token):
        return type("K", (), {"key": _PUB})()


@pytest.fixture
def env(tmp_path, monkeypatch):
    db_url = "sqlite://" + str(tmp_path / "oidc.db")
    monkeypatch.setenv("PUBLIC_BASE_URL", BASE)
    monkeypatch.setenv("AGAMI_DB_URL", db_url)
    monkeypatch.setenv("AGAMI_SIGNING_SECRET", SECRET)
    monkeypatch.setenv("AGAMI_OIDC_GOOGLE_CLIENT_ID", CLIENT_ID)
    monkeypatch.setenv("AGAMI_OIDC_GOOGLE_CLIENT_SECRET", "test-client-secret")
    # Point the provider's discovery + JWKS at our in-test IdP, and never touch the network.
    monkeypatch.setattr(oidc, "_discover", lambda p: META)
    monkeypatch.setattr(jwt, "PyJWKClient", _FakeJWKClient)
    oidc._jwks_clients.clear()  # the JWKS client is cached per process — reset between tests
    s = Store.connect(db_url)
    s.run_migrations()
    user_store.create_user(
        s, "alice", password=None, email="you@example.com", oidc_provider="google"
    )  # onboarded OIDC user, bound to Google
    s.close()
    return db_url


# --- the OIDC verifier in isolation (the security-critical core) -------------


def test_verify_id_token_accepts_a_valid_token(env):
    p = oidc.provider("google")
    identity = oidc.verify_id_token(p, _id_token(), nonce="the-nonce")
    assert identity.email == "you@example.com" and identity.subject == "google-sub-123"


@pytest.mark.parametrize(
    "bad",
    [
        {"aud": "someone-else"},  # wrong audience
        {"iss": "https://evil.example.com"},  # wrong issuer
        {"email_verified": False},  # unverified email
        {"exp": 1},  # expired
    ],
)
def test_verify_id_token_rejects_bad_claims(env, bad):
    p = oidc.provider("google")
    with pytest.raises(Exception):
        oidc.verify_id_token(p, _id_token(**bad), nonce="the-nonce")


def test_verify_id_token_rejects_nonce_mismatch(env):
    p = oidc.provider("google")
    with pytest.raises(Exception):
        oidc.verify_id_token(p, _id_token(nonce="other"), nonce="the-nonce")


def test_verify_id_token_rejects_a_token_signed_by_a_different_key(env):
    other = rsa.generate_private_key(public_exponent=65537, key_size=2048).private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    )
    forged = jwt.encode(
        {
            "iss": ISSUER,
            "aud": CLIENT_ID,
            "exp": 9_999_999_999,
            "nonce": "the-nonce",
            "email": "you@example.com",
            "email_verified": True,
        },
        other,
        algorithm="RS256",
    )
    with pytest.raises(Exception):
        oidc.verify_id_token(oidc.provider("google"), forged, nonce="the-nonce")


# --- the end-to-end flow over the transport ----------------------------------


def _client() -> TestClient:
    # https base_url so the Secure CSRF cookie round-trips in the test client.
    return TestClient(mcp_http.build_app(), base_url="https://testserver")


def _start_and_capture(c: TestClient):
    """Run /oauth/oidc/start, return (state_jwt, nonce) parsed from the IdP redirect."""
    r = c.get(
        "/oauth/oidc/start",
        params={
            "provider": "google",
            "client_id": CLIENT_ID,
            "redirect_uri": REDIRECT,
            "code_challenge": CHALLENGE,
            "state": "client-xyz",
        },
        follow_redirects=False,
    )
    assert r.status_code == 302
    loc = urlparse(r.headers["location"])
    assert f"{ISSUER}/authorize" == f"{loc.scheme}://{loc.netloc}{loc.path}"
    q = parse_qs(loc.query)
    return q["state"][0], q["nonce"][0]


def test_full_oidc_flow_resumes_ace005_and_issues_a_jwt(env, monkeypatch):
    c = _client()
    state, nonce = _start_and_capture(c)
    # The IdP "redirects back": exchange returns an id_token carrying the nonce we minted.
    monkeypatch.setattr(
        oidc, "exchange_code", lambda p, *, code, redirect_uri: _id_token(nonce=nonce)
    )
    cb = c.get(
        "/oauth/oidc/callback",
        params={"code": "idp-code", "state": state},
        follow_redirects=False,
    )
    assert cb.status_code == 302
    back = urlparse(cb.headers["location"])
    assert f"{back.scheme}://{back.netloc}{back.path}" == REDIRECT
    code = parse_qs(back.query)["code"][0]
    assert parse_qs(back.query)["state"][0] == "client-xyz"
    # The minted OAuth code exchanges (with the matching PKCE verifier) for a JWT whose subject is
    # the resolved onboarded user — proving the OIDC leg resumed the OAuth flow end to end.
    tok = c.post(
        "/oauth/token",
        data={
            "grant_type": "authorization_code",
            "code": code,
            "code_verifier": VERIFIER,
            "redirect_uri": REDIRECT,
        },
    )
    assert tok.status_code == 200
    claims = jwt.decode(tok.json()["access_token"], SECRET, algorithms=["HS256"], issuer=BASE)
    assert claims["sub"] == "alice"


def test_callback_rejects_unknown_email_onboarded_only(env, monkeypatch):
    c = _client()
    state, nonce = _start_and_capture(c)
    monkeypatch.setattr(
        oidc,
        "exchange_code",
        lambda p, *, code, redirect_uri: _id_token(nonce=nonce, email="stranger@example.com"),
    )
    cb = c.get(
        "/oauth/oidc/callback",
        params={"code": "idp-code", "state": state},
        follow_redirects=False,
    )
    _assert_refused_to_client(cb)


def test_callback_rejects_tampered_state_or_missing_cookie(env, monkeypatch):
    c = _client()
    state, nonce = _start_and_capture(c)
    monkeypatch.setattr(
        oidc, "exchange_code", lambda p, *, code, redirect_uri: _id_token(nonce=nonce)
    )
    # Drop the CSRF cookie → the state can't be bound to this caller.
    c.cookies.clear()
    cb = c.get(
        "/oauth/oidc/callback",
        params={"code": "idp-code", "state": state},
        follow_redirects=False,
    )
    assert cb.status_code == 400


# The signed state carries the redirect for up to ten minutes, so the callback re-checks it rather than
# trusting what /oauth/oidc/start accepted: a state minted before an upgrade, or before an operator
# removed an extra redirect, must not still deliver a code.

PARTNER = "https://partner.example"
PARTNER_CB = PARTNER + "/cb"


def _codes(db_url: str) -> list:
    s = Store.connect(db_url)
    try:
        return s.query("SELECT code FROM oauth_state")
    finally:
        s.close()


@pytest.mark.parametrize("extra_removed", [False, True])
def test_callback_rechecks_the_redirect_the_state_carries(env, monkeypatch, extra_removed):
    monkeypatch.setenv("AGAMI_OAUTH_REDIRECT_URIS", PARTNER)
    c = _client()
    client_id = c.post("/oauth/register", json={"redirect_uris": [PARTNER_CB]}).json()["client_id"]
    r = c.get(
        "/oauth/oidc/start",
        params={
            "provider": "google",
            "client_id": client_id,
            "redirect_uri": PARTNER_CB,
            "code_challenge": CHALLENGE,
            "state": "client-xyz",
        },
        follow_redirects=False,
    )
    assert r.status_code == 302
    q = parse_qs(urlparse(r.headers["location"]).query)
    monkeypatch.setattr(
        oidc, "exchange_code", lambda p, *, code, redirect_uri: _id_token(nonce=q["nonce"][0])
    )
    if extra_removed:
        monkeypatch.delenv("AGAMI_OAUTH_REDIRECT_URIS")
    cb = c.get(
        "/oauth/oidc/callback",
        params={"code": "idp-code", "state": q["state"][0]},
        follow_redirects=False,
    )
    if extra_removed:
        assert cb.status_code == 400 and cb.json()["error"] == "invalid_request"
        assert "location" not in cb.headers  # the refusal is never sent to the disallowed URI
        assert _codes(env) == []
    else:
        assert cb.status_code == 302 and cb.headers["location"].startswith(PARTNER_CB + "?")
        assert len(_codes(env)) == 1


def test_callback_refuses_a_state_minted_with_a_redirect_the_allow_list_never_had(env, monkeypatch):
    # A state signed by the server before the allow-list existed: nothing at start vetted it then.
    from oauth_server import _CSRF_COOKIE, _mint_oidc_state

    state = _mint_oidc_state(
        {
            "provider": "google",
            "client_id": CLIENT_ID,
            "redirect_uri": "https://attacker.example/cb",
            "code_challenge": CHALLENGE,
            "client_state": "client-xyz",
            "nonce": "the-nonce",
        },
        "the-csrf",
    )
    c = _client()
    c.cookies.set(_CSRF_COOKIE, "the-csrf")
    monkeypatch.setattr(oidc, "exchange_code", lambda p, *, code, redirect_uri: _id_token())
    cb = c.get(
        "/oauth/oidc/callback",
        params={"code": "idp-code", "state": state},
        follow_redirects=False,
    )
    assert cb.status_code == 400 and cb.json()["error"] == "invalid_request"
    assert "location" not in cb.headers
    assert _codes(env) == []


# --- admin social login (OIDC → admin SESSION, provider-pinned) --------------

ADMIN_EMAIL = "admin@example.com"


def _seed_admin(db_url, monkeypatch, *, provider="google"):
    """Make the configured admin a provider-bound user (username == email), as the seed would."""
    monkeypatch.setenv("AGAMI_ADMIN_USERNAME", ADMIN_EMAIL)
    monkeypatch.setenv("AGAMI_ADMIN_PROVIDER", provider)
    s = Store.connect(db_url)
    user_store.create_user(
        s, username=ADMIN_EMAIL, password=None, email=ADMIN_EMAIL, oidc_provider=provider
    )
    s.close()


def _admin_start(c: TestClient, provider: str = "google"):
    r = c.get("/admin/oidc/start", params={"provider": provider}, follow_redirects=False)
    assert r.status_code == 302
    q = parse_qs(urlparse(r.headers["location"]).query)
    return q["state"][0], q["nonce"][0]


def test_admin_oidc_login_mints_a_session(env, monkeypatch):
    _seed_admin(env, monkeypatch)
    c = _client()
    state, nonce = _admin_start(c)
    monkeypatch.setattr(
        oidc,
        "exchange_code",
        lambda p, *, code, redirect_uri: _id_token(nonce=nonce, email=ADMIN_EMAIL, sub="admin-sub"),
    )
    cb = c.get("/oauth/oidc/callback", params={"code": "x", "state": state}, follow_redirects=False)
    # An admin session (not a bearer code): 302 straight to /admin + a hardened session cookie.
    assert cb.status_code == 302 and cb.headers["location"] == "/admin"
    sc = cb.headers["set-cookie"]
    assert "agami_admin_session=" in sc and "HttpOnly" in sc and "Secure" in sc


def test_admin_oidc_refuses_a_non_admin_identity(env, monkeypatch):
    _seed_admin(env, monkeypatch)
    c = _client()
    state, nonce = _admin_start(c)
    # alice (you@example.com) is an onboarded NON-admin OIDC user (from the env fixture).
    monkeypatch.setattr(
        oidc,
        "exchange_code",
        lambda p, *, code, redirect_uri: _id_token(nonce=nonce, email="you@example.com"),
    )
    cb = c.get("/oauth/oidc/callback", params={"code": "x", "state": state}, follow_redirects=False)
    assert cb.status_code == 403
    assert "agami_admin_session" not in cb.headers.get("set-cookie", "")  # no session minted


def test_admin_oidc_refuses_an_unknown_identity(env, monkeypatch):
    _seed_admin(env, monkeypatch)
    c = _client()
    state, nonce = _admin_start(c)
    monkeypatch.setattr(
        oidc,
        "exchange_code",
        lambda p, *, code, redirect_uri: _id_token(nonce=nonce, email="stranger@example.com"),
    )
    cb = c.get("/oauth/oidc/callback", params={"code": "x", "state": state}, follow_redirects=False)
    assert cb.status_code == 403


def test_admin_oidc_idp_confusion_is_closed_by_the_pin(env, monkeypatch):
    # Admin pinned to Google. Configure Microsoft too; an admin-login attempt for the admin email via
    # Microsoft (an attacker controlling that email at another IdP) must be refused — the pin holds.
    _seed_admin(env, monkeypatch, provider="google")
    monkeypatch.setenv("AGAMI_OIDC_MICROSOFT_CLIENT_ID", CLIENT_ID)
    monkeypatch.setenv("AGAMI_OIDC_MICROSOFT_CLIENT_SECRET", "ms-secret")
    monkeypatch.setenv("AGAMI_OIDC_MICROSOFT_TENANT", MS_TENANT)
    c = _client()
    state, nonce = _admin_start(c, provider="microsoft")
    monkeypatch.setattr(
        oidc,
        "exchange_code",
        lambda p, *, code, redirect_uri: _id_token(nonce=nonce, email=ADMIN_EMAIL, sub="ms-sub"),
    )
    cb = c.get("/oauth/oidc/callback", params={"code": "x", "state": state}, follow_redirects=False)
    assert cb.status_code == 403  # bound to google ⇒ a microsoft identity for the email is not the admin


def test_admin_login_page_shows_only_the_pinned_provider(env, monkeypatch):
    _seed_admin(env, monkeypatch)  # pinned google; microsoft not configured
    html = _client().get("/admin/login").text
    assert "Continue with Google" in html and "/admin/oidc/start?provider=google" in html
    assert "Continue with Microsoft" not in html


def test_admin_oidc_start_rejects_an_unconfigured_provider(env, monkeypatch):
    _seed_admin(env, monkeypatch)
    r = _client().get("/admin/oidc/start", params={"provider": "microsoft"}, follow_redirects=False)
    assert r.status_code == 400  # microsoft isn't configured → clean 400, no redirect


def test_admin_oidc_never_self_provisions_even_with_public_signup(env, monkeypatch):
    # An admin sign-in attempt by an unknown email must NOT create a user, even on a public-signup
    # demo instance — the admin route is strictly onboarded-only.
    _seed_admin(env, monkeypatch)
    monkeypatch.setenv("AGAMI_PUBLIC_SIGNUP", "1")
    c = _client()
    state, nonce = _admin_start(c)
    monkeypatch.setattr(
        oidc,
        "exchange_code",
        lambda p, *, code, redirect_uri: _id_token(nonce=nonce, email="stranger@example.com", sub="x"),
    )
    cb = c.get("/oauth/oidc/callback", params={"code": "x", "state": state}, follow_redirects=False)
    assert cb.status_code == 403
    s = Store.connect(env)
    assert user_store.get_user_by_email(s, "stranger@example.com") is None  # no row created
    s.close()


def test_admin_login_keeps_the_provider_button_after_a_bad_password(env, monkeypatch):
    _seed_admin(env, monkeypatch)  # pinned google
    html = _client().post("/admin/login", data={"username": ADMIN_EMAIL, "password": "wrong"}).text
    assert "Continue with Google" in html  # a failed password attempt doesn't hide the social option


def test_admin_login_hides_button_when_admin_row_is_not_pinned_to_the_provider(env, monkeypatch):
    # Config drift: admin was seeded password-only; AGAMI_ADMIN_PROVIDER added later (the idempotent
    # seed won't backfill oidc_provider). The button must NOT show — it would dead-end at "not an admin".
    monkeypatch.setenv("AGAMI_ADMIN_USERNAME", ADMIN_EMAIL)
    monkeypatch.setenv("AGAMI_ADMIN_PROVIDER", "google")  # configured, but the admin isn't bound to it
    s = Store.connect(env)
    user_store.create_user(s, username=ADMIN_EMAIL, password="admin-pw", email=ADMIN_EMAIL)
    s.close()
    html = _client().get("/admin/login").text
    assert "Continue with Google" not in html


def test_provider_option_hidden_when_unconfigured(monkeypatch, tmp_path):
    monkeypatch.setenv("PUBLIC_BASE_URL", BASE)
    monkeypatch.setenv("AGAMI_SIGNING_SECRET", SECRET)
    monkeypatch.delenv("AGAMI_OIDC_GOOGLE_CLIENT_ID", raising=False)
    monkeypatch.delenv("AGAMI_OIDC_GOOGLE_CLIENT_SECRET", raising=False)
    r = TestClient(mcp_http.build_app()).get("/oauth/authorize", params={"redirect_uri": REDIRECT})
    assert r.status_code == 200
    assert "Sign in with Google" not in r.text  # hidden when unconfigured
    assert "<form" in r.text  # password login still present


# --- Microsoft (tenant-pinned) + provider-binding + demo signup --------------


def test_microsoft_requires_a_pinned_tenant(monkeypatch):
    monkeypatch.setenv("AGAMI_OIDC_MICROSOFT_CLIENT_ID", "ms-client")
    monkeypatch.setenv("AGAMI_OIDC_MICROSOFT_CLIENT_SECRET", "ms-secret")
    # `consumers` and `common` are accepted (their own tests below); unset and `organizations` are not.
    for bad in ("", "organizations"):
        monkeypatch.setenv("AGAMI_OIDC_MICROSOFT_TENANT", bad)
        with pytest.raises(ValueError):
            oidc.provider("microsoft")
    monkeypatch.setenv("AGAMI_OIDC_MICROSOFT_TENANT", MS_TENANT)
    p = oidc.provider("microsoft")
    assert p is not None and p.require_email_verified is False  # tenant pin is the trust
    assert p.pinned is True


def test_microsoft_token_without_email_verified_is_accepted(env, monkeypatch):
    # MS v2.0 tokens often omit email_verified; with a pinned tenant that's fine.
    monkeypatch.setenv("AGAMI_OIDC_MICROSOFT_CLIENT_ID", CLIENT_ID)
    monkeypatch.setenv("AGAMI_OIDC_MICROSOFT_CLIENT_SECRET", "ms-secret")
    monkeypatch.setenv("AGAMI_OIDC_MICROSOFT_TENANT", MS_TENANT)
    p = oidc.provider("microsoft")
    tok = jwt.encode(
        {
            "iss": ISSUER,
            "aud": CLIENT_ID,
            "exp": 9_999_999_999,
            "sub": "ms-sub",
            "email": "you@example.com",
            "nonce": "n",
        },  # no email_verified claim at all
        _PRIV_PEM,
        algorithm="RS256",
        headers={"kid": "test"},
    )
    identity = oidc.verify_id_token(p, tok, nonce="n")
    assert identity.email == "you@example.com" and identity.subject == "ms-sub"


def test_google_token_without_email_verified_is_rejected(env):
    # Google (consumer IdP) MUST prove email_verified.
    p = oidc.provider("google")
    tok = jwt.encode(
        {
            "iss": ISSUER,
            "aud": CLIENT_ID,
            "exp": 9_999_999_999,
            "sub": "s",
            "email": "you@example.com",
            "nonce": "the-nonce",
        },  # no email_verified
        _PRIV_PEM,
        algorithm="RS256",
        headers={"kid": "test"},
    )
    with pytest.raises(Exception):
        oidc.verify_id_token(p, tok, nonce="the-nonce")


def test_provider_mismatch_is_rejected_idp_confusion(env):
    # alice is bound to Google; a Microsoft identity with her email must NOT resolve to her.
    s = Store.from_env()
    assert _resolve_oidc_user(s, "microsoft", Identity("you@example.com", "ms-sub")) is None
    s.close()


def test_subject_tofu_binds_then_enforces(env):
    s = Store.from_env()
    # first Google login binds the subject; a different subject at Google is then refused
    assert _resolve_oidc_user(s, "google", Identity("you@example.com", "sub-1")) == "alice"
    assert _resolve_oidc_user(s, "google", Identity("you@example.com", "sub-2")) is None
    assert _resolve_oidc_user(s, "google", Identity("you@example.com", "sub-1")) == "alice"  # bound
    s.close()


def test_connector_login_shows_only_the_configured_method(env, monkeypatch):
    p = {"client_id": CLIENT_ID, "redirect_uri": REDIRECT, "code_challenge": CHALLENGE, "state": "x"}
    # OIDC deployment (google configured by the fixture): providers only, no password surface.
    html = _client().get("/oauth/authorize", params=p).text
    assert "Continue with Google" in html and 'name="password"' not in html
    # Password deployment: clear OIDC → the password form, no provider buttons.
    monkeypatch.delenv("AGAMI_OIDC_GOOGLE_CLIENT_ID", raising=False)
    monkeypatch.delenv("AGAMI_OIDC_GOOGLE_CLIENT_SECRET", raising=False)
    html2 = _client().get("/oauth/authorize", params=p).text
    assert 'name="password"' in html2 and "Continue with Google" not in html2


def test_connector_password_post_is_refused_in_an_oidc_deployment(env):
    # The method-gating is enforced server-side, not just hidden: a *correct* password POST issues no
    # code when an OIDC provider is configured (the gate fires before authenticate).
    s = Store.from_env()
    user_store.create_user(s, username="pat@example.com", email="pat@example.com", password="pat-pw-123456")
    s.close()
    r = _client().post(
        "/oauth/authorize",
        data={"username": "pat@example.com", "password": "pat-pw-123456", "redirect_uri": REDIRECT,
              "client_id": CLIENT_ID, "code_challenge": CHALLENGE, "state": "x"},
        follow_redirects=False,
    )
    assert r.status_code == 200 and "Continue with Google" in r.text  # re-rendered login, no auth code


def test_oidc_bound_user_cannot_then_set_a_password(env):
    # First-claim-locks the other direction: once OIDC-bound, the password claim guard no-ops.
    s = Store.from_env()
    user_store.create_user(s, username="newbie@example.com", email="newbie@example.com", password=None)
    assert _resolve_oidc_user(s, "google", Identity("newbie@example.com", "sub-1")) == "newbie@example.com"
    assert user_store.claim_pending_password(s, "newbie@example.com", "late-pw-12345") == 0
    s.close()


def test_pending_user_binds_on_first_oidc_login(env):
    # A pending teammate (no password, no provider) adopts the provider + subject on first OIDC login.
    s = Store.from_env()
    user_store.create_user(s, username="newbie@example.com", email="newbie@example.com", password=None)
    assert _resolve_oidc_user(s, "google", Identity("newbie@example.com", "sub-1")) == "newbie@example.com"
    row = user_store.get_user(s, "newbie@example.com")
    assert row["oidc_provider"] == "google" and row["oidc_subject"] == "sub-1"
    # bound now: same provider+subject still resolves; a different provider for the email is refused
    assert _resolve_oidc_user(s, "google", Identity("newbie@example.com", "sub-1")) == "newbie@example.com"
    assert _resolve_oidc_user(s, "microsoft", Identity("newbie@example.com", "ms-sub")) is None
    s.close()


def test_password_user_is_not_a_pending_oidc_claim(env):
    # A password user (a password deployment) is NOT pending — an OIDC login for that email is refused,
    # never silently binds a provider onto a password account.
    s = Store.from_env()
    user_store.create_user(s, username="pat@example.com", email="pat@example.com", password="pat-pw-1234")
    assert _resolve_oidc_user(s, "google", Identity("pat@example.com", "sub-1")) is None
    assert user_store.get_user(s, "pat@example.com")["oidc_provider"] is None  # unchanged
    s.close()


def test_demo_signup_off_rejects_unknown_email(env):
    s = Store.from_env()  # AGAMI_PUBLIC_SIGNUP unset → fail-closed
    assert _resolve_oidc_user(s, "google", Identity("stranger@example.com", "s")) is None
    s.close()


def test_demo_signup_on_creates_a_demo_user(env, monkeypatch):
    monkeypatch.setenv("AGAMI_PUBLIC_SIGNUP", "true")
    s = Store.from_env()
    uname = _resolve_oidc_user(s, "google", Identity("newbie@example.com", "ns"))
    assert uname == "newbie@example.com"
    row = user_store.get_user_by_email(s, "newbie@example.com")
    assert row["status"] == "demo"
    assert row["oidc_provider"] == "google" and row["oidc_subject"] == "ns"
    s.close()


def test_disabled_user_cannot_oidc_login(env):
    s = Store.from_env()
    user_store.set_status(s, "alice", "disabled")
    assert _resolve_oidc_user(s, "google", Identity("you@example.com", "sub-1")) is None
    s.close()


def test_misconfigured_microsoft_tenant_is_a_clean_400_not_500(env, monkeypatch):
    # An unpinned MS tenant makes oidc.provider() raise; the handler must answer a clean 400
    # (a stale/bookmarked ?provider=microsoft link must not 500).
    monkeypatch.setenv("AGAMI_OIDC_MICROSOFT_CLIENT_ID", "ms-client")
    monkeypatch.setenv("AGAMI_OIDC_MICROSOFT_CLIENT_SECRET", "ms-secret")
    # `organizations` is refused, so provider() raises.
    monkeypatch.setenv("AGAMI_OIDC_MICROSOFT_TENANT", "organizations")
    c = _client()
    r = c.get(
        "/oauth/oidc/start",
        params={
            "provider": "microsoft",
            "client_id": CLIENT_ID,
            "redirect_uri": REDIRECT,
            "code_challenge": CHALLENGE,
            "state": "s",
        },
        follow_redirects=False,
    )
    assert r.status_code == 400 and r.json()["error"] == "invalid_request"


def test_verify_id_token_rejects_blank_sub(env):
    # `sub` is the binding key — a present-but-blank sub must be rejected (require only checks presence).
    p = oidc.provider("google")
    with pytest.raises(Exception):
        oidc.verify_id_token(p, _id_token(sub="   "), nonce="the-nonce")


# --- Microsoft personal accounts (`consumers`) --------------------------------

# Microsoft's personal-accounts tenant, and the fixed issuer its discovery document names.
MS_PERSONAL_TENANT = "9188040d-6c67-4c5b-b112-36a304b66dad"
MS_PERSONAL_ISSUER = f"https://login.microsoftonline.com/{MS_PERSONAL_TENANT}/v2.0"
MS_WORK_TENANT = "11111111-1111-1111-1111-111111111111"  # a fake work/school tenant
CONSUMERS_META = {
    "authorization_endpoint": "https://login.microsoftonline.com/consumers/oauth2/v2.0/authorize",
    "token_endpoint": "https://login.microsoftonline.com/consumers/oauth2/v2.0/token",
    "jwks_uri": "https://login.microsoftonline.com/consumers/discovery/v2.0/keys",
    "issuer": MS_PERSONAL_ISSUER,
}


@pytest.fixture
def consumers(env, monkeypatch):
    """Microsoft configured for personal accounts only, with its discovery served in-test."""
    monkeypatch.setenv("AGAMI_OIDC_MICROSOFT_CLIENT_ID", CLIENT_ID)
    monkeypatch.setenv("AGAMI_OIDC_MICROSOFT_CLIENT_SECRET", "ms-secret")
    monkeypatch.setenv("AGAMI_OIDC_MICROSOFT_TENANT", "consumers")
    monkeypatch.setattr(oidc, "_discover", lambda p: CONSUMERS_META)
    return env


def _personal_token(**overrides) -> str:
    claims = {
        "iss": MS_PERSONAL_ISSUER,
        "tid": MS_PERSONAL_TENANT,
        "aud": CLIENT_ID,
        "exp": 9_999_999_999,
        "sub": "ms-personal-sub",
        "email": "you@example.com",
        "nonce": "the-nonce",
        **overrides,
    }
    claims = {k: v for k, v in claims.items() if v is not None}  # None drops a claim
    return jwt.encode(claims, _PRIV_PEM, algorithm="RS256", headers={"kid": "test"})


def test_organizations_tenant_hides_microsoft(monkeypatch):
    monkeypatch.setenv("AGAMI_OIDC_MICROSOFT_CLIENT_ID", "ms-client")
    monkeypatch.setenv("AGAMI_OIDC_MICROSOFT_CLIENT_SECRET", "ms-secret")
    monkeypatch.setenv("AGAMI_OIDC_MICROSOFT_TENANT", "organizations")
    assert "microsoft" not in oidc.available_providers()


def test_consumers_tenant_is_accepted_and_unpinned(consumers):
    assert "microsoft" in oidc.available_providers()
    p = oidc.provider("microsoft")
    assert p.pinned is False
    assert p.require_email_verified is True  # the personal tenant proves the address
    assert "/consumers/v2.0/" in p.discovery_url


def test_personal_account_token_verifies(consumers):
    p = oidc.provider("microsoft")
    identity = oidc.verify_id_token(p, _personal_token(), nonce="the-nonce")
    assert identity.email == "you@example.com" and identity.subject == "ms-personal-sub"


@pytest.mark.parametrize(
    "bad",
    [
        {"tid": MS_WORK_TENANT},  # a work or school tenant
        {"tid": None},  # no tid at all
        {"iss": f"https://login.microsoftonline.com/{MS_WORK_TENANT}/v2.0"},  # another issuer
        {"email": None},  # no email
    ],
)
def test_consumers_mode_refuses(consumers, bad):
    p = oidc.provider("microsoft")
    with pytest.raises(Exception):
        oidc.verify_id_token(p, _personal_token(**bad), nonce="the-nonce")


def test_consumers_mode_ignores_email_verified(consumers):
    # The tid decides: a claimed email_verified neither admits a work account nor refuses a
    # personal one.
    p = oidc.provider("microsoft")
    with pytest.raises(ValueError):
        oidc.verify_id_token(
            p, _personal_token(tid=MS_WORK_TENANT, email_verified=True), nonce="the-nonce"
        )
    identity = oidc.verify_id_token(p, _personal_token(email_verified=False), nonce="the-nonce")
    assert identity.subject == "ms-personal-sub"


def test_consumers_callback_refuses_a_work_account_and_creates_no_user(consumers, monkeypatch):
    monkeypatch.setenv("AGAMI_PUBLIC_SIGNUP", "true")
    c = _client()
    r = c.get(
        "/oauth/oidc/start",
        params={
            "provider": "microsoft",
            "client_id": CLIENT_ID,
            "redirect_uri": REDIRECT,
            "code_challenge": CHALLENGE,
            "state": "client-xyz",
        },
        follow_redirects=False,
    )
    assert r.status_code == 302
    q = parse_qs(urlparse(r.headers["location"]).query)
    state, nonce = q["state"][0], q["nonce"][0]
    monkeypatch.setattr(
        oidc,
        "exchange_code",
        lambda p, *, code, redirect_uri: _personal_token(
            nonce=nonce, tid=MS_WORK_TENANT, email="stranger@example.com"
        ),
    )
    cb = c.get(
        "/oauth/oidc/callback",
        params={"code": "idp-code", "state": state},
        follow_redirects=False,
    )
    _assert_refused_to_client(cb)
    s = Store.from_env()
    assert user_store.get_user_by_email(s, "stranger@example.com") is None
    s.close()


def test_admin_microsoft_login_needs_pinned_tenant(consumers, monkeypatch):
    _seed_admin(consumers, monkeypatch, provider="microsoft")
    c = _client()
    assert "Continue with Microsoft" not in c.get("/admin/login").text
    r = c.get("/admin/oidc/start", params={"provider": "microsoft"}, follow_redirects=False)
    assert r.status_code == 400 and r.json()["error"] == "invalid_request"


def test_personal_tenant_id_is_treated_as_consumers(consumers, monkeypatch):
    # Microsoft serves the personal-accounts tenant id and `consumers` with the same issuer, so the
    # id is an alias and must not count as a pinned company tenant (or admin sign-in would open).
    monkeypatch.setenv("AGAMI_OIDC_MICROSOFT_TENANT", MS_PERSONAL_TENANT.upper())
    p = oidc.provider("microsoft")
    assert p.pinned is False and p.require_email_verified is True
    with pytest.raises(ValueError):
        oidc.verify_id_token(p, _personal_token(tid=MS_WORK_TENANT), nonce="the-nonce")


def test_admin_callback_refuses_once_the_provider_is_unpinned(env, monkeypatch):
    # A state minted while Microsoft was pinned cannot finish an admin sign-in after the tenant
    # setting moves to `consumers`.
    monkeypatch.setenv("AGAMI_OIDC_MICROSOFT_CLIENT_ID", CLIENT_ID)
    monkeypatch.setenv("AGAMI_OIDC_MICROSOFT_CLIENT_SECRET", "ms-secret")
    monkeypatch.setenv("AGAMI_OIDC_MICROSOFT_TENANT", MS_TENANT)
    _seed_admin(env, monkeypatch, provider="microsoft")
    c = _client()
    state, nonce = _admin_start(c, provider="microsoft")
    monkeypatch.setenv("AGAMI_OIDC_MICROSOFT_TENANT", "consumers")
    monkeypatch.setattr(oidc, "_discover", lambda p: CONSUMERS_META)
    monkeypatch.setattr(
        oidc,
        "exchange_code",
        lambda p, *, code, redirect_uri: _personal_token(nonce=nonce, email=ADMIN_EMAIL),
    )
    cb = c.get("/oauth/oidc/callback", params={"code": "x", "state": state}, follow_redirects=False)
    assert cb.status_code == 403
    assert "agami_admin_session" not in cb.cookies


# --- Microsoft on `common`: personal accounts + work accounts from any tenant -----------------

MS_OTHER_TENANT = "22222222-2222-2222-2222-222222222222"  # a second fake work/school tenant
# `common`'s discovery document names a templated issuer; each token carries its own tenant's.
COMMON_META = {
    "authorization_endpoint": "https://login.microsoftonline.com/common/oauth2/v2.0/authorize",
    "token_endpoint": "https://login.microsoftonline.com/common/oauth2/v2.0/token",
    "jwks_uri": "https://login.microsoftonline.com/common/discovery/v2.0/keys",
    "issuer": "https://login.microsoftonline.com/{tenantid}/v2.0",
}


def _issuer(tid: str) -> str:
    return f"https://login.microsoftonline.com/{tid}/v2.0"


def _work_token(tid: str | None = MS_WORK_TENANT, **overrides) -> str:
    return _personal_token(**{"tid": tid, "iss": _issuer(tid), "sub": "ms-work-sub", **overrides})


@pytest.fixture
def common(env, monkeypatch):
    """Microsoft configured for any account, with its discovery served in-test."""
    monkeypatch.setenv("AGAMI_OIDC_MICROSOFT_CLIENT_ID", CLIENT_ID)
    monkeypatch.setenv("AGAMI_OIDC_MICROSOFT_CLIENT_SECRET", "ms-secret")
    monkeypatch.setenv("AGAMI_OIDC_MICROSOFT_TENANT", "common")
    monkeypatch.delenv("AGAMI_OIDC_MICROSOFT_ALLOWED_TENANTS", raising=False)
    monkeypatch.setattr(oidc, "_discover", lambda p: COMMON_META)
    return env


def test_common_tenant_is_offered_unpinned_and_proving(common):
    assert "microsoft" in oidc.available_providers()
    p = oidc.provider("microsoft")
    assert p.pinned is False and p.any_tenant is True and p.allowed_tenants is None
    # Every address it admits is proven, so a caller may bind a stranger to it.
    assert p.require_email_verified is True
    assert "/common/v2.0/" in p.discovery_url


def test_common_admits_a_personal_account(common):
    identity = oidc.verify_id_token(
        oidc.provider("microsoft"), _personal_token(), nonce="the-nonce"
    )
    assert identity.subject == "ms-personal-sub"


@pytest.mark.parametrize("edov", [True, "true", "1"])
def test_common_admits_a_work_account_whose_domain_its_tenant_verified(common, edov):
    identity = oidc.verify_id_token(
        oidc.provider("microsoft"), _work_token(xms_edov=edov), nonce="the-nonce"
    )
    assert identity.email == "you@example.com" and identity.subject == "ms-work-sub"


@pytest.mark.parametrize(
    "token, why",
    [
        (lambda: _work_token(), "domain is not verified"),  # no xms_edov at all
        (lambda: _work_token(xms_edov=False), "domain is not verified"),
        (lambda: _work_token(xms_edov="0"), "domain is not verified"),
        (lambda: _work_token(xms_edov=1), "domain is not verified"),  # equals True, is not True
        # A claimed email_verified does not stand in for the tenant's verification.
        (lambda: _work_token(email_verified=True), "domain is not verified"),
        # The issuer must be the token's own tenant: same keys sign for every tenant.
        (lambda: _work_token(xms_edov=True, iss=_issuer(MS_OTHER_TENANT)), "issuer does not match"),
        (lambda: _personal_token(iss=_issuer(MS_WORK_TENANT)), "issuer does not match"),
        (lambda: _work_token(xms_edov=True, tid=None), "no usable tenant id"),
        (
            lambda: _personal_token(tid="not-a-tenant", iss=_issuer("not-a-tenant")),
            "no usable tenant",
        ),
        (lambda: _work_token(xms_edov=True, email=None), "no email"),
    ],
)
def test_common_refuses(common, token, why):
    with pytest.raises(ValueError, match=why):
        oidc.verify_id_token(oidc.provider("microsoft"), token(), nonce="the-nonce")


def test_common_still_checks_signature_audience_and_nonce(common):
    p = oidc.provider("microsoft")
    with pytest.raises(jwt.InvalidAudienceError):
        oidc.verify_id_token(p, _work_token(xms_edov=True, aud="someone-else"), nonce="the-nonce")
    with pytest.raises(jwt.MissingRequiredClaimError):
        oidc.verify_id_token(p, _work_token(xms_edov=True, iss=None), nonce="the-nonce")
    with pytest.raises(ValueError, match="nonce"):
        oidc.verify_id_token(p, _work_token(xms_edov=True), nonce="another-nonce")


def test_allow_list_only_narrows_which_tenants_may_sign_in(common, monkeypatch):
    monkeypatch.setenv(
        "AGAMI_OIDC_MICROSOFT_ALLOWED_TENANTS", f" {MS_WORK_TENANT.upper()} , {MS_OTHER_TENANT},"
    )
    p = oidc.provider("microsoft")
    assert p.allowed_tenants == frozenset({MS_WORK_TENANT, MS_OTHER_TENANT})
    # The list narrows; it is not trust. Every admitted address is still proven.
    assert p.require_email_verified is True and p.pinned is False
    assert oidc.verify_id_token(p, _work_token(xms_edov=True), nonce="the-nonce")
    assert oidc.verify_id_token(p, _work_token(MS_OTHER_TENANT, xms_edov=True), nonce="the-nonce")
    # A listed tenant still needs xms_edov: otherwise either listed tenant's administrator could put
    # the other's addresses on an account.
    with pytest.raises(ValueError, match="domain is not verified"):
        oidc.verify_id_token(p, _work_token(), nonce="the-nonce")
    # A listed tenant's id with another tenant's issuer is refused, whatever the list says.
    with pytest.raises(ValueError, match="issuer does not match"):
        oidc.verify_id_token(
            p, _work_token(xms_edov=True, iss=_issuer(MS_OTHER_TENANT)), nonce="the-nonce"
        )
    # Anyone else is refused, a verified domain included, and personal accounts unless listed.
    with pytest.raises(ValueError, match="not in AGAMI_OIDC_MICROSOFT_ALLOWED_TENANTS"):
        oidc.verify_id_token(
            p, _work_token("33333333-3333-3333-3333-333333333333", xms_edov=True), nonce="the-nonce"
        )
    with pytest.raises(ValueError, match="not in AGAMI_OIDC_MICROSOFT_ALLOWED_TENANTS"):
        oidc.verify_id_token(p, _personal_token(), nonce="the-nonce")


def test_allow_list_admits_personal_accounts_when_consumers_is_listed(common, monkeypatch):
    monkeypatch.setenv("AGAMI_OIDC_MICROSOFT_ALLOWED_TENANTS", f"Consumers,{MS_WORK_TENANT}")
    p = oidc.provider("microsoft")
    assert MS_PERSONAL_TENANT in p.allowed_tenants
    identity = oidc.verify_id_token(p, _personal_token(), nonce="the-nonce")
    assert identity.subject == "ms-personal-sub"


@pytest.mark.parametrize(
    "tenant, allowed",
    [
        ("common", "acme.onmicrosoft.com"),  # a domain, not a tenant id
        ("common", "common"),
        ("common", " , "),  # names nothing
        (MS_TENANT, MS_WORK_TENANT),  # only meaningful with `common`
        ("consumers", MS_WORK_TENANT),
    ],
)
def test_a_bad_allow_list_hides_microsoft(common, monkeypatch, caplog, tenant, allowed):
    monkeypatch.setenv("AGAMI_OIDC_MICROSOFT_TENANT", tenant)
    monkeypatch.setenv("AGAMI_OIDC_MICROSOFT_ALLOWED_TENANTS", allowed)
    with pytest.raises(ValueError):
        oidc.provider("microsoft")
    assert "microsoft" not in oidc.available_providers()
    assert "sign-in provider microsoft is misconfigured and hidden" in caplog.text


def test_microsoft_asks_which_account_and_google_does_not(common):
    def prompt(key):
        url = oidc.authorize_url(oidc.provider(key), state="s", nonce="n", redirect_uri=REDIRECT)
        return parse_qs(urlparse(url).query).get("prompt")

    assert prompt("microsoft") == ["select_account"]
    assert prompt("google") is None


def test_admin_microsoft_login_is_refused_on_common(common, monkeypatch):
    _seed_admin(common, monkeypatch, provider="microsoft")
    c = _client()
    r = c.get("/admin/oidc/start", params={"provider": "microsoft"}, follow_redirects=False)
    assert r.status_code == 400 and r.json()["error"] == "invalid_request"


def _connector_callback(c: TestClient, monkeypatch, make_token) -> "object":
    r = c.get(
        "/oauth/oidc/start",
        params={
            "provider": "microsoft",
            "client_id": CLIENT_ID,
            "redirect_uri": REDIRECT,
            "code_challenge": CHALLENGE,
            "state": "client-xyz",
        },
        follow_redirects=False,
    )
    assert r.status_code == 302
    q = parse_qs(urlparse(r.headers["location"]).query)
    state, nonce = q["state"][0], q["nonce"][0]
    monkeypatch.setattr(oidc, "exchange_code", lambda p, *, code, redirect_uri: make_token(nonce))
    return c.get(
        "/oauth/oidc/callback", params={"code": "idp-code", "state": state}, follow_redirects=False
    )


def test_common_callback_refuses_an_unproven_work_account_logs_why_and_creates_no_user(
    common, monkeypatch, caplog
):
    monkeypatch.setenv("AGAMI_PUBLIC_SIGNUP", "true")
    cb = _connector_callback(
        _client(),
        monkeypatch,
        lambda nonce: _work_token(nonce=nonce, email="stranger@example.com"),
    )
    _assert_refused_to_client(cb)
    s = Store.from_env()
    assert user_store.get_user_by_email(s, "stranger@example.com") is None
    s.close()
    logged = [r.getMessage() for r in caplog.records if "oidc sign-in refused" in r.getMessage()]
    assert logged == [
        "oidc sign-in refused (microsoft): work account's email domain is not verified by its "
        "tenant (xms_edov)"
    ]
    assert "stranger@example.com" not in logged[0]  # the reason names a check, never a claim


def test_common_callback_signs_up_a_proven_work_account(common, monkeypatch):
    monkeypatch.setenv("AGAMI_PUBLIC_SIGNUP", "true")
    cb = _connector_callback(
        _client(),
        monkeypatch,
        lambda nonce: _work_token(nonce=nonce, email="newbie@example.com", xms_edov=True),
    )
    assert cb.status_code == 302 and "code=" in cb.headers["location"]
    s = Store.from_env()
    row = user_store.get_user_by_email(s, "newbie@example.com")
    s.close()
    assert row["oidc_provider"] == "microsoft" and row["oidc_subject"] == "ms-work-sub"


def test_callback_logs_only_the_class_of_an_exchange_failure(common, monkeypatch, caplog):
    def boom(nonce):
        raise httpx.HTTPStatusError(
            "400 for https://login.example.com/token?secret=leak", request=None, response=None
        )

    cb = _connector_callback(_client(), monkeypatch, boom)
    # An unreachable provider is not a refusal of the person: the client is told it was unavailable.
    assert cb.status_code == 302
    q = parse_qs(urlparse(cb.headers["location"]).query)
    assert q["error"] == ["temporarily_unavailable"] and q["state"] == ["client-xyz"]
    text = " ".join(r.getMessage() for r in caplog.records)
    assert "oidc sign-in refused (microsoft): HTTPStatusError" in text and "leak" not in text


def test_callback_logs_only_the_class_of_a_signing_key_lookup_failure(common, monkeypatch, caplog):
    # PyJWT's message here quotes the token's `kid`, which the sender chose.
    class _NoKey:
        def __init__(self, uri):
            pass

        def get_signing_key_from_jwt(self, token):
            raise jwt.PyJWKClientError('Unable to find a signing key that matches: "attacker-text"')

    monkeypatch.setattr(jwt, "PyJWKClient", _NoKey)
    oidc._jwks_clients.clear()
    cb = _connector_callback(_client(), monkeypatch, lambda nonce: _work_token(nonce=nonce))
    _assert_refused_to_client(cb)
    text = " ".join(r.getMessage() for r in caplog.records)
    assert "oidc sign-in refused (microsoft): PyJWKClientError" in text
    assert "attacker-text" not in text


def test_a_sign_in_declined_at_the_provider_goes_back_to_the_client(env):
    # Clicking "Deny" at the provider, or being turned away there, returns with an error and no code.
    c = _client()
    state, _ = _start_and_capture(c)
    cb = c.get(
        "/oauth/oidc/callback",
        params={"error": "access_denied", "state": state},
        follow_redirects=False,
    )
    _assert_refused_to_client(cb)


def test_a_refusal_is_never_sent_to_a_redirect_the_allow_list_dropped(env, monkeypatch):
    # The refusal redirect is only for a redirect still allowed in this request; otherwise the bare
    # error body, as before.
    c = _client()
    state, nonce = _start_and_capture(c)
    monkeypatch.setattr(oauth_server, "_client_redirect_allowed", lambda *a, **k: False)
    cb = c.get(
        "/oauth/oidc/callback", params={"error": "access_denied", "state": state}, follow_redirects=False
    )
    assert cb.status_code == 400 and "location" not in cb.headers


@pytest.mark.parametrize("provider_error", ["temporarily_unavailable", "server_error"])
def test_a_provider_outage_on_the_callback_is_not_a_refusal(env, provider_error):
    c = _client()
    state, _ = _start_and_capture(c)
    cb = c.get(
        "/oauth/oidc/callback",
        params={"error": provider_error, "state": state},
        follow_redirects=False,
    )
    assert cb.status_code == 302
    q = parse_qs(urlparse(cb.headers["location"]).query)
    assert q["error"] == ["temporarily_unavailable"] and q["state"] == ["client-xyz"]


def test_a_redirect_with_its_own_query_keeps_it_and_gets_ours_as_separate_parameters():
    # The allow-list admits a redirect with a query string; ours must arrive as their own parameters.
    q_redirect = REDIRECT + "?tenant=demo"
    refused = oauth_server._refuse_to_client(
        {"redirect_uri": q_redirect, "client_state": "s1"}, "this account is not authorized"
    )
    q = parse_qs(urlparse(refused.headers["location"]).query)
    assert q["tenant"] == ["demo"] and q["error"] == ["access_denied"] and q["state"] == ["s1"]
    assert oauth_server._with_query(REDIRECT, "code=c") == REDIRECT + "?code=c"
    assert oauth_server._with_query(q_redirect, "code=c") == q_redirect + "&code=c"


# --- a refreshed id token: no nonce, bound to the account's subject -------------
#
# An id token from a refresh-token grant carries no sign-in nonce. `verify_refreshed_id_token` makes
# every other check `verify_id_token` makes and requires the subject the account is bound to instead.


def _refreshed(**overrides) -> str:
    """A Google id token as a refresh grant returns it: no nonce."""
    claims = {"iss": ISSUER, "aud": CLIENT_ID, "exp": 9_999_999_999, "sub": "google-sub-123"}
    claims |= {"email": "you@example.com", "email_verified": True, **overrides}
    claims = {k: v for k, v in claims.items() if v is not None}  # None drops a claim
    return jwt.encode(claims, _PRIV_PEM, algorithm="RS256", headers={"kid": "test"})


def test_refreshed_id_token_verifies_without_a_nonce(env):
    identity = oidc.verify_refreshed_id_token(
        oidc.provider("google"), _refreshed(), subject="google-sub-123"
    )
    assert identity == Identity(email="you@example.com", subject="google-sub-123")


def test_refreshed_id_token_ignores_a_nonce_it_happens_to_carry(env):
    # The original nonce is not known at refresh time, so one present is neither required nor read.
    p = oidc.provider("google")
    assert oidc.verify_refreshed_id_token(p, _refreshed(nonce="x"), subject="google-sub-123")


@pytest.mark.parametrize("subject", ["someone-else", "GOOGLE-SUB-123", "google-sub-123 ", "", "  "])
def test_refreshed_id_token_for_another_subject_is_refused(env, subject):
    with pytest.raises(ValueError, match="different account|no bound subject"):
        oidc.verify_refreshed_id_token(oidc.provider("google"), _refreshed(), subject=subject)


@pytest.mark.parametrize(
    "bad, error",
    [
        ({"aud": "someone-else"}, jwt.InvalidAudienceError),
        ({"iss": "https://evil.example.com"}, jwt.InvalidIssuerError),
        ({"exp": 1}, jwt.ExpiredSignatureError),
        ({"exp": None}, jwt.MissingRequiredClaimError),
        ({"sub": None}, jwt.MissingRequiredClaimError),
        ({"email_verified": False}, ValueError),
        ({"email": None}, ValueError),
    ],
)
def test_refreshed_id_token_keeps_the_sign_in_checks(env, bad, error):
    with pytest.raises(error):
        oidc.verify_refreshed_id_token(
            oidc.provider("google"), _refreshed(**bad), subject="google-sub-123"
        )


def test_refreshed_id_token_signed_by_another_key_is_refused(env):
    other = rsa.generate_private_key(public_exponent=65537, key_size=2048).private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    )
    claims = {"iss": ISSUER, "aud": CLIENT_ID, "exp": 9_999_999_999, "sub": "google-sub-123"}
    forged = jwt.encode(
        {**claims, "email": "you@example.com", "email_verified": True}, other, "RS256"
    )
    with pytest.raises(jwt.InvalidSignatureError):
        oidc.verify_refreshed_id_token(oidc.provider("google"), forged, subject="google-sub-123")


def test_sign_in_still_requires_the_nonce(env):
    # The refresh path must not have loosened sign-in: a nonce-less token is refused there.
    with pytest.raises(jwt.MissingRequiredClaimError):
        oidc.verify_id_token(oidc.provider("google"), _refreshed(), nonce="the-nonce")


def test_refreshed_id_token_on_common_keeps_the_tenant_checks(common):
    p = oidc.provider("microsoft")
    good = _work_token(xms_edov=True, nonce=None)
    assert oidc.verify_refreshed_id_token(p, good, subject="ms-work-sub").subject == "ms-work-sub"
    assert oidc.verify_refreshed_id_token(p, _personal_token(nonce=None), subject="ms-personal-sub")
    with pytest.raises(ValueError, match="domain is not verified"):
        oidc.verify_refreshed_id_token(p, _work_token(nonce=None), subject="ms-work-sub")
    with pytest.raises(ValueError, match="issuer does not match"):
        oidc.verify_refreshed_id_token(
            p,
            _work_token(xms_edov=True, nonce=None, iss=_issuer(MS_OTHER_TENANT)),
            subject="ms-work-sub",
        )
    with pytest.raises(ValueError, match="different account"):
        oidc.verify_refreshed_id_token(p, good, subject="ms-personal-sub")


def test_refreshed_id_token_on_consumers_refuses_a_work_tenant(consumers):
    p = oidc.provider("microsoft")
    assert oidc.verify_refreshed_id_token(p, _personal_token(nonce=None), subject="ms-personal-sub")
    with pytest.raises(ValueError, match="not a personal Microsoft account"):
        oidc.verify_refreshed_id_token(
            p, _personal_token(nonce=None, tid=MS_WORK_TENANT), subject="ms-personal-sub"
        )
