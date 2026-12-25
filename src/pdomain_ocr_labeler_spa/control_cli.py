"""JSON HTTP control client. Mutating requests are sent exactly once."""

from __future__ import annotations

import argparse
import base64
import json
import string
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Literal, Never, final, override
from urllib.parse import quote

import httpx
from pydantic import BaseModel, Field, JsonValue, TypeAdapter, ValidationError

if TYPE_CHECKING:
    from collections.abc import Sequence

_JSON = TypeAdapter[JsonValue](JsonValue)
DEFAULT_BASE_URL = "http://127.0.0.1:12080"
_IMAGE_COMMANDS = frozenset({"image", "crop"})


@dataclass(frozen=True)
class WorkflowRoute:
    method: str
    path: str
    description: str

    def parameters(self) -> tuple[str, ...]:
        return tuple(name for _, name, _, _ in string.Formatter().parse(self.path) if name is not None)


_PROJECT = "/api/projects/{project_id}"
_PAGE = _PROJECT + "/pages/{page_index}"
_WORD = _PAGE + "/words/{line_index}/{word_index}"
_TEXT = _PAGE + "/typography/words/{word_id}/text-validation"
WORKFLOW_ROUTES = {
    "review-queue": WorkflowRoute("GET", _PROJECT + "/review-queue", "Read book review progress."),
    "page-kinds": WorkflowRoute("GET", _PROJECT + "/page-kinds", "List proposed and confirmed page kinds."),
    "propose-page-kinds": WorkflowRoute(
        "POST", _PROJECT + "/propose-page-kinds", "Start page-kind proposals."
    ),
    "page-kinds-confirm": WorkflowRoute(
        "POST", _PROJECT + "/page-kinds/confirm", "Confirm page kinds in bulk."
    ),
    "page-kind": WorkflowRoute("POST", _PAGE + "/page-kind", "Confirm a page kind."),
    "source-text": WorkflowRoute("GET", _PAGE + "/source-text", "Read verified PGDP source text."),
    "gt": WorkflowRoute("POST", _WORD + "/gt", "Set one word's ground truth."),
    "gt-batch": WorkflowRoute("POST", _PAGE + "/words/gt-batch", "Apply batch ground truth and validation."),
    "validate": WorkflowRoute("POST", _WORD + "/validated", "Set a word's validation state."),
    "validate-batch": WorkflowRoute(
        "POST", _PAGE + "/words/validate-batch", "Set validation for selected words."
    ),
    "glyph": WorkflowRoute("POST", _WORD + "/glyph-annotations", "Review a word's glyph annotations."),
    "glyph-bulk": WorkflowRoute(
        "POST", _PAGE + "/glyph-bulk-mark", "Preview or apply a page-wide glyph recipe."
    ),
    "typography-contract": WorkflowRoute(
        "GET", "/api/typography/contract", "Read the inline typography taxonomy."
    ),
    "typography-review": WorkflowRoute(
        "GET", _PAGE + "/typography/review", "Read page typography completeness."
    ),
    "typography-worklist": WorkflowRoute(
        "GET", _PAGE + "/typography/worklist", "Read the imported typography worklist."
    ),
    "typography-text-head": WorkflowRoute("GET", _TEXT, "Read the imported word's text-validation head."),
    "typography-text-validate": WorkflowRoute(
        "POST", _TEXT, "Set imported text validation with its current head."
    ),
    "typography-batch": WorkflowRoute(
        "POST", _PAGE + "/typography/corrections-batch", "Submit inline typography reviews."
    ),
    "ocr-all": WorkflowRoute("POST", _PROJECT + "/ocr-all", "Run OCR across selected or all pages."),
    "save-all": WorkflowRoute("POST", _PROJECT + "/save-all", "Persist all loaded pages."),
    "exports": WorkflowRoute("GET", _PROJECT + "/exports", "Read published exports."),
    "image": WorkflowRoute("GET", _PAGE + "/image", "Inspect the page image."),
    "crop": WorkflowRoute("GET", _PAGE + "/crop", "Inspect a word, line, region or pixel crop."),
    "autolabel-run": WorkflowRoute(
        "POST", _PROJECT + "/autolabel/run", "Queue a multi-model consensus auto-labeling job."
    ),
    "autolabel-proposals": WorkflowRoute(
        "GET", _PROJECT + "/autolabel/proposals", "List auto-label proposals."
    ),
    "autolabel-disagreements": WorkflowRoute(
        "GET", _PROJECT + "/autolabel/disagreements", "List unresolved auto-label disagreements."
    ),
    "autolabel-apply": WorkflowRoute(
        "POST",
        _PROJECT + "/autolabel/proposals/{proposal_id}/apply",
        "Apply a reviewed auto-label proposal.",
    ),
}

