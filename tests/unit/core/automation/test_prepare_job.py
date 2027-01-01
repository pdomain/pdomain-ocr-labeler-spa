from __future__ import annotations

import asyncio
import sys
from pathlib import Path

import pytest

from pdomain_ocr_labeler_spa.adapters.source_data import SourceDataBridge
from pdomain_ocr_labeler_spa.core.jobs.events import JobEventBroker
from pdomain_ocr_labeler_spa.core.jobs.runner import JobRunner, JobStatus, to_public_job


async def _wait_job_terminal(broker: JobEventBroker, runner: JobRunner, job_id: str, timeout: float = 5.0):
    queue = await broker.listen(job_id)
    try:
        async with asyncio.timeout(timeout):
            job = runner.get_job(job_id)
            assert job is not None
            if job.status in {JobStatus.COMPLETE, JobStatus.ERROR, JobStatus.CANCELLED}:
                return job
            async for _event in broker.drain(queue):
                job = runner.get_job(job_id)
                assert job is not None
                if job.status in {JobStatus.COMPLETE, JobStatus.ERROR, JobStatus.CANCELLED}:
                    return job
            job = runner.get_job(job_id)
            assert job is not None
            return job
    finally:
        await broker.unlisten(job_id, queue)


async def test_terminal_prep_job_preserves_source_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    package = tmp_path / "pdomain_source_data"
    package.mkdir()
    (package / ".nobackup").touch()
    _ = (package / "__init__.py").write_text("")
    _ = (package / "pgdp_review_cli.py").write_text("""import json,sys
json.load(sys.stdin)
error={'code':'missing_rounds','message':'P3 missing','details':{'round':'P3'}}
print(json.dumps({'ok':False,'error':error}))
sys.exit(2)
""")
    monkeypatch.setenv("PYTHONPATH", str(tmp_path))
    bridge = SourceDataBridge(python=Path(sys.executable), corpus_root=tmp_path, output_root=tmp_path)
    broker = JobEventBroker()
    runner = JobRunner(broker, context={"source_data": bridge})
    job_id = runner.submit_idempotent(
        "prepare_pgdp", request_id="prep", payload={"project_id": "p", "page_keys": ["01.png"]}
    )
    background = asyncio.create_task(runner.run_forever())
    try:
        job = await _wait_job_terminal(broker, runner, job_id, timeout=3.0)
        assert job.status == JobStatus.ERROR
        result = to_public_job(job).result
        assert result is not None
        assert "source_error" in result
        assert result["source_error"] == {
            "error": "missing_rounds",
            "message": "P3 missing",
            "details": {"round": "P3"},
        }
        assert (
            runner.lookup_idempotent(
                "prepare_pgdp", request_id="prep", payload={"project_id": "p", "page_keys": ["01.png"]}
            )
            == job_id
        )
    finally:
        await runner.stop()
        await background


