"""The four port Protocols — the seams adapters plug into.

agami-core keeps one MCP implementation across deployments; deployment-specific behavior is
swapped at the composition root through these ports, never by forking a tool:

  - ``ActivitySink``     — where query-execution records go (file by default)
  - ``OrgResolver``      — single vs multi tenancy as a config flag, not a schema fork
  - ``AuthProvider``     — bearer token → principal (presence by default)
  - ``Executor``         — the connect-and-run step, *behind* the shared guard (built-in by default;
                           a consumer injects a pooled/RBAC/tunnel executor without forking the guard)

These are **interfaces only** — `typing.Protocol`, so an adapter satisfies a port by shape, with
no import coupling back to core. The OSS default adapters live in ``oss_adapters`` (so the local
product runs out of the box); a downstream consumer supplies its own.

The seam value types (``Org`` / ``Principal``) are stdlib dataclasses, not
pydantic models, so this module imports with **zero dependencies** — a consumer can depend on the
seams without pulling the model deps. The wire shapes that need validation (the 4-tool I/O) live
in ``contracts`` (pydantic). Each type is kept minimal — only what a default adapter or a
consumer needs.
"""

from __future__ import annotations

import unicodedata
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Protocol, runtime_checkable

if TYPE_CHECKING:
    # Only for type-checkers — kept out of the runtime import graph so the Protocols (and a
    # consumer that needs only the seams) import without the pydantic model deps. With
    # `from __future__ import annotations` the method annotations are lazy strings, and
    # @runtime_checkable only checks method *names*, so isinstance() works without these.
    from contracts import QueryExecutionRecord

    # ``ExecResult`` is defined in ``execute_sql`` (not here): it is the executor's result type and
    # ``execute_sql`` ships in the stdlib-lean plugin mirror that does NOT include this module, so it
    # cannot import ``ports`` at runtime. Referencing it under TYPE_CHECKING keeps the ``Executor``
    # annotation resolvable for type-checkers without a runtime import cycle.
    from execute_sql import ExecResult

# ---------------------------------------------------------------------------
# Seam value types (minimal — a consumer extends them when it needs more)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Org:
    """A resolved organization. The model hierarchy is org → datasource → subject-area; the
    default deployment is single-tenant (one Org)."""

    id: str
    name: str | None = None


@dataclass(frozen=True)
class Principal:
    """An authenticated caller. By default this is just token presence (one user); real
    providers populate identity/claims.

    `session_id` distinguishes CONCURRENT CLIENTS of the same subject — two windows under one login are
    otherwise indistinguishable here, so anything the server remembers per-caller (an active selection, a
    per-conversation binding) would be shared between them, last write wins. Optional because most auth
    paths have no such notion: presence auth, a hand-minted bearer, and a username/password check all
    leave it None, and a consumer must read it as "no session", never as an error. It is an identity, not
    a liveness signal — see `oauth_server._session_id`.

    `client` is the display name of the calling app or agent (#737) — what the app called itself when
    it registered, e.g. "Claude". Recorded on each tool call's audit row so an administrator can tell
    one app from another. **Self-declared, like a User-Agent**: a label for display, never an
    authorization input, and nothing may branch on it. None when the auth path knows no client (every
    provider but the OAuth one today, and any token minted before the claim existed). A provider that
    fills it should pass the value through `clean_client_name` first.
    """

    subject: str
    session_id: str | None = None
    client: str | None = None


#: The longest client name kept. Far beyond any honest app name; the cap bounds what an
#: unauthenticated registration can make every later audit row carry.
CLIENT_NAME_MAX_CHARS = 100


