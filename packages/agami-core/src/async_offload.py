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


async def run_blocking(fn: Callable[..., _T], /, *args: object, **kwargs: object) -> _T:
    """Run a blocking sync callable in a worker thread, keeping the event loop free for other requests."""
    return await to_thread.run_sync(functools.partial(fn, *args, **kwargs))


def _sign_in_threads() -> CapacityLimiter:
    try:
        return _sign_in_limiter.get()
    except LookupError:
        limiter = CapacityLimiter(_SIGN_IN_THREADS)
        _sign_in_limiter.set(limiter)
        return limiter


async def run_sign_in_check(fn: Callable[..., _T], /, *args: object) -> _T:
    """`run_blocking` for a token check, on threads that tool calls do not share (see above)."""
    return await to_thread.run_sync(functools.partial(fn, *args), limiter=_sign_in_threads())
