"""Book-wide OCR job handler — REQ-3 (``POST /api/projects/{id}/ocr-all``).

Runs OCR across every targeted page in the loaded project (or only pages
without stored OCR when ``force=False``). Designed for both ordinary local
projects and prepared PGDP book-labeling sessions via per-page verified leases
(``leased_labeling_page``).

Job payload keys
----------------
``project_id``   str             — project identifier.
``force``        bool            — when False (default), skip pages already in
                                   memory or warm in the page store; when True,
                                   re-run OCR on every targeted page.
``page_indices`` list[int] | None — optional 0-based page subset; None means
                                    all pages in the project.
``engine``       str | None      — optional OCR engine override
                                   (``"local_doctr"`` | ``"tesseract"``).

Structured output (``job.result``)
----------------------------------
``ocr_pages``       int                    — pages newly OCR'd.
``skipped_pages``   int                    — pages skipped (already OCR'd).
``skipped_indices`` list[int]              — 0-based indices of skipped pages.
``kept_edited_pages``   int                — forced pages kept because they changed
                                    while their OCR ran.
``kept_edited_indices`` list[int]          — 0-based indices of those pages.
``failed_pages``    int                    — pages whose OCR failed.
``failures``        list[JobResultFailure] — curated per-page error records.
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Literal, cast

from ....adapters.ocr.tesseract import OCRCancelledError
from ....settings import Settings
from ...models import JobResultFailure
from ...notifications import NotificationKind, NotificationQueue
from ...page_state import PageLoader, PageLoadOutcome, PagePublishError, ensure_page_model
from ...project_state import PageState, ProjectState
from ..publication import job_change_broker
from ._labeling_page_lease import leased_labeling_page
from .reload_ocr import _finalize_reocr_outcome, _prior_confirmed_page_kind, _slot_is_empty

if TYPE_CHECKING:
    from collections.abc import Callable

    from ...models import Project
    from ...persistence.page_store import LabelerPageStore
    from ..runner import Job, JobRunner

log = logging.getLogger(__name__)


def _get_required_context(
    runner: JobRunner,
) -> tuple[ProjectState, NotificationQueue, Settings]:
    ctx: dict[str, Any] = runner.context
    project_state = ctx.get("project_state")
    notification_queue = ctx.get("notification_queue")
    settings = ctx.get("settings")
    if not isinstance(project_state, ProjectState):
        raise RuntimeError("ocr_all: runner.context['project_state'] is not wired")
    if not isinstance(notification_queue, NotificationQueue):
        raise RuntimeError("ocr_all: runner.context['notification_queue'] is not wired")
    if not isinstance(settings, Settings):
        raise RuntimeError("ocr_all: runner.context['settings'] is not wired")
    return project_state, notification_queue, settings


def _resolve_loader(
    runner: JobRunner,
    *,
    project: Project,
    project_state: ProjectState,
    settings: Settings,
    job_id: str,
    engine: Literal["local_doctr", "tesseract"] | None,
) -> PageLoader:
    injected = runner.context.get("page_loader")
    if injected is not None:
        return cast("PageLoader", injected)

    from ....adapters.ocr.page_loader_factory import build_page_loader

    ctx: dict[str, Any] = runner.context
    image_resolver = project_state.labeling_image_path if project_state.has_book_labeling_session else None
    return build_page_loader(
        project=project,
        settings=settings,
        context=ctx,
        engine=engine,
        cancelled=lambda: runner.is_cancelled(job_id),
        store=ctx.get("page_store"),
        image_path_resolver=image_resolver,
    )


@dataclass
class _OcrAllStats:
    """Mutable per-run counters for an ``ocr_all`` job."""

    ocr_pages: int = 0
    skipped_indices: list[int] = field(default_factory=list)
    kept_edited_indices: list[int] = field(default_factory=list)
    failures: list[JobResultFailure] = field(default_factory=list)


def _record_result(job: Job, stats: _OcrAllStats) -> None:
    job.result["ocr_pages"] = stats.ocr_pages
    job.result["skipped_pages"] = len(stats.skipped_indices)
    job.result["skipped_indices"] = list(stats.skipped_indices)
    job.result["kept_edited_pages"] = len(stats.kept_edited_indices)
    job.result["kept_edited_indices"] = list(stats.kept_edited_indices)
    job.result["failed_pages"] = len(stats.failures)
    job.result["failures"] = list(stats.failures)


def _resolve_target_indices(payload: dict[str, Any], total_pages: int) -> list[int]:
    raw_indices = payload.get("page_indices")
    if raw_indices is None:
        return list(range(total_pages))
    return [int(idx) for idx in raw_indices if 0 <= int(idx) < total_pages]


def _check_loaded_project_unchanged(project_state: ProjectState, expected_project: Project) -> None:
    if project_state.loaded_project is not expected_project:
        raise RuntimeError(f"ocr_all: project changed mid-job from {expected_project.project_id!r}; aborting")


def _probe_warm_page(
    *,
    project_state: ProjectState,
    expected_project: Project,
    page_idx: int,
    loader: PageLoader,
) -> bool:
    with project_state.mutation_lock:
        _check_loaded_project_unchanged(project_state, expected_project)
        pstate = project_state.get_page_state(page_idx)
        if pstate is not None and pstate.page_record is not None:
            return True
        return ensure_page_model(project_state, page_idx, loader=loader, allow_ocr=False) is not None


def _run_leased_ocr_sync(
    *,
    project_state: ProjectState,
    page_idx: int,
    loader: PageLoader,
    page_kind: Any,
) -> PageLoadOutcome:
    """Acquire, bind, and close the verified lease inside the worker thread.

    Keeping ``leased_labeling_page`` inside the ``asyncio.to_thread`` worker
    guarantees ``/proc/self/fd/N`` remains open for the entire ``run_ocr`` call
    even if ``asyncio.wait_for`` times out or cancels the awaiting coroutine.
    """
    with leased_labeling_page(project_state, page_idx):
        return loader.run_ocr(page_idx, page_kind=page_kind)


def _unedited_since_now(state: ProjectState, page_index: int) -> Callable[[PageState | None], bool]:
    """Commit rule for a forced re-OCR: never replace an edit made while it ran.

    The page must still be the same ``PageState`` object, because a reload
    replaces it with one whose ``generation`` starts again at zero.
    """
    with state.mutation_lock:
        existing = state.get_page_state(page_index)
        before = existing if existing is not None else PageState(page_index=page_index)
        if existing is None:
            state.set_page_state(page_index, before)
        start_generation = before.generation

    def check(pstate: PageState | None) -> bool:
        return pstate is before and before.generation in (start_generation, before.ocr_generation)

    return check


async def _ocr_single_page(
    *,
    runner: JobRunner,
    job: Job,
    expected_project: Project,
    page_idx: int,
    force: bool,
    loader: PageLoader,
    project_state: ProjectState,
    settings: Settings,
    store: LabelerPageStore | None,
) -> Literal["ocr", "skipped", "kept_edited", "cancelled"]:
    _check_loaded_project_unchanged(project_state, expected_project)
    if not force:
        warm = await asyncio.to_thread(
            _probe_warm_page,
            project_state=project_state,
            expected_project=expected_project,
            page_idx=page_idx,
            loader=loader,
        )
        if warm:
            return "skipped"

    page_kind = _prior_confirmed_page_kind(project_state, page_idx)
    commit_if = _unedited_since_now(project_state, page_idx) if force else _slot_is_empty
    ocr_coro = asyncio.to_thread(
        _run_leased_ocr_sync,
        project_state=project_state,
        page_idx=page_idx,
        loader=loader,
        page_kind=page_kind,
    )
    if settings.ocr_timeout_s > 0:
        outcome: PageLoadOutcome = await asyncio.wait_for(ocr_coro, timeout=settings.ocr_timeout_s)
    else:
        outcome = await ocr_coro

    if runner.is_cancelled(job.job_id):
        return "cancelled"

    _check_loaded_project_unchanged(project_state, expected_project)
    committed = _finalize_reocr_outcome(
        project_state,
        page_idx,
        outcome,
        page_kind_sent=page_kind,
        page_store=store,
        expected_project_id=expected_project.project_id,
        change_broker=job_change_broker(runner),
        commit_if=commit_if,
    )
    _check_loaded_project_unchanged(project_state, expected_project)
    if committed:
        return "ocr"
    return "kept_edited" if force else "skipped"


async def _finalize_cancellation(
    runner: JobRunner,
    job: Job,
    notification_queue: NotificationQueue,
    *,
    step: int,
    total: int,
    stats: _OcrAllStats,
) -> None:
    _record_result(job, stats)
    msg = (
        f"OCR-all cancelled after {step} of {total} page(s) "
        f"({stats.ocr_pages} OCR'd, {len(stats.skipped_indices)} skipped, {len(stats.failures)} failed)."
    )
    notification_queue.queue(NotificationKind.INFO, msg)
    await runner.update_progress(job.job_id, current=step, total=total, message=msg)


async def _run_page_with_isolation(
    *,
    runner: JobRunner,
    job: Job,
    expected_project: Project,
    page_idx: int,
    force: bool,
    loader: PageLoader,
    project_state: ProjectState,
    settings: Settings,
    store: LabelerPageStore | None,
    failures: list[JobResultFailure],
) -> Literal["ocr", "skipped", "kept_edited", "cancelled", "failed"]:
    try:
        return await _ocr_single_page(
            runner=runner,
            job=job,
            expected_project=expected_project,
            page_idx=page_idx,
            force=force,
            loader=loader,
            project_state=project_state,
            settings=settings,
            store=store,
        )
    except OCRCancelledError:
        return "cancelled"
    except PagePublishError as exc:
        log.warning("ocr_all: project=%s page=%d", expected_project.project_id, page_idx, exc_info=True)
        failures.append({"page_index": page_idx, "error": str(exc)})
        return "failed"
    except TimeoutError:
        if runner.is_cancelled(job.job_id):
            return "cancelled"
        curated = f"OCR timed out after {settings.ocr_timeout_s}s"
        log.warning("ocr_all: timeout project=%s page=%d", expected_project.project_id, page_idx)
        failures.append({"page_index": page_idx, "error": curated})
        return "failed"
    except Exception as exc:
        if project_state.loaded_project is not expected_project:
            raise
        if runner.is_cancelled(job.job_id):
            return "cancelled"
        curated = f"OCR failed ({type(exc).__name__})"
        log.warning(
            "ocr_all: failed project=%s page=%d", expected_project.project_id, page_idx, exc_info=True
        )
        failures.append({"page_index": page_idx, "error": curated})
        return "failed"


def _queue_completion_notification(
    notification_queue: NotificationQueue,
    *,
    summary: str,
    ocr_pages: int,
    skipped_count: int,
    failed_count: int,
) -> None:
    if failed_count and ocr_pages == 0 and skipped_count == 0:
        notification_queue.queue(NotificationKind.NEGATIVE, summary)
    elif failed_count:
        notification_queue.queue(NotificationKind.WARNING, summary)
    else:
        notification_queue.queue(NotificationKind.POSITIVE, summary)


async def handle_ocr_all(runner: JobRunner, job: Job) -> None:
    """Run OCR across all (or selected) pages in the active project."""
    payload: dict[str, Any] = job.payload
    project_id = job.project_id or str(payload.get("project_id", ""))
    force = bool(payload.get("force", False))
    raw_engine = payload.get("engine")
    engine: Literal["local_doctr", "tesseract"] | None = (
        raw_engine if raw_engine in ("local_doctr", "tesseract") else None
    )

    project_state, notification_queue, settings = _get_required_context(runner)
    project = project_state.loaded_project
    if project is None:
        raise RuntimeError("ocr_all: no project loaded")
    if project_id and project.project_id != project_id:
        raise RuntimeError(
            f"ocr_all: job was queued for project={project_id!r} but project={project.project_id!r} is loaded"
        )
    project_id = project.project_id

    target_indices = _resolve_target_indices(payload, project.total_pages)
    total = len(target_indices)
    store: LabelerPageStore | None = runner.context.get("page_store")

    log.info(
        "ocr_all: start project=%s pages=%d force=%s engine=%r job=%s",
        project_id,
        total,
        force,
        engine,
        job.job_id,
    )

    if total == 0:
        _record_result(job, _OcrAllStats())
        await runner.update_progress(job.job_id, current=0, total=0, message="No pages to OCR.")
        notification_queue.queue(NotificationKind.INFO, "OCR-all complete: no pages to process.")
        return

    loader = _resolve_loader(
        runner,
        project=project,
        project_state=project_state,
        settings=settings,
        job_id=job.job_id,
        engine=engine,
    )

    stats = _OcrAllStats()

    for step, page_idx in enumerate(target_indices):
        if runner.is_cancelled(job.job_id):
            await _finalize_cancellation(
                runner,
                job,
                notification_queue,
                step=step,
                total=total,
                stats=stats,
            )
            return

        await runner.update_progress(
            job.job_id,
            current=step,
            total=total,
            message=f"Processing page {page_idx + 1} ({step + 1}/{total})",
        )

        outcome_status = await _run_page_with_isolation(
            runner=runner,
            job=job,
            expected_project=project,
            page_idx=page_idx,
            force=force,
            loader=loader,
            project_state=project_state,
            settings=settings,
            store=store,
            failures=stats.failures,
        )
        if outcome_status == "cancelled":
            await _finalize_cancellation(
                runner,
                job,
                notification_queue,
                step=step,
                total=total,
                stats=stats,
            )
            return
        if outcome_status == "skipped":
            stats.skipped_indices.append(page_idx)
        elif outcome_status == "kept_edited":
            stats.kept_edited_indices.append(page_idx)
        elif outcome_status == "ocr":
            stats.ocr_pages += 1

    _record_result(job, stats)
    summary = (
        f"OCR-all complete: {stats.ocr_pages} OCR'd, {len(stats.skipped_indices)} skipped, "
        f"{len(stats.failures)} failed."
    )
    if stats.kept_edited_indices:
        summary += f" {len(stats.kept_edited_indices)} kept because they were edited during OCR."
    await runner.update_progress(job.job_id, current=total, total=total, message=summary)
    _queue_completion_notification(
        notification_queue,
        summary=summary,
        ocr_pages=stats.ocr_pages,
        skipped_count=len(stats.skipped_indices),
        failed_count=len(stats.failures),
    )

    log.info(
        "ocr_all: complete project=%s ocr_pages=%d skipped=%d failed=%d",
        project_id,
        stats.ocr_pages,
        len(stats.skipped_indices),
        len(stats.failures),
    )


__all__ = ["handle_ocr_all"]
