#!/usr/bin/env python3
"""
Tier 3 — Python execution helper.

Reads <artifacts_dir>/local/credentials (INI), opens a connection to the configured
database via the appropriate Python driver, runs ONE SQL statement, and
writes the result as RFC 4180 CSV to stdout. Stdlib + driver-only.

The agami skill calls this when it detects tier=python in <artifacts_dir>/local/.config
(meaning native CLI tools are unavailable but the relevant Python driver
is importable). Connect-side and query-database both shell out to:

    python3 scripts/execute_sql.py --profile <profile> --sql-file <path>

The --sql-file form is preferred over --sql so SQL containing quotes,
backticks, or `$` doesn't get mangled by the shell.

Credentials resolve env-first then file: a DSN in DATASOURCE_URL[__<PROFILE>] (the
self-host channel), else <artifacts_dir>/local/credentials. Connects ONLY to the
host/port that resolution yields. Never substitutes localhost. Never asks for
credentials. Hard exits with a clear message if neither source has them.

Drivers (install only what you need):
    pip install psycopg2-binary             # Postgres / Redshift
    pip install pymysql                     # MySQL
    pip install snowflake-connector-python  # Snowflake
    pip install google-cloud-bigquery       # BigQuery
    # SQLite uses the stdlib `sqlite3` module — no install needed.
    # Each driver is also an agami-core extra named for its database type (`agami-core[postgres]`);
    # under uvx, which has no pip, pass it with `--with` instead (see `_driver_install_hint`).

Exit codes:
    0  — success, CSV on stdout
    1  — refused by a guard. `main` writes the contract `{"refusal": {…}}` as a single JSON object
         on stderr, and nothing else — every branch is converted now. Four once wrote their own
         `{"error": {…}}` or plain-text diagnostic line BEFORE it, which made the stream two lines
         and readable only by a line-scanning parser: the default-filter and auto-rewrite notices
         went with the rewrites they announced, and the fan/chasm and sensitive-column
         diagnostics went with the refusals they explained. Parsers should still key off the
         `"refusal"` KEY rather than the code or the line count.
    2  — usage / config error (missing credentials, bad profile, etc.)
    3  — driver missing for the configured db type
    4  — connection / authentication failed
    5  — SQL execution error (syntax, unknown column, etc.)
    6  — an unanticipated error inside the guarded path (`Failure.kind == "other"`). It has a code of
         its own precisely so it does not borrow one: with `other` falling to the generic 2, a parent
         reading the exit code back reported an internal break as a datasource-configuration problem
         (`dsn`), and only on the fork transport, while the identical break in-process said `other`.
    7  — the statement referenced a column the database does not have
    8  — the statement referenced a table the database does not have
    9  — the connection's role lacks SELECT on a referenced object
    10 — the database was unreachable mid-statement (connection refused / reset)
    11 — the person asking must sign in again (`Failure.kind == "sign_in_required"`). Never raised by
         the built-in executor; an injected executor that connects as the person raises it when
         that person's own credential is missing or can no longer be renewed.

Codes 7-10 exist for the same reason 6 does. The child classifies a driver error at the chokepoint
and then `main` collapses that classification to an exit code, so a kind without a code of its own is
a kind the fork silently loses: all four landed on the `other` default and a parent read them back as
`other`, while the identical error in-process reported the real kind. The in-process tests passed and
the DEFAULT surface was wrong (ACE-039).

`EXIT_TO_FAILURE_KIND` / `FAILURE_KIND_TO_EXIT` below are that table in code — this module owns the
exit-code contract because it documents it here and is the only place that produces it.
"""

from __future__ import annotations

import argparse
import configparser
import contextlib
import csv
import importlib.util
import io
import ipaddress
import json
import logging
import os
import re
import stat
import sys
import tempfile
import threading
import time
import urllib.parse
import uuid
from collections.abc import Callable, Iterator
from contextvars import ContextVar, Token, copy_context
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

import agami_paths
import credential_store
import sql_dialect_rules
from guardrail import (
    PRE_MODEL_RULES,
    RECEIPT_BEFORE_MODEL,
    RECEIPT_BUILD_FAILED,
    RECEIPT_GOVERNANCE_DISABLED,
    RECEIPT_NO_MODEL,
    RECEIPT_NO_RUNTIME,
    RULE_AUDIT_UNAVAILABLE,
    RULE_ENGINE_MISMATCH,
    RULE_MODEL_UNAVAILABLE,
    RULE_RESOURCE_LIMIT,
    RULE_STORE_UNAVAILABLE,
    Envelope,
    Failure,
    FailureKind,
    Receipt,
    Refusal,
    Status,
    receipt_from_assembled,
    refuse,
    undetermined_receipt,
)

if TYPE_CHECKING:
    # ``Executor`` is the 5th port; imported only for type-checkers. At runtime ``execute_sql`` never
    # imports ``ports`` (it ships in the stdlib-lean plugin mirror without it), so the annotation on
    # ``execute_guarded`` stays a lazy string (``from __future__ import annotations``).
    from ports import Executor

# Credentials + config now live under <artifacts_dir>/local/ (the consolidated,
# gitignored replacement for ~/.agami). The path is stable regardless of migration
# timing — bootstrap() just moves the files into it. See agami_paths.
CREDENTIALS_PATH = agami_paths.credentials_path()
CONFIG_PATH = agami_paths.config_path()
ALLOWED_PERMS = (0o600, 0o400)

_LOG = logging.getLogger(__name__)

# A logger of its OWN for raw driver text, and the reason is a leak rather than tidiness (ACE-039).
# This module never calls `basicConfig`, so in a forked child a record on `_LOG` falls through to
# `logging.lastResort` and is written to STDERR — and `tools._child_failure_message` relays the
# child's whole stderr into `failure.message` for an authored exit code (2, 3). Logging the raw text on
# `_LOG` would therefore hand it straight back to the caller on the DEFAULT surface whenever a config
# error follows, undoing the sanitization in the same breath. Every other code is rebuilt by the
# parent from the code (`other` too, since #583), so the stream does not reach the caller there.
#
# `main` silences this logger at CLI entry, so the forked child emits nothing here and the column
# stays NULL. In-process and hosted, it propagates to the server's root logger as intended.
_RAW_LOG = logging.getLogger(__name__ + ".raw")

# What a caller is told when something we did not anticipate broke. Deliberately generic and
# value-free: the raw text of an unanticipated exception is the one string in this module nobody has
# read, so it may carry a traceback, an absolute path, a DSN or a row value. It goes to the server
# log; the caller gets this. `other` is the failure kind, because an unclassified break is exactly
# what that member is for.
UNEXPECTED_FAILURE_MESSAGE = (
    "The statement could not be run because of an unexpected error on the server. "
    "The details are in the server log."
)


def _resolve_default_profile() -> str:
    """Pick the default profile when --profile isn't passed and AGAMI_PROFILE is unset.

    Resolution order:
      1. AGAMI_PROFILE env var
      2. active_profile field in <artifacts_dir>/local/.config
      3. The literal string "default" (legacy fallback)
    """
    env = os.environ.get("AGAMI_PROFILE")
    if env:
        return env
    if CONFIG_PATH.exists():
        try:
            import json as _json
            cfg = _json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
            active = cfg.get("active_profile")
            if isinstance(active, str) and active:
                return active
        except (OSError, ValueError):
            pass
    return "default"


def _err(msg: str, *, code: int = 2) -> int:
    sys.stderr.write(f"{msg}\n")
    return code


@dataclass(frozen=True)
class ExecResult:
    """What an executor returns: columns + rows with **native Python types preserved** (ints,
    Decimals, datetimes, ``None``), not stringified. Serializing to text — CSV for the subprocess
    wire, JSON at the MCP-tool edge — is the *caller's* single, final step, so an in-process
    executor never pays a serialize→re-parse round-trip and never loses a type or confuses NULL
    with "".

    ``truncated`` mirrors the ``fetchmany(cap + 1)`` bound: True when a (cap+1)th row existed. It is
    an INTERNAL carrier, not a caller-visible fact — ``execute_guarded`` reads it and refuses, so a
    True never reaches an ``ok`` envelope and the rows beside it are discarded. Every executor must
    set it, including an injected one: it is the only channel this contract has for saying "there
    was more", and a consumer that leaves it False on a bounded read presents a partial result as a
    whole one.

    This lives here (not in ``ports``) because ``execute_sql`` ships in the stdlib-lean plugin
    mirror, which does not include ``ports``; ``ports.Executor`` references it under TYPE_CHECKING.
    """

    columns: list[str]
    rows: list[tuple]
    truncated: bool = False
    # The identity the executor's own CONNECTION reported, or None where it reported none.
    #
    # **What the connection says it is** — not the signed-in principal, not the subject of the token
    # that opened it, and not a namespace configured on the profile. Those are statements of intent;
    # this is what the warehouse actually saw, and the two can differ. An audit row that recorded the
    # intent would agree with itself and with nothing else.
    #
    # The built-in executor leaves it None deliberately: obtaining it would put a round trip on every
    # query in every self-hosted deployment to record the same shared account every time. **None is a
    # claim** — no executor reported one — rather than a gap.
    #
    # Optional so every existing construction of this class, injected executors included, keeps
    # working unchanged. `report_executing_identity` below is the other half: a statement that fails
    # after connecting has no result to carry this, and that is the case the column is most worth
    # having for.
    executing_identity: str | None = None
    # The warehouse's own id for this statement, where the engine has one. Some engines mint a
    # per-execution id a person can look up in the cluster's own logs; most do not, and one that
    # cannot answer is never asked rather than asked and found wanting.
    #
    # **A pointer into somebody else's system, opaque on this side.** Nothing here joins on it,
    # validates it or fails without it — its whole worth is that a person holding it can find the
    # statement in the cluster's own logs and see the plan, the runtime and the queue it waited in.
    # Naming the concept rather than the engine is deliberate: a `redshift_query_id` column becomes a
    # schema change the first time a second engine has one.
    #
    # None where the engine has no such id, where the lookup says not to ask, or where the ask
    # failed — three cases that share one honest rendering, because inventing an id that points at
    # nothing is worse than admitting there is none.
    warehouse_query_id: str | None = None


class ExecutorError(Exception):
    """A connect / credential / run failure raised by the built-in executor. Carries the exact
    stderr message and exit code the subprocess CLI emits, so ``main`` reproduces today's bytes and
    the in-process caller gets a catchable error instead of a process exit. Replaces the old
    ``return _err(...)`` returns inside the per-engine run functions."""

    def __init__(self, msg: str, *, code: int, sqlstate: str | None = None) -> None:
        super().__init__(msg)
        self.msg = msg
        self.code = code
        # The SQLSTATE the server sent, when the raise site knows it (#561). Optional because the
        # built-in engines raise inside the `except` that caught the driver's exception, so the code
        # is read from that instead; an injected executor that raises elsewhere passes it here.
        self.sqlstate = sqlstate if _is_sqlstate(sqlstate) else None


# The CLI exit-code contract in code, in both directions — the module docstring's table, executable.
# Note what is NOT here: no exception type carries a refusal out of this module. A refusal is
# *returned* inside an ``Envelope``, never raised. Leaving a second transport in place next to the
# Envelope is how the fork path and the in-process path drifted into different answers in the first
# place, so there is exactly one way out.
EXIT_TO_FAILURE_KIND: dict[int, FailureKind] = {
    2: "dsn",             # usage / config error (missing credentials, bad profile)
    3: "driver_missing",  # no driver installed for the configured db type
    4: "auth",            # connect / authentication failed
    5: "syntax",          # SQL execution error
    # The catch-all needs a code of its OWN, not the generic 2. ``execute_guarded``'s catch-all
    # produces ``other`` for anything nobody anticipated (a malformed credentials file raising
    # ``configparser.MissingSectionHeaderError``, an adapter's own exception type), and while that
    # mapped to 2 the parent read it back as ``dsn`` — so an internal break was reported to the
    # caller as a datasource-configuration problem, and only on the fork transport.
    6: "other",
    # The four kinds the error-hardening slice makes reachable (ACE-039). Each needs a code of its
    # own for exactly the reason 6 does, and the failure mode is worse because it is silent: the
    # child classifies the driver error correctly at the chokepoint, `main` collapses the kind to an
    # exit code, and a kind with no code falls to the `other` default. In-process the caller saw
    # `column_not_found`; through the fork — the DEFAULT transport — it saw `other`, and no test that
    # exercised only the in-process path could tell. `_child_failure_message` compounds it: it
    # relays the child's sanitized text only for a code in this table, so an unmapped code also
    # replaced the message with the generic unexpected-failure text.
    7: "column_not_found",
    8: "table_not_found",
    9: "permission",  # the ROLE lacks SELECT; distinct from `auth`, where the credentials failed
    10: "network",
    # The one code the built-in executor never raises. An injected executor that connects as the
    # asking person (`Adapters.executor`) raises it when that person's own credential is missing or
    # cannot be renewed. It needs a code of its own for the reason 7-10 do, and a caller-facing
    # sentence of its own because the fix is the person's, not an operator's: `auth` tells a client
    # the deployment is misconfigured, and a client relaying that sends everyone to the warehouse.
    # An executor should look the code up as `FAILURE_KIND_TO_EXIT.get("sign_in_required", 4)` rather
    # than write 11: on a core that predates the kind the key is absent, and the default keeps the
    # failure classified (as `auth`) instead of raising `KeyError` or landing on an unmapped code.
    11: "sign_in_required",
}

# The inverse, for ``main`` turning a ``Failure`` back into today's exit code. Every failure
# ``execute_guarded`` can produce is either an ``ExecutorError`` whose code is one of the classified
# ones above or the catch-all ``other``, and all of them have their own code — so the round-trip is
# exact for every case this module can reach, in both directions.
#
# The default now covers exactly ONE kind: ``timeout``, which is minted at the tool edge by the
# subprocess supervisor when a child never returns, and so never reaches ``main`` to be encoded.
# That is the whole remaining gap, and it is a gap by construction rather than by omission — a
# supervisor that stops an unresponsive child cannot attribute the kill to the statement, which is
# why it is a failure rather than a ``resource_limit`` refusal (guardrail contract §3).
#
# It is 6 rather than 2 for the same reason ``other`` has its own code: an unmapped kind is something
# we could not classify, which is what 6 says, and never a config error.
FAILURE_KIND_TO_EXIT: dict[str, int] = {kind: code for code, kind in EXIT_TO_FAILURE_KIND.items()}
_DEFAULT_FAILURE_EXIT = 6

# --- Error sanitization (ACE-039) -------------------------------------------
#
# A raw driver error is an enumeration channel. PostgreSQL's `HINT: Perhaps you meant to reference
# the column "orders.internal_ref"` names a DECLARED column the caller never sent, which is the
# model leaking through the operational channel rather than the refusal channel. Measured before
# this landed, by a `strict=True` xfail in tests/test_ace035_no_enumeration.py.
#
# WHOSE TEXT IS IT. Codes 2 and 3 are authored by this module — the credential remediation naming
# DATASOURCE_URL, the chmod-600 fix, the `pip install` lines — and are relayed deliberately, because
# they tell an operator what to do and contain nothing the database said. Codes 4 and 5 are the
# twenty f-string sites that interpolate the driver's own exception. The module's docstring table
# already draws exactly this line, so the discriminator is documented rather than invented.
_AUTHORED_EXIT_CODES = frozenset({2, 3})

# One value-free sentence per kind. NO REMEDIATION: `Failure` has no such field, and that absence is
# what lets a caller tell a decision of ours from the database's outcome. Where the reference
# implementation's remediation carried real information it is folded into the message, which is
# already value-free.
#
# There is deliberately no `timeout` entry. A per-statement deadline is a `resource_limit` REFUSAL
# (ACE-038 owns it, classified from a watchdog flag rather than a driver string), and the only
# `timeout` failure is the subprocess supervisor's kill at the tool edge, which never reaches here.
_ERROR_MESSAGES: dict[str, str] = {
    "syntax": "The generated SQL was not valid for this database. Re-run the query.",
    "column_not_found": (
        "The statement referenced a column this database does not have. If the model was built "
        "against an older schema, re-introspect the datasource."
    ),
    "table_not_found": (
        "The statement referenced a table this database does not have. If the model was built "
        "against an older schema, re-introspect the datasource."
    ),
    "permission": (
        "The database refused to read an object this statement referenced. The connection's role "
        "needs SELECT on it."
    ),
    "auth": "The database rejected the connection's credentials.",
    "network": "The database was unreachable.",
    "dsn": "The datasource host or path could not be resolved.",
    "driver_missing": "The database driver is not installed on the server.",
    "sign_in_required": (
        "Your sign-in has expired or is missing, so the data source could not be opened as you. "
        "Sign in again (reconnect the connector), then start a new conversation."
    ),
}


# --- SQLSTATE (#561) -----------------------------------------------------------------------------
#
# An execution error no classifier arm reads used to reach the caller as `other` with the generic
# sentence, so a client could not tell a statement it should rewrite from a broken server, and
# guessed. The database's text still never travels (ACE-039): it can carry a value from a row, which
# would reach the caller around the sensitive-column masking. The SQLSTATE can travel. It is five
# characters from a fixed alphabet, carries no value, and its first two characters (the class) mean
# the same on every engine that reports one, so one table keyed by class covers them all, vendor
# codes included, without a rule per database. An engine that reports none is unchanged, and a class
# the table does not name is returned as the bare code with the generic sentence.
_SQLSTATE_RE = re.compile(r"[0-9A-Z]{5}")

_SQLSTATE_CLASS_KIND: dict[str, FailureKind] = {
    "42": "syntax",
    "0A": "syntax",
    "22": "syntax",
    "08": "network",
    "28": "auth",
}
_TOO_HEAVY = (
    "The statement needed more than the database allows (SQLSTATE {code}). Simplify it or narrow "
    "what it reads."
)
# Sentences that carry the code, so the caller can look it up. Classes whose kind already has a
# fixed sentence in `_ERROR_MESSAGES` (network, auth) use that one unchanged.
_SQLSTATE_MESSAGES: dict[str, str] = {
    "42": (
        "The database rejected the statement itself (SQLSTATE {code}): a name, function or rule in "
        "it does not hold on this database. Rewrite the statement; running it unchanged fails again."
    ),
    "0A": (
        "The database does not support something this statement uses (SQLSTATE {code}). Rewrite it "
        "without that construct."
    ),
    "22": (
        "A value did not fit an operation in the statement (SQLSTATE {code}), such as a division by "
        "zero or a cast that fails. Rewrite the statement to guard against it."
    ),
    "53": _TOO_HEAVY,
    "54": _TOO_HEAVY,
    "40": (
        "The database stopped the statement because of a conflict with other work (SQLSTATE {code}). "
        "Running it again may succeed."
    ),
}
_SQLSTATE_UNCLASSIFIED = (
    "The statement could not be run because of an unexpected error on the server (SQLSTATE {code}). "
    "The details are in the server log."
)

# Every sentence above with its code slot as a pattern. The forked transport relays a `syntax` or
# `other` failure's line only when it matches one whole, because only our template and a valid code
# can.
SQLSTATE_MESSAGE_PATTERNS: tuple[re.Pattern[str], ...] = tuple(
    re.compile(re.escape(template).replace(re.escape("{code}"), "[0-9A-Z]{5}"))
    for template in (*set(_SQLSTATE_MESSAGES.values()), _SQLSTATE_UNCLASSIFIED)
)


def _is_sqlstate(value: object) -> bool:
    return isinstance(value, str) and _SQLSTATE_RE.fullmatch(value) is not None


def _code_on(exc: BaseException) -> str | None:
    """The code one exception carries itself, as a plain `str`, or None. Never raises: a driver
    attribute that throws must not turn a failure envelope into an exception."""
    try:
        for name in ("sqlstate", "sql_state", "pgcode"):
            value = getattr(exc, name, None)
            if _is_sqlstate(value):
                return str.__str__(value)
        for arg in getattr(exc, "args", ()):
            if isinstance(arg, dict):
                value = arg.get("C", arg.get(b"C"))
                if isinstance(value, bytes):
                    value = value.decode("ascii", "replace")
                if _is_sqlstate(value):
                    return str.__str__(value)
    except Exception:  # noqa: BLE001 - a driver's property is not ours to trust
        return None
    return None


def sqlstate_of(exc: BaseException | None) -> str | None:
    """The SQLSTATE a driver exception carries, or None.

    Read from the attribute each driver keeps it on, never parsed out of the message, so nothing a
    statement can contain is mistaken for the server's code: `sqlstate` (psycopg 3, Snowflake,
    PyMySQL, MySQL Connector, and `ExecutorError` itself), `sql_state` (the Databricks connector's
    newer backend), `pgcode` (psycopg2), and the `C` field of the dict `redshift_connector` raises
    with. Trino and the Databricks default backend expose none, and stay unclassified. Public so an
    injected executor can fill `ExecutorError(sqlstate=…)` from the exception it caught.

    Follows `__cause__` / `__context__`, because the built-in engines raise `ExecutorError` inside the
    `except` that caught the driver's exception. A few links reach the driver's exception from any
    raise site here; the bound is what keeps a hand-built cycle in the chain from spinning.
    """
    for _ in range(4):
        if exc is None:
            return None
        code = _code_on(exc)
        if code is not None:
            return code
        exc = exc.__cause__ or exc.__context__
    return None


def _sqlstate_failure(sqlstate: str) -> tuple[FailureKind, str]:
    """The kind and value-free sentence for an execution error the text classifier could not read."""
    if sqlstate == "42501":
        # insufficient_privilege: class 42, but the fix is a GRANT, not a rewrite.
        return "permission", _ERROR_MESSAGES["permission"]
    klass = sqlstate[:2]
    kind = _SQLSTATE_CLASS_KIND.get(klass, "other")
    template = _SQLSTATE_MESSAGES.get(klass)
    if template is not None:
        return kind, template.format(code=sqlstate)
    if kind in _ERROR_MESSAGES:
        return kind, _ERROR_MESSAGES[kind]
    return "other", _SQLSTATE_UNCLASSIFIED.format(code=sqlstate)



# --- Nested aggregates (#519) ----------------------------------------------------------------------
#
# Every engine refuses an aggregate inside another (`AVG(SUM(x))`), often from a metric binding the
# statement copied, and each words it its own way; read generically it was the unexplained `other`.
# The sentence names the rewrite and nothing the database said. The kind (and so the exit code) stays
# whatever the classifier and the SQLSTATE made it: only the message is ours.
NESTED_AGGREGATE_MESSAGE = (
    "The database refused an aggregate used where aggregates are not allowed, most often one "
    "aggregate inside another such as AVG(SUM(x)). Compute the inner aggregate in a subquery grouped "
    "by the finer grain, then aggregate its result in the outer query. If the statement copied a "
    "metric's binding, the model's validator names that metric (metric_binding_nested_aggregate)."
)
_NESTED_AGGREGATE_FRAGMENTS = (
    "aggregate function calls cannot be nested",            # PostgreSQL, Redshift, DuckDB
    "aggregate functions cannot be nested",                 # Snowflake
    "aggregations of aggregations are not allowed",         # BigQuery
    "aggregate function in the argument of another aggregate function",  # Databricks
    "cannot perform an aggregate function on an expression containing an aggregate",  # SQL Server
    "misuse of aggregate function",                         # SQLite
    "invalid use of group function",                        # MySQL
)


def _is_nested_aggregate_error(text: str) -> bool:
    """Whether the database's own diagnosis is an aggregate it does not allow there. Only the primary
    line is read (and the next one when it ends a header such as "SQL compilation error:"), never
    the echoed statement, so a literal in the SQL cannot pick this."""
    first = sql_dialect_rules.primary_diagnostic(text or "")
    lines = [first]
    rest = (text or "").strip().splitlines()[1:2]
    if first.rstrip().endswith(":") and rest:
        lines.append(rest[0])
    lowered = " ".join(lines).lower()
    return any(fragment in lowered for fragment in _NESTED_AGGREGATE_FRAGMENTS)


# The kinds a dialect rule may never replace (#566): failures whose fix is not a rewrite. Everything
# else the classifier reads from an execution error is open to a rule matched on the primary message,
# since the classifier reads the WHOLE text and an echoed statement can push a function error into
# `table_not_found` or `column_not_found`.
_NOT_A_REWRITE_KINDS = frozenset(
    {"permission", "auth", "sign_in_required", "network", "dsn", "driver_missing"}
)


