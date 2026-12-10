"""Tests for continuous validation: shadow sampling and time-bounded activation.

Validates:
- Shadow validation: suppressed signals sampled and sent to LLM for re-check
- Time-bounded activation: agents expire after TTL and must re-qualify
- Integration: shadow + TTL + GCL demotion all produce provenance events
"""

import json
import time
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock, patch
from uuid import uuid4

import pytest

from cascade_compression.bridge import CascadeBridge, _is_noise_classification
from cascade_compression.cascade.pipeline import CascadeResult
from cascade_compression.cascade.promotion import AgentMetrics, PromotionEngine, RuleAgent
from cascade_compression.cascade.protocol import CascadeDecision, Outcome, Signal
from cascade_compression.classifier import ClassificationResult

from tests.helpers import make_signal as _make_signal


@pytest.fixture
def bridge(tmp_path, monkeypatch):
    monkeypatch.setenv("CASCADE_STATE_FILE", str(tmp_path / "state.json"))
    b = CascadeBridge(domain="test")
    b.enabled = True
    b._llm_url = ""
    b._shadow_sample_rate = 1.0  # 100% for deterministic tests
    # The per-minute admission ceiling bounds real deployments; hold it open
    # here so a rate limit cannot silently reinterpret "sample everything".
    b._shadow_max_per_minute = 1_000.0
    b.corpus_analyzer.maybe_analyze = lambda: []
    yield b
    b.close()


def classify_noise(b, monkeypatch, count, signal_type="event_noise",
                   namespace="prod"):
    """Drive the real queue, worker, qualification hook and outcome accounting
    with a synthetic classifier backend. No provider or model is loaded."""
    monkeypatch.setattr(b.classifier, "classify", lambda *args: ClassificationResult(
        label="routine_noise", backend="synthetic", authoritative_backend="synthetic",
        model_revision="synthetic"))
    signals = [Signal(signal_type=signal_type, severity="low", namespace=namespace,
                      source="synthetic-host", content={"value": i})
               for i in range(count)]
    assert b._enqueue_llm_signals(signals)
    monkeypatch.setattr(b, "_classification_dispatch_enabled", lambda: True)
    b._dispatch_llm_batches()
    deadline = time.monotonic() + 5
    while b._llm_active_threads and time.monotonic() < deadline:
        time.sleep(0.005)
    assert b._llm_active_threads == 0
    assert not b._classifier_inflight


def qualify_type_agent(b, monkeypatch, signal_type="event_noise",
                       name="noise_agent"):
    """Activate a type agent through the real qualification path."""
    metrics = AgentMetrics(name=name, config={
        "signal_type": signal_type, "pattern_type": "dominant_type"})
    b._agent_metrics[name] = metrics
    b._agent_rules[name] = RuleAgent({
        "name": name, "signal_types": [signal_type],
        "condition": {"field": "value", "operator": "lt", "value": 10}})
    classify_noise(b, monkeypatch, 200, signal_type=signal_type)
    b._discover_and_promote()
    assert signal_type in b._activated_types
    assert b._agent_metrics[name].tier == "nano"
    return metrics


def qualify_context(b, monkeypatch, signal_type="noise_type",
                    namespace="namespace-a"):
    """Activate a contextual suppressor through the real qualification path."""
    b._agent_metrics.clear()
    b._agent_rules.clear()
    classify_noise(b, monkeypatch, 200, signal_type=signal_type,
                   namespace=namespace)
    b._discover_and_promote()
    assert namespace in b._activated_contexts[signal_type]
    return next(
        item for item in b._agent_metrics.values()
        if item.config.get("pattern_type") == "contextual_noise"
    )


