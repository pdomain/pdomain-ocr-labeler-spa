"""An OCR result reaches the project index only when it becomes the page.

A book-wide ``ocr-all`` job and the adjacent-page prefetch can OCR the same
page at once. Only the result that becomes the in-memory page may become the
page the project index points at, or later saves are written to an aggregate
that a reopened project never reads.
"""

from __future__ import annotations

import ast
import asyncio
import importlib
import threading
import traceback
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, Literal

import cv2
import pytest
from eventsourcing.application import AggregateNotFoundError
from fastapi.testclient import TestClient
from pdomain_book_contracts.annotation import PageKind

from pdomain_ocr_labeler_spa.adapters.ocr import local_doctr, tesseract
from pdomain_ocr_labeler_spa.adapters.ocr.local_doctr import LocalDoctrPageLoader
from pdomain_ocr_labeler_spa.api import review_provenance, typography
from pdomain_ocr_labeler_spa.api.pages import _prefetch_adjacent_pages
from pdomain_ocr_labeler_spa.bootstrap import build_app
from pdomain_ocr_labeler_spa.core.jobs.publication import job_change_broker
from pdomain_ocr_labeler_spa.core.label_provenance import LabelProvenanceLog
from pdomain_ocr_labeler_spa.core.ocr.predictor import PredictorCache
from pdomain_ocr_labeler_spa.core.page_lineage import lineage_of, project_uuid_for
from pdomain_ocr_labeler_spa.core.page_state import PagePublishError, ensure_page_model
from pdomain_ocr_labeler_spa.core.persistence import atomic
from pdomain_ocr_labeler_spa.core.persistence.page_store import LabelerPageStore
from tests.integration import test_typography_page_hash_granularity as typography_tests
from tests.integration.test_ocr_all_job import _make_page, _make_settings, _setup_project, _wait_job
from tests.integration.test_rotate_job import _make_png

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

_PAGE = 1
_TIMEOUT = 10.0


class _GatedDocTR:
    """Stand-in for the DocTR call that holds each run until it is released."""

    def __init__(self) -> None:
        self.entered = [threading.Event() for _ in range(6)]
        self.release = [threading.Event() for _ in range(6)]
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
    close: Callable[[], None]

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

    client = TestClient(app)
    _ = client.__enter__()
    closed: list[bool] = []

    def close() -> None:
        if not closed:
            closed.append(True)
            client.__exit__(None, None, None)

    try:
        assert client.post("/api/projects/load", json={"project_root": str(project_dir)}).status_code == 200
        loader = _wire(app, monkeypatch, doctr)
        assert ensure_page_model(app.state.project_state, _PAGE, loader=loader) is not None
        # The runner releases the page lease last, whatever the job's outcome.
        monkeypatch.setattr(app.state.job_runner, "_close_labeling_page_lease", lambda _id: settled.set())
        yield _Session(client, app, project_dir, loader, doctr, settled, close)
    finally:
        for release in doctr.release:
            release.set()
        close()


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


def _switch_project(session: _Session) -> Path:
    other = session.project_dir.parent / "other"
    other.mkdir()
    for index in (1, 2):
        (other / f"{index:03d}.png").write_bytes(_make_png(100, 200))
    response = session.client.post("/api/projects/load", json={"project_root": str(other)})
    assert response.status_code == 200, response.text
    return other


def _human_edit(session: _Session, text: str = "human") -> None:
    response = session.client.post(f"{_WORDS}/gt", json={"text": text})
    assert response.status_code == 200, response.text


def _undo(session: _Session) -> None:
    response = session.client.post(f"/api/projects/ocrbook/pages/{_PAGE}/undo", json={})
    assert response.status_code == 200, response.text


def _job(session: _Session, job_id: str) -> dict[str, object]:
    return session.client.get(f"/api/jobs/{job_id}").json()


def _state(session: _Session) -> tuple[tuple[int, int], str, str]:
    """Image size on disk and the stored word's OCR and ground-truth text."""
    text = _stored_word(session.project_dir, session.loader, raw_text=True)[0]
    truth = _stored_word(session.project_dir, session.loader)[0]
    return _image_size(session.image), text, truth


