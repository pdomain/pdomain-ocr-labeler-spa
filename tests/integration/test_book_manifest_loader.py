"""End-to-end lazy opening for producer-shaped PGDP book materializations."""

from __future__ import annotations

import json
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier

from fastapi.testclient import TestClient
from pdomain_book_tools.ocr.page import Page

from pdomain_ocr_labeler_spa.adapters.ocr.local_doctr import _ingest_ocr_result
from pdomain_ocr_labeler_spa.api._page_content import load_page_from_store
from pdomain_ocr_labeler_spa.api.typography import TYPOGRAPHY_TAXONOMY, typography_page_review
from pdomain_ocr_labeler_spa.bootstrap import build_app
from pdomain_ocr_labeler_spa.core.page_state import save_page_content_to_store
from pdomain_ocr_labeler_spa.settings import Settings
from tests.unit.core.persistence.test_book_labeling_session import _write_book


def _settings(tmp_path: Path, projects_root: Path) -> Settings:
    return Settings(
        host="127.0.0.1",
        port=8080,
        config_root=tmp_path / "config",
        data_root=tmp_path / "data",
        cache_root=tmp_path / "cache",
        mode="api_only",
        no_prefetch=True,
        source_projects_root=projects_root,
    )


def test_loads_and_navigates_a_lazy_319_page_pgdp_book(tmp_path: Path) -> None:
    """Loading pins book metadata; requests open only their verified page lease."""
    projects_root = tmp_path / "projects"
    projects_root.mkdir()
    book_root = projects_root / "projectID643ab41f2b9e6"
    manifest = _write_book(book_root, page_count=319, valid_images=True)
    app = build_app(_settings(tmp_path, projects_root))

    with TestClient(app) as client:
        response = client.post("/api/projects/load", json={"project_root": str(book_root)})
        assert response.status_code == 200, response.text
        project = response.json()["project"]
        assert project["total_pages"] == 319
        assert len(project["image_paths"]) == 319

        state = app.state.project_state
        assert state.labeling_bundle is None
        assert state.book_page_cache_size == 1

        page_zero_image = client.get(f"/api/projects/{project['project_id']}/pages/0/image")
        assert page_zero_image.status_code == 200, page_zero_image.text
        assert page_zero_image.headers["content-type"] == "image/jpeg"

        page_one_image = client.get(f"/api/projects/{project['project_id']}/pages/1/image")
        assert page_one_image.status_code == 200, page_one_image.text
        assert page_one_image.headers["content-type"] == "image/jpeg"
        assert page_zero_image.content != page_one_image.content
        assert state.book_page_cache_size <= 3

        worklist = client.get(f"/api/projects/{project['project_id']}/pages/1/typography/worklist")
        assert worklist.status_code == 200, worklist.text
        assert worklist.json()["bundle_id"] == manifest.pages[1].labeling_bundle_id

        direct_review = typography_page_review(project["project_id"], 1, state)
        assert direct_review.page_index == 1
        assert state.labeling_bundle is None

        rotation = client.post(
            f"/api/projects/{project['project_id']}/pages/1/rotate",
            json={"degrees": 90},
        )
        assert rotation.status_code == 422
        assert rotation.json()["error"] == "book_source_rotation_unsupported"

        all_rotation = client.post(
            f"/api/projects/{project['project_id']}/auto-rotate-all",
            json={"method": "layout", "overwrite_manual": False},
        )
        assert all_rotation.status_code == 422
        assert all_rotation.json()["error"] == "book_source_rotation_unsupported"

        export = client.post(
            f"/api/projects/{project['project_id']}/export",
            json={"scope": "all_validated"},
        )
        assert export.status_code == 202, export.text
        assert export.json()["job_id"]

        unpersisted_current_export = client.post(
            f"/api/projects/{project['project_id']}/export",
            json={"scope": "current", "page_index": 0},
        )
        assert unpersisted_current_export.status_code == 409
        assert (
            unpersisted_current_export.json()["detail"]
            == "current page must be persisted and text-validated before export"
        )

        tampered_page = book_root / manifest.pages[2].materialization_relative_path / "materialization.json"
        tampered_page.write_bytes(b"{}\n")
        invalid_page = client.get(f"/api/projects/{project['project_id']}/pages/2/image")
        assert invalid_page.status_code == 422
        assert invalid_page.json()["error"] == "http_422"
        assert state.labeling_bundle is None
        assert client.get(f"/api/projects/{project['project_id']}/pages/1/image").status_code == 200


