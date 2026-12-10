"""Classification admission is bounded by measured archive residency.

A queued classification can only be applied while its linked memory still
exists. cascade-aap on 2026-12-10 measured the failure at full strength:
44.7 formations/s against a 224 s residency, a queue 1,267 s deep, and 54 of
48,273 completed classifications applied (99.89 % discarded). No capacity
fixes that -- it would need to hold the backlog for as long as the backlog
takes, which is unbounded. These tests pin the two places the loss is now
answered: refuse work at admission that cannot be applied in time, and stop
paying a model call for work whose target is already gone.
"""

from datetime import datetime, timedelta, timezone
from uuid import uuid4

import pytest

from cascade_compression.bridge import CascadeBridge
from cascade_compression.cascade.memory import (
    _FORMATION_WINDOW,
    MemoryArchive,
)
from cascade_compression.cascade.protocol import Signal


def make_signal(severity="medium", signal_type="pod_restart"):
    return Signal(
        signal_type=signal_type,
        severity=severity,
        source="node-1",
        namespace="prod",
        cluster="cluster-a",
        content={"message": "container restarted"},
        labels={"domain": "k8s"},
    )


@pytest.fixture
def bridge():
    b = CascadeBridge()
    yield b
    b.close()


def set_residency(archive, seconds, capacity=None):
    """Pin the archive's measured residency without waiting for real time.

    Fills the formation window with evenly spaced marks so the estimate is a
    real measurement of a real interval, exactly as it is in production.
    """
    if capacity is not None:
        archive._max_capacity = capacity
    rate = archive._max_capacity / seconds
    archive._formation_marks.clear()
    start = 1_000.0
    for index in range(_FORMATION_WINDOW):
        archive._formation_marks.append(start + index / rate)


def age_queue(bridge, seconds):
    """Backdate the normal lane's head so its measured age is ``seconds``.

    Admission bounds the normal lane only, so this ages exactly the entry the
    measurement reads. Priority entries keep their real enqueue time.
    """
    stamped = (datetime.now(timezone.utc) - timedelta(seconds=seconds)).isoformat()
    for entry in bridge._llm_buffer:
        entry["_enqueued_at"] = stamped


class TestResidencyMeasurement:
    def test_unknown_rate_reports_no_measurement(self):
        archive = MemoryArchive(max_capacity=10_000)
        # Nothing has formed yet: callers must read this as "unknown", which
        # is what keeps admission open instead of shedding everything.
        assert archive.residency_seconds() == 0.0

    def test_a_handful_of_fast_formations_is_not_a_measurement(self):
        archive = MemoryArchive(max_capacity=10_000)
        # The seed-skew trap: two formations 1 ms apart would imply a 1,000/s
        # rate and a 10 s residency, and shed almost everything. The rate must
        # stay unknown until the window can carry an interval.
        for _ in range(3):
            archive._note_formation_unlocked()
        assert archive.residency_seconds() == 0.0

    def test_residency_is_capacity_over_measured_rate(self):
        archive = MemoryArchive(max_capacity=10_000)
        set_residency(archive, 20.0)
        assert archive.residency_seconds() == pytest.approx(20.0, rel=1e-3)

    def test_formation_tracks_a_rate(self):
        archive = MemoryArchive(max_capacity=1_000)
        for index in range(80):
            archive.store(make_signal(signal_type=f"t{index}"), classification="")
        assert archive._formation_rate_unlocked() > 0.0
        assert archive.residency_seconds() > 0.0

    def test_stats_reports_residency(self):
        archive = MemoryArchive(max_capacity=1_000)
        set_residency(archive, 100.0, capacity=1_000)
        assert archive.stats()["residency_seconds"] == pytest.approx(100.0, rel=1e-3)


