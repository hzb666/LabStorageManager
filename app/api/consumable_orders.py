import logging
import time
from collections.abc import Collection
from datetime import datetime, timedelta
from typing import Annotated, Any

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Query, Request, status
from pydantic import BaseModel
from sqlalchemy import and_, or_
from sqlmodel import Session, delete, func, select
from sqlmodel import update as sql_update

from app.api.dashboard_snapshot import DashboardSnapshotResponse
from app.api.mutation_operations import MutationTrackedRoute
from app.core.api_errors import ApiErrorCode, api_error
from app.core.auth import CurrentSession, CurrentUser, get_current_user, require_admin
from app.core.constants import (
    DEFAULT_PAGE_SIZE,
    LIST_CACHE_TTL_SECONDS,
    MAX_PAGE_SIZE,
    SSEEventType,
    SSERoom,
)
from app.core.db_compat import exec_delete_returning_first
from app.core.db_execution import serialized_db_endpoint
from app.core.request_utils import get_request_is_cli, get_sse_client_id
from app.core.time_utils import get_utc_now, utc_iso_str
from app.database import DBSession
from app.models.consumable_order import (
    ConsumableOrder,
    ConsumableOrderCreate,
    ConsumableOrderResponse,
    ConsumableOrderStatus,
    ConsumableOrderUpdate,
)
from app.models.user import User, UserRole
from app.search_completion_db import CONSUMABLE_ORDER_COMPLETION_ENDPOINT
from app.services.api_utils import (
    cache_revision,
    clear_cache_by_prefix,
    empty_to_none,
    get_cached_result,
    normalize_pagination,
    set_cached_result,
)
from app.services.export_rate_limit import EXPORT_SCOPE_CONSUMABLE_ORDERS, enforce_export_rate_limit
from app.services.order_list_search import (
    OrderListSearchConfig,
    apply_order_list_single_field_search,
    build_order_list_all_search_clause,
    build_order_list_fts_state,
    normalize_order_list_search_value,
)
from app.services.order_operation_logger import (
    log_consumable_order_approve,
    log_consumable_order_arrival_complete,
    log_consumable_order_create,
    log_consumable_order_delete,
    log_consumable_order_export,
    log_consumable_order_reject,
    log_consumable_order_update,
)
from app.services.order_status_times import (
    get_consumable_order_status_times,
    get_order_status_time_fields,
)
from app.services.pinyin_utils import compute_pinyin_fields
from app.services.search_completion_entity_index import (
    delete_consumable_order_entity_completions,
    run_completion_index_update,
    sync_consumable_order_entity_completions,
)
from app.services.search_matchers import (
    TextMatchMode,
    build_applicant_id_subquery,
    build_segmented_search_log_meta,
    build_text_same_field_segmented_clause,
    is_all_search_field,
    split_segmented_search_terms,
)
from app.services.search_query_log_service import (
    buffer_search_log,
    build_search_log_filters,
    build_search_log_sort,
)
from app.services.sql_utils import order_with_nulls_last
from app.services.sse_manager import sse_manager
from app.services.user_utils import batch_get_user_names

router = APIRouter(prefix="/consumable-orders", tags=["ConsumableOrders"], route_class=MutationTrackedRoute)
logger = logging.getLogger(__name__)

# ==================== 搜索缓存 ====================
# 简单内存缓存，用于减少重复搜索查询
SEARCH_CACHE: dict[str, tuple[Any, datetime]] = {}
LIST_CACHE_PREFIX = "list:"
ORDER_NOT_FOUND = "Order not found"
DELETE_ORDER_FORBIDDEN_DETAIL = "Only the order applicant or admin can delete this order"
DELETE_ORDER_PUBLIC_FORBIDDEN_DETAIL = "Public account cannot delete orders"
DELETE_APPROVED_ORDER_FORBIDDEN_DETAIL = "Approved or completed consumable orders cannot be deleted"
CONSUMABLE_ORDER_DELETE_LOCKED_STATUSES = frozenset(
    {
        ConsumableOrderStatus.APPROVED,
        ConsumableOrderStatus.COMPLETED,
    }
)
CONSUMABLE_ORDER_REJECTABLE_STATUSES = frozenset(
    {
        ConsumableOrderStatus.PENDING,
        ConsumableOrderStatus.APPROVED,
    }
)
CONSUMABLE_ORDER_APPROVABLE_STATUSES = frozenset(
    {
        ConsumableOrderStatus.PENDING,
        ConsumableOrderStatus.REJECTED,
    }
)
CONSUMABLE_ORDER_EDITABLE_STATUSES = frozenset(
    {ConsumableOrderStatus.PENDING, ConsumableOrderStatus.REJECTED}
)
CONSUMABLE_ORDER_ADMIN_EDITABLE_STATUSES = frozenset(
    {*CONSUMABLE_ORDER_EDITABLE_STATUSES, ConsumableOrderStatus.APPROVED}
)
DASHBOARD_ACTIVE_REJECTED_DAYS = 7
DASHBOARD_CONSUMABLE_STATUSES = (
    ConsumableOrderStatus.PENDING,
    ConsumableOrderStatus.APPROVED,
    ConsumableOrderStatus.REJECTED,
)


