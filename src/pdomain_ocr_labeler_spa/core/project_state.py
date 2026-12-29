"""``ProjectState`` — the per-project graph (M2 skeleton).

Spec authority:

- ``docs/architecture/00-overview.md`` lines 185-187 — "``ProjectState`` (per
  project) — knows the loaded ``Project``, the current page index, the
  per-page-index ``PageState`` map, the GT map."
- ``specs/16-milestones.md`` line 158 (M2 backend bullet 1) —
  ``core/project_state.py`` ships ``ProjectState`` minus per-page work.
- ``docs/architecture/01-data-models.md §1`` — ``Project`` model lives in
  ``core/models.py``.

What this iter-4 skeleton ships:

- ``PageState`` — *placeholder* dataclass with just ``page_index``.
  The rich version (``pdomain_book_tools.ocr.page.Page`` object, dirty
  flags, selection sets, per-line/per-word event hooks per
  ``docs/architecture/00-overview.md`` line 187-189) is M3 territory.
- ``ProjectState`` — mutable container holding the active
  ``Project | None``, a ``dict[int, PageState]`` map, a current-page
  cursor, and a monotonically-increasing generation counter for
  SSE / cache-invalidation. Same lock discipline as
  ``ActiveProjectCarrier`` — ``threading.Lock`` (not ``asyncio.Lock``)
  because route handlers may be either sync (threadpool worker) or
  async (event loop), and a thread-lock is safe to hold from both.

Relationship to ``ActiveProjectCarrier``:

- ``ActiveProjectCarrier`` (``core/active_project.py``) holds the
  *pointer*: which project root is currently open. It validates
  filesystem state (``is_dir`` + readable). M2 slice 4 wires
  ``POST /api/projects/load`` to mutate it.
- ``ProjectState`` (this module) holds the *graph*: the loaded
  ``Project`` model + per-page state. It does NOT validate the
  filesystem — by the time a ``Project`` is constructed, slice-5
  persistence has already verified the disk layout. ``ProjectState``
  is a pure in-memory carrier.

What this iter-4 skeleton deliberately does NOT do (deferred):

- **Construct ``Project`` from disk.** That's slice-5 persistence
  (``core/persistence/project_envelope.py`` per
  ``specs/16-milestones.md`` line 159). When it lands, the
  ``POST /api/projects/load`` route will: (a) call slice-5 to read
  ``pages.json`` / ``pages_manifest.json`` and build a ``Project``,
  (b) call ``state.set_loaded_project(project)`` here, (c) extend the
  response to spec-canonical ``LoadProjectResponse`` (replacing
  ``LoadProjectResponseStub``).
- **Per-page work** (line/word matches, OCR, selection state). M3.
- **GT lookup** (``find_ground_truth_text`` per spec §1 line 630).
  Spec calls this method on ``ProjectState`` but the actual GT is
  carried on ``Project.ground_truth_map``; the method itself lands
  with the slice-5 persistence layer that populates the map.
- **Multi-project map.** Spec ``§00`` line 193 says
  "``AppState`` with one ``ProjectState`` per project the user has
  opened in this server lifetime." This iter ships a *single*
  ``ProjectState`` carrier — multi-project bookkeeping is M2-proper
  when ``GET /api/projects/{id}`` lands and needs to look up by id.

Why ``ProjectState`` is iter-4 even though slice-5 persistence is
deferred: ships the contract surface so the route layer stops
returning the slim ``LoadProjectResponseStub`` once persistence lands —
no further route refactor needed, just an additive response-shape
change. (See ``api/projects.py`` ``LoadProjectResponseStub`` docstring
for the symmetric view from the route side.)
"""

from __future__ import annotations

import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, override
from uuid import UUID

from .models import Project, Selection
from .persistence.labeling_bundle import LoadedLabelingBundle

_REQUEST_LABELING_PAGE: ContextVar[tuple[int, LoadedLabelingBundle] | None] = ContextVar(
    "request_labeling_page",
    default=None,
)