_COMMANDS = (
    "state",
    "catalog",
    "catalog-pages",
    "prepare",
    "load",
    "page",
    "ocr",
    "align",
    "inspect",
    "review-group",
    "view",
    "view-state",
    "propose",
    "proposals",
    "region-review",
    "region-edit",
    "save",
    "reload",
    "export",
    "job",
    "job-wait",
    "cancel",
    "request",
    *WORKFLOW_ROUTES,
)


@final
class ControlError(RuntimeError):
    def __init__(self, message: str, *, error: str = "client_error", details: JsonValue = None) -> None:
        super().__init__(message)
        self.error = error
        self.details = details

    def envelope(self) -> dict[str, JsonValue]:
        return {"error": self.error, "message": str(self), "details": self.details}


class Options(BaseModel):
    command: str
    arguments: list[str] = Field(default_factory=list)
    base_url: str = DEFAULT_BASE_URL
    timeout: float = Field(default=30, gt=0, le=3600)
    wait: bool = False
    wait_ack: bool = False
    query: str = ""
    limit: int = Field(default=25, ge=1, le=100)
    offset: int = Field(default=0, ge=0)
    page: list[str] = Field(default_factory=list)
    page_index: int = Field(default=0, ge=0)
    request_id: str | None = None
    generation: int | None = Field(default=None, ge=0)
    engine: str | None = None
    force: bool = False
    use_edited_image: bool = False
    viewer_id: str | None = None
    project: str | None = None
    panel: str = "selection"
    word_id: list[str] = Field(default_factory=list)
    region_id: str | None = None
    proposal_id: str | None = None
    alignment_id: str | None = None
    alignment_group_id: str | None = None
    disposition: str | None = None
    regions_only: bool = False
    json_body: str | None = None
    json_file: Path | None = None
    body: dict[str, JsonValue] | None = None
    all_pages: bool = False
    actor: str | None = None
    provenance_tier: Literal["human_gold", "llm_silver", "mixed"] | None = None
    eval_role: Literal["train", "validation", "test"] | None = None
    line_index: int | None = Field(default=None, ge=0)
    word_index: int | None = Field(default=None, ge=0)
    bbox: str | None = None
    padding: int | None = Field(default=None, ge=0, le=500)
    width: int | None = Field(default=None, ge=1, le=8000)
    image_format: Literal["jpeg", "png"] | None = None
    output: Path | None = None
    run_id: str | None = None
    status: str | None = None
    page_idx: int | None = Field(default=None, ge=0)

    def provenance_headers(self) -> dict[str, str]:
        return {
            key: value
            for key, value in (
                ("X-Label-Actor", self.actor),
                ("X-Provenance-Tier", self.provenance_tier),
                ("X-Eval-Role", self.eval_role),
            )
            if value is not None
        }


class JSONArgumentParser(argparse.ArgumentParser):
    @override
    def error(self, message: str) -> Never:
        raise ControlError(message, error="invalid_arguments")


@dataclass(frozen=True)
class RequestSpec:
    method: str
    path: str
    body: JsonValue = None
    params: dict[str, str | int] | None = None


@dataclass(frozen=True)
class ImageResult:
    content: bytes
    mime_type: str
    crop_box: str | None
    image_size: str | None

    def json_output(self, output: Path | None) -> dict[str, JsonValue]:
        result: dict[str, JsonValue] = {
            "mime_type": self.mime_type,
            "crop_box": self.crop_box,
            "image_size": self.image_size,
        }
        if output is None:
            result["data"] = base64.b64encode(self.content).decode("ascii")
        else:
            _ = output.write_bytes(self.content)
            result["path"] = str(output)
        return result


def _normalize_autolabel_argv(argv: Sequence[str]) -> list[str]:
    args = list(argv)
    for idx, arg in enumerate(args):
        if arg.startswith("-"):
            continue
        if arg == "autolabel" and idx + 1 < len(args):
            sub = args[idx + 1]
            if sub in {"run", "proposals", "disagreements", "apply"}:
                args[idx : idx + 2] = [f"autolabel-{sub}"]
        break
    return args


