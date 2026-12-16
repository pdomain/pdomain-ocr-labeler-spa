"""``/api/projects`` router — list + load.

Spec authority:

- ``docs/architecture/02-backend.md §5.2`` lines 208-217 — endpoint contracts.
- ``docs/architecture/01-data-models.md §2`` lines 205-230 — wire shapes
  (``ListProjectsResponse``, ``ProjectKey``, ``LoadProjectRequest``,
  ``LoadProjectResponse``).
- ``docs/architecture/02-backend.md §13`` — the carrier semantics that
  ``POST /api/projects/load`` mutates.
- ``docs/architecture/02-backend.md §8`` — uniform error envelope (``ApiError``,
  ``{error: <tag>, message: <str>, details: <any>}``); flat shape, not
  nested under ``error.code``.

What this slice (M2 slice 5) ships ON TOP OF slice 4:

1. ``GET /api/projects`` (unchanged from slice 4) — composes the pure
   ``enumerate_projects`` scanner with the request-time ``Settings``
   and the ``ActiveProjectCarrier``.

2. ``POST /api/projects/load`` (UPGRADED): now reads ``pages.json`` /
   ``pages_manifest.json``, scans the project dir for image files, and
   reads optional ``project.json`` to construct a full ``Project``
   model. The model is then stashed on ``ProjectState`` so subsequent
   read endpoints (M2-proper's ``GET /api/projects/{id}``, M3+ page
   routes) can return real data. The slice-4 ``LoadProjectResponseStub``
   is replaced by ``LoadProjectResponse{project, current_page_index}``.

What this iter (M2-proper tail) ships ON TOP OF slice 5:

3. ``GET /api/projects/{project_id}`` — read-only handler that returns
   the ``Project`` currently held by ``ProjectState``. No on-demand
   load: if no project is open or the requested id doesn't match the
   loaded one, ``404 project_not_found``.

What this layer deliberately does NOT do (deferred):

- ``POST /api/projects/discover`` and ``POST /api/projects/source-root``
  — both depend on YAML config plumbing (M2-proper config milestone).
- The full spec-canonical ``LoadProjectResponse`` shape with
  ``current_page: PagePayload`` per spec §1 lines 221-223. ``PagePayload``
  bundles ``PageRecord`` + ``EncodedDims`` + ``LineMatch[]`` + image
  URLs which require the M3 OCR/page-cache plumbing
  (``ensure_page_model``, image cache, encode dims). Slice 5 ships
  ``current_page_index: int`` instead — the same URL stays stable;
  M3 will additively expand the response field name + type when the
  ``PagePayload`` model exists. The interim ``int`` is enough for the
  SPA to URL-redirect to ``/page/{idx0+1}`` per spec §URL.
- Writing ``session_state.json`` on successful load — also tied to
  the page-payload step (M3) since the writer needs the resolved
  page index.
- ``config_source`` provenance: slice 4 emits ``"default"``
  unconditionally; YAML/CLI source tracking lands with
  ``POST /api/projects/source-root`` in M2-proper.
"""

from __future__ import annotations

import logging
import shutil
from pathlib import Path
from typing import Literal

from fastapi import APIRouter, Depends, Request, Response
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from ..core.active_project import ActiveProjectCarrier, InvalidProjectDirError
from ..core.exceptions import UnsupportedRuntimeError
from ..core.jobs import JobRunner
from ..core.models import Project
from ..core.ocr_models import AutoRotateAllRequest
from ..core.persistence.book_labeling_manifest import load_book_labeling_manifest_directory
from ..core.persistence.book_labeling_session import BookLabelingSession
from ..core.persistence.config_yaml import AppConfig, save_config
from ..core.persistence.ground_truth import load_ground_truth_from_directory
from ..core.persistence.labeling_bundle import (
    LoadedLabelingBundle,
    build_project_from_labeling_bundle,
    load_labeling_bundle_directory,
)
from ..core.persistence.paths import labeled_projects_root
from ..core.persistence.project_envelope import build_project_from_directory
from ..core.persistence.session_state import (
    SESSION_STATE_SCHEMA_VERSION,
    SessionState,
    load_session_state,
    save_session_state,
)
from ..core.project_enumeration import ProjectProgress as CoreProjectProgress
from ..core.project_enumeration import enumerate_projects
from ..core.project_state import ProjectState
from ..core.source_root_state import SourceRootCarrier
from ..settings import Settings
from .dependencies import (
    get_active_project_carrier,
    get_job_runner,
    get_project_state,
    get_settings,
    get_source_root_carrier,
)
from .middleware.error_handler import ApiError
from .pages import SaveProjectResponse

log = logging.getLogger(__name__)

router = APIRouter(prefix="/api/projects", tags=["projects"])


# ──────────────────────────────────────────────────────────────────────
# Wire shapes
# ──────────────────────────────────────────────────────────────────────


class ProjectProgress(BaseModel):
    """Wire mirror of ``core.project_enumeration.ProjectProgress`` — see
    there for what each field means and exactly which cases make a
    project's ``ProjectKey.progress`` ``None`` instead of one of these.
    """

    validated_words: int
    total_words: int
    pages_counted: int
    pages_not_counted: int
    is_lower_bound: bool
    complete: bool


