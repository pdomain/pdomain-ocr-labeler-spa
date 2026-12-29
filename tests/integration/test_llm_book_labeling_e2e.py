"""Exercise the subscription labeling workflow without model or corpus access."""

from __future__ import annotations

import hashlib
import io
import shutil
import sys
from collections import Counter
from pathlib import Path
from typing import TYPE_CHECKING

import httpx
import pytest
from fastapi.testclient import TestClient
from PIL import Image, ImageDraw
from pydantic import JsonValue, TypeAdapter

from pdomain_ocr_labeler_spa.adapters.ocr import tesseract
from pdomain_ocr_labeler_spa.adapters.source_data import SourceDataBridge
from pdomain_ocr_labeler_spa.api.typography import TYPOGRAPHY_TAXONOMY
from pdomain_ocr_labeler_spa.bootstrap import build_app
from pdomain_ocr_labeler_spa.control_cli import ControlClient, ControlError, ImageResult, Options
from pdomain_ocr_labeler_spa.settings import Settings
from tests.unit.core.persistence.test_book_labeling_session import _write_book

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping, Sequence

pytestmark = pytest.mark.skipif(sys.platform != "linux", reason="prepared books require Linux sealed leases")

_JSON_OBJECT = TypeAdapter[dict[str, JsonValue]](dict[str, JsonValue])
_ACTOR = "subscription-agent-fixture"
_PROJECT = "project"
_OCR = ("oftice", "fea", "notez", "plain")
_SILVER = (("office", "sea", "note2", "plain"), ("office", "sea", "note3", "again"))
_GOLD = ("archive", "coast", "mark4", "human")
_COLORS = ((255, 255, 255), (245, 245, 245), (235, 235, 235))
_BOX_WIDTH = 60
_BOX_HEIGHT = 24


def _scan(words: tuple[str, ...], page_index: int) -> bytes:
    background = _COLORS[page_index]
    image = Image.new("RGB", (272, 36), background)
    for index, word in enumerate(words):
        stamp = Image.new("RGB", (_BOX_WIDTH, _BOX_HEIGHT), background)
        draw = ImageDraw.Draw(stamp)
        if index == 0:
            visible = word.replace("ffi", "\ufb03")
            draw.text((7, 6), visible, fill="black", font_size=14)
            stamp = stamp.transform(
                stamp.size, Image.Transform.AFFINE, (1, 0.2, -4, 0, 1, 0), fillcolor=background
            )
        elif index == 1:
            draw.text((7, 8), word.upper().replace("S", "\u017f"), fill="black", font_size=11)
        elif index == 2:
            draw.text((7, 8), word[:-1], fill="black", font_size=12)
            draw.text((33, 5), word[-1], fill="black", font_size=8)
        else:
            draw.text((7, 8), word, fill="black", font_size=12)
        image.paste(stamp, (4 + index * 64, 4))
    payload = io.BytesIO()
    image.save(payload, format="PNG")
    return payload.getvalue()


def _use_fixture_engines(monkeypatch: pytest.MonkeyPatch, *, corpus: Path, scans: tuple[bytes, ...]) -> None:
    async def source_call(
        self: SourceDataBridge,
        request: Mapping[str, object],
        *,
        cancelled: Callable[[], bool] | None = None,
    ) -> dict[str, JsonValue]:
        assert cancelled is not None and not cancelled()
        assert request["project_id"] == _PROJECT
        page_keys = [f"{index:03d}.png" for index in range(len(scans))]
        if request["command"] == "pages":
            assert request["offset"] == 0
            return {"pages": [{"page_key": key} for key in page_keys], "next_offset": None}
        assert request["command"] == "prepare"
        assert request["page_keys"] == page_keys
        destination = self.output_root() if callable(self.output_root) else self.output_root
        assert destination is not None
        book = shutil.copytree(corpus / _PROJECT, destination / _PROJECT)
        return {
            "project_id": _PROJECT,
            "book_path": str(book),
            "manifest_path": str(book / "book-labeling-manifest.json"),
            "page_keys": list[JsonValue](page_keys),
            "alignment_summaries": [],
            "warnings": [],
        }

    async def ocr_process(
        arguments: Sequence[str],
        *,
        image_bytes: bytes | None = None,
        timeout_s: float,
        cancelled: Callable[[], bool] | None = None,
    ) -> str:
        assert timeout_s > 0
        assert cancelled is None or not cancelled()
        if arguments[-1] == "--version":
            return "tesseract fixture\n"
        if arguments[-1] == "--list-langs":
            return "List of available languages (1):\neng\n"
        assert arguments[-1] == "tsv"
        assert image_bytes in scans
        header = (
            "level\tpage_num\tblock_num\tpar_num\tline_num\tword_num\tleft\ttop\twidth\theight\tconf\ttext"
        )
        return "\n".join(
            [
                header,
                *(
                    f"5\t1\t1\t1\t1\t{index + 1}\t{4 + index * 64}\t4\t"
                    + f"{_BOX_WIDTH}\t{_BOX_HEIGHT}\t85\t{text}"
                    for index, text in enumerate(_OCR)
                ),
            ]
        )

    monkeypatch.setattr(SourceDataBridge, "call", source_call)
    monkeypatch.setattr(tesseract, "_execute", ocr_process)


