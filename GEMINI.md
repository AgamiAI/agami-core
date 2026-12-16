# Agami in Gemini CLI

The `agami` MCP server serves the user's governed semantic model and runs read-only SQL on their
own machine. Its server instructions describe how to answer a question; follow them.

- **This extension serves a model; it does not build one.** When `list_datasources` returns no
  datasources, tell the user to build a model with the agami plugin's `/agami-connect`, or to try
  the bundled sample with `/agami-connect sample`. The README at
  https://github.com/AgamiAI/agami-core covers both.
- **A "not installed" error from `execute_sql` means the database type setting is wrong.** The
  server only has the driver the setting names (Postgres when it is empty; SQLite needs none). Tell
  the user to run `gemini extensions config agami-core AGAMI_DATABASE`, enter their database type
  (postgres, redshift, mysql, snowflake, bigquery, duckdb, sqlserver, oracle, databricks, trino or
  sqlite), and restart Gemini CLI. Don't suggest `pip install`: the server's environment is
  rebuilt on each launch.
- **To serve another model,** set `AGAMI_PROFILE` the same way.