def _project_progress_to_wire(progress: CoreProjectProgress | None) -> ProjectProgress | None:
    """Map the core dataclass to its wire mirror, preserving ``None``."""
    if progress is None:
        return None
    return ProjectProgress(
        validated_words=progress.validated_words,
        total_words=progress.total_words,
        pages_counted=progress.pages_counted,
        pages_not_counted=progress.pages_not_counted,
        is_lower_bound=progress.is_lower_bound,
        complete=progress.complete,
    )


class ProjectKey(BaseModel):
    """One discoverable project. Spec §2 lines 212-216.

    Mirrors ``core.project_enumeration.EnumeratedProject`` but with
    ``Path`` rendered as a string in JSON (FastAPI's default).

    ``page_count`` is the image-file count under ``project_root``, or
    ``None`` when unknown (unreadable directory). Cheap — a single
    directory scan, same cost class as project enumeration itself; see
    ``core.project_enumeration.EnumeratedProject.page_count`` and
    ``docs/context/decisions.md`` (P2-ROOT) for the measured cost.

    ``progress`` is per-project word-validation progress, read from
    ``core.review_counts.WordReviewCountsJournal`` — one small per-project
    file read, cheap in the same way ``page_count`` is. ``None`` whenever
    there is no honest number to report (unsupported project shape,
    unknown ``page_count``, unreadable journal, or a journal with no rows
    yet); see ``core.project_enumeration.ProjectProgress`` for the full
    list, and ``docs/context/decisions.md`` (progress-P2-ROOT-followup)
    for the measured cost of reading it at list scale.
    """

    project_id: str
    project_root: Path
    label: str
    page_count: int | None = None
    progress: ProjectProgress | None = None


class ListProjectsResponse(BaseModel):
    """Spec §2 lines 206-210.

    - ``projects``: stable, sorted, deduped list per slice-4-starter.
    - ``selected``: ``project_id`` of the active project IF it lives
      under ``projects_root``; else ``None`` (the dropdown can only
      mark entries it actually shows).
    - ``projects_root``: the resolved root, or a sentinel empty path
      when ``Settings.source_projects_root is None``. The SPA's
      project-load controls render the un-configured case as "no
      source folder set" — sentinel ``Path("")`` keeps the response
      schema-compatible with the spec without an Optional field.
    - ``config_source``: provenance label. Slice 4 always emits
      ``"default"``; M2-proper's ``POST /api/projects/source-root``
      will flip it to ``"yaml"`` / ``"cli"``.
    """

    projects: list[ProjectKey]
    selected: str | None
    projects_root: Path
    config_source: Literal["yaml", "cli", "default"]


class LoadProjectRequest(BaseModel):
    """Spec §2 lines 217-219.

    ``initial_page_index`` defaults to 0; M2-proper's expanded handler
    will use it to seed the first page. Slice 4 accepts the field so
    the wire schema stays stable, but ignores it (no page graph yet).
    """

    project_root: Path
    initial_page_index: int = 0


class SetSourceProjectsRootRequest(BaseModel):
    """Body for ``POST /api/projects/source-root`` — spec §2 line 230."""

    path: Path


class SetSourceProjectsRootResponse(BaseModel):
    """Response for ``POST /api/projects/source-root`` — spec §2 lines 232-234."""

    projects_root: Path
    projects: list[ProjectKey]


class CurrentPageIndexResponse(BaseModel):
    """Response for ``POST /api/projects/{id}/current-page-index`` — F1 fix."""

    project_id: str
    page_index: int


class AutoRotateAllResponse(BaseModel):
    """Response for ``POST /api/projects/{id}/auto-rotate-all`` → 202 — spec §M9.2."""

    job_id: str


class ProposePageKindsResponse(BaseModel):
    """Response for ``POST /api/projects/{id}/propose-page-kinds`` → 202."""

    job_id: str


class OcrAllRequest(BaseModel):
    """Body for ``POST /api/projects/{id}/ocr-all`` — REQ-3 book-wide OCR job."""

    force: bool = False
    page_indices: list[int] | None = None
    engine: Literal["local_doctr", "tesseract"] | None = None


class OcrAllResponse(BaseModel):
    """Response for ``POST /api/projects/{id}/ocr-all`` → 202."""

    job_id: str


class LoadProjectResponse(BaseModel):
    """M2 slice-5 response — interim shape on the path to spec-canonical.

    Spec-canonical (``§01-data-models.md`` lines 221-223) is::

        class LoadProjectResponse(BaseModel):
            project: Project
            current_page: PagePayload

    ``PagePayload`` (``§01-data-models.md`` lines 236-244) bundles
    ``PageRecord`` + ``EncodedDims`` + ``LineMatch[]`` + image-cache
    URLs — none of which exist yet (those models land in M3 with the
    OCR / page-cache / encode-dims plumbing).

    Slice 5 ships ``current_page_index: int`` in place of
    ``current_page: PagePayload``. Why this is acceptable scope:

    - The route name + URL stay spec-canonical (purely additive
      expansion in M3).
    - The carrier swap, project-state mutation, and ``Project``
      construction are all real — no stub data.
    - The SPA only needs the index right now to redirect to
      ``/page/{idx0+1}``; the rich ``PagePayload`` is a follow-up
      fetch via ``GET /api/projects/{id}/pages/{idx}`` in M3.

    M3 will rename ``current_page_index`` → ``current_page`` and
    swap ``int`` → ``PagePayload`` simultaneously when the page-payload
    plumbing is in place. The TS generator pins on field name + type,
    so a renamed field IS a breaking client change — the SPA will be
    updated in the same M3 milestone.

    ``generation`` mirrors slice 4's stub semantics: the
    ``ProjectState.generation`` counter AFTER the swap, so the SPA can
    distinguish "I just loaded X" from "someone else loaded X 2
    generations ago" once SSE lands.

    Fields:

    - ``project``: the loaded ``Project`` model — full image_paths +
      ground_truth_map + persisted-metadata.
    - ``current_page_index``: the 0-based cursor (clamped + seeded
      from ``project.json`` if previously saved).
    - ``generation``: the ``ProjectState.generation`` counter AFTER
      this load. Increments by ≥1 on every successful load.
    """

    project: Project
    current_page_index: int
    generation: int


