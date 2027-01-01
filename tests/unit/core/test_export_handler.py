"""Tests for core/jobs/handlers/export.py — issue #226.

Acceptance:
- All-validated scope iterates only fully-validated saved pages
- Style subfolder per selected style label; "all" when no filter
- Cancel mid-export: partial output deleted; cancelled SSE event emitted
- WordFilter matches/excludes correctly
"""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from pdomain_ocr_labeler_spa.core.jobs.handlers.export import (
    WordFilter,
    _labeled_project_dir,
    _page_is_validated,
    _page_provenance_for_export,
    _scan_labeled_pages,
    export_output_dir,
    stage_export_output,
)
from pdomain_ocr_labeler_spa.core.label_provenance import (
    LabelProvenanceLog,
    PageProvenance,
    ProvenanceIsolationError,
    plan_export,
)

# ---------------------------------------------------------------------------
# WordFilter
# ---------------------------------------------------------------------------


def _make_word(style_labels=None, word_components=None):
    w = MagicMock()
    w.text_style_labels = style_labels or []
    w.word_components = word_components or []
    return w


def test_word_filter_empty_matches_all() -> None:
    wf = WordFilter()
    assert wf.matches(_make_word())
    assert wf.matches(_make_word(style_labels=["italics"]))


def test_word_filter_style_includes_matching() -> None:
    wf = WordFilter(style_labels=frozenset(["italics"]))
    assert wf.matches(_make_word(style_labels=["italics"]))


def test_word_filter_style_excludes_non_matching() -> None:
    wf = WordFilter(style_labels=frozenset(["italics"]))
    assert not wf.matches(_make_word(style_labels=["small caps"]))


def test_word_filter_component_matches() -> None:
    wf = WordFilter(word_components=frozenset(["footnote marker"]))
    assert wf.matches(_make_word(word_components=["footnote marker"]))
    assert not wf.matches(_make_word(word_components=["drop cap"]))


def test_word_filter_combined_both_required() -> None:
    wf = WordFilter(style_labels=frozenset(["italics"]), word_components=frozenset(["superscript"]))
    # Both must match.
    assert wf.matches(_make_word(style_labels=["italics"], word_components=["superscript"]))
    # Only one matching — fails.
    assert not wf.matches(_make_word(style_labels=["italics"], word_components=[]))


# ---------------------------------------------------------------------------
# Page validation
# ---------------------------------------------------------------------------


def _make_page(word_labels_list):
    """Build a mock Page with words carrying the given word_labels."""
    words = []
    for labels in word_labels_list:
        w = MagicMock()
        w.word_labels = labels
        words.append(w)
    page = MagicMock()
    page.words = words
    return page


def test_page_is_validated_all_validated() -> None:
    page = _make_page([["validated"], ["validated"]])
    assert _page_is_validated(page)


def test_page_is_validated_some_not_validated() -> None:
    page = _make_page([["validated"], []])
    assert not _page_is_validated(page)


def test_page_is_validated_empty_page() -> None:
    page = _make_page([])
    assert _page_is_validated(page)


# ---------------------------------------------------------------------------
# Directory helpers
# ---------------------------------------------------------------------------


def test_labeled_project_dir(tmp_path: Path) -> None:
    p = _labeled_project_dir(tmp_path, "myproj")
    assert p == tmp_path / "labeled-projects" / "myproj"


def test_export_output_dir(tmp_path: Path) -> None:
    p = export_output_dir(tmp_path, "myproj", "italics")
    assert p == tmp_path / "doctr-export" / "myproj" / "italics"


def test_export_output_dir_all(tmp_path: Path) -> None:
    p = export_output_dir(tmp_path, "myproj", "all")
    assert p == tmp_path / "doctr-export" / "myproj" / "all"


def test_scan_labeled_pages_empty_when_missing(tmp_path: Path) -> None:
    result = _scan_labeled_pages(tmp_path, "nonexistent")
    assert result == []


def test_scan_labeled_pages_returns_jsons(tmp_path: Path) -> None:
    proj_dir = tmp_path / "labeled-projects" / "myproj"
    proj_dir.mkdir(parents=True)
    (proj_dir / "myproj_000.json").write_text("{}")
    (proj_dir / "myproj_001.json").write_text("{}")
    result = _scan_labeled_pages(tmp_path, "myproj")
    assert len(result) == 2
    assert all(p.suffix == ".json" for p in result)


