"""Append-only proposal store and provenance/eval-split guard for auto-labeling.

All raw model candidates, consensus verdicts, and status transitions are
appended as immutable JSONL records to ``.pd-pages/autolabel-proposals.jsonl``.
This module never mutates page blobs directly — controlled apply goes through
``save_page_content_to_store`` with explicit ``llm_silver`` provenance and
strict refusal on sealed ``validation`` or ``test`` eval pages.
"""

from __future__ import annotations

import fcntl
import json
import logging
import os
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, ClassVar, Protocol, runtime_checkable

from pdomain_book_contracts.annotation import PageKind, RegionRole

from pdomain_ocr_labeler_spa.adapters.vision_llm.protocol import (
    BookContextSummary,
    NormalizedBBox,
    VisionLabelResponse,
    VisionPageKindCandidate,
    VisionParseWarnings,
    VisionRegionCandidate,
    VisionWordCandidate,
)
from pdomain_ocr_labeler_spa.core.autolabel.models import (
    ConsensusPageKind,
    ConsensusRegion,
    ConsensusWord,
    DisagreementItem,
    DisagreementReason,
    DisagreementTargetKind,
    ModelCandidateOutput,
    PageConsensusResult,
    ProposalStatus,
)
from pdomain_ocr_labeler_spa.core.label_provenance import (
    DatasetSplit,
    LabelProvenanceLog,
    PageProvenance,
    ProvenanceIsolationError,
    ProvenanceTier,
    ReviewWrite,
)

if TYPE_CHECKING:
    from uuid import UUID

    from pdomain_ocr_labeler_spa.core.persistence.page_store import LabelerPageStore

log = logging.getLogger(__name__)

_EVAL_SPLITS: frozenset[str] = frozenset({"validation", "test"})
_ACTOR_LIMIT = 128

_PROPOSAL_STATUSES: frozenset[str] = frozenset(
    {
        "proposed",
        "auto_applied",
        "disagreed",
        "rejected",
        "needs_review",
        "refused_sealed_eval",
    }
)
_DISAGREEMENT_REASONS: frozenset[str] = frozenset(
    {
        "text_mismatch",
        "bbox_shift",
        "label_conflict",
        "missing_detection",
        "low_confidence",
        "single_model_only",
    }
)
_DISAGREEMENT_TARGET_KINDS: frozenset[str] = frozenset({"word", "region", "page_kind", "page"})


class EvalSplitProtectedError(ProvenanceIsolationError):
    """Raised when an auto-label write or apply targets a sealed eval page."""

    def __init__(self, *, page_idx: int, eval_role: DatasetSplit) -> None:
        self.page_idx = page_idx
        self.eval_role = eval_role
        super().__init__(
            f"Page {page_idx} belongs to sealed human-gold eval split {eval_role!r} "
            "and refuses auto-label proposals or llm_silver writes"
        )


def assert_page_not_sealed_eval(project_root: Path, page_idx: int) -> PageProvenance:
    """Verify ``page_idx`` is not sealed as ``validation`` or ``test`` eval.

    Raises :class:`EvalSplitProtectedError` if the page is sealed.
    """
    state = LabelProvenanceLog(project_root).page_state(page_idx)
    if state.eval_role in _EVAL_SPLITS:
        assert state.eval_role is not None
        raise EvalSplitProtectedError(page_idx=page_idx, eval_role=state.eval_role)
    return state


def build_llm_silver_review_write(
    *,
    model_ids: Sequence[str],
    proposal_id: str,
    actor: str | None = None,
) -> ReviewWrite:
    """Build a ``ReviewWrite`` stamped with ``llm_silver`` provenance and ``train`` role."""
    if actor is not None and actor.strip():
        raw_actor = actor.strip()
    else:
        models_part = ",".join(sorted({m.strip() for m in model_ids if m.strip()}))
        raw_actor = f"autolabel:{models_part}:{proposal_id}" if models_part else f"autolabel:{proposal_id}"
    sanitized = raw_actor.replace("\r", "").replace("\n", "").replace("\x00", "")[:_ACTOR_LIMIT]
    if not sanitized:
        sanitized = "autolabel"
    return ReviewWrite(actor=sanitized, provenance_tier="llm_silver", eval_role="train")


