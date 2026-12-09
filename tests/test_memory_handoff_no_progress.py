"""A handoff that can move nothing must not pay a snapshot per refusal.

Production incident (cascade-k8s, 2026-12-09). The memory-event spool sat
pinned at its 100,000-row bound with 84,047 audit events behind it. Every
refused ``POST /cascade`` re-entered the backpressure handler, which staged the
handoff, which took the full checkpoint pair around ``transfer_events`` -- on a
45.4 MB JSON / 12.2 MB gzipped snapshot -- and then accepted zero events. Six
such writes per 20 s held the GIL long enough to starve ``/health`` past its
probe deadline.

The rules pinned here:

1. When the store reports a bound exhausted, or a paid attempt already returned
   zero at the identical occupancy, staging skips the snapshot entirely.
2. The pre-removal checkpoint is unchanged whenever events are actually
   removed: the source checkpoint still precedes removal.
3. A skipped attempt is still reported: ``healthy`` stays True (the machinery
   works) while ``blocked``/``deferred`` say nothing is moving, so a saturated
   spool cannot read as a flowing one.
4. Neither skip path marks state dirty, so no phantom pending snapshot is
   created by a refusal that changed nothing.
"""

import json

import pytest

from cascade_compression.bridge import CascadeBridge
from cascade_compression.cascade.protocol import Signal


@pytest.fixture
def bridge(tmp_path, monkeypatch):
    monkeypatch.setenv("CASCADE_STATE_FILE", str(tmp_path / "state.json"))
    monkeypatch.setenv("CASCADE_LLM_QUEUE_FILE", str(tmp_path / "work.sqlite3"))
    monkeypatch.setenv("CASCADE_LEDGER_URL", "")
    b = CascadeBridge(llm_url="http://fixture.invalid")
    b._ledger_url = "https://fixture.invalid"
    try:
        yield b
    finally:
        b.close()


def stage_source(bridge, count=3):
    """Put events in the archive's audit buffer, the handoff's only source."""
    for i in range(count):
        bridge.memory_archive.store(
            Signal(signal_type="fixture", severity="medium",
                   content={"message": f"event-{i}"}))
    assert bridge.memory_archive.pending_event_count() == count


def count_writes(bridge, monkeypatch):
    writes = []
    real = bridge._save_state_locked

    def counting():
        writes.append(1)
        return real()

    monkeypatch.setattr(bridge, "_save_state_locked", counting)
    return writes


def test_a_full_spool_pays_no_snapshot_for_further_refusals(bridge, monkeypatch):
    stage_source(bridge)
    bridge._ledger_memory_store.max_pending = 2
    writes = count_writes(bridge, monkeypatch)

    # The first attempt fills the spool: it removes events, so it owes the
    # checkpoint pair (before the removal, then after it).
    assert bridge._stage_memory_events()
    assert bridge._ledger_memory_store.count() == 2
    assert len(writes) == 2, "a real handoff still checkpoints both sides"

    # The spool is now pinned. Every further refusal must be free.
    for _ in range(5):
        assert bridge._stage_memory_events()
    assert len(writes) == 2, f"a pinned spool wrote {len(writes) - 2} extra times"
    assert bridge._ledger_memory_handoff_deferred == 5
    assert bridge._ledger_memory_handoff_blocked == "rows"


def test_a_blocked_handoff_does_not_mark_state_dirty(bridge, monkeypatch):
    stage_source(bridge)
    bridge._ledger_memory_store.max_pending = 1
    assert bridge._stage_memory_events()
    bridge._save_state()
    gen = bridge._state_gen
    assert not bridge._state_save_pending()

    for _ in range(3):
        assert bridge._stage_memory_events()

    # The refusal advanced nothing, so it must not claim a snapshot is owed.
    assert bridge._state_gen == gen
    assert not bridge._state_save_pending()


def test_a_freed_spool_resumes_the_checkpoint_pair(bridge, monkeypatch):
    stage_source(bridge, count=4)
    bridge._ledger_memory_store.max_pending = 2
    assert bridge._stage_memory_events()
    writes = count_writes(bridge, monkeypatch)

    assert bridge._stage_memory_events()
    assert len(writes) == 0, "still pinned: nothing to checkpoint"

    # The drain acknowledges a row; capacity is the lever, so the next attempt
    # is a real one and pays both sides again.
    sequence = [row.sequence for row in bridge._ledger_memory_store.peek(1)]
    assert bridge._ledger_memory_store.acknowledge(sequence) == 1
    assert bridge._stage_memory_events()
    assert len(writes) == 2
    assert bridge._ledger_memory_handoff_blocked is None
    before = bridge.memory_archive.pending_event_count()
    assert before == 1, "one freed row admits exactly one more event"

    # Freeing one row at a time drains the rest, each move checkpointed.
    while bridge.memory_archive.pending_event_count():
        sequence = [row.sequence for row in bridge._ledger_memory_store.peek(1)]
        bridge._ledger_memory_store.acknowledge(sequence)
        assert bridge._stage_memory_events()
    assert bridge.memory_archive.pending_event_count() == 0
    assert bridge._ledger_memory_store.count() == 2


