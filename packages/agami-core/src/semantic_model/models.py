"""Pydantic v2 models for the agami semantic-model-v2 hierarchy.

Hierarchy (see the design doc's "The new hierarchy" section):

    Datasource
    ├─ description
    ├─ storage_connections[]        (physical — host, port, creds, dialect)
    ├─ subject_areas[]              (logical — the primary semantic unit)
    │  └─ SubjectArea
    │     ├─ tables[]               (TableRef into storage connections)
    │     ├─ tables_defined[]       (canonical Table definitions)
    │     ├─ entities[]
    │     ├─ metrics[]
    │     └─ relationships[]
    └─ cross_subject_area_relationships[]

Design intent baked into the types:

* **Provider portability** — declarative fields (default_filters, value_transform,
  caveats, value_pattern, sensitive, default_time_window) live on the model, not
  in prose the LLM must re-interpret.
* **Standard concepts** — tables, columns, entities, metrics, relationships,
  hierarchies, choice fields. No bespoke `rules[]` taxonomy.
* **Trust block parity** — every Relationship (intra- and cross-area) carries the
  same confidence / review_state / signed_off_* fields. No second-class shape.

These models are the *parse + structural-validation* layer. Cross-cutting
invariants that need the whole model in view (sizing, orphan refs, type-compat,
name collisions, …) live in `validator.py`, which consumes parsed models.

All models forbid unknown fields (`extra="forbid"`) so typos surface as errors
rather than being silently dropped — the same guarantee the legacy jsonschema
validator gives via `additionalProperties: false`.
"""

from __future__ import annotations

import functools
import re
from typing import Any, Iterable, Literal, NamedTuple, Optional

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    constr,
    field_validator,
    model_serializer,
    model_validator,
)

# ---------------------------------------------------------------------------
# Shared helpers
# ---------------------------------------------------------------------------

# Words that carry no meaning in a one-line label, so a description made of the name plus these
# says nothing the name did not (`Metric.described`).
_LABEL_FILLER = frozenset({"the", "a", "an", "of"})


def _label_words(text: str) -> frozenset[str]:
    # A naive plural fold, so "orders" and "order" are one word; applied to both sides alike, so a
    # word it mangles ("class" → "clas") still matches itself.
    words = re.findall(r"[^\W_]+", text.lower())
    return frozenset(w[:-1] if len(w) > 3 and w.endswith("s") else w for w in words) - _LABEL_FILLER



def bare_name(qualified: str) -> str:
    """A table name without its schema/area prefix: ``sales.orders`` -> ``orders``.
    Single source of truth so the several places that strip the prefix stay in lockstep."""
    return qualified.split(".")[-1]


def table_key(name: str, schema: Optional[str] = None) -> tuple[str, str]:
    """The comparable identity of a table reference: ``(schema, bare name)``, folded.

    One helper because comparing table references two different ways is how one half of a
    comparison comes to disagree with the other. Three rules, all of them borrowed rather than
    invented:

    * **The schema may be embedded in the name.** ``public.orders`` with no ``schema`` field is a
      shape the loader accepts and models on disk use, so the qualifier is parsed out when the
      field is absent. Reading only the field treats such a reference as schema-less, and it then
      collides with a same-named table in another schema.
    * **Case is folded**, and a missing schema and an empty one are the same schema — exactly what
      ``validator._check_table_name_across_schemas`` does. That check DECIDES when a bare name is
      ambiguous, so any other fold disagrees with the authority on the question.
    * **The bare half is the last dotted segment** (`bare_name`), and an embedded schema is the
      segment immediately before it — so `catalog.schema.table` reads its schema as `schema`,
      the way a qualified reference is read, rather than as `catalog.schema`.

    Returns a tuple suitable as a dict key or for equality; never for display, since both halves
    are lower-cased.
    """
    parts = (name or "").split(".")
    bare = bare_name(name or "")
    embedded = parts[-2] if len(parts) > 1 else None
    return ((schema if schema not in (None, "") else embedded) or "").lower(), bare.lower()


_SQL_STRING_RE = re.compile(r"'(?:[^']|'')*'")


_LITERAL_TOKENS = ("STRING", "NATIONAL_STRING", "BYTE_STRING", "HEREDOC_STRING", "RAW_STRING",
                   "HEX_STRING", "BIT_STRING", "UNICODE_STRING")


def _fold_gap(text: str) -> str:
    return re.sub(r"\s+", " ", text.lower())


def on_text_key(on: Optional[str], dialect: Optional[str] = None) -> str:
    """An `on:` condition's text for comparing two joins: case and spacing folded outside string
    literals only, since `b.flag = 'Y'` and `b.flag = 'y'` select different rows on most engines.

    The literals are found by `dialect`'s own tokenizer, so `$$Y$$`, `E'..'`, `N'..'` and a
    backslash-escaped quote are each one literal where the engine reads them so. A quoted identifier
    keeps its case too, unless the dialect compares identifiers case-insensitively."""
    return _on_text_key(on or "", dialect)


@functools.lru_cache(maxsize=4096)
def _on_text_key(text: str, dialect: Optional[str]) -> str:
    try:
        from sqlglot.dialects.dialect import Dialect, NormalizationStrategy
        from sqlglot.tokens import TokenType

        d = Dialect.get_or_raise(dialect)
        tokens = d.tokenize(text)
    except Exception:
        # No sqlglot, or text the tokenizer can't read: the standard-SQL reading of literals.
        out, at = [], 0
        for m in _SQL_STRING_RE.finditer(text):
            out += [_fold_gap(text[at:m.start()]), m.group(0)]
            at = m.end()
        out.append(_fold_gap(text[at:]))
        return "".join(out).strip()
    literal = {getattr(TokenType, n) for n in _LITERAL_TOKENS if hasattr(TokenType, n)}
    keep_quoted = d.normalization_strategy is not NormalizationStrategy.CASE_INSENSITIVE
    out, at = [], 0
    for t in tokens:
        raw = text[t.start:t.end + 1]
        kept = t.token_type in literal or (keep_quoted and t.token_type is TokenType.IDENTIFIER)
        # What lies between tokens (spacing, comments) is folded as before.
        out += [_fold_gap(text[at:t.start]), raw if kept else raw.lower()]
        at = t.end + 1
    out.append(_fold_gap(text[at:]))
    return "".join(out).strip()


def stored_identity(name: str, schema: Optional[str] = None) -> tuple[str, str]:
    """``(schema, bare name)`` as written, '' for a schema the model does not give.

    What `model_table` is keyed by (#258). Not folded, unlike `table_key`: the store keeps the
    model's own spelling, and two definitions that differ only by case are the validator's to catch.
    The schema may be embedded in the name, read the same way `table_key` reads it, but only when
    the `schema` field does not give it: introspection stores the two apart, so with a schema set a
    dot in the name is part of the name (Postgres `public."orders.v2"`), unless the name merely
    repeats that schema (`public.orders` with `schema: public`).
    """
    name = name or ""
    if schema not in (None, ""):
        prefix = f"{schema}."
        return schema, name[len(prefix):] if name.lower().startswith(prefix.lower()) else name
    parts = name.split(".")
    return (parts[-2] if len(parts) > 1 else ""), parts[-1]


def metric_tag_key(name: Any) -> str:
    """A metric name as an example's tag is compared: case and spacing folded."""
    return " ".join(str(name).split()).casefold()


def example_metrics(ex: dict[str, Any]) -> list[str]:
    """The metrics a prompt example is tagged with, in order and without repeats (#546).

    Read from `metrics` (a list, or one name as a string) and from the single `metric` older files
    carry, so either spelling, or both, reads as one list.
    """
    raw = ex.get("metrics")
    names = list(raw) if isinstance(raw, list) else [raw]
    names.append(ex.get("metric"))
    out: dict[str, str] = {}
    for n in names:
        if isinstance(n, str) and n.strip():
            out.setdefault(metric_tag_key(n), n.strip())
    return list(out.values())


