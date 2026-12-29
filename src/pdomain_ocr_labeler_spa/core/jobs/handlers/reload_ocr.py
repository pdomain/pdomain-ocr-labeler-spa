"""Reload-OCR job handler — spec-23-B1 / issue #307.

Spec authority:
- ``specs/23-page-payload-backend.md §6`` — fraction-based progress,
  ``LocalDoctrPageLoader.run_ocr`` dispatched via ``asyncio.to_thread``,
  outcome stored on ``ProjectState.page_states[idx].page_record``,
  ``ocr_failed`` notification on exception.
- ``docs/architecture/11-notifications.md §5.1`` — sequence diagram for
  the reload-OCR + SSE flow.

Handler entry-point: ``handle_reload_ocr(runner, job)`` — registered in
``core/jobs/runner._HANDLERS["reload_ocr"]``.

Job payload keys
----------------
``project_id``  str  — project identifier (also on ``job.project_id``).
``page_index``  int  — 0-based page index to (re-)run OCR for.
``force``       bool — when True, bypass cache/labeled lanes; the
                       handler only ever drives the OCR lane, so this
                       flag is forwarded informationally only (kept for
                       wire-shape stability with spec §6).

Runner context keys (read-only)
-------------------------------
``project_state``      ``ProjectState``      — required.
``notification_queue`` ``NotificationQueue`` — required.
``page_loader``        ``PageLoader``        — optional; injected by
                                               tests or by the route
                                               layer (M3 wiring). When
                                               absent the handler falls
                                               through to the production
                                               path below.
``predictor_cache``    ``PredictorCache``    — optional; used by the
                                               production path in
                                               ``_get_page_loader`` to
                                               build
                                               ``LocalDoctrPageLoader``.
                                               If absent and
                                               ``page_loader`` is also
                                               absent, an error follows
                                               when the production path
                                               runs.
``ocr_config_carrier`` ``OCRConfigCarrier``  — optional; supplies
                                               ``snapshot()`` for atomic
                                               model-key read. Same
                                               caveat as
                                               ``predictor_cache``.
``settings``           ``Settings``          — optional; supplies
                                               ``data_root`` /
                                               ``cache_root`` to
                                               ``LocalDoctrPageLoader``.
                                               Same caveat as
                                               ``predictor_cache``.

Progress reporting
------------------
Four ``update_progress`` calls per spec §6 (fractions 0.0 / 0.1 / 0.9 /
1.0). ``JobRunner.update_progress`` accepts integer ``current/total``
counters; we encode the four spec fractions as ``(0,10) (1,10) (9,10)
(10,10)`` so the wire ``current/total`` ratio reproduces the spec
fractions exactly.

Failure semantics
-----------------
The handler raises on loader exceptions; ``JobRunner._run_one`` catches
and transitions the job to ``ERROR`` with the exception text on
``error_message``. Before re-raising, we queue a ``NotificationKind.NEGATIVE``
notification with key ``ocr_failed`` so SPA clients see a banner +
toast independently of the SSE job stream. A ``run_ocr`` call exceeding
``Settings.ocr_timeout_s`` (see ``docs/architecture/02-backend.md``)
follows the same path via a re-raised ``TimeoutError``.
"""

from __future__ import annotations

import asyncio
import logging
from contextlib import nullcontext
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

from pdomain_book_contracts.annotation import PageKind

from ....settings import Settings
from ...notifications import NotificationKind, NotificationQueue
from ...page_state import PageLoader, PageLoadOutcome, PagePublishError, save_page_content_to_store
from ...project_state import PageState, ProjectState
from ..publication import job_change_broker
from ._ocr_commit import snapshot_page

if TYPE_CHECKING:
    from collections.abc import Callable

    from ...automation.events import AutomationBroker
    from ...page_lineage import BoundaryOp
    from ...persistence.page_store import LabelerPageStore
    from ..runner import Job, JobRunner

log = logging.getLogger(__name__)

