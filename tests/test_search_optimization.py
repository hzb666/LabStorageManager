"""Search acceptance against real routes and SQLite FTS triggers without external services."""
from __future__ import annotations

import gzip
import unittest
from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from sqlalchemy import event
from sqlmodel import Session

from app import search_completion_db
from app.api import (
    consumable_orders,
    inventory,
    inventory_extended_routes,
    reagent_orders,
    reagent_orders_workflow,
    search_completions,
)
from app.api.list_snapshot import COLUMN_FORMAT, LIST_FORMAT, LIST_SNAPSHOT
from app.db_bootstrap.sqlite_fts import ensure_sqlite_inventory_fts
from app.models.consumable_order import ConsumableOrder
from app.models.inventory import Inventory
from app.models.reagent_order import ReagentOrder, ReagentOrderReason
from tests import test_transfer_contracts

clear_inventory_cache = inventory_extended_routes._clear_inventory_cache


class SearchAcceptance(test_transfer_contracts.WireTests):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        with self.engine.begin() as connection:
            ensure_sqlite_inventory_fts(connection)
        root = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(patch.object(search_completion_db, "COMPLETION_DB_PATH", root / "completion.db"))
        self.enterContext(patch.object(search_completion_db, "LEGACY_DB_PATH", root / "legacy.db"))
        self.enterContext(patch.object(search_completions, "_inline_retry_at", 0.0))
        search_completion_db.init_search_completion_db()
        self.addCleanup(search_completion_db.close_completion_read_connections)
        self.enterContext(patch.object(inventory_extended_routes, "_clear_inventory_cache", clear_inventory_cache))
        # The inventory router captures its cache at registration; scope its contents, not its identity.
        inventory.SEARCH_CACHE.clear()
        self.addCleanup(inventory.SEARCH_CACHE.clear)
        for module in (reagent_orders, consumable_orders):
            module.SEARCH_CACHE.clear()
            self.addCleanup(module.SEARCH_CACHE.clear)
        for module in (inventory, inventory_extended_routes, reagent_orders,
                       consumable_orders, reagent_orders_workflow):
            if hasattr(module, "enqueue_structure_cache_resolution"):
                self.enterContext(patch.object(module, "enqueue_structure_cache_resolution"))
            if module is not inventory and hasattr(module, "buffer_search_log"):
                self.enterContext(patch.object(module, "buffer_search_log"))
        self.enterContext(patch.object(inventory.sse_manager, "schedule_broadcast"))

    async def search_ids(self, route, query, **params):
        response = await self.client.get(f"/api/{route}/", params={"search": query, **params})
        self.assertEqual(response.status_code, 200, response.text)
        payload = response.json()
        self.assertEqual(payload["total"], len(payload["data"]))
        return [row["id"] for row in payload["data"]]

    async def inventory_candidate(self, prefix):
        response = await self.client.get("/api/search-completions/inline", params={
            "endpoint": "/inventory/", "q": prefix, "compact": 1,
        })
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()["completion"]

    async def test_inventory_create_update_delete_search_no_stale_hit(self):
        route = "inventory"
        self.assertEqual(await self.search_ids(route, ""), [])
        self.assertEqual(await self.search_ids(route, "新建试剂"), [])
        self.assertIsNone(await self.inventory_candidate("新建"))
        create = await self.client.post("/api/inventory/manual-add", json={
            "name": "新建试剂", "brand": "原始厂牌", "cas_number": "64-17-5",
            "specification": "50mL", "storage_location": "A柜", "quantity_bottles": 1,
        })
        self.assertEqual(create.status_code, 200, create.text)
        item_id, = create.json()["item_ids"]
        self.assertEqual(await self.search_ids(route, ""), [item_id])
        self.assertEqual(await self.inventory_candidate("新建"), "新建试剂")
        self.assertIsNone(await self.inventory_candidate("新建 "))
        for term in ("新建", "新建试剂", "新建试剂 原始厂牌 A柜", "xjsj", "64-17-5 原始厂牌"):
            self.assertEqual(await self.search_ids(route, term), [item_id], term)
        self.assertEqual(await self.search_ids(route, "新建试剂", hazardous_only=True), [])
        update = await self.client.put(f"/api/inventory/{item_id}", json={
            "name": "更新试剂", "brand": "更新厂牌", "storage_location": "B柜",
            "cas_number": "67-56-1", "is_hazardous": True,
        })
        self.assertEqual(update.status_code, 200, update.text)
        refreshed = await self.client.get("/api/inventory/")
        self.assertEqual(refreshed.json()["data"][0]["name"], "更新试剂")
        self.assertIsNone(await self.inventory_candidate("新建"))
        self.assertEqual(await self.inventory_candidate("更新"), "更新试剂")
        for term in ("新建", "新建试剂", "xjsj", "原始厂牌", "64-17-5", "A柜"):
            self.assertEqual(await self.search_ids(route, term), [], term)
        for term in ("更新", "更新试剂", "更新试剂 更新厂牌 B柜", "67-56-1 更新厂牌"):
            self.assertEqual(await self.search_ids(route, term, hazardous_only=True), [item_id])
        self.assertEqual(await self.search_ids(route, "更新厂牌", cas_filter="64-17-5"), [])
        self.assertEqual(await self.search_ids(route, "更新厂牌", cas_filter="67-56-1"), [item_id])
        with Session(self.engine) as writer:
            item = writer.get(Inventory, item_id)
            item.name = "回滚试剂"
            writer.add(item)
            writer.flush()
            writer.rollback()
        self.assertEqual(await self.search_ids(route, "回滚试剂"), [])
        self.assertEqual(await self.search_ids(route, "更新试剂 更新厂牌"), [item_id])
        delete = await self.client.delete(f"/api/inventory/{item_id}")
        self.assertEqual(delete.status_code, 204, delete.text)
        self.assertEqual(await self.search_ids(route, ""), [])
        self.assertIsNone(await self.inventory_candidate("更新"))
        for term in ("更新", "更新试剂", "更新试剂 更新厂牌", "67-56-1"):
            self.assertEqual(await self.search_ids(route, term), [], term)

    async def test_order_insert_update_delete_groups_and_applicant(self):
        for route, original, modified, old_query, new_query in (
            (
                "reagent-orders",
                {"name": "新增有机试剂", "brand": "旧品牌", "cas_number": "64-17-5",
                 "specification": "50mL", "quantity": 2, "price": 20,
                 "order_reason": ReagentOrderReason.NOT_STOCKED.value},
                {"name": "变更有机试剂", "brand": "新品牌"},
                "新增有机试剂 旧品牌 测试", "变更有机试剂 新品牌 测试",
            ),
            (
                "consumable-orders", {"name": "新增实验耗材", "specification": "规格甲", "quantity": 2},
                {"name": "变更实验耗材", "specification": "规格乙"},
                "新增实验耗材 规格甲 测试", "变更实验耗材 规格乙 测试",
            ),
        ):
            with self.subTest(route=route):
                self.assertEqual(await self.search_ids(route, old_query), [])
                response = await self.client.post(f"/api/{route}/", json=original)
                self.assertEqual(response.status_code, 201, response.text)
                item_id = response.json()["id"]
                self.assertEqual(await self.search_ids(route, old_query), [item_id])
                response = await self.client.put(f"/api/{route}/{item_id}", json=modified)
                self.assertEqual(response.status_code, 200, response.text)
                self.assertEqual(await self.search_ids(route, old_query), [])
                self.assertEqual(await self.search_ids(route, new_query), [item_id])
                self.assertEqual(await self.search_ids(route, modified["name"], search_field="name"), [item_id])
                response = await self.client.delete(f"/api/{route}/{item_id}")
                self.assertEqual(response.status_code, 204, response.text)
                self.assertEqual(await self.search_ids(route, new_query), [])

    async def test_compact_search_round_trips_all_fields_and_invalidates_snapshot(self):
        with Session(self.engine) as db:
            for i in range(60):
                db.add(Inventory(name="完整库存数据", brand="测试厂牌", cas_number="64-17-5",
                                 internal_code=f"A-{i}", notes=f"备注{i}", storage_location="A柜"))
                db.add(ReagentOrder(name="完整试剂数据", cas_number="64-17-5", brand="测试厂牌",
                                    quantity=1, price=18, applicant_id=self.user.id))
                db.add(ConsumableOrder(name="完整耗材数据", specification="试验规格", quantity=1,
                                       applicant_id=self.user.id))
            db.commit()
        for route, model in (("inventory", Inventory), ("reagent-orders", ReagentOrder),
                             ("consumable-orders", ConsumableOrder)):
            with self.subTest(route=route):
                url = f"/api/{route}/"
                params = {"search": "完整", "limit": 50}
                headers = {LIST_FORMAT: COLUMN_FORMAT, LIST_SNAPSHOT: "new"}
                legacy = await self.client.get(url, params=params, headers={LIST_SNAPSHOT: "new"})
                compact = await self.client.get(url, params=params, headers=headers)
                self.assertEqual((legacy.status_code, compact.status_code), (200, 200))
                decoded = compact.json()
                self.assertEqual(decoded.pop("format"), COLUMN_FORMAT)
                columns = decoded.pop("columns")
                decoded["data"] = [dict(zip(columns, row, strict=True)) for row in decoded["data"]]
                self.assertEqual(decoded, legacy.json())
                self.assertLess(len(gzip.compress(compact.content, compresslevel=4)),
                                len(gzip.compress(legacy.content, compresslevel=4)))
                self.assertEqual(compact.headers[LIST_SNAPSHOT], legacy.headers[LIST_SNAPSHOT])
                previous = {**headers, LIST_SNAPSHOT: compact.headers[LIST_SNAPSHOT]}
                same = await self.client.get(url, params=params, headers=previous)
                self.assertEqual((same.status_code, same.content), (204, b""))
                with Session(self.engine) as db:
                    row = db.get(model, decoded["data"][0]["id"])
                    row.notes = "写入后必须重新发送"
                    db.add(row)
                    db.commit()
                changed = await self.client.get(url, params=params, headers=previous)
                self.assertEqual(changed.status_code, 200, changed.text)
                self.assertNotEqual(changed.headers[LIST_SNAPSHOT], previous[LIST_SNAPSHOT])
                one = await self.client.get(url, params={**params, "limit": 1}, headers=headers)
                self.assertNotIn("format", one.json())
        self.user = None
        response = await self.client.get("/api/inventory/", params={"search": "完整"}, headers=headers)
        self.assertEqual(response.status_code, 401)

    async def test_dense_filtered_search_preserves_exact_total_order_and_deep_page(self):
        created_at = datetime.fromisoformat("2025-01-01T10:00:00+00:00")
        with Session(self.engine) as db:
            for i in range(2150):
                db.add(Inventory(
                    id=i + 1, name="高密度库存", cas_number="64-17-5" if i % 2 else "67-56-1",
                    brand="可检索品牌", storage_location="A柜", internal_code=f"DENSE-{i}",
                    created_at=created_at,
                ))
            db.commit()
        params = {"search": "高密度库存", "cas_filter": "64-17-5", "skip": 1050, "limit": 50}
        url = "/api/inventory/"
        result = await self.client.get(url, params=params)
        self.assertEqual(result.status_code, 200, result.text)
        with patch.object(inventory, "_inventory_order_index_base", return_value=None):
            baseline = await self.client.get(url, params=params)
        self.assertEqual(result.json(), baseline.json())
        self.assertEqual(result.json()["total"], 1075)
        self.assertEqual([row["id"] for row in result.json()["data"]], list(range(50, 0, -2)))
        combined = await self.client.get(url, params={**params, "search": "高密度库存 可检索品牌 A柜"})
        self.assertEqual(combined.json(), result.json())

    async def test_search_page_uses_stable_snapshot_and_sees_next_commit(self):
        term = "唯一粉末"
        with Session(self.engine) as db:
            db.add(Inventory(name=term, cas_number="64-17-5", internal_code="ONE"))
            db.commit()
        wrote = False

        def write_between_count_and_page(_conn, _cursor, statement, _params, _context, _many):
            nonlocal wrote
            if wrote or "SELECT count(" not in statement or "FROM inventory" not in statement:
                return
            wrote = True
            with Session(self.engine) as writer:
                writer.add(Inventory(name=term, cas_number="64-17-5", internal_code="NEXT"))
                writer.commit()

        event.listen(self.engine, "after_cursor_execute", write_between_count_and_page)
        try:
            self.assertEqual(await self.search_ids("inventory", term), [1])
        finally:
            event.remove(self.engine, "after_cursor_execute", write_between_count_and_page)
        self.assertTrue(wrote)
        self.assertEqual(set(await self.search_ids("inventory", term)), {1, 2})


if __name__ == "__main__":
    unittest.main()
