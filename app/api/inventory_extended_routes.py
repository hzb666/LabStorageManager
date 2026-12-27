# 从 inventory.py 拆出的扩展库存路由，用于降低模块维护复杂度。
import logging
import os
import tempfile
from datetime import datetime
from pathlib import Path
from typing import Annotated, Any

from fastapi import (
    APIRouter,
    BackgroundTasks,
    Depends,
    File,
    HTTPException,
    Query,
    Request,
    UploadFile,
    status,
)
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, ConfigDict, Field
from sqlmodel import Session, func, select
from sqlmodel import delete as sql_delete
from sqlmodel import update as sql_update

from app.api.dashboard_snapshot import DashboardSnapshotResponse
from app.core.auth import NonPublicUser, get_current_user, require_admin, require_non_public
from app.core.constants import (
    IMPORT_UPLOAD_RATE_LIMIT,
    IMPORT_UPLOAD_RATE_LIMIT_WINDOW_SECONDS,
    LOW_STOCK_PERCENT,
    OVERDUE_BORROW_DAYS,
    TEMPLATE_DOWNLOAD_RATE_LIMIT,
    TEMPLATE_DOWNLOAD_RATE_LIMIT_SCOPE,
    TEMPLATE_DOWNLOAD_WINDOW_SECONDS,
    SSEEventType,
    SSERoom,
)
from app.core.db_compat import exec_delete_returning_first
from app.core.db_execution import serialized_db_endpoint
from app.core.request_utils import get_client_ip, get_request_is_cli, get_sse_client_id
from app.core.time_utils import get_utc_now, is_display_day_age_at_least, utc_iso_str
from app.database import DBSession, get_db
from app.models.inventory import (
    BorrowLog,
    Inventory,
    InventoryBorrowRequest,
    InventoryBorrowReturn,
    InventoryResponse,
    InventoryStatus,
    ManualInventoryCreate,
)
from app.models.reagent_order import ReagentOrder, ReagentOrderStatus
from app.models.user import User, UserRole
from app.search_completion_db import (
    INVENTORY_COMPLETION_ENDPOINT,
    mark_entity_completion_index_stale,
)
from app.services.api_utils import clear_cache_by_prefix, empty_to_none, serialize_inventory_items
from app.services.cas_utils import is_special_cas_value, normalize_cas
from app.services.excel_service import ALLOWED_EXTENSIONS, validate_uploaded_file
from app.services.export_rate_limit import EXPORT_SCOPE_INVENTORY, enforce_export_rate_limit
from app.services.inventory_creation import create_manual_inventory_items
from app.services.inventory_import_preview_sessions import (
    cleanup_expired_inventory_import_preview_artifacts,
    consume_inventory_import_preview_session,
    create_inventory_import_preview_session,
    discard_inventory_import_preview_session,
    get_inventory_import_preview_dir,
)
from app.services.inventory_operation_logger import (
    SOURCE_MANUAL_ADD,
    log_inventory_delete,
    log_inventory_export_operation,
    log_inventory_update,
    log_stock_in,
)
from app.services.inventory_queries import (
    get_regular_inventory_by_id,
    regular_inventory_query,
)
from app.services.inventory_state_guards import ensure_inventory_editable
from app.services.inventory_status import (
    BORROWABLE_INVENTORY_STATUSES,
    derive_inventory_quantity_status,
)
from app.services.log_timeline_projection import project_borrow_log
from app.services.order_operation_logger import log_reagent_order_update
from app.services.pinyin_utils import compute_pinyin_fields
from app.services.rate_limit import enforce_rate_limit
from app.services.search_completion_entity_index import (
    delete_inventory_entity_completions,
    run_completion_index_update,
    sync_inventory_entity_completions,
)
from app.services.shelf_utils import normalize_storage_location
from app.services.spec_utils import SpecificationError, format_specification, parse_specification
from app.services.sse_manager import sse_manager
from app.services.structure_cache_tasks import enqueue_structure_cache_resolution
from app.services.user_utils import batch_get_user_names
from app.services.xlsx_export import export_inventory_xlsx

INVENTORY_NOT_FOUND = "Inventory item not found"
CONSUMED_INVENTORY_NOT_IN_STOCK_FORBIDDEN_DETAIL = (
    "Consumed inventory cannot be marked as not found"
)
ACTUAL_BORROWER_NOTE_PREFIX = "actual_borrower_id:"
PENDING_STOCKIN_OVERDUE_DAYS = 7
logger = logging.getLogger(__name__)


def _clear_inventory_cache(
    search_cache: dict[str, tuple[Any, datetime]],
    prefix: str,
    *,
    items: Inventory | list[Inventory] | None = None,
    is_delete: bool = False,
) -> None:
    clear_cache_by_prefix(search_cache, prefix=prefix)

    def update_completion_index() -> None:
        if items is None:
            mark_entity_completion_index_stale(INVENTORY_COMPLETION_ENDPOINT)
        elif isinstance(items, list):
            for item in items:
                sync_inventory_entity_completions(item)
        elif is_delete:
            delete_inventory_entity_completions(items.id)
        else:
            sync_inventory_entity_completions(items)

    run_completion_index_update(
        update_completion_index,
        context="inventory_extended",
        endpoint=INVENTORY_COMPLETION_ENDPOINT,
    )


def _is_overdue_borrow(updated_at: datetime | None, now: datetime) -> bool:
    return is_display_day_age_at_least(updated_at, OVERDUE_BORROW_DAYS, now)


def _is_overdue_pending_stockin(created_at: datetime | None, now: datetime) -> bool:
    return is_display_day_age_at_least(created_at, PENDING_STOCKIN_OVERDUE_DAYS, now)


def _get_import_upload_suffix(file: UploadFile) -> str:
    suffix = Path(file.filename or "").suffix.lower()
    if suffix not in ALLOWED_EXTENSIONS:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid file type. Only .xlsx, .xls, .csv are allowed",
        )
    return suffix


def _save_import_upload(file: UploadFile) -> str:
    suffix = _get_import_upload_suffix(file)
    with tempfile.NamedTemporaryFile(
        delete=False,
        suffix=suffix,
        dir=get_inventory_import_preview_dir(),
    ) as tmp_file:
        tmp_file.write(file.file.read())
        return tmp_file.name


class InventoryImportQuery(BaseModel):
    # 库存导入接口查询参数，收口路由签名并保持参数语义。

    default_storage_location: str | None = None
    default_is_hazardous: bool = False
    detail_limit: int | None = Field(default=None, ge=0)