@dataclass(frozen=True, slots=True)
class AutolabelRunRecord:
    """Immutable run-header record appended to ``autolabel-proposals.jsonl``."""

    run_id: str
    project_id: str
    model_ids: tuple[str, ...]
    page_indices: tuple[int, ...]
    auto_apply: bool
    agreement_threshold: float
    created_at: str
    book_context: BookContextSummary | None = None

    def to_dict(self) -> dict[str, object]:
        payload: dict[str, object] = {
            "run_id": self.run_id,
            "project_id": self.project_id,
            "model_ids": list(self.model_ids),
            "page_indices": list(self.page_indices),
            "auto_apply": self.auto_apply,
            "agreement_threshold": self.agreement_threshold,
            "created_at": self.created_at,
            "book_context": _book_context_to_dict(self.book_context),
        }
        return payload

    @classmethod
    def from_dict(cls, data: Mapping[str, object]) -> AutolabelRunRecord:
        return cls(
            run_id=_req_str(data, "run_id"),
            project_id=_req_str(data, "project_id"),
            model_ids=_str_tuple(data.get("model_ids")),
            page_indices=_int_tuple(data.get("page_indices")),
            auto_apply=_req_bool(data, "auto_apply"),
            agreement_threshold=_req_float(data, "agreement_threshold"),
            created_at=_req_str(data, "created_at"),
            book_context=_book_context_from_obj(data.get("book_context")),
        )


@dataclass(frozen=True, slots=True)
class AutolabelProposalRecord:
    """Immutable per-page consensus proposal record in ``autolabel-proposals.jsonl``."""

    proposal_id: str
    run_id: str
    page_idx: int
    model_ids: tuple[str, ...]
    status: ProposalStatus
    can_auto_apply: bool
    agreement_score: float
    created_at: str
    words: tuple[ConsensusWord, ...] = ()
    regions: tuple[ConsensusRegion, ...] = ()
    page_kind: ConsensusPageKind | None = None
    disagreements: tuple[DisagreementItem, ...] = ()
    raw_responses: tuple[VisionLabelResponse, ...] = ()
    applied_at: str | None = None
    applied_actor: str | None = None
    provenance_tier: str | None = None
    detail: str = ""

    @classmethod
    def from_consensus(
        cls,
        *,
        run_id: str,
        consensus: PageConsensusResult,
        raw_responses: Sequence[VisionLabelResponse] = (),
        created_at: str | None = None,
        detail: str = "",
    ) -> AutolabelProposalRecord:
        return cls(
            proposal_id=consensus.proposal_id,
            run_id=run_id,
            page_idx=consensus.page_idx,
            model_ids=consensus.model_ids,
            status=consensus.status,
            can_auto_apply=consensus.can_auto_apply,
            agreement_score=consensus.agreement_score,
            created_at=created_at or datetime.now(UTC).isoformat(),
            words=consensus.words,
            regions=consensus.regions,
            page_kind=consensus.page_kind,
            disagreements=consensus.disagreements,
            raw_responses=tuple(raw_responses),
            detail=detail,
        )

    def to_dict(self) -> dict[str, object]:
        return {
            "proposal_id": self.proposal_id,
            "run_id": self.run_id,
            "page_idx": self.page_idx,
            "model_ids": list(self.model_ids),
            "status": self.status,
            "can_auto_apply": self.can_auto_apply,
            "agreement_score": self.agreement_score,
            "created_at": self.created_at,
            "words": [_consensus_word_to_dict(w) for w in self.words],
            "regions": [_consensus_region_to_dict(r) for r in self.regions],
            "page_kind": _consensus_page_kind_to_dict(self.page_kind),
            "disagreements": [_disagreement_to_dict(d) for d in self.disagreements],
            "raw_responses": [_vision_response_to_dict(r) for r in self.raw_responses],
            "applied_at": self.applied_at,
            "applied_actor": self.applied_actor,
            "provenance_tier": self.provenance_tier,
            "detail": self.detail,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, object]) -> AutolabelProposalRecord:
        return cls(
            proposal_id=_req_str(data, "proposal_id"),
            run_id=_req_str(data, "run_id"),
            page_idx=_req_int(data, "page_idx"),
            model_ids=_str_tuple(data.get("model_ids")),
            status=_parse_proposal_status(_req_str(data, "status")),
            can_auto_apply=_req_bool(data, "can_auto_apply"),
            agreement_score=_req_float(data, "agreement_score"),
            created_at=_req_str(data, "created_at"),
            words=_parse_consensus_words(data.get("words")),
            regions=_parse_consensus_regions(data.get("regions")),
            page_kind=_parse_consensus_page_kind(data.get("page_kind")),
            disagreements=_parse_disagreements(data.get("disagreements")),
            raw_responses=_parse_vision_responses(data.get("raw_responses")),
            applied_at=_opt_str(data.get("applied_at")),
            applied_actor=_opt_str(data.get("applied_actor")),
            provenance_tier=_opt_str(data.get("provenance_tier")),
            detail=_opt_str(data.get("detail")) or "",
        )


