#!/usr/bin/env python3
"""
The shared MCP tool registry + implementations — one impl, both transports.

`TOOLS` (name → {handler, description, inputSchema}) is the single source both the stdio
entrypoint (`mcp_harness`) and the HTTP entrypoint (`mcp_http`) advertise, so a client sees the
same surface and behavior whether it connects over stdio (Claude Desktop) or HTTP (claude.ai).

The surface is the **4 product tools**: `list_datasources`, `get_datasource_schema` (adaptive),
`get_prompt_examples`, `execute_sql`.

Design constraints (match the rest of agami):
  - The execute_sql tool is pure-stdlib. The model-backed tools import the
    `semantic_model` package (Pydantic) lazily and surface a clear "install the model deps" error
    if it's absent — so execution still works on a bare install.
  - **No data leaves the machine.** SQL is executed locally by shelling out to `execute_sql` (the
    same executor the skills use), which runs the scope gates and reports the fan/chasm and
    aggregation findings on the receipt; the model is read from `<artifacts_dir>/<profile>/`.
"""

from __future__ import annotations

import contextlib
import csv
import functools
import hashlib
import io
import json
import logging
import math
import os
import re
import subprocess
import sys
import threading
import time
import uuid
from collections.abc import Callable, Iterable, Iterator, Mapping
from contextvars import ContextVar, Token
from dataclasses import asdict
from pathlib import Path
from types import MappingProxyType
from typing import TYPE_CHECKING, Any, NamedTuple

if TYPE_CHECKING:
    from ports import Org

# ---------------------------------------------------------------------------
# Paths & config resolution (mirrors execute_sql.py / file-layout.md exactly)
# ---------------------------------------------------------------------------
import agami_paths

# The guardrail contract is stdlib-only by construction, so importing it here costs a bare install
# nothing — unlike `sql_guard`, which is still imported lazily inside `check_read_only`. `Envelope`,
# `Failure` and `Refusal` are CONSTRUCTED at this layer (the tool edge owns the outcomes that never
# reach the execution chokepoint), so they cannot be TYPE_CHECKING-only the way `Refusal` was.
from guardrail import (
    PRE_MODEL_RULES,
    RECEIPT_BEFORE_MODEL,
    RECEIPT_BUILD_FAILED,
    RECEIPT_GOVERNANCE_DISABLED,
    RECEIPT_NO_MODEL,
    RULE_AUDIT_UNAVAILABLE,
    RULE_STORE_UNAVAILABLE,
    Envelope,
    Failure,
    Receipt,
    Refusal,
    core_version,
    receipt_from_assembled,
    undetermined_receipt,
)
from ports import clean_client_name

# The tool edge's logger. The audit write is best-effort — it must never break an answer — but
# "best-effort" is not "silent": a permanently broken sink has to be distinguishable from a working
# one, or the audit trail can be absent for weeks with nothing to notice it by. Everything that is
# swallowed here is logged at WARNING with its exception instead.
_LOG = logging.getLogger(__name__)

# Every tool reply is serialised compactly (#418). The reader is a model, which gets nothing from
# indentation and pays for every character of it: pretty-printing was ~25% of a schema reply's JSON
# and ~22% of an execute_sql result. Files written to disk and the CLI's own output stay
# pretty-printed — people read those. `mcp_http` re-serialises each reply to stamp
# `caller_identity`, so it uses this same constant; otherwise it would restore the whitespace.
REPLY_SEPARATORS = (",", ":")

# Secrets + per-user state live under <artifacts_dir>/local/. Re-resolved after bootstrap() in main().
AGAMI_LOCAL = agami_paths.local_dir()
CREDENTIALS_PATH = agami_paths.credentials_path()
CONFIG_PATH = agami_paths.config_path()
QUERY_LOG = agami_paths.query_log_path()
TOOL_CALL_LOG = AGAMI_LOCAL / "tool_calls.jsonl"

SERVER_NAME = "agami"


def server_version() -> str:
    """Best-effort version: the AGAMI_VERSION env override, else the installed package metadata.
    Shared by both transports' serverInfo, and the same value every receipt records
    (`guardrail.core_version`, the one source)."""
    return core_version()


# Client-facing usage guidance, surfaced by both transports. Describes the 4-tool flow;
# no save_correction (that's a skill operation, not on the MCP surface).
#
# The opening sentence is the ONE part that differs by deployment, and it has to: it is a privacy
# claim. "All execution is local — no data leaves the machine" is true and worth saying on the
# stdio/skill path, and simply false on a hosted server, where the SQL runs in the container and the
# rows come back over the wire. It shipped verbatim on both. Everything after it is identical, so
# the split is one sentence rather than two copies of the flow.
_LOCAL_PREAMBLE = (
    "agami local datasource agent. The NL→SQL intelligence runs on your side; these tools provide "
    "the local semantic model + curated examples and execute SQL locally. All execution is local.\n"
)
_HOSTED_PREAMBLE = (
    "agami datasource agent, running as a HOSTED server. The NL→SQL intelligence runs on your "
    "side; these tools provide the deployment's semantic model + curated examples, and execute "
    "SQL on the server against the configured warehouse — query text and result rows leave your "
    "machine and are recorded in this deployment's activity log.\n"
    # #364. Hosted only, because only the hosted path enforces it.
    "The model can change between your calls. get_datasource_schema returns a `model_version`; "
    "pass it on every execute_sql. A `stale_model` refusal means the schema and examples you hold "
    "are out of date, even from earlier in this conversation: fetch both again and rewrite.\n"
    # #376. Hosted only, because only the hosted path enforces it.
    "When a datasource has stored examples, execute_sql also needs `example`: an id "
    "get_prompt_examples returned, and whether you 'followed' it or it was 'shown_only'. So call "
    "get_prompt_examples before your first execute_sql on a datasource; 'shown_only' is always "
    "an acceptable answer when no example fits, and never bend the SQL to fit an example.\n"
)
# What a `get_datasource_schema` response tells a client when the datasource has stored examples
# (#301). The only instruction to call get_prompt_examples lived in the instructions above, which a
# host may weight below its own, and clients skipped it — so the call every client makes carries a
# count and this line. Never the examples themselves: ranking and returning them is
# get_prompt_examples' job, and the schema response stays the model.
_EXAMPLES_REMINDER = (
    "Call get_prompt_examples with the user's question as `query` before writing SQL, unless you "
    "have already called it for this question."
)

_SHARED_INSTRUCTIONS = (
    "Flow: (1) list_datasources, then get_datasource_schema for the datasource the question "
    "touches (it sizes itself — pass `area` or `dataset_names` to SCOPE it, `query` to rank "
    "metrics; a `dataset_names` call also returns those tables' joins and metrics, so it is what "
    "you need to write the SQL; joins to tables you didn't name come in brief under "
    "`joins_to_other_tables`, so name every table you will query). (2) Examples-first — call get_prompt_examples with the user's "
    "question as `query` and mirror the closest match; use metric `calculation`/`binding` "
    "verbatim. (3) execute_sql (the safety pass runs inside it; "
    "a table's declared `default_filters` are NOT applied — write one into the SQL yourself if "
    "the question needs it). (4) Read the returned `receipt`.\n"
    "Ambiguities: when the schema returns `ambiguities` and the user's question matches one's "
    "`when` without already settling it, follow its `behaviour`. `ask`: before running SQL, ask "
    "the user which option they mean, listing the option labels (default first). "
    "`answer_and_offer`: answer with the `default` option, say which one you used, and offer "
    "the others. Each option's `how` says how to write the SQL for it; it is for you, not the "
    "user. Ask and offer in the user's terms, using the option labels, and never name tables, "
    "columns, subject areas or column groups. An entry under `ambiguity_signposts` isn't open "
    "yet: if the question matches its `when`, make the call its `open` names before writing SQL.\n"
    "Columns: write the statement from the columns the schema returned for those tables, and "
    "nothing else. **Name every column you PROJECT — never a bare `*` or `t.*`**, in the outer "
    "query, a subquery and a CTE body alike: a star returns columns the statement never names, so "
    "nothing can check them against the model, and it is refused anywhere it stands as a "
    "projection. Name them even where the same list appears a few lines above. `COUNT(*)` is "
    "fine — there the star is inside the count and the projection is the count, so it is not "
    "affected by any of this. A `*` passed to any other call, and DuckDB's `COLUMNS()`, are "
    "refused like a projected star. "
    "Reuse a select-list alias only as a whole ORDER BY or GROUP BY item; in WHERE, HAVING or a "
    "later select item write its expression out, or filter in an outer query. "
    "A plausible name is not a declared one, and a column missing from the table's "
    "own entry is out of scope however obvious it looks beside the ones that are there. The same "
    "holds for area, table and metric names: copy them from a response, never from the user's "
    "wording. A "
    "column group showing a `column_count` has columns the reply left out: open it before "
    "concluding one is missing. A "
    "response sized down to `summary` or `index` carries no columns at all, so ask for the "
    "tables you are about to write (`dataset_names`) before concluding a column is missing.\n"
    "A scope refusal is a repair, not a dead end. `status:'refused'` on rule `column_scope` or "
    "`table_scope` is most often the same mistake as the database's `column_not_found` and takes "
    "the same fix: re-read what that table declares, rewrite with declared names, and retry. A "
    "`column_scope` refusal's `remediation` lists what the tables your statement reads DO "
    "declare: use it to correct a misspelt name, never as a stand-in for the one refused. "
    "Read the refusal's `detail` first, because two cases are not that. A table name matching "
    "more than one schema is repaired by qualifying it (`schema.table`), not by renaming it. And "
    "a column can be absent from the model ON PURPOSE, which is how a model author makes one "
    "unreadable, so never answer with a near-neighbour column in place of the one refused. When "
    "nothing declared can answer the question, say which column the model does not carry, in the "
    "user's own words rather than as an instruction to go and edit the model.\n"
    "Steps 1 and 2 are INDEPENDENT: get_datasource_schema and get_prompt_examples share no state "
    "and neither reads the other's answer, so issue them in the same turn with the same question "
    "text. Never serialize what is independent — and when a question spans several datasources, "
    "fan the pair out per datasource rather than walking them one at a time.\n"
    "If a get_datasource_schema response carries `prompt_examples`, the datasource has stored "
    "examples: fetch them before writing SQL if you have not already.\n"
    "Dialect: list_datasources reports it per datasource as `engine` (the engine the model "
    "declares) and `database_type` (that engine as a lowercase label). When the model declares no "
    "single engine, `engine` is absent and `database_type` is empty on a served deployment or "
    "taken from the local credentials. Take the dialect from there and never assume one. A "
    "metric's `binding` "
    "already arrives resolved to that dialect, so copy it rather than translating it — but the "
    "rest of the statement is yours to write in the right one, and date arithmetic, string "
    "functions and casts are where a guess shows up. When list_datasources carries "
    "`dialect_rules`, follow them: they list what that engine rejects and what to write instead. "
    "A get_datasource_schema response names the engine and points back here rather than repeating "
    "them, so fetch them once per datasource.\n"
    "The receipt is on EVERY status execute_sql returns, and execute_sql's own description defines "
    "its five sections — columns, tables, joins, aggregates, assumptions — field by field, "
    "including what each status value means. Read it there. What belongs here is what you DO with "
    "it, because that outlives any one field. (a) SHOW the user every join and every 'output' "
    "column whose `review_state` is present and not 'approved' — those are joins and metric "
    "definitions they have not signed off, and you never hide one. (b) Don't refuse on an "
    "unreviewed metric — answer and warn. (c) Surface a section's `undetermined` sentence whenever "
    "it is non-null: it is the difference between checked-and-clean and not-checked, because an "
    "empty `items` with that marker set means NOT CHECKED while an empty `items` with a null "
    "marker means checked and clean. Reporting only `items` turns 'not checked' back into "
    "'nothing wrong', which is the one reading the receipt exists to prevent. (d) An `omitted` "
    "filter (`receipt.tables.items[].filters`), a `multiplied` aggregate whose "
    "`result_affected` is true and an `unmatched` output column are each a real gap between what "
    "the org means and what the answer counted — name the "
    "number affected and why, and re-run when the question wanted the other reading.\n"
    # Launch review C5: the numbers were right and the comparison drawn from them was wrong, because
    # the model ranked and subtracted by reading the table.
    "Comparisons: any ranking, ratio, gap or difference you state in an answer must come from a "
    "column the query computed, never from mental arithmetic on the returned table.\n"
    "Caller identity: when a tool result includes `caller_identity`, that is the verified asker — "
    "resolve any self-referential term in the question ('my', 'me', 'I', 'mine') against it, never "
    "against a stored example's SQL, even one you are otherwise mirroring closely.\n"
    "Corrections: there is no tool on this surface for saving one, and that is deliberate — "
    "writing a correction back into the semantic model or the example library is an agami skill "
    "operation, not an MCP call. So apply a correction within this conversation and say plainly "
    "that it is not persisted. Never tell the user you have remembered or saved something you "
    "have no tool to save.\n"
    "PII: a column marked `sensitive: true` is the model author asking you to handle it with care. "
    "Prefer COUNT/COUNT(DISTINCT)/filter/GROUP BY/JOIN over projecting raw per-row values — "
    "'unique emails' → COUNT(DISTINCT email) — and to disambiguate identical labels, project the "
    "non-sensitive id. Nothing stops you: this is judgement, not a gate, and the receipt reports "
    "which sensitive columns an answer projected. Project them when the question genuinely needs "
    "them and say that you did. A column that must not be readable at all is not in the model, and "
    "a statement naming it is refused as out-of-scope.\n"
    "Activity log: on EVERY tool call (not just execute_sql), pass a `thread_id` (one per conversation, "
    "reused across all its calls) and a `correlation_id` (one per user question/turn, reused across the "
    "calls answering it, fresh when they ask something new), plus `user_question` (the user's question "
    "VERBATIM — keep it the SAME across the calls answering it; on execute_sql your own refinement goes "
    "in `raw_query`, never in `user_question`) — so a deployment admin sees the whole conversation, and "
    "within it 'user asked X → agent made N calls'. Best-effort; omit if unknown."
)


def server_instructions() -> str:
    """The client-facing instructions for THIS deployment.

    Read at build_server / initialize time rather than at import, because `AGAMI_DB_URL` — the
    signal `_hosted()` reads, and the same one `Store.from_env` and `tools._audit_is_load_bearing`
    use — is environment, and a module constant froze the local wording into every hosted image.

    Still not replaceable by a consumer: `build_server(extra_instructions=...)` appends to this and
    never substitutes for it, so the PII rule below cannot be dropped by composition.
    """
    from execute_sql import _hosted  # local import: keeps the module import graph acyclic

    return (_HOSTED_PREAMBLE if _hosted() else _LOCAL_PREAMBLE) + _SHARED_INSTRUCTIONS


# Back-compat for anything importing the constant: the LOCAL wording, which is what it always held.
# Both transports call `server_instructions()`; this exists so an out-of-tree import does not break.
SERVER_INSTRUCTIONS = _LOCAL_PREAMBLE + _SHARED_INSTRUCTIONS


def bootstrap_paths() -> None:
    """Re-resolve the module-level paths at startup. agami_paths.bootstrap() also runs a one-time
    migration of any *legacy* ~/.agami install into the current <artifacts_dir>/local layout — new
    installs never create ~/.agami, so the migration is a no-op once there's nothing to move (it's
    a backward-compat shim, safe to drop in a later cleanup). Every entrypoint calls this so the
    paths reflect the resolved (possibly migrated) artifacts dir."""
    global AGAMI_LOCAL, CREDENTIALS_PATH, CONFIG_PATH, QUERY_LOG, TOOL_CALL_LOG
    agami_paths.bootstrap()
    AGAMI_LOCAL = agami_paths.local_dir()
    CREDENTIALS_PATH = agami_paths.credentials_path()
    CONFIG_PATH = agami_paths.config_path()
    QUERY_LOG = agami_paths.query_log_path()
    TOOL_CALL_LOG = AGAMI_LOCAL / "tool_calls.jsonl"


def _load_config() -> dict[str, Any]:
    if CONFIG_PATH.exists():
        try:
            return json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            pass
    return {}


# Successful resolutions only — see `_sole_served_datasource` for why a failure must not be cached.
_SOLE_SERVED: dict[str, str] = {}


def _sole_served_datasource(org_id: str) -> "str | None":
    """The datasource this deployment serves, when it serves exactly ONE. Else None.

    "Exactly one" is the whole rule. With one served model there is no ambiguity about which
    datasource an omitted `datasource` argument means; with two there is, and guessing would be
    worse than the refusal — so several (or none) returns None and the caller falls through.

    Memoized per org, because this sits under `resolve_profile` on the per-request path and the
    alternative is a fresh Store connection per tool call.

    **Only a SUCCESS is memoized.** An `lru_cache` here would also pin the `None` this returns when
    the store is unreachable — and a container that starts before its database is ready, or takes
    one blip on its first tool call, would then fall back to the literal 'default' for the life of
    the process, silently reinstating every symptom this resolution step exists to fix. A negative
    is cheap to recompute and must stay retryable; a positive cannot change under a running server,
    since models are deployed by `model_deploy` before the process starts.

    Never raises: profile resolution has to produce a name even with the store unreachable, and
    'default' is the answer that was always given when nothing else resolved.
    """
    hit = _SOLE_SERVED.get(org_id)
    if hit is not None:
        return hit
    served = _served_datasources(org_id)
    if served is None or len(served) != 1:
        return None
    _SOLE_SERVED[org_id] = served[0]
    return served[0]


def _served_datasources(org_id: str) -> "list[str] | None":
    """Every datasource this deployment serves, or None when the store cannot answer.

    None and `[]` are deliberately different. `[]` means "asked, and this org has none"; None means
    "could not ask" — an unreachable store, or a local install with no store at all. Only the second
    is a reason to stay silent about the choices, and a caller that conflates them tells a customer
    they have no datasources when the truth is that we could not look.

    Not memoized here. The one hot caller, `_sole_served_datasource`, keeps its own positive-only
    cache for the reason its docstring gives; the other caller runs on a path that has already
    failed to resolve a model, where one query is not the cost that matters.
    """
    try:
        from store import Store

        store = Store.from_env()
        if store is None:
            return None
        try:
            from model_store import list_datasources

            return [ds for ds in list_datasources(store, org_id=org_id) if ds]
        finally:
            store.close()
    except Exception:
        return None


def _choose_datasource_error(org_id: str, served: "list[str] | None" = None) -> "str | None":
    """The refusal for an omitted `datasource` that resolved to nothing — naming the real choices.

    Returns None when the store cannot answer, so the caller keeps whatever message it already had:
    a guess about the customer's datasources is exactly what this function exists to stop. A caller
    that already listed the datasources passes them as `served`, so one omitted call costs one query.
    """
    if served is None:
        served = _served_datasources(org_id)
    if served is None:
        return None
    if not served:
        return json.dumps(
            {
                "error": {
                    "kind": "not_found",
                    "remediation": "no datasources are deployed for this organization.",
                }
            },
            separators=REPLY_SEPARATORS,
        )
    return json.dumps(
        {
            "error": {
                "kind": "datasource_required",
                "datasources": served,
                "remediation": (
                    "name one of this organization's datasources in `datasource`: "
                    + ", ".join(served)
                ),
            }
        },
        separators=REPLY_SEPARATORS,
    )


def _datasources_to_choose_from(args: dict[str, Any]) -> "list[str] | None":
    """The organization's datasources when this call must name one and did not, else None (#327).

    A call that names no `datasource` used to fall through `resolve_profile`'s chain — an env var, an
    active profile — and run against whatever that picked. On an organization serving ONE datasource
    that is unambiguous and stays allowed. On one serving several it is a guess, and a wrong guess sent
    SQL written for one datasource to another: refused as out of scope, with advice to add a table the
    model already declared elsewhere. So with several served, an omission is refused and the choices
    are named.

    Falsy, not `is None`, for `resolve_profile`'s reason: `""` is an omission there too. None when the
    store cannot answer (a local install, or a blip) — refusing on a guess about the customer's
    datasources is what this exists to stop, so the old behaviour stands there."""
    if args.get("datasource"):
        return None
    org_id = _current_org_id()
    if _SOLE_SERVED.get(org_id) is not None:
        # Already known to serve exactly one — the common case answers from the cache `resolve_profile`
        # keeps, so an omitted call on a single-datasource organization adds no query.
        return None
    served = _served_datasources(org_id)
    if served is not None and len(served) == 1:
        # Cache the positive answer here too: with `AGAMI_PROFILE` or an active profile configured,
        # `resolve_profile` returns before `_sole_served_datasource` can, so nothing else fills it.
        _SOLE_SERVED[org_id] = served[0]
    if served is None or len(served) < 2:
        return None
    return served


# Same name tests already reach for on `resolved_org_id`, so a test that varies the store clears
# this the same way rather than having to know it is a plain dict.
_sole_served_datasource.cache_clear = _SOLE_SERVED.clear  # type: ignore[attr-defined]


def resolve_profile(explicit: str | None = None) -> str:
    """Resolution order: explicit arg → AGAMI_PROFILE → .config.active_profile (local only) → the
    sole served datasource → 'default'.

    The store step is what makes this true on a served deployment. `.config` lives under
    `<artifacts_dir>/local/` and a DB-only deploy reads NO files at runtime, so before it every
    served install with `AGAMI_PROFILE` unset fell through to the literal `'default'` — a profile
    that does not exist. Three things followed from that one string: `list_datasources` reported
    `active_datasource: "default"` beside the real datasource; `is_active` was structurally
    incapable of ever being true (it compares against this); and omitting `datasource`, which every
    tool description says "defaults to the active profile", refused with `model_unavailable`
    because no model resolves under that name. "Active profile" was a local-CLI concept leaking
    onto the served path with nothing behind it.
    """
    if explicit:
        return explicit
    env = os.environ.get("AGAMI_PROFILE")
    if env:
        return env
    from execute_sql import _hosted  # local import: keeps the module import graph acyclic

    # `.config` is written by the local CLI, so on a served deployment it is at best a leftover — a
    # dev box, or a mounted artifacts dir — naming a profile this org may not have. It used to rank
    # above the datasource the deployment actually serves (#253).
    if not _hosted():
        active = _load_config().get("active_profile")
        if isinstance(active, str) and active:
            return active
    served = _sole_served_datasource(_current_org_id())
    if served:
        return served
    return "default"


# The datasource THIS call resolved to, published for the activity row (#328). The row used to record
# the `datasource` argument, so a call that omitted it — and ran against the fallback — was logged with
# an empty datasource. Read back through `typed_outcome_overrides`, from the Context the transport owns,
# for the same reason the typed outcome is: a set inside the worker's copied context is invisible to
# the recorder otherwise. Cleared by `reset_typed_outcome`, so one tool's value never reaches the next.
_resolved_datasource: ContextVar[str | None] = ContextVar("agami_resolved_datasource", default=None)


# The names THIS call missed, and what the reply offered instead, published for the activity
# row. A handler that answers with one table unknown still succeeds, so without this the row
# said only `success=1`. Published by the handler that found the miss, which already holds it as
# data, rather than parsed back out of a reply that carries it as prose in mixed shapes. Read and
# cleared exactly as `_resolved_datasource` is above, for the same copied-context reason.
_call_misses: ContextVar[list[dict[str, Any]] | None] = ContextVar(
    "agami_call_misses", default=None
)


def _note_miss(
    kind: str,
    name: str,
    did_you_mean: list[str] | None = None,
    value: Any = None,
    *,
    hinted: bool = False,
) -> None:
    """Publish one name the model lacked, beside the reply and never in it.

    Stored raw; `_bounded_missed` bounds it at recording, which is where every other caller-sent
    value on the row is bounded. `value` is the offending value of a wrong-shape argument, kept only
    when it is a string: `name` is then the parameter's key.

    `did_you_mean` is None for a name that was never searched (one past `_SUGGESTED_MISSES`), and the
    entry then has no such key: `[]` means "searched, and nothing was close", which it was not.

    Appended in place rather than re-set as a new list, since one call can miss thousands of names.
    The two handlers that note misses clear the list on entry, so a transport that runs every call in
    one context (the stdio server) never grows it past one call's worth.
    """
    entry: dict[str, Any] = {"kind": kind, "name": name}
    if did_you_mean is not None:
        entry["did_you_mean"] = list(did_you_mean)
    if isinstance(value, str):
        entry["value"] = value
    # Whether the reply carried a wrong-kind hint for it (#567): without it, an entry whose
    # `did_you_mean` is empty reads as "the caller was given nothing" when it was told what the name is.
    if hinted:
        entry["hinted"] = True
    misses = _call_misses.get()
    if misses is None:
        misses = []
        _call_misses.set(misses)
    misses.append(entry)


def _resolve_call_datasource(args: dict[str, Any]) -> str:
    """`resolve_profile` for a tool handler about one datasource, publishing what it resolved."""
    profile = resolve_profile(args.get("datasource"))
    _resolved_datasource.set(profile)
    return profile


def resolve_artifacts_dir() -> Path:
    """Resolution order: AGAMI_ARTIFACTS_DIR → ~/.config/agami/path pointer → default
    ~/agami-artifacts. (The pointer, not .config, holds the location now — so there's no
    chicken-and-egg: .config itself lives under <artifacts_dir>/local/.)"""
    return agami_paths.artifacts_dir()


def _credentials_sections() -> dict[str, dict[str, str]]:
    """Parse <artifacts_dir>/local/credentials (INI) into {profile: {field: value}}. Empty on any error."""
    if not CREDENTIALS_PATH.exists():
        return {}
    import configparser

    cfg = configparser.ConfigParser(inline_comment_prefixes=("#", ";"))
    try:
        cfg.read(CREDENTIALS_PATH, encoding="utf-8-sig")
    except configparser.Error:
        return {}
    out: dict[str, dict[str, str]] = {}
    for section in cfg.sections():
        out[section] = {
            k: (v.strip() if isinstance(v, str) else v) for k, v in cfg[section].items()
        }
    return out


_DSN_SCHEME = re.compile(r"^[A-Za-z][A-Za-z0-9+.-]*://")


def _db_type_for(profile: str, creds: dict[str, dict[str, str]]) -> str:
    sect = creds.get(profile, {})
    t = sect.get("type", "")
    if not t and sect.get("url"):
        # Only a real scheme at the very start is a label. A `url` without one (or with `://`
        # further in, inside a password or a query string) would otherwise have "the part before
        # ://" echoed into the listing, credentials included (#453); it reports nothing instead.
        if not _DSN_SCHEME.match(sect["url"]):
            return ""
        # Map a DSN scheme → the datasource `type` label (display only; execution is execute_sql's
        # job). Covers the DBs agami advertises; an unknown scheme passes through verbatim.
        scheme = sect["url"].split("://", 1)[0].split("+", 1)[0].lower()
        t = {
            "postgresql": "postgres",
            "postgres": "postgres",
            "mysql": "mysql",
            "mariadb": "mysql",
            "redshift": "redshift",
            "snowflake": "snowflake",
            "bigquery": "bigquery",
            "bq": "bigquery",
            "sqlite": "sqlite",
            "mssql": "sqlserver",
            "sqlserver": "sqlserver",
            "oracle": "oracle",
            "databricks": "databricks",
            "trino": "trino",
            "presto": "trino",
            "duckdb": "duckdb",
        }.get(scheme, scheme)
    return t


# ---------------------------------------------------------------------------
# Read-only SQL guard (mirrors shared/sql-generation-rules.md → Safety Rules)
# ---------------------------------------------------------------------------


def check_read_only(sql: str) -> Refusal | None:
    """Return None if the SQL is a safe single read-only statement, else the gate's `Refusal`.

    Thin fail-fast wrapper over the shared `sql_guard` — the SAME gate the executor
    (`execute_sql.py`) enforces — so the stdio server, the HTTP/OAuth server, the
    agami-query skill, and cron all reject writes / DDL / dangerous functions
    identically. Blocking here also avoids spawning the executor subprocess for a
    query that would be rejected anyway.
    """
    import sql_guard

    return sql_guard.check_read_only(sql)


# ---------------------------------------------------------------------------
# Tool implementations
# ---------------------------------------------------------------------------


def _load_org(profile: str):
    """Lazily load the semantic model for a profile, producing a `Datasource`. Two backends
    behind one seam: when AGAMI_DB_URL is set the hosted server reads it from the DB; otherwise the
    local skill reads the YAML files (unchanged). Raises a clear error if the model deps (pydantic)
    aren't importable or there's no model for the profile."""
    from store import Store  # stdlib-light; psycopg2/sqlite imported lazily inside

    store = Store.from_env()
    if store is not None:
        from model_store import load_datasource as _load_db

        try:
            org = _load_db(store, profile, org_id=_current_org_id())
        finally:
            store.close()
        if org is None:
            raise FileNotFoundError(
                f"No semantic model in the database for datasource {profile!r}. Load it from YAML "
                f"with the deploy's model loader."
            )
        return org

    from semantic_model import loader as L  # may raise ImportError (pydantic)

    root = resolve_artifacts_dir() / profile
    if not (root / "datasource.yaml").exists():
        raise FileNotFoundError(
            f"No semantic model at {root}/datasource.yaml. Run the agami-connect skill to "
            f"introspect this database."
        )
    return L.load_datasource(root)


def _resolve_units(profile: str, sql: str) -> dict[str, str]:
    """Best-effort {result-column -> unit} by **tracing the SQL** (so `SUM(amount) AS
    total` inherits amount's currency, not just bare-name matches). Returns {} if the
    model deps (pydantic/sqlglot) aren't installed — execute_sql stays pure-stdlib;
    numbers still format exactly via units.py, just without a currency symbol."""
    try:
        org = get_cached_org(profile)
        from semantic_model import runtime as RT

        return RT.resolve_result_units(org, sql)
    except Exception:
        return {}


def _resolve_labels(profile: str, sql: str) -> set[str]:
    """Best-effort set of result columns that hold a year, a code or an id (shown as written, not
    grouped), read from the model like `_resolve_units`. Empty without the model deps."""
    try:
        org = get_cached_org(profile)
        from semantic_model import runtime as RT

        return RT.resolve_result_labels(org, sql)
    except Exception:
        return set()


# What ONE tool call may resolve more than once and must not resolve more than once: the model
# version pin. Keyed inside by profile, and scoped to a request rather than to the process, for two
# different reasons that both matter.
#
# **Cost.** `_model_version` is not free where it counts. Hosted, it opens a fresh unpooled psycopg2
# connection, queries and closes it — and a single `ok` call reached it five times (once inside each
# of the three `get_cached_org` calls, twice more directly), so one query cost up to five new Postgres
# connections for one unchanging string.
#
# **Correctness.** A version that changes mid-request would otherwise let one answer be described by
# two different model versions. Resolving once per request makes "the receipt pins the model this
# answer used" true by construction rather than by the two reads happening to race the same way.
#
# The assembled receipt was memoized here too, because the legacy flat dict and the Envelope's typed
# `Receipt` were assembled separately from the same statement. There is one receipt now and one
# consumer of it, so the memo has nothing left to absorb and the property it delivered — one
# assembly per request — is pinned by a test on both routes instead of by a cache that hides a
# second call site.
#
# A ContextVar rather than a module global because tool handlers run on parallel worker threads
# (`mcp_http` off-loads them), and it holds `None` outside a scope so a caller that never opens one
# (a direct handler call, a test) behaves exactly as it did before this cache existed.
_request_cache: ContextVar[dict[str, Any] | None] = ContextVar("agami_request_cache", default=None)


def begin_request_cache() -> Token[dict[str, Any] | None]:
    """Open the per-request resolve-once scope. Reset with the returned token in a `finally`, so one
    request's model version and assembled receipt can never describe the next one."""
    return _request_cache.set({})


def end_request_cache(token: Token[dict[str, Any] | None]) -> None:
    """Close the scope opened by `begin_request_cache`. Separate from the opener so the pairing is
    visible at the call site, the same shape as `set_call_source` / `reset_call_source`."""
    _request_cache.reset(token)


def _request_cached(key: Any, resolve: Callable[[], Any]) -> Any:
    """`resolve()`, once per request per key. Outside a scope it is a plain call-through."""
    cache = _request_cache.get()
    if cache is None:
        return resolve()
    if key not in cache:
        cache[key] = resolve()
    return cache[key]


def _model_version(profile: str) -> str | None:
    """The model-version pin the receipt records — the newest model version. Served from the DB
    when AGAMI_DB_URL is set (no file read), else the newest snapshot dir name (a content hash, what
    the local skill reads). None if absent/unavailable (execute_sql stays usable).

    Resolved at most ONCE per request per profile: on the hosted path this opens a database
    connection, and the callers within one query are several (`get_cached_org` in each model
    consumer, plus the receipt's own pin)."""
    return _request_cached(("model_version", profile), lambda: _resolve_model_version(profile))


def _resolve_model_version(profile: str) -> str | None:
    """`_model_version` without the per-request memo — the actual lookup, split out so the memo has
    something to wrap and so a caller that genuinely wants a fresh read has one to call."""
    from store import Store

    # Opening the store is inside the "unavailable" promise too: a misconfigured URL used to raise
    # from here, which was harmless while only the receipt asked. The stale-model check (#364) asks
    # before the audit gate, and that gate is what owns telling the caller the store is unusable.
    #
    # Logged, because an unreadable version also stands the stale-model check aside, and a store
    # that opens but cannot answer (a missing table, a lost grant) passes the audit gate.
    try:
        store = Store.from_env()
    except Exception as e:
        _LOG.warning("model_version unavailable for %r: %s", profile, type(e).__name__)
        return None
    if store is not None:
        from model_store import newest_model_version

        try:
            return newest_model_version(store, profile, org_id=_current_org_id())
        except Exception as e:
            _LOG.warning("model_version unavailable for %r: %s", profile, type(e).__name__)
            return None
        finally:
            store.close()
    try:
        from semantic_model import snapshot as SN

        return SN.newest_version(resolve_artifacts_dir() / profile)
    except Exception:
        return None


def _example_refusal(args: dict[str, Any], profile: str) -> Refusal | None:
    """Refuse a statement whose client has not looked at this datasource's examples (#376).

    Clients skip `get_prompt_examples`: the schema is indispensable for writing SQL and the examples
    feel optional, so the pointer in the schema response and the line in the instructions (#301) are
    advice a client weighs below its own judgement. Asking for an id the lookup returned is the one
    thing a client cannot supply without making the call. It is not asked to follow that example:
    `shown_only` is always accepted, so nothing pushes a statement toward a poor match. Whether
    `followed` is true is not checked — there is no reliable way to tell from the SQL.

    Served deployments with stored examples only, like `_stale_model_refusal`: locally nothing is
    enforced, and a datasource with no examples has nothing to look at. A store that cannot be read
    stands aside; the audit gate owns refusing on an unusable store."""
    from execute_sql import _hosted

    if not _hosted():
        return None
    claim = args.get("example")
    use = claim.get("use") if isinstance(claim, dict) else None
    # A string before the membership test: `use` is caller JSON, and a list or an object is
    # unhashable, so testing it against a frozenset would raise instead of refusing.
    use_ok = isinstance(use, str) and use in EXAMPLE_USES
    try:
        # The id is looked up only when `use` is valid, so a bad `use` costs no lookup and its
        # refusal cannot depend on whether the id exists.
        stored, known = _example_facts(profile, claim if use_ok else None)
    except Exception as e:
        _LOG.warning("examples unavailable for %r: %s", profile, type(e).__name__)
        return None
    if not stored:
        return None
    from guardrail import RULE_EXAMPLE_REQUIRED, refuse

    fetch = (
        f"Call get_prompt_examples for {profile!r} with the user's question as `query`, then pass "
        "`example` on execute_sql: `id` set to one id it returned (the closest match) and `use` set "
        "to 'followed' if the statement is based on that example, or 'shown_only' if none of them "
        "answers this question. Never bend the statement to fit an example."
    )
    if not isinstance(claim, dict) or not isinstance(claim.get("id"), str) or not claim["id"]:
        return refuse(
            RULE_EXAMPLE_REQUIRED,
            detail="this call named no example; this datasource has stored examples",
            remediation=fetch,
        )
    if not use_ok:
        return refuse(
            RULE_EXAMPLE_REQUIRED,
            detail="`example.use` must be 'followed' or 'shown_only'",
            remediation="Send `use` as exactly 'followed' or 'shown_only', then run it again.",
        )
    if not known:
        return refuse(
            RULE_EXAMPLE_REQUIRED,
            detail="the example this call named is not one of this datasource's examples",
            remediation="That example no longer exists, or never did. " + fetch,
        )
    return None


def _example_facts(profile: str, claim: Any) -> tuple[int, bool]:
    """How many examples `profile` stores, and whether `claim` names one of them — on one
    connection, since both are asked on every hosted statement. Only reached on a hosted deployment,
    so the store is configured; one that fails to open raises to the caller, which stands aside."""
    from store import Store

    store = Store.from_env()
    try:
        from model_store import count_examples, example_by_id

        org_id = _current_org_id()
        stored = count_examples(store, profile, org_id=org_id)
        ex_id = claim.get("id") if isinstance(claim, dict) else None
        known = bool(
            stored
            and isinstance(ex_id, str)
            and ex_id
            and example_by_id(store, org_id=org_id, datasource=profile, example_id=ex_id)
        )
        return stored, known
    finally:
        store.close()


