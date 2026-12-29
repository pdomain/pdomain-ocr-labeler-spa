"""Local-DocTR OCR backend.

Spec: ``docs/architecture/02-backend.md §7`` (``local_doctr.py wraps
pdomain_book_tools.ocr.document.Document.from_image_ocr_via_doctr and a
predictor cache``) and ``specs/16-milestones.md`` M3.

Two seam classes:

- ``LocalDoctrOCR`` — implements ``IOCREngine``. Body still
  ``NotImplementedError`` at this slice; the SPA's primary OCR seam
  is the ``PageLoader`` protocol (which delivers a ``PageLoadOutcome``
  the page-state cache can consume directly), so the ``IOCREngine``
  surface stays unwired until either a Modal/SharedContainer backend
  lands or the route layer calls ``ocr_page`` directly. Distinct from
  ``NotImplementedYet`` (which marks "never wired in v1") — see B-46.
- ``LocalDoctrPageLoader`` — implements ``PageLoader`` from
  ``core/page_state``. ``run_ocr`` wires the predictor cache + the
  pdomain_book_tools entry point. ``load_labeled`` and ``load_cached``
  return ``None`` until ``core/persistence/user_page_envelope.py``
  ships (a separate M3 slice).

Legacy reference: ``pd-ocr-labeler/pd_ocr_labeler/operations/ocr/
page_operations.py:339-360`` (``_parse_page`` inside
``build_initial_page_parser``).
"""

from __future__ import annotations

import importlib
import json
import logging
import tempfile
import uuid
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

from ...core.exchange_models import (
    EXCHANGE_NAMESPACE,
    ExchangeExtension,
    OcrExchangeIdentity,
    build_ocr_model_run,
    merge_exchange_run,
    ocr_exchange_identity,
)
from ...core.labeler_sidecars import LegacyTypographyPayloadError
from ...core.models import Project
from ...core.ocr.predictor import PredictorCache
from ...core.page_lineage import link_previous, mark_superseded, slot_page_id
from ...core.page_state import (
    OcrPublish,
    PageImageNotFoundError,
    PageLoadOutcome,
    PagePublishError,
    PageSource,
)
from ...core.persistence.ground_truth import find_ground_truth_text
from ...core.review_counts import append_word_review_counts_best_effort
from ...core.styles import StyleProposal, StyleProposalLog, StyleProposalRun
from .base import OCRProvenance

logger = logging.getLogger(__name__)