@dataclass(frozen=True, slots=True)
class AutolabelStatusEvent:
    """Append-only status transition record for an existing proposal."""

    proposal_id: str
    run_id: str
    page_idx: int
    status: ProposalStatus
    recorded_at: str
    actor: str | None = None
    provenance_tier: str | None = None
    detail: str = ""

    def to_dict(self) -> dict[str, object]:
        return {
            "proposal_id": self.proposal_id,
            "run_id": self.run_id,
            "page_idx": self.page_idx,
            "status": self.status,
            "recorded_at": self.recorded_at,
            "actor": self.actor,
            "provenance_tier": self.provenance_tier,
            "detail": self.detail,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, object]) -> AutolabelStatusEvent:
        return cls(
            proposal_id=_req_str(data, "proposal_id"),
            run_id=_req_str(data, "run_id"),
            page_idx=_req_int(data, "page_idx"),
            status=_parse_proposal_status(_req_str(data, "status")),
            recorded_at=_req_str(data, "recorded_at"),
            actor=_opt_str(data.get("actor")),
            provenance_tier=_opt_str(data.get("provenance_tier")),
            detail=_opt_str(data.get("detail")) or "",
        )


class AutolabelProposalStore:
    """Append-only per-project JSONL store at ``.pd-pages/autolabel-proposals.jsonl``."""

    _RELATIVE_PATH: ClassVar[Path] = Path(".pd-pages") / "autolabel-proposals.jsonl"

    def __init__(self, project_root: Path) -> None:
        self._path = Path(project_root) / self._RELATIVE_PATH

    @property
    def path(self) -> Path:
        """On-disk JSONL path."""
        return self._path

    def _append(self, records: Sequence[Mapping[str, object]]) -> None:
        if not records:
            return
        self._path.parent.mkdir(parents=True, exist_ok=True)
        payload = "".join(json.dumps(record, sort_keys=True) + "\n" for record in records).encode("utf-8")
        fd = os.open(self._path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o644)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            os.write(fd, payload)
            os.fsync(fd)
        finally:
            os.close(fd)

    def append_run(self, run: AutolabelRunRecord) -> None:
        """Append one run header record."""
        self._append([{"kind": "run", "record": run.to_dict()}])

    def append_proposal(self, proposal: AutolabelProposalRecord) -> None:
        """Append one per-page proposal record."""
        self._append([{"kind": "proposal", "record": proposal.to_dict()}])

    def append_status_event(self, event: AutolabelStatusEvent) -> None:
        """Append one status transition event without rewriting earlier lines."""
        self._append([{"kind": "status_event", "record": event.to_dict()}])

    def _read_entries(self) -> list[tuple[int, dict[str, object]]]:
        if not self._path.exists():
            return []
        entries: list[tuple[int, dict[str, object]]] = []
        with self._path.open("r", encoding="utf-8") as handle:
            for line_number, line in enumerate(handle, start=1):
                stripped = line.strip()
                if not stripped:
                    continue
                try:
                    loaded: object = json.loads(stripped)
                except json.JSONDecodeError:
                    log.warning(
                        "autolabel-proposals.jsonl: skipping malformed line %d",
                        line_number,
                    )
                    continue
                if isinstance(loaded, dict):
                    entries.append(
                        (
                            line_number,
                            {k: v for k, v in loaded.items() if isinstance(k, str)},
                        )
                    )
                else:
                    log.warning(
                        "autolabel-proposals.jsonl: skipping non-object line %d",
                        line_number,
                    )
        return entries

    def runs(self) -> list[AutolabelRunRecord]:
        """Return every valid run header in append order."""
        found: list[AutolabelRunRecord] = []
        for line_number, entry in self._read_entries():
            if entry.get("kind") != "run":
                continue
            record = entry.get("record")
            if not isinstance(record, dict):
                log.warning(
                    "autolabel-proposals.jsonl: skipping wrong-shaped run at line %d",
                    line_number,
                )
                continue
            try:
                found.append(AutolabelRunRecord.from_dict(record))
            except (KeyError, ValueError, TypeError):
                log.warning(
                    "autolabel-proposals.jsonl: skipping invalid run at line %d",
                    line_number,
                )
        return found

    def proposals(
        self,
        *,
        page_idx: int | None = None,
        run_id: str | None = None,
        status: ProposalStatus | None = None,
    ) -> list[AutolabelProposalRecord]:
        """Return proposals with any subsequent status events folded in."""
        ordered_ids: list[str] = []
        by_id: dict[str, AutolabelProposalRecord] = {}

        for line_number, entry in self._read_entries():
            kind = entry.get("kind")
            record = entry.get("record")
            if not isinstance(record, dict):
                continue
            if kind == "proposal":
                try:
                    proposal = AutolabelProposalRecord.from_dict(record)
                except (KeyError, ValueError, TypeError):
                    log.warning(
                        "autolabel-proposals.jsonl: skipping invalid proposal at line %d",
                        line_number,
                    )
                    continue
                if proposal.proposal_id not in by_id:
                    ordered_ids.append(proposal.proposal_id)
                by_id[proposal.proposal_id] = proposal
            elif kind == "status_event":
                try:
                    event = AutolabelStatusEvent.from_dict(record)
                except (KeyError, ValueError, TypeError):
                    log.warning(
                        "autolabel-proposals.jsonl: skipping invalid status_event at line %d",
                        line_number,
                    )
                    continue
                existing = by_id.get(event.proposal_id)
                if existing is not None:
                    by_id[event.proposal_id] = replace(
                        existing,
                        status=event.status,
                        applied_at=event.recorded_at
                        if event.status == "auto_applied"
                        else existing.applied_at,
                        applied_actor=event.actor if event.actor is not None else existing.applied_actor,
                        provenance_tier=event.provenance_tier
                        if event.provenance_tier is not None
                        else existing.provenance_tier,
                        detail=event.detail or existing.detail,
                    )

        results: list[AutolabelProposalRecord] = []
        for pid in ordered_ids:
            proposal = by_id[pid]
            if page_idx is not None and proposal.page_idx != page_idx:
                continue
            if run_id is not None and proposal.run_id != run_id:
                continue
            if status is not None and proposal.status != status:
                continue
            results.append(proposal)
        return results

    def get_proposal(self, proposal_id: str) -> AutolabelProposalRecord | None:
        """Look up a single proposal by ``proposal_id`` with status events folded."""
        for proposal in self.proposals():
            if proposal.proposal_id == proposal_id:
                return proposal
        return None

    def completed_page_indices(self, run_id: str) -> set[int]:
        """Return page indices already recorded for ``run_id`` (for resume)."""
        return {proposal.page_idx for proposal in self.proposals(run_id=run_id)}

    def disagreements(
        self,
        *,
        page_idx: int | None = None,
        run_id: str | None = None,
    ) -> list[DisagreementItem]:
        """Return unresolved disagreement items matching the optional filters."""
        items: list[DisagreementItem] = []
        for proposal in self.proposals(page_idx=page_idx, run_id=run_id):
            if proposal.status in ("auto_applied", "rejected", "refused_sealed_eval"):
                continue
            items.extend(proposal.disagreements)
        return items


