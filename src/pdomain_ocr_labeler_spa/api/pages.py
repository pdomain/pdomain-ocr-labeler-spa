"""``/api/projects/{project_id}/pages`` router — spec §5.3."""

from __future__ import annotations

import hashlib
import io
import logging
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Annotated, Any, Literal
from uuid import UUID

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Query
from fastapi.responses import JSONResponse, Response
from pdomain_book_contracts.annotation import PageKind, normalize_page_kind
from pdomain_book_contracts.layout.text_hints import LayoutTextHint
from pdomain_book_tools.ocr.page import Page
from pdomain_ops.pages import PagePayload as OpsPagePayload
from pdomain_ops.pages import PageRecord
from pdomain_ops.pages import build_provenance_summary as ops_build_provenance_summary
from pydantic import BaseModel, BeforeValidator, Field

from ..core.glyph.bulk_mark import GlyphBulkMarkParams, apply_bulk_mark
from ..core.ground_truth_matcher import rematch_page
from ..core.jobs import JobRunner, JobStatus
from ..core.jobs.handlers._ocr_commit import snapshot_page
from ..core.jobs.publication import job_change_broker
from ..core.label_provenance import ProvenanceIsolationError, current_review_write
from ..core.labeler_extension import LabelerPageExtension
from ..core.models import (
    BBox,
    EncodedDims,
    LineFilter,
    LineMatch,
    PageSource,
    Project,
    RegionProposalView,
    RegionView,
    Selection,
)
from ..core.page_kind.proposal_log import PageKindProposalLog
from ..core.page_kind.reviewed_store import PageKindReviewedStore
from ..core.page_state import (
    PageLoader,
    PagePublishError,
    ensure_page_model,
    save_page_content_to_store,
    save_page_to_store,
)
from ..core.page_to_line_matches import page_to_line_matches
from ..core.persistence.config_yaml import AppConfig
from ..core.persistence.ground_truth import find_ground_truth_text
from ..core.persistence.page_store import LabelerPageStore
from ..core.project_state import PageState, ProjectState
from ..core.regions.block_adapter import compute_page_facet_digests, confirmed_regions_from_page
from ..core.regions.decision_log import RegionDecisionLog
from ..core.regions.models import ProposalRun, RegionProposal
from ..core.regions.proposal_log import RegionProposalLog
from ..core.regions.resolver import resolve_regions
from ..core.selection import SelectionMode, apply_selection
from ..core.styles import (
    StyleDecision,
    StyleDecisionLog,
    StyleDisposition,
    StyleProposalLog,
)
from ..settings import Settings
from ._page_content import restore_saved_page_after_isolation
from .dependencies import (
    bind_page_labeling_lease,
    get_app_config,
    get_job_runner,
    get_page_store_optional,
    get_project_state,
    get_settings,
)
from .middleware.error_handler import ApiError
from .review_provenance import guard_review_write

if TYPE_CHECKING:
    from pdomain_ops.pages import ProvenanceNode

log = logging.getLogger(__name__)

# Project ids for which ``get_page`` has already logged a WARNING for
# "the OCR loader itself could not be built" (as opposed to a per-page OCR
# failure). Unlike a per-page failure, that condition doesn't change from
# page to page, so every page navigated in this state would otherwise repeat
# the same WARNING — the first hit for a project logs WARNING, later hits
# log DEBUG (see ``get_page``). Deliberately process-lifetime, not per
# ``ProjectState`` instance: reloading the same project shouldn't re-warn
# either, since the deployment-level cause (DocTR missing, context keys
# unwired) hasn't changed.
_ocr_unavailable_warned_projects: set[str] = set()

router = APIRouter(
    prefix="/api/projects/{project_id}/pages",
    tags=["pages"],
    dependencies=[Depends(bind_page_labeling_lease), Depends(guard_review_write)],
)


# ── Wire shapes — spec §01-data-models.md §2 ─────────────────────────


class PageHistoryInfo(BaseModel):
    """Undo/redo availability derived from the page aggregate's provenance.

    Spec: ``docs/specs/2026-06-12-event-store-undo.md`` §"API surface" —
    folded into ``PagePayload`` so every mutation's invalidation refreshes
    button state with no extra round-trip.
    """

    undo_available: bool = False
    redo_available: bool = False
    cursor: int = -1
    depth: int = 50


class PageKindProposalView(BaseModel):
    """One page's latest page-kind proposal — spec pdomain-ocr-synth's
    docs/specs/2026-09-17-page-kind-review-design.md "The page payload
    carries the latest proposal".
    """

    proposal_id: str
    run_id: str
    kind: PageKind
    confidence: float | None
    # Open-ended: shape varies per classifier version — mirrors
    # ``RegionProposalListItem.evidence`` in ``api/regions.py``, equally
    # open-ended for the same reason.
    evidence: dict[str, Any]


class PageLoadError(BaseModel):
    """Marks a genuine loader failure for this page GET — issue
    2026-08-08-get-page-hides-ocr-failures.

    ``get_page`` auto-triggers ``ensure_page_model`` (B1) when no
    page_record is cached yet.  A failure there used to degrade silently to
    an empty page_record, indistinguishable from a page that legitimately
    has no OCR text.  ``PagePayload.page_load_error`` is that distinction:
    non-``None`` only when the loader itself raised, never when OCR ran and
    found nothing.  Shaped like ``ApiError`` (``error`` tag + human-readable
    ``message``) but scoped to one page rather than the whole request.
    """

    error: str
    message: str


class ImageDrift(BaseModel):
    """Marks that this page's on-disk source image changed since it was
    OCR'd — issue 2026-07-21-image-drift-banner-hard-off.

    Shaped like ``PageLoadError`` (an ``error`` tag plus a human-readable
    ``message``) for the same reason: a typed model that can say something
    useful, not a bare boolean. ``PagePayload.image_drift`` is ``None`` both
    when the image is unchanged and when drift can't be determined (no
    recorded OCR-time digest yet, or the file can't be read) — see
    ``_image_drift_for_page`` for the detection strategy and why an
    inconclusive read reports no drift rather than a false alarm.
    """

    error: str
    message: str


class PagePayload(BaseModel):
    """Full per-page payload — spec §5.3 / §1 ``PagePayload``.

    ``page_text_ocr`` and ``page_text_gt`` are pre-built plaintext strings
    assembled from the page's OCR / GT words, joined verbatim with no
    normalization applied. Text normalization is not offered — see
    ``docs/architecture/18-text-normalization.md``. The envelope itself is
    never modified.
    """

    project_id: str
    page_index: int
    page_record: PageRecord | None = None
    line_matches: list[LineMatch] = Field(default_factory=list)
    selection: Selection = Field(default_factory=Selection)
    encoded_dims: EncodedDims | None = None
    line_filter: LineFilter = LineFilter.ALL
    image_url: str | None = None
    generation: int = 0
    # Plaintext representations — spec §1 ``PagePayload``.
    page_text_ocr: str | None = None
    page_text_gt: str | None = None
    # Undo/redo cursor state — spec 2026-06-12-event-store-undo §"API surface".
    # ``None`` when no event store / page aggregate is wired (test envs).
    history: PageHistoryInfo | None = None
    regions: list[RegionView] = Field(default_factory=list)
    proposals: list[RegionProposalView] = Field(default_factory=list)
    # Confirmed page kind — spec pdomain-ocr-synth's docs/specs/2026-09-07-
    # region-provenance-and-persistence-design.md "Page kind needs a marker,
    # not a decision log". Typed as the real ``PageKind`` union (not
    # ``str | None``) so the generated TypeScript client gets the actual
    # vocabulary, mirroring ``ConfirmPageKindRequest.kind``. ``None`` until
    # the confirm route's human action sets it; ``propose_page_kinds`` (a
    # machine job) never touches ``Page.page_kind``.
    page_kind: PageKind | None = None
    # Whether a person has reviewed this page's kind — read from
    # ``PageKindReviewedStore``, independent of ``page_kind`` itself (a
    # page can carry a machine-unset ``page_kind`` and still be unreviewed).
    page_kind_reviewed: bool = False
    # The classifier's latest claim about this page's kind, read best-effort
    # from ``PageKindProposalLog`` the same way ``page_kind_reviewed`` reads
    # ``PageKindReviewedStore`` — a failed read logs and leaves this ``None``
    # rather than failing the page. ``None`` when no run has proposed a kind
    # for this page yet.
    page_kind_proposal: PageKindProposalView | None = None
    # Loader-failure marker — ``None`` when the page loaded normally,
    # including when it legitimately has no OCR text. Stamped by
    # ``get_page`` when the *synchronous* lane check (loader build, or a
    # labeled/cached-lane read) raises; ``_page_payload`` itself never sets
    # this. See ``PageLoadError``.
    #
    # Relationship to ``page_load_job_id`` below (docs/specs/2026-08-08-
    # page-load-progress-design.md "Move page loading onto the job system"):
    # a genuine OCR failure — as opposed to a synchronous lane-check failure
    # — happens inside the ``load_page`` job this GET submits on a store
    # miss, off this synchronous path entirely. That failure never sets
    # ``page_load_error``; it reaches the client as the job's terminal
    # ``error`` event on the stream the SPA subscribes to via
    # ``page_load_job_id`` (``GET /api/jobs/{job_id}/events``). The two
    # fields are mutually exclusive on one response: this GET either
    # returns a page (hit or synchronous-failure, ``page_load_job_id is
    # None``) or hands off to a job (``page_load_error is None``,
    # ``page_load_job_id`` set). See
    # ``core.jobs.handlers.load_page`` for the full failure-channel
    # writeup.
    page_load_error: PageLoadError | None = None
    # Set only when this GET found neither an in-memory page nor a labeled-
    # store hit, and either submitted a ``load_page`` job or found one
    # already in flight for this page (``ProjectState.claim_load_page_job``
    # — concurrent fetches of the same cold page share one job rather than
    # each submitting their own). The SPA subscribes to
    # ``GET /api/jobs/{job_id}/events`` for named stage progress and the
    # terminal outcome. A subsequent GET for the same page re-checks
    # in-memory/store state fresh; once the in-flight job reaches a
    # terminal state (including error or cancelled) it no longer counts as
    # pending, so a failed load gets a fresh job on the next fetch rather
    # than blocking forever — matching ``ensure_page_model``'s existing
    # retry contract.
    page_load_job_id: str | None = None
    # Source-image drift marker — ``None`` when the on-disk image still
    # matches what this page was OCR'd from, or when that can't be
    # determined. Stamped by ``_page_payload`` itself (unlike
    # ``page_load_error``, which only ``get_page`` sets) since every
    # mutation endpoint that reuses ``_page_payload`` should reflect current
    # drift state. See ``ImageDrift`` / ``_image_drift_for_page``.
    image_drift: ImageDrift | None = None
    layout_hints: list[LayoutTextHint] = Field(default_factory=list)
    layout_warnings: list[str] = Field(default_factory=list)
    extra: dict[str, Any] = Field(default_factory=dict)


class SavePageRequest(BaseModel):
    """Body for ``POST .../save`` — spec §5.3."""

    generation: int | None = None


class SavePageResponse(BaseModel):
    """Response for ``POST .../save`` — spec §5.3."""

    project_id: str
    page_index: int
    saved: bool = True
    warnings: list[str] = Field(default_factory=list)
    """Non-fatal advisory messages.  Currently: ``glyph_review_incomplete``
    when ``AppConfig.glyph_review_required=True`` and some words on the
    page have ``glyph_annotations is None`` (spec §4, issue #270).
    Save always proceeds — these are warnings, not errors."""


class SaveFailure(BaseModel):
    """Error detail for failed save operations — spec §5.3."""

    page_index: int
    error: str


class SaveProjectResponse(BaseModel):
    """Response for ``POST .../save-all`` → ``202 {job_id}`` — spec §5.3."""

    job_id: str
    failures: list[SaveFailure] = Field(default_factory=list)
    skipped_pages: int = 0
    skipped_indices: list[int] = Field(default_factory=list)


class ReloadOCRRequest(BaseModel):
    """Body for ``POST .../reload-ocr`` — spec §5.3.

    ``use_edited_image`` (Lane A / Task A4): when ``True`` the handler re-runs
    OCR against the persisted post-erase edited page image (the blob written by
    the erase-pixels route) instead of the pristine on-disk source file. This
    is the SPA equivalent of legacy "Reload OCR (Edited)".
    """

    force: bool = False
    use_edited_image: bool = False
    engine: Literal["local_doctr", "tesseract"] | None = None


class ReloadOCRResponse(BaseModel):
    """Response for ``POST .../reload-ocr`` → 202 Accepted — spec §5.3."""

    job_id: str


class RematchGtRequest(BaseModel):
    """Body for ``POST .../rematch-gt`` — spec §5.3."""

    pass


def _normalize_page_kind_input(value: object) -> object:
    """Canonicalize a page-kind label before ``PageKind`` coercion.

    ``normalize_page_kind`` lowercases, folds underscores and hyphens to
    spaces, and collapses whitespace, so ``"chapter_opening"`` — the spelling a
    client would echo back from a proposal's ``evidence.page_class`` — resolves
    to ``PageKind.CHAPTER_OPENING``. It canonicalizes spelling *inside*
    ``PageKind``'s own vocabulary and raises ``ValueError`` for anything
    outside it; it is not a ``PageClass``-to-``PageKind`` merge, which the spec
    forbids. Non-strings pass through untouched for pydantic to reject.
    """
    if isinstance(value, str):
        return normalize_page_kind(value)
    return value


class ConfirmPageKindRequest(BaseModel):
    """Body for ``POST .../page-kind`` — the human's confirmed page kind.

    ``kind`` is the enum, not a bare string: pydantic rejects an unknown kind
    before the route runs (the app's validation handler renders that as
    ``400 validation_error``), and the generated TypeScript client gets a union
    of the real kinds instead of ``string``. Mirrors the enum-typed ``role`` on
    the region routes.
    """

    kind: Annotated[PageKind, BeforeValidator(_normalize_page_kind_input)]
    note: str | None = None


class RotatePageRequest(BaseModel):
    """Body for ``POST .../rotate`` — spec §19 (M9.1).

    ``degrees`` must be one of ``-90``, ``90``, ``180``.
    ``manual`` distinguishes user-initiated (``True``) from
    auto-rotate (``False``) for ``rotation_source`` tracking.
    """

    degrees: int
    manual: bool = True


class RotatePageResponse(BaseModel):
    """Response for ``POST .../rotate`` → ``202 Accepted`` — spec §19 (M9.1)."""

    job_id: str


class UpdateSelectionRequest(BaseModel):
    """Body for ``POST .../selection`` — spec-23-E §10.

    ``mode`` chooses the set operation applied to ``pstate.selection``:

    - ``replace`` — drop the current selection and adopt ``selection``.
    - ``remove`` — subtract ``selection`` from the current selection.
    - ``toggle`` — symmetric-difference: items present in both clear,
      items in exactly one are kept.

    ``selection`` is the canonical ``Selection`` wire shape from spec
    §01-data-models — ``selection_mode`` + ``selected_paragraphs`` +
    ``selected_lines`` + ``selected_words`` (as ``(line, word)`` pairs).
    """

    mode: SelectionMode
    selection: Selection


class ErasePixelsRequest(BaseModel):
    """Body for ``POST .../erase-pixels`` (page- and word-scoped variants).

    ``shape`` controls how the fill is applied within the bbox:

    - ``"rect"`` (default): solid rectangle fill, matching the original
      legacy-labeler behaviour
      (``pd_ocr_labeler/state/page_state.py:1802``).
    - ``"circle"``: filled ellipse inscribed within the bbox, drawn via
      ``cv2.ellipse`` with a numpy mask.  Use this for brush ops so that
      the corners of the bounding square are **not** erased — only the
      circular region the user actually painted.

    Defined here (rather than in ``api/words.py``) because both the
    page-scoped ``POST .../pages/{page_index}/erase-pixels`` route (this
    module) and the word-scoped
    ``POST .../words/{li}/{wi}/erase-pixels`` route (``api/words.py``) need
    it, and ``api/words.py`` already imports from this module — the reverse
    import would be circular.
    """

    bbox: BBox
    fill_value: int = 255
    shape: Literal["rect", "circle"] = "rect"


# ── Helpers ──────────────────────────────────────────────────────────


def _project_not_found(project_id: str) -> JSONResponse:
    return JSONResponse(
        status_code=404,
        content=ApiError(
            error="project_not_found",
            message=f"project not found: {project_id}",
        ).model_dump(),
    )


def _page_not_found(page_index: int) -> JSONResponse:
    return JSONResponse(
        status_code=404,
        content=ApiError(
            error="page_not_found",
            message=f"page not found: {page_index}",
        ).model_dump(),
    )


