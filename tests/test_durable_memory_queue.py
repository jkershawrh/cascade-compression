"""Durable memory queue: SQLite-backed classification work survives restarts.

The spool (CASCADE_LLM_QUEUE_FILE) is opt-in. When enabled, queued and
in-flight classification work is persisted before admission and acknowledged
only after the memory checkpoint, so a restart replays it at-least-once
instead of declaring it terminal. Per-signal accounting must stay reconciled
across that replay.
"""

import json
import sqlite3
import threading
import time
from datetime import datetime, timezone
from unittest.mock import patch

import pytest

from cascade_compression.bridge import CascadeBridge
from cascade_compression.cascade.protocol import Signal
from cascade_compression.classifier import ClassificationResult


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


@pytest.fixture
def durable_env(tmp_path, monkeypatch):
    """Shared env for a bridge with both snapshot and spool persistence."""
    monkeypatch.setenv("CASCADE_STATE_FILE", str(tmp_path / "state.json"))
    monkeypatch.setenv("CASCADE_LLM_QUEUE_FILE", str(tmp_path / "queue.sqlite3"))
    monkeypatch.setenv("CASCADE_LEDGER_URL", "")
    return {
        "state": str(tmp_path / "state.json"),
        "queue": str(tmp_path / "queue.sqlite3"),
    }


def synthetic_result(label="routine_noise"):
    return ClassificationResult(
        label=label, backend="synthetic", authoritative_backend="synthetic",
        model_revision="synthetic",
    )


def drain(bridge):
    deadline = time.monotonic() + 5
    while bridge._llm_active_threads and time.monotonic() < deadline:
        time.sleep(0.005)
    assert bridge._llm_active_threads == 0


def spool_rows(path):
    with sqlite3.connect(path) as db:
        return db.execute("SELECT id, payload FROM work").fetchall()


class TestDurableSpoolUnit:
    def test_pending_work_survives_reopen(self, durable_env):
        bridge = CascadeBridge()
        try:
            bridge._enqueue_llm_signals([make_signal()])
            assert bridge._durable_queue.stats()["pending_entries"] == 1
        finally:
            bridge.close()

        reopened = CascadeBridge()
        try:
            assert len(reopened._llm_buffer) == 1
            assert reopened._durable_queue.stats()["pending_entries"] == 1
        finally:
            reopened.close()

    def test_queue_file_is_opt_in(self, tmp_path, monkeypatch):
        monkeypatch.setenv("CASCADE_STATE_FILE", str(tmp_path / "state.json"))
        monkeypatch.delenv("CASCADE_LLM_QUEUE_FILE", raising=False)
        bridge = CascadeBridge()
        try:
            bridge._enqueue_llm_signals([make_signal()])
            assert bridge._durable_queue is None
            stats = bridge.get_stats()["llm_durable_queue"]
            assert stats["enabled"] is False
            assert stats["uncommitted_changes"] == 0
            assert stats["memory_checkpoint_healthy"] is True
            assert bridge.get_stats()["classifier_work_recovery"] == (
                "terminal_receipts_on_restart"
            )
        finally:
            bridge.close()

    def test_single_owner_enforced(self, durable_env):
        bridge = CascadeBridge()
        try:
            with pytest.raises(Exception):
                CascadeBridge()
        finally:
            bridge.close()

    def test_content_is_redacted_before_persistence(self, durable_env):
        bridge = CascadeBridge()
        try:
            signal = make_signal(content={
                "message": "login failed",
                "password": "hunter2",
                "authorization": "Bearer abc.def.ghi",
            })
            bridge._enqueue_llm_signals([signal])
            rows = spool_rows(durable_env["queue"])
            payload = json.loads(rows[0][1])
            assert "hunter2" not in rows[0][1]
            assert payload["content"]["password"] == "[REDACTED]"
            assert "abc.def.ghi" not in rows[0][1]
        finally:
            bridge.close()


