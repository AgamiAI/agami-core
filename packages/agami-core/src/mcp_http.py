#!/usr/bin/env python3
"""agami serve --http — the HTTP MCP transport (streamable-HTTP).

Advertises the **same** shared `tools.TOOLS` registry as the stdio entrypoint, but over a network
endpoint a remote client (claude.ai) can reach — plus the OAuth-discovery surface and a bearer
auth shim. This is the network product: unlike the stdio harness it binds a port, so it carries
auth — an unauthenticated request gets a `401` + `WWW-Authenticate` challenge, which triggers the
client's OAuth flow against the authorize/token endpoints (see `oauth_server`). The issued JWT then
gates `/mcp`; with no signing secret configured the OSS bearer-presence default applies instead.

Requires the **[server]** extra (the MCP SDK + ASGI stack). `PUBLIC_BASE_URL` must be set
explicitly — it backs the discovery documents + the `WWW-Authenticate` resource URL and cannot be
reliably auto-detected behind a proxy/LB.

    PUBLIC_BASE_URL=https://your-host python -m mcp_http
"""

from __future__ import annotations

import contextlib
import contextvars
import json
import logging
import os
import time
from collections.abc import Callable
from contextvars import ContextVar
from dataclasses import asdict
from pathlib import Path
from typing import Any

import admin
import onboarding
import user_store
from async_offload import run_blocking, run_sign_in_check
from execute_sql import BUILTIN_EXECUTOR
from oss_adapters import (
    FileActivitySink,
    PresenceAuthProvider,
    SingleTenantOrgResolver,
)
from ports import (
    UNPLACED_ORG_ID,
    Adapters,
    AuthProvider,
    CallOrgResolver,
    Org,
    OrgRefused,
    OrgResolver,
    clean_client_name,
)
from security_headers import SecurityHeaders
from starlette.applications import Starlette
from starlette.middleware import Middleware
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import (
    FileResponse,
    HTMLResponse,
    JSONResponse,
    PlainTextResponse,
    Response,
)
from starlette.routing import Mount, Route
from starlette.staticfiles import StaticFiles
from starlette.types import ASGIApp
from store import Store
from tools import (
    ORG_ID_PROPERTY,
    REPLY_SEPARATORS,
    SERVER_NAME,
    TOOLS,
    _call_org_ctx,
    _call_surface_ctx,
    _current_org_ctx,
    bootstrap_paths,
    has_statement_limits_provider,
    is_org_free,
    record_tool_call,
    require_org_id,
    require_thread_id,
    reset_typed_outcome,
    resolved_org_id,
    server_instructions,
    server_version,
    set_injected_executor,
    set_statement_limits_provider,
    thread_id_is_required,
    tool_annotations,
    tool_description,
    tool_title,
    typed_outcome_overrides,
)

_log = logging.getLogger(__name__)

# The authenticated user for the in-flight tool call. Set in `handle_mcp` (the raw-ASGI endpoint, which
# runs in the request's task) so it propagates into the MCP dispatch — the tool handler `_call_tool`
# only receives (name, arguments), and a contextvar set in the BaseHTTPMiddleware wouldn't reach it.
_actor_ctx: ContextVar[str | None] = ContextVar("agami_tool_actor", default=None)

# The CLIENT AUTHORIZATION behind the in-flight tool call — what tells two windows under one login apart.
# Set alongside `_actor_ctx` and for the same reason. None whenever the caller's auth has no session
# notion (presence auth, a hand-minted bearer): consumers must read that as "no session", not an error.
_session_ctx: ContextVar[str | None] = ContextVar("agami_tool_session", default=None)

# The validated principal itself, for a multi-tenant resolver placing one tool call (`ports.CallOrgResolver`).
# Set alongside `_actor_ctx` and for the same reason; read on the event loop in `_call_tool`.
_principal_ctx: ContextVar[object | None] = ContextVar("agami_tool_principal", default=None)

# The result field naming the organization a tool call ran as, on a multi-tenant deployment. Reserved
# and server-injected, like `caller_identity`: always overwritten, never taken from the tool's own body.
# Not `organization`: `get_datasource_schema` already returns that key, holding the org's description.
ORGANIZATION_FIELD = "call_organization"

# `UNPLACED_ORG_ID` (from `ports`, re-exported here) is the activity-log org for a call refused
# placement. Not the request's org: that would land the row in a log that org's admins read, carrying
# an id some other caller typed. Reserved, so no tenant's activity view lists it.

# The rules a per-call org refusal is recorded under when the resolver gives none of its own.
RULE_ORG_REQUIRED = "org_required"
RULE_ORG_UNREACHABLE = "org_unreachable"
# The resolver itself failed — raised something other than a refusal, or returned no Org. Kept apart
# from `org_unreachable` so an outage is not recorded, or told to the model, as an access denial.
RULE_ORG_RESOLUTION_FAILED = "org_resolution_failed"

# "Do not touch the organization field" — the single-tenant case, where results stay byte-identical.
_UNSTAMPED: Any = object()


# The calling app's display name (`Principal.client`, #737), set alongside the two above so the audit
# write can stamp it on the tool-call row. None whenever the caller's auth knows no client.
_client_ctx: ContextVar[str | None] = ContextVar("agami_tool_client", default=None)

# The first token of the request's User-Agent (`openai-mcp/1.0.0`, `Claude-User`), cleaned like a
# client name. For the server log only: it is what tells one app's stale connections from another's
# when the registration carried no name.
_user_agent_ctx: ContextVar[str | None] = ContextVar("agami_tool_user_agent", default=None)

# Tools an older connector may still call because the app kept the tool list it read when the
# connector was added (launch review B2). Answering these with "Unknown tool" sent ChatGPT to the web
# for numbers; the plain instruction below is the only thing that fixes such a connection. Never
# served as a tool: `select_organization` stored one org for every chat, which is the bug its removal
# fixed.
_REMOVED_TOOLS = frozenset({"select_organization"})
STALE_CONNECTION_MESSAGE = (
    "This Agami connection is out of date. Remove Agami from your apps and add it again (signing in "
    "again is not enough), then start a new chat."
)

# How much of a caller-sent name or header a log line keeps.
_LOG_FIELD_MAX = 64

# The `error_kind` of a call refused because its arguments do not fit the tool's `inputSchema`.
SCHEMA_INVALID = "schema_invalid"


def _schema_violation(schema: dict, arguments: dict) -> str | None:
    """The refusal text for arguments that do not fit `schema`, or None when they do.

    The same check, library and wording as the MCP SDK's own (`validate_input`), which `build_server`
    turns off so the check runs here instead. Run by the SDK, it refused before `_call_tool` was
    reached, so the call left no activity row. A schema that is itself invalid raises, as it did in
    the SDK, and the call is recorded as an exception."""
    import jsonschema

    try:
        jsonschema.validate(instance=arguments, schema=schema)
    except jsonschema.ValidationError as exc:
        return f"Input validation error: {exc.message}"
    return None


def _user_agent_family(scope: dict) -> str | None:
    """The User-Agent's product token, or None. Untrusted, so cleaned and capped like a client name."""
    for key, value in scope.get("headers", []):
        if key == b"user-agent":
            token = value.decode("latin-1").strip().split(" ", 1)[0]
            cleaned = clean_client_name(token)
            return cleaned[:_LOG_FIELD_MAX] if cleaned else None
    return None


def _log_client() -> str:
    """Who made the call, for a log line: the registered app name, else the User-Agent family."""
    return _client_ctx.get() or _user_agent_ctx.get() or "-"


def _log_token(value: object) -> str:
    """A rule or kind for a log line. Ours in practice, but a consumer tool's body can say anything,
    so only identifier characters survive and a newline cannot start a forged line."""
    text = "".join(ch for ch in str(value) if ch.isalnum() or ch in "_-.")
    return text[:_LOG_FIELD_MAX] or "-"


