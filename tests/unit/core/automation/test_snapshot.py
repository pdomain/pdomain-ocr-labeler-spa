from __future__ import annotations

import asyncio
import threading
from pathlib import Path

from pdomain_ocr_labeler_spa.core.automation.service import AutomationService
from pdomain_ocr_labeler_spa.core.jobs.events import JobEventBroker
from pdomain_ocr_labeler_spa.core.jobs.runner import JobRunner
from pdomain_ocr_labeler_spa.core.models import Project
from pdomain_ocr_labeler_spa.core.project_state import PageState, ProjectState


async def test_snapshot_cannot_observe_commit_without_revision() -> None:
    project = Project(
        project_id="p",
        project_root=Path("/tmp/book"),
        image_paths=[Path("/tmp/page.png")],
        total_pages=1,
        ground_truth_map={},
    )
    state = ProjectState()
    state.set_loaded_project(project)
    page = PageState(page_index=0)
    state.set_page_state(0, page)
    service = AutomationService(project_state=state, runner=JobRunner(JobEventBroker()))
    written = threading.Event()
    release = threading.Event()

    def mutate() -> None:
        with service.broker.transaction("page_changed", project_id="p", page_index=0):
            page.generation = 1
            written.set()
            assert release.wait(timeout=2)

    snapshot_entered = threading.Event()

    def run_snapshot():
        snapshot_entered.set()
        return service.snapshot()

    mutation = asyncio.create_task(asyncio.to_thread(mutate))
    assert await asyncio.to_thread(written.wait, 2)
    snapshot = asyncio.create_task(asyncio.to_thread(run_snapshot))
    assert await asyncio.to_thread(snapshot_entered.wait, 2)
    # Yield one event-loop turn; snapshot must remain blocked on the transaction lock.
    loop = asyncio.get_running_loop()
    turn: asyncio.Future[None] = loop.create_future()
    loop.call_soon(turn.set_result, None)
    await turn
    assert not snapshot.done()
    release.set()
    await mutation
    result = await snapshot
    assert result.revision == 1
    assert result.pages[0].generation == 1
    assert not result.pages[0].ready  # Snapshot never starts OCR.


async def test_snapshot_to_subscribe_change_is_replayed_and_connection_is_live() -> None:
    service = AutomationService(project_state=ProjectState(), runner=JobRunner(JobEventBroker()))
    viewer = service.viewers.register()
    snapshot = service.snapshot()
    _ = service.broker.publish("project_changed")
    sub = service.broker.subscribe(after=snapshot.revision, viewer_id=viewer.viewer_id)
    assert service.viewers.get(viewer.viewer_id).connected
    assert (await sub.receive()).revision == 1
    sub.close()
    assert not service.viewers.get(viewer.viewer_id).connected
