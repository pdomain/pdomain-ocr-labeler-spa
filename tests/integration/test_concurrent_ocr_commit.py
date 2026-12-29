"""Two OCR runs of one page: the losing result must not be committed.

A book-wide ``ocr-all`` job and the adjacent-page prefetch can OCR the same
page at once. Only the result that becomes the in-memory page may become the
page the project index points at, or later saves are written to an aggregate
that a reopened project never reads.
"""

from __future__ import annotations

import importlib
import threading
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, Literal

import pytest
from fastapi.testclient import TestClient

from pdomain_ocr_labeler_spa.adapters.ocr.local_doctr import LocalDoctrPageLoader
from pdomain_ocr_labeler_spa.api.pages import _prefetch_adjacent_pages
from pdomain_ocr_labeler_spa.bootstrap import build_app
from pdomain_ocr_labeler_spa.core.jobs.publication import job_change_broker
from pdomain_ocr_labeler_spa.core.ocr.predictor import PredictorCache
from pdomain_ocr_labeler_spa.core.page_state import ensure_page_model
from pdomain_ocr_labeler_spa.core.persistence.page_store import LabelerPageStore
from tests.integration.test_ocr_all_job import _make_page, _make_settings, _setup_project, _wait_job

if TYPE_CHECKING:
    from pathlib import Path

_PAGE = 1
_TIMEOUT = 10.0


class _GatedDocTR:
    """Stand-in for the DocTR call that holds each run until it is released."""

    def __init__(self) -> None:
        self.entered = [threading.Event(), threading.Event()]
        self.release = [threading.Event(), threading.Event()]
        self._lock = threading.Lock()
        self._calls = 0

    def __call__(self, *_args: object, **_kwargs: object) -> SimpleNamespace:
        with self._lock:
            call = self._calls
            self._calls += 1
        self.entered[call].set()
        assert self.release[call].wait(_TIMEOUT)
        return SimpleNamespace(pages=[_make_page(_PAGE)])


class _NoPredictor(PredictorCache):
    def get_or_create(self, *_args: object, **_kwargs: object) -> Any:
        return object()


def _wire(client_app: Any, project_dir: Path, monkeypatch: pytest.MonkeyPatch, fake: object) -> Any:
    document = importlib.import_module("pdomain_book_tools.ocr.document")
    monkeypatch.setattr(document.Document, "from_image_ocr_via_doctr", fake)
    state = client_app.state.project_state
    loader = LocalDoctrPageLoader(
        project=state.loaded_project,
        predictor_cache=_NoPredictor(),
        detection_key="det",
        recognition_key="rec",
        hf_revision=None,
        store=client_app.state.job_runner.context["page_store"],
    )
    client_app.state.job_runner.context["page_loader"] = loader
    return loader


def _stored_word(project_dir: Path, loader: LocalDoctrPageLoader) -> tuple[str, list[str]]:
    reopened = LabelerPageStore(project_dir=project_dir)
    try:
        fresh = LocalDoctrPageLoader(
            project=loader.project,
            predictor_cache=_NoPredictor(),
            detection_key="det",
            recognition_key="rec",
            hf_revision=None,
            store=reopened,
        )
        outcome = fresh.load_labeled(_PAGE)
        assert outcome is not None
        word = outcome.payload.lines[0].words[0]  # pyright: ignore[reportAttributeAccessIssue]  # payload is object by design
        return word.ground_truth_text, list(word.word_labels)
    finally:
        reopened.close()


@pytest.mark.integration
@pytest.mark.parametrize("first", ["ocr_all", "prefetch"])
@pytest.mark.parametrize("force", [False, True])
def test_edits_survive_ocr_all_racing_prefetch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, force: bool, first: Literal["ocr_all", "prefetch"]
) -> None:
    root, project_dir = _setup_project(tmp_path, page_count=2)
    app = build_app(_make_settings(tmp_path, source_projects_root=root))
    doctr = _GatedDocTR()
    words = f"/api/projects/ocrbook/pages/{_PAGE}/words/0/0"

    with TestClient(app) as client:
        assert client.post("/api/projects/load", json={"project_root": str(project_dir)}).status_code == 200
        loader = _wire(app, project_dir, monkeypatch, doctr)
        runner = app.state.job_runner
        assert job_change_broker(runner) is not None

        response = client.post(
            "/api/projects/ocrbook/ocr-all", json={"force": force, "page_indices": [_PAGE]}
        )
        assert response.status_code == 202, response.text
        job_id = response.json()["job_id"]
        assert doctr.entered[0].wait(_TIMEOUT)
        prefetch = threading.Thread(
            target=_prefetch_adjacent_pages,
            args=(app.state.project_state, runner, app.state.settings, 0),
        )
        prefetch.start()
        assert doctr.entered[1].wait(_TIMEOUT)

        def finish(run: str) -> None:
            if run == "ocr_all":
                doctr.release[0].set()
                assert _wait_job(client, job_id)["status"] == "complete"
            else:
                doctr.release[1].set()
                prefetch.join(_TIMEOUT)
                assert not prefetch.is_alive()

        finish(first)
        edited = client.post(f"{words}/gt", json={"text": "edited"})
        assert edited.status_code == 200, edited.text
        finish("prefetch" if first == "ocr_all" else "ocr_all")
        validated = client.post(f"{words}/validated", json={"validated": True})
        assert validated.status_code == 200, validated.text
        saved = client.post(f"/api/projects/ocrbook/pages/{_PAGE}/save", json={})
        assert saved.status_code == 200, saved.text

    text, labels = _stored_word(project_dir, loader)
    assert text == "edited"
    assert "validated" in labels


@pytest.mark.integration
def test_accepted_ocr_result_is_registered_in_the_project_index(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root, project_dir = _setup_project(tmp_path, page_count=2)
    app = build_app(_make_settings(tmp_path, source_projects_root=root))
    doctr = _GatedDocTR()
    for release in doctr.release:
        release.set()

    with TestClient(app) as client:
        assert client.post("/api/projects/load", json={"project_root": str(project_dir)}).status_code == 200
        loader = _wire(app, project_dir, monkeypatch, doctr)
        assert ensure_page_model(app.state.project_state, _PAGE, loader=loader) is not None

    assert _stored_word(project_dir, loader)[0] == ""
