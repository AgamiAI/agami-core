"""The server's OAuth 2.1 authorize/token/register endpoints — what claude.ai's connector completes.

The transport's discovery metadata points here; this module is the actual provider:
`/oauth/register` (minimal RFC 7591), `/oauth/authorize` (login → authorization code), `/oauth/token`
(code + PKCE verifier → a self-signed HS256 JWT). Credentials are checked by `user_store.authenticate`;
the issued JWT is what the transport will trust once a follow-up change wires the token validator in.

Security invariants enforced here: authorization codes are single-use + short-lived; PKCE (S256) is
required; redirect URIs are allow-listed (see `_redirect_uri_acceptable`) at registration AND at every
use, so a code can't be sent to an attacker; the signing secret and tokens are never
logged or echoed in an error body. This module makes NO network call — it only mints/validates
locally and tells the browser where to redirect.
"""

from __future__ import annotations

import base64
import functools
import hashlib
import hmac
import inspect
import logging
import os
import re
import secrets
from datetime import datetime, timedelta, timezone
from typing import TYPE_CHECKING, Callable
from urllib.parse import SplitResult, parse_qs, urlencode, urlsplit
from uuid import uuid4

import jwt
import ui
from async_offload import run_blocking, run_refresh_check
from ports import Principal, RefreshRefused, clean_client_name
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from store import Store
from user_store import (
    authenticate_with_own_store,
    bind_oidc_subject,
    claim_pending_oidc,
    create_user,
    get_user,
    get_user_by_email,
)

if TYPE_CHECKING:
    from oidc import Identity  # for type hints only — runtime imports oidc lazily (egress module)

_CODE_TTL = timedelta(minutes=10)  # authorization codes are short-lived
_log = logging.getLogger(__name__)


def _ttl_from_env(var: str, default: timedelta) -> timedelta:
    """A token lifetime in seconds from `var`, else `default`. A missing / non-numeric / non-positive
    / out-of-range value all fall back to the default — so a typo or garbage can't zero out, blank, or
    overflow the lifetime. A valid positive value is honored as-is; tuning it is the operator's call."""
    try:
        seconds = int(os.environ.get(var, "").strip())
        if seconds <= 0:
            return default
        return timedelta(seconds=seconds)
    except (ValueError, OverflowError):
        # non-numeric / empty (ValueError) or absurdly large (OverflowError from timedelta) → default
        return default


def _access_ttl() -> timedelta:
    """Access-token (JWT) lifetime — short by design; a leaked one expires fast. Default 1h."""
    return _ttl_from_env("AGAMI_ACCESS_TOKEN_TTL", timedelta(hours=1))


def _refresh_ttl() -> timedelta:
    """Refresh-token lifetime — the *idle* window (an actively-refreshing session rotates forward
    indefinitely). Default 30 days."""
    return _ttl_from_env("AGAMI_REFRESH_TOKEN_TTL", timedelta(days=30))


def _refresh_token_mode() -> str:
    """How a refresh renews its token, config-selected (ACE-050) — both modes ship here, so
    agami-hosted picks its mode by flag, never a fork:
      - 'overwrite' (default): UPDATE the presented token's row in place → one row per session,
        no heap of dead tokens. Trades away stolen-token reuse detection (a replayed old token just
        finds no row → invalid_grant) — the accepted self-host tradeoff.
      - 'rotate': INSERT-new + revoke-old (keeps reuse detection), plus a cleanup of only *expired*
        revoked rows so it stops piling up. agami-hosted selects this.
    An unknown / blank value falls back to the 'overwrite' default."""
    mode = os.environ.get("AGAMI_REFRESH_TOKEN_MODE", "").strip().lower()
    return mode if mode in {"overwrite", "rotate"} else "overwrite"


# Claude's fixed OAuth callback (the connector redirects here after authorize). The .com host is the
# announced future move; allow both so the connection survives the switch.
_CLAUDE_CALLBACKS = (
    "https://claude.ai/api/mcp/auth_callback",
    "https://claude.com/api/mcp/auth_callback",
)

# ChatGPT's connector callbacks (OpenAI Apps SDK, "Authentication"). It uses the stable URI only for an
# authorization server that returns RFC 9207's `iss` in every authorization response; this one does
# not, so today ChatGPT sends the per-connection form `/connector/oauth/{callback_id}`. The id is one
# opaque path segment, held to URL-safe characters so nothing can ride along after it.
_CHATGPT_CALLBACK = "https://chatgpt.com/connector_platform_oauth_redirect"
_CHATGPT_CALLBACK_ID = re.compile(r"https://chatgpt\.com/connector/oauth/[A-Za-z0-9_-]+")

# RFC 8252 §7.3: a native app (Cursor, VS Code, a desktop MCP client) listens on a loopback port it
# picks at run time, so any port is allowed. Only plain http: loopback traffic never leaves the
# machine, and there is no certificate for these names. Any other http host is refused.
_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "::1", "localhost"})

# An operator's extra redirects: exact URIs, or https origins (`https://host[:port]`, which admit any
# path on that origin). Separated by commas and/or whitespace. No wildcards — an entry containing `*`
# is ignored rather than guessed at.
_EXTRA_REDIRECTS_ENV = "AGAMI_OAUTH_REDIRECT_URIS"


def _now() -> datetime:
    return datetime.now(timezone.utc)


# HS256 forgeability scales with secret weakness; RFC 7518 §3.2 wants a key ≥ the hash output.
_MIN_SECRET_BYTES = 32


def _signing_secret() -> str:
    """The HS256 signing secret. Required when the OAuth provider is active — fail fast (like
    PUBLIC_BASE_URL) rather than mint a token under a weak/absent key."""
    secret = os.environ.get("AGAMI_SIGNING_SECRET", "")
    if not secret:
        raise RuntimeError(
            "AGAMI_SIGNING_SECRET must be set to issue OAuth tokens (the deploy generates it)."
        )
    if len(secret.encode()) < _MIN_SECRET_BYTES:
        raise RuntimeError(
            f"AGAMI_SIGNING_SECRET must be at least {_MIN_SECRET_BYTES} bytes (HS256 strength)."
        )
    return secret


def issue_jwt(subject: str, *, sid: str | None = None, client: dict[str, str] | None = None) -> str:
    """A self-signed HS256 JWT for `subject` — the Bearer token the transport will accept.

    `sid` identifies the CLIENT AUTHORIZATION this token belongs to, so one login driving two clients is
    distinguishable per request (see `_session_id`). Omitted when there is none — a token minted outside
    the OAuth flow (a script, a test, an operator's hand-rolled bearer) carries exactly the claims it
    always did, and consumers must treat its absence as "no session", never as an error.

    `client` is the registered app this token was issued to (#737), as `_client_claim` builds it:
    `{"id": <client_id>, "name": <display name>}`, with `name` absent when the app registered none.
    Signed with everything else, so it cannot be altered without failing validation, and read back
    without a database lookup. Omitted outside the OAuth flow, exactly like `sid`.
    """
    from mcp_http import public_base_url  # lazy: mcp_http imports these handlers at module load

    now = _now()
    payload = {
        "sub": subject,
        "iss": public_base_url(),
        "iat": int(now.timestamp()),
        "exp": int((now + _access_ttl()).timestamp()),
    }
    # Same rule as `validate_token`'s read: a non-string or blank value is "no session", so it must not
    # be minted either. Otherwise a whitespace-only `sid` would ship in the token and then normalize away
    # on the way back in — a claim that exists on the wire but never reaches a consumer.
    if isinstance(sid, str) and sid.strip():
        payload["sid"] = sid
    if client:
        payload["client"] = client
    return jwt.encode(payload, _signing_secret(), algorithm="HS256")