def metric_selectors(org: Any) -> dict[str, tuple[Any, Optional[str]]]:
    """Map a unique key -> (metric, area) for every metric (subject-area + cross-area). The key is
    the metric name, disambiguated by area on a collision so two areas sharing a metric name are
    BOTH kept (the never-hide contract: every metric is listed in metric_index or counted beside
    it). It is the selector `get_datasource_schema` names a metric by."""
    out: dict[str, tuple[Any, Optional[str]]] = {}

    def _add(m: Any, area: Optional[str]) -> None:
        key = m.name
        if key in out:  # name collision across areas — disambiguate, keep both
            key = f"{m.name} ({area})" if area else f"{m.name} (cross-area)"
        out[key] = (m, area)

    for sa in org.subject_areas:
        for m in sa.metrics:
            _add(m, sa.name)
    for m in getattr(org, "cross_subject_area_metrics", []):
        _add(m, None)
    return out


class MetricTag(NamedTuple):
    """A requested metric as an example's tag is matched against it (#546)."""

    key: str                                 # the declared name, as `metric_tag_key` folds it
    areas: Optional[frozenset] = None        # example areas it matches (None in it: cross-area); None: any
    excluded: frozenset = frozenset()        # example areas it never matches


# A question names a handful of metrics. A longer list is malformed or hostile, and every name is
# matched against every example, so it is cut here rather than refused in the tool schema.
MAX_METRIC_NAMES = 100


def bounded_metric_names(names: Any) -> list[str]:
    """The first `MAX_METRIC_NAMES` distinct non-blank names, as `metric_tag_key` tells them apart."""
    out: list[str] = []
    seen: set[str] = set()
    for n in names or []:
        if not isinstance(n, str) or not n.strip():
            continue
        key = metric_tag_key(n)
        if key not in seen:
            seen.add(key)
            out.append(n)
            if len(out) == MAX_METRIC_NAMES:
                break
    return out


def metric_tags(names: Any, org: Any = None) -> list[MetricTag]:
    """The metrics `names` asks for, each resolved through the model's selectors when `org` is given.

    A selector such as `backlog (finance)` is the declared `backlog` of that area, so it matches the
    tag `backlog` on that area's examples and on cross-area ones, not on another area's that declares
    its own `backlog`. A name only one metric declares, or one the model doesn't know, matches its tag
    on any example, as before."""
    wanted = bounded_metric_names(names)
    selectors = metric_selectors(org) if org is not None and wanted else {}
    folded = {metric_tag_key(k): v for k, v in selectors.items()}
    owners: dict[str, list[Optional[str]]] = {}
    for m, area in selectors.values():
        owners.setdefault(metric_tag_key(m.name), []).append(area)
    out: list[MetricTag] = []
    seen: set[MetricTag] = set()
    for n in wanted:
        hit = folded.get(metric_tag_key(n))
        if hit is None:
            tag = MetricTag(metric_tag_key(n))
        else:
            m, area = hit
            key = metric_tag_key(m.name)
            if len(owners[key]) < 2:
                tag = MetricTag(key)
            elif area is not None:
                tag = MetricTag(key, frozenset({area, None}))
            else:  # the cross-area one: wherever no area declares its own
                tag = MetricTag(key, None, frozenset(a for a in owners[key] if a))
        if tag not in seen:
            seen.add(tag)
            out.append(tag)
    return out


def example_metric_hits(ex: dict[str, Any], wanted: Iterable[Any], area: Optional[str] = None) -> int:
    """How many of the `wanted` metrics (`MetricTag`s, or bare names) the example is tagged with.
    `area` is the example's subject area, None for a cross-area example."""
    tags = {metric_tag_key(n) for n in example_metrics(ex)}
    hits = 0
    for w in wanted:
        t = w if isinstance(w, MetricTag) else MetricTag(metric_tag_key(w))
        if t.key in tags and (t.areas is None or area in t.areas) and area not in t.excluded:
            hits += 1
    return hits


# ---------------------------------------------------------------------------
# Shared enums / literals
# ---------------------------------------------------------------------------

# Simple, provider-neutral column types (mirrors the legacy agami.type set).
ColumnType = Literal[
    "string",
    "integer",
    "decimal",
    "float",
    "boolean",
    "date",
    "timestamp",
    "time",
    "json",
    "array",
    "uuid",
    "bytes",
]

Confidence = Literal["confirmed", "inferred", "proposed"]
ReviewState = Literal["unreviewed", "approved", "rejected", "stale", "not_applicable"]
# How a column may be aggregated when used as a MEASURE. Column-INTRINSIC only:
# semi-additivity (additive over some dimensions but not others — e.g. an account
# balance is summable across accounts but NOT across time) is a column×dimension
# property and lives on the metric as `non_additive_dimensions`, NOT here.
#   additive     → SUM is meaningful (amount, quantity, revenue). Semi-additive measures
#                  are ALSO `additive` here — the time exception is declared on the metric.
#   averageable  → AVG/MIN/MAX meaningful, SUM is NOT (unit_price, rate, ratio, score).
#   dimension    → not a measure; a grouping key (ids, codes, year, zip) — never aggregated.
#   unknown      → not yet classified (legacy models, or the heuristic was unsure). Never
#                  enforced against — the enforcement layer only acts on a definite class.
Aggregation = Literal["additive", "averageable", "dimension", "unknown"]
# How a SEMI-ADDITIVE metric is collapsed over a dimension it can't be summed across
# (almost always time): take the period-end (`last`) / period-start (`first`) value, or an
# `average`/`min`/`max`. None on a metric with `non_additive_dimensions` means "don't sum
# over them — refuse/warn rather than auto-collapse."
SemiAdditiveAgg = Literal["last", "first", "average", "min", "max"]
# Provenance of a table/column `description` (NOT a sign-off gate — advisory only).
#   None    → unknown / legacy; treated as trusted, never surfaced for confirmation
#   human   → written or edited by a person; trusted
#   ai_unvalidated → AI-generated, not yet confirmed in an accepted answer
#   ai_validated   → AI-generated, confirmed by a human (via a receipt or explicitly)
#   ai_unknown     → the AI looked at an opaque column (e.g. `xyz`, `v_1`) and could NOT
#                    determine its meaning. Description stays empty; flagged so a human can
#                    fill it in. The inverse of ai_unvalidated: "I don't know" vs "I guessed".
# Descriptions earn trust through USE: agami-query surfaces an `ai_unvalidated` description in
# the answer receipt when the query actually used that column, so the human confirms it in
# context instead of rubber-stamping a giant list. An `ai_unknown` column used in an answer
# is surfaced the same way ("I used `xyz` but don't know what it is — is this right?").
DescriptionSource = Literal["human", "ai_unvalidated", "ai_validated", "ai_unknown", "metadata"]
# What a placeholder value stands for (#445): an unknown member, a still-open row, or nothing set.
PlaceholderMeaning = Literal["unknown", "current", "not_set"]
Cardinality = Literal["many_to_one", "one_to_many", "one_to_one"]
JoinType = Literal["INNER", "LEFT", "RIGHT", "FULL", "CROSS"]
# `federated` is metric-only (a cross-datasource metric fans across engines and reconciles the
# pieces in-memory, F16 / ACE-073). The join types (Relationship / CrossDatasourceRelationship)
# reject it; CrossDatasourceMetric requires it.
Executable = Literal["same_engine", "split", "informational", "federated"]
SourceType = Literal["table", "sql"]
StorageType = Literal[
    "PostgreSQL",
    "MySQL",
    "Snowflake",
    "BigQuery",
    "Redshift",
    "SQLite",
    "DuckDB",
    "SQLServer",
    "Databricks",
    "Trino",
    "Oracle",
]
# Supabase is hosted PostgreSQL — it maps to storage_type="PostgreSQL", not a
# distinct value (same wire protocol, driver, and catalog).


class _Base(BaseModel):
    """Base config shared by every v2 model: forbid unknown keys, strip strings."""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


# ---------------------------------------------------------------------------
# Trust block — carried by relationships (and reusable elsewhere)
# ---------------------------------------------------------------------------


