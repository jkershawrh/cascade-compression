"""Cascade bridge — connects collector → pipeline → LLM.

Standalone. No dependency on deepfield or any consuming application.
The bridge initializes the cascade pipeline, processes signals from any
collector, and optionally forwards survivors to an LLM for classification.
"""

import json
import hashlib
import logging
import math
import os
import random
import threading
import time
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass
from copy import deepcopy
from datetime import datetime, timezone
from typing import Any, Dict
from uuid import UUID, uuid4

from . import classification_completion as completion
from .cascade.agents import default_agents, DeduplicateAgent
from .cascade.corpus_analyzer import CorpusAnalyzer
from .cascade.dynamic_agents import ContextualNoiseSuppressor, DominantNoiseSuppressor, RepeatFloodSuppressor
from .cascade.inverse import SuppressionArchive
from .cascade.memory import MemoryArchive, MemoryEventBackpressure
from .cascade.pipeline import CascadePipeline
from .cascade.promotion import AgentMetrics, Baseline, PromotionEngine, RuleAgent
from .cascade.protocol import Signal, llm_complete, severity_input_is_valid
from .cascade.protocol import Outcome
from .cascade.template_cache import AdmittedQueueEntry, TemplateCachedClassifierBackend
from .cascade.triage import ExactRepeatTriage
from .classifier import SERIALIZER_REVISION, classifier_from_environment, serialize_signal
from .durable_queue import (
    DURABLE_QUEUE_OVERFLOW_POLICY, DurableLedgerQueue, DurableQueue,
    sanitize_payload,
)
from .lifecycle import (LifecycleControls, REVISION, SnapshotRefused,
                        atomic_snapshot, read_snapshot, valid_time)

log = logging.getLogger(__name__)

_PROMOTION_MIN_SAMPLES = 200
_PROMOTION_ALLOWED_IMPORTANT = 0

# How often the dispatch loop compares the spool's rows against the work this
# process can still reach. The read is a table scan, so it does not belong in
# ``stats()``; see ``_audit_spool_ownership_locked``.
SPOOL_OWNERSHIP_AUDIT_INTERVAL_SECONDS = 60.0

_BUILTIN_AGENT_NAMES = frozenset({
    "deduplicate", "transient_suppressor", "severity_gate",
    "pattern_classifier", "threshold_classifier", "trend_detector",
    "safety_escalator",
})


def suppression_tier_for(samples: int) -> tuple:
    """Deeper qualification evidence earns deeper suppression authority.

    Standard (promotion bar .. tier-2 bar): first-3 per source per 5 min
    (~36 deliveries/hour/source). Tier 2: first-1 per 5 min (~12/hr).
    Tier 3: first-3 per hour (~3/hr). Tiers only deepen suppression
    inside an already-qualified type; withdrawal, shadow validation,
    and the per-decision qualification gate are unchanged.
    """
    tier2 = int(os.getenv("CASCADE_SUPPRESSION_TIER2_SAMPLES", "5000"))
    tier3 = int(os.getenv("CASCADE_SUPPRESSION_TIER3_SAMPLES", "50000"))
    if samples >= tier3:
        return (3, 3600.0)
    if samples >= tier2:
        return (1, 300.0)
    return (3, 300.0)


def _is_noise_classification(classification: str) -> bool:
    return "routine_noise" in classification or "known_pattern" in classification


def _value_rule_classification(rule: dict):
    """Deterministic ClassificationResult for a matched value rule.

    The rule's taxonomy label is authoritative: no model call, no fallback.
    Provenance (spec revision, rule name) rides on model_revision/backend so
    every downstream record shows which spec produced the verdict.
    """
    from .classifier import ClassificationResult, RankedLabel

    label = rule.get("label", "needs_attention")
    confidence = float(rule.get("confidence", 0.95))
    return ClassificationResult(
        label=label,
        ranked=[RankedLabel(label=label, score=confidence)],
        confidence=confidence,
        margin=confidence,
        latency_ms=0.0,
        backend="value_rule",
        authoritative_backend="value_rule",
        model_revision=rule.get("revision", ""),
        status="ok",
    )


@dataclass
class BridgeStats:
    signals_processed: int = 0
    cascade_handled: int = 0
    cascade_forwarded: int = 0
    llm_classified: int = 0
    llm_noise: int = 0
    llm_important: int = 0
    value_rule_classified: int = 0
    value_rule_else_classified: int = 0
    compression_ratio: float = 0.0
    started_at: str = ""
    last_updated: str = ""


def _to_cascade_signal(sig: Any) -> Signal:
    """Convert any signal object to the cascade Signal protocol."""
    return Signal(
        signal_id=(
            uuid4() if getattr(sig, "signal_id", None) in (None, "")
            else sig.signal_id
        ),
        signal_type=getattr(sig, "signal_type", ""),
        severity=getattr(sig, "severity", "info"),
        severity_input_valid=getattr(sig, "severity_input_valid", True),
        source=getattr(sig, "resource_name", ""),
        namespace=getattr(sig, "namespace", ""),
        cluster=str(getattr(sig, "cluster_id", "")),
        content={
            "resource_kind": getattr(sig, "resource_kind", ""),
            "message": getattr(sig, "evidence", {}).get("message", ""),
            **{k: v for k, v in getattr(sig, "evidence", {}).items() if k != "message"},
        },
        labels=getattr(sig, "labels", {}),
    )