class InventoryImportConfirmBody(BaseModel):
    preview_token: str


class PendingStockInRequest(BaseModel):
    # 单条暂存项补全入库请求体，支持手动和订单来源的暂存库存。
    model_config = ConfigDict(extra="forbid")

    name: str = Field(max_length=200)
    english_name: str | None = Field(default=None, max_length=200)
    alias: str | None = Field(default=None, max_length=200)
    category: str | None = Field(default=None, max_length=100)
    brand: str = Field(max_length=100)
    purity: str | None = Field(default=None, max_length=20)
    specification: str = Field(max_length=100)
    is_hazardous: bool = False
    notes: str | None = Field(default=None, max_length=500)
    storage_location: str = Field(max_length=200)
    remaining_quantity: float | None = None


def _compute_remaining_percent(remaining: float | None, initial: float | None) -> float | None:
    if initial is None or initial <= 0:
        return None
    if remaining is None:
        return None
    return remaining / initial


def _get_by_id(db: Session, inventory_id: int) -> Inventory | None:
    return get_regular_inventory_by_id(db, inventory_id)


def _encode_actual_borrower_notes(actual_borrower_id: int | None) -> str | None:
    if actual_borrower_id is None:
        return None
    return f"{ACTUAL_BORROWER_NOTE_PREFIX}{actual_borrower_id}"


def _parse_actual_borrower_id(notes: str | None) -> int | None:
    if not notes or not notes.startswith(ACTUAL_BORROWER_NOTE_PREFIX):
        return None
    raw_id = notes[len(ACTUAL_BORROWER_NOTE_PREFIX):].strip()
    if not raw_id.isdigit():
        return None
    return int(raw_id)


def _find_by_code(db: Session, code: str) -> Inventory | None:
    statement = regular_inventory_query().where(Inventory.internal_code == code)
    return db.exec(statement).first()


def _serialize_inventory_item(db: Session, item: Inventory) -> dict[str, Any]:
    return serialize_inventory_items(db, [item])[0]


def _ensure_pending_stockin_access(item: Inventory, current_user: User) -> None:
    is_pending = item.storage_location is None and item.temporary_keeper_id is not None
    if not is_pending:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Inventory item is not pending stock-in",
        )
    if current_user.role != UserRole.ADMIN and item.temporary_keeper_id != current_user.id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Only the temporary keeper can stock in pending items",
        )


def _normalize_pending_stockin_payload(
    payload: PendingStockInRequest,
) -> dict[str, Any]:
    update_data = payload.model_dump(exclude_unset=True)
    location = normalize_storage_location(update_data.get("storage_location"))
    if location is None:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="storage_location is required",
        )

    name = update_data.get("name", "").strip()
    if not name:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="name is required")
    brand = update_data.get("brand", "").strip()
    if not brand:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="brand is required")

    try:
        initial_quantity, unit = parse_specification(update_data.pop("specification"))
    except SpecificationError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc

    update_data["name"] = name
    update_data["brand"] = brand
    update_data["storage_location"] = location
    update_data["initial_quantity"] = initial_quantity
    update_data["unit"] = unit
    normalized = empty_to_none(
        update_data,
        ["english_name", "alias", "category", "purity", "notes"],
    )
    for field in ["english_name", "alias", "category", "purity", "notes"]:
        if field in update_data:
            update_data[field] = normalized[field]
    return update_data


def _apply_pending_stockin_update(
    item: Inventory,
    payload: PendingStockInRequest,
) -> None:
    update_data = _normalize_pending_stockin_payload(payload)
    remaining_quantity = update_data.pop("remaining_quantity", None)
    initial_quantity = update_data["initial_quantity"]
    if remaining_quantity is None:
        remaining_quantity = initial_quantity
    if remaining_quantity < 0:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="remaining_quantity cannot be negative",
        )
    if remaining_quantity > initial_quantity:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Remaining quantity cannot exceed initial quantity",
        )

    for field, value in update_data.items():
        setattr(item, field, value)
    item.remaining_quantity = remaining_quantity
    item.remaining_percent = _compute_remaining_percent(remaining_quantity, item.initial_quantity)
    item.temporary_keeper_id = None
    item.status = derive_inventory_quantity_status(remaining_quantity, item.initial_quantity)

    pinyin_fields = compute_pinyin_fields(
        name=item.name,
        category=item.category,
        brand=item.brand,
        storage_location=item.storage_location,
    )
    for field, value in pinyin_fields.items():
        setattr(item, field, value)


def _claim_pending_stockin_item(
    db: Session,
    *,
    inventory_id: int,
    current_user: User,
) -> None:
    claim_statement = (
        sql_update(Inventory)
        .where(Inventory.id == inventory_id)
        .where(Inventory.storage_location.is_(None))
        .where(Inventory.temporary_keeper_id.is_not(None))
        .values(updated_at=get_utc_now())
    )
    if current_user.role != UserRole.ADMIN:
        claim_statement = claim_statement.where(Inventory.temporary_keeper_id == current_user.id)

    result = db.exec(claim_statement)
    if result.rowcount == 0:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Inventory item changed by another request, please refresh and retry",
        )


def _finalize_source_order_if_resolved(
    db: Session,
    *,
    source_order_id: int | None,
    current_user: User,
    is_cli: bool,
) -> ReagentOrder | None:
    if source_order_id is None:
        return None
    order = db.get(ReagentOrder, source_order_id)
    if order is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Order not found")
    if order.status != ReagentOrderStatus.ARRIVED:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Order is not pending stock-in",
        )
    # 条目认领已开启 SQLite 写事务，剩余项检查和订单收口在同一事务内完成。
    db.flush()
    pending_item_id = db.exec(
        select(Inventory.id)
        .where(
            Inventory.source_order_id == order.id,
            Inventory.storage_location.is_(None),
            Inventory.temporary_keeper_id.is_not(None),
        )
        .limit(1)
    ).first()
    if pending_item_id is not None:
        return None

    before_order = ReagentOrder.model_validate(order)
    order.status = ReagentOrderStatus.STOCKED
    log_reagent_order_update(
        db,
        before_order=before_order,
        after_order=order,
        actor_user_id=current_user.id,
        is_cli=is_cli,
    )
    return order