def _not_implemented(message: str) -> JSONResponse:
    return JSONResponse(
        status_code=501,
        content=ApiError(
            error="not_implemented",
            message=message,
        ).model_dump(),
    )


def _check_project_and_page(
    project_id: str,
    page_index: int,
    project_state: ProjectState,
) -> JSONResponse | None:
    """Return an error response if the project/page isn't valid, else None."""
    project = project_state.loaded_project
    if project is None or project.project_id != project_id:
        return _project_not_found(project_id)
    if page_index < 0 or page_index >= project.total_pages:
        return _page_not_found(page_index)
    return None


def _load_page_job_is_pending(runner: JobRunner, job_id: str) -> bool:
    """Whether ``job_id`` is a still-queued-or-running ``load_page`` job.

    The predicate ``ProjectState.claim_load_page_job`` uses to decide
    whether a recorded job id still blocks a new submission for the same
    page. A missing job (evicted, or a test double that never registered
    it) or one that already reached a terminal state — complete, error, or
    cancelled — is not pending: a failed or cancelled load must not
    permanently block every later fetch of the same page.
    """
    job = runner.get_job(job_id)
    return job is not None and job.status in (JobStatus.QUEUED, JobStatus.RUNNING)


def _page_not_loaded(page_index: int) -> JSONResponse:
    """400 envelope used by mutation handlers when ``PageState`` is empty.

    Moved here (spec-23-C2 / P1-CANVAS-ERASE) from ``api/words.py`` so the
    page-scoped ``POST .../pages/{page_index}/erase-pixels`` route and the
    word-scoped ``POST .../words/{li}/{wi}/erase-pixels`` route
    (``api/words.py``, which imports this back) return byte-identical
    ``page_not_loaded`` envelopes. Callers should ``GET /pages/{idx}`` (or
    run OCR) first — the mutation handlers all resolve their target through
    ``PageState.page_record.payload``; without a populated payload they have
    nothing to mutate.
    """
    return JSONResponse(
        status_code=400,
        content=ApiError(
            error="page_not_loaded",
            message=(f"page {page_index} has no in-memory page record; load or run OCR first"),
        ).model_dump(),
    )


def _mutation_failed(message: str) -> JSONResponse:
    """400 envelope used when a pdomain-book-tools mutation returns ``False``.

    pdomain-book-tools methods like ``Page.rebox_word``, ``Line.merge_word_left``,
    etc. return ``True``/``False`` rather than raising. The False return
    means the call was rejected (out-of-range index, invalid rect, no
    image to erase, etc.); spec §9 requires we surface that rather than
    silently no-op. ``mutation_failed`` is distinct from ``word_not_found``
    so the SPA can differentiate "couldn't find target" from "target
    found but mutation refused".
    """
    return JSONResponse(
        status_code=400,
        content=ApiError(error="mutation_failed", message=message).model_dump(),
    )


def _store_persist_failed_response(*, page_id: UUID | None, detail: str = "") -> JSONResponse:
    """503 when a store-backed mutation could not durably persist (Wave 0.5)."""
    message = "edit applied in memory but failed to persist to the event store"
    if page_id is not None:
        message = f"{message} (page_id={page_id})"
    if detail:
        message = f"{message}: {detail}"
    return JSONResponse(
        status_code=503,
        content=ApiError(
            error="store_persist_failed",
            message=message,
        ).model_dump(),
    )


def _bbox_to_coords(bbox: BBox) -> tuple[int, int, int, int]:
    """Convert ``BBox(x, y, width, height)`` → ``(x1, y1, x2, y2)``.

    Spec wire-shape (``docs/architecture/01-data-models.md §1``):
    width/height are positive integers, so x2 = x + width and
    y2 = y + height are well-defined.
    """
    return bbox.x, bbox.y, bbox.x + bbox.width, bbox.y + bbox.height


def _refuse_unstored_page(pstate: PageState, store: LabelerPageStore | None) -> None:
    """503 for a write to a page the store has no id for: it could not survive."""
    if store is not None and pstate.page_id is None:
        raise HTTPException(
            status_code=503,
            detail=f"page {pstate.page_index + 1} is not saved in the event store; reload or re-OCR it",
        )


def _save_to_store_best_effort(
    *,
    pstate: PageState,
    store: LabelerPageStore | None,
    changes: list[dict[str, Any]],
) -> bool:
    """Persist a page-mutation event to the store.

    Persists the edited page *content* (so the edit survives a fresh-store
    reload — the #1 audit finding) when the resolved page exposes ``to_dict``;
    otherwise falls back to recording only the changelog entry. The page
    content must be re-serialized, not just diffed, or a fresh store would
    replay the original OCR content and silently drop the edit.

    Returns
    -------
    bool
        ``True`` when the write succeeded, or when there is intentionally no
        store / no ``page_id`` (tests and pre-registration). ``False`` when
        ``store`` and ``page_id`` were present but the write failed — callers
        must surface that (Wave 0.5 / P1-MUTATION-200: no silent HTTP 200).
    """
    if store is None:
        return True
    _refuse_unstored_page(pstate, store)
    assert pstate.page_id is not None
    review = current_review_write()
    kind = "review"
    if changes:
        raw_kind = changes[0].get("type")
        if isinstance(raw_kind, str) and raw_kind:
            kind = raw_kind
    try:
        page = _resolve_page_object_for_pages(pstate)
        if page is not None and callable(getattr(page, "to_dict", None)):
            save_page_content_to_store(
                page_id=pstate.page_id,
                page=page,
                store=store,
                changes=changes,
                labeler_sidecars=pstate,
                review=review,
                page_index=pstate.page_index,
                kind=kind,
            )
        else:
            save_page_to_store(
                page_id=pstate.page_id,
                changes=changes,
                store=store,
                review=review,
                page_index=pstate.page_index,
                kind=kind,
            )
        return True
    except ProvenanceIsolationError:
        restore_saved_page_after_isolation(store, pstate)
        raise
    except Exception as exc:  # pragma: no cover - defensive
        log.warning("_save_to_store_best_effort: failed page_id=%s: %s", pstate.page_id, exc)
        return False


def _persist_edited_image_blob(
    *,
    pstate: PageState,
    store: LabelerPageStore | None,
    image: Any,  # numpy ndarray (cv2 BGR)
) -> None:
    """Encode the post-erase page image to PNG and store it as a blob.

    Lane A / Task A4. Records the resulting content hash on
    ``pstate.edited_image_blob`` so the ``reload_ocr`` handler can re-OCR the
    erased image when the SPA requests "Reload OCR (Edited)". Best-effort: a
    failure here must not turn a successful in-memory erase into a 500.

    No-op when no store is wired or no ``page_id`` is registered.
    """
    if store is None or pstate.page_id is None or image is None:
        return
    try:
        import cv2

        ok, buf = cv2.imencode(".png", image)
        if not ok:
            log.warning("_persist_edited_image_blob: cv2.imencode failed")
            return
        blob_hash = store.blobs.write(buf.tobytes())
        pstate.edited_image_blob = blob_hash
    except Exception as exc:  # pragma: no cover - best-effort persistence
        log.warning("_persist_edited_image_blob: failed page_id=%s: %s", pstate.page_id, exc)


