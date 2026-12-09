# File layout — what lives where

`<plugin_root>` is defined at the top of `invocation-conventions.md`.

Everything agami stores lives under **one folder the user chooses** — the *artifacts dir*. Inside it, the **committable model** sits next to a gitignored **`local/`** subfolder that holds secrets + per-user state, so you can check the model into a team repo without ever risking a credential leak, and there's no separate `~/.agami` to hunt for.

The only thing outside the folder is a one-line, non-sensitive **pointer** at `~/.config/agami/path` recording the folder's location (so a fresh shell can find it). `AGAMI_ARTIFACTS_DIR` overrides it.

## `<artifacts_dir>/local/` — secrets + per-user ephemeral state — **NEVER committed** (gitignored)

Everything in here is either a secret, an auth file derived from a secret, or per-user data that wouldn't make sense to share. It's the consolidated replacement for the old `~/.agami/`.

| Path (under `<artifacts_dir>/local/`) | What it is |
|---|---|
| `credentials` | INI file, chmod 600 — the only place credentials live |
| `.pgpass`, `.mysql.cnf`, `.snowsql.cnf` | Provider-native auth files materialized from credentials |
| `.config` | JSON — `active_profile`, `tool_paths`, `reviewer_email`, `reviewer_role` (NOT `artifacts_dir` — that's the pointer's job now) |
| `.optins` | JSON — GitHub-star ask state |
| `query_log.jsonl` | Personal record of every query you ran |
| `charts/<profile>/<ts>.html` | Per-query HTML reports |
| `exports/<profile>/<ts>.csv` | Per-query CSV exports |
| `{review,model,examples-validation,eval}/<profile>/<ts>.html` | Per-profile dashboards. The `eval` kind also holds a JSON run artifact per run — the answer key and the generated statement, side by side |
| `reconcile/<ts>/` | One reconcile run: `intake.json` (the run's own copy of what runs), `intake.html`, `rows.jsonl`, `report-items.json`, `report.html`, `ledger.json`, `findings.json`, `query_defects.json`, and `rows/<n>/` holding each supplied statement, its run record, receipts, probe plans and probe CSVs. Question text and SQL, never result rows beyond one recorded cell. See [`part-ledger.md`](part-ledger.md) |
| `serve/`, `tunnels/` | The copied MCP server; SSH tunnel scripts |
| `.duckdb_init_*.sql` | Ephemeral, chmod-600 — federation init files, deleted after the query |

**Convention:** `<artifacts_dir>/.gitignore` excludes `local/` (agami writes this automatically). `local/` is **not** a dotfolder — it's visible/discoverable on purpose; the `.gitignore` (not hiding) is what keeps it out of commits.

## `<artifacts_dir>/` — the committable model — sharable

Everything else in here is non-secret and team-useful. The default location is `~/agami-artifacts/`, but the user picks it during `agami-connect (Phase 0a)` (see "Configuring the artifacts dir" below). The semantic model is a small tree of YAML files under `<artifacts_dir>/<profile>/` — `datasource.yaml` at the root plus a `subject_areas/<area>/` directory per subject area.

| Path | What it is |
|---|---|
| `USER_MEMORY.md` | Top-level — cross-database preferences (default filters, currency, display rules). Power users committing this share their tuning with the team. |
| `<profile>/datasource.yaml` | Org root: description, the `key_terminology` glossary, declared `ambiguities` (questions with more than one meaning: their options, a default, whether the agent asks or answers-and-offers, and what they're tied to: `applies_to` tables, or more finely `columns` (`table.column`), `column_groups` (`table.group`) or `metrics`, so a reply carries the full entry only when it opens one of them, and otherwise a signpost that asks for it by name through `ambiguity_names`); `/agami-connect` proposes them from the data (`sm open-questions`) and writes one only when a person confirms it (`sm curate`'s `add` op, signed), storage-connection + subject-area references, and cross-area relationships / entities / metrics |
| `<profile>/datasources/<connection>/storage.yaml` | Physical connection metadata (storage type + config; **no secrets** — references, not values) |
| `<profile>/subject_areas/<area>/subject_area.yaml` | Subject-area definition: name + the tables it exposes (TableRefs, with optional column-group scoping) |
| `<profile>/subject_areas/<area>/tables/<table>.yaml` | Canonical table (one per file): columns + types, primary-key grain, foreign keys, `column_groups`, choice fields, caveats, performance hints |
| `<profile>/subject_areas/<area>/metrics/<slug>.yaml`, `entities/<slug>.yaml` | One metric / entity per file |
| `<profile>/subject_areas/<area>/relationships.yaml` | In-area join edges (cardinality + trust block) |
| `<profile>/prompt_examples/<area>/examples.yaml` | Per-area NL→SQL few-shot library |
| `<profile>/golden_datasets/<name>.yaml` | The profile's golden datasets — each case a question, its answer key, and how strictly to compare. **Written by `/agami-save-golden`** (or by hand): a bank of questions imports unconfirmed, and an answer somebody verified is saved confirmed with its receipt. Append-only — a write that would change an item already there stops and shows the before and the after. `/agami-eval` reads these and never writes one |
| `<profile>/datasource.md` | Per-profile human narrative (the model-derived summary + glossary are assembled at read time, not stored here) |
| `<profile>/.snapshots/<hash>/` | Pinned model snapshots — an answer reproduces against the hash it ran on |

**Why a tree of small files rather than one big YAML:** the query path and the explorer lazy-load only what a question (or view) needs — one table's file, not a 1000-table monolith. Git diffs stay small (editing one table's metadata touches one small file), and the model never has to be parsed all at once. Relationships, metrics, and entities live at the **area** level, not inside a table file.

