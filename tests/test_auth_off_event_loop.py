"""Token checks run off the event loop, so a provider that blocks cannot stall the server.

`AuthProvider.validate_token` may block (a provider that looks a hashed token up in a database on
every call). The server runs on one event loop, so a blocking call made on it would hold up every
other request until it returned. These tests drive the real ASGI app with a provider that sleeps, and
check that other requests still finish and that the provider ran on a worker thread.
`OrgResolver.resolve_org` stays on the loop, because a resolver may own a connection only its
opening thread can use.

Needs the [server] extra; skipped cleanly without it.
"""

from __future__ import annotations

import sqlite3
import threading
import time
from dataclasses import replace

import pytest

pytest.importorskip("mcp")
pytest.importorskip("starlette")
httpx = pytest.importorskip("httpx")

import anyio  # noqa: E402
import mcp_http  # noqa: E402
from anyio import to_thread  # noqa: E402
from ports import Org  # noqa: E402

BASE = "https://demo.example.com"
SLOW_SECONDS = 0.5


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    monkeypatch.setenv("PUBLIC_BASE_URL", BASE)
    monkeypatch.delenv("AGAMI_SIGNING_SECRET", raising=False)


class _Principal:
    def __init__(self, subject: str) -> None:
        self.subject = subject
        self.session_id = None


class _SlowAuth:
    """Sleeps on the token "slow" the way a database lookup would wait; answers any other at once.
    Records the thread each call ran on."""

    def __init__(self) -> None:
        self.threads: list[int] = []

    def validate_token(self, token: str):
        self.threads.append(threading.get_ident())
        if token == "slow":
            time.sleep(SLOW_SECONDS)
        return _Principal(token) if token else None


class _RecordingResolver:
    def __init__(self) -> None:
        self.threads: list[int] = []

    def resolve_org(self, ctx=None) -> Org:
        self.threads.append(threading.get_ident())
        return Org(id="acme")


def _app(auth, resolver=None):
    adapters = replace(mcp_http.default_adapters(), auth_provider=auth)
    if resolver is not None:
        adapters = replace(adapters, org_resolver=resolver)
    return mcp_http.create_app(adapters=adapters)


async def _timed_get(client, path: str, token: str | None, done: dict, key: str, t0: float) -> None:
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    r = await client.get(path, headers=headers)
    done[key] = (time.perf_counter() - t0, r.status_code)


def _race(app, fast_path: str, fast_token: str | None) -> dict:
    """Start a request whose sign-in check sleeps, then a fast one; return when each finished."""
    done: dict = {}

    async def _main():
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url=BASE) as client:
            t0 = time.perf_counter()
            async with anyio.create_task_group() as tg:
                # An authenticated path with no route: it passes the auth middleware and then 404s,
                # so the race exercises the sign-in check and nothing else.
                tg.start_soon(_timed_get, client, "/authed-nowhere", "slow", done, "slow", t0)
                await anyio.sleep(0.05)  # let the slow request reach its check first
                tg.start_soon(_timed_get, client, fast_path, fast_token, done, "fast", t0)

    anyio.run(_main)
    return done


def test_a_slow_token_check_does_not_hold_up_a_public_route():
    done = _race(_app(_SlowAuth()), "/.well-known/oauth-protected-resource", None)
    assert done["slow"][0] >= SLOW_SECONDS
    assert done["fast"][1] == 200
    # Generous margin: the fast request needs only to finish well inside the slow one's wait.
    assert done["fast"][0] < done["slow"][0] - 0.2, done


def test_a_slow_token_check_does_not_hold_up_another_authenticated_request():
    done = _race(_app(_SlowAuth()), "/authed-elsewhere", "fast")
    assert done["slow"][1] == done["fast"][1] == 404  # both passed auth
    assert done["fast"][0] < done["slow"][0] - 0.2, done


def test_the_token_check_runs_on_a_worker_thread_and_the_org_resolve_on_the_loop():
    auth, resolver = _SlowAuth(), _RecordingResolver()
    loop_thread: dict = {}

    async def _main():
        loop_thread["id"] = threading.get_ident()
        transport = httpx.ASGITransport(app=_app(auth, resolver))
        async with httpx.AsyncClient(transport=transport, base_url=BASE) as client:
            r = await client.get("/authed-nowhere", headers={"Authorization": "Bearer fast"})
            assert r.status_code == 404

    anyio.run(_main)
    assert auth.threads and loop_thread["id"] not in auth.threads
    assert resolver.threads == [loop_thread["id"]]