class TrustBlock(_Base):
    """Attribution + review state. Parity requirement: intra- and cross-area
    relationships both carry this. `signed_off_*` become required once a thing
    is `approved` (enforced in validator.py, which can see the whole model)."""

    confidence: Confidence = "proposed"
    review_state: ReviewState = "unreviewed"
    signed_off_by: Optional[str] = None
    signed_off_at: Optional[str] = None
    signed_off_role: Optional[str] = None
    # Provenance: set by the migration tool so re-runs are idempotent.
    migrated_from: Optional["MigratedFrom"] = None


class MigratedFrom(_Base):
    """Idempotency marker emitted by the migration tool. Each migrated item
    records where it came from so a second migration run is a no-op."""

    source_file: str
    source_line_hash: Optional[str] = None
    tool_version: Optional[str] = None


# ---------------------------------------------------------------------------
# Storage Connection (physical layer)
# ---------------------------------------------------------------------------


class StorageConnection(_Base):
    """Physical storage: where the data lives + how to reach it. No conventions,
    no rules, no entity definitions — purely physical. `storage_config` values
    are env-var *names* or references, never literal secrets."""

    name: str
    storage_type: StorageType
    storage_config: dict[str, Any] = Field(default_factory=dict)
    storage_type_override: Optional[str] = None
    entity_metadata_config: Optional[dict[str, Any]] = None


# ---------------------------------------------------------------------------
# Column
# ---------------------------------------------------------------------------


class ForeignKey(_Base):
    """FK target. Supports the standard simple form plus the polymorphic
    discriminator pattern (discriminator_column + target_tables + where)."""

    table: Optional[str] = None
    column: Optional[str] = None
    # Polymorphic FK: the value of `discriminator_column` selects which of
    # `target_tables` this row points at.
    discriminator_column: Optional[str] = None
    target_tables: Optional[list[str]] = None
    where: Optional[str] = None

    @model_validator(mode="after")
    def _shape(self) -> "ForeignKey":
        is_polymorphic = self.discriminator_column is not None or self.target_tables is not None
        if is_polymorphic:
            if not self.target_tables:
                raise ValueError("polymorphic foreign_key requires non-empty target_tables")
        else:
            if not (self.table and self.column):
                raise ValueError("simple foreign_key requires both table and column")
        return self

    @property
    def is_polymorphic(self) -> bool:
        return self.discriminator_column is not None or bool(self.target_tables)


class DenormalizedFrom(_Base):
    """This column mirrors a value reachable via FK; the MCP can skip the join."""

    table: str
    column: str
    via: Optional[str] = None
    where: Optional[str] = None
    freshness: Optional[str] = None


class Placeholder(_Base):
    """A stored value that stands in for something else (#445): `-99999`, `9999-12-31`, `'-'`.

    Introspection proposes it (`review_state: unreviewed`, no `meaning`) and a person says what it
    means; approving records the meaning with that person's sign-off, rejecting says it is real data
    so a refresh doesn't ask again. Only an approved entry is served, and nothing filters a query."""

    # Exactly as stored, never trimmed: `''` and `' - '` are different values.
    value: constr(strip_whitespace=False)
    meaning: Optional[PlaceholderMeaning] = None
    reason: str = ""  # the shape introspection saw, e.g. "a date more than 50 years ahead"
    rows: Optional[int] = None
    confidence: Confidence = "proposed"
    review_state: ReviewState = "unreviewed"
    signed_off_by: Optional[str] = None
    signed_off_at: Optional[str] = None
    signed_off_role: Optional[str] = None


class Column(_Base):
    name: str
    type: ColumnType
    description: str = ""
    # provenance of `description` — drives "earn trust through use" (advisory, not a gate)
    description_source: Optional[DescriptionSource] = None
    primary_key: bool = False
    foreign_key: Optional[ForeignKey] = None
    # enum semantics: maps stored value -> human meaning. The stored value is kept exactly, never
    # trimmed (#517): a query must match 'Open ' to find those rows.
    choice_field: Optional[dict[constr(strip_whitespace=False), str]] = None
    # How this column may be aggregated as a measure (additive / averageable / dimension).
    # Set by an introspection heuristic, refined by the curator. Consumed by the query-time
    # enforcement layer (e.g. refuse SUM of an `averageable` price, or AVG of a `dimension`
    # id). `unknown` is never enforced against. See the `Aggregation` literal above.
    aggregation: Aggregation = "unknown"
    sensitive: bool = False
    # declarative cleaning/transform SQL (regexp_replace, TO_TIMESTAMP, …)
    value_transform: Optional[str] = None
    # Display unit for the column's values. A currency ISO code (INR/USD/EUR/…),
    # optionally scaled and/or a rate (USD_millions, USD/day — grammar in units.py),
    # drives a deterministic symbol + grouping in the formatter/chart renderer;
    # other units (cents, percent, days, ms) surface as a label. This is the
    # structured home for the onboarding "what currency are these in?" answer —
    # beats a prose caveat the LLM has to re-interpret on every query.
    unit: Optional[str] = None
    # How a date/time value is ENCODED in storage, when the column type doesn't
    # already say it (sniffed at introspection). Drives deterministic human-readable
    # rendering: epoch_s/epoch_ms/epoch_us/epoch_ns (integer Unix time → UTC datetime),
    # yyyymmdd (integer 20240115 → date), iso8601 (string). None for native
    # date/timestamp columns (the DB already returns a readable value).
    date_format: Optional[str] = None
    # Timezone the column's timestamps are in, when known. Epoch is always "UTC";
    # a native TIMESTAMPTZ may carry an offset; a naive TIMESTAMP is "naive" (no tz
    # stored). Surfaced so answers can state it and SQL converts correctly.
    timezone: Optional[str] = None
    # The collation the column declares for itself, as the catalog names it (`NOCASE`), when it is
    # not the engine's default. None is the default, or an engine this is not read on. A key is
    # unique under the collation it was enforced with, and a join comparing it under another one can
    # match several of its rows, so the receipt does not take such a join's key on trust (#595).
    collation: Optional[str] = None
    denormalized_from: Optional[DenormalizedFrom] = None
    caveats: list[str] = Field(default_factory=list)
    placeholders: list[Placeholder] = Field(default_factory=list)
    # curation/trust — structure is trusted by default (introspected); the curator
    # sets review_state='rejected' via /agami-model to exclude a column from the
    # runtime, or signs off enriched detail via /agami-model.
    confidence: Confidence = "confirmed"
    review_state: ReviewState = "approved"
    signed_off_by: Optional[str] = None
    signed_off_at: Optional[str] = None
    signed_off_role: Optional[str] = None

    @field_validator("caveats")
    @classmethod
    def _caveats_nonempty(cls, v: list[str]) -> list[str]:
        for c in v:
            if not c or not c.strip():
                raise ValueError("caveats entries must be non-empty strings")
        return v

    @model_serializer(mode="wrap")
    def _omit_empty_placeholders(self, handler: Any) -> Any:
        # Left out when empty so a column without any dumps as before; an older release forbids the key.
        data = handler(self)
        if isinstance(data, dict) and not data.get("placeholders"):
            data.pop("placeholders", None)
        return data

    def served_placeholders(self) -> list[Placeholder]:
        """The placeholders a person has given a meaning to."""
        return [p for p in self.placeholders if p.review_state == "approved" and p.meaning]


# ---------------------------------------------------------------------------
# Table
# ---------------------------------------------------------------------------


class IndexHint(_Base):
    columns: list[str]
    is_unique: bool = False


# A table the catalog cannot size (a view keeps no statistics) is counted by the build only up to this
# many rows, the largest line any size guard draws. Past it, the model records ROW_COUNT_CAP + 1: a lower
# bound, never a measured size, so every guard reads the table as large and nothing says it holds exactly
# that many rows. When the count fails, the build treats the table as large but writes no size, so it
# reads as "size unknown" rather than "at least". No key of its own, so an older reader takes the model.
ROW_COUNT_CAP = 5_000_000


def rows_text(rows: int) -> str:
    """A table's recorded size in words: `about 1,234 rows`, or `at least 5,000,000 rows` for the cap."""
    return f"at least {ROW_COUNT_CAP:,} rows" if rows == ROW_COUNT_CAP + 1 else f"about {rows:,} rows"