**Convention:** to share with a team, point `artifacts_dir` at a subdirectory of a git-tracked repo. Example: `~/code/myteam/data-stack/agami/` — checked in alongside dbt models, etc.

## Configuring `artifacts_dir`

The location is set once during `agami-connect (Phase 0a)` via an `AskUserQuestion`. The choice persists in the **pointer** at `~/.config/agami/path` (a one-line file holding the path) — NOT in `.config`, because `.config` itself now lives *inside* the artifacts dir (`<artifacts_dir>/local/.config`), so it can't also be where the location is stored.

### Resolution order (every skill + script follows the same chain)

1. **`AGAMI_ARTIFACTS_DIR` env var** — highest priority, for "this session only" overrides.
2. **`~/.config/agami/path` pointer** — the one line written by `agami-connect (Phase 0a)`, persists across sessions.
3. **Default**: `$HOME/agami-artifacts`.

The secrets/state dir is always `<artifacts_dir>/local/`; credentials are `<artifacts_dir>/local/credentials`; the config is `<artifacts_dir>/local/.config`.

### Resolving in bash

```bash
artifacts_dir="${AGAMI_ARTIFACTS_DIR:-}"
if [ -z "$artifacts_dir" ] && [ -f "$HOME/.config/agami/path" ]; then
  artifacts_dir="$(tr -d '\n' < "$HOME/.config/agami/path")"
fi
artifacts_dir="${artifacts_dir:-$HOME/agami-artifacts}"
local_dir="$artifacts_dir/local"   # credentials, .config, dashboards, logs
```

### Resolving in Python

Scripts import `agami_paths` (the single source of truth): `agami_paths.artifacts_dir()`, `.local_dir()`, `.credentials_path()`, `.config_path()`, etc. The semantic-model tools (`sm …` / `semantic_model.cli`) take the profile root (`<artifacts_dir>/<profile>/`) as a positional argument.

### Resolve first: the one step every skill starts with

Every skill that reads a model or credentials runs this **before anything else touches
`<artifacts_dir>`**, before any credentials check and before any preflight that reads a file there:

```bash
bash "<plugin_root>/scripts/py" resolve_artifacts.py [--profile <name>]
```

