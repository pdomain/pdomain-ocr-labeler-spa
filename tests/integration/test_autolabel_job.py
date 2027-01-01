"""Integration tests for the ``autolabel`` JobRunner handler."""

from __future__ import annotations

import asyncio
import contextlib
from pathlib import Path

import pytest
from pdomain_book_contracts.annotation import PageKind
from PIL import Image

from pdomain_ocr_labeler_spa.adapters.vision_llm.protocol import (
    AdapterHealth,
    BookContextSummary,
    NormalizedBBox,
    VisionLabelRequest,
    VisionLabelResponse,
    VisionPageKindCandidate,
    VisionWordCandidate,
)
from pdomain_ocr_labeler_spa.core.autolabel.proposal_store import AutolabelProposalStore
from pdomain_ocr_labeler_spa.core.jobs import JobEventBroker, JobRunner, JobStatus
from pdomain_ocr_labeler_spa.core.label_provenance import (
    LabelProvenanceLog,
    PageProvenance,
)
from pdomain_ocr_labeler_spa.core.models import Project
from pdomain_ocr_labeler_spa.core.notifications import NotificationQueue
from pdomain_ocr_labeler_spa.core.project_state import ProjectState


class _FakeVisionRunner:
    """Deterministic fake ``IVisionModelRunner`` recording requests."""

    def __init__(
        self,
        model_id: str,
        *,
        disagree_pages: set[int] | None = None,
        on_call: asyncio.Event | None = None,
    ) -> None:
        self._model_id = model_id
        self._disagree_pages = disagree_pages or set()
        self._on_call = on_call
        self.requests: list[VisionLabelRequest] = []

    @property
    def model_id(self) -> str:
        return self._model_id

    async def label_page(self, request: VisionLabelRequest) -> VisionLabelResponse:
        self.requests.append(request)
        if self._on_call is not None:
            self._on_call.set()
            loop = asyncio.get_running_loop()
            turn: asyncio.Future[None] = loop.create_future()
            loop.call_soon(turn.set_result, None)
            await turn

        page_idx = request.page_idx
        header_bbox = NormalizedBBox(0.3, 0.02, 0.7, 0.06)
        word_bbox = NormalizedBBox(0.1, 0.2, 0.4, 0.25)

        disagree = page_idx in self._disagree_pages
        word_text = "DivergentText" if disagree else f"Word{page_idx}"
        page_kind = PageKind.CHAPTER_OPENING if disagree else PageKind.BODY

        return VisionLabelResponse(
            model_id=self._model_id,
            page_idx=page_idx,
            words=(
                VisionWordCandidate(text="THE ODYSSEY", bbox=header_bbox, confidence=0.96),
                VisionWordCandidate(text=word_text, bbox=word_bbox, confidence=0.95),
            ),
            page_kind=VisionPageKindCandidate(kind=page_kind, confidence=0.94),
        )

    async def health_check(self) -> AdapterHealth:
        return AdapterHealth(model_id=self._model_id, healthy=True, detail="ok")


def _make_project(tmp_path: Path, page_count: int = 3) -> tuple[ProjectState, Path]:
    project_dir = tmp_path / "book"
    project_dir.mkdir(parents=True, exist_ok=True)
    image_paths: list[Path] = []
    for idx in range(page_count):
        img_path = project_dir / f"page_{idx:03d}.png"
        Image.new("RGB", (200, 300), color=(255, 255, 255)).save(img_path)
        image_paths.append(img_path)

    state = ProjectState()
    state.set_loaded_project(
        Project(
            project_id="book-1",
            project_root=project_dir,
            image_paths=image_paths,
            ground_truth_map={},
            total_pages=len(image_paths),
        )
    )
    return state, project_dir


async def _wait_job_terminal(runner: JobRunner, job_id: str, timeout: float = 5.0) -> None:
    broker = runner._broker
    q = await broker.listen(job_id)
    try:
        async with asyncio.timeout(timeout):
            job = runner.get_job(job_id)
            if job is not None and job.status in (
                JobStatus.COMPLETE,
                JobStatus.ERROR,
                JobStatus.CANCELLED,
            ):
                return
            async for _event in broker.drain(q):
                job = runner.get_job(job_id)
                if job is not None and job.status in (
                    JobStatus.COMPLETE,
                    JobStatus.ERROR,
                    JobStatus.CANCELLED,
                ):
                    return
    finally:
        await broker.unlisten(job_id, q)


async def _run_job_to_completion(runner: JobRunner, job_id: str) -> None:
    task = asyncio.create_task(runner.run_forever())
    try:
        await _wait_job_terminal(runner, job_id)
    finally:
        await runner.stop()
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task