class PerformanceHints(_Base):
    estimated_row_count: Optional[int] = None
    # ISO-8601 UTC timestamp of when `estimated_row_count` was last measured (introspection
    # time). Lets the trust receipt show "≈N rows (estimated as of <date>)" so a reader knows
    # the count is a point-in-time estimate, not a live COUNT(*).
    estimated_row_count_at: Optional[str] = None
    recommended_filters: list[str] = Field(default_factory=list)
    indexes: list[IndexHint] = Field(default_factory=list)


class Table(_Base):
    """Canonical table definition (lives in a subject area's tables_defined[])."""

    name: str
    schema_name: Optional[str] = Field(default=None, alias="schema")
    storage_connection: Optional[str] = None

    source_type: SourceType = "table"
    sql: Optional[str] = None  # required when source_type == "sql"

    # composite-key-aware primary key; the source of truth for grain.
    grain: list[str] = Field(default_factory=list)
    # Every other unique key the database declares, one list of columns per key. Read by join
    # cardinality: a join on the whole of one is one row per value, like a join on the grain.
    unique_keys: list[list[str]] = Field(default_factory=list)
    description: str = ""  # ONE line — what is this table
    # provenance of `description` — drives "earn trust through use" (advisory, not a gate)
    description_source: Optional[DescriptionSource] = None

    # DESCRIPTIVE, NOT ENFORCED (ACE-042). Declaring a filter here states what the org means by
    # this table (`{alias}.is_deleted = false`); it is business logic, not a disclosure control.
    # It is not AND-ed into a statement before execution, so write the filter into the query
    # yourself. ACE-099 made the outcome visible rather than the injection: the receipt reports,
    # per table REFERENCE, which of these a statement applied, omitted, or left undetermined —
    # scoped, so a filter satisfied inside a CTE body is not credited to the read outside it.
    default_filters: list[str] = Field(
        default_factory=list,
        # Spec ids stay in the comment above rather than in `description`, which serializes into
        # the published JSON schema and ships to clients where an id resolves to nothing.
        description="Declared row filters for this table. Descriptive only: not applied to your "
                    "SQL. The receipt reports, per table reference, which ones the statement "
                    "applied and which it omitted.",
    )
    caveats: list[str] = Field(default_factory=list)

    parent_table: Optional[str] = None
    child_table: Optional[str] = None

    performance_hints: Optional[PerformanceHints] = None

    # logical column groupings; REQUIRED on deep tables (enforced in validator).
    column_groups: dict[str, list[str]] = Field(default_factory=dict)
    # OPTIONAL one-line gloss per column-group name (e.g. {"references": "FK columns linking
    # to other tables"}). Lets the explorer/MCP explain a group instead of showing a bare key.
    # Keys SHOULD be a subset of column_groups; extras are ignored, missing ones just render
    # without a description.
    column_group_descriptions: dict[str, str] = Field(default_factory=dict)

    # importer composition hook (v2; nothing consumes it in v1).
    inherits_columns_from: Optional[str] = None

    # curation/trust — structure trusted by default; reject via /agami-model to
    # exclude the whole table from the runtime.
    confidence: Confidence = "confirmed"
    review_state: ReviewState = "approved"
    signed_off_by: Optional[str] = None
    signed_off_at: Optional[str] = None
    signed_off_role: Optional[str] = None

    columns: list[Column] = Field(default_factory=list)

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True, populate_by_name=True)

    @model_validator(mode="after")
    def _source_shape(self) -> "Table":
        if self.source_type == "sql" and not (self.sql and self.sql.strip()):
            raise ValueError(f"table {self.name!r}: source_type='sql' requires a non-empty sql field")
        if self.source_type == "table" and self.sql:
            raise ValueError(f"table {self.name!r}: sql must be empty when source_type='table'")
        return self

    @model_validator(mode="after")
    def _unique_keys_resolve(self) -> "Table":
        names = self.column_names()
        for key in self.unique_keys:
            if not key or len(set(key)) != len(key):
                raise ValueError(f"table {self.name!r}: unique_keys entry {key} must name distinct columns")
            missing = [c for c in key if c not in names]
            if missing:
                raise ValueError(f"table {self.name!r}: unique_keys names unknown column(s) {missing}")
        return self

    @model_serializer(mode="wrap")
    def _omit_empty_unique_keys(self, handler: Any) -> Any:
        # Left out when empty so a table without one dumps as before; an older release forbids the key.
        data = handler(self)
        if isinstance(data, dict) and not data.get("unique_keys"):
            data.pop("unique_keys", None)
        return data

    @field_validator("caveats")
    @classmethod
    def _caveats_nonempty(cls, v: list[str]) -> list[str]:
        for c in v:
            if not c or not c.strip():
                raise ValueError("caveats entries must be non-empty strings")
        return v

    # --- convenience accessors used by loader/validator ---

    def unique_on(self, columns: Iterable[str]) -> bool:
        """Whether `columns` are exactly the grain or exactly one unique key: one row per value.
        Case-insensitive, since a catalog and a statement can spell one column two ways."""
        cols = {c.lower() for c in columns}
        if not cols:
            return False
        keys = [self.grain, *self.unique_keys]
        return any(key and {k.lower() for k in key} == cols for key in keys)

    def column_names(self) -> set[str]:
        return {c.name for c in self.columns}

    def get_column(self, name: str) -> Optional[Column]:
        for c in self.columns:
            if c.name == name:
                return c
        return None

    @property
    def is_deep(self) -> bool:
        """Deep tables (>= ~30 columns) must declare column_groups."""
        return len(self.columns) >= DEEP_TABLE_COLUMN_THRESHOLD


DEEP_TABLE_COLUMN_THRESHOLD = 30


# ---------------------------------------------------------------------------
# TableRef (subject-area membership reference)
# ---------------------------------------------------------------------------


class TableRef(_Base):
    """A subject area references tables via TableRefs, not by duplicating them.
    `expose_column_groups` scopes which of the canonical table's column_groups
    are visible in *this* area (lets one wide table appear in several areas with
    different views). None => all columns visible."""

    storage_connection: str
    schema_name: Optional[str] = Field(default=None, alias="schema")
    table: str
    expose_column_groups: Optional[list[str]] = None

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True, populate_by_name=True)


# ---------------------------------------------------------------------------
# Entity
# ---------------------------------------------------------------------------


class EntityMapping(_Base):
    table: str
    column: str
    primary: bool = False
    default_filter: Optional[str] = None


class Entity(_Base):
    name: str
    plural: Optional[str] = None
    other_names: list[str] = Field(default_factory=list)
    description: str = ""
    maps_to: list[EntityMapping] = Field(default_factory=list)
    # OPTIONAL display anchor — the single table to file this entity under in the explorer/MCP.
    # An entity maps to many tables by design (`maps_to`); this just names the one a reader
    # would consider its home (usually the primary mapping's table). None = list it un-anchored.
    primary_table: Optional[str] = None
    # declarative opaque-literal identification (provider-neutral regex)
    value_pattern: Optional[str] = None
    value_format_hint: Optional[str] = None
    parent_entity: Optional[str] = None
    key_components: list[str] = Field(default_factory=list)
    caveats: list[str] = Field(default_factory=list)
    # rare override: force a clarifying question even when resolution is confident
    clarification_strictness: Optional[Literal["normal", "high"]] = None
    # curation/trust — entities are proposed by enrichment, so one waits in the review queue until
    # a person approves it (which stamps the signer); an omitted review_state must not read as
    # signed off (#508). Entities usable while unreviewed (Rule 2); reject to drop.
    confidence: Confidence = "confirmed"
    review_state: ReviewState = "unreviewed"
    signed_off_by: Optional[str] = None
    signed_off_at: Optional[str] = None
    signed_off_role: Optional[str] = None

    @property
    def resolved_primary_table(self) -> Optional[str]:
        """Display anchor for the explorer/MCP: the explicit `primary_table` if set, else the
        primary `maps_to` table (or the first mapping). None only when it maps to nothing — so an
        entity gets filed under a table without anyone having to set `primary_table` by hand."""
        if self.primary_table:
            return self.primary_table
        for m in self.maps_to:
            if m.primary:
                return m.table
        return self.maps_to[0].table if self.maps_to else None

    @model_validator(mode="after")
    def _one_primary(self) -> "Entity":
        if self.maps_to:
            primaries = [m for m in self.maps_to if m.primary]
            if len(primaries) > 1:
                raise ValueError(
                    f"entity {self.name!r}: at most one maps_to entry may be primary "
                    f"(found {len(primaries)})"
                )
        return self


