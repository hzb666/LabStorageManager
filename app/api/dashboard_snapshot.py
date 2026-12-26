"""Conditional transfer for authenticated, locally paginated dashboard snapshots."""
from __future__ import annotations

import hashlib

from starlette.datastructures import Headers
from starlette.responses import JSONResponse, Response
from starlette.status import HTTP_200_OK, HTTP_304_NOT_MODIFIED
from starlette.types import Receive, Scope, Send


class DashboardSnapshotResponse(JSONResponse):
    """Validate the actual serialized result after authorization, never cache it at a proxy."""

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if self.status_code == HTTP_200_OK:
            tag = f'W/"{hashlib.sha256(self.body).hexdigest()}"'
            self.headers["ETag"] = tag
            self.headers["Cache-Control"] = "private, no-store"
            # Only the app's in-memory reader supplies this exact weak validator.
            if Headers(scope=scope).get("if-none-match") == tag:
                headers = dict(self.headers)
                headers.pop("content-length", None)
                headers.pop("content-type", None)
                response = Response(
                    status_code=HTTP_304_NOT_MODIFIED, headers=headers, background=self.background,
                )
                await response(scope, receive, send)
                return
        await super().__call__(scope, receive, send)
