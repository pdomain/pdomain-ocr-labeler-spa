"""``autolabel`` job handler: two-pass multi-model consensus auto-labeling.

Orchestrates:
1. Eval-split guard per page (refuses sealed ``validation`` / ``test`` pages
   and records ``refused_sealed_eval`` in ``.pd-pages/autolabel-proposals.jsonl``).
2. Pass 1 cross-page book-context synthesis (``synthesize_book_context_from_responses``).
3. Pass 2 multi-model inference behind ``IVisionModelRunner`` with book context,
   pure consensus scoring, append-only proposal persistence, and optional
   ``llm_silver`` auto-apply through ``apply_consensus_to_page_store``.
4. Cooperative cancellation between pages with resumable ``run_id`` tracking.
"""

from __future__ import annotations

import asyncio
import io
import logging
import mimetypes
import uuid
from collections.abc import Callable, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

from PIL import Image

from pdomain_ocr_labeler_spa.adapters.vision_llm.protocol import (
    BookContextSummary,
    IVisionModelRunner,
    VisionLabelRequest,
    VisionLabelResponse,
    VisionTaskFlags,
)
from pdomain_ocr_labeler_spa.adapters.vision_llm.registry import build_vision_runners
from pdomain_ocr_labeler_spa.core.autolabel.book_context import (
    synthesize_book_context_from_responses,
)
from pdomain_ocr_labeler_spa.core.autolabel.consensus import compute_page_consensus
from pdomain_ocr_labeler_spa.core.autolabel.models import ConsensusConfig
from pdomain_ocr_labeler_spa.core.autolabel.proposal_store import (
    AutolabelProposalRecord,
    AutolabelProposalStore,
    AutolabelRunRecord,
    EvalSplitProtectedError,
    apply_consensus_to_page_store,
    assert_page_not_sealed_eval,
)
from pdomain_ocr_labeler_spa.core.jobs.handlers._labeling_page_lease import (
    leased_labeling_page,
)
from pdomain_ocr_labeler_spa.core.notifications import NotificationKind, NotificationQueue
from pdomain_ocr_labeler_spa.core.persistence.page_store import LabelerPageStore
from pdomain_ocr_labeler_spa.core.project_state import ProjectState
from pdomain_ocr_labeler_spa.settings import Settings

if TYPE_CHECKING:
    from pdomain_ocr_labeler_spa.core.jobs.runner import Job, JobRunner

log = logging.getLogger(__name__)

RunnerFactory = Callable[[Sequence[str]], Sequence[IVisionModelRunner]]


def _resolve_runners(runner: JobRunner, model_specs: Sequence[str]) -> list[IVisionModelRunner]:
    ctx: dict[str, Any] = runner.context
    injected = ctx.get("autolabel_runners")
    if injected is not None:
        return list(injected)
    factory = ctx.get("autolabel_runner_factory")
    if callable(factory):
        built = factory(model_specs)
        if isinstance(built, Sequence):
            return [item for item in built if isinstance(item, IVisionModelRunner)]
    settings = ctx.get("settings")
    if not isinstance(settings, Settings):
        settings = Settings()
    if not model_specs:
        raise ValueError("autolabel: at least one vision model spec is required")
    return build_vision_runners(model_specs, settings=settings)


def _read_page_image(
    project_state: ProjectState,
    page_idx: int,
) -> tuple[bytes, int, int, str]:
    """Read verified page image bytes and dimensions through a labeling lease."""
    with leased_labeling_page(project_state, page_idx):
        img_path = project_state.labeling_image_path(page_idx)
        raw_bytes = img_path.read_bytes()
    mime_type, _ = mimetypes.guess_type(str(img_path))
    if not mime_type or not mime_type.startswith("image/"):
        mime_type = "image/png"
    with Image.open(io.BytesIO(raw_bytes)) as img:
        width, height = img.size
    return raw_bytes, width, height, mime_type