# ──────────────────────────────────────────────────────────────────────
# Helpers — the pure logic kept out of route bodies for testability
# ──────────────────────────────────────────────────────────────────────


def _api_error(status_code: int, error: str, message: str, details: object = None) -> JSONResponse:
    """Emit the spec §8 envelope from a route handler.

    Routes can't raise ``HTTPException`` for these because the
    framework's ``StarletteHTTPException`` handler turns the error tag
    into ``http_<status>`` — losing the spec-mandated tags
    (``project_not_found``, ``invalid_project_dir`` etc.) that the SPA
    toast layer keys on. So we build the envelope ourselves.
    """
    return JSONResponse(
        status_code=status_code,
        content=ApiError(error=error, message=message, details=details).model_dump(),
    )


def _is_under_root(candidate: Path, root: Path) -> bool:
    """True iff ``candidate`` resolves to a path under ``root``.

    Both are ``Path.resolve()``-d before comparison so ``..`` segments
    and symlink chains are normalized — a request body of
    ``/projects/alpha/../../etc`` is rejected here, not silently
    accepted as an "alpha" sibling.

    Returns False when ``candidate == root`` — the root itself is not
    a project, and the legacy labeler never loaded the root as a
    project either.
    """
    try:
        candidate_resolved = candidate.resolve()
        root_resolved = root.resolve()
    except (OSError, RuntimeError):
        return False
    if candidate_resolved == root_resolved:
        return False
    return root_resolved in candidate_resolved.parents


# ──────────────────────────────────────────────────────────────────────
# Private helpers
# ──────────────────────────────────────────────────────────────────────


def _build_list_response(
    effective_root: Path | None,
    carrier: ActiveProjectCarrier,
    config_source: str = "default",
) -> ListProjectsResponse:
    """Shared scan-and-build helper for GET /api/projects + POST /discover.

    Separated so both routes and ``POST /source-root`` can return a
    consistent ``ListProjectsResponse`` without duplicating the
    enumeration + selection logic.
    """
    enumerated = enumerate_projects(effective_root)
    projects = [
        ProjectKey(
            project_id=p.project_id,
            project_root=p.project_root,
            label=p.label,
            page_count=p.page_count,
            progress=_project_progress_to_wire(p.progress),
        )
        for p in enumerated
    ]

    selected: str | None = None
    snap = carrier.snapshot()
    if snap is not None and effective_root is not None and _is_under_root(snap.path, effective_root):
        snap_resolved = snap.path.resolve()
        for p in enumerated:
            if p.project_root == snap_resolved:
                selected = p.project_id
                break

    projects_root = effective_root.resolve() if effective_root is not None else Path("")

    return ListProjectsResponse(
        projects=projects,
        selected=selected,
        projects_root=projects_root,
        config_source=config_source,  # type: ignore[arg-type]  # pyright: ignore[reportArgumentType]
    )


def _build_project_from_book_labeling_manifest(
    session: BookLabelingSession,
) -> Project:
    """Project the manifest metadata onto the ordinary project carrier lazily."""
    loaded_manifest = session.loaded_manifest
    manifest = loaded_manifest.manifest
    page_id_parts = manifest.book_id.split(":")
    project_id = page_id_parts[-1] if page_id_parts[-1] else loaded_manifest.root.name
    image_paths = [
        loaded_manifest.root / Path(page.materialization_relative_path) / "image.png"
        for page in manifest.pages
    ]
    return Project(
        project_id=project_id,
        project_root=loaded_manifest.root,
        image_paths=image_paths,
        ground_truth_map={},
        source_lib="pdomain-book-labeling-manifest",
        total_pages=len(manifest.pages),
    )


# ──────────────────────────────────────────────────────────────────────
# Routes
# ──────────────────────────────────────────────────────────────────────


@router.get("", response_model=ListProjectsResponse)
def list_projects(
    settings: Settings = Depends(get_settings),
    carrier: ActiveProjectCarrier = Depends(get_active_project_carrier),
    src_carrier: SourceRootCarrier = Depends(get_source_root_carrier),
) -> ListProjectsResponse:
    """``GET /api/projects`` — enumerate + describe selection state.

    Spec §5.2 lines 208-211. Pure read; never mutates the carrier.

    The effective root comes from ``SourceRootCarrier`` (which is seeded
    at boot from CLI/env ``Settings.source_projects_root`` and can be
    updated at runtime by ``POST /api/projects/source-root``). This
    ensures a call to ``POST /source-root`` is immediately visible in
    the next ``GET /api/projects`` within the same process.
    """
    return _build_list_response(src_carrier.get(), carrier)