It prints `{data}` with `artifacts_dir`, `profile`, `profile_dir`, `credentials_path`,
`credentials_present` (the profile has a `[section]` there), `models` (the profiles in that folder
that have a model) and `status`. From then on, every path in the skill is built from that answer and
nothing else: `<artifacts_dir>` is `data.artifacts_dir`, `<profile>` is `data.profile`, the credentials
check reads `data.credentials_present`. Don't work the folder out again by hand, and don't read the
pointer file or `.config` yourself. Pass `--profile` only when the person or a page named one.

Branch on `data.status`:

- **`ready`**: the profile has a model. Carry on.
- **`choose_profile`**: the folder has models but none is chosen. Either several have a model and none
  is active, or `.config`'s active database no longer has a model (`data.stale_active_profile` names
  it). Ask which on a card ([`question-cards.md`](question-cards.md)): one question, header `Database`,
  one option per name in `data.models` (up to four; more go in "Other"), even when there is only one.
  When `data.stale_active_profile` is set, say `data.detail` in one line above the card so the person
  knows why they are asked. Then run the resolver again with `--profile <picked>`. Never start a new
  connection from this status: the folder already has models.
- **`no_model`**: say `data.detail` in one line. It names the folder, and when `AGAMI_PROFILE` points at
  a database with no model it says that instead. Then stop, or hand off to agami-connect where the skill
  says to: it builds into this same folder. A profile the person or a page named (`--profile`), or
  `AGAMI_PROFILE`, is never swapped for another: the resolver reports it as `no_model` rather than a
  card, and an `AGAMI_PROFILE` with no model always stops without connecting (below).
- **`ok: false`** (no `data`): the saved folder pointer can't be read. Say the anomaly's `detail` and
  stop; don't guess a folder.

A file the resolver can't read (`.config`, the credentials file) comes back as an anomaly with a fixed
`detail` and never its contents: carry on with `data` and mention the anomaly in one line.

**Never search the home folder, or any other folder, for a model or a `datasource.yaml`.** The resolved
folder is the only place this run's model can be. A model found anywhere else belongs to another
folder: reading it answers from the wrong semantic model, and writing there (scratch files, a
reconcile run) changes a model the person did not choose.

### When `AGAMI_PROFILE` names a database with no model

`AGAMI_PROFILE` wins over `.config`'s `active_profile`, so a variable left set to a database that has no
model (say `main`) points every skill at nothing. The resolver above reports it as `no_model`, with a
`detail` that names the variable, the database and the databases that have a model: say it in one line
and stop. Do not start a new connection under that name. (agami-connect, which runs
`connect_resolve.py` instead, sees the same case as its `env_profile_has_no_model` anomaly.)

## Permissions

- `<artifacts_dir>/local/` is `chmod 700`. Files inside (`credentials`, `.pgpass`, …) are `chmod 600`.
- The rest of `<artifacts_dir>/` is `chmod 755` by default (sharable). Model files are `chmod 644`. **Don't `chmod 600` the artifacts dir** — that prevents teammates from reading a checked-in copy.

## Migration from a legacy (v1) profile

Older profiles used a per-schema layout (`index.yaml` + `<schema>/_schema.yaml` + per-table files at the profile root). On the first introspect after upgrade, the engine **auto-detects** any such legacy artifacts at the profile root, **moves them into `.legacy_backup/`** (so nothing is silently clobbered and the old model is recoverable), and writes the v2 tree (`datasource.yaml` + `subject_areas/…`) in their place. It's one-shot per profile and surfaces a one-liner when it happens. `USER_MEMORY.md` and credentials are untouched.

## Why this split exists

Three concrete wins:

1. **Zero credential-leak risk on commit.** Before, accidentally `git add <artifacts_dir>/local/` would commit the password. Now `<artifacts_dir>/local/` is gitignored by default and `<artifacts_dir>/` is the only place anything goes when teams share.
2. **Team workflows just work.** `cd ~/code/myteam/data && git add agami/` commits everyone's tuned semantic model, examples, datasource.md, and USER_MEMORY.md preferences. One command.
3. **Power users can override per-environment.** Set `AGAMI_ARTIFACTS_DIR=/path/to/staging-models` for an experimental session without touching the global config.
