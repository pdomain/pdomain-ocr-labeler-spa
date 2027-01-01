"""Integration tests for ``POST /api/projects/{id}/ocr-all`` and ``handle_ocr_all`` (REQ-3)."""

from __future__ import annotations

import json
import threading
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient
from pdomain_book_contracts.annotation import PageKind
from pdomain_book_contracts.geometry.bounding_box import BoundingBox
from pdomain_book_tools.ocr.block import Block, BlockCategory, BlockChildType
from pdomain_book_tools.ocr.page import Page
from pdomain_book_tools.ocr.word import Word

from pdomain_ocr_labeler_spa.bootstrap import build_app
from pdomain_ocr_labeler_spa.core.models import PageSource
from pdomain_ocr_labeler_spa.core.page_state import PageLoadOutcome
from pdomain_ocr_labeler_spa.core.project_state import PageState
from pdomain_ocr_labeler_spa.settings import Settings


def _make_settings(tmp_path: Path, source_projects_root: Path | None = None, **extra: object) -> Settings:
    base: dict[str, object] = {
        "host": "127.0.0.1",
        "port": 8080,
        "config_root": tmp_path / "config",
        "data_root": tmp_path / "data",
        "cache_root": tmp_path / "cache",
        "mode": "api_only",
        "source_projects_root": source_projects_root,
    }
    base.update(extra)
    return Settings(**base)  # type: ignore[arg-type]


def _make_page(page_index: int, *, text: str = "word", page_kind: PageKind | None = None) -> Page:
    word = Word(
        text=f"{text}-{page_index}",
        bounding_box=BoundingBox.from_ltrb(10, 10, 50, 30, is_normalized=False),
        ocr_confidence=0.95,
    )
    line = Block(
        items=[word],
        bounding_box=BoundingBox.from_ltrb(10, 10, 50, 30, is_normalized=False),
        child_type=BlockChildType.WORDS,
        block_category=BlockCategory.LINE,
    )
    page = Page(
        width=200,
        height=100,
        page_index=page_index,
        blocks=[line],
        bounding_box=BoundingBox.from_ltrb(0, 0, 200, 100, is_normalized=False),
    )
    if page_kind is not None:
        page.page_kind = page_kind
    return page


class _FakePageLoader:
    """Deterministic PageLoader double for ocr_all integration tests."""

    def __init__(
        self,
        *,
        cached_pages: set[int] | None = None,
        failing_pages: dict[int, Exception] | None = None,
        gate: threading.Event | None = None,
        on_page_start: threading.Event | None = None,
    ) -> None:
        self.cached_pages = set(cached_pages or ())
        self.failing_pages = dict(failing_pages or {})
        self.gate = gate
        self.on_page_start = on_page_start
        self.ocr_calls: list[tuple[int, PageKind | None]] = []

    def load_labeled(self, page_index: int) -> PageLoadOutcome | None:
        if page_index in self.cached_pages:
            return PageLoadOutcome(
                page_index=page_index,
                source=PageSource.FILESYSTEM,
                payload=_make_page(page_index, text="cached"),
            )
        return None

    def load_cached(self, page_index: int) -> PageLoadOutcome | None:
        return None

    def run_ocr(self, page_index: int, *, page_kind: PageKind | None = None) -> PageLoadOutcome:
        self.ocr_calls.append((page_index, page_kind))
        if self.on_page_start is not None:
            self.on_page_start.set()
        if self.gate is not None:
            self.gate.wait(timeout=5.0)
        if page_index in self.failing_pages:
            raise self.failing_pages[page_index]
        return PageLoadOutcome(
            page_index=page_index,
            source=PageSource.OCR,
            payload=_make_page(page_index, text="ocr", page_kind=page_kind),
        )


def _setup_project(tmp_path: Path, page_count: int = 3) -> tuple[Path, Path]:
    root = tmp_path / "projects"
    proj = root / "ocrbook"
    proj.mkdir(parents=True)
    for idx in range(page_count):
        (proj / f"{idx + 1:03d}.png").write_bytes(b"\x89PNG\r\n\x1a\n")
    return root, proj


def _wait_job(client: TestClient, job_id: str, timeout: float = 10.0) -> dict[str, Any]:
    del timeout
    with client.stream("GET", f"/api/jobs/{job_id}/events") as stream:
        assert stream.status_code == 200
        for raw_line in stream.iter_lines():
            line = raw_line.strip()
            if not line.startswith("data:"):
                continue
            payload = json.loads(line[len("data:") :].strip())
            if payload.get("status") in ("complete", "error", "cancelled") or payload.get("event") in (
                "complete",
                "error",
                "cancelled",
            ):
                break
    resp = client.get(f"/api/jobs/{job_id}")
    assert resp.status_code == 200
    body = resp.json()
    assert body["status"] in ("complete", "error", "cancelled"), body
    return body