# ---------------------------------------------------------------------------
# Metric (unified across table / DS-overlay / org-overlay levels)
# ---------------------------------------------------------------------------


MetricJoinKind = Literal["left", "inner"]


class MetricJoin(_Base):
    """How one of a metric's tables joins the others (`Metric.joins`). `table` is the side a
    `left` join keeps the other tables' rows without: a ticket never handed off still counts when
    `handoffs` is joined `left`. The key is a declared relationship's, never restated here."""

    table: str
    kind: MetricJoinKind


class Metric(_Base):
    name: str
    description: str = ""
    other_names: list[str] = Field(default_factory=list)
    # prose intent (provider-portable; never empty so the model isn't binding-only)
    calculation: str
    # per-storage_type SQL bindings, e.g. {"PostgreSQL": "COUNT(DISTINCT ...)"}
    bindings: dict[str, str] = Field(default_factory=dict)
    # display unit of the metric's output (e.g. a currency ISO code, or USD_millions /
    # USD/day — grammar in units.py) so the formatter renders results deterministically
    unit: Optional[str] = None
    source_tables: list[str] = Field(default_factory=list)
    base_metrics: list[str] = Field(default_factory=list)
    subject_areas: list[str] = Field(default_factory=list)
    # OPTIONAL display anchor — the single table this metric is primarily "about", so the
    # explorer/MCP can present it under that table. NOT ownership and NOT a scope change: a
    # metric still lives in its subject area and may join several `source_tables`; this just
    # picks the one a reader would file it under (usually source_tables[0]). None = no single
    # home (a genuinely cross-table metric); the UI then lists it un-anchored.
    primary_table: Optional[str] = None
    # Additivity (scorecard #3). A SEMI-ADDITIVE measure (account balance, inventory,
    # headcount, point-in-time subscribers) is summable across some dimensions but NOT
    # across others — almost always time. `non_additive_dimensions` names those (a column
    # name, or the shorthand "time" = any date/time grain in the query); `semi_additive_agg`
    # says how to collapse over them (period-end `last`, `average`, …). With dims set but no
    # agg, the enforcement layer (#4) refuses/warns instead of auto-collapsing. A
    # fully-additive metric leaves both empty.
    non_additive_dimensions: list[str] = Field(default_factory=list)
    semi_additive_agg: Optional[SemiAdditiveAgg] = None
    # Second-order statistic (scorecard #1, case b): an aggregate OF an aggregate at a finer
    # grain — AVG of a daily SUM, MAX of a monthly COUNT. The binding is `OUTERAGG({base})`
    # (e.g. "AVG({daily_revenue})") and `inner_grain` names the dimension(s) the BASE metric is
    # grouped by first. The engine deterministically synthesizes the CTE (compute the base at
    # `inner_grain`, then apply the outer aggregate) — illegal AVG(SUM(...)) is never emitted.
    # Empty for first-order / case-(a) metrics.
    inner_grain: list[str] = Field(default_factory=list)
    # How the metric's tables join, when the binding reads more than one: the binding names
    # columns, not joins, and an outer join's null-extended rows can change the figure, so without
    # this a receipt cannot credit a statement that joined them (#42). Each entry names one of
    # `source_tables` and the kind of join that brings it in; the key is the declared
    # relationship's. Empty = not said, and an outer join over the binding stays unconfirmed.
    joins: list[MetricJoin] = Field(default_factory=list)
    business_question: Optional[str] = None
    # what the formula does not cover ("gives no value when the start date is missing"), kept out
    # of description/calculation so it is served as a warning rather than read as the definition
    caveats: list[str] = Field(default_factory=list)
    confidence: Confidence = "proposed"
    source: Optional[str] = None
    review_state: ReviewState = "unreviewed"
    # sign-off attribution (Rule 1: metrics require sign-off before runtime use)
    signed_off_by: Optional[str] = None
    signed_off_at: Optional[str] = None
    signed_off_role: Optional[str] = None

    @field_validator("calculation")
    @classmethod
    def _calc_nonempty(cls, v: str) -> str:
        if not v or not v.strip():
            raise ValueError("metric calculation (prose intent) must be non-empty")
        return v

    @field_validator("caveats")
    @classmethod
    def _caveats_nonempty(cls, v: list[str]) -> list[str]:
        for c in v:
            if not c or not c.strip():
                raise ValueError("caveats entries must be non-empty strings")
        return v

    @model_serializer(mode="wrap")
    def _omit_empty_optional_lists(self, handler: Any) -> Any:
        # A metric without caveats or joins dumps as before those fields existed, so the file still loads on an
        # older agami-core, which forbids unknown keys.
        data = handler(self)
        if isinstance(data, dict):
            for key in ("caveats", "joins"):
                if not data.get(key):
                    data.pop(key, None)
        return data

    @model_validator(mode="after")
    def _joins_name_own_tables(self) -> "Metric":
        # A join kind for a table the metric does not read says nothing about its figure, and two
        # kinds for one table cannot both hold.
        own = {t.lower() for t in self.source_tables}
        seen: set = set()
        for j in self.joins:
            key = j.table.lower()
            if key not in own:
                raise ValueError(f"metric {self.name!r}: joins names {j.table!r}, which is not "
                                 f"one of its source_tables {self.source_tables}")
            if key in seen:
                raise ValueError(f"metric {self.name!r}: joins may name {j.table!r} only once")
            seen.add(key)
        return self

    @model_validator(mode="after")
    def _semi_additive_coherent(self) -> "Metric":
        # "how to collapse over a non-additive dimension" is meaningless without naming
        # the dimension(s). (The reverse is fine: dims without an agg = refuse to sum.)
        if self.semi_additive_agg and not self.non_additive_dimensions:
            raise ValueError(
                "semi_additive_agg is set but non_additive_dimensions is empty — name the "
                "dimension(s) the metric can't be summed over (e.g. [\"time\"])"
            )
        return self

    @property
    def described(self) -> bool:
        """True when `description` says something the metric's name does not (#406).

        `description` is the one-line label `metric_index` shows and the metric search matches, so
        an empty one — or the name in words, "Incident count" for `incident_count` — tells the agent
        nothing the key did not. Such a metric is left out of `metric_index` and flagged by the
        validator; its table's schema reply still returns it in full.

        Words are Unicode letters and digits (`[^\\W_]`, which still splits on `_`): an ASCII-only
        pattern read a description written wholly in another script as empty. It has to add a word
        the name does not have — filler and plural endings aside — so "The revenue", "Count of
        incidents" for `incident_count`, and "Revenue" for `gross_revenue` all restate the name."""
        return bool(_label_words(self.description) - _label_words(self.name))


# ---------------------------------------------------------------------------
# Relationship (intra-subject-area)
# ---------------------------------------------------------------------------