def _classify_db_error(text: str, code: int) -> FailureKind:
    """Classify a driver error into a `FailureKind`, from text that is never relayed.

    Classifying FROM driver text is not the same as returning it: the output is one of a fixed set
    of labels, and the caller receives `_ERROR_MESSAGES[kind]` rather than anything the database
    said. The raw text is captured server-side only.

    Order matters and three positions are load-bearing:

    * **Cancellation is checked early and lands on `other`.** Every cancellation signature was ceded
      to ACE-038, whose rule is that a deadline is classified from a signal rather than a string.
      But simply DELETING the arm does not leave these statements unclassified — it leaves them
      mis-classified: "canceling statement due to statement timeout" contains "timed out" and would
      fall to `network`, or, failing that, to the exit-5 prior and out as `syntax`. An
      unattributable server-side cancellation is honestly `other`.
    * **`table_not_found` precedes `syntax`**, because Snowflake prefixes an unknown object with
      "SQL compilation error" and would otherwise be read as a syntax error.
    * **An execution failure no arm reads is `other`, never `syntax`.** Every engine raises its
      execution failure with code 5, and the fallback used to read the code back through
      `EXIT_TO_FAILURE_KIND`, so a message none of the needles matched ("server closed the connection
      unexpectedly", "SSL SYSCALL error: EOF detected") came out as `syntax`: the skill then
      regenerated a correct statement twice, and reconcile graded the person's statement a defect
      for a wire blip. Not knowing is `other`. The code prior still stands for the other codes,
      whose meaning is the raise site's and not the message's (ACE-132).

    `"timed out"` is deliberately NOT a `network` needle. A driver-level connect or login timeout is
    what the executor already reports as `auth` (exit 4) and stays there; adding the needle would
    silently move it and contradict the contract's account of what `timeout` means.
    """
    lowered = (text or "").lower()

    def has(*needles: str) -> bool:
        return any(needle in lowered for needle in needles)

    # Checked before any needle: the executor that raised 11 has already decided what happened, and
    # its message is its own — a word in it must not reclassify a sign-in as something an operator
    # has to fix.
    if code == FAILURE_KIND_TO_EXIT["sign_in_required"]:
        return "sign_in_required"
    if code == 3 or has("no module named", "modulenotfounderror", "command not found"):
        return "driver_missing"
    # Ten engines spell an authorization failure ten ways, and getting this wrong is not cosmetic:
    # a `permission` failure tells the operator to GRANT, while `auth` tells them to re-credential
    # and `syntax` makes the skill auto-retry the identical statement twice.
    if has(
        "permission denied",
        "insufficient_privileges",
        "insufficient privileges",  # Oracle ORA-01031, a space rather than an underscore
        "command denied",
        "insufficient_access_or_readonly",
        "permission was denied",  # SQL Server
        "access denied for user",  # MySQL 1044/1045 — narrower than the bare needle in `auth`
    ) or ("access denied" in lowered and has("table", "dataset", "cannot select")):
        # BigQuery and Trino both open with "Access Denied:", which the `auth` arm's bare
        # "access denied" would otherwise swallow into a credentials problem.
        return "permission"
    if has(
        "canceling statement",
        "statement_timeout",
        "query was canceled",
        "querycanceled",
        # MySQL 2013, whose actual text is "Lost connection to MySQL server DURING QUERY". The
        # reference's needle read "lost connection during query" and so never matched it. Kept
        # specific on purpose: a bare "lost connection" also covers "…at 'reading initial
        # communication packet'", which is a genuine network failure and not a cancellation.
        "lost connection to mysql server during query",
    ):
        return "other"
    if has(
        "no such column",
        "unknown column",
        "undefinedcolumn",
        "invalid identifier",
        "invalid_field",
        "invalid column name",  # SQL Server 207
        "cannot be resolved",  # Trino, Databricks (UNRESOLVED_COLUMN)
        "unrecognized name",  # BigQuery
        "unresolved_column",
    ) or ("column" in lowered and has("does not exist", "not found")):
        return "column_not_found"
    if has("no such table", "undefinedtable", "invalid object name") or (
        has("relation", "table", "object") and has("does not exist", "doesn't exist", "not found")
    ):
        return "table_not_found"
    if has("syntax error", "syntaxerror", "compilation error", "error in your sql syntax"):
        return "syntax"
    if has(
        "could not translate host",
        "name or service not known",
        "getaddrinfo",
        "unknown mysql server host",
        "can't connect",
        "no such file or directory",
    ):
        return "dsn"
    if has(
        "connection refused",
        "connection reset",
        "could not connect",
        "wrong_version_number",
        # The wire dropping mid-statement, as psycopg2 and the Postgres family spell it. None of
        # these names the statement, and the caller's right move is to stop, not to regenerate.
        "server closed the connection",
        "ssl syscall error",
        "ssl connection has been closed",
        "terminating connection",
        "eof detected",
        "broken pipe",
    ):
        return "network"
    if has(
        "password authentication failed",
        "no pg_hba",
        "incorrect username or password",
        # NOT a bare "access denied": BigQuery, Trino, SQL Server and MySQL 1044 all use that
        # wording for an AUTHORIZATION failure on an object, which the arm above now claims.
        "authentication failed",
        "login failed",
    ):
        return "auth"
    if code == 5:
        # See the docstring: an unread execution failure is not evidence of a syntax error.
        return "other"
    return EXIT_TO_FAILURE_KIND.get(code, "other")


def _env_token(profile: str) -> str:
    """The env-var suffix for a datasource: the profile id upper-cased with every non-alphanumeric char
    folded to `_` (so `sales-pg` → `SALES_PG`, used as `DATASOURCE_URL__SALES_PG`)."""
    return "".join(c if c.isalnum() else "_" for c in profile).upper()


def _env_datasource_dsn(profile: str, org_id: str = "local") -> str | None:
    """A warehouse DSN supplied via the environment for `(org_id, profile)`, or None.

    Env var forms, checked in order:
      1. <ORG>_DATASOURCE_URL__<PROFILE> — per-(tenant, datasource). Both tokens are the
         id upper-cased with every non-alphanumeric char folded to `_` (so org `acme`,
         profile `sales-pg` → ACME_DATASOURCE_URL__SALES_PG). This is how a multi-tenant
         deployment gives each tenant its own warehouse for a same-named datasource.
      2. <ORG>_DATASOURCE_URL — the org's single-datasource default.
      3. DATASOURCE_URL__<PROFILE>, then 4. DATASOURCE_URL — the ORG-LESS forms, tried
         ONLY for org `local` (the single-tenant default). A NAMED tenant (org != 'local')
         never falls back to these: a forgotten tenant var must not silently point that
         tenant at the shared warehouse. It returns None here, and the caller surfaces the
         usual "no credentials" error.

    This is the container / self-host credential channel (cf. how the model reads
    from Postgres when configured, else the file): env carries no file mode and is
    inherited by this subprocess, so it sidesteps the mounted-secret + chmod-600
    problems the file has under a container uid that doesn't own it.

    Scope / gotchas (deliberately minimal — the file remains the fuller channel):
      - A DSN carries the same expressiveness as the file's `url = ...` field, so the
        env channel supports the schemes `_parse_dsn` handles (postgres / redshift /
        mysql / snowflake / bigquery / sqlite). A warehouse type without a DSN scheme
        (databricks, oracle, sqlserver, trino, duckdb) still uses the per-field file.
      - The value is stripped (secret stores / `.env` / `$(cat file)` commonly append a
        trailing newline, which would otherwise mis-parse), and an empty-or-whitespace-only
        value is treated as unset (falls through to the next source) — set the var to a real
        DSN to take effect; don't set it to "" expecting to *disable* one.
      - Tokens fold every non-alphanumeric char to `_`, so ids differing only in
        punctuation (`sales-pg` vs `sales.pg`) map to the same var — name orgs/profiles
        distinctly.
    """
    org_token, profile_token = _env_token(org_id), _env_token(profile)
    names = [f"{org_token}_DATASOURCE_URL__{profile_token}", f"{org_token}_DATASOURCE_URL"]
    if org_id == "local":
        # Single-tenant default keeps the historical org-less vars; a named tenant does NOT.
        names += [f"DATASOURCE_URL__{profile_token}", "DATASOURCE_URL"]
    for name in names:
        val = os.environ.get(name)
        if val and val.strip():
            return val.strip()  # match the file path's per-field .strip()
    return None


def _resolve_references(creds: dict[str, str], profile: str) -> dict[str, str]:
    """Swap any `keyring:` reference in the file's values for the secret it points at.

    File path only: an env DSN is the container channel and carries its secret directly."""
    try:
        return {k: credential_store.resolve(v, profile=profile) if isinstance(v, str) else v for k, v in creds.items()}
    except credential_store.CredentialStoreError as e:
        raise ExecutorError(str(e), code=2) from e


def _load_credentials(profile: str, org_id: str = "local") -> dict[str, str]:
    """Resolve credentials for `(org_id, profile)`, env-first then the file.

    Source order:
      1. A DSN from the environment (<ORG>_DATASOURCE_URL[__<PROFILE>], and for org 'local'
         also the org-less DATASOURCE_URL forms) — the self-host / multi-tenant channel;
         parsed by `_parse_dsn`, no file read, no chmod gate. See `_env_datasource_dsn` for
         the exact precedence + the fail-closed rule for named tenants.
      2. <artifacts_dir>/local/credentials (the local-plugin default), where within
         the selected profile a `url = ...` DSN (merged with per-field overrides) or
         per-field host / port / user / password / database / type / sslmode is read.

    Values in the file may be `keyring:agami/<profile>` references, resolved from the OS credential
    store after the file is read (`_resolve_references`); the env DSN is never resolved this way.

    The env is an added *source*, not a fork: the file path — and its chmod-600 gate
    (never on a command line) — is unchanged, and is skipped only when a deployment
    opts into the env var (and so has no file to protect).
    """
    dsn = _env_datasource_dsn(profile, org_id)
    if dsn:
        return _parse_dsn(dsn)

    if not CREDENTIALS_PATH.exists():
        raise ExecutorError(
            f"No warehouse credentials for profile [{profile}]. Set DATASOURCE_URL "
            f"(or DATASOURCE_URL__{_env_token(profile)}) "
            "in the environment, or create <artifacts_dir>/local/credentials via the agami `init` skill.\n"
            "Never type credentials into chat — they belong in the environment or the file.",
            code=2,
        )

    # chmod check: refuse if too permissive. POSIX only — Windows file modes don't
    # map to Unix permission bits (NTFS ACLs guard the file; a stat() there reports
    # ~0o666, which would wrongly trip this gate and block the credentials read).
    if os.name == "posix":
        mode = stat.S_IMODE(CREDENTIALS_PATH.stat().st_mode)
        if mode not in ALLOWED_PERMS:
            raise ExecutorError(
                f"<artifacts_dir>/local/credentials must be chmod 600 (currently {oct(mode)[2:]})\n"
                f"Run: chmod 600 <artifacts_dir>/local/credentials",
                code=2,
            )

    # IMPORTANT: enable inline-comment stripping for both `#` and `;`. Without
    # this, a credentials line like `account = xy12345  # locator + region`
    # parses as `xy12345  # locator + region` (the comment becomes part of the
    # value), which then gets fed to Snowflake/Postgres/MySQL as a junk
    # hostname/account and the connection hangs or fails confusingly.
    cfg = configparser.ConfigParser(inline_comment_prefixes=("#", ";"))
    cfg.read(CREDENTIALS_PATH, encoding="utf-8-sig")
    if profile not in cfg:
        # **Name the other profiles only on the single-user path.** This message is returned by the
        # tool, so it reaches the model and from there whoever asked the question. On a deployment
        # serving several tenants the credentials file spans all of them, and listing its sections
        # tells one tenant's users the connection names of every other tenant — information crossing
        # a boundary through an error path, which is the shape `SECURITY.md` rules out for database
        # error text.
        #
        # `org_id == "local"` is the distinction the module already draws (see `_env_datasource_dsn`):
        # one operator, their own machine, their own file — where listing what IS configured is the
        # most useful thing the message can say and discloses nothing they do not own.
        # The separator travels WITH the list, so a message that says nothing more ends on the path
        # itself. This file's other credential errors do the same (`Run: chmod 600 <artifacts_dir>/
        # local/credentials`) — a trailing period on a path is a character somebody copies by mistake.
        known = f". Sections present: {cfg.sections()}" if org_id == "local" else ""
        raise ExecutorError(
            f"Profile [{profile}] not found in <artifacts_dir>/local/credentials{known}",
            code=2,
        )

    section = {k: (v.strip() if isinstance(v, str) else v) for k, v in cfg[profile].items()}

    # Accept the friendlier `service_account` / `credentials_path` spellings in the
    # per-field form too — the BigQuery executor reads `service_account_path`, and the
    # DSN parser already treats all three as equivalent. Without this, a per-field
    # `service_account = ...` would be silently ignored (falling back to ADC).
    for alias in ("service_account", "credentials_path"):
        if section.get(alias) and not section.get("service_account_path"):
            section["service_account_path"] = section[alias]

    # If the profile has `url = ...` (e.g. a Supabase / Neon / RDS DSN), parse it
    # and merge with any per-field overrides (sslmode, etc.) defined alongside.
    if "url" in section and section["url"]:
        from_dsn = _parse_dsn(section["url"])
        # Per-field values in the same section override DSN values, except for
        # `url` itself which we drop from the output.
        merged = dict(from_dsn)
        for k, v in section.items():
            if k == "url":
                continue
            merged[k] = v
        return _resolve_references(merged, profile)

    return _resolve_references(section, profile)


# Schemes we accept. Strip "+driver" suffixes (e.g. postgresql+asyncpg, postgres+psycopg2).
_POSTGRES_SCHEMES = {"postgres", "postgresql"}
_MYSQL_SCHEMES = {"mysql", "mariadb"}
_REDSHIFT_SCHEMES = {"redshift"}        # speaks Postgres wire protocol; port 5439, SSL required
_SNOWFLAKE_SCHEMES = {"snowflake"}      # native CLI (snowsql) + snowflake-connector-python
_BIGQUERY_SCHEMES = {"bigquery", "bq"}  # google-cloud-bigquery — auth via service-account JSON or ADC


def _parse_dsn(dsn: str) -> dict[str, str]:
    """Parse a database DSN into a credentials dict.

    Supported schemes (with or without `+driver` suffix):
      postgresql://, postgres://, postgresql+asyncpg://, postgresql+psycopg2://,
      postgresql+psycopg://, postgres+asyncpg:// — all map to type=postgres.
      mysql://, mariadb://, mysql+pymysql:// — all map to type=mysql.
      sqlite:///absolute/path/to.db — maps to type=sqlite.
      redshift://user:pass@cluster.region.redshift.amazonaws.com:5439/db — type=redshift
      snowflake://user:pass@account.region.cloud/database/schema?warehouse=wh&role=r
        — type=snowflake. The path is `/database` or `/database/schema`. Query
        params (warehouse, role, application, authenticator) are carried over.

    Cloud Postgres providers (Supabase, Neon, RDS, etc.) frequently use the
    SQLAlchemy-style `postgresql+asyncpg://...` form. We accept it.

    Query-string parameters on the DSN (e.g. `?sslmode=require`) are merged
    into the output dict — useful for SSL settings.
    """
    u = urllib.parse.urlparse(dsn)
    raw_scheme = u.scheme.lower()

    # Strip "+driver" suffix: "postgresql+asyncpg" → "postgresql"
    base_scheme = raw_scheme.split("+", 1)[0]

    if base_scheme in _POSTGRES_SCHEMES:
        db_type = "postgres"
        default_port = 5432
    elif base_scheme in _REDSHIFT_SCHEMES:
        # Redshift speaks Postgres wire protocol → reuse postgres execution path.
        # The only thing that's different is the default port (5439 vs 5432) and
        # that SSL is required by default.
        db_type = "redshift"
        default_port = 5439
    elif base_scheme in _MYSQL_SCHEMES:
        db_type = "mysql"
        default_port = 3306
    elif base_scheme in _SNOWFLAKE_SCHEMES:
        db_type = "snowflake"
        default_port = 443  # Snowflake is HTTPS-only; port not used by snowsql/connector
    elif base_scheme in _BIGQUERY_SCHEMES:
        # BigQuery URLs follow the SQLAlchemy-bigquery convention:
        #   bigquery://<project>             — default dataset comes from creds
        #   bigquery://<project>/<dataset>   — set the default dataset
        # Query params may carry: service_account, location.
        # No host:port — BigQuery is HTTPS-only via the Google Cloud REST API.
        project = u.hostname or ""
        path_parts = (u.path or "").lstrip("/").split("/") if u.path else []
        out = {
            "type": "bigquery",
            "project": project,
        }
        if path_parts and path_parts[0]:
            out["dataset"] = path_parts[0]
        if u.query:
            for k, v in urllib.parse.parse_qsl(u.query):
                key = k.lower()
                # `service_account` and `credentials_path` both map to the
                # file path of the JSON service-account key.
                if key in ("credentials_path", "service_account"):
                    out["service_account_path"] = v
                else:
                    out[key] = v
        return out
    elif base_scheme == "sqlite":
        # sqlite:///absolute/path or sqlite:relative/path
        path = dsn[len("sqlite://"):]
        if path.startswith("/"):
            path = path[1:] if path[1:2] == "/" else path  # handle `sqlite:////abs`
        # Trailing path normalization
        result = {"type": "sqlite", "path": path or u.path.lstrip("/")}
        return result
    else:
        raise ExecutorError(
            f"Unsupported scheme {raw_scheme!r}. "
            f"Supported: postgresql[+driver], postgres[+driver], redshift, "
            f"mysql[+driver], mariadb, snowflake, sqlite.",
            code=2,
        )

    # Snowflake's URL is account-shaped, not host:port. The "hostname" portion
    # of `snowflake://user:pw@xy12345.us-east-1.aws/MYDB/PUBLIC` is the account
    # identifier, and the path holds DATABASE[/SCHEMA].
    if db_type == "snowflake":
        path_parts = (u.path or "").lstrip("/").split("/")
        out = {
            "type": "snowflake",
            "account": u.hostname or "",
            "user": urllib.parse.unquote(u.username or ""),
            "password": urllib.parse.unquote(u.password or ""),
            "database": path_parts[0] if path_parts and path_parts[0] else "",
        }
        if len(path_parts) > 1 and path_parts[1]:
            out["schema"] = path_parts[1]
        # Carry warehouse, role, application, authenticator from query params
        if u.query:
            for k, v in urllib.parse.parse_qsl(u.query):
                out[k.lower()] = v
        return out

    out: dict[str, str] = {
        "type": db_type,
        "host": u.hostname or "",
        "port": str(u.port or default_port),
        "user": urllib.parse.unquote(u.username or ""),
        "password": urllib.parse.unquote(u.password or ""),
        "database": (u.path or "").lstrip("/"),
    }

    # Merge any query-string params (e.g. ?sslmode=require)
    if u.query:
        for k, v in urllib.parse.parse_qsl(u.query):
            out[k.lower()] = v

    # Redshift defaults: SSL required if not explicitly set
    if db_type == "redshift" and "sslmode" not in out:
        out["sslmode"] = "require"

    return out


def _require(creds: dict[str, str], *fields: str) -> None:
    """Raise ``ExecutorError`` (not ``sys.exit``) when a required credential field is missing, so the
    same check is safe in-process (a bad profile can't kill the server) and the subprocess ``main``
    still surfaces the identical stderr message + exit code 2."""
    missing = [f for f in fields if not creds.get(f)]
    if missing:
        raise ExecutorError(
            f"Credentials profile is missing required fields: {missing}. "
            f"Edit <artifacts_dir>/local/credentials and add them.",
            code=2,
        )


# --- Driver install hint ---------------------------------------------------------------------------
#
# A missing driver is an operator fix, and the right fix depends on how this interpreter was built.
# `uvx` (and every MCP registry client that launches through it) builds a throwaway environment in
# uv's cache from its `--with` list on each launch: it has no pip, and anything put into it by hand
# is gone on the next launch. So the only instruction that works there is the launch command's own.

_UV_CACHE_BUCKET = re.compile(r"^archive-v\d+$")


def _made_by_uv(prefix: Path) -> bool:
    """True when `pyvenv.cfg` records that uv created this environment (uv writes `uv = <version>`)."""
    try:
        lines = (prefix / "pyvenv.cfg").read_text(encoding="utf-8").splitlines()
    except OSError:
        return False
    return any(line.partition("=")[0].strip() == "uv" for line in lines)


def _driver_install_hint(package: str, extra: str, prefix: str | None = None) -> str:
    """The sentence that tells an operator how to add `package` (agami-core's `extra`) HERE."""
    root = Path(prefix if prefix is not None else sys.prefix)
    if _made_by_uv(root):
        if any(_UV_CACHE_BUCKET.match(part) for part in root.parts):
            return (
                f"This server runs in an environment uvx rebuilds on every launch, so add "
                f"`--with {package}` to the uvx command that starts it, or launch it with "
                f'`--with "agami-core[model,{extra}]"`.'
            )
        # A uv project or tool environment persists, but ships without pip.
        return f'Run: uv pip install --python "{sys.executable}" {package}'
    return f"Run: pip install {package}"


def _driver_missing(module: str, package: str, extra: str) -> ExecutorError:
    return ExecutorError(f"{module} not installed. {_driver_install_hint(package, extra)}", code=3)


def _run_postgres(creds: dict[str, str], sql: str) -> ExecResult:
    try:
        import psycopg2  # type: ignore
    except ImportError:
        raise _driver_missing("psycopg2", "psycopg2-binary", "postgres")
    _require(creds, "host", "port", "user", "password", "database")
    key = ("postgres", creds["host"], creds["port"], creds["user"], creds["database"], creds.get("sslmode", "prefer"))
    try:
        conn, shared = _shared_connection(key, lambda: psycopg2.connect(
            host=creds["host"],
            port=int(creds["port"]),
            user=creds["user"],
            password=creds["password"],
            dbname=creds["database"],
            sslmode=creds.get("sslmode", "prefer"),
            connect_timeout=10,
        ))
    except Exception as e:
        raise ExecutorError(f"Postgres connect failed: {e}", code=4)
    timeout_s = _resolve_timeout_s()
    # Bound outside the try so the `finally` can close it whether or not the declare got that far.
    cur = None
    ok = False
    try:
        # `with conn` is the TRANSACTION, not the connection: leaving it by an exception rolls back,
        # which is why it stays even though the cursor no longer lives inside a `with` of its own.
        with conn:
            # `SET LOCAL statement_timeout` is the native server-side backstop. It is
            # TRANSACTION-scoped, so it has to run on THIS transaction and before the named cursor
            # declares — a regular client-side cursor, because a named cursor may only ever run the
            # one query it was declared for. The libpq `options` startup parameter would be the
            # other way to set it and is deliberately not used: a transaction-mode connection pooler
            # can reject an unknown startup parameter, which would break the connect outright rather
            # than bound the statement.
            with conn.cursor() as bound_cur:
                bound_cur.execute(
                    "SET LOCAL statement_timeout = %s",
                    ((timeout_s + _NATIVE_BOUND_SKEW_S) * 1000,),  # the setting is in milliseconds
                )
            # The model's schemas, so a table named without its schema still resolves (#258). Same
            # transaction and same reason for `SET LOCAL` as the timeout above: it cannot outlive this
            # statement or reach a pooled connection's next user. Present only when
            # `execute_guarded` found an unambiguous set; see `_search_path_schemas`.
            schemas = creds.get(_SEARCH_PATH_KEY)
            if schemas:
                with conn.cursor() as path_cur:
                    path_cur.execute(_search_path_statement(schemas))
            # A server-side (named) cursor so the row cap bounds TRANSFER, not just what we write:
            # psycopg2's default client-side cursor buffers the ENTIRE result before we can fetchmany,
            # so a runaway result would still be pulled whole. The named cursor streams from the
            # server in bounded batches. Read-only SELECTs (the only thing the guard admits)
            # are exactly what a server-side cursor supports.
            cur = conn.cursor(name="agami_bounded")
            cur.itersize = _resolve_row_cap() + 1  # server fetch batch = the bounded window
            # `connection.cancel()` is psycopg2's cancel: it opens a second connection and sends the
            # libpq cancel request, so it is safe to call from the watchdog thread while this one is
            # blocked in the driver.
            with _deadline(conn.cancel, timeout_s) as expired:
                try:
                    cur.execute(sql)
                    result = _collect_cursor(cur)
                except Exception:
                    if expired.is_set():
                        raise _ResourceLimit(_OUTLIVED_BUDGET)
                    raise
            if expired.is_set():
                raise _ResourceLimit(_OUTLIVED_BUDGET)
        ok = True
    except _ResourceLimit:
        raise
    except Exception as e:
        raise ExecutorError(f"Postgres execution error: {e}", code=5)
    finally:
        # The named cursor is closed HERE, by hand, rather than by a `with` around it. Closing one
        # sends `CLOSE agami_bounded` to the server, and when we are unwinding on the timeout marker
        # the transaction is already aborted, so that statement raises in turn — from inside
        # `__exit__`, where a raised exception REPLACES the one being propagated. The refusal would
        # reach the chokepoint as an ordinary driver error and be reported as a failure. Swallowing
        # it costs nothing: by this point the transaction has ended and the server-side portal is
        # gone with it, so the close is a courtesy rather than the thing that frees the resource.
        if cur is not None:
            try:
                cur.close()
            except Exception:
                pass
        # And the connection close is guarded for the same reason, one line down: an exception raised
        # inside a `finally` REPLACES the one propagating through it, so an unguarded close here would
        # destroy the marker the `except _ResourceLimit: raise` above just re-raised — and the caller
        # would read a bound we imposed as an unclassified server break. In batch mode the connection
        # stays open for the next statement unless this one broke it; `with conn` has already ended
        # the transaction, so the next `SET LOCAL` runs on a fresh one.
        _release_connection(key, conn, shared, broken=not ok)
    return result