def _parse_page_indices(payload: dict[str, Any], total_pages: int) -> list[int]:
    raw = payload.get("page_indices")
    if raw is None:
        return list(range(total_pages))
    if not isinstance(raw, list):
        raise ValueError("autolabel: page_indices must be a list of ints")
    indices: list[int] = []
    seen: set[int] = set()
    for item in raw:
        if isinstance(item, bool) or not isinstance(item, int):
            raise ValueError(f"autolabel: invalid page index {item!r}")
        if 0 <= item < total_pages and item not in seen:
            seen.add(item)
            indices.append(item)
    return indices


def _parse_task_flags(payload: dict[str, Any]) -> VisionTaskFlags:
    raw = payload.get("tasks")
    if not isinstance(raw, dict):
        return VisionTaskFlags()
    return VisionTaskFlags(
        ocr=bool(raw.get("ocr", True)),
        layout=bool(raw.get("layout", True)),
        page_kind=bool(raw.get("page_kind", True)),
    )


def _parse_consensus_config(payload: dict[str, Any]) -> ConsensusConfig:
    threshold = payload.get("agreement_threshold", 0.85)
    min_models = payload.get("min_models", 2)
    return ConsensusConfig(
        min_models=int(min_models),
        agreement_threshold=float(threshold),
    )


def _resolve_page_store(runner: JobRunner, project_root: Path) -> LabelerPageStore | None:
    store = runner.context.get("page_store")
    if isinstance(store, LabelerPageStore):
        return store
    return None


async def _validate_submitted_project(
    runner: JobRunner,
    job: Job,
    loaded_project_id: str,
) -> bool:
    submitted_project_id = job.project_id
    if submitted_project_id is None:
        payload_project_id = job.payload.get("project_id")
        submitted_project_id = payload_project_id if isinstance(payload_project_id, str) else None
    if submitted_project_id is None or submitted_project_id == loaded_project_id:
        return True
    log.warning(
        "autolabel: job=%s queued for project=%s but project=%s is loaded — refusing",
        job.job_id,
        submitted_project_id,
        loaded_project_id,
    )
    await runner.update_progress(
        job.job_id,
        current=0,
        total=0,
        message=(
            f"Project changed since this run was queued: "
            f"expected {submitted_project_id}, found {loaded_project_id}"
        ),
    )
    return False


async def _filter_sealed_eval_pages(
    runner: JobRunner,
    job: Job,
    *,
    project_root: Path,
    proposal_store: AutolabelProposalStore,
    pending_pages: Sequence[int],
    run_id: str,
    model_ids: tuple[str, ...],
    processed: int,
    total: int,
) -> tuple[list[int], int, int]:
    eligible_pages: list[int] = []
    refused_sealed_count = 0
    for page_idx in pending_pages:
        try:
            assert_page_not_sealed_eval(project_root, page_idx)
        except EvalSplitProtectedError as exc:
            proposal_store.append_proposal(
                AutolabelProposalRecord(
                    proposal_id=f"{run_id}-p{page_idx:04d}",
                    run_id=run_id,
                    page_idx=page_idx,
                    model_ids=model_ids,
                    status="refused_sealed_eval",
                    can_auto_apply=False,
                    agreement_score=0.0,
                    created_at=datetime.now(UTC).isoformat(),
                    detail=str(exc),
                )
            )
            refused_sealed_count += 1
            processed += 1
            await runner.update_progress(
                job.job_id,
                current=processed,
                total=total,
                message=f"Refused sealed eval page {page_idx}",
            )
            continue
        eligible_pages.append(page_idx)
    return eligible_pages, refused_sealed_count, processed