class TestAdmissionBound:
    def test_sheds_when_the_head_has_outlived_the_archive(self, bridge):
        set_residency(bridge.memory_archive, 20.0)
        bridge._enqueue_llm_signals([make_signal()])
        assert len(bridge._llm_buffer) == 1
        age_queue(bridge, 120.0)

        bridge._enqueue_llm_signals([make_signal()])

        # The already-queued entry is untouched; only the new one is refused.
        assert len(bridge._llm_buffer) == 1
        assert bridge._llm_shed_target_expired == 1
        assert bridge._llm_shed_target_expired_by_severity["medium"] == 1
        # A refusal at the door is still a counted outcome, not an admission
        # that quietly stopped existing.
        assert bridge._llm_accounting_dropped == 1
        assert bridge.get_stats()["llm_signal_outcomes_since_start"]["unattributed"] == 0

    def test_priority_lane_is_not_shed_on_a_normal_lane_measurement(self, bridge):
        set_residency(bridge.memory_archive, 20.0)
        bridge._enqueue_llm_signals([make_signal()])
        age_queue(bridge, 120.0)

        bridge._enqueue_llm_signals([make_signal(severity="critical")])

        # Priority work dispatches ahead of the backlog, so its own wait is
        # short even when the normal lane is hopeless.
        assert len(bridge._llm_priority_buffer) == 1
        assert bridge._llm_shed_target_expired == 0

    def test_a_stale_priority_entry_does_not_shed_normal_work(self, bridge):
        set_residency(bridge.memory_archive, 20.0)
        bridge._enqueue_llm_signals([make_signal(severity="critical")])
        # The priority entry has waited far past the budget, but it dispatches
        # first and is therefore not evidence about a normal entry's wait.
        bridge._llm_priority_buffer[0]["_enqueued_at"] = (
            datetime.now(timezone.utc) - timedelta(seconds=600)).isoformat()

        bridge._enqueue_llm_signals([make_signal()])

        assert len(bridge._llm_buffer) == 1
        assert bridge._llm_shed_target_expired == 0

    def test_admits_normally_while_the_backlog_is_inside_the_window(self, bridge):
        set_residency(bridge.memory_archive, 600.0)
        bridge._enqueue_llm_signals([make_signal()])
        age_queue(bridge, 30.0)

        bridge._enqueue_llm_signals([make_signal(signal_type="other")])

        assert len(bridge._llm_buffer) == 2
        assert bridge._llm_shed_target_expired == 0

    def test_fails_open_before_the_rate_is_known(self, bridge):
        # A restart, an idle instance, or a fresh archive has no measurement.
        bridge.memory_archive._formation_marks.clear()
        bridge._enqueue_llm_signals([make_signal()])
        age_queue(bridge, 10_000.0)

        bridge._enqueue_llm_signals([make_signal(signal_type="other")])

        assert len(bridge._llm_buffer) == 2
        assert bridge._llm_shed_target_expired == 0

    def test_fraction_zero_restores_unconditional_admission(self, monkeypatch):
        monkeypatch.setenv("CASCADE_LLM_QUEUE_RESIDENCY_FRACTION", "0")
        b = CascadeBridge()
        try:
            set_residency(b.memory_archive, 1.0)
            b._enqueue_llm_signals([make_signal()])
            age_queue(b, 10_000.0)
            b._enqueue_llm_signals([make_signal(signal_type="other")])
            assert len(b._llm_buffer) == 2
            assert b._llm_shed_target_expired == 0
        finally:
            b.close()

    def test_shed_forgets_the_pending_memory_link(self, bridge):
        set_residency(bridge.memory_archive, 10.0)
        signal = make_signal()
        bridge._enqueue_llm_signals([make_signal()])
        age_queue(bridge, 100.0)
        memory_id = uuid4()
        bridge._pending_memory_ids[str(signal.signal_id)] = memory_id

        bridge._enqueue_llm_signals([signal])

        # A late result must not write back to an observation never admitted.
        assert str(signal.signal_id) not in bridge._pending_memory_ids


