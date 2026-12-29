"""Rotate-page job handler — S8.2.

Spec authority:
- ``docs/specs/2026-05-12-auto-rotation-design.md §Manual rotate (M9.1)``
- ``docs/plans/2026-06-06-parity-gap-completion.md §S8.2``
- Issue #263 acceptance criteria.

Handler entry-point: ``handle_rotate_page(runner, job)`` — registered in
``core/jobs/runner._HANDLERS["rotate_page"]``.

Job payload keys
----------------
``project_id``  str  — project identifier (also on ``job.project_id``).
``page_index``  int  — 0-based page index.
``degrees``     int  — rotation in degrees (-90, 90, 180).
``manual``      bool — True for user-initiated rotation.

The handler performs four steps:

1. Rotate the source image in-place on disk (lossless via cv2 + np.rot90).
2. Re-run OCR using the same path as ``reload_ocr`` (``_get_page_loader`` /
   ``_finalize_reocr_outcome`` — DRY, no copy-paste).
3. Persist durable rotation metadata (``rotate_and_commit`` does 1 to 3).
4. Report progress.

Security: the source image path is resolved and checked to live within
``project.project_root`` before any write (path-containment guard).
"""

from __future__ import annotations

import logging
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING, Any

from ...persistence.atomic import write_bytes_atomic
from ._ocr_commit import rotate_and_commit, snapshot_page

if TYPE_CHECKING:
    from ..runner import Job, JobRunner

log = logging.getLogger(__name__)


def _within(child: Path, parent: Path) -> bool:
    """Return True if ``child`` is within ``parent`` (including ==)."""
    try:
        child.relative_to(parent)
        return True
    except ValueError:
        return False


def _rotated_png(raw: bytes, degrees: int, *, source: Path) -> bytes:
    """Return ``raw`` rotated by ``degrees``, re-encoded as PNG (lossless).

    Uses ``pdomain_book_tools.ocr.rotation.rotate_image`` (np.rot90 under
    the hood) so the rotation is pixel-perfect and reversible.

    ``degrees`` is normalised to {0, 90, 180, 270} before the call so that
    negative values (e.g. -90 for CCW) do not raise a ValueError.

    Raises ``RuntimeError`` if cv2 cannot decode or re-encode the image.
    """
    import cv2
    import numpy as np
    from pdomain_book_tools.ocr.rotation import rotate_image

    # Belt-and-suspenders: normalise here too so this helper is safe to call
    # directly from tests or other handlers with raw degree values.
    degrees = degrees % 360

    data = np.frombuffer(raw, dtype=np.uint8)
    img = cv2.imdecode(data, cv2.IMREAD_UNCHANGED)
    if img is None:
        raise RuntimeError(f"cv2.imdecode failed for {source}")
    rotated = rotate_image(img, degrees)
    ok, buf = cv2.imencode(".png", rotated)
    if not ok:
        raise RuntimeError(f"cv2.imencode failed for {source}")
    return buf.tobytes()


def _rotate_png_on_disk(src_path: Path, degrees: int) -> None:
    """Rotate the PNG at ``src_path`` by ``degrees`` in-place."""
    write_bytes_atomic(src_path, _rotated_png(src_path.read_bytes(), degrees, source=src_path))