# Removed from a client name by code point, not by Unicode category, so the result does not change
# with the Python version's Unicode tables and nothing legitimate goes with them: the zero-width
# non-joiner and joiner (U+200C/U+200D) stay, because Persian words and emoji sequences such as
# "👩\u200d💻" need them.
_BIDI_CONTROLS = frozenset(
    "\u061c\u200e\u200f"  # Arabic letter mark, left-to-right and right-to-left marks
    "\u202a\u202b\u202c\u202d\u202e"  # embeddings and overrides
    "\u2066\u2067\u2068\u2069"  # isolates
)
# Line breaks that are not control characters: U+2028/U+2029 end a line for `str.splitlines` and
# for JavaScript. The zero-width space, word joiner and byte-order mark are invisible, so a name made
# of them would display as blank.
_LINE_BREAKS_AND_INVISIBLES = frozenset("\u2028\u2029\u200b\u2060\ufeff")


def _unsafe_in_a_name(ch: str) -> bool:
    if unicodedata.category(ch) == "Cc":  # C0 and C1 controls: a fixed set in every Unicode version
        return True
    if "\ud800" <= ch <= "\udfff":  # a lone surrogate from JSON: no database can encode it
        return True
    return ch in _BIDI_CONTROLS or ch in _LINE_BREAKS_AND_INVISIBLES


def clean_client_name(raw: object) -> str | None:
    """A client-declared app name made safe to store and display, or None when nothing is left.

    The name arrives from an unauthenticated registration, so it is untrusted text: anything that is
    not a string is dropped, and so are the characters that could forge or disguise a line of the
    activity log — control characters (newlines among them), the bidirectional marks, embeddings,
    overrides and isolates that could make one name read as another, the line and paragraph
    separators U+2028/U+2029, zero-width spaces, and lone surrogates. The joiners U+200C/U+200D stay.
    The rest is trimmed and capped. Blank after all that means "no name".

    The scan stops once the cap is reached: this runs on the event loop for an unauthenticated
    request, so its work must not grow with however long a name someone sends. Leading whitespace is
    skipped as it goes, so the result is the same as filtering everything, trimming and then capping.
    """
    if not isinstance(raw, str):
        return None
    kept: list[str] = []
    for ch in raw:
        if _unsafe_in_a_name(ch) or (not kept and ch.isspace()):
            continue
        kept.append(ch)
        if len(kept) == CLIENT_NAME_MAX_CHARS:
            break
    return "".join(kept).strip() or None


# ---------------------------------------------------------------------------
# The four ports
# ---------------------------------------------------------------------------


@runtime_checkable
class ActivitySink(Protocol):
    """Sink for runtime activity, written through the single ``execute_sql`` chokepoint.

    OSS default = the file/jsonl writer (keeps the local skill working). Record shape is the
    local log record (``contracts.QueryExecutionRecord``)."""

    def record_query_execution(self, record: QueryExecutionRecord) -> None: ...


@runtime_checkable
class OrgResolver(Protocol):
    """Resolve the calling context to an ``Org`` — the single/multi-tenant seam.

    OSS default = single-tenant (returns the one configured org). An implementation that *can* fail to
    place a caller raises ``PermissionError`` to refuse — the server turns that into a 403, so a
    resolver never has to choose between a wrong default and a 500.

    Unlike ``AuthProvider``, the HTTP server calls ``resolve_org`` on the event loop, once per request
    and never from two threads, so an implementation may hold a connection that only its opening thread
    can use. It must not block for long: answer from memory and refresh rarely, or every other request
    waits."""

    def resolve_org(self, ctx: object | None = None) -> Org: ...


# The activity-log org for a tool call refused placement: it ran as no org, so it is filed under none.
# RESERVED: no tenant may carry this id, or that tenant's activity view would list other callers'
# refused calls. A consumer that registers organizations must refuse it; core refuses to resolve a
# request or a call to it, and never lists it as a tenant's activity.
UNPLACED_ORG_ID = "__unplaced__"


class OrgRefused(PermissionError):
    """A resolver's refusal to place ONE tool call, carrying what the caller is told.

    `rule` names the refusal on the activity log; `detail` says what was wrong and `remediation` what to
    do. All three are sentences the caller reads, so they name nothing the caller could not already
    see — never an org the caller does not reach. A plain `PermissionError` is accepted too and gets a
    generic message.
    """

    def __init__(self, rule: str, detail: str, remediation: str) -> None:
        super().__init__(detail)
        self.rule = rule
        self.detail = detail
        self.remediation = remediation