class TestShadowSampling:
    def test_queue_shadow_samples_from_activated_agents(self, bridge):
        sig = _make_signal("event_noise")
        bridge._activated_types = {"event_noise"}
        result = CascadeResult(
            total_signals=1,
            decisions=[CascadeDecision(
                signal_id=sig.signal_id,
                agent_name="dominant_noise_suppressor",
                outcome=Outcome.SUPPRESS,
                confidence=0.9,
            )],
            remaining=[],
        )
        bridge._queue_shadow_samples(result, [sig])
        assert len(bridge._shadow_buffer) == 1
        assert bridge._shadow_buffer[0]["signal_type"] == "event_noise"

    def test_no_shadow_for_non_activated_types(self, bridge):
        sig = _make_signal("unknown_type")
        bridge._activated_types = {"event_noise"}
        result = CascadeResult(
            total_signals=1,
            decisions=[CascadeDecision(
                signal_id=sig.signal_id,
                agent_name="some_agent",
                outcome=Outcome.SUPPRESS,
                confidence=0.9,
            )],
            remaining=[],
        )
        bridge._queue_shadow_samples(result, [sig])
        assert len(bridge._shadow_buffer) == 0

    def test_no_shadow_for_keep_decisions(self, bridge):
        sig = _make_signal("event_noise")
        bridge._activated_types = {"event_noise"}
        result = CascadeResult(
            total_signals=1,
            decisions=[CascadeDecision(
                signal_id=sig.signal_id,
                agent_name="test",
                outcome=Outcome.KEEP,
                confidence=0.9,
            )],
            remaining=[sig],
        )
        bridge._queue_shadow_samples(result, [sig])
        assert len(bridge._shadow_buffer) == 0

    def test_shadow_buffer_capped(self, bridge):
        bridge._shadow_max_buffer = 5
        bridge._activated_types = {"event_noise"}
        signals = [_make_signal("event_noise") for _ in range(10)]
        result = CascadeResult(
            total_signals=10,
            decisions=[CascadeDecision(
                signal_id=s.signal_id,
                agent_name="test",
                outcome=Outcome.SUPPRESS,
                confidence=0.9,
            ) for s in signals],
            remaining=[],
        )
        bridge._queue_shadow_samples(result, signals)
        assert len(bridge._shadow_buffer) <= 5

    def test_shadow_sample_rate_zero_skips(self, bridge):
        bridge._shadow_sample_rate = 0.0
        sig = _make_signal("event_noise")
        bridge._activated_types = {"event_noise"}
        result = CascadeResult(
            total_signals=1,
            decisions=[CascadeDecision(
                signal_id=sig.signal_id,
                agent_name="test",
                outcome=Outcome.SUPPRESS,
                confidence=0.9,
            )],
            remaining=[],
        )
        bridge._queue_shadow_samples(result, [sig])
        assert len(bridge._shadow_buffer) == 0

    def test_shadow_demotion_on_important_classification(self, bridge):
        """When shadow LLM says a suppressed signal is important, demotion fires."""
        bridge._activated_types = {"event_noise"}
        bridge._activated_patterns = {"event_noise": "dominant_type"}
        metrics = AgentMetrics(
            name="noise_agent", tier="nano",
            config={
                "signal_type": "event_noise",
                "pattern_type": "dominant_type",
            },
        )
        bridge._agent_metrics["noise_agent"] = metrics

        bridge.record_feedback("event_noise", was_suppressed=True, is_important=True)

        assert metrics.tier == "draft"
        assert metrics.deactivated is True
        assert "event_noise" not in bridge._activated_types

    def test_feedback_demotes_type_agent_not_context_agent(self, bridge):
        bridge._activated_types = {"event_noise"}
        bridge._activated_patterns = {"event_noise": "dominant_type"}
        context = AgentMetrics(
            name="context", tier="nano",
            config={
                "signal_type": "event_noise",
                "pattern_type": "contextual_noise",
                "context_value": "namespace-a",
            },
        )
        type_agent = AgentMetrics(
            name="type", tier="nano",
            config={
                "signal_type": "event_noise",
                "pattern_type": "dominant_type",
            },
        )
        bridge._agent_metrics = {"context": context, "type": type_agent}

        bridge.record_feedback(
            "event_noise", was_suppressed=True, is_important=True,
        )

        assert type_agent.tier == "draft"
        assert context.tier == "nano"
        assert "event_noise" not in bridge._activated_types

    def test_noise_classification_helper(self):
        assert _is_noise_classification("routine_noise") is True
        assert _is_noise_classification("known_pattern noise") is True
        assert _is_noise_classification("needs_attention") is False
        assert _is_noise_classification("real_incident") is False