async def _run_pass1_book_context(
    runner: JobRunner,
    job: Job,
    *,
    project_state: ProjectState,
    pass1_runner: IVisionModelRunner,
    eligible_pages: Sequence[int],
    processed: int,
    total: int,
) -> tuple[BookContextSummary | None, bool]:
    await runner.update_progress(
        job.job_id,
        current=processed,
        total=total,
        message=f"Pass 1: synthesizing book context across {len(eligible_pages)} page(s)",
    )
    pass1_responses: list[VisionLabelResponse] = []
    for page_idx in eligible_pages:
        if runner.is_cancelled(job.job_id):
            await runner.update_progress(
                job.job_id,
                current=processed,
                total=total,
                message=f"Cancelled during Pass 1 ({processed}/{total} pages)",
            )
            return None, True
        try:
            image_bytes, width, height, mime_type = await asyncio.to_thread(
                _read_page_image, project_state, page_idx
            )
        except (OSError, ValueError) as exc:
            log.warning("autolabel Pass 1: skipping page %d: %s", page_idx, exc)
            continue
        pass1_req = VisionLabelRequest(
            image_bytes=image_bytes,
            image_width=width,
            image_height=height,
            mime_type=mime_type,
            page_idx=page_idx,
            book_context=None,
            tasks=VisionTaskFlags(ocr=True, layout=True, page_kind=False),
        )
        pass1_responses.append(await pass1_runner.label_page(pass1_req))
    summary = synthesize_book_context_from_responses(pass1_responses).summary if pass1_responses else None
    return summary, False


def _ensure_run_header(
    proposal_store: AutolabelProposalStore,
    *,
    run_id: str,
    project_id: str,
    model_ids: tuple[str, ...],
    target_pages: Sequence[int],
    auto_apply: bool,
    agreement_threshold: float,
    book_context: BookContextSummary | None,
) -> None:
    existing_run_ids = {r.run_id for r in proposal_store.runs()}
    if run_id in existing_run_ids:
        return
    proposal_store.append_run(
        AutolabelRunRecord(
            run_id=run_id,
            project_id=project_id,
            model_ids=model_ids,
            page_indices=tuple(target_pages),
            auto_apply=auto_apply,
            agreement_threshold=agreement_threshold,
            created_at=datetime.now(UTC).isoformat(),
            book_context=book_context,
        )
    )


async def _label_and_record_page(
    *,
    project_state: ProjectState,
    project_root: Path,
    proposal_store: AutolabelProposalStore,
    page_store: LabelerPageStore | None,
    runners: Sequence[IVisionModelRunner],
    run_id: str,
    page_idx: int,
    book_context: BookContextSummary | None,
    tasks: VisionTaskFlags,
    consensus_config: ConsensusConfig,
    auto_apply: bool,
) -> str:
    try:
        image_bytes, width, height, mime_type = await asyncio.to_thread(
            _read_page_image, project_state, page_idx
        )
    except (OSError, ValueError) as exc:
        log.warning("autolabel Pass 2: skipping page %d: %s", page_idx, exc)
        return "skipped"

    request = VisionLabelRequest(
        image_bytes=image_bytes,
        image_width=width,
        image_height=height,
        mime_type=mime_type,
        page_idx=page_idx,
        book_context=book_context,
        tasks=tasks,
    )
    responses = list(await asyncio.gather(*(r.label_page(request) for r in runners)))
    consensus = compute_page_consensus(
        responses,
        config=consensus_config,
        proposal_id=f"{run_id}-p{page_idx:04d}",
    )
    record = AutolabelProposalRecord.from_consensus(
        run_id=run_id,
        consensus=consensus,
        raw_responses=responses,
    )
    proposal_store.append_proposal(record)

    if auto_apply and consensus.can_auto_apply:
        page_state = project_state.get_page_state(page_idx)
        page_id = getattr(page_state, "page_id", None) if page_state is not None else None
        page_obj = getattr(page_state, "page_model", None) if page_state is not None else None
        apply_consensus_to_page_store(
            project_root=project_root,
            proposal=record,
            page_store=page_store,
            page_id=page_id,
            page=page_obj,
        )
        return "auto_applied"
    if consensus.status in ("disagreed", "needs_review"):
        return "disagreed"
    return "recorded"


