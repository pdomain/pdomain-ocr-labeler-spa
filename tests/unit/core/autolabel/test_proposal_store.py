"""Unit tests for append-only autolabel proposal store and eval-split guard."""

from __future__ import annotations

import ast
import inspect
from datetime import UTC, datetime
from pathlib import Path

import pytest
from pdomain_book_contracts.annotation import PageKind, RegionRole

from pdomain_ocr_labeler_spa.adapters.vision_llm.protocol import (
    BookContextSummary,
    NormalizedBBox,
    VisionLabelResponse,
    VisionPageKindCandidate,
    VisionWordCandidate,
)
from pdomain_ocr_labeler_spa.core.autolabel import proposal_store as proposal_store_module
from pdomain_ocr_labeler_spa.core.autolabel.consensus import compute_page_consensus
from pdomain_ocr_labeler_spa.core.autolabel.models import ConsensusConfig
from pdomain_ocr_labeler_spa.core.autolabel.proposal_store import (
    AutolabelProposalRecord,
    AutolabelProposalStore,
    AutolabelRunRecord,
    AutolabelStatusEvent,
    EvalSplitProtectedError,
    apply_consensus_to_page_store,
    assert_page_not_sealed_eval,
    build_llm_silver_review_write,
)
from pdomain_ocr_labeler_spa.core.label_provenance import (
    DatasetSplit,
    LabelProvenanceLog,
    PageProvenance,
    ReviewWrite,
)


def _sample_responses(page_idx: int = 0, *, agree: bool = True) -> list[VisionLabelResponse]:
    bbox = NormalizedBBox(0.1, 0.2, 0.3, 0.25)
    r1 = VisionLabelResponse(
        model_id="ollama:qwen2.5vl:7b",
        page_idx=page_idx,
        words=(VisionWordCandidate(text="Chapter", bbox=bbox, confidence=0.95),),
        page_kind=VisionPageKindCandidate(kind=PageKind.BODY, confidence=0.92),
    )
    r2 = VisionLabelResponse(
        model_id="vllm:internvl2.5-8b",
        page_idx=page_idx,
        words=(
            VisionWordCandidate(
                text="Chapter" if agree else "TotallyDifferent",
                bbox=bbox,
                confidence=0.93,
            ),
        ),
        page_kind=VisionPageKindCandidate(
            kind=PageKind.BODY if agree else PageKind.CHAPTER_OPENING,
            confidence=0.90,
        ),
    )
    return [r1, r2]


def test_append_only_round_trip_and_status_folding(tmp_path: Path) -> None:
    store = AutolabelProposalStore(tmp_path)
    run = AutolabelRunRecord(
        run_id="run-1",
        project_id="proj-1",
        model_ids=("ollama:qwen2.5vl:7b", "vllm:internvl2.5-8b"),
        page_indices=(0, 1),
        auto_apply=False,
        agreement_threshold=0.85,
        created_at=datetime.now(UTC).isoformat(),
        book_context=BookContextSummary(running_headers=("THE ODYSSEY",)),
    )
    store.append_run(run)

    responses = _sample_responses(page_idx=0, agree=True)
    consensus = compute_page_consensus(
        responses,
        config=ConsensusConfig(),
        proposal_id="run-1-p0000",
    )
    proposal = AutolabelProposalRecord.from_consensus(
        run_id="run-1",
        consensus=consensus,
        raw_responses=responses,
    )
    store.append_proposal(proposal)

    lines_before = store.path.read_text(encoding="utf-8").splitlines()
    assert len(lines_before) == 2

    # Append a status transition without rewriting earlier lines.
    store.append_status_event(
        AutolabelStatusEvent(
            proposal_id="run-1-p0000",
            run_id="run-1",
            page_idx=0,
            status="auto_applied",
            recorded_at=datetime.now(UTC).isoformat(),
            actor="autolabel:test",
            provenance_tier="llm_silver",
        )
    )
    lines_after = store.path.read_text(encoding="utf-8").splitlines()
    assert len(lines_after) == 3
    assert lines_after[:2] == lines_before

    # Proposal store never creates page-store blobs or events.db.
    assert not (tmp_path / ".pd-pages" / "events.db").exists()
    assert not (tmp_path / ".pd-pages" / "blobs").exists()

    loaded_runs = store.runs()
    assert len(loaded_runs) == 1
    assert loaded_runs[0].book_context is not None
    assert loaded_runs[0].book_context.running_headers == ("THE ODYSSEY",)

    loaded = store.get_proposal("run-1-p0000")
    assert loaded is not None
    assert loaded.status == "auto_applied"
    assert loaded.provenance_tier == "llm_silver"
    assert len(loaded.raw_responses) == 2
    assert store.completed_page_indices("run-1") == {0}


