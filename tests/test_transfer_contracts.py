"""Opt-in wire contracts, using isolated SQLite and no network services."""
from __future__ import annotations

import json
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import httpx
from fastapi import FastAPI, HTTPException, Request
from sqlalchemy import event
from sqlmodel import Session, SQLModel, create_engine, select

from app.api import (
    chemical_name_map,
    consumable_orders,
    events,
    inventory,
    inventory_extended_routes,
    reagent_brands,
    reagent_orders,
    search_completions,
)
from app.api.list_snapshot import LIST_SNAPSHOT
from app.core.auth import get_current_session, get_current_user
from app.database import _set_sqlite_pragma, get_db
from app.db_bootstrap.sqlite_fts import ensure_sqlite_inventory_fts
from app.models.chemical_name_map import ChemicalNameMap
from app.models.consumable_order import ConsumableOrder
from app.models.inventory import Inventory
from app.models.reagent_brand import ReagentBrand
from app.models.reagent_order import ReagentOrder
from app.models.user import User, UserRole
from app.services import inventory_import_preview_sessions as sessions
from app.services.sse_manager import SSEManager
from app.services.sse_redis import RedisPubSub


class WireTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.engine = create_engine(f"sqlite:///{root / 'test.db'}", connect_args={"check_same_thread": False})
        self.addCleanup(self.engine.dispose)
        event.listen(self.engine, "connect", _set_sqlite_pragma)
        SQLModel.metadata.create_all(self.engine)
        self.user = User(id=1, username="fixture", full_name="测试", password_hash="unused", role=UserRole.ADMIN)
        with Session(self.engine) as db:
            db.add(User.model_validate(self.user))
            db.commit()
        self.enterContext(patch.object(sessions, "get_redis", return_value=None))
        self.enterContext(patch.object(sessions, "_local_preview_sessions", {}))
        for module in (sessions, inventory_extended_routes):
            self.enterContext(patch.object(module, "get_inventory_import_preview_dir", return_value=root))
        for name in ("enforce_rate_limit", "enqueue_structure_cache_resolution", "_clear_inventory_cache"):
            self.enterContext(patch.object(inventory_extended_routes, name))
        self.log = self.enterContext(patch.object(inventory, "buffer_search_log"))

        def database():
            with Session(self.engine) as db:
                yield db

        def current_user():
            if self.user is None:
                raise HTTPException(401)
            return self.user

        app = FastAPI()
        app.dependency_overrides[get_db] = database
        app.dependency_overrides[get_current_user] = current_user
        app.dependency_overrides[get_current_session] = lambda: (current_user(), SimpleNamespace(id=1, user_id=1))
        for module in (inventory, reagent_brands, chemical_name_map, reagent_orders, consumable_orders, search_completions):
            app.include_router(module.router, prefix="/api")
        self.client = await self.enterAsyncContext(httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test",
        ))

    async def test_list_checks_current_bytes_and_permission_and_keeps_search_audit(self):
        with Session(self.engine) as db:
            for i in range(5):
                db.add(Inventory(name=f"样品{i}", cas_number="64-17-5", internal_code=f"A-{i}",
                                 unit="ml", initial_quantity=5, remaining_quantity=1.23456789))
            db.commit()
        url = "/api/inventory/"
        params = {"search": "64-17-5"}
        legacy = await self.client.get(url, params=params)
        self.assertNotIn(LIST_SNAPSHOT, legacy.headers)
        first = await self.client.get(url, params=params, headers={LIST_SNAPSHOT: "new"})
        self.assertEqual(first.content, legacy.content)
        headers = {LIST_SNAPSHOT: first.headers[LIST_SNAPSHOT], "X-Search-Intent": "user", "X-SSE-Client-Id": "tab"}
        same = await self.client.get(url, params={"search": "64-17"}, headers=headers)
        self.assertEqual((same.status_code, same.content), (204, b""))
        self.assertEqual(same.headers[LIST_SNAPSHOT], headers[LIST_SNAPSHOT])
        self.assertNotIn("content-length", same.headers)
        self.assertIn("no-store", same.headers["cache-control"])
        self.assertEqual(self.log.call_args.kwargs["client_slot"], "tab")
        self.assertEqual(self.log.call_args.kwargs["raw_query"], "64-17")
        with Session(self.engine) as db:
            item = db.exec(select(Inventory)).first()
            item.remaining_quantity = 1.23456788
            db.add(item)
            db.commit()
        changed = await self.client.get(url, params=params, headers=headers)
        self.assertEqual(changed.status_code, 200)
        self.assertNotEqual(changed.headers[LIST_SNAPSHOT], headers[LIST_SNAPSHOT])
        self.assertEqual((await self.client.get(url, params={"sort_by": "invalid"}, headers=headers)).status_code, 400)
        self.user = None
        self.assertEqual((await self.client.get(url, params=params, headers=headers)).status_code, 401)

    async def test_compact_candidate_and_space_guard(self):
        url = "/api/search-completions/inline"
        params = {"endpoint": "/inventory/", "q": "乙醇"}
        empty = SimpleNamespace(completion=None, suffix=None, confidence=0.0, source=None, personalized=False)
        with patch.object(search_completions, "get_inline_completion", return_value=empty) as lookup:
            full = await self.client.get(url, params=params)
            compact = await self.client.get(url, params={**params, "compact": 1})
            self.assertIn("confidence", full.json())
            self.assertEqual(compact.json(), {"completion": None})
            self.assertLess(len(compact.content), len(full.content))
            lookup.reset_mock()
            for text in ("乙醇 ", "乙醇 A柜", " 乙醇"):
                spaced = await self.client.get(url, params={**params, "q": text, "compact": 1})
                self.assertEqual(spaced.json(), {"completion": None})
            lookup.assert_not_called()

    async def test_cross_field_search_matches_single_term_intersection(self):
        with self.engine.begin() as connection:
            ensure_sqlite_inventory_fts(connection)
        with Session(self.engine) as db:
            db.add(User(id=2, username="second", full_name="李四", password_hash="unused"))
            db.commit()
            for i, (name, brand, applicant) in enumerate([
                ("无水乙醇", "麦克林", 1), ("无水乙醇", "阿拉丁", 2),
                ("甲醇", "麦克林", 2), ("无水乙醇", "麦克林", 2),
            ], 1):
                cas = "67-56-1" if i == 3 else "64-17-5"
                db.add(Inventory(id=i, name=name, brand=brand, cas_number=cas,
                                 storage_location="A柜", internal_code=f"B-{i}", unit="ml",
                                 initial_quantity=5, remaining_quantity=1))
                db.add(ReagentOrder(id=i, name=name, cas_number=cas, brand=brand, quantity=1,
                                    specification="50ml", price=20.0, unit="瓶", applicant_id=applicant))
                db.add(ConsumableOrder(id=i, name=name, specification=brand, unit="盒",
                                       quantity=1, applicant_id=applicant))
            db.commit()
        for module, path, query in [
            (inventory, "inventory", "无水乙醇 麦克林 A柜"),
            (reagent_orders, "reagent-orders", "64-17-5 测试"),
            (reagent_orders, "reagent-orders", "无水乙醇 麦克林 测试"),
            (consumable_orders, "consumable-orders", "麦克林 无水乙醇 李四"),
        ]:
            with self.subTest(path=path, query=query), patch.object(module, "buffer_search_log") as log:
                async def search(text, *, path=path, **options):
                    res = await self.client.get(f"/api/{path}/", params={"search": text, **options},
                                                headers={"X-Search-Intent": "user"})
                    self.assertEqual(res.status_code, 200, res.text[:240])
                    return res.json()

                groups = [await search(term) for term in query.split()]
                expected = set.intersection(*({row["id"] for row in g["data"]} for g in groups))
                self.assertTrue(expected)
                result = await search(query)
                self.assertEqual({row["id"] for row in result["data"]}, expected)
                self.assertEqual(result["total"], len(expected))
                self.assertEqual(log.call_args.kwargs["raw_query"], query)
                if module is inventory:
                    self.assertEqual((await search("64-17-5 测试"))["total"], 0)
                self.assertEqual((await search("不存在条目 麦克林"))["total"], 0)
                reverse = await search("  ".join(reversed(query.split())))
                self.assertEqual({row["id"] for row in reverse["data"]}, expected)
                self.assertEqual((await search(query, search_field="name"))["total"], 0)
                self.assertEqual((await search(query, match_mode="exact"))["total"], 0)
                limited = await search(query, search_field="all", limit=1)
                self.assertEqual((limited["total"], len(limited["data"])), (len(expected), 1))

    async def test_tiny_list_and_structured_response_model(self):
        url = "/api/chemical-name-map"
        tiny = await self.client.get(url, headers={LIST_SNAPSHOT: "new"})
        self.assertEqual(tiny.json()["total"], 0)
        self.assertNotIn(LIST_SNAPSHOT, tiny.headers)
        with Session(self.engine) as db:
            db.add_all([ChemicalNameMap(name=f"样品{i}", cas_number=f"{i + 100}-01-0") for i in range(10)])
            db.commit()
        legacy = await self.client.get(url)
        page = await self.client.get(url, headers={LIST_SNAPSHOT: "new"})
        self.assertEqual(legacy.content, page.content)
        same = await self.client.get(url, headers={LIST_SNAPSHOT: page.headers[LIST_SNAPSHOT]})
        self.assertEqual(same.status_code, 204)

    async def test_name_projection_matches_original_sort_filter_and_pagination_cap(self):
        with Session(self.engine) as db:
            db.add_all([ReagentBrand(name=f"品牌{i}", name_normalized=f"品牌{i}",
                                     name_pinyin=None if i % 3 else "a", is_active=i != 0) for i in range(112)])
            db.commit()
        url = "/api/reagent-brands"
        params = {"limit": 500, "sort_by": "name", "sort_order": "asc"}
        full = (await self.client.get(url, params=params)).json()
        names = (await self.client.get(url, params={**params, "names_only": True})).json()
        self.assertEqual(names, {**full, "data": [brand["name"] for brand in full["data"]]})
        self.assertEqual((names["limit"], names["total"]), (100, 111))
        self.assertNotIn("品牌0", names["data"])
        self.user = None
        self.assertEqual((await self.client.get(url, params={"names_only": True})).status_code, 401)

    async def preview(self, rows, params):
        content = ("cas_number,name,specification\n" + rows).encode()
        return await self.client.post("/api/inventory/import/preview", params=params,
                                      files={"file": ("fixture.csv", content, "text/csv")})

    async def test_import_opt_in_keeps_all_rows_and_idempotent_replay(self):
        rows = "".join(f"64-17-5,样品{i},5ml\n" for i in range(55))
        original = (await self.preview(rows, {})).json()
        self.assertEqual(len(original["preview_items"]), 55)
        params = {"detail_limit": 50}
        limited = (await self.preview(rows, params)).json()
        self.assertEqual(limited["valid_rows"], 55)
        self.assertEqual(limited["preview_items"], original["preview_items"][:50])
        url = "/api/inventory/import/confirm"
        body = {"preview_token": limited["preview_token"]}
        headers = {"Idempotency-Key": f"{int(time.time() * 1000):012x}_{'d' * 32}"}
        first = await self.client.post(url, params=params, json=body, headers=headers)
        replay = await self.client.post(url, params=params, json=body, headers=headers)
        self.assertEqual(first.status_code, 200)
        self.assertEqual(first.content, replay.content)
        self.assertEqual(first.json()["created"], 55)
        self.assertIsNone(first.json()["preview_items"])
        with Session(self.engine) as db:
            self.assertEqual(len(db.exec(select(Inventory)).all()), 55)
        old = await self.client.post(url, json={"preview_token": original["preview_token"]})
        self.assertEqual(old.json()["preview_items"], original["preview_items"])

    async def test_partial_preview_still_validates_every_row_and_rejects_invalid_limits(self):
        rows = "64-17-5,示例,5ml\n" * 3 + "64-17-5,,5ml\n" * 6
        limited = (await self.preview(rows, {"detail_limit": 2})).json()
        self.assertFalse(limited["success"])
        self.assertIsNone(limited["preview_token"])
        self.assertEqual((limited["valid_rows"], limited["errors_count"], limited["total_rows"]), (3, 6, 9))
        self.assertEqual([e["row"] for e in limited["errors"]], [5, 6])
        self.assertEqual(len(limited["preview_items"]), 2)
        self.assertEqual((await self.preview(rows, {"detail_limit": -1})).status_code, 422)
        with Session(self.engine) as db:
            self.assertFalse(db.exec(select(Inventory)).all())