def _run_mysql(creds: dict[str, str], sql: str) -> ExecResult:
    try:
        import pymysql  # type: ignore
    except ImportError:
        raise _driver_missing("pymysql", "pymysql", "mysql")
    _require(creds, "host", "port", "user", "password", "database")
    try:
        conn = pymysql.connect(
            host=creds["host"],
            port=int(creds["port"]),
            user=creds["user"],
            password=creds["password"],
            database=creds["database"],
            charset="utf8mb4",
            connect_timeout=10,
            autocommit=True,
        )
    except Exception as e:
        raise ExecutorError(f"MySQL connect failed: {e}", code=4)
    timeout_s = _resolve_timeout_s()
    try:
        with conn.cursor() as cur:
            # pymysql's connection has NO `cancel()`. Its two cancel-shaped methods are `close()`,
            # which sends COM_QUIT down the very socket the blocked statement owns — and so can
            # itself block on a connection that is already stuck — and `_force_close()`, which
            # closes the socket outright. Only the second one actually unblocks a statement in
            # flight, so it is named here explicitly rather than reached for by shape.
            with _deadline(conn._force_close, timeout_s) as expired:
                try:
                    cur.execute(sql)
                    result = _collect_cursor(cur)
                except Exception:
                    if expired.is_set():
                        raise _ResourceLimit(_OUTLIVED_BUDGET)
                    raise
            if expired.is_set():
                raise _ResourceLimit(_OUTLIVED_BUDGET)
    except _ResourceLimit:
        raise
    except Exception as e:
        raise ExecutorError(f"MySQL execution error: {e}", code=5)
    finally:
        # Guarded because an exception raised inside a `finally` REPLACES the one propagating through
        # it, which would destroy the marker re-raised just above. MySQL is the most exposed of the
        # ten: its cancel is `_force_close()`, which deliberately destroys the socket that this
        # `close()` then tries to write COM_QUIT to — so on exactly the timeout path this is the close
        # most likely to raise.
        try:
            conn.close()
        except Exception:
            pass
    return result


def _run_snowflake(creds: dict[str, str], sql: str) -> ExecResult:
    """Tier-3 path for Snowflake using snowflake-connector-python."""
    try:
        import snowflake.connector  # type: ignore
    except ImportError:
        raise _driver_missing("snowflake-connector-python", "snowflake-connector-python", "snowflake")
    _require(creds, "account", "user")
    if not (creds.get("password") or creds.get("authenticator")):
        raise ExecutorError(
            "Snowflake profile is missing 'password' or 'authenticator'. "
            "Add one to <artifacts_dir>/local/credentials.",
            code=2,
        )
    # Resolved before the connect, because the native backstop is a SESSION parameter and so has to
    # be handed to the connect call itself.
    timeout_s = _resolve_timeout_s()
    conn_kwargs: dict[str, Any] = {
        "account": creds["account"],
        "user": creds["user"],
        "client_session_keep_alive": False,
        "login_timeout": 15,
        # Snowflake's native server-side bound, set behind our watchdog by the usual skew so the
        # watchdog wins and the flag stays the only classification. On a warehouse the backstop is
        # worth more than elsewhere: a statement nobody is waiting for still bills credits.
        "session_parameters": {
            "STATEMENT_TIMEOUT_IN_SECONDS": timeout_s + _NATIVE_BOUND_SKEW_S,
        },
    }
    for k in ("password", "warehouse", "database", "schema", "role", "authenticator"):
        if creds.get(k):
            conn_kwargs[k] = creds[k]
    try:
        conn = snowflake.connector.connect(**conn_kwargs)
    except Exception as e:
        raise ExecutorError(f"Snowflake connect failed: {e}", code=4)
    try:
        cur = conn.cursor()

        def cancel_snowflake_statement() -> None:
            """Ask Snowflake to abort the statement this cursor is running.

            Neither the connection nor the cursor has a `cancel()` — verified against the connector's
            own source, where the only public abort is `SnowflakeCursor.abort_query(qid)` and the
            connection's cancel helpers are private. The query id is what identifies the statement to
            abort, and it exists only once the statement has been submitted; before that there is
            nothing to abort and the session parameter above is what bounds the call.
            """
            qid = cur.sfqid
            if qid:
                cur.abort_query(qid)

        with _deadline(cancel_snowflake_statement, timeout_s) as expired:
            try:
                cur.execute(sql)
                result = _collect_cursor(cur)
            except Exception:
                if expired.is_set():
                    raise _ResourceLimit(_OUTLIVED_BUDGET)
                raise
        if expired.is_set():
            raise _ResourceLimit(_OUTLIVED_BUDGET)
    except _ResourceLimit:
        raise
    except Exception as e:
        raise ExecutorError(f"Snowflake execution error: {e}", code=5)
    finally:
        try:
            conn.close()
        except Exception:
            pass
    return result


def _run_bigquery(creds: dict[str, str], sql: str) -> ExecResult:
    """Tier-3 path for BigQuery using google-cloud-bigquery.

    Required: `project`. One of: `service_account_path` (path to a JSON key
    file), OR no auth at all (falls back to Application Default Credentials —
    `gcloud auth application-default login`). Optional: `dataset` (sets the
    default dataset so unqualified table refs resolve), `location` (e.g. `US`,
    `EU`, `asia-northeast1`).
    """
    try:
        from google.cloud import bigquery  # type: ignore
        from google.oauth2 import service_account  # type: ignore
    except ImportError:
        raise _driver_missing("google-cloud-bigquery", "google-cloud-bigquery", "bigquery")

    _require(creds, "project")
    project = creds["project"]
    sa_path = creds.get("service_account_path")
    location = creds.get("location") or None

    client_kwargs: dict[str, Any] = {"project": project}
    if location:
        client_kwargs["location"] = location

    if sa_path:
        sa_path_expanded = os.path.expanduser(sa_path)
        if not os.path.exists(sa_path_expanded):
            raise ExecutorError(
                f"service_account_path '{sa_path}' doesn't exist. "
                f"Point at the JSON key file you downloaded from GCP.",
                code=2,
            )
        # Defensive chmod check — service-account JSON contains a private key.
        try:
            mode = stat.S_IMODE(os.stat(sa_path_expanded).st_mode)
            if mode not in ALLOWED_PERMS:
                sys.stderr.write(
                    f"Warning: service_account_path '{sa_path}' has permissions "
                    f"{oct(mode)} — should be 0600. The file contains a private key.\n"
                )
        except Exception:
            pass
        try:
            creds_obj = service_account.Credentials.from_service_account_file(
                sa_path_expanded
            )
            client_kwargs["credentials"] = creds_obj
        except Exception:
            # The ONE code-2 site that interpolated a third-party exception. google-auth's text can
            # carry the absolute path of the service-account key, and code 2 is the band this module
            # relays verbatim on the strength of having authored it — so an interpolated exception
            # here made "codes 2 and 3 are ours" true only approximately (ACE-039). Authored prose
            # out, the original to the server log.
            _LOG.error("BigQuery service-account credentials failed to load", exc_info=True)
            raise ExecutorError(
                "BigQuery credentials could not be loaded. Check `service_account_path` for this "
                "profile in <artifacts_dir>/local/credentials — the file must exist and be a valid "
                "service-account key.",
                code=2,
            )

    try:
        client = bigquery.Client(**client_kwargs)
    except Exception as e:
        raise ExecutorError(f"BigQuery client init failed: {e}", code=4)

    timeout_s = _resolve_timeout_s()
    # `job_timeout_ms` is BigQuery's native server-side bound, and on this engine it is the ONLY
    # bound: there is no watchdog cancel here, deliberately. BigQuery hands out no connection or
    # cursor to cancel, and the call that blocks is `job.result()`, which is reached only AFTER
    # `client.query()` has returned — so at the instant a watchdog would fire there is nothing in
    # hand to stop. Stated plainly, and accepted rather than papered over: on BigQuery a client-side
    # stall comes back as a `failed` envelope, not a `resource_limit` refusal. The query itself is
    # still stopped by the bound below, which is what keeps a runaway from scanning on unattended.
    # The usual skew is kept so this engine's number matches every other engine's.
    job_config_kwargs: dict[str, Any] = {
        "job_timeout_ms": (timeout_s + _NATIVE_BOUND_SKEW_S) * 1000,
    }
    # If `dataset` was set, prefix unqualified table references via the
    # default_dataset job config so the SQL can omit `<project>.<dataset>.`
    if creds.get("dataset"):
        try:
            job_config_kwargs["default_dataset"] = f"{project}.{creds['dataset']}"
        except Exception:
            pass

    cap = _resolve_row_cap()
    try:
        job_config = bigquery.QueryJobConfig(**job_config_kwargs)
        job = client.query(sql, job_config=job_config)
        # BigQuery has no DB-API cursor, so it can't funnel through `_collect_cursor`; apply the
        # same bounded-fetch cap here. `max_results=cap+1` bounds what the API returns (transfer),
        # and the (cap+1)th row flags truncation — the never-silent guarantee holds for BigQuery too.
        results = job.result(max_results=cap + 1)  # waits for completion; raises on error
    except _ResourceLimit:
        # Nothing in this engine raises the marker today, and this clause is still not optional: the
        # rule is that NO engine may relabel it as a driver error, and the clause below would. It is
        # what makes the rule checkable across all ten engines rather than nine.
        raise
    except Exception as e:
        raise ExecutorError(f"BigQuery execution error: {e}", code=5)

    if not results.schema:
        return ExecResult(columns=[], rows=[], truncated=False)
    columns = [f.name for f in results.schema]
    ncols = len(results.schema)
    rows: list[tuple] = []
    truncated = False
    for row in results:
        if len(rows) >= cap:
            truncated = True
            break
        rows.append(tuple(row[i] for i in range(ncols)))
    return ExecResult(columns=columns, rows=rows, truncated=truncated)


def _run_sqlite(creds: dict[str, str], sql: str) -> ExecResult:
    """Tier-3 path for SQLite using the stdlib `sqlite3` module.

    The first engine to run under the per-statement deadline. `sqlite3.Connection.interrupt()` is a
    genuine cancel — it stops the statement mid-scan from another thread — so this engine can prove
    the whole refusal contract in-process, with no network and no fixture warehouse.
    """
    import sqlite3  # always available in stdlib
    _require(creds, "path")
    path = os.path.expanduser(creds["path"])
    key = ("sqlite", path)
    try:
        # `check_same_thread=False` because every statement runs on its own bounded thread
        # (`_execute_bounded`), so a connection a batch keeps open is used from a different thread
        # each time, one statement at a time.
        conn, shared = _shared_connection(key, lambda: sqlite3.connect(path, check_same_thread=False))
    except Exception as e:
        raise ExecutorError(f"SQLite connect failed: {e}", code=4)
    # Resolved ONCE for the call, so the budget the watchdog enforces and the number the refusal
    # quotes cannot be two different values.
    timeout_s = _resolve_timeout_s()
    ok = False
    try:
        cur = conn.cursor()
        # The deadline covers the FETCH as well as the execute. `_collect_cursor` pulls `cap + 1`
        # rows in a single `fetchmany`, and on a cursor that streams its result that pull is where
        # the scan actually happens — a clock that stopped at `execute` would bound the cheap half
        # of the work and leave the expensive half unbounded.
        with _deadline(conn.interrupt, timeout_s) as expired:
            try:
                cur.execute(sql)
                result = _collect_cursor(cur)
            except Exception:
                # A cancelled statement raises `sqlite3.OperationalError("interrupted")`, whose text
                # is not a classification we would want to key on. The FLAG is the classification,
                # and it is the ONLY one: `_deadline` sets it before the cancel lands, so an error
                # raised while it is unset is the database's own — however late it arrives.
                if expired.is_set():
                    raise _ResourceLimit(_OUTLIVED_BUDGET)
                raise
        # Checked after the watchdog is disarmed, so the flag is final. A cancel can also land
        # between the two calls above, or just as the second returns, and leave nothing to raise:
        # the budget still elapsed, so the outcome is still a refusal rather than a result gathered
        # past it.
        if expired.is_set():
            raise _ResourceLimit(_OUTLIVED_BUDGET)
        ok = True
    except _ResourceLimit:
        # Ahead of the catch-all below on purpose: our own marker must reach `execute_guarded`
        # intact. Wrapped in an `ExecutorError` it would become a `failed`/`syntax` envelope, which
        # is the database's outcome rather than the bound we imposed.
        raise
    except Exception as e:
        raise ExecutorError(f"SQLite execution error: {e}", code=5)
    finally:
        # Guarded like every other engine's: an exception raised inside a `finally` REPLACES the one
        # propagating through it, so an unguarded close would silently convert the refusal above into
        # an unclassified failure. In batch mode the connection stays open unless this statement broke it.
        _release_connection(key, conn, shared, broken=not ok)
    return result


def _run_sqlserver(creds: dict[str, str], sql: str) -> ExecResult:
    """Tier-3 path for SQL Server / Azure SQL using pymssql."""
    try:
        import pymssql  # type: ignore
    except ImportError:
        raise _driver_missing("pymssql", "pymssql", "sqlserver")
    _require(creds, "host", "user", "password")
    try:
        conn = pymssql.connect(
            server=creds["host"], port=int(creds.get("port", 1433)),
            user=creds["user"], password=creds["password"],
            database=creds.get("database", ""), login_timeout=15,
        )
    except Exception as e:
        raise ExecutorError(f"SQL Server connect failed: {e}", code=4)
    timeout_s = _resolve_timeout_s()
    try:
        cur = conn.cursor()
        # pymssql's DB-API `Connection` has no `cancel()` — verified against pymssql 2.3, whose
        # connection exposes only close/commit/cursor/rollback/bulk_copy, and whose cursor exposes
        # none either. The cancel lives one layer down, on the `_mssql.MSSQLConnection` that
        # connection wraps, reachable only as the private `_conn`; that object's `cancel()` sends the
        # TDS attention packet, which is the thing that actually stops a statement in flight.
        with _deadline(conn._conn.cancel, timeout_s) as expired:
            try:
                cur.execute(sql)
                result = _collect_cursor(cur)
            except Exception:
                if expired.is_set():
                    raise _ResourceLimit(_OUTLIVED_BUDGET)
                raise
        if expired.is_set():
            raise _ResourceLimit(_OUTLIVED_BUDGET)
    except _ResourceLimit:
        raise
    except Exception as e:
        raise ExecutorError(f"SQL Server execution error: {e}", code=5)
    finally:
        try:
            conn.close()
        except Exception:
            pass
    return result


def _run_oracle(creds: dict[str, str], sql: str) -> ExecResult:
    """Tier-3 path for Oracle using python-oracledb (thin mode — no client libs)."""
    try:
        import oracledb  # type: ignore
    except ImportError:
        raise _driver_missing("python-oracledb", "oracledb", "oracle")
    _require(creds, "user", "password")
    dsn = creds.get("dsn") or creds.get("url")
    if not dsn:
        _require(creds, "host", "service_name")
        dsn = oracledb.makedsn(creds["host"], int(creds.get("port", 1521)),
                               service_name=creds["service_name"])
    try:
        conn = oracledb.connect(user=creds["user"], password=creds["password"], dsn=dsn)
    except Exception as e:
        raise ExecutorError(f"Oracle connect failed: {e}", code=4)
    timeout_s = _resolve_timeout_s()
    try:
        cur = conn.cursor()
        # `oracledb.Connection.cancel()` breaks out of the call in progress on that connection —
        # verified against python-oracledb 3.x, where it is on the CONNECTION and not on the cursor.
        with _deadline(conn.cancel, timeout_s) as expired:
            try:
                cur.execute(sql)
                result = _collect_cursor(cur)
            except Exception:
                if expired.is_set():
                    raise _ResourceLimit(_OUTLIVED_BUDGET)
                raise
        if expired.is_set():
            raise _ResourceLimit(_OUTLIVED_BUDGET)
    except _ResourceLimit:
        raise
    except Exception as e:
        raise ExecutorError(f"Oracle execution error: {e}", code=5)
    finally:
        try:
            conn.close()
        except Exception:
            pass
    return result


def _run_databricks(creds: dict[str, str], sql: str) -> ExecResult:
    """Tier-3 path for Databricks SQL warehouses using databricks-sql-connector."""
    try:
        from databricks import sql as dbsql  # type: ignore
    except ImportError:
        raise _driver_missing("databricks-sql-connector", "databricks-sql-connector", "databricks")
    _require(creds, "host", "http_path", "token")
    try:
        conn = dbsql.connect(
            server_hostname=creds["host"], http_path=creds["http_path"],
            access_token=creds["token"],
        )
    except Exception as e:
        raise ExecutorError(f"Databricks connect failed: {e}", code=4)
    timeout_s = _resolve_timeout_s()
    try:
        cur = conn.cursor()
        # The cancel is on the CURSOR here, not the connection — verified against
        # databricks-sql-connector 4.x, whose `Cursor.cancel()` posts a cancel for the operation that
        # cursor is running while its connection has none.
        with _deadline(cur.cancel, timeout_s) as expired:
            try:
                cur.execute(sql)
                result = _collect_cursor(cur)
            except Exception:
                if expired.is_set():
                    raise _ResourceLimit(_OUTLIVED_BUDGET)
                raise
        if expired.is_set():
            raise _ResourceLimit(_OUTLIVED_BUDGET)
    except _ResourceLimit:
        raise
    except Exception as e:
        raise ExecutorError(f"Databricks execution error: {e}", code=5)
    finally:
        try:
            conn.close()
        except Exception:
            pass
    return result


def _run_trino(creds: dict[str, str], sql: str) -> ExecResult:
    """Tier-3 path for Trino / Presto using the trino python client."""
    try:
        import trino  # type: ignore
    except ImportError:
        raise _driver_missing("trino", "trino", "trino")
    _require(creds, "host", "user")
    try:
        auth = None
        if creds.get("password"):
            auth = trino.auth.BasicAuthentication(creds["user"], creds["password"])
        conn = trino.dbapi.connect(
            host=creds["host"], port=int(creds.get("port", 8080)), user=creds["user"],
            catalog=creds.get("catalog"), schema=creds.get("schema"),
            http_scheme="https" if creds.get("password") else "http", auth=auth,
        )
    except Exception as e:
        raise ExecutorError(f"Trino connect failed: {e}", code=4)
    timeout_s = _resolve_timeout_s()
    try:
        cur = conn.cursor()
        # Trino's cancel is on the CURSOR — verified against the trino client, whose
        # `Cursor.cancel()` sends the coordinator a DELETE for the query that cursor started.
        with _deadline(cur.cancel, timeout_s) as expired:
            try:
                cur.execute(sql)
                result = _collect_cursor(cur)
            except Exception:
                if expired.is_set():
                    raise _ResourceLimit(_OUTLIVED_BUDGET)
                raise
        if expired.is_set():
            raise _ResourceLimit(_OUTLIVED_BUDGET)
    except _ResourceLimit:
        raise
    except Exception as e:
        raise ExecutorError(f"Trino execution error: {e}", code=5)
    finally:
        try:
            conn.close()
        except Exception:
            pass
    return result


# Option names as DuckDB's configuration reference spells them. An older DuckDB that lacks one
# refuses the connect, which surfaces as "DuckDB open failed" rather than a connection left open.
_DUCKDB_LOCKED_CONFIG = {"enable_external_access": False, "lock_configuration": True}


def _run_duckdb(creds: dict[str, str], sql: str) -> ExecResult:
    """Tier-3 path for DuckDB using the duckdb python module (file or in-memory)."""
    try:
        import duckdb  # type: ignore
    except ImportError:
        raise _driver_missing("duckdb", "duckdb", "duckdb")
    path = creds.get("path") or creds.get("database") or ":memory:"
    try:
        # DuckDB reads files and URLs from SQL (`read_csv('/any/path')`, `FROM 'https://…'`), and
        # `read_only=True` only stops writes to the database file. With external access off, the
        # one file DuckDB opens is the database named here. Locking the configuration stops a
        # statement turning a setting back on with SET, so the gate does not rest on the guard alone.
        conn = duckdb.connect(path, read_only=True, config=_DUCKDB_LOCKED_CONFIG)
    except Exception as e:
        raise ExecutorError(f"DuckDB open failed: {e}", code=4)
    timeout_s = _resolve_timeout_s()
    try:
        # `conn.interrupt()` is DuckDB's cancel, and it is on the connection — which is just as well,
        # because on this engine there is no cursor to reach for until the execute has returned:
        # `conn.execute` HANDS BACK THE CONNECTION ITSELF, so `cur` below IS `conn`. The deadline
        # therefore has to be armed around the execute as well as the fetch, and on an in-process
        # engine the execute is where the scan happens.
        with _deadline(conn.interrupt, timeout_s) as expired:
            try:
                cur = conn.execute(sql)
                result = _collect_cursor(cur)
            except Exception:
                if expired.is_set():
                    raise _ResourceLimit(_OUTLIVED_BUDGET)
                raise
        if expired.is_set():
            raise _ResourceLimit(_OUTLIVED_BUDGET)
    except _ResourceLimit:
        raise
    except Exception as e:
        raise ExecutorError(f"DuckDB execution error: {e}", code=5)
    finally:
        try:
            conn.close()
        except Exception:
            pass
    return result


_DEFAULT_MAX_ROWS = 1000  # rows a result may hold before the transfer bound refuses it

# The raw driver text of the failure this call classified, for the audit row only (ACE-039). A
# ContextVar for the same reason as the cap above: request-scoped, so concurrent in-process handlers
# cannot read each other's. `execute_guarded` CLEARS it on entry, which is the load-bearing half —
# without that, a call that succeeds after one that failed would attribute the earlier call's error
# to itself, and the audit row would name a statement that never produced it.
#
# It carries the text out-of-band rather than on the Envelope on purpose: `Failure` is `{kind,
# message}` and stays that way, because a raw field on the contract is a raw field somebody
# eventually serializes.
_last_error_detail: ContextVar[str | None] = ContextVar("_last_error_detail", default=None)

# The database's own first line, redacted, for the local command line only (#523). `main` writes it
# under the fixed sentence; nothing puts it on an Envelope, so the MCP tool and the hosted server
# never see it. Cleared on entry like the carrier above.
_last_error_cli_detail: ContextVar[str | None] = ContextVar("_last_error_cli_detail", default=None)
# Set by `main` on a local command line, the one place the detail is shown, so no served caller spends
# time redacting a line nobody reads.
_cli_detail_wanted: ContextVar[bool] = ContextVar("_cli_detail_wanted", default=False)

# Set by the MCP tool on the executor it forks: that child's stderr is relayed to the caller, so it
# must write exactly what it wrote before #523 and refuse `--build-profile`.
SERVED_CHILD_ENV = "AGAMI_SERVED_CHILD"

_DETAIL_SKIP_PREFIXES = ("hint:", "detail:", "context:")
_REDACTED = "<redacted>"
# Any key that names a credential (`access_token`, `client_secret`, `sslpassword`, ...).
_SECRET_KEY_WORDS = r"\w*(?:password|passwd|pwd|secret|token|api_?key|access_?key|private_?key|credential)\w*"
# A quoted value runs to its closing quote past `\'` and `''` escapes, or to the end of the line when it
# has none; an unquoted one runs past backslash-escaped whitespace.
_SQ_VALUE = r"'(?:[^'\\]|\\.|'')*(?:'|$)"
_DQ_VALUE = r'"(?:[^"\\]|\\.|"")*(?:"|$)'
# The value of a credential-named `key=value` field, quoted or not.
_KEY_VALUE_RE = re.compile(rf"\b(?:{_SECRET_KEY_WORDS}|host|hostaddr|user|username)\s*=\s*"
                           rf"({_SQ_VALUE}|{_DQ_VALUE}|(?:\\.|[^\s\\])+\\?)", re.IGNORECASE)
# A quoted login or host, as `Login failed for user 'sa'` or `role "demo"`, redacted whatever its length.
_QUOTED_LOGIN_RE = re.compile(rf"\b(?:server at|host|user|username|role|login)\s+({_SQ_VALUE}|{_DQ_VALUE})",
                              re.IGNORECASE)
# How much of the first line is redacted. The patterns below can rescan a long run with no spaces, so
# they never see more than this; it still leaves the 300 characters shown after redaction shortens it.
_DETAIL_WINDOW = 1200
# A shorter profile value is matched only through the two patterns above: on its own it is too likely
# to be an ordinary word in the message.
_MIN_PROFILE_VALUE_LEN = 3
_REDACT_PATTERNS = (
    # A DSN or any URL: scheme://… can carry a user, a password and a host at once.
    (re.compile(r"\b[a-z][a-z0-9+.-]*://\S+", re.IGNORECASE), _REDACTED),
    (re.compile(r"\S+@\S+"), _REDACTED),
    (re.compile(r"\b\d{1,3}(?:\.\d{1,3}){3}\b"), _REDACTED),
)
# An IPv6 candidate, full, compressed or scoped (`fe80::1%eth0`); `_redact_ipv6` keeps only what parses
# as an address, so a time such as `12:30:45` survives.
_IPV6_CANDIDATE = re.compile(r"(?<![\w:])[0-9a-f]{0,4}(?::[0-9a-f]{0,4}){2,7}(?:%[\w.-]+)?(?![\w:])",
                             re.IGNORECASE)