@runtime_checkable
class _MutablePageKind(Protocol):
    page_kind: PageKind


def apply_consensus_to_page_store(
    *,
    project_root: Path,
    proposal: AutolabelProposalRecord,
    page_store: LabelerPageStore | None = None,
    page_id: UUID | None = None,
    page: object | None = None,
    actor: str | None = None,
    provenance_tier: ProvenanceTier = "llm_silver",
) -> PageProvenance:
    """Apply a consensus proposal through the provenance-guarded page-store path.

    Refuses sealed ``validation`` or ``test`` eval pages with
    :class:`EvalSplitProtectedError`. Stamps ``llm_silver`` (or ``human_gold``
    when explicitly approved by a human actor) and records the contributing
    ``model_ids`` and ``proposal_id`` in the changelog / provenance log.
    """
    assert_page_not_sealed_eval(project_root, proposal.page_idx)

    if provenance_tier == "llm_silver":
        review_write = build_llm_silver_review_write(
            model_ids=proposal.model_ids,
            proposal_id=proposal.proposal_id,
            actor=actor,
        )
    else:
        resolved_actor = (actor or "human").strip()[:_ACTOR_LIMIT] or "human"
        review_write = ReviewWrite(
            actor=resolved_actor,
            provenance_tier=provenance_tier,
            eval_role=None,
        )

    changes: list[dict[str, object]] = [
        {
            "kind": "autolabel_apply",
            "proposal_id": proposal.proposal_id,
            "run_id": proposal.run_id,
            "model_ids": list(proposal.model_ids),
            "agreement_score": proposal.agreement_score,
            "provenance_tier": review_write.provenance_tier,
            "word_count": len(proposal.words),
            "region_count": len(proposal.regions),
            "page_kind": proposal.page_kind.kind.value if proposal.page_kind is not None else None,
        }
    ]

    if page_store is not None and page_id is not None and page is not None:
        from pdomain_ocr_labeler_spa.core.page_state import save_page_content_to_store

        if proposal.page_kind is not None and isinstance(page, _MutablePageKind):
            page.page_kind = proposal.page_kind.kind

        save_page_content_to_store(
            page_id=page_id,
            page=page,
            store=page_store,
            changes=changes,
            review=review_write,
            page_index=proposal.page_idx,
            kind="autolabel",
        )
        provenance = LabelProvenanceLog(project_root).page_state(proposal.page_idx)
    else:
        provenance = LabelProvenanceLog(project_root).record(
            page_index=proposal.page_idx,
            kind="autolabel",
            write=review_write,
        )

    AutolabelProposalStore(project_root).append_status_event(
        AutolabelStatusEvent(
            proposal_id=proposal.proposal_id,
            run_id=proposal.run_id,
            page_idx=proposal.page_idx,
            status="auto_applied",
            recorded_at=datetime.now(UTC).isoformat(),
            actor=review_write.actor,
            provenance_tier=review_write.provenance_tier,
            detail=f"Applied via {review_write.provenance_tier}",
        )
    )
    return provenance


