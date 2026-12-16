"""
Read-only / dangerous-SQL guard — the single source of truth for "is this SQL
safe to run against the user's database?".

This gate runs at the shared executor chokepoint (`execute_sql.py::main`) and as a
fail-fast pre-check in the MCP tool layer (`tools.check_read_only`), so the stdio
server, the HTTP/OAuth server, the agami-query skill, and cron are all protected
identically — not just whichever path happened to read a prose rule.

It is defense in depth at the application layer; the underlying connection is *also*
expected to run under a read-only role. The statement-shape checks are dialect-neutral;
the dangerous-function deny-list is not, so it names the side-effecting primitives of
every engine the executor dispatches to — Postgres / Redshift, MySQL, Snowflake,
Databricks, SQL Server, BigQuery, Oracle, SQLite — and not Postgres alone. Trino and DuckDB
add no entry: what they expose is reached with `CALL`, `INSTALL` or `LOAD`, which the
opening-keyword step refuses before this list is consulted.

`check_read_only(sql)` returns `None` when the SQL is a single safe read-only
statement, else a `guardrail.Refusal` carrying `rule=read_only`, the rejection text as
`detail`, and the fix for that specific rejection as `remediation`. Callers relay the
whole object rather than re-deriving a shape of their own.
"""

from __future__ import annotations

import bisect
import re
from typing import NamedTuple

from guardrail import RULE_READ_ONLY, RULE_RECON, RULE_UNPARSEABLE, Refusal, refuse

# Hard cap on SQL length. Prevents a compromised client from POSTing a multi-MB
# SQL blob that takes the parser / planner / this gate down a slow path. Real
# analytics SQL fits in ~10KB; 50KB is conservative.
_MAX_SQL_CHARS = 50_000

# One remediation per rejection, gathered here so a reviewer can audit every fix this gate hands
# back on a single screen. They are deliberately NOT one shared string: shortening a 60,000-character
# statement and dropping a `pg_read_file` call are different actions, and a generic "fix your SQL"
# would make the contract's mandatory-remediation rule vacuous — satisfied in form, useless in fact.
#
# Every entry is static prose. That is the property that keeps a refusal from becoming a
# schema-listing endpoint: a remediation built by interpolating what IS allowed would enumerate the
# declared surface to a caller who has not been granted it. The only caller-specific text any
# rejection carries lives in `detail`, and only ever echoes a token the caller itself sent.
_REMEDIATION: dict[str, str] = {
    "empty": "Send a SELECT or WITH…SELECT statement.",
    "too_long": (
        f"Shorten the statement — the cap is {_MAX_SQL_CHARS:,} characters, "
        "and analytics SQL fits well under it."
    ),
    "bare_line_comment": "Put a space after `--`, or use a `/* … */` block comment.",
    "hash_ambiguous": (
        "Rewrite a `#` comment as `-- ` or `/* … */`. A statement that needs `#` inside a NAME "
        "(a SQL Server temp table, a backtick-quoted identifier) cannot be read unambiguously "
        "here and has to be reworked without it."
    ),
    "mysql_exec_comment": (
        "Remove the `/*! … */` executable comment; a plain `/* … */` comment is fine."
    ),
    "nested_comment": (
        "Remove the `/*` inside the block comment; block comments cannot be nested here."
    ),
    "backslash_quote": (
        "Do not put a backslash directly before a quote inside a string or quoted name. Write a "
        "quote in a string by doubling it (`'it''s'`), and an E'…' string as a plain one."
    ),
    "quote_run": (
        "Do not write three quotes in a row: no triple-quoted strings, and no string that starts "
        "or ends with a doubled quote. Compare with CHR(39) or the like instead."
    ),
    "q_quote": "Rewrite the q'…' alternative-quoted string as an ordinary '…' string.",
    "backtick_escape": "Write the backtick-quoted name without a backslash.",
    "unicode_escape": (
        "Write the name or string plainly, without the U& prefix and its escapes; use CHR(n) for a "
        "character that cannot be typed."
    ),
    "multi_statement": (
        "Send exactly one statement, with a `;` only at its end — not inside a string, name or "
        "comment either. Write a semicolon in a string as CHR(59)."
    ),
    "not_a_select": "Rewrite as a read-only SELECT or WITH…SELECT.",
    "denied_keyword": (
        "Rewrite as a read-only SELECT — this connection executes no writes, DDL, "
        "transaction control, session state or prepared statements."
    ),
    "row_lock": "Remove the row-lock clause; an analytic read never needs one.",
    "dangerous_function": (
        "Remove the call — server-file, file or URL reader, OS, process-control, sleep, lock, "
        "notification and remote-SQL functions are never executed here, on any engine."
    ),
    "file_target": (
        "Name a table the datasource holds. A string, or a quoted path or URL, in place of a "
        "table is read as a file and is never executed here."
    ),
}

# Opening delimiter of a Postgres / Snowflake / DuckDB dollar-quoted string —
# `$$` or a tagged `$name$`. A positional parameter (`$1`) is NOT an opener (no
# second `$`), so those pass through untouched. `_neutralize` finds the matching
# close tag itself (a backreference can't express "same literal tag" inside the
# single-pass scan cleanly, so the scan does the find).
#
# `\w*` accepts digit-led tags (`$1$`) too, which Postgres itself rejects (a real
# tag follows identifier rules and can't start with a digit). Being STRICTER than
# the grammar here is deliberate: treating any `$…$`-delimited span as an opaque
# literal only ever neutralizes *more*, so it can never hide a token the database
# would execute — it just refuses to let a `$1$`-looking region desync the scan.
_DOLLAR_OPEN_RE = re.compile(r"\$\w*\$")

# Characters a comment in the trailing run may not hold. With none of them in it, no engine can be
# inside a string, name or dollar quote there and find its end, so the run is only separators and
# comments on every reading — which is what lets the `;` rule stay free of any lexing.
_TAIL_FORBIDDEN = frozenset(";'\"`$\\")


def _without_trailing_separators(sql: str) -> str:
    """`sql` with its trailing run of whitespace, `;` and plain comments removed.

    A `-- ` comment on the last line and a `/* */` comment count only when their text holds none of
    `_TAIL_FORBIDDEN`, no newline (for `--`) and no `/*`, and the block is not MySQL's `/*!`. Peeled
    from the end one piece at a time with `rfind`, never a regex anchored at the end, which would
    retry from every position and go quadratic on a long run of whitespace.
    """
    text = sql
    while True:
        text = text.rstrip().rstrip(";")
        if text != text.rstrip():
            continue
        if text.endswith("*/"):
            start = text.rfind("/*", 0, len(text) - 2)
            body = text[start + 2 : -2] if start != -1 else ""
            # No newline in the body: a `/*` that sits inside an earlier line's `--` comment is no
            # opener, and peeling from it would strip a live line (and its `;`) on engines this
            # scan cannot read, such as SQL Server's `[…]` names.
            if (
                start != -1
                and not body.startswith("!")
                and "\n" not in body
                and "\r" not in body
                and not _TAIL_FORBIDDEN & set(body)
            ):
                text = text[:start]
                continue
        # The leftmost `-- ` on the last line, not the last `--`: in `-- note --x` the comment
        # starts at the first marker and the second is its text.
        # The body may hold none of `_TAIL_FORBIDDEN`, so the opener must come after the last
        # such character on the line; finding that once keeps the search linear.
        line = max(text.rfind("\n"), text.rfind("\r")) + 1
        floor = max([line] + [text.rfind(ch, line) + 1 for ch in _TAIL_FORBIDDEN])
        start = text.find("--", floor)
        while start != -1 and text[start + 2 : start + 3] not in ("", " ", "\t"):
            start = text.find("--", start + 1)
        if start != -1:
            text = text[:start]
            continue
        return text


class _GuardReject(Exception):
    """Raised from the scan when SQL uses a construct whose meaning is
    dialect-ambiguous and therefore cannot be neutralized safely with one lexer
    (see the MySQL comment forms in `_neutralize`). Carries both halves of the
    caller-facing refusal, because the relay in `check_read_only` cannot tell which
    of the two ambiguous forms fired and so cannot pick the right fix on its own.
    """

    def __init__(self, detail: str, remediation: str) -> None:
        self.detail = detail
        self.remediation = remediation
        super().__init__(detail)


