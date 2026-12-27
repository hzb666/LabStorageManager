"""Authenticated user's lightweight dashboard count snapshot."""
from __future__ import annotations

from datetime import datetime

from sqlalchemy import and_, case, func
from sqlmodel import Session, select

from app.core.constants import OVERDUE_BORROW_DAYS
from app.core.time_utils import get_display_day_age_cutoff, get_utc_now
from app.models.consumable_order import ConsumableOrder, ConsumableOrderStatus
from app.models.inventory import Inventory, InventoryStatus
from app.models.reagent_order import ReagentOrder, ReagentOrderStatus
from app.services.dashboard.common import (
    LONG_UNARRIVED_APPROVED_DAYS,
    PENDING_STOCKIN_ALERT_DAYS,
    ShortTTLCache,
    display_day_bucket,
)
from app.services.db_cache_version import can_use_db_cache, get_db_cache_version

_personal_cache = ShortTTLCache(ttl_seconds=10.0, max_items=256)

PERSONAL_REAGENT_ORDER_STATUSES = (
    ReagentOrderStatus.PENDING,
    ReagentOrderStatus.APPROVED,
    ReagentOrderStatus.REJECTED,
)
PERSONAL_CONSUMABLE_ORDER_STATUSES = (
    ConsumableOrderStatus.PENDING,
    ConsumableOrderStatus.APPROVED,
    ConsumableOrderStatus.REJECTED,
)


def _count_reagent_orders(
    db: Session,
    *,
    user_id: int,
    approved_cutoff: datetime,
) -> tuple[int, int]:
    statement = (
        select(
            func.count(ReagentOrder.id),
            func.sum(
                case(
                    (
                        and_(
                            ReagentOrder.status == ReagentOrderStatus.APPROVED,
                            ReagentOrder.updated_at < approved_cutoff,
                        ),
                        1,
                    ),
                    else_=0,
                )
            ),
        )
        .select_from(ReagentOrder)
        .where(
            ReagentOrder.applicant_id == user_id,
            ReagentOrder.status.in_(PERSONAL_REAGENT_ORDER_STATUSES),
        )
    )
    total, overdue = db.exec(statement).one()
    return int(total or 0), int(overdue or 0)


def _count_consumable_orders(
    db: Session,
    *,
    user_id: int,
    approved_cutoff: datetime,
) -> tuple[int, int]:
    statement = (
        select(
            func.count(ConsumableOrder.id),
            func.sum(
                case(
                    (
                        and_(
                            ConsumableOrder.status == ConsumableOrderStatus.APPROVED,
                            ConsumableOrder.updated_at < approved_cutoff,
                        ),
                        1,
                    ),
                    else_=0,
                )
            ),
        )
        .select_from(ConsumableOrder)
        .where(
            ConsumableOrder.applicant_id == user_id,
            ConsumableOrder.status.in_(PERSONAL_CONSUMABLE_ORDER_STATUSES),
        )
    )
    total, overdue = db.exec(statement).one()
    return int(total or 0), int(overdue or 0)


def _count_borrowed_inventory(
    db: Session,
    *,
    user_id: int,
    overdue_cutoff: datetime,
) -> tuple[int, int]:
    statement = (
        select(
            func.count(Inventory.id),
            func.sum(case((Inventory.updated_at < overdue_cutoff, 1), else_=0)),
        )
        .select_from(Inventory)
        .where(
            Inventory.status == InventoryStatus.BORROWED,
            Inventory.borrower_id == user_id,
        )
    )
    total, overdue = db.exec(statement).one()
    return int(total or 0), int(overdue or 0)


def _count_pending_stockin(
    db: Session,
    *,
    user_id: int,
    overdue_cutoff: datetime,
) -> tuple[int, int]:
    statement = (
        select(
            func.count(Inventory.id),
            func.sum(case((Inventory.created_at < overdue_cutoff, 1), else_=0)),
        )
        .select_from(Inventory)
        .where(
            Inventory.storage_location.is_(None),
            Inventory.temporary_keeper_id == user_id,
        )
    )
    total, overdue = db.exec(statement).one()
    return int(total or 0), int(overdue or 0)


def build_personal_dashboard_summary(
    db: Session,
    *,
    user_id: int,
    now: datetime | None = None,
) -> dict[str, int]:
    """Return personal card counts without materializing list rows."""

    current_time = now or get_utc_now()
    cache_key = (
        (user_id, get_db_cache_version(db), display_day_bucket(current_time))
        if now is None and can_use_db_cache(db)
        else None
    )
    if cache_key is not None:
        cached = _personal_cache.get(cache_key)
        if cached is not None:
            return cached

    approved_cutoff = get_display_day_age_cutoff(
        LONG_UNARRIVED_APPROVED_DAYS,
        current_time,
    )
    borrow_cutoff = get_display_day_age_cutoff(OVERDUE_BORROW_DAYS, current_time)
    stockin_cutoff = get_display_day_age_cutoff(
        PENDING_STOCKIN_ALERT_DAYS,
        current_time,
    )
    reagent_count, reagent_overdue_count = _count_reagent_orders(
        db,
        user_id=user_id,
        approved_cutoff=approved_cutoff,
    )
    consumable_count, consumable_overdue_count = _count_consumable_orders(
        db,
        user_id=user_id,
        approved_cutoff=approved_cutoff,
    )
    borrow_count, borrow_overdue_count = _count_borrowed_inventory(
        db,
        user_id=user_id,
        overdue_cutoff=borrow_cutoff,
    )
    stockin_count, stockin_overdue_count = _count_pending_stockin(
        db,
        user_id=user_id,
        overdue_cutoff=stockin_cutoff,
    )

    result = {
        "reagent_count": reagent_count,
        "reagent_arrival_overdue_count": reagent_overdue_count,
        "consumable_count": consumable_count,
        "consumable_receipt_overdue_count": consumable_overdue_count,
        "borrow_count": borrow_count,
        "borrow_overdue_count": borrow_overdue_count,
        "stockin_count": stockin_count,
        "stockin_overdue_count": stockin_overdue_count,
    }
    if cache_key is not None:
        _personal_cache.set(cache_key, result)
    return result
