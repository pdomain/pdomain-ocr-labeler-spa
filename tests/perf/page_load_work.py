"""Deterministic work-count budget for ``GET /api/projects/{id}/pages/{idx}``.

Exercises the real FastAPI app (``build_app``), ``LabelerPageStore``,
``_ingest_ocr_result``, ``ensure_page_model``, and ``_image_drift_for_page``
across three phases:

1. Cold fetch of 5 stored pages: each page loads once from the cached lane and
   hashes its source PNG once to establish the image-drift baseline.
2. Warm repeated fetches (25 requests, 5 per page): zero extra loader probes
   and zero extra SHA-256 file hashes.
3. Single-file disk modification on page 2 followed by re-fetching all 5 pages:
   exactly one extra SHA-256 hash (page 2 only) and ``image_drift`` reported
   only on page 2.
"""

from __future__ import annotations

import hashlib
import io
import json
import sys
import tempfile
from collections import Counter
from contextlib import ExitStack
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch
from uuid import uuid4

from fastapi.testclient import TestClient
from PIL import Image

from pdomain_ocr_labeler_spa.adapters.ocr.local_doctr import _ingest_ocr_result
from pdomain_ocr_labeler_spa.api import pages as pages_mod
from pdomain_ocr_labeler_spa.bootstrap import build_app
from pdomain_ocr_labeler_spa.core.page_state import PageLoadOutcome, PageSource
from pdomain_ocr_labeler_spa.core.persistence.page_store import LabelerPageStore
from pdomain_ocr_labeler_spa.settings import Settings