class Relationship(_Base):
    """A join edge. Either the simple FK form (from_column + to_column) OR the
    `on:` SQL-expression escape hatch — exactly one (enforced below). Carries a
    REQUIRED cardinality (the fan-trap detector consumes it) and the full trust
    block."""

    from_table: str
    to_table: str
    from_column: Optional[str] = None
    to_column: Optional[str] = None
    # Schema (namespace) each endpoint lives in. Stamped at introspection so a join that
    # spans two schemas of the same DB is visible AS cross-schema, and so two schemas that
    # each have a same-named table don't get silently conflated. None for schema-less DBs
    # (SQLite) or models written before schema-qualified relationships shipped.
    from_schema: Optional[str] = None
    to_schema: Optional[str] = None
    # SQL-expression escape hatch (CAST, compound, function-based joins).
    on: Optional[str] = None
    join_type: JoinType = "LEFT"
    # REQUIRED — no default. cardinality the planner needs.
    relationship: Cardinality
    executable: Executable = "same_engine"
    description: str = ""
    # DEPRECATED — accepted, never populated, never served.
    #
    # No code path anywhere writes it: it was `setdefault`-ed empty when an edge was generated and
    # left that way, including in the sample model this product ships (twelve edges, twelve empty
    # lists). It is a natural-language field, so it could only come from LLM enrichment, and that
    # pass covers subject areas and tables but not edges. `get_datasource_schema` used to project
    # it onto every cross-area edge, so a long edge list carried a fraction of its length in
    # distinct facts; that tier is an adjacency map now, and the `dataset_names` tier drops the
    # field from each edge it emits.
    #
    # Kept DECLARED rather than deleted: these models `forbid` unknown keys, so removing the field
    # would fail every model already on disk that carries `for_questions_about: []` — which is what
    # generation wrote, so that is most of them. Dropping it needs a format migration, not an edit.
    for_questions_about: list[str] = Field(default_factory=list)

    # trust block (flattened for ergonomic YAML authoring)
    confidence: Confidence = "proposed"
    review_state: ReviewState = "unreviewed"
    signed_off_by: Optional[str] = None
    signed_off_at: Optional[str] = None
    signed_off_role: Optional[str] = None
    migrated_from: Optional[MigratedFrom] = None

    @model_validator(mode="after")
    def _completeness(self) -> "Relationship":
        # Defense-in-depth: `federated` is for cross-datasource METRICS only (ACE-073). A join edge
        # can never be federated — reject it here so one can't even be constructed by hand.
        if self.executable == "federated":
            raise ValueError(
                f"relationship {self.from_table}->{self.to_table}: executable='federated' is for "
                "cross-datasource metrics only, not a join edge; use 'same_engine'/'split'/'informational'"
            )
        # Exactly one of (from_column + to_column) OR (on:).
        simple = self.from_column is not None and self.to_column is not None
        partial_simple = (self.from_column is not None) ^ (self.to_column is not None)
        has_on = self.on is not None and self.on.strip() != ""
        if partial_simple and not has_on:
            raise ValueError(
                f"relationship {self.from_table}->{self.to_table}: simple form requires "
                "BOTH from_column and to_column"
            )
        if simple and has_on:
            raise ValueError(
                f"relationship {self.from_table}->{self.to_table}: specify exactly one of "
                "(from_column + to_column) OR (on:), not both"
            )
        if not simple and not has_on:
            raise ValueError(
                f"relationship {self.from_table}->{self.to_table}: must specify either "
                "(from_column + to_column) OR (on:)"
            )
        return self

    @property
    def cross_schema(self) -> bool:
        """True when this edge joins two different schemas (both endpoints stamped).
        These are architectural claims worth a human glance — the Review tab badges them."""
        return bool(self.from_schema and self.to_schema and self.from_schema != self.to_schema)


class CrossSubjectAreaRelationship(Relationship):
    """Org-level edge between two subject areas. Same shape as Relationship plus
    the area endpoints. Trust-block parity is inherited (Gap 1)."""

    from_subject_area: str
    to_subject_area: str


# ---------------------------------------------------------------------------
# Cross-datasource relationship (deployment-level bridge, F16 / ACE-072)
# ---------------------------------------------------------------------------


class CrossDatasourceRelationship(_Base):
    """A bridge between two SEPARATE datasources: "this key here is the same entity as
    that key there" (e.g. ``accounts.account_key`` in a CRM = ``customers.account_key`` in
    an ERP). It lives on the deployment-level ``OrgRecord`` — a cross-datasource edge can't
    belong to a single per-profile ``Datasource`` — and is what F16's cross-datasource metrics
    resolve through.

    A standalone ``_Base`` rather than a subclass of ``Relationship``: that class hard-requires a
    single ``from_table``/``from_column`` + a *required* ``Cardinality`` and runs a completeness
    validator that has no meaning across two engines. Here the endpoints are ``schema.table``
    datasets with (possibly composite) key columns, and cardinality is optional."""

    # endpoints — each names a datasource, a ``schema.table`` dataset, and the join key column(s)
    from_datasource: str
    to_datasource: str
    from_dataset: str  # a "schema.table" string, resolved against the from_datasource's model
    to_dataset: str
    from_columns: list[str]
    to_columns: list[str]

    # A cross-datasource edge crosses two engines by definition, so it is never ``same_engine``
    # (rejected below). Reuses the existing ``Executable`` literal — no ``federated`` value (ACE-073).
    executable: Executable = "split"
    # Cardinality is optional here (unlike Relationship): a bridge is often a bare identity link.
    relationship: Optional[Cardinality] = None
    description: str = ""
    # Carried from a legacy migration when present; otherwise anonymous (identified by its endpoints).
    name: Optional[str] = None

    # trust block (flattened for ergonomic YAML authoring) — copied from Relationship for parity.
    confidence: Confidence = "proposed"
    review_state: ReviewState = "unreviewed"
    signed_off_by: Optional[str] = None
    signed_off_at: Optional[str] = None
    signed_off_role: Optional[str] = None
    migrated_from: Optional[MigratedFrom] = None

    @model_validator(mode="after")
    def _endpoints(self) -> "CrossDatasourceRelationship":
        # same_engine is structurally impossible for a cross-datasource edge — the deployment
        # validator re-asserts this with the whole model in view, but reject it here too so a
        # hand-authored bridge can't even be constructed with it.
        if self.executable == "same_engine":
            raise ValueError(
                "cross-datasource relationship cannot be executable='same_engine' "
                "(two datasources are two engines); use 'split' or 'informational'"
            )
        # `federated` is metric-only (ACE-073) — a bridge is a join edge, never a metric; reject it
        # here too so a hand-authored bridge can't smuggle in the metric-only value.
        if self.executable == "federated":
            raise ValueError(
                "cross-datasource relationship cannot be executable='federated' "
                "(federated is for cross-datasource metrics only); use 'split' or 'informational'"
            )
        if not self.from_columns or not self.to_columns:
            raise ValueError("cross-datasource relationship requires non-empty from_columns and to_columns")
        if len(self.from_columns) != len(self.to_columns):
            raise ValueError(
                "cross-datasource relationship requires from_columns and to_columns of equal length "
                f"(got {len(self.from_columns)} vs {len(self.to_columns)})"
            )
        return self

    @property
    def endpoint_key(self) -> tuple:
        """The identity tuple used to de-duplicate bridges merged from several sources
        (inline + sidecar + legacy migration), so a re-load never duplicates an edge."""
        # Direction-sensitive BY DESIGN: a reverse B->A edge is a distinct declared bridge, not a
        # duplicate of A->B — so the from/to halves are NOT order-normalized here.
        return (
            self.from_datasource,
            self.from_dataset,
            tuple(self.from_columns),
            self.to_datasource,
            self.to_dataset,
            tuple(self.to_columns),
        )


# ---------------------------------------------------------------------------
# Cross-datasource metric (deployment-level, F16 / ACE-073)
# ---------------------------------------------------------------------------


class SubMeasure(_Base):
    """One "piece" of a cross-datasource metric: a per-key number computed INSIDE a single
    datasource. ``binding`` is the native SQL producing that number grouped to ``grain`` (the local
    key column(s) it groups by — a list, mirroring the bridge's composite-key support), and ``alias``
    names the output so the parent metric's ``combine`` formula has something to reference. Running
    it is ACE-074's job; here it is only recorded."""

    datasource: str
    binding: str
    # local key column(s) this piece groups by; a list to match the bridge's composite-key support.
    grain: list[str] = Field(default_factory=list)
    alias: str


