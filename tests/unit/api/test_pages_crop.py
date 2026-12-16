"""Unit tests for ``GET /api/projects/{id}/pages/{idx}/crop`` (REQ-3)."""

from __future__ import annotations

import io
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from pdomain_book_contracts.annotation import RegionRole
from pdomain_book_contracts.geometry.bounding_box import BoundingBox
from pdomain_book_tools.ocr.block import Block, BlockCategory, BlockChildType
from pdomain_book_tools.ocr.page import Page
from pdomain_book_tools.ocr.word import Word
from PIL import Image

from pdomain_ocr_labeler_spa.bootstrap import build_app
from pdomain_ocr_labeler_spa.core.models import PageSource
from pdomain_ocr_labeler_spa.core.page_state import PageLoadOutcome
from pdomain_ocr_labeler_spa.core.project_state import PageState
from pdomain_ocr_labeler_spa.core.typography_review import stable_page_id, stable_word_id
from pdomain_ocr_labeler_spa.settings import Settings


def _make_settings(tmp_path: Path, source_projects_root: Path | None = None) -> Settings:
    return Settings(
        host="127.0.0.1",
        port=8080,
        config_root=tmp_path / "config",
        data_root=tmp_path / "data",
        cache_root=tmp_path / "cache",
        mode="api_only",
        source_projects_root=source_projects_root,
    )


def _write_quadrant_png(path: Path, width: int = 200, height: int = 100) -> None:
    """Create a 200x100 PNG with distinct colors in four quadrants for crop verification."""
    img = Image.new("RGB", (width, height), color=(0, 0, 0))
    for y in range(height):
        for x in range(width):
            if x < width // 2 and y < height // 2:
                img.putpixel((x, y), (255, 0, 0))  # top-left: red
            elif x >= width // 2 and y < height // 2:
                img.putpixel((x, y), (0, 255, 0))  # top-right: green
            elif x < width // 2 and y >= height // 2:
                img.putpixel((x, y), (0, 0, 255))  # bottom-left: blue
            else:
                img.putpixel((x, y), (255, 255, 0))  # bottom-right: yellow
    img.save(path, format="PNG")


def _build_pixel_page(width: int = 200, height: int = 100) -> Page:
    word0 = Word(
        text="Alpha",
        bounding_box=BoundingBox.from_ltrb(10, 10, 50, 30, is_normalized=False),
        ocr_confidence=0.95,
    )
    word1 = Word(
        text="Beta",
        bounding_box=BoundingBox.from_ltrb(120, 10, 180, 40, is_normalized=False),
        ocr_confidence=0.95,
    )
    line0 = Block(
        items=[word0, word1],
        bounding_box=BoundingBox.from_ltrb(10, 10, 180, 40, is_normalized=False),
        child_type=BlockChildType.WORDS,
        block_category=BlockCategory.LINE,
    )
    region = Block(
        items=[line0],
        bounding_box=BoundingBox.from_ltrb(100, 50, 190, 90, is_normalized=False),
        child_type=BlockChildType.BLOCKS,
        block_category=BlockCategory.PARAGRAPH,
        block_role_labels=[RegionRole.PAGE_HEADER.value],
        additional_block_attributes={"region_id": "reg-header-1"},
    )
    return Page(
        width=width,
        height=height,
        page_index=0,
        blocks=[region],
        bounding_box=BoundingBox.from_ltrb(0, 0, width, height, is_normalized=False),
    )


def _build_normalized_page(width: int = 200, height: int = 100) -> Page:
    word0 = Word(
        text="NormWord",
        bounding_box=BoundingBox.from_ltrb(0.5, 0.5, 0.9, 0.9, is_normalized=True),
        ocr_confidence=0.95,
    )
    line0 = Block(
        items=[word0],
        bounding_box=BoundingBox.from_ltrb(0.5, 0.5, 0.9, 0.9, is_normalized=True),
        child_type=BlockChildType.WORDS,
        block_category=BlockCategory.LINE,
    )
    region = Block(
        items=[line0],
        bounding_box=BoundingBox.from_ltrb(0.0, 0.5, 0.5, 1.0, is_normalized=True),
        child_type=BlockChildType.BLOCKS,
        block_category=BlockCategory.PARAGRAPH,
        block_role_labels=[RegionRole.PARAGRAPH.value],
        additional_block_attributes={"region_id": "reg-norm-1"},
    )
    return Page(
        width=width,
        height=height,
        page_index=0,
        blocks=[region],
        bounding_box=BoundingBox.from_ltrb(0.0, 0.0, 1.0, 1.0, is_normalized=True),
    )


