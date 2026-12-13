"""Offload blocking work off the asyncio event loop (ACE-048).

The hosted HTTP server runs on a single asyncio worker, so a synchronous argon2 verify (~50-100 ms), an
OIDC token exchange (up to a 10 s timeout), or a per-tool-call audit INSERT run directly on the loop would
freeze every other in-flight request. `run_blocking` hands such a call to a worker thread so the loop stays
responsive. A leaf module (no agami imports) so any handler can use it without an import cycle.

anyio ships with Starlette/uvicorn (the `[server]` extra). `to_thread.run_sync` is positional-only, so we
wrap in `functools.partial` to carry keyword arguments (e.g. `exchange_code(p, code=..., redirect_uri=...)`).
"""

from __future__ import annotations

import functools
from typing import Callable, TypeVar

from anyio import CapacityLimiter, to_thread
from anyio.lowlevel import RunVar

_T = TypeVar("_T")

# Sign-in checks get their own threads. `run_blocking` shares anyio's default pool of 40 with every
# tool call, and a tool call can hold its thread for a whole warehouse query: 40 slow queries would
# leave a new request unable even to check its token. The reverse holds too, so a slow provider
# cannot take the threads tool calls run on. A RunVar, as anyio keeps its own default limiter: a
# limiter belongs to one event loop, and the tests start many.
_SIGN_IN_THREADS = 16
_sign_in_limiter: RunVar[CapacityLimiter] = RunVar("agami_sign_in_limiter")

# A consumer's refresh check gets threads of its own again, apart from the sign-in pool. It may call an
# identity provider, and renewals arrive in bursts (every client renews on the same access-token
# lifetime), so a slow provider would otherwise hold the threads every /mcp request needs to validate
# its token: one provider's bad minute would stall the whole server, not just renewals. Small on
# purpose: a renewal that waits for a thread costs one client a slower refresh, and a hung provider
# can tie up no more than this many threads.
_REFRESH_CHECK_THREADS = 8
_refresh_check_limiter: RunVar[CapacityLimiter] = RunVar("agami_refresh_check_limiter")


async def run_blocking(fn: Callable[..., _T], /, *args: object, **kwargs: object) -> _T:
    """Run a blocking sync callable in a worker thread, keeping the event loop free for other requests."""
    return await to_thread.run_sync(functools.partial(fn, *args, **kwargs))


def _limiter(var: RunVar[CapacityLimiter], size: int) -> CapacityLimiter:
    try:
        return var.get()
    except LookupError:
        limiter = CapacityLimiter(size)
        var.set(limiter)
        return limiter


def _sign_in_threads() -> CapacityLimiter:
    return _limiter(_sign_in_limiter, _SIGN_IN_THREADS)


def _refresh_check_threads() -> CapacityLimiter:
    return _limiter(_refresh_check_limiter, _REFRESH_CHECK_THREADS)


async def run_sign_in_check(fn: Callable[..., _T], /, *args: object) -> _T:
    """`run_blocking` for a token check, on threads that tool calls do not share (see above)."""
    return await to_thread.run_sync(functools.partial(fn, *args), limiter=_sign_in_threads())


async def run_refresh_check(fn: Callable[..., _T], /, *args: object) -> _T:
    """`run_blocking` for a consumer's refresh check, on threads neither tool calls nor token checks
    share (see above)."""
    return await to_thread.run_sync(functools.partial(fn, *args), limiter=_refresh_check_threads())
