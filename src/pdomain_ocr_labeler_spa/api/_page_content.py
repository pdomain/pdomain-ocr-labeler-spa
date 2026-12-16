"""Shared helper: load ``pdomain_book_tools.ocr.page.Page`` from the blob store.

Replaces the old ``lift_envelope_to_page`` call in words.py and
lines_paragraphs.py. After M5b the Page object always lives in the
BlobStore; envelope lifting is gone.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any

from pdomain_ocr_labeler_spa.core.labeler_sidecars import LegacyTypographyPayloadError

if TYPE_CHECKING:
    from pdomain_book_tools.ocr.page import Page

    from pdomain_ocr_labeler_spa.core.persistence.page_store import LabelerPageStore
    from pdomain_ocr_labeler_spa.core.project_state import PageState

log = logging.getLogger(__name__)


def load_page_from_store(
    store: LabelerPageStore,
    page_id: Any,
) -> Page | None:
    """Load the ``Page`` content object for ``page_id`` from BlobStore.

    Stamps ``_labeler_sidecars`` on the returned page when the content blob
    carries a ``labeler_sidecars`` section so callers can hydrate
    ``PageState`` char maps (Wave 0.1).

    Returns ``None`` on ordinary load failures. Removed legacy typography
    payloads raise so callers cannot silently replace stored review data.
    """
    try:
        from pdomain_book_tools.ocr.page import Page

        from pdomain_ocr_labeler_spa.core.labeler_sidecars import (
            parse_content_blob,
            stamp_sidecars_on_page,
        )

        agg = store.get_page(page_id)
        record = agg.record
        if record.provenance is None:
            return None
        head = record.provenance.nodes.get(record.provenance.head_id)
        if head is None or not head.blob_refs:
            return None
        page_json_bytes = store.blobs.read(head.blob_refs[0])
        page_dict, sidecars = parse_content_blob(page_json_bytes)
        page = Page.from_dict(page_dict)
        stamp_sidecars_on_page(page, sidecars)
        return page
    except LegacyTypographyPayloadError:
        raise
    except Exception as exc:  # pragma: no cover - defensive
        log.debug("load_page_from_store: failed for page_id=%s: %s", page_id, exc)
        return None


def restore_saved_page_after_isolation(store: LabelerPageStore, pstate: PageState) -> None:
    """Put the last stored page back when a review write is refused.

    Routes edit the in-memory page before the save. A refused ``llm_silver``
    write must not stay there, or the next allowed human-gold save would
    persist it onto a sealed eval page. The store head is still the pre-edit
    page because the refusal happens before ``save_page``.
    """
    page_id = pstate.page_id
    record = pstate.page_record
    if page_id is None or record is None:
        return
    restored = load_page_from_store(store, page_id)
    if restored is None:
        return
    source = getattr(record, "source", None)
    index = getattr(record, "page_index", None)
    from pdomain_ocr_labeler_spa.core.models import PageSource

    if not isinstance(source, PageSource) or isinstance(index, bool) or not isinstance(index, int):
        return
    from pdomain_ocr_labeler_spa.core.labeler_sidecars import (
        apply_sidecars_from_payload,
        apply_sidecars_to_page_state,
        sidecars_from_page,
    )
    from pdomain_ocr_labeler_spa.core.page_state import PageLoadOutcome

    pstate.page_record = PageLoadOutcome(page_index=index, source=source, payload=restored)
    pstate.generation = pstate.last_saved_generation
    if sidecars_from_page(restored) is not None:
        apply_sidecars_from_payload(pstate, restored)
    else:
        apply_sidecars_to_page_state(pstate, None)


__all__ = ["load_page_from_store", "restore_saved_page_after_isolation"]
