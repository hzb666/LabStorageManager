"""Best-effort, out-of-loop diagnostics. Never cancels requests or restarts a worker."""
from __future__ import annotations

import asyncio
import logging
import sys
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Any

from anyio import NoEventLoopError
from anyio.to_thread import current_default_thread_limiter

from app.core.constants import LOG_FILE_MAX_BYTES
from app.core.db_execution import serialized_db_usage
from app.services.log_queue import REQUEST_LOG_DIR

logger = logging.getLogger(__name__)
HEARTBEAT_SECONDS = 1.0
LOOP_STALL_SECONDS = 3.0
LONG_REQUEST_SECONDS = 15.0
SAMPLE_SECONDS = 60.0
DUMP_COOLDOWN_SECONDS = 60.0
MAX_PENDING_SAMPLES = 8
MAX_STACK_DEPTH = 32


def _thread_stacks() -> str:
    # Do not format source lines, locals, query strings, headers or request bodies.
    rows = []
    for ident, frame in sys._current_frames().items():
        if ident == threading.get_ident():
            continue
        stack = []
        while frame and len(stack) < MAX_STACK_DEPTH:
            code = frame.f_code
            stack.append(f"{Path(code.co_filename).name}:{frame.f_lineno}:{code.co_name}")
            frame = frame.f_back
        rows.append(f"thread={ident} " + " <- ".join(stack))
    return "\n".join(rows)


class RuntimeMonitor:
    def __init__(self, pool: Any, sse_count: Callable[[], int]) -> None:
        self._pool = pool
        self._sse_count = sse_count
        self._lock = threading.Lock()
        self._pending: dict[object, tuple[float, dict[str, Any]]] = {}
        self._stopped = threading.Event()
        self._heartbeat: asyncio.TimerHandle | None = None
        self._thread_limiter: Any | None = None
        self._thread: threading.Thread | None = None
        self._last_tick = time.monotonic()
        self._last_dump = self._last_sample = float("-inf")
        self._peak_lag = 0.0
        self._workers_busy = self._workers_total = self._workers_waiting = 0
        self._db_busy = self._db_waiting = 0
        self._log = logging.getLogger("runtime_monitor")
        self._log.setLevel(logging.INFO)
        self._log.propagate = False
        self._handler: logging.Handler | None = None

    @contextmanager
    def request(self, scope: dict[str, Any]) -> Iterator[None]:
        # Track only until response headers. Streaming bodies (SSE) can live for days.
        key = object()
        with self._lock:
            self._pending[key] = (time.monotonic(), scope)
        try:
            yield
        finally:
            with self._lock:
                self._pending.pop(key, None)

    def _capture_thread_limiter(self) -> None:
        try:
            self._thread_limiter = current_default_thread_limiter()
        except NoEventLoopError:
            # Monitoring must not fail startup when no AnyIO backend is active.
            self._thread_limiter = None

    def _tick(self) -> None:
        now = time.monotonic()
        limiter = self._thread_limiter
        stats = limiter.statistics() if limiter is not None else None
        db_busy, db_waiting = serialized_db_usage()
        with self._lock:
            self._peak_lag = max(self._peak_lag, now - self._last_tick - HEARTBEAT_SECONDS)
            self._last_tick = now
            self._workers_busy = stats.borrowed_tokens if stats else 0
            self._workers_total = stats.total_tokens if stats else 0
            self._workers_waiting = stats.tasks_waiting if stats else 0
            self._db_busy, self._db_waiting = db_busy, db_waiting
        self._heartbeat = asyncio.get_running_loop().call_later(HEARTBEAT_SECONDS, self._tick)

    def _sample(self, now: float) -> None:
        with self._lock:
            lag = max(self._peak_lag, now - self._last_tick - HEARTBEAT_SECONDS)
            pending = list(self._pending.values())
            busy, total, waiting = self._workers_busy, self._workers_total, self._workers_waiting
            db_busy, db_waiting = self._db_busy, self._db_waiting
        slow = [(now - start, scope) for start, scope in pending if now - start >= LONG_REQUEST_SECONDS]
        stalled = lag >= LOOP_STALL_SECONDS
        dump = bool(stalled or slow) and now - self._last_dump >= DUMP_COOLDOWN_SECONDS
        if not dump and now - self._last_sample < SAMPLE_SECONDS:
            return
        self._last_sample = now
        with self._lock:
            if self._peak_lag <= lag:
                self._peak_lag = 0.0
        self._log.log(
            logging.WARNING if stalled or slow else logging.INFO,
            "loop_lag_ms=%.0f pending=%d slow=%d pool_checked_out=%d pool_size=%d "
            "pool_overflow=%d sse_clients=%d anyio_busy=%d anyio_limit=%d anyio_waiting=%d "
            "db_worker_busy=%d db_worker_waiting=%d",
            lag * 1000, len(pending), len(slow), self._pool.checkedout(), self._pool.size(),
            max(0, self._pool.overflow()), self._sse_count(), busy, total, waiting, db_busy, db_waiting,
        )
        if dump:
            self._last_dump = now
            for age, scope in slow[:MAX_PENDING_SAMPLES]:
                route = getattr(scope.get("route"), "path", None)
                self._log.warning("waiting_s=%.1f route=%s", age, route or "<unresolved>")
            self._log.warning("thread_stacks (innermost first)\n%s", _thread_stacks())

    def _watch(self) -> None:
        try:
            while not self._stopped.wait(HEARTBEAT_SECONDS):
                self._sample(time.monotonic())
        except Exception:
            logger.exception("Runtime monitor stopped unexpectedly")
        finally:
            self._close_handler()

    def _close_handler(self) -> None:
        if self._handler is not None:
            self._log.removeHandler(self._handler)
            self._handler.close()
            self._handler = None

    def start(self) -> None:
        try:
            handler = RotatingFileHandler(
                REQUEST_LOG_DIR / "runtime.log", maxBytes=LOG_FILE_MAX_BYTES,
                backupCount=5, encoding="utf-8",
            )
        except OSError:
            logger.exception("Runtime log unavailable; using stderr")
            handler = logging.StreamHandler()
        handler.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] pid=%(process)d %(message)s"))
        self._handler = handler
        self._log.addHandler(handler)
        self._thread_limiter = None
        self._capture_thread_limiter()
        self._tick()
        self._thread = threading.Thread(target=self._watch, name="runtime-monitor", daemon=True)
        try:
            self._thread.start()
        except RuntimeError:
            self._thread = None
            if self._heartbeat is not None:
                self._heartbeat.cancel()
            self._close_handler()
            logger.exception("Could not start runtime monitor; continuing without diagnostics")

    async def stop(self) -> None:
        if self._heartbeat is not None:
            self._heartbeat.cancel()
        self._stopped.set()
        if self._thread is not None:
            await asyncio.to_thread(self._thread.join, 2)
