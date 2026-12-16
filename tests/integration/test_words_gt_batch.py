"""Integration tests for ``POST /api/projects/{id}/pages/{idx}/words/gt-batch`` (REQ-3)."""

from __future__ import annotations

import json
from collections.abc import Iterator
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from pdomain_book_contracts.geometry.bounding_box import BoundingBox
from pdomain_book_tools.ocr.block import Block, BlockCategory, BlockChildType
from pdomain_book_tools.ocr.page import Page
from pdomain_book_tools.ocr.word import Word
from pdomain_ops.page_aggregate import PageAggregate
from pdomain_ops.pages import PageRecord

from pdomain_ocr_labeler_spa.bootstrap import build_app
from pdomain_ocr_labeler_spa.core.page_state import PageLoadOutcome, PageSource
from pdomain_ocr_labeler_spa.core.persistence.page_store import LabelerPageStore
from pdomain_ocr_labeler_spa.core.project_state import PageState
from pdomain_ocr_labeler_spa.settings import Settings


def _make_settings(tmp_path: Path, source_projects_root: Path | None = None) -> Settings:
    return Settings(
        host="127.0.0.1",
        port=8080,
        config_root=tmp_path / "config",
        data_root=tmp_path / "data",
        cache_root=tmp_path / "cache",
        mode="api_only",
        source_projects_root=source_projects_root,
    )


def _make_two_line_page() -> Page:
    line0 = Block(
        items=[
            Word(
                text="teh",
                ground_truth_text="",
                bounding_box=BoundingBox.from_ltrb(10, 10, 50, 30, is_normalized=False),
                ocr_confidence=0.9,
            ),
            Word(
                text="quik",
                ground_truth_text="",
                bounding_box=BoundingBox.from_ltrb(60, 10, 110, 30, is_normalized=False),
                ocr_confidence=0.9,
            ),
        ],
        bounding_box=BoundingBox.from_ltrb(10, 10, 110, 30, is_normalized=False),
        child_type=BlockChildType.WORDS,
        block_category=BlockCategory.LINE,
    )
    line1 = Block(
        items=[
            Word(
                text="fox",
                ground_truth_text="",
                bounding_box=BoundingBox.from_ltrb(10, 40, 50, 60, is_normalized=False),
                ocr_confidence=0.9,
            ),
        ],
        bounding_box=BoundingBox.from_ltrb(10, 40, 50, 60, is_normalized=False),
        child_type=BlockChildType.WORDS,
        block_category=BlockCategory.LINE,
    )
    return Page(
        width=200,
        height=100,
        page_index=0,
        blocks=[line0, line1],
        bounding_box=BoundingBox.from_ltrb(0, 0, 200, 100, is_normalized=False),
    )


@pytest.fixture
def gt_batch_client(tmp_path: Path) -> Iterator[tuple[TestClient, LabelerPageStore]]:
    root = tmp_path / "projects"
    proj = root / "gtbook"
    proj.mkdir(parents=True)
    (proj / "001.png").write_bytes(b"\x89PNG\r\n\x1a\n")
    settings = _make_settings(tmp_path, source_projects_root=root)
    app = build_app(settings)
    with TestClient(app) as client:
        resp = client.post("/api/projects/load", json={"project_root": str(proj)})
        assert resp.status_code == 200, resp.text

        store = app.state.page_store
        assert isinstance(store, LabelerPageStore)
        page = _make_two_line_page()
        page_id = uuid4()
        rec = PageRecord(
            page_id=page_id,
            page_index=0,
            image_path="001.png",
            source="ocr",
        )
        agg = PageAggregate(rec)
        store.save_page(agg)

        app.state.project_state.set_page_state(
            0,
            PageState(
                page_index=0,
                page_id=page_id,
                page_record=PageLoadOutcome(page_index=0, source=PageSource.FILESYSTEM, payload=page),
            ),
        )
        yield client, store