class JwtAuthProvider:
    """Validates the self-signed HS256 JWTs `issue_jwt` mints — the transport's real token gate.

    Conforms structurally to the `ports.AuthProvider` protocol (validate_token → Principal | None).
    Pins the algorithm to HS256 (no `alg=none`/confusion), requires sub/exp/iss, and checks the
    issuer == PUBLIC_BASE_URL. Any bad/expired/forged token returns None (fail closed → 401)."""

    def validate_token(self, token: str) -> Principal | None:
        from mcp_http import public_base_url  # lazy: avoid the import cycle

        try:
            claims = jwt.decode(
                token,
                _signing_secret(),
                algorithms=["HS256"],
                issuer=public_base_url(),
                options={"require": ["exp", "sub", "iss"]},
            )
        except Exception:
            # Invalid signature, expired, wrong issuer, malformed, or no secret → reject.
            return None
        sub = claims.get("sub")
        # `Principal.subject` is a str — reject a non-string or blank sub rather than carry a
        # malformed identity forward.
        if not isinstance(sub, str) or not sub.strip():
            return None
        # `sid` is OPTIONAL and deliberately absent from the `require` list above: tokens minted before
        # this claim existed, and any minted outside the OAuth flow, must keep validating. A malformed
        # one degrades to None (no session) rather than rejecting an otherwise-valid token.
        sid = claims.get("sid")
        return Principal(
            subject=sub,
            session_id=sid if isinstance(sid, str) and sid.strip() else None,
            client=_client_from_claims(claims),
        )


def _client_from_claims(claims: dict) -> str | None:
    """The calling app's display name off a validated token's `client` claim, or None.

    Optional for the reason `sid` is: a token minted before the claim existed, or outside the OAuth
    flow, has none and must keep validating. Cleaned again on the way out even though this server
    cleaned it on the way in, so a malformed claim degrades to "not recorded" and never to a raw
    value or a rejected token."""
    client = claims.get("client")
    return clean_client_name(client.get("name")) if isinstance(client, dict) else None