# ── Serialization helpers ────────────────────────────────────────────────


def _req_str(data: Mapping[str, object], key: str) -> str:
    val = data[key]
    if not isinstance(val, str):
        raise TypeError(f"{key} must be str")
    return val


def _opt_str(val: object) -> str | None:
    if val is None:
        return None
    if not isinstance(val, str):
        raise TypeError("expected str or None")
    return val


def _req_int(data: Mapping[str, object], key: str) -> int:
    val = data[key]
    if isinstance(val, bool) or not isinstance(val, int):
        raise TypeError(f"{key} must be int")
    return val


def _req_float(data: Mapping[str, object], key: str) -> float:
    val = data[key]
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        raise TypeError(f"{key} must be float")
    return float(val)


def _req_bool(data: Mapping[str, object], key: str) -> bool:
    val = data[key]
    if not isinstance(val, bool):
        raise TypeError(f"{key} must be bool")
    return val


def _str_tuple(val: object) -> tuple[str, ...]:
    if val is None:
        return ()
    if not isinstance(val, list):
        raise TypeError("expected list of str")
    out: list[str] = []
    for item in val:
        if not isinstance(item, str):
            raise TypeError("expected str element")
        out.append(item)
    return tuple(out)


def _int_tuple(val: object) -> tuple[int, ...]:
    if val is None:
        return ()
    if not isinstance(val, list):
        raise TypeError("expected list of int")
    out: list[int] = []
    for item in val:
        if isinstance(item, bool) or not isinstance(item, int):
            raise TypeError("expected int element")
        out.append(item)
    return tuple(out)