@pytest.fixture
def crop_client(tmp_path: Path) -> Iterator[TestClient]:
    root = tmp_path / "projects"
    proj = root / "cropbook"
    proj.mkdir(parents=True)
    _write_quadrant_png(proj / "001.png", width=200, height=100)
    settings = _make_settings(tmp_path, source_projects_root=root)
    app = build_app(settings)
    with TestClient(app) as client:
        resp = client.post("/api/projects/load", json={"project_root": str(proj)})
        assert resp.status_code == 200, resp.text
        yield client


def _attach_page(client: TestClient, page: object, page_index: int = 0) -> None:
    client.app.state.project_state.set_page_state(  # type: ignore[attr-defined]
        page_index,
        PageState(
            page_index=page_index,
            page_record=PageLoadOutcome(page_index=page_index, source=PageSource.FILESYSTEM, payload=page),
        ),
    )


def test_crop_by_bbox_jpeg_and_png_exact_pixels(crop_client: TestClient) -> None:
    resp = crop_client.get("/api/projects/cropbook/pages/0/crop?bbox=110,10,40,20&format=png")
    assert resp.status_code == 200, resp.text
    assert resp.headers["content-type"] == "image/png"
    assert resp.headers["x-crop-box"] == "110,10,150,30"
    assert resp.headers["x-crop-width"] == "40"
    assert resp.headers["x-crop-height"] == "20"
    assert "no-store" in resp.headers.get("cache-control", "")

    img = Image.open(io.BytesIO(resp.content))
    assert img.size == (40, 20)
    # Top-right quadrant is pure green (0, 255, 0).
    assert img.getpixel((20, 10)) == (0, 255, 0)

    jpeg_resp = crop_client.get("/api/projects/cropbook/pages/0/crop?bbox=10,10,30,20")
    assert jpeg_resp.status_code == 200, jpeg_resp.text
    assert jpeg_resp.headers["content-type"] == "image/jpeg"
    jpeg_img = Image.open(io.BytesIO(jpeg_resp.content))
    assert jpeg_img.size == (30, 20)


def test_crop_padding_expands_and_clamps_to_image_bounds(crop_client: TestClient) -> None:
    resp = crop_client.get("/api/projects/cropbook/pages/0/crop?bbox=5,5,20,10&padding=15&format=png")
    assert resp.status_code == 200, resp.text
    assert resp.headers["x-crop-box"] == "0,0,40,30"
    img = Image.open(io.BytesIO(resp.content))
    assert img.size == (40, 30)


def test_crop_width_scaling_preserves_aspect_ratio(crop_client: TestClient) -> None:
    resp = crop_client.get("/api/projects/cropbook/pages/0/crop?bbox=0,0,100,50&w=50&format=png")
    assert resp.status_code == 200, resp.text
    assert resp.headers["x-crop-width"] == "50"
    assert resp.headers["x-crop-height"] == "25"
    img = Image.open(io.BytesIO(resp.content))
    assert img.size == (50, 25)


def test_crop_by_word_line_word_id_and_region_pixel_space(crop_client: TestClient) -> None:
    _attach_page(crop_client, _build_pixel_page())

    # Word (0, 0): (10, 10, 50, 30) with padding 5 -> (5, 5, 55, 35) -> 50x30
    w_resp = crop_client.get(
        "/api/projects/cropbook/pages/0/crop?line_index=0&word_index=0&padding=5&format=png"
    )
    assert w_resp.status_code == 200, w_resp.text
    assert w_resp.headers["x-crop-box"] == "5,5,55,35"
    assert Image.open(io.BytesIO(w_resp.content)).size == (50, 30)

    # Word by stable word_id (word 1 = "Beta", reading order 1 -> (120, 10, 180, 40))
    logical_page_id = stable_page_id(project_id="cropbook", page_index=0)
    wid = stable_word_id(project_id="cropbook", page_id=logical_page_id, reading_order=1, text="Beta")
    wid_resp = crop_client.get(f"/api/projects/cropbook/pages/0/crop?word_id={wid}&format=png")
    assert wid_resp.status_code == 200, wid_resp.text
    assert wid_resp.headers["x-crop-box"] == "120,10,180,40"

    # Line 0: (10, 10, 180, 40)
    l_resp = crop_client.get("/api/projects/cropbook/pages/0/crop?line_index=0&format=png")
    assert l_resp.status_code == 200, l_resp.text
    assert l_resp.headers["x-crop-box"] == "10,10,180,40"

    # Confirmed region: (100, 50, 190, 90) -> yellow quadrant
    r_resp = crop_client.get("/api/projects/cropbook/pages/0/crop?region_id=reg-header-1&format=png")
    assert r_resp.status_code == 200, r_resp.text
    assert r_resp.headers["x-crop-box"] == "100,50,190,90"
    r_img = Image.open(io.BytesIO(r_resp.content))
    assert r_img.getpixel((10, 10)) == (255, 255, 0)