def _scan_quoted(sql: str, i: int) -> tuple[int, bool, str]:
    """Read the quoted span that opens at `sql[i]`, and refuse one whose end is not agreed.

    Returns `(end, closed, content)`: the index just past the span, whether its closing delimiter
    was found, and its content with each doubled delimiter collapsed to one. The delimiter is
    `sql[i]` itself — `'` for a string, `"` or a backtick for a quoted name.

    **Where a span ends must be the same on every engine, or the statement is refused.** This scan
    reads only the doubled-delimiter escape, while MySQL, Redshift, Snowflake, BigQuery, Databricks,
    and Postgres in an `E'…'` string (or anywhere with `standard_conforming_strings` off) also read
    a backslash as an escape. Where they differ, text this scan blanks as "inside a string" is SQL
    to the engine — a second statement included. The guard cannot know the engine's setting, so it
    refuses on every dialect:

      - a delimiter preceded by an ODD run of backslashes. One reading ends the span there and the
        other does not. An even run (`'C:\\\\'`) pairs off and ends it on both, so it passes, as
        does a backslash anywhere else (`'a\\_b'`, `'\\n'`).
      - three delimiters in a row, at the opening or inside. BigQuery reads `'''`/`\"\"\"` as a
        triple-quoted string that runs to the next triple; this scan reads a doubled escape. The
        cost is a string that starts or ends with an escaped quote (`''''`), which is rare.
    """
    q, n = sql[i], len(sql)
    if sql.startswith(q * 3, i):
        raise _GuardReject(_QUOTE_RUN_DETAIL, _REMEDIATION["quote_run"])
    j, buf, slashes = i + 1, [], 0
    while j < n:
        c = sql[j]
        if c == q:
            if slashes % 2:
                raise _GuardReject(_BACKSLASH_QUOTE_DETAIL, _REMEDIATION["backslash_quote"])
            if sql.startswith(q * 3, j):
                raise _GuardReject(_QUOTE_RUN_DETAIL, _REMEDIATION["quote_run"])
            if j + 1 < n and sql[j + 1] == q:  # doubled-delimiter escape
                buf.append(q)
                j += 2
                slashes = 0
                continue
            return j + 1, True, "".join(buf)
        slashes = slashes + 1 if c == "\\" else 0
        buf.append(c)
        j += 1
    return n, False, "".join(buf)


def _unicode_escape_prefix(sql: str, i: int) -> bool:
    """Whether the quote at `sql[i]` is prefixed by `U&` (Postgres unicode-escape form).

    Postgres decodes `U&"pg_sl\\0065ep"` to `pg_sleep` before it resolves the name, and `U&'…'`
    before it reads the string, so this scan would match deny patterns against escaped text the
    engine never sees. The prefix must be a whole word: `menu&'1'` is a bitwise and.
    """
    if i < 2 or sql[i - 1] != "&" or sql[i - 2] not in "uU":
        return False
    return i == 2 or not (sql[i - 3].isalnum() or sql[i - 3] in "_$")


_UNICODE_ESCAPE_DETAIL = (
    "a U&-prefixed name or string is decoded by the engine before it is read, so what it names "
    "cannot be checked here"
)


def _opens_q_quote(sql: str, i: int) -> bool:
    """Whether the `'` at `sql[i]` opens an Oracle alternative-quoted string (`q'[…]'`, `nq'{…}'`).

    Oracle ends one of those at the chosen bracket followed by `'`, so a `'` inside it is data:
    `q'[a']'` is one string to Oracle and a string, a `]` and an unterminated string to this scan.
    The prefix must be a whole word, so a name that merely ends in `q` is not one.
    """
    k = i
    while k > 0 and (sql[k - 1].isalnum() or sql[k - 1] == "_"):
        k -= 1
    return sql[k:i].lower() in ("q", "nq")


# Static on purpose: a refusal never echoes the statement, so neither detail names the text.
_BACKSLASH_QUOTE_DETAIL = (
    "a quote inside a string or quoted name follows a backslash, and engines disagree about "
    "whether that backslash escapes it (MySQL, Redshift, Snowflake, BigQuery, Databricks and "
    "Postgres E'' strings say yes), so where the string ends cannot be read the same way on all "
    "of them; write that backslash as CHR(92) or that quote as CHR(39) and join the pieces with ||"
)
_QUOTE_RUN_DETAIL = (
    "three quotes in a row open a triple-quoted string in BigQuery but an escaped quote "
    "elsewhere, so where the string ends cannot be read the same way on all engines; write a "
    "quote character as CHR(39) instead, e.g. CHR(39) for '''' and 'abc' || CHR(39) for 'abc'''"
)


class _Neutralized(NamedTuple):
    """The analysis copy of a statement, plus where its quoted identifiers ended up.

    `text` is the neutralized statement, **already stripped**. `quoted` holds one
    `[start, end)` per double-quoted identifier, naming that identifier's CONTENT in
    `text`'s own coordinates — never the re-supplied separators around it.

    **One coordinate frame, deliberately.** The scan re-supplies separator spaces and
    drops delimiters, so input offsets are not output offsets, and stripping afterwards
    would shift them a third time. Doing the strip *inside* this function and reporting
    spans against the stripped result is what makes a span usable without any caller
    reconciling frames. A span in the wrong frame does not fail loudly; it mis-identifies
    a token, so the frame is collapsed to one rather than documented.

    **Only the niladic recon matcher reads `quoted`.** Every other consumer — the
    read-only gate above all — matches `text` with the quotes already dropped, because
    that unwrapping is what keeps `SELECT*FROM"pg_read_file"(...)` visible to a
    `\\b`-anchored pattern. A quoted bare word is unambiguously an identifier; a quoted
    name with a trailing `(` is still a call. That distinction is the consumer's to make,
    which is why this type reports provenance and decides nothing.
    """

    text: str
    quoted: tuple[tuple[int, int], ...]
    # The same spans for backtick-quoted names, kept apart so the niladic matcher never reads
    # them. Only the keyword deny's identifier test does (#492): wherever a backtick quotes at all,
    # what it quotes is a name, and where it doesn't the engine refuses the statement itself.
    backticked: tuple[tuple[int, int], ...] = ()
    # Where each string literal (single- or dollar-quoted) was blanked, as the offset of the one
    # space it became. An offset rather than a span, clamped to the end of `text`: the strip drops
    # that space when the literal ends the statement (`FROM 'x'`), and only the text before the
    # literal matters. Only the
    # file-target check reads it, to see a string standing where a table belongs.
    literals: tuple[int, ...] = ()