async def handle_rotate_page(runner: JobRunner, job: Job) -> None:
    """Rotate a page image, re-run OCR, and persist durable rotation metadata.

    S8.2 real implementation — replaces the M9.1 ``asyncio.sleep(0)`` stub.
    """
    from ....settings import Settings
    from ...notifications import NotificationKind, NotificationQueue
    from ...page_state import PagePublishError
    from ...project_state import ProjectState
    from ..handlers.reload_ocr import _get_page_loader, _prior_confirmed_page_kind

    payload: dict[str, Any] = job.payload
    project_id: str = str(payload.get("project_id", ""))
    page_index: int = int(payload.get("page_index", 0))
    # Normalise to a quarter-turn in {0, 90, 180, 270} so that negative
    # values like -90 (CCW) are accepted by rotate_image (which only
    # accepts {0, 90, 180, 270}).  The normalised value is the one actually
    # applied and persisted — -90 % 360 == 270 (equivalent CCW rotation).
    degrees: int = int(payload.get("degrees", 90)) % 360
    manual: bool = bool(payload.get("manual", True))
    source = "manual" if manual else "auto"

    ctx: dict[str, Any] = runner.context
    project_state = ctx.get("project_state")
    if not isinstance(project_state, ProjectState):
        raise RuntimeError("rotate_page: runner.context['project_state'] is not wired")

    notification_queue = ctx.get("notification_queue")
    if not isinstance(notification_queue, NotificationQueue):
        raise RuntimeError("rotate_page: runner.context['notification_queue'] is not wired")

    settings = ctx.get("settings")
    if not isinstance(settings, Settings):
        raise RuntimeError(
            "rotate_page: runner.context['settings'] is not wired; "
            "bootstrap must inject settings before rotate jobs can run"
        )

    project = project_state.loaded_project
    if project is None:
        raise RuntimeError("rotate_page: no project loaded")
    if project_state.has_book_labeling_session:
        raise RuntimeError("rotate_page: immutable book source rotation is unsupported")
    loader = _get_page_loader(
        runner,
        project_state,
        settings,
        job_id=job.job_id,
        page_index=page_index,
    )
    if runner.is_cancelled(job.job_id):
        return

    store = ctx.get("page_store")
    start = snapshot_page(project_state, project, page_index, store)

    log.info(
        "rotate_page: project=%s page=%d degrees=%d manual=%s",
        project_id,
        page_index,
        degrees,
        manual,
    )

    await runner.update_progress(
        job.job_id,
        current=0,
        total=4,
        message="Rotating image",
    )

    # Step 1: Rotate the source image on disk.
    src_path = Path(project.image_paths[page_index]).resolve()
    project_root = Path(project.project_root).resolve()

    # Security: assert the source path stays within the project root.
    if not _within(src_path, project_root):
        raise RuntimeError(
            f"rotate_page: path-containment violation — {src_path} is outside project root {project_root}"
        )

    await runner.update_progress(
        job.job_id,
        current=1,
        total=4,
        message="Running OCR on rotated image",
    )

    # Steps 1 and 2: rotate on disk, re-run OCR with the reload_ocr machinery,
    # and commit. The image, page and project index move together or not at all.
    # pdomain-ocr-synth's docs/specs/2026-09-17-page-kind-review-design.md
    # "Re-OCR and rotation keep the confirmed kind": the kind is read before
    # the fresh Page from run_ocr replaces this one.
    try:
        result = await rotate_and_commit(
            runner=runner,
            start=start,
            path=src_path,
            degrees=degrees,
            source=source,
            encode=partial(_rotated_png, degrees=degrees, source=src_path),
            loader=loader,
            page_kind=partial(_prior_confirmed_page_kind, project_state, page_index, loader),
        )
    except PagePublishError as exc:
        notification_queue.queue(NotificationKind.NEGATIVE, f"Rotation failed: {exc}")
        raise
    except Exception as exc:
        notification_queue.queue(
            NotificationKind.NEGATIVE,
            f"OCR failed for page {page_index + 1} after rotation: {exc}",
        )
        log.exception("rotate_page: failed project=%s page=%d", project_id, page_index)
        raise

    if result == "project_changed":
        message = f"Rotation of page {page_index + 1} was discarded: the project changed"
        notification_queue.queue(NotificationKind.NEGATIVE, message)
        raise RuntimeError(message)
    if result == "edited":
        job.result["kept_edited_pages"] = 1
        job.result["kept_edited_indices"] = [page_index]
        notification_queue.queue(
            NotificationKind.WARNING,
            f"Page {page_index + 1} was edited while it was being rotated; the edited page was kept",
        )
        await runner.update_progress(job.job_id, current=4, total=4, message="Edited page kept")
        return

    await runner.update_progress(
        job.job_id,
        current=4,
        total=4,
        message=f"Page {page_index} rotated {degrees}°",
    )

    notification_queue.queue(
        NotificationKind.POSITIVE,
        f"Page {page_index + 1} rotated {degrees}°",
    )

    log.info("rotate_page: complete project=%s page=%d", project_id, page_index)


__all__ = ["_rotate_png_on_disk", "_within", "handle_rotate_page"]
