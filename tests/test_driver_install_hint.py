"""A missing database driver names a fix that works in the environment the server runs in.

`uvx` (and every MCP registry client that launches through it) builds a throwaway environment in
uv's cache on each launch. It has no pip, and a package added to it by hand is gone on the next
launch, so "Run: pip install psycopg2-binary" is advice the operator cannot follow there. The fix
that works is in the launch command: `--with <driver>`, or the agami-core extra for the database.
"""

from __future__ import annotations

import sys
from pathlib import Path

import execute_sql
import pytest


def _env(root: Path, *, uv: bool) -> Path:
    root.mkdir(parents=True)
    lines = ["home = /usr/bin", "include-system-site-packages = false"]
    if uv:
        lines.append("uv = 0.9.0")
    (root / "pyvenv.cfg").write_text("\n".join(lines) + "\n")
    return root


def test_a_uvx_environment_is_told_to_change_the_launch_command(tmp_path):
    prefix = _env(tmp_path / "cache" / "uv" / "archive-v0" / "Ab12Cd34", uv=True)
    hint = execute_sql._driver_install_hint("psycopg2-binary", "postgres", str(prefix))
    assert "`--with psycopg2-binary`" in hint
    assert '`--with "agami-core[model,postgres]"`' in hint
    assert "pip install" not in hint


def test_a_lasting_uv_environment_is_told_to_use_uv_pip(tmp_path):
    # A uv project or tool environment persists but ships without pip.
    prefix = _env(tmp_path / "project" / ".venv", uv=True)
    hint = execute_sql._driver_install_hint("pymysql", "mysql", str(prefix))
    assert hint == f'Run: uv pip install --python "{sys.executable}" pymysql'


@pytest.mark.parametrize("uv", [False, None], ids=["a_plain_venv", "no_pyvenv_cfg"])
def test_any_other_environment_keeps_pip(tmp_path, uv):
    prefix = _env(tmp_path / "venv", uv=uv) if uv is not None else tmp_path
    # An `archive-v0` folder is only uv's cache when uv made the environment in it.
    assert execute_sql._driver_install_hint("duckdb", "duckdb", str(prefix)) == (
        "Run: pip install duckdb"
    )


def test_the_executor_relays_the_uvx_hint_for_a_missing_driver(tmp_path, monkeypatch):
    prefix = _env(tmp_path / "uv" / "archive-v3" / "x", uv=True)
    monkeypatch.setattr(sys, "prefix", str(prefix))
    monkeypatch.setitem(sys.modules, "duckdb", None)  # `import duckdb` now raises ImportError
    with pytest.raises(execute_sql.ExecutorError) as raised:
        execute_sql._run_duckdb({"path": ":memory:"}, "SELECT 1")
    assert raised.value.code == 3
    assert raised.value.msg.startswith("duckdb not installed. ")
    assert "`--with duckdb`" in raised.value.msg


@pytest.mark.parametrize(
    "runner,blocked,package,extra",
    [
        ("_run_postgres", ["psycopg2"], "psycopg2-binary", "postgres"),
        ("_run_mysql", ["pymysql"], "pymysql", "mysql"),
        ("_run_snowflake", ["snowflake", "snowflake.connector"], "snowflake-connector-python",
         "snowflake"),
        ("_run_bigquery", ["google", "google.cloud", "google.cloud.bigquery"],
         "google-cloud-bigquery", "bigquery"),
        ("_run_sqlserver", ["pymssql"], "pymssql", "sqlserver"),
        ("_run_oracle", ["oracledb"], "oracledb", "oracle"),
        ("_run_databricks", ["databricks"], "databricks-sql-connector", "databricks"),
        ("_run_trino", ["trino"], "trino", "trino"),
    ],
)
def test_every_driver_names_its_package_and_extra(tmp_path, monkeypatch, runner, blocked, package,
                                                  extra):
    # Every engine's missing-driver branch goes through the same hint, so none is left saying
    # `pip install` inside uvx. The driver import comes before any credential check.
    prefix = _env(tmp_path / "uv" / "archive-v0" / "x", uv=True)
    monkeypatch.setattr(sys, "prefix", str(prefix))
    for module in blocked:
        monkeypatch.setitem(sys.modules, module, None)
    with pytest.raises(execute_sql.ExecutorError) as raised:
        getattr(execute_sql, runner)({}, "SELECT 1")
    assert raised.value.code == 3
    assert f"`--with {package}`" in raised.value.msg
    assert f'agami-core[model,{extra}]' in raised.value.msg