def test_gt_batch_updates_multiple_words_and_persists_once(
    gt_batch_client: tuple[TestClient, LabelerPageStore],
) -> None:
    client, store = gt_batch_client
    pstate = client.app.state.project_state.get_page_state(0)  # type: ignore[attr-defined]
    assert pstate is not None
    gen_before = pstate.generation

    resp = client.post(
        "/api/projects/gtbook/pages/0/words/gt-batch",
        json={
            "validate_updated": True,
            "edits": [
                {"line_index": 0, "word_index": 0, "text": "the"},
                {"line_index": 0, "word_index": 1, "text": "quick", "validated": False},
                {"line_index": 1, "word_index": 0, "text": "fox"},
            ],
        },
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()

    # Single generation bump for the whole batch.
    assert pstate.generation == gen_before + 1

    # Returned PagePayload reflects every updated GT text and validation override.
    words_l0 = body["line_matches"][0]["word_matches"]
    words_l1 = body["line_matches"][1]["word_matches"]
    assert words_l0[0]["ground_truth_text"] == "the"
    assert words_l0[0]["is_validated"] is True
    assert words_l0[1]["ground_truth_text"] == "quick"
    assert words_l0[1]["is_validated"] is False
    assert words_l1[0]["ground_truth_text"] == "fox"
    assert words_l1[0]["is_validated"] is True

    # Reloaded from event store confirms durable persistence.
    assert pstate.page_id is not None
    reloaded_agg = store.get_page(pstate.page_id)
    prov = reloaded_agg.record.provenance
    assert prov is not None and prov.head_id is not None
    head_blob = prov.nodes[prov.head_id].blob_refs[0]
    reloaded_page = Page.from_dict(json.loads(store.blobs.read(head_blob).decode("utf-8")))
    assert reloaded_page.lines[0].words[0].ground_truth_text == "the"
    assert reloaded_page.lines[0].words[1].ground_truth_text == "quick"
    assert reloaded_page.lines[1].words[0].ground_truth_text == "fox"


def test_gt_batch_is_atomic_when_any_target_missing(
    gt_batch_client: tuple[TestClient, LabelerPageStore],
) -> None:
    client, _store = gt_batch_client
    pstate = client.app.state.project_state.get_page_state(0)  # type: ignore[attr-defined]
    assert pstate is not None
    gen_before = pstate.generation

    resp = client.post(
        "/api/projects/gtbook/pages/0/words/gt-batch",
        json={
            "edits": [
                {"line_index": 0, "word_index": 0, "text": "should-not-apply"},
                {"line_index": 9, "word_index": 0, "text": "missing"},
            ]
        },
    )
    assert resp.status_code == 404
    assert resp.json()["error"] == "word_not_found"
    assert pstate.generation == gen_before
    assert pstate.page_record.payload.lines[0].words[0].ground_truth_text == ""


def test_gt_batch_rejects_duplicates_and_forbidden_codepoints_atomically(
    gt_batch_client: tuple[TestClient, LabelerPageStore],
) -> None:
    client, _store = gt_batch_client
    pstate = client.app.state.project_state.get_page_state(0)  # type: ignore[attr-defined]
    assert pstate is not None

    dup = client.post(
        "/api/projects/gtbook/pages/0/words/gt-batch",
        json={
            "edits": [
                {"line_index": 0, "word_index": 0, "text": "one"},
                {"line_index": 0, "word_index": 0, "text": "two"},
            ]
        },
    )
    assert dup.status_code == 400
    assert dup.json()["error"] == "duplicate_word_target"
    assert pstate.page_record.payload.lines[0].words[0].ground_truth_text == ""

    bad_ligature = client.post(
        "/api/projects/gtbook/pages/0/words/gt-batch",
        json={
            "edits": [
                {"line_index": 0, "word_index": 0, "text": "ok"},
                {"line_index": 0, "word_index": 1, "text": "a\ufb01b"},
            ]
        },
    )
    assert bad_ligature.status_code == 400
    assert bad_ligature.json()["error"] == "validation_error"
    assert pstate.page_record.payload.lines[0].words[0].ground_truth_text == ""

    bad_long_s = client.post(
        "/api/projects/gtbook/pages/0/words/gt-batch",
        json={"edits": [{"line_index": 0, "word_index": 0, "text": "\u017feen"}]},
    )
    assert bad_long_s.status_code == 400
    assert bad_long_s.json()["error"] == "validation_error"


def test_gt_batch_empty_edits_and_error_guards(
    gt_batch_client: tuple[TestClient, LabelerPageStore],
) -> None:
    client, _store = gt_batch_client
    pstate = client.app.state.project_state.get_page_state(0)  # type: ignore[attr-defined]
    assert pstate is not None
    gen_before = pstate.generation

    empty = client.post("/api/projects/gtbook/pages/0/words/gt-batch", json={"edits": []})
    assert empty.status_code == 200
    assert pstate.generation == gen_before

    assert client.post("/api/projects/wrong/pages/0/words/gt-batch", json={"edits": []}).status_code == 404
    assert client.post("/api/projects/gtbook/pages/5/words/gt-batch", json={"edits": []}).status_code == 404

    with patch("pdomain_ocr_labeler_spa.api.words._save_to_store_best_effort", return_value=False):
        failed = client.post(
            "/api/projects/gtbook/pages/0/words/gt-batch",
            json={"edits": [{"line_index": 0, "word_index": 0, "text": "the", "validated": True}]},
        )
    assert failed.status_code == 503
    assert failed.json()["error"] == "store_persist_failed"
    # Rollback restored in-memory word text, validation state, and generation.
    assert pstate.generation == gen_before
    assert pstate.page_record.payload.lines[0].words[0].ground_truth_text == ""
    assert "validated" not in (pstate.page_record.payload.lines[0].words[0].word_labels or [])