def parse_options(argv: Sequence[str] | None = None) -> Options:
    normalized_argv = _normalize_autolabel_argv(sys.argv[1:] if argv is None else argv)
    parser = JSONArgumentParser(prog="pdomain-ocr-labeler-control")
    _ = parser.add_argument("--base-url", default=argparse.SUPPRESS)
    _ = parser.add_argument("--timeout", type=float, default=argparse.SUPPRESS)
    subparsers = parser.add_subparsers(dest="command", required=True)
    for name in _COMMANDS:
        route = WORKFLOW_ROUTES.get(name)
        description = route.description if route is not None else None
        sub = subparsers.add_parser(name, help=description, description=description)
        _ = sub.add_argument("arguments", nargs="*")
        _ = sub.add_argument("--base-url", default=argparse.SUPPRESS)
        _ = sub.add_argument("--timeout", type=float, default=argparse.SUPPRESS)
        for flag in ("wait", "wait-ack", "force", "use-edited-image", "regions-only", "all-pages"):
            _ = sub.add_argument("--" + flag, action="store_true")
        for flag in (
            "query",
            "request-id",
            "engine",
            "viewer-id",
            "project",
            "panel",
            "region-id",
            "proposal-id",
            "alignment-id",
            "alignment-group-id",
            "disposition",
            "actor",
            "bbox",
            "run-id",
            "status",
        ):
            _ = sub.add_argument("--" + flag, default=argparse.SUPPRESS)
        for flag in (
            "limit",
            "offset",
            "page-index",
            "generation",
            "line-index",
            "word-index",
            "padding",
            "width",
            "page-idx",
        ):
            _ = sub.add_argument("--" + flag, type=int, default=argparse.SUPPRESS)
        _ = sub.add_argument("--result-id", dest="alignment_id", default=argparse.SUPPRESS)
        _ = sub.add_argument("--decision", dest="disposition", default=argparse.SUPPRESS)
        _ = sub.add_argument("--page", action="append", default=[])
        _ = sub.add_argument("--word-id", action="append", default=[])
        _ = sub.add_argument("--provenance-tier", choices=("human_gold", "llm_silver", "mixed"))
        _ = sub.add_argument("--eval-role", choices=("train", "validation", "test"))
        _ = sub.add_argument("--image-format", choices=("jpeg", "png"))
        _ = sub.add_argument("--output", type=Path)
        payload = sub.add_mutually_exclusive_group()
        _ = payload.add_argument("--json", dest="json_body")
        _ = payload.add_argument("--json-file", type=Path)
    options = Options.model_validate(vars(parser.parse_args(normalized_argv)))
    if options.output is not None and options.command not in _IMAGE_COMMANDS:
        raise ControlError("--output applies to image and crop", error="invalid_arguments")
    return options


def _argument(options: Options, index: int) -> str:
    if index >= len(options.arguments):
        raise ControlError(
            f"{options.command} requires positional argument {index + 1}", error="invalid_arguments"
        )
    return options.arguments[index]


def _read_body(options: Options) -> dict[str, JsonValue] | None:
    raw = options.json_file.read_bytes() if options.json_file is not None else options.json_body
    if raw is None:
        return options.body
    parsed = _JSON.validate_json(raw)
    if not isinstance(parsed, dict):
        raise ControlError("JSON body must be an object", error="invalid_arguments")
    return parsed


def _image_params(options: Options) -> dict[str, str | int]:
    params: dict[str, str | int] = {}
    if options.width is not None:
        params["w"] = options.width
    if options.command == "crop":
        if len(options.word_id) > 1:
            raise ControlError("crop accepts one --word-id", error="invalid_arguments")
        crop_fields = (
            ("word_id", options.word_id[0] if options.word_id else None),
            ("region_id", options.region_id),
            ("line_index", options.line_index),
            ("word_index", options.word_index),
            ("bbox", options.bbox),
            ("padding", options.padding),
            ("format", options.image_format),
        )
        params.update({key: value for key, value in crop_fields if value is not None})
    return params


def _autolabel_query_params(options: Options) -> dict[str, str | int] | None:
    params: dict[str, str | int] = {}
    if options.page_idx is not None:
        params["page_idx"] = options.page_idx
    if options.run_id is not None:
        params["run_id"] = options.run_id
    if options.command == "autolabel-proposals" and options.status is not None:
        params["status"] = options.status
    return params or None