def _call_outcome(result_text: str | None) -> str:
    """`ok`, `refused:<rule>` or `failed:<kind>` for the per-call log line.

    The typed outcome when the handler published one (execute_sql); otherwise the body, read the way
    `record_tool_call` reads it. Run in the handler's own context on the worker thread, so the typed
    outcome is visible and the parse is not on the event loop."""
    from execute_sql import _last_outcome

    typed = _last_outcome.get()
    if typed is not None:
        status, rule, kind, _rows = typed
        if status == "ok":
            return "ok"
        if status == "refused":
            return f"refused:{_log_token(rule or 'refused')}"
        return f"failed:{_log_token(kind or status)}"
    try:
        body = json.loads(result_text) if result_text else None
    except Exception:
        return "ok"
    if not isinstance(body, dict):
        return "ok"
    refusal, failure, error = body.get("refusal"), body.get("failure"), body.get("error")
    if body.get("status") == "refused" and isinstance(refusal, dict):
        return f"refused:{_log_token(refusal.get('rule') or 'refused')}"
    if body.get("status") == "failed" and isinstance(failure, dict):
        return f"failed:{_log_token(failure.get('kind') or 'error')}"
    if isinstance(error, dict):
        return f"failed:{_log_token(error.get('kind') or 'error')}"
    return "ok"


def _log_tool_call(name: str, org: str, outcome: str, latency_ms: int) -> None:
    """One INFO line per connector tool call (launch review, Part 2). Ids and the outcome only —
    never arguments, SQL or rows; the activity row holds the call itself."""
    _log.info(
        "mcp tool call: tool=%r org=%s client=%r outcome=%s latency_ms=%d",
        name[:_LOG_FIELD_MAX],
        org,
        _log_client(),
        outcome,
        latency_ms,
    )


# What a /mcp 4xx from the SDK's transport was about, from the start of its JSON-RPC error message.
# Classified rather than copied: a validation error's text can quote the request it rejected.
_REJECTION_REASONS = (
    ("Bad Request: Unsupported protocol version", "unsupported_protocol_version"),
    ("Bad Request: Missing session ID", "missing_session_id"),
    ("Bad Request: No valid session ID", "unknown_session"),
    ("Not Found: Invalid or expired session ID", "unknown_session"),
    ("Parse error", "parse_error"),
    ("Validation error", "invalid_message"),
    ("Bad Request: Session already exists", "session_already_exists"),
)


def _rejection_reason(body: bytes) -> str:
    try:
        message = json.loads(body).get("error", {}).get("message", "")
    except Exception:
        return "other"
    if not isinstance(message, str):
        return "other"
    for prefix, reason in _REJECTION_REASONS:
        if message.startswith(prefix):
            return reason
    return "other"


def _log_rejected_request(scope: dict, status: int, body: bytes) -> None:
    """Why a /mcp request was rejected before any tool ran (launch review P3). The protocol-version
    header is the client's own value and names nothing secret; the session id is only said to be
    present or absent, and the bearer is never read here."""
    headers = dict(scope.get("headers", []))
    version = headers.get(b"mcp-protocol-version")
    _log.warning(
        "mcp request rejected: status=%d reason=%s method=%s protocol_version=%r "
        "session_id_sent=%s client=%r",
        status,
        _rejection_reason(body),
        scope.get("method", "-"),
        version.decode("latin-1")[:_LOG_FIELD_MAX] if version is not None else None,
        b"mcp-session-id" in headers,
        _log_client(),
    )


def current_session_id() -> str | None:
    """The session id for the request being served, or None.

    Public because a consumer's tool handler needs it and the request never reaches the handler — only
    this contextvar does. Same shape as `tools.current_org_id`, so consumers don't have to reach into a
    private module attribute the way they otherwise would.
    """
    return _session_ctx.get()


def _principal_from_scope(scope: dict, auth: AuthProvider) -> object | None:
    """The authenticated caller for this /mcp request: the principal the auth middleware already validated
    (carried on the ASGI scope state), or — if that didn't propagate — re-validated from the bearer header
    on the scope (robust fallback). None under presence auth or if absent.

    ONE validation, from which every derived value is read. The subject and the session must describe the
    same caller, so deriving them from two independent `validate_token` calls would both double the work on
    the fallback path (a second signature check, or a second lookup for a DB-backed provider) and let them
    diverge if a provider's validation isn't deterministic.
    """
    principal = (scope.get("state") or {}).get("principal")
    if principal is not None:
        return principal
    for key, value in scope.get("headers", []):
        if key == b"authorization" and value[:7].lower() == b"bearer ":
            return auth.validate_token(value[7:].strip().decode("latin-1"))
    return None


async def _principal_for_request(scope: dict, auth: AuthProvider) -> object | None:
    """`_principal_from_scope` for the request path: the principal the middleware already attached, or
    the fallback re-validation run on a worker thread, since a provider may block (see `AuthProvider`).
    The common case, a principal on the scope state, costs no thread hop."""
    principal = (scope.get("state") or {}).get("principal")
    if principal is not None:
        return principal
    return await run_sign_in_check(_principal_from_scope, scope, auth)


def _actor_from_scope(scope: dict, auth: AuthProvider) -> str | None:
    """The authenticated user's subject for this /mcp request, or None. Thin wrapper over
    `_principal_from_scope` — `handle_mcp` resolves the principal once and reads both values off it, so this
    exists for callers that want only the subject."""
    return getattr(_principal_from_scope(scope, auth), "subject", None)


def _normalized_session(principal: object | None) -> str | None:
    """A principal's session id, or None — enforcing the `str | None` shape the contextvar promises.

    `AuthProvider` is a `@runtime_checkable` Protocol, so conformance is method presence only: a
    third-party provider's principal may expose no `session_id` at all, or a non-string one. Without this
    an unexpected type would reach `_session_ctx` and, through it, consumers using the value as a key.
    Same rule as `JwtAuthProvider.validate_token`'s read — non-string or blank is "no session"."""
    sid = getattr(principal, "session_id", None)
    return sid if isinstance(sid, str) and sid.strip() else None


def _normalized_client(principal: object | None) -> str | None:
    """A principal's client name, or None — cleaned here because a third-party provider's principal
    may carry no `client`, a non-string one, or one it never cleaned (#737)."""
    return clean_client_name(getattr(principal, "client", None))


def _session_from_scope(scope: dict, auth: AuthProvider) -> str | None:
    """The session id for this /mcp request, or None. Thin wrapper over `_principal_from_scope`, the mirror
    of `_actor_from_scope`."""
    return _normalized_session(_principal_from_scope(scope, auth))


def _org_id_from_scope(scope: dict) -> str | None:
    """The resolved org id for this /mcp request — the org the auth middleware attached to the ASGI scope
    state (`request.state.org`). None under presence auth / single-tenant, where the tool layer falls back
    to AGAMI_ORG_ID / 'local'. Keeps the per-process model cache tenant-safe (ACE-045): cache entries key on
    this, so under a multi-tenant resolver one org never gets another's cached model."""
    org = (scope.get("state") or {}).get("org")
    return getattr(org, "id", None)


# The brand assets (logo, provider icons, favicon) served at /static — packaged alongside this module.
_STATIC_DIR = Path(__file__).resolve().parent / "static"
_FAVICON_FILE = _STATIC_DIR / "logo_icon.png"


def _build_auth_provider() -> AuthProvider:
    """Pick the token validator. Presence (any non-empty bearer) is the local OSS default ONLY when
    no signing secret is configured *at all*. If `AGAMI_SIGNING_SECRET` is present — even empty or
    too weak — that signals intent to run real JWT auth, so we validate it now (fail fast at
    construction) rather than silently downgrade a misconfigured hosted deploy to presence."""
    if "AGAMI_SIGNING_SECRET" in os.environ:
        from oauth_server import JwtAuthProvider, _signing_secret

        _signing_secret()  # raises on an empty/weak secret — no insecure fallback on misconfig
        return JwtAuthProvider()
    return PresenceAuthProvider()


def _build_org_resolver() -> SingleTenantOrgResolver:
    """The OSS default tenancy: single-tenant, one configured org. The id is the F14 minted uuid
    resolved by `tools.resolved_org_id()` (AGAMI_ORG_ID env -> organization.yaml -> "local") — the SAME
    resolution the deploy stamp uses, so writes and reads agree. Multi-tenant is a future change at
    the *schema* layer plus an authz check — not a resolver swap, so the seam lives here now."""
    org_id = resolved_org_id()
    # Load-bearing for a hand-rolled DB-only deploy: log the resolved id + where it came from, so an
    # operator can see "org_id=local (default)" and realize organization.yaml/AGAMI_ORG_ID isn't reaching the
    # server (see F14's documented residual risk).
    source = (
        "env"
        if os.environ.get("AGAMI_ORG_ID", "").strip()
        else ("default" if org_id == "local" else "organization.yaml")
    )
    _log.info("single-tenant org_id=%s (source=%s)", org_id, source)
    return SingleTenantOrgResolver(Org(id=org_id))