def _parse_proposal_status(raw: str) -> ProposalStatus:
    if raw == "proposed":
        return "proposed"
    if raw == "auto_applied":
        return "auto_applied"
    if raw == "disagreed":
        return "disagreed"
    if raw == "rejected":
        return "rejected"
    if raw == "needs_review":
        return "needs_review"
    if raw == "refused_sealed_eval":
        return "refused_sealed_eval"
    raise ValueError(f"unknown proposal status: {raw!r}")


def _parse_disagreement_reason(raw: str) -> DisagreementReason:
    if raw == "text_mismatch":
        return "text_mismatch"
    if raw == "bbox_shift":
        return "bbox_shift"
    if raw == "label_conflict":
        return "label_conflict"
    if raw == "missing_detection":
        return "missing_detection"
    if raw == "low_confidence":
        return "low_confidence"
    if raw == "single_model_only":
        return "single_model_only"
    raise ValueError(f"unknown disagreement reason: {raw!r}")


def _parse_target_kind(raw: str) -> DisagreementTargetKind:
    if raw == "word":
        return "word"
    if raw == "region":
        return "region"
    if raw == "page_kind":
        return "page_kind"
    if raw == "page":
        return "page"
    raise ValueError(f"unknown disagreement target_kind: {raw!r}")


def _bbox_to_dict(bbox: NormalizedBBox | None) -> dict[str, float] | None:
    if bbox is None:
        return None
    return {"x0": bbox.x0, "y0": bbox.y0, "x1": bbox.x1, "y1": bbox.y1}


def _bbox_from_obj(val: object) -> NormalizedBBox | None:
    if val is None:
        return None
    if not isinstance(val, dict):
        raise TypeError("bbox must be dict")
    return NormalizedBBox(
        x0=_req_float(val, "x0"),
        y0=_req_float(val, "y0"),
        x1=_req_float(val, "x1"),
        y1=_req_float(val, "y1"),
    )


def _book_context_to_dict(ctx: BookContextSummary | None) -> dict[str, object] | None:
    if ctx is None:
        return None
    return {
        "running_headers": list(ctx.running_headers),
        "running_footers": list(ctx.running_footers),
        "page_number_pattern": ctx.page_number_pattern,
        "chapter_headings": list(ctx.chapter_headings),
        "recurring_patterns": list(ctx.recurring_patterns),
        "notes": ctx.notes,
    }


def _book_context_from_obj(val: object) -> BookContextSummary | None:
    if val is None:
        return None
    if not isinstance(val, dict):
        raise TypeError("book_context must be dict")
    return BookContextSummary(
        running_headers=_str_tuple(val.get("running_headers")),
        running_footers=_str_tuple(val.get("running_footers")),
        page_number_pattern=_opt_str(val.get("page_number_pattern")) or "",
        chapter_headings=_str_tuple(val.get("chapter_headings")),
        recurring_patterns=_str_tuple(val.get("recurring_patterns")),
        notes=_opt_str(val.get("notes")) or "",
    )


def _consensus_word_to_dict(word: ConsensusWord) -> dict[str, object]:
    return {
        "text": word.text,
        "bbox": _bbox_to_dict(word.bbox),
        "confidence": word.confidence,
        "agreement_score": word.agreement_score,
        "supporting_models": list(word.supporting_models),
    }


def _parse_consensus_words(val: object) -> tuple[ConsensusWord, ...]:
    if val is None:
        return ()
    if not isinstance(val, list):
        raise TypeError("words must be list")
    out: list[ConsensusWord] = []
    for item in val:
        if not isinstance(item, dict):
            raise TypeError("word item must be dict")
        bbox = _bbox_from_obj(item.get("bbox"))
        if bbox is None:
            raise ValueError("word bbox is required")
        out.append(
            ConsensusWord(
                text=_req_str(item, "text"),
                bbox=bbox,
                confidence=_req_float(item, "confidence"),
                agreement_score=_req_float(item, "agreement_score"),
                supporting_models=_str_tuple(item.get("supporting_models")),
            )
        )
    return tuple(out)


def _consensus_region_to_dict(region: ConsensusRegion) -> dict[str, object]:
    return {
        "role": region.role.value,
        "bbox": _bbox_to_dict(region.bbox),
        "confidence": region.confidence,
        "agreement_score": region.agreement_score,
        "supporting_models": list(region.supporting_models),
        "text": region.text,
    }