def _make_png(color: tuple[int, int, int], size: tuple[int, int] = (16, 16)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", size, color=color).save(buf, format="PNG")
    return buf.getvalue()


@dataclass
class _StubPage:
    """Minimal duck-typed ``Page`` carrying empty lines/paragraphs."""

    lines: list[object] = field(default_factory=list)
    paragraphs: list[object] = field(default_factory=list)


class _CountingCachedLoader:
    """Warm-store-backed loader whose calls are counted per operation."""

    def __init__(self, counts: Counter[str]) -> None:
        self._counts = counts

    def load_labeled(self, page_index: int) -> PageLoadOutcome | None:
        self._counts["load_labeled"] += 1
        del page_index
        return None

    def load_cached(self, page_index: int) -> PageLoadOutcome | None:
        self._counts["load_cached"] += 1
        return PageLoadOutcome(
            page_index=page_index,
            source=PageSource.CACHED_OCR,
            payload=_StubPage(),
        )

    def run_ocr(
        self,
        page_index: int,
        *,
        edited_image_bytes: bytes | None = None,
        page_kind: object | None = None,
    ) -> PageLoadOutcome:
        self._counts["run_ocr"] += 1
        del edited_image_bytes, page_kind
        raise AssertionError(f"unexpected OCR on warm-store page {page_index}")


def _write_project_images(proj_dir: Path, page_count: int) -> list[Path]:
    image_paths: list[Path] = []
    for idx in range(page_count):
        img_path = proj_dir / f"{idx + 1:03d}.png"
        img_path.write_bytes(_make_png((idx * 40, 128, 255 - idx * 40)))
        image_paths.append(img_path)
    return image_paths


def _ingest_pages_into_store(store: LabelerPageStore, image_paths: list[Path]) -> dict[int, Any]:
    page_ids: dict[int, Any] = {}
    for idx, img_path in enumerate(image_paths):
        fake_page = MagicMock()
        fake_page.page_id = uuid4()
        fake_page.to_dict.return_value = {"page_id": str(fake_page.page_id), "lines": []}
        agg = _ingest_ocr_result(
            page=fake_page,
            image_bytes=img_path.read_bytes(),
            page_index=idx,
            store=store,
        )
        page_ids[idx] = agg.record.page_id
    return page_ids


def _run_phases(
    client: TestClient,
    *,
    project_state: Any,
    page_ids: dict[int, Any],
    image_paths: list[Path],
    loader_counts: Counter[str],
    get_hashes: Any,
    warm_rounds: int,
) -> dict[str, int]:
    page_count = len(page_ids)
    # Phase 1: cold fetch of every page + bind store page_id + establish drift baseline.
    for idx in range(page_count):
        r = client.get(f"/api/projects/perfbook/pages/{idx}")
        assert r.status_code == 200, r.text
        pstate = project_state.get_page_state(idx)
        assert pstate is not None
        pstate.page_id = page_ids[idx]
    for idx in range(page_count):
        r = client.get(f"/api/projects/perfbook/pages/{idx}")
        assert r.status_code == 200, r.text
        assert r.json()["image_drift"] is None

    cold_loader_calls = loader_counts["load_cached"]
    cold_ocr_calls = loader_counts["run_ocr"]
    cold_drift_hashes = get_hashes()
    assert cold_loader_calls == page_count
    assert cold_drift_hashes == page_count

    # Phase 2: warm repeated fetches across all pages.
    for _ in range(warm_rounds):
        for idx in range(page_count):
            r = client.get(f"/api/projects/perfbook/pages/{idx}")
            assert r.status_code == 200, r.text
            assert r.json()["image_drift"] is None

    warm_loader_calls = loader_counts["load_cached"] - cold_loader_calls
    warm_drift_hashes = get_hashes() - cold_drift_hashes

    # Phase 3: modify one page image on disk and re-fetch all pages.
    changed_idx = page_count // 2
    image_paths[changed_idx].write_bytes(_make_png((10, 20, 30), size=(24, 24)))
    before_change_hashes = get_hashes()
    for idx in range(page_count):
        r = client.get(f"/api/projects/perfbook/pages/{idx}")
        assert r.status_code == 200, r.text
        drift = r.json()["image_drift"]
        if idx == changed_idx:
            assert drift is not None and drift["error"] == "image_changed"
        else:
            assert drift is None
    one_file_change_hashes = get_hashes() - before_change_hashes

    return {
        "cold.drift_hashes": cold_drift_hashes,
        "cold.loader_calls": cold_loader_calls,
        "cold.ocr_calls": cold_ocr_calls,
        "one_file_change.drift_hashes": one_file_change_hashes,
        "warm.drift_hashes": warm_drift_hashes,
        "warm.loader_calls": warm_loader_calls,
    }


class _CountingHashlib:
    """Boundary proxy for ``pages_mod.hashlib`` counting only page-drift SHA-256 calls."""

    def __init__(self) -> None:
        self.sha256_calls = 0

    def sha256(self, *args: Any, **kwargs: Any) -> Any:
        self.sha256_calls += 1
        return hashlib.sha256(*args, **kwargs)


def measure(page_count: int = 5, warm_rounds: int = 5) -> dict[str, int]:
    """Run cold, warm, and single-file-change GETs and return deterministic work counts."""
    loader_counts: Counter[str] = Counter()
    counting_hashlib = _CountingHashlib()

    with tempfile.TemporaryDirectory(prefix="labeler-perf-budget-") as tmp_dir:
        tmp_path = Path(tmp_dir)
        projects_root = tmp_path / "projects"
        proj_dir = projects_root / "perfbook"
        proj_dir.mkdir(parents=True)

        image_paths = _write_project_images(proj_dir, page_count)
        settings = Settings(
            host="127.0.0.1",
            port=8080,
            config_root=tmp_path / "config",
            data_root=tmp_path / "data",
            cache_root=tmp_path / "cache",
            mode="api_only",
            source_projects_root=projects_root,
            no_prefetch=True,
        )
        app = build_app(settings)
        app.state.job_runner.context["page_loader"] = _CountingCachedLoader(loader_counts)

        with ExitStack() as stack:
            client = stack.enter_context(TestClient(app))
            load_resp = client.post("/api/projects/load", json={"project_root": str(proj_dir)})
            assert load_resp.status_code == 200, load_resp.text
            page_ids = _ingest_pages_into_store(app.state.page_store, image_paths)
            stack.enter_context(patch.object(pages_mod, "hashlib", counting_hashlib))
            return _run_phases(
                client,
                project_state=app.state.project_state,
                page_ids=page_ids,
                image_paths=image_paths,
                loader_counts=loader_counts,
                get_hashes=lambda: counting_hashlib.sha256_calls,
                warm_rounds=warm_rounds,
            )


if __name__ == "__main__":
    sys.stdout.write(json.dumps(measure(), sort_keys=True) + "\n")