def test_ocr_all_runs_cold_pages_skips_warm_and_populates_result(tmp_path: Path) -> None:
    root, proj = _setup_project(tmp_path, page_count=3)
    app = build_app(_make_settings(tmp_path, source_projects_root=root))
    fake_loader = _FakePageLoader(cached_pages={1})
    app.state.job_runner.context["page_loader"] = fake_loader

    with TestClient(app) as client:
        assert client.post("/api/projects/load", json={"project_root": str(proj)}).status_code == 200
        # Page 0 already loaded in memory; page 1 warm in store; page 2 cold.
        app.state.project_state.set_page_state(
            0,
            PageState(
                page_index=0,
                page_record=PageLoadOutcome(
                    page_index=0, source=PageSource.FILESYSTEM, payload=_make_page(0)
                ),
            ),
        )

        resp = client.post("/api/projects/ocrbook/ocr-all")
        assert resp.status_code == 202, resp.text
        job_id = resp.json()["job_id"]

        final = _wait_job(client, job_id)
        assert final["type"] == "ocr_all"
        assert final["status"] == "complete"
        assert final["result"] == {
            "ocr_pages": 1,
            "skipped_pages": 2,
            "skipped_indices": [0, 1],
            "kept_edited_pages": 0,
            "kept_edited_indices": [],
            "failed_pages": 0,
            "failures": [],
        }
        assert [idx for idx, _kind in fake_loader.ocr_calls] == [2]
        assert app.state.project_state.get_page_state(2) is not None


def test_ocr_all_force_reruns_all_pages_and_preserves_confirmed_page_kind(tmp_path: Path) -> None:
    root, proj = _setup_project(tmp_path, page_count=2)
    app = build_app(_make_settings(tmp_path, source_projects_root=root))
    fake_loader = _FakePageLoader()
    app.state.job_runner.context["page_loader"] = fake_loader

    with TestClient(app) as client:
        assert client.post("/api/projects/load", json={"project_root": str(proj)}).status_code == 200
        app.state.project_state.set_page_state(
            0,
            PageState(
                page_index=0,
                page_record=PageLoadOutcome(
                    page_index=0,
                    source=PageSource.OCR,
                    payload=_make_page(0, page_kind=PageKind.TITLE_PAGE),
                ),
            ),
        )

        resp = client.post("/api/projects/ocrbook/ocr-all", json={"force": True})
        assert resp.status_code == 202, resp.text
        final = _wait_job(client, resp.json()["job_id"])
        assert final["status"] == "complete"
        assert final["result"]["ocr_pages"] == 2
        assert final["result"]["skipped_pages"] == 0
        assert fake_loader.ocr_calls == [(0, PageKind.TITLE_PAGE), (1, None)]


def test_ocr_all_subset_page_indices_and_validation_errors(tmp_path: Path) -> None:
    root, proj = _setup_project(tmp_path, page_count=4)
    app = build_app(_make_settings(tmp_path, source_projects_root=root))
    fake_loader = _FakePageLoader()
    app.state.job_runner.context["page_loader"] = fake_loader

    with TestClient(app) as client:
        # No project loaded -> 404
        assert client.post("/api/projects/ocrbook/ocr-all").status_code == 404

        assert client.post("/api/projects/load", json={"project_root": str(proj)}).status_code == 200
        # Wrong project -> 404
        assert client.post("/api/projects/other/ocr-all").status_code == 404
        # Out-of-range page index -> 400
        bad = client.post("/api/projects/ocrbook/ocr-all", json={"page_indices": [0, 99]})
        assert bad.status_code == 400
        assert bad.json()["error"] == "invalid_page_index"
        assert client.post("/api/projects/ocrbook/ocr-all", json={"page_indices": [-1]}).status_code == 400

        # Deduplicated subset preserving order: [3, 1, 3] -> runs 3 then 1.
        resp = client.post("/api/projects/ocrbook/ocr-all", json={"page_indices": [3, 1, 3]})
        assert resp.status_code == 202
        final = _wait_job(client, resp.json()["job_id"])
        assert final["status"] == "complete"
        assert final["result"]["ocr_pages"] == 2
        assert [idx for idx, _ in fake_loader.ocr_calls] == [3, 1]

        # Empty page_indices completes cleanly as no-op.
        empty = client.post("/api/projects/ocrbook/ocr-all", json={"page_indices": []})
        assert empty.status_code == 202
        empty_final = _wait_job(client, empty.json()["job_id"])
        assert empty_final["status"] == "complete"
        assert empty_final["result"]["ocr_pages"] == 0