def _clear_consumable_order_cache(
    order: ConsumableOrder | None = None,
    db: Session | None = None,
    *,
    is_delete: bool = False,
) -> None:
    clear_cache_by_prefix(SEARCH_CACHE, prefix=LIST_CACHE_PREFIX)
    if order is not None:
        def update_completion_index() -> None:
            if is_delete:
                delete_consumable_order_entity_completions(order.id)
                return
            sync_consumable_order_entity_completions(order, db=db)

        run_completion_index_update(
            update_completion_index,
            context="consumable_order",
            endpoint=CONSUMABLE_ORDER_COMPLETION_ENDPOINT,
        )


APPLICANT_SORT_KEYS = {"applicant", "applicant_name"}
APPLICANT_SEARCH_KEYS = {"applicant", "applicant_name"}
VALID_CONSUMABLE_SORT_FIELDS = {
    "name",
    "name_pinyin",
    "quantity",
    "price",
    "status",
    "created_at",
    "updated_at",
    *APPLICANT_SORT_KEYS,
}
CONSUMABLE_ORDER_SORT_FIELD_MAP = {
    "name": ConsumableOrder.name_pinyin,
    "name_pinyin": ConsumableOrder.name_pinyin,
    "quantity": ConsumableOrder.quantity,
    "price": ConsumableOrder.price,
    "status": ConsumableOrder.status,
    "created_at": ConsumableOrder.created_at,
    "updated_at": ConsumableOrder.updated_at,
}
CONSUMABLE_ORDER_SEARCH_SQL_FIELD_MAP = {
    "name": [
        ConsumableOrder.name,
        ConsumableOrder.name_pinyin,
        ConsumableOrder.name_pinyin_initials,
    ],
    "specification": [ConsumableOrder.specification],
    "created_at": [ConsumableOrder.created_at],
    "communication": [ConsumableOrder.communication],
}
CONSUMABLE_ORDER_SEGMENTED_SEARCH_FIELD_GROUPS = {
    "name": CONSUMABLE_ORDER_SEARCH_SQL_FIELD_MAP["name"],
    "specification": CONSUMABLE_ORDER_SEARCH_SQL_FIELD_MAP["specification"],
    "communication": CONSUMABLE_ORDER_SEARCH_SQL_FIELD_MAP["communication"],
}
CONSUMABLE_ORDER_SEARCH_FTS_FIELD_MAP = {
    "name": ["name", "name_pinyin", "name_pinyin_initials"],
    "specification": ["specification"],
    "communication": ["communication"],
}
CONSUMABLE_ORDER_SEARCH_CONFIG = OrderListSearchConfig(
    id_column=ConsumableOrder.id,
    applicant_id_column=ConsumableOrder.applicant_id,
    created_at_column=ConsumableOrder.created_at,
    sql_field_map=CONSUMABLE_ORDER_SEARCH_SQL_FIELD_MAP,
    fts_field_map=CONSUMABLE_ORDER_SEARCH_FTS_FIELD_MAP,
    applicant_search_keys=frozenset(APPLICANT_SEARCH_KEYS),
    cas_search_keys=frozenset(),
)


class ConsumableOrderListQuery(BaseModel):
    # 定义耗材订单列表查询参数，保持 API 查询契约并收口路由签名。

    skip: int = 0
    limit: int = min(DEFAULT_PAGE_SIZE, MAX_PAGE_SIZE)
    status_filter: ConsumableOrderStatus | None = None
    search: str | None = Query(default=None, max_length=100)
    search_field: str | None = None
    fuzzy: bool = False
    match_mode: TextMatchMode = TextMatchMode.CONTAINS
    sort_by: str | None = None
    sort_order: str | None = "desc"


def _consumable_status_value(value: ConsumableOrderStatus) -> str:
    return value.value if hasattr(value, "value") else str(value)


def _claim_consumable_order_status_transition(
    db: Session,
    *,
    order_id: int,
    expected_status: ConsumableOrderStatus,
    target_status: ConsumableOrderStatus,
) -> None:
    _claim_consumable_order_status_transition_from(
        db,
        order_id=order_id,
        expected_statuses=(expected_status,),
        target_status=target_status,
    )


