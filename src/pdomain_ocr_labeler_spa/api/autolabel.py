"""``/api/projects/{project_id}/autolabel/*`` — multi-model consensus auto-labeling API."""

from __future__ import annotations

import uuid
from typing import TYPE_CHECKING

from fastapi import APIRouter, Depends, Query
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field, model_validator

from ..core.autolabel.models import (
    ConsensusPageKind,
    ConsensusRegion,
    ConsensusWord,
    DisagreementItem,
    DisagreementReason,
    DisagreementTargetKind,
    ProposalStatus,
)
from ..core.autolabel.proposal_store import (
    AutolabelProposalRecord,
    AutolabelProposalStore,
    EvalSplitProtectedError,
    apply_consensus_to_page_store,
)
from ..core.jobs import JobRunner
from ..core.label_provenance import ProvenanceTier, current_review_write
from ..core.persistence.page_store import LabelerPageStore
from ..core.project_state import ProjectState
from .dependencies import get_job_runner, get_page_store_optional, get_project_state
from .middleware.error_handler import ApiError

if TYPE_CHECKING:
    from fastapi import FastAPI

    from ..adapters.vision_llm.protocol import NormalizedBBox

router = APIRouter(prefix="/api/projects", tags=["autolabel"])


# ── Wire models ─────────────────────────────────────────────────────────


class NormalizedBBoxModel(BaseModel):
    x0: float
    y0: float
    x1: float
    y1: float


class AutolabelTaskFlagsModel(BaseModel):
    ocr: bool = True
    layout: bool = True
    page_kind: bool = True


class AutolabelRunRequest(BaseModel):
    """Request body for ``POST /api/projects/{project_id}/autolabel/run``."""

    models: list[str] = Field(..., min_length=1)
    page_indices: list[int] | None = None
    agreement_threshold: float = Field(default=0.85, gt=0.0, le=1.0)
    min_models: int = Field(default=2, ge=1)
    auto_apply: bool = False
    enable_book_context: bool = True
    tasks: AutolabelTaskFlagsModel = Field(default_factory=AutolabelTaskFlagsModel)
    run_id: str | None = None

    @model_validator(mode="after")
    def _validate_quorum(self) -> AutolabelRunRequest:
        cleaned = [m.strip() for m in self.models if m.strip()]
        if not cleaned:
            raise ValueError("models must contain at least one non-empty model spec")
        self.models = cleaned
        if self.auto_apply:
            if len(cleaned) < 2:
                raise ValueError("auto_apply requires at least 2 distinct vision models")
            if self.min_models < 2:
                raise ValueError("auto_apply requires min_models >= 2")
        return self


class AutolabelRunResponse(BaseModel):
    """``202 Accepted`` response when an autolabel job is enqueued."""

    job_id: str
    run_id: str
    project_id: str
    status: str = "queued"


class ConsensusWordModel(BaseModel):
    text: str
    bbox: NormalizedBBoxModel
    confidence: float
    agreement_score: float
    supporting_models: list[str]


class ConsensusRegionModel(BaseModel):
    role: str
    bbox: NormalizedBBoxModel
    confidence: float
    agreement_score: float
    supporting_models: list[str]
    text: str = ""


class ConsensusPageKindModel(BaseModel):
    kind: str
    confidence: float
    agreement_score: float
    supporting_models: list[str]


class ModelCandidateOutputModel(BaseModel):
    model_id: str
    text: str = ""
    role: str | None = None
    page_kind: str | None = None
    bbox: NormalizedBBoxModel | None = None
    confidence: float = 0.0


class DisagreementItemModel(BaseModel):
    disagreement_id: str
    page_idx: int
    proposal_id: str
    target_kind: DisagreementTargetKind
    reason: DisagreementReason
    agreement_score: float
    bbox: NormalizedBBoxModel | None = None
    candidates: list[ModelCandidateOutputModel] = Field(default_factory=list)
    detail: str = ""


class AutolabelProposalModel(BaseModel):
    proposal_id: str
    run_id: str
    page_idx: int
    model_ids: list[str]
    status: ProposalStatus
    can_auto_apply: bool
    agreement_score: float
    created_at: str
    words: list[ConsensusWordModel] = Field(default_factory=list)
    regions: list[ConsensusRegionModel] = Field(default_factory=list)
    page_kind: ConsensusPageKindModel | None = None
    disagreements: list[DisagreementItemModel] = Field(default_factory=list)
    applied_at: str | None = None
    applied_actor: str | None = None
    provenance_tier: str | None = None
    detail: str = ""


class AutolabelProposalsResponse(BaseModel):
    project_id: str
    proposals: list[AutolabelProposalModel]
    total: int


class AutolabelDisagreementsResponse(BaseModel):
    project_id: str
    disagreements: list[DisagreementItemModel]
    total: int


class AutolabelApplyRequest(BaseModel):
    actor: str | None = None
    provenance_tier: ProvenanceTier | None = None


class AutolabelApplyResponse(BaseModel):
    proposal_id: str
    run_id: str
    page_idx: int
    status: ProposalStatus
    provenance_tier: str
    actor: str