def _http_transport(api: TestClient) -> httpx.MockTransport:
    def send(request: httpx.Request) -> httpx.Response:
        response = api.request(
            request.method,
            request.url.raw_path.decode(),
            headers=dict(request.headers),
            content=request.content,
        )
        return httpx.Response(response.status_code, headers=dict(response.headers), content=response.content)

    return httpx.MockTransport(send)


def _call(
    control: ControlClient,
    command: str,
    *arguments: str,
    body: dict[str, JsonValue] | None = None,
    wait: bool = False,
    silver: bool = False,
) -> dict[str, JsonValue]:
    result = control.execute(
        Options(
            command=command,
            arguments=list(arguments),
            body=body,
            wait=wait,
            timeout=15,
            actor=_ACTOR if silver else None,
            provenance_tier="llm_silver" if silver else None,
        )
    )
    assert isinstance(result, dict), result
    return result


def _mock_llm(crops: list[ImageResult], page_index: int) -> tuple[str, ...]:
    assert len(crops) == len(_OCR)
    for crop in crops:
        assert crop.mime_type == "image/png"
        with Image.open(io.BytesIO(crop.content)) as image:
            assert image.size == (_BOX_WIDTH, _BOX_HEIGHT)
            assert image.getpixel((0, 0)) == _COLORS[page_index]
            assert image.getextrema() != tuple((value, value) for value in _COLORS[page_index])
    return _SILVER[page_index]


def _edits(words: tuple[str, ...]) -> dict[str, JsonValue]:
    edits: list[JsonValue] = [
        {"line_index": 0, "word_index": index, "text": text} for index, text in enumerate(words)
    ]
    return {"edits": edits, "validate_updated": True}


def _review_typography(
    control: ControlClient, *, page_index: int, corrected: tuple[str, ...], silver: bool
) -> list[str]:
    indices = (_PROJECT, str(page_index))
    worklist = _call(control, "typography-worklist", *indices)
    words = worklist["words"]
    assert isinstance(words, list)
    entries = [_JSON_OBJECT.validate_python(word) for word in words]
    assert tuple(entry["text"] for entry in entries) == corrected
    word_ids: list[str] = []
    for entry in entries:
        word_id = entry["word_id"]
        assert isinstance(word_id, str)
        word_ids.append(word_id)
        head = _call(control, "typography-text-head", *indices, word_id)
        assert head["validated"] is False
        validated = _call(
            control,
            "typography-text-validate",
            *indices,
            word_id,
            body={"expected_head": head["head_token"], "validated": True},
            silver=silver,
        )
        assert validated["validated"] is True

    span_specs = (("italic", 0), ("small_caps", 0), ("superscript", len(corrected[2]) - 1))
    overrides: list[JsonValue] = []
    for word_id, (label, start) in zip(word_ids[:3], span_specs, strict=True):
        span: dict[str, JsonValue] = {"label": label, "start": start}
        if silver:
            span.update(label_source="model", confidence_tier="silver")
        overrides.append({"word_id": word_id, "spans": [span]})
    batch = _call(
        control,
        "typography-batch",
        *indices,
        body={"overrides": overrides, "mark_remaining_regular": True},
        silver=silver,
    )
    assert batch["override_count"] == 3
    assert batch["regular_marked_count"] == 1
    review = _JSON_OBJECT.validate_python(batch["review"])
    assert review["complete"] is True
    heads = review["heads"]
    assert isinstance(heads, list) and len(heads) == len(corrected)
    expected_labels = {label.value for label in TYPOGRAPHY_TAXONOMY.labels if label.required_for_completion}
    assert len(expected_labels) == 9
    for head in heads:
        correction = _JSON_OBJECT.validate_python(head)
        replacement = _JSON_OBJECT.validate_python(correction["replacement"])
        states = _JSON_OBJECT.validate_python(replacement["label_states"])
        assert expected_labels <= states.keys()
        assert all(states[label] in ("positive", "negative") for label in expected_labels)
    return word_ids