def _claim_consumable_order_status_transition_from(
    db: Session,
    *,
    order_id: int,
    expected_statuses: Collection[ConsumableOrderStatus],
    target_status: ConsumableOrderStatus,
) -> None:
    expected_status_values = tuple(expected_statuses)
    if not expected_status_values:
        raise ValueError("expected_statuses cannot be empty")
    status_clause = (
        ConsumableOrder.status == expected_status_values[0]
        if len(expected_status_values) == 1
        else ConsumableOrder.status.in_(expected_status_values)
    )
    result = db.exec(
        sql_update(ConsumableOrder)
        .where(ConsumableOrder.id == order_id)
        .where(status_clause)
        .values(status=target_status, updated_at=get_utc_now())
    )
    if result.rowcount != 0:
        return

    latest_status = db.exec(select(ConsumableOrder.status).where(ConsumableOrder.id == order_id)).first()
    if latest_status is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=ORDER_NOT_FOUND)
    raise HTTPException(
        status_code=status.HTTP_409_CONFLICT,
        detail=(
            "Order status already changed to "
            f"{_consumable_status_value(latest_status)}, please refresh and retry"
        ),
    )


def _delete_consumable_order_with_permission(
    db: Session,
    *,
    order_id: int,
    current_user: CurrentUser,
) -> ConsumableOrder:
    # 原子删除消除先查后删竞争；未删到时再区分 404/403。
    if current_user.role == UserRole.PUBLIC:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=DELETE_ORDER_PUBLIC_FORBIDDEN_DETAIL,
        )

    delete_stmt = (
        delete(ConsumableOrder)
        .where(ConsumableOrder.id == order_id)
        .where(~ConsumableOrder.status.in_(CONSUMABLE_ORDER_DELETE_LOCKED_STATUSES))
    )
    if current_user.role != UserRole.ADMIN:
        delete_stmt = delete_stmt.where(ConsumableOrder.applicant_id == current_user.id)
    deleted_item = exec_delete_returning_first(db, delete_stmt, ConsumableOrder)
    if deleted_item is not None:
        return deleted_item

    existing_order = get_consumable_order_by_id(db, order_id)
    if existing_order is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=ORDER_NOT_FOUND)
    if existing_order.applicant_id != current_user.id and current_user.role != UserRole.ADMIN:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=DELETE_ORDER_FORBIDDEN_DETAIL,
        )
    _ensure_consumable_order_deletable(existing_order)
    raise HTTPException(
        status_code=status.HTTP_403_FORBIDDEN,
        detail=DELETE_ORDER_FORBIDDEN_DETAIL,
    )


def _ensure_consumable_order_deletable(order: ConsumableOrder) -> None:
    if order.status in CONSUMABLE_ORDER_DELETE_LOCKED_STATUSES:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=DELETE_APPROVED_ORDER_FORBIDDEN_DETAIL,
        )


def _ensure_consumable_order_rejectable(order: ConsumableOrder) -> None:
    if order.status not in CONSUMABLE_ORDER_REJECTABLE_STATUSES:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Cannot reject order with status: {order.status}",
        )


def _serialize_consumable_order(order: ConsumableOrder, db: Session) -> dict[str, Any]:
    users_map = batch_get_user_names(db, {order.applicant_id} if order.applicant_id else set())
    status_times = get_consumable_order_status_times(db, [order])
    return {
        **ConsumableOrderResponse.model_validate(order).model_dump(mode="json"),
        **get_order_status_time_fields(status_times, order),
        "applicant_name": users_map.get(order.applicant_id, ""),
    }


def get_consumable_order_by_id(db: Session, order_id: int) -> ConsumableOrder | None:
    # 按 ID 获取耗材订单。
    return db.get(ConsumableOrder, order_id)


def _apply_consumable_order_search_term(
    base,
    *,
    search_value: str,
    search_field: str | None,
    fuzzy: bool,
    match_mode: TextMatchMode,
    unique_binds: bool = False,
):
    applicant_id_subquery = build_applicant_id_subquery(
        search_value,
        fuzzy=fuzzy,
        match_mode=match_mode,
        unique_binds=unique_binds,
    )

    fts_state = build_order_list_fts_state(
        config=CONSUMABLE_ORDER_SEARCH_CONFIG,
        fts_table="consumable_order_fts",
        search_value=search_value,
        search_field=search_field,
        fuzzy=fuzzy,
        match_mode=match_mode,
        allow_fts=True,
        logger=logger,
        log_label="Consumable order",
        unique_binds=unique_binds,
    )

    if search_field and search_field != "all":
        single_field_filtered, matched = apply_order_list_single_field_search(
            base,
            config=CONSUMABLE_ORDER_SEARCH_CONFIG,
            search_field=search_field,
            search_value=search_value,
            fuzzy=fuzzy,
            match_mode=match_mode,
            applicant_id_subquery=applicant_id_subquery,
            fts_clause=fts_state.fts_clause,
        )
        if matched:
            return single_field_filtered

    all_search_clause = build_order_list_all_search_clause(
        config=CONSUMABLE_ORDER_SEARCH_CONFIG,
        search_value=search_value,
        fuzzy=fuzzy,
        match_mode=match_mode,
        applicant_id_subquery=applicant_id_subquery,
        fts_rowid_subquery=fts_state.fts_rowid_subquery,
    )

    if all_search_clause is None:
        return base

    return base.where(all_search_clause)


