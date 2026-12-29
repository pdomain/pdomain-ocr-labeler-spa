"""Start snapshot and commit rules for OCR that replaces or fills a page.

OCR runs for seconds with no lock held. Whoever commits its result first
records what the page looked like (``snapshot_page``) and then commits only if
that still holds. Rotation also changes the image on disk, so
``rotate_and_commit`` keeps image, page and project index in step: all three
move, or the image is put back.
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from functools import partial
from typing import TYPE_CHECKING, Literal

from ...page_lineage import slot_page_id
from ...persistence.atomic import write_bytes_atomic

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path
    from uuid import UUID

    from pdomain_book_contracts.annotation import PageKind

    from ...models import Project
    from ...page_state import PageLoader
    from ...persistence.page_store import LabelerPageStore
    from ...project_state import PageState, ProjectState
    from ..runner import JobRunner

log = logging.getLogger(__name__)

RotationResult = Literal["committed", "edited", "project_changed"]


@dataclass(frozen=True)
class PageStart:
    """What one page looked like when an OCR of it started."""

    state: ProjectState
    project: Project
    page_index: int
    store: LabelerPageStore | None
    pstate: PageState | None
    revision: int
    edits: int
    head: _StoredHead | None

    def project_is_loaded(self) -> bool:
        return self.state.loaded_project is self.project

    def head_now(self) -> _StoredHead | None:
        """The stored page this slot names right now, if any."""
        if self.store is None:
            return None
        return _stored_head(self.store, self.project.project_id, self.page_index)

    def still_unfilled(self, pstate: PageState | None) -> bool:
        """Commit rule for OCR that only fills a page nobody has loaded."""
        return (
            self.project_is_loaded()
            and (pstate is None or pstate.page_record is None)
            and _page_id(self.head_now()) == _page_id(self.head)
        )

    def still_unedited(self, pstate: PageState | None) -> bool:
        """Commit rule for a re-OCR: never replace an edit made while it ran.

        A page in memory at the start must be the same ``PageState`` object,
        because a reload replaces it. ``revision`` only ever grows, so a
        restore that sets ``generation`` back cannot hide an edit. A page not
        in memory at the start is judged by its stored copy: it may have been
        opened, edited and reloaded since. Another OCR commit is not an edit.
        """
        if not self.project_is_loaded() or self.state.page_edit_count(self.page_index) != self.edits:
            return False
        untouched = pstate is None or pstate.revision in (0, pstate.ocr_revision)
        if self.pstate is None:
            head = self.head_now()
            return untouched and (head == self.head or (head is not None and head.from_ocr))
        return (
            pstate is not None
            and pstate is self.pstate
            and pstate.revision in (self.revision, pstate.ocr_revision)
        )


@dataclass(frozen=True)
class _StoredHead:
    page_id: UUID
    version: int
    from_ocr: bool


def _page_id(head: _StoredHead | None) -> UUID | None:
    return None if head is None else head.page_id


def _stored_head(store: LabelerPageStore, project_id: str, page_index: int) -> _StoredHead | None:
    from eventsourcing.application import AggregateNotFoundError

    page_id = slot_page_id(store, project_id=project_id, page_index=page_index)
    if page_id is None:
        return None
    try:
        aggregate = store.get_page(page_id)
    except AggregateNotFoundError:
        return None
    provenance = aggregate.record.provenance
    head_id = None if provenance is None else provenance.head_id
    from_ocr = head_id is not None and provenance is not None and provenance.nodes[head_id].source == "ocr"
    return _StoredHead(page_id, aggregate.version, from_ocr)


def snapshot_page(
    state: ProjectState, project: Project, page_index: int, store: LabelerPageStore | None
) -> PageStart:
    """Record the page as it is now.

    Takes only the project lock: pages are swapped and dropped under it.
    """
    with state.mutation_lock:
        pstate = state.get_page_state(page_index)
        head = None if store is None else _stored_head(store, project.project_id, page_index)
        return PageStart(
            state=state,
            project=project,
            page_index=page_index,
            store=store,
            pstate=pstate,
            revision=0 if pstate is None else pstate.revision,
            edits=state.page_edit_count(page_index),
            head=head,
        )


async def finish_in_thread[T](call: Callable[[], T]) -> T:
    """``asyncio.to_thread`` that never returns while the thread is still running.

    A cancel is re-raised only after ``call`` has finished, so the caller can
    safely undo what the thread was reading or writing.
    """
    task = asyncio.ensure_future(asyncio.to_thread(call))
    cancelled = False
    while not task.done():
        try:
            _ = await asyncio.wait({task})
        except asyncio.CancelledError:
            cancelled = True
    if cancelled:
        if task.exception() is not None:
            log.warning("cancelled work had also failed", exc_info=task.exception())
        raise asyncio.CancelledError
    return task.result()


@dataclass
class _RotatedImage:
    """One page image, rotated in place and able to be put back."""

    path: Path
    original: bytes
    rotated: bytes

    def is_current(self) -> bool:
        return self.path.read_bytes() == self.rotated

    def restore(self) -> None:
        """Put the original back, unless someone else has replaced the image."""
        if self.is_current():
            write_bytes_atomic(self.path, self.original)


def _write_rotated(start: PageStart, image: _RotatedImage) -> RotationResult | None:
    """Put the rotated image in place, or say why not."""
    with start.state.get_page_lock(start.page_index):
        if not start.project_is_loaded():
            return "project_changed"
        if image.path.read_bytes() != image.original:
            return "edited"
        write_bytes_atomic(image.path, image.rotated)
        return None


def _persist_rotation(start: PageStart, page_id: UUID | None, degrees: int, source: str) -> None:
    """Record the rotation on the aggregate just committed."""
    if start.store is None or page_id is None:
        return
    try:
        aggregate = start.store.get_page(page_id)
        aggregate.rotation_updated(degrees=degrees, source=source)
        start.store.save_page(aggregate)
    except Exception as exc:  # pragma: no cover - defensive
        log.warning("failed to persist rotation metadata page_id=%s: %s", page_id, exc)


async def rotate_and_commit(
    *,
    runner: JobRunner,
    start: PageStart,
    path: Path,
    degrees: int,
    source: str,
    encode: Callable[[bytes], bytes],
    loader: PageLoader,
    page_kind: Callable[[], PageKind | None],
) -> RotationResult:
    """Rotate the image, OCR it, and commit; otherwise restore the image.

    A finished OCR result is committed even after a cooperative cancel. Any
    failure, including task cancellation at shutdown, restores the image.
    ``degrees`` and ``source`` are recorded on a committed page.
    """
    from ..publication import job_change_broker
    from .reload_ocr import _finalize_reocr_outcome

    # Encoding writes nothing, so a cancel during it needs no restore.
    original = path.read_bytes()
    image = _RotatedImage(path, original, await finish_in_thread(partial(encode, original)))
    refused = _write_rotated(start, image)
    if refused is not None:
        return refused
    # No await between that write and the ``try`` that restores it.
    state = start.state
    outcome = None
    try:
        kind = page_kind()
        outcome = await finish_in_thread(partial(loader.run_ocr, start.page_index, page_kind=kind))

        def unchanged(pstate: PageState | None) -> bool:
            return start.still_unedited(pstate) and image.is_current()

        committed = _finalize_reocr_outcome(
            state,
            start.page_index,
            outcome,
            page_kind_sent=kind,
            page_store=start.store,
            expected_project_id=start.project.project_id,
            change_broker=job_change_broker(runner),
            commit_if=unchanged,
            boundary_op="rotate",
        )
    except BaseException:
        with state.get_page_lock(start.page_index):
            current = state.get_page_state(start.page_index)
            if outcome is None or current is None or current.page_record is not outcome:
                image.restore()
        raise
    if committed:
        page_id = getattr(outcome.payload, "_labeler_page_id", None)
        if page_id is None:
            current = state.get_page_state(start.page_index)
            page_id = None if current is None else current.page_id
        _persist_rotation(start, page_id, degrees, source)
        return "committed"
    with state.get_page_lock(start.page_index):
        image.restore()
    return "edited" if start.project_is_loaded() else "project_changed"