def test_a_zero_accept_at_fixed_occupancy_is_paid_once(bridge, monkeypatch):
    """An accept forced to return zero cannot bill every retry."""
    stage_source(bridge)
    writes = count_writes(bridge, monkeypatch)
    accept = bridge._ledger_memory_store.accept_memory_prefix

    def nothing(*args):
        return 0

    monkeypatch.setattr(bridge._ledger_memory_store, "accept_memory_prefix", nothing)

    # There is room by both bounds, so the first attempt is real: it pays the
    # pre-removal checkpoint and discovers the zero. That one write is the
    # price of the answer.
    assert bridge._stage_memory_events()
    assert len(writes) == 1
    assert bridge._ledger_memory_handoff_blocked == "unchanged"
    assert bridge._ledger_memory_handoff_healthy is True

    # Identical occupancy, same zero: no further bills.
    for _ in range(4):
        assert bridge._stage_memory_events()
    assert len(writes) == 1
    assert bridge._ledger_memory_handoff_deferred == 5

    # The stall marker is evidence with a pace, not a latch: the event that
    # cannot fit is in the source, so waiting for the store to change would
    # never retry it. Once the pace elapses the attempt is real again.
    monkeypatch.setattr(bridge._ledger_memory_store, "accept_memory_prefix", accept)
    bridge._ledger_memory_handoff_retry = 0.0
    assert bridge._stage_memory_events()
    assert bridge._ledger_memory_handoff_blocked is None
    assert bridge.memory_archive.pending_event_count() == 0


def test_a_failed_handoff_is_not_recorded_as_a_capacity_stall(bridge, monkeypatch):
    """A broken transfer must not look like a full spool."""
    stage_source(bridge)

    def boom(*args):
        raise OSError("synthetic handoff failure")

    monkeypatch.setattr(bridge._ledger_memory_store, "accept_memory_prefix", boom)
    assert bridge._stage_memory_events() is False
    assert bridge._ledger_memory_handoff_failures == 1
    assert bridge._ledger_memory_handoff_healthy is False
    assert bridge._ledger_memory_handoff_stall is None
    assert bridge._ledger_memory_handoff_deferred == 0

    # And a later attempt is still real rather than suppressed by the failure.
    monkeypatch.undo()
    assert bridge._stage_memory_events()
    assert bridge.memory_archive.pending_event_count() == 0


def test_blocked_is_reported_without_claiming_the_handoff_is_unhealthy(bridge):
    stage_source(bridge)
    bridge._ledger_memory_store.max_pending = 1
    assert bridge._stage_memory_events()
    assert bridge._stage_memory_events()

    stats = bridge.get_stats()
    assert stats["memory_audit_handoff_healthy"] is True
    assert stats["memory_audit_handoff_blocked"] == "rows"
    assert stats["memory_audit_handoff_deferred"] >= 1
    assert stats["memory_audit_source_pending"] == bridge.memory_archive.pending_event_count()


def test_an_empty_source_is_not_counted_as_a_deferral(bridge):
    """The deferred count is refusals with work behind them, not idle polls."""
    stage_source(bridge)
    bridge._ledger_memory_store.max_pending = 1
    assert bridge._stage_memory_events()
    assert bridge._stage_memory_events()
    deferred = bridge._ledger_memory_handoff_deferred
    assert deferred >= 1

    bridge.memory_archive.drain_events()          # nothing left to hand off
    assert bridge._stage_memory_events()
    assert bridge._stage_memory_events()
    assert bridge._ledger_memory_handoff_deferred == deferred


def test_the_byte_bound_blocks_without_scanning_events(bridge, monkeypatch):
    stage_source(bridge)
    assert bridge._stage_memory_events()
    rows, used = bridge._ledger_memory_store.capacity()
    assert rows and used
    bridge._ledger_memory_store.max_bytes = used       # exactly at the bound
    stage_source(bridge)
    writes = count_writes(bridge, monkeypatch)

    assert bridge._stage_memory_events()
    assert len(writes) == 0
    assert bridge._ledger_memory_handoff_blocked == "bytes"
    # Nothing was removed: the bound rejects every event, not just a big one.
    assert bridge.memory_archive.pending_event_count() == 3


def test_a_spool_at_both_bounds_names_the_row_bound_first(bridge):
    stage_source(bridge)
    bridge._ledger_memory_store.max_pending = 1
    assert bridge._stage_memory_events()
    rows, used = bridge._ledger_memory_store.capacity()
    bridge._ledger_memory_store.max_bytes = used
    assert bridge._stage_memory_events()
    assert bridge._ledger_memory_handoff_blocked == "rows"