def _apply_consumable_order_filters(
    base,
    status_filter: ConsumableOrderStatus | None,
    search: str | None,
    search_field: str | None,
    fuzzy: bool,
    match_mode: TextMatchMode,
    segmented_terms: list[str] | None = None,
):
    if status_filter:
        base = base.where(ConsumableOrder.status == status_filter)

    terms = (
        segmented_terms
        if segmented_terms is not None
        else _get_consumable_order_segmented_terms(search, search_field, match_mode)
    )
    if terms:
        return _apply_consumable_order_segmented_search(
            base,
            search_field=search_field,
            terms=terms,
            fuzzy=fuzzy,
            match_mode=match_mode,
        )

    search_value = normalize_order_list_search_value(search, fuzzy=fuzzy)
    if not search_value:
        return base
    return _apply_consumable_order_search_term(
        base,
        search_value=search_value,
        search_field=search_field,
        fuzzy=fuzzy,
        match_mode=match_mode,
    )


def _get_consumable_order_segmented_terms(
    search: str | None,
    search_field: str | None,
    match_mode: TextMatchMode,
) -> list[str]:
    disabled = (
        search_field is not None
        and search_field != "all"
        and search_field not in CONSUMABLE_ORDER_SEGMENTED_SEARCH_FIELD_GROUPS
    )
    return split_segmented_search_terms(search, match_mode=match_mode, disabled=disabled)


def _get_consumable_order_segmented_field_groups(search_field: str | None):
    if search_field and search_field != "all":
        fields = CONSUMABLE_ORDER_SEGMENTED_SEARCH_FIELD_GROUPS.get(search_field)
        return [fields] if fields else []
    return list(CONSUMABLE_ORDER_SEGMENTED_SEARCH_FIELD_GROUPS.values())


def _apply_consumable_order_segmented_search(
    base,
    *,
    search_field: str | None,
    terms: list[str],
    fuzzy: bool,
    match_mode: TextMatchMode,
):
    if is_all_search_field(search_field):
        for term in terms:
            value = normalize_order_list_search_value(term, fuzzy=fuzzy)
            if not value:
                continue
            base = _apply_consumable_order_search_term(
                base, search_value=value, search_field=None,
                fuzzy=fuzzy, match_mode=match_mode,
                unique_binds=True,
            )
        return base

    field_groups = _get_consumable_order_segmented_field_groups(search_field)
    if not field_groups:
        return base
    return base.where(
        build_text_same_field_segmented_clause(
            field_groups,
            terms,
            fuzzy=fuzzy,
            match_mode=match_mode,
        )
    )


@router.post("/", response_model=ConsumableOrderResponse, status_code=status.HTTP_201_CREATED)
@serialized_db_endpoint
def create_consumable_order(
    background_tasks: BackgroundTasks,
    order: ConsumableOrderCreate,
    request: Request,
    current_user: CurrentUser,
    db: DBSession,
):
    # 创建耗材订单。
    if current_user.role == UserRole.PUBLIC:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Public account cannot create orders")

    # 处理可选字段：空字符串和纯空格转为 None
    optional_string_fields = ["english_name", "product_number", "unit", "communication", "notes"]
    normalized = empty_to_none(order.model_dump(), optional_string_fields)

    pinyin_fields = compute_pinyin_fields(name=normalized.get("name", order.name))

    db_order = ConsumableOrder(
        name=normalized.get("name", order.name),
        english_name=normalized.get("english_name"),
        product_number=normalized.get("product_number"),
        specification=order.specification,
        unit=normalized.get("unit"),
        quantity=order.quantity,
        price=order.price,
        communication=normalized.get("communication"),
        notes=normalized.get("notes"),
        applicant_id=current_user.id,
        **pinyin_fields,
    )

    db.add(db_order)
    db.flush()
    log_consumable_order_create(
        db,
        order=db_order,
        actor_user_id=current_user.id,
        is_cli=get_request_is_cli(request),
    )
    db.commit()
    db.refresh(db_order)
    _clear_consumable_order_cache(db_order, db)
    sse_manager.schedule_broadcast(background_tasks,
        SSERoom.CONSUMABLE_ORDERS,
        SSEEventType.CONSUMABLE_ORDER_CREATED,
        {"id": db_order.id, "item": _serialize_consumable_order(db_order, db)},
    )

    return db_order


