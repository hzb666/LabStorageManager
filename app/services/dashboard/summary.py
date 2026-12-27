"""Dashboard summary builders and section dispatchers."""
from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

from sqlmodel import Session, select

from app.core.config import settings
from app.core.time_utils import get_utc_now, utc_iso_str
from app.models.announcement import Announcement
from app.models.common_shelf import CommonShelf
from app.models.consumable_order import ConsumableOrder, ConsumableOrderStatus
from app.models.inventory import BorrowLog, Inventory, InventoryStatus
from app.models.inventory_operation_log import InventoryOperationAction, InventoryOperationLog
from app.models.reagent_order import ReagentOrder, ReagentOrderStatus
from app.models.user import User
from app.services.dashboard.common import (
    ADMIN_SECTION_RECENT_ACTIONS,
    ADMIN_SECTION_RISKS,
    ADMIN_SECTION_TODOS,
    BOARD_SECTION_ACTIONS,
    BOARD_SECTION_ORDERS,
    LIST_LIMIT,
    RECENT_WINDOW_DAYS,
    ShortTTLCache,
    _board_panel_item,
    _build_dashboard_entity,
    _count_model_rows,
    _get_dashboard_section_page,
    display_day_bucket,
)
from app.services.dashboard.items import (
    _build_system_status,
    _build_user_order_overview_items,
    _count_common_shelf_alerts,
    _count_recent_management_actions,
    _count_stock_alert_items,
    _count_user_board_action_items,
    _count_user_board_summary_metrics,
    _count_user_order_overview_items,
    _get_recent_management_actions,
    _get_risk_items,
    _get_stock_alert_items,
    _get_todo_items,
    _get_user_board_action_items,
)
from app.services.dashboard.metrics import (
    _aggregate_admin_consumable_metrics,
    _aggregate_admin_inventory_metrics,
    _aggregate_admin_reagent_metrics,
    _build_recent_window_stats,
    _count_risk_items,
    _count_todo_items,
)
from app.services.db_cache_version import can_use_db_cache, get_db_cache_version
from app.services.spec_utils import format_specification
from app.services.user_utils import batch_get_user_names

_dashboard_summary_cache = ShortTTLCache(ttl_seconds=10.0, max_items=128)


def _get_admin_section_total(
    db: Session,
    section: str,
    now: datetime,
) -> int:
    if section == ADMIN_SECTION_TODOS:
        return _count_todo_items(db)
    if section == ADMIN_SECTION_RISKS:
        return _count_risk_items(db, now)
    if section == ADMIN_SECTION_RECENT_ACTIONS:
        return _count_recent_management_actions(db)
    return _count_stock_alert_items(db)


def _get_admin_section_items(
    db: Session,
    section: str,
    now: datetime,
    *,
    skip: int,
    limit: int,
) -> list[dict[str, Any]]:
    if section == ADMIN_SECTION_TODOS:
        return _get_dashboard_section_page(
            lambda fetch_limit: _get_todo_items(db, now, limit=fetch_limit),
            skip=skip,
            limit=limit,
        )
    if section == ADMIN_SECTION_RISKS:
        return _get_dashboard_section_page(
            lambda fetch_limit: _get_risk_items(db, now, limit=fetch_limit),
            skip=skip,
            limit=limit,
        )
    if section == ADMIN_SECTION_RECENT_ACTIONS:
        return _get_recent_management_actions(db, skip=skip, limit=limit)
    return _get_dashboard_section_page(
        lambda fetch_limit: _get_stock_alert_items(db, limit=fetch_limit),
        skip=skip,
        limit=limit,
    )


def build_dashboard_window_stats(
    db: Session,
    *,
    window_days: int,
    all_time: bool,
) -> dict[str, Any]:
    now = get_utc_now()
    use_cache = can_use_db_cache(db)
    cache_key = (
        ("window_stats", window_days, all_time, get_db_cache_version(db), display_day_bucket(now))
        if use_cache
        else None
    )
    if cache_key is not None:
        cached = _dashboard_summary_cache.get(cache_key)
        if cached is not None:
            return cached
    cutoff = None if all_time else now - timedelta(days=window_days)
    result = {
        "data": _build_recent_window_stats(
            db,
            cutoff=cutoff,
            window_days=window_days,
            is_all_time=all_time,
        )
    }
    if cache_key is not None:
        _dashboard_summary_cache.set(cache_key, result)
    return result


