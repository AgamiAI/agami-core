# Installing the agami-core MCP server (for AI agents)

This guide is for an AI agent (Cline, Claude Code, Cursor, or similar) that is setting up the
agami-core MCP server for a user. Follow it in order. Every command and setting here matches the
released package; don't add flags that aren't listed.

agami-core is the governance layer between an AI agent and a database. Its MCP server is a local
**stdio** server: the client starts it as a child process, and it never opens a network port. It
serves a semantic model (YAML files on the user's machine) and runs **read-only** SQL against the
user's database with the credentials stored on that machine.

## What the server needs

The server reads two things from the user's **artifacts folder**. It finds that folder in this
order:

1. `AGAMI_ARTIFACTS_DIR`, when set.
2. The folder named in the pointer file `~/.config/agami/path`. The agami plugin writes this file,
   so anyone who has used the plugin probably has one.
3. `~/agami-artifacts`.

The folder holds:

| Path | What it is |
|---|---|
| `<artifacts_dir>/local/credentials` | An INI file with one `[<profile>]` section per database. It must be `chmod 600`. |
| `<artifacts_dir>/<profile>/` | The semantic model for that database (`datasource.yaml`, `subject_areas/`, and so on). |

A **profile** is a name the user picks for one database, such as `sales`. The credentials section
and the model folder share that name.

The server doesn't create either of these. With neither in place it starts and lists its tools, but
`list_datasources` returns an empty list. So the setup has two parts: start the server (steps 1 to
3), then give it a database (step 4, sample first).

## 1. Prerequisites

- **uv**, which provides `uvx`. Check with `uvx --version`. If it's missing, install it one of
  these ways:
  - macOS or Linux: `curl -LsSf https://astral.sh/uv/install.sh | sh`
  - Windows (PowerShell): `powershell -ExecutionPolicy ByPass -c "irm https://astral.sh/uv/install.ps1 | iex"`
  - Any OS with Python: `pip install uv`
  - macOS with Homebrew: `brew install uv`

  Then open a new shell, or add uv's install folder (usually `~/.local/bin`) to `PATH`.
- **Python 3.10 or newer.** uv downloads a suitable Python by itself when none is installed, so
  there's usually nothing to do.
- **git**, only to fetch the sample database in step 4a.

No database CLI is needed. The server uses the Python driver it installs from the extra you pick in
step 2.

## 2. Pick the driver extra

Ask the user which database they use, then pick the matching extra. The `model` extra is always
included; it carries the semantic-model libraries.

| User's database | Command to start the server |
|---|---|
| PostgreSQL or Supabase | `uvx --with "agami-core[model,postgres]" agami-core` |
| Amazon Redshift | `uvx --with "agami-core[model,redshift]" agami-core` |
| MySQL or MariaDB | `uvx --with "agami-core[model,mysql]" agami-core` |
| Snowflake | `uvx --with "agami-core[model,snowflake]" agami-core` |
| Google BigQuery | `uvx --with "agami-core[model,bigquery]" agami-core` |
| SQL Server or Azure SQL | `uvx --with "agami-core[model,sqlserver]" agami-core` |
| Oracle | `uvx --with "agami-core[model,oracle]" agami-core` |
| Databricks SQL | `uvx --with "agami-core[model,databricks]" agami-core` |
| Trino or Presto | `uvx --with "agami-core[model,trino]" agami-core` |
| DuckDB file | `uvx --with "agami-core[model,duckdb]" agami-core` |
| SQLite file, or the sample | `uvx --with "agami-core[model,sqlite]" agami-core` |

Notes:

- To serve databases of two types from one server, list both extras:
  `agami-core[model,postgres,snowflake]`.
- To pin a release, add it inside the quotes: `"agami-core[model,postgres]==0.10.0"`.
- On macOS and Windows, the credentials file may store passwords in the OS keychain
  (`password = keyring:agami/<profile>`). Then add the `keyring` extra too:
  `agami-core[model,postgres,keyring]`. Linux setups keep the password in the file.
- The server speaks JSON-RPC on stdin and stdout and waits for a client. Run by hand, it prints
  `[agami-mcp] starting (version …)` to stderr and then waits. That's expected; stop it with Ctrl+C.

## 3. Add the server to the MCP client

Use `uvx` as the command and split the rest into `args`. Use the extra from step 2. The examples
below use `sqlite` so they work with the sample in step 4a; change it to the user's database.

### Cline

Add this entry under `mcpServers` in `cline_mcp_settings.json` (keep any servers already there):

```json
{
  "mcpServers": {
    "agami": {
      "command": "uvx",
      "args": ["--with", "agami-core[model,sqlite]", "agami-core"],
      "env": {
        "AGAMI_PROFILE": "agami-example"
      },
      "disabled": false,
      "autoApprove": []
    }
  }
}
```

All four tools are read-only, so the user may choose to add them to `autoApprove`:
`["list_datasources", "get_datasource_schema", "get_prompt_examples", "execute_sql"]`. Leave it
empty unless the user asks.

### Claude Desktop, Cursor, Windsurf, and other `mcpServers` clients

```json
{
  "mcpServers": {
    "agami": {
      "command": "uvx",
      "args": ["--with", "agami-core[model,sqlite]", "agami-core"],
      "env": {
        "AGAMI_PROFILE": "agami-example"
      }
    }
  }
}
```

### VS Code

VS Code's `mcp.json` (for example `.vscode/mcp.json`) uses `servers` as the root key, not
`mcpServers`:

```json
{
  "servers": {
    "agami": {
      "type": "stdio",
      "command": "uvx",
      "args": ["--with", "agami-core[model,sqlite]", "agami-core"],
      "env": {
        "AGAMI_PROFILE": "agami-example"
      }
    }
  }
}
```

### Claude Code

```bash
claude mcp add agami --env AGAMI_PROFILE=agami-example -- uvx --with "agami-core[model,sqlite]" agami-core
```

### Environment variables

All are optional.

| Variable | What it does | Default |
|---|---|---|
| `AGAMI_PROFILE` | The profile (database) the tools use when a call doesn't name one. | The profile the agami plugin last used, else `default` |
| `AGAMI_ARTIFACTS_DIR` | The artifacts folder. Use an absolute path. | The folder in `~/.config/agami/path`, else `~/agami-artifacts` |
| `AGAMI_SQL_MAX_ROWS` | The most rows one `execute_sql` call returns. | `1000` |
| `AGAMI_SQL_TIMEOUT_S` | Per-statement timeout, in seconds. | `30` |

Always set `AGAMI_PROFILE` to the profile you set up in step 4. Without it, a call that names no
datasource falls back to a profile called `default`, and fails if there isn't one. Every tool also
takes a `datasource` argument that names the profile for that one call.

Credentials don't go in `env`. They go in the credentials file (step 4).

After editing the config, restart the server from the client (or fully quit and reopen the app).

## 4. Give the server a database

### 4a. Zero-setup sample (try this first)

agami-core ships a sample store database (SQLite, about 1.5 MB) with a ready-made semantic model.
It needs no database server and no credentials. The sample's files live in the GitHub repository,
not in the PyPI package, so fetch them first. These commands are for macOS and Linux:

```bash
# 1. Fetch the repository (any folder works; this one is temporary).
[ -d /tmp/agami-core-src ] || git clone --depth 1 https://github.com/AgamiAI/agami-core.git /tmp/agami-core-src

# 2. Find the artifacts folder the server will read (same order as the server uses),
#    make its private folder, and build the sample database from its SQL seed.
if [ -n "$AGAMI_ARTIFACTS_DIR" ]; then ART="$AGAMI_ARTIFACTS_DIR"
elif [ -s "$HOME/.config/agami/path" ]; then ART="$(head -n 1 "$HOME/.config/agami/path")"
else ART="$HOME/agami-artifacts"; fi
mkdir -p "$ART/local/samples" && chmod 700 "$ART/local"
python3 /tmp/agami-core-src/plugins/agami/samples/store/build_sample.py --out "$ART/local/samples/store.db"

# 3. Add the sample's credentials section (only once) and lock the file down.
grep -q '^\[agami-example\]' "$ART/local/credentials" 2>/dev/null ||
  printf '\n[agami-example]\ntype = sqlite\npath = %s\n' "$ART/local/samples/store.db" >> "$ART/local/credentials"
chmod 600 "$ART/local/credentials"

# 4. Copy in the ready-made model, then give it an id and a version stamp.
mkdir -p "$ART/agami-example"
cp -R /tmp/agami-core-src/plugins/agami/samples/store/model/. "$ART/agami-example/"
uvx --from "agami-core[model]" python -m semantic_model.cli ensure-org-id "$ART/agami-example"
uvx --from "agami-core[model]" python -m semantic_model.cli snapshot "$ART/agami-example"
uvx --from "agami-core[model]" python -m semantic_model.cli validate "$ART/agami-example"
```

The last command ends with `0 error(s), 0 warning(s)` when the model is ready. Use the `sqlite`
extra and `AGAMI_PROFILE=agami-example`, as in the configs above. If `python3` isn't on `PATH`, run
the `build_sample.py` line with `uvx python` in place of `python3`. On Windows, run the same steps
in PowerShell with Windows paths, and skip both `chmod` commands. The block is safe to run again.

### 4b. The user's own database

First add a section to `<artifacts_dir>/local/credentials` and run `chmod 600` on the file. Use
placeholders like these, and have the user fill in the real values themselves. Never ask them to
paste a password into the chat. A read-only database user is all the server needs.

```ini
[sales]
type     = postgres
host     = your-cluster.example.com
port     = 5432
database = SALES_DATA
user     = readonly_user
password = your-password
```

```ini
[warehouse]
type      = snowflake
account   = your-account
user      = you@example.com
password  = your-password
warehouse = your-warehouse
database  = SALES_DATA
role      = your-read-only-role
```

```ini
[local]
type = sqlite
path = /absolute/path/to/your.db
```

The required fields for each `type`:

| `type` | Required fields | Optional |
|---|---|---|
| `postgres`, `redshift`, `mysql` | `host`, `port`, `database`, `user`, `password` | `schema`; `sslmode` (Postgres, Redshift) |
| `snowflake` | `account`, `user`, and `password` or `authenticator` | `warehouse`, `database`, `schema`, `role` |
| `bigquery` | `project` | `service_account_path` (a JSON key; else Application Default Credentials), `dataset`, `location` |
| `sqlserver` | `host`, `user`, `password` | `port` (1433), `database` |
| `oracle` | `user`, `password`, and `dsn` or `host` + `service_name` | `port` (1521) |
| `databricks` | `host`, `http_path`, `token` | `catalog` |
| `trino` | `host`, `user` | `port` (8080), `catalog`, `schema`, `password` |
| `sqlite`, `duckdb` | `path` (absolute) | |

Every field and edge case: [docs/credentials.md](docs/credentials.md) and
[plugins/agami/shared/credentials-format.md](plugins/agami/shared/credentials-format.md).

Then build the semantic model. There are two ways:

- **Recommended: the agami plugin in Claude Code.** Run `/agami-connect`. It introspects the
  database, adds descriptions and metrics, and asks the user to sign off the definitions. See the
  [README](README.md#install). The MCP server then serves that model.
- **Structural model only, from the command line.** This reads the schema, keys, and joins, with
  no descriptions or signed-off metrics:

  ```bash
  uvx --from "agami-core[model,postgres]" python -m semantic_model.cli introspect --profile sales --db-type postgres --artifacts "$ART"
  ```

  Set `ART` to the artifacts folder first, the same way step 4a does. Use the same driver extra as
  the server. `--db-type` takes one of `postgres`, `mysql`, `snowflake`, `bigquery`, `redshift`,
  `sqlite`, `sqlserver`, `databricks`, `trino`, `oracle`, `duckdb`, `supabase`. On a large schema, add `--tables schema.table …` to limit what it reads.

## 5. First-run check

From the MCP client, call the tools in this order:

1. `list_datasources` with `{}`. Expect the profile with `"model_present": true`. For the sample:
   `"datasource": "agami-example"`, `"database_type": "sqlite"`, `"table_count": 11`.
2. `get_datasource_schema` with `{"datasource": "agami-example", "mode": "summary"}`. Expect the
   subject areas, tables, and a `metric_index`. A call that names tables, such as
   `{"datasource": "agami-example", "dataset_names": ["orders"]}`, returns their columns and a
   `model_version`.
3. `execute_sql` with
   `{"datasource": "agami-example", "sql": "SELECT COUNT(o.id) AS order_count FROM orders o"}`.
   Expect `"status": "ok"` and one row, `4000`, plus a `receipt`.

For the user's own database, use their profile name and a table from step 2's response.

`execute_sql` only runs statements that use tables and columns the model declares. A
`"status": "refused"` with rule `column_scope` means a column name isn't in the model; its
`remediation` lists the declared ones. That refusal shows the server is working.

## 6. Troubleshooting

| Symptom | Fix |
|---|---|
| `execute_sql` fails with `"kind": "driver_missing"` | The server was started without the extra for that database. The message names the fix, for example: add `--with duckdb`, or launch with `--with "agami-core[model,duckdb]"`. Put the right extra in the `args` from step 3 and restart the server. |
| `get_datasource_schema` returns `driver_missing` naming "semantic model deps", or `execute_sql` is refused with rule `model_unavailable` | The `model` extra is missing from `--with`. Use `agami-core[model,<extra>]` and restart the server. The `pip install` the message suggests doesn't apply under uvx, which rebuilds its environment on each launch. |
| `uvx: command not found`, or the client says it can't start `uvx` | Install uv (step 1). GUI apps often start servers with a short `PATH`, so set `"command"` to the absolute path that `which uvx` (macOS, Linux) or `where uvx` (Windows) prints. |
| `list_datasources` returns `"datasources": []` or "No profiles found" | The server read no profiles. Either it's reading a different artifacts folder (check `AGAMI_ARTIFACTS_DIR`, then `~/.config/agami/path`; the folder is the one that holds `local/`, not `local/` itself), or `<artifacts_dir>/local/credentials` is missing or can't be parsed (for example, the same `[section]` header twice, or a line that isn't `key = value`). Fix the file so each profile has one section. |
| A datasource shows `"model_present": false` | There's no model folder for that profile. Do step 4a or 4b. |
| `credentials must be chmod 600` | Run `chmod 600 <artifacts_dir>/local/credentials`. Windows skips this check. |
| An `auth`, `dsn`, or `network` failure | Check the fields in the user's credentials section, that the database is reachable from this machine (VPN, firewall), and that the user can sign in with the same values outside agami. |
| A `keyring:` password doesn't resolve (macOS and Windows only) | Add the `keyring` extra to the `--with` spec. |
| `stale_model` refusal | The model changed after the schema was read. Call `get_datasource_schema` again and use its new `model_version`. |
| The model fails `validate` | Run `uvx --from "agami-core[model]" python -m semantic_model.cli validate <artifacts_dir>/<profile>` and fix the line it names. |

More: [docs/mcp-server.md](docs/mcp-server.md), [docs/troubleshooting.md](docs/troubleshooting.md),
and [SECURITY.md](SECURITY.md) for exactly what the read-only check refuses. To report a problem,
open an issue at https://github.com/AgamiAI/agami-core/issues.
