"""``/api/projects/{project_id}/export`` router.

Spec authority:
- ``docs/architecture/02-backend.md §5.9`` lines 325-328 — endpoint contracts.
- ``docs/architecture/01-data-models.md §2`` lines 415-425 — ``ExportScope``,
  ``ExportRequest``, ``ExportResponse`` shapes.
- ``docs/architecture/10-export.md`` — export dialog + DocTR export operation.

Routes:
- ``POST /api/projects/{project_id}/export`` → 202 ``ExportResponse{job_id}``.
  Enqueues an ``export`` job via the ``JobRunner`` and returns immediately.
  The caller opens ``EventSource(/api/jobs/{job_id}/events)`` to track
  progress.
- ``GET /api/projects/{project_id}/exports`` → this project's saved export,
  read from the on-disk manifest. An unreadable manifest is an error.

Security note: ``ExportRequest.style_filters`` and ``component_filter`` are
validated against ``_SAFE_LABEL_RE`` to prevent path-traversal attacks.
F-001: ``docs/specs/2026-05-24-F-001-export-path-traversal.md``.
"""

from __future__ import annotations

import enum
import logging
from pathlib import Path
from typing import Literal

from fastapi import APIRouter, Depends
from fastapi.responses import JSONResponse
from pydantic import BaseModel, field_validator, model_validator

from ..core.jobs import JobRunner
from ..core.jobs.handlers._labeling_page_lease import leased_labeling_page
from ..core.jobs.handlers.export import SAFE_EXPORT_LABEL_RE, validate_export_label
from ..core.persistence.page_store import LabelerPageStore
from ..core.project_state import ProjectState
from ..settings import Settings
from .dependencies import (
    get_job_runner,
    get_page_store_optional,
    get_project_state,
    get_settings,
)

router = APIRouter(prefix="/api/projects", tags=["export"])
logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Validation — F-001 path-traversal guard
# ---------------------------------------------------------------------------

# Allowlist shared with core/jobs/handlers/export.py (F-001 path-traversal guard).
_SAFE_LABEL_RE = SAFE_EXPORT_LABEL_RE


class ExportScope(str, enum.Enum):
    """Export scope discriminant — spec §2 lines 411-412."""

    CURRENT = "current"
    ALL_VALIDATED = "all_validated"


class ExportRequest(BaseModel):
    """Body for ``POST /api/projects/{id}/export`` — spec §2 lines 414-420.

    ``page_index``: required when ``scope == "current"``; ignored for
    ``all_validated``.  Spec §2 line 419.
    """

    scope: ExportScope
    page_index: int | None = None
    style_filters: list[str] = []
    component_filter: str | None = None
    include_classification: bool = False
    detection_only: bool = False
    recognition_only: bool = False
    regions_only: bool = False
    dataset_split: Literal["train", "validation", "test"] = "train"

    @field_validator("style_filters", mode="before")
    @classmethod
    def _validate_style_filters(cls, v: object) -> list[str]:
        """Reject any style filter that is not a safe path-component string.

        Spec: ``docs/specs/2026-05-24-F-001-export-path-traversal.md``.
        Raises ``ValueError`` so FastAPI returns 422 Unprocessable Entity.
        """
        if not isinstance(v, list):
            raise ValueError("style_filters must be a list")
        return [validate_export_label(label, field_name="style filter") for label in v]

    @field_validator("component_filter", mode="before")
    @classmethod
    def _validate_component_filter(cls, v: object) -> str | None:
        """Reject a component_filter that is not a safe path-component string.

        Spec: ``docs/specs/2026-05-24-F-001-export-path-traversal.md``.
        Raises ``ValueError`` so FastAPI returns 422 Unprocessable Entity.
        """
        if v is None:
            return None
        return validate_export_label(v, field_name="component_filter")

    @model_validator(mode="after")
    def _validate_scope_and_mode_constraints(self) -> ExportRequest:
        """Cross-field validation for scope/page_index/mode consistency.

        F-005 constraints:
        1. ``page_index`` is mandatory when scope is ``current``.
        2. ``page_index`` must be non-negative when scope is ``current``.
        3. ``page_index`` must be ``None`` when scope is ``all_validated``
           (supplying a page index alongside "all validated" is contradictory).
        4. ``detection_only`` and ``recognition_only`` cannot both be ``True``
           (would disable all output while reporting success).
        """
        if self.scope == ExportScope.CURRENT:
            if self.page_index is None:
                raise ValueError("page_index is required when scope is 'current'")
            if self.page_index < 0:
                raise ValueError(
                    f"page_index must be non-negative for scope 'current'; got {self.page_index}"
                )
        elif self.scope == ExportScope.ALL_VALIDATED and self.page_index is not None:
            raise ValueError(
                "page_index must not be supplied when scope is 'all_validated'; "
                "it is only meaningful for scope 'current'"
            )
        if self.detection_only and self.recognition_only:
            raise ValueError(
                "detection_only and recognition_only cannot both be True: "
                "this would disable all export output"
            )
        return self