def build_admin_dashboard_summary(db: Session) -> dict[str, Any]:
    now = get_utc_now()
    use_cache = can_use_db_cache(db)
    cache_key = (
        ("admin_summary", get_db_cache_version(db), display_day_bucket(now))
        if use_cache
        else None
    )
    if cache_key is not None:
        cached = _dashboard_summary_cache.get(cache_key)
        if cached is not None:
            return cached

    cutoff = now - timedelta(days=RECENT_WINDOW_DAYS)
    yesterday_cutoff = now - timedelta(days=1)

    reagent_metrics = _aggregate_admin_reagent_metrics(
        db, cutoff=cutoff, yesterday_cutoff=yesterday_cutoff, now=now
    )
    consumable_metrics = _aggregate_admin_consumable_metrics(
        db, cutoff=cutoff, yesterday_cutoff=yesterday_cutoff, now=now
    )
    inventory_metrics = _aggregate_admin_inventory_metrics(
        db, cutoff=cutoff, yesterday_cutoff=yesterday_cutoff, now=now
    )
    returned_borrow_count = _count_model_rows(
        db,
        BorrowLog,
        BorrowLog.return_time.is_not(None),
        BorrowLog.return_time >= yesterday_cutoff,
    )
    completed_stockin_count = _count_model_rows(
        db,
        InventoryOperationLog,
        InventoryOperationLog.action == InventoryOperationAction.STOCK_IN,
        InventoryOperationLog.created_at >= yesterday_cutoff,
    )
    common_shelf_recent_count = _count_model_rows(
        db,
        CommonShelf,
        CommonShelf.created_at >= cutoff,
    )
    common_shelf_alert_count = _count_common_shelf_alerts(db)
    stock_alert_item_count = (
        inventory_metrics["inventory_stock_alert_count"] + common_shelf_alert_count
    )
    risk_item_count = (
        reagent_metrics["long_pending_reagent_order_count"]
        + consumable_metrics["long_pending_consumable_order_count"]
        + reagent_metrics["long_unarrived_approved_reagent_count"]
        + consumable_metrics["long_unconfirmed_approved_consumable_count"]
        + inventory_metrics["pending_stockin_overdue_count"]
        + inventory_metrics["overdue_borrow_count"]
    )
    result = {
        "data": {
            "reagent_order_count": reagent_metrics["reagent_order_count"],
            "consumable_order_count": consumable_metrics["consumable_order_count"],
            "borrowed_inventory_count": inventory_metrics["borrowed_inventory_count"],
            "pending_stockin_count": inventory_metrics["pending_stockin_count"],
            "reagent_order_delta": reagent_metrics["reagent_order_delta"],
            "consumable_order_delta": consumable_metrics["consumable_order_delta"],
            "borrowed_inventory_delta": inventory_metrics["borrowed_since"] - returned_borrow_count,
            "pending_stockin_delta": (
                inventory_metrics["pending_stockin_created_since"] - completed_stockin_count
            ),
            "pending_reagent_count": reagent_metrics["pending_reagent_count"],
            "pending_consumable_count": consumable_metrics["pending_consumable_count"],
            "approved_reagent_count": reagent_metrics["approved_reagent_count"],
            "overdue_borrow_count": inventory_metrics["overdue_borrow_count"],
            "pending_reagent_overdue_count": reagent_metrics["pending_reagent_overdue_count"],
            "pending_consumable_overdue_count": (
                consumable_metrics["pending_consumable_overdue_count"]
            ),
            "pending_stockin_overdue_count": inventory_metrics["pending_stockin_overdue_count"],
            "long_unarrived_approved_reagent_count": (
                reagent_metrics["long_unarrived_approved_reagent_count"]
            ),
            "long_unconfirmed_approved_consumable_count": (
                consumable_metrics["long_unconfirmed_approved_consumable_count"]
            ),
            "common_stock_alert_count": common_shelf_alert_count,
            "recent_window_days": RECENT_WINDOW_DAYS,
            "is_all_time": False,
            "recent_arrival_count": reagent_metrics["recent_arrival_count"],
            "recent_reagent_order_count": reagent_metrics["recent_reagent_order_count"],
            "recent_consumable_order_count": consumable_metrics["recent_consumable_order_count"],
            "stock_in_activity_count": (
                inventory_metrics["recent_inventory_count"] + common_shelf_recent_count
            ),
            "order_total_value": reagent_metrics["order_total_value"],
            "todo_items": _get_todo_items(db, now),
            "risk_items": _get_risk_items(db, now),
            "recent_actions": _get_recent_management_actions(db),
            "stock_alert_items": _get_stock_alert_items(db),
            "item_counts": {
                "todo_items": (
                    reagent_metrics["pending_reagent_count"]
                    + consumable_metrics["pending_consumable_count"]
                ),
                "risk_items": risk_item_count,
                "stock_alert_items": stock_alert_item_count,
                "recent_actions": _count_recent_management_actions(db),
            },
            "system_status": _build_system_status(
                db=db,
                now=now,
            ),
            "system_version": settings.app_version,
            "generated_at": utc_iso_str(now),
        }
    }
    if cache_key is not None:
        _dashboard_summary_cache.set(cache_key, result)
    return result