@router.post("/discover", response_model=ListProjectsResponse)
def discover_projects(
    settings: Settings = Depends(get_settings),
    carrier: ActiveProjectCarrier = Depends(get_active_project_carrier),
    src_carrier: SourceRootCarrier = Depends(get_source_root_carrier),
) -> ListProjectsResponse:
    """``POST /api/projects/discover`` — force re-scan of the projects root.

    Spec §5.2 line 218 — "Force re-scan." Identical logic to
    ``GET /api/projects`` but registered as a POST so clients can
    explicitly trigger a refresh without relying on HTTP caching semantics
    (some proxies cache GET responses; a POST is always forwarded).

    Returns the same ``ListProjectsResponse`` shape as the GET endpoint.
    No body is required or accepted.
    """
    return _build_list_response(src_carrier.get(), carrier)


@router.post("/load", response_model=LoadProjectResponse)
def load_project(
    *,
    body: LoadProjectRequest,
    request: Request,
    settings: Settings = Depends(get_settings),
    carrier: ActiveProjectCarrier = Depends(get_active_project_carrier),
    project_state: ProjectState = Depends(get_project_state),
    src_carrier: SourceRootCarrier = Depends(get_source_root_carrier),
    runner: JobRunner = Depends(get_job_runner),
) -> JSONResponse:
    """``POST /api/projects/load`` — validate path, swap carrier.

    Validation order (cheapest-first; the order is observable via the
    error tag returned):

    1. Source root configured. If
       ``settings.source_projects_root is None``, no path can be
       "under it" → ``400 project_outside_source_root``.
    2. Path is under source root. ``_is_under_root`` resolves both
       paths, so ``..`` traversal is rejected here. → either
       ``400 project_outside_source_root`` (resolved path is outside)
       or ``404 project_not_found`` (resolved path doesn't exist —
       ``resolve()`` succeeded but the dir is gone).
    3. Path is a directory. We reach this only after the under-root
       check passed AND the path resolves; if it's a regular file
       (e.g. someone POSTed ``regular_file.txt``) → ``400
       invalid_project_dir``.
    4. Carrier swap via ``set_active_project``. The carrier
       re-validates internally — defensive belt-and-suspenders for the
       TOCTOU race where the dir vanished between our ``is_dir()`` and
       the carrier's. On rare TOCTOU, we surface ``404
       project_not_found`` (operator-actionable label, same shape the
       lifespan hook uses for the same race in slice 3).

    Slice 5 (this iter) extends slice 4 to also:

    - Build the full ``Project`` model from disk (``pages.json`` /
      ``pages_manifest.json`` ground truth + image-file scan +
      optional ``project.json`` saved metadata) via
      ``build_project_from_directory``.
    - Stash the model on ``ProjectState`` via ``set_loaded_project``.
    - Return a ``LoadProjectResponse{project, current_page_index, generation}``
      response (replacing the slice-4 ``LoadProjectResponseStub``).

    Session-state writeback is still omitted in slice 5: the
    ``save_session_state`` call wants to record both the project path
    AND the page index that the SPA actually displayed. Slice 5 stops
    short of the page-payload step (M3 territory: real OCR / image
    cache / encode dims), so the index we'd record is just whatever
    ``build_project_from_directory`` clamped — accurate, but the spec
    intentionally bundles session-state with the page-payload step.
    M3 will land both.
    """
    target = body.project_root.expanduser()
    # Use the runtime-effective root (may have been updated by POST /source-root).
    effective_root = src_carrier.get()

    # Step 1: source root configured?
    if effective_root is None:
        return _api_error(
            400,
            "project_outside_source_root",
            "no source_projects_root configured; cannot load any project",
        )

    # Step 2: under root? Order matters — check root-bounds before
    # is_dir() because the test fixture for the 'outside-root' case
    # uses a real on-disk dir; we want the under-root tag, not the
    # invalid_project_dir tag.
    if not _is_under_root(target, effective_root):
        # Could be (a) genuinely outside, (b) ``..`` traversal that
        # resolves outside, or (c) the path doesn't exist so resolve()
        # produced something not under root. Distinguish (c) so the
        # SPA can show "this project is gone" rather than "you're not
        # allowed to go there".
        try:
            exists = target.resolve().exists()
        except (OSError, RuntimeError):
            exists = False
        if not exists:
            return _api_error(
                404,
                "project_not_found",
                f"project not found: {target}",
            )
        return _api_error(
            400,
            "project_outside_source_root",
            f"project_root must be under source_projects_root: {target}",
        )

    # Step 3: resolved path exists?
    resolved = target.resolve()
    if not resolved.exists():
        return _api_error(
            404,
            "project_not_found",
            f"project not found: {target}",
        )

    # Step 4: is it a directory? (Could be a regular file under root.)
    if not resolved.is_dir():
        return _api_error(
            400,
            "invalid_project_dir",
            f"path is not a directory: {target}",
        )

    # Validate and construct before mutating either active-project carrier.
    loaded_labeling_bundle: LoadedLabelingBundle | None = None
    book_labeling_session: BookLabelingSession | None = None
    if (resolved / "book-labeling-manifest.json").exists():
        try:
            book_labeling_session = BookLabelingSession(load_book_labeling_manifest_directory(resolved))
            loaded_labeling_bundle = book_labeling_session.open_page(0)
            project = _build_project_from_book_labeling_manifest(book_labeling_session)
            loaded_labeling_bundle.close()
            loaded_labeling_bundle = None
        except UnsupportedRuntimeError:
            # Let the 503 handler answer, but do not strand the session.
            if book_labeling_session is not None:
                book_labeling_session.close()
            raise
        except (IndexError, OSError, ValueError) as exc:
            if loaded_labeling_bundle is not None:
                loaded_labeling_bundle.close()
            if book_labeling_session is not None:
                book_labeling_session.close()
            return _api_error(422, "invalid_book_labeling_manifest", str(exc))
    elif (resolved / "labeling-bundle.json").exists():
        try:
            loaded_labeling_bundle = load_labeling_bundle_directory(resolved)
            project = build_project_from_labeling_bundle(loaded_labeling_bundle)
        except (OSError, ValueError) as exc:
            if loaded_labeling_bundle is not None:
                loaded_labeling_bundle.close()
            return _api_error(422, "invalid_labeling_bundle", str(exc))
    else:
        ground_truth_map = load_ground_truth_from_directory(resolved)
        project = build_project_from_directory(resolved, ground_truth_map=ground_truth_map)

    # Step 5: swap. Carrier validates again (TOCTOU defense) and may
    # raise InvalidProjectDirError if the dir vanished between the
    # is_dir() above and the carrier's check; surface that as
    # project_not_found.
    try:
        carrier.set_active_project(resolved)
    except InvalidProjectDirError:
        if loaded_labeling_bundle is not None:
            loaded_labeling_bundle.close()
        if book_labeling_session is not None:
            book_labeling_session.close()
        return _api_error(
            404,
            "project_not_found",
            f"project not found (vanished during load): {target}",
        )

    snap = carrier.snapshot()
    if snap is None:  # we just set it; None here is a bootstrap bug
        raise RuntimeError(
            "carrier.snapshot() returned None immediately after set_active_project — this is a bug"
        )

    # Step 7 (slice 5): stash the loaded project on ``ProjectState``.
    # ``set_loaded_project`` resets the per-page state map (page indices
    # are scoped to ONE project) and seeds ``current_page_index`` from
    # ``Project.current_page_index``. Bumps the state's generation
    # counter — separate from the carrier's, but moves in lockstep on
    # successful loads.
    project_state.set_loaded_project(
        project,
        labeling_bundle=loaded_labeling_bundle,
        book_labeling_session=book_labeling_session,
    )

    # Step 8a (M9): initialize and stash the LabelerPageStore for this project.
    # Creates the .pd-pages/ event store + blob store under the project dir.
    # Best-effort: a store init failure must not block the load response —
    # the store is used for durability but in-memory mutations still work.
    page_store_factory = getattr(request.app.state, "page_store_factory", None)
    if page_store_factory is not None:
        try:
            from ..core.persistence.page_store import LabelerPageStore as _LabelerPageStore

            new_store: _LabelerPageStore = page_store_factory(resolved)
            request.app.state.page_store = new_store
            runner.context["page_store"] = new_store
            log.debug("load_project: LabelerPageStore initialized at %s/.pd-pages/", resolved)
            if settings.prune_on_open:
                try:
                    from ..core.page_prune import prune_store

                    prune_store(
                        new_store,
                        project.project_id,
                        retention_days=settings.prune_retention_days,
                        undo_depth=settings.undo_depth,
                    )
                except Exception:
                    log.warning("load_project: prune-on-open failed (continuing)", exc_info=True)
        except Exception as exc:
            log.warning("load_project: LabelerPageStore init failed (continuing): %s", exc)

    # Step 8 (M2-tail): persist session state so the next startup can
    # resume at this project + page. Best-effort: a write failure must
    # not turn a successful load into an HTTP 500 (we already mutated
    # the carrier + ProjectState; rolling those back to honour a
    # session-state I/O error would be worse UX than logging and
    # continuing). Spec §02-backend.md §5.2 line 217 — "Saves session
    # state."; spec §09-persistence.md §6 — file shape.
    try:
        save_session_state(
            settings.data_root,
            SessionState(
                schema_version=SESSION_STATE_SCHEMA_VERSION,
                last_project_path=str(resolved),
                last_page_index=project_state.current_page_index,
            ),
        )
    except OSError as exc:
        log.warning(
            "Failed to write session_state.json after load (continuing): %s",
            exc,
        )

    response = LoadProjectResponse(
        project=project,
        current_page_index=project.current_page_index,
        generation=project_state.generation,
    )
    return JSONResponse(status_code=200, content=response.model_dump(mode="json"))