# ---------------------------------------------------------------------------
# handle_export — integration (mocked pdomain-book-tools)
# ---------------------------------------------------------------------------


def _write_envelope(path: Path, validated: bool = True) -> None:
    """Write a minimal envelope JSON (with or without validated word_labels)."""
    word_labels = ["validated"] if validated else []
    data = {
        "schema": {"name": "pd_ocr_labeler.user_page", "version": "2.1"},
        "payload": {
            "page": {
                "index": 0,
                "words": [
                    {
                        "text": "hello",
                        "word_labels": word_labels,
                        "bounding_box": {"x1": 0, "y1": 0, "x2": 10, "y2": 10},
                    }
                ],
            }
        },
    }
    path.write_text(json.dumps(data))


def _make_runner_with_settings(tmp_path: Path):
    """Create a JobRunner with settings pointing at tmp_path."""
    from pdomain_ocr_labeler_spa.core.jobs import JobEventBroker, JobRunner
    from pdomain_ocr_labeler_spa.settings import Settings

    settings = Settings(
        data_root=tmp_path / "data",
        cache_root=tmp_path / "cache",
        config_root=tmp_path / "config",
    )
    broker = JobEventBroker()
    runner = JobRunner(broker, context={"settings": settings})
    return runner, settings


@pytest.mark.asyncio
async def test_handle_export_no_pages_completes(tmp_path: Path) -> None:
    """Handler completes successfully even with zero pages."""
    from datetime import UTC, datetime

    from pdomain_ocr_labeler_spa.core.jobs.handlers.export import handle_export
    from pdomain_ocr_labeler_spa.core.jobs.runner import Job

    runner, _settings = _make_runner_with_settings(tmp_path)
    job = Job(
        job_id="j1",
        job_type="export",
        project_id="myproj",
        payload={"scope": "all_validated"},
        created_at=datetime.now(UTC),
    )
    runner._jobs["j1"] = job
    # No labeled files exist — should complete without error and export zero words.
    await handle_export(runner, job)
    updated = runner.get_job("j1")
    assert updated is not None
    assert updated.progress_total == 0
    assert updated.message == "Exported 0 pages"
    assert updated.result["words_exported_detection"] == 0
    assert updated.result["words_exported_recognition"] == 0


