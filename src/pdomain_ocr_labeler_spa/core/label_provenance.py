"""Train-only ``llm_silver`` labels, kept apart from human-gold eval pages.

Review writes append one JSONL record under ``.pd-pages/label-provenance.jsonl``.
The page's tier is the fold of those records. ``llm_silver`` and ``mixed``
pages export only to ``train``. A page sealed as ``validation`` or ``test``
stays ``human_gold`` and refuses a non-gold review write.

Older lines without ``eval_role`` still load. A missing tier, or a tier this
reader does not know, fails closed so an unknown line cannot be treated as
human gold. Append-only writes leave unknown keys on earlier lines in place.
"""

from __future__ import annotations

import fcntl
import json
import os
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from contextvars import ContextVar, Token
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal

ProvenanceTier = Literal["human_gold", "llm_silver", "mixed"]
DatasetSplit = Literal["train", "validation", "test"]

_TIERS: frozenset[str] = frozenset({"human_gold", "llm_silver", "mixed"})
_SPLITS: frozenset[str] = frozenset({"train", "validation", "test"})
_EVAL_SPLITS: frozenset[str] = frozenset({"validation", "test"})
_LOG_NAME = Path(".pd-pages") / "label-provenance.jsonl"
_TOKEN_LIMIT = 128

_current_review: ContextVar[ReviewWrite | None] = ContextVar("pdomain_label_review", default=None)


class ProvenanceIsolationError(ValueError):
    """A review write or export would mix llm_silver into a human-gold eval set."""


@dataclass(frozen=True)
class ReviewWrite:
    """Who is writing, and which tier this write claims."""

    actor: str
    provenance_tier: ProvenanceTier
    eval_role: DatasetSplit | None = None

    def node_extra(self) -> dict[str, str]:
        """Fields stored on a page provenance node beside any existing extra."""
        payload = {"actor": self.actor, "provenance_tier": self.provenance_tier}
        if self.eval_role is not None:
            payload["eval_role"] = self.eval_role
        return payload


@dataclass(frozen=True)
class PageProvenance:
    """Folded label provenance for one page."""

    page_index: int
    actor: str | None
    provenance_tier: ProvenanceTier | None
    eval_role: DatasetSplit | None


@dataclass(frozen=True)
class ExportPlan:
    """Dataset tier written onto one project's ``DoctrExportManifest`` entry."""

    provenance_tier: ProvenanceTier
    train_only: bool
    dataset_split: DatasetSplit
    actor: str
    pages: tuple[PageProvenance, ...]

    def manifest_fields(self) -> dict[str, object]:
        """Project-entry fields the shared manifest model does not know."""
        return {
            "actor": self.actor,
            "provenance_tier": self.provenance_tier,
            "train_only": self.train_only,
            "dataset_split": self.dataset_split,
            "pages": [
                {
                    "page_index": page.page_index,
                    "actor": page.actor or self.actor,
                    "provenance_tier": page.provenance_tier or "human_gold",
                    "eval_role": page.eval_role or self.dataset_split,
                }
                for page in self.pages
            ],
        }


def current_review_write() -> ReviewWrite:
    """The write bound to this request, or a human-gold write when unbound."""
    found = _current_review.get()
    if found is None:
        return ReviewWrite(actor="human", provenance_tier="human_gold")
    return found


def push_review_write(write: ReviewWrite) -> Token[ReviewWrite | None]:
    """Bind ``write`` until :func:`reset_review_write`."""
    return _current_review.set(write)


def reset_review_write(token: Token[ReviewWrite | None]) -> None:
    """Restore the review write that was current before ``token``."""
    _current_review.reset(token)


def review_write_from_headers(headers: Mapping[str, str]) -> ReviewWrite:
    """Read ``x-label-actor``, ``x-provenance-tier``, and ``x-eval-role``.

    Absent actor and tier headers mean a human gold write. An absent eval
    role leaves the page's current role unchanged.
    """
    actor = _token(headers.get("x-label-actor", "human"), field="actor")
    tier = _tier(headers.get("x-provenance-tier", "human_gold"))
    role_raw = headers.get("x-eval-role")
    role = None if role_raw is None or role_raw == "" else _split(role_raw)
    return ReviewWrite(actor=actor, provenance_tier=tier, eval_role=role)