if TYPE_CHECKING:
    from pdomain_book_tools.typography import LabelingBundle

    from .page_state import PageLoadOutcome
    from .persistence.book_labeling_session import BookLabelingSession
    from .source_alignment import SourceAlignmentResult


@dataclass
class PageState:
    """Placeholder per-page state — M3 will replace this with the rich shape.

    Spec ``§00-overview.md`` lines 187-189 names the M3-proper fields:
    the underlying ``pdomain_book_tools.ocr.page.Page`` object, dirty flags,
    line/word selection sets, the in-memory image, per-line/per-word
    event hooks. None of those are needed for the M2 contract; only
    the ``page_index`` (so the ``ProjectState.page_states`` map's keys
    can be cross-checked against the values) is load-bearing.

    Slice 8b adds the ``page_record`` field as the in-memory cache slot
    that ``core/page_state.ensure_page_model`` writes after a
    successful load. Typed as ``PageLoadOutcome | None`` via
    ``TYPE_CHECKING`` import to avoid a circular import between
    ``project_state`` and ``page_state`` at runtime.

    Not frozen: M3 will add mutable selection-set fields. The carrier
    above doesn't depend on frozenness — it depends on the ``page_index``
    cross-check, which ``__post_init__`` doesn't enforce on its own.

    ``generation`` / ``last_saved_generation`` (spec-23-B2 / spec §4 + §8):
    ``generation`` bumps on every mutation that "dirties" the in-memory
    page (OCR reload, future word/line/paragraph edits in spec-23-C/D/E).
    ``last_saved_generation`` is updated by ``persist_page_to_file``
    callers (``POST .../save`` and the ``save_project`` job) to mark
    the on-disk labeled envelope as current. ``generation >
    last_saved_generation`` is the dirty-page predicate the
    ``save_project`` job iterates over.
    """

    page_index: int
    page_record: PageLoadOutcome | None = field(default=None)
    generation: int = 0
    last_saved_generation: int = 0
    revision: int = 0
    """Grows on every assignment to ``generation``, even one that sets it back."""
    ocr_revision: int = 0
    """``revision`` as the last committed OCR left it; a later value means edited."""
    page_id: UUID | None = field(default=None)
    """page_id of PageAggregate in LabelerPageStore. Set after OCR/load."""
    logical_page_id: UUID | None = field(default=None)
    source_alignment: SourceAlignmentResult | None = field(default=None)
    """Stable page identity that does not change when OCR replaces the aggregate."""
    # Per-page UI selection (spec-23-E §10). Mutated by
    # ``POST /api/projects/{id}/pages/{idx}/selection`` via
    # ``core.selection.apply_selection``. Default is empty — both
    # ``GET /pages/{idx}`` and the spec-23-A ``_page_payload`` helper
    # read ``pstate.selection`` and echo it onto ``PagePayload``.
    selection: Selection = field(default_factory=Selection)
    # Per-character bbox sidecar — keyed by ``"{line_index}_{word_index}"``.
    # Written by ``POST .../words/{li}/{wi}/char-bboxes`` and surfaced
    # onto ``WordMatch.char_bboxes`` in ``_page_payload``.
    # Durable under content-blob ``labeler_sidecars.char_bboxes_map`` (Wave 0.1).
    char_bboxes_map: dict[str, object] = field(default_factory=dict)
    # Per-word glyph-annotation sidecar — keyed by ``"{line_index}_{word_index}"``.
    # Written by ``POST .../words/{li}/{wi}/glyph-annotations`` and by
    # ``POST .../pages/{idx}/glyph-bulk-mark``.  Surfaced onto
    # ``WordMatch.glyph_annotations`` in ``_page_payload`` via
    # ``page_to_line_matches``.  Stored as GlyphAnnotationsModel-compatible
    # dicts (includes ``source`` field not present on pdomain_book_tools type).
    glyph_annotations_map: dict[str, object] = field(default_factory=dict)
    # Per-word glyph-predictions sidecar — keyed by ``"{line_index}_{word_index}"``.
    # Written by the ``IGlyphPredictor`` adapter when predictions are available.
    # Predictions are NOT persisted; this sidecar is rebuilt on each page load.
    glyph_predictions_map: dict[str, object] = field(default_factory=dict)
    # Content-addressed blob hash of the post-erase edited page image (Lane A /
    # Task A4). Written by ``POST .../words/{li}/{wi}/erase-pixels`` after a
    # pixel edit; read by the ``reload_ocr`` handler when the request carries
    # ``use_edited_image=True`` so OCR re-runs against the erased image instead
    # of the pristine on-disk source file. ``None`` until the first erase.
    edited_image_blob: str | None = field(default=None)
    # Cheap image-drift baseline (issue 2026-07-21-image-drift-banner-hard-off).
    # ``api.pages._image_drift_for_page`` records the source image's
    # ``st_size`` / ``st_mtime_ns`` here the first time it checks a page
    # against a given OCR-time digest (``image_drift_head_digest``), then
    # compares against these cached values on every later fetch so it only
    # re-hashes the file when the cheap stat check actually moved. Reset (by
    # head-digest mismatch, not by clearing these fields) whenever the page
    # is re-OCR'd, since a new digest invalidates the old baseline.
    # Best-effort, in-process cache only — like ``edited_image_blob``, not
    # part of the durable record; a lost update under concurrent requests
    # only costs one extra hash, never a wrong drift verdict.
    #
    # ``image_drift_head_digest`` is the current head's recorded image
    # digest (``ProvenanceNode.blob_refs[1]``) this baseline was computed
    # for — used only to detect that the page was re-OCR'd (a new head)
    # and the baseline needs recomputing.
    #
    # ``image_drift_digest`` is the ground-truth digest the on-disk file is
    # actually compared against. It equals ``image_drift_head_digest`` for
    # an ordinary OCR generation. The two diverge for a page whose OCR ran
    # against the post-erase edited image ("Reload OCR (Edited)") rather
    # than the pristine source: the recorded head digest is the edited
    # bytes' hash, which the untouched on-disk file can never match, so
    # ``_image_drift_for_page`` re-anchors ``image_drift_digest`` to the
    # on-disk file's own digest at the moment that generation is first
    # seen, instead of comparing against a digest the disk file was never
    # going to match. That generation is identified from the durable
    # ``ProvenanceNode.extra["image_is_edited"]`` marker
    # ``_ingest_ocr_result`` stamps (not from ``edited_image_blob`` above,
    # which is in-memory only and does not survive a restart).
    image_drift_head_digest: str | None = field(default=None)
    image_drift_digest: str | None = field(default=None)
    image_drift_size: int | None = field(default=None)
    image_drift_mtime_ns: int | None = field(default=None)

    @override
    def __setattr__(self, name: str, value: object) -> None:
        super().__setattr__(name, value)
        if name == "generation":
            super().__setattr__("revision", self.__dict__.get("revision", 0) + 1)

    def bump_generation_nothing_to_lose(self) -> None:
        """Bump ``generation`` for a change a re-OCR would not discard.

        Selection is per-session UI state, and a confirmed page kind is copied
        onto the fresh page.
        """
        self.__dict__["generation"] = self.generation + 1


