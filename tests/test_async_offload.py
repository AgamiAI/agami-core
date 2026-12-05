"""ACE-048: run_blocking offloads a sync callable (with args AND kwargs) to a worker thread, and the
uvicorn factory import string resolves so `WORKERS=N` can fork worker processes."""

from __future__ import annotations

import sys
import threading
from pathlib import Path

import pytest

pytest.importorskip("anyio")

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "plugins" / "agami" / "scripts"))
# async_offload + mcp_http live in the packaged src tree, not the plugin scripts dir — add it so
# this test imports them when run in isolation (matches the other server tests, e.g. test_admin).
PKG_SRC = REPO_ROOT / "packages" / "agami-core" / "src"
if str(PKG_SRC) not in sys.path:
    sys.path.insert(0, str(PKG_SRC))

import anyio  # noqa: E402
from async_offload import run_blocking  # noqa: E402


def test_run_blocking_offloads_to_a_worker_thread_with_args_and_kwargs():
    main_thread = threading.get_ident()
    seen: dict[str, int] = {}

    def work(a, b, *, c):
        seen["thread"] = threading.get_ident()
        return (a, b, c)

    async def _call():
        # positional AND keyword args must both reach the callable (to_thread is positional-only, hence
        # the functools.partial inside run_blocking).
        return await run_blocking(work, 1, 2, c=3)

    result = anyio.run(_call)
    assert result == (1, 2, 3)
    assert seen["thread"] != main_thread  # actually ran off the event-loop thread


def test_run_blocking_propagates_the_callables_exception():
    async def _call():
        return await run_blocking(lambda: 1 // 0)

    with pytest.raises(ZeroDivisionError):
        anyio.run(_call)


def test_offloaded_handler_keeps_org_context_in_the_worker_thread():
    """The tool handler is now run via `run_blocking` (mcp_http `_call_tool`). That must preserve the
    per-request org context so the org-scoped model cache (ACE-045) stays tenant-correct off-loop —
    otherwise an offloaded handler would read the DEFAULT org and could serve one tenant another's
    cached model. Proves run_blocking copies `_current_org_ctx` into the worker thread."""
    import tools

    main_thread = threading.get_ident()
    seen: dict[str, object] = {}

    def fake_handler(_args):
        seen["thread"] = threading.get_ident()
        seen["org"] = tools._current_org_id()  # reads _current_org_ctx
        return "ok"

    async def _call():
        tools._current_org_ctx.set("tenant-A")
        return await run_blocking(fake_handler, {})

    try:
        result = anyio.run(_call)
    finally:
        tools._current_org_ctx.set(None)

    assert result == "ok"
    assert seen["thread"] != main_thread  # ran off the event-loop thread
    assert seen["org"] == "tenant-A"  # request org context propagated → tenant-correct cache


def test_uvicorn_factory_import_string_resolves(monkeypatch):
    """`main()` binds uvicorn to the import string 'mcp_http:build_app' with factory=True — the callable
    must resolve and produce a Starlette app so multi-worker forking works."""
    pytest.importorskip("starlette")
    pytest.importorskip("mcp")
    monkeypatch.setenv("PUBLIC_BASE_URL", "https://agami.example.test")

    import importlib

    from starlette.applications import Starlette

    module_name, _, attr = "mcp_http:build_app".partition(":")
    factory = getattr(importlib.import_module(module_name), attr)
    assert callable(factory)
    assert isinstance(factory(), Starlette)


def test_refresh_checks_and_sign_in_checks_do_not_share_threads():
    """A slow identity provider answering refresh checks must not hold the threads every /mcp request
    validates its token on, nor the other way round: each runs with the other's pool fully held."""
    import async_offload

    def held(limiter):
        holders = [object() for _ in range(int(limiter.total_tokens))]
        for holder in holders:
            limiter.acquire_on_behalf_of_nowait(holder)
        return holders

    async def run_with(busy, run):
        limiter = busy()
        holders = held(limiter)
        try:
            with anyio.fail_after(5):
                return await run(lambda: "ran")
        finally:
            for holder in holders:
                limiter.release_on_behalf_of(holder)

    async def both():
        refresh = await run_with(async_offload._sign_in_threads, async_offload.run_refresh_check)
        sign_in = await run_with(
            async_offload._refresh_check_threads, async_offload.run_sign_in_check
        )
        return refresh, sign_in

    assert anyio.run(both) == ("ran", "ran")