def test_ocr_all_isolates_per_page_failures_and_curates_errors(tmp_path: Path) -> None:
    root, proj = _setup_project(tmp_path, page_count=3)
    app = build_app(_make_settings(tmp_path, source_projects_root=root))
    fake_loader = _FakePageLoader(failing_pages={1: RuntimeError("/secret/internal/path/corrupt.png")})
    app.state.job_runner.context["page_loader"] = fake_loader

    with TestClient(app) as client:
        assert client.post("/api/projects/load", json={"project_root": str(proj)}).status_code == 200
        resp = client.post("/api/projects/ocrbook/ocr-all")
        assert resp.status_code == 202
        final = _wait_job(client, resp.json()["job_id"])
        assert final["status"] == "complete"
        assert final["result"]["ocr_pages"] == 2
        assert final["result"]["failed_pages"] == 1
        failures = final["result"]["failures"]
        assert len(failures) == 1
        assert failures[0]["page_index"] == 1
        assert "RuntimeError" in failures[0]["error"]
        assert "/secret/internal/path" not in failures[0]["error"]


def test_ocr_all_cooperative_cancellation(tmp_path: Path) -> None:
    root, proj = _setup_project(tmp_path, page_count=4)
    app = build_app(_make_settings(tmp_path, source_projects_root=root))
    started = threading.Event()
    gate = threading.Event()
    fake_loader = _FakePageLoader(gate=gate, on_page_start=started)
    app.state.job_runner.context["page_loader"] = fake_loader

    with TestClient(app) as client:
        assert client.post("/api/projects/load", json={"project_root": str(proj)}).status_code == 200
        resp = client.post("/api/projects/ocrbook/ocr-all")
        assert resp.status_code == 202
        job_id = resp.json()["job_id"]

        assert started.wait(timeout=5.0)
        cancel_resp = client.post(f"/api/jobs/{job_id}/cancel")
        assert cancel_resp.status_code == 200
        gate.set()

        final = _wait_job(client, job_id)
        assert final["status"] == "cancelled"
        assert len(fake_loader.ocr_calls) < 4


def test_ocr_all_acquires_verified_lease_per_page(tmp_path: Path, monkeypatch: Any) -> None:
    root, proj = _setup_project(tmp_path, page_count=2)
    app = build_app(_make_settings(tmp_path, source_projects_root=root))
    fake_loader = _FakePageLoader()
    app.state.job_runner.context["page_loader"] = fake_loader

    leased_pages: list[int] = []

    @contextmanager
    def _track_lease(_state: Any, page_index: int) -> Any:
        leased_pages.append(page_index)
        yield

    monkeypatch.setattr(
        "pdomain_ocr_labeler_spa.core.jobs.handlers.ocr_all.leased_labeling_page",
        _track_lease,
    )

    with TestClient(app) as client:
        assert client.post("/api/projects/load", json={"project_root": str(proj)}).status_code == 200
        resp = client.post("/api/projects/ocrbook/ocr-all")
        assert resp.status_code == 202
        final = _wait_job(client, resp.json()["job_id"])
        assert final["status"] == "complete"
        assert leased_pages == [0, 1]


def test_ocr_all_treats_ocr_cancelled_error_as_cancellation_not_failure(tmp_path: Path) -> None:
    from pdomain_ocr_labeler_spa.adapters.ocr.tesseract import OCRCancelledError

    root, proj = _setup_project(tmp_path, page_count=2)
    app = build_app(_make_settings(tmp_path, source_projects_root=root))
    fake_loader = _FakePageLoader(failing_pages={1: OCRCancelledError("cancelled")})
    app.state.job_runner.context["page_loader"] = fake_loader

    with TestClient(app) as client:
        assert client.post("/api/projects/load", json={"project_root": str(proj)}).status_code == 200
        resp = client.post("/api/projects/ocrbook/ocr-all")
        assert resp.status_code == 202
        final = _wait_job(client, resp.json()["job_id"])
        assert final["result"]["ocr_pages"] == 1
        assert final["result"]["failed_pages"] == 0
        assert final["result"]["failures"] == []