class TestPreDispatchDeadTarget:
    def test_drops_an_entry_whose_memory_is_gone(self, bridge):
        bridge._enqueue_llm_signals([make_signal()])
        entry = bridge._llm_buffer[0]
        entry["_memory_ids"] = {entry["signal_id"]: str(uuid4())}

        kept = bridge._drop_dead_targets_locked([entry])

        assert kept == []
        assert bridge._llm_dropped_dead_target_predispatch == 1
        assert bridge._llm_dropped_target_evicted == 1

    def test_keeps_an_entry_whose_memory_still_exists(self, bridge):
        signal = make_signal()
        memory = bridge.memory_archive.store(signal, classification="")
        bridge._enqueue_llm_signals([signal])
        entry = bridge._llm_buffer[0]
        entry["_memory_ids"] = {entry["signal_id"]: str(memory.memory_id)}

        kept = bridge._drop_dead_targets_locked([entry])

        assert kept == [entry]
        assert bridge._llm_dropped_dead_target_predispatch == 0

    def test_keeps_an_entry_with_no_readable_link(self, bridge):
        bridge._enqueue_llm_signals([make_signal()])
        entry = bridge._llm_buffer[0]
        entry["_memory_ids"] = {}

        # Absence of a link is not evidence the target was evicted.
        assert bridge._drop_dead_targets_locked([entry]) == [entry]

    def test_survives_when_any_member_is_alive(self, bridge):
        signal = make_signal()
        memory = bridge.memory_archive.store(signal, classification="")
        bridge._enqueue_llm_signals([signal])
        entry = bridge._llm_buffer[0]
        entry["_memory_ids"] = {
            entry["signal_id"]: str(uuid4()),
            "second": str(memory.memory_id),
        }

        # Sibling members are independent observations.
        assert bridge._drop_dead_targets_locked([entry]) == [entry]

    def test_the_log_line_is_throttled_but_the_counters_are_not(self, bridge, caplog):
        bridge._enqueue_llm_signals([make_signal(), make_signal(signal_type="x")])
        first, second = bridge._llm_buffer
        for entry in (first, second):
            entry["_memory_ids"] = {entry["signal_id"]: str(uuid4())}

        with caplog.at_level("WARNING"):
            assert bridge._drop_dead_targets_locked([first]) == []
            assert bridge._drop_dead_targets_locked([second]) == []

        # This resolves every batch on cascade-aap, so the line is throttled;
        # the counters stay exact, which is what an operator reads.
        assert len([r for r in caplog.records if "before dispatch" in r.getMessage()]) == 1
        assert bridge._llm_dropped_dead_target_predispatch == 2


class TestDispatchReleasesSlotForDeadWork:
    def test_all_dead_batch_spawns_no_worker_and_returns_the_slot(self, bridge):
        bridge._llm_url = "http://127.0.0.1:1"
        bridge._enqueue_llm_signals([make_signal()])
        entry = bridge._llm_buffer[0]
        entry["_memory_ids"] = {entry["signal_id"]: str(uuid4())}

        bridge._dispatch_llm_batches()

        assert bridge._llm_buffer == []
        assert bridge._llm_active_threads == 0
        assert bridge._llm_shed_target_expired == 0
        assert bridge._llm_dropped_dead_target_predispatch == 1
        # Retired before dispatch is a queued drop: the admission identity has
        # to close, or the loss reappears later as `unattributed`.
        assert bridge._llm_accounting_dropped == 1
        outcomes = bridge.get_stats()["llm_signal_outcomes_since_start"]
        assert outcomes["unattributed"] == 0
        assert outcomes["queued"] == 0


class TestCountersResumeAcrossRestart:
    def test_loss_counters_resume_with_their_parent(self, monkeypatch, tmp_path):
        monkeypatch.setenv("CASCADE_STATE_FILE", str(tmp_path / "state.json"))
        first = CascadeBridge()
        try:
            first._llm_dropped = 40
            first._llm_shed_target_expired = 7
            first._llm_shed_target_expired_by_severity["medium"] = 7
            first._llm_dropped_dead_target_predispatch = 33
            assert first._save_state()
        finally:
            first.close()

        second = CascadeBridge()
        try:
            # Census counters, not per-process flow: a roll must not make the
            # measured loss read as if it stopped.
            assert second._llm_dropped == 40
            assert second._llm_shed_target_expired == 7
            assert second._llm_shed_target_expired_by_severity["medium"] == 7
            assert second._llm_dropped_dead_target_predispatch == 33
        finally:
            second.close()