@router.get("/{project_id}", response_model=Project)
def get_project_by_id(
    project_id: str,
    project_state: ProjectState = Depends(get_project_state),
) -> JSONResponse:
    """``GET /api/projects/{project_id}`` — return the loaded ``Project``.

    Spec §02-backend.md line 220 — returns the loaded ``Project`` model
    by ``project_id``. This is M2-proper's read endpoint that pairs
    with slice-5's load handler: load mutates ``ProjectState``, GET
    reads it back.

    Behavior:

    - If ``ProjectState.loaded_project is None`` → ``404 project_not_found``.
      The spec ties ``project_not_found`` to "no project with that id is
      open"; the no-project-loaded case is a special instance of the
      same ("zero projects loaded means no id can match").
    - If ``loaded_project.project_id != project_id`` → ``404
      project_not_found``. The single-``ProjectState`` carrier addresses
      exactly one project at a time; asking for a different id is the
      same shape of miss.
    - Otherwise → ``200`` with the ``Project`` JSON, identical to the
      ``project`` field of ``LoadProjectResponse``.

    No on-demand load: this route never reaches the filesystem. To open
    a project, the SPA calls ``POST /api/projects/load`` first.

    The trailing-slash variant is NOT registered — FastAPI normalizes
    ``/api/projects/foo/`` to ``/api/projects/foo``, so a single route
    suffices.
    """
    project = project_state.loaded_project
    if project is None or project.project_id != project_id:
        return _api_error(
            404,
            "project_not_found",
            f"project not found: {project_id}",
        )
    return JSONResponse(status_code=200, content=project.model_dump(mode="json"))