def _workflow_request(
    options: Options, route: WorkflowRoute, body: dict[str, JsonValue] | None
) -> RequestSpec:
    parameters = route.parameters()
    if len(options.arguments) != len(parameters):
        raise ControlError(
            f"{options.command} expects {' '.join(parameters) or 'no positional arguments'}",
            error="invalid_arguments",
        )
    segments: dict[str, str] = {}
    for name, value in zip(parameters, options.arguments, strict=True):
        if name.endswith("_index") and (not value.isascii() or not value.isdecimal()):
            raise ControlError(f"{name} must be a nonnegative integer", error="invalid_arguments")
        segments[name] = _path_segment(value)
    if options.command == "ocr-all":
        settings: dict[str, JsonValue] = {}
        if options.force:
            settings["force"] = True
        if options.engine is not None:
            settings["engine"] = options.engine
        body = {**settings, **(body or {})}
    params: dict[str, str | int] | None = None
    if options.command in _IMAGE_COMMANDS:
        params = _image_params(options)
    elif options.command in {"autolabel-proposals", "autolabel-disagreements"}:
        params = _autolabel_query_params(options)
    return RequestSpec(
        route.method,
        route.path.format(**segments),
        body,
        params,
    )


def _path_segment(value: str) -> str:
    if value in {"", ".", ".."}:
        raise ControlError("invalid empty or relative path segment", error="invalid_arguments")
    return quote(value, safe="")


def build_request(options: Options) -> RequestSpec:
    command = options.command
    body = _read_body(options)
    route = WORKFLOW_ROUTES.get(command)
    if route is not None:
        return _workflow_request(options, route, body)
    if command == "state":
        return RequestSpec("GET", "/api/automation/state")
    if command == "catalog":
        params: dict[str, str | int] = {"limit": options.limit, "offset": options.offset}
        if options.query:
            params["query"] = options.query
        return RequestSpec(
            "GET",
            "/api/pgdp/projects",
            params=params,
        )
    if command == "catalog-pages":
        return RequestSpec(
            "GET",
            f"/api/pgdp/projects/{_path_segment(_argument(options, 0))}/pages",
            params={"limit": options.limit, "offset": options.offset},
        )
    if command == "prepare":
        if not options.request_id or options.all_pages == bool(options.page):
            raise ControlError(
                "prepare requires --request-id and either --all-pages or at least one --page",
                error="invalid_arguments",
            )
        return RequestSpec(
            "POST",
            "/api/pgdp/prepare",
            _JSON.validate_python(
                {
                    "project_id": _argument(options, 0),
                    "page_keys": options.page,
                    "request_id": options.request_id,
                    **({"all_pages": True} if options.all_pages else {}),
                }
            ),
        )
    if command == "load":
        return RequestSpec(
            "POST",
            "/api/projects/load",
            {"project_root": _argument(options, 0), "initial_page_index": options.page_index},
        )
    if command in {"view", "view-state"}:
        if not options.viewer_id:
            raise ControlError("view requires --viewer-id", error="invalid_arguments")
        if command == "view-state":
            return RequestSpec("GET", "/api/automation/view", params={"viewer_id": options.viewer_id})
        if not options.project:
            raise ControlError("view requires --project", error="invalid_arguments")
        return RequestSpec(
            "PATCH",
            "/api/automation/view",
            _JSON.validate_python(
                {
                    "viewer_id": options.viewer_id,
                    "project_id": options.project,
                    "page_index": options.page_index,
                    "panel": options.panel,
                    "selection": {
                        "word_ids": options.word_id,
                        "region_id": options.region_id,
                        "proposal_id": options.proposal_id,
                        "alignment_id": options.alignment_id,
                        "alignment_group_id": options.alignment_group_id,
                    },
                }
            ),
        )
    if command in {"job", "job-wait", "cancel"}:
        path = "/api/jobs/" + _path_segment(_argument(options, 0))
        return RequestSpec(
            "POST" if command == "cancel" else "GET", path + ("/cancel" if command == "cancel" else "")
        )
    if command == "request":
        path = _argument(options, 1)
        if not path.startswith("/api/"):
            raise ControlError("raw request path must start /api/", error="invalid_arguments")
        return RequestSpec(_argument(options, 0).upper(), path, body)
    return _project_request(options, body or {})