class StreamTransferTests(unittest.IsolatedAsyncioTestCase):
    async def test_replay_matches_live_projection_and_full_stream(self):
        manager = object.__new__(SSEManager)
        manager._initialized = False
        manager.__init__()
        manager.start_listener = AsyncMock()
        self.enterContext(patch.object(events, "sse_manager", manager))
        user = (SimpleNamespace(id=1), SimpleNamespace(id=2, token_hash="fixture"))
        streams = []
        for extra in (b"", b"&view=summary"):
            request = Request({"type": "http", "headers": [], "query_string":
                               b'rooms=inventory&last_seq_by_room={"inventory":1}' + extra})
            streams.append((await events.sse_events(request, user)).client)
        for seq in range(2, 52):
            event = {"event": "inventory.created", "room": "inventory", "seq": seq, "seq_source": "redis",
                     "origin": "a", "actor_client_id": "b", "change_id": "change",
                     "data": {"item": {"id": seq, "name": "样品 A", "notes": "a: b, c"}}}
            self.assertEqual(await manager._push_local("inventory", event["event"], event), 2)
        for client in streams:
            replay = await manager.collect_replay_messages(client)
            self.assertEqual(len(replay), 50)
            for seq, text in enumerate(replay, 2):
                self.assertEqual(text, client.queue.get_nowait())
                payload = json.loads(text.split("data: ", 1)[1])
                expected = {} if client.summary_only else {"item": {**event["data"]["item"], "id": seq}}
                self.assertEqual(payload, {**event, "seq": seq, "data": expected})
            await manager.unsubscribe(client)
        self.assertEqual(manager.client_count, 0)

    def test_redis_json_is_compact_and_lossless(self):
        redis = Mock()
        redis.publish.return_value = 1
        event = {"name": "空 格, : ", "data": [1.234567890123, False, None, "\n"]}
        with patch("app.services.sse_redis.get_redis", return_value=redis):
            self.assertEqual(RedisPubSub.publish("fixture", event), 1)
        payload = redis.publish.call_args.args[1]
        self.assertEqual(json.loads(payload), event)
        self.assertLess(len(payload), len(json.dumps(event, ensure_ascii=False)))
