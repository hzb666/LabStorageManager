# SSE 事件流入口。
#
# 前端通过 /api/events?rooms=inventory,common_shelf 建连。

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from datetime import timedelta
from typing import Annotated

from anyio import CancelScope
from fastapi import APIRouter, Depends, HTTPException, Request, status
from fastapi.responses import StreamingResponse
from starlette.concurrency import run_in_threadpool
from starlette.types import Receive, Scope, Send

from app.api.deps import SSEAuthFailure, SSECurrentSession, get_sse_current_session
from app.core.auth import is_token_session_active
from app.core.constants import SSERoom
from app.core.request_utils import get_client_ip
from app.core.time_utils import get_utc_now
from app.models.user import User
from app.services.sse_manager import (
    SSECapacityError,
    SSEClient,
    SSESubscriptionRequest,
    sse_manager,
)

router = APIRouter(tags=["Events"])
SSE_SESSION_REVALIDATE_SECONDS = 15
SUMMARY_VIEW = "summary"

ALLOWED_SSE_ROOMS = {
    SSERoom.INVENTORY,
    SSERoom.COMMON_SHELF,
    SSERoom.REAGENT_ORDERS,
    SSERoom.CONSUMABLE_ORDERS,
    SSERoom.DASHBOARD,
}


def _parse_and_validate_rooms(rooms_param: str) -> list[str]:
    requested = [room.strip() for room in rooms_param.split(",") if room.strip()]
    if not requested:
        requested = [SSERoom.INVENTORY]

    normalized = sorted(set(requested))
    invalid = [room for room in normalized if room not in ALLOWED_SSE_ROOMS]
    if invalid:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Invalid SSE rooms: {', '.join(invalid)}",
        )

    return normalized


def _filter_rooms_by_user_access(current_user: User, rooms: list[str]) -> list[str]:
    # 独立鉴权钩子先落位，后续收紧房间权限时不改建连主流程。
    _ = current_user
    return rooms


def _parse_last_seq_by_room(rooms: list[str], raw_value: str) -> dict[str, int]:
    if not raw_value.strip():
        return {}

    try:
        parsed = json.loads(raw_value)
    except json.JSONDecodeError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid SSE last_seq_by_room payload",
        ) from exc

    if not isinstance(parsed, dict):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid SSE last_seq_by_room payload",
        )

    normalized: dict[str, int] = {}
    for room in rooms:
        raw_seq = parsed.get(room)
        if raw_seq is None or raw_seq == "":
            continue
        try:
            seq = int(raw_seq)
        except (TypeError, ValueError) as exc:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"Invalid SSE last sequence for room: {room}",
            ) from exc
        if seq < 0:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"Invalid SSE last sequence for room: {room}",
            )
        if seq > 0:
            normalized[room] = seq

    return normalized


def _build_auth_invalid_response(failure: SSEAuthFailure) -> StreamingResponse:
    async def event_generator():
        payload = json.dumps(
            {"reason": failure.reason, "code": failure.code},
            ensure_ascii=False,
        )
        yield f"event: auth.invalid\ndata: {payload}\n\n"

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-store, no-cache, must-revalidate",
            "X-Accel-Buffering": "no",
        },
    )


async def _release(client: SSEClient) -> None:
    with CancelScope(shield=True):
        await sse_manager.unsubscribe(client)


async def _subscription_lifetime(request: Request) -> AsyncIterator[None]:
    # Function-scoped DB dependencies exit between endpoint return and ASGI send.
    # Also own the subscription here in case that handoff is interrupted.
    try:
        yield
    finally:
        client = getattr(request.state, "sse_subscription", None)
        if client is not None:
            await _release(client)


class _SubscriptionResponse(StreamingResponse):
    """Own the subscription even if ASGI send fails before the first iteration."""

    def __init__(self, client: SSEClient, messages: AsyncIterator[str]) -> None:
        self.client = client
        super().__init__(
            messages,
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache",
                "Connection": "keep-alive",
                "X-Accel-Buffering": "no",
            },
        )

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        try:
            await super().__call__(scope, receive, send)
        finally:
            await _release(self.client)


@router.get("/events", dependencies=[Depends(_subscription_lifetime)])
async def sse_events(
    request: Request,
    current: Annotated[SSECurrentSession, Depends(get_sse_current_session)],
) -> StreamingResponse:
    if isinstance(current, SSEAuthFailure):
        return _build_auth_invalid_response(current)

    current_user, current_session = current
    client_ip = get_client_ip(request)
    rooms_param = request.query_params.get("rooms", SSERoom.INVENTORY)
    requested_rooms = _parse_and_validate_rooms(rooms_param)
    rooms = _filter_rooms_by_user_access(current_user, requested_rooms)

    if not rooms:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="No SSE rooms are accessible for current user",
        )

    last_seq_by_room = _parse_last_seq_by_room(
        rooms,
        request.query_params.get("last_seq_by_room", ""),
    )

    token_hash = current_session.token_hash
    client_id = sse_manager.new_client_id()
    try:
        client = await sse_manager.subscribe(
            SSESubscriptionRequest(
                client_id=client_id,
                rooms=rooms,
                last_seq_by_room=last_seq_by_room,
                summary_only=request.query_params.get("view") == SUMMARY_VIEW,
                user_id=current_user.id,
                session_id=current_session.id,
                token_hash=token_hash,
            )
        )
    except SSECapacityError as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="SSE connection capacity reached",
        ) from exc

    async def messages() -> AsyncIterator[str]:
        connected_payload = {
            "client_id": client_id,
            "rooms": rooms,
            "last_seq_by_room": last_seq_by_room,
        }
        payload = json.dumps(connected_payload, ensure_ascii=False, separators=(",", ":"))
        yield f"event: connected\ndata: {payload}\n\n"
        for replay_message in await sse_manager.collect_replay_messages(client):
            if await request.is_disconnected():
                break
            yield replay_message
        # 建连后周期复检，防止“建连时有效，后续被踢后仍长期收流”。
        next_revalidate_at = get_utc_now() + timedelta(seconds=SSE_SESSION_REVALIDATE_SECONDS)

        async for message in sse_manager.stream(client):
            if await request.is_disconnected():
                break

            now_utc = get_utc_now()
            if now_utc >= next_revalidate_at:
                active = await run_in_threadpool(
                    is_token_session_active, token_hash, client_ip=client_ip,
                )
                # A kick/logout can arrive while the database check is running.
                if client.revoked:
                    yield sse_manager.build_auth_invalid_message(client.revoke_reason or "session_revoked")
                    return
                if not active:
                    await run_in_threadpool(
                        sse_manager.notify_session_revoked,
                        token_hash=token_hash,
                        reason="session_revalidation_failed",
                    )
                    yield sse_manager.build_auth_invalid_message("session_revalidation_failed")
                    break
                next_revalidate_at = now_utc + timedelta(seconds=SSE_SESSION_REVALIDATE_SECONDS)

            yield message

    async def event_generator() -> AsyncIterator[str]:
        try:
            async for message in messages():
                yield message
        finally:
            await _release(client)

    try:
        request.state.sse_subscription = client
        await sse_manager.start_listener()
        return _SubscriptionResponse(client, event_generator())
    except BaseException:
        await _release(client)
        raise