def _neutralize(sql: str) -> _Neutralized:
    """Blank out comments and string / dollar-quoted literals, and drop the quote
    delimiters of double-quoted identifiers (keeping their content), in a SINGLE
    left-to-right pass so the FIRST-opened construct wins — exactly how the database
    lexer resolves them.

    A stack of independent regex subs (one per construct) CANNOT do this: whichever
    regex runs first is blind to the others, so a `'` inside a `$$...$$` body, or a
    `$$` inside a `-- ...` comment, desyncs it and can smuggle an injected
    `; DROP ...` past the multi-statement check. The scan below never desyncs
    because at each position it commits to whatever opens there and skips to that
    construct's own close.

    Under-matching (a construct running unterminated to EOF) fails *safe*, but by two
    different routes and it is worth being exact, because the `#` branch below cites this
    paragraph as its reason for refusing rather than blanking. An unterminated `"` or `$`
    emits what it swallowed, so a stray `;` stays visible and trips the guard. An
    unterminated `'` or `/*` instead swallows to EOF and the tail becomes invisible here —
    safe not because the guard still sees it, but because the ENGINE reads that tail the
    same way (an unterminated literal or block comment is a syntax error on every engine we
    speak, so nothing executes). That second route is the one a `#` would NOT have: there,
    the guard and the engine genuinely disagree about where the statement ends.

    Only this analysis copy is transformed; the ORIGINAL sql is what executes.
    Neutralized spans collapse to a single space (never empty — welding tokens like
    `SELECT/**/INTO` -> `SELECTINTO` would defeat the `\\b` word boundaries below).

    Escapes: `''` inside a single-quoted literal and `""` inside a double-quoted
    identifier are treated as doubled-delimiter escapes (standard SQL). Backslash is
    NOT an escape here, and that is NOT safe on its own: an engine that honours it reads
    `'a\\' … '` as one literal running past the quote this scan stops at, so the text
    between would be blanked here and executed there. `_scan_quoted` therefore refuses
    every span whose end depends on the backslash reading, and the same for the other
    places where engines disagree about where a span ends: three quotes in a row
    (BigQuery), Oracle's `q'[…]'`, and a nested `/*` (Postgres and Databricks nest block
    comments, MySQL does not).

    Returns a `_Neutralized` — the stripped text plus the quoted-identifier spans. See
    that type for why the strip happens here rather than at the call site.
    """
    def _last_emitted(chunks: list[str]) -> str:
        """The last character actually emitted, skipping empty chunks.

        Peeking at `chunks[-1]` alone is wrong: a zero-length identifier (`""`) appends an
        empty string, which would hide the real preceding character and drop a separator
        that is needed.
        """
        for chunk in reversed(chunks):
            if chunk:
                return chunk[-1]
        return ""

    out: list[str] = []
    spans: list[tuple[int, int]] = []
    tick_spans: list[tuple[int, int]] = []
    literal_at: list[int] = []
    width = 0  # running len("".join(out)), so a span can be recorded as it is emitted

    def emit(chunk: str) -> None:
        nonlocal width
        out.append(chunk)
        width += len(chunk)

    i, n = 0, len(sql)
    while i < n:
        two = sql[i : i + 2]
        if two == "--":  # line comment — ends at CR or LF (PG scanner ends at either)
            # MySQL/MariaDB only treat `--` as a comment when the next char is
            # whitespace/EOL/EOF; `--0` there parses as `- -0`, so blanking it (PG's
            # rule) would hide a following `;DROP`. The two dialects genuinely
            # disagree, so refuse the ambiguous form rather than pick one.
            nxt = sql[i + 2] if i + 2 < n else ""
            if nxt and nxt not in " \t\r\n\f":
                raise _GuardReject(
                    "an inline '--' comment must be followed by whitespace "
                    "(bare '--x' is a comment in Postgres but an operator in MySQL)",
                    _REMEDIATION["bare_line_comment"],
                )
            j = i + 2
            while j < n and sql[j] not in "\r\n":
                j += 1
            emit(" ")
            i = j
        elif two == "/*":  # block comment
            # `/*! ... */` (and versioned `/*!NNNNN ... */`) is a MySQL *executable*
            # comment — the server runs its body as live SQL. Blanking it as an
            # ordinary comment would smuggle whatever it contains past every check.
            if sql[i + 2 : i + 3] == "!":
                raise _GuardReject(
                    "MySQL executable comments ('/*! ... */') are not allowed",
                    _REMEDIATION["mysql_exec_comment"],
                )
            end = sql.find("*/", i + 2)
            # Postgres (and Databricks) nest block comments; MySQL ends at the first `*/`. A
            # `/*` inside a comment therefore moves where it ends on one engine and not the
            # other, and `/* /* */ ' */ ; DROP …` runs the DROP on a stock Postgres while this
            # scan sees a literal. Refuse rather than pick a reading.
            inner = sql.find("/*", i + 2)
            if inner != -1 and (end == -1 or inner < end):
                raise _GuardReject(
                    "a block comment contains another '/*', and engines disagree about whether "
                    "block comments nest, so where it ends cannot be read the same way on all "
                    "of them",
                    _REMEDIATION["nested_comment"],
                )
            i = n if end == -1 else end + 2
            emit(" ")
        elif sql[i] == "#":  # MySQL line comment, and nothing of the sort elsewhere
            # MySQL/MariaDB end a `#` comment at the newline. PostgreSQL has no `#` comment at
            # all — there it is an operator character (bit-string XOR, geometric intersection) —
            # so the same bytes are a comment on one engine and live SQL on the other. Blanking
            # to end-of-line would hide a trailing `;DROP` everywhere `#` is not a comment;
            # leaving it would read a MySQL comment body as SQL, which is the over-refusal this
            # branch exists to cure. The two dialects genuinely disagree and this lexer has no
            # dialect, so refuse the ambiguous form rather than pick one — exactly as the bare
            # `--x` case above does, for exactly the same reason.
            #
            # THE WIDENING, MEASURED RATHER THAN GUESSED. `#` outside a literal has four
            # meanings across the engines the executor speaks, and this refuses all of them:
            #   - a line comment                     (MySQL, MariaDB) — the case being cured
            #   - `#` / `#>` / `#>>` operators       (PostgreSQL: bit XOR, geometric
            #                                         intersection, and the jsonb path
            #                                         operators, which are ordinary analytics SQL)
            #   - a temp-table prefix                (SQL Server: `#local`, `##global`)
            #   - a character inside a bracket quoted identifier, since this scan does not
            #     consume that form (a backtick-quoted one is consumed now, so `#` there is data)
            # Only the first is a comment, which is why neither this refusal's detail nor its
            # remediation calls it one. All four were allowed before this branch and are refused
            # now; a repo-wide grep found no golden query using any of them.
            #
            # Accepted, because the alternative is worse in the direction that matters: reading
            # `#` as a comment and blanking to end-of-line hides a trailing `;DROP` on all three
            # of the non-MySQL readings, and this lexer has no dialect with which to choose.
            raise _GuardReject(
                "'#' means different things on different engines (a line comment in MySQL, "
                "an operator in PostgreSQL, a temp-table prefix in SQL Server), so a statement "
                "carrying one outside a string literal cannot be read the same way on all of them",
                _REMEDIATION["hash_ambiguous"],
            )
        elif sql[i] in "'\"`" and _unicode_escape_prefix(sql, i):
            raise _GuardReject(_UNICODE_ESCAPE_DETAIL, _REMEDIATION["unicode_escape"])
        elif sql[i] == "'":  # single-quoted string literal
            if _opens_q_quote(sql, i):
                raise _GuardReject(
                    "Oracle q'…' strings end at a bracket chosen by the writer rather than at a "
                    "quote, so where one ends cannot be read the same way on all engines",
                    _REMEDIATION["q_quote"],
                )
            i, _, _ = _scan_quoted(sql, i)
            literal_at.append(width)
            emit(" ")
        elif sql[i] in '"`':  # quoted identifier — keep content, drop quotes
            # Backtick is the identifier quote of MySQL, Databricks, BigQuery, SQLite and DuckDB,
            # and a syntax error on every other engine the executor speaks. Reading it as a quote is
            # what stops `` `a'` , SLEEP(9) -- ' `` passing: as bare text, its `'` opened a
            # literal here that blanked the SLEEP call those engines run. The content stays
            # visible, as with `"`, so nothing inside one is hidden from the checks below.
            j, closed, content = _scan_quoted(sql, i)
            # BigQuery decodes escapes inside a backtick name, so `EXTERNAL_QUE\u0052Y` names a
            # denied function this scan cannot see. No real name needs a backslash.
            if sql[i] == "`" and "\\" in content:
                raise _GuardReject(
                    "a backslash inside a backtick-quoted name is an escape on some engines, so "
                    "what the name refers to cannot be checked here",
                    _REMEDIATION["backtick_escape"],
                )
            # A pathological identifier like "a;b" reduces to a;b and trips the
            # multi-statement check — a deliberate, safe-direction hardening choice.
            #
            # The quotes are ALSO the token delimiters, on BOTH ends: a delimited
            # identifier is self-delimiting, so `FROM"pg_class"` and `"x"INTO` are both
            # valid SQL the engine runs. Dropping the quotes without re-supplying those
            # boundaries fuses neighbouring tokens into one — `FROM"pg_class"` ->
            # `FROMpg_class`, `"x"INTO` -> `xINTO` — which defeats the `\b` anchors every
            # deny-list pattern below relies on. The gate then stops *seeing* the token
            # rather than allowing it, so it returns no rejection at all. This is the same
            # invariant the docstring states for comments and literals ("never empty");
            # the identifier branch is simply the one place that was not honouring it.
            #
            # Re-supply a boundary only where the quote was actually separating two word
            # chars, so a qualified name stays one token: `t."col"` must neutralize to
            # `t.col`, not `t. col`. That structural fidelity is the neutralizer's job —
            # it removes hiding places without re-tokenizing the statement — and it is
            # pinned by an explicit output test, since no current rule distinguishes the
            # two spellings on its own.
            if _last_emitted(out).isalnum() or _last_emitted(out) == "_":
                emit(" ")
            # Record the span AROUND the content only, between the two separator emits, so
            # `quoted` names the identifier and never the boundary this branch re-supplied.
            start = width
            emit(content)
            # Record a span ONLY for an identifier whose closing delimiter we actually consumed.
            # An unterminated `"` swallows the rest of the statement into `buf`, and a span over
            # that tail would tell the niladic matcher to skip every keyword inside it — an
            # UNDER-refusal, the one direction this design must never fail in. (MySQL's
            # `SELECT "a\"b" , current_user FROM t` once reached here as a runaway identifier;
            # `_scan_quoted` now refuses it first, for the backslash before the quote.)
            #
            # Backtick spans are not recorded: only a double-quoted bare word is known to be an
            # identifier on every engine, and an unrecorded span can only over-refuse.
            if closed and sql[i] == '"':
                spans.append((start, width))
            elif closed:
                tick_spans.append((start, width))
            nxt = sql[j] if j < n else ""
            if nxt.isalnum() or nxt == "_":
                emit(" ")
            i = j
        elif sql[i] == "$":  # dollar-quoted string literal ($$...$$ or $tag$...$tag$)
            # Only a `$tag$` with a MATCHING close delimiter is a literal we can blank.
            # An unterminated opener must NOT swallow to EOF — that would hide a trailing
            # `; DROP ...` from the multi-statement check (fail-open). Treating it as a
            # bare `$` instead leaves everything after it visible, so the scan fails safe
            # (the DB rejects an unterminated dollar-quote anyway).
            # `$` also continues an identifier in Postgres, Redshift and Snowflake, so `x$a$` is
            # one name and opens nothing. Reading its `$a$` as an opener blanked everything up to
            # the next `$a$`, a whole `; INSERT …;` included, while the engine ran it. A dollar
            # quote opens only where a name cannot be continuing.
            prev = sql[i - 1] if i else ""
            # Any non-ASCII character counts as a name character: engines continue identifiers
            # with combining marks (U+0301) that `isalnum` does not call letters.
            continues = prev.isalnum() or prev in "_$" or (prev != "" and ord(prev) > 127)
            m = None if continues else _DOLLAR_OPEN_RE.match(sql, i)
            close = sql.find(m.group(0), m.end()) if m else -1
            if m and close != -1:
                i = close + len(m.group(0))
                literal_at.append(width)
                emit(" ")
            else:
                emit("$")
                i += 1
        else:
            emit(sql[i])
            i += 1
    raw = "".join(out)
    text = raw.strip()
    lead = len(raw) - len(raw.lstrip())
    limit = len(text)
    # Shift every span into the stripped frame, and DROP any the strip disturbed rather
    # than clamping it. Dropping is the safe direction: a missing span means the niladic
    # matcher does not skip that token, so the gate over-refuses. Clamping a span that ran
    # off either end would instead widen the skipped region and could hide a live keyword.
    def kept(found: list[tuple[int, int]]) -> tuple[tuple[int, int], ...]:
        return tuple((s - lead, e - lead) for s, e in found if 0 <= s - lead < e - lead <= limit)

    return _Neutralized(text, kept(spans), kept(tick_spans),
                       tuple(min(at - lead, limit) for at in literal_at if at >= lead))