class TestRestartReplay:
    def test_queued_work_replays_with_reconciled_accounting(self, durable_env):
        bridge = CascadeBridge()
        try:
            signals = [make_signal(content={"message": f"event {i}"})
                       for i in range(3)]
            assert bridge._enqueue_llm_signals(signals)
            outcomes = bridge.get_stats()["llm_signal_outcomes_since_start"]
            assert outcomes["enqueued"] == outcomes["queued"] == 3
        finally:
            bridge.close()

        again = CascadeBridge()
        try:
            assert len(again._llm_buffer) == 3
            outcomes = again.get_stats()["llm_signal_outcomes_since_start"]
            # Snapshot accounting carried over; replay must not re-count it.
            assert outcomes["enqueued"] == 3
            assert outcomes["queued"] == 3
            assert outcomes["reconciled"] is True
            assert again._classifier_terminal_receipts == []
        finally:
            again.close()

    def test_completed_work_is_acked_and_not_replayed(self, durable_env, monkeypatch):
        bridge = CascadeBridge(llm_url="http://example.invalid")
        try:
            monkeypatch.setattr(bridge.classifier, "classify",
                                lambda *a: synthetic_result())
            monkeypatch.setattr(bridge, "_classification_dispatch_enabled",
                                lambda: True)
            assert bridge._enqueue_llm_signals([make_signal()])
            bridge._dispatch_llm_batches()
            drain(bridge)
            assert bridge._durable_queue.stats()["pending_entries"] == 0
            assert not bridge._durable_dirty
            outcomes = bridge.get_stats()["llm_signal_outcomes_since_start"]
            assert outcomes["classified"] == 1
            assert outcomes["terminal_complete"] is True
        finally:
            bridge.close()

        again = CascadeBridge()
        try:
            assert again._llm_buffer == []
            assert again._durable_queue.stats()["pending_entries"] == 0
            outcomes = again.get_stats()["llm_signal_outcomes_since_start"]
            assert outcomes["classified"] == 1
            assert outcomes["queued"] == 0
            assert outcomes["terminal_complete"] is True
        finally:
            again.close()

    def test_inflight_work_replays_with_dispatch_reconciled(
            self, durable_env, monkeypatch):
        """A crash mid-classification replays the work, not a failure receipt."""
        bridge = CascadeBridge(llm_url="http://example.invalid")
        try:
            # A worker that never records an outcome models a process that
            # died between dispatch and acknowledgement.
            monkeypatch.setattr(bridge, "_run_llm", lambda batch: None)
            monkeypatch.setattr(bridge, "_classification_dispatch_enabled",
                                lambda: True)
            assert bridge._enqueue_llm_signals([make_signal()])
            bridge._dispatch_llm_batches()
            # The no-op worker never decrements the thread gauge (it died).
            # Admission and dispatch snapshot writes coalesce inside
            # CASCADE_STATE_SAVE_MIN_INTERVAL_SECONDS (one write is 45 MB of
            # JSON in production), so the phase reaches the file on the
            # trailing clock or on the next forced write. Force one here to
            # pin what the checkpoint actually records.
            assert bridge._state_save_pending()
            assert bridge._save_state()
            snapshot = json.load(open(durable_env["state"]))
            work = snapshot["classifier_work"]
            # The spool owns this row, so the snapshot keeps its identity and
            # signal count, not a second copy of the row itself. The phase is
            # recorded separately because ``outstanding`` no longer carries it.
            assert work["outstanding"] == []
            assert list(work["spooled"].values()) == [1]
            assert work["spooled_inflight"] == list(work["spooled"])
            assert bridge._durable_queue.stats()["pending_entries"] == 1
        finally:
            bridge.close()

        again = CascadeBridge(llm_url="http://example.invalid")
        try:
            # The interrupted entry is back in the queue, not in a receipt.
            assert len(again._llm_buffer) == 1
            assert again._classifier_terminal_receipts == []
            outcomes = again.get_stats()["llm_signal_outcomes_since_start"]
            assert outcomes["enqueued"] == 1
            assert outcomes["dispatched"] == 0
            assert outcomes["queued"] == 1
            assert outcomes["in_flight"] == 0
            assert outcomes["reconciled"] is True

            # Replayed work classifies normally and terminates cleanly.
            monkeypatch.setattr(again.classifier, "classify",
                                lambda *a: synthetic_result())
            monkeypatch.setattr(again, "_classification_dispatch_enabled",
                                lambda: True)
            again._dispatch_llm_batches()
            drain(again)
            outcomes = again.get_stats()["llm_signal_outcomes_since_start"]
            assert outcomes["classified"] == 1
            assert outcomes["terminal_complete"] is True
            assert again._durable_queue.stats()["pending_entries"] == 0
        finally:
            again.close()

    def test_spool_ahead_of_snapshot_counts_fresh_admissions(
            self, durable_env, monkeypatch):
        """Work admitted to the spool after a failed snapshot still reconciles."""
        bridge = CascadeBridge()
        try:
            assert bridge._enqueue_llm_signals(
                [make_signal(content={"message": "snapshotted"})])
            with patch("cascade_compression.lifecycle.os.replace",
                       side_effect=OSError("synthetic storage failure")):
                # The durable flush succeeded before the snapshot would have
                # run, so the spool holds work the snapshot never accounted.
                # Inside the coalescing window that admission is durable on
                # the spool and its snapshot rides the trailing clock; it is
                # not rejected, because the spool -- not the snapshot -- is
                # what replays it.
                assert bridge._enqueue_llm_signals(
                    [make_signal(content={"message": "spooled-only"})]) is True
                # A write that is actually attempted still fails loudly: the
                # window must never hide a broken snapshot from the fence.
                assert bridge._save_state() is False
                assert bridge._save_failures == 1
            assert bridge._durable_queue.stats()["pending_entries"] == 2
        finally:
            bridge.close()

        again = CascadeBridge()
        try:
            assert len(again._llm_buffer) == 2
            outcomes = again.get_stats()["llm_signal_outcomes_since_start"]
            assert outcomes["enqueued"] == 2
            assert outcomes["queued"] == 2
            assert outcomes["reconciled"] is True
        finally:
            again.close()

    def test_priority_survives_restart(self, durable_env):
        bridge = CascadeBridge()
        try:
            assert bridge._enqueue_llm_signals([
                make_signal(severity="critical", content={"message": "a"}),
                make_signal(severity="medium", content={"message": "b"}),
            ])
            assert len(bridge._llm_priority_buffer) == 1
        finally:
            bridge.close()

        again = CascadeBridge()
        try:
            assert len(again._llm_priority_buffer) == 1
            assert len(again._llm_buffer) == 1
            assert again._llm_priority_buffer[0]["severity"] == "critical"
        finally:
            again.close()

    def test_coalesced_entry_replays_with_all_signal_ids(self, durable_env):
        bridge = CascadeBridge()
        try:
            signals = [make_signal() for _ in range(3)]
            assert bridge._enqueue_llm_signals(signals)
            assert len(bridge._llm_buffer) == 1
        finally:
            bridge.close()

        again = CascadeBridge()
        try:
            assert len(again._llm_buffer) == 1
            entry = again._llm_buffer[0]
            assert len(entry["_signal_ids"]) == 3
            # Replayed work retains its members, but the original admission
            # evidence is unavailable after restoring the JSON projection.
            assert not again._llm_coalesce_index
            outcomes = again.get_stats()["llm_signal_outcomes_since_start"]
            assert outcomes["queued"] == 3
            assert outcomes["reconciled"] is True
        finally:
            again.close()