def _b64url_nopad(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


def _verify_pkce(code_verifier: str, code_challenge: str | None) -> bool:
    """PKCE S256: the challenge must equal base64url(sha256(verifier)), compared constant-time."""
    if not code_verifier or not code_challenge:
        return False
    expected = _b64url_nopad(hashlib.sha256(code_verifier.encode()).digest())
    return hmac.compare_digest(expected, code_challenge)


def _same_origin(a: str, b: str) -> bool:
    """Scheme + host(:port) equality. NOT a string prefix — `startswith` would accept
    `https://host.com.evil.com` for a base of `https://host.com` (an open redirect)."""
    pa, pb = urlsplit(a), urlsplit(b)
    return bool(pa.scheme) and pa.scheme == pb.scheme and pa.netloc == pb.netloc


def _parses(uri: str) -> bool:
    try:
        urlsplit(uri).port  # noqa: B018 — raises on a malformed host or port
    except ValueError:
        return False
    return True


@functools.lru_cache(maxsize=8)
def _parse_extra_redirects(raw: str) -> tuple[str, ...]:
    """The usable entries of one value of the setting. Cached per value: the setting is read on every
    request, and an unparseable entry is warned about once rather than on each of them."""
    entries = [e for e in re.split(r"[\s,]+", raw) if e and "*" not in e]
    usable = tuple(e for e in entries if _parses(e))
    if len(usable) < len(entries):
        # A typo in one entry must not turn every registration and sign-in into a 500, so it is
        # dropped and the rest still apply. The entry itself is not logged: an operator may have
        # pasted a URI with credentials in it.
        _log.warning(
            "%s: ignoring %d entry(ies) that do not parse as a URI",
            _EXTRA_REDIRECTS_ENV,
            len(entries) - len(usable),
        )
    return usable


def _extra_redirect_entries() -> tuple[str, ...]:
    return _parse_extra_redirects(os.environ.get(_EXTRA_REDIRECTS_ENV, ""))


def _is_https_origin(entry: str) -> bool:
    parts = urlsplit(entry)
    return (
        parts.scheme == "https"
        and bool(parts.hostname)
        and "@" not in parts.netloc
        and parts.path in ("", "/")
        and not parts.query
        and not parts.fragment
        and "?" not in entry
        and "#" not in entry
    )


def _operator_allows(redirect_uri: str) -> bool:
    for entry in _extra_redirect_entries():
        if redirect_uri == entry:
            return True
        if _is_https_origin(entry) and _same_origin(redirect_uri, entry):
            return True
    return False


def _is_loopback(parts: SplitResult) -> bool:
    return parts.scheme == "http" and parts.hostname in _LOOPBACK_HOSTS


def _redirect_uri_acceptable(redirect_uri: str) -> bool:
    """The one allow-list for where an authorization code may be sent. `/oauth/register` is
    unauthenticated, so the fact that a client registered a URI says nothing about who owns it: both
    registration and every use of a registered URI must pass this.

    Accepted: Claude's callbacks; ChatGPT's connector callbacks; a URI on PUBLIC_BASE_URL's origin; an
    http loopback URI on any port (RFC 8252 §7.3); and the operator's `AGAMI_OAUTH_REDIRECT_URIS`.
    Always refused: a fragment (RFC 6749 §3.1.2), userinfo (`https://trusted@evil/` reads as trusted),
    whitespace (the stored list is space-separated), and anything that does not parse."""
    from mcp_http import public_base_url

    if not redirect_uri or "#" in redirect_uri or any(c.isspace() for c in redirect_uri):
        return False
    if not _parses(redirect_uri):  # a malformed host or port must refuse, not 500
        return False
    parts = urlsplit(redirect_uri)
    if "@" in parts.netloc:
        return False
    if redirect_uri in _CLAUDE_CALLBACKS or redirect_uri == _CHATGPT_CALLBACK:
        return True
    if _CHATGPT_CALLBACK_ID.fullmatch(redirect_uri):
        return True
    if _is_loopback(parts):
        return True
    if _same_origin(redirect_uri, public_base_url()):
        return True
    return _operator_allows(redirect_uri)


def _redirect_allowed(redirect_uri: str, registered: str | None) -> bool:
    """May an authorization code for this client go to `redirect_uri`? Claude's callback and a
    same-origin URI under PUBLIC_BASE_URL need no registration; anything else must be one the client
    registered (exact match). Either way it must pass `_redirect_uri_acceptable` — a registered URI is
    never trusted on its own, so a client registered with an attacker's URI before the allow-list
    existed stops working here instead of receiving codes."""
    from mcp_http import public_base_url

    if not _redirect_uri_acceptable(redirect_uri):
        return False
    if redirect_uri in _CLAUDE_CALLBACKS:
        return True
    if registered and redirect_uri in registered.split():
        return True
    return _same_origin(redirect_uri, public_base_url())


def _client_redirect_allowed(store: Store, client_id: str, redirect_uri: str) -> bool:
    """`_redirect_allowed` against the redirect URIs `client_id` registered (none if it is unknown)."""
    rows = store.query("SELECT redirect_uris FROM oauth_client WHERE client_id = ?", (client_id,))
    return _redirect_allowed(redirect_uri, rows[0]["redirect_uris"] if rows else None)


async def _form(request: Request) -> dict[str, str]:
    """Parse an application/x-www-form-urlencoded body without pulling in python-multipart."""
    body = (await request.body()).decode()
    return {k: v[0] for k, v in parse_qs(body).items()}


def _oauth_error(error: str, description: str, status: int = 400) -> JSONResponse:
    # OAuth-style error; never includes a token, secret, or the submitted password.
    return JSONResponse({"error": error, "error_description": description}, status_code=status)


def _open_store() -> Store | None:
    return Store.from_env()


async def register(request: Request) -> Response:
    """Minimal RFC 7591 dynamic client registration — mint a client_id so the connector can proceed.
    Full DCR (client auth, rotation) is deferred."""
    store = _open_store()
    if store is None:
        return _oauth_error("server_error", "no datastore configured", status=500)
    try:
        try:
            body = await request.json()
        except Exception:
            body = {}
        # Valid JSON need not be an object; an array, string, number or null would otherwise raise on
        # `.get` and answer 500. Treated as no fields, so it is refused below for naming no redirect_uri.
        if not isinstance(body, dict):
            body = {}
        redirect_uris = body.get("redirect_uris") or []
        if not isinstance(redirect_uris, list) or not all(
            isinstance(u, str) for u in redirect_uris
        ):
            return _oauth_error("invalid_request", "redirect_uris must be a list of strings")
        # RFC 7591 §2: the authorization code is the only flow served here, so a client must name
        # where its codes go — one with none could never be sent a code.
        if not redirect_uris:
            return _oauth_error("invalid_redirect_uri", "at least one redirect_uri is required")
        if not all(_redirect_uri_acceptable(u) for u in redirect_uris):
            # Refuse the whole registration (RFC 7591 §3.2.2) rather than silently drop a URI the
            # client will later try to use. The description never echoes the submitted value.
            return _oauth_error("invalid_redirect_uri", "a redirect_uri is not on the allow-list")
        client_id = uuid4().hex
        # The app's own name for itself (#737), kept so each call can say which app made it. Cleaned
        # rather than validated: a missing, malformed or over-long name is no reason to refuse a
        # connector, and nothing about it is echoed back — the response below never carries it.
        client_name = clean_client_name(body.get("client_name"))
        store.execute(
            "INSERT INTO oauth_client (client_id, redirect_uris, created, client_name) "
            "VALUES (?, ?, ?, ?)",
            (client_id, " ".join(redirect_uris), _now().isoformat(), client_name),
        )
        store.commit()
        return JSONResponse(
            {
                "client_id": client_id,
                "redirect_uris": redirect_uris,
                "token_endpoint_auth_method": "none",
            },
            status_code=201,
        )
    finally:
        store.close()


_OAUTH_CONTEXT_KEYS = ("client_id", "redirect_uri", "code_challenge", "state")


def _login_form(
    params: dict[str, str], error: str = "", providers: tuple[str, ...] = ()
) -> HTMLResponse:
    """The branded sign-in page: optional 'Continue with <provider>' buttons + a username/password
    form, carrying the OAuth context forward as hidden fields. Every interpolated value is escaped
    (these are attacker-influenceable query/body params landing in HTML)."""
    return HTMLResponse(login_body_html(params, error=error, providers=providers, wrap=True))


def _client_label(redirect_uri: str) -> str | None:
    """A friendly name for the connecting client, derived from its callback. claude.ai/.com → 'Claude';
    otherwise None (we don't store a per-client name, so show a generic sign-in)."""
    if "claude.ai" in redirect_uri or "claude.com" in redirect_uri:
        return "Claude"
    return None


def login_body_html(
    params: dict[str, str], *, error: str = "", providers: tuple[str, ...] = (), wrap: bool = False
) -> str:
    """The sign-in page HTML (the inner body, or the full page when `wrap`). Split out so previews can
    render it with sample values without going through a request."""
    carried = {k: params.get(k, "") for k in _OAUTH_CONTEXT_KEYS}
    alert = f'<div class="alert error">{ui.esc(error)}</div>' if error else ""
    client = _client_label(params.get("redirect_uri", ""))
    # Consent banner mirrors the web app: a quiet "Allow <client> to connect to your data". When the
    # client isn't a recognised AI assistant we just show the logo (no banner) — no filler text.
    #
    # "connect to" rather than "access": what is being granted is a connection the person can see and
    # remove, not a handover of the data itself. On a screen somebody reads in two seconds before
    # deciding, the difference between those two readings is the whole decision.
    consent = (
        f'<div class="consent"><p class="small">Allow</p>'
        f'<p class="who">{ui.esc(client)}</p>'
        f'<p class="small">to connect to your data</p></div>'
        if client
        else ""
    )
    if providers:
        # OIDC deployment — the auth method is the configured provider(s) for everyone; no password
        # surface (the OIDC buttons carry the OAuth context to /oauth/oidc/start to resume after the IdP).
        buttons = "".join(
            ui.provider_button(key, f"/oauth/oidc/start?{urlencode({**carried, 'provider': key})}")
            for key in providers
        )
        methods = f'<div class="providers">{buttons}</div>'
    else:
        # Password deployment — the email/password form (the OAuth context rides as hidden fields).
        hidden = "".join(
            f'<input type="hidden" name="{k}" value="{ui.esc(params.get(k, ""))}">'
            for k in _OAUTH_CONTEXT_KEYS
        )
        methods = f"""<form method="post">{hidden}
<label for="u">Email</label>
<input id="u" name="username" type="email" autocomplete="email" placeholder="you@example.com">
<label for="p">Password</label>
<input id="p" name="password" type="password" autocomplete="current-password" placeholder="••••••••">
<button class="btn" type="submit" style="margin-top:22px">Sign in</button>
</form>"""
    body = f"{consent}\n{alert}{methods}"
    return ui.auth_page("Sign in", body) if wrap else body


async def authorize(request: Request) -> Response:
    """GET → the login form (carrying the OAuth params); POST → verify credentials and redirect to
    the client with a fresh authorization code, or re-render with an error."""
    import oidc

    providers = tuple(oidc.available_providers())
    if request.method == "GET":
        return _login_form(dict(request.query_params), providers=providers)

    form = await _form(request)
    store = _open_store()
    if store is None:
        return _oauth_error("server_error", "no datastore configured", status=500)
    try:
        redirect_uri = form.get("redirect_uri", "")
        client_id = form.get("client_id", "")
        # Validate the redirect target BEFORE authenticating — never send a code to an unvetted URL.
        if not _client_redirect_allowed(store, client_id, redirect_uri):
            return _oauth_error("invalid_request", "redirect_uri not allowed")
        # PKCE is mandatory: reject a missing challenge now rather than persist a code that could
        # never be redeemed (the token step requires a verifier that matches it).
        code_challenge = form.get("code_challenge", "")
        if not code_challenge:
            return _oauth_error("invalid_request", "code_challenge is required (PKCE)")

        # Deployment-wide method: in an OIDC deployment the connector is provider-only — refuse a
        # (crafted) password POST server-side, not just by hiding the form. The admin's password
        # break-glass lives on the separate /admin/login surface, not here.
        if providers:
            return _login_form(form, providers=providers)

        # The whole credential check (DB reads + the ~50-100 ms argon2 verify) runs off the event loop so a
        # login never freezes concurrent requests (ACE-048). It opens its OWN Store in the worker thread — the
        # handler's loop-thread `store` (used above and below) is never shared across threads.
        principal = await run_blocking(
            authenticate_with_own_store, form.get("username", ""), form.get("password", "")
        )
        if principal is None:
            return _login_form(form, error="Invalid username or password.", providers=providers)

        return _issue_authorization_code(
            store,
            client_id=client_id,
            redirect_uri=redirect_uri,
            code_challenge=code_challenge,
            username=principal.subject,
            client_state=form.get("state", ""),
        )
    finally:
        store.close()


def _cleanup_spent_codes(store: Store) -> None:
    """Remove used or expired one-time authorization codes (ACE-050). They're single-use, short-lived
    tickets — once used or past `expires_at` they carry no information and only pile up. Valid, unused
    codes are untouched. Run opportunistically on the authorize chokepoint (no background job);
    staged with the caller's commit."""
    store.execute(
        "DELETE FROM oauth_state WHERE used = 1 OR expires_at < ?",
        (_now().isoformat(),),
    )


def _with_query(redirect_uri: str, query: str) -> str:
    """Append our parameters to a client redirect. The allow-list admits a redirect that already has a
    query string, and a second `?` would fold our parameters into its last value, so the client would
    see no `code` or `error` at all (RFC 6749 §3.1.2 keeps the registered query and adds to it)."""
    return f"{redirect_uri}{'&' if '?' in redirect_uri else '?'}{query}"


def _issue_authorization_code(
    store: Store,
    *,
    client_id: str,
    redirect_uri: str,
    code_challenge: str,
    username: str,
    client_state: str,
) -> Response:
    """Mint a fresh authorization code for an authenticated user and 302 back to the client. Shared
    by the password path and the OIDC callback so both resume the same OAuth token exchange.

    The redirect is checked again here, at the one place a code is minted, so no caller can deliver a
    code without the allow-list: the OIDC callback's redirect comes from a state signed up to ten
    minutes earlier, under whatever allow-list was in force then. A refusal is a plain error body,
    never a redirect to the URI that was refused."""
    if not _client_redirect_allowed(store, client_id, redirect_uri):
        return _oauth_error("invalid_request", "redirect_uri not allowed")
    code = secrets.token_urlsafe(32)
    _cleanup_spent_codes(store)  # clear spent/expired tickets while we're here (ACE-050)
    store.execute(
        "INSERT INTO oauth_state (code, client_id, redirect_uri, code_challenge, username, "
        "expires_at, used, created) VALUES (?, ?, ?, ?, ?, ?, 0, ?)",
        (
            code,
            client_id,
            redirect_uri,
            code_challenge,
            username,
            (_now() + _CODE_TTL).isoformat(),
            _now().isoformat(),
        ),
    )
    store.commit()
    query = urlencode({"code": code, "state": client_state})
    return RedirectResponse(_with_query(redirect_uri, query), status_code=302)


def _hash_token(token: str) -> str:
    """Refresh tokens are stored as their sha256 hex, never in plaintext — a DB read can't mint one."""
    return hashlib.sha256(token.encode()).hexdigest()


def _session_id(family: str) -> str:
    """The `sid` claim for a refresh-token lineage — a stable, opaque handle for ONE client authorization.

    Derived from the family rather than being the family, because the family is the key reuse detection
    burns on (`WHERE family = ?`) and it should not leave the server. A hash keeps what callers actually
    need — the same value for every token in a lineage, a different value per authorization — while giving
    a client that decodes its own JWT nothing it can present anywhere.

    Why the FAMILY and not a per-token id: the family survives rotation ('rotate' carries it into the
    successor row, 'overwrite' never rewrites the column), whereas a per-token id would change on every
    refresh. Anything keyed on it would silently reset each time the access token renewed — which for an
    active-org selection means quietly moving the user to a different tenant.

    An IDENTITY, not a liveness signal: reuse detection can burn a family while access tokens carrying its
    `sid` are still unexpired, and `validate_token` does no DB lookup. Never treat a `sid` as proof that
    the underlying authorization is still live.
    """
    return hashlib.sha256(family.encode()).hexdigest()[:16]


def _issue_refresh_token(
    store: Store, *, client_id: str, username: str, family: str | None = None
) -> tuple[str, str]:
    """Mint + persist (hash only) a refresh token for `username`, in `family` (a fresh lineage when
    None). The caller commits. Returns (plaintext token, resolved family) — the token is the only place
    it ever exists, and the family is returned because a NEW lineage is minted here and the caller
    otherwise has no way to learn it (it is needed for the access token's `sid`)."""
    token = secrets.token_urlsafe(32)
    resolved_family = family or secrets.token_urlsafe(16)
    store.execute(
        "INSERT INTO oauth_refresh_token (token_hash, family, client_id, username, expires_at, "
        "revoked, created) VALUES (?, ?, ?, ?, ?, 0, ?)",
        (
            _hash_token(token),
            resolved_family,
            client_id,
            username,
            (_now() + _refresh_ttl()).isoformat(),
            _now().isoformat(),
        ),
    )
    return token, resolved_family


def _cleanup_expired_revoked(store: Store) -> None:
    """Prune only EXPIRED revoked refresh rows ('rotate' mode, ACE-050). A revoked row's sole
    remaining purpose is stolen-token reuse detection, which can only fire inside the token's
    validity window — once it's past `expires_at` the row is pure dead weight, so removing it loses
    no theft signal while stopping the revoked-row heap from growing forever. Staged with the
    caller's transaction (committed by `_token_response`)."""
    store.execute(
        "DELETE FROM oauth_refresh_token WHERE revoked = 1 AND expires_at < ?",
        (_now().isoformat(),),
    )


def _client_claim(store: Store, client_id: str) -> dict[str, str] | None:
    """The `client` claim for a token issued to `client_id`: its id and registered name (#737).

    Read from `oauth_client` at every issue — the first one and every refresh — because the refresh
    row keeps the `client_id` and registration never changes the name, so a renewed token names the
    same app its predecessor did without the claim having to be copied anywhere. None when there is no
    client id or it was never registered: an authorize can name an id nobody registered, and that
    caller-chosen text has no business riding a signed token as though the server vouched for it."""
    if not client_id:
        return None
    rows = store.query("SELECT client_name FROM oauth_client WHERE client_id = ?", (client_id,))
    if not rows:
        return None
    claim = {"id": client_id}
    name = clean_client_name(rows[0]["client_name"])
    if name:
        claim["name"] = name
    return claim


def _token_body(
    username: str, refresh_token: str, family: str, client: dict[str, str] | None = None
) -> JSONResponse:
    """The OAuth token response body: a fresh access JWT + the given refresh token.

    `family` is the refresh lineage this token belongs to; it rides the JWT as a hashed `sid` so the
    server can tell one client authorization from another on a later request. `client` is the app it
    was issued to (`_client_claim`)."""
    return JSONResponse(
        {
            "access_token": issue_jwt(username, sid=_session_id(family), client=client),
            "token_type": "Bearer",
            "expires_in": int(_access_ttl().total_seconds()),
            "refresh_token": refresh_token,
        }
    )


def _token_response(
    store: Store,
    *,
    username: str,
    client_id: str,
    family: str | None,
    client: dict[str, str] | None,
) -> JSONResponse:
    """The shared token body for the INSERT path (initial issue + 'rotate' refresh): mint a NEW
    refresh row, then commit it together with whatever the caller already staged (code burn /
    rotate / expired-revoked cleanup).

    `client` is the claim the caller resolved with `_client_claim` BEFORE staging anything: a lookup
    that fails after the commit would answer 500 with the code already burned or the old refresh token
    already revoked, so the retry is refused — and in 'rotate' mode trips reuse detection and burns the
    family. Resolved first, a failed lookup changes nothing."""
    refresh_token, resolved_family = _issue_refresh_token(
        store, client_id=client_id, username=username, family=family
    )
    store.commit()
    # `resolved_family`, not `family`: on the authorization_code path the caller passes None and the
    # lineage is minted inside — so this is the only frame that knows it.
    return _token_body(username, refresh_token, resolved_family, client=client)


async def token(request: Request) -> Response:
    """The OAuth token endpoint — dispatch by grant. `authorization_code` exchanges a code (+ PKCE)
    for an access JWT + a refresh token; `refresh_token` renews without re-login (RFC 6749 §6)."""
    form = await _form(request)
    grant = form.get("grant_type")
    store = _open_store()
    if store is None:
        return _oauth_error("server_error", "no datastore configured", status=500)
    try:
        if grant == "authorization_code":
            return _grant_authorization_code(store, form)
        if grant == "refresh_token":
            return await _grant_refresh_token(store, form)
        return _oauth_error(
            "unsupported_grant_type", "only authorization_code and refresh_token are supported"
        )
    finally:
        store.close()


def _grant_authorization_code(store: Store, form: dict[str, str]) -> Response:
    """Exchange an authorization code + PKCE verifier for a token pair. Enforces single-use, expiry,
    redirect match, and PKCE — any failure is a 400 with no token in the body."""
    rows = store.query("SELECT * FROM oauth_state WHERE code = ?", (form.get("code", ""),))
    row = rows[0] if rows else None
    if row is None or row["used"]:
        return _oauth_error("invalid_grant", "code is invalid or already used")
    if _now().isoformat() > row["expires_at"]:
        return _oauth_error("invalid_grant", "code has expired")
    if form.get("redirect_uri", "") != (row["redirect_uri"] or ""):
        return _oauth_error("invalid_grant", "redirect_uri mismatch")
    if not _verify_pkce(form.get("code_verifier", ""), row["code_challenge"]):
        return _oauth_error("invalid_grant", "PKCE verification failed")
    # Confirm we can sign (secret present AND strong enough) BEFORE burning the code, so a
    # misconfigured server doesn't consume the code on a request it can't fulfil.
    try:
        _signing_secret()
    except RuntimeError:
        return _oauth_error("server_error", "token signing is not configured", status=500)

    # Read before the code is burned, so a failed lookup leaves the code usable (see _token_response).
    client = _client_claim(store, row["client_id"] or "")
    # Single-use, atomically: only the request that flips used 0→1 may issue a token. The
    # conditional UPDATE + rowcount check closes the read-then-write race two concurrent exchanges
    # would otherwise win together (double-issued tokens for one code). Committed with the refresh
    # insert in _token_response, so code-burn and token issuance are one transaction.
    burned = store.execute(
        "UPDATE oauth_state SET used = 1 WHERE code = ? AND used = 0", (row["code"],)
    )
    if burned.rowcount != 1:
        store.commit()
        return _oauth_error("invalid_grant", "code is invalid or already used")
    return _token_response(
        store,
        username=row["username"],
        client_id=row["client_id"] or "",
        family=None,
        client=client,
    )


async def _grant_refresh_token(store: Store, form: dict[str, str]) -> Response:
    """Renew an access token from a refresh token (RFC 6749 §6), replacing the presented token with a
    successor. How that successor is persisted is set by `AGAMI_REFRESH_TOKEN_MODE` (ACE-050):
    'overwrite' (default) updates the row in place (one row per session); 'rotate' revokes-old +
    issues-new and keeps OAuth 2.1 reuse detection (a replay of a revoked token burns the family).
    Validation (lookup, revoked/expiry/client checks) is identical for both, and so is the consumer's
    refresh check, asked between validation and renewal (`set_refresh_check`)."""
    checked = _check_refresh_token(store, form)
    if isinstance(checked, Response):
        return checked
    refused = await _ask_refresh_check(store, checked)
    if refused is not None:
        return refused
    return _renew_refresh_token(store, checked)


def _check_refresh_token(store: Store, form: dict[str, str]) -> Response | dict:
    """The presented token's row once it is known, live, unexpired and the caller's, or the error to
    answer. Changes nothing, except burning the family when a revoked token is replayed."""
    presented = form.get("refresh_token", "")
    if not presented:
        return _oauth_error("invalid_request", "refresh_token is required")
    # Confirm we can sign BEFORE mutating a token row, mirroring the auth-code path.
    try:
        _signing_secret()
    except RuntimeError:
        return _oauth_error("server_error", "token signing is not configured", status=500)

    rows = store.query(
        "SELECT * FROM oauth_refresh_token WHERE token_hash = ?", (_hash_token(presented),)
    )
    row = rows[0] if rows else None
    if row is None:
        return _oauth_error("invalid_grant", "refresh token is invalid")
    if row["revoked"]:
        # We got here because the token was ALREADY revoked when we read it — i.e. it was rotated (or
        # stolen) and is being replayed *after* that rotation committed. Burn the whole family so a
        # thief and the victim both lose it. NOTE this is a different case from a truly-concurrent
        # double-use (two requests that both read revoked=0): that loser never reaches here — it's
        # caught by the atomic rowcount guard in `_renew_refresh_token` and gets a plain invalid_grant, no family kill. A
        # client that loses a rotation response and retries the old token DOES land here — one re-login
        # is the accepted cost of theft detection (see ACE-033 Decisions; OAuth 2.1 reuse detection).
        store.execute(
            "UPDATE oauth_refresh_token SET revoked = 1 WHERE family = ?", (row["family"],)
        )
        store.commit()
        return _oauth_error("invalid_grant", "refresh token has been revoked")
    if _now().isoformat() > row["expires_at"]:
        return _oauth_error("invalid_grant", "refresh token has expired")
    # Bind to the issuing client only when we have a client_id on BOTH sides — RFC 6749 §6 doesn't
    # require client_id for a public client, and an authorize can complete without one (so the token's
    # stored client_id may be blank). Enforce the match only when both are present; a missing one on
    # either side just skips the check (the token secret + hash-at-rest are the real gate). Requiring
    # them to match when one is blank would spuriously reject a client that authorized without a
    # client_id but refreshes with one.
    client_id = form.get("client_id", "")
    stored_client = row["client_id"] or ""
    if client_id and stored_client and client_id != stored_client:
        return _oauth_error("invalid_grant", "client mismatch")
    return row


def _renew_refresh_token(store: Store, row: dict) -> Response:
    """Replace the validated `row` with a successor and answer the new token pair."""
    stored_client = row["client_id"] or ""
    # Read before either mode rewrites or revokes the presented token, so a failed lookup leaves it
    # usable (see _token_response).
    client = _client_claim(store, stored_client)

    if _refresh_token_mode() == "overwrite":
        # Overwrite in place: the presented row BECOMES the successor (new hash + expiry), so a
        # session keeps exactly one row and no dead-token heap accumulates (ACE-050). The atomic
        # `revoked = 0` guard still closes the double-rotate race. Reuse detection is forgone — a
        # replayed old token now simply finds no row (invalid_grant), not a family burn.
        new_token = secrets.token_urlsafe(32)
        rotated = store.execute(
            "UPDATE oauth_refresh_token SET token_hash = ?, expires_at = ? "
            "WHERE token_hash = ? AND revoked = 0",
            (_hash_token(new_token), (_now() + _refresh_ttl()).isoformat(), row["token_hash"]),
        )
        if rotated.rowcount != 1:
            store.commit()
            return _oauth_error("invalid_grant", "refresh token is invalid")
        store.commit()
        # The UPDATE above rewrites only token_hash + expires_at, so the lineage is unchanged — the
        # renewed access token keeps the same `sid` its predecessor carried.
        return _token_body(row["username"], new_token, row["family"], client=client)

    # 'rotate' mode: revoke the presented token and issue a successor in the same family, keeping the
    # revoked row for stolen-token reuse detection. Atomic: only the request that flips revoked 0→1
    # may renew (closes the double-rotate race); a loser here gets a plain invalid_grant, NOT family
    # revocation (it's a race, not a replay). Prune only already-expired revoked rows so the heap
    # stops growing without losing any live theft signal.
    burned = store.execute(
        "UPDATE oauth_refresh_token SET revoked = 1 WHERE token_hash = ? AND revoked = 0",
        (row["token_hash"],),
    )
    if burned.rowcount != 1:
        store.commit()
        return _oauth_error("invalid_grant", "refresh token is invalid")
    _cleanup_expired_revoked(store)
    return _token_response(
        store,
        username=row["username"],
        client_id=row["client_id"] or "",
        family=row["family"],
        client=client,
    )


# The composition-root refresh check. None (the default) means a valid refresh token renews with no
# further question, exactly as before the seam existed. Process-global like `tools._INJECTED_EXECUTOR`:
# the check is a composition-root singleton, while the answer it gives is per grant.
_REFRESH_CHECK: Callable[[str], None] | None = None


def set_refresh_check(check: Callable[[str], None] | None) -> None:
    """Register (or clear) the check every refresh-token grant asks before it renews.

    `check(username)` runs after core has validated the presented refresh token (known, unrevoked,
    unexpired, the caller's) and before it rotates or issues anything. Returning None means allow;
    returning anything else is a fault (below), so a check that answers `False` cannot be read as a
    yes. Raising
    `ports.RefreshRefused` means refuse: the grant answers `invalid_grant`, which sends the client
    back through sign-in, and the presented token's family is revoked. Any other exception is a fault,
    not a decision: the grant answers 500 `server_error`, issues nothing and revokes nothing, so the
    client can retry with the same token.

    It must be a plain synchronous function: it runs on a worker thread from a small pool of its own
    (`async_offload.run_refresh_check`), so it may make a blocking network call without holding the
    threads token validation runs on, and an `async def` or async generator is refused here because
    nothing on that thread would iterate or await it. Core reads no database row while it runs, so a
    slow check holds no transaction open, and the renewal re-checks the token after it returns: a
    token revoked meanwhile is still refused. **It must fail open:** a provider that times out, errors or cannot be
    reached says nothing about the person, and treating that as a refusal would sign everyone out
    whenever the provider has a bad minute. Raise `RefreshRefused` only on a definite answer that the
    person no longer qualifies, and let a transient failure return (allow). Called by
    `mcp_http.create_app` from `adapters.refresh_check`; an embedder with no HTTP app may call it
    directly."""
    global _REFRESH_CHECK
    if check is not None and not callable(check):
        # Fail at registration, like `tools.set_statement_limits_provider`: a malformed adapter should
        # stop the app being built, not surface as a 500 on every renewal.
        raise TypeError("refresh check must be callable: (username) -> None")
    if check is not None and _is_async_callable(check):
        # Called on a worker thread, an async check returns a coroutine nobody awaits: its body never
        # runs and the renewal is allowed. Refuse it now rather than fail open on every grant.
        raise TypeError(
            "refresh check must be a plain synchronous function: (username) -> None, not async"
        )
    _REFRESH_CHECK = check


def _is_async_callable(fn: object) -> bool:
    """Whether calling `fn` yields a coroutine or an async generator: an `async def`, an object with
    such a `__call__`, or a `functools.partial` around either."""
    while isinstance(fn, functools.partial):
        fn = fn.func
    call = getattr(fn, "__call__", None)
    return any(inspect.iscoroutinefunction(f) or inspect.isasyncgenfunction(f) for f in (fn, call))


async def _ask_refresh_check(store: Store, row: dict) -> Response | None:
    """None to proceed with the renewal, or the error to answer because the registered check refused
    the grant or failed. With no check registered this returns at once, without awaiting anything."""
    check = _REFRESH_CHECK
    if check is None:
        return None
    # Postgres opened a transaction for the validating SELECT, and it would sit idle-in-transaction
    # for as long as the provider takes. Nothing was written, so ending it loses nothing; the renewal
    # starts a fresh one and its `revoked = 0` guard re-checks the token after the gap.
    store.commit()
    try:
        result = await run_refresh_check(check, row["username"])
        if result is not None:
            # Only None is an allow. A sync wrapper can still hand back a coroutine whose body never
            # ran, and a `return False` meant no: either way this is no answer, so a fault.
            if inspect.iscoroutine(result):
                result.close()
            raise TypeError(
                f"refresh check returned {type(result).__name__}; it must return None or raise"
            )
    except RefreshRefused as exc:
        # The whole family, not just this row: the refusal is about the person, so no token in this
        # lineage should renew again. Other lineages (other apps) are asked on their own renewal.
        store.execute(
            "UPDATE oauth_refresh_token SET revoked = 1 WHERE family = ?", (row["family"],)
        )
        store.commit()
        # The reason is the consumer's and may name a group or a provider; it stays in the log.
        # The family is the session's lineage id, which correlates this line with the grant's other
        # log lines without naming the person.
        _log.info("refresh refused by the refresh check (family %s): %s", row["family"], exc)
        return _oauth_error("invalid_grant", "sign in again to continue")
    except Exception:
        # Not a refusal, so not a reason to revoke anything; and not an allow, so a broken check
        # cannot quietly renew everyone. The client keeps its token and may retry.
        _log.exception("refresh check failed")
        return _oauth_error("server_error", "could not renew the session", status=500)
    return None


def revoke_refresh_tokens_for(store: Store, username: str, *, commit: bool = True) -> int:
    """Revoke every outstanding refresh token a principal holds. Returns how many were live.

    Called when that principal's password is reset by an administrator: whoever was signed in on the
    old credential should not keep renewing on it, and a reset that left live sessions running would
    be a reset in name only.

    **It does not end sessions instantly, and the difference matters.** Access tokens are self-
    contained JWTs — nothing reads this table to validate one — so a session already holding a valid
    access token keeps working until it expires (`AGAMI_ACCESS_TTL`, an hour by default). What this
    guarantees is that no NEW access token can be minted from an old refresh token, so the longest a
    stale session can outlive the reset is one access-token lifetime. Revoking sooner than that would
    mean checking a table on every request, which is the tradeoff the stateless bearer already made.

    Rows are marked revoked rather than deleted, deliberately: presenting a revoked token is the
    signal `_grant_refresh_token` reads to detect a stolen-token replay, and a deleted row is
    indistinguishable from one that never existed.
    """
    updated = store.execute(
        "UPDATE oauth_refresh_token SET revoked = 1 WHERE username = ? AND revoked = 0", (username,)
    )
    if commit:
        store.commit()
    return updated.rowcount


# ---------------------------------------------------------------------------
# OIDC social login ("Sign in with Google/Microsoft")
#
# The OIDC leg nests inside the OAuth authorize flow: we send the user to the IdP, and on callback
# resume minting the OAuth authorization code for the original MCP client. The original authorize
# context (client_id, redirect_uri, code_challenge, the client's state) + a fresh nonce ride across
# the IdP round-trip in a short-lived **signed** `state` JWT, bound to an **HttpOnly CSRF cookie** so
# a forged callback can't complete the flow. User resolution is **onboarded-only** — no auto-create.
# ---------------------------------------------------------------------------

_OIDC_STATE_TTL = timedelta(minutes=10)
_CSRF_COOKIE = "agami_oidc_csrf"


def _oidc_callback_uri() -> str:
    from mcp_http import public_base_url

    return f"{public_base_url()}/oauth/oidc/callback"


def _safe_provider(key: str):
    """`oidc.provider`, but a misconfigured provider (e.g. a Microsoft `organizations` tenant, which raises)
    resolves to None so the handler answers a clean 400 instead of an unhandled 500."""
    import oidc

    try:
        return oidc.provider(key)
    except ValueError:
        return None


def _mint_oidc_state(payload: dict, csrf: str) -> str:
    """Sign the carried authorize context + a CSRF binding into a short-lived HS256 state JWT."""
    claims = {
        **payload,
        "csrf": hashlib.sha256(csrf.encode()).hexdigest(),
        "iat": int(_now().timestamp()),
        "exp": int((_now() + _OIDC_STATE_TTL).timestamp()),
    }
    return jwt.encode(claims, _signing_secret(), algorithm="HS256")


def _verify_oidc_state(state: str, csrf_cookie: str | None) -> dict | None:
    """Validate the state JWT (signature + expiry) AND that it's bound to the caller's CSRF cookie.
    Returns the claims, or None on any failure (treated identically to avoid an oracle)."""
    try:
        claims = jwt.decode(
            state, _signing_secret(), algorithms=["HS256"], options={"require": ["exp"]}
        )
    except Exception:
        return None
    expected = claims.get("csrf")
    if not csrf_cookie or not expected:
        return None
    if not hmac.compare_digest(hashlib.sha256(csrf_cookie.encode()).hexdigest(), expected):
        return None
    return claims


async def oidc_start(request: Request) -> Response:
    """Begin OIDC: re-apply the password path's gates (redirect allow-list + PKCE) on the carried
    OAuth params, then redirect to the IdP with a signed state (context + nonce) + a CSRF cookie."""
    import oidc

    q = request.query_params
    p = _safe_provider(q.get("provider", ""))
    if p is None:
        return _oauth_error("invalid_request", "unknown or unconfigured provider")
    redirect_uri = q.get("redirect_uri", "")
    code_challenge = q.get("code_challenge", "")
    store = _open_store()
    if store is None:
        return _oauth_error("server_error", "no datastore configured", status=500)
    try:
        allowed = _client_redirect_allowed(store, q.get("client_id", ""), redirect_uri)
    finally:
        store.close()
    if not allowed:
        return _oauth_error("invalid_request", "redirect_uri not allowed")
    if not code_challenge:
        return _oauth_error("invalid_request", "code_challenge is required (PKCE)")

    nonce = secrets.token_urlsafe(16)
    csrf = secrets.token_urlsafe(16)
    state = _mint_oidc_state(
        {
            "provider": p.key,
            "client_id": q.get("client_id", ""),
            "redirect_uri": redirect_uri,
            "code_challenge": code_challenge,
            "client_state": q.get("state", ""),
            "nonce": nonce,
        },
        csrf,
    )
    # authorize_url resolves the IdP discovery doc (cached after the first call) — offload so a first-call
    # network fetch doesn't freeze the loop (ACE-048).
    url = await run_blocking(
        oidc.authorize_url, p, state=state, nonce=nonce, redirect_uri=_oidc_callback_uri()
    )
    resp = RedirectResponse(url, status_code=302)
    resp.set_cookie(
        _CSRF_COOKIE,
        csrf,
        max_age=int(_OIDC_STATE_TTL.total_seconds()),
        httponly=True,
        secure=True,
        samesite="lax",
    )
    return resp


async def admin_oidc_start(request: Request) -> Response:
    """Begin an OIDC flow for **admin** login: redirect to the IdP with a signed state marked
    `purpose=admin_login` so the shared callback mints an admin **session** (not a bearer code).
    Carries no OAuth client context (this isn't a connector flow) and reuses the one registered
    callback URI, so a deployer registers a single redirect URI for both flows."""
    import oidc  # lazy: the egress module (server-only), like oidc_start

    p = _safe_provider(request.query_params.get("provider", ""))
    if p is None:
        return _oauth_error("invalid_request", "unknown or unconfigured provider")
    # The admin login is the most powerful one, so it needs a provider pinned to one organization;
    # Microsoft on `consumers` admits any personal account.
    if not p.pinned:
        return _oauth_error("invalid_request", "admin sign-in needs a tenant-pinned provider")
    nonce = secrets.token_urlsafe(16)
    csrf = secrets.token_urlsafe(16)
    state = _mint_oidc_state({"purpose": "admin_login", "provider": p.key, "nonce": nonce}, csrf)
    # authorize_url resolves the IdP discovery doc (cached after the first call) — offload so a first-call
    # network fetch doesn't freeze the loop (ACE-048).
    url = await run_blocking(
        oidc.authorize_url, p, state=state, nonce=nonce, redirect_uri=_oidc_callback_uri()
    )
    resp = RedirectResponse(url, status_code=302)
    resp.set_cookie(
        _CSRF_COOKIE,
        csrf,
        max_age=int(_OIDC_STATE_TTL.total_seconds()),
        httponly=True,
        secure=True,
        samesite="lax",
    )
    return resp


# The errors a provider returns on the callback when it, not the person, failed (RFC 6749 §4.1.2.1).
_PROVIDER_OUTAGE_ERRORS = {"temporarily_unavailable", "server_error"}


def _refuse_to_client(claims: dict, description: str, error: str = "access_denied") -> Response:
    """Send a refused connector sign-in back to the client that started it, the way RFC 6749 §4.1.2.1
    returns an authorization error: `error=access_denied` (or `temporarily_unavailable` when the
    provider could not be reached) and the client's own `state`. A bare JSON
    body here is a dead end in a browser. The client turns this into its own page (Claude its error,
    the web app its "not authorized" screen), and it matches the refusal to a flow it started by the
    state. Only called once the redirect has passed the allow-list in this same request."""
    query = urlencode(
        {
            "error": error,
            "error_description": description,
            "state": claims.get("client_state", ""),
        }
    )
    resp = RedirectResponse(_with_query(claims.get("redirect_uri", ""), query), status_code=302)
    resp.delete_cookie(_CSRF_COOKIE)
    return resp


async def oidc_callback(request: Request) -> Response:
    """Complete OIDC: verify state + CSRF, exchange the code, verify the ID token, resolve the user
    **onboarded-only**, then either mint an **admin session** (when the state's `purpose=admin_login`)
    or resume the OAuth code mint. A connector refusal goes back to the client as `access_denied` (an
    admin one stays a 403) — never an auto-created
    account. The `purpose` marker keeps the two flows from crossing: an admin-login state can only mint
    a session, a connector state can only mint a bearer code."""
    import oidc

    q = request.query_params
    claims = _verify_oidc_state(q.get("state", ""), request.cookies.get(_CSRF_COOKIE))
    if claims is None:
        return _oauth_error("invalid_request", "invalid or expired state")
    p = _safe_provider(claims.get("provider", ""))
    if p is None:
        return _oauth_error("invalid_request", "unknown or unconfigured provider")
    # `admin_oidc_start` already refuses an unpinned provider; checked again here so a state minted
    # before the tenant setting changed cannot finish an admin sign-in.
    if claims.get("purpose") == "admin_login" and not p.pinned:
        return _oauth_error(
            "access_denied", "admin sign-in needs a tenant-pinned provider", status=403
        )
    is_admin_login = claims.get("purpose") == "admin_login"
    if not is_admin_login:
        # `_issue_authorization_code` refuses this too; checking before the IdP exchange as well means a
        # stale state costs no IdP round trip and can't self-provision a user on its way to a refusal.
        # It also comes first because every refusal below is sent back to this redirect, and only a
        # redirect the allow-list still holds may receive one.
        store = _open_store()
        if store is None:
            return _oauth_error("server_error", "no datastore configured", status=500)
        try:
            allowed = _client_redirect_allowed(
                store, claims.get("client_id", ""), claims.get("redirect_uri", "")
            )
        finally:
            store.close()
        if not allowed:
            return _oauth_error("invalid_request", "redirect_uri not allowed")
    if not q.get("code"):
        # The provider sent the person back without a code: they declined, it turned them away, or it
        # was down. An outage is not a refusal of the person, so it is reported as one the client can
        # retry; the provider's own description is never passed on.
        if is_admin_login:
            return _oauth_error("invalid_request", "missing code")
        if q.get("error") in _PROVIDER_OUTAGE_ERRORS:
            return _refuse_to_client(
                claims, "the sign-in provider could not be reached", "temporarily_unavailable"
            )
        return _refuse_to_client(claims, "sign-in was not completed at the provider")
    try:
        # The IdP token exchange (a network round-trip, up to a 10 s timeout) + the JWKS-backed ID-token
        # verification run off the event loop so a slow/unreachable IdP never freezes other requests (ACE-048).
        id_token = await run_blocking(
            oidc.exchange_code, p, code=q.get("code", ""), redirect_uri=_oidc_callback_uri()
        )
        identity = await run_blocking(
            oidc.verify_id_token, p, id_token, nonce=claims.get("nonce", "")
        )
    except Exception as exc:
        # Bad signature/aud/iss/sub/nonce/unverified-email/exchange error — all collapse to one verdict
        # for the caller, but the operator needs to know which, or "Microsoft sign-in doesn't work" has
        # no answer. Only our own and PyJWT's messages are logged: they name a check, never a claim
        # value. Anything else is logged by class alone: an HTTP error can quote a URL, and a JWKS
        # lookup error quotes the token's `kid`, which whoever sent the token chose.
        named = isinstance(exc, (ValueError, jwt.PyJWTError))
        reason = (
            type(exc).__name__ if not named or isinstance(exc, jwt.PyJWKClientError) else str(exc)
        )
        _log.warning("oidc sign-in refused (%s): %s", p.key, reason)
        if is_admin_login:
            return _oauth_error("access_denied", "OIDC verification failed", status=403)
        if not named:
            # The provider could not be reached or answered badly. The person's account is fine, so
            # telling them it is not authorized would be wrong; the client says the sign-in did not
            # complete instead.
            return _refuse_to_client(
                claims, "the sign-in provider could not be reached", "temporarily_unavailable"
            )
        return _refuse_to_client(claims, "OIDC verification failed")

    store = _open_store()
    if store is None:
        return _oauth_error("server_error", "no datastore configured", status=500)
    try:
        # Admin login is strictly onboarded-only — never self-provision a user as a side effect of an
        # admin sign-in attempt (even on a public-signup demo instance).
        username = _resolve_oidc_user(store, p.key, identity, allow_signup=not is_admin_login)
        if is_admin_login:
            # A verified identity that resolves to THE configured admin gets a session; anyone else
            # (unresolved, or a non-admin user) is refused. The provider-pin + subject bind are already
            # enforced by `_resolve_oidc_user`, so this only adds the "is it the admin?" gate.
            import admin

            resp = admin.complete_admin_oidc_login(username)
        elif username is None:
            resp = _refuse_to_client(claims, "this account is not authorized")
        else:
            resp = _issue_authorization_code(
                store,
                client_id=claims.get("client_id", ""),
                redirect_uri=claims.get("redirect_uri", ""),
                code_challenge=claims.get("code_challenge", ""),
                username=username,
                client_state=claims.get("client_state", ""),
            )
    finally:
        store.close()
    resp.delete_cookie(_CSRF_COOKIE)
    return resp


# Statuses that may complete a login. `demo` is admitted so a public-demo instance works; `disabled`
# (or anything else) is refused.
_LOGIN_STATUSES = {"active", "demo"}


def _resolve_oidc_user(
    store: Store, provider_key: str, identity: Identity, *, allow_signup: bool = True
) -> str | None:
    """Map a verified OIDC identity to a username, or None to reject. Onboarded-only by default; with
    public signup enabled (and `allow_signup`) an unknown email self-provisions a demo user.
    `allow_signup=False` forces strict onboarded-only — the admin-login path passes it so an admin
    sign-in attempt can never create a user as a side effect.

    Provider-binding closes IdP confusion: an existing user must be bound to THIS provider, and (once
    set) THIS subject — so an attacker with the same email at another IdP, or a different account at
    the same IdP, is refused rather than resolved to the victim."""
    import oidc

    user = get_user_by_email(store, identity.email)
    if user is not None:
        if user["status"] not in _LOGIN_STATUSES:
            return None
        # Pending user (deployment-wide OIDC onboarding): a row with no password and no provider
        # adopts THIS provider + subject on first login, then we re-read and require both are
        # ours. The guard makes a concurrent or already-claimed case (e.g. a password set first) a
        # no-op → we reject rather than log in against an unexpected binding.
        if user["oidc_provider"] is None and user["password_hash"] is None:
            claim_pending_oidc(store, user["username"], provider_key, identity.subject)
            bound = get_user(store, user["username"])
            if (
                bound is None
                or bound["oidc_provider"] != provider_key
                or bound["oidc_subject"] != identity.subject
            ):
                return None
            return user["username"]
        if user["oidc_provider"] != provider_key:
            return None  # bound to a different IdP (or password-only) → not an OIDC login for this provider
        # Bind the subject on first login (a no-clobber UPDATE that only sets it when NULL), then
        # **re-read and require the stored subject is ours**. The re-read is what closes the
        # concurrent first-login race: if another subject bound first, our guarded UPDATE is a no-op,
        # the stored subject won't match, and we reject — rather than logging in against someone
        # else's binding. It also covers the steady state (an already-bound, mismatched subject).
        bind_oidc_subject(store, user["username"], identity.subject)
        bound = get_user(store, user["username"])
        if bound is None or bound["oidc_subject"] != identity.subject:
            return None
        return user["username"]

    # Unknown email: only a public-demo instance may self-provision (fail-closed default), and never
    # on an admin-login attempt (allow_signup=False) — that route must not create users.
    if not allow_signup or not oidc.public_signup_enabled():
        return None
    try:
        create_user(
            store,
            username=identity.email,
            password=None,
            email=identity.email,
            status="demo",
            oidc_provider=provider_key,
            oidc_subject=identity.subject,
        )
    except Exception as exc:
        # A UNIQUE collision (concurrent signup, or the email already used as a username) is not an
        # authorization → reject cleanly. But a real failure (datastore down, unexpected SQL error)
        # must surface, not masquerade as a 403 — so only swallow integrity errors. The MRO check is
        # portable across backends (sqlite3.IntegrityError / psycopg2.errors.UniqueViolation) without
        # importing psycopg2 here.
        if any(cls.__name__ == "IntegrityError" for cls in type(exc).__mro__):
            return None
        raise
    return identity.email