def test_crash_safe_partial_reads_skip_corrupt_lines(tmp_path: Path) -> None:
    store = AutolabelProposalStore(tmp_path)
    responses = _sample_responses(page_idx=2, agree=False)
    consensus = compute_page_consensus(
        responses,
        config=ConsensusConfig(),
        proposal_id="run-crash-p0002",
    )
    store.append_proposal(AutolabelProposalRecord.from_consensus(run_id="run-crash", consensus=consensus))
    # Simulate a truncated crash line and a non-dict JSON line.
    with store.path.open("a", encoding="utf-8") as handle:
        handle.write('{"kind": "proposal", "record": {"proposal_id": "trunc\n')
        handle.write("[1, 2, 3]\n")
        handle.write("\n")

    proposals = store.proposals(run_id="run-crash")
    assert len(proposals) == 1
    assert proposals[0].proposal_id == "run-crash-p0002"
    assert proposals[0].status == "disagreed"
    assert len(store.disagreements(run_id="run-crash")) >= 1


@pytest.mark.parametrize("eval_split", ["validation", "test"])
def test_eval_split_guard_refuses_sealed_pages(tmp_path: Path, eval_split: DatasetSplit) -> None:
    prov_log = LabelProvenanceLog(tmp_path)
    prov_log.record(
        page_index=3,
        kind="review",
        write=ReviewWrite(actor="human", provenance_tier="human_gold"),
    )
    prov_log.seal_eval(
        [PageProvenance(page_index=3, actor="human", provenance_tier="human_gold", eval_role=None)],
        split=eval_split,
        actor="human",
    )

    with pytest.raises(EvalSplitProtectedError) as exc_info:
        assert_page_not_sealed_eval(tmp_path, 3)
    assert exc_info.value.page_idx == 3
    assert exc_info.value.eval_role == eval_split

    # Unsealed page passes.
    state = assert_page_not_sealed_eval(tmp_path, 4)
    assert state.eval_role is None


def test_apply_consensus_stamps_llm_silver_and_refuses_sealed_eval(tmp_path: Path) -> None:
    store = AutolabelProposalStore(tmp_path)
    responses = _sample_responses(page_idx=0, agree=True)
    consensus = compute_page_consensus(
        responses,
        config=ConsensusConfig(),
        proposal_id="run-apply-p0000",
    )
    proposal = AutolabelProposalRecord.from_consensus(run_id="run-apply", consensus=consensus)
    store.append_proposal(proposal)

    prov = apply_consensus_to_page_store(project_root=tmp_path, proposal=proposal)
    assert prov.provenance_tier == "llm_silver"
    assert prov.eval_role == "train"
    assert prov.actor is not None
    assert "ollama:qwen2.5vl:7b" in prov.actor

    updated = store.get_proposal("run-apply-p0000")
    assert updated is not None
    assert updated.status == "auto_applied"
    assert updated.provenance_tier == "llm_silver"

    # Sealed eval page must be refused by apply_consensus_to_page_store.
    prov_log = LabelProvenanceLog(tmp_path)
    prov_log.seal_eval(
        [PageProvenance(page_index=1, actor="human", provenance_tier="human_gold", eval_role=None)],
        split="validation",
        actor="human",
    )
    sealed_consensus = compute_page_consensus(
        _sample_responses(page_idx=1, agree=True),
        config=ConsensusConfig(),
        proposal_id="run-apply-p0001",
    )
    sealed_proposal = AutolabelProposalRecord.from_consensus(run_id="run-apply", consensus=sealed_consensus)
    with pytest.raises(EvalSplitProtectedError):
        apply_consensus_to_page_store(project_root=tmp_path, proposal=sealed_proposal)

    # Sealed page provenance remains human_gold + validation.
    sealed_state = prov_log.page_state(1)
    assert sealed_state.provenance_tier == "human_gold"
    assert sealed_state.eval_role == "validation"


def test_build_llm_silver_review_write_bounds_actor() -> None:
    write = build_llm_silver_review_write(
        model_ids=("ollama:a", "vllm:b"),
        proposal_id="p" * 200,
    )
    assert write.provenance_tier == "llm_silver"
    assert write.eval_role == "train"
    assert len(write.actor) <= 128


def test_proposal_store_has_zero_network_imports() -> None:
    source = inspect.getsource(proposal_store_module)
    tree = ast.parse(source)
    forbidden = {"httpx", "requests", "urllib", "aiohttp", "socket", "http"}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                assert alias.name.split(".")[0] not in forbidden
        elif isinstance(node, ast.ImportFrom) and node.module is not None:
            assert node.module.split(".")[0] not in forbidden


def test_region_role_round_trip(tmp_path: Path) -> None:
    from pdomain_ocr_labeler_spa.adapters.vision_llm.protocol import VisionRegionCandidate

    bbox = NormalizedBBox(0.1, 0.1, 0.9, 0.2)
    role = next(iter(RegionRole))
    r1 = VisionLabelResponse(
        model_id="m1",
        page_idx=0,
        regions=(VisionRegionCandidate(role=role, bbox=bbox, confidence=0.95, text="H"),),
    )
    r2 = VisionLabelResponse(
        model_id="m2",
        page_idx=0,
        regions=(VisionRegionCandidate(role=role, bbox=bbox, confidence=0.94, text="H"),),
    )
    consensus = compute_page_consensus([r1, r2], config=ConsensusConfig(), proposal_id="reg-p0")
    store = AutolabelProposalStore(tmp_path)
    store.append_proposal(AutolabelProposalRecord.from_consensus(run_id="reg", consensus=consensus))
    loaded = store.get_proposal("reg-p0")
    assert loaded is not None
    assert len(loaded.regions) == 1
    assert loaded.regions[0].role is role
