"""Retention of verdict receipts is bounded by the consumer's durable floor."""
import json

import pytest

from cascade_compression import verdict_receipts
from cascade_compression.verdict_receipts import append, lookup, open_store, prune


class Store:
    def __init__(self, tmp_path):
        self._state_file = str(tmp_path / "state.json")
        self._verdict_mode = "strict"
        self._verdict_store_id = None


def receipt(key, written_ts, verdict="FAILS"):
    return dict(entry_id=key, written_ts=written_ts, verdict=verdict, domain="kubernetes")


@pytest.fixture
def store(tmp_path):
    bridge = Store(tmp_path)
    with open_store(bridge, "kubernetes", write=True) as db:
        assert db is not None
    return bridge


def fill(bridge, rows):
    with open_store(bridge, "kubernetes", write=True) as db:
        append(db, {key: receipt(key, ts) for key, ts in rows})
        return {key: lookup(db, key) for key, _ in rows}


def remaining(bridge):
    with open_store(bridge, "kubernetes", write=True) as db:
        return sorted(r[0] for r in db.execute("SELECT entry_id FROM receipts"))


def test_prune_drops_only_receipts_behind_the_watermark(store):
    fill(store, [("a", 1_000), ("b", 2_000), ("c", 5_000)])
    with open_store(store, "kubernetes", write=True) as db:
        assert prune(db, 5_000, margin_ms=0) == 2
        assert lookup(db, "a") is None and lookup(db, "c")["verdict"] == "FAILS"
    assert remaining(store) == ["c"]


def test_prune_keeps_the_whole_margin_ahead_of_the_floor(store):
    fill(store, [("a", 1_000), ("b", 4_000), ("c", 5_000)])
    with open_store(store, "kubernetes", write=True) as db:
        assert prune(db, 5_000, margin_ms=1_000) == 1
    assert remaining(store) == ["b", "c"]


def test_prune_is_batched_and_drains_over_successive_polls(store):
    fill(store, [(f"k{i}", 1_000 + i) for i in range(10)])
    with open_store(store, "kubernetes", write=True) as db:
        assert prune(db, 100_000, margin_ms=0, max_rows=4) == 4
        assert prune(db, 100_000, margin_ms=0, max_rows=4) == 4
        assert prune(db, 100_000, margin_ms=0, max_rows=4) == 2
        assert prune(db, 100_000, margin_ms=0, max_rows=4) == 0
        assert db.execute("SELECT COUNT(*) FROM receipts").fetchone()[0] == 0


def test_prune_ignores_absent_or_unproven_floors(store):
    fill(store, [("a", 1_000), ("b", 5_000)])
    with open_store(store, "kubernetes", write=True) as db:
        for floor in (None, 0, "", 500, "not-a-number", -1):
            assert prune(db, floor, margin_ms=0) == 0
    assert remaining(store) == ["a", "b"]


def test_prune_without_a_store_is_a_no_op():
    assert prune(None, 100_000) == 0


def test_pruned_store_keeps_its_identity_binding(store):
    fill(store, [("a", 1_000)])
    with open_store(store, "kubernetes", write=True) as db:
        store_id = store._verdict_store_id
        prune(db, 100_000, margin_ms=0)
        assert db.execute("SELECT store_id FROM identity WHERE singleton=1").fetchone()[0] == store_id
    with open_store(store, "kubernetes") as db:
        assert db is not None
        assert db.execute("SELECT COUNT(*) FROM receipts").fetchone()[0] == 0


def test_retention_month_is_a_ceiling_not_a_multiplier(store, monkeypatch):
    fill(store, [("a", 1_000), ("b", 5_000)])
    monkeypatch.setenv("CASCADE_VERDICT_RECEIPT_MARGIN_MS", str(verdict_receipts.MAX_MARGIN_MS * 40))
    with open_store(store, "kubernetes", write=True) as db:
        assert prune(db, 5_000) == 0
    assert remaining(store) == ["a", "b"]