def _redact_ipv6(match: "re.Match[str]") -> str:
    try:
        ipaddress.IPv6Address(match.group(0).split("%", 1)[0])
    except ValueError:
        return match.group(0)
    return _REDACTED
# Credential fields whose values never appear in the detail, however the driver words its message,
# besides every field whose name says it holds a credential.
_SECRET_CRED_KEYS = ("password", "user", "username", "host", "account", "token", "access_token",
                     "private_key", "private_key_path", "credentials_path", "http_path", "dsn", "url",
                     "service_account_path")
_SECRET_CRED_KEY_RE = re.compile(_SECRET_KEY_WORDS, re.IGNORECASE)


def _is_secret_cred_key(key: Any) -> bool:
    return key in _SECRET_CRED_KEYS or bool(_SECRET_CRED_KEY_RE.fullmatch(str(key)))


def _escaped_spellings(value: str) -> set[str]:
    """`value` as written raw and as a driver may echo it inside quotes."""
    backslashed = value.replace("\\", "\\\\").replace("'", "\\'").replace('"', '\\"')
    return {value, backslashed, value.replace("'", "''"), value.replace('"', '""')}


def _credential_spans(line: str, creds: dict[str, Any] | None) -> list[tuple[int, int]]:
    """Where credentials sit in `line`, all found in the unredacted text.

    Found together rather than substituted one after another, so a profile value that is also part
    of a key name (`user: token` in `access_token=...`) cannot rewrite the key before its value is
    found; a profile value must also stand as a whole word."""
    spans = [m.span(1) for m in _KEY_VALUE_RE.finditer(line)]
    for m in _QUOTED_LOGIN_RE.finditer(line):
        start, end = m.span(1)
        closed = end - start >= 2 and line[end - 1] == line[start]
        spans.append((start + 1, end - 1 if closed else end))
    for spelling in _secret_profile_spellings(creds):
        spans += [m.span() for m in re.finditer(rf"(?<!\w){re.escape(spelling)}(?!\w)", line)]
    return spans


def _secret_profile_spellings(creds: dict[str, Any] | None) -> set[str]:
    return {spelling for k, v in (creds or {}).items()
            if _is_secret_cred_key(k) and v and len(str(v)) >= _MIN_PROFILE_VALUE_LEN
            for spelling in _escaped_spellings(str(v))}


def _detail_window(line: str, creds: dict[str, Any] | None) -> str:
    """The start of a long line, cut where no credential can be left half shown.

    The cut drops the word it lands in, since each pattern matches within one word, and then the
    start of a profile value with a space in it, which the whole-value match would no longer find."""
    if len(line) <= _DETAIL_WINDOW:
        return line
    end = _DETAIL_WINDOW
    while end and not line[end].isspace():
        end -= 1
    cut = line[:end]
    for spelling in _secret_profile_spellings(creds):
        for k in range(min(len(spelling) - 1, len(cut)), 0, -1):
            before = cut[-k - 1] if k < len(cut) else ""
            if cut.endswith(spelling[:k]) and not (before.isalnum() or before == "_"):
                cut = cut[:-k]
                break
    return cut or _REDACTED


def _redact_spans(line: str, spans: list[tuple[int, int]]) -> str:
    merged: list[list[int]] = []
    for start, end in sorted(s for s in spans if s[1] > s[0]):
        if merged and start <= merged[-1][1]:
            merged[-1][1] = max(merged[-1][1], end)
        else:
            merged.append([start, end])
    for start, end in reversed(merged):
        line = line[:start] + _REDACTED + line[end:]
    return line


def _db_error_first_line(text: str | None, sqlstate: str | None,
                         creds: dict[str, Any] | None) -> str | None:
    """The database's first line, with credentials and hosts redacted and the SQLSTATE beside it.

    Only the first line: the lines after it are where a driver puts HINT, DETAIL and CONTEXT, and a
    HINT can name a column the statement never sent."""
    line = next((ln.strip() for ln in (text or "").splitlines()
                 if ln.strip() and not ln.strip().lower().startswith(_DETAIL_SKIP_PREFIXES)), "")
    if not line:
        return None
    line = _detail_window(line, creds)
    line = _redact_spans(line, _credential_spans(line, creds))
    for pattern, replacement in _REDACT_PATTERNS:
        line = pattern.sub(replacement, line)
    line = _IPV6_CANDIDATE.sub(_redact_ipv6, line)
    line = " ".join(line.split())[:300]
    return f"{line} (SQLSTATE {sqlstate})" if sqlstate else line


def _served_child() -> bool:
    return os.environ.get(SERVED_CHILD_ENV) == "1"

# The identity the executor's connection reported for THIS call, for the audit row only. A
# ContextVar for every reason the one above is, including the clear-on-entry — an identity left
# behind by an earlier call in this context would put the wrong person on a row they never ran.
#
# **Out-of-band rather than on the Envelope, for the same reason `error_detail` is**: the Envelope is
# what a caller receives, and this is an operator field. A field on the contract is a field somebody
# eventually serializes, and the identity of the account a customer's warehouse authenticated is not
# something an end user asked for or should receive back.
#
# It exists BESIDE `ExecResult.executing_identity` rather than instead of it because the two cover
# different halves. The result carries it on the path where there is a result; this carries it on the
# path where the statement failed after the connection was opened — which is where the record earns
# its keep, since a failure nobody can attribute is the thing an operator is trying to chase down.
_last_executing_identity: ContextVar[str | None] = ContextVar(
    "_last_executing_identity", default=None
)


def report_executing_identity(identity: str | None) -> None:
    """Called by an executor as soon as its connection reports an identity — before the statement
    runs, not after it succeeds.

    **Before, and that is the whole point.** An executor that reports only on success cannot satisfy
    the criterion this exists for: a statement that fails or is refused after connecting still has to
    say who was connected. Calling this at connect time and letting the statement fail afterwards is
    what makes that true, and it is why the value does not simply ride out on `ExecResult`.

    Tolerates None so a driver that cannot answer costs nothing: the column stays null, the statement
    is unaffected, and nothing about how long it takes to fail changes. An executor that never calls
    this is not doing anything wrong — the built-in one never does.
    """
    _last_executing_identity.set(identity)


# The warehouse's own id for the statement THIS call ran, for the audit row only. Same kind as the
# two above and clear-cut for the same reason: an id left behind by an earlier call would point a
# reader at a statement this row is not about, which is worse than pointing them nowhere.
_last_warehouse_query_id: ContextVar[str | None] = ContextVar(
    "_last_warehouse_query_id", default=None
)


def report_warehouse_query_id(query_id: str | None) -> None:
    """Called by an executor that can name the statement it just ran, in the warehouse's own terms.

    **Whether an engine can is a property of the engine, not of this module.** Nothing here asks,
    branches on a database type, or knows which engines have such an id — an executor that can
    answer reports, and one that cannot never calls this. That is what keeps adding an engine a
    matter for whoever owns the connection rather than a change here.

    Reported as late as the statement allows and as early as the answer is stable, which is the
    executor's judgement to make: on some engines the id readable after a result has been consumed
    belongs to the fetch rather than to the statement, and only the executor is in a position to
    know when it is reading the right one.

    Tolerates None so an engine with nothing to say costs nothing: the column stays null, and null
    is a claim rather than a gap.
    """
    _last_warehouse_query_id.set(query_id)

# The classified outcome of THIS call, for the tool-call recorder (ACE-098). `tools.record_tool_call`
# derived `success` / `error_kind` by `json.loads`-ing the serialized body and reading
# `refusal["rule"]` out of it — so the tool_calls row's account of WHY a call failed depended on our
# own wire shape holding still, which is exactly what principle 7's re-derivation bar cannot rest on.
#
# It has to travel out-of-band because the tool handler returns a `str`: by the time the transport
# runs its `finally`, the Envelope is gone and a serialized body is all there is. Same mechanism and
# same reasoning as `_last_error_detail` directly above, including the clear-on-entry — a verdict
# left behind by an earlier call must never label this one — and the same reason it is a ContextVar
# rather than a module global: the in-process path runs tool handlers on worker threads.
#
# **Read by the TRANSPORT, out of a context it owns.** That is not a detail — a ContextVar set
# inside `async_offload.run_blocking`'s worker thread is invisible to the caller and to every other
# worker, because anyio hands the thread a COPY of the context. Verified rather than assumed: a var
# set in one `run_blocking` reads back `None` both in the request task and in a second
# `run_blocking`. So `mcp_http` runs the handler inside its own `contextvars.copy_context()` and
# reads the result out of that object afterwards. A plain "set here, read there" would silently
# record nothing on the one surface that records tool calls at all.
#
# `(status, rule, kind, row_count)`, not the whole Envelope: the transport needs to say whether the
# call succeeded, which gate stopped it, what kind of failure it was, and how many rows came back.
# The kind rides here rather than in a ContextVar of its own: without it the row said the
# literal `failed` for a syntax error, a timeout and an authentication failure alike. Putting a
# contract object in here invites somebody to serialize it from the transport instead of from the
# one place that owns the wire shape.
_last_outcome: ContextVar[tuple[str, str | None, str | None, int | None] | None] = ContextVar(
    "_last_outcome", default=None
)

# The semantic model `_model_safety` resolved for THIS call, so the receipt describes the model the
# gates actually consulted rather than one re-resolved a moment later — and so the hosted path loads
# it ONCE per query rather than twice (`_resolve_guard_model` is a full DB or disk load and is not
# cached at this layer). A ContextVar for the same reason as the two above: the in-process path runs
# tool handlers on worker threads, so a module global would race. `execute_guarded` clears it on
# entry, which is the load-bearing half — a model left behind by an earlier call must never describe
# this one.
#
# `_model_safety` cannot simply return it. Its `(sql, verdict)` two-tuple is unpacked by
# `execute_guarded` and by the enumeration sentinel, and widening the contract of the safety pass to
# carry a value only the receipt wants is a worse trade than this carrier.
_guard_model: ContextVar[Any | None] = ContextVar("_guard_model", default=None)

# Set by `_resolve_guard_model` when the model store failed and nothing else supplied a model; read
# by `_model_safety` right after, which clears it first. See `_resolve_guard_model`.
_guard_store_failed: ContextVar[bool] = ContextVar("_guard_store_failed", default=False)

# The shape `_model_safety` read off THIS call's parsed statement — "aggregate", "listing", or None
# when there was no tree to read. Carried for exactly one consumer: the result-bound refusal, which
# must not tell an aggregate caller to add a `LIMIT` (ACE-087).
#
# It is a carrier for the same reason `_guard_model` is, plus one this module cannot get around: the
# classification needs sqlglot and this module ships in the stdlib-only vendored mirror, so the
# verdict site literally cannot compute it. `semantic_model.runtime.statement_shape` does it where
# the tree already is, and the answer travels as a plain string.
#
# None is a real, reachable answer rather than an error, and by more routes than the obvious one:
# the vendored mirror has no `runtime` to import, `no_safety=True` skips the pass entirely, and a
# local install returns from `_model_safety` before the classify line when the model package is
# absent or no model has been built yet. All of them get the shape-neutral remediation, which is why
# that third text is not a defensive branch — it is the answer for every deployment without a model.
_guard_shape: ContextVar[str | None] = ContextVar("_guard_shape", default=None)
# What a timeout refusal can say about WHY the statement was slow (#451): one sentence per outer join
# between plain tables, in the caller's own names and never the model's facts. Computed
# where `_guard_shape` is, for the same reason (this module cannot import sqlglot), and empty when the
# model pass did not run or the statement has no such join.
_guard_scan: ContextVar[tuple[str, ...]] = ContextVar("_guard_scan", default=())

# The ACE-101 posture, resolved ONCE per call and then fixed for the rest of it.
#
# `_governance_enforced()` is deliberately read per call so an operator can flip the switch on a
# running deployment. That is the feature, and it is also the hazard: within ONE request the posture
# is consulted in four places, and on the fork path two of them are in different PROCESSES. The child
# decides whether the gates run; the parent, after the child has exited, decides what the receipt
# says. Flip the variable ON in that window, which is exactly the operation the per-call read exists
# to enable, performed by an operator who has just finished validating the gates, and the child
# executed unguarded while the parent resolves the model itself and assembles a full, populated
# receipt claiming the gates ran. That is the one defect this whole spec must not ship.
#
# So the posture is pinned at the top of a call and every later reader takes the pinned value.
# Unpinned (`None`) it falls back to reading the environment, which is what a direct in-process caller
# of a single helper gets and what the tests exercise.
_pass_posture: ContextVar[bool | None] = ContextVar("_pass_posture", default=None)


def _model_pass_disabled_by_env() -> bool:
    """Whether the environment, right now, says the pass is off.

    The single spelling of the condition. It was written out four times before, once per site, and
    the fifth site (the hosted server's boot warning) got it wrong by dropping the `_hosted()` half,
    which is the argument for naming it rather than repeating it.

    Callers that are answering for a STATEMENT want `_model_pass_disabled` below instead. This one is
    for the two that legitimately have no call to be scoped to: pinning at the top of a request, and
    the server's boot warning, which runs once before any request exists.
    """
    return _hosted() and not _governance_enforced()


def _model_pass_disabled() -> bool:
    """Whether the semantic-model pass is off for THIS call.

    The pinned answer when there is one, so every reader within a call agrees; otherwise the
    environment. See `_pass_posture` for why a call is pinned at all.
    """
    pinned = _pass_posture.get()
    if pinned is not None:
        return pinned
    return _model_pass_disabled_by_env()


def _pin_model_pass_posture() -> bool:
    """Resolve the posture once and fix it for the remainder of this call. Returns what was pinned.

    Called at the two entry points a request can arrive through: `execute_guarded` (in-process, and
    the child's own entry across the fork) and `tools._tool_execute_sql` (the parent side of the
    fork, which must reach the same answer its child did). Everything downstream reads
    `_model_pass_disabled()` and therefore cannot observe a change made mid-call.
    """
    value = _model_pass_disabled_by_env()
    _pass_posture.set(value)
    return value


# The effective (row cap, timeout seconds) for THIS call, when the caller's organisation has its own
# (#329). Absent means "the deployment's environment", which is every call that did not come through
# a pinning entry point. Both numbers in one value rather than two ContextVars, so a reader can never
# see one organisation's row cap beside another's deadline.
#
# This is a second, higher-precedence input to the budget, which is exactly the hazard
# `_resolve_timeout_s` used to rule out by having no such thing: a value that outranks the environment
# in the parent and is invisible to a forked child would let the supervisor bound the parent derives
# sit below the budget the child enforces. It is allowed now on the same terms `_pass_posture` was:
# it is resolved ONCE per call, before any bound is derived, and `tools._pass_child_env` writes both
# numbers into the child's `AGAMI_SQL_MAX_ROWS` / `AGAMI_SQL_TIMEOUT_S`, so the child re-resolves the
# identical budget from its environment. The fork carries it explicitly; it is never lost across it.
#
# The values held here are already validated positive ints — the provider that supplies them lives in
# `tools`, which does the checking, so nothing here needs to re-parse them.
_statement_limits: ContextVar[tuple[int, int] | None] = ContextVar(
    "_statement_limits", default=None
)


def _pin_statement_limits(max_rows: int, timeout_s: int) -> Token[tuple[int, int] | None]:
    """Fix this call's effective budget. Returns the token the caller must reset with, in a
    `finally`: the pin is request-scoped, and one left behind on a reused worker would hand the next
    organisation's call this one's limits."""
    return _statement_limits.set((max_rows, timeout_s))


def _row_cap_from_env() -> int:
    """The DEPLOYMENT row cap: `AGAMI_SQL_MAX_ROWS`, default 1000 when unset. An operator owns their
    availability tradeoff and may set it higher OR lower than 1000; it is NOT a hard 1000 ceiling. A
    missing/invalid/zero/unrepresentable env value falls back to 1000."""
    raw = os.environ.get("AGAMI_SQL_MAX_ROWS", "").strip()
    # `isdecimal`, not `isdigit`, for the reason `_timeout_s_from_env` gives: `isdigit` admits `²`,
    # which `int()` then refuses. `tools` now resolves this while building its registry, so a raise
    # here would stop the module importing at all rather than failing one call.
    cap = int(raw) if raw.isdecimal() else _DEFAULT_MAX_ROWS
    if cap <= 0 or not _row_cap_is_representable(cap):
        cap = _DEFAULT_MAX_ROWS  # "0" / "00" → the default, never an empty result
    return cap


def _row_cap_is_representable(cap: int) -> bool:
    """Whether the drivers can be asked for this cap. Not a ceiling (#329): every engine fetches
    `cap + 1` rows in one call (`fetchmany`, psycopg2's `itersize`), and the C drivers hold that count
    in a signed 32-bit int — past it the fetch raises `OverflowError` after the statement has run."""
    return cap + 1 <= 2**31 - 1


def _resolve_row_cap() -> int:
    """Effective result-row cap for THIS call: the organisation's own when a call pinned one
    (`_statement_limits`, #329), otherwise the deployment's (`_row_cap_from_env`).

    No per-CALL override exists, and that is unchanged. One used to be able to lower the cap, and it
    went with the trim (ACE-087): the one thing a caller might know better than the deployment — that
    it wants MORE rows — is the thing a lowering-only override structurally could not express, and a
    caller that wants 200 rows says so in the statement, where the intent is legible to everything
    downstream. What the pin carries is an administrator's setting for the organisation, resolved
    before the call and not chosen by it."""
    pinned = _statement_limits.get()
    if pinned is not None:
        return pinned[0]
    return _row_cap_from_env()


_DEFAULT_TIMEOUT_S = 30  # wall-clock seconds one statement may run before the watchdog cancels it
# How far BEHIND our own watchdog a NATIVE server-side bound is set, on the three engines that have
# one. The skew is the whole point: our watchdog fires at the budget, the engine's own bound five
# seconds later, so the watchdog always wins the race and its Event stays the SOLE classification
# signal. Reverse the order and a server-side kill would beat us to the statement, the flag would be
# clear, and the refusal would come back as an ordinary database failure. The native bound is a
# backstop for the one case the watchdog cannot cover — our process dying with a statement in
# flight, which would otherwise leave the engine scanning for nobody.
_NATIVE_BOUND_SKEW_S = 5
# How far behind the watchdog the OUTER bound sits — the one `execute_guarded` puts around
# `executor.execute` itself, so an INJECTED executor is bounded too. The four bounds are one ordered
# family resolved from the same budget, innermost first:
#
#     watchdog (timeout_s) < native (+5) < outer (+10) < supervisor (+60)
#
# and the order is the contract. The inner watchdog must always win, because it is the only layer
# that can attribute the stop to the statement and hand the caller the precise refusal; every layer
# behind it is a backstop for a failure the layer in front of it cannot see. Collapse the order and
# a bound we imposed comes back as something else — a native server-side kill reads as an ordinary
# database error, and a supervisor kill reads as `failed`/`timeout` naming nothing the caller can
# act on. Both are strictly worse answers to the same event.
_OUTER_BOUND_SKEW_S = 10
# The OUTERMOST bound: how far behind the watchdog the subprocess supervisor in `tools` stops waiting
# for a forked child. It lives here, next to its three siblings, so the whole family is derived from
# one resolver and one place — the supervisor was a hardcoded 240s, which for any statement budget
# approaching it became the FIRST bound to fire and inverted the order. Its slack is large because it
# bounds a whole process (interpreter start, model load, credential resolution, connect) rather than
# a statement.
_SUPERVISOR_SKEW_S = 60
# How many worker threads `_execute_bounded` may have given up on at once, process-wide. That layer
# holds nothing it can cancel, so every expiry abandons a thread which still occupies a pooled
# connection and, server-side, a running statement. On the built-in path the inner watchdog fires ten
# seconds earlier, so reaching the outer bound means a cancel already failed — rare, and an honest
# cost. On an INJECTED executor there is no inner watchdog at all, so every slow statement abandons
# one, and because the caller's own thread is freed at the bound the abandonments accumulate with no
# ceiling of their own: the anyio worker limiter used to supply that ceiling by blocking the caller,
# and bounding the wait removed it. The cap restores one explicitly. 8 is deliberately far below both
# that former limiter and a typical warehouse connection pool, so a saturated executor loses a
# minority of the pool to work nobody is waiting for rather than taking the datasource away from the
# whole organization.
_MAX_ABANDONED_WORKERS = 8
_abandoned_lock = threading.Lock()
_abandoned_workers = 0


def _resolve_timeout_s() -> int:
    """Effective per-statement timeout for THIS call, in whole seconds: the organisation's own when
    a call pinned one (`_statement_limits`, #329), otherwise the deployment's (`_timeout_s_from_env`).
    Every bound in the ordered family — watchdog, native skew, outer bound, supervisor — reads this,
    so they all derive from the one effective budget.

    **Two sources, and one budget on both sides of the fork.** The environment used to be the ONLY
    source, deliberately: a request-scoped override would outrank it in the parent and be invisible to
    a forked child, which re-resolves from `os.environ` alone — so the supervisor bound the parent
    derives could sit BELOW the budget the child actually enforces and fire first, inverting the
    ordered family the whole design rests on. A per-organisation limit needs exactly such an override,
    so the hazard is now closed by construction instead of by absence: the pin is set once per call,
    before the supervisor bound is derived, and `tools._pass_child_env` writes the pinned numbers into
    the child's environment, where this same resolver (with no pin of its own) reads them back. The
    parent and the child therefore reach the identical number, which is the property the old rule
    existed to guarantee."""
    pinned = _statement_limits.get()
    if pinned is not None:
        return pinned[1]
    return _timeout_s_from_env()


def _timeout_is_representable(timeout_s: int) -> bool:
    """Whether every bound derived from `timeout_s` can actually be armed.

    Not a ceiling — there is deliberately none (#329) — but a statement of what the platform can
    express. `threading.Timer` (the watchdog), `Thread.join` (the outer bound) and the supervisor's
    wait all refuse a timeout at or above `threading.TIMEOUT_MAX` with an `OverflowError`. The outer
    bound raises it AFTER its worker has started and BEFORE the abandonment is counted, so an
    unrepresentable budget would not merely fail one call: it would leave `_MAX_ABANDONED_WORKERS`
    bounding nothing. The engines' native backstops are narrower still: Snowflake's
    `STATEMENT_TIMEOUT_IN_SECONDS` stops at 604,800 (seven days), the smallest maximum among the
    engines, and Postgres's `statement_timeout` is an int32 of milliseconds — past either, the native
    bound fails before the query runs. Seven days is inside every one of those, so it is the one bound
    checked, and a value past it is treated as unusable like any other and falls back to the
    deployment's. It is checked on the NATIVE value, which is the budget plus `_NATIVE_BOUND_SKEW_S`,
    because that is the number the engine receives — so the largest usable budget is 604,795."""
    return timeout_s + _NATIVE_BOUND_SKEW_S <= 604_800


def _timeout_s_from_env() -> int:
    """The DEPLOYMENT per-statement timeout: `AGAMI_SQL_TIMEOUT_S`, default 30 when unset. An operator
    owns their availability tradeoff and may set it higher OR lower than 30. A missing or non-positive
    value falls back to the default. It is also what an organisation with no limit of its own gets,
    and what a forked child reads the pinned budget back from.

    Unlike `_row_cap_from_env`, a value that is PRESENT and does not survive to become the budget is
    logged at warning before the fallback. That covers `45.5` and `30s`, which cannot be read at all,
    and equally `-5` and `0`, which can be read and are then declined: an operator who wrote either
    asked for something specific, and a deployment quietly running 30 instead is exactly the
    invisible degradation the warning exists against. The warning goes to the module logger and never
    to stderr, because the subprocess transport parses stderr and an extra line there would break
    that contract."""
    raw = os.environ.get("AGAMI_SQL_TIMEOUT_S", "").strip()
    digits = raw[1:] if raw.startswith("-") else raw  # a leading minus is a value, not a typo
    # `isdecimal`, not `isdigit`: the latter admits `²` and `①`, which `int()` then refuses — turning
    # a misconfigured deployment into a ValueError raised out of this resolver, at a call site (the
    # fork path's supervisor bound) that sits outside any handler.
    written = int(raw) if digits.isdecimal() else None
    usable = written is not None and written > 0 and _timeout_is_representable(written)
    timeout_s = written if usable else _DEFAULT_TIMEOUT_S
    if raw and timeout_s != written:
        _LOG.warning(
            "AGAMI_SQL_TIMEOUT_S=%r is not a usable whole number of seconds; falling back to %ds.",
            raw,
            _DEFAULT_TIMEOUT_S,
        )
    return timeout_s


class _ResourceLimit(Exception):
    """Raised when our own watchdog fired, so a cancelled statement unwinds the engine function the
    same way any other failure does and the surrounding transaction rolls back. It is an internal
    marker only: it is always caught and translated inside this module and never crosses the tool
    boundary."""