def _parse_consensus_regions(val: object) -> tuple[ConsensusRegion, ...]:
    if val is None:
        return ()
    if not isinstance(val, list):
        raise TypeError("regions must be list")
    out: list[ConsensusRegion] = []
    for item in val:
        if not isinstance(item, dict):
            raise TypeError("region item must be dict")
        bbox = _bbox_from_obj(item.get("bbox"))
        if bbox is None:
            raise ValueError("region bbox is required")
        out.append(
            ConsensusRegion(
                role=RegionRole(_req_str(item, "role")),
                bbox=bbox,
                confidence=_req_float(item, "confidence"),
                agreement_score=_req_float(item, "agreement_score"),
                supporting_models=_str_tuple(item.get("supporting_models")),
                text=_opt_str(item.get("text")) or "",
            )
        )
    return tuple(out)


def _consensus_page_kind_to_dict(pk: ConsensusPageKind | None) -> dict[str, object] | None:
    if pk is None:
        return None
    return {
        "kind": pk.kind.value,
        "confidence": pk.confidence,
        "agreement_score": pk.agreement_score,
        "supporting_models": list(pk.supporting_models),
    }


def _parse_consensus_page_kind(val: object) -> ConsensusPageKind | None:
    if val is None:
        return None
    if not isinstance(val, dict):
        raise TypeError("page_kind must be dict")
    return ConsensusPageKind(
        kind=PageKind(_req_str(val, "kind")),
        confidence=_req_float(val, "confidence"),
        agreement_score=_req_float(val, "agreement_score"),
        supporting_models=_str_tuple(val.get("supporting_models")),
    )


def _candidate_to_dict(candidate: ModelCandidateOutput) -> dict[str, object]:
    return {
        "model_id": candidate.model_id,
        "text": candidate.text,
        "role": candidate.role.value if candidate.role is not None else None,
        "page_kind": candidate.page_kind.value if candidate.page_kind is not None else None,
        "bbox": _bbox_to_dict(candidate.bbox),
        "confidence": candidate.confidence,
    }


def _parse_candidates(val: object) -> tuple[ModelCandidateOutput, ...]:
    if val is None:
        return ()
    if not isinstance(val, list):
        raise TypeError("candidates must be list")
    out: list[ModelCandidateOutput] = []
    for item in val:
        if not isinstance(item, dict):
            raise TypeError("candidate must be dict")
        role_raw = _opt_str(item.get("role"))
        pk_raw = _opt_str(item.get("page_kind"))
        out.append(
            ModelCandidateOutput(
                model_id=_req_str(item, "model_id"),
                text=_opt_str(item.get("text")) or "",
                role=RegionRole(role_raw) if role_raw is not None else None,
                page_kind=PageKind(pk_raw) if pk_raw is not None else None,
                bbox=_bbox_from_obj(item.get("bbox")),
                confidence=_req_float(item, "confidence"),
            )
        )
    return tuple(out)


def _disagreement_to_dict(item: DisagreementItem) -> dict[str, object]:
    return {
        "disagreement_id": item.disagreement_id,
        "page_idx": item.page_idx,
        "proposal_id": item.proposal_id,
        "target_kind": item.target_kind,
        "reason": item.reason,
        "agreement_score": item.agreement_score,
        "bbox": _bbox_to_dict(item.bbox),
        "candidates": [_candidate_to_dict(c) for c in item.candidates],
        "detail": item.detail,
    }


def _parse_disagreements(val: object) -> tuple[DisagreementItem, ...]:
    if val is None:
        return ()
    if not isinstance(val, list):
        raise TypeError("disagreements must be list")
    out: list[DisagreementItem] = []
    for item in val:
        if not isinstance(item, dict):
            raise TypeError("disagreement must be dict")
        out.append(
            DisagreementItem(
                disagreement_id=_req_str(item, "disagreement_id"),
                page_idx=_req_int(item, "page_idx"),
                proposal_id=_req_str(item, "proposal_id"),
                target_kind=_parse_target_kind(_req_str(item, "target_kind")),
                reason=_parse_disagreement_reason(_req_str(item, "reason")),
                agreement_score=_req_float(item, "agreement_score"),
                bbox=_bbox_from_obj(item.get("bbox")),
                candidates=_parse_candidates(item.get("candidates")),
                detail=_opt_str(item.get("detail")) or "",
            )
        )
    return tuple(out)