def _publish_resolved_source_order(
    background_tasks: BackgroundTasks,
    db: Session,
    order: ReagentOrder | None,
) -> None:
    if order is None:
        return
    # 延迟导入避免 inventory 与 reagent-orders 路由初始化时形成循环依赖。
    from app.api.reagent_orders import _clear_reagent_order_cache
    from app.api.reagent_orders_workflow import _serialize_reagent_order

    _clear_reagent_order_cache(order, db)
    sse_manager.schedule_broadcast(background_tasks,
        SSERoom.REAGENT_ORDERS,
        SSEEventType.REAGENT_ORDER_UPDATED,
        {"id": order.id, "item": _serialize_reagent_order(order, db)},
    )


def _register_cas_and_export_routes(router: APIRouter) -> None:
    @router.get("/cas/{cas_number}", dependencies=[Depends(get_current_user)])
    def check_cas_inventory(cas_number: str, db: DBSession):
        normalized_cas = normalize_cas(cas_number)

        if is_special_cas_value(normalized_cas):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Biological reagents do not support CAS query",
            )

        statement = regular_inventory_query().where(
            Inventory.cas_number == normalized_cas,
            Inventory.status != InventoryStatus.CONSUMED,
        ).order_by(Inventory.created_at.desc())

        items = db.exec(statement).all()
        borrowed_user_ids = {
            item.borrower_id
            for item in items
            if item.status == InventoryStatus.BORROWED and item.borrower_id is not None
        }
        users_map = batch_get_user_names(db, borrowed_user_ids)

        total_remaining = sum((item.remaining_quantity or 0) for item in items)
        borrowed_count = sum(1 for item in items if item.status == InventoryStatus.BORROWED)
        in_stock_count = sum(
            1 for item in items if item.status in BORROWABLE_INVENTORY_STATUSES
        )

        return {
            "cas_number": normalized_cas,
            "exists_in_inventory": len(items) > 0,
            "total_remaining": total_remaining,
            "in_stock_count": in_stock_count,
            "borrowed_count": borrowed_count,
            "items": [
                {
                    "id": item.id,
                    "name": item.name,
                    "brand": item.brand,
                    "storage_location": item.storage_location,
                    "remaining_quantity": item.remaining_quantity,
                    "specification": format_specification(item.initial_quantity, item.unit or ""),
                    "unit": item.unit,
                    "status": item.status,
                    "borrower_id": item.borrower_id,
                    "borrower_name": users_map.get(item.borrower_id),
                }
                for item in items
            ],
        }

    @router.get("/cas/{cas_number}/total", dependencies=[Depends(get_current_user)])
    def get_cas_total_quantity(cas_number: str, db: DBSession):
        normalized_cas = normalize_cas(cas_number)

        if is_special_cas_value(normalized_cas):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Biological reagents do not support CAS query",
            )

        statement = select(func.sum(Inventory.remaining_quantity)).where(
            Inventory.cas_number == normalized_cas,
            Inventory.status != InventoryStatus.CONSUMED,
        )

        total = db.exec(statement).first()

        return {
            "cas_number": normalized_cas,
            "total_remaining": total or 0.0,
        }

    @router.get("/code/{internal_code}", response_model=InventoryResponse, dependencies=[Depends(get_current_user)])
    def get_inventory_by_internal_code(internal_code: str, db: DBSession):
        item = _find_by_code(db, internal_code)
        if not item:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=INVENTORY_NOT_FOUND)
        return _serialize_inventory_item(db, item)

    @router.get("/export", dependencies=[Depends(get_current_user)])
    def export_inventory(
        request: Request,
        current_user: Annotated[User, Depends(get_current_user)],
        db: DBSession,
    ):
        enforce_export_rate_limit(current_user.id, EXPORT_SCOPE_INVENTORY)
        from app.services.export_batch import batch_fetch_all

        statement = regular_inventory_query().order_by(Inventory.created_at.desc())
        result = batch_fetch_all(db, statement)

        log_inventory_export_operation(
            db,
            operator_id=current_user.id,
            exported_count=len(result.items),
            is_cli=get_request_is_cli(request),
        )
        db.commit()

        keeper_ids = {item.temporary_keeper_id for item in result.items if item.temporary_keeper_id}
        keeper_names = batch_get_user_names(db, keeper_ids)
        response = export_inventory_xlsx(result.items, temporary_keeper_names=keeper_names)
        result.apply_truncation_headers(response)
        return response


def _register_inventory_status_route(
    router: APIRouter,
    search_cache: dict[str, tuple[Any, Any]],
    list_cache_prefix: str,
) -> None:
    @router.post("/{inventory_id}/toggle-not-in-stock", response_model=InventoryResponse)
    @serialized_db_endpoint
    def toggle_not_in_stock(
        background_tasks: BackgroundTasks,
        inventory_id: int,
        request: Request,
        current_user: Annotated[User, Depends(get_current_user)],
        db: Annotated[Session, Depends(get_db)],
    ):
        item = _get_by_id(db, inventory_id)
        if not item:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=INVENTORY_NOT_FOUND)

        ensure_inventory_editable(item)
        if item.status == InventoryStatus.CONSUMED:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=CONSUMED_INVENTORY_NOT_IN_STOCK_FORBIDDEN_DETAIL,
            )
        before_item = Inventory.model_validate(item)
        target_status = (
            derive_inventory_quantity_status(item.remaining_quantity, item.initial_quantity)
            if item.status == InventoryStatus.NOT_IN_STOCK
            else InventoryStatus.NOT_IN_STOCK
        )
        result = db.exec(
            sql_update(Inventory)
            .where(Inventory.id == inventory_id)
            .where(Inventory.status == item.status)
            .where(
                Inventory.remaining_quantity == item.remaining_quantity
                if item.remaining_quantity is not None
                else Inventory.remaining_quantity.is_(None)
            )
            .where(
                Inventory.initial_quantity == item.initial_quantity
                if item.initial_quantity is not None
                else Inventory.initial_quantity.is_(None)
            )
            .where(Inventory.temporary_keeper_id.is_(None))
            .values(status=target_status, updated_at=get_utc_now())
        )
        if result.rowcount == 0:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Inventory item changed by another request, please refresh and retry",
            )

        db.refresh(item)
        log_inventory_update(
            db,
            before_inventory=before_item,
            after_inventory=item,
            operator_id=current_user.id,
            is_cli=get_request_is_cli(request),
        )
        db.commit()
        db.refresh(item)
        _clear_inventory_cache(search_cache, list_cache_prefix, items=item)

        response = _serialize_inventory_item(db, item)
        sse_manager.schedule_broadcast(background_tasks,
            SSERoom.INVENTORY,
            SSEEventType.INVENTORY_UPDATED,
            {"id": inventory_id, "item": response},
            actor_client_id=get_sse_client_id(request),
        )
        return response


