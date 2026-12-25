"""Unit tests for optional DocTR font/italic style prediction wiring in LocalDoctrPageLoader."""

from __future__ import annotations

import sys
import types
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, cast

import numpy as np

from pdomain_ocr_labeler_spa.adapters.ocr.local_doctr import LocalDoctrPageLoader
from pdomain_ocr_labeler_spa.core.models import Project
from pdomain_ocr_labeler_spa.core.page_to_line_matches import _word_to_word_match
from pdomain_ocr_labeler_spa.core.styles import StyleProposalLog

if TYPE_CHECKING:
    from pathlib import Path

    import pytest

    from pdomain_ocr_labeler_spa.core.ocr.predictor import PredictorCache


@dataclass
class _Pt:
    x: float
    y: float


@dataclass
class _BBox:
    top_left: _Pt
    bottom_right: _Pt
    is_normalized: bool = False


@dataclass
class _FakeWord:
    text: str
    bounding_box: _BBox
    text_style_labels: list[str] = field(default_factory=list)
    word_labels: list[str] = field(default_factory=list)
    word_components: list[str] = field(default_factory=list)
    ground_truth_text: str = ""
    font_style: Any = None


@dataclass
class _FakeLine:
    words: list[_FakeWord]


@dataclass
class _FakePage:
    lines: list[_FakeLine]
    width: int = 100
    height: int = 100
    page_kind: Any = None

    def add_ground_truth(self, _gt: str) -> None:
        return None


class _FakePredictor:
    def __init__(self, predictions: list[tuple[str, float]] | None = None) -> None:
        self._predictions = predictions
        self.font_style_predictor = self._predict_styles if predictions is not None else None
        self.crops_seen: int = 0

    def _predict_styles(self, crops: list[Any]) -> list[tuple[str, float]]:
        self.crops_seen = len(crops)
        assert self._predictions is not None
        return self._predictions


class _FakePredictorCache:
    def __init__(self, predictor: Any) -> None:
        self.predictor = predictor
        self.calls: list[tuple[str, str, str | None, str | None]] = []

    def get_or_create(
        self,
        detection_key: str,
        recognition_key: str,
        hf_revision: str | None,
        *,
        style_model: str | None = None,
    ) -> Any:
        self.calls.append((detection_key, recognition_key, hf_revision, style_model))
        return self.predictor


def _install_fake_doctr_document(monkeypatch: pytest.MonkeyPatch, page: _FakePage) -> None:
    fake_doc_mod: Any = types.ModuleType("pdomain_book_tools.ocr.document")

    class _FakeDocument:
        @staticmethod
        def from_image_ocr_via_doctr(*_args: Any, **_kwargs: Any) -> tuple[Any, int]:
            return types.SimpleNamespace(pages=[page]), 0

    fake_doc_mod.Document = _FakeDocument
    monkeypatch.setitem(sys.modules, "pdomain_book_tools.ocr.document", fake_doc_mod)


def _install_fake_cv2(monkeypatch: pytest.MonkeyPatch) -> None:
    fake_cv2: Any = types.ModuleType("cv2")

    def _imread(_path: str) -> Any:
        return np.zeros((100, 100, 3), dtype=np.uint8)

    fake_cv2.imread = _imread
    monkeypatch.setitem(sys.modules, "cv2", fake_cv2)


def test_local_doctr_attaches_style_predictions_without_mutating_text_style_labels(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    img_path = tmp_path / "001.png"
    img_path.write_bytes(b"fake-png")

    word0 = _FakeWord(
        text="Hello",
        bounding_box=_BBox(_Pt(5, 5), _Pt(40, 25)),
        text_style_labels=[],
    )
    word1 = _FakeWord(
        text="World",
        bounding_box=_BBox(_Pt(45, 5), _Pt(90, 25)),
        text_style_labels=["regular"],
    )
    page = _FakePage(lines=[_FakeLine(words=[word0, word1])])

    _install_fake_doctr_document(monkeypatch, page)
    _install_fake_cv2(monkeypatch)

    predictor = _FakePredictor(predictions=[("italic", 0.91), ("regular", 0.97)])
    cache = _FakePredictorCache(predictor)
    project = Project(
        project_id="proj-1",
        project_root=tmp_path,
        image_paths=[img_path],
        ground_truth_map={},
        total_pages=1,
    )
    loader = LocalDoctrPageLoader(
        project=project,
        predictor_cache=cast("PredictorCache", cache),
        detection_key="stock",
        recognition_key="stock",
        hf_revision=None,
        style_model="mobilenet_v3_small_font_style",
    )

    loader.run_ocr(0)

    # PredictorCache received style_model
    assert cache.calls == [("stock", "stock", None, "mobilenet_v3_small_font_style")]
    assert predictor.crops_seen == 2

    # Ground-truth text_style_labels MUST NOT be mutated
    assert word0.text_style_labels == []
    assert word1.text_style_labels == ["regular"]

    # Predictions are attached to style_predictions sidecar field
    assert getattr(word0, "style_predictions", None) == [
        {"label": "italics", "confidence": 0.91, "source": "predicted"}
    ]
    assert getattr(word1, "style_predictions", None) == [
        {"label": "regular", "confidence": 0.97, "source": "predicted"}
    ]

    # Proposals are journaled to StyleProposalLog
    log = StyleProposalLog(tmp_path)
    assert len(log.runs()) == 1
    assert log.runs()[0].model_id == "mobilenet_v3_small_font_style"
    proposals = log.proposals_for_page(0)
    assert [(p.word_index, p.predicted_label, p.confidence) for p in proposals] == [
        (0, "italics", 0.91),
        (1, "regular", 0.97),
    ]

    # Lifting into WordMatch populates style_predictions and keeps text_style_labels untouched
    wm0 = _word_to_word_match(0, 0, word0, page_width=100, page_height=100)
    assert wm0 is not None
    assert wm0.text_style_labels == []
    assert wm0.style_predictions is not None
    assert len(wm0.style_predictions) == 1
    assert wm0.style_predictions[0].label == "italics"
    assert wm0.style_predictions[0].confidence == 0.91
    assert wm0.style_predictions[0].source == "predicted"


def test_local_doctr_without_style_model_leaves_style_predictions_unset(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    img_path = tmp_path / "001.png"
    img_path.write_bytes(b"fake-png")
    word0 = _FakeWord(text="Plain", bounding_box=_BBox(_Pt(5, 5), _Pt(40, 25)))
    page = _FakePage(lines=[_FakeLine(words=[word0])])

    _install_fake_doctr_document(monkeypatch, page)
    _install_fake_cv2(monkeypatch)

    predictor = _FakePredictor(predictions=None)
    cache = _FakePredictorCache(predictor)
    project = Project(
        project_id="proj-2",
        project_root=tmp_path,
        image_paths=[img_path],
        ground_truth_map={},
        total_pages=1,
    )
    loader = LocalDoctrPageLoader(
        project=project,
        predictor_cache=cast("PredictorCache", cache),
        detection_key="stock",
        recognition_key="stock",
        hf_revision=None,
    )

    loader.run_ocr(0)

    assert cache.calls == [("stock", "stock", None, None)]
    assert not hasattr(word0, "style_predictions")
    assert StyleProposalLog(tmp_path).proposals() == []