def test_a_resolver_with_its_own_sqlite_connection_still_resolves():
    """A resolver may open its own SQLite connection when the app is built and read it in
    `resolve_org`; SQLite lets only the opening thread use it. The server builds the app and runs
    the loop on one thread, so on the loop this works, and on a worker thread it raised: a 500 on
    every request."""

    class _SqliteResolver:
        def __init__(self) -> None:
            self.conn = sqlite3.connect(":memory:")

        def resolve_org(self, ctx=None) -> Org:
            self.conn.execute("SELECT 1").fetchall()
            return Org(id="acme")

    app = _app(_SlowAuth(), _SqliteResolver())  # built on this thread, as the server builds it
    status: dict = {}

    async def _main():
        transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
        async with httpx.AsyncClient(transport=transport, base_url=BASE) as client:
            r = await client.get("/authed-nowhere", headers={"Authorization": "Bearer fast"})
            status["code"] = r.status_code

    anyio.run(_main)
    assert status["code"] == 404  # passed auth and the org lookup; no route


def test_a_full_tool_thread_pool_does_not_stop_a_token_check():
    """Tool calls share anyio's default thread pool, and a warehouse query can hold its thread for
    minutes. With every one of those threads busy, a request must still be able to sign in."""
    release = threading.Event()
    status: dict = {}

    async def _main():
        to_thread.current_default_thread_limiter().total_tokens = 1
        transport = httpx.ASGITransport(app=_app(_SlowAuth()))
        async with httpx.AsyncClient(transport=transport, base_url=BASE) as client:
            async with anyio.create_task_group() as tg:
                tg.start_soon(to_thread.run_sync, release.wait)  # holds the only default thread
                try:
                    await anyio.sleep(0.05)
                    with anyio.move_on_after(5):
                        r = await client.get("/authed-nowhere", headers={"Authorization": "Bearer t"})
                        status["code"] = r.status_code
                finally:
                    # Inside the task group: it waits for that thread, which cannot be cancelled.
                    release.set()

    anyio.run(_main)
    assert status.get("code") == 404, "the token check waited for a tool-call thread"


def test_the_fallback_revalidation_in_handle_mcp_runs_on_a_worker_thread():
    """When the middleware's principal does not reach the scope, `/mcp` validates the bearer again;
    that call must leave the loop too. The common path, a principal already on the scope, does not
    call the provider at all."""
    auth = _SlowAuth()
    scope = {"headers": [(b"authorization", b"Bearer fast")]}
    seen: dict = {}

    async def _main():
        seen["loop"] = threading.get_ident()
        seen["principal"] = await mcp_http._principal_for_request(scope, auth)
        on_state = _Principal("from-state")
        seen["state"] = await mcp_http._principal_for_request(
            {"state": {"principal": on_state}}, auth
        )
        seen["on_state"] = on_state

    anyio.run(_main)
    assert seen["principal"].subject == "fast"
    assert auth.threads == [auth.threads[0]] and auth.threads[0] != seen["loop"]
    assert seen["state"] is seen["on_state"]  # no second validation


def test_errors_from_the_offloaded_calls_are_mapped_as_before():
    """A resolver that refuses still lands as a 403, and a provider that rejects still lands as a 401,
    now that the token check runs on a worker thread."""

    class _Refusing:
        def resolve_org(self, ctx=None) -> Org:
            raise PermissionError("no org for this caller")

    async def _main():
        transport = httpx.ASGITransport(app=_app(_SlowAuth(), _Refusing()))
        async with httpx.AsyncClient(transport=transport, base_url=BASE) as client:
            refused = await client.get("/authed-nowhere", headers={"Authorization": "Bearer fast"})
            assert refused.status_code == 403
            # `_SlowAuth` returns None for an empty token; the bearer here is blank after strip.
            rejected = await client.get("/authed-nowhere", headers={"Authorization": "Bearer  "})
            assert rejected.status_code == 401

    anyio.run(_main)
