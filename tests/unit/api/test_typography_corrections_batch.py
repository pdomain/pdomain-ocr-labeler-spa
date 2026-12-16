"""Unit tests for ``POST .../typography/corrections-batch`` and ``append_batch`` (REQ-3)."""

from __future__ import annotations

import hashlib
import os
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from pdomain_book_tools.typography import (
    GRAPHEME_SEGMENTATION_VERSION,
    REVIEW_CONTRACT_VERSION,
    ArtifactReference,
    CorrectionDecision,
    Evidence,
    LabelingBundle,
    LabelState,
    ReviewState,
    TypographyCorrection,
    WordTypography,
)

from pdomain_ocr_labeler_spa.api.typography import TYPOGRAPHY_TAXONOMY
from pdomain_ocr_labeler_spa.bootstrap import build_app
from pdomain_ocr_labeler_spa.core.models import PageSource, Project
from pdomain_ocr_labeler_spa.core.page_state import PageLoadOutcome
from pdomain_ocr_labeler_spa.core.persistence.labeling_bundle import LoadedLabelingBundle
from pdomain_ocr_labeler_spa.core.project_state import PageState
from pdomain_ocr_labeler_spa.core.typography_review import (
    StaleTypographyBindingError,
    TypographyAppendEntry,
    TypographyBinding,
    TypographyCorrectionLog,
    stable_page_id,
    stable_word_id,
)
from pdomain_ocr_labeler_spa.core.typography_review_counts import TypographyReviewCountsJournal
from pdomain_ocr_labeler_spa.settings import Settings