class ExportResponse(BaseModel):
    """Response for export — spec §2 lines 422-423."""

    job_id: str


class ExportManifest(BaseModel):
    """One past export for a project — Wave 1.0 remap of doctr-export disk.

    Disk source: ``<data_root>/doctr-export/manifest.json`` entry under
    ``projects[project_id]``. Remap documented in
    ``docs/context/decisions.md`` (2026-07-21 Export list API).
    """

    job_id: str
    scope: str
    created_at: str
    page_count: int = 0
    tasks: dict[str, dict[str, int]] = {}
    provenance_tier: str | None = None
    train_only: bool = False
    dataset_split: str | None = None


def _manifest_path(data_root: Path) -> Path:
    return Path(data_root) / "doctr-export" / "manifest.json"


class ExportHistoryUnreadableError(Exception):
    """The on-disk export manifest exists but cannot be interpreted."""


def _export_manifests_for_project(data_root: Path, project_id: str) -> list[ExportManifest]:
    """Map this project's manifest entry to API rows; disk keeps one export per project."""
    import json

    path = _manifest_path(data_root)
    if not path.is_file():
        return []
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ExportHistoryUnreadableError(f"cannot read {path}") from exc
    if not isinstance(raw, dict):
        raise ExportHistoryUnreadableError(f"{path} is not a JSON object")
    projects = raw.get("projects")
    if not isinstance(projects, dict):
        raise ExportHistoryUnreadableError(f"{path} has no projects map")
    if project_id not in projects:
        return []
    entry = projects[project_id]
    if not isinstance(entry, dict):
        raise ExportHistoryUnreadableError(f"{path} has a malformed entry for {project_id}")
    exported_at = entry.get("exported_at")
    if not isinstance(exported_at, str) or not exported_at:
        raise ExportHistoryUnreadableError(f"{path} has no export time for {project_id}")
    page_count_raw = entry.get("page_count", 0)
    page_count = int(page_count_raw) if isinstance(page_count_raw, int | float) else 0
    tasks_field = entry.get("tasks")
    tasks_raw: dict[str, object] = tasks_field if isinstance(tasks_field, dict) else {}
    tasks: dict[str, dict[str, int]] = {}
    for task_name, task_body in tasks_raw.items():
        if not isinstance(task_name, str) or not isinstance(task_body, dict):
            continue
        count = task_body.get("item_count", 0)
        if isinstance(count, int | float):
            tasks[task_name] = {"item_count": int(count)}
    tier = entry.get("provenance_tier")
    split = entry.get("dataset_split")
    return [
        ExportManifest(
            job_id=f"doctr-export:{project_id}:{exported_at}",
            scope="project",
            created_at=exported_at,
            page_count=page_count,
            tasks=tasks,
            provenance_tier=tier if isinstance(tier, str) else None,
            train_only=entry.get("train_only") is True,
            dataset_split=split if isinstance(split, str) else None,
        )
    ]


