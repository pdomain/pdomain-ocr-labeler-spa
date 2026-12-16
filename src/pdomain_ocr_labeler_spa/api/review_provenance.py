"""Refuse a non-gold review write on a human-gold eval page before the route mutates."""

from __future__ import annotations

from typing import Annotated

from fastapi import Depends, Request

from ..core.label_provenance import LabelProvenanceLog, admit_review_write, current_review_write
from ..core.persistence.page_store import LabelerPageStore
from .dependencies import get_page_store_optional

_MUTATING = frozenset({"POST", "PUT", "PATCH", "DELETE"})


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


__all__ = ["guard_review_write"]