def combine_tiers(existing: ProvenanceTier | None, incoming: ProvenanceTier) -> ProvenanceTier:
    """Fold two tiers. Distinct non-empty tiers become ``mixed``."""
    if existing is None or existing == incoming:
        return incoming
    return "mixed"


def admit_review_write(
    *,
    existing: PageProvenance | None,
    incoming: ReviewWrite,
    sealing: bool = False,
) -> tuple[ProvenanceTier, DatasetSplit | None]:
    """Return the tier and eval role to store, or refuse a contaminated eval page.

    An ordinary review write cannot set ``validation`` or ``test``. Only
    ``seal_eval`` does that, and only when the page has no split yet or is
    already in that split.
    """
    current_tier = None if existing is None else existing.provenance_tier
    current_role = None if existing is None else existing.eval_role
    if current_role in _EVAL_SPLITS and not sealing:
        if incoming.provenance_tier != "human_gold":
            raise ProvenanceIsolationError("human-gold eval pages refuse non-gold review writes")
        if incoming.eval_role not in (None, current_role):
            raise ProvenanceIsolationError("a sealed eval page cannot change split")
        new_tier = combine_tiers(current_tier, incoming.provenance_tier)
        if new_tier != "human_gold":
            raise ProvenanceIsolationError("a non-gold page cannot remain in a human-gold eval split")
        return new_tier, current_role
    if sealing:
        if incoming.eval_role not in _EVAL_SPLITS:
            raise ProvenanceIsolationError("only an eval export can seal a page")
        if current_role not in (None, incoming.eval_role):
            raise ProvenanceIsolationError("a sealed eval page cannot change split")
        if incoming.provenance_tier != "human_gold":
            raise ProvenanceIsolationError(
                "llm_silver provenance cannot be placed in a human-gold eval split"
            )
        new_tier = combine_tiers(current_tier, incoming.provenance_tier)
        if new_tier != "human_gold":
            raise ProvenanceIsolationError("a non-gold page cannot remain in a human-gold eval split")
        return new_tier, incoming.eval_role
    if incoming.eval_role in _EVAL_SPLITS:
        raise ProvenanceIsolationError("only an eval export can seal a page")
    new_tier = combine_tiers(current_tier, incoming.provenance_tier)
    new_role = incoming.eval_role if incoming.eval_role is not None else current_role
    if new_tier != "human_gold" and new_role in _EVAL_SPLITS:
        raise ProvenanceIsolationError("a non-gold page cannot remain in a human-gold eval split")
    if new_tier in ("llm_silver", "mixed"):
        new_role = "train"
    return new_tier, new_role


def plan_export(pages: Sequence[PageProvenance], requested: DatasetSplit) -> ExportPlan:
    """Refuse an export that would put silver into eval, or eval into train."""
    for page in pages:
        tier = page.provenance_tier
        role = page.eval_role
        if tier in ("llm_silver", "mixed") and requested != "train":
            raise ProvenanceIsolationError(
                "llm_silver exports are train-only and cannot enter a human-gold eval split"
            )
        if role in _EVAL_SPLITS and requested == "train":
            raise ProvenanceIsolationError(
                "human-gold eval pages stay in their eval split and cannot enter a train export"
            )
        if role in _EVAL_SPLITS and requested != role:
            raise ProvenanceIsolationError("human-gold eval pages cannot move between validation and test")
        if role in _EVAL_SPLITS and tier not in (None, "human_gold"):
            raise ProvenanceIsolationError("human-gold eval pages cannot carry llm_silver provenance")
    dataset_tier = fold_dataset_tier(page.provenance_tier for page in pages)
    if dataset_tier in ("llm_silver", "mixed") and requested != "train":
        raise ProvenanceIsolationError(
            "llm_silver exports are train-only and cannot enter a human-gold eval split"
        )
    actors = {page.actor for page in pages if page.actor}
    if len(actors) == 1:
        actor = next(iter(actors))
    elif not actors:
        actor = "human"
    else:
        actor = "multiple"
    return ExportPlan(
        provenance_tier=dataset_tier,
        train_only=dataset_tier in ("llm_silver", "mixed"),
        dataset_split=requested,
        actor=actor,
        pages=tuple(pages),
    )


