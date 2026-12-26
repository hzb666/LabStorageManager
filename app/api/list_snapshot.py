"""Opt-in transfer validation for paged lists, after authorization and serialization."""
from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Awaitable, Callable

from fastapi import Request, Response, status
from starlette.concurrency import run_in_threadpool

LIST_SNAPSHOT = "X-List-Snapshot"
LIST_FORMAT = "X-List-Format"
COLUMN_FORMAT = "columns-v1"
COLUMN_LIST_PATHS = frozenset({"/api/inventory/", "/api/reagent-orders/", "/api/consumable-orders/"})
MIN_COLUMN_ROWS = 10
SNAPSHOT_REQUEST = re.compile(r"new|[0-9a-f]{64}")
LIST_PATHS = frozenset({
    "/api/inventory/", "/api/reagent-orders/", "/api/consumable-orders/",
    "/api/common-shelf/groups", "/api/chemical-name-map",
})
MIN_SNAPSHOT_BYTES = 1024
MAX_SNAPSHOT_BYTES = 512 * 1024


def _pack_columns(response: Response) -> None:
    if not MIN_SNAPSHOT_BYTES <= len(response.body) <= MAX_SNAPSHOT_BYTES:
        return
    payload = json.loads(response.body)
    rows = payload.get("data") if isinstance(payload, dict) else None
    if not isinstance(rows, list) or len(rows) < MIN_COLUMN_ROWS or not isinstance(rows[0], dict):
        return
    columns = list(rows[0])
    if not all(isinstance(row, dict) and row.keys() == rows[0].keys() for row in rows):
        return  # A heterogeneous page may have meaningful missing fields.
    packed = {
        **payload,
        "data": [[row[column] for column in columns] for row in rows],
        "format": COLUMN_FORMAT,
        "columns": columns,
    }
    body = json.dumps(packed, ensure_ascii=False, separators=(",", ":")).encode()
    if len(body) < len(response.body):
        response.body = body
        response.headers["content-length"] = str(len(body))


def wrap_list_handler(handler: Callable[[Request], Awaitable[Response]]):
    async def handle(request: Request) -> Response:
        # Never short-circuit the route: its search log, visibility and sort order matter.
        response = await handler(request)
        previous = request.headers.get(LIST_SNAPSHOT)
        if response.status_code != status.HTTP_200_OK:
            return response
        compact = False
        if request.url.path in COLUMN_LIST_PATHS:
            vary = response.headers.get("vary")
            response.headers["vary"] = f"{vary}, {LIST_FORMAT}" if vary else LIST_FORMAT
            compact = request.headers.get(LIST_FORMAT) == COLUMN_FORMAT
        snapshot = SNAPSHOT_REQUEST.fullmatch(previous or "")
        if compact or snapshot:
            response.headers["Cache-Control"] = "private, no-store"
        if snapshot and MIN_SNAPSHOT_BYTES <= len(response.body) <= MAX_SNAPSHOT_BYTES:
            # Compare canonical JSON so both transports can reuse the decoded page.
            digest = hashlib.sha256(response.body).hexdigest()
            response.headers[LIST_SNAPSHOT] = digest
            if previous == digest:
                response.status_code = status.HTTP_204_NO_CONTENT
                response.body = b""
                del response.headers["content-length"]
                del response.headers["content-type"]
                return response
        if compact:
            await run_in_threadpool(_pack_columns, response)
        return response

    return handle
