"""Bind ``X-Label-Actor``, ``X-Provenance-Tier``, and ``X-Eval-Role`` for one request."""

from __future__ import annotations

from starlette.middleware.base import BaseHTTPMiddleware, RequestResponseEndpoint
from starlette.requests import Request
from starlette.responses import JSONResponse, Response

from pdomain_ocr_labeler_spa.core.label_provenance import (
    ProvenanceIsolationError,
    push_review_write,
    reset_review_write,
    review_write_from_headers,
)


class LabelProvenanceMiddleware(BaseHTTPMiddleware):
    """Put the caller's label provenance on the request context.

    Missing headers are a human-gold write. A bad header is HTTP 400 and the
    route does not run.
    """

    async def dispatch(self, request: Request, call_next: RequestResponseEndpoint) -> Response:
        try:
            write = review_write_from_headers(request.headers)
        except ProvenanceIsolationError as exc:
            return JSONResponse(
                status_code=400,
                content={"error": "invalid_provenance", "message": str(exc), "details": None},
            )
        token = push_review_write(write)
        try:
            return await call_next(request)
        finally:
            reset_review_write(token)


__all__ = ["LabelProvenanceMiddleware"]