def test_source_text_reads_verified_sources_before_ocr(tmp_path: Path) -> None:
    """The source preview has a sealed page lease but never needs an OCR page record."""
    projects_root = tmp_path / "projects"
    projects_root.mkdir()
    book_root = projects_root / "book"
    _write_book(book_root, page_count=2, valid_images=True)
    app = build_app(_settings(tmp_path, projects_root))

    with TestClient(app) as client:
        loaded = client.post("/api/projects/load", json={"project_root": str(book_root)})
        assert loaded.status_code == 200, loaded.text
        project_id = loaded.json()["project"]["project_id"]
        response = client.get(f"/api/projects/{project_id}/pages/1/source-text")

        assert response.status_code == 200, response.text
        payload = response.json()
        assert payload["available"] is True
        assert payload["f2"] == {"raw_text": "x", "visible_text": "x"}
        assert payload["p3"] == {"raw_text": "x", "visible_text": "x"}
        assert payload["consolidated"] is None
        assert app.state.project_state.get_page_state(1) is None


def test_simultaneous_book_leases_keep_page_descriptors_independent(tmp_path: Path) -> None:
    """One request's page lease cannot invalidate another request's descriptor."""
    projects_root = tmp_path / "projects"
    projects_root.mkdir()
    book_root = projects_root / "book"
    _write_book(book_root, page_count=2, valid_images=True)
    app = build_app(_settings(tmp_path, projects_root))

    with TestClient(app) as client:
        response = client.post("/api/projects/load", json={"project_root": str(book_root)})
        assert response.status_code == 200, response.text
        state = app.state.project_state
        barrier = Barrier(2)

        def read_page(index: int) -> bytes:
            lease = state.open_labeling_page(index)
            assert lease is not None
            try:
                barrier.wait()
                return Path(f"/proc/self/fd/{lease.image_descriptor}").read_bytes()
            finally:
                lease.close()

        with ThreadPoolExecutor(max_workers=2) as executor:
            page_zero, page_one = tuple(executor.map(read_page, (0, 1)))

    assert page_zero != page_one