# Allowed opening keyword. `WITH` covers CTEs whose final clause is a SELECT.
# Leading `(` / whitespace is tolerated so a parenthesized set operation —
# `(SELECT 1) UNION (SELECT 2)` — is still recognized as read-only.
_READ_ONLY_OPEN_RE = re.compile(r"^[\s(]*(?:SELECT|WITH)\b", re.IGNORECASE)

# Deny-list of statement-level keywords that must NOT appear anywhere in the
# stripped (comments + literals removed) SQL.
#   - DML/DDL: writes / schema changes.
#   - TCL: `COMMIT`/`ROLLBACK`/`SAVEPOINT`/`RELEASE` can escape a read-only
#     transaction (a known bypass class for SQL-execution servers).
#     `BEGIN`/`START`/`END` are omitted — the opening-keyword check already rejects
#     anything not starting with SELECT/WITH, and `END` is a false-positive
#     landmine (`CASE ... END`).
#   - Session: `SET`/`RESET`/`DISCARD` corrupt pooled connection state.
#   - Pub/sub + locking: `LISTEN`/`NOTIFY`/`LOCK` aren't analytics primitives.
#   - Prepared: `PREPARE`/`DEALLOCATE` are an alternative query-stacking path.
#   - `INTO`: `SELECT ... INTO new_table` is a write that starts with SELECT, so
#     the opening-keyword check passes it — deny `INTO` to close that write path.
_DML_DDL_KEYWORDS = "INSERT|UPDATE|DELETE|MERGE|TRUNCATE|DROP|ALTER|CREATE|GRANT|REVOKE|COPY|CALL|VACUUM|REINDEX|CLUSTER|EXECUTE|INTO"
_TCL_KEYWORDS = "COMMIT|ROLLBACK|SAVEPOINT|RELEASE"
_SESSION_KEYWORDS = "RESET|DISCARD|SET"
_PUBSUB_LOCK_KEYWORDS = "LISTEN|NOTIFY|UNLISTEN|LOCK"
_PREPARED_KEYWORDS = "PREPARE|DEALLOCATE"
_DENY_KEYWORD_RE = re.compile(
    rf"\b({_DML_DDL_KEYWORDS}|{_TCL_KEYWORDS}|{_SESSION_KEYWORDS}|{_PUBSUB_LOCK_KEYWORDS}|{_PREPARED_KEYWORDS})\b",
    re.IGNORECASE,
)

# A column NAMED like a denied keyword (#492: ServiceNow's `incident.notify`; `lock`, `set`, `into`
# elsewhere) is an identifier, and refusing it told the caller a read was a write. A deny match is
# let through only where no engine could read it as the keyword, and everywhere else it refuses:
#   - inside a quoted identifier: a double-quoted or backtick-quoted span from `_neutralize`, which
#     drops both delimiters from the text and reports where their content landed. Quoting makes a
#     word a name.
#   - straight after `name.` with no space: a qualified column. The qualifier must START with a
#     letter or `_`, so `1.` and `1e5.` (numeric literals, after which `INTO` is the keyword) do not
#     count.
#   - alone as a select-list item: after `SELECT` / `DISTINCT` / `,` and before `,` / an unquoted
#     `FROM`. **Never `INTO`:** Postgres and Redshift accept an empty select list, so
#     `SELECT INTO "from" FROM t` creates a table named `from`. A column named `into` is written
#     `t.into` or quoted instead. No other denied keyword has a statement form in that position.
# `WHERE notify = 1` and other positions still refuse — the narrow rule is the conservative one.
_QUALIFIER_BEFORE_RE = re.compile(r"(?<![\w$])[A-Za-z_][\w$]*\.$")
_SELECT_ITEM_BEFORE_RE = re.compile(r"(?:\bSELECT|\bDISTINCT|,)\s*$", re.IGNORECASE)
_SELECT_ITEM_AFTER_RE = re.compile(r"\s*(?:,|FROM\b)", re.IGNORECASE)


def _keyword_is_identifier(text: str, quoted: tuple[tuple[int, int], ...], start: int, end: int) -> bool:
    """Whether the deny match at `text[start:end]` stands where only an identifier can."""
    if any(q_start <= start and end <= q_end for q_start, q_end in quoted):
        return True
    before = text[:start]
    if _QUALIFIER_BEFORE_RE.search(before):
        return True
    if text[start:end].upper() == "INTO" or not _SELECT_ITEM_BEFORE_RE.search(before):
        return False
    after = _SELECT_ITEM_AFTER_RE.match(text, end)
    # The FROM must be the clause, not a quoted name `"from"` that `_neutralize` unwrapped.
    return bool(after and not any(q_start < after.end() <= q_end for q_start, q_end in quoted))


def _denied_keyword(sql: str, stripped: str) -> re.Match[str] | None:
    """The first deny-list keyword in `stripped` that is not an identifier, else None.

    Re-runs `_neutralize` for the quoted spans rather than threading them through the caller, so
    the change stays inside the keyword deny. `stripped` is the neutralized text with at most one
    trailing `;` removed, so the spans (measured from its start) still line up.
    """
    quoted: tuple[tuple[int, int], ...] | None = None  # scanned only when a keyword is present
    for match in _DENY_KEYWORD_RE.finditer(stripped):
        if quoted is None:
            neutral = _neutralize(sql)
            # In `` `a`INTO`b` `` the spans are `a` and `b`, so the INTO between them still refuses.
            quoted = neutral.quoted + neutral.backticked
        if not _keyword_is_identifier(stripped, quoted, match.start(), match.end()):
            return match
    return None


# Row-level lock clauses inside an otherwise-valid SELECT. `FOR UPDATE`,
# `FOR SHARE`, `FOR NO KEY UPDATE`, `FOR KEY SHARE` — none belong in analytics.
_ROW_LOCK_RE = re.compile(r"\bFOR\s+(UPDATE|SHARE|NO\s+KEY\s+UPDATE|KEY\s+SHARE)\b", re.IGNORECASE)

