"""Headless CLI for DocTR training-data export.

Console script entry-point: ``pdomain-ocr-labeler-spa-export``.

Store-first (Wave 1.2 / P0-CLI-STORE): opens the project's event store when
a ``.pd-pages/`` directory is found (via ``--project-root`` or discovery),
reuses ``resolve_export_page_refs`` / ``load_export_page`` from the in-app
export path, and falls back to legacy ``labeled-projects/`` envelopes when
no store head exists.

No FastAPI boot required — this module imports nothing from FastAPI or
``pdomain_ocr_labeler_spa.api`` at module level (``load_export_page`` may
import ``api._page_content`` inside the function).

Spec: ``docs/specs/2026-05-12-export-design.md §Headless CLI``.
Issue: #228; deep-review Wave 1.2.

Usage example::

    pdomain-ocr-labeler-spa-export \\
        --data-root /data \\
        --project-id my-project \\
        --project-root /books/my-project \\
        --style italic bold \\
        --detection-only
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import os
import sys
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from ...project_state import ProjectState
    from .export import ExportPageRef

log = logging.getLogger(__name__)


class ExportGateError(ValueError):
    """Raised when CLI export is blocked by the same review/immutability gates as ``api/export.py``."""


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="pdomain-ocr-labeler-spa-export",
        description=(
            "Export DocTR training data from SPA event-store pages (store-first) "
            "or legacy labeled-project envelopes. No server required."
        ),
    )
    parser.add_argument(
        "--data-root",
        required=True,
        type=Path,
        help="Path to the data root directory (holds doctr-export/ and labeled-projects/).",
    )
    parser.add_argument("--project-id", required=True, help="Project identifier.")
    parser.add_argument(
        "--project-root",
        type=Path,
        default=None,
        help=(
            "Source project directory containing images and optional .pd-pages/ "
            "event store (SPA Save path). When omitted, candidates under "
            "data-root are tried."
        ),
    )
    parser.add_argument(
        "--style",
        dest="style_filters",
        nargs="*",
        default=[],
        metavar="STYLE",
        help=(
            "Style label filter(s). When omitted, exports all words (subfolder 'all'). "
            "When provided, produces one subfolder per style label."
        ),
    )
    parser.add_argument(
        "--component",
        dest="component_filter",
        default=None,
        metavar="COMPONENT",
        help="Component filter (single label, e.g. 'footnote').",
    )

    output_group = parser.add_mutually_exclusive_group()
    output_group.add_argument(
        "--detection-only",
        action="store_true",
        default=False,
        help="Export detection labels only (no recognition images).",
    )
    output_group.add_argument(
        "--recognition-only",
        action="store_true",
        default=False,
        help="Export recognition images only (no detection labels).",
    )
    output_group.add_argument(
        "--classification",
        action="store_true",
        default=False,
        help="Export recognition with multi-label classification formatter.",
    )

    parser.add_argument(
        "--page-index",
        type=int,
        default=None,
        metavar="N",
        help="Export a single page (0-based index). Default: all validated pages.",
    )
    parser.add_argument(
        "--dataset-split",
        choices=("train", "validation", "test"),
        default="train",
        help=(
            "Dataset split. llm_silver and mixed pages are train-only. "
            "validation and test seal the exported human-gold pages."
        ),
    )
    parser.add_argument(
        "--verbose",
        "-v",
        action="store_true",
        default=False,
        help="Enable verbose logging.",
    )
    return parser


def _project_root_candidates(
    data_root: Path,
    project_id: str,
    project_root: Path | None,
) -> list[Path]:
    """Ordered paths that may hold ``.pd-pages/`` and source images."""
    candidates: list[Path] = []
    if project_root is not None:
        candidates.append(project_root)
    candidates.extend(
        [
            data_root / project_id,
            data_root / "projects" / project_id,
            data_root.parent / project_id,
            data_root / "labeled-projects" / project_id,
        ]
    )
    # De-dupe while preserving order.
    seen: set[Path] = set()
    out: list[Path] = []
    for path in candidates:
        resolved = path.resolve()
        if resolved in seen:
            continue
        seen.add(resolved)
        out.append(path)
    return out


def _open_store_and_images(
    data_root: Path,
    project_id: str,
    project_root: Path | None,
) -> tuple[object | None, list[Path], Path | None]:
    """Open LabelerPageStore when .pd-pages exists; scan image paths.

    Returns ``(store_or_None, image_paths, resolved_project_root)``.
    """
    store, image_paths, resolved_root, project_state = _open_export_context(
        data_root, project_id, project_root
    )
    project_state.clear()
    return store, image_paths, resolved_root


def _open_store_if_present(candidate: Path) -> object | None:
    from ...persistence.page_store import LabelerPageStore

    if not (candidate / ".pd-pages").is_dir():
        return None
    try:
        store = LabelerPageStore(project_dir=candidate)
        log.info("Opened event store at %s/.pd-pages/", candidate)
        return store
    except Exception as exc:
        log.warning("Could not open store at %s: %s", candidate, exc)
        return None


def _open_book_manifest_context(
    candidate: Path,
    project_id: str,
    state: ProjectState,
) -> tuple[object | None, list[Path], Path, ProjectState]:
    from ...models import Project
    from ...persistence.book_labeling_manifest import load_book_labeling_manifest_directory
    from ...persistence.book_labeling_session import BookLabelingSession

    session: BookLabelingSession | None = None
    try:
        loaded_manifest = load_book_labeling_manifest_directory(candidate)
        session = BookLabelingSession(loaded_manifest)
        manifest = loaded_manifest.manifest
        image_paths = [
            loaded_manifest.root / Path(page.materialization_relative_path) / "image.png"
            for page in manifest.pages
        ]
        project = Project(
            project_id=project_id,
            project_root=loaded_manifest.root,
            image_paths=image_paths,
            ground_truth_map={},
            source_lib="pdomain-book-labeling-manifest",
            total_pages=len(manifest.pages),
        )
        state.set_loaded_project(project, book_labeling_session=session)
    except (OSError, ValueError) as exc:
        if session is not None:
            session.close()
        raise ExportGateError(f"invalid_labeling_page: {exc}") from exc
    return _open_store_if_present(candidate), image_paths, loaded_manifest.root, state


def _open_labeling_bundle_context(
    candidate: Path,
    project_id: str,
    state: ProjectState,
) -> tuple[object | None, list[Path], Path, ProjectState]:
    from ...persistence.labeling_bundle import (
        LoadedLabelingBundle,
        build_project_from_labeling_bundle,
        load_labeling_bundle_directory,
    )

    loaded_bundle: LoadedLabelingBundle | None = None
    try:
        loaded_bundle = load_labeling_bundle_directory(candidate)
        project = build_project_from_labeling_bundle(loaded_bundle).model_copy(
            update={"project_id": project_id}
        )
        state.set_loaded_project(project, labeling_bundle=loaded_bundle)
    except (OSError, ValueError) as exc:
        if loaded_bundle is not None:
            loaded_bundle.close()
        raise ExportGateError(f"invalid_labeling_page: {exc}") from exc
    return _open_store_if_present(candidate), list(project.image_paths), loaded_bundle.root, state


def _open_export_context(
    data_root: Path,
    project_id: str,
    project_root: Path | None,
) -> tuple[object | None, list[Path], Path | None, ProjectState]:
    """Open project store, images, and verified book/bundle state for CLI export."""
    from ...models import Project
    from ...persistence.project_envelope import _scan_image_paths
    from ...project_state import ProjectState

    state = ProjectState()
    for candidate in _project_root_candidates(data_root, project_id, project_root):
        if not candidate.is_dir():
            continue
        if os.path.lexists(candidate / "book-labeling-manifest.json"):
            return _open_book_manifest_context(candidate, project_id, state)
        if os.path.lexists(candidate / "labeling-bundle.json"):
            return _open_labeling_bundle_context(candidate, project_id, state)

        image_paths = _scan_image_paths(candidate)
        store = _open_store_if_present(candidate)
        if store is not None or image_paths or (candidate / ".pd-pages").is_dir():
            project = Project(
                project_id=project_id,
                project_root=candidate,
                image_paths=image_paths,
                ground_truth_map={},
                total_pages=len(image_paths),
            )
            state.set_loaded_project(project)
            return store, image_paths, candidate, state
    return None, [], None, state


def _ensure_ordinary_project_image_slots(
    *,
    state: ProjectState,
    data_root: Path,
    project_id: str,
    resolved_root: Path | None,
    image_paths: list[Path],
    selected: list[tuple[ExportPageRef, object]],
) -> list[Path]:
    """Ensure ``state.loaded_project`` covers every selected page index for review evaluation."""
    from ...models import Project
    from .export import _labeled_project_dir, _resolve_ref_image

    if state.has_book_labeling_session or state.loaded_labeling_bundle is not None:
        return image_paths
    project_dir = resolved_root or _labeled_project_dir(data_root, project_id)
    missing_sentinel = project_dir / ".missing-export-page-image"
    max_index = max((ref.page_index for ref, _ in selected), default=-1)
    needed_len = max(len(image_paths), max_index + 1)
    slot_paths: list[Path] = list(image_paths)
    if len(slot_paths) < needed_len:
        slot_paths.extend(missing_sentinel for _ in range(needed_len - len(slot_paths)))
    for ref, _ in selected:
        if ref.page_index < 0:
            continue
        if not slot_paths[ref.page_index].is_file():
            resolved = _resolve_ref_image(ref, image_paths)
            if resolved is None or not resolved.is_file():
                raise ExportGateError(
                    f"reviewed page image is unavailable for immutable export (page_index={ref.page_index})"
                )
            slot_paths[ref.page_index] = resolved
    project = Project(
        project_id=project_id,
        project_root=project_dir,
        image_paths=slot_paths,
        ground_truth_map={},
        total_pages=len(slot_paths),
    )
    state.set_loaded_project(project)
    return slot_paths


def _validate_cli_export_options(
    *,
    style_filters: list[str],
    component_filter: str | None,
    detection_only: bool,
    recognition_only: bool,
    page_index: int | None,
) -> None:
    from .export import validate_export_label

    for label in style_filters:
        _ = validate_export_label(label, field_name="style filter")
    if component_filter is not None:
        _ = validate_export_label(component_filter, field_name="component_filter")
    if detection_only and recognition_only:
        raise ValueError(
            "detection_only and recognition_only cannot both be True: this would disable all export output"
        )
    if page_index is not None and page_index < 0:
        raise ValueError(f"page_index must be non-negative; got {page_index}")


def _select_export_pages(
    *,
    data_root: Path,
    project_id: str,
    store: object | None,
    scope: str,
    page_index: int | None,
) -> list[tuple[ExportPageRef, object]]:
    from .export import _page_is_validated, load_export_page, resolve_export_page_refs

    refs = resolve_export_page_refs(data_root, project_id, store)
    loaded_refs: list[tuple[ExportPageRef, object]] = [
        (ref, page) for ref in refs if (page := load_export_page(ref, store)) is not None
    ]
    validated_refs = [(ref, page) for ref, page in loaded_refs if _page_is_validated(page)]

    if scope == "all_validated" and any(ref.page_index < 0 for ref, _ in validated_refs):
        raise ExportGateError("Unindexed validated pages cannot be typography-reviewed for export")

    if scope == "current":
        assert page_index is not None
        selected = [(ref, page) for ref, page in validated_refs if ref.page_index == page_index]
        if not selected:
            raise ExportGateError("current page must be persisted and text-validated before export")
        return selected
    return [(ref, page) for ref, page in validated_refs if ref.page_index >= 0]


def _gate_and_freeze_page(
    *,
    project_id: str,
    ref: ExportPageRef,
    page: object,
    project_state: ProjectState,
    image_paths: list[Path],
    dataset_split: str,
) -> tuple[ExportPageRef, Path, object]:
    """Enforce text/typography review under a verified lease and freeze immutable blobs."""
    from pdomain_book_tools.ocr.page import Page

    from ....api.typography import typography_page_review
    from ....core.label_provenance import (
        LabelProvenanceLog,
        PageProvenance,
        ProvenanceIsolationError,
        parse_dataset_split,
        plan_export,
    )
    from ._labeling_page_lease import leased_labeling_page
    from .export import (
        _resolve_ref_image,
        freeze_export_page,
        load_frozen_export_page,
        stamp_frozen_provenance,
    )

    split = parse_dataset_split(dataset_split)
    try:
        with leased_labeling_page(project_state, ref.page_index):
            loaded_for_provenance = project_state.loaded_project
            provenance_root = getattr(loaded_for_provenance, "project_root", None)
            if isinstance(provenance_root, Path):
                page_provenance = LabelProvenanceLog(provenance_root).page_state(ref.page_index)
            else:
                page_provenance = PageProvenance(
                    page_index=ref.page_index,
                    actor=None,
                    provenance_tier=None,
                    eval_role=None,
                )
            plan_export((page_provenance,), split)
            review = typography_page_review(project_id, ref.page_index, project_state, page=page)
            if not review.complete:
                raise ExportGateError(
                    "text and typography review must be complete before export "
                    f"(page_index={ref.page_index}, blocked_words={review.blocked_words}, "
                    f"total_words={review.total_words})"
                )
            loaded_bundle = project_state.loaded_labeling_bundle
            if loaded_bundle is not None:
                image_path = Path(f"/proc/self/fd/{loaded_bundle.image_descriptor}")
                expected_image_sha256: str | None = loaded_bundle.bundle.image_sha256
            elif project_state.has_book_labeling_session:
                raise ValueError(f"book page {ref.page_index} has no bound caller lease")
            else:
                resolved_image = _resolve_ref_image(ref, image_paths)
                if resolved_image is None:
                    raise ExportGateError(
                        "reviewed page image is unavailable for immutable export "
                        f"(page_index={ref.page_index})"
                    )
                image_path = resolved_image
                expected_image_sha256 = None

            loaded_project = project_state.loaded_project
            if isinstance(page, Page) and loaded_project is not None:
                snapshot = freeze_export_page(
                    page=page,
                    image_path=image_path,
                    page_index=ref.page_index,
                    prefix=ref.prefix,
                    blob_project_dir=loaded_project.project_root / ".pd-pages",
                    expected_image_sha256=expected_image_sha256,
                )
                stamp_frozen_provenance(snapshot, page_provenance)
                frozen_page, frozen_image = load_frozen_export_page(snapshot)
                return ref, frozen_image, frozen_page

            if project_state.has_book_labeling_session or loaded_bundle is not None:
                raise ExportGateError("immutable book or bundle export requires a book-tools Page snapshot")
            return ref, image_path, page
    except ProvenanceIsolationError as exc:
        raise ExportGateError(str(exc)) from exc
    except ExportGateError:
        raise
    except ValueError as exc:
        raise ExportGateError(f"invalid_labeling_page: {exc}") from exc
    except Exception as exc:
        detail = getattr(exc, "detail", None)
        if isinstance(detail, str) and hasattr(exc, "status_code"):
            raise ExportGateError(detail) from exc
        raise


async def _run_export(
    *,
    data_root: Path,
    project_id: str,
    style_filters: list[str],
    component_filter: str | None,
    detection_only: bool,
    recognition_only: bool,
    classification: bool,
    page_index: int | None,
    project_root: Path | None = None,
    dataset_split: str = "train",
) -> int:
    """Core async export logic — enforces the same review/immutability gates as ``api/export.py``.

    Returns the count of pages exported.
    """
    from datetime import UTC, datetime
    from functools import partial

    from ....core.label_provenance import (
        LabelProvenanceLog,
        PageProvenance,
        ProvenanceIsolationError,
        parse_dataset_split,
        plan_export,
    )
    from .export import (
        _DOCTR_EXPORT_DIRNAME,
        _build_task_stats,
        _count_exported_words,
        _export_page_to_output_roots,
        _write_export_manifest,
        _write_export_page,
        export_output_dir,
    )

    split = parse_dataset_split(dataset_split)

    _validate_cli_export_options(
        style_filters=style_filters,
        component_filter=component_filter,
        detection_only=detection_only,
        recognition_only=recognition_only,
        page_index=page_index,
    )

    detection = not recognition_only
    recognition = not detection_only
    scope = "current" if page_index is not None else "all_validated"

    store, image_paths, resolved_root, project_state = _open_export_context(
        data_root, project_id, project_root
    )
    try:
        selected = _select_export_pages(
            data_root=data_root,
            project_id=project_id,
            store=store,
            scope=scope,
            page_index=page_index,
        )
        if not selected:
            log.warning("No validated pages found for project '%s'. Nothing exported.", project_id)
            return 0

        image_paths = _ensure_ordinary_project_image_slots(
            state=project_state,
            data_root=data_root,
            project_id=project_id,
            resolved_root=resolved_root,
            image_paths=image_paths,
            selected=selected,
        )

        loaded_for_plan = project_state.loaded_project
        plan_root = getattr(loaded_for_plan, "project_root", None)
        if not isinstance(plan_root, Path):
            plan_root = resolved_root if isinstance(resolved_root, Path) else None
        if split != "train" and plan_root is None:
            raise ProvenanceIsolationError("a human-gold eval export requires the project provenance log")
        export_pages = [
            (
                LabelProvenanceLog(plan_root).page_state(ref.page_index)
                if plan_root is not None
                else PageProvenance(
                    page_index=ref.page_index,
                    actor=None,
                    provenance_tier=None,
                    eval_role=None,
                )
            )
            for ref, _page in selected
        ]
        export_plan = plan_export(export_pages, split)

        # Gate and freeze every selected page BEFORE writing any export output.
        gated_pages = [
            _gate_and_freeze_page(
                project_id=project_id,
                ref=ref,
                page=page,
                project_state=project_state,
                image_paths=image_paths,
                dataset_split=split,
            )
            for ref, page in selected
        ]

        total_pages = len(gated_pages)
        log.info(
            "Found %d reviewed page(s) to export for project '%s' (store=%s root=%s).",
            total_pages,
            project_id,
            "yes" if store is not None else "no",
            resolved_root,
        )

        subfolders = style_filters or ["all"]
        output_roots = {sf: export_output_dir(data_root, project_id, sf) for sf in subfolders}
        project_export_root = data_root / _DOCTR_EXPORT_DIRNAME / project_id
        export_existed = project_export_root.exists()

        exported_count = 0
        words_det = 0
        words_rec = 0
        for page_num, (ref, image_path, page) in enumerate(gated_pages):
            write_page = partial(
                _export_page_to_output_roots,
                page,
                image_path,
                output_roots,
                prefix=ref.prefix,
                style_filters=style_filters,
                component_filter=component_filter,
                detection=detection,
                recognition=recognition,
                classification=classification,
            )
            _write_export_page(
                project_root=plan_root,
                page_index=ref.page_index,
                dataset_split=split,
                actor=export_plan.actor,
                write_page=write_page,
                export_root=project_export_root,
                export_existed=export_existed,
            )

            det_words, rec_words = _count_exported_words(page, None)
            if detection:
                words_det += det_words
            if recognition:
                words_rec += rec_words

            exported_count += 1
            log.info("[%d/%d] Exported page %s.", page_num + 1, total_pages, ref.prefix)
            await asyncio.sleep(0)

        if exported_count > 0:
            _write_export_manifest(
                export_root=data_root / _DOCTR_EXPORT_DIRNAME,
                project_id=project_id,
                exported_at=datetime.now(UTC).isoformat(),
                page_count=exported_count,
                task_stats=_build_task_stats(
                    detection=detection,
                    recognition=recognition,
                    classification=classification,
                    words_detection=words_det,
                    words_recognition=words_rec,
                ),
                provenance=export_plan,
            )

        return exported_count
    finally:
        project_state.clear()
        if store is not None:
            close = getattr(store, "close", None)
            if callable(close):
                close()


def main() -> None:
    """Entry-point for ``pdomain-ocr-labeler-spa-export`` console script."""
    parser = _build_parser()
    args = parser.parse_args()

    log_level = logging.DEBUG if args.verbose else logging.INFO
    logging.basicConfig(
        format="%(levelname)s %(name)s %(message)s",
        level=log_level,
    )

    try:
        count = asyncio.run(
            _run_export(
                data_root=args.data_root,
                project_id=args.project_id,
                style_filters=args.style_filters or [],
                component_filter=args.component_filter,
                detection_only=args.detection_only,
                recognition_only=args.recognition_only,
                classification=args.classification,
                page_index=args.page_index,
                project_root=args.project_root,
                dataset_split=args.dataset_split,
            )
        )
    except (ExportGateError, ValueError) as exc:
        log.error("Export blocked: %s", exc)
        sys.exit(1)

    if count == 0:
        log.warning("No pages were exported.")
        sys.exit(1)

    print(f"Exported {count} page(s) to {args.data_root}/doctr-export/{args.project_id}/.")


__all__ = ["ExportGateError", "_run_export", "main"]
