"""Live-DB introspection → the agami semantic model.

Replaces the legacy introspection (`information_schema`-only, LLM-authored YAMLs)
with a deterministic, capability-aware engine that builds the structural model
directly from a live database, across every supported dialect. The skill layers
LLM enrichment (prose descriptions, entities, metrics, value_patterns) on top.

Two modes, auto-detected **per capability** (never block on a missing catalog):

  * Catalog mode — `information_schema` / PRAGMA / data-dictionary reachable →
    precise structure (declared types, PKs, FKs, row estimates).
  * Probe mode — catalog denied → recover structure from the data itself through
    the same CSV executor: column names via the universal `WHERE 1=0` header,
    types from a value sample, grain from uniqueness probes, FKs from name+type
    match confirmed by value-overlap. Everything inferred lands at lower
    confidence / unreviewed → the trust-layer review queue.

The DB is reached through an injected `runner(sql) -> list[dict]` so the engine
is testable without a live database (tests pass a canned runner). The default
runner shells out to the sibling `execute_sql.py` and parses its CSV — the same
local-only execution path the rest of agami uses; no new egress.
"""

from __future__ import annotations

import contextlib
import csv
import functools
import io
import json
import os
import re
import subprocess
import sys
import threading
import time
from collections import deque
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import contextmanager
from dataclasses import dataclass, field, fields
from datetime import date, datetime, timedelta, timezone
from itertools import chain
from pathlib import Path
from typing import Callable, Iterator, Optional, Sequence

# Introspection-run timestamp for system sign-offs on auto-approved structure.
_NOW = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

# At/above this row count a full scan is slow enough that the query path warns + suggests
# narrowing. For such tables we record the date/time columns as `recommended_filters` (the
# natural "narrow by date" answer) so the warning fires only when a query lacks one.
_LARGE_TABLE_ROWS = 1_000_000
# ...but only when there's a clear handful of date columns. A wide mart with a dozen+ date
# columns (e.g. per-category open/close dates) has no single obvious scan key, so leave it
# empty for the real partition/index pass rather than listing noise.
_MAX_DATE_FILTER_COLS = 6
# Above this row count we SKIP the COUNT(DISTINCT) grain-uniqueness probe. With no catalog
# PK, that probe full-scans the table once PER id-ish candidate column to find a unique one.
# On a 40M-row / 40GB fact table with a dozen *_id candidates and a composite (or absent)
# grain, that's a dozen fruitless full scans — tens of minutes of pure waste — to arrive at
# the empty grain that is the CORRECT answer for such a table anyway (its real grain is
# composite, which a single-column probe can't discover). A catalog PK is always honored
# regardless of size; this guard only governs the scan-heavy fallback. Tuned to clear all
# ordinary dimension/operational tables while catching the giant fact tables.
_GRAIN_PROBE_MAX_ROWS = 5_000_000

from . import build, pii
from . import dialects as D
from . import placeholders as P
from . import profile as PF
from .failure_kinds import CONNECTION_KINDS
from .models import (
    ROW_COUNT_CAP,
    Column,
    Datasource,
    PerformanceHints,
    Placeholder,
    Relationship,
    StorageConnection,
    Table,
    bare_name,
    on_text_key,
    rows_text,
    table_key,
)
from .scratch import open_one_name, write_replacing

Runner = Callable[[str], list[dict]]


class _Row(dict):
    """Case-insensitive row lookup that preserves original key casing.

    Catalog metadata queries read fixed lowercase keys (``r["column_name"]``),
    but uppercasing dialects (Snowflake, Oracle, …) return the header as
    ``COLUMN_NAME``. Lookups here fold case so the engine finds them, while
    iteration / ``.keys()`` still yields the original casing — probe mode reads
    real column names off ``.keys()`` and must keep the DB's true casing.
    """

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._ci = {k.lower(): k for k in self.keys()}

    def __getitem__(self, key):
        if super().__contains__(key):  # exact hit first (preserves dict semantics)
            return super().__getitem__(key)
        return super().__getitem__(self._ci[key.lower()])

    def __contains__(self, key):
        return super().__contains__(key) or key.lower() in self._ci

    def get(self, key, default=None):
        return self[key] if key in self else default


SCRIPT_DIR = Path(__file__).resolve().parent.parent  # plugins/agami/scripts
SAMPLE_ROWS = 500
ENUM_MAX_DISTINCT = 25
# A list declared in the catalog (an enum type, a CHECK ... IN) is exact, so it is kept far past the
# cap on a list read from the data.
DECLARED_MAX_VALUES = 200
# Each value list read from the data is one DISTINCT read; this bounds them per run, so a wide model
# can't fire thousands.
DISTINCT_READ_CAP = 1000
# A table's per-column reads (its value lists, and the grain and unenforced-key checks) go this many
# columns to a statement. Through `execute_sql.py` each statement is a new process and a new connection,
# and on a view the view runs again each time: one statement per column cost a 60-column view minutes.
# 25 value lists of ENUM_MAX_DISTINCT + 1 rows stay under the default 1000-row result cap.
COMBINED_READ_COLUMNS = 25
PROBE_TABLE_CAP = 200  # cap value-overlap probing work
# The per-run budget the uniqueness probes and the join-candidate scan each get. Joins themselves,
# declared keys an unenforcing engine leaves to the data included, are checked on `profile.JOIN_CHECK_CAP`.
FK_OVERLAP_PROBE_CAP = 300
# Above this FROM-table row estimate we SKIP the value-overlap scan and leave the join
# unverified (inferred/unreviewed) rather than scan millions of rows over the network — the
# guard that stops a 50-table Redshift introspect from crawling for half an hour on big fact
# tables (incident/task/metric_instance). Mirrors the grain-probe size guard.
_OVERLAP_PROBE_MAX_ROWS = 3_000_000
# A table the catalog cannot size (a view keeps no statistics) is counted only this far: one count of
# at most this many rows plus one, the largest line any size guard draws. Past it the size is "at least
# the cap", which every guard reads as large, and a 100M-row view is never read to the end.
_SIZE_COUNT_CAP = ROW_COUNT_CAP   # at least every guard's line; a test holds it there
# Per-run cap on the uniqueness probes that check a join's many side on the data (one
# COUNT(DISTINCT) each), on the same budget as the declared-FK overlap confirmation.
_UNIQUE_PROBE_CAP = FK_OVERLAP_PROBE_CAP
_DATA_UNIQUE_NOTE = "no constraint declares it — looks one-to-one, confirm"
# The wider join-candidate scan (#512): one match-rate check per column/key pair, at most this many
# per run, each on the whole column or a bounded sample of it (`profile.JoinCheck`). Its candidates
# are only reported, never written to the model.
JOIN_CANDIDATE_PROBE_CAP = FK_OVERLAP_PROBE_CAP
# A candidate whose values are found in the key at this rate or above is offered as a join.
_CANDIDATE_MIN_MATCH = PF.JOIN_MIN_MATCH
_KEY_TYPES = frozenset({"integer", "string", "uuid"})
# Names of numbers that aren't references: a small `age` or `year` falls inside any id range.
_NOT_A_REFERENCE_RE = re.compile(
    r"(^|_)(age|year|yr|month|day|week|hour|minute|qty|quantity|count|cnt|amount|total|price|score|rank|"
    r"level|size|duration|version|position|sort|seq)s?($|_)", re.IGNORECASE)
JOIN_CANDIDATES_FILE = "join_candidates.json"
PROFILE_FILE = "profile.json"
# Profile findings the report lists one line per table rather than one per column.
_GROUPED_FINDINGS = {"empty": "empty on every row read", "mostly_blank": "blank on 90% or more of rows",
                     "constant": "one value on every row"}


# A step that writes no line for this long gets a heartbeat line saying what it is waiting on, so a
# slow statement and a hung build stop looking the same (#677: one step ran 30+ minutes silently).
HEARTBEAT_S = 60.0
# Workers write lines too; one line at a time, never interleaved. Re-entrant so the heartbeat can
# hold it across its last check and its write.
_LOG_LOCK = threading.RLock()
_FINISHED: set[Path] = set()   # logs whose `done:` line is written: no heartbeat follows it
_LAST_LINE: dict[Path, float] = {}   # log -> monotonic time of its last line of real progress
_LAST_ANY: dict[Path, float] = {}    # log -> monotonic time of its last line, heartbeats included
_WAITING: dict[Path, dict[int, str]] = {}   # log -> what each in-flight step is waiting on


def _stamp() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _write_line(path: Path, msg: str, *, beat: bool = False) -> None:
    with _LOG_LOCK:
        # Appended only to a plain file with one name: a link or a hard link at the log's name
        # would carry the line into another file (`LinkedFile`, which `_progress` swallows).
        fd = open_one_name(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT)
        with os.fdopen(fd, "a", encoding="utf-8") as fh:
            fh.write(f"{_stamp()} {msg.rstrip(chr(10))}\n")
            fh.flush()
        now = time.monotonic()
        _LAST_ANY[path] = now
        if not beat:
            _LAST_LINE[path] = now
        if msg.startswith("done:"):
            _FINISHED.add(path)


def _progress(path: Optional[Path], msg: str) -> None:
    """Append a FLUSHED progress line, stamped in UTC (`2026-11-17T10:04:00Z columns+grain 30/52`),
    so a tailing skill or the progress page can surface a heartbeat during a long introspection (the
    engine is otherwise silent until it returns — which reads as 'stuck' on a big Redshift schema).
    The stamp goes first so a reader looking for the message still finds it. Best-effort; never raises."""
    if path is None:
        return
    try:
        _write_line(path, msg)
    except Exception:
        pass


@contextmanager
def _waiting_on(path: Optional[Path], what: str) -> Iterator[None]:
    """Name what the enclosed statements are doing, for the heartbeat. Table and column NAMES only,
    never a value read from them: the log sits in the model folder and is shown on a page."""
    if path is None:
        yield
        return
    token = object()
    with _LOG_LOCK:
        _WAITING.setdefault(path, {})[id(token)] = what
    try:
        yield
    finally:
        with _LOG_LOCK:
            _WAITING.get(path, {}).pop(id(token), None)


def _quiet_for(seconds: float) -> str:
    return f"{int(seconds)} s" if seconds < 60 else f"{int(seconds // 60)} min"


def _watch(path: Optional[Path]) -> Optional[PF.Watch]:
    """A `PF.Watch` naming each statement's work for the heartbeat, or None with no log."""
    return None if path is None else (lambda what: _waiting_on(path, what))