class TestTimeBoundedActivation:
    def test_fresh_agent_not_expired(self, bridge, monkeypatch):
        metrics = qualify_type_agent(bridge, monkeypatch)

        bridge._check_activation_ttl()

        assert metrics.tier == "nano"
        assert "event_noise" in bridge._activated_types

    def test_expired_agent_suspended(self, bridge, monkeypatch):
        metrics = qualify_type_agent(bridge, monkeypatch)
        expired_time = (datetime.now(timezone.utc) - timedelta(hours=73)).isoformat()
        bridge._activation_timestamps["event_noise"] = expired_time

        bridge._check_activation_ttl()

        assert metrics.tier == "draft"
        assert metrics.deactivated is False  # reactivated, ready to re-climb
        assert metrics.samples_tested == 0
        assert "event_noise" not in bridge._activated_types
        assert "event_noise" not in bridge._activation_timestamps

    def test_expired_agent_emits_demotion_event(self, bridge, monkeypatch):
        qualify_type_agent(bridge, monkeypatch)
        expired_time = (datetime.now(timezone.utc) - timedelta(hours=73)).isoformat()
        bridge._activation_timestamps["event_noise"] = expired_time

        bridge._check_activation_ttl()

        events = bridge.promotion.drain_events()
        demotions = [e for e in events if e.event_type == "demotion"]
        assert demotions
        assert "no longer valid" in demotions[0].reason

    def test_ttl_zero_fails_closed(self, bridge, monkeypatch):
        """A zero TTL fails closed: activation evidence must stay time-bound.

        The historical "zero disables expiry" reading was withdrawn with
        validated authority. A mid-flight TTL change also invalidates the
        configuration binding by design; both paths suspend the agent.
        """
        metrics = qualify_type_agent(bridge, monkeypatch)
        bridge._activation_ttl_hours = 0.0

        bridge._check_activation_ttl()

        assert metrics.tier == "draft"
        assert "event_noise" not in bridge._activated_types

    def test_malformed_activation_timestamp_fails_closed(self, bridge, monkeypatch):
        metrics = qualify_type_agent(bridge, monkeypatch)
        bridge._activation_timestamps["event_noise"] = "not-a-timestamp"

        bridge._check_activation_ttl()

        assert metrics.tier == "draft"
        assert "event_noise" not in bridge._activated_types
        assert "event_noise" not in bridge._activation_timestamps

    def test_expired_agent_can_requalify(self, bridge, monkeypatch):
        """After TTL expiry, agent is at draft + reactivated — can climb again."""
        metrics = qualify_type_agent(bridge, monkeypatch)
        expired_time = (datetime.now(timezone.utc) - timedelta(hours=73)).isoformat()
        bridge._activation_timestamps["event_noise"] = expired_time

        bridge._check_activation_ttl()

        assert metrics.tier == "draft"
        assert metrics.deactivated is False
        assert metrics.samples_tested == 0
        assert bridge._llm_noise_counts["event_noise"] == 0
        # Agent is ready to climb again via normal promotion path
        engine = bridge.promotion
        result = engine.check_promotion(metrics)
        assert result.tier == "draft"  # no samples yet, stays at draft
        bridge._discover_and_promote()
        assert result.tier == "draft"  # stale counts cannot re-promote it

    def test_type_ttl_demotes_type_agent_not_context_agent(self, bridge, monkeypatch):
        context = qualify_context(bridge, monkeypatch,
                                  signal_type="noise_type", namespace="namespace-a")
        type_agent = qualify_type_agent(bridge, monkeypatch,
                                        signal_type="event_noise", name="type")
        expired_time = (datetime.now(timezone.utc) - timedelta(hours=73)).isoformat()
        bridge._activation_timestamps["event_noise"] = expired_time

        bridge._check_activation_ttl()

        assert type_agent.tier == "draft"
        assert context.tier == "nano"
        assert "namespace-a" in bridge._activated_contexts["noise_type"]


class TestStatsExposure:
    def test_stats_include_shadow_and_ttl(self, bridge):
        stats = bridge.get_stats()
        assert "shadow_checks" in stats
        assert "shadow_demotions" in stats
        assert "shadow_sample_rate" in stats
        assert "activation_ttl_hours" in stats
        assert stats["shadow_sample_rate"] == 1.0
        assert stats["activation_ttl_hours"] == 72

    def test_promotion_events_remain_local_without_external_ledger(self, bridge):
        agent = AgentMetrics(
            name="local-agent", tier="draft", samples_tested=60,
            accuracy=1.0, false_positive_rate=0.0,
            false_negative_rate=0.0,
        )
        bridge.promotion.check_promotion(agent)

        bridge._flush_promotion_events()

        assert bridge.get_promotion_log()[-1]["event"] == "promotion"
        assert bridge.get_promotion_log()[-1]["agent"] == "local-agent"