# Spec §6 progress fractions, encoded as (current, total) pairs so the
# integer-counter ``update_progress`` API reproduces the fractions.
_PROGRESS_TOTAL = 10
_PROGRESS_STAGES: tuple[tuple[int, str], ...] = (
    (0, "Loading OCR model"),
    (1, "Running OCR"),
    (9, "Persisting cached envelope"),
    (10, "Done"),
)


def _get_required_context(runner: JobRunner) -> tuple[ProjectState, NotificationQueue]:
    """Pull the required carriers off ``runner.context``; raise if absent."""
    ctx: dict[str, Any] = runner.context
    project_state = ctx.get("project_state")
    notification_queue = ctx.get("notification_queue")
    if not isinstance(project_state, ProjectState):
        raise RuntimeError("reload_ocr: runner.context['project_state'] is not wired")
    if not isinstance(notification_queue, NotificationQueue):
        raise RuntimeError("reload_ocr: runner.context['notification_queue'] is not wired")
    return project_state, notification_queue


def _get_page_loader(
    runner: JobRunner,
    project_state: ProjectState,
    settings: Settings,
    *,
    job_id: str | None = None,
    page_index: int | None = None,
    engine: Literal["local_doctr", "tesseract"] | None = None,
) -> PageLoader:
    """Return the active ``PageLoader``, building one on-demand if needed.

    Priority:
    1. If ``runner.context["page_loader"]`` is already set (test injection
       or explicit route-layer wiring), use it directly — this preserves
       the existing isolation pattern.
    2. Otherwise, build a ``LocalDoctrPageLoader`` from the production
       context keys ``predictor_cache`` / ``ocr_config_carrier``.
       Raises ``RuntimeError`` when the project hasn't been loaded yet.

    The function signature accepts ``project_state`` and ``settings``
    explicitly so callers don't have to pull them a second time off
    ``runner.context`` after ``_get_required_context`` already did so.
    """
    with project_state.mutation_lock:
        project = project_state.loaded_project
        if project is None:
            raise RuntimeError("reload_ocr: no project loaded")
        if job_id is not None:
            queued = runner.get_job(job_id)
            if queued is None:
                raise RuntimeError("reload_ocr: queued job no longer exists")
            expected_project_id = queued.project_id or queued.payload.get("project_id")
            if expected_project_id != project.project_id:
                raise RuntimeError("reload_ocr: project changed since job was queued")

    # Fast path: explicit injection (tests + future route-layer wiring).
    loader = runner.context.get("page_loader")
    if loader is not None:
        return loader  # type: ignore[return-value]

    # Production path: build LocalDoctrPageLoader on-demand.
    from ....adapters.ocr.page_loader_factory import build_page_loader

    ctx: dict[str, Any] = runner.context
    page_lease = runner.get_labeling_page_lease(job_id) if job_id is not None else None
    image_descriptor = None if page_lease is None else page_lease.image_descriptor

    def resolve_job_image(requested_page_index: int) -> Path:
        if image_descriptor is None or page_index is None or requested_page_index != page_index:
            raise ValueError("reload_ocr job has no verified source image for this page")
        return Path(f"/proc/self/fd/{image_descriptor}")

    return build_page_loader(
        project=project,
        settings=settings,
        context=ctx,
        engine=engine,
        cancelled=(lambda: runner.is_cancelled(job_id)) if job_id is not None else None,
        store=ctx.get("page_store"),  # LabelerPageStore | None
        image_path_resolver=resolve_job_image if page_lease is not None else None,
    )


def _read_edited_image_blob(
    runner: JobRunner,
    project_state: ProjectState,
    page_index: int,
) -> bytes | None:
    """Read the persisted post-erase edited-image blob bytes, or ``None``.

    Lane A / Task A4. The erase-pixels route stores the edited PNG bytes in the
    project's ``LabelerPageStore`` blob store and records the content hash on
    ``PageState.edited_image_blob``. This reads that blob back. Returns ``None``
    when no edit has been persisted, no store is wired, or the read fails.
    """
    pstate = project_state.get_page_state(page_index)
    blob_hash = getattr(pstate, "edited_image_blob", None) if pstate is not None else None
    if not blob_hash:
        return None
    store = runner.context.get("page_store")
    if store is None:
        return None
    try:
        return store.blobs.read(blob_hash)
    except Exception as exc:  # pragma: no cover - defensive
        log.warning("reload_ocr: failed to read edited-image blob %s: %s", blob_hash, exc)
        return None


