from __future__ import annotations

from typing import TYPE_CHECKING

import httpx
import pytest

from pdomain_ocr_labeler_spa.control_cli import (
    ControlClient,
    ControlError,
    ImageResult,
    build_request,
    parse_options,
)

if TYPE_CHECKING:
    from pathlib import Path


def test_route_mapping_and_preparation_key() -> None:
    options = parse_options(["prepare", "project", "--page", "008.png", "--request-id", "r1"])
    request = build_request(options)
    assert request.method == "POST"
    assert request.path == "/api/pgdp/prepare"
    assert request.body == {"project_id": "project", "page_keys": ["008.png"], "request_id": "r1"}
    view = build_request(
        parse_options(
            [
                "view",
                "--viewer-id",
                "v",
                "--project",
                "p",
                "--page-index",
                "1",
                "--panel",
                "source_alignment",
                "--alignment-id",
                "a",
                "--alignment-group-id",
                "g",
            ]
        )
    )
    assert isinstance(view.body, dict)
    selection = view.body["selection"]
    assert isinstance(selection, dict) and selection["alignment_group_id"] == "g"


def test_job_errors_and_no_unsafe_post_retry() -> None:
    calls: list[str] = []

    def handle(request: httpx.Request) -> httpx.Response:
        calls.append(request.method)
        if request.method == "POST":
            raise httpx.ReadTimeout("uncertain response")
        return httpx.Response(200, json={"id": "j", "status": "error", "error_message": "failed"})

    with httpx.Client(base_url="http://test", transport=httpx.MockTransport(handle)) as http:
        client = ControlClient(http)
        with pytest.raises(ControlError, match="failed"):
            _ = client.wait_job("j", timeout=1)
        with pytest.raises(ControlError, match="uncertain"):
            _ = client.request("POST", "/api/pgdp/prepare", {})
    assert calls == ["GET", "POST"]


def test_job_wait_timeout_is_bounded() -> None:
    with (
        httpx.Client(
            base_url="http://test",
            transport=httpx.MockTransport(
                lambda _: httpx.Response(200, json={"id": "j", "status": "running"})
            ),
        ) as http,
        pytest.raises(ControlError, match="timed out"),
    ):
        _ = ControlClient(http).wait_job("j", timeout=0.01)


def test_invalid_cli_arguments_are_structured(capsys: pytest.CaptureFixture[str]) -> None:
    from pdomain_ocr_labeler_spa.control_cli import main

    assert main(["unknown-command"]) == 1
    assert "invalid_arguments" in capsys.readouterr().out


def test_page_wait_follows_authoritative_load_job() -> None:
    calls: list[str] = []

    def handle(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.path)
        if request.url.path == "/api/jobs/j":
            return httpx.Response(200, json={"id": "j", "status": "complete"})
        if len(calls) == 1:
            return httpx.Response(200, json={"page_load_job_id": "j", "generation": 0})
        return httpx.Response(200, json={"page_load_job_id": None, "generation": 1})

    with httpx.Client(base_url="http://test", transport=httpx.MockTransport(handle)) as http:
        result = ControlClient(http).execute(parse_options(["page", "p", "0", "--wait"]))
    assert isinstance(result, dict) and result["generation"] == 1
    assert calls == ["/api/projects/p/pages/0", "/api/jobs/j", "/api/projects/p/pages/0"]


def test_group_cli_uses_canonical_result_and_decision_fields() -> None:
    request = build_request(
        parse_options(
            ["review-group", "p", "0", "g", "--result-id", "a", "--decision", "pending", "--generation", "2"]
        )
    )
    assert request.body == {"result_id": "a", "expected_generation": 2, "decision": "pending"}


def test_default_catalog_omits_empty_query() -> None:
    request = build_request(parse_options(["catalog"]))
    assert request.params == {"limit": 25, "offset": 0}
    filtered = build_request(parse_options(["catalog", "--query", "Poems"]))
    assert filtered.params is not None
    assert filtered.params["query"] == "Poems"