@router.get("/")
def list_consumable_orders(
    request: Request,
    db: DBSession,
    query: Annotated[ConsumableOrderListQuery, Depends()],
    current_session: CurrentSession,
):
    # 按查询参数返回耗材订单列表，保持分页/搜索/排序行为兼容。

    _current_user, session = current_session
    started = time.perf_counter()
    skip, limit = normalize_pagination(query.skip, query.limit)
    status_filter = query.status_filter
    search = query.search
    search_field = query.search_field
    fuzzy = query.fuzzy
    match_mode = query.match_mode
    sort_by = query.sort_by
    sort_order = query.sort_order

    if sort_by and sort_by not in VALID_CONSUMABLE_SORT_FIELDS:
        raise api_error(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid sort field",
            code=ApiErrorCode.INVALID_SORT_FIELD,
        )

    try:
        segmented_terms = _get_consumable_order_segmented_terms(search, search_field, match_mode)
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc

    # 生成缓存key（包含所有搜索参数，包括分页和排序）
    cache_key = (
        f"{LIST_CACHE_PREFIX}{skip}:{limit}:{search or ''}:{status_filter or ''}:"
        f"{search_field or ''}:{fuzzy}:{match_mode.value}:{sort_by or ''}:{sort_order or ''}"
    )

    # 尝试从缓存获取（仅当是第一页且无搜索条件时）
    is_first_page = skip == 0
    has_search = bool(search or status_filter or sort_by)
    should_use_cache = is_first_page and not has_search

    if should_use_cache:
        revision = cache_revision(SEARCH_CACHE)
        cached = get_cached_result(
            SEARCH_CACHE,
            cache_key,
            now=get_utc_now,
            ttl_seconds=LIST_CACHE_TTL_SECONDS,
        )
        if cached is not None:
            return {
                **cached,
                "skip": skip,
                "limit": limit,
            }

    base = select(ConsumableOrder)

    # 排序处理
    # 处理申请人排序（需要 JOIN User 表）
    use_applicant_join = sort_by in APPLICANT_SORT_KEYS

    if use_applicant_join:
        # 需要 JOIN User 表来按申请人姓名拼音排序
        from sqlmodel import join as sqljoin

        # 重新构建 base 查询，包含 JOIN
        base = select(ConsumableOrder).select_from(
            sqljoin(ConsumableOrder, User, ConsumableOrder.applicant_id == User.id)
        )
        base = _apply_consumable_order_filters(
            base,
            status_filter,
            search,
            search_field,
            fuzzy,
            match_mode,
            segmented_terms,
        )

        order_column = func.coalesce(User.full_name_pinyin, User.full_name)
    else:
        base = _apply_consumable_order_filters(
            base,
            status_filter,
            search,
            search_field,
            fuzzy,
            match_mode,
            segmented_terms,
        )
        order_column = CONSUMABLE_ORDER_SORT_FIELD_MAP.get(sort_by, ConsumableOrder.created_at)

    # 单 WAL 快照保证 COUNT、分页与关联读取看到同一提交视图。
    connection = db.connection()
    if not connection.connection.driver_connection.in_transaction:
        connection.exec_driver_sql("BEGIN")

    total = db.exec(select(func.count()).select_from(base.subquery())).one()

    order_direction = sort_order.lower() if sort_order else "desc"

    if sort_by == "created_at":
        order_expr = (
            (ConsumableOrder.created_at.asc(),)
            if order_direction == "asc"
            else (ConsumableOrder.created_at.desc(),)
        )
    else:
        order_expr = order_with_nulls_last(order_column, order_direction)

    stable_order = (
        (ConsumableOrder.id.desc(),)
        if sort_by == "created_at"
        else (ConsumableOrder.created_at.desc(), ConsumableOrder.id.desc())
    )

    if limit > 0 and skip < total:
        orders = db.exec(base.order_by(*order_expr, *stable_order).offset(skip).limit(limit)).all()
    else:
        orders = []

    # 补充申请人姓名。
    if orders:
        applicant_ids = {o.applicant_id for o in orders if o.applicant_id}
        users_map = batch_get_user_names(db, applicant_ids)
        status_times = get_consumable_order_status_times(db, orders)
        data_rows = []
        for o in orders:
            status_val = o.status
            row = {
                "id": o.id,
                "name": o.name,
                "english_name": o.english_name,
                "product_number": o.product_number,
                "specification": o.specification,
                "unit": o.unit,
                "quantity": o.quantity,
                "price": o.price,
                "communication": o.communication,
                "notes": o.notes,
                "applicant_id": o.applicant_id,
                "status": status_val.value if hasattr(status_val, "value") else status_val,
                "created_at": utc_iso_str(o.created_at),
                "updated_at": utc_iso_str(o.updated_at),
                "approved_at": None,
                "rejected_at": None,
                "completed_at": None,
            }
            row.update(get_order_status_time_fields(status_times, o))
            row["applicant_name"] = users_map.get(o.applicant_id, "")
            data_rows.append(row)
    else:
        data_rows = []

    result = {
        "data": data_rows,
        "total": total,
        "skip": skip,
        "limit": limit,
    }
    include_search_options = bool(search and len(search.strip()) >= 2)

    # 缓存查询结果（仅当是第一页且无搜索条件时）
    if should_use_cache:
        cache_data = {
            "data": result["data"],
            "total": result["total"],
        }
        set_cached_result(SEARCH_CACHE, cache_key, cache_data, now=get_utc_now, revision=revision)

    buffer_search_log(
        user_id=session.user_id,
        session_id=session.id or 0,
        source="cli" if get_request_is_cli(request) else "web",
        endpoint="/consumable-orders/",
        client_slot="cli" if get_request_is_cli(request) else (get_sse_client_id(request) or "web"),
        raw_query=search,
        filters=build_search_log_filters(
            search_field=search_field if include_search_options else None,
            fuzzy=fuzzy if include_search_options else False,
            match_mode=match_mode if include_search_options else None,
            extra_filters={
                "status_filter": status_filter,
                **build_segmented_search_log_meta(
                    segmented_terms,
                    same_field=not is_all_search_field(search_field),
                    enabled=bool(segmented_terms),
                ),
            },
        ),
        has_effective_filter=bool(status_filter),
        sort=build_search_log_sort(sort_by=sort_by, sort_order=sort_order),
        result_count=total,
        latency_ms=max(0, int((time.perf_counter() - started) * 1000)),
    )
    return result


