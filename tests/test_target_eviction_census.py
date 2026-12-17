"""The eviction loss is two losses, and the split decides what to fix.

``llm_dropped_target_evicted`` counted every member whose linked memory was
gone before it could apply, without saying which outlet discarded it. On
2026-12-17 the fleet read one number and the two parts moved in opposite
directions: the pre-dispatch purge is the larger share, but only the
apply-time share is answered by keeping a target alive, and only the census
can say how much of either is critical/high work.

Properties pinned here:

* The outlets do not double count, and they close against the combined
  counter: ``predispatch + postdispatch == llm_dropped_target_evicted``.
* Every member lands in exactly one severity bucket of exactly one outlet,
  so ``members_total`` is the sum of its parts rather than an estimate.
* The census is per process (a roll restarts it) while the lifetime
  pre-dispatch total resumes -- reporting one under the other is how a
  lifetime total reads as a startup burst.
"""

from datetime import datetime, timezone
from uuid import uuid4

import json
import pytest

from cascade_compression.bridge import CascadeBridge
from cascade_compression.cascade.protocol import Signal
from cascade_compression.classifier import ClassificationResult
import cascade_compression.classification_completion as completion


def make_signal(severity="medium", content="container restarted"):
    return Signal(
        signal_type="pod_restart",
        severity=severity,
        source="node-1",
        namespace="prod",
        cluster="cluster-a",
        content={"message": content},
    )


@pytest.fixture
def bridge(monkeypatch, tmp_path):
    monkeypatch.setenv("CASCADE_STATE_FILE", str(tmp_path / "state.json"))
    monkeypatch.setenv("CASCADE_LEDGER_URL", "")
    b = CascadeBridge(llm_url="")
    assert b.memory_archive is not None
    try:
        yield b
    finally:
        b._completion_pending = {}
        b._completion_ack = set()
        b.close()


def census(bridge):
    return bridge.get_stats()["llm_target_eviction_census"]


def dead_entry(bridge, severity, members=1):
    """A queued entry whose linked memories are already gone."""
    bridge._enqueue_llm_signals([make_signal(
        severity=severity, content=f"container restarted ({uuid4()})")])
    # Critical/high take the priority lane, everything else the normal one.
    lane = (bridge._llm_priority_buffer
            if severity in {"critical", "high"} else bridge._llm_buffer)
    entry = lane[-1]
    entry["_memory_ids"] = {
        f"{entry['signal_id']}-{index}": str(uuid4())
        for index in range(members)
    }
    return entry


def seat(bridge, members, work_id="work-1", severity=None):
    """Stage a dispatched completion awaiting application."""
    context = {"signal_type": "pod_restart", "namespace": "prod"}
    if severity is not None:
        context["severity"] = severity
    record = {
        "result": {
            "label": "routine_noise",
            "cache_hit": False,
            "provenance": {"authoritative_backend": "test"},
            "classifier_identity": "x" * 64,
            "completed_at": datetime.now(timezone.utc).isoformat(),
            "event_id": "y" * 64,
        },
        "members": members,
        "context": context,
        "next_member": 0,
    }
    bridge._completion_pending[work_id] = record
    bridge._classifier_inflight[work_id] = record
    bridge._llm_accounting_dispatched += len(members)
    return record


def dead_member(index=99):
    return [f"signal-{index}", str(uuid4())]


class TestPreDispatchOutlet:
    def test_members_are_counted_per_severity(self, bridge):
        entries = [
            dead_entry(bridge, "high", members=2),
            dead_entry(bridge, "critical"),
            dead_entry(bridge, "medium", members=3),
        ]

        assert bridge._drop_dead_targets_locked(entries) == []

        reading = census(bridge)
        assert reading["members_predispatch"] == 6
        assert reading["predispatch_by_severity"] == {
            "critical": 1, "high": 2, "medium": 3}
        assert reading["members_postdispatch"] == 0
        assert reading["members_restore_discard"] == 0

    def test_a_member_count_not_an_entry_count(self, bridge):
        """Six entries of two members each is twelve lost classifications."""
        entries = [dead_entry(bridge, "high", members=2) for _ in range(6)]

        bridge._drop_dead_targets_locked(entries)

        reading = census(bridge)
        assert reading["members_predispatch"] == 12
        assert reading["predispatch_by_severity"] == {"high": 12}
        # The entry-level drop counter is a different unit and stays one.
        assert bridge.get_stats()["llm_dropped"] == 6