def _freeze_selected_page(
    *,
    project_id: str,
    ref: object,
    project: object,
    project_state: ProjectState,
    target_store: LabelerPageStore | None,
    dataset_split: Literal["train", "validation", "test"],
) -> dict[str, object] | JSONResponse:
    """Verify text/typography review under a page lease and freeze page + image blobs."""
    from ..core.jobs.handlers.export import (
        ExportPageRef,
        _page_is_validated,
        _resolve_ref_image,
        freeze_export_page,
        load_export_page,
        stamp_frozen_provenance,
    )
    from ..core.label_provenance import LabelProvenanceLog, ProvenanceIsolationError, plan_export
    from ..core.models import Project
    from .typography import typography_page_review

    assert isinstance(ref, ExportPageRef)
    assert isinstance(project, Project)
    with project_state.get_page_lock(ref.page_index):
        page = load_export_page(ref, target_store)
        if page is None or not _page_is_validated(page):
            return JSONResponse(
                status_code=409,
                content={"detail": "persisted page changed before immutable export snapshot"},
            )
        try:
            with leased_labeling_page(project_state, ref.page_index):
                review = typography_page_review(project_id, ref.page_index, project_state, page=page)
                if not review.complete:
                    return JSONResponse(
                        status_code=409,
                        content={
                            "detail": "text and typography review must be complete before export",
                            "review": review.model_dump(mode="json"),
                        },
                    )
                loaded_bundle = project_state.loaded_labeling_bundle
                if loaded_bundle is not None:
                    image_path = Path(f"/proc/self/fd/{loaded_bundle.image_descriptor}")
                    expected_image_sha256: str | None = loaded_bundle.bundle.image_sha256
                elif project_state.has_book_labeling_session:
                    raise ValueError(f"book page {ref.page_index} has no bound caller lease")
                else:
                    resolved = _resolve_ref_image(ref, [Path(path) for path in project.image_paths])
                    if resolved is None:
                        return JSONResponse(
                            status_code=409,
                            content={"detail": "reviewed page image is unavailable for immutable export"},
                        )
                    image_path = resolved
                    expected_image_sha256 = None
                page_provenance = LabelProvenanceLog(project.project_root).page_state(ref.page_index)
                plan_export((page_provenance,), dataset_split)
                snapshot = freeze_export_page(
                    page=page,
                    image_path=image_path,
                    page_index=ref.page_index,
                    prefix=ref.prefix,
                    blob_project_dir=project.project_root / ".pd-pages",
                    expected_image_sha256=expected_image_sha256,
                )
                stamp_frozen_provenance(snapshot, page_provenance)
                return snapshot
        except ProvenanceIsolationError as exc:
            return JSONResponse(
                status_code=409,
                content={"error": "provenance_isolation", "message": str(exc), "details": None},
            )
        except ValueError as exc:
            return JSONResponse(
                status_code=422,
                content={"detail": f"invalid_labeling_page: {exc}"},
            )