# 导出接口。

@router.get("/export", dependencies=[Depends(require_admin)])
def export_consumable_orders(
    request: Request,
    db: DBSession,
    current_user: CurrentUser,
):
    enforce_export_rate_limit(current_user.id, EXPORT_SCOPE_CONSUMABLE_ORDERS)
    from app.services.export_batch import batch_fetch_all
    from app.services.xlsx_export import export_consumable_orders_xlsx

    statement = select(ConsumableOrder).order_by(ConsumableOrder.created_at.desc())
    result = batch_fetch_all(db, statement)

    all_applicant_ids = {o.applicant_id for o in result.items if o.applicant_id}
    all_users_map = batch_get_user_names(db, all_applicant_ids) if all_applicant_ids else {}

    response = export_consumable_orders_xlsx(result.items, all_users_map)
    result.apply_truncation_headers(response)
    log_consumable_order_export(
        db,
        exported_count=len(result.items),
        actor_user_id=current_user.id,
        is_cli=get_request_is_cli(request),
    )
    db.commit()
    return response


@router.get("/{order_id}", response_model=ConsumableOrderResponse, dependencies=[Depends(get_current_user)])
def get_consumable_order(
    order_id: int,
    db: DBSession,
):
    # 按 ID 获取耗材订单。
    order = get_consumable_order_by_id(db, order_id)
    if not order:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=ORDER_NOT_FOUND
        )
    return _serialize_consumable_order(order, db)


@router.put("/{order_id}", response_model=ConsumableOrderResponse)
@serialized_db_endpoint
def update_consumable_order(
    background_tasks: BackgroundTasks,
    order_id: int,
    order_update: ConsumableOrderUpdate,
    request: Request,
    db: DBSession,
    current_user: CurrentUser,
):
    # 更新耗材订单信息。
    order = get_consumable_order_by_id(db, order_id)
    if not order:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=ORDER_NOT_FOUND
        )

    # 检查权限：只有订购人和管理员可以更新
    if current_user.role == UserRole.PUBLIC:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Public account cannot edit orders"
        )
    if order.applicant_id != current_user.id and current_user.role != UserRole.ADMIN:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Only the order applicant or admin can update this order"
        )

    editable_statuses = (
        CONSUMABLE_ORDER_ADMIN_EDITABLE_STATUSES
        if current_user.role == UserRole.ADMIN
        else CONSUMABLE_ORDER_EDITABLE_STATUSES
    )
    if order.status not in editable_statuses:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Only pending, rejected, or admin-approved orders can be edited"
        )

    before_order = ConsumableOrder.model_validate(order)
    update_data = order_update.model_dump(exclude_unset=True)
    if "status" in update_data:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Status must be changed via workflow endpoints",
        )

    optional_string_fields = [
        "english_name", "product_number", "unit", "communication", "notes",
    ]
    normalized_strings = empty_to_none(update_data, optional_string_fields)
    for field in optional_string_fields:
        if field in update_data:
            update_data[field] = normalized_strings[field]

    # name 更新后重新计算拼音字段（当前写入 name_pinyin）。
    if "name" in update_data:
        name = update_data.get("name")
        pinyin_fields = compute_pinyin_fields(name=name)
        # ConsumableOrder 写入名称拼音搜索字段。
        update_data["name_pinyin"] = pinyin_fields.get("name_pinyin")
        update_data["name_pinyin_initials"] = pinyin_fields.get("name_pinyin_initials")
    should_resubmit = order.status in {
        ConsumableOrderStatus.APPROVED,
        ConsumableOrderStatus.REJECTED,
    }

    for field, value in update_data.items():
        setattr(order, field, value)
    if should_resubmit:
        order.status = ConsumableOrderStatus.PENDING

    log_consumable_order_update(
        db,
        before_order=before_order,
        after_order=order,
        actor_user_id=current_user.id,
        is_cli=get_request_is_cli(request),
    )

    db.commit()
    db.refresh(order)

    _clear_consumable_order_cache(order, db)
    sse_manager.schedule_broadcast(background_tasks,
        SSERoom.CONSUMABLE_ORDERS,
        SSEEventType.CONSUMABLE_ORDER_UPDATED,
        {"id": order_id, "item": _serialize_consumable_order(order, db)},
    )

    return _serialize_consumable_order(order, db)


