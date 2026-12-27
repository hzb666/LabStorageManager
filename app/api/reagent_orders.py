import logging
import time
from datetime import datetime
from typing import Annotated, Any

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Query, Request, status
from pydantic import BaseModel
from sqlalchemy import case
from sqlalchemy.exc import IntegrityError
from sqlmodel import Session, func, select

from app.api.mutation_operations import MutationTrackedRoute
from app.api.reagent_orders_workflow import register_workflow_routes
from app.core.api_errors import ApiErrorCode, api_error
from app.core.auth import CurrentSession, CurrentUser, get_current_user, require_admin
from app.core.constants import (
    DEFAULT_PAGE_SIZE,
    LIST_CACHE_TTL_SECONDS,
    MAX_PAGE_SIZE,
    SSEEventType,
    SSERoom,
)
from app.core.db_execution import serialized_db_endpoint
from app.core.request_utils import get_request_is_cli, get_sse_client_id
from app.core.time_utils import get_utc_now, utc_iso_str
from app.database import DBSession
from app.models import BaseResponse
from app.models.chemical_name_map import ChemicalNameMap
from app.models.inventory import Inventory, InventoryStatus
from app.models.reagent_order import (
    ReagentOrder,
    ReagentOrderCreate,
    ReagentOrderReason,
    ReagentOrderResponse,
    ReagentOrderStatus,
    ReagentOrderUpdate,
)
from app.models.user import User, UserRole
from app.search_completion_db import REAGENT_ORDER_COMPLETION_ENDPOINT
from app.services.api_utils import (
    add_inventory_specification,
    cache_revision,
    clear_cache_by_prefix,
    empty_to_none,
    get_cached_result,
    normalize_pagination,
    set_cached_result,
)
from app.services.cas_utils import (
    is_special_cas_value,
    normalize_cas,
    validate_cas_format,
)
from app.services.export_rate_limit import EXPORT_SCOPE_REAGENT_ORDERS, enforce_export_rate_limit
from app.services.inventory_queries import regular_inventory_query
from app.services.inventory_state_guards import is_pending_stockin_item
from app.services.order_list_search import (
    OrderListSearchConfig,
    apply_order_list_single_field_search,
    build_order_list_all_search_clause,
    build_order_list_fts_state,
    normalize_order_list_search_value,
)
from app.services.order_operation_logger import (
    log_reagent_order_create,
    log_reagent_order_export,
    log_reagent_order_update,
)
from app.services.order_status_times import (
    get_order_status_time_fields,
    get_reagent_order_status_times,
)
from app.services.pinyin_utils import compute_pinyin_fields
from app.services.reagent_order_validation import (
    get_cas_master_data,
    raise_common_public_master_data_constraint_error,
    validate_common_public_order_master_data,
)
from app.services.search_completion_entity_index import (
    run_completion_index_update,
    sync_reagent_order_entity_completions,
)
from app.services.search_matchers import (
    CASSearchMode,
    TextMatchMode,
    build_applicant_id_subquery,
    build_chunked_in_clause,
    build_multi_search_log_meta,
    build_segmented_search_log_meta,
    build_text_same_field_segmented_clause,
    classify_cas_search,
    is_all_search_field,
    split_exact_cas_search_terms,
    split_segmented_search_terms,
)
from app.services.search_query_log_service import (
    buffer_search_log,
    build_search_log_filters,
    build_search_log_sort,
)
from app.services.spec_utils import SpecificationError, format_specification, parse_specification
from app.services.sql_utils import order_with_nulls_last
from app.services.sse_manager import sse_manager
from app.services.structure_cache_tasks import enqueue_structure_cache_resolution
from app.services.user_utils import batch_get_user_names

router = APIRouter(prefix="/reagent-orders", tags=["ReagentOrders"], route_class=MutationTrackedRoute)
logger = logging.getLogger(__name__)

