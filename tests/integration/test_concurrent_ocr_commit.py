"""An OCR result reaches the project index only when it becomes the page.

A book-wide ``ocr-all`` job and the adjacent-page prefetch can OCR the same
page at once. Only the result that becomes the in-memory page may become the
page the project index points at, or later saves are written to an aggregate
that a reopened project never reads.
"""

from __future__ import annotations

import importlib
import threading
from dataclasses import dataclass
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, Literal

import cv2
import pytest
from eventsourcing.application import AggregateNotFoundError
from fastapi.testclient import TestClient

from pdomain_ocr_labeler_spa.adapters.ocr import tesseract
from pdomain_ocr_labeler_spa.adapters.ocr.local_doctr import LocalDoctrPageLoader
from pdomain_ocr_labeler_spa.api.pages import _prefetch_adjacent_pages
from pdomain_ocr_labeler_spa.bootstrap import build_app
from pdomain_ocr_labeler_spa.core.jobs.publication import job_change_broker
from pdomain_ocr_labeler_spa.core.ocr.predictor import PredictorCache
from pdomain_ocr_labeler_spa.core.page_lineage import lineage_of
from pdomain_ocr_labeler_spa.core.page_state import ensure_page_model
from pdomain_ocr_labeler_spa.core.persistence.page_store import LabelerPageStore
from tests.integration.test_ocr_all_job import _make_page, _make_settings, _setup_project, _wait_job
from tests.integration.test_rotate_job import _make_png

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path

_PAGE = 1
_TIMEOUT = 10.0


class _GatedDocTR:
    """Stand-in for the DocTR call that holds each run until it is released."""

    def __init__(self) -> None:
        self.entered = [threading.Event() for _ in range(3)]
        self.release = [threading.Event() for _ in range(3)]
        self._lock = threading.Lock()
        self.calls = 0

    def __call__(self, *_args: object, **_kwargs: object) -> SimpleNamespace:
        with self._lock:
            call = self.calls
            self.calls += 1
        self.entered[call].set()
        assert self.release[call].wait(_TIMEOUT)
        return SimpleNamespace(pages=[_make_page(_PAGE, text=f"ocr{call}")])


class _NoPredictor(PredictorCache):
    def get_or_create(self, *_args: object, **_kwargs: object) -> Any:
        return object()


def _wire(client_app: Any, monkeypatch: pytest.MonkeyPatch, fake: object) -> Any:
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


def _stored_word(
    project_dir: Path, loader: LocalDoctrPageLoader, *, raw_text: bool = False
) -> tuple[str, list[str]]:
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
        return word.text if raw_text else word.ground_truth_text, list(word.word_labels)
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
        loader = _wire(app, monkeypatch, doctr)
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
        loader = _wire(app, monkeypatch, doctr)
        assert ensure_page_model(app.state.project_state, _PAGE, loader=loader) is not None

    assert _stored_word(project_dir, loader)[0] == ""


_WORDS = f"/api/projects/ocrbook/pages/{_PAGE}/words/0/0"


@dataclass
class _Session:
    """A loaded two-page project whose page 1 already has a stored OCR result."""

    client: TestClient
    app: Any
    project_dir: Path
    loader: LocalDoctrPageLoader
    doctr: _GatedDocTR
    settled: threading.Event

    @property
    def image(self) -> Path:
        return self.project_dir / f"{_PAGE + 1:03d}.png"

    def submit(self, url: str, body: dict[str, object]) -> str:
        response = self.client.post(f"/api/projects/ocrbook/{url}", json=body)
        assert response.status_code == 202, response.text
        return response.json()["job_id"]

    def finish_job(self) -> None:
        self.doctr.release[1].set()
        assert self.settled.wait(_TIMEOUT)

    def use_tesseract(self, monkeypatch: pytest.MonkeyPatch) -> None:
        def recognize(*_args: object, **_kwargs: object) -> object:
            return self.doctr().pages[0]

        monkeypatch.setattr(tesseract, "_recognize", recognize)
        monkeypatch.setattr(tesseract.shutil, "which", str)
        context = self.app.state.job_runner.context
        context["settings"] = context["settings"].model_copy(update={"ocr_engine": "tesseract"})
        del context["page_loader"]

    def edit_save_and_reopen(self) -> str:
        edited = self.client.post(f"{_WORDS}/gt", json={"text": "edited"})
        assert edited.status_code == 200, edited.text
        saved = self.client.post(f"/api/projects/ocrbook/pages/{_PAGE}/save", json={})
        assert saved.status_code == 200, saved.text
        assert _stored_word(self.project_dir, self.loader)[0] == "edited"
        return _stored_word(self.project_dir, self.loader, raw_text=True)[0]