class TestOutcomeHorizons:
    """Restored counters are a lifetime total; the process view is this flow."""

    def test_fresh_process_reports_one_horizon(self, monkeypatch):
        monkeypatch.setenv("CASCADE_STATE_FILE", "")
        monkeypatch.setenv("CASCADE_LEDGER_URL", "")
        bridge = CascadeBridge()
        try:
            assert bridge._enqueue_llm_signals([make_signal()])
            block = bridge.get_stats()["llm_signal_outcomes_since_start"]
            assert block["restored_from_checkpoint"] is False
            assert block["accounting_since"] == block["started_at"]
            assert block["accounting_origin_known"] is True
            assert block["process"]["started_at"] == block["started_at"]
            assert block["process"]["enqueued"] == block["enqueued"] == 1
            assert block["process"]["reconciled"] is True
            assert block["process"]["reconciliation"] == "own_work"
            assert block["unattributed"] == 0
        finally:
            bridge.close()

    def test_restored_counters_are_not_reported_as_process_flow(self, durable_env):
        first = CascadeBridge()
        try:
            assert first._enqueue_llm_signals(
                [make_signal(content={"message": f"event {i}"}) for i in range(3)])
            origin = first.get_stats()[
                "llm_signal_outcomes_since_start"]["started_at"]
        finally:
            first.close()

        again = CascadeBridge()
        try:
            block = again.get_stats()["llm_signal_outcomes_since_start"]
            # The restored total is real, and belongs to the instance.
            assert block["enqueued"] == 3
            assert block["reconciled"] is True
            # It is not this process's flow, and the block now says so.
            assert block["restored_from_checkpoint"] is True
            assert block["accounting_since"] == origin
            assert block["process"]["enqueued"] == 0
            assert block["process"]["inherited_work"] == 3
            assert block["process"]["reconciliation"] == "inherited_work"
            assert block["process"]["reconciled"] is False
        finally:
            again.close()

    def test_unattributed_names_a_restored_residual(self, durable_env):
        """A restored ledger that does not close reports the size, not a flag."""
        seed = CascadeBridge()
        try:
            seed._llm_accounting_enqueued = 10
            seed._llm_accounting_dispatched = 12
            seed._llm_accounting_succeeded = 1
            assert seed._save_state()
        finally:
            seed.close()

        again = CascadeBridge()
        try:
            block = again.get_stats()["llm_signal_outcomes_since_start"]
            assert block["enqueued"] == 10
            # 11 in flight + 1 classified - 10 admitted.
            assert block["unattributed"] == 2
            assert block["reconciled"] is False
            assert block["process"]["enqueued"] == 0
        finally:
            again.close()

    def test_closed_inherited_ledger_leaves_the_process_view_reconciled(
            self, durable_env):
        """A fully resolved restored ledger does not taint this process."""
        seed = CascadeBridge()
        try:
            seed._llm_accounting_enqueued = 5
            seed._llm_accounting_dispatched = 5
            seed._llm_accounting_failed = 5
            assert seed._save_state()
        finally:
            seed.close()

        again = CascadeBridge()
        try:
            block = again.get_stats()["llm_signal_outcomes_since_start"]
            assert block["reconciled"] is True
            assert block["unattributed"] == 0
            assert block["process"]["inherited_work"] == 0
            assert block["process"]["reconciliation"] == "own_work"
            assert block["process"]["reconciled"] is True
        finally:
            again.close()


