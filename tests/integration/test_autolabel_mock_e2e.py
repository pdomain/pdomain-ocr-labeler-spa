"""Mock-E2E integration test driving ``control_cli`` and ``mcp_server`` against FastAPI."""

from __future__ import annotations

from datetime import timedelta
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient
from mcp.shared.memory import create_connected_server_and_client_session
from pdomain_book_contracts.annotation import PageKind
from PIL import Image

from pdomain_ocr_labeler_spa.adapters.vision_llm.protocol import (
    AdapterHealth,
    NormalizedBBox,
    VisionLabelRequest,
    VisionLabelResponse,
    VisionPageKindCandidate,
    VisionWordCandidate,
)
from pdomain_ocr_labeler_spa.bootstrap import build_app
from pdomain_ocr_labeler_spa.control_cli import ControlClient, parse_options
from pdomain_ocr_labeler_spa.core.label_provenance import LabelProvenanceLog
from pdomain_ocr_labeler_spa.core.models import Project
from pdomain_ocr_labeler_spa.mcp_server import build_server
from pdomain_ocr_labeler_spa.settings import Settings


class _FakeVisionRunner:
    def __init__(self, model_id: str, *, disagree_pages: set[int] | None = None) -> None:
        self._model_id = model_id
        self._disagree_pages = disagree_pages or set()

    @property
    def model_id(self) -> str:
        return self._model_id

    async def label_page(self, request: VisionLabelRequest) -> VisionLabelResponse:
        disagree = request.page_idx in self._disagree_pages
        text = "Different" if disagree else f"Word{request.page_idx}"
        kind = PageKind.CHAPTER_OPENING if disagree else PageKind.BODY
        return VisionLabelResponse(
            model_id=self._model_id,
            page_idx=request.page_idx,
            words=(
                VisionWordCandidate(
                    text=text,
                    bbox=NormalizedBBox(0.1, 0.2, 0.4, 0.25),
                    confidence=0.95,
                ),
            ),
            page_kind=VisionPageKindCandidate(kind=kind, confidence=0.94),
        )

    async def health_check(self) -> AdapterHealth:
        return AdapterHealth(model_id=self._model_id, healthy=True, detail="ok")


def _make_app(tmp_path: Path) -> tuple[TestClient, Path]:
    project_dir = tmp_path / "book"
    project_dir.mkdir(parents=True, exist_ok=True)
    image_paths: list[Path] = []
    for idx in range(2):
        img = project_dir / f"page_{idx:03d}.png"
        Image.new("RGB", (160, 220), color=(255, 255, 255)).save(img)
        image_paths.append(img)

    settings = Settings(
        data_root=tmp_path / "data",
        cache_root=tmp_path / "cache",
        config_root=tmp_path / "config",
        mode="api_only",
    )
    app = build_app(settings)
    app.state.project_state.set_loaded_project(
        Project(
            project_id="book-e2e",
            project_root=project_dir,
            image_paths=image_paths,
            ground_truth_map={},
            total_pages=len(image_paths),
        )
    )
    app.state.job_runner.context["autolabel_runners"] = [
        _FakeVisionRunner("ollama:model-a"),
        _FakeVisionRunner("ollama:model-b", disagree_pages={1}),
    ]
    return TestClient(app), project_dir


@pytest.mark.asyncio
async def test_cli_and_mcp_autolabel_mock_e2e(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    client, project_dir = _make_app(tmp_path)

    with client:
        # 1. Drive via control_cli: submit job and wait for completion
        cli = ControlClient(client)
        run_result = cli.execute(
            parse_options(
                [
                    "autolabel",
                    "run",
                    "book-e2e",
                    "--json",
                    '{"models":["ollama:model-a","ollama:model-b"],"auto_apply":false,"run_id":"e2e-run-1"}',
                    "--wait",
                ]
            )
        )
        assert isinstance(run_result, dict)
        assert run_result["status"] == "complete"

        # 2. Inspect proposals and disagreements via control_cli
        proposals = cli.execute(
            parse_options(["autolabel", "proposals", "book-e2e", "--run-id", "e2e-run-1"])
        )
        assert isinstance(proposals, dict)
        assert proposals["total"] == 2

        disagreements = cli.execute(
            parse_options(["autolabel", "disagreements", "book-e2e", "--run-id", "e2e-run-1"])
        )
        assert isinstance(disagreements, dict)
        assert disagreements["total"] >= 1

        # 3. Drive via mcp_server: list tools, inspect proposals, and apply page 0 under llm_silver
        def _connect(*, base_url: str, timeout: float) -> httpx.Client:
            del base_url, timeout

            class _BorrowedClient:
                def __enter__(self) -> TestClient:
                    return client

                def __exit__(self, *args: object) -> None:
                    return None

            return _BorrowedClient()  # type: ignore[return-value]

        monkeypatch.setattr("pdomain_ocr_labeler_spa.mcp_server.httpx.Client", _connect)
        server = build_server(base_url="http://testserver", actor="mcp-e2e-agent")
        async with create_connected_server_and_client_session(server, timedelta(seconds=10)) as session:
            tools = {tool.name: tool for tool in (await session.list_tools()).tools}
            assert {
                "autolabel_run",
                "autolabel_proposals",
                "autolabel_disagreements",
                "autolabel_apply",
            } <= tools.keys()

            mcp_props = await session.call_tool(
                "autolabel_proposals",
                {"project_id": "book-e2e", "run_id": "e2e-run-1", "page_idx": 0},
            )
            assert not mcp_props.isError
            assert isinstance(mcp_props.structuredContent, dict)
            assert mcp_props.structuredContent["total"] == 1
            proposal_id = mcp_props.structuredContent["proposals"][0]["proposal_id"]

            mcp_apply = await session.call_tool(
                "autolabel_apply",
                {"project_id": "book-e2e", "proposal_id": proposal_id},
            )
            assert not mcp_apply.isError
            assert isinstance(mcp_apply.structuredContent, dict)
            assert mcp_apply.structuredContent["status"] == "auto_applied"
            assert mcp_apply.structuredContent["provenance_tier"] == "llm_silver"

        # 4. Verify llm_silver provenance persisted on disk
        prov = LabelProvenanceLog(project_dir).page_state(0)
        assert prov.provenance_tier == "llm_silver"
