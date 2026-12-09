"""Admission-path snapshots must be paid once per window, not per signal.

Measured on cascade-k8s 2026-12-09: one bridge snapshot is 45.4 MB of JSON /
12.2 MB gzipped (~0.5 s json + ~2.3 s gzip on the node), and the
spool-draining instance rewrote the file 10 times in 20 s. Every one of those
writes came from ``process()`` calling ``_save_state(settle=True)`` per
admitted signal, and the resulting GIL hold starved ``/health`` -- the same
mechanism that got the pod restarted by its liveness probe.

The fix: a ``settle`` write inside ``CASCADE_STATE_SAVE_MIN_INTERVAL_SECONDS``
of the last completed write is coalesced into one trailing clock write. It
still reports True (the bytes will be written), the state is already marked
dirty, and a crash inside the window replays the durable spool -- work can be
redone, never lost. Forced callers keep the strict behaviour.

These tests pin: one write per window on the admission path, strict writes
untouched, the trailing clock actually persisting the coalesced state, the
window being disableable, and a failed write not starting the window.
"""
import time

from cascade_compression import classification_completion as completion
from cascade_compression.bridge import CascadeBridge
from cascade_compression.cascade.protocol import Signal
from cascade_compression.classifier import ClassificationResult
from tests.test_final_memory_audit import admitted


def bridge_env(monkeypatch, tmp_path, *, window="60"):
    monkeypatch.setenv("CASCADE_STATE_FILE", str(tmp_path / "state.json"))
    monkeypatch.setenv("CASCADE_LLM_QUEUE_FILE", str(tmp_path / "work.sqlite3"))
    # Keep the 300 s maintenance tick out of the write counts.
    monkeypatch.setenv("CASCADE_STATE_FLUSH_INTERVAL_SECONDS", "300")
    monkeypatch.setenv("CASCADE_STATE_SAVE_MIN_INTERVAL_SECONDS", window)
    return CascadeBridge()


def completion_bridge(monkeypatch, tmp_path, *, window="60"):
    """A bridge whose completion path can actually dispatch a worker."""
    monkeypatch.setenv("CASCADE_STATE_FILE", str(tmp_path / "state.json"))
    monkeypatch.setenv("CASCADE_LLM_QUEUE_FILE", str(tmp_path / "work.sqlite3"))
    monkeypatch.setenv("CASCADE_LEDGER_URL", "")
    monkeypatch.setenv("CASCADE_STATE_FLUSH_INTERVAL_SECONDS", "300")
    monkeypatch.setenv("CASCADE_STATE_SAVE_MIN_INTERVAL_SECONDS", window)
    return CascadeBridge(llm_url="http://fixture.invalid")


def counting_writes(monkeypatch, bridge, *, result=True):
    """Replace the writer with a counter so no 45 MB file is produced."""
    calls = []

    def fake():
        calls.append(time.monotonic())
        return result

    monkeypatch.setattr(bridge, "_save_state_locked", fake)
    return calls