class _OuterBoundExpired(_ResourceLimit):
    """Raised when the OUTER bound expired: the executor never returned and we stopped waiting.

    A subclass, so the one `except _ResourceLimit` handler in `execute_guarded` produces exactly one
    refusal for either layer and no second one can be minted. It stays distinguishable because the
    two events are not the same event: the watchdog CANCELLED a statement it holds a connection to,
    while this layer only abandoned its wait — so the sentence the caller reads differs, and saying
    "cancelled" here would be false.
    """


class _ExecutorSaturated(_ResourceLimit):
    """Raised INSTEAD of starting a statement, when the abandoned-worker cap is already reached.

    A sibling of `_OuterBoundExpired` under the same parent for the same reason — one handler, one
    refusal — and distinguishable for the same reason too: this statement did not run long, it did
    not run at all. What we observed is the executor, not the statement, so the sentence the caller
    reads must not blame the query it just sent.
    """


# The marker's message, single-sourced because every engine raises it. It is diagnostic text, not
# caller-facing: the refusal `execute_guarded` builds re-resolves the budget and writes its own
# detail, so nothing a caller reads comes from here.
_OUTLIVED_BUDGET = "the statement outlived its per-statement budget"
# The outer marker's message, and diagnostic in the same way — it names the executor rather than the
# statement, because at this layer the statement is not the thing we observed.
_OUTLIVED_OUTER_BOUND = "the executor outlived the outer bound around it"
# The saturation marker's message, diagnostic in the same way again.
_EXECUTOR_SATURATED = "the executor already has its limit of abandoned calls outstanding"

# The remediation names only what would make THIS statement executable: on the served path the caller
# is an assistant with no shell and no deployment, so naming the environment variable would be advice
# it cannot take, addressed to someone who is not reading.
_NARROW_IT = ("Narrow the time range, reduce the grouping, or add a selective filter, "
              "then run it again.")


def _narrow_it() -> str:
    """The time-bound remediation: the outer-join shape the statement uses, in its own table names,
    when it has one (#451), then the generic advice. At most two shapes, so the refusal stays one
    short paragraph."""
    return " ".join([*_guard_scan.get()[:2], _NARROW_IT])

# The transfer bound's remediation, keyed by the shape `_guard_shape` carries. Three entries rather
# than one, because the right fix genuinely differs and the wrong one is not merely unhelpful:
#
#   * A LISTING can be bounded. `LIMIT` without `ORDER BY` still returns an arbitrary subset — the
#     engine's emission order is not a promise — so the ORDER BY is what turns "some rows" into "the
#     rows you asked for", and it is named first for that reason.
#   * An AGGREGATE cannot. `LIMIT` on a grouped result silently drops groups, and a partial breakdown
#     reads exactly like a complete one: no row is wrong, the total is. That is a worse outcome than
#     the refusal the caller just got. The REMEDIATION does not warn against `LIMIT`; it does not
#     mention it at all. The reader here is usually an LLM, negation is what an LLM follows least
#     reliably, and "do not add a LIMIT" puts the token in front of it either way. Absence is the
#     stronger control, and it is also what makes the acceptance check a plain one.
#
#     Scoped to the remediation deliberately: the shared `detail` says "the {N}-row limit", and that
#     stays. It is prose naming the ceiling, not an instruction to write a clause — the same thing
#     ACE-038's timeout detail does with its seconds — and the remediation is the field a caller acts
#     on. Stripping the word from the detail too would cost the caller the one number they need.
#   * None means nothing parsed the statement — the vendored mirror has no `runtime` to call, and
#     `no_safety=True` skips the pass that sets the shape. Guessing "listing" here would hand an
#     aggregate caller the one instruction that corrupts their answer, so this text hands the fork
#     back to the caller, who does know which they wrote, and makes `LIMIT` conditional on it.
# The keys are exactly `runtime.statement_shape`'s return domain, and the lookup below is direct
# rather than defaulted on purpose: a fifth shape added there without a text here should fail loudly
# in the first test that runs it, not quietly serve the neutral wording and let a shape ship with no
# advice of its own. Adding a shape means adding an entry.
_RESULT_BOUND_REMEDIATION = {
    "listing": "Bound the result with LIMIT, and add an ORDER BY so the rows you get back are the "
               "ones you meant to ask for.",
    "aggregate": "Narrow the grouping, or add a selective filter, so the whole breakdown fits within "
                 "the row cap, then run it again.",
    None: "Add a selective filter to narrow the result. If it is a plain row listing rather than an "
          "aggregate, you can instead bound it with LIMIT and an ORDER BY.",
}


def _resource_limit_refusal(exc: _ResourceLimit | None) -> Refusal:
    """The ONE `resource_limit` refusal, built from whichever of the four bounds stopped the call.

    Single-sourced because two entries into the engines lead here — the guarded chokepoint and the
    subprocess/CLI adapter — so neither can drift into wording the other does not have.

    `exc is None` is the fourth bound, and the only one that is not a time bound: the result-transfer
    ceiling (ACE-087). It arrives with no marker because there is nothing to raise — overflow is a
    flag on a result the executor already returned — so the absence of an exception IS the signal.

    What this deliberately no longer preserves is indistinguishability. The three time bounds still
    read alike, but a transfer refusal names rows where a timeout names seconds, and its remediation
    is shaped by the statement. That is the point of it: "add a LIMIT" and "narrow the grouping" are
    different fixes, and a caller who gets the wrong one is worse off than one who gets neither. The
    invariant that survives is one rule with one emit site, not one sentence.

    The budget is re-resolved rather than carried: nothing between the engine call and here can
    change what the resolvers read — the call's pinned organisation limits, or the environment when
    none were pinned (and, in a forked child, the environment its parent wrote the pin into) — so
    both `_resolve_timeout_s` and `_resolve_row_cap` return the same number the bound itself used. The configured number belongs in the detail — it
    is a deployment setting, not a data value, and a bound the caller cannot see is one it cannot
    plan around.
    """
    if exc is None:
        # The transfer bound. No rows come back with this: an unordered prefix of a larger result is
        # an arbitrary sample, and returning it under a `status=ok` is a wrong answer wearing a right
        # one's clothes.
        detail = (
            f"The result exceeded the {_resolve_row_cap()}-row limit, so it was not returned."
        )
        return refuse(RULE_RESOURCE_LIMIT, detail=detail,
                      remediation=_RESULT_BOUND_REMEDIATION[_guard_shape.get()])
    timeout_s = _resolve_timeout_s()
    if isinstance(exc, _ExecutorSaturated):
        # Nothing ran, so nothing about THIS statement is the finding. Saying "your query was too
        # slow" here would be false and would send the caller off simplifying a statement that is
        # very possibly fine.
        detail = (
            "The executor is saturated: too many earlier calls have not returned, so this "
            "statement was not started."
        )
        remediation = "Wait for the calls already in flight to finish, then run it again."
    elif isinstance(exc, _OuterBoundExpired):
        # The outer layer holds no connection, so it stopped WAITING rather than stopping the
        # statement. "Cancelled" would be a claim we cannot make: the worker is still inside the
        # driver call and the statement may still be running. The caller is told what we actually
        # know, and the number quoted is the bound that actually elapsed.
        detail = (
            f"The executor did not return within the {timeout_s + _OUTER_BOUND_SKEW_S}s limit "
            "and the query was abandoned."
        )
        remediation = _narrow_it()
    else:
        detail = f"The statement ran longer than the {timeout_s}s limit and was cancelled."
        remediation = _narrow_it()
    return refuse(RULE_RESOURCE_LIMIT, detail=detail, remediation=remediation)


@contextlib.contextmanager
def _deadline(cancel: Callable[[], None], timeout_s: float) -> Iterator[threading.Event]:
    """Arm a watchdog that calls `cancel` if the wrapped block outlives `timeout_s`, and yield the
    `threading.Event` that says whether it fired.

    The event is set BEFORE `cancel` runs. Order matters: whoever catches the driver error that the
    cancellation provokes must be able to read an already-set flag and attribute the failure to us
    rather than to the database. A `cancel` that raises is swallowed and logged, because some drivers
    raise when cancelled from a thread other than the one running the statement, and an exception
    escaping a timer thread is both unhandleable by the caller and invisible in the result.

    **The disarm is a JOIN, not a request.** `threading.Timer.cancel()` only sets the timer's internal
    `finished` Event, so a `fire` that already passed its own check runs to completion regardless —
    setting the flag and delivering a cancel AFTER this block has returned. Both consequences are
    real: every engine re-reads the flag once the block has exited and would read a stale `False`, and
    a cancel arriving late lands on a connection the engine has moved on from, which on a pooled one
    is by then someone else's statement. The lock plus the flag close that: a `fire` that loses the
    race neither sets the Event nor calls `cancel`, and a `fire` that wins holds the lock across the
    cancel, so the disarm waits for it. The wait is bounded by the layer outside this one — a cancel
    that hangs is what the outer bound around the whole executor call exists to survive."""
    fired = threading.Event()
    lock = threading.Lock()
    # Assigned only below, in the enclosing scope, and only read inside `fire` — so the closure sees
    # the current value with no `nonlocal` and no mutable box.
    disarmed = False

    def fire() -> None:
        with lock:
            if disarmed:
                return  # the block already returned; there is nothing of ours left to stop
            fired.set()
            try:
                cancel()
            except Exception as exc:
                _LOG.warning("Cancelling the statement after its timeout expired failed: %s", exc)

    timer = threading.Timer(timeout_s, fire)
    timer.daemon = True  # a hung cancel must never hold the interpreter open at shutdown
    timer.start()
    try:
        yield fired
    finally:
        # Claim the race under the lock FIRST, then ask the timer to stand down. `Timer.cancel()` is
        # not a join, so doing it the other way round leaves a window between this block returning
        # and the flag being set, in which a `fire` that has already expired can still take the lock
        # and mark a statement that actually completed. Taking the lock first closes that window: a
        # `fire` already holding the lock is waited for, and every other `fire` observes `disarmed`.
        with lock:
            disarmed = True
        timer.cancel()  # belt and braces, for a timer that has not started running yet


def _collect_cursor(cur: Any) -> ExecResult:
    """Fetch at most the row cap from a DB-API cursor into an ``ExecResult`` with **native types**.
    `fetchmany(cap + 1)` — never `fetchall` — so a huge result can't be buffered whole; a (cap+1)th
    row means there was more, and `execute_guarded` turns that into a refusal (ACE-087). The rows
    below the cap are still returned here rather than dropped on the spot: this function reports what
    it found and the chokepoint decides, which is what keeps the decision in one place. The SQL
    itself is untouched (no injected LIMIT). Every DB-API engine shares this one implementation, so
    the bound is applied once, identically.

    Fetch FIRST, then read ``cur.description``: a psycopg2 **server-side (named) cursor** — which the
    Postgres/Redshift path uses to bound transfer — reports ``description is None`` until the
    first fetch, so reading it beforehand would drop EVERY row of a real Postgres result. Client-side
    cursors (sqlite/mysql/…) set ``description`` at execute, so fetch-first is equally correct there."""
    cap = _resolve_row_cap()
    fetched = cur.fetchmany(cap + 1)
    if cur.description is None:
        # A statement with no result set. The read-only guard admits only SELECT/WITH…SELECT (which
        # always have a result set), so this is defensive; emit nothing, matching the old sink.
        return ExecResult(columns=[], rows=[], truncated=False)
    columns = [d[0] for d in cur.description]
    truncated = len(fetched) > cap
    return ExecResult(columns=columns, rows=[tuple(r) for r in fetched[:cap]], truncated=truncated)


def _utf8_stdout() -> None:
    """Make stdout the wire `_emit_result_csv` assumes: UTF-8 bytes, rows exactly as csv wrote them;
    and stderr UTF-8 too, because every caller decodes both streams as UTF-8 and a database's error
    text, written to stderr, can carry any character.

    On Windows a piped stdout encodes in the ANSI code page, so a value outside it raises, and it
    turns every "\n" into "\r\n" — including the one inside csv's own "\r\n" terminator, so each
    row arrives as "\r\r\n" and a universal-newline reader sees a blank row after every real one.
    The terminator stays: it is the cross-platform wire format, pinned byte for byte by
    `test_ah012_executor_seam`. Only the stream changes. A replaced stream (a test's capture) may
    have no `reconfigure`, and needs none."""
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", newline="")
    if hasattr(sys.stderr, "reconfigure"):
        sys.stderr.reconfigure(encoding="utf-8")


def _emit_result_csv(result: ExecResult) -> None:
    """Serialize an ``ExecResult`` to stdout as CSV — the subprocess/CLI wire: header row then data
    rows. This is the *single, final* text serialization for the fork path; the in-process path
    skips it and returns the native rows straight to the tool edge.

    Nothing is written to stderr any more. A `{"truncated": …}` marker used to ride there beside the
    rows; a result that overflows never reaches this function now, because ``main`` branches to
    ``_write_refusal`` before it (ACE-087). That also restores a property ``_write_refusal``'s
    docstring asserts and the marker quietly broke: stderr carries one JSON object or nothing."""
    if not result.columns:  # cursor had no description → wrote nothing (e.g. a non-row statement)
        return
    writer = csv.writer(sys.stdout)
    writer.writerow(result.columns)
    for row in result.rows:
        writer.writerow(row)


def _hosted() -> bool:
    """The served (hosted) path is signalled by a configured database — the same signal
    `tools._load_org` / `Store.from_env` use. On it, a missing model is a safety failure (fail
    closed); locally (no DB) a not-yet-built model legitimately means 'no model yet'."""
    return bool(os.environ.get("AGAMI_DB_URL") or os.environ.get("APP_DATABASE_URL"))


def _governance_enforced() -> bool:
    """Whether the semantic-model pass runs on this deployment (ACE-101). Default OFF.

    The one place a deployment can turn off the 4b/4c half of the guard: table scope, column scope,
    the star ban, the readability and scopability gates, the three `model_unavailable` branches, and
    the engine-mismatch check. It exists because those refuse on facts about OUR parser and OUR model
    resolution rather than about the caller's statement: a dialect drift or a model that will not
    resolve refuses EVERY query on the server until an operator intervenes, and until this switch
    there was no way to bring a server up without them.

    **It cannot reach the gates that stop a statement writing, calling a dangerous function, or
    outrunning its bounds**, and that much is structural rather than a rule to remember:
    `check_read_only` and `check_no_recon` are composed in `execute_guarded` ABOVE the semantic-model
    pass, the resource bounds are applied around the executor below it, and `sql_guard` imports only
    `re` and `typing` so neither gate degrades when the pass is skipped. The least-privilege
    read-only DB role, the primary control F9 names with this layer as defense-in-depth, is untouched
    either way.

    **What it DOES reach, stated plainly because the honest version is short and the flattering one
    is wrong:** with the pass off, a statement may name any table and any column the connecting role
    can read, including columns deliberately excluded from the model, which is the only mechanism
    REQ-021 offers for "this must not be readable". `SELECT *` is permitted, so one star returns every
    physical column. And **schema enumeration through catalog RELATIONS is reachable**:
    `check_no_recon` denies catalog FUNCTIONS, while `information_schema.tables`, `pg_catalog.pg_class`
    and `sqlite_master` in a FROM clause were only ever refused by `check_table_scope`, which is
    inside this pass. The read-only grant this project recommends does not revoke catalog access, so
    with the pass off nothing backstops it. See ACE-102, which moves catalog relations into
    `check_no_recon` so that half becomes structural too.

    Default OFF deliberately inverts the fail-closed default every other gate takes, and the
    inversion is written into REQ-014 rather than left as drift between the register and this file.
    The carve-out is standing, not time-boxed: no trigger retires it.

    Read per call rather than cached at import, like `_hosted()` above and
    `oidc.public_signup_enabled` whose parsing this copies, so flipping the variable on a running
    deployment takes effect on the next request with no redeploy, and a test can `monkeypatch.setenv`
    it. Anything unrecognized is OFF, which is the direction that cannot surprise an operator who
    typo'd the value into a server they believed was enforcing.
    """
    return os.environ.get("AGAMI_GOVERNANCE_ENFORCED", "").strip().lower() in {"1", "true", "yes", "on"}


def _audit_store_reachable() -> bool:
    """Whether the audit store can be opened right now AND holds the tables the record is written
    to — the pre-execution half of principle 7 (ACE-097).

    Recording happens at the tool edge, AFTER the statement ran: `tools._record_execution` is called
    from `tools._emit`, the serializer. So closing the swallows there can only turn a lost record
    into a raised exception on a statement that already reached the customer's database. Refusing
    *instead of* executing needs the question asked before execution, and this is that question.

    `Store.from_env()` is the probe rather than a DSN parse because it is not a parse:
    `Store.connect` calls `psycopg2.connect` / `sqlite3.connect` eagerly, so constructing one either
    reaches the database or raises. It is also the identical call `_record_query` will make, which
    is what makes the answer relevant rather than merely adjacent — a probe that opens a different
    connection than the writer would is a probe of something else.

    **Costs one connect per served call.** Deliberate and measured against the alternatives: a cached
    health flag is stale in exactly the direction that matters (it says yes while the store is
    already gone), and anything cheaper does not establish reachability at all. The deployment
    already pays a comparable per-request open in `tools._model_version`; pooling the pair is
    ACE-028's, not this slice's.

    **Opening is not enough, so it also reads the migration record.** A fresh database, or one a
    migration run stopped part-way through, opens perfectly and then fails the recording INSERT on a
    missing table or column — after the statement has run. The HTTP server migrates at boot and
    refuses to start on a failure, but the stdio server migrates nothing, so pointed at a new app
    database it executed unrecorded on every call. Any core migration missing from
    `schema_migrations` therefore refuses exactly as an unopenable store does. It is one read of a
    table of a few dozen rows, on the connection the open above already paid for, and the answer is
    deliberately not cached for the reason a health flag is not: a database dropped and recreated
    under the same URL would keep reading as migrated.

    Local is always True and never opens anything. `governance-principles.md` scopes the principles
    to the served deployment, and locally there is no store to reach: `_record_query` writes jsonl,
    and a read-only artifacts directory must not stop a laptop from answering.
    """
    if not _hosted():
        return True
    try:
        from store import Store

        store = Store.from_env()
    except Exception:
        # Every way the store can be unopenable produces the same refusal, because there is only one
        # thing a caller can do about any of them. But the CAUSE has to land somewhere, or this
        # reintroduces the defect the spec exists to remove in a new place: a bad DSN scheme, an
        # unreachable host and a missing driver would all read as one opaque refusal and an operator
        # would have nothing to work from. Server log, with the traceback — the same treatment
        # `_record_query` gives a swallowed write, and for the same reason.
        #
        # `_RAW_LOG`, not `_LOG`, and for BOTH of that logger's reasons. The exception text carries
        # the host, the port and the DSN scheme — raw text, the operator's and never the caller's
        # (ACE-039). And this module never calls `basicConfig`, so a record on `_LOG` falls through
        # to `logging.lastResort` and lands on STDERR, which on the CLI/fork path is a wire carrying
        # exactly one JSON object: a diagnostic line there does not merely add noise, it makes the
        # refusal unparseable and the parent loses it entirely. `main` silences `_RAW_LOG` for the
        # child's lifetime, so the child stays clean while in-process and hosted still get the cause
        # on the server's root logger — which is where the operator being told to "restore the audit
        # database" actually reads it.
        _RAW_LOG.warning("audit store is not reachable; refusing to execute unrecorded",
                         exc_info=True)
        return False
    if store is None:
        # Reachable, not defensive: `_hosted()` tests the variable for truthiness while `from_env`
        # strips it, so a whitespace-only `AGAMI_DB_URL` lands exactly here. A configured-but-empty
        # store is a misconfiguration, and on a security gate a misconfiguration reads as
        # unreachable, never as fine.
        _RAW_LOG.warning("the audit store url is set but empty; treating it as unreachable")
        return False
    try:
        missing = store.unapplied_core_migrations()
    except Exception:
        # Most often no `schema_migrations` at all — nothing has ever migrated this database — but a
        # dropped connection, a denied read or a package shipping no migrations land here too, and
        # telling them apart portably would need a second query on a possibly aborted transaction.
        # So the message claims only what is known; the traceback carries the specific cause. The
        # driver's text names our tables, so it is the operator's, on the unreachable case's logger.
        _RAW_LOG.warning("could not verify the audit store migrations; refusing to execute unrecorded",
                         exc_info=True)
        return False
    finally:
        store.close()
    if missing:
        _RAW_LOG.warning("the audit store is missing %d migration(s), from %s; refusing to execute "
                         "unrecorded", len(missing), missing[0])
        return False
    return True


def _engine_mismatch(profile: str, creds: dict) -> "Refusal | None":
    """Refuse when the model's declared engine is not the engine the credentials connect to.

    Silent when either side is absent or unmapped, and that is not laziness on the second one: the
    executor rejects an unusable credential type itself, with a message about the credential, and
    refusing here as well would relabel a plain configuration error as a governance refusal that
    misdescribes it. A missing declaration is already refused upstream by the readability gate.

    `getattr` throughout because this file is vendored into the plugin while runtime.py resolves
    from the separately-versioned installed package: an older runtime skips the check rather than
    raising AttributeError.
    """
    try:
        from semantic_model import runtime as RT
    except Exception:
        return None
    engines_disagree = getattr(RT, "engines_disagree", None)
    dialect_of = getattr(RT, "_dialect_of", None)
    if engines_disagree is None or dialect_of is None:
        return None
    org = _resolve_guard_model(profile)
    if org is None:
        return None
    if not engines_disagree(dialect_of(org)[0], creds.get("type", "")):
        return None
    return refuse(
        RULE_ENGINE_MISMATCH,
        detail="the datasource's declared engine is not the engine its credentials connect to, so "
               "the statement was checked against the wrong SQL grammar",
        remediation="Make the model's storage_connections[].storage_type match the engine the "
                    "credentials point at.",
    )


def _connection_catalog(creds: dict) -> str | None:
    """The catalog (database / project) the credentials connect to, as a table reference's first
    part names it; None where the engine has none or the credentials leave it to a default."""
    db_type = str(creds.get("type", "")).lower()
    if db_type == "snowflake":
        # The connector resolves the name as an identifier: upper-cased unless it is quoted, so
        # `analytics` connects to ANALYTICS and a quoted `"ANALYTICS"` must name that.
        db = str(creds.get("database") or "")
        if len(db) > 1 and db.startswith('"') and db.endswith('"'):
            return db[1:-1] or None
        return db.upper() or None
    if db_type in ("postgres", "supabase", "redshift", "sqlserver", "mssql"):
        return creds.get("database") or None
    if db_type == "bigquery":
        return creds.get("project") or None
    if db_type in ("trino", "presto"):
        return creds.get("catalog") or None
    # Databricks: `_run_databricks` passes no catalog, so the session runs in the workspace's default
    # one whatever the credentials say. Unknown, then, and a catalog prefix is refused.
    if db_type == "duckdb":
        # DuckDB names an attached database after its file, and the in-memory one `memory`.
        path = creds.get("path") or creds.get("database") or ":memory:"
        return "memory" if path == ":memory:" else Path(path).stem
    return None


def _foreign_catalog(sql: str, creds: dict) -> "Refusal | None":
    """Refuse a reference to a declared table under a catalog the connection is not in (#337).

    After the credentials, because they are what say which catalog that is. `getattr` for the same
    reason as `_engine_mismatch`: an older installed runtime skips the check rather than raising.
    """
    # The model the gates just resolved and published, never a second load per query. None where
    # no model is declared, and then there is no declared table for a catalog to misname.
    org = _guard_model.get()
    if org is None:
        return None
    from semantic_model import runtime as RT  # importable: the gates that published `org` ran on it

    check = getattr(RT, "check_catalog_scope", None)
    return None if check is None else check(sql, org, _connection_catalog(creds))


def _disk_model_root(profile: str) -> Path | None:
    """The on-disk model root for `profile`, or None when no model is declared there.

    Stdlib-only and free of any `semantic_model` import, deliberately: the fail-closed branch in
    `_model_safety` that calls this runs on the interpreter where that package is absent, and
    `_resolve_guard_model` below — the other caller — is unreachable there, since its own first
    statement imports `semantic_model.loader`.

    One definition rather than two copies of the same expression, because the two callers must agree
    about whether a model exists. If they drifted apart, the package-less path would refuse where the
    supported path would not have enforced (a false positive that breaks a working install) or stay
    silent where it would have (the hole ACE-071 closes).
    """
    # The same folder credentials and `sm` use — env var, then the saved pointer, then the default.
    # Reading only the env var and the default missed a folder chosen through the pointer, so the
    # model pass found no model there and stayed off while the model itself was in use (#428).
    root = agami_paths.artifacts_dir() / profile
    return root if (root / "datasource.yaml").exists() else None


# Where `execute_guarded` hands the model's schemas to the Postgres-wire engines (#258). A credentials
# key rather than a new executor argument: `Executor.execute` is a published seam, and an injected
# executor that does not know the key simply never reads it. Underscored so it cannot collide with a
# real credential field.
_SEARCH_PATH_KEY = "_agami_search_path"

# Engines that read `_SEARCH_PATH_KEY` — the ones `_builtin_execute` sends through `_run_postgres`.
_SEARCH_PATH_ENGINES = frozenset({"postgres", "redshift", "supabase"})