def _register_pending_stockin_route(
    router: APIRouter,
    search_cache: dict[str, tuple[Any, Any]],
    list_cache_prefix: str,
) -> None:
    @router.post("/{inventory_id}/complete-stockin", response_model=InventoryResponse)
    @serialized_db_endpoint
    def complete_pending_stockin(
        background_tasks: BackgroundTasks,
        inventory_id: int,
        payload: PendingStockInRequest,
        request: Request,
        current_user: Annotated[User, Depends(get_current_user)],
        db: Annotated[Session, Depends(get_db)],
    ):
        item = _get_by_id(db, inventory_id)
        if not item:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=INVENTORY_NOT_FOUND)

        _ensure_pending_stockin_access(item, current_user)
        source_order_id = item.source_order_id
        _claim_pending_stockin_item(
            db,
            inventory_id=inventory_id,
            current_user=current_user,
        )
        db.refresh(item)
        before_item = Inventory.model_validate(item)
        _apply_pending_stockin_update(item, payload)
        log_inventory_update(
            db,
            before_inventory=before_item,
            after_inventory=item,
            operator_id=current_user.id,
            is_cli=get_request_is_cli(request),
        )
        resolved_order = _finalize_source_order_if_resolved(
            db,
            source_order_id=source_order_id,
            current_user=current_user,
            is_cli=get_request_is_cli(request),
        )
        db.commit()
        db.refresh(item)

        _clear_inventory_cache(search_cache, list_cache_prefix, items=item)
        serialized_item = _serialize_inventory_item(db, item)
        sse_manager.schedule_broadcast(background_tasks,
            SSERoom.INVENTORY,
            SSEEventType.INVENTORY_UPDATED,
            {"id": item.id, "item": serialized_item},
            actor_client_id=get_sse_client_id(request),
        )
        _publish_resolved_source_order(background_tasks, db, resolved_order)
        return serialized_item

    class DiscardPendingStockinRequest(BaseModel):
        remaining_quantity: float

    @router.delete("/{inventory_id}/discard-pending-stockin")
    @serialized_db_endpoint
    def discard_pending_stockin(
        background_tasks: BackgroundTasks,
        inventory_id: int,
        payload: DiscardPendingStockinRequest,
        request: Request,
        current_user: Annotated[NonPublicUser, Depends(require_non_public)],
        db: Annotated[Session, Depends(get_db)],
    ):
        item = _get_by_id(db, inventory_id)
        if not item:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=INVENTORY_NOT_FOUND)
        if not (item.storage_location is None and item.temporary_keeper_id is not None):
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Inventory item is not pending stock-in",
            )
        if payload.remaining_quantity != 0:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="remaining_quantity must be 0 to discard",
            )
        if current_user.role != UserRole.ADMIN and item.temporary_keeper_id != current_user.id:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Only the temporary keeper can discard pending items",
            )
        deleted_item = exec_delete_returning_first(
            db,
            sql_delete(Inventory).where(Inventory.id == inventory_id),
            Inventory,
        )
        if not deleted_item:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=INVENTORY_NOT_FOUND)
        log_inventory_delete(
            db,
            inventory=deleted_item,
            operator_id=current_user.id,
            is_cli=get_request_is_cli(request),
        )
        db.commit()
        _clear_inventory_cache(search_cache, list_cache_prefix, items=deleted_item)
        sse_manager.schedule_broadcast(background_tasks,
            SSERoom.INVENTORY,
            SSEEventType.INVENTORY_DELETED,
            {"id": inventory_id},
            actor_client_id=get_sse_client_id(request),
        )
        return {"detail": "ok"}


