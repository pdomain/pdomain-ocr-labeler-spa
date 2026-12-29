"""Refuse a review write before the route mutates anything."""

from __future__ import annotations

from typing import Annotated

from fastapi import Depends, HTTPException, Request

from ..core.label_provenance import LabelProvenanceLog, admit_review_write, current_review_write
from ..core.persistence.page_store import LabelerPageStore
from .dependencies import get_page_store_optional, get_project_state

_MUTATING = frozenset({"POST", "PUT", "PATCH", "DELETE"})
# Page routes that replace the page, change nothing worth keeping, or refuse for
# themselves (page-kind).
_ALLOWED_UNSTORED = ("/load", "/reload-ocr", "/rotate", "/undo", "/redo", "/selection", "/page-kind")


def guard_review_write(
    request: Request,
    store: Annotated[LabelerPageStore | None, Depends(get_page_store_optional)],
) -> None:
    """Admit the request's provenance tier against the page's folded log.

    Routes without a ``page_index`` path parameter, and safe methods, pass
    through. Bulk routes that name pages in the body admit each page themselves.
    """
    if request.method not in _MUTATING or store is None:
        return
    raw_index = request.path_params.get("page_index")
    if raw_index is None:
        return
    page_index = int(raw_index)
    existing = LabelProvenanceLog(store.project_dir).page_state(page_index)
    admit_review_write(existing=existing, incoming=current_review_write())
    pstate = get_project_state(request).get_page_state(page_index)
    if (
        pstate is not None
        and pstate.page_record is not None
        and pstate.page_id is None
        and not request.url.path.endswith(_ALLOWED_UNSTORED)
    ):
        raise HTTPException(
            status_code=503,
            detail=f"page {page_index + 1} is not saved in the event store; reload or re-OCR it",
        )


__all__ = ["guard_review_write"]