def _review_silver(control: ControlClient, page_index: int) -> None:
    args = [_PROJECT, str(page_index)]
    page = _call(control, "page", *args)
    assert page["page_text_ocr"] == " ".join(_OCR)
    crops: list[ImageResult] = []
    for index in range(len(_OCR)):
        crop = control.execute(
            Options(command="crop", arguments=args, line_index=0, word_index=index, image_format="png")
        )
        assert isinstance(crop, ImageResult)
        crops.append(crop)
    corrected = _mock_llm(crops, page_index)
    updated = _call(control, "gt-batch", *args, body=_edits(corrected), silver=True)
    assert updated["page_text_gt"] == " ".join(corrected)
    _ = _review_typography(control, page_index=page_index, corrected=corrected, silver=True)

    for index, glyph_marks in enumerate(
        (
            {"ligatures": [{"kind": "ffi", "char_span": [1, 4]}]},
            {"long_s_positions": [0]},
            {},
            {},
        )
    ):
        body: dict[str, JsonValue] = {"annotations": _JSON_OBJECT.validate_python(glyph_marks)}
        _ = _call(control, "glyph", *args, "0", str(index), body=body, silver=True)


def _export(control: ControlClient, split: str, *, page_index: int | None = None) -> dict[str, JsonValue]:
    body: dict[str, JsonValue] = {"dataset_split": split, "scope": "all_validated", "page_index": None}
    if page_index is not None:
        body.update(scope="current", page_index=page_index)
    job = _call(control, "export", _PROJECT, body=body, wait=True)
    assert job["status"] == "complete"
    return _JSON_OBJECT.validate_python(job["result"])


def _manifest(root: Path) -> dict[str, JsonValue]:
    manifest = _JSON_OBJECT.validate_json((root / "manifest.json").read_bytes())
    projects = _JSON_OBJECT.validate_python(manifest["projects"])
    return _JSON_OBJECT.validate_python(projects[_PROJECT])


def _assert_exports(*, data_root: Path, book: Path, scans: tuple[bytes, ...]) -> None:
    train = data_root / "doctr-export"
    validation = data_root / "doctr-export-validation"
    train_manifest = _manifest(train)
    assert train_manifest["actor"] == _ACTOR
    assert train_manifest["dataset_split"] == "train"
    assert train_manifest["provenance_tier"] == "llm_silver"
    assert train_manifest["train_only"] is True
    assert train_manifest["pages"] == [
        {"page_index": index, "actor": _ACTOR, "provenance_tier": "llm_silver", "eval_role": "train"}
        for index in range(len(_SILVER))
    ]
    gold_manifest = _manifest(validation)
    assert gold_manifest["dataset_split"] == "validation"
    assert gold_manifest["provenance_tier"] == "human_gold"
    assert gold_manifest["train_only"] is False
    assert gold_manifest["page_count"] == 1

    recognition = train / _PROJECT / "all" / "recognition"
    train_labels = _JSON_OBJECT.validate_json((recognition / "labels.json").read_bytes())
    assert Counter(train_labels.values()) == Counter(word for words in _SILVER for word in words)
    gold = validation / _PROJECT / "all" / "recognition"
    gold_labels = _JSON_OBJECT.validate_json((gold / "labels.json").read_bytes())
    assert set(gold_labels.values()) == set(_GOLD)
    assert not train_labels.keys() & gold_labels.keys()
    features = _JSON_OBJECT.validate_json((recognition / "glyph_features.json").read_bytes())
    assert features.keys() == train_labels.keys()
    for crop_id, text in train_labels.items():
        crop = recognition / "images" / crop_id
        with Image.open(crop) as exported:
            assert exported.size == (_BOX_WIDTH, _BOX_HEIGHT)
        assert features[crop_id] == {
            "ligatures": ["FFI"] if text == "office" else [],
            "long_s": text == "sea",
            "swash": False,
        }
    assert (train / _PROJECT / "all" / "detection" / "labels.json").is_file()
    for source in scans:
        image_sha = hashlib.sha256(source).hexdigest()
        assert (book / ".pd-pages" / "blobs" / image_sha).read_bytes() == source


