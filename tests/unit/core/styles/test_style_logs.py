"""Unit tests for style proposal and decision logs (core/styles)."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from pdomain_ocr_labeler_spa.core.styles import (
    StyleDecision,
    StyleDecisionLog,
    StyleDisposition,
    StyleProposal,
    StyleProposalLog,
    StyleProposalRun,
    is_style_undecided,
)

if TYPE_CHECKING:
    from pathlib import Path


def _make_proposal(
    *,
    proposal_id: str = "p-1",
    run_id: str = "run-1",
    page_index: int = 0,
    line_index: int = 0,
    word_index: int = 0,
    predicted_label: str = "italics",
    confidence: float = 0.92,
) -> StyleProposal:
    return StyleProposal(
        proposal_id=proposal_id,
        run_id=run_id,
        page_index=page_index,
        line_index=line_index,
        word_index=word_index,
        word_id="w-1",
        predicted_label=predicted_label,
        confidence=confidence,
    )


def test_style_proposal_log_round_trip_and_page_filter(tmp_path: Path) -> None:
    log = StyleProposalLog(tmp_path)
    run = StyleProposalRun(
        run_id="run-1",
        model_id="mobilenet_v3_small_font_style",
        created_at="2026-12-25T10:00:00+00:00",
    )
    p0 = _make_proposal(proposal_id="p-0", page_index=0)
    p1 = _make_proposal(proposal_id="p-1", page_index=1, predicted_label="regular", confidence=0.88)

    log.append_run(run)
    log.append_proposals([p0, p1])

    assert log.runs() == [run]
    assert log.proposals() == [p0, p1]
    assert log.proposals_for_page(0) == [p0]
    assert log.proposals_for_page(1, run_id="run-1") == [p1]
    assert log.proposals_for_page(1, run_id="other") == []


def test_style_proposal_log_skips_malformed_lines(tmp_path: Path) -> None:
    log = StyleProposalLog(tmp_path)
    log.append_proposals([_make_proposal(proposal_id="p-good")])
    with log.path.open("a", encoding="utf-8") as fh:
        fh.write("{not valid json\n")
        fh.write('{"kind": "proposal", "record": {"bad": true}}\n')

    assert [p.proposal_id for p in log.proposals()] == ["p-good"]


def test_style_decision_log_latest_supersedes_and_undecided(tmp_path: Path) -> None:
    log = StyleDecisionLog(tmp_path)
    assert is_style_undecided(None) is True

    d1 = StyleDecision(
        decision_id="d-1",
        run_id="run-1",
        proposal_id="p-1",
        disposition=StyleDisposition.REJECTED,
        applied_label=None,
        actor="reviewer",
        decided_at="2026-12-25T10:01:00+00:00",
    )
    log.append(d1)
    assert log.decision_for("p-1", run_id="run-1") == d1
    assert is_style_undecided(d1) is False

    d2 = StyleDecision(
        decision_id="d-2",
        run_id="run-1",
        proposal_id="p-1",
        disposition=StyleDisposition.REOPENED,
        applied_label=None,
        actor="reviewer",
        decided_at="2026-12-25T10:02:00+00:00",
    )
    log.append(d2)
    assert log.decision_for("p-1", run_id="run-1") == d2
    assert is_style_undecided(d2) is True
    assert len(log.decisions()) == 2


def test_style_decision_rejects_applied_label_on_reject_or_reopen() -> None:
    with pytest.raises(ValueError, match="rejected"):
        StyleDecision(
            decision_id="d-bad",
            run_id="run-1",
            proposal_id="p-1",
            disposition=StyleDisposition.REJECTED,
            applied_label="italics",
            actor="reviewer",
            decided_at="2026-12-25T10:00:00+00:00",
        )
    with pytest.raises(ValueError, match="reopened"):
        StyleDecision(
            decision_id="d-bad2",
            run_id="run-1",
            proposal_id="p-1",
            disposition=StyleDisposition.REOPENED,
            applied_label="italics",
            actor="reviewer",
            decided_at="2026-12-25T10:00:00+00:00",
        )