@router.post("/{order_id}/approve", dependencies=[Depends(require_admin)])
@serialized_db_endpoint
def approve_consumable_order(
    background_tasks: BackgroundTasks,
    order_id: int,
    request: Request,
    db: DBSession,
    current_user: CurrentUser,
):
    # 管理员审批通过耗材订单。
    order = get_consumable_order_by_id(db, order_id)
    if not order:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=ORDER_NOT_FOUND
        )

    if order.status not in CONSUMABLE_ORDER_APPROVABLE_STATUSES:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Cannot approve order with status: {order.status}"
        )

    before_order = ConsumableOrder.model_validate(order)
    _claim_consumable_order_status_transition_from(
        db,
        order_id=order_id,
        expected_statuses=CONSUMABLE_ORDER_APPROVABLE_STATUSES,
        target_status=ConsumableOrderStatus.APPROVED,
    )
    order.status = ConsumableOrderStatus.APPROVED
    log_consumable_order_approve(
        db,
        before_order=before_order,
        after_order=order,
        actor_user_id=current_user.id,
        is_cli=get_request_is_cli(request),
    )

    db.commit()
    db.refresh(order)
    _clear_consumable_order_cache(order, db)
    sse_manager.schedule_broadcast(background_tasks,
        SSERoom.CONSUMABLE_ORDERS,
        SSEEventType.CONSUMABLE_ORDER_UPDATED,
        {"id": order_id, "item": _serialize_consumable_order(order, db)},
    )

    return order


@router.post("/{order_id}/reject", dependencies=[Depends(require_admin)])
@serialized_db_endpoint
def reject_consumable_order(
    background_tasks: BackgroundTasks,
    order_id: int,
    request: Request,
    db: DBSession,
    current_user: CurrentUser,
):
    # 管理员驳回耗材订单，备注不随状态流转改写。
    order = get_consumable_order_by_id(db, order_id)
    if not order:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=ORDER_NOT_FOUND
        )

    _ensure_consumable_order_rejectable(order)
    before_order = ConsumableOrder.model_validate(order)
    _claim_consumable_order_status_transition_from(
        db,
        order_id=order_id,
        expected_statuses=CONSUMABLE_ORDER_REJECTABLE_STATUSES,
        target_status=ConsumableOrderStatus.REJECTED,
    )
    order.status = ConsumableOrderStatus.REJECTED
    log_consumable_order_reject(
        db,
        before_order=before_order,
        after_order=order,
        actor_user_id=current_user.id,
        is_cli=get_request_is_cli(request),
    )

    db.commit()
    db.refresh(order)
    _clear_consumable_order_cache(order, db)
    sse_manager.schedule_broadcast(background_tasks,
        SSERoom.CONSUMABLE_ORDERS,
        SSEEventType.CONSUMABLE_ORDER_UPDATED,
        {"id": order_id, "item": _serialize_consumable_order(order, db)},
    )

    return order


@router.post("/{order_id}/complete")
@serialized_db_endpoint
def complete_consumable_order(
    background_tasks: BackgroundTasks,
    order_id: int,
    request: Request,
    current_user: CurrentUser,
    db: DBSession,
):
    # 完成耗材订单（耗材不需要入库）。
    # 仅申请人或管理员可执行该操作。
    order = get_consumable_order_by_id(db, order_id)
    if not order:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=ORDER_NOT_FOUND
        )

    # 仅申请人或管理员可完成订单。
    if order.applicant_id != current_user.id and current_user.role != UserRole.ADMIN:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Only the order applicant or admin can complete this order"
        )

    if order.status != ConsumableOrderStatus.APPROVED:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Cannot complete order with status: {order.status}. Order must be APPROVED first."
        )

    before_order = ConsumableOrder.model_validate(order)
    _claim_consumable_order_status_transition(
        db,
        order_id=order_id,
        expected_status=ConsumableOrderStatus.APPROVED,
        target_status=ConsumableOrderStatus.COMPLETED,
    )
    # 耗材订单完成后直接结束，无入库步骤。
    order.status = ConsumableOrderStatus.COMPLETED
    log_consumable_order_arrival_complete(
        db,
        before_order=before_order,
        after_order=order,
        actor_user_id=current_user.id,
        is_cli=get_request_is_cli(request),
    )

    db.commit()
    db.refresh(order)
    _clear_consumable_order_cache(order, db)
    sse_manager.schedule_broadcast(background_tasks,
        SSERoom.CONSUMABLE_ORDERS,
        SSEEventType.CONSUMABLE_ORDER_UPDATED,
        {"id": order_id, "item": _serialize_consumable_order(order, db)},
    )

    return {
        "message": "耗材订单已完成",
        "order_id": order.id,
        "status": order.status
    }


