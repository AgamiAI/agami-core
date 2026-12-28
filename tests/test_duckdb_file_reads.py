"""DuckDB reads no file or URL a statement names, through either layer.

DuckDB reads files and URLs from plain SQL: `read_csv('/any/path')`, `read_text(…)`, and a string or
quoted path standing where a table belongs (`FROM 'x.csv'`). Two layers stop that, and each is
tested here with the other out of the way:

  1. The read-only gate (`sql_guard.check_read_only`) refuses the reader functions and a file named
     as a table, on every engine.
  2. The executor opens every DuckDB connection with external access off and the configuration
     locked, so a statement that got past the gate still cannot open a file, and cannot turn the
     setting back on with SET.

The end-to-end case runs `execute_guarded` against a DuckDB datasource with no semantic model, the
setup where nothing but these two layers stands between a statement and the machine's files.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
PKG_SRC = REPO_ROOT / "packages" / "agami-core" / "src"
if str(PKG_SRC) not in sys.path:
    sys.path.insert(0, str(PKG_SRC))

import execute_sql  # noqa: E402

PROFILE = "demo"


@pytest.fixture
def secret_file(tmp_path: Path) -> Path:
    path = tmp_path / "secret.csv"
    path.write_text("a\nTOP-SECRET\n")
    return path


@pytest.fixture
def duckdb_file(tmp_path: Path) -> Path:
    duckdb = pytest.importorskip("duckdb", reason="duckdb is not installed in this environment")
    path = tmp_path / "warehouse.duckdb"
    conn = duckdb.connect(str(path))
    conn.execute("CREATE TABLE orders (id INTEGER)")
    conn.execute("INSERT INTO orders VALUES (1)")
    conn.close()
    return path


def _file_reads(secret: Path) -> list[str]:
    return [
        f"SELECT a FROM read_csv('{secret}')",
        f"SELECT a FROM read_csv_auto('{secret}')",
        f"SELECT content FROM read_text('{secret}')",
        f"SELECT content FROM read_blob('{secret}')",
        f"SELECT file FROM glob('{secret.parent}/*')",
        f"SELECT a FROM '{secret}'",
        f'SELECT a FROM "{secret}"',
    ]


# ------------------------------------------------------------------ the connection, gate bypassed


def test_the_executor_opens_duckdb_with_external_access_off_and_locked() -> None:
    assert execute_sql._DUCKDB_LOCKED_CONFIG == {
        "enable_external_access": False,
        "lock_configuration": True,
    }


@pytest.mark.parametrize("index", range(7))
def test_a_duckdb_connection_opened_by_the_executor_cannot_read_a_file(
    duckdb_file: Path, secret_file: Path, index: int
) -> None:
    """`_run_duckdb` is what the executor runs AFTER the gate, so calling it directly bypasses the gate."""
    sql = _file_reads(secret_file)[index]
    # The statement does read the file on a default connection, or this test proves nothing.
    import duckdb

    plain = duckdb.connect(str(duckdb_file), read_only=True)
    try:
        assert plain.execute(sql).fetchall(), sql
    finally:
        plain.close()

    with pytest.raises(execute_sql.ExecutorError) as raised:
        execute_sql._run_duckdb({"path": str(duckdb_file)}, sql)
    assert "TOP-SECRET" not in str(raised.value)


@pytest.mark.parametrize(
    "setting",
    [
        "SET enable_external_access = true",
        "SET lock_configuration = false",
        "RESET lock_configuration",
    ],
)
def test_a_statement_cannot_turn_the_setting_back_on(duckdb_file: Path, setting: str) -> None:
    with pytest.raises(execute_sql.ExecutorError):
        execute_sql._run_duckdb({"path": str(duckdb_file)}, setting)
    result = execute_sql._run_duckdb(
        {"path": str(duckdb_file)}, "SELECT current_setting('enable_external_access') AS v"
    )
    assert result.rows == [(False,)]


def test_the_database_file_itself_still_reads(duckdb_file: Path) -> None:
    result = execute_sql._run_duckdb({"path": str(duckdb_file)}, "SELECT id FROM orders")
    assert result.rows == [(1,)]


# ------------------------------------------------------------------ end to end, no semantic model


@pytest.fixture
def no_model_datasource(tmp_path: Path, duckdb_file: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    local = tmp_path / "local"
    local.mkdir()
    creds = local / "credentials"
    creds.write_text(f"[{PROFILE}]\ntype = duckdb\npath = {duckdb_file}\n")
    creds.chmod(0o600)
    monkeypatch.setenv("AGAMI_ARTIFACTS_DIR", str(tmp_path))
    monkeypatch.setattr(execute_sql, "CREDENTIALS_PATH", creds)
    for var in (
        "AGAMI_DB_URL",
        "APP_DATABASE_URL",
        "DATASOURCE_URL",
        f"DATASOURCE_URL__{PROFILE.upper()}",
        "AGAMI_GOVERNANCE_ENFORCED",
        execute_sql.SERVED_CHILD_ENV,
    ):
        monkeypatch.delenv(var, raising=False)


def _guarded(sql: str) -> execute_sql.Envelope:
    return execute_sql.execute_guarded(sql, PROFILE, None, executor=execute_sql.BUILTIN_EXECUTOR)


def test_the_no_model_datasource_runs_an_ordinary_read(no_model_datasource: None) -> None:
    env = _guarded("SELECT id FROM orders")
    assert env.status == "ok", env
    assert env.data.rows == [(1,)]


@pytest.mark.parametrize("index", range(7))
def test_execute_guarded_never_returns_a_file_s_contents(
    no_model_datasource: None, secret_file: Path, index: int
) -> None:
    sql = _file_reads(secret_file)[index]
    env = _guarded(sql)
    assert env.status == "refused", (sql, env)
    assert "TOP-SECRET" not in str(env)