# Dangerous function calls — these read server files, execute OS commands via
# `COPY ... FROM PROGRAM` (when callable), drain server-side IO, sleep to burn
# worker time, kill other backends, mutate session state via the function path
# that bypasses the `SET` keyword deny, hold session-survival advisory locks, or
# execute a nested SQL string passed as a function arg (the `query_to_xml(text)`
# family). Match against `name(` so identifiers sharing a prefix aren't matched.
#
# **Every dialect the executor serves, not only Postgres.** The list was Postgres-only, so
# `execute_sql` advertised the MCP `readOnlyHint` while a single SELECT carried a side effect on
# every other engine: `SELECT SLEEP(30)` and `SELECT GET_LOCK('x', 10)` on MySQL,
# `SELECT SYSTEM$ABORT_SESSION(...)` on Snowflake, `SELECT reflect('java.lang.Runtime', ...)` on
# Databricks, `SELECT ... FROM OPENROWSET(BULK '/etc/passwd', ...)` on SQL Server,
# `SELECT UTL_HTTP.REQUEST('http://…')` on Oracle. The claim on the wire is one claim, so the gate
# that backs it has to speak every dialect underneath it. Sections below are ordered by engine.
#
# A package-qualified Oracle call is matched as `PKG . MEMBER` rather than the member alone: the
# callable name is the pair, and a bare `REQUEST` / `GETXML` / `GET_HOST_ADDRESS` would refuse those
# ordinary words as function names on every other engine.
_DANGEROUS_FN_RE = re.compile(
    r"\b("
    # Time wasters / DoS
    r"pg_sleep|pg_sleep_for|pg_sleep_until|"
    # Server-side file I/O
    # `pg_ls_\w+` as a family: the named five left out `pg_ls_archive_statusdir`,
    # `pg_ls_logicalsnapdir`, `pg_ls_logicalmapdir` and `pg_ls_replslotdir`.
    r"pg_read_file|pg_read_binary_file|pg_read_server_files|pg_write_server_files|"
    r"pg_ls_\w+|pg_stat_file|"
    # Large objects — full set including legacy `loread`/`lowrite` and the
    # open/seek/tell/close API that lets an attacker chain `lo_open` -> `loread`
    # to read arbitrary LO content without using `lo_export`.
    r"lo_export|lo_import|lo_create|lo_unlink|lo_get|lo_put|lo_from_bytea|"
    r"lo_open|lo_read|lo_write|lo_close|lo_lseek|lo_lseek64|lo_tell|lo_tell64|lo_truncate|lo_truncate64|"
    r"loread|lowrite|"
    # Remote SQL execution — `dblink\w*` catches every variant.
    r"dblink\w*|"
    # Shell out via COPY
    r"copy_program|"
    # Sequence mutation — `setval`/`nextval` WRITE (advance / reset a sequence),
    # a real data change that starts with SELECT and so slips the keyword deny.
    r"nextval|setval|"
    # Backend / process control
    r"pg_terminate_backend|pg_cancel_backend|pg_reload_conf|"
    r"pg_rotate_logfile|pg_logfile_rotate|"
    # Server / replication / stats control — reset monitoring counters, force a WAL
    # switch, or drop a replication slot (can break downstream replication). Same
    # side-effecting family as the log/conf calls above. `pg_stat_reset\w*` covers
    # `pg_stat_reset_shared` / `_single_table_counters` / etc.
    r"pg_stat_reset\w*|pg_stat_statements_reset|pg_switch_wal|"
    r"pg_create_restore_point|pg_drop_replication_slot|pg_replication_slot_advance|"
    # Backup / recovery / replication control — promote a standby, pause WAL replay,
    # open a backup that holds until it is closed, create or copy a replication slot,
    # or emit into the WAL. Same side-effecting family as the log/conf calls above;
    # `pg_drop_replication_slot` was already here and its siblings were not.
    # `pg_logical_slot_get_changes` is a DESTRUCTIVE read — it advances the slot, so
    # replaying it returns nothing and the downstream consumer loses those rows.
    r"pg_promote|pg_wal_replay_pause|pg_wal_replay_resume|"
    r"pg_backup_start|pg_backup_stop|pg_start_backup|pg_stop_backup|"
    r"pg_(?:create|copy)_(?:physical|logical)_replication_slot|"
    # `pg_replication_origin_\w+` is a prefix for the same reason as `SYSTEM$…`: it takes the
    # read-only members (`_oid`, `_progress`, `_session_progress`) with the mutating ones, and
    # replication administration is not a query over the tables the model declares.
    # `pg_logical_slot_\w+` rather than `_get_\w+`: the `_peek_` members do not advance the slot,
    # but they return the decoded row changes, which is table data read without naming the table.
    r"pg_logical_emit_message|pg_logical_slot_\w+|pg_replication_origin_\w+|"
    # Notification — `pg_notify` is the function spelling of the denied `NOTIFY` keyword,
    # and the keyword deny cannot see it: `\bNOTIFY\b` does not fire inside `pg_notify`
    # because `_` is a word character. A SELECT that wakes a LISTENer is a side effect.
    r"pg_notify|"
    # Session-state mutation that bypasses the `SET` keyword deny.
    r"set_config|current_setting|"
    # Session-survival advisory locks — survive connection return and can DoS. One prefix
    # rather than the four names that were here: the family is 11 functions once the
    # `try_` and `_shared` variants are counted, and `pg_try_advisory_lock(1)` passed.
    r"pg_(?:try_)?advisory_\w+|"
    # Functions that run a nested query, or read a whole table / schema / database, named by a
    # STRING argument. `_neutralize` blanks literals, so neither the scope gates nor anything else
    # downstream ever sees the relation or the query inside — `table_to_xml('s.t', …)` returns every
    # column of `s.t`, declared or not. The table-function forms (`FROM query(…)`, `FROM
    # crosstab(…)`) are also refused by the model pass as unscopable; a scalar call is not, and the
    # model pass can be switched off per deployment while this gate cannot.
    #
    # Matched as FAMILIES, not names. Every entry is anchored on `\s*\(`, so an entry matches its
    # exact name only: `query_to_xml` never covered `query_to_xml_and_xmlschema(`, which passed.
    # `<kind>_to_\w+` takes the whole SQL/XML export family (table_, query_, cursor_, schema_,
    # database_ × xml / xmlschema / xml_and_xmlschema) plus any spelling a later release adds.
    r"(?:query|table|cursor|schema|database)_to_\w+|"
    # Full-text: `ts_stat(sqlquery)` runs its argument; `ts_rewrite(query, select)` runs its second.
    # The all-tsquery form of `ts_rewrite` is refused with it — the name cannot tell them apart.
    r"ts_stat|ts_rewrite|"
    # tablefunc: `crosstab(source_sql …)` / `connectby(relname …)` read by string. xml2's
    # `xpath_table(…, relname, …)` and pgRouting's `pgr_*(edges_sql …)` likewise, and a `pgr_` call
    # is legal in the select list.
    r"crosstab\w*|connectby|xpath_table|pgr_\w+|"
    # Raw heap pages, B-tree pages by index name (pageinspect) and WAL block images (pg_walinspect)
    # are row data by another road.
    r"get_raw_page|bt_(?:multi_)?page_\w+|bt_metap|pg_get_wal_\w+|"
    # SQL Server's XML `.query('…')` method on a column is refused too, by the bare `query` entry
    # below — a chosen over-refusal of the same kind as a CTE named `query (…)`.
    # DuckDB: `query(sql)` / `query_table(name)` run or read by string, and
    # `json_execute_serialized_sql` executes a serialized statement.
    r"query|query_table|json_execute_serialized_sql|"
    # --- MySQL / MariaDB ---------------------------------------------------------------
    # `SLEEP`/`BENCHMARK` burn a worker; the lock family survives the connection's return
    # to the pool exactly as the Postgres advisory locks do; `LOAD_FILE` is the MySQL
    # spelling of `pg_read_file`; the replica-wait calls block until a position is
    # reached, which is an unbounded sleep with a timeout argument.
    # `IS_FREE_LOCK` / `IS_USED_LOCK` are deliberately NOT here: they read lock state and
    # take none.
    #
    # THE COST OF A BARE WORD, STATED. These are the first entries that are ordinary English,
    # and `\bWORD\s*\(` cannot tell a call from the OTHER construct with that shape — a CTE or
    # derived-table column list. `WITH benchmark (region, target) AS (…)` and
    # `JOIN (…) AS benchmark (region)` are refused, naming a function the statement does not
    # contain. Accepted rather than fixed: the shapes that carry a column list are open-ended
    # (`WITH a AS (…), benchmark (x) AS (…)` is not reachable by a lookbehind on `WITH`), and a
    # lookaround that let a call through in some position would be a bypass, which is the one
    # direction this gate must not fail in. `sleep` and `benchmark` are the realistic
    # collisions; both are pure time-wasters already bounded by the executor's per-statement
    # timeout, so dropping them is a live option — `REJECT_CTE_NAME_COLLISION` in
    # `tests/test_sql_guard.py` pins the behaviour either way.
    r"sleep|benchmark|load_file|"
    r"get_lock|release_lock|release_all_locks|"
    r"master_pos_wait|source_pos_wait|wait_for_executed_gtid_set|"
    # --- Snowflake ---------------------------------------------------------------------
    # The whole `SYSTEM$…` namespace, as a namespace. It holds `SYSTEM$ABORT_SESSION`,
    # `SYSTEM$CANCEL_ALL_QUERIES`, `SYSTEM$WAIT` and `SYSTEM$PIPE_FORCE_RESUME` beside
    # read-only members, and denying the namespace over-refuses those on purpose. Not because
    # they are all administration — `SYSTEM$TYPEOF(col)` is a scalar over a VARIANT column, so
    # it IS a query over a declared table and it is refused with the rest — but because a
    # per-member list is the worse failure: it would go stale the next Snowflake release, and
    # staleness on a deny-list means a new side-effecting member ships allowed.
    # (`$` here is a literal inside a `SYSTEM$NAME` identifier, not a dollar-quote opener —
    # `_neutralize` only consumes `$…$` pairs, which this is not.)
    r"system\$\w+|"
    # --- Databricks / Spark SQL --------------------------------------------------------
    # Arbitrary JVM reflection from a SELECT — the Spark equivalent of `copy_program`.
    r"reflect|java_method|"
    # Files and streams by path or URL: `read_files('s3://…')` and the streaming sources read
    # storage or a broker the model never declared; `cloud_files_state` reads a checkpoint path.
    # The `csv.`/path`` form of a path used as a table is refused by `_file_target`, not here.
    r"read_(?:files|kafka|kinesis|pubsub|pulsar|statestore)|cloud_files_state|"
    # --- SQL Server --------------------------------------------------------------------
    # Remote SQL and server-file access from the FROM clause — the `dblink` shape.
    # `OPENROWSET(BULK …)` reads a path off the database server's own filesystem.
    # Spelled out rather than `OPEN\w+`, which would deny the ordinary `OPENJSON`.
    # `OPENXML` is NOT here: it takes a document handle only `sp_xml_preparedocument` can
    # make, and that needs an `EXEC` the opening-keyword step already refuses.
    r"openrowset|openquery|opendatasource|"
    # --- BigQuery ----------------------------------------------------------------------
    # Federated query against another engine — remote SQL, same shape as `dblink`.
    r"external_query|"
    # --- Oracle ------------------------------------------------------------------------
    # The package-qualified side-effect and egress primitives: locks and pipes, job/scheduler
    # submission, nested-SQL execution (`DBMS_XMLGEN.GETXML` is Oracle's `query_to_xml`), and
    # the network/file packages that reach off the box. Matched as `PKG . MEMBER`, so an
    # unrelated `REQUEST(...)` on another engine is untouched.
    #
    # Denied at PACKAGE level, and FAIL-CLOSED INSURANCE is the honest reason — not that every
    # package has a reachable member, because several do not. `DBMS_LOCK.REQUEST`,
    # `DBMS_PIPE.RECEIVE_MESSAGE`, `DBMS_XMLGEN.GETXML`, `DBMS_XSLPROCESSOR.READ2CLOB` (reads a
    # server file), `UTL_HTTP.REQUEST` and `UTL_INADDR.GET_HOST_ADDRESS` are functions and carry
    # the load. `DBMS_SCHEDULER` / `DBMS_JOB` / `DBMS_AQ` / `UTL_FILE` / `UTL_SMTP` / `UTL_TCP`
    # expose procedures, or functions over record types SQL cannot construct, so today nothing
    # in them reaches a bare SELECT. They stay because that claim rests on one reading of one
    # Oracle version's package surface: being wrong about a member costs a hole, being wrong
    # about a package costs six tokens. `OPENXML` above is NOT this case and is left out — its
    # single entry point is unreachable by construction (the handle needs `EXEC
    # sp_xml_preparedocument`), which no Oracle release can change.
    # `DBMS_XMLQUERY.GETXML(sql)` is the older `DBMS_XMLGEN`; `DBMS_SQL` runs dynamic SQL;
    # `DBMS_XMLSTORE` / `DBMS_XMLSAVE` write. `DBURITYPE('/SCHEMA/TABLE')` reads a whole table by
    # path, so the URI types are denied as a family beside `HTTPURITYPE`, and so is `URIFACTORY`,
    # which builds one from a string without the type's name appearing.
    r"dbms_(?:lock|pipe|scheduler|job|aq|xmlgen|xmlquery|xmlstore|xmlsave|sql|xslprocessor)\s*\.\s*\w+|"
    r"urifactory\s*\.\s*\w+|"
    r"utl_(?:http|smtp|tcp|file|inaddr)\s*\.\s*\w+|"
    # Constructor or static member: `DBURITYPE.createURI('…')` builds the same object.
    r"(?:http|db|xdb)?uritype\w*(?:\s*\.\s*\w+)?|"
    # `BFILENAME('DIR', 'file')` makes a locator for a file on the database server, which
    # `TO_CLOB`, `XMLTYPE` or `DBMS_LOB` then read from a plain SELECT.
    r"bfilename|"
    # --- DuckDB ------------------------------------------------------------------------
    # File and URL readers. Each takes a path, a glob or a URL (`s3://`, `https://`) and reads it
    # from the machine the executor runs on, so a statement reaches files the model never declared.
    # The executor also opens DuckDB with external access off; this is the second layer, and the
    # one that names the call. Refused on every engine, like the rest of this list: the names
    # mean nothing elsewhere except SQLite's scalar `glob(pattern, text)`, which is refused with
    # them (write `text GLOB pattern` instead).
    # Families, not names: `read_csv\w*` takes `read_csv_auto`, `read_json\w*` takes
    # `read_json_objects_auto`, and `parquet_\w+` takes `parquet_scan` and the metadata readers.
    # The extension readers (spatial, Excel, Avro, Delta, Iceberg, and the SQLite / Postgres /
    # MySQL scanners, which read another database by path or connection string) are listed too,
    # because an install that loads the extension makes them callable.
    r"read_(?:csv|json|ndjson)\w*|read_(?:parquet|text|blob|duckdb|xlsx|avro|ipc)|parquet_\w+|"
    r"sniff_csv|glob|st_read\w*|delta_scan|iceberg_\w+|"
    r"sqlite_(?:scan|attach)|postgres_(?:scan\w*|query|attach|execute)|mysql_(?:query|execute)|"
    # --- SQLite ------------------------------------------------------------------------
    # Loading a shared library from a SELECT is code execution in the database process.
    # SQLite only: DuckDB has no such scalar function — it loads extensions with the
    # `INSTALL` / `LOAD` statements, which the opening-keyword step already refuses.
    r"load_extension|"
    # The fileio functions of the sqlite3 shell (and any build that loads them) read and write files.
    r"readfile|writefile"
    r")\s*\(",
    re.IGNORECASE,
)