def _search_path_schemas(org: Any) -> list[str]:
    """The schema for `SET LOCAL search_path` (#258): `[schema]` when EVERY table in the model declares
    that one schema and it is not `public`, else `[]`.

    The client was served bare table names and wrote `FROM orders`, which cannot resolve when the
    table lives in `sales_data`; setting the path lets that statement run as written. The path puts
    `sales_data` ahead of the connection's defaults, so it is only safe when no declared table relies
    on those defaults — otherwise a bare name meant for that table can resolve to a same-named
    `sales_data` relation the model does not declare, silently, under a receipt naming the model's
    table. The model cannot see the warehouse catalog to rule that out, so it is refused structurally:
    - two or more schemas: `finance` first would capture a bare `orders` meant for `sales_data`;
    - any table with no schema: it resolves through the defaults, which the path now outranks;
    - a table in `public`: `public` stays on the path but AFTER the chosen schema, so it is outranked
      the same way — and a model entirely in `public` needs no path at all.
    Each of those keeps today's behaviour (the statement fails and names the relation). A schema name
    with a control character gets no path either — a NUL makes the driver raise on every statement."""
    if org is None:
        return []
    schemas: set[str | None] = set()
    for area in getattr(org, "subject_areas", None) or []:
        for table in getattr(area, "tables_defined", None) or []:
            schemas.add(getattr(table, "schema_name", None) or None)
    if len(schemas) != 1:
        return []
    (schema,) = schemas
    if schema is None or schema == "public" or any(ord(ch) < 32 for ch in schema):
        return []
    return [schema]


def _quote_ident(name: str) -> str:
    """A Postgres identifier, double-quoted with embedded quotes doubled. Schema names come from the
    operator's model, but they are still spliced into SQL, so they are quoted rather than trusted."""
    return '"' + name.replace('"', '""') + '"'


def _search_path_statement(schemas: list[str]) -> str:
    """`SET LOCAL search_path` for the model's schemas, with `public` kept on the end so an
    unqualified reference to a table there still resolves as it did before."""
    path = [_quote_ident(s) for s in schemas]
    if "public" not in schemas:
        path.append("public")
    return "SET LOCAL search_path TO " + ", ".join(path)


# How long to wait before the one retry of a model read the store failed. Long enough for a burst
# that filled the database's connection slots to drain a little, short against a person's wait.
_STORE_RETRY_DELAY_S = 0.25


def _is_store_error(exc: BaseException) -> bool:
    """Whether `exc` is the database failing (connect refused, slots full, connection dropped), as
    opposed to a model that loaded and was bad or a database never migrated. Only the first is worth
    a retry, and only the first is "busy, try again" rather than "no usable model".

    The operational classes only: a missing table is a deployment that was never set up, and calling
    that busy would have it retried forever. SQLite reports both under one class, so its message
    decides — read here, never logged.

    A wrong password or unknown database also arrives as a Postgres `OperationalError` and is
    reported busy. psycopg2 gives a failed connect no error code to tell them apart, and the old
    answer, "no model deployed", was no more right; the class in the WARNING line says which."""
    import sqlite3

    if isinstance(exc, sqlite3.OperationalError):
        return not str(exc).startswith("no such")
    try:
        import psycopg2
    except Exception:
        return False
    return isinstance(exc, (psycopg2.OperationalError, psycopg2.InterfaceError))


def _load_guard_model_from_store(profile: str) -> tuple[Any | None, bool]:
    """(the model the store holds or None, whether the store itself failed), after one retry.

    Raises only for a failure that is not the store's — the caller degrades that to disk as before."""
    from model_store import load_datasource as _load_db
    from store import Store
    from tools import _current_org_id

    for attempt in (1, 2):
        try:
            store = Store.from_env()
            if store is None:
                return None, False
            try:
                # Scoped to the REQUEST's org, exactly as `tools._load_org` does. Letting this
                # default to 'local' looked right while `model_deploy._default_org()` was also
                # `AGAMI_ORG_ID or "local"`, but F14/F15 moved the write side onto the deployment's
                # resolved id — so rows land under that id and a 'local' read finds nothing. On a
                # multi-tenant server it finds nothing for EVERY tenant, and the fail-closed rule
                # below then refuses every query. `_default_org`'s own docstring states the contract
                # this restores: the write and read org "MUST agree".
                return _load_db(store, profile, org_id=_current_org_id()), False
            finally:
                store.close()
        except Exception as exc:
            if not _is_store_error(exc):
                raise
            # The class only: the message of a driver error can carry the DSN. On `_RAW_LOG`, which
            # the CLI child silences, so the single-JSON-object contract on its stderr holds.
            _RAW_LOG.warning(
                "model store read failed (attempt %d of 2): %s", attempt, type(exc).__name__
            )
            if attempt == 1:
                time.sleep(_STORE_RETRY_DELAY_S)
    return None, True


def _resolve_guard_model(profile: str):
    """Resolve the semantic model for the safety pass, mirroring `tools._load_org` (ACE-051): from
    the DB when one is configured (hosted — the `/artifacts` disk mount may be absent), else the
    on-disk YAML (local). Returns a `Datasource` or None if neither is available.

    The DB import is lazy AND env-guarded on purpose: the local executor runs from a stdlib-lean
    mirror that does not ship `store`/`model_store`, so we only reach for them when a DB is set.
    Any DB-load failure degrades to disk rather than crashing the executor.

    When it returns None because the store failed (twice) and disk had nothing either, it sets
    `_guard_store_failed`, so `_model_safety` can tell "the database is down" (`store_unavailable`,
    try again) from "no model is deployed" (`model_unavailable`) — a distinction a bare None erased,
    so a connection burst read as a missing model (launch review I2). A flag rather than a second
    return value because the return value is what tests and callers already substitute."""
    org, store_failed = _resolve_guard_model_checked(profile)
    if org is None and store_failed:
        _guard_store_failed.set(True)
    return org


def _resolve_guard_model_checked(profile: str) -> tuple[Any | None, bool]:
    from semantic_model import loader as L

    # Any load failure below degrades to the next source (DB → disk → None). Nothing freeform is
    # logged: the exception's text could leak DB connection details, and a line on `_LOG` would
    # precede the JSON refusal a CLI child emits, breaking the single-JSON-object contract callers
    # parse. A store failure logs its exception CLASS on `_RAW_LOG`, which the child silences.
    store_failed = False
    if _hosted():
        try:
            org, store_failed = _load_guard_model_from_store(profile)
            if org is not None:
                return org, False
        except Exception as exc:
            # Not the database: a stored model that would not rebuild, a missing module. The class
            # alone, for the same reason as above.
            _RAW_LOG.warning("model store read failed: %s", type(exc).__name__)

    root = _disk_model_root(profile)
    if root is not None:
        # Memoized for the process (ACE-137). Resolving the model is a walk and a parse of every
        # YAML under the root, seven to ten seconds on a real profile, and it ran twice per statement
        # (here and in `_engine_mismatch`) with nothing kept. The key carries a token that changes
        # when any YAML under the root changes, so an edited model is read again on the next call;
        # `None` is never cached, so a model that is absent now is looked for again next time. The
        # hosted path above is not memoized: its version token belongs to the store (ACE-028).
        key = (profile, str(root), _disk_model_token(root))
        with _MODEL_MEMO_LOCK:
            hit = _MODEL_MEMO.get(key)
        if hit is not None:
            return hit, False
        try:
            org = L.load_datasource(root)
        except Exception:
            # unparseable/absent on disk -> None (hosted then fails closed)
            return None, store_failed
        with _MODEL_MEMO_LOCK:
            if len(_MODEL_MEMO) >= _MODEL_MEMO_SIZE:
                _MODEL_MEMO.clear()
            _MODEL_MEMO[key] = org
        return org, False
    return None, store_failed


# The resolved model per (profile, root, token); see `_resolve_guard_model`. Small on purpose: one
# process serves one profile in the common case, and a served process changing profiles a hundred
# times is not this cache's problem.
_MODEL_MEMO: dict[tuple, Any] = {}
_MODEL_MEMO_LOCK = threading.Lock()
_MODEL_MEMO_SIZE = 8


def _disk_model_token(root: Path) -> tuple[int, int]:
    """Changes when any YAML under the model root changes: the file count and the newest mtime."""
    stamps = [path.stat().st_mtime_ns for path in root.rglob("*.yaml")]
    return (len(stamps), max(stamps) if stamps else 0)


# The connections a batch keeps open across its statements, keyed by engine and endpoint; None
# outside batch mode, where every statement connects and closes as it always has (ACE-137).
_BATCH_CONNECTIONS: dict[tuple, Any] | None = None


def _shared_connection(key: tuple, open_connection: "Callable[[], Any]") -> tuple[Any, bool]:
    """In batch mode, the process's one open connection for `key`, opened on first use and kept;
    otherwise a fresh connection the caller closes. The second value says which."""
    if _BATCH_CONNECTIONS is None:
        return open_connection(), False
    conn = _BATCH_CONNECTIONS.get(key)
    if conn is None:
        conn = open_connection()
        _BATCH_CONNECTIONS[key] = conn
    return conn, True


def _release_connection(key: tuple, conn: Any, shared: bool, *, broken: bool) -> None:
    """Close a fresh connection; keep a shared one for the next statement unless this one broke it
    (an error or a cancel leaves the wire in a state the next statement should not inherit)."""
    if shared and not broken:
        return
    if shared and _BATCH_CONNECTIONS is not None:
        _BATCH_CONNECTIONS.pop(key, None)
    try:
        conn.close()
    except Exception:
        pass


def _close_batch_connections() -> None:
    global _BATCH_CONNECTIONS
    for conn in list((_BATCH_CONNECTIONS or {}).values()):
        try:
            conn.close()
        except Exception:
            pass
    _BATCH_CONNECTIONS = None


def _write_refusal(refusal: Refusal) -> None:
    """Write a guard refusal to stderr in the ONE shape every caller parses — the single wire-writer,
    called from ``main`` and from the per-engine CSV adapter, which is the other entry into the
    engines.

    One JSON object, on one line: ``{"refusal": {reason, rule, detail, remediation}}`` — the wire
    shape S2 established, which ``tools._stderr_refusal`` rebuilds through ``Refusal`` on the parent
    side of the process boundary. Nothing else may be written alongside it: several callers (and the
    fail-closed suite) parse the WHOLE stderr stream as a single object, so a second line of
    diagnostics would not merely be noisy, it would make the refusal unreadable. Nothing writes one
    now: four branches once did, and all four are gone — the default-filter and auto-rewrite
    notices with the rewrites they announced, the fan/chasm and sensitive-column diagnostics with
    the refusals they explained. The stream is a single object on every path.
    """
    json.dump({"refusal": asdict(refusal)}, sys.stderr)
    sys.stderr.write("\n")


def _builtin_catalog_query(sql: str) -> bool:
    """Whether `sql` is one of agami's own catalog queries that call a catalog function (#523).

    Matched by fingerprint, so only the literal values may differ from the query `dialects` builds:
    a statement an agent wrote, or one of these with anything added, does not match. False whenever
    the list cannot be loaded, so the recon gate stays shut.

    A statement with any backslash never matches. The fingerprint blanks literals, and an engine
    that reads backslash escapes can end a literal somewhere other than where the fingerprint did,
    so the literal values are only safe to ignore when no backslash can move their ends. None of
    agami's own catalog queries carries one."""
    if "\\" in sql:
        return False
    import sql_guard

    try:
        from semantic_model.dialects import catalog_function_queries

        allowed = {sql_guard.statement_fingerprint(q) for q in catalog_function_queries()}
    except Exception:
        return False
    fingerprint = sql_guard.statement_fingerprint(sql)
    return fingerprint is not None and fingerprint in allowed


def _model_safety(sql: str, profile: str, area: str | None, *,
                  build_profile: bool = False) -> tuple[str, Refusal | None]:
    """Semantic-model safety pass before execution: the scope gates, over a model resolved from the
    DB (hosted) or disk (local).

    Every branch now returns a `Refusal` or nothing. The bare `int` this used to be able to return
    existed for two branches that wrote their own diagnostic to stderr and handed back an exit code
    with no rule attached — the fan/chasm pre-flight and the sensitive-column gate. Both are gone,
    so the interim `RULE_MODEL_SAFETY` that let `execute_guarded` turn that int into an Envelope is
    gone too, and "exactly one Envelope per path" holds without a placeholder rule standing in.

    A table's declared ``default_filters`` are NOT applied here: ACE-042 deleted the injection,
    because it authored SQL and mis-scoped it on any CTE. What replaced it is a REPORT rather than
    an edit — ``runtime.assemble_receipt`` decides, per table reference, which of that reference's
    declared filters the statement applied and which it omitted, and puts the answer on
    ``tables.items[].filters``. So a declared filter still never changes the statement this pass
    hands on, and the caller is no longer left to infer whether it was satisfied.

    Returns ``(sql_to_run, verdict)``. ``verdict`` is ``None`` to continue or a ``Refusal`` from
    whichever gate chose it — there is no third thing, so every refusal names its own rule. Inert
    (returns the SQL unchanged) in two cases: when no model is DECLARED for the profile (a local
    install with nothing built yet has no declared surface, so no gate has anything to enforce), and
    when a hosted deployment has turned this pass off (ACE-101, below). Every other
    "cannot guarantee safety" state refuses — on the HOSTED path when the model cannot be resolved or
    the package/parser is missing (ACE-051), and on the LOCAL path when the guards cannot be imported
    while a model does exist on disk (ACE-071).

    Every branch writes NOTHING: it hands the contract object back and ``execute_guarded`` puts it
    in the Envelope, so the in-process caller sees the same rule the forked one does. The fan/chasm
    pre-flight and the sensitive-column check were the two exceptions, writing their own diagnostic
    and returning a bare int. Both became receipt facts, so neither is here at all now.
    """
    if _model_pass_disabled():
        # The deployment switch (ACE-101). ABOVE the import on purpose: an off deployment pays
        # neither the `semantic_model.runtime` import nor the parse it would drive, so turning the
        # pass off costs nothing rather than costing slightly less.
        #
        # Returning `(sql, None)` and not a Refusal is the whole point: the caller's statement is
        # handed on untouched, exactly as on the no-model-declared branch below. What this must NOT
        # do is let the receipt claim the gates ran: `_receipt_for` answers
        # `RECEIPT_GOVERNANCE_DISABLED` under this same condition, as its FIRST statement, because
        # the two context vars the gates below publish (`_guard_model`, `_guard_shape`) are never set
        # on this path and a receipt built without them reports a cause that is not happening.
        #
        # `_hosted()` guards it so the local and OSS path is untouched: the plugin, a laptop install
        # and ACE-071's vendored-slice refusal all behave exactly as they do with the switch absent.
        return sql, None
    try:
        from semantic_model import runtime as RT
    except Exception as exc:
        # The model package (pydantic) isn't importable, so the guards can't run at all. On the
        # hosted served path that is the same "can't guarantee safety" condition as a missing model
        # — fail closed. Locally it stays a no-op (a bare install legitimately has no model). The
        # two siblings of this branch are below: an unresolvable model, and an absent SQL parser.
        if _hosted():
            # `remediation` is authored here rather than carried across: this branch had no
            # `suggestion` at all, and the contract makes an unactionable refusal a construction
            # error. It names an operator action and no DSN, path or hostname — the same
            # value-free rule the detail already follows, and what the single-clean-JSON test pins.
            return sql, refuse(
                RULE_MODEL_UNAVAILABLE,
                detail="semantic-model package not importable; refusing to run unguarded on the "
                       "hosted server",
                remediation="Install the semantic-model dependencies on the server and retry.",
            )
        # The local twin, in two halves (ACE-071). This path is the VENDORED slice — the one
        # `python3 -m execute_sql` resolves, which ships no `runtime.py` — so table scope, the star
        # ban and column scope cannot run here at all. `_receipt_for` already concedes exactly that,
        # returning `undetermined_receipt(RECEIPT_NO_RUNTIME)`, and principle 4c makes undetermined a
        # refusal. The gap was never missing information: we published the conclusion and then
        # executed anyway.
        #
        # So: refuse when a model is DECLARED for this profile, because the user has a declared
        # surface and believes it is being enforced, and 4b reach is exactly what is unchecked here.
        # `_hosted()` is deliberately not consulted — both interpreters in question are local, and
        # what separates them is which one can import the guards, not where they run.
        try:
            declared = _disk_model_root(profile) is not None
        except OSError:
            # `Path.exists()` re-raises a non-ignorable OSError rather than answering False —
            # EACCES on a TCC-protected folder, EPERM on a locked volume, ESTALE on NFS. Left to
            # propagate it would escape this except arm entirely (an exception raised inside one is
            # not caught by its own try), surface as `failed`/`other` with no remediation, and put
            # the resolved artifacts path on stderr in a traceback.
            #
            # So treat "cannot tell" as declared. That is the fail-closed direction: the fail-open
            # one is answering None, which returns the statement unchecked on a machine where we
            # could not even read whether there was a model to check it against.
            declared = True
        if declared:
            # Absent and broken are two different facts, and `_receipt_for` below already refuses to
            # report them as one — it answers `RECEIPT_NO_RUNTIME` to an ImportError and
            # `RECEIPT_BUILD_FAILED`, logged, to anything else. This arm catches `Exception`, so the
            # refusal has to make the same distinction or it states the wrong one with confidence:
            # a package that IS installed and raised while importing itself would be reported as
            # missing, sending the user to swap interpreters when the interpreter is not the problem
            # and leaving the real traceback unlogged.
            #
            # Both cases still refuse. Which of them it is changes what we can honestly say, not
            # whether the guards ran — they did not, either way.
            if isinstance(exc, ImportError):
                # Value-free, like its hosted siblings: no resolved path, no profile directory, no
                # DSN. The remediation names the supported invocation, which is the whole actionable
                # content — the model is fine, the interpreter is.
                detail = ("the semantic-model package is not importable on this interpreter, so "
                          "table and column scope could not run against the model declared for this "
                          "profile")
                remediation = ("Run this through the interpreter that has the semantic-model "
                               "package installed (the project virtualenv), then retry.")
            else:
                _LOG.error("the semantic-model runtime failed to import", exc_info=True)
                detail = ("the semantic-model package failed to load, so table and column scope "
                          "could not run against the model declared for this profile")
                # Not "check the server log": `_hosted()` returned above, so this arm is local by
                # construction and there is no server. The CLI child silences `_LOG` because its
                # stderr is the refusal wire, so the traceback reaches a log only for an in-process
                # caller that configured one. What is always true, and is the actionable half, is
                # that the installation on this interpreter is broken rather than absent.
                remediation = ("Reinstall the semantic-model package and its dependencies on this "
                               "interpreter, then retry.")
            return sql, refuse(RULE_MODEL_UNAVAILABLE, detail=detail, remediation=remediation)
        # And stay inert with no model on disk. A bare install between `pip install` and its first
        # `agami-connect` has no declared surface, so there is nothing 4b could be exceeded against
        # and nothing 4c could be undetermined about. Refusing here would break every user in that
        # window to close a hole that is not open.
        return sql, None  # local: no model declared -> no-op

    _guard_store_failed.set(False)
    org = _resolve_guard_model(profile)
    store_failed = _guard_store_failed.get()
    # Published for the receipt builder before any gate can refuse, so a refusal's receipt is built
    # against the same model the gate that fired read. See `_guard_model`.
    _guard_model.set(org)
    if org is None:
        if _hosted() and store_failed:
            # The database failed twice, which says nothing about whether a model is deployed, so
            # `model_unavailable`'s "build or deploy a model" would send the reader the wrong way.
            return sql, refuse(
                RULE_STORE_UNAVAILABLE,
                detail="The service is busy — try again in a moment.",
                remediation="Retry the same call in a moment; if it keeps failing, tell the user "
                            "the service is busy.",
            )
        if _hosted():
            # Fail closed: a served query with no resolvable model must be refused, never run with
            # the fan/chasm/scope/PII guards silently off. `remediation` is authored here for the
            # same reason as the branch above, and is likewise free of any resolved path or DSN —
            # "checked DB and disk" names the two SOURCES, never where either one lives.
            return sql, refuse(
                RULE_MODEL_UNAVAILABLE,
                detail="no semantic model could be resolved (checked DB and disk); refusing to run "
                       "unguarded on the hosted server",
                remediation="Build or deploy a semantic model for this datasource, then retry.",
            )
        # The non-hosted twin again: locally a not-yet-built model is expected, so no refusal.
        return sql, None  # local: no model yet -> no-op (unchanged)

    # No parser, no guard — the third member of the family above, and the last of them to be closed.
    # Every gate below opens with `if not _HAVE_SQLGLOT: return None`, so a hosted server whose
    # sqlglot import failed resolves a model, reports itself guarded, and then runs the statement
    # with table scope, column scope, the star ban and the readability gate all silently inert. It is
    # the same "cannot guarantee safety" condition as the two branches above and takes the same rule:
    # a deployment-state fact that says nothing about the statement, so no re-emission fixes it.
    #
    # The local twin stays a no-op for the third time, and for the same reason — a bare install
    # legitimately has no sqlglot, and refusing there would break every local user to close a hole
    # that only exists on a served path.
    if _hosted() and not getattr(RT, "_HAVE_SQLGLOT", True):
        return sql, refuse(
            RULE_MODEL_UNAVAILABLE,
            detail="the SQL parser is not installed, so no guard could read the statement; "
                   "refusing to run unguarded on the hosted server",
            remediation="Install the semantic-model dependencies on the server and retry.",
        )

    # Build the shared guard context ONCE — parse the SQL + build each model index a single
    # time — and thread it through the battery below, instead of every guard re-parsing and
    # rebuilding its index (audit P2 / ACE-045). Behaviour-preserving: a guard given `ctx`
    # returns the same verdict as one that builds its own.
    ctx = RT.build_guard_context(sql, org)
    # Published for the result-bound refusal, off the tree that was just parsed rather than a second
    # one. Set here and not at the chokepoint because the chokepoint cannot import sqlglot — see
    # `_guard_shape`. Stays None when `ctx` is None (no sqlglot) or the statement did not parse.
    _guard_shape.set(RT.statement_shape(ctx))
    # `getattr`, like `_engine_mismatch`'s reads: the installed runtime can be older than this file.
    # Advisory text for a later timeout, so a failure here costs the hint, never the query.
    scan_risks = getattr(RT, "scan_risks", None)
    try:
        _guard_scan.set(tuple(scan_risks(ctx)) if scan_risks is not None else ())
    except Exception:
        _guard_scan.set(())

    # Readability gate — refuse a statement the guard cannot read in this datasource's own grammar,
    # BEFORE any gate below is asked to judge it. Each gate below degrades to allow when it has no
    # tree, so an unreadable statement reaches all three looking clean: on a backtick-quoting engine
    # the old generic parse returned no tables and no columns, and table scope, the star ban and
    # column scope each found nothing to object to while the statement read whatever it liked.
    # `getattr` because this file is vendored into the plugin while runtime.py resolves from the
    # separately-versioned installed package, so a newer plugin meeting an older runtime skips the
    # gate instead of raising AttributeError.
    check_readable = getattr(RT, "check_readable", None)
    if check_readable is not None:
        unreadable = check_readable(sql, org, ctx=ctx)
        if unreadable is not None:
            return sql, unreadable

    # Scopability gate — the readable statement that still cannot be checked. It runs between the
    # readability gate and the scope gates because that is exactly the gap it fills: the gate above
    # asks whether we could read the statement, the gates below ask what the statement reaches, and
    # a table function is readable while reaching something neither one can name. Table scope skips
    # an empty-name table so that a CTE reference passes, and a table function arrives as precisely
    # that node, so it went through both. Same `getattr` reason as the gate above.
    check_scopable = getattr(RT, "check_scopable", None)
    # `build_profile` (#523) is passed only when set, so every other call is the one it always was.
    profiling = {"build_profile": True} if build_profile else {}
    if check_scopable is not None:
        unscopable = check_scopable(sql, org, ctx=ctx, **profiling)
        if unscopable is not None:
            return sql, unscopable

    # Table-scope guard — a query may only reference tables the semantic model
    # declares; any other table in the connected database is refused. Runs FIRST
    # so the fan/chasm and sensitive checks below only evaluate in-scope tables.
    # Each gate returns the contract object itself and this layer only hands it back — there is no
    # second place where a refusal's reason, rule or wording could be chosen, and no serialization
    # between the gate and the Envelope for the two paths to disagree about.
    ts = RT.check_table_scope(sql, org, ctx=ctx, **profiling)
    if ts is not None:
        return sql, ts

    # SELECT * ban — force every projected column to be named, so the column-scope
    # guard below can check what is actually returned (and nothing hides behind *).
    star = RT.check_no_select_star(sql, ctx=ctx)
    if star is not None:
        return sql, star

    # Column-scope guard — a column that binds to a declared table must be one that
    # table declares (a hallucinated column, or a physical column the model excluded).
    cs = RT.check_column_scope(sql, org, ctx=ctx)
    if cs is not None:
        return sql, cs

    # The fan/chasm pre-flight and the sensitive-projection check used to sit here and REFUSE. Both
    # are gone from this function, and neither analysis is: they run in `RT.assemble_receipt`, where
    # what they find rides on the answer as a fact.
    #
    # Correctness cannot be a refusal. Whether a join multiplies the rows an aggregate is computed
    # from is derivable from the statement and the model, but whether that multiplication is a BUG
    # depends on the question, and the question never reaches this frame — the same statement is
    # wrong for order revenue and right for line-item exposure. Refusing it here made a judgement on
    # the caller's behalf, in the one place least equipped to make it.
    #
    # The sensitive-projection refusal went for a different reason: it was an access policy, and we
    # hold none of our own. A column that must not be readable is not declared, and the two scope
    # gates above already refuse any statement reaching it — that is 4b, and it needs no help.
    #
    # What is left here is 4a and 4b, which is the whole of what principle 4 permits.

    # No branch rebinds `sql` anywhere in this function, and the guards above all run against what
    # the caller actually sent. tests/test_ace093_byte_identity.py asserts that at the driver.
    return sql, None