def _counted(path: Optional[Path], label: str, total: int) -> Optional[Callable[[int], None]]:
    """A `done` callback that logs `<label> k/total` about every 10%, as the table reads do."""
    if path is None:
        return None
    step = max(1, total // 10)
    last = [0]

    def done(k: int) -> None:
        if k // step > last[0] // step or k >= total:
            last[0] = k
            _progress(path, f"{label} {min(k, total)}/{total}")
    return done


@contextmanager
def _heartbeat(path: Optional[Path]) -> Iterator[None]:
    """While the build runs, write `waiting on the database for <N> min: <what>` whenever no line has
    been written for HEARTBEAT_S. N counts from the last line of real progress, so a step stuck for
    half an hour says so rather than restarting the count at every beat."""
    if path is None:
        yield
        return
    stop = threading.Event()
    with _LOG_LOCK:
        _LAST_LINE[path] = _LAST_ANY[path] = time.monotonic()
        _FINISHED.discard(path)

    def beat() -> None:
        while not stop.wait(min(5.0, HEARTBEAT_S / 4)):
            with _LOG_LOCK:
                now = time.monotonic()
                quiet = now - _LAST_LINE.get(path, now)
                due = now - _LAST_ANY.get(path, now) >= HEARTBEAT_S
                doing = sorted(set(_WAITING.get(path, {}).values()))
            if not due or stop.is_set():
                continue
            what = "; ".join(doing[:3]) + (f"; and {len(doing) - 3} more" if len(doing) > 3 else "")
            with _LOG_LOCK:
                # Checked again under the lock the last line takes, so no beat lands after `done:`
                # or after the build has returned.
                if stop.is_set() or path in _FINISHED:
                    return
                try:
                    _write_line(path, f"waiting on the database for {_quiet_for(quiet)}: "
                                      f"{what or 'the step on the line before'}", beat=True)
                except Exception:
                    pass

    worker = threading.Thread(target=beat, name="introspect-heartbeat", daemon=True)
    worker.start()
    try:
        yield
    finally:
        with _LOG_LOCK:   # a beat mid-write finishes first; none starts after this
            stop.set()
        worker.join(timeout=5.0)
        with _LOG_LOCK:
            for d in (_LAST_LINE, _LAST_ANY, _WAITING):
                d.pop(path, None)
            _FINISHED.discard(path)


@dataclass
class IntrospectReport:
    profile: str
    db_type: str
    out_dir: str
    dry_run: bool
    mode_per_capability: dict[str, str] = field(default_factory=dict)  # capability -> catalog|probe
    schemas: list[str] = field(default_factory=list)
    table_count: int = 0
    relationship_count: int = 0
    subject_areas: list[str] = field(default_factory=list)
    deep_tables: list[str] = field(default_factory=list)
    # Tables at or above the large-table line: name -> (estimated rows, its date columns).
    # Listed so whoever builds the model confirms the filters; the seed is every date column, and on
    # a warehouse that is often load timestamps nobody asks a question about.
    large_tables: dict[str, tuple[int, list[str]]] = field(default_factory=dict)
    # Tables the catalog could not size, so the build counted them (up to `_SIZE_COUNT_CAP`):
    # `schema.table` -> (rows, kind), kind `at_least` past the cap, `unknown` when the count failed.
    # The run's own record: the model keeps only the rows, so a reader that predates it still loads.
    counted_sizes: dict[str, tuple[int, Optional[str]]] = field(default_factory=dict)
    sensitive_columns: int = 0
    # Joins tested on the data but not written (#512): each an `add` op plus its evidence.
    join_candidates: list[dict] = field(default_factory=list)
    join_candidates_low: list[dict] = field(default_factory=list)
    join_candidate_probes: int = 0
    join_candidate_cap_hit: bool = False
    # Tables (`schema.table`) with columns the scan never tested because the cap stopped it; an
    # append carries them until a run reads the table again.
    join_candidate_unchecked: list[str] = field(default_factory=list)
    # (column, key) pairs the scan tested, each end (schema, table, column). Kept while tables stay
    # unchecked, so the appends that finish the scan start where the last stopped instead of spending
    # their cap on the same first pairs, and each pair's stored result stands (#693).
    join_candidate_tested: set[tuple] = field(default_factory=set)
    # How many of those pairs THIS run tested: a run that finishes a stopped scan repeats while it is
    # above zero (the unchecked list can stay the same while a wide table makes progress).
    join_candidate_tested_now: int = 0
    # What `sm dictionary-joins` stored beside the candidates (its notes, the names it could not
    # resolve), carried over an append: only a run of that verb decides them again.
    join_candidate_dictionary: dict = field(default_factory=dict)
    # Every join of the model as checked on the data: its label, and the evidence (`JoinCheck.evidence`).
    join_checks: list[dict] = field(default_factory=list)
    # The column profile of each table this run read, keyed `schema.table` (`profile.profile_table`).
    profile_tables: dict = field(default_factory=dict)
    # `table.column (reason)` for columns whose sampled values look personal but aren't flagged.
    suspected_columns: list[str] = field(default_factory=list)
    # Values that look like placeholders and wait for a person to say what they mean (#445).
    placeholders: list[str] = field(default_factory=list)
    # (display text, (schema, table, column lower-cased)) per sample finding, so a refresh can drop
    # the ones it did not apply; the text alone is ambiguous across schemas.
    sample_findings: list[tuple[str, tuple]] = field(default_factory=list, repr=False)
    notes: list[str] = field(default_factory=list)
    files_written: list[str] = field(default_factory=list)
    files_unchanged: int = 0
    # On a refresh of an existing model: what changed structurally, per table. Empty on a first build.
    changes: dict[str, dict[str, list[str]]] = field(default_factory=dict)
    new_tables: list[str] = field(default_factory=list)
    # Tables whose combined per-column read failed and were read a column at a time instead.
    read_column_by_column: list[str] = field(default_factory=list, repr=False)
    # (schema, table) whose combined read ran out of time: read a column at a time for the rest of the run.
    combined_too_slow: list[tuple] = field(default_factory=list, repr=False)
    # (schema, table) -> columns the catalog types as ones the engine cannot compare (`Dialect.comparable`).
    uncomparable: dict[tuple, list[str]] = field(default_factory=dict, repr=False)

    def render(self) -> str:
        lines = [
            f"# introspection report — {self.profile} ({self.db_type})",
            f"out_dir: {self.out_dir}   (dry_run={self.dry_run})",
            f"capability modes: {self.mode_per_capability}",
            f"schemas: {self.schemas}",
            # Candidates beside the joins: a build that writes no join may still have found some.
            f"tables: {self.table_count}   relationships: {self.relationship_count}   "
            f"join candidates found: {len(self.join_candidates)}   "
            f"pairs_tested_this_run: {self.join_candidate_tested_now}",
            f"subject_areas ({len(self.subject_areas)}): {', '.join(self.subject_areas)}",
            *([f"new tables: {', '.join(self.new_tables)}"] if self.new_tables else []),
            *(f"changed {t}: " + "; ".join(f"{k} {', '.join(v)}" for k, v in c.items())
              for t, c in self.changes.items()),
            f"deep tables: {', '.join(self.deep_tables) or '(none)'}",
            *(f"large table {t}: {rows_text(rows)}; date columns: {', '.join(cols) or '(none)'}"
              for t, (rows, cols) in self.large_tables.items()),
            *(["sized by a count (no catalog estimate): " + "; ".join(
                f"{t}: {_size_words(rows, kind, about=False)}" for t, (rows, kind) in self.counted_sizes.items())]
              if self.counted_sizes else []),
            f"sensitive columns: {self.sensitive_columns}",
            *self._render_profile(),
            *self._render_join_checks(),
            *self._render_join_candidates(),
            *([f"suspected personal data (review): {', '.join(self.suspected_columns)}"]
              if self.suspected_columns else []),
            *([f"possible placeholder values ({len(self.placeholders)}) — ask what each one means:"]
              if self.placeholders else []),
            *(f"  - {p}" for p in self.placeholders),
            "## notes",
            *[f"  - {n}" for n in self.notes],
            f"## files ({len(self.files_written)} written, {self.files_unchanged} already up to date)",
            *[f"  {f}" for f in self.files_written[:60]],
        ]
        return "\n".join(lines)

    def _render_profile(self) -> list[str]:
        if not self.profile_tables:
            return []
        found = [(t, f) for t, p in self.profile_tables.items() for f in p.get("findings", [])]
        out = [f"## column profile ({len(self.profile_tables)} tables read; {len(found)} finding(s); "
               f"in .introspect/{PROFILE_FILE})"]
        # The common kinds one line per table, the rest one line each: a wide table can have dozens.
        grouped: dict[tuple, list[str]] = {}
        for t, f in found:
            if f["kind"] in _GROUPED_FINDINGS:
                grouped.setdefault((t, f["kind"]), []).append(f["column"])
            else:
                out.append(f"  ! {t}: {f['detail']}")
        out += [f"  - {t}: {_GROUPED_FINDINGS[k]}: {', '.join(cols)}" for (t, k), cols in grouped.items()]
        return out

    def _render_join_checks(self) -> list[str]:
        if not self.join_checks:
            return []
        ran = [c for c in self.join_checks if c["read"] != "not_run"]
        rated = [c for c in ran if "match_rate" in c]
        whole = sum(1 for c in ran if c["read"] == "whole")
        # Blank keys are an optional join's normal state; a value with no partner is not, nor a key
        # the rows read point at repeating where the join promises one row (`JoinCheck.fans_out`).
        worth = [c for c in rated if c["match_rate"] < 1 or c.get("fans_out")]
        out = [f"## joins checked on the data ({len(ran)} of {len(self.join_checks)}: {whole} on the whole "
               f"table, {len(ran) - whole} on a sample; {len(ran) - len(rated)} with no values to compare; "
               f"{len(worth)} worth a look)"]
        out += [f"  ! {c['join']}: {c['summary']}" for c in worth]
        return out

    def _render_join_candidates(self) -> list[str]:
        if not (self.join_candidates or self.join_candidates_low or self.join_candidate_cap_hit
                or self.join_candidate_unchecked):
            return []
        out = [f"## join candidates (tested on the data, not written; {self.join_candidate_probes} probe(s))"]
        out += [f"  + {c['id']}: {c['evidence']['summary']}" for c in self.join_candidates]
        out += [f"  - {c['id']} (low overlap, not offered): {c['evidence']['summary']}"
                for c in self.join_candidates_low]
        if self.join_candidates:
            out.append(f"  accept one: {_accept_command(self.out_dir)}")
        if self.join_candidate_cap_hit:
            out.append(f"  stopped after {JOIN_CANDIDATE_PROBE_CAP} probes: columns past the cap were not tested")
        if self.join_candidate_unchecked:
            out.append("  not tested past the cap: " + ", ".join(self.join_candidate_unchecked)
                       + " (build them again with --append to test them)")
        return out


# ---------------------------------------------------------------------------
# Default runner: shell to execute_sql.py, parse CSV
# ---------------------------------------------------------------------------


class ExecuteSqlFailure(RuntimeError):
    """A statement `execute_sql.py` failed, with the failure kind its exit code names (`auth`,
    `network`, `syntax`, `column_not_found`, ...), or None when the code is not one it documents."""

    def __init__(self, message: str, returncode: int) -> None:
        super().__init__(message)
        self.returncode = returncode
        try:
            from execute_sql import EXIT_TO_FAILURE_KIND
        except ImportError:  # the stdlib-only mirror without the executor module: kind unknown
            EXIT_TO_FAILURE_KIND = {}
        self.kind: Optional[str] = EXIT_TO_FAILURE_KIND.get(returncode)
        self.refusal_rule: Optional[str] = _refusal_rule(message)


def _refusal_rule(stderr: str) -> Optional[str]:
    """The rule a refusal names, from the JSON object `execute_sql` writes for it as stderr's last
    line. The last line, not the whole stream: a driver warning printed above it would otherwise
    make the refusal unreadable, and discovery would report an empty catalog again (#668)."""
    lines = [ln for ln in stderr.splitlines() if ln.strip()]
    try:
        refusal = json.loads(lines[-1]).get("refusal")
    except (IndexError, ValueError, AttributeError):
        return None
    return refusal.get("rule") if isinstance(refusal, dict) else None


class ConnectionUnusable(RuntimeError):
    """The database connection could not be used, so introspection or discovery stopped before writing anything."""


class TableSchemaUnknown(RuntimeError):
    """A listed table has no schema and the catalog cannot settle one, so nothing was read (#693)."""


class _ConnectionWatch:
    """A runner that remembers the first failure about the connection.

    Each table's reads catch their own failures and treat them as "this table has nothing to read",
    which is right for a missing table and wrong for a missing password: a live run read all 34
    tables, got nothing, and blamed the --tables list. `check()` turns a remembered connection
    failure into an error with the database's own message."""

    def __init__(self, runner: Runner) -> None:
        self._runner = runner
        self.failure: Optional[ExecuteSqlFailure] = None

    def __call__(self, sql: str) -> list:
        if self.failure is not None:
            # every later statement would fail the same way, and on a network failure each would
            # first wait out its own timeout: fail it at once, as the database would
            raise self.failure
        try:
            return self._runner(sql)
        except ExecuteSqlFailure as exc:
            if self.failure is None and exc.kind in CONNECTION_KINDS:
                self.failure = exc
            raise

    def check(self) -> None:
        if self.failure is not None:
            raise ConnectionUnusable(
                f"the database connection could not be used, so nothing was written: {self.failure}")


def make_execute_sql_runner(
    profile: str, python: Optional[str] = None, *, building_the_model: bool = False,
    artifacts_dir: Optional[str | Path] = None, max_rows: Optional[int] = None,
) -> Runner:
    """A runner that sends each statement through `execute_sql.py`, and returns its rows.

    `building_the_model` is for the reads that MAKE the model: the catalog, and probing a table the
    model doesn't list yet. Those skip the semantic-model pass, which confines a statement to the
    tables an existing model declares, so once any model exists it refuses every one of them (#428):
    a second batch, a re-introspection and a new schema all came back with no readable columns. The
    always-on gate still runs, so these reads stay read-only. `sm enrich-metadata` uses it too, to read
    a platform's dictionary where it lies without modelling it (ACE-181). Everything that answers or
    validates against the model (seed examples) keeps the default and is confined as before.

    They keep `--no-safety` rather than `--build-profile` alone (#523): probing reads tables the model
    does not declare yet, probe mode samples with `SELECT *`, and catalogs such as Redshift's `svv_*`,
    SQLite's `pragma_*` functions and Oracle's `ALL_*` views are not in the build profile.
    `--build-profile` is added beside it, off a hosted server, so agami's own catalog queries that
    call a catalog function (`dialects.catalog_function_queries`) pass the recon gate.

    `artifacts_dir`, when given, is where execute_sql reads the credentials: it otherwise finds the
    folder through AGAMI_ARTIFACTS_DIR or the pointer file, which can name a different folder than the
    one the command was told to build in.

    `max_rows`, when given, is the row cap for this runner's statements in place of the
    deployment's `AGAMI_SQL_MAX_ROWS`: for a build read sized from the source's own count, so a
    command that must read a table whole does not depend on its caller guessing a cap."""
    exe = python or sys.executable
    script = str(SCRIPT_DIR / "execute_sql.py")
    hosted = bool(os.environ.get("AGAMI_DB_URL") or os.environ.get("APP_DATABASE_URL"))
    unscoped = (["--no-safety"] + ([] if hosted else ["--build-profile"])) if building_the_model else []

    env = {**os.environ, "PYTHONUTF8": "1", "PYTHONIOENCODING": "utf-8"}
    if artifacts_dir is not None:
        env["AGAMI_ARTIFACTS_DIR"] = str(Path(artifacts_dir).expanduser())
    if max_rows is not None:
        env["AGAMI_SQL_MAX_ROWS"] = str(max_rows)

    def run(sql: str) -> list[dict]:
        proc = subprocess.run(
            [exe, script, "--profile", profile, "--sql", sql, *unscoped],
            capture_output=True, text=True, encoding="utf-8", env=env,
        )
        if proc.returncode != 0:
            raise ExecuteSqlFailure(proc.stderr.strip() or f"execute_sql exit {proc.returncode}", proc.returncode)
        return [_Row(r) for r in csv.DictReader(io.StringIO(proc.stdout))]

    return run


# ---------------------------------------------------------------------------
# Engine
# ---------------------------------------------------------------------------


def _logs_failure(fn: Callable) -> Callable:
    """End the progress log with `failed: <reason>` when the run raises, then re-raise unchanged.
    Without it a failed run leaves an unfinished log, which `sm steps` reads as a build still going."""
    @functools.wraps(fn)
    def run(*args, **kwargs):
        try:
            return fn(*args, **kwargs)
        # BaseException, not Exception: a Ctrl-C must also end the log with `failed:`; it is re-raised.
        except BaseException as exc:
            log_failure(kwargs.get("progress_path"), exc)
            raise
    return run


def log_failure(path: Optional[str | Path], exc: BaseException) -> None:
    """End the progress log at `path` with `failed: <the exception's first line>`."""
    reason = (str(exc).strip().splitlines() or [type(exc).__name__])[0]
    if path:
        # a run that fails before the engine made the folder (a missing --tables-file) still logs
        with contextlib.suppress(OSError):
            Path(path).parent.mkdir(parents=True, exist_ok=True)
    _progress(Path(path) if path else None, f"failed: {reason}")


@_logs_failure
def introspect(
    profile: str,
    db_type: str,
    *,
    runner: Runner,
    artifacts_dir: str | Path,
    out_dir: Optional[str | Path] = None,
    tables: Optional[list[str]] = None,
    exclude_columns: Optional[list[str]] = None,
    dry_run: bool = False,
    bigquery_region: str = "region-us",
    progress_path: Optional[str | Path] = None,
    append: bool = False,
    batch: Optional[tuple[int, int]] = None,
) -> tuple[Datasource, IntrospectReport]:
    """Introspect a live DB into the semantic model and (unless dry_run) write the
    canonical tree. `tables` (optional) is the allowlist of `schema.table` to build —
    the prune step's kept set (also the no-catalog case where enumeration is denied).
    `exclude_columns` (optional, `schema.table.column`) marks those columns excluded
    (the prune step's dropped columns). `batch` (n, of) names this call's place in a batched
    build as the progress log's first line, so the progress page can say "batch 3 of 5".
    """
    pp = Path(progress_path) if progress_path else None
    if pp is not None:
        try:
            pp.parent.mkdir(parents=True, exist_ok=True)
            # fresh log per run, replaced rather than truncated, so a link at the name is never
            # emptied through (a symlink there leaves the run with no log)
            write_replacing(pp, "")
        except Exception:
            pp = None
    if batch is not None:
        _progress(pp, f"batch {batch[0]} of {batch[1]}")
    with _heartbeat(pp):
        return _introspect(profile, db_type, runner=runner, artifacts_dir=artifacts_dir, out_dir=out_dir,
                           tables=tables, exclude_columns=exclude_columns, dry_run=dry_run,
                           bigquery_region=bigquery_region, pp=pp, append=append)


def _introspect(
    profile: str,
    db_type: str,
    *,
    runner: Runner,
    artifacts_dir: str | Path,
    out_dir: Optional[str | Path],
    tables: Optional[list[str]],
    exclude_columns: Optional[list[str]],
    dry_run: bool,
    bigquery_region: str,
    pp: Optional[Path],
    append: bool,
) -> tuple[Datasource, IntrospectReport]:
    dialect = D.get_dialect(db_type)
    if isinstance(dialect, D.BigQuery):
        dialect = D.BigQuery(region=bigquery_region)
    conn_name = f"{profile}_{dialect.name.lower()}"
    sg = _sqlglot_name(dialect)
    artifacts_dir = Path(artifacts_dir)
    out = Path(out_dir) if out_dir else (artifacts_dir / profile)

    report = IntrospectReport(profile=profile, db_type=db_type, out_dir=str(out), dry_run=dry_run)
    runner = watch = _ConnectionWatch(runner)

    # 1. discover (schema, table) pairs
    pairs = _discover_tables(dialect, runner, tables, report)
    watch.check()
    if not pairs:
        raise RuntimeError(
            "no tables discovered. If the catalog is locked down, pass an explicit "
            "table allowlist (schema.table) so probe mode can describe them."
        )
    _progress(pp, f"discovered {len(pairs)} tables — reading columns, grain, keys")

    # 2. per-table columns + grain, a few tables at once
    budget = _CountBudget(_COUNT_BUDGET_S)
    reads = _ReadBudget(DISTINCT_READ_CAP)
    keys_unread: set[tuple] = set()   # (schema, table) whose unique keys couldn't be read
    repeats_unread: set[tuple] = set()   # (schema, table) whose repeat check settled nothing
    samples: dict[tuple, tuple] = {}   # (schema, table) -> (sample, est_rows), for the placeholder scan
    built = _read_tables(dialect, runner, pairs, conn_name, report, budget, reads, keys_unread, samples, pp,
                         repeats_unread, check=watch.check)
    unknown = [q for q, (_, kind) in report.counted_sizes.items() if kind == "unknown"]
    if unknown:
        spent = (f"; {budget.skipped} of them not counted because the run's {_COUNT_BUDGET_S:.0f}s for "
                 "counts ran out (build those in a separate run to size them)") if budget.skipped else ""
        report.notes.append(
            f"size unknown for {len(unknown)} table(s): the count failed, so each is treated as large "
            f"(key checks and join probes skipped or sampled){spent}: {', '.join(unknown)}")
    if reads.skipped:
        report.notes.append(
            f"{reads.skipped} column(s) got no value list: the run's {DISTINCT_READ_CAP} DISTINCT reads were "
            "used up; build those tables in a separate run to list their values")

    read_now = {table_key(t.name, t.schema_name) for t in built}   # profiled below; a refresh adds stored ones
    # Fail-fast on tables that yielded NO columns — a bogus allowlist entry (e.g. a malformed
    # --tables blob that mis-joined 52 names into one) describes nothing, and we must NOT persist
    # a garbage table. Drop them with a clear note; if that leaves nothing, raise rather than
    # write an empty model.
    refreshing = append and (out / "datasource.yaml").exists()
    unreadable = [t for t in built if not t.columns]   # on a refresh: possibly dropped by the database
    empty = [t.name for t in unreadable]
    if empty:
        built = [t for t in built if t.columns]
        report.notes.append(
            f"dropped {len(empty)} table(s) with no readable columns (not found / bad allowlist): "
            + ", ".join(empty[:8]) + (" …" if len(empty) > 8 else ""))
    if not built and not refreshing:
        raise RuntimeError(
            "no allowlisted table could be described — every name yielded zero columns. "
            "Check the --tables list (a shell-quoting issue can mis-join all names into one); "
            "or pass --tables-file with one schema.table per line.")

    # 2b. apply prune-step column exclusions (the user dropped these in the prune
    # view). Match on schema.table.column, with a schema-less table.column fallback.
    # Excluded columns are marked `rejected` so they're kept for audit but off the
    # runtime — same state the model explorer's "exclude columns" produces.
    if exclude_columns:
        ex = set(exclude_columns)
        for t in built:
            for c in t.columns:
                if (f"{t.schema_name}.{t.name}.{c.name}" in ex
                        or f"{t.name}.{c.name}" in ex):
                    c.review_state = "rejected"

    # 2c. APPEND onto an existing model: a later onboarding batch, or a refresh after the database
    # changed. The existing model is the starting point, not something to rebuild: its tables are
    # folded back in from disk (never re-queried), and a batch table it already has is MERGED — new
    # columns added, dropped ones marked stale, changed types updated — so its descriptions, flags and
    # sign-offs survive (#437). Runs on a dry run too, which is how a refresh is previewed.
    prev: Optional[Datasource] = None
    prev_rels: list[Relationship] = []
    # The tables this run read (`schema.table`), or None when it read every table. A join or a
    # candidate between two tables an earlier batch read was checked then, on the same data, so an
    # append checks only pairs that touch one of these.
    read: Optional[set[str]] = None
    unread: list[Table] = []   # merged tables whose keys were kept, not re-read
    probe_budget = _ProbeBudget()   # one cap across the refresh's recheck and the new joins
    skip_keys: set = set()
    fresh_keys: set[tuple] = set()   # (schema, name): a bare name can exist in two schemas
    fresh_personal: dict[tuple, set[str]] = {}   # merged table -> columns this run found personal
    if refreshing:
        from .loader import load_datasource
        prev = load_datasource(out, include_rejected=True)
        # Two areas may each define the same table (one serving it, one excluding its copy), so every
        # area's copy is merged on its own and written back to its own area. `existing` holds one copy
        # per table — a served one when there is — for matching, joins and grain.
        copies: dict[tuple, list[tuple[str, Table]]] = {}
        for sa in prev.subject_areas:
            for t in sa.tables_defined:
                copies.setdefault((t.schema_name, t.name), []).append((sa.name, t))
        existing = {k: next((t for _, t in cs if t.review_state != "rejected"), cs[0][1]) for k, cs in copies.items()}
        per_area: dict[tuple, Table] = {}   # (area, (schema, table)) -> that area's merged copy
        merged: list[Table] = []
        retyped: dict[tuple, str] = {}   # (schema, table, column) whose type changed -> schema.table
        for t in built:
            _refuse_sql_table(existing, t)
            old = _existing_table(existing, t)
            if old is None:
                _refuse_ambiguous(existing, t)
                merged.append(t)
                fresh_keys.add((t.schema_name, t.name))
                report.new_tables.append(_qualified(t))
                continue
            keys_read = (t.schema_name, t.name) not in keys_unread
            if not keys_read:
                report.notes.append(f"unique keys not re-read for {_qualified(old)}: kept the stored ones")
            repeat_read = (t.schema_name, t.name) not in repeats_unread
            m, change = _merge_table(old, t, keys_read=keys_read, repeat_read=repeat_read)
            # The merge keeps the saved flags and identity; the placeholder scan needs this run's
            # personal-data findings, and the sample filed under the merged table's (schema, name).
            ok = (old.schema_name, old.name)
            fresh_personal[ok] = {c.name.lower() for c in t.columns if _never_read(c)}
            if (t.schema_name, t.name) != ok and (t.schema_name, t.name) in samples:
                samples[ok] = samples.pop((t.schema_name, t.name))
            _drop_sample_findings(report, t.schema_name, t.name, {c.name for c in old.columns})
            if not keys_read:
                unread.append(m)
            # Already large, so its filters were settled when the seed was first offered and the
            # merge keeps them: listing the fresh seed would ask again about a table already answered.
            if old.performance_hints and (old.performance_hints.estimated_row_count or 0) >= _LARGE_TABLE_ROWS:
                report.large_tables.pop(t.name, None)
            merged.append(m)
            for area, copy in copies[(old.schema_name, old.name)]:
                per_area[(area, (old.schema_name, old.name))] = (
                    m if copy is old else _merge_table(copy, t, keys_read=keys_read, repeat_read=repeat_read)[0])
            for r in change.get("retyped", []):
                retyped[((m.schema_name or "").lower(), m.name.lower(), r.split(":")[0].lower())] = _qualified(m)
            if change:
                report.changes[_qualified(m)] = change
        # A table the database no longer has. Only a successful catalog listing that leaves it out is
        # evidence of that: a named table that merely READ nothing may be a failed read (a network
        # blip, a revoked permission — `_columns` returns no columns for both), and marking it stale
        # would hide it and everything built on it. Such a table is left exactly as it was.
        read_schemas = {s for s, _ in pairs}
        gone_keys = set()
        for t in unreadable:
            old = _existing_table(existing, t)
            if old is None:
                _refuse_ambiguous(existing, t)   # never treat an ambiguous name as merely unreadable
            else:
                report.notes.append(
                    f"couldn't read {_qualified(old)} — left unchanged. If the database dropped it, "
                    "refresh without --tables so the catalog listing can confirm it")
        if tables is None:
            # Listed by the catalog (a stored table with no schema matches any listed schema) — the
            # listing, not a read, decides; a table in a schema this run didn't list is never touched.
            listed = {(sch, tbl.lower()) for sch, tbl in pairs}

            def gone(t: Table) -> bool:
                if t.source_type == "sql":
                    return False
                if t.schema_name is None:
                    return bool(read_schemas) and not any(tbl == t.name.lower() for _, tbl in listed)
                return t.schema_name in read_schemas and (t.schema_name, t.name.lower()) not in listed

            gone_keys |= {k for k, t in existing.items() if gone(t)}
        for key in gone_keys:
            old = existing[key]
            if old.review_state not in ("stale", "rejected"):
                existing[key] = old.model_copy(update={"review_state": "stale"})
                report.changes[_qualified(old)] = {"table": ["no longer in the database"]}
            for area, copy in copies[key]:
                if copy.review_state not in ("stale", "rejected"):
                    per_area[(area, key)] = copy.model_copy(update={"review_state": "stale"})
        # A new table carries the model's own connection name, not the one this run generated (they
        # differ once a model's connection was renamed); entity resolution reads the table's field.
        model_conn = prev.storage_connections[0].name if prev.storage_connections else conn_name
        merged = [t if (t.schema_name, t.name) not in fresh_keys else t.model_copy(update={"storage_connection": model_conn})
                  for t in merged]
        conn_name = model_conn
        built = merged
        read = {_qualified(t) for t in merged}
        batch_keys = {(t.schema_name, t.name) for t in built}
        for key, t in existing.items():
            if key not in batch_keys:        # keep prior tables (don't re-query)
                built.append(t)
        for sa in prev.subject_areas:
            prev_rels.extend(sa.relationships)
        prev_rels.extend(prev.cross_subject_area_relationships)
        # Joins on a column whose type changed go back to review: a confirmed join on mismatched
        # types is refused by the validator, which would make the refresh impossible to write.
        for r in prev_rels:
            hit = next((h for fc, tc in _column_pairs(r, sg) or []
                        for h in (_retyped_end(retyped, r.from_schema, r.from_table, fc),
                                  _retyped_end(retyped, r.to_schema, r.to_table, tc)) if h), None)
            # The validator type-checks only the column-pair form; an `on:` join someone wrote,
            # signed or edited (stale) is theirs, so only one introspection itself signed goes back.
            if hit and r.confidence == "confirmed" and (
                    not r.on or (r.signed_off_role == "system" and r.review_state != "stale")):
                r.confidence = "proposed"
                # A stale join is already back in review, and `stale` is what says a person changed it.
                if r.review_state != "stale":
                    r.review_state = "unreviewed"
                report.changes.setdefault(hit, {}).setdefault("joins to review", []).append(_join_label(r, sg))

    # 3. relationships (catalog FKs, else probe by name+type+overlap). Use the FULL built set's
    # (schema, table) pairs so an --append batch builds relationships across the whole union, not
    # just its own batch (covers every schema present).
    _progress(pp, f"building relationships ({len(built)} tables; FK + value-overlap probes)…")
    rel_pairs = [(t.schema_name, t.name) for t in built]
    checked: dict = {}   # joins checked on the data this run, by endpoints
    declared: list[Relationship] = []   # declared keys an unenforcing engine leaves to the data
    rels = _build_relationships(dialect, runner, rel_pairs, built, report, pp=pp, declared=declared,
                                read=read, known=prev_rels)
    if prev_rels:
        # A database key over several columns replaces the engine's own split joins for it (#510).
        dropped, rels = _merge_split_joins(rels, prev_rels, report, sg)
        if dropped:
            prev = _without_joins(prev, dropped)
            prev_rels = [r for r in prev_rels if id(r) not in dropped]
        # keep prior edges; add only genuinely-new ones (dedup by endpoint+column)
        rels = [r for r in rels if not any(_same_join(r, p, sg) for p in prev_rels)]
        # A declared key the model already has is kept as stored, so the copy built this run is
        # dropped: confirm the stored one instead, while it is still the engine's own unreviewed join.
        declared = [next((p for p in prev_rels if _same_join(d, p, sg)), d) for d in declared]
        declared = [d for d in declared if any(d is r for r in rels) or _left_for_the_data(d)]
    # Every join checked on the data first: its counts also settle the uniqueness checks below. A join
    # between two tables this run didn't read keeps the check stored for it (ACE-180).
    stored = _stored_join_checks(out) if refreshing else {}
    kept: list[tuple[Relationship, dict]] = []
    to_check: list[Relationship] = []
    for r in [*prev_rels, *rels]:
        key = _join_check_key(r, sg)
        if key in stored and r.review_state not in _UNSERVED and not _touches(r, built, read):
            kept.append((r, stored[key]))
        else:
            to_check.append(r)
    join_checks = _check_joins(dialect, runner, to_check, built, report, sg, checked, pp, declared)
    _confirm_declared(declared, checked, sg)
    if prev_rels:
        # After the merge, so a split join about to be replaced isn't also listed as relabelled.
        _recheck_engine_joins(dialect, runner, prev_rels, built, report, probe_budget, unread, sg, checked,
                              read=read)
    _suggest_data_unique(dialect, runner, rels, built, report, probe_budget, checked)
    if prev_rels:
        rels = list(prev_rels) + rels
    for r, c in join_checks:   # after the relabelling, so each carries the label it ends with
        report.join_checks.append({"join": _join_label(r, sg), "from_table": r.from_table, "to_table": r.to_table,
                                   "from_schema": r.from_schema, "to_schema": r.to_schema,
                                   "from_columns": c.fc, "to_columns": c.tc, "relationship": r.relationship,
                                   "declared": r.confidence == "confirmed", **c.evidence()})
    for r, entry in kept:
        report.join_checks.append({**entry, "join": _join_label(r, sg), "relationship": r.relationship,
                                   "declared": r.confidence == "confirmed"})
    # Placeholder values (#445), on the small and dimension tables this run read: a dimension is the
    # one side of a join, so this waits for the joins.
    _scan_placeholders(dialect, runner, [*built, *(per_area.values() if refreshing else ())], rels,
                       samples, reads, report, sg, fresh_personal=fresh_personal,
                       prior=set(existing) if refreshing else set())
    if report.read_column_by_column:
        report.notes.append(
            f"{len(report.read_column_by_column)} table(s) read one column at a time: the combined read of "
            f"their columns failed (first: {report.read_column_by_column[0]})")
    to_profile = [t for t in built if table_key(t.name, t.schema_name) in read_now
                  and t.review_state not in _UNSERVED]
    _progress(pp, f"profiling {len(to_profile)} tables…")
    step = max(1, len(to_profile) // 10)

    def profiled(k: int) -> None:
        if k % step == 0 or k == len(to_profile):
            _progress(pp, f"profiled {k}/{len(to_profile)} tables")

    # Personal in any copy of a table (two areas may each define it), or in this run's reading of a
    # refreshed one: a merged column keeps its stored flags, and one that now holds phone numbers is
    # personal even before anyone flags it.
    personal_cols: dict[tuple, set[str]] = {k: set(v) for k, v in fresh_personal.items()}
    for t in [*built, *(per_area.values() if refreshing else ())]:
        personal_cols.setdefault((t.schema_name, t.name), set()).update(
            c.name.lower() for c in t.columns if _never_read(c))

    def personal(t: Table, c: Column) -> bool:
        return _never_read(c) or c.name.lower() in personal_cols.get((t.schema_name, t.name), set())

    report.profile_tables = PF.profile_tables(dialect, runner, to_profile, personal, samples, done=profiled,
                                              watch=_watch(pp))
    _progress(pp, "join candidates: testing columns no join covers…")
    prior = _stored_candidates(out) if refreshing else {}
    tested = _tested_pairs(prior)
    _scan_join_candidates(dialect, runner, rels, built, report, sg, read=read,
                          offered_columns=_offered_columns(prior, read, tested), tested=tested, pp=pp)
    report.join_candidate_tested_now = len(report.join_candidate_tested)
    if refreshing:
        _merge_candidates(prior, report, read or set(), rels, built, sg, tested)
    _progress(pp, f"join candidates: {len(report.join_candidates)} found "
                  f"({report.join_candidate_probes} probe(s) this run)")
    # Every probe above swallows its own failure, which is right for one probe's bad statement and
    # wrong for a connection lost mid-build: the model would be written without its joins.
    watch.check()
    if refreshing:   # counted after the join merge and relabel, which are changes too
        report.notes.append(
            f"append: {len(report.new_tables)} new table(s), {len(report.changes)} changed, "
            f"{len(built)} total")
    report.table_count = len(built)
    report.relationship_count = len(rels)
    _progress(pp, f"done: {len(built)} tables, {len(rels)} joins written, "
                  f"{len(report.join_candidates)} join candidates found")
    # The flags came off only now: every read above (value lists, placeholders, the profile) still
    # treated the columns as personal, so no personal value reached the model.
    from . import build_settings
    if build_settings.warehouse_enforces_personal_data(artifacts_dir):
        _leave_personal_unflagged([*built, *(per_area.values() if refreshing else ())], prev, report)

    # 3b. now that joins are known, re-derive deep-table column_groups so FK (reference) columns
    # group under `references` instead of scattering through `misc` — references live on the
    # Relationship, not on the column, so the initial per-table grouping couldn't see them.
    if prev is not None and _areas_untouched(prev, out):
        # A batched first build: the areas so far are only the engine's proposal for earlier batches,
        # so propose again over the union, exactly as a one-shot build would.
        prev_for_areas: Optional[Datasource] = None
    else:
        prev_for_areas = prev
    if prev_for_areas is None:
        # Every table, as a one-shot build would: a later batch's join can reveal an FK column in a
        # table an earlier batch built, and nobody has curated the grouping yet.
        _regroup_columns_with_references(built, rels, sg)
        # 4. propose subject areas + cross-area edges
        areas, notes = build.propose_subject_areas(built, rels, conn_name, profile)
        report.notes.extend(notes)
        report.subject_areas = [a.name for a in areas]
        cross = build.extract_cross_area_relationships(areas, rels)

        storage = StorageConnection(
            name=conn_name,
            storage_type=dialect.name,
            storage_config={"profile": profile, "credentials_ref": "<artifacts_dir>/local/credentials"},
        )
        org = Datasource(
            datasource=profile,
            version=1,
            storage_connections=[storage],
            subject_areas=areas,
            cross_subject_area_relationships=cross,
        )
        if prev is not None:   # keep what the datasource already carries (description, ids, …)
            org = prev.model_copy(update={"subject_areas": areas, "cross_subject_area_relationships": cross})
    else:
        # Regroup only the tables this run created: an existing table's column groups are curation.
        _regroup_columns_with_references([t for t in built if (t.schema_name, t.name) in fresh_keys], rels, sg)
        org = _refresh_existing(prev, built, rels[len(prev_rels):], fresh_keys, profile, report, per_area)

    # 5. write (backing up any legacy model at the profile root). An append onto an existing model is
    # validated first: writing an invalid merge would replace a curated model with a broken one.
    if prev is not None and not dry_run:
        from . import validator as V
        unreadable = build.unloadable(org)
        if unreadable:
            report.notes.insert(0, "NOT WRITTEN: the merged model wouldn't load once written "
                                   f"({unreadable[0]}); the existing model is unchanged")
            dry_run = True
            report.dry_run = True
        elif not V.validate(org).ok:
            report.notes.insert(0, "NOT WRITTEN: the merged model doesn't validate; the existing model is unchanged")
            dry_run = True
            report.dry_run = True
    if out == artifacts_dir / profile and not dry_run:
        _backup_legacy_model(out)
    if prev is not None and prev_for_areas is None and not dry_run:
        _remove_moved_table_files(org, out)
    wr = build.write_tree(_without_unknown_sizes(org, report), out, dry_run=dry_run)
    report.files_written = wr.files_written
    report.files_unchanged = len(wr.files_unchanged)
    if not dry_run:
        write_join_candidates(out, report)
        write_profile(out, report, [t for sa in org.subject_areas for t in sa.tables_defined],
                      append=prev is not None)
    return org, report


def _retyped_end(retyped: dict[tuple, str], schema: Optional[str], table: str, column: Optional[str]) -> Optional[str]:
    """The retyped table (as `schema.table`) a join end names, or None. Schemas must agree where the
    join states one, so a change to `sales.orders.customer_id` leaves `archive.orders`' join alone."""
    if not column:
        return None
    if not schema and "." in table:
        schema, table = table.rsplit(".", 1)
    t, c = bare_name(table).lower(), column.lower()
    for (s, rt, rc), q in retyped.items():
        if rt == t and rc == c and (not schema or not s or s == schema.lower()):
            return q
    return None


def _same_join(a: Relationship, b: Relationship, dialect: Optional[str] = None) -> bool:
    """Whether two joins are the same edge, for de-duplicating an append. Both ends' tables (bare,
    whatever `schema.table` spelling was stored) and column pairs must match; schemas must agree where
    both joins state one — so `crm.products` isn't taken for `billing.products` — while a join
    stored without a schema (curation may omit it) still matches the catalog's copy of itself.
    An `on:` join compares by the column pairs it reads (`dialect` is the engine's sqlglot name),
    and by its text when it isn't plain column equalities."""
    return _same_tables(a, b) and _pair_set(a, dialect) == _pair_set(b, dialect)


def _same_tables(a: Relationship, b: Relationship) -> bool:
    """Whether two joins connect the same two tables. A schema embedded in the table name
    (`crm.shipments`) counts as stated, so it isn't matched to `billing.shipments`."""
    def same(x: tuple[str, str], y: tuple[str, str]) -> bool:
        return x[1] == y[1] and (not x[0] or not y[0] or x[0] == y[0])

    return (same(table_key(a.from_table, a.from_schema), table_key(b.from_table, b.from_schema))
            and same(table_key(a.to_table, a.to_schema), table_key(b.to_table, b.to_schema)))


def _pair_set(r: Relationship, dialect: Optional[str]) -> frozenset:
    pairs = _key_pairs(r, dialect)
    if pairs is None:
        return frozenset({on_text_key(r.on, dialect)})
    return frozenset((f.lower(), t.lower()) for f, t in pairs)



def _key_pairs(r: Relationship, dialect: Optional[str]) -> Optional[list[tuple[str, str]]]:
    from .runtime import join_key_pairs
    return join_key_pairs(r, dialect)


def _column_pairs(r: Relationship, dialect: Optional[str]) -> Optional[list[tuple[str, str]]]:
    """The columns a join is keyed on, passing over a fixed-value condition (`x.flag = 'Y'`)."""
    from .runtime import join_column_pairs
    return join_column_pairs(r, dialect)


def _sqlglot_name(dialect: D.Dialect) -> Optional[str]:
    """The sqlglot grammar for this engine's model text (an `on:` join), or None when unmapped."""
    from .sql_dialect import DialectUnresolved, sqlglot_dialect
    try:
        return sqlglot_dialect(dialect.name)
    except DialectUnresolved:
        return None


def _join_label(r: Relationship, dialect: Optional[str] = None) -> str:
    """How a refresh report names a join: `a.x -> b.y`, or every column of a composite one."""
    pairs = _key_pairs(r, dialect)
    if pairs is None:
        return f"{r.from_table} -> {r.to_table} ON {r.on}"
    return (f"{r.from_table}.({', '.join(f for f, _ in pairs)}) -> {r.to_table}.({', '.join(t for _, t in pairs)})"
            if len(pairs) > 1 else f"{r.from_table}.{pairs[0][0]} -> {r.to_table}.{pairs[0][1]}")


_MERGED_JOINS = "joins merged into one composite join (the database's foreign key spans all their columns)"
_UNMERGED_JOINS = "composite foreign key not applied"


def _merge_split_joins(
    fresh: list[Relationship], prev_rels: list[Relationship], report: IntrospectReport,
    dialect: Optional[str],
) -> tuple[set[int], list[Relationship]]:
    """On a refresh, a freshly read composite foreign key against the model's joins between the same
    two tables whose columns are part of it — the split joins an older build wrote, each of which
    repeats rows used alone. When the engine approved every one of them they go and the composite
    join replaces them; when a person signed off any of them nothing changes for that key and the
    composite join is not added. Both are listed in the refresh report. Returns the ids of the
    model's joins to drop and the fresh joins to keep."""
    dropped: set[int] = set()
    kept: list[Relationship] = []
    for c in fresh:
        pairs = _key_pairs(c, dialect) if c.on else None
        want = {(f.lower(), t.lower()) for f, t in pairs or []}
        # A join the catalog still declares on its own (a single-column FK beside the composite
        # one) is not a split of this key: it stays.
        covered = [p for p in prev_rels
                   if len(want) > 1 and id(p) not in dropped and _same_tables(c, p)
                   and (got := _pair_set(p, dialect)) and got < want
                   and not any(_same_join(p, f, dialect) for f in fresh)]
        if not covered:
            kept.append(c)
            continue
        where = f"{c.from_schema}.{c.from_table}" if c.from_schema else c.from_table
        key = " AND ".join(f for f, _ in pairs)
        people = [p for p in covered if not _engine_approved(p)]
        if people:
            why = ", ".join(sorted({_not_merged_reason(p) for p in people}))
            report.changes.setdefault(where, {}).setdefault(_UNMERGED_JOINS, []).append(
                f"{c.from_table} → {c.to_table} ({key}): not changed: {why}")
            continue
        parts = " + ".join(f"({', '.join(f for f, _ in _key_pairs(p, dialect) or [])})" for p in covered)
        report.changes.setdefault(where, {}).setdefault(_MERGED_JOINS, []).append(
            f"{c.from_table} → {c.to_table}: {parts} → {key}")
        dropped.update(id(p) for p in covered)
        kept.append(c)
    return dropped, kept


def _not_merged_reason(p: Relationship) -> str:
    # A stale join still carries the signer of the approval it lost, so say it was edited instead.
    if p.review_state == "stale":
        return "edited since its approval"
    return f"signed off by {p.signed_off_by}" if p.signed_off_by else "not approved by introspection"


def _without_joins(org: Datasource, dropped: set[int]) -> Datasource:
    """`org` without the joins whose ids are in `dropped`, every other object shared."""
    areas = [sa.model_copy(update={"relationships": [r for r in sa.relationships if id(r) not in dropped]})
             for sa in org.subject_areas]
    cross = [r for r in org.cross_subject_area_relationships if id(r) not in dropped]
    return org.model_copy(update={"subject_areas": areas, "cross_subject_area_relationships": cross})


def _qualified(t: Table) -> str:
    """How a refresh report names a table: `schema.table`, so two same-named tables stay apart."""
    return f"{t.schema_name}.{t.name}" if t.schema_name else t.name


def _remove_moved_table_files(org: Datasource, out: Path) -> None:
    """After areas are re-proposed, delete each area folder's table files for tables it no longer
    defines. `write_tree` writes the new files but never removes old ones, and the loader reads every
    file in a listed area's folder, so a table that moved would be defined in two areas."""
    for sa in org.subject_areas:
        tdir = out / "subject_areas" / sa.name / "tables"
        keep = {f"{t.name}.yaml" for t in sa.tables_defined}   # write_tree's own file name
        for f in tdir.glob("*.yaml") if tdir.exists() else []:
            if f.name not in keep:
                f.unlink()


def _refuse_sql_table(existing: dict[tuple, Table], fresh: Table) -> None:
    """Stop when the database now has a table or view named like a SQL-defined table in the model.
    Merging the two would mark the SQL table's computed columns stale and retype the rest."""
    for t in existing.values():
        if t.source_type == "sql" and t.name.lower() == fresh.name.lower():
            raise RuntimeError(
                f"the model's {t.name!r} is defined by SQL, and the database now has a table or view "
                "with the same name; rename one of them, or leave it out of this refresh")


def _refuse_ambiguous(existing: dict[tuple, Table], fresh: Table) -> None:
    """Stop when a bare name matches several tables in the model: never guess which one is meant,
    and never add a third, unqualified copy of it."""
    if fresh.schema_name is not None:
        return
    same = sorted(f"{s}.{n}" for (s, n) in existing if n.lower() == fresh.name.lower())
    if len(same) > 1:
        raise RuntimeError(f"{fresh.name!r} matches {len(same)} tables in the model ({', '.join(same)}); "
                           "name the one to refresh as schema.table")


def _existing_table(existing: dict[tuple, Table], fresh: Table) -> Optional[Table]:
    """The model's table `fresh` is a new reading of: by (schema, name), or — for a bare name such as
    `--tables customers` against a stored `main.customers` — by name alone when exactly one matches."""
    hit = existing.get((fresh.schema_name, fresh.name))
    if hit is not None:
        return hit
    same = [t for (s, n), t in existing.items() if n.lower() == fresh.name.lower()]
    return same[0] if len(same) == 1 and (fresh.schema_name is None or same[0].schema_name is None) else None


def _refs(refs: list) -> list:
    """Table references as a comparable set: the loader reads table files in name order, while an
    area's reference list keeps the order it was written in, so order alone says nothing."""
    return sorted((repr(sorted(r.model_dump().items())) for r in refs))


def _areas_untouched(prev: Datasource, root: Path) -> bool:
    """Whether every area is EXACTLY what the engine generates for its tables, field for field.

    Only then is it safe for a later batch of a first build to re-propose the areas over the union
    (a one-shot build would have). Any difference — a description someone wrote (even one starting
    like the generated text), a default time window, an entity or metric, a table reference or its
    exposed column groups changed or added — means a person or a spec shaped it, and it is kept."""
    if prev.cross_subject_area_entities or prev.cross_subject_area_metrics or not prev.storage_connections:
        return False
    # Saved examples live under their area's name, and any curation leaves a log or a description:
    # a batched first build has none of these until it finishes, so their presence means "curated".
    from .curate import has_model_curation
    if has_model_curation(root) or any((root / "prompt_examples").rglob("*.yaml")):
        return False
    if any(t.description or any(c.description for c in t.columns)
           for sa in prev.subject_areas for t in sa.tables_defined):
        return False
    conn = prev.storage_connections[0].name
    for sa in prev.subject_areas:
        generated = build.make_area(sa.name, sa.tables_defined, [], conn)
        if (sa.description != generated.description or sa.default_time_window is not None
                or sa.entities or sa.metrics
                or _refs(sa.tables) != _refs(generated.tables)):
            return False
    return True


def _merge_table(old: Table, fresh: Table, *, keys_read: bool = True,
                 repeat_read: bool = True) -> tuple[Table, dict[str, list[str]]]:
    """`old` with the structure `fresh` read from the database, and the curation kept.

    A column the database still has keeps every field but its type; a new one arrives as
    introspection built it; one the database no longer has stays, marked `stale`, so a description or
    sign-off is never silently lost and a person decides. `keys_read` False keeps `old`'s unique keys,
    since a failed read is not the database dropping them; `repeat_read` False likewise keeps a stored
    repeat caveat. Returns the merged table and what changed."""
    fresh_by = {c.name.lower(): c for c in fresh.columns}
    old_names = {c.name.lower() for c in old.columns}
    cols: list[Column] = []
    change: dict[str, list[str]] = {"added": [], "dropped": [], "retyped": []}
    for c in old.columns:
        f = fresh_by.get(c.name.lower())
        if f is None:
            if c.review_state not in ("stale", "rejected"):
                change["dropped"].append(c.name)
                c = c.model_copy(update={"review_state": "stale"})
        else:
            if c.review_state == "stale":   # the database has it again
                change.setdefault("restored", []).append(c.name)
                c = c.model_copy(update={"review_state": "approved"})
            if f.type != c.type:
                change["retyped"].append(f"{c.name}: {c.type} -> {f.type}")
                c = _retyped(c, f, change)
            if keys_read and f.collation != c.collation:
                # The database's, as the type is: nobody curates a collation, the engine enforces it.
                change.setdefault("collation", []).append(
                    f"{c.name}: {c.collation or 'default'} -> {f.collation or 'default'}")
                c = c.model_copy(update={"collation": f.collation})
        cols.append(c)
    added = [f for f in fresh.columns if f.name.lower() not in old_names]
    cols.extend(added)
    change["added"] = [f.name for f in added]
    groups = {k: list(v) for k, v in old.column_groups.items()}
    if groups:  # a deep table puts every column in a group, the new ones too
        for f in added:
            # Always a group the table already has: an area exposes groups by name, so a column put in
            # a group none of them lists would never be served.
            group = next((k for k, v in fresh.column_groups.items() if f.name in v), "misc")
            if group not in groups:
                group = "misc" if "misc" in groups else next(iter(groups))
            groups[group].append(f.name)
    cols, grain = _merged_key(old, fresh, cols, change)
    caveats = list(old.caveats)
    repeat = build.repeated_key(fresh)
    if repeat or repeat_read:
        # Measured now, so it replaces the stored one; a check that ran and found none removes it.
        caveats = [c for c in caveats if not build.is_repeat_caveat(c)]
    if repeat:
        # The key alone is no longer one row per record. A composite grain holding it (a record and
        # its stage) may still be, and is someone's statement: it stays.
        key = repeat[0].lower()
        caveats.append(build.repeat_caveat(*repeat))
        if [g.lower() for g in grain] == [key]:
            grain = []
        if [c.name.lower() for c in cols if c.primary_key] == [key]:
            cols = [c.model_copy(update={"primary_key": False}) if c.name.lower() == key else c for c in cols]
    restored_table = old.review_state == "stale"
    if restored_table:
        change.setdefault("table", []).append("back in the database")
    unique_keys = _merged_unique_keys(fresh if keys_read else old, cols, change)
    if unique_keys != old.unique_keys:
        change.setdefault("unique keys", []).append(
            "; ".join(", ".join(k) for k in unique_keys) or "(none)")
    update = {"columns": cols, "column_groups": groups, "grain": grain, "unique_keys": unique_keys,
              "caveats": caveats,
              "performance_hints": _merged_hints(old.performance_hints, fresh.performance_hints)}
    if restored_table:
        update["review_state"] = "approved"
    if not groups and len(cols) >= build.DEEP_TABLE_COLUMN_THRESHOLD:
        # It became deep: a deep table must group every column, the stale ones included.
        live = [c for c in cols if c.review_state != "stale"]
        groups = build.derive_column_groups(live) if live else {}
        stale = [c.name for c in cols if c.review_state == "stale"]
        if stale:
            groups.setdefault("misc", []).extend(stale)
        update["column_groups"] = groups
        update["column_group_descriptions"] = {**build.column_group_descriptions(groups), **old.column_group_descriptions}
    merged = old.model_copy(update=update)
    return merged, {k: v for k, v in change.items() if v}


_VALUE_SUSPECT_CAVEATS = frozenset(pii.VALUE_SUSPECT_CAVEATS)


def _personal_column(c: Column) -> bool:
    """Flagged sensitive, or its sampled values look personal."""
    return c.sensitive or bool(_VALUE_SUSPECT_CAVEATS & set(c.caveats))


def _personal_list(c: Column) -> bool:
    """`c`'s list keys are personal values themselves. Checked on the list, not only the sample:
    a declared list of digit-only phone numbers survives an empty or unreadable sample."""
    keys = list(c.choice_field or {})
    return (pii.value_list_blocked(c.name, keys) or any(pii.phone_key(c.name, c.type, v) for v in keys)
            or pii.value_suspect_caveat(c.name, c.type, keys) is not None)


def _clear_choice(c: Column) -> None:
    """Drop `c`'s value list and the caveats `_set_choice` wrote from it, which quote its values."""
    values = list(c.choice_field or {})
    quoting = {_lookalike_caveat(values), _case_insensitive_caveat(values),
               _case_insensitive_caveat(values, accents=True)}
    c.choice_field = None
    c.caveats = [k for k in c.caveats if k not in quoting]


def _drop_sample_findings(report: IntrospectReport, schema: Optional[str], table: str, kept: set[str]) -> None:
    """A refresh keeps an existing column as it was, so what the sample found on it was not applied.
    Matched like the merge matches columns: by schema and table, column case-insensitively."""
    gone = {(schema, table, c.lower()) for c in kept}
    keep: list[tuple[str, tuple]] = []
    for text, key in report.sample_findings:
        if key not in gone:
            keep.append((text, key))
            continue
        for lst in (report.suspected_columns, report.notes):
            if text in lst:
                lst.remove(text)  # one occurrence: another schema's same-named finding stays
    report.sample_findings = keep


def _merged_unique_keys(fresh: Table, cols: list[Column], change: dict) -> list[list[str]]:
    """`fresh`'s unique keys (the database's as it reports them now, or the stored ones when they
    couldn't be read), in the merged table's column spelling. A key on a dropped column is gone with it."""
    gone = {n.lower() for n in change["dropped"]}
    by_lower = {c.name.lower(): c.name for c in cols}
    return [[by_lower[k.lower()] for k in key] for key in fresh.unique_keys
            if all(k.lower() in by_lower and k.lower() not in gone for k in key)]


def _retyped(c: Column, f: Column, change: dict) -> Column:
    """Column `c` at the database's new type, with what was derived from the old type re-derived.

    The date encoding and timezone come from the new reading. The aggregation class follows only
    when the engine set it (it still equals the class the old type implies). A value list whose
    keys no longer fit is replaced by the new reading's, or cleared, and reported."""
    update: dict = {"type": f.type, "date_format": f.date_format, "timezone": f.timezone}
    if c.aggregation == build.classify_aggregation(c.name, c.type, is_key=c.primary_key):
        update["aggregation"] = f.aggregation
    if c.choice_field and c.choice_field != f.choice_field:
        update["choice_field"] = f.choice_field
        change.setdefault("values reset", []).append(c.name)
    return c.model_copy(update=update)


def _merged_hints(old, fresh):
    """Row-count hints from the new reading (a table grows); a curated filter list is kept.

    Kept even when empty once the table was already large: that is when the seed was offered, and an
    empty list then is the answer "it is narrowed through a joined table, not a column of its own",
    which re-seeding every date column would undo. Otherwise an empty list takes the fresh seed, so
    a table that has only now grown large gets one."""
    if fresh is None:
        return old
    if old is None:
        return fresh
    was_large = (old.estimated_row_count or 0) >= _LARGE_TABLE_ROWS
    return fresh.model_copy(update={
        "recommended_filters": (old.recommended_filters if old.recommended_filters or was_large
                                else fresh.recommended_filters),
        "indexes": fresh.indexes or old.indexes,
    })


def _merged_key(old: Table, fresh: Table, cols: list[Column], change: dict) -> tuple[list[Column], list[str]]:
    """The primary key and grain after a refresh.

    The database owns the key: when it reports one (`fresh.grain`, from the catalog or a uniqueness
    probe), every column's `primary_key` follows it. When it reports none — the probe is skipped on a
    very large table — nothing is known to have changed, and the old flags stay.

    The grain was the engine's when it equals the old key (introspection writes the key as the
    grain), and then it follows the new key too. Otherwise a person or a model spec stated it; it is
    kept, minus any column the database dropped, falling back to the new key if nothing is left."""
    gone = {n.lower() for n in change["dropped"]}
    old_key = sorted(c.name for c in old.columns if c.primary_key)
    new_key = sorted(fresh.grain)
    if new_key and [k.lower() for k in new_key] != [k.lower() for k in old_key]:
        change["key"] = [f"{', '.join(old_key) or '(none)'} -> {', '.join(new_key)}"]
        key = {k.lower() for k in new_key}
        cols = [c if c.primary_key == (c.name.lower() in key) else c.model_copy(update={"primary_key": c.name.lower() in key})
                for c in cols]
    engine_grain = sorted(g.lower() for g in old.grain) == sorted(k.lower() for k in old_key)
    if engine_grain and new_key:
        return cols, list(fresh.grain)
    kept = [g for g in old.grain if g.lower() not in gone]
    return cols, kept or list(fresh.grain)


def _refresh_existing(
    prev: Datasource,
    built: list[Table],
    new_rels: list[Relationship],
    fresh_keys: set[tuple],
    profile: str,
    report: IntrospectReport,
    per_area: Optional[dict[tuple, Table]] = None,
) -> Datasource:
    """The existing model with `built`'s merged tables in place, new tables placed, new joins added.

    Subject areas, their descriptions, entities and metrics, and every existing join stay as they are:
    re-proposing areas would undo the ones a person (or a model spec) defined (#437). A new table goes
    in the area named for its schema when there is one, else the only area, else a new area named
    for its schema, which the person can move in the model explorer."""
    by_key = {(t.schema_name, t.name): t for t in built}
    areas = []
    conn_name = prev.storage_connections[0].name  # the model's own, whatever this run would call it
    for sa in prev.subject_areas:
        tables = [(per_area or {}).get((sa.name, (t.schema_name, t.name)), by_key.get((t.schema_name, t.name), t))
                  for t in sa.tables_defined]
        areas.append(sa.model_copy(update={"tables_defined": tables}))
    names = {a.name: i for i, a in enumerate(areas)}

    def holds(i: int, t: Table) -> bool:   # one area can't hold two tables with the same bare name
        return any(x.name.lower() == t.name.lower() for x in areas[i].tables_defined)

    from .validator import SIZING_ERROR

    def room(i: int) -> bool:   # the validator refuses an area of more than SIZING_ERROR tables
        return len(areas[i].tables) < SIZING_ERROR

    for t in (t for t in built if (t.schema_name, t.name) in fresh_keys):
        key = build._area_key(t.schema_name) if t.schema_name else profile.lower()
        if key in names and not holds(names[key], t) and room(names[key]):
            i = names[key]
        elif len(areas) == 1 and not holds(0, t) and room(0):
            i = 0
        else:
            while key in names:
                key = f"{key}_"
            areas.append(build.make_area(key, [], [], conn_name))
            i = names[key] = len(areas) - 1
            report.notes.append(f"new subject area {key!r} for new tables — move them in /agami-model if they belong elsewhere")
        a = areas[i]
        areas[i] = a.model_copy(update={
            "tables_defined": [*a.tables_defined, t],
            "tables": [*a.tables, build.make_table_ref(conn_name, t)],
        })
    # New joins only: one inside an area goes there, one between two areas becomes a cross-area join.
    intra: set[int] = set()
    for i, a in enumerate(areas):
        keys = {(t.schema_name, t.name) for t in a.tables_defined}
        bare = {t.name for t in a.tables_defined}
        mine = [r for r in new_rels if build._rel_in_area(r, keys, bare)]
        if mine:
            areas[i] = a.model_copy(update={"relationships": [*a.relationships, *mine]})
            intra.update(id(r) for r in mine)
    between = [r for r in new_rels if id(r) not in intra]
    cross = [*prev.cross_subject_area_relationships, *build.extract_cross_area_relationships(areas, between)]
    report.subject_areas = [a.name for a in areas]
    return prev.model_copy(update={"subject_areas": areas, "cross_subject_area_relationships": cross})


def discover_inventory(
    profile: str,
    db_type: str,
    *,
    runner: Runner,
    tables: Optional[list[str]] = None,
    schemas: Optional[list[str]] = None,
    bigquery_region: str = "region-us",
    row_estimates: bool = False,
) -> dict:
    """Cheap first-pass discovery for the prune UI: every (schema, table) and its
    columns — and NOTHING expensive. No grain count-distincts, no FK-overlap probes,
    no row-count scans, no date sniffing. The user prunes the returned table list and
    the kept set then flows to `introspect(..., tables=<kept>)` for the full build.

    `schemas` (optional) restricts discovery to those schemas (the user's 1.3 schema
    pick) so a 50-schema warehouse isn't fully enumerated just to prune.
    `row_estimates` adds each table's `rows` from ONE catalog-statistics read where the dialect
    keeps them (the table picker shows it, #654); never a count, and a table, or a dialect, with
    no usable estimate simply has no `rows`.

    Returns a JSON-serializable inventory:
        {profile, db_type, schemas:[...], table_count, column_mode,
         tables:[{schema, table, columns:[{name, type}], rows?}, ...]}
    """
    dialect = D.get_dialect(db_type)
    if isinstance(dialect, D.BigQuery):
        dialect = D.BigQuery(region=bigquery_region)

    report = IntrospectReport(profile=profile, db_type=db_type, out_dir="", dry_run=True)
    runner = watch = _ConnectionWatch(runner)
    pairs = _discover_tables(dialect, runner, tables, report)
    watch.check()   # a dead connection reads as an empty catalog: say so, not "locked down"
    if schemas:
        keep = {s for s in schemas}
        pairs = [(s, t) for s, t in pairs if s in keep]
    if not pairs:
        raise RuntimeError(
            "no tables discovered. If the catalog is locked down, pass an explicit "
            "table allowlist (schema.table) so the prune view can describe them."
        )

    # One bulk catalog read for all columns where the dialect supports it (so a
    # 500-table DB is a single round-trip), else per-table.
    schemas = sorted({s for s, _ in pairs if s})
    cols_by_tt: dict[tuple[Optional[str], str], list[dict]] = {}
    used_bulk = False
    bulk_sql = dialect.sql_columns_bulk(schemas) if schemas else None
    if bulk_sql:
        rows = _try(runner, bulk_sql)
        if rows:
            used_bulk = True
            for r in rows:
                key = (r.get("table_schema"), r.get("table_name"))
                scale = r.get("numeric_scale")
                scale_i = int(scale) if scale not in (None, "", "NULL") else None
                ctype = dialect.map_type(r.get("data_type", ""), numeric_scale=scale_i)
                cols_by_tt.setdefault(key, []).append({"name": r["column_name"], "type": ctype})

    inv_tables: list[dict] = []
    column_mode = "catalog-bulk" if used_bulk else "per-table"
    for schema, table in pairs:
        cols = cols_by_tt.get((schema, table))
        if cols is None:
            # bulk missed this table (or no bulk support) → per-table catalog/probe read
            built, cmode = _columns(dialect, runner, schema, table)
            cols = [{"name": c.name, "type": c.type} for c in built]
            if not used_bulk:
                column_mode = cmode
        inv_tables.append({"schema": schema, "table": table, "columns": cols})
    watch.check()
    if row_estimates and schemas:
        _add_row_estimates(dialect, runner, schemas, inv_tables)

    return {
        "profile": profile,
        "db_type": db_type,
        "schemas": report.schemas or schemas,
        "table_count": len(inv_tables),
        "column_mode": column_mode,
        "tables": inv_tables,
    }


def _add_row_estimates(dialect: D.Dialect, runner: Runner, schemas: list[str],
                       tables: list[dict]) -> None:
    """Set `rows` on each table the catalog keeps a positive estimate for. A refused read, or a 0
    / -1 (an unanalysed table or a view on Postgres), leaves the size unknown rather than empty.
    Where the dialect has a second estimate read, it runs once, only when the first left some table
    unsized, and only fills those."""
    _apply_row_estimates(runner, dialect.sql_row_estimates_bulk(schemas), tables)
    if any("rows" not in t for t in tables):
        _apply_row_estimates(runner, dialect.sql_row_estimates_bulk_fallback(schemas),
                             [t for t in tables if "rows" not in t])


def _apply_row_estimates(runner: Runner, q: Optional[str], tables: list[dict]) -> None:
    rows = _try(runner, q) if q else None
    by_tt = {(r.get("table_schema"), r.get("table_name")): r.get("estimated_rows") for r in rows or []}
    for t in tables:
        try:
            n = int(float(by_tt.get((t["schema"], t["table"])) or 0))
        except (TypeError, ValueError):
            continue
        if n > 0:
            t["rows"] = n


# ---------------------------------------------------------------------------
# Steps
# ---------------------------------------------------------------------------


def _try(runner: Runner, sql: str) -> Optional[list[dict]]:
    try:
        return runner(sql)
    except Exception:
        return None


def _catalog_read(runner: Runner, sql: str) -> Optional[list[dict]]:
    """`_try` for discovery's own catalog reads, except that agami's guard refusing one is raised.

    A database error here means the catalog is locked down, and None sends discovery to its
    explicit-table-list advice. A refusal means agami blocked its own query, and read as None it
    reported "no tables discovered" for a warehouse the login could read (#668)."""
    try:
        return runner(sql)
    except ExecuteSqlFailure as e:
        if e.refusal_rule:
            raise RuntimeError(
                f"agami's SQL guard refused the catalog read that lists tables (rule: "
                f"{e.refusal_rule}), so none could be discovered. Refusal: {e}. To build anyway, "
                "pass an explicit table list (schema.table) so discovery skips the catalog."
            ) from e
        return None
    except Exception:
        return None


# Supabase (hosted Postgres) ships system schemas the user almost never wants modeled — and
# some hold secrets (vault, pgsodium). We detect Supabase by its signature schemas and drop
# the whole system set, so onboarding models only the user's app tables (e.g. public).
_SUPABASE_SYS_SCHEMAS = frozenset({
    "auth", "storage", "vault", "realtime", "_realtime", "extensions",
    "graphql", "graphql_public", "pgsodium", "pgsodium_masks", "pgbouncer",
    "supabase_functions", "supabase_migrations", "net", "cron", "pgtle",
    "_analytics", "_supavisor", "supabase_admin",
})
# Require several signature schemas together — a plain-Postgres DB with a lone `auth` or
# `storage` schema of its own is NOT Supabase and must not be filtered.
_SUPABASE_SIGNATURE = ("auth", "storage", "extensions", "realtime", "vault")


def _filter_supabase_system_schemas(schemas: list[str], report: IntrospectReport) -> list[str]:
    low = {s.lower() for s in schemas}
    if sum(sig in low for sig in _SUPABASE_SIGNATURE) < 3:
        return schemas  # not Supabase — leave every schema as-is
    kept = [s for s in schemas if s.lower() not in _SUPABASE_SYS_SCHEMAS]
    skipped = [s for s in schemas if s.lower() in _SUPABASE_SYS_SCHEMAS]
    if skipped:
        report.notes.append(
            "Supabase detected — skipped its system schemas (kept your app schemas): "
            + ", ".join(sorted(skipped)) + ". Pass an explicit --tables allowlist to include any."
        )
    return kept


def _discover_tables(
    dialect: D.Dialect, runner: Runner, allowlist: Optional[list[str]], report: IntrospectReport
) -> list[tuple[Optional[str], str]]:
    if allowlist:
        report.mode_per_capability["tables"] = "allowlist"
        out = []
        for item in allowlist:
            if "." in item:
                s, t = item.split(".", 1)
                out.append((s, t))
            else:
                out.append((None, item))
        if dialect.needs_schema and any(s is None for s, _ in out):
            out = _resolve_schemas(dialect, runner, out)
        return out

    # catalog mode: schemas -> tables
    schemas = _catalog_read(runner, dialect.sql_schemas())
    if schemas is not None:
        report.mode_per_capability["tables"] = "catalog"
        report.schemas = _filter_supabase_system_schemas(
            [r["schema_name"] for r in schemas], report)
        pairs: list[tuple[Optional[str], str]] = []
        for s in report.schemas:
            trows = _catalog_read(runner, dialect.sql_tables(s)) or []
            for r in trows:
                pairs.append((r.get("schema_name", s), r["table_name"]))
        return pairs

    report.mode_per_capability["tables"] = "unavailable"
    report.notes.append(
        "catalog table enumeration denied and no allowlist provided — cannot "
        "discover tables; re-run with an explicit table list."
    )
    return []


def _resolve_schemas(dialect: D.Dialect, runner: Runner,
                     pairs: list[tuple[Optional[str], str]]) -> list[tuple[Optional[str], str]]:
    """`pairs` with each bare table name given the one schema the catalog lists it in: exactly as
    written, else ignoring case (taking the catalog's spelling). Every catalog read but SQLite's names
    the schema, so a bare name left as it was would reach one as None (#693). A name no schema lists,
    or several do, is refused with the names, before anything is read."""
    rows = _catalog_read(runner, dialect.sql_schemas()) or []
    found: dict[str, list[tuple[str, str]]] = {}   # lower-cased table -> [(schema, table)]
    for sch in (r.get("schema_name") for r in rows):
        for r in _catalog_read(runner, dialect.sql_tables(sch)) or []:
            hit = (r.get("schema_name") or sch, r["table_name"])
            found.setdefault(hit[1].lower(), []).append(hit)
    out, refused = [], []
    for schema, table in pairs:
        if schema is not None:
            out.append((schema, table))
            continue
        same = found.get(table.lower(), [])
        exact = [h for h in same if h[1] == table]
        hits = exact or same
        if len(hits) == 1:
            out.append(hits[0])
        else:
            where = ", ".join(f"{s}.{t}" for s, t in hits)
            refused.append(f"{table} ({'in ' + where if hits else 'in no schema the catalog lists'})")
    if refused:
        raise TableSchemaUnknown(
            f"{len(refused)} table(s) given without a schema, and the catalog does not settle one: "
            + "; ".join(refused) + ". Name each as schema.table.")
    return out


def _read_tables(
    dialect: D.Dialect, runner: Runner, pairs: list[tuple], conn_name: str, report: IntrospectReport,
    budget: _CountBudget, reads: _ReadBudget, keys_unread: set, samples: dict,
    pp: Optional[Path] = None, repeats_unread: Optional[set] = None,
    check: Optional[Callable[[], None]] = None,
) -> list[Table]:
    """Read every table's columns, keys and sample, up to `PF.WORKERS` tables at once (#677: one at a
    time, a wide build spent 30 s to 3 min per view waiting on the warehouse).

    Each table is built against a report of its own, and those are folded into `report` in `pairs`
    order once all are read, so the model and the report come out the same whatever order the tables
    finish in. The two run-wide budgets are shared and locked: the counts' time budget, and the
    DISTINCT reads, which tables claim in `pairs` order (`_TableReads`). PF.WORKERS is 1 for a sign-in
    that may prompt, which reads one at a time. One table failing, or Ctrl-C, cancels the tables still
    queued; those already running finish their statements. `check` runs after each table: a
    connection failure fails every table alike, so it raises at the first and cancels the rest."""
    step = max(1, len(pairs) // 10)   # throttle the log to ~10 lines, not one per table
    turn = threading.Condition()
    next_up = [0]

    def one(order: int, pair: tuple) -> tuple[Table, IntrospectReport, set, dict, set]:
        schema, table = pair
        own = IntrospectReport(profile=report.profile, db_type=report.db_type, out_dir=report.out_dir,
                               dry_run=report.dry_run)
        own_unread: set = set()
        own_samples: dict = {}
        own_repeats: set = set()
        my_reads = _TableReads(reads, order, turn, next_up)
        try:
            with _waiting_on(pp, f"reading columns and keys of {table}"):
                t = _build_table(dialect, runner, schema, table, conn_name, own, budget, my_reads,
                                 own_unread, own_samples, own_repeats)
        finally:
            my_reads.release()
        return t, own, own_unread, own_samples, own_repeats

    pool = ThreadPoolExecutor(max_workers=max(1, PF.WORKERS))
    try:
        futures = [pool.submit(one, k, p) for k, p in enumerate(pairs)]
        for i, f in enumerate(as_completed(futures), 1):
            f.result()   # a table that failed stops the build now, not after every other table
            if check is not None:
                check()
            if i % step == 0 or i == len(pairs):
                _progress(pp, f"columns+grain {i}/{len(pairs)}")
        results = [f.result() for f in futures]
    except BaseException:
        pool.shutdown(wait=False, cancel_futures=True)
        raise
    pool.shutdown(wait=True)
    built: list[Table] = []
    for t, own, own_unread, own_samples, own_repeats in results:
        _fold_report(report, own)
        keys_unread |= own_unread
        samples.update(own_samples)
        if repeats_unread is not None:
            repeats_unread |= own_repeats
        built.append(t)
    return built


def _fold_report(into: IntrospectReport, part: IntrospectReport) -> None:
    """Add one table's findings to the run's report, as if the table had been built against it:
    lists and counts add up, the first table to set a capability's mode keeps it, a keyed entry is
    the latest table's."""
    for f in fields(part):
        mine, theirs = getattr(into, f.name), getattr(part, f.name)
        if isinstance(theirs, list):
            mine.extend(theirs)
        elif f.name == "mode_per_capability":
            for k, v in theirs.items():
                mine.setdefault(k, v)
        elif isinstance(theirs, dict):
            mine.update(theirs)
        elif isinstance(theirs, bool):
            setattr(into, f.name, mine or theirs)
        elif isinstance(theirs, int):
            setattr(into, f.name, mine + theirs)


def _build_table(
    dialect: D.Dialect, runner: Runner, schema: Optional[str], table: str,
    conn_name: str, report: IntrospectReport, budget: Optional[_CountBudget] = None,
    reads: "Optional[_ReadBudget | _TableReads]" = None, keys_unread: Optional[set] = None,
    samples: Optional[dict] = None, repeats_unread: Optional[set] = None,
) -> Table:
    if schema is None and dialect.needs_schema:
        # Discovery resolves bare names; one that still arrives here would reach a catalog read as None.
        raise TableSchemaUnknown(f"{table} reached a catalog read with no schema; name it as schema.table")
    # columns: catalog first, probe fallback
    probe_sample: list = []
    uncomparable: list[str] = []
    cols, mode = _columns(dialect, runner, schema, table, probe_sample=probe_sample, uncomparable=uncomparable)
    report.mode_per_capability.setdefault("columns", mode)
    if uncomparable:
        report.uncomparable[(schema, table)] = uncomparable

    # Estimate row count ONCE up front (a catalog stat — instant, zero scan). Reused for
    # the grain-probe size guard below AND for performance_hints, so we never fetch twice.
    # Called with exactly these arguments, so a patched stand-in that returns a plain int still fits.
    est = _estimate_rows(dialect, runner, schema, table, budget)
    size_kind = getattr(est, "kind", None)
    est_rows = None if est is None else int(est)
    if isinstance(est, _Counted):
        report.counted_sizes[_qualified_name(schema, table)] = (est_rows, size_kind)

    # grain: catalog PKs, else uniqueness probe (skipped on very large tables — see _grain)
    grain, gmode = _grain(dialect, runner, schema, table, cols, est_rows=est_rows, report=report)
    report.mode_per_capability.setdefault("grain", gmode)
    if gmode == "probe_skipped_large":
        report.notes.append(
            f"{table}: skipped grain probe ({_size_words(est_rows, size_kind)}; the probe stops at "
            f"{_GRAIN_PROBE_MAX_ROWS:,}) — left grain empty rather than full-scanning "
            f"each id column. A composite/absent grain is expected for a fact table this "
            f"size; set it by hand if you know the key."
        )
    checked = (None, 1.0) if grain else _repeat_check(dialect, runner, schema, table, cols, est_rows=est_rows)
    if checked is None and repeats_unread is not None:
        repeats_unread.add((schema, table))
    repeat = checked if checked and checked[1] > 1 else None
    if repeat:
        report.notes.append(f"{table}: {build.repeat_caveat(*repeat)}")
    unique_keys = _unique_keys(dialect, runner, schema, table, cols, grain, est_rows=est_rows, report=report)
    if unique_keys is None:
        # Unknown, not none: a refresh keeps the stored keys rather than read this as their removal.
        unique_keys = []
        if keys_unread is not None and cols:
            keys_unread.add((schema, table))
    # Read with the keys because a key is only as good as the comparison it was enforced under, and
    # an unread collation is kept from the last run the same way an unread key is.
    collations = _column_collations(dialect, runner, schema, table)
    if collations is None and keys_unread is not None and cols:
        keys_unread.add((schema, table))
    pk_set = set(grain)
    for c in cols:
        c.collation = (collations or {}).get(c.name.lower())
        c.primary_key = c.name in pk_set
        # column-intrinsic aggregation class (additive / averageable / dimension / unknown).
        # Keys are dimensions; the rest is a name+type heuristic the curator can refine.
        c.aggregation = build.classify_aggregation(c.name, c.type, is_key=c.primary_key)
        if build.detect_sensitive(table, c.name):
            c.sensitive = True
            report.sensitive_columns += 1

    # Value lists the catalog declares, on a table of any size; then one live sample (the probe's,
    # in probe mode) → date encoding/timezone, personal data, and value lists read from the data on
    # a small table.
    declared = _apply_declared_values(dialect, runner, schema, table, cols)
    sample = _enrich_from_sample(dialect, runner, schema, table, cols, est_rows=est_rows, reads=reads,
                                 skip=declared.rejected, nocase=declared.nocase, report=report,
                                 sample=probe_sample if mode == "probe" else None)
    if samples is not None and _placeholder_size_ok(sample, est_rows):
        samples[(schema, table)] = (sample, est_rows)  # kept for the placeholder scan, once joins are known
    for c in cols:
        if c.choice_field and (_personal_column(c) or _personal_list(c)):
            _clear_choice(c)  # its keys would be personal values written into the model

    column_groups = build.maybe_column_groups(cols)
    column_group_descriptions = build.column_group_descriptions(column_groups) if column_groups else {}
    if column_groups:
        report.deep_tables.append(table)

    perf = None
    if est_rows is not None:
        perf = PerformanceHints(
            estimated_row_count=est_rows,
            estimated_row_count_at=_NOW,  # so the receipt can show "estimated as of <date>"
        )

    # On a large table, seed `recommended_filters` with the date/time columns — the natural
    # way to narrow a scan, shown to the caller beside the table in `large_tables`. A seed, not a
    # decision: the report lists it so the person building the model keeps the column a question
    # would actually filter on. Real index / partition / clustering keys are layered in
    # per-dialect separately.
    if perf and (perf.estimated_row_count or 0) >= _LARGE_TABLE_ROWS:
        date_cols = [c.name for c in cols if c.type in ("date", "timestamp", "time")]
        if 1 <= len(date_cols) <= _MAX_DATE_FILTER_COLS:
            perf.recommended_filters = date_cols
        # Every large table, whatever the seed did: the question is which of its dates a question
        # means, and a table with more dates than the seed takes still has one.
        report.large_tables[table] = (perf.estimated_row_count, date_cols)

    return Table(
        name=table,
        schema=schema,
        storage_connection=conn_name,
        grain=grain,
        unique_keys=unique_keys,
        description="",  # LLM enrichment fills this in
        column_groups=column_groups,
        column_group_descriptions=column_group_descriptions,
        performance_hints=perf,
        caveats=[build.repeat_caveat(*repeat)] if repeat else [],
        columns=cols,
    )


# The bounds of the repeat check on a table above the grain probe's size guard: the records of a
# recent window of its first date column, or else this many rows.
_REPEAT_WINDOW_DAYS = 90
_REPEAT_SAMPLE_ROWS = 1_000_000
_VIEW_AFFIX = re.compile(r"^(v|vw|view)_|_(v|vw|view)$", re.IGNORECASE)


def _today() -> date:
    return date.today()


def _record_key(table: str, cols: list[Column]) -> Optional[str]:
    """The column that names the record a table is about: `id`, or the table's own name with `_id` /
    `_key` / `_number`. A view's `v_`/`_view` affix is dropped first. Never a column named for
    another record, which repeats by design: `customer_id` on `orders`, or `order_id` on
    `order_items`, where counting rows is right."""
    base = _VIEW_AFFIX.sub("", table.lower())
    stems = [base, base[:-1] if base.endswith("s") else base]
    wanted = ["id", "sys_id"] + [f"{s}_{x}" for s in stems if s for x in ("id", "key", "number")]
    by_lower = {c.name.lower(): c for c in cols if c.type in ("integer", "string")}
    return next((by_lower[w].name for w in wanted if w in by_lower), None)


def _repeat_check(
    dialect: D.Dialect, runner: Runner, schema: Optional[str], table: str, cols: list[Column],
    *, est_rows: Optional[int] = None,
) -> Optional[tuple[str, float]]:
    """(key, factor) from one aggregate statement, COUNT(*) against COUNT(DISTINCT key): a factor
    above 1 when the table holds each record on several rows, 1.0 when each record is one row. None
    when nothing was settled: no record key, a failed read, or nothing read.

    A table above the grain probe's guard is never read in full: a recent window of its first date
    column, else (or when the window is empty) a bounded sample. Both can understate the factor: the
    sample has no ORDER BY, so a record whose rows are scattered may have only some of them in it, and
    a window cuts off a record's rows dated before it. A window with any rows ends the check, however
    few. On BigQuery the LIMIT bounds the rows returned, not the bytes billed."""
    key = _record_key(table, cols)
    if key is None:
        return None
    q, k = dialect.qualified(schema, table), dialect.quote_ident(key)
    head = f"SELECT COUNT(*) AS total, COUNT(DISTINCT {k}) AS distinct_count FROM "
    statements = [head + q]
    if est_rows is not None and est_rows >= _GRAIN_PROBE_MAX_ROWS:
        dated = next((c.name for c in cols if c.type in ("date", "timestamp")), None)
        since = (_today() - timedelta(days=_REPEAT_WINDOW_DAYS)).isoformat()
        sample = head + f"({dialect.limited(f'SELECT {k} FROM {q}', _REPEAT_SAMPLE_ROWS)}) s"
        # The window misses when the data stopped before it; the sample then reads what there is.
        statements = ([f"{head}{q} WHERE {dialect.quote_ident(dated)} >= {dialect.date_literal(since)}"]
                      if dated else []) + [sample]
    for sql in statements:
        res = _try(runner, sql)
        try:
            total = int(float(res[0]["total"])) if res else 0
            distinct = int(float(res[0]["distinct_count"])) if res else 0
        except (KeyError, TypeError, ValueError):
            return None
        if total and distinct:
            return key, max(1.0, round(total / distinct, 1))
    return None


def _columns(
    dialect: D.Dialect, runner: Runner, schema: Optional[str], table: str,
    *, probe_sample: Optional[list] = None, uncomparable: Optional[list] = None,
) -> tuple[list[Column], str]:
    """The columns and how they were read. In probe mode the probe's sample rows are put in
    `probe_sample`, so enrichment reuses them instead of reading the table again. The columns of a type
    the engine cannot compare are put in `uncomparable`, so they are never read inside a combined read."""
    sql = dialect.sql_columns(schema, table)
    # `_try` answers None for a FAILED read and [] for a table with no columns. One failure is
    # retried: on a wide build over a VPN or tunnel a single dropped connection otherwise fell through
    # to the probe, failed again for the same reason, and the table was dropped from the model as
    # "no readable columns" — silently, and too late to recover once the model exists.
    rows = _try(runner, sql)
    if rows is None:
        rows = _try(runner, sql)
    if rows:
        cols: list[Column] = []
        for r in rows:
            scale = r.get("numeric_scale")
            scale_i = int(scale) if scale not in (None, "", "NULL") else None
            ctype = dialect.map_type(r.get("data_type", ""), numeric_scale=scale_i)
            cols.append(Column(name=r["column_name"], type=ctype, description=""))
            if uncomparable is not None and not dialect.comparable(r.get("data_type")):
                uncomparable.append(r["column_name"])
        return cols, "catalog"
    # probe: header for names, sample for types
    pcols, sample = _probe_columns(dialect, runner, schema, table)
    if probe_sample is not None:
        probe_sample.extend(sample)
    return pcols, "probe"


def _probe_columns(
    dialect: D.Dialect, runner: Runner, schema: Optional[str], table: str
) -> tuple[list[Column], list]:
    header = _try(runner, dialect.header_sql(schema, table)) or []
    names: list[str]
    if header and isinstance(header, list):
        # DictReader on a 0-row result yields no rows but we need the fieldnames;
        # the runner returns [] for 0 rows, so fall back to a sample for names too.
        names = list(header[0].keys()) if header else []
    else:
        names = []
    sample = _try(runner, dialect.sample_sql(schema, table, SAMPLE_ROWS)) or []
    if not names and sample:
        names = list(sample[0].keys())
    cols: list[Column] = []
    # Value lists come later, from `_enrich_from_sample`, as for a catalog-read table.
    for n in names:
        values = [row.get(n) for row in sample if row.get(n) not in (None, "")]
        cols.append(Column(name=n, type=_infer_value_type(values), description=""))
    return cols, sample


# The fallback counts run one table after another, each under the per-statement limit, so a catalog
# of hundreds of views could spend hours on them. One budget per run bounds the total; tables past
# it stay unknown, exactly as before the fallback existed.
_COUNT_BUDGET_S = 600.0


@dataclass
class _CountBudget:
    seconds_left: float
    skipped: int = 0
    # Tables are read a few at a time (`_read_tables`), so the budget is shared between workers.
    lock: threading.Lock = field(default_factory=threading.Lock, repr=False, compare=False)

    def start(self) -> bool:
        """Whether a count may run; counts the table as skipped when the time is used up."""
        with self.lock:
            if self.seconds_left <= 0:
                self.skipped += 1
                return False
            return True

    def spend(self, seconds: float) -> None:
        with self.lock:
            self.seconds_left -= seconds


@dataclass
class _ReadBudget:
    left: int
    skipped: int = 0
    lock: threading.Lock = field(default_factory=threading.Lock, repr=False, compare=False)

    def take(self) -> bool:
        """One DISTINCT read, if any are left; counts a skipped column when none are."""
        return self.claim(1) == 1

    def claim(self, n: int) -> int:
        """Up to `n` reads, as many as are left; the rest are counted as skipped columns."""
        with self.lock:
            got = max(0, min(n, self.left))
            self.left -= got
            self.skipped += n - got
            return got


class _TableReads:
    """One table's turn at the run's DISTINCT reads. Tables read side by side would otherwise race for
    the last reads when the cap runs out, and which columns got a value list would depend on which
    table got there first; here table k claims only after tables 0..k-1 have, as one at a time would."""

    def __init__(self, shared: _ReadBudget, order: int, turn: threading.Condition, next_up: list[int]) -> None:
        self.shared, self.order, self.turn, self.next_up = shared, order, turn, next_up
        self.done = False

    def claim(self, n: int) -> int:
        if self.done:
            return self.shared.claim(n)
        with self.turn:
            self.turn.wait_for(lambda: self.next_up[0] >= self.order)
        got = self.shared.claim(n)
        self.release()
        return got

    def take(self) -> bool:
        return self.claim(1) == 1

    def release(self) -> None:
        """Pass the turn on, claimed or not: a table that never reached its value lists, or failed,
        must not hold up the tables after it."""
        if self.done:
            return
        self.done = True
        with self.turn:
            self.next_up[0] = max(self.next_up[0], self.order + 1)
            self.turn.notify_all()


class _Counted(int):
    """A row count the build took itself because the catalog had none, with how it came out: `kind`
    is None for an exact count under the cap, `at_least` past it, `unknown` when the count failed.
    An int, so every caller (and a stand-in that returns a plain int) reads it as a size."""

    kind: Optional[str]

    def __new__(cls, rows: int, kind: Optional[str] = None) -> "_Counted":
        obj = super().__new__(cls, rows)
        obj.kind = kind
        return obj


def _estimate_rows(
    dialect: D.Dialect, runner: Runner, schema: Optional[str], table: str,
    budget: Optional[_CountBudget] = None,
) -> Optional[int]:
    """The table's row count: the catalog statistics (pg_class.reltuples, etc.) — instant, no scan —
    and, when the catalog has no usable figure, one count capped at `_SIZE_COUNT_CAP` rows (#451),
    returned as a `_Counted`.

    A view has no statistics on any engine: Redshift's `svv_table_info` lists only tables, and
    Postgres reports `reltuples` 0 or -1 (by version) for a view or a table it has never analysed. An
    exact count of a 100M-row view runs out of time, and an unknown size read as small to every cost
    guard (overlap, grain, key and value reads), so the biggest views got full scans. The capped count
    answers the only question a guard asks, under the cap or not; past the cap the size is the cap + 1,
    a lower bound, and a count that fails or that the run's count budget has no time left for reads as
    that too, never small. None when the dialect offers no estimate or no count at all (#459): such an
    object stays unsized, as before."""
    q = dialect.sql_row_estimate(schema, table)
    if not q:
        return None
    est = _rows_from(_try(runner, q))
    if est is not None and est > 0:
        return est
    if est is not None and est >= 0 and q == dialect.sql_row_count(schema, table):
        return est   # the estimate query was itself the exact count (no catalog statistics here)
    # The catalog's 0 is not taken either: an unanalysed table with rows would read as empty.
    count_q = dialect.sql_row_count_capped(schema, table, _SIZE_COUNT_CAP)
    if not count_q:
        return None
    rows: Optional[int] = None
    if budget is None or budget.start():
        started = time.monotonic()
        try:
            rows = _rows_from(_try(runner, count_q))
        finally:
            if budget is not None:
                budget.spend(time.monotonic() - started)
    if rows is None:
        return _Counted(_SIZE_COUNT_CAP + 1, "unknown")
    return _Counted(_SIZE_COUNT_CAP + 1, "at_least") if rows > _SIZE_COUNT_CAP else _Counted(rows)


def _without_unknown_sizes(org: Datasource, report: IntrospectReport) -> Datasource:
    """The model as written: a table whose capped count failed keeps no size. The build read it as
    large (`ROW_COUNT_CAP + 1`) so every guard stayed conservative, but a failed count says nothing
    about the size, and written it would show a small view as "at least 5,000,000 rows". A count past
    the cap is a real lower bound and is kept. No new key: the kind stays in this run's report."""
    unknown = {q.lower() for q, (_, kind) in report.counted_sizes.items() if kind == "unknown"}
    if not unknown:
        return org
    out = org.model_copy(deep=True)
    for sa in out.subject_areas:
        for t in sa.tables_defined:
            ph = t.performance_hints
            if (ph is not None and ph.estimated_row_count == _SIZE_COUNT_CAP + 1
                    and _qualified_name(t.schema_name, t.name).lower() in unknown):
                t.performance_hints = ph.model_copy(
                    update={"estimated_row_count": None, "estimated_row_count_at": None})
    return out


def _qualified_name(schema: Optional[str], table: str) -> str:
    return f"{schema}.{table}" if schema else table


def _size_words(rows: Optional[int], kind: Optional[str], *, about: bool = True) -> str:
    """A table's size as the report says it: `about 1,234 rows`, `at least 5,000,000 rows (counted
    up to the limit)`, or `size unknown` when even the capped count failed."""
    if kind == "unknown":
        return "size unknown (the count failed; treated as large)"
    if kind == "at_least":
        return f"at least {_SIZE_COUNT_CAP:,} rows (counted up to the limit)"
    return f"{'about ' if about else ''}{rows or 0:,} rows"


def _rows_from(rows: Optional[list[dict]]) -> Optional[int]:
    if not rows or rows[0].get("estimated_rows") in (None, ""):
        return None
    try:
        return int(float(rows[0]["estimated_rows"]))
    except (ValueError, TypeError):
        return None


def _grain(
    dialect: D.Dialect, runner: Runner, schema: Optional[str], table: str, cols: list[Column],
    *, est_rows: Optional[int] = None, report: Optional[IntrospectReport] = None,
) -> tuple[list[str], str]:
    pks = _try(runner, dialect.sql_primary_keys(schema, table))
    if pks:
        return [r["column_name"] for r in pks], "catalog"
    # Size guard: the probe below COUNT(DISTINCT)-scans the table once per candidate. On a
    # huge fact table with no catalog PK that's tens of minutes of scans yielding nothing —
    # so skip it above the threshold and report an empty grain (the correct answer here; the
    # real grain is composite, beyond a single-column probe). See _GRAIN_PROBE_MAX_ROWS.
    if est_rows is not None and est_rows >= _GRAIN_PROBE_MAX_ROWS:
        return [], "probe_skipped_large"
    # probe: a single id-ish column that is unique + non-null
    candidates = [c.name for c in cols if c.name.lower() == "id" or c.name.lower().endswith("_id")]
    candidates = candidates or [c.name for c in cols[:3]]
    # The first candidate alone, then the rest together: it is usually `id`, and unique, which ends it.
    def reads() -> Iterator[tuple[str, Optional[list[dict]]]]:
        yield from _count_reads(dialect, runner, schema, table, candidates[:1], report)
        yield from _count_reads(dialect, runner, schema, table, candidates[1:], report)

    for cand, res in reads():
        if not res:
            continue
        row = res[0]
        try:
            total = int(float(row.get("total", 0)))
            distinct = int(float(row.get("distinct_count", 0)))
            nulls = int(float(row.get("null_count", 0)))
        except (ValueError, TypeError):
            continue
        if total > 0 and distinct == total and nulls == 0:
            return [cand], "probe"
    return [], "probe"


def _unique_keys(
    dialect: D.Dialect, runner: Runner, schema: Optional[str], table: str, cols: list[Column],
    grain: list[str], *, est_rows: Optional[int] = None, report: Optional[IntrospectReport] = None,
) -> Optional[list[list[str]]]:
    """The table's unique keys other than its grain, in the column spelling `cols` uses, or None
    when a catalog read or a data check failed and the keys are unknown.

    Where the engine declares unique keys without enforcing them, a key is kept only when the data
    bears it out, the way an unenforced foreign key is confirmed by overlap: a single-column key
    whose non-null values are all distinct, on a table under the grain probe's size guard."""
    sql = dialect.sql_unique_keys(schema, table)
    if not sql:
        return []
    rows = _try(runner, sql)
    if rows is None:
        return None
    if not rows:
        return []
    by_lower = {c.name.lower(): c.name for c in cols}
    named: dict[str, list[str]] = {}
    for r in rows:
        name, col = r.get("constraint_name"), r.get("column_name")
        if name in (None, ""):
            continue
        # An expression part has no column name; "" keeps the whole key out, not a shortened one.
        named.setdefault(str(name), []).append(
            "" if col in (None, "") else by_lower.get(str(col).lower(), ""))
    grain_set = {g.lower() for g in grain}
    keys: list[list[str]] = []
    for key in named.values():
        if not all(key) or len(set(key)) != len(key):
            continue   # a column the table doesn't list (an expression, a hidden column)
        if {k.lower() for k in key} == grain_set or any(set(k) == set(key) for k in keys):
            continue
        keys.append(key)
    if dialect.unique_enforced:
        return keys
    if est_rows is not None and est_rows >= _GRAIN_PROBE_MAX_ROWS:
        return []
    kept = []
    singles = [key for key in keys if len(key) == 1]
    for key, (_, res) in zip(singles, _count_reads(dialect, runner, schema, table, [k[0] for k in singles], report)):
        if res is None:
            return None
        if _all_distinct(res) is not None:
            kept.append(key)
    return kept


def _row_cap() -> int:
    """The result row cap `execute_sql.py` applies (`AGAMI_SQL_MAX_ROWS`, 1000 when unset or unusable)."""
    raw = os.environ.get("AGAMI_SQL_MAX_ROWS", "").strip()
    return int(raw) if raw.isdecimal() and int(raw) > 0 else 1000


def _combined_size(rows_each: int) -> int:
    """How many columns a combined read takes: COMBINED_READ_COLUMNS, fewer where the row cap would
    refuse that many columns' rows (a refused statement costs a round trip and then reads them one by
    one anyway)."""
    if rows_each <= 1:
        return COMBINED_READ_COLUMNS
    return max(1, min(COMBINED_READ_COLUMNS, _row_cap() // rows_each))


def _read_column_by_column(report: Optional[IntrospectReport], table: str) -> None:
    if report is not None and table not in report.read_column_by_column:
        report.read_column_by_column.append(table)


def _combined(
    runner: Runner, sql: str, report: Optional[IntrospectReport], schema: Optional[str], table: str,
) -> Optional[list[dict]]:
    """A combined read's rows, or None when it failed. One that ran out of time marks the table, and
    the table's later reads go a column at a time without trying again: each would wait as long."""
    if report is not None and (schema, table) in report.combined_too_slow:
        return None
    try:
        return runner(sql)
    except Exception as exc:
        if report is not None and PF.too_slow(exc):
            report.combined_too_slow.append((schema, table))
        return None


def _per_column_reads(
    runner: Runner, schema: Optional[str], table: str, columns: list[str], rows_each: int,
    many: Callable[[list[int]], str], one: Callable[[int], str],
    split: Callable[[Optional[list[dict]], int], Optional[list]], report: Optional[IntrospectReport],
) -> list:
    """Each column's result (None for a failed read), in `columns` order, read several columns to a
    statement (`_combined_size`). `many` builds the combined statement for some of `columns`' positions,
    `one` a column's own read, and `split` cuts a combined result into the reads it holds, or answers
    None when it isn't one. A combined read that fails is read a column at a time, so one column of an
    odd type costs only that statement; a column the catalog types as one the engine cannot compare
    (`Dialect.comparable`) is read alone from the start."""
    alone = set((report.uncomparable.get((schema, table), ()) if report is not None else ()))
    out: list = [None] * len(columns)
    together = [i for i, c in enumerate(columns) if c not in alone]
    for i in (i for i, c in enumerate(columns) if c in alone):
        out[i] = _try(runner, one(i))
    size = _combined_size(rows_each)
    for k in range(0, len(together), size):
        chunk = together[k:k + size]
        got = None
        if len(chunk) > 1:
            got = split(_combined(runner, many(chunk), report, schema, table), len(chunk))
            if got is None:
                _read_column_by_column(report, table)
        for pos, i in enumerate(chunk):
            out[i] = got[pos] if got is not None else _try(runner, one(i))
    return out


def _count_reads(
    dialect: D.Dialect, runner: Runner, schema: Optional[str], table: str, columns: list[str],
    report: Optional[IntrospectReport] = None,
) -> list[tuple[str, Optional[list[dict]]]]:
    """Each column with its `count_distinct_sql` result (None for a failed read), as `_per_column_reads`."""
    got = _per_column_reads(
        runner, schema, table, columns, 1,
        lambda idx: dialect.count_distinct_many_sql(schema, table, [columns[i] for i in idx]),
        lambda i: dialect.count_distinct_sql(schema, table, columns[i]),
        lambda rows, n: None if (cut := _split_counts(rows, n)) is None else [[r] for r in cut], report)
    return list(zip(columns, got))


def _split_counts(rows: Optional[list[dict]], n: int) -> Optional[list[dict]]:
    """Each column's `count_distinct_sql` row out of a `count_distinct_many_sql` result, or None when
    the result is not one."""
    if not rows or len(rows) != 1:
        return None
    row = rows[0]
    try:
        total = int(float(row.get("total")))
        out = []
        for i in range(n):
            filled = int(float(row.get(f"filled{i}")))
            out.append({"total": total, "distinct_count": int(float(row.get(f"distinct_count{i}"))),
                        "null_count": total - filled})
    except (TypeError, ValueError):
        return None
    return out


def _value_reads(
    dialect: D.Dialect, runner: Runner, schema: Optional[str], table: str, columns: list[str], n: int,
    report: Optional[IntrospectReport] = None,
) -> list[Optional[list[dict]]]:
    """Each column's `distinct_sql` result (None for a failed read), as `_per_column_reads`."""
    return _per_column_reads(
        runner, schema, table, columns, n,
        lambda idx: dialect.distinct_many_sql(schema, table, [columns[i] for i in idx], n),
        lambda i: dialect.distinct_sql(schema, table, columns[i], n), _split_tagged, report)


def _split_tagged(
    rows: Optional[list[dict]], n: int, names: tuple[str, ...] = ("v",), shared: tuple[str, ...] = (),
) -> Optional[list[list[dict]]]:
    """Each arm's rows out of a tagged UNION ALL (`dialects.tagged_union`), in the order they came and
    keyed as its own read keys them; None when the result is not one (a failed read, a row with no tag
    or one out of range)."""
    if rows is None:
        return None
    out: list[list[dict]] = [[] for _ in range(n)]
    for r in rows:
        try:
            i = int(float(r.get("c")))
        except (TypeError, ValueError):
            return None
        if not 0 <= i < n:
            return None
        out[i].append({**{k: r.get(f"{k}{i}") for k in names}, **{k: r.get(k) for k in shared}})
    return out


def _placeholder_reads(
    dialect: D.Dialect, runner: Runner, schema: Optional[str], table: str, columns: list[Column],
    report: Optional[IntrospectReport] = None,
) -> list[Optional[list[dict]]]:
    """Each column's `placeholder_scan_sql` result (None for a failed read), as `_per_column_reads`."""
    return _per_column_reads(
        runner, schema, table, [c.name for c in columns], _PLACEHOLDER_TOP,
        lambda idx: dialect.placeholder_scan_many_sql(
            schema, table, [(columns[i].name, columns[i].type) for i in idx], _PLACEHOLDER_TOP),
        lambda i: dialect.placeholder_scan_sql(schema, table, columns[i].name, columns[i].type, _PLACEHOLDER_TOP),
        lambda rows, n: _split_tagged(rows, n, ("v", "lo", "hi"), ("n", "total")), report)


def _distinct_rows(
    dialect: D.Dialect, runner: Runner, schema: Optional[str], table: str, column: str,
) -> Optional[int]:
    """How many non-null rows `column` has when every one of their values is distinct, else None."""
    return _all_distinct(_try(runner, dialect.count_distinct_sql(schema, table, column)))


def _all_distinct(res: Optional[list[dict]]) -> Optional[int]:
    """`_distinct_rows` read off a probe's result rows."""
    if not res:
        return None
    try:
        total = int(float(res[0].get("total", 0)))
        distinct = int(float(res[0].get("distinct_count", 0)))
        nulls = int(float(res[0].get("null_count", 0)))
    except (ValueError, TypeError):
        return None
    filled = total - nulls
    return filled if filled > 0 and distinct == filled else None


def _endpoint(tables: list[Table], name: str, schema: Optional[str]) -> Optional[Table]:
    """The modelled table a join end names. `name` may embed its schema (`legacy.users`); a join
    that states a schema reads only that schema's table (or a schema-less one), never another's;
    a name two schemas share, written with none, reads neither."""
    want_schema, want = table_key(name, schema)
    cands = [t for t in tables if table_key(t.name, t.schema_name)[1] == want]
    if want_schema:
        cands = [t for t in cands if table_key(t.name, t.schema_name)[0] in (want_schema, "")]
    return cands[0] if len(cands) == 1 else None


@dataclass
class _ProbeBudget:
    """The uniqueness probes left for one run, shared by every pass that spends them."""
    left: int = _UNIQUE_PROBE_CAP
    noted: bool = False


def _suggest_data_unique(
    dialect: D.Dialect, runner: Runner, rels: list[Relationship], tables: list[Table],
    report: IntrospectReport, budget: Optional[_ProbeBudget] = None, checked: Optional[dict] = None,
) -> None:
    """Check each join's many side on the data when no key settles it, and flag a join whose
    values turn out unique for review. The label is left as it is: data that is unique today is not
    a promise, so a person confirms the join is one-to-one (#511). A join this run checked on the
    whole key already has the counts, so it costs no statement."""
    budget = budget if budget is not None else _ProbeBudget()
    for r in rels:
        hit = _many_side(r, tables)
        if hit is None:
            continue
        known = _unique_from_check(r, checked or {})
        if known is not False:
            if known is not None:
                _flag_one_to_one(r, hit[0], hit[1], known)
            continue
        if budget.left <= 0:
            if not budget.noted:
                budget.noted = True
                report.notes.append(
                    f"stopped checking joins' values for uniqueness after {_UNIQUE_PROBE_CAP} probes")
            return
        table, column = hit
        budget.left -= 1
        rows = _distinct_rows(dialect, runner, table.schema_name, table.name, column)
        if rows is not None:
            _flag_one_to_one(r, table, column, rows)


def _unique_from_check(r: Relationship, checked: dict) -> "int | None | bool":
    """What this run's data check of `r` says about its many side: the filled rows when every value is
    distinct, None when some repeat, or False when the check didn't read that side whole."""
    c = checked.get(_check_key(r.from_schema, r.from_table, [r.from_column], r.to_schema, r.to_table,
                               [r.to_column]))
    if c is None or not c.ran:
        return False
    if r.relationship == "many_to_one":   # the many side is the one the check starts from
        if c.read != "whole":
            return False
        return c.rows_keyed if 0 < c.rows_keyed == c.values else None
    if c.target_read != "whole":   # only the matched keys were looked up
        return False
    return c.to_rows if 0 < c.to_rows == c.to_keys else None


def _many_side(r: Relationship, tables: list[Table]) -> Optional[tuple[Table, str]]:
    """The table and column on the many side of a join whose one side is a key and whose many
    side no key settles, when it is small enough to check on the data."""
    if r.on or not (r.from_column and r.to_column) or r.relationship not in ("many_to_one", "one_to_many"):
        return None
    if _DATA_UNIQUE_NOTE in (r.description or ""):
        return None
    ft = _endpoint(tables, r.from_table, r.from_schema)
    tt = _endpoint(tables, r.to_table, r.to_schema)
    if ft is None or tt is None:
        return None
    one, many, col = (tt, ft, r.from_column) if r.relationship == "many_to_one" else (ft, tt, r.to_column)
    one_col = r.to_column if r.relationship == "many_to_one" else r.from_column
    if not one.unique_on([one_col]) or many.unique_on([col]):
        return None
    perf = many.performance_hints
    if perf is None or perf.estimated_row_count is None or _too_big_to_probe(many):
        return None   # a whole-table scan of a table of unknown size is not one to start blind
    return many, col


def _flag_one_to_one(r: Relationship, table: Table, column: str, rows: int) -> None:
    note = f"values of {table.name}.{column} unique on {rows:,} rows; {_DATA_UNIQUE_NOTE}"
    r.description = f"{r.description}; {note}" if r.description else note
    r.review_state = "unreviewed"
    r.signed_off_by = r.signed_off_at = r.signed_off_role = None


def _engine_approved(r: Relationship) -> bool:
    """A join introspection created and approved itself, which nobody has signed or edited since."""
    return (r.review_state == "approved" and r.signed_off_by == "agami_introspect"
            and r.signed_off_role == "system")


def _key_reason(t: Table, cols: list[str]) -> str:
    return "primary key" if [g.lower() for g in t.grain] == [c.lower() for c in cols] else "unique constraint"


def _recheck_engine_joins(
    dialect: D.Dialect, runner: Runner, rels: list[Relationship], tables: list[Table],
    report: IntrospectReport, budget: Optional[_ProbeBudget] = None,
    keys_unread: Optional[list[Table]] = None, sg: Optional[str] = None, checked: Optional[dict] = None,
    read: Optional[set[str]] = None,
) -> None:
    """On a refresh, label each join the engine approved itself from the database's keys as they
    are now, and list every one whose label that changes. A join a person signed off or edited is
    never touched, nor one on a table whose keys this run couldn't read (`keys_unread`), and one
    only the data says is one-to-one is flagged for review, not relabelled. A composite `on:` join
    is labelled from all its columns; one that isn't plain column equalities is left alone."""
    unread = {id(t) for t in keys_unread or []}
    for r in rels:
        pairs = _key_pairs(r, sg) if _engine_approved(r) else None
        if not pairs:
            continue
        fc, tc = [f for f, _ in pairs], [t for _, t in pairs]
        ft = _endpoint(tables, r.from_table, r.from_schema)
        tt = _endpoint(tables, r.to_table, r.to_schema)
        if ft is None or tt is None or id(ft) in unread or id(tt) in unread:
            continue
        card = build.infer_cardinality(ft, tt, fc, tc)
        if card == r.relationship:
            continue
        why = ", ".join(sorted({_key_reason(t, c) for t, c in ((ft, fc), (tt, tc))
                                if t.unique_on(c)})) or "no key on the join columns"
        label = (f"{r.from_table}.{r.from_column} → {r.to_table}.{r.to_column}"
                 if r.from_column else _join_label(r, sg))
        report.changes.setdefault(_qualified(ft), {}).setdefault(
            "joins corrected from the database's constraints", []).append(
            f"{label}: {r.relationship} → {card} ({why})")
        r.relationship = card
    # The relabelling above costs no statement; the uniqueness probes do, and a join between two
    # tables this run didn't read was probed when they were.
    engine = [r for r in rels if _engine_approved(r) and _touches(r, tables, read)]
    _suggest_data_unique(dialect, runner, engine, tables, report, budget, checked)
    for r in engine:
        if not _engine_approved(r):
            ft = _endpoint(tables, r.from_table, r.from_schema)
            report.changes.setdefault(_qualified(ft) if ft else r.from_table, {}).setdefault(
                "joins to review", []).append(
                f"{r.from_table}.{r.from_column} -> {r.to_table}.{r.to_column} (values unique; looks one-to-one)")


def _build_relationships(
    dialect: D.Dialect, runner: Runner, pairs: list[tuple[Optional[str], str]],
    tables: list[Table], report: IntrospectReport,
    pp: Optional[Path] = None, declared: Optional[list] = None,
    read: Optional[set[str]] = None, known: Sequence[Relationship] = (),
) -> list[Relationship]:
    """The model's joins. `declared` collects the declared keys an unenforcing engine leaves to be
    confirmed on the data, once every join has been checked. On an append, `read` (the tables this run
    read) and `known` (the joins the model has) keep the value probes to pairs not probed before."""
    # catalog FKs per schema
    schemas = {s for s, _ in pairs if s}
    catalog_fks: list[dict] = []
    catalog_ok = False
    if isinstance(dialect, D.SQLite):
        for _, t in pairs:
            rows = _try(runner, dialect.sql_foreign_keys_for_table(t))
            if rows is not None:
                catalog_ok = True
                catalog_fks.extend(rows)
    else:
        unpaired: list[str] = []
        for s in (schemas or {None}):
            rows = _try(runner, dialect.sql_foreign_keys(s)) if s else None
            fallback = dialect.sql_foreign_keys_unpaired(s) if s and rows is None else None
            if fallback:
                rows = _try(runner, fallback)
                if rows is not None:
                    unpaired.append(s)
                    rows = _single_column_fks(rows, report)
            if rows is not None:
                catalog_ok = True
                catalog_fks.extend(rows)
        if unpaired:
            report.notes.append(
                f"foreign keys in {', '.join(sorted(unpaired))} read with the older catalog query: this "
                "database's catalog has no column positions for them, so only single-column keys were kept")

    tables_by_name: dict[str, list[Table]] = {}
    for t in tables:
        tables_by_name.setdefault(t.name, []).append(t)

    rels: list[Relationship] = []
    outside_model = 0
    if catalog_ok and catalog_fks:
        report.mode_per_capability["relationships"] = "catalog"
        ungrouped = False
        for key_rows, grouped in _fk_groups(catalog_fks):
            fk = key_rows[0]
            ft, tt = fk.get("from_table"), fk.get("to_table")
            fc = [r.get("from_column") for r in key_rows]
            tc = [r.get("to_column") for r in key_rows]
            if not (ft and tt and all(fc) and all(tc)):
                continue
            # The catalog lists every FK in the schema, including ones to tables the prune step
            # dropped or to a schema not introspected; a join to a table the model lacks is unusable.
            if not (_in_model(ft, fk.get("from_schema"), tables_by_name)
                    and _in_model(tt, fk.get("to_schema"), tables_by_name)):
                outside_model += 1
                continue
            # Schema each endpoint lives in: the dialect's FK query supplies it on schema-ful
            # DBs (Postgres/MySQL); otherwise resolve it from the table list (same-schema first).
            from_schema = fk.get("from_schema") or _schema_of(ft, tables_by_name)
            to_schema = fk.get("to_schema") or _schema_of(tt, tables_by_name, prefer=from_schema, report=report)
            fobj = _pick_target(tables_by_name.get(ft, []), prefer=from_schema)
            tobj = _pick_target(tables_by_name.get(tt, []), prefer=to_schema)
            cross = bool(from_schema and to_schema and from_schema != to_schema)
            card = build.infer_cardinality(fobj, tobj, fc, tc)   # every column of a composite key
            confidence = "confirmed" if dialect.fk_enforced else "inferred"
            # A key whose rows came without a constraint name can't be told from separate keys,
            # and used alone each column of a composite one repeats rows: never trusted (#510).
            trusted = dialect.fk_enforced and grouped
            ungrouped = ungrouped or not grouped
            # trusted joins are sound structure -> auto-approve with a system sign-off (don't
            # flood the review queue); unconfirmed ones need a glance.
            # EXCEPTION: a join that spans two schemas is an architectural claim — the model now
            # reaches across namespaces — so surface it for review even when the FK is trusted.
            desc = ""
            if trusted and not cross:
                kw: dict = {"review_state": "approved", "signed_off_by": "agami_introspect",
                            "signed_off_role": "system", "signed_off_at": _NOW}
            else:
                kw = {"review_state": "unreviewed"}
            if not grouped:
                desc = _UNGROUPED_FK
            if cross:
                desc = f"crosses schemas: {from_schema} → {to_schema} (declared FK) — confirm it belongs in this model"
                report.notes.append(f"cross-schema relationship: {from_schema}.{ft} → {to_schema}.{tt} (declared FK)")
            ends = ({"from_column": fc[0], "to_column": tc[0]} if len(fc) == 1
                    else {"on": _composite_on(dialect, ft, fc, tt, tc)})
            rel = Relationship(
                from_table=ft, to_table=tt, **ends,
                from_schema=from_schema, to_schema=to_schema,
                relationship=card, join_type="LEFT", confidence=confidence, description=desc, **kw,
            )
            # Declared but not enforced (Redshift/Databricks/Trino): the catalog's FK is a
            # declaration, not a guarantee, so the run's check of every join confirms it on the data
            # (`_confirm_declared`), and one the data bears out is approved like an enforced key
            # instead of landing in the review queue. This is what keeps inheritance-heavy schemas
            # on an unenforcing warehouse from flooding review.
            if not dialect.fk_enforced and grouped and not cross and declared is not None:
                declared.append(rel)
            rels.append(rel)
        if ungrouped:
            report.notes.append(
                "the catalog didn't say which foreign-key columns belong to one key, so joins with "
                "several columns between the same two tables were kept apart and left for review")
        if outside_model:
            report.notes.append(
                f"skipped {outside_model} declared foreign key(s) to tables outside the model "
                "(pruned, or in a schema not introspected)")
    else:
        # probe: infer FKs from name+type match, confirm by value-overlap
        report.mode_per_capability["relationships"] = "probe"
        # Said out loud because an empty catalog cannot tell "no FKs declared" from "FKs this role
        # may not see" on every engine, and the inferred joins can bind the wrong parent.
        report.notes.append(
            "no declared foreign keys were visible in the catalog — relationships are inferred "
            "from column names and values; review them before relying on them")
        rels.extend(_probe_relationships(dialect, runner, tables, report, read=read, known=known))

    # Tier 2 — name-based reference promotion. A `<x>_id` column whose target table is
    # identifiable by name becomes an inferred/unreviewed join even WITHOUT value overlap
    # (which under-detects on sparse data). Conservative + type-checked, and `unreviewed` so
    # it's discoverable but never asserted as fact — the user signs it off (or it self-approves
    # through use). This is what lifts a sparse demo from ~9 joins toward the real graph.
    rels.extend(_promote_reference_fields(tables, rels, report, _sqlglot_name(dialect)))
    return rels


_UNGROUPED_FK = ("declared FK column; the catalog didn't say which columns form one key, so the key's "
                 "columns couldn't be grouped — if it spans several columns, join on all of them")


def _single_column_fks(rows: list[dict], report: IntrospectReport) -> list[dict]:
    """The older FK query's rows, one per single-column key. Its rows pair every column of a
    composite key with every referenced column, so nothing in them says which pairs are right: such
    a key is left out, with a note, rather than joined on a guess."""
    keys: dict[tuple, list[dict]] = {}
    for r in rows:
        name = r.get("constraint_name")
        # Without a name, every key between the same two tables may be one composite key.
        tail = (str(name),) if name is not None and str(name) != "" else (r.get("to_schema"), r.get("to_table"))
        keys.setdefault((r.get("from_schema"), r.get("from_table"), *tail), []).append(r)
    out: list[dict] = []
    for k, g in keys.items():
        label = f"{k[1]}.{k[2]}" if len(k) == 3 else f"{k[1]} → {k[3]}"
        # DuckDB's constraint_column_usage lists the key's own columns, not the ones it references.
        if any((r.get("from_schema"), r.get("from_table"), r.get("from_column"))
               == (r.get("to_schema"), r.get("to_table"), r.get("to_column")) for r in g):
            report.notes.append(f"foreign key {label} not read: the catalog names its own column as the "
                                "one it references")
        elif len({(r.get("from_column"), r.get("to_schema"), r.get("to_table"), r.get("to_column"))
                  for r in g}) == 1:
            out.append({**g[0], "key_ordinal": 1})
        elif len({r.get("from_column") for r in g}) > 1:
            report.notes.append(f"composite foreign key {label} not read: this database's catalog doesn't "
                                "say how its columns pair")
        else:
            report.notes.append(f"foreign key {label} not read: the catalog names more than one column it "
                                "references")
    return out


def _fk_groups(rows: list[dict]) -> list[tuple[list[dict], bool]]:
    """The catalog's FK rows as one entry per key, in catalog order: its rows in key order, and
    whether they could be grouped. A row carries its constraint's name and its column's position in
    the key; grouped by (from_schema, from_table, constraint_name), a key over several columns is one
    entry. A row with no constraint name stands alone, and is ungroupable when another such row
    joins the same two tables — it may be one column of a composite key."""
    def ordinal(r: dict) -> float:
        try:
            return float(r.get("key_ordinal"))
        except (TypeError, ValueError):
            return 0.0

    def tables(r: dict) -> tuple:
        return (r.get("from_schema"), r.get("from_table"), r.get("to_schema"), r.get("to_table"))

    entries: dict[tuple, list[dict]] = {}
    for i, r in enumerate(rows):
        name = r.get("constraint_name")
        named = name is not None and str(name) != ""
        entries.setdefault((r.get("from_schema"), r.get("from_table"), str(name)) if named else (i,), []).append(r)
    loose = [g[0] for k, g in entries.items() if len(k) == 1]
    per_pair: dict[tuple, int] = {}
    for r in loose:
        per_pair[tables(r)] = per_pair.get(tables(r), 0) + 1
    return [(sorted(g, key=ordinal), True) if len(k) > 1 else (g, per_pair[tables(g[0])] == 1)
            for k, g in entries.items()]


# Names written unquoted in a composite join: the spelling an unquoted name folds to on the engine.
_LOWER_IDENT = re.compile(r"[a-z_][a-z0-9_]*")
_UPPER_IDENT = re.compile(r"[A-Z_][A-Z0-9_]*")
_FOLDS_UPPER = {"Snowflake", "Oracle"}
_FOLDS_LOWER = {"PostgreSQL", "Redshift", "Trino"}


def _composite_on(dialect: D.Dialect, ft: str, fc: list[str], tt: str, tc: list[str]) -> str:
    """A composite key's join condition, `ft.a = tt.x AND ft.b = tt.y`, on bare table names (the
    receipt matches a written join to it by bare name). A name an unquoted spelling wouldn't reach
    on this engine, or a word it reserves (`order`), is quoted."""
    def q(name: str) -> str:
        plain = (bool(_UPPER_IDENT.fullmatch(name)) if dialect.name in _FOLDS_UPPER
                 else bool(_LOWER_IDENT.fullmatch(name)) if dialect.name in _FOLDS_LOWER
                 else bool(_LOWER_IDENT.fullmatch(name) or _UPPER_IDENT.fullmatch(name)))
        return name if plain and not dialect.reserves(name) else dialect.quote_ident(name)
    return " AND ".join(f"{q(ft)}.{q(f)} = {q(tt)}.{q(t)}" for f, t in zip(fc, tc))


def _regroup_columns_with_references(
    tables: list[Table], rels: list[Relationship], dialect: Optional[str] = None,
) -> None:
    """Re-derive column_groups (+ descriptions) for deep tables now that relationships exist, so
    each table's FK (FROM-side) columns land in the `references` group — every column of a composite
    key's `on:` join too. Mutates `tables` in place; a no-op for narrow tables (no groups) and tables
    with no outgoing column-keyed joins. Schema-aware so a same-named table in another schema doesn't
    borrow the wrong references."""
    ref_by_table: dict[tuple, set[str]] = {}
    for r in rels:
        for fc, _tc in _column_pairs(r, dialect) or []:   # an `on:` on an expression names no column
            ref_by_table.setdefault((r.from_schema, bare_name(r.from_table)), set()).add(fc)
    for t in tables:
        if not t.column_groups:   # only deep tables carry groups
            continue
        ref_cols = ref_by_table.get((t.schema_name, t.name)) or ref_by_table.get((None, t.name)) or set()
        if not ref_cols:
            continue
        t.column_groups = build.maybe_column_groups(t.columns, reference_columns=ref_cols)
        t.column_group_descriptions = build.column_group_descriptions(t.column_groups)


_REF_ID_RE = re.compile(r"^(.+?)_id$", re.IGNORECASE)

# Columns that are NEVER an enum to decode, regardless of cardinality: join keys / reference
# actors (`*_id`, `*_by` — usually GUID-valued FKs) and counts / quantities (`*_count`, `*_qty`,
# … — measures, not codes). General naming conventions, not vendor-specific. A low-cardinality
# `resolved_by` (few users) or `reopen_count` (0/1/2) would otherwise be mis-seeded as a choice.
_NOT_CHOICE_NAME_RE = re.compile(
    r"^(id|guid|uuid)$|_(id|guid|uuid|by|count|cnt|qty|quantity|seq|num|no)$", re.IGNORECASE)
# A value that looks like an identifier (32-hex ServiceNow sys_id, or a dashed UUID) — its column
# is a join key, never an enum. One such distinct value is enough to disqualify the whole column.
_GUID_VALUE_RE = re.compile(
    r"^[0-9a-f]{32}$|^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", re.IGNORECASE)


def _infer_reference_target(stem: str, by_name: dict, from_table: Table) -> Optional[Table]:
    """Find the table a `<stem>_id` column points at — by exact name, plural, or singular.
    Skips self-reference and prefers the from-table's own schema."""
    cands = (by_name.get(stem) or by_name.get(stem + "s") or by_name.get(stem + "es")
             or (by_name.get(stem[:-1]) if stem.endswith("s") else None) or [])
    cands = [t for t in cands if t.name != from_table.name]
    if not cands:
        return None
    same = [t for t in cands if t.schema_name == from_table.schema_name]
    return (same or cands)[0]


def _promote_reference_fields(
    tables: list[Table], existing: list[Relationship], report: IntrospectReport,
    dialect: Optional[str] = None,
) -> list[Relationship]:
    """Promote `<x>_id` reference columns to inferred/unreviewed joins when the target table is
    identifiable by name and key-type-compatible — never requiring value overlap. Conservative:
    target must exist, have a single-column grain, and a key whose type matches the ref column."""
    by_name: dict[str, list[Table]] = {}
    for t in tables:
        by_name.setdefault(t.name.lower(), []).append(t)
    # schema-aware key so a same-named table in another schema doesn't suppress promotion here; every
    # column of a composite key counts, or one of them would be promoted to a join of its own
    seen = {(r.from_schema, r.from_table, fc) for r in existing for fc, _tc in _column_pairs(r, dialect) or []}
    out: list[Relationship] = []
    for t in tables:
        grain = set(t.grain)
        for c in t.columns:
            mo = _REF_ID_RE.match(c.name)
            if not mo or c.primary_key or c.name in grain or (t.schema_name, t.name, c.name) in seen:
                continue
            target = _infer_reference_target(mo.group(1).lower(), by_name, t)
            if target is None or len(target.grain) != 1:
                continue
            to_col = target.grain[0]
            to_pk = next((tc for tc in target.columns if tc.name == to_col), None)
            if to_pk is not None and to_pk.type != c.type:   # key-type mismatch → not a real ref
                continue
            card = build.infer_cardinality(t, target, [c.name], [to_col])
            out.append(Relationship(
                from_table=t.name, from_column=c.name, to_table=target.name, to_column=to_col,
                from_schema=t.schema_name, to_schema=target.schema_name,
                relationship=card, join_type="LEFT", confidence="inferred", review_state="unreviewed",
                description=f"inferred reference: {c.name} → {target.name}.{to_col} "
                            "(name match; not overlap-verified — confirm)",
            ))
            seen.add((t.schema_name, t.name, c.name))
    if out:
        report.notes.append(
            f"promoted {len(out)} reference field(s) (<x>_id) to inferred joins — review on /agami-model")
    return out


def _schema_of(
    name: str, tables_by_name: dict[str, list[Table]],
    prefer: Optional[str] = None, report: Optional[IntrospectReport] = None,
) -> Optional[str]:
    """The schema a bare table name lives in. When the name exists in several schemas,
    prefer `prefer` (the other endpoint's schema) so a same-schema FK resolves correctly;
    otherwise pick deterministically and note the ambiguity for the user to disambiguate."""
    schemas = sorted({t.schema_name for t in tables_by_name.get(name, []) if t.schema_name})
    if len(schemas) == 1:
        return schemas[0]
    if len(schemas) > 1:
        if prefer and prefer in schemas:
            return prefer
        if report is not None:
            report.notes.append(
                f"ambiguous table name {name!r} across schemas {schemas} — picked {schemas[0]}; "
                "edit the relationship if it should point elsewhere")
        return schemas[0]
    return None


def _in_model(name: str, schema: Optional[str], tables_by_name: dict[str, list[Table]]) -> bool:
    """Whether a declared FK endpoint is a table being modelled. When either side carries no schema
    (SQLite, or a dialect whose FK query omits it) it matches on the bare name."""
    return any(not schema or not t.schema_name or t.schema_name == schema
               for t in tables_by_name.get(name, []))


def _pick_target(cands: list[Table], prefer: Optional[str]) -> Optional[Table]:
    """Choose the actual target Table for a probed join, preferring the from-table's own
    schema so a `users` in two schemas doesn't bind to the wrong one (the old bare-name dict
    silently kept whichever was inserted last)."""
    if not cands:
        return None
    if len(cands) == 1:
        return cands[0]
    for t in cands:
        if t.schema_name == prefer:
            return t
    return sorted(cands, key=lambda t: (t.schema_name or ""))[0]


def _probe_relationships(
    dialect: D.Dialect, runner: Runner, tables: list[Table], report: IntrospectReport,
    read: Optional[set[str]] = None, known: Sequence[Relationship] = (),
) -> list[Relationship]:
    """Joins inferred from names and confirmed by shared values. With `read` (an append), only pairs
    that touch a table this run read are probed, and a column an existing join already reads from,
    on a table this run didn't read, is left as it is: both were probed in the batch that read them."""
    sg = _sqlglot_name(dialect)
    covered = {(table_key(r.from_table, r.from_schema), fc.lower())
               for r in known for fc, _tc in _column_pairs(r, sg) or []}

    def skip(t: Table, c, tgt: Table) -> bool:
        if read is None or _qualified(t) in read:
            return False
        tk = table_key(t.name, t.schema_name)
        return (_qualified(tgt) not in read
                or bool({(tk, c.name.lower()), (("", tk[1]), c.name.lower())} & covered))

    tables_by_name: dict[str, list[Table]] = {}
    for t in tables:
        tables_by_name.setdefault(t.name, []).append(t)
    # candidate targets: names with a single-column grain; the key column is read off the Table
    # resolved schema-aware below, so a same-named table in another schema can't lend its key.
    targets = [name for name, ts in tables_by_name.items() if any(len(x.grain) == 1 for x in ts)]
    # Natural keys: a column named exactly like another table's single-column key (`cds_code` ->
    # schools.cds_code, `test_id` -> subjects.test_id). The `_id`-stem rule below never sees these,
    # and warehouses keyed on codes got no joins at all.
    key_targets: dict[str, list[str]] = {}
    for name, ts in tables_by_name.items():
        for x in ts:
            if len(x.grain) == 1:
                key_targets.setdefault(x.grain[0].lower(), []).append(name)
    rels: list[Relationship] = []

    def _add(t: Table, c, tgt_name: str, tgt: Table, how: str) -> None:
        cross = bool(t.schema_name and tgt.schema_name and t.schema_name != tgt.schema_name)
        desc = f"inferred by {how} + value-overlap probe"
        if cross:
            desc += f"; crosses schemas {t.schema_name} → {tgt.schema_name}"
            report.notes.append(
                f"cross-schema relationship: {t.schema_name}.{t.name} → {tgt.schema_name}.{tgt_name} (inferred)")
        rels.append(Relationship(
            from_table=t.name, from_column=c.name,
            to_table=tgt_name, to_column=tgt.grain[0],
            from_schema=t.schema_name, to_schema=tgt.schema_name,
            relationship=build.infer_cardinality(t, tgt, [c.name], [tgt.grain[0]]),
            join_type="LEFT", confidence="proposed", review_state="unreviewed",
            description=desc,
        ))

    for t in tables:
        for c in t.columns:
            low = c.name.lower()
            # A table's own single-column key is never a reference (every ServiceNow table has
            # `sys_id`), and a generic name (`id`, `code`) names too many keys to mean one of them.
            own_key = len(t.grain) == 1 and t.grain[0].lower() == low
            if low not in _GENERIC_KEY_NAMES and not own_key and low in key_targets:
                cands = []
                for tgt_name in sorted(set(key_targets[low])):
                    if tgt_name == t.name:
                        continue
                    tgt = _pick_target(tables_by_name.get(tgt_name, []), prefer=t.schema_name)
                    if tgt is None or len(tgt.grain) != 1 or tgt.grain[0].lower() != low or skip(t, c, tgt):
                        continue
                    shared = _overlap_count(dialect, runner, t, c.name, tgt, tgt.grain[0])
                    if shared >= _MIN_SHARED_KEY_VALUES:
                        cands.append((tgt_name, tgt, shared))
                chosen = _choose_key_target(low, cands)
                if chosen is not None:
                    _add(t, c, chosen[0], chosen[1], "same-name key match")
                    continue
                if len(cands) > 1:
                    report.notes.append(
                        f"no join proposed for {t.name}.{c.name}: its values match the key of "
                        + ", ".join(n for n, _, _ in cands) + " equally well; add the right one by hand")
                    continue
            if not low.endswith("_id") and low != "id":
                continue
            stem = low[:-3] if low.endswith("_id") else None
            # match a target table whose name resembles the stem
            for tgt_name in targets:
                if tgt_name == t.name:
                    continue
                tn = tgt_name.lower()
                if stem and (stem in tn or tn in stem or tn.rstrip("s") == stem.rstrip("s")):
                    tgt = _pick_target(tables_by_name.get(tgt_name, []), prefer=t.schema_name)
                    if tgt is None or len(tgt.grain) != 1 or skip(t, c, tgt):
                        continue
                    if _overlaps(dialect, runner, t, c.name, tgt, tgt.grain[0]):
                        _add(t, c, tgt_name, tgt, "name+type match")
                        break
    return rels


# Key names too common to say which table they point at: `code` on a fact table could be any code.
_GENERIC_KEY_NAMES = frozenset({
    "id", "code", "name", "key", "type", "value", "status", "kind", "category", "label", "number",
    "num", "no", "uuid", "guid", "sk", "pk", "date", "year", "month", "day", "level", "version",
    "description", "title", "flag", "state",
})
# A same-name key match needs more than one shared value: one shared value (a `0`, a `1`, an `N/A`)
# is chance, and it bound fact tables to whichever table happened to hold it.
_MIN_SHARED_KEY_VALUES = 2
_KEY_SUFFIXES = ("_code", "_id", "_key", "_no", "_number", "_num", "_cd")


def _singular(word: str) -> str:
    if word.endswith("ies"):
        return word[:-3] + "y"
    if word.endswith(("ses", "xes", "ches", "shes")):
        return word[:-2]
    return word[:-1] if word.endswith("s") and not word.endswith("ss") else word


def _choose_key_target(column: str, cands: list[tuple[str, Table, int]]) -> Optional[tuple[str, Table, int]]:
    """The one table a same-named key column points at, or None when the choice is a guess.

    In order: a table named like the column's stem (`region_code` -> `regions`); then, dropping
    extensions (`school_profile`, keyed on the same column as `schools` and named after it), the
    one left; then the one sharing the most sampled values. Catalog order never decides: it bound
    `scores.cds_code` to `school_profile`, which sorts before `schools`."""
    if len(cands) <= 1:
        return cands[0] if cands else None
    stem = column
    for suffix in _KEY_SUFFIXES:
        if stem.endswith(suffix) and len(stem) > len(suffix):
            stem = stem[: -len(suffix)]
            break
    named = [x for x in cands if _singular(x[0].lower()) == _singular(stem)]
    if len(named) == 1:
        return named[0]
    bases = {_singular(n.lower()) for n, _, _ in cands}
    roots = [x for x in cands
             if not any(x[0].lower().startswith(b + "_") for b in bases)]
    if len(roots) == 1:
        return roots[0]
    pool = roots or cands
    best = max(x[2] for x in pool)
    top = [x for x in pool if x[2] == best]
    return top[0] if len(top) == 1 else None


def _rows_of_table(t: Table) -> Optional[int]:
    perf = getattr(t, "performance_hints", None)
    return getattr(perf, "estimated_row_count", None) if perf else None


def _too_big_to_probe(t: Table) -> bool:
    """True when a table's estimated row count is above the overlap-probe guard — scanning it to
    confirm a join would crawl, so we skip the scan and leave the join unverified."""
    rows = _rows_of_table(t)
    return rows is not None and rows > _OVERLAP_PROBE_MAX_ROWS


def overlap_sql(dialect: D.Dialect, ft: Table, fc: str, tt: Table, tc: str,
                from_rows: Optional[int] = None, spread: bool = True) -> str:
    """The overlap probe as one statement: 50 sampled distinct values of `ft.fc`, counted against
    `tt.tc`. Split out of `_overlaps` so a caller that must not run SQL itself, the reconcile skill's
    join check, which hands every probe to the execution tier, emits exactly the probe introspection
    already trusts rather than a second spelling of it.

    The sample is bounded through `Dialect.limited`, so the 50-row cap now holds on TOP and FETCH
    engines too; it used to apply only where the row-limit keyword was `LIMIT`. `from_rows` draws the
    values from that many of `ft`'s rows instead of all of them: a DISTINCT over a table above the
    overlap guard reads every row before its LIMIT applies. `spread` samples them across the table where
    the engine can; off, they are its first rows."""
    fq_from = dialect.qualified(ft.schema_name, ft.name)
    fq_to = dialect.qualified(tt.schema_name, tt.name)
    col_f = dialect.quote_ident(fc)
    col_t = dialect.quote_ident(tc)
    if from_rows:
        rows, _ = dialect.sampled_rows(f"SELECT {col_f} FROM {fq_from}", from_rows,
                                       _rows_of_table(ft) if spread else None)
        fq_from = f"({rows}) rows_read"
    sample = dialect.limited(f"SELECT DISTINCT {col_f} AS v FROM {fq_from} WHERE {col_f} IS NOT NULL", 50)
    return (
        f"SELECT COUNT(*) AS matched FROM ({sample}) src "
        f"WHERE EXISTS (SELECT 1 FROM {fq_to} t WHERE t.{col_t} = src.v)"
    )


def dropped_rows_sql(dialect: D.Dialect, left: Table, lc: str, right: Table, rc: str) -> str:
    """How many rows of `left` an inner join to `right` on `left.lc = right.rc` leaves behind: the rows
    with no partner, a null key among them, counted over the whole table before any filter the
    statement wrote. Emitted for the reconcile skill's join check and never run here.

    Shaped as a correlated `NOT EXISTS` in WHERE beside an uncorrelated scalar subquery, the one
    form every supported engine runs: a correlated subquery inside `SUM(CASE WHEN EXISTS ...)` is
    refused by Snowflake and restricted on Oracle and BigQuery. Not sampled, because a sample gives
    a rate where a reader wants a count; the size guard bounds the cost instead."""
    fq_left = dialect.qualified(left.schema_name, left.name)
    fq_right = dialect.qualified(right.schema_name, right.name)
    col_l = dialect.quote_ident(lc)
    col_r = dialect.quote_ident(rc)
    return (
        f"SELECT (SELECT COUNT(*) FROM {fq_left}) AS total, COUNT(*) AS dropped FROM {fq_left} l "
        f"WHERE NOT EXISTS (SELECT 1 FROM {fq_right} r WHERE r.{col_r} = l.{col_l})"
    )


def _overlap_count(dialect: D.Dialect, runner: Runner, ft: Table, fc: str, tt: Table, tc: str) -> int:
    """How many of the sampled from-column values exist in the target key (0 when the probe fails).
    Over the overlap guard the values come from a bounded read of the table, the way a join check
    reads one (`profile.JOIN_SAMPLE_ROWS`); under it, from the whole table, as always."""
    bound = PF.JOIN_SAMPLE_ROWS if _too_big_to_probe(ft) else None
    res = _try(runner, overlap_sql(dialect, ft, fc, tt, tc, from_rows=bound))
    if res is None and bound:
        # A sampling clause some engines refuse on a view (Postgres's TABLESAMPLE): the first rows
        # instead, as a join check falls back, rather than lose a join the whole scan used to find.
        res = _try(runner, overlap_sql(dialect, ft, fc, tt, tc, from_rows=bound, spread=False))
    if not res:
        return 0
    try:
        return int(float(res[0].get("matched", 0)))
    except (ValueError, TypeError):
        return 0


def _overlaps(dialect: D.Dialect, runner: Runner, ft: Table, fc: str, tt: Table, tc: str) -> bool:
    """Sample from-column values and check they exist in the target key."""
    return _overlap_count(dialect, runner, ft, fc, tt, tc) > 0


def _single_keys(t: Table) -> list[str]:
    """The columns that are a key of `t` on their own: a one-column grain, then one-column unique keys."""
    keys = [t.grain[0]] if len(t.grain) == 1 else []
    return keys + [k[0] for k in t.unique_keys if len(k) == 1 and k[0] not in keys]


def _name_related(col: str, target: Table, key: str) -> bool:
    """The column is named for the key: the same name (other than a bare `id`), or `<stem>_id` with a
    stem the target table is named after, as the name-matched probe reads it."""
    c, k, tn = col.lower(), key.lower(), target.name.lower()
    if c == k and k != "id":
        return True
    stem = c[:-3] if c.endswith("_id") else None
    return bool(stem) and (stem in tn or tn in stem or tn.rstrip("s") == stem.rstrip("s"))


def _name_hint(col: str, target: Table) -> bool:
    """The column's first word starts the target's name (`cust_ref`, `customers`): probed earlier."""
    word = col.lower().split("_")[0]
    return len(word) >= 3 and target.name.lower().startswith(word)


# What may follow the table's word in a column that references it: `store_ref`, `cust_no`.
_REFERENCE_SUFFIXES = ("id", "ref", "key", "no", "num", "fk")


def _reference_like(col: str, target: Table, key: str) -> bool:
    """The column reads as a reference to `target`: its first word starts the table's name (as
    `_name_hint`) and is the whole name, or is followed by one reference word (`store`, `store_ref`,
    `cust_no`). `store_visits` and `seats_taken` are counts that start with the table's word.

    `<word>_code` counts only when the key is itself a code (`region_code` against `regions.code`):
    a code column matching an integer id (`status_code` against `statuses.id`) is a small number
    that matches by chance as often as a count does, so it is left out."""
    words = col.lower().split("_")
    if not _name_hint(col, target) or len(words) > 2:
        return False
    if len(words) == 1:
        return True
    if words[1] == "code":
        return "code" in key.lower()
    return words[1] in _REFERENCE_SUFFIXES


_UNSERVED = ("rejected", "stale")   # review states the loader never serves


def _own_key(t: Table, column: str) -> bool:
    """The column is the table's whole key on its own (its one-column grain)."""
    return len(t.grain) == 1 and t.grain[0].lower() == column.lower()


def _named_for(column: str, target: Table) -> bool:
    """The column's name, less a key suffix, names the target table: `customer_id` -> `customers`,
    `acct_no` -> `accounts` (an abbreviation: its letters in order, from the first)."""
    low = column.lower()
    stem = next((low[: -len(s)] for s in _KEY_SUFFIXES if low.endswith(s) and len(low) > len(s)), None)
    tn = target.name.lower()
    if not stem:
        return False
    if stem in tn or tn.rstrip("s") == stem.rstrip("s"):
        return True
    rest = iter(tn)
    return stem[0] == tn[0] and all(ch in rest for ch in stem)


def _names_table(column: str, target: Table) -> bool:
    """`_named_for`, or the same with the key suffix run on (`orderid` -> `orders`)."""
    low, tn = column.lower(), target.name.lower()
    if _named_for(column, target):
        return True
    stem = low[:-2] if low.endswith("id") and "_" not in low else ""
    return len(stem) >= 3 and _singular(tn) == stem


def _candidate_pairs(rels: list[Relationship], tables: list[Table], dialect: Optional[str],
                     read: Optional[set[str]] = None) -> Iterator[tuple[int, Table, Column, Table, str]]:
    """Every (priority, table, column, target, key) the wider scan tests: a column no join reads from,
    against another table's one-column key, when the name matches the key's or the type does. With
    `read` (an append), only pairs touching a table this run read: the rest were tested when theirs was.
    Yielded lazily in priority order (name matches first, then by name), so the scan draws only as
    many as it tests; listing the rest when the cap stops it costs no statement."""
    covered = {(table_key(r.from_table, r.from_schema), fc.lower())
               for r in rels for fc, _tc in _column_pairs(r, dialect) or []}
    served = sorted((t for t in tables if t.review_state not in _UNSERVED),
                    key=lambda t: (t.schema_name or "", t.name))
    keys = [(u, k, next((c for c in u.columns if c.name == k), None)) for u in served for k in _single_keys(u)]
    # A personal column is never probed at either end: the scan must not read personal data (#516).
    keys = sorted(((u, k, kc) for u, k, kc in keys
                   if kc is not None and kc.review_state not in _UNSERVED and kc.type in _KEY_TYPES
                   and not _personal_column(kc)),
                  key=lambda x: (x[0].schema_name or "", x[0].name, x[1]))
    # A name that is the key of several tables is each one's own key (a per-table record id), so on a
    # table whose key is unknown (too large for the uniqueness probe) that column is its key too, not
    # a reference: one batch spent its whole cap pairing such ids with each other (ACE-180).
    per_name: dict[str, int] = {}
    for u in served:
        if len(u.grain) == 1:
            per_name[u.grain[0].lower()] = per_name.get(u.grain[0].lower(), 0) + 1
    columns = []
    for t in served:
        tk = table_key(t.name, t.schema_name)
        lone_pk = sum(1 for c in t.columns if c.primary_key) == 1
        for c in sorted(t.columns, key=lambda c: c.name):
            if ((c.primary_key and lone_pk) or c.review_state in _UNSERVED or c.type not in _KEY_TYPES
                    or _personal_column(c)
                    or {(tk, c.name.lower()), (("", tk[1]), c.name.lower())} & covered):
                continue
            # A measure or a date matches any key of its type by chance; so does a coded column (a
            # value list) or a member of a composite key (`line_no`), which a name must back instead.
            measure = (c.aggregation in ("additive", "averageable") or c.date_format
                       or _looks_time_named(c.name) or _NOT_A_REFERENCE_RE.search(c.name))
            shared = len(t.grain) != 1 and per_name.get(c.name.lower(), 0) > 1
            # So does any whole number: sequential ids overlap by accident (one 52-table schema had
            # about 3,400 such pairs), so an integer needs its name, or the dictionary (#694), to back it.
            needs_name = bool(c.choice_field or c.primary_key or c.type == "integer")
            whole = c.type == "integer" and not (c.choice_field or c.primary_key)
            columns.append((t, c, measure, needs_name, _own_key(t, c.name), shared, whole))
    for level in (0, 1, 2):
        for t, c, measure, needs_name, own, shared, whole in columns:
            for u, k, kc in keys:
                # A table's own key never points at another table's own key: two record ids match
                # only by chance, and between same-named ids that is every pair of tables. A shared
                # name on a table of unknown key is a reference only when it names the target table.
                if u is t or (_own_key(u, k) and (own or (shared and not _named_for(c.name, u)))):
                    continue
                if read is not None and _qualified(t) not in read and _qualified(u) not in read:
                    continue
                if _name_related(c.name, u, k):
                    prio = 0
                elif kc.type == c.type and not measure:
                    prio = 1 if _name_hint(c.name, u) else 2
                else:
                    continue
                # A whole number's name backs it when it names the target table (`acct_no`,
                # `orderid`); one named for its role (`manager_id`) needs the dictionary.
                named = whole and prio == 2 and _names_table(c.name, u)
                if prio == level and not (needs_name and prio == 2 and not named):
                    yield prio, t, c, u, k


def _qualified_column(t: Table, column: str) -> str:
    return f"{t.schema_name}.{t.name}.{column}" if t.schema_name else f"{t.name}.{column}"


def _candidate(t: Table, c: Column, u: Table, k: str, check: PF.JoinCheck, found_by: str) -> dict:
    """One candidate as the report and join_candidates.json carry it: a ready `add` op, its evidence,
    and `recommend`, the answer its join card marks "(Recommended)" ("add" or "leave_out").
    The op's description says only how it was found: the counts change with every load, so they stay
    in the evidence and out of the model.

    The engine decides the recommendation, not the model: cards drawn without it took the first
    answer ("Add it") and joined a seat count to another table's ids. Adding is recommended only
    when the data clears the match bar and the column's name says it is a reference: named for the
    key, or the table's word plus at most one reference word (`_reference_like`). A match on the
    type alone, or a name that merely starts with the table's word (`store_visits`), is what small
    whole numbers do by chance. A join the dictionary states and the data bears out is recommended."""
    op = {"op": "add", "kind": "relationship", "from_table": t.name, "from_column": c.name,
          "to_table": u.name, "to_column": k,
          "relationship": build.infer_cardinality(t, u, [c.name], [k])}
    if t.schema_name:
        op["from_schema"] = t.schema_name
    if u.schema_name:
        op["to_schema"] = u.schema_name
    op["description"] = f"found by introspection: its values match {u.name}.{k}"
    evidence = {"found_by": found_by, **check.evidence()}
    if check.rate is not None:   # rows, like the rate: on a whole read `values` counts the distinct keys
        evidence.update(matched=check.rows_matched, sampled=check.rows_keyed)
    named = found_by in ("name", "dictionary") or (found_by == "type" and _reference_like(c.name, u, k))
    return {"id": f"{_qualified_column(t, c.name)}->{_qualified_column(u, k)}", "op": op,
            "evidence": evidence, "recommend": "add" if check.borne_out and named else "leave_out"}


def _scan_join_candidates(dialect: D.Dialect, runner: Runner, rels: list[Relationship],
                          tables: list[Table], report: IntrospectReport,
                          sqlglot_dialect: Optional[str] = None, read: Optional[set[str]] = None,
                          offered_columns: Optional[set[tuple]] = None,
                          tested: Optional[set[tuple]] = None,
                          pp: Optional[Path] = None) -> None:
    """Test columns no join covers against other tables' keys and report what the data bears out (#512).

    Nothing is written to the model: a candidate is listed in the report and join_candidates.json for
    a person to accept with one `sm curate` call. Every check is a bounded, read-only aggregate (the
    whole column on a table under the size guard, a sample above it), at most
    JOIN_CANDIDATE_PROBE_CAP per run, run several to a statement in priority order. On an append, only
    pairs touching a table this run read (`read`) are tested, and a column an earlier run already
    offered a join for (`offered_columns`), or a pair an unfinished scan already tested (`tested`), is
    not tested again."""
    # Its own count beside the uniqueness probes' `_ProbeBudget`, so neither cap eats into the other.
    left = JOIN_CANDIDATE_PROBE_CAP
    found: set[tuple] = set(offered_columns or ())   # columns offered: one join per column is enough
    offered: set[tuple] = set()   # (from, to) column pairs, so a pair isn't offered again reversed
    too_big: dict[str, set[str]] = {}   # why a pair wasn't tested -> the columns
    pairs = _candidate_pairs(rels, tables, sqlglot_dialect, read)
    # A column's further keys wait for the next round, tested before new pairs. Pairs come a column at
    # a time, so a round otherwise spent every check on one column's keys, most of them past the one
    # that bore it out: about one column settled per round, and on a 52-table schema an append past
    # the cap cleared two tables a run (#693).
    held: deque = deque()
    skip = tested or set()
    step = PF.CHECKS_PER_STATEMENT * PF.WORKERS
    while True:
        # One round of checks at a time, so a column offered in this round isn't checked again later.
        round_: list[tuple] = []
        in_round: set[tuple] = set()
        later: list[tuple] = []
        while len(round_) < step:
            item = held.popleft() if held else next(pairs, None)
            if item is None:
                break
            prio, t, c, u, k = item
            col, key = (t.schema_name, t.name, c.name), (u.schema_name, u.name, k)
            if col in found or (key, col) in offered or (col, key) in skip:
                continue
            why = PF.checkable(dialect, t, u, [c.name])
            if why:
                too_big.setdefault(why, set()).add(f"{_qualified(t)}.{c.name}")
                continue
            if col in in_round:
                later.append(item)
                continue
            if left <= 0:
                report.join_candidate_cap_hit = True
                report.notes.append(f"join candidates: stopped after {JOIN_CANDIDATE_PROBE_CAP} probes; "
                                    "columns past the cap were not tested")
                # The rest of the pairs cost no statement to list: name every table they start from.
                rest = chain(later, held, pairs)
                unchecked = {_qualified(t)} | {_qualified(t2) for _, t2, c2, u2, k2 in rest
                                               if (t2.schema_name, t2.name, c2.name) not in found
                                               and ((t2.schema_name, t2.name, c2.name),
                                                    (u2.schema_name, u2.name, k2)) not in skip
                                               and not PF.checkable(dialect, t2, u2, [c2.name])}
                report.join_candidate_unchecked = sorted(unchecked)
                break
            left -= 1
            in_round.add(col)
            round_.append((prio, t, c, u, col, key, PF.JoinCheck(t, [c.name], u, [k])))
        held.extendleft(reversed(later))
        if not round_:
            break
        PF.run_checks(dialect, runner, [r[-1] for r in round_], watch=_watch(pp))
        report.join_candidate_probes += len(round_)
        for prio, t, c, u, col, key, check in round_:
            if col in found:
                continue
            cand = _candidate(t, c, u, check.tc[0], check, "name" if prio == 0 else "type")
            if check.borne_out:
                found.add(col)
                offered.add((col, key))
                report.join_candidates.append(cand)
            elif prio == 0 or check.values_matched or check.rows_matched:
                # A type-only pair with no value in common is noise, not a near miss.
                report.join_candidates_low.append(cand)
            report.join_candidate_tested.add((col, key))
        if report.join_candidate_cap_hit:
            break
    for why, cols in too_big.items():
        report.notes.append(f"join candidates: {len(cols)} column(s) not tested ({why}): "
                            + ", ".join(sorted(cols)[:8]))


def _check_key(fs: Optional[str], ft: str, fc: list[str], ts: Optional[str], tt: str, tc: list[str]) -> tuple:
    return ((fs or "").lower(), ft.lower(), tuple(c.lower() for c in fc),
            (ts or "").lower(), tt.lower(), tuple(c.lower() for c in tc))


def _check_joins(dialect: D.Dialect, runner: Runner, rels: list[Relationship], tables: list[Table],
                 report: IntrospectReport, sg: Optional[str], checked: dict,
                 pp: Optional[Path] = None, first: Optional[list] = None) -> list[tuple[Relationship, PF.JoinCheck]]:
    """Check every join of the model on the data, at most `PF.JOIN_CHECK_CAP` per run; each join
    with its check, for `report.join_checks`. `first` (declared keys waiting to be confirmed) take
    the budget before the rest.

    Nothing about a join changes here: the figures are for the person reviewing the build and for
    the profile, and stay out of the model because they change with every load."""
    todo: list[tuple[Relationship, PF.JoinCheck]] = []
    skipped: dict[str, int] = {}
    capped = 0
    ahead = {id(r) for r in first or []}
    for r in sorted(rels, key=lambda r: id(r) not in ahead):
        if r.review_state in _UNSERVED:
            continue
        # The key columns alone: a join that also filters (`AND h.current_flag = 'Y'`) would be
        # checked against rows it never joins, so it is reported unchecked instead.
        pairs = _key_pairs(r, sg)
        if not pairs:
            if _column_pairs(r, sg):
                skipped["its join has a condition beyond its key columns"] = (
                    skipped.get("its join has a condition beyond its key columns", 0) + 1)
            continue
        fc, tc = [f for f, _ in pairs], [t for _, t in pairs]
        key = _check_key(r.from_schema, r.from_table, fc, r.to_schema, r.to_table, tc)
        if key in checked:
            todo.append((r, checked[key]))
            continue
        ft = _endpoint(tables, r.from_table, r.from_schema)
        tt = _endpoint(tables, r.to_table, r.to_schema)
        why = "a table it joins isn't in the model" if ft is None or tt is None else PF.checkable(dialect, ft, tt, fc)
        if why:
            skipped[why] = skipped.get(why, 0) + 1
            continue
        if len(checked) >= PF.JOIN_CHECK_CAP:
            capped += 1
            continue
        checked[key] = PF.JoinCheck(ft, fc, tt, tc, target_is_one=r.relationship in ("many_to_one", "one_to_one"))
        todo.append((r, checked[key]))
    fresh = [c for _, c in todo if not c.read]
    if fresh:
        _progress(pp, f"joins: checking {len(fresh)} on the data")
        PF.run_checks(dialect, runner, fresh, done=_counted(pp, "joins checked", len(fresh)),
                      watch=_watch(pp))
    for why, n in skipped.items():
        report.notes.append(f"{n} join(s) not checked on the data: {why}")
    if capped:
        report.notes.append(f"{capped} join(s) not checked on the data: capped at {PF.JOIN_CHECK_CAP} "
                            "checks per run; declared keys among them stay unreviewed for sign-off")
    return todo


def _left_for_the_data(r: Relationship) -> bool:
    """A stored join the engine left unreviewed for the data to confirm, untouched by a person since:
    nobody signed it, rejected it or wrote a description of their own."""
    return (r.review_state == "unreviewed" and r.signed_off_by is None and r.confidence == "inferred"
            and (not (r.description or "").strip() or _DATA_UNIQUE_NOTE in r.description))


def served_join_keys(org: Datasource, sg: Optional[str] = None) -> set[tuple]:
    """`_check_key` of every join the model serves, with both ends' tables and key columns served by
    some copy of the table: the joins a saved check may still be shown for."""
    tables: dict[tuple, set[str]] = {}
    for sa in org.subject_areas:
        for t in sa.tables_defined:
            if t.review_state not in _UNSERVED:
                tables.setdefault(((t.schema_name or "").lower(), t.name.lower()), set()).update(
                    c.name.lower() for c in t.columns if c.review_state not in _UNSERVED)
    rels = [r for sa in org.subject_areas for r in sa.relationships] + list(org.cross_subject_area_relationships)
    out = set()
    for r in rels:
        pairs = _key_pairs(r, sg)
        if r.review_state in _UNSERVED or not pairs:
            continue
        fc, tc = [f for f, _ in pairs], [t for _, t in pairs]
        key = _check_key(r.from_schema, r.from_table, fc, r.to_schema, r.to_table, tc)
        ends = (tables.get((key[0], key[1])), tables.get((key[3], key[4])))
        if ends[0] is not None and ends[1] is not None and set(key[2]) <= ends[0] and set(key[5]) <= ends[1]:
            out.add(key)
    return out


def _confirm_declared(declared: list[Relationship], checked: dict, sg: Optional[str]) -> None:
    """Approve the declared keys an unenforcing engine left for the data to confirm, where it did:
    at least `PF.JOIN_MIN_MATCH` of the rows read find their partner. The rest stay for review."""
    for r in declared:
        pairs = _key_pairs(r, sg) or []
        c = checked.get(_check_key(r.from_schema, r.from_table, [f for f, _ in pairs], r.to_schema,
                                   r.to_table, [t for _, t in pairs])) if pairs else None
        if c is not None and c.borne_out:
            r.confidence = "confirmed"
            r.review_state, r.signed_off_by, r.signed_off_role, r.signed_off_at = (
                "approved", "agami_introspect", "system", _NOW)
            r.description = "declared FK, confirmed on the data"


def _accept_command(out: str) -> str:
    return f"sm curate {out} --ops-file {Path(out) / '.introspect' / JOIN_CANDIDATES_FILE} --candidate <id>"


def _read_introspect_file(out: Path, name: str) -> dict:
    """A JSON file under `<model>/.introspect/`, or {} when it is missing or unreadable."""
    import json

    try:
        doc = json.loads((out / ".introspect" / name).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return doc if isinstance(doc, dict) else {}


def _join_check_key(r: Relationship, sg: Optional[str]) -> Optional[tuple]:
    pairs = _key_pairs(r, sg)
    if not pairs:
        return None
    return _check_key(r.from_schema, r.from_table, [f for f, _ in pairs], r.to_schema, r.to_table,
                      [t for _, t in pairs])


def _stored_join_checks(out: Path) -> dict[tuple, dict]:
    """The join checks the last run stored in profile.json that ran, by `_check_key`."""
    out_: dict[tuple, dict] = {}
    for e in _read_introspect_file(out, PROFILE_FILE).get("joins") or []:
        try:
            if e.get("read", "not_run") != "not_run":
                out_[_check_key(e.get("from_schema"), e["from_table"], e["from_columns"],
                                e.get("to_schema"), e["to_table"], e["to_columns"])] = e
        except (KeyError, TypeError, AttributeError):
            continue
    return out_


def _touches(r: Relationship, tables: list[Table], read: Optional[set[str]]) -> bool:
    """The join has an end on a table this run read (every join does when `read` is None). An end
    that names no single modelled table counts as read, so the join's own check decides about it."""
    if read is None:
        return True
    ends = (_endpoint(tables, r.from_table, r.from_schema), _endpoint(tables, r.to_table, r.to_schema))
    return any(t is None or _qualified(t) in read for t in ends)


def _stored_candidates(out: Path) -> dict:
    return _read_introspect_file(out, JOIN_CANDIDATES_FILE)


def _listed(doc: dict, name: str) -> list:
    v = doc.get(name)
    return v if isinstance(v, list) else []


def _op_tables(op: dict) -> set[str]:
    """The two tables a candidate's op joins, spelled as `_qualified` spells them."""
    return {f"{op.get(f'{e}_schema')}.{op.get(f'{e}_table')}" if op.get(f"{e}_schema") else str(op.get(f"{e}_table"))
            for e in ("from", "to")}


def _tested_pairs(doc: dict) -> set[tuple]:
    """The pairs a stored, unfinished scan tested, as `_scan_join_candidates` keys them. An entry
    that isn't six names is ignored, so a damaged file costs probes, never a run."""
    return {((p[0], p[1], p[2]), (p[3], p[4], p[5])) for p in _listed(doc, "tested_pairs")
            if isinstance(p, list) and len(p) == 6 and all(x is None or isinstance(x, str) for x in p)}


def _op_pair(op: dict) -> tuple:
    """A candidate's (column, key) pair, keyed the way `_scan_join_candidates` keys a tested pair."""
    return tuple((op.get(f"{e}_schema"), op.get(f"{e}_table"), op.get(f"{e}_column")) for e in ("from", "to"))


def _offered_columns(doc: dict, read: Optional[set[str]], tested: "set[tuple] | frozenset" = frozenset()) -> set[tuple]:
    """(schema, table, column) of each column a stored candidate offers a join from, except where
    the candidate touches a table this run read: its data may have changed, so it is tested again —
    unless an unfinished scan tested that pair (`tested`), whose result stands until the scan ends."""
    ops = [c.get("op") for c in _listed(doc, "candidates") if isinstance(c, dict)]
    return {(op.get("from_schema"), op.get("from_table"), op.get("from_column")) for op in ops
            if isinstance(op, dict) and not (read and _op_tables(op) & read and _op_pair(op) not in tested)}


def _merge_candidates(prior: dict, report: IntrospectReport, read: set[str], rels: list[Relationship],
                      tables: list[Table], sg: Optional[str], tested: "set[tuple] | frozenset" = frozenset()) -> None:
    """Fold the candidates earlier runs stored into this run's, so an append never loses one (ACE-180).

    One entry per id (its two columns); an offered candidate beats a near miss, and between two of a
    kind this run's evidence, read from the data as it is now, wins. A stored candidate is dropped
    when the model no longer serves an end of it, a join now reads from its column (it was accepted),
    or an end is a table this run read: that pair was tested again, and this run's result decides —
    unless an unfinished scan had tested it (`tested`), when the stored result stands. The tables a
    capped scan left untested stay listed until a run reads them again."""
    covered = {(table_key(r.from_table, r.from_schema), fc.lower())
               for r in rels for fc, _tc in _column_pairs(r, sg) or []}

    def live(c: dict) -> bool:
        op = c.get("op") if isinstance(c, dict) else None
        if not isinstance(op, dict) or "id" not in c or (_op_tables(op) & read and _op_pair(op) not in tested):
            return False
        for side in ("from", "to"):
            t = _endpoint(tables, op.get(f"{side}_table", ""), op.get(f"{side}_schema"))
            col = next((x for x in t.columns if x.name == op.get(f"{side}_column")), None) if t else None
            if (t is None or col is None or t.review_state in _UNSERVED or col.review_state in _UNSERVED
                    or _personal_column(col)):
                return False
        tk = table_key(op["from_table"], op.get("from_schema"))
        return not {(tk, op["from_column"].lower()), (("", tk[1]), op["from_column"].lower())} & covered

    # One per id: an offered candidate outranks a near miss, then this run's evidence a stored one.
    # A stored pair on a table this run read is dropped above, so the two seldom meet; a damaged file can.
    best: dict[str, tuple[int, int, dict]] = {}   # id -> (offered?, this run?, candidate)
    for now, offered, cands in ((0, 1, _listed(prior, "candidates")), (0, 0, _listed(prior, "low_overlap")),
                                (1, 1, report.join_candidates), (1, 0, report.join_candidates_low)):
        for c in cands or []:
            if now or live(c):
                rank = (offered, now)
                if c["id"] not in best or rank > best[c["id"]][:2]:
                    best[c["id"]] = (*rank, c)
    report.join_candidates = [c for o, _, c in best.values() if o]
    report.join_candidates_low = [c for o, _, c in best.values() if not o]
    kept = {t for t in _listed(prior, "unchecked_tables") if isinstance(t, str) and t not in read}
    report.join_candidate_unchecked = sorted(kept | set(report.join_candidate_unchecked))
    report.join_candidate_tested |= tested
    report.join_candidate_dictionary = {k: prior[k] for k in ("dictionary_notes", "dictionary_unresolved")
                                        if isinstance(prior.get(k), list)}


def write_join_candidates(out: Path, report: IntrospectReport) -> Optional[Path]:
    """Write the join candidates to `<model>/.introspect/join_candidates.json`: this run's, and on an
    append those earlier runs stored (`_merge_candidates`). Best-effort, like the progress log."""
    import json

    path = out / ".introspect" / JOIN_CANDIDATES_FILE
    doc = {
        "how_to_accept": _accept_command(str(out)),
        "probes": report.join_candidate_probes,
        "probe_cap": JOIN_CANDIDATE_PROBE_CAP,
        "cap_hit": report.join_candidate_cap_hit,
        "unchecked_tables": report.join_candidate_unchecked,
        "pairs_tested_this_run": report.join_candidate_tested_now,
        # Only while the scan is unfinished: once nothing is unchecked, the next refresh tests afresh.
        "tested_pairs": sorted(([*c, *k] for c, k in report.join_candidate_tested),
                               key=lambda p: [x or "" for x in p]) if report.join_candidate_unchecked else [],
        "candidates": report.join_candidates,
        "low_overlap": report.join_candidates_low,
        **report.join_candidate_dictionary,
    }
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(doc, indent=2) + "\n", encoding="utf-8")
    except OSError:
        return None
    return path


def write_profile(out: Path, report: IntrospectReport, model: list[Table], *, append: bool = False) -> Optional[Path]:
    """Write `<model>/.introspect/profile.json`: the column profile and the join checks (#448).

    The joins are this run's, every join of the model. On a batched build or a refresh (`append`) the
    tables are merged into the last run's file, so it ends with every table read; otherwise the file
    holds this run's tables only. Either way it is cut to what `model` serves now (`profile.scrub`):
    the file sits beside a model that may be committed, so a table taken out of the model, or a
    column now marked personal, leaves nothing behind. Best-effort, like the join candidates file.
    Shape: docs/format-spec.md, section 8."""
    import json

    path = out / ".introspect" / PROFILE_FILE
    tables: dict = {}
    if append:
        try:
            tables = json.loads(path.read_text(encoding="utf-8")).get("tables", {})
        except (OSError, ValueError, AttributeError):
            tables = {}
    tables.update(report.profile_tables)
    tables = PF.scrub(tables, model, lambda t, c: _never_read(c))
    doc = {"version": 1, "profiled_at": _NOW, "tables": dict(sorted(tables.items())),
           "joins": report.join_checks}
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(doc, indent=1, default=str) + "\n", encoding="utf-8")
    except OSError:
        return None
    return path


# ---------------------------------------------------------------------------
# Value-based inference (probe mode)
# ---------------------------------------------------------------------------

_INT_RE = re.compile(r"^[+-]?\d+$")
_FLOAT_RE = re.compile(r"^[+-]?(\d+\.\d*|\.\d+|\d+)([eE][+-]?\d+)?$")
_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_TS_RE = re.compile(r"^\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}")
_BOOL_VALUES = {"true", "false", "t", "f", "0", "1", "yes", "no"}


# Column names that suggest a date/time value (gates epoch/yyyymmdd detection so a
# random 10-digit id isn't mistaken for a Unix timestamp).
_DATE_NAME_RE = re.compile(
    r"(^|_)(date|time|datetime|timestamp|ts|epoch|created|updated|modified|deleted|"
    r"expir\w*|scheduled|started|ended|completed|occurred|dob|birth\w*)($|_)"
    r"|_at$|_on$|_dt$|_ts$|_time$|_date$", re.I)
_ISO_RE = re.compile(r"^\d{4}-\d{2}-\d{2}([ T]\d{2}:\d{2}(:\d{2})?)?")
_OFFSET_RE = re.compile(r"(Z|[+-]\d{2}:?\d{2})$")
_INT_ONLY_RE = re.compile(r"-?\d+$")
# (date_format, low, high) epoch ranges by scale — ~2001..2286 for seconds, ×1000 each step
_EPOCH_RANGES = (
    ("epoch_s", 1_000_000_000, 9_999_999_999),
    ("epoch_ms", 1_000_000_000_000, 9_999_999_999_999),
    ("epoch_us", 1_000_000_000_000_000, 9_999_999_999_999_999),
    ("epoch_ns", 1_000_000_000_000_000_000, 9_999_999_999_999_999_999),
)


def _looks_time_named(name: str) -> bool:
    return bool(_DATE_NAME_RE.search(name or ""))


# A whole value that is an ISO date or timestamp, nothing before or after it.
_STRICT_ISO_RE = re.compile(
    r"^(\d{4})-(\d{2})-(\d{2})(?:[ T](\d{2}):(\d{2})(?::(\d{2})(?:\.\d{1,9})?)?"
    r"(?:Z|[+-](\d{2}):?(\d{2}))?)?$")
# A text column whose name says nothing about dates is claimed only on this much evidence.
_ISO_TEXT_MIN_VALUES = 20


def _is_strict_iso(value: str) -> bool:
    m = _STRICT_ISO_RE.match(value)
    if not m:
        return False
    y, mo, d, hh, mi, ss, oh, om = m.groups()
    try:
        date(int(y), int(mo), int(d))
    except ValueError:
        return False  # 2024-13-45 has the shape but is no date
    if oh is not None and (int(oh) > 23 or int(om) > 59):
        return False  # +25:00 / +05:99 is no UTC offset
    return hh is None or (int(hh) < 24 and int(mi) < 60 and (ss is None or int(ss) < 60))


def _sniff_iso_text(values: list) -> tuple[Optional[str], Optional[str]]:
    """(date_format, timezone) for a text column whose name is not date-like: iso8601 only when
    at least _ISO_TEXT_MIN_VALUES sampled values are present and every one is a real ISO date or
    timestamp. Without the name to go on, a single version string or note rules the column out."""
    vals = [str(v).strip() for v in values if v not in (None, "")]
    if len(vals) < _ISO_TEXT_MIN_VALUES or not all(_is_strict_iso(v) for v in vals):
        return (None, None)
    return ("iso8601", "offset-aware" if any(_OFFSET_RE.search(v) for v in vals) else None)


def _sniff_date(name: str, ctype: str, values: list) -> tuple[Optional[str], Optional[str]]:
    """Sniff a column's date storage encoding + timezone from sample values, returning
    (date_format, timezone). Conservative — an encoded date (epoch/yyyymmdd/iso) is only
    claimed for a time-named column whose sample values all fit the shape:
      - native date/timestamp/time → date_format None (DB returns it readable); tz only
        if the sample carries an offset;
      - integer epoch in a plausible range (time-named) → epoch_s/ms/us/ns, tz UTC;
      - integer 20240115 (time-named) → yyyymmdd;
      - ISO-8601 strings (time-named) → iso8601, tz offset-aware if an offset is present.
    """
    vals = [str(v).strip() for v in values if v not in (None, "")][:50]
    if not vals:
        return (None, None)
    if ctype in ("date", "timestamp", "time"):
        if ctype == "timestamp" and any(_OFFSET_RE.search(v) for v in vals):
            return (None, "offset-aware")
        return (None, None)
    if not _looks_time_named(name):
        return (None, None)
    if all(_INT_ONLY_RE.match(v) for v in vals):
        ints = [int(v) for v in vals]
        if all(19000101 <= i <= 29991231 and 1 <= (i // 100) % 100 <= 12 and 1 <= i % 100 <= 31
               for i in ints):
            return ("yyyymmdd", None)
        for fmt, lo, hi in _EPOCH_RANGES:
            if all(lo <= i <= hi for i in ints):
                return (fmt, "UTC")
        return (None, None)
    if all(_ISO_RE.match(v) for v in vals):
        tz = "offset-aware" if any(_OFFSET_RE.search(v) for v in vals) else None
        return ("iso8601", tz)
    return (None, None)


# A value list read from the data is a DISTINCT over the whole column, so it is complete; it is
# still read only on a table small enough for that to be cheap: the sample was the whole table, or
# the catalog says the table is small.
_CHOICE_FULL_TABLE_MAX_ROWS = SAMPLE_ROWS * 20


def _sample_covers_values(sample: list, est_rows: Optional[int]) -> bool:
    if len(sample) < SAMPLE_ROWS:
        return True  # the engine returned every row
    # a negative estimate (a view or a table never analyzed reports -1) is unknown, not small
    return est_rows is not None and 0 <= est_rows <= _CHOICE_FULL_TABLE_MAX_ROWS


def _enrich_from_sample(
    dialect: D.Dialect, runner: Runner, schema: Optional[str], table: str, cols: list[Column],
    *, est_rows: Optional[int] = None, reads: "Optional[_ReadBudget | _TableReads]" = None,
    skip: frozenset[str] | set[str] = frozenset(), nocase: frozenset[str] | set[str] = frozenset(),
    report: Optional[IntrospectReport] = None, sample: Optional[list] = None,
) -> list:
    """ONE live sample → (a) date_format/timezone on date-candidate columns, and
    (b) on a small table, a `choice_field` skeleton `{value: ""}` on low-cardinality CODED columns
    the catalog declared nothing for (the LLM enrichment fills the labels), read with one bounded
    DISTINCT per column, several columns to a statement (`_value_reads`) — without it, a catalog
    DB's coded columns (e.g. a ServiceNow integer `severity`) never get an enum skeleton, so the decode can only ever live in prose. `skip` names
    (lowercased) the columns whose declared list was rejected: they get no list at all."""
    date_cands = [c for c in cols if c.type in ("date", "timestamp", "time")
                  or (c.type in ("integer", "decimal", "string") and _looks_time_named(c.name))]
    iso_text_cands = [c for c in cols if c.type == "string" and not _looks_time_named(c.name)]
    choice_cands = [c for c in cols if _data_choice_candidate(c) and c.name.lower() not in skip]
    # An integer column too: phone numbers stored as digits (and probe mode types digit text so).
    pii_cands = [c for c in cols if c.type in ("string", "json", "date", "timestamp")
                 or (c.type == "integer" and not c.primary_key and not _looks_time_named(c.name))]
    if not date_cands and not choice_cands and not iso_text_cands and not pii_cands:
        return sample or []
    if sample is None:
        sample = _try(runner, dialect.sample_sql(schema, table, SAMPLE_ROWS)) or []
    if not sample:
        return sample
    _pii_from_sample(schema, table, pii_cands, sample, report)
    for c in date_cands:
        df, tz = _sniff_date(c.name, c.type, [row.get(c.name) for row in sample])
        if df:
            c.date_format = df
        if tz:
            c.timezone = tz
    for c in iso_text_cands:
        df, tz = _sniff_iso_text([row.get(c.name) for row in sample])
        if df:
            c.date_format = df
        if tz:
            c.timezone = tz
    # a column of dates is a date, not a list of codes to decode; a personal one is never listed
    choice_cands = [c for c in choice_cands if not c.date_format and not _personal_column(c)]
    if not _sample_covers_values(sample, est_rows):
        choice_cands = []  # a big table: DISTINCT would scan it, and a partial list would mislead
    if reads is not None:
        # One claim for the table, in column order: when the cap runs out, the first columns keep theirs.
        choice_cands = choice_cands[:reads.claim(len(choice_cands))]
    values = _value_reads(dialect, runner, schema, table, [c.name for c in choice_cands], ENUM_MAX_DISTINCT + 1,
                          report)
    for c, rows in zip(choice_cands, values):
        if rows is None or len(rows) > ENUM_MAX_DISTINCT:
            continue  # more values than a list holds: none, rather than an incomplete one
        seen = sum(1 for row in sample if row.get(c.name) not in (None, ""))
        ch = _maybe_choice([r.get("v") for r in rows], rows=seen)
        # only genuinely code-like: skip long free-text values (names, descriptions, ids).
        if ch and all(len(str(k)) <= 40 for k in ch):
            _set_choice(c, ch, case_insensitive=dialect.case_insensitive_compare or c.name.lower() in nocase,
                        accents=dialect.accent_insensitive_compare)
    # Deterministic descriptions for universal coded formats (currency/country/timezone/locale) —
    # fills a column the LLM would otherwise leave `ai_unknown`, on any database. Only when blank.
    for c in cols:
        if (c.description or "").strip() or c.primary_key:
            continue
        cd = build.canonical_description(c.name, [row.get(c.name) for row in sample])
        if cd:
            c.description = cd
            c.description_source = "metadata"  # authoritative deterministic fact (not an LLM guess)
    return sample


_PLACEHOLDER_TOP = 10   # most frequent values read per column
_KEY_NAME_RE = re.compile(r"(^|_)(id|key|sk|fk|code)$", re.IGNORECASE)
_YEAR_NAME_RE = re.compile(r"(^|_)(year|yr)$|^(fiscal_)?year_", re.IGNORECASE)


def _whole_table_read(sample: list, est_rows: Optional[int]) -> bool:
    """`_sample_covers_values`, except that no sample (skipped or failed) says nothing about the
    table's size: only a known row count can then show it is small."""
    if not sample:
        return est_rows is not None and 0 <= est_rows <= _CHOICE_FULL_TABLE_MAX_ROWS
    return _sample_covers_values(sample, est_rows)


def _placeholder_size_ok(sample: list, est_rows: Optional[int]) -> bool:
    """Small, or under the large-table line so it may still be scanned once it proves a dimension."""
    return _whole_table_read(sample, est_rows) or (est_rows is not None and 0 <= est_rows < _LARGE_TABLE_ROWS)


def _never_read(c: Column) -> bool:
    """A personal column, or one that names a person (`opened_by`, `owner`) whatever the build
    flagged: its values would be written into the model and the report."""
    return (_personal_column(c) or pii.person_ref_name(c.name)
            or bool(c.choice_field and _personal_list(c)))


def _placeholder_kinds(c: Column, sample: list, join_cols: set[str]) -> set[str]:
    """What the placeholder scan checks `c` as (`date`, `year`, `key`, `code`); empty to skip it."""
    if c.review_state in ("rejected", "stale") or _never_read(c):
        return set()
    kinds: set[str] = set()
    if c.type in ("date", "timestamp") or c.date_format in ("yyyymmdd", "iso8601"):
        kinds.add("date")
    elif c.type in ("integer", "string") and _YEAR_NAME_RE.search(c.name):
        kinds.add("year")
    # A date stored as a number or text can still be a key: a yyyymmdd `date_key` with a -99999 member.
    if c.type not in ("integer", "string") or (kinds and not c.date_format):
        return kinds
    if c.primary_key or c.name.lower() in join_cols or _KEY_NAME_RE.search(c.name):
        kinds.add("key")
    values = [row.get(c.name) for row in sample if row.get(c.name) is not None]
    distinct = len(set(values))
    # values that repeat: a code list, not free text or names
    if c.choice_field or (values and distinct <= ENUM_MAX_DISTINCT and 2 * distinct <= len(values)):
        kinds.add("code")
    return kinds


def _scan_placeholders(
    dialect: D.Dialect, runner: Runner, tables: list[Table], rels: list[Relationship],
    samples: dict[tuple, tuple], reads: _ReadBudget, report: IntrospectReport, sg: Optional[str],
    *, fresh_personal: Optional[dict[tuple, set[str]]] = None, prior: frozenset | set = frozenset(),
) -> None:
    """Find placeholder values on the small and dimension tables read this run, and record each one
    on its column, unreviewed, for a person to say what it means (#445).

    One bounded read per key, date, year and code column, on the run's value-read budget, and the
    table's existing sample for "far from the rest". A dimension is the one side of a join, scanned
    only below the large-table line. A meaning a person gave, or a value they said is real data, is
    kept as it is on a refresh; an unconfirmed value the scan no longer finds is dropped.

    Two areas may each hold a copy of one table: a column is read once if any copy serves it, never
    if any copy (or `fresh_personal`, this run's reading of a refreshed table) finds it personal, and
    each copy takes the result unless it excludes that column. A change to a `prior` table's list is
    reported in `report.changes`, so a refresh preview shows it."""
    if not samples:
        return
    dims: set[tuple] = set()
    join_cols: dict[tuple, set[str]] = {}
    for r in rels:
        # one_to_one: the referenced side is the dimension; a unique FK must not hide it
        if r.relationship in ("many_to_one", "one_to_one"):
            dims.add(table_key(r.to_table, r.to_schema))
        elif r.relationship == "one_to_many":
            dims.add(table_key(r.from_table, r.from_schema))
        for fc, tc in _column_pairs(r, sg) or []:
            join_cols.setdefault(table_key(r.from_table, r.from_schema), set()).add(fc.lower())
            join_cols.setdefault(table_key(r.to_table, r.to_schema), set()).add(tc.lower())
    live: list[Table] = []
    for t in tables:
        if t.review_state not in ("rejected", "stale") and not any(t is x for x in live):
            live.append(t)
    copies: dict[tuple, list[Table]] = {}
    for t in live:
        if (t.schema_name, t.name) in samples:
            copies.setdefault((t.schema_name, t.name), []).append(t)
    found: dict[tuple, dict[str, list[P.Finding]]] = {}
    skipped = 0
    for key, ts in copies.items():
        sample, est_rows = samples[key]
        tk = table_key(key[1], key[0])
        if not (_whole_table_read(sample, est_rows) or tk in dims or ("", tk[1]) in dims):
            continue
        per = found[key] = {}
        joins = join_cols.get(tk, set()) | join_cols.get(("", tk[1]), set())
        # Exact names: Postgres can hold `status` and "STATUS" side by side. Personal data is still
        # matched case-folded, so a flag on any spelling of a name keeps every spelling unread.
        by_name: dict[str, list[Column]] = {}
        for t in ts:
            for c in t.columns:
                by_name.setdefault(c.name, []).append(c)
        personal = {n.lower() for n in (fresh_personal or {}).get(key, set())}
        personal |= {n.lower() for n, cs in by_name.items() if any(_never_read(c) for c in cs)}
        todo: list[tuple[str, list[Column], set[str], Column]] = []
        for name, cs in by_name.items():
            if name.lower() in personal:
                continue
            kinds = set().union(*(_placeholder_kinds(c, sample, joins) for c in cs))
            if not kinds:
                continue
            c = next(c for c in cs if _placeholder_kinds(c, sample, joins))
            if reads.left <= 0:
                skipped += 1
                continue
            reads.left -= 1
            todo.append((name, cs, kinds, c))
        results = _placeholder_reads(dialect, runner, key[0], key[1], [c for *_, c in todo], report)
        for (name, cs, kinds, c), rows in zip(todo, results):
            if rows is None:
                continue  # not read: what the column holds is unknown, so nothing is dropped either
            top = [(str(r.get("v")), int(float(r.get("n") or 0))) for r in rows if r.get("v") is not None]
            first = rows[0] if rows else {}
            lo, hi = first.get("lo"), first.get("hi")
            total = int(float(first.get("total") or 0)) if first else 0
            rest = [str(row.get(c.name)) for row in sample if row.get(c.name) not in (None, "")]
            per[name] = P.find(kinds, top, None if lo in (None, "") else str(lo),
                               None if hi in (None, "") else str(hi), total, rest,
                               yyyymmdd=any(x.date_format == "yyyymmdd" for x in cs))
    if skipped:
        report.notes.append(f"{skipped} column(s) not checked for placeholder values: the run's "
                            f"{DISTINCT_READ_CAP} value reads were used up")
    listed: set[tuple] = set()
    for t in live:
        per = found.get((t.schema_name, t.name))
        if per is None:
            continue
        for i, c in enumerate(t.columns):
            if c.name not in per or c.review_state in ("rejected", "stale"):
                continue
            merged = _merged_placeholders(c.placeholders, per[c.name])
            if merged != c.placeholders:
                if (t.schema_name, t.name) in prior:
                    _report_placeholder_change(report, t, c, merged)
                t.columns[i] = c.model_copy(update={"placeholders": merged})
            for p in merged:
                if p.review_state == "unreviewed" and (t.schema_name, t.name, c.name, p.value) not in listed:
                    listed.add((t.schema_name, t.name, c.name, p.value))
                    rows_note = f"; {p.rows:,} row{'' if p.rows == 1 else 's'}" if p.rows else ""
                    report.placeholders.append(f"{t.name}.{c.name} = '{p.value}' ({p.reason}{rows_note})")


def _report_placeholder_change(report: IntrospectReport, t: Table, c: Column, merged: list[Placeholder]) -> None:
    """Values added to or dropped from `c`'s list, under `placeholders` in the table's changes."""
    old, new = [p.value for p in c.placeholders], [p.value for p in merged]
    lines = report.changes.setdefault(_qualified(t), {}).setdefault("placeholders", [])
    for text in ([f"{c.name} '{v}' found" for v in new if v not in old]
                 + [f"{c.name} '{v}' no longer found" for v in old if v not in new]):
        if text not in lines:   # a second area's copy of the same table
            lines.append(text)


def _merged_placeholders(old: list[Placeholder], findings: list[P.Finding]) -> list[Placeholder]:
    """`old` with what this scan found: a person's answers stay, an unconfirmed value stays only
    while it is still found (with its fresh count), and a new value is added unreviewed."""
    now = {f.value: f for f in findings}
    out: list[Placeholder] = []
    for p in old:
        if p.review_state != "unreviewed":
            out.append(p)
        elif p.value in now:
            f = now[p.value]
            out.append(p if (p.reason, p.rows) == (f.reason, f.rows)
                       else p.model_copy(update={"reason": f.reason, "rows": f.rows}))
    have = {p.value for p in old}
    out += [Placeholder(value=f.value, reason=f.reason, rows=f.rows) for f in findings if f.value not in have]
    return out


def _leave_personal_unflagged(tables: list[Table], prev: Optional[Datasource], report: IntrospectReport) -> None:
    """The organisation's warehouse controls who sees personal data (#675): clear the flags and
    suspicions this build found, and say so in one line. A flag the stored model already carried is
    kept: a person may have set it."""
    kept = {((t.schema_name or "").lower(), t.name.lower(), c.name.lower())
            for sa in (prev.subject_areas if prev is not None else []) for t in sa.tables_defined
            for c in t.columns if c.sensitive}
    cleared: set[tuple] = set()
    for t in tables:
        for c in t.columns:
            key = ((t.schema_name or "").lower(), t.name.lower(), c.name.lower())
            suspect = [cv for cv in c.caveats if cv in _VALUE_SUSPECT_CAVEATS]
            if (c.sensitive and key not in kept) or suspect:
                cleared.add(key)
                c.caveats = [cv for cv in c.caveats if cv not in _VALUE_SUSPECT_CAVEATS]
                if key not in kept:
                    c.sensitive = False
    found = set(report.suspected_columns)
    report.suspected_columns = []
    report.notes = [n for n in report.notes if ": flagged sensitive — " not in n]
    report.sample_findings = [f for f in report.sample_findings
                              if f[0] not in found and ": flagged sensitive — " not in f[0]]
    report.sensitive_columns = sum(c.sensitive for t in tables for c in t.columns)
    report.notes.append(
        f"personal data: {len(cleared)} column(s) left unflagged — organization.yaml says the warehouse "
        "enforces who sees personal data (personal_data: enforced_by_warehouse)")


def _pii_from_sample(
    schema: Optional[str], table: str, cols: list[Column], sample: list[dict],
    report: Optional[IntrospectReport],
) -> None:
    """Flag or list personal data from the sampled VALUES: email-shaped values and JSON keys
    flag the column, phone- and birth-date-shaped values list it as suspected. Only reasons
    and key paths are recorded — never a sampled value."""
    for c in cols:
        values = [row.get(c.name) for row in sample]
        paths = pii.json_pii_paths(table, values) if c.type in ("string", "json") else []
        flag_note = None
        if paths:
            caveat = pii.json_pii_caveat(paths)
            if caveat not in c.caveats:
                c.caveats = [*c.caveats, caveat]
            flag_note = f"{table}.{c.name}: flagged sensitive — JSON keys hold personal data ({', '.join(paths)})"
        elif c.type == "string" and not c.sensitive and pii.looks_like_emails(values):
            flag_note = f"{table}.{c.name}: flagged sensitive — its sampled values are email addresses"
        elif (c.type == "string" and not c.sensitive and pii.person_ref_name(c.name)
              and pii.looks_like_people(values)):
            flag_note = f"{table}.{c.name}: flagged sensitive — its sampled values are people's names or login ids"
        if flag_note:
            if not c.sensitive:
                c.sensitive = True
                if report is not None:
                    report.sensitive_columns += 1
            if report is not None:
                report.notes.append(flag_note)
                report.sample_findings.append((flag_note, (schema, table, c.name.lower())))
            continue
        if c.sensitive:
            continue
        caveat = pii.value_suspect_caveat(c.name, c.type, values)
        if caveat:
            if caveat not in c.caveats:
                c.caveats = [*c.caveats, caveat]
            if report is not None:
                text = f"{table}.{c.name} ({pii.VALUE_SUSPECT_CAVEATS[caveat]})"
                report.suspected_columns.append(text)
                report.sample_findings.append((text, (schema, table, c.name.lower())))


# Keys, surrogate keys and years: low-cardinality on a small table, never codes to decode.
_NOT_DATA_CHOICE_NAME_RE = re.compile(r"_(key|sk|fk)$|(^|_)year$", re.IGNORECASE)


def _data_choice_candidate(c: Column) -> bool:
    """A column whose values may be read from the data into a list: a codeable column with no list
    yet that isn't a key, a measure, a date or a year. Reference-named `*_id` columns are excluded by
    NAME: introspection never populates Column.foreign_key, so that guard alone wouldn't catch a
    low-cardinality `dealer_id` (few dealers) — a JOIN target, not an enum to decode."""
    return (c.choice_field is None and not c.primary_key and c.foreign_key is None
            and c.type in ("integer", "string")
            and c.aggregation not in ("additive", "averageable")
            and not _looks_time_named(c.name)
            and not _NOT_CHOICE_NAME_RE.search(c.name)
            and not _NOT_DATA_CHOICE_NAME_RE.search(c.name))


def _set_choice(
    c: Column, choice: dict[str, str], *, case_insensitive: bool = False, accents: bool = False,
) -> None:
    if pii.value_list_blocked(c.name, choice, sensitive=c.sensitive, caveats=c.caveats):
        return  # its keys would be personal values written into the model
    c.choice_field = choice
    notes = [_lookalike_caveat(list(choice))]
    if case_insensitive:
        notes.append(_case_insensitive_caveat(list(choice), accents=accents))
    for note in notes:
        if note and note not in c.caveats:
            c.caveats.append(note)


def _case_insensitive_caveat(values: list[str], *, accents: bool = False) -> Optional[str]:
    """On an engine that compares strings ignoring case, a listed value also finds its other
    capitalisations (and DISTINCT returns only one of them), so the list is not every spelling."""
    v = next((v for v in values if any(ch.isalpha() for ch in v)), None)
    if v is None:
        return None
    if accents:
        return (f"this database compares values case- and accent-insensitively: '{v}' also matches "
                "other capitalisations and accented spellings")
    return f"this database compares values case-insensitively: '{v}' also matches other capitalisations"


def _lookalike_caveat(values: list[str]) -> Optional[str]:
    """A caveat naming the stored values that differ only by spacing or case: a query must match the
    one it means exactly, and 'Open' finds none of the 'Open ' rows."""
    groups: dict[str, list[str]] = {}
    for v in values:
        groups.setdefault(" ".join(v.split()).casefold(), []).append(v)
    clashes = [", ".join(f"'{v}'" for v in g) for g in groups.values() if len(g) > 1]
    if not clashes:
        return None
    return f"values differ only by spacing or case: {'; '.join(clashes)} — match them exactly"


@dataclass
class _Declared:
    values: dict[str, list[str]]  # lowercased column name -> the values declared for it
    rejected: set[str]            # a declaration was found but no list can be kept: none at all
    checked: set[str]             # the list came from a CHECK, so it compares as the column does
    nocase: set[str]              # SQLite columns declared COLLATE NOCASE


def _apply_declared_values(
    dialect: D.Dialect, runner: Runner, schema: Optional[str], table: str, cols: list[Column],
) -> _Declared:
    """A `choice_field` skeleton, in declared order, on each column whose values the catalog declares.
    A list with a value the column's type can't hold is rejected, so the model stays writable."""
    from .validator import _value_matches_type

    declared = _declared_values(dialect, runner, schema, table)
    # Declarations are matched by lowercased name, so with both `status` and "STATUS" on one table
    # neither can be told apart: no declared list for either, and the data step may read each.
    folded = [c.name.lower() for c in cols]
    collide = {k for k in folded if folded.count(k) > 1}
    declared.rejected -= collide
    for c in cols:
        key = c.name.lower()
        values = declared.values.get(key)
        if not values or c.choice_field is not None or key in collide:
            continue
        if not all(_value_matches_type(v, c.type) for v in values):
            declared.rejected.add(key)
            continue
        _set_choice(c, {v: "" for v in values}, case_insensitive=key in declared.checked and (
            dialect.case_insensitive_compare or key in declared.nocase),
            accents=dialect.accent_insensitive_compare)
    return declared


def _declared_values(dialect: D.Dialect, runner: Runner, schema: Optional[str], table: str) -> _Declared:
    """The values each column's enum type or a simple CHECK constraint allows.

    Catalog reads only, so they run on a table of any size. A column two constraints give different
    lists, or more than DECLARED_MAX_VALUES values, is rejected: it gets no list, not even one read
    from the data, since the data would show only the values in use."""
    found: dict[str, list[str]] = {}
    clash: set[str] = set()
    checked: set[str] = set()
    nocase: set[str] = set()

    def put(name: str, values: list[str]) -> None:
        values = list(dict.fromkeys(v for v in values if v != ""))
        key = name.lower()
        if key in found and found[key] != values:
            clash.add(key)
        found.setdefault(key, values)

    q = dialect.sql_enum_values(schema, table)
    if q:
        per: dict[str, list[str]] = {}
        for r in _try(runner, q) or []:
            name = r.get("column_name")
            if not name:
                continue
            if r.get("enum_value") is not None:
                per.setdefault(name, []).append(str(r.get("enum_value")))
            elif r.get("column_type"):
                per[name] = _enum_type_values(str(r.get("column_type")))
        for name, values in per.items():
            put(name, values)
    q = dialect.sql_check_constraints(schema, table)
    if q:
        rows = _try(runner, q)
        fallback = dialect.sql_check_constraints_fallback(schema, table)
        if rows is None and fallback:
            rows = _try(runner, fallback)
        for r in rows or []:
            text = str(r.get("check_clause") or "")
            if dialect.name == "MySQL":
                text = _mysql_check_text(text)
            for name, values in _check_lists(text, dialect):
                put(name, values)
                checked.add(name.lower())
            if dialect.name == "SQLite":
                nocase |= _nocase_columns(text)
    rejected = {k for k, v in found.items() if k in clash or len(v) > DECLARED_MAX_VALUES}
    values = {k: v for k, v in found.items() if k not in rejected and v}
    return _Declared(values, rejected, checked, nocase)


def _mysql_check_text(text: str) -> str:
    """MySQL 8's information_schema escapes each quote and backslash of a CHECK once more
    (`_utf8mb4\\'open\\'`); undo that when every quote is escaped. MariaDB's text is plain."""
    if "'" not in text or re.search(r"(?<!\\)'", text):
        return text
    return re.sub(r"\\(['\\])", r"\1", text)


def _nocase_columns(create_sql: str) -> set[str]:
    """Lowercased names of the columns a SQLite CREATE TABLE declares COLLATE NOCASE."""
    import sqlglot
    from sqlglot import exp
    from sqlglot.errors import ErrorLevel

    try:
        tree = sqlglot.parse_one(create_sql, dialect="sqlite", error_level=ErrorLevel.RAISE)
    except Exception:
        return set()
    return {cd.name.lower() for cd in tree.find_all(exp.ColumnDef)
            for k in (con.kind for con in cd.constraints)
            if isinstance(k, exp.CollateColumnConstraint) and k.this is not None
            and k.this.name.upper() == "NOCASE"}


def _column_collations(dialect: D.Dialect, runner: Runner, schema: Optional[str],
                       table: str) -> Optional[dict[str, str]]:
    """Lowercased column name -> the collation it declares, for each column declaring one other than
    the default `BINARY`; None when the table's DDL couldn't be read, so its collations are unknown."""
    sql = dialect.sql_create_table(schema, table)
    if not sql:
        return {}
    rows = _try(runner, sql)
    if rows is None:
        return None
    ddl = next((str(r.get("ddl")) for r in rows if r.get("ddl")), "")
    if not ddl:
        return {}
    import sqlglot
    from sqlglot import exp
    from sqlglot.errors import ErrorLevel

    try:
        tree = sqlglot.parse_one(ddl, dialect=dialect.name.lower(), error_level=ErrorLevel.RAISE)
    except Exception:
        return None
    return {cd.name.lower(): k.this.name for cd in tree.find_all(exp.ColumnDef)
            for k in (con.kind for con in cd.constraints)
            if isinstance(k, exp.CollateColumnConstraint) and k.this is not None
            and k.this.name and k.this.name.upper() != "BINARY"}


_ENUM_TYPE_RE = re.compile(r"^\s*enum\s*\((.*)\)\s*$", re.IGNORECASE | re.DOTALL)
_QUOTED_RE = re.compile(r"'((?:[^'\\]|''|\\.)*)'", re.DOTALL)


# MySQL's string-literal escapes; any other `\x` stands for `x`.
_MYSQL_ESCAPES = {"n": "\n", "t": "\t", "r": "\r", "0": "\0", "Z": "\x1a", "\\": "\\", "'": "'"}


def _enum_type_values(column_type: str) -> list[str]:
    """The values of a MySQL/MariaDB `enum('a','b')` column type, quotes and escapes undone."""
    m = _ENUM_TYPE_RE.match(column_type)
    if not m:
        return []
    return [re.sub(r"\\(.)", lambda e: _MYSQL_ESCAPES.get(e.group(1), e.group(1)), v.replace("''", "'"))
            for v in _QUOTED_RE.findall(m.group(1))]


_CHECK_WORD_RE = re.compile(r"^\s*CHECK\b", re.IGNORECASE)
_CHECK_TAIL_RE = re.compile(r"\s+(NOT\s+VALID|NO\s+INHERIT)(\s+(NOT\s+VALID|NO\s+INHERIT))?\s*$", re.IGNORECASE)


def _check_lists(text: str, dialect: D.Dialect) -> list[tuple[str, list[str]]]:
    """(column, values) for each CHECK in `text` that only lists one column's allowed literals —
    `col IN ('a', 'b')`, `col = 'a' OR col = 'b'`, Postgres's `col = ANY (ARRAY[...])` — parsed in
    the engine's dialect. Any other CHECK (a range, two columns, a function) declares no list.
    `text` is one CHECK's expression, or SQLite's whole CREATE TABLE statement."""
    import sqlglot
    from sqlglot import exp
    from sqlglot.errors import ErrorLevel

    from .sql_dialect import DialectUnresolved, sqlglot_dialect

    try:
        sg = sqlglot_dialect(dialect.name)
    except DialectUnresolved:
        return []
    body = _CHECK_TAIL_RE.sub("", _CHECK_WORD_RE.sub("", text.strip()))
    if not body:
        return []
    try:
        tree = sqlglot.parse_one(body, dialect=sg, error_level=ErrorLevel.RAISE)
    except Exception:
        return []
    if isinstance(tree, exp.Create):
        exprs = [c.this for c in tree.find_all(exp.CheckColumnConstraint)]
    else:
        exprs = [tree]
    exact_decimal = dialect.name in _EXACT_DECIMAL_DIALECTS
    return [hit for hit in (_listed_values(e, exact_decimal=exact_decimal) for e in exprs) if hit]


# Engines whose NUMERIC/DECIMAL with no precision or scale holds any number exactly (MySQL's and SQL
# Server's default to a scale of 0, DuckDB's to 3).
_EXACT_DECIMAL_DIALECTS = frozenset({"PostgreSQL", "Oracle", "SQLite"})


def _listed_values(e, *, exact_decimal: bool = False) -> Optional[tuple[str, list[str]]]:
    from sqlglot import exp

    T = exp.DataType.Type

    def lossless(to, x) -> bool:  # casting the number literal `x` to `to` keeps its value
        while isinstance(x, exp.Paren):
            x = x.this
        num = x.this if isinstance(x, exp.Neg) else x
        if not isinstance(num, exp.Literal) or num.is_string:
            return False
        if re.fullmatch(r"\d+", str(num.this)) or to.this in (T.FLOAT, T.DOUBLE):
            return True
        return exact_decimal and to.this in (T.DECIMAL, T.BIGDECIMAL) and not to.expressions

    def stringy(to) -> bool:  # a string type with no length, which can't truncate a value
        return to.this in exp.DataType.TEXT_TYPES | {exp.DataType.Type.BPCHAR} and not to.expressions

    def bare(x, literal_side: bool = False):
        # Unwrap only casts that can't change which values match: to a string type (Postgres
        # writes `(status)::text = ANY (...)`), or, for a literal, a number to a number type or an
        # array to an array of either. CAST(status AS INTEGER) IN (1, 2) also admits '01'.
        while isinstance(x, (exp.Paren, exp.Cast)):
            if isinstance(x, exp.Cast):
                to, inner = x.to, x.this
                while isinstance(inner, exp.Paren):
                    inner = inner.this
                ok = stringy(to)
                if literal_side and not ok:
                    if to.this == exp.DataType.Type.ARRAY:
                        el = to.expressions[0] if to.expressions else None
                        ok = el is not None and (stringy(el) or (
                            el.this in exp.DataType.NUMERIC_TYPES and isinstance(inner, exp.Array)
                            and all(lossless(el, v) for v in inner.expressions)))
                    elif to.this in exp.DataType.NUMERIC_TYPES:
                        ok = lossless(to, inner)
                if not ok:
                    return x
            x = x.this
        return x

    def terms(x):
        x = bare(x)
        if isinstance(x, exp.Or):
            return terms(x.this) + terms(x.expression)
        return [x]

    def literal(x) -> Optional[str]:
        x = bare(x, literal_side=True)
        if isinstance(x, exp.Introducer):  # MySQL's _utf8mb4'low'
            x = x.expression
        if isinstance(x, exp.Neg) and isinstance(x.this, exp.Literal) and not x.this.is_string:
            return f"-{x.this.this}"
        if isinstance(x, exp.National):  # T-SQL's N'low'
            return str(x.this)
        if isinstance(x, exp.Literal):
            return str(x.this)
        return None

    name: Optional[str] = None
    values: list[str] = []
    for t in terms(e):
        if isinstance(t, exp.In) and not t.args.get("query") and not t.args.get("unnest"):
            col, lits = bare(t.this), list(t.expressions)
        elif isinstance(t, exp.EQ):
            col, rhs = bare(t.this), bare(t.expression)
            if not isinstance(col, exp.Column):
                col, rhs = rhs, col
            if isinstance(rhs, exp.Any):  # Postgres stores IN (...) as = ANY (ARRAY[...])
                arr = bare(rhs.this, literal_side=True)
                if not isinstance(arr, exp.Array):
                    return None
                lits = list(arr.expressions)
            else:
                lits = [rhs]
        else:
            return None
        if not isinstance(col, exp.Column) or not lits:
            return None
        if name is None:
            name, quoted = col.name, col.this.quoted
        elif (name != col.name if quoted or col.this.quoted else name.lower() != col.name.lower()):
            return None  # a quoted name is exact: `status` and "STATUS" are two columns
        for lit in lits:
            v = literal(lit)
            if v is None:
                return None
            values.append(v)
    return (name, values) if name else None


def _infer_value_type(values: list) -> str:
    vals = [str(v).strip() for v in values if str(v).strip() != ""][:200]
    if not vals:
        return "string"
    if all(v.lower() in _BOOL_VALUES for v in vals) and len({v.lower() for v in vals}) <= 2:
        return "boolean"
    if all(_INT_RE.match(v) for v in vals):
        return "integer"
    if all(_FLOAT_RE.match(v) for v in vals):
        return "decimal"
    if all(_TS_RE.match(v) for v in vals):
        return "timestamp"
    if all(_DATE_RE.match(v) for v in vals):
        return "date"
    return "string"


def _maybe_choice(values: list, rows: Optional[int] = None) -> Optional[dict[str, str]]:
    """A `{value: ""}` skeleton from a column's values, or None when they don't look like codes.

    `rows` is how many rows hold them (default: one per value). Values are kept exactly as stored:
    a query must match 'Open ' to find those rows, so trimming it would list a value that isn't there."""
    vals = [str(v) for v in values if v is not None and str(v) != ""]
    distinct = sorted(set(vals))
    # At least TWO distinct values: a list of one ("current_flag: N") says nothing a filter needs.
    # And enough rows that the values repeat — a few rows of unique names are not codes.
    n = len(vals) if rows is None else rows
    if not (1 < len(distinct) <= ENUM_MAX_DISTINCT and n >= max(10, 2 * len(distinct))):
        return None
    # A list key is written into the model, so a column holding emails or phone numbers gets none.
    if any(pii.personal_value(v) for v in distinct):
        return None
    # GUID/UUID-valued columns are join keys, not enums — a real enum (severity 1/2/3, status
    # open/closed) never holds identifier values. One such distinct value disqualifies the column.
    if any(_GUID_VALUE_RE.match(d) for d in distinct):
        return None
    # low-cardinality, non-identifier values -> likely an enum
    return {d: "" for d in distinct}  # labels filled in by LLM enrichment


def _free_path(path: Path) -> Path:
    """`path`, or the first `path.N` that does not exist yet. A second re-onboarding finds the first
    one's backup already there; moving onto it raises (a file on Windows, a non-empty directory
    everywhere), and replacing it would lose the older model."""
    n = 1
    candidate = path
    while candidate.exists():
        candidate = path.with_name(f"{path.name}.{n}")
        n += 1
    return candidate


def _backup_legacy_model(profile_root: Path) -> None:
    """Move any legacy (v1) model artifacts at the profile root into .legacy_backup/ before
    writing the new tree, so re-onboarding never silently clobbers the old model."""
    legacy = ["index.yaml"]
    backup = profile_root / ".legacy_backup"
    moved = False
    for name in legacy:
        src = profile_root / name
        if src.exists():
            backup.mkdir(parents=True, exist_ok=True)
            src.rename(_free_path(backup / name))
            moved = True
    # per-schema legacy dirs contain a _schema.yaml; move those too
    if profile_root.exists():
        for child in list(profile_root.iterdir()):
            if child.is_dir() and (child / "_schema.yaml").exists():
                backup.mkdir(parents=True, exist_ok=True)
                child.rename(_free_path(backup / child.name))
                moved = True
    return None


__all__ = ["introspect", "make_execute_sql_runner", "IntrospectReport", "Runner"]