class SetCurrentPageIndexRequest(BaseModel):
    """Body for ``POST /api/projects/{id}/current-page-index`` — F1 fix."""

    page_index: int


@router.post("/{project_id}/current-page-index", response_model=CurrentPageIndexResponse)
def set_current_page_index(
    project_id: str,
    body: SetCurrentPageIndexRequest,
    project_state: ProjectState = Depends(get_project_state),
    settings: Settings = Depends(get_settings),
) -> JSONResponse:
    """``POST /api/projects/{id}/current-page-index`` — persist page cursor.

    F1 fix (issue #333): page navigation in the SPA changes the React Router
    URL but does not roundtrip the server. Without this endpoint, a server
    restart always resumes at the page stored by ``POST /api/projects/load``
    (typically page 0). This endpoint lets the frontend write-back the
    current page index so ``session_state.json`` stays up to date.

    The frontend should call this on ``useEffect([page_index])`` in
    ``ProjectPage`` (or equivalent) after each page navigation.

    Validation:
    - 404 ``project_not_found`` when the project isn't loaded or id mismatch.
    - 404 ``page_not_found`` when ``body.page_index`` is out of range.

    On success:
    - Calls ``project_state.set_current_page_index(body.page_index)``.
    - Writes ``session_state.json`` (best-effort; a write failure is logged
      but does not return 500 — mirrors the load-handler pattern).
    - Returns ``200 {project_id, page_index}``.
    """
    project = project_state.loaded_project
    if project is None or project.project_id != project_id:
        return _api_error(404, "project_not_found", f"project not found: {project_id}")
    if body.page_index < 0 or body.page_index >= project.total_pages:
        return _api_error(
            404,
            "page_not_found",
            f"page_index {body.page_index} out of range for project with total_pages={project.total_pages}",
        )

    project_state.set_current_page_index(body.page_index)

    try:
        save_session_state(
            settings.data_root,
            SessionState(
                schema_version=SESSION_STATE_SCHEMA_VERSION,
                last_project_path=str(project.project_root),
                last_page_index=body.page_index,
            ),
        )
    except OSError as exc:
        log.warning("set_current_page_index: failed to write session_state.json (continuing): %s", exc)

    return JSONResponse(
        status_code=200,
        content={"project_id": project_id, "page_index": body.page_index},
    )


@router.post("/source-root", response_model=SetSourceProjectsRootResponse)
def set_source_root(
    body: SetSourceProjectsRootRequest,
    settings: Settings = Depends(get_settings),
    carrier: ActiveProjectCarrier = Depends(get_active_project_carrier),
    src_carrier: SourceRootCarrier = Depends(get_source_root_carrier),
) -> JSONResponse:
    """``POST /api/projects/source-root`` — persist root to config.yaml + re-scan.

    Spec §5.2 line 224 — "Body: ``SetSourceProjectsRootRequest``.
    Persists to YAML config + re-scans."

    Validation:
    - ``body.path`` must resolve to an existing directory.  A missing
      path or a regular-file path both return ``400 invalid_path``.

    On success:
    1. Writes the new root to ``<config_root>/config.yaml`` atomically.
    2. Updates the in-process ``SourceRootCarrier`` so subsequent
       ``GET /api/projects`` and ``POST /discover`` calls see the new
       root immediately (without a server restart).
    3. Returns ``SetSourceProjectsRootResponse{projects_root, projects}``
       where ``projects`` is the freshly-scanned list under the new root.

    Config-write failure (``OSError``) is surfaced as a 500 — a write
    failure means the change would be lost on restart, which is more
    serious than a session-state save failure and warrants surfacing.
    """
    new_root = body.path
    try:
        resolved = new_root.expanduser().resolve()
    except (OSError, RuntimeError):
        resolved = None

    if resolved is None or not resolved.exists() or not resolved.is_dir():
        return _api_error(
            400,
            "invalid_path",
            f"path is not an existing directory: {new_root}",
        )

    # Persist to config.yaml (may raise OSError on write failure).
    save_config(settings.config_root, AppConfig(source_projects_root=resolved))

    # Update in-process carrier so next GET/discover sees the new root.
    src_carrier.set(resolved)

    # Re-scan under the new root and return the list. Serializes via
    # ``ProjectKey.model_dump`` (rather than a hand-built field list) so a
    # future field addition to ``ProjectKey`` can't silently go missing
    # from this response the way a manual list would risk.
    response = _build_list_response(resolved, carrier, config_source="yaml")
    return JSONResponse(
        status_code=200,
        content={
            "projects_root": str(response.projects_root),
            "projects": [p.model_dump(mode="json") for p in response.projects],
        },
    )


