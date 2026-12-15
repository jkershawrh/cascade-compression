"""Two silent surfaces, served instead of inferred.

``get_route_ledger()`` existed but was reachable only from the CLI export, so a
running instance could not be asked where its own signals went, and the purge
that discards critical/high work before dispatch left no trace outside a
counter in that process. These tests pin what a reader is now given: a route
partition that admits its own gap, and a bounded receipt for dropped
critical/high work that cannot become traffic of its own.
"""

import json
import time
from uuid import uuid4

import pytest

from cascade_compression.bridge import CascadeBridge
from cascade_compression.cascade.protocol import Signal
from cascade_compression.integrations import ledger as ledger_module
from cascade_compression.integrations.ledger import (
    QUEUE_DROP_ENTRY_TYPE,
    build_queue_drop_entry,
)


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


def make_dead_entry(bridge, severity="critical"):
    """Queue one signal and mark its linked memory as already evicted."""
    bridge._enqueue_llm_signals([make_signal(severity=severity)])
    lane = (bridge._llm_priority_buffer
            if severity in {"critical", "high"} else bridge._llm_buffer)
    entry = lane[0]
    entry["_memory_ids"] = {entry["signal_id"]: str(uuid4())}
    return entry


def drop_dead(bridge, severity="critical"):
    entry = make_dead_entry(bridge, severity=severity)
    lane = (bridge._llm_priority_buffer
            if severity in {"critical", "high"} else bridge._llm_buffer)
    lane.remove(entry)
    assert bridge._drop_dead_targets_locked([entry]) == []


class TestRoutePartition:
    def test_routes_partition_the_processed_population(self, bridge):
        bridge.process([make_signal() for _ in range(4)])
        bridge.process([make_signal(severity="critical", signal_type=f"c{i}")
                        for i in range(2)])

        partition = bridge.get_route_partition()

        assert partition["processed"] == 6
        assert partition["routed"] == 6
        assert partition["unaccounted"] == 0
        assert partition["complete"] is True
        assert partition["scope"] == "since_process_start"

    def test_a_route_the_ledger_does_not_name_stays_visible(self, bridge):
        bridge.process([make_signal()])
        # A path that counted a signal but recorded no route must read as a
        # gap, not round to a complete partition.
        bridge.stats.signals_processed += 1

        partition = bridge.get_route_partition()

        assert partition["processed"] == 2
        assert partition["routed"] == 1
        assert partition["unaccounted"] == 1
        assert partition["complete"] is False


class TestQueueDropReceiptContents:
    def test_only_critical_and_high_enter_the_window(self, bridge):
        bridge._ledger_url = "http://ledger.invalid/api/entries"
        drop_dead(bridge, severity="critical")
        drop_dead(bridge, severity="medium")

        window = bridge._queue_drop_window
        assert window["entries"] == 1
        assert window["members"] == 1
        assert window["by_severity"] == {"critical": 1}
        assert window["reason"] == "dead_predispatch"

    def test_no_window_without_a_ledger(self, bridge):
        assert bridge._ledger_url == ""
        drop_dead(bridge, severity="critical")

        assert bridge._queue_drop_window["members"] == 0
        assert bridge.flush_queue_drop_receipt() is False

    def test_the_entry_carries_counts_not_signal_identity(self, bridge):
        receipt = {
            "reason": "dead_predispatch",
            "window_seconds": 18.0,
            "dropped_entries": 2,
            "dropped_members": 3,
            "dropped_by_severity": {"critical": 2},
            "cumulative_members": 9,
            # Not part of the contract: nothing here may reach the body.
            "signal_ids": ["abc"], "namespace": "prod",
        }

        entry = build_queue_drop_entry(receipt, "kubernetes")

        assert entry["entry_type"] == QUEUE_DROP_ENTRY_TYPE
        body = json.loads(entry["content"])
        assert set(body) == {
            "system_id", "domain", "reason", "window_seconds",
            "dropped_entries", "dropped_members", "dropped_by_severity",
            "cumulative_members",
        }
        assert body["domain"] == "kubernetes"
        assert body["dropped_by_severity"] == {"critical": 2}
        assert "abc" not in entry["content"]