def _stale_model_refusal(args: dict[str, Any], profile: str) -> Refusal | None:
    """Refuse a statement written against a model this datasource no longer serves (#364).

    A client holds `get_datasource_schema` and `get_prompt_examples` output as text in its context,
    and a conversation resumed after the model changed, or after an older version was put back,
    still writes SQL from that text. The only thing the server controls is whether it runs, so the
    call carries the `model_version` those responses returned and a mismatch is refused with the
    live version named. EQUALITY, never ordering: putting an older version back is the same event as
    deploying a new one. A call with no version is refused too, because every conversation from
    before this check is exactly the one that never received one.

    Served deployments only. Locally the version is the newest snapshot's name while the model is
    read from the files as they are now, so a match there would not mean the context is current.
    Nor when no version is recorded: there is then nothing to be stale against, and refusing would
    take the tool out of service on a deployment that has not been through a versioned deploy."""
    from execute_sql import _hosted

    if not _hosted():
        return None
    live = _model_version(profile)
    if live is None:
        return None
    sent = args.get("model_version")
    if sent == live:
        return None
    from guardrail import RULE_STALE_MODEL, refuse

    detail = (
        "this call carried no model_version, so it may have been written against an older model"
        if not sent
        else "this statement was written against a model version this datasource no longer serves"
    )
    return refuse(
        RULE_STALE_MODEL,
        detail=detail,
        remediation=f"The live model version for {profile!r} is {live}. Call get_datasource_schema "
        "and get_prompt_examples for it again, rewrite the statement from what they return, and "
        f"pass model_version={live!r} on execute_sql. Do not reuse schema, columns or examples from "
        "earlier in this conversation.",
    )


# The org id for the current request's tool calls (ACE-045). The HTTP server sets this per request from
# the OrgResolver-resolved org; unset (stdio / single-tenant) it falls back to AGAMI_ORG_ID / "local".
_current_org_ctx: ContextVar[str | None] = ContextVar("agami_current_org_id", default=None)

# What drove the current tool call, recorded on every activity-log row. The MCP transport is the only
# caller in this package, so the default is the value this log has always carried; an embedder that
# dispatches tool handlers itself sets this for the duration of a call so its rows are distinguishable
# from transport traffic. Unset, every row reads exactly as it did before this seam existed.
#
# It lives in this module rather than `contracts` because the base install is stdlib-lean
# (`dependencies = []`) and `contracts` needs pydantic — which is why every import of it here is
# function-level. The read path imports this constant the same lazy way.
DEFAULT_CALL_SOURCE = "mcp_server"
_source_ctx: ContextVar[str] = ContextVar("agami_call_source", default=DEFAULT_CALL_SOURCE)


def current_call_source() -> str:
    """What drove this tool call — `DEFAULT_CALL_SOURCE` unless an embedder scoped it to something else."""
    return _source_ctx.get()


def set_call_source(source: str) -> Token[str]:
    """Scope the recorded source for the calls made under it. Reset with the returned token in a
    `finally`, so a caller that dispatches handlers directly cannot leak its label into later work."""
    return _source_ctx.set(source)


def reset_call_source(token: Token[str]) -> None:
    """Undo `set_call_source`. Separate from the setter so the pairing is visible at the call site."""
    _source_ctx.reset(token)


@functools.lru_cache(maxsize=None)
def resolved_org_id() -> str:
    """The single-tenant deployment org id, resolved once per process (F14 / ACE-056; relocated by
    F15 / ACE-067). Precedence: ``AGAMI_ORG_ID`` env override -> the id in the deployment-level record
    (``organization.yaml``, via ``org_record.load_org_record``) -> the LEGACY per-profile id found by
    scanning the artifacts dir (``loader.deployment_org_id`` — a pre-record deployment) -> ``"local"``.
    The SAME function backs both the deploy-time stamp (``model_deploy._default_org``) and the serve-time
    resolver, so a deployment writes and reads its rows under one identical id.

    F15 relocates the id's home from each profile's ``datasource.yaml`` up into the one root record, so the
    org owns its own identity; the per-profile scan is kept only as the legacy fallback for a deployment
    that has a per-profile id but no record yet (the id is lifted into a record on the next onboard).
    The artifacts-dir scope (not one 'active' profile) is preserved: a deploy with ``AGAMI_PROFILE``
    unset and the model under a named profile still resolves the deployment id.

    Memoized: at most one resolve per process (this sits on the per-request path via ``_current_org_id``).
    Tests that vary env/profile must call ``.cache_clear()``."""
    env = os.environ.get("AGAMI_ORG_ID", "").strip()
    if env:
        return env
    try:
        from semantic_model import loader as L  # lazy: keeps tools import light + avoids a cycle
        from semantic_model import org_record as OR

        art = resolve_artifacts_dir()
        record = OR.load_org_record(art)  # F15: the record is the home of the id
        # Legacy fallback: a pre-record deployment still keeps its id in each profile's datasource.yaml.
        oid = record.org_id if record is not None else L.deployment_org_id(art)
    except Exception:
        oid = None  # missing/legacy record or absent model deps -> single-tenant default
    return oid or "local"


def _current_org_id() -> str:
    """The org id to scope this process's model cache by: the request's resolved org when the HTTP server
    set it (per-request under a multi-tenant resolver), else the process-wide minted/`local` id."""
    return _current_org_ctx.get() or resolved_org_id()


# Public alias: a consumer's tool handler needs to know the org its call resolved to (to scope its own
# store), and the request never reaches the handler — only this contextvar does.
current_org_id = _current_org_id

# The organization THIS TOOL CALL named and the resolver placed it in, under a multi-tenant resolver
# (`ports.CallOrgResolver`). The transport sets it, together with `_current_org_ctx`, inside the context
# the one handler runs in — never on the request — so two calls in flight on one connection each see
# their own. None outside such a call: on a single-tenant deployment, on an `org_free` tool, and on
# every path that is not an MCP tool call.
_call_org_ctx: ContextVar[Org | None] = ContextVar("agami_call_org", default=None)


def current_call_org() -> Org | None:
    """The `ports.Org` this tool call named and was placed in, or None when the call named none.

    Distinct from `current_org_id`, which always answers: that one falls back to the request's org and
    then the deployment's. A consumer that must not guess — a check that would otherwise read a
    remembered selection — asks this instead, and treats None as "not inside a per-call org"."""
    return _call_org_ctx.get()


def _credential_org_id() -> str:
    """The org that selects WAREHOUSE CREDENTIALS — deliberately NOT always the row-scoping org.

    `execute_sql` is fail-closed: a NAMED tenant never falls back to the shared, org-less
    `DATASOURCE_URL[__<PROFILE>]` vars, so one tenant can't silently borrow another's warehouse. That
    rule keys on the single-tenant sentinel `"local"`. F14 makes a single-tenant deployment's org a
    minted uuid — it is still ONE deployment using ITS OWN credentials — so the deployment's own id must
    keep behaving like the sentinel here, or every existing `DATASOURCE_URL`-based deploy would lose its
    credentials the moment an id is minted.

    So: the deployment's own resolved id (no `AGAMI_ORG_ID` naming a tenant) maps to `"local"`; anything
    else — an explicitly-named `AGAMI_ORG_ID`, or a tenant a multi-tenant resolver picked per request —
    is passed through unchanged and stays fail-closed."""
    org = _current_org_id()
    if not os.environ.get("AGAMI_ORG_ID", "").strip() and org == resolved_org_id():
        return "local"
    return org


# Per-process semantic-model cache (ACE-045). The long-lived server loads the whole model 2-3x per query
# (_resolve_units + _resolve_receipt) and re-loads it every query; caching serves it warm across queries and
# users. Keyed (org_id, datasource, model_version): org-scoped so a multi-tenant server never serves one org's
# model to another, and invalidated when the model version bumps. The execute_sql subprocess is a fresh process
# per query and does NOT share this (its win is the Slice-1 GuardContext, not a cross-query cache).
_ORG_CACHE: dict[tuple[str, str, "str | None"], Any] = {}
# Tool handlers now run in parallel worker threads (mcp_http off-loads them), so this process-global
# cache is genuinely concurrent. The lock keeps a miss provably race-free: the fast path (a hit) stays
# lock-free, and only concurrent misses serialize — one loads, the rest double-check and reuse it,
# which also avoids the eviction loop mutating the dict while another thread iterates it.
_ORG_CACHE_LOCK = threading.Lock()


def get_cached_org(profile: str):
    """Load the semantic model for `profile`, cached per process and keyed (org, datasource, version).
    Reuses one Datasource across the loads within a query AND across queries, until the model version
    changes; a cache miss falls back to a fresh `_load_org`."""
    version = _model_version(profile)  # cheap: one DB row / dir listing, not a full model load
    org_id = _current_org_id()
    if version is None:
        # No version to detect a model change by (e.g. file mode with no snapshot) — so nothing may
        # be cached ACROSS requests, or we could serve a stale model. The DB-backed server always has
        # a version and never takes this branch.
        #
        # WITHIN one request it is cached anyway, and that is not the same tradeoff: the consumers
        # of the model in a single query (the unit resolver and the receipt assembler) are describing
        # ONE answer, so serving them separately-loaded models buys no freshness and costs repeated
        # full loads of the same YAML. Before this, an unversioned local install paid one per
        # consumer on every query.
        return _request_cached(("org", org_id, profile), lambda: _load_org(profile))
    key = (org_id, profile, version)
    cached = _ORG_CACHE.get(key)  # fast path: a hit is a single atomic dict.get, no lock
    if cached is not None:
        return cached
    with _ORG_CACHE_LOCK:
        cached = _ORG_CACHE.get(key)  # double-check: another thread may have loaded it meanwhile
        if cached is not None:
            return cached
        org = _load_org(profile)
        # Drop any stale (org, datasource) entry at a previous version so the cache stays bounded.
        for stale in [k for k in _ORG_CACHE if k[0] == org_id and k[1] == profile and k != key]:
            del _ORG_CACHE[stale]
        _ORG_CACHE[key] = org
        return org


def _count_local_examples(examples_dir: Path) -> int:
    """How many curated examples a local install holds, across every area. Datasource-wide, like the
    served count, for the reason `_EXAMPLES_REMINDER` gives.

    Read through the loader's own `list_prompt_examples`, so a file is counted in whichever shape
    the loader accepts (a bare list, or `{examples: [...]}`) rather than a second copy of that rule.
    Rejected examples do not count, matching the served count and what the local
    `get_prompt_examples` now returns. A file that cannot be read counts nothing: a pointer is not
    worth failing the schema call over."""
    if not examples_dir.is_dir():
        return 0
    from semantic_model import loader as L

    total = 0
    for area_dir in examples_dir.iterdir():
        if not area_dir.is_dir():
            continue
        try:
            total += len(L.list_prompt_examples(examples_dir.parent, area_dir.name))
        except Exception:
            continue
    return total


def _context_sources(profile: str, org_id: str) -> "tuple[str, str | None, Any, str, int]":
    """Every piece of domain-context text the served schema needs, read in ONE place: the per-datasource
    datasource.md, USER_MEMORY.md, the deployment ``OrgRecord``, and the company narrative. Under the DB
    backend all of it is read on a SINGLE connection — this is a hot tool path, so open ``Store`` once, not
    per-source; with no DB configured it falls back to file reads (a DB deploy reads no files at runtime).
    Returns ``(datasource_md, user_md, record | None, company_md, example_count)``; missing pieces come back empty/``None``/0 so the
    two-level composition degrades cleanly."""
    from store import Store

    store = Store.from_env()
    if store is not None:
        from model_store import count_examples, load_memory, load_organization_record

        try:
            mem = load_memory(
                store, profile, org_id=org_id
            )  # per-datasource datasource.md + USER_MEMORY.md
            record = load_organization_record(store, org_id)  # the deployment company record
            company = load_memory(
                store, "", org_id=org_id
            )  # company narrative rides the datasource='' row
            examples = count_examples(store, profile, org_id=org_id)  # every area, never ranked
        finally:
            store.close()
        return (
            mem.get("datasource") or "",
            mem.get("user"),
            record,
            (company.get("datasource") or ""),
            examples,
        )

    from semantic_model import org_record as OR

    art = resolve_artifacts_dir()
    return (
        _read_text(art / profile / "datasource.md") or "",
        _read_text(art / "USER_MEMORY.md"),
        OR.load_org_record(art),
        _read_text(OR.narrative_path(art)) or "",
        _count_local_examples(art / profile / "prompt_examples"),
    )


# The argument-validation outcome: there is no statement, so there is nothing a receipt could be
# about. Distinct from every reason in `guardrail`, each of which is a statement whose receipt could
# not be built. It lives here because the tool edge is the only layer that can reach it — the
# chokepoint is never called without a statement.
RECEIPT_NO_STATEMENT = (
    "No statement was supplied, so there was nothing to establish anything about."
)


def _resolve_receipt(profile: str, sql: str, *, bounded: bool = False) -> Receipt:
    """The `Envelope.receipt` for a statement this process did NOT run through the chokepoint.

    The fork path needs this. `tools` runs `python -m execute_sql` as a subprocess and rebuilds the
    Envelope from the child's exit code and stderr, so the receipt the child assembled is destroyed
    at the process boundary — on exactly the refused and failed outcomes. Building it here is what
    keeps the two paths saying the same thing about the same statement, without changing the wire
    format between parent and child (ACE-035 declined to scope that).

    `bounded` picks the echo-bounded assembler, and EVERY non-ok outcome asks for it — the same rule
    the chokepoint's `_receipt_for` states and for the same reason: a `failed` body is reachable for a
    name the model declares and the warehouse does not have, so it is a disclosure channel of its own
    rather than a subset of `ok`'s.

    A build that raises returns an `undetermined` receipt, never `None`. A receipt that could not be
    built is a fact the caller can act on ("the model deps are not installed here"); `None` was an
    absence the caller could only read as silence. The two failure reasons are kept apart here
    exactly as the chokepoint keeps them apart, and they are the chokepoint's own constants: a caller
    on the default fork path would otherwise never see the actionable one, which is this spec's own
    defect one layer down.

    CLOSED GAP, and this is where it lived. `sql` here is the statement the CALLER sent, which is the
    only one this side of the fork has: `_model_safety` runs in the child, so anything it rewrote
    rebound the child's local before it executed and this described a statement that did not run.

    It closed by subtraction rather than by plumbing the rewritten statement back across the wire.
    The default-filter injection went first, then the fan/chasm auto-rewrite, and nothing rewrites a
    statement now — the string below is the one the child executes, byte for byte, and
    tests/test_ace093_byte_identity.py asserts that at the driver hand-off. The parity this depended
    on is measured in tests/test_ace088_executed_statement.py, which carried it as a `strict=True`
    xfail until the last rewrite went.

    Keep the invariant in mind before adding one back: a rewrite anywhere below the fork makes this
    receipt describe the wrong statement again, and the fork path has no channel to learn about it.
    """
    from execute_sql import _model_pass_disabled  # sibling module; no import cycle

    if _model_pass_disabled():
        # ACE-101, first statement here too, and this side is the more dangerous of the two. The
        # in-process twin reaches a `_guard_model is None` branch and reports a FALSE cause; this one
        # does not read `_guard_model` at all. It resolves the model itself, one line down, and when
        # that model is deployed to the STORE (the normal hosted shape, since `_load_org` reads the DB
        # and raises rather than falling back to disk once `AGAMI_DB_URL` is set), the resolve succeeds
        # with the pass off. Left alone it would then assemble a full, CLEAN receipt describing checks
        # that never ran, which is exactly what the fifth reason exists to prevent, and it would make
        # the fork path and the in-process path describe one call two different ways (REQ-002).
        #
        # On a hosted deployment whose model is only on disk the resolve raises instead and the arm
        # below answers `RECEIPT_NO_MODEL`, still a false cause, just a quieter one.
        return undetermined_receipt(RECEIPT_GOVERNANCE_DISABLED)
    try:
        org = get_cached_org(profile)
    except Exception:
        # No model for this datasource, or no model deps at all. Both are ordinary states for a bare
        # local install rather than faults, so they are not server-log events — the fact travels to
        # the caller on the receipt itself, which is the whole point of returning one. Logged without
        # `exc_info`: a traceback here would carry the resolved artifacts path into the server log
        # for an outcome that is not an error at all.
        _LOG.debug("no model for datasource %r; receipt undetermined", profile)
        return undetermined_receipt(RECEIPT_NO_MODEL)
    try:
        from semantic_model import runtime as RT

        assemble = RT.assemble_refusal_receipt if bounded else RT.assemble_receipt
        return receipt_from_assembled(assemble(org, sql, model_version=_model_version(profile)))
    except Exception:
        # A model that loaded and an assembler that then broke IS a fault, and the operator is the
        # only one who can act on it. Same split, and the same two log levels, as `_receipt_for`.
        _LOG.error("could not assemble the receipt for datasource %r", profile, exc_info=True)
        return undetermined_receipt(RECEIPT_BUILD_FAILED)


def _refusal_receipt(profile: str, sql: str, refusal: Refusal) -> Receipt:
    """The receipt a REFUSED Envelope carries on this side of the fork, chosen by which rule fired.

    The twin of `execute_sql._refusal_receipt`, consulting the same `PRE_MODEL_RULES` set, so one
    refusal reads one way whichever process decided it. It is also what keeps a refusal the cheap
    path: a `read_only` or `recon` verdict is reached without a model, so building its receipt must
    not load one — which on the hosted server is a fresh unpooled connection per refusal, on the one
    outcome an attacker triggers at will.
    """
    if refusal.rule in PRE_MODEL_RULES:
        return undetermined_receipt(RECEIPT_BEFORE_MODEL)
    return _resolve_receipt(profile, sql, bounded=True)


def tool_list_datasources(_args: dict[str, Any]) -> str:
    """Analog of Ask Agami `list_organizations`: enumerate the datasources this deployment serves.

    Two backends behind one seam, exactly like `_load_org` / `_load_memory`: a served deployment
    (AGAMI_DB_URL set) reads the models from the store — the credentials file never ships to the
    container — while the local skill reads the on-disk profiles. Before this seam existed, the
    tool only ever read the credentials file, so it reported "no datasources" on every self-hosted
    server even with a model deployed and querying fine (get_datasource_schema / execute_sql work
    because they already went through the store)."""
    active = resolve_profile()
    from store import Store  # stdlib-light; the DB driver is imported lazily inside

    store = Store.from_env()
    if store is not None:
        try:
            from model_store import (
                list_datasources,
                model_descriptions,
                model_engines,
                model_table_counts,
            )

            org_id = _current_org_id()
            # Two grouped queries, not per-datasource. `description` is what makes this tool able to
            # answer the question it exists for — "which datasource does this question touch?" —
            # which datasource/database_type/table_count cannot. Without it an agent had to call
            # get_datasource_schema on each candidate purely to choose, and that is the ~60 KB call.
            counts = model_table_counts(store, org_id=org_id)
            descriptions = model_descriptions(store, org_id=org_id)
            # The engine the model declares, and what that engine rejects. Both ride HERE rather
            # than on every `get_datasource_schema` response, where the rules were identical on
            # all four tiers and re-sent on each call of a multi-call question (#405). This is the
            # call that answers "which datasource, on what engine", so the dialect belongs with it.
            engines = model_engines(store, org_id=org_id)
            out = [
                {
                    "datasource": ds,
                    "database_type": _declared_db_type(engines.get(ds)),
                    "table_count": counts.get(ds, 0),
                    **_dialect_fields(engines.get(ds)),
                    # No `model_present` here. It was the literal `True`: this list is built FROM
                    # `datasource_model` rows, so the field could never be false, and reporting a
                    # constant as though a check ran implies a verification that did not happen.
                    # Locally (below) it IS a real check, which is why it survives on that path.
                    "is_active": ds == active,
                    **({"description": descriptions[ds]} if ds in descriptions else {}),
                }
                for ds in list_datasources(store, org_id=org_id)
                if ds  # defensive: only real, named datasources (never an empty name)
            ]
        finally:
            store.close()
        if out:
            # Only a datasource this org serves can be active. `resolve_profile` still falls back to
            # the literal 'default' when several are served and none is named, and reporting that
            # would read as a real account (#253); the data tools refuse that omission already.
            listed = any(d["datasource"] == active for d in out)
            # `count` so a client states how many datasources there are from the server rather than
            # by counting the list by eye (launch review D-E: "17 datasources" beside 16 listed).
            return json.dumps(
                {"datasources": out, "count": len(out), "active_datasource": active if listed else None},
                separators=REPLY_SEPARATORS,
            )
        return json.dumps(
            {
                "datasources": [],
                "count": 0,
                "note": "No models deployed to this server yet. Load one with the deploy's model "
                "loader (model_deploy scans <artifacts_dir>/*/datasource.yaml).",
            },
            separators=REPLY_SEPARATORS,
        )

    # Local skill path: enumerate the credentials-file profiles + their on-disk models.
    creds = _credentials_sections()
    artifacts = resolve_artifacts_dir()
    out = []
    for profile in sorted(creds.keys()):
        pdir = artifacts / profile
        engine = _local_engine(pdir)
        table_count = 0
        if pdir.is_dir():
            table_count = (
                sum(1 for _ in (pdir / "subject_areas").glob("*/tables/*.yaml"))
                if (pdir / "subject_areas").is_dir()
                else 0
            )
        out.append(
            {
                "datasource": profile,
                # The credentials only speak when no model declares a single engine: a profile not
                # introspected yet, or a model whose connections name none or several.
                "database_type": _declared_db_type(engine) or _db_type_for(profile, creds),
                "table_count": table_count,
                **_dialect_fields(engine),
                "model_present": (pdir / "datasource.yaml").exists(),
                "is_active": profile == active,
            }
        )
    if not out:
        return json.dumps(
            {
                "datasources": [],
                "count": 0,
                "note": "No profiles found in your credentials file. Run the agami-connect skill first.",
            },
            separators=REPLY_SEPARATORS,
        )
    return json.dumps(
        {"datasources": out, "count": len(out), "active_datasource": active}, separators=REPLY_SEPARATORS
    )


def _dialect_fields(engine: "str | None") -> dict[str, Any]:
    """`engine` + `dialect_rules` for a listing entry, or `{}` when the model declares no engine.

    The rules used to ride every `get_datasource_schema` response — identical on all four tiers,
    and re-sent on each call of a multi-call question (#405). They describe the ENGINE, which does
    not vary with the scope being asked about, so they belong on the call that answers "which
    datasource, on what engine" and is made once.

    `engine` is the model's own `storage_type`, and `database_type` is the same engine as a lowercase
    label (#420). Both are kept because clients read both; they no longer disagree, since neither is
    taken from the connection's DSN.
    """
    if not engine:
        return {}
    from sql_dialect_rules import dialect_rules_for

    rules = dialect_rules_for(engine)
    return {"engine": engine, **({"dialect_rules": rules} if rules else {})}


def _local_engine(profile_dir: Path) -> "str | None":
    """The engine a local profile's model declares, read without building the whole model.

    `list_datasources` is the cheap call — it reports a table count by globbing, not by loading —
    so this reads the one key it needs rather than paying a full parse for a listing entry. Same
    one-declared-engine-or-nothing rule as the served path (`model_store.model_engines`).

    It reads all three connection forms `loader.load_datasource` accepts, and resolves them in the
    loader's order — `ref` first, then inline `storage_type`, then a bare name standing for
    `datasources/<name>/storage.yaml`. The order is only observable on a connection carrying both
    keys, but a listing that disagreed with the model the next call loads would be worse than
    useless, so it follows rather than approximates. The generator writes the pointer form, so
    reading the inline key alone finds nothing on a real model.

    Every read is best-effort: this is a listing, and a model too malformed to parse should cost
    its own entry's `engine`, not the whole call. Three ways that can happen, all handled the same
    way — unreadable bytes, YAML that does not parse (`yaml.YAMLError` is NOT a `ValueError`), and
    YAML that parses to a scalar or a list, which has no `.get`.

    PyYAML itself is optional: the base install declares no dependencies and YAML arrives with the
    `[model]` extra, so a bare install reaching this must lose the engine field rather than the
    tool. `list_datasources` is the one tool that has to answer on a stdlib-only install — it is
    how an operator finds out what this deployment has.
    """
    try:
        import yaml
    except ImportError:  # no `[model]` extra: list the datasources, just without their engine
        return None

    def _read(path: Path) -> dict:
        try:
            doc = yaml.safe_load(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, ValueError, yaml.YAMLError):
            return {}
        return doc if isinstance(doc, dict) else {}

    def _declared(c: Any) -> "str | None":
        if not isinstance(c, dict):  # a bare name: `storage_connections: [warehouse]`
            return _read(profile_dir / "datasources" / str(c) / "storage.yaml").get("storage_type")
        if c.get("ref"):
            return _read(profile_dir / c["ref"]).get("storage_type")
        if c.get("storage_type"):
            return c["storage_type"]
        return _read(
            profile_dir / "datasources" / str(c.get("name")) / "storage.yaml"
        ).get("storage_type")

    doc = _read(profile_dir / "datasource.yaml")
    engines = {_declared(c) for c in (doc.get("storage_connections") or [])}
    # A connection that declares nothing is not a second opinion about the engine (see
    # `model_engines`): dropping it keeps an engine we do know instead of manufacturing ambiguity.
    engines.discard(None)
    return engines.pop() if len(engines) == 1 else None


# The `database_type` label for each engine a model can declare, in the vocabulary `_db_type_for`
# already reports, so one listing reads the same whichever path produced it. Written out rather than
# lowercased (`PostgreSQL` is `postgres`), and not `sql_dialect._SQLGLOT_DIALECT`, whose names are
# sqlglot's: it calls SQL Server `tsql`, and this label is `sqlserver`.
_ENGINE_DB_TYPE: dict[str, str] = {
    "PostgreSQL": "postgres",
    "MySQL": "mysql",
    "Snowflake": "snowflake",
    "BigQuery": "bigquery",
    "Redshift": "redshift",
    "SQLite": "sqlite",
    "DuckDB": "duckdb",
    "SQLServer": "sqlserver",
    "Databricks": "databricks",
    "Trino": "trino",
    "Oracle": "oracle",
}


def _declared_db_type(engine: "str | None") -> str:
    """`database_type` from the engine the MODEL declares, or "" when it declares no single one.

    It used to come from the connection's DSN scheme (#420), and that was wrong three ways: a
    Redshift warehouse is usually reached over a `postgresql://` DSN, so it read as `postgres`; the
    lookup ignored the tenant, so a per-tenant DSN was never found and the field came back empty;
    and a per-user warehouse login has no DSN to read at all. The model declares its engine on every
    connection, and `engine_mismatch` already refuses a query whose credentials point elsewhere, so
    the declaration is the one source this field needs."""
    return _ENGINE_DB_TYPE.get(engine or "", "")


def _read_text(path: Path) -> str | None:
    # UTF-8 named rather than left to the platform: Windows defaults to its locale codepage, which
    # silently mis-reads anything past ASCII. A file that still cannot be decoded is treated like a
    # missing one, so the caller skips it instead of the error taking down everything read with it.
    try:
        return path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return None


def _distill_for_llm(text: str | None) -> str:
    """Strip the human-only scaffolding from a context doc (datasource.md / USER_MEMORY.md)
    before it goes into the model's prompt. These files serve two readers: a human editing
    them (who wants the `<!-- edit freely … -->` prompts) and the LLM reading them as query
    context (for whom those prompts are noise — or worse, a "this was auto-generated" aside it
    might distrust). The skill strips comments on its read path; the MCP must match, or Claude
    Desktop sees the raw scaffolding on every query. Drops HTML comments + collapses the blank
    lines they leave behind."""
    if not text:
        return ""
    out = re.sub(r"<!--.*?-->", "", text, flags=re.DOTALL)
    out = re.sub(r"\n{3,}", "\n\n", out)
    return out.strip()


# --- get_datasource_schema adaptive sizing ---------------------------------
# A full semantic model can be enormous and overwhelm the client's context. `mode="auto"` picks
# an initial verbosity by **subject-area count** (agami-core's primary unit); the char budget is
# the hard backstop that downgrades one rung at a time (full→summary→index) even for an explicit
# `mode="full"`, so a single tool result can't blow the context window.
_AUTO_FULL_MAX_AREAS = 12  # <= this -> full
_AUTO_SUMMARY_MAX_AREAS = 50  # <= this -> summary; above -> index
# Measured on the whole reply as sent, domain context included: a client that replaces a tool result
# over ~50K characters with a short preview loses everything in it, so the reply has to be what fits,
# not the part of it that was convenient to measure (#747).
_SCHEMA_CHAR_BUDGET = 45_000
_SCHEMA_MODE_DOWNGRADE = {"full": "summary", "summary": "index", "index": None}
_LARGE_TABLE_ROWS = 1_000_000  # tables at/above this surface in `large_tables` in every mode

# Metric ranking (lexical, no embeddings): exact/substring hits ("strong") are always kept; the
# weak token-overlap tail needs >= this coverage and is capped at top-K. This only decides which
# metrics get FULL detail inline — `get_datasource_schema` ALWAYS returns `metric_index` (every
# described metric's name + one-liner, and a count of the undescribed rest, #406), so a metric that
# matches nothing is not silently hidden: the client sees it exists and can pull it by name via
# `metric_names`, or open its table. The stopwords carry no metric-identity signal,
# so they're dropped from the weak token-overlap path only (exact/substring still match them).
_METRIC_MATCH_TOP_K = 10
_METRIC_MATCH_MIN_COVERAGE = 0.6
_METRIC_MATCH_STOPWORDS = frozenset(
    {
        "per",
        "to",
        "by",
        "of",
        "the",
        "a",
        "an",
        "and",
        "in",
        "for",
        "on",
        "vs",
        "average",
        "avg",
        "mean",
        "rate",
        "ratio",
        "total",
        "number",
        "num",
        "count",
        "percentage",
        "percent",
        "pct",
    }
)
# Unicode letters and digits, as `semantic_model.models._label_words` reads them: a description in
# another script counts as one (#406), so it must also be searchable in that script.
_METRIC_WORD_RE = re.compile(r"[^\W_]+")


def _auto_mode_for(area_count: int) -> str:
    """Pick the initial verbosity for mode='auto' by subject-area count."""
    if area_count <= _AUTO_FULL_MAX_AREAS:
        return "full"
    if area_count <= _AUTO_SUMMARY_MAX_AREAS:
        return "summary"
    return "index"


def _norm_phrase(s: str | None) -> str:
    """Lowercase + word-tokenize + single-space join (case/underscore/punct collapse away)."""
    return " ".join(_METRIC_WORD_RE.findall((s or "").lower()))


def _content_tokens(s: str | None) -> set[str]:
    """Non-stopword tokens with naive plural folding — the token-overlap path only."""
    out: set[str] = set()
    for t in _METRIC_WORD_RE.findall((s or "").lower()):
        if t in _METRIC_MATCH_STOPWORDS:
            continue
        out.add(t[:-1] if len(t) > 3 and t.endswith("s") else t)
    return out


def _all_metrics(org) -> dict[str, tuple[Any, str | None]]:
    """Map a unique key -> (metric, area) for every metric: `models.metric_selectors`, the one
    naming rule an example's metric tags are also resolved by."""
    from semantic_model.models import metric_selectors

    return metric_selectors(org)


def _match_metrics(query: str | None, metrics: dict[str, tuple[Any, str | None]]) -> list[str]:
    """Lexically rank metrics against `query` -> matched names. Strong (exact/substring) hits are
    never dropped by the cap; the cap bounds only the weak token-overlap tail. [] if no match."""
    q_norm = _norm_phrase(query)
    if not q_norm:
        return []
    q_tokens = _content_tokens(query)
    scored: list[tuple[float, bool, str]] = []
    for name, (m, _area) in metrics.items():
        # Match on the metric's real name (not the possibly area-disambiguated dict key).
        cand_phrases = [m.name.replace("_", " "), m.description or ""] + list(m.other_names or [])
        cand_norms = [c for c in (_norm_phrase(p) for p in cand_phrases) if c]
        score, strong = 0.0, False
        for cn in cand_norms:
            if cn == q_norm:
                score, strong = max(score, 100.0), True
            elif cn in q_norm or q_norm in cn:
                score, strong = max(score, 60.0), True
        if q_tokens:
            cand_tokens: set[str] = set()
            for cn in cand_norms:
                cand_tokens |= _content_tokens(cn)
            # A metric with no description is matched on its `calculation` too, or only its name
            # could find it — and it is no longer in `metric_index` to be found by eye (#406). The
            # weak, capped path only: `calculation` runs to sentences, so a substring hit there
            # would make a one-word query a strong, uncapped match for most of the catalogue.
            if not m.described:
                cand_tokens |= _content_tokens(m.calculation)
            if cand_tokens:
                coverage = len(q_tokens & cand_tokens) / len(q_tokens)
                if coverage >= _METRIC_MATCH_MIN_COVERAGE:
                    score = max(score, 20.0 * coverage)
        if score > 0:
            scored.append((score, strong, name))
    if not scored:
        return []
    scored.sort(key=lambda t: (-t[0], t[2]))
    strong_hits = [n for _, st, n in scored if st]
    result = list(dict.fromkeys(strong_hits + [n for _, _, n in scored]))
    return result[: max(_METRIC_MATCH_TOP_K, len(strong_hits))]


def _metric_index_fields(metrics: dict[str, tuple[Any, str | None]]) -> dict[str, Any]:
    """`metric_index` for the metrics in scope that are described, and a count of the rest.

    An undescribed metric used to be listed with its own name as its description, which costs its
    characters on every call and tells the agent nothing the key did not; on a wide model that was
    most of the index (#406). It is counted instead of listed, so the agent still knows it exists:
    its table's reply returns it in full, and `query` matches its `calculation`."""
    index = {n: m.description for n, (m, _a) in metrics.items() if m.described}
    out: dict[str, Any] = {"metric_index": index}
    if len(index) < len(metrics):
        out["metrics_without_description"] = len(metrics) - len(index)
    return out


def _engine_of(org) -> "str | None":
    """The one engine this datasource's SQL runs on, as `Metric.bindings` spells it (`PostgreSQL`,
    `Snowflake`, …). None when no connection declares one, or two declare different ones — the same
    rule `semantic_model.runtime._storage_type_of` applies, restated here rather than imported so
    the schema payload does not pull in the runtime."""
    engines = {sc.storage_type for sc in (getattr(org, "storage_connections", None) or [])}
    return engines.pop() if len(engines) == 1 else None


def _metric_full(
    m, area: str | None, engine: "str | None" = None, key: str | None = None
) -> dict[str, Any]:
    """One metric in full, INCLUDING the binding for this deployment's engine.

    The server instructions and this tool's own description both tell the agent to reuse a metric's
    declared SQL VERBATIM — and no such key was among those this returned, on the very call those
    instructions describe. So the agent was told, in capitals, to reuse a field it never received,
    leaving it to hand-roll SQL from the prose `calculation` instead. That also costs the receipt a
    true match: hand-rolled SQL does not reduce to the declared binding, so the output column reads
    `unmatched` rather than naming the metric it computes.

    The key is `binding`, SINGULAR, and the instruction text has to say the same word. It first
    shipped saying `bindings` — the MODEL's field name, and the natural thing to write — which
    names nothing in this payload and is the identical defect one letter over. The two are pinned
    to each other in `test_hosted_instruction_truth`, derived from this function rather than
    spelled out, so renaming the key here fails the test rather than silently re-opening the gap.

    ONE binding, the one for this engine — not the whole per-dialect dict. The agent is writing for
    a single warehouse, and on an unscoped `full` call `selected` is every metric the model
    declares, so shipping every dialect would multiply the largest block in the payload to no end.
    A metric declaring nothing for this engine simply has no `binding` key, which is a fact about
    the model's coverage and reads as one.

    `selector` is the key `metric_names` takes, sent only when it differs from `name` — when two
    areas share a metric name and `_all_metrics` disambiguated it. An undescribed metric is not in
    `metric_index` (#406), so this entry is the only place its selector can be read from, and its
    bare `name` would select the other metric.
    """
    out = {
        "name": m.name,
        "area": area,
        "description": m.description,
        "calculation": m.calculation,
        "other_names": list(m.other_names or []),
        "review_state": m.review_state,
    }
    caveats = getattr(m, "caveats", None)
    if caveats:
        out["caveats"] = list(caveats)
    if key and key != m.name:
        out["selector"] = key
    binding = (m.bindings or {}).get(engine) if engine else None
    if binding and binding.strip():
        out["binding"] = binding
    # How the binding's tables join (#42): the binding names columns, not the join, and a statement
    # joined another way is not credited as the metric. Only when the metric says.
    joins = getattr(m, "joins", None)
    if joins:
        out["joins"] = [{"table": j.table, "kind": j.kind} for j in joins]
    return out


def _large_tables(org) -> dict[str, int | str]:
    """{table: estimated rows} for every large table, or `at least 5,000,000` where the build counted a
    view only up to its cap: the model's cap + 1 is a lower bound, never a size to quote."""
    from semantic_model.models import ROW_COUNT_CAP

    out: dict[str, int | str] = {}
    for sa in org.subject_areas:
        for t in sa.tables_defined:
            ph = t.performance_hints
            rc = ph.estimated_row_count if ph else None
            if rc and rc >= _LARGE_TABLE_ROWS:
                out[t.name] = f"at least {ROW_COUNT_CAP:,}" if rc == ROW_COUNT_CAP + 1 else rc
    return out