def fold_dataset_tier(tiers: Iterable[ProvenanceTier | None]) -> ProvenanceTier:
    """Dataset tier. Unstamped pages do not by themselves make a silver set gold."""
    seen: set[ProvenanceTier] = set()
    for tier in tiers:
        if tier is None:
            continue
        seen.add(tier)
    if not seen or seen == {"human_gold"}:
        return "human_gold"
    if seen == {"llm_silver"}:
        return "llm_silver"
    return "mixed"


def parse_dataset_split(value: object, *, default: DatasetSplit = "train") -> DatasetSplit:
    """Accept a split string. ``None`` uses ``default``."""
    if value is None:
        return default
    if not isinstance(value, str):
        raise ProvenanceIsolationError("dataset_split must be train, validation, or test")
    return _split(value)


class LabelProvenanceLog:
    """Append-only per-project journal of review-write provenance."""

    def __init__(self, project_root: Path) -> None:
        self._path = Path(project_root) / _LOG_NAME

    @property
    def path(self) -> Path:
        """On-disk JSONL path."""
        return self._path

    def page_state(self, page_index: int) -> PageProvenance:
        """Fold every record for ``page_index``."""
        fd = self._lock()
        try:
            return self._fold_unlocked(page_index)
        finally:
            os.close(fd)

    def record(self, *, page_index: int, kind: str, write: ReviewWrite) -> PageProvenance:
        """Admit ``write`` against the current fold, then append it."""
        fd = self._lock()
        try:
            return self._record_unlocked(fd, page_index=page_index, kind=kind, write=write)
        finally:
            os.close(fd)

    @contextmanager
    def review_mutation(self, *, page_index: int, kind: str, write: ReviewWrite) -> Iterator[ReviewWrite]:
        """Admit a journal mutation and record its provenance under the same nonreentrant lock."""
        kind = _token(kind, field="kind")
        fd = self._lock()
        try:
            existing = self._fold_unlocked(page_index)
            tier, role = admit_review_write(existing=existing, incoming=write)
            admitted = ReviewWrite(actor=write.actor, provenance_tier=tier, eval_role=role)
            yield admitted
            self._append_unlocked(fd, page_index=page_index, kind=kind, write=admitted)
        finally:
            os.close(fd)

    def seal_eval(self, pages: Sequence[PageProvenance], split: DatasetSplit, *, actor: str) -> None:
        """Mark exported human-gold pages so a later silver write cannot enter them.

        ``train`` does not seal. The live log decides whether a page is already
        sealed. A caller-supplied ``eval_role`` cannot skip that check.
        """
        if split == "train":
            return
        fd = self._lock()
        try:
            for page in pages:
                live = self._fold_unlocked(page.page_index)
                if page.provenance_tier in ("llm_silver", "mixed") or live.provenance_tier in (
                    "llm_silver",
                    "mixed",
                ):
                    raise ProvenanceIsolationError(
                        "llm_silver exports are train-only and cannot enter a human-gold eval split"
                    )
                if live.eval_role == split:
                    continue
                self._record_unlocked(
                    fd,
                    page_index=page.page_index,
                    kind="eval_seal",
                    write=ReviewWrite(actor=actor, provenance_tier="human_gold", eval_role=split),
                    sealing=True,
                )
        finally:
            os.close(fd)

    def commit_export_page(
        self,
        *,
        page_index: int,
        split: DatasetSplit,
        actor: str,
        write_page: Callable[[], None],
    ) -> None:
        """Re-read the live log, write one page, then seal an eval split.

        The lock covers the read, the file write, and the seal. A freeze
        snapshot is not consulted. ``write_page`` must not call this log:
        the lock is not re-entrant. Train writes are checked and not sealed.
        """
        self.commit_export_pages((page_index,), split=split, actor=actor, publish=lambda _plan: write_page())

    def commit_export_pages(
        self,
        page_indices: Sequence[int],
        *,
        split: DatasetSplit,
        actor: str,
        publish: Callable[[ExportPlan], None],
    ) -> None:
        """Check every page against the live log before publishing and sealing."""
        fd = self._lock()
        try:
            pages = tuple(self._fold_unlocked(index) for index in page_indices)
            plan = plan_export(pages, split)
            if split != "train" and any(page.eval_role not in (None, split) for page in pages):
                raise ProvenanceIsolationError("a sealed eval page cannot change split")
            publish(plan)
            if split != "train":
                for page in pages:
                    if page.eval_role != split:
                        self._record_unlocked(
                            fd,
                            page_index=page.page_index,
                            kind="eval_seal",
                            write=ReviewWrite(actor=actor, provenance_tier="human_gold", eval_role=split),
                            sealing=True,
                        )
        finally:
            os.close(fd)

    def _lock(self) -> int:
        """Exclusive lock covering the read, admit, and append of one update."""
        self._path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(self._path, os.O_RDWR | os.O_CREAT, 0o644)
        fcntl.flock(fd, fcntl.LOCK_EX)
        return fd

    def _fold_unlocked(self, page_index: int) -> PageProvenance:
        tier: ProvenanceTier | None = None
        role: DatasetSplit | None = None
        actor: str | None = None
        sealed: DatasetSplit | None = None
        for record in self._read():
            if record.page_index != page_index:
                continue
            tier = combine_tiers(tier, record.provenance_tier)
            actor = record.actor
            if record.eval_role in ("validation", "test"):
                if sealed is not None and sealed != record.eval_role:
                    raise ProvenanceIsolationError("a sealed eval page cannot change split")
                sealed = record.eval_role
            elif record.eval_role is not None and sealed is None:
                role = record.eval_role
        if sealed is not None:
            if tier not in (None, "human_gold"):
                raise ProvenanceIsolationError("a sealed human-gold eval page contains non-gold provenance")
            role = sealed
        elif tier in ("llm_silver", "mixed"):
            role = "train"
        return PageProvenance(
            page_index=page_index,
            actor=actor,
            provenance_tier=tier,
            eval_role=role,
        )

    def _record_unlocked(
        self,
        fd: int,
        *,
        page_index: int,
        kind: str,
        write: ReviewWrite,
        sealing: bool = False,
    ) -> PageProvenance:
        existing = self._fold_unlocked(page_index)
        folded_tier, new_role = admit_review_write(existing=existing, incoming=write, sealing=sealing)
        stored = ReviewWrite(actor=write.actor, provenance_tier=folded_tier, eval_role=new_role)
        self._append_unlocked(fd, page_index=page_index, kind=kind, write=stored)
        return self._fold_unlocked(page_index)

    def _append_unlocked(self, fd: int, *, page_index: int, kind: str, write: ReviewWrite) -> None:
        payload = {
            "page_index": page_index,
            "kind": _token(kind, field="kind"),
            "actor": write.actor,
            "provenance_tier": write.provenance_tier,
            "eval_role": write.eval_role,
            "recorded_at": datetime.now(UTC).isoformat(),
        }
        line = (json.dumps(payload, sort_keys=True) + "\n").encode("utf-8")
        os.lseek(fd, 0, os.SEEK_END)
        os.write(fd, line)
        os.fsync(fd)

    def _read(self) -> list[_StoredRecord]:
        if not self._path.exists():
            return []
        records: list[_StoredRecord] = []
        with self._path.open("r", encoding="utf-8") as handle:
            for line_number, line in enumerate(handle, start=1):
                stripped = line.strip()
                if not stripped:
                    continue
                try:
                    loaded = json.loads(stripped)
                except json.JSONDecodeError as exc:
                    raise ProvenanceIsolationError(
                        f"corrupt label provenance log at line {line_number}"
                    ) from exc
                records.append(_parse_stored(loaded, line_number=line_number))
        return records


