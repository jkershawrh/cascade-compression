"""TTL expiry of spooled classification work must be named, durable, and bounded.

Enabling the work spool with a short TTL is how the approved stale backlog gets
retired: work older than the TTL is dropped instead of dying silently at the
next restart. Two properties have to hold for that to be an honest record.

* The drop is *named*. ``/stats`` reports ``llm_expired``, so expiry is
  distinguishable from capacity shedding in ``llm_dropped``.
* The name is *durable*. The count lives in the spool's own ``counters`` table,
  not only in process memory, so a restart cannot erase a booked expiry.

The second property is why expiry is read from the spool rather than mirrored
into a second bridge counter: after a restart the RAM entry may already be
gone while its spool row is still over the TTL, and a mirrored counter would
under-report exactly those drops.
"""

import sqlite3
import time
from datetime import datetime, timedelta, timezone

import pytest

from cascade_compression.bridge import CascadeBridge
from cascade_compression.cascade.protocol import Signal


def make_signal(**overrides):
    kwargs = dict(
        signal_type="pod_restart",
        severity="medium",
        source="node-1",
        namespace="prod",
        cluster="cluster-a",
        content={"message": "container restarted"},
    )
    kwargs.update(overrides)
    return Signal(**kwargs)


def distinct(count):
    """Signals that do not coalesce, so one signal is one queue entry."""
    return [make_signal(content={"message": f"container restarted ({i})"})
            for i in range(count)]


@pytest.fixture
def spooled(tmp_path, monkeypatch):
    """A bridge with a work spool and a fixed TTL to expire against."""
    monkeypatch.setenv("CASCADE_STATE_FILE", str(tmp_path / "state.json"))
    monkeypatch.setenv("CASCADE_LLM_QUEUE_FILE", str(tmp_path / "work.sqlite3"))
    monkeypatch.setenv("CASCADE_LLM_QUEUE_TTL_SECONDS", "3600")
    monkeypatch.setenv("CASCADE_LEDGER_URL", "")
    return tmp_path


def backdate(path, seconds):
    """Age every spooled row past the TTL without touching the RAM copies."""
    with sqlite3.connect(str(path)) as db:
        db.execute("UPDATE work SET born = born - ?", (seconds,))


def expire(bridge):
    with bridge._llm_queue_lock:
        bridge._expire_durable_locked()


def test_expiry_is_named_and_separate_from_capacity_drops(spooled):
    """An expired entry is counted as dropped *and* reported as expired."""
    bridge = CascadeBridge()
    try:
        bridge._enqueue_llm_signals(distinct(3))
        assert bridge._durable_queue.stats()["pending_entries"] == 3

        backdate(spooled / "work.sqlite3", 7200)
        expire(bridge)

        assert bridge._llm_buffer == []
        assert bridge._durable_queue.stats()["pending_entries"] == 0
        # The generic loss counter still moves ...
        assert bridge._llm_dropped == 3
        # ... and the expiry channel names the same three.
        stats = bridge.get_stats()
        assert stats["llm_expired"] == 3
        assert stats["llm_durable_queue"]["counters"] == {"expired": 3}
    finally:
        bridge.close()


def test_expiry_survives_a_restart_without_a_snapshot(spooled):
    """The spool names expiries the state snapshot never recorded.

    Nothing forces a checkpoint at expiry, so a restart can lose the
    ``llm_dropped`` attribution. The spool counter must still report it, or a
    booked loss would disappear on the next boot.
    """
    bridge = CascadeBridge()
    try:
        bridge._enqueue_llm_signals(distinct(2))
        backdate(spooled / "work.sqlite3", 7200)
        expire(bridge)
        assert bridge.get_stats()["llm_expired"] == 2
    finally:
        bridge.close()

    reopened = CascadeBridge()
    try:
        assert reopened._durable_queue.stats()["pending_entries"] == 0
        assert reopened.get_stats()["llm_expired"] == 2
    finally:
        reopened.close()


def test_expiry_is_unmeasured_without_a_spool(tmp_path, monkeypatch):
    """No spool means the channel was never observed, so it is absent."""
    monkeypatch.setenv("CASCADE_STATE_FILE", str(tmp_path / "state.json"))
    monkeypatch.setenv("CASCADE_LEDGER_URL", "")
    monkeypatch.delenv("CASCADE_LLM_QUEUE_FILE", raising=False)

    bridge = CascadeBridge()
    try:
        stats = bridge.get_stats()
        assert stats["llm_durable_queue"]["enabled"] is False
        assert "llm_expired" not in stats
    finally:
        bridge.close()


def test_inflight_work_is_protected_from_expiry(spooled):
    """A dispatched entry is never expired out from under the classifier."""
    bridge = CascadeBridge()
    try:
        bridge._enqueue_llm_signals([make_signal()])
        entry = bridge._llm_buffer.pop()
        bridge._llm_buffer_bytes = 0
        # Seat it as inflight: expired by age, protected by phase.
        bridge._classifier_inflight[entry["_work_id"]] = entry
        backdate(spooled / "work.sqlite3", 7200)

        expire(bridge)

        assert bridge._durable_queue.stats()["pending_entries"] == 1
        assert "llm_expired" not in bridge.get_stats() or \
            bridge.get_stats()["llm_expired"] == 0
        assert bridge._classifier_inflight[entry["_work_id"]] is entry
    finally:
        bridge.close()