def _cross_area_map(org, scope) -> dict[str, list[str]]:
    """The cross-area edges as an adjacency map: `{from_table: [to_table, …]}`.

    Several declared edges can reach the same pair of tables through different columns — nine
    reference columns on one table all pointing at the user table, say. This tier carries no
    columns, so as a list those edges were indistinguishable and the block repeated itself. A map
    states each bridge once.

    Only the bridges. A `{table: subject_area}` half was carried here briefly (#402): the
    per-edge form it replaced repeated the two area names on every edge, but the routing answer
    an agent acts on is a TABLE NAME — which is what `dataset_names` takes — and the one
    parameter an area would serve is `area`, which the instructions tell clients to omit.
    """
    # A node is the name `dataset_names` resolves back to that table: bare, unless the name is
    # declared under more than one schema, then `schema.table` (#258). A bare node there would put
    # two tables' edges on one name, and passing it back returns both.
    from semantic_model.models import table_key

    schemas: dict[str, set[str]] = {}
    for sa in org.subject_areas:
        for t in sa.tables_defined:
            sch, bare = table_key(t.name, t.schema_name)
            schemas.setdefault(bare, set()).add(sch)

    def node(table: str, schema: str | None) -> str:
        bare = _bare_name(table)
        sch = table_key(table, schema)[0]
        return f"{sch}.{bare}" if sch and len(schemas.get(bare.lower(), ())) > 1 else bare

    joins: dict[str, set[str]] = {}
    for r in org.cross_subject_area_relationships:
        if scope.level != "datasource" and scope.area not in (r.from_subject_area,
                                                              r.to_subject_area):
            continue
        joins.setdefault(node(r.from_table, r.from_schema), set()).add(
            node(r.to_table, r.to_schema))
    return {t: sorted(v) for t, v in sorted(joins.items())}


# Column-detail keys that make a column worth sending in full even when its group wasn't asked for:
# a caveat, a cleaning rule or a date encoding changes how the column must be written, and a
# sensitive flag changes whether it may be projected.
_ALWAYS_FULL_KEYS = ("caveats", "placeholders", "value_transform", "sensitive", "date_format", "timezone")


def _group_wide_columns(result: dict[str, Any], org, requested: list[str]) -> None:
    """For each table with column groups, send its groups and only the columns every query needs in
    full; the rest arrive when the caller names their group (#449).

    A wide table sent column by column was most of a scoped reply: a 150-column fact table ran to
    ~23K chars, for a question that reads eight of them. Each group carries its description and its
    column NAMES, so every column stays visible (a column-scope repair still finds it) and the
    caller can pick what to fetch. Always in full: the grain, columns a metric in this reply binds,
    and columns with a caveat, a value transform or a sensitive flag. `column_groups=[...]` adds
    whole groups, by bare name (any table) or `table.group`. Tables without groups are unchanged.
    """
    from semantic_model.models import table_key

    # By identity, as the reply keys tables: `public.orders` where the name is ambiguous (#258).
    groups_of = {table_key(t.name, t.schema_name): (t.column_groups, t.column_group_descriptions,
                                                    t.grain)
                 for sa in org.subject_areas for t in sa.tables_defined if t.column_groups}

    def names(asked_table: "str | None", key: tuple[str, str]) -> bool:
        """Whether a `table.group` request's table is this one: bare, or with its schema."""
        if asked_table is None:
            return True
        schema, bare = table_key(asked_table)
        return bare == key[1] and (not schema or schema == key[0])

    # Folded, and matched as whole names in the metric text rather than by an identifier regex, so a
    # quoted `"Order Total"` or a binding written in another case still counts.
    metric_text = " ".join(str(m.get("binding") or m.get("calculation") or "")
                           for m in result.get("metrics") or []).lower()
    asked = {(r.rsplit(".", 1)[0] if "." in r else None, r.rsplit(".", 1)[-1])
             for r in requested if isinstance(r, str) and r}
    unknown = set(asked)
    for name, tinfo in (result.get("tables") or {}).items():
        key = table_key(name, tinfo.get("schema")) if isinstance(tinfo, dict) else None
        if key is not None and key not in groups_of and not key[0]:
            # An entry carrying no schema is the one grouped table of that name, if there is one.
            same = [k for k in groups_of if k[1] == key[1]]
            key = same[0] if len(same) == 1 else key
        if key not in groups_of or not isinstance(tinfo.get("columns"), list):
            continue
        groups, descs, grain = groups_of[key]
        metric_words = {c["name"] for c in tinfo["columns"] if metric_text and re.search(
            rf"(?<![\w]){re.escape(c['name'].lower())}(?![\w])", metric_text)}
        shown = {c["name"] for c in tinfo["columns"]}  # already narrowed by the area's exposure
        wanted = {g for t, g in asked if g in groups and names(t, key)}
        unknown -= {(t, g) for t, g in asked if g in groups and names(t, key)}
        in_wanted = {c for g in wanted for c in groups[g]}
        grouped = {c for cols in groups.values() for c in cols}
        tinfo["columns"] = [
            c for c in tinfo["columns"]
            # A column in no group is sent in full, so it stays named (groups need not cover a
            # table under the 30-column line).
            if c["name"] in grain or c["name"] in metric_words or c["name"] in in_wanted
            or c["name"] not in grouped
            or any(k in c for k in _ALWAYS_FULL_KEYS)
        ]
        tinfo["column_groups"] = {
            g: {"description": descs.get(g, ""), "columns": [c for c in cols if c in shown]}
            for g, cols in groups.items() if any(c in shown for c in cols)
        }
        tinfo["columns_in_full"] = ("keys, metric columns, columns with a caveat or cleaning rule, "
                                    "and any group you named; ask for others with "
                                    "column_groups=[\"<group>\"] (or \"<table>.<group>\")")
    if unknown:
        result["unknown_column_groups"] = sorted(f"{t}.{g}" if t else g for t, g in unknown)


def _table_contexts(org, table_names: list[str], L, index=None) -> dict[str, Any]:
    """Full get_table_context for the named tables: `{"tables": {name: ctx}, "relationships": [...]}`.

    `index` (from L.build_table_index) resolves tables in O(1) instead of a per-table linear scan
    (ACE-047).

    This used to return the `{name: ctx}` map alone, dropping `relationships` on the floor —
    `get_table_context` was asked for them, resolved them, and the result was discarded. That is
    what left a table-scoped `get_datasource_schema` call unable to tell a client how to join the
    very tables it had just described. `metrics` is deliberately NOT asked for: the caller
    re-projects the in-scope set through `_metric_full`, because the loader's raw dump carries
    every dialect's binding and this surface sends one. It WAS asked for until review — dropped on
    return, having made `_metrics_for` walk the model once per area group for a block nobody read.

    Each table is resolved in ITS OWN owning area (`area_of`). A declared `area` deliberately does
    not override that: forcing a named table into the declared area returns "not found in scope"
    for any table outside it, while its metrics stay advertised — a silent hide.
    """
    # By the tables a name resolves to, not by its spelling (#258): `public.orders` is owned by the
    # area defining that table, and a bare name declared under two schemas is asked of each copy's
    # area, so neither copy is looked for in the other's.
    area_of = {id(t): sa.name for sa in org.subject_areas for t in sa.tables_defined}
    by_area: dict[str | None, list[str]] = {}
    for name in table_names:
        owners = dict.fromkeys(area_of.get(id(t)) for t in L._find_tables(org, name, index=index))
        for grp_area in owners or (None,):
            by_area.setdefault(grp_area, []).append(name)
    contexts: dict[str, Any] = {}
    relationships: list[Any] = []
    seen: set[tuple] = set()
    for grp_area, tbls in by_area.items():
        ctx = L.get_table_context(
            org,
            tbls,
            area=grp_area,
            include=["default_filters", "relationships", "caveats", "value_transforms"],
            index=index,
        )
        contexts.update(ctx.get("tables", {}))
        for rel in ctx.get("relationships", []):
            # `_relationships_among` returns a cross-area edge for EITHER endpoint, so an edge
            # whose two tables land in different area groups arrives once per group. Dedupe on the
            # endpoints rather than the whole dict: two genuinely distinct edges between the same
            # pair differ by their join columns, which are part of the key.
            # The schemas too: with `public.orders` and `archive.orders` returned for one bare
            # name, each copy's identical-looking join to `customers` is its own edge (#258).
            key = (
                rel.get("from_table"),
                rel.get("from_schema"),
                rel.get("to_table"),
                rel.get("to_schema"),
                rel.get("from_column"),
                rel.get("to_column"),
                rel.get("on"),
            )
            if key not in seen:
                seen.add(key)
                relationships.append(rel)
    # Merged only now, after the dedupe above, which keys on each raw edge's join columns (#449).
    return {"tables": contexts, "relationships": L._merge_lean_pairs(relationships)}


_FLIP = {"many_to_one": "one_to_many", "one_to_many": "many_to_one"}
# Which side an outer join keeps follows the endpoints: `a LEFT JOIN b` read from b is `b RIGHT JOIN a`.
_FLIP_JOIN = {"LEFT": "RIGHT", "RIGHT": "LEFT"}


