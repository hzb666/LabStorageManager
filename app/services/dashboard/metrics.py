"""Dashboard counters and recent-window metrics."""
from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy import and_, case, func, or_
from sqlmodel import Session, select

from app.core.constants import OVERDUE_BORROW_DAYS
from app.core.time_utils import get_display_day_age_cutoff
from app.models.common_shelf import CommonShelf
from app.models.consumable_order import ConsumableOrder, ConsumableOrderStatus
from app.models.inventory import Inventory, InventoryStatus
from app.models.reagent_order import ReagentOrder, ReagentOrderStatus
from app.services.dashboard.common import (
    LONG_PENDING_DAYS,
    LONG_UNARRIVED_APPROVED_DAYS,
    PENDING_STOCKIN_ALERT_DAYS,
    TODO_PENDING_ALERT_DAYS,
    _count_model_rows,
    _inventory_stock_alert_clause,
)


def _active_reagent_order_clause(cutoff):
    return or_(
        ReagentOrder.status.in_([ReagentOrderStatus.PENDING, ReagentOrderStatus.APPROVED]),
        and_(
            ReagentOrder.status == ReagentOrderStatus.REJECTED,
            ReagentOrder.updated_at >= cutoff,
        ),
    )


def _active_consumable_order_clause(cutoff):
    return or_(
        ConsumableOrder.status.in_(
            [ConsumableOrderStatus.PENDING, ConsumableOrderStatus.APPROVED]
        ),
        and_(
            ConsumableOrder.status == ConsumableOrderStatus.REJECTED,
            ConsumableOrder.updated_at >= cutoff,
        ),
    )


def _count_stock_in_activity(db: Session, cutoff: datetime | None) -> int:
    conditions = (Inventory.created_at >= cutoff,) if cutoff is not None else ()
    inventory_count = _count_model_rows(
        db,
        Inventory,
        *conditions,
    )
    conditions = (CommonShelf.created_at >= cutoff,) if cutoff is not None else ()
    common_shelf_count = _count_model_rows(
        db,
        CommonShelf,
        *conditions,
    )
    return inventory_count + common_shelf_count


def _sum_case(condition) -> Any:
    return func.coalesce(func.sum(case((condition, 1), else_=0)), 0)


def _aggregate_admin_reagent_metrics(
    db: Session,
    *,
    cutoff: datetime,
    yesterday_cutoff: datetime,
    now: datetime,
) -> dict[str, int | float]:
    """Compute all admin reagent-order counters and recent window metrics in one scan."""
    todo_cutoff = get_display_day_age_cutoff(TODO_PENDING_ALERT_DAYS, now)
    long_pending_cutoff = get_display_day_age_cutoff(LONG_PENDING_DAYS, now)
    long_unarrived_cutoff = get_display_day_age_cutoff(LONG_UNARRIVED_APPROVED_DAYS, now)
    row = db.exec(
        select(
            _sum_case(ReagentOrder.status == ReagentOrderStatus.PENDING),
            _sum_case(ReagentOrder.status == ReagentOrderStatus.APPROVED),
            _sum_case(_active_reagent_order_clause(cutoff)),
            _sum_case(ReagentOrder.created_at >= yesterday_cutoff),
            _sum_case(
                and_(
                    ReagentOrder.status.in_([ReagentOrderStatus.ARRIVED, ReagentOrderStatus.STOCKED]),
                    ReagentOrder.updated_at >= yesterday_cutoff,
                )
            ),
            _sum_case(
                and_(
                    ReagentOrder.status == ReagentOrderStatus.ARRIVED,
                    ReagentOrder.updated_at >= cutoff,
                )
            ),
            _sum_case(ReagentOrder.created_at >= cutoff),
            func.coalesce(
                func.sum(
                    case(
                        (ReagentOrder.created_at >= cutoff, ReagentOrder.quantity * ReagentOrder.price),
                        else_=0,
                    )
                ),
                0,
            ),
            _sum_case(
                and_(
                    ReagentOrder.status == ReagentOrderStatus.PENDING,
                    ReagentOrder.updated_at < todo_cutoff,
                )
            ),
            _sum_case(
                and_(
                    ReagentOrder.status == ReagentOrderStatus.PENDING,
                    ReagentOrder.updated_at < long_pending_cutoff,
                )
            ),
            _sum_case(
                and_(
                    ReagentOrder.status == ReagentOrderStatus.APPROVED,
                    ReagentOrder.updated_at < long_unarrived_cutoff,
                )
            ),
        ).select_from(ReagentOrder)
    ).one()
    return {
        "pending_reagent_count": int(row[0] or 0),
        "approved_reagent_count": int(row[1] or 0),
        "reagent_order_count": int(row[2] or 0),
        "reagent_order_delta": int(row[3] or 0) - int(row[4] or 0),
        "recent_arrival_count": int(row[5] or 0),
        "recent_reagent_order_count": int(row[6] or 0),
        "order_total_value": float(row[7] or 0),
        "pending_reagent_overdue_count": int(row[8] or 0),
        "long_pending_reagent_order_count": int(row[9] or 0),
        "long_unarrived_approved_reagent_count": int(row[10] or 0),
    }