class TestQueueDropReceiptDelivery:
    def test_a_delivered_receipt_empties_the_window(self, bridge, monkeypatch):
        sent = []
        monkeypatch.setattr(
            ledger_module, "post_entry",
            lambda url, token, entry: sent.append(entry) or True)
        bridge._ledger_url = "http://ledger.invalid/api/entries"
        drop_dead(bridge, severity="high")

        assert bridge.flush_queue_drop_receipt() is True

        assert len(sent) == 1
        assert sent[0]["entry_type"] == QUEUE_DROP_ENTRY_TYPE
        assert bridge._queue_drop_window["members"] == 0
        assert bridge._queue_drop_receipt_sent == 1
        assert bridge._queue_drop_receipt_failed == 0
        assert bridge._queue_drop_receipt_last_at

    def test_an_empty_window_is_not_a_receipt(self, bridge, monkeypatch):
        calls = []
        monkeypatch.setattr(
            ledger_module, "post_entry",
            lambda url, token, entry: calls.append(entry) or True)
        bridge._ledger_url = "http://ledger.invalid/api/entries"

        assert bridge.flush_queue_drop_receipt() is False

        assert calls == []
        assert bridge._queue_drop_receipt_sent == 0

    def test_a_failed_delivery_keeps_the_loss(self, bridge, monkeypatch):
        monkeypatch.setattr(
            ledger_module, "post_entry", lambda url, token, entry: False)
        bridge._ledger_url = "http://ledger.invalid/api/entries"
        drop_dead(bridge, severity="critical")

        assert bridge.flush_queue_drop_receipt() is False

        # A receipt for lost work that vanishes when delivery fails is the
        # blind spot the channel exists to close.
        window = bridge._queue_drop_window
        assert window["entries"] == 1
        assert window["members"] == 1
        assert window["by_severity"] == {"critical": 1}
        assert bridge._queue_drop_receipt_failed == 1
        assert bridge._queue_drop_receipt_sent == 0

    def test_a_raised_delivery_does_not_escape(self, bridge, monkeypatch):
        def explode(url, token, entry):
            raise RuntimeError("gateway down")

        monkeypatch.setattr(ledger_module, "post_entry", explode)
        bridge._ledger_url = "http://ledger.invalid/api/entries"
        drop_dead(bridge, severity="critical")

        assert bridge.flush_queue_drop_receipt() is False
        assert bridge._queue_drop_window["members"] == 1
        assert "gateway down" in bridge._queue_drop_receipt_last_error


class TestQueueDropReceiptRate:
    def test_the_interval_defaults_to_the_ceiling(self, bridge, monkeypatch):
        monkeypatch.delenv("CASCADE_QUEUE_DROP_RECEIPT_INTERVAL_SECONDS", raising=False)
        assert bridge._queue_drop_receipt_interval() == (
            CascadeBridge.QUEUE_DROP_RECEIPT_MIN_INTERVAL_SECONDS)
        # One per 18 s is the 200/hour cap.
        assert 3600 / bridge._queue_drop_receipt_interval() <= 200

    def test_the_environment_may_only_lengthen_it(self, bridge, monkeypatch):
        monkeypatch.setenv("CASCADE_QUEUE_DROP_RECEIPT_INTERVAL_SECONDS", "1")
        assert bridge._queue_drop_receipt_interval() == (
            CascadeBridge.QUEUE_DROP_RECEIPT_MIN_INTERVAL_SECONDS)

        monkeypatch.setenv("CASCADE_QUEUE_DROP_RECEIPT_INTERVAL_SECONDS", "3600")
        assert bridge._queue_drop_receipt_interval() == 3600.0

    def test_a_bad_environment_value_falls_back_to_the_ceiling(self, bridge, monkeypatch):
        monkeypatch.setenv("CASCADE_QUEUE_DROP_RECEIPT_INTERVAL_SECONDS", "soon")
        assert bridge._queue_drop_receipt_interval() == (
            CascadeBridge.QUEUE_DROP_RECEIPT_MIN_INTERVAL_SECONDS)

    def test_the_timer_needs_a_ledger(self, bridge):
        assert bridge.start_queue_drop_receipt_timer() is False

    def test_the_timer_delivers_a_pending_window(self, bridge, monkeypatch):
        sent = []
        monkeypatch.setattr(
            ledger_module, "post_entry",
            lambda url, token, entry: sent.append(entry) or True)
        # The floor is read when the timer starts, so lowering it here is the
        # only way to exercise the tick without an 18 s test.
        monkeypatch.setattr(
            CascadeBridge, "QUEUE_DROP_RECEIPT_MIN_INTERVAL_SECONDS", 0.05)
        bridge._ledger_url = "http://ledger.invalid/api/entries"
        drop_dead(bridge, severity="critical")
        assert bridge.start_queue_drop_receipt_timer() is True

        deadline = time.monotonic() + 5.0
        while not sent and time.monotonic() < deadline:
            time.sleep(0.01)

        # The write happens on the timer, never on the drop path: no dispatch
        # call was made after the drop.
        assert len(sent) == 1
        assert bridge._queue_drop_window["members"] == 0

    def test_stats_report_the_channel(self, bridge):
        stats = bridge.get_stats()
        for key in ("queue_drop_receipts_sent", "queue_drop_receipts_failed",
                    "queue_drop_receipt_pending_members",
                    "queue_drop_receipt_last_at", "queue_drop_receipt_last_error"):
            assert key in stats
        assert stats["queue_drop_receipt_pending_members"] == 0