def _compact_other_joins(
    relationships: list[dict[str, Any]], requested: set[str], schemas: dict[str, Any]
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Split a table reply's joins (#477): edges between two requested tables stay in full; an edge
    to a table the caller didn't request becomes one compact entry per (table, requested table,
    cardinality), listing its keys as `"requested_col=other_col"`.

    Those edges were most of a table reply, and a caller's SQL almost always uses only the tables it
    asked for. The compact entry still says how to join, so the rare statement that reaches a
    further table needs no second call. Cardinality is stated from the requested table's side,
    because that is the side a join would multiply. An edge with its own `on` condition (a join on a
    natural key that also filters to the current version) keeps that condition verbatim under `on`.
    Only a non-default `executable` stays in `relationships`: it says the join runs elsewhere."""
    from semantic_model.models import table_key

    returned_keys = {table_key(n, sch) for n, sch in schemas.items()}
    kept: list[dict[str, Any]] = []
    grouped: dict[tuple, dict[str, list[str]]] = {}
    for r in relationships:
        frm, to = r.get("from_table"), r.get("to_table")
        # Bare names: an edge may still be written `schema.table`, and a qualified name that missed
        # here would compact a join between two requested tables, or read it from the wrong side.
        frm_in = _bare_name(frm or "") in requested or frm in requested
        to_in = _bare_name(to or "") in requested or to in requested
        # Only a nonblank `on` is a condition join, as the model reads it; `on: ""` beside keys is not.
        cond = (r.get("on") or "").strip()
        if (frm_in and to_in) or "executable" in r:
            kept.append(r)
            continue
        forward = frm_in
        near, far = (frm, to) if forward else (to, frm)
        # Edges are gathered by bare name, so one may start from a same-named table in another
        # schema. Compacted, it would read as a join from the table this reply returned: keep it whole.
        # So does one whose schema no returned table confirms, including a returned table with no
        # schema of its own: compacted, `from: orders` would lose the schema the edge declares.
        near_schema = r.get("from_schema") if forward else r.get("to_schema")
        if near_schema and table_key(near or "", near_schema) not in returned_keys:
            kept.append(r)
            continue
        # Two returned tables share the near name (`public.orders` and `archive.orders`): a compact
        # `from: orders` could not say which one the join leaves from, so the edge stays whole.
        near_bare = _bare_name(near or "").lower()
        if sum(1 for _, bare in returned_keys if bare == near_bare) > 1:
            kept.append(r)
            continue
        rel, join_type = r.get("relationship"), r.get("join_type")
        if not forward:
            rel = _FLIP.get(rel, rel)
            join_type = _FLIP_JOIN.get((join_type or "LEFT").upper(), join_type)
        far_schema = r.get("to_schema") if forward else r.get("from_schema")
        # A condition join and a key join to the same table are separate entries, so a reader never
        # wonders whether `keys` and `on` are alternatives or meant together.
        key = (far, near, rel, join_type, far_schema, bool(cond))
        slot = grouped.setdefault(key, {"keys": [], "on": []})
        if cond:
            slot["on"].append(r["on"])
            continue
        pairs = r.get("column_pairs") or [[r.get("from_column"), r.get("to_column")]]
        slot["keys"].extend(f"{a}={b}" if forward else f"{b}={a}" for a, b in pairs)
    compact: list[dict[str, Any]] = []
    for (far, near, rel, join_type, far_schema, _), slot in grouped.items():
        item: dict[str, Any] = {"table": far, "from": near, "relationship": rel}
        item.update({k: v for k, v in slot.items() if v})
        if far_schema and far_schema != schemas.get(near, schemas.get(_bare_name(near or ""))):
            item["schema"] = far_schema
        if join_type and join_type.upper() != "LEFT":
            item["join_type"] = join_type
        compact.append(item)
    return kept, compact


def _shorten_table_reply(result: dict[str, Any], fits: "Callable[[dict[str, Any]], bool]") -> None:
    """Bring a table reply that would not arrive under the budget, least-needed detail first (#747).

    Two things go, each leaving the call that brings it back:
    1. How to join tables the caller didn't name; their names stay. A hub table (`user`) carries
       hundreds of these, and a statement reads only tables that were named.
    2. The column names of groups this reply doesn't open, largest group first and only until the
       reply fits; each keeps its description and a count.
    Never shortened: columns sent in full, joins between the named tables, metrics, ambiguities and
    domain rules. Losing one of those changes an answer without anyone seeing it."""
    if fits(result):
        return
    shortened = []
    joins = result.get("joins_to_other_tables")
    if joins:
        names: dict[str, list[str]] = {}
        for j in joins:
            # An edge may already be written `schema.table` beside its schema.
            qualify = j.get("schema") and "." not in j["table"]
            far = f"{j['schema']}.{j['table']}" if qualify else j["table"]
            if far not in names.setdefault(j["from"], []):
                names[j["from"]].append(far)
        result["joins_to_other_tables"] = [{"from": n, "tables": t} for n, t in names.items()]
        shortened.append("`joins_to_other_tables` lists table names only: to join one, call again "
                         "with it in `dataset_names` beside the table it joins.")
    closed = []
    for tinfo in result["tables"].values():
        if isinstance(tinfo, dict) and tinfo.get("column_groups"):
            sent = {c["name"] for c in tinfo["columns"]}
            # Read off the reply rather than the request, so `orders.dates` opens it on that table
            # and not on every table with a group of that name.
            closed += [g for g in tinfo["column_groups"].values() if not sent.issuperset(g["columns"])]
    counted = False
    for g in sorted(closed, key=lambda g: len(json.dumps(g["columns"])), reverse=True):
        if fits(result):
            break
        g["column_count"] = len(g.pop("columns"))
        counted = True
    if counted:
        shortened.append("A column group with a `column_count` has columns not named here: open it "
                         "with `column_groups` before using one, and never guess a name.")
    if shortened:
        result["truncated"] = True
        result["next_action"] = (
            "Response was shortened to fit the context budget. " + " ".join(shortened)
            + (" Naming fewer tables per call returns more detail." if len(result["tables"]) > 1 else ""))


def _bare_name(name: str) -> str:
    """A table name with any schema qualifier stripped.

    Delegates to the model's `bare_name`, which documents itself as the single source of truth so
    the several places that strip the prefix stay in lockstep — a second copy of a fold rule is
    how two halves of one comparison come to disagree. Imported lazily, as this module does for
    every other `semantic_model` symbol.
    """
    from semantic_model.models import bare_name

    return bare_name(name or "")


# Where to look when nothing close was found. Not "call without scope": an unscoped call on a wide
# model lands on `mode=index`, which lists the areas and no table names at all.
_LIST_TABLES_ADVICE = (
    "Call get_datasource_schema with `area` to list that area's tables; without scope it lists "
    "the areas."
)

# How many distinct missed names OF EACH KIND (tables, metrics) in one call get suggestions, so a
# call runs at most twice this many searches. Each one scans every candidate name
# in the model, and nothing bounds how many names a caller sends — on a wide model a thousand bad
# names cost seconds of CPU that every other request on the process waits behind. Past the cap a
# miss is still named, just without the search.
_SUGGESTED_MISSES = 10


def _did_you_mean(name: str, candidates: Iterable[str], n: int = 3) -> list[str]:
    """`semantic_model.suggest.did_you_mean`, imported lazily as every `semantic_model` symbol is."""
    from semantic_model.suggest import did_you_mean

    return did_you_mean(name, candidates, n)


class _ModelNames(NamedTuple):
    """Every name a caller can pass, by kind — built only once a call has already missed.

    A column index walks every column of every table, which a wide model makes the costliest thing
    here; the success path never needs it, so nothing builds this until a name fails to resolve.
    """

    areas: list[str]
    tables: dict[str, str]  # bare table name -> the area that defines it
    columns: dict[str, list[str]]  # casefolded column name -> bare names of the tables holding it
    # Keyed as `_all_metrics` keys them: a name two areas share is `name` for the first and
    # `name (area)` for the rest, and that key is what `metric_names` selects by. The metric's own
    # name rides beside the key because a key alone cannot tell `revenue (people)`, a collision,
    # from a metric really named `revenue (net)`.
    metric_keys: dict[str, "tuple[str, str | None]"]  # key -> (metric name, area or None)
    folded_tables: frozenset[str]  # casefolded bare table names, for "is this a table at all"
    # area -> its own tables like its name (#567). Filled on first use: one call can pass the same
    # area in thousands of spellings, and each would otherwise run the matcher again.
    area_guesses: dict[str, list[str]]
    # area -> every table it defines. `tables` keeps only the FIRST defining area per name (it is
    # what `area_of` answers), so a table two areas define would vanish from the second's guesses.
    area_tables: dict[str, list[str]]
    qualified: dict[str, list[str]]  # bare table name -> `schema.table` per schema declaring it
    qualified_area: dict[str, str]  # `schema.table` -> the area that defines it

    @classmethod
    def of(cls, org) -> "_ModelNames":
        from semantic_model import loader as L
        from semantic_model.models import stored_identity

        tables: dict[str, str] = {}
        area_tables: dict[str, list[str]] = {}
        columns: dict[str, list[str]] = {}
        qualified: dict[str, list[str]] = {}
        qualified_area: dict[str, str] = {}
        for sa in org.subject_areas:
            for t in sa.tables_defined:
                bare = _bare_name(t.name)
                tables.setdefault(bare, sa.name)
                area_tables.setdefault(sa.name, []).append(bare)
                schema = stored_identity(t.name, t.schema_name)[0]
                if schema and f"{schema}.{bare}" not in qualified.get(bare, []):
                    qualified.setdefault(bare, []).append(f"{schema}.{bare}")
                if schema:
                    qualified_area.setdefault(f"{schema}.{bare}", sa.name)
                # Only the columns `get_datasource_schema` would show: a table read in its owning
                # area exposes the column groups that area's TableRef names, and a hint naming a
                # column outside them would disclose what the schema response deliberately hides.
                exposed = L._exposed_groups_for(sa, t)
                for c in L._visible_columns(t, exposed):
                    columns.setdefault(c.name.casefold(), []).append(bare)
        metric_keys = {k: (m.name, a) for k, (m, a) in _all_metrics(org).items()}
        return cls(
            [sa.name for sa in org.subject_areas],
            tables,
            columns,
            metric_keys,
            frozenset(t.casefold() for t in tables),
            {},
            area_tables,
            qualified,
            qualified_area,
        )

    def area_of(self, table: str) -> "str | None":
        """The area defining `table`, matched EXACTLY as the loader matches.

        Folding case here once told a caller `'Orders' is in subject area 'sales'` — true of
        `orders`, and a name that still resolved nowhere on retry. A case-only miss is a typo, and
        `did_you_mean` is what answers it. A declared `schema.table` is that table's area, not the
        area of whichever same-named table came first (#258).
        """
        return self.qualified_area.get(table) or self.tables.get(_bare_name(table))

    def table_hint(self, name: str, *, suggest: bool = True) -> "str | None":
        """Why `name` is not a table, when it is a real name of another kind.

        Only when no table answers to it in any case: a name can be an area AND a table
        (`payments`), and there `Payments` is a case typo of the table — telling the caller it "is a
        subject area, not a table" would be false.

        `suggest=False` keeps the hint plain: past `_SUGGESTED_MISSES` nothing is searched, so the
        prose must not offer a table the structured `did_you_mean` and the activity log never got.
        """
        folded = name.casefold()
        if _bare_name(folded) in self.folded_tables:
            return None
        area = next((a for a in self.areas if a.casefold() == folded), None)
        if area:
            lead = f"{area!r} is a subject area, not a table: pass it as `area`"
            if suggest and (near := self.area_table_guesses(name)):
                return f"{lead}, or did you mean {', '.join(repr(g) for g in near)}?"
            return f"{lead}."
        holders = self.columns.get(_bare_name(name).casefold())
        if holders:
            listed = ", ".join(sorted(set(holders))[:5])
            return f"{name!r} is a column, not a table. It is on: {listed}."
        return None

    def area_hint(self, name: str) -> "str | None":
        """Why `name` is not an area, when it is a table."""
        area = self.area_of(name)
        if area:
            return (
                f"{name!r} is a table (in subject area {area!r}), not an area: pass it in "
                f"`dataset_names`."
            )
        return None

    def unknown_tables_error(self, names: list[str], profile: str) -> str:
        """The refusal for a table scope in which no named table exists."""
        # A name past the cap is left out rather than given `[]`: an empty list says "searched,
        # nothing close", and these were not searched.
        hints = {
            n: h
            for i, n in enumerate(names)
            if (h := self.table_hint(n, suggest=i < _SUGGESTED_MISSES))
        }
        # A hinted name gets a list only when its own area holds a table like it (#567); otherwise it
        # stays out, as before, and its hint stands alone.
        guesses = {
            n: near
            for n in names[:_SUGGESTED_MISSES]
            if (near := self.area_table_guesses(n) if n in hints else self.table_guesses(n))
            or n not in hints
        }
        # Named in prose only up to the cap too: past it the count is the caller's own number, and
        # a statement of thousands of names is not thousands of sentences of refusal.
        sentences = [
            f"No table named {n!r} in {profile!r}. {self.miss_advice(n, guesses)}".rstrip()
            for n in names[:_SUGGESTED_MISSES]
        ]
        # Searched up to the cap, so a name there gets a list, empty when a hint stood in for it.
        for i, n in enumerate(names):
            _note_miss(
                "table", n, guesses.get(n, []) if i < _SUGGESTED_MISSES else None, hinted=n in hints
            )
        if len(names) > _SUGGESTED_MISSES:
            sentences.append(f"And {len(names) - _SUGGESTED_MISSES} more unknown table name(s).")
        if not any(guesses.values()) and not hints:
            sentences.append(_LIST_TABLES_ADVICE)
        error: dict[str, Any] = {
            "kind": "not_found",
            "remediation": " ".join(sentences),
            "did_you_mean": guesses,
        }
        if hints:
            error["hints"] = hints
        return json.dumps({"error": error}, separators=REPLY_SEPARATORS)

    def miss_advice(self, name: str, guesses: Mapping[str, list[str]]) -> str:
        """What to try instead of `name`: its wrong-kind hint first, else its closest names.

        The hint wins because it is exact — `sales` IS an area — where a fuzzy guess for a name of
        the wrong kind is only ever a near-miss of something unrelated.
        """
        hint = self.table_hint(name)
        if hint:
            return hint
        if guesses.get(name):
            return f"Did you mean {', '.join(repr(g) for g in guesses[name])}?"
        return ""

    def unresolvable_entry(self, name: str) -> dict[str, Any]:
        """A table name the model defines, qualified with a schema it is not declared in (#258).

        Not a typo, so no guesses: the name is right and the schema is not, and the spellings that
        do resolve are the next move. Answering with the copy in another schema instead is what
        handed a caller `archive.orders` when it asked for `public.orders`.
        """
        bare = _bare_name(name)
        spellings = self.qualified.get(bare, [])
        where = (f"it is declared as {', '.join(repr(q) for q in spellings)}." if spellings
                 else f"it is declared without a schema, so pass {bare!r}.")
        return {"error": "not found in scope",
                "hint": f"{bare!r} is not declared in that schema; {where}"}

    def unknown_table_entry(self, name: str) -> dict[str, Any]:
        """The per-table miss beside tables that did resolve."""
        entry: dict[str, Any] = {"error": "not found in scope"}
        # The hint first, as in `miss_advice`: beside an exact "this is an area", a fuzzy guess is
        # a near-miss of something unrelated.
        hint = self.table_hint(name)
        if hint:
            entry["hint"] = hint
            # Beside an area hint, only that area's own tables (#567), never a model-wide guess.
            if near := self.area_table_guesses(name):
                entry["did_you_mean"] = near
        elif guesses := self.table_guesses(name):
            entry["did_you_mean"] = guesses
        return entry

    def unknown_metric(
        self, name: str, in_scope: Mapping[str, tuple[Any, "str | None"]]
    ) -> dict[str, Any]:
        """A `metric_names` entry that selected nothing — reported so it is not silently dropped.

        A metric that exists outside the declared scope is SAID to, and left out: naming it here
        must not widen the scope, and calling it unknown would send the agent inventing one.
        """
        entry: dict[str, Any] = {"name": name}
        # A name two areas share selects only by its key, so the bare name can miss while the
        # metric it names IS in scope — under `name (area)`. Point at that key, not elsewhere.
        shared = [k for k, (m, _a) in in_scope.items() if m.name == name]
        if shared:
            entry["did_you_mean"] = shared
            entry["hint"] = (
                f"{name!r} is defined more than once, so each is keyed by where it is defined; "
                f"pass the key of the one you mean."
            )
            return entry
        outside = [
            k
            for k, (metric, _a) in self.metric_keys.items()
            if k not in in_scope and (k == name or metric == name)
        ]
        if not outside:
            guesses = _did_you_mean(name, in_scope)
            if guesses:
                entry["did_you_mean"] = guesses
                return entry
            # Nothing close in scope. An empty list would read as "no such metric", so look once
            # outside it — as a hint, since a suggestion here would widen the declared scope.
            outside = _did_you_mean(name, self.metric_keys)
            if not outside:
                entry["did_you_mean"] = []
                return entry
        where = "; ".join(
            f"{k!r} in {'subject area ' + repr(a) if a else 'the cross-area metrics'}"
            for k in outside
            for a in [self.metric_keys[k][1]]
        )
        entry["hint"] = (
            f"Outside this call's scope: {where}. Widen `area` or `dataset_names` to include it."
        )
        return entry

    def table_guesses(self, name: str) -> list[str]:
        return _did_you_mean(name, self.tables)

    def area_table_guesses(self, name: str) -> list[str]:
        """The tables like `name` inside the area `name` names, when it names one (#567).

        Models often name an area after its main table with a suffix (area `orders`, table
        `orders_v`), and a caller asking for the area by its table's name wants that table. Only the
        area's OWN tables, the ones it defines: a near-miss elsewhere in the model is the unrelated
        guess the hint exists to avoid. Matched against those tables alone, so a closer name in
        another area can never crowd one out of the top few. Memoized per area, since the answer
        depends only on the area and not on how the caller spelled it.
        """
        folded = name.casefold()
        if _bare_name(folded) in self.folded_tables:
            return []
        area = next((a for a in self.areas if a.casefold() == folded), None)
        if area is None:
            return []
        if area not in self.area_guesses:
            self.area_guesses[area] = _did_you_mean(area, self.area_tables.get(area, []))
        return list(self.area_guesses[area])


class Scope(NamedTuple):
    """The scope the caller DECLARED, resolved once per request.

    `level` decides which blocks are emitted at all; `area` and `tables` decide what each block is
    filtered to. Carried as one value because three call sites need the parts together, and a
    scoping bug is invisible when they travel separately.
    """

    level: str  # "datasource" | "area" | "table"
    area: "str | None"  # the declared area; None at datasource scope
    tables: tuple[str, ...]  # as the caller wrote them, schema kept (#258); empty unless level == "table"


def _resolve_scope(args: dict[str, Any]) -> Scope:
    """The scope from what the caller DECLARED.

    `dataset_names` gives table scope; `area` alone gives area scope; neither gives the whole
    datasource. Given BOTH, the level is `table` and `area` is RETAINED on the Scope rather than
    discarded — the two are one compound declaration ("these tables, in that area"), which the
    handler validates: a table outside the named area makes them contradict, and that is a caller
    error. Keeping it is also what lets the scope echo report what was actually declared instead
    of quietly dropping half of it. It deliberately does not OVERRIDE each table's own owning
    area — that was the earlier revision the review panel rejected, because forcing a named table
    into the declared area hid its columns while its metrics stayed advertised.

    `query` and `metric_names` are deliberately not consulted. They rank and select detail; they
    are not declarations. Narrowing on either would silently stop showing a caller the rest of
    their datasource when they never said they were only working in part of it — which is exactly
    the silent deprivation the never-hide guarantee exists to prevent. A caller who wants the
    smaller response says so.
    """
    area = args.get("area")
    area = area.strip() if isinstance(area, str) and area.strip() else None
    # The qualifier is kept: it is what tells `public.orders` from `archive.orders` (#258).
    tables = tuple(str(n).strip() for n in (args.get("dataset_names") or []) if str(n).strip())
    if tables:
        return Scope("table", area, tables)
    if area:
        return Scope("area", area, ())
    return Scope("datasource", None, ())


# The mode ladder plus `auto`, from the one table that defines the ladder.
_SCHEMA_MODES = ("auto", *_SCHEMA_MODE_DOWNGRADE)
# Every key `_normalized_args` repairs; a tool passes the subset it actually takes.
_SHAPED_KEYS = ("dataset_names", "metric_names", "column_groups", "ambiguity_names", "area", "mode")


def _normalized_args(
    args: dict[str, Any], keys: "tuple[str, ...]" = _SHAPED_KEYS
) -> "tuple[dict[str, Any], str | None]":
    """`args` with the shape mistakes an agent makes repaired, or the refusal for one that isn't.

    Neither transport validates arguments against the advertised schema, so these arrived as-is.
    A lone string for a list was iterated letter by letter ("No table named 'o'"); a list for
    `area` was dropped, silently answering the WHOLE datasource to a caller that believed it had
    scoped to one area; an unknown `mode` quietly became `summary`. Where the intent is
    unambiguous — one name where a list of one was meant — it is repaired; otherwise refused,
    naming what is expected. Blank means "not given" for every key, as it always did for `mode`:
    clients commonly fill an unset optional string with "".

    Only `keys` are looked at, so a tool is never refused over an argument it does not take.
    """
    fixed = dict(args)

    def refuse(key: str, remediation: str, **extra: Any) -> "tuple[dict[str, Any], str]":
        # The miss is the parameter's key; the value it was sent is kept when it is a string.
        _note_miss("argument", key, extra.get("did_you_mean") or [], fixed.get(key))
        error = {"kind": "invalid_argument", "remediation": remediation, **extra}
        return fixed, json.dumps({"error": error}, separators=REPLY_SEPARATORS)

    for key in ("dataset_names", "metric_names", "column_groups", "ambiguity_names"):
        if key not in keys:
            continue
        value = fixed.get(key)
        if isinstance(value, str):
            fixed[key] = [value] if value.strip() else []
        elif isinstance(value, tuple):
            fixed[key] = list(value)  # an embedder's tuple; no JSON transport can send one
        elif value is not None and not isinstance(value, list):
            return refuse(key, f'`{key}` must be a list of names, e.g. ["name"].')
    if "area" in keys:
        area = fixed.get("area")
        if isinstance(area, list):
            if len(area) > 1 or (area and not isinstance(area[0], str)):
                return refuse(
                    "area",
                    "`area` takes ONE subject area name. To cover several, call once per area, "
                    "or name their tables in `dataset_names`.",
                )
            area = area[0] if area else None
        elif area is not None and not isinstance(area, str):
            return refuse("area", "`area` must be a subject area name (a string).")
        # Stored STRIPPED: the served examples query matches `area = ?` on the value it is given,
        # so " sales " passed a stripped check and then matched no area — only the cross-area
        # examples came back, the "real but empty" answer the check exists to prevent.
        fixed["area"] = (area or "").strip() or None
    if "mode" in keys:
        mode = fixed.get("mode")
        if isinstance(mode, str) and not mode.strip():
            mode = None
        if mode is not None:
            folded = mode.strip().lower() if isinstance(mode, str) else ""
            if folded not in _SCHEMA_MODES:
                guesses = _did_you_mean(str(mode), _SCHEMA_MODES)
                lead = f"Unknown `mode` {mode!r}."
                if guesses:
                    lead += f" Did you mean {', '.join(repr(g) for g in guesses)}?"
                return refuse(
                    "mode",
                    f"{lead} Valid modes: {', '.join(_SCHEMA_MODES)}; omit it for auto.",
                    did_you_mean=guesses,
                )
            mode = folded
        fixed["mode"] = mode
    return fixed, None


def _unknown_area_error(org, area: str, profile: str) -> str:
    """The refusal for an `area` the model does not have, naming the ones it does.

    Shared by `get_datasource_schema` and `get_prompt_examples`, which take the same parameter and
    so owe the same answer to the same mistake.
    """
    names = _ModelNames.of(org)
    known = ", ".join(sorted(names.areas))
    guesses = _did_you_mean(area, names.areas)
    _note_miss("area", area, guesses)
    hint = names.area_hint(area)
    lead = f"No subject area named {area!r} in {profile!r}."
    if hint:
        lead += f" {hint}"
    elif guesses:
        lead += f" Did you mean {', '.join(repr(g) for g in guesses)}?"
    error: dict[str, Any] = {
        "kind": "not_found",
        "remediation": f"{lead} Known areas: {known}.",
        "did_you_mean": guesses,
    }
    if hint:
        error["hint"] = hint
    return json.dumps({"error": error}, separators=REPLY_SEPARATORS)


def _scoped_metrics(
    org, metrics: dict[str, tuple[Any, str | None]], scope: Scope
) -> dict[str, tuple[Any, str | None]]:
    """The subset of `metrics` inside `scope` — the one place the in-scope set is decided.

    Both metric-shaped outputs (`metric_index` and the full `metrics` block) are projected from
    this, so they cannot disagree about what is in scope. Filters `_all_metrics`' map rather than
    rebuilding it, keeping its area-disambiguated keys — those keys are what the guarantee's set
    equality is stated in.

    Three rules, each load-bearing:

    * **The cross-area bucket is in scope at every tier.** A metric belonging to no single area is
      out of scope nowhere. `get_prompt_examples` already answers the same question the same way
      (`area = ? OR area IS NULL`), and excluding one that applies would be a hide.
    * **An undeclared `source_tables` cannot exclude.** A metric naming no tables might apply to
      any table in its area; dropping it would be a hide justified by an absent declaration.
      `loader._metrics_for` gets this right and it is preserved here.
    * **Match through `bare_name`**, so a metric declaring `public.orders` is in scope for a
      caller naming `orders`. A bare case-fold misses that, and the equivalent mismatch in the
      receipt's metric guard shipped and had to be corrected in review.
    """
    if scope.level == "datasource":
        return metrics
    if scope.level == "area":
        return {k: (m, a) for k, (m, a) in metrics.items() if a is None or a == scope.area}

    wanted = {_bare_name(t) for t in scope.tables}
    owning = {a for a in _areas_owning(org, wanted) if a}
    out: dict[str, tuple[Any, str | None]] = {}
    for key, (m, area) in metrics.items():
        if area is None:  # the cross-area bucket
            out[key] = (m, area)
            continue
        srcs = m.source_tables or []
        if any(_bare_name(s) in wanted for s in srcs) or (not srcs and area in owning):
            out[key] = (m, area)
    return out


def _areas_owning(org, tables: set[str]) -> set[str]:
    """Every subject area that can query any of `tables`.

    A table is DEFINED in exactly one area but may be REFERENCED by others through a `TableRef` —
    a shared dimension belongs to whoever needs it. `loader._find_table` and
    `get_subject_area_bundle` both implement that fallback, and it matters here: the
    "an undeclared `source_tables` cannot exclude" rule has to fire for every area that can query
    the table. Reading only `tables_defined` drops a referencing area's un-sourced metric, which is
    a hide inside the declared scope.
    """
    out: set[str] = set()
    for sa in org.subject_areas:
        defines = any(_bare_name(t.name) in tables for t in sa.tables_defined)
        refers = any(_bare_name(getattr(ref, "table", "")) in tables for ref in sa.tables)
        if defines or refers:
            out.add(sa.name)
    return out


def _add_ambiguities(result: dict[str, Any], org, scope: "Scope",
                     metrics: dict[str, tuple[Any, str | None]] | None = None,
                     forced: "list[str] | None" = None) -> None:
    """The model's declared ambiguities, disclosed progressively (#473, #477).

    An entry for the whole datasource rides every reply in full. One tied to tables, column groups,
    columns or metrics arrives in full only with a reply that opens one of them, or that names it in
    `ambiguity_names`; any other reply that reaches it carries a signpost: its name, its `when`, and
    the call that opens it, which asks for it by name. Opening by name means following a signpost
    never depends on how a table, group or area would resolve. Left out when there are none, so a
    model without any replies as before."""
    if scope.level == "datasource":
        in_scope = None
    elif scope.level == "area":
        sa = org.subject_area(scope.area) if scope.area else None
        in_scope = ({_bare_name(t.name) for t in sa.tables_defined} | {_bare_name(r.table) for r in sa.tables}
                    if sa else set())
    else:
        in_scope = {_bare_name(t) for t in scope.tables}
    in_scope = None if in_scope is None else {t.lower() for t in in_scope}
    opened = _opened_in_reply(result)
    # Every defined table by bare, folded name, built once per reply rather than once per entry.
    # Every definition by identity, with what its owning area lets a table request show (None =
    # every group). Same-named tables in two schemas stay apart: an anchor naming a schema is
    # checked against that schema's copy, a bare one against every copy (#477).
    from semantic_model.models import table_key

    copies: dict[str, list[tuple[str, Any, set[str] | None]]] = {}
    for sa in org.subject_areas:
        refs = {table_key(r.table, r.schema_name): r for r in sa.tables}
        for t in sa.tables_defined:
            k = table_key(t.name, t.schema_name)
            ref = refs.get(k) or refs.get(("", k[1]))
            allowed = ({g.lower() for g in ref.expose_column_groups}
                       if ref is not None and ref.expose_column_groups else None)
            same = [c for c in copies.get(k[1], []) if c[0] != k[0]]
            # A later area's copy of the same table wins, as in `_table_contexts`.
            copies[k[1]] = same + [(k[0], t, allowed)]
    # The metrics in this reply's scope, by canonical name, whether or not they're shown.
    scoped_metrics = {m.name for m, _area in (metrics or {}).values()}
    named = set(forced or [])
    full, signposts = [], []
    for a in getattr(org, "ambiguities", []):
        if not a.anchored() or a.name in named:
            full.append(_ambiguity_entry(a))
            continue
        status = _ambiguity_reach(a, opened, in_scope, copies, scoped_metrics)
        if status == "open":
            full.append(_ambiguity_entry(a))
        elif status == "reached":
            signposts.append({"name": a.name, "when": a.when,
                              "open": {"datasource": result.get("datasource"), "ambiguity_names": [a.name]}})
    if full:
        result["ambiguities"] = full
    if signposts:
        result["ambiguity_signposts"] = signposts
    unknown = sorted(named - {a.name for a in getattr(org, "ambiguities", [])})
    if unknown:
        result["unknown_ambiguity_names"] = unknown
    if full or signposts:
        # Beside the entries, not only in the server instructions: a client may cut those short,
        # and a model rule or example that picks one option otherwise reads as already settled.
        result["ambiguities_note"] = _AMBIGUITIES_NOTE + (_SIGNPOSTS_NOTE if signposts else "")


def _ambiguities_by_name(org, profile: str, names: list[str], model_version: Any) -> str:
    """The reply to a signpost's call: the named entries in full, and any name that isn't one."""
    by_name = {a.name: a for a in getattr(org, "ambiguities", [])}
    found = [_ambiguity_entry(by_name[n]) for n in names if n in by_name]
    result: dict[str, Any] = {"datasource": profile}
    if found:
        result["ambiguities"] = found
        result["ambiguities_note"] = _AMBIGUITIES_NOTE
    unknown = [n for n in names if n not in by_name]
    if unknown:
        result["unknown_ambiguity_names"] = unknown
    result["model_version"] = model_version
    return json.dumps(result, separators=REPLY_SEPARATORS, default=str)


def _ambiguity_entry(a) -> dict[str, Any]:
    return a.model_dump(exclude_defaults=True) | {"behaviour": a.behaviour}


def _opened_in_reply(result: dict[str, Any]) -> dict[str, Any]:
    """What this reply has opened: per table, keyed by `table_key` so two schemas' copies of one
    name stay apart (#258), the columns it sends in full (None = every column, for a table it doesn't
    group); and the metrics it sends in full."""
    from semantic_model.models import table_key

    tables: dict[tuple[str, str], set[str] | None] = {}
    for name, tinfo in (result.get("tables") if isinstance(result.get("tables"), dict) else {}).items():
        if not isinstance(tinfo, dict) or not isinstance(tinfo.get("columns"), list):
            continue
        full_cols = {c["name"].lower() for c in tinfo["columns"] if isinstance(c, dict) and "name" in c}
        key = table_key(name, tinfo.get("schema"))
        tables[key] = full_cols if tinfo.get("column_groups") else None
    metrics = {m.get("name") for m in result.get("metrics") or [] if isinstance(m, dict)}
    return {"tables": tables, "metrics": metrics}


def _ambiguity_reach(a, opened: dict[str, Any], in_scope: set[str] | None,
                     copies: dict[str, list[tuple[str, Any, set[str] | None]]],
                     scoped_metrics: set[str]) -> str:
    """"open" when this reply opens something the entry is tied to; "reached" when it touches the
    entry without opening it (a signpost goes out); "out" when the entry is outside its scope, or
    tied only to what no table request could show."""
    tables = opened["tables"]
    from semantic_model.models import table_key

    def split(ref: str) -> tuple[str, str, str]:
        t, part = ref.rsplit(".", 1)
        schema, bare = table_key(t)
        return schema, bare, part

    def candidates(schema: str, bare: str) -> list:
        found = copies.get(bare, [])
        return [c for c in found if not schema or c[0] in (schema, "")] or ([] if schema else found)

    def groups_of(table) -> dict:
        return table.column_groups or {}

    def column_reachable(schema: str, bare: str, col: str) -> bool:
        # Under a restriction the loader serves only the exposed groups' columns, grouped or not.
        for _s, table, allowed in candidates(schema, bare):
            holding = [g for g, cs in groups_of(table).items() if col.lower() in {c.lower() for c in cs}]
            if allowed is None or any(g.lower() in allowed for g in holding):
                return True
        return False

    def group_reachable(schema: str, bare: str, group: str) -> bool:
        return any(allowed is None or group.lower() in allowed
                   for _s, _t, allowed in candidates(schema, bare))

    def opened_copies(schema: str, bare: str) -> list[set[str] | None]:
        """What the reply opened of each copy of `bare` the anchor can mean: its schema's, or any."""
        return [v for (s, b), v in tables.items()
                if b == bare and (not schema or s in (schema, ""))]

    def column_open(schema: str, bare: str, col: str) -> bool:
        return any(v is None or col.lower() in v for v in opened_copies(schema, bare))

    def group_open(schema: str, bare: str, group: str) -> bool:
        for full in opened_copies(schema, bare):
            if full is None:
                return True
            for _s, table, _allowed in candidates(schema, bare):
                cs = next((v for g, v in groups_of(table).items() if g.lower() == group.lower()), None)
                if cs and all(c.lower() in full for c in cs):
                    return True
        return False

    table_refs = {_bare_name(x).lower() for x in a.applies_to}
    # An anchor without its table is malformed: skipped here, as the loader skips it, and left for
    # the validator to report, so it can never break a schema request. One no table request can
    # show would never open, so it can't justify a signpost either.
    cols = [c for c in map(split, (r for r in a.columns if "." in r)) if column_reachable(*c)]
    grps = [g for g in map(split, (r for r in a.column_groups if "." in r)) if group_reachable(*g)]
    if not (table_refs or cols or grps or a.metrics):
        return "out"
    if (any(opened_copies("", t) for t in table_refs) or any(column_open(*c) for c in cols)
            or any(group_open(*g) for g in grps) or set(a.metrics) & opened["metrics"]):
        return "open"
    anchor_tables = table_refs | {b for _s, b, _ in cols} | {b for _s, b, _ in grps}
    # A metric in this reply's scope reaches the entry whether or not the reply lists it.
    reached = in_scope is None or bool(anchor_tables & in_scope) or bool(set(a.metrics) & scoped_metrics)
    return "reached" if reached else "out"


_AMBIGUITIES_NOTE = (
    "If the question matches an entry's `when` and does not itself say which option it means, "
    "follow the entry's `behaviour` even where a rule or example picks one option: `ask` = ask "
    "the user before running SQL, listing the option labels; `answer_and_offer` = answer with "
    "the default, say so, and offer the others. Use the labels, never table or column names."
)
# Added only when a reply carries signposts, so a reply without them pays nothing for it.
_SIGNPOSTS_NOTE = (
    " An entry under `ambiguity_signposts` is one you haven't opened yet: if the question matches "
    "its `when`, call get_datasource_schema with its `open` arguments before writing SQL, and "
    "the full entry comes back."
)


def _schema_payload(
    org,
    profile: str,
    mode: str,
    matched: list[str],
    metrics: dict[str, tuple[Any, str | None]],
    L,
    scope: Scope,
    index=None,
    ambiguity_names: "list[str] | None" = None,
) -> dict[str, Any]:
    """Build the structured schema payload at the given verbosity, WITHIN `scope`.

    `metric_index` + `large_tables` are always present — the never-hide net, now stated relative to
    the declared scope: every described metric IN SCOPE is listed, and the rest counted, whatever
    the verbosity (`_metric_index_fields`). `metrics` carries
    FULL detail for the matched set, or every in-scope metric in `full` with no query.

    Only the datasource and area tiers reach this function; the table tier builds its own payload
    (it emits no `subject_areas`, and its `relationships` block answers the join question better
    than the org-level edge list).
    """
    result: dict[str, Any] = {
        "datasource": profile,
        "organization": org.description or None,
        "mode": mode,
        # The cross-area routing map: `{from_table: [to_table, …]}` — which table bridges to which,
        # so the agent knows what to ask `dataset_names` for next.
        #
        # This was one entry per declared edge, projected to `{from, to, from_table, to_table}`.
        # An earlier revision projected `{from, to, for_questions_about}` and a model with a dozen
        # distinct FK edges from `sales` to `people` (assigned_to, created_by, approved_by, …)
        # emitted `sales → people` a dozen identical times; naming the endpoint tables fixed that
        # for edges between DIFFERENT table pairs but not for the several that reach the SAME pair
        # through different columns. Those still serialized identically, because the column is the
        # only thing telling them apart and this tier does not carry columns. On a wide model the
        # block ran 283 entries for 181 distinct facts.
        #
        # An adjacency map states each fact once, and answers the same routing question — WHICH
        # table bridges the areas, so the agent knows what to ask for next.
        #
        # The join mechanics (columns, `on`, cardinality, trust) stay off this tier deliberately:
        # a `dataset_names` call returns them on its own `relationships` and `joins_to_other_tables`, so
        # repeating every relationship object here would restate what the next call states better.
        "cross_area_relationships": _cross_area_map(org, scope),
        **_metric_index_fields(metrics),
        "large_tables": _large_tables(org),
    }
    # Omitted outright when there is nothing to route, which the table tier already does with this
    # key. It also keeps the old emptiness test working: the block was a list, so a client writing
    # `if response["cross_area_relationships"]:` read False on a model with no cross-area edges —
    # and an empty MAP is truthy, so leaving it in place would silently flip that branch.
    if not result["cross_area_relationships"]:
        del result["cross_area_relationships"]
    # At area scope the map is that one area. `subject_areas` is not emitted at all on the table
    # tier — that branch does not call this function.
    areas = [sa for sa in org.subject_areas if scope.level == "datasource" or sa.name == scope.area]
    if mode == "index":
        result["subject_areas"] = [
            {"name": sa.name, "description": sa.description, "table_count": len(sa.tables)}
            for sa in areas
        ]
    else:  # summary or full — areas carry their table list (name + one-line description)
        result["subject_areas"] = [
            {
                "name": sa.name,
                "description": sa.description,
                "default_time_window": sa.default_time_window,
                # `schema` rides with the name (#258): this is the listing a large model is served in,
                # and a bare name here is what a client copies into `FROM`. On a warehouse whose tables
                # are not in the connection's default schema that statement cannot resolve, while the
                # full and table-scoped tiers already said `schema` all along.
                "tables": [
                    {"name": t.name, "schema": t.schema_name, "description": t.description}
                    for t in sa.tables_defined
                ],
            }
            for sa in areas
        ]
    if mode == "full":
        # Each table's display name, `schema.table` where the bare one is ambiguous, so the area's
        # own copy comes back and not every same-named table (#258).
        result["tables"] = _table_contexts(
            org, [L.display_name(org, t, index=index) for sa in areas for t in sa.tables_defined],
            L, index=index,
        )["tables"]
    # metrics in full: the matched set (a query/metric_names limits them); else every metric in
    # full mode (back-compat); else none (rely on metric_index).
    selected = matched if matched else (list(metrics) if mode == "full" else [])
    engine = _engine_of(org)  # resolved once, not per metric
    result["metrics"] = [
        _metric_full(metrics[n][0], metrics[n][1], engine, n) for n in selected if n in metrics
    ]
    # Last, once `tables` and `metrics` are in: an entry is open only if this reply opens what it is
    # tied to, and a signpost whose call returned the same signpost would loop (#477).
    _add_ambiguities(result, org, scope, metrics, ambiguity_names)
    return result


def _known_datasources() -> "list[str] | None":
    """The datasources a caller could have meant: the served ones, else the on-disk models.

    None when neither can answer, so a refusal says nothing rather than guess at the choices.
    """
    from execute_sql import _hosted  # local import: keeps the module import graph acyclic

    if _hosted():
        # None here means a configured store that could not be asked. The disk is not a stand-in
        # for it: what sits in a served container's artifacts dir is not what the org serves, and
        # `_choose_datasource_error` stays silent on the same failure for the same reason.
        return _served_datasources(_current_org_id())
    # A missing artifacts dir globs to nothing rather than raising.
    return sorted(p.parent.name for p in resolve_artifacts_dir().glob("*/datasource.yaml"))


def _unknown_datasource_error(profile: str, remediation: str) -> str:
    """The refusal for a NAMED datasource with no model, naming the ones that have one."""
    error: dict[str, Any] = {"kind": "not_found", "remediation": remediation}
    known = _known_datasources()
    if known and profile in known:
        # The name is right and the model is broken — a dangling `ref`, a missing area directory.
        # The loader's message names the file; a list of datasources would only hide it.
        return json.dumps({"error": error}, separators=REPLY_SEPARATORS)
    if known:
        guesses = _did_you_mean(profile, known)
        # Only here. A known name has a broken model, and with nothing known there is no model at
        # all: neither is the caller's miss.
        _note_miss("datasource", profile, guesses)
        if guesses:
            # The loader's own message ends "run agami-connect to introspect this database" —
            # advice for a missing model, and wrong for a typo of one that exists.
            error["did_you_mean"] = guesses
            error["remediation"] = (
                f"No datasource named {profile!r}. Did you mean "
                f"{', '.join(repr(g) for g in guesses)}? Known datasources: {', '.join(known)}."
            )
        error["datasources"] = known
    return json.dumps({"error": error}, separators=REPLY_SEPARATORS)


def tool_get_datasource_schema(args: dict[str, Any]) -> str:
    """`_tool_get_datasource_schema` inside the per-request resolve-once scope, so the version this
    response reports and the one `get_cached_org` loads the model under are a single read (#364)."""
    cache_token = begin_request_cache()
    try:
        return _tool_get_datasource_schema(args)
    finally:
        end_request_cache(cache_token)


def _tool_get_datasource_schema(args: dict[str, Any]) -> str:
    """Return the semantic model for a datasource, **sized to fit the client's context**.

    **Scope is what the caller DECLARES**, and nothing inside it is hidden. `area="<name>"` narrows
    to one subject area; `dataset_names=[...]` narrows to those tables and returns their columns,
    their JOINS and the metrics that apply to them (an explicit scope is respected: never
    downgraded to a mode without columns, only shortened as `next_action` says).
    Give neither and the scope is the whole datasource. The cross-area metric bucket belongs to no
    area, so it is in scope at every tier. `query` and `metric_names` do NOT scope — they rank and
    select which metrics come back in full detail. The response echoes the `scope` it resolved.

    `mode="auto"` (default) picks verbosity by the IN-SCOPE subject-area count (full <=12, summary
    <=50, index 51+); a hard 45K-char budget on the whole reply then downgrades one rung at a time
    (full→summary→index) even for an explicit `mode="full"`, setting `truncated=true`.
    `metric_index` (name->description for every described metric in scope, the rest counted) +
    `large_tables` are always present. Plus datasource.md / USER_MEMORY.md domain context, in the
    JSON as `domain_context` (#477): whole on
    the overview, cut to the tables in scope on the `area` and table tiers (#419).
    """
    # Cleared on entry, as `execute_guarded` clears its outcome: see `_note_miss`.
    _call_misses.set(None)
    # A malformed argument is answered before anything is loaded: it is the same mistake on any
    # datasource, and repairing it first means the checks below see the shape they expect.
    args, malformed = _normalized_args(args)
    if malformed is not None:
        return malformed
    # With several datasources served, an omission is refused before it can resolve to a fallback
    # (#327); `_choose_datasource_error` names the choices.
    choices = _datasources_to_choose_from(args)
    if choices is not None:
        choose = _choose_datasource_error(_current_org_id(), served=choices)
        if choose is not None:
            return choose
    profile = _resolve_call_datasource(args)
    # Read BEFORE the model loads. A deploy landing between the two reads then pairs new content
    # with the old version, and the client's next execute_sql is refused and re-fetches; the other
    # order would pair old content with the new version and let it run (#364).
    model_version = _model_version(profile)
    try:
        org = get_cached_org(profile)
    except FileNotFoundError as e:
        # An omission and a typo deserve different answers. A caller who NAMED a datasource wants to
        # hear that that name is wrong; a caller who named none has not made a mistake yet — they are
        # mid-decision, and the useful reply is the list they were choosing from. Without this split
        # both arrived as "no such datasource: default", which reads to an administrator like the
        # customer's data has gone missing, and to a model like a reason to invent another name.
        #
        # FALSY, not `is None`, and the two must agree with `resolve_profile`'s own `if explicit:`.
        # It treats `""` as omitted and falls through to the fallback chain, so an `is None` test here
        # would send a caller who sent `"datasource": ""` down the typo branch and hand them back the
        # exact `no such datasource: default` sentence this function exists to stop. One notion of
        # "named nothing", checked the same way in both places.
        if not args.get("datasource"):
            choose = _choose_datasource_error(_current_org_id())
            if choose is not None:
                return choose
        return _unknown_datasource_error(profile, str(e))
    except ImportError:
        return json.dumps(
            {
                "error": {
                    "kind": "driver_missing",
                    "remediation": "semantic model deps not installed. Run: pip install -r "
                    "plugins/agami/scripts/semantic_model/requirements.txt",
                }
            },
            separators=REPLY_SEPARATORS,
        )

    from semantic_model import loader as L

    # A signpost's call (#477): just the entries it names, so opening one never depends on how a
    # table, group or area would resolve, and costs a few hundred characters.
    if args.get("ambiguity_names") and not any(
            args.get(k) for k in ("area", "dataset_names", "metric_names", "query", "column_groups")):
        return _ambiguities_by_name(org, profile, args["ambiguity_names"], model_version)

    requested_mode = (args.get("mode") or "auto").lower()
    scope = _resolve_scope(args)
    # Checked before the tables it would scope: with `area` misspelt every named table looks
    # misplaced, and the caller fixed its tables before learning the area was the mistake.
    if scope.area and not any(sa.name == scope.area for sa in org.subject_areas):
        # Fail loudly. "Nothing in your scope is hidden" is vacuously true of a scope that does not
        # exist, and an empty model reads to an agent as "this datasource has none" — after which
        # it invents table names. Every neighbouring surface names the miss: `get_table_context`
        # returns `{"error": "not found in scope"}` per table, `get_subject_area_bundle` raises.
        return _unknown_area_error(org, scope.area, profile)
    if scope.level == "table" and scope.area:
        # `area` + `dataset_names` is a compound declaration: these tables, in that area. It
        # VALIDATES rather than overriding the per-table lookup — overriding is what returned
        # "not found in scope" for a table outside the area while its metrics stayed advertised.
        # A table that is not in the declared area makes the two halves contradict each other, and
        # answering anyway would echo a scope the response does not have.
        #
        # Each table is looked up through the index, by identity (#258): `archive.orders` is not in
        # an area holding only `public.orders`. Rescanning the area per named table cost seconds on
        # a wide area, for a list whose length nothing bounds.
        tindex = L.build_table_index(org)
        in_area = {t: L._find_tables(org, t, scope.area, index=tindex) for t in scope.tables}
        misplaced = list(dict.fromkeys(t for t, found in in_area.items() if not found))
        if misplaced:
            names = _ModelNames.of(org)
            # A table in NO area is a typo, not a misplacement: "not in subject area X" is true of
            # it and sends the agent looking in the wrong place.
            if all(names.area_of(t) is None for t in misplaced):
                return names.unknown_tables_error(misplaced, profile)
            # Searched for exactly the names the refusal shows, so every one it names gets its
            # suggestion and nothing past the cap is searched.
            shown = sorted(misplaced)[:_SUGGESTED_MISSES]
            guesses = {t: names.table_guesses(t) for t in shown if names.area_of(t) is None}
            located = [
                f"{t!r} is in subject area {a!r}."
                if (a := names.area_of(t))
                # A wrong-kind hint says what the name IS; "in no subject area" beside it read as
                # a contradiction ("'sales' is in no subject area. 'sales' is a subject area").
                else names.table_hint(t)
                or f"{t!r} is in no subject area. {names.miss_advice(t, guesses)}".rstrip()
                for t in shown
            ]
            if len(misplaced) > _SUGGESTED_MISSES:
                located.append(f"And {len(misplaced) - _SUGGESTED_MISSES} more.")
            # A name the refusal does not show was never searched, so it is noted with no list.
            for t in misplaced:
                searched = [] if t in shown else None
                if names.area_of(t) is not None:
                    _note_miss("misplaced_table", t, searched)
                elif t in shown and names.table_hint(t):
                    # What the reply showed for it (#567): the hint, and the area's own tables.
                    _note_miss("table", t, names.area_table_guesses(t), hinted=True)
                else:
                    _note_miss("table", t, guesses.get(t, searched))
            return json.dumps(
                {
                    "error": {
                        "kind": "not_found",
                        "remediation": f"Table(s) {', '.join(sorted(misplaced)[:_SUGGESTED_MISSES])}"
                        f"{' and more' if len(misplaced) > _SUGGESTED_MISSES else ''} are not in subject area "
                        f"{scope.area!r}. {' '.join(located)} Drop `area` to scope by table alone, "
                        f"or name tables from that area.",
                    }
                },
                separators=REPLY_SEPARATORS,
            )
    # Never-hide, within the scope the caller DECLARED. `metric_index` and the full `metrics`
    # block are both projected from this one set, so they cannot disagree about what is in scope.
    metrics = _scoped_metrics(org, _all_metrics(org), scope)
    engine = _engine_of(org)

    # `query` ranks and `metric_names` selects WHICH in-scope metrics come back in full detail.
    # Resolved once, for every tier: they meant nothing on the table branch before, so the same
    # argument narrowed the detail block at area scope and was silently dropped one tier down.
    # Neither narrows the SCOPE — `metric_index` still lists every described metric in it, and
    # counts the rest.
    explicit = [n for n in (args.get("metric_names") or []) if n in metrics]
    matched = list(dict.fromkeys(explicit + _match_metrics(args.get("query"), metrics)))
    selected = matched or list(metrics)
    # A name that selected nothing used to vanish without a word, so the agent read the detail it
    # got back as the metric it asked for.
    missed = list(
        dict.fromkeys(str(n) for n in (args.get("metric_names") or []) if n not in metrics)
    )
    unknown_metrics = None
    names: _ModelNames | None = None  # built on the first miss, then shared by the table branch
    if missed:
        names = _ModelNames.of(org)
        unknown_metrics = [
            names.unknown_metric(n, metrics) if i < _SUGGESTED_MISSES else {"name": n}
            for i, n in enumerate(missed)
        ]

    # Read before the response is built, so the stored-example pointer is inside the JSON the size
    # budget below measures — every piece still on ONE DB connection (see _context_sources).
    org_md_raw, user_md_raw, record, company_md, example_count = _context_sources(
        profile, _current_org_id()
    )
    # A pointer, never the examples (#301). Counted datasource-wide whatever `area` scoped this call:
    # an area-scoped count would hide exactly the other areas' examples an `area` filter drops.
    pointer = {"stored": example_count, "next": _EXAMPLES_REMINDER} if example_count else None
    # A POINTER to what this engine rejects, never the rules themselves (#405). They describe the
    # ENGINE, which does not vary with the scope being asked about — so the same ~1,750 chars rode
    # every tier and were re-sent on each call of a multi-call question. `list_datasources` carries
    # them now, and this says where, for a client that reached here without making that call.
    #
    # Same shape as the examples pointer beside it, and for the same reason: a block that is
    # identical on every response is a thing to name, not to repeat.
    dialect = {"engine": engine, "rules_from": "list_datasources"} if engine else None

    # What every reply ends with, whatever its tier; measured with it.
    # The boundary the never-hide guarantee is relative to. A guarantee stated against a scope is
    # only honest if the reader can see which scope they got.
    tail: dict[str, Any] = {"scope": {"level": scope.level, "area": scope.area, "tables": list(scope.tables)}}
    # What execute_sql must be sent back on a hosted deployment (#364).
    tail["model_version"] = model_version
    # Measured but never shed: dropping it would be the silent drop it exists to end.
    if unknown_metrics:
        tail["unknown_metric_names"] = unknown_metrics

    # The prose rides INSIDE the JSON, as `domain_context` (#477): it used to follow the object as
    # text, which a client's JSON parser rejects ("Extra data"), so a reply offloaded to a file
    # couldn't be read back as one document.
    # Built before the tiers below, because it is part of the size they have to fit.
    parts: list[str] = []
    # Domain context = the human's datasource.md narrative + the model-DERIVED summary
    # (subject areas, conventions, decoded glossary) assembled fresh from the structured model.
    # Source (datasource.md / USER_MEMORY.md text) comes from the DB under the DB backend, files
    # otherwise — so a DB-only deploy reads no files at runtime.
    from semantic_model import org_draft as _OD

    # Two-level context: the shared COMPANY block from the deployment record + this datasource's own
    # narrative + derived summary. All the text is read on ONE DB connection (see _context_sources). No
    # record ⇒ compose_org_context degrades to the single-level output, so a deployment without a record
    # is unaffected.
    # Below the overview, the domain context is cut to what the call in hand needs (#419). It used
    # to be the same ~25K characters on every tier, a third of everything a run of real questions
    # received, and a question makes several schema calls. What stays on every tier is the
    # narrative (`datasource.md`): its rules change answers, and a conversation can reach SQL
    # without ever making the overview call, so it cannot depend on the client having seen it.
    # What is cut is decided by the arguments alone, never by a guess about what the client
    # already holds: the subject-area listing, which only the overview needs, and the datasource
    # glossary entries that name none of the tables in scope. The company glossary stays whole:
    # its terms are business vocabulary, not table names. The pointer says where the rest is.
    scoped = _scope_tables(org, scope)
    domain_context = _OD.compose_org_context(
        record,
        [org],
        company_narrative=company_md,
        source_narratives=[org_md_raw],
        # Never the area list: the overview's JSON carries it as `subject_areas`, and a scoped call
        # doesn't need it. Counts, the narrative and the glossary are duplicated nowhere.
        with_area_list=False,
        glossary_tables=scoped,
    )
    if domain_context:
        parts.append(f"## Domain context\n{domain_context}")
        if scoped is not None:
            parts.append(
                "\nThis is the domain context for the tables in scope. Glossary terms for other "
                "tables and the subject-area list come with `get_datasource_schema` called "
                "without `area` or `dataset_names`."
            )
    user_mem = _distill_for_llm(user_md_raw)
    if user_mem:
        parts.append(f"\n## USER_MEMORY.md (cross-database preferences)\n{user_mem}")
    if parts:
        tail["domain_context"] = "\n".join(parts).strip()

    def fits(reply: dict[str, Any]) -> bool:
        sent = json.dumps({**reply, **tail}, separators=REPLY_SEPARATORS, default=str)
        return len(sent) <= _SCHEMA_CHAR_BUDGET

    if scope.level == "table":
        # Explicit table scope — full detail for the named tables, shortened only by
        # `_shorten_table_reply` once it would not arrive. Build the
        # O(1) name→table index so this resolves each table by lookup, not a per-table rescan
        # (scalability-audit finding P12).
        tindex = L.build_table_index(org)
        wanted = list(scope.tables)
        if scope.area:
            # The declared area's own copy of each name, so a bare `orders` in `sales` returns that
            # area's table and not every schema's (#258). Misplaced names were refused above.
            wanted = list(dict.fromkeys(
                L.display_name(org, t, index=tindex)
                for n in scope.tables for t in L._find_tables(org, n, scope.area, index=tindex)))
        ctx = _table_contexts(org, wanted, L, index=tindex)
        # The loader's own verdict on each name, so "unknown" means exactly what it failed to find.
        missing = [n for n, t in ctx["tables"].items() if isinstance(t, dict) and "error" in t]
        if missing:
            names = names or _ModelNames.of(org)
            # Only a name the model does not define is a typo. One it DOES define, qualified with a
            # schema it is not declared in (#258), is told the spellings that resolve instead.
            unknown = [n for n in missing if names.area_of(n) is None]
            if unknown and len(unknown) == len(ctx["tables"]):
                # Same rule as an unknown `area`: a scope that does not exist is refused, never
                # answered as an empty model the agent would read as "this datasource has none".
                return names.unknown_tables_error(unknown, profile)
            for n in missing:
                if names.area_of(n) is not None:
                    ctx["tables"][n] = names.unresolvable_entry(n)
            for n in unknown[:_SUGGESTED_MISSES]:
                ctx["tables"][n] = names.unknown_table_entry(n)
            # Every unknown name, past the suggestion cap too, with whatever its entry offered. Past
            # the cap nothing was searched, so those are noted with no list.
            for i, n in enumerate(unknown):
                searched = (
                    ctx["tables"][n].get("did_you_mean", []) if i < _SUGGESTED_MISSES else None
                )
                hinted = i < _SUGGESTED_MISSES and "hint" in ctx["tables"][n]
                _note_miss("table", n, searched, hinted=hinted)
        requested = {_bare_name(n) for n in ctx["tables"]} | set(ctx["tables"])
        schemas = {n: t.get("schema") for n, t in ctx["tables"].items() if isinstance(t, dict)}
        kept_joins, other_joins = _compact_other_joins(ctx["relationships"], requested, schemas)
        result: dict[str, Any] = {
            "datasource": profile,
            "organization": org.description or None,
            "mode": "full",
            "requested_mode": requested_mode,
            "tables": ctx["tables"],
            # The two blocks this call used to compute and throw away. Without them the call whose
            # whole purpose is per-table detail returned columns and no way to join them — while
            # this tool's own description promised both. `relationships` carries every edge
            # between two requested tables in full; edges to other tables travel compactly under
            # `joins_to_other_tables` (#477). `metrics` is re-projected
            # through `_metric_full` rather than shipped raw, because the loader's dump carries the
            # whole per-dialect `bindings` dict and this surface sends one engine's binding.
            # Joins to tables the caller didn't request travel compactly (#477).
            "relationships": kept_joins,
            "metrics": [_metric_full(metrics[n][0], metrics[n][1], engine, n) for n in selected],
            **_metric_index_fields(metrics),
            "large_tables": _large_tables(org),
        }
        if other_joins:
            result["joins_to_other_tables"] = other_joins
        _group_wide_columns(result, org, args.get("column_groups") or [])
        _add_ambiguities(result, org, scope, metrics, args.get("ambiguity_names"))
        # `subject_areas` and `cross_area_relationships` are deliberately absent here, as they
        # always have been: a caller that named its tables is not asking for the area map, and
        # `relationships` above answers "how do I join these" better than the org-level edge list,
        # which carries only endpoints.
        if pointer:
            result["prompt_examples"] = pointer
        if dialect:
            result["dialect"] = dialect
        _shorten_table_reply(result, fits)
    else:
        # Sized by the areas IN SCOPE, not by the whole datasource. The ladder and the budget are
        # unchanged (both out of this spec's scope); what changes is the count fed to the selector,
        # because a one-area response on a sixty-area model is a small payload and starting it at
        # `index` — which lists no tables at all — narrows the content while defeating the point.
        in_scope_areas = sum(
            1 for sa in org.subject_areas if scope.level == "datasource" or sa.name == scope.area
        )
        # `mode` was validated on entry, so this is always a rung of the ladder.
        mode = _auto_mode_for(in_scope_areas) if requested_mode == "auto" else requested_mode
        # Only full mode assembles the per-table `tables` block (the sole index consumer), and the
        # loop only ever DOWNGRADES from full — so build the index iff we start at full, else a
        # wide model that starts in `mode="index"` (the case this optimizes) would pay a wasted
        # O(tables) index build it never uses.
        index = L.build_table_index(org) if mode == "full" else None
        truncated = metrics_shed = False
        while True:
            result = _schema_payload(org, profile, mode, matched, metrics, L, scope, index=index,
                                     ambiguity_names=args.get("ambiguity_names"))
            if pointer:
                result["prompt_examples"] = pointer
            if dialect:
                result["dialect"] = dialect
            if fits(result):
                break
            nxt = _SCHEMA_MODE_DOWNGRADE[mode]
            if nxt is None:
                # At the floor (index) and STILL over budget — the inline `metrics` (full detail
                # for matched/all metrics) is the remaining bulk. Shed it; `metric_index` still
                # lists every described metric and counts the rest, so nothing is hidden silently —
                # the client requests specifics via `metric_names`, or by opening a table. Flag
                # truncated so the overflow is never silent (C1/C3).
                truncated = True
                if result.get("metrics"):
                    result["metrics"] = []
                    metrics_shed = True
                break
            mode, truncated = nxt, True
        result["requested_mode"] = requested_mode
        if truncated:
            result["truncated"] = True
            if mode == "index" and scope.level == "area":
                # The caller asked what the area holds and got a count for size. Its tables' names
                # are what the advice below needs, so they come back unless even they don't fit.
                by_name = index or L.build_table_index(org)
                # A model can hold two areas of one name, and the reply lists both.
                areas = [sa for sa in org.subject_areas if sa.name == scope.area]
                for sa, entry in zip(areas, result["subject_areas"]):
                    entry["tables"] = [{"name": L.display_name(org, t, index=by_name)}
                                       for t in sa.tables_defined]
                    if not fits(result):
                        del entry["tables"]
            result["next_action"] = (
                "Response was downgraded to fit the context budget. Request specific tables via "
                "`dataset_names`"
                # With the metrics left out for size, a `query` would only be answered the same way.
                + (", which also returns their metrics." if metrics_shed
                   else " or focus metrics with `query`.")
            )

    if unknown_metrics:
        # Noted here, where the reply reports them, and not before: the table branch above can still
        # refuse, and that refusal carries no metric names for the row to claim.
        for i, entry in enumerate(unknown_metrics):
            searched = entry.get("did_you_mean", []) if i < _SUGGESTED_MISSES else None
            _note_miss("metric", entry["name"], searched)
    result.update(tail)
    return json.dumps(result, separators=REPLY_SEPARATORS, default=str)


def _scope_tables(org, scope: Scope) -> "frozenset[str] | None":
    """The tables a scoped reply's glossary is narrowed to, or None for the whole datasource.

    An area means every table it holds, defined there or referenced from another area — the same
    set its reply can describe. A table tier keeps only the names the model has: a mixed list still
    gets a reply, and an unknown name that happens to be a common word would otherwise match most
    of the glossary. Names are bare, because that is how a glossary term writes a table."""
    # Only tables the served model defines. A rejected definition is dropped by the loader while
    # the `TableRef`s naming it are kept, so a reference alone does not mean the table is live.
    known = {t.name.rsplit(".", 1)[-1] for sa in org.subject_areas for t in sa.tables_defined}
    if scope.level == "table":
        # `dataset_names` keeps a schema qualifier now (#258); a glossary term names the bare table.
        return frozenset(_bare_name(t) for t in scope.tables) & known
    if scope.level == "area":
        sa = org.subject_area(scope.area)
        if sa is None:
            return frozenset()
        names = [t.name for t in sa.tables_defined] + [r.table for r in sa.tables]
        return frozenset(n.rsplit(".", 1)[-1] for n in names) & known
    return None


def _unknown_example_area(area: Any, profile: str) -> "str | None":
    """The refusal for an `area` the datasource's model does not have, or None.

    An unknown area used to answer as if it were real and empty: served, `area = ? OR area IS NULL`
    returned only the cross-area examples; locally, the "no examples" note. Either reads to an
    agent as "this area has none" — the wrong lesson, and a reason to write SQL without them.

    Checked against the model, since that is what defines the areas; an area with no examples is
    real and still answers empty. Where the model does not load, for any reason, the old behaviour
    stands: there is nothing to say the name is wrong against.
    """
    if not (isinstance(area, str) and area.strip()):
        return None
    try:
        org = get_cached_org(profile)
    except Exception:
        # Any load failure, not only a missing model: this tool never loaded the model before,
        # and a check that only advises must not turn a broken model into a failed examples call.
        # `get_datasource_schema` is where a broken model is reported.
        return None
    if any(sa.name == area.strip() for sa in org.subject_areas):
        return None
    return _unknown_area_error(org, area.strip(), profile)


def tool_get_prompt_examples(args: dict[str, Any]) -> str:
    """Ask Agami `get_prompt_examples`: the few-shot library.

    DB serving (hosted, AGAMI_DB_URL set): scope to the datasource, rank by word-overlap on
    `query`, and cap to `top_k` within a char budget — so a large library (e.g. accumulated
    corrections) never floods the context. Local serving (files): the same ranking, cap and reply
    shape over the curated examples.yaml files (`_rank_local_examples`).
    """
    # Cleared on entry, as `execute_guarded` clears its outcome: see `_note_miss`.
    _call_misses.set(None)
    # The same shape repair and refusal as `get_datasource_schema`: an `area` sent as a list was
    # dropped, and the caller got every area's examples while believing it had narrowed to one.
    args, malformed = _normalized_args(args, keys=("area", "metric_names"))
    if malformed is not None:
        return malformed
    # Same refusal as `get_datasource_schema` for an omission with several datasources served (#327):
    # examples from a guessed datasource would teach SQL for the wrong one.
    choices = _datasources_to_choose_from(args)
    if choices is not None:
        choose = _choose_datasource_error(_current_org_id(), served=choices)
        if choose is not None:
            return choose
    profile = _resolve_call_datasource(args)
    unknown_area = _unknown_example_area(args.get("area"), profile)
    if unknown_area is not None:
        return unknown_area

    from store import Store

    store = Store.from_env()
    if store is not None:
        from model_store import select_examples

        # Before the examples are read, for the reason `get_datasource_schema` gives.
        model_version = _model_version(profile)

        # honour an explicit top_k=0 (caller wants none); only default when absent/None
        top_k = args.get("top_k")
        top_k = 10 if top_k is None else int(top_k)
        try:
            examples = select_examples(
                store,
                profile,
                query=args.get("query"),
                area=args.get("area"),
                top_k=top_k,
                org_id=_current_org_id(),
                metrics=args.get("metric_names"),
            )
        finally:
            store.close()
        return json.dumps(
            {
                "datasource": profile,
                "examples": examples,
                "count": len(examples),
                # Examples are part of the versioned tree, so a changed example is a new version
                # and this is the same value get_datasource_schema reports (#364).
                "model_version": model_version,
            },
            separators=REPLY_SEPARATORS,
            default=str,
        )

    artifacts = resolve_artifacts_dir()
    ex_dir = artifacts / profile / "prompt_examples"
    # `area` narrows here too. It has to: now that the parameter is advertised on the tool schema,
    # a client sends it, and a path that globbed every area regardless would honour it on a served
    # deployment and silently ignore it on a local one — the same schema, two behaviours. The
    # served query is `area = ? OR area IS NULL`, i.e. that area PLUS the cross-area bucket; on
    # disk the bucket has no directory to live in, so the named area alone is the whole of it.
    _area = args.get("area")
    # Always a string or None here: `_normalized_args` repaired or refused every other shape.
    wanted = _area.strip() if isinstance(_area, str) else ""
    files = sorted(ex_dir.glob("*/examples.yaml")) if ex_dir.is_dir() else []
    docs: list[dict[str, Any]] = []
    if files:
        # Only when there is a library to read: the empty reply needs no YAML parser, and a bare
        # install without the model dependencies still answers it.
        try:
            from semantic_model.loader import list_prompt_examples
        except ImportError:
            return json.dumps(
                {
                    "error": {
                        "kind": "driver_missing",
                        "remediation": "semantic model deps not installed. Run: pip install -r "
                        "plugins/agami/scripts/semantic_model/requirements.txt",
                    }
                },
                separators=REPLY_SEPARATORS,
            )
        # The model's own area order first, as a deploy reads them, then any other folder; ids are
        # resolved across the whole library in that order BEFORE `area` narrows it, so a scoped call
        # and a served one keep the same copy of an id two areas share.
        listed = _model_area_order(artifacts / profile)
        files.sort(key=lambda f: (listed.index(f.parent.name) if f.parent.name in listed
                                  else len(listed), f.parent.name))
        for ex_file in files:
            area = ex_file.parent.name
            # One area's file that will not decode or parse costs that area, not the call (#236).
            try:
                found = list_prompt_examples(ex_dir.parent, area)
            except Exception as e:  # noqa: BLE001 - any unreadable file is skipped the same way
                _LOG.warning("examples for area %r unreadable: %s", area, type(e).__name__)
                continue
            docs += [
                {**e, "area": e.get("area") or area, "_dir": area} for e in found if isinstance(e, dict)
            ]
    docs = [
        {k: v for k, v in d.items() if k != "_dir"}
        for d in _with_example_ids(docs)
        if not wanted or d["_dir"] == wanted
    ]
    if not docs:
        return json.dumps(
            {
                "examples": [],
                "note": f"No examples under {ex_dir}/<area>/examples.yaml. "
                f"Corrections saved via agami-save-correction will appear here.",
            },
            separators=REPLY_SEPARATORS,
        )
    top_k = args.get("top_k")
    examples = _rank_local_examples(
        docs, query=args.get("query"), top_k=10 if top_k is None else int(top_k),
        metrics=_example_metric_tags(profile, args.get("metric_names")),
    )
    return json.dumps(
        {
            "datasource": profile,
            "examples": examples,
            "count": len(examples),
            "model_version": _model_version(profile),
        },
        separators=REPLY_SEPARATORS,
        default=str,
    )


def _example_metric_tags(profile: str, names: Any) -> Any:
    """`metric_names` resolved through the model's selectors (`models.metric_tags`); the names as
    sent when the model can't be read, so a missing model still ranks by tag."""
    if not names:
        return names
    try:
        from semantic_model.models import bounded_metric_names, metric_tags
    except Exception:  # noqa: BLE001 - no model package: nothing below can rank by tag either
        return names
    try:
        return metric_tags(names, get_cached_org(profile))
    except Exception:  # noqa: BLE001 - an unreadable model only costs the selector resolution
        return bounded_metric_names(names)


def _model_area_order(root: Path) -> list[str]:
    """The subject areas `datasource.yaml` lists, in its order, by directory name; [] when it can't be
    read (the examples are still served, alphabetically)."""
    try:
        import yaml

        doc = yaml.safe_load((root / "datasource.yaml").read_text(encoding="utf-8")) or {}
        refs = doc.get("subject_areas") or [] if isinstance(doc, dict) else []
        # A malformed entry (`2024`, `{path: null}`) is skipped, never a failure of the call.
        return [
            Path(ref if isinstance(ref, str) else str((ref or {}).get("path") or "")).name
            for ref in refs
            if isinstance(ref, (str, dict))
        ]
    except Exception:  # noqa: BLE001 - an unreadable model only costs the ordering
        return []


def _with_example_ids(docs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """`docs` with their `id`, the first of two equal ids kept: an id written into the file is kept,
    else the content-derived one, as `model_store.write_examples` stores them on a served deployment."""
    if not docs:
        return []
    from model_store import example_id

    seen: set[str] = set()
    out: list[dict[str, Any]] = []
    for d in docs:
        authored = d.get("id")
        key = str(authored) if authored not in (None, "") else example_id(d)
        if key not in seen:
            seen.add(key)
            out.append({**d, "id": key})
    return out


def _rank_local_examples(
    docs: list[dict[str, Any]], *, query: Any, top_k: int, metrics: Any = None
) -> list[dict[str, Any]]:
    """The local library ranked and capped exactly as `model_store.select_examples` ranks and caps
    the served one: by word overlap with `query`, ties in id order, at most `top_k`, within the same
    character budget, each with its content-derived `id`.

    The local path used to return every area's file verbatim, so a library of a few hundred
    examples sent tens of thousands of characters on every call whatever the question, and the
    same client got a different shape locally than served. The served path is not touched: it
    ranks rows from the store, and reusing its tokenizer, id and budget here is what keeps the
    two from drifting.
    """
    from model_store import _EXAMPLES_CHAR_BUDGET, _tokens, metric_ranked

    rows = sorted(docs, key=lambda d: d["id"])
    wanted = _tokens(query if isinstance(query, str) else None)
    if wanted:
        # `str`: a YAML question like `2024` loads as a number, and one entry must not fail the call.
        rows = sorted(
            rows, key=lambda d: len(wanted & _tokens(str(d.get("question") or ""))), reverse=True
        )
    rows = metric_ranked(rows, metrics, lambda d: d, lambda d: d.get("area"))
    out: list[dict[str, Any]] = []
    used = 0
    for doc in rows[: max(top_k, 0)]:
        size = len(json.dumps(doc, default=str))
        if out and used + size > _EXAMPLES_CHAR_BUDGET:
            break
        out.append(doc)
        used += size
    return out


def _classify_exit(code: int) -> str:
    """The `Failure.kind` for a CLI exit code — a one-line delegate to `execute_sql`, which owns the
    exit-code contract (it documents the codes and is the only place that produces them), so the tool
    edge cannot drift a second copy of the table."""
    from execute_sql import EXIT_TO_FAILURE_KIND

    return EXIT_TO_FAILURE_KIND.get(code, "other")


def _stderr_refusal(returncode: int, stderr: str | None) -> dict | None:
    """The refusal a forked executor wrote to stderr, reconstructed — or None when this exit is not
    one.

    Exit 1 is the guard's code but not exclusively the read-only guard's: the semantic-model
    branches still exit 1 after writing today's `{"error": …}` line. Keying off the `"refusal"` key
    rather than off the code alone is what lets both shapes share the exit without either being
    reinterpreted as the other.

    The payload is rebuilt through `Refusal` rather than passed along as a raw dict, so the
    contract's invariants (a known reason, a non-empty detail and remediation) are re-checked on
    THIS side of the process boundary. A child that somehow emitted a malformed refusal therefore
    falls back to the generic error path instead of being relayed as a valid one.

    `AttributeError` is in the caught set alongside `TypeError`/`ValueError` because a non-string
    field (`{"detail": 3}`) reaches `__post_init__`'s `.strip()` and raises it — a third way the same
    malformed payload can fail, and the one that would escape a fallback this docstring promises."""
    if returncode != 1:
        return None
    from guardrail import Refusal

    for line in (stderr or "").splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            payload = json.loads(line)
        except ValueError:
            continue
        if not isinstance(payload, dict) or not isinstance(payload.get("refusal"), dict):
            continue
        try:
            return asdict(Refusal(**payload["refusal"]))
        except (AttributeError, TypeError, ValueError):
            return None
    return None


def _child_failure_message(returncode: int, stderr: str | None) -> str:
    """The `Failure.message` for a forked executor that exited non-zero and did **not** write a
    structured refusal — either the child's own classified diagnostic, or a generic stand-in.

    Relayed only when BOTH hold:

      * the exit code is one of the AUTHORED configuration codes (2, 3), whose text is this
        module's own remediation; every other code the child's contract produces (4-11) is rebuilt
        from the code instead, below. Any other code — a Python-level crash exiting 1, a signal,
        a code we do not know — means the
        child never got that far, so its stderr is whatever happened to be on the way out.
      * the text carries no Python traceback. Belt and braces on the rule above, and the concrete
        thing that used to land here: before `execute_guarded` was made total, a malformed
        credentials file raised `configparser.MissingSectionHeaderError` out of the child, and the
        parent put the whole traceback — absolute filesystem paths included — into `failure.message`,
        which is a field the caller is shown.

    What is deliberately still relayed is the child's *authored* config-error text ("No warehouse
    credentials for profile […]. Set DATASOURCE_URL…"). That is the remediation a misconfigured user
    needs, and it is the same text the in-process path surfaces from `ExecutorError.msg` — the two
    paths agreeing on it is a property this slice exists to keep.

    **The sanitized band is RECONSTRUCTED, never relayed (ACE-039)**, with exact-match exceptions: a
    `syntax` failure whose line is exactly one of `sql_dialect_rules.FIX_MESSAGES` (#566), a fixed set
    built from our own rules, and a `syntax` or `other` failure whose line wholly matches one of
    `execute_sql.SQLSTATE_MESSAGE_PATTERNS` (#561, #583), our templates with a five-character code,
    so nothing else in the stream can pass. For every code whose message the child derives from
    `_ERROR_MESSAGES`, the parent can rebuild that exact sentence from the exit code alone, so relaying stderr for those codes buys nothing and carries real risk: stderr
    is a *shared* stream, and the child writes to it before the failure line. The concrete case was
    `_model_safety`'s `[agami] applied default_filters: …` notice — it put a declared row-level
    predicate, which the caller never sent, into `failure.message` on the DEFAULT transport, while
    the in-process path returned the clean sentence. (That notice is gone: ACE-042 deleted the
    injection it announced, and the `[agami] auto-corrected …` notice that replaced it as the
    example went the same way with the rewrite it announced. What still writes to the child's stderr
    is anything a library logs: both surviving diagnostic lines went too, when ACE-094 deleted the
    refusals that wrote them. The reconstruction below is not thereby unnecessary — a library
    writing to the shared stream has exactly the same reach, and it is the mechanism rather than
    any one notice that keeps the caller's answer clean. The traceback guard only ever caught the
    two `exc_info=True` sites.)
    """
    from execute_sql import (
        _AUTHORED_EXIT_CODES,
        _ERROR_MESSAGES,
        EXIT_TO_FAILURE_KIND,
        UNEXPECTED_FAILURE_MESSAGE,
    )

    text = (stderr or "").strip()
    # Rebuild rather than relay. The child produced this sentence from the kind, so the kind is all
    # the parent needs, and the child's stream never touches the caller's answer.
    kind = EXIT_TO_FAILURE_KIND.get(returncode)
    if returncode not in _AUTHORED_EXIT_CODES and kind in _ERROR_MESSAGES:
        # One exception to rebuilding, and it relays nothing the child chose freely: a dialect
        # rule's message (#566) is relayed only when a line is EXACTLY one of the messages built from
        # our own rules. The parent cannot rebuild it from the code, since only the child saw which
        # construct the database rejected; an exact match means no other byte of the stream passes.
        if kind == "syntax":
            from execute_sql import NESTED_AGGREGATE_MESSAGE, SQLSTATE_MESSAGE_PATTERNS
            from sql_dialect_rules import FIX_MESSAGES

            fixed = FIX_MESSAGES | {NESTED_AGGREGATE_MESSAGE}
            fix = next((line.strip() for line in text.splitlines() if line.strip() in fixed), None)
            if fix is not None:
                return fix
            # The same exactness for a SQLSTATE sentence (#561): a whole line built from one of our
            # templates and a five-character code, which is all the parent cannot rebuild.
            coded = next(
                (
                    line.strip()
                    for line in text.splitlines()
                    if any(p.fullmatch(line.strip()) for p in SQLSTATE_MESSAGE_PATTERNS)
                ),
                None,
            )
            if coded is not None:
                return coded
        return _ERROR_MESSAGES[kind]
    if kind == "other":
        # Rebuilt too (#583). `other` has no entry in `_ERROR_MESSAGES`, so it used to fall to the
        # relay below with the authored codes, and the caller got the child's WHOLE stderr: any line a
        # library logged before the failure line included. The child writes one of two kinds of
        # sentence for it: the generic one, rebuilt here, or a SQLSTATE sentence (#561), relayed only
        # as an exact match like the `syntax` ones above.
        from execute_sql import NESTED_AGGREGATE_MESSAGE, SQLSTATE_MESSAGE_PATTERNS

        coded = next(
            (
                line.strip()
                for line in text.splitlines()
                if line.strip() == NESTED_AGGREGATE_MESSAGE
                or any(p.fullmatch(line.strip()) for p in SQLSTATE_MESSAGE_PATTERNS)
            ),
            None,
        )
        if coded is not None:
            return coded
        if text and text != UNEXPECTED_FAILURE_MESSAGE:
            _LOG.error("forked executor exited %s (other); raw stderr: %s", returncode, text)
        return UNEXPECTED_FAILURE_MESSAGE
    classified = returncode in EXIT_TO_FAILURE_KIND
    # `Traceback (most recent call last):` is the stable header of every Python traceback, and a
    # `  File "…", line N` frame is the line that carries the absolute path. Either one is enough.
    has_traceback = "Traceback (most recent call last):" in text or '\n  File "' in f"\n{text}"
    if text and classified and not has_traceback:
        return text
    if text:
        # Not for the caller, but not lost either: the raw stream is exactly what an operator needs
        # to debug a child that died in a way it could not classify.
        _LOG.error(
            "forked executor exited %s with no relayable diagnostic; raw stderr: %s",
            returncode,
            text,
        )
    return UNEXPECTED_FAILURE_MESSAGE


# The composition-root executor (AH-012). ``None`` (the default) means "fork the execute_sql
# subprocess" — the byte-identical local/single-user path. A consumer injects a ``ports.Executor``
# via ``create_app(adapters=…)`` to run execution IN-PROCESS behind the same guard (no fork, native
# rows). Process-global on purpose: the executor is a composition-root singleton, not per-request.
_INJECTED_EXECUTOR: Any | None = None


def set_injected_executor(executor: Any | None) -> None:
    """Register (or clear) the composition-root executor. Called once by ``mcp_http.create_app`` from
    ``adapters.executor``; ``None`` keeps the default subprocess path. Validates the shape at
    registration so a malformed adapter fails fast at app construction, not as an ``AttributeError``
    at query time."""
    global _INJECTED_EXECUTOR
    if executor is not None:
        import ports

        if not isinstance(executor, ports.Executor):  # runtime_checkable: has execute(...)
            raise TypeError(
                "injected executor must satisfy ports.Executor "
                "(an execute(vetted_sql, creds, *, profile) method)"
            )
    _INJECTED_EXECUTOR = executor


# The composition-root statement-limits provider (#329). ``None`` (the default) means every
# organisation gets the deployment's own `AGAMI_SQL_MAX_ROWS` / `AGAMI_SQL_TIMEOUT_S`. Core stores no
# per-organisation setting; the consumer that owns the admin screen and its storage registers a
# callable here, and core only asks it. Process-global for the reason `_INJECTED_EXECUTOR` is: the
# provider is a composition-root singleton, while the ANSWER it gives is per-request.
_STATEMENT_LIMITS_PROVIDER: Callable[[str], Mapping[str, Any] | None] | None = None

# The two keys a provider may answer, and the only two read from its mapping — anything else it
# returns is ignored rather than rejected, so a consumer can carry its own bookkeeping in the row.
_STATEMENT_LIMIT_KEYS = ("max_rows", "timeout_s")


def set_statement_limits_provider(
    provider: Callable[[str], Mapping[str, Any] | None] | None,
) -> None:
    """Register (or clear) the per-organisation statement-limits provider.

    ``provider(org_id)`` returns ``{"max_rows": int | None, "timeout_s": int | None}`` or ``None``. A
    missing key, a ``None``, or a ``None`` result means "this organisation has no limit of its own" and
    the deployment's environment value applies. There is no policy ceiling, only what the engines can
    represent: either number may be any positive whole number except a row cap of ``2**31 - 1`` or
    more and a timeout over 604,800 seconds, which fall back like any other unusable value (see
    ``statement_limit_is_usable``). Called by ``mcp_http.create_app`` from
    ``adapters.statement_limits``; an embedder with no HTTP app may call it directly."""
    global _STATEMENT_LIMITS_PROVIDER
    if provider is not None and not callable(provider):
        # Fail at registration, like `set_injected_executor`: a malformed adapter should stop the app
        # being built, not surface as a warning on every statement.
        raise TypeError("statement limits provider must be callable: (org_id) -> mapping | None")
    _STATEMENT_LIMITS_PROVIDER = provider


def statement_limit_is_usable(key: str, value: Any) -> bool:
    """Whether ``value`` is a limit the executor would enforce for ``key`` (``max_rows`` or
    ``timeout_s``) — the rule the provider's values are held to, exposed so a settings screen can refuse
    at save time what the executor would otherwise decline, with a warning, on every statement.

    A positive ``int``, and not a ``bool``: ``True`` reaching the row cap as ``1`` is a storage bug that
    would look like a setting. There is no ceiling (#329), but a number the engines cannot represent is
    not a setting either: a timeout over seven days (``execute_sql._timeout_is_representable``) and a
    row cap whose ``cap + 1`` fetch overflows a 32-bit count (``execute_sql._row_cap_is_representable``).
    The environment values are held to the same checks. An unknown ``key`` raises ``ValueError``: that
    is the caller's bug, not a value to decline."""
    if key not in _STATEMENT_LIMIT_KEYS:
        raise ValueError(f"unknown statement limit {key!r}; expected one of {_STATEMENT_LIMIT_KEYS}")
    if not isinstance(value, int) or isinstance(value, bool) or value <= 0:
        return False
    if key == "timeout_s":
        from execute_sql import _timeout_is_representable

        return _timeout_is_representable(value)
    from execute_sql import _row_cap_is_representable

    return _row_cap_is_representable(value)


def _provider_limit(org_id: str, key: str, value: Any) -> int | None:
    """One provider value, validated by `statement_limit_is_usable`, or ``None`` to fall back to the
    deployment.

    Anything unusable is logged at warning and declined — never raised: this runs at the entry of every
    statement and while tools are listed, and one organisation's bad row must cost that organisation its
    override, not everybody their query."""
    if value is None:
        return None
    if statement_limit_is_usable(key, value):
        return value
    _LOG.warning(
        "statement limits provider returned %s=%r for org %s, which is not a usable positive whole "
        "number; using the deployment value.",
        key,
        value,
        org_id,
    )
    return None


def _effective_statement_limits(org_id: str | None) -> tuple[int, int]:
    """(row cap, timeout seconds) for ``org_id`` (the current request's when None): the provider's
    value where it gave a usable one, the deployment's environment value everywhere else.

    The organisation is looked up only when a provider is registered. Without one the answer cannot
    depend on it, and the registry renders the limits sentence at import, where resolving an org would
    read configuration files for a number that is not going to be used."""
    from execute_sql import _row_cap_from_env, _timeout_s_from_env

    limits = {"max_rows": _row_cap_from_env(), "timeout_s": _timeout_s_from_env()}
    provider = _STATEMENT_LIMITS_PROVIDER
    if provider is None:
        return limits["max_rows"], limits["timeout_s"]
    org_id = org_id or _current_org_id()
    try:
        supplied = provider(org_id)
        if supplied is not None and not isinstance(supplied, Mapping):
            _LOG.warning(
                "statement limits provider returned %r for org %s, not a mapping; using the "
                "deployment values.",
                type(supplied).__name__,
                org_id,
            )
            supplied = None
        # Read INSIDE the guard, and read once. Any `Mapping` is allowed, so a lazy or custom one can
        # run the consumer's code on `get` just as the call itself does — and a raise there is the
        # provider failing, not a bug of ours to let escape the resolver. `is not None` rather than
        # truthiness, so its `__bool__`/`__len__` is never asked either.
        values = (
            {key: supplied.get(key) for key in _STATEMENT_LIMIT_KEYS} if supplied is not None else {}
        )
    except Exception:
        # The provider is the consumer's code, usually a database read. Failing it must not fail the
        # statement: the deployment's own limits are a safe, known answer, and the log carries why.
        _LOG.warning(
            "statement limits provider failed for org %s; using the deployment values.",
            org_id,
            exc_info=True,
        )
        values = {}
    for key in _STATEMENT_LIMIT_KEYS:
        value = _provider_limit(org_id, key, values.get(key))
        if value is not None:
            limits[key] = value
    return limits["max_rows"], limits["timeout_s"]


def has_statement_limits_provider() -> bool:
    """Whether a provider is registered — so a caller can skip work that only a provider makes
    necessary (the HTTP server's thread hop when listing tools)."""
    return _STATEMENT_LIMITS_PROVIDER is not None


@contextlib.contextmanager
def pinned_statement_limits(org_id: str | None = None) -> Iterator[tuple[int, int]]:
    """Resolve an organisation's effective limits ONCE and hold them for the enclosed block.

    ``tool_execute_sql`` opens this around every call; an embedder calling
    ``execute_sql.execute_guarded`` directly (an evaluation run, say) opens it itself to get the same
    organisation's limits rather than the deployment's. ``org_id`` defaults to the current request's.
    Reset in a ``finally``, because a worker thread serves one organisation after another and a pin
    that outlived its call would hand the next one these limits."""
    import execute_sql

    max_rows, timeout_s = _effective_statement_limits(org_id)
    token = execute_sql._pin_statement_limits(max_rows, timeout_s)
    try:
        yield max_rows, timeout_s
    finally:
        execute_sql._statement_limits.reset(token)


def _finalize_execution(
    columns: list,
    data_rows: list,
    *,
    profile: str,
    sql: str,
    execution_ms: int,
) -> str:
    """Shape a successful result (units + exact-render markdown) and return the result JSON. Shared
    by both execution paths — the subprocess fork and the in-process executor — so a successful query
    returns the identical payload whichever ran it.

    This is the **`ok` payload only**, and it is frozen: `_emit` merges `status`, `receipt` and
    `audit_id` onto what this returns and is the only thing that serializes a tool response. It no
    longer builds a receipt of its own. It used to nest one here — the flat assembler output, under
    `data.receipt` — beside the Envelope's typed `guardrail.Receipt`, so one answer carried two
    descriptions of itself that were free to disagree and only the nested one reached an `ok`
    caller. There is one receipt now, it hangs off the Envelope, and `_emit` puts it on all three
    statuses.

    It no longer writes the audit row either. This function only ever runs on success, so hanging the
    write here is precisely why a refusal left no trace; the write moved to `_emit`, which every
    outcome passes through. Shaping a payload and recording an execution were two jobs in one place —
    and the `args` parameter went with the write, since the tool arguments were only ever read for
    the log."""
    # Deterministic, exact rendering — so the numbers a user verifies don't depend on
    # how the host LLM chooses to format them. `markdown` is the table to display
    # verbatim; `rows` stays raw (exact CSV values) for charting / programmatic use.
    unit_map = _resolve_units(profile, sql)
    try:
        from semantic_model import units  # stdlib-only; safe even without model deps

        # Readable headers in the table a person sees (launch review D-A); `columns` below keeps
        # the raw aliases, which is what anything reading the rows by name needs.
        markdown = units.format_table(
            columns, data_rows, unit_map, _resolve_labels(profile, sql), humanize_headers=True
        )
    except Exception:
        markdown = None

    result = {
        "columns": columns,
        "rows": data_rows,
        "row_count": len(data_rows),
        "units": unit_map,
        "markdown": markdown,  # exact, full numbers (currency symbol + grouping) — render as-is
        "sql": sql,
        "execution_ms": execution_ms,
    }
    return json.dumps(result, separators=REPLY_SEPARATORS, default=str)


def _envelope(
    status: str,
    *,
    receipt: Receipt,
    data: Any | None = None,
    refusal: Refusal | None = None,
    failure: Failure | None = None,
) -> Envelope:
    """The ONE place the tool edge constructs an `Envelope`, and the one place it mints an
    `audit_id`.

    `receipt` is MANDATORY, which is what actually delivers the property this docstring used to
    claim: an outcome with no receipt to hand must return one that SAYS so, rather than the
    empty-and-silent default a consumer would read as "checked, found nothing". Every call site
    already passes one, so the fallback was unreachable — and its reason named the wrong cause for
    most of the outcomes that could have reached it.

    The execution chokepoint (`execute_sql.execute_guarded`) mints its own for everything that
    reaches it; this covers the outcomes that never do — a malformed argument, the read-only
    fast-fail, the subprocess supervisor timeout, and the fork path, whose child's id is
    deliberately not on the wire. The id minted here is the one that gets RECORDED: `_emit` — the
    single consumer of what this returns — writes it as `query_executions.id`, so the id a caller
    reads back off the answer is the primary key of its own audit row."""
    return Envelope(
        status=status,
        data=data,
        refusal=refusal,
        failure=failure,
        receipt=receipt,
        audit_id=uuid.uuid4().hex,
    )


def _declared_elsewhere(names: list[str], profile: str) -> dict[str, list[str]]:
    """`{name: [datasource, ...]}` — the OTHER datasources of the caller's organization that declare
    each name (#327). Empty when there is no store to ask. Scoped to the caller's org by the query."""
    from store import Store

    store = Store.from_env()
    if store is None:
        return {}
    try:
        from model_store import datasources_declaring

        found = datasources_declaring(store, names, org_id=_current_org_id())
    finally:
        store.close()
    others = {name: [ds for ds in homes if ds != profile] for name, homes in found.items()}
    return {name: homes for name, homes in others.items() if homes}


def _point_to_declaring_datasource(env: Envelope, sql: str | None, profile: str | None) -> Envelope:
    """A table-scope refusal whose tables are declared in another of the organization's datasources,
    with advice that says which (#327). Any other envelope comes back unchanged — the same object.

    The gate sees one datasource's model, so "not declared here" is all it can say, and its advice was
    to add the table to the model: wrong when the table is declared, just in another datasource, and a
    client cannot add tables anyway. Only the REMEDIATION changes; the rule, reason and detail stay the
    gate's own. The table names come from the same parse the gates use (`build_guard_context`), never a
    second parser. Best-effort by design: any failure to look keeps the gate's refusal as it was,
    because a hint must never be the thing that breaks a refusal."""
    from guardrail import RULE_TABLE_SCOPE

    refusal = env.refusal
    if env.status != "refused" or refusal is None or refusal.rule != RULE_TABLE_SCOPE:
        return env
    if not sql or not profile:
        return env
    try:
        from semantic_model import runtime as RT

        org = get_cached_org(profile)
        ctx = RT.build_guard_context(sql, org)
        tree = getattr(ctx, "tree", None)
        if tree is None:
            return env
        from semantic_model.models import table_key

        # By schema and name, not bare name (#258): `staging.orders` is not declared because
        # `sales.orders` is, and the hint must look for the table the statement named.
        keys = {table_key(t.name, t.schema_name)
                for sa in org.subject_areas for t in sa.tables_defined}
        ctes = {name.lower() for name in RT._cte_names(tree)}
        referenced = {ref.written.lower() for ref in RT._table_references(tree)
                      if ref.bare and ref.written.lower() not in ctes}

        def _declared(written: str) -> bool:
            schema, bare = table_key(written)
            return any(k[1] == bare and (not schema or k[0] == schema) for k in keys)

        undeclared = sorted(w for w in referenced if not _declared(w))
        if not undeclared:
            return env
        # Every referenced table, not only the undeclared ones: a datasource is only worth naming if it
        # declares the WHOLE statement, or the retry is refused again on the tables declared here.
        homes = _declared_elsewhere(sorted(referenced), profile)
        echo = RT._echo_identifiers
    except Exception:  # noqa: BLE001 - a hint that cannot be computed leaves the refusal as it was
        return env
    if not all(homes.get(name) for name in undeclared):
        return env  # at least one table is declared nowhere: the gate's own advice is the right one
    # Caller-written names go through the gate's own echo bound — capped in count, shortened, and
    # stripped to an identifier's alphabet — because refusal text reads to the caller as server-authored.
    listed = echo(undeclared)
    targets = set.intersection(*(set(homes.get(name, [])) for name in sorted(referenced)))
    if len(targets) == 1:
        (target,) = targets
        remediation = (
            f"The tables in this statement ({echo(sorted(referenced))}) are all declared in "
            f"datasource `{target}`, not `{profile}`. Read its schema and run the query with "
            f"`datasource` set to `{target}`."
        )
    elif targets:
        remediation = (
            f"The tables in this statement are all declared in datasources "
            f"{', '.join(f'`{d}`' for d in sorted(targets))}, not `{profile}`. Run the query with "
            f"`datasource` set to the one this question is about."
        )
    else:
        where = "; ".join(f"{echo([name])} in {', '.join(homes[name])}" for name in undeclared)
        verb = "is" if len(undeclared) == 1 else "are"
        remediation = (
            f"{listed} {verb} not in `{profile}`, and the tables this statement joins live in "
            f"different datasources ({where}); one statement cannot join across datasources. Query "
            f"each datasource separately."
        )
    from dataclasses import replace as _replace

    return _replace(env, refusal=_replace(refusal, remediation=remediation))


# Which surface the in-flight call came through, for the refusal log line: `mcp_http` sets "mcp" for
# a /mcp request. Unset means some other caller — a consumer running the tools in-process (a web
# chat, say) can set its own name here.
_call_surface_ctx: ContextVar[str | None] = ContextVar("agami_call_surface", default=None)

# The rules whose `detail` names what the statement reached for, echoed from the caller's own SQL
# and already sanitized and capped by the gate (`runtime._echo_identifiers`).
_RULES_NAMING_AN_IDENTIFIER = frozenset({"column_scope", "table_scope"})


def _refusal_offending(refusal: Any) -> str | None:
    """The table(s) or column(s) a scope refusal names, or None for every other rule.

    Taken from the detail's first sentence — `query references column(s) not in the semantic
    model: a.x, b.y — only …` — so it carries the caller's own identifiers and nothing the model
    declares."""
    if refusal.rule not in _RULES_NAMING_AN_IDENTIFIER:
        return None
    _, sep, rest = refusal.detail.partition(": ")
    if not sep:
        return None
    return rest.split(" — ", 1)[0][:LOG_DATASOURCE_MAX_CHARS] or None


def _sql_fingerprint(sql: str | None) -> str:
    """A short SHA-256 prefix of the statement: enough to tell whether two refusals are the same SQL
    and to find it in the audit row, without the statement itself reaching the log."""
    if not sql:
        return "-"
    return hashlib.sha256(sql.encode("utf-8", "replace")).hexdigest()[:12]


def _log_refusal(env: Envelope, profile: str | None, sql: str | None = None) -> None:
    """One server-log line per refused statement, beside the audit rows `_record_execution` writes.

    The audit rows are the record; this is what an operator watching the server's own log sees
    without a database prompt — and for `audit_unavailable`, which writes no row by construction, it
    is the only trace. Every path reaches here through `_emit`, so one call covers both transports and
    both execution paths.

    **Value-free, by the same contract as the refusal itself, and narrower.** The rule and the
    identifiers that join this line to its row — never the statement, never `detail` (it echoes
    identifiers the caller sent), never the caller's identity (the row carries that; a log sink is
    usually read more widely). Not the reason either: it is one of three coarse categories, and
    `undetermined` — correct for a call stopped before any check — reads in a log as "unknown cause"
    beside a rule that names the cause exactly. WARNING, because the served entrypoint configures no logging and
    Python's fallback handler prints WARNING and above only: at INFO a self-hosted server would drop
    it.

    `datasource` is the one caller-written field, and a read-only refusal is reached before anything
    checks that the name exists — so it is cut to a bound and written as a repr. Bare, a newline in it
    started a second line of exactly this shape, naming whatever rule and organization the caller
    chose.

    Launch review (Part 2) added three fields: the surface the call came through, the identifiers a
    scope refusal names (the caller's own, already echoed back to it in `detail`, bounded and as a
    repr), and a SHA-256 prefix of the statement — never the statement."""
    if env.status != "refused" or env.refusal is None:
        return
    _LOG.warning(
        "execute_sql refused: rule=%s datasource=%r org_id=%s audit_id=%s surface=%s "
        "offending=%r sql_sha256=%s",
        env.refusal.rule,
        (profile or "")[:LOG_DATASOURCE_MAX_CHARS],
        _current_org_id(),
        env.audit_id or "-",
        _call_surface_ctx.get() or "-",
        _refusal_offending(env.refusal),
        _sql_fingerprint(sql),
    )


# How much of a caller's `datasource` a refusal's log line keeps. Far above any real name; a cut
# means the name was not one.
#
# **The audit row is bounded by the same number** (#370). It used to be the line this comment
# pointed at for the whole value — "the audit row is where the whole call is recorded" — which was
# true and was also the hole: `datasource` is caller-written text that reaches `_record_execution`
# before anything checks it names a served datasource, so an arbitrarily long string was stored
# once per call. The statement beside it has always been capped (`AUDIT_SQL_MAX_CHARS`); this
# column was simply missed. One constant for both, so the log line and the row cannot disagree
# about what was sent.
LOG_DATASOURCE_MAX_CHARS = 200


def _emit(
    env: Envelope,
    *,
    sql: str | None,
    execution_ms: int | None,
    profile: str | None = None,
    args: dict[str, Any] | None = None,
) -> str:
    """Serialize ONE `Envelope` to the tool-edge JSON — the single serializer `tool_execute_sql`
    returns through, whichever path produced the Envelope.

    Collapsing the six previous `json.dumps` return sites into this one is the point of the slice: a
    refusal now reads the same whether the guard ran in-process or in a forked child, because there
    is only one place that decides how a refusal reads.

    Per status:
      * `ok`      — `_finalize_execution`'s frozen payload with `status`, `receipt` and `audit_id`
                    merged on. Its rows are textualized here (`None` → `""`, else `str`) so both
                    paths emit the same JSON.
      * `refused` — `{status, refusal, sql?, execution_ms?, receipt, audit_id}`.
      * `failed`  — `{status, failure, sql?, execution_ms?, receipt, audit_id}`.

    The receipt is attached AFTER the branch, once, for all three — so `Envelope.receipt` is the
    only receipt a caller can read and there is no per-status decision about whether it appears. It
    rode the two non-ok bodies only while the `ok` payload owned a `"receipt"` key of its own (the
    flat legacy dict), because splatting the payload would have silently overwritten one of the two.
    That key is gone.

    `None` fields are omitted rather than emitted as explicit `null`, so a response never carries a
    key that says nothing (the argument-validation path, for instance, has no `sql` to report).

    This is also where the audit row is written — see `_record_execution`. Both branches below fall
    through to ONE record call and ONE `json.dumps`, so "exactly one row per tool call, on every
    outcome" is a property of the control flow rather than of six call sites staying in step."""
    # Before the body AND the audit row, so both carry the same advice (#327).
    env = _point_to_declaring_datasource(env, sql, profile)
    if env.status == "ok":
        columns = list(env.data.columns)
        rows = [["" if v is None else str(v) for v in row] for row in env.data.rows]
        payload = json.loads(
            _finalize_execution(
                columns,
                rows,
                profile=profile or "",
                sql=sql or "",
                execution_ms=execution_ms or 0,
            )
        )
        body: dict[str, Any] = {"status": "ok", **payload}
        row_count = payload["row_count"]
    else:
        body = {"status": env.status}
        if env.refusal is not None:
            body["refusal"] = asdict(env.refusal)
        if env.failure is not None:
            body["failure"] = asdict(env.failure)
        if sql is not None:
            body["sql"] = sql
        if execution_ms is not None:
            body["execution_ms"] = execution_ms
        # A refused or failed call returned no rows at all — which is not the same fact as a query
        # that ran and matched nothing, but the row's `status` is what carries that distinction.
        row_count = 0

    # Outside the branch, so every status carries the Envelope's receipt and exactly one of them.
    body["receipt"] = asdict(env.receipt)
    body["audit_id"] = env.audit_id

    # Logged BEFORE the audit write: on a served deployment that write is load-bearing and re-raises
    # when it fails (`_record_query`), and a refusal whose row could not be written is exactly the one
    # an operator most needs to see in the server log.
    _log_refusal(env, profile, sql)
    _record_execution(env, sql=sql, profile=profile, args=args, row_count=row_count)
    # Publish the TYPED outcome for the tool-call recorder (ACE-098). It runs later, in the
    # transport's `finally`, where the Envelope no longer exists and only this serialized string
    # does — so without this the tool_calls row's account of why a call failed is a `json.loads` of
    # our own output. Set here rather than in `execute_guarded` because the tool edge is what
    # decides the final status: the fork path rebuilds the Envelope on the parent side, and the
    # chokepoint that ran in the child cannot reach this context at all.
    from execute_sql import _last_outcome

    _last_outcome.set(
        (
            env.status,
            env.refusal.rule if env.refusal is not None else None,
            env.failure.kind if env.failure is not None else None,
            row_count,
        )
    )
    return json.dumps(body, separators=REPLY_SEPARATORS, default=str)


# The most of a caller's statement that reaches the audit store. Deliberately far below the guard's
# own 50,000-character cap (`sql_guard._MAX_SQL_CHARS`), because the two bounds answer different
# questions: the guard's decides what may RUN, this one decides what is worth KEEPING. Since a
# refusal now writes a row, an oversized statement is refused *for being oversized* and its whole
# body was still persisted — so an authenticated caller could grow the store without ever reaching
# the warehouse. 8,000 characters holds any statement a person or a model actually writes (a long
# generated SELECT is a few KB), and the verdict columns, not the blob, are what make the row useful.
AUDIT_SQL_MAX_CHARS = 8_000

# The raw driver error is unbounded in a way the statement is not: a PostgreSQL failure can carry a
# HINT, a CONTEXT chain and every bound parameter. 015's argument applies verbatim — a failed
# statement must not become a way to grow the store — and this is the operator's diagnostic, so a
# couple of thousand characters is the whole of what is worth keeping.
AUDIT_ERROR_DETAIL_MAX_CHARS = 2_000

# The refusal's own sentence, bounded on 015's argument (ACE-098). `Refusal.detail` is authored by
# us and value-free by contract, so it is nothing like the unbounded driver text above — but it
# ECHOES identifiers the caller sent, and an echo is caller-controlled length. 1,000 characters is
# several times the longest detail any gate writes, so this bites only on something that has already
# gone wrong. `receipt` needs no bound here: `runtime._RECEIPT_MAX_REFS` caps every section before
# the receipt is built, so its JSON has a ceiling by construction — and truncating JSON would leave
# a blob that does not parse, which is worse than the row having no receipt at all.
AUDIT_DETAIL_MAX_CHARS = 1_000


def _bounded_audit_sql(sql: str) -> tuple[str, bool]:
    """The statement as it will be stored, plus whether it had to be cut.

    The flag matters as much as the cut: a truncated statement that does not say so is a statement a
    reviewer would read as the whole thing, and re-running it would not reproduce the decision.
    """
    if len(sql) <= AUDIT_SQL_MAX_CHARS:
        return sql, False
    return sql[:AUDIT_SQL_MAX_CHARS], True


# What the agent may say it based a query on. A CLOSED set, enforced HERE and named in the tool
# description as prose rather than declared as a schema `enum`. The MCP SDK validates arguments
# against `inputSchema` before the handler runs, so an `enum` would not filter a bad value out of
# the list — it would refuse the whole query over an optional note. An entry naming a kind we do not
# know is dropped instead, and the row says the claim was not stored verbatim.
BASIS_KINDS = frozenset(
    {"example", "table", "join", "metric", "entity", "glossary", "filter", "date_range"}
)

# The list is caller-written and therefore caller-length. 20 is far above any honest use — a query
# built on twenty distinct choices has more to explain than a log line can carry anyway — so this
# bites only on a runaway, in the same spirit as `runtime._RECEIPT_MAX_REFS`.
BASIS_MAX_ENTRIES = 20

# `ref` is mostly a name — a table, a metric, an example id. But for `filter` and `date_range` it is
# the PREDICATE, so it can carry a literal drawn from the customer's data, which is exactly the
# disclosure `why` is bounded for. Same constraint, therefore: bounded here, and never treated as
# safe to forward anywhere the SQL itself would not go.
BASIS_REF_MAX_CHARS = 200

# `why` is one short sentence by contract, and free text the model wrote can contain anything it
# just read. Bounded well above a sentence, so a cut means something already went wrong.
BASIS_WHY_MAX_CHARS = 300


def _bounded_basis(raw: Any) -> str | None:
    """The agent's stated basis as it will be stored, or None when it said nothing.

    None rather than an empty envelope is what keeps a call that omits the argument byte-identical to
    one made before the field existed — the column is simply NULL, as it is on every historical row.

    `truncated` is ONE flag meaning "what is stored is not what was sent", set by a dropped entry, a
    cut string and an over-cap list alike. Two flags would separate rejection from truncation, but a
    reader only needs to know the record is not verbatim before quoting it — and a dropped entry that
    set no flag would be a silent loss, which is the worse failure of the two.
    """
    if not isinstance(raw, list):
        return None  # absent, or a caller sending something that was never a list
    entries: list[dict[str, str]] = []
    truncated = False
    for item in raw:
        if not isinstance(item, dict):
            truncated = True  # rejected, and the row says the claim is not what was sent
            continue
        kind, ref, why = item.get("kind"), item.get("ref"), item.get("why")
        # `kind` and `ref` are the entry's two required fields, so both are checked the same way and
        # a failure of either drops the entry. The isinstance guards are not belt-and-braces: JSON
        # gives us arbitrary types here, an array or object `kind` is UNHASHABLE, and testing it
        # against a frozenset would raise TypeError out of the middle of building the audit record —
        # turning a query that already succeeded into an error the caller sees.
        if not isinstance(kind, str) or kind not in BASIS_KINDS:
            truncated = True
            continue
        if not isinstance(ref, str) or not ref:
            truncated = True
            continue
        if len(entries) >= BASIS_MAX_ENTRIES:
            truncated = True
            break  # nothing after this can change either value, so stop reading the caller's list
        why = why if isinstance(why, str) else ""  # optional, unlike the two above
        truncated = truncated or len(ref) > BASIS_REF_MAX_CHARS or len(why) > BASIS_WHY_MAX_CHARS
        entries.append(
            {
                "kind": kind,
                "ref": ref[:BASIS_REF_MAX_CHARS],
                "why": why[:BASIS_WHY_MAX_CHARS],
            }
        )
    if not entries and not truncated:
        return None  # an empty list is the same claim as no list
    return json.dumps({"entries": entries, "truncated": truncated})


#: How much of a self-reported model id is stored (ACE-113). Many times the longest honest value —
#: model ids run to a few tens of characters — for the reason the caps above are set that way: a
#: bound well clear of any real value means a cut is a signal that something already went wrong,
#: rather than a routine trim of legitimate content.
CLIENT_MODEL_MAX_CHARS = 200


#: What `execute_sql`'s `example.use` may say (#376). Checked in the handler rather than declared as a
#: schema `enum`, for `BASIS_KINDS`' reason: an `enum` fails validation before the handler, with a
#: message that names no fix.
EXAMPLE_USES = frozenset({"followed", "shown_only"})

#: How much of a caller's `example.id` is kept. Real ids are 12 hex characters (`model_store.example_id`)
#: or a curator's short label; a cut means the value was never one.
EXAMPLE_ID_MAX_CHARS = 200

#: How much of `example.use` is kept. Only two short words are accepted; anything longer was refused,
#: and the row keeps enough of it to show what was sent.
EXAMPLE_USE_MAX_CHARS = 40


#: What the two example columns hold for every call that is not an `execute_sql` naming one.
_NO_EXAMPLE_CLAIM: dict[str, str | None] = {"example_id": None, "example_use": None}


def _example_claim(raw: Any) -> dict[str, str | None]:
    """`execute_sql`'s `example` argument as the tool-call row stores it (#376): the id and the use,
    each a bounded string or None. Guarded for the reason `_bounded_client_model` is — JSON hands back
    any type. A call that sends no `example` records NULLs."""
    claim = raw if isinstance(raw, dict) else {}
    ex_id, use = claim.get("id"), claim.get("use")
    return {
        "example_id": ex_id[:EXAMPLE_ID_MAX_CHARS] if isinstance(ex_id, str) and ex_id else None,
        "example_use": use[:EXAMPLE_USE_MAX_CHARS] if isinstance(use, str) and use else None,
    }


def _bounded_client_model(raw: Any) -> str | None:
    """The model the client says it is running, as it will be stored (ACE-113).

    **The isinstance guard is not defensive padding.** This value arrives from JSON, where a client
    may hand back a number, a list or an object as easily as a string; without the check a
    `{"client_model": 7}` would be stored as the Python `repr` of an int and read later as though a
    client had reported a model called "7". `_bounded_basis` guards its own fields for the same
    reason.

    None rather than an empty string when there is nothing to store, so a call that omits the
    argument stays byte-identical to one made before the field existed.

    No companion truncation flag, on the same argument `_bounded_audit_detail` makes below: the flag
    on `sql` earns its place because a cut statement reads as the whole one and somebody would re-run
    it. Nobody re-runs a model id, and at this cap a cut value is already a caller doing something
    pathological — so the flag would be a column that is false on every row ever written.
    """
    if not isinstance(raw, str):
        return None
    return raw[:CLIENT_MODEL_MAX_CHARS] or None


#: How much of a self-reported `user_question` or `agent_query` is stored (#415). Matches the longest
#: question agami-hosted's chat accepts, so a question it took is never cut here.
SELF_REPORT_TEXT_MAX_CHARS = 8_000


def _bounded_self_report(raw: Any) -> str | None:
    """A self-reported question as stored: cut at `SELF_REPORT_TEXT_MAX_CHARS`, None when not a
    string or empty, for `_bounded_client_model`'s reason."""
    if not isinstance(raw, str):
        return None
    return raw[:SELF_REPORT_TEXT_MAX_CHARS] or None


#: The bounds on what a call was sent and what missed. Both are caller-chosen text on the
#: audit row, so both are bounded here rather than trusted to arrive small: a string value is cut at
#: 1,000 characters, a list or object at 50 items, nesting at depth 4, and the whole serialized value
#: at the column cap. Every cap sits well above an honest call, so a cut is a signal, not a trim.
AUDIT_ARG_VALUE_MAX_CHARS = 1_000
AUDIT_ARG_LIST_MAX_ITEMS = 50
AUDIT_ARG_MAX_DEPTH = 4
AUDIT_ARGUMENTS_MAX_CHARS = 8_000
AUDIT_MISSED_MAX_CHARS = 4_000
AUDIT_MISS_NAME_MAX_CHARS = 200
AUDIT_MISS_SUGGESTIONS = 3

#: The parameters with a column of their own, left out of `arguments` so nothing is stored twice.
#: `example` is one only on `execute_sql`, the one tool whose gate checks it (see `_example_claim`).
_OWN_COLUMN_ARGUMENTS = frozenset(
    {
        "datasource",
        "sql",
        "raw_query",
        "user_question",
        "thread_id",
        "correlation_id",
        "basis",
        "client_model",
    }
)

#: A control character or line break in stored caller text could forge a line of a log or a report
#: that reads it, so each is replaced with a space: the C0 and C1 controls, the Unicode line and
#: paragraph separators, the bidi controls that reorder how a line displays, and a lone surrogate,
#: which is not text at all; and the invisible characters that carry hidden text (zero-width
#: space and joiners, word joiner and invisible operators, byte-order mark, Arabic letter mark, tag
#: characters). The same set as `runtime._ECHO_CONTROL`.
_AUDIT_CONTROL = re.compile(
    r"[\x00-\x1f\x7f-\x9f\u200e\u200f\u2028-\u202e\u2066-\u2069\ud800-\udfff"
    r"\u200b-\u200d\u2060-\u2064\ufeff\u061c\U000e0000-\U000e007f]"
)

#: What is stored for a value that cannot become text, with the cut flag set.
_AUDIT_UNPRINTABLE = "<unprintable>"


def _audit_text(raw: Any, cap: int) -> tuple[str, bool]:
    """`raw` as a stored string with control characters replaced and cut at `cap`, and whether it was
    cut. Anything that is not a string is stored as its `str()`, or as a placeholder, flagged, when
    that `str()` raises: recording must not fail on a caller's odd object."""
    try:
        text = raw if isinstance(raw, str) else str(raw)
    except Exception:
        return _AUDIT_UNPRINTABLE, True
    return _AUDIT_CONTROL.sub(" ", text[:cap]), len(text) > cap


def _audit_value(raw: Any, depth: int = 0) -> tuple[Any, bool]:
    """One argument value bounded for storage, and whether anything was cut.

    Never raises: this runs on the served path's critical line, where a failure to record
    fails the call. So a value JSON cannot hold becomes its `str()` rather than an error, and a
    container past the depth cap becomes None with the cut flagged.
    """
    # A non-finite float is not JSON, and `json.dumps` would write the invalid token `Infinity`.
    finite = isinstance(raw, float) and math.isfinite(raw)
    if raw is None or isinstance(raw, bool) or finite:
        return raw, False
    if isinstance(raw, int):
        # An int past Python's digit limit cannot be written as text, so `json.dumps` would raise.
        try:
            str(raw)
        except ValueError:
            return _AUDIT_UNPRINTABLE, True
        return raw, False
    if isinstance(raw, (dict, list, tuple)):
        if depth >= AUDIT_ARG_MAX_DEPTH:
            return None, True
        items = list(raw.items()) if isinstance(raw, dict) else list(enumerate(raw))
        cut = len(items) > AUDIT_ARG_LIST_MAX_ITEMS
        bounded: dict[str, Any] = {}
        for key, item in items[:AUDIT_ARG_LIST_MAX_ITEMS]:
            key, key_cut = _audit_text(key, AUDIT_ARG_VALUE_MAX_CHARS)
            # Two keys that bound to the same text keep only the later value, which is a cut too.
            key_cut = key_cut or key in bounded
            bounded[key], item_cut = _audit_value(item, depth + 1)
            cut = cut or key_cut or item_cut
        return (bounded if isinstance(raw, dict) else list(bounded.values())), cut
    return _audit_text(raw, AUDIT_ARG_VALUE_MAX_CHARS)


def _fitting(entries: list[Any], budget: int) -> list[Any]:
    """The `entries`, in order, that serialize together within `budget` characters.

    One that does not fit is skipped and the rest still tried, so a single oversized entry cannot
    evict every entry after it. Each entry is measured once rather than the whole value
    re-serialized per drop, which a hostile call could make slow. The measure over-counts by one
    separator, so what is kept always fits.
    """
    kept = []
    for entry in entries:
        # One separator per entry: `", "` between entries, or `": "` inside a key/value pair.
        size = len(json.dumps(entry, default=str)) + 2
        if size <= budget:
            budget -= size
            kept.append(entry)
    return kept


def _column_holds(key: str, value: Any) -> bool:
    """Whether a parameter with a column of its own is stored there. Each such column holds one
    shape — `basis` a list, `example` an object, the rest text — and a value of another shape is
    stored as NULL, which a call refused by its schema can send."""
    if key == "basis":
        return isinstance(value, list)
    if key == "example":
        return isinstance(value, dict)
    return isinstance(value, str)


def _text_argument(args: dict[str, Any], key: str) -> str | None:
    """A text column's value off the arguments, or None when the call sent something else."""
    value = args.get(key)
    return value if isinstance(value, str) else None


def _bounded_arguments(name: str, raw: dict[str, Any]) -> str | None:
    """The parameters a call was sent, bounded, except those stored in a column of their own.

    One with a column of its own but of a shape that column cannot hold is kept here instead, so a
    row still shows what a call refused for its arguments was sent.

    For one of core's own tools, only the parameters core's own schema declares for it (#625): a
    property a consumer adds to that tool is the consumer's, and core cannot know what it holds or
    apply the consumer's rules to it. A tool a consumer registers itself is recorded as it was sent,
    so one added later is covered without a per-tool list of keys.

    None when nothing is left, so a call sent only those, or nothing, stores NULL.
    """
    own = _OWN_COLUMN_ARGUMENTS | ({"example"} if name == "execute_sql" else set())
    declared = _CORE_DECLARED_ARGUMENTS.get(name)
    values, truncated = _audit_value(
        {
            k: v
            for k, v in raw.items()
            if not (k in own and _column_holds(k, v)) and (declared is None or k in declared)
        }
    )
    if not values:
        return None
    # A parameter that does not fit what is left of the column cap is dropped, and a drop sets the
    # flag. The worst case is the empty envelope, far below the cap. The cap is on the final
    # string, `\uXXXX` escapes included.
    pairs = [list(p) for p in values.items()]
    budget = AUDIT_ARGUMENTS_MAX_CHARS - len(json.dumps({"values": {}, "truncated": False}))
    kept = _fitting(pairs, budget)
    return json.dumps(
        {"values": dict(kept), "truncated": truncated or len(kept) < len(pairs)}, default=str
    )


def _bounded_missed(misses: list[dict[str, Any]] | None) -> str | None:
    """The names a call missed, bounded: each name stripped and cut, at most three of the
    suggestions it was offered, and never the reply's prose `hint`. None when nothing missed."""
    if not misses:
        return None
    budget = AUDIT_MISSED_MAX_CHARS - len(json.dumps({"entries": [], "truncated": False}))
    # No entry is smaller than this, so no more than `budget // smallest` can fit: past that many,
    # building and scrubbing more is work for entries that would only be dropped.
    smallest = len(json.dumps({"kind": "", "name": ""})) + 2
    entries = []
    truncated = len(misses) > budget // smallest
    for miss in misses[: budget // smallest]:
        # `record_tool_call` is public, so an entry may arrive in any shape. It is read defensively
        # rather than trusted, since a failure to record fails the call on the served path.
        miss = miss if isinstance(miss, dict) else {"name": miss}
        kind, kind_cut = _audit_text(miss.get("kind", ""), AUDIT_MISS_NAME_MAX_CHARS)
        raw_name = miss.get("name", "")
        # Stripped before the cut, so padding never spends the name's own length.
        raw_name = raw_name.strip() if isinstance(raw_name, str) else raw_name
        name, name_cut = _audit_text(raw_name, AUDIT_MISS_NAME_MAX_CHARS)
        entry: dict[str, Any] = {"kind": kind, "name": name}
        truncated = truncated or kind_cut or name_cut
        if "value" in miss:
            entry["value"], value_cut = _audit_text(miss["value"], AUDIT_MISS_NAME_MAX_CHARS)
            truncated = truncated or value_cut
        if miss.get("hinted") is True:
            entry["hinted"] = True  # a flag, never the hint's prose
        # Absent or None means never searched, and stays absent; a lone value is one suggestion.
        offered = miss.get("did_you_mean")
        if offered is not None:
            offered = list(offered) if isinstance(offered, (list, tuple)) else [offered]
            bounded = [
                _audit_text(s, AUDIT_MISS_NAME_MAX_CHARS) for s in offered[:AUDIT_MISS_SUGGESTIONS]
            ]
            entry["did_you_mean"] = [text for text, _cut in bounded]
            # Each suggestion's own cut counts too: the flag reports every cut, not only the name's.
            truncated = (
                truncated
                or len(offered) > AUDIT_MISS_SUGGESTIONS
                or any(cut for _text, cut in bounded)
            )
        entries.append(entry)
    # Dropped to fit, as `_bounded_arguments` does; `miss_count` keeps the true total.
    kept = _fitting(entries, budget)
    return json.dumps(
        {"entries": kept, "truncated": truncated or len(kept) < len(entries)}, default=str
    )


def _bounded_audit_detail(detail: str) -> str:
    """The refusal's detail as it will be stored (ACE-098).

    No companion truncation flag, unlike `sql`. The flag exists there because a cut statement reads
    as the whole one and a reviewer would re-run something that does not reproduce the decision. A
    detail is prose we authored, not something anyone re-runs, and it is bounded well above what any
    gate writes — so the flag would be a column that is false on every row ever written.
    """
    return detail[:AUDIT_DETAIL_MAX_CHARS]


def _record_execution(
    env: Envelope,
    *,
    sql: str | None,
    profile: str | None,
    args: dict[str, Any] | None,
    row_count: int,
) -> None:
    """Write the ONE audit row for this call, from the ONE Envelope about to be serialized.

    Called from `_emit`, the single tool-edge serializer, so a row lands for `ok`, `refused` **and**
    `failed`. It used to hang off `_finalize_execution`, which runs only on success — so the audit
    trail recorded the queries that worked and silently dropped every decision we made against one.

    `id=env.audit_id` makes the row's primary key the same id the answer carried back, so a caller
    can find the record of its own execution with no join and no second uuid to reconcile.

    `reason` and `rule` are read off `env.refusal` — the contract object — rather than re-parsed out
    of the serialized body: the typed fields are already here, and a later change to the wire shape
    then cannot quietly empty the audit columns.

    `sql` is BOUNDED before it is stored — see `AUDIT_SQL_MAX_CHARS`.
    """
    refusal = env.refusal
    if refusal is not None and refusal.rule == RULE_AUDIT_UNAVAILABLE:
        # The ONE outcome that writes no row, and the only exemption there is (ACE-097). This
        # refusal means the store could not be opened, so writing a row to say so is the same write
        # failing a second time — and on the hosted path a failing write now raises, which would
        # turn the tidy fail-closed refusal into an unhandled exception at the serializer. Every
        # other outcome, refusals included, still records.
        #
        # Keyed on the RULE rather than on a flag threaded down from the gate: the rule is the fact,
        # a flag would be a second way to say it, and the two could disagree.
        return
    if refusal is not None and refusal.rule == RULE_STORE_UNAVAILABLE:
        # The store failed while the model was read, so this write is likely to fail the same way.
        # Attempted, because the store may be back by now and the refusal is worth keeping; not
        # load-bearing, because nothing ran — the rule principle 7 enforces is "no answer without a
        # record", and a refusal is not an answer. Raising here would turn the "busy, try again"
        # refusal into an error at the serializer, as `audit_unavailable` would without its skip.
        try:
            _write_query_record(env, sql=sql, profile=profile, args=args, row_count=row_count)
        except Exception as exc:
            _LOG.warning("query-execution audit write for store_unavailable failed: %s",
                         type(exc).__name__)
        return
    _write_query_record(env, sql=sql, profile=profile, args=args, row_count=row_count)


def _write_query_record(
    env: Envelope,
    *,
    sql: str | None,
    profile: str | None,
    args: dict[str, Any] | None,
    row_count: int,
) -> None:
    """The body of `_record_execution`: build the row from the Envelope and write it."""
    refusal = env.refusal
    stored_sql, sql_truncated = _bounded_audit_sql(sql or "")
    # The RAW driver text, for the operator only — the caller's `failure.message` is the classified
    # value-free sentence and stays that way. Present only when the chokepoint ran in THIS process:
    # across the fork the child sanitizes and the parent records, so the raw text never crosses and
    # this is None. `execute_guarded` clears the var on entry, so a stale detail cannot attach to a
    # later call.
    from execute_sql import (
        _last_error_detail,
        _last_executing_identity,
        _last_warehouse_query_id,
    )

    raw_detail = _last_error_detail.get()
    # Read unconditionally, exactly as the detail above is, and safe for the same reason:
    # `execute_guarded` clears it on entry, so a None here means THIS call reported nothing rather
    # than that an earlier one did. Read on every outcome, not only `ok` — a statement that failed
    # after connecting is the one an operator most wants attributed.
    executing_identity = _last_executing_identity.get()
    warehouse_query_id = _last_warehouse_query_id.get()
    _record_query(
        {
            "id": env.audit_id,
            "error_detail": (raw_detail[:AUDIT_ERROR_DETAIL_MAX_CHARS] if raw_detail else None),
            "ts": _now_iso(),
            # Bounded, because it is the CALLER's text and reaches this row before anything
            # establishes that it names a datasource we serve. A real name is far inside the
            # limit; a value that is cut was never one. See `LOG_DATASOURCE_MAX_CHARS`.
            "profile": (profile or "")[:LOG_DATASOURCE_MAX_CHARS],
            "question": (args or {}).get("raw_query"),
            "sql": stored_sql,
            "sql_truncated": sql_truncated,
            "row_count": row_count,
            # Same provenance the tool-call row carries, so the two logs can't disagree about what
            # drove one execution. Unset, this is the value it has always been.
            "source": current_call_source(),
            "status": env.status,
            "reason": refusal.reason if refusal is not None else None,
            "rule": refusal.rule if refusal is not None else None,
            # The three that make the row re-derivable (ACE-098). All read off the Envelope this
            # function already holds, for the same reason `reason` and `rule` are: the typed object
            # is right here, and re-deriving any of them from the serialized body would make the
            # record's account depend on a wire shape rather than on the decision.
            #
            # `detail` is where "which bound fired, and what it was set to" lives. The statement
            # timeout and the result bound share ONE rule id by design, so `rule` alone cannot tell
            # them apart and principle 9's carve-out claims the record does.
            "detail": _bounded_audit_detail(refusal.detail) if refusal is not None else None,
            # The whole receipt, verbatim, including every section's `undetermined` marker — the
            # half that matters, since a section nobody checked has to keep saying so in the record
            # too. `_emit` serializes the same `asdict` for the caller, so the row and the answer
            # cannot disagree about what was reported.
            "receipt": json.dumps(asdict(env.receipt), default=str),
            # Lifted OUT of the receipt into its own column so a replay can SELECT on it. Inside the
            # JSON as well, deliberately: see migration 017.
            "model_version": env.receipt.model_version,
            # Who the executor's connection said it was. Off the ContextVar rather than off
            # the Envelope on purpose — the Envelope is the caller's, and this is an operator field
            # that should never be serialized back to whoever asked the question.
            "executing_identity": executing_identity,
            # The statement's id in the warehouse's own terms, where the executor could name it.
            # Off the ContextVar for the same reason as the identity beside it: an operator field,
            # and the Envelope belongs to the caller.
            "warehouse_query_id": warehouse_query_id,
        }
    )


def _run_in_process(sql: str, profile: str, area: str | None, executor: Any) -> Envelope:
    """Run through the in-process executor behind the shared guarded envelope (no subprocess, no CSV
    round-trip) and return the `Envelope` it produced — unmodified.

    This function no longer decides anything. It used to collapse every semantic-model refusal into
    a single `{"kind": "permission", "remediation": "…see server logs…"}`, which is the exact bug
    the guardrail contract exists to fix: the in-process caller could not tell a table-scope refusal
    from a column-scope one, while the forked caller could. Now the rule the gate chose travels all
    the way to the caller on both paths."""
    import execute_sql

    try:
        return execute_sql.execute_guarded(
            sql, profile, area, executor=executor, org_id=_credential_org_id()
        )
    except SystemExit:
        # Defence-in-depth. The known credential/DSN failures become a `failed` Envelope inside
        # `execute_guarded` (carrying their detailed message), so this net catches only a
        # residual/future sys.exit deep in a driver — ensuring an in-process query can never take
        # down the host; it becomes a fail-closed `failed` Envelope instead. The exit code is
        # deliberately ignored: a driver's exit status is not this module's exit-code contract, and
        # every reachable case is a datasource-configuration problem.
        return _envelope(
            "failed",
            failure=Failure(
                kind="dsn",
                message="Datasource configuration error.",
            ),
            receipt=_resolve_receipt(profile, sql, bounded=True),
        )


def tool_execute_sql(args: dict[str, Any]) -> str:
    """Local analog of Ask Agami `execute_sql`: run a read-only SELECT locally.

    Routes through the sibling execute_sql.py (Tier-3 Python executor) so all
    DB types are handled identically and nothing but the rows leaves the
    process. Enforces the same read-only guarantee as the hosted connector.

    Two execution paths behind the same guard: the default forks the execute_sql subprocess
    (isolation, byte-identical local/single-user); an injected executor (AH-012) runs in-process with
    native rows. Every outcome on either path becomes ONE `Envelope` and is serialized by `_emit`, so
    a caller sees the same shape — and, for a refusal, the same rule and the same remediation —
    whichever path ran.

    The whole body runs inside the per-request resolve-once scope, opened here because this is the
    one point both paths pass through, and closed in a `finally` for the same reason
    `_guard_model` is cleared at the entry to every call: a value left behind would describe the
    next one.
    """
    cache_token = begin_request_cache()
    try:
        # The organisation's limits are pinned here for the same "one point both paths pass through"
        # reason (#329): the in-process path's bounds, the fork path's supervisor bound and the child
        # environment `_pass_child_env` builds all read this one resolution, so a provider whose answer
        # changes mid-call cannot give the two sides of the fork different budgets.
        with pinned_statement_limits():
            return _tool_execute_sql(args)
    finally:
        end_request_cache(cache_token)


def _pass_child_env() -> dict[str, str]:
    """The child's environment: this process's, with the ACE-101 posture and this call's effective
    statement limits written in explicitly.

    Everything else is inherited untouched, which the fork depends on: the child re-resolves its own
    timeout, row cap and credentials from the environment, and the supervisor bound computed on this
    side is only correct because the child reaches the identical number.

    The two limit keys are why that still holds with a per-organisation limit (#329). The child has no
    provider and no pin; it reads `AGAMI_SQL_MAX_ROWS` / `AGAMI_SQL_TIMEOUT_S` and nothing else. Writing
    the numbers this side RESOLVED — the organisation's where it has one, the deployment's otherwise —
    into exactly those keys is what makes the child's budget the parent's budget. Written always, not
    only when an override applies, for the posture's reason below: the child then parses a value this
    process already resolved instead of repeating the resolution from text that might read differently.

    The one key is added because the posture is the one value the two processes must agree on that
    they would otherwise each read at a different MOMENT. `_pin_model_pass_posture` fixed it on this
    side; writing the same answer into the child's environment fixes it on the other, so a flip
    landing between the two reads cannot make the gates and the receipt disagree about one call.
    Spelled as the canonical `true`/`false` rather than passing the operator's own text through, so
    the child parses a value this process has already resolved rather than repeating the resolution.
    """
    from execute_sql import (
        SERVED_CHILD_ENV,
        _model_pass_disabled,
        _resolve_row_cap,
        _resolve_timeout_s,
    )

    return {
        **os.environ,
        # The child's stderr is relayed to the caller, so it keeps the fixed failure sentence and
        # refuses the build-time profile (#523).
        SERVED_CHILD_ENV: "1",
        # UTF-8 from the first byte the child writes, including a traceback raised before its `main`
        # can switch its streams: the parent decodes both streams as UTF-8. PYTHONIOENCODING too,
        # because an inherited one takes precedence over UTF-8 mode for the standard streams.
        "PYTHONUTF8": "1",
        "PYTHONIOENCODING": "utf-8",
        "AGAMI_GOVERNANCE_ENFORCED": "false" if _model_pass_disabled() else "true",
        "AGAMI_SQL_MAX_ROWS": str(_resolve_row_cap()),
        "AGAMI_SQL_TIMEOUT_S": str(_resolve_timeout_s()),
    }


def _tool_execute_sql(args: dict[str, Any]) -> str:
    """`tool_execute_sql`'s body, inside the per-request scope its caller opens."""
    # Clear the raw-detail carrier for THIS call, at the one point both paths pass through.
    # `execute_guarded` also clears it on entry, but that only covers the in-process path — on the
    # fork the parent never calls it, so without this a forked call would record the driver text
    # left behind by an earlier IN-PROCESS failure in the same server process. Two paths, one
    # ContextVar, so the reset belongs where the call begins rather than where one of them does.
    from execute_sql import (
        _last_error_detail,
        _last_executing_identity,
        _last_warehouse_query_id,
        _pin_model_pass_posture,
    )

    _last_error_detail.set(None)
    # The identity carrier gets the same treatment, and needs it for the same reason: an executor
    # only reports in-process, so on the fork the parent's copy is whatever an EARLIER in-process
    # call left there. Without this a forked call would record the identity of a connection it never
    # opened — a row naming somebody who did not run it, which is worse than the null the forked
    # surface is supposed to carry.
    _last_executing_identity.set(None)
    # And the statement's id in the warehouse's own terms, for the same reason: a pointer left by an
    # earlier in-process call would send a reader to a different statement entirely.
    _last_warehouse_query_id.set(None)
    # And pin the ACE-101 posture here, for the same "one point both paths pass through" reason and
    # against a sharper failure. `execute_guarded` pins it too, but on the fork that call happens in
    # the CHILD: the child decides whether the gates run, exits, and only then does this process build
    # the receipt. Without a pin the two reads are separated by a whole subprocess, so an operator
    # turning the switch on mid-flight (the operation the per-call read exists to allow) would have
    # the child execute unguarded and this side assemble a populated receipt saying it did not.
    # Pinned here, the parent reaches whatever its child reached, and `_pass_child_env` below hands
    # the child that same value so the agreement is enforced rather than assumed.
    _pin_model_pass_posture()

    sql = args.get("sql")
    if not isinstance(sql, str) or not sql.strip():
        # An argument the caller got wrong, before any gate or database is involved: not a refusal
        # (we decided nothing about a statement — there is no statement) and `other` is the
        # catch-all kind for exactly this.
        return _emit(
            _envelope(
                "failed",
                failure=Failure(
                    kind="other",
                    message="Pass a non-empty `sql` string.",
                ),
                receipt=undetermined_receipt(RECEIPT_NO_STATEMENT),
            ),
            sql=None,
            execution_ms=None,
        )

    # Resolved BEFORE the read-only gate so the refusal it may produce is audited against the
    # datasource it was aimed at. `resolve_profile` reads an argument, an env var and a local config
    # file — it opens no connection and touches no credential, so a mutation still never reaches the
    # warehouse; what it no longer does is land in the audit trail with an empty `datasource`.
    # Before resolving: with several datasources served, an omitted `datasource` would resolve to a
    # fallback and run there, which is the wrong-datasource failure #327 exists to stop. Refused as a
    # PRE_MODEL rule, so it costs no model and no connection beyond the one listing.
    choices = _datasources_to_choose_from(args)
    if choices is not None:
        from guardrail import RULE_DATASOURCE_REQUIRED, refuse

        refusal = refuse(
            RULE_DATASOURCE_REQUIRED,
            detail="this organization serves more than one datasource and the call named none: "
            + ", ".join(choices),
            remediation="Pass `datasource` set to the one this question is about — read each one's "
            "description with list_datasources if unsure — then run it again.",
        )
        return _emit(
            _envelope("refused", refusal=refusal, receipt=_refusal_receipt("", sql, refusal)),
            sql=sql,
            execution_ms=None,
            args=args,
        )

    profile = _resolve_call_datasource(args)

    refusal = check_read_only(sql)
    if refusal is not None:
        # The read-only fast-fail: the same gate `execute_guarded` runs, applied here so a mutation
        # never even resolves credentials, forks, or consults a semantic model. Same rule, same
        # remediation as the deeper call would give — and now the same audit row, too. The receipt is
        # the pre-model one for the same reason: `read_only` is in `PRE_MODEL_RULES`, so there is
        # nothing a model could have been asked about this statement, and asking one anyway would put
        # a fresh unpooled database round-trip on the cheapest outcome an attacker can trigger at will.
        return _emit(
            _envelope("refused", refusal=refusal, receipt=_refusal_receipt(profile, sql, refusal)),
            sql=sql,
            execution_ms=None,
            profile=profile,
            args=args,
        )

    # After read-only, so a mutation is still refused for what it is whatever version it carried;
    # before either execution path, so a statement written from a stale schema never reaches the
    # warehouse (#364). The version read here is the one the receipt pins later in this request.
    refusal = _stale_model_refusal(args, profile) or _example_refusal(args, profile)
    if refusal is not None:
        return _emit(
            _envelope("refused", refusal=refusal, receipt=_refusal_receipt(profile, sql, refusal)),
            sql=sql,
            execution_ms=None,
            profile=profile,
            args=args,
        )

    area = str(args["area"]) if args.get("area") else None

    # In-process path (AH-012): a consumer injected an executor, so run behind the shared guarded
    # envelope with no subprocess and no CSV round-trip. Falls through to the subprocess fork below
    # when no executor is injected (the default) — that path stays byte-identical.
    if _INJECTED_EXECUTOR is not None:
        started = time.monotonic()
        env = _run_in_process(sql, profile, area, _INJECTED_EXECUTOR)
        execution_ms = int((time.monotonic() - started) * 1000)
        return _emit(
            env,
            sql=sql,
            execution_ms=execution_ms,
            profile=profile,
            args=args,
        )

    # The model safety pass (fan/chasm pre-flight + scope + PII) runs inside execute_sql.py;
    # pass the subject area so the gates scope to the right one.
    # Route through the unified executor as a module (the package is installed alongside
    # this harness), so the read-only safety pass + logging run once.
    cmd = [sys.executable, "-m", "execute_sql", "--profile", profile, "--sql", sql]
    if args.get("area"):
        cmd += ["--area", str(args["area"])]

    # The supervisor's bound is the OUTERMOST of the four time bounds, and it is DERIVED from the
    # same resolver every inner layer reads rather than being a number of its own. A fixed 240s
    # inverted that order for any statement budget approaching it: the supervisor fired FIRST, so a
    # statement we could have cancelled and refused precisely came back instead as a
    # `failed`/`timeout` naming nothing the caller can act on. Imported lazily for the same
    # reason `_run_in_process` does it.
    #
    # Resolved HERE and enforced on a child that re-resolves for itself, which only works because both
    # sides reach the identical number. A request-scoped override is the one thing that could break
    # that — it outranks the environment on this side of the fork, and unless it is carried across, a
    # parent bound of 65s could sit against a child budget of 300s and fire first, inverting the order
    # this whole family exists to hold. The per-organisation limit (#329) is such an override, so it is
    # carried: `tool_execute_sql` pinned it before this line, this bound reads the pin, and
    # `_pass_child_env` below writes the same numbers into the child's `AGAMI_SQL_*` keys.
    # `_resolve_timeout_s` documents the construction, and a test drives it across a real fork.
    import execute_sql

    supervisor_timeout_s = execute_sql._resolve_timeout_s() + execute_sql._SUPERVISOR_SKEW_S

    started = time.monotonic()
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=supervisor_timeout_s,
            env=_pass_child_env(),
        )
    except subprocess.TimeoutExpired:
        # A `failed`/`timeout`, NOT a `refused`/`resource_limit` — and the reason is what we can
        # OBSERVE, not who acted. The bound is ours, but all it tells us is that the child never came
        # back; it does not say the STATEMENT ran long. The child may have hung in connect, in
        # credential resolution or in loading the model, and on any of those "narrow the query" is
        # advice pointing at the wrong thing. A refusal must name a fix, so a kill we cannot attribute
        # is not one. (Guardrail contract §3: an unresponsive executor is `failed`. The executor's own
        # per-statement deadline IS a refusal and carries `RULE_RESOURCE_LIMIT`; it can attribute the
        # cancel to the statement because it is the thing it cancelled. The two bounds coexist, and
        # this one must not borrow the other's rule.)
        return _emit(
            _envelope(
                "failed",
                failure=Failure(
                    kind="timeout",
                    message="The executor did not respond within the supervisor's bound and was stopped.",
                ),
                receipt=_resolve_receipt(profile, sql, bounded=True),
            ),
            sql=sql,
            execution_ms=None,
            profile=profile,
            args=args,
        )
    execution_ms = int((time.monotonic() - started) * 1000)

    if proc.returncode != 0:
        # A structured refusal crosses the process boundary as a refusal, not as raw stderr text
        # stuffed into a remediation field — the fork path and the in-process path must agree on
        # what the caller sees, and only the child knows which rule fired. Rebuilding through
        # `Refusal` here is the second contract check (the first is inside `_stderr_refusal`); it
        # costs nothing and keeps the Envelope's payload a real contract object, never a loose dict.
        refusal = _stderr_refusal(proc.returncode, proc.stderr)
        if refusal is not None:
            rebuilt = Refusal(**refusal)
            env = _envelope(
                "refused", refusal=rebuilt, receipt=_refusal_receipt(profile, sql, rebuilt)
            )
        else:
            # Not raw stderr: see `_child_failure_message` for which of the two the caller gets and
            # why. This field is shown to the caller, so a traceback must never reach it.
            env = _envelope(
                "failed",
                failure=Failure(
                    kind=_classify_exit(proc.returncode),
                    message=_child_failure_message(proc.returncode, proc.stderr),
                ),
                receipt=_resolve_receipt(profile, sql, bounded=True),
            )
        # `profile` and `args` travel with the non-ok outcomes too. Omitting them wrote the audit row
        # with `datasource=''` and `question=NULL` on exactly the rows a reviewer of a refusal most
        # needs them on — and only on the fork path, which is the default, so the two paths disagreed
        # about the record of the same decision.
        return _emit(
            env,
            sql=sql,
            execution_ms=execution_ms,
            profile=profile,
            args=args,
        )

    # Parse the RFC-4180 CSV emitted on stdout. A result that exceeded the ceiling never reaches
    # here: the child refuses it (ACE-087) and exits non-zero, which the branch above rebuilds.
    reader = csv.reader(io.StringIO(proc.stdout))
    rows_all = list(reader)
    columns = rows_all[0] if rows_all else []
    data_rows = rows_all[1:] if len(rows_all) > 1 else []

    from execute_sql import ExecResult

    env = _envelope(
        "ok",
        data=ExecResult(
            columns=columns,
            rows=[tuple(r) for r in data_rows],
        ),
        receipt=_resolve_receipt(profile, sql),
    )
    return _emit(
        env,
        sql=sql,
        execution_ms=execution_ms,
        profile=profile,
        args=args,
    )


def _now_iso() -> str:
    # Avoid Date.now-style nondeterminism concerns: use UTC wall clock here is fine
    # (this is a long-running server process, not a replayed workflow).
    from datetime import datetime, timezone

    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _append_jsonl(path: Path, record: dict[str, Any]) -> bool:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(record, default=str) + "\n")
        return True
    except OSError:
        return False


def _audit_is_load_bearing() -> bool:
    """Whether a failed audit write must break the call — the served deployment, and only it.

    Reads `execute_sql._hosted()` rather than re-testing the environment here, so the question "is
    this a served deployment?" has ONE answer in the codebase. The same function decides whether
    `execute_guarded` runs the pre-execution reachability check, and the two must not be able to
    disagree: a deployment that fails closed at the gate but shrugs at the write would refuse
    healthy calls and quietly lose the record on the broken ones.
    """
    from execute_sql import _hosted

    return _hosted()


def _record_query(rec: dict[str, Any]) -> None:
    """Log a query execution through the DB sink (AGAMI_DB_URL) or the local jsonl.

    **Served: the write is load-bearing and its failure is raised** (ACE-097, principle 7). An answer
    that reached the caller with no record of the statement that produced it is the thing the
    principle forbids, and a warning is not a substitute: the operator reads it hours later, the
    caller acted on the answer immediately. `execute_guarded` establishes the store is reachable
    BEFORE executing, so this raise is the narrow residual — the store died between that check and
    this write — rather than the common path.

    **Local stays best-effort**, and unchanged. `governance-principles.md` scopes the principles to
    the served deployment; here there is no store and this writes jsonl, so a read-only artifacts
    directory would otherwise stop a laptop answering. A swallowed failure is still LOGGED at WARNING
    with its traceback, never passed silently: a sink broken for a month must not look identical to a
    working one.

    The WHOLE body sits inside the try, `Store.from_env()` included. Constructing the store can
    itself raise — a malformed DSN, an uninstalled driver — and with that call outside the try the
    exception escaped onto the success path even locally, breaking every query the deployment logged
    rather than every log it wrote. That shape is what now lets the served path re-raise deliberately
    from one place instead of leaking from an arbitrary one."""
    try:
        from store import Store

        # Stamped ABOVE the branch, so the field is on the record whichever sink takes it. It used to
        # be set inside the DB branch only, which left the jsonl rows without the `org_id` the format
        # spec documents for them — the field was declared for both sinks and written by one.
        rec.setdefault("org_id", _current_org_id())  # the calling tenant

        store = Store.from_env()
        if store is None:
            # The local (no-database) path. `_append_jsonl` swallows its own OSError and reports it
            # as a False return, which was being discarded — the same invisibility as the bare
            # `except: pass` below, so it gets the same treatment.
            if not _append_jsonl(QUERY_LOG, rec):
                _LOG.warning("query-execution audit write to %s failed", QUERY_LOG)
            return
        try:
            from contracts import QueryExecutionRecord
            from model_store import DbActivitySink

            DbActivitySink(store).record_query_execution(QueryExecutionRecord(**rec))
        finally:
            store.close()
    except Exception:
        if _audit_is_load_bearing():
            # Served: no record, no answer. Raised rather than logged, and deliberately not wrapped
            # in a friendlier exception — this escapes past `_emit`, so the caller gets a transport
            # error and the operator gets the traceback. Converting it into a tidy refusal Envelope
            # is not available: that Envelope would itself need an audit row, written through this
            # same broken sink.
            raise
        # Local: no SQL, no question, no org — the record's own fields are the caller's data, and
        # this line goes to the server log. The exception and the stack say where the write broke.
        _LOG.warning("query-execution audit write failed; the answer is unaffected", exc_info=True)


def reset_typed_outcome() -> None:
    """Clear the published outcome. Run by the transport INSIDE the context it hands the handler.

    Load-bearing, and a test found it: `copy_context()` copies whatever is current, so a verdict
    published by an earlier `execute_sql` call in this context would be inherited by the next tool's
    context and read back as that tool's outcome. A tool that never reaches `execute_guarded` — every
    model-backed one — has nothing to clear it, so a raising `list_datasources` was recorded with the
    previous query's refusal rule instead of `exception`.

    `execute_guarded` clears it too, on entry, for the calls that do reach it. Both are needed: that
    one covers a second query in one context, this one covers a different tool after a query.
    """
    from execute_sql import _last_outcome

    _last_outcome.set(None)
    # The same inheritance, for the resolved datasource: `list_datasources` after a schema call would
    # otherwise be recorded against the schema call's datasource.
    _resolved_datasource.set(None)
    # And for the missed names: a schema call's misses would otherwise be the next tool's.
    _call_misses.set(None)


def typed_outcome_overrides(ctx: Any) -> dict[str, Any]:
    """The `record_tool_call` overrides for a call whose Envelope classified itself (ACE-098).

    The transport runs the tool handler inside a `contextvars.Context` it owns and passes it here.
    That indirection is load-bearing: a ContextVar set inside `run_blocking`'s worker is invisible
    to the caller, because anyio gives the thread a copy — so reading the var directly at the
    recorder would read `None` on the one surface that records tool calls at all.

    Returns no outcome for every other tool — only the resolved `datasource`, when the handler
    published one (#328). The model-backed tools do not speak the Envelope (they return
    the older `{"error": {kind, remediation}}` body) and never reach `_emit`, so there is nothing
    typed to read and the body parse stays their path. `{}` means "derive it the way you always
    have", which is exactly what `record_tool_call`'s override seam already documents.

    The three come back as a group because that seam forces them to: stating any one replaces all
    three, so returning a partial dict would silently blank the other two.
    """
    from execute_sql import _last_outcome

    # The resolved datasource is an identity, not an outcome, so it rides independently of the trio:
    # the model-backed tools publish one and no outcome (#328).
    overrides: dict[str, Any] = {}
    resolved = ctx.get(_resolved_datasource)
    if resolved:
        overrides["datasource"] = resolved
    # The missed names ride independently too: a partial miss has no outcome to state.
    misses = ctx.get(_call_misses)
    if misses:
        overrides["missed"] = misses
    outcome = ctx.get(_last_outcome)
    if outcome is None:
        return overrides
    status, rule, kind, row_count = outcome
    success = status == "ok"
    return {
        **overrides,
        "success": success,
        # The rule the gate chose, straight off the `Refusal` — strictly more informative than the
        # status alone, and no longer a `json.loads` of our own output. A `failed` has a kind rather
        # than a rule, and records it: the status alone said `failed` for a syntax error
        # and a timeout alike. The rule comes first, so `audit_unavailable`'s skip in
        # `_record_tool_call`, which reads the rule off `error_kind`, is unchanged.
        "error_kind": None if success else (rule or kind or status),
        "row_count": row_count,
    }


def record_tool_call(
    *,
    name: str,
    arguments: dict[str, Any] | None,
    result_text: str | None,
    execution_ms: int | None,
    actor: str | None,
    raised: bool = False,
    source: str | None = None,
    thread_id: str | None = None,
    correlation_id: str | None = None,
    user_question: str | None = None,
    success: bool | None = None,
    row_count: int | None = None,
    error_kind: str | None = None,
    audit_id: str | None = None,
    org_id: str | None = None,
    datasource: str | None = None,
    missed: list[dict[str, Any]] | None = None,
    client_app: str | None = None,
) -> None:
    """Record one MCP tool call to the activity log. The HTTP transport (`mcp_http`) calls this once for
    **every** call to a tool it serves, including one refused before its handler ran: for arguments
    that do not fit the tool's `inputSchema` (`error_kind` `schema_invalid`) or for an organization
    it could not be placed in. A call naming no tool this caller can see has no row; the stdio server
    keeps no activity log. The audit-grade fields are server-observed; `success`/`row_count`/`error_kind` are derived from the
    result (a tool returns a refusal or failure body without raising, so `raised` alone would see
    almost nothing). The self-report fields (`user_question`/`agent_query`/`thread_id`) are whatever
    Claude supplied — may be None.
    **Best-effort locally; load-bearing on the served path** (ACE-097). Locally a logging failure
    must not break the tool and is warned about. Served, principle 7 makes the row part of the call:
    the write's failure is raised, and the tool call fails with it.

    The trailing parameters are an **override seam for an embedder that dispatches tool handlers
    itself** rather than through this package's transport. Each defaults to `None`, meaning *derive it
    the way this function always has* — so a caller that passes none of them gets byte-identical rows.

    Two groups, for two different reasons:

    - `source` / `thread_id` / `correlation_id` / `user_question` replace values that are otherwise read
      out of `arguments`, i.e. **self-reported by the model**. A caller that observed them directly can
      state them authoritatively, and the model can no longer influence how its own calls are grouped.
    - `success` / `row_count` / `error_kind` replace values otherwise **derived here by parsing
      `result_text`**. A caller that already classified the outcome passes it rather than handing over a
      result body to be re-parsed — and, more importantly, one that has *no* body to hand over can still
      record a failure. Without these, an outcome this function cannot see defaults to success, which is
      the one direction an audit log must never fail in. They are applied **as a group, and forced to
      be coherent**: state any one and the derived trio is replaced wholesale; an `error_kind` with no
      explicit `success` reads as a failure rather than defaulting to success; and a success never
      carries an error kind. So no combination of these arguments can write a row that says
      "succeeded" beside an error. **`raised=True` outranks all of them** — a call that threw is a
      failure whatever the caller passes, though it may still be given a more specific kind than the
      generic `"exception"`.
    - `audit_id` replaces the execution id otherwise **read out of `result_text`** (019). Same reason
      as the trio above and one more: a caller with no body to hand over can still record which
      execution this call was, and unlike the trio it can state nothing incoherent, because an
      identity makes no claim about how the call went.
    - `org_id` replaces the tenant otherwise stamped downstream from this process's context. A caller
      that read the tenant at the point which actually scoped the work states it, rather than leaving it
      to be re-read later from a context that may no longer be the same one. The fallback when that
      read finds nothing is the deployment-wide org, and for an audit row that is the wrong direction
      to fail in.
    - `missed` is the names the handler found the model lacked, each `{kind, name,
      did_you_mean}`, bounded here. Like `datasource` it is an independent override, not one of the
      coherent trio: a partial miss is still a success.
    - `client_app` is the calling app's name as the authenticated principal carries it
      (`Principal.client`, #737), cleaned here for the reason `basis` is bounded here. Never read off
      `arguments`: it comes from sign-in, not from anything the model sends. None is "not recorded".
    """
    args = arguments or {}
    derived_success, derived_row_count, derived_error_kind = True, None, None
    # This call's execution id (019), read off the same body as the trio below. Its own variable
    # rather than one of them because it states nothing about the outcome: it is read on `ok`,
    # `refused` and `failed` alike, and the coherence rules the trio is forced through do not apply.
    derived_audit_id: str | None = None
    # The refusal's own two sentences, for the reader of THIS log. `error_kind` says which rule fired;
    # these say what it fired on and what to do about it — "orders_archive is not declared in the
    # model", not just `table_scope`. Without them an administrator reading a conversation can tell a
    # server fault from a user fault but cannot act on either without shell access to the server log.
    #
    # Safe to store and to show BY CONTRACT, not by inspection: `guardrail.Refusal` requires both to
    # be value-free — never raw SQL, never driver text, never a data value — so this is the opposite
    # of `query_executions.error_detail`, which holds the driver's own words for the operator alone
    # and is deliberately never surfaced. That distinction is why a field for these could not simply
    # be added beside the driver text.
    derived_refusal_detail: str | None = None
    derived_refusal_remediation: str | None = None
    # The rule the BODY said fired, kept apart from `derived_error_kind` because the override block
    # below overwrites that one. It is what lets a stated outcome be checked for AGREEMENT with the
    # body rather than assumed to replace it — see the override block for why that distinction is the
    # whole difference between this feature working and not.
    body_refusal_rule: str | None = None
    if raised:
        derived_success, derived_error_kind = False, "exception"
    else:
        try:
            parsed = json.loads(result_text) if result_text else None
            if isinstance(parsed, dict):
                # Two body shapes reach this sink. `execute_sql` speaks the guardrail Envelope
                # (`status` + `refusal`/`failure`); the model-backed tools still return the older
                # `{"error": {kind, remediation}}`. All three must mark the call unsuccessful —
                # reading only one of them would silently log blocked or failed queries as
                # successes.
                failure, refusal = parsed.get("failure"), parsed.get("refusal")
                if parsed.get("status") == "failed" and isinstance(failure, dict):
                    derived_success = False
                    derived_error_kind = failure.get("kind") or "error"
                elif parsed.get("status") == "refused" and isinstance(refusal, dict):
                    # A refusal is `success=0`, which is what it was before the Envelope: the body
                    # then was `{"error": {"kind": "permission", …}}` and this sink read the `error`
                    # key. The Envelope moved the verdict into `refusal`, and reading only `failure`
                    # would have flipped every blocked query to `success=1` — so any dashboard
                    # counting blocked queries off `tool_calls.success` would silently go to zero on
                    # deploy. `error_kind` is the rule the gate chose (`table_scope`,
                    # `column_scope`, …), strictly more informative than the single `permission`
                    # the old body could say. "Successful" here means the caller's request was
                    # carried out, not that the server behaved correctly; a refusal is the server
                    # behaving correctly AND the request not being carried out.
                    derived_success = False
                    derived_error_kind = refusal.get("rule") or "refused"
                    body_refusal_rule = derived_error_kind
                    # Bounded on the same argument as the execution row's copy: the detail ECHOES
                    # identifiers the caller sent, so its length is caller-controlled even though its
                    # content is ours.
                    detail, remediation = refusal.get("detail"), refusal.get("remediation")
                    if isinstance(detail, str) and detail:
                        derived_refusal_detail = _bounded_audit_detail(detail)
                    if isinstance(remediation, str) and remediation:
                        derived_refusal_remediation = _bounded_audit_detail(remediation)
                elif isinstance(parsed.get("error"), dict):
                    derived_success = False
                    derived_error_kind = parsed["error"].get("kind") or "error"
                derived_row_count = parsed.get("row_count")
                # Outside the status branches above, because the envelope carries it on all three.
                found = parsed.get("audit_id")
                derived_audit_id = found if isinstance(found, str) and found else None
        except (ValueError, TypeError):
            pass
    if success is not None or row_count is not None or error_kind is not None:
        # Stating any one of the three replaces all three — and the result is forced to be coherent,
        # because an audit row that says "succeeded" beside an error kind is worse than either fact
        # alone. Two rules do that: naming an `error_kind` IS a statement of failure even with no
        # explicit flag (otherwise the outcome would default to success and reintroduce exactly the
        # row this seam exists to prevent), and a success cannot carry an error kind, so a caller that
        # states both loses the kind rather than writing the contradiction.
        derived_success = success if success is not None else error_kind is None
        derived_error_kind = None if derived_success else error_kind
        derived_row_count = row_count
        # **Kept when the stated outcome AGREES with the body, dropped when it does not.**
        #
        # This block used to clear them unconditionally, reasoning that a caller who states the
        # outcome is not offering these. That is true of a caller who CONTRADICTS the body, and
        # false of every real one: both surfaces state an outcome they derived from this same call,
        # so the unconditional clear meant the sentences were recorded on exactly one path — a
        # caller that hands over a body and states nothing — which is the path neither the served
        # MCP transport (`typed_outcome_overrides`) nor a consumer's own sink actually takes. The
        # column was therefore NULL on every production refusal while the unit tests, which state no
        # overrides, passed.
        #
        # Agreement is `derived_error_kind == body_refusal_rule`, and the failure it still guards is
        # unchanged: a stated success has no refusal to explain, and a stated kind naming a
        # DIFFERENT failure is describing something these sentences are not about.
        if derived_success or derived_error_kind != body_refusal_rule:
            derived_refusal_detail = derived_refusal_remediation = None
    if raised:
        # A raise outranks every override. `raised` is not a classification the caller is offering —
        # it is a fact this function was told about what the tool actually did, and no argument can
        # make a call that threw into a successful one. Without this, passing something as innocuous
        # as `row_count` alongside `raised=True` erased the exception and logged a success.
        # A more specific kind than the generic "exception" is still welcome, so a stated one stands
        # — read from the parameter rather than the derived value, because a caller who contradicts
        # themselves (`raised=True` with `success=True`) has already had the derived kind cleared by
        # the success rule above. Their success claim loses; their diagnosis has no reason to.
        derived_success = False
        derived_error_kind = error_kind or derived_error_kind or "exception"
        # Nothing to clear here: `raised` skips the body parse entirely (the `else` above), so a call
        # that threw has no sentences to begin with. Setting them to None again would be a line that
        # can never change anything.
    # An empty reply is a size of 0; only a call that raised, or sent no text at all, has none.
    result_chars = len(result_text) if result_text is not None and not raised else None
    rec: dict[str, Any] = {
        "ts": _now_iso(),
        "tool_name": name,
        "source": current_call_source() if source is None else source,
        "actor": actor,
        # The datasource the call RAN against when the handler published one (#328), else the argument.
        # `datasource_source` keeps what the argument alone used to show: whether the client named it.
        "datasource": datasource or _text_argument(args, "datasource"),
        "datasource_source": (
            "explicit"
            if _text_argument(args, "datasource")
            else ("resolved" if datasource else None)
        ),
        # Text only: a call refused by its schema can send any shape, and the record holds text.
        "sql": _text_argument(args, "sql"),
        "row_count": derived_row_count if isinstance(derived_row_count, int) else None,
        "execution_ms": execution_ms,
        "success": derived_success,
        "error_kind": derived_error_kind,
        "refusal_detail": derived_refusal_detail,
        "refusal_remediation": derived_refusal_remediation,
        "user_question": _bounded_self_report(
            user_question if user_question is not None else args.get("user_question")
        ),
        # the existing arg is the agent's framing of the query
        "agent_query": _bounded_self_report(args.get("raw_query")),
        # The choices behind the query, bounded here rather than by the caller — a bound the caller
        # applies is not a bound. Joins the two self-reported columns above: same provenance, same
        # trust.
        "basis": _bounded_basis(args.get("basis")),
        # The model the client says it is running. Read straight off the arguments like the two
        # above rather than exposed as a caller override: an embedder knows its own thread and its
        # own actor, but it is no better placed than we are to know what model the client is on.
        "client_model": _bounded_client_model(args.get("client_model")),
        # The example the client consulted (#376). Read off the arguments like the self-reported
        # fields above; the gate in `tool_execute_sql` is what checked the id before anything ran.
        # Only from `execute_sql`, the one tool that declares it and the one whose gate checked it: a
        # consumer tool carrying an `example` key of its own would otherwise write a claim nothing
        # verified into columns the migration says are NULL for every other tool.
        **(_example_claim(args.get("example")) if name == "execute_sql" else _NO_EXAMPLE_CLAIM),
        "thread_id": thread_id if thread_id is not None else _text_argument(args, "thread_id"),
        "correlation_id": (  # the turn (one user question)
            correlation_id if correlation_id is not None else _text_argument(args, "correlation_id")
        ),
        # The statement, where one ran. A plain override rather than one of the coherent trio: it is
        # an identity, so a stated value cannot contradict a derived one the way an outcome can.
        "audit_id": audit_id if audit_id is not None else derived_audit_id,
        # What the call was sent, less what has its own column and, on a core tool, less what core
        # does not declare; and what missed. Bounded here, like `basis`: a bound the caller applies
        # is not a bound.
        "arguments": _bounded_arguments(name, args),
        "missed": _bounded_missed(missed),
        # The true total, even when `missed` had to be cut.
        "miss_count": len(missed) if missed else None,
        # The size of the text the client received; a call that raised sent none.
        "result_chars": result_chars,
        "result_tokens_est": math.ceil(result_chars / 4) if result_chars is not None else None,
        "client_app": clean_client_name(client_app),
    }
    if org_id is not None:
        # Set rather than left absent, so `_record_tool_call`'s `setdefault` keeps it instead of
        # re-reading the tenant from this process's context later.
        rec["org_id"] = org_id
    _record_tool_call(rec)


#: How long a pause ends a conversation. Measured on a real deployment: of one person's consecutive
#: calls, 131 of 142 fell inside two minutes — working through a single question — and the rest were
#: a sparse tail at 38 minutes and beyond, with only three landing between. Thirty holds every one of
#: the 131 together and splits every clear break, which is the shape the data actually has rather
#: than a round number chosen for looking like one. It is a judgement and not a fact; re-measure it
#: before treating it as settled.
CONVERSATION_IDLE_MINUTES = 30


def _conversation_id_for(store: Any, org_id: str, actor: str | None, ts: str) -> str:
    """The conversation this call belongs to: the actor's most recent one, or a new one after a pause.

    **Why the server decides this and does not ask.** `thread_id` is the model's answer to the same
    question and cannot be relied on — asked in prose it arrives on a minority of calls, made
    required it arrives on all of them and collides, and handed back for echoing it is ignored. See
    `021_tool_calls_conversation.sql` for the measurements. This value is computed from the
    authenticated actor, their organization and the clock, none of which a caller can influence.

    **One indexed query per recorded call, on a connection that is already open.** The recorder holds
    a `Store` to write the row; this reads through the same one, so the cost is a lookup rather than a
    round trip. `idx_tool_calls_actor_recent` is `(org_id, actor, ts)` precisely so "the newest row
    for this actor" is a seek rather than a scan of their history.

    **An actor is required to continue a conversation, and `None` never continues one.** Presence auth
    records no actor, so every such call would otherwise chain onto the last one from anybody — which
    is the cross-person merge this design exists to make impossible. A row with no actor gets a fresh
    id each time: over-splitting, which is the safe direction.

    **Never raises.** A conversation id is an annotation on the audit row; the row is the thing that
    matters, and losing the whole record because the lookup failed would be a far worse trade. A
    failure mints a new id, which reads as a conversation boundary — visible and wrong, rather than
    silently attaching this call to somebody else's.
    """
    fresh = uuid.uuid4().hex
    if not actor:
        return fresh
    try:
        # **No `conversation_id IS NOT NULL` here, and that is a performance decision** (raised in
        # review). Filtering on it forces the engine to walk back through the actor's history looking
        # for a stamped row — and during the rollout window EVERY row behind them is unstamped, so
        # the seek this index exists to give degenerates into a scan of their whole past, on the
        # write path, exactly when the table is least prepared for it.
        #
        # Taking the newest row unconditionally is one seek, always. The semantics are unchanged: if
        # that row carries no conversation the answer is a boundary, which is what the filtered query
        # would have produced anyway — a stamped row cannot be older than an unstamped one, because
        # nothing writes conversations backwards.
        rows = store.query(
            "SELECT conversation_id, ts FROM tool_calls WHERE org_id = ? AND actor = ? "
            "ORDER BY ts DESC LIMIT 1",
            (org_id, actor),
        )
    except Exception:  # noqa: BLE001 — see the docstring: the row outranks its annotation
        _LOG.warning("could not read the previous call to continue a conversation", exc_info=True)
        return fresh
    if not rows:
        return fresh
    previous = dict(rows[0])
    # An unstamped previous call is a boundary, not an error: it is a row from before this column
    # existed, and there is no conversation on it to continue.
    if not previous.get("conversation_id"):
        return fresh
    gap = _minutes_between(previous["ts"], ts)
    if gap is None or gap > CONVERSATION_IDLE_MINUTES:
        return fresh
    return str(previous["conversation_id"])


def _minutes_between(earlier: str, later: str) -> "float | None":
    """Minutes between two stored timestamps, or None if either cannot be read.

    None means "cannot tell", and every caller treats that as a boundary rather than as zero — a
    timestamp this function cannot parse is not evidence that two calls belong together.
    """
    from datetime import datetime

    try:
        a = datetime.fromisoformat(earlier.replace("Z", "+00:00"))
        b = datetime.fromisoformat(later.replace("Z", "+00:00"))
    except (AttributeError, TypeError, ValueError):
        return None
    minutes = (b - a).total_seconds() / 60.0
    # **A negative gap is unknown, not small** (raised in review). `abs()` here would fold a clock
    # that went backwards — an NTP correction, a rolled-back VM, rows arriving out of order — into a
    # small positive number, and a small gap CONTINUES a conversation. So a stored time later than
    # the call being recorded would silently attach it to whatever came before. Time not moving
    # forward is exactly the case where the rule has no evidence, and the caller reads None as a
    # boundary: a new conversation, which is the direction that cannot merge anything.
    return None if minutes < 0 else minutes


def _record_tool_call(rec: dict[str, Any]) -> None:
    """Write a tool-call record through the DB sink (AGAMI_DB_URL) or the local jsonl.

    Served: the failure is raised, for the reason `_record_query` gives. Local: swallowed, and now
    logged rather than passed silently — the `except Exception: pass` this replaced was the quieter
    of the two swallows this spec closes, and the reason neither had been closed before is that they
    masked each other exactly: this one hid inside the transport's, and the transport's had nothing
    to catch once this one stopped raising. Removing either alone was a PR with no observable
    change, which is indistinguishable from not having done the work.

    The `audit_unavailable` exemption applies here too, and it has to. `_record_execution` skipping
    the query row is not enough on its own: the HTTP transport writes a tool-call row in a `finally`
    for EVERY call, so on that surface the row this exemption exists to avoid was written anyway,
    failed, and raised — replacing the clean fail-closed refusal with a transport error and losing
    the remediation that tells the operator what to restore. On the surface where an operator most
    needs it. Found by driving a real server whose store died under it; no unit test saw it, because
    the exemption looked complete at the one write path a unit test drives.

    Read off `error_kind` because that IS the rule for a refusal — `record_tool_call` derives it as
    `refusal["rule"]`. ACE-098 replaces that derivation with the typed refusal, and this check moves
    with it rather than needing its own signal."""
    if rec.get("error_kind") == RULE_AUDIT_UNAVAILABLE:
        return
    try:
        from store import Store

        store = Store.from_env()
        if store is None:
            _append_jsonl(TOOL_CALL_LOG, rec)
            return
        try:
            from contracts import ToolCallRecord
            from model_store import DbActivitySink

            rec.setdefault("org_id", _current_org_id())  # stamp the calling tenant onto the log row
            # Decided here rather than by the caller, on the store that is already open. It is the
            # one field on this row that neither the model nor the consumer can influence.
            rec.setdefault(
                "conversation_id",
                _conversation_id_for(store, rec["org_id"], rec.get("actor"), rec["ts"]),
            )
            DbActivitySink(store).record_tool_call(ToolCallRecord(**rec))
        finally:
            store.close()
    except Exception as exc:
        # `store_unavailable` is best-effort here for the reason `_record_execution` gives: the
        # store already failed this call, nothing ran, and raising from the transport's `finally`
        # would replace the "busy, try again" refusal with a transport error.
        if rec.get("error_kind") == RULE_STORE_UNAVAILABLE:
            _LOG.warning("tool-call audit write for store_unavailable failed: %s",
                         type(exc).__name__)
            return
        if _audit_is_load_bearing():
            raise
        _LOG.warning("tool-call audit write failed; the answer is unaffected", exc_info=True)


# ---------------------------------------------------------------------------
# Tool registry (name → (handler, description, inputSchema))
# ---------------------------------------------------------------------------

# The self-reported grouping ids — the same on EVERY tool, so the admin activity log can reconstruct
# the conversation (thread ▸ turn ▸ call) the MCP server never sees. Defined once and spread into each
# schema's `properties` so the wording can't drift between tools; SERVER_INSTRUCTIONS tells Claude to
# pass them on every call. All best-effort (omit if unknown).
_THREAD_ID_PROP = {
    "type": "string",
    "description": "A short id you generate ONCE per conversation and reuse on every tool call in it "
    "— lets the admin group a conversation's calls into one session.",
}
_CORRELATION_ID_PROP = {
    "type": "string",
    "description": "A short id you generate ONCE per USER QUESTION (a turn) and reuse on every call "
    "you make answering THAT question — lets the admin see 'user asked X → agent made N calls'. "
    "Start a fresh one when the user asks something new.",
}
_CLIENT_MODEL_PROP = {
    "type": "string",
    "description": "The AI model YOU are running, as you know it — recorded so an admin reading a "
    "run of calls can see what was driving them. Your own best account of it; nothing checks it.",
}
_USER_QUESTION_PROP = {
    "type": "string",
    "description": "The user's question, VERBATIM, that this call helps answer — recorded so an admin "
    "sees what was actually asked. Keep it the SAME across the calls answering one question.",
}

#: Off by default. `1/true/yes/on` promotes `thread_id` from an optional property to a REQUIRED one
#: on every tool declaring it. Flagged rather than simply switched on because the change cannot fail
#: softly — see `require_thread_id`.
THREAD_ID_REQUIRED_ENV = "AGAMI_REQUIRE_THREAD_ID"


def thread_id_is_required() -> bool:
    """Whether this deployment enforces `thread_id`. Read at build time, not at import, so a test or
    an embedding process can set it without re-importing the module."""
    return os.environ.get(THREAD_ID_REQUIRED_ENV, "").strip().lower() in {"1", "true", "yes", "on"}


def require_thread_id(registry: dict[str, dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """Return `registry` with `thread_id` marked required on every tool that declares it.

    **What this fixes.** `thread_id` is what groups a conversation's calls, and it is entirely
    self-reported: the activity-log directive in `SERVER_INSTRUCTIONS` asks for it on every call and
    ends "Best-effort; omit if unknown". Models take the omission. Measured on one deployment across
    two consecutive conversations: 2 of 10 calls carried one, then 0 of 8 — not one, including the
    first. Calls without it group into no conversation, so an activity view either fragments them
    into singletons (this server's behaviour) or, for a consumer that filters them, loses them.

    **Why the schema rather than better wording.** The directive is prose on a surface where the
    CLIENT supplies the prompt, and it has now produced 20% and then 0% compliance. The input schema
    is the one channel the server controls: the MCP SDK validates `arguments` against `inputSchema`
    before dispatch, and a model populates a field marked required. Measured after the change on the
    same client: 9 of 9 calls carried it, with distinct per-turn `correlation_id`s.

    **Why it is flagged, and why the default is off.** That same validation is the risk. A call
    omitting a required property never reaches its handler — it returns "Input validation error". So
    this either works, or it takes the tool out of service for that client. There is no degraded
    middle, and the measured omission rate before the change was up to 100%. A deployment should turn
    it on somewhere observed, confirm calls still land, and only then roll it forward. Existing
    deployments and every other consumer of this registry are unaffected until they opt in.

    **Why not derive the id server-side instead.** There is nothing to derive it from. The OAuth
    `sid` identifies one *authorization* and survives token rotation by design, so it would file
    every conversation a user ever has under a single thread; and the streamable-HTTP transport runs
    `stateless=True`, so there is no `mcp-session-id` either. The server holds no per-conversation
    fact — which is why the directive asks the model for one.

    Copy-on-write and name-preserving: `TOOLS` itself is never mutated, so a process that builds more
    than one server (tests do) cannot leak the requirement into a registry that did not ask for it. A
    tool that declares no `thread_id` is passed through untouched rather than having the property
    invented for it — marking a non-existent property required would fail every call to that tool
    forever.
    """
    out: dict[str, dict[str, Any]] = {}
    for name, meta in registry.items():
        schema = meta.get("inputSchema") or {}
        properties = schema.get("properties") or {}
        required = list(schema.get("required") or ())
        prop = properties.get("thread_id")
        if prop is None or ("thread_id" in required and "pattern" in prop):
            out[name] = meta
            continue
        # A blank id satisfies `required` without naming a conversation (#257). A pattern the tool
        # already declares is kept, so the promotion never widens what it accepts.
        out[name] = {
            **meta,
            "inputSchema": {
                **schema,
                "properties": {**properties, "thread_id": {"pattern": r"\S", **prop}},
                "required": required if "thread_id" in required else [*required, "thread_id"],
            },
        }
    return out


#: The input every org-scoped tool declares under a multi-tenant resolver, and the key core takes out of
#: a call's arguments before its handler runs.
ORG_ID_PROPERTY = "org_id"
_ORG_ID_PROP = {
    "type": "string",
    # Optional in the schema on purpose (a one-org caller may leave it out), so the description is the
    # only thing telling the model what happens when it does: a refusal, not a guessed org.
    "description": "The organization this call is for: an org_id from list_organizations. Send it on "
    "every call; it may be left out only when list_organizations returns exactly one organization. "
    "When you can reach more than one organization, a call without org_id is refused. If you do not "
    "know the id, call list_organizations first.",
}


def is_org_free(meta: dict[str, Any]) -> bool:
    """Whether a tool concerns no organization, so it neither declares nor is scoped by `org_id`.

    Opt-in by the literal `True`, like `read_only`: a tool is org-scoped unless its author said
    otherwise, so a new tool that forgot to say is placed in an org rather than run in none."""
    return meta.get("org_free") is True


def require_org_id(registry: dict[str, dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """Return `registry` with an optional `org_id` input on every tool that is not `org_free`.

    Applied by the transport only under a multi-tenant resolver (`ports.CallOrgResolver`); a
    single-tenant deployment never calls this, so its schemas stay byte-identical.

    **Optional, not required.** The MCP SDK validates arguments against the listed schema before
    dispatch, and a client keeps the definitions it fetched until the person reconnects. Required
    would answer every call from such a client with "Input validation error" — including callers who
    reach one organization and have nothing to choose. Optional lets the resolver decide: one
    reachable org needs no `org_id`; several, and a call naming none is refused with a remediation.

    Copy-on-write, like `require_thread_id`: `TOOLS` is never mutated. A tool that already declares
    its own `org_id` and is not `org_free` is refused at construction — the transport would take that
    argument away from it, so the tool would silently stop receiving it.
    """
    out: dict[str, dict[str, Any]] = {}
    for name, meta in registry.items():
        if is_org_free(meta):
            out[name] = meta
            continue
        schema = meta.get("inputSchema") or {}
        properties = schema.get("properties") or {}
        if ORG_ID_PROPERTY in properties:
            raise ValueError(
                f"tool {name!r} declares its own {ORG_ID_PROPERTY!r}; under a multi-tenant resolver core "
                f"owns that input. Mark the tool org_free if its org_id means something else."
            )
        out[name] = {
            **meta,
            "inputSchema": {
                **schema,
                "properties": {**properties, ORG_ID_PROPERTY: dict(_ORG_ID_PROP)},
            },
        }
    return out


def statement_limits(org_id: str | None = None) -> dict[str, int]:
    """The row cap and per-statement deadline enforced for an organisation — ``org_id``, or the
    current request's when omitted — computed the way the executor's own call computes them, so
    anything that shows them (the tool description, an admin screen) cannot disagree with the bound
    actually applied.

    Inside a call that already pinned its limits, and with ``org_id`` omitted, the pin is returned
    rather than a fresh resolution: that is the number this call is enforcing, even if the provider
    would now answer differently. Passing an ``org_id`` — even the current request's own — always asks
    the provider afresh, because the pin records numbers and not whose they are; a caller that wants
    what this call enforces omits the argument."""
    import execute_sql

    pinned = execute_sql._statement_limits.get()
    if org_id is None and pinned is not None:
        max_rows, timeout_s = pinned
    else:
        max_rows, timeout_s = _effective_statement_limits(org_id)
    return {"max_rows": max_rows, "timeout_s": timeout_s}


def statement_limit_defaults() -> dict[str, dict[str, int]]:
    """What applies to an organisation with no limits of its own, and what we recommend.

    ``deployment`` is the operator's environment (``AGAMI_SQL_MAX_ROWS`` / ``AGAMI_SQL_TIMEOUT_S``);
    ``recommended`` is the shipped default (1000 rows, 30 seconds). They are the same number until an
    operator moves the environment, which is why an admin screen needs both: "reset to default" means
    the deployment value, while "recommended" is advice that holds on any deployment."""
    import execute_sql

    return {
        "deployment": {
            "max_rows": execute_sql._row_cap_from_env(),
            "timeout_s": execute_sql._timeout_s_from_env(),
        },
        "recommended": {
            "max_rows": execute_sql._DEFAULT_MAX_ROWS,
            "timeout_s": execute_sql._DEFAULT_TIMEOUT_S,
        },
    }


def _execute_sql_limits_sentence() -> str:
    """The limits, stated to the client before it writes SQL (#326), for the current organisation.

    The description used to name "the deployment row ceiling" and "a per-statement deadline" without
    either number, so a client learned them by being refused — a warehouse round trip and a retry
    each time. The registry is built once, at import, when no organisation is known; the numbers in
    it are then REPLACED per caller at list-tools time by `tool_description`, because with a
    per-organisation limit (#329) the start-up numbers can be wrong for the organisation reading them."""
    limits = statement_limits()
    return (
        # "Refused", not "cancelled": some executors can only stop waiting at the bound, and the claim
        # the client relies on is that no answer comes back — not what happens to the work behind it.
        f"Limits in force for you: a result over {limits['max_rows']:,} rows is refused, and so is "
        f"a statement still running after about {limits['timeout_s']}s. Plan for both before "
        "running: bound a listing with ORDER BY and LIMIT, and group a breakdown more coarsely or "
        "filter its time range first.\n"
    )


# The sentence as the registry was built with it, at import, with no organisation known. Kept by name
# so `tool_description` can find exactly this text and swap in the caller's numbers — matching the
# import-time string rather than re-rendering it means an operator changing the environment after
# start-up cannot make the search miss.
_EXECUTE_SQL_LIMITS_AT_IMPORT = _execute_sql_limits_sentence()


def tool_description(name: str, description: str) -> str:
    """A tool's description as THIS caller should read it.

    Only `execute_sql` varies: it states the row cap and deadline, and those are per organisation
    (#329), so the import-time numbers are replaced with the current request's. Called by both MCP
    servers at list-tools time, inside the request whose organisation is already set. A description
    without the import-time sentence — a consumer's own `execute_sql` under that name — is returned
    untouched, because rewriting text we did not write would be reshaping someone else's tool.

    A client caches the list for its session, so a changed limit reaches new sessions; an existing one
    meets the new numbers in the refusal, which re-resolves them per call."""
    if name != "execute_sql" or _EXECUTE_SQL_LIMITS_AT_IMPORT not in description:
        return description
    return description.replace(_EXECUTE_SQL_LIMITS_AT_IMPORT, _execute_sql_limits_sentence())


def tool_title(name: str, meta: dict[str, Any]) -> str:
    """The human-readable title a tool advertises: the entry's own `title` when it declares one,
    else its name as a sentence (`list_datasources` -> "List datasources"). Every tool gets one
    because Claude's connector directory rejects a tool without a title, and a consumer tool
    registered without one should not be the reason a deployment cannot be listed."""
    title = meta.get("title")
    if isinstance(title, str) and title.strip():
        return title.strip()
    # Only the first letter changes: `.capitalize()` lowercased the rest, so `get_SQL_examples`
    # became "Get sql examples".
    sentence = name.replace("_", " ").strip()
    return sentence[:1].upper() + sentence[1:]


def tool_annotations(meta: dict[str, Any], name: str | None = None) -> dict[str, Any]:
    """The MCP tool annotations a registry entry advertises, in the spec's field names. Called by
    both MCP servers at list-tools time so the two transports state the same hints.

    All three hints are always stated, because the directories that review them read an omitted
    hint as a missing one: ChatGPT's app directory requires `readOnlyHint`, `destructiveHint` and
    `openWorldHint` as explicit booleans on every tool, and Claude's connector directory flags a
    tool that states neither a read nor a write hint.

    `read_only: True` becomes `readOnlyHint` with `destructiveHint` off — the spec defaults that one
    to ON, so leaving it implicit would contradict the read-only claim. The hints are what a client's
    confirmation policy keys off: Gemini Enterprise assumes an un-annotated tool can mutate data and
    asks the person before each call, so a reading tool without the hint costs a prompt per query,
    per distinct argument set. `destructive: False` marks a write whose effects only add, and
    `open_world: False` a tool confined to the configured datasource and model.

    A claim the entry does not make is stated at the spec's own default, the cautious end: not
    read-only, destructive, open-world. That is deliberate, not a guess about the tool. The server
    cannot tell a write from a read, or an additive write from an overwrite, except by what the
    tool's author says, and each hint lowers a client's caution only when it is false (or, for
    `readOnlyHint`, true). So a missing claim keeps exactly the caution a client applied when
    nothing was stated, and lowering it takes the literal bool: a config-sourced `"false"` string
    or a falsy number is not a claim. A consumer write that only adds (feedback, say) passes
    `destructive=False` rather than being guessed into it. Every core tool carries `read_only`
    because every one reads — the three model lookups by construction, `execute_sql` by the guard,
    which admits one SELECT and nothing else — and `open_world: False` for the reason on its entry.

    With `name`, the annotations also carry the tool's `title` (see `tool_title`)."""
    read_only = meta.get("read_only") is True
    hints: dict[str, Any] = {
        "readOnlyHint": read_only,
        # A read cannot destroy; for a write, only its author's literal False says it only adds.
        "destructiveHint": not read_only and meta.get("destructive") is not False,
        "openWorldHint": meta.get("open_world") is not False,
    }
    if name is not None:
        hints = {"title": tool_title(name, meta), **hints}
    return hints


TOOLS: dict[str, dict[str, Any]] = {
    "list_datasources": {
        "title": "List datasources",
        "handler": tool_list_datasources,
        # Advertised as the MCP hints; see `tool_annotations` for why and for the bar a tool must
        # clear to carry each. Read-only: it lists the datasources the deployment's models name.
        # Closed-world: the list is this deployment's own configuration, never anything outside it.
        "read_only": True,
        "open_world": False,
        "description": (
            "List the datasources this deployment serves. Each entry carries `datasource`, "
            "`database_type`, `engine` and `table_count`, plus the `description` its model declares WHEN it "
            "declares one — enough to route a question without pulling a schema per candidate. "
            "`engine` is the dialect the MODEL declares and is what any `dialect_rules` here were "
            "chosen by; `database_type` is that engine as a lowercase label (`postgres`, "
            "`redshift`, …). When the model declares no single engine, `engine` is absent and "
            "`database_type` is empty on a served deployment or taken from the local "
            "credentials. On an engine "
            "with known gaps the entry also carries `dialect_rules` — what it rejects and what to "
            "write instead — sent here once rather than on every schema call. "
            # `description` is conditional on the served path and absent on the local one, so it is
            # the one field here a client must not assume: the whole point of this tool is routing
            # without a schema call, and an agent that treats a missing key as an error re-adds the
            # call. `database_type` and `table_count` are unconditional on both paths.
            "A datasource whose model declares no description still routes on its name. "
            "Call this first when the datasource is not yet known; the others accept an "
            "optional `datasource`. "
            # Both fields have always shipped and neither was described, so an agent had no reason
            # to look for them: the dialect was guessed and the schema call was made blind.
            "`database_type` is the SQL dialect to write in — take it from here rather than "
            "assuming one. `table_count` tells you which verbosity get_datasource_schema will "
            "land in before you call it (it sizes itself by subject-area count under a char "
            "budget), so on a large datasource scope with `area` or `dataset_names` up front "
            "instead of paying for a downgraded payload and then re-asking."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "user_question": _USER_QUESTION_PROP,
                "client_model": _CLIENT_MODEL_PROP,
                "thread_id": _THREAD_ID_PROP,
                "correlation_id": _CORRELATION_ID_PROP,
            },
            "additionalProperties": False,
        },
    },
    "get_datasource_schema": {
        "title": "Get datasource schema",
        "handler": tool_get_datasource_schema,
        # Read-only and closed-world: it returns the configured semantic model for one datasource,
        # and reads nothing but that model.
        "read_only": True,
        "open_world": False,
        "description": (
            "Fetch the semantic model for a datasource, sized to fit context. Narrow it two "
            "ways: `area` to one subject area; `dataset_names=[...]` to those tables, which also "
            "returns their joins and the metrics that apply to them — so that is the call to "
            "make before writing SQL. Give neither for the whole datasource. Cross-area metrics "
            "come back at every level. `query` and `metric_names` pick which metrics come back "
            "in full detail; they do NOT narrow. `metric_index` lists every described metric in "
            "the current scope, and the response reports that scope; "
            "`metrics_without_description` counts the rest, which come back in full with their "
            "tables and are matched by `query`. `mode=auto` (default) picks "
            "verbosity (full/summary/index) under a char budget. `domain_context` carries the "
            "datasource.md / USER_MEMORY.md context — the full glossary only without `area`/`dataset_names`; "
            "scoped calls carry the terms for their tables. Use metric `calculation`/`binding` VERBATIM (`binding` is "
            "already this deployment's dialect). `ambiguities`, when present, lists questions the "
            "model owner marked as having more than one meaning, opened by this reply's scope, and "
            "`ambiguity_signposts` the ones it reaches without opening; see the server instructions "
            "and `ambiguities_note` for what to do. "
            # These four ride in the table context on every call and were described nowhere, so a
            # declared filter was first met on the receipt — after the statement it belonged in had
            # already run. Naming them here puts them in front of the agent while it writes SQL.
            "Each table in scope also carries its declared `default_filters`, `relationships`, "
            "`caveats` and `value_transforms`. An entry in `default_filters` is the org's own "
            "definition of what that table means and is NOT applied to your SQL — read them HERE, "
            "while you are writing the statement, rather than meeting them on the receipt "
            "afterwards. A column's `placeholders` lists stored values a person said stand for "
            "something else (`meaning` unknown / current / not_set), each with `how` to write the "
            "SQL for it; follow it, as nothing filters them for you. "
            "When the datasource has stored examples the response also carries "
            "`prompt_examples`: how many are `stored`, and a reminder to fetch them with "
            "get_prompt_examples, which ranks them — no example is sent here. The response names "
            "the engine under `dialect` and points at list_datasources for its `dialect_rules` "
            "(what that engine rejects, and what to write instead) rather than repeating them on "
            "every call; fetch them once per datasource and follow them when writing the SQL. "
            # Here and not only in the server instructions: a host may weight those below its own,
            # and the moment a name is chosen is the moment this description is being read.
            "A name the model lacks comes back with `did_you_mean` and sometimes a `hint`. "
            "Retry with a suggestion only when it names the same thing the user asked for; "
            "otherwise say the model does not carry it, since a name can be missing on purpose. "
            "To see what exists, call with `area` for its tables (without scope lists only the "
            "areas). Never retry with another guessed name."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "datasource": {
                    "type": "string",
                    "description": (
                        "Datasource name — call list_datasources first if you do not know it. "
                        "Omitting it resolves to the active profile locally, or to the sole "
                        "served datasource; where several are served there is no default."
                    ),
                },
                "mode": {
                    "type": "string",
                    "enum": list(_SCHEMA_MODES),
                    "description": "Verbosity; default auto (sized by subject-area count + char budget).",
                },
                "area": {
                    "type": "string",
                    "description": (
                        "Scope to one subject area: its tables and metrics, plus the "
                        "cross-area metrics. A `subject_areas[].name` exactly as a previous "
                        "response gave it."
                    ),
                },
                "dataset_names": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": (
                        "Scope to these tables — full field-level detail, their joins, and the "
                        "metrics that apply to them. Narrowest scope. Bare table "
                        "names (no schema), exactly as listed; case-sensitive."
                    ),
                },
                "column_groups": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": (
                        "With `dataset_names`: full detail for these column groups of a wide "
                        "table. A wide table's reply lists its groups (description + column names, or a count if long) "
                        "and sends only key, metric and caveat columns in full; name a group to get "
                        "the rest. A bare group name applies to every requested table; "
                        "`table.group` to one."
                    ),
                },
                "ambiguity_names": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": (
                        "Declared ambiguities to return in full, by name: what an "
                        "`ambiguity_signposts` entry's `open` asks for. Alone, the reply is just "
                        "those entries."
                    ),
                },
                "query": {
                    "type": "string",
                    "description": (
                        "The user's NL question — lexically RANKS which metrics get full detail. "
                        "Does not scope; use `area` or `dataset_names` for that."
                    ),
                },
                "metric_names": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": (
                        "Return full detail for these named metrics. Selects detail; does not "
                        "scope. Keys of `metric_index`, or a `metrics` entry's `selector` (its "
                        "`name` when it has none), copied exactly — a name two areas share is "
                        "keyed `name (area)` or `name (cross-area)`."
                    ),
                },
                "user_question": _USER_QUESTION_PROP,
                "client_model": _CLIENT_MODEL_PROP,
                "thread_id": _THREAD_ID_PROP,
                "correlation_id": _CORRELATION_ID_PROP,
            },
            "additionalProperties": False,
        },
    },
    "get_prompt_examples": {
        "title": "Get example queries",
        "handler": tool_get_prompt_examples,
        # Read-only and closed-world: it ranks the curated examples stored with the model, and
        # reads nothing else.
        "read_only": True,
        "open_world": False,
        "description": (
            "Fetch the curated few-shot NL→SQL examples for a datasource, ranked by the question and "
            "capped (`top_k`, default 10), each with its `area`. "
            "Use before generating SQL to ground dialect and house style; match on the question, "
            "then reuse the tagged tables/columns/SQL. Each example carries "
            "a stable `id` — send one of them as `example.id` on execute_sql, with `example.use` "
            "'followed' or 'shown_only' (a hosted deployment refuses a statement without it), and "
            "cite it as a `basis` ref too when you followed it. "
            "Pass the user's question as `query`, and the metrics it uses as `metric_names`."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "datasource": {
                    "type": "string",
                    "description": (
                        "Datasource name — call list_datasources first if you do not know it. "
                        "Omitting it resolves to the active profile locally, or to the sole "
                        "served datasource; where several are served there is no default."
                    ),
                },
                "query": {
                    "type": "string",
                    "description": "The user's NL question — ranks examples by word overlap.",
                },
                "area": {
                    "type": "string",
                    # The handler has always passed this through and `select_examples` has always
                    # implemented it (`area = ? OR area IS NULL` — the area PLUS the cross-area
                    # bucket). It was simply absent from this schema, and `additionalProperties`
                    # is false, so no compliant client could ever send it and the branch was dead
                    # on every call. By step 3 of the documented flow the agent has already chosen
                    # a subject area, so it knows what to pass.
                    "description": (
                        "Narrow to one subject area. A served deployment returns that area "
                        "plus the cross-area examples; the local file path has no cross-area "
                        "bucket on disk, so it returns that area alone. Omit it for the top "
                        "examples across ALL areas. A `subject_areas[].name` exactly as "
                        "get_datasource_schema gave it; a misspelt one is refused, never widened."
                    ),
                },
                "top_k": {
                    "type": "integer",
                    "description": (
                        "Max examples to return. Applied on a served deployment (default 10, "
                        "within a ~20,000-char budget); the local file path returns the curated "
                        "YAML whole and ignores it."
                    ),
                },
                "metric_names": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": (
                        "Metric names the question uses, as get_datasource_schema gave them. "
                        "Examples tagged with more of them rank first; an example tagged with "
                        "several metrics is found under any one of them. Only the first 100 "
                        "distinct names are used."
                    ),
                },
                "user_question": _USER_QUESTION_PROP,
                "client_model": _CLIENT_MODEL_PROP,
                "thread_id": _THREAD_ID_PROP,
                "correlation_id": _CORRELATION_ID_PROP,
            },
            "additionalProperties": False,
        },
    },
    "execute_sql": {
        "title": "Run read-only SQL",
        "handler": tool_execute_sql,
        # Read-only: the guard admits one SELECT and nothing else (the audit row it writes is the
        # server's own record, not a change to the caller's data). Closed-world: it runs against
        # the one configured datasource, and the guard refuses the SQL that reaches past it
        # (`dblink`, `OPENROWSET`, `EXTERNAL_QUERY`, server-file reads).
        "read_only": True,
        "open_world": False,
        "description": (
            "Execute a single read-only SELECT / WITH...SELECT against the datasource. "
            "Executed by execute_sql.py — locally on a skill install, on the server for a hosted "
            "deployment (where the SQL and its result rows are recorded in the activity log). "
            "THREE outcomes, and every one of them carries a `receipt` and an `audit_id`.\n"
            "  {status:'ok', columns, rows, row_count, units, markdown, sql, execution_ms, "
            "receipt, audit_id} — `markdown` is the table to display verbatim, exact numbers "
            "already formatted, so never retype a figure out of `rows` by hand.\n"
            "  {status:'refused', refusal:{reason, rule, detail, remediation}, receipt, audit_id} "
            "— OUR decision, so it always names a fix, and which fix depends on the rule. On "
            "`column_scope` and `table_scope` it is usually yours to make: the schema you already "
            "hold says what that table declares, and a `column_scope` `remediation` lists it for "
            "the tables your statement reads, so rewrite with declared names and retry. When "
            "nothing declared can answer, tell the user the model does not carry that column — "
            "do not relay the list. On every other rule the "
            "`remediation` IS the fix: relay it, it says how to get an answer. "
            "SELECT-only is enforced, so DML/DDL/multi-statement arrive here, as "
            # "The row limit", with no owner and no number: the next sentence states the number that
            # applies to this caller, and naming "the deployment" here would advertise a second cap
            # whenever an organisation has its own (#329).
            "do an out-of-scope table or column, a per-statement deadline, and a result larger "
            "than the row limit (refused rather than trimmed, so a partial answer never arrives "
            "looking whole).\n"
            # The numbers behind the two limits above (#326); see `_execute_sql_limits_sentence`.
            # Replaced per caller at list-tools time (#329); see `tool_description`.
            + _EXECUTE_SQL_LIMITS_AT_IMPORT
            +
            # The failure channel shipped from the start and the description documented two of the
            # three statuses, so a client met this shape for the first time at the moment it was
            # least able to reason about it. The kinds are `guardrail.FailureKind`.
            "  {status:'failed', failure:{kind, message}, receipt, audit_id} — the DATABASE's "
            "outcome rather than ours, so unlike a refusal it names no fix and `message` is "
            "value-free. `kind` is one of syntax, column_not_found, table_not_found, permission, "
            "auth, network, dsn, driver_missing, timeout, sign_in_required, other. On syntax / "
            "column_not_found / table_not_found the schema you already hold is enough to repair "
            "it: correct the statement and retry SILENTLY, without narrating the retry or echoing "
            "the failed SQL. auth / dsn / driver_missing / permission are deployment configuration "
            "and retrying cannot help — say what is wrong and stop. sign_in_required is the "
            "person's own sign-in, not the deployment: nothing is broken, so do not retry and do "
            "not describe the database or the connection as failing — relay the message, which "
            "tells them to sign in again (reconnect the connector) and start a new conversation. "
            "A `timeout` here is the server giving up on an unresponsive executor, which is not "
            "the same as the per-statement deadline above and does not on its own mean the query "
            "was too broad.\n"
            # The declared-filter clause. Spec ids stay in comments like this one — this string
            # ships to every client, and an id only resolves inside the spec repo.
            "A table's declared `default_filters` are NOT applied to your SQL — if a filter "
            "matters to the question, write it into the statement yourself. get_datasource_schema "
            "returns them per table, so they are readable before you write the SQL, and the "
            "receipt reports which ones you actually applied.\n"
            "THE RECEIPT — five sections, columns / tables / joins / aggregates / assumptions, "
            "each `{items, undetermined}`. `items` is what was established; `undetermined` is a "
            "sentence naming what that section did NOT establish, so an empty `items` with a "
            "non-null marker means NOT CHECKED and an empty `items` with a null marker means "
            "checked and clean.\n"
            "`receipt.joins.items` — one entry per join the STATEMENT wrote, each "
            "`{predicate, from_to, resolves_to, scope, status}` (`resolves_to`: the two tables "
            "a CTE endpoint stands for, when it hands one back row for row; else null) plus the "
            "matched declaration's `{name, "
            "cardinality, confidence, origin, review_state, cross_schema, on, via, summary}` — "
            "that second key "
            "set is always PRESENT and every one of it is null unless status is 'declared', because an item that matched nothing "
            "must assert nothing about a relationship it did not match. `via` (the column(s) the "
            "join goes through) and `summary` ('<table> linked to <table> through <column>') are "
            "set only when the model declares several links between those two tables: say which "
            "one with the answer. Status is declared (the "
            "predicate it wrote "
            "matches the relationship named on `name`) / undeclared (it matches none, or wrote no "
            "predicate to match, AND every declaration between its two tables was one we could "
            "read) / undeclarable (an endpoint is a relation the statement bound for itself) / "
            "undetermined (the join could not be read, or a declaration about it could not be — "
            "NOT a claim that the model does not declare it; that gap is on the section's own "
            "`undetermined` sentence). A join's review_state is null when its status is not "
            "'declared', which is 'no declaration matched this join' and NOT 'nobody signed it "
            "off'.\n"
            "`receipt.columns.items` — TWO kinds of entry, and `kind` says which. kind 'output' is "
            "one per value the statement RETURNS, each `{kind, column, scope, status}` plus the "
            "matched metric's `{name, area, definition_prose, expression, confidence, origin, "
            "review_state}`, with status matched (the value computes that declared "
            "metric) / unmatched (every declared binding was read and none of them is this value, "
            "i.e. the number is NOT the org's agreed definition — say so) / computed_differently "
            "(a declared metric reads the same columns with the same kind of aggregate but is "
            "written differently, and the two "
            "were not compared — NOT a claim either way, so do not call the number wrong) / "
            "undetermined (it could not be told, and `reason` says why in one phrase — a step "
            "that depends on row order, a UNION, a shape the check does not model (a FULL join, "
            "a window over filtered rows, an outer-join condition its aggregate lets NULL rows "
            "past), a running total or other window calculation over a metric, a declared "
            "binding that could not be parsed — NOT a claim that no metric "
            "matches). An unmatched or computed_differently item may carry a `reason` too (a "
            "row count on a table whose rows repeat per record): say it. A number is followed through every CTE and "
            "subquery to where it is computed, and its restrictions are collected from every "
            "step. Every metric key is null "
            "unless status is 'matched' (`missing_conditions`, `missing_tables` and `built_from` "
            "are the exceptions, below). A "
            "matched item also carries `restrictions` — the "
            "conditions its rows were counted over beyond the metric's own (WHERE, inner-join ON, "
            "its own FILTER/CASE; [] means the metric's whole definition) — and `result_filters` "
            "(HAVING/QUALIFY, applied after counting; a LIMIT is not listed): name the slice "
            "with the metric, e.g. "
            "'change requests, counted only where state = ...'. A matched item's "
            "`joins_not_declared` names a join its rows went through that the semantic model "
            "does not declare: say so beside the metric ([] with restrictions [] is the plain "
            "metric). On any other status, "
            "`missing_conditions` names a metric computing this value whose own condition the "
            "statement does not apply, `missing_tables` a metric whose tables the statement did "
            "not all read, and `built_from` the metric a number is built on (e.g. an average of "
            "a per-day total: {metric, aggregate, by, restrictions, joins_not_declared}; `by` "
            "null means the grouping could not be read) — say "
            "'built from <metric>, <aggregate> by <by>', with its restrictions ('counted only "
            "where …') and joins, never that it is the metric. When the section's `undetermined` "
            "says an item lists only some of its conditions or joins, say the list is partial. A "
            "value compared with a sensitive column reads `<withheld>`. "
            "kind 'reference' is one per column the statement READ, "
            "`{kind, column}` plus `sensitive: true` where it applies, and it never carries a "
            "metric.\n"
            "`receipt.tables.items[].scan_risk` — a sentence, or null, when that table is large "
            "(about a million rows or more) and the statement pulls it in from the outer side of a "
            "join from a smaller table: tell the user, and offer the faster-shaped query it "
            "suggests. Advisory, never a refusal.\n"
            "`receipt.tables.items[].filters` — one entry per declared `default_filters` of that "
            "table reference, each `{expr, status}` with status applied / omitted / undetermined, "
            "per REFERENCE and scoped by the sibling `scope` field ('main' or 'cte:<name>', each "
            "carrying a trailing '#<n>' arm number when that scope is one of two or more arms of a "
            "UNION / INTERSECT / EXCEPT, or 'subquery', which never takes one) — because a filter "
            "satisfied inside a CTE body is not satisfied for the statement reading it, and a "
            "filter applied in one arm is not applied in another. Nothing applied them for you, so "
            "an `omitted` or `undetermined` one is a real gap between what the org means by that "
            "table and what the answer counted.\n"
            "`receipt.aggregates.items` — one entry per aggregate the statement computes, each "
            "`{aggregate, scope, status, result_affected, joins, findings, reason}` with status "
            "multiplied / not_multiplied / undetermined, and `scope` the same arm label the "
            "`tables` entries carry. A `multiplied` one means a join multiplied the rows behind "
            "THAT number and `joins` names the join. `result_affected` says whether the duplication "
            "can have changed the value: false when nothing multiplied or every multiplying finding "
            "is `fan_out_invariant` (a MIN, MAX, boolean fold or DISTINCT aggregate under a fan), "
            "so "
            "do not warn about the duplication; true when any finding is a fan or chasm trap (a "
            "MIN or MAX under a chasm reads true) — say which number and which join, and that "
            "whether it is wrong depends on what they asked for, because the same total is right "
            "for line-item exposure and wrong for order revenue; null when undetermined, including "
            "an immune aggregate that also reads a subquery or CTE. `undetermined` means the check "
            "could not "
            "resolve what the aggregate reads (a `COUNT(*)`, an unqualified column, a CTE the walk "
            "does not enter) or a join behind it has no declaration settling its cardinality, so "
            "do NOT report it as clean. Its sibling `findings` is a different "
            "question — whether the arithmetic is meaningful at all — and a number can be "
            "un-multiplied and still meaningless.\n"
            "OPTIONALLY send `basis` — the choices behind this query, each with why. Recorded for "
            "the admin activity log beside the statement; never checked against your SQL.\n"
            # #364. Stated here as well as in the refusal, so a client passes it before it is refused.
            "On a hosted deployment, ALWAYS send `model_version` — the value the "
            "get_datasource_schema response you wrote this statement from carried. A statement "
            "with a different one, or none, is refused on rule `stale_model`: the model changed "
            "since you read it, so fetch the schema and examples again and rewrite before retrying.\n"
            # #376. The choice this asks for is deliberately not "which example did you follow".
            "On a hosted deployment whose datasource has stored examples, ALSO send `example`: an "
            "`id` get_prompt_examples returned and `use` — 'followed' or 'shown_only'. Pick the "
            "closest example; if none answers the question, say 'shown_only' and write the SQL "
            "from the schema. Never bend the SQL to fit an example. Without it the statement is "
            "refused on rule `example_required`."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "sql": {"type": "string", "description": "One SELECT or WITH...SELECT statement."},
                # Optional in the schema on purpose (#364): a required property that is missing fails
                # validation before the handler runs, with a message that names no fix. The handler
                # refuses the omission instead, and its refusal says what to fetch.
                "model_version": {
                    "type": "string",
                    "description": (
                        "The `model_version` from the get_datasource_schema response this statement "
                        "was written from. Required on a hosted deployment."
                    ),
                },
                # Optional in the schema for `model_version`'s reason, and `use` carries no `enum`
                # for `BASIS_KINDS`' — both are checked in the handler, whose refusal names the fix.
                "example": {
                    "type": "object",
                    "description": (
                        "Required on a hosted deployment when the datasource has stored examples. "
                        "`id`: one id get_prompt_examples returned for this question (the closest "
                        "match). `use`: 'followed' if this statement is based on that example, "
                        "'shown_only' if none of the examples answers this question."
                    ),
                    "properties": {
                        "id": {"type": "string"},
                        "use": {"type": "string"},
                    },
                },
                "datasource": {
                    "type": "string",
                    "description": (
                        "Datasource name — call list_datasources first if you do not know it. "
                        "Omitting it resolves to the active profile locally, or to the sole "
                        "served datasource; where several are served there is no default."
                    ),
                },
                "area": {
                    "type": "string",
                    "description": "Subject area — scopes the fan/chasm pre-flight and the scope/PII gates.",
                },
                "raw_query": {
                    "type": "string",
                    "description": "Your (the agent's) framing of THIS sub-query — recorded for the "
                    "admin activity log. Your refinement goes here, NOT in user_question.",
                },
                "user_question": {
                    "type": "string",
                    "description": "The user's ORIGINAL question, VERBATIM. Keep it the SAME across every "
                    "query you run to answer one question — do not replace it with your refinement (that "
                    "goes in raw_query). Recorded so an admin sees what was actually asked.",
                },
                "client_model": _CLIENT_MODEL_PROP,
                "thread_id": _THREAD_ID_PROP,
                "correlation_id": _CORRELATION_ID_PROP,
                # Deliberately a bare array: no `items` schema, no `maxItems`. The MCP SDK validates
                # every call against this schema BEFORE the handler runs, so any constraint here
                # refuses the whole query rather than bounding the field — a 260-character `ref` is
                # an ordinary IN-list predicate, and losing the user's answer over an advisory note
                # is the opposite of what this field is for. `_bounded_basis` is the bound, which is
                # also the only place a bound belongs: it truncates and records that it did.
                # Validation is per-item and runs on the event loop, so an items schema also made a
                # max-size body cost seconds of everyone else's latency.
                "basis": {
                    "type": "array",
                    "description": "OPTIONAL. What you based this query on: objects of {kind, ref, "
                    "why}. kind is one of example, table, join, metric, entity, glossary, filter, "
                    "date_range; ref is what you chose (the example id, the table or metric name, "
                    "the predicate); why is one short sentence, carrying no values from the data "
                    "that the SQL does not. Over-long or unknown entries are trimmed, not refused.",
                },
            },
            "required": ["sql"],
            "additionalProperties": False,
        },
    },
}