async def handle_autolabel(runner: JobRunner, job: Job) -> None:
    """Execute a multi-model consensus auto-labeling run over the active project."""
    ctx: dict[str, Any] = runner.context
    project_state = ctx.get("project_state")
    if not isinstance(project_state, ProjectState):
        raise RuntimeError("autolabel: runner.context['project_state'] is not wired")
    notification_queue = ctx.get("notification_queue")

    project = project_state.loaded_project
    if project is None:
        await runner.update_progress(job.job_id, current=0, total=0, message="No project loaded")
        return

    if not await _validate_submitted_project(runner, job, project.project_id):
        return

    raw_models = job.payload.get("models") or []
    model_specs = [str(m) for m in raw_models] if isinstance(raw_models, list) else []
    runners = _resolve_runners(runner, model_specs)
    model_ids = tuple(r.model_id for r in runners)

    auto_apply = bool(job.payload.get("auto_apply", False))
    enable_book_context = bool(job.payload.get("enable_book_context", True))
    tasks = _parse_task_flags(job.payload)
    consensus_config = _parse_consensus_config(job.payload)
    target_pages = _parse_page_indices(job.payload, len(project.image_paths))

    raw_run_id = job.payload.get("run_id")
    run_id = (
        raw_run_id.strip()
        if isinstance(raw_run_id, str) and raw_run_id.strip()
        else f"autolabel-{uuid.uuid4().hex[:12]}"
    )

    project_root = Path(project.project_root)
    proposal_store = AutolabelProposalStore(project_root)
    completed_pages = proposal_store.completed_page_indices(run_id)
    pending_pages = [idx for idx in target_pages if idx not in completed_pages]

    total = len(target_pages)
    processed = len(completed_pages.intersection(target_pages))
    await runner.update_progress(
        job.job_id,
        current=processed,
        total=total,
        message=f"Starting autolabel run {run_id} ({len(pending_pages)} pending page(s))",
    )

    eligible_pages, refused_sealed_count, processed = await _filter_sealed_eval_pages(
        runner,
        job,
        project_root=project_root,
        proposal_store=proposal_store,
        pending_pages=pending_pages,
        run_id=run_id,
        model_ids=model_ids,
        processed=processed,
        total=total,
    )

    book_context: BookContextSummary | None = None
    if enable_book_context and eligible_pages and runners:
        book_context, cancelled = await _run_pass1_book_context(
            runner,
            job,
            project_state=project_state,
            pass1_runner=runners[0],
            eligible_pages=eligible_pages,
            processed=processed,
            total=total,
        )
        if cancelled:
            job.result["run_id"] = run_id
            job.result["proposal_count"] = processed
            return

    _ensure_run_header(
        proposal_store,
        run_id=run_id,
        project_id=project.project_id,
        model_ids=model_ids,
        target_pages=target_pages,
        auto_apply=auto_apply,
        agreement_threshold=consensus_config.agreement_threshold,
        book_context=book_context,
    )

    page_store = _resolve_page_store(runner, project_root)
    counts = {"auto_applied": 0, "disagreed": 0, "skipped": 0, "recorded": 0}

    for page_idx in eligible_pages:
        if runner.is_cancelled(job.job_id):
            await runner.update_progress(
                job.job_id,
                current=processed,
                total=total,
                message=f"Cancelled ({processed}/{total} pages completed)",
            )
            break

        outcome = await _label_and_record_page(
            project_state=project_state,
            project_root=project_root,
            proposal_store=proposal_store,
            page_store=page_store,
            runners=runners,
            run_id=run_id,
            page_idx=page_idx,
            book_context=book_context,
            tasks=tasks,
            consensus_config=consensus_config,
            auto_apply=auto_apply,
        )
        counts[outcome] += 1
        processed += 1
        if outcome != "skipped":
            await runner.update_progress(
                job.job_id,
                current=processed,
                total=total,
                message=f"Auto-labeled page {page_idx} ({processed}/{total})",
            )

    job.result["run_id"] = run_id
    job.result["proposal_count"] = processed
    job.result["skipped_pages"] = counts["skipped"]

    if isinstance(notification_queue, NotificationQueue):
        notification_queue.queue(
            NotificationKind.INFO,
            (
                f"Autolabel run {run_id}: {processed}/{total} page(s), "
                f"{counts['auto_applied']} auto-applied, {counts['disagreed']} disagreed, "
                f"{refused_sealed_count} refused (sealed eval)"
            ),
        )


__all__ = ["handle_autolabel"]