class TestDropAndExpiry:
    def test_backpressure_drop_removes_spool_rows(self, durable_env, monkeypatch):
        bridge = CascadeBridge()
        try:
            bridge._llm_max_buffer = 1
            bridge._llm_max_buffer_bytes = 1_000_000
            assert bridge._enqueue_llm_signals([
                make_signal(content={"message": "first"}),
                make_signal(content={"message": "second"}),
            ])
            assert bridge._llm_dropped == 1
            assert bridge._durable_queue.stats()["pending_entries"] == 1
            outcomes = bridge.get_stats()["llm_signal_outcomes_since_start"]
            assert outcomes["dropped"] == 1
            assert outcomes["reconciled"] is True
        finally:
            bridge.close()

        again = CascadeBridge()
        try:
            # Only the survivor replays; dropped work must not resurrect.
            assert len(again._llm_buffer) == 1
            assert again._llm_buffer[0]["content"]["message"] == "second"
            outcomes = again.get_stats()["llm_signal_outcomes_since_start"]
            assert outcomes["enqueued"] == 2
            assert outcomes["queued"] == 1
            assert outcomes["dropped"] == 1
            assert outcomes["reconciled"] is True
        finally:
            again.close()

    def test_ttl_expiry_drops_aged_rows_and_marks_memory(self, durable_env):
        bridge = CascadeBridge()
        try:
            memory = bridge.memory_archive.store(
                make_signal(), classification="needs_attention")
            signal = make_signal()
            bridge._classification_dispatch_enabled = lambda: True
            assert bridge._enqueue_llm_signals([signal])
            entry = bridge._llm_buffer[0]
            with bridge._pending_memory_lock:
                bridge._pending_memory_ids[str(signal.signal_id)] = memory.memory_id
            # Mark the row as aged past the TTL directly in the spool.
            with sqlite3.connect(durable_env["queue"]) as db:
                db.execute("UPDATE work SET born = born - 100000")
            with bridge._llm_queue_lock:
                bridge._expire_durable_locked()
            assert bridge._llm_buffer == []
            assert bridge._durable_queue.stats()["pending_entries"] == 0
            outcomes = bridge.get_stats()["llm_signal_outcomes_since_start"]
            assert outcomes["dropped"] == 1
            assert bridge.memory_archive.get(memory.memory_id).evidence[
                "classification_status"] == "expired"
            with bridge._pending_memory_lock:
                assert bridge._pending_memory_ids == {}
        finally:
            bridge.close()

    def test_worker_start_failure_is_terminal_and_not_replayed(
            self, durable_env, monkeypatch):
        bridge = CascadeBridge(llm_url="http://example.invalid")
        try:
            class FailedThread:
                def __init__(self, **_kwargs):
                    pass

                def start(self):
                    raise RuntimeError("thread unavailable")

            monkeypatch.setattr("cascade_compression.bridge.threading.Thread",
                                FailedThread)
            assert bridge._enqueue_llm_signals([make_signal()])
            bridge._dispatch_llm_batches()
            outcomes = bridge.get_stats()["llm_signal_outcomes_since_start"]
            assert outcomes["failed"] == 1
            assert outcomes["queued"] == outcomes["in_flight"] == 0
            assert outcomes["reconciled"] is True
            # Terminal-failed work is deleted from the spool: cross-restart
            # accounting must not replay an already-counted outcome.
            assert bridge._durable_queue.stats()["pending_entries"] == 0
        finally:
            bridge.close()

        again = CascadeBridge()
        try:
            assert again._llm_buffer == []
            outcomes = again.get_stats()["llm_signal_outcomes_since_start"]
            assert outcomes["failed"] == 1
            assert outcomes["reconciled"] is True
        finally:
            again.close()


