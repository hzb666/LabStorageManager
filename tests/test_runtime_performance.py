"""Regression checks for request lifecycle, database execution and dashboard transfer."""
from __future__ import annotations

import asyncio
import logging
import tempfile
import threading
import time
import unittest
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import httpx
from fastapi import FastAPI, HTTPException, Request
from sqlalchemy import event, text
from sqlmodel import Session, SQLModel, create_engine, select
from starlette.requests import ClientDisconnect

from app.api import chem, consumable_orders, events, inventory, reagent_orders
from app.core.auth import get_current_user
from app.core.db_execution import serialized_db_endpoint, serialized_db_usage
from app.core.time_utils import get_utc_now
from app.database import _set_sqlite_pragma, get_db
from app.main import sse_client_context_middleware
from app.models.consumable_order import ConsumableOrder, ConsumableOrderStatus
from app.models.consumable_order_operation_log import (
    ConsumableOrderOperationAction,
    ConsumableOrderOperationLog,
)
from app.models.reagent_order import ReagentOrderStatus
from app.models.reagent_order_operation_log import (
    ReagentOrderOperationAction,
    ReagentOrderOperationLog,
)
from app.models.user import User, UserRole
from app.services import api_utils, runtime_monitor, structure_cache_workflow
from app.services.order_status_times import (
    get_consumable_order_status_times,
    get_reagent_order_status_times,
)
from app.services.sse_manager import CHANGE_HEADER, SSEManager, current_change_id, sse_manager
from app.services.sse_redis import redis_pubsub


class WorkerTests(unittest.IsolatedAsyncioTestCase):
    async def test_structure_routes_close_request_session_before_resolver(self):
        db = Mock()
        with patch.object(chem, "resolve_cas_to_cache", new_callable=AsyncMock) as resolve:
            await chem.resolve_structure_cas(
                chem.ResolveCasRequest(cas_number="64-17-5"), db,
            )
        db.close.assert_called_once_with()
        resolve.assert_awaited_once_with(
            cas_number="64-17-5", force=False, overwrite_manual=False,
        )

        db.reset_mock()
        with patch.object(chem, "confirm_pubchem_cid_to_cache", new_callable=AsyncMock) as confirm:
            await chem.confirm_pubchem_candidate(
                "64-17-5", chem.ConfirmPubChemCidRequest(cid=702), db,
            )
        db.close.assert_called_once_with()
        confirm.assert_awaited_once_with(
            cas_number="64-17-5", cid=702, overwrite_manual=False,
        )

    async def test_structure_queue_waiters_do_not_hold_database_connections(self):
        with tempfile.TemporaryDirectory() as directory:
            engine = create_engine(
                f"sqlite:///{Path(directory) / 'structure.db'}",
                pool_size=3,
                max_overflow=0,
                pool_timeout=0.1,
                connect_args={"check_same_thread": False},
            )
            entered = threading.Event()
            release = threading.Event()

            def blocking_read(db: Session) -> int:
                value = db.exec(text("SELECT 1")).one()[0]
                entered.set()
                if not release.wait(3):
                    raise TimeoutError("structure fixture did not release")
                return value

            with patch.object(structure_cache_workflow, "engine", engine):
                first = asyncio.create_task(structure_cache_workflow._run_structure_db(blocking_read))
                waiters = []
                try:
                    self.assertTrue(await asyncio.to_thread(entered.wait, 2))
                    waiters.extend(
                        asyncio.create_task(structure_cache_workflow._run_structure_db(lambda _db: 2))
                        for _ in range(3)
                    )
                    for _ in range(100):
                        if serialized_db_usage() == (1, 3):
                            break
                        await asyncio.sleep(0.005)
                    self.assertEqual(serialized_db_usage(), (1, 3))
                    self.assertEqual(engine.pool.checkedout(), 1)
                    with Session(engine) as db:
                        self.assertEqual(db.exec(text("SELECT 1")).one()[0], 1)
                finally:
                    release.set()
                    self.assertEqual(await first, 1)
                    self.assertEqual(await asyncio.gather(*waiters), [2, 2, 2])
                    engine.dispose()

    async def test_cancellation_drains_running_work_before_teardown_and_releases_queue(self):
        entered = threading.Event()
        release = threading.Event()
        loop_thread = threading.get_ident()
        steps = []

        @serialized_db_endpoint
        def execute(number: int) -> int:
            self.assertNotEqual(loop_thread, threading.get_ident())
            self.assertEqual(current_change_id.get(), "context")
            steps.append(number)
            if number == 1:
                entered.set()
                self.assertTrue(release.wait(3))
            steps.append(-number)
            return number

        token = current_change_id.set("context")
        try:
            first = asyncio.create_task(execute(1))
            self.assertTrue(await asyncio.to_thread(entered.wait, 2))
            second = asyncio.create_task(execute(2))
            first.cancel()
            await asyncio.sleep(0.02)
            self.assertFalse(first.done())
            self.assertEqual(steps, [1])
            first.cancel()
            release.set()
            with self.assertRaises(asyncio.CancelledError):
                await first
            self.assertEqual(await second, 2)
            self.assertEqual(steps, [1, -1, 2, -2])
        finally:
            release.set()
            current_change_id.reset(token)

    def test_cache_invalidation_rejects_late_fill(self):
        store = {}
        old = api_utils.cache_revision(store)
        api_utils.clear_cache_by_prefix(store)
        api_utils.set_cached_result(store, "list:1", {}, now=get_utc_now, revision=old)
        self.assertFalse(store)
        api_utils.set_cached_result(
            store, "list:1", {"total": 1}, now=get_utc_now, revision=api_utils.cache_revision(store),
        )
        self.assertEqual(
            api_utils.get_cached_result(store, "list:1", now=get_utc_now, ttl_seconds=10), {"total": 1},
        )