class ProjectState:
    """Per-project graph: loaded ``Project`` + per-page state map.

    One instance lives on ``app.state.project_state`` (when wired —
    iter-5+ will add the bootstrap step). Mutated under a
    ``threading.RLock`` so concurrent route handlers (sync via
    threadpool, async via event loop) can safely call ``set_*``
    methods without lost updates on the ``generation`` counter, and so
    a caller already holding it (``claim_load_page_job``) can call back
    into another locking method without deadlocking itself.

    Generation contract (mirrors ``ActiveProjectCarrier``):
    every successful mutation bumps ``generation`` by exactly one.
    ``generation == 0`` means "fresh, never touched"; consumers can
    diff against a remembered value to detect "the project state
    changed under me" without diffing the whole graph.
    """

    def __init__(self) -> None:
        # RLock, not Lock: ``claim_load_page_job`` holds ``self._lock`` while
        # its caller-supplied ``submit`` callable runs, and that callable may
        # itself call ``open_labeling_page`` (also ``self._lock``) to resolve
        # a book-labeling lease for the job — a plain ``Lock`` would
        # deadlock the same thread on that nested acquisition. Every other
        # user of ``self._lock`` (here and in ``core/page_state.py`` /
        # ``core/jobs/handlers/*.py``) takes it exactly once per call, so
        # reentrancy adds no new behavior for them — same reasoning
        # ``core/persistence/book_labeling_session.py`` already used for its
        # own lock.
        # Lock order, for every thread: automation ``broker.lock``, then this
        # project lock, then one page lock. Never take the project lock (or
        # call anything that does, such as ``open_labeling_page``) while holding
        # a page lock that was not taken under it. A block that needs both
        # takes ``mutation_lock`` first. ``get_page_lock`` is safe anywhere.
        # OCR runs with no page lock.
        self._lock = threading.RLock()
        self._page_edits: dict[int, int] = {}
        # Guards only the page-lock table. Nothing else is taken while it is
        # held, so ``get_page_lock`` is safe under a page lock.
        self._page_locks_guard = threading.Lock()
        self._loaded_project: Project | None = None
        self._loaded_labeling_bundle: LoadedLabelingBundle | None = None
        self._book_labeling_session: BookLabelingSession | None = None
        self._page_states: dict[int, PageState] = {}
        self._current_page_index: int = 0
        self._generation: int = 0
        # Per-page locks for serializing concurrent mutations on the same
        # page (spec 23 §13). Lazily created on first access via
        # ``get_page_lock``; the dict itself is guarded by ``self._lock``.
        # threading.Lock (not asyncio.Lock): route handlers are sync
        # (threadpool workers), and threading.Lock is safe to take from
        # both sync and async contexts via FastAPI's threadpool dispatch.
        self._page_locks: dict[int, threading.RLock] = {}
        # In-flight ``load_page`` job id per page index, for the currently
        # loaded project only — docs/issues/2026-08-08-page-load-progress-
        # unbuilt.md follow-up (duplicate jobs on concurrent cold fetches).
        # Guarded by ``self._lock`` via ``claim_load_page_job`` so two
        # concurrent ``GET`` fetches of the same cold page cannot both
        # decide "no job yet" and both submit one, which used to run OCR
        # twice with no ordering on which result got written — the
        # regression ``ensure_page_model``'s own docstring warns about
        # (holding the project lock across OCR is what used to prevent
        # this; OCR now runs inside the job, off that lock). Reset
        # alongside ``_page_states``/``_page_locks`` on every project swap
        # so a stale job id from a previous project is never read back as
        # "pending" for the newly loaded one.
        self._pending_load_jobs: dict[int, str] = {}

    # ── read-only views ──────────────────────────────────────────────────

    @property
    def loaded_project(self) -> Project | None:
        """The currently loaded ``Project``, or ``None`` if nothing's loaded.

        Returns the same instance that was passed to
        ``set_loaded_project`` — ``Project`` is a Pydantic model, not a
        frozen dataclass, but mutation-through-reference would only
        affect the local copy; the carrier doesn't *re-read* this
        field, it always treats whatever's stored as the source of
        truth at the moment a caller asks.
        """
        return self._loaded_project

    @property
    def labeling_bundle(self) -> LabelingBundle | None:
        """The immutable portable review input for the active project, if any."""
        request_page = _REQUEST_LABELING_PAGE.get()
        loaded = request_page[1] if request_page is not None else self._loaded_labeling_bundle
        return None if loaded is None else loaded.bundle

    @property
    def labeling_bundle_root(self) -> Path | None:
        """External materialized bundle directory retained without copying it."""
        request_page = _REQUEST_LABELING_PAGE.get()
        loaded = request_page[1] if request_page is not None else self._loaded_labeling_bundle
        return None if loaded is None else loaded.root

    @property
    def loaded_labeling_bundle(self) -> LoadedLabelingBundle | None:
        """Validated bundle, resolved paths, and verified source bytes."""
        request_page = _REQUEST_LABELING_PAGE.get()
        return request_page[1] if request_page is not None else self._loaded_labeling_bundle

    @property
    def book_page_cache_size(self) -> int:
        """Return the bounded number of retained lazy-book page descriptors."""
        session = self._book_labeling_session
        return 0 if session is None else session.retained_page_count

    @property
    def has_book_labeling_session(self) -> bool:
        """Whether the active project is backed by a lazy immutable book source."""
        return self._book_labeling_session is not None

    def has_bound_labeling_page(self, page_index: int) -> bool:
        """Return whether this context owns the requested lazy-book page lease."""
        bound = _REQUEST_LABELING_PAGE.get()
        return bound is not None and bound[0] == page_index

    @property
    def page_states(self) -> dict[int, PageState]:
        """The per-page-state map.

        Returns the *internal* dict so consumers can ``len()`` /
        ``in`` / iterate cheaply. Mutation through this reference
        would bypass the lock and the generation counter — callers
        that need to mutate must go through ``set_page_state`` /
        ``clear``. Tests assert by-equality against ``{}`` rather
        than asserting identity, so future hardening (``MappingProxyType``
        wrapper) won't break the test contract.
        """
        return self._page_states

    @property
    def current_page_index(self) -> int:
        """0-based current-page cursor.

        Initialized to 0 on a fresh carrier; ``set_loaded_project``
        seeds it from ``Project.current_page_index``;
        ``set_current_page_index`` is the explicit setter.
        """
        return self._current_page_index

    @property
    def mutation_lock(self) -> threading.RLock:
        """Serialize project identity checks and mutations with project swaps."""
        return self._lock

    @property
    def generation(self) -> int:
        """Monotonically-increasing mutation counter.

        Bumped on every successful: ``set_loaded_project``, ``clear``,
        ``set_page_state``, ``set_current_page_index``. Read-only by
        design; written only inside the lock.
        """
        return self._generation

    # ── mutations ────────────────────────────────────────────────────────

    def set_loaded_project(
        self,
        project: Project,
        *,
        labeling_bundle: LoadedLabelingBundle | None = None,
        book_labeling_session: BookLabelingSession | None = None,
    ) -> None:
        """Swap to a newly-loaded ``Project``; reset per-page state.

        Per-page state ``PageState`` instances are scoped to a single
        ``Project`` (page indices index into that project's
        ``image_paths``), so loading a different project must clear
        the map — leaving stale entries would silently mis-attribute
        them to the new project.

        Seeds ``current_page_index`` from
        ``Project.current_page_index`` so resume-from-disk behavior
        matches the legacy labeler (which persists the cursor in
        ``project.json``).

        Bumps ``generation`` by 1 (this whole swap is one observable
        state change, not multiple).
        """
        if book_labeling_session is not None and labeling_bundle is not None:
            raise ValueError("a book labeling session retains no mutable active page lease")
        with self._lock:
            self._close_labeling_resources_locked()
            self._loaded_project = project
            self._loaded_labeling_bundle = labeling_bundle
            self._book_labeling_session = book_labeling_session
            self._page_states = {}
            with self._page_locks_guard:
                self._page_locks = {}
            self._pending_load_jobs = {}
            self._current_page_index = project.current_page_index
            self._generation += 1

    def clear(self) -> None:
        """Reset to empty: no project loaded, no page states.

        Mirrors ``ActiveProjectCarrier.clear`` — every state change
        is observable, so ``generation`` bumps even when "clearing
        an already-empty carrier" wouldn't logically need to. This
        keeps the contract simple ("every mutation method bumps
        generation, full stop").
        """
        with self._lock:
            self._close_labeling_resources_locked()
            self._loaded_project = None
            self._page_states = {}
            with self._page_locks_guard:
                self._page_locks = {}
            self._pending_load_jobs = {}
            self._current_page_index = 0
            self._generation += 1

    def claim_load_page_job(
        self,
        page_index: int,
        *,
        is_pending: Callable[[str], bool],
        submit: Callable[[], str],
    ) -> tuple[str, bool]:
        """Return the in-flight ``load_page`` job for *page_index*, or submit one.

        The whole "check, then maybe submit" decision runs under ``self._lock``
        so two concurrent ``GET`` fetches of the same cold page cannot both
        observe "nothing pending" and each submit their own job — the
        regression this method fixes: OCR would then run twice for the same
        page with no ordering on which result got written, exactly the
        double-OCR-under-contention race ``ensure_page_model``'s own
        docstring says holding the project lock across OCR used to prevent
        (OCR now runs inside the job, off that lock).

        ``is_pending`` lets the caller ask the job runner whether a
        previously recorded job id is still queued or running, without this
        module importing ``core.jobs.runner`` — ``core/jobs`` already
        imports ``core/project_state``, so the reverse import would cycle.
        A recorded job id that is no longer pending (it completed, errored,
        or was cancelled) is treated the same as no job at all: ``submit``
        runs and replaces the stale entry, so a failed or cancelled load
        never permanently blocks a later attempt at the same page.

        ``submit`` is called at most once, still under the lock, only when
        needed — its result is recorded before the lock releases, so no
        other caller can race it. Any exception ``submit`` raises (e.g. an
        invalid book-labeling lease) propagates to the caller with nothing
        recorded.

        Returns ``(job_id, created)`` — ``created`` is ``True`` only when
        ``submit`` actually ran this time.
        """
        with self._lock:
            existing = self._pending_load_jobs.get(page_index)
            if existing is not None and is_pending(existing):
                return existing, False
            job_id = submit()
            self._pending_load_jobs[page_index] = job_id
            return job_id, True

    def open_labeling_page(self, page_index: int) -> LoadedLabelingBundle | None:
        """Open a caller-owned verified page lease without mutating global state."""
        with self._lock:
            session = self._book_labeling_session
            if session is None:
                loaded = self._loaded_labeling_bundle
                return None if loaded is None else loaded.duplicate()
            if self._loaded_project is None:
                raise ValueError("book labeling session has no loaded project")
            try:
                return session.open_page(page_index)
            except (IndexError, OSError, ValueError) as exc:
                raise ValueError(f"unable to resolve verified book page {page_index}") from exc

    @contextmanager
    def bind_labeling_page(
        self,
        page_index: int,
        lease: LoadedLabelingBundle | None,
    ) -> Iterator[None]:
        """Bind one caller-owned lease to helpers in the current request context."""
        if lease is None:
            yield
            return
        token = _REQUEST_LABELING_PAGE.set((page_index, lease))
        try:
            yield
        finally:
            _REQUEST_LABELING_PAGE.reset(token)

    def labeling_image_path(self, page_index: int) -> Path:
        """Return the request-bound sealed image path for a book page.

        Ordinary projects retain their disk-backed image paths.  Book callers
        must bind a lease before consuming image bytes, preventing stale
        descriptors from escaping into concurrent requests or background work.
        """
        project = self._loaded_project
        if project is None:
            raise ValueError("no project is loaded")
        if self._book_labeling_session is None:
            return project.image_paths[page_index]
        bound = _REQUEST_LABELING_PAGE.get()
        if bound is None or bound[0] != page_index:
            raise ValueError(f"book page {page_index} has no bound caller lease")
        return Path(f"/proc/self/fd/{bound[1].image_descriptor}")

    def _close_labeling_resources_locked(self) -> None:
        """Close the active lease before its optional session cache under ``_lock``."""
        lease = self._loaded_labeling_bundle
        session = self._book_labeling_session
        self._loaded_labeling_bundle = None
        self._book_labeling_session = None
        if lease is not None:
            lease.close()
        if session is not None:
            session.close()

    def note_page_edit(self, page_index: int) -> None:
        """Count a review written beside the page, so a re-OCR keeps the page.

        Typography reviews live in their own log and leave ``PageState`` alone.
        Call with the page lock held.
        """
        self._page_edits[page_index] = self.page_edit_count(page_index) + 1

    def page_edit_count(self, page_index: int) -> int:
        return self._page_edits.get(page_index, 0)

    def get_page_lock(self, page_index: int) -> threading.RLock:
        """Return (creating if needed) the per-page mutation lock.

        Spec 23 §13 calls for per-page locking so concurrent mutations
        from the same SPA client (e.g. React 19 transitions) serialize
        on a single page without blocking edits on other pages.

        The spec text says ``asyncio.Lock``, but the route handlers in
        this codebase are sync (threadpool workers via FastAPI), so we
        use a ``threading`` lock for symmetry with the rest of the project
        carrier locking discipline.

        **Re-entrant, and it has to be.** Since 2026-09-18 the payload
        builder ``api/pages.py::_page_payload`` takes this same lock, because
        reading ``Page.items`` sorts the page's shared list and two concurrent
        readers can stomp it empty. Several mutation routes refresh their
        payload while still holding the lock, so a plain ``Lock`` deadlocks
        the handler against itself on the same thread. ``RLock`` keeps the
        cross-thread exclusion the read fix needs and allows the nesting the
        write paths already do.

        Lazy: the lock is created on first access, not at
        ``set_loaded_project`` time. Bounded by ``total_pages`` over the
        project lifetime; cleared together with ``_page_states`` on
        ``set_loaded_project`` / ``clear`` (a new project must not share
        locks with the previous one — different page indices, different
        consumers).
        """
        with self._page_locks_guard:
            lock = self._page_locks.get(page_index)
            if lock is None:
                lock = threading.RLock()
                self._page_locks[page_index] = lock
            return lock

    def get_page_state(self, page_index: int) -> PageState | None:
        """Return the ``PageState`` for ``page_index`` or ``None``.

        Returns ``None`` (not raises ``KeyError``) for missing
        indices — the common caller pattern is "do I have state for
        this page yet?", which a None-check expresses cleanly.
        """
        return self._page_states.get(page_index)

    def set_page_state(self, page_index: int, state: PageState) -> None:
        """Store ``state`` under ``page_index``.

        Validation:

        - ``page_index >= 0`` (per ``docs/architecture/00-overview.md`` "0-based
          ``idx0``" — see the URL-shape rule the spec enforces against
          public route paths).
        - ``state.page_index == page_index`` — the dict key and the
          stored value must agree; otherwise downstream code that
          pulls a ``PageState`` from the map and trusts its
          ``page_index`` field would silently misbehave.

        Bumps ``generation`` by 1 on success.
        """
        if page_index < 0:
            raise ValueError(f"page_index must be non-negative, got {page_index}")
        if state.page_index != page_index:
            raise ValueError(
                f"page_index mismatch: dict key {page_index} != state.page_index {state.page_index}"
            )
        if state.logical_page_id is None and self._loaded_project is not None:
            from .typography_review import stable_page_id

            state.logical_page_id = UUID(
                stable_page_id(
                    project_id=self._loaded_project.project_id,
                    page_index=page_index,
                )
            )
        with self._lock:
            self._page_states[page_index] = state
            self._generation += 1

    def set_current_page_index(self, page_index: int) -> None:
        """Update the current-page cursor.

        Validation:

        - ``page_index >= 0``.
        - If a ``Project`` is loaded, ``page_index < total_pages``.
          Without a loaded project we can't validate the upper bound,
          so the only cheap check is the non-negative one (which also
          fires when no project is loaded).

        Bumps ``generation`` by 1 on success.
        """
        if page_index < 0:
            raise ValueError(f"current_page_index must be non-negative, got {page_index}")
        # Snapshot the loaded project under the lock so we don't race a
        # concurrent set_loaded_project / clear and validate against a
        # stale total_pages.
        with self._lock:
            project = self._loaded_project
            if project is not None and page_index >= project.total_pages:
                raise ValueError(
                    f"current_page_index {page_index} out of range for project with "
                    f"total_pages={project.total_pages}"
                )
            self._current_page_index = page_index
            self._generation += 1


__all__ = ["PageState", "ProjectState"]
