"""A capacity-evicted target retires its own member, not the whole record.

A completion record applies one classification to a batch of members, each
member being an independent (signal, memory) pair. When the archive capacity-
evicts a member's linked memory before the classification arrives, that member
can never apply. It used to take the entire record down with it.

The consequence was not theoretical. On 2026-12-08 cascade-aap discarded 100%
of the completions it produced (151 records in ~10 minutes, zero applied),
because the archive turns over roughly every 248 seconds while a record
queues for tens of hours -- so a dead member was the normal case, not the
exception, and the survivors were destroyed with it.

Two properties have to hold after the fix:

* Survivors are applied. A dead sibling is not evidence about them.
* The dead members are still *resolved*: counted as dropped, never as
  success, so ``succeeded + dropped == dispatched`` stays exact.
"""

from datetime import datetime, timezone
from uuid import UUID, uuid4

import pytest

from cascade_compression.bridge import CascadeBridge
from cascade_compression.cascade.protocol import Signal
import cascade_compression.classification_completion as completion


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


def seat(bridge, members, work_id="work-1", label="routine_noise"):
    """Stage a dispatched completion awaiting application."""
    record = {
        "result": {
            "label": label,
            "cache_hit": False,
            "provenance": {"authoritative_backend": "test"},
            "classifier_identity": "x" * 64,
            "completed_at": datetime.now(timezone.utc).isoformat(),
            "event_id": "y" * 64,
        },
        "members": members,
        # Real records carry the signal context: qualification counts key off
        # signal_type and the configured context keys.
        "context": {"signal_type": "pod_restart", "severity": "medium",
                    "namespace": "prod"},
        "next_member": 0,
    }
    bridge._completion_pending[work_id] = record
    bridge._classifier_inflight[work_id] = record
    bridge._llm_accounting_dispatched += len(members)
    return record


def live_member(bridge, index=0):
    """A member whose memory exists, so it can apply."""
    memory = bridge.memory_archive.store(
        make_signal(content={"message": f"container restarted ({index})"}))
    return [f"signal-{index}", str(memory.memory_id)]


def dead_member(index=99):
    """A member whose memory was capacity-evicted before application."""
    return [f"signal-{index}", str(uuid4())]


def test_survivors_apply_when_a_sibling_target_is_gone(bridge):
    """The record the old code threw away in full."""
    live = live_member(bridge, 0)
    dead = dead_member(1)
    seat(bridge, [live, dead])

    assert completion.apply(bridge, "work-1") is True

    # The survivor landed.
    memory = bridge.memory_archive.get(UUID(live[1]))
    assert memory is not None
    assert memory.classification == "routine_noise"
    # The dead member was resolved as a loss, not applied.
    assert bridge._llm_accounting_succeeded == 1
    assert bridge._llm_accounting_dropped == 1
    assert bridge._llm_dropped_target_evicted == 1
    assert "work-1" not in bridge._completion_pending
    assert "work-1" not in bridge._classifier_inflight


def test_all_targets_gone_is_still_a_named_drop(bridge):
    """Nothing applied, nothing claimed, everything counted."""
    seat(bridge, [dead_member(1), dead_member(2)])

    assert completion.apply(bridge, "work-1") is True

    assert bridge._llm_accounting_succeeded == 0
    assert bridge._llm_accounting_dropped == 2
    assert bridge._llm_dropped_target_evicted == 2
    assert "work-1" not in bridge._completion_pending
    assert "work-1" not in bridge._classifier_inflight


def test_accounting_closes_after_partial_eviction(bridge):
    """The exact invariant the fleet's counters are read against."""
    seat(bridge, [live_member(bridge, 0), dead_member(1), live_member(bridge, 2)])

    assert completion.apply(bridge, "work-1") is True

    assert (bridge._llm_accounting_succeeded
            + bridge._llm_accounting_dropped) == bridge._llm_accounting_dispatched
    assert bridge._llm_accounting_succeeded == 2
    assert bridge._llm_accounting_dropped == 1


def test_pruned_members_are_what_the_record_keeps(bridge):
    """A resumed record must not re-apply a member it already resolved."""
    record = seat(bridge, [live_member(bridge, 0), dead_member(1)])

    completion.apply(bridge, "work-1")

    # The resolved member is gone from the record, so no later pass can
    # count the same loss twice or resurrect the dead target.
    assert [m[0] for m in record["members"]] == ["signal-0"]


def test_pending_linkage_for_evicted_member_is_cleared(bridge):
    """A dead member must not leave a pending write-back pointing at nothing."""
    dead = dead_member(1)
    bridge._pending_memory_ids[dead[0]] = dead[1]
    seat(bridge, [dead])

    completion.apply(bridge, "work-1")

    assert dead[0] not in bridge._pending_memory_ids


def test_all_dropped_record_confers_no_qualification(bridge):
    """A record that applied nothing must not count as an observation.

    Qualification evidence is what eventually grants a rule authority. An
    all-evicted record never landed, so counting it would let authority
    accrue from work that does not exist.
    """
    before_noise = bridge.stats.llm_noise
    before_important = bridge.stats.llm_important
    seat(bridge, [dead_member(1), dead_member(2)], label="routine_noise")

    assert completion.apply(bridge, "work-1") is True

    assert bridge.stats.llm_noise == before_noise
    assert bridge.stats.llm_important == before_important
    assert "work-1" not in bridge._completion_pending


def test_survivors_still_confer_qualification(bridge):
    """The guard must not silence the observations that did land."""
    before_noise = bridge.stats.llm_noise
    seat(bridge, [live_member(bridge, 0), dead_member(1)], label="routine_noise")

    assert completion.apply(bridge, "work-1") is True

    assert bridge.stats.llm_noise == before_noise + 1