# The words after which a string or quoted path stands where a table goes. FROM is one only when it
# opens a clause (see `_Clauses`). The rest are DuckDB statements that take a table and read a
# file named in its place: `(TABLE 'x.csv')`, `(SUMMARIZE 'x.csv')`, `(DESCRIBE 'x.csv')`,
# `(SHOW 'x.csv')`, `(PIVOT 'x.csv' ON …)` and their aliases. None of them is followed by a string
# in any other SQL, so a string after one is refused whatever it holds.
_TABLE_KEYWORDS = frozenset({
    "JOIN", "TABLE", "SUMMARIZE", "DESCRIBE", "SHOW",
    "PIVOT", "UNPIVOT", "PIVOT_WIDER", "PIVOT_LONGER",
})
# Spark's file sources, which Spark and Databricks read as a path when they qualify a backticked
# name: parquet.`data` reads the directory `data`, with no separator or suffix for
# `_PATHLIKE_RE` to see. So a backticked name these qualify is refused whatever it holds.
_SPARK_FILE_FORMATS = frozenset({
    "csv", "json", "parquet", "orc", "avro", "text", "binaryfile", "delta", "xml",
})
# The words that open a clause. Walking back from a `,`, the first of these at the same depth says
# whether the comma separates tables (`FROM a, 'x.csv'`) or anything else (`IN ('a', 'b')`). `ON`
# and `USING` are not here: they sit inside a FROM clause, and `JOIN b ON …, 'x.csv'` is a table.
_CLAUSE_WORDS = frozenset({
    "FROM", "JOIN", "SELECT", "WHERE", "GROUP", "HAVING", "ORDER", "LIMIT", "OFFSET", "QUALIFY",
    "WINDOW", "UNION", "INTERSECT", "EXCEPT", "VALUES", "BY", "PIVOT", "UNPIVOT",
})
# The functions whose argument list carries a FROM that is not a clause:
# `EXTRACT(YEAR FROM '2020-01-01')`, `TRIM(BOTH FROM ' x ')`, `SUBSTRING(s FROM 2)`.
_FROM_ARGUMENT_FNS = frozenset({"EXTRACT", "TRIM", "SUBSTRING", "SUBSTR", "OVERLAY"})
_TOKEN_RE = re.compile(r"\(|\)|[A-Za-z_][\w$]*")
_SPACE_RUN_RE = re.compile(r"\s+")
_WORD_RUN_RE = re.compile(r"\w+")
# A quoted NAME is a file or URL to DuckDB (`FROM "/data/x.csv"`) and to Spark (`csv.`s3://…``)
# when it reads as a path: a separator, a scheme, or a file suffix DuckDB opens by name.
_PATHLIKE_RE = re.compile(
    r"[/\\:~]|\.(?:csv|tsv|parquet|json|jsonl|ndjson|txt|xlsx|avro|arrow|duckdb)(?:\.\w+)?$",
    re.IGNORECASE,
)


class _Clauses:
    """Which clause each point of `text` sits in, read in one forward pass over its tokens.

    The file-target check asks this once per string literal and quoted name. Answering by walking
    back over the text before each one made the gate quadratic: a 50,000-character `IN ('a', …)`
    list took seconds. Here every answer is a lookup, so the check stays linear in the statement.
    """

    def __init__(self, text: str, quoted: tuple[tuple[int, int], ...]) -> None:
        self.text = text
        # The maximal space runs and words, so stepping back over either is one search however
        # long the run. A literal blanks to one space inside a run, so a step may start mid-run.
        self._spaces = _Runs(_SPACE_RUN_RE, text)
        self._words = _Runs(_WORD_RUN_RE, text)
        self._starts: list[int] = []
        self._in_list: list[bool] = []  # per token: whether a `,` after it separates FROM items
        self._from_opens: dict[int, bool] = {}  # per FROM token start: whether it opens a clause
        in_quotes = sorted(quoted)
        quote_starts = [start for start, _ in in_quotes]
        # One frame per open parenthesis: the word before it, whether a SELECT has appeared at its
        # depth, and whether a `,` at its depth now separates the items of a FROM clause.
        frames: list[list] = [["", False, False]]
        previous = ""
        for token in _TOKEN_RE.finditer(text):
            word = token.group(0)
            upper = word.upper()
            frame = frames[-1]
            if word == "(":
                frames.append([previous, False, False])
            elif word == ")":
                if len(frames) > 1:
                    frames.pop()
            else:
                if upper == "FROM":
                    # `a IS DISTINCT FROM 'x'` compares and `EXTRACT(YEAR FROM …)` takes an
                    # argument. Any other FROM is a clause, including DuckDB's FROM-first
                    # `(FROM 'x.csv')` inside a CTE.
                    self._from_opens[token.start()] = previous != "DISTINCT" and (
                        frame[1] or frame[0] not in _FROM_ARGUMENT_FNS
                    )
                if upper == "SELECT":
                    frame[1] = True
                # A word inside a quoted name is a name: `"where"` does not open a clause.
                if upper in _CLAUSE_WORDS and not _inside(in_quotes, quote_starts, token.start()):
                    frame[2] = self._from_opens[token.start()] if upper == "FROM" else upper == "JOIN"
            self._starts.append(token.start())
            self._in_list.append(frames[-1][2])
            previous = upper

    def back_over_space(self, at: int) -> int:
        return self._spaces.start_before(at)

    def back_over_word(self, at: int) -> int:
        return self._words.start_before(at)

    def from_opens_clause(self, start: int) -> bool:
        """Whether the FROM starting at `start` opens a FROM clause."""
        return self._from_opens.get(start, True)

    def in_table_list(self, comma: int) -> bool:
        """Whether the `,` at `comma` separates items of a FROM clause."""
        index = bisect.bisect_right(self._starts, comma) - 1
        return index >= 0 and self._in_list[index]


class _Runs:
    """The maximal matches of a pattern over a text, to step back over the one before an offset."""

    def __init__(self, pattern: re.Pattern[str], text: str) -> None:
        self._spans = [m.span() for m in pattern.finditer(text)]
        self._starts = [start for start, _ in self._spans]

    def start_before(self, at: int) -> int:
        """The start of the match holding `text[at - 1]`, else `at`: a step back over the run."""
        index = bisect.bisect_right(self._starts, at - 1) - 1
        if index >= 0 and at - 1 < self._spans[index][1]:
            return self._spans[index][0]
        return at


