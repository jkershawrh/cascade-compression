"""The spool can hold a row that nothing in the process can reach.

A row exists in ``work`` only so ``_dispatch_llm_batches`` can pick it up. On
cascade-aap 2026-12-16 one row born 2026-12-15T21:11:14Z was absent from the
RAM buffers, the in-flight map, the completion and ack markers, the staged
changes, and the state snapshot, so nothing would ever dispatch it and nothing
would delete it before its 24 h TTL. Because ``llm_oldest_queue_age_seconds``
is the spool's ``MIN(born)``, that single row made the instance report 58,596 s
of queue age against a real backlog of about 32 min for a full day -- an alarm
that is always ringing, and therefore no alarm at all.

These tests pin the audit that makes such a row visible: what counts as an
owner, what does not, and the rule that the audit reports and never reaps.
"""

import time
from datetime import datetime, timedelta, timezone
from uuid import uuid4

import pytest

from cascade_compression.bridge import CascadeBridge
from cascade_compression.cascade.protocol import Signal


def make_signal(severity="medium", signal_type="pod_restart", marker=""):
    return Signal(
        signal_type=signal_type,
        severity=severity,
        source="node-1",
        namespace="prod",
        cluster="cluster-a",
        content={"message": f"container restarted {marker}"},
        labels={"domain": "k8s"},
    )


def orphan_entry(work_id, *, age_seconds=300):
    """A spool record shaped as ``apply`` and ``restore`` require.

    Written straight to the spool, never to a queue, which is the state the
    audit exists to find.
    """
    signal_id = str(uuid4())
    return {
        "_work_id": work_id,
        "signal_id": signal_id,
        "_signal_ids": [signal_id],
        "_memory_ids": {},
        "signal_type": "pod_restart",
        "severity": "info",
        "labels": {},
        "content": {"message": "held"},
        "_enqueued_at": (
            datetime.now(timezone.utc) - timedelta(seconds=age_seconds)
        ).isoformat(),
    }


def put_unreachable_row(bridge, *, age_seconds=300):
    """Persist a row the process has no handle on and return its id."""
    work_id = str(uuid4())
    assert bridge._durable_queue.apply(
        {work_id: orphan_entry(work_id, age_seconds=age_seconds)})
    return work_id


@pytest.fixture
def bridge(tmp_path, monkeypatch):
    monkeypatch.setenv("CASCADE_STATE_FILE", str(tmp_path / "state.json"))
    monkeypatch.setenv("CASCADE_LLM_QUEUE_FILE", str(tmp_path / "queue.sqlite3"))
    monkeypatch.setenv("CASCADE_LEDGER_URL", "")
    b = CascadeBridge()
    yield b
    b.close()


@pytest.fixture
def queued(bridge):
    # Distinct content: equal payloads coalesce into a single queue entry, and
    # these tests are about rows, not about the fold.
    bridge._enqueue_llm_signals([make_signal(marker=str(index)) for index in range(3)])
    return bridge


class TestAuditRows:
    def test_reading_the_table_does_not_use_the_counters(self, queued):
        rows = queued._durable_queue.audit_rows()

        assert len(rows) == 3
        assert {row[0] for row in rows} == set(queued._durable_persisted_ids)
        assert all(isinstance(row[1], float) for row in rows)
        assert all(isinstance(row[2], int) and row[2] > 0 for row in rows)

    def test_rows_come_back_oldest_first(self, bridge):
        first = put_unreachable_row(bridge, age_seconds=600)
        second = put_unreachable_row(bridge, age_seconds=60)

        assert [row[0] for row in bridge._durable_queue.audit_rows()] == [
            first, second]