@router.post("/{project_id}/save-all", status_code=202, response_model=SaveProjectResponse)
def save_all(
    project_id: str,
    project_state: ProjectState = Depends(get_project_state),
    runner: JobRunner = Depends(get_job_runner),
) -> JSONResponse:
    """``POST /api/projects/{pid}/save-all`` → ``202 {job_id}``.

    Spec §5.3: long-running save of all loaded pages. Returns 202 Accepted.
    Callers track progress via ``GET /api/jobs/{job_id}/events``.
    On completion, ``GET /api/jobs/{job_id}`` exposes ``result.skipped_pages``
    and ``result.skipped_indices`` for pages that could not be persisted
    because they are not yet registered in the store (``page_id is None``).
    (Renamed from ``payload.skipped_pages``/``payload.skipped_indices`` —
    see ``core.models.Job.result`` and ``core.jobs.runner.to_public_job``;
    docs/issues/2026-07-21-jobs-api-openapi-mismatch.md, P1-JOBS-API.)
    """
    project = project_state.loaded_project
    if project is None or project.project_id != project_id:
        return _api_error(
            404,
            "project_not_found",
            f"project not found: {project_id}",
        )

    job_id = runner.submit("save_project", project_id=project_id)
    return JSONResponse(status_code=202, content={"job_id": job_id})


@router.delete("/{project_id}", status_code=204, response_model=None)
def delete_project(
    project_id: str,
    settings: Settings = Depends(get_settings),
    project_state: ProjectState = Depends(get_project_state),
    carrier: ActiveProjectCarrier = Depends(get_active_project_carrier),
    src_carrier: SourceRootCarrier = Depends(get_source_root_carrier),
) -> Response:
    """``DELETE /api/projects/{project_id}`` → ``204`` — spec §5.2 (P4.2).

    Permanently deletes the project (parity F13 / C14 — the grid's per-card
    Delete action). Removes:

    - the source project directory (including its co-located ``.pd-pages``
      event store + blobs),
    - the ``labeled-projects/<id>`` lane under ``data_root`` (so a future
      re-created project with the same name cannot bleed stale labeled data
      via the labeled > cached > OCR probe order),
    - the in-memory project state + carrier when the deleted project was the
      loaded one,
    - the ``session_state.json`` pointer when it referenced the deleted
      project (so ``/`` does not try to auto-resume a deleted path).

    Works for any *discovered* project, not only the loaded one. ``404`` for
    unknown ids; ``500 project_delete_failed`` when the filesystem removal
    fails.
    """
    enumerated = enumerate_projects(src_carrier.get())
    target = next((p for p in enumerated if p.project_id == project_id), None)

    loaded = project_state.loaded_project
    is_loaded = loaded is not None and loaded.project_id == project_id

    if target is not None:
        project_root = target.project_root
    elif loaded is not None and is_loaded:
        project_root = Path(loaded.project_root)
    else:
        return _api_error(  # type: ignore[return-value]
            404,
            "project_not_found",
            f"project not found: {project_id}",
        )

    if is_loaded:
        project_state.clear()
        carrier.clear()

    # Clear the session-state pointer when it references the deleted project.
    state = load_session_state(settings.data_root)
    if state is not None and state.last_project_path is not None:
        try:
            points_at_deleted = Path(state.last_project_path).resolve() == project_root.resolve()
        except (OSError, RuntimeError):
            points_at_deleted = state.last_project_path == str(project_root)
        if points_at_deleted:
            try:
                save_session_state(
                    settings.data_root,
                    SessionState(
                        schema_version=SESSION_STATE_SCHEMA_VERSION,
                        last_project_path=None,
                        last_page_index=0,
                    ),
                )
            except OSError as exc:
                log.warning("delete_project: failed to clear session_state.json (continuing): %s", exc)

    try:
        if project_root.is_dir():
            shutil.rmtree(project_root)
        labeled_lane = labeled_projects_root(settings.data_root) / project_id
        if labeled_lane.is_dir():
            shutil.rmtree(labeled_lane)
    except OSError as exc:
        log.error("delete_project: filesystem removal failed for %s: %s", project_id, exc)
        return _api_error(  # type: ignore[return-value]
            500,
            "project_delete_failed",
            f"failed to delete project files for {project_id}: {exc}",
        )

    return Response(status_code=204)