def default_adapters() -> Adapters:
    """The OSS default adapters bundled for the composition root (env-driven auth + org). Used only by
    `create_app(adapters=None)` — the HTTP server's defaults. `create_app` wires `auth_provider` +
    `org_resolver` into the request path and registers `executor`; `activity_sink` is
    carried on the container for consumers.

    `executor=BUILTIN_EXECUTOR` (ACE-028) makes the HTTP server run execution **in-process** by default
    — no per-query subprocess fork, no CSV round-trip — behind the same guard (AH-012). The forking
    subprocess is the wrong shape for a long-running server; the local stdio path (`mcp_harness`) and
    the `python -m execute_sql` CLI never build these adapters, so they keep the subprocess isolation."""
    return Adapters(
        activity_sink=FileActivitySink(),
        org_resolver=_build_org_resolver(),
        auth_provider=_build_auth_provider(),
        executor=BUILTIN_EXECUTOR,
    )


def public_base_url() -> str:
    """The explicit public base URL. Required — discovery + redirect URIs are built from it and it
    can't be inferred behind a proxy/LB (the OAUTH_ISSUER_URL gotcha)."""
    url = os.environ.get("PUBLIC_BASE_URL", "").rstrip("/")
    if not url:
        raise RuntimeError(
            "PUBLIC_BASE_URL must be set — it backs OAuth/MCP discovery + the WWW-Authenticate "
            "resource URL and can't be auto-detected behind a proxy/LB."
        )
    return url


def _resource_metadata_url(base: str) -> str:
    return f"{base}/.well-known/oauth-protected-resource"


def _unauthenticated(base: str, request: Request | None = None) -> Response:
    """401 + WWW-Authenticate pointing at the discovery doc — the challenge that starts OAuth.

    Content-negotiated: a browser (Accept: text/html) gets a branded "this is an MCP endpoint" page so
    a human who pastes the URL isn't met with raw JSON; claude.ai (JSON / event-stream Accept) gets the
    JSON body it expects. **Same 401 status + WWW-Authenticate header either way**, so the machine
    challenge that bootstraps OAuth is unchanged — only the body differs."""
    headers = {
        "WWW-Authenticate": f'Bearer resource_metadata="{_resource_metadata_url(base)}"',
        "Access-Control-Allow-Origin": "*",
        "Access-Control-Expose-Headers": "WWW-Authenticate",
    }
    if request is not None and "text/html" in (request.headers.get("accept") or ""):
        return HTMLResponse(admin.mcp_landing_body_html(base), status_code=401, headers=headers)
    return JSONResponse({"error": "Not authenticated"}, status_code=401, headers=headers)


# A deployment is usually one organisation's private server: no crawler has a reason to fetch any of it.
ROBOTS_TXT_PRIVATE = "User-agent: *\nDisallow: /\n"

# A deployment that opted in to indexing: its pages may be crawled, but not the machine endpoints or
# the sign-in and admin screens, which carry nothing worth a search result.
ROBOTS_TXT_INDEXABLE = "User-agent: *\nDisallow: /mcp\nDisallow: /oauth/\nDisallow: /admin\n"


def search_indexing_allowed() -> bool:
    """Whether the operator opted this deployment in to search and AI-crawler indexing.

    Off by default: most deployments are private, and a public one is the exception that says so.
    Read once when the app is built, like `PUBLIC_BASE_URL`, so a change takes a restart."""
    return os.environ.get("AGAMI_SEARCH_INDEXING", "").strip().lower() in {"1", "true", "yes", "on"}


# Only the OAuth-discovery endpoints are reachable unauthenticated (the client probes them before
# it has a token). Scoped to these exact prefixes — NOT a blanket `/.well-known/` skip — so the
# open surface is exactly the routes we serve, not "anything starting with /.well-known/".
_PUBLIC_PREFIXES = (
    "/.well-known/oauth-protected-resource",
    "/.well-known/oauth-authorization-server",
)


# The OAuth flow endpoints are pre-auth by definition — the user has no bearer token yet (they're
# obtaining one). They enforce their own validation (credential check, PKCE, single-use codes,
# redirect allow-listing), so they're public at the transport layer.
_OAUTH_PATHS = (
    "/oauth/authorize",
    "/oauth/token",
    "/oauth/register",
    "/oauth/oidc/start",
    "/oauth/oidc/callback",
)


def _is_public_path(path: str) -> bool:
    """True for the surface reachable without an MCP bearer token: the OAuth discovery routes + flow
    endpoints, the static brand assets, the root landing, its favicon, `robots.txt`, and the `/admin/*`
    pages. Discovery and static use boundary matching (they have suffix/sub-path routes, and a bare
    `startswith` would let `/.well-known/oauth-protected-resource-x` or `/static-x` slip through);
    the OAuth + admin endpoints are matched *exactly* (only those exact paths are routed), so a future
    `/oauth/token/...` or `/admin/...` route can't inherit public access by accident.

    Static + admin are "public" only at the *bearer* layer: assets are genuinely public, and the
    admin pages run their OWN session-cookie auth (see `admin.current_admin`) — they are not
    unguarded, just guarded by a different credential than the MCP token."""
    if any(path == p or path.startswith(p + "/") for p in _PUBLIC_PREFIXES):
        return True
    if path == "/static" or path.startswith("/static/"):
        return True
    if path in ("/", "/favicon.ico", "/robots.txt"):
        return True
    return path in _OAUTH_PATHS or path in admin.ADMIN_PATHS or path in onboarding.PUBLIC_PATHS


class _AuthMiddleware(BaseHTTPMiddleware):
    """Gate every request on a Bearer token via the configured `AuthProvider` (a real JWT validator
    in the hosted OAuth path, or bearer-presence locally); the discovery + OAuth-flow endpoints stay
    open. On a request that passes auth, resolve the single-tenant org and attach it to
    request.state.org — the explicit single-tenant contract + the multi-tenant seam."""

    def __init__(self, app, resolver: OrgResolver, auth: AuthProvider) -> None:
        super().__init__(app)
        self._resolver = resolver
        self._auth = auth

    async def dispatch(self, request: Request, call_next):
        if _is_public_path(request.url.path):
            return await call_next(request)
        authz = request.headers.get("authorization") or request.headers.get("Authorization") or ""
        # Require the Bearer scheme specifically (not just any Authorization header), then hand the
        # token to the configured provider — a real JWT validator in the hosted OAuth path, or
        # bearer-presence locally.
        if not authz.lower().startswith("bearer "):
            return _unauthenticated(public_base_url(), request)
        # Off the event loop: the port allows a provider that blocks (a database lookup per call), and
        # run on the loop it would stall every other request while it waits. Its exceptions re-raise
        # here unchanged; a contextvar it sets stays in the worker, so it must return what it found.
        principal = await run_sign_in_check(self._auth.validate_token, authz[7:].strip())
        if principal is None:
            return _unauthenticated(public_base_url(), request)
        # Carry the validated principal on the ASGI scope state so the /mcp endpoint can stamp the
        # activity log with the actor (the tool dispatch doesn't get the request).
        request.state.principal = principal
        # Resolve the org for this request. Single-tenant returns the one configured org regardless
        # of context; nothing downstream consumes it yet (tools key on `datasource`), so this asserts
        # the contract and reserves the seam — it does not add org-scoped behavior.
        try:
            # On the loop, unlike the token check. A resolver may keep a database connection of its own
            # that only the thread which opened it may use (SQLite's default), and serve requests from a
            # preload so that it does not block; on a worker thread its reload would raise and every
            # request would get a 500. See `OrgResolver`.
            request.state.org = self._resolver.resolve_org(request)
            if getattr(request.state.org, "id", None) == UNPLACED_ORG_ID:
                # The reserved activity bucket is never a tenant: serving a request as it would put
                # other callers' refused calls in front of whoever holds it.
                _log.error("org resolver returned the reserved %r; refusing", UNPLACED_ORG_ID)
                raise PermissionError(UNPLACED_ORG_ID)
        except PermissionError:
            # A resolver may refuse a principal it cannot place. The refusal has to land as a clean 403,
            # not the 500 an uncaught raise would give (which leaks a traceback under debug). Authentication
            # already passed by here — this is "you are who you say, but you have no org", so 403, not 401.
            # The OSS resolver never raises, so this path is inert single-tenant.
            return JSONResponse({"error": "Forbidden"}, status_code=403)
        return await call_next(request)


