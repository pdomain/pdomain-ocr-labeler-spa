"""Give a hand-seeded ``PageState`` the stored page id a loaded page has."""

from __future__ import annotations

from typing import TYPE_CHECKING
from uuid import uuid4

from pdomain_ops.page_aggregate import PageAggregate
from pdomain_ops.pages import PageRecord

if TYPE_CHECKING:
    from pdomain_ocr_labeler_spa.core.persistence.page_store import LabelerPageStore
    from pdomain_ocr_labeler_spa.core.project_state import PageState


def give_stored_page_id(store: LabelerPageStore, pstate: PageState) -> None:
    """Save an empty aggregate for ``pstate`` and record its id.

    Writes to a page with no stored id are refused, so route tests need one.
    """
    page_id = uuid4()
    store.save_page(PageAggregate(PageRecord(page_id=page_id, page_index=pstate.page_index, source="ocr")))
    pstate.page_id = page_id