class TestRestoredAndContextualSafety:
    def test_historical_counts_do_not_auto_activate(self, bridge):
        bridge._llm_noise_counts["historical_noise"] = 1000
        bridge._llm_important_counts["historical_noise"] = 0

        bridge._promote_orphaned_noise_types()

        assert "historical_noise" not in bridge._activated_types
        assert bridge.get_promotion_log()[-1]["status"] == (
            "awaiting_fresh_qualification"
        )

    def test_context_with_known_important_signal_does_not_activate(self, bridge):
        bridge._llm_context_noise["mixed_type:namespace-a"] = 199
        bridge._llm_context_important["mixed_type:namespace-a"] = 1

        bridge._discover_contextual_noise()

        assert "namespace-a" not in bridge._activated_contexts["mixed_type"]

    def test_human_gate_blocks_automatic_context_activation(self, bridge):
        bridge._human_gate = True
        bridge._llm_context_noise["noise_type:namespace-a"] = 200
        bridge._llm_context_important["noise_type:namespace-a"] = 0

        bridge._discover_contextual_noise()

        assert "namespace-a" not in bridge._activated_contexts["noise_type"]

    def test_context_count_injection_without_qualification_does_not_activate(self, bridge):
        """Direct count injection alone cannot activate a contextual suppressor.

        Qualification requires a bound evidence record from real classification
        outcomes; injected or historical counts confer no authority.
        """
        bridge._llm_context_noise["noise_type:namespace-a"] = 200
        bridge._llm_context_important["noise_type:namespace-a"] = 0

        bridge._discover_contextual_noise()

        assert "namespace-a" not in bridge._activated_contexts.get("noise_type", set())
        assert "noise_type:namespace-a" not in bridge._context_activation_timestamps

    def test_context_activates_through_promotion_engine(self, bridge, monkeypatch):
        metrics = qualify_context(bridge, monkeypatch)

        assert metrics.tier == "nano"
        assert metrics.false_negative_rate == 0
        assert "noise_type:namespace-a" in bridge._context_activation_timestamps
        log_events = [entry.get("event") for entry in bridge.get_promotion_log()]
        assert "contextual_activated" in log_events
        assert log_events.count("promotion") >= 2

    def test_contextual_activation_expires(self, bridge, monkeypatch):
        qualify_context(bridge, monkeypatch)
        bridge._context_activation_timestamps["noise_type:namespace-a"] = (
            datetime.now(timezone.utc) - timedelta(hours=73)
        ).isoformat()

        bridge._check_activation_ttl()

        assert "namespace-a" not in bridge._activated_contexts["noise_type"]
        metrics = next(
            item for item in bridge._agent_metrics.values()
            if item.config.get("pattern_type") == "contextual_noise"
        )
        assert metrics.tier == "draft"
        assert bridge._llm_context_noise["noise_type:namespace-a"] == 0

    def test_external_feedback_demotes_contextual_suppressors(self, bridge, monkeypatch):
        qualify_context(bridge, monkeypatch)

        bridge.record_feedback(
            "noise_type", was_suppressed=True, is_important=True,
        )

        assert not bridge._activated_contexts["noise_type"]
        metrics = next(
            item for item in bridge._agent_metrics.values()
            if item.config.get("pattern_type") == "contextual_noise"
        )
        assert metrics.tier == "draft"


class TestStateRoundTrip:
    def test_activation_timestamps_persisted(self, bridge, tmp_path):
        state_file = str(tmp_path / "cascade_state.json")
        bridge._state_file = state_file
        bridge._activation_timestamps = {
            "event_noise": "2026-08-10T00:00:00+00:00",
        }
        bridge._verdict_watermark = "2026-08-10T01:00:00+00:00"
        bridge._verdict_seen_ids = {"verdict-1": None}
        bridge._llm_dropped = 7
        bridge._llm_dropped_by_severity["medium"] = 7
        bridge._llm_payloads_truncated = 3
        bridge._ledger_writes_dropped = 2

        bridge._save_state()

        with open(state_file) as f:
            state = json.load(f)
        assert state["activation_timestamps"]["event_noise"] == "2026-08-10T00:00:00+00:00"
        assert state["verdict_watermark"] == "2026-08-10T01:00:00+00:00"
        assert state["verdict_seen_ids"] == ["verdict-1"]

        bridge2 = CascadeBridge(domain="test")
        bridge2._state_file = state_file
        bridge2._restore_state()
        assert bridge2._activation_timestamps["event_noise"] == "2026-08-10T00:00:00+00:00"
        assert bridge2._verdict_watermark == "2026-08-10T01:00:00+00:00"
        assert list(bridge2._verdict_seen_ids) == ["verdict-1"]
        assert bridge2._llm_dropped == 7
        assert bridge2._llm_dropped_by_severity["medium"] == 7
        assert bridge2._llm_payloads_truncated == 3
        assert bridge2._ledger_writes_dropped == 2