def _sha(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def _setup_client(
    tmp_path: Path,
    words: list[tuple[str, bool]],
) -> tuple[TestClient, str, list[str], Path]:
    project_root = tmp_path / "book"
    project_root.mkdir(parents=True)
    image = project_root / "page001.png"
    image.write_bytes(b"fake-page-bytes")
    project_id = "book"
    page_id = stable_page_id(project_id=project_id, page_index=0)

    app = build_app(Settings(mode="api_only", data_root=tmp_path / "data"))
    app.state.project_state.set_loaded_project(
        Project(
            project_id=project_id,
            project_root=project_root,
            image_paths=[image],
            ground_truth_map={image.name: " ".join(text for text, _ in words)},
            total_pages=1,
        )
    )
    app.state.active_project_carrier.set_active_project(project_root)

    page_words = [
        SimpleNamespace(
            text=f"ocr-{idx}",
            ground_truth_text=text,
            word_labels=["validated"] if validated else [],
        )
        for idx, (text, validated) in enumerate(words)
    ]
    page = SimpleNamespace(
        words=page_words,
        lines=[SimpleNamespace(words=page_words)],
        to_dict=lambda: {
            "words": [
                {
                    "text": w.text,
                    "ground_truth_text": w.ground_truth_text,
                    "word_labels": w.word_labels,
                }
                for w in page_words
            ]
        },
    )
    app.state.project_state.set_page_state(
        0,
        PageState(
            page_index=0,
            page_record=PageLoadOutcome(page_index=0, source=PageSource.FILESYSTEM, payload=page),
        ),
    )

    word_ids = [
        stable_word_id(project_id=project_id, page_id=page_id, reading_order=idx, text=f"ocr-{idx}")
        for idx in range(len(words))
    ]
    return TestClient(app), page_id, word_ids, project_root


def test_batch_mark_remaining_regular_completes_page_and_updates_rollup(tmp_path: Path) -> None:
    client, page_id, word_ids, project_root = _setup_client(
        tmp_path, [("Alpha", True), ("Beta", True), ("Gamma", True)]
    )
    resp = client.post(
        "/api/projects/book/pages/0/typography/corrections-batch",
        json={"mark_remaining_regular": True, "labeler_id": "llm-batch"},
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["applied_count"] == 3
    assert body["regular_marked_count"] == 3
    assert body["override_count"] == 0
    assert body["skipped_count"] == 0
    assert body["applied_word_ids"] == word_ids
    assert body["review"]["complete"] is True
    assert body["review"]["typography_reviewed_words"] == 3
    assert body["review"]["text_reviewed_words"] == 3
    assert body["review"]["blocked_words"] == 0

    # Verify rollup journal recorded the complete count.
    rollup = TypographyReviewCountsJournal(project_root).latest_by_page()
    assert page_id in rollup
    assert rollup[page_id].typography_reviewed_words == 3
    assert rollup[page_id].total_words == 3

    # Verify individual head endpoints agree.
    head = client.get(f"/api/projects/book/pages/0/typography/words/{word_ids[0]}/head").json()
    assert head["typography_reviewed"] is True
    assert head["revision"] == 1
    assert head["correction"]["decision"] == "reviewed_regular"
    assert head["correction"]["labeler_id"] == "llm-batch"


def test_batch_overrides_with_full_and_partial_spans_plus_mark_remaining_regular(tmp_path: Path) -> None:
    client, _page_id, word_ids, _root = _setup_client(
        tmp_path, [("Preface", True), ("ItalicWord", True), ("Normal", True)]
    )
    resp = client.post(
        "/api/projects/book/pages/0/typography/corrections-batch",
        json={
            "mark_remaining_regular": True,
            "labeler_id": "llm-haiku",
            "overrides": [
                {
                    "word_id": word_ids[0],
                    "decision": "approved_edit",
                    "spans": [
                        {
                            "label": "small_caps",
                            "label_source": "model",
                            "confidence_tier": "silver",
                        }
                    ],
                },
                {
                    "word_id": word_ids[1],
                    "decision": "approved_edit",
                    "spans": [
                        {"label": "italic", "start": 0, "end": 6},
                        {"label": "bold", "start": 6, "end": 10},
                    ],
                },
            ],
        },
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["applied_count"] == 3
    assert body["override_count"] == 2
    assert body["regular_marked_count"] == 1
    assert body["review"]["complete"] is True

    head0 = client.get(f"/api/projects/book/pages/0/typography/words/{word_ids[0]}/head").json()
    rep0 = head0["correction"]["replacement"]
    assert rep0["label_states"]["small_caps"] == "positive"
    assert rep0["label_states"]["italic"] == "negative"
    assert rep0["spans"][0]["start"] == 0
    assert rep0["spans"][0]["end"] == len("Preface")
    assert rep0["spans"][0]["label_source"] == "model"
    assert rep0["spans"][0]["confidence_tier"] == "silver"
    assert rep0["whole_word_labels"] == ["small_caps"]

    head1 = client.get(f"/api/projects/book/pages/0/typography/words/{word_ids[1]}/head").json()
    rep1 = head1["correction"]["replacement"]
    assert rep1["label_states"]["italic"] == "positive"
    assert rep1["label_states"]["bold"] == "positive"
    assert rep1["label_states"]["small_caps"] == "negative"
    assert [(s["label"], s["start"], s["end"]) for s in rep1["spans"]] == [
        ("italic", 0, 6),
        ("bold", 6, 10),
    ]

    head2 = client.get(f"/api/projects/book/pages/0/typography/words/{word_ids[2]}/head").json()
    assert head2["correction"]["decision"] == "reviewed_regular"


def test_batch_skip_already_reviewed_and_superseding_override(tmp_path: Path) -> None:
    client, _page_id, word_ids, _root = _setup_client(tmp_path, [("One", True), ("Two", True)])

    first = client.post(
        "/api/projects/book/pages/0/typography/corrections-batch",
        json={"mark_remaining_regular": True},
    )
    assert first.status_code == 200
    assert first.json()["applied_count"] == 2

    # Second run with skip_already_reviewed=True (default) skips all words.
    second = client.post(
        "/api/projects/book/pages/0/typography/corrections-batch",
        json={"mark_remaining_regular": True},
    )
    assert second.status_code == 200
    assert second.json()["applied_count"] == 0
    assert second.json()["skipped_count"] == 2

    # Explicit override supersedes word 0 while skipping already-reviewed word 1.
    third = client.post(
        "/api/projects/book/pages/0/typography/corrections-batch",
        json={
            "mark_remaining_regular": True,
            "skip_already_reviewed": True,
            "overrides": [{"word_id": word_ids[0], "spans": [{"label": "italic"}]}],
        },
    )
    assert third.status_code == 200, third.text
    assert third.json()["applied_count"] == 1
    assert third.json()["override_count"] == 1
    assert third.json()["skipped_count"] == 1
    head0 = client.get(f"/api/projects/book/pages/0/typography/words/{word_ids[0]}/head").json()
    assert head0["revision"] == 2
    assert head0["correction"]["supersedes_id"] is not None
    assert head0["correction"]["replacement_word_revision"] == 2

    # With skip_already_reviewed=False, remaining words also get superseded cleanly.
    fourth = client.post(
        "/api/projects/book/pages/0/typography/corrections-batch",
        json={"mark_remaining_regular": True, "skip_already_reviewed": False},
    )
    assert fourth.status_code == 200, fourth.text
    assert fourth.json()["applied_count"] == 2
    assert fourth.json()["skipped_count"] == 0


def test_batch_reject_decision_and_empty_page(tmp_path: Path) -> None:
    client, _page_id, word_ids, _root = _setup_client(tmp_path, [("Word", True)])
    resp = client.post(
        "/api/projects/book/pages/0/typography/corrections-batch",
        json={"overrides": [{"word_id": word_ids[0], "decision": "reject_source"}]},
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["review"]["complete"] is False
    assert resp.json()["review"]["typography_reviewed_words"] == 0

    empty_client, _, _, _ = _setup_client(tmp_path / "empty_case", [])
    empty_resp = empty_client.post(
        "/api/projects/book/pages/0/typography/corrections-batch",
        json={"mark_remaining_regular": True},
    )
    assert empty_resp.status_code == 200
    assert empty_resp.json()["applied_count"] == 0
    assert empty_resp.json()["review"]["complete"] is True


def test_batch_validation_errors_are_atomic_and_leave_journal_untouched(tmp_path: Path) -> None:
    client, page_id, word_ids, project_root = _setup_client(tmp_path, [("Alpha", True), ("Beta", True)])
    log = TypographyCorrectionLog(project_root, corpus_root=project_root.parent)

    # Unknown word_id -> 404
    r_missing = client.post(
        "/api/projects/book/pages/0/typography/corrections-batch",
        json={
            "overrides": [
                {"word_id": word_ids[0], "spans": [{"label": "italic"}]},
                {"word_id": "nonexistent-word", "spans": [{"label": "italic"}]},
            ]
        },
    )
    assert r_missing.status_code == 404
    assert log.records(page_id) == ()

    # Duplicate word_id -> 422
    r_dup = client.post(
        "/api/projects/book/pages/0/typography/corrections-batch",
        json={
            "overrides": [
                {"word_id": word_ids[0], "spans": [{"label": "italic"}]},
                {"word_id": word_ids[0], "spans": [{"label": "bold"}]},
            ]
        },
    )
    assert r_dup.status_code == 422
    assert log.records(page_id) == ()

    # Stale taxonomy hash -> 422
    r_stale = client.post(
        "/api/projects/book/pages/0/typography/corrections-batch",
        json={"mark_remaining_regular": True, "taxonomy_hash": "0" * 64},
    )
    assert r_stale.status_code == 422

    # Unknown label -> 422
    r_unknown_label = client.post(
        "/api/projects/book/pages/0/typography/corrections-batch",
        json={"overrides": [{"word_id": word_ids[0], "spans": [{"label": "not_a_label"}]}]},
    )
    assert r_unknown_label.status_code == 422

    # Out-of-bounds span -> 422
    r_oob = client.post(
        "/api/projects/book/pages/0/typography/corrections-batch",
        json={"overrides": [{"word_id": word_ids[0], "spans": [{"label": "italic", "start": 0, "end": 99}]}]},
    )
    assert r_oob.status_code == 422

    # reviewed_regular with spans -> 422
    r_reg_span = client.post(
        "/api/projects/book/pages/0/typography/corrections-batch",
        json={
            "overrides": [
                {"word_id": word_ids[0], "decision": "reviewed_regular", "spans": [{"label": "italic"}]}
            ]
        },
    )
    assert r_reg_span.status_code == 422

    # reject_source with spans -> 422
    r_rej_span = client.post(
        "/api/projects/book/pages/0/typography/corrections-batch",
        json={
            "overrides": [
                {"word_id": word_ids[0], "decision": "reject_source", "spans": [{"label": "italic"}]}
            ]
        },
    )
    assert r_rej_span.status_code == 422
    assert log.records(page_id) == ()


def test_batch_with_loaded_labeling_bundle_publishes_server_artifacts(tmp_path: Path) -> None:
    client, page_id, word_ids, project_root = _setup_client(tmp_path, [("Word", True)])
    head = client.get(f"/api/projects/book/pages/0/typography/words/{word_ids[0]}/head").json()
    page_payload = b'{"page": 0}'
    image_payload = (project_root / "page001.png").read_bytes()
    page_sha = hashlib.sha256(page_payload).hexdigest()
    image_sha = hashlib.sha256(image_payload).hexdigest()
    config_hash = "c" * 64
    page_head_sha = hashlib.sha256(
        (
            '{"configuration_hash":"'
            + config_hash
            + '","image_sha256":"'
            + image_sha
            + '","page_id":"'
            + page_id
            + '","page_sha256":"'
            + page_sha
            + '"}\n'
        ).encode()
    ).hexdigest()
    bundle = LabelingBundle(
        schema_version=REVIEW_CONTRACT_VERSION,
        configuration_hash=config_hash,
        taxonomy=TYPOGRAPHY_TAXONOMY,
        page_id=page_id,
        page_sha256=page_sha,
        image_sha256=image_sha,
        text_sha256=_sha("Word"),
        page_head_sha256=page_head_sha,
        artifacts=(
            ArtifactReference(
                artifact_id="source-page",
                relative_path="page.json",
                sha256=page_sha,
                media_type="application/json",
            ),
            ArtifactReference(
                artifact_id="source-image",
                relative_path="page001.png",
                sha256=image_sha,
                media_type="image/png",
            ),
        ),
        evidence=(
            Evidence(
                evidence_id="ev-1",
                artifact_id="source-image",
                artifact_sha256=image_sha,
                byte_start=0,
                byte_end=1,
            ),
        ),
        words=(
            WordTypography(
                word_id=word_ids[0],
                text="Word",
                text_sha256=_sha("Word"),
                page_content_sha256=page_sha,
                image_artifact_sha256=image_sha,
                grapheme_map_version=GRAPHEME_SEGMENTATION_VERSION,
                taxonomy_version=TYPOGRAPHY_TAXONOMY.version,
                taxonomy_hash=TYPOGRAPHY_TAXONOMY.taxonomy_hash,
                label_states={label.value: LabelState.UNKNOWN for label in TYPOGRAPHY_TAXONOMY.labels},
                source_evidence_ids=("ev-1",),
            ),
        ),
    )
    project = client.app.state.project_state.loaded_project  # type: ignore[attr-defined]
    assert project is not None
    loaded = LoadedLabelingBundle(
        root=project_root,
        bundle=bundle,
        artifact_paths={
            "source-page": project_root / "page.json",
            "source-image": project_root / "page001.png",
        },
        artifact_payloads={"source-page": page_payload, "source-image": image_payload},
        image_descriptor=os.open(project_root / "page001.png", os.O_RDONLY),
    )
    client.app.state.project_state.set_loaded_project(  # type: ignore[attr-defined]
        project,
        labeling_bundle=loaded,
    )
    assert head is not None
    try:
        resp = client.post(
            "/api/projects/book/pages/0/typography/corrections-batch",
            json={"mark_remaining_regular": True},
        )
        assert resp.status_code == 200, resp.text
        assert resp.json()["applied_count"] == 1
        assert resp.json()["review"]["typography_reviewed_words"] == 1
    finally:
        client.app.state.project_state.clear()  # type: ignore[attr-defined]


def test_correction_log_append_batch_is_atomic_on_stale_second_entry(tmp_path: Path) -> None:
    project_root = tmp_path / "atomic"
    project_root.mkdir()
    log = TypographyCorrectionLog(project_root, corpus_root=tmp_path)
    logical_page_id = stable_page_id(project_id="atomic", page_index=0)
    wid0 = stable_word_id(project_id="atomic", page_id=logical_page_id, reading_order=0, text="a")
    wid1 = stable_word_id(project_id="atomic", page_id=logical_page_id, reading_order=1, text="b")
    binding0 = TypographyBinding(
        page_sha256="1" * 64,
        image_sha256="2" * 64,
        text_sha256=_sha("a"),
        page_head_sha256="3" * 64,
        word_revision=0,
    )
    binding1 = TypographyBinding(
        page_sha256="1" * 64,
        image_sha256="2" * 64,
        text_sha256=_sha("b"),
        page_head_sha256="3" * 64,
        word_revision=0,
    )
    all_neg = {label.value: LabelState.NEGATIVE for label in TYPOGRAPHY_TAXONOMY.labels}
    c0 = TypographyCorrection(
        correction_id="corr-0",
        word_id=wid0,
        revision=1,
        supersedes_id=None,
        base_page_sha256=binding0.page_sha256,
        base_image_sha256=binding0.image_sha256,
        base_text_sha256=binding0.text_sha256,
        base_word_revision=0,
        replacement_text_sha256=binding0.text_sha256,
        replacement_page_sha256=binding0.page_sha256,
        replacement_image_sha256=binding0.image_sha256,
        replacement_page_head_sha256=binding0.page_head_sha256,
        replacement_word_revision=1,
        taxonomy_version=TYPOGRAPHY_TAXONOMY.version,
        taxonomy_hash=TYPOGRAPHY_TAXONOMY.taxonomy_hash,
        grapheme_map_version=GRAPHEME_SEGMENTATION_VERSION,
        page_head_sha256=binding0.page_head_sha256,
        labeler_id="local",
        decision=CorrectionDecision.REVIEWED_REGULAR,
        replacement=WordTypography(
            word_id=wid0,
            text="a",
            text_sha256=binding0.text_sha256,
            page_content_sha256=binding0.page_sha256,
            image_artifact_sha256=binding0.image_sha256,
            grapheme_map_version=GRAPHEME_SEGMENTATION_VERSION,
            taxonomy_version=TYPOGRAPHY_TAXONOMY.version,
            taxonomy_hash=TYPOGRAPHY_TAXONOMY.taxonomy_hash,
            label_states=all_neg,
            source_evidence_ids=("ev",),
            word_revision=1,
            review_state=ReviewState.REVIEWED_REGULAR,
        ),
    )
    # Second correction deliberately has wrong revision (2 without prior head) -> StaleTypographyBindingError
    c1_bad = TypographyCorrection(
        correction_id="corr-1",
        word_id=wid1,
        revision=2,
        supersedes_id="nonexistent",
        base_page_sha256=binding1.page_sha256,
        base_image_sha256=binding1.image_sha256,
        base_text_sha256=binding1.text_sha256,
        base_word_revision=0,
        replacement_text_sha256=binding1.text_sha256,
        replacement_page_sha256=binding1.page_sha256,
        replacement_image_sha256=binding1.image_sha256,
        replacement_page_head_sha256=binding1.page_head_sha256,
        replacement_word_revision=1,
        taxonomy_version=TYPOGRAPHY_TAXONOMY.version,
        taxonomy_hash=TYPOGRAPHY_TAXONOMY.taxonomy_hash,
        grapheme_map_version=GRAPHEME_SEGMENTATION_VERSION,
        page_head_sha256=binding1.page_head_sha256,
        labeler_id="local",
        decision=CorrectionDecision.REVIEWED_REGULAR,
        replacement=WordTypography(
            word_id=wid1,
            text="b",
            text_sha256=binding1.text_sha256,
            page_content_sha256=binding1.page_sha256,
            image_artifact_sha256=binding1.image_sha256,
            grapheme_map_version=GRAPHEME_SEGMENTATION_VERSION,
            taxonomy_version=TYPOGRAPHY_TAXONOMY.version,
            taxonomy_hash=TYPOGRAPHY_TAXONOMY.taxonomy_hash,
            label_states=all_neg,
            source_evidence_ids=("ev",),
            word_revision=1,
            review_state=ReviewState.REVIEWED_REGULAR,
        ),
    )
    with pytest.raises(StaleTypographyBindingError):
        log.append_batch(
            (
                TypographyAppendEntry(correction=c0, current=binding0),
                TypographyAppendEntry(correction=c1_bad, current=binding1),
            ),
            logical_page_id=logical_page_id,
        )
    assert log.records(logical_page_id) == ()