def _prior_confirmed_page_kind(
    project_state: ProjectState, page_index: int, loader: PageLoader | None = None
) -> PageKind | None:
    """The page's current confirmed kind, read before OCR replaces its ``Page``.

    pdomain-ocr-synth's docs/specs/2026-09-17-page-kind-review-design.md
    "Re-OCR and rotation keep the confirmed kind": each caller (reload OCR,
    rotation, auto-rotate-all) reads the prior kind from page state before it
    runs OCR and passes it to ``run_ocr``, which sets it on the fresh ``Page``
    before the OCR result is saved. Duck-typed (not an ``isinstance(Page)``
    check) so this works the same whether the loaded payload is a real
    ``pdomain_book_tools.ocr.page.Page`` or a test double exposing the same
    attribute. Returns ``None`` when no page is loaded or it carries no
    confirmed kind.
    """
    pstate = project_state.get_page_state(page_index)
    record = None if pstate is None else pstate.page_record
    if record is None and loader is not None:
        record = loader.load_labeled(page_index)
    if record is None:
        return None
    kind = getattr(record.payload, "page_kind", None)
    return kind if isinstance(kind, PageKind) else None


def _apply_reocr_outcome(
    project_state: ProjectState,
    page_index: int,
    outcome: PageLoadOutcome,
) -> None:
    """Write an OCR outcome back to ``ProjectState`` in-place.

    Shared by ``handle_reload_ocr`` and ``handle_rotate_page`` so neither
    copies this lock+generation-bump block.  Holds ``project_state._lock``
    for the write only; callers must have run OCR outside the lock.
    """
    with project_state._lock:
        existing = project_state._page_states.get(page_index)
        if existing is None:
            existing = PageState(page_index=page_index)
            project_state._page_states[page_index] = existing
        existing.page_record = outcome
        # Stamp page_id from the OCR result onto PageState so subsequent
        # mutation routes can fire event-store saves (M9 wiring).
        # Always overwrite (no "if None" guard): forced re-OCR produces a NEW
        # page_id (Page.page_id is uuid4); keeping the stale id means saves after
        # re-OCR target the old aggregate while the ProjectAggregate now points
        # at the new one — post-re-OCR edits are silently lost on restart.
        page_payload_obj = getattr(outcome, "payload", None)
        labeler_page_id = getattr(page_payload_obj, "_labeler_page_id", None)
        if labeler_page_id is not None:
            existing.page_id = labeler_page_id
            log.debug(
                "_apply_reocr_outcome: stamped page_id=%s on pstate page=%d",
                labeler_page_id,
                page_index,
            )
        if existing.logical_page_id is None:
            from uuid import UUID

            from ...typography_review import stable_page_id

            project = project_state._loaded_project
            if project is not None:
                existing.logical_page_id = UUID(
                    stable_page_id(project_id=project.project_id, page_index=page_index)
                )
        # Per-page generation bump (spec-23-B2 / spec §4 + §8): mark the
        # page dirty so subsequent ``POST .../save`` or ``save_project``
        # passes pick it up.
        existing.generation += 1
        existing.ocr_revision = existing.revision
        project_state._generation += 1


