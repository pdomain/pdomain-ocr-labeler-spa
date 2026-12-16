"""Train-only llm_silver provenance: admit, export plan, and the append-only log."""

from __future__ import annotations

import fcntl
import json
from pathlib import Path

import pytest

from pdomain_ocr_labeler_spa.core.label_provenance import (
    LabelProvenanceLog,
    PageProvenance,
    ProvenanceIsolationError,
    ReviewWrite,
    admit_review_write,
    combine_tiers,
    plan_export,
    review_write_from_headers,
)


def test_combine_tiers_folds_distinct_values() -> None:
    assert combine_tiers(None, "human_gold") == "human_gold"
    assert combine_tiers("llm_silver", "llm_silver") == "llm_silver"
    assert combine_tiers("human_gold", "llm_silver") == "mixed"


def test_admit_refuses_silver_on_a_human_gold_eval_page() -> None:
    existing = PageProvenance(
        page_index=0,
        actor="human",
        provenance_tier="human_gold",
        eval_role="validation",
    )
    with pytest.raises(ProvenanceIsolationError, match="refuse non-gold"):
        admit_review_write(
            existing=existing,
            incoming=ReviewWrite(actor="llm", provenance_tier="llm_silver"),
        )


def test_admit_folds_silver_onto_unstamped_gold_as_train() -> None:
    existing = PageProvenance(
        page_index=0,
        actor="human",
        provenance_tier="human_gold",
        eval_role=None,
    )
    tier, role = admit_review_write(
        existing=existing,
        incoming=ReviewWrite(actor="llm", provenance_tier="llm_silver"),
    )
    assert tier == "mixed"
    assert role == "train"


def test_admit_keeps_a_human_write_on_a_validation_page() -> None:
    existing = PageProvenance(
        page_index=0,
        actor="human",
        provenance_tier="human_gold",
        eval_role="validation",
    )
    tier, role = admit_review_write(
        existing=existing,
        incoming=ReviewWrite(actor="human", provenance_tier="human_gold"),
    )
    assert tier == "human_gold"
    assert role == "validation"


def test_plan_export_refuses_silver_in_validation_and_eval_in_train() -> None:
    silver = PageProvenance(page_index=0, actor="llm", provenance_tier="llm_silver", eval_role="train")
    with pytest.raises(ProvenanceIsolationError, match="train-only"):
        plan_export((silver,), "validation")

    sealed = PageProvenance(page_index=1, actor="human", provenance_tier="human_gold", eval_role="test")
    with pytest.raises(ProvenanceIsolationError, match="cannot enter a train export"):
        plan_export((sealed,), "train")


def test_plan_export_gold_validation_is_not_train_only() -> None:
    page = PageProvenance(page_index=2, actor="human", provenance_tier="human_gold", eval_role="validation")
    plan = plan_export((page,), "validation")
    assert plan.provenance_tier == "human_gold"
    assert plan.train_only is False
    assert plan.dataset_split == "validation"


def test_plan_export_treats_legacy_pages_as_human_gold() -> None:
    page = PageProvenance(page_index=0, actor=None, provenance_tier=None, eval_role=None)
    plan = plan_export((page,), "train")
    assert plan.provenance_tier == "human_gold"
    assert plan.train_only is False
    assert plan.actor == "human"


def test_review_write_from_headers_defaults_and_rejects_unknown_tier() -> None:
    default = review_write_from_headers({})
    assert default.actor == "human"
    assert default.provenance_tier == "human_gold"
    assert default.eval_role is None

    parsed = review_write_from_headers(
        {
            "x-label-actor": "llm",
            "x-provenance-tier": "llm_silver",
            "x-eval-role": "train",
        }
    )
    assert parsed.actor == "llm"
    assert parsed.provenance_tier == "llm_silver"
    assert parsed.eval_role == "train"

    with pytest.raises(ProvenanceIsolationError):
        review_write_from_headers({"x-provenance-tier": "gold"})


def test_corrupt_log_fails_closed(tmp_path: Path) -> None:
    log = LabelProvenanceLog(tmp_path)
    log.path.parent.mkdir(parents=True)
    log.path.write_text("{not json}\n", encoding="utf-8")
    with pytest.raises(ProvenanceIsolationError, match="corrupt"):
        log.page_state(0)


def test_missing_eval_role_still_loads(tmp_path: Path) -> None:
    log = LabelProvenanceLog(tmp_path)
    log.path.parent.mkdir(parents=True)
    line = {
        "page_index": 4,
        "kind": "review",
        "actor": "human",
        "provenance_tier": "human_gold",
        "recorded_at": "2026-12-16T00:00:00+00:00",
    }
    log.path.write_text(json.dumps(line) + "\n", encoding="utf-8")
    state = log.page_state(4)
    assert state.provenance_tier == "human_gold"
    assert state.eval_role is None
    assert state.actor == "human"


def test_unknown_tier_is_not_treated_as_gold(tmp_path: Path) -> None:
    log = LabelProvenanceLog(tmp_path)
    log.path.parent.mkdir(parents=True)
    line = {"page_index": 0, "actor": "human", "provenance_tier": "silverish", "eval_role": None}
    log.path.write_text(json.dumps(line) + "\n", encoding="utf-8")
    with pytest.raises(ProvenanceIsolationError, match="corrupt"):
        log.page_state(0)