def _aggregate_admin_consumable_metrics(
    db: Session,
    *,
    cutoff: datetime,
    yesterday_cutoff: datetime,
    now: datetime,
) -> dict[str, int]:
    """Compute all admin consumable-order counters and recent window metrics in one scan."""
    todo_cutoff = get_display_day_age_cutoff(TODO_PENDING_ALERT_DAYS, now)
    long_pending_cutoff = get_display_day_age_cutoff(LONG_PENDING_DAYS, now)
    long_unarrived_cutoff = get_display_day_age_cutoff(LONG_UNARRIVED_APPROVED_DAYS, now)
    row = db.exec(
        select(
            _sum_case(ConsumableOrder.status == ConsumableOrderStatus.PENDING),
            _sum_case(_active_consumable_order_clause(cutoff)),
            _sum_case(ConsumableOrder.created_at >= yesterday_cutoff),
            _sum_case(
                and_(
                    ConsumableOrder.status == ConsumableOrderStatus.COMPLETED,
                    ConsumableOrder.updated_at >= yesterday_cutoff,
                )
            ),
            _sum_case(ConsumableOrder.created_at >= cutoff),
            _sum_case(
                and_(
                    ConsumableOrder.status == ConsumableOrderStatus.PENDING,
                    ConsumableOrder.updated_at < todo_cutoff,
                )
            ),
            _sum_case(
                and_(
                    ConsumableOrder.status == ConsumableOrderStatus.PENDING,
                    ConsumableOrder.updated_at < long_pending_cutoff,
                )
            ),
            _sum_case(
                and_(
                    ConsumableOrder.status == ConsumableOrderStatus.APPROVED,
                    ConsumableOrder.updated_at < long_unarrived_cutoff,
                )
            ),
        ).select_from(ConsumableOrder)
    ).one()
    return {
        "pending_consumable_count": int(row[0] or 0),
        "consumable_order_count": int(row[1] or 0),
        "consumable_order_delta": int(row[2] or 0) - int(row[3] or 0),
        "recent_consumable_order_count": int(row[4] or 0),
        "pending_consumable_overdue_count": int(row[5] or 0),
        "long_pending_consumable_order_count": int(row[6] or 0),
        "long_unconfirmed_approved_consumable_count": int(row[7] or 0),
    }


def _aggregate_admin_inventory_metrics(
    db: Session,
    *,
    cutoff: datetime,
    yesterday_cutoff: datetime,
    now: datetime,
) -> dict[str, int]:
    """Compute all admin inventory counters in one scan."""
    borrow_cutoff = get_display_day_age_cutoff(OVERDUE_BORROW_DAYS, now)
    stockin_cutoff = get_display_day_age_cutoff(PENDING_STOCKIN_ALERT_DAYS, now)
    pending_stockin_cond = and_(
        Inventory.storage_location.is_(None),
        Inventory.temporary_keeper_id.is_not(None),
    )
    stock_alert_cond = _inventory_stock_alert_clause()
    row = db.exec(
        select(
            _sum_case(Inventory.status == InventoryStatus.BORROWED),
            _sum_case(pending_stockin_cond),
            _sum_case(
                and_(
                    Inventory.status == InventoryStatus.BORROWED,
                    Inventory.updated_at >= yesterday_cutoff,
                )
            ),
            _sum_case(and_(pending_stockin_cond, Inventory.created_at >= yesterday_cutoff)),
            _sum_case(Inventory.created_at >= cutoff),
            _sum_case(
                and_(
                    Inventory.status == InventoryStatus.BORROWED,
                    Inventory.updated_at < borrow_cutoff,
                )
            ),
            _sum_case(and_(pending_stockin_cond, Inventory.created_at < stockin_cutoff)),
            _sum_case(stock_alert_cond),
        ).select_from(Inventory)
    ).one()
    return {
        "borrowed_inventory_count": int(row[0] or 0),
        "pending_stockin_count": int(row[1] or 0),
        "borrowed_since": int(row[2] or 0),
        "pending_stockin_created_since": int(row[3] or 0),
        "recent_inventory_count": int(row[4] or 0),
        "overdue_borrow_count": int(row[5] or 0),
        "pending_stockin_overdue_count": int(row[6] or 0),
        "inventory_stock_alert_count": int(row[7] or 0),
    }