class TestPostDispatchOutlet:
    def test_the_record_severity_names_the_bucket(self, bridge):
        seat(bridge, [dead_member(1), dead_member(2)], severity="high")

        assert completion.apply(bridge, "work-1") is True

        reading = census(bridge)
        assert reading["members_postdispatch"] == 2
        assert reading["postdispatch_by_severity"] == {"high": 2}
        assert reading["members_predispatch"] == 0

    def test_a_record_that_predates_the_severity_context_reads_unknown(
            self, bridge):
        """A snapshot retained by an older build is still a loss."""
        seat(bridge, [dead_member(1)])

        assert completion.apply(bridge, "work-1") is True

        reading = census(bridge)
        assert reading["members_postdispatch"] == 1
        assert reading["postdispatch_by_severity"] == {"unknown": 1}

    def test_it_is_still_the_combined_counter_too(self, bridge):
        """Replacing the old number would have hidden it from every reader."""
        seat(bridge, [dead_member(1)])

        completion.apply(bridge, "work-1")

        assert bridge._llm_dropped_target_evicted == 1
        assert census(bridge)["members_combined_counter"] == 1


class TestTheOutletsClose:
    def test_predispatch_plus_postdispatch_is_the_combined_counter(self, bridge):
        bridge._drop_dead_targets_locked([
            dead_entry(bridge, "high", members=2),
            dead_entry(bridge, "critical"),
        ])
        seat(bridge, [dead_member(1), dead_member(2), dead_member(3)],
             severity="critical")

        completion.apply(bridge, "work-1")

        reading = census(bridge)
        assert reading["members_predispatch"] == 3
        assert reading["members_postdispatch"] == 3
        assert (reading["members_predispatch"] + reading["members_postdispatch"]
                == reading["members_combined_counter"]
                == bridge._llm_dropped_target_evicted)

    def test_every_member_lands_in_exactly_one_severity_bucket(self, bridge):
        bridge._drop_dead_targets_locked([
            dead_entry(bridge, "high", members=2),
            dead_entry(bridge, "low"),
        ])
        seat(bridge, [dead_member(1)], severity="high")
        completion.apply(bridge, "work-1")

        reading = census(bridge)
        assert sum(reading["predispatch_by_severity"].values()) == (
            reading["members_predispatch"])
        assert sum(reading["postdispatch_by_severity"].values()) == (
            reading["members_postdispatch"])
        assert sum(reading["restore_discard_by_severity"].values()) == (
            reading["members_restore_discard"])
        assert reading["members_total"] == (
            reading["members_predispatch"]
            + reading["members_postdispatch"]
            + reading["members_restore_discard"])

    def test_each_outlet_is_reported_in_stats(self, bridge):
        """A census with only a total would repeat the blind spot."""
        bridge._drop_dead_targets_locked([dead_entry(bridge, "high", members=2)])
        seat(bridge, [dead_member(1)], severity="critical")
        completion.apply(bridge, "work-1")

        reading = census(bridge)

        assert reading["scope"] == "since_process_start"
        assert reading["members_total"] == 3
        assert reading["predispatch_by_severity"] == {"high": 2}
        assert reading["postdispatch_by_severity"] == {"critical": 1}
        assert reading["members_predispatch_lifetime"] == 2