@pytest.mark.parametrize(
    ("command", "method", "suffix"),
    [
        ("review-queue p", "GET", "/p/review-queue"),
        ("page-kinds p", "GET", "/p/page-kinds"),
        ("propose-page-kinds p", "POST", "/p/propose-page-kinds"),
        ("page-kinds-confirm p", "POST", "/p/page-kinds/confirm"),
        ("page-kind p 1", "POST", "/p/pages/1/page-kind"),
        ("source-text p 1", "GET", "/p/pages/1/source-text"),
        ("gt p 1 2 3", "POST", "/p/pages/1/words/2/3/gt"),
        ("gt-batch p 1", "POST", "/p/pages/1/words/gt-batch"),
        ("validate p 1 2 3", "POST", "/p/pages/1/words/2/3/validated"),
        ("validate-batch p 1", "POST", "/p/pages/1/words/validate-batch"),
        ("glyph p 1 2 3", "POST", "/p/pages/1/words/2/3/glyph-annotations"),
        ("glyph-bulk p 1", "POST", "/p/pages/1/glyph-bulk-mark"),
        ("typography-review p 1", "GET", "/p/pages/1/typography/review"),
        ("typography-worklist p 1", "GET", "/p/pages/1/typography/worklist"),
        ("typography-text-head p 1 id", "GET", "/p/pages/1/typography/words/id/text-validation"),
        ("typography-text-validate p 1 id", "POST", "/p/pages/1/typography/words/id/text-validation"),
        ("typography-batch p 1", "POST", "/p/pages/1/typography/corrections-batch"),
        ("ocr-all p", "POST", "/p/ocr-all"),
        ("save-all p", "POST", "/p/save-all"),
        ("exports p", "GET", "/p/exports"),
        ("image p 1", "GET", "/p/pages/1/image"),
        ("crop p 1", "GET", "/p/pages/1/crop"),
        ("autolabel-run p", "POST", "/p/autolabel/run"),
        ("autolabel run p", "POST", "/p/autolabel/run"),
        ("autolabel proposals p", "GET", "/p/autolabel/proposals"),
        ("autolabel disagreements p", "GET", "/p/autolabel/disagreements"),
        ("autolabel apply p prop-1", "POST", "/p/autolabel/proposals/prop-1/apply"),
    ],
)
def test_workflow_route_mapping(command: str, method: str, suffix: str) -> None:
    request = build_request(parse_options(command.split()))
    assert (request.method, request.path) == (method, "/api/projects" + suffix)


def test_whole_book_prepare_and_taxonomy_routes() -> None:
    request = build_request(parse_options(["prepare", "p", "--request-id", "r", "--all-pages"]))
    assert request.body == {"project_id": "p", "request_id": "r", "page_keys": [], "all_pages": True}
    with pytest.raises(ControlError, match="either"):
        _ = build_request(parse_options(["prepare", "p", "--request-id", "r", "--all-pages", "--page", "1"]))
    assert build_request(parse_options(["typography-contract"])).path == "/api/typography/contract"


def test_control_sends_provenance_and_json_file(tmp_path: Path) -> None:
    payload = tmp_path / "annotations.json"
    _ = payload.write_text('{"annotations":{}}', encoding="utf-8")
    options = parse_options(
        [
            "glyph",
            "p",
            "1",
            "2",
            "3",
            "--json-file",
            str(payload),
            "--provenance-tier",
            "llm_silver",
            "--actor",
            "fixture",
        ]
    )

    def respond(request: httpx.Request) -> httpx.Response:
        assert request.headers["X-Provenance-Tier"] == "llm_silver"
        assert request.headers["X-Label-Actor"] == "fixture"
        assert request.content == b'{"annotations":{}}'
        return httpx.Response(200, json={"ok": True})

    with httpx.Client(base_url="http://test", transport=httpx.MockTransport(respond)) as http:
        assert ControlClient(http).execute(options) == {"ok": True}


def test_crop_returns_bytes_and_metadata(tmp_path: Path) -> None:
    options = parse_options(["crop", "p", "1", "--word-id", "id", "--image-format", "png", "--padding", "5"])

    def respond(request: httpx.Request) -> httpx.Response:
        assert dict(request.url.params) == {"word_id": "id", "padding": "5", "format": "png"}
        return httpx.Response(
            200,
            content=b"crop",
            headers={"Content-Type": "image/png", "X-Crop-Box": "1,2,9,14", "X-Image-Size": "8,12"},
        )

    with httpx.Client(base_url="http://test", transport=httpx.MockTransport(respond)) as http:
        result = ControlClient(http).execute(options)
    assert isinstance(result, ImageResult)
    assert result.json_output(None) == {
        "data": "Y3JvcA==",
        "mime_type": "image/png",
        "crop_box": "1,2,9,14",
        "image_size": "8,12",
    }
    output = tmp_path / "word.png"
    assert result.json_output(output)["path"] == str(output)
    assert output.read_bytes() == b"crop"