@pytest.mark.asyncio
async def test_handle_export_rejects_a_book_session_without_frozen_pages(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Internal job submission cannot bypass the route-level book export rejection."""
    from datetime import UTC, datetime

    from pdomain_ocr_labeler_spa.core.jobs.handlers.export import handle_export
    from pdomain_ocr_labeler_spa.core.jobs.runner import Job
    from pdomain_ocr_labeler_spa.core.models import Project
    from pdomain_ocr_labeler_spa.core.project_state import ProjectState

    def is_book_source(_state: ProjectState) -> bool:
        return True

    monkeypatch.setattr(ProjectState, "has_book_labeling_session", property(is_book_source))
    state = ProjectState()
    state.set_loaded_project(
        Project(
            project_id="book",
            project_root=tmp_path,
            image_paths=[tmp_path / "page.png"],
            ground_truth_map={},
            total_pages=1,
        )
    )
    runner, _settings = _make_runner_with_settings(tmp_path)
    runner.context["project_state"] = state
    job = Job(
        job_id="book-export",
        job_type="export",
        project_id="book",
        payload={"scope": "all_validated"},
        created_at=datetime.now(UTC),
    )

    with pytest.raises(RuntimeError, match="immutable book source"):
        await handle_export(runner, job)


@pytest.mark.asyncio
async def test_handle_export_accepts_book_session_with_frozen_pages_without_reading_source_image(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """REQ-1: a book session with verified frozen snapshots exports from BlobStore only."""
    from datetime import UTC, datetime

    from pdomain_book_tools.ocr.page import Page

    from pdomain_ocr_labeler_spa.core.jobs.handlers.export import freeze_export_page, handle_export
    from pdomain_ocr_labeler_spa.core.jobs.runner import Job
    from pdomain_ocr_labeler_spa.core.models import Project
    from pdomain_ocr_labeler_spa.core.project_state import ProjectState

    bbox = {
        "top_left": {"x": 0, "y": 0},
        "bottom_right": {"x": 20, "y": 20},
        "is_normalized": False,
    }
    page = Page.from_dict(
        {
            "width": 20,
            "height": 20,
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
                                    "text": "hello",
                                    "ground_truth_text": "hello",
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
    source_image = tmp_path / "source.png"
    source_image.write_bytes(b"sealed-original-bytes")
    snapshot = freeze_export_page(
        page=page,
        image_path=source_image,
        page_index=0,
        prefix="book_000",
        blob_project_dir=tmp_path / ".pd-pages",
    )
    # Remove the original source image so handle_export can only succeed via BlobStore.
    source_image.unlink()

    monkeypatch.setattr(ProjectState, "has_book_labeling_session", property(lambda _self: True))
    state = ProjectState()
    state.set_loaded_project(
        Project(
            project_id="book",
            project_root=tmp_path,
            image_paths=[source_image],
            ground_truth_map={},
            total_pages=1,
        )
    )
    runner, _settings = _make_runner_with_settings(tmp_path)
    runner.context["project_state"] = state
    job = Job(
        job_id="book-export-frozen",
        job_type="export",
        project_id="book",
        payload={"scope": "current", "page_index": 0, "frozen_pages": [snapshot]},
        created_at=datetime.now(UTC),
    )
    runner._jobs["book-export-frozen"] = job

    seen_image_bytes: list[bytes] = []

    def fake_export_page(_page: object, image_path: Path, *_args: object, **_kwargs: object) -> None:
        seen_image_bytes.append(image_path.read_bytes())

    with patch(
        "pdomain_ocr_labeler_spa.core.jobs.handlers.export._export_page", side_effect=fake_export_page
    ):
        await handle_export(runner, job)

    assert seen_image_bytes == [b"sealed-original-bytes"]
    assert runner._jobs["book-export-frozen"].result["words_exported_detection"] == 1


def test_freeze_export_page_rejects_mismatched_expected_image_sha256(tmp_path: Path) -> None:
    """REQ-1: freeze_export_page refuses image bytes whose hash disagrees with the bundle pin."""
    from pdomain_book_tools.ocr.page import Page

    from pdomain_ocr_labeler_spa.core.jobs.handlers.export import freeze_export_page

    bbox = {
        "top_left": {"x": 0, "y": 0},
        "bottom_right": {"x": 10, "y": 10},
        "is_normalized": False,
    }
    page = Page.from_dict({"width": 10, "height": 10, "page_index": 0, "bounding_box": bbox, "items": []})
    image_path = tmp_path / "page.png"
    image_path.write_bytes(b"actual-bytes")
    blob_dir = tmp_path / ".pd-pages"

    with pytest.raises(ValueError, match="verified bundle pin"):
        freeze_export_page(
            page=page,
            image_path=image_path,
            page_index=0,
            prefix="page_000",
            blob_project_dir=blob_dir,
            expected_image_sha256="0" * 64,
        )
    assert not (blob_dir / "blobs").exists()


@pytest.mark.asyncio
async def test_handle_export_style_subfolder(tmp_path: Path) -> None:
    """Style filter produces correct subfolder name."""
    data_root = tmp_path / "data"
    proj_dir = data_root / "labeled-projects" / "proj1"
    proj_dir.mkdir(parents=True)
    # Create a dummy json + png.
    _write_envelope(proj_dir / "proj1_000.json", validated=True)
    (proj_dir / "proj1_000.png").write_bytes(b"\x00")

    from datetime import UTC, datetime

    from pdomain_ocr_labeler_spa.core.jobs.handlers.export import handle_export
    from pdomain_ocr_labeler_spa.core.jobs.runner import Job

    runner, settings = _make_runner_with_settings(tmp_path)
    settings.__dict__["data_root"] = data_root  # override in test  # pyright: ignore[reportIndexIssue]

    # Patch _export_page to avoid cv2 dependency in unit tests.
    with (
        patch("pdomain_ocr_labeler_spa.core.jobs.handlers.export._export_page") as mock_ep,
        patch("pdomain_ocr_labeler_spa.core.jobs.handlers.export._load_page_from_envelope_file") as mock_load,
    ):
        mock_page = _make_page([["validated"]])
        mock_load.return_value = mock_page

        job = Job(
            job_id="j2",
            job_type="export",
            project_id="proj1",
            payload={"scope": "all_validated", "style_filters": ["italics"]},
            created_at=datetime.now(UTC),
        )
        runner._jobs["j2"] = job
        runner.context["settings"] = MagicMock(data_root=data_root)

        await handle_export(runner, job)

    # Verify _export_page called with italics subfolder.
    assert mock_ep.called
    call_args = mock_ep.call_args
    output_dir_arg = call_args[0][2]  # positional arg 3
    assert "italics" in str(output_dir_arg)


@pytest.mark.asyncio
@pytest.mark.parametrize("dataset_split", ["train", "validation"])
@pytest.mark.parametrize("cancel_at_page", [2, 3])
async def test_handle_export_cancel_preserves_prior_output(
    tmp_path: Path, dataset_split: str, cancel_at_page: int
) -> None:
    from datetime import UTC, datetime

    from pdomain_ocr_labeler_spa.core.jobs.handlers.export import handle_export
    from pdomain_ocr_labeler_spa.core.jobs.runner import Job, JobStatus
    from pdomain_ocr_labeler_spa.core.label_provenance import LabelProvenanceLog

    data_root = tmp_path / "data"
    proj_dir = data_root / "labeled-projects" / "proj2"
    proj_dir.mkdir(parents=True)
    # Create 3 pages.
    for i in range(3):
        _write_envelope(proj_dir / f"proj2_{i:03d}.json", validated=True)
        (proj_dir / f"proj2_{i:03d}.png").write_bytes(b"\x00")

    train_root = data_root / "doctr-export"
    eval_root = data_root / "doctr-export-validation"
    own_root, other_root = (train_root, eval_root) if dataset_split == "train" else (eval_root, train_root)
    prior_dir = own_root / "proj2" / "all"
    prior_dir.mkdir(parents=True)
    old_labels = prior_dir / "labels.json"
    _ = old_labels.write_bytes(b'{"old": "correct"}')
    manifest = own_root / "manifest.json"
    _ = manifest.write_bytes(b'{"projects": {}}')
    other_export = other_root / "proj2" / "finished.txt"
    other_export.parent.mkdir(parents=True)
    _ = other_export.write_text("finished", encoding="utf-8")

    runner, _settings = _make_runner_with_settings(tmp_path)
    runner.context["settings"] = MagicMock(data_root=data_root)

    call_count = 0

    with (
        patch("pdomain_ocr_labeler_spa.core.jobs.handlers.export._export_page") as mock_export,
        patch("pdomain_ocr_labeler_spa.core.jobs.handlers.export._load_page_from_envelope_file") as mock_load,
    ):

        def side_effect(path):
            nonlocal call_count
            call_count += 1
            if call_count == cancel_at_page:
                job_in_runner = runner._jobs.get("j3")
                if job_in_runner:
                    runner._jobs["j3"] = job_in_runner.model_copy(update={"status": JobStatus.CANCELLED})
            return _make_page([["validated"]])

        mock_load.side_effect = side_effect

        def write_staged_page(_page: object, _image: Path, output: Path, **_kwargs: object) -> None:
            assert old_labels.read_bytes() == b'{"old": "correct"}'
            _ = (output / "labels.json").write_bytes(b'{"new": "cancelled"}')

        mock_export.side_effect = write_staged_page
        job = Job(
            job_id="j3",
            job_type="export",
            project_id="proj2",
            payload={
                "scope": "all_validated",
                "dataset_split": dataset_split,
                "provenance_project_root": str(proj_dir),
            },
            created_at=datetime.now(UTC),
        )
        runner._jobs["j3"] = job
        await handle_export(runner, job)

    assert old_labels.read_bytes() == b'{"old": "correct"}'
    assert manifest.read_bytes() == b'{"projects": {}}'
    assert other_export.read_text(encoding="utf-8") == "finished"
    assert not list(data_root.glob(".doctr-export-*"))
    assert LabelProvenanceLog(proj_dir).page_state(0).eval_role is None

    final_job = runner.get_job("j3")
    assert final_job is not None
    assert final_job.status is JobStatus.CANCELLED
    assert "cancelled" in final_job.message.lower()
    assert f"{cancel_at_page} of 3" in final_job.message


@pytest.mark.asyncio
async def test_handle_export_cancel_queues_a_notification_toast(tmp_path: Path) -> None:
    """Cancel queues a toast naming how much was exported — matching
    auto_rotate_all / save_project / propose_page_kinds, whose cancel paths
    all queue one. Export's cancel previously reached neither the SSE
    client (channel already closed by request_cancel) nor a toast, so
    "how much was done" was invisible by any channel.
    """
    from datetime import UTC, datetime

    from pdomain_ocr_labeler_spa.core.jobs.handlers.export import handle_export
    from pdomain_ocr_labeler_spa.core.jobs.runner import Job, JobStatus
    from pdomain_ocr_labeler_spa.core.notifications import NotificationKind, NotificationQueue

    data_root = tmp_path / "data"
    proj_dir = data_root / "labeled-projects" / "proj5"
    proj_dir.mkdir(parents=True)
    for i in range(2):
        _write_envelope(proj_dir / f"proj5_{i:03d}.json", validated=True)
        (proj_dir / f"proj5_{i:03d}.png").write_bytes(b"\x00")

    runner, _settings = _make_runner_with_settings(tmp_path)
    runner.context["settings"] = MagicMock(data_root=data_root)
    notification_queue = NotificationQueue()
    runner.context["notification_queue"] = notification_queue

    call_count = 0

    with (
        patch("pdomain_ocr_labeler_spa.core.jobs.handlers.export._export_page"),
        patch("pdomain_ocr_labeler_spa.core.jobs.handlers.export._load_page_from_envelope_file") as mock_load,
    ):

        def side_effect(path):
            nonlocal call_count
            call_count += 1
            if call_count == 1:
                job_in_runner = runner._jobs.get("j5")
                if job_in_runner:
                    runner._jobs["j5"] = job_in_runner.model_copy(update={"status": JobStatus.CANCELLED})
            return _make_page([["validated"]])

        mock_load.side_effect = side_effect

        job = Job(
            job_id="j5",
            job_type="export",
            project_id="proj5",
            payload={"scope": "all_validated"},
            created_at=datetime.now(UTC),
        )
        runner._jobs["j5"] = job
        await handle_export(runner, job)

    notifications = notification_queue.snapshot()
    assert len(notifications) == 1
    assert notifications[0].kind == NotificationKind.INFO
    assert "cancel" in notifications[0].message.lower()
    assert "1 of 2" in notifications[0].message


def test_failed_export_manifest_restores_previous_output(tmp_path: Path) -> None:
    from pdomain_ocr_labeler_spa.core.jobs.handlers.export import _publish_staged_export

    published = tmp_path / "data" / "book"
    published.mkdir(parents=True)
    _ = (published / "labels.json").write_text("old labels", encoding="utf-8")
    staged = tmp_path / "staging" / "book"
    staged.mkdir(parents=True)
    _ = (staged / "labels.json").write_text("new labels", encoding="utf-8")

    with pytest.raises(RuntimeError, match="could not write DocTR export manifest"):
        _publish_staged_export(staged, published, write_manifest=lambda: False)

    assert (published / "labels.json").read_text(encoding="utf-8") == "old labels"
    assert (staged / "labels.json").read_text(encoding="utf-8") == "new labels"


async def test_handle_export_cancel_checked_via_shared_helper(tmp_path: Path) -> None:
    """The cancel check goes through ``JobRunner.is_cancelled``, not a raw status poll."""
    from datetime import UTC, datetime

    from pdomain_ocr_labeler_spa.core.jobs.handlers.export import handle_export
    from pdomain_ocr_labeler_spa.core.jobs.runner import Job

    data_root = tmp_path / "data"
    proj_dir = data_root / "labeled-projects" / "proj4"
    proj_dir.mkdir(parents=True)
    _write_envelope(proj_dir / "proj4_000.json", validated=True)
    (proj_dir / "proj4_000.png").write_bytes(b"\x00")

    runner, _settings = _make_runner_with_settings(tmp_path)
    runner.context["settings"] = MagicMock(data_root=data_root)

    job = Job(
        job_id="j4",
        job_type="export",
        project_id="proj4",
        payload={"scope": "all_validated"},
        created_at=datetime.now(UTC),
    )
    runner._jobs["j4"] = job

    calls: list[str] = []
    original_is_cancelled = runner.is_cancelled

    def _tracking_is_cancelled(job_id: str) -> bool:
        calls.append(job_id)
        return original_is_cancelled(job_id)

    runner.is_cancelled = _tracking_is_cancelled

    with patch("pdomain_ocr_labeler_spa.core.jobs.handlers.export._export_page"):
        await handle_export(runner, job)

    assert calls == ["j4", "j4"]


# ---------------------------------------------------------------------------
# Lane E2 — per-style separate-subfolder export
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_handle_export_two_styles_two_subfolders(tmp_path: Path) -> None:
    """Two selected styles produce two separate subfolders in one run.

    Lane E2 (plan docs/plans/2026-06-03-labeler-spa-legacy-parity.md): legacy
    runs one export per selected style into separate subfolders. Each
    subfolder must receive a WordFilter scoped to exactly that style.
    """
    data_root = tmp_path / "data"
    proj_dir = data_root / "labeled-projects" / "proj_e2"
    proj_dir.mkdir(parents=True)
    _write_envelope(proj_dir / "proj_e2_000.json", validated=True)
    (proj_dir / "proj_e2_000.png").write_bytes(b"\x00")

    from datetime import UTC, datetime

    from pdomain_ocr_labeler_spa.core.jobs.handlers.export import handle_export
    from pdomain_ocr_labeler_spa.core.jobs.runner import Job

    runner, _settings = _make_runner_with_settings(tmp_path)
    runner.context["settings"] = MagicMock(data_root=data_root)

    with (
        patch("pdomain_ocr_labeler_spa.core.jobs.handlers.export._export_page") as mock_ep,
        patch("pdomain_ocr_labeler_spa.core.jobs.handlers.export._load_page_from_envelope_file") as mock_load,
    ):
        mock_load.return_value = _make_page([["validated"]])

        job = Job(
            job_id="je2",
            job_type="export",
            project_id="proj_e2",
            payload={"scope": "all_validated", "style_filters": ["italics", "small caps"]},
            created_at=datetime.now(UTC),
        )
        runner._jobs["je2"] = job
        await handle_export(runner, job)

    # Two _export_page calls (one page x two style subfolders).
    assert mock_ep.call_count == 2

    # Collect (subfolder_path, word_filter_styles) for each call.
    seen: dict[str, frozenset[str]] = {}
    for call in mock_ep.call_args_list:
        output_dir = call.args[2]
        wf = call.kwargs["word_filter"]
        seen[output_dir.name] = wf.style_labels if wf is not None else frozenset()

    assert set(seen) == {"italics", "small caps"}
    # Each subfolder is scoped to exactly its own style — not a combined filter.
    assert seen["italics"] == frozenset({"italics"})
    assert seen["small caps"] == frozenset({"small caps"})


# ---------------------------------------------------------------------------
# Lane E3 stats — double-count bug regression (two-style export)
# ---------------------------------------------------------------------------


def _make_stats_word(validated: bool = True, text: str = "hello") -> MagicMock:
    """Build a mock word with bbox + text that passes _word_has_bbox/_word_has_text."""
    w = MagicMock()
    w.word_labels = ["validated"] if validated else []
    w.text = text
    w.ground_truth_text = text
    w.text_style_labels = []
    w.word_components = []
    w.bounding_box = object()  # non-None → _word_has_bbox returns True
    w.ground_truth_bounding_box = None
    return w


def _make_page_with_stats_words(word_mocks: list) -> MagicMock:
    """Build a mock page whose .words list carries stats-capable word mocks."""
    page = MagicMock()
    page.words = word_mocks
    return page


@pytest.mark.asyncio
async def test_export_stats_not_doubled_for_two_style_export(tmp_path: Path) -> None:
    """E3 stats: a two-style export counts each page ONCE, not once per subfolder.

    Regression guard for the double-count bug: when ``style_filters`` has two
    entries the per-subfolder loop ran ``_count_exported_words`` per subfolder,
    inflating the terminal stats by the subfolder count.  After the fix, a
    single page with two validated+bbox+text words must yield
    ``words_exported_detection == 2`` and ``words_exported_recognition == 2``
    even when two style subfolders are selected.
    """
    from datetime import UTC, datetime

    from pdomain_ocr_labeler_spa.core.jobs.handlers.export import handle_export
    from pdomain_ocr_labeler_spa.core.jobs.runner import Job

    data_root = tmp_path / "data"
    proj_dir = data_root / "labeled-projects" / "proj_e3_stats"
    proj_dir.mkdir(parents=True)
    _write_envelope(proj_dir / "proj_e3_stats_000.json", validated=True)
    (proj_dir / "proj_e3_stats_000.png").write_bytes(b"\x00")

    # One page with 2 words that both have bbox and text.
    page = _make_page_with_stats_words(
        [
            _make_stats_word(validated=True, text="alpha"),
            _make_stats_word(validated=True, text="beta"),
        ]
    )

    runner, _settings = _make_runner_with_settings(tmp_path)
    runner.context["settings"] = MagicMock(data_root=data_root)

    with (
        patch("pdomain_ocr_labeler_spa.core.jobs.handlers.export._export_page"),
        patch("pdomain_ocr_labeler_spa.core.jobs.handlers.export._load_page_from_envelope_file") as mock_load,
    ):
        mock_load.return_value = page

        job = Job(
            job_id="je3_stats",
            job_type="export",
            project_id="proj_e3_stats",
            # Two style subfolders — previously doubled the stats.
            payload={"scope": "all_validated", "style_filters": ["italics", "small caps"]},
            created_at=datetime.now(UTC),
        )
        runner._jobs["je3_stats"] = job
        await handle_export(runner, job)

    # Retrieve the last update_progress result (terminal call carries result dict).
    final_job = runner._jobs["je3_stats"]
    result = final_job.result

    # Exactly 2 detection words and 2 recognition words — NOT 4 (2 x 2 subfolders).
    assert result.get("words_exported_detection") == 2, (
        f"Expected 2, got {result.get('words_exported_detection')} — "
        "likely the double-count bug (counted once per style subfolder)"
    )
    assert result.get("words_exported_recognition") == 2, (
        f"Expected 2, got {result.get('words_exported_recognition')} — "
        "likely the double-count bug (counted once per style subfolder)"
    )


def test_live_log_beats_a_null_frozen_eval_role(tmp_path: Path) -> None:
    log = LabelProvenanceLog(tmp_path)
    log.seal_eval(
        (PageProvenance(page_index=0, actor="human", provenance_tier="human_gold", eval_role=None),),
        "validation",
        actor="human",
    )
    snapshot = {"actor": "human", "provenance_tier": "human_gold", "eval_role": None}
    found = _page_provenance_for_export(page_index=0, snapshot=snapshot, project_root=tmp_path)
    assert found.eval_role == "validation"


def test_a_refused_export_preserves_published_outputs(tmp_path: Path) -> None:
    project = tmp_path / "project"
    log = LabelProvenanceLog(project)
    log.seal_eval(
        (PageProvenance(page_index=0, actor="human", provenance_tier="human_gold", eval_role=None),),
        "test",
        actor="human",
    )
    export_root = tmp_path / "doctr-export" / "book"
    export_root.mkdir(parents=True)
    kept = export_root / "keep.txt"
    _ = kept.write_text("older export", encoding="utf-8")
    starting_plan = plan_export(
        (PageProvenance(page_index=0, actor="human", provenance_tier="human_gold", eval_role=None),),
        "train",
    )
    with stage_export_output(tmp_path, "book", dataset_split="train", style_filters=[]) as staged:
        _ = (staged.staged_root / "keep.txt").write_text("this run", encoding="utf-8")
        with pytest.raises(ProvenanceIsolationError, match="cannot enter a train export"):
            staged.publish(project_root=project, page_indices=[0], plan=starting_plan, task_stats=[])
    assert kept.read_text(encoding="utf-8") == "older export"