def _project_request(options: Options, extra: dict[str, JsonValue]) -> RequestSpec:
    command = options.command
    project = _path_segment(_argument(options, 0))
    base = f"/api/projects/{project}"
    if command == "propose":
        return RequestSpec("POST", base + "/regions/propose", extra)
    if command == "export":
        return RequestSpec(
            "POST",
            base + "/export",
            {
                "scope": "current",
                "page_index": options.page_index,
                "regions_only": options.regions_only,
                **extra,
            },
        )
    index = _argument(options, 1)
    if not index.isascii() or not index.isdecimal():
        raise ControlError("page index must be a nonnegative integer", error="invalid_arguments")
    page = base + "/pages/" + index
    if command == "page":
        return RequestSpec("GET", page)
    if command == "ocr":
        return RequestSpec(
            "POST",
            page + "/reload-ocr",
            {
                "engine": options.engine or "tesseract",
                "force": options.force,
                "use_edited_image": options.use_edited_image,
            },
        )
    if command == "align":
        if not options.request_id or options.generation is None:
            raise ControlError("align requires --request-id and --generation", error="invalid_arguments")
        return RequestSpec(
            "POST",
            page + "/source-alignment",
            {"request_id": options.request_id, "expected_generation": options.generation},
        )
    if command == "inspect":
        return RequestSpec("GET", page + "/source-alignment")
    if command == "review-group":
        if (
            not options.alignment_id
            or options.generation is None
            or options.disposition not in {"accepted", "edited", "rejected", "pending"}
        ):
            raise ControlError(
                "review-group requires --alignment-id, --generation and --disposition",
                error="invalid_arguments",
            )
        return RequestSpec(
            "PATCH",
            page + "/source-alignment/groups/" + _path_segment(_argument(options, 2)),
            {
                **extra,
                "result_id": options.alignment_id,
                "expected_generation": options.generation,
                "decision": options.disposition,
            },
        )
    if command == "proposals":
        return RequestSpec("GET", page + "/regions/proposals")
    if command == "region-review":
        action = _argument(options, 3)
        if action not in {"accept", "reject", "unreject"}:
            raise ControlError(
                "region-review action must be accept, reject or unreject", error="invalid_arguments"
            )
        return RequestSpec(
            "POST", page + "/regions/proposals/" + _path_segment(_argument(options, 2)) + "/" + action, extra
        )
    if command == "region-edit":
        return RequestSpec("PATCH", page + "/regions/" + _path_segment(_argument(options, 2)), extra)
    if command == "save":
        return RequestSpec("POST", page + "/save", {"generation": options.generation})
    if command == "reload":
        return RequestSpec("POST", page + "/load")
    raise ControlError("unsupported command", error="invalid_arguments")