@runtime_checkable
class CallOrgResolver(OrgResolver, Protocol):
    """An ``OrgResolver`` that places EACH TOOL CALL in an organization the call names — multi-tenancy.

    Optional: a resolver that has this method is what makes a deployment multi-tenant in core's eyes.
    Then every tool except those marked ``org_free`` declares an ``org_id`` input, core takes it out
    of the arguments before the handler runs, and asks this method which org the call runs as. The
    answer scopes that one call — ``tools.current_org_id()`` reads it inside the handler — and is
    stamped on the call's result and its activity row. A resolver without it (the OSS single-tenant
    default) leaves every schema and every call exactly as before.

    Why per call and not per request or per session: one client authorization can carry several
    conversations at once, each about a different organization, so anything the server remembers
    between calls — a selection, a session binding — is shared by all of them, last write wins. The
    call is the only unit that belongs to one conversation.

    ``principal`` is what the auth provider validated for this request (None if nothing was).
    ``requested_org_id`` is the stripped ``org_id`` the call sent, or None when it sent none. Return
    the ``Org`` the call runs as; raise ``OrgRefused`` (or any ``PermissionError``) to refuse it.
    Never fall back to some other org when the requested one is unreachable. Called on the event loop,
    so it must not block: answer from data already in memory.

    ``resolve_org`` still runs once per request, before any tool, and a ``PermissionError`` there is a
    403 for the whole request. So it must return SOME ``Org`` for every principal a call could place —
    a home org, or a placeholder that matches no data — and refuse only a principal in no tenant at all.
    Its answer filters the tool list and is never the org an org-scoped call runs as.
    """

    def resolve_call_org(self, principal: object | None, requested_org_id: str | None) -> Org: ...


@runtime_checkable
class AuthProvider(Protocol):
    """Validate a bearer token → ``Principal`` (or ``None`` if invalid).

    OSS default = presence only (enough for a token-gated server); real providers come later.

    An implementation **may block** — a database lookup on every call is fine. The HTTP server calls
    ``validate_token`` on a worker thread, off the event loop, so a slow check delays only its own
    request. It must therefore be **thread-safe**: concurrent requests call it at the same time from
    different threads. It runs in a copy of the request's context, so a contextvar it sets is not seen
    by the caller; return everything the request needs on the ``Principal``."""

    def validate_token(self, token: str) -> Principal | None: ...


@runtime_checkable
class Executor(Protocol):
    """Connect to a datasource and run **already-vetted** SQL — the only swappable part of the
    execution path. It runs *inside* the guarded envelope (guard → executor → shape/log), so it
    **only ever receives SQL the guard already passed**, never raw user input; it does no guarding,
    logging, or governance itself. This is the seam a hosted consumer overrides to supply a
    pooled / per-user-RBAC / SSH-tunnel executor **behind agami-core's one guard** — no fork.

    ``profile`` is the datasource identity a pooling executor keys its reused connection on. The
    built-in OSS default (subprocess/direct connect-per-query) implements this same shape, so a
    plain deploy is unchanged.

    Returns:
        An ``ExecResult``. Returning ``None`` (or anything else) is a contract violation and is
        reported to the caller as ``failed`` / ``other`` — never as a successful empty result.

    Raises:
        ``execute_sql.ExecutorError`` for a connect / credential / driver / run failure. That is the
        classified channel: its ``code`` picks the ``Failure.kind`` the caller sees. Its ``msg`` is
        relayed only for the authored codes 2 and 3; for every other code the caller gets the fixed
        sentence for the kind, and ``msg`` goes to the audit detail and the server log only. An
        adapter that wants a specific kind raises this with that kind's code, looked up in
        ``execute_sql.FAILURE_KIND_TO_EXIT`` (``sign_in_required`` when the asking person's own
        credential is missing or cannot be renewed). Use ``.get(kind, 4)`` for a kind an older core
        may not have, so the failure stays classified.

        Any **other** exception is caught by ``execute_guarded`` and becomes ``failed`` / ``other``
        with a generic, value-free message; the raw text and stack go to the server log only. So a
        pooled executor's own ``PoolError`` is safe to raise — it will not escape the chokepoint and
        it will not skip the audit row — but it will not reach the caller either. Prefer
        ``ExecutorError``."""

    def execute(self, vetted_sql: str, creds: dict[str, str], *, profile: str) -> ExecResult: ...


