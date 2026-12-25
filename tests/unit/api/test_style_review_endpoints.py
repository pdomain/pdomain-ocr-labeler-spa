"""Unit tests for style review endpoints in api/review_queue.py and api/pages.py."""

from __future__ import annotations

from typing import TYPE_CHECKING

from fastapi import FastAPI
from fastapi.testclient import TestClient

from pdomain_ocr_labeler_spa.api.dependencies import get_project_state
from pdomain_ocr_labeler_spa.api.pages import install_pages_router
from pdomain_ocr_labeler_spa.api.review_queue import install_review_queue_router
from pdomain_ocr_labeler_spa.core.models import Project
from pdomain_ocr_labeler_spa.core.project_state import ProjectState
from pdomain_ocr_labeler_spa.core.styles import (
    StyleProposal,
    StyleProposalLog,
    StyleProposalRun,
)

if TYPE_CHECKING:
    from pathlib import Path


def _build_client(tmp_path: Path) -> tuple[TestClient, Project]:
    img0 = tmp_path / "001.png"
    img1 = tmp_path / "002.png"
    img0.write_bytes(b"png0")
    img1.write_bytes(b"png1")

    project = Project(
        project_id="proj-style",
        project_root=tmp_path,
        image_paths=[img0, img1],
        ground_truth_map={},
        total_pages=2,
    )
    state = ProjectState()
    state.set_loaded_project(project)

    app = FastAPI()
    install_review_queue_router(app)
    install_pages_router(app)
    app.dependency_overrides[get_project_state] = lambda: state
    return TestClient(app), project


def test_review_queue_and_page_style_proposal_endpoints(tmp_path: Path) -> None:
    client, project = _build_client(tmp_path)

    log = StyleProposalLog(project.project_root)
    log.append_run(
        StyleProposalRun(
            run_id="run-1",
            model_id="mobilenet_v3_small_font_style",
            created_at="2026-12-25T10:00:00+00:00",
        )
    )
    log.append_proposals(
        [
            StyleProposal(
                proposal_id="sp-0",
                run_id="run-1",
                page_index=0,
                line_index=0,
                word_index=0,
                word_id="w-0",
                predicted_label="italics",
                confidence=0.93,
            ),
            StyleProposal(
                proposal_id="sp-1",
                run_id="run-1",
                page_index=1,
                line_index=0,
                word_index=2,
                word_id="w-1",
                predicted_label="small caps",
                confidence=0.81,
            ),
        ]
    )

    # Review queue reports 2 outstanding style proposals starting at page 0
    rq = client.get("/api/projects/proj-style/review-queue")
    assert rq.status_code == 200
    kinds = {entry["kind"]: entry for entry in rq.json()["kinds"]}
    assert kinds["style"]["available"] is True
    assert kinds["style"]["total"] == 2
    assert kinds["style"]["outstanding"] == 2
    assert kinds["style"]["first_page_index"] == 0

    # Page 0 style proposals list shows sp-0 undecided
    resp = client.get("/api/projects/proj-style/pages/0/style-proposals")
    assert resp.status_code == 200
    body = resp.json()
    assert body["page_index"] == 0
    assert len(body["proposals"]) == 1
    assert body["proposals"][0]["proposal_id"] == "sp-0"
    assert body["proposals"][0]["disposition"] is None

    # Accept sp-0
    dec = client.post(
        "/api/projects/proj-style/pages/0/style-proposals/sp-0/decision",
        json={"run_id": "run-1", "disposition": "accepted", "applied_label": "italics"},
    )
    assert dec.status_code == 200
    assert dec.json()["disposition"] == "accepted"
    assert dec.json()["applied_label"] == "italics"

    # Page 0 now reflects the decision
    resp2 = client.get("/api/projects/proj-style/pages/0/style-proposals")
    assert resp2.status_code == 200
    assert resp2.json()["proposals"][0]["disposition"] == "accepted"
    assert resp2.json()["proposals"][0]["applied_label"] == "italics"

    # Review queue now reports 1 outstanding, first_page_index=1
    rq2 = client.get("/api/projects/proj-style/review-queue")
    assert rq2.status_code == 200
    kinds2 = {entry["kind"]: entry for entry in rq2.json()["kinds"]}
    assert kinds2["style"]["total"] == 2
    assert kinds2["style"]["outstanding"] == 1
    assert kinds2["style"]["first_page_index"] == 1

    # Unknown proposal returns 404
    missing = client.post(
        "/api/projects/proj-style/pages/0/style-proposals/does-not-exist/decision",
        json={"run_id": "run-1", "disposition": "rejected"},
    )
    assert missing.status_code == 404

    # Invalid decision (applied_label on rejected) returns 422
    invalid = client.post(
        "/api/projects/proj-style/pages/0/style-proposals/sp-0/decision",
        json={"run_id": "run-1", "disposition": "rejected", "applied_label": "italics"},
    )
    assert invalid.status_code == 422
