"""Prepare selected real corpus pages through the configured JSON bridge."""

from __future__ import annotations

from typing import TYPE_CHECKING

from pydantic import BaseModel, JsonValue, TypeAdapter, ValidationError

from ....adapters.source_data import SourceDataBridge, SourceDataError

if TYPE_CHECKING:
    from collections.abc import Callable

    from ..runner import Job, JobRunner

_CATALOG_PAGE_LIMIT = 100
_MAX_PREPARE_PAGE_KEYS = 10_000
_MAX_CATALOG_BATCHES = (_MAX_PREPARE_PAGE_KEYS // _CATALOG_PAGE_LIMIT) + 10


class _CatalogPageEntry(BaseModel):
    page_key: str


class _CatalogPageBatch(BaseModel):
    pages: list[_CatalogPageEntry]
    next_offset: int | None = None


class PreparationResult(BaseModel):
    project_id: str
    book_path: str
    manifest_path: str
    page_keys: list[str]
    alignment_summaries: list[dict[str, JsonValue]]
    warnings: list[str]


async def _collect_all_page_keys(
    bridge: SourceDataBridge,
    project_id: str,
    *,
    cancelled: Callable[[], bool],
) -> list[str]:
    """Paginate the PGDP page catalog until every page key is collected."""
    offset = 0
    keys: list[str] = []
    for _ in range(_MAX_CATALOG_BATCHES):
        if cancelled():
            raise SourceDataError("source preparation cancelled", code="source_cancelled", status=409)
        raw = await bridge.call(
            {"command": "pages", "project_id": project_id, "limit": _CATALOG_PAGE_LIMIT, "offset": offset},
            cancelled=cancelled,
        )
        try:
            batch = _CatalogPageBatch.model_validate(raw)
        except ValidationError as exc:
            raise SourceDataError(
                "Invalid page catalog response", code="source_invalid_response", status=502
            ) from exc
        keys.extend(entry.page_key for entry in batch.pages)
        if len(keys) > _MAX_PREPARE_PAGE_KEYS:
            raise SourceDataError(
                f"project exceeds maximum {_MAX_PREPARE_PAGE_KEYS} pages for preparation",
                code="too_many_pages",
                status=422,
            )
        if batch.next_offset is None:
            break
        if not batch.pages:
            raise SourceDataError(
                "page catalog pagination returned an empty batch",
                code="source_protocol_error",
                status=502,
            )
        if batch.next_offset <= offset:
            raise SourceDataError(
                "page catalog pagination did not advance", code="source_protocol_error", status=502
            )
        offset = batch.next_offset
    else:
        raise SourceDataError(
            "page catalog pagination exceeded maximum batch limit",
            code="source_protocol_error",
            status=502,
        )
    if not keys:
        raise SourceDataError("PGDP project has no pages to prepare", code="empty_project", status=422)
    return keys


async def handle_prepare_pgdp(runner: JobRunner, job: Job) -> None:
    bridge: object = runner.context.get("source_data")
    if not isinstance(bridge, SourceDataBridge):
        raise RuntimeError("source_data bridge is not configured")
    project_id: object = job.payload.get("project_id")
    if not isinstance(project_id, str):
        raise ValueError("invalid preparation job payload")
    all_pages = job.payload.get("all_pages") is True
    keys: list[str] = (
        [] if all_pages else TypeAdapter[list[str]](list[str]).validate_python(job.payload.get("page_keys"))
    )
    if runner.is_cancelled(job.job_id):
        return
    try:
        if all_pages:
            await runner.update_progress(
                job.job_id, current=0, total=1, message="Enumerating PGDP pages for whole-book preparation"
            )
            keys = await _collect_all_page_keys(
                bridge, project_id, cancelled=lambda: runner.is_cancelled(job.job_id)
            )
        if runner.is_cancelled(job.job_id):
            return
        await runner.update_progress(
            job.job_id, current=0, total=1, message=f"Preparing {len(keys)} PGDP page(s)"
        )
        result = await bridge.call(
            {"command": "prepare", "project_id": project_id, "page_keys": keys},
            cancelled=lambda: runner.is_cancelled(job.job_id),
        )
    except SourceDataError as exc:
        if not runner.is_cancelled(job.job_id):
            await runner.update_progress(
                job.job_id,
                current=0,
                total=1,
                result={"source_error": {"error": exc.code, "message": str(exc), "details": exc.details}},
            )
        raise
    prepared = PreparationResult.model_validate(result)
    if runner.is_cancelled(job.job_id):
        return
    await runner.update_progress(
        job.job_id, current=1, total=1, message="PGDP book prepared", result=prepared.model_dump(mode="json")
    )