class RefreshRefused(Exception):
    """Raised by an ``Adapters.refresh_check`` to refuse a refresh-token grant: the person should no
    longer be renewed (for instance, their identity provider says they lost access).

    The token endpoint answers ``invalid_grant``, which sends the client back through sign-in, and
    revokes the presented token's lineage. The message is for the server log only; it never reaches
    the client. Any other exception from the check is a server error, not a refusal (see
    ``oauth_server.set_refresh_check``)."""


# ---------------------------------------------------------------------------
# Composition-root container — the adapters passed as one argument
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Adapters:
    """The port adapters, bundled so ``mcp_http.create_app`` takes them as one argument.

    A consumer builds this with its own implementations of the ports (its own ``OrgResolver``,
    ``AuthProvider``, ``ActivitySink``, and optionally an ``Executor``);
    passing ``adapters=None`` to ``create_app`` uses the OSS defaults (``mcp_http.default_adapters``).
    Today ``create_app`` wires ``auth_provider`` + ``org_resolver`` into the request path;
    ``activity_sink`` is carried here for consumers and not yet referenced by a core call site.

    ``executor`` is optional and defaults to ``None`` — meaning "use the built-in executor" (the
    subprocess/direct connect-per-query path, byte-identical to today). A consumer sets it to run
    execution in-process behind the shared guard (see ``tools.tool_execute_sql``)."""

    activity_sink: ActivitySink
    org_resolver: OrgResolver
    auth_provider: AuthProvider
    executor: Executor | None = None
    # `tool_visibility(tool_name) -> bool` narrows the ADVERTISED tool surface per request. None (the
    # default) is exactly today's behaviour — the whole registry, listed and callable. A registry
    # assembled once at composition time cannot answer "may THIS caller see this tool", and for a
    # consumer running a server-side agent that gap is the difference between a control and a
    # suggestion: the model chooses what to call, so withholding the tool is the control. Subtractive
    # only — it filters the one shared registry and never adds or reshapes a tool. See
    # `mcp_http.build_server` for where it is applied (both list AND call, deliberately).
    #
    # Hiding `get_datasource_schema` does not hide column names from a caller who keeps
    # `execute_sql`: a column-scope refusal lists the declared columns of the tables its statement
    # reads (#386; SECURITY.md, "What a refusal may name").
    tool_visibility: Callable[[str], bool] | None = None
    # `statement_limits(org_id) -> {"max_rows": int | None, "timeout_s": int | None} | None` supplies an
    # organisation's own row cap and statement deadline (#329). None (the default) is today's
    # behaviour: every organisation gets `AGAMI_SQL_MAX_ROWS` / `AGAMI_SQL_TIMEOUT_S`. Core stores no
    # such setting — the consumer owns the storage and the admin screen, core only asks — and a
    # missing, None or unusable value falls back to the environment. See
    # `tools.set_statement_limits_provider` for the contract and `tools.pinned_statement_limits` for how
    # one call's answer is held identical on both sides of the fork.
    statement_limits: Callable[[str], Mapping[str, Any] | None] | None = None
    # `refresh_check(username) -> None` is asked on every refresh-token grant, after core has validated
    # the presented token and before it issues anything; it refuses by raising `RefreshRefused`. None
    # (the default) is today's behaviour: a valid refresh token renews with no further question. It
    # exists so a consumer whose sign-in depends on something an identity provider can withdraw (a
    # directory group, say) can re-ask on renewal rather than only at the next interactive sign-in. See
    # `oauth_server.set_refresh_check` for the contract, including why it must fail open.
    refresh_check: Callable[[str], None] | None = None