def test_crop_supports_normalized_word_and_region_boxes(crop_client: TestClient) -> None:
    _attach_page(crop_client, _build_normalized_page())

    # Normalized word (0.5, 0.5, 0.9, 0.9) on 200x100 -> (100, 50, 180, 90)
    w_resp = crop_client.get("/api/projects/cropbook/pages/0/crop?line_index=0&word_index=0&format=png")
    assert w_resp.status_code == 200, w_resp.text
    assert w_resp.headers["x-crop-box"] == "100,50,180,90"

    # Normalized region (0.0, 0.5, 0.5, 1.0) on 200x100 -> (0, 50, 100, 100) -> blue quadrant
    r_resp = crop_client.get("/api/projects/cropbook/pages/0/crop?region_id=reg-norm-1&format=png")
    assert r_resp.status_code == 200, r_resp.text
    assert r_resp.headers["x-crop-box"] == "0,50,100,100"
    assert Image.open(io.BytesIO(r_resp.content)).getpixel((10, 10)) == (0, 0, 255)


def test_crop_line_falls_back_to_union_of_word_boxes_when_line_bbox_missing(crop_client: TestClient) -> None:
    stub_page = SimpleNamespace(
        lines=[
            SimpleNamespace(
                bounding_box=None,
                words=[
                    SimpleNamespace(
                        text="A",
                        bounding_box=BoundingBox.from_ltrb(15, 20, 40, 35, is_normalized=False),
                    ),
                    SimpleNamespace(
                        text="B",
                        bounding_box=BoundingBox.from_ltrb(50, 15, 90, 45, is_normalized=False),
                    ),
                ],
            )
        ]
    )
    _attach_page(crop_client, stub_page)

    resp = crop_client.get("/api/projects/cropbook/pages/0/crop?line_index=0&format=png")
    assert resp.status_code == 200, resp.text
    assert resp.headers["x-crop-box"] == "15,15,90,45"


def test_crop_error_paths(crop_client: TestClient) -> None:
    # No target selector -> 400
    assert crop_client.get("/api/projects/cropbook/pages/0/crop").status_code == 400
    # Multiple target selectors -> 400
    assert (
        crop_client.get("/api/projects/cropbook/pages/0/crop?bbox=0,0,10,10&line_index=0").status_code == 400
    )
    # word_index without line_index -> 400
    assert crop_client.get("/api/projects/cropbook/pages/0/crop?word_index=0").status_code == 400
    # Malformed bbox -> 400
    assert crop_client.get("/api/projects/cropbook/pages/0/crop?bbox=1,2,3").status_code == 400
    assert crop_client.get("/api/projects/cropbook/pages/0/crop?bbox=1,2,0,10").status_code == 400
    # BBox completely outside image bounds -> 400
    assert crop_client.get("/api/projects/cropbook/pages/0/crop?bbox=500,500,20,20").status_code == 400
    # Narrow tall crop resized past 8000px height -> 400 (DoS guard)
    tall_resize = crop_client.get("/api/projects/cropbook/pages/0/crop?bbox=0,0,1,100&w=500")
    assert tall_resize.status_code == 400
    assert tall_resize.json()["error"] == "invalid_bbox"
    # Unloaded page for word/line/region -> 400 page_not_loaded
    unloaded = crop_client.get("/api/projects/cropbook/pages/0/crop?line_index=0")
    assert unloaded.status_code == 400
    assert unloaded.json()["error"] == "page_not_loaded"
    # Wrong project / page -> 404
    assert crop_client.get("/api/projects/other/pages/0/crop?bbox=0,0,10,10").status_code == 404
    assert crop_client.get("/api/projects/cropbook/pages/99/crop?bbox=0,0,10,10").status_code == 404

    # Attach page and check missing targets -> 404
    _attach_page(crop_client, _build_pixel_page())
    assert crop_client.get("/api/projects/cropbook/pages/0/crop?line_index=5").status_code == 404
    assert crop_client.get("/api/projects/cropbook/pages/0/crop?line_index=0&word_index=9").status_code == 404
    assert crop_client.get("/api/projects/cropbook/pages/0/crop?word_id=missing").status_code == 404
    assert crop_client.get("/api/projects/cropbook/pages/0/crop?region_id=missing").status_code == 404


def test_crop_route_openapi_declares_jpeg_and_png() -> None:
    schema = build_app().openapi()
    crop_paths = [p for p in schema.get("paths", {}) if p.endswith("/{page_index}/crop")]
    assert crop_paths
    content_200 = schema["paths"][crop_paths[0]]["get"]["responses"]["200"]["content"]
    assert "image/jpeg" in content_200
    assert "image/png" in content_200
