"""Unit tests for ``/api/projects/{project_id}/autolabel/*`` and review-queue surfacing."""

from __future__ import annotations

from pathlib import Path

from fastapi.testclient import TestClient
from pdomain_book_contracts.annotation import PageKind
from PIL import Image

from pdomain_ocr_labeler_spa.adapters.vision_llm.protocol import NormalizedBBox
from pdomain_ocr_labeler_spa.bootstrap import build_app
from pdomain_ocr_labeler_spa.core.autolabel.models import (
    ConsensusPageKind,
    ConsensusWord,
    DisagreementItem,
    ModelCandidateOutput,
)
from pdomain_ocr_labeler_spa.core.autolabel.proposal_store import (
    AutolabelProposalRecord,
    AutolabelProposalStore,
)
from pdomain_ocr_labeler_spa.core.label_provenance import LabelProvenanceLog, PageProvenance
from pdomain_ocr_labeler_spa.core.models import Project
from pdomain_ocr_labeler_spa.settings import Settings


def _make_loaded_client(tmp_path: Path, *, page_count: int = 3) -> tuple[TestClient, Path]:
    project_dir = tmp_path / "book"
    project_dir.mkdir(parents=True, exist_ok=True)
    image_paths: list[Path] = []
    for idx in range(page_count):
        img = project_dir / f"page_{idx:03d}.png"
        Image.new("RGB", (100, 150), color=(255, 255, 255)).save(img)
        image_paths.append(img)

    settings = Settings(
        data_root=tmp_path / "data",
        cache_root=tmp_path / "cache",
        config_root=tmp_path / "config",
        mode="api_only",
    )
    app = build_app(settings)
    app.state.project_state.set_loaded_project(
        Project(
            project_id="book-1",
            project_root=project_dir,
            image_paths=image_paths,
            ground_truth_map={},
            total_pages=len(image_paths),
        )
    )
    return TestClient(app), project_dir


def _seed_proposal(
    project_dir: Path,
    *,
    proposal_id: str = "run-1-p0000",
    run_id: str = "run-1",
    page_idx: int = 0,
    status: str = "proposed",
    with_disagreement: bool = False,
) -> None:
    disagreements = (
        (
            DisagreementItem(
                disagreement_id=f"{proposal_id}-d0",
                page_idx=page_idx,
                proposal_id=proposal_id,
                target_kind="word",
                reason="text_mismatch",
                agreement_score=0.4,
                bbox=NormalizedBBox(0.1, 0.1, 0.3, 0.2),
                candidates=(
                    ModelCandidateOutput(model_id="ollama:m1", text="cat", confidence=0.9),
                    ModelCandidateOutput(model_id="ollama:m2", text="bat", confidence=0.85),
                ),
                detail="models disagreed on word",
            ),
        )
        if with_disagreement
        else ()
    )
    record = AutolabelProposalRecord(
        proposal_id=proposal_id,
        run_id=run_id,
        page_idx=page_idx,
        model_ids=("ollama:m1", "ollama:m2"),
        status=status,  # type: ignore[arg-type]
        can_auto_apply=not with_disagreement,
        agreement_score=0.4 if with_disagreement else 0.95,
        created_at="2026-12-25T10:00:00+00:00",
        words=(
            ConsensusWord(
                text="Hello",
                bbox=NormalizedBBox(0.1, 0.1, 0.3, 0.2),
                confidence=0.95,
                agreement_score=0.95,
                supporting_models=("ollama:m1", "ollama:m2"),
            ),
        ),
        page_kind=ConsensusPageKind(
            kind=PageKind.BODY,
            confidence=0.96,
            agreement_score=1.0,
            supporting_models=("ollama:m1", "ollama:m2"),
        ),
        disagreements=disagreements,
    )
    AutolabelProposalStore(project_dir).append_proposal(record)