def _assert_gold_review_isolation(control: ControlClient, *, page_index: int, word_id: str) -> None:
    gold_args = (_PROJECT, str(page_index))
    gold_page = _call(control, "page", *gold_args)
    gold_review = _call(control, "typography-review", *gold_args)
    gold_text = _call(control, "typography-text-head", *gold_args, word_id)
    with pytest.raises(ControlError, match="refuse non-gold"):
        _ = _call(control, "gt-batch", *gold_args, body=_edits(_SILVER[0]), silver=True)
    with pytest.raises(ControlError, match="refuse non-gold"):
        _ = _call(
            control,
            "typography-batch",
            *gold_args,
            body={"mark_remaining_regular": True, "skip_already_reviewed": False},
            silver=True,
        )
    with pytest.raises(ControlError, match="refuse non-gold"):
        _ = _call(
            control,
            "typography-text-validate",
            *gold_args,
            word_id,
            body={"expected_head": gold_text["head_token"], "validated": False},
            silver=True,
        )
    with pytest.raises(ControlError, match="refuse non-gold"):
        _ = _call(control, "glyph", *gold_args, "0", "0", body={"annotations": {"swash": True}}, silver=True)
    assert _call(control, "page", *gold_args) == gold_page
    assert _call(control, "typography-review", *gold_args) == gold_review
    assert _call(control, "typography-text-head", *gold_args, word_id) == gold_text


def test_mock_subscription_labels_prepared_book_without_contaminating_eval(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    corpus = tmp_path / "corpus"
    corpus.mkdir()
    texts = (*_SILVER, _GOLD)
    scans = tuple(_scan(words, index) for index, words in enumerate(texts))
    _ = _write_book(
        corpus / _PROJECT,
        page_count=len(texts),
        taxonomy=TYPOGRAPHY_TAXONOMY,
        page_texts=tuple(" ".join(words) for words in texts),
        page_images=scans,
    )
    _use_fixture_engines(monkeypatch, corpus=corpus, scans=scans)
    projects = tmp_path / "projects"
    projects.mkdir()
    settings = Settings(
        config_root=tmp_path / "config",
        data_root=tmp_path / "data",
        cache_root=tmp_path / "cache",
        pgdp_corpus_root=corpus,
        source_data_python=Path(sys.executable),
        source_projects_root=projects,
        mode="api_only",
        ocr_engine="tesseract",
        tesseract_binary=sys.executable,
        no_prefetch=True,
    )
    with (
        TestClient(build_app(settings)) as api,
        httpx.Client(base_url="http://testserver", transport=_http_transport(api)) as http,
    ):
        control = ControlClient(http)
        prepare = control.execute(
            Options(
                command="prepare",
                arguments=[_PROJECT],
                request_id="proof-pull-book",
                all_pages=True,
                wait=True,
                timeout=15,
            )
        )
        assert isinstance(prepare, dict) and prepare["status"] == "complete"
        prepared = _JSON_OBJECT.validate_python(prepare["result"])
        assert prepared["page_keys"] == ["000.png", "001.png", "002.png"]
        book = projects / _PROJECT
        assert prepared["book_path"] == str(book)
        assert prepared["manifest_path"] == str(book / "book-labeling-manifest.json")
        loaded = _call(control, "load", str(book))
        assert _JSON_OBJECT.validate_python(loaded["project"])["project_id"] == _PROJECT
        ocr = _call(control, "ocr-all", _PROJECT, body={"force": True}, wait=True)
        assert ocr["result"] == {
            "ocr_pages": 3,
            "kept_edited_pages": 0,
            "kept_edited_indices": [],
            "failed_pages": 0,
            "failures": [],
            "skipped_pages": 0,
            "skipped_indices": [],
        }
        for index in range(len(_SILVER)):
            _review_silver(control, index)
        save = _call(control, "save-all", _PROJECT, wait=True, silver=True)
        assert save["status"] == "complete"
        assert _JSON_OBJECT.validate_python(save["result"])["failures"] == []
        assert _export(control, "train")["words_exported_recognition"] == 8

        for split in ("validation", "test"):
            with pytest.raises(ControlError, match="train-only"):
                _ = _export(control, split, page_index=0)

        gold_index = len(_SILVER)
        gold_args = (_PROJECT, str(gold_index))
        _ = _call(control, "gt-batch", *gold_args, body=_edits(_GOLD))
        gold_words = _review_typography(control, page_index=gold_index, corrected=_GOLD, silver=False)
        assert _export(control, "validation", page_index=gold_index)["words_exported_recognition"] == 4

        with pytest.raises(ControlError, match="cannot enter a train export"):
            _ = _export(control, "train", page_index=gold_index)
        _assert_gold_review_isolation(control, page_index=gold_index, word_id=gold_words[0])
    _assert_exports(data_root=settings.data_root, book=book, scans=scans)
