"""Wave 1: list_exports reads manifest; CLI export is store-first."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from pdomain_book_tools.ocr.page import Page
from PIL import Image

from pdomain_ocr_labeler_spa.adapters.ocr.local_doctr import _ingest_ocr_result
from pdomain_ocr_labeler_spa.api._page_content import load_page_from_store
from pdomain_ocr_labeler_spa.api.typography import (
    TYPOGRAPHY_TAXONOMY,
    TypographyCorrectionBatchRequest,
    append_typography_corrections_batch,
)
from pdomain_ocr_labeler_spa.bootstrap import build_app
from pdomain_ocr_labeler_spa.core.jobs.handlers import export as export_handler
from pdomain_ocr_labeler_spa.core.jobs.handlers.export import ExportPublicationError, _write_export_manifest
from pdomain_ocr_labeler_spa.core.jobs.handlers.export_cli import ExportGateError, _run_export
from pdomain_ocr_labeler_spa.core.label_provenance import LabelProvenanceLog
from pdomain_ocr_labeler_spa.core.models import PageSource, Project
from pdomain_ocr_labeler_spa.core.page_state import PageLoadOutcome, save_page_content_to_store
from pdomain_ocr_labeler_spa.core.persistence.book_labeling_manifest import (
    load_book_labeling_manifest_directory,
)
from pdomain_ocr_labeler_spa.core.persistence.book_labeling_session import BookLabelingSession
from pdomain_ocr_labeler_spa.core.persistence.page_store import LabelerPageStore
from pdomain_ocr_labeler_spa.core.project_state import PageState, ProjectState
from pdomain_ocr_labeler_spa.core.typography_review import ImportedTextBinding, ImportedTextValidationLog
from pdomain_ocr_labeler_spa.settings import Settings
from tests.unit.core.persistence.test_book_labeling_session import _write_book


def _bbox(x0: int, y0: int, x1: int, y1: int) -> dict[str, object]:
    return {
        "top_left": {"x": x0, "y": y0},
        "bottom_right": {"x": x1, "y": y1},
        "is_normalized": False,
    }


def _word(text: str, x0: int, y0: int) -> dict[str, object]:
    return {
        "type": "Word",
        "text": text,
        "ground_truth_text": text,
        "bounding_box": _bbox(x0, y0, x0 + 40, y0 + 18),
    }


def _make_page() -> Page:
    words = [_word("the", 10, 8), _word("cat", 60, 8)]
    line = {
        "type": "Block",
        "child_type": "WORDS",
        "items": words,
        "bounding_box": _bbox(5, 5, 190, 30),
    }
    para = {
        "type": "Block",
        "child_type": "BLOCKS",
        "items": [line],
        "bounding_box": _bbox(5, 5, 190, 60),
    }
    return Page.from_dict(
        {
            "width": 200,
            "height": 300,
            "page_index": 0,
            "bounding_box": _bbox(0, 0, 200, 300),
            "items": [para],
        }
    )


def _write_real_png(path: Path, *, width: int = 200, height: int = 300) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    Image.new("RGB", (width, height), "white").save(path)


def _make_settings(tmp_path: Path, *, data_root: Path, projects_root: Path) -> Settings:
    return Settings(  # type: ignore[call-arg]
        host="127.0.0.1",
        port=8080,
        config_root=tmp_path / "config",
        data_root=data_root,
        cache_root=tmp_path / "cache",
        mode="api_only",
        source_projects_root=projects_root,
    )


def _seed_store_saved_page(
    project_dir: Path, project: Project, *, with_typography_review: bool = True
) -> None:
    """OCR-ingest page 0 then save fully-validated content (and optional 9-label typography review)."""
    store = LabelerPageStore(project_dir=project_dir)
    try:
        page = _make_page()
        agg = _ingest_ocr_result(
            page=page,
            image_bytes=(project_dir / "001.png").read_bytes(),
            page_index=0,
            store=store,
            project=project,
        )
        page_id = agg.record.page_id
        loaded = load_page_from_store(store, page_id)
        assert loaded is not None
        for w in loaded.words:
            labels = list(getattr(w, "word_labels", None) or [])
            if "validated" not in labels:
                labels.append("validated")
            w.word_labels = labels
        save_page_content_to_store(page_id=page_id, page=loaded, store=store)
        if with_typography_review:
            state = ProjectState()
            state.set_loaded_project(project)
            state.set_page_state(
                0,
                state.get_page_state(0) or _page_state_with_page(page_index=0, page=loaded),
            )
            batch_resp = append_typography_corrections_batch(
                project.project_id,
                0,
                TypographyCorrectionBatchRequest(mark_remaining_regular=True),
                state=state,
            )
            assert batch_resp.review.complete is True
    finally:
        store.close()


def _page_state_with_page(*, page_index: int, page: Page) -> PageState:
    return PageState(
        page_index=page_index,
        page_record=PageLoadOutcome(page_index=page_index, source=PageSource.FILESYSTEM, payload=page),
    )


@pytest.mark.integration
def test_list_exports_reads_doctr_manifest(tmp_path: Path) -> None:
    """Wave 1.1: GET .../exports returns remapped row from disk manifest."""
    data_root = tmp_path / "data"
    data_root.mkdir()
    projects_root = tmp_path / "projects"
    projects_root.mkdir()
    (projects_root / "book1").mkdir()
    (projects_root / "book1" / "001.png").write_bytes(b"\x00")

    export_root = data_root / "doctr-export"
    export_root.mkdir()
    _write_export_manifest(
        export_root=export_root,
        project_id="book1",
        exported_at="2026-07-21T12:00:00+00:00",
        page_count=3,
        task_stats=[
            SimpleNamespace(task="detection", item_count=10),
            SimpleNamespace(task="recognition", item_count=8),
        ],
    )

    settings = _make_settings(tmp_path, data_root=data_root, projects_root=projects_root)
    app = build_app(settings)
    with TestClient(app) as client:
        resp = client.get("/api/projects/book1/exports")
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert len(body) == 1
        row = body[0]
        assert "2026-07-21" in row["created_at"]
        assert row["page_count"] == 3
        assert row["scope"] == "project"
        assert row["job_id"].startswith("doctr-export:book1:")
        assert row["tasks"]["detection"]["item_count"] == 10

        empty = client.get("/api/projects/other/exports")
        assert empty.status_code == 200
        assert empty.json() == []


@pytest.mark.integration
@pytest.mark.parametrize(
    "manifest_text",
    [
        "{not json",
        "[]",
        json.dumps({"projects": []}),
        json.dumps({"projects": {"book1": "not an entry"}}),
        json.dumps({"projects": {"book1": {"page_count": 3}}}),
    ],
)
def test_list_exports_reports_an_unreadable_manifest(tmp_path: Path, manifest_text: str) -> None:
    data_root = tmp_path / "data"
    export_root = data_root / "doctr-export"
    export_root.mkdir(parents=True)
    (export_root / "manifest.json").write_text(manifest_text, encoding="utf-8")
    projects_root = tmp_path / "projects"
    projects_root.mkdir()

    settings = _make_settings(tmp_path, data_root=data_root, projects_root=projects_root)
    with TestClient(build_app(settings)) as client:
        resp = client.get("/api/projects/book1/exports")

    assert resp.status_code == 500, resp.text
    assert resp.json()["error"] == "export_history_unreadable"


@pytest.mark.integration
def test_list_exports_is_empty_when_another_project_owns_the_manifest(tmp_path: Path) -> None:
    data_root = tmp_path / "data"
    export_root = data_root / "doctr-export"
    export_root.mkdir(parents=True)
    (export_root / "manifest.json").write_text(json.dumps({"projects": {"other": {}}}), encoding="utf-8")
    projects_root = tmp_path / "projects"
    projects_root.mkdir()

    settings = _make_settings(tmp_path, data_root=data_root, projects_root=projects_root)
    with TestClient(build_app(settings)) as client:
        resp = client.get("/api/projects/book1/exports")

    assert resp.status_code == 200, resp.text
    assert resp.json() == []


@pytest.mark.integration
def test_cli_export_store_first_non_zero_pages(tmp_path: Path) -> None:
    """Wave 1.5: SPA store-only save → CLI export yields non-zero pages."""
    project_dir = tmp_path / "book1"
    data_root = tmp_path / "data"
    data_root.mkdir()
    _write_real_png(project_dir / "001.png")

    project = Project(
        project_id="book1",
        project_root=project_dir,
        image_paths=[project_dir / "001.png"],
        ground_truth_map={},
        total_pages=1,
    )
    _seed_store_saved_page(project_dir, project)

    count = asyncio.run(
        _run_export(
            data_root=data_root,
            project_id="book1",
            style_filters=[],
            component_filter=None,
            detection_only=False,
            recognition_only=False,
            classification=False,
            page_index=None,
            project_root=project_dir,
        )
    )
    assert count >= 1, f"CLI store-first exported {count} pages (expected >= 1)"

    manifest = data_root / "doctr-export" / "manifest.json"
    assert manifest.is_file(), "CLI must write doctr-export manifest"
    data = json.loads(manifest.read_text(encoding="utf-8"))
    assert "book1" in data.get("projects", {})
    assert data["projects"]["book1"]["page_count"] >= 1
    assert data["projects"]["book1"]["tasks"]["detection"]["item_count"] == 2
    assert data["projects"]["book1"]["tasks"]["recognition"]["item_count"] == 2


def test_cli_eval_manifest_failure_preserves_prior_dataset(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project_dir = tmp_path / "book1"
    data_root = tmp_path / "data"
    image = project_dir / "001.png"
    _write_real_png(image)
    project = Project(
        project_id="book1",
        project_root=project_dir,
        image_paths=[image],
        ground_truth_map={},
        total_pages=1,
    )
    _seed_store_saved_page(project_dir, project)

    export_root = data_root / "doctr-export-validation"
    prior_output = export_root / "book1"
    prior_output.mkdir(parents=True)
    prior_label = prior_output / "existing.txt"
    _ = prior_label.write_bytes(b"old gold data")
    assert _write_export_manifest(
        export_root=export_root,
        project_id="book1",
        exported_at="2026-12-16T00:00:00Z",
        page_count=1,
        task_stats=[],
    )
    manifest = export_root / "manifest.json"
    prior_manifest = manifest.read_bytes()
    write_json = export_handler.write_json_atomic

    def fail_manifest(path: Path, data: object) -> None:
        if path == manifest:
            raise OSError("manifest write failed")
        write_json(path, data)

    monkeypatch.setattr(export_handler, "write_json_atomic", fail_manifest)
    with pytest.raises(ExportPublicationError, match="could not write DocTR export manifest"):
        asyncio.run(
            _run_export(
                data_root=data_root,
                project_id="book1",
                style_filters=[],
                component_filter=None,
                detection_only=False,
                recognition_only=False,
                classification=False,
                page_index=0,
                project_root=project_dir,
                dataset_split="validation",
            )
        )

    assert tuple(prior_output.iterdir()) == (prior_label,)
    assert prior_label.read_bytes() == b"old gold data"
    assert manifest.read_bytes() == prior_manifest
    assert LabelProvenanceLog(project_dir).page_state(0).eval_role is None
    assert not list(data_root.glob(".doctr-export-*"))


@pytest.mark.integration
def test_cli_export_blocks_unreviewed_typography_in_store_project(tmp_path: Path) -> None:
    """REQ-5: CLI export refuses text-validated pages whose 9-label typography review is incomplete."""
    project_dir = tmp_path / "book_unreviewed"
    data_root = tmp_path / "data"
    data_root.mkdir()
    _write_real_png(project_dir / "001.png")

    project = Project(
        project_id="book_unreviewed",
        project_root=project_dir,
        image_paths=[project_dir / "001.png"],
        ground_truth_map={},
        total_pages=1,
    )
    _seed_store_saved_page(project_dir, project, with_typography_review=False)

    with pytest.raises(ExportGateError, match="text and typography review must be complete before export"):
        asyncio.run(
            _run_export(
                data_root=data_root,
                project_id="book_unreviewed",
                style_filters=[],
                component_filter=None,
                detection_only=False,
                recognition_only=False,
                classification=False,
                page_index=None,
                project_root=project_dir,
            )
        )

    assert not (data_root / "doctr-export" / "book_unreviewed").exists()
    assert not (data_root / "doctr-export" / "manifest.json").exists()


def _seed_book_manifest_page(book_root: Path, project: Project) -> None:
    """Seed one validated OCR page into LabelerPageStore for a prepared book."""
    state = ProjectState()
    state.set_loaded_project(
        project, book_labeling_session=BookLabelingSession(load_book_labeling_manifest_directory(book_root))
    )
    store = LabelerPageStore(project_dir=book_root)
    try:
        lease = state.open_labeling_page(0)
        assert lease is not None
        try:
            image_bytes = Path(f"/proc/self/fd/{lease.image_descriptor}").read_bytes()
            bbox = {
                "top_left": {"x": 0, "y": 0},
                "bottom_right": {"x": 1, "y": 1},
                "is_normalized": False,
            }
            page = Page.from_dict(
                {
                    "width": 1,
                    "height": 1,
                    "page_index": 0,
                    "bounding_box": bbox,
                    "items": [
                        {
                            "type": "Block",
                            "child_type": "BLOCKS",
                            "bounding_box": bbox,
                            "items": [
                                {
                                    "type": "Block",
                                    "child_type": "WORDS",
                                    "bounding_box": bbox,
                                    "items": [
                                        {
                                            "type": "Word",
                                            "text": "x",
                                            "ground_truth_text": "x",
                                            "word_labels": ["validated"],
                                            "bounding_box": bbox,
                                        }
                                    ],
                                }
                            ],
                        }
                    ],
                }
            )
            agg = _ingest_ocr_result(
                page=page, image_bytes=image_bytes, page_index=0, store=store, project=project
            )
            loaded = load_page_from_store(store, agg.record.page_id)
            assert loaded is not None
            for word in loaded.words:
                word.word_labels = ["validated"]
            save_page_content_to_store(page_id=agg.record.page_id, page=loaded, store=store)
        finally:
            lease.close()
    finally:
        store.close()
        state.clear()


def _review_book_manifest_page(book_root: Path, project: Project) -> None:
    """Complete imported text validation and 9-label typography review on page 0."""
    review_state = ProjectState()
    review_state.set_loaded_project(
        project, book_labeling_session=BookLabelingSession(load_book_labeling_manifest_directory(book_root))
    )
    try:
        lease = review_state.open_labeling_page(0)
        assert lease is not None
        try:
            with review_state.bind_labeling_page(0, lease):
                bundle = lease.bundle
                assert bundle.bundle_id is not None
                text_log = ImportedTextValidationLog(book_root, corpus_root=book_root.parent)
                for word in bundle.words:
                    binding = ImportedTextBinding(
                        bundle_id=bundle.bundle_id,
                        page_id=bundle.page_id,
                        page_sha256=bundle.page_sha256,
                        page_head_sha256=bundle.page_head_sha256,
                        word_id=word.word_id,
                        text=word.text,
                        text_sha256=word.text_sha256,
                    )
                    head = text_log.head(binding)
                    _ = text_log.append(binding, validated=True, expected_head=head.head_token)
                batch = append_typography_corrections_batch(
                    project.project_id,
                    0,
                    TypographyCorrectionBatchRequest(mark_remaining_regular=True),
                    state=review_state,
                )
                assert batch.review.complete is True
        finally:
            lease.close()
    finally:
        review_state.clear()


@pytest.mark.integration
def test_cli_export_book_manifest_enforces_sealed_lease_and_typography_gate(tmp_path: Path) -> None:
    """REQ-1 + REQ-5: CLI export supports book-labeling-manifest via sealed leases and typography gate."""
    book_root = tmp_path / "projectIDcli"
    data_root = tmp_path / "data"
    data_root.mkdir()
    manifest = _write_book(book_root, page_count=2, valid_images=True, taxonomy=TYPOGRAPHY_TAXONOMY)
    project_id = manifest.book_id.split(":")[-1]
    project = Project(
        project_id=project_id,
        project_root=book_root,
        image_paths=[
            book_root / Path(page.materialization_relative_path) / "image.png" for page in manifest.pages
        ],
        ground_truth_map={},
        source_lib="pdomain-book-labeling-manifest",
        total_pages=len(manifest.pages),
    )
    _seed_book_manifest_page(book_root, project)

    # Blocked before typography review completes.
    with pytest.raises(ExportGateError, match="text and typography review must be complete before export"):
        asyncio.run(
            _run_export(
                data_root=data_root,
                project_id=project_id,
                style_filters=[],
                component_filter=None,
                detection_only=False,
                recognition_only=False,
                classification=False,
                page_index=0,
                project_root=book_root,
            )
        )

    _review_book_manifest_page(book_root, project)

    # Happy path: exports via sealed lease frozen into BlobStore.
    count = asyncio.run(
        _run_export(
            data_root=data_root,
            project_id=project_id,
            style_filters=[],
            component_filter=None,
            detection_only=False,
            recognition_only=False,
            classification=False,
            page_index=0,
            project_root=book_root,
        )
    )
    assert count == 1
    export_dir = data_root / "doctr-export" / project_id / "all"
    assert (export_dir / "detection" / "labels.json").is_file()
    assert (export_dir / "recognition" / "labels.json").is_file()

    # Tampered page materialization is refused by CLI export.
    (book_root / manifest.pages[0].materialization_relative_path / "materialization.json").write_bytes(
        b"{}\n"
    )
    with pytest.raises(ExportGateError, match="invalid_labeling_page"):
        asyncio.run(
            _run_export(
                data_root=data_root,
                project_id=project_id,
                style_filters=[],
                component_filter=None,
                detection_only=False,
                recognition_only=False,
                classification=False,
                page_index=0,
                project_root=book_root,
            )
        )