class _NormalizeMcpSlash:
    """Rewrite the exact path ``/mcp`` → ``/mcp/`` before routing.

    Starlette's ``Mount("/mcp", …)`` answers a request to the bare ``/mcp`` (no trailing slash) with a
    307 redirect to ``/mcp/``. claude.ai posts the connector URL ``{base}/mcp`` and does **not** follow
    that redirect, so the connector errors right after login. ``handle_mcp`` ignores the sub-path, so
    normalizing here is loss-free. Pure ASGI (not ``BaseHTTPMiddleware``) so it edits the scope path
    with no request-body buffering; only the exact ``/mcp`` is touched — ``/mcp/…`` and every other
    route pass through untouched. Placed outermost so it runs before auth + routing; the fix lives in
    the app, so it also covers the Caddy-less ``cloud-run`` profile (no proxy rewrite needed).
    """

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http" and scope.get("path") == "/mcp":
            scope = dict(scope, path="/mcp/", raw_path=b"/mcp/")
        await self.app(scope, receive, send)


async def _protected_resource(request: Request) -> JSONResponse:
    """RFC 9728 — tells the client where the authorization server is."""
    base = public_base_url()
    return JSONResponse(
        {
            "resource": f"{base}/mcp",
            "authorization_servers": [base],
            "bearer_methods_supported": ["header"],
        },
        headers={"Access-Control-Allow-Origin": "*"},
    )


async def _auth_server(request: Request) -> JSONResponse:
    """RFC 8414 — the authorization-server metadata advertising the authorize/token/register
    endpoints (served by `oauth_server`) so the client can run the OAuth flow."""
    base = public_base_url()
    return JSONResponse(
        {
            "issuer": base,
            "authorization_endpoint": f"{base}/oauth/authorize",
            "token_endpoint": f"{base}/oauth/token",
            "registration_endpoint": f"{base}/oauth/register",
            "response_types_supported": ["code"],
            "grant_types_supported": ["authorization_code", "refresh_token"],
            "code_challenge_methods_supported": ["S256"],
        },
        headers={"Access-Control-Allow-Origin": "*"},
    )


def _with_caller_identity(result_text: str, actor: str | None, org: Any = _UNSTAMPED) -> str:
    """Stamp the authenticated caller's identity onto a tool result that is a JSON object, so the
    model resolving "my"/"me" in the next turn has somewhere to read who is asking (ACE-118) — the
    audit log was the only consumer of `_actor_ctx` before this.

    Best-effort and additive ONLY: some existing test tools (and any third-party consumer's tool)
    return a bare string, not JSON, and this must never corrupt that. A body whose top level is not
    a JSON object — a bare string, or a JSON array — always returns `result_text` unchanged; an
    array has no field to add without changing the shape its consumer reads. With no actor, a body that also carries
    no `caller_identity` key returns unchanged too — but one that DOES carry that key is still
    reserialized with it stripped; see the overwrite-guarantee paragraph below.

    Handles a JSON object followed by trailing non-JSON text — `tool_get_datasource_schema` built its
    response this way until its domain context moved inside the JSON (#477), and a consumer's tool
    may still — by parsing only the leading JSON object and re-appending whatever followed it,
    untouched.

    **`tool_get_prompt_examples`'s local file-serving branch (no DB configured) is NOT handled, and
    this is not merely deferred scope — it is a mode where the gap cannot matter.** That branch
    now replies in the served JSON shape, but it is still never stamped, and the reason never
    depended on the shape: "no `AGAMI_DB_URL`" is exactly the
    condition for the local single-player transport (`mcp_harness.py`), which has no authentication
    at all, by design — its own docs state the trust boundary is the OS user account, because there
    is nothing to authenticate to. `_actor_ctx` is only ever set inside this module's own
    `handle_mcp`, which that transport never reaches. So the one branch this can't stamp is also
    the one branch where `actor` is always `None` regardless — there is no real identity being
    withheld from the model here, on either surface a self-hosted or hosted deployment actually
    uses (both require a database, which is exactly what routes `get_prompt_examples` away from
    this branch and onto the one that already carries identity correctly). Restructuring this
    branch's response shape to carry a field that would always be empty is not a fix (ACE-118
    review).

    `caller_identity` is a reserved, server-injected field: it is ALWAYS overwritten with the true
    authenticated value, even when the tool's own JSON body already carries that key — deferring to
    an existing value would let any tool whose own domain data happens to use this field name spoof
    the asker to the model, which is instructed to trust it unconditionally (ACE-118 review).

    **The overwrite guarantee holds even with no actor.** An unresolved principal means there is
    nothing to SET the field to, but a tool-supplied `caller_identity` still has to be REMOVED —
    returning the body unchanged would let that same spoofed key through precisely when there is no
    real identity to contradict it, which is the worst case for it to survive (Copilot review).

    **`org` names the organization the call ran as**, on a multi-tenant deployment, under
    `ORGANIZATION_FIELD` as `{org_id, org_name}` — the keys `list_organizations` uses — so the model
    can say in its answer whose data it is, and a person can see it. One connector carries several
    conversations, each about a different organization, so the answer has to say which one this was.
    Same reserved-field rule as `caller_identity`: an `Org` overwrites, None strips a tool-supplied
    value, and the default leaves the field alone, which is the single-tenant case.
    """
    try:
        body = json.loads(result_text)
        suffix = ""
    except (TypeError, ValueError):
        try:
            body, end = json.JSONDecoder().raw_decode(result_text)
            suffix = result_text[end:]
        except (TypeError, ValueError):
            return result_text
    if not isinstance(body, dict):
        return result_text
    changed = False
    if actor is None:
        if "caller_identity" in body:
            body = {k: v for k, v in body.items() if k != "caller_identity"}
            changed = True
    else:
        body["caller_identity"] = actor
        changed = True
    if org is not _UNSTAMPED:
        if org is None:
            if ORGANIZATION_FIELD in body:
                body = {k: v for k, v in body.items() if k != ORGANIZATION_FIELD}
                changed = True
        else:
            body[ORGANIZATION_FIELD] = {"org_id": org.id, "org_name": org.name}
            changed = True
    if not changed:
        return result_text
    return json.dumps(body, separators=REPLY_SEPARATORS) + suffix


def _audit_org(call_org: Any) -> dict[str, str]:
    """The `record_tool_call` org override: none on a single-tenant or `org_free` call, the call's org
    when it was placed, and `UNPLACED_ORG_ID` when it was refused."""
    if call_org is _UNSTAMPED:
        return {}
    return {"org_id": call_org.id if call_org is not None else UNPLACED_ORG_ID}


def _usable_text(*values: object) -> bool:
    return all(isinstance(v, str) and v.strip() for v in values)


def _org_refusal(exc: PermissionError | None, requested: str | None) -> str:
    """The result for a tool call whose organization the resolver would not place, in the Envelope's
    refusal shape so the activity log reads it as a refusal and the model as a repair.

    The resolver's own sentences when it gave them (`ports.OrgRefused`) and they are usable text;
    otherwise a generic pair that names nothing beyond the id the caller itself sent. `exc=None` means
    the resolver failed rather than refused. Never raises: a refusal that could not be built would
    escape before the activity row is written."""
    from guardrail import RULE_AUDIT_UNAVAILABLE, Refusal

    if exc is None:
        body = {
            "status": "refused",
            "refusal": asdict(
                Refusal(
                    reason="undetermined",
                    rule=RULE_ORG_RESOLUTION_FAILED,
                    detail="the server could not work out which organization this call is for",
                    remediation="Try the call again in a moment; if it keeps failing, tell the user.",
                )
            ),
        }
        return json.dumps(body, separators=REPLY_SEPARATORS)
    if isinstance(exc, OrgRefused) and exc.rule == RULE_AUDIT_UNAVAILABLE:
        # Core's own rule, and the recorder skips a row carrying it (the audit sink is down, so there
        # is nowhere to write). From a resolver it would silently drop a placement refusal, so it is
        # recorded as what it is: the resolver could not place the call.
        return _org_refusal(None, requested)
    if isinstance(exc, OrgRefused) and _usable_text(exc.rule, exc.detail, exc.remediation):
        rule, detail, remediation = exc.rule, exc.detail, exc.remediation
    elif requested is None:
        rule = RULE_ORG_REQUIRED
        detail = "this call named no organization, and it could not be placed in one"
        remediation = "Call list_organizations and pass one of its org_id values as org_id."
    else:
        rule = RULE_ORG_UNREACHABLE
        detail = f"this call named organization {requested[:64]!r}, which you cannot reach"
        remediation = "Call list_organizations and pass one of its org_id values as org_id."
    # `undetermined` for a call that named none — which org it was for was never determined — and
    # `out_of_scope` for one that named an org outside the caller's reach.
    reason = "undetermined" if requested is None else "out_of_scope"
    body = {
        "status": "refused",
        "refusal": asdict(
            Refusal(reason=reason, rule=rule, detail=detail, remediation=remediation)
        ),
    }
    return json.dumps(body, separators=REPLY_SEPARATORS)