class TestOwnership:
    def test_queued_work_is_owned(self, queued):
        audit = queued.audit_spool_ownership()

        assert audit["rows"] == 3
        assert audit["owned_rows"] == 3
        assert audit["unowned_rows"] == 0
        assert audit["unowned_bytes"] == 0
        assert audit["unowned_oldest_age_seconds"] == 0.0
        assert audit["unowned_sample"] == []
        assert "error" not in audit

    def test_a_row_the_process_cannot_reach_is_reported(self, bridge):
        work_id = put_unreachable_row(bridge, age_seconds=3600)
        size = {row[0]: row[2] for row in bridge._durable_queue.audit_rows()}

        audit = bridge.audit_spool_ownership()

        assert audit["rows"] == 1
        assert audit["owned_rows"] == 0
        assert audit["unowned_rows"] == 1
        assert audit["unowned_bytes"] == size[work_id]
        assert audit["unowned_oldest_age_seconds"] >= 3600
        assert audit["unowned_sample"] == [work_id]

    def test_queued_and_unreachable_are_separated(self, queued):
        work_id = put_unreachable_row(queued)

        audit = queued.audit_spool_ownership()

        assert audit["rows"] == 4
        assert audit["owned_rows"] == 3
        assert audit["unowned_rows"] == 1
        assert audit["unowned_sample"] == [work_id]

    @pytest.mark.parametrize("kind", [
        "buffer", "classifier_inflight", "executing", "completion_pending",
        "completion_ack", "staged_change", "restore_set",
    ])
    def test_every_owner_the_process_keeps_counts_as_owned(self, bridge, kind):
        work_id = put_unreachable_row(bridge)
        if kind == "buffer":
            bridge._llm_buffer.append({"_work_id": work_id})
        elif kind == "classifier_inflight":
            bridge._classifier_inflight[work_id] = {"_work_id": work_id}
        elif kind == "executing":
            bridge._executing_work_ids.add(work_id)
        elif kind == "completion_pending":
            bridge._completion_pending[work_id] = {"work_id": work_id}
        elif kind == "completion_ack":
            bridge._completion_ack.add(work_id)
        elif kind == "staged_change":
            bridge._durable_dirty[work_id] = {"_work_id": work_id}
        elif kind == "restore_set":
            bridge._durable_staged_entries.append({"_work_id": work_id})

        audit = bridge.audit_spool_ownership()

        assert audit["unowned_rows"] == 0
        assert audit["owned_rows"] == 1

    def test_the_audit_never_reaps(self, bridge):
        work_id = put_unreachable_row(bridge)

        bridge.audit_spool_ownership()

        assert [row[0] for row in bridge._durable_queue.audit_rows()] == [work_id]
        assert bridge._durable_queue.stats()["counters"].get("expired", 0) == 0
        assert bridge._durable_queue.stats()["pending_entries"] == 1

    def test_the_sample_is_bounded_and_oldest_first(self, bridge):
        ids = [
            put_unreachable_row(bridge, age_seconds=age)
            for age in (900, 800, 700, 600, 500, 400, 300, 200)
        ]

        audit = bridge.audit_spool_ownership()

        assert audit["rows"] == 8
        assert audit["unowned_rows"] == 8
        assert len(audit["unowned_sample"]) == 5
        assert audit["unowned_sample"] == ids[:5]
        assert audit["unowned_oldest_age_seconds"] >= 900


class TestStatsSurface:
    def test_the_keys_are_absent_until_an_audit_runs(self, queued):
        stats = queued.get_stats()

        assert stats["spool_rows"] is None
        assert stats["spool_unowned_rows"] is None
        assert stats["spool_unowned_bytes"] is None
        assert stats["spool_unowned_oldest_age_seconds"] is None
        assert stats["spool_audit_checked_at"] is None
        assert stats["spool_audit_age_seconds"] is None

    def test_the_audit_is_published_with_its_age(self, bridge):
        work_id = put_unreachable_row(bridge)
        bridge.audit_spool_ownership()

        stats = bridge.get_stats()

        assert stats["spool_rows"] == 1
        assert stats["spool_owned_rows"] == 0
        assert stats["spool_unowned_rows"] == 1
        assert stats["spool_unowned_bytes"] > 0
        assert stats["spool_unowned_oldest_age_seconds"] >= 300
        assert stats["spool_unowned_sample"] == [work_id]
        assert stats["spool_audit_error"] is None
        assert isinstance(stats["spool_audit_age_seconds"], float)
        assert stats["spool_audit_age_seconds"] >= 0.0

    def test_a_failed_audit_does_not_read_as_clean(self, bridge, monkeypatch):
        def broken():
            raise RuntimeError("database is locked")

        monkeypatch.setattr(bridge._durable_queue, "audit_rows", broken)

        audit = bridge.audit_spool_ownership()
        stats = bridge.get_stats()

        assert audit["unowned_rows"] is None
        assert stats["spool_unowned_rows"] is None
        assert stats["spool_unowned_bytes"] is None
        assert "RuntimeError" in stats["spool_audit_error"]


class TestDispatchClock:
    def test_the_dispatch_loop_audits_on_its_clock(self, bridge, monkeypatch):
        reads = []
        real = bridge._durable_queue.audit_rows

        def counted():
            reads.append(time.monotonic())
            return real()

        monkeypatch.setattr(bridge._durable_queue, "audit_rows", counted)
        monkeypatch.setattr(
            bridge, "_classification_dispatch_enabled", lambda: True)

        bridge._dispatch_llm_batches()
        bridge._dispatch_llm_batches()

        assert len(reads) == 1
        assert bridge.get_stats()["spool_rows"] == 0