def _get_recent_completed_consumable_orders(db: Session) -> list[ConsumableOrder]:
    return db.exec(
        select(ConsumableOrder)
        .where(ConsumableOrder.status == ConsumableOrderStatus.COMPLETED)
        .order_by(ConsumableOrder.updated_at.desc())
        .limit(LIST_LIMIT)
    ).all()


def _get_board_recent_items(db: Session) -> list[dict[str, Any]]:
    arrived_orders = db.exec(
        select(ReagentOrder)
        .where(ReagentOrder.status == ReagentOrderStatus.ARRIVED)
        .order_by(ReagentOrder.updated_at.desc())
        .limit(LIST_LIMIT)
    ).all()
    completed_consumable_orders = _get_recent_completed_consumable_orders(db)
    stocked_items = db.exec(
        select(Inventory)
        .where(
            Inventory.source_order_id.is_not(None),
            Inventory.storage_location.is_not(None),
            Inventory.status.in_([InventoryStatus.IN_STOCK, InventoryStatus.RUN_SHORT]),
        )
        .order_by(Inventory.created_at.desc())
        .limit(LIST_LIMIT)
    ).all()
    items = [
        _board_panel_item(
            order.name,
            tab="reagents",
            created_at=order.updated_at,
            label_code="board.recent.reagent_order_arrived",
            entity=_build_dashboard_entity(
                entity_type="reagent_order",
                entity_id=order.id,
                name=order.name,
                preferred_name=order.name,
                preferred_name_source="reagent_order",
                cas_number=order.cas_number,
                specification=format_specification(order.initial_quantity, order.unit) or None,
                quantity=order.quantity,
                unit=order.unit,
            ),
        )
        for order in arrived_orders
    ]
    items.extend(
        _board_panel_item(
            order.name,
            tab="consumables",
            created_at=order.updated_at,
            label_code="board.recent.consumable_order_completed",
            entity=_build_dashboard_entity(
                entity_type="consumable_order",
                entity_id=order.id,
                name=order.name,
                preferred_name=order.name,
                preferred_name_source="consumable_order",
                specification=order.specification or order.unit or None,
                quantity=order.quantity,
                unit=order.unit,
            ),
        )
        for order in completed_consumable_orders
    )
    items.extend(
        _board_panel_item(
            item.name,
            tab="stockin",
            created_at=item.created_at,
            label_code="board.recent.inventory_stocked",
            entity=_build_dashboard_entity(
                entity_type="inventory",
                entity_id=item.id,
                name=item.name,
                preferred_name=item.name,
                preferred_name_source="inventory",
                cas_number=item.cas_number,
                specification=format_specification(item.initial_quantity, item.unit) or None,
                unit=item.unit,
            ),
        )
        for item in stocked_items
    )
    return sorted(items, key=lambda item: item["created_at"] or "", reverse=True)[:LIST_LIMIT]


def _get_board_announcement_items(db: Session) -> list[dict[str, Any]]:
    announcements = db.exec(
        select(Announcement)
        .where(Announcement.is_visible.is_(True))
        .order_by(Announcement.is_pinned.desc(), Announcement.updated_at.desc())
        .limit(LIST_LIMIT)
    ).all()
    creator_ids = {item.created_by for item in announcements if item.created_by}
    users_map = batch_get_user_names(db, creator_ids)
    return [
        _board_panel_item(
            announcement.title,
            impact="置顶" if announcement.is_pinned else "公告",
            severity="medium" if announcement.is_pinned else "success",
            submitter_name=users_map.get(announcement.created_by)
            if announcement.created_by
            else None,
            created_at=announcement.updated_at,
            label_code="board.announcement",
            impact_code="announcement.pinned" if announcement.is_pinned else "announcement.normal",
            entity=_build_dashboard_entity(
                entity_type="announcement",
                entity_id=announcement.id,
                name=announcement.title,
                preferred_name=announcement.title,
                preferred_name_source="announcement",
            ),
        )
        for announcement in announcements
    ]