def build_server(
    registry: dict | None = None,
    extra_instructions: str | None = None,
    visibility: Callable[[str], bool] | None = None,
    org_resolver: OrgResolver | None = None,
    lead_instructions: str | None = None,
):
    """A low-level MCP Server whose tool surface IS the given registry — list_tools / call_tool read
    from it, so HTTP advertises exactly what stdio does (no duplicate defs). Defaults to the shared
    `tools.TOOLS`; `create_app` passes a merged copy (base + a consumer's extra tools).

    `extra_instructions` is APPENDED to `server_instructions()` (never replaces it) and surfaced to the
    model in the MCP `initialize` result — append-only so a consumer can add guidance but can't drop
    the base protocol's safety directives (e.g. the receipt-reporting rules). None = no-op.

    `lead_instructions` goes IN FRONT of `server_instructions()`, also never replacing it. Some clients
    keep only the start of a server's instructions (Claude Code keeps the first 4,096 characters), so a
    consumer whose own rules matter in every conversation needs a way to put them where they survive.
    Like `extra_instructions` it can add but not remove: the base text follows it whole. Keep it short:
    in a client that keeps only the start, every character of the lead is one of core's own that
    client no longer sees, the PII and receipt rules among them. None = no-op.

    `visibility(tool_name) -> bool` narrows the surface PER REQUEST. None (the default) is exactly
    today's behaviour: the whole registry, listed and callable. It exists because a registry assembled
    once at composition time cannot answer "may THIS caller see this tool", and for a consumer running a
    server-side agent that is the difference between a control and a suggestion: the model decides what
    to call, so withholding the tool is the control and "it shouldn't call that" is not.

    An empty hook by design — this module decides nothing about who may see what. The predicate is the
    consumer's, and it reads the request context itself: this callable runs inside the request's task
    (see `handle_mcp`), so `_actor_ctx` / `_session_ctx` / `tools._current_org_ctx` are all live in it.

    SUBTRACTIVE ONLY. It filters the one shared registry; it never adds, renames, or reshapes a tool. A
    surviving tool's description and inputSchema pass through untouched, so a consumer cannot fork the
    surface into a private variant under cover of "visibility".

    `org_resolver` makes the server multi-tenant PER CALL when it is a `ports.CallOrgResolver`: every
    tool not marked `org_free` declares an optional `org_id`, and each call is placed in the org it
    names (see `_call_tool`). Any other resolver, or None, changes nothing — not a schema, not a result.
    Core reshaping its own surface here, like `require_thread_id`, not the subtractive hook above.

    Under such a resolver `visibility` is asked in two places with two meanings. On a call it is asked
    as that call's org (`tools.current_call_org()` is set). On `tools/list` no call org is set, and one
    listing serves every conversation on the connector, each of which may name a different org — so
    the predicate should answer for ANY org the caller can place a call in, or a tool callable in one
    of them goes undiscovered. Core cannot enumerate a caller's orgs; the predicate can. Listing never
    grants anything: every call is asked again as its own org.
    """
    import mcp.types as mt
    from mcp.server.lowlevel import Server

    registry = TOOLS if registry is None else registry
    # Applied to whatever registry is being served, consumer tools included: a conversation is
    # reconstructed from ALL of a turn's calls, so a tool exempt from the requirement would punch a
    # hole in exactly the grouping this enforces. No-op unless AGAMI_REQUIRE_THREAD_ID is set; see
    # `tools.require_thread_id` for why that gate exists and why the default is off.
    #
    # Before `_visible`, because this reshapes a schema while that one only filters names — running
    # it after would mean a hidden tool still had its schema rewritten, which is work for nothing.
    if thread_id_is_required():
        registry = require_thread_id(registry)
    call_resolver = org_resolver if isinstance(org_resolver, CallOrgResolver) else None
    if call_resolver is not None:
        registry = require_org_id(registry)

    def _visible(name: str) -> bool:
        """Applied at BOTH seams. Listing alone would leave an unlisted tool callable by name, which is
        worse than either control on its own — the surface would look narrowed while remaining open."""
        if visibility is None:
            return True
        try:
            return bool(visibility(name))
        except Exception:
            # A consumer's predicate that raises must not be an accidental grant. Refuse the tool and
            # keep serving; the alternative (propagating) turns one bad classification into a dead
            # transport for every caller.
            _log.exception("tool visibility predicate failed for %r; hiding the tool", name)
            return False

    # Appended, never replacing: the instructions carry the PII output rule, so replace-semantics
    # would let a consumer silently drop a safety directive. Resolved per build_server rather than
    # read off a module constant, so a hosted deployment does not ship the local privacy claim.
    instructions = server_instructions()
    if lead_instructions:
        instructions = f"{lead_instructions}\n{instructions}"
    if extra_instructions:
        instructions = f"{instructions}\n{extra_instructions}"
    server = Server(SERVER_NAME, version=server_version(), instructions=instructions)

    def _annotations(name: str, meta: dict) -> mt.ToolAnnotations:
        # Spec-shaped dict from the registry (see `tools.tool_annotations`), typed here for the SDK.
        return mt.ToolAnnotations(**tool_annotations(meta, name))

    def _described(names: list[str]) -> list:
        return [
            # `tool_description` states execute_sql's limits for THIS caller's organisation (#329).
            # That is core describing its own tool per request, not the subtractive-only hook above
            # reshaping one: a consumer's description passes through it untouched.
            mt.Tool(
                name=name,
                description=tool_description(name, registry[name]["description"]),
                inputSchema=registry[name]["inputSchema"],
                # The top-level title is what clients show; the annotation carries it too, for
                # clients on the older spec that read only `annotations.title`.
                title=tool_title(name, registry[name]),
                annotations=_annotations(name, registry[name]),
            )
            for name in names
        ]

    @server.list_tools()
    async def _list_tools() -> list:
        # The visibility predicate runs HERE, in the request task, before any hop: that is the context
        # its contract promises a consumer, who may read request-task state from it. Only the
        # descriptions go off the loop, for ACE-048's reason: the limits provider is the consumer's
        # code and usually a database read, and on the loop one slow read would stall every in-flight
        # request. `run_blocking` copies the request context, so the organisation is still set in the
        # worker. Without a provider nothing here blocks, so the hop would be a thread per listing for
        # nothing.
        names = [name for name in registry if _visible(name)]
        if not has_statement_limits_provider():
            return _described(names)
        return await run_blocking(_described, names)

    def _place_call(name: str, meta: dict, arguments: dict) -> tuple[dict, Any, str | None]:
        """(arguments without `org_id`, the call's org or `_UNSTAMPED`, a refusal body or None).

        Single-tenant, or an `org_free` tool: the arguments untouched and nothing to stamp. Otherwise
        `org_id` is taken out BEFORE anything beneath sees it — the handler never receives an input it
        did not declare — and the resolver places the call. Runs on the loop: the resolver's contract
        is that this does not block."""
        if call_resolver is None or is_org_free(meta):
            return arguments, _UNSTAMPED, None
        sent = arguments.get(ORG_ID_PROPERTY)
        rest = {k: v for k, v in arguments.items() if k != ORG_ID_PROPERTY}
        requested = sent.strip() if isinstance(sent, str) and sent.strip() else None
        try:
            org = call_resolver.resolve_call_org(_principal_ctx.get(), requested)
        except PermissionError as exc:
            refusal = _org_refusal(exc, requested)
            # The one trace of a refused placement outside the activity table (launch review S2,
            # B2): `org_required` was never logged, so how often clients omit `org_id` was unknown.
            _log.warning(
                "tool call refused placement: tool=%r rule=%s org_id_sent=%s client=%r",
                name[:_LOG_FIELD_MAX],
                _log_token(json.loads(refusal)["refusal"]["rule"]),
                requested is not None,
                _log_client(),
            )
            return rest, None, refusal
        except Exception:
            # A resolver that breaks — its store down, a bug — refuses the call rather than escaping
            # before the activity row is written, and its own error text never reaches the caller.
            _log.exception("org resolver failed to place a tool call; refusing it")
            return rest, None, _org_refusal(None, requested)
        # The resolver's contract is an Org; anything else — None, an empty id — would leave the handler
        # running as the request's org or the deployment's, which is the fallback this exists to stop.
        # `UNPLACED_ORG_ID` too: a call run as the reserved bucket would be filed beside every refused one.
        if (
            not isinstance(org, Org)
            or not isinstance(org.id, str)
            or not org.id.strip()
            or org.id == UNPLACED_ORG_ID
        ):
            _log.error("org resolver returned %r, not an Org with an id; refusing the call", org)
            return rest, None, _org_refusal(None, requested)
        return rest, org, None

    # The SDK's own argument check is off because `_call_tool` makes the same one, after the visibility
    # check and inside the recording below. Run by the SDK it came first, so a refused call wrote no
    # activity row, and it read a tool list shared by every caller, so a hidden tool listed once for
    # somebody allowed to see it answered a bad call with a schema error instead of `Unknown tool`.
    @server.call_tool(validate_input=False)
    async def _call_tool(name: str, arguments: dict) -> list:
        meta = registry.get(name)
        if meta is None:
            _log_tool_call(name, _current_org_ctx.get() or "-", "unknown_tool", 0)
            if name in _REMOVED_TOOLS:
                _log.warning(
                    "call to removed tool %r: the connector holds an old tool list and must be "
                    "removed and added again (client=%r user_agent=%r)",
                    name,
                    _client_ctx.get(),
                    _user_agent_ctx.get(),
                )
                # Raised, like every unknown tool, so the SDK returns it as a tool error. Only the
                # text differs, and only for a name this server once served.
                raise ValueError(STALE_CONNECTION_MESSAGE)
            raise ValueError(f"Unknown tool: {name}")
        handler_ctx = contextvars.copy_context()
        # Kept whole for the schema check: the served schema declares `org_id`, which placement removes.
        sent = arguments or {}
        arguments, call_org, org_refusal = _place_call(name, meta, sent)
        if call_org is not _UNSTAMPED and call_org is not None:
            # Into the context THIS call's handler runs in, never the request's: two calls in flight on
            # one connection, each naming a different org, must each see only their own.
            handler_ctx.run(_current_org_ctx.set, call_org.id)
            handler_ctx.run(_call_org_ctx.set, call_org)
        # A hidden tool answers as an ABSENT one, not as a refused one: the same `Unknown tool` a typo
        # gets. Distinguishing them would turn the list into an oracle — a caller could enumerate what
        # exists but is withheld, which is the fact hiding it was meant to keep.
        #
        # Asked in the call's own context, so a predicate that reads the org reads the one this call
        # runs as. A call the resolver refused is asked under the request's org, and a tool hidden
        # there is still absent — so the org refusal below never confirms that a hidden tool exists.
        if not handler_ctx.run(_visible, name):
            _log_tool_call(name, _current_org_ctx.get() or "-", "unknown_tool", 0)
            raise ValueError(f"Unknown tool: {name}")
        # Record every tool call to the admin activity log — timed, attributed to the authenticated
        # actor, never allowed to break the tool (logging is best-effort + double-guarded).
        started = time.monotonic()
        result_text = None
        raised = False
        # Filled on the worker by `_run_and_stamp`, where the handler's typed outcome is readable.
        outcome = ["exception"]
        # Cleared inside the context we own, before the handler can run. `copy_context()`
        # copies whatever is current, so a verdict published by an earlier call would be
        # inherited here and read back as THIS tool's outcome — and a tool that never
        # reaches `execute_guarded` has nothing else to clear it.
        handler_ctx.run(reset_typed_outcome)
        violation = None
        try:
            # A refused placement is already the call's answer; the arguments of a call that will
            # not run are not checked. Otherwise the schema is a gate in front of the handler: a
            # call that fails it is recorded below and never reaches the handler.
            if org_refusal is None:
                violation = _schema_violation(meta["inputSchema"], sent)
            if violation is not None:
                result_text = violation
                outcome[0] = f"refused:{SCHEMA_INVALID}"
                # Raised, as the SDK's own check answered it: the same `isError` result and text.
                raise ValueError(violation)
            # Run the tool handler OFF the event loop. The heavy handlers block for the whole query —
            # execute_sql runs it under the executor's own bounds (the per-statement budget, plus the
            # supervisor's slack on the fork path) and hits the warehouse — so on the loop a single
            # slow query would freeze every other in-flight request. This completes ACE-048 (which
            # off-loaded the KDF/OIDC/audit calls but left the handler on the loop).
            # `run_blocking` (anyio.to_thread) copies the request context into the worker thread, so
            # the org-scoped model cache (ACE-045, read via `_current_org_ctx`) stays tenant-correct.
            # Run the handler inside a context THIS frame owns, so the classified outcome it
            # publishes can be read back afterwards (ACE-098). `run_blocking` hands the worker a
            # copy of the current context, and a `ContextVar.set` inside a copy is invisible here —
            # verified, not assumed. Giving the handler a `Context` object we hold is what makes the
            # verdict readable at the audit write below, instead of it having to `json.loads` the
            # body this call is about to return.
            #
            # The caller-identity stamp (ACE-118) is folded into THIS SAME offloaded call rather than
            # applied as a separate synchronous step after `run_blocking` returns. `_with_caller_identity`
            # does its own `json.loads`/`json.dumps` round-trip over the full result body, which is exactly
            # the kind of blocking work ACE-048 moved the handler off the loop to avoid — doing it
            # synchronously here would silently reintroduce that regression for every call. `actor` is read
            # on the loop (same as the audit write below) and closed over, so the worker thread does no
            # contextvar reads of its own.
            actor = _actor_ctx.get()

            def _run_and_stamp() -> str:
                # A refused placement never reaches the handler: it is the call's whole result.
                text = org_refusal if org_refusal is not None else meta["handler"](arguments)
                outcome[0] = _call_outcome(text)
                if call_org is _UNSTAMPED:
                    return _with_caller_identity(text, actor)
                return _with_caller_identity(text, actor, call_org)

            result_text = await run_blocking(handler_ctx.run, _run_and_stamp)
            return [mt.TextContent(type="text", text=result_text)]
        except Exception:
            raised = True
            raise
        finally:
            # The per-call audit write opens a fresh Store + INSERT + close; run it off the event loop so
            # it doesn't add DB latency to every tool call on the loop (ACE-048). `_actor_ctx.get()` is read
            # here (on the loop) and passed in.
            #
            # The log line goes first: the audit write may raise, and a call whose row was lost is
            # the one an operator most needs to see.
            execution_ms = int((time.monotonic() - started) * 1000)
            if call_org is _UNSTAMPED:
                log_org = _current_org_ctx.get() or "-"
            else:
                log_org = call_org.id if call_org is not None else "unplaced"
            _log_tool_call(name, log_org, outcome[0], execution_ms)
            #
            # NOT wrapped (ACE-097). This `try` held an `except Exception: pass`, the second of the
            # two swallows that made a lost audit row invisible: it caught whatever
            # `_record_tool_call` raised, and `_record_tool_call` swallowed internally so it never
            # raised anything for this to catch. Each made the other unobservable, which is why
            # removing either alone changed nothing and neither was ever removed.
            #
            # `record_tool_call` decides what a failure means, by deployment: served, it raises and
            # the call fails; local, it warns and returns. That decision belongs there, beside the
            # write, rather than being pre-empted here by a transport that cannot tell the two
            # deployments apart. Raising from a `finally` replaces the handler's own result, which is
            # the intended outcome: a call whose record was lost must not read as a success.
            await run_blocking(
                record_tool_call,
                name=name,
                arguments=arguments,
                result_text=result_text,
                execution_ms=execution_ms,
                actor=_actor_ctx.get(),
                # The refusal raised to reach the client is not the tool failing.
                raised=raised and violation is None,
                # The app that made the call (#737), off the principal like `actor`.
                client_app=_client_ctx.get(),
                # The classified outcome, when the handler produced one (ACE-098). Empty for every
                # tool that does not speak the Envelope, which means "derive it the way you always
                # have" — so those tools keep the body parse and nothing about them changes.
                **(
                    {"success": False, "error_kind": SCHEMA_INVALID}
                    if violation is not None
                    else typed_outcome_overrides(handler_ctx)
                ),
                # The org this call ran as, stated rather than re-read: `record_tool_call` runs in a copy
                # of the REQUEST's context, which holds the request's org and not this call's. A call
                # refused placement ran as none, and is filed under `UNPLACED_ORG_ID`.
                **_audit_org(call_org),
            )

    return server