@dataclass(frozen=True)
class _StoredRecord:
    page_index: int
    kind: str
    actor: str
    provenance_tier: ProvenanceTier
    eval_role: DatasetSplit | None


def _parse_stored(loaded: object, *, line_number: int) -> _StoredRecord:
    if not isinstance(loaded, dict):
        raise ProvenanceIsolationError(f"corrupt label provenance log at line {line_number}")
    page_index = loaded.get("page_index")
    tier_raw = loaded.get("provenance_tier")
    actor_raw = loaded.get("actor", "human")
    role_raw = loaded.get("eval_role")
    kind_raw = loaded.get("kind", "review")
    if isinstance(page_index, bool) or not isinstance(page_index, int):
        raise ProvenanceIsolationError(f"corrupt label provenance log at line {line_number}")
    if not isinstance(tier_raw, str) or tier_raw not in _TIERS:
        raise ProvenanceIsolationError(f"corrupt label provenance log at line {line_number}")
    if not isinstance(actor_raw, str) or not isinstance(kind_raw, str):
        raise ProvenanceIsolationError(f"corrupt label provenance log at line {line_number}")
    role: DatasetSplit | None
    if role_raw is None:
        role = None
    elif isinstance(role_raw, str) and role_raw in _SPLITS:
        role = _split(role_raw)
    else:
        raise ProvenanceIsolationError(f"corrupt label provenance log at line {line_number}")
    tier: ProvenanceTier = _tier(tier_raw)
    return _StoredRecord(
        page_index=page_index,
        kind=kind_raw,
        actor=actor_raw,
        provenance_tier=tier,
        eval_role=role,
    )