#: The parameters each of core's own tools declares, as core defines them (#625): what
#: `_bounded_arguments` records for that tool. Taken here, at import, because `TOOLS` is the shared
#: registry a consumer extends: the schema dicts are the same objects a consumer may add a property
#: to later, and reading them at record time would count that addition as core's. Names only, and
#: frozen, so nothing done to `TOOLS` afterwards can widen it.
_CORE_DECLARED_ARGUMENTS: Mapping[str, frozenset[str]] = MappingProxyType(
    {
        name: frozenset(meta["inputSchema"].get("properties") or ())
        for name, meta in TOOLS.items()
    }
)


def register(
    name: str,
    handler: Callable[[dict[str, Any]], str],
    description: str,
    inputSchema: dict[str, Any],
    read_only: bool = False,
    org_free: bool = False,
    destructive: bool = True,
    open_world: bool = True,
    title: str | None = None,
) -> None:
    """Add a tool to the shared TOOLS registry — the supported consumer extension point.

    Raises on a duplicate name so a consumer can't silently shadow a core tool (e.g. execute_sql).
    Note create_app merges a consumer's extra tools over a *copy* of TOOLS; register() mutates the
    module global directly (the stdio path uses it), so its dup-guard is the safety net either way.
    `read_only` is the tool's own claim that it never mutates data (see `tool_annotations`); the
    default keeps a client's confirmation prompt for it. `destructive=False` (a write that only adds)
    and `open_world=False` (a tool confined to the configured datasource and model) are claims of
    the same kind, and their defaults are the cautious values. `title` is the name a client shows
    for the tool; without one it is the name as a sentence (see `tool_title`). `org_free` marks a tool that concerns no
    organization, so a multi-tenant server neither adds `org_id` to it nor places its calls (see
    `require_org_id`)."""
    if name in TOOLS:
        raise ValueError(f"tool {name!r} is already registered")
    if not isinstance(read_only, bool):
        raise ValueError(f"tool {name!r} read_only must be a bool")
    if not isinstance(org_free, bool):
        raise ValueError(f"tool {name!r} org_free must be a bool")
    for flag, value in (("destructive", destructive), ("open_world", open_world)):
        if not isinstance(value, bool):
            raise ValueError(f"tool {name!r} {flag} must be a bool")
    if title is not None and not isinstance(title, str):
        raise ValueError(f"tool {name!r} title must be a string")
    TOOLS[name] = {
        "handler": handler,
        "description": description,
        "inputSchema": inputSchema,
        "read_only": read_only,
        "destructive": destructive,
        "open_world": open_world,
    }
    if title is not None:
        TOOLS[name]["title"] = title
    if org_free:
        # Only when set, so a registered tool's entry is unchanged for every caller that never asks.
        TOOLS[name]["org_free"] = True