class TestRetainedContextCarriesSeverity:
    def test_retain_copies_the_severity_the_entry_was_queued_with(
            self, bridge, monkeypatch):
        # The apply path reads severity from the retained context, so it has
        # to be frozen with the record rather than looked up later: the entry
        # is gone by the time the result arrives.
        monkeypatch.setattr(completion, "resume", lambda *a, **k: False)
        bridge._enqueue_llm_signals([make_signal(severity="critical")])
        entry = bridge._llm_priority_buffer[-1]

        completion.retain(bridge, entry, ClassificationResult(
            label="real_incident", backend="fixture", model_revision="r1"))

        # The record is retained and waiting for its apply, not applied: a
        # False return here means "still pending", never "lost".
        record = bridge._completion_pending[entry["_work_id"]]
        assert record["context"]["severity"] == "critical"

    def test_the_retained_severity_reaches_the_post_dispatch_bucket(
            self, bridge, monkeypatch):
        """End to end: what `retain()` writes is what `apply()` counts."""
        monkeypatch.setattr(completion, "resume", lambda *a, **k: False)
        bridge._enqueue_llm_signals([make_signal(severity="critical")])
        entry = bridge._llm_priority_buffer[-1]
        completion.retain(bridge, entry, ClassificationResult(
            label="real_incident", backend="fixture", model_revision="r1"))
        # The target is capacity-evicted during the apply wait, which is the
        # loss this outlet exists to price.
        record = bridge._completion_pending[entry["_work_id"]]
        record["members"] = [["signal-x", str(uuid4())]]

        assert completion.apply(bridge, entry["_work_id"]) is True

        reading = census(bridge)
        assert reading["members_postdispatch"] == 1
        assert reading["postdispatch_by_severity"] == {"critical": 1}


class TestRestoreDiscardOutlet:
    def test_members_discarded_at_boot_are_counted_separately(
            self, monkeypatch, tmp_path):
        """A journal whose target is already gone is a loss, not a fence."""
        monkeypatch.setenv("CASCADE_STATE_FILE", str(tmp_path / "state.json"))
        monkeypatch.setenv("CASCADE_LEDGER_URL", "")
        monkeypatch.delenv("CASCADE_LLM_QUEUE_FILE", raising=False)
        work_id = str(uuid4())
        first = CascadeBridge(llm_url="")
        try:
            value = completion.freeze_result(
                first, {"_work_id": work_id}, ClassificationResult(
                    label="real_incident", backend="fixture", model_revision="r1"))
            first._completion_pending[work_id] = {
                "result": value,
                # Never stored, so the restored archive cannot contain it.
                "members": [["signal-x", str(uuid4())]],
                "context": {"signal_type": "pod_restart", "namespace": "prod",
                            "severity": "high"},
                "next_member": 0,
                "retained_at": datetime.now(timezone.utc).isoformat(),
            }
            assert first._save_state()
            saved = json.loads((tmp_path / "state.json").read_bytes())
            assert work_id in saved["classification_completion"]["pending"]
        finally:
            first.close()

        second = CascadeBridge(llm_url="")
        try:
            reading = census(second)
            assert reading["members_restore_discard"] == 1
            assert reading["restore_discard_by_severity"] == {"high": 1}
            # It was never counted here before, and it must not inflate the
            # two live outlets: the journal discarded it, not a live path.
            assert reading["members_predispatch"] == 0
            assert reading["members_postdispatch"] == 0
            assert second._llm_dropped_target_evicted == 0
            assert work_id not in second._completion_pending
        finally:
            second.close()


class TestScope:
    def test_the_census_restarts_on_a_roll_while_the_lifetime_total_resumes(
            self, monkeypatch, tmp_path):
        monkeypatch.setenv("CASCADE_STATE_FILE", str(tmp_path / "state.json"))
        monkeypatch.setenv("CASCADE_LEDGER_URL", "")
        first = CascadeBridge(llm_url="")
        try:
            entries = [
                dead_entry(first, "high", members=2),
                dead_entry(first, "critical"),
            ]
            assert first._drop_dead_targets_locked(entries) == []
            assert first._save_state()
        finally:
            first._llm_priority_buffer = []
            first._llm_buffer = []
            first.close()

        second = CascadeBridge(llm_url="")
        try:
            reading = census(second)
            # The lifetime total resumes, or a roll reads as a drop in loss.
            assert reading["members_predispatch_lifetime"] == 3
            # The census is a live rate and does not: mixing the two is how a
            # lifetime total reads as a startup burst.
            assert reading["members_predispatch"] == 0
            assert reading["members_total"] == 0
        finally:
            second.close()