@router.post("/{project_id}/export", response_model=ExportResponse, status_code=202)
def start_export(
    *,
    project_id: str,
    body: ExportRequest,
    runner: JobRunner = Depends(get_job_runner),
    project_state: ProjectState = Depends(get_project_state),
    settings: Settings = Depends(get_settings),
    page_store: LabelerPageStore | None = Depends(get_page_store_optional),
) -> JSONResponse:
    """``POST /api/projects/{id}/export`` — enqueue an export job.

    Spec §5.9 line 325. Returns 202 Accepted with ``{job_id}``; the
    caller opens ``EventSource(/api/jobs/{job_id}/events)`` to receive
    progress and the terminal event.
    """
    project = project_state.loaded_project
    if body.regions_only:
        return _start_region_export(
            project_id=project_id,
            body=body,
            runner=runner,
            project_state=project_state,
            settings=settings,
            page_store=page_store,
        )
    from ..core.jobs.handlers.export import (
        _page_is_validated,
        load_export_page,
        resolve_export_page_refs,
    )

    target_store = page_store if project is not None and project.project_id == project_id else None
    loaded_refs = [
        (ref, page)
        for ref in resolve_export_page_refs(Path(settings.data_root), project_id, target_store)
        if (page := load_export_page(ref, target_store)) is not None
    ]
    validated_refs = [(ref, page) for ref, page in loaded_refs if _page_is_validated(page)]
    if (loaded_refs or body.scope is ExportScope.CURRENT) and (
        project is None or project.project_id != project_id
    ):
        return JSONResponse(
            status_code=409,
            content={"detail": "Project must be loaded before reviewed pages can be exported"},
        )
    if body.scope is ExportScope.ALL_VALIDATED and any(ref.page_index < 0 for ref, _ in validated_refs):
        return JSONResponse(
            status_code=409,
            content={"detail": "Unindexed validated pages cannot be typography-reviewed for export"},
        )
    if body.scope is ExportScope.CURRENT:
        assert body.page_index is not None
        selected = [(ref, page) for ref, page in validated_refs if ref.page_index == body.page_index]
        if not selected:
            return JSONResponse(
                status_code=409,
                content={"detail": "current page must be persisted and text-validated before export"},
            )
    else:
        selected = [(ref, page) for ref, page in validated_refs if ref.page_index >= 0]

    frozen_pages: list[dict[str, object]] = []
    for ref, _page in selected:
        assert project is not None
        outcome = _freeze_selected_page(
            project_id=project_id,
            ref=ref,
            project=project,
            project_state=project_state,
            target_store=target_store,
            dataset_split=body.dataset_split,
        )
        if isinstance(outcome, JSONResponse):
            return outcome
        frozen_pages.append(outcome)

    job_id = runner.submit(
        "export",
        project_id=project_id,
        payload={
            "scope": body.scope.value,
            "page_index": body.page_index,
            "frozen_pages": frozen_pages,
            "style_filters": body.style_filters,
            "component_filter": body.component_filter,
            "include_classification": body.include_classification,
            "detection_only": body.detection_only,
            "recognition_only": body.recognition_only,
            "dataset_split": body.dataset_split,
            "provenance_project_root": None if project is None else str(project.project_root),
        },
    )
    return JSONResponse(
        status_code=202,
        content=ExportResponse(job_id=job_id).model_dump(),
    )


def _start_region_export(
    *,
    project_id: str,
    body: ExportRequest,
    runner: JobRunner,
    project_state: ProjectState,
    settings: Settings,
    page_store: LabelerPageStore | None,
) -> JSONResponse:
    """Freeze saved region review independently of text/crop export review."""
    from ..core.jobs.handlers.export import load_export_page, resolve_export_page_refs
    from ..core.jobs.handlers.region_export import RegionExportPage

    project = project_state.loaded_project
    if project is None or project.project_id != project_id:
        return JSONResponse(status_code=409, content={"detail": "Load the project before exporting regions"})
    refs = resolve_export_page_refs(Path(settings.data_root), project_id, page_store)
    if body.scope is ExportScope.CURRENT:
        refs = [ref for ref in refs if ref.page_index == body.page_index]
    snapshots: list[dict[str, object]] = []
    for ref in refs:
        with project_state.get_page_lock(ref.page_index):
            page = load_export_page(ref, page_store)
            if page is None:
                return JSONResponse(
                    status_code=409, content={"detail": "Save the page before exporting regions"}
                )
            snapshots.append(RegionExportPage.from_page(page, prefix=ref.prefix).model_dump())
    if not snapshots:
        return JSONResponse(status_code=409, content={"detail": "Save the page before exporting regions"})
    job_id = runner.submit(
        "export",
        project_id=project_id,
        payload={
            "regions_only": True,
            "region_pages": snapshots,
        },
    )
    return JSONResponse(status_code=202, content=ExportResponse(job_id=job_id).model_dump())