def test_run_validates_quorum_and_page_range(tmp_path: Path) -> None:
    client, _ = _make_loaded_client(tmp_path)

    # auto_apply=True with only 1 model is rejected (400 via error_handler)
    resp = client.post(
        "/api/projects/book-1/autolabel/run",
        json={"models": ["ollama:m1"], "auto_apply": True},
    )
    assert resp.status_code == 400

    # out-of-range page index returns 400
    resp = client.post(
        "/api/projects/book-1/autolabel/run",
        json={"models": ["ollama:m1", "ollama:m2"], "page_indices": [99]},
    )
    assert resp.status_code == 400
    assert resp.json()["error"] == "page_index_out_of_range"

    # unknown project returns 404
    resp = client.post(
        "/api/projects/other/autolabel/run",
        json={"models": ["ollama:m1", "ollama:m2"]},
    )
    assert resp.status_code == 404
    assert resp.json()["error"] == "project_not_found"


def test_run_enqueues_job_and_returns_202(tmp_path: Path) -> None:
    client, _ = _make_loaded_client(tmp_path)
    resp = client.post(
        "/api/projects/book-1/autolabel/run",
        json={
            "models": ["ollama:m1", "ollama:m2"],
            "page_indices": [0, 1],
            "auto_apply": True,
            "agreement_threshold": 0.9,
            "run_id": "custom-run-1",
        },
    )
    assert resp.status_code == 202
    data = resp.json()
    assert data["project_id"] == "book-1"
    assert data["run_id"] == "custom-run-1"
    assert data["job_id"]
    assert data["status"] == "queued"


def test_proposals_and_disagreements_and_review_queue_surfacing(tmp_path: Path) -> None:
    client, project_dir = _make_loaded_client(tmp_path)
    _seed_proposal(project_dir, proposal_id="r1-p0", run_id="r1", page_idx=0, status="proposed")
    _seed_proposal(
        project_dir,
        proposal_id="r1-p1",
        run_id="r1",
        page_idx=1,
        status="disagreed",
        with_disagreement=True,
    )

    resp = client.get("/api/projects/book-1/autolabel/proposals", params={"status": "disagreed"})
    assert resp.status_code == 200
    payload = resp.json()
    assert payload["total"] == 1
    assert payload["proposals"][0]["proposal_id"] == "r1-p1"

    dis = client.get("/api/projects/book-1/autolabel/disagreements", params={"run_id": "r1"})
    assert dis.status_code == 200
    assert dis.json()["total"] == 1
    assert dis.json()["disagreements"][0]["reason"] == "text_mismatch"

    rq = client.get("/api/projects/book-1/review-queue")
    assert rq.status_code == 200
    rq_data = rq.json()
    assert len(rq_data["autolabel_disagreements"]) == 1
    assert rq_data["autolabel_disagreements"][0]["proposal_id"] == "r1-p1"


def test_apply_proposal_and_409_on_sealed_eval_page(tmp_path: Path) -> None:
    client, project_dir = _make_loaded_client(tmp_path)
    _seed_proposal(project_dir, proposal_id="r1-p0", run_id="r1", page_idx=0, status="proposed")
    _seed_proposal(project_dir, proposal_id="r1-p1", run_id="r1", page_idx=1, status="proposed")

    # Seal page 1 as validation eval split
    LabelProvenanceLog(project_dir).seal_eval(
        [
            PageProvenance(
                page_index=1,
                actor="human-reviewer",
                provenance_tier="human_gold",
                eval_role=None,
            )
        ],
        "validation",
        actor="human-reviewer",
    )

    # Sealed eval page must return 409 Conflict
    blocked = client.post("/api/projects/book-1/autolabel/proposals/r1-p1/apply", json={})
    assert blocked.status_code == 409
    assert blocked.json()["error"] == "eval_split_protected"

    # Unknown proposal returns 404
    missing = client.post("/api/projects/book-1/autolabel/proposals/does-not-exist/apply", json={})
    assert missing.status_code == 404
    assert missing.json()["error"] == "proposal_not_found"

    # Non-eval page applies under llm_silver
    applied = client.post(
        "/api/projects/book-1/autolabel/proposals/r1-p0/apply",
        json={"provenance_tier": "llm_silver"},
    )
    assert applied.status_code == 200
    body = applied.json()
    assert body["proposal_id"] == "r1-p0"
    assert body["status"] == "auto_applied"
    assert body["provenance_tier"] == "llm_silver"

    prov = LabelProvenanceLog(project_dir).page_state(0)
    assert prov.provenance_tier == "llm_silver"
