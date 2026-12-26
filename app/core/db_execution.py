"""Run formerly synchronous event-loop work off-loop without parallelizing writes."""
from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from contextlib import asynccontextmanager
from contextvars import ContextVar, copy_context
from functools import partial, wraps
from typing import ParamSpec, TypeVar

from anyio import CancelScope, CapacityLimiter, NoEventLoopError
from anyio.lowlevel import RunVar

_P = ParamSpec("_P")
_T = TypeVar("_T")
_write_limiter: RunVar[CapacityLimiter] = RunVar("serialized_db_endpoints")


def serialized_db_usage() -> tuple[int, int]:
    """Sample queue usage; return zero when called outside an async backend context."""
    try:
        limiter = _write_limiter.get(None)
    except NoEventLoopError:
        return 0, 0
    if limiter is None:
        return 0, 0
    stats = limiter.statistics()
    return stats.borrowed_tokens, stats.tasks_waiting


_slot_owner: ContextVar[asyncio.Task | None] = ContextVar("db_slot_owner", default=None)


@asynccontextmanager
async def _db_slot():
    # FastAPI may have admitted this task before resolving its database dependencies.
    task = asyncio.current_task()
    if task is not None and _slot_owner.get() is task:
        yield
        return
    limiter = _write_limiter.get(None)
    if limiter is None:
        limiter = CapacityLimiter(1)
        _write_limiter.set(limiter)
    async with limiter:
        token = _slot_owner.set(task)
        try:
            yield
        finally:
            _slot_owner.reset(token)


async def admit_serialized_db():
    """Enter after body parsing, before any auth query borrows a pool connection."""
    async with _db_slot():
        yield


async def run_serialized_db(func: Callable[_P, _T], *args: _P.args, **kwargs: _P.kwargs) -> _T:
    """Allow cancellation in the queue, but drain submitted work before releasing its Session."""
    async with _db_slot():
        call = partial(func, *args, **kwargs)
        future = asyncio.get_running_loop().run_in_executor(None, copy_context().run, call)
        # AnyIO shielding alone does not intercept direct asyncio.Task.cancel().
        with CancelScope(shield=True):
            try:
                return await asyncio.shield(future)
            except asyncio.CancelledError:
                # wait() does not cancel the submitted future or propagate a late
                # worker error. Drain it even when the caller is cancelled twice.
                while not future.done():
                    try:
                        await asyncio.wait({future})
                    except asyncio.CancelledError:
                        continue
                if not future.cancelled():
                    future.exception()
                raise


def serialized_db_endpoint(func: Callable[_P, _T]) -> Callable[_P, Awaitable[_T]]:
    """Preserve the async route signature, request context and single-writer ordering.

    These handlers previously ran to completion without yielding. Queue them before
    taking a worker, not on the shared FastAPI pool. Never abandon a running DB unit:
    dependency teardown and receipt finalization must not race its Session.
    """
    @wraps(func)
    async def invoke(*args: _P.args, **kwargs: _P.kwargs) -> _T:
        return await run_serialized_db(func, *args, **kwargs)

    invoke.requires_db_slot = True  # type: ignore[attr-defined]
    return invoke
