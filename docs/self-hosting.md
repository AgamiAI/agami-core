# Self-hosting: manual install & configuration reference

> 🧪 **Early access (in testing).** The self-hosted team server is usable today but newer than the local
> single-player path — see the [early-access note in deploy/README.md](../deploy/README.md) and please
> send feedback via a [GitHub issue](https://github.com/AgamiAI/agami-core/issues).

> **Deploying agami? Start with [deploy/README.md](../deploy/README.md).** The `/agami-deploy` skill
> writes a ready-to-run Docker bundle there (docker-compose + Caddy auto-TLS + a filled `.env`) from the
> published image `ghcr.io/agamiai/agami-core` — no clone, no build. **This page is the reference** for
> the pieces that bundle sets for you: the manual (non-Docker) `pip install` path, and the full list of
> environment variables — handy for a serverless platform or a hand-rolled setup.

agami's **HTTP MCP server** lets a team point their Claude at one shared, governed model. It's
**cloud-neutral** — a VM + Postgres, or a stateless platform (Cloud Run / Container Apps) + managed
Postgres. No GCP service is required to boot: no Cloud SQL connector, no Secret Manager, no Cloud
Logging (a regression test enforces this).

## Install

The server lives in the published `agami-core` package's `[server]` extra:

```bash
pip install "agami-core[server]"
```

## Run

Both steps read `AGAMI_DB_URL` (the store) — set it in the environment or inline as shown:

```bash
export AGAMI_DB_URL=postgresql://user:pass@host:5432/agami

# 1. migrate the store + load the model into Postgres (idempotent, fail-closed)
python -m model_deploy

# 2. serve (also re-migrates + seeds the admin on startup; both idempotent)
PUBLIC_BASE_URL=https://your-host python -m mcp_http
```

All serving state lives in Postgres — a fresh instance with only `AGAMI_DB_URL` serves identically,
so the server survives restarts and stateless platforms. The serving path is **LLM-free and
zero-egress by default**: the client is the brain, `execute_sql` runs SQL against your own database,
and the other tools just read the model. Nothing leaves your environment.

## Configuration (environment variables)

| Variable | Required | Purpose |
|----------|----------|---------|
| `AGAMI_DB_URL` | yes (server) | The **store** (agami's own metadata DB — the server migrates + writes it on boot): `postgresql://…` in prod, `sqlite://…` for a small/local run. `APP_DATABASE_URL` is accepted as an alias for the cloud-platform convention (`AGAMI_DB_URL` wins if both are set). Unset ⇒ the local file path. This is **not** your datasource — keep its user **read-write**. |
| `DATASOURCE_URL` | to query (or file creds) | The **datasource** agami runs generated SQL against, as a DSN. The env-DSN channel accepts the `postgres` / `postgresql`, `redshift`, `mysql` / `mariadb`, `snowflake`, `bigquery` / `bq`, and `sqlite` schemes; engines without a DSN scheme (SQL Server, Oracle, Databricks, Trino, DuckDB) connect via the file `credentials` channel instead. Whichever channel you use, it **must point at a read-only (SELECT-only) role** — that role is the primary, non-bypassable safety boundary; see [read-only grants](../plugins/agami/shared/readonly-grants.md) for the per-engine recipe and the app-role vs operator-role split. A **different** database from the store above; never point it at owner/admin creds. Several datasources ⇒ one `DATASOURCE_URL__<TOKEN>` per datasource (token = the datasource id upper-cased, non-alphanumerics → `_`). |
| `PUBLIC_BASE_URL` | yes (server) | Backs OAuth/MCP discovery + the `WWW-Authenticate` resource URL. Set it explicitly — it can't be auto-detected behind a proxy/LB; the server fails fast at startup if it's missing. |
| `AGAMI_OAUTH_REDIRECT_URIS` | no | Extra places a connecting app may receive its sign-in code, beyond the built-in list (Claude's and ChatGPT's connector callbacks, any URI on `PUBLIC_BASE_URL`'s origin, and `http://127.0.0.1`/`[::1]`/`localhost` on any port for desktop clients). Comma- or space-separated; each entry is an **exact URI** (`myapp://oauth/callback`) or an **https origin** (`https://tools.example.com`, which admits any path there). No wildcards — an entry with `*` is ignored, and so is one that does not parse as a URI (the server logs a warning that does not quote it). Registration refuses any other redirect URI, and a client registered earlier with one stops working. |
| `AGAMI_ORG_ID` | no | The single configured org id (default `local`). The server is single-tenant by default. |
| `AGAMI_SIGNING_SECRET` | yes (auth) | ≥32-byte secret the server signs its session JWTs with — this is what turns on **real per-user login** (admin password + per-user `/mcp` OAuth). **Required for any internet-facing deploy;** the `/agami-deploy` bundle generates and persists it for you. Unset ⇒ a local bearer-presence default only (single-user, not per-user). |
| `AGAMI_SEARCH_INDEXING` | no (**default off**) | Whether search engines and AI crawlers may index this server. **Off** (unset, or any value not in `1`/`true`/`yes`/`on`): every response carries `X-Robots-Tag: noindex, nofollow, noarchive, nosnippet, noimageindex`, and `/robots.txt` disallows every path. **On**: the header is dropped, and `/robots.txt` lets crawlers in everywhere except `/mcp`, `/oauth/` and `/admin`. Either way it is a request to well-behaved crawlers, not access control: authentication is unchanged. Read when the server starts. |
| `AGAMI_GOVERNANCE_ENFORCED` | no (**default off**) | Whether the **semantic-model pass** runs on this server. **On** (`1`/`true`/`yes`/`on`), a query may only name tables and columns your model declares, `SELECT *` is refused, and a model whose declared engine disagrees with its credentials is refused rather than guessed at. **Off** (unset, or any value not in that list), none of that runs: a query may read anything the connecting role is granted, including columns you left out of the model, and may enumerate your schema through catalog relations such as `information_schema.tables`. Every answer and every audit row still states that the checks did not run, so nothing silently claims otherwise. **Unaffected either way:** the read-only guard, the dangerous-function guard, the statement timeout and the row cap, and your database role, which stays the primary boundary. It ships off so a server can be brought up before the model-aware checks have been validated against your data; turn it on once they have. Read per request, so flipping it takes effect on the next query with no redeploy. |

So on a real deploy (signing secret set — the bundle does this for you), admins sign in to `/admin` with a
**username and password**, and each team member authenticates individually to `/mcp`.

### Optional: single sign-on (Google / Microsoft)

Instead of a password, the admin can sign in with **one** Google or Microsoft account. Set
`AGAMI_ADMIN_PROVIDER=google` (or `microsoft`) and that provider's OIDC client — for Google,
`AGAMI_OIDC_GOOGLE_CLIENT_ID` + `AGAMI_OIDC_GOOGLE_CLIENT_SECRET`; for Microsoft,
`AGAMI_OIDC_MICROSOFT_CLIENT_ID` + `AGAMI_OIDC_MICROSOFT_CLIENT_SECRET` plus `AGAMI_OIDC_MICROSOFT_TENANT`
pinned to a single tenant id. It's off unless configured, and this basic
single-provider login is **free**. Per-org (multi-tenant) SSO, SAML, and SCIM are hosted **Enterprise SSO**
— see [what's free vs hosted](open-vs-hosted.md).

**Personal Microsoft accounts.** For a server that anyone may sign in to, such as a public demo, set
`AGAMI_OIDC_MICROSOFT_TENANT=consumers` instead of a tenant id. Only personal Microsoft accounts
(`outlook.com`, `hotmail.com`, `live.com`, and addresses people signed up with at Microsoft) can then
sign in, and their address is treated as proven; Microsoft turns work and school accounts away. The
app registration must allow personal Microsoft accounts. A company server should keep its tenant id.

**Any Microsoft account.** `AGAMI_OIDC_MICROSOFT_TENANT=common` admits personal accounts and work or
school accounts from any organization. Any organization's administrator can put any address on an
account, so a work account is admitted only when Microsoft says its address's domain is verified by
that organization. Set the app registration to accept accounts in any organizational directory and
personal Microsoft accounts. Then request the optional ID-token claims `email` and `xms_edov` (Token
configuration → Add optional claim, or `optionalClaims.idToken` in the manifest). Without `xms_edov`,
every work account is refused, and the server logs `work account's email domain is not verified`.
Microsoft also recommends turning on `removeUnverifiedEmailClaim` on the application.

**Named organizations only.** To admit only some organizations, add
`AGAMI_OIDC_MICROSOFT_ALLOWED_TENANTS` with their tenant ids, comma-separated, and `consumers` if
personal accounts should also be admitted. It applies only with `common`. The list only narrows who
may sign in: a listed organization's work accounts still need `xms_edov`. Otherwise one listed
organization's administrator could put another's addresses on an account. An entry that is not a
tenant id hides the Microsoft button and logs a warning. To trust one organization's directory
without `xms_edov`, pin its tenant id instead.

`organizations` is refused; use `common`. The admin can't sign in with Microsoft on `consumers` or
`common`, so keep `AGAMI_ADMIN_PASSWORD` set or use Google for the admin; with neither, no admin login
works. Microsoft sign-in always shows Microsoft's account picker, so a person signed in to several
accounts chooses which one to use.

> **Serverless note:** on a managed-container platform (Cloud Run, ECS/Fargate, Container Apps) the server
> runs under a cloud identity — scope it to a dedicated least-privilege one, not the platform default. See
> [Runtime identity on serverless platforms](../deploy/README.md#runtime-identity-on-serverless-platforms).

The serving path is **LLM-free and zero-egress by default**: the client is the brain, `execute_sql` runs SQL
against your own database, and nothing leaves your environment. (The one exception is single sign-on, if you
turn it on — the server calls Google/Microsoft to verify a login.)