async def test_prepare_job_supports_over_100_explicit_page_keys(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """REQ-5: prepare_pgdp forwards >100 explicit page_keys to the source-data bridge."""
    package = tmp_path / "pdomain_source_data"
    package.mkdir()
    _ = (package / "__init__.py").write_text("")
    _ = (package / "pgdp_review_cli.py").write_text(
        """import json, sys
req = json.load(sys.stdin)
keys = req["page_keys"]
print(json.dumps({
    "ok": True,
    "result": {
        "project_id": req["project_id"],
        "book_path": "/tmp/book",
        "manifest_path": "/tmp/book/book-labeling-manifest.json",
        "page_keys": keys,
        "alignment_summaries": [],
        "warnings": [],
    },
}))
"""
    )
    monkeypatch.setenv("PYTHONPATH", str(tmp_path))
    bridge = SourceDataBridge(python=Path(sys.executable), corpus_root=tmp_path, output_root=tmp_path)
    broker = JobEventBroker()
    runner = JobRunner(broker, context={"source_data": bridge})
    page_keys = [f"{idx:04d}.png" for idx in range(250)]
    job_id = runner.submit_idempotent(
        "prepare_pgdp",
        request_id="prep-250",
        project_id="book250",
        payload={"project_id": "book250", "page_keys": page_keys},
    )
    background = asyncio.create_task(runner.run_forever())
    try:
        job = await _wait_job_terminal(broker, runner, job_id, timeout=5.0)
        assert job.status == JobStatus.COMPLETE, job.error_message
        assert job.result["page_keys"] == page_keys
    finally:
        await runner.stop()
        await background


async def test_prepare_job_all_pages_paginates_catalog_and_prepares_whole_book(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """REQ-5: all_pages=True paginates command='pages' until next_offset is None, then prepares."""
    package = tmp_path / "pdomain_source_data"
    package.mkdir()
    _ = (package / "__init__.py").write_text("")
    _ = (package / "pgdp_review_cli.py").write_text(
        """import json, sys
req = json.load(sys.stdin)
all_keys = [f"{i:04d}.png" for i in range(250)]
if req["command"] == "pages":
    offset = req["offset"]
    limit = req["limit"]
    chunk = all_keys[offset : offset + limit]
    next_offset = offset + len(chunk) if offset + len(chunk) < len(all_keys) else None
    print(json.dumps({
        "ok": True,
        "result": {
            "project_id": req["project_id"],
            "title": "Whole Book",
            "pages": [{"page_key": k, "available_rounds": ["F2", "P3"]} for k in chunk],
            "offset": offset,
            "limit": limit,
            "next_offset": next_offset,
            "page_count": len(all_keys),
            "warnings": [],
        },
    }))
elif req["command"] == "prepare":
    print(json.dumps({
        "ok": True,
        "result": {
            "project_id": req["project_id"],
            "book_path": "/tmp/whole-book",
            "manifest_path": "/tmp/whole-book/book-labeling-manifest.json",
            "page_keys": req["page_keys"],
            "alignment_summaries": [],
            "warnings": [],
        },
    }))
"""
    )
    monkeypatch.setenv("PYTHONPATH", str(tmp_path))
    bridge = SourceDataBridge(python=Path(sys.executable), corpus_root=tmp_path, output_root=tmp_path)
    broker = JobEventBroker()
    runner = JobRunner(broker, context={"source_data": bridge})
    job_id = runner.submit_idempotent(
        "prepare_pgdp",
        request_id="prep-all",
        project_id="book-all",
        payload={"project_id": "book-all", "all_pages": True},
    )
    background = asyncio.create_task(runner.run_forever())
    try:
        job = await _wait_job_terminal(broker, runner, job_id, timeout=5.0)
        assert job.status == JobStatus.COMPLETE, job.error_message
        assert len(job.result["page_keys"]) == 250
        assert job.result["page_keys"][0] == "0000.png"
        assert job.result["page_keys"][-1] == "0249.png"
    finally:
        await runner.stop()
        await background


async def test_prepare_job_all_pages_rejects_stalled_pagination(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """REQ-5: stalled next_offset fails cleanly with source_protocol_error."""
    package = tmp_path / "pdomain_source_data"
    package.mkdir()
    _ = (package / "__init__.py").write_text("")
    _ = (package / "pgdp_review_cli.py").write_text(
        """import json, sys
req = json.load(sys.stdin)
print(json.dumps({
    "ok": True,
    "result": {
        "pages": [{"page_key": "0001.png"}],
        "next_offset": req["offset"],
    },
}))
"""
    )
    monkeypatch.setenv("PYTHONPATH", str(tmp_path))
    bridge = SourceDataBridge(python=Path(sys.executable), corpus_root=tmp_path, output_root=tmp_path)
    broker = JobEventBroker()
    runner = JobRunner(broker, context={"source_data": bridge})
    job_id = runner.submit_idempotent(
        "prepare_pgdp",
        request_id="prep-stall",
        project_id="book-stall",
        payload={"project_id": "book-stall", "all_pages": True},
    )
    background = asyncio.create_task(runner.run_forever())
    try:
        job = await _wait_job_terminal(broker, runner, job_id, timeout=5.0)
        assert job.status == JobStatus.ERROR
        result = to_public_job(job).result
        assert result is not None
        assert result["source_error"]["error"] == "source_protocol_error"
    finally:
        await runner.stop()
        await background


async def test_prepare_job_all_pages_rejects_empty_batch_with_advancing_offset(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """REQ-5: empty pages batch with next_offset > offset terminates with source_protocol_error."""
    package = tmp_path / "pdomain_source_data"
    package.mkdir()
    _ = (package / "__init__.py").write_text("")
    _ = (package / "pgdp_review_cli.py").write_text(
        """import json, sys
req = json.load(sys.stdin)
print(json.dumps({
    "ok": True,
    "result": {
        "pages": [],
        "next_offset": req["offset"] + 100,
    },
}))
"""
    )
    monkeypatch.setenv("PYTHONPATH", str(tmp_path))
    bridge = SourceDataBridge(python=Path(sys.executable), corpus_root=tmp_path, output_root=tmp_path)
    broker = JobEventBroker()
    runner = JobRunner(broker, context={"source_data": bridge})
    job_id = runner.submit_idempotent(
        "prepare_pgdp",
        request_id="prep-empty-batch",
        project_id="book-empty-batch",
        payload={"project_id": "book-empty-batch", "all_pages": True},
    )
    background = asyncio.create_task(runner.run_forever())
    try:
        job = await _wait_job_terminal(broker, runner, job_id, timeout=5.0)
        assert job.status == JobStatus.ERROR
        result = to_public_job(job).result
        assert result is not None
        assert result["source_error"]["error"] == "source_protocol_error"
    finally:
        await runner.stop()
        await background