@final
class ControlClient:
    def __init__(self, client: httpx.Client) -> None:
        self.client = client

    def request(
        self, method: str, path: str, body: JsonValue = None, *, params: dict[str, str | int] | None = None
    ) -> JsonValue:
        return self._json_response(self._send(RequestSpec(method, path, body, params)))

    def _send(self, spec: RequestSpec, *, headers: dict[str, str] | None = None) -> httpx.Response:
        try:
            return self.client.request(
                spec.method, spec.path, json=spec.body, params=spec.params, headers=headers
            )
        except httpx.HTTPError as exc:
            raise ControlError(
                f"HTTP transport failed; request outcome may be uncertain: {exc}", error="transport_error"
            ) from exc

    @staticmethod
    def _json_response(response: httpx.Response) -> JsonValue:
        if response.is_success and not response.content:
            return None
        try:
            data = _JSON.validate_json(response.content)
        except ValidationError as exc:
            raise ControlError(
                "API request failed" if response.is_error else "server returned invalid JSON",
                error="http_error" if response.is_error else "invalid_response",
                details={"status": response.status_code},
            ) from exc
        if response.is_error:
            if isinstance(data, dict):
                message = data.get("message") or data.get("detail")
                error = data.get("error")
                raise ControlError(
                    message if isinstance(message, str) else "API request failed",
                    error=error if isinstance(error, str) else "http_error",
                    details={
                        "status": response.status_code,
                        "response": data,
                        "request_id": response.headers.get("X-Request-ID"),
                    },
                )
            raise ControlError(
                "API request failed",
                error="http_error",
                details={"status": response.status_code, "response": data},
            )
        return data

    @classmethod
    def _image_response(cls, response: httpx.Response) -> ImageResult:
        if response.is_error:
            _ = cls._json_response(response)
        headers = dict(response.headers)
        mime_type = headers.get("content-type", "").split(";", 1)[0]
        if not response.is_success or mime_type not in {"image/jpeg", "image/png"} or not response.content:
            raise ControlError(
                "server did not return a JPEG or PNG image",
                error="invalid_response",
                details={"status": response.status_code, "mime_type": mime_type},
            )
        return ImageResult(
            response.content,
            mime_type,
            headers.get("x-crop-box"),
            headers.get("x-image-size"),
        )

    def wait_job(self, job_id: str, *, timeout: float) -> dict[str, JsonValue]:
        deadline = time.monotonic() + timeout
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise ControlError(
                    "job wait timed out; job remains authoritative on server",
                    error="wait_timeout",
                    details={"job_id": job_id},
                )
            # Each HTTP poll is bounded by the remaining overall wait budget.
            self.client.timeout = httpx.Timeout(min(remaining, 30))
            result = self.request("GET", "/api/jobs/" + _path_segment(job_id))
            if not isinstance(result, dict):
                raise ControlError("job response must be an object", error="invalid_response")
            status = result.get("status")
            if status == "complete":
                return result
            if status in {"error", "cancelled"}:
                message = result.get("error_message")
                raise ControlError(
                    message if isinstance(message, str) else f"job {status}",
                    error="job_" + str(status),
                    details=result,
                )
            time.sleep(min(0.1, max(0, deadline - time.monotonic())))

    def execute(self, options: Options) -> JsonValue | ImageResult:
        spec = build_request(options)
        if options.command == "job-wait":
            return self.wait_job(_argument(options, 0), timeout=options.timeout)
        deadline = time.monotonic() + options.timeout
        response = self._send(spec, headers=options.provenance_headers())
        if options.command in _IMAGE_COMMANDS:
            return self._image_response(response)
        result = self._json_response(response)
        if options.wait and isinstance(result, dict):
            job_id = result.get("job_id") or result.get("page_load_job_id")
            if isinstance(job_id, str):
                job = self.wait_job(job_id, timeout=max(0, deadline - time.monotonic()))
                if options.command != "page":
                    return job
                result = self.request("GET", spec.path)
            if options.command == "page" and isinstance(result, dict) and result.get("page_load_error"):
                raise ControlError("page loading failed", error="page_load_error", details=result)
        if options.wait_ack and options.command == "view" and isinstance(result, dict):
            return self._wait_view_ack(options.viewer_id or "", result, deadline=deadline)
        return result

    def _wait_view_ack(
        self, viewer_id: str, result: dict[str, JsonValue], *, deadline: float
    ) -> dict[str, JsonValue]:
        desired = result.get("desired")
        sequence = desired.get("command_seq") if isinstance(desired, dict) else None
        while True:
            if time.monotonic() >= deadline:
                raise ControlError("viewer acknowledgement timed out", error="wait_timeout", details=result)
            self.client.timeout = httpx.Timeout(max(0.001, deadline - time.monotonic()))
            polled = self.request("GET", "/api/automation/view", params={"viewer_id": viewer_id})
            if not isinstance(polled, dict):
                raise ControlError("viewer response must be an object", error="invalid_response")
            result = polled
            acknowledged = result.get("acknowledged")
            if (
                not result.get("pending")
                and isinstance(acknowledged, dict)
                and acknowledged.get("command_seq") == sequence
            ):
                return result
            desired = result.get("desired")
            if isinstance(desired, dict) and desired.get("command_seq") != sequence:
                raise ControlError("viewer command was superseded", error="viewer_superseded", details=result)
            time.sleep(min(0.1, max(0, deadline - time.monotonic())))


def main(argv: Sequence[str] | None = None) -> int:
    try:
        options = parse_options(argv)
        with httpx.Client(base_url=options.base_url.rstrip("/"), timeout=options.timeout) as client:
            result = ControlClient(client).execute(options)
        if isinstance(result, ImageResult):
            result = result.json_output(options.output)
    except ControlError as exc:
        _ = sys.stdout.write(json.dumps(exc.envelope(), ensure_ascii=False) + "\n")
        return 1
    except OSError as exc:
        _ = sys.stdout.write(json.dumps(ControlError(str(exc), error="file_error").envelope()) + "\n")
        return 1
    except (ValidationError, ValueError) as exc:
        _ = sys.stdout.write(
            json.dumps({"error": "invalid_arguments", "message": str(exc), "details": None}) + "\n"
        )
        return 2
    else:
        _ = sys.stdout.write(json.dumps(result, ensure_ascii=False) + "\n")
        return 0


if __name__ == "__main__":
    sys.exit(main())