class SSETests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.manager = object.__new__(SSEManager)
        self.manager._initialized = False
        self.manager.__init__()
        self.manager.start_listener = AsyncMock()
        self.enterContext(patch.object(events, "sse_manager", self.manager))
        self.scope = {
            "type": "http", "method": "GET", "path": "/api/events", "headers": [],
            "query_string": b"rooms=inventory,consumable_orders", "asgi": {"spec_version": "2.4"},
        }

    async def open_stream(self):
        async def receive():
            await asyncio.Event().wait()

        return await events.sse_events(
            Request(self.scope, receive), (SimpleNamespace(id=1), SimpleNamespace(id=2, token_hash="mock")),
        )

    def assert_empty(self):
        self.assertEqual(self.manager.client_count, 0)
        self.assertEqual(self.manager._rooms, {})

    async def test_initialization_failure(self):
        self.manager.start_listener.side_effect = RuntimeError("listener")
        with self.assertRaisesRegex(RuntimeError, "listener"):
            await self.open_stream()
        self.assert_empty()

    async def test_function_teardown_failure_releases_subscription_before_send(self):
        app = FastAPI()
        app.include_router(events.router, prefix="/api")

        async def failing_db():
            yield None
            self.assertEqual(self.manager.client_count, 1)
            raise RuntimeError("DB teardown")

        app.dependency_overrides[get_db] = failing_db
        user = SimpleNamespace(id=1)
        session = SimpleNamespace(id=2, token_hash="mock")
        with patch("app.api.deps.resolve_current_session", return_value=(user, session)):
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://test",
            ) as client:
                with self.assertRaisesRegex(RuntimeError, "DB teardown"):
                    await asyncio.wait_for(client.get("/api/events"), 2)
        self.assert_empty()

    async def test_cancel_redis_reader_releases_queue_task_and_closes_off_loop(self):
        started = threading.Event()
        stopped = threading.Event()
        closed = []
        pubsub = Mock()

        def read(*_args):
            started.set()
            stopped.wait(3)

        def close():
            closed.append(threading.get_ident())
            stopped.set()

        pubsub.get_message.side_effect = read
        pubsub.close.side_effect = close
        task = asyncio.create_task(self.manager._consume_pubsub(pubsub))
        try:
            self.assertTrue(await asyncio.to_thread(started.wait, 2))
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await asyncio.wait_for(task, 2)
            self.assertNotIn(threading.get_ident(), closed)
            self.assertEqual(len(closed), 1)
            self.assertFalse(any(t.get_name() == "sse-redis-message-get" for t in asyncio.all_tasks()))
        finally:
            stopped.set()

    async def test_disconnect_at_headers_and_first_frame(self):
        for stage in ("http.response.start", "http.response.body"):
            async def send(message, stage=stage):
                if message["type"] == stage:
                    raise OSError("closed")

            response = await self.open_stream()
            with self.assertRaises(ClientDisconnect):
                await response(self.scope, AsyncMock(), send)
            self.assert_empty()

    async def test_replay_failure_and_early_close(self):
        response = await self.open_stream()
        client = response.client
        self.assertIn("connected", await anext(response.body_iterator))
        await response.body_iterator.aclose()
        await self.manager.unsubscribe(client)
        self.assert_empty()
        response = await self.open_stream()
        self.manager.collect_replay_messages = AsyncMock(side_effect=ValueError("replay"))
        with self.assertRaisesRegex(ValueError, "replay"):
            await response(self.scope, AsyncMock(), AsyncMock())
        self.assert_empty()

    async def test_cancel_during_replay_and_normal_stream_disconnect(self):
        entered = asyncio.Event()

        async def replay(_client):
            entered.set()
            await asyncio.Event().wait()

        with patch.object(self.manager, "collect_replay_messages", replay):
            response = await self.open_stream()
            task = asyncio.create_task(response(self.scope, AsyncMock(), AsyncMock()))
            await asyncio.wait_for(entered.wait(), 2)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
            self.assert_empty()

        response = await self.open_stream()
        response.client.queue.put_nowait("business")
        sent = asyncio.Event()

        async def send(message):
            if message.get("body") == b"business":
                sent.set()

        async def receive():
            await sent.wait()
            return {"type": "http.disconnect"}

        await asyncio.wait_for(response({**self.scope, "asgi": {"spec_version": "2.3"}}, receive, send), 2)
        self.assert_empty()

    async def test_revalidation_runs_off_loop_and_revocation_wins(self):
        response = await self.open_stream()
        iterator = response.body_iterator
        await anext(iterator)
        response.client.queue.put_nowait("business")
        loop_thread = threading.get_ident()
        loop = asyncio.get_running_loop()
        acknowledged = threading.Event()

        def revoke():
            self.manager._mark_client_revoked(response.client, "session_kicked")
            acknowledged.set()

        def check(*_args, **_kwargs):
            self.assertNotEqual(loop_thread, threading.get_ident())
            loop.call_soon_threadsafe(revoke)
            self.assertTrue(acknowledged.wait(2))
            return True

        with patch.object(events, "SSE_SESSION_REVALIDATE_SECONDS", 0), patch.object(
            events, "is_token_session_active", check,
        ):
            message = await anext(iterator)
            self.assertIn("auth.invalid", message)
            self.assertIn("session_kicked", message)
            with self.assertRaises(StopAsyncIteration):
                await anext(iterator)
        self.assert_empty()


class DashboardHTTPTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        directory = self.enterContext(tempfile.TemporaryDirectory())
        self.engine = create_engine(
            f"sqlite:///{Path(directory) / 'test.db'}", connect_args={"check_same_thread": False},
        )
        self.addCleanup(self.engine.dispose)
        event.listen(self.engine, "connect", _set_sqlite_pragma)
        SQLModel.metadata.create_all(self.engine)
        self.user = User(id=1, username="member", full_name="Test", role=UserRole.ADMIN, password_hash="unused")
        with Session(self.engine) as db:
            db.add(User.model_validate(self.user))
            db.commit()
            db.add(ConsumableOrder(
                id=1, name="Sample", specification="unit", unit="box", quantity=1,
                applicant_id=1, status=ConsumableOrderStatus.APPROVED,
            ))
            db.commit()

        def database():
            with Session(self.engine) as session:
                yield session

        def current_user():
            if not self.user:
                raise HTTPException(401)
            return self.user

        app = FastAPI()
        app.middleware("http")(sse_client_context_middleware)
        app.dependency_overrides[get_db] = database
        app.dependency_overrides[get_current_user] = current_user
        for router in (inventory.router, consumable_orders.router, reagent_orders.router):
            app.include_router(router, prefix="/api")
        self.client = await self.enterAsyncContext(httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test",
        ))

    async def test_all_dashboard_validators_recheck_authorization(self):
        for route in (
            "inventory/dashboard/my-borrows", "inventory/dashboard/admin/borrows",
            "inventory/dashboard/pending-stockin", "inventory/dashboard/admin/pending-stockin",
            "reagent-orders/dashboard/my-reagent-orders", "reagent-orders/dashboard/admin/reagent-orders",
            "consumable-orders/dashboard/my-consumable-orders", "consumable-orders/dashboard/admin/consumable-orders",
        ):
            url = f"/api/{route}"
            first = await self.client.get(url)
            self.assertEqual(first.status_code, 200, first.text)
            self.assertIn("data", first.json())
            self.assertIn("no-store", first.headers["cache-control"])
            headers = {"If-None-Match": first.headers["etag"]}
            second = await self.client.get(url, headers=headers)
            self.assertEqual((second.status_code, second.content), (304, b""))
            self.assertNotIn("content-length", second.headers)
        self.user.role = UserRole.USER
        self.assertEqual((await self.client.get(url, headers=headers)).status_code, 403)
        self.user = None
        self.assertEqual((await self.client.get(url, headers=headers)).status_code, 401)

    async def test_mutation_replay_and_sse_correlation(self):
        url = "/api/consumable-orders/dashboard/my-consumable-orders"
        before = await self.client.get(url)
        operation = f"{int(time.time() * 1000):012x}_{'b' * 32}"
        headers = {"Idempotency-Key": operation, "X-SSE-Client-Id": "actor"}
        with patch.object(consumable_orders, "_clear_consumable_order_cache"), patch.object(
            redis_pubsub, "next_sequence", return_value=10,
        ), patch.object(redis_pubsub, "publish", return_value=0), patch.object(
            sse_manager, "_push_local", new_callable=AsyncMock,
        ) as push:
            first = await self.client.post("/api/consumable-orders/1/complete", headers=headers)
            replay = await self.client.post("/api/consumable-orders/1/complete", headers=headers)
        self.assertEqual(first.status_code, 200, first.text)
        self.assertEqual(first.json(), replay.json())
        self.assertEqual(first.headers["x-operation-id"], operation)
        push.assert_awaited_once()
        envelope = push.await_args.args[2]
        self.assertEqual(envelope["change_id"], first.headers[CHANGE_HEADER])
        self.assertEqual(envelope["actor_client_id"], "actor")
        self.assertNotIn(operation, str(envelope))
        after = await self.client.get(url, headers={"If-None-Match": before.headers["etag"]})
        self.assertEqual(after.status_code, 200)
        self.assertEqual((before.json()["total"], after.json()["total"]), (1, 0))
        with Session(self.engine) as db:
            self.assertEqual(len(db.exec(select(ConsumableOrderOperationLog)).all()), 1)

    async def test_concurrent_retries_commit_once(self):
        headers = {"Idempotency-Key": f"{int(time.time() * 1000):012x}_{'c' * 32}"}
        url = "/api/consumable-orders/1/complete"
        with patch.object(consumable_orders, "_clear_consumable_order_cache"), patch.object(
            sse_manager, "broadcast", new_callable=AsyncMock,
        ) as publish:
            responses = await asyncio.gather(*(self.client.post(url, headers=headers) for _ in range(4)))
            confirmed = await self.client.post(url, headers=headers)
        self.assertEqual(confirmed.status_code, 200, confirmed.text)
        self.assertTrue(any(r.status_code == 200 for r in responses))
        self.assertTrue(all(r.status_code in {200, 409} for r in responses))
        publish.assert_awaited_once()
        with Session(self.engine) as db:
            self.assertEqual(len(db.exec(select(ConsumableOrderOperationLog)).all()), 1)

    def test_status_projection_latest_action_and_fallback(self):
        now = get_utc_now()
        statements = []
        with Session(self.engine) as db:
            for stamp in (now, now - timedelta(days=1)):
                db.add(ReagentOrderOperationLog(
                    order_id=1, order_name="a", cas_number="", snapshot_json="{}",
                    action=ReagentOrderOperationAction.APPROVE, created_at=stamp,
                ))
                db.add(ConsumableOrderOperationLog(
                    order_id=1, order_name="b", specification="", snapshot_json="{}",
                    action=ConsumableOrderOperationAction.APPROVE, created_at=stamp,
                ))
            db.commit()
            event.listen(self.engine, "before_cursor_execute", lambda *args: statements.append(args[2]))
            for read, status in (
                (get_reagent_order_status_times, ReagentOrderStatus.REJECTED),
                (get_consumable_order_status_times, ConsumableOrderStatus.REJECTED),
            ):
                order = SimpleNamespace(id=1, status=status, updated_at=now)
                self.assertEqual(read(db, [order])[1], {"approved_at": now, "rejected_at": now})
                self.assertNotIn("snapshot_json", statements[-1])