# ── Converters ──────────────────────────────────────────────────────────


def _bbox_model(bbox: NormalizedBBox) -> NormalizedBBoxModel:
    return NormalizedBBoxModel(x0=bbox.x0, y0=bbox.y0, x1=bbox.x1, y1=bbox.y1)


def _word_model(word: ConsensusWord) -> ConsensusWordModel:
    return ConsensusWordModel(
        text=word.text,
        bbox=_bbox_model(word.bbox),
        confidence=word.confidence,
        agreement_score=word.agreement_score,
        supporting_models=list(word.supporting_models),
    )


def _region_model(region: ConsensusRegion) -> ConsensusRegionModel:
    return ConsensusRegionModel(
        role=region.role.value,
        bbox=_bbox_model(region.bbox),
        confidence=region.confidence,
        agreement_score=region.agreement_score,
        supporting_models=list(region.supporting_models),
        text=region.text,
    )


def _page_kind_model(pk: ConsensusPageKind | None) -> ConsensusPageKindModel | None:
    if pk is None:
        return None
    return ConsensusPageKindModel(
        kind=pk.kind.value,
        confidence=pk.confidence,
        agreement_score=pk.agreement_score,
        supporting_models=list(pk.supporting_models),
    )


def disagreement_to_model(item: DisagreementItem) -> DisagreementItemModel:
    """Convert a domain ``DisagreementItem`` into its HTTP wire model."""
    return DisagreementItemModel(
        disagreement_id=item.disagreement_id,
        page_idx=item.page_idx,
        proposal_id=item.proposal_id,
        target_kind=item.target_kind,
        reason=item.reason,
        agreement_score=item.agreement_score,
        bbox=_bbox_model(item.bbox) if item.bbox is not None else None,
        candidates=[
            ModelCandidateOutputModel(
                model_id=out.model_id,
                text=out.text,
                role=out.role.value if out.role is not None else None,
                page_kind=out.page_kind.value if out.page_kind is not None else None,
                bbox=_bbox_model(out.bbox) if out.bbox is not None else None,
                confidence=out.confidence,
            )
            for out in item.candidates
        ],
        detail=item.detail,
    )


def _proposal_model(record: AutolabelProposalRecord) -> AutolabelProposalModel:
    return AutolabelProposalModel(
        proposal_id=record.proposal_id,
        run_id=record.run_id,
        page_idx=record.page_idx,
        model_ids=list(record.model_ids),
        status=record.status,
        can_auto_apply=record.can_auto_apply,
        agreement_score=record.agreement_score,
        created_at=record.created_at,
        words=[_word_model(w) for w in record.words],
        regions=[_region_model(r) for r in record.regions],
        page_kind=_page_kind_model(record.page_kind),
        disagreements=[disagreement_to_model(d) for d in record.disagreements],
        applied_at=record.applied_at,
        applied_actor=record.applied_actor,
        provenance_tier=record.provenance_tier,
        detail=record.detail,
    )


def _project_not_found(project_id: str) -> JSONResponse:
    return JSONResponse(
        status_code=404,
        content=ApiError(
            error="project_not_found",
            message=f"project not found: {project_id}",
        ).model_dump(),
    )


# ── Routes ──────────────────────────────────────────────────────────────


@router.post(
    "/{project_id}/autolabel/run",
    status_code=202,
    response_model=AutolabelRunResponse,
    operation_id="run_autolabel",
)
async def run_autolabel(
    project_id: str,
    body: AutolabelRunRequest,
    project_state: ProjectState = Depends(get_project_state),
    runner: JobRunner = Depends(get_job_runner),
) -> JSONResponse:
    """Validate and enqueue a multi-model consensus auto-labeling job."""
    project = project_state.loaded_project
    if project is None or project.project_id != project_id:
        return _project_not_found(project_id)

    total_pages = project.total_pages
    if body.page_indices is not None:
        for idx in body.page_indices:
            if idx < 0 or idx >= total_pages:
                return JSONResponse(
                    status_code=400,
                    content=ApiError(
                        error="page_index_out_of_range",
                        message=f"page_idx {idx} is out of range for a book of {total_pages} pages",
                    ).model_dump(),
                )

    run_id = (
        body.run_id.strip()
        if body.run_id is not None and body.run_id.strip()
        else f"autolabel-{uuid.uuid4().hex[:12]}"
    )

    payload: dict[str, object] = {
        "project_id": project_id,
        "models": list(body.models),
        "agreement_threshold": body.agreement_threshold,
        "min_models": body.min_models,
        "auto_apply": body.auto_apply,
        "enable_book_context": body.enable_book_context,
        "tasks": body.tasks.model_dump(),
        "run_id": run_id,
    }
    if body.page_indices is not None:
        payload["page_indices"] = list(body.page_indices)

    job_id = runner.submit(
        "autolabel",
        project_id=project_id,
        payload=payload,
    )
    response = AutolabelRunResponse(
        job_id=job_id,
        run_id=run_id,
        project_id=project_id,
        status="queued",
    )
    return JSONResponse(status_code=202, content=response.model_dump(mode="json"))