def _vision_response_to_dict(response: VisionLabelResponse) -> dict[str, object]:
    return {
        "model_id": response.model_id,
        "page_idx": response.page_idx,
        "words": [
            {
                "text": w.text,
                "bbox": _bbox_to_dict(w.bbox),
                "confidence": w.confidence,
            }
            for w in response.words
        ],
        "regions": [
            {
                "role": r.role.value,
                "bbox": _bbox_to_dict(r.bbox),
                "confidence": r.confidence,
                "text": r.text,
            }
            for r in response.regions
        ],
        "page_kind": (
            {"kind": response.page_kind.kind.value, "confidence": response.page_kind.confidence}
            if response.page_kind is not None
            else None
        ),
        "warnings": {
            "dropped_degenerate_boxes": response.warnings.dropped_degenerate_boxes,
            "clamped_boxes": response.warnings.clamped_boxes,
            "rejected_labels": response.warnings.rejected_labels,
            "truncated_strings": response.warnings.truncated_strings,
            "malformed_items": response.warnings.malformed_items,
        },
        "raw_text": response.raw_text,
    }


def _parse_vision_responses(val: object) -> tuple[VisionLabelResponse, ...]:
    if val is None:
        return ()
    if not isinstance(val, list):
        raise TypeError("raw_responses must be list")
    out: list[VisionLabelResponse] = []
    for item in val:
        if not isinstance(item, dict):
            raise TypeError("raw_response must be dict")
        words_raw = item.get("words") or []
        regions_raw = item.get("regions") or []
        pk_raw = item.get("page_kind")
        warn_raw = item.get("warnings")
        if not isinstance(words_raw, list) or not isinstance(regions_raw, list):
            raise TypeError("raw_response words/regions must be list")
        words: list[VisionWordCandidate] = []
        for w in words_raw:
            if not isinstance(w, dict):
                raise TypeError("raw word must be dict")
            bbox = _bbox_from_obj(w.get("bbox"))
            if bbox is None:
                raise ValueError("raw word bbox required")
            words.append(
                VisionWordCandidate(
                    text=_req_str(w, "text"),
                    bbox=bbox,
                    confidence=_req_float(w, "confidence"),
                )
            )
        regions: list[VisionRegionCandidate] = []
        for r in regions_raw:
            if not isinstance(r, dict):
                raise TypeError("raw region must be dict")
            bbox = _bbox_from_obj(r.get("bbox"))
            if bbox is None:
                raise ValueError("raw region bbox required")
            regions.append(
                VisionRegionCandidate(
                    role=RegionRole(_req_str(r, "role")),
                    bbox=bbox,
                    confidence=_req_float(r, "confidence"),
                    text=_opt_str(r.get("text")) or "",
                )
            )
        page_kind: VisionPageKindCandidate | None = None
        if isinstance(pk_raw, dict):
            page_kind = VisionPageKindCandidate(
                kind=PageKind(_req_str(pk_raw, "kind")),
                confidence=_req_float(pk_raw, "confidence"),
            )
        warnings = VisionParseWarnings()
        if isinstance(warn_raw, dict):
            warnings = VisionParseWarnings(
                dropped_degenerate_boxes=_req_int(warn_raw, "dropped_degenerate_boxes"),
                clamped_boxes=_req_int(warn_raw, "clamped_boxes"),
                rejected_labels=_req_int(warn_raw, "rejected_labels"),
                truncated_strings=_req_int(warn_raw, "truncated_strings"),
                malformed_items=_req_int(warn_raw, "malformed_items"),
            )
        out.append(
            VisionLabelResponse(
                model_id=_req_str(item, "model_id"),
                page_idx=_req_int(item, "page_idx"),
                words=tuple(words),
                regions=tuple(regions),
                page_kind=page_kind,
                warnings=warnings,
                raw_text=_opt_str(item.get("raw_text")) or "",
            )
        )
    return tuple(out)


__all__ = [
    "AutolabelProposalRecord",
    "AutolabelProposalStore",
    "AutolabelRunRecord",
    "AutolabelStatusEvent",
    "EvalSplitProtectedError",
    "apply_consensus_to_page_store",
    "assert_page_not_sealed_eval",
    "build_llm_silver_review_write",
]