def _finalize_reocr_outcome(
    project_state: ProjectState,
    page_index: int,
    outcome: PageLoadOutcome,
    *,
    page_kind_sent: PageKind | None,
    page_store: LabelerPageStore | None,
    expected_project_id: str,
    change_broker: AutomationBroker | None = None,
    hydrate_sidecars: bool = False,
    commit_if: Callable[[PageState | None], bool] | None = None,
    boundary_op: BoundaryOp = "reocr",
) -> bool:
    """Commit ``outcome`` as the page, unless ``commit_if`` rejects the slot.

    Returns ``False`` when the outcome was discarded. A discarded outcome
    changes neither the in-memory page nor the project index.
    """
    with change_broker.lock if change_broker is not None else nullcontext():
        before = project_state.get_page_state(page_index)
        generation = before.generation if before is not None else None
        committed = _finalize_reocr_outcome_locked(
            project_state,
            page_index,
            outcome,
            page_kind_sent=page_kind_sent,
            page_store=page_store,
            expected_project_id=expected_project_id,
            commit_if=commit_if,
            boundary_op=boundary_op,
        )
        after = project_state.get_page_state(page_index)
        if hydrate_sidecars and after is not None and after.generation != generation:
            from ...labeler_sidecars import apply_sidecars_from_payload

            apply_sidecars_from_payload(after, outcome.payload)
        if change_broker is not None and after is not None and after.generation != generation:
            _ = change_broker.publish(
                "page_changed",
                project_id=expected_project_id,
                page_index=page_index,
                generation=after.generation,
            )
    return committed


def _finalize_reocr_outcome_locked(
    project_state: ProjectState,
    page_index: int,
    outcome: PageLoadOutcome,
    *,
    page_kind_sent: PageKind | None,
    page_store: Any | None,
    expected_project_id: str,
    commit_if: Callable[[PageState | None], bool] | None,
    boundary_op: BoundaryOp,
) -> bool:
    """Recheck the confirmed kind for a race, then swap in the OCR outcome.

    Fixes the re-OCR race in pdomain-ocr-synth's docs/specs/2026-09-17-page-
    kind-review-design.md "Re-OCR and rotation keep the confirmed kind":
    ``run_ocr`` runs for seconds with no lock held, so a confirm (single or
    bulk) can land on the *old* page in that window, saving a fresh blob
    under a new ``page_id`` with a correct marker while the OLD page's blob
    (and this OCR outcome, already saved with the STALE ``page_kind_sent``)
    disagree with it.

    Holds this page's lock (the same lock ``_confirm_page_kind_locked``
    takes) for the whole window: re-reads the live confirmed kind, and if a
    confirm changed it while OCR ran, patches the fresh ``Page`` and re-saves
    it to the store — the same save path the confirm route uses, under the
    fresh ``page_id`` this OCR outcome carries — before performing the
    ``_apply_reocr_outcome`` swap. No confirm can land between the recheck
    and the swap because both critical sections serialize on the same lock.

    ``page_kind_sent`` is duck-typed against the fresh payload the same way
    ``_prior_confirmed_page_kind`` reads it: a payload without a settable
    ``page_kind`` (a test double's plain ``dict``) is left alone.

    ``expected_project_id`` guards against a second race: every caller
    (``reload_ocr``, ``rotate_page``, ``auto_rotate_all``, ``load_page``)
    runs OCR on a worker thread with no project lock held, so a concurrent
    ``POST .../projects/load`` (or an unload) can swap
    ``ProjectState.loaded_project`` to a different book — or to none —
    before this outcome comes back. The write below is keyed by
    ``page_index`` alone, so writing it unconditionally would land this
    outcome in whatever project happens to be loaded *now*, not the one the
    caller captured at submission time. Mirrors the pin re-check
    ``propose_regions`` already does in its own lazy-load loop
    (``_project_still_pinned`` in ``core/jobs/handlers/propose_regions.py``),
    applied here at the one shared write site instead of once per caller.
    """
    loaded = project_state.loaded_project
    if loaded is None or loaded.project_id != expected_project_id:
        log.warning(
            "_finalize_reocr_outcome: expected project=%s but project=%s is loaded — "
            "dropping OCR outcome for page=%d",
            expected_project_id,
            loaded.project_id if loaded is not None else None,
            page_index,
        )
        return False
    page_lock = project_state.get_page_lock(page_index)
    with project_state.mutation_lock, page_lock:
        if commit_if is not None and not commit_if(project_state.get_page_state(page_index)):
            log.info("_finalize_reocr_outcome: page=%d changed while OCR ran; result discarded", page_index)
            return False
        if outcome.publish is not None:
            outcome.publish(boundary_op=boundary_op)
        current_kind = _prior_confirmed_page_kind(project_state, page_index)
        old = project_state.get_page_state(page_index)
        # With no page in memory there is nothing newer than what OCR was sent.
        if old is not None and old.page_record is not None and current_kind != page_kind_sent:
            fresh_payload = getattr(outcome, "payload", None)
            if fresh_payload is not None and hasattr(fresh_payload, "page_kind"):
                fresh_payload.page_kind = current_kind
                new_page_id = getattr(fresh_payload, "_labeler_page_id", None)
                if page_store is not None and new_page_id is not None:
                    try:
                        save_page_content_to_store(
                            page_id=new_page_id,
                            page=fresh_payload,
                            store=page_store,
                            changes=[
                                {
                                    "type": "page_kind",
                                    "page_index": page_index,
                                    "kind": current_kind.value if current_kind is not None else None,
                                }
                            ],
                        )
                    except Exception as exc:
                        log.warning(
                            "_finalize_reocr_outcome: failed to re-persist the recheck kind "
                            "page=%d page_id=%s: %s",
                            page_index,
                            new_page_id,
                            exc,
                        )
        _apply_reocr_outcome(project_state, page_index, outcome)
    return True


