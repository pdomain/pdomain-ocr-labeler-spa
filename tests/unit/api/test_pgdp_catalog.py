from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path

import pytest
from pydantic import JsonValue, ValidationError

from pdomain_ocr_labeler_spa.adapters.source_data import SourceDataBridge
from pdomain_ocr_labeler_spa.api.pgdp import (
    MAX_PREPARE_PAGE_KEYS,
    PrepareRequest,
    PrepareResponse,
    ProjectCatalog,
    prepare,
    projects,
)
from pdomain_ocr_labeler_spa.core.jobs.events import JobEventBroker
from pdomain_ocr_labeler_spa.core.jobs.runner import JobRunner


async def test_default_catalog_preserves_bounded_sparse_result_without_empty_filter(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bridge = SourceDataBridge(python=None, corpus_root=None, output_root=None)
    requests: list[Mapping[str, object]] = []

    async def call(request: Mapping[str, object], **_kwargs: object) -> dict[str, JsonValue]:
        requests.append(request)
        return {
            "projects": [],
            "offset": 0,
            "limit": 25,
            "next_offset": 25,
            "scanned_count": 25,
            "truncated": True,
            "warnings": [],
        }

    monkeypatch.setattr(bridge, "call", call)
    result = await projects(bridge=bridge, query="", limit=25, offset=0)
    assert isinstance(result, ProjectCatalog)
    assert result.truncated and result.next_offset == 25
    assert "query" not in requests[0]


def test_prepare_request_supports_whole_book_over_100_page_keys(tmp_path: Path) -> None:
    """REQ-5: PrepareRequest accepts >100 page_keys for whole-book PGDP preparation."""
    page_keys = [f"{idx:04d}.png" for idx in range(350)]
    body = PrepareRequest(project_id="projectID643ab41f2b9e6", page_keys=page_keys, request_id="req-350")
    assert len(body.page_keys) == 350
    assert body.all_pages is False

    fake_py = tmp_path / "python"
    fake_py.write_text("", encoding="utf-8")
    bridge = SourceDataBridge(python=fake_py, corpus_root=tmp_path, output_root=tmp_path)
    runner = JobRunner(JobEventBroker(), context={"source_data": bridge})
    resp = prepare(body=body, bridge=bridge, runner=runner)
    assert isinstance(resp, PrepareResponse)
    job = runner.get_job(resp.job_id)
    assert job is not None
    assert job.payload["project_id"] == "projectID643ab41f2b9e6"
    assert job.payload["page_keys"] == page_keys


def test_prepare_request_supports_all_pages_mode(tmp_path: Path) -> None:
    """REQ-5: PrepareRequest accepts all_pages=True without explicit page_keys."""
    body = PrepareRequest(project_id="projectIDall", all_pages=True, request_id="req-all")
    assert body.all_pages is True
    assert body.page_keys == []

    fake_py = tmp_path / "python"
    fake_py.write_text("", encoding="utf-8")
    bridge = SourceDataBridge(python=fake_py, corpus_root=tmp_path, output_root=tmp_path)
    runner = JobRunner(JobEventBroker(), context={"source_data": bridge})
    resp = prepare(body=body, bridge=bridge, runner=runner)
    assert isinstance(resp, PrepareResponse)
    job = runner.get_job(resp.job_id)
    assert job is not None
    assert job.payload == {"project_id": "projectIDall", "all_pages": True}


def test_prepare_request_validation_bounds() -> None:
    """REQ-5: PrepareRequest enforces non-empty selection, mutual exclusion, and upper bound."""
    with pytest.raises(ValidationError):
        PrepareRequest(project_id="p", page_keys=[], request_id="r1")

    with pytest.raises(ValidationError):
        PrepareRequest(project_id="p", page_keys=["001.png"], all_pages=True, request_id="r2")

    with pytest.raises(ValidationError):
        PrepareRequest(project_id="p", page_keys=["   "], request_id="r3")

    with pytest.raises(ValidationError):
        PrepareRequest(
            project_id="p",
            page_keys=[f"{idx:05d}.png" for idx in range(MAX_PREPARE_PAGE_KEYS + 1)],
            request_id="r4",
        )