def _inside(spans: list[tuple[int, int]], starts: list[int], at: int) -> bool:
    """Whether `at` falls inside one of `spans`, which are sorted and do not overlap."""
    index = bisect.bisect_right(starts, at) - 1
    return index >= 0 and at < spans[index][1]


def _qualifier_before(clauses: _Clauses, at: int) -> tuple[str | None, int]:
    """The qualifier word of `qualifier.<at>` and where it starts, else None and `at` unchanged."""
    end = clauses.back_over_space(at)
    if not end or clauses.text[end - 1] != ".":
        return None, at
    word_end = clauses.back_over_space(end - 1)
    word_start = clauses.back_over_word(word_end)
    word = clauses.text[word_start:word_end]
    if not word or not (word[0].isalpha() or word[0] == "_"):
        return None, at
    return word, word_start


def _stands_as_table(clauses: _Clauses, at: int) -> bool:
    """Whether position `at` is where a table reference goes.

    Steps back over what may stand between the clause word and the target: nothing, the prefix
    letter of an `E'…'` / `N'…'` string, or a qualifier such as Spark's `parquet.`.
    """
    text = clauses.text
    qualifier, at = _qualifier_before(clauses, at)
    end = clauses.back_over_space(at)
    if qualifier is None:
        start = clauses.back_over_word(end)
        prefix = text[start:end]
        if 1 <= len(prefix) <= 2 and prefix.isascii() and prefix.isalpha():
            end = clauses.back_over_space(start)
    start = clauses.back_over_word(end)
    word = text[start:end].upper()
    if word in _TABLE_KEYWORDS:
        return True
    if word == "FROM":
        return clauses.from_opens_clause(start)
    return bool(end) and text[end - 1] == "," and clauses.in_table_list(end - 1)


def _file_target(sql: str, stripped: str) -> str | None:
    """A description of a string or quoted path standing where a table belongs, else None.

    DuckDB reads `FROM 'x.csv'`, `FROM 'https://…'` and `FROM "/data/x.parquet"` as files, with no
    function call for `_DANGEROUS_FN_RE` to see; Spark reads `csv.`/path`` the same way. A string
    is never a table on any engine, so one in that position is refused whatever it holds. A quoted
    name is refused there only when it reads as a path, or when it is backticked under a Spark
    file format, since quoting an ordinary table is common.
    """
    neutral = _neutralize(sql)
    clauses = _Clauses(stripped, neutral.quoted + neutral.backticked)
    for at in neutral.literals:
        if _stands_as_table(clauses, min(at, len(stripped))):
            return "a string in place of a table"
    backticked = set(neutral.backticked)
    for start, end in neutral.quoted + neutral.backticked:
        qualifier, _ = _qualifier_before(clauses, start)
        spark_file = (start, end) in backticked and (qualifier or "").lower() in _SPARK_FILE_FORMATS
        named = spark_file or _PATHLIKE_RE.search(stripped[start:end])
        if end <= len(stripped) and named and _stands_as_table(clauses, start):
            return "a quoted path or URL in place of a table"
    return None


def check_read_only(sql: str | None) -> Refusal | None:
    """Return None if `sql` is a single safe read-only statement, else a `Refusal`.

    Every rejection is built with `refuse()` rather than `Refusal(...)`, so the reason comes from
    the contract's pinned table and no step here can classify itself.

    Rejection ladder (each step has its own detail AND its own remediation so the caller can
    correct — see `_REMEDIATION` for why one shared fix would not do):
      0. Empty SQL
      1. SQL longer than `_MAX_SQL_CHARS`
      1b. Dialect-ambiguous form (bare `--x`, MySQL `/*! ... */`, any `#` outside a
          literal) — raised from `_neutralize` because it can't be neutralized safely
          with one lexer. Note the third is not only a comment form: `#` is also a
          PostgreSQL operator and a SQL Server temp-table prefix, which is why the
          step is "ambiguous form" rather than "ambiguous comment"
      2. Multi-statement (any `;` outside literals/comments, except one trailing `;`)
      3. Doesn't open with SELECT or WITH (leading `(` tolerated)
      4. Contains a forbidden keyword (DML/DDL/TCL/session/pub-sub/lock/prepared/INTO)
      5. Contains a row-level lock clause (`FOR UPDATE` etc.)
      6. Calls a dangerous function, in any dialect the executor serves (`pg_sleep`,
          `pg_read_file`, `dblink`, `SLEEP`, `GET_LOCK`, `SYSTEM$…`, `OPENROWSET`,
          `read_csv`, ...)
      7. Reads a file by naming it as a table: a string, or a quoted path or URL, where a
          table belongs (`FROM 'x.csv'`, `FROM "/data/x.parquet"`, `(TABLE 'x.csv')`,
          Spark's ``parquet.`data` ``)
    """
    if not sql or not sql.strip():
        return refuse(RULE_READ_ONLY, detail="empty statement", remediation=_REMEDIATION["empty"])

    if len(sql) > _MAX_SQL_CHARS:
        return refuse(
            RULE_READ_ONLY,
            detail=(
                f"SQL is {len(sql)} characters; the guard caps at {_MAX_SQL_CHARS}. "
                "Real analytics SQL fits well under this."
            ),
            remediation=_REMEDIATION["too_long"],
        )

    # A `;` anywhere but the very end is refused on the RAW text, before any lexing. Every
    # statement-stacking bypass this gate has had was a lexer that disagreed with an engine about
    # where a string, name or comment ended, and each was closed one shape at a time. This closes
    # the class: whatever the neutralizer gets wrong, it cannot hide a separator that is not
    # there. The cost is a `;` inside a string or comment, which analytics SQL rarely carries.
    if ";" in _without_trailing_separators(sql):
        return refuse(
            RULE_READ_ONLY,
            detail=(
                "a semicolon may only end the statement — one inside a string, name or comment "
                "is refused too, so no reading of the statement can find a second one there"
            ),
            remediation=_REMEDIATION["multi_statement"],
        )

    # Blank out comments and string / dollar literals, and unwrap double-quoted
    # identifiers (`"pg_sleep"(10)` -> `pg_sleep(10)`), in one lexer-faithful pass so
    # nothing hidden inside a literal or comment can reach the checks below. See
    # `_neutralize` for why a single scan is required rather than layered regexes.
    try:
        stripped = _neutralize(sql).text
    except _GuardReject as reject:
        return refuse(RULE_READ_ONLY, detail=reject.detail, remediation=reject.remediation)

    # Allow exactly one trailing `;`. Any other `;` indicates a second statement —
    # the classic statement-stacking bypass (`COMMIT; DROP SCHEMA public CASCADE`).
    if stripped.endswith(";"):
        stripped = stripped[:-1].rstrip()
    if not stripped:
        return refuse(RULE_READ_ONLY, detail="empty statement", remediation=_REMEDIATION["empty"])
    if ";" in stripped:
        return refuse(
            RULE_READ_ONLY,
            detail="multiple statements are not allowed — send one SELECT",
            remediation=_REMEDIATION["multi_statement"],
        )

    if not _READ_ONLY_OPEN_RE.match(stripped):
        head = stripped.lstrip("(").split(None, 1)
        head = head[0].upper() if head else "?"
        return refuse(
            RULE_READ_ONLY,
            detail=f"only SELECT / WITH...SELECT is allowed (statement starts with {head})",
            remediation=_REMEDIATION["not_a_select"],
        )

    deny = _denied_keyword(sql, stripped)
    if deny:
        return refuse(
            RULE_READ_ONLY,
            detail=(
                f"keyword '{deny.group(1).upper()}' is not allowed — send a single "
                "SELECT / WITH...SELECT (no DML, DDL, transaction control, session-state, "
                "or prepared statements)"
            ),
            remediation=_REMEDIATION["denied_keyword"],
        )

    if _ROW_LOCK_RE.search(stripped):
        return refuse(
            RULE_READ_ONLY,
            detail="row-level lock clauses (FOR UPDATE / FOR SHARE / ...) are not allowed",
            remediation=_REMEDIATION["row_lock"],
        )

    fn = _DANGEROUS_FN_RE.search(stripped)
    if fn:
        return refuse(
            RULE_READ_ONLY,
            detail=(
                f"function `{fn.group(1)}` is not allowed — server-file / file or URL reader / OS / "
                "process-control / sleep / lock / notification / remote-SQL functions "
                "are blocked"
            ),
            remediation=_REMEDIATION["dangerous_function"],
        )

    target = _file_target(sql, stripped)
    if target:
        return refuse(
            RULE_READ_ONLY,
            detail=f"{target} is not allowed — it is read as a file or URL, not a table",
            remediation=_REMEDIATION["file_target"],
        )
    return None


# --- Recon / metadata functions (ACE-039) -----------------------------------
#
# FUNCTIONS ONLY. No schema names, no relation names, no relation-name prefixes, no system
# variables. Catalog RELATIONS are the model's to refuse, not this gate's: `check_table_scope`
# already rejects `pg_class` and `information_schema.tables` as tables the model does not declare,
# which is the same refusal reached by the gate that owns it. The relation half was therefore
# redundant where the model gate runs — and where it does not run, it was actively harmful: matching
# bare schema names on every engine refused a datasource whose `sys` schema holds ordinary user
# tables. A schema the model declares is a schema the caller may query.
#
# The residual is stated rather than hidden: on the vendored plugin layout `semantic_model.runtime`
# is absent by construction (it needs sqlglot and pydantic; the mirror is stdlib-only), so catalog
# relations have no gate there at all. Recon denial protects an operator from a caller who is not
# them, and on that layout the user owns the machine, the credentials and the role.
#
# Niladic keywords and register-type casts are in scope because they are the same primitive in a
# spelling the function matcher never sees: `current_user` is `current_user()` without the parens,
# and `'x'::regclass` is `to_regclass('x')` without them either — the cast errors when the object is
# absent, which is an object-existence oracle that rides inside a fully-scoped query.