@pytest.mark.asyncio
async def test_autolabel_two_pass_auto_apply_disagreement_and_sealed_eval(tmp_path: Path) -> None:
    project_state, project_dir = _make_project(tmp_path, page_count=4)

    # Seal page 2 as validation eval and page 3 as test eval.
    prov_log = LabelProvenanceLog(project_dir)
    prov_log.seal_eval(
        [PageProvenance(page_index=2, actor="human", provenance_tier="human_gold", eval_role=None)],
        split="validation",
        actor="human",
    )
    prov_log.seal_eval(
        [PageProvenance(page_index=3, actor="human", provenance_tier="human_gold", eval_role=None)],
        split="test",
        actor="human",
    )

    runner_a = _FakeVisionRunner("ollama:qwen2.5vl:7b")
    runner_b = _FakeVisionRunner("vllm:internvl2.5-8b", disagree_pages={1})

    broker = JobEventBroker()
    notifications = NotificationQueue()
    job_runner = JobRunner(
        broker,
        context={
            "project_state": project_state,
            "notification_queue": notifications,
            "autolabel_runners": [runner_a, runner_b],
        },
    )

    job_id = job_runner.submit(
        "autolabel",
        project_id="book-1",
        payload={
            "run_id": "run-int-1",
            "auto_apply": True,
            "agreement_threshold": 0.85,
            "enable_book_context": True,
        },
    )
    await _run_job_to_completion(job_runner, job_id)

    finished = job_runner.get_job(job_id)
    assert finished is not None
    assert finished.status == JobStatus.COMPLETE
    assert finished.result["run_id"] == "run-int-1"
    assert finished.result["proposal_count"] == 4

    # Pass 2 requests must have received synthesized BookContextSummary.
    pass2_a = [req for req in runner_a.requests if req.book_context is not None]
    assert len(pass2_a) == 2  # only unsealed pages 0 and 1
    assert isinstance(pass2_a[0].book_context, BookContextSummary)
    assert any("THE ODYSSEY" in h for h in pass2_a[0].book_context.running_headers)

    # Sealed pages 2 and 3 must NEVER be sent to vision models.
    called_pages = {req.page_idx for req in runner_a.requests + runner_b.requests}
    assert 2 not in called_pages
    assert 3 not in called_pages

    store = AutolabelProposalStore(project_dir)
    proposals = {p.page_idx: p for p in store.proposals(run_id="run-int-1")}
    assert proposals[0].status == "auto_applied"
    assert proposals[0].provenance_tier == "llm_silver"
    assert proposals[1].status == "disagreed"
    assert proposals[2].status == "refused_sealed_eval"
    assert proposals[3].status == "refused_sealed_eval"

    # Page 0 is stamped llm_silver + train; page 1 has no llm_silver stamp; pages 2 & 3 stay human_gold.
    assert prov_log.page_state(0).provenance_tier == "llm_silver"
    assert prov_log.page_state(0).eval_role == "train"
    assert prov_log.page_state(1).provenance_tier is None
    assert prov_log.page_state(2).provenance_tier == "human_gold"
    assert prov_log.page_state(2).eval_role == "validation"
    assert prov_log.page_state(3).provenance_tier == "human_gold"
    assert prov_log.page_state(3).eval_role == "test"

    # Disagreement from page 1 is surfaced.
    disagreements = store.disagreements(run_id="run-int-1")
    assert len(disagreements) >= 1
    assert all(d.page_idx == 1 for d in disagreements)


@pytest.mark.asyncio
async def test_autolabel_cancellation_and_resume(tmp_path: Path) -> None:
    project_state, project_dir = _make_project(tmp_path, page_count=3)

    first_call_event = asyncio.Event()
    runner_a = _FakeVisionRunner("ollama:qwen2.5vl:7b", on_call=first_call_event)
    runner_b = _FakeVisionRunner("vllm:internvl2.5-8b")

    broker = JobEventBroker()
    job_runner = JobRunner(
        broker,
        context={
            "project_state": project_state,
            "autolabel_runners": [runner_a, runner_b],
        },
    )

    job1_id = job_runner.submit(
        "autolabel",
        project_id="book-1",
        payload={
            "run_id": "run-resume-1",
            "auto_apply": False,
            "enable_book_context": False,
        },
    )
    runner_task = asyncio.create_task(job_runner.run_forever())
    try:
        await asyncio.wait_for(first_call_event.wait(), timeout=2.0)
        # Cancel after page 0 starts; page 0 completes and appends, remaining pages stop.
        await job_runner.request_cancel(job1_id)
        await _wait_job_terminal(job_runner, job1_id)
    finally:
        await job_runner.stop()
        runner_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await runner_task

    store = AutolabelProposalStore(project_dir)
    completed_after_cancel = store.completed_page_indices("run-resume-1")
    assert len(completed_after_cancel) < 3

    # Resume with the same run_id; already-completed pages are skipped.
    runner_a2 = _FakeVisionRunner("ollama:qwen2.5vl:7b")
    runner_b2 = _FakeVisionRunner("vllm:internvl2.5-8b")
    job_runner2 = JobRunner(
        JobEventBroker(),
        context={
            "project_state": project_state,
            "autolabel_runners": [runner_a2, runner_b2],
        },
    )
    job2_id = job_runner2.submit(
        "autolabel",
        project_id="book-1",
        payload={
            "run_id": "run-resume-1",
            "auto_apply": False,
            "enable_book_context": False,
        },
    )
    await _run_job_to_completion(job_runner2, job2_id)

    assert store.completed_page_indices("run-resume-1") == {0, 1, 2}
    resumed_pages = {req.page_idx for req in runner_a2.requests}
    assert resumed_pages.isdisjoint(completed_after_cancel)