# ==================== 搜索缓存 ====================
# 简单内存缓存，用于减少重复搜索查询
SEARCH_CACHE: dict[str, tuple[Any, datetime]] = {}
LIST_CACHE_PREFIX = "list:"
VALID_REAGENT_ORDER_REASONS = {reason.value for reason in ReagentOrderReason}
REAGENT_ORDER_EDITABLE_STATUSES = frozenset(
    {ReagentOrderStatus.PENDING, ReagentOrderStatus.REJECTED}
)
REAGENT_ORDER_ADMIN_EDITABLE_STATUSES = frozenset(
    {*REAGENT_ORDER_EDITABLE_STATUSES, ReagentOrderStatus.APPROVED}
)
APPLICANT_SORT_KEYS = {"applicant", "applicant_name"}
APPLICANT_SEARCH_KEYS = {"applicant", "applicant_name"}
REAGENT_ORDER_CAS_SEARCH_KEYS = frozenset({"cas_number"})
VALID_REAGENT_SORT_FIELDS = {
    "cas_number",
    "name",
    "name_pinyin",
    "brand",
    "brand_pinyin",
    "quantity",
    "price",
    "status",
    "order_reason",
    "created_at",
    "updated_at",
    *APPLICANT_SORT_KEYS,
}
REAGENT_ORDER_SORT_FIELD_MAP = {
    "cas_number": ReagentOrder.cas_number,
    "name": ReagentOrder.name_pinyin,
    "name_pinyin": ReagentOrder.name_pinyin,
    "brand": ReagentOrder.brand_pinyin,
    "brand_pinyin": ReagentOrder.brand_pinyin,
    "quantity": ReagentOrder.quantity,
    "price": ReagentOrder.price,
    "status": ReagentOrder.status,
    "order_reason": ReagentOrder.order_reason,
    "created_at": ReagentOrder.created_at,
    "updated_at": ReagentOrder.updated_at,
}


def _clear_reagent_order_cache(
    order: ReagentOrder | None = None, db: Session | None = None,
) -> None:
    clear_cache_by_prefix(SEARCH_CACHE, prefix=LIST_CACHE_PREFIX)
    if order is not None:
        run_completion_index_update(
            lambda: sync_reagent_order_entity_completions(order, db=db),
            context="reagent_order",
            endpoint=REAGENT_ORDER_COMPLETION_ENDPOINT,
        )


REAGENT_ORDER_SEARCH_SQL_FIELD_MAP = {
    "name": [
        ReagentOrder.name,
        ReagentOrder.name_pinyin,
        ReagentOrder.name_pinyin_initials,
    ],
    "cas_number": [ReagentOrder.cas_number],
    "brand": [
        ReagentOrder.brand,
        ReagentOrder.brand_pinyin,
        ReagentOrder.brand_pinyin_initials,
    ],
    "created_at": [ReagentOrder.created_at],
}
VALID_REAGENT_SEARCH_FIELDS = {
    "all",
    *REAGENT_ORDER_SEARCH_SQL_FIELD_MAP,
    *APPLICANT_SEARCH_KEYS,
}
REAGENT_ORDER_SEGMENTED_SEARCH_FIELD_GROUPS = {
    "name": REAGENT_ORDER_SEARCH_SQL_FIELD_MAP["name"],
    "brand": REAGENT_ORDER_SEARCH_SQL_FIELD_MAP["brand"],
}
REAGENT_ORDER_SEARCH_FTS_FIELD_MAP = {
    "name": ["name", "name_pinyin", "name_pinyin_initials"],
    "cas_number": ["cas_number"],
    "brand": ["brand", "brand_pinyin", "brand_pinyin_initials"],
}
REAGENT_ORDER_SEARCH_CONFIG = OrderListSearchConfig(
    id_column=ReagentOrder.id,
    applicant_id_column=ReagentOrder.applicant_id,
    created_at_column=ReagentOrder.created_at,
    sql_field_map=REAGENT_ORDER_SEARCH_SQL_FIELD_MAP,
    fts_field_map=REAGENT_ORDER_SEARCH_FTS_FIELD_MAP,
    applicant_search_keys=frozenset(APPLICANT_SEARCH_KEYS),
    cas_search_keys=REAGENT_ORDER_CAS_SEARCH_KEYS,
    cas_column=ReagentOrder.cas_number,
)


class ReagentOrderListQuery(BaseModel):
    # 定义试剂订单列表查询参数，保持 API 查询契约同时精简路由函数签名。

    skip: int = 0
    limit: int = min(DEFAULT_PAGE_SIZE, MAX_PAGE_SIZE)
    status_filter: ReagentOrderStatus | None = None
    search: str | None = Query(default=None, max_length=20_000)
    search_field: str | None = None
    fuzzy: bool = False
    match_mode: TextMatchMode = TextMatchMode.CONTAINS
    sort_by: str | None = None
    sort_order: str | None = "desc"


class CASOverviewOrderResponse(BaseResponse):
    id: int
    name: str
    applicant_name: str | None
    specification: str
    created_at: datetime
    status: str


class CASOverviewInventoryResponse(BaseResponse):
    id: int
    remaining_quantity: float | None
    specification: str
    storage_location: str | None
    created_at: datetime
    status: str
    borrower_name: str | None
    temporary_keeper_name: str | None