def test_seal_then_silver_write_is_refused(tmp_path: Path) -> None:
    log = LabelProvenanceLog(tmp_path)
    page = PageProvenance(page_index=3, actor="human", provenance_tier="human_gold", eval_role=None)
    log.seal_eval((page,), "validation", actor="human")
    with pytest.raises(ProvenanceIsolationError, match="refuse non-gold"):
        log.record(
            page_index=3,
            kind="word",
            write=ReviewWrite(actor="llm", provenance_tier="llm_silver"),
        )
    assert log.page_state(3).eval_role == "validation"
    assert log.page_state(3).provenance_tier == "human_gold"


def test_review_mutation_rechecks_admission_before_touching_sealed_page(tmp_path: Path) -> None:
    log = LabelProvenanceLog(tmp_path)
    incoming = ReviewWrite(actor="llm", provenance_tier="llm_silver")
    admitted = log.page_state(0)
    assert admit_review_write(existing=admitted, incoming=incoming) == ("llm_silver", "train")
    log.seal_eval((admitted,), "validation", actor="human")
    journal = tmp_path / "typography.jsonl"

    with (
        pytest.raises(ProvenanceIsolationError, match="refuse non-gold"),
        log.review_mutation(page_index=0, kind="typography", write=incoming),
    ):
        _ = journal.write_text("review", encoding="utf-8")

    assert not journal.exists()
    assert log.page_state(0).eval_role == "validation"


def test_review_mutation_holds_provenance_lock_during_journal_update(tmp_path: Path) -> None:
    log = LabelProvenanceLog(tmp_path)
    silver = ReviewWrite(actor="llm", provenance_tier="llm_silver")

    with (
        log.review_mutation(page_index=0, kind="typography", write=silver),
        log.path.open("rb") as contender,
        pytest.raises(BlockingIOError),
    ):
        fcntl.flock(contender.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)

    assert log.page_state(0) == PageProvenance(0, "llm", "llm_silver", "train")


def test_a_sealed_eval_page_refuses_a_train_role(tmp_path: Path) -> None:
    log = LabelProvenanceLog(tmp_path)
    page = PageProvenance(page_index=1, actor="human", provenance_tier="human_gold", eval_role=None)
    log.seal_eval((page,), "test", actor="human")
    with pytest.raises(ProvenanceIsolationError, match="cannot change split"):
        log.record(
            page_index=1,
            kind="word",
            write=ReviewWrite(actor="human", provenance_tier="human_gold", eval_role="train"),
        )
    assert log.page_state(1).eval_role == "test"


def test_a_seal_followed_by_silver_fails_closed(tmp_path: Path) -> None:
    log = LabelProvenanceLog(tmp_path)
    log.path.parent.mkdir(parents=True, exist_ok=True)
    lines = [
        {
            "page_index": 2,
            "kind": "eval_seal",
            "actor": "human",
            "provenance_tier": "human_gold",
            "eval_role": "validation",
        },
        {
            "page_index": 2,
            "kind": "word",
            "actor": "llm",
            "provenance_tier": "llm_silver",
            "eval_role": "train",
        },
    ]
    log.path.write_text("".join(json.dumps(line) + "\n" for line in lines), encoding="utf-8")
    with pytest.raises(ProvenanceIsolationError, match="contains non-gold"):
        log.page_state(2)


def test_ordinary_write_cannot_assign_an_eval_role(tmp_path: Path) -> None:
    log = LabelProvenanceLog(tmp_path)
    with pytest.raises(ProvenanceIsolationError, match="only an eval export can seal"):
        log.record(
            page_index=0,
            kind="word",
            write=ReviewWrite(actor="human", provenance_tier="human_gold", eval_role="validation"),
        )
    assert log.page_state(0).eval_role is None
    assert log.page_state(0).provenance_tier is None


def test_seal_refuses_an_explicit_train_role(tmp_path: Path) -> None:
    log = LabelProvenanceLog(tmp_path)
    log.record(
        page_index=0,
        kind="word",
        write=ReviewWrite(actor="human", provenance_tier="human_gold", eval_role="train"),
    )
    page = log.page_state(0)
    with pytest.raises(ProvenanceIsolationError, match="cannot change split"):
        log.seal_eval((page,), "validation", actor="human")
    assert log.page_state(0).eval_role == "train"


def test_commit_export_page_does_not_write_a_sealed_page_into_train(tmp_path: Path) -> None:
    log = LabelProvenanceLog(tmp_path)
    page = PageProvenance(page_index=1, actor="human", provenance_tier="human_gold", eval_role=None)
    log.seal_eval((page,), "test", actor="human")
    calls: list[str] = []

    def write_page() -> None:
        calls.append("wrote")

    with pytest.raises(ProvenanceIsolationError, match="cannot enter a train export"):
        log.commit_export_page(page_index=1, split="train", actor="human", write_page=write_page)
    assert calls == []
    assert log.page_state(1).eval_role == "test"


def test_commit_export_page_seals_only_after_the_write(tmp_path: Path) -> None:
    log = LabelProvenanceLog(tmp_path)
    calls: list[str] = []

    def write_page() -> None:
        calls.append("wrote")
        text = log.path.read_text(encoding="utf-8") if log.path.exists() else ""
        assert "validation" not in text

    log.commit_export_page(page_index=2, split="validation", actor="human", write_page=write_page)
    assert calls == ["wrote"]
    assert log.page_state(2).eval_role == "validation"
    assert log.page_state(2).provenance_tier == "human_gold"


def test_seal_uses_the_live_log_when_the_caller_role_is_stale(tmp_path: Path) -> None:
    log = LabelProvenanceLog(tmp_path)
    page = PageProvenance(page_index=4, actor="human", provenance_tier="human_gold", eval_role="validation")
    log.seal_eval((page,), "validation", actor="human")
    assert log.page_state(4).eval_role == "validation"
