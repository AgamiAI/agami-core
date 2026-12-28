# The governance layer (in depth)

Most AI data agents quietly pick a join, quietly pick a definition of "revenue",
and quietly return a number. agami makes every one of those decisions **auditable**:
each one is either derived from something your database already guarantees, or
approved by a named person — and every answer carries a receipt showing which. The receipt, and
everything else sent to the AI client, says only *whether* a definition is approved; who approved
it stays in the model, for the people who own it.

This page is the deep dive. For the summary, see the [README](../README.md#the-governance-layer).

## How it works, in three moves

1. **Every join, metric, and entity carries a trust block** — a confidence label and a
   review state (detailed below). Things the database vouches for (declared foreign keys,
   self-evident structural column names) auto-approve; anything the model *inferred*
   stays `unreviewed` until a human signs it off.
2. **You sign off what needs eyes, in one queue.** `/agami-model review` lists the unreviewed
   entries in the chat and asks about them on question cards. **Metrics** must be signed off before the runtime treats them as truth
   (Rule 1); **joins and entities** are usable-but-flagged until confirmed (Rule 2).
3. **Every answer ships a receipt** — the exact SQL, the joins and metrics it used with
   their review state, and the model snapshot it pinned. If any unreviewed entry was
   used, the receipt says so, plainly. And where an analysis has not shipped yet, the
   receipt says *that* plainly too, rather than leaving the section empty and letting
   silence read as clean.

There is **no threshold to tune.** The governance layer is driven by review *state*
(`unreviewed` / `approved` / `rejected` / `stale`), not a numeric score you configure —
so "governed" means a person or the database vouched for it, not "the confidence was
above 0.8".

## Every entry carries a confidence + a review state

`agami-connect` writes each join, metric, and entity with a flat **trust block** —
a confidence label, a review state, and (once approved) a sign-off identity. No
vendor blobs, no numeric scores to tune:

```yaml
# a relationship in subject_areas/<area>/relationships.yaml
- from_table: orders
  to_table: customers
  from_column: customer_id
  to_column: id
  relationship: many_to_one
  confidence: confirmed        # confirmed | inferred | proposed
  review_state: approved       # unreviewed | approved | rejected | stale | not_applicable
  signed_off_by: null          # set when a human approves
  signed_off_at: null
  signed_off_role: null        # cfo | cto | data_lead | engineer | analyst | other
```

A **metric** carries the same block plus its definition — prose `calculation` +
per-dialect `bindings` — so an answer can show exactly what "revenue" means and
who vouched for it.

Auto-approve collapses the queue to what actually needs human eyes:
- A **DB-declared foreign key** → relationship `confidence: confirmed`,
  `review_state: approved` (the database already vouches for it).
- A **probe-inferred** join (name + value overlap, no declared FK) →
  `confidence: proposed` / `inferred`, `review_state: unreviewed`.
- A column with a **self-evident structural name** (`id`, `*_id`, `created_at`,
  `email`, `status`, `is_*`/`has_*` flags…) needs no description and is never
  queued.

Everything inferred stays `unreviewed` and comes up for sign-off in `/agami-model review`.

## Editing an approved entry sends it back to review

A sign-off covers the definition that was approved, not whatever the entry says later. An edit
(`sm curate`, the explorer's Edit) that changes what an approved metric, entity or join computes
or connects — a binding or calculation, unit, source tables, filters, an entity's mappings, a
join's columns, `on:` or cardinality — sets it to `stale`. A stale entry is back in the Review
tab and is **not signed off**: a receipt shows its `review_state: stale` like any other entry that
isn't `approved`. Its old `signed_off_*` stay as a record of the approval it lost; re-approving it
records the new signer and time. A sign-off field (`review_state`, `signed_off_*`, `confidence`,
`migrated_from`) is never set by an edit: use approve, reject or include, so an approval always
records who gave it.

Only cosmetic fields keep the approval: `description` and `other_names`, a metric's
`business_question`, a metric's or entity's `caveats`, an entity's `plural`, and a join's `for_questions_about`. They
describe an entry or steer which one a question picks, and change no SQL; an entity's
`value_pattern` and `value_format_hint` change which rows a typed value matches, so they are not
cosmetic. The list is an allow-list, so a field added later counts as a change to the
definition. An edit that sets a field to the value it already has changes nothing, and an edit of
an `unreviewed` or `stale` entry leaves its state as it is. In one batch, an approve after the
edit signs off the edited version (the explorer sends approvals after edits); an edit after the
approve leaves the entry stale.

The Review tab, `sm review-queue` and `sm approve-queue` show what changed on a stale entry since
its approval, read from `curation_log.jsonl` — e.g. *binding (sqlite) changed from SUM(amount) to
SUM(amount) - SUM(discount)*, with who made each edit and when. When the log doesn't reach back to
the edit that took the approval away, the entry still shows as stale, with *changes not
recorded*. Only that entry's own edits are shown: a cross-area metric's history never includes a
same-named metric's edits in a subject area, and a table move brings an entry's earlier edits with
it only when the move carried that entry (its log entry lists them under `carried`). A join's
history follows only the copy a move kept (the move's log entry lists the joins it placed under
`joins`); when the move merged two copies, the history says so and that the other copy's changes
are not recorded.

A refresh (`introspect --append`) re-labels only the joins introspection approved itself, so it
never touches a join a person edited: a stale join is not one of those, and it keeps its edited
columns, cardinality and `stale` state.

## Rule 1 vs Rule 2 — and the hybrid review order

- **Rule 1 — metrics** (always queue): a metric must be signed off — a
  `signed_off_by` email AND a `signed_off_role` AND a non-empty `calculation` —
  before the runtime treats it as truth. Highest blast radius: one bad metric
  skews every report that uses it. The validator enforces all three before a
  metric can be `approved`.
- **Rule 2 — joins & entities** (lazy): usable while `unreviewed`; they
  self-approve as you query and surface on the answer's receipt until confirmed. No
  threshold to tune — it's review *state*, not a number.

At runtime, `agami-query` still **answers** questions that use `unreviewed`
metrics, joins, or entities — but every unreviewed entry it relied on arrives on
the receipt carrying its own `review_state`, and the report reads that state to
raise its banners: an unreviewed **join** raises the trust banner (with a pointer
to `/agami-model review`), an unapproved **metric** raises the approve/change banner,
whose buttons write your decision straight back into the model. Nothing is
silently trusted; nothing is hard-blocked. Only `rejected` (excluded) entries are
dropped entirely — those never appear in an answer.

**Hybrid review order in `/agami-connect`**: Phase 4 surfaces a Rule 1 sign-off
gate *before* seed examples are generated (Phase 5). Reason: seed SQL exercises
metric definitions; signing them off first means the seeds inherit approved truth
instead of LLM guesses. Rule 2 polish (low-confidence joins / field descriptions)
stays in Phase 7's optional collapsed panel — it self-approves as the user queries
and never blocks the path to first answer.

## The review queue

`/agami-model review` (or "review my model") lists what needs sign-off in the chat, as a
short table: each metric, entity or guessed join with its one-line meaning. Then a question
card asks **Approve all**, **Review one by one** or **Skip for now** (unsigned items still
answer, with a warning). One by one, a card holds up to four items, each with **Approve** /
**Reject** / **Approve all remaining** / **Review on a page**, and "Other" takes a change to the
definition in your own words; agami edits it with `sm curate` and asks about that one again.
**Approve all remaining** first lists the items you haven't been shown and asks once more: a
sign-off is never recorded for a definition you didn't see, and a bulk sign-off is marked
`"bulk": true` in `curation_log.jsonl`. Personal-data columns come up on one card, "Hide these
from queries".

Approving stamps the curator's email + role (asked once on a card and saved). agami applies
each decision, runs the validator, and commits the result to `<artifacts_dir>/<profile>/.git/`.

The model explorer page, with its **Review** tab, per-card Approve / Reject / Edit buttons,
group-level "Approve all" / "Reject all", and a personal-data tab where each column can be
hidden, is the optional full view: pick **Review on a page** on any review question and it opens
on that list. You decide the whole list there and press **Save decisions**: the page sends them
to a one-time helper on `127.0.0.1`, and agami applies them with the same `sm curate` call a card
uses (the validator, the curation log, and your saved sign-off identity, which the page shows and
cannot change), then says what changed in one line. Nothing is copied or pasted. A "Generate
feedback for Claude" block from an older page is still accepted when pasted into the chat.

## Every answer ships a receipt

The receipt is **five sections** — columns, tables, joins, aggregates, assumptions —
and every one of them is always present. Each carries what it established (`items`)
and, separately, a plain sentence saying what it did **not** (`undetermined`). Those
are two different facts, and keeping them apart is the whole point:

| `items` | `undetermined` | what it means |
| --- | --- | --- |
| set | null | established, here it is |
| empty | null | checked, and there was nothing to report |
| empty | set | **not checked**, and here is why |
| set | set | partly established, and here is what is missing |

On a **server** there is a fifth reason a section can be undetermined, and it is a deployment
posture rather than a degradation: an operator has turned the semantic-model pass off
(`AGAMI_GOVERNANCE_ENFORCED`, off by default). Then all five sections read *"the semantic-model
checks are turned off in this deployment, so nothing in the statement was checked against the
model"*, with no findings attached, and the audit row carries the same. That is the row-three case
above and it is the point of the design: a server can be brought up before the model-aware checks
have been validated against your data, and no answer it gives is ever presented as governed while
that is true. See the [self-hosting reference](self-hosting.md).

Before this, an unchecked section and a clean one were both the empty list, so
silence read as clean. Today what a section could not establish says so where you
read the answer, and it says it in the caller's own numbers rather than naming
anything. A `COUNT(*)` whose source tables cannot be resolved is the live example:
the aggregates section reports that whether a join multiplies it is **not
established**, rather than leaving it off a list you would read as "no problem".
The same line goes null the moment there is genuinely nothing left to say, which
is what makes it worth reading.

Every `agami-query` answer includes a "Provenance for this answer" panel drawing
all of it:

- Tables touched — **one row per reference**, not per table, so a table read twice
  is listed twice; each with the name as written, the name the model resolved it
  to, and a row estimate. A reference the model does not declare (a CTE, say) says
  so instead of showing blanks
- Joins this query made — **one row per join the statement wrote**, each with the
  condition it joined on and whether your model declares a relationship for it. A
  join that matched one carries that relationship's cardinality, confidence +
  review state; one that matched none carries no sign-off trail, because there is
  no declaration for a signature to be about
- Metric definitions invoked, with author + sign-off date
- The columns the statement referenced
- Source-data freshness per table (when the DB exposes it)
- The assumptions agami made: the AI-written column meanings the answer leaned on
- Each section's "not established" sentence, where it has one
- Model snapshot hash (so the answer is reproducible from
  `<artifacts_dir>/<profile>/.snapshots/<hash>/`)

The statement itself is not in this panel: each report section carries its own
SQL, under that section's own disclosure, next to the numbers it produced.

In the chat, the answer card after every query offers **Sign off the definitions used** when the
answer relied on an unsigned metric. The chart page (the answer's full view, on **Show as a
chart**) carries the full receipt. Above the report, two banners: one if any join it used is unreviewed, one if any
metric it used is unapproved. The metric banner's Approve / Change buttons queue
your decision; your choice goes back to Claude to apply. Nothing lands in the
model until you send it.

## Examples validation

Phase 5 of `agami-connect` generates 10–12 NL→SQL seed examples that each satisfy
one of five **analytical shapes**: aggregation with a measure, segmentation, time
comparison, filtered top-N with context, or cohort / retention. Plain row-listing
is disqualified. Each seed is EXPLAIN-validated against the live DB, then shown in the
chat as a table (question, rows returned, or the error) with one card: keep all that ran,
review the failing ones, drop them, or review all one by one (Keep / Drop / Fix, with the fix
described in "Other"). The examples-validation page
(`<artifacts_dir>/local/examples-validation/<ts>.html`), with Validate / Reject / Edit /
Add note buttons, is the optional full view: **Mark them on a page** on the card opens it, and
its **Save decisions** sends your marks back to the chat, which keeps, drops and fixes them with
the same commands the cards use.