class TestMemoryCheckpoint:
    def test_pending_memory_ids_relink_after_restart(self, durable_env, monkeypatch):
        bridge = CascadeBridge(llm_url="http://example.invalid")
        try:
            monkeypatch.setattr(bridge, "_dispatch_llm_batches", lambda: None)
            monkeypatch.setattr(bridge, "_classification_dispatch_enabled",
                                lambda: True)
            signals = [make_signal(signal_type=f"pod_restart_{i}",
                                   content={"message": f"m{i}"}) for i in range(2)]
            bridge.process(signals)
            assert len(bridge._pending_memory_ids) == 2
            linked = dict(bridge._pending_memory_ids)
        finally:
            bridge.close()

        again = CascadeBridge(llm_url="http://example.invalid")
        try:
            # Only memories that survived the checkpoint relink.
            expected = {
                signal_id: mid for signal_id, mid in linked.items()
                if again.memory_archive.get(mid)
            }
            with again._pending_memory_lock:
                assert again._pending_memory_ids == expected
            assert len(again._pending_memory_ids) == 2
        finally:
            again.close()

    def test_classification_writeback_updates_memory_evidence(
            self, durable_env, monkeypatch):
        bridge = CascadeBridge(llm_url="http://example.invalid")
        try:
            monkeypatch.setattr(bridge, "_dispatch_llm_batches", lambda: None)
            monkeypatch.setattr(bridge, "_classification_dispatch_enabled",
                                lambda: True)
            signal = make_signal()
            bridge.process([signal])
            memory_id = bridge._pending_memory_ids[str(signal.signal_id)]

            monkeypatch.setattr(bridge.classifier, "classify",
                                lambda *a: synthetic_result("real_incident"))
            monkeypatch.setattr(bridge, "_dispatch_llm_batches", lambda: None)
            with bridge._llm_queue_lock:
                entry = bridge._llm_buffer.pop()
                bridge._llm_accounting_dispatched = 1
            bridge._llm_active_threads = 1
            bridge._run_llm([entry])

            memory = bridge.memory_archive.get(memory_id)
            assert memory.classification == "real_incident"
            assert memory.evidence["classification_status"] == "classified"
            assert memory.evidence["classification_backend"] == "synthetic"
            assert memory.evidence["classified_at"]
            with bridge._pending_memory_lock:
                assert bridge._pending_memory_ids == {}
        finally:
            bridge.close()

    def test_failed_classification_marks_memory_status(
            self, durable_env, monkeypatch):
        bridge = CascadeBridge(llm_url="http://example.invalid")
        try:
            monkeypatch.setattr(bridge, "_dispatch_llm_batches", lambda: None)
            monkeypatch.setattr(bridge, "_classification_dispatch_enabled",
                                lambda: True)
            signal = make_signal()
            bridge.process([signal])
            memory_id = bridge._pending_memory_ids[str(signal.signal_id)]

            def failing(*args):
                raise RuntimeError("classifier unavailable")

            monkeypatch.setattr(bridge.classifier, "classify", failing)
            with bridge._llm_queue_lock:
                entry = bridge._llm_buffer.pop()
                bridge._llm_accounting_dispatched = 1
            bridge._llm_active_threads = 1
            bridge._run_llm([entry])

            memory = bridge.memory_archive.get(memory_id)
            assert memory.evidence["classification_status"] == "failed"
            outcomes = bridge.get_stats()["llm_signal_outcomes_since_start"]
            assert outcomes["failed"] == 1
            # Failure keeps the linkage so durable replay can re-link it.
            assert str(signal.signal_id) in bridge._pending_memory_ids
        finally:
            bridge.close()

    def test_checkpoint_failure_pauses_dispatch_and_fails_closed(
            self, durable_env, monkeypatch):
        # Strict configuration: this pins the failure path, not the window.
        # A checkpoint that owes a write inside the coalescing window rides
        # the trailing clock instead of failing here.
        monkeypatch.setenv("CASCADE_STATE_SAVE_MIN_INTERVAL_SECONDS", "0")
        bridge = CascadeBridge(llm_url="http://example.invalid")
        try:
            assert bridge._enqueue_llm_signals([make_signal()])
            # A checkpoint only pays for bytes that are owed. Make this one
            # owe a write, then break the snapshot underneath it: the failure
            # must still be reported and pause dispatch.
            bridge._mark_state_dirty()
            with patch("cascade_compression.lifecycle.os.replace",
                       side_effect=OSError("synthetic storage failure")):
                healthy = bridge._checkpoint_classification_memories()
            assert healthy is False
            assert bridge._durable_memory_checkpoint_healthy is False
            assert bridge._durable_memory_checkpoint_failures == 1

            monkeypatch.setattr(bridge, "_classification_dispatch_enabled",
                                lambda: True)
            bridge._dispatch_llm_batches()
            # Dispatch is paused while the checkpoint is unhealthy; the work
            # stays queued (and spooled) rather than being lost.
            assert len(bridge._llm_buffer) == 1
            assert bridge._durable_queue.stats()["pending_entries"] == 1
            stats = bridge.get_stats()
            assert stats["llm_durable_queue"]["memory_checkpoint_healthy"] is False
        finally:
            bridge.close()

    def test_checkpoint_is_noop_without_spool(self, tmp_path, monkeypatch):
        monkeypatch.setenv("CASCADE_STATE_FILE", str(tmp_path / "state.json"))
        monkeypatch.delenv("CASCADE_LLM_QUEUE_FILE", raising=False)
        bridge = CascadeBridge()
        try:
            with patch("cascade_compression.lifecycle.os.replace",
                       side_effect=OSError("synthetic storage failure")):
                assert bridge._checkpoint_classification_memories() is True
            assert bridge._durable_memory_checkpoint_healthy is True
        finally:
            bridge.close()