class TestShadowCoverageWire:
    """Shadow validation follows the removals the deployed profile acts on.

    Every earlier shadow test hand-built `_activated_types` and called
    `_queue_shadow_samples` directly, so nothing covered the wire from
    `process()` to a completed check. That is how coverage sat at zero on a
    live instance: the gate required an activation registry that the shipped
    `qualified_repeat_update` profile never populates, because its compression
    is repeat collapse.
    """

    def _bridge(self, tmp_path, monkeypatch):
        monkeypatch.setenv("CASCADE_STATE_FILE", str(tmp_path / "state.json"))
        bridge = CascadeBridge(domain="test")
        bridge.enabled = True
        bridge._llm_url = "http://shadow.invalid"
        bridge._llm_key = "test-key"
        bridge._macro_model = "test-model"
        bridge._shadow_sample_rate = 1.0
        bridge._shadow_max_per_minute = 100.0
        bridge.corpus_analyzer.maybe_analyze = lambda: []
        monkeypatch.setattr(
            bridge, "_classification_dispatch_enabled", lambda: False)
        return bridge

    @staticmethod
    def _drain(bridge, timeout=5.0):
        """Wait for every scheduled sample to reach a terminal shadow outcome."""
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if (not bridge._shadow_running
                    and not bridge._shadow_buffer
                    and bridge._shadow_checks + bridge._shadow_failed
                    >= bridge._shadow_scheduled):
                return
            time.sleep(0.005)

    def test_repeat_collapse_is_shadow_checked_without_activation(
            self, tmp_path, monkeypatch):
        bridge = self._bridge(tmp_path, monkeypatch)
        calls = []
        monkeypatch.setattr(
            "cascade_compression.bridge.llm_complete",
            lambda *a, **k: calls.append(a) or "routine_noise")
        try:
            assert not bridge._activated_types
            assert not bridge._activated_contexts
            signals = [_make_signal("task_verbose", severity="info",
                                    namespace="prod", source="controller")
                       for _ in range(4)]
            bridge.process(signals)
            self._drain(bridge)

            assert bridge._shadow_scheduled >= 1
            assert bridge._shadow_dispatched >= 1
            assert bridge._shadow_checks >= 1
            assert bridge._shadow_failed == 0
            assert calls
        finally:
            bridge.close()

    def test_shadow_cost_is_bounded_per_minute(self, tmp_path, monkeypatch):
        bridge = self._bridge(tmp_path, monkeypatch)
        bridge._shadow_max_per_minute = 2.0
        monkeypatch.setattr("cascade_compression.bridge.llm_complete",
                            lambda *a, **k: "routine_noise")
        try:
            signals = [_make_signal("task_verbose", severity="info",
                                    namespace="prod", source="controller")
                       for _ in range(6)]
            bridge.process(signals)
            self._drain(bridge)

            assert bridge._shadow_scheduled >= 1
            assert bridge._shadow_scheduled <= 2
            assert bridge._shadow_rate_limited >= 1
            assert bridge._shadow_dispatched <= 2
        finally:
            bridge.close()

    def test_disagreement_without_activation_does_not_abort_the_batch(
            self, tmp_path, monkeypatch):
        """A dedupe sample has no activated context to demote.

        The demotion branch read `_contextual_suppressors[0]` before checking
        whether any context was activated, so the first honest disagreement on
        a dedupe-only profile raised and abandoned the rest of the batch.
        """
        bridge = self._bridge(tmp_path, monkeypatch)
        monkeypatch.setattr("cascade_compression.bridge.llm_complete",
                            lambda *a, **k: "actionable_incident")
        try:
            sig = _make_signal("task_verbose", severity="info",
                               namespace="prod", source="controller")
            bridge._queue_shadow_samples(
                CascadeResult(
                    total_signals=1,
                    decisions=[CascadeDecision(
                        signal_id=sig.signal_id,
                        agent_name="deduplicate",
                        outcome=Outcome.DEDUPE,
                        confidence=0.9)],
                    remaining=[],
                ),
                [sig])
            assert len(bridge._shadow_buffer) == 1

            bridge._run_shadow_llm(bridge._shadow_buffer)

            assert bridge._shadow_checks == 1
            assert bridge._shadow_demotions == 1
            assert bridge._shadow_failed == 0
            assert bridge._fn_count == 1
        finally:
            bridge.close()