class CrossDatasourceMetric(_Base):
    """A metric that stitches pieces from DIFFERENT datasources into one number, lined up per key
    (F16 / ACE-073). Each ``SubMeasure`` produces a per-key number inside one datasource;
    ``reconcile_on`` is the shared key they line up on (resolved through a declared
    ``CrossDatasourceRelationship`` bridge); ``combine`` is a ``{alias}``-style formula over the
    pieces — the SAME placeholder mechanism derived metrics use (``derived.py``), so it can be checked
    without running any SQL. Like the bridge it lives on the deployment-level ``OrgRecord``: a metric
    spanning datasources can't belong to a single per-profile model.

    This spec only RECORDS and CHECKS such a metric — fanning out the pieces, reconciling on the key,
    and evaluating ``combine`` is ACE-074. Mirrors ``Metric`` for ``name``/``calculation``/``other_names``
    and ``CrossDatasourceRelationship`` for the flattened trust block."""

    name: str  # required — also the dedup key on load (unlike a bridge, which is anonymous)
    # prose intent (provider-portable; never empty) — mirrors Metric.calculation.
    calculation: str
    sub_measures: list[SubMeasure] = Field(default_factory=list)
    # the shared key column(s) the pieces line up on (e.g. ["account_key"]); resolved through a bridge.
    reconcile_on: list[str] = Field(default_factory=list)
    # a `{alias}`-style formula over the sub-measure aliases, e.g. "{crm_revenue} - {erp_ar}".
    combine: str = ""
    # `federated` is the ONLY valid value here (rejected on the join types) — required below.
    executable: Executable = "federated"
    other_names: list[str] = Field(default_factory=list)

    # trust block (flattened for ergonomic YAML authoring) — copied from CrossDatasourceRelationship.
    confidence: Confidence = "proposed"
    review_state: ReviewState = "unreviewed"
    signed_off_by: Optional[str] = None
    signed_off_at: Optional[str] = None
    signed_off_role: Optional[str] = None
    migrated_from: Optional[MigratedFrom] = None

    @field_validator("calculation")
    @classmethod
    def _calc_nonempty(cls, v: str) -> str:
        # Same backend-neutrality rule as Metric.calculation: prose intent is never empty, so the
        # metric isn't binding-only (a reviewer can always read what it means).
        if not v or not v.strip():
            raise ValueError("cross-datasource metric calculation (prose intent) must be non-empty")
        return v

    @property
    def source_datasources(self) -> list[str]:
        """The distinct datasources of the pieces, in first-seen order. Computed (not stored) so it
        can never drift from ``sub_measures``."""
        out: list[str] = []
        for sm in self.sub_measures:
            if sm.datasource not in out:
                out.append(sm.datasource)
        return out

    @model_validator(mode="after")
    def _shape(self) -> "CrossDatasourceMetric":
        # federated is structurally required here (it's what makes this a cross-engine metric rather
        # than a join edge) — the join types reject the same value from the other direction.
        if self.executable != "federated":
            raise ValueError(
                f"cross-datasource metric {self.name!r}: executable must be 'federated' "
                f"(got {self.executable!r})"
            )
        if len(self.sub_measures) < 2:
            raise ValueError(
                f"cross-datasource metric {self.name!r}: requires >= 2 sub_measures "
                f"(a cross-datasource metric spans at least two pieces); got {len(self.sub_measures)}"
            )
        if len(self.source_datasources) < 2:
            raise ValueError(
                f"cross-datasource metric {self.name!r}: sub_measures must span >= 2 distinct "
                f"datasources (got {self.source_datasources})"
            )
        if not self.reconcile_on:
            raise ValueError(
                f"cross-datasource metric {self.name!r}: reconcile_on (the shared key) must be non-empty"
            )
        if len(set(self.reconcile_on)) != len(self.reconcile_on):
            # A duplicate would set-match a shorter bridge key (_bridge_matches_key uses set equality)
            # and skew the grain-arity check — the composite-key components must be distinct.
            raise ValueError(
                f"cross-datasource metric {self.name!r}: reconcile_on {self.reconcile_on} has duplicate "
                "key column(s) — the shared-key components must be distinct"
            )
        # `combine` is the formula that stitches the pieces together — a blank one is a metric that
        # combines nothing. (str_strip_whitespace turns "  " into "".) Same non-empty rule as
        # Metric.calculation, but on the composition rather than the prose.
        if not self.combine:
            raise ValueError(
                f"cross-datasource metric {self.name!r}: combine (the formula over the pieces) "
                "must be non-empty"
            )
        # Each piece groups by its LOCAL version of the composite key, so its grain must be non-empty
        # and carry exactly one column per reconcile_on component — a 2-part key needs a 2-column grain.
        for sm in self.sub_measures:
            if not sm.grain:
                raise ValueError(
                    f"cross-datasource metric {self.name!r}: sub_measure {sm.alias!r} has an empty grain "
                    "— each piece must group by its local key column(s)"
                )
            if len(sm.grain) != len(self.reconcile_on):
                raise ValueError(
                    f"cross-datasource metric {self.name!r}: sub_measure {sm.alias!r} grain {sm.grain} "
                    f"has {len(sm.grain)} column(s) but reconcile_on {self.reconcile_on} has "
                    f"{len(self.reconcile_on)} — each piece groups by its local version of the composite key"
                )
            if len(set(sm.grain)) != len(sm.grain):
                raise ValueError(
                    f"cross-datasource metric {self.name!r}: sub_measure {sm.alias!r} grain {sm.grain} "
                    "has duplicate column(s) — each key component must be distinct"
                )
        # Each piece needs a non-empty alias (str_strip_whitespace turns "  " into ""), and the
        # aliases must be unique — they are the names `combine` references, so a dupe is ambiguous.
        aliases = [sm.alias for sm in self.sub_measures]
        if any(not a for a in aliases):
            raise ValueError(
                f"cross-datasource metric {self.name!r}: every sub_measure requires a non-empty alias"
            )
        if len(set(aliases)) != len(aliases):
            raise ValueError(
                f"cross-datasource metric {self.name!r}: sub_measure aliases must be unique (got {aliases})"
            )
        return self


# ---------------------------------------------------------------------------
# Subject Area (the primary semantic unit)
# ---------------------------------------------------------------------------


class SubjectArea(_Base):
    name: str
    description: str = ""
    default_time_window: Optional[str] = None
    tables: list[TableRef] = Field(default_factory=list)
    tables_defined: list[Table] = Field(default_factory=list)
    entities: list[Entity] = Field(default_factory=list)
    metrics: list[Metric] = Field(default_factory=list)
    relationships: list[Relationship] = Field(default_factory=list)

    def defined_table(self, name: str) -> Optional[Table]:
        for t in self.tables_defined:
            if t.name == name:
                return t
        return None


# ---------------------------------------------------------------------------
# Datasource (top level)
# ---------------------------------------------------------------------------


class AmbiguityOption(_Base):
    """One meaning of an ambiguous question: what to call it, and how to write the SQL for it."""

    label: str
    how: str
    default: bool = False

    @field_validator("label", "how")
    @classmethod
    def _not_blank(cls, v: str) -> str:
        # The agent writes the SQL from `how`; an option without it leaves the meaning to a guess.
        if not v.strip():
            raise ValueError("must not be blank")
        return v


class Ambiguity(_Base):
    """A kind of question the model owner knows can mean more than one thing (#473).

    Guidance for the agent, not enforcement: `ask` means ask the user which option they mean before
    running SQL; `answer_and_offer` means answer with the default option, say which one was used,
    and offer the others. Either applies only when the question doesn't already settle the choice.
    `applies_to` names the tables it concerns, so a scoped schema reply carries only the entries
    for what's in scope; empty means the whole datasource.

    It can be tied more finely (#477): `columns` (`table.column`), `column_groups` (`table.group`)
    or `metrics` (metric names). Then the full entry arrives only with a reply that opens one of
    them, and every other reply that reaches it carries a signpost saying what to open. They are
    separate fields because `applies_to` already accepts `schema.table`."""

    name: str
    when: str
    options: list[AmbiguityOption]
    behaviour: Literal["ask", "answer_and_offer"] = "ask"
    applies_to: list[str] = Field(default_factory=list)
    columns: list[str] = Field(default_factory=list)
    column_groups: list[str] = Field(default_factory=list)
    metrics: list[str] = Field(default_factory=list)

    @model_serializer(mode="wrap")
    def _omit_empty_anchors(self, handler):
        # A model without the finer anchors still dumps as 0.9.16 wrote it, so it loads on a server
        # that doesn't know them (rollback safety, as for `Datasource.ambiguities`).
        d = handler(self)
        for k in ("columns", "column_groups", "metrics"):
            if isinstance(d, dict) and not d.get(k):
                d.pop(k, None)
        return d

    def anchored(self) -> bool:
        """Tied to something narrower than the whole datasource."""
        return bool(self.applies_to or self.columns or self.column_groups or self.metrics)

    @model_validator(mode="after")
    def _options(self) -> "Ambiguity":
        if len(self.options) < 2:
            raise ValueError(f"ambiguity {self.name!r} needs at least two options")
        defaults = sum(1 for o in self.options if o.default)
        if defaults > 1:
            raise ValueError(f"ambiguity {self.name!r} marks {defaults} options as default; at most one")
        if self.behaviour == "answer_and_offer" and not defaults:
            raise ValueError(f"ambiguity {self.name!r} is answer_and_offer but has no default option")
        return self