class CASOverviewMasterDataResponse(BaseResponse):
    name: str
    english_name: str | None
    alias: str | None
    category: str | None


class CASOverviewResponseModel(BaseResponse):
    cas_number: str
    is_common_cas: bool
    master_data: CASOverviewMasterDataResponse | None
    preferred_name: str | None
    preferred_name_source: str | None
    display_name: str | None = None
    has_warning: bool
    orders: dict[str, int | CASOverviewOrderResponse | None]
    inventory: dict[str, int | CASOverviewInventoryResponse | None]


def _validate_order_reason(reason: str | None, required: bool = False) -> ReagentOrderReason | None:
    # API 层校验订购原因，并转换为模型持久化使用的枚举。
    if reason is None:
        if required:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="order_reason is required"
            )
        return None

    normalized_reason = reason.strip().lower()
    if not normalized_reason:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="order_reason is required"
        )

    if normalized_reason not in VALID_REAGENT_ORDER_REASONS:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid order_reason"
        )

    return ReagentOrderReason(normalized_reason)


def _ensure_required_brand(brand: str | None) -> str:
    normalized_brand = brand.strip() if isinstance(brand, str) else ""
    if not normalized_brand:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="brand is required")
    return normalized_brand


def _serialize_reagent_order(order: ReagentOrder, db: Session) -> dict[str, Any]:
    users_map = batch_get_user_names(db, {order.applicant_id} if order.applicant_id else set())
    status_times = get_reagent_order_status_times(db, [order])
    return add_inventory_specification({
        **ReagentOrderResponse.model_validate(order).model_dump(mode="json"),
        **get_order_status_time_fields(status_times, order),
        "applicant_name": users_map.get(order.applicant_id, ""),
    })

def get_reagent_order_by_id(db: Session, order_id: int) -> ReagentOrder | None:
    # 按 ID 获取试剂订单。
    return db.get(ReagentOrder, order_id)


