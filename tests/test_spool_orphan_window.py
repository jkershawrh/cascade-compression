"""A snapshot may not stop naming a spool row the spool still holds.

Capacity drops, TTL expiry and terminal worker failures all retire work
through ``_discard_pending_memory_ids``, which *stages* the spool delete and
leaves the commit to the dispatch loop. ``_classifier_work_snapshot`` builds
``spooled`` from the RAM queues, so a snapshot written between the staging and
the commit omitted an id whose row was still in the spool.

Restore reads such a row as work the snapshot never saw and books it as a
fresh admission, which both re-counts ``enqueued`` and re-dispatches work
already closed as ``dropped``. Measured at the cascade-aap roll on
2026-12-09: 333 rows were unnamed and the restore counted them again.

The invariant pinned here needs no new journal field: every id the spool still
owns is named in ``spooled`` until its delete is durable, and
``_restore_classifier_work`` already books a name without a row as ``dropped``
-- the same booking TTL expiry uses -- so the journal is explicit on both
sides of the commit.
"""

import sqlite3

import pytest

from cascade_compression.bridge import CascadeBridge
from cascade_compression.lifecycle import read_snapshot

SIGNALS = ("sig-a", "sig-b")


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("CASCADE_STATE_FILE", str(tmp_path / "state.json"))
    monkeypatch.setenv("CASCADE_LLM_QUEUE_FILE", str(tmp_path / "work.sqlite3"))
    monkeypatch.setenv("CASCADE_LEDGER_URL", "")
    return {"tmp": tmp_path, "state": tmp_path / "state.json",
            "spool": tmp_path / "work.sqlite3"}


def entry(work_id, signals=SIGNALS):
    return {"_work_id": work_id, "_signal_ids": list(signals),
            "_enqueued_at": "2026-12-09T20:00:00+00:00", "severity": "low",
            "signal_type": "pod_restart", "signal_id": signals[0]}


def admit(bridge, work_id, signals=SIGNALS):
    """Publish a spool row and a snapshot that names it, as ingest does."""
    row = entry(work_id, signals)
    with bridge._llm_queue_lock:
        bridge._mark_durable_locked(row)
        assert bridge._flush_durable_locked()
        bridge._llm_buffer.append(row)
        bridge._llm_accounting_enqueued += len(signals)
    bridge._mark_state_dirty()
    assert bridge._save_state()
    return row


def drop_under_capacity(bridge):
    """Retire the whole queue the way backpressure does: delete staged only."""
    bridge._llm_max_buffer = 0
    with bridge._llm_queue_lock:
        bridge._enforce_llm_buffer_limit_locked()


def spool_ids(path):
    with sqlite3.connect(f"file:{path}?mode=ro", uri=True) as db:
        return {row[0] for row in db.execute("SELECT id FROM work")}


def work(env):
    return read_snapshot(env["state"])["classifier_work"]


def named(env):
    journal = work(env)
    return set(journal["spooled"]) | set(journal["spooled_inflight"])


def assert_no_orphan(env):
    """Every row the spool owns is named, so restore cannot re-count it.

    Scoped to this file: a row admitted after the snapshot is legitimately
    unnamed, and restore books it as a fresh admission because the persisted
    ``enqueued`` does not cover it yet. Here each row was admitted and
    counted before the snapshot under test.
    """
    assert spool_ids(env["spool"]) - named(env) == set()


def test_snapshot_commits_a_staged_delete_before_dropping_the_name(env):
    bridge = CascadeBridge(llm_url="")
    try:
        admit(bridge, "work-1")
        drop_under_capacity(bridge)
        # The retirement is in RAM accounting; the delete is only staged.
        assert bridge._durable_dirty["work-1"] is None
        assert bridge._llm_accounting_dropped == len(SIGNALS)

        bridge._mark_state_dirty()
        assert bridge._save_state()
    finally:
        bridge.close()

    # Either the row is gone or it is named; the one thing that must not
    # happen is a row the spool owns and the journal has forgotten.
    assert_no_orphan(env)
    assert spool_ids(env["spool"]) == set()
    journal = work(env)
    assert "work-1" not in journal["spooled"]
    assert journal["accounting"]["dropped"] == len(SIGNALS)
    assert journal["accounting"]["enqueued"] == len(SIGNALS)


def test_snapshot_is_withheld_when_the_staged_delete_cannot_commit(env):
    """A spool that cannot commit refuses the write instead of orphaning."""
    bridge = CascadeBridge(llm_url="")
    try:
        admit(bridge, "work-1")
        before = env["state"].read_bytes()
        drop_under_capacity(bridge)
        real_apply = bridge._durable_queue.apply
        bridge._durable_queue.apply = lambda changes: False

        bridge._mark_state_dirty()
        assert bridge._save_state() is False
        # The refusal is not a serialization race, so it must not advance
        # the fence counter towards fencing the learned state.
        assert bridge._save_failures == 0
        assert bridge._state_healthy is True
        # Nothing reached disk: the previous snapshot still names the row.
        assert env["state"].read_bytes() == before
        assert "work-1" in spool_ids(env["spool"])
        assert "work-1" in named(env)

        # Once the spool can commit, the same save settles the deletion.
        bridge._durable_queue.apply = real_apply
        assert bridge._save_state() is True
        assert spool_ids(env["spool"]) == set()
        assert_no_orphan(env)
    finally:
        bridge.close()


def test_crash_before_the_delete_commit_replays_without_recounting(env):
    """The staged delete dies with the process; replay must not re-count it."""
    bridge = CascadeBridge(llm_url="")
    try:
        admit(bridge, "work-1")
        drop_under_capacity(bridge)
        bridge._mark_state_dirty()
        assert bridge._save_state()
    finally:
        bridge.close()

    restored = CascadeBridge(llm_url="")
    try:
        assert restored._llm_accounting_enqueued == len(SIGNALS)
        assert restored._llm_accounting_dropped == len(SIGNALS)
        assert "work-1" not in spool_ids(env["spool"])
        assert named(env) == set()
    finally:
        restored.close()


def test_restore_books_a_named_row_the_spool_no_longer_holds(env):
    """The other side of the commit: a name without a row is a counted drop."""
    bridge = CascadeBridge(llm_url="")
    try:
        admit(bridge, "work-1")
    finally:
        bridge.close()

    # Simulate the delete landing after the snapshot that names the row.
    with sqlite3.connect(env["spool"]) as db:
        db.execute("DELETE FROM work WHERE id = 'work-1'")

    restored = CascadeBridge(llm_url="")
    try:
        assert restored._llm_accounting_dropped == len(SIGNALS)
        assert restored._llm_accounting_enqueued == len(SIGNALS)
    finally:
        restored.close()