def _erase_pixels_on_page_image(
    *,
    page: Page,
    pstate: PageState,
    store: LabelerPageStore | None,
    body: ErasePixelsRequest,
    line_index: int | None = None,
    word_index: int | None = None,
) -> JSONResponse | None:
    """Erase ``body.bbox`` from ``page``'s in-memory image and persist the edit.

    Shared by the page-scoped ``POST .../pages/{page_index}/erase-pixels``
    route (this module) and the word-scoped
    ``POST .../words/{li}/{wi}/erase-pixels`` route (``api/words.py``) —
    P1-CANVAS-ERASE — so the two entry points cannot drift: same page lock
    (held by the caller), same bbox clamping, same
    ``finalize_page_structure`` call, same post-erase image-blob persistence
    (Lane A / Task A4 — "Reload OCR (Edited)"), same event-store write, and
    the same failure envelopes. Mirrors the legacy labeler's inline
    implementation at ``pd_ocr_labeler/state/page_state.py:1802``.

    ``line_index``/``word_index`` are optional: the word route passes them so
    the changelog entry keeps recording which word anchored the erase for
    selection feedback; the page route (no word to anchor to) omits them.

    Returns an error ``JSONResponse`` on any failure (unavailable image,
    empty clamped rectangle, failed in-place assignment, failed store
    persist). Returns ``None`` on success — the caller still owns building
    and returning the refreshed ``PagePayload`` response.
    """
    image = getattr(page, "cv2_numpy_page_image", None)
    shape = getattr(image, "shape", None)
    if image is None or shape is None or len(shape) < 2:
        return _mutation_failed("erase_pixels: page image unavailable (cv2_numpy_page_image)")

    try:
        height = int(shape[0])
        width = int(shape[1])
    except Exception:
        return _mutation_failed("erase_pixels: invalid page image shape")

    if width <= 0 or height <= 0:
        return _mutation_failed("erase_pixels: empty page image")

    x1, y1, x2, y2 = _bbox_to_coords(body.bbox)
    left = max(0, min(width, round(min(x1, x2))))
    right = max(0, min(width, round(max(x1, x2))))
    top = max(0, min(height, round(min(y1, y2))))
    bottom = max(0, min(height, round(max(y1, y2))))

    if right <= left or bottom <= top:
        return _mutation_failed(
            f"erase_pixels: rectangle out of bounds or empty after clamp ({left}, {top}, {right}, {bottom})"
        )

    clamped_fill = max(0, min(255, int(body.fill_value)))
    try:
        if body.shape == "circle":
            import cv2
            import numpy as _np

            cx = (left + right) // 2
            cy = (top + bottom) // 2
            rx = max(1, (right - left) // 2)
            ry = max(1, (bottom - top) // 2)
            # Build a 2-D boolean mask the same height x width as the image.
            # We draw with a fixed sentinel value (255) so the mask is
            # independent of ``clamped_fill`` — avoids false-positive
            # matches when ``clamped_fill == 0`` would collide with the
            # zero-initialised mask background.
            ellipse_mask = _np.zeros(image.shape[:2], dtype=_np.uint8)
            cv2.ellipse(ellipse_mask, (cx, cy), (rx, ry), 0, 0, 360, 255, -1)
            image[ellipse_mask != 0] = clamped_fill
        else:
            image[top:bottom, left:right] = clamped_fill
    except Exception as exc:
        log.exception("erase_pixels: in-place assignment failed: %s", exc)
        return _mutation_failed(f"erase_pixels: in-place assignment failed: {exc}")

    # Mirror legacy: reset derived bbox/image caches.
    finalize = getattr(page, "finalize_page_structure", None)
    if callable(finalize):
        finalize()
    pstate.generation += 1
    # Persist the post-erase image as a blob so "Reload OCR (Edited)" can
    # re-OCR the erased pixels (Lane A / Task A4).
    _persist_edited_image_blob(pstate=pstate, store=store, image=image)

    change: dict[str, Any] = {"type": "erase_pixels", "bbox": [x1, y1, x2, y2]}
    if line_index is not None:
        change["line"] = line_index
    if word_index is not None:
        change["word"] = word_index

    if not _save_to_store_best_effort(pstate=pstate, store=store, changes=[change]):
        return _store_persist_failed_response(page_id=pstate.page_id)

    return None


def _build_page_loader_from_context(
    runner: JobRunner,
    project_state: ProjectState,
    settings: Settings,
) -> PageLoader:
    """Build a ``PageLoader`` from ``runner.context`` — on-demand production path.

    Priority (mirrors
    ``core/jobs/handlers/reload_ocr.py::_get_page_loader`` lines 112-155):

    1. If ``runner.context["page_loader"]`` is already set (test injection
       or explicit wiring), return it directly.
    2. Otherwise, build a ``LocalDoctrPageLoader`` from the production
       context keys ``predictor_cache`` / ``ocr_config_carrier`` /
       ``settings`` that ``bootstrap.py`` wires at startup.

    Raises ``RuntimeError`` when the project hasn't been loaded yet (the
    caller is responsible for checking project state first).

    Spec authority: ``docs/plan-to-usable.md`` blockers B1 + B3.
    """
    # Fast path: explicit injection (tests + future route-layer wiring).
    loader = runner.context.get("page_loader")
    if loader is not None:
        return loader  # type: ignore[return-value]

    # Production path: build LocalDoctrPageLoader on-demand.
    if project_state.loaded_project is None:
        raise RuntimeError("_build_page_loader_from_context: no project loaded")

    from ..adapters.ocr.page_loader_factory import build_page_loader

    ctx: dict[str, Any] = runner.context
    return build_page_loader(
        project=project_state.loaded_project,
        settings=settings,
        context=ctx,
        store=ctx.get("page_store"),  # LabelerPageStore | None
        image_path_resolver=project_state.labeling_image_path,
    )


# ── Adjacent-page prefetch — GAP-2 ───────────────────────────────────


def _prefetch_adjacent_pages(
    project_state: ProjectState,
    runner: JobRunner,
    settings: Settings,
    current_index: int,
) -> None:
    """Silently preload ``current_index+1`` and ``current_index+2``.

    Fired as a ``BackgroundTasks`` task from ``GET /pages/{idx}`` when
    ``settings.no_prefetch`` is ``False`` (the default).  Any failure
    (project gone, page out of range, loader unavailable, OCR error) is
    swallowed with a DEBUG log so prefetch can never propagate an
    exception back to the main request.

    Spec authority: GAP-2 (adjacent-page prefetch gate on
    ``Settings.no_prefetch``).  The gate name ``no_prefetch`` already
    existed in ``Settings`` for the startup model-prefetch step; this
    reuses it so operators can suppress *both* prefetch behaviours with
    one env var (``PDLABELER_NO_PREFETCH=true``).
    """
    project = project_state.loaded_project
    if project is None:
        return
    total = project.total_pages
    try:
        loader = _build_page_loader_from_context(runner, project_state, settings)
    except Exception as exc:
        log.debug("prefetch: loader unavailable at index %d: %s", current_index, exc)
        return
    for offset in (1, 2):
        target = current_index + offset
        if target >= total:
            break
        # Skip pages already in memory to avoid re-acquiring the lock
        # for a no-op.  The double-checked-locking inside
        # ``ensure_page_model`` handles the TOCTOU race; this check is
        # only a cheap fast-exit so we don't re-import the loader for
        # already-cached pages.
        existing = project_state.get_page_state(target)
        if existing is not None and existing.page_record is not None:
            log.debug("prefetch: page %d already cached, skipping", target)
            continue
        try:
            broker = job_change_broker(runner)
            if broker is None:
                ensure_page_model(project_state, target, loader=loader)
            else:
                _prefetch_with_publication(project_state, runner, loader, target, expected_project=project)
            log.debug("prefetch: page %d loaded (offset +%d)", target, offset)
        except PagePublishError:
            log.warning("prefetch: page %d was not loaded", target, exc_info=True)
        except Exception as exc:  # pragma: no cover - defensive
            log.debug("prefetch: page %d failed (offset +%d): %s", target, offset, exc)


def _prefetch_with_publication(
    state: ProjectState, runner: JobRunner, loader: PageLoader, page_index: int, *, expected_project: Project
) -> None:
    from ..core.jobs.handlers.reload_ocr import (
        _finalize_reocr_outcome,
        _prior_confirmed_page_kind,
    )

    broker = job_change_broker(runner)
    if broker is None:
        return
    with broker.lock, state.mutation_lock:
        if state.loaded_project is not expected_project:
            return
    kind = _prior_confirmed_page_kind(state, page_index)
    store = runner.context.get("page_store")
    store = store if isinstance(store, LabelerPageStore) else None
    start = snapshot_page(state, expected_project, page_index, store)
    lease = state.open_labeling_page(page_index)
    try:
        with state.bind_labeling_page(page_index, lease):
            outcome = loader.load_labeled(page_index) or loader.load_cached(page_index)
            if outcome is None:
                outcome = loader.run_ocr(page_index)
        with broker.lock, state.get_page_lock(page_index), state.mutation_lock:
            if state.loaded_project is not expected_project:
                return
            _ = _finalize_reocr_outcome(
                state,
                page_index,
                outcome,
                page_kind_sent=kind,
                page_store=store,
                expected_project_id=expected_project.project_id,
                change_broker=broker,
                hydrate_sidecars=True,
                commit_if=start.still_unfilled,
            )
    finally:
        if lease is not None:
            lease.close()


# ── Provenance summary — GAP-1 ───────────────────────────────────────


def _build_provenance_summary(
    page_record: Any,
) -> str | None:
    """STUB: replaced by ops build_provenance_summary in M6."""
    return None


# ── Undo/redo history info — spec 2026-06-12-event-store-undo (H-B) ──


def _build_history_info(
    store: LabelerPageStore,
    page_id: Any,
    *,
    depth: int,
) -> PageHistoryInfo | None:
    """Derive ``PageHistoryInfo`` for *page_id* from its provenance graph.

    Returns ``None`` on any failure (missing aggregate, no provenance) so the
    payload degrades gracefully — ``history=None`` means "no history surface",
    the frontend keeps both buttons disabled.
    """
    from ..core.page_history import derive_history
    from ..core.page_lineage import history_offers, lineage_of

    try:
        agg = store.get_page(page_id)
    except Exception:  # pragma: no cover - defensive (aggregate missing)
        log.debug("_build_history_info: aggregate load failed for page_id=%s", page_id)
        return None
    graph = agg.record.provenance
    if graph is None:
        return None
    state = derive_history(graph, depth=depth)
    undo_available, redo_available = history_offers(
        undo_available=state.undo_available,
        redo_available=state.redo_available,
        cursor=state.cursor,
        chain_length=len(state.chain),
        lineage=lineage_of(agg),
    )
    return PageHistoryInfo(
        undo_available=undo_available,
        redo_available=redo_available,
        cursor=state.cursor,
        depth=depth,
    )


def _resolve_undo_depth(settings: Settings) -> int:
    """Undo-depth bound from settings (``PDLABELER_UNDO_DEPTH``).

    Tolerates settings stand-ins without the field (older test doubles pass
    ``object()``); slice H-D adds the real ``Settings.undo_depth`` field.
    """
    from ..core.page_history import DEFAULT_UNDO_DEPTH

    depth = getattr(settings, "undo_depth", DEFAULT_UNDO_DEPTH)
    return depth if isinstance(depth, int) and depth > 0 else DEFAULT_UNDO_DEPTH


# ── Payload assembly helpers — spec-23-A (issue #306) ─────────────────


def _read_source_dims(image_path: Path) -> tuple[int, int] | None:
    """Return ``(src_width, src_height)`` for ``image_path`` or ``None``.

    Uses ``PIL.Image.open`` lazily; missing-file / unreadable-bytes
    fall through to ``None`` so ``_page_payload`` can still respond
    with a degraded-but-useful payload (the image route serves the
    bytes when called).
    """
    try:
        from PIL import Image  # lazy — PIL ships with pdomain-book-tools deps.

        with Image.open(image_path) as img:
            return int(img.size[0]), int(img.size[1])
    except Exception as exc:  # pragma: no cover - defensive
        log.debug("failed to read image dims for %s: %s", image_path, exc)
        return None


def _build_image_url(
    project_id: str,
    page_index: int,
    encoded_dims: EncodedDims | None,
) -> str:
    """Return the relative image-route URL for this page.

    Shape (spec §3): ``/api/projects/{id}/pages/{idx}/image?w={display_width}``.

    When ``encoded_dims is None`` (image unreadable at GET time), the
    ``?w=`` query param is omitted — the frontend can still hit the
    route and the image-cache layer is allowed to choose a default
    width.  This keeps the URL valid in the degraded path.
    """
    base = f"/api/projects/{project_id}/pages/{page_index}/image"
    if encoded_dims is None:
        return base
    return f"{base}?w={encoded_dims.display_width}"


def _render_plaintext(
    line_matches: list[LineMatch],
    *,
    source: str,
) -> str:
    """Join per-line text into a single plaintext string.

    ``source="ocr"`` uses ``LineMatch.ocr_line_text``;
    ``source="gt"`` uses ``LineMatch.ground_truth_line_text``.  Lines
    are joined with ``"\\n"`` — matches legacy plaintext rendering
    in ``pd-ocr-labeler/operations/.../page_text.py`` (one line per
    OCR line, no trailing newline).

    Text is returned verbatim — no normalization is applied. Text
    normalization is not offered (see
    ``docs/architecture/18-text-normalization.md``).
    """
    if source == "ocr":
        lines = [lm.ocr_line_text for lm in line_matches]
    elif source == "gt":
        lines = [lm.ground_truth_line_text for lm in line_matches]
    else:  # pragma: no cover - defensive
        raise ValueError(f"unknown source: {source!r}")

    return "\n".join(lines)


def _assemble_page_payload(
    *,
    project_id: str,
    page_index: int,
    page_id: Any,
    store: LabelerPageStore,
    image_url: str,
    dims: tuple[int, int] | None,
) -> OpsPagePayload:
    """Load PageAggregate from store; assemble ops PagePayload.

    Stamps ``provenance_summary`` via ``build_provenance_summary`` from ops.
    Stamps ``extensions["labeler"]`` if not already set.
    """
    import json as _json

    from pdomain_ops.pages import get_extension, set_extension

    agg = store.get_page(page_id)
    record = agg.record

    # Ensure labeler extension exists
    if get_extension(record, "labeler", LabelerPageExtension) is None:
        set_extension(
            record,
            "labeler",
            LabelerPageExtension(
                page_number=page_index + 1,
                page_source="ocr",
            ),
        )

    # Stamp provenance summary if graph is present
    if record.provenance is not None:
        summary = ops_build_provenance_summary(record.provenance)
        if summary:
            record = record.model_copy(update={"provenance_summary": summary})

    # Load Page content from blob store
    content: dict[str, Any] = {}
    if record.provenance is not None:
        head = record.provenance.nodes.get(record.provenance.head_id)
        if head is not None and head.blob_refs:
            try:
                page_json_bytes = store.blobs.read(head.blob_refs[0])
                content = _json.loads(page_json_bytes.decode("utf-8"))
            except Exception:  # pragma: no cover - defensive
                log.debug("_assemble_page_payload: blob read failed for page_id=%s", page_id)

    return OpsPagePayload(
        page_id=page_id,
        page_index=page_index,
        record=record,
        content=content,
        image_url=image_url,
        dims=dims,
    )


def _page_head_node(*, page_store: LabelerPageStore | None, page_id: UUID | None) -> ProvenanceNode | None:
    """Best-effort read of a page's current provenance head node.

    Shared by ``_image_digest_for_page`` (the recorded image digest, index 1
    of ``blob_refs``) and ``_image_drift_for_page`` (whether this
    generation's OCR ran against edited bytes, ``extra["image_is_edited"]``)
    so both read the same head via one aggregate fetch and one failure path.

    A page must always render even when this can't be read (a missing
    aggregate, an event-store hiccup) — spec §"Facet digests are computed,
    never declared" doesn't require the read to succeed, only that a change
    is caught when it can be. The failure is logged at WARNING, not silenced:
    at DEBUG it would be invisible in production, where this runs.
    """
    if page_store is None or page_id is None:
        return None
    try:
        agg_record = page_store.get_page(page_id).record
    except Exception:
        log.warning("_page_payload: image-digest read failed for page_id=%s", page_id, exc_info=True)
        return None
    return agg_record.provenance.head if agg_record.provenance else None


def _image_digest_for_page(*, page_store: LabelerPageStore | None, page_id: UUID | None) -> str | None:
    """Best-effort image-provenance digest for a page's current head.

    Reads ``ProvenanceNode.blob_refs[1]`` off the aggregate's head node — index
    0 is the page-content JSON, index 1 the source image, per the convention
    ``pdomain_ops.page_aggregate`` documents. Returns ``None`` when the head
    has no index 1, so the caller omits the ``page_image`` facet rather than
    publishing a wrong one: the labeler-edit path writes
    ``blob_refs=[content_hash]`` alone, so index 0 is the page *content*, and
    standing it in for the image would make fixing a typo invalidate every
    geometry proposal on the page — the exact thing per-facet digests exist to
    prevent. An omitted facet compares unequal to a recorded one, so it reads
    as stale, never as falsely fresh.
    """
    head = _page_head_node(page_store=page_store, page_id=page_id)
    if head is None or len(head.blob_refs) < 2:
        return None
    return head.blob_refs[1]


def _image_drift_for_page(
    *,
    project_state: ProjectState,
    page_index: int,
    pstate: PageState | None,
    page_store: LabelerPageStore | None,
) -> ImageDrift | None:
    """Best-effort image-drift detector — issue
    2026-07-21-image-drift-banner-hard-off.

    Compares the page's recorded OCR-time image digest
    (``_image_digest_for_page``, ``ProvenanceNode.blob_refs[1]``) against the
    file ``project_state.labeling_image_path(page_index)`` names today. Runs
    on every page fetch, so it is deliberately cheap: ``pstate`` caches the
    source file's ``st_size`` / ``st_mtime_ns`` from the last time this
    function checked it against the *current* head digest
    (``image_drift_head_digest``), and only hashes the file (the expensive
    path) when one of those moved. A page whose digest or file can't be read
    reports no drift rather than a false alarm — the same discipline
    ``_image_digest_for_page`` itself uses. Unlike a missing digest (a
    routine "no OCR yet" state), a ``stat()``/``read_bytes()`` failure on an
    otherwise-OCR'd page's source file is logged at WARNING before returning
    ``None``: a permissions problem or a mid-read disk error must stay
    visible to an operator, not silently degrade to "no drift" forever.

    Book-labeling projects are skipped entirely
    (``project_state.has_book_labeling_session``). ``labeling_image_path``
    resolves those pages to a ``/proc/self/fd/<n>`` descriptor for a sealed,
    immutable memfd lease that ``BookLabelingSession`` opens fresh per
    request — its stat metadata changes on every call, which would report
    drift constantly rather than never. That lease also already hashes every
    pinned artifact against the book's manifest at open time and raises
    before any page-payload code runs, so a genuinely changed book-source
    file is already a request-level error on that path (a verified-source
    guarantee, not a soft banner) — this check would be redundant even if it
    could read a stable stat for that path.

    Baseline handling: the first time this function sees a page for a given
    OCR-time head digest — a fresh process, or the digest just changed
    because the page was re-OCR'd — ``pstate`` has no matching baseline yet.
    That first check hashes the file once and compares it against the
    ground-truth digest for this generation (see "edited-image passthrough"
    below), rather than blindly trusting the current stat as a fresh
    baseline: a page whose image was replaced while the server was down (or
    before this process ever looked at it) must be caught the first time
    it's fetched, not only after a *second* on-disk change. This costs one
    hash per page per process — the same order of work ``get_page`` already
    does per page fetch (OCR, dims, provenance reads) — after which the
    cheap stat comparison takes over for every later fetch of the same page.

    Edited-image passthrough (issue 2026-07-21-image-drift-banner-hard-off,
    Wave 3b follow-up): "Reload OCR (Edited)" (``ReloadOCRRequest.
    use_edited_image=True``) OCRs the persisted post-erase image, not the
    pristine on-disk source — ``local_doctr.py``'s ``run_ocr`` writes the
    edited bytes to a temp file and ``_run_ocr_on_path`` hashes *that* file
    into ``blob_refs[1]``. The untouched on-disk source can never match that
    digest, so comparing against it would report permanent drift, and the
    banner's advice (plain Reload OCR) would discard the user's edited OCR
    result.

    Detected via the durable marker ``_ingest_ocr_result`` stamps on the
    provenance node itself — ``head.extra["image_is_edited"] is True`` —
    not via ``PageState.edited_image_blob``, which is in-memory only and
    never repopulated for a ``PageState`` built fresh after a restart (the
    original version of this fix used it and didn't survive one). Reading
    the marker back off the persisted head means detection is correct on
    the very first fetch of a brand-new ``PageState``, with no dependency on
    which requests happened to touch this process before. A head with no
    ``extra`` at all — every generation written before this marker
    existed — reads as "not edited" (``dict.get`` default), i.e. behaves
    exactly like an ordinary OCR generation: harmless for a genuinely
    pristine page, but a page that WAS edited-and-reloaded under the old
    code keeps showing the same permanent false drift until it is
    edited-and-reloaded again (which stamps the marker) or freshly OCR'd
    (which naturally re-syncs the digest).

    The first check of an edited-passthrough generation re-anchors the
    ground-truth digest to the on-disk file's own hash at that moment,
    instead of the (permanently mismatching) recorded head digest —
    chosen over treating "OCR ran on edited bytes" as drift-not-applicable
    because it keeps detection alive: a genuine on-disk change *after* that
    point still diverges from the re-anchored baseline and is still caught,
    the same as an ordinary page.
    """
    if project_state.has_book_labeling_session:
        return None
    if pstate is None:
        return None
    head = _page_head_node(page_store=page_store, page_id=pstate.page_id)
    if head is None or len(head.blob_refs) < 2:
        return None
    digest = head.blob_refs[1]
    image_is_edited = bool(head.extra) and head.extra.get("image_is_edited") is True
    try:
        image_path = project_state.labeling_image_path(page_index)
        file_stat = image_path.stat()
    except (OSError, ValueError):
        # WARNING not silence: a missing file or a permissions problem on an
        # otherwise-OCR'd page is a production condition an operator needs
        # to see, the same reasoning _image_digest_for_page's own read
        # failure uses — degrading to "no drift" must not also mean
        # degrading to invisible.
        log.warning(
            "_image_drift_for_page: could not stat source image for page_index=%d — degrading to no drift",
            page_index,
            exc_info=True,
        )
        return None

    has_baseline = pstate.image_drift_head_digest == digest
    if (
        has_baseline
        and pstate.image_drift_size == file_stat.st_size
        and pstate.image_drift_mtime_ns == file_stat.st_mtime_ns
    ):
        # Cheap path: a baseline already exists for this head digest and
        # neither size nor mtime moved since — trust it without hashing.
        return None

    # No baseline yet (first check for this head digest — new process or a
    # fresh OCR generation) or the cheap stat check moved: hash once, either
    # to establish the real baseline or to confirm/deny a suspected change.
    try:
        current_digest = hashlib.sha256(image_path.read_bytes()).hexdigest()
    except OSError:
        # Same visibility reasoning as the stat() failure above: a mid-read
        # disk error must not silently vanish into "no drift" forever.
        log.warning(
            "_image_drift_for_page: could not read source image for page_index=%d — degrading to no drift",
            page_index,
            exc_info=True,
        )
        return None

    if has_baseline:
        # A baseline already exists for this generation (only the stat
        # moved) — reuse the ground truth it was anchored to rather than
        # re-deriving it, so a real drift keeps comparing against the
        # original reference instead of trivially matching itself.
        ground_truth_digest = pstate.image_drift_digest
    else:
        # New generation: edited-image passthrough (see docstring) anchors
        # to the on-disk file as it stands right now; an ordinary OCR
        # generation anchors to the recorded head digest as before.
        ground_truth_digest = current_digest if image_is_edited else digest

    # Cache the baseline regardless of the verdict — this is what lets an
    # unchanged first check, or a merely-touched file, skip hashing on the
    # next fetch. ``image_drift_digest`` (the ground truth) only changes
    # when the generation itself changes, above; here it is just written
    # back unchanged in the has_baseline case.
    pstate.image_drift_head_digest = digest
    pstate.image_drift_digest = ground_truth_digest
    pstate.image_drift_size = file_stat.st_size
    pstate.image_drift_mtime_ns = file_stat.st_mtime_ns

    if current_digest == ground_truth_digest:
        return None

    return ImageDrift(
        error="image_changed",
        message=f"The source image changed on disk after this page was OCR'd ({image_path.name}).",
    )


def _resolve_regions_and_proposals(
    *,
    page: Page,
    project_root: Path,
    page_index: int,
    page_store: LabelerPageStore | None,
    page_id: UUID | None,
    project_state: ProjectState | None = None,
) -> tuple[list[RegionView], list[RegionProposalView]]:
    """Assemble ``PagePayload.regions``/``.proposals`` for one live page.

    Confirmed regions come straight off ``page``'s block tree; proposals and
    decisions come from the project's region stores, keyed by
    ``project_root``. ``resolve_regions`` merges the three with
    ``threshold=0.0`` — the labeler shows every proposal and renders it
    visibly differently from a confirmed region; the execution engine is the
    only caller that ever passes a real threshold.

    The decision journal is read exactly once per call and indexed by
    ``(proposal_id, run_id)``. Asking ``decision_for`` per proposal re-read and
    re-parsed the whole JSONL each time, on every page load and after every
    mutating route.
    """
    image_digest = _image_digest_for_page(page_store=page_store, page_id=page_id)
    from ..core.regions.text_layout import layout_evidence_digest

    current_facet_digests = compute_page_facet_digests(
        page,
        image_digest=image_digest,
        layout_evidence_digest=(
            layout_evidence_digest(project_state, page_index) if project_state is not None else None
        ),
    )

    confirmed = confirmed_regions_from_page(page)
    proposal_log = RegionProposalLog(project_root)
    decision_log = RegionDecisionLog(project_root)
    raw_proposals: list[RegionProposal] = proposal_log.proposals_for_page(page_index)
    runs: dict[str, ProposalRun] = {run.run_id: run for run in proposal_log.runs()}
    latest_decisions = decision_log.latest_by_proposal()
    decisions = {p.proposal_id: latest_decisions.get((p.proposal_id, p.run_id)) for p in raw_proposals}
    live_decisions = {pid: d for pid, d in decisions.items() if d is not None}
    resolved = resolve_regions(
        confirmed,
        raw_proposals,
        live_decisions,
        runs,
        threshold=0.0,
        current_facet_digests=current_facet_digests,
    )
    regions = [
        RegionView(
            region_id=r.region_id,
            proposal_id=r.proposal_id,
            role=r.role,
            box=BBox(x=r.box[0], y=r.box[1], width=r.box[2] - r.box[0], height=r.box[3] - r.box[1]),
            confirmed=r.confirmed,
            confidence=r.confidence,
            member_word_signatures=list(r.member_word_signatures),
            stale=r.stale,
            layout_structure=r.layout_structure,
        )
        for r in resolved
    ]
    proposals: list[RegionProposalView] = []
    for p in raw_proposals:
        decision = decisions.get(p.proposal_id)
        proposals.append(
            RegionProposalView(
                proposal_id=p.proposal_id,
                run_id=p.run_id,
                page_index=p.page_index,
                role=p.role,
                box=BBox(x=p.box[0], y=p.box[1], width=p.box[2] - p.box[0], height=p.box[3] - p.box[1]),
                confidence=p.confidence,
                evidence=p.evidence,
                disposition=decision.disposition.value if decision is not None else None,
                decided_region_id=decision.region_id if decision is not None else None,
                carried_from_run_id=decision.carried_from_run_id if decision is not None else None,
                carried_from_proposal_id=decision.carried_from_proposal_id if decision is not None else None,
            )
        )
    return regions, proposals


def _page_payload(
    *,
    project_id: str,
    page_index: int,
    project_state: ProjectState,
    settings: Settings,
    app_config: AppConfig | None = None,
    page_store: LabelerPageStore | None = None,
) -> PagePayload:
    """Build a ``PagePayload`` from current in-memory state — spec §3.

    Keystone helper for spec-23.  Mutation endpoints in spec-23-C/D/E
    apply a state change then call ``_page_payload(...)`` to refresh
    the response shape; ``GET /pages/{idx}`` is the read-only entry
    point.

    Pre-condition (caller responsibility): ``project_state.loaded_project``
    is the project with ``project_id`` and ``page_index`` is in range.
    ``_check_project_and_page`` enforces this on the HTTP path.

    Today's behavior:

    - ``page_record``, ``line_matches`` come from
      ``PageState.page_record`` when present (a future slice will wire
      ``ensure_page_model`` with a real ``LocalDoctrPageLoader`` so a
      first-call GET runs OCR).  When no OCR has run yet they are
      ``None`` / ``[]`` — the frontend renders the image and an empty
      lines pane.
    - ``encoded_dims`` is computed from the on-disk image (PIL).
    - ``selection`` is read from ``PageState.selection`` (spec-23-E
      §10).  Defaults to empty ``Selection()`` for pages without a
      ``PageState`` yet.  ``line_filter`` defaults to ``LineFilter.ALL``
      until M3 wires per-page filter state.
    - ``generation`` echoes ``ProjectState.generation`` so SSE
      consumers can diff against a remembered value.
    - ``page_text_ocr`` / ``page_text_gt`` are rendered from
      ``line_matches`` (empty when no OCR has run).
    - ``history`` (undo/redo availability) is read from the page's event-
      store aggregate when ``page_store`` and ``pstate.page_id`` are both
      available, ``None`` otherwise (no store wired — test envs).

    Concurrency: the whole build runs under ``project_state.get_page_lock``
    (2026-09-18 fixes — see the ``with`` block below for the live-``Page``-
    sort race this closes, and the ``history`` paragraph above for the
    page-history-consistency race it also closes). The lock is
    re-entrant (``ProjectState.get_page_lock``), so mutation routes that
    already hold it when they call this helper to refresh their response
    nest safely; routes that call it unlocked (``GET /pages/{idx}``) get a
    fresh acquisition. Either way every field in the returned payload —
    word counts, ``line_matches``, and now ``history`` together — comes from
    one consistent instant, never a mix of pre- and post-mutation state.
    One exception: ``_image_drift_for_page`` opportunistically caches a
    cheap stat baseline on ``pstate`` (issue
    2026-07-21-image-drift-banner-hard-off) — a best-effort write tolerant of
    races the same way ``edited_image_blob`` and friends already are; a lost
    update there costs one extra file hash on the next call, never a wrong
    verdict.
    """
    project = project_state.loaded_project
    # Pre-condition guaranteed by _check_project_and_page on the HTTP
    # path; explicit raises here so misuse from a non-HTTP caller fails
    # loudly even under -O / -OO.
    if project is None or project.project_id != project_id:
        loaded_id = project.project_id if project is not None else None
        raise RuntimeError(
            f"_page_payload called with project_id={project_id!r} but loaded project is "
            f"{loaded_id!r} — caller contract violated"
        )
    if not (0 <= page_index < project.total_pages):
        raise RuntimeError(
            f"_page_payload called with page_index={page_index} "
            f"outside [0, {project.total_pages}) — caller contract violated"
        )

    pstate = project_state.get_page_state(page_index)

    # Holds the per-page mutation lock for the whole payload build below
    # (not just the line-matches lift) -- pdomain_book_tools.ocr.page.Page's
    # .items / .lines / .words properties all sort the page's shared
    # _items list as a side effect of every single read (Page._sort_items
    # -> list.sort()), and CPython's list.sort() briefly empties the list's
    # backing array while it runs (a defense against a hostile comparator
    # that mutates the list mid-sort). Two READERS of the same live Page
    # from two threads -- two concurrent GETs, or a GET racing a mutation
    # route's own read -- can interleave on that emptied window and
    # permanently stomp the list back to empty: whichever thread's sort
    # call restores its own (possibly already-emptied) snapshot last wins.
    # Root-caused and reported 2026-09-18 (empty-page-payload race). This
    # function touches the live page more than once (line-matches, then
    # regions/proposals below), so the lock must span the whole build, not
    # just the first touch: a caller must see either the fully-pre-mutation
    # or fully-post-mutation page for its entire response, never a page
    # that is mid-sort or only half read. The mutation routes already take
    # this same per-page lock (spec 23 Sec13) around their own read+mutate+
    # save; taking it here too makes every live-Page read serialize against
    # every other live-Page read *and* write.
    with project_state.get_page_lock(page_index):
        # Page record + line matches: lifted from the cached PageState outcome.
        # ``PageLoadOutcome.payload`` across lanes (M5b event-store adoption):
        # both the OCR lane (``run_ocr``) and the restart read lane
        # (``load_labeled``) now put a ``pdomain_book_tools.ocr.page.Page`` in
        # ``payload``. (``load_cached`` is retired and always returns None.)
        #
        # For the OCR lane (``source == PageSource.OCR``), we call
        # ``page_to_line_matches`` to lift the live ``Page`` object into
        # ``PageRecord + LineMatch[]`` (B1 fix, issue #330).
        # For labeled/cached lanes, lifting from ``UserPageEnvelope`` is a
        # future slice — until then we fall back to the envelope's
        # ``payload.page`` dict if it has a ``Page.from_dict`` path, or
        # degrade gracefully to ``page_record=None`` / ``line_matches=[]``.
        page_record: PageRecord | None = None
        line_matches: list[LineMatch] = []
        outcome = pstate.page_record if pstate is not None else None
        if outcome is not None:
            payload_obj = getattr(outcome, "payload", None)
            source = getattr(outcome, "source", None)

            if payload_obj is not None and 0 <= page_index < len(project.image_paths):
                image_path = project_state.labeling_image_path(page_index)
                page_source = PageSource(str(source)) if source else PageSource.OCR

                # Event-store adoption (M5b): OCR lane stores a live Page object
                # directly in PageLoadOutcome.payload. Detect by isinstance or
                # duck-typing (.lines attribute), then call page_to_line_matches.
                from pdomain_book_tools.ocr.page import Page as _Page

                is_page = isinstance(payload_obj, _Page) or hasattr(payload_obj, "lines")
                if is_page:
                    log.debug(
                        "_page_payload: OCR-lane Page for %s/%d — building line_matches",
                        project_id,
                        page_index,
                    )
                    _fuzz = app_config.fuzz_threshold if app_config is not None else 0.8
                    _char_bboxes_map = pstate.char_bboxes_map if pstate is not None else None
                    _glyph_ann_map = pstate.glyph_annotations_map if pstate is not None else None
                    _glyph_pred_map = pstate.glyph_predictions_map if pstate is not None else None
                    from ..core.typography_review import stable_page_id as _stable_page_id

                    _logical_page_id = (
                        str(pstate.logical_page_id)
                        if pstate is not None and pstate.logical_page_id is not None
                        else _stable_page_id(project_id=project_id, page_index=page_index)
                    )
                    _rec, _lms = page_to_line_matches(
                        payload_obj,
                        page_index,
                        image_path,
                        source=page_source,
                        fuzz_threshold=_fuzz,
                        char_bboxes_map=_char_bboxes_map if _char_bboxes_map else None,  # pyright: ignore[reportArgumentType]
                        glyph_annotations_map=_glyph_ann_map if _glyph_ann_map else None,
                        glyph_predictions_map=_glyph_pred_map if _glyph_pred_map else None,
                        project_id=project_id,
                        stable_page_id=_logical_page_id,
                    )
                    if _lms or _rec is not None:
                        page_record = _rec
                        line_matches = _lms
                else:
                    log.warning(
                        "_page_payload: payload type %s has no .lines for %s/%d — degrading",
                        type(payload_obj).__name__,
                        project_id,
                        page_index,
                    )
                    # Degraded path: no Page available yet (fresh server before OCR runs).
                    from ..core.typography_review import stable_page_id as _stable_page_id

                    _logical_page_id = (
                        str(pstate.logical_page_id)
                        if pstate is not None and pstate.logical_page_id is not None
                        else _stable_page_id(project_id=project_id, page_index=page_index)
                    )
                    _page_source_str = (
                        page_source.value if hasattr(page_source, "value") else str(page_source)
                    )
                    page_record = PageRecord(
                        page_id=__import__("uuid").UUID(_logical_page_id),
                        page_index=page_index,
                        image_path=image_path,
                        source=_page_source_str,
                    )
                    from pdomain_ops.pages import set_extension as _set_ext

                    from ..core.labeler_extension import LabelerPageExtension

                    _set_ext(
                        page_record,
                        "labeler",
                        LabelerPageExtension(
                            page_number=page_index + 1,
                            page_source=_page_source_str,
                            payload_error="no Page object in payload — load or run OCR first",
                        ),
                    )
                    # line_matches stays []

        # GAP-1: stamp provenance_summary onto the page_record so the
        # frontend source badge can show a tooltip.  Done here (after
        # page_record is finalised) so page_to_line_matches stays
        # pdomain_book_tools-import-free.
        if page_record is not None:
            summary = _build_provenance_summary(page_record)
            if summary is not None:
                page_record = page_record.model_copy(update={"provenance_summary": summary})

        # C28 link 3: surface durable rotation metadata.  The rotate jobs persist
        # ``rotation_degrees`` / ``rotation_source`` on the PageAggregate record,
        # but ``page_to_line_matches`` rebuilds ``page_record`` fresh on every
        # call, so the fields stay at their defaults (0 / "none") and the SPA
        # rotation badge can never render.  Read them back from the aggregate
        # keyed by ``pstate.page_id`` (stamped by both the OCR-lane ingest and the
        # labeled-lane reload).  Best-effort: a store read failure degrades to the
        # defaults rather than failing the payload.
        if page_record is not None and page_store is not None and pstate is not None:
            agg_page_id = pstate.page_id
            if agg_page_id is not None:
                try:
                    agg_record = page_store.get_page(agg_page_id).record
                    if agg_record.rotation_degrees or agg_record.rotation_source != "none":
                        page_record = page_record.model_copy(
                            update={
                                "rotation_degrees": agg_record.rotation_degrees,
                                "rotation_source": agg_record.rotation_source,
                            }
                        )
                except Exception:  # pragma: no cover - defensive
                    log.debug(
                        "_page_payload: rotation-metadata read failed for page_id=%s",
                        agg_page_id,
                        exc_info=True,
                    )

        # Lane C / Task C2: surface whether a persisted edited-image blob exists
        # (Lane A4 erase-pixels path writes ``pstate.edited_image_blob``) onto the
        # labeler extension so the frontend can truthfully enable the
        # "Reload OCR (Edited)" button. We only flip the flag to True; the default
        # (False) already covers the no-edit case.
        if page_record is not None and pstate is not None:
            has_edited = getattr(pstate, "edited_image_blob", None) is not None
            if has_edited:
                from pdomain_ops.pages import get_extension as _get_ext
                from pdomain_ops.pages import set_extension as _set_ext

                from ..core.labeler_extension import LabelerPageExtension as _LabelerExt

                existing = _get_ext(page_record, "labeler", _LabelerExt) or _LabelerExt()
                _set_ext(
                    page_record,
                    "labeler",
                    existing.model_copy(update={"has_edited_image": True}),
                )

        # Encoded dims from on-disk image.  None when PIL can't open the
        # bytes; the URL builder degrades gracefully.
        encoded_dims: EncodedDims | None = None
        if 0 <= page_index < len(project.image_paths):
            dims = _read_source_dims(project_state.labeling_image_path(page_index))
            if dims is not None:
                encoded_dims = EncodedDims.from_source_dims(*dims)

        image_url = _build_image_url(project_id, page_index, encoded_dims)

        # Plaintext: empty until OCR runs. Rendered verbatim — text
        # normalization is not offered (docs/architecture/18-text-normalization.md).
        page_text_ocr = _render_plaintext(line_matches, source="ocr")
        page_text_gt = _render_plaintext(line_matches, source="gt")

        # spec-23-E §10: ``pstate.selection`` is the per-page UI selection
        # mutated by ``POST .../selection``; echo it onto the payload so a
        # subsequent ``GET`` sees the same selection. Defaults to empty
        # ``Selection()`` for pages with no ``PageState`` yet.
        selection = pstate.selection if pstate is not None else Selection()

        # BUG-SMOKE-2 fix: stamp the PAGE-level generation (``pstate.generation``),
        # not the project-level counter (``project_state.generation``).
        #
        # ``save_page`` validates ``body.generation == pstate.generation``; the
        # GET response must return the same value so the frontend can echo it back
        # on save.  The project-level counter is bumped by project load / page-nav
        # events and starts at 4+ after a normal load, while ``pstate.generation``
        # starts at 0 and only increments on word/line mutations.  Stamping the
        # project-level counter caused every first save attempt to 409.
        page_generation = pstate.generation if pstate is not None else 0

        # Region/proposal assembly. Only a genuine ``Page`` carries block
        # structure — the duck-typed test stubs some payloads use elsewhere in
        # this file expose ``.lines`` but not ``.items``/``.words``, so this is
        # gated on a real ``isinstance`` check rather than the looser duck-typed
        # ``is_page`` test used above for the line-matches path.
        _resolved_page_for_regions: Page | None = None
        if pstate is not None and pstate.page_record is not None:
            _raw_payload = pstate.page_record.payload
            if isinstance(_raw_payload, Page):
                _resolved_page_for_regions = _raw_payload

        regions: list[RegionView] = []
        proposals: list[RegionProposalView] = []
        if _resolved_page_for_regions is not None:
            regions, proposals = _resolve_regions_and_proposals(
                page=_resolved_page_for_regions,
                project_root=project.project_root,
                page_index=page_index,
                page_store=page_store,
                page_id=pstate.page_id if pstate is not None else None,
                project_state=project_state,
            )

        # Confirmed page kind: lifted from the same resolved ``Page`` object
        # regions/proposals above use — only the confirm route's human action
        # ever sets ``Page.page_kind``, so a page with no such object yet has
        # no kind to surface.
        page_kind: PageKind | None = (
            _resolved_page_for_regions.page_kind if _resolved_page_for_regions is not None else None
        )

        # page_kind_reviewed: best-effort read of the durable review journal.
        # ``PageKindReviewedStore.is_reviewed`` re-reads and re-parses the whole
        # JSONL journal on every call, but ``_page_payload`` runs once per page
        # GET (not in a loop), so that cost is acceptable here. Degrades to
        # ``False`` — "not yet reviewed" — rather than failing the whole payload
        # on a read error, the same degrade the rotation-metadata read above
        # uses.
        page_kind_reviewed = False
        try:
            page_kind_reviewed = PageKindReviewedStore(project.project_root).is_reviewed(page_index)
        except Exception:  # pragma: no cover - defensive
            log.debug(
                "_page_payload: page-kind-reviewed read failed for project=%s page=%d",
                project_id,
                page_index,
                exc_info=True,
            )

        # page_kind_proposal: best-effort read of the durable proposal journal,
        # the same degrade-to-None-on-failure discipline as page_kind_reviewed
        # above.
        page_kind_proposal: PageKindProposalView | None = None
        try:
            proposal = PageKindProposalLog(project.project_root).latest_proposal_for_page(page_index)
            if proposal is not None:
                page_kind_proposal = PageKindProposalView(
                    proposal_id=proposal.proposal_id,
                    run_id=proposal.run_id,
                    kind=proposal.kind,
                    confidence=proposal.confidence,
                    evidence=dict(proposal.evidence),
                )
        except Exception:  # pragma: no cover - defensive
            log.debug(
                "_page_payload: page-kind-proposal read failed for project=%s page=%d",
                project_id,
                page_index,
                exc_info=True,
            )

        # image_drift: best-effort cheap comparison of the current source image
        # against the digest it was OCR'd from — see ``_image_drift_for_page``.
        image_drift: ImageDrift | None = None
        try:
            image_drift = _image_drift_for_page(
                project_state=project_state,
                page_index=page_index,
                pstate=pstate,
                page_store=page_store,
            )
        except Exception:  # pragma: no cover - defensive
            log.debug(
                "_page_payload: image-drift check failed for project=%s page=%d",
                project_id,
                page_index,
                exc_info=True,
            )

        # Undo/redo flags — spec 2026-06-12-event-store-undo. Read here, under
        # the same per-page lock as ``line_matches`` and every word count
        # derived from it, so the two can never come from different instants
        # (2026-09-18 page-history-consistency fix). Before this moved, ``GET
        # /pages/{idx}`` built this payload, released the lock, and only then
        # called ``_build_history_info`` — a second, unlocked read of the same
        # aggregate. A mutation landing in that gap (``validate_batch`` and
        # friends mutate the in-memory page *and* write the store under this
        # same lock) could produce a response whose word counts and
        # ``history.undo_available`` disagreed — see
        # ``tests/integration/test_page_history_consistency_race.py``.
        # ``None`` when no event store / page aggregate is wired (test envs).
        history: PageHistoryInfo | None = None
        if page_store is not None and pstate is not None and pstate.page_id is not None:
            history = _build_history_info(page_store, pstate.page_id, depth=_resolve_undo_depth(settings))

        from ..core.regions.text_layout import review_layout_evidence

        layout_page = None
        if (
            pstate is not None
            and pstate.page_record is not None
            and isinstance(pstate.page_record.payload, Page)
        ):
            layout_page = pstate.page_record.payload
        layout = review_layout_evidence(project_state, page_index, layout_page)
        return PagePayload(
            project_id=project_id,
            page_index=page_index,
            page_record=page_record,
            line_matches=line_matches,
            selection=selection,
            encoded_dims=encoded_dims,
            line_filter=LineFilter.ALL,
            image_url=image_url,
            generation=page_generation,
            page_text_ocr=page_text_ocr,
            page_text_gt=page_text_gt,
            regions=regions,
            proposals=proposals,
            page_kind=page_kind,
            page_kind_reviewed=page_kind_reviewed,
            page_kind_proposal=page_kind_proposal,
            image_drift=image_drift,
            history=history,
            layout_hints=list(layout.hints),
            layout_warnings=list(layout.warnings),
        )


# ── Routes ───────────────────────────────────────────────────────────


@router.get("/{page_index}", response_model=PagePayload)
def get_page(
    *,
    project_id: str,
    page_index: int,
    background_tasks: BackgroundTasks,
    project_state: ProjectState = Depends(get_project_state),
    runner: JobRunner = Depends(get_job_runner),
    settings: Settings = Depends(get_settings),
    app_config: AppConfig = Depends(get_app_config),
    page_store: LabelerPageStore | None = Depends(get_page_store_optional),
) -> JSONResponse:
    """``GET /api/projects/{pid}/pages/{idx}`` — populated PagePayload.

    Spec authority: ``specs/23-page-payload-backend.md §3`` (issue #306,
    spec-23-A).  The keystone backend slice — every Phase D mutation
    endpoint (spec-23-C/D/E) reuses the ``_page_payload`` helper this
    slice introduces. OCR-on-first-load moved onto the job system per
    ``docs/specs/2026-08-08-page-load-progress-design.md`` "Move page
    loading onto the job system" (issue
    2026-08-08-page-load-progress-unbuilt) — see below.

    B1 fix (issue #330), narrowed by the job move above: when no
    page_record is cached for this page, this still synchronously probes
    the labeled/cached lanes via ``ensure_page_model(..., allow_ocr=False)``
    (same on-demand ``LocalDoctrPageLoader`` build as the ``reload_ocr``
    handler + ``load`` route) — cheap store reads only, no OCR. A lane hit
    returns the page exactly as before, with no job and no added latency
    (design acceptance criterion: "A page served from a warm store still
    returns immediately... and creates no job"). Only a genuine miss on
    both lanes — the case that used to block this request for seconds to
    half a minute running OCR under the project lock — submits a
    ``load_page`` job and returns a pending ``PagePayload`` carrying
    ``page_load_job_id`` instead of blocking. The SPA subscribes to that
    job's event stream for named-stage progress and the OCR outcome.

    A synchronous lane-check failure still degrades to an empty
    ``page_record`` rather than a 500 — the request still succeeds so the
    image renders — but is stamped onto ``PagePayload.page_load_error``
    (issue 2026-08-08-get-page-hides-ocr-failures), distinguishing it from a
    page that legitimately has no OCR text. Two distinct causes get two
    codes:

    - ``ocr_unavailable`` — the loader itself couldn't be built (DocTR not
      installed, production context keys unwired). A deployment-wide
      condition, not a fact about this page; logged at WARNING once per
      project, DEBUG after.
    - ``ocr_load_failed`` — the loader built fine but the labeled/cached
      lane read for this page raised. Logged at WARNING every time.

    A genuine *OCR* failure (as opposed to a lane-check failure) now
    happens inside the ``load_page`` job, off this synchronous path — see
    ``core.jobs.handlers.load_page`` and the ``page_load_error`` /
    ``page_load_job_id`` field docs on ``PagePayload`` for how that failure
    reaches the client instead.
    """
    err = _check_project_and_page(project_id, page_index, project_state)
    if err is not None:
        return err

    # B1: auto-trigger a page load when no page_record is cached.
    pstate = project_state.get_page_state(page_index)
    page_load_error: PageLoadError | None = None
    page_load_job_id: str | None = None
    if pstate is None or pstate.page_record is None:
        loader: PageLoader | None = None
        try:
            loader = _build_page_loader_from_context(runner, project_state, settings)
        except Exception:
            # The loader itself couldn't be built (e.g. DocTR not installed,
            # test env with no context keys) — OCR is unavailable for the
            # whole deployment, not a fact about this one page, so this gets
            # its own code rather than ``ocr_load_failed`` and a message that
            # says so instead of implying this page's OCR run failed. The
            # condition doesn't change page to page, so every page navigated
            # would otherwise repeat the same WARNING — log it once per
            # project and drop to DEBUG after (issue
            # 2026-08-08-get-page-hides-ocr-failures). Full detail stays in
            # exc_info at both levels; only the level changes.
            already_warned = project_id in _ocr_unavailable_warned_projects
            _ocr_unavailable_warned_projects.add(project_id)
            log.log(
                logging.DEBUG if already_warned else logging.WARNING,
                "get_page: OCR loader unavailable for project=%s — degrading to empty page_record",
                project_id,
                exc_info=True,
            )
            page_load_error = PageLoadError(
                error="ocr_unavailable",
                message="OCR is not available in this deployment.",
            )

        if loader is not None:
            try:
                # allow_ocr=False: only the labeled/cached lanes, never OCR
                # itself — docs/specs/2026-08-08-page-load-progress-design.md
                # "The page request keeps its existing synchronous check. It
                # looks in the in-memory page state, then the store." A hit
                # here (a real PageLoadOutcome) means the store already had
                # this page; ``None`` means a genuine miss that must move
                # onto the job system below.
                hit = ensure_page_model(project_state, page_index, loader=loader, allow_ocr=False)
            except Exception as exc:
                # A loader that builds fine can still fail reading the
                # labeled/cached lane for this specific page — degrade
                # gracefully to an empty page_record so the SPA can still
                # show the image and let the user trigger Reload OCR
                # manually. Logged at WARNING every time (unlike the
                # deployment-wide branch above): a per-page failure is not
                # routine, and DEBUG output never reaches an operator
                # running this server (issue
                # 2026-08-08-get-page-hides-ocr-failures) — the same
                # reasoning ``_page_payload``'s image-digest read failure
                # already uses for a request that survives but must still
                # surface. The marker below (not just the log line) lets
                # the SPA tell "load failed" apart from "OCR ran and found
                # no text". ``message`` is client-facing (goes over the
                # wire), so it's curated to the exception type name only —
                # ``str(exc)`` can carry server filesystem paths. Full
                # detail is already captured in the WARNING's exc_info.
                log.warning(
                    "get_page: ensure_page_model failed for project=%s page=%d — "
                    "degrading to empty page_record",
                    project_id,
                    page_index,
                    exc_info=True,
                )
                page_load_error = PageLoadError(
                    error="ocr_load_failed",
                    message=f"OCR failed to load page {page_index} ({type(exc).__name__}).",
                )
                hit = None

            if hit is None and page_load_error is None:
                # Genuine store miss — the expensive path. Move OCR onto
                # the job system instead of blocking here (design "Move
                # page loading onto the job system"). Mirrors the
                # reload-ocr route's own job-submission shape (same
                # verified-page lease pattern for book-labeling sessions;
                # a no-op lease for ordinary projects).
                #
                # ``claim_load_page_job`` — not a bare ``runner.submit`` —
                # so two concurrent fetches of the same cold page share one
                # job instead of each submitting their own and running OCR
                # twice with no ordering on which result gets written. See
                # that method's docstring for the atomicity contract.
                def _submit_load_page_job() -> str:
                    job_lease = project_state.open_labeling_page(page_index)
                    return runner.submit(
                        "load_page",
                        project_id=project_id,
                        payload={"page_index": page_index},
                        labeling_page_lease=job_lease,
                    )

                try:
                    page_load_job_id, _ = project_state.claim_load_page_job(
                        page_index,
                        is_pending=lambda job_id: _load_page_job_is_pending(runner, job_id),
                        submit=_submit_load_page_job,
                    )
                except ValueError as exc:
                    return JSONResponse(
                        status_code=422,
                        content=ApiError(
                            error="invalid_labeling_page",
                            message=str(exc),
                        ).model_dump(),
                    )

    payload = _page_payload(
        project_id=project_id,
        page_index=page_index,
        project_state=project_state,
        settings=settings,
        app_config=app_config,
        page_store=page_store,
    )
    if page_load_error is not None:
        payload.page_load_error = page_load_error
    if page_load_job_id is not None:
        payload.page_load_job_id = page_load_job_id

    # Undo/redo flags (spec 2026-06-12-event-store-undo) are now stamped by
    # ``_page_payload`` itself, under the same per-page lock as the word
    # counts above — see that function's docstring for why (2026-09-18
    # page-history-consistency fix).

    # GAP-2: schedule adjacent-page prefetch AFTER assembling the response
    # so the background task never blocks the current response.
    if not settings.no_prefetch:
        background_tasks.add_task(
            _prefetch_adjacent_pages,
            project_state,
            runner,
            settings,
            page_index,
        )

    return JSONResponse(status_code=200, content=payload.model_dump(mode="json"))


@router.post("/{page_index}/save", response_model=SavePageResponse)
def save_page(
    *,
    project_id: str,
    page_index: int,
    body: SavePageRequest,
    project_state: ProjectState = Depends(get_project_state),  # pyright: ignore[reportCallInDefaultInitializer]
    settings: Settings = Depends(get_settings),  # pyright: ignore[reportCallInDefaultInitializer]
    app_config: AppConfig = Depends(get_app_config),  # pyright: ignore[reportCallInDefaultInitializer]
    store: LabelerPageStore | None = Depends(get_page_store_optional),  # pyright: ignore[reportCallInDefaultInitializer]
) -> JSONResponse:
    """``POST .../save`` — write the labeled-lane envelope (spec-23-B2 §4).

    Pre-conditions enforced:

    - Project loaded + ``page_index`` in range (else 404, as
      ``_check_project_and_page``).
    - ``PageState.page_record`` is populated — there must be something
      to persist. If not, returns 400 ``page_not_loaded`` (the frontend
      should run OCR / load first; this distinguishes the case from a
      missing project / page).
    - If ``body.generation`` is provided, must equal
      ``pstate.generation`` — else 409 ``generation_mismatch`` so the
      frontend can re-fetch.

    Calls ``persist_page_to_file`` (#284) with the bound project /
    ``data_root``. On ``OSError`` returns a 500 envelope
    (``save_failed``). On success, advances ``last_saved_generation``
    to the page's current ``generation`` so a subsequent
    ``save_project`` pass is a no-op until the next mutation.
    """
    err = _check_project_and_page(project_id, page_index, project_state)
    if err is not None:
        return err

    pstate = project_state.get_page_state(page_index)
    if pstate is None or pstate.page_record is None:
        return JSONResponse(
            status_code=400,
            content=ApiError(
                error="page_not_loaded",
                message=(f"page {page_index} has no in-memory state to save; load or run OCR first"),
            ).model_dump(),
        )

    if body.generation is not None and body.generation != pstate.generation:
        return JSONResponse(
            status_code=409,
            content={
                "error": "generation_mismatch",
                "message": (
                    f"generation mismatch: client sent {body.generation}, server has {pstate.generation}"
                ),
                "current_generation": pstate.generation,
            },
        )

    project = project_state.loaded_project
    if project is None:  # _check_project_and_page guarantees; explicit to survive -O
        raise RuntimeError("project is None after _check_project_and_page passed — invariant violated")

    # Event-store save: persist the edited Page as a content blob so a
    # fresh-store reload returns the edited content (not the original OCR).
    # save_page_to_store only records a changelog entry with no blob_refs;
    # load_page_from_store then returns None on restart — the M0 data-loss
    # class.  Mirror the save_project handler: prefer save_page_content_to_store
    # so the Page is re-serialized into a content blob whose hash becomes the
    # head provenance node's blob_refs.  Fall back to save_page_to_store only
    # when no live serializable Page object is available.
    # When store is None (test env without store wiring), treat as a clean
    # in-memory save. Wave 0.4: only advance last_saved_generation when a
    # content blob was written, or when no store is wired intentionally.
    # Changelog-only fallback and missing page_id must leave the page dirty.
    #
    # Holds the per-page lock for the whole content-save + glyph-count
    # section below, matching every other mutation route (``toggle_validated``
    # et al. via ``_save_to_store_best_effort``'s callers). This route was the
    # one write path that skipped it — ``save_page_content_to_store`` reads
    # ``page.to_dict()``, which reads ``page.items`` (and so does the
    # glyph-review-count's ``page.words`` below), and both of those properties
    # sort the page's shared ``_items`` list as a side effect of every read.
    # An unlocked ``/save`` racing a concurrent ``GET`` (or another mutation)
    # on the same page could corrupt that shared list — see the matching
    # comment in ``_page_payload`` for the full mechanism (2026-09-18
    # empty-page-payload race).
    content_saved = False
    _refuse_unstored_page(pstate, store)
    page_lock = project_state.get_page_lock(page_index)
    with page_lock:
        if store is not None and pstate.page_id is not None:
            try:
                changes = [{"type": "save_page", "page_index": page_index}]
                payload = pstate.page_record.payload if pstate.page_record is not None else None
                if payload is not None and callable(getattr(payload, "to_dict", None)):
                    save_page_content_to_store(
                        page_id=pstate.page_id,
                        page=payload,
                        store=store,
                        changes=changes,
                        labeler_sidecars=pstate,
                        review=current_review_write(),
                        page_index=page_index,
                        kind="save_page",
                    )
                    content_saved = True
                else:
                    # No live Page to re-serialize — changelog only is not durable.
                    log.debug(
                        "save_page: page %d has no serializable payload — "
                        "changelog-only write; leaving dirty bit set",
                        page_index,
                    )
                    save_page_to_store(
                        page_id=pstate.page_id,
                        changes=changes,
                        store=store,
                        review=current_review_write(),
                        page_index=page_index,
                        kind="save_page",
                    )
            except ProvenanceIsolationError:
                restore_saved_page_after_isolation(store, pstate)
                raise
            except Exception as exc:
                log.exception("save_page: store persist failed project=%s page=%d", project_id, page_index)
                return JSONResponse(
                    status_code=500,
                    content=ApiError(
                        error="save_failed",
                        message=f"failed to persist page {page_index}: {exc}",
                    ).model_dump(),
                )
        else:
            content_saved = True

        if content_saved:
            pstate.last_saved_generation = pstate.generation

        # Glyph-review gate: warn (but never block) when required and incomplete.
        # Counts reviewed words via glyph_annotations_map vs total page words.
        # Falls back silently when payload isn't a lifted Page (e.g. UserPageEnvelope).
        warnings: list[str] = []
        if app_config.glyph_review_required:
            _page_for_count = _resolve_page_object_for_pages(pstate)
            if _page_for_count is not None:
                total_words = len(_page_for_count.words)
                reviewed_words = len(pstate.glyph_annotations_map)
                if reviewed_words < total_words:
                    unreviewed = total_words - reviewed_words
                    msg = (
                        f"glyph_review_incomplete: {unreviewed} of"
                        f" {total_words} word(s) have not been glyph-reviewed"
                    )
                    warnings.append(msg)

    return JSONResponse(
        status_code=200,
        content=SavePageResponse(
            project_id=project_id, page_index=page_index, saved=True, warnings=warnings
        ).model_dump(mode="json"),
    )


@router.post("/{page_index}/load", response_model=PagePayload)
def load_page(
    *,
    project_id: str,
    page_index: int,
    project_state: ProjectState = Depends(get_project_state),
    runner: JobRunner = Depends(get_job_runner),
    settings: Settings = Depends(get_settings),
    app_config: AppConfig = Depends(get_app_config),
    page_store: LabelerPageStore | None = Depends(get_page_store_optional),
) -> JSONResponse:
    """``POST .../load`` — Reload: refresh the page from the event-store head.

    U-7 (spec 2026-06-12-event-store-undo): the SPA labels this "Reload" —
    every mutation auto-persists to the store head, so there are no unsaved
    in-memory edits to discard; this is an honest refresh.

    Spec §5. Discards any in-memory ``PageState`` for this index, then
    calls ``ensure_page_model`` with the route-layer-injected or on-demand
    ``PageLoader`` (probes labeled → cached → OCR lanes in that order).
    Returns the freshly-assembled ``PagePayload`` so the SPA can render
    the just-loaded state.

    B3 fix (issue #331): the loader is resolved via
    ``_build_page_loader_from_context`` which tries the explicit
    ``runner.context["page_loader"]`` first (test injection), then falls
    back to building a ``LocalDoctrPageLoader`` on-demand from the
    production context keys.  The previous 503 path is removed — the
    route now works in production without an explicit injection.
    """
    err = _check_project_and_page(project_id, page_index, project_state)
    if err is not None:
        return err

    loader = _build_page_loader_from_context(runner, project_state, settings)

    # Discard in-memory state so ensure_page_model re-probes from disk
    # (the lane probes are loader-driven and don't consult in-memory
    # state; clearing here keeps the contract explicit and means a
    # future swap to a precedence-aware ``force_reload`` flag on
    # ``ensure_page_model`` won't change observable behavior).
    previous = project_state._page_states.pop(page_index, None)

    # Call the dispatcher. Holds the project lock for the lane probes
    # + optional OCR run.
    try:
        ensure_page_model(
            project_state,
            page_index,
            loader=loader,
        )
    except PagePublishError as exc:
        if previous is not None:
            project_state._page_states[page_index] = previous
        log.warning("reload page: project=%s page=%d", project_id, page_index, exc_info=True)
        return JSONResponse(
            status_code=500,
            content=ApiError(error="page_publish_failed", message=str(exc)).model_dump(),
        )

    payload = _page_payload(
        project_id=project_id,
        page_index=page_index,
        project_state=project_state,
        settings=settings,
        app_config=app_config,
        page_store=page_store,
    )
    return JSONResponse(status_code=200, content=payload.model_dump(mode="json"))


@router.post("/{page_index}/reload-ocr", status_code=202, response_model=ReloadOCRResponse)
def reload_ocr(
    *,
    project_id: str,
    page_index: int,
    body: ReloadOCRRequest,
    project_state: ProjectState = Depends(get_project_state),
    runner: JobRunner = Depends(get_job_runner),
    settings: Settings = Depends(get_settings),
) -> JSONResponse:
    """``POST .../reload-ocr`` → ``202 {job_id}`` — spec §5.3."""
    err = _check_project_and_page(project_id, page_index, project_state)
    if err is not None:
        return err

    if (body.engine or settings.ocr_engine) == "tesseract":
        from ..adapters.ocr.tesseract import tesseract_capability

        capability = tesseract_capability(
            binary=settings.tesseract_binary, language=settings.tesseract_language
        )
        if not capability.available:
            return JSONResponse(
                status_code=503,
                content=ApiError(
                    error="ocr_engine_unavailable",
                    message=capability.message,
                    details={"engine": "tesseract", "language": settings.tesseract_language},
                ).model_dump(),
            )

    try:
        job_lease = project_state.open_labeling_page(page_index)
    except ValueError as exc:
        return JSONResponse(
            status_code=422,
            content=ApiError(
                error="invalid_labeling_page",
                message=str(exc),
            ).model_dump(),
        )

    job_id = runner.submit(
        "reload_ocr",
        project_id=project_id,
        payload={
            "page_index": page_index,
            "force": body.force,
            "use_edited_image": body.use_edited_image,
            "engine": body.engine,
        },
        labeling_page_lease=job_lease,
    )
    return JSONResponse(status_code=202, content={"job_id": job_id})


@router.post("/{page_index}/rematch-gt", response_model=PagePayload)
def rematch_gt(
    *,
    project_id: str,
    page_index: int,
    body: RematchGtRequest,
    project_state: ProjectState = Depends(get_project_state),
    settings: Settings = Depends(get_settings),
    app_config: AppConfig = Depends(get_app_config),
    page_store: LabelerPageStore | None = Depends(get_page_store_optional),
) -> JSONResponse:
    """``POST .../rematch-gt`` — re-run page-level GT matching (spec §7).

    Spec authority: ``specs/23-page-payload-backend.md §7``.

    Re-runs ``core/ground_truth_matcher.rematch_page`` — a thin wrapper
    over ``pdomain_book_tools.ocr.ground_truth_matching`` reached via the
    ``Page.remove_ground_truth`` / ``Page.add_ground_truth`` pair.
    Replaces ``page.line_matches`` with freshly-matched results; per-word
    GT edits are *discarded* (legacy semantics, mirrored from
    ``pd_ocr_labeler/state/page_state.py:2357 rematch_ground_truth``).

    Error envelopes:

    - ``project_not_found`` (404) — unknown ``project_id``.
    - ``page_not_found`` (404) — ``page_index`` out of range.
    - ``page_not_loaded`` (400) — ``PageState`` empty (caller must
      ``GET /pages/{idx}`` first to run OCR or load envelope).
    - ``no_ground_truth`` (400) — the page's image filename has no
      entry in ``Project.ground_truth_map``. Legacy parity: the
      legacy ``_GroundTruthRematchSkippedError`` path; surfaces a
      banner in the SPA so the user knows GT must be supplied
      before rematching.
    - ``rematch_failed`` (400) — the page object lacks the
      ``remove_ground_truth`` / ``add_ground_truth`` method pair
      (e.g. a legacy page-dict that was never wrapped in
      ``pdomain_book_tools.ocr.page.Page``).

    Body (``RematchGtRequest``) is intentionally empty — the
    confirmation prompt is the frontend's responsibility
    (``ConfirmDialog`` per spec 22). The endpoint is unconditional
    when GT is available.
    """
    err = _check_project_and_page(project_id, page_index, project_state)
    if err is not None:
        return err

    project = project_state.loaded_project
    if project is None:  # _check_project_and_page guarantees; explicit to survive -O
        raise RuntimeError("project is None after _check_project_and_page passed — invariant violated")

    pstate = project_state.get_page_state(page_index)
    if pstate is None or pstate.page_record is None:
        return JSONResponse(
            status_code=400,
            content=ApiError(
                error="page_not_loaded",
                message=(f"page {page_index} has no in-memory page record; load or run OCR first"),
            ).model_dump(),
        )
    page = getattr(pstate.page_record, "payload", None)
    if page is None:
        return JSONResponse(
            status_code=400,
            content=ApiError(
                error="page_not_loaded",
                message=(f"page {page_index} record carries no payload; load or run OCR first"),
            ).model_dump(),
        )
    _refuse_unstored_page(pstate, page_store)

    # Resolve GT source text for this page via the project's
    # ground-truth map (keyed by image filename / stem variants).
    # Legacy parity: ``_rematch_page_ground_truth`` raises
    # ``_GroundTruthRematchSkippedError`` when GT is unavailable;
    # the SPA returns 400 so the frontend can surface a banner.
    image_name = (
        project_state.labeling_image_path(page_index).name
        if 0 <= page_index < len(project.image_paths)
        else ""  # pragma: no cover - bounds already enforced above
    )
    gt_text = find_ground_truth_text(image_name, project.ground_truth_map)
    if not gt_text:
        return JSONResponse(
            status_code=400,
            content=ApiError(
                error="no_ground_truth",
                message=(
                    f"no ground-truth text available for page {page_index} "
                    f"(image {image_name!r}); add a pages.json or manifest entry "
                    "before rematching"
                ),
            ).model_dump(),
        )

    # Mutate under the per-page lock — spec §13. The lock covers the
    # full mutation window: resolve → mutate → generation bump → cache
    # write.  Keeping the cache write inside the lock prevents a torn
    # ``write_json_atomic`` race where two concurrent handlers both do
    # ``os.replace`` on the same ``.tmp`` target for the same page.
    page_lock = project_state.get_page_lock(page_index)
    with page_lock:
        ok = rematch_page(page, gt_text)
        if not ok:
            return JSONResponse(
                status_code=400,
                content=ApiError(
                    error="rematch_failed",
                    message=(
                        f"page {page_index} payload type "
                        f"{type(page).__name__!r} lacks "
                        "remove_ground_truth / add_ground_truth"
                    ),
                ).model_dump(),
            )
        pstate.generation += 1

        # Content-blob autosave (Wave 0.3 / P0-REMATCH). The retired envelope
        # helper was a no-op after M5b; rematch mutates live Page GT and must
        # re-serialize like word mutators. Skipped when no store
        # is wired; a page with no id was refused above.
        if page_store is not None and pstate.page_id is not None and callable(getattr(page, "to_dict", None)):
            try:
                save_page_content_to_store(
                    page_id=pstate.page_id,
                    page=page,
                    store=page_store,
                    changes=[{"type": "rematch_gt", "page_index": page_index}],
                    labeler_sidecars=pstate,
                    review=current_review_write(),
                    page_index=page_index,
                    kind="rematch_gt",
                )
            except ProvenanceIsolationError:
                restore_saved_page_after_isolation(page_store, pstate)
                raise
            except Exception as exc:
                log.warning(
                    "rematch_gt: store write failed page_id=%s: %s",
                    pstate.page_id,
                    exc,
                )
                return JSONResponse(
                    status_code=503,
                    content=ApiError(
                        error="store_persist_failed",
                        message=(
                            f"rematch applied in memory but failed to persist page "
                            f"{page_index} to the event store: {exc}"
                        ),
                    ).model_dump(),
                )

    payload = _page_payload(
        project_id=project_id,
        page_index=page_index,
        project_state=project_state,
        settings=settings,
        app_config=app_config,
        page_store=page_store,
    )
    return JSONResponse(status_code=200, content=payload.model_dump(mode="json"))


def _confirm_page_kind_locked(
    *,
    project_root: Path,
    project_state: ProjectState,
    page_index: int,
    page_store: LabelerPageStore,
    kind: PageKind,
    note: str | None,
    method: Literal["single", "bulk"],
) -> str | None:
    """Confirm one page's kind under its page lock — the shared body both the
    single-page and bulk routes call.

    Spec: pdomain-ocr-synth's docs/specs/2026-09-17-page-kind-review-design.md
    "One route confirms many pages" — "Extract the body of confirm_page_kind
    into one function that both routes call... One code path means the bulk
    route cannot drift from the single one."

    Sets ``page.page_kind`` and saves the page to the store; only after the
    save succeeds does it write the reviewed marker (with ``kind`` and
    ``method`` so the book route and later calibration can tell a page
    confirmed alone from one confirmed in a batch). Restores the prior kind
    and generation if the save fails.

    The page state, page and ``page_id`` are resolved inside the lock, never
    taken from a caller's earlier snapshot: a re-OCR or rotation swaps in a
    new ``Page`` under a new ``page_id`` while holding this same lock, and a
    confirm that wrote to the replaced page would leave the stored kind and
    the marker disagreeing.

    Returns ``None`` on success, or a failure message (the prior in-memory
    state has already been restored when a save failed).
    """
    page_lock = project_state.get_page_lock(page_index)
    with page_lock:
        pstate = project_state.get_page_state(page_index)
        page = _resolve_page_object_for_pages(pstate)
        if pstate is None or page is None or pstate.page_id is None:
            log.warning("_confirm_page_kind_locked: page=%d is no longer loaded or store-backed", page_index)
            return f"page {page_index} is no longer loaded or backed by the event store"
        page_id = pstate.page_id
        prior_kind = page.page_kind
        prior_generation = pstate.generation
        page.page_kind = kind
        pstate.bump_generation_nothing_to_lose()

        try:
            save_page_content_to_store(
                page_id=page_id,
                page=page,
                store=page_store,
                changes=[{"type": "page_kind", "page_index": page_index, "kind": kind.value}],
                labeler_sidecars=pstate,
                review=current_review_write(),
                page_index=page_index,
                kind="page_kind",
            )
        except ProvenanceIsolationError:
            page.page_kind = prior_kind
            pstate.generation = prior_generation
            raise
        except Exception as exc:
            # The store never received this confirmation, and no reviewed
            # marker is written below — restore the prior in-memory state so
            # it doesn't claim a confirmation that didn't happen. Otherwise a
            # later route that persists this same Page object would write a
            # human-set page_kind with no matching marker, and the page would
            # come back as unreviewed despite carrying a confirmed kind.
            page.page_kind = prior_kind
            pstate.generation = prior_generation
            log.exception("_confirm_page_kind_locked: store write failed page_id=%s", page_id)
            return str(exc)

        PageKindReviewedStore(project_root).mark_reviewed(
            page_index,
            datetime.now(UTC).isoformat(),
            note=note,
            kind=kind,
            method=method,
        )
    return None


@router.post("/{page_index}/page-kind", response_model=PagePayload, operation_id="confirm_page_kind")
def confirm_page_kind(
    *,
    project_id: str,
    page_index: int,
    body: ConfirmPageKindRequest,
    project_state: ProjectState = Depends(get_project_state),
    settings: Settings = Depends(get_settings),
    app_config: AppConfig = Depends(get_app_config),
    page_store: LabelerPageStore | None = Depends(get_page_store_optional),
) -> JSONResponse:
    """``POST .../page-kind`` — record a person's confirmed page kind.

    Spec: pdomain-ocr-synth's docs/specs/2026-09-07-region-provenance-and-persistence-design.md
    "Page kind needs a marker, not a decision log". A page has one kind, so
    the human's answer replaces the machine's whole outright — there is no
    accept/reject pair here the way there is for regions. Writing
    ``page.page_kind`` under the per-page lock and re-serializing via
    ``save_page_content_to_store`` is what "the page blob is only ever
    written by a human action" means at this level; ``propose_page_kinds``
    (a machine job) never touches either.

    The reviewed marker is written only after the confirmed kind reaches
    durable storage. A marker recording that a person reviewed a page whose
    kind was never stored would say the opposite of what happened, so a page
    that cannot be persisted — no event store wired, or no ``page_id`` for
    this page — is refused with ``503 store_unavailable`` and leaves no
    marker behind.
    """
    err = _check_project_and_page(project_id, page_index, project_state)
    if err is not None:
        return err

    kind = body.kind
    project = project_state.loaded_project
    if project is None:  # _check_project_and_page guarantees; explicit to survive -O
        raise RuntimeError("project is None after _check_project_and_page passed — invariant violated")

    pstate = project_state.get_page_state(page_index)
    page = _resolve_page_object_for_pages(pstate)
    if pstate is None or page is None:
        return JSONResponse(
            status_code=400,
            content=ApiError(
                error="page_not_loaded",
                message=f"page {page_index} has no in-memory Page; load or run OCR first",
            ).model_dump(),
        )

    # Refuse before mutating anything: without a store and a page_id there is
    # nowhere for the confirmed kind to land, and a confirmation that reaches
    # no durable storage must not leave a reviewed marker claiming it did.
    page_id = pstate.page_id
    if page_store is None or page_id is None:
        log.warning(
            "confirm_page_kind: no durable target for page=%d (store=%s page_id=%s)",
            page_index,
            "wired" if page_store is not None else "missing",
            page_id,
        )
        return JSONResponse(
            status_code=503,
            content=ApiError(
                error="store_unavailable",
                message=(
                    f"page kind for page {page_index} cannot be persisted: "
                    "the page is not backed by the event store"
                ),
            ).model_dump(),
        )

    save_error = _confirm_page_kind_locked(
        project_root=project.project_root,
        project_state=project_state,
        page_index=page_index,
        page_store=page_store,
        kind=kind,
        note=body.note,
        method="single",
    )
    if save_error is not None:
        return JSONResponse(
            status_code=503,
            content=ApiError(
                error="store_persist_failed",
                message=(
                    f"page kind applied in memory but failed to persist page "
                    f"{page_index} to the event store: {save_error}"
                ),
            ).model_dump(),
        )

    payload = _page_payload(
        project_id=project_id,
        page_index=page_index,
        project_state=project_state,
        settings=settings,
        app_config=app_config,
        page_store=page_store,
    )
    return JSONResponse(status_code=200, content=payload.model_dump(mode="json"))


@router.post("/{page_index}/rotate", status_code=202, response_model=RotatePageResponse)
def rotate_page(
    project_id: str,
    page_index: int,
    body: RotatePageRequest,
    project_state: ProjectState = Depends(get_project_state),
    runner: JobRunner = Depends(get_job_runner),
) -> JSONResponse:
    """``POST .../rotate`` → ``202 {job_id}`` — spec §19 (M9.1).

    Enqueues a ``rotate_page`` job that rotates the source image, re-runs
    OCR, updates ``PageRecord.rotation_degrees`` / ``rotation_source``, and
    auto-saves the envelope.

    ``degrees`` must be one of ``-90``, ``90``, ``180``; other values are
    rejected with ``400 invalid_degrees``.  ``manual=True`` (default) sets
    ``rotation_source="manual"``; ``False`` sets ``"auto"`` (used by the
    auto-rotate-all pass in M9.2).
    """
    err = _check_project_and_page(project_id, page_index, project_state)
    if err is not None:
        return err

    if project_state.has_book_labeling_session:
        return JSONResponse(
            status_code=422,
            content=ApiError(
                error="book_source_rotation_unsupported",
                message="rotation is unavailable for immutable book source pages",
            ).model_dump(),
        )

    if body.degrees not in (-90, 90, 180):
        return JSONResponse(
            status_code=400,
            content=ApiError(
                error="invalid_degrees",
                message=f"degrees must be -90, 90, or 180; got {body.degrees}",
            ).model_dump(),
        )

    job_id = runner.submit(
        "rotate_page",
        project_id=project_id,
        payload={
            "project_id": project_id,
            "page_index": page_index,
            "degrees": body.degrees,
            "manual": body.manual,
        },
    )
    return JSONResponse(status_code=202, content={"job_id": job_id})


@router.post("/{page_index}/selection", response_model=PagePayload)
def update_selection(
    *,
    project_id: str,
    page_index: int,
    body: UpdateSelectionRequest,
    project_state: ProjectState = Depends(get_project_state),
    settings: Settings = Depends(get_settings),
    app_config: AppConfig = Depends(get_app_config),
    page_store: LabelerPageStore | None = Depends(get_page_store_optional),
) -> JSONResponse:
    """``POST .../selection`` — fold a delta into ``pstate.selection``.

    Spec authority: ``specs/23-page-payload-backend.md §10``.

    Behaviour:

    1. Validate ``project_id`` / ``page_index`` (``_check_project_and_page``).
    2. Get-or-create a ``PageState`` for ``page_index`` — selection is a
       pure UI carrier that doesn't depend on OCR having run.
    3. Under the per-page lock (spec §13): apply the set operation
       (``core.selection.apply_selection``), bump ``pstate.generation``.
    4. Return the spec-23-A populated ``PagePayload`` so the frontend can
       update its cached page state in one round-trip — matches the
       contract shared with the spec-23-C/D word/line/paragraph
       mutations.

    No cached-envelope autosave: selection is per-session UI state, not
    part of the saved labeled envelope.
    """
    err = _check_project_and_page(project_id, page_index, project_state)
    if err is not None:
        return err

    pstate = project_state.get_page_state(page_index)
    if pstate is None:
        # Selection can be mutated before OCR runs — create an empty
        # PageState carrier so we have a slot to store ``selection``.
        pstate = PageState(page_index=page_index)
        project_state.set_page_state(page_index, pstate)

    page_lock = project_state.get_page_lock(page_index)
    with page_lock:
        pstate.selection = apply_selection(pstate.selection, body.mode, body.selection)
        pstate.bump_generation_nothing_to_lose()

    payload = _page_payload(
        project_id=project_id,
        page_index=page_index,
        project_state=project_state,
        settings=settings,
        app_config=app_config,
        page_store=page_store,
    )
    return JSONResponse(status_code=200, content=payload.model_dump(mode="json"))


@router.post("/{page_index}/erase-pixels", response_model=PagePayload, operation_id="erase_page_pixels")
def erase_page_pixels(
    *,
    project_id: str,
    page_index: int,
    body: ErasePixelsRequest,
    project_state: ProjectState = Depends(get_project_state),
    settings: Settings = Depends(get_settings),
    app_config: AppConfig = Depends(get_app_config),
    page_store: LabelerPageStore | None = Depends(get_page_store_optional),
) -> JSONResponse:
    """``POST .../pages/{page_index}/erase-pixels`` — erase a page-space bbox.

    P1-CANVAS-ERASE (``docs/issues/2026-07-21-canvas-erase-mode-noop.md``):
    the page-scoped counterpart to
    ``POST .../words/{li}/{wi}/erase-pixels`` (``api/words.py``). That
    route's own docstring already establishes that ``(line_index,
    word_index)`` only anchors the operation onto a word for selection
    feedback — the erase rectangle always comes from ``body.bbox``, in
    page-image coordinates. A canvas drag (``PageImageCanvas`` erase mode)
    has no word to anchor to, so this route erases directly against the
    page image with no word-resolution step at all — it works on a page
    with no words on it, which the word-scoped route cannot serve.

    Both routes call the shared ``_erase_pixels_on_page_image`` helper (this
    module) under their own per-page lock, so the clamping,
    ``finalize_page_structure`` call, post-erase image-blob persistence
    (Lane A / Task A4 — "Reload OCR (Edited)"), event-store write, and
    failure envelopes cannot drift between them.
    """
    err = _check_project_and_page(project_id, page_index, project_state)
    if err is not None:
        return err

    pstate = project_state.get_page_state(page_index)
    page = _resolve_page_object_for_pages(pstate)
    if pstate is None or page is None:
        return _page_not_loaded(page_index)

    page_lock = project_state.get_page_lock(page_index)
    with page_lock:
        erase_err = _erase_pixels_on_page_image(
            page=page,
            pstate=pstate,
            store=page_store,
            body=body,
        )
        if erase_err is not None:
            return erase_err

    payload = _page_payload(
        project_id=project_id,
        page_index=page_index,
        project_state=project_state,
        settings=settings,
        app_config=app_config,
        page_store=page_store,
    )
    return JSONResponse(status_code=200, content=payload.model_dump(mode="json"))


@router.get(
    "/{page_index}/image",
    response_class=Response,
    response_model=None,  # binary JPEG — not expressible as Pydantic; spec §3
    responses={
        200: {
            "content": {"image/jpeg": {}},
            "description": "JPEG-encoded page image (optionally resized via ?w=N).",
        },
        404: {
            "model": ApiError,
            "description": "project_not_found | page_not_found | image_not_found",
        },
        422: {
            "model": ApiError,
            "description": "image_corrupt — file present but unreadable",
        },
    },
)
def get_page_image(
    project_id: str,
    page_index: int,
    w: int | None = Query(
        default=None,
        ge=1,
        le=8000,
        description=(
            "Target width in pixels (1-8000).  Height is scaled proportionally."
            "  Values outside this range are rejected to prevent"
            " memory-exhaustion DoS via enormous resize requests (F-004, #409)."
            "  8000 px exceeds the widest archival book scans in practice."
        ),
    ),
    project_state: ProjectState = Depends(get_project_state),
) -> Response:
    """``GET /api/projects/{id}/pages/{idx}/image`` — serve the page image.

    Spec §3: the ``image_url`` returned by ``GET .../pages/{idx}``
    points here.  When ``?w=N`` is given the image is resized to width
    ``N`` (height scaled proportionally) before JPEG encoding.  Caches
    for one hour via ``Cache-Control: public, max-age=3600``.

    Error paths:
    - 404 ``project_not_found`` / ``page_not_found`` (via
      ``_check_project_and_page``).
    - 404 ``image_not_found`` when the image file is missing
      (``FileNotFoundError``).
    - 422 ``image_corrupt`` when the file is present but unreadable
      (corrupt bytes, OOM, permission error, etc.).
    """
    err = _check_project_and_page(project_id, page_index, project_state)
    if err is not None:
        return err  # type: ignore[return-value]

    project = project_state.loaded_project
    if project is None:  # _check_project_and_page guarantees; explicit to survive -O
        raise RuntimeError("project is None after _check_project_and_page passed — invariant violated")

    image_path = project_state.labeling_image_path(page_index)

    try:
        from PIL import Image  # lazy — PIL ships with pdomain-book-tools deps.

        with Image.open(image_path) as img_raw:
            img = img_raw.convert("RGB")

        if w is not None and img.width != w:
            new_h = max(1, int(img.height * w / img.width))
            img = img.resize((w, new_h))

        buf = io.BytesIO()
        img.save(buf, format="JPEG", quality=85)
        content = buf.getvalue()
    except FileNotFoundError as exc:
        log.debug("get_page_image: file not found %s: %s", image_path, exc)
        return JSONResponse(  # type: ignore[return-value]
            status_code=404,
            content=ApiError(error="image_not_found", message=str(exc)).model_dump(),
        )
    except Exception as exc:
        log.warning(
            "get_page_image: failed to read/convert %s: %s",
            image_path,
            exc,
            exc_info=True,
        )
        return JSONResponse(  # type: ignore[return-value]
            status_code=422,
            content=ApiError(error="image_corrupt", message=str(exc)).model_dump(),
        )

    return Response(
        content=content,
        media_type="image/jpeg",
        headers={"Cache-Control": "public, max-age=3600"},
    )


def _crop_error(status_code: int, error: str, message: str) -> JSONResponse:
    return JSONResponse(
        status_code=status_code,
        content=ApiError(error=error, message=message).model_dump(),
    )


def _parse_crop_bbox(raw: str) -> tuple[int, int, int, int] | None:
    """Parse ``"x,y,width,height"`` into ``(left, top, right, bottom)`` pixel coords."""
    parts = [part.strip() for part in raw.split(",")]
    if len(parts) != 4:
        return None
    try:
        x, y, width, height = (int(part) for part in parts)
    except ValueError:
        return None
    if width <= 0 or height <= 0:
        return None
    return (x, y, x + width, y + height)


def _bbox_obj_to_ltrb(
    bbox_obj: object,
    *,
    page_width: int,
    page_height: int,
) -> tuple[int, int, int, int]:
    from ..core.page_to_line_matches import _bbox_to_model

    bb = _bbox_to_model(bbox_obj, page_width=page_width, page_height=page_height)
    return (bb.x, bb.y, bb.x + bb.width, bb.y + bb.height)


def _find_word_by_stable_id(
    page: Page,
    *,
    project_id: str,
    logical_page_id: str,
    word_id: str,
    bundle_word_ids: tuple[str, ...] | None = None,
) -> object | None:
    from ..core.typography_review import stable_word_id
    from ..core.word_identity import identity_reading_order

    lines = getattr(page, "lines", None) or []
    flat_words: list[object] = [word for line in lines for word in getattr(line, "words", None) or []]
    if bundle_word_ids is not None:
        for seq_idx, b_wid in enumerate(bundle_word_ids):
            if b_wid == word_id and seq_idx < len(flat_words):
                return flat_words[seq_idx]
    for seq_idx, word in enumerate(flat_words):
        ro = identity_reading_order(word, seq_idx)
        ocr_text = getattr(word, "text", "") or ""
        if (
            stable_word_id(
                project_id=project_id,
                page_id=logical_page_id,
                reading_order=ro,
                text=ocr_text,
            )
            == word_id
        ):
            return word
        gt_text = getattr(word, "ground_truth_text", "") or ""
        if (
            gt_text
            and gt_text != ocr_text
            and stable_word_id(
                project_id=project_id,
                page_id=logical_page_id,
                reading_order=seq_idx,
                text=gt_text,
            )
            == word_id
        ):
            return word
    return None


def _resolve_line_crop_box(
    page: Page,
    *,
    line_index: int,
    img_width: int,
    img_height: int,
) -> tuple[int, int, int, int] | JSONResponse:
    lines = getattr(page, "lines", None) or []
    if line_index < 0 or line_index >= len(lines):
        return _crop_error(404, "line_not_found", f"line {line_index} not found")
    line = lines[line_index]
    line_bbox = getattr(line, "bounding_box", None)
    if line_bbox is not None:
        return _bbox_obj_to_ltrb(line_bbox, page_width=img_width, page_height=img_height)
    word_boxes = [
        _bbox_obj_to_ltrb(wb, page_width=img_width, page_height=img_height)
        for word in getattr(line, "words", None) or []
        if (wb := getattr(word, "bounding_box", None)) is not None
    ]
    if not word_boxes:
        return _crop_error(422, "crop_bbox_missing", f"line {line_index} has no bounding box")
    return (
        min(b[0] for b in word_boxes),
        min(b[1] for b in word_boxes),
        max(b[2] for b in word_boxes),
        max(b[3] for b in word_boxes),
    )


def _resolve_word_crop_box(
    page: Page,
    *,
    line_index: int,
    word_index: int,
    img_width: int,
    img_height: int,
) -> tuple[int, int, int, int] | JSONResponse:
    lines = getattr(page, "lines", None) or []
    if line_index < 0 or line_index >= len(lines):
        return _crop_error(404, "word_not_found", f"word ({line_index}, {word_index}) not found")
    words = getattr(lines[line_index], "words", None) or []
    if word_index < 0 or word_index >= len(words):
        return _crop_error(404, "word_not_found", f"word ({line_index}, {word_index}) not found")
    word_bbox = getattr(words[word_index], "bounding_box", None)
    if word_bbox is None:
        return _crop_error(
            422,
            "crop_bbox_missing",
            f"word ({line_index}, {word_index}) has no bounding box",
        )
    return _bbox_obj_to_ltrb(word_bbox, page_width=img_width, page_height=img_height)


def _resolve_region_crop_box(
    page: Page,
    *,
    region_id: str,
    img_width: int,
    img_height: int,
) -> tuple[int, int, int, int] | JSONResponse:
    from ..core.regions.block_adapter import find_region_block
    from ..core.regions.coordinates import bounding_box_to_pixels

    block = find_region_block(page, region_id) if hasattr(page, "items") else None
    if block is None:
        return _crop_error(404, "region_not_found", f"region {region_id!r} not found")
    if block.bounding_box is None:
        return _crop_error(422, "crop_bbox_missing", f"region {region_id!r} has no bounding box")
    return bounding_box_to_pixels(block.bounding_box, page_width=img_width, page_height=img_height)


def _select_crop_target_box(
    *,
    project_id: str,
    page_index: int,
    project_state: ProjectState,
    line_index: int | None,
    word_index: int | None,
    word_id: str | None,
    region_id: str | None,
    bbox: str | None,
    img_width: int,
    img_height: int,
) -> tuple[int, int, int, int] | JSONResponse:
    if word_index is not None and line_index is None:
        return _crop_error(400, "invalid_crop_target", "word_index requires line_index")
    selected_count = sum(
        1
        for flag in (
            line_index is not None,
            word_id is not None,
            region_id is not None,
            bbox is not None,
        )
        if flag
    )
    if selected_count != 1:
        return _crop_error(
            400,
            "invalid_crop_target",
            "specify exactly one crop target: "
            "line_index (+ optional word_index), word_id, region_id, or bbox",
        )
    if bbox is not None:
        parsed = _parse_crop_bbox(bbox)
        if parsed is None:
            return _crop_error(
                400,
                "invalid_bbox",
                "bbox must be four comma-separated integers 'x,y,width,height' "
                "with positive width and height",
            )
        return parsed

    pstate = project_state.get_page_state(page_index)
    page = _resolve_page_object_for_pages(pstate)
    if pstate is None or page is None:
        return _page_not_loaded(page_index)

    with project_state.get_page_lock(page_index):
        if line_index is not None and word_index is not None:
            return _resolve_word_crop_box(
                page,
                line_index=line_index,
                word_index=word_index,
                img_width=img_width,
                img_height=img_height,
            )
        if line_index is not None:
            return _resolve_line_crop_box(
                page,
                line_index=line_index,
                img_width=img_width,
                img_height=img_height,
            )
        if word_id is not None:
            from ..core.typography_review import stable_page_id as _stable_page_id

            bundle = project_state.labeling_bundle
            logical_page_id = (
                bundle.page_id
                if bundle is not None
                else (
                    str(pstate.logical_page_id)
                    if pstate.logical_page_id is not None
                    else _stable_page_id(project_id=project_id, page_index=page_index)
                )
            )
            word = _find_word_by_stable_id(
                page,
                project_id=project_id,
                logical_page_id=logical_page_id,
                word_id=word_id,
                bundle_word_ids=(tuple(w.word_id for w in bundle.words) if bundle is not None else None),
            )
            if word is None:
                return _crop_error(404, "word_not_found", f"word_id {word_id!r} not found")
            word_bbox = getattr(word, "bounding_box", None)
            if word_bbox is None:
                return _crop_error(422, "crop_bbox_missing", f"word_id {word_id!r} has no bounding box")
            return _bbox_obj_to_ltrb(word_bbox, page_width=img_width, page_height=img_height)
        assert region_id is not None
        return _resolve_region_crop_box(
            page,
            region_id=region_id,
            img_width=img_width,
            img_height=img_height,
        )


class PageCropQuery(BaseModel):
    """Query parameters for ``GET /api/projects/{id}/pages/{idx}/crop``."""

    line_index: int | None = Field(
        default=None,
        ge=0,
        description="0-based line index (line crop, or word crop with word_index).",
    )
    word_index: int | None = Field(
        default=None,
        ge=0,
        description="0-based word index within line_index.",
    )
    word_id: str | None = Field(default=None, description="Stable word identifier on this page.")
    region_id: str | None = Field(default=None, description="Confirmed region identifier on this page.")
    bbox: str | None = Field(default=None, description="Explicit source-pixel box 'x,y,width,height'.")
    padding: int = Field(
        default=0,
        ge=0,
        le=500,
        description="Symmetric pixel padding clamped to page bounds.",
    )
    format: Literal["jpeg", "png"] = Field(default="jpeg", description="Output image format.")
    w: int | None = Field(default=None, ge=1, le=8000, description="Optional target width in pixels.")


@router.get(
    "/{page_index}/crop",
    response_class=Response,
    response_model=None,  # binary JPEG/PNG — not expressible as Pydantic
    operation_id="get_page_crop",
    responses={
        200: {
            "content": {"image/jpeg": {}, "image/png": {}},
            "description": "Cropped JPEG or PNG image of the requested word, line, region, or pixel bbox.",
        },
        400: {
            "model": ApiError,
            "description": "invalid_crop_target | invalid_bbox | page_not_loaded",
        },
        404: {
            "model": ApiError,
            "description": (
                "project_not_found | page_not_found | image_not_found | "
                "word_not_found | line_not_found | region_not_found"
            ),
        },
        422: {
            "model": ApiError,
            "description": "image_corrupt | crop_bbox_missing",
        },
    },
)
def get_page_crop(
    *,
    project_id: str,
    page_index: int,
    params: Annotated[PageCropQuery, Query()],
    project_state: ProjectState = Depends(get_project_state),
) -> Response:
    """``GET /api/projects/{id}/pages/{idx}/crop`` — serve a cropped page region.

    Supports word (``line_index`` + ``word_index`` or ``word_id``), line
    (``line_index``), confirmed region (``region_id``), or explicit pixel
    bounding box (``bbox=x,y,width,height``) targets with symmetric ``padding``
    clamped to source image bounds.
    """
    err = _check_project_and_page(project_id, page_index, project_state)
    if err is not None:
        return err

    image_path = project_state.labeling_image_path(page_index)
    try:
        from PIL import Image  # lazy — PIL ships with pdomain-book-tools deps.

        with Image.open(image_path) as img_raw:
            img = img_raw.convert("RGB")
    except FileNotFoundError as exc:
        log.debug("get_page_crop: file not found %s: %s", image_path, exc)
        return _crop_error(404, "image_not_found", f"page {page_index} image file not found")
    except Exception as exc:
        log.warning("get_page_crop: failed to read %s: %s", image_path, exc, exc_info=True)
        return _crop_error(422, "image_corrupt", f"page {page_index} image unreadable ({type(exc).__name__})")

    target = _select_crop_target_box(
        project_id=project_id,
        page_index=page_index,
        project_state=project_state,
        line_index=params.line_index,
        word_index=params.word_index,
        word_id=params.word_id,
        region_id=params.region_id,
        bbox=params.bbox,
        img_width=img.width,
        img_height=img.height,
    )
    if isinstance(target, JSONResponse):
        return target

    left = max(0, target[0] - params.padding)
    top = max(0, target[1] - params.padding)
    right = min(img.width, target[2] + params.padding)
    bottom = min(img.height, target[3] + params.padding)
    if left >= right or top >= bottom:
        return _crop_error(
            400,
            "invalid_bbox",
            f"crop box ({left}, {top}, {right}, {bottom}) is empty "
            f"after clamping to {img.width}x{img.height}",
        )

    cropped = img.crop((left, top, right, bottom))
    if params.w is not None and cropped.width != params.w:
        new_h = max(1, int(cropped.height * params.w / cropped.width))
        if new_h > 8000:
            return _crop_error(
                400,
                "invalid_bbox",
                f"requested width {params.w} produces height {new_h} exceeding 8000 px limit",
            )
        cropped = cropped.resize((params.w, new_h))

    buf = io.BytesIO()
    if params.format == "png":
        cropped.save(buf, format="PNG")
        media_type = "image/png"
    else:
        cropped.save(buf, format="JPEG", quality=90)
        media_type = "image/jpeg"

    return Response(
        content=buf.getvalue(),
        media_type=media_type,
        headers={
            "Cache-Control": "no-store",
            "X-Crop-Box": f"{left},{top},{right},{bottom}",
            "X-Crop-Width": str(cropped.width),
            "X-Crop-Height": str(cropped.height),
        },
    )


class GlyphBulkMarkRequest(BaseModel):
    """``POST .../pages/{idx}/glyph-bulk-mark`` body — spec §6.2.

    Applies a recipe to all words on the page and optionally returns a dry-run
    preview without mutating state.
    """

    recipe: str  # "ct_substring" | "st_substring" | "long_s_typeset_era"
    skip_already_annotated: bool = True
    accept_predictions: bool = False
    dry_run: bool = False


class GlyphBulkMarkResponse(BaseModel):
    """``POST .../pages/{idx}/glyph-bulk-mark`` response — spec §6.2.

    ``page`` is ``None`` when ``dry_run=True`` (no state change).
    """

    affected_word_ids: list[str]
    skipped_word_ids: list[str]
    page: PagePayload | None = None


@router.post("/{page_index}/glyph-bulk-mark", response_model=GlyphBulkMarkResponse)
def glyph_bulk_mark(
    *,
    project_id: str,
    page_index: int,
    body: GlyphBulkMarkRequest,
    project_state: ProjectState = Depends(get_project_state),  # pyright: ignore[reportCallInDefaultInitializer]
    settings: Settings = Depends(get_settings),  # pyright: ignore[reportCallInDefaultInitializer]
    app_config: AppConfig = Depends(get_app_config),  # pyright: ignore[reportCallInDefaultInitializer]
    page_store: LabelerPageStore | None = Depends(get_page_store_optional),  # pyright: ignore[reportCallInDefaultInitializer]
) -> GlyphBulkMarkResponse | JSONResponse:
    """``POST .../pages/{idx}/glyph-bulk-mark`` — apply a glyph-mark recipe to the page.

    Runs synchronously (page-scope bulk is fast).  Dry-run returns preview
    counts without mutating state.

    Spec: ``specs/20-glyph-annotations.md`` §6.2.
    """
    err = _check_project_and_page(project_id, page_index, project_state)
    if err is not None:
        return err

    pstate = project_state.get_page_state(page_index)
    page = _resolve_page_object_for_pages(pstate)
    if pstate is None or page is None:
        return JSONResponse(
            status_code=400,
            content=ApiError(error="page_not_loaded", message="Page not loaded").model_dump(),
        )

    # Collect all words for bulk-mark processing
    word_dicts: list[dict[str, object]] = []
    for li, line in enumerate(page.lines):
        for wi, word in enumerate(line.words):
            gt = str(word.ground_truth_text or "")
            sidecar_key = f"{li}_{wi}"
            existing = pstate.glyph_annotations_map.get(sidecar_key)
            word_dicts.append(
                {
                    "gt": gt,
                    "line": li,
                    "word": wi,
                    "existing_annotations": existing,
                }
            )

    _valid_recipes = ("ct_substring", "st_substring", "long_s_typeset_era")
    if body.recipe not in _valid_recipes:
        return JSONResponse(
            status_code=422,
            content=ApiError(error="invalid_recipe", message=f"Unknown recipe: {body.recipe!r}").model_dump(),
        )

    params = GlyphBulkMarkParams(
        recipe=body.recipe,
        skip_already_annotated=body.skip_already_annotated,
        accept_predictions=body.accept_predictions,
        dry_run=body.dry_run,
    )
    result = apply_bulk_mark(word_dicts, params)

    page_payload_out: PagePayload | None = None
    if not body.dry_run:
        page_lock = project_state.get_page_lock(page_index)
        with page_lock:
            for pos, ann_dict in result.annotations.items():
                li, wi = pos
                sidecar_key = f"{li}_{wi}"
                pstate.glyph_annotations_map[sidecar_key] = ann_dict
            if result.annotations:
                pstate.generation += 1
                if not _save_to_store_best_effort(
                    pstate=pstate,
                    store=page_store,
                    changes=[
                        {
                            "type": "glyph_bulk_mark",
                            "recipe": body.recipe,
                            "affected_word_ids": [f"{li}_{wi}" for (li, wi) in result.affected_word_ids],
                        }
                    ],
                ):
                    return _store_persist_failed_response(page_id=pstate.page_id)
        page_payload_out = _page_payload(
            project_id=project_id,
            page_index=page_index,
            project_state=project_state,
            settings=settings,
            app_config=app_config,
            page_store=page_store,
        )

    affected = [f"{li}_{wi}" for (li, wi) in result.affected_word_ids]
    skipped = [f"{li}_{wi}" for (li, wi) in result.skipped_word_ids]

    # Return the declared response_model directly (not a hand-built
    # JSONResponse dict): FastAPI's response_model then validates and
    # serializes it, correctly handling non-JSON-native nested fields
    # (e.g. ``page.page_record.page_id: UUID``) the way the jobs API's
    # wire-shape fix does (``JobRunner.to_public_job`` callers).
    return GlyphBulkMarkResponse(
        affected_word_ids=affected,
        skipped_word_ids=skipped,
        page=page_payload_out,
    )


def _resolve_page_object_for_pages(pstate: PageState | None) -> Page | None:
    """Resolve page object for pages.py handlers (mirrors words.py helper).

    After the event-store adoption (M5b), the OCR lane stores a live
    ``Page`` directly in ``PageLoadOutcome.payload``.  Returns it if
    the payload has a ``.lines`` attribute (duck-typed, so test stubs work).
    Returns ``None`` when payload is absent or not a Page-like object.
    """
    if pstate is None or pstate.page_record is None:
        return None
    payload_obj = pstate.page_record.payload
    if payload_obj is None:
        return None

    # OCR lane: payload IS the live Page (or a duck-typed test stub).
    if isinstance(payload_obj, Page) or hasattr(payload_obj, "lines"):
        from typing import cast as _cast

        return _cast("Page", payload_obj)

    return None


class StyleProposalView(BaseModel):
    """One style proposal on a page joined with its latest human decision."""

    proposal_id: str
    run_id: str
    page_index: int
    line_index: int
    word_index: int
    word_id: str | None = None
    predicted_label: str
    confidence: float
    source: str
    disposition: str | None = None
    applied_label: str | None = None
    decided_at: str | None = None


class StyleProposalsResponse(BaseModel):
    """All style proposals for a page, with their latest decisions."""

    page_index: int
    proposals: list[StyleProposalView]


class StyleDecisionRequest(BaseModel):
    """Record a human decision on a style proposal."""

    run_id: str
    disposition: StyleDisposition
    applied_label: str | None = None
    actor: str = "default"


class StyleDecisionResponse(BaseModel):
    """The recorded style decision."""

    decision_id: str
    run_id: str
    proposal_id: str
    disposition: StyleDisposition
    applied_label: str | None = None
    actor: str
    decided_at: str


@router.get(
    "/{page_index}/style-proposals",
    response_model=StyleProposalsResponse,
    operation_id="get_page_style_proposals",
)
def get_page_style_proposals(
    project_id: str,
    page_index: int,
    project_state: ProjectState = Depends(get_project_state),
) -> JSONResponse | StyleProposalsResponse:
    """List font/italic style proposals for one page with their latest decisions."""
    err = _check_project_and_page(project_id, page_index, project_state)
    if err is not None:
        return err
    project = project_state.loaded_project
    assert project is not None

    raw_proposals = StyleProposalLog(project.project_root).proposals_for_page(page_index)
    latest_decisions = StyleDecisionLog(project.project_root).latest_by_proposal()
    items: list[StyleProposalView] = []
    for p in raw_proposals:
        dec = latest_decisions.get((p.proposal_id, p.run_id))
        items.append(
            StyleProposalView(
                proposal_id=p.proposal_id,
                run_id=p.run_id,
                page_index=p.page_index,
                line_index=p.line_index,
                word_index=p.word_index,
                word_id=p.word_id,
                predicted_label=p.predicted_label,
                confidence=p.confidence,
                source=p.source,
                disposition=dec.disposition.value if dec is not None else None,
                applied_label=dec.applied_label if dec is not None else None,
                decided_at=dec.decided_at if dec is not None else None,
            )
        )
    return StyleProposalsResponse(page_index=page_index, proposals=items)


@router.post(
    "/{page_index}/style-proposals/{proposal_id}/decision",
    response_model=StyleDecisionResponse,
    operation_id="decide_page_style_proposal",
)
def decide_page_style_proposal(
    project_id: str,
    page_index: int,
    proposal_id: str,
    body: StyleDecisionRequest,
    project_state: ProjectState = Depends(get_project_state),
) -> JSONResponse | StyleDecisionResponse:
    """Append a human decision for a style proposal on ``page_index``."""
    err = _check_project_and_page(project_id, page_index, project_state)
    if err is not None:
        return err
    project = project_state.loaded_project
    assert project is not None

    page_proposals = StyleProposalLog(project.project_root).proposals_for_page(page_index, run_id=body.run_id)
    if not any(p.proposal_id == proposal_id for p in page_proposals):
        return JSONResponse(
            status_code=404,
            content=ApiError(
                error="style_proposal_not_found",
                message=f"style proposal not found: {proposal_id} (run_id={body.run_id})",
            ).model_dump(),
        )

    from datetime import UTC, datetime
    from uuid import uuid4

    try:
        decision = StyleDecision(
            decision_id=f"sdec-{uuid4().hex[:12]}",
            run_id=body.run_id,
            proposal_id=proposal_id,
            disposition=body.disposition,
            applied_label=body.applied_label,
            actor=body.actor,
            decided_at=datetime.now(UTC).isoformat(),
        )
    except ValueError as exc:
        return JSONResponse(
            status_code=422,
            content=ApiError(error="invalid_style_decision", message=str(exc)).model_dump(),
        )

    StyleDecisionLog(project.project_root).append(decision)
    return StyleDecisionResponse(
        decision_id=decision.decision_id,
        run_id=decision.run_id,
        proposal_id=decision.proposal_id,
        disposition=decision.disposition,
        applied_label=decision.applied_label,
        actor=decision.actor,
        decided_at=decision.decided_at,
    )


def install_pages_router(app) -> None:  # type: ignore[no-untyped-def]
    """Register the pages router. Called from ``bootstrap.build_app``."""
    app.include_router(router)


__all__ = [
    "ConfirmPageKindRequest",
    "ErasePixelsRequest",
    "GlyphBulkMarkRequest",
    "GlyphBulkMarkResponse",
    "PageHistoryInfo",
    "PageKindProposalView",
    "PagePayload",
    "ReloadOCRRequest",
    "ReloadOCRResponse",
    "RematchGtRequest",
    "RotatePageRequest",
    "RotatePageResponse",
    "SaveFailure",
    "SavePageRequest",
    "SavePageResponse",
    "SaveProjectResponse",
    "StyleDecisionRequest",
    "StyleDecisionResponse",
    "StyleProposalView",
    "StyleProposalsResponse",
    "UpdateSelectionRequest",
    "_build_history_info",
    "_build_image_url",
    "_build_provenance_summary",
    "_image_digest_for_page",
    "_image_drift_for_page",
    "_page_payload",
    "_prefetch_adjacent_pages",
    "_render_plaintext",
    "_resolve_regions_and_proposals",
    "get_page_crop",
    "get_page_image",
    "install_pages_router",
    "router",
]