def _register_manual_and_dashboard_routes(
    router: APIRouter,
    search_cache: dict[str, tuple[Any, Any]],
    list_cache_prefix: str,
) -> None:
    _register_pending_stockin_route(router, search_cache, list_cache_prefix)

    @router.post("/manual-add", response_model=dict)
    @serialized_db_endpoint
    def manual_add_inventory(
        item_data: ManualInventoryCreate,
        request: Request,
        background_tasks: BackgroundTasks,
        current_user: NonPublicUser,
        db: Annotated[Session, Depends(get_db)],
    ):
        created_items = create_manual_inventory_items(
            db,
            item_data,
            created_by_id=current_user.id,
        )
        for item in created_items:
            log_stock_in(
                db,
                inventory=item,
                operator_id=current_user.id,
                source=SOURCE_MANUAL_ADD,
                is_cli=get_request_is_cli(request),
            )
        db.commit()
        for item in created_items:
            db.refresh(item)

        _clear_inventory_cache(search_cache, list_cache_prefix, items=created_items)
        serialized_items = serialize_inventory_items(db, created_items)
        actor_client_id = get_sse_client_id(request)
        for ci, serialized_item in zip(created_items, serialized_items):
            sse_manager.schedule_broadcast(background_tasks,
                SSERoom.INVENTORY,
                SSEEventType.INVENTORY_CREATED,
                {"id": ci.id, "item": serialized_item},
                actor_client_id=actor_client_id,
            )
        if created_items:
            enqueue_structure_cache_resolution(
                background_tasks,
                created_items[0].cas_number,
                reason="inventory.manual_add",
            )

        return {
            "message": "Manual stock-in successful",
            "items_created": len(created_items),
            "item_ids": [item.id for item in created_items],
        }

    @router.get("/dashboard/my-borrows", response_class=DashboardSnapshotResponse)
    def get_my_borrows(
        current_user: Annotated[User, Depends(get_current_user)],
        db: Annotated[Session, Depends(get_db)],
    ):
        statement = regular_inventory_query().where(
            Inventory.status == InventoryStatus.BORROWED,
            Inventory.borrower_id == current_user.id,
        ).order_by(Inventory.updated_at.desc())

        items = db.exec(statement).all()
        now = get_utc_now()

        inventory_ids = [item.id for item in items]
        latest_logs_by_inventory: dict[int, BorrowLog] = {}
        actual_borrower_ids: set[int] = set()

        if inventory_ids:
            borrow_logs = db.exec(
                select(BorrowLog)
                .where(
                    BorrowLog.inventory_id.in_(inventory_ids),
                    BorrowLog.return_time.is_(None),
                )
                .order_by(BorrowLog.borrow_time.desc())
            ).all()

            for log in borrow_logs:
                if log.inventory_id in latest_logs_by_inventory:
                    continue
                latest_logs_by_inventory[log.inventory_id] = log
                actual_borrower_id = _parse_actual_borrower_id(log.notes)
                if actual_borrower_id:
                    actual_borrower_ids.add(actual_borrower_id)

        users_map = batch_get_user_names(db, actual_borrower_ids)

        return {
            "data": [
                {
                    "inventory_id": item.id,
                    "name": item.name,
                    "cas_number": item.cas_number,
                    "storage_location": item.storage_location,
                    "initial_quantity": item.initial_quantity,
                    "specification": format_specification(item.initial_quantity, item.unit),
                    "remaining_quantity": item.remaining_quantity,
                    "unit": item.unit,
                    "notes": item.notes,
                    "borrow_time": utc_iso_str(item.updated_at),
                    "borrower_name": (
                        users_map.get(
                            _parse_actual_borrower_id(latest_logs_by_inventory[item.id].notes)
                        )
                        if item.id in latest_logs_by_inventory
                        else None
                    ) or current_user.full_name,
                    "borrow_days": (now - item.updated_at).days if item.updated_at else 0,
                    "is_overdue": _is_overdue_borrow(item.updated_at, now),
                }
                for item in items
            ],
            "total": len(items),
            "overdue_count": sum(
                1 for item in items if _is_overdue_borrow(item.updated_at, now)
            ),
        }

    @router.get(
        "/dashboard/admin/borrows", dependencies=[Depends(require_admin)],
        response_class=DashboardSnapshotResponse,
    )
    def get_admin_borrows(db: Annotated[Session, Depends(get_db)]):
        statement = regular_inventory_query().where(
            Inventory.status == InventoryStatus.BORROWED,
        ).order_by(Inventory.updated_at.desc())

        items = db.exec(statement).all()
        now = get_utc_now()
        borrower_ids = {item.borrower_id for item in items if item.borrower_id}
        users_map = batch_get_user_names(db, borrower_ids)

        return {
            "data": [
                {
                    "inventory_id": item.id,
                    "name": item.name,
                    "cas_number": item.cas_number,
                    "storage_location": item.storage_location,
                    "initial_quantity": item.initial_quantity,
                    "specification": format_specification(item.initial_quantity, item.unit),
                    "remaining_quantity": item.remaining_quantity,
                    "unit": item.unit,
                    "notes": item.notes,
                    "borrow_time": utc_iso_str(item.updated_at),
                    "borrower_id": item.borrower_id,
                    "borrower_name": users_map.get(item.borrower_id),
                    "borrow_days": (now - item.updated_at).days if item.updated_at else 0,
                    "is_overdue": _is_overdue_borrow(item.updated_at, now),
                }
                for item in items
            ],
            "total": len(items),
            "overdue_count": sum(
                1 for item in items if _is_overdue_borrow(item.updated_at, now)
            ),
        }

    @router.get("/dashboard/pending-stockin", response_class=DashboardSnapshotResponse)
    def get_pending_stockin(
        current_user: Annotated[User, Depends(get_current_user)],
        db: Annotated[Session, Depends(get_db)],
    ):
        statement = regular_inventory_query().where(
            Inventory.storage_location.is_(None),
            Inventory.temporary_keeper_id == current_user.id,
        ).order_by(Inventory.created_at.desc())

        items = db.exec(statement).all()
        now = get_utc_now()

        return {
            "data": [
                {
                    "inventory_id": item.id,
                    "order_id": item.source_order_id,
                    "name": item.name,
                    "cas_number": item.cas_number,
                    "english_name": item.english_name,
                    "alias": item.alias,
                    "category": item.category,
                    "brand": item.brand,
                    "purity": item.purity,
                    "specification": format_specification(item.initial_quantity, item.unit),
                    "initial_quantity": item.initial_quantity,
                    "remaining_quantity": item.remaining_quantity,
                    "unit": item.unit,
                    "is_hazardous": item.is_hazardous,
                    "notes": item.notes,
                    "stockin_time": utc_iso_str(item.created_at),
                    "stockin_days": (now - item.created_at).days if item.created_at else 0,
                    "is_overdue": _is_overdue_pending_stockin(item.created_at, now),
                }
                for item in items
            ],
            "total": len(items),
            "overdue_count": sum(
                1 for item in items if _is_overdue_pending_stockin(item.created_at, now)
            ),
        }

    @router.get(
        "/dashboard/admin/pending-stockin", dependencies=[Depends(require_admin)],
        response_class=DashboardSnapshotResponse,
    )
    def get_admin_pending_stockin(db: Annotated[Session, Depends(get_db)]):
        statement = regular_inventory_query().where(
            Inventory.storage_location.is_(None),
            Inventory.temporary_keeper_id.is_not(None),
        ).order_by(Inventory.created_at.desc())

        items = db.exec(statement).all()
        now = get_utc_now()
        keeper_ids = {item.temporary_keeper_id for item in items if item.temporary_keeper_id}
        users_map = batch_get_user_names(db, keeper_ids)

        return {
            "data": [
                {
                    "inventory_id": item.id,
                    "order_id": item.source_order_id,
                    "name": item.name,
                    "cas_number": item.cas_number,
                    "english_name": item.english_name,
                    "alias": item.alias,
                    "category": item.category,
                    "brand": item.brand,
                    "purity": item.purity,
                    "specification": format_specification(item.initial_quantity, item.unit),
                    "initial_quantity": item.initial_quantity,
                    "remaining_quantity": item.remaining_quantity,
                    "unit": item.unit,
                    "is_hazardous": item.is_hazardous,
                    "notes": item.notes,
                    "temporary_keeper_id": item.temporary_keeper_id,
                    "temporary_keeper_name": users_map.get(item.temporary_keeper_id),
                    "stockin_time": utc_iso_str(item.created_at),
                    "stockin_days": (now - item.created_at).days if item.created_at else 0,
                    "is_overdue": _is_overdue_pending_stockin(item.created_at, now),
                }
                for item in items
            ],
            "total": len(items),
            "overdue_count": sum(
                1 for item in items if _is_overdue_pending_stockin(item.created_at, now)
            ),
        }