def set_born(path, seconds_ago):
    """Pin every spooled row's birth to a known age."""
    with sqlite3.connect(str(path)) as db:
        db.execute("UPDATE work SET born = ?", (time.time() - seconds_ago,))


def test_oldest_born_is_absent_until_work_is_spooled(spooled):
    """An empty spool has no head, so the age is a defined zero, not a guess."""
    bridge = CascadeBridge()
    try:
        assert bridge._durable_queue.stats()["oldest_born"] is None
        assert bridge._llm_oldest_queue_age_seconds() == 0.0

        bridge._enqueue_llm_signals(distinct(1))

        born = bridge._durable_queue.stats()["oldest_born"]
        assert born is not None
        assert 0 <= time.time() - born < 60
    finally:
        bridge.close()


def test_oldest_born_is_the_head_and_upserts_keep_their_age(spooled):
    """Re-writing a row must not reset the clock the queue age is read from."""
    bridge = CascadeBridge()
    try:
        bridge._enqueue_llm_signals(distinct(1))
        set_born(spooled / "work.sqlite3", 600)
        bridge._durable_queue.recount()
        born = bridge._durable_queue.stats()["oldest_born"]

        # A second, newer entry must not displace the older head.
        bridge._enqueue_llm_signals(distinct(1))
        assert bridge._durable_queue.stats()["oldest_born"] == born
        assert bridge._llm_oldest_queue_age_seconds() >= 590
    finally:
        bridge.close()


def test_oldest_born_advances_when_the_head_expires(spooled):
    """A stale age must not outlive the row it was measured from."""
    bridge = CascadeBridge()
    try:
        bridge._enqueue_llm_signals(distinct(1))
        set_born(spooled / "work.sqlite3", 900)
        bridge._durable_queue.recount()
        assert bridge._durable_queue.stats()["oldest_born"] is not None

        backdate(spooled / "work.sqlite3", 7200)
        expire(bridge)

        assert bridge._durable_queue.stats()["oldest_born"] is None
        assert bridge._llm_oldest_queue_age_seconds() == 0.0

        # Reuse after the sweep still reports a real head.
        bridge._enqueue_llm_signals(distinct(1))
        assert bridge._durable_queue.stats()["oldest_born"] is not None
    finally:
        bridge.close()


def test_queue_age_reads_the_spool_head_not_the_ram_window(spooled):
    """Batch slice-out empties the RAM buffers while the spool still waits.

    The deployed dispatcher removes a fixed batch at a time, so during a
    backlog the buffers are cleared and refilled around a full spool. The
    reported age must come from the spool's head, or it resets to the current
    batch and understates the wait by the unsent remainder.
    """
    bridge = CascadeBridge()
    try:
        bridge._enqueue_llm_signals(distinct(1))
        set_born(spooled / "work.sqlite3", 900)
        bridge._durable_queue.recount()

        # Simulate the dispatcher having sliced this batch out of RAM.
        with bridge._llm_queue_lock:
            bridge._llm_buffer = []
            bridge._llm_buffer_bytes = 0
            bridge._rebuild_llm_coalesce_index_locked()

        assert bridge._llm_buffered_oldest_age_seconds() == 0.0
        assert bridge._llm_oldest_queue_age_seconds() >= 890
        stats = bridge.get_stats()
        assert stats["llm_oldest_queue_age_seconds"] >= 890
        assert stats["llm_buffered_oldest_age_seconds"] == 0.0
        summary = bridge.get_llm_summary()
        assert summary["oldest_queue_age_seconds"] >= 890
        assert summary["buffered_oldest_age_seconds"] == 0.0
    finally:
        bridge.close()


def test_queue_age_falls_back_to_the_buffer_without_a_spool(tmp_path, monkeypatch):
    """Without a spool there is no durable head, so the buffer is the queue."""
    monkeypatch.setenv("CASCADE_STATE_FILE", str(tmp_path / "state.json"))
    monkeypatch.setenv("CASCADE_LEDGER_URL", "")
    monkeypatch.delenv("CASCADE_LLM_QUEUE_FILE", raising=False)

    bridge = CascadeBridge()
    try:
        bridge._enqueue_llm_signals([make_signal()])
        bridge._llm_buffer[0]["_enqueued_at"] = (
            datetime.now(timezone.utc) - timedelta(seconds=600)
        ).isoformat()

        assert bridge._durable_queue is None
        assert 590 <= bridge._llm_oldest_queue_age_seconds() <= 700
        assert abs(bridge._llm_oldest_queue_age_seconds()
                   - bridge._llm_buffered_oldest_age_seconds()) < 0.1
    finally:
        bridge.close()


def test_queue_stats_never_reads_the_database(spooled):
    """``stats()`` is on the liveness path and must stay memory-only.

    The 2026-12-09 exit-137 restart came from this method scanning SQLite
    under the write mutex. The new head field is published by the writers,
    so a probe must not open the file even to read one row.
    """
    bridge = CascadeBridge()
    try:
        bridge._enqueue_llm_signals(distinct(1))
        queue = bridge._durable_queue

        class NoDatabase:
            def __getattr__(self, name):
                raise AssertionError(f"stats() touched the database: {name}")

        original = queue._db
        queue._db = NoDatabase()
        try:
            snapshot = queue.stats()
            assert snapshot["pending_entries"] == 1
            assert snapshot["oldest_born"] is not None
            assert bridge.get_stats()["llm_oldest_queue_age_seconds"] >= 0
        finally:
            queue._db = original
    finally:
        bridge.close()
