"""A refused review write puts the stored page back."""

from __future__ import annotations

from uuid import uuid4

from pdomain_ocr_labeler_spa.api import _page_content
from pdomain_ocr_labeler_spa.core.labeler_sidecars import LabelerSidecars, stamp_sidecars_on_page
from pdomain_ocr_labeler_spa.core.models import PageSource
from pdomain_ocr_labeler_spa.core.page_state import PageLoadOutcome
from pdomain_ocr_labeler_spa.core.project_state import PageState


def test_restore_replaces_the_refused_page(monkeypatch) -> None:
    saved = object()
    monkeypatch.setattr(_page_content, "load_page_from_store", lambda _store, _page_id: saved)
    pstate = PageState(page_index=1)
    pstate.page_id = uuid4()
    pstate.generation = 6
    pstate.last_saved_generation = 5
    pstate.page_record = PageLoadOutcome(page_index=1, source=PageSource.OCR, payload="edited")

    _page_content.restore_saved_page_after_isolation(object(), pstate)

    assert pstate.page_record is not None
    assert pstate.page_record.payload is saved
    assert pstate.generation == 5


def test_restore_leaves_memory_when_the_store_has_no_page(monkeypatch) -> None:
    monkeypatch.setattr(_page_content, "load_page_from_store", lambda _store, _page_id: None)
    pstate = PageState(page_index=1)
    pstate.page_id = uuid4()
    pstate.generation = 6
    pstate.last_saved_generation = 5
    pstate.page_record = PageLoadOutcome(page_index=1, source=PageSource.OCR, payload="edited")

    _page_content.restore_saved_page_after_isolation(object(), pstate)

    assert pstate.page_record.payload == "edited"
    assert pstate.generation == 6


def test_restore_puts_the_stored_sidecars_back(monkeypatch) -> None:
    saved = type("SavedPage", (), {})()
    stamp_sidecars_on_page(
        saved,
        LabelerSidecars(
            char_bboxes_map={"0_0": {"x": 1}},
            glyph_annotations_map={"0_0": {"glyph": "a"}},
        ),
    )
    monkeypatch.setattr(_page_content, "load_page_from_store", lambda _store, _page_id: saved)
    pstate = PageState(page_index=1)
    pstate.page_id = uuid4()
    pstate.generation = 6
    pstate.last_saved_generation = 5
    pstate.page_record = PageLoadOutcome(page_index=1, source=PageSource.OCR, payload="edited")
    pstate.char_bboxes_map = {"0_0": {"x": 9}}
    pstate.glyph_annotations_map = {"0_0": {"glyph": "refused"}}

    _page_content.restore_saved_page_after_isolation(object(), pstate)

    assert pstate.char_bboxes_map == {"0_0": {"x": 1}}
    assert pstate.glyph_annotations_map == {"0_0": {"glyph": "a"}}
    assert pstate.source_alignment is None