def _get_board_summary_item_counts(
    db: Session,
    current_user: User,
    now: datetime,
) -> dict[str, int]:
    action_items, order_overview_items = _count_user_board_summary_metrics(
        db, current_user.id, now
    )
    return {
        "action_items": action_items,
        "order_overview_items": order_overview_items,
        "stock_alert_items": _count_stock_alert_items(db),
    }


def _get_empty_board_summary_item_counts() -> dict[str, int]:
    return {
        "action_items": 0,
        "order_overview_items": 0,
        "stock_alert_items": 0,
    }


def _build_public_board_summary_data(db: Session, now: datetime) -> dict[str, Any]:
    use_cache = can_use_db_cache(db)
    cache_key = (
        ("public_board", get_db_cache_version(db), display_day_bucket(now))
        if use_cache
        else None
    )
    if cache_key is not None:
        cached = _dashboard_summary_cache.get(cache_key)
        if cached is not None:
            return cached
    result = {
        "action_items": [],
        "order_overview_items": [],
        "recent_items": [],
        "stock_alert_items": [],
        "announcement_items": _get_board_announcement_items(db),
        "system_status": [],
        "item_counts": _get_empty_board_summary_item_counts(),
        "recent_window_days": RECENT_WINDOW_DAYS,
        "system_version": settings.app_version,
        "generated_at": utc_iso_str(now),
    }
    if cache_key is not None:
        _dashboard_summary_cache.set(cache_key, result)
    return result


def _build_user_board_summary_data(
    db: Session,
    current_user: User,
    now: datetime,
) -> dict[str, Any]:
    use_cache = can_use_db_cache(db)
    cache_key = (
        ("user_board", current_user.id, get_db_cache_version(db), display_day_bucket(now))
        if use_cache
        else None
    )
    if cache_key is not None:
        cached = _dashboard_summary_cache.get(cache_key)
        if cached is not None:
            return cached
    result = {
        "action_items": _get_user_board_action_items(db, current_user, now),
        "order_overview_items": _build_user_order_overview_items(
            db,
            current_user,
        ),
        "recent_items": _get_board_recent_items(db),
        "stock_alert_items": _get_stock_alert_items(db),
        "announcement_items": _get_board_announcement_items(db),
        "system_status": [],
        "item_counts": _get_board_summary_item_counts(db, current_user, now),
        "recent_window_days": RECENT_WINDOW_DAYS,
        "system_version": settings.app_version,
        "generated_at": utc_iso_str(now),
    }
    if cache_key is not None:
        _dashboard_summary_cache.set(cache_key, result)
    return result


def _get_board_section_total(
    db: Session,
    section: str,
    current_user: User,
    now: datetime,
) -> int:
    if section == BOARD_SECTION_ACTIONS:
        return _count_user_board_action_items(db, current_user.id, now)
    if section == BOARD_SECTION_ORDERS:
        return _count_user_order_overview_items(db, current_user.id)
    return _count_stock_alert_items(db)


def _get_board_section_items(
    db: Session,
    section: str,
    current_user: User,
    now: datetime,
    *,
    skip: int,
    limit: int,
) -> list[dict[str, Any]]:
    if section == BOARD_SECTION_ACTIONS:
        return _get_dashboard_section_page(
            lambda fetch_limit: _get_user_board_action_items(
                db,
                current_user,
                now,
                limit=fetch_limit,
            ),
            skip=skip,
            limit=limit,
        )
    if section == BOARD_SECTION_ORDERS:
        return _get_dashboard_section_page(
            lambda fetch_limit: _build_user_order_overview_items(
                db,
                current_user,
                limit=fetch_limit,
            ),
            skip=skip,
            limit=limit,
        )
    return _get_dashboard_section_page(
        lambda fetch_limit: _get_stock_alert_items(db, limit=fetch_limit),
        skip=skip,
        limit=limit,
    )
