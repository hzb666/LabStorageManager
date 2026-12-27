"""Regression tests for SSE listener recovery, daemon reader thread, and import broadcasts."""

from __future__ import annotations

import asyncio
import threading
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

from fastapi import BackgroundTasks, FastAPI
from starlette.requests import Request

from app.api import inventory_extended_routes
from app.core.constants import SSEEventType, SSERoom
from app.models.user import User, UserRole
from app.services.sse_manager import SSEManager


class SSEBehaviorRegressionTests(unittest.IsolatedAsyncioTestCase):
    async def test_listener_loop_skips_stale_on_first_subscribe_and_marks_on_reconnect(self) -> None:
        manager = SSEManager()
        pubsub_first = MagicMock()
        pubsub_second = MagicMock()
        pubsub_third = MagicMock()
        subscribe_calls = 0

        def fake_subscribe(_pattern: str):
            nonlocal subscribe_calls
            subscribe_calls += 1
            if subscribe_calls == 1:
                return pubsub_first
            if subscribe_calls == 2:
                return None
            if subscribe_calls == 3:
                return pubsub_second
            if subscribe_calls == 4:
                return pubsub_third
            raise asyncio.CancelledError

        stale_events: list[int] = []
        consume_calls = 0

        async def fake_consume(_pubsub):
            nonlocal consume_calls
            consume_calls += 1
            if consume_calls == 1:
                # Simulate connection drop after normal first subscribe.
                return
            if consume_calls == 2:
                # Simulate unexpected error forcing reconnect.
                raise RuntimeError("boom")
            raise asyncio.CancelledError

        def record_stale() -> None:
            stale_events.append(subscribe_calls)

        with (
            patch(
                "app.services.sse_manager.redis_pubsub.subscribe_patterns",
                side_effect=fake_subscribe,
            ),
            patch("app.services.sse_manager.redis_pubsub.close_pubsub"),
            patch.object(manager, "_consume_pubsub", side_effect=fake_consume),
            patch.object(manager, "_mark_local_clients_stale", side_effect=record_stale),
            patch("app.services.sse_manager.asyncio.sleep", new_callable=AsyncMock),
            self.assertRaises(asyncio.CancelledError),
        ):
            await manager._listener_loop()

        self.assertEqual(stale_events, [3, 4])

    async def test_consume_pubsub_uses_daemon_thread_and_stops_cleanly(self) -> None:
        manager = SSEManager()
        worker_thread_holder: list[threading.Thread] = []
        started = threading.Event()

        def fake_worker(_pubsub, _loop, _queue, stop_event: threading.Event) -> None:
            worker_thread_holder.append(threading.current_thread())
            started.set()
            stop_event.wait(timeout=2.0)

        with (
            patch.object(manager, "_pubsub_reader_worker", side_effect=fake_worker),
            patch("app.services.sse_manager.redis_pubsub.close_pubsub") as close_mock,
            patch("app.services.sse_manager.asyncio.to_thread", wraps=asyncio.to_thread) as to_thread_mock,
        ):
            task = asyncio.create_task(manager._consume_pubsub(MagicMock()))
            await asyncio.wait_for(asyncio.to_thread(started.wait, 2.0), timeout=3.0)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task

        self.assertEqual(len(worker_thread_holder), 1)
        thread = worker_thread_holder[0]
        self.assertTrue(thread.daemon)
        self.assertEqual(thread.name, "sse-redis-reader")
        self.assertFalse(
            any(
                call.args and call.args[0] == manager._pubsub_reader_worker
                for call in to_thread_mock.call_args_list
            )
        )
        close_mock.assert_called_once()

    def test_confirm_inventory_import_broadcasts_batch_created_only_when_rows_created(self) -> None:
        from fastapi import APIRouter

        router = APIRouter()
        inventory_extended_routes._register_import_routes(
            router=router,
            search_cache=MagicMock(),
            list_cache_prefix="inventory:list:",
        )
        app = FastAPI()
        app.include_router(router)
        endpoint = next(
            route.endpoint
            for route in router.routes
            if getattr(route, "path", None) == "/import/confirm"
        )
        user = User(
            id=1,
            username="admin",
            full_name="管理员",
            role=UserRole.ADMIN,
            is_active=True,
            password_hash="hashed",
            username_version=1,
        )
        body = inventory_extended_routes.InventoryImportConfirmBody(
            preview_token="tok-123",
        )
        preview = MagicMock(
            file_path=Path("dummy.xlsx"),
            default_storage_location="A1",
            default_is_hazardous=False,
        )
        req = Request(
            {
                "type": "http",
                "method": "POST",
                "path": "/api/inventory/import/confirm",
                "headers": [],
                "client": ("127.0.0.1", 12345),
            }
        )

        for created, expected_calls in ((3, 1), (0, 0)):
            bg = BackgroundTasks()
            with (
                patch.object(inventory_extended_routes, "cleanup_expired_inventory_import_preview_artifacts"),
                patch.object(
                    inventory_extended_routes,
                    "consume_inventory_import_preview_session",
                    return_value=preview,
                ),
                patch.object(inventory_extended_routes, "discard_inventory_import_preview_session"),
                patch.object(inventory_extended_routes, "_clear_inventory_cache"),
                patch.object(inventory_extended_routes, "enqueue_structure_cache_resolution"),
                patch.object(
                    inventory_extended_routes.sse_manager,
                    "schedule_broadcast",
                ) as broadcast_mock,
                patch(
                    "app.services.excel_service.confirm_inventory_import_from_excel",
                    return_value={
                        "success": True,
                        "total_rows": created,
                        "valid_rows": created,
                        "created": created,
                        "failed": 0,
                        "errors": [],
                        "created_cas_numbers": ["64-17-5"] if created else [],
                    },
                ),
            ):
                endpoint(
                    body=body,
                    request=req,
                    background_tasks=bg,
                    current_user=user,
                    db=MagicMock(),
                )

            self.assertEqual(broadcast_mock.call_count, expected_calls)
            if expected_calls:
                broadcast_mock.assert_called_once_with(
                    bg,
                    SSERoom.INVENTORY,
                    SSEEventType.INVENTORY_CREATED,
                    {"batch": True, "created": 3},
                )


if __name__ == "__main__":
    unittest.main()