class TestWaitForLLM:
    def test_wait_for_llm_fails_closed_on_durable_residue(self, durable_env):
        bridge = CascadeBridge()
        try:
            bridge._enqueue_llm_signals([make_signal()])
            # Queued work never drains within the timeout.
            assert bridge.wait_for_llm(0.1) is False

            bridge._llm_buffer.clear()
            bridge._llm_buffer_bytes = 0
            bridge._rebuild_llm_coalesce_index_locked()
            # Uncommitted spool changes must fail closed.
            bridge._durable_dirty["stale"] = None
            assert bridge.wait_for_llm(0.2) is False
            bridge._durable_dirty.clear()
            # Surviving spool rows must fail closed.
            assert bridge._durable_queue.stats()["pending_entries"] == 1
            assert bridge.wait_for_llm(0.2) is False
        finally:
            bridge.close()

    def test_wait_for_llm_true_when_spool_drains(self, durable_env, monkeypatch):
        # Strict configuration: this asserts the row is gone as soon as the
        # result is applied. Inside the coalescing window the delete waits for
        # the snapshot that proves it (classification_completion.acknowledge),
        # which the trailing clock owns, so the row is legitimately still there.
        monkeypatch.setenv("CASCADE_STATE_SAVE_MIN_INTERVAL_SECONDS", "0")
        bridge = CascadeBridge()
        try:
            assert bridge._enqueue_llm_signals([make_signal()])
            with bridge._llm_queue_lock:
                entry = bridge._llm_buffer.pop()
                bridge._llm_accounting_dispatched = 1
            monkeypatch.setattr(bridge.classifier, "classify",
                                lambda *a: synthetic_result())
            bridge._llm_active_threads = 1
            monkeypatch.setattr(bridge, "_dispatch_llm_batches", lambda: None)
            bridge._run_llm([entry])
            assert bridge._durable_queue.stats()["pending_entries"] == 0
            assert bridge.wait_for_llm(1.0) is True
        finally:
            bridge.close()