def _recon_group(names: frozenset[str]) -> str:
    """Alternation body for a set of names, longest first.

    Longest-first is load-bearing rather than tidy: regex alternation takes the first branch that
    matches at a position, so `current_schema` listed before `current_schemas` would shadow it and
    the longer name would never match as a whole token.
    """
    return "|".join(sorted(names, key=len, reverse=True))


# Server / session / account metadata, matched only in their CALL form.
_RECON_PAREN_FNS = frozenset(
    {
        "version",
        "current_database",
        "current_schemas",  # pg, plural, takes a bool — the niladic `current_schema` is below
        "database",
        "schema",
        "user",  # MySQL user() / system_user() — the CALL form only
        "connection_id",
        "system_user",
        "current_account",  # snowflake
        "current_region",
        "current_version",
        "current_warehouse",
        "inet_server_addr",  # server / client network fingerprint (pg)
        "inet_server_port",
        "inet_client_addr",
        "inet_client_port",
    }
)

# Niladic metadata keywords — the special function spelled without parens. Bare `user`, `schema` and
# `database` are DELIBERATELY absent: they are Postgres niladic synonyms but far too common as
# intended column names, so only their call form (above) is denied. A known, minor
# username-fingerprint residual, taken knowingly in exchange for not refusing ordinary schemas.
_RECON_NILADIC = frozenset(
    {"current_user", "session_user", "current_catalog", "current_schema", "current_role"}
)

# The privilege-check family, enumerated rather than globbed. `has_\w+_privilege` also matched
# `has_active_privilege(...)` — a plausible user-defined function, and an over-refusal is the failure
# mode this list has already produced in real use.
_RECON_PRIVILEGE_FNS = frozenset(
    {
        "has_any_column_privilege",
        "has_column_privilege",
        "has_database_privilege",
        "has_foreign_data_wrapper_privilege",
        "has_function_privilege",
        "has_language_privilege",
        "has_largeobject_privilege",
        "has_parameter_privilege",
        "has_schema_privilege",
        "has_sequence_privilege",
        "has_server_privilege",
        "has_table_privilege",
        "has_tablespace_privilege",
        "has_type_privilege",
    }
)

# Call FAMILIES matched by prefix, each still requiring the trailing `(`. `pg_*` is a namespace ban
# and deliberately overlaps the dangerous-function list: `check_read_only` runs first and owns the
# label for what it names, and this is the backstop underneath — including for builtins that ship
# after this list is written. `to_reg*` resolves a name to an OID, the call form of the casts below.
_RECON_CALL_FAMILIES = (r"pg_\w+", r"to_reg\w+")

# Register types. `'secret'::regclass` errors when the object is absent, so it answers "does this
# exist?" without ever naming it in a FROM clause.
_RECON_REGTYPES = frozenset(
    {
        "regclass",
        "regcollation",
        "regconfig",
        "regdictionary",
        "regnamespace",
        "regoper",
        "regoperator",
        "regproc",
        "regprocedure",
        "regrole",
        "regtype",
    }
)

# A quoted name with a trailing `(` is STILL A CALL, so the paren matcher covers the niladic
# keywords too. Without that union `SELECT "current_schema"()` would be skipped by the niladic
# matcher (it is a quoted span) and missed by the paren matcher (`current_schemas` needs its `s`) —
# a hole the false-positive fix would otherwise open. This union is where the FP rule and the
# deny-list interact, and it is the only place they do.
_RECON_PAREN_RE = re.compile(
    r"\b("
    + _recon_group(_RECON_PAREN_FNS | _RECON_NILADIC | _RECON_PRIVILEGE_FNS)
    + "|"
    + "|".join(_RECON_CALL_FAMILIES)
    + r")\s*\(",
    re.IGNORECASE,
)
# `(?<!\.)` lets a qualified column through (`t.current_user`); the quoted-span check in
# `_recon_niladic_hit` handles the bare quoted spelling (`"current_user"`), which the neutralizer
# has by then unwrapped into something this pattern would otherwise match.
_RECON_NILADIC_RE = re.compile(
    r"(?<!\.)\b(" + _recon_group(_RECON_NILADIC) + r")\b", re.IGNORECASE
)
# Both cast spellings. `::reg*` anchors on the type name because `_neutralize` blanks the literal
# before it, so `'x'::regclass` arrives as ` ::regclass`. The `CAST(x AS reg*)` arm requires the
# closing paren so a column aliased `AS regclass` is not caught.
# The optional `\w+\s*\.\s*` is a SCHEMA QUALIFIER, and it is load-bearing:
# `'secret_table'::pg_catalog.regclass` is the same object-existence oracle in the spelling a
# deny-list that anchors straight after `::` never sees. `_neutralize` has already unwrapped quotes
# by this point, so `"pg_catalog"."regclass"` arrives here as `pg_catalog.regclass` and is covered
# by the same branch. The call matcher tolerated qualification already; this arm did not.
_RECON_CAST_RE = re.compile(
    r"::\s*(?:\w+\s*\.\s*)?(" + _recon_group(_RECON_REGTYPES) + r")\b"
    r"|\bAS\s+(?:\w+\s*\.\s*)?(" + _recon_group(_RECON_REGTYPES) + r")\s*\)",
    re.IGNORECASE,
)

_RECON_REMEDIATION = (
    "Remove the server-metadata call — query only the tables and columns your model declares. "
    "Server version, session identity, privilege probes and object-existence casts are never "
    "executed here."
)


def _recon_niladic_hit(neutral: _Neutralized) -> re.Match[str] | None:
    """The niladic keyword, skipping any occurrence that was a quoted identifier.

    The ONLY consumer of `_Neutralized.quoted`. A double-quoted bare word is unambiguously an
    identifier — `SELECT "current_user" FROM audit_log` reads a column — while the same word
    unquoted is the special function. The neutralizer drops the delimiters (that unwrapping is what
    keeps a welded `"pg_read_file"(...)` visible to the read-only gate), so the distinction survives
    only in the spans it reports.

    Containment must be FULL. A partial overlap means the span and the match disagree about where
    the token is, and the safe reading of a disagreement is not to skip.
    """
    for match in _RECON_NILADIC_RE.finditer(neutral.text):
        if not any(s <= match.start() and match.end() <= e for s, e in neutral.quoted):
            return match
    return None


def statement_fingerprint(sql: str | None) -> str | None:
    """`sql` with comments and string literals blanked and whitespace collapsed, or None when it
    cannot be read.

    Two statements share a fingerprint only when they differ in literal values, comments and spacing
    alone, so a fingerprint names a query's shape: the tables, columns, functions and operators are
    all still in it, case and all. That is what lets `execute_sql` recognise one of agami's own
    catalog queries without trusting who sent it (#523).
    """
    if not sql or not sql.strip():
        return None
    try:
        text = _neutralize(sql).text
    except _GuardReject:
        return None
    if text.endswith(";"):
        text = text[:-1]
    return " ".join(text.split()) or None


def check_no_recon(sql: str | None) -> Refusal | None:
    """Return ``None`` when ``sql`` calls no metadata / recon function, else a ``Refusal``.

    Runs immediately after :func:`check_read_only` at the shared executor chokepoint, over the SAME
    neutralized text — comments and literals blanked, quoted identifiers unwrapped — so a recon token
    hidden in a string cannot smuggle past and a legitimate mention inside one cannot false-trip.
    No second parser: this module is regex over `_neutralize`, and the sqlglot pass lives in
    `semantic_model.runtime`, which the vendored mirror cannot import.

    Order is fixed, so the label is deterministic: a name on both this list and the
    dangerous-function list refuses as ``read_only``, because that gate runs first and owns what it
    names (principle 9).
    """
    if not sql or not sql.strip():
        return None  # empty — `check_read_only` owns that rejection, and its remediation

    try:
        neutral = _neutralize(sql)
    except _GuardReject as reject:
        # A statement we cannot read is not a statement we caught fingerprinting the server. It
        # fails closed either way, but as `undetermined`/`unparseable` — labelling it `recon` told
        # the caller it had tried something it had not, and handed it a recon fix for a parse
        # problem. Unreachable at the chokepoint, where `check_read_only` runs the same neutralizer
        # and refuses first; reachable, and covered, as a standalone call.
        return refuse(
            RULE_UNPARSEABLE, detail=reject.detail, remediation=reject.remediation
        )

    match = (
        _RECON_PAREN_RE.search(neutral.text)
        or _recon_niladic_hit(neutral)
        or _RECON_CAST_RE.search(neutral.text)
    )
    if match is None:
        return None

    # Echo the token the caller itself sent, never the alternatives. A refusal that lists what IS
    # allowed is a schema-listing endpoint.
    hit = match.group(0).strip(" .(:")
    return refuse(
        RULE_RECON,
        detail=f"metadata/recon access is not allowed (`{hit}`)",
        remediation=_RECON_REMEDIATION,
    )