def _apply_reagent_order_search_term(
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

    cas_mode, _ = classify_cas_search(search_value, fuzzy=fuzzy)
    cas_exact_or_prefix = cas_mode in (CASSearchMode.EXACT, CASSearchMode.PREFIX)

    fts_state = build_order_list_fts_state(
        config=REAGENT_ORDER_SEARCH_CONFIG,
        fts_table="reagent_order_fts",
        search_value=search_value,
        search_field=search_field,
        fuzzy=fuzzy,
        match_mode=match_mode,
        allow_fts=not cas_exact_or_prefix,
        logger=logger,
        log_label="Reagent order",
        unique_binds=unique_binds,
    )

    if search_field and search_field != "all":
        single_field_filtered, matched = apply_order_list_single_field_search(
            base,
            config=REAGENT_ORDER_SEARCH_CONFIG,
            search_field=search_field,
            search_value=search_value,
            fuzzy=fuzzy,
            match_mode=match_mode,
            applicant_id_subquery=applicant_id_subquery,
            cas_exact_or_prefix=cas_exact_or_prefix,
            fts_clause=fts_state.fts_clause,
        )
        if matched:
            return single_field_filtered

    all_search_clause = build_order_list_all_search_clause(
        config=REAGENT_ORDER_SEARCH_CONFIG,
        search_value=search_value,
        fuzzy=fuzzy,
        match_mode=match_mode,
        applicant_id_subquery=applicant_id_subquery,
        fts_rowid_subquery=fts_state.fts_rowid_subquery,
    )

    if all_search_clause is None:
        return base

    return base.where(all_search_clause)


def _get_reagent_order_multi_cas_terms(
    search: str | None,
    search_field: str | None,
) -> list[str]:
    if search_field not in REAGENT_ORDER_CAS_SEARCH_KEYS and search_field not in {None, "all"}:
        return []
    return split_exact_cas_search_terms(search)


def _get_reagent_order_segmented_terms(
    search: str | None,
    search_field: str | None,
    match_mode: TextMatchMode,
) -> list[str]:
    disabled = (
        search_field is not None
        and search_field != "all"
        and search_field not in REAGENT_ORDER_SEGMENTED_SEARCH_FIELD_GROUPS
    )
    return split_segmented_search_terms(search, match_mode=match_mode, disabled=disabled)


def _get_reagent_order_segmented_field_groups(search_field: str | None):
    if search_field and search_field != "all":
        fields = REAGENT_ORDER_SEGMENTED_SEARCH_FIELD_GROUPS.get(search_field)
        return [fields] if fields else []
    return list(REAGENT_ORDER_SEGMENTED_SEARCH_FIELD_GROUPS.values())


def _apply_reagent_order_segmented_search(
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
            base = _apply_reagent_order_search_term(
                base, search_value=value, search_field=None,
                fuzzy=fuzzy, match_mode=match_mode,
                unique_binds=True,
            )
        return base

    field_groups = _get_reagent_order_segmented_field_groups(search_field)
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


def _apply_reagent_order_filters(
    base,
    status_filter: ReagentOrderStatus | None,
    search: str | None,
    search_field: str | None,
    fuzzy: bool,
    match_mode: TextMatchMode,
    segmented_terms: list[str] | None = None,
):
    if status_filter:
        base = base.where(ReagentOrder.status == status_filter)

    multi_cas_terms = _get_reagent_order_multi_cas_terms(search, search_field)
    if multi_cas_terms:
        return base.where(build_chunked_in_clause(ReagentOrder.cas_number, multi_cas_terms))

    terms = (
        segmented_terms
        if segmented_terms is not None
        else _get_reagent_order_segmented_terms(search, search_field, match_mode)
    )
    if terms:
        return _apply_reagent_order_segmented_search(
            base,
            search_field=search_field,
            terms=terms,
            fuzzy=fuzzy,
            match_mode=match_mode,
        )

    search_value = normalize_order_list_search_value(search, fuzzy=fuzzy)
    if not search_value:
        return base
    return _apply_reagent_order_search_term(
        base,
        search_value=search_value,
        search_field=search_field,
        fuzzy=fuzzy,
        match_mode=match_mode,
    )


def _build_reagent_order_multi_cas_order_expr(cas_terms: list[str]):
    if not cas_terms:
        return None
    order_map = {cas_number: index for index, cas_number in enumerate(cas_terms)}
    return case(order_map, value=ReagentOrder.cas_number, else_=len(order_map)).asc()


@router.post("/", response_model=ReagentOrderResponse, status_code=status.HTTP_201_CREATED)
@serialized_db_endpoint
def create_reagent_order(
    order: ReagentOrderCreate,
    request: Request,
    background_tasks: BackgroundTasks,
    current_user: CurrentUser,
    db: DBSession,
):
    # 创建试剂订单，并自动执行 CAS 标准化。
    if current_user.role == UserRole.PUBLIC:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Public account cannot create orders")

    # 标准化 CAS 号。
    normalized_cas = normalize_cas(order.cas_number)
    is_valid, error = validate_cas_format(normalized_cas)

    if not is_valid:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Invalid CAS format: {error}"
        )

    validate_common_public_order_master_data(
        db,
        cas_number=normalized_cas,
        order_reason=order.order_reason,
    )
    common_public_master_data = (
        get_cas_master_data(db, cas_number=normalized_cas)
        if order.order_reason == ReagentOrderReason.COMMON_PUBLIC
        else None
    )

    # 解析规格得到初始量和单位。
    try:
        initial_quantity, unit = parse_specification(order.specification)
    except SpecificationError as e:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Invalid specification format: {e}"
        )

    # order_reason 已在模型层验证（枚举类型），直接使用

    # 处理可选字段：空字符串和纯空格转为 None
    optional_string_fields = ["english_name", "alias", "category", "purity", "notes"]
    normalized = empty_to_none(order.model_dump(), optional_string_fields)
    if common_public_master_data is not None:
        normalized["name"] = common_public_master_data.name
        normalized["english_name"] = common_public_master_data.english_name
        normalized["alias"] = common_public_master_data.alias_1
        normalized["category"] = None
    normalized_brand = _ensure_required_brand(order.brand)

    # 计算拼音字段
    computed_pinyin_fields = compute_pinyin_fields(
        name=normalized.get("name", order.name),
        brand=normalized_brand,
    )
    pinyin_fields = {
        key: computed_pinyin_fields[key]
        for key in (
            "name_pinyin",
            "name_pinyin_initials",
            "brand_pinyin",
            "brand_pinyin_initials",
        )
    }

    # 创建订单记录。
    db_order = ReagentOrder(
        cas_number=normalized_cas,
        name=normalized.get("name", order.name),
        english_name=normalized.get("english_name"),
        alias=normalized.get("alias"),
        category=normalized.get("category"),
        brand=normalized_brand,
        purity=normalized.get("purity"),
        initial_quantity=initial_quantity,
        unit=unit,
        quantity=order.quantity,
        price=order.price,
        order_reason=order.order_reason,
        is_hazardous=(
            False
            if common_public_master_data is not None
            else order.is_hazardous
        ),
        applicant_id=current_user.id,
        notes=normalized.get("notes"),
        **pinyin_fields,
    )

    db.add(db_order)
    try:
        db.flush()
    except IntegrityError as exc:
        db.rollback()
        raise_common_public_master_data_constraint_error(exc)
        raise
    log_reagent_order_create(
        db,
        order=db_order,
        actor_user_id=current_user.id,
        is_cli=get_request_is_cli(request),
    )
    db.commit()
    db.refresh(db_order)
    _clear_reagent_order_cache(db_order, db)
    sse_manager.schedule_broadcast(background_tasks,
        SSERoom.REAGENT_ORDERS,
        SSEEventType.REAGENT_ORDER_CREATED,
        {"id": db_order.id, "item": _serialize_reagent_order(db_order, db)},
    )
    enqueue_structure_cache_resolution(
        background_tasks,
        db_order.cas_number,
        reason="reagent_order.create",
    )

    return db_order