async def handle_reload_ocr(runner: JobRunner, job: Job) -> None:
    """Run OCR for a single page and store the outcome on ``ProjectState``.

    Spec §6 contract. Raises on loader failure; the runner converts to
    a terminal ``error`` state. Notifications are queued via
    ``NotificationQueue`` per spec 11.
    """
    payload: dict[str, Any] = job.payload
    page_index: int = int(payload.get("page_index", 0))
    project_id: str = job.project_id or str(payload.get("project_id", ""))
    use_edited_image: bool = bool(payload.get("use_edited_image", False))
    engine = payload.get("engine")
    if engine not in (None, "local_doctr", "tesseract"):
        raise ValueError(f"unsupported OCR engine: {engine!r}")

    project_state, notification_queue = _get_required_context(runner)
    settings = runner.context.get("settings")
    if not isinstance(settings, Settings):
        raise RuntimeError(
            "reload_ocr: runner.context['settings'] is not wired; "
            "bootstrap must inject settings before OCR jobs can run"
        )

    log.info(
        "reload_ocr: project=%s page=%d job=%s",
        project_id,
        page_index,
        job.job_id,
    )

    # Stage 1 — 0.0 / "Loading OCR model".
    current, message = _PROGRESS_STAGES[0]
    await runner.update_progress(job.job_id, current=current, total=_PROGRESS_TOTAL, message=message)

    loader = _get_page_loader(
        runner,
        project_state,
        settings,
        job_id=job.job_id,
        page_index=page_index,
        engine=engine,
    )

    # Stage 2 — 0.1 / "Running OCR".
    current, message = _PROGRESS_STAGES[1]
    await runner.update_progress(job.job_id, current=current, total=_PROGRESS_TOTAL, message=message)

    # Lane A / Task A4: when the caller asks to re-OCR the edited image, read
    # the persisted post-erase blob and hand its bytes to the loader so OCR
    # runs against the erased pixels rather than the pristine on-disk file.
    edited_image_bytes: bytes | None = None
    if use_edited_image:
        edited_image_bytes = _read_edited_image_blob(runner, project_state, page_index)
        if edited_image_bytes is None:
            log.info(
                "reload_ocr: use_edited_image=True but no edited-image blob for page=%d; "
                "falling back to the on-disk source image",
                page_index,
            )

    # pdomain-ocr-synth's docs/specs/2026-09-17-page-kind-review-design.md
    # "Re-OCR and rotation keep the confirmed kind" — read before the fresh
    # Page replaces this one.
    page_kind = _prior_confirmed_page_kind(project_state, page_index, loader)
    project = project_state.loaded_project
    if project is None or project.project_id != project_id:
        raise RuntimeError("reload_ocr: project changed since job was queued")
    start = snapshot_page(project_state, project, page_index, runner.context.get("page_store"))

    timeout_s = settings.ocr_timeout_s
    try:
        if edited_image_bytes is not None:
            ocr_coro = asyncio.to_thread(
                loader.run_ocr, page_index, edited_image_bytes=edited_image_bytes, page_kind=page_kind
            )
        else:
            ocr_coro = asyncio.to_thread(loader.run_ocr, page_index, page_kind=page_kind)
        if timeout_s > 0:
            outcome: PageLoadOutcome = await asyncio.wait_for(ocr_coro, timeout=timeout_s)
        else:
            outcome = await ocr_coro
    except TimeoutError as exc:
        # docs/architecture/02-backend.md: cancelling this
        # await does NOT kill the OS thread running ``run_ocr`` — see
        # ``Settings.ocr_timeout_s`` docstring. Queue a NEGATIVE
        # notification, then re-raise so the runner records the error
        # on the job (same failure path as an OCR exception below).
        # ``asyncio.wait_for`` raises a bare ``TimeoutError()`` with no
        # message, so ``JobRunner._run_one``'s ``str(exc)`` would
        # otherwise store an empty ``error_message`` — re-raise a new
        # ``TimeoutError`` carrying the descriptive message instead.
        message = f"OCR timed out for page {page_index + 1} after {timeout_s}s"
        notification_queue.queue(NotificationKind.NEGATIVE, message)
        log.error("reload_ocr: %s project=%s", message, project_id)
        raise TimeoutError(message) from exc
    except Exception as exc:
        # Spec §6: ``ocr_failed`` notification on exception. Queue first,
        # then re-raise so the runner records the error on the job.
        notification_queue.queue(
            NotificationKind.NEGATIVE,
            f"OCR failed for page {page_index + 1}: {exc}",
        )
        log.exception("reload_ocr: OCR failed project=%s page=%d", project_id, page_index)
        raise

    # Stage 3 — 0.9 / "Persisting cached envelope".
    current, message = _PROGRESS_STAGES[2]
    await runner.update_progress(job.job_id, current=current, total=_PROGRESS_TOTAL, message=message)

    try:
        committed = _finalize_reocr_outcome(
            project_state,
            page_index,
            outcome,
            page_kind_sent=page_kind,
            page_store=runner.context.get("page_store"),
            expected_project_id=project_id,
            change_broker=job_change_broker(runner),
            commit_if=start.still_unedited,
        )
    except PagePublishError as exc:
        notification_queue.queue(NotificationKind.NEGATIVE, f"OCR failed: {exc}")
        raise
    if not committed:
        if not start.project_is_loaded():
            message = f"OCR of page {page_index + 1} was discarded: the project changed"
            notification_queue.queue(NotificationKind.NEGATIVE, message)
            raise RuntimeError(message)
        job.result["kept_edited_pages"] = 1
        job.result["kept_edited_indices"] = [page_index]
        notification_queue.queue(
            NotificationKind.WARNING,
            f"Page {page_index + 1} was edited while OCR ran; the edited page was kept",
        )
        await runner.update_progress(
            job.job_id, current=_PROGRESS_TOTAL, total=_PROGRESS_TOTAL, message="Edited page kept"
        )
        return

    # Stage 4 — 1.0 / "Done".
    current, message = _PROGRESS_STAGES[3]
    await runner.update_progress(job.job_id, current=current, total=_PROGRESS_TOTAL, message=message)

    # Success notification (spec 11 §2.2 — kind=positive).
    notification_queue.queue(
        NotificationKind.POSITIVE,
        f"OCR complete for page {page_index + 1}",
    )

    log.info(
        "reload_ocr: complete project=%s page=%d job=%s",
        project_id,
        page_index,
        job.job_id,
    )


__all__ = [
    "_apply_reocr_outcome",
    "_finalize_reocr_outcome",
    "_get_page_loader",
    "_prior_confirmed_page_kind",
    "handle_reload_ocr",
]
