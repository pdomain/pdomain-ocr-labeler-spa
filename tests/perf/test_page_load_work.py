"""Pytest wrapper for the deterministic page GET cache work budget."""

from __future__ import annotations

from tests.perf.page_load_work import measure


def test_page_get_cache_and_drift_hash_budget() -> None:
    """Warm page GETs do zero extra loader calls or SHA-256 hashes; 1-file change hashes once."""
    counts = measure(page_count=5, warm_rounds=5)
    assert counts == {
        "cold.drift_hashes": 5,
        "cold.loader_calls": 5,
        "cold.ocr_calls": 0,
        "one_file_change.drift_hashes": 1,
        "warm.drift_hashes": 0,
        "warm.loader_calls": 0,
    }
