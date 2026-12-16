"""Human-gold eval pages stay isolated from llm_silver train labels."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest
from pdomain_ops.page_aggregate import PageAggregate
from pdomain_ops.pages import PageRecord

from pdomain_ocr_labeler_spa.core.jobs.handlers.export import _write_export_manifest
from pdomain_ocr_labeler_spa.core.label_provenance import (
    LabelProvenanceLog,
    ProvenanceIsolationError,
    ReviewWrite,
    plan_export,
)
from pdomain_ocr_labeler_spa.core.page_state import save_page_to_store
from pdomain_ocr_labeler_spa.core.persistence.page_store import LabelerPageStore


def _seed_page(store: LabelerPageStore, page_index: int) -> UUID:
    page_id = uuid4()
    store.save_page(PageAggregate(PageRecord(page_id=page_id, page_index=page_index, source="ocr")))
    return page_id


@pytest.mark.integration
def test_llm_silver_is_train_only_and_eval_pages_refuse_it(tmp_path: Path) -> None:
    store = LabelerPageStore(project_dir=tmp_path)
    silver_id = _seed_page(store, 0)
    save_page_to_store(
        page_id=silver_id,
        changes=[{"type": "word_text", "word_id": "w0", "from": "teh", "to": "the"}],
        store=store,
        review=ReviewWrite(actor="llm", provenance_tier="llm_silver"),
        page_index=0,
        kind="word",
    )

    saved = store.get_page(silver_id)
    head = saved.record.provenance.nodes[saved.record.provenance.head_id]
    assert head.extra is not None
    assert head.extra["actor"] == "llm"
    assert head.extra["provenance_tier"] == "llm_silver"

    log = LabelProvenanceLog(tmp_path)
    silver = log.page_state(0)
    assert silver.provenance_tier == "llm_silver"
    assert silver.eval_role == "train"
    with pytest.raises(ProvenanceIsolationError, match="train-only"):
        plan_export((silver,), "validation")

    train = plan_export((silver,), "train")
    assert train.train_only is True
    assert train.provenance_tier == "llm_silver"
    export_root = tmp_path / "doctr-export"
    _write_export_manifest(
        export_root=export_root,
        project_id="book",
        exported_at="2026-12-16T00:00:00Z",
        page_count=1,
        task_stats=[SimpleNamespace(task="detection", item_count=1)],
        provenance=train,
    )
    manifest = json.loads((export_root / "manifest.json").read_text(encoding="utf-8"))
    entry = manifest["projects"]["book"]
    assert entry["train_only"] is True
    assert entry["provenance_tier"] == "llm_silver"
    assert entry["dataset_split"] == "train"

    gold_id = _seed_page(store, 1)
    save_page_to_store(
        page_id=gold_id,
        changes=[{"type": "word_text", "word_id": "w1", "from": "a", "to": "an"}],
        store=store,
        review=ReviewWrite(actor="human", provenance_tier="human_gold"),
        page_index=1,
        kind="word",
    )
    log.seal_eval((log.page_state(1),), "validation", actor="human")
    with pytest.raises(ProvenanceIsolationError, match="refuse non-gold"):
        save_page_to_store(
            page_id=gold_id,
            changes=[{"type": "word_text", "word_id": "w1", "from": "an", "to": "and"}],
            store=store,
            review=ReviewWrite(actor="llm", provenance_tier="llm_silver"),
            page_index=1,
            kind="word",
        )

    sealed = log.page_state(1)
    validation = plan_export((sealed,), "validation")
    assert validation.train_only is False
    assert validation.provenance_tier == "human_gold"
    assert validation.dataset_split == "validation"
    with pytest.raises(ProvenanceIsolationError, match="cannot enter a train export"):
        plan_export((sealed,), "train")
    with pytest.raises(ProvenanceIsolationError, match="refuse non-gold"):
        log.record(
            page_index=1,
            kind="word",
            write=ReviewWrite(actor="llm", provenance_tier="llm_silver"),
        )