@router.post("/{project_id}/auto-rotate-all", status_code=202, response_model=AutoRotateAllResponse)
def post_auto_rotate_all(
    project_id: str,
    body: AutoRotateAllRequest,
    project_state: ProjectState = Depends(get_project_state),
    runner: JobRunner = Depends(get_job_runner),
) -> JSONResponse:
    """``POST /api/projects/{id}/auto-rotate-all`` → ``202 {job_id}`` — spec §M9.2.

    Spec: ``docs/specs/2026-05-12-auto-rotation-design.md §Auto-rotate``

    Enqueues an ``auto_rotate_all`` job that iterates all pages in the
    project, runs auto-rotation detection on each (gt-best-match or
    layout, depending on ``method``), and applies any rotation with
    confidence ≥ 0.6.

    When ``overwrite_manual=False`` (default), pages with
    ``rotation_source == "manual"`` are skipped.

    Returns 404 when the requested project is not loaded.
    Returns 503 when the auto-rotate algorithm (``detect_best_rotation``)
    is not available (pdomain-book-tools not installed or missing the module).
    """
    project = project_state.loaded_project
    if project is None or project.project_id != project_id:
        return JSONResponse(
            status_code=404,
            content=ApiError(
                error="project_not_found",
                message=f"project not found or not loaded: {project_id}",
            ).model_dump(),
        )

    if project_state.has_book_labeling_session:
        return JSONResponse(
            status_code=422,
            content=ApiError(
                error="book_source_rotation_unsupported",
                message="rotation is unavailable for immutable book source pages",
            ).model_dump(),
        )

    # Graceful degradation — spec: "When rotation module absent: auto-rotate
    # disabled with tooltip; no 500."  Return 503 so the frontend can show
    # the disabled state rather than a crash.
    try:
        from pdomain_book_tools.ocr.rotation import (
            detect_best_rotation,  # noqa: F401  # pyright: ignore[reportUnusedImport]
        )
    except ImportError:
        return JSONResponse(
            status_code=503,
            content=ApiError(
                error="auto_rotate_unavailable",
                message=(
                    "Auto-rotate is not available: "
                    "pdomain_book_tools.ocr.rotation.detect_best_rotation not found. "
                    "Upgrade pdomain-book-tools to a version that includes this function."
                ),
            ).model_dump(),
        )

    job_id = runner.submit(
        "auto_rotate_all",
        project_id=project_id,
        payload={
            "project_id": project_id,
            "method": body.method,
            "overwrite_manual": body.overwrite_manual,
            "page_count": project.total_pages,
        },
    )
    return JSONResponse(status_code=202, content={"job_id": job_id})


@router.post(
    "/{project_id}/propose-page-kinds",
    status_code=202,
    response_model=ProposePageKindsResponse,
    operation_id="propose_page_kinds",
)
def post_propose_page_kinds(
    project_id: str,
    project_state: ProjectState = Depends(get_project_state),
    runner: JobRunner = Depends(get_job_runner),
) -> JSONResponse:
    """``POST /api/projects/{id}/propose-page-kinds`` → ``202 {job_id}``.

    Enqueues a ``propose_page_kinds`` job that measures every page's image,
    classifies the whole book against its own fitted templates, and records
    one page-kind proposal per page.

    Spec: pdomain-ocr-synth's docs/specs/2026-09-07-region-provenance-and-persistence-design.md
    "Page kind is classified per book, and it runs before regions".

    Returns 404 when the requested project is not loaded.
    """
    project = project_state.loaded_project
    if project is None or project.project_id != project_id:
        return JSONResponse(
            status_code=404,
            content=ApiError(
                error="project_not_found",
                message=f"project not found or not loaded: {project_id}",
            ).model_dump(),
        )

    job_id = runner.submit(
        "propose_page_kinds",
        project_id=project_id,
        payload={"project_id": project_id, "page_count": project.total_pages},
    )
    return JSONResponse(status_code=202, content={"job_id": job_id})


@router.post(
    "/{project_id}/ocr-all",
    status_code=202,
    response_model=OcrAllResponse,
    operation_id="ocr_all_pages",
)
def post_ocr_all(
    project_id: str,
    body: OcrAllRequest | None = None,
    project_state: ProjectState = Depends(get_project_state),
    runner: JobRunner = Depends(get_job_runner),
) -> JSONResponse:
    """``POST /api/projects/{id}/ocr-all`` → ``202 {job_id}`` — REQ-3 book-wide OCR.

    Enqueues an ``ocr_all`` background job that runs OCR across every targeted
    page in the active project. When ``force=False`` (default), pages already
    in memory or warm in the page store are skipped.
    """
    project = project_state.loaded_project
    if project is None or project.project_id != project_id:
        return JSONResponse(
            status_code=404,
            content=ApiError(
                error="project_not_found",
                message=f"project not found or not loaded: {project_id}",
            ).model_dump(),
        )

    req = body or OcrAllRequest()
    normalized_indices: list[int] | None = None
    if req.page_indices is not None:
        seen: set[int] = set()
        normalized_indices = []
        for idx in req.page_indices:
            if idx < 0 or idx >= project.total_pages:
                return JSONResponse(
                    status_code=400,
                    content=ApiError(
                        error="invalid_page_index",
                        message=f"page index {idx} out of range [0, {project.total_pages})",
                    ).model_dump(),
                )
            if idx not in seen:
                seen.add(idx)
                normalized_indices.append(idx)

    job_id = runner.submit(
        "ocr_all",
        project_id=project_id,
        payload={
            "project_id": project_id,
            "force": req.force,
            "page_indices": normalized_indices,
            "engine": req.engine,
            "page_count": len(normalized_indices) if normalized_indices is not None else project.total_pages,
        },
    )
    return JSONResponse(status_code=202, content={"job_id": job_id})


def install_projects_router(app) -> None:  # type: ignore[no-untyped-def]
    """Register the projects router. Called from ``bootstrap.build_app``."""
    app.include_router(router)


__all__ = [
    "AutoRotateAllRequest",
    "AutoRotateAllResponse",
    "CurrentPageIndexResponse",
    "ListProjectsResponse",
    "LoadProjectRequest",
    "LoadProjectResponse",
    "OcrAllRequest",
    "OcrAllResponse",
    "ProjectKey",
    "ProposePageKindsResponse",
    "SetSourceProjectsRootRequest",
    "SetSourceProjectsRootResponse",
    "install_projects_router",
    "router",
]