class Datasource(_Base):
    # Locally-minted, globally-unique deployment identity (F14 / ACE-056): a uuid4 hex minted ONCE at
    # agami-connect and persisted in datasource.yaml, then immutable. Optional/None so pre-F14 datasource.yaml files
    # (which have no org_id key) still load under the model's `extra="forbid"` policy. Never transmitted;
    # it only travels the day the operator exports their own DB — see F14's no-egress invariant.
    org_id: Optional[str] = None
    datasource: str  # this datasource's display name (used as the model title in the explorer/context)
    version: int = 1
    description: str = ""
    # None until someone says (ACE-182): a January written by default was never questioned, and an
    # organisation whose year starts in another month was answered on the calendar year.
    fiscal_year_start_month: Optional[int] = None
    # True once a person gave it. Older builds wrote January unasked, so a January on file without
    # this is still a question; any other month on file was someone's answer.
    fiscal_year_start_confirmed: bool = False
    storage_connections: list[StorageConnection] = Field(default_factory=list)
    subject_areas: list[SubjectArea] = Field(default_factory=list)
    cross_subject_area_relationships: list[CrossSubjectAreaRelationship] = Field(
        default_factory=list
    )
    # cross-cutting entities/metrics that unify multiple subject areas
    cross_subject_area_entities: list[Entity] = Field(default_factory=list)
    cross_subject_area_metrics: list[Metric] = Field(default_factory=list)
    # domain glossary: term -> one-line definition (e.g. "MRR": "monthly recurring revenue").
    # Enrichment fills this from decoded abbreviations + choice-field legends; org_draft
    # renders it into datasource.md's "Key terminology", and it feeds NL→SQL as context.
    # The structured home means it survives a datasource.md regeneration (a prose section
    # the LLM has to remember to write does not).
    key_terminology: dict[str, str] = Field(default_factory=dict)
    # Questions the owner knows are ambiguous, and what the agent should do about each (#473).
    ambiguities: list[Ambiguity] = Field(default_factory=list)

    @model_serializer(mode="wrap")
    def _omit_empty_ambiguities(self, handler: Any) -> Any:
        # Left out of every dump when empty, so a model with none declared serializes exactly as it
        # did before this field existed. An older agami-core forbids unknown keys, and a stored model
        # carrying `ambiguities: []` would stop it loading after a rollback. An unasked fiscal start
        # is left out for the same reason: an older core reads a missing one as January, a null not at all.
        data = handler(self)
        if isinstance(data, dict) and not data.get("ambiguities"):
            data.pop("ambiguities", None)
        if isinstance(data, dict) and data.get("fiscal_year_start_month", 0) is None:
            data.pop("fiscal_year_start_month")
        if isinstance(data, dict) and not data.get("fiscal_year_start_confirmed", True):
            data.pop("fiscal_year_start_confirmed")
        return data

    def fiscal_year_start_unasked(self) -> bool:
        return not self.fiscal_year_start_confirmed and self.fiscal_year_start_month in (None, 1)

    @field_validator("fiscal_year_start_month")
    @classmethod
    def _fy_month(cls, v: Optional[int]) -> Optional[int]:
        if v is not None and not 1 <= v <= 12:
            raise ValueError("fiscal_year_start_month must be 1..12")
        return v

    def subject_area(self, name: str) -> Optional[SubjectArea]:
        for sa in self.subject_areas:
            if sa.name == name:
                return sa
        return None

    def storage_connection(self, name: str) -> Optional[StorageConnection]:
        for sc in self.storage_connections:
            if sc.name == name:
                return sc
        return None


# ---------------------------------------------------------------------------
# Company record (F15 / ACE-067) — the deployment-level company record (OrgRecord) that
# sits ABOVE the per-datasource Datasource models. One per artifacts dir.
# ---------------------------------------------------------------------------


class DisplayConventions(_Base):
    """Company-wide, machine-actionable rendering conventions the SQL/answer path can act on
    directly rather than parse out of prose. All optional; `notes` carries free-form conventions
    that don't fit a structured slot."""

    currency: Optional[str] = None
    rounding: Optional[int] = None
    week_start: Optional[str] = None
    notes: list[str] = Field(default_factory=list)


class OrgRecord(_Base):
    """The deployment-level company record (F15). Written ONCE at ``<artifacts_dir>/organization.yaml``
    and shared across every datasource under the deployment, so company-wide facts (name, description,
    fiscal year, display conventions, glossary) live in one place instead of drifting across each
    profile's ``datasource.yaml``. ``org_id`` is F14's deployment identity, relocated here from the per-profile
    ``datasource.yaml`` (minted once, immutable, deployment-scoped — the value is preserved, never re-minted).
    Every non-id field is optional so a bare record (id only) validates; company content is authored
    later by onboarding/curation."""

    org_id: str
    name: Optional[str] = None
    description: Optional[str] = None
    fiscal_year_start_month: Optional[int] = None
    display_conventions: DisplayConventions = Field(default_factory=DisplayConventions)
    # Company-wide glossary: term -> one-line definition. Same shape as Datasource.key_terminology
    # (the established glossary type), but scoped to the COMPANY rather than a single datasource.
    glossary: dict[str, str] = Field(default_factory=dict)
    # The datasources (profile names) attached under this org. Auto-maintained: rebuilt from the profile
    # directories present on disk on every onboard/deploy, never hand-edited, so it cannot drift.
    datasources: list[str] = Field(default_factory=list)
    # Deployment-level bridges linking a key in one datasource to the same entity in another (F16 / ACE-072).
    # The deployment record is their home: a cross-datasource edge can't belong to a single per-profile model.
    cross_datasource_relationships: list[CrossDatasourceRelationship] = Field(default_factory=list)
    # Deployment-level metrics that stitch pieces from several datasources into one number (F16 / ACE-073).
    # Same home as the bridges (and for the same reason): a metric spanning datasources can't belong to a
    # single per-profile model. Deduped by `name` on load.
    cross_datasource_metrics: list[CrossDatasourceMetric] = Field(default_factory=list)
    # Accepted ahead of being written, so a later core can stamp them without breaking this one (#635).
    written_by: Optional[str] = None
    rewrite_needs: Optional[str] = None

    @field_validator("fiscal_year_start_month")
    @classmethod
    def _fy_month(cls, v: Optional[int]) -> Optional[int]:
        # Same 1..12 bound as Datasource, but None is allowed (an unauthored record has no fiscal year).
        if v is not None and not 1 <= v <= 12:
            raise ValueError("fiscal_year_start_month must be 1..12")
        return v


# Resolve forward references (TrustBlock.migrated_from -> MigratedFrom).
TrustBlock.model_rebuild()


__all__ = [
    # enums
    "ColumnType",
    "Confidence",
    "ReviewState",
    "Cardinality",
    "JoinType",
    "Executable",
    "SourceType",
    "StorageType",
    # models
    "TrustBlock",
    "MigratedFrom",
    "StorageConnection",
    "ForeignKey",
    "DenormalizedFrom",
    "Column",
    "IndexHint",
    "PerformanceHints",
    "Table",
    "TableRef",
    "EntityMapping",
    "Entity",
    "Metric",
    "MetricJoin",
    "MetricJoinKind",
    "Relationship",
    "CrossSubjectAreaRelationship",
    "CrossDatasourceRelationship",
    "SubMeasure",
    "CrossDatasourceMetric",
    "SubjectArea",
    "Datasource",
    "DisplayConventions",
    "OrgRecord",
    # constants
    "DEEP_TABLE_COLUMN_THRESHOLD",
]