# ---------------------------------------------------------------------------
# Executor seam (AH-012): one guarded envelope, a swappable connect-and-run step
# ---------------------------------------------------------------------------
#
# `execute_guarded` is the single execution chokepoint: guard -> resolve datasource ->
# executor.execute(vetted_sql) -> return ONE Envelope. The built-in executor (`BUILTIN_EXECUTOR`) is
# the default connect-per-query path, unchanged; a consumer injects its own `ports.Executor`
# (pooled / RBAC / tunnelled) *behind* the same guard — no fork of the guard, per REQ-002/REQ-014.
# The subprocess `main` and the in-process MCP handler both go through `execute_guarded`, so the
# guard is applied identically and can't be bypassed. `_run_<db>` is the shared connect-and-run that
# returns native rows to either caller.
#
# There is deliberately no second route into `_run_<db>`. A family of per-engine `_execute_<db>` CSV
# wrappers used to sit here, reached through `_emit_or_err`, and by the time it was deleted (ACE-087)
# nothing in production called them: `main` reaches the engines through `execute_guarded` and the
# built-in executor. They mattered because they still TRIMMED and flagged, with no refusal and no
# receipt, so anything wired back onto them would have gone round the chokepoint while looking like
# it went through it. Keeping the single chokepoint true structurally, rather than by nobody
# happening to call the alternative, is worth more than the wrappers were.


def _builtin_execute(vetted_sql: str, creds: dict[str, str], *, profile: str) -> ExecResult:
    """The built-in connect-and-run: dispatch on the datasource type and return native rows. Same
    per-engine behaviour as before (redshift/supabase ride the Postgres wire); only the row-emit
    moved to the caller. Raises ``ExecutorError`` on an unknown/missing type or a driver/connect/run
    failure. This is what ``BUILTIN_EXECUTOR.execute`` calls."""
    db_type = creds.get("type", "").lower()
    if not db_type:
        raise ExecutorError(f"Credentials profile [{profile}] is missing the 'type' field.", code=2)
    if db_type == "postgres":
        return _run_postgres(creds, vetted_sql)
    if db_type == "redshift":
        # Redshift speaks the Postgres wire protocol; psycopg2 connects fine. `_run_postgres` reads
        # host/port/etc. directly, so the type field doesn't matter — only sslmode defaulting does.
        if "sslmode" not in creds:
            creds = {**creds, "sslmode": "require"}
        return _run_postgres(creds, vetted_sql)
    if db_type == "mysql":
        return _run_mysql(creds, vetted_sql)
    if db_type == "sqlite":
        return _run_sqlite(creds, vetted_sql)
    if db_type == "snowflake":
        return _run_snowflake(creds, vetted_sql)
    if db_type == "bigquery":
        return _run_bigquery(creds, vetted_sql)
    if db_type in ("sqlserver", "mssql"):
        return _run_sqlserver(creds, vetted_sql)
    if db_type == "oracle":
        return _run_oracle(creds, vetted_sql)
    if db_type == "databricks":
        return _run_databricks(creds, vetted_sql)
    if db_type in ("trino", "presto"):
        return _run_trino(creds, vetted_sql)
    if db_type == "duckdb":
        return _run_duckdb(creds, vetted_sql)
    if db_type == "supabase":
        # Supabase is hosted Postgres.
        return _run_postgres(creds, vetted_sql)
    raise ExecutorError(
        f"Unsupported db type {db_type!r}. Supported: postgres, supabase, redshift, "
        f"mysql, sqlite, snowflake, bigquery, sqlserver, oracle, databricks, trino, duckdb.",
        code=2,
    )


class _BuiltinExecutor:
    """The default ``ports.Executor``: wraps the connect-per-query dispatch as an object so it
    satisfies the port by shape (method-style, like the other three ports). Stateless — one shared
    ``BUILTIN_EXECUTOR`` instance."""

    def execute(self, vetted_sql: str, creds: dict[str, str], *, profile: str) -> ExecResult:
        return _builtin_execute(vetted_sql, creds, profile=profile)


BUILTIN_EXECUTOR = _BuiltinExecutor()


def _receipt_for(sql: str, profile: str, *, bounded: bool) -> Receipt:
    """The ``Receipt`` this call's Envelope carries.

    ``bounded`` picks the assembler, and the difference is a security boundary rather than a detail
    level. **Every NON-OK body gets the bounded one**, which echoes only what the caller's own
    statement already disclosed. The rule used to be "every REFUSAL", on the reasoning that a
    ``failed`` body discloses nothing an ``ok`` body would not, because reaching ``failed`` means the
    statement's names passed the scope gates. That reasoning is wrong: a table or column the model
    declares and the physical warehouse does not have can only ever produce ``failed`` — ``ok`` is
    structurally unreachable for it — so ``failed`` is a disclosure channel of its own rather than a
    subset of one. The full receipt therefore rides ``ok`` alone, which is the one status a caller
    cannot provoke without the model and the warehouse already agreeing about every name in it.

    The caller of a non-ok outcome also passes the statement it RECEIVED rather than the one that
    ran: see ``execute_guarded``, which captures it before ``_model_safety`` can rebind the local.
    The ok receipt is the one built from the rebound value, because SC-6 asks it to describe what
    actually executed.

    Degrades rather than crashes, three ways, because every one of them is a real deployment. The
    vendored plugin mirror ships ``units.py`` (as ``_semantic_model_units.py``) and no runtime at
    all, so the guarded import is the same one ``_model_safety`` makes for the same reason; a local
    install legitimately has no model yet; and an assembler that raises must cost the caller its
    receipt, never its answer.
    """
    if _model_pass_disabled():
        # ACE-101, and it is the FIRST statement for a reason that is easy to get wrong and silent
        # when wrong. `_model_safety` returns before it can `_guard_model.set(org)`, so the var below
        # is still the `None` `execute_guarded` cleared on entry, and the `org is None` branch answers
        # `RECEIPT_NO_MODEL`, "no semantic model could be resolved", on a deployment whose model
        # resolves perfectly. Placing this after the import instead trades that for `RECEIPT_NO_RUNTIME`
        # on a vendored deployment. Both are false causes stated with confidence, which is worse than
        # saying nothing; only first-statement reports the cause that is actually happening.
        #
        # This is the same defect `_refusal_receipt` below already documents for the `PRE_MODEL_RULES`
        # gates, which is why `RECEIPT_BEFORE_MODEL` exists. Fifth reason, same lesson.
        return undetermined_receipt(RECEIPT_GOVERNANCE_DISABLED)
    org = _guard_model.get()
    if org is None:
        # Before the runtime import, not after it. The model build sends hundreds of statements, each
        # in its own `--no-safety` process that never resolves a model, and importing the runtime
        # only to report "no model" was ~300 ms of each one's ~365 ms. The cause reported is still
        # the one the import would have found, because the vendored mirror's "no runtime" is pinned.
        return undetermined_receipt(_no_model_cause())
    try:
        from semantic_model import runtime as RT
    except ImportError:
        # The vendored plugin mirror ships `guardrail` and this module but no
        # `semantic_model.runtime` at all, so the import genuinely fails there. That is a fact about
        # the deployment, not a fault, and it is what `RECEIPT_NO_RUNTIME` says.
        return undetermined_receipt(RECEIPT_NO_RUNTIME)
    except Exception:
        # The module IS installed and raised while importing itself, which is a defect. Reporting it
        # as "not available in this deployment" would send an operator looking for a missing install
        # and leave the real error unlogged. Two different facts, and this spec exists to stop them
        # being reported as one.
        _LOG.error("the semantic-model runtime failed to import", exc_info=True)
        return undetermined_receipt(RECEIPT_BUILD_FAILED)
    try:
        assemble = RT.assemble_refusal_receipt if bounded else RT.assemble_receipt
        return receipt_from_assembled(
            assemble(org, sql, model_version=_receipt_model_version(profile))
        )
    except Exception:
        # Unanticipated, so unreadable — the same posture as the chokepoint's own catch-all: the
        # stack goes to the server log and the caller gets a receipt that says it has nothing.
        _LOG.error("could not assemble the receipt", exc_info=True)
        return undetermined_receipt(RECEIPT_BUILD_FAILED)


def _no_model_cause() -> str:
    """Why a call with no resolved model has no receipt, found by LOOKING the runtime up.

    ``find_spec`` locates the module without executing it, so it costs nothing next to the import,
    and it keeps the import's three answers apart: absent is ``RECEIPT_NO_RUNTIME``, anything that
    raises other than an ImportError is a logged defect, and present is plain "no model". The package
    is looked up on its own first because the import resolves it first: a blocked package hides a
    runtime that is already in ``sys.modules``, and ``find_spec`` of the submodule alone would not.
    """
    find = importlib.util.find_spec
    try:
        found = find("semantic_model") is not None and find("semantic_model.runtime") is not None
    except ImportError:
        found = False
    except Exception:
        _LOG.error("the semantic-model runtime failed to import", exc_info=True)
        return RECEIPT_BUILD_FAILED
    return RECEIPT_NO_MODEL if found else RECEIPT_NO_RUNTIME


def _refusal_receipt(refusal: Refusal, received_sql: str, profile: str) -> Receipt:
    """The receipt a REFUSED Envelope carries, chosen by which rule fired.

    A ``PRE_MODEL_RULES`` refusal is not a receipt that could not be built — it is a receipt there
    was never anything to build. Those gates run above the semantic-model pass, so ``_guard_model``
    is still the ``None`` ``execute_guarded`` cleared on entry, and asking the builder anyway
    produced ``RECEIPT_NO_MODEL``: "no model could be resolved", about a deployment whose model
    resolves perfectly a line later. Naming the rule instead is both truthful and free, and it is the
    same branch ``tools`` takes on the far side of a fork, so one refusal reads one way on both paths.

    Everything else is a refusal a gate reached WITH the model in hand, so it gets the echo-bounded
    receipt built from the statement the caller sent.
    """
    if refusal.rule in PRE_MODEL_RULES:
        return undetermined_receipt(RECEIPT_BEFORE_MODEL)
    return _receipt_for(received_sql, profile, bounded=True)


def _receipt_model_version(profile: str) -> str | None:
    """The model-version pin the receipt records, read from ``tools`` rather than resolved here.

    The two execution paths build the receipt in two different processes — the in-process path in
    this module, the fork path in the parent, because the child's Envelope is destroyed at the
    process boundary — and they must pin the SAME version or the same statement against the same
    model comes back with two different receipts. One resolver is the only way to guarantee that.

    ``tools`` imports nothing heavier than the stdlib at module level and this module already
    reaches for it the same way in ``_resolve_guard_model``. It is absent from the vendored plugin
    mirror, which is why this degrades to an unpinned receipt rather than failing: the mirror has no
    runtime to assemble one with either.
    """
    try:
        from tools import _model_version

        return _model_version(profile)
    except Exception:
        return None


def _envelope(
    status: Status,
    *,
    receipt: Receipt,
    data: ExecResult | None = None,
    refusal: Refusal | None = None,
    failure: Failure | None = None,
) -> Envelope:
    """The ONE place ``execute_guarded`` constructs an ``Envelope``, and the one place this module
    mints an ``audit_id``.

    ``receipt`` is MANDATORY, which is what actually delivers the property this docstring used to
    claim: an outcome that has no receipt to hand must return one that SAYS so, rather than the
    empty-and-silent default a consumer would read as "checked, found nothing". While the parameter
    carried a fallback, that promise rested on every call site remembering to pass one — and the
    fallback itself named the wrong cause (``RECEIPT_NO_MODEL``) for the outcomes that could have
    reached it. Every call site already passes one, so requiring it costs nothing and makes the
    omission unrepresentable.

    Funnelling all five outcomes through here is what makes "every path returns exactly one
    Envelope" a property of the code rather than a claim in a docstring: a new outcome cannot reach
    a caller without passing the contract's own present-iff check in ``Envelope.__post_init__``.

    ``uuid4().hex`` keeps the vendored plugin slice stdlib-only. When the caller is the in-process
    tool edge, this id is the one it reports. When the caller is ``main`` in a forked child, the id
    goes nowhere: this module writes no audit row, and it keeps the id OFF the wire — the
    refusal/failure JSON stays exactly the shape the parent's parser expects, with no ``audit_id``
    key — so the parent mints the one that gets recorded rather than there being two ids for one
    query. A directly-invoked ``python -m execute_sql`` therefore carries an id nothing records,
    which is correct: nothing audits that path today.
    """
    return Envelope(
        status=status,
        data=data,
        refusal=refusal,
        failure=failure,
        receipt=receipt,
        audit_id=uuid.uuid4().hex,
    )


def _execute_bounded(
    executor: Executor, sql: str, creds: dict[str, str], *, profile: str
) -> ExecResult:
    """Run ``executor.execute`` under the OUTER bound and return what it returned.

    This is the layer that makes "no executor escapes the limit" true. The inner deadline lives
    inside the BUILT-IN executor's engine functions, so before this an INJECTED executor — the
    hosted connection-reuse path — ran with no per-statement bound at all, and even on the built-in
    path BigQuery has no watchdog (it has no connection object to cancel), so a client-side stall
    there was unbounded too. Both are bounded here, and deliberately by the same layer: applying
    this only to non-built-in executors would leave the BigQuery hole open while looking closed.

    **The mechanism is a worker thread, because this layer holds nothing it can cancel.** An
    arbitrary ``Executor`` exposes one method and no connection, so the only thing this code owns is
    its own WAIT — it starts the call on a daemon thread and waits, for the budget, for it to return.

    **The cost is an abandoned worker, and it is real.** On expiry the thread is still inside the
    driver call, and it stays there: nothing here cancels it, and it may hold a database connection
    (and, on the server side, a running statement) until that call returns on its own. It is a
    daemon so it cannot hold the interpreter open at exit. This is a bound on how long a CALLER
    waits, not a promise that the work stopped — which is exactly why the inner watchdog, the layer
    that really can cancel, is set to fire first.

    **And the cost is CAPPED, because bounding the wait removed the ceiling that used to bound it.**
    Before this layer existed the same slow call blocked the caller's own worker thread, so the
    host's thread limiter capped how much abandoned work could be in flight and applied backpressure
    to everything behind it. Returning at the bound frees that slot, so on the injected path — where
    there is no inner watchdog and EVERY slow statement abandons one — the abandonments would
    otherwise accumulate without limit until the pool, and with it the datasource, belonged entirely
    to work nobody is waiting for. So the count is capped by ``_MAX_ABANDONED_WORKERS`` and checked
    BEFORE a worker is started: at the cap this refuses immediately rather than starting abandonment
    N+1, and says the executor is saturated rather than blaming a statement that never ran. The slot
    is released when the abandoned worker finally returns, which is the moment the leak actually
    ends.

    Exceptions cross the thread boundary with their ORIGINAL type, re-raised here. That is what
    keeps the handlers in ``execute_guarded`` correct: ``_ResourceLimit`` still reaches the refusal
    branch and ``ExecutorError`` still reaches the classified one, rather than every executor
    failure arriving as a worker that finished having produced nothing. ``BaseException`` is caught
    rather than ``Exception`` for the same reason: a driver's deep ``sys.exit`` raises ``SystemExit``,
    which ``tools._run_in_process`` nets one layer up, and swallowing it in a worker thread would
    turn that fail-closed answer into a silent hang until the bound expired.

    The call runs inside a copy of the CALLER's context, and what that is FOR changed when the
    per-call row cap went (ACE-087). It used to carry ``_max_rows_override`` to ``_resolve_row_cap``
    inside the worker; that override is gone. It now carries the call's pinned organisation limits
    (``_statement_limits``, #329), and that is load-bearing: the built-in executor's engine functions
    run in this worker and call ``_resolve_timeout_s`` (watchdog, native bound) and
    ``_resolve_row_cap`` (the fetch window) there, so without the copy they would silently enforce the
    deployment's limits instead of the organisation's. It also carries the *caller's* request scope — ``tools._current_org_ctx``, the resolve-once
    request cache, the actor and session on the served path — into the one place a consumer's own
    code runs. That is the point of the ``Executor`` seam: a pooled / per-user-RBAC executor picks
    its connection from exactly that context, and a new thread starts with an empty one, so dropping
    the copy would hand every injected executor a blank request to serve.
    """
    global _abandoned_workers

    timeout_s = _resolve_timeout_s()
    outcome: dict[str, Any] = {}
    ctx = copy_context()

    with _abandoned_lock:
        if _abandoned_workers >= _MAX_ABANDONED_WORKERS:
            # Fail closed, and before the work starts: the cheapest moment to say no, and the only
            # one at which saying no still prevents anything.
            raise _ExecutorSaturated(_EXECUTOR_SATURATED)

    # Set by the worker the moment the executor has returned or raised, BEFORE it contends for
    # `_abandoned_lock`. The caller decides abandonment from this, never from a flag written under
    # the lock: a worker that finished the work but is still waiting for the lock would otherwise
    # read as unfinished whenever the caller reached the lock first, and a call that had in fact
    # returned would be refused. `worker.is_alive()` has the same hole, since a worker parked at
    # the lock is still alive.
    returned = threading.Event()

    def call() -> None:
        global _abandoned_workers
        try:
            outcome["result"] = ctx.run(executor.execute, sql, creds, profile=profile)
        except BaseException as exc:
            outcome["error"] = exc
        finally:
            returned.set()
            # The slot is released under the same lock the caller takes to claim it, and the
            # caller reads `returned` under that lock too, so there are exactly two orderings: the
            # caller sees `returned` set and claims no slot (and `abandoned` stays unset here), or
            # it sees it unset, claims the slot and marks `abandoned`, which this worker then
            # reads and releases. Never both, never neither.
            with _abandoned_lock:
                if outcome.get("abandoned"):
                    _abandoned_workers -= 1

    worker = threading.Thread(target=call, name="agami-bounded-execute", daemon=True)
    worker.start()
    returned.wait(timeout_s + _OUTER_BOUND_SKEW_S)
    with _abandoned_lock:
        # Re-read under the lock rather than trusting `wait`'s return value: a worker that returns
        # between the wait expiring and this line has its result used rather than discarded. A
        # worker that returns after this line was genuinely still running at the bound.
        abandoned = not returned.is_set()
        if abandoned:
            _abandoned_workers += 1
            outcome["abandoned"] = True
    if abandoned:
        raise _OuterBoundExpired(_OUTLIVED_OUTER_BOUND)
    if "error" in outcome:
        raise outcome["error"]
    return outcome["result"]