class TestSpoolIndexMirror:
    """The snapshot names spool-owned work instead of re-serializing it.

    Every spooled row is replayed from the spool after a restart, so carrying
    the rows themselves made each write copy a working set that had barely
    moved: 87,055 rows / 26 MB, 99.89% byte-identical between two snapshots
    34 s apart (cascade-k8s, 2026-12-09). Identity plus the signal count keeps
    per-signal accounting closed, because a coalesced row's admission is
    counted per signal while the row itself is counted once.
    """

    def test_spooled_work_is_recorded_as_identity_and_count(self, durable_env):
        bridge = CascadeBridge()
        try:
            assert bridge._enqueue_llm_signals([make_signal(), make_signal()])
            work = json.load(open(durable_env["state"]))["classifier_work"]
            assert work["outstanding"] == []
            assert list(work["spooled"].values()) == [2]
            assert work["spooled_inflight"] == []
            # Two admissions, one row: the count is what keeps the ledger
            # closing when the row is replayed rather than re-counted.
            assert work["accounting"]["enqueued"] == 2
            assert len(spool_rows(durable_env["queue"])) == 1
        finally:
            bridge.close()

    def test_members_folded_after_the_snapshot_are_booked_once(
            self, durable_env, monkeypatch):
        """A fold the snapshot never saw is admitted work, not a duplicate.

        Coalescing folds an occurrence into a queued row and bumps the row's
        spool payload, but only the persisted ``enqueued`` is authoritative on
        restore. Replaying the row must book the two extra members once -- not
        the whole row again, and not nothing.
        """
        bridge = CascadeBridge()
        try:
            assert bridge._enqueue_llm_signals([make_signal()])
            work = json.load(open(durable_env["state"]))["classifier_work"]
            assert list(work["spooled"].values()) == [1]
            monkeypatch.setattr(bridge, "_save_state", lambda **_: True)
            assert bridge._enqueue_llm_signals([make_signal(), make_signal()])
            assert len(bridge._llm_buffer) == 1
            assert len(bridge._llm_buffer[0]["_signal_ids"]) == 3
        finally:
            bridge.close()

        again = CascadeBridge()
        try:
            outcomes = again.get_stats()["llm_signal_outcomes_since_start"]
            assert outcomes["enqueued"] == 3   # one persisted + two folded
            assert outcomes["queued"] == 3
            assert outcomes["unattributed"] == 0
            assert outcomes["reconciled"] is True
        finally:
            again.close()

    def test_unreplayable_spooled_rows_close_as_dropped(self, durable_env):
        """A row the spool no longer holds is a counted loss, not a 503.

        TTL expiry (or a delete whose receipt the snapshot predates) can make
        the spool shorter than the snapshot that counted it. Restore admits it
        once: the loss lands in ``dropped`` so the ledger still closes.
        """
        bridge = CascadeBridge()
        try:
            bridge._restore_classifier_work({
                "accounting": {"enqueued": 4, "dispatched": 2, "succeeded": 0,
                               "failed": 0, "dropped": 0, "dropped_in_flight": 0},
                "outstanding": [],
                "spooled": {"queued-gone": 2, "inflight-gone": 2},
                "spooled_inflight": ["inflight-gone"],
                "terminal_receipts": [],
            })
            outcomes = bridge.get_stats()["llm_signal_outcomes_since_start"]
            assert outcomes["dropped"] == 4
            # Only dispatched work prices the in-flight gauge; the queued row
            # never entered ``dispatched``.
            assert bridge._llm_accounting_dropped_in_flight == 2
            assert outcomes["queued"] == 0
            assert outcomes["in_flight"] == 0
            assert outcomes["unattributed"] == 0
            assert outcomes["reconciled"] is True
        finally:
            bridge.close()

    def test_a_short_spool_row_drops_only_the_members_it_lost(
            self, durable_env):
        """Counts, not membership: four admitted, two still replayable."""
        bridge = CascadeBridge()
        try:
            bridge._durable_staged_entries = [{
                "_work_id": "folded", "_signal_ids": ["a", "b"],
                "signal_id": "a", "severity": "medium",
            }]
            bridge._restore_classifier_work({
                "accounting": {"enqueued": 4, "dispatched": 4, "succeeded": 0,
                               "failed": 0, "dropped": 0, "dropped_in_flight": 0},
                "outstanding": [],
                "spooled": {"folded": 4},
                "spooled_inflight": ["folded"],
                "terminal_receipts": [],
            })
            bridge._complete_durable_restore()
            outcomes = bridge.get_stats()["llm_signal_outcomes_since_start"]
            # Two members were counted but never made durable: they close as
            # dropped instead of being replayed as if they had been.
            assert outcomes["dropped"] == 2
            assert bridge._llm_accounting_dropped_in_flight == 2
            assert outcomes["enqueued"] == 4
            assert outcomes["queued"] == 2
            assert outcomes["in_flight"] == 0
            assert outcomes["unattributed"] == 0
            assert outcomes["reconciled"] is True
        finally:
            bridge.close()


class TestServiceHealth:
    def test_health_reports_spool_and_checkpoint_state(self, durable_env, monkeypatch):
        from fastapi.testclient import TestClient
        import cascade_compression.service as service

        bridge = CascadeBridge()
        try:
            monkeypatch.setattr(service, "_bridge", bridge)
            client = TestClient(service.app)
            body = client.get("/health").json()
            queue = body["classification_queue"]
            assert queue["enabled"] is True
            assert queue["healthy"] is True
            assert queue["memory_checkpoint_healthy"] is True
            assert body["status"] in {"ok", "paused"}

            bridge._durable_memory_checkpoint_healthy = False
            body = client.get("/health").json()
            assert body["status"] == "degraded"
            assert body["classification_queue"]["memory_checkpoint_healthy"] is False
        finally:
            bridge.close()