@router.get(
    "/{project_id}/autolabel/proposals",
    response_model=AutolabelProposalsResponse,
    operation_id="list_autolabel_proposals",
)
def list_autolabel_proposals(
    project_id: str,
    page_idx: int | None = Query(default=None, ge=0),
    run_id: str | None = Query(default=None),
    status: ProposalStatus | None = Query(default=None),
    project_state: ProjectState = Depends(get_project_state),
) -> JSONResponse:
    """List append-only autolabel proposals filtered by page, run, or status."""
    project = project_state.loaded_project
    if project is None or project.project_id != project_id:
        return _project_not_found(project_id)

    store = AutolabelProposalStore(project.project_root)
    records = store.proposals(page_idx=page_idx, run_id=run_id, status=status)
    response = AutolabelProposalsResponse(
        project_id=project_id,
        proposals=[_proposal_model(r) for r in records],
        total=len(records),
    )
    return JSONResponse(status_code=200, content=response.model_dump(mode="json"))


@router.get(
    "/{project_id}/autolabel/disagreements",
    response_model=AutolabelDisagreementsResponse,
    operation_id="list_autolabel_disagreements",
)
def list_autolabel_disagreements(
    project_id: str,
    page_idx: int | None = Query(default=None, ge=0),
    run_id: str | None = Query(default=None),
    project_state: ProjectState = Depends(get_project_state),
) -> JSONResponse:
    """Return unresolved autolabel disagreements for the project or a specific run."""
    project = project_state.loaded_project
    if project is None or project.project_id != project_id:
        return _project_not_found(project_id)

    store = AutolabelProposalStore(project.project_root)
    items = store.disagreements(page_idx=page_idx, run_id=run_id)
    response = AutolabelDisagreementsResponse(
        project_id=project_id,
        disagreements=[disagreement_to_model(item) for item in items],
        total=len(items),
    )
    return JSONResponse(status_code=200, content=response.model_dump(mode="json"))


@router.post(
    "/{project_id}/autolabel/proposals/{proposal_id}/apply",
    response_model=AutolabelApplyResponse,
    operation_id="apply_autolabel_proposal",
)
def apply_autolabel_proposal(
    project_id: str,
    proposal_id: str,
    body: AutolabelApplyRequest | None = None,
    project_state: ProjectState = Depends(get_project_state),
    page_store: LabelerPageStore | None = Depends(get_page_store_optional),
) -> JSONResponse:
    """Explicitly apply a reviewed proposal through the provenance-guarded page store."""
    project = project_state.loaded_project
    if project is None or project.project_id != project_id:
        return _project_not_found(project_id)

    store = AutolabelProposalStore(project.project_root)
    proposal = store.get_proposal(proposal_id)
    if proposal is None:
        return JSONResponse(
            status_code=404,
            content=ApiError(
                error="proposal_not_found",
                message=f"autolabel proposal not found: {proposal_id}",
            ).model_dump(),
        )

    incoming = current_review_write()
    tier: ProvenanceTier = (
        body.provenance_tier
        if body is not None and body.provenance_tier is not None
        else (incoming.provenance_tier if incoming is not None else "llm_silver")
    )
    actor = (
        body.actor
        if body is not None and body.actor is not None
        else (incoming.actor if incoming is not None else None)
    )

    page_state = project_state.get_page_state(proposal.page_idx)
    page_id = getattr(page_state, "page_id", None) if page_state is not None else None
    page_obj = getattr(page_state, "page_model", None) if page_state is not None else None

    try:
        provenance = apply_consensus_to_page_store(
            project_root=project.project_root,
            proposal=proposal,
            page_store=page_store,
            page_id=page_id,
            page=page_obj,
            actor=actor,
            provenance_tier=tier,
        )
    except EvalSplitProtectedError as exc:
        return JSONResponse(
            status_code=409,
            content=ApiError(
                error="eval_split_protected",
                message=str(exc),
            ).model_dump(),
        )

    updated = store.get_proposal(proposal_id)
    resolved_actor = (
        updated.applied_actor
        if updated is not None and updated.applied_actor is not None
        else (actor or "autolabel")
    )
    response = AutolabelApplyResponse(
        proposal_id=proposal.proposal_id,
        run_id=proposal.run_id,
        page_idx=proposal.page_idx,
        status=updated.status if updated is not None else "auto_applied",
        provenance_tier=provenance.provenance_tier or tier,
        actor=resolved_actor,
    )
    return JSONResponse(status_code=200, content=response.model_dump(mode="json"))


def install_autolabel_router(app: FastAPI) -> None:
    """Register the autolabel router. Called from ``bootstrap.build_app``."""
    app.include_router(router)


__all__ = [
    "AutolabelApplyRequest",
    "AutolabelApplyResponse",
    "AutolabelDisagreementsResponse",
    "AutolabelProposalModel",
    "AutolabelProposalsResponse",
    "AutolabelRunRequest",
    "AutolabelRunResponse",
    "DisagreementItemModel",
    "disagreement_to_model",
    "install_autolabel_router",
    "router",
]