@router.get("/")
def list_reagent_orders(
    request: Request,
    db: DBSession,
    query: Annotated[ReagentOrderListQuery, Depends()],
    current_session: CurrentSession,
):
    # 按查询参数返回试剂订单列表，保持分页/搜索/排序行为兼容。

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

    if sort_by and sort_by not in VALID_REAGENT_SORT_FIELDS:
        raise api_error(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid sort field",
            code=ApiErrorCode.INVALID_SORT_FIELD,
        )
    if search_field and search_field not in VALID_REAGENT_SEARCH_FIELDS:
        raise api_error(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid search field",
            code=ApiErrorCode.INVALID_SEARCH_FIELD,
        )

    try:
        segmented_terms = _get_reagent_order_segmented_terms(search, search_field, match_mode)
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

    base = select(ReagentOrder)

    # 排序处理
    # 处理申请人排序（需要 JOIN User 表）
    use_applicant_join = sort_by in APPLICANT_SORT_KEYS

    if use_applicant_join:
        # 需要 JOIN User 表来按申请人姓名拼音排序
        from sqlmodel import join as sqljoin

        # 重新构建 base 查询，包含 JOIN
        base = select(ReagentOrder).select_from(
            sqljoin(ReagentOrder, User, ReagentOrder.applicant_id == User.id)
        )
        base = _apply_reagent_order_filters(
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
        base = _apply_reagent_order_filters(
            base,
            status_filter,
            search,
            search_field,
            fuzzy,
            match_mode,
            segmented_terms,
        )
        order_column = REAGENT_ORDER_SORT_FIELD_MAP.get(sort_by, ReagentOrder.created_at)

    # 单 WAL 快照保证 COUNT、分页与关联读取看到同一提交视图。
    connection = db.connection()
    if not connection.connection.driver_connection.in_transaction:
        connection.exec_driver_sql("BEGIN")

    total = db.exec(select(func.count()).select_from(base.subquery())).one()

    order_direction = sort_order.lower() if sort_order else "desc"
    multi_cas_terms = _get_reagent_order_multi_cas_terms(search, search_field)
    multi_cas_order_expr = _build_reagent_order_multi_cas_order_expr(multi_cas_terms)

    if sort_by == "created_at":
        order_expr = (
            (ReagentOrder.created_at.asc(),)
            if order_direction == "asc"
            else (ReagentOrder.created_at.desc(),)
        )
    else:
        order_expr = order_with_nulls_last(order_column, order_direction)
    if multi_cas_order_expr is not None:
        order_expr = (multi_cas_order_expr, *order_expr)

    stable_order = (
        (ReagentOrder.id.desc(),)
        if sort_by == "created_at"
        else (ReagentOrder.created_at.desc(), ReagentOrder.id.desc())
    )

    if limit > 0 and skip < total:
        orders = db.exec(base.order_by(*order_expr, *stable_order).offset(skip).limit(limit)).all()
    else:
        orders = []

    # 补充申请人姓名。
    if orders:
        applicant_ids = {o.applicant_id for o in orders if o.applicant_id}
        users_map = batch_get_user_names(db, applicant_ids)
        status_times = get_reagent_order_status_times(db, orders)
        data_rows = []
        for o in orders:
            status_val = o.status
            reason_val = o.order_reason
            row = {
                "id": o.id,
                "cas_number": o.cas_number,
                "name": o.name,
                "english_name": o.english_name,
                "alias": o.alias,
                "category": o.category,
                "brand": o.brand,
                "purity": o.purity,
                "initial_quantity": o.initial_quantity,
                "unit": o.unit,
                "quantity": o.quantity,
                "price": o.price,
                "order_reason": reason_val.value if hasattr(reason_val, "value") else reason_val,
                "is_hazardous": bool(o.is_hazardous),
                "notes": o.notes,
                "applicant_id": o.applicant_id,
                "status": status_val.value if hasattr(status_val, "value") else status_val,
                "created_at": utc_iso_str(o.created_at),
                "updated_at": utc_iso_str(o.updated_at),
                "approved_at": None,
                "rejected_at": None,
                "arrived_at": None,
                "stocked_at": None,
            }
            row.update(get_order_status_time_fields(status_times, o))
            row["applicant_name"] = users_map.get(o.applicant_id, "")
            data_rows.append(add_inventory_specification(row))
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
        endpoint="/reagent-orders/",
        client_slot="cli" if get_request_is_cli(request) else (get_sse_client_id(request) or "web"),
        raw_query=search,
        filters=build_search_log_filters(
            search_field=search_field if include_search_options else None,
            fuzzy=fuzzy if include_search_options else False,
            match_mode=match_mode if include_search_options else None,
            extra_filters={
                "status_filter": status_filter,
                **build_multi_search_log_meta(search, enabled=bool(multi_cas_terms)),
                **build_segmented_search_log_meta(
                    segmented_terms,
                    same_field=not is_all_search_field(search_field),
                    enabled=bool(segmented_terms) and not multi_cas_terms,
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
def export_reagent_orders(
    request: Request,
    db: DBSession,
    current_user: CurrentUser,
):
    enforce_export_rate_limit(current_user.id, EXPORT_SCOPE_REAGENT_ORDERS)
    from app.services.export_batch import batch_fetch_all
    from app.services.xlsx_export import export_reagent_orders_xlsx

    statement = select(ReagentOrder).order_by(ReagentOrder.created_at.desc())
    result = batch_fetch_all(db, statement)

    all_applicant_ids = {o.applicant_id for o in result.items if o.applicant_id}
    all_users_map = batch_get_user_names(db, all_applicant_ids) if all_applicant_ids else {}

    response = export_reagent_orders_xlsx(result.items, all_users_map)
    result.apply_truncation_headers(response)
    log_reagent_order_export(
        db,
        exported_count=len(result.items),
        actor_user_id=current_user.id,
        is_cli=get_request_is_cli(request),
    )
    db.commit()
    return response


@router.get(
    "/cas-overview/{cas_number}",
    response_model=CASOverviewResponseModel,
    dependencies=[Depends(get_current_user)],
)
def get_cas_overview(
    cas_number: str,
    db: DBSession,
    exclude_order_id: int | None = None,
):
    # 获取 CAS 概览，用于表单查重提示和展开行提示。
    normalized_cas = normalize_cas(cas_number)

    if is_special_cas_value(normalized_cas):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Biological reagents do not support CAS query",
        )

    is_valid, error = validate_cas_format(normalized_cas)
    if not is_valid:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Invalid CAS format: {error}",
        )

    # 订单：匹配同 CAS 的所有订单。
    # 统一排除已到货/已入库（避免与库存重复），
    # 供“新建查重”和“展开行”复用同一口径。
    order_filters = [ReagentOrder.cas_number == normalized_cas]
    order_filters.append(
        ReagentOrder.status.notin_([
            ReagentOrderStatus.ARRIVED,
            ReagentOrderStatus.STOCKED,
        ])
    )
    if exclude_order_id is not None:
        order_filters.append(ReagentOrder.id != exclude_order_id)
    orders_base = select(ReagentOrder).where(*order_filters)
    orders_count = db.exec(select(func.count()).select_from(orders_base.subquery())).one()
    latest_order = db.exec(
        orders_base.order_by(ReagentOrder.created_at.desc(), ReagentOrder.id.desc()).limit(1)
    ).first()

    # 库存：过滤掉已消耗或剩余量为 0 的库存，取最近一条 + 总数
    inventory_base = regular_inventory_query().where(
        Inventory.cas_number == normalized_cas,
        Inventory.status != InventoryStatus.CONSUMED,
        (Inventory.remaining_quantity.is_(None)) | (Inventory.remaining_quantity > 0),
    )
    inventory_count = db.exec(select(func.count()).select_from(inventory_base.subquery())).one()
    not_in_stock_count = db.exec(
        select(func.count()).select_from(
            inventory_base.where(Inventory.status == InventoryStatus.NOT_IN_STOCK).subquery()
        )
    ).one()
    latest_inventory = db.exec(
        inventory_base.order_by(Inventory.created_at.desc(), Inventory.id.desc()).limit(1)
    ).first()
    temporary_keeper_id = (
        latest_inventory.temporary_keeper_id
        if latest_inventory and is_pending_stockin_item(latest_inventory)
        else None
    )

    # 补齐涉及人员姓名
    user_ids: set[int] = set()
    if latest_order and latest_order.applicant_id:
        user_ids.add(latest_order.applicant_id)
    if latest_inventory and latest_inventory.borrower_id:
        user_ids.add(latest_inventory.borrower_id)
    if temporary_keeper_id:
        user_ids.add(temporary_keeper_id)
    users_map = batch_get_user_names(db, user_ids)

    latest_order_payload = None
    if latest_order:
        latest_order_payload = {
            "id": latest_order.id,
            "name": latest_order.name,
            "applicant_name": users_map.get(latest_order.applicant_id),
            "specification": format_specification(latest_order.initial_quantity, latest_order.unit) or "-",
            "created_at": latest_order.created_at,
            "status": latest_order.status.value
            if hasattr(latest_order.status, "value")
            else latest_order.status,
        }

    latest_inventory_payload = None
    if latest_inventory:
        latest_inventory_payload = {
            "id": latest_inventory.id,
            "remaining_quantity": latest_inventory.remaining_quantity,
            "specification": format_specification(
                latest_inventory.initial_quantity,
                latest_inventory.unit,
            ) or "-",
            "storage_location": latest_inventory.storage_location,
            "created_at": latest_inventory.created_at,
            "status": latest_inventory.status.value
            if hasattr(latest_inventory.status, "value")
            else latest_inventory.status,
            "borrower_name": users_map.get(latest_inventory.borrower_id),
            "temporary_keeper_name": users_map.get(temporary_keeper_id),
        }

    common_name_map = db.exec(
        select(ChemicalNameMap)
        .where(ChemicalNameMap.cas_number == normalized_cas)
        .limit(1)
    ).first()
    preferred_name = None
    preferred_name_source = None
    if common_name_map and common_name_map.name:
        preferred_name = common_name_map.name
        preferred_name_source = "chemical_name_map"
    elif latest_order and latest_order.name:
        preferred_name = latest_order.name
        preferred_name_source = "latest_order_name"
    elif latest_inventory and latest_inventory.name:
        preferred_name = latest_inventory.name
        preferred_name_source = "latest_inventory_name"

    return {
        "cas_number": normalized_cas,
        "is_common_cas": common_name_map is not None,
        "master_data": (
            {
                "name": common_name_map.name,
                "english_name": common_name_map.english_name,
                "alias": common_name_map.alias_1,
                "category": common_name_map.category,
            }
            if common_name_map is not None
            else None
        ),
        "preferred_name": preferred_name,
        "preferred_name_source": preferred_name_source,
        "display_name": preferred_name,
        "has_warning": orders_count > 0 or inventory_count > 0,
        "orders": {
            "total_count": orders_count,
            "latest": latest_order_payload,
        },
        "inventory": {
            "total_count": inventory_count,
            "not_in_stock_count": not_in_stock_count,
            "latest": latest_inventory_payload,
        },
    }


@router.get("/{order_id}", response_model=ReagentOrderResponse, dependencies=[Depends(get_current_user)])
def get_reagent_order(
    order_id: int,
    db: DBSession,
):
    # 按 ID 获取试剂订单。
    order = get_reagent_order_by_id(db, order_id)
    if not order:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Order not found"
        )
    return _serialize_reagent_order(order, db)


@router.put("/{order_id}", response_model=ReagentOrderResponse)
@serialized_db_endpoint
def update_reagent_order(
    order_id: int,
    order_update: ReagentOrderUpdate,
    request: Request,
    background_tasks: BackgroundTasks,
    db: DBSession,
    current_user: CurrentUser,
):
    # 更新试剂订单信息，保持权限、字段校验与缓存刷新语义不变。

    order = get_reagent_order_by_id(db, order_id)
    if not order:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Order not found"
        )

    _ensure_reagent_order_edit_permission(order, current_user=current_user)
    before_order = ReagentOrder.model_validate(order)
    update_data = _normalize_reagent_order_update_data(order_update)
    _ensure_required_brand(update_data.get("brand", order.brand))
    final_cas_number = normalize_cas(update_data.get("cas_number", order.cas_number))
    if final_cas_number != order.cas_number:
        update_data["cas_number"] = final_cas_number
    final_order_reason = update_data.get("order_reason", order.order_reason)
    validate_common_public_order_master_data(
        db,
        cas_number=final_cas_number,
        order_reason=final_order_reason,
    )
    common_public_master_data = (
        get_cas_master_data(db, cas_number=final_cas_number)
        if final_order_reason == ReagentOrderReason.COMMON_PUBLIC
        else None
    )
    if common_public_master_data is not None:
        update_data.update({
            "name": common_public_master_data.name,
            "english_name": common_public_master_data.english_name,
            "alias": common_public_master_data.alias_1,
            "category": None,
            "is_hazardous": False,
        })
    _apply_reagent_order_pinyin_updates(order, update_data=update_data)
    should_resubmit = order.status in {
        ReagentOrderStatus.APPROVED,
        ReagentOrderStatus.REJECTED,
    }

    for field, value in update_data.items():
        setattr(order, field, value)
    if should_resubmit:
        order.status = ReagentOrderStatus.PENDING

    log_reagent_order_update(
        db,
        before_order=before_order,
        after_order=order,
        actor_user_id=current_user.id,
        is_cli=get_request_is_cli(request),
    )

    try:
        db.commit()
    except IntegrityError as exc:
        db.rollback()
        raise_common_public_master_data_constraint_error(exc)
        raise
    db.refresh(order)

    # 清除列表缓存，确保更新后前端立即看到最新数据
    _clear_reagent_order_cache(order, db)
    sse_manager.schedule_broadcast(background_tasks,
        SSERoom.REAGENT_ORDERS,
        SSEEventType.REAGENT_ORDER_UPDATED,
        {"id": order_id, "item": _serialize_reagent_order(order, db)},
    )
    if "cas_number" in update_data:
        enqueue_structure_cache_resolution(
            background_tasks,
            order.cas_number,
            reason="reagent_order.update",
        )

    return _serialize_reagent_order(order, db)