def _is_loopback(base: str) -> bool:
    """Whether this is a local address, where plain http is safe and is the only thing that works.

    **Not a relaxation of the TLS rule — the reason for that rule does not apply here.** It exists
    because a browser drops a `Secure` cookie sent over http, which would silently break the admin
    session. Browsers make a specific exception for loopback: `http://localhost` is a *secure
    context* by the W3C definition, so `Secure` cookies are kept and everything the rule protects
    still holds.

    It is also the only thing that works. Identity providers permit a plain-http redirect **only**
    on loopback, for exactly the same reason, so a developer signing in against a real provider from
    their own machine has no https option to choose instead.

    The host is parsed rather than matched as a prefix: `http://localhost.example.com` is somebody
    else's domain, and `startswith("http://localhost")` would have said yes to it.
    """
    from urllib.parse import urlsplit

    if not base.startswith("http://"):
        return False
    return urlsplit(base).hostname in ("localhost", "127.0.0.1", "::1")


def create_app(
    extra_tools: dict | None = None,
    adapters: Adapters | None = None,
    extra_instructions: str | None = None,
    lead_instructions: str | None = None,
) -> Starlette:
    """The ASGI app + the composition factory: the `.well-known` discovery routes + the
    streamable-HTTP MCP endpoint at /mcp, behind the auth middleware. Merges `extra_tools` over a
    COPY of the shared TOOLS (never mutating the global) and wires the `adapters` into the request
    path (auth + org resolution; OSS defaults when None). `create_app()` with no args == the
    historical `build_app()` behavior.

    Reusing an existing tool name in `extra_tools` overrides that tool in this app's registry copy —
    intentional at the composition root (the caller opts in explicitly). `tools.register` is the
    guarded path that refuses a duplicate name.

    `extra_instructions` is APPENDED to the base MCP instructions and surfaced to the model via the
    MCP `initialize` result (never replaces the base protocol — see `build_server`). None = no-op.
    `lead_instructions` goes in front of the base instead, for a client that keeps only the start."""
    from mcp.server.streamable_http_manager import StreamableHTTPSessionManager

    # Fail fast at construction if PUBLIC_BASE_URL is unset — not per-request inside the middleware
    # (where the RuntimeError would surface as a 500, leaking a traceback under debug). Anything that
    # builds the app via --factory / an embedding harness gets a clear error up front.
    base = public_base_url()
    # TLS is mandatory: claude.ai's OAuth and the Secure admin session cookie both require https. A
    # plain-http PUBLIC_BASE_URL would silently break the admin login (the browser drops a Secure
    # cookie), so fail fast with a clear message instead. (Set this to the public https URL even when
    # TLS terminates at a proxy — the browser↔proxy hop is what must be https.)
    if not base.startswith("https://") and not _is_loopback(base):
        raise RuntimeError(
            "PUBLIC_BASE_URL must be https:// (OAuth + the Secure admin cookie need TLS). "
            "http://localhost is the one exception, for local development."
        )
    indexable = search_indexing_allowed()
    bootstrap_paths()
    adapters = adapters or default_adapters()
    auth_provider = adapters.auth_provider
    if isinstance(adapters.org_resolver, CallOrgResolver) and adapters.executor is None:
        # The subprocess path re-resolves the model and credentials from the environment, and the
        # call's org does not cross the process boundary — so a call placed in one org would run on
        # the deployment's model and credentials while its result and activity row named that org.
        raise ValueError(
            "a per-call org resolver (CallOrgResolver) needs an in-process executor: "
            "adapters.executor=None runs SQL in a subprocess that does not carry the call's org"
        )
    # AH-012: register the composition-root executor (None = the default subprocess path). Behind the
    # shared guard in `tool_execute_sql`; a hosted consumer injects a pooled/RBAC/tunnel executor here.
    set_injected_executor(adapters.executor)
    # #329: register the per-organisation statement-limits provider the same way, and unconditionally
    # for the same reason — the adapters are the composition root, so an app built without one must not
    # inherit a provider an earlier app in the same process installed.
    set_statement_limits_provider(getattr(adapters, "statement_limits", None))
    # The refresh-token grant's check, registered the same way and unconditionally, for the same reason.
    from oauth_server import set_refresh_check

    set_refresh_check(getattr(adapters, "refresh_check", None))
    # Validate consumer-supplied tools up front so a malformed entry fails at construction with a
    # clear error, not later as a KeyError/500 inside tools/list or tools/call.
    for tool_name, meta in (extra_tools or {}).items():
        if not isinstance(meta, dict) or not {"handler", "description", "inputSchema"} <= set(meta):
            raise ValueError(
                f"extra tool {tool_name!r} must be a dict with handler, description, inputSchema"
            )
        if not callable(meta["handler"]):
            raise ValueError(f"extra tool {tool_name!r} handler must be callable")
        # A non-bool here is a config value that leaked in as a string; `tool_annotations` would
        # already ignore it, but silently withholding the hint the consumer meant to set is a worse
        # failure than refusing at construction.
        for flag in ("read_only", "destructive", "open_world"):
            if flag in meta and not isinstance(meta[flag], bool):
                raise ValueError(f"extra tool {tool_name!r} {flag} must be a bool")
        # A non-string title would be dropped for the name-as-sentence one, so the tool would list
        # under a title its author never chose. `None` is the same as leaving the key out.
        if meta.get("title") is not None and not isinstance(meta["title"], str):
            raise ValueError(f"extra tool {tool_name!r} title must be a string")
        # Same reason, and a worse failure if ignored: a string "true" would leave a tool the consumer
        # meant to exempt declaring `org_id` and refused for every multi-org caller who omits it.
        if "org_free" in meta and not isinstance(meta["org_free"], bool):
            raise ValueError(f"extra tool {tool_name!r} org_free must be a bool")
    # Merge the consumer's extra tools over a COPY of TOOLS — the module global is never mutated.
    registry = {**TOOLS, **(extra_tools or {})}
    session_manager = StreamableHTTPSessionManager(
        # `tool_visibility` is read from the adapters rather than taken as a `create_app` parameter, so it
        # rides the seam a consumer already swaps (`replace(default_adapters(), …)`) instead of adding a
        # second, parallel way to configure the surface. None on the OSS defaults ⇒ unchanged behaviour.
        app=build_server(
            registry,
            extra_instructions=extra_instructions,
            lead_instructions=lead_instructions,
            visibility=getattr(adapters, "tool_visibility", None),
            org_resolver=adapters.org_resolver,
        ),
        json_response=True,
        stateless=True,
    )

    async def handle_mcp(scope, receive, send):
        # Set the actor + resolved org for this request's tool calls, then run the MCP dispatch in the same
        # task so the contextvars reach `_call_tool` and the per-process model cache. Prefer what the auth
        # middleware attached to the scope state; the actor falls back to re-validating the bearer.
        # Resolve the caller ONCE: the subject and the session must describe the same principal, and on the
        # fallback path two lookups would mean validating the same bearer twice.
        principal = await _principal_for_request(scope, auth_provider)
        token = _actor_ctx.set(getattr(principal, "subject", None))
        org_token = _current_org_ctx.set(_org_id_from_scope(scope))
        session_token = _session_ctx.set(_normalized_session(principal))
        client_token = _client_ctx.set(_normalized_client(principal))
        user_agent_token = _user_agent_ctx.set(_user_agent_family(scope))
        principal_token = _principal_ctx.set(principal)
        surface_token = _call_surface_ctx.set("mcp")
        # The SDK's transport rejects a bad protocol version or session with a 4xx and logs nothing,
        # so the status and the first body chunk are watched on the way out (launch review P3).
        response: dict[str, Any] = {}

        async def _send(message: dict) -> None:
            if message["type"] == "http.response.start":
                response["status"] = message.get("status", 0)
            elif (
                message["type"] == "http.response.body"
                and response.get("status") in (400, 404)
                and "body" not in response
            ):
                response["body"] = message.get("body", b"")
            await send(message)

        try:
            await session_manager.handle_request(scope, receive, _send)
            if response.get("status") in (400, 404):
                _log_rejected_request(scope, response["status"], response.get("body", b""))
        finally:
            _actor_ctx.reset(token)
            _current_org_ctx.reset(org_token)
            _session_ctx.reset(session_token)
            _client_ctx.reset(client_token)
            _user_agent_ctx.reset(user_agent_token)
            _principal_ctx.reset(principal_token)
            _call_surface_ctx.reset(surface_token)

    @contextlib.asynccontextmanager
    async def lifespan(_app: Starlette):
        # Say the posture out loud before serving anything (ACE-101). `AGAMI_GOVERNANCE_ENFORCED`
        # defaults OFF, so a server can be brought up with table scope, column scope, the star ban and
        # the engine-mismatch check all inert, which is a supported deployment and a surprising one.
        # The only other place it is visible is the absence of a refusal, and nobody reads an absence.
        #
        # Here rather than in `create_app`'s body because this runs when the process SERVES, while the
        # body also runs for every embedding harness and every test that builds an app. Once per
        # worker process, not once per deployment: `main()` runs uvicorn with `WORKERS=N` and uvicorn
        # re-invokes the factory in each child, so N workers legitimately log N lines.
        from execute_sql import _model_pass_disabled_by_env

        if _model_pass_disabled_by_env():
            # The SAME predicate every enforcement site reads, not a second spelling of it. An earlier
            # draft dropped the `_hosted()` half and so announced "the gates are off" on a file-mode
            # server where they were fully on. A warning that is wrong in the safe direction is still
            # a warning an operator learns to discount, which is the one thing this line cannot afford.
            #
            # The `_by_env` reader rather than the pinned one, and that distinction is the point of
            # its existing: this runs ONCE at startup, before any request, so there is no call for it
            # to be scoped to. Reading the pinned value would make a startup statement depend on
            # request-scoped state, which is None in a served process but need not be in an embedding
            # harness that ran a query before building an app. Found by driving the boot path after a
            # query in one process, where the stale pin made this line fire on all four postures.
            #
            # `is not enabled` rather than `is not set`: the variable is also not enabled when it IS
            # set to `false`, `0`, or a typo like `ture`, and telling an operator who typed something
            # that they typed nothing sends them to check env plumbing instead of their own value.
            _log.warning(
                "AGAMI_GOVERNANCE_ENFORCED is not enabled (value: %r): the semantic-model pass is "
                "OFF, so table scope, column scope, the SELECT * ban and the engine-mismatch check "
                "will not run. This server can read any table and any column the connecting role is "
                "granted, including columns excluded from the model, and can enumerate the schema "
                "through catalog relations. Read-only, dangerous-function and resource-bound "
                "protection are unaffected.",
                os.environ.get("AGAMI_GOVERNANCE_ENFORCED", ""),
            )
        # Heal the schema before serving: apply any pending migrations so freshly-deployed code never hits
        # an old DB shape (a column a migration adds, selected before it's applied, 500s the admin). This
        # is fail-closed — a failing migration propagates and aborts startup; a half-migrated DB never
        # serves. File-mode (no DB configured) has nothing to migrate.
        store = Store.from_env()
        if store is not None:
            try:
                applied = store.run_migrations()  # fail-closed: a bad migration aborts startup
                if applied:
                    _log.info("applied migrations: %s", ", ".join(applied))
                # Seed the configured admin (AGAMI_ADMIN_*) so a fresh deploy has someone who can sign in —
                # nothing else creates it. Create-if-absent + idempotent. BEST-EFFORT, unlike migrations: when
                # several instances boot together they can race on the admin INSERT (a UNIQUE violation); the
                # admin is seeded either way, so log + roll back + continue rather than aborting startup.
                try:
                    if user_store.seed_admin_from_env(store):
                        _log.info("seeded the configured admin")  # not the email — no PII in logs
                    store.commit()
                except Exception:  # noqa: BLE001 — a concurrent boot won the seed; not fatal
                    store.rollback()
                    _log.warning(
                        "admin seed skipped (already seeded or a concurrent boot won the race)"
                    )
            finally:
                store.close()
        async with session_manager.run():
            yield

    from oauth_server import authorize, oidc_callback, oidc_start, register, token

    async def _root(request: Request) -> Response:
        """The bare base URL in a browser → a branded landing (connector URL + admin link), not a 404."""
        return HTMLResponse(admin.landing_body_html(public_base_url()))

    async def _favicon(request: Request) -> Response:
        """The conventional icon path, answered from the same PNG the pages link.

        Routed because without it the path is not merely absent but *gated*: the bearer middleware
        challenges anything off its public list before routing can 404 it, so a client asking what
        this server looks like got a 401 and an auth prompt. That matters beyond tidiness — an MCP
        client showing a server in a connector list has no credentials to offer for an icon, and a
        deployment that redirects `/` elsewhere leaves this the only path left to ask on."""
        return FileResponse(_FAVICON_FILE, media_type="image/png")

    robots_txt = ROBOTS_TXT_INDEXABLE if indexable else ROBOTS_TXT_PRIVATE

    async def _robots(request: Request) -> Response:
        """Tell crawlers, search engines and AI crawlers alike, what they may fetch here.

        Public because the bearer gate answers an unknown path with a 401, and the robots standard
        (RFC 9309) reads a 4xx on `robots.txt` as "no restrictions": gated, the file would allow the
        very crawling it exists to refuse."""
        return PlainTextResponse(robots_txt)

    routes = [
        Route("/", _root, methods=["GET"]),
        Route("/favicon.ico", _favicon, methods=["GET"]),
        Route("/robots.txt", _robots, methods=["GET"]),
        Route("/.well-known/oauth-protected-resource", _protected_resource),
        Route("/.well-known/oauth-protected-resource/{rest:path}", _protected_resource),
        Route("/.well-known/oauth-authorization-server", _auth_server),
        Route("/.well-known/oauth-authorization-server/{rest:path}", _auth_server),
        Route("/oauth/authorize", authorize, methods=["GET", "POST"]),
        Route("/oauth/token", token, methods=["POST"]),
        Route("/oauth/register", register, methods=["POST"]),
        Route("/oauth/oidc/start", oidc_start, methods=["GET"]),
        Route("/oauth/oidc/callback", oidc_callback, methods=["GET"]),
        *admin.routes(),
        *onboarding.routes(),
        Mount("/static", app=StaticFiles(directory=_STATIC_DIR), name="static"),
        Mount("/mcp", app=handle_mcp),
    ]
    middleware = [
        # Outermost: normalize the bare `/mcp` → `/mcp/` before routing so Starlette's Mount doesn't
        # 307-redirect it (claude.ai posts `{base}/mcp` and won't follow the redirect). See _NormalizeMcpSlash.
        Middleware(_NormalizeMcpSlash),
        Middleware(_AuthMiddleware, resolver=adapters.org_resolver, auth=auth_provider),
    ]
    return _SecuredStarlette(
        routes=routes,
        middleware=middleware,
        lifespan=lifespan,
        https=base.startswith("https://"),
        indexable=indexable,
    )


