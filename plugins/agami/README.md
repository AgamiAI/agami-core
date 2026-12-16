# Agami

The governance layer between AI and your database. Agami builds a semantic model of your database
with AI agents, has your team approve it, and then answers questions from it. Every join is derived
from a foreign key or approved by a person, every metric is signed off, and every answer comes with
a receipt: the SQL that ran, the tables and joins it used, and the model version it was read from.

It works with Postgres, MySQL, Snowflake, BigQuery, Redshift, SQL Server, Oracle, Databricks, Trino,
DuckDB and SQLite. A built-in sample database lets you try it with no database and no credentials.

## What's in the plugin

| Skill | What it does |
|---|---|
| `/agami-connect` | Connects a database (or the sample) and builds the semantic model from its live schema |
| `/agami-query` | Answers a question in plain language, with a receipt |
| `/agami-model` | Shows what needs sign-off, and lets you approve metrics and joins or hide tables and columns |
| `/agami-save-correction` | Saves a corrected answer so later questions learn from it |
| `/agami-save-golden` | Saves questions with known answers, one at a time or from a CSV or spreadsheet |
| `/agami-eval` | Re-asks every saved question and scores the answers against the known ones |
| `/agami-reconcile` | Checks numbers from an existing dashboard against Agami's answers |
| `/agami-serve` | Optional: registers the local MCP server with Claude Desktop |
| `/agami-deploy` | Optional, early access: prepares a self-hosted server for a team |

The skills run Python scripts that ship in this plugin, through your assistant's shell tool. They
need Python 3.10 or later on your machine.

## Install

**Claude Code (CLI)**

```
/plugin marketplace add AgamiAI/agami-core
/plugin install agami-core@agami
```

**Claude Code in VS Code or Cursor:** type `/plugin` to open **Manage Plugins**, add the
marketplace `AgamiAI/agami-core`, then install `agami-core` from the **Plugins** tab.

Claude Code is the host the skills are written and tested for. The skills need Python and a
connection to your database on the machine they run on.

Then run `/agami-connect sample` and ask "who are the top 5 customers by total spend?"

Step-by-step guides for each host are in
[docs/install](https://github.com/AgamiAI/agami-core/tree/main/docs/install).

## What it runs and what it reaches

- **Your database.** Queries run on your machine against the database you connect, with the
  credentials you put in a local file. With the Python driver, a statement that reads a table or
  column outside the semantic model is refused before it runs. With a database's own command-line
  tool (such as `psql`), the same check reports what it finds but doesn't refuse or change the
  statement.
- **No telemetry.** agami-core makes no network calls of its own. It sends nothing to Agami.
- **Python packages.** A skill asks before it first installs the `agami-core` Python package and
  its dependencies from PyPI (or from this GitHub repository if PyPI doesn't have that version), and
  before it installs your database's Python driver. After a plugin update, the skills reinstall the
  matching `agami-core` version without asking again.
- **Local pages.** Review dashboards, charts and reports are HTML files on your machine that open in
  your browser. The page that asks for a database password listens on `127.0.0.1` only.
- **A permission hook.** In hosts that load hooks, a hook approves a short list of Agami's own
  read-only commands and its own scratch files without a prompt. It approves nothing else.
- **The `claude` CLI, for evals and reconciles.** `/agami-eval` and `/agami-reconcile` start the
  `claude` CLI you already have installed, once per question. By default it gets no tools. When
  `/agami-reconcile` runs with `--via mcp`, it gets Agami's four MCP tools instead, including
  `execute_sql` against your database, and runs without asking for permission. It never gets tools
  to read or change your files.
- **A self-hosted server, if you ask for one.** `/agami-deploy` writes a Docker Compose bundle that
  pulls the `ghcr.io/agamiai/agami-core` image, and runs `docker compose up` when Docker is
  available on your machine.

Your AI assistant sends its model provider what it needs to write the SQL: your question, the part
of the semantic model it works from, the SQL, and the rows it shows you. The
[privacy page](https://github.com/AgamiAI/agami-core/blob/main/docs/privacy.md) covers exactly what
goes where.

## License and support

agami-core is source-available under the
[Agami Functional Use License](https://github.com/AgamiAI/agami-core/blob/main/LICENSE). Report a
problem or ask a question in
[GitHub issues](https://github.com/AgamiAI/agami-core/issues). Security reports follow
[SECURITY.md](https://github.com/AgamiAI/agami-core/blob/main/SECURITY.md).