def _write_cached_envelope_text(path: Path, text: str) -> None:
    """Module-level write helper. Lifted so tests can monkeypatch the
    write site without touching ``Path.write_text`` globally (legacy
    parity tests rely on a granular failure-injection seam).
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


# Stable namespace for deriving a project's ``ProjectAggregate`` UUID from its
# string ``project_id``. The labeler keys a project by a human/string id
# (URLs, directories), but the ops ``ProjectAggregate`` is keyed by a UUID.
# ``uuid5(NAMESPACE, project_id)`` gives a deterministic, collision-free,
# restart-stable mapping with no persisted side-table — exactly what a
# name-based UUID is for. This is the canonical project-UUID resolution used by
# both the OCR write path (project registration) and the restart read path
# (``load_labeled``). Do not change this constant: it is the cross-restart
# identity anchor; changing it would orphan every previously-stored project.
_PROJECT_UUID_NAMESPACE = uuid.UUID("6f3c3d2a-1b4e-5a6c-8d7e-9f0a1b2c3d4e")

# Sentinel for a project index→page_id slot that is reserved but not yet OCR'd.
# When the user OCRs a higher page index before the lower ones exist, the gap
# slots are padded with this NIL uuid so the restart read path treats them as
# "not present" (returns None → falls through to run_ocr) rather than resolving
# them to some other page's real content. Replaced with the real page_id when
# that index is finally OCR'd.
_NIL_PAGE_ID = uuid.UUID(int=0)


def _project_uuid_for(project_id: str) -> uuid.UUID:
    """Map a labeler string ``project_id`` to its stable ``ProjectAggregate`` UUID.

    Deterministic across processes (``uuid5``) so a fresh process resolves the
    same project aggregate that the OCR write path created. No side-table.
    """
    return uuid.uuid5(_PROJECT_UUID_NAMESPACE, project_id)


def _register_page_in_project(
    *,
    store: Any,  # LabelerPageStore
    project_id: str,
    page_id: uuid.UUID,
    page_index: int,
) -> None:
    """Create-or-update the ProjectAggregate so ``page_ids[page_index] == page_id``.

    Builds the index→page_id map a fresh ``load_labeled`` needs. Idempotent:
    re-OCR of the same index replaces that slot rather than appending a
    duplicate, and the page-id list is padded as needed so ``page_index`` is a
    valid slot. When ``page_index`` is beyond the current end (a higher index
    OCR'd before the lower ones — non-sequential navigation), the intervening
    gap slots are padded with the NIL uuid (``_NIL_PAGE_ID``), never this page's
    real id, so the restart read path cannot resolve a gap index to the wrong
    page's content. A failure
    propagates: the caller must not install a page the index does not name.
    """
    from eventsourcing.application import AggregateNotFoundError
    from pdomain_ops.page_aggregate import ProjectAggregate
    from pdomain_ops.pages import ProjectRecord

    proj_uuid = _project_uuid_for(project_id)
    try:
        proj_agg = store.get_project(proj_uuid)
    except AggregateNotFoundError:
        proj_agg = ProjectAggregate(ProjectRecord(project_id=proj_uuid, name=project_id))

    page_ids = list(proj_agg.record.page_ids)
    if page_index < len(page_ids):
        if page_ids[page_index] == page_id:
            return  # already registered at this slot — nothing to do
        page_ids[page_index] = page_id
        proj_agg.reorder_pages(page_ids)
    elif page_index == len(page_ids):
        proj_agg.add_page(page_id=page_id, page_index=page_index)
    else:
        # Sparse index: the user OCR'd a higher index before the intervening
        # ones exist (non-sequential navigation is allowed). Pad gap slots with
        # the NIL uuid — NOT this page's real id — so a later ``load_labeled``
        # of a gap index resolves to "not present" and falls through to run_ocr,
        # instead of handing back THIS page's content stamped at the wrong index.
        # reorder_pages replaces the whole ordering atomically.
        while len(page_ids) < page_index:
            page_ids.append(_NIL_PAGE_ID)
        page_ids.append(page_id)
        proj_agg.reorder_pages(page_ids)
    store.save_project(proj_agg)


@contextmanager
def _saving_page(page_index: int) -> Iterator[None]:
    """A page that cannot be stored is a failed OCR, not a result to keep."""
    try:
        yield
    except Exception as exc:
        raise PagePublishError(
            f"could not save the OCR result for page {page_index + 1}; "
            "the project index still names the previous page"
        ) from exc


def _publish_ocr_result(
    *,
    aggregate: Any,  # PageAggregate
    page: Any,
    page_index: int,
    store: Any,  # LabelerPageStore
    project: Any = None,
    boundary_op: Literal["reocr", "rotate"] = "reocr",
) -> None:
    """Make a saved OCR aggregate the project's page at ``page_index``.

    Raises ``PagePublishError`` when the back link or the project index cannot
    be written; the index then still names the previous page. The forward link
    and the review-count journal come after the index and are best-effort.
    """
    content_hash = aggregate.record.provenance.nodes[aggregate.record.provenance.head_id].blob_refs[0]
    page_id = aggregate.record.page_id

    # Register into the project aggregate so the restart read path can resolve
    # page_index → page_id.
    previous_id: uuid.UUID | None = None
    if project is not None:
        try:
            previous_id = slot_page_id(store, project_id=project.project_id, page_index=page_index)
            link_previous(store, previous_id=previous_id, new_aggregate=aggregate, boundary_op=boundary_op)
            _register_page_in_project(
                store=store,
                project_id=project.project_id,
                page_id=page_id,
                page_index=page_index,
            )
        except Exception as exc:
            raise PagePublishError(
                f"could not record the OCR result for page {page_index + 1} in the project index; "
                "the previous page was kept"
            ) from exc
        try:
            mark_superseded(store, previous_id=previous_id, new_id=page_id)
        except Exception as exc:  # pragma: no cover - defensive
            logger.warning("run_ocr: lineage link failed for page=%d: %s", page_index, exc)

    # pdomain-ocr-synth's docs/specs/2026-09-18-one-answer-to-what-to-review-
    # next.md "A per-page count journal": a fresh OCR ingest writes the
    # page's new head content through ``ocr_completed``, not
    # ``save_page_content_to_store`` — so it must append its own counts row
    # here or a reload/rotate/auto-rotate run that resets a previously
    # validated page's words leaves the journal reporting the pre-reload
    # count. Counts from *this* page, whose words are unvalidated by
    # construction (a fresh OCR result carries no ``"validated"`` labels).
    append_word_review_counts_best_effort(page=page, store=store, content_hash=content_hash)


def _ingest_ocr_result(
    *,
    page: Any,
    image_bytes: bytes,
    page_index: int,
    store: Any,  # LabelerPageStore — TYPE_CHECKING import avoids circular dep
    project: Any = None,  # Project — its project_id keys the ProjectAggregate
    image_is_edited: bool = False,
    tool: str = "doctr",
    boundary_op: Literal["reocr", "rotate"] = "reocr",
    exchange_identity: OcrExchangeIdentity | None = None,
    publish: bool = True,
) -> Any:  # PageAggregate
    """Fire OcrCompleted on a new PageAggregate and persist via LabelerPageStore.

    This is the new event-store write path replacing ``build_envelope``. Called
    from ``run_ocr`` when a ``LabelerPageStore`` is available.

    With ``publish=False`` only the page aggregate is written, and the caller
    must call ``_publish_ocr_result`` if it accepts the result.

    When ``project`` is supplied, the page is ALSO registered into the project's
    ``ProjectAggregate`` (index→page_id map) so a fresh process can resolve which
    page_id sits at ``page_index`` on the restart read path (``load_labeled``).
    Registration is idempotent: re-OCR of the same index replaces the slot.

    Parameters
    ----------
    page:
        ``pdomain_book_tools.ocr.page.Page`` — must expose ``page_id`` (UUID)
        and ``to_dict() -> dict``.
    image_bytes:
        Raw PNG bytes for the full image. Written to BlobStore.
    page_index:
        0-based index within the project.
    store:
        The project's ``LabelerPageStore``.
    project:
        The ``Project`` whose ``project_id`` keys the ``ProjectAggregate``. When
        ``None``, only the ``PageAggregate`` is written (no index→page_id map);
        the restart read path then cannot resolve this page.
    image_is_edited:
        ``True`` when ``image_bytes`` came from ``run_ocr(edited_image_bytes=
        ...)`` (Lane A / Task A4, "Reload OCR (Edited)") rather than the
        pristine on-disk source. Stamped durably onto the provenance node's
        ``extra`` dict (issue 2026-07-21-image-drift-banner-hard-off) so a
        fresh process — after a restart, with no in-memory
        ``PageState.edited_image_blob`` — can still tell that this
        generation's recorded image digest is the edited bytes' hash, not
        the pristine source's, and must not compare the untouched on-disk
        file against it. See ``api.pages._image_drift_for_page``.

    Returns
    -------
    PageAggregate
        The newly saved aggregate.
    """
    from uuid import UUID, uuid4

    from pdomain_ops.page_aggregate import PageAggregate
    from pdomain_ops.pages import PageRecord, ProvenanceGraph, ProvenanceNode

    page_id = page.page_id
    if not isinstance(page_id, UUID):
        page_id = uuid4()

    # Write image blob
    with _saving_page(page_index):
        image_hash = store.blobs.write(image_bytes)

    # Write Page JSON blob
    page_json_bytes = json.dumps(page.to_dict()).encode("utf-8")
    with _saving_page(page_index):
        content_hash = store.blobs.write(page_json_bytes)

    # Build a minimal provenance node. ``extra`` follows the same
    # open-ended-marker convention ``core/page_history.py`` uses
    # (``extra={"history_op": {...}}``) — a durable, JSON-safe slot on the
    # node itself rather than a new pdomain_ops schema field.
    prov_node = ProvenanceNode(
        id=str(page_id),
        source="ocr",
        tool=tool,
        blob_refs=[content_hash, image_hash],
        extra={"image_is_edited": True} if image_is_edited else None,
    )
    prov_graph = ProvenanceGraph(
        nodes={prov_node.id: prov_node},
        head_id=prov_node.id,
        history=[prov_node.id],
    )

    record = PageRecord(
        page_id=page_id,
        page_index=page_index,
        source="ocr",
        provenance=prov_graph,
    )
    if exchange_identity is not None:
        from pdomain_ops.pages.extensions import set_extension as set_record_extension

        ocr_run = build_ocr_model_run(
            store,
            exchange_identity,
            image_sha256=image_hash,
            output_sha256=content_hash,
        )
        set_record_extension(
            record,
            EXCHANGE_NAMESPACE,
            merge_exchange_run(
                ExchangeExtension(),
                ocr_run,
                image_width=exchange_identity.image_width,
                image_height=exchange_identity.image_height,
            ),
        )

    agg = PageAggregate(record)
    agg.ocr_completed(
        provenance_node=prov_node,
        blob_refs=[content_hash, image_hash],
    )
    with _saving_page(page_index):
        store.save_page(agg)

    if publish:
        _publish_ocr_result(
            aggregate=agg,
            page=page,
            page_index=page_index,
            store=store,
            project=project,
            boundary_op=boundary_op,
        )

    return agg


if TYPE_CHECKING:
    from pdomain_book_contracts.annotation import PageKind
    from pdomain_book_tools.ocr.page import Page


class LocalDoctrOCR:
    """Wrapper around DocTR; predictor-cached.

    Conformance to ``IOCREngine`` is purely structural (PEP 544); no
    explicit subclass — see ``adapters/__init__.py`` for the policy.
    (B-46.) Body intentionally unwired at M3; primary OCR seam is
    ``LocalDoctrPageLoader.run_ocr`` below.
    """

    async def ocr_page(
        self,
        image: Any,
        *,
        detection_key: str,
        recognition_key: str,
        hf_revision: str | None,
    ) -> tuple[Page, OCRProvenance]:
        raise NotImplementedError(
            "LocalDoctrOCR.ocr_page is unwired — use LocalDoctrPageLoader.run_ocr "
            "for in-process OCR runs (docs/architecture/02-backend.md §7)."
        )


_STYLE_LABEL_ALIASES: dict[str, str] = {
    "italic": "italics",
    "italics": "italics",
    "regular": "regular",
    "normal": "regular",
    "bold": "bold",
    "small_caps": "small caps",
    "small caps": "small caps",
}


def _normalize_predicted_style_label(raw_label: str) -> str:
    cleaned = raw_label.strip().lower()
    return _STYLE_LABEL_ALIASES.get(cleaned, cleaned)


def _iter_page_line_words(page_obj: Any) -> list[tuple[int, int, Any]]:
    """Yield ``(line_index, word_index, word)`` from a Page without mutating it."""
    lines = getattr(page_obj, "lines", None)
    if lines is None:
        return []
    result: list[tuple[int, int, Any]] = []
    for li, line in enumerate(lines):
        words = getattr(line, "words", None)
        if words is None:
            words = getattr(line, "items", None) or []
        for wi, word in enumerate(words):
            result.append((li, wi, word))
    return result


def _parse_single_style_prediction(raw: Any) -> tuple[str, float] | None:
    if isinstance(raw, tuple | list) and len(raw) >= 2:
        label, conf = str(raw[0]).strip(), float(raw[1])
        if label and 0.0 <= conf <= 1.0:
            return _normalize_predicted_style_label(label), conf
    if isinstance(raw, dict) and "label" in raw and "confidence" in raw:
        label, conf = str(raw["label"]).strip(), float(raw["confidence"])
        if label and 0.0 <= conf <= 1.0:
            return _normalize_predicted_style_label(label), conf
    return None


def _crop_word_for_style(cv2_image: Any, word: Any) -> Any | None:
    bbox = getattr(word, "bounding_box", None)
    if bbox is None or cv2_image is None:
        return None
    height, width = cv2_image.shape[:2]
    tl = getattr(bbox, "top_left", None)
    br = getattr(bbox, "bottom_right", None)
    if tl is None or br is None:
        return None
    is_norm = bool(getattr(bbox, "is_normalized", False))
    x1 = round(float(tl.x) * width) if is_norm else round(float(tl.x))
    y1 = round(float(tl.y) * height) if is_norm else round(float(tl.y))
    x2 = round(float(br.x) * width) if is_norm else round(float(br.x))
    y2 = round(float(br.y) * height) if is_norm else round(float(br.y))
    x1 = max(0, min(x1, width))
    x2 = max(0, min(x2, width))
    y1 = max(0, min(y1, height))
    y2 = max(0, min(y2, height))
    if x2 <= x1 or y2 <= y1:
        return None
    return cv2_image[y1:y2, x1:x2]


def _attach_style_predictions(
    *,
    page_obj: Any,
    predictor: Any,
    cv2_image: Any,
    page_index: int,
    project_root: Path,
    style_model: str | None,
) -> None:
    """Attach optional DocTR font/italic style predictions to Word.style_predictions.

    Never mutates ``Word.text_style_labels`` directly; predictions are stored
    on the non-ground-truth ``style_predictions`` attribute and journaled to
    ``StyleProposalLog`` for human review.
    """
    font_style_predictor = getattr(predictor, "font_style_predictor", None)
    if style_model is None and font_style_predictor is None:
        return

    indexed_words = _iter_page_line_words(page_obj)
    if not indexed_words:
        return

    per_word_preds: dict[tuple[int, int], tuple[str, float]] = {}
    words_needing_crop: list[tuple[int, int, Any, Any]] = []

    for li, wi, word in indexed_words:
        raw_attr = getattr(word, "font_style", None)
        if raw_attr is None:
            raw_attr = getattr(word, "style_prediction", None)
        parsed = _parse_single_style_prediction(raw_attr)
        if parsed is not None:
            per_word_preds[(li, wi)] = parsed
        elif callable(font_style_predictor) and cv2_image is not None:
            crop = _crop_word_for_style(cv2_image, word)
            if crop is not None:
                words_needing_crop.append((li, wi, word, crop))

    if words_needing_crop and callable(font_style_predictor):
        try:
            raw_batch = font_style_predictor([crop for _, _, _, crop in words_needing_crop])
            if isinstance(raw_batch, list | tuple):
                for (li, wi, _word, _crop), raw_pred in zip(words_needing_crop, raw_batch, strict=False):
                    parsed = _parse_single_style_prediction(raw_pred)
                    if parsed is not None:
                        per_word_preds[(li, wi)] = parsed
        except Exception as exc:  # pragma: no cover - defensive
            logger.warning(
                "font_style_predictor failed for page=%d: %s",
                page_index,
                exc,
            )

    if not per_word_preds:
        return

    run_id = f"style-{uuid.uuid4().hex[:12]}"
    created_at = datetime.now(UTC).isoformat()
    proposals: list[StyleProposal] = []
    word_map = {(li, wi): word for li, wi, word in indexed_words}

    for (li, wi), (label, conf) in sorted(per_word_preds.items()):
        word = word_map[(li, wi)]
        object.__setattr__(
            word,
            "style_predictions",
            [{"label": label, "confidence": conf, "source": "predicted"}],
        )
        proposals.append(
            StyleProposal(
                proposal_id=f"{run_id}-p{page_index}-l{li}-w{wi}",
                run_id=run_id,
                page_index=page_index,
                line_index=li,
                word_index=wi,
                word_id=getattr(word, "word_id", None),
                predicted_label=label,
                confidence=conf,
            )
        )

    try:
        log = StyleProposalLog(project_root)
        log.append_run(
            StyleProposalRun(
                run_id=run_id,
                model_id=style_model or "doctr_font_style",
                created_at=created_at,
            )
        )
        log.append_proposals(proposals)
    except Exception as exc:  # pragma: no cover - defensive
        logger.warning("style proposal log write failed for page=%d: %s", page_index, exc)


@dataclass
class LocalDoctrPageLoader:
    """``PageLoader`` impl that runs DocTR via pdomain_book_tools.

    Constructed per OCR session — bound to one ``Project`` plus a
    chosen ``(detection_key, recognition_key, hf_revision)`` triple.
    The ``PredictorCache`` is shared across loaders / route handlers
    so successive page loads with the same models reuse the predictor.

    Slice 8b-iv contract:

    - ``run_ocr(page_index)`` returns a ``PageLoadOutcome(source=OCR,
      payload=Page)`` (slice 8b-ii).
    - ``load_labeled(page_index)`` reads the labeled-lane envelope from
      ``<data_root>/labeled-projects/<project_id>/<project_id>_
      <page:03d>.json``. Returns ``PageLoadOutcome(source=FILESYSTEM,
      payload=UserPageEnvelope)`` on hit, ``None`` on miss / corrupt
      file (so ``ensure_page_model`` falls through per spec §9).
    - ``load_cached(page_index)`` reads from ``<cache_root>/
      page-images/<project_id>_<page:03d>_envelope.json``. Returns
      ``PageLoadOutcome(source=CACHED_OCR, payload=UserPageEnvelope)``
      on hit, ``None`` otherwise.
    - When ``data_root`` / ``cache_root`` are ``None``, the
      corresponding lane is a no-op (returns ``None``). This preserves
      the slice-8b-ii constructor signature so callers wiring only OCR
      can keep the previous shape; the route layer that builds the
      loader passes the real Settings paths.

    **Lane payloads** (post event-store adoption): every lane that returns
    a payload returns a ``pdomain_book_tools.ocr.page.Page``. ``run_ocr`` returns
    the freshly-OCR'd page; ``load_labeled`` returns the page reconstructed from
    the event store (``Page.from_dict`` over the head content blob), which
    carries any persisted labeler edits because a save advances the aggregate's
    provenance head to the edited content blob. The reconstructed page is
    stamped with ``_labeler_page_id`` so the route layer can route subsequent
    mutations to the right aggregate.

    Failure modes:
    - ``run_ocr`` raises ``PageImageNotFoundError`` if the on-disk
      image is missing, ``IndexError`` if ``page_index`` is out of
      range. OCR engine errors propagate verbatim (page-state cache
      *does not* cache the failure — next call retries).
    - ``load_labeled`` / ``load_cached`` return ``None`` on ANY read
      failure (no store, no project aggregate, index out of range,
      missing/corrupt blob). Never raise — the dispatcher needs
      fall-through semantics so a miss falls through to ``run_ocr``.
    """

    project: Project
    predictor_cache: PredictorCache
    detection_key: str
    recognition_key: str
    hf_revision: str | None
    data_root: Path | None = None
    cache_root: Path | None = None
    store: Any = None  # LabelerPageStore | None — write OCR result to event store
    image_path_resolver: Callable[[int], Path] | None = None
    style_model: str | None = None

    def load_labeled(self, page_index: int) -> PageLoadOutcome | None:
        """Reload a stored page from the event store (the restart read path).

        Resolves the project's ``ProjectAggregate`` (keyed by the stable
        ``uuid5`` derived from ``project.project_id``), looks up the ``page_id``
        registered at ``page_index``, reads that page's head content blob, and
        reconstructs the ``Page``. The reconstructed ``Page`` carries the
        edits that were persisted via ``save_page_content_to_store`` because the
        labeler edit advances the aggregate's provenance head to the edited
        content blob.

        This is what makes labeler edits survive a process restart: a fresh
        process resolves the stored, edited content here instead of falling
        through to ``run_ocr`` (which would discard every edit).

        Returns
        -------
        PageLoadOutcome | None
            ``PageLoadOutcome(source=FILESYSTEM, payload=Page)`` on a hit, with
            ``_labeler_page_id`` stamped on the ``Page`` so subsequent mutations
            target the same aggregate. ``None`` on ANY failure or missing data
            (no store, no project aggregate, index out of range, missing/corrupt
            blob) — never raises, so ``ensure_page_model`` falls through to
            ``run_ocr`` cleanly.
        """
        if self.store is None:
            return None
        try:
            from ...api._page_content import load_page_from_store as _load_page_from_store

            proj_uuid = _project_uuid_for(self.project.project_id)
            proj_agg = self.store.get_project(proj_uuid)
            page_ids = proj_agg.record.page_ids
            if page_index < 0 or page_index >= len(page_ids):
                return None
            page_id = page_ids[page_index]
            if page_id == _NIL_PAGE_ID:
                # Reserved gap slot (a higher index was OCR'd first); this index
                # has no stored page yet — fall through to run_ocr.
                return None

            page_obj = _load_page_from_store(self.store, page_id)
            if page_obj is None:
                return None

            # Stamp the page_id so subsequent event-store mutations (saves,
            # refines) target this aggregate without a fresh lookup.
            object.__setattr__(page_obj, "_labeler_page_id", page_id)
            return PageLoadOutcome(
                page_index=page_index,
                source=PageSource.FILESYSTEM,
                payload=page_obj,
            )
        except LegacyTypographyPayloadError:
            # Removed review data must never be mistaken for a cache miss: the
            # caller must stop instead of replacing it with a fresh OCR result.
            raise
        except Exception as exc:  # pragma: no cover - defensive fall-through
            # WARNING not DEBUG: in production (INFO default), a corrupt/truncated
            # blob or deserialization error must be visible so operators can
            # distinguish a cache miss from silent data loss.  Fall-through to
            # re-OCR is still correct; only the silence was the problem.
            logger.warning(
                "load_labeled: store reload failed for index=%s: %s — falling through to re-OCR",
                page_index,
                exc,
            )
            return None

    def load_cached(self, page_index: int) -> PageLoadOutcome | None:
        """STUB: cached lane retired (M5b). Returns None — labeled lane handles reload."""
        return None

    def run_ocr(
        self,
        page_index: int,
        *,
        edited_image_bytes: bytes | None = None,
        page_kind: PageKind | None = None,
    ) -> PageLoadOutcome:
        if page_index < 0 or page_index >= len(self.project.image_paths):
            raise IndexError(
                f"page_index {page_index} out of range (total_pages={len(self.project.image_paths)})"
            )
        source_path = (
            self.image_path_resolver(page_index)
            if self.image_path_resolver is not None
            else self.project.image_paths[page_index]
        )

        # Lane A / Task A4: when the caller supplies the post-erase edited image
        # bytes (legacy "Reload OCR (Edited)"), OCR against those instead of the
        # pristine on-disk source. The bytes are materialised to a temp file
        # alongside the source so the source_identifier / filename is preserved.
        _tmp_dir: tempfile.TemporaryDirectory[str] | None = None
        if edited_image_bytes is not None:
            _tmp_dir = tempfile.TemporaryDirectory()
            image_path = Path(_tmp_dir.name) / source_path.name
            image_path.write_bytes(edited_image_bytes)
        else:
            image_path = source_path
            if not image_path.exists():
                raise PageImageNotFoundError(f"Page image not found on disk: {image_path}")

        try:
            return self._run_ocr_on_path(
                page_index,
                image_path,
                page_kind=page_kind,
                image_is_edited=edited_image_bytes is not None,
            )
        finally:
            if _tmp_dir is not None:
                _tmp_dir.cleanup()

    def _run_ocr_on_path(
        self,
        page_index: int,
        image_path: Path,
        *,
        page_kind: PageKind | None = None,
        image_is_edited: bool = False,
    ) -> PageLoadOutcome:
        """Run OCR against a concrete on-disk image path (Lane A / A4 seam).

        Split out of ``run_ocr`` so the edited-image temp-file path and the
        pristine source path share one code path; ``run_ocr`` owns the temp
        directory lifecycle.
        """
        if self.style_model is not None:
            predictor = self.predictor_cache.get_or_create(
                self.detection_key,
                self.recognition_key,
                self.hf_revision,
                style_model=self.style_model,
            )
        else:
            predictor = self.predictor_cache.get_or_create(
                self.detection_key, self.recognition_key, self.hf_revision
            )

        # Lazy import — keeps test collection torch-free; matches the
        # pattern in core/ocr/predictor._build.
        document_module = importlib.import_module("pdomain_book_tools.ocr.document")
        # pdomain-book-tools ≥0.17.1 returns (Document, rotation_degrees) as a
        # tuple; older versions returned Document directly. Unpack defensively.
        #
        # auto_rotate=False — parity-audit C28 link 4: book-tools defaults to
        # auto_rotate=True, which probes 90/180/270 and returns the Document in
        # the internally DE-ROTATED image space. That silently undoes a manual
        # rotate (the rotate job rotates pixels on disk, then re-OCRs; the
        # internal probe rotates them right back for OCR purposes), so served
        # word bboxes land in the pre-rotate coordinate space and misalign with
        # the on-disk image. Loader contract: OCR coordinates are ALWAYS in the
        # on-disk pixel space; rotation is an explicit pixels-first operation
        # (rotate_page / auto_rotate_all jobs), never an implicit OCR-time
        # coordinate transform.
        ocr_result = document_module.Document.from_image_ocr_via_doctr(
            image_path,
            source_identifier=image_path.name,
            predictor=predictor,
            auto_rotate=False,
        )
        doc = ocr_result[0] if isinstance(ocr_result, tuple) else ocr_result
        # Legacy parity (ocr_service.py:80, page_operations.py:351):
        # ``Document`` produced from a single image has exactly one
        # ``Page`` at ``pages[0]``.
        page_obj: Page = doc.pages[0]

        # Attach the cv2 image + reorganize the page (Lane A / Task A1,
        # legacy parity: operations/ocr/page_operations.py:305-355). Without
        # the image attached, ``word.refine_bbox(page.cv2_numpy_page_image)``
        # has nothing to refine against. ``reorganize_page`` re-derives the
        # paragraph/line/word hierarchy from the freshly OCR'd boxes.
        cv2_image: Any = None
        try:
            import cv2

            cv2_image = cv2.imread(str(image_path))
            if cv2_image is not None:
                object.__setattr__(page_obj, "cv2_numpy_page_image", cv2_image)
            reorganize = getattr(page_obj, "reorganize_page", None)
            if callable(reorganize):
                reorganize()
        except Exception as exc:  # pragma: no cover - defensive
            logger.warning(
                "cv2 image attach / reorganize failed for index=%s name=%s: %s",
                page_index,
                image_path.name,
                exc,
            )

        _attach_style_predictions(
            page_obj=page_obj,
            predictor=predictor,
            cv2_image=cv2_image,
            page_index=page_index,
            project_root=self.project.project_root,
            style_model=self.style_model,
        )

        # Ground-truth injection (legacy parity:
        # pd-ocr-labeler/operations/ocr/page_operations.py:363-364 +
        # state/project_state.py:709-719). Look up GT for the image
        # filename from project.ground_truth_map; if non-empty, call
        # page.add_ground_truth(gt_text). Skip on None / "" per
        # legacy ``if ground_truth_string:``. Done BEFORE the auto-
        # cache-write so the cached envelope captures the GT-augmented
        # page (matches legacy ordering: gt is injected inside the
        # page parser before the auto-save block in project_state.py).
        gt_text = find_ground_truth_text(image_path.name, self.project.ground_truth_map)
        if gt_text:
            try:
                page_obj.add_ground_truth(gt_text)
            except Exception as exc:  # pragma: no cover - defensive
                # Legacy doesn't guard this call, but a defensive
                # try/except keeps a malformed GT from breaking the
                # OCR result. Log and continue.
                logger.warning(
                    "GT injection failed for index=%s name=%s: %s",
                    page_index,
                    image_path.name,
                    exc,
                )

        # pdomain-ocr-synth's docs/specs/2026-09-17-page-kind-review-design.md
        # "Re-OCR and rotation keep the confirmed kind": a fresh Page has no
        # page_kind by default, so reload OCR, rotation, and auto-rotate-all
        # would otherwise silently drop a confirmed kind. The kind must be on
        # the page before the event-store write below, not added afterwards,
        # so it is part of the same saved content — never a second write.
        page_obj.page_kind = page_kind

        # Event-store write: persist OCR result as OcrCompleted event.
        # A write failure raises: a page with no stored id looks loaded but
        # loses every later edit on restart.
        # After a successful write, the returned PageLoadOutcome carries
        # the ``page_id`` from the aggregate so callers can stamp it on
        # ``PageState.page_id`` for subsequent event-store mutations.
        publish: OcrPublish | None = None
        if self.store is not None:
            image_bytes = image_path.read_bytes()
            agg = _ingest_ocr_result(
                page=page_obj,
                image_bytes=image_bytes,
                page_index=page_index,
                store=self.store,
                project=self.project,
                image_is_edited=image_is_edited,
                publish=False,
                exchange_identity=ocr_exchange_identity(
                    engine="local_doctr",
                    detection_key=self.detection_key,
                    recognition_key=self.recognition_key,
                    hf_revision=self.hf_revision,
                    image_width=page_obj.width,
                    image_height=page_obj.height,
                ),
            )
            # Stamp the page_id from the aggregate onto the page object
            # so callers can transfer it to PageState.page_id.
            # Use setattr to avoid basedpyright reportAttributeAccessIssue on
            # the typed Page class — this is a dynamic sidecar attr, not a
            # part of the Page API.
            object.__setattr__(page_obj, "_labeler_page_id", agg.record.page_id)
            publish = partial(
                _publish_ocr_result,
                aggregate=agg,
                page=page_obj,
                page_index=page_index,
                store=self.store,
                project=self.project,
            )
            logger.debug(
                "run_ocr: wrote OCR result to event store page_id=%s page=%d",
                agg.record.page_id,
                page_index,
            )

        return PageLoadOutcome(
            page_index=page_index,
            source=PageSource.OCR,
            payload=page_obj,
            publish=publish,
        )

    # ── auto-cache-write helper ──────────────────────────────────────

    def _build_ocr_provenance(self) -> None:
        """STUB: EnvelopeOCRProvenance is retired (M5b). Provenance is in PageAggregate."""
        return

    def _write_cached_envelope(self, page_index: int, page_obj: Any) -> None:
        """STUB: cached-lane envelope write retired (M5b). No-op."""
        pass  # pragma: no cover


__all__ = [
    "LocalDoctrOCR",
    "LocalDoctrPageLoader",
]