def _register_import_routes(
    router: APIRouter,
    search_cache: dict[str, tuple[Any, Any]],
    list_cache_prefix: str,
) -> None:
    def _format_import_response(
        message: str,
        result: dict[str, Any],
        *,
        preview_token: str | None = None,
        detail_limit: int | None = None,
        confirmed: bool = False,
    ) -> dict[str, Any]:
        # 只限制传输的明细。全量验证、入库、错误计数与旧客户端的返回值不变。
        errors = result["errors"]
        items = result.get("preview_items") or []
        item_limit = 0 if confirmed and detail_limit is not None else detail_limit
        return {
            "message": message,
            "success": result["success"],
            "total_rows": result["total_rows"],
            "valid_rows": result.get("valid_rows", 0),
            "created": result["created"],
            "errors_count": len(errors),
            "errors": errors[:detail_limit] or None,
            "preview_items": items[:item_limit] or None,
            "preview_token": preview_token,
        }

    def _enforce_import_upload_rate_limit(request: Request) -> None:
        client_ip = get_client_ip(request)
        enforce_rate_limit(
            scope="import_inventory_upload",
            identifier=client_ip,
            limit=IMPORT_UPLOAD_RATE_LIMIT,
            window_seconds=IMPORT_UPLOAD_RATE_LIMIT_WINDOW_SECONDS,
        )

    @router.get("/import/template")
    def get_import_template(current_user: NonPublicUser):
        # 下载导入模板，CAS 列按文本格式保存。
        from app.services.excel_service import generate_excel_template

        enforce_rate_limit(
            scope=TEMPLATE_DOWNLOAD_RATE_LIMIT_SCOPE,
            identifier=f"user:{current_user.id}",
            limit=TEMPLATE_DOWNLOAD_RATE_LIMIT,
            window_seconds=TEMPLATE_DOWNLOAD_WINDOW_SECONDS,
        )

        excel_content = generate_excel_template()
        filename = "inventory_import_template.xlsx"

        return StreamingResponse(
            iter([excel_content]),
            media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            headers={"Content-Disposition": f"attachment; filename={filename}"},
        )

    @router.post("/import/preview")
    def preview_inventory_import(
        file: Annotated[UploadFile, File(...)],
        request: Request,
        current_user: NonPublicUser,
        db: Annotated[Session, Depends(get_db)],
        query: Annotated[InventoryImportQuery, Depends()],
    ):
        from app.services.excel_service import ExcelImportError, preview_inventory_import_from_excel

        _enforce_import_upload_rate_limit(request)
        validate_uploaded_file(file)
        tmp_file_path = _save_import_upload(file)
        preview_session_owns_file = False

        try:
            result = preview_inventory_import_from_excel(
                db=db,
                file_path=tmp_file_path,
                default_storage_location=query.default_storage_location,
                default_is_hazardous=query.default_is_hazardous,
                user_id=current_user.id,
            )
            preview_token: str | None = None
            if result["success"] and result.get("valid_rows", 0) > 0:
                preview_token = create_inventory_import_preview_session(
                    file_path=tmp_file_path,
                    user_id=current_user.id,
                    default_storage_location=query.default_storage_location,
                    default_is_hazardous=query.default_is_hazardous,
                )
                preview_session_owns_file = True
            return _format_import_response(
                "Preview completed", result, preview_token=preview_token, detail_limit=query.detail_limit,
            )
        except ExcelImportError as exc:
            logger.warning("Inventory import preview rejected: %s", exc)
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=str(exc),
            ) from exc
        except Exception:
            logger.exception("Preview inventory import failed")
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Import preview failed, please check file format",
            )
        finally:
            if not preview_session_owns_file and os.path.exists(tmp_file_path):
                Path(tmp_file_path).unlink(missing_ok=True)

    @router.post("/import/confirm")
    def confirm_inventory_import(
        body: InventoryImportConfirmBody,
        request: Request,
        background_tasks: BackgroundTasks,
        current_user: NonPublicUser,
        db: Annotated[Session, Depends(get_db)],
        detail_limit: Annotated[int | None, Query(ge=0)] = None,
    ):
        from app.services.excel_service import confirm_inventory_import_from_excel

        preview_session = None
        cleanup_expired_inventory_import_preview_artifacts()

        try:
            preview_session = consume_inventory_import_preview_session(
                body.preview_token,
                user_id=current_user.id,
            )
            result = confirm_inventory_import_from_excel(
                db=db,
                file_path=preview_session.file_path,
                default_storage_location=preview_session.default_storage_location,
                default_is_hazardous=preview_session.default_is_hazardous,
                user_id=current_user.id,
                is_cli=get_request_is_cli(request),
            )
            if result["success"] and result["created"] > 0:
                _clear_inventory_cache(search_cache, list_cache_prefix)
                sse_manager.schedule_broadcast(
                    background_tasks,
                    SSERoom.INVENTORY,
                    SSEEventType.INVENTORY_CREATED,
                    {"batch": True, "created": int(result["created"])},
                )
                for cas_number in result.get("created_cas_numbers", []):
                    enqueue_structure_cache_resolution(
                        background_tasks,
                        cas_number,
                        reason="inventory.import",
                    )

            return _format_import_response(
                "Import completed", result, detail_limit=detail_limit, confirmed=True,
            )
        except ValueError as exc:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
        except Exception:
            logger.exception("Confirm inventory import failed")
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Import failed, please check file format")
        finally:
            if preview_session is not None:
                discard_inventory_import_preview_session(
                    body.preview_token,
                    file_path=preview_session.file_path,
                )

# 解析借用人上下文，保证 public 账号借用时的代借人校验语义不变。
def _resolve_borrower_context(
    db: Session,
    *,
    current_user: User,
    borrow_data: InventoryBorrowRequest | None,
) -> tuple[int, int | None]:
    actual_borrower_id: int | None = None
    borrower_id = current_user.id
    if current_user.role != UserRole.PUBLIC:
        return borrower_id, actual_borrower_id

    actual_borrower_id = borrow_data.actual_borrower_id if borrow_data else None
    if not actual_borrower_id:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Public account must select a borrower when borrowing")

    actual_borrower = db.get(User, actual_borrower_id)
    if not actual_borrower or not actual_borrower.is_active or actual_borrower.role == UserRole.PUBLIC:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Please select a valid borrower")
    return actual_borrower_id, actual_borrower_id


RETURN_ZERO_REMAINING_DELETE_REASON = "用完"