class CascadeBridge(LifecycleControls):
    """Standalone cascade bridge.

    Usage::

        bridge = CascadeBridge(
            llm_url="https://llm.example.com/v1",
            llm_key="sk-...",
            llm_model="your-model-name",
            system_prompt="You are classifying...",
        )
        signals = collector.collect()
        result = bridge.process(signals)
    """

    # One receipt per 18 s is the 200/hour ceiling on the queue-drop channel.
    QUEUE_DROP_RECEIPT_MIN_INTERVAL_SECONDS = 18.0

    def __init__(
        self,
        llm_url: str = "",
        llm_key: str = "",
        llm_model: str = "",
        system_prompt: str = "",
        domain: str = "default",
        ledger_url: str = "",
        ledger_token: str = "",
    ):
        self.domain = domain
        self._closed = False
        self._llm_url = llm_url or os.getenv("CASCADE_LLM_URL", os.getenv("LITELLM_API_BASE", ""))
        self._llm_key = llm_key or os.getenv("CASCADE_LLM_KEY", os.getenv("LITELLM_API_KEY", ""))
        self._llm_model = llm_model or os.getenv("CASCADE_LLM_MODEL", "")
        self._micro_model = os.getenv("CASCADE_MICRO_MODEL", "") or self._llm_model
        self._macro_model = os.getenv("CASCADE_MACRO_MODEL", "") or self._llm_model
        self._gpu_url = os.getenv("CASCADE_GPU_URL", "")
        self._gpu_key = os.getenv("CASCADE_GPU_KEY", "") or self._llm_key
        self._gpu_model = os.getenv("CASCADE_GPU_MODEL", "")
        self._gpu_analyses: list = []
        self._gpu_analyses_file = os.getenv("CASCADE_GPU_ANALYSES_FILE", "")
        self._system_prompt = system_prompt
        # Truth-informed few-shot exemplars from the domain plugin, if present.
        # These teach the generative model the platform's operating rhythm
        # (the noise/pattern/attention boundaries that generic prompts miss).
        from .domain_plugins import load_domain_plugin, register_all_repeat_identities
        try:
            # Every installed pack declares its own repeat identity; the
            # engine has no default shape, so an unregistered domain delivers
            # every observation.
            register_all_repeat_identities()
            plugin = load_domain_plugin(self.domain)
            self._few_shot = plugin.few_shot_exemplars
            self._value_rules = plugin.value_rules
        except Exception:
            self._few_shot = None
            self._value_rules = None
        self.classifier = classifier_from_environment(
            url=self._llm_url,
            key=self._llm_key,
            micro_model=self._micro_model,
            macro_model=self._macro_model,
            system_prompt=self._system_prompt,
            few_shot_exemplars=self._few_shot,
        )
        self._ledger_url = ledger_url or os.getenv("CASCADE_LEDGER_URL", "")
        self._ledger_token = ledger_token or os.getenv("CASCADE_LEDGER_TOKEN", "")
        self._state_file = os.getenv("CASCADE_STATE_FILE", "")
        self._sweep_stale_snapshot_temps()
        # Governance events (discovery, promotion, activation, demotion) are the
        # audit trail for earned authority. They lived only in memory, so a
        # restart erased the evidence that authority had ever been earned or
        # withdrawn.
        self._governance_log_path = (
            self._state_file + ".governance.jsonl" if self._state_file else "")
        self._governance_log_lock = threading.Lock()
        self._governance_log_max_bytes = max(
            4096, int(os.getenv("CASCADE_GOVERNANCE_LOG_BYTES", str(10 * 1024 * 1024))))
        self._ledger_max_pending = max(
            1, int(os.getenv("CASCADE_LEDGER_MAX_PENDING", "8"))
        )
        self._ledger_slots = threading.BoundedSemaphore(self._ledger_max_pending)
        self._ledger_executor = ThreadPoolExecutor(
            max_workers=max(1, int(os.getenv("CASCADE_LEDGER_THREADS", "2"))),
            thread_name_prefix="cascade-ledger",
        )
        self._ledger_writes_dropped = 0
        self._ledger_receipt_pending_max = max(
            100, int(os.getenv("CASCADE_LEDGER_RECEIPT_PENDING", "100000"))
        )
        self._ledger_receipt_bytes_max = max(
            1024 * 1024,
            int(os.getenv(
                "CASCADE_LEDGER_RECEIPT_BYTES", str(512 * 1024 * 1024),
            )),
        )
        receipt_spool = os.getenv("CASCADE_LEDGER_RECEIPT_SPOOL_FILE", "")
        if not receipt_spool and self._state_file:
            receipt_spool = self._state_file + ".ledger-receipts.sqlite3"
        self._ledger_receipt_store = (
            DurableLedgerQueue(
                receipt_spool,
                max_pending=self._ledger_receipt_pending_max,
                max_bytes=self._ledger_receipt_bytes_max,
            )
            if receipt_spool else None
        )
        self._ledger_receipt_lock = threading.Lock()
        self._ledger_receipt_flush_running = False
        self._ledger_receipt_retry_timer = None
        self._ledger_receipt_failures = 0
        self._ledger_receipt_consecutive_failures = 0
        self._ledger_receipts_written = 0
        self._ledger_receipts_poisoned = 0
        self._ledger_receipt_last_success = ""
        self._ledger_memory_executor = ThreadPoolExecutor(
            max_workers=1, thread_name_prefix="cascade-memory-ledger",
        )
        self._ledger_memory_pending: list = []
        self._ledger_memory_batch_count = 0
        self._ledger_memory_pending_max = max(
            100, int(os.getenv("CASCADE_LEDGER_MEMORY_PENDING", "50000"))
        )
        self._ledger_memory_bytes_max = max(
            1024 * 1024,
            int(os.getenv(
                "CASCADE_LEDGER_MEMORY_BYTES", str(512 * 1024 * 1024),
            )),
        )
        self._ledger_memory_batch_size = max(
            1, int(os.getenv("CASCADE_LEDGER_MEMORY_BATCH", "100"))
        )
        self._ledger_memory_lock = threading.Lock()
        self._ledger_memory_flush_running = False
        self._ledger_memory_events_dropped = 0
        self._ledger_memory_batches_written = 0
        self._ledger_memory_failures = 0
        self._ledger_memory_consecutive_failures = 0
        self._ledger_memory_last_success = ""
        self._ledger_memory_retry_initial = max(
            0.1, float(os.getenv("CASCADE_LEDGER_RETRY_INITIAL_SECONDS", "1"))
        )
        self._ledger_memory_retry_max = max(
            self._ledger_memory_retry_initial,
            float(os.getenv("CASCADE_LEDGER_RETRY_MAX_SECONDS", "60")),
        )
        self._ledger_memory_retry_timer = None
        # Periodic maintenance for instances nobody sends signals to. Every
        # other flush call site sits on an ingest, LLM or promotion path, and
        # ``_start_memory_ledger_drain`` self-reschedules only when work is
        # already pending, so a federation aggregator drains once at boot and
        # never again (measured 2026-11-23: 174 events flat for two minutes
        # against a five-minute-old drain, then 1,069 and still flat).
        self._flush_timer_lock = threading.Lock()
        self._flush_timer = None
        self._flush_interval = max(
            1.0, float(os.getenv("CASCADE_STATE_FLUSH_INTERVAL_SECONDS", "300"))
        )
        spool_file = os.getenv("CASCADE_LEDGER_MEMORY_SPOOL_FILE", "")
        if not spool_file and self._state_file:
            spool_file = self._state_file + ".ledger-memory.sqlite3"
        self._ledger_memory_store = (
            DurableLedgerQueue(
                spool_file,
                max_pending=self._ledger_memory_pending_max,
                max_bytes=self._ledger_memory_bytes_max,
            )
            if spool_file else None
        )

        self.enabled = True
        nano_profile = os.getenv("CASCADE_NANO_PROFILE", "legacy").strip().lower()
        if nano_profile not in {"legacy", "verified_repeat_only", "triage_only",
                                 "verified_repeat_update", "qualified_repeat_update"}:
            raise ValueError(f"unknown CASCADE_NANO_PROFILE: {nano_profile}")
        self.nano_profile = nano_profile
        # The dedup window is the retention horizon for repeat suppression.
        # The default (60s) matches the collection cadence; deployments with
        # recurring events should set this to their event-recurrence horizon.
        dedup_window = float(os.getenv("CASCADE_DEDUP_WINDOW_SECONDS", "60"))
        agents = default_agents()
        for i, agent in enumerate(agents):
            if type(agent) is DeduplicateAgent:
                agents[i] = DeduplicateAgent(window_seconds=dedup_window)
        self.pipeline = CascadePipeline(
            agents,
            verified_repeat_only=nano_profile == "verified_repeat_only",
            triage_only=nano_profile == "triage_only",
            verified_repeat_update=nano_profile in {"verified_repeat_update", "qualified_repeat_update"},
            qualified_suppression=(self._qualified_suppression_allowed
                                   if nano_profile == "qualified_repeat_update" else None),
        )
        # Domain-pack value rules (deterministic telemetry thresholds).
        # Escalate/classify only — never suppress. Gated off with
        # CASCADE_VALUE_RULES=off; packs without VALUE_RULES are unaffected.
        self._value_rule_agent = None
        if (self._value_rules
                and os.getenv("CASCADE_VALUE_RULES", "on").strip().lower()
                not in {"off", "0", "false", "no"}):
            from .cascade.agents import ValueRuleAgent
            self._value_rule_agent = ValueRuleAgent(self._value_rules)
            self.pipeline.register(self._value_rule_agent)
        self._triage_advisor = ExactRepeatTriage() if nano_profile == "triage_only" else None
        self._human_gate = bool(os.getenv("CASCADE_HUMAN_GATE", ""))
        self.promotion = PromotionEngine(human_gate_enabled=self._human_gate,
                                        approval_ttl_hours=float(os.getenv('CASCADE_APPROVAL_TTL_HOURS','24')))
        self.stats = BridgeStats(started_at=datetime.now(timezone.utc).isoformat())

        self._repeat_suppressor = RepeatFloodSuppressor(max_repeats=3, window_seconds=300)
        self._noise_suppressor = DominantNoiseSuppressor(window_seconds=300)
        # Multi-key contextual suppression: each key gets its own suppressor
        # and discovery path. CASCADE_CONTEXT_KEYS is a comma-separated list
        # (default: "namespace"). E.g., "namespace,source" decomposes mixed
        # types by both namespace and source (task name / playbook name).
        context_keys = [
            k.strip() for k in os.getenv(
                "CASCADE_CONTEXT_KEYS", os.getenv("CASCADE_CONTEXT_KEY", "namespace")
            ).split(",") if k.strip()
        ]
        self._contextual_suppressors: list = []
        for _ck in context_keys:
            _suppressor = ContextualNoiseSuppressor(
                context_key=_ck, window_seconds=300,
                agent_name=f"contextual_noise_suppressor_{_ck}",
            )
            self._contextual_suppressors.append(_suppressor)
            self.pipeline.register(_suppressor)
        # Primary suppressor for backward compatibility (first key)
        self._contextual_suppressor = self._contextual_suppressors[0]
        # Make the context keys available to the lifecycle for recording
        self._context_keys = tuple(context_keys)
        self.pipeline.register(self._repeat_suppressor)
        self.pipeline.register(self._noise_suppressor)
        self._activated_types: set = set()
        self._activated_patterns: Dict[str, str] = {}
        self._activated_contexts: Dict[str, set] = defaultdict(set)
        self._context_activation_timestamps: Dict[str, str] = {}

        self.corpus_analyzer = CorpusAnalyzer(
            min_frequency=0.05, min_repeat_count=10,
            repeat_window_seconds=300,
            analysis_interval=float(
                os.getenv("CASCADE_ANALYSIS_INTERVAL_SECONDS", "300")),
        )

        self._llm_buffer: list = []
        self._llm_max_buffer = max(1, int(os.getenv("CASCADE_LLM_BUFFER", "10000")))
        self._llm_max_buffer_bytes = max(
            1024, int(os.getenv("CASCADE_LLM_BUFFER_BYTES", str(128 * 1024 * 1024)))
        )
        self._llm_max_content_bytes = max(
            256, int(os.getenv("CASCADE_LLM_CONTENT_BYTES", str(16 * 1024)))
        )
        self._llm_buffer_bytes = 0
        self._llm_coalescing_enabled = os.getenv(
            "CASCADE_LLM_COALESCE", "1",
        ).lower() not in {"0", "false", "no"}
        self._llm_coalesce_index: Dict[bytes, dict] = {}
        self._llm_coalesced = 0
        self._llm_coalesced_by_type: Dict[str, int] = defaultdict(int)
        self._llm_priority_buffer: list = []
        self._llm_priority_max_buffer = max(
            1, int(os.getenv("CASCADE_LLM_PRIORITY_BUFFER", "2000"))
        )
        self._llm_priority_max_bytes = max(
            1024, int(os.getenv(
                "CASCADE_LLM_PRIORITY_BUFFER_BYTES", str(32 * 1024 * 1024),
            ))
        )
        self._llm_priority_buffer_bytes = 0
        self._llm_priority_dropped = 0
        self._llm_payloads_truncated = 0
        self._llm_batch_size = int(os.getenv("CASCADE_LLM_BATCH", "500"))
        self._llm_max_concurrent = int(os.getenv("CASCADE_LLM_THREADS", "3"))
        self._llm_max_inflight = max(
            1, int(os.getenv("CASCADE_LLM_MAX_INFLIGHT", "1")),
        )
        self._llm_slots = threading.BoundedSemaphore(self._llm_max_inflight)
        # Admission window for classification work, as a multiple of the
        # archive's measured residency. Queueing an entry that cannot be
        # applied before its memory target is evicted does not preserve the
        # work, it only defers the loss and spends a model call collecting it
        # (cascade-aap, 2026-12-10: 54 of 48,273 completions applied). 0
        # disables the bound and restores unconditional admission.
        try:
            self._llm_admission_window_fraction = max(
                0.0, float(os.getenv("CASCADE_LLM_QUEUE_RESIDENCY_FRACTION", "1.0")),
            )
        except ValueError:
            self._llm_admission_window_fraction = 1.0
        self._llm_shed_target_expired = 0
        self._llm_shed_target_expired_by_severity: Dict[str, int] = defaultdict(int)
        self._llm_dropped_dead_target_predispatch = 0
        self._llm_dead_target_log_at = None
        self._llm_inflight = 0
        self._llm_peak_inflight = 0
        self._llm_inflight_lock = threading.Lock()
        self._llm_results: list = []
        self._llm_active_threads = 0
        self._llm_lock = threading.Lock()
        self._llm_queue_lock = threading.RLock()
        self._llm_noise_counts: Dict[str, int] = defaultdict(int)
        self._llm_important_counts: Dict[str, int] = defaultdict(int)
        self._llm_failure_counts: Dict[str, int] = defaultdict(int)
        self._llm_accounting_started_at = datetime.now(timezone.utc).isoformat()
        self._llm_accounting_enqueued = 0
        self._llm_accounting_dispatched = 0
        self._llm_accounting_succeeded = 0
        self._llm_accounting_failed = 0
        self._llm_accounting_dropped = 0
        # Drops that happened *after* dispatch. ``dropped`` alone cannot price
        # the in-flight gauge, because entries discarded from the queue
        # (expiry, buffer limits) were never dispatched while members
        # discarded at completion (evicted target, unavailable destination)
        # were. Counting both in ``dropped`` left every dispatched drop
        # counted twice -- once as dropped and once as still in flight -- so
        # the ledger reported phantom work as ``unattributed``. Measured on
        # cascade-k8s 2026-12-09: ``llm_dropped_target_evicted`` 6 and every
        # restore that discarded an unapplied member added to it.
        self._llm_accounting_dropped_in_flight = 0
        # These counters are checkpointed with the classifier work, so a
        # restart resumes them instead of starting from zero. Keep the origin
        # they actually count from separate from this process's start time:
        # reporting one under the other is how a lifetime total reads as a
        # startup burst. Measured 2026-11-23 on cascade-aap: 10.4M "since
        # start" admissions against one processed signal, because the block's
        # started_at was per-process and its counters were not.
        self._llm_accounting_origin = self._llm_accounting_started_at
        self._llm_accounting_baseline: Dict[str, int] = {}
        self._llm_accounting_restored_at = ""
        self._llm_accounting_restored_resolutions = 0
        self._llm_context_noise: Dict[str, int] = defaultdict(int)
        self._llm_context_important: Dict[str, int] = defaultdict(int)

        self._agent_metrics: Dict[str, AgentMetrics] = {}
        self._agent_rules: Dict[str, RuleAgent] = {}
        self._promotion_log: list = []
        self._last_promotion_time: float = 0
        self._promotion_interval: float = float(
            os.getenv("CASCADE_PROMOTION_INTERVAL_SECONDS", "300"))
        # Promotion scans the whole archive. It must never run on a request
        # thread: at 50k memories the sweep is long enough to stall every
        # concurrent /cascade call behind it (observed 2026-11-17).
        self._promotion_lock = threading.Lock()
        self._promotion_running = False

        self._fn_count = 0
        self._fn_evaluated = 0
        self._fn_types: Dict[str, int] = defaultdict(int)
        self._gcl_builtin_fails = 0
        # Ledger entries use an integer ``written_ts`` watermark.  Keep a
        # bounded ID set as well because the ledger's ``from_ts`` filter is
        # inclusive, so entries at the watermark can legitimately reappear.
        self._verdict_watermark: Any = 0
        self._verdict_seen_ids: Dict[str, None] = {}
        self._verdict_poll_running = False
        self._verdict_poll_lock = threading.Lock()
        # Catch-up runs on its own timer (see start_verdict_poll_timer) rather
        # than only when a promotion cycle happens to fire. Tests and the CLI
        # construct a bridge without starting it.
        self._verdict_poll_stop = threading.Event()
        self._verdict_poll_timer_started = False
        # Decay runs on a clock of its own (see start_memory_decay_timer).
        # Nothing scheduled it before 2026-12-10, which is why strengths only
        # ever rose and capacity eviction could only ever pick the fresh
        # weakest layer.
        self._memory_decay_stop = threading.Event()
        self._memory_decay_timer_started = False
        self._defer_verdict_feedback_save = False
        self._verdict_mode = os.getenv("CASCADE_VERDICT_MODE", "strict").strip().lower()
        if self._verdict_mode not in {"strict", "legacy"}:
            raise ValueError("unknown CASCADE_VERDICT_MODE")
        self._verdict_cursor = None
        self._verdict_scope = None
        self._verdict_store_id = None
        self._verdict_catchup_complete = False
        self._verdict_checked_through = 0
        self._verdict_catchup_error = ""

        self._llm_dropped = 0
        self._llm_dropped_by_severity: Dict[str, int] = defaultdict(int)
        # Queue-drop receipts. The pre-dispatch purge discards critical/high
        # work too, and until now that loss existed only as a counter inside
        # this process. A receipt makes it auditable, but the drop path runs
        # inside every dispatch loop holding the queue lock, so that path may
        # only bump integers: a timer owns the ledger write, and the interval
        # is a hard ceiling on the rate (see start_queue_drop_receipt_timer).
        self._queue_drop_stop = threading.Event()
        self._queue_drop_timer_started = False
        self._queue_drop_receipt_lock = threading.Lock()
        self._queue_drop_receipt_sent = 0
        self._queue_drop_receipt_failed = 0
        self._queue_drop_receipt_last_at = ""
        self._queue_drop_receipt_last_error = ""
        self._queue_drop_window: Dict[str, object] = {
            "entries": 0, "members": 0, "by_severity": {}, "started": None,
            "reason": "",
        }
        # Results whose linked memory was capacity-evicted before application.
        # Per-process: this is a live loss rate, not a restored ledger.
        self._llm_dropped_target_evicted = 0
        # That one number is two different losses, and the difference decides
        # what a fix has to protect. Members discarded here never reached the
        # model; members discarded at apply() were answered and could not land.
        # Splitting them -- and each by the severity the record carried -- is
        # the only way to price the retention question per severity instead of
        # in aggregate. ``restore_discard`` is the third outlet: a retained
        # record whose target was already absent at boot. It is *not* part of
        # ``_llm_dropped_target_evicted``, so the two live outlets are the
        # ones that must close against it.
        self._llm_target_evicted_predispatch = 0
        self._llm_target_evicted_postdispatch = 0
        self._llm_target_evicted_restore_discard = 0
        self._llm_target_evicted_predispatch_by_severity: Dict[str, int] = (
            defaultdict(int))
        self._llm_target_evicted_postdispatch_by_severity: Dict[str, int] = (
            defaultdict(int))
        self._llm_target_evicted_restore_discard_by_severity: Dict[str, int] = (
            defaultdict(int))
        # Results whose audit destination stayed unavailable past the bound.
        # Same terminal shape as the eviction loss above: counted as dropped,
        # never applied, never reported as success. Without a bound, a hung
        # ledger holds admission closed for as long as it stays hung --
        # cascade-k8s refused every signal from 2026-11-21T05:02Z onward --
        # because completion.resume() can never commit and process() refuses
        # input while it cannot.
        self._llm_dropped_audit_unavailable = 0
        self._completion_pending_max_age = float(
            os.getenv("CASCADE_COMPLETION_PENDING_MAX_AGE", "900"))
        self._route_counts: Dict[str, int] = defaultdict(int)
        self._llm_calls_by_tier: Dict[str, int] = defaultdict(int)
        self._llm_seconds_by_tier: Dict[str, float] = defaultdict(float)

        self._shadow_sample_rate = float(os.getenv("CASCADE_SHADOW_RATE", "0.05"))
        self._shadow_buffer: list = []
        self._shadow_max_buffer = 100
        self._shadow_running = False
        self._shadow_checks = 0
        self._shadow_demotions = 0
        # A shadow check is an extra model call, so its cost must be bounded
        # independently of arrival rate. At the measured drain for this
        # deployment (~0.5 calls/s with eight slots in flight) an uncapped 5%
        # sample of repeat-collapse volume would ask for more inference than
        # classification itself, and retention is already the binding
        # constraint. The ceiling is a measured budget, not a preference:
        # env may only lower it.
        try:
            _shadow_ceiling = float(os.getenv("CASCADE_SHADOW_MAX_PER_MINUTE", "3"))
        except (TypeError, ValueError):
            _shadow_ceiling = 3.0
        if not math.isfinite(_shadow_ceiling) or _shadow_ceiling < 0:
            _shadow_ceiling = 3.0
        if 0 < _shadow_ceiling < 1:
            # Integer admission cannot express a sub-per-minute budget, and
            # flooring it would silently turn shadow validation off. Take the
            # smallest real budget instead; 0 remains explicit "disabled".
            _shadow_ceiling = 1.0
        self._shadow_max_per_minute = min(3.0, _shadow_ceiling)
        # A continuously refilled allowance, not a window that resets: a reset
        # races a still-running shadow batch and lets one minute admit twice.
        self._shadow_tokens = self._shadow_max_per_minute
        self._shadow_refill_at = time.monotonic()
        self._shadow_scheduled = 0
        self._shadow_dispatched = 0
        self._shadow_failed = 0
        self._shadow_buffer_evicted = 0
        self._shadow_rate_limited = 0

        self._activation_ttl_hours = float(os.getenv("CASCADE_ACTIVATION_TTL_HOURS", "72"))
        self._qualification_ttl_hours = float(os.getenv('CASCADE_QUALIFICATION_TTL_HOURS','72'))
        if not math.isfinite(self._qualification_ttl_hours) or self._qualification_ttl_hours <= 0:
            raise ValueError('CASCADE_QUALIFICATION_TTL_HOURS must be finite and positive')
        self._activation_timestamps: Dict[str, str] = {}
        self._serializer_revision = SERIALIZER_REVISION
        self._lifecycle_lock = threading.RLock()
        self._snapshot_lock = threading.RLock()
        self._qualification_evidence = {}
        self._classifier_inflight = {}
        self._executing_work_ids = set()
        # Work whose classification ran and failed. The row stays in the spool
        # on purpose -- it is the record a restart replays (see
        # ``durable_queue.restore``) -- but between now and that restart
        # nothing in this process can reach it, so the ownership audit has to
        # tell "terminal, awaiting replay" apart from "nobody knows why this
        # is here". In RAM only: after a restart ``restore()`` re-admits these
        # rows and they are live work again, which is the whole point.
        self._terminal_failed_work: set = set()
        self._spool_terminal_failed_seen = 0
        self._completion_pending = {}
        self._completion_ack = set()
        # The ack markers that a completed snapshot actually contains. A marker
        # in ``_completion_ack`` is only an intention until one of these lands;
        # deleting its spool row on an in-memory marker would make the delete
        # durable while the decision it stands for is not.
        self._acked_durable = set()
        # The verdict of the last real drain, and the member set it was
        # computed over. Readiness reads it; only completion.resume() writes
        # it. The verdict describes the *destination*: a drain that committed
        # proves results can be committed now. Membership is kept for
        # provenance, not as a precondition -- binding it to the exact ids
        # made every new arrival invalidate the verdict, and on a classifier
        # landing a result a second against a 2 s drain interval that is every
        # arrival, which is a permanently unknown gate on a working instance.
        self._completion_gate: Dict = {"verdict": "unknown", "at": None,
                                       "reason": "", "members": frozenset(),
                                       "monotonic": None}
        # How long a successful verdict keeps counting. Three readiness
        # periods: the drain clock retries every _completion_drain_interval
        # while work is pending, so a success this old means attempts stopped
        # happening, and the absence of evidence stops counting as evidence.
        self._completion_verdict_max_age = max(
            1.0, float(os.getenv("CASCADE_COMPLETION_VERDICT_MAX_AGE", "30")))
        self._completion_timer_lock = threading.Lock()
        self._completion_timer = None
        # Short on purpose: a pending set is normally committed in
        # milliseconds, and an instance with no ingest path has nothing else to
        # start the clock. Readiness may start this clock; it never does the
        # work, so it can neither block on the lifecycle lock nor shed.
        self._completion_drain_interval = 2.0
        self._classifier_recovery_error = ""
        self._ledger_memory_handoff_failures = 0
        self._ledger_memory_handoff_healthy = True
        # Evidence for skipping a handoff attempt. A pinned spool made every
        # refused request pay the checkpoint pair around a transfer that
        # accepted zero events (measured on cascade-k8s 2026-12-09: 84,047
        # audit events behind a 100,000-row spool, six snapshot writes per
        # 20 s, one 17 MB file each). ``_ledger_memory_handoff_blocked`` says
        # why the last attempt was skipped, and
        # ``_ledger_memory_handoff_stall`` records the occupancy at which a
        # paid attempt still moved nothing, so it is not paid again until the
        # store changes or the pace elapses.
        self._ledger_memory_handoff_deferred = 0
        self._ledger_memory_handoff_blocked = None
        self._ledger_memory_handoff_blocked_logged = False
        self._ledger_memory_handoff_stall = None
        # How far the last completed snapshot reaches into the audit event
        # stream: ``handoff_offset`` plus the events it was written with. It is
        # not the same thing as "nothing is pending" -- a transfer moves the
        # offset and the pending list by the same amount, so the stream
        # position ``offset + pending`` does not move at all. That invariance is
        # what makes one snapshot license many transfers: it contains a *prefix*
        # of stream positions, and replaying that prefix is idempotent because
        # ``_enqueue_prefix`` skips rows the store's ``memory-source:{id}``
        # progress key already holds.
        #
        # The limit matters. A transfer may never advance the offset past this
        # mark, or a crash would restore an archive whose position trails the
        # store's progress key; the next events appended would then collide with
        # positions the key already claims and be skipped as replays. So staging
        # pays a checkpoint only for events beyond the mark, and removes at most
        # up to it.
        self._memory_handoff_covered = 0
        # A repeat at identical occupancy is paced rather than latched: the
        # event that cannot fit is inside the source, not the store, so waiting
        # for the occupancy to change would never retry it at all.
        self._ledger_memory_handoff_retry = max(
            0.0, float(os.getenv("CASCADE_MEMORY_HANDOFF_RETRY_SECONDS", "60"))
        )
        self._classifier_terminal_receipts = []
        self._classifier_terminal_evicted = 0
        self._classifier_terminal_max = max(1, int(os.getenv('CASCADE_CLASSIFIER_TERMINAL_RECEIPTS_MAX', '10000')))
        self._state_healthy = True
        self._learning_fence_reason = ""
        # Snapshot settling: ``_state_gen`` advances whenever in-memory state
        # changes; ``_saved_gen`` records the generation that a completed
        # snapshot actually covers. Concurrent requests then share one write
        # instead of each paying a full serialization of the archive.
        self._state_gen = 0
        self._saved_gen = 0
        # Fingerprint of the archive at the last completed snapshot. The
        # federation import path and consolidation mutate memories from service
        # endpoints rather than from ``process()``, so they never advance
        # ``_state_gen``; without this, a settlement check would call a changed
        # archive "already saved".
        self._saved_archive_fingerprint = None
        # Coalescing window for admission-path snapshots. On the measured
        # production state one snapshot is 45.4 MB of JSON / 12.2 MB gzipped,
        # and process() paid that per admitted signal: the spool-draining
        # instance rewrote the file 10 times in 20 s. That serialization is
        # what starved /health. Admissions inside the window mark state dirty
        # and let a trailing clock write it; forced callers (fault handling,
        # fencing, shutdown, consolidation, federation) still write on the
        # spot. See ``_save_state`` for what the window costs on a crash.
        self._state_save_min_interval = max(
            0.0,
            float(os.getenv("CASCADE_STATE_SAVE_MIN_INTERVAL_SECONDS", "20")),
        )
        self._last_state_save = None
        self._state_save_timer_lock = threading.Lock()
        self._state_save_timer = None
        self._state_saves_deferred = 0
        self._state_compression = os.getenv(
            "CASCADE_STATE_COMPRESSION", "none").strip().lower()
        if self._state_compression not in {"none", "gzip"}:
            raise ValueError("unknown CASCADE_STATE_COMPRESSION")

        self.baseline = Baseline(normal_ranges={})
        self._observed_ranges: Dict[str, Dict[str, list]] = defaultdict(lambda: defaultdict(list))

        self._memory_enabled = bool(os.getenv("CASCADE_MEMORY_ENABLED", "1"))
        self._memory_max = int(os.getenv("CASCADE_MEMORY_MAX", "10000"))
        # Retention is a policy, so it is read from the environment on every
        # start and never restored from a snapshot: capacity is sized from the
        # same budget (formation_rate * retention), and an operator who
        # outgrows one has outgrown the other.
        self._memory_decay_half_life = float(os.getenv(
            "CASCADE_MEMORY_DECAY_HALF_LIFE_SECONDS", "300"))
        self.memory_archive = (MemoryArchive(
            max_capacity=self._memory_max,
            decay_half_life_seconds=self._memory_decay_half_life,
            audit_backpressure=True)
            if self._memory_enabled else None)
        self.suppression_archive = SuppressionArchive(max_capacity=self._memory_max) if self._memory_enabled else None

        # Meta-cascade: self-monitoring signals
        self._meta_signals: list = []
        self._meta_max_buffer = 500
        self._meta_target = os.getenv("CASCADE_META_TARGET", "")
        self._meta_last_emitted: Dict[str, float] = {}
        self._context_lock = threading.Lock()
        self._verdict_lock = threading.Lock()
        # Context activation/demotion state is mutated from the verdict
        # poll thread, the promotion cycle, and classifier completion,
        # while _save_state iterates it — structural mutation and
        # iteration must be mutually exclusive.
        self._contexts_lock = threading.RLock()
        self._pending_memory_ids: Dict[str, Any] = {}
        self._pending_memory_lock = threading.Lock()
        # Durable classification-work spool (opt-in via CASCADE_LLM_QUEUE_FILE).
        # Attributes exist even when disabled so queue paths stay uniform.
        self._durable_queue = None
        self._durable_dirty: Dict[str, Any] = {}
        self._durable_persisted_ids: set = set()
        self._durable_staged_entries: list = []
        self._durable_recovered_ids: set = set()
        # Work the restored snapshot already counted, mapped to the number of
        # signals it covered (``None`` when only membership is known). Replay
        # books the difference, never the whole row again.
        self._durable_recovered_accounted: dict = {}
        self._accounting_restored_from_snapshot = False
        # Result of the spool ownership audit. Replaced whole under the queue
        # lock and read without it, so ``stats()`` never takes the lock; empty
        # until the first audit. See ``_audit_spool_ownership_locked``.
        self._spool_audit: Dict[str, Any] = {}
        self._spool_audit_at = None
        # Set when a snapshot written without a work spool is adopted by a
        # process that now has one; the retained completions resume from the
        # snapshot rather than from spool rows.
        self._spool_adopted_from_unspooled_snapshot = False
        self._durable_memory_checkpoint_healthy = True
        self._durable_memory_checkpoint_failures = 0

        # The spool must be read before the state snapshot so recovered
        # work IDs are known when interrupted classifier work is settled:
        # durably spooled work is replayed, everything else stays terminal.
        queue_file = os.getenv("CASCADE_LLM_QUEUE_FILE", "")
        if queue_file:
            self._durable_queue = DurableQueue(
                queue_file,
                max_entries=int(
                    os.getenv("CASCADE_LLM_QUEUE_MAX_ENTRIES", "15000")
                ),
                max_bytes=int(
                    os.getenv(
                        "CASCADE_LLM_QUEUE_MAX_BYTES", str(256 * 1024 * 1024),
                    )
                ),
                ttl_seconds=int(
                    os.getenv("CASCADE_LLM_QUEUE_TTL_SECONDS", "86400")
                ),
            )
            try:
                for entry in self._durable_queue.restore():
                    self._durable_persisted_ids.add(entry["_work_id"])
                    self._durable_recovered_ids.add(entry["_work_id"])
                    self._durable_staged_entries.append(entry)
            except Exception:
                self._durable_queue.close()
                raise

        self._restore_state()
        if self._ledger_url and self._ledger_receipt_pending_count():
            self._start_ledger_receipt_drain()
        self._start_memory_ledger_drain()
        self._start_state_flush_timer()

    def _qualified_suppression_allowed(self, agent, signal, decision):
        """Lifecycle authority, never a payload-provided approval flag.

        Called while process holds the lifecycle lock. Only the explicit
        qualified profile uses this; the bounded repeat profile is unchanged.
        """
        if (not self._verdict_authority_ready()
                or decision.outcome != Outcome.SUPPRESS or decision.agent_name != agent.name
                or signal.severity_input_valid is not True
                or signal.severity not in {"info", "low", "medium"}
                or signal.labels.get("label") in {"compliance", "fraud", "sanctions"}
                or not all(isinstance(v, str) and v.strip() for v in
                           (signal.source, signal.namespace, signal.cluster))
                or (self._state_file and (not self._state_healthy
                                         or getattr(self, "_save_failures", 0) > 0))):
            return False
        kind = signal.signal_type
        if agent is self._noise_suppressor or agent is self._repeat_suppressor:
            pattern = "dominant_type" if agent is self._noise_suppressor else "repeat_flood"
            return (kind in self._activated_types
                    and self._activated_patterns.get(kind) == pattern
                    and self._restored_authority_valid(kind, pattern))
        if agent in self._contextual_suppressors and not self._human_gate:
            context = getattr(signal, agent._context_key, "")
            identity = f"{kind}:{context}"
            record = self._qualified_record("context:" + identity, self._context_binding(identity))
            return bool(context in self._activated_contexts.get(kind, set())
                        and record and record["noise"] >= _PROMOTION_MIN_SAMPLES
                        and record["important"] == 0
                        and valid_time(self._context_activation_timestamps.get(identity), self._activation_ttl_hours)
                        and any(m.tier == "nano" and not m.deactivated
                                and m.config.get("pattern_type") == "contextual_noise"
                                and m.config.get("signal_type") == kind
                                and m.config.get("context_value") == context
                                for m in self._agent_metrics.values()))
        return False

    def admission_state(self, probe: bool = False) -> Dict:
        """Describe the ingest gate that process() enforces.

        Readiness has to agree with the gate, so this mirrors the refusal
        conditions below rather than approximating them. It is a *read* on
        every path: it takes no lock and commits nothing. It may arm a clock
        for the drain those paths own (see ``_start_completion_drain_timer``),
        which is the difference between asking for work and doing it.

        It used to do both, and the shape of that mistake is worth keeping:
        with a pending completion set the probe called completion.resume()
        under a non-blocking `_lifecycle_lock`, so a probe landing inside
        process()'s checkpoint answered `503 lifecycle_busy`. process() never
        makes that refusal -- it waits for the lock -- so readiness was
        reporting a state the gate does not have, and the platform withdrew a
        serving endpoint because it had won the race. Measured on cascade-aap:
        91 % of 4 Hz samples, ~10 min with no endpoints. Draining in a probe
        was the same error from the other side: past the age bound resume()
        discards work and deletes its durable marker, so the kubelet could
        have resolved evidence away.

        A pending set is therefore judged by the verdict of the last *real*
        drain, recorded in ``_completion_gate`` by resume(). That verdict is
        about the commit destination -- did a drain just commit results -- and
        it is not invalidated by a new arrival, because process() does not
        refuse over one: it drains inline and proceeds. Binding the verdict to
        the exact member set it was computed over made every new completion
        reopen the question, and on cascade-aap, where the classifier lands a
        result roughly once a second against a 2 s drain interval, the gate
        read closed in 355 of 361 samples on an instance accepting 150
        signals/s -- the kubelet withdrew the endpoint for 3 min 20 s at
        16:46:48Z (2026-11-24). That is the same defect in the mirror: a
        reported refusal the ingest path does not make. What blocks now is a
        failed attempt, or no attempt at all, or a success older than
        ``_completion_verdict_max_age`` -- each of which is a state in which
        nothing has shown the destination still commits.
        """
        blocked: list = []
        if not self.enabled:
            blocked.append("disabled")
        if self._classifier_recovery_error:
            blocked.append("classifier_recovery_error")
        elif (self.memory_archive is not None and self._durable_queue is not None
                and not self._state_file):
            blocked.append("memory_snapshot_required")
        elif self._completion_pending or self._completion_ack:
            if not self._completion_gate_open():
                blocked.append("classification_completion_pending")
                # Nothing has attempted this set yet, or the last attempt
                # failed. Either way somebody has to try, and it is not the
                # probe: arm the clock that owns the drain.
                self._start_completion_drain_timer()
        # The archive buffer is a second gate: process() refuses with
        # memory_audit_backpressure when a new lifecycle event cannot be
        # queued, whether or not any completion is pending. Omitting it here
        # reproduced the original defect from the other side -- cascade-k8s
        # and cascade-aap refused 100 % of signals on 2026-11-23 while /ready
        # answered 200, because the advertised entry count still showed
        # headroom on a full 16 MB byte budget.
        if (self.memory_archive is not None
                and self.memory_archive.health_snapshot()["admission_closed"]):
            blocked.append("memory_audit_backpressure")
        capacity = self._memory_source_capacity()
        gate = self._completion_gate
        gate_age = (None if gate["monotonic"] is None
                    else round(time.monotonic() - gate["monotonic"], 3))
        return {
            "open": not blocked,
            "blocked_by": blocked,
            "probed": bool(probe),
            "classification_completion_pending": len(self._completion_pending),
            "classification_ack_pending": len(self._completion_ack),
            "classification_completion_gate": gate["verdict"],
            # Provenance, not a precondition. False beside open admission is
            # the ordinary state of a working classifier: the destination is
            # proven and there is work it has not seen yet.
            "classification_completion_gate_covered": (
                gate["members"] == self._completion_members()),
            "classification_completion_gate_age_seconds": gate_age,
            "classification_completion_drain_reason": gate["reason"] or None,
            "classification_completion_drain_at": gate["at"],
            "classifier_recovery_error": self._classifier_recovery_error or None,
            "memory_audit_source_pending": capacity["pending"],
            "memory_audit_source_pending_max": capacity["pending_max"],
            "memory_audit_source_bytes": capacity["bytes"],
            "memory_audit_source_bytes_max": capacity["bytes_max"],
            "memory_audit_source_headroom_bytes": capacity["headroom_bytes"],
            "memory_audit_admission_floor_bytes": capacity["admission_floor_bytes"],
            "memory_audit_binding_limit": capacity.get("binding_limit"),
            "ledger_memory_pending": self._reported_ledger_memory_pending(),
            "ledger_memory_pending_max": self._ledger_memory_pending_max,
            "ledger_memory_consecutive_failures": (
                self._ledger_memory_consecutive_failures),
        }

    def _completion_members(self) -> frozenset:
        """The work ids a drain verdict is about."""
        return frozenset(self._completion_pending) | frozenset(self._completion_ack)

    def _completion_gate_open(self) -> bool:
        """True when a recent real drain showed results can be committed.

        No attempt, a failed attempt, or a success old enough that the clock
        has stopped retrying are all states in which nothing currently shows
        the destination works, so they read closed. A new arrival is none of
        those: it is work the destination has not been asked to commit yet,
        and process() accepts it after draining inline, so readiness must not
        refuse on it alone.
        """
        gate = self._completion_gate
        if self._classifier_recovery_error or gate["verdict"] != "open":
            return False
        if gate["monotonic"] is None:
            return False
        return (time.monotonic() - gate["monotonic"]
                <= self._completion_verdict_max_age)

    def note_completion_drain(self, ok: bool, reason: str = "") -> None:
        """Record what a real drain attempt found.

        Called by completion.resume() on both exits, so the verdict names a
        commit that happened rather than one inferred from a clock reading.
        """
        self._completion_gate = {
            "verdict": "open" if ok else "closed",
            "at": datetime.now(timezone.utc).isoformat(),
            "monotonic": time.monotonic(),
            "reason": "" if ok else reason,
            "members": self._completion_members(),
        }

    def _start_completion_drain_timer(self) -> None:
        """Arm the clock that attempts a pending completion set.

        The drain has to happen somewhere: an instance that only receives
        federated imports never reaches process(), and a restored pending set
        would otherwise hold the gate closed with nothing to advance it. It
        used to happen inside readiness, which made the kubelet an ingest path
        and put a lock acquisition in front of a serving endpoint. Here the
        probe only starts a clock; the timer thread calls exactly the drain
        the ingest path calls, with the same shed bound.

        Idempotent: at most one attempt is in flight. A set that keeps failing
        is retried by the next reader or by the maintenance tick -- never
        inside the reader, and never more than once per interval.
        """
        if self._closed:
            return
        with self._completion_timer_lock:
            if self._completion_timer is not None:
                return
            try:
                timer = threading.Timer(
                    max(0.01, float(self._completion_drain_interval)),
                    self._completion_drain_tick,
                )
                timer.daemon = True
            except RuntimeError as exc:
                log.warning("Completion drain clock unavailable: %s", exc)
                return
            self._completion_timer = timer
        try:
            timer.start()
        except RuntimeError as exc:
            with self._completion_timer_lock:
                self._completion_timer = None
            log.warning("Completion drain clock unavailable: %s", exc)

    def _completion_drain_tick(self) -> None:
        with self._completion_timer_lock:
            self._completion_timer = None
        if self._closed or not (self._completion_pending or self._completion_ack):
            return
        try:
            completion.resume(self, shed=True)
        except Exception as exc:
            log.warning("Completion drain failed: %s", exc)

    def process(self, signals: list) -> Dict:
        if not self.enabled or not signals:
            return {"enabled": False}

        if self._classifier_recovery_error:
            return {"enabled": False, "accepted": False, "durable_acceptance": False,
                    "backpressure": True, "status": "classification_recovery_required"}
        if self.memory_archive is not None and self._durable_queue is not None and not self._state_file:
            return {"enabled": False, "accepted": False, "durable_acceptance": False,
                    "backpressure": True, "status": "memory_snapshot_required"}
        if (self._completion_pending or self._completion_ack) and not completion.resume(
                self, shed=True):
            self._flush_memory_events()
            return {"enabled": False, "accepted": False, "durable_acceptance": False,
                    "backpressure": True, "status": "classification_completion_pending"}
        cascade_signals = [_to_cascade_signal(s) for s in signals]

        t0 = time.monotonic()
        with self._lifecycle_lock:
            self._check_activation_ttl()
            # The legacy nano profile also runs learned agents. Withhold just
            # those agents during recovery; the deterministic stages still run.
            withheld = () if self._verdict_authority_ready() else (
                self._repeat_suppressor, self._noise_suppressor, *self._contextual_suppressors,
            )
            cascade_result = self.pipeline.run(cascade_signals, withheld_agents=withheld)
        cascade_ms = (time.monotonic() - t0) * 1000

        triage_tags = (
            self._triage_advisor.assess(cascade_signals)
            if self._triage_advisor is not None else {}
        )

        self._last_remaining = list(cascade_result.remaining)
        remaining_count = len(cascade_result.remaining)
        handled_count = len(signals) - remaining_count
        self.stats.signals_processed += len(signals)
        self.stats.cascade_handled += handled_count
        self.stats.cascade_forwarded += remaining_count
        if self.stats.signals_processed > 0:
            self.stats.compression_ratio = self.stats.cascade_handled / self.stats.signals_processed
        self.stats.last_updated = datetime.now(timezone.utc).isoformat()
        self._record_terminal_routes(cascade_signals, cascade_result)

        self.corpus_analyzer.observe(cascade_signals)

        # Shadow validation samples removals, so it must not be gated on the
        # activation registry. Under the shipped `qualified_repeat_update`
        # profile compression is repeat collapse, which never activates an
        # agent; requiring a suppressor here made coverage structurally zero
        # on a healthy instance. `_queue_shadow_samples` decides what is worth
        # re-checking and is profile-aware.
        if self._shadow_sample_rate > 0 and self._llm_url:
            self._queue_shadow_samples(cascade_result, cascade_signals)

        if self.suppression_archive is not None:
            self.suppression_archive.record_batch(
                cascade_result.decisions, cascade_signals)

        memory_targets = {}
        if self.memory_archive is not None:
            for sig in cascade_result.remaining:
                classification = "needs_attention"
                for d in cascade_result.decisions:
                    if d.signal_id == sig.signal_id and d.classification:
                        classification = d.classification
                        break
                try:
                    memory = self.memory_archive.store(sig, classification=classification)
                except MemoryEventBackpressure:
                    self._flush_memory_events()
                    return {"enabled": False, "accepted": False, "durable_acceptance": False,
                            "backpressure": True, "status": "memory_audit_backpressure",
                            "recovery_required": True}
                memory_targets[id(sig)] = memory.memory_id
                if self._classification_dispatch_enabled() or self._durable_queue is not None:
                    with self._pending_memory_lock:
                        self._pending_memory_ids[str(sig.signal_id)] = memory.memory_id
            self._mark_state_dirty()

        # Meta: detect memory pressure (above 80% capacity)
        if self.memory_archive is not None:
            mem_usage = self.memory_archive.size / max(1, self.memory_archive._max_capacity)
            if mem_usage > 0.8:
                self._emit_meta(
                    "meta_memory_pressure", "medium",
                    f"Memory archive at {mem_usage:.0%} "
                    f"({self.memory_archive.size}/{self.memory_archive._max_capacity})",
                    usage=round(mem_usage, 3),
                    size=self.memory_archive.size,
                    capacity=self.memory_archive._max_capacity,
                )

        # Checkpoint classification memories before queue admission so a
        # durable spool entry can never reference an unpersisted memory.
        if not self._checkpoint_classification_memories():
            return {"enabled": False, "accepted": False, "durable_acceptance": False,
                    "backpressure": True, "status": "memory_checkpoint_failed",
                    "recovery_required": True}
        # Value-rule matches carry their taxonomy label authoritatively
        # (deterministic, versioned spec — the qualified-head discipline).
        # Covered types with no rule match take the healthy-by-spec else
        # label on the same authoritative path.
        value_rule_labels = {}
        for d in cascade_result.decisions:
            if d.agent_name == "value_rule" and d.metadata.get("label"):
                value_rule_labels[str(d.signal_id)] = {
                    "label": d.metadata["label"],
                    "rule": d.metadata["value_rule"],
                    "classification": d.classification,
                    "confidence": d.confidence,
                    "revision": d.metadata["spec_revision"],
                }
        if (self._value_rule_agent is not None
                and self._value_rule_agent._covers):
            remaining_ids = {str(s.signal_id) for s in cascade_result.remaining}
            for sig in cascade_result.remaining:
                if str(sig.signal_id) in value_rule_labels:
                    continue
                match = self._value_rule_agent.evaluate(sig)
                if match is not None:
                    continue  # a rule matched but declared no label
                else_entry = self._value_rule_agent.else_label(sig)
                if else_entry is not None:
                    value_rule_labels[str(sig.signal_id)] = else_entry
                    self.stats.value_rule_else_classified += 1
        if not self._enqueue_llm_signals(cascade_result.remaining,
                                         value_rule_labels, memory_targets=memory_targets):
            return {
                'enabled': False, 'accepted': False, 'durable_acceptance': False,
                'backpressure': True, 'status': 'classifier_checkpoint_failed',
                'recovery_required': True, 'signals': len(signals),
                'action': 'retry checkpoint or reconcile original signal IDs before replay',
                '_remaining_signal_ids': [str(sig.signal_id) for sig in cascade_result.remaining],
                'limitation': 'Processing may have changed in-memory state; classifier work is not durably accepted.',
            }

        # Meta: detect LLM starvation (buffer above 80% and all threads busy)
        buffer_pct = len(self._llm_buffer) / max(1, self._llm_max_buffer)
        if (buffer_pct > 0.8
                and self._llm_active_threads >= self._llm_max_concurrent
                and self._llm_url):
            self._emit_meta(
                "meta_llm_starvation", "high",
                f"LLM buffer at {buffer_pct:.0%} ({len(self._llm_buffer)}/{self._llm_max_buffer}) "
                f"with {self._llm_active_threads}/{self._llm_max_concurrent} threads busy",
                buffer_size=len(self._llm_buffer),
                buffer_max=self._llm_max_buffer,
                active_threads=self._llm_active_threads,
                max_threads=self._llm_max_concurrent,
            )

        self._dispatch_llm_batches()

        if self._shadow_buffer and not self._shadow_running and self._llm_url:
            # Drain at the admission rate. A batch larger than the per-minute
            # budget would hold `_shadow_running` for minutes and serialise the
            # sample behind itself while the buffer keeps growing.
            take = max(1, int(self._shadow_max_per_minute))
            batch = list(self._shadow_buffer[:take])
            self._shadow_buffer = self._shadow_buffer[take:]
            threading.Thread(target=self._run_shadow_llm, args=(batch,), daemon=True).start()

        now = time.monotonic()
        if now - self._last_promotion_time > self._promotion_interval:
            self._last_promotion_time = now
            self._start_promotion_cycle()

        if self._ledger_url:
            self._enqueue_decisions_to_ledger(cascade_result, cascade_signals)

        return {
            "enabled": True,
            'accepted': True, 'backpressure': False,
            'durable_acceptance': bool(self._state_file) and self._state_healthy,
            'queue_persistence': 'snapshot' if self._state_file else 'memory_only',
            "signals": len(signals),
            "cascade_ms": round(cascade_ms, 1),
            "compression": round(cascade_result.compression_ratio, 3),
            "triaged_repeats": sum(
                bool(tag["exact_repeat"]) for tag in triage_tags.values()
            ),
            "triage_eligible": len(triage_tags),
            "triage_unqualified": len(signals) - len(triage_tags),
            "_remaining_signal_ids": [
                str(sig.signal_id) for sig in cascade_result.remaining
            ],
            "_remaining_signal_content": {
                str(sig.signal_id): deepcopy(sig.content) for sig in cascade_result.remaining
            },
            "_triage": triage_tags,
        }

    def _record_terminal_routes(self, signals: list, result: Any) -> None:
        """Account for every input exactly once without equating compression with savings."""
        remaining = {signal.signal_id for signal in result.remaining}
        outcomes: Dict[Any, set] = defaultdict(set)
        for decision in result.decisions:
            outcomes[decision.signal_id].add(decision.outcome)
        for signal in signals:
            if signal.signal_id in remaining:
                tier = "macro_eligible" if signal.severity in {"critical", "high"} else "micro_eligible"
            elif Outcome.DEDUPE in outcomes[signal.signal_id]:
                tier = "deduplicated"
            elif Outcome.SUPPRESS in outcomes[signal.signal_id]:
                tier = "suppressed"
            elif Outcome.CLASSIFY in outcomes[signal.signal_id]:
                tier = "classified_without_ai"
            else:
                tier = "excluded"
            self._route_counts[tier] += 1

    def _enqueue_llm_signals(self, signals: list, value_rule_labels: dict = None, *, memory_targets=None) -> bool:
        value_rule_labels = value_rule_labels or {}
        # The priority lane is dispatched ahead of the normal buffer, so its
        # wait is not the backlog's wait: shedding critical/high work on a
        # normal-lane measurement would discard the one class of signal that
        # would actually have been served in time.
        shed_budget = self._llm_admission_wait_budget()
        with self._llm_queue_lock:
            shed_undeliverable = (
                shed_budget > 0.0
                and self._llm_normal_lane_head_age_seconds() > shed_budget
            )
            for sig in signals:
                self._llm_accounting_enqueued += 1
                if shed_undeliverable and sig.severity not in {"critical", "high"}:
                    self._shed_undeliverable_locked(sig)
                    continue
                entry = AdmittedQueueEntry(sig)
                content, truncated = self._compact_llm_content(sig.content)
                if self._durable_queue is not None:
                    content = sanitize_payload(content)
                now = datetime.now(timezone.utc).isoformat()
                signal_id = str(sig.signal_id)
                if memory_targets is None:
                    with self._pending_memory_lock:
                        memory_id = self._pending_memory_ids.get(signal_id)
                else:
                    memory_id = memory_targets.get(id(sig))
                entry.update({
                    "_memory_ids": {signal_id: str(memory_id)} if memory_id else {},
                    "_work_id": str(uuid4()),
                    "signal_id": signal_id,
                    "labels": dict(sig.labels or {}),
                    "content": content,
                    "_signal_ids": [signal_id],
                    "_signal_ids_bytes": len(signal_id.encode("utf-8")) + 16,
                    "_enqueued_at": now,
                })
                # Discard the fingerprint on any lossy projection. Keep a stable
                # index key for live entries; each later reuse rechecks the bytes.
                entry.admission_key = entry.verified_key()
                key = entry.admission_key
                rule = value_rule_labels.get(signal_id)
                if rule is not None and entry["severity_input_valid"]:
                    # Authoritative deterministic label: no model call, and
                    # no coalescing (each match is accounted individually).
                    entry["_value_rule"] = rule
                entry["_queue_bytes"] = self._estimate_llm_entry_bytes(entry)
                if sig.severity in {"critical", "high"}:
                    self._llm_priority_buffer.append(entry)
                    self._llm_priority_buffer_bytes += entry["_queue_bytes"]
                else:
                    if key is not None and self._can_coalesce(entry):
                        existing = self._llm_coalesce_index.get(key)
                        if (existing is not None and existing.verified_key() == key
                                and (signal_id not in existing["_signal_ids"]
                                     or existing["_memory_ids"].get(signal_id) == entry["_memory_ids"].get(signal_id))):
                            # Same semantic signal is already queued for
                            # classification: one LLM call can answer for
                            # every occurrence, so fold this signal into the
                            # existing entry instead of enqueueing a new one.
                            old_size = self._entry_queue_bytes(existing)
                            aggregation = existing.setdefault(
                                "_aggregation", {
                                    "occurrence_count": 1,
                                    "first_seen": existing.get("_enqueued_at", now),
                                },
                            )
                            aggregation["occurrence_count"] += 1
                            aggregation["last_seen"] = now
                            existing["_memory_ids"].update(entry["_memory_ids"])
                            existing["_signal_ids"].append(signal_id)
                            existing["_signal_ids_bytes"] = existing.get(
                                "_signal_ids_bytes", 0,
                            ) + len(signal_id.encode("utf-8")) + 16
                            existing.pop("_queue_bytes", None)
                            new_size = self._entry_queue_bytes(existing)
                            self._llm_buffer_bytes += new_size - old_size
                            self._llm_coalesced += 1
                            self._llm_coalesced_by_type[sig.signal_type] += 1
                            if truncated:
                                self._llm_payloads_truncated += 1
                            self._mark_durable_locked(existing)
                            continue
                        self._llm_coalesce_index[key] = entry
                    self._llm_buffer.append(entry)
                    self._llm_buffer_bytes += entry["_queue_bytes"]
                if truncated:
                    self._llm_payloads_truncated += 1
                self._mark_durable_locked(entry)
            self._enforce_llm_buffer_limit_locked()
            self._enforce_llm_priority_limit_locked()
            spooled = self._flush_durable_locked()
        if self._state_file:
            self._mark_state_dirty()
            accepted = self._save_state(settle=True)
            if not accepted:
                with self._lifecycle_lock:
                    self._fence_learning('enqueue checkpoint failed')
            return accepted and spooled
        return spooled

    def _accumulate_queue_drop_receipt(
        self, entries: int, members: int, by_severity: dict, *, reason: str,
    ) -> None:
        """Add discarded critical/high work to the next receipt window.

        Called from the drop path while the queue lock is already held, so it
        may only touch integers. Returns without recording when no ledger is
        configured: a window nothing will ever read is not worth a lock.
        """
        if not self._ledger_url or members <= 0:
            return
        window = self._queue_drop_window
        if window["started"] is None:
            window["started"] = time.monotonic()
            window["reason"] = reason
        window["entries"] = int(window["entries"]) + entries
        window["members"] = int(window["members"]) + members
        recorded = window["by_severity"]
        for severity, count in by_severity.items():
            recorded[severity] = recorded.get(severity, 0) + count

    def _note_target_eviction(self, members, severity, outlet):
        """Count members whose linked memory was gone before they applied.

        ``outlet`` names which discard did it, because the three are not
        interchangeable: ``predispatch`` never reached the model,
        ``postdispatch`` was answered and then could not apply, and
        ``restore`` was discarded from the journal at boot. Callers hold
        ``_llm_queue_lock``; the counters are per-process, so a roll restarts
        the census and the lifetime pre-dispatch total stays the only number
        that survives it.
        """
        members = int(members)
        if members <= 0:
            return
        severity = str(severity or "unknown")
        if outlet == "predispatch":
            self._llm_target_evicted_predispatch += members
            bucket = self._llm_target_evicted_predispatch_by_severity
        elif outlet == "postdispatch":
            self._llm_target_evicted_postdispatch += members
            bucket = self._llm_target_evicted_postdispatch_by_severity
        elif outlet == "restore":
            self._llm_target_evicted_restore_discard += members
            bucket = self._llm_target_evicted_restore_discard_by_severity
        else:  # pragma: no cover - programming error, not an input
            raise ValueError(f"unknown target eviction outlet: {outlet!r}")
        bucket[severity] += members

    def _drop_dead_targets_locked(self, batch: list) -> list:
        """Resolve entries whose linked memories were already evicted.

        `apply()` discards exactly these after the model has answered, and an
        answer to an evicted target can never be applied, so the model call is
        pure loss. The eviction is final: `_admit_memory` moves the victim's
        content hash into the rejection set, so nothing re-creates the target.
        Checking before dispatch leaves the loss identical and removes the
        cost that keeps the rest of the queue waiting.

        Members are independent observations, so an entry survives if any
        linked memory is still present. An entry with no readable link is kept:
        absence of evidence is not evidence of eviction.
        """
        archive = self.memory_archive
        if archive is None or not batch:
            return batch
        live = []
        dead = []
        for entry in batch:
            links = [value for value in (entry.get("_memory_ids") or {}).values() if value]
            if not links:
                live.append(entry)
                continue
            survivors = 0
            for raw in links:
                try:
                    memory_id = UUID(raw)
                except (ValueError, TypeError, AttributeError):
                    survivors += 1
                    continue
                if archive.get(memory_id) is not None:
                    survivors += 1
            (live if survivors else dead).append(entry)
        if dead:
            self._discard_pending_memory_ids(dead, status="dropped")
            members = sum(
                len(entry.get("_memory_ids") or {}) for entry in dead
            )
            # These members never reached dispatch, so they are queued drops:
            # ``queued + in_flight + succeeded + failed + dropped`` must still
            # close against ``enqueued``.
            self._llm_accounting_dropped += members
            self._llm_dropped += len(dead)
            # Severity is read once here: the same pass decides the aggregate
            # counter and the receipt window, so a drop can never be counted
            # in one of them and missing from the other.
            receipt_entries = 0
            receipt_members = 0
            receipt_by_severity: Dict[str, int] = {}
            for entry in dead:
                severity = entry.get("severity", "unknown")
                self._llm_dropped_by_severity[severity] += 1
                self._note_target_eviction(
                    len(entry.get("_memory_ids") or {}), severity,
                    "predispatch")
                if severity in {"critical", "high"}:
                    receipt_entries += 1
                    receipt_members += len(entry.get("_memory_ids") or {})
                    receipt_by_severity[severity] = (
                        receipt_by_severity.get(severity, 0) + 1)
            self._accumulate_queue_drop_receipt(
                receipt_entries, receipt_members, receipt_by_severity,
                reason="dead_predispatch",
            )
            self._llm_dropped_target_evicted += members
            self._llm_dropped_dead_target_predispatch += members
            # This can fire once per dispatch loop, and on cascade-aap it
            # resolves every batch, so the line is throttled: the counters are
            # the per-second signal, and the totals below keep the suppressed
            # lines from costing any information. ``None`` rather than 0.0,
            # because a monotonic clock is not required to start at zero.
            now = time.monotonic()
            if (self._llm_dead_target_log_at is None
                    or now - self._llm_dead_target_log_at >= 60.0):
                self._llm_dead_target_log_at = now
                log.warning(
                    "Discarding %d queued entry (%d member) before dispatch: "
                    "linked memory evicted before classification "
                    "(%d member cumulative)",
                    len(dead), members,
                    self._llm_dropped_dead_target_predispatch,
                )
        return live

    def _dispatch_llm_batches(self) -> None:
        if (self._closed or not self._durable_memory_checkpoint_healthy
                or not completion.resume(self) or not self._classification_dispatch_enabled()):
            return
        while True:
            with self._llm_queue_lock:
                # An ack marker awaiting its snapshot is not a reason to hold
                # dispatch: the work behind it is finished and its spool row is
                # already safe to delete, so dispatching more cannot grow the
                # journal past the window's worth of results. A marker that is
                # *not* durable still cannot be deleted, and it is the drain
                # clock, not this loop, that owns landing it. Unapplied results
                # still stop dispatch here, as before.
                if self._completion_pending or self._classifier_recovery_error:
                    return
                try:
                    # Reclaim expired rows before retrying a capacity-blocked write.
                    self._expire_durable_locked()
                except Exception:
                    if self._durable_queue is not None:
                        self._durable_queue.healthy = False
                        self._durable_queue.failures += 1
                    log.error("Durable classification queue expiry failed; dispatch paused")
                    return
                if not self._flush_durable_locked():
                    return
                # Newly committed RAM work may itself have aged past TTL while
                # storage was unavailable. Do not dispatch it as fresh work.
                try:
                    self._expire_durable_locked()
                except Exception:
                    if self._durable_queue is not None:
                        self._durable_queue.healthy = False
                        self._durable_queue.failures += 1
                    log.error("Durable classification queue expiry failed; dispatch paused")
                    return
                if (self._spool_audit_at is None
                        or time.monotonic() - self._spool_audit_at
                        >= SPOOL_OWNERSHIP_AUDIT_INTERVAL_SECONDS):
                    # After the flush and the sweep, so the audit sees the
                    # spool as it now stands, and throttled because it reads
                    # the table rather than the counters.
                    self._audit_spool_ownership_locked()
                if not self._llm_priority_buffer and not self._llm_buffer:
                    return
                with self._llm_lock:
                    if self._llm_active_threads >= self._llm_max_concurrent:
                        return
                    self._llm_active_threads += 1

                priority_count = min(
                    len(self._llm_priority_buffer), self._llm_batch_size,
                )
                batch = list(self._llm_priority_buffer[:priority_count])
                self._llm_priority_buffer = self._llm_priority_buffer[priority_count:]
                self._llm_priority_buffer_bytes = max(
                    0, self._llm_priority_buffer_bytes
                    - sum(self._entry_queue_bytes(sig) for sig in batch),
                )
                normal_count = self._llm_batch_size - len(batch)
                if normal_count:
                    normal = list(self._llm_buffer[:normal_count])
                    self._llm_buffer = self._llm_buffer[normal_count:]
                    for sig in normal:
                        key = getattr(sig, "admission_key", None)
                        if key and self._llm_coalesce_index.get(key) is sig:
                            self._llm_coalesce_index.pop(key, None)
                    self._llm_buffer_bytes = max(
                        0, self._llm_buffer_bytes
                        - sum(self._entry_queue_bytes(sig) for sig in normal),
                    )
                    batch.extend(normal)
                batch = self._drop_dead_targets_locked(batch)
                if not batch:
                    # Everything sliced from the queues was already
                    # undeliverable. Release the worker slot taken above and
                    # let the loop re-check: the remaining buffers may still
                    # hold live work.
                    with self._llm_lock:
                        self._llm_active_threads -= 1
                    continue
                dispatched_signals = sum(
                    len(sig.get("_signal_ids") or [sig.get("signal_id", "")])
                    for sig in batch
                )
                self._llm_accounting_dispatched += dispatched_signals
                for entry in batch:
                    self._classifier_inflight[entry['_work_id']] = entry
            self._mark_state_dirty()
            if self._state_file and not self._save_state(settle=True):
                with self._llm_queue_lock:
                    for entry in batch:
                        self._classifier_inflight.pop(entry['_work_id'], None)
                    self._llm_priority_buffer[:0] = [e for e in batch if e.get('severity') in {'critical', 'high'}]
                    self._llm_buffer[:0] = [e for e in batch if e.get('severity') not in {'critical', 'high'}]
                    self._llm_priority_buffer_bytes = sum(self._entry_queue_bytes(e) for e in self._llm_priority_buffer)
                    self._llm_buffer_bytes = sum(self._entry_queue_bytes(e) for e in self._llm_buffer)
                    self._llm_accounting_dispatched -= dispatched_signals
                    # Re-queued entries must become coalesce targets again;
                    # their index entries were dropped at dispatch.
                    self._rebuild_llm_coalesce_index_locked()
                with self._llm_lock:
                    self._llm_active_threads -= 1
                return
            try:
                threading.Thread(
                    target=self._run_llm, args=(batch,), daemon=True,
                ).start()
            except Exception as exc:
                # The batch has already left both queues. Treat failure to
                # create its worker as a terminal classifier failure so the
                # original-signal accounting cannot remain falsely in-flight.
                # Terminal-failed work is deleted from the durable spool:
                # cross-restart accounting must not replay counted outcomes.
                with self._llm_queue_lock:
                    self._llm_accounting_failed += dispatched_signals
                    for entry in batch:
                        self._classifier_inflight.pop(entry['_work_id'], None)
                    self._discard_pending_memory_ids(batch, status="failed")
                with self._llm_lock:
                    self._llm_active_threads -= 1
                log.error("Could not start classifier worker: %s", str(exc)[:80])
                self._mark_state_dirty()
                self._save_state()

    def _classification_dispatch_enabled(self) -> bool:
        """Return whether queued survivors have an available classifier path."""
        if self._llm_url:
            return True
        return self.classifier.mode == "semantic" and self.classifier.semantic is not None

    def _forget_pending_memory(self, sig: dict) -> None:
        with self._pending_memory_lock:
            self._pending_memory_ids.pop(str(sig.get("signal_id", "")), None)

    def _set_entry_classification_status(self, entry, status):
        """Mirror a queue outcome onto the linked memory evidence."""
        if self.memory_archive is None:
            return
        with self._pending_memory_lock:
            memory_ids = {
                self._pending_memory_ids.get(str(identifier))
                for identifier in entry.get("_signal_ids") or [entry.get("signal_id", "")]
            }
        with self.memory_archive._lock:
            for memory_id in memory_ids - {None}:
                memory = self.memory_archive.get(memory_id)
                if memory:
                    memory.evidence["classification_status"] = status
                    memory.last_modified_at = datetime.now(timezone.utc).isoformat()

    def _discard_pending_memory_ids(self, entries: list, *, delete_work=True,
                                    status="dropped") -> None:
        """Retire queue entries and their memory linkage consistently.

        Memory status is recorded, durable work is optionally deleted, and
        pending signal→memory links are removed so a later classification
        cannot write back to an already-discarded observation.
        """
        for entry in entries:
            self._set_entry_classification_status(entry, status)
            if delete_work:
                self._mark_durable_locked(entry, delete=True)
            with self._pending_memory_lock:
                for signal_id in entry.get("_signal_ids") or [entry.get("signal_id", "")]:
                    self._pending_memory_ids.pop(str(signal_id), None)

    def _checkpoint_classification_memories(self):
        """Checkpoint before queue admission, sharing the coalescing window.

        The direction of the invariant is unchanged: no durable spool row is
        published unless a snapshot containing the memories it references is
        already on disk or has been attempted. What changed is settlement.
        This used to serialize the whole archive on every admitted request,
        and that was the real writer behind cascade-k8s's six snapshot writes
        per 20 s (2026-12-09, image a848ebb): ``settle=True`` at the two call
        sites around it could not help, because the one gate between ingest
        and the spool paid the strict price. Each write is 17 MB gzipped /
        45 MB of JSON, worth ~3 s of GIL, which is what starved ``/health``
        past its probe deadline.

        Unchanged for a caller who actually changed something: a request that
        advanced the archive writes (or, inside the window, marks the trailing
        clock) before its spool rows are published. A request that changed
        nothing since the last completed snapshot now writes nothing at all,
        because there is nothing for it to record.

        Cost of the window, stated plainly: a crash can land a spool row up to
        one window (``CASCADE_STATE_SAVE_MIN_INTERVAL_SECONDS``, 20 s) before
        the snapshot that records its memory. The spool still replays that
        classification work at least once, but its result can never be
        applied: restore resolves the member as a dropped observation --
        counted in ``dropped``, released from the in-flight gauge, never
        reported as success. That is the trade a848ebb accepted for the
        surrounding call sites; applying it here is what makes the window
        cover admissions instead of sitting behind them.
        """
        if self._durable_queue is None or not self._state_file:
            return True
        if not self._state_save_pending():
            # Nothing has changed since a completed snapshot, so the spool is
            # already safe to publish against. A previous failed checkpoint
            # cannot reach this branch: a failure leaves its generation
            # unsaved, which is exactly what ``_state_save_pending`` reports.
            return True
        healthy = self._save_state(settle=True)
        self._durable_memory_checkpoint_healthy = bool(healthy)
        if not healthy:
            self._durable_memory_checkpoint_failures += 1
        return bool(healthy)

    def _mark_durable_locked(self, entry, *, delete=False):
        """Stage a queue-entry upsert or deletion for the durable spool."""
        if self._durable_queue is None:
            return
        identifier = entry.get("_work_id")
        if not identifier:
            return
        if delete and identifier not in self._durable_persisted_ids:
            self._durable_dirty.pop(identifier, None)
            return
        self._durable_dirty[identifier] = None if delete else entry

    def _flush_durable_locked(self):
        """Commit staged spool changes; failure stops dispatch, never RAM fallback."""
        if self._durable_queue is None or not self._durable_dirty:
            return True
        if self._durable_queue.apply(self._durable_dirty):
            for identifier, entry in self._durable_dirty.items():
                if entry is None:
                    self._durable_persisted_ids.discard(identifier)
                else:
                    self._durable_persisted_ids.add(identifier)
            self._durable_dirty.clear()
            return True
        return False

    def _commit_retiring_spool_rows(self) -> None:
        """Settle staged spool deletes before a snapshot stops naming them.

        Called under ``_llm_queue_lock`` immediately before the journal walk,
        so no retirement can be staged in between. Raises ``SnapshotRefused``
        rather than let the journal claim a row is gone while the spool owns
        it; a refusal leaves the previous snapshot in place, which still names
        the row, and restore replays it.
        """
        if self._durable_queue is None:
            return
        if not any(entry is None for entry in self._durable_dirty.values()):
            return
        if self._flush_durable_locked():
            return
        log.error("Classification spool could not commit a staged delete; "
                  "refusing the snapshot that would orphan its row")
        raise SnapshotRefused("staged spool delete did not commit")

    def _expire_durable_locked(self):
        """Drop TTL-expired spool rows and their queued counterparts."""
        if self._durable_queue is None:
            return
        # Failure must stop dispatch; it must not silently fall back to RAM.
        expired = self._durable_queue.expire(protected=self._classifier_inflight)
        if expired:
            # Expiry is a real loss and used to happen silently. The spool's own
            # ``expired`` counter is the durable record; this line is the audit
            # trail that says when it moved.
            log.warning(
                "Dropped %d TTL-expired classification entries from the work "
                "spool (ttl=%ss)", len(expired), self._durable_queue.ttl_seconds)
        self._durable_persisted_ids.difference_update(expired)
        self._durable_queue.healthy = True
        for name, byte_name in (("_llm_buffer", "_llm_buffer_bytes"),
                                ("_llm_priority_buffer", "_llm_priority_buffer_bytes")):
            entries = getattr(self, name)
            dropped = [e for e in entries if e.get("_work_id") in expired]
            kept = [e for e in entries if e.get("_work_id") not in expired]
            setattr(self, name, kept)
            setattr(self, byte_name, sum(self._entry_queue_bytes(e) for e in kept))
            self._discard_pending_memory_ids(dropped, status="expired")
            self._llm_accounting_dropped += sum(
                len(e.get("_signal_ids") or [e.get("signal_id", "")]) for e in dropped
            )
            self._llm_dropped += len(dropped)
        self._rebuild_llm_coalesce_index_locked()

    def _complete_durable_restore(self):
        """Recover spooled work without increasing inference concurrency.

        Restored entries re-enter the RAM queues at their original priority.
        Entries the state snapshot already counted keep their accounting;
        entries the snapshot never saw (spool ahead of a failed snapshot)
        are counted as fresh admissions so per-signal accounting reconciles.
        """
        for entry in self._durable_staged_entries:
            signal_ids = entry.get("_signal_ids") or [entry.get("signal_id", "")]
            if (self._accounting_restored_from_snapshot
                    and entry["_work_id"] in self._durable_recovered_accounted):
                covered = self._durable_recovered_accounted[entry["_work_id"]]
                # ``None`` is a snapshot written before counts were kept: it
                # established membership, so assume its admission was counted.
                # Members folded in after the snapshot were never persisted,
                # so replay is their first count -- only the excess is new.
                if covered is not None and len(signal_ids) > covered:
                    self._llm_accounting_enqueued += len(signal_ids) - covered
            else:
                # The snapshot never saw this row (spool ahead of a failed
                # snapshot): replay is its first count.
                self._llm_accounting_enqueued += len(signal_ids)
            with self._pending_memory_lock:
                for signal_id, memory_id in (entry.get("_memory_ids") or {}).items():
                    try:
                        memory_id = UUID(memory_id)
                    except (ValueError, TypeError, AttributeError):
                        continue
                    self._pending_memory_ids[str(signal_id)] = memory_id
            entry.pop("_queue_bytes", None)
            if entry.get("severity") in {"high", "critical"}:
                self._llm_priority_buffer.append(entry)
                self._llm_priority_buffer_bytes += self._entry_queue_bytes(entry)
            else:
                self._llm_buffer.append(entry)
                self._llm_buffer_bytes += self._entry_queue_bytes(entry)
        self._durable_staged_entries = []
        with self._llm_queue_lock:
            self._rebuild_llm_coalesce_index_locked()
            self._enforce_llm_buffer_limit_locked()
            self._enforce_llm_priority_limit_locked()
            self._flush_durable_locked()


    def _estimate_llm_entry_bytes(self, entry: dict) -> int:
        """Estimate retained queue bytes, including container overhead."""
        serializable = {
            k: v for k, v in entry.items()
            if k not in {
                "_queue_bytes", "_coalesce_key", "_signal_ids", "_enqueued_at",
                "_signal_ids_bytes",
            }
        }
        try:
            encoded = json.dumps(
                serializable, separators=(",", ":"), ensure_ascii=False,
                default=str,
            ).encode("utf-8")
            internal_bytes = entry.get("_signal_ids_bytes")
            if not isinstance(internal_bytes, int) or internal_bytes < 0:
                internal_bytes = sum(
                    len(str(signal_id).encode("utf-8")) + 16
                    for signal_id in entry.get("_signal_ids", [])
                )
            return len(encoded) + internal_bytes + 320
        except (TypeError, ValueError):
            return len(str(serializable).encode("utf-8")) + 256

    def _entry_queue_bytes(self, entry: dict) -> int:
        size = entry.get("_queue_bytes")
        if not isinstance(size, int) or size < 0:
            size = self._estimate_llm_entry_bytes(entry)
            entry["_queue_bytes"] = size
        return size

    def _can_coalesce(self, entry: dict) -> bool:
        # A deployment may explicitly make a delivery attribute (e.g. signal_id)
        # part of classifier context. A fold would discard that per-member scope.
        backend = self.classifier.generative
        return (self._llm_coalescing_enabled and "_value_rule" not in entry
                and not (isinstance(backend, TemplateCachedClassifierBackend)
                         and backend.queue_context_keys))

    def _rebuild_llm_coalesce_index_locked(self) -> None:
        self._llm_coalesce_index = {
            entry.admission_key: entry for entry in self._llm_buffer
            if isinstance(entry, AdmittedQueueEntry) and entry.admission_key is not None
            and self._can_coalesce(entry)
        }

    def _llm_admission_wait_budget(self) -> float:
        """How long a classification result may wait and still be applicable.

        The bound in seconds, or 0.0 when it must not bind: no archive, no
        measurement yet, or the operator turned it off. A zero residency means
        turnover is not yet known (restart, idle instance, capacity change) and
        admission stays open, so this can only refuse work after it has
        measured that refusal is correct.
        """
        fraction = self._llm_admission_window_fraction
        if fraction <= 0.0 or self.memory_archive is None:
            return 0.0
        try:
            residency = self.memory_archive.residency_seconds()
        except Exception:  # noqa: BLE001 - never block admission on a stat
            return 0.0
        if residency <= 0.0:
            return 0.0
        return residency * fraction

    def _llm_normal_lane_head_age_seconds(self) -> float:
        """How long the front of the normal lane has already waited.

        The lane is FIFO, so this is a lower bound on any new admission's
        wait -- a quantity that can only refuse work once the front is
        provably too old, never on a prediction about the future. Read from
        the head rather than scanned: entries are appended with increasing
        enqueue time and retired from the front, so the head is the oldest.

        The one path that appends out of order is durable restore, which
        re-enters a spool at the tail. It can only make this smaller than the
        true oldest wait, and a smaller wait admits work, so the error is in
        the fail-open direction.
        """
        buffer = self._llm_buffer
        if not buffer:
            return 0.0
        stamp = buffer[0].get("_enqueued_at")
        if not stamp:
            return 0.0
        try:
            oldest = datetime.fromisoformat(stamp)
        except (TypeError, ValueError):
            return 0.0
        return max(0.0, (datetime.now(timezone.utc) - oldest).total_seconds())

    def _shed_undeliverable_locked(self, sig) -> None:
        """Refuse one new entry that cannot be applied before its target dies.

        The memory itself is already formed and stays in the archive; only the
        advisory classification is refused, so this loses no observation. The
        pending signal→memory link is dropped so a late result cannot write
        back to an observation this instance never admitted.
        """
        signal_id = str(sig.signal_id)
        self._llm_shed_target_expired += 1
        self._llm_shed_target_expired_by_severity[
            sig.severity if isinstance(sig.severity, str) else "unknown"] += 1
        self._llm_accounting_dropped += 1
        with self._pending_memory_lock:
            self._pending_memory_ids.pop(signal_id, None)

    def _llm_buffered_oldest_age_seconds(self) -> float:
        with self._llm_queue_lock:
            timestamps = [
                entry.get("_enqueued_at")
                for entry in self._llm_priority_buffer + self._llm_buffer
                if entry.get("_enqueued_at")
            ]
        if not timestamps:
            return 0.0
        try:
            oldest = min(datetime.fromisoformat(value) for value in timestamps)
            return max(
                0.0,
                (datetime.now(timezone.utc) - oldest).total_seconds(),
            )
        except (TypeError, ValueError):
            return 0.0

    def _llm_oldest_queue_age_seconds(self) -> float:
        """Age of the oldest classification work, RAM buffers and spool.

        The RAM buffers are only a batch window: ``_dispatch_llm_batches``
        slices a fixed batch out at a time, so during a backlog the buffers
        are cleared and refilled while the spool holds the real head of the
        queue. Reporting the RAM head alone understated the true age by
        exactly the unsent remainder (measured 2026-12-14: reported 716 s vs
        spool 1,108 s at ``CASCADE_LLM_BATCH=500``). The spool publishes its
        oldest row's birth as a counter, so this stays O(1) and off the disk.

        The spool's ``MIN(born)`` is not the same thing as the head of the
        queue once a row is retained for replay after a failed classification:
        that row is not waiting for a worker, it is waiting for a restart, and
        counting it made this metric describe a day-long backlog that did not
        exist (cascade-aap 2026-12-17: 39,517 s reported, 198 s buffered, three
        failed rows). ``live_oldest_born`` comes from the last ownership audit,
        which already separates those rows. An audit that has not run yet, or
        that failed, falls back to the raw spool head rather than to a
        comfortable zero: an unread spool must not read as an idle one.
        """
        buffered = self._llm_buffered_oldest_age_seconds()
        if self._durable_queue is None:
            return buffered
        try:
            oldest_born = self._durable_queue.stats().get("oldest_born")
        except Exception:  # noqa: BLE001 - a stat must never break the probe path
            return buffered
        audited = self._spool_audit or {}
        if not audited.get("error") and audited.get("live_rows") is not None:
            # The audit ran and counted the live rows. ``None`` beside a
            # known live count means there is no queued work at all, which is
            # a different answer from "nobody has read the spool yet".
            oldest_born = audited.get("live_oldest_born")
        if oldest_born is None:
            return buffered
        return max(buffered, max(0.0, time.time() - float(oldest_born)))

    def audit_spool_ownership(self) -> dict:
        """Run the spool ownership audit now and return its result."""
        with self._llm_queue_lock:
            return dict(self._audit_spool_ownership_locked())

    def _audit_spool_ownership_locked(self) -> dict:
        """Compare the spool's rows against the work this process can reach.

        A spool row exists only so dispatch can pick it up. Every row must
        therefore be reachable from the RAM queues, an in-flight or executing
        batch, a completion/ack marker, a staged spool change, or the boot
        restore set. A row outside all of them can never be dispatched and
        will not be deleted before its TTL: it is unowned, and repair is
        somebody else's decision.

        This reports and never reaps. The ownership sets are derived, so a
        missing owner would make real work look unowned; a report can be wrong
        without losing anything, a reap cannot. Observed on cascade-aap
        2026-12-16: one row born 2026-12-15T21:11:14Z was absent from every
        set above, so ``llm_oldest_queue_age_seconds`` read 58,596 s against a
        real backlog of ~32 min for a whole day.

        ``_durable_persisted_ids`` is deliberately not an owner. It is the
        process's claim about what is on disk, and a row that is on disk while
        the claim says otherwise is exactly the case worth seeing.

        A row whose classification ran and failed is a third thing: the spool
        keeps it by contract so ``restore()`` replays it after a restart, but
        until then no live structure can reach it. It is reported in
        ``terminal_failed_rows`` and is neither forgiven nor called an orphan,
        and it does not contribute to ``live_oldest_born`` -- nothing is
        waiting on it. It is still counted in ``rows``, because the evidence
        really is incomplete until the replay happens.
        """
        self._spool_audit_at = time.monotonic()
        if self._durable_queue is None:
            self._spool_audit = {"enabled": False}
            return self._spool_audit
        try:
            rows = self._durable_queue.audit_rows()
        except Exception as exc:  # noqa: BLE001 - a failed audit is not a clean one
            self._spool_audit = {
                "enabled": True, "rows": None, "owned_rows": None,
                "unowned_rows": None, "unowned_bytes": None,
                "unowned_oldest_age_seconds": None, "unowned_sample": [],
                "terminal_failed_rows": None, "terminal_failed_bytes": None,
                "terminal_failed_oldest_age_seconds": None,
                "terminal_failed_sample": [],
                "live_oldest_born": None, "live_rows": None,
                "checked_at": datetime.now(timezone.utc).isoformat(),
                "error": f"{type(exc).__name__}: {exc}",
            }
            log.warning(
                "Classification spool ownership audit failed: %s",
                str(exc)[:80])
            return self._spool_audit

        owned = set()
        for entry in self._llm_priority_buffer + self._llm_buffer:
            identifier = entry.get("_work_id")
            if identifier:
                owned.add(str(identifier))
        for collection in (self._classifier_inflight,
                           self._executing_work_ids,
                           self._completion_pending,
                           self._completion_ack,
                           self._durable_dirty):
            owned.update(str(identifier) for identifier in collection)
        for entry in self._durable_staged_entries:
            identifier = entry.get("_work_id")
            if identifier:
                owned.add(str(identifier))

        # A terminal-failed row is owned by the spool's replay contract, not by
        # a live structure, so it is reported in its own bucket rather than
        # silently forgiven. It is still counted in ``rows``/``pending_entries``
        # -- the evidence really is incomplete until a restart replays it, and
        # ``wait_for_llm`` must keep saying so.
        terminal = [row for row in rows if row[0] in self._terminal_failed_work]
        terminal_ids = {row[0] for row in terminal}
        unowned = [
            row for row in rows
            if row[0] not in owned and row[0] not in terminal_ids
        ]
        # Keep the terminal names only while their rows exist, so a long-lived
        # process does not accumulate ids for rows the TTL already retired.
        # Rows still owed a write are kept: a failed admission flush can leave
        # the entry staged, and dropping its name early would make it look
        # unexplained on the next audit.
        present = {row[0] for row in rows}
        present.update(str(identifier) for identifier in self._durable_dirty)
        for entry in self._durable_staged_entries:
            identifier = entry.get("_work_id")
            if identifier:
                present.add(str(identifier))
        self._terminal_failed_work &= present
        now = time.time()
        # The head of the *queue*: rows a worker can still pick up. Terminal
        # rows are excluded because nothing is waiting on them, and unowned
        # rows are excluded because no worker can reach them either -- the
        # unowned bucket reports those separately.
        live_born = [row[1] for row in rows
                     if row[0] in owned and row[0] not in terminal_ids]
        self._spool_audit = {
            "enabled": True,
            "rows": len(rows),
            "owned_rows": sum(
                1 for row in rows
                if row[0] in owned and row[0] not in terminal_ids),
            "unowned_rows": len(unowned),
            "unowned_bytes": sum(row[2] for row in unowned),
            "unowned_oldest_age_seconds": (
                round(max(0.0, now - min(row[1] for row in unowned)), 3)
                if unowned else 0.0),
            "unowned_sample": [row[0] for row in unowned[:5]],
            "terminal_failed_rows": len(terminal),
            "terminal_failed_bytes": sum(row[2] for row in terminal),
            "terminal_failed_oldest_age_seconds": (
                round(max(0.0, now - min(row[1] for row in terminal)), 3)
                if terminal else 0.0),
            "terminal_failed_sample": [row[0] for row in terminal[:5]],
            "live_oldest_born": min(live_born) if live_born else None,
            "live_rows": len(live_born),
            "checked_at": datetime.now(timezone.utc).isoformat(),
        }
        if unowned:
            # Once per audit interval, and it names what the process cannot
            # reach, because the counters cannot: ``pending_entries`` counts
            # these rows as backlog, and no queue age or depth reflects that
            # they will never move.
            log.warning(
                "Classification spool holds %d unowned row(s) (%d B, oldest "
                "%.1f s): not reachable from any queue, marker, or snapshot, "
                "so only TTL will retire them",
                len(unowned), self._spool_audit["unowned_bytes"],
                self._spool_audit["unowned_oldest_age_seconds"])
        if len(terminal) != self._spool_terminal_failed_seen:
            # State change, not steady state: the counter carries the steady
            # number, so a log line per audit interval would only add noise.
            self._spool_terminal_failed_seen = len(terminal)
            if terminal:
                log.info(
                    "Classification spool holds %d terminal-failed row(s) "
                    "(%d B, oldest %.1f s): retained for replay at the next "
                    "restart, not queued for a worker",
                    len(terminal), self._spool_audit["terminal_failed_bytes"],
                    self._spool_audit["terminal_failed_oldest_age_seconds"])
        return self._spool_audit

    def _compact_llm_content(self, content: Any) -> tuple:
        """Retain only bounded classification evidence in the async queue."""
        if not isinstance(content, dict):
            content = {"message": str(content)}
        truncated = False

        def shrink(value: Any, depth: int = 0) -> Any:
            nonlocal truncated
            if depth >= 4:
                truncated = True
                return str(value)[:512]
            if isinstance(value, str):
                if len(value.encode("utf-8")) > 2048:
                    truncated = True
                    return value.encode("utf-8")[:2048].decode("utf-8", "ignore")
                return value
            if isinstance(value, dict):
                items = list(value.items())
                if len(items) > 50:
                    truncated = True
                    items = items[:50]
                return {str(k): shrink(v, depth + 1) for k, v in items}
            if isinstance(value, (list, tuple)):
                if len(value) > 20:
                    truncated = True
                return [shrink(v, depth + 1) for v in list(value)[:20]]
            if value is None or isinstance(value, (bool, int, float)):
                return value
            truncated = True
            return str(value)[:512]

        compact = shrink(content)
        encoded = json.dumps(
            compact, separators=(",", ":"), ensure_ascii=False,
            default=str,
        ).encode("utf-8")
        if len(encoded) <= self._llm_max_content_bytes:
            return compact, truncated

        priority_keys = (
            "message", "event", "job_status", "failed", "elapsed",
            "launch_type", "host", "play", "task", "role", "playbook",
            "job_id", "current_state", "run_status", "reason",
        )
        bounded = {}
        for key in priority_keys:
            if key not in compact:
                continue
            candidate = {**bounded, key: compact[key], "_truncated": True}
            if len(json.dumps(candidate, default=str).encode("utf-8")) <= self._llm_max_content_bytes:
                bounded[key] = compact[key]
        bounded["_truncated"] = True
        if not bounded.get("message") and "message" in compact:
            budget = max(32, self._llm_max_content_bytes - 64)
            bounded["message"] = str(compact["message"]).encode("utf-8")[:budget].decode(
                "utf-8", "ignore",
            )
        return bounded, True

    def _enforce_llm_buffer_limit(self) -> None:
        """Public/test entry point for synchronized queue enforcement."""
        with self._llm_queue_lock:
            priority = [
                s for s in self._llm_buffer
                if s.get("severity") in {"critical", "high"}
            ]
            if priority:
                self._llm_buffer = [
                    s for s in self._llm_buffer
                    if s.get("severity") not in {"critical", "high"}
                ]
                self._llm_priority_buffer.extend(priority)
                self._llm_priority_buffer_bytes += sum(
                    self._entry_queue_bytes(sig) for sig in priority
                )
            self._enforce_llm_buffer_limit_locked()
            self._enforce_llm_priority_limit_locked()

    def _enforce_llm_buffer_limit_locked(self) -> None:
        self._llm_buffer_bytes = sum(
            self._entry_queue_bytes(sig) for sig in self._llm_buffer
        )
        if (len(self._llm_buffer) <= self._llm_max_buffer
                and self._llm_buffer_bytes <= self._llm_max_buffer_bytes):
            return

        kept = []
        kept_bytes = 0
        for sig in reversed(self._llm_buffer):
            size = self._entry_queue_bytes(sig)
            if (len(kept) < self._llm_max_buffer
                    and kept_bytes + size <= self._llm_max_buffer_bytes):
                kept.append(sig)
                kept_bytes += size
        kept.reverse()

        kept_ids = {id(s) for s in kept}
        dropped = [s for s in self._llm_buffer if id(s) not in kept_ids]
        self._llm_buffer = kept
        self._llm_buffer_bytes = kept_bytes
        self._rebuild_llm_coalesce_index_locked()
        self._discard_pending_memory_ids(dropped)
        self._llm_dropped += len(dropped)
        for sig in dropped:
            self._llm_dropped_by_severity[sig.get("severity", "unknown")] += 1
            self._llm_accounting_dropped += len(
                sig.get("_signal_ids") or [sig.get("signal_id", "")]
            )

        self._emit_meta(
            "meta_llm_queue_drop", "critical",
            f"LLM queue dropped {len(dropped)} signals under backpressure",
            dropped=len(dropped),
            dropped_total=self._llm_dropped,
            dropped_by_severity=dict(self._llm_dropped_by_severity),
            buffer_max=self._llm_max_buffer,
            buffer_max_bytes=self._llm_max_buffer_bytes,
            buffer_bytes=self._llm_buffer_bytes,
        )

    def _enforce_llm_priority_limit_locked(self) -> None:
        self._llm_priority_buffer_bytes = sum(
            self._entry_queue_bytes(sig) for sig in self._llm_priority_buffer
        )
        if (len(self._llm_priority_buffer) <= self._llm_priority_max_buffer
                and self._llm_priority_buffer_bytes <= self._llm_priority_max_bytes):
            return

        kept = []
        kept_bytes = 0
        ordered = (
            [s for s in self._llm_priority_buffer if s.get("severity") == "critical"]
            + [s for s in self._llm_priority_buffer if s.get("severity") == "high"]
        )
        for sig in ordered:
            size = self._entry_queue_bytes(sig)
            if (len(kept) < self._llm_priority_max_buffer
                    and kept_bytes + size <= self._llm_priority_max_bytes):
                kept.append(sig)
                kept_bytes += size

        kept_ids = {id(sig) for sig in kept}
        dropped = [
            sig for sig in self._llm_priority_buffer if id(sig) not in kept_ids
        ]
        self._llm_priority_buffer = kept
        self._llm_priority_buffer_bytes = kept_bytes
        self._discard_pending_memory_ids(dropped)
        self._llm_priority_dropped += len(dropped)
        self._llm_dropped += len(dropped)
        for sig in dropped:
            self._llm_dropped_by_severity[sig.get("severity", "unknown")] += 1
            self._llm_accounting_dropped += len(
                sig.get("_signal_ids") or [sig.get("signal_id", "")]
            )
        self._emit_meta(
            "meta_llm_priority_overflow", "critical",
            f"Protected LLM queue overflowed by {len(dropped)} signals",
            dropped=len(dropped),
            dropped_total=self._llm_priority_dropped,
            buffer_max=self._llm_priority_max_buffer,
            buffer_max_bytes=self._llm_priority_max_bytes,
        )

    def _discover_and_promote(self, *, new_agents=None):
        # The corpus scan is the expensive half of a sweep. Run it before
        # taking the lifecycle lock, otherwise a sweep stalls every request
        # for its whole duration (measured as 20 s of /stats latency and
        # 58 s for a one-signal /cascade POST on cascade-aap, 2026-11-17).
        if new_agents is None:
            new_agents = self.corpus_analyzer.maybe_analyze()
        with self._lifecycle_lock:
            return self._discover_and_promote_locked(new_agents=new_agents)

    def _discover_and_promote_locked(self, *, new_agents=None):
        self._check_activation_ttl()
        if self._state_file and not self._state_healthy:
            return
        if new_agents is None:
            new_agents = self.corpus_analyzer.maybe_analyze()
        for agent_metrics, rule in new_agents:
            sig_type = agent_metrics.config.get("signal_type", "")
            pattern_type = agent_metrics.config.get("pattern_type", "")
            if not sig_type or pattern_type not in {"repeat_flood", "dominant_type"}:
                continue

            self._agent_metrics[agent_metrics.name] = agent_metrics
            self._agent_rules[agent_metrics.name] = rule
            self._record_governance({
                "timestamp": datetime.now(timezone.utc).isoformat(),
                "event": "discovered",
                "agent": agent_metrics.name,
                "tier": "draft",
                "status": "awaiting_llm_validation",
                "config": agent_metrics.config,
            })

        for name, agent_metrics in self._agent_metrics.items():
            sig_type = agent_metrics.config.get("signal_type", "")
            pattern_type = agent_metrics.config.get("pattern_type", "")
            if (
                not sig_type
                or pattern_type not in {"repeat_flood", "dominant_type"}
                or sig_type in self._activated_types
            ):
                continue

            rule = self._agent_rules.get(name)
            record = (self._qualified_record('agent:' + name, self._rule_binding(agent_metrics, rule))
                      if rule else None)
            if record is None:
                agent_metrics.tier = 'draft'
                agent_metrics.human_approved = False
                agent_metrics.human_approved_by = None
                agent_metrics.human_approved_at = None
                continue
            noise = record['noise']
            important = record['important']
            total = noise + important
            if total == 0:
                continue

            unsafe_rate = important / total
            agent_metrics.samples_tested = total
            agent_metrics.accuracy = noise / total
            agent_metrics.false_positive_rate = unsafe_rate
            agent_metrics.false_negative_rate = unsafe_rate
            # The rate divides by samples_tested, so the count has to be the
            # same population. Leaving it at its default wrote 0 next to a
            # 0.0175 rate in the live trail on 2026-11-19.
            agent_metrics.false_negative_count = important
            agent_metrics.coverage = 1.0
            agent_metrics.rubric_status = (
                "green"
                if total >= _PROMOTION_MIN_SAMPLES
                and important <= _PROMOTION_ALLOWED_IMPORTANT
                else "red"
            )

            previous_tier = agent_metrics.tier
            transitions = 0
            while agent_metrics.tier in {"draft", "candidate", "pending_approval"}:
                current_tier = agent_metrics.tier
                self.promotion.check_promotion(agent_metrics)
                if agent_metrics.tier == current_tier:
                    break
                transitions += 1
            if agent_metrics.tier != previous_tier:
                # This is a per-agent summary of a climb. The per-transition
                # record is the "promotion" event that _flush_promotion_events
                # writes with the full evidence chain, so the two counts differ
                # whenever one sweep crosses more than one tier.
                self._record_governance({
                    "timestamp": datetime.now(timezone.utc).isoformat(),
                    "event": "promoted",
                    "mirror_of": "promotion",
                    "agent": name,
                    "from_tier": previous_tier,
                    "tier": agent_metrics.tier,
                    "transitions": transitions,
                    "status": agent_metrics.rubric_status,
                    # rubric_status is the nano activation gate (200 samples,
                    # zero important). A candidate promoted on 57 samples is
                    # honestly "red" against that gate, which is not a
                    # contradiction but reads like one without this label.
                    "status_scope": "nano_activation_gate",
                    "samples": total,
                    "important": important,
                })

            if (
                agent_metrics.tier != "nano"
                or total < _PROMOTION_MIN_SAMPLES
                or important > _PROMOTION_ALLOWED_IMPORTANT
            ):
                continue

            pattern_type = agent_metrics.config["pattern_type"]
            if pattern_type == "repeat_flood":
                self._repeat_suppressor.add_signal_type(sig_type)
                self._repeat_suppressor.set_tier(
                    sig_type, *suppression_tier_for(noise))
            else:
                self._noise_suppressor.add_noise_type(sig_type)
                self._noise_suppressor.set_tier(
                    sig_type, suppression_tier_for(noise)[1])
            self._activated_types.add(sig_type)
            self._activated_patterns[sig_type] = pattern_type
            self._activation_timestamps[sig_type] = datetime.now(timezone.utc).isoformat()
            self._record_governance({
                "timestamp": datetime.now(timezone.utc).isoformat(),
                "event": "activated",
                "agent": name,
                "tier": "nano",
                "status": "validated",
                "samples": total,
                "important": important,
                "config": agent_metrics.config,
            })
            log.info("ACTIVATED: %s (%d noise, %d important)",
                     sig_type, noise, important)
            self._emit_meta(
                "meta_agent_activated", "info",
                f"Agent activated for {sig_type} ({pattern_type})",
                agent=name, pattern_type=pattern_type,
                samples=total, noise=noise, important=important,
            )

        self._discover_contextual_noise()
        self._check_activation_ttl()
        self._refresh_suppression_tiers()
        self._flush_promotion_events()

    def _refresh_suppression_tiers(self):
        """Deepen graduated suppression as qualification evidence grows.

        Runs each promotion cycle: a type whose classified-noise record
        has crossed a tier boundary since activation suppresses more
        deeply. Withdrawal paths are unchanged — a tier never outlives
        the authority it deepens.
        """
        for kind in list(self._activated_types):
            noise = self._llm_noise_counts.get(kind)
            if type(noise) is not int:
                continue
            pattern = self._activated_patterns.get(kind, "repeat_flood")
            if pattern == "repeat_flood":
                self._repeat_suppressor.set_tier(
                    kind, *suppression_tier_for(noise))
            else:
                self._noise_suppressor.set_tier(
                    kind, suppression_tier_for(noise)[1])

    def _discover_contextual_noise(self):
        """Promote (signal_type, context) pairs as contextual noise.

        When a type has mixed importance overall (can't be promoted),
        check if specific contexts within it are pure noise. Discovery
        iterates all configured context keys; each pure (type, value)
        pair is added to the suppressor whose context key matches the
        signal attribute that produced it.
        """
        _CTX_MIN_SAMPLES = _PROMOTION_MIN_SAMPLES
        _CTX_MAX_IMPORTANT = 0

        # Classification workers update these maps concurrently.  Iterate over
        # a snapshot so bounded-map pruning cannot invalidate the iterator.
        with self._context_lock:
            context_noise = list(self._llm_context_noise.items())
            context_important = dict(self._llm_context_important)

        # Map from context value to the suppressor that handles it.
        # Each suppressor checks one signal attribute; we try each key
        # to find which one this context value belongs to.
        suppressor_by_key = {s._context_key: s for s in self._contextual_suppressors}

        for ctx_key, noise_count in context_noise:
            sig_type, ctx_value = ctx_key.split(":", 1)
            if not ctx_value:
                continue
            if sig_type in self._activated_types:
                continue
            if ctx_value in self._activated_contexts.get(sig_type, set()):
                continue

            record = self._qualified_record('context:' + ctx_key, self._context_binding(ctx_key))
            if record is None:
                continue
            noise_count, important = record['noise'], record['important']
            total = noise_count + important
            if total < _CTX_MIN_SAMPLES:
                continue
            important_rate = important / total
            if important > _CTX_MAX_IMPORTANT:
                continue
            if self._human_gate:
                # Contextual activation does not yet have a separately scoped
                # approval object. A configured human gate therefore keeps it
                # inactive rather than silently bypassing approval.
                continue

            # Find which suppressor handles this context value: try each
            # registered context key and check if the value matches the
            # signal attribute for that key. Default to the primary.
            target_suppressor = self._contextual_suppressor
            for s in self._contextual_suppressors:
                # The context value came from this suppressor's key if it
                # differs from the namespace (the default) or if this is
                # the only suppressor. For multi-key, the identity format
                # from the lifecycle is always "{type}:{value}" — we need
                # to check which key produced this value.
                if s._context_key == "namespace" and ctx_value != "":
                    target_suppressor = s
                    break
                # For non-namespace keys, we can't distinguish from the
                # identity alone; use the first suppressor that isn't
                # already handling this type.
                if s._context_key != "namespace":
                    target_suppressor = s
                    break

            identity = f"{sig_type}:{ctx_value}"
            agent_name = (
                "contextual_noise_"
                + hashlib.sha256(identity.encode("utf-8")).hexdigest()[:12]
            )
            metrics = self._agent_metrics.get(agent_name)
            if metrics is None:
                metrics = AgentMetrics(
                    name=agent_name,
                    config={
                        "signal_type": sig_type,
                        "pattern_type": "contextual_noise",
                        "context_key": self._contextual_suppressor._context_key,
                        "context_value": ctx_value,
                    },
                )
                self._agent_metrics[agent_name] = metrics
                self._agent_rules[agent_name] = RuleAgent({'name': agent_name, 'signal_types': [sig_type]})
            metrics.samples_tested = total
            metrics.accuracy = noise_count / total
            metrics.false_positive_rate = important_rate
            metrics.false_negative_rate = important_rate
            metrics.false_negative_count = important
            metrics.coverage = 1.0
            metrics.rubric_status = "green"
            while metrics.tier in {"draft", "candidate"}:
                previous = metrics.tier
                self.promotion.check_promotion(metrics)
                if metrics.tier == previous:
                    break
            if metrics.tier != "nano":
                continue

            with self._contexts_lock:
                target_suppressor.add_noise_context(sig_type, ctx_value)
                self._activated_contexts[sig_type].add(ctx_value)
            self._context_activation_timestamps[identity] = datetime.now(
                timezone.utc
            ).isoformat()
            self._record_governance({
                "timestamp": datetime.now(timezone.utc).isoformat(),
                "event": "contextual_activated",
                "agent": f"ctx_{sig_type}_{ctx_value}",
                "tier": "nano",
                "status": "validated",
                "samples": total,
                "important": important,
                "important_rate": round(important_rate, 4),
                "context_key": target_suppressor._context_key,
                "context_value": ctx_value,
            })
            log.info("CONTEXTUAL ACTIVATION: %s in %s=%s (%d samples, %.1f%% important)",
                     sig_type, target_suppressor._context_key,
                     ctx_value, total, important_rate * 100)

    def _check_activation_ttl(self):
        """Suspend agents whose activation has expired."""
        with self._lifecycle_lock:
            return self._check_activation_ttl_locked()

    def _check_activation_ttl_locked(self):
        if self._state_file and not self._state_healthy:
            self._fence_learning('unhealthy state must not suppress adaptively')
            return
        for kind in list(self._activated_types):
            if not self._restored_authority_valid(kind, self._activated_patterns.get(kind)):
                self._deactivate_agent(kind)
                for name, metrics in self._agent_metrics.items():
                    if metrics.config.get('signal_type') == kind:
                        metrics.last_batch_fn_count = 0
                        self.promotion.demote(metrics, reason='activation evidence, configuration or TTL no longer valid')
                        self.promotion.reactivate(metrics)
                        self._qualification_evidence.pop('agent:' + name, None)
                self._llm_noise_counts[kind] = 0
                self._llm_important_counts[kind] = 0
        for kind, contexts in list(self._activated_contexts.items()):
            for context in list(contexts):
                identity = f'{kind}:{context}'
                record = self._qualified_record('context:' + identity, self._context_binding(identity))
                if (record is None or record['noise'] < 200 or record['important'] != 0
                        or not valid_time(self._context_activation_timestamps.get(identity), self._activation_ttl_hours)):
                    contexts.discard(context)
                    for s in self._contextual_suppressors: s.remove_noise_context(kind, context)
                    self._context_activation_timestamps.pop(identity, None)
                    self._qualification_evidence.pop('context:' + identity, None)
                    self._llm_context_noise[identity] = 0
                    self._llm_context_important[identity] = 0
                    for metrics in self._agent_metrics.values():
                        if (metrics.config.get('pattern_type') == 'contextual_noise'
                                and metrics.config.get('signal_type') == kind
                                and metrics.config.get('context_value') == context):
                            metrics.last_batch_fn_count = 0
                            self.promotion.demote(metrics, reason='context evidence, configuration or TTL no longer valid')
                            self.promotion.reactivate(metrics)
        if (
            not self._activation_timestamps
            and not self._context_activation_timestamps
        ) or self._activation_ttl_hours <= 0:
            return

        now = datetime.now(timezone.utc)
        expired = {}
        for sig_type, ts_str in list(self._activation_timestamps.items()):
            try:
                activated_at = datetime.fromisoformat(
                    ts_str.replace("Z", "+00:00")
                )
                if activated_at.tzinfo is None:
                    raise ValueError("activation timestamp lacks timezone")
                age_hours = (now - activated_at).total_seconds() / 3600
                if age_hours < 0 or age_hours >= self._activation_ttl_hours:
                    expired[sig_type] = "ttl_expired"
            except (AttributeError, ValueError, TypeError):
                expired[sig_type] = "invalid_activation_timestamp"

        for sig_type, expiry_reason in expired.items():
            for name, metrics in self._agent_metrics.items():
                if (
                    metrics.config.get("signal_type") == sig_type
                    and metrics.config.get("pattern_type")
                    in {"repeat_flood", "dominant_type"}
                    and metrics.tier in {"nano", "micro", "macro"}
                ):
                    self.promotion.demote(
                        metrics,
                        reason=(
                            f"activation TTL expired ({self._activation_ttl_hours}h)"
                            if expiry_reason == "ttl_expired"
                            else "activation timestamp was invalid"
                        ),
                    )
                    self.promotion.reactivate(metrics)
                    metrics.samples_tested = 0
                    log.warning("Agent '%s' TTL expired for %s — must re-qualify",
                                name, sig_type)
                    self._emit_meta(
                        "meta_agent_demoted", "high",
                        f"Agent '{name}' TTL expired for {sig_type}",
                        agent=name, related_type=sig_type,
                        reason=expiry_reason,
                    )
                    break
            self._deactivate_agent(sig_type)
            self._activation_timestamps.pop(sig_type, None)
            self._llm_noise_counts[sig_type] = 0
            self._llm_important_counts[sig_type] = 0
            for name, metrics in self._agent_metrics.items():
                if metrics.config.get('signal_type') == sig_type:
                    self._qualification_evidence.pop('agent:' + name, None)

        expired_contexts = {}
        for identity, ts_str in list(self._context_activation_timestamps.items()):
            try:
                activated_at = datetime.fromisoformat(
                    ts_str.replace("Z", "+00:00")
                )
                if activated_at.tzinfo is None:
                    raise ValueError("activation timestamp lacks timezone")
                age_hours = (now - activated_at).total_seconds() / 3600
                if age_hours < 0 or age_hours >= self._activation_ttl_hours:
                    expired_contexts[identity] = "ttl_expired"
            except (AttributeError, ValueError, TypeError):
                expired_contexts[identity] = "invalid_activation_timestamp"

        with self._contexts_lock:
            for identity, expiry_reason in expired_contexts.items():
                sig_type, ctx_value = identity.split(":", 1)
                for s in self._contextual_suppressors: s.remove_noise_context(sig_type, ctx_value)
                self._activated_contexts[sig_type].discard(ctx_value)
                self._context_activation_timestamps.pop(identity, None)
                self._llm_context_noise[identity] = 0
                self._llm_context_important[identity] = 0
                self._qualification_evidence.pop('context:' + identity, None)
                for metrics in self._agent_metrics.values():
                    if (
                        metrics.config.get("pattern_type") == "contextual_noise"
                        and metrics.config.get("signal_type") == sig_type
                        and metrics.config.get("context_value") == ctx_value
                        and metrics.tier in {"nano", "micro", "macro"}
                    ):
                        self.promotion.demote(
                            metrics,
                            reason=(
                                f"context activation TTL expired ({self._activation_ttl_hours}h)"
                                if expiry_reason == "ttl_expired"
                                else "context activation timestamp was invalid"
                            ),
                        )
                        self.promotion.reactivate(metrics)
                        break
                self._emit_meta(
                    "meta_agent_demoted", "high",
                    f"Contextual agent expired for {sig_type}",
                    related_type=sig_type, reason=expiry_reason,
                )

    def _classify_one(self, sig, client):
        with self._lifecycle_lock:
            sig['_qualification_bindings'] = self._qualification_bindings(sig)
        return self.classifier.classify(sig, client)

    def _classify_entry(self, sig, client):
        """Classify one queue entry: value-rule labels are authoritative;
        everything else goes through the semantic admission budget."""
        rule = sig.get("_value_rule")
        # A normalized severity alone cannot authenticate a restored rule label.
        if not severity_input_is_valid(sig.get("severity"), sig.get("severity_input_valid", rule is None)):
            from .classifier import ClassificationResult
            return ClassificationResult(label="needs_attention", backend="input_validation",
                                        status="error", error_code="invalid_severity",
                                        error="raw severity is invalid or unverified")
        if rule is not None:
            return _value_rule_classification(rule)
        return self._classify_one_limited(sig, client)

    def _classify_one_limited(self, sig, client):
        """Classify within the bridge-wide semantic admission budget."""
        with self._llm_slots:
            with self._llm_inflight_lock:
                self._llm_inflight += 1
                self._llm_peak_inflight = max(
                    self._llm_peak_inflight, self._llm_inflight,
                )
            try:
                return self._classify_one(sig, client)
            finally:
                with self._llm_inflight_lock:
                    self._llm_inflight -= 1

    def _build_evidence_bundle(self, sig: dict) -> dict:
        bundle = {"signal": sig, "related_memories": [], "causal_chain": [], "entity_context": []}
        if not self.memory_archive:
            return bundle
        try:
            from .cascade.recall import RecallEngine
            from .cascade.protocol import Signal
            query_signal = Signal(
                signal_type=sig.get("signal_type", ""),
                severity=sig.get("severity", "info"),
                severity_input_valid=sig.get("severity_input_valid", False) is True,
                source="", namespace=sig.get("namespace", ""),
                content=sig.get("content", {}), labels={},
            )
            engine = RecallEngine()
            results = engine.recall(query_signal, archive=self.memory_archive, top_k=5, reinforce=False)
            bundle["related_memories"] = [
                {"signal_type": r.memory.signal.signal_type,
                 "strength": round(r.memory.strength, 3),
                 "message": r.memory.signal.content.get("message", "")[:150],
                 "score": round(r.score, 3)}
                for r in results
            ]
        except Exception as e:
            log.debug("Evidence bundle recall failed: %s", str(e)[:60])
        return bundle

    def _escalate_to_gpu(self, sig: dict, classification: str, client):
        if not self._gpu_url:
            return None
        try:
            bundle = self._build_evidence_bundle(sig)
            memories_text = "\n".join(
                f"- [{m['signal_type']}] (str={m['strength']}) {m['message']}"
                for m in bundle.get("related_memories", [])
            ) or "No related memories found."

            prompt = (
                f"Analyze this infrastructure signal with full context.\n\n"
                f"Signal: {sig['signal_type']} {sig['severity']}\n"
                f"Message: {sig.get('content', {}).get('message', '')}\n"
                f"Namespace: {sig.get('namespace', '')}\n"
                f"CPU classification: {classification}\n\n"
                f"Related memories (what the platform remembers):\n{memories_text}\n\n"
                f"Respond in JSON:\n"
                f'{{"root_cause": "...", "impact": "...", '
                f'"remediation": ["step1", "step2"], "confidence": 0.0-1.0}}'
            )

            t0 = time.monotonic()
            raw = llm_complete(
                client, self._gpu_url, self._gpu_key, self._gpu_model,
                [{"role": "system", "content": "You are an infrastructure analyst. Analyze signals and provide structured root cause analysis in JSON."},
                 {"role": "user", "content": prompt}],
                max_tokens=500,
            )
            ms = (time.monotonic() - t0) * 1000

            try:
                analysis = json.loads(raw)
            except json.JSONDecodeError:
                analysis = {"raw_response": raw}

            analysis["model"] = self._gpu_model
            analysis["latency_ms"] = round(ms)
            analysis["signal_type"] = sig["signal_type"]
            analysis["severity"] = sig.get("severity", "")
            analysis["namespace"] = sig.get("namespace", "")
            analysis["classification"] = classification
            analysis["timestamp"] = datetime.now(timezone.utc).isoformat()
            analysis["evidence_bundle_size"] = len(bundle.get("related_memories", []))

            self._gpu_analyses.append(analysis)
            if len(self._gpu_analyses) > 500:
                self._gpu_analyses = self._gpu_analyses[-500:]

            if self._gpu_analyses_file:
                try:
                    self._append_gpu_analysis(analysis)
                except Exception as e:
                    log.debug("GPU analysis file write failed: %s", str(e)[:60])

            log.info("GPU analysis: %s → %s (%.0fms, model=%s)",
                     sig["signal_type"], analysis.get("root_cause", "?")[:50], ms, self._gpu_model)

            return analysis
        except Exception as e:
            log.debug("GPU escalation failed: %s", str(e)[:60])
            return None

    _GPU_MAX_LINES = 10000
    _CONTEXT_MAP_MAX = 5000
    _CONTEXT_MAP_PRUNE_AT = 5500

    def _prune_context_map(self, ctx_map: dict) -> dict:
        if len(ctx_map) <= self._CONTEXT_MAP_MAX:
            return ctx_map
        sorted_keys = sorted(ctx_map, key=ctx_map.get, reverse=True)
        return {k: ctx_map[k] for k in sorted_keys[:self._CONTEXT_MAP_MAX]}

    def _increment_context_count(self, ctx_map: dict, key: str) -> None:
        """Increment and periodically prune a live classification context map."""
        with self._context_lock:
            ctx_map[key] += 1
            if len(ctx_map) > self._CONTEXT_MAP_PRUNE_AT:
                pruned = self._prune_context_map(ctx_map)
                ctx_map.clear()
                ctx_map.update(pruned)

    def _append_gpu_analysis(self, analysis: dict):
        import fcntl
        path = self._gpu_analyses_file
        with open(path, "a") as f:
            fcntl.flock(f, fcntl.LOCK_EX)
            f.write(json.dumps(analysis) + "\n")
        try:
            with open(path) as f:
                lines = f.readlines()
            if len(lines) > self._GPU_MAX_LINES:
                keep = lines[-self._GPU_MAX_LINES:]
                with open(path, "w") as f:
                    f.writelines(keep)
                log.info("GPU analyses rotated: %d → %d lines", len(lines), len(keep))
        except Exception:
            pass
            fcntl.flock(f, fcntl.LOCK_UN)

    def _observe_classification(self, sig, classification):
        """Record the inference once, including results waiting for audit capacity."""
        ans = classification.label
        ms = classification.latency_ms
        if not isinstance(ms, (int, float)) or not math.isfinite(ms) or ms < 0:
            ms = None
        model = classification.model_revision
        sev = sig.get("severity", "medium")
        if sig.get("_value_rule"):
            tier = "nano"
            self.stats.value_rule_classified += 1
        else:
            self.stats.llm_classified += 1
            tier = "macro" if sev in ("critical", "high") else "micro"
            if not classification.cache_hit:
                self._llm_calls_by_tier[tier] += 1
                if ms is not None:
                    self._llm_seconds_by_tier[tier] += ms / 1000.0

        self._llm_results.append({
            "signal_type": sig["signal_type"],
            "classification": ans,
            "latency_ms": round(ms) if ms is not None else None,
            "model": model,
            "tier": tier,
            "classifier_backend": classification.authoritative_backend,
            "cache_hit": classification.cache_hit,
            "classifier_mode": self.classifier.mode,
            "occurrence_count": len(
                sig.get("_signal_ids") or [sig.get("signal_id", "")]
            ),
            "semantic_margin": (
                classification.alternatives.get("semantic").margin
                if classification.alternatives.get("semantic") else None
            ),
        })
        if len(self._llm_results) > 1000:
            self._llm_results = self._llm_results[-1000:]

    def _store_gpu_analysis(self, sig, label, client):
        analysis = self._escalate_to_gpu(sig, label, client)
        if analysis and self.memory_archive:
            signal = Signal(
                signal_type=sig["signal_type"], severity=sig.get("severity", "info"),
                severity_input_valid=sig.get("severity_input_valid", False) is True,
                source="", namespace=sig.get("namespace", ""),
                content=sig.get("content", {}), labels={},
            )
            self.memory_archive.store(signal, classification=label, metadata={"analysis": analysis})

    def _run_llm(self, signals):
        # The spool owns eligibility. A stale worker invocation after a lost
        # local ack must not issue another inference or consume a second result.
        owned = set()
        claimed = []
        with self._lifecycle_lock, self._llm_queue_lock:
            for entry in signals:
                work_id = entry.get("_work_id")
                if work_id:
                    if (work_id in self._executing_work_ids or work_id in self._completion_pending
                            or work_id in self._completion_ack
                            or (self._durable_queue is not None and work_id not in self._durable_persisted_ids)):
                        continue
                    owned.add(work_id)
                    self._executing_work_ids.add(work_id)
                claimed.append(entry)
        remaining = {id(entry): entry for entry in claimed}

        def failed(entry, error):
            with self._llm_queue_lock:
                self._llm_accounting_failed += len(entry.get("_signal_ids") or [entry.get("signal_id")])
                self._set_entry_classification_status(entry, "failed")
                work_id = entry.get("_work_id")
                self._classifier_inflight.pop(work_id, None)
                # The row survives by contract, and by contract it is also
                # unreachable until a restart replays it. Naming it here is
                # what keeps the audit honest: without this the row reads as
                # an unexplained orphan, and the spool's ``MIN(born)`` pins
                # ``llm_oldest_queue_age_seconds`` for its whole TTL (one
                # failed entry per failure; aap 2026-12-17: 3 failures, 3
                # rows, queue age 39,517 s against 198 s of real backlog).
                if work_id:
                    self._terminal_failed_work.add(str(work_id))
            kind = entry.get("signal_type", "unknown")
            self._llm_failure_counts[kind] += 1
            log.warning("Classification failed for %s: %s", kind, str(error)[:80])

        try:
            import httpx
            from concurrent.futures import as_completed

            llm_workers = int(os.getenv("CASCADE_LLM_WORKERS", "8"))
            with httpx.Client(timeout=60) as client, ThreadPoolExecutor(max_workers=llm_workers) as pool:
                futures = {pool.submit(self._classify_entry, entry, client): entry for entry in claimed}
                for future in as_completed(futures):
                    sig = futures[future]
                    remaining.pop(id(sig))
                    try:
                        classification = future.result()
                        if not classification.ok:
                            raise ValueError(classification.error_code or classification.error)
                    except Exception as exc:
                        failed(sig, exc)
                        continue
                    try:
                        self._observe_classification(sig, classification)
                    except (TypeError, ValueError, AttributeError) as exc:
                        log.warning("Could not record classifier telemetry: %s", exc)
                    if not completion.retain(self, sig, classification):
                        # Retained or fenced. No failure receipt, ack or inference retry here.
                        continue
                    ans = classification.label
                    if self._gpu_url and not _is_noise_classification(ans):
                        try:
                            self._store_gpu_analysis(sig, ans, client)
                        except Exception as exc:
                            log.warning("Could not attach optional GPU analysis: %s", exc)


        except Exception as exc:
            log.warning("Classifier worker error: %s", exc)
            for entry in remaining.values():
                failed(entry, exc)
        finally:
            try:
                self._mark_state_dirty()
                self._save_state()
                self._flush_memory_events()
            finally:
                with self._llm_queue_lock:
                    self._executing_work_ids.difference_update(owned)
                with self._llm_lock:
                    self._llm_active_threads -= 1
            self._dispatch_llm_batches()

    def _queue_shadow_samples(self, cascade_result, cascade_signals):
        """Sample the removals this instance actually acted on for re-check.

        Shadow validation asks one question: the pipeline decided a signal was
        safe to discard, and an independent model disagrees. Every accepted
        removal makes that claim, not only a learned suppressor that has been
        granted authority -- and under the shipped `qualified_repeat_update`
        profile almost every removal is a verified repeat, which never
        populates the activation registry.

        `cascade_result.decisions` holds only decisions the pipeline accepted
        (unqualified removals are dropped before they are appended), so
        presence there is the act-on evidence. Learned suppress/drop keep the
        registry check because that registry is what grants them authority;
        dedupe needs none, because the profile's own admission gate has
        already certified the identity.
        """
        if self._shadow_sample_rate <= 0:
            return
        signal_map = {s.signal_id: s for s in cascade_signals}
        candidates = []
        for d in cascade_result.decisions:
            sig = signal_map.get(d.signal_id)
            if sig is None:
                continue
            if d.outcome.value == "dedupe":
                candidates.append(sig)
                continue
            if d.outcome.value not in ("suppress", "drop"):
                continue
            if sig.signal_type in self._activated_types:
                candidates.append(sig)
            elif sig.signal_type in self._activated_contexts:
                ctx = " ".join(str(getattr(sig, s._context_key, "")) for s in self._contextual_suppressors if getattr(sig, s._context_key, ""))
                if ctx in self._activated_contexts[sig.signal_type]:
                    candidates.append(sig)

        if not candidates:
            return

        sample_size = max(1, int(len(candidates) * self._shadow_sample_rate))
        sample = random.sample(candidates, min(sample_size, len(candidates)))
        admitted = self._shadow_admit(len(sample))
        if admitted <= 0:
            return
        sample = sample[:admitted]
        self._shadow_scheduled += len(sample)
        for sig in sample:
            self._shadow_buffer.append({
                "signal_type": sig.signal_type,
                "severity": sig.severity,
                "namespace": sig.namespace,
                "source": sig.source,
                "cluster": sig.cluster,
                "labels": dict(sig.labels or {}),
                "content": sig.content,
            })
        overflow = len(self._shadow_buffer) - self._shadow_max_buffer
        if overflow > 0:
            self._shadow_buffer_evicted += overflow
            self._shadow_buffer = self._shadow_buffer[-self._shadow_max_buffer:]

    def _shadow_admit(self, requested):
        """Take up to `requested` checks from a continuously refilled budget.

        Refilling at `max_per_minute / 60` per second and capping the balance
        at one minute's worth bounds both the long-run rate and the burst,
        without a window boundary that can be crossed while a batch is still
        in flight.
        """
        if requested <= 0 or self._shadow_max_per_minute <= 0:
            return 0
        now = time.monotonic()
        elapsed = max(0.0, now - self._shadow_refill_at)
        self._shadow_refill_at = now
        self._shadow_tokens = min(
            self._shadow_max_per_minute,
            self._shadow_tokens
            + elapsed * (self._shadow_max_per_minute / 60.0))
        take = min(requested, int(self._shadow_tokens))
        if take < requested:
            self._shadow_rate_limited += requested - take
        self._shadow_tokens -= take
        return take

    def _run_shadow_llm(self, signals):
        """Re-classify suppressed signals via independent model.

        Uses the GPU model (different from micro/macro) when available
        to break circular validation. Falls back to macro model.
        """
        self._shadow_running = True
        try:
            import httpx
            shadow_url = self._gpu_url or self._llm_url
            shadow_key = self._gpu_key or self._llm_key
            shadow_model = self._gpu_model if self._gpu_url else self._macro_model
            with httpx.Client(timeout=60) as client:
                for sig in signals:
                    text = serialize_signal(sig)
                    self._shadow_dispatched += 1
                    try:
                        ans = llm_complete(
                            client, shadow_url, shadow_key, shadow_model,
                            [{"role": "system", "content": self._system_prompt},
                             {"role": "user", "content": text}],
                        ).lower()
                        self._shadow_checks += 1

                        if not _is_noise_classification(ans):
                            self._shadow_demotions += 1
                            ns = sig.get("namespace", "")
                            self._record_governance({
                                "timestamp": datetime.now(timezone.utc).isoformat(),
                                "event": "shadow_demotion",
                                "agent": "shadow",
                                "signal_type": sig.get("signal_type", ""),
                                "namespace": ns,
                                "reason": f"shadow disagreed ({str(ans)[:40]})",
                                "shadow_checks": self._shadow_checks,
                                "shadow_demotions": self._shadow_demotions,
                            })
                            ctx_key = ""
                            activated_context = (
                                bool(self._contextual_suppressors)
                                and sig["signal_type"] in self._activated_contexts
                                and ns in self._activated_contexts.get(
                                    sig["signal_type"], set()))

                            if activated_context:
                                ctx_key = self._contextual_suppressors[0]._context_key
                                with self._contexts_lock:
                                    for s in self._contextual_suppressors: s.remove_noise_context(sig["signal_type"], ns)
                                    self._activated_contexts[sig["signal_type"]].discard(ns)
                                identity = f"{sig['signal_type']}:{ns}"
                                self._context_activation_timestamps.pop(identity, None)
                                self._llm_context_noise[identity] = 0
                                self._llm_context_important[identity] = 0
                                for metrics in self._agent_metrics.values():
                                    if (
                                        metrics.config.get("pattern_type")
                                        == "contextual_noise"
                                        and metrics.config.get("signal_type")
                                        == sig["signal_type"]
                                        and metrics.config.get("context_value") == ns
                                        and metrics.tier in {
                                            "nano", "micro", "macro",
                                        }
                                    ):
                                        metrics.last_batch_fn_count = 1
                                        self.promotion.demote(
                                            metrics,
                                            reason="FN caught by shadow validation",
                                        )
                                        self._flush_promotion_events()
                                        break
                                log.warning(
                                    "SHADOW: contextual FN — %s in %s=%s is important "
                                    "(classified '%s'), context demoted",
                                    sig["signal_type"], ctx_key, ns, ans,
                                )
                            else:
                                self.record_feedback(
                                    sig["signal_type"],
                                    was_suppressed=True,
                                    is_important=True,
                                )
                                log.warning(
                                    "SHADOW: type-level FN — %s is important "
                                    "(classified '%s')",
                                    sig["signal_type"], ans,
                                )
                            where = f" in {ctx_key}={ns}" if ctx_key else ""
                            self._emit_meta(
                                "meta_shadow_demotion", "critical",
                                f"Shadow caught FN: {sig['signal_type']}{where} "
                                f"classified '{ans}'",
                                related_type=sig["signal_type"],
                                context_value=ns,
                                llm_classification=ans,
                            )

                    except Exception as e:
                        self._shadow_failed += 1
                        log.warning(
                            "SHADOW: LLM call failed for %s: %s",
                            sig.get("signal_type", "?"), str(e)[:120])
        except Exception as e:
            log.warning("Shadow LLM error: %s", e)
        finally:
            self._shadow_running = False

    def _submit_ledger_write(self, func, *args) -> bool:
        """Submit ledger work without allowing an unbounded thread backlog."""
        if not self._ledger_slots.acquire(blocking=False):
            self._ledger_writes_dropped += 1
            self._emit_meta(
                "meta_ledger_backpressure", "medium",
                "Ledger write dropped because the bounded executor is full",
                dropped_total=self._ledger_writes_dropped,
                max_pending=self._ledger_max_pending,
            )
            return False

        def run():
            try:
                func(*args)
            finally:
                self._ledger_slots.release()

        try:
            self._ledger_executor.submit(run)
            return True
        except RuntimeError:
            self._ledger_slots.release()
            self._ledger_writes_dropped += 1
            return False

    def _write_to_ledger(self, cascade_result, cascade_signals):
        try:
            from .integrations.ledger import write_decisions
            write_decisions(
                self._ledger_url, self._ledger_token,
                cascade_result, cascade_signals, self.domain,
            )
        except Exception as e:
            log.debug("Ledger write failed: %s", str(e)[:60])

    def _enqueue_decisions_to_ledger(self, cascade_result, cascade_signals):
        from .integrations.ledger import build_decision_entries
        for entry in build_decision_entries(
            cascade_result, cascade_signals, self.domain,
        ):
            self._enqueue_ledger_entry(entry)

    def _enqueue_ledger_entry(self, entry: dict) -> bool:
        """Persist a receipt before delivery when a spool is configured."""
        if not self._ledger_receipt_store:
            from .integrations.ledger import post_entry
            return self._submit_ledger_write(
                post_entry, self._ledger_url, self._ledger_token, entry,
            )
        rejected = self._ledger_receipt_store.enqueue([entry])
        if rejected:
            self._ledger_writes_dropped += rejected
            self._emit_meta(
                "meta_ledger_backpressure", "high",
                "Durable ledger receipt spool rejected new work at its configured bound; queued undelivered records were preserved",
                rejected=rejected,
                dropped_total=self._ledger_writes_dropped,
                pending_max=self._ledger_receipt_pending_max,
            )
        self._start_ledger_receipt_drain()
        return rejected == 0

    def _ledger_receipt_pending_count(self) -> int:
        return self._ledger_receipt_store.count() if self._ledger_receipt_store else 0

    def _start_ledger_receipt_drain(self):
        if self._closed or not self._ledger_receipt_store:
            return
        with self._ledger_receipt_lock:
            if (
                self._closed
                or self._ledger_receipt_flush_running
                or not self._ledger_receipt_pending_count()
            ):
                return
            self._ledger_receipt_flush_running = True
        try:
            self._ledger_executor.submit(self._drain_ledger_receipt_queue)
        except RuntimeError:
            with self._ledger_receipt_lock:
                self._ledger_receipt_flush_running = False

    def _schedule_ledger_receipt_retry(self):
        with self._ledger_receipt_lock:
            existing = self._ledger_receipt_retry_timer
            if (
                self._closed
                or not self._ledger_receipt_store
                or not self._ledger_receipt_pending_count()
                or (existing is not None and existing.is_alive())
            ):
                return
            delay = min(
                self._ledger_memory_retry_max,
                self._ledger_memory_retry_initial
                * (2 ** max(0, self._ledger_receipt_consecutive_failures - 1)),
            )
            timer = threading.Timer(delay, self._retry_ledger_receipts)
            timer.daemon = True
            self._ledger_receipt_retry_timer = timer
        timer.start()

    def _retry_ledger_receipts(self):
        with self._ledger_receipt_lock:
            self._ledger_receipt_retry_timer = None
        self._start_ledger_receipt_drain()

    def _drain_ledger_receipt_queue(self):
        item = None
        try:
            from .integrations.ledger import post_entry
            while True:
                with self._ledger_receipt_lock:
                    queued = self._ledger_receipt_store.peek(1)
                    if not queued:
                        self._ledger_receipt_flush_running = False
                        return
                    item = queued[0]
                if not post_entry(
                    self._ledger_url, self._ledger_token, item.payload,
                ):
                    with self._ledger_receipt_lock:
                        self._ledger_receipt_flush_running = False
                        self._ledger_receipt_failures += 1
                        self._ledger_receipt_consecutive_failures += 1
                    self._schedule_ledger_receipt_retry()
                    return
                with self._ledger_receipt_lock:
                    self._ledger_receipt_store.acknowledge([item.sequence])
                    self._ledger_receipts_written += 1
                    self._ledger_receipt_consecutive_failures = 0
                    self._ledger_receipt_last_success = datetime.now(
                        timezone.utc
                    ).isoformat()
        except Exception as e:
            from .integrations.ledger import LedgerPermanentRejection
            if isinstance(e, LedgerPermanentRejection) and item is not None:
                # The gateway will never accept this entry (e.g. oversized
                # content from a pre-chunking build). Drop it with
                # accounting instead of poisoning the spool forever.
                with self._ledger_receipt_lock:
                    self._ledger_receipt_store.acknowledge([item.sequence])
                    self._ledger_receipts_poisoned += 1
                    self._ledger_receipt_flush_running = False
                self._emit_meta(
                    "meta_ledger_receipt_poisoned", "high",
                    "Ledger gateway permanently rejected a spooled receipt; "
                    "dropped with accounting",
                    poisoned_total=self._ledger_receipts_poisoned,
                )
                self._start_ledger_receipt_drain()
                return
            log.debug("Ledger receipt delivery failed: %s", str(e)[:60])
            with self._ledger_receipt_lock:
                self._ledger_receipt_flush_running = False
                self._ledger_receipt_failures += 1
                self._ledger_receipt_consecutive_failures += 1
            self._schedule_ledger_receipt_retry()

    def _flush_promotion_events(self):
        events = self.promotion.drain_events()
        if not events:
            return
        for event in events:
            self._record_governance({
                "timestamp": event.timestamp,
                "event": event.event_type,
                "agent": event.agent_name,
                "from_tier": event.from_tier,
                "to_tier": event.to_tier,
                "reason": event.reason,
                "evidence": event.to_dict()["evidence"],
            })
            if not self._ledger_url:
                continue
            if self._ledger_receipt_store:
                from .integrations.ledger import build_promotion_entry
                self._enqueue_ledger_entry(
                    build_promotion_entry(event.to_dict(), self.domain)
                )
            else:
                self._submit_ledger_write(
                    self._write_promotion_to_ledger, event.to_dict(),
                )

    def _write_promotion_to_ledger(self, event_dict):
        try:
            from .integrations.ledger import write_promotion_event
            write_promotion_event(
                self._ledger_url, self._ledger_token,
                event_dict, self.domain,
            )
        except Exception as e:
            log.debug("Promotion ledger write failed: %s", str(e)[:60])

    def _flush_memory_events(self):
        healthy = self._stage_memory_events()
        self._start_memory_ledger_drain()
        return healthy

    def _memory_source_pending(self):
        return self.memory_archive.pending_event_count() if self.memory_archive else 0

    def _memory_source_capacity(self):
        """Event-buffer count and byte bounds, or zeros with no archive.

        The count bound alone is misleading: the byte budget engages first,
        so readiness reports both.
        """
        if not self.memory_archive:
            return {"pending": 0, "pending_max": 0, "bytes": 0, "bytes_max": 0,
                    "headroom_bytes": 0, "admission_floor_bytes": 0,
                    "binding_limit": None}
        # advisory: admit can block a report, never the reverse
        return self.memory_archive.health_snapshot()

    def _memory_handoff_occupancy(self):
        """The occupancy an accept decision is made against.

        Same tuple shape on both paths so a stall marker recorded on one is
        never compared against the other.
        """
        if self._ledger_memory_store is not None:
            return self._ledger_memory_store.capacity()
        return (len(self._ledger_memory_pending), None)

    def _memory_handoff_block(self):
        """Why a handoff attempt provably moves nothing, or ``None``.

        Two answers, neither predictive. Either the store reports that its own
        row or byte bound is exhausted -- the same two bounds
        ``_enqueue_prefix`` tests -- or a paid attempt already came back empty
        at exactly this occupancy and the retry pace has not elapsed. The
        second case is paced, not latched: the event that cannot fit lives in
        the source, not the store, so keying on occupancy alone would starve it
        forever.
        """
        if self._ledger_memory_store is not None:
            reason = self._ledger_memory_store.admission_block()
            if reason is not None:
                return reason
        elif len(self._ledger_memory_pending) >= self._ledger_memory_pending_max:
            return "rows"
        stall = self._ledger_memory_handoff_stall
        if stall is not None:
            occupancy, at = stall
            if (occupancy == self._memory_handoff_occupancy()
                    and time.monotonic() - at < self._ledger_memory_handoff_retry):
                return "unchanged"
        return None

    def _stage_memory_events(self):
        if not self.memory_archive or not self._ledger_url:
            return True
        if not self._memory_source_pending():
            # Nothing to move, so nothing to defer: the counter below must only
            # report refusals that had real work waiting behind them.
            return True
        blocked = self._memory_handoff_block()
        if blocked is not None:
            # Nothing can be removed, so nothing needs a checkpoint in front of
            # it. Marking state dirty here would also report a pending snapshot
            # forever, because the only thing that advanced was this refusal.
            self._ledger_memory_handoff_deferred += 1
            self._ledger_memory_handoff_blocked = blocked
            if not self._ledger_memory_handoff_blocked_logged:
                self._ledger_memory_handoff_blocked_logged = True
                cap = (self._ledger_memory_store.max_pending
                       if self._ledger_memory_store
                       else self._ledger_memory_pending_max)
                log.warning(
                    "Memory event handoff cannot advance (%s): %d event(s) in "
                    "a spool capped at %d, %d audit event(s) waiting; "
                    "deferring retries instead of checkpointing zero-event "
                    "transfers", blocked, self._memory_handoff_occupancy()[0],
                    cap, self._memory_source_pending(),
                )
            return True
        # Keep the same lock order as process/snapshot. Removal is licensed by a
        # snapshot that contains the removed prefix; crashes can replay it,
        # never silently lose it.
        with self._lifecycle_lock, self._ledger_memory_lock, self._llm_queue_lock, self.memory_archive._lock:
            if not self._memory_source_pending():
                return True
            try:
                # One checkpoint per covered prefix, not one per batch. Every
                # transfer moves the offset and the pending list equally, so the
                # stream position never advances past the last snapshot by
                # transferring; only a new event does. ``limit`` is capped at the
                # covered prefix for the same reason: moving beyond it would
                # leave the store's progress key ahead of any snapshot, and the
                # events appended after a crash would collide with positions
                # that key already claims (see ``_memory_handoff_covered``).
                covered = None
                if self._state_file:
                    covered = (self._memory_handoff_covered
                               - self.memory_archive._handoff_offset)
                    if covered <= 0:
                        self._mark_state_dirty()
                        if not self._save_state():
                            raise RuntimeError("memory event checkpoint failed")
                        covered = (self._memory_handoff_covered
                                   - self.memory_archive._handoff_offset)
                    if covered <= 0:
                        raise RuntimeError("memory handoff coverage did not advance")
                def accept(events):
                    if self._ledger_memory_store:
                        return self._ledger_memory_store.accept_memory_prefix(
                            events, self.memory_archive._handoff_id, self.memory_archive._handoff_offset,
                        )
                    capacity = max(0, self._ledger_memory_pending_max - len(self._ledger_memory_pending))
                    used = sum(len(json.dumps(e).encode()) for e in self._ledger_memory_pending)
                    count = 0
                    for event in events[:capacity]:
                        used += len(json.dumps(event).encode())
                        if used > self._ledger_memory_bytes_max:
                            break
                        count += 1
                    self._ledger_memory_pending.extend(events[:count])
                    return count
                limit = self._ledger_memory_batch_size
                if covered is not None:
                    limit = min(limit, covered)
                moved = self.memory_archive.transfer_events(accept, limit=limit)
                if not moved:
                    # The probe said there was room and the accept still took
                    # nothing (an event larger than the remaining byte budget,
                    # or a bound that moved underneath us). That snapshot is
                    # paid once; record the occupancy and stop paying it until
                    # the store actually changes. Nothing was removed, so no
                    # second checkpoint is owed either.
                    self._ledger_memory_handoff_deferred += 1
                    self._ledger_memory_handoff_blocked = "unchanged"
                    self._ledger_memory_handoff_stall = (
                        self._memory_handoff_occupancy(), time.monotonic())
                    self._ledger_memory_handoff_healthy = True
                    return True
                self._ledger_memory_handoff_stall = None
                self._ledger_memory_handoff_blocked = None
                self._ledger_memory_handoff_blocked_logged = False
                if self._state_file:
                    self._mark_state_dirty()
                # Settle, not strict: the prefix that just left the source is
                # still inside the snapshot above, and replaying it is
                # idempotent, so persisting the shrunken pending list is an
                # optimization. One it must not skip forever -- the changed
                # fingerprint guarantees a trailing write -- but not a second
                # serialization in the same episode.
                if self._state_file and not self._save_state(settle=True):
                    raise OSError("memory handoff checkpoint failed")
                self._ledger_memory_handoff_healthy = True
                return True
            except Exception:
                self._ledger_memory_handoff_stall = None
                self._ledger_memory_handoff_failures += 1
                self._ledger_memory_handoff_healthy = False
                self._emit_meta("meta_ledger_memory_overflow", "high",
                                "Memory event handoff failed; source retained for retry")
                return False

    def _ledger_memory_pending_count(self) -> int:
        if self._ledger_memory_store:
            return self._ledger_memory_store.count()
        return len(self._ledger_memory_pending)

    def _reported_ledger_memory_pending(self):
        """Pending memory events, counted where they actually live.

        ``_ledger_memory_pending`` is the RAM-only fallback and stays empty
        once a spool is configured, so reporting its length presents a
        saturated 100,000-row spool as an empty one -- the opposite of what
        the admission block exists to show. A spool read failure reports
        unknown (``None``); under-reporting a backlog as zero is the failure
        mode being fixed.
        """
        try:
            return self._ledger_memory_pending_count()
        except Exception:
            return None

    def _start_memory_ledger_drain(self):
        with self._ledger_memory_lock:
            if (
                self._closed
                or not self._ledger_url
                or self._ledger_memory_flush_running
                or not (self._ledger_memory_pending_count() or self._memory_source_pending())
            ):
                return
            self._ledger_memory_flush_running = True
        try:
            self._ledger_memory_executor.submit(self._drain_memory_ledger_queue)
        except RuntimeError:
            with self._ledger_memory_lock:
                self._ledger_memory_flush_running = False

    def _schedule_memory_ledger_retry(self):
        with self._ledger_memory_lock:
            existing = self._ledger_memory_retry_timer
            if (
                self._closed
                or not self._ledger_memory_store
                or not (self._ledger_memory_pending_count() or self._memory_source_pending())
                or (existing is not None and existing.is_alive())
            ):
                return
            delay = min(
                self._ledger_memory_retry_max,
                self._ledger_memory_retry_initial
                * (2 ** min(60, max(0, self._ledger_memory_consecutive_failures - 1))),
            )
            timer = threading.Timer(delay, self._retry_memory_ledger)
            timer.daemon = True
            self._ledger_memory_retry_timer = timer
        timer.start()

    def _retry_memory_ledger(self):
        with self._ledger_memory_lock:
            self._ledger_memory_retry_timer = None
        self._start_memory_ledger_drain()

    def _start_state_flush_timer(self):
        """Arm the periodic maintenance tick.

        Ingesting instances flush on their own road: every ``process()``
        refusal return, every LLM worker's ``finally`` and every promotion cycle
        calls ``_flush_memory_events()``. An instance that only receives
        federated imports reaches none of them, so it needs a clock instead of
        a signal. Re-armed from the tick itself so a failed pass cannot stop it.
        """
        if self._closed or not (self._state_file or self._ledger_url):
            return
        with self._flush_timer_lock:
            if self._flush_timer is not None:
                return
            try:
                timer = threading.Timer(self._flush_interval, self._state_flush_tick)
                timer.daemon = True
            except RuntimeError as exc:
                # An instance that cannot spawn a thread must still serve; the
                # ingest-path flushes remain, only the idle clock is lost.
                log.warning("Periodic state flush unavailable: %s", exc)
                return
            self._flush_timer = timer
        try:
            timer.start()
        except RuntimeError as exc:
            with self._flush_timer_lock:
                self._flush_timer = None
            log.warning("Periodic state flush unavailable: %s", exc)

    def _state_flush_tick(self):
        with self._flush_timer_lock:
            self._flush_timer = None
        if self._closed:
            return
        try:
            # An instance that only receives federated imports never reaches
            # process(), and process() is where a pending completion set is
            # committed. The probe used to cover that gap by draining inside
            # readiness, which made the kubelet an ingest path and put a
            # non-blocking lock acquisition in front of a serving endpoint.
            # The clock owns it instead: same call, same shed bound, on the
            # same thread that already exists for the idle flush.
            if self._completion_pending or self._completion_ack:
                try:
                    completion.resume(self, shed=True)
                except Exception as exc:
                    log.warning("Periodic completion drain failed: %s", exc)
            # Hand the buffer over first. ``_stage_memory_events`` leaves every
            # byte it removes either in a snapshot or in the store's committed
            # prefix, so a tick that hands work off does not need a second
            # serialization of the same state afterwards -- and when it deferred
            # that settlement, the fingerprint change has already armed the
            # trailing write.
            handed_off = self._ledger_url and bool(
                self._memory_source_pending()
                or self._ledger_memory_pending_count()
            )
            if self._ledger_url:
                self._flush_memory_events()
            if not handed_off and (self._saved_gen < self._state_gen
                                   or self._archive_fingerprint() != self._saved_archive_fingerprint):
                self.save_state()
        except Exception as exc:
            log.warning("Periodic state flush failed: %s", exc)
        finally:
            self._start_state_flush_timer()

    def _archive_fingerprint(self):
        """Change evidence for mutations that never advance ``_state_gen``.

        Covers forms, evictions and queued events. A consolidation pass that
        only decays strengths and evicts nothing moves none of these, which is
        why the ``/consolidate`` endpoint saves unconditionally instead of
        relying on this.
        """
        archive = self.memory_archive
        if archive is None:
            return None
        return archive.change_token()

    def flush_memory_events(self):
        """Persist and hand off after an out-of-band archive mutation.

        ``/memories/import`` and ``/consolidate`` change the archive from the
        service layer, outside ``process()``. They need both halves: a
        checkpoint, because consolidation can move state without marking it
        dirty, and a drain, because an aggregator has no ingest path to trigger
        one.
        """
        self._flush_memory_events()
        self._mark_state_dirty()
        return self._save_state()

    def _drain_memory_ledger_queue(self):
        try:
            from .integrations.ledger import write_memory_events
            while True:
                self._stage_memory_events()
                completion.resume(self)
                empty = False
                with self._ledger_memory_lock:
                    if not self._ledger_memory_pending_count():
                        self._ledger_memory_flush_running = False
                        empty = True
                    elif self._ledger_memory_store:
                        queued = self._ledger_memory_store.memory_delivery_batch(
                            self._ledger_memory_batch_size
                        )
                        batch = [item.payload for item in queued]
                    else:
                        queued = []
                        if not self._ledger_memory_batch_count:
                            self._ledger_memory_batch_count = min(
                                len(self._ledger_memory_pending), self._ledger_memory_batch_size)
                        batch = self._ledger_memory_pending[:self._ledger_memory_batch_count]
                if empty:
                    self._schedule_memory_ledger_retry()
                    return
                if not self._ledger_url or not write_memory_events(
                    self._ledger_url, self._ledger_token, batch, self.domain,
                ):
                    with self._ledger_memory_lock:
                        self._ledger_memory_flush_running = False
                        self._ledger_memory_failures += 1
                        self._ledger_memory_consecutive_failures += 1
                    self._schedule_memory_ledger_retry()
                    return
                with self._ledger_memory_lock:
                    if self._ledger_memory_store:
                        deleted = self._ledger_memory_store.acknowledge(item.sequence for item in queued)
                        if deleted != len(queued):
                            raise OSError("memory ledger acknowledgment count mismatch")
                    else:
                        del self._ledger_memory_pending[:len(batch)]
                        self._ledger_memory_batch_count = 0
                    self._ledger_memory_batches_written += 1
                    self._ledger_memory_consecutive_failures = 0
                    self._ledger_memory_last_success = datetime.now(
                        timezone.utc
                    ).isoformat()
        except Exception as e:
            log.debug("Memory ledger batch failed: %s", str(e)[:60])
            with self._ledger_memory_lock:
                self._ledger_memory_flush_running = False
                self._ledger_memory_failures += 1
                self._ledger_memory_consecutive_failures += 1
            self._schedule_memory_ledger_retry()

    def _start_promotion_cycle(self):
        """Run the periodic promotion sweep off the request path."""
        with self._promotion_lock:
            if self._promotion_running or self._closed:
                return
            self._promotion_running = True
        try:
            threading.Thread(target=self._run_promotion_cycle, daemon=True).start()
        except Exception:
            with self._promotion_lock:
                self._promotion_running = False

    def _run_promotion_cycle(self):
        try:
            self._discover_and_promote()
            self._mark_state_dirty()
            self._flush_memory_events()
            self._save_state(settle=True)
            if (self._ledger_url and not self._verdict_poll_timer_started
                    and not self._verdict_poll_running):
                threading.Thread(
                    target=self._poll_gcl_verdicts, daemon=True,
                ).start()
        except Exception as exc:
            log.warning("Promotion cycle failed: %s", str(exc)[:120])
        finally:
            with self._promotion_lock:
                self._promotion_running = False

    def _deactivate_agent(self, signal_type: str):
        pattern_type = self._activated_patterns.pop(signal_type, None)
        self._activated_types.discard(signal_type)
        self._repeat_suppressor.remove_signal_type(signal_type)
        self._noise_suppressor.remove_noise_type(signal_type)
        self._activation_timestamps.pop(signal_type, None)

    def _apply_gcl_failure(self, kind, decision_ref):
        # The type may also have qualified contexts or a pending candidate.
        # Remove their evidence before record_feedback checkpoints the withdrawal,
        # so rediscovery cannot immediately re-grant authority after restart.
        for key in list(self._qualification_evidence):
            if key.startswith(f"context:{kind}:"):
                self._qualification_evidence.pop(key)
        for name, metrics in self._agent_metrics.items():
            if metrics.config.get("signal_type") == kind:
                self._qualification_evidence.pop("agent:" + name, None)
        for context in self._activated_contexts.get(kind, ()):
            for suppressor in self._contextual_suppressors:
                suppressor.remove_noise_context(kind, context)
        # The lifecycle lock excludes unrelated feedback until the consumer
        # checkpoints all page effects before publishing any receipt.
        self._defer_verdict_feedback_save = True
        try:
            self.record_feedback(kind, was_suppressed=True, is_important=True)
        finally:
            self._defer_verdict_feedback_save = False
        self.classifier.record_gcl_verdict(kind, "FAILS", decision_ref)

    def _verdict_authority_ready(self):
        from .verdict_catchup import MAX_AGE_MS

        if not self._ledger_url:
            return True
        return (self._verdict_catchup_complete
                and 0 <= int(time.time() * 1000) - self._verdict_checked_through <= MAX_AGE_MS)

    def get_verdict_receipt(self, entry_id: str):
        """Return a durable same-domain live consumption receipt, or None if absent."""
        from .verdict_catchup import _scope
        from .verdict_receipts import lookup, open_store

        with self._lifecycle_lock, open_store(self, _scope(self)) as db:
            return lookup(db, entry_id)

    def _poll_gcl_verdicts(self):
        from .verdict_catchup import poll

        if self._closed or not self._ledger_url or not self._verdict_poll_lock.acquire(blocking=False):
            return False
        try:
            return poll(self)
        finally:
            self._verdict_poll_lock.release()

    def start_verdict_poll_timer(self):
        """Poll verdict catch-up on its own clock, independent of promotion.

        Catch-up used to be spawned from the promotion cycle, which the request
        path gates at ``CASCADE_PROMOTION_INTERVAL_SECONDS`` (default 300 s).
        One poll walks at most ``MAX_PAGES * page_size`` rows, so a page budget
        tied to that cadence capped consumption at 10,000 rows / 300 s, about
        33 rows/s. Measured on aap, the ledger emitted ~60 verdicts/s, so each
        cycle fell ~8,000 rows further behind and any backlog wider than about
        11 min could never certify inside the 20 min freshness gate. Running
        catch-up on a short fixed interval removes that coupling; the page
        budget (raised to 128 pages) lets one poll clear a full seed window.
        """
        if not self._ledger_url or self._verdict_poll_timer_started:
            return False
        try:
            interval = float(
                os.getenv("CASCADE_VERDICT_POLL_INTERVAL_SECONDS", "30"))
        except ValueError:
            interval = 30.0
        interval = max(1.0, interval)
        self._verdict_poll_timer_started = True

        def _tick():
            while not self._verdict_poll_stop.wait(interval):
                if self._closed:
                    return
                try:
                    self._poll_gcl_verdicts()
                except Exception as exc:
                    log.debug("Verdict poll failed: %s", str(exc)[:80])

        try:
            threading.Thread(
                target=_tick, daemon=True, name="verdict-catchup",
            ).start()
        except Exception:
            self._verdict_poll_timer_started = False
            log.warning("Could not start verdict catch-up timer")
            return False
        return True

    def start_memory_decay_timer(self):
        """Retire spent memories on a clock, so capacity is a real bound.

        Nothing scheduled decay before this: ``decay_all_typed`` was called
        only by tests, and consolidation only by ``POST /consolidate``. Since
        consolidation's boost is capped at 1.0 and capacity eviction is
        strength-ordered, that made a saturated archive permanently inedible:
        measured on cascade-aap (2026-12-10), 95.6 % of memories sat at 1.000
        and untouched for over a day while the only evictable population was
        the fresh 0.1 layer, so a new memory lived 0.118 s -- far shorter than
        any recurrence interval, which is why 99 % of classifications
        completed after their target was already gone.

        Each pass decays by the time that actually elapsed since the previous
        pass, so a restart never applies its downtime as decay. The first
        tick only seeds that clock, which is why the first pass lands one
        interval later. The first passes against an archive that saturated
        before decay existed retire at most ``max_evictions`` memories each,
        spreading that cleanup over minutes.

        Disable with ``CASCADE_MEMORY_DECAY_INTERVAL_SECONDS=0``. Returns
        False when disabled, when the archive is disabled, or when the timer
        is already running.
        """
        if self.memory_archive is None or self._memory_decay_timer_started:
            return False
        try:
            interval = float(
                os.getenv("CASCADE_MEMORY_DECAY_INTERVAL_SECONDS", "60"))
        except ValueError:
            interval = 60.0
        if interval <= 0.0:
            return False
        interval = max(5.0, interval)
        # One pass must not be able to retire the archive because the process
        # was stalled: elapsed time is capped at ten intervals (never below a
        # minute), and the next pass measures again rather than catching up.
        max_elapsed = max(interval * 10.0, 60.0)
        self._memory_decay_timer_started = True

        def _tick():
            previous = None
            while not self._memory_decay_stop.wait(interval):
                if self._closed:
                    return
                current = time.monotonic()
                if previous is None:
                    previous = current
                    continue
                elapsed = min(current - previous, max_elapsed)
                previous = current
                if elapsed <= 0.0:
                    continue
                self.run_memory_decay_pass(elapsed)

        try:
            threading.Thread(
                target=_tick, daemon=True, name="memory-decay",
            ).start()
        except Exception:
            self._memory_decay_timer_started = False
            log.warning("Could not start memory decay timer")
            return False
        return True

    def flush_queue_drop_receipt(self) -> bool:
        """Emit one receipt for the critical/high work dropped since the last.

        Returns True only when a receipt was delivered. An empty window is not
        a failure and an unset ledger means nothing to deliver, so neither
        counts against the caller. Never raises: a report about lost work must
        not be able to interrupt dispatch.
        """
        if not self._ledger_url:
            return False
        with self._llm_queue_lock:
            window = self._queue_drop_window
            if not int(window["members"]):
                return False
            started = window["started"]
            receipt = {
                "reason": window["reason"] or "dead_predispatch",
                "window_seconds": (
                    time.monotonic() - started) if started is not None else 0.0,
                "dropped_entries": int(window["entries"]),
                "dropped_members": int(window["members"]),
                "dropped_by_severity": dict(window["by_severity"]),
                # The instance's own total, so a reader can place this window
                # inside the run instead of dividing across restarts.
                "cumulative_members": self._llm_dropped_dead_target_predispatch,
            }
            self._queue_drop_window = {
                "entries": 0, "members": 0, "by_severity": {}, "started": None,
                "reason": "",
            }
        delivered = False
        try:
            from .integrations.ledger import build_queue_drop_entry, post_entry
            entry = build_queue_drop_entry(receipt, self.domain)
            delivered = post_entry(self._ledger_url, self._ledger_token, entry)
        except Exception as exc:  # noqa: BLE001 - receipts never fail dispatch
            self._queue_drop_receipt_last_error = str(exc)[:120]
            log.debug("Queue drop receipt failed: %s", self._queue_drop_receipt_last_error)
        if not delivered:
            # Put the window back rather than dropping it: the counts are a
            # fixed set of keys, so retrying cannot grow this, and a receipt
            # for lost work that vanishes when delivery fails is exactly the
            # blind spot this channel exists to close. `pending_members`
            # climbing while `sent` stays flat is the loud failure.
            try:
                with self._llm_queue_lock:
                    window = self._queue_drop_window
                    if window["started"] is None:
                        window["started"] = time.monotonic() - float(
                            receipt["window_seconds"])
                        window["reason"] = receipt["reason"]
                    window["entries"] = int(window["entries"]) + int(
                        receipt["dropped_entries"])
                    window["members"] = int(window["members"]) + int(
                        receipt["dropped_members"])
                    restored = window["by_severity"]
                    for severity, count in receipt["dropped_by_severity"].items():
                        restored[severity] = restored.get(severity, 0) + count
            except Exception as exc:  # noqa: BLE001 - the counter still records
                # The window is already cleared, so this is the one path where
                # counts can be lost. `failed` says so, and the warning names
                # it; the alternative was letting the exception end the timer.
                self._queue_drop_receipt_last_error = (
                    f"restore failed: {str(exc)[:100]}")
                log.warning(
                    "Queue drop receipt restore failed; window lost: %s",
                    str(exc)[:80])
        with self._queue_drop_receipt_lock:
            if delivered:
                self._queue_drop_receipt_sent += 1
                self._queue_drop_receipt_last_at = datetime.now(
                    timezone.utc).isoformat()
            else:
                self._queue_drop_receipt_failed += 1
        return delivered

    def _queue_drop_receipt_interval(self) -> float:
        """Seconds between receipts, never shorter than the rate ceiling.

        The environment may only lengthen the interval: a shorter one would
        raise a cap that exists to keep a loss channel from becoming traffic.
        """
        minimum = self.QUEUE_DROP_RECEIPT_MIN_INTERVAL_SECONDS
        try:
            interval = float(os.getenv(
                "CASCADE_QUEUE_DROP_RECEIPT_INTERVAL_SECONDS", str(minimum)))
        except ValueError:
            interval = minimum
        return max(minimum, interval)

    def start_queue_drop_receipt_timer(self) -> bool:
        """Report discarded critical/high work on a bounded clock.

        One receipt per 18 s is 200 an hour; see
        ``_queue_drop_receipt_interval`` for why the ceiling holds.

        The counters this drives are per-process. A rising
        ``queue_drop_receipts_failed`` is this process failing to report loss;
        a value that drops to zero is a restart, not a recovery.

        Returns False when no ledger is configured or the timer is running.
        """
        if not self._ledger_url or self._queue_drop_timer_started:
            return False
        interval = self._queue_drop_receipt_interval()
        self._queue_drop_timer_started = True

        def _tick():
            while not self._queue_drop_stop.wait(interval):
                if self._closed:
                    return
                try:
                    self.flush_queue_drop_receipt()
                except Exception as exc:  # noqa: BLE001 - timer must survive
                    log.debug("Queue drop receipt tick failed: %s", str(exc)[:80])

        try:
            threading.Thread(
                target=_tick, daemon=True, name="queue-drop-receipt",
            ).start()
        except Exception:
            self._queue_drop_timer_started = False
            log.warning("Could not start queue drop receipt timer")
            return False
        return True

    def run_memory_decay_pass(self, elapsed_seconds: float) -> dict:
        """Run one decay pass and record that the archive moved.

        Separate from the timer so the pass can be exercised on demand, with
        the elapsed time it is given rather than a wall clock of its own.

        Only a retirement marks the state dirty. Lowered strengths are not
        worth a full snapshot per pass: the next pass decays from whatever
        strength it finds, so a restart that restores a slightly stale
        strength is corrected by the following interval instead of replaying
        the downtime, which the archive never measured.
        """
        if self.memory_archive is None:
            return {}
        result = self.memory_archive.expire_stale(
            max(0.0, float(elapsed_seconds)) / 3600.0)
        if result.get("evicted"):
            # Retirements move state that no ingest path marks dirty, and the
            # audit events they queued need the periodic handoff to see them.
            self._mark_state_dirty()
        return result

    def _sweep_stale_snapshot_temps(self,
                                   max_age_seconds: float = 3600.0) -> int:
        """Remove temp snapshots left behind by a killed process.

        ``atomic_snapshot`` unlinks its temporary file in a ``finally`` block,
        which never runs when the kernel kills the process (exit 137, a liveness
        failure after a slow write). Each kill leaked one full-size snapshot. One
        instance accumulated 30 of them at 766 MB on a 2 Gi volume, which then
        slowed every write to the point that requests could not finish.

        Only files older than ``max_age_seconds`` are removed so a concurrent
        writer's in-progress snapshot is never touched.
        """
        if not self._state_file:
            return 0
        directory = os.path.dirname(os.path.abspath(self._state_file))
        cutoff = time.time() - max_age_seconds
        removed = 0
        try:
            names = os.listdir(directory)
        except OSError:
            return 0
        for name in names:
            if not name.startswith(".cascade-state-"):
                continue
            path = os.path.join(directory, name)
            try:
                if os.path.getmtime(path) < cutoff:
                    os.unlink(path)
                    removed += 1
            except OSError:
                continue
        if removed:
            log.warning("Removed %d stale snapshot temp file(s) from %s",
                        removed, directory)
        return removed

    def _record_governance(self, entry: dict) -> None:
        """Append a governance event to the in-memory log and the durable trail."""
        self._promotion_log.append(entry)
        if not self._governance_log_path:
            return
        try:
            with self._governance_log_lock:
                with open(self._governance_log_path, "a", encoding="utf-8") as stream:
                    stream.write(json.dumps(entry, sort_keys=True,
                                            separators=(",", ":")) + "\n")
                if os.path.getsize(self._governance_log_path) > self._governance_log_max_bytes:
                    os.replace(self._governance_log_path,
                               self._governance_log_path + ".1")
        except OSError:
            return

    def _mark_state_dirty(self):
        """Record that in-memory state advanced and must reach the snapshot."""
        self._state_gen += 1
        return self._state_gen

    def _save_state(self, *, settle=False):
        """Write a snapshot.

        ``settle`` lets high-frequency callers share a concurrent write: when a
        snapshot that started after their change completed, their bytes are
        already durable and no second serialization is needed. Callers whose
        control flow depends on *attempting* a write (fault handling, fencing,
        recovery) keep the default strict behaviour.

        A ``settle`` caller inside ``CASCADE_STATE_SAVE_MIN_INTERVAL_SECONDS``
        of the last completed write is coalesced into a trailing write instead.
        It returns True because the bytes *will* be written, not because they
        are on disk yet. A crash inside the window replays the durable spool:
        work can be redone (duplicate classification), never lost. Measured
        2026-12-09: one snapshot is 45.4 MB of JSON / 12.2 MB gzipped, worth
        ~0.5 s of JSON and ~2.3 s of gzip, and the spool-draining instance
        wrote it 10 times in 20 s while /health starved behind it.
        """
        if not self._state_file:
            return True
        with self._lifecycle_lock, self._snapshot_lock:
            if self._classifier_recovery_error:
                return False
            target = self._state_gen
            if (settle and target and self._saved_gen >= target
                    and self._saved_archive_fingerprint
                    == self._archive_fingerprint()
                    and self._acked_durable >= self._completion_ack):
                # All three halves must agree. A generation that was already
                # covered by a completed snapshot is not the only way a
                # settle write can be redundant: an archive mutation that
                # never advanced the generation (a form, an eviction, a
                # queued audit event) is exactly what
                # ``_state_save_pending`` reports, and returning True here
                # without a write would report those bytes as landed.
                #
                # The ack set is the third half: a marker added after the last
                # snapshot is not covered by it, and reporting success here
                # would let ``acknowledge`` delete a spool row whose decision
                # no snapshot contains.
                return True
            if settle and self._defer_state_save():
                return True
            # ``_save_state_locked`` serializes this set under the same lock, so
            # this is exactly what the snapshot will contain. On success it is
            # also exactly what ``acknowledge`` may now delete.
            durable_ack = frozenset(self._completion_ack)
            saved = self._save_state_locked()
            if saved:
                self._last_state_save = time.monotonic()
                self._saved_gen = max(self._saved_gen, target)
                self._saved_archive_fingerprint = self._archive_fingerprint()
                self._acked_durable = set(durable_ack)
            return saved

    def _defer_state_save(self) -> bool:
        """True when this write can ride the trailing clock instead.

        A snapshot that is already known to be failing never qualifies: the
        coalescing window exists to skip *redundant* serialization of a working
        snapshot, not to delay the discovery of a broken one. After a failed
        attempt ``_save_failures`` is non-zero and ``_save_state_locked`` does
        not restart the window, so the strict contract resumes immediately and
        the five-failure fence lands at once instead of up to 100 s later.
        """
        interval = self._state_save_min_interval
        if interval <= 0:
            return False
        if not self._state_healthy or getattr(self, "_save_failures", 0):
            return False
        if self._last_state_save is None:
            # No completed write to coalesce into. ``monotonic()`` is not
            # guaranteed to start near zero (it is 0.3 s on macOS), so a
            # zero sentinel would defer the first admission for a whole
            # window on such a host.
            return False
        elapsed = time.monotonic() - self._last_state_save
        if elapsed >= interval:
            return False
        self._state_saves_deferred += 1
        self._schedule_state_save(interval - elapsed)
        return True

    def _schedule_state_save(self, delay: float) -> None:
        """Arm the trailing write for coalesced admissions."""
        if self._closed:
            return
        with self._state_save_timer_lock:
            if self._state_save_timer is not None:
                return
            try:
                timer = threading.Timer(max(0.01, delay), self._state_save_tick)
                timer.daemon = True
            except RuntimeError as exc:
                log.warning("Coalesced state save unavailable: %s", exc)
                return
            self._state_save_timer = timer
        try:
            timer.start()
        except RuntimeError as exc:
            with self._state_save_timer_lock:
                self._state_save_timer = None
            log.warning("Coalesced state save unavailable: %s", exc)

    def _state_save_pending(self) -> bool:
        """True when in-memory state has no completed snapshot behind it."""
        return (self._saved_gen < self._state_gen
                or self._saved_archive_fingerprint != self._archive_fingerprint())

    def _state_save_tick(self) -> None:
        """Write the snapshot that an admission-path save coalesced.

        A failure here is a real one: the caller that deferred its write was
        told the bytes would land, so reporting it only as a log line would
        hide a snapshot that is not being written at all once ingress stops.
        The clock re-arms itself and keeps retrying; ``_save_state_locked``
        owns the escalation (``_save_failures``, then the five-failure fence
        that marks the snapshot unhealthy).
        """
        with self._state_save_timer_lock:
            self._state_save_timer = None
        if self._closed:
            return
        failed = False
        try:
            if self._state_save_pending():
                failed = not self._save_state()
        except Exception as exc:
            failed = True
            log.warning("Coalesced state save failed: %s", exc)
        if failed:
            log.warning(
                "Coalesced state save did not land; retrying in %ss",
                self._state_save_min_interval,
            )
            self._schedule_state_save(self._state_save_min_interval)

    def _save_state_locked(self):
        try:
            with self._verdict_lock:
                _verdict_snapshot = (
                    self._verdict_watermark,
                    list(self._verdict_seen_ids),
                    deepcopy(self._verdict_cursor),
                    self._verdict_scope,
                    self._verdict_store_id,
                )
            with self._contexts_lock:
                _contexts_snapshot = (
                    dict(self._activated_patterns),
                    {key: sorted(values)
                     for key, values in list(self._activated_contexts.items())},
                    dict(self._context_activation_timestamps),
                )
            # Serialize the archive once, then measure the handoff coverage from
            # exactly the bytes being written. Re-reading the live archive after
            # the write would race a concurrent transfer and claim coverage for
            # events this snapshot does not contain.
            archive_state = (self.memory_archive.to_dict()
                             if self.memory_archive else None)
            state = {
                "version": 5,
                "qualification_revision": REVISION,
                "classifier_identity": self._classifier_identity(),
                "qualification_evidence": {
                    key: dict(value) if isinstance(value, dict) else value
                    for key, value in list(self._qualification_evidence.items())
                },
                "classifier_work": self._classifier_work_snapshot(),
                "classification_completion": completion.snapshot(self),
                "serializer_revision": SERIALIZER_REVISION,
                "activated_agents": _contexts_snapshot[0],
                "activated_contexts": _contexts_snapshot[1],
                "context_activation_timestamps": _contexts_snapshot[2],
                "llm_noise_counts": dict(self._llm_noise_counts),
                "llm_important_counts": dict(self._llm_important_counts),
                "llm_context_noise": dict(self._prune_context_map(self._llm_context_noise)),
                "llm_context_important": dict(self._prune_context_map(self._llm_context_important)),
                "known_patterns": list(self.corpus_analyzer._known_patterns),
                "candidate_agents": [{
                    "name": metrics.name,
                    "tier": metrics.tier,
                    "config": metrics.config,
                    "human_approved": metrics.human_approved,
                    "human_approved_by": metrics.human_approved_by,
                    "human_approved_at": metrics.human_approved_at,
                    "deactivated": metrics.deactivated,
                    "rule": {
                        "name": rule.name,
                        "signal_types": rule.signal_types,
                        "condition": rule.condition,
                        "classification": rule.classification,
                    },
                } for name, metrics in self._agent_metrics.items()
                  if (rule := self._agent_rules.get(name)) is not None],
                "verdict_watermark": _verdict_snapshot[0],
                "verdict_seen_ids": _verdict_snapshot[1],
                "verdict_cursor": _verdict_snapshot[2],
                "verdict_scope": _verdict_snapshot[3],
                "verdict_store_id": _verdict_snapshot[4],
                "gcl_builtin_fails": self._gcl_builtin_fails,
                "llm_dropped": self._llm_dropped,
                "llm_dropped_by_severity": dict(self._llm_dropped_by_severity),
                "llm_shed_target_expired": self._llm_shed_target_expired,
                "llm_shed_target_expired_by_severity": dict(
                    self._llm_shed_target_expired_by_severity),
                "llm_dropped_dead_target_predispatch": (
                    self._llm_dropped_dead_target_predispatch),
                "llm_payloads_truncated": self._llm_payloads_truncated,
                "llm_priority_dropped": self._llm_priority_dropped,
                "ledger_writes_dropped": self._ledger_writes_dropped,
                "ledger_receipt_failures": self._ledger_receipt_failures,
                "ledger_receipts_written": self._ledger_receipts_written,
                "ledger_receipts_poisoned": self._ledger_receipts_poisoned,
                "ledger_receipt_last_success": self._ledger_receipt_last_success,
                "ledger_memory_events_dropped": self._ledger_memory_events_dropped,
                "ledger_memory_batches_written": self._ledger_memory_batches_written,
                "ledger_memory_failures": self._ledger_memory_failures,
                "ledger_memory_last_success": self._ledger_memory_last_success,
                "activation_timestamps": dict(self._activation_timestamps),
                "stats_snapshot": {
                    "signals_processed": self.stats.signals_processed,
                    "llm_classified": self.stats.llm_classified,
                },
                "memory_archive": archive_state,
            }
            if self._state_compression == "none":
                atomic_snapshot(self._state_file, state)
            else:
                atomic_snapshot(self._state_file, state,
                                compression=self._state_compression)
            self._state_healthy = True
            self._save_failures = 0
            # Only now, with the bytes committed, may the handoff treat them as
            # covered. A failed write leaves the previous mark in place, so the
            # next transfer still pays a checkpoint for its prefix.
            self._memory_handoff_covered = (
                archive_state["handoff_offset"] + len(archive_state["pending_events"])
                if archive_state is not None else 0)
            return True
        except SnapshotRefused:
            # Not a serialization race, so it must not advance the fence
            # counter: the spool owns a row this snapshot would stop naming.
            # The previous snapshot still names it, and restore already books
            # a named row the spool lacks as ``dropped``, so withholding the
            # write keeps the accounting explicit instead of laundering the
            # row into a fresh admission.
            log.error("State snapshot withheld: work spool is not reconcilable")
            return False
        except Exception as e:
            # A transient serialization race (e.g. a dict mutated during
            # iteration) must not wipe the entire learning state. Retry on
            # the next save; only fence after repeated failures.
            self._save_failures = getattr(self, '_save_failures', 0) + 1
            if self._save_failures >= 5:
                self._fence_learning('repeated snapshot write failures', state=True)
                log.warning("Failed to save state %d times, fencing: %s",
                            self._save_failures, e)
            else:
                log.warning("Transient state save failure (%d/5): %s",
                            self._save_failures, e)
            return False

    def _restore_state(self):
        if not self._state_file or not os.path.exists(self._state_file):
            # No snapshot to reconcile against: spooled work counts as fresh
            # admissions for this process (production replay semantics).
            if self._durable_queue is not None:
                self._complete_durable_restore()
            return
        try:
            state = read_snapshot(self._state_file)
            uncertain_completion = bool(state.get("classification_completion", {}).get("pending"))
            completion.restore(self, state)
            self._restore_classifier_work(state.get('classifier_work'))
            restored_work = state.get('classifier_work') or {}
            uncertain_validation = (
                any(entry.get('phase') == 'inflight'
                    for entry in restored_work.get('outstanding', []))
                # Spool-owned inflight rows are not in ``outstanding``; they
                # carry only a count, so the phase is recorded separately. A
                # restore that missed them would trust qualification evidence
                # produced by work that is about to be replayed.
                or bool(restored_work.get('spooled_inflight'))
            )
            evidence = state if state.get("serializer_revision") == SERIALIZER_REVISION else {}
            if not evidence:
                log.warning("Classifier input revision changed; learned rules require fresh qualification")
            self._llm_noise_counts = defaultdict(int, evidence.get("llm_noise_counts", {}))
            self._llm_important_counts = defaultdict(
                int, evidence.get("llm_important_counts", {})
            )

            self._verdict_watermark = state.get("verdict_watermark", "")
            self._verdict_cursor = state.get("verdict_cursor")
            self._verdict_scope = state.get("verdict_scope")
            self._verdict_store_id = state.get("verdict_store_id")
            self._verdict_seen_ids = {
                str(entry_id): None
                for entry_id in state.get("verdict_seen_ids", [])[-2000:]
            }
            self._gcl_builtin_fails = state.get("gcl_builtin_fails", 0)
            self._llm_dropped = state.get("llm_dropped", 0)
            self._llm_dropped_by_severity = defaultdict(
                int, state.get("llm_dropped_by_severity", {}),
            )
            # Sub-counts of `llm_dropped`. They are census counters, not
            # per-process flow, so they resume with their parent rather than
            # restarting at zero and reading as a drop in loss after a roll.
            self._llm_shed_target_expired = state.get(
                "llm_shed_target_expired", 0,
            )
            self._llm_shed_target_expired_by_severity = defaultdict(
                int, state.get("llm_shed_target_expired_by_severity", {}),
            )
            self._llm_dropped_dead_target_predispatch = state.get(
                "llm_dropped_dead_target_predispatch", 0,
            )
            self._llm_payloads_truncated = state.get("llm_payloads_truncated", 0)
            self._llm_priority_dropped = state.get("llm_priority_dropped", 0)
            self._ledger_writes_dropped = state.get("ledger_writes_dropped", 0)
            self._ledger_receipt_failures = state.get(
                "ledger_receipt_failures", 0,
            )
            self._ledger_receipts_written = state.get(
                "ledger_receipts_written", 0,
            )
            self._ledger_receipts_poisoned = state.get(
                "ledger_receipts_poisoned", 0,
            )
            self._ledger_receipt_last_success = state.get(
                "ledger_receipt_last_success", "",
            )
            self._ledger_memory_events_dropped = state.get(
                "ledger_memory_events_dropped", 0,
            )
            self._ledger_memory_batches_written = state.get(
                "ledger_memory_batches_written", 0,
            )
            self._ledger_memory_failures = state.get(
                "ledger_memory_failures", 0,
            )
            self._ledger_memory_last_success = state.get(
                "ledger_memory_last_success", "",
            )
            self._activation_timestamps = evidence.get("activation_timestamps", {})
            bound = (not uncertain_completion and not uncertain_validation and evidence.get('version') == 5 and evidence.get('qualification_revision') == REVISION
                     and evidence.get('classifier_identity') == self._classifier_identity())
            self._qualification_evidence = evidence.get('qualification_evidence', {}) if bound else {}
            if evidence.get("version") in (2, 3, 4, 5):
                self.corpus_analyzer._known_patterns = set(evidence.get("known_patterns", []))
                for candidate in evidence.get("candidate_agents", []):
                    metrics = AgentMetrics(
                        name=candidate["name"],
                        tier=candidate.get("tier", "draft"),
                        config=candidate.get("config", {}),
                        human_approved=candidate.get('human_approved', False) if bound else False,
                        human_approved_by=candidate.get('human_approved_by') if bound else None,
                        human_approved_at=candidate.get('human_approved_at') if bound else None,
                        deactivated=candidate.get('deactivated', False),
                    )
                    self._agent_metrics[metrics.name] = metrics
                    self._agent_rules[metrics.name] = RuleAgent(candidate["rule"])

                self._activated_patterns = {
                    kind: pattern for kind, pattern in evidence.get('activated_agents', {}).items()
                    if bound and self._restored_authority_valid(kind, pattern)
                }
                self._activated_types = set(self._activated_patterns)
                for kind in set(evidence.get('activated_agents', {})) - self._activated_types:
                    self._activation_timestamps.pop(kind, None)
                    self._llm_noise_counts[kind] = 0
                    self._llm_important_counts[kind] = 0
                    for name, metrics in self._agent_metrics.items():
                        if metrics.config.get('signal_type') == kind:
                            self._qualification_evidence.pop('agent:' + name, None)
                            metrics.tier = 'draft'
                            metrics.human_approved = False
                            metrics.human_approved_by = None
                            metrics.human_approved_at = None
                for sig_type, pattern_type in self._activated_patterns.items():
                    if pattern_type == "repeat_flood":
                        self._repeat_suppressor.add_signal_type(sig_type)
                    elif pattern_type == "dominant_type":
                        self._noise_suppressor.add_noise_type(sig_type)

                self._llm_context_noise = defaultdict(int, evidence.get("llm_context_noise", {}))
                self._llm_context_important = defaultdict(int, evidence.get("llm_context_important", {}))
                for kind, contexts in evidence.get('activated_contexts', {}).items():
                    for context in contexts:
                        identity = f'{kind}:{context}'
                        timestamp = evidence.get('context_activation_timestamps', {}).get(identity)
                        record = self._qualified_record('context:' + identity, self._context_binding(identity))
                        if (bound and not self._human_gate and record and record['noise'] >= 200
                                and record['important'] == 0 and valid_time(timestamp, self._activation_ttl_hours)):
                            self._activated_contexts[kind].add(context)
                            for s in self._contextual_suppressors: s.add_noise_context(kind, context)
                            self._context_activation_timestamps[identity] = timestamp
                        else:
                            self._qualification_evidence.pop('context:' + identity, None)
                            self._llm_context_noise[identity] = 0
                            self._llm_context_important[identity] = 0
                self._validate_restored_tiers()
            else:
                # Legacy state did not preserve the suppressor kind. Revalidate it
                # instead of restoring a type with broader suppression semantics.
                self.corpus_analyzer._known_patterns = set()
                log.warning("Legacy cascade state requires safe rediscovery")
            memory_data = state.get("memory_archive")
            if memory_data and self.memory_archive is not None:
                self.memory_archive = MemoryArchive.from_dict(memory_data, audit_backpressure=True)
                # The operator's CASCADE_MEMORY_MAX raises capacity across a
                # restore: the persisted value must not pin an instance to a
                # size the operator has outgrown (observed 2026-11-12 — an
                # at-capacity archive churned fast enough to evict retained
                # classification targets before application).
                self.memory_archive._max_capacity = max(
                    self.memory_archive._max_capacity, self._memory_max)
                self.memory_archive._rejection_max = (
                    self.memory_archive._max_capacity * 2)
                # from_dict() carries accounting, not policy: reapply the
                # half-life this process was started with, or a restored
                # archive silently falls back to the class default and the
                # operator's retention target stops applying after a restart.
                self.memory_archive.set_decay_half_life(
                    self._memory_decay_half_life)
            # A restored archive inherits exactly the coverage its snapshot was
            # written with, so a restart does not immediately re-checkpoint a
            # prefix that is already on disk. It is measured from the snapshot
            # dict, not the live archive: anything queued after this point is
            # not in those bytes and must not be treated as covered.
            self._memory_handoff_covered = (
                memory_data.get("handoff_offset", 0)
                + len(memory_data.get("pending_events", []))
                if memory_data and self.memory_archive is not None else 0)

            self._promote_orphaned_noise_types()
            # Complete the spool restore before persisting interrupted-work
            # receipts: the snapshot's outstanding list must reflect that the
            # spool — not the snapshot — is the authority for recovered work.
            if self._durable_queue is not None:
                self._complete_durable_restore()
            # A persisted journal whose not-yet-applied members reference
            # memories the same snapshot does not contain is unrecoverable by
            # the snapshot's own testimony: the destination is durably gone
            # (capacity eviction between checkpoint and completion). Discard
            # those records as dropped instead of fencing the restore; live
            # application keeps the stricter uncertainty fence.
            if self._completion_pending and self.memory_archive is not None:
                for work_id in list(self._completion_pending):
                    record = self._completion_pending[work_id]
                    unapplied = record["members"][record["next_member"]:]
                    missing = [target for _, target in unapplied
                               if target and self.memory_archive.get(UUID(target)) is None]
                    if missing:
                        log.warning(
                            "Discarding retained classification %s: %d/%d unapplied "
                            "member target(s) absent from the restored archive "
                            "(evicted before completion)",
                            work_id, len(missing), len(unapplied))
                        del self._completion_pending[work_id]
                        with self._llm_queue_lock:
                            self._classifier_inflight.pop(work_id, None)
                            # ``_restore_classifier_work`` already copied this
                            # snapshot's accounting block into the live
                            # counters, so incrementing the state dict here
                            # changed nothing and the discarded members stayed
                            # counted as in flight for the life of the
                            # process. Update the counters the ledger reads.
                            self._llm_accounting_dropped += len(unapplied)
                            self._llm_accounting_dropped_in_flight += len(unapplied)
                            # The journal's testimony is that these targets
                            # are durably gone. Count them where they belong --
                            # they were dispatched, and a record retained
                            # before it carried severity reads "unknown". Only
                            # the absent targets are the eviction loss; every
                            # unapplied member still has to leave the in-flight
                            # gauge above.
                            self._note_target_eviction(
                                len(missing),
                                record.get("context", {}).get("severity"),
                                "restore")
            completion.resume(self)
            if state.get('classifier_work', {}).get('outstanding'):
                self._mark_state_dirty()
                if not self._save_state():
                    raise OSError('could not persist interrupted classifier-work receipts')

            log.info("Restored: %d activated, %d LLM counts, %d patterns",
                     len(self._activated_types), len(self._llm_noise_counts),
                     len(self.corpus_analyzer._known_patterns))
        except Exception as e:
            self._state_healthy = False
            for kind in list(self._activated_types):
                self._deactivate_agent(kind)
            for kind, contexts in self._activated_contexts.items():
                for context in list(contexts):
                    for s in self._contextual_suppressors: s.remove_noise_context(kind, context)
                contexts.clear()
            self._qualification_evidence.clear()
            # Preserve the original snapshot and spool. A partial restore cannot
            # distinguish a fresh row from an already committed classification.
            completion.fence(self, "classification state restore failed")
            log.warning("Failed to restore state: %s", e)

    def _promote_orphaned_noise_types(self):
        """Keep historical-only evidence inactive until normal re-qualification.

        Restored counts are useful discovery evidence, but they do not carry the
        complete promotion provenance, approval state, or current holdout safety
        needed to activate a suppressor.
        """
        for sig_type, noise_count in self._llm_noise_counts.items():
            if sig_type in self._activated_types:
                continue
            important = self._llm_important_counts.get(sig_type, 0)
            total = noise_count + important
            if total < _PROMOTION_MIN_SAMPLES:
                continue
            self._record_governance({
                "timestamp": datetime.now(timezone.utc).isoformat(),
                "event": "historical_evidence_restored",
                "agent": f"restored_{sig_type}",
                "tier": "draft",
                "status": "awaiting_fresh_qualification",
                "samples": total,
                "important": important,
            })
            log.info(
                "RESTORED EVIDENCE: %s remains inactive (%d noise, %d important)",
                sig_type, noise_count, important,
            )

    def close(self) -> None:
        """Stop retry timers and executors without discarding durable work."""
        if self._closed:
            return
        self._closed = True
        self.enabled = False
        # Wake the verdict timer so it does not wait out its interval.
        self._verdict_poll_stop.set()
        self._memory_decay_stop.set()
        self._queue_drop_stop.set()
        for lock, timer_name in (
            (self._ledger_receipt_lock, "_ledger_receipt_retry_timer"),
            (self._ledger_memory_lock, "_ledger_memory_retry_timer"),
            (self._flush_timer_lock, "_flush_timer"),
            (self._state_save_timer_lock, "_state_save_timer"),
            (self._completion_timer_lock, "_completion_timer"),
        ):
            with lock:
                timer = getattr(self, timer_name)
                if timer is not None:
                    timer.cancel()
                    setattr(self, timer_name, None)
        self._ledger_executor.shutdown(wait=False, cancel_futures=True)
        self._ledger_memory_executor.shutdown(wait=False, cancel_futures=True)
        if self._durable_queue is not None:
            self._durable_queue.close()

    def save_state(self):
        """Persist current bridge state after out-of-band mutations such as federation."""
        self._mark_state_dirty()
        self._save_state()

    def get_stats(self) -> Dict:
        stats = asdict(self.stats)
        measured = self._fn_evaluated > 0
        stats["fn_count"] = self._fn_count if measured else None
        stats["fn_rate"] = (
            round(self._fn_count / self._fn_evaluated * 100, 3)
            if measured else None
        )
        stats["fn_evaluated"] = self._fn_evaluated
        stats["fn_status"] = "measured" if measured else "not_measured"
        stats["fn_types"] = dict(sorted(self._fn_types.items(), key=lambda x: -x[1])[:10])
        stats["shadow_checks"] = self._shadow_checks
        stats["shadow_demotions"] = self._shadow_demotions
        stats["shadow_sample_rate"] = self._shadow_sample_rate
        # A single completed-check counter cannot distinguish "never sampled"
        # from "sampled and every call failed", which is how shadow coverage
        # sat at zero without an alarm.
        stats["shadow_scheduled"] = self._shadow_scheduled
        stats["shadow_dispatched"] = self._shadow_dispatched
        stats["shadow_failed"] = self._shadow_failed
        stats["shadow_buffer_evicted"] = self._shadow_buffer_evicted
        stats["shadow_rate_limited"] = self._shadow_rate_limited
        stats["shadow_max_per_minute"] = self._shadow_max_per_minute
        stats["activation_ttl_hours"] = self._activation_ttl_hours
        stats["gcl_builtin_fails"] = self._gcl_builtin_fails
        stats["llm_dropped"] = self._llm_dropped
        stats["llm_dropped_by_severity"] = dict(self._llm_dropped_by_severity)
        stats["llm_dropped_target_evicted"] = self._llm_dropped_target_evicted
        # One number for two losses was the blind spot: the pre-dispatch share
        # and the apply-time share move independently, and only the second one
        # is answered by keeping a target alive. Split, per severity, so the
        # retention question is priced rather than guessed. Process-scoped;
        # ``members_predispatch_lifetime`` is the restored monotonic total.
        stats["llm_target_eviction_census"] = {
            "scope": "since_process_start",
            "members_total": (
                self._llm_target_evicted_predispatch
                + self._llm_target_evicted_postdispatch
                + self._llm_target_evicted_restore_discard),
            "members_predispatch": self._llm_target_evicted_predispatch,
            "members_postdispatch": self._llm_target_evicted_postdispatch,
            "members_restore_discard": self._llm_target_evicted_restore_discard,
            "predispatch_by_severity": dict(sorted(
                self._llm_target_evicted_predispatch_by_severity.items())),
            "postdispatch_by_severity": dict(sorted(
                self._llm_target_evicted_postdispatch_by_severity.items())),
            "restore_discard_by_severity": dict(sorted(
                self._llm_target_evicted_restore_discard_by_severity.items())),
            "members_combined_counter": self._llm_dropped_target_evicted,
            "members_predispatch_lifetime": self._llm_dropped_dead_target_predispatch,
        }
        # The receipt channel reports itself: a cap that silently stops sending
        # would be the same blind spot it was built to close.
        stats["queue_drop_receipts_sent"] = self._queue_drop_receipt_sent
        stats["queue_drop_receipts_failed"] = self._queue_drop_receipt_failed
        stats["queue_drop_receipt_pending_members"] = int(
            self._queue_drop_window["members"])
        stats["queue_drop_receipt_last_at"] = self._queue_drop_receipt_last_at
        stats["queue_drop_receipt_last_error"] = self._queue_drop_receipt_last_error
        # The two admission doors. Their effect is a decision about work that
        # was never dispatched, so it is invisible in `llm_dropped` alone --
        # and a door that cannot be read cannot be held to account.
        stats["llm_shed_target_expired"] = self._llm_shed_target_expired
        stats["llm_shed_target_expired_by_severity"] = dict(
            self._llm_shed_target_expired_by_severity)
        stats["llm_dropped_dead_target_predispatch"] = (
            self._llm_dropped_dead_target_predispatch)
        # Decay is the other half of the same bound: the doors refuse work the
        # archive cannot outlive, and decay is what makes that lifetime finite.
        # Counters only -- the strength distribution needs a full scan and
        # lives in /memories/stats, while this map is scraped continuously.
        archive = self.memory_archive
        decay = archive.decay_counters() if archive else {}
        stats["memory_decay_half_life_seconds"] = decay.get(
            "decay_half_life_seconds")
        stats["memory_decay_passes"] = decay.get("decay_passes")
        stats["memory_decay_evictions_total"] = decay.get(
            "decay_evictions_total")
        stats["memory_decay_last_pass_at"] = decay.get("decay_last_pass_at")
        stats["memory_residency_seconds"] = decay.get("residency_seconds")
        stats["llm_dropped_audit_unavailable"] = self._llm_dropped_audit_unavailable
        stats["llm_buffer_bytes"] = self._llm_buffer_bytes
        stats["llm_buffer_max_bytes"] = self._llm_max_buffer_bytes
        stats["llm_priority_buffer_bytes"] = self._llm_priority_buffer_bytes
        stats["llm_priority_buffer_max_bytes"] = self._llm_priority_max_bytes
        stats["llm_priority_dropped"] = self._llm_priority_dropped
        stats["llm_payloads_truncated"] = self._llm_payloads_truncated
        stats["llm_coalesced"] = self._llm_coalesced
        stats["llm_coalesced_by_type"] = dict(
            sorted(
                self._llm_coalesced_by_type.items(),
                key=lambda item: -item[1],
            )[:20]
        )
        stats["llm_buffered_oldest_age_seconds"] = round(
            self._llm_buffered_oldest_age_seconds(), 3,
        )
        stats["llm_oldest_queue_age_seconds"] = round(
            self._llm_oldest_queue_age_seconds(), 3,
        )
        # Reported from the last ownership audit, never computed here: the
        # audit reads the spool table, and ``stats()`` is on the probe path.
        # ``None`` until an audit has run, and after one that failed, so an
        # unread spool never presents itself as a clean one.
        audit = dict(self._spool_audit) if self._spool_audit else {}
        stats["spool_rows"] = audit.get("rows")
        stats["spool_owned_rows"] = audit.get("owned_rows")
        stats["spool_unowned_rows"] = audit.get("unowned_rows")
        stats["spool_unowned_bytes"] = audit.get("unowned_bytes")
        stats["spool_unowned_oldest_age_seconds"] = audit.get(
            "unowned_oldest_age_seconds")
        stats["spool_unowned_sample"] = list(audit.get("unowned_sample") or [])
        # Terminal-failed rows are a counted outcome, not an orphan: they are
        # retained so a restart replays them, and they are named here so the
        # difference between "failed and waiting for replay" and "nobody knows
        # why this is here" survives into the metric surface.
        stats["spool_terminal_failed_rows"] = audit.get("terminal_failed_rows")
        stats["spool_terminal_failed_bytes"] = audit.get("terminal_failed_bytes")
        stats["spool_terminal_failed_oldest_age_seconds"] = audit.get(
            "terminal_failed_oldest_age_seconds")
        stats["spool_terminal_failed_sample"] = list(
            audit.get("terminal_failed_sample") or [])
        stats["spool_live_rows"] = audit.get("live_rows")
        stats["spool_live_oldest_age_seconds"] = (
            round(max(0.0, time.time() - float(audit["live_oldest_born"])), 3)
            if audit.get("live_oldest_born") is not None else None
        )
        stats["spool_audit_checked_at"] = audit.get("checked_at")
        stats["spool_audit_error"] = audit.get("error")
        stats["spool_audit_age_seconds"] = (
            round(time.monotonic() - self._spool_audit_at, 3)
            if self._spool_audit_at is not None else None
        )
        stats["llm_inflight"] = self._llm_inflight
        stats["llm_peak_inflight"] = self._llm_peak_inflight
        stats["llm_max_inflight"] = self._llm_max_inflight
        stats["llm_admission_window_fraction"] = self._llm_admission_window_fraction
        stats["llm_admission_wait_budget_seconds"] = round(
            self._llm_admission_wait_budget(), 3)
        stats["llm_normal_lane_head_age_seconds"] = round(
            self._llm_normal_lane_head_age_seconds(), 3)
        stats["classification_completion_pending"] = len(self._completion_pending)
        stats["classification_ack_pending"] = len(self._completion_ack)
        # Markers whose snapshot has not landed yet: their spool rows are
        # deliberately still present (see classification_completion.acknowledge).
        stats["classification_ack_awaiting_snapshot"] = len(
            self._completion_ack - self._acked_durable)
        stats["classification_recovery_error"] = self._classifier_recovery_error
        stats["memory_audit_source_pending"] = self._memory_source_pending()
        stats["memory_audit_handoff_healthy"] = self._ledger_memory_handoff_healthy
        stats["memory_audit_handoff_failures"] = self._ledger_memory_handoff_failures
        # Health and flow are different claims. ``healthy`` says the handoff
        # machinery works; it said True throughout a pinned-spool incident
        # because a zero-event transfer is not an error. ``blocked`` and
        # ``deferred`` say whether anything is actually moving, so a saturated
        # spool cannot read as a flowing one.
        stats["memory_audit_handoff_blocked"] = self._ledger_memory_handoff_blocked
        stats["memory_audit_handoff_deferred"] = self._ledger_memory_handoff_deferred
        stats["memory_audit_handoff_retry_seconds"] = self._ledger_memory_handoff_retry
        stats['verdict_catchup_complete'] = self._verdict_catchup_complete and self._verdict_authority_ready()
        stats['verdict_catchup_error'] = (
            'stale_coverage' if self._verdict_catchup_complete and not stats['verdict_catchup_complete']
            else self._verdict_catchup_error
        )
        stats['verdict_checked_through'] = self._verdict_checked_through
        with self._verdict_lock:
            cursor = self._verdict_cursor
            stats['verdict_watermark'] = self._verdict_watermark
            stats['verdict_next_offset'] = cursor.get('offset') if isinstance(cursor, dict) else None
            stats['verdict_window_total'] = cursor.get('total') if isinstance(cursor, dict) else None
        stats['verdict_mode'] = self._verdict_mode
        stats['state_snapshot_healthy'] = self._state_healthy
        stats['state_snapshot_pending'] = self._state_save_pending()
        stats['state_saves_deferred'] = self._state_saves_deferred
        stats['state_save_min_interval_seconds'] = self._state_save_min_interval
        stats['learning_fence_reason'] = self._learning_fence_reason
        if self._value_rule_agent is not None:
            stats['value_rule_revision'] = self._value_rule_agent.revision
            stats['value_rule_fires'] = dict(
                sorted(self._value_rule_agent.fires.items(), key=lambda x: -x[1]))
            stats['value_rule_else_classified'] = (
                self.stats.value_rule_else_classified)
        stats['classifier_work_recovery'] = (
            'sqlite_replay' if self._durable_queue is not None
            else 'terminal_receipts_on_restart' if self._state_file
            else 'memory_only'
        )
        stats['classifier_restart_terminal_receipts'] = len(self._classifier_terminal_receipts)
        stats['classifier_restart_terminal_receipts_evicted'] = self._classifier_terminal_evicted
        with self._llm_queue_lock:
            queued = sum(
                len(entry.get("_signal_ids") or [entry.get("signal_id", "")])
                for entry in self._llm_buffer + self._llm_priority_buffer
            )
            in_flight = (
                self._llm_accounting_dispatched
                - self._llm_accounting_succeeded
                - self._llm_accounting_failed
                # A dispatched member that was resolved as dropped is not in
                # flight any more. Subtracting only queued drops (which never
                # entered ``dispatched``) keeps the identity closing:
                # ``queued + dispatched + dropped_queued == enqueued``.
                - self._llm_accounting_dropped_in_flight
            )
            accounted = (
                queued + in_flight + self._llm_accounting_succeeded
                + self._llm_accounting_failed + self._llm_accounting_dropped
            )
            # The five counters below resume from the classifier-work
            # checkpoint, so they span restarts while `started_at` does not.
            # Report both horizons and name the residual: a restored lifetime
            # total compared against per-process `cascade_forwarded` once
            # looked like a 100x startup burst (10.4M admissions against one
            # processed signal, cascade-aap 2026-11-23).
            current = {
                name: getattr(self, '_llm_accounting_' + name)
                for name in ('enqueued', 'dispatched', 'succeeded', 'failed',
                             'dropped')
            }
            baseline = dict(self._llm_accounting_baseline or {})
            process = {
                name: max(0, current[name] - baseline.get(name, 0))
                for name in current
            }
            inherited_open = max(
                0,
                baseline.get('dispatched', 0) - baseline.get('succeeded', 0)
                - baseline.get('failed', 0)
                - baseline.get('dropped_in_flight', 0),
            )
            inherited_pending = max(
                0,
                baseline.get('enqueued', 0) - baseline.get('dispatched', 0)
                - baseline.get('dropped', 0),
            )
            inherited_work = (
                inherited_pending + inherited_open
                + self._llm_accounting_restored_resolutions
            )
            # Only open inherited work makes the two horizons inseparable. A
            # closed restored ledger (everything dispatched and resolved)
            # still leaves this process's flow accountable on its own.
            inherited = inherited_work > 0
            process_accounted = (
                queued + in_flight + process['succeeded']
                + process['failed'] + process['dropped']
            )
            stats["llm_signal_outcomes_since_start"] = {
                "started_at": self._llm_accounting_started_at,
                "accounting_since": (
                    self._llm_accounting_origin
                    or self._llm_accounting_started_at
                ),
                "accounting_origin_known": bool(self._llm_accounting_origin),
                "restored_from_checkpoint": bool(self._llm_accounting_restored_at),
                "restored_at": self._llm_accounting_restored_at,
                "enqueued": self._llm_accounting_enqueued,
                "queued": queued,
                "dispatched": self._llm_accounting_dispatched,
                "in_flight": in_flight,
                "classified": self._llm_accounting_succeeded,
                "failed": self._llm_accounting_failed,
                "dropped": self._llm_accounting_dropped,
                # Signed: lifetime outcomes minus lifetime admissions. Zero
                # when the restored ledger closes; otherwise it is the size
                # of the discrepancy, not merely a false `reconciled`.
                "unattributed": accounted - current['enqueued'],
                "reconciled": (
                    in_flight >= 0 and accounted == current['enqueued']
                ),
                "terminal_complete": (
                    not self._classifier_recovery_error and in_flight == 0 and queued == 0
                    and self._llm_accounting_failed == 0
                    and self._llm_accounting_dropped == 0
                    and accounted == current['enqueued']
                ),
                "process": {
                    "started_at": self._llm_accounting_started_at,
                    "enqueued": process['enqueued'],
                    "dispatched": process['dispatched'],
                    "classified": process['succeeded'],
                    "failed": process['failed'],
                    "dropped": process['dropped'],
                    "inherited_work": inherited_work,
                    "reconciliation": (
                        "inherited_work" if inherited else "own_work"
                    ),
                    # Inherited queue entries and in-flight work are mixed
                    # into this process's gauges and completions, so a
                    # per-process closure is only claimed when nothing was
                    # inherited.
                    "reconciled": (
                        not inherited
                        and in_flight >= 0
                        and process_accounted == process['enqueued']
                    ),
                },
                "inherited": dict(baseline),
            }
            stats["llm_durable_queue"] = (
                self._durable_queue.stats() if self._durable_queue is not None
                else {"enabled": False}
            )
            # Expiry is measured only while a spool exists. Absent, not zero,
            # when the spool is disabled: the counter would otherwise claim
            # "nothing expired" for a channel that was never observed.
            if stats["llm_durable_queue"].get("enabled"):
                stats["llm_expired"] = int(
                    stats["llm_durable_queue"].get("counters", {}).get("expired", 0))
            stats["llm_durable_queue"]["uncommitted_changes"] = len(self._durable_dirty)
            stats["llm_durable_queue"]["adopted_from_unspooled_snapshot"] = bool(
                self._spool_adopted_from_unspooled_snapshot)
            stats["llm_durable_queue"]["memory_checkpoint_healthy"] = (
                self._durable_memory_checkpoint_healthy
            )
            stats["llm_durable_queue"]["memory_checkpoint_failures"] = (
                self._durable_memory_checkpoint_failures
            )
            if self._durable_queue is not None:
                stats["llm_signal_outcomes_since_start"]["terminal_complete"] &= (
                    self._durable_queue.healthy and not self._durable_dirty
                    and stats["llm_durable_queue"]["pending_entries"] == 0
                )
        stats["ledger_writes_dropped"] = self._ledger_writes_dropped
        stats["ledger_max_pending"] = self._ledger_max_pending
        receipt_pending = self._ledger_receipt_pending_count()
        stats["ledger_receipt_pending"] = receipt_pending
        stats["ledger_receipt_pending_max"] = self._ledger_receipt_pending_max
        stats["ledger_receipt_utilization"] = round(
            receipt_pending / self._ledger_receipt_pending_max, 4
        )
        stats["ledger_receipt_queue_durability"] = (
            "sqlite" if self._ledger_receipt_store else "memory_only"
        )
        stats["ledger_receipt_overflow_policy"] = (
            DURABLE_QUEUE_OVERFLOW_POLICY
            if self._ledger_receipt_store else "bounded_executor_reject_new"
        )
        stats["ledger_receipt_oldest_age_seconds"] = round(
            self._ledger_receipt_store.oldest_age_seconds(), 3
        ) if self._ledger_receipt_store else None
        stats["ledger_receipt_spool_bytes"] = (
            self._ledger_receipt_store.storage_bytes()
            if self._ledger_receipt_store else 0
        )
        receipt_filesystem = (
            self._ledger_receipt_store.filesystem_capacity()
            if self._ledger_receipt_store else {}
        )
        stats["ledger_receipt_filesystem_total_bytes"] = (
            receipt_filesystem.get("total_bytes")
        )
        stats["ledger_receipt_filesystem_free_bytes"] = (
            receipt_filesystem.get("free_bytes")
        )
        stats["ledger_receipt_filesystem_used_fraction"] = (
            receipt_filesystem.get("used_fraction")
        )
        receipt_payload_bytes = (
            self._ledger_receipt_store.payload_bytes()
            if self._ledger_receipt_store else 0
        )
        stats["ledger_receipt_payload_bytes"] = receipt_payload_bytes
        stats["ledger_receipt_bytes_max"] = self._ledger_receipt_bytes_max
        stats["ledger_receipt_byte_utilization"] = round(
            receipt_payload_bytes / self._ledger_receipt_bytes_max, 4
        )
        stats["ledger_receipt_rejected_total"] = (
            self._ledger_receipt_store.rejected_count()
            if self._ledger_receipt_store else self._ledger_writes_dropped
        )
        stats["ledger_receipt_failures"] = self._ledger_receipt_failures
        stats["ledger_receipt_consecutive_failures"] = (
            self._ledger_receipt_consecutive_failures
        )
        stats["ledger_receipts_written"] = self._ledger_receipts_written
        stats["ledger_receipt_last_success"] = self._ledger_receipt_last_success
        pending = self._ledger_memory_pending_count()
        stats["ledger_memory_pending"] = pending
        stats["ledger_memory_pending_max"] = self._ledger_memory_pending_max
        stats["ledger_memory_utilization"] = round(
            pending / self._ledger_memory_pending_max, 4
        )
        stats["ledger_memory_queue_durability"] = (
            "sqlite" if self._ledger_memory_store else "memory_only"
        )
        stats["ledger_memory_overflow_policy"] = (
            DURABLE_QUEUE_OVERFLOW_POLICY
            if self._ledger_memory_store else "drop_oldest_memory_only"
        )
        stats["ledger_memory_oldest_age_seconds"] = round(
            self._ledger_memory_store.oldest_age_seconds(), 3
        ) if self._ledger_memory_store else None
        stats["ledger_memory_spool_bytes"] = (
            self._ledger_memory_store.storage_bytes()
            if self._ledger_memory_store else 0
        )
        memory_filesystem = (
            self._ledger_memory_store.filesystem_capacity()
            if self._ledger_memory_store else {}
        )
        stats["ledger_memory_filesystem_total_bytes"] = (
            memory_filesystem.get("total_bytes")
        )
        stats["ledger_memory_filesystem_free_bytes"] = (
            memory_filesystem.get("free_bytes")
        )
        stats["ledger_memory_filesystem_used_fraction"] = (
            memory_filesystem.get("used_fraction")
        )
        stats["ledger_spools_share_filesystem"] = bool(
            receipt_filesystem.get("filesystem_id")
            and receipt_filesystem.get("filesystem_id")
            == memory_filesystem.get("filesystem_id")
        )
        memory_payload_bytes = (
            self._ledger_memory_store.payload_bytes()
            if self._ledger_memory_store else 0
        )
        stats["ledger_memory_payload_bytes"] = memory_payload_bytes
        stats["ledger_memory_bytes_max"] = self._ledger_memory_bytes_max
        stats["ledger_memory_byte_utilization"] = round(
            memory_payload_bytes / self._ledger_memory_bytes_max, 4
        )
        stats["ledger_memory_rejected_total"] = (
            self._ledger_memory_store.rejected_count()
            if self._ledger_memory_store else self._ledger_memory_events_dropped
        )
        stats["ledger_memory_events_dropped"] = self._ledger_memory_events_dropped
        stats["ledger_memory_batches_written"] = self._ledger_memory_batches_written
        stats["ledger_memory_failures"] = self._ledger_memory_failures
        stats["ledger_memory_consecutive_failures"] = (
            self._ledger_memory_consecutive_failures
        )
        stats["ledger_memory_last_success"] = self._ledger_memory_last_success
        stats["classifier"] = {
            "mode": self.classifier.mode,
            "config_error": self.classifier.config_error,
            "serializer_revision": SERIALIZER_REVISION,
            "coverage": self.classifier.coverage_stats(),
            **self.classifier.recorder.stats(),
        }
        if isinstance(self.classifier.generative, TemplateCachedClassifierBackend):
            stats["classifier"]["template_cache"] = (
                self.classifier.generative.stats())
        return stats

    def wait_for_llm(self, timeout_seconds: float = 60.0) -> bool:
        """Wait until replay AI work drains; return False when evidence is incomplete."""
        deadline = time.monotonic() + max(0.0, timeout_seconds)
        while True:
            with self._llm_queue_lock:
                queued = len(self._llm_buffer) + len(self._llm_priority_buffer)
            with self._llm_lock:
                active = self._llm_active_threads
            if active == 0 and queued and (self._completion_pending or self._completion_ack):
                if not completion.resume(self):
                    return False
                self._dispatch_llm_batches()
            if queued == 0 and active == 0:
                # A marker whose snapshot has not landed is deliberately not
                # deleted (see classification_completion.acknowledge), so its
                # row would keep this method reporting incomplete evidence for
                # a whole coalescing window. This caller asks whether the
                # evidence is *complete*, which makes it a forced writer: pay
                # the owed snapshot now, then let resume delete the rows it
                # proves. The set is read without the queue lock on purpose --
                # the save path takes the lifecycle lock, and holding the
                # queue lock here would invert that order.
                if self._completion_ack - self._acked_durable:
                    if not self._save_state():
                        return False
                if not completion.resume(self):
                    return False
                if self._durable_queue is None:
                    return True
                # Fail closed: uncommitted spool changes, surviving rows, or an
                # unhealthy spool mean replay evidence is incomplete.
                with self._llm_queue_lock:
                    return (
                        not self._durable_dirty
                        and self._durable_queue.stats()["pending_entries"] == 0
                        and self._durable_queue.healthy
                    )
            if time.monotonic() >= deadline:
                return False
            time.sleep(min(0.05, max(0.0, deadline - time.monotonic())))

    def get_route_ledger(self) -> list[dict]:
        """Return privacy-safe aggregate routes for a replay evidence artifact."""
        routes = []
        for name in ("deduplicated", "suppressed", "classified_without_ai", "excluded"):
            count = self._route_counts[name]
            if count:
                routes.append({"route": name, "signal_count": count, "ai_eligible": False,
                               "ai_calls": 0})
        for tier in ("micro", "macro"):
            eligible = self._route_counts[f"{tier}_eligible"]
            if eligible:
                routes.append({
                    "route": tier,
                    "signal_count": eligible,
                    "ai_eligible": True,
                    "ai_calls": self._llm_calls_by_tier[tier],
                    "input_tokens": 0,
                    "output_tokens": 0,
                    "inference_seconds": round(self._llm_seconds_by_tier[tier], 6),
                    "inference_cost_usd": None,
                })
        return routes

    def get_route_partition(self) -> dict:
        """The route ledger with the check a reader needs to trust it.

        ``get_route_ledger()`` was reachable only from the CLI export, so a
        running instance never showed which route its own signals took. Serving
        it is only useful if a gap stays visible: the routes are supposed to
        partition the processed population, and a shortfall names a route the
        ledger does not account for instead of rounding it away.

        ``complete`` is sampled, not atomic: ``process()`` counts the input
        before it records the routes for it, so a read landing inside that
        handful of instructions reports a one-request gap that the next read
        does not. Treat ``complete: false`` as meaningful only when it persists
        across reads.
        """
        routes = self.get_route_ledger()
        routed = sum(route["signal_count"] for route in routes)
        processed = self.stats.signals_processed
        return {
            # Both counters start at zero with the process and are not restored
            # from a snapshot, so the two sides of this subtraction always share
            # a base: a restart cannot manufacture a gap, and a gap cannot be
            # explained away as one.
            "scope": "since_process_start",
            "processed": processed,
            "routed": routed,
            "unaccounted": processed - routed,
            "complete": routed == processed,
        }

    # -- Meta-cascade: self-monitoring -----------------------------------------

    _META_COOLDOWNS = {
        "meta_memory_pressure": 60.0,
        "meta_llm_starvation": 60.0,
        "meta_llm_queue_drop": 60.0,
        "meta_ledger_backpressure": 60.0,
        "meta_llm_priority_overflow": 60.0,
        "meta_ledger_memory_overflow": 60.0,
    }

    def _emit_meta(self, signal_type: str, severity: str, message: str,
                   **kwargs) -> None:
        """Append a meta signal describing an internal cascade event."""
        cooldown = self._META_COOLDOWNS.get(signal_type, 0.0)
        if cooldown:
            now = time.monotonic()
            last = self._meta_last_emitted.get(signal_type)
            if last is not None and now - last < cooldown:
                return
            self._meta_last_emitted[signal_type] = now

        meta = {
            "signal_type": signal_type,
            "severity": severity,
            "message": message,
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "domain": self.domain,
            **kwargs,
        }
        self._meta_signals.append(meta)
        if len(self._meta_signals) > self._meta_max_buffer:
            self._meta_signals = self._meta_signals[-self._meta_max_buffer:]
        log.debug("META: %s [%s] %s", signal_type, severity, message)
        if self._meta_target:
            threading.Thread(
                target=self._post_meta_signal, args=(meta,), daemon=True,
            ).start()

    def _post_meta_signal(self, meta: dict) -> None:
        """POST a meta signal to an external meta-cascade instance."""
        try:
            import httpx
            with httpx.Client(timeout=10) as client:
                client.post(
                    self._meta_target.rstrip("/") + "/cascade",
                    json={"signals": [{
                        "signal_type": meta["signal_type"],
                        "severity": meta["severity"],
                        "content": {"message": meta["message"], **{
                            k: v for k, v in meta.items()
                            if k not in ("signal_type", "severity", "message",
                                         "timestamp", "domain")
                        }},
                    }]},
                )
        except Exception as e:
            log.debug("Meta POST failed: %s", str(e)[:60])

    def get_meta_signals(self, limit: int = 50) -> list:
        """Return the most recent meta signals."""
        return self._meta_signals[-limit:]

    def check_consolidation_meta(self, result: dict) -> None:
        """Emit meta signal if consolidation evicted a large fraction."""
        processed = result.get("processed", 0)
        evicted = result.get("evicted", 0)
        if processed > 0 and evicted / processed > 0.10:
            self._emit_meta(
                "meta_consolidation_eviction_spike", "high",
                f"Consolidation evicted {evicted}/{processed} memories "
                f"({evicted / processed:.0%})",
                evicted=evicted,
                processed=processed,
                eviction_rate=round(evicted / processed, 3),
            )

    def record_feedback(
        self, signal_type: str, *, was_suppressed: bool, is_important: bool
    ) -> None:
        with self._lifecycle_lock:
            return self._record_feedback_locked(signal_type, was_suppressed=was_suppressed, is_important=is_important)

    def _record_feedback_locked(self, signal_type, *, was_suppressed, is_important):
        """Record externally verified ground truth for FN telemetry.

        If a suppressed signal was important (false negative) and the
        responsible agent is activated, that agent is instantly demoted.
        """
        self._fn_evaluated += 1
        if was_suppressed and is_important:
            self._fn_count += 1
            self._fn_types[signal_type] += 1
            self._emit_meta(
                "meta_fn_detected", "critical",
                f"False negative confirmed: {signal_type} was suppressed but important",
                related_type=signal_type,
                fn_total=self._fn_count,
                fn_evaluated=self._fn_evaluated,
            )

            if signal_type in self._activated_types:
                for name, metrics in self._agent_metrics.items():
                    sig = metrics.config.get("signal_type", "")
                    if (
                        sig == signal_type
                        and metrics.config.get("pattern_type")
                        in {"repeat_flood", "dominant_type"}
                        and metrics.tier in {"nano", "micro", "macro"}
                    ):
                        metrics.last_batch_fn_count = 1
                        self.promotion.demote(
                            metrics,
                            reason=f"FN confirmed by external feedback: {signal_type}",
                        )
                        self._deactivate_agent(signal_type)
                        self._llm_noise_counts[signal_type] = 0
                        self._llm_important_counts[signal_type] = 0
                        self._flush_promotion_events()
                        log.warning("Agent '%s' demoted via feedback: %s was important",
                                    name, signal_type)
                        self._emit_meta(
                            "meta_agent_demoted", "high",
                            f"Agent '{name}' demoted: FN confirmed for {signal_type}",
                            agent=name, related_type=signal_type,
                            reason="fn_confirmed",
                        )
                        break

                # Restored/orphaned authority must be withdrawn even when no
                # matching metrics survived. Negative feedback cannot depend
                # on the continued existence of its original agent object.
                self._deactivate_agent(signal_type)
                self._llm_noise_counts[signal_type] = 0
                self._llm_important_counts[signal_type] = 0
                for name, metrics in self._agent_metrics.items():
                    if metrics.config.get('signal_type') == signal_type:
                        self._qualification_evidence.pop('agent:' + name, None)

            active_contexts = set(self._activated_contexts.get(signal_type, set()))
            if active_contexts:
                for ctx_value in active_contexts:
                    self._contextual_suppressor.remove_noise_context(
                        signal_type, ctx_value,
                    )
                    self._context_activation_timestamps.pop(
                        f"{signal_type}:{ctx_value}", None,
                    )
                    self._llm_context_noise[f"{signal_type}:{ctx_value}"] = 0
                    self._llm_context_important[f"{signal_type}:{ctx_value}"] = 0
                    self._qualification_evidence.pop('context:' + f'{signal_type}:{ctx_value}', None)
                self._activated_contexts[signal_type].clear()
                for metrics in self._agent_metrics.values():
                    if (
                        metrics.config.get("pattern_type") == "contextual_noise"
                        and metrics.config.get("signal_type") == signal_type
                        and metrics.tier in {"nano", "micro", "macro"}
                    ):
                        metrics.last_batch_fn_count = 1
                        self.promotion.demote(
                            metrics,
                            reason=(
                                "FN confirmed by external feedback for contextual "
                                f"suppression: {signal_type}"
                            ),
                        )
                self._flush_promotion_events()
                self._emit_meta(
                    "meta_agent_demoted", "high",
                    f"Contextual suppressors demoted: FN confirmed for {signal_type}",
                    related_type=signal_type,
                    reason="fn_confirmed",
                )
            if not self._defer_verdict_feedback_save:
                self._mark_state_dirty()
                self._save_state()

    def get_llm_results(self, limit: int = 20) -> list:
        return self._llm_results[-limit:]

    def get_llm_summary(self) -> Dict:
        top_noise = sorted(self._llm_noise_counts.items(), key=lambda x: -x[1])[:10]
        classified = self.stats.llm_classified
        return {
            "classified": classified,
            "noise": self.stats.llm_noise,
            "important": self.stats.llm_important,
            # `max(1, classified)` used to turn an empty denominator into a
            # perfect 0.0 % score. No observations is an unknown ratio, not a
            # good one: `llm_noise_counts` is restored from the checkpoint while
            # `stats.llm_noise`/`stats.llm_classified` are not.
            "noise_pct": (
                round(self.stats.llm_noise / classified * 100, 1)
                if classified else None
            ),
            "counters_since": self.stats.started_at or None,
            "top_noise_types": [{
                "signal_type": k,
                "noise_count": v,
                "activated": k in self._activated_types,
            } for k, v in top_noise],
            # These counts are the checkpoint's, then this process's: the dict is
            # restored and every new noise verdict increments it. So the list
            # spans both horizons and still cannot be divided by `classified`.
            "top_noise_types_scope": "restored_checkpoint_plus_process",
            "activated_types": list(self._activated_types),
            "activated_contexts": {k: sorted(v) for k, v in self._activated_contexts.items()},
            "contextual_suppressor_count": sum(len(v) for v in self._activated_contexts.values()),
            "context_noise_keys": len(self._llm_context_noise),
            "context_important_keys": len(self._llm_context_important),
            "buffer_size": len(self._llm_buffer) + len(self._llm_priority_buffer),
            "normal_buffer_size": len(self._llm_buffer),
            "priority_buffer_size": len(self._llm_priority_buffer),
            "coalesced": self._llm_coalesced,
            "buffered_oldest_age_seconds": round(
                self._llm_buffered_oldest_age_seconds(), 3,
            ),
            "oldest_queue_age_seconds": round(
                self._llm_oldest_queue_age_seconds(), 3,
            ),
            "running": self._llm_active_threads > 0,
        }

    def get_gpu_analyses(self, limit: int = 20) -> list:
        return self._gpu_analyses[-limit:]

    def get_promotion_log(self, limit: int = 30) -> list:
        return self._promotion_log[-limit:]

    def get_discovered_agents(self) -> list:
        if hasattr(self, "corpus_analyzer"):
            return self.corpus_analyzer.get_proposed_agents()
        return []
