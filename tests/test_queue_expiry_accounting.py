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