def _make_validated_book_page(page_index: int, *, width: int = 1, height: int = 1) -> Page:
    bbox = {
        "top_left": {"x": 0, "y": 0},
        "bottom_right": {"x": width, "y": height},
        "is_normalized": False,
    }
    page_bbox = {
        "top_left": {"x": 0, "y": 0},
        "bottom_right": {"x": width, "y": height},
        "is_normalized": False,
    }
    return Page.from_dict(
        {
            "width": width,
            "height": height,
            "page_index": page_index,
            "bounding_box": page_bbox,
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


def _seed_validated_book_page_in_store(client: TestClient, *, page_index: int) -> None:
    app = client.app  # type: ignore[attr-defined]
    state = app.state.project_state
    project = state.loaded_project
    store = app.state.page_store
    assert project is not None and store is not None
    lease = state.open_labeling_page(page_index)
    assert lease is not None
    try:
        image_bytes = Path(f"/proc/self/fd/{lease.image_descriptor}").read_bytes()
    finally:
        lease.close()
    agg = _ingest_ocr_result(
        page=_make_validated_book_page(page_index),
        image_bytes=image_bytes,
        page_index=page_index,
        store=store,
        project=project,
    )
    loaded = load_page_from_store(store, agg.record.page_id)
    assert loaded is not None
    for word in loaded.words:
        word.word_labels = ["validated"]
    save_page_content_to_store(page_id=agg.record.page_id, page=loaded, store=store)


def _complete_book_page_review(client: TestClient, *, project_id: str, page_index: int) -> None:
    worklist = client.get(f"/api/projects/{project_id}/pages/{page_index}/typography/worklist")
    assert worklist.status_code == 200, worklist.text
    for word in worklist.json()["words"]:
        word_id = word["word_id"]
        head_resp = client.get(
            f"/api/projects/{project_id}/pages/{page_index}/typography/words/{word_id}/text-validation"
        )
        assert head_resp.status_code == 200, head_resp.text
        set_resp = client.post(
            f"/api/projects/{project_id}/pages/{page_index}/typography/words/{word_id}/text-validation",
            json={"expected_head": head_resp.json()["head_token"], "validated": True},
        )
        assert set_resp.status_code == 200, set_resp.text
    batch_resp = client.post(
        f"/api/projects/{project_id}/pages/{page_index}/typography/corrections-batch",
        json={"mark_remaining_regular": True},
    )
    assert batch_resp.status_code == 200, batch_resp.text
    assert batch_resp.json()["review"]["complete"] is True


def _wait_for_export_job(client: TestClient, job_id: str) -> dict[str, object]:
    terminal_events = {"complete", "error", "cancelled"}
    with client.stream("GET", f"/api/jobs/{job_id}/events") as sse_resp:
        assert sse_resp.status_code == 200
        raw = b""
        for chunk in sse_resp.iter_raw():
            raw += chunk
            for block in raw.decode().split("\n\n"):
                lines = [line for line in block.strip().splitlines() if line]
                event_type = None
                data = None
                for line in lines:
                    if line.startswith("event: "):
                        event_type = line[len("event: ") :]
                    elif line.startswith("data: "):
                        data = json.loads(line[len("data: ") :])
                if event_type in terminal_events and isinstance(data, dict):
                    return data
    raise AssertionError(f"job {job_id} did not emit a terminal SSE event")


def test_book_manifest_export_freezes_verified_sealed_lease_and_enforces_typography_gate(
    tmp_path: Path,
) -> None:
    """REQ-1: book-labeling-manifest export requires full 9-label review and freezes verified leases."""
    projects_root = tmp_path / "projects"
    projects_root.mkdir()
    book_root = projects_root / "projectID643ab41f2b9e6"
    manifest = _write_book(book_root, page_count=2, valid_images=True, taxonomy=TYPOGRAPHY_TAXONOMY)
    settings = _settings(tmp_path, projects_root)
    app = build_app(settings)

    with TestClient(app) as client:
        loaded = client.post("/api/projects/load", json={"project_root": str(book_root)})
        assert loaded.status_code == 200, loaded.text
        project_id = loaded.json()["project"]["project_id"]
        state = app.state.project_state

        _seed_validated_book_page_in_store(client, page_index=0)

        # Gate 1: persisted & text-validated OCR page still blocked until 9-label typography review finishes.
        blocked = client.post(
            f"/api/projects/{project_id}/export",
            json={"scope": "current", "page_index": 0},
        )
        assert blocked.status_code == 409, blocked.text
        assert blocked.json()["detail"] == "text and typography review must be complete before export"
        assert blocked.json()["review"]["complete"] is False
        assert state.labeling_bundle is None

        # Complete imported text validation + full 9-label typography review.
        _complete_book_page_review(client, project_id=project_id, page_index=0)

        # Happy path: freezes verified sealed lease into BlobStore and exports DocTR dataset.
        export_resp = client.post(
            f"/api/projects/{project_id}/export",
            json={"scope": "current", "page_index": 0},
        )
        assert export_resp.status_code == 202, export_resp.text
        assert state.labeling_bundle is None
        job_id = export_resp.json()["job_id"]
        terminal = _wait_for_export_job(client, job_id)
        assert terminal["status"] == "complete", terminal
        assert terminal["words_exported_detection"] == 1
        assert terminal["words_exported_recognition"] == 1

        export_dir = settings.data_root / "doctr-export" / project_id / "all"
        assert (export_dir / "detection" / "labels.json").is_file()
        assert (export_dir / "recognition" / "labels.json").is_file()
        assert (settings.data_root / "doctr-export" / "manifest.json").is_file()

        # Verify BlobStore contains the exact verified image bytes pinned by the bundle.
        page0_image = book_root / manifest.pages[0].materialization_relative_path / "image.png"
        lease = state.open_labeling_page(0)
        assert lease is not None
        try:
            expected_image_sha = lease.bundle.image_sha256
        finally:
            lease.close()
        blob_file = book_root / ".pd-pages" / "blobs" / expected_image_sha
        assert blob_file.is_file()
        assert blob_file.read_bytes() == page0_image.read_bytes()


def test_book_manifest_export_rejects_tampered_page_before_freeze(tmp_path: Path) -> None:
    """REQ-1: tampering with a prepared book page on disk causes export to refuse with HTTP 422."""
    projects_root = tmp_path / "projects"
    projects_root.mkdir()
    book_root = projects_root / "projectIDtamper"
    manifest = _write_book(book_root, page_count=2, valid_images=True, taxonomy=TYPOGRAPHY_TAXONOMY)
    settings = _settings(tmp_path, projects_root)
    app = build_app(settings)

    with TestClient(app) as client:
        loaded = client.post("/api/projects/load", json={"project_root": str(book_root)})
        assert loaded.status_code == 200, loaded.text
        project_id = loaded.json()["project"]["project_id"]
        state = app.state.project_state

        _seed_validated_book_page_in_store(client, page_index=1)
        _complete_book_page_review(client, project_id=project_id, page_index=1)

        # Evict page 1 from the 3-slot LRU? Even simpler: mutate page 1 materialization before opening it,
        # OR close & reopen the session / test a page not cached. Page 1 was just opened so reload project!
        (book_root / manifest.pages[1].materialization_relative_path / "materialization.json").write_bytes(
            b"{}\n"
        )
        reloaded = client.post("/api/projects/load", json={"project_root": str(book_root)})
        assert reloaded.status_code == 200, reloaded.text

        refused = client.post(
            f"/api/projects/{project_id}/export",
            json={"scope": "current", "page_index": 1},
        )
        assert refused.status_code == 422, refused.text
        assert "invalid_labeling_page" in refused.json()["detail"]
        assert state.labeling_bundle is None
        assert not (settings.data_root / "doctr-export" / project_id).exists()