class MonitorTests(unittest.IsolatedAsyncioTestCase):
    async def test_watchdog_logs_without_loop_and_omits_private_values(self):
        pool = Mock()
        pool.checkedout.return_value, pool.size.return_value, pool.overflow.return_value = 1, 5, -4
        monitor = runtime_monitor.RuntimeMonitor(pool, lambda: 3)
        scope = {"route": SimpleNamespace(path="/items/{id}"), "path": "/items/private-value",
                 "query_string": b"private-value", "headers": [(b"cookie", b"private-value")]}
        with tempfile.TemporaryDirectory() as directory, patch.multiple(
            runtime_monitor, REQUEST_LOG_DIR=Path(directory), HEARTBEAT_SECONDS=0.01,
            LOOP_STALL_SECONDS=0.025, LONG_REQUEST_SECONDS=0.025,
        ):
            monitor.start()
            try:
                with monitor.request(scope):
                    time.sleep(0.09)  # noqa: ASYNC251 - deliberately stall the monitored loop
                self.assertFalse(monitor._pending)
            finally:
                await monitor.stop()
            text = (Path(directory) / "runtime.log").read_text(encoding="utf-8")
            self.assertIn("route=/items/{id}", text)
            self.assertNotIn("private-value", text)
            self.assertIn("sse_clients=3", text)
            self.assertIn("pool_checked_out=1", text)
            self.assertEqual(text.count("thread_stacks"), 1)
            self.assertFalse(monitor._thread.is_alive())
            self.assertFalse(logging.getLogger("runtime_monitor").handlers)