def _token(value: str, *, field: str) -> str:
    if not value or len(value) > _TOKEN_LIMIT or any(char in value for char in "\r\n\x00"):
        raise ProvenanceIsolationError(f"invalid {field}")
    return value


def _tier(value: str) -> ProvenanceTier:
    if value == "human_gold":
        return "human_gold"
    if value == "llm_silver":
        return "llm_silver"
    if value == "mixed":
        return "mixed"
    raise ProvenanceIsolationError("provenance_tier must be human_gold, llm_silver, or mixed")


def _split(value: str) -> DatasetSplit:
    if value == "train":
        return "train"
    if value == "validation":
        return "validation"
    if value == "test":
        return "test"
    raise ProvenanceIsolationError("dataset_split must be train, validation, or test")


@contextmanager
def stored_review_mutation(
    *,
    store: object,
    page_index: int | None,
    kind: str,
    review: ReviewWrite | None,
) -> Iterator[ReviewWrite | None]:
    """Hold the provenance lock across a stamped store write, or allow an unstamped save."""
    if review is None:
        yield None
        return
    if page_index is None:
        raise ProvenanceIsolationError("review provenance requires a page index")
    project_dir = getattr(store, "project_dir", None)
    if not isinstance(project_dir, Path):
        raise ProvenanceIsolationError("review provenance requires a project directory")
    with LabelProvenanceLog(project_dir).review_mutation(
        page_index=page_index, kind=kind, write=review
    ) as stamp:
        yield stamp


def merge_node_extra(existing: object, write: ReviewWrite) -> dict[str, object]:
    """Keep an existing provenance-node extra map and add this write's fields."""
    merged: dict[str, object] = {}
    if isinstance(existing, dict):
        merged = {key: value for key, value in existing.items() if isinstance(key, str)}
    merged.update(write.node_extra())
    return merged


__all__ = [
    "DatasetSplit",
    "ExportPlan",
    "LabelProvenanceLog",
    "PageProvenance",
    "ProvenanceIsolationError",
    "ProvenanceTier",
    "ReviewWrite",
    "admit_review_write",
    "combine_tiers",
    "current_review_write",
    "fold_dataset_tier",
    "merge_node_extra",
    "parse_dataset_split",
    "plan_export",
    "push_review_write",
    "reset_review_write",
    "review_write_from_headers",
    "stored_review_mutation",
]