_UNROTATED = (100, 200)


@pytest.mark.integration
def test_project_switch_during_rotation_restores_the_image(session: _Session) -> None:
    _human_edit(session)
    job_id = _start(session, "rotate")
    assert session.doctr.entered[1].wait(_TIMEOUT)
    _switch_project(session)
    session.finish_job()

    assert _job(session, job_id)["status"] == "error", _job(session, job_id)
    assert _state(session) == (_UNROTATED, "ocr0-1", "human")


@pytest.mark.integration
def test_project_switch_stops_auto_rotate(session: _Session) -> None:
    _human_edit(session)
    context = session.app.state.job_runner.context
    context["auto_rotate_ocr_fn"] = _always_sideways
    context["auto_rotate_detect_fn"] = _always_sideways
    job_id = session.submit("auto-rotate-all", {})
    assert session.doctr.entered[1].wait(_TIMEOUT)
    _switch_project(session)
    session.doctr.release[2].set()
    session.finish_job()

    assert _job(session, job_id)["status"] == "error", _job(session, job_id)
    assert session.doctr.calls == 2  # the second page was never started
    assert _image_size(session.project_dir / "001.png") == _UNROTATED
    assert _state(session) == (_UNROTATED, "ocr0-1", "human")


@pytest.mark.integration
def test_shutdown_during_rotation_restores_the_image(
    session: _Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    _human_edit(session)
    _start(session, "rotate")
    assert session.doctr.entered[1].wait(_TIMEOUT)
    runner = session.app.state.job_runner
    stop = runner.stop

    async def stop_then_let_ocr_finish() -> None:
        # ``stop`` cancels the job before it first yields, so the OCR thread
        # is still running when the handler sees the cancellation.
        asyncio.get_running_loop().call_soon(session.doctr.release[1].set)
        await stop()

    monkeypatch.setattr(runner, "stop", stop_then_let_ocr_finish)
    session.close()

    assert _state(session) == (_UNROTATED, "ocr0-1", "human")


@pytest.mark.integration
def test_failed_history_link_keeps_old_labels_reachable(
    session: _Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    _human_edit(session)

    def fail(*_args: object, **_kwargs: object) -> None:
        raise OSError("crash")

    for name in ("mark_superseded", "link_replacement"):
        monkeypatch.setattr(local_doctr, name, fail, raising=False)
    _start(session, "reload-ocr")
    session.finish_job()
    assert _state(session)[1:] == ("ocr1-1", "")

    _undo(session)
    assert _state(session)[1:] == ("ocr0-1", "human")


@pytest.mark.integration
@pytest.mark.parametrize("action", ["reload-ocr", "rotate", "ocr-all", "auto-rotate-all"])
def test_failed_page_save_is_reported(
    session: _Session, monkeypatch: pytest.MonkeyPatch, action: str
) -> None:
    _human_edit(session)
    store = session.app.state.job_runner.context["page_store"]
    with monkeypatch.context() as broken:
        broken.setattr(store, "save_page", _fail_index_write)
        job_id = _start(session, action)
        assert session.doctr.entered[1].wait(_TIMEOUT)
        session.finish_job()

    job = _job(session, job_id)
    assert "project index" in f"{job.get('error_message')} {job.get('result')}", job
    assert _state(session) == (_UNROTATED, "ocr0-1", "human")


@pytest.mark.integration
def test_first_ocr_save_failure_raises(session: _Session, monkeypatch: pytest.MonkeyPatch) -> None:
    session.doctr.release[1].set()
    state = session.app.state.project_state
    store = session.app.state.job_runner.context["page_store"]
    monkeypatch.setattr(store, "save_page", _fail_index_write)

    with pytest.raises(PagePublishError):
        _ = ensure_page_model(state, 0, loader=session.loader)

    assert state.get_page_state(0) is None


@pytest.mark.integration
@pytest.mark.parametrize(
    ("url", "body"),
    [
        (f"{_WORDS}/gt", {"text": "lost"}),
        (f"/api/projects/ocrbook/pages/{_PAGE}/save", {}),
        (f"/api/projects/ocrbook/pages/{_PAGE}/rematch-gt", {}),
    ],
)
def test_page_without_a_stored_id_refuses_writes(
    session: _Session, url: str, body: dict[str, object]
) -> None:
    session.app.state.project_state.get_page_state(_PAGE).page_id = None

    response = session.client.post(url, json=body)

    assert response.status_code == 503, response.text


def _disk_full_on_image_writes(monkeypatch: pytest.MonkeyPatch) -> None:
    real = Path.write_bytes

    def truncate_then_fail(path: Path, data: bytes) -> int:
        if path.suffix != ".png":
            return real(path, data)
        _ = real(path, b"")
        raise OSError(28, "No space left on device")

    def no_space(*_args: object, **_kwargs: object) -> None:
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(Path, "write_bytes", truncate_then_fail)
    monkeypatch.setattr(atomic.os, "fdopen", no_space)


@pytest.mark.integration
@pytest.mark.parametrize("action", ["rotate", "auto-rotate-all"])
@pytest.mark.parametrize("failing", ["first write", "restore"])
def test_full_disk_never_leaves_a_truncated_scan(
    session: _Session, monkeypatch: pytest.MonkeyPatch, action: str, failing: str
) -> None:
    store = session.app.state.job_runner.context["page_store"]
    with monkeypatch.context() as broken:
        broken.setattr(store, "save_project", _fail_index_write)
        if failing == "first write":
            _disk_full_on_image_writes(broken)
        _ = _start(session, action)
        if failing == "restore":
            assert session.doctr.entered[1].wait(_TIMEOUT)
            _disk_full_on_image_writes(broken)
        session.finish_job()

    assert session.image.stat().st_size > 0
    assert _image_size(session.image) == ((200, 100) if failing == "restore" else _UNROTATED)


@pytest.mark.integration
@pytest.mark.parametrize("publish_fails", [False, True])
def test_undo_during_a_rotation_wins(
    session: _Session, monkeypatch: pytest.MonkeyPatch, publish_fails: bool
) -> None:
    _human_edit(session)
    session.doctr.release[1].set()
    _ = _start(session, "rotate")
    assert session.settled.wait(_TIMEOUT)
    session.settled.clear()
    _ = _start(session, "rotate")
    assert session.doctr.entered[2].wait(_TIMEOUT)
    _undo(session)
    after_undo = _state(session)
    with monkeypatch.context() as broken:
        if publish_fails:
            broken.setattr(
                session.app.state.job_runner.context["page_store"], "save_project", _fail_index_write
            )
        session.doctr.release[2].set()
        assert session.settled.wait(_TIMEOUT)

    assert _state(session) == after_undo


@pytest.mark.integration
@pytest.mark.parametrize("action", ["reload-ocr", "rotate", "auto-rotate-all"])
def test_edit_during_reocr_keeps_the_edited_page(session: _Session, action: str) -> None:
    job_id = _start(session, action)
    assert session.doctr.entered[1].wait(_TIMEOUT)
    _human_edit(session, "during")
    session.finish_job()

    assert _state(session) == (_UNROTATED, "ocr0-1", "during")
    job = _job(session, job_id)
    assert job["status"] == "complete", job
    assert job["result"]["kept_edited_indices"] == [_PAGE]


@pytest.mark.integration
def test_selecting_a_word_does_not_count_as_an_edit(session: _Session) -> None:
    _ = _start(session, "reload-ocr")
    assert session.doctr.entered[1].wait(_TIMEOUT)
    response = session.client.post(
        f"/api/projects/ocrbook/pages/{_PAGE}/selection",
        json={"mode": "replace", "selection": {"words": [[0, 0]]}},
    )
    assert response.status_code == 200, response.text
    session.finish_job()

    assert _state(session)[1] == "ocr1-1"


@pytest.mark.integration
def test_load_job_started_before_a_project_reload_is_discarded(session: _Session) -> None:
    state = session.app.state.project_state
    store = session.app.state.job_runner.context["page_store"]
    url = f"/api/projects/ocrbook/pages/{_PAGE}"
    state._page_states.clear()
    proj_uuid = project_uuid_for("ocrbook")
    project_record = store.get_project(proj_uuid)
    project_record.reorder_pages([])
    store.save_project(project_record)

    job_id = session.client.get(url).json()["page_load_job_id"]
    assert job_id
    assert session.doctr.entered[1].wait(_TIMEOUT)
    prefetch = threading.Thread(
        target=_prefetch_adjacent_pages,
        args=(state, session.app.state.job_runner, session.app.state.settings, 0),
    )
    prefetch.start()
    assert session.doctr.entered[2].wait(_TIMEOUT)
    session.doctr.release[2].set()
    prefetch.join(_TIMEOUT)
    _human_edit(session)
    response = session.client.post("/api/projects/load", json={"project_root": str(session.project_dir)})
    assert response.status_code == 200, response.text
    session.finish_job()

    assert _state(session)[1:] == ("ocr2-1", "human")


@pytest.mark.integration
def test_refused_write_does_not_hide_an_edit_from_forced_ocr_all(
    session: _Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    job_id = _start(session, "ocr-all")
    assert session.doctr.entered[1].wait(_TIMEOUT)
    _human_edit(session)
    log = LabelProvenanceLog(session.project_dir)
    log.seal_eval((log.page_state(_PAGE),), "validation", actor="human")
    # The route's early guard refuses a page that is already sealed. Skip it, as
    # if the seal landed between the guard and the save: the route edits, the
    # store refuses, and the route restores the page and sets ``generation`` back.
    with monkeypatch.context() as late_seal:
        late_seal.setattr(review_provenance, "admit_review_write", lambda **_: None)
        refused = session.client.post(
            f"{_WORDS}/gt",
            json={"text": "model"},
            headers={"x-label-actor": "llm", "x-provenance-tier": "llm_silver"},
        )
    assert refused.status_code == 409, refused.text
    session.finish_job()

    assert _state(session)[1:] == ("ocr0-1", "human")
    assert _job(session, job_id)["result"]["kept_edited_indices"] == [_PAGE]


# ── changes made while a re-OCR runs, third round ──────────────────────


class _OrderedLock:
    """Wrap a lock and record a project lock taken under a page lock."""

    def __init__(self, lock: threading.RLock, kind: str, held: threading.local, bad: list[str]) -> None:
        self._lock, self._kind, self._held, self._bad = lock, kind, held, bad

    def __enter__(self) -> None:
        stack: list[str] = self._held.__dict__.setdefault("stack", [])
        if self._kind == "project" and "page" in stack and "project" not in stack:
            self._bad.append("".join(traceback.format_stack(limit=6)))
        _ = self._lock.acquire()
        stack.append(self._kind)

    def __exit__(self, *_exc: object) -> None:
        stack: list[str] = self._held.stack
        del stack[len(stack) - 1 - stack[::-1].index(self._kind)]
        self._lock.release()


def _track_lock_order(state: Any, monkeypatch: pytest.MonkeyPatch) -> list[str]:
    held, bad = threading.local(), []
    get_page_lock = state.get_page_lock
    monkeypatch.setattr(state, "_lock", _OrderedLock(state._lock, "project", held, bad))
    monkeypatch.setattr(
        state, "get_page_lock", lambda index: _OrderedLock(get_page_lock(index), "page", held, bad)
    )
    return bad


@pytest.mark.integration
@pytest.mark.parametrize("action", ["reload-ocr", "rotate", "ocr-all", "auto-rotate-all"])
def test_reocr_takes_the_project_lock_before_a_page_lock(
    session: _Session, monkeypatch: pytest.MonkeyPatch, action: str
) -> None:
    bad = _track_lock_order(session.app.state.project_state, monkeypatch)
    job_id = _start(session, action)
    assert session.doctr.entered[1].wait(_TIMEOUT)
    session.finish_job()

    assert _job(session, job_id)["status"] == "complete"
    assert bad == []


@pytest.mark.integration
def test_prefetch_takes_the_project_lock_before_a_page_lock(
    session: _Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    state = session.app.state.project_state
    state._page_states.clear()
    bad = _track_lock_order(state, monkeypatch)
    session.doctr.release[1].set()

    _prefetch_adjacent_pages(state, session.app.state.job_runner, session.app.state.settings, 0)

    assert bad == []


@pytest.mark.integration
def test_shutdown_while_the_image_is_being_rotated_leaves_it_alone(
    session: _Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    rotation = importlib.import_module("pdomain_book_tools.ocr.rotation")
    rotate_image = rotation.rotate_image
    encoding, finish = threading.Event(), threading.Event()

    def slow_rotate(*args: object) -> object:
        encoding.set()
        assert finish.wait(_TIMEOUT)
        return rotate_image(*args)

    monkeypatch.setattr(rotation, "rotate_image", slow_rotate)
    session.doctr.release[1].set()
    _ = _start(session, "rotate")
    assert encoding.wait(_TIMEOUT)
    runner = session.app.state.job_runner
    stop = runner.stop

    async def stop_then_let_encoding_finish() -> None:
        asyncio.get_running_loop().call_soon(finish.set)
        await stop()

    monkeypatch.setattr(runner, "stop", stop_then_let_encoding_finish)
    session.close()

    assert _image_size(session.image) == _UNROTATED


@pytest.mark.integration
@pytest.mark.parametrize("action", ["ocr-all", "rotate", "reload-ocr"])
def test_edit_on_a_page_opened_after_the_job_started_survives_a_reload(
    session: _Session, action: str
) -> None:
    _human_edit(session)
    session.app.state.project_state._page_states.clear()
    job_id = _start(session, action)
    assert session.doctr.entered[1].wait(_TIMEOUT)
    assert session.client.get(f"/api/projects/ocrbook/pages/{_PAGE}").status_code == 200
    _human_edit(session, "during")
    assert session.client.post(f"/api/projects/ocrbook/pages/{_PAGE}/load").status_code == 200
    session.finish_job()

    assert _job(session, job_id)["status"] == "complete"
    assert _state(session) == (_UNROTATED, "ocr0-1", "during")


@pytest.mark.integration
@pytest.mark.parametrize("route", ["single", "batch", "imported-text"])
def test_typography_review_during_reocr_keeps_the_page(
    session: _Session, monkeypatch: pytest.MonkeyPatch, route: str
) -> None:
    monkeypatch.setattr(typography_tests, "_PROJECT_ID", "ocrbook")
    monkeypatch.setattr(typography_tests, "_PAGE_INDEX", _PAGE)
    job_id = _start(session, "reload-ocr")
    assert session.doctr.entered[1].wait(_TIMEOUT)
    base = f"/api/projects/ocrbook/pages/{_PAGE}/typography"
    word_id = typography_tests._word_id(typography_tests._get_payload(session.client), 0)
    if route == "single":
        response = typography_tests._complete_review(session.client, word_id, source_evidence_id="seed-x")
    elif route == "batch":
        response = session.client.post(
            f"{base}/corrections-batch",
            json={
                "labeler_id": "tester",
                "taxonomy_version": typography.TYPOGRAPHY_TAXONOMY.version,
                "taxonomy_hash": typography.TYPOGRAPHY_TAXONOMY.taxonomy_hash,
                "grapheme_map_version": typography.GRAPHEME_SEGMENTATION_VERSION,
                "overrides": [],
                "mark_remaining_regular": True,
            },
        )
    else:
        # Imported text needs a labeling bundle; stub the log it writes to.
        head = SimpleNamespace(validated=True)
        log = SimpleNamespace(append=lambda *a, **k: head)
        monkeypatch.setattr(typography, "_imported_text_binding", lambda *a: None)
        monkeypatch.setattr(typography, "_imported_text_log", lambda *a: log)
        monkeypatch.setattr(
            typography,
            "_imported_text_response",
            lambda *a: typography.ImportedTextValidationResponse.model_construct(),
        )
        response = session.client.post(
            f"{base}/words/{word_id}/text-validation",
            json={"validated": True, "expected_head": "x" * 64},
        )
    assert response.status_code == 200, response.text
    session.finish_job()

    assert _job(session, job_id)["result"] == {"kept_edited_pages": 1, "kept_edited_indices": [_PAGE]}
    assert _state(session)[1] == "ocr0-1"


@pytest.mark.integration
def test_undo_restores_the_image_when_rotation_metadata_was_not_saved(
    session: _Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    _human_edit(session)
    store = session.app.state.job_runner.context["page_store"]
    save_page = store.save_page

    def fail_rotation_metadata(aggregate: Any) -> object:
        if aggregate.record.rotation_source == "manual":
            raise OSError("disk full")
        return save_page(aggregate)

    monkeypatch.setattr(store, "save_page", fail_rotation_metadata)
    _ = _start(session, "rotate")
    assert session.doctr.entered[1].wait(_TIMEOUT)
    session.finish_job()
    assert _image_size(session.image) != _UNROTATED
    monkeypatch.setattr(store, "save_page", save_page)

    _undo(session)

    assert _state(session) == (_UNROTATED, "ocr0-1", "human")


def _page_kind_on_disk(session: _Session) -> object:
    reopened = LabelerPageStore(project_dir=session.project_dir)
    try:
        loader = LocalDoctrPageLoader(
            project=session.loader.project,
            predictor_cache=_NoPredictor(),
            detection_key="det",
            recognition_key="rec",
            hf_revision=None,
            store=reopened,
        )
        outcome = loader.load_labeled(_PAGE)
        assert outcome is not None
        return getattr(outcome.payload, "page_kind", None)
    finally:
        reopened.close()


@pytest.mark.integration
@pytest.mark.parametrize("action", ["ocr-all", "rotate", "reload-ocr"])
def test_reocr_of_a_page_not_in_memory_keeps_the_confirmed_kind(session: _Session, action: str) -> None:
    kind = next(iter(PageKind))
    confirmed = session.client.post(
        f"/api/projects/ocrbook/pages/{_PAGE}/page-kind", json={"kind": kind.value}
    )
    assert confirmed.status_code == 200, confirmed.text
    session.app.state.project_state._page_states.clear()

    job_id = _start(session, action)
    assert session.doctr.entered[1].wait(_TIMEOUT)
    session.finish_job()

    assert _job(session, job_id)["status"] == "complete"
    assert _page_kind_on_disk(session) == kind


@pytest.mark.integration
@pytest.mark.parametrize(
    "url",
    [f"{_WORDS}/gt", f"{_WORDS}/validated"],
)
def test_refused_write_to_an_unstored_page_changes_nothing(session: _Session, url: str) -> None:
    pstate = session.app.state.project_state.get_page_state(_PAGE)
    pstate.page_id = None
    before = (pstate.generation, pstate.revision, pstate.page_record.payload.lines[0].words[0].to_dict())

    response = session.client.post(url, json={"text": "lost", "validated": True})

    assert response.status_code == 503, response.text
    word = pstate.page_record.payload.lines[0].words[0]
    assert (pstate.generation, pstate.revision, word.to_dict()) == before


@pytest.mark.integration
def test_looking_up_a_page_lock_under_one_takes_no_project_lock(
    session: _Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    state = session.app.state.project_state
    bad = _track_lock_order(state, monkeypatch)

    # Edit routes rebuild the page payload, which locks the page again.
    with state.get_page_lock(_PAGE), state.get_page_lock(_PAGE):
        pass

    assert bad == []


def _project_lock_takers_under_a_page_lock() -> list[str]:
    """``with <page lock>`` blocks, not under the project lock, that call into it."""
    takers = {"open_labeling_page", "leased_labeling_page", "set_page_state", "ensure_page_model"}
    found: list[str] = []
    for path in Path(local_doctr.__file__).parents[2].rglob("*.py"):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if not isinstance(node, ast.With):
                continue
            held = [ast.unparse(item.context_expr) for item in node.items]
            if not any("page_lock" in name for name in held) or "mutation_lock" in held[0]:
                continue
            found += [
                f"{path.name}:{call.lineno}"
                for call in ast.walk(node)
                if isinstance(call, ast.Call) and ast.unparse(call.func).split(".")[-1] in takers
            ]
    return found


def test_no_page_lock_block_calls_into_the_project_lock() -> None:
    assert _project_lock_takers_under_a_page_lock() == []