# 统一借用数量计算；历史数据可能缺少规格/剩余量，借用时允许先记为未知数量。
def _resolve_borrow_quantity(item: Inventory) -> float:
    borrow_quantity = item.remaining_quantity if item.remaining_quantity is not None else item.initial_quantity
    if borrow_quantity is None:
        return 0
    if borrow_quantity <= 0:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid inventory quantity: cannot borrow item with non-positive quantity",
        )
    return borrow_quantity


def _inventory_has_specification(item: Inventory) -> bool:
    return item.initial_quantity is not None and bool((item.unit or "").strip())


def _apply_return_specification_if_required(
    item: Inventory,
    return_data: InventoryBorrowReturn,
) -> None:
    if _inventory_has_specification(item):
        return

    specification = (return_data.specification or "").strip()
    if not specification:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="specification is required",
        )

    try:
        initial_quantity, unit = parse_specification(specification)
    except SpecificationError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc

    item.initial_quantity = initial_quantity
    item.unit = unit


# 校验归还请求参数与权限，保证原错误语义和顺序一致。
def _validate_return_request(item: Inventory, return_data: InventoryBorrowReturn, current_user: User) -> None:
    if item.status != InventoryStatus.BORROWED:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Item is not borrowed, current status: {item.status}",
        )
    if item.borrower_id != current_user.id and current_user.role != UserRole.ADMIN:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="You are not the borrower of this item")
    if return_data.remaining_quantity is None:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="remaining_quantity is required",
        )
    if return_data.remaining_quantity < 0:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="remaining_quantity must be greater than or equal to 0",
        )
    _apply_return_specification_if_required(item, return_data)
    if item.initial_quantity is not None and return_data.remaining_quantity > item.initial_quantity:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Remaining quantity ({return_data.remaining_quantity}) cannot exceed initial quantity ({item.initial_quantity})",
        )


# 获取当前未归还的最近借用日志，确保归还时日志回写口径一致。
def _get_latest_active_borrow_log(db: Session, inventory_id: int) -> BorrowLog | None:
    return db.exec(
        select(BorrowLog)
        .where(
            BorrowLog.inventory_id == inventory_id,
            BorrowLog.return_time.is_(None),
        )
        .order_by(BorrowLog.borrow_time.desc())
    ).first()


def _normalize_return_notes(notes: str | None) -> str | None:
    normalized = (notes or "").strip()
    return normalized or None


def _append_return_zero_remaining_delete_reason(notes: str | None) -> str:
    normalized = (notes or "").strip()
    if normalized == RETURN_ZERO_REMAINING_DELETE_REASON:
        return normalized
    if not normalized:
        return RETURN_ZERO_REMAINING_DELETE_REASON
    return f"{normalized} {RETURN_ZERO_REMAINING_DELETE_REASON}"


def _ensure_zero_remaining_return(return_data: InventoryBorrowReturn) -> None:
    if return_data.remaining_quantity != 0:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Only zero remaining borrowed inventory can be deleted from the return workflow",
        )


# 应用归还后的库存状态变更，并返回低库存提示文案（若有）。
def _apply_return_to_inventory_item(item: Inventory, return_data: InventoryBorrowReturn) -> str | None:
    item.remaining_quantity = return_data.remaining_quantity
    item.remaining_percent = _compute_remaining_percent(item.remaining_quantity, item.initial_quantity)
    item.last_borrower_id = item.borrower_id
    item.borrower_id = None
    if "notes" in return_data.model_fields_set:
        item.notes = _normalize_return_notes(return_data.notes)

    low_quantity_warning = None
    item.status = derive_inventory_quantity_status(
        return_data.remaining_quantity,
        item.initial_quantity,
    )
    if return_data.remaining_quantity > 0 and item.initial_quantity and item.initial_quantity > 0:
        percentage = (return_data.remaining_quantity / item.initial_quantity) * 100
        if percentage <= (LOW_STOCK_PERCENT * 100):
            low_quantity_warning = f"剩余量仅剩 {percentage:.1f}%，请及时补充"
    return low_quantity_warning


# 注册借用接口，保持并发借用冲突语义和日志写入行为。
def _register_borrow_route(
    router: APIRouter,
    search_cache: dict[str, tuple[Any, Any]],
    list_cache_prefix: str,
) -> None:
    # 借用库存项。
    @router.post("/{inventory_id}/borrow", response_model=InventoryResponse)
    @serialized_db_endpoint
    def borrow_item(
        background_tasks: BackgroundTasks,
        inventory_id: int,
        request: Request,
        current_user: Annotated[User, Depends(get_current_user)],
        db: Annotated[Session, Depends(get_db)],
        borrow_data: InventoryBorrowRequest | None = None,
    ):
        # 借用库存项并写入借用日志。
        item = _get_by_id(db, inventory_id)
        if not item:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=INVENTORY_NOT_FOUND)

        borrower_id, actual_borrower_id = _resolve_borrower_context(
            db,
            current_user=current_user,
            borrow_data=borrow_data,
        )
        borrow_quantity = _resolve_borrow_quantity(item)

        update_statement = (
            sql_update(Inventory)
            .where(Inventory.id == inventory_id)
            .where(Inventory.status.in_(BORROWABLE_INVENTORY_STATUSES))
            .where(Inventory.temporary_keeper_id.is_(None))
            .values(
                status=InventoryStatus.BORROWED,
                borrower_id=borrower_id,
                updated_at=get_utc_now(),
            )
        )

        result = db.exec(update_statement)
        if result.rowcount == 0:
            latest_item = _get_by_id(db, inventory_id)
            if latest_item and latest_item.temporary_keeper_id is not None:
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail="Pending stock-in item cannot be borrowed before stock-in",
                )
            if latest_item and latest_item.status == InventoryStatus.BORROWED:
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail="Item is borrowed by another user, please refresh and retry",
                )
            latest_status = latest_item.status if latest_item else "unknown"
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=f"Cannot borrow, current status: {latest_status}",
            )

        borrow_log = BorrowLog(
            inventory_id=inventory_id,
            borrower_id=borrower_id,
            borrow_time=get_utc_now(),
            quantity_borrowed=borrow_quantity,
            notes=_encode_actual_borrower_notes(actual_borrower_id),
        )
        db.add(borrow_log)
        db.flush([borrow_log])
        project_borrow_log(
            db,
            log=borrow_log,
            inventory=item,
            is_cli=get_request_is_cli(request),
        )
        db.commit()

        db.refresh(item)
        _clear_inventory_cache(search_cache, list_cache_prefix, items=item)

        response = _serialize_inventory_item(db, item)
        sse_manager.schedule_broadcast(background_tasks,
            SSERoom.INVENTORY,
            SSEEventType.INVENTORY_BORROWED,
            {"id": inventory_id, "item": response},
            actor_client_id=get_sse_client_id(request),
        )
        return response