def _build_consumable_dashboard_groups(
    orders: list[ConsumableOrder],
    users_map: dict[int, str],
    status_times,
) -> dict[str, dict[str, Any]]:
    grouped_orders: dict[str, dict[str, Any]] = {
        status.value: {
            "status": status.value,
            "orders": [],
            "count": 0,
        }
        for status in DASHBOARD_CONSUMABLE_STATUSES
    }

    for order in orders:
        order_data = {
            "order_id": order.id,
            "name": order.name,
            "english_name": order.english_name,
            "specification": getattr(order, "specification", "") or "",
            "unit": order.unit,
            "quantity": order.quantity,
            "price": order.price,
            "communication": order.communication,
            "notes": order.notes,
            "applicant_id": order.applicant_id,
            "applicant_name": users_map.get(order.applicant_id) if order.applicant_id else "",
            "created_at": utc_iso_str(order.created_at),
            "updated_at": utc_iso_str(order.updated_at),
            **get_order_status_time_fields(status_times, order),
        }

        status_key = order.status.value if hasattr(order.status, "value") else str(order.status)
        if status_key not in grouped_orders:
            grouped_orders[status_key] = {"status": status_key, "orders": [], "count": 0}
        grouped_orders[status_key]["orders"].append(order_data)

    for value in grouped_orders.values():
        value["count"] = len(value["orders"])

    return grouped_orders


def _admin_consumable_dashboard_clause(cutoff):
    return or_(
        ConsumableOrder.status.in_(
            [ConsumableOrderStatus.PENDING, ConsumableOrderStatus.APPROVED]
        ),
        and_(
            ConsumableOrder.status == ConsumableOrderStatus.REJECTED,
            ConsumableOrder.updated_at >= cutoff,
        ),
    )


@router.get("/dashboard/my-consumable-orders", response_class=DashboardSnapshotResponse)
def get_my_consumable_orders(
    current_user: CurrentUser,
    db: DBSession,
):
    # 获取当前用户耗材订单进度。
    statement = select(ConsumableOrder).where(
        ConsumableOrder.applicant_id == current_user.id,
        ConsumableOrder.status.in_(DASHBOARD_CONSUMABLE_STATUSES),
    ).order_by(ConsumableOrder.created_at.desc())

    orders = db.exec(statement).all()
    users_map = {current_user.id: current_user.full_name}
    status_times = get_consumable_order_status_times(db, orders)

    return {
        "data": _build_consumable_dashboard_groups(orders, users_map, status_times),
        "total": len(orders)
    }


@router.get(
    "/dashboard/admin/consumable-orders", dependencies=[Depends(require_admin)],
    response_class=DashboardSnapshotResponse,
)
def get_admin_consumable_orders(db: DBSession):
    cutoff = get_utc_now() - timedelta(days=DASHBOARD_ACTIVE_REJECTED_DAYS)
    statement = (
        select(ConsumableOrder)
        .where(_admin_consumable_dashboard_clause(cutoff))
        .order_by(ConsumableOrder.created_at.desc())
    )

    orders = db.exec(statement).all()
    applicant_ids = {order.applicant_id for order in orders if order.applicant_id}
    users_map = batch_get_user_names(db, applicant_ids)
    status_times = get_consumable_order_status_times(db, orders)

    return {
        "data": _build_consumable_dashboard_groups(orders, users_map, status_times),
        "total": len(orders),
    }


@router.delete("/{order_id}", status_code=status.HTTP_204_NO_CONTENT)
@serialized_db_endpoint
def delete_consumable_order(
    background_tasks: BackgroundTasks,
    order_id: int,
    request: Request,
    db: DBSession,
    current_user: CurrentUser,
):
    # 删除耗材订单，仅申请人或管理员可执行。
    order = _delete_consumable_order_with_permission(
        db,
        order_id=order_id,
        current_user=current_user,
    )

    log_consumable_order_delete(
        db,
        order=order,
        actor_user_id=current_user.id,
        is_cli=get_request_is_cli(request),
    )

    db.commit()
    _clear_consumable_order_cache(order, db, is_delete=True)
    sse_manager.schedule_broadcast(background_tasks,
        SSERoom.CONSUMABLE_ORDERS,
        SSEEventType.CONSUMABLE_ORDER_DELETED,
        {"id": order_id},
    )