@pytest.fixture
def session(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[_Session]:
    root, project_dir = _setup_project(tmp_path, page_count=2)
    for index in (1, 2):
        (project_dir / f"{index:03d}.png").write_bytes(_make_png(100, 200))
    app = build_app(_make_settings(tmp_path, source_projects_root=root))
    doctr = _GatedDocTR()
    doctr.release[0].set()
    settled = threading.Event()

    with TestClient(app) as client:
        assert client.post("/api/projects/load", json={"project_root": str(project_dir)}).status_code == 200
        loader = _wire(app, monkeypatch, doctr)
        assert ensure_page_model(app.state.project_state, _PAGE, loader=loader) is not None
        # The runner releases the page lease last, whatever the job's outcome.
        monkeypatch.setattr(app.state.job_runner, "_close_labeling_page_lease", lambda _id: settled.set())
        yield _Session(client, app, project_dir, loader, doctr, settled)


def _image_size(path: Path) -> tuple[int, int]:
    image = cv2.imread(str(path))
    assert image is not None
    return image.shape[0], image.shape[1]


def _always_sideways(*_args: object, **_kwargs: object) -> tuple[int, None, None]:
    return 90, None, None


def _start(session: _Session, action: str) -> str:
    context = session.app.state.job_runner.context
    if action == "auto-rotate-all":
        context["auto_rotate_ocr_fn"] = _always_sideways
        turns = iter([0, 90])  # only the second page is sideways
        context["auto_rotate_detect_fn"] = lambda *a, **k: (next(turns), None, None)
        return session.submit("auto-rotate-all", {})
    if action == "rotate":
        return session.submit(f"pages/{_PAGE}/rotate", {"degrees": 90})
    if action == "ocr-all":
        return session.submit("ocr-all", {"force": True, "page_indices": [_PAGE]})
    return session.submit(f"pages/{_PAGE}/reload-ocr", {})


@pytest.mark.integration
@pytest.mark.parametrize(
    ("action", "engine"), [("rotate", "doctr"), ("rotate", "tesseract"), ("auto-rotate-all", "doctr")]
)
def test_cancel_after_rotation_keeps_image_and_page_consistent(
    session: _Session, monkeypatch: pytest.MonkeyPatch, action: str, engine: str
) -> None:
    if engine == "tesseract":
        session.use_tesseract(monkeypatch)
    job_id = _start(session, action)
    assert session.doctr.entered[1].wait(_TIMEOUT)
    assert session.client.post(f"/api/jobs/{job_id}/cancel").status_code == 200
    session.finish_job()

    # DocTR cannot be interrupted, so its result is committed with the rotated
    # image. Tesseract aborts on cancel, so the image is put back.
    size, text = ((100, 200), "ocr0-1") if engine == "tesseract" else ((200, 100), "ocr1-1")
    assert _image_size(session.image) == size
    assert _stored_word(session.project_dir, session.loader, raw_text=True)[0] == text


def _fail_index_write(*_args: object) -> None:
    raise OSError("disk full")


@pytest.mark.integration
@pytest.mark.parametrize(
    ("action", "engine"),
    [
        ("reload-ocr", "doctr"),
        ("reload-ocr", "tesseract"),
        ("ocr-all", "doctr"),
        ("rotate", "doctr"),
        ("auto-rotate-all", "doctr"),
    ],
)
def test_failed_index_write_keeps_the_old_page(
    session: _Session, monkeypatch: pytest.MonkeyPatch, action: str, engine: str
) -> None:
    if engine == "tesseract":
        session.use_tesseract(monkeypatch)
    store = session.app.state.job_runner.context["page_store"]
    with monkeypatch.context() as broken:
        broken.setattr(store, "save_project", _fail_index_write)
        job_id = _start(session, action)
        assert session.doctr.entered[1].wait(_TIMEOUT)
        session.finish_job()

    job = session.client.get(f"/api/jobs/{job_id}").json()
    reported = f"{job.get('error_message')} {job.get('result')}"
    assert "project index" in reported, job
    assert _image_size(session.image) == (100, 200)
    assert session.edit_save_and_reopen() == "ocr0-1"
    old_page_id = session.app.state.project_state.get_page_state(_PAGE).page_id
    lineage = lineage_of(store.get_page(old_page_id))
    assert lineage is None or lineage.superseded_by is None


@pytest.mark.integration
def test_prefetch_survives_a_failed_index_write(session: _Session, monkeypatch: pytest.MonkeyPatch) -> None:
    state = session.app.state.project_state
    state._page_states.clear()
    session.doctr.release[1].set()
    store = session.app.state.job_runner.context["page_store"]
    monkeypatch.setattr(store, "save_project", _fail_index_write)
    monkeypatch.setattr(store, "get_project", _missing_project)

    _prefetch_adjacent_pages(state, session.app.state.job_runner, session.app.state.settings, 0)

    assert state.get_page_state(_PAGE) is None


def _missing_project(*_args: object) -> None:
    raise AggregateNotFoundError


@pytest.mark.integration
def test_load_route_reports_a_failed_index_write(session: _Session, monkeypatch: pytest.MonkeyPatch) -> None:
    session.doctr.release[1].set()
    store = session.app.state.job_runner.context["page_store"]
    monkeypatch.setattr(store, "save_project", _fail_index_write)

    response = session.client.post("/api/projects/ocrbook/pages/0/load")

    assert response.status_code == 500
    assert response.json()["error"] == "page_publish_failed"


@pytest.mark.integration
def test_forced_ocr_all_keeps_a_page_reloaded_while_it_ran(session: _Session) -> None:
    job_id = _start(session, "ocr-all")
    assert session.doctr.entered[1].wait(_TIMEOUT)
    edited = session.client.post(f"{_WORDS}/gt", json={"text": "edited"})
    assert edited.status_code == 200, edited.text
    assert session.client.post(f"/api/projects/ocrbook/pages/{_PAGE}/load").status_code == 200
    session.finish_job()

    assert _stored_word(session.project_dir, session.loader)[0] == "edited"
    result = session.client.get(f"/api/jobs/{job_id}").json()["result"]
    assert result["kept_edited_indices"] == [_PAGE]
    assert result["kept_edited_pages"] == 1
    assert result["skipped_pages"] == 0


@pytest.mark.integration
@pytest.mark.parametrize("engine", ["doctr", "tesseract"])
def test_reload_ocr_publishes_the_new_page(
    session: _Session, monkeypatch: pytest.MonkeyPatch, engine: str
) -> None:
    if engine == "tesseract":
        session.use_tesseract(monkeypatch)
    _start(session, "reload-ocr")
    assert session.doctr.entered[1].wait(_TIMEOUT)
    session.finish_job()

    assert _stored_word(session.project_dir, session.loader, raw_text=True)[0] == "ocr1-1"
    assert session.edit_save_and_reopen() == "ocr1-1"