def _build_recent_window_stats(
    db: Session,
    *,
    cutoff: datetime | None,
    window_days: int,
    is_all_time: bool = False,
) -> dict[str, Any]:
    if cutoff is None:
        reagent_row = db.exec(
            select(
                _sum_case(ReagentOrder.status == ReagentOrderStatus.ARRIVED),
                func.count(ReagentOrder.id),
                func.coalesce(func.sum(ReagentOrder.quantity * ReagentOrder.price), 0),
            ).select_from(ReagentOrder)
        ).one()
    else:
        reagent_row = db.exec(
            select(
                _sum_case(
                    and_(
                        ReagentOrder.status == ReagentOrderStatus.ARRIVED,
                        ReagentOrder.updated_at >= cutoff,
                    )
                ),
                _sum_case(ReagentOrder.created_at >= cutoff),
                func.coalesce(
                    func.sum(
                        case(
                            (ReagentOrder.created_at >= cutoff, ReagentOrder.quantity * ReagentOrder.price),
                            else_=0,
                        )
                    ),
                    0,
                ),
            ).select_from(ReagentOrder)
        ).one()
    consumable_conditions = (ConsumableOrder.created_at >= cutoff,) if cutoff is not None else ()

    return {
        "recent_window_days": window_days,
        "is_all_time": is_all_time,
        "recent_arrival_count": int(reagent_row[0] or 0),
        "recent_reagent_order_count": int(reagent_row[1] or 0),
        "recent_consumable_order_count": _count_model_rows(
            db,
            ConsumableOrder,
            *consumable_conditions,
        ),
        "stock_in_activity_count": _count_stock_in_activity(db, cutoff),
        "order_total_value": float(reagent_row[2] or 0),
    }


def _count_todo_items(db: Session) -> int:
    return _count_model_rows(
        db,
        ReagentOrder,
        ReagentOrder.status == ReagentOrderStatus.PENDING,
    ) + _count_model_rows(
        db,
        ConsumableOrder,
        ConsumableOrder.status == ConsumableOrderStatus.PENDING,
    )

def _count_overdue_borrows(db: Session, now: datetime) -> int:
    cutoff = get_display_day_age_cutoff(OVERDUE_BORROW_DAYS, now)
    return _count_model_rows(
        db,
        Inventory,
        Inventory.status == InventoryStatus.BORROWED,
        Inventory.updated_at < cutoff,
    )


def _count_long_pending_reagent_orders(db: Session, now: datetime) -> int:
    cutoff = get_display_day_age_cutoff(LONG_PENDING_DAYS, now)
    return _count_model_rows(
        db,
        ReagentOrder,
        ReagentOrder.status == ReagentOrderStatus.PENDING,
        ReagentOrder.updated_at < cutoff,
    )


def _count_long_pending_consumable_orders(db: Session, now: datetime) -> int:
    cutoff = get_display_day_age_cutoff(LONG_PENDING_DAYS, now)
    return _count_model_rows(
        db,
        ConsumableOrder,
        ConsumableOrder.status == ConsumableOrderStatus.PENDING,
        ConsumableOrder.updated_at < cutoff,
    )


def _count_pending_stockins_overdue(db: Session, now: datetime) -> int:
    cutoff = get_display_day_age_cutoff(PENDING_STOCKIN_ALERT_DAYS, now)
    return _count_model_rows(
        db,
        Inventory,
        Inventory.storage_location.is_(None),
        Inventory.temporary_keeper_id.is_not(None),
        Inventory.created_at < cutoff,
    )


def _count_long_unarrived_approved_reagent_orders(db: Session, now: datetime) -> int:
    cutoff = get_display_day_age_cutoff(LONG_UNARRIVED_APPROVED_DAYS, now)
    return _count_model_rows(
        db,
        ReagentOrder,
        ReagentOrder.status == ReagentOrderStatus.APPROVED,
        ReagentOrder.updated_at < cutoff,
    )


def _count_long_unconfirmed_approved_consumable_orders(
    db: Session,
    now: datetime,
) -> int:
    cutoff = get_display_day_age_cutoff(LONG_UNARRIVED_APPROVED_DAYS, now)
    return _count_model_rows(
        db,
        ConsumableOrder,
        ConsumableOrder.status == ConsumableOrderStatus.APPROVED,
        ConsumableOrder.updated_at < cutoff,
    )


def _count_risk_items(db: Session, now: datetime) -> int:
    return (
        _count_long_pending_reagent_orders(db, now)
        + _count_long_pending_consumable_orders(db, now)
        + _count_long_unarrived_approved_reagent_orders(db, now)
        + _count_long_unconfirmed_approved_consumable_orders(db, now)
        + _count_pending_stockins_overdue(db, now)
        + _count_overdue_borrows(db, now)
    )