def execute_guarded(
    sql: str,
    profile: str,
    area: str | None,
    *,
    executor: Executor,
    org_id: str | None = None,
    no_safety: bool = False,
    build_profile: bool = False,
) -> Envelope:
    """The un-bypassable guarded envelope — the single execution chokepoint (REQ-002/REQ-014).

    In fixed order: read-only / dangerous-SQL guard (the hard security gate — NOT bypassable via
    ``no_safety``, which skips only the semantic-model pass, never write/RCE/DoS protection) ->
    semantic-model safety pass (the scope gates; the fan/chasm and PII checks became receipt facts,
    and declared ``default_filters`` are not applied here either — which of them the statement
    satisfied became a receipt fact too, per table reference) ->
    resolve the datasource -> ``executor.execute(vetted_sql, …)``. The executor only ever receives
    SQL both guards have passed.

    **Every path returns exactly one ``Envelope``, and this function is TOTAL** — nothing is raised
    out of here for a caller to interpret, so the subprocess ``main`` and the in-process MCP handler
    cannot disagree about what happened. The six outcomes:

      * the read-only gate refuses            -> ``refused`` carrying that gate's ``Refusal``
      * ``_model_safety`` returns a Refusal   -> ``refused`` carrying it verbatim
      * either time bound fired               -> ``refused`` carrying ``resource_limit``
      * ``executor.execute`` raises           -> ``failed`` carrying a classified ``Failure``
      * anything else raises                  -> ``failed``/``other``, generic message, raw to the log
      * the statement ran                     -> ``ok`` carrying the ``ExecResult``

    The whole body is inside the try, and the catch-all is what makes "exactly one Envelope" a
    property rather than a claim. It was neither before: ``_model_safety`` sat outside the try
    entirely, ``_load_credentials`` was inside it but only ``ExecutorError`` was caught (a malformed
    or duplicate-section credentials file raises ``configparser.Error``), an injected executor
    raising anything else escaped, and an executor returning ``None`` made ``_envelope("ok", …)``
    raise out of ``Envelope.__post_init__``. Each of those propagated past the chokepoint to
    ``tools._run_in_process``, which catches only ``SystemExit`` — so the caller got an exception
    instead of an Envelope AND no audit row was written, because the row is written by the
    serializer the exception skipped. That matters most for the hosted path: ``ports.Executor``
    exists so a consumer can inject a pooled / per-user-RBAC / SSH-tunnel executor, and a pooled
    executor raising its own ``PoolError`` must not be able to leave the chokepoint silently.

    ``SystemExit`` and ``KeyboardInterrupt`` are not ``Exception`` and deliberately still escape: a
    process being torn down is not a query outcome to report.

    ``_load_credentials`` sits INSIDE the try deliberately, so a bad profile / missing DSN becomes a
    ``failed``/``dsn`` Envelope carrying its detailed message rather than escaping as an exception
    the two callers would each have to translate. The row cap is the organisation's
    limit when the caller pinned one (``tools.pinned_statement_limits``) and the deployment's
    ``AGAMI_SQL_MAX_ROWS`` otherwise; no caller can change it for one statement."""
    # Clear before anything can set it, so a detail from a PREVIOUS call in this context can never
    # be attributed to this one. The recorder reads it unconditionally; a stale value would put the
    # wrong error text on a row that succeeded.
    _last_error_detail.set(None)
    _last_error_cli_detail.set(None)
    # Same reason, and the same load-bearing half: an identity reported by an earlier call in this
    # context must never be attributed to this one. This is the clear that makes the recorder's
    # unconditional read safe — without it a statement that reported nothing would inherit whoever
    # ran the statement before it, which is worse than the null it should have written.
    _last_executing_identity.set(None)
    # And the same for the statement's id in the warehouse's own terms: a pointer left behind by an
    # earlier call would send a reader to the wrong statement, with nothing on the row to say so.
    _last_warehouse_query_id.set(None)
    # Same reason again: a verdict left behind by an earlier call in this context must never label
    # this one. The recorder falls back to parsing the body when this is None, so a stale value is
    # strictly worse than no value — it would be believed.
    _last_outcome.set(None)
    # Same reason, same load-bearing half: a model resolved for an earlier call in this context must
    # never be the one this call's receipt describes.
    _guard_model.set(None)
    # And the same again for the shape. A stale value here is worse than none: it would word this
    # call's refusal for a statement somebody else sent, and the two wordings give opposite advice.
    _guard_shape.set(None)
    _guard_scan.set(())
    # And the ACE-101 posture, resolved once here rather than cleared. Same reason as the four above,
    # one step stronger: those must not carry a STALE value into this call, and this one must not
    # CHANGE during it. The gate below and the receipt built after it have to be two statements about
    # one decision, so the decision is made once, at the top, before anything can act on it.
    _pin_model_pass_posture()
    # The statement the CALLER sent. Every NON-OK receipt is built from this one, and the rule is
    # about the REBINDING rather than about any particular mechanism: whatever a safety pass rewrites
    # a statement INTO is the guard's own text, so a rebound string can name a table the caller never
    # wrote, and a refusal built from it then describes a statement nobody sent, in model-authored
    # text — precisely the schema listing `tests/test_ace035_no_enumeration.py` exists to prevent.
    # The reproduction came through `apply_default_filters`, which pulled the name straight out of
    # the model's YAML.
    #
    # No pass rewrites anything today: that injector went, then the fan-join auto-rewrite, and
    # `_model_safety` now returns the statement it was given on every path. So this equals the
    # executed statement rather than merely guarding against it, and the capture is kept as the thing
    # that keeps it that way — a future rewrite would have to reintroduce the divergence past a name
    # that says what it is for.
    received_sql = sql
    # The build-time profile (#523) is a local command-line mode. A served caller never reaches it
    # from `main`, and one passing it in-process gets the full gates instead.
    build_profile = build_profile and not _hosted()
    # The engine as the credentials name it, for answering a database error with the dialect rule
    # that explains it (#566). Unknown until the credentials load, which is after the gates.
    engine: str | None = None
    creds: dict[str, Any] = {}
    try:
        # FIRST, above the read-only gate, because principle 7 records "every call ... whether it
        # executed or was refused" — so gating only execution would leave the refusals unrecorded
        # too, and the outcomes most worth reviewing are exactly the ones a reviewer could not find.
        # A `DROP TABLE` therefore comes back `audit_unavailable` rather than `read_only` while the
        # store is down. Nothing is weakened by that ordering: both are refusals, nothing runs, and
        # the security gates below are unreachable only in the state where NOTHING is reachable.
        #
        # Outside the `no_safety` branch on purpose. That flag skips the semantic-model pass and
        # nothing else; an audit guarantee is not a model check, and a caller able to opt out of
        # being recorded is the hole this spec closes.
        if not _audit_store_reachable():
            refusal = refuse(
                RULE_AUDIT_UNAVAILABLE,
                detail="the audit store is not reachable, so this call cannot be recorded",
                remediation="Restore the audit database, then run the statement again.",
            )
            return _envelope("refused", refusal=refusal,
                             receipt=_refusal_receipt(refusal, received_sql, profile))
        import sql_guard

        refusal = sql_guard.check_read_only(sql)
        if refusal is not None:
            return _envelope("refused", refusal=refusal,
                             receipt=_refusal_receipt(refusal, received_sql, profile))
        # Metadata / recon functions, ABOVE the `no_safety` branch on purpose. `no_safety` skips the
        # semantic-model pass and nothing else; server fingerprinting and object-existence probing
        # are a hard gate for the same reason write and RCE protection are. Running second is what
        # makes the label deterministic when a name is on both lists (principle 9).
        refusal = sql_guard.check_no_recon(sql)
        if refusal is not None and not (build_profile and _builtin_catalog_query(sql)):
            return _envelope("refused", refusal=refusal,
                             receipt=_refusal_receipt(refusal, received_sql, profile))
        if not no_safety:
            # `_model_safety` returns the statement it will actually run. It returns the one it was
            # given, on every path, since the fan-join auto-rewrite was the last branch that changed
            # it — so this rebinding is now a no-op and the `ok` receipt built below describes the
            # caller's own statement. The assignment stays because the CONTRACT is "run what this
            # returns": reading the return value is what makes a reintroduced rewrite a receipt bug
            # rather than an executed-statement bug.
            sql, verdict = (_model_safety(sql, profile, area, build_profile=True) if build_profile
                            else _model_safety(sql, profile, area))
            if isinstance(verdict, Refusal):
                return _envelope("refused", refusal=verdict,
                                 receipt=_refusal_receipt(verdict, received_sql, profile))
        creds = _load_credentials(profile, org_id or "local")
        engine = str(creds.get("type") or "") or None
        if not no_safety and not _model_pass_disabled():
            # The guard picked its grammar from the model's declared engine; the executor picks its
            # driver from these credentials. Two independent pieces of operator configuration with
            # nothing reconciling them, so a mis-declared model has the guard vet a statement in a
            # grammar the database does not speak — this defect again, by a different door.
            # Credentials resolve after the gates by design, so this is the first point at which
            # both are known.
            #
            # It carries the ACE-101 switch too, and needs its own copy of the condition rather than
            # riding `_model_safety`'s: this is a SECOND `if not no_safety:` block, so scoping the
            # switch to that function alone would leave this gate enforcing on a deployment that had
            # turned the pass off. It belongs with the pass because it is the same class of finding:
            # `engine_mismatch` reports OUR configuration drift, a model declaring an engine its own
            # credentials do not speak, and it refuses every statement on that datasource until an
            # operator fixes it. That is 4c, not 4a: nothing here is about what the statement can do.
            # `_foreign_catalog` rides here for the opposite reason: it IS about what the statement
            # reads (a table in another database, 4b), but only the credentials say which database
            # is the connection's own, so it can run no earlier than this.
            mismatch = _engine_mismatch(profile, creds) or _foreign_catalog(sql, creds)
            if mismatch is not None:
                return _envelope("refused", refusal=mismatch,
                                 receipt=_refusal_receipt(mismatch, received_sql, profile))
        # The model's schema for the Postgres-wire engines, so a bare table name resolves (#258). From
        # the model the pass above already resolved and published, never a second load: that is a
        # full DB or disk read per query, and on a deployment with the pass off there is no model in
        # hand to read, so nothing is set there and a bare name fails exactly as before.
        schemas = _search_path_schemas(_guard_model.get())
        if schemas and str(creds.get("type", "")).lower() in _SEARCH_PATH_ENGINES:
            creds = {**creds, _SEARCH_PATH_KEY: schemas}
        # Bounded at the CHOKEPOINT, so the limit reaches every executor rather than only the
        # built-in one whose engines carry the inner watchdog. See `_execute_bounded` for the
        # mechanism and for the leaked worker it costs on expiry.
        result = _execute_bounded(executor, sql, creds, profile=profile)
        # Inside the try on purpose: an executor that returns `None` (or anything else the contract
        # does not accept) breaks here rather than at the chokepoint's caller — that is a broken
        # adapter, not a reason for `execute_guarded` to stop being total. It used to fail the
        # present-iff check in `Envelope.__post_init__`; since ACE-087 the `truncated` read below
        # reaches it first and raises `AttributeError` instead. Same outcome by the same handler
        # (`failed`/`other`, logged, audit row written), one line earlier.
        # The transfer bound, checked BEFORE the `ok` envelope can be built (ACE-087). It sits here
        # rather than in `_collect_cursor` because that function is only one of three ways a result
        # arrives: BigQuery has no DB-API cursor and bounds itself, and an injected `ports.Executor`
        # — the pooled / per-user-RBAC seam a hosted consumer supplies — reaches neither. All three
        # set `truncated` on the ExecResult, so reading it here is the one place that covers them.
        #
        # The rows are dropped rather than returned. `_envelope("refused", …)` carries no data by
        # construction, which is the whole point: what the executor holds is whichever rows the
        # engine emitted first, and with no ORDER BY that is an arbitrary sample of the real result.
        # **Folded in HERE, above the truncation refusal**. An executor that reports only
        # through its result would otherwise lose the identity on exactly the statement that got
        # refused for returning too much — a real execution, against a real connection, that an
        # operator has every reason to want attributed. `report_executing_identity` is the other
        # entry; an executor that calls it at connect time has already set this and the fold is a
        # no-op, which is why it only overwrites when the result actually carries one.
        if result.executing_identity is not None:
            _last_executing_identity.set(result.executing_identity)
        if result.warehouse_query_id is not None:
            _last_warehouse_query_id.set(result.warehouse_query_id)
        if result.truncated:
            return _envelope("refused", refusal=_resource_limit_refusal(None),
                             receipt=_receipt_for(received_sql, profile, bounded=True))
        # The one receipt built from the REBOUND statement: `ok` is the status SC-6 asks to describe
        # what actually executed, and it is also the one a caller cannot provoke without every name
        # in it having already satisfied the scope gates and the warehouse.
        return _envelope("ok", data=result,
                         receipt=_receipt_for(sql, profile, bounded=False))
    except _ResourceLimit as exc:
        # AHEAD of both handlers below: `_ResourceLimit` is an `ExecutorError` sibling, not a
        # subclass, but the catch-all would swallow it and report a bound WE imposed as an
        # unclassified server break. This is the per-statement bound the contract reserves
        # `resource_limit` for — its subject IS the statement, so "narrow it and run it again" is a
        # fix we can honestly name, unlike the supervisor's kill of a child that never returned.
        #
        # ONE handler for all three bounds, and so exactly one refusal per call however many layers
        # were armed. When the inner watchdog fired, its marker is what arrives here — the outer
        # layer's join returned long before its own budget and has nothing to add, so the inner
        # refusal is the answer and cannot be overwritten by a later one.
        return _envelope("refused", refusal=_resource_limit_refusal(exc),
                         receipt=_receipt_for(received_sql, profile, bounded=True))
    except ExecutorError as exc:
        # Two kinds of text arrive here and only one of them is ours (ACE-039).
        #
        # Codes 2 and 3 are AUTHORED by this module — "No warehouse credentials for profile […]",
        # the chmod-600 fix, the `pip install` line. They name an operator action and contain
        # nothing the database said, so they are relayed verbatim exactly as before.
        if exc.code in _AUTHORED_EXIT_CODES:
            return _envelope("failed", failure=Failure(
                kind=EXIT_TO_FAILURE_KIND.get(exc.code, "other"), message=exc.msg,
            ), receipt=_receipt_for(received_sql, profile, bounded=True))
        # Codes 4 and 5 carry the driver's own exception, interpolated at one of the twenty
        # per-engine sites. That text is an enumeration channel: a PostgreSQL HINT names declared
        # columns the caller never sent. Classify FROM it, return a fixed sentence INSTEAD of it.
        kind = _classify_db_error(exc.msg, exc.code)
        # Keep the raw text for the operator, on two channels that reach two different places. The
        # ContextVar is read by `tools._record_execution` when the recorder shares this process, and
        # `_RAW_LOG` is the server-side trail everywhere else. Neither is the caller's channel.
        _last_error_detail.set(exc.msg)
        if exc.code != FAILURE_KIND_TO_EXIT["sign_in_required"] and _cli_detail_wanted.get():
            # A sign-in failure's text is the executor's own, not the database's.
            _last_error_cli_detail.set(_db_error_first_line(exc.msg, sqlstate_of(exc), creds))
        _RAW_LOG.error("database error (audit detail): %s", exc.msg)
        message = _ERROR_MESSAGES.get(kind, UNEXPECTED_FAILURE_MESSAGE)
        # A construct this engine rejects, named by its own dialect rule (#566). The rule is our
        # text, chosen FROM the driver's, so the ACE-039 line holds. It is the statement's fault and
        # a rewrite fixes it, which is what `syntax` says; read by the generic classifier,
        # "function string_agg(...) does not exist" came out as a missing column or as unclassified.
        # Only an execution error (code 5) of a kind that could be one, so a permission, sign-in or
        # connection failure is never reported as "rewrite your SQL".
        fix = (
            sql_dialect_rules.dialect_fix_for(engine, exc.msg)
            if exc.code == 5 and kind not in _NOT_A_REWRITE_KINDS else None
        )
        if fix is not None:
            kind, message = "syntax", fix
        elif kind == "other" and exc.code == 5:
            # Nothing above could read it (#561). The server's SQLSTATE still says whose fault it
            # was, without a word of its text: from the raise site, or from the driver's exception
            # the built-in engines raised this inside. Only an execution error, as for the rule
            # above: a connect failure or a deployment's own `other` is not the statement's fault.
            sqlstate = sqlstate_of(exc)
            if sqlstate is not None:
                kind, message = _sqlstate_failure(sqlstate)
        if fix is None and exc.code == 5 and kind in ("syntax", "other") \
                and _is_nested_aggregate_error(exc.msg):
            message = NESTED_AGGREGATE_MESSAGE
        return _envelope("failed", failure=Failure(kind=kind, message=message),
                         receipt=_receipt_for(received_sql, profile, bounded=True))
    except Exception:
        # Unanticipated, so unreadable: nobody has vetted what this exception's text contains, and
        # `configparser.MissingSectionHeaderError` alone carries the absolute path of the
        # credentials file. The raw text and its stack go to the server log; the caller gets the
        # generic message. Logged at ERROR rather than WARNING because reaching here means a bug or
        # a broken adapter, not a user mistake.
        _LOG.error("unhandled error in the guarded execution path", exc_info=True)
        return _envelope("failed", failure=Failure(
            kind="other", message=UNEXPECTED_FAILURE_MESSAGE,
        ), receipt=_receipt_for(received_sql, profile, bounded=True))


def main() -> int:
    # `_main` sets `_cli_detail_wanted` for this run only: an in-process caller (a test, a script)
    # must not go on computing the command-line detail after `main` returns.
    token = _cli_detail_wanted.set(False)
    try:
        return _main()
    finally:
        _cli_detail_wanted.reset(token)


def _main() -> int:
    # One-shot migration of a legacy <artifacts_dir>/local into <artifacts_dir>/local/, then re-resolve
    # the paths (the migration can set the artifacts-dir pointer to a custom location).
    global CREDENTIALS_PATH, CONFIG_PATH
    _utf8_stdout()
    agami_paths.bootstrap()
    CREDENTIALS_PATH = agami_paths.credentials_path()
    CONFIG_PATH = agami_paths.config_path()
    p = argparse.ArgumentParser(
        description="Tier-3 Python SQL executor for agami. Reads credentials, runs SQL, emits CSV.",
    )
    p.add_argument(
        "--profile",
        default=None,
        help="Credentials profile to use. Defaults to AGAMI_PROFILE env, then .config.active_profile, then 'default'.",
    )
    src = p.add_mutually_exclusive_group(required=True)
    src.add_argument("--sql", help="SQL statement (use --sql-file for SQL with special characters)")
    src.add_argument("--sql-file", help="Path to a file containing one SQL statement")
    src.add_argument("--batch", help="Path to a JSON plan: a list of {id, sql | sql_file, out, area?}. Every item "
                                     "goes through the same guard; its CSV goes to `out`, its outcome to `<out>.run.json` "
                                     "and to the manifest; the semantic model is resolved once and the connection kept open.")
    p.add_argument("--manifest", default=None,
                   help="With --batch: where to write the manifest (default: beside the plan, `<plan>.manifest.json`).")
    p.add_argument("--area", default=None,
                   help="Subject area for the semantic-model safety pass (pre-flight + scope + PII).")
    p.add_argument("--no-safety", action="store_true",
                   help="Skip the semantic-model safety pass.")
    p.add_argument("--build-profile", action="store_true",
                   help="Local model building only: also allow information_schema (and pg_catalog structure, "
                        "SQLite's schema table) reads and JSON/array table functions over a column. Every "
                        "other check still runs. Refused on a hosted server and from the MCP tool.")
    args = p.parse_args()

    # Silence the raw-detail logger for the whole CLI/child lifetime. Without this it falls through
    # to `logging.lastResort`, which writes to stderr — and the parent relays the child's stderr into
    # `failure.message`, so the raw driver text this module just took OUT of the caller's answer
    # would arrive back in it (ACE-039). The child therefore records no detail at all and the audit
    # column stays NULL, which is exactly what NULL means on that column: the chokepoint and the
    # recorder were not in one process.
    _RAW_LOG.addHandler(logging.NullHandler())
    _RAW_LOG.propagate = False

    # `_LOG` is silenced for the same reason and it is not a lesser one. This module never configures
    # logging, so an unsilenced `_LOG.error(..., exc_info=True)` also falls through to
    # `logging.lastResort` and onto stderr — where a traceback, absolute paths and all, both breaks
    # the single-JSON-object contract `_write_refusal` owns and rides back into the caller's answer
    # via the parent's stderr relay. Two call sites reach it on a refusing path: the broken-package
    # arm of `_model_safety` and `_receipt_for`'s build-failure arm. Neither can write here, because
    # on this entry point stderr IS the wire. An in-process caller that configures logging still gets
    # both records; the CLI child drops them, exactly as it drops raw driver detail above.
    _LOG.addHandler(logging.NullHandler())
    _LOG.propagate = False

    _cli_detail_wanted.set(not (_hosted() or _served_child()))
    if args.build_profile and (_hosted() or _served_child()):
        return _err("--build-profile is for building a model on your own machine; it is refused on a "
                    "hosted server and from the MCP tool.")

    profile = args.profile or _resolve_default_profile()
    if args.batch:
        return _batch_main(Path(os.path.expanduser(args.batch)), profile, default_area=args.area,
                          no_safety=args.no_safety, build_profile=args.build_profile,
                          manifest_path=Path(os.path.expanduser(args.manifest)) if args.manifest else None)

    if args.sql_file:
        sql = Path(os.path.expanduser(args.sql_file)).read_text(encoding="utf-8")
    else:
        sql = args.sql

    # Route through the single guarded envelope with the built-in executor: guard -> model-safety ->
    # resolve -> connect-and-run, returning ONE Envelope the switch below renders to the subprocess
    # wire. Same guard, same verdicts, same connect-per-query behaviour as before — the split just
    # makes the connect-and-run step swappable in-process (AH-012). The guard is the hard security
    # gate for EVERY caller (both MCP servers, the agami-query skill, cron), NOT bypassable via
    # --no-safety (which skips only the semantic-model pass, never write/RCE/DoS protection).
    env = execute_guarded(
        sql, profile, args.area, executor=BUILTIN_EXECUTOR, no_safety=args.no_safety,
        **({"build_profile": True} if args.build_profile else {}),
    )

    # The single print site: a three-way switch on the ONE Envelope `execute_guarded` returned.
    # Nothing else in this module writes to stdout or decides an exit code, so the CLI contract
    # lives in one readable place instead of being spread across every `except` in the call graph.
    if env.status == "refused":
        # One JSON object, on one line, and nothing else — `tools._stderr_refusal` and the
        # fail-closed suite parse this whole stream.
        _write_refusal(env.refusal)
        return 1
    if env.status == "failed":
        # Deliberately NOT JSON: the bare message + the classified exit code are today's documented
        # CLI contract, which the agami-query skill's error classifier and `semantic_model.cli`
        # already read. Restructuring it would buy nothing in this slice.
        sys.stderr.write(f"{env.failure.message}\n")
        detail = _local_db_detail()
        if detail:
            sys.stderr.write(f"Database error: {detail}\n")
        return FAILURE_KIND_TO_EXIT.get(env.failure.kind, _DEFAULT_FAILURE_EXIT)
    _emit_result_csv(env.data)
    return 0


def _local_db_detail() -> str | None:
    """The redacted first line the database gave, for a person at their own command line (#523).

    None on a hosted server and in the child the MCP tool forks, whose stderr reaches the caller:
    there the fixed sentence stays the whole answer, as ACE-039 decided."""
    if _hosted() or _served_child():
        return None
    return _last_error_cli_detail.get()


def _batch_run_json_path(out: Path) -> Path:
    """`<name>.run.json` beside a probe's CSV, the record `statement-check.md` asks for: the CSV's
    name with one `.csv` taken off."""
    name = out.name[:-4] if out.name.lower().endswith(".csv") else out.name
    return out.with_name(name + ".run.json")


def _batch_write_atomic(path: Path, text: str) -> None:
    """Write a batch artifact whole or not at all, so a reader never sees half a file."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as fh:
            fh.write(text)
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise


def _batch_out_path(item: dict[str, Any]) -> Path:
    return Path(os.path.expanduser(str(item["out"]))).resolve()


def _batch_write_problem(exc: BaseException) -> str:
    # strerror only: the exception's own text carries the path.
    return f"the output could not be written: {getattr(exc, 'strerror', None) or type(exc).__name__}"


def _batch_item_problem(item: Any) -> str | None:
    """Why a plan item cannot be run as written, or None when it can."""
    if not isinstance(item, dict):
        return "is not an object"
    if not item.get("out"):
        return "has no `out`"
    if not (item.get("sql") or item.get("sql_file")):
        return "has neither `sql` nor `sql_file`"
    return None


def _batch_run_item(item: dict[str, Any], profile: str, default_area: str | None, no_safety: bool,
                    build_profile: bool) -> tuple[Path, dict[str, Any]]:
    """Run one well-formed plan item through the guard; write its CSV and return its outcome."""
    # Relative paths resolve from the current directory, not the plan's folder; the manifest
    # records the absolute path so a caller sees where each result actually landed.
    out = _batch_out_path(item)
    out.parent.mkdir(parents=True, exist_ok=True)
    try:
        sql = item["sql"] if item.get("sql") else Path(os.path.expanduser(item["sql_file"])).read_text(encoding="utf-8")
    except OSError as exc:
        _batch_write_atomic(out, "")
        return out, {"status": "failed", "exit": 2, "kind": "dsn", "rule": None, "detail": f"the statement file could not be read: {exc.strerror or exc}"}
    env = execute_guarded(sql, profile, item.get("area") or default_area, executor=BUILTIN_EXECUTOR,
                          no_safety=no_safety, **({"build_profile": True} if build_profile else {}))
    if env.status == "ok":
        buf = io.StringIO()
        if env.data.columns:
            writer = csv.writer(buf)
            writer.writerow(env.data.columns)
            for row in env.data.rows:
                writer.writerow(row)
        _batch_write_atomic(out, buf.getvalue())
        return out, {"status": "ok", "exit": 0, "kind": None, "rule": None, "detail": None, "rows": len(env.data.rows)}
    _batch_write_atomic(out, "")
    if env.status == "refused":
        return out, {"status": "refused", "exit": 1, "kind": None, "rule": getattr(env.refusal, "rule", None),
                     "detail": getattr(env.refusal, "reason", None)}
    run = {"status": "failed", "exit": FAILURE_KIND_TO_EXIT.get(env.failure.kind, _DEFAULT_FAILURE_EXIT),
           "kind": env.failure.kind, "rule": None, "detail": env.failure.message}
    database_error = _local_db_detail()
    if database_error:
        run["database_error"] = database_error
    return out, run


def _batch_record(item: dict[str, Any], run: dict[str, Any]) -> Path | None:
    """Write an item's run file, and empty its CSV unless it ran, so a failed item never leaves an
    earlier run's rows behind. A write that fails is noted on `run` and never stops the plan."""
    try:
        out = _batch_out_path(item)
        if run["status"] != "ok":
            _batch_write_atomic(out, "")
        _batch_write_atomic(_batch_run_json_path(out), json.dumps(run))
        return out
    except Exception as exc:  # noqa: BLE001 - the item is recorded however its files fare
        run["artifact_error"] = _batch_write_problem(exc)
        try:
            return _batch_out_path(item)
        except Exception:  # noqa: BLE001
            return None


def _batch_main(plan_path: Path, profile: str, *, default_area: str | None, no_safety: bool,
               manifest_path: Path | None, build_profile: bool = False) -> int:
    """Run a plan of statements in one process: the semantic model resolved once, the connection kept open,
    and EVERY item through `execute_guarded` on its own, so nothing is vetted once for many and
    every refusal is recorded. Reconcile's Phase 1.5 runs a row's statement check and its probes
    this way (ACE-137): about ten statements that paid an interpreter start, a semantic-model load and a
    connect each, for a query of a tenth of a second.

    Per item: `out` gets the CSV (empty when the item was refused or failed, which is how the
    ledger reads a probe that did not run), `<out>.run.json` gets the outcome in `run.json`'s shape,
    and the manifest lists every item. A malformed item is recorded as failed and the rest still run,
    and the manifest is written however the run ends (#523). Exit 0 when every item ran; otherwise
    the exit code the single-statement door would have given the first item that did not.
    """
    global _BATCH_CONNECTIONS
    target = manifest_path or plan_path.with_name(plan_path.name + ".manifest.json")
    items: list[dict[str, Any]] = []
    error: str | None = None
    first_bad = 0
    _BATCH_CONNECTIONS = {}
    try:
        try:
            plan = json.loads(plan_path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            error = f"cannot read the plan: {exc}"
            plan = None
        if not error and not isinstance(plan, list):
            error, plan = "the plan must be a JSON list of objects", None
        if error:
            sys.stderr.write(f"--batch: {error}\n")
            first_bad = 2
        for n, item in enumerate(plan or [], 1):
            ident = str(item.get("id") or n) if isinstance(item, dict) else str(n)
            problem = _batch_item_problem(item)
            out: Path | None = None
            if problem is not None:
                sys.stderr.write(f"--batch: item {n} {problem}\n")
                run = {"status": "failed", "exit": 2, "kind": "dsn", "rule": None, "detail": f"item {n} {problem}"}
            else:
                try:
                    out, run = _batch_run_item(item, profile, default_area, no_safety, build_profile)
                except OSError as exc:
                    run = {"status": "failed", "exit": _DEFAULT_FAILURE_EXIT, "kind": "other", "rule": None,
                           "detail": _batch_write_problem(exc)}
                except Exception:
                    # Value-free like the guarded path's catch-all: the text of an exception nobody
                    # anticipated may carry a path or a DSN.
                    _LOG.error("unhandled error running a batch item", exc_info=True)
                    run = {"status": "failed", "exit": _DEFAULT_FAILURE_EXIT, "kind": "other", "rule": None,
                           "detail": UNEXPECTED_FAILURE_MESSAGE}
            if isinstance(item, dict) and item.get("out"):
                out = _batch_record(item, run)
            items.append({"id": ident, "out": str(out) if out is not None else None, **run})
            if (run["status"] != "ok" or run.get("artifact_error")) and not first_bad:
                first_bad = int(run["exit"]) or _DEFAULT_FAILURE_EXIT
    finally:
        _close_batch_connections()
        manifest: dict[str, Any] = {"profile": profile, "total": len(items),
                                    "ok": sum(1 for i in items if i["status"] == "ok"), "items": items}
        if error:
            manifest["error"] = error
        _batch_write_atomic(target, json.dumps(manifest, indent=2))
    print(json.dumps(manifest))
    return 0 if first_bad == 0 else first_bad


if __name__ == "__main__":
    sys.exit(main())
