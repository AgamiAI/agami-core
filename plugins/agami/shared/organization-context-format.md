# `datasource.md` — per-database human narrative

Free-form Markdown describing **what this database is about** in the human's own words: the company / product, what the data represents, who the users are. One file per profile at `<artifacts_dir>/<profile>/datasource.md` — context is database-specific.

## Two levels: the company record vs the per-datasource narrative

A deployment can connect several databases under **one company**. Company-wide context is written **once** at the deployment level and shared by every datasource; each datasource keeps its **own** vocabulary. Two homes, joined at read time:

| Level | Where | Holds | Written |
|---|---|---|---|
| **Company** (the deployment) | `<artifacts_dir>/organization.yaml` (the `OrgRecord`) + `<artifacts_dir>/organization.md` (company narrative) | company `name`/`description`, `fiscal_year_start_month`, `display_conventions` (currency/rounding/week_start), the company-wide `glossary`, and an auto-maintained `datasources` list — plus the company narrative prose | `name`/`description` + narrative at first onboarding; `datasources` rebuilt automatically on each onboard/deploy; conventions/glossary edited via `/agami-model` |
| **Datasource** (each profile) | `<artifacts_dir>/<profile>/datasource.yaml` + `<artifacts_dir>/<profile>/datasource.md` | that source's ontology (`key_terminology`, subject areas, …) and a **source-specific** narrative only | per profile |

`cli org-context` (local) and `get_datasource_schema` (served) both assemble these two levels: the **company block once**, then each datasource's per-database narrative + derived summary. A federated question spanning several datasources renders the company block **once** and both vocabularies. **With no company record, the output is just the per-database assembly** — no error, nothing to migrate. One difference on the served path: `get_datasource_schema` omits the derived **subject-area listing**, because the same response already carries those areas as structured `subject_areas`. Everything else — narrative, conventions, glossary, coded-value legends, counts — renders on both.

### Content-routing rule — where each kind of context goes

- **Company-wide** (fiscal year, company glossary, a display convention true for the whole company, "who we are" prose) → the **company record** (`organization.yaml` + root `organization.md`).
- **Source-specific** (what THIS database means, a term that resolves differently here) → the **per-profile** files (`<artifacts_dir>/<profile>/datasource.yaml` `key_terminology` / `<artifacts_dir>/<profile>/datasource.md`).
- **Per-column** units/encodings → the column's `field_metadata` in the structured model — **never** prose.
- **Personal / stylistic** (how *I* like results displayed) → `USER_MEMORY.md`.
- **A rule that spans several databases** (which system's figure wins when two disagree, how records match
  across systems) → the company narrative, `organization.md`, once. Not `USER_MEMORY.md`, and not again in
  each database's `datasource.md`: those then say only what is true of their own database.

### Say each fact once

On a server, every `get_datasource_schema` reply carries the company summary, `organization.md`,
`USER_MEMORY.md` and that database's `datasource.md`, whichever table the question is about. A
conversation can reach SQL without the overview call, so this text can't be sent once and assumed
remembered. A fact written into three of these files is therefore read three times on every call, and
every character of it is paid for on every question.

- **One home per fact**, by the routing rule above. A database's `datasource.md` points at a company rule
  by its subject ("see how the systems connect") at most; it never restates it.
- **Keep what changes a number:** the data's as-of date, the fiscal year and currency, which records to use
  for a figure, filters that change totals, how records link across systems. Leave out what changes none:
  history, connector or version names, table and row counts.
- **Targets:** the company text (summary, `organization.md` and `USER_MEMORY.md` together) under 4,000
  characters, and each `datasource.md` under 4,000. `sm context-check "<artifacts_dir>"` measures both
  and lists any sentence written word for word in two files; `model_deploy` prints the same warnings. A
  fact restated in other words is not caught by it: `/agami-model`'s "tidy" step finds those.
- The company summary in `organization.yaml` is not sent again when `organization.md` already contains it
  word for word, so onboarding writing the person's answer to both costs nothing.

The rest of this doc describes the per-datasource `datasource.md`.

**It holds the human narrative ONLY.** The factual summary — subject areas, conventions, and the decoded domain **glossary** — is NOT stored here. That's derived from the structured model at read time and combined with the narrative when a reader needs the full context. The two homes stay separate so:

- a human editing their prose can never accidentally overwrite or delete the auto facts, and
- the glossary always reaches the LLM, even if the narrative file is empty or hand-mangled.

Local-only. Never sent in telemetry.

## The two parts of "domain context"

| Part | Where it lives | Who owns it |
|---|---|---|
| **Narrative** — what the company/product is, who the users are | `datasource.md` (this file) | the human (free prose) |
| **Glossary** — term → meaning (e.g. `MRR` → "monthly recurring revenue") | `key_terminology` field on `datasource.yaml` (structured) | written by enrichment / `set-terminology`; surfaced read-only |
| **Summary** — shape, subject areas, conventions (units/currency) | derived from the model each time | computed, never stored |

`sm org-context "<root>"` (`<root>` is the database's model folder, `<artifacts_dir>/<profile>`) assembles all three for a reader: the narrative (HTML comments stripped) + a `## Model summary (auto-generated from your schema)` block with the subject areas, conventions, and glossary. The model explorer shows the narrative as an **editable** field and the derived summary as a **read-only** field beneath it.

## Why it's separate from `USER_MEMORY.md`

| File | Scope | Examples |
|---|---|---|
| `<artifacts_dir>/USER_MEMORY.md` | **User preferences**, across every database | "default window: last 30 days", "show currency as EUR" |
| `<artifacts_dir>/<profile>/datasource.md` | **Domain narrative** for this database | "We swap EV batteries at stations; a 'member' has an active plan." |

`datasource.md` answers *what does this data mean*; `USER_MEMORY.md` answers *how should I display / filter results*.

## Format

Just Markdown. No required schema — free prose under `# About this database`. On the skip path the skill writes a tiny starter (a prompt comment, nothing else):

```markdown
# About this database

<!-- Describe what only you know: what the company/product is, who the users are,
     and what your key terms mean. agami already knows your schema — this is for the
     human context it can't infer. Leaving this as-is is fine; agami still works. -->
```

The user replaces the comment with real prose, or leaves it — agami works either way, because the summary + glossary come from the model regardless.

## Where each kind of fact goes

- **Narrative / "what we are"** → `datasource.md` (this file).
- **A term's meaning** ("gold tier = lifetime spend > $10k", an acronym → its expansion) → the structured `key_terminology` field via `cli set-terminology`. It then renders into the derived summary automatically — no file edit needed.
- **A display/formatting convention** tied to a column (currency/unit) → the column's `caveat`/`value_transform` in the model. A genuinely cross-cutting presentation rule → `USER_MEMORY.md`.

## When the skill loads it

- **`query-database`** — Phase 1d.2 runs `cli org-context`, injecting the combined narrative + derived summary under `## Datasource context`, ahead of `## User memory`.
- **`connect`** — enrichment uses the narrative (if any) as a domain prior for descriptions; writes the glossary to `key_terminology`; writes the starter on the skip path.

If there's no narrative and no model, the context is empty — never an error.

## Privacy

Local-only: never sent anywhere, read only by the agami skills running locally, `chmod 600` on creation. If the user shares `<artifacts_dir>/<profile>/` with a teammate, the file goes with the model — a deliberate user action.