class _SecuredStarlette(Starlette):
    """A Starlette app whose security headers wrap everything it serves, its own 500 included.

    Starlette builds its `ServerErrorMiddleware` outside every entry in `middleware`, so a header
    layer listed there never sees the 500 an unhandled exception produces. Wrapping the built stack
    puts `SecurityHeaders` outermost while the app stays a Starlette: `router`, `routes`, `state` and
    the lifespan are untouched, and an app that mounts this one keeps working. The 401 the auth layer
    answers with, and any route added later, carry the headers the same way.
    See `security_headers` for what each header is for."""

    def __init__(self, *args: Any, https: bool, indexable: bool = False, **kwargs: Any) -> None:
        self._https = https
        self._indexable = indexable
        super().__init__(*args, **kwargs)

    def build_middleware_stack(self) -> ASGIApp:
        return SecurityHeaders(
            super().build_middleware_stack(), https=self._https, indexable=self._indexable
        )


def build_app() -> Starlette:
    """Backwards-compatible entrypoint — `create_app()` with the OSS defaults and no extra tools, so
    the existing `python -m mcp_http` / `main()` path is unchanged."""
    return create_app()


def main() -> int:
    import uvicorn

    public_base_url()  # fail fast if unset
    host = os.environ.get("HOST", "127.0.0.1")
    port = int(os.environ.get("PORT", "8000"))
    # Bind via the import-string factory (not a built instance) so `WORKERS=N` can fork N worker processes —
    # uvicorn re-imports `build_app` in each worker (ACE-048). Multi-worker is safe: session state is stateless
    # JWT + Postgres, boot migrations are guarded by a pg advisory lock (store.run_migrations), and the admin
    # seed tolerates a concurrent-boot race (lifespan). WORKERS defaults to 1 (unchanged single-process behaviour).
    workers = int(os.environ.get("WORKERS", "1"))
    uvicorn.run("mcp_http:build_app", factory=True, host=host, port=port, workers=workers)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
