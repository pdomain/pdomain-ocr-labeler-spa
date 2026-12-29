"""Integration tests for glyph annotation routes — plan Tasks 2 and 3.

Covers: B-GLYPH-005

Covers the HTTP surface of M11 glyph review:

- ``POST .../words/{li}/{wi}/glyph-annotations`` (set / clear)
- ``POST .../words/{li}/{wi}/accept-prediction``
- ``POST .../pages/{idx}/glyph-bulk-mark`` (dry-run + apply)
- GT update still rejects raw ligature/long-s codepoints (spec §10)

Plus the durable-persistence half of Task 3: annotations set through these
routes (single-word and bulk) must survive a fresh-store reload — the same
"restart simulation" pattern used by ``test_char_sidecar_store_roundtrip.py``
and ``test_validation_persist_round_trip.py``.

Spec: ``specs/20-glyph-annotations.md`` §6.
Issue: ``docs/issues/2026-07-21-glyph-m11-usable-path-incomplete.md``.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any
from uuid import UUID, uuid4

import pytest
from fastapi.testclient import TestClient
from pdomain_book_contracts.ocr.glyph_annotations import LigatureKind
from pdomain_book_tools.ocr.page import Page
from pdomain_ops.page_aggregate import PageAggregate
from pdomain_ops.pages import PageRecord

from pdomain_ocr_labeler_spa.api._page_content import load_page_from_store
from pdomain_ocr_labeler_spa.bootstrap import build_app
from pdomain_ocr_labeler_spa.core.labeler_sidecars import LabelerSidecars, sidecars_from_page
from pdomain_ocr_labeler_spa.core.page_state import PageLoadOutcome, PageSource
from pdomain_ocr_labeler_spa.core.persistence.page_store import LabelerPageStore
from pdomain_ocr_labeler_spa.core.project_state import PageState
from pdomain_ocr_labeler_spa.settings import Settings
from tests.stored_page_id import give_stored_page_id

if TYPE_CHECKING:
    from collections.abc import Callable

# ── Stub page (in-session, no durable store needed) ─────────────────────────


@dataclass
class _StubBBox:
    minX: int = 0  # noqa: N815
    minY: int = 0  # noqa: N815
    maxX: int = 10  # noqa: N815
    maxY: int = 10  # noqa: N815


@dataclass
class _StubWord:
    text: str = "word"
    ground_truth_text: str = "word"
    text_style_labels: list[str] = field(default_factory=list)
    word_components: list[str] = field(default_factory=list)
    word_labels: list[str] = field(default_factory=list)
    is_validated: bool = False
    bounding_box: _StubBBox = field(default_factory=_StubBBox)


@dataclass
class _StubLine:
    words: list[_StubWord] = field(default_factory=list)

    @property
    def text(self) -> str:
        return " ".join(w.text for w in self.words)


@dataclass
class _StubPage:
    lines_: list[_StubLine] = field(default_factory=list)

    @property
    def lines(self) -> list[_StubLine]:
        return self.lines_

    @property
    def paragraphs(self) -> list[Any]:
        return []

    @property
    def words(self) -> list[_StubWord]:
        """Flat list of words across all lines — mirrors ``Page.words``.

        Needed by ``save_page``'s glyph-review-gate word count
        (``_resolve_page_object_for_pages(pstate).words``).
        """
        return [w for line in self.lines_ for w in line.words]


def _make_settings(tmp_path: Path, **overrides: object) -> Settings:
    base: dict[str, object] = {
        "host": "127.0.0.1",
        "port": 8080,
        "config_root": tmp_path / "config",
        "data_root": tmp_path / "data",
        "cache_root": tmp_path / "cache",
        "mode": "api_only",
    }
    base.update(overrides)
    return Settings(**base)  # type: ignore[arg-type]


@pytest.fixture
def projects_root(tmp_path: Path) -> Path:
    root = tmp_path / "projects"
    root.mkdir()
    proj = root / "book1"
    proj.mkdir()
    (proj / "001.png").write_bytes(b"\x00")
    return root


def _seed_stub_page_state(client: TestClient, *, page: _StubPage) -> PageState:
    """Inject a populated in-session ``PageState`` (a stored id, no stored content)."""
    project_state = client.app.state.project_state  # type: ignore[attr-defined]
    outcome = PageLoadOutcome(page_index=0, source=PageSource.OCR, payload=page)
    pstate = PageState(page_index=0, page_record=outcome)
    pstate.generation = 1
    pstate.last_saved_generation = 0
    give_stored_page_id(client.app.state.page_store, pstate)  # type: ignore[attr-defined]  # Starlette state is untyped
    project_state._page_states[0] = pstate
    return pstate


@pytest.fixture
def seeded_client(tmp_path: Path, projects_root: Path) -> Iterator[TestClient]:
    """TestClient with book1 loaded and page 0 seeded: line0 = ['victor', 'plain']."""
    settings = _make_settings(tmp_path, source_projects_root=projects_root)
    app = build_app(settings)
    with TestClient(app) as c:
        resp = c.post("/api/projects/load", json={"project_root": str(projects_root / "book1")})
        assert resp.status_code == 200, resp.text
        page = _StubPage(
            lines_=[
                _StubLine(
                    words=[
                        _StubWord(text="victor", ground_truth_text="victor"),
                        _StubWord(text="plain", ground_truth_text="plain"),
                    ]
                )
            ]
        )
        _seed_stub_page_state(c, page=page)
        yield c


@contextmanager
def _seeded_client_with_gate(
    tmp_path: Path, projects_root: Path, *, glyph_review_required: bool
) -> Iterator[TestClient]:
    """Same fixture as ``seeded_client``, but with an explicit ``config.yaml``.

    ``AppConfig`` (and ``glyph_review_required``) is read once at
    ``build_app`` time (``bootstrap.build_app`` → ``load_config``), so the
    gate has to be written to disk *before* the app is built — a
    ``dependency_overrides`` swap after the fact would not exercise the real
    ``get_app_config`` wiring the route depends on.
    """
    config_root = tmp_path / "config"
    config_root.mkdir(parents=True, exist_ok=True)
    (config_root / "config.yaml").write_text(
        f"glyph_review_required: {glyph_review_required}\n", encoding="utf-8"
    )
    settings = _make_settings(tmp_path, source_projects_root=projects_root, config_root=config_root)
    app = build_app(settings)
    with TestClient(app) as c:
        resp = c.post("/api/projects/load", json={"project_root": str(projects_root / "book1")})
        assert resp.status_code == 200, resp.text
        page = _StubPage(
            lines_=[
                _StubLine(
                    words=[
                        _StubWord(text="victor", ground_truth_text="victor"),
                        _StubWord(text="plain", ground_truth_text="plain"),
                    ]
                )
            ]
        )
        _seed_stub_page_state(c, page=page)
        yield c


def _word_match(body: dict[str, Any], *, line: int = 0, word: int = 0) -> dict[str, Any]:
    lm = body["line_matches"][line]
    wm: dict[str, Any] = lm["word_matches"][word]
    return wm


_CT_MARK = {
    "annotations": {
        "ligatures": [{"kind": "ct", "char_span": [2, 4]}],
        "long_s_positions": [],
        "swash": False,
        "source": "human",
    }
}


# ── set-glyph-annotations ────────────────────────────────────────────────


def test_set_glyph_annotations_ct_mark_visible_in_response(seeded_client: TestClient) -> None:
    """Setting a CT mark on word 0/0 is visible on the very same response."""
    resp = seeded_client.post(
        "/api/projects/book1/pages/0/words/0/0/glyph-annotations",
        json=_CT_MARK,
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    wm = _word_match(body)
    assert wm["glyph_annotations"] is not None
    assert wm["glyph_annotations"]["ligatures"][0]["kind"] == "ct"
    assert wm["glyph_annotations"]["source"] == "human"
    # Untouched sibling word stays unreviewed.
    assert _word_match(body, word=1)["glyph_annotations"] is None
    assert body["generation"] == 2  # bumped from the seeded generation=1


def test_set_glyph_annotations_null_clears_to_unreviewed(seeded_client: TestClient) -> None:
    """``annotations: null`` clears a previously-set mark back to 'not reviewed'."""
    first = seeded_client.post(
        "/api/projects/book1/pages/0/words/0/0/glyph-annotations",
        json=_CT_MARK,
    )
    assert first.status_code == 200, first.text
    assert _word_match(first.json())["glyph_annotations"] is not None

    cleared = seeded_client.post(
        "/api/projects/book1/pages/0/words/0/0/glyph-annotations",
        json={"annotations": None},
    )
    assert cleared.status_code == 200, cleared.text
    assert _word_match(cleared.json())["glyph_annotations"] is None


# ── accept-prediction ─────────────────────────────────────────────────────


def test_accept_prediction_returns_400_when_no_predictions(seeded_client: TestClient) -> None:
    resp = seeded_client.post(
        "/api/projects/book1/pages/0/words/0/0/accept-prediction",
        json={},
    )
    assert resp.status_code == 400, resp.text
    assert resp.json()["error"] == "no_predictions"


def test_accept_prediction_promotes_predictions_to_human_confirmed(seeded_client: TestClient) -> None:
    """Seeded ``glyph_predictions_map`` promotes to a human_confirmed annotation."""
    project_state = seeded_client.app.state.project_state  # type: ignore[attr-defined]
    pstate = project_state.get_page_state(0)
    pstate.glyph_predictions_map["0_0"] = {
        "ligatures": [{"kind": "ct", "char_span": [2, 4]}],
        "long_s_positions": [],
        "swash": False,
        "source": "predicted",
    }

    resp = seeded_client.post(
        "/api/projects/book1/pages/0/words/0/0/accept-prediction",
        json={},
    )
    assert resp.status_code == 200, resp.text
    wm = _word_match(resp.json())
    assert wm["glyph_annotations"] is not None
    assert wm["glyph_annotations"]["source"] == "human_confirmed"
    assert wm["glyph_annotations"]["ligatures"][0]["kind"] == "ct"


# ── glyph-bulk-mark ────────────────────────────────────────────────────────


def test_glyph_bulk_mark_dry_run_returns_preview_without_mutating(seeded_client: TestClient) -> None:
    resp = seeded_client.post(
        "/api/projects/book1/pages/0/glyph-bulk-mark",
        json={"recipe": "ct_substring", "dry_run": True},
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["affected_word_ids"] == ["0_0"]
    assert body["skipped_word_ids"] == []
    assert body["page"] is None  # dry-run does not mutate or return a page

    # Confirm no mutation happened: a subsequent GET shows no annotations.
    follow_up = seeded_client.get("/api/projects/book1/pages/0")
    assert follow_up.status_code == 200, follow_up.text
    assert _word_match(follow_up.json())["glyph_annotations"] is None


def test_glyph_bulk_mark_apply_stamps_words_and_bumps_generation(seeded_client: TestClient) -> None:
    resp = seeded_client.post(
        "/api/projects/book1/pages/0/glyph-bulk-mark",
        json={"recipe": "ct_substring", "dry_run": False},
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["affected_word_ids"] == ["0_0"]
    assert body["page"] is not None
    wm = _word_match(body["page"])
    assert wm["glyph_annotations"] is not None
    assert wm["glyph_annotations"]["ligatures"][0]["kind"] == "ct"
    assert body["page"]["generation"] == 2  # bumped from the seeded generation=1


# ── GT update still rejects raw glyph codepoints (spec §10) ────────────────


def test_update_word_gt_rejects_ligature_codepoints(seeded_client: TestClient) -> None:
    """Spec §10: raw ligature codepoints in GT text get 400 ``validation_error``."""
    fi_ligature = chr(0xFB01)  # LATIN SMALL LIGATURE FI — via chr(), see below.
    resp = seeded_client.post(
        "/api/projects/book1/pages/0/words/0/0/gt",
        json={"text": f"{fi_ligature}ction"},
    )
    assert resp.status_code == 400, resp.text
    assert resp.json()["error"] == "validation_error"


def test_update_word_gt_rejects_long_s_codepoint(seeded_client: TestClient) -> None:
    long_s = chr(0x017F)  # LATIN SMALL LETTER LONG S — spelled via chr() to
    # avoid an ambiguous-unicode literal (RUF001) in the source file.
    resp = seeded_client.post(
        "/api/projects/book1/pages/0/words/0/0/gt",
        json={"text": f"plea{long_s}ure"},
    )
    assert resp.status_code == 400, resp.text
    assert resp.json()["error"] == "validation_error"


# ── Durable persistence across a fresh-store reload (Task 3) ───────────────
#
# Mirrors ``test_char_sidecar_store_roundtrip.py``: simulate a restart by
# closing the app and opening a brand-new ``LabelerPageStore`` over the same
# on-disk project dir.


def _bbox(x0: int, y0: int, x1: int, y1: int) -> dict[str, object]:
    return {
        "top_left": {"x": x0, "y": y0},
        "bottom_right": {"x": x1, "y": y1},
        "is_normalized": False,
    }


def _real_word(text: str) -> dict[str, object]:
    return {
        "type": "Word",
        "text": text,
        "ground_truth_text": text,
        "bounding_box": _bbox(0, 0, 10, 10),
        "word_labels": [],
    }


def _real_line(words: list[dict[str, object]]) -> dict[str, object]:
    return {
        "type": "Block",
        "child_type": "WORDS",
        "block_category": "LINE",
        "items": words,
        "bounding_box": _bbox(0, 0, 100, 20),
    }


def _real_para(lines: list[dict[str, object]]) -> dict[str, object]:
    return {
        "type": "Block",
        "child_type": "BLOCKS",
        "block_category": "PARAGRAPH",
        "items": lines,
        "bounding_box": _bbox(0, 0, 100, 40),
    }


def _make_real_page() -> Page:
    """Page with one line: ['victor', 'plain'] — 'victor' contains 'ct'."""
    page_dict = {
        "width": 200,
        "height": 300,
        "page_index": 0,
        "bounding_box": _bbox(0, 0, 200, 300),
        "items": [_real_para([_real_line([_real_word("victor"), _real_word("plain")])])],
    }
    return Page.from_dict(page_dict)


def _reload_settings(tmp_path: Path, *, projects_root: Path) -> Settings:
    return Settings(  # type: ignore[call-arg]
        host="127.0.0.1",
        port=8080,
        config_root=tmp_path / "config",
        data_root=tmp_path / "data",
        cache_root=tmp_path / "cache",
        mode="api_only",
        source_projects_root=projects_root,
    )


def _seed_page_in_store(store: LabelerPageStore, page_id: UUID, page_index: int) -> None:
    record = PageRecord(page_id=page_id, page_index=page_index, source="ocr")
    agg = PageAggregate(record)
    store.save_page(agg)


def _drive_and_reload(
    tmp_path: Path,
    mutate: Callable[[TestClient], None],
) -> LabelerSidecars:
    """Apply *mutate*, then read stamped sidecars from a fresh store reload."""
    projects_root = tmp_path / "projects"
    projects_root.mkdir()
    proj_dir = projects_root / "book1"
    proj_dir.mkdir()
    (proj_dir / "001.png").write_bytes(b"\x89PNG\r\n")

    settings = _reload_settings(tmp_path, projects_root=projects_root)
    app = build_app(settings)

    live_page = _make_real_page()
    page_id = uuid4()

    with TestClient(app) as client:
        resp = client.post("/api/projects/load", json={"project_root": str(proj_dir)})
        assert resp.status_code == 200, f"load failed: {resp.text}"

        live_store: LabelerPageStore | None = getattr(app.state, "page_store", None)
        assert live_store is not None, "app.state.page_store missing after load_project"
        _seed_page_in_store(live_store, page_id, page_index=0)

        project_state = app.state.project_state
        outcome = PageLoadOutcome(page_index=0, source=PageSource.OCR, payload=live_page)
        pstate = PageState(page_index=0, page_record=outcome)
        pstate.generation = 1
        pstate.last_saved_generation = 0
        pstate.page_id = page_id
        project_state._page_states[0] = pstate

        mutate(client)

    fresh_store = LabelerPageStore(project_dir=proj_dir)
    try:
        reloaded = load_page_from_store(fresh_store, page_id)
    finally:
        fresh_store.close()
    assert reloaded is not None, "mutate did not persist a content blob"
    stamped = sidecars_from_page(reloaded)
    assert stamped is not None, "reloaded Page missing stamped _labeler_sidecars"
    return stamped


@pytest.mark.integration
def test_glyph_annotations_populated_persist_across_fresh_store_reload(tmp_path: Path) -> None:
    """Set a CT mark on word 0/0 → restart → the mark is still present.

    Word 0/1 is left untouched — its absence from the reloaded map proves
    the 'not reviewed' tri-state also survives (absent case).
    """

    def mutate(client: TestClient) -> None:
        resp = client.post(
            "/api/projects/book1/pages/0/words/0/0/glyph-annotations",
            json=_CT_MARK,
        )
        assert resp.status_code == 200, f"set_glyph_annotations failed: {resp.text}"

    sidecars = _drive_and_reload(tmp_path, mutate)
    assert sidecars.glyph_annotations_map.get("0_0") == {
        "ligatures": [{"kind": "ct", "char_span": [2, 4]}],
        "long_s_positions": [],
        "swash": False,
        "source": "human",
    }
    assert "0_1" not in sidecars.glyph_annotations_map


@pytest.mark.integration
def test_every_shared_ligature_kind_persists_beside_a_legacy_mark(tmp_path: Path) -> None:
    ligatures = [
        {"kind": "ct", "char_span": [2, 4]},
        *({"kind": kind.value, "char_span": None} for kind in LigatureKind),
    ]
    annotations = {"ligatures": ligatures, "long_s_positions": [], "swash": False, "source": "human"}

    def mutate(client: TestClient) -> None:
        resp = client.post(
            "/api/projects/book1/pages/0/words/0/0/glyph-annotations",
            json={"annotations": annotations},
        )
        assert resp.status_code == 200, f"set_glyph_annotations failed: {resp.text}"
        assert _word_match(resp.json())["glyph_annotations"] == annotations

    sidecars = _drive_and_reload(tmp_path, mutate)
    assert sidecars.glyph_annotations_map.get("0_0") == annotations


@pytest.mark.integration
def test_glyph_annotations_empty_reviewed_persist_across_fresh_store_reload(tmp_path: Path) -> None:
    """'Reviewed, nothing to mark' (empty annotations dict) survives a reload distinctly."""

    def mutate(client: TestClient) -> None:
        resp = client.post(
            "/api/projects/book1/pages/0/words/0/0/glyph-annotations",
            json={
                "annotations": {
                    "ligatures": [],
                    "long_s_positions": [],
                    "swash": False,
                    "source": "human",
                }
            },
        )
        assert resp.status_code == 200, f"set_glyph_annotations failed: {resp.text}"

    sidecars = _drive_and_reload(tmp_path, mutate)
    entry = sidecars.glyph_annotations_map.get("0_0")
    assert entry is not None, "empty-reviewed entry must persist as a present-but-empty dict"
    assert entry["ligatures"] == []
    assert entry["long_s_positions"] == []


@pytest.mark.integration
def test_glyph_annotations_cleared_removes_entry_across_fresh_store_reload(tmp_path: Path) -> None:
    """Setting a mark then clearing it (``annotations: null``) removes it durably."""

    def mutate(client: TestClient) -> None:
        first = client.post(
            "/api/projects/book1/pages/0/words/0/0/glyph-annotations",
            json=_CT_MARK,
        )
        assert first.status_code == 200, first.text
        cleared = client.post(
            "/api/projects/book1/pages/0/words/0/0/glyph-annotations",
            json={"annotations": None},
        )
        assert cleared.status_code == 200, cleared.text

    sidecars = _drive_and_reload(tmp_path, mutate)
    assert "0_0" not in sidecars.glyph_annotations_map


@pytest.mark.integration
def test_glyph_bulk_mark_apply_persists_across_fresh_store_reload(tmp_path: Path) -> None:
    """Bulk-apply must durably persist, same as the single-word route (Task 3)."""

    def mutate(client: TestClient) -> None:
        resp = client.post(
            "/api/projects/book1/pages/0/glyph-bulk-mark",
            json={"recipe": "ct_substring", "dry_run": False},
        )
        assert resp.status_code == 200, f"glyph_bulk_mark apply failed: {resp.text}"

    sidecars = _drive_and_reload(tmp_path, mutate)
    entry = sidecars.glyph_annotations_map.get("0_0")
    assert entry is not None, "bulk-mark apply did not persist to the content blob"
    assert entry["ligatures"][0]["kind"] == "ct"


# ── glyph_review_incomplete save warning (plan Task 8) ──────────────────────
#
# ``AppConfig.glyph_review_required`` gates a save-time advisory warning
# (never a block — spec §4, issue #270). ``seeded_client`` always seeds a
# page with exactly two words (line0 = ['victor', 'plain']), so "N of 2
# word(s) have not been glyph-reviewed" is an exact, not approximate, count.


def test_glyph_review_incomplete_warning_fires_when_a_word_is_unreviewed(
    tmp_path: Path, projects_root: Path
) -> None:
    """Gate on, one of two words marked, save reports the other as unreviewed."""
    with _seeded_client_with_gate(tmp_path, projects_root, glyph_review_required=True) as client:
        marked = client.post(
            "/api/projects/book1/pages/0/words/0/0/glyph-annotations",
            json=_CT_MARK,
        )
        assert marked.status_code == 200, marked.text

        resp = client.post("/api/projects/book1/pages/0/save", json={})
        assert resp.status_code == 200, resp.text
        warnings = resp.json()["warnings"]
        assert warnings == ["glyph_review_incomplete: 1 of 2 word(s) have not been glyph-reviewed"]


def test_glyph_review_incomplete_warning_silent_when_all_words_reviewed(
    tmp_path: Path, projects_root: Path
) -> None:
    """Gate on, both words reviewed (one with marks, one empty) — no warning."""
    with _seeded_client_with_gate(tmp_path, projects_root, glyph_review_required=True) as client:
        marked = client.post(
            "/api/projects/book1/pages/0/words/0/0/glyph-annotations",
            json=_CT_MARK,
        )
        assert marked.status_code == 200, marked.text
        reviewed_empty = client.post(
            "/api/projects/book1/pages/0/words/0/1/glyph-annotations",
            json={
                "annotations": {
                    "ligatures": [],
                    "long_s_positions": [],
                    "swash": False,
                    "source": "human",
                }
            },
        )
        assert reviewed_empty.status_code == 200, reviewed_empty.text

        resp = client.post("/api/projects/book1/pages/0/save", json={})
        assert resp.status_code == 200, resp.text
        assert resp.json()["warnings"] == []


def test_glyph_review_warning_absent_when_gate_disabled(tmp_path: Path, projects_root: Path) -> None:
    """Gate off (default): saving with zero words reviewed emits no warning."""
    with _seeded_client_with_gate(tmp_path, projects_root, glyph_review_required=False) as client:
        resp = client.post("/api/projects/book1/pages/0/save", json={})
        assert resp.status_code == 200, resp.text
        assert resp.json()["warnings"] == []