def _ensure_reagent_order_edit_permission(order: ReagentOrder, *, current_user: CurrentUser) -> None:
    # 校验试剂订单编辑权限，保持申请人/管理员的既有边界。

    if current_user.role == UserRole.PUBLIC:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Public account cannot edit orders"
        )
    if order.applicant_id != current_user.id and current_user.role != UserRole.ADMIN:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Only the order applicant or admin can edit this order"
        )
    editable_statuses = (
        REAGENT_ORDER_ADMIN_EDITABLE_STATUSES
        if current_user.role == UserRole.ADMIN
        else REAGENT_ORDER_EDITABLE_STATUSES
    )
    if order.status not in editable_statuses:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Only pending, rejected, or admin-approved orders can be edited"
        )


def _normalize_reagent_order_update_data(order_update: ReagentOrderUpdate) -> dict:
    # 标准化试剂订单更新载荷，集中处理状态保护、空字符串与 CAS 校验。

    update_data = order_update.model_dump(exclude_unset=True)
    if "status" in update_data:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Status must be changed via workflow endpoints",
        )

    if "specification" in update_data:
        specification = update_data.pop("specification")
        if specification is not None:
            try:
                initial_quantity, unit = parse_specification(specification)
            except SpecificationError as exc:
                raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
            update_data["initial_quantity"] = initial_quantity
            update_data["unit"] = unit

    optional_string_fields = ["english_name", "alias", "category", "brand", "purity", "unit", "notes"]
    normalized_strings = empty_to_none(update_data, optional_string_fields)
    for field in optional_string_fields:
        if field in update_data:
            update_data[field] = normalized_strings[field]

    if update_data.get("cas_number"):
        normalized_cas = normalize_cas(update_data["cas_number"])
        is_valid, error = validate_cas_format(normalized_cas)
        if not is_valid:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"Invalid CAS format: {error}"
            )
        update_data["cas_number"] = normalized_cas
    return update_data


def _apply_reagent_order_pinyin_updates(order: ReagentOrder, *, update_data: dict) -> None:
    # 在名称/类别/品牌变更时刷新拼音字段，保证搜索和排序索引持续正确。

    if not any(key in update_data for key in ("name", "brand")):
        return
    name = update_data.get("name", order.name)
    brand = update_data.get("brand", order.brand)
    pinyin_fields = compute_pinyin_fields(name=name, brand=brand)
    update_data["name_pinyin"] = pinyin_fields.get("name_pinyin")
    update_data["name_pinyin_initials"] = pinyin_fields.get("name_pinyin_initials")
    update_data["brand_pinyin"] = pinyin_fields.get("brand_pinyin")
    update_data["brand_pinyin_initials"] = pinyin_fields.get("brand_pinyin_initials")


register_workflow_routes(router, SEARCH_CACHE)