def _collect_style_labels(data_root: Path, project_id: str, store: object = None) -> list[str]:
    """Return the distinct style labels across saved, fully-validated pages.

    Store-first (PARITY-GAP P1.2 / sweep C37): pages are resolved from the
    event store head — the content Save actually wrote — with the legacy
    ``labeled-projects/`` envelope as a per-page fallback only when no store
    head exists (C56 compat). Reuses the export handler's resolver so the
    scope of "validated page" matches the export pipeline exactly.
    """
    # Imported lazily to mirror the handler's deferred ``pdomain_book_tools``
    # import and to keep this module importable in stubbed test envs.
    from ..core.jobs.handlers.export import (
        _page_is_validated,
        load_export_page,
        resolve_export_page_refs,
    )

    labels: set[str] = set()
    for ref in resolve_export_page_refs(data_root, project_id, store):
        page = load_export_page(ref, store)
        if page is None or not _page_is_validated(page):
            continue
        for word in getattr(page, "words", []) or []:
            for label in getattr(word, "text_style_labels", None) or []:
                if isinstance(label, str) and label:
                    labels.add(label)
    return sorted(labels)


@router.get("/{project_id}/export/styles", response_model=list[str])
def list_export_styles(
    project_id: str,
    settings: Settings = Depends(get_settings),
    project_state: ProjectState = Depends(get_project_state),
    page_store: LabelerPageStore | None = Depends(get_page_store_optional),
) -> JSONResponse:
    """``GET /api/projects/{id}/export/styles`` — distinct style labels.

    Spec: ``docs/archive/specs/2026-05-12-export-design.md`` lines 43-44, 119-120
    ("Switching to 'All Validated Pages' fires GET .../export/styles" to
    enumerate distinct style labels across saved validated pages, querying
    only saved page state — not in-memory mutations).

    Store-first (sweep C37): styles come from the event-store heads (what
    Save wrote), falling back to legacy envelopes for store-headless pages.
    The app's single ``page_store`` belongs to the *loaded* project; it is
    only consulted when the loaded project's id matches ``project_id``.

    Returns a JSON array of distinct style label strings present in
    saved validated pages for this project, sorted alphabetically.  When
    no saved pages exist (or none are fully validated) the array is
    empty and callers render only the "All (no style filter)" option.

    Issue #225 acceptance: route registered, returns 200 JSON array.
    Lane E1: array is populated from the saved pages' word style labels.
    """
    data_root = Path(settings.data_root)
    loaded = project_state.loaded_project
    store = page_store if (loaded is not None and loaded.project_id == project_id) else None
    return JSONResponse(status_code=200, content=_collect_style_labels(data_root, project_id, store))


@router.get("/{project_id}/exports", response_model=list[ExportManifest])
def list_exports(
    project_id: str,
    settings: Settings = Depends(get_settings),
) -> JSONResponse:
    """``GET /api/projects/{id}/exports`` — this project's saved export.

    Spec §5.9 line 326. Reads ``doctr-export/manifest.json`` and remaps this
    project's entry to ``ExportManifest`` (Wave 1.0–1.1). Missing manifest or
    unknown project → empty list. Unreadable manifest → 500
    ``export_history_unreadable``, so a failed read never looks like no export.
    """
    try:
        rows = _export_manifests_for_project(Path(settings.data_root), project_id)
    except ExportHistoryUnreadableError:
        logger.exception("export history read failed for project %s", project_id)
        return JSONResponse(
            status_code=500,
            content={
                "error": "export_history_unreadable",
                "message": "The saved export manifest could not be read.",
                "details": None,
            },
        )
    return JSONResponse(
        status_code=200,
        content=[row.model_dump(mode="json") for row in rows],
    )


def install_export_router(app) -> None:  # type: ignore[no-untyped-def]
    """Register the export router. Called from ``bootstrap.build_app``."""
    app.include_router(router)


__all__ = [
    "ExportManifest",
    "ExportRequest",
    "ExportResponse",
    "ExportScope",
    "_export_manifests_for_project",
    "install_export_router",
    "list_export_styles",
    "list_exports",
    "router",
]