# 注册归还接口，拆分参数校验与状态计算后保持原响应结构。
def _register_return_route(
    router: APIRouter,
    search_cache: dict[str, tuple[Any, Any]],
    list_cache_prefix: str,
) -> None:
    @router.post("/{inventory_id}/return-delete", status_code=status.HTTP_204_NO_CONTENT)
    @serialized_db_endpoint
    def delete_zero_remaining_borrowed_item(
        background_tasks: BackgroundTasks,
        inventory_id: int,
        return_data: InventoryBorrowReturn,
        request: Request,
        current_user: Annotated[User, Depends(get_current_user)],
        db: Annotated[Session, Depends(get_db)],
    ):
        item = _get_by_id(db, inventory_id)
        if not item:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=INVENTORY_NOT_FOUND)

        _validate_return_request(item, return_data, current_user)
        _ensure_zero_remaining_return(return_data)
        if "notes" in return_data.model_fields_set:
            item.notes = _normalize_return_notes(return_data.notes)
        item.notes = _append_return_zero_remaining_delete_reason(item.notes)
        log_inventory_delete(
            db,
            inventory=item,
            operator_id=current_user.id,
            is_cli=get_request_is_cli(request),
        )
        db.delete(item)
        db.commit()
        _clear_inventory_cache(search_cache, list_cache_prefix, items=item, is_delete=True)

        sse_manager.schedule_broadcast(background_tasks,
            SSERoom.INVENTORY,
            SSEEventType.INVENTORY_DELETED,
            {"id": inventory_id},
            actor_client_id=get_sse_client_id(request),
        )

    # 归还库存项。
    @router.post("/{inventory_id}/return", response_model=dict)
    @serialized_db_endpoint
    def return_item(
        background_tasks: BackgroundTasks,
        inventory_id: int,
        return_data: InventoryBorrowReturn,
        request: Request,
        current_user: Annotated[User, Depends(get_current_user)],
        db: Annotated[Session, Depends(get_db)],
    ):
        # 归还库存项并更新状态。
        item = _get_by_id(db, inventory_id)
        if not item:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=INVENTORY_NOT_FOUND)

        _validate_return_request(item, return_data, current_user)
        borrow_log = _get_latest_active_borrow_log(db, inventory_id)
        if borrow_log:
            borrow_log.return_time = get_utc_now()
            borrow_log.quantity_returned = return_data.remaining_quantity

        low_quantity_warning = _apply_return_to_inventory_item(item, return_data)
        if borrow_log:
            project_borrow_log(
                db,
                log=borrow_log,
                inventory=item,
                is_cli=get_request_is_cli(request),
            )
        db.commit()
        db.refresh(item)
        _clear_inventory_cache(search_cache, list_cache_prefix, items=item)
        response = _serialize_inventory_item(db, item)

        sse_manager.schedule_broadcast(background_tasks,
            SSERoom.INVENTORY,
            SSEEventType.INVENTORY_RETURNED,
            {"id": inventory_id, "item": response},
            actor_client_id=get_sse_client_id(request),
        )

        result = dict(response)
        if low_quantity_warning:
            result["warning"] = low_quantity_warning
        return result


# 注册借用历史接口，沿用原权限校验和最近 10 条日志返回逻辑。
def _register_borrow_history_route(router: APIRouter) -> None:
    # 返回借用历史。
    @router.get("/{inventory_id}/borrow-history", dependencies=[Depends(get_current_user)])
    def get_borrow_history(
        inventory_id: int,
        current_user: Annotated[User, Depends(get_current_user)],
        db: Annotated[Session, Depends(get_db)],
    ):
        item = _get_by_id(db, inventory_id)
        if not item:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=INVENTORY_NOT_FOUND)

        if current_user.role != UserRole.ADMIN:
            allowed_user_ids = {
                uid for uid in [item.borrower_id, item.last_borrower_id, item.created_by_id] if uid is not None
            }
            if current_user.id not in allowed_user_ids:
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail="You are not allowed to view this item's borrow history",
                )

        logs = db.exec(
            select(BorrowLog)
            .where(
                BorrowLog.inventory_id == inventory_id,
            )
            .order_by(BorrowLog.borrow_time.desc())
            .limit(10)
        ).all()

        actual_borrower_ids = {
            actual_borrower_id
            for log in logs
            for actual_borrower_id in [_parse_actual_borrower_id(log.notes)]
            if actual_borrower_id
        }
        users_map = batch_get_user_names(db, actual_borrower_ids)

        return {
            "inventory_id": inventory_id,
            "name": item.name,
            "history": [
                {
                    "id": log.id,
                    "borrower_id": log.borrower_id,
                    "borrow_time": utc_iso_str(log.borrow_time),
                    "return_time": utc_iso_str(log.return_time),
                    "quantity_borrowed": log.quantity_borrowed,
                    "quantity_returned": log.quantity_returned,
                    "actual_borrower_id": _parse_actual_borrower_id(log.notes),
                    "actual_borrower_name": users_map.get(_parse_actual_borrower_id(log.notes)),
                }
                for log in logs
            ],
        }


# 汇总借还相关路由注册。
def _register_borrow_return_routes(
    router: APIRouter,
    search_cache: dict[str, tuple[Any, Any]],
    list_cache_prefix: str,
) -> None:
    _register_borrow_route(router, search_cache, list_cache_prefix)
    _register_return_route(router, search_cache, list_cache_prefix)
    _register_borrow_history_route(router)


def register_inventory_extended_routes(
    router: APIRouter,
    search_cache: dict[str, tuple[Any, Any]],
    list_cache_prefix: str,
) -> None:
    _register_cas_and_export_routes(router)
    _register_inventory_status_route(router, search_cache, list_cache_prefix)
    _register_manual_and_dashboard_routes(router, search_cache, list_cache_prefix)
    _register_import_routes(router, search_cache, list_cache_prefix)
    _register_borrow_return_routes(router, search_cache, list_cache_prefix)