def wait(predicate, timeout=5.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return False


def test_admissions_inside_the_window_share_one_write(monkeypatch, tmp_path):
    bridge = bridge_env(monkeypatch, tmp_path)
    try:
        calls = counting_writes(monkeypatch, bridge)
        for _ in range(5):
            bridge._mark_state_dirty()
            assert bridge._save_state(settle=True) is True
        assert len(calls) == 1, calls
        # Deferred bytes are not on disk yet, so the covered generation must
        # not claim them: the trailing clock is what moves ``_saved_gen``.
        assert bridge._saved_gen < bridge._state_gen
        assert bridge._state_save_timer is not None
    finally:
        bridge.close()


def test_forced_writes_are_never_deferred(monkeypatch, tmp_path):
    bridge = bridge_env(monkeypatch, tmp_path)
    try:
        calls = counting_writes(monkeypatch, bridge)
        for _ in range(3):
            bridge._mark_state_dirty()
            assert bridge._save_state() is True
        assert len(calls) == 3, calls
    finally:
        bridge.close()


def test_the_trailing_clock_writes_the_coalesced_state(monkeypatch, tmp_path):
    bridge = bridge_env(monkeypatch, tmp_path, window="0.2")
    try:
        calls = counting_writes(monkeypatch, bridge)
        bridge._mark_state_dirty()
        assert bridge._save_state(settle=True) is True
        assert len(calls) == 1

        bridge._mark_state_dirty()
        assert bridge._save_state(settle=True) is True
        assert len(calls) == 1, "second admission inside the window wrote"

        assert wait(lambda: len(calls) == 2), "trailing clock never wrote"
        assert bridge._saved_gen == bridge._state_gen
        assert bridge._state_save_timer is None
    finally:
        bridge.close()


def test_zero_window_disables_coalescing(monkeypatch, tmp_path):
    bridge = bridge_env(monkeypatch, tmp_path, window="0")
    try:
        calls = counting_writes(monkeypatch, bridge)
        for _ in range(3):
            bridge._mark_state_dirty()
            assert bridge._save_state(settle=True) is True
        assert len(calls) == 3, calls
    finally:
        bridge.close()


def test_a_failed_write_does_not_start_the_window(monkeypatch, tmp_path):
    bridge = bridge_env(monkeypatch, tmp_path)
    try:
        calls = counting_writes(monkeypatch, bridge, result=False)
        bridge._mark_state_dirty()
        assert bridge._save_state(settle=True) is False
        assert len(calls) == 1

        # Same instant, next admission: the failed attempt must not have
        # started a window, so this one writes again.
        assert bridge._save_state(settle=True) is False
        assert len(calls) == 2, calls
    finally:
        bridge.close()


def test_a_failing_snapshot_is_never_deferred(monkeypatch, tmp_path):
    """The window must not put a known-broken snapshot 20 s behind the fence."""
    bridge = bridge_env(monkeypatch, tmp_path)
    try:
        calls = counting_writes(monkeypatch, bridge)
        bridge._mark_state_dirty()
        assert bridge._save_state(settle=True) is True
        assert len(calls) == 1

        # A previous attempt failed (``_save_state_locked`` counts it, does
        # not restart the window). The next admission must retry at once, so
        # the five-failure fence lands immediately instead of up to 100 s
        # later at one attempt per window.
        bridge._save_failures = 1
        bridge._mark_state_dirty()
        assert bridge._save_state(settle=True) is True
        assert len(calls) == 2, calls
        assert bridge._state_saves_deferred == 0
    finally:
        bridge.close()


def test_the_trailing_clock_retries_a_failed_write(monkeypatch, tmp_path):
    """A coalesced write that fails is retried, never just logged."""
    bridge = bridge_env(monkeypatch, tmp_path, window="0.2")
    try:
        results = iter([True, False, True, True])
        calls = []

        def fake():
            calls.append(time.monotonic())
            return next(results)

        monkeypatch.setattr(bridge, "_save_state_locked", fake)
        bridge._mark_state_dirty()
        assert bridge._save_state(settle=True) is True       # strict write
        bridge._mark_state_dirty()
        assert bridge._save_state(settle=True) is True       # coalesced
        assert len(calls) == 1

        assert wait(lambda: len(calls) == 2), "trailing clock never fired"
        # That write failed: the clock re-arms rather than dropping the bytes
        # on the floor, because an instance whose ingress stops has no other
        # caller to write them.
        assert wait(lambda: len(calls) == 3), "failed coalesced write was not retried"
        assert bridge._saved_gen == bridge._state_gen
    finally:
        bridge.close()


class TestAdmissionCheckpoint:
    """The gate between ingest and the durable spool.

    ``process()`` calls ``_checkpoint_classification_memories`` before
    admitting work to the spool, so a spool row can never reference a memory
    that no snapshot recorded. It used to pay the strict price on every
    request -- the writer behind cascade-k8s's six 17 MB snapshots per 20 s
    (image a848ebb, 2026-12-09), because the two ``settle=True`` call sites
    around it could not coalesce a write that happened before them.
    """

    def test_a_request_that_changed_nothing_pays_no_snapshot(
            self, monkeypatch, tmp_path):
        bridge = bridge_env(monkeypatch, tmp_path)
        try:
            assert bridge._durable_queue is not None
            calls = counting_writes(monkeypatch, bridge)
            assert bridge._checkpoint_classification_memories() is True
            assert len(calls) == 1, "the first snapshot still has to exist"

            for _ in range(4):
                assert bridge._checkpoint_classification_memories() is True
            assert len(calls) == 1, (
                f"{len(calls) - 1} snapshot(s) paid for requests that changed "
                "nothing")
            assert bridge._durable_memory_checkpoint_healthy is True
        finally:
            bridge.close()

    def test_an_admission_inside_the_window_is_coalesced(
            self, monkeypatch, tmp_path):
        bridge = bridge_env(monkeypatch, tmp_path)
        try:
            calls = counting_writes(monkeypatch, bridge)
            assert bridge._checkpoint_classification_memories() is True
            assert len(calls) == 1

            # What process() does after storing a survivor's memory.
            bridge._mark_state_dirty()
            assert bridge._checkpoint_classification_memories() is True
            assert len(calls) == 1, "the admission checkpoint bypassed the window"
            assert bridge._state_saves_deferred == 1
            # Admission may proceed because the bytes are owed, not because
            # they are durable: the trailing clock moves ``_saved_gen``.
            assert bridge._saved_gen < bridge._state_gen
            assert bridge._state_save_timer is not None
        finally:
            bridge.close()

    def test_a_memory_stored_after_the_snapshot_is_still_checkpointed(
            self, monkeypatch, tmp_path):
        bridge = bridge_env(monkeypatch, tmp_path, window="0")
        try:
            calls = counting_writes(monkeypatch, bridge)
            assert bridge._checkpoint_classification_memories() is True
            assert len(calls) == 1

            # ``store`` moves the archive without advancing the generation:
            # the skip must key on the archive, not only on the counter.
            bridge.memory_archive.store(Signal(
                signal_type="fixture", severity="medium",
                content={"message": "survivor"}))
            assert bridge._state_save_pending()
            assert bridge._checkpoint_classification_memories() is True
            assert len(calls) == 2, "an unrecorded memory was admitted to the spool"
        finally:
            bridge.close()

    def test_a_settle_write_never_reports_an_unwritten_archive_change(
            self, monkeypatch, tmp_path):
        bridge = bridge_env(monkeypatch, tmp_path, window="0.2")
        try:
            calls = counting_writes(monkeypatch, bridge)
            assert bridge._save_state(settle=True) is True
            assert len(calls) == 1

            bridge.memory_archive.store(Signal(
                signal_type="fixture", severity="medium",
                content={"message": "archive-only change"}))
            # The generation is already covered; only the fingerprint moved.
            assert bridge._saved_gen >= bridge._state_gen
            assert bridge._save_state(settle=True) is True
            assert wait(lambda: len(calls) == 2), (
                "an archive change was reported as settled without a write")
            assert bridge._saved_gen == bridge._state_gen
        finally:
            bridge.close()



class TestCompletionCoalescing:
    """Retention and application must not serialize the snapshot per result.

    ``retain`` and ``apply`` each used to call the strict writer, on the LLM
    worker thread, once per classification. Attribution on cascade-k8s
    2026-12-09 (py-spy, image c2b45d0) put the GIL in exactly that stack:

        _save_state_locked <- _save_state <- apply
                          <- resume <- retain <- _run_llm

    Two 59 MB snapshots per result at ~0.4 results/s saturated the write path
    and starved ``/health``. Both now ride the window, which is only safe
    because the spool row is not deleted until a snapshot actually contains
    its ack marker (``classification_completion.acknowledge``): the window can
    cost a replay, never a silent loss.
    """

    def test_a_coalesced_completion_keeps_its_spool_row(
            self, monkeypatch, tmp_path):
        bridge = completion_bridge(monkeypatch, tmp_path, window="60")
        try:
            calls = counting_writes(monkeypatch, bridge)
            entry, _ = admitted(bridge)
            assert len(calls) == 1, "the first snapshot still has to exist"
            assert bridge._durable_queue.stats()["pending_entries"] == 1

            assert completion.retain(bridge, entry, ClassificationResult(
                label="real_incident", backend="fixture", model_revision="r1"))
            work_id = entry["_work_id"]

            # Both the retention and the application rode the window.
            assert len(calls) == 1, "a completion paid a second full snapshot"
            assert bridge._state_saves_deferred >= 1
            assert bridge._completion_pending == {}
            assert bridge._completion_ack == {work_id}
            # No completed snapshot contains the marker, so its row must
            # survive: deleting it here would be the one unrecoverable loss.
            assert bridge._acked_durable == set()
            assert bridge._durable_queue.stats()["pending_entries"] == 1, (
                "the spool row was deleted on an ack no snapshot contains")
        finally:
            bridge.close()

    def test_the_row_goes_only_after_a_snapshot_carries_the_ack(
            self, monkeypatch, tmp_path):
        bridge = completion_bridge(monkeypatch, tmp_path, window="0.2")
        try:
            calls = counting_writes(monkeypatch, bridge)
            entry, _ = admitted(bridge)
            assert completion.retain(bridge, entry, ClassificationResult(
                label="real_incident", backend="fixture", model_revision="r1"))
            work_id = entry["_work_id"]
            assert bridge._durable_queue.stats()["pending_entries"] == 1

            # The trailing clock lands the marker; only then may it be
            # acknowledged away.
            assert wait(lambda: work_id in bridge._acked_durable), (
                "the trailing clock never made the ack durable")
            assert bridge._durable_queue.stats()["pending_entries"] == 1
            assert completion.acknowledge(bridge) is True
            assert bridge._durable_queue.stats()["pending_entries"] == 0
            assert bridge._completion_ack == set()
            assert len(calls) == 2, calls
        finally:
            bridge.close()

    def test_dispatch_runs_while_an_ack_awaits_its_snapshot(
            self, monkeypatch, tmp_path):
        """A finished result must not stall the classifier for a window."""
        bridge = completion_bridge(monkeypatch, tmp_path, window="60")
        try:
            counting_writes(monkeypatch, bridge)
            entry, _ = admitted(bridge)
            work_id = entry["_work_id"]
            # Finished in memory, marker not yet in any snapshot.
            bridge._completion_ack.add(work_id)
            bridge._acked_durable.clear()
            assert bridge._completion_pending == {}

            ran = []
            monkeypatch.setattr(bridge, "_run_llm", lambda batch: ran.append(batch))
            bridge._dispatch_llm_batches()

            assert wait(lambda: bool(ran)), "dispatch stalled on an awaiting ack"
            assert bridge._llm_buffer == []
            assert bridge._llm_active_threads == 1
        finally:
            bridge.close()

    def test_a_crash_inside_the_window_replays_the_member(
            self, monkeypatch, tmp_path):
        """The spool row is the only surviving copy; it must still be there."""
        import json
        import subprocess
        import sys

        state = tmp_path / "state.json"
        monkeypatch.setenv("CASCADE_STATE_FILE", str(state))
        monkeypatch.setenv("CASCADE_LLM_QUEUE_FILE", str(tmp_path / "work.sqlite3"))
        monkeypatch.setenv("CASCADE_LEDGER_URL", "")
        monkeypatch.setenv("CASCADE_STATE_FLUSH_INTERVAL_SECONDS", "300")
        child = """
import os
from cascade_compression import bridge as module
from cascade_compression import classification_completion as completion
from cascade_compression.classifier import ClassificationResult
from tests.test_final_memory_audit import admitted

b = module.CascadeBridge(llm_url="http://fixture.invalid")
entry, links = admitted(b)
assert completion.retain(b, entry, ClassificationResult(
    label="real_incident", backend="fixture", model_revision="r1"))
assert b._completion_ack and not b._acked_durable
assert b._durable_queue.stats()["pending_entries"] == 1
os._exit(48)
"""
        proc = subprocess.run([sys.executable, "-c", child], timeout=30,
                              capture_output=True, text=True,
                              env={**__import__("os").environ,
                                   "CASCADE_STATE_FILE": str(state),
                                   "CASCADE_LLM_QUEUE_FILE": str(tmp_path / "work.sqlite3"),
                                   "CASCADE_LEDGER_URL": "",
                                   "CASCADE_STATE_SAVE_MIN_INTERVAL_SECONDS": "60"})
        assert proc.returncode == 48, proc.stderr
        journal = json.loads(state.read_text())["classification_completion"]
        assert not journal["pending"]
        assert not journal["acknowledge"]

        # Restart: the applied-but-unrecorded member is replayed from the
        # spool rather than lost, and lands exactly once.
        monkeypatch.setenv("CASCADE_STATE_SAVE_MIN_INTERVAL_SECONDS", "0.2")
        restored = CascadeBridge(llm_url="http://fixture.invalid")
        try:
            assert restored._completion_pending == {}
            assert restored._durable_queue.stats()["pending_entries"] == 1
            from unittest.mock import Mock
            restored.classifier.classify = Mock(return_value=ClassificationResult(
                label="real_incident", backend="fixture", model_revision="r1"))
            restored._dispatch_llm_batches()
            assert restored.wait_for_llm(10), "the spool replay never completed"
            assert restored.classifier.classify.call_count == 1
            assert restored._durable_queue.stats()["pending_entries"] == 0
        finally:
            restored.close()

    def test_a_withdrawn_authority_still_pays_a_strict_snapshot(
            self, monkeypatch, tmp_path):
        """Counting rides the window; demotion does not.

        A negative result that deactivates a type is a safety decision: a
        crash must not restore suppression authority a classifier already
        withdrew. That write stays strict even though the counting path
        around it is coalesced.
        """
        bridge = completion_bridge(monkeypatch, tmp_path, window="60")
        try:
            calls = counting_writes(monkeypatch, bridge)
            entry, _ = admitted(bridge)
            assert len(calls) == 1
            bridge._activated_types.add("fixture")

            assert completion.retain(bridge, entry, ClassificationResult(
                label="real_incident", backend="fixture", model_revision="r1"))

            assert len(calls) == 2, "the withdrawal was deferred"
            # The strict write carries the marker too, so apply's inline
            # acknowledge may delete the row in the same pass.
            assert bridge._completion_ack == set()
            assert bridge._durable_queue.stats()["pending_entries"] == 0
        finally:
            bridge.close()
