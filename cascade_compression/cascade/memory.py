"""Memory archive — survivors become institutional memory.

Signals that survive the cascade pipeline are stored as Memory objects
with lifecycle metadata: strength (decays over time, reinforced by recall),
consolidation count, and content-hash dedup.

Capacity-bounded, in-memory, with optional file persistence via to_dict/from_dict.
"""

from __future__ import annotations

import heapq
import hashlib
import json
import math
import threading
from collections import deque
from copy import deepcopy
from dataclasses import dataclass, field
from datetime import datetime, timezone
from functools import wraps
from typing import Any, Callable, Deque, Dict, List, Optional
from uuid import UUID, uuid4

from .protocol import Signal

SEVERITY_WEIGHTS = {
    "info": 0.1,
    "low": 0.2,
    "medium": 0.4,
    "high": 0.7,
    "critical": 1.0,
}

_DEFAULT_MAX_CAPACITY = 10_000
_EVICTION_FRACTION = 0.1
# Upper bound on victims per admission. The fraction amortizes eviction work
# across admissions, but at large capacities (50K+) an unbounded batch makes
# every admission sort the whole archive and queue thousands of eviction
# events under the archive lock — observed to starve the service loop
# (production, 2026-11-12: /health latency 0.1s -> 10s+, liveness kills).
_EVICTION_MAX_BATCH = 1024

# Decay is the only mechanism that lets a strength-saturated archive forget.
# Capacity eviction is strength-ordered (weakest first) and consolidation's
# boost is capped at 1.0, so a memory at full strength can never be selected
# while any weaker memory exists. Nothing scheduled decay: ``decay_all`` and
# ``decay_all_typed`` were called only by tests, and consolidation only by
# ``POST /consolidate``. On cascade-aap (2026-12-10) that left 95.6 % of the
# archive at exactly 1.000 and untouched for over a day, while the only
# evictable population was the freshly formed 0.1 layer: a new memory lived
# 0.118 s, far shorter than any recurrence interval, so dedupe reinforcement
# could never rescue it and every classification completed too late
# ("linked memory evicted before application").
#
# A 300 s half-life retires a saturated survivor below the eviction threshold
# in about 1,290 s and gives an info-severity memory (initial strength 0.1)
# exactly one half-life of life, so the retention an operator gets is
# ``half_life * log2(initial_strength / threshold)``. Capacity must be sized
# from the same budget -- ``capacity >= formation_rate * retention`` -- or the
# archive still discards evidence the queue has not reached yet.
_DEFAULT_DECAY_HALF_LIFE_SECONDS = 300.0
# Strength below which a memory is no longer evidence. Same value
# consolidate() defaults to, so a decay pass and a re-cascade agree on what
# "spent" means.
_DEFAULT_EVICTION_THRESHOLD = 0.05
# Retirements per decay pass. Every pass decays the whole archive (O(n)
# arithmetic), but removals are batched: the first pass after a roll retires
# a saturated archive, and queueing tens of thousands of audit events under
# the archive lock in one tick is the same starvation that bounded capacity
# eviction (production, 2026-11-12).
_DEFAULT_STALE_EVICTION_BATCH = 1000

# Evicted-memory lifetimes behind residency_seconds(). Each eviction is one
# direct observation of how long a memory actually lived, which is exactly
# the quantity the admission bound needs.
#
# This replaced an estimate of `capacity / formation rate`, which measured
# burstiness rather than turnover: on cascade-aap (2026-12-10) formation
# arrived in bursts (+262 then +2,015 within 4 s), so the estimate swung
# between 4 s and 1,091 s and admission shed fresh, applicable work whenever
# a burst sat in the window. Lifetimes do not move when arrivals bunch up.
_RESIDENCY_WINDOW = 256
# Lifetimes required before the estimate is trusted. Below this the median of
# a few evictions is not yet the archive's turnover, so callers fail open.
_RESIDENCY_MIN_SAMPLES = 64


@dataclass
class PrimingWindow:
    """Time-bounded attention window for a signal type."""
    signal_type: str
    duration_hours: float = 4.0
    opened_at: str = field(default="")

    def __post_init__(self):
        if not self.opened_at:
            self.opened_at = datetime.now(timezone.utc).isoformat()

    def effect(self, elapsed_hours: float) -> float:
        if self.duration_hours <= 0 or elapsed_hours >= self.duration_hours:
            return 0.0
        return max(0.0, 1.0 - elapsed_hours / self.duration_hours)

    def is_expired(self, elapsed_hours: float) -> bool:
        return elapsed_hours >= self.duration_hours


class PrimingEscalator:
    """Stage 0 cascade agent that escalates signals matching priming windows.

    Safety: can ONLY escalate, NEVER suppress or drop.
    """
    name = "priming_escalator"
    stage = 0

    def __init__(self, windows: Dict[str, "PrimingWindow"]):
        self._windows = windows

    def process(self, signals: List[Signal]) -> List:
        from .protocol import CascadeDecision, Outcome
        decisions = []
        for signal in signals:
            window = self._windows.get(signal.signal_type)
            if window is not None and not window.is_expired(elapsed_hours=0.0):
                decisions.append(CascadeDecision(
                    signal_id=signal.signal_id,
                    agent_name=self.name,
                    outcome=Outcome.ESCALATE,
                    confidence=window.effect(elapsed_hours=0.0),
                    evidence=f"priming window active for {signal.signal_type}",
                ))
        return decisions


@dataclass
class MemoryEvent:
    """Audit trail for memory lifecycle transitions."""
    memory_id: UUID
    event_type: str
    timestamp: str = field(default="")
    details: Dict[str, Any] = field(default_factory=dict)

    def __post_init__(self):
        if not self.timestamp:
            self.timestamp = datetime.now(timezone.utc).isoformat()

    def to_dict(self) -> Dict[str, Any]:
        return {
            "memory_id": str(self.memory_id),
            "event_type": self.event_type,
            "timestamp": self.timestamp,
            "details": self.details,
        }


@dataclass
class MemoryVerification:
    """Independent outcome evidence governing suppression use.

    Classification, similarity, and memory strength are deliberately excluded
    from approval. Existing and federated memories therefore fail closed until
    a local verifier records an approved outcome and policy revision.
    """

    status: str = "unverified"
    outcome: str = "unknown"
    source: str = ""
    policy_revision: str = ""
    evidence_ref: str = ""
    verified_at: Optional[str] = None
    expires_at: Optional[str] = None
    contradictory: bool = False

    def to_dict(self) -> Dict[str, Any]:
        return {
            "status": self.status,
            "outcome": self.outcome,
            "source": self.source,
            "policy_revision": self.policy_revision,
            "evidence_ref": self.evidence_ref,
            "verified_at": self.verified_at,
            "expires_at": self.expires_at,
            "contradictory": self.contradictory,
        }

    @staticmethod
    def from_dict(data: Optional[Dict[str, Any]]) -> "MemoryVerification":
        data = data if isinstance(data, dict) else {}
        return MemoryVerification(
            status=str(data.get("status", "unverified")),
            outcome=str(data.get("outcome", "unknown")),
            source=str(data.get("source", "")),
            policy_revision=str(data.get("policy_revision", "")),
            evidence_ref=str(data.get("evidence_ref", "")),
            verified_at=data.get("verified_at"),
            expires_at=data.get("expires_at"),
            contradictory=bool(data.get("contradictory", False)),
        )

    def is_current(self, now: Optional[datetime] = None) -> bool:
        if not self.expires_at:
            return True
        try:
            expires = datetime.fromisoformat(self.expires_at.replace("Z", "+00:00"))
            current = now or datetime.now(timezone.utc)
            if current.tzinfo is None:
                current = current.replace(tzinfo=timezone.utc)
            if expires.tzinfo is None:
                expires = expires.replace(tzinfo=timezone.utc)
            return expires > current
        except (TypeError, ValueError):
            return False


@dataclass
class Memory:
    """A survivor signal persisted as institutional memory."""
    memory_id: UUID
    signal: Signal
    formed_at: str
    strength: float
    recall_count: int = 0
    last_recalled_at: Optional[str] = None
    consolidation_count: int = 0
    source_instance: str = ""
    classification: str = ""
    content_hash: str = ""
    feature_vector: Dict[str, float] = field(default_factory=dict)
    last_modified_at: Optional[str] = None
    last_consolidated_at: Optional[str] = None
    analysis: Optional[Dict[str, Any]] = None
    # Classification lifecycle provenance (classification_status,
    # classification_backend, classified_at). Advisory evidence only —
    # never suppression authority.
    evidence: Dict[str, Any] = field(default_factory=dict)
    verification: MemoryVerification = field(default_factory=MemoryVerification)
    # Exact context reviewed by verify_memory; missing legacy bindings cannot
    # be upgraded implicitly by restore, similarity, or caller assertions.
    verification_context_hash: str = ""

    def suppression_evidence_admissible(
        self, *, exact_match: bool, min_strength: float = 0.8,
        now: Optional[datetime] = None,
    ) -> bool:
        """Return whether this memory may support (not decide) suppression."""
        verification = self.verification
        return bool(
            exact_match
            and _has_event_identity(self.signal)
            and self.signal.severity_input_valid is True
            and self.verification_context_hash == self.content_hash
            and self.content_hash == _compute_content_hash(self.signal)
            and self.strength >= min_strength
            and verification.status == "approved"
            and verification.outcome == "benign"
            and verification.source
            and verification.policy_revision
            and verification.verified_at
            and not verification.contradictory
            and verification.is_current(now)
        )

    def to_dict(self) -> Dict[str, Any]:
        return {
            "memory_id": str(self.memory_id),
            "signal_id": str(self.signal.signal_id),
            "signal_type": self.signal.signal_type,
            "severity": self.signal.severity,
            "severity_input_valid": self.signal.severity_input_valid,
            "formed_at": self.formed_at,
            "strength": self.strength,
            "recall_count": self.recall_count,
            "last_recalled_at": self.last_recalled_at,
            "consolidation_count": self.consolidation_count,
            "source_instance": self.source_instance,
            "classification": self.classification,
            "content_hash": self.content_hash,
            "content": deepcopy(self.signal.content),
            "labels": deepcopy(self.signal.labels),
            "feature_vector": self.feature_vector,
            "source": self.signal.source,
            "namespace": self.signal.namespace,
            "cluster": self.signal.cluster,
            "last_modified_at": self.last_modified_at,
            "last_consolidated_at": self.last_consolidated_at,
            "analysis": self.analysis,
            "evidence": deepcopy(self.evidence) or {},
            "verification": self.verification.to_dict(),
            "verification_context_hash": self.verification_context_hash,
        }

    @staticmethod
    def from_dict(d: Dict[str, Any]) -> Memory:
        signal_kwargs: Dict[str, Any] = dict(
            signal_type=d.get("signal_type", ""),
            severity=d.get("severity", "info"),
            severity_input_valid=d.get("severity_input_valid", False) is True,
            source=d.get("source", ""),
            namespace=d.get("namespace", ""),
            cluster=d.get("cluster", ""),
            content=deepcopy(d.get("content", {})),
            labels=deepcopy(d.get("labels", {})),
        )
        restored_signal_id = _parse_signal_id(d.get("signal_id"))
        if restored_signal_id is not None:
            # Exported observation identity keeps serialized hashes stable.
            signal_kwargs["signal_id"] = restored_signal_id
        signal = Signal(**signal_kwargs)
        return Memory(
            memory_id=UUID(d["memory_id"]),
            signal=signal,
            formed_at=d.get("formed_at", ""),
            strength=d.get("strength", 0.0),
            recall_count=d.get("recall_count", 0),
            last_recalled_at=d.get("last_recalled_at"),
            consolidation_count=d.get("consolidation_count", 0),
            source_instance=d.get("source_instance", ""),
            classification=d.get("classification", ""),
            content_hash=_compute_content_hash(signal),
            feature_vector=d.get("feature_vector", {}),
            last_modified_at=d.get("last_modified_at"),
            last_consolidated_at=d.get("last_consolidated_at"),
            analysis=d.get("analysis"),
            evidence=deepcopy(d.get("evidence")) or {},
            verification=MemoryVerification.from_dict(d.get("verification")),
            verification_context_hash=d.get("verification_context_hash", ""),
        )


import re

_UUID_RE = re.compile(r'[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}', re.I)
_K8S_SUFFIX_RE = re.compile(r'(?<=\w)-[a-z0-9]{5,10}(?=\s|$)')
_TIMESTAMP_RE = re.compile(r'\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}[^\s]*')


def _normalize_value(value):
    """Strip dynamic identifiers from a string value."""
    if not isinstance(value, str):
        return value
    value = _UUID_RE.sub('<uuid>', value)
    value = _TIMESTAMP_RE.sub('<ts>', value)
    value = _K8S_SUFFIX_RE.sub('', value)
    return value


_PRESERVE_FIELDS = frozenset({
    "location", "span_id", "circuit_id", "node", "host",
    "region", "zone", "rack", "site", "sector",
    "patient_id", "account_id", "circuit", "prefix",
    "service", "instance",
})


def _normalize_content(content: dict) -> dict:
    """Normalize content dict for dedup — strip UUIDs, pod suffixes, timestamps.

    Location-bearing fields are preserved verbatim so that distinct-origin
    signals (e.g. fiber cuts at different locations) produce different hashes.
    """
    normalized = {}
    for key, value in content.items():
        if key in _PRESERVE_FIELDS:
            normalized[key] = value
        elif isinstance(value, dict):
            normalized[key] = _normalize_content(value)
        elif isinstance(value, str):
            normalized[key] = _normalize_value(value)
        else:
            normalized[key] = value
    return normalized


def _has_event_identity(signal: Signal) -> bool:
    """Complete identity fields enable exact reuse, not source authentication."""
    scoped = all(isinstance(value, str) and value.strip() for value in
                 (signal.source, signal.namespace, signal.cluster))
    event = any(
        (isinstance(value, str) and bool(value.strip())) or type(value) is int
        for value in (signal.content.get("event_id"), signal.content.get("event_uid"))
    )
    return bool(scoped and event)


def _compute_content_hash(signal: Signal) -> str:
    # Event identity and payload must remain exact: UUID/time normalization
    # collapses distinct observations. Unknown provenance must retain work.
    exact = json.dumps({
        "signal_type": signal.signal_type,
        "severity": signal.severity,
        "labels": signal.labels,
        "source": signal.source,
        "namespace": signal.namespace,
        "cluster": signal.cluster,
        "content": signal.content,
        "observation_id": None if _has_event_identity(signal) else str(signal.signal_id),
    }, sort_keys=True)
    return hashlib.sha256(exact.encode()).hexdigest()


def _parse_signal_id(value) -> Optional[UUID]:
    """Parse an exported observation identity; invalid input stays unbound.

    Serialization boundaries (to_dict/from_dict, export/import, state restore)
    must preserve the observation identity a content hash was bound to, or the
    same record is re-hashed with a fresh UUID and can no longer deduplicate,
    reinforce, or be rejected. Legacy packets without this field remain
    unbound and keep their historical fresh-identity behavior.
    """
    if value is None or value == "":
        return None
    try:
        return UUID(str(value))
    except (ValueError, TypeError, AttributeError):
        return None


def _parse_formed_at(value) -> Optional[datetime]:
    """Parse a memory's formation time, or return None if it cannot be read.

    Timestamps cross serialization boundaries (state restore, federation
    import), so both ``+00:00`` and ``Z`` forms occur, and a naive value is
    read as UTC. An unreadable value is reported as unknown rather than
    guessed at, because residency_seconds() drives a bound that discards
    work.
    """
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


def _extract_features(signal: Signal) -> Dict[str, float]:
    features = {}
    for key, value in signal.content.items():
        if isinstance(value, (int, float)):
            features[key] = float(value)
    return features


class MemoryEventBackpressure(RuntimeError):
    """The bounded audit buffer cannot admit another memory transition."""


def _archive_locked(method):
    @wraps(method)
    def locked(self, *args, **kwargs):
        with self._lock:
            return method(self, *args, **kwargs)
    return locked


class MemoryArchive:
    """Capacity-bounded, in-memory survivor archive."""

    def __init__(self, max_capacity: int = _DEFAULT_MAX_CAPACITY,
                 instance_id: str = "", *, audit_backpressure: bool = False,
                 decay_half_life_seconds: float = _DEFAULT_DECAY_HALF_LIFE_SECONDS):
        if type(audit_backpressure) is not bool:
            raise ValueError("audit_backpressure must be a boolean")
        self._memories: Dict[UUID, Memory] = {}
        self._hash_index: Dict[str, UUID] = {}
        # Classifier workers store survivors while CascadeBridge._save_state
        # serializes the archive via to_dict. Structural mutation and
        # iteration must be mutually exclusive or the snapshot raises
        # "dictionary changed size during iteration" and durable
        # activation state is lost.
        self._lock = threading.RLock()
        self._max_capacity = max_capacity
        self._instance_id = instance_id or str(uuid4())[:8]
        self._events: List[MemoryEvent] = []
        self._event_bytes = 0
        self._audit_backpressure = audit_backpressure
        # Operators may raise audit headroom on instances whose memory-event
        # production chronically exceeds the ledger drain throughput; the
        # buffer only absorbs bursts — the spool and gateway bound the drain.
        import os as _os
        self._event_max_pending = max(
            1000, int(_os.getenv("CASCADE_MEMORY_EVENT_MAX_PENDING", "20000")))
        # The byte budget is the cap that binds on content-carrying events:
        # measured live on 2026-11-23, cascade-k8s sat at 16,777,067 of
        # 16,777,216 bytes while its advertised 100,000-entry cap was ~1.4x
        # out of reach, and cascade-aap at 86,919 of 200,000 (~2.3x out of
        # reach). It used to be a constant, which meant the binding limit on
        # the failing instances could not be tuned at all.
        self._event_max_bytes = max(1024, int(_os.getenv(
            "CASCADE_MEMORY_EVENT_MAX_BYTES", str(16 * 1024 * 1024))))
        # Smallest event this archive can serialise, used as the admission
        # floor: _queue_events() rejects whatever would exceed the byte
        # budget, so a saturated buffer sits just below it and a "bytes >=
        # bytes_max" test never fires. Readiness compares the remaining
        # headroom against a fixed-shape event instead of guessing.
        self._min_event_bytes = len(json.dumps(
            MemoryEvent(UUID(int=0), "", details={}).to_dict(),
            sort_keys=True).encode())
        self._formed_total = 0
        self._evictions_total = 0
        # When this archive started observing. A restored or federated memory
        # carries the sender's ``formed_at``, so its age at eviction is an
        # artefact of when the snapshot was taken, not a lifetime this
        # instance provided -- and residency_seconds() is the admission wait
        # budget, so an inflated sample admits work that cannot be applied.
        # Measured on cascade-aap 2026-12-10 18:09Z: a decay pass retired
        # restored memories and residency read 128,315 s on a 1,343 s old
        # process, which switched the door off and refilled the queue at
        # ~30/s. Only memories formed at or after this instant are sampled.
        self._observing_since = datetime.now(timezone.utc)
        # Lifetimes (seconds) of recent evictions, newest last. Feeds
        # residency_seconds(), which admission control uses to refuse work
        # that cannot be applied in time. Not persisted: until enough
        # lifetimes formed by this instance have been observed the estimate
        # is 0.0, which callers read as "no measurement" and fail open on.
        self._lifetime_samples: Deque[float] = deque(maxlen=_RESIDENCY_WINDOW)
        # Insertion-ordered dict: O(1) membership for the hot eviction and
        # store dedup paths. A plain list made membership O(n) with n up to
        # 2x capacity — ~100M comparisons per admission at 50K capacity
        # (production incident, 2026-11-12).
        self._rejection_set: Dict[str, None] = {}
        self._rejection_max = max_capacity * 2
        self._federated_listeners: List[Callable[["Memory"], None]] = []
        # Newly formed memories (not dedup reinforcements). The value digest
        # reads these: a single-instance deployment never federates, so a
        # federated-only listener leaves its hourly summary permanently empty.
        self._formation_listeners: List[Callable[["Memory"], None]] = []
        self._handoff_id = str(uuid4())
        self._handoff_offset = 0
        self._decay_config = None
        # Retention policy. ``expire_stale`` reads the half-life, not the
        # DecayConfig default (0.01/h -- 230 h to walk a saturated memory down
        # to the 0.1 layer, i.e. no retention policy at all).
        self._eviction_threshold = _DEFAULT_EVICTION_THRESHOLD
        self.set_decay_half_life(decay_half_life_seconds)
        self._decay_passes = 0
        self._decay_evictions_total = 0
        self._decay_last_pass_at: Optional[str] = None

    @property
    def size(self) -> int:
        return len(self._memories)

    def store(self, signal: Signal, classification: str = "",
              metadata: Optional[Dict[str, Any]] = None) -> Memory:
        with self._lock:
            return self._store_locked(signal, classification, metadata)

    def _store_locked(self, signal: Signal, classification: str = "",
                      metadata: Optional[Dict[str, Any]] = None) -> Memory:
        # Hash and retain the same snapshot, independent of caller mutation.
        signal = deepcopy(signal)
        content_hash = _compute_content_hash(signal)

        if content_hash in self._hash_index:
            existing_id = self._hash_index[content_hash]
            existing = self._memories.get(existing_id)
            if existing is not None:
                existing.signal.severity_input_valid = (
                    existing.signal.severity_input_valid is True and signal.severity_input_valid is True
                )
                existing.strength += 0.1 * (1.0 - existing.strength)
                existing.last_modified_at = datetime.now(timezone.utc).isoformat()
                if metadata and "analysis" in metadata:
                    existing.analysis = metadata["analysis"]
                return existing

        now = datetime.now(timezone.utc).isoformat()
        severity_weight = SEVERITY_WEIGHTS.get(signal.severity, 0.4)
        initial_strength = severity_weight

        memory = Memory(
            memory_id=uuid4(),
            signal=signal,
            formed_at=now,
            strength=initial_strength,
            source_instance=self._instance_id,
            classification=classification,
            content_hash=content_hash,
            feature_vector=_extract_features(signal),
            last_modified_at=now,
            analysis=metadata.get("analysis") if metadata else None,
        )

        self._admit_memory(memory, MemoryEvent(
            memory_id=memory.memory_id,
            event_type="formed",
            details={"initial_strength": initial_strength,
                     "classification": classification},
        ))

        for listener in self._formation_listeners:
            try:
                # Observability consumers must never block admission.
                listener(memory)
            except Exception:
                pass

        return memory

    @_archive_locked
    def get(self, memory_id: UUID) -> Optional[Memory]:
        return self._memories.get(memory_id)

    @_archive_locked
    def verify_memory(
        self, memory_id: UUID, *, outcome: str, source: str,
        policy_revision: str, evidence_ref: str = "",
        expires_at: Optional[str] = None, contradictory: bool = False,
    ) -> Memory:
        """Record locally governed outcome evidence for a memory.

        Verification never arrives implicitly from classification, strength,
        recall, or federation. Callers must name the verifier and policy used.
        """
        memory = self._memories.get(memory_id)
        if memory is None:
            raise KeyError(str(memory_id))
        if outcome not in {"benign", "actionable"}:
            raise ValueError("verification outcome must be benign or actionable")
        if not source.strip():
            raise ValueError("verification source is required")
        if not policy_revision.strip():
            raise ValueError("verification policy_revision is required")

        now = datetime.now(timezone.utc).isoformat()
        verification = MemoryVerification(
            status="approved",
            outcome=outcome,
            source=source.strip(),
            policy_revision=policy_revision.strip(),
            evidence_ref=evidence_ref.strip(),
            verified_at=now,
            expires_at=expires_at,
            contradictory=contradictory,
        )
        context_hash = _compute_content_hash(memory.signal)
        self._queue_events([MemoryEvent(
            memory_id=memory.memory_id,
            event_type="verified",
            details={
                "outcome": outcome,
                "source": source.strip(),
                "policy_revision": policy_revision.strip(),
                "evidence_ref": evidence_ref.strip(),
                "verification_context_hash": context_hash,
                "expires_at": expires_at,
                "contradictory": contradictory,
            },
        )])
        memory.verification = verification
        memory.verification_context_hash = context_hash
        memory.last_modified_at = now
        return memory

    def query(self, signal_type: str = None, labels: Dict[str, str] = None,
              min_strength: float = 0.0, limit: int = 100) -> List[Memory]:
        with self._lock:
            results = list(self._memories.values())

        if signal_type is not None:
            results = [m for m in results if m.signal.signal_type == signal_type]

        if labels:
            results = [m for m in results
                       if all(m.signal.labels.get(k) == v for k, v in labels.items())]

        if min_strength > 0.0:
            results = [m for m in results if m.strength >= min_strength]

        results.sort(key=lambda m: m.strength, reverse=True)

        return results[:limit]

    def reinforce(self, memory_id: UUID) -> None:
        memory = self._memories.get(memory_id)
        if memory is not None:
            memory.strength += 0.1 * (1.0 - memory.strength)
            memory.strength = min(memory.strength, 1.0)
            memory.last_modified_at = datetime.now(timezone.utc).isoformat()

    def set_decay_config(self, config) -> None:
        self._decay_config = config

    def decay_all(self, lambda_rate: float, hours_elapsed: float) -> None:
        factor = math.exp(-lambda_rate * hours_elapsed)
        with self._lock:
            for memory in self._memories.values():
                memory.strength *= factor
                memory.strength = max(memory.strength, 0.0)

    def decay_all_typed(self, hours_elapsed: float) -> None:
        """Decay with the config's own fallback, unlike a scheduled pass.

        This is the manual path (tests, callers that own the policy). It falls
        back to ``DecayConfig``'s default rate, while ``expire_stale`` falls
        back to the archive half-life, because a scheduled pass must not
        inherit 0.01/h. Both paths resolve type override and class budget
        identically; only the last resort differs.
        """
        if not self._decay_config:
            return
        with self._lock:
            for memory in self._memories.values():
                rate = self._decay_config.rate_for_memory(
                    memory.classification, memory.signal.signal_type)
                memory.strength *= math.exp(-rate * hours_elapsed)
                memory.strength = max(memory.strength, 0.0)

    def set_decay_half_life(self, seconds: float) -> None:
        """Set how fast strength halves, which is the retention policy.

        Half-life is the only knob that turns a strength-ordered archive over
        in bounded time: a memory formed at ``s0`` falls below the eviction
        threshold after ``half_life * log2(s0 / threshold)`` seconds. Pair it
        with capacity (``formation_rate * retention``) or the archive still
        discards evidence the queue has not reached yet.
        """
        seconds = float(seconds)
        if not math.isfinite(seconds) or seconds <= 0.0:
            raise ValueError("decay half-life must be a positive number of seconds")
        self._decay_half_life_seconds = seconds
        self._decay_rate_per_hour = math.log(2.0) * 3600.0 / seconds

    def decay_half_life_seconds(self) -> float:
        return self._decay_half_life_seconds

    def decay_rate_per_hour(self) -> float:
        return self._decay_rate_per_hour

    def _decay_rate_for(self, memory: "Memory") -> float:
        """Per-type override, then declared class budget, then the half-life.

        ``decay_all_typed`` uses the DecayConfig default of 0.01/h, which no
        retention target can satisfy. A scheduled pass must not inherit it, so
        only an explicit per-type rate or a classification budget the pack
        actually declared outranks the half-life.

        Resolution is by the memory's *current* classification, so a memory
        reclassified on a later pass moves to its new class's budget. An
        unclassified memory (``""``) has no class and keeps the archive-wide
        policy, because "not yet classified" is not a statement about
        importance.
        """
        if self._decay_config is None:
            return self._decay_rate_per_hour
        signal_type = memory.signal.signal_type
        if self._decay_config.has_override(signal_type):
            return self._decay_config.rate_for(signal_type)
        class_rate = self._decay_config.classification_rate_for(
            memory.classification)
        if class_rate is not None:
            return class_rate
        return self._decay_rate_per_hour

    @_archive_locked
    def expire_stale(self, hours_elapsed: float, *, eviction_threshold: Optional[float] = None,
                     max_evictions: int = _DEFAULT_STALE_EVICTION_BATCH,
                     now: Optional[datetime] = None) -> Dict[str, Any]:
        """Decay every memory by the elapsed time, then retire the spent ones.

        One pass is one observation of elapsed time: callers pass the time
        that actually passed since their previous pass, never a wall-clock
        difference since process start, so a restart does not apply its
        downtime as decay (the archive has no measurement of it) and the
        archival clock cannot run ahead of a real interval.

        Retirements are capped at ``max_evictions`` per pass. The rest stay
        below the threshold and are retired by later passes, so the first
        pass against a saturated archive spreads its retirement over minutes
        instead of queueing tens of thousands of audit events in one tick.

        A memory is never removed without a recorded ``evicted`` event: if the
        audit buffer cannot admit the batch, the whole batch is deferred and
        reported as ``deferred`` rather than dropped silently.

        ``last_modified_at`` is deliberately untouched -- decay is not use,
        and the age of real touches is the evidence that a memory is spent.
        """
        hours = float(hours_elapsed)
        if not math.isfinite(hours) or hours < 0.0:
            raise ValueError("hours_elapsed must be a non-negative finite number")
        threshold = (self._eviction_threshold if eviction_threshold is None
                     else float(eviction_threshold))
        if not 0.0 < threshold <= 1.0:
            raise ValueError("eviction_threshold must be in (0.0, 1.0]")
        if now is None:
            now = datetime.now(timezone.utc)

        result: Dict[str, Any] = {
            "decayed": 0,
            "evicted": 0,
            "deferred": 0,
            "remaining_below_threshold": 0,
            "threshold": threshold,
            "hours_elapsed": hours,
        }
        if hours == 0.0 or not self._memories:
            return result

        for memory in self._memories.values():
            rate = self._decay_rate_for(memory)
            memory.strength = max(memory.strength * math.exp(-rate * hours), 0.0)
        result["decayed"] = len(self._memories)

        spent = [m for m in self._memories.values() if m.strength < threshold]
        result["remaining_below_threshold"] = len(spent)
        limit = max(0, int(max_evictions))
        victims = (heapq.nsmallest(limit, spent, key=lambda m: m.strength)
                   if spent and limit else [])
        if victims:
            try:
                self._queue_events([MemoryEvent(
                    m.memory_id, "evicted",
                    details={"final_strength": m.strength, "reason": "decay"},
                ) for m in victims])
            except MemoryEventBackpressure:
                # No recorded reason, no removal.
                result["deferred"] = len(victims)
                self._note_decay_pass(now)
                return result

            self._note_eviction_lifetimes_unlocked(victims, now=now)
            for victim in victims:
                # Retirement is final for the same reason capacity and
                # consolidation eviction are: a federated peer that still
                # holds this content would re-import it at the sender's
                # strength, pinning a memory this instance has already
                # judged spent. Decay re-decays by elapsed time only, so the
                # import would restart the clock rather than finish it.
                self._add_to_rejection_set(victim.content_hash)
                self._hash_index.pop(victim.content_hash, None)
                del self._memories[victim.memory_id]
                self._evictions_total += 1
            self._decay_evictions_total += len(victims)
            result["evicted"] = len(victims)
            result["remaining_below_threshold"] = len(spent) - len(victims)

        self._note_decay_pass(now)
        return result

    def _note_decay_pass(self, now: datetime) -> None:
        self._decay_passes += 1
        self._decay_last_pass_at = now.isoformat()

    def _add_to_rejection_set(self, content_hash: str) -> None:
        if content_hash and content_hash not in self._rejection_set:
            self._rejection_set[content_hash] = None
            if len(self._rejection_set) > self._rejection_max:
                kept = list(self._rejection_set)[-self._rejection_max:]
                self._rejection_set = dict.fromkeys(kept)

    @_archive_locked
    def consolidate(self, pipeline_or_factory, strength_decay: float = 0.3,
                     strength_boost: float = 0.05,
                     eviction_threshold: float = 0.05,
                     decay_config=None,
                     batch_size: int = 0) -> Dict[str, Any]:
        """Re-cascade memories through the current pipeline.

        Memories the pipeline now suppresses lose strength.
        Memories that still survive gain consolidation_count and a small boost.
        Memories below eviction_threshold are removed.

        batch_size: when > 0, only process the N oldest unconsolidated memories
        plus any below eviction threshold. 0 = process all (backward compat).
        """
        from .protocol import Outcome

        all_memories = list(self._memories.values())
        if not all_memories:
            return {"processed": 0, "evicted": 0, "compression_ratio": 0.0}

        if batch_size > 0:
            urgent = [m for m in all_memories if m.strength < eviction_threshold * 2]
            rest = sorted(
                [m for m in all_memories if m.strength >= eviction_threshold * 2],
                key=lambda m: m.last_consolidated_at or "",
            )
            memories = urgent + rest[:max(0, batch_size - len(urgent))]
        else:
            memories = all_memories

        if not memories:
            return {"processed": 0, "evicted": 0, "compression_ratio": 0.0}

        if callable(pipeline_or_factory) and not hasattr(pipeline_or_factory, 'run'):
            pipeline = pipeline_or_factory()
        else:
            pipeline = pipeline_or_factory

        id_to_memory = {}
        signals = []
        for m in memories:
            fresh_id = uuid4()
            sig = Signal(
                signal_id=fresh_id,
                signal_type=m.signal.signal_type,
                severity=m.signal.severity,
                severity_input_valid=m.signal.severity_input_valid,
                source=m.signal.source,
                namespace=m.signal.namespace,
                cluster=m.signal.cluster,
                content=dict(m.signal.content),
                labels=dict(m.signal.labels),
            )
            signals.append(sig)
            id_to_memory[fresh_id] = m

        result = pipeline.run(signals)

        survived_ids = {s.signal_id for s in result.remaining}
        suppressed_ids = set()
        for d in result.decisions:
            if d.outcome in (Outcome.SUPPRESS, Outcome.DEDUPE, Outcome.DROP):
                suppressed_ids.add(d.signal_id)

        effective_config = decay_config or self._decay_config
        now = datetime.now(timezone.utc).isoformat()
        evicted_count = 0
        changes = {}
        for fresh_id, memory in id_to_memory.items():
            strength = memory.strength
            count = memory.consolidation_count
            if fresh_id in survived_ids:
                count += 1
                strength = min(strength + strength_boost, 1.0)
            elif fresh_id in suppressed_ids:
                if effective_config:
                    rate = effective_config.rate_for_memory(
                        memory.classification, memory.signal.signal_type)
                    penalty = min(rate * 10, 0.5)
                else:
                    penalty = strength_decay
                strength = max(strength - penalty, 0.0)
            changes[memory.memory_id] = (strength, count)

        to_evict = [m for m in self._memories.values()
                    if changes.get(m.memory_id, (m.strength,))[0] < eviction_threshold]
        self._queue_events([MemoryEvent(
                memory_id=memory.memory_id,
                event_type="evicted",
                details={"final_strength": changes.get(memory.memory_id, (memory.strength,))[0],
                         "reason": "consolidation"},
            ) for memory in to_evict])
        for memory_id, (strength, count) in changes.items():
            memory = self._memories[memory_id]
            memory.strength, memory.consolidation_count = strength, count
            memory.last_consolidated_at = now
            memory.last_modified_at = now
        # Consolidation eviction is the same loss as capacity eviction for
        # anything relying on residency, so it feeds the same measurement.
        self._note_eviction_lifetimes_unlocked(to_evict)
        for memory in to_evict:
            self._add_to_rejection_set(memory.content_hash)
            self._hash_index.pop(memory.content_hash, None)
            del self._memories[memory.memory_id]
            self._evictions_total += 1
            evicted_count += 1

        all_fresh_ids = set(id_to_memory.keys())
        suppressed_count = len(suppressed_ids & all_fresh_ids)
        compression = suppressed_count / len(memories) if memories else 0.0

        return {
            "processed": len(memories),
            "evicted": evicted_count,
            "survived": len(survived_ids & {m.signal.signal_id for m in memories}),
            "suppressed": suppressed_count,
            "compression_ratio": round(compression, 3),
        }

    def export_memories(self, min_strength: float = 0.0,
                        since: Optional[str] = None) -> Dict[str, Any]:
        memories = self.query(min_strength=min_strength, limit=self._max_capacity)
        if since:
            memories = [m for m in memories
                        if (m.last_modified_at or m.formed_at) >= since]
        return {
            "instance_id": self._instance_id,
            "memories": [m.to_dict() for m in memories],
        }

    @_archive_locked
    def import_memories(self, data: Dict[str, Any]) -> int:
        source_instance = data.get("instance_id", "unknown")
        imported = 0
        rejected = 0
        for entry in data.get("memories", []):
            signal_kwargs: Dict[str, Any] = dict(
                signal_type=entry.get("signal_type", ""),
                severity=entry.get("severity", "info"),
                severity_input_valid=entry.get("severity_input_valid", False) is True,
                source=entry.get("source", ""),
                namespace=entry.get("namespace", ""),
                cluster=entry.get("cluster", ""),
                content=deepcopy(entry.get("content", {})),
                labels=deepcopy(entry.get("labels", {})),
            )
            restored_signal_id = _parse_signal_id(entry.get("signal_id"))
            if restored_signal_id is not None:
                # The sender's identity restores merge continuity, but the
                # hash below is still recomputed locally; a sender's stated
                # hash never grants merge authority.
                signal_kwargs["signal_id"] = restored_signal_id
            signal = Signal(**signal_kwargs)
            # A sender's old or forged hash cannot grant merge authority.
            content_hash = _compute_content_hash(signal)

            if content_hash and content_hash in self._rejection_set:
                rejected += 1
                continue

            if content_hash and content_hash in self._hash_index:
                existing = self._memories.get(self._hash_index[content_hash])
                if existing is not None:
                    existing.signal.severity_input_valid = (
                        existing.signal.severity_input_valid is True
                        and entry.get("severity_input_valid", False) is True
                    )
                    existing.strength += 0.1 * (1.0 - existing.strength)
                    existing.strength = min(existing.strength, 1.0)
                    existing.last_modified_at = datetime.now(timezone.utc).isoformat()
                    continue

            memory = Memory(
                memory_id=uuid4(),
                signal=signal,
                formed_at=entry.get("formed_at", datetime.now(timezone.utc).isoformat()),
                strength=entry.get("strength", 0.5),
                recall_count=entry.get("recall_count", 0),
                last_recalled_at=entry.get("last_recalled_at"),
                consolidation_count=entry.get("consolidation_count", 0),
                source_instance=entry.get("source_instance") or source_instance,
                classification=entry.get("classification", ""),
                content_hash=content_hash or _compute_content_hash(signal),
                feature_vector=entry.get("feature_vector", {}),
            )

            self._admit_memory(memory, MemoryEvent(
                memory_id=memory.memory_id,
                event_type="federated",
                details={"source_instance": source_instance},
            ))
            imported += 1
            for listener in self._federated_listeners:
                try:
                    # Notification/observability consumers must never block
                    # import.
                    listener(memory)
                except Exception:
                    pass

        return imported

    def add_federated_listener(self, listener: Callable[["Memory"], None]) -> None:
        """Observe newly accepted federated memories (not dedup reinforcements)."""
        self._federated_listeners.append(listener)

    def add_formation_listener(self, listener: Callable[["Memory"], None]) -> None:
        """Observe memories formed locally (not dedup reinforcements)."""
        self._formation_listeners.append(listener)

    def add_priming_window(self, window: PrimingWindow,
                           max_windows: int = 10) -> None:
        if not hasattr(self, '_priming_windows'):
            self._priming_windows: Dict[str, PrimingWindow] = {}
        if len(self._priming_windows) >= max_windows:
            oldest_key = next(iter(self._priming_windows))
            del self._priming_windows[oldest_key]
        self._priming_windows[window.signal_type] = window

    def get_priming_windows(self) -> Dict[str, PrimingWindow]:
        if not hasattr(self, '_priming_windows'):
            self._priming_windows: Dict[str, PrimingWindow] = {}
        return dict(self._priming_windows)

    @_archive_locked
    def update_classification(self, memory_id, classification, *, work_id, signal_id,
                              event_id, timestamp, provenance):
        """Reserve an update event before mutation; caller checkpoints both.

        This does not verify an outcome or grant suppression authority. Stable
        event/work identity allows consumers to deduplicate at-least-once delivery.
        """
        from ..lifecycle import valid_time
        if (classification not in {'routine_noise', 'known_pattern', 'needs_attention', 'real_incident'}
                or any(type(v) is not str or not v for v in (work_id, signal_id, event_id))
                or not valid_time(timestamp) or type(provenance) is not dict):
            raise ValueError('invalid classification update event')
        backend = provenance.get("authoritative_backend")
        if not isinstance(backend, str):
            raise ValueError("missing classification backend")
        json.dumps(provenance, allow_nan=False)
        memory = self._memories[memory_id]
        event = MemoryEvent(memory_id, 'classification_updated', timestamp, details={
            'work_id': work_id, 'signal_id': signal_id, 'event_id': event_id,
            'previous_classification': memory.classification,
            'classification': classification, 'classifier': deepcopy(provenance),
        })
        self._queue_events([event])
        memory.evidence.update(
            classification_status="classified", classification_backend=backend,
            classification_event_id=event_id, classification_work_id=work_id,
            classification_signal_id=signal_id, classified_at=timestamp,
        )
        memory.classification = classification
        memory.last_modified_at = timestamp
        return event

    def _admission_decision(self, count, total_bytes, oversized=False):
        """The one rule that decides whether audit events are admitted.

        `_queue_events()` must raise exactly here, and `audit_admission_closed()`
        must report closed exactly when this refuses a representative event;
        `/ready` and `/health` then consume that predicate instead of
        re-deriving it. Three independent readings of this buffer produced
        three distinct false readiness claims in one week (2026-11-23), so the
        rule lives in one place and the reason it refused is returned rather
        than implied.
        """
        if not self._audit_backpressure:
            return True, None
        if oversized:
            return False, "oversized"
        if len(self._events) + count > self._event_max_pending:
            return False, "count"
        if self._event_bytes + total_bytes > self._event_max_bytes:
            return False, "bytes"
        return True, None

    def _queue_events(self, events):
        sizes = [len(json.dumps(e.to_dict(), sort_keys=True).encode()) for e in events]
        admitted, reason = self._admission_decision(
            len(events), sum(sizes), oversized=any(size > 65536 for size in sizes))
        if not admitted:
            raise MemoryEventBackpressure(
                f"memory audit buffer cannot admit ({reason}); retry after delivery")
        self._events.extend(events)
        self._event_bytes += sum(sizes)

    def _admit_memory(self, memory, event):
        victims = []
        if self.size >= self._max_capacity:
            count = max(1, min(
                int(self._max_capacity * _EVICTION_FRACTION),
                _EVICTION_MAX_BATCH))
            # Bounded selection, not a full-archive sort: heapq.nsmallest is
            # O(n log k) and avoids the O(n log n) sort that starved the
            # service loop at large capacities (production, 2026-11-12).
            victims = heapq.nsmallest(
                count, self._memories.values(), key=lambda m: m.strength)
        # Reserve both eviction and formation events before changing the archive.
        self._queue_events([MemoryEvent(m.memory_id, "evicted", details={
            "final_strength": m.strength, "reason": "capacity"}) for m in victims] + [event])
        self._note_eviction_lifetimes_unlocked(victims)
        for victim in victims:
            self._add_to_rejection_set(victim.content_hash)
            self._hash_index.pop(victim.content_hash, None)
            del self._memories[victim.memory_id]
            self._evictions_total += 1
        self._memories[memory.memory_id] = memory
        self._hash_index[memory.content_hash] = memory.memory_id
        self._formed_total += 1

    def _note_eviction_lifetimes_unlocked(self, memories, *,
                                          now: Optional[datetime] = None) -> None:
        """Record how long each memory that is being evicted actually lived.

        One sample per eviction, taken from the memory's own ``formed_at``.
        Eviction is the only event that proves an age, so this measures
        turnover directly rather than inferring it from formation arrivals.
        An unparseable timestamp is skipped: a fabricated sample would move
        the admission bound without evidence, and so would a memory this
        instance did not form. A restore, a federation import and a handoff
        all carry the sender's ``formed_at``; sampling those would report the
        snapshot's age as this instance's turnover, which is exactly the
        input that disabled the admission door on 2026-12-10.
        """
        if now is None:
            now = datetime.now(timezone.utc)
        observed_since = self._observing_since
        batch = memories
        if len(batch) > _RESIDENCY_WINDOW:
            # A capacity eviction can retire 1,024 memories at once, and the
            # window keeps 256 samples regardless. Measure an even slice
            # instead of parsing a thousand timestamps under the archive lock
            # to throw most of them away; every victim in a batch died at the
            # same moment, so the slice is representative of the batch.
            stride = len(batch) / float(_RESIDENCY_WINDOW)
            batch = [batch[int(index * stride)] for index in range(_RESIDENCY_WINDOW)]
        for memory in batch:
            formed = _parse_formed_at(memory.formed_at)
            if formed is None:
                continue
            if formed < observed_since:
                # It lived through a snapshot, not through this archive.
                continue
            lifetime = (now - formed).total_seconds()
            if lifetime > 0.0 and math.isfinite(lifetime):
                self._lifetime_samples.append(lifetime)

    @_archive_locked
    def residency_seconds(self) -> float:
        """How long an admitted memory has actually survived, or 0.0 if unknown.

        Median of the observed lifetimes of recently evicted memories. The
        archive evicts to stay at capacity, so this is measured turnover, not
        a policy constant, and it does not move when formations arrive in
        bursts -- the failure that made the previous rate-based estimate
        swing from 4 s to 1,091 s and shed fresh work.

        Callers must read 0.0 as "no measurement" and fail open on it, never
        as "shed everything". It is 0.0 until ``_RESIDENCY_MIN_SAMPLES``
        evictions of memories this instance formed have been observed, which
        includes the first minutes after a restart or a capacity change.
        Memories that arrived through a restore, a federation import or a
        handoff are excluded: their age when evicted is the sender's, and
        reporting it turned this bound into a 35 h budget on a 22 min old
        process.
        """
        samples = self._lifetime_samples
        if len(samples) < _RESIDENCY_MIN_SAMPLES:
            return 0.0
        ordered = sorted(samples)
        middle = len(ordered) // 2
        if len(ordered) % 2:
            return ordered[middle]
        return (ordered[middle - 1] + ordered[middle]) / 2.0

    @_archive_locked
    def pending_event_count(self):
        return len(self._events)

    @_archive_locked
    def change_token(self):
        """O(1) evidence that the archive moved, for snapshot settlement.

        Generation counters on the bridge only advance on the ingest path, so
        an archive mutated by a federation import or by consolidation looks
        unchanged to them. Size and the two running totals move on every form,
        evict and queued event, and reading them costs no scan — which matters
        because settlement checks run on every write.
        """
        return (
            len(self._memories),
            self._formed_total,
            self._evictions_total,
            len(self._events),
        )

    @_archive_locked
    def audit_admission_closed(self):
        """True when no realistic MemoryEvent can be queued any more.

        Readiness has to agree with `_queue_events()`, or an instance refuses
        every signal while reporting itself ready. Two things make the naive
        reading wrong:

        * the byte budget binds long before the entry count, because events
          carry content (production, 2026-11-23: 86,919 of an advertised
          200,000 entries, refusing);
        * `_queue_events()` rejects the event that would *exceed* the budget,
          so a saturated buffer settles just below the cap and `bytes >=
          bytes_max` never becomes true. Measured live: 16,777,162 and
          16,777,067 of 16,777,216 — 54 and 149 bytes of headroom, both
          refusing. The honest question is therefore not "is it full" but
          "does the remaining headroom fit an event".

        The floor is the mean queued event size, with the fixed-shape minimum
        as the floor for an empty buffer. A mean overstates what a markedly
        small event would cost, but it can only close readiness within one
        event of the bound — the safe direction — and the structural minimum
        alone is not enough: cascade-k8s sat at 149 bytes of headroom against
        a 135-byte minimum while queuing events of ~234 bytes.

        This delegates to `_admission_decision()` with one representative
        event, so the queue and readiness cannot drift apart again.
        """
        return self._audit_admission_closed_unlocked()

    def _audit_admission_closed_unlocked(self):
        """`audit_admission_closed` without taking the archive lock.

        Same rule, same arithmetic; the caller accepts a marginally stale read
        in exchange for not queueing behind `store()`, `to_dict()` or
        `consolidate()`. The liveness path uses this (see `health_snapshot`);
        anything that must be atomic with the buffer keeps the locked call.
        """
        if not self._audit_backpressure:
            return False
        admitted, _ = self._admission_decision(
            1, self._admission_floor_bytes())
        return not admitted

    def _admission_floor_bytes(self):
        if not self._events:
            return self._min_event_bytes
        return max(self._min_event_bytes, self._event_bytes // len(self._events))

    def _binding_limit(self):
        """The cap that admits the fewest further events: "count" or "bytes".

        Two caps guard one buffer, and for any given instance one of them is
        usually out of reach. Measured 2026-11-23: cascade-k8s held 71,594 of
        100,000 entries at 16,777,067 of 16,777,216 bytes, so bytes were
        binding and the entry count was unreachable; cascade-memory held
        19,714 of 20,000 entries at 3.6 MB of 16 MiB, so count was binding and
        the byte budget was ~4.6x out of reach. Reporting the binding cap
        turns "which knob shuts me?" into a question the payload answers.
        """
        count_room = max(0, self._event_max_pending - len(self._events))
        floor = max(1, self._admission_floor_bytes())
        byte_room = max(
            0, (self._event_max_bytes - self._event_bytes) // floor)
        return "count" if count_room <= byte_room else "bytes"

    @_archive_locked
    def audit_capacity(self):
        """Count and byte utilization of the event buffer, for reporting."""
        return {
            "pending": len(self._events),
            "pending_max": self._event_max_pending,
            "bytes": self._event_bytes,
            "bytes_max": self._event_max_bytes,
            "headroom_bytes": max(0, self._event_max_bytes - self._event_bytes),
            "admission_floor_bytes": self._admission_floor_bytes(),
            "binding_limit": self._binding_limit(),
        }

    def health_snapshot(self):
        """Lock-free capacity and gate reading for the liveness path.

        Everything `/health` reports about this buffer comes from here. The
        locked accessors (`pending_event_count`, `audit_capacity`,
        `audit_admission_closed`) share ``_lock`` with `store()`, `to_dict()`
        and `consolidate()`, so a probe asking for them queued behind whatever
        the archive was doing. Measured on cascade-k8s 2026-12-09: `/health`
        ran at 0.72 s p50 while the instance was idle, and three consecutive
        5 s liveness timeouts during an ingress burst restarted the pod (exit
        137, booking 0).

        Every field here is a scalar the writer already maintains — ``len()``
        on a dict and int reads are atomic under the GIL — so an unlocked read
        can be marginally stale but never torn. Reporting only: admission is
        still enforced by the locked rule, in `_queue_events()`.
        """
        pending = len(self._events)
        return {
            "pending": pending,
            "pending_max": self._event_max_pending,
            "bytes": self._event_bytes,
            "bytes_max": self._event_max_bytes,
            "headroom_bytes": max(0, self._event_max_bytes - self._event_bytes),
            "admission_floor_bytes": self._admission_floor_bytes(),
            "binding_limit": self._binding_limit(),
            "admission_closed": self._audit_admission_closed_unlocked(),
        }

    @_archive_locked
    def transfer_events(self, accept, limit=1000):
        """Remove only the durably accepted prefix; failures retain the source.

        The callback must return an exact accepted count. Crash replay can
        duplicate already accepted events; this is at-least-once handoff.
        """
        if type(limit) is not int or limit < 1:
            raise ValueError("limit must be positive")
        selected = self._events[:limit]
        if not selected:
            return 0
        accepted = accept([deepcopy(e.to_dict()) for e in selected])
        if type(accepted) is not int or not 0 <= accepted <= len(selected):
            raise ValueError("invalid accepted-prefix count")
        self._handoff_offset += accepted
        del self._events[:accepted]
        self._event_bytes -= sum(len(json.dumps(e.to_dict(), sort_keys=True).encode()) for e in selected[:accepted])
        return accepted

    @_archive_locked
    def drain_events(self) -> List[MemoryEvent]:
        events = list(self._events)
        self._handoff_offset += len(events)
        self._events.clear()
        self._event_bytes = 0
        return events

    def stats(self) -> Dict[str, Any]:
        with self._lock:
            strengths = [m.strength for m in self._memories.values()]
            sources = {m.source_instance for m in self._memories.values() if m.source_instance}
            # The decay counters are written by the timer thread inside the
            # same lock. Read them here too, so a monitoring snapshot cannot
            # pair a size from one pass with a pass count from the next.
            decay_passes = self._decay_passes
            decay_last_pass_at = self._decay_last_pass_at
            decay_evictions_total = self._decay_evictions_total
            decay_half_life_seconds = self._decay_half_life_seconds
            decay_rate_per_hour = self._decay_rate_per_hour
            eviction_threshold = self._eviction_threshold
            # Written once at construction today, but read here like the rest
            # of the volatile fields so that a later writer cannot race a
            # monitoring scrape without the omission being visible.
            observing_since = self._observing_since
        return {
            "size": self.size,
            "max_capacity": self._max_capacity,
            "formed_total": self._formed_total,
            "evictions_total": self._evictions_total,
            "residency_seconds": round(self.residency_seconds(), 3),
            "residency_samples": len(self._lifetime_samples),
            # A 0.0 residency is ambiguous on its own: no evictions yet, or
            # every eviction so far was a memory this instance did not form.
            # The observation start tells an operator which one they have.
            "residency_observed_since": observing_since.isoformat(),
            "instance_id": self._instance_id,
            "avg_strength": sum(strengths) / len(strengths) if strengths else 0.0,
            "min_strength": min(strengths) if strengths else 0.0,
            "max_strength": max(strengths) if strengths else 0.0,
            "federated_sources": len(sources),
            "rejection_set_size": len(self._rejection_set),
            # Retention is observable or it is not a policy. Without these a
            # scheduled decay pass that never runs (or runs against a
            # half-life too slow to matter) looks exactly like one that works,
            # which is how the archive froze at 95.6 % saturated unnoticed.
            "decay_half_life_seconds": decay_half_life_seconds,
            "decay_rate_per_hour": round(decay_rate_per_hour, 6),
            "decay_passes": decay_passes,
            "decay_last_pass_at": decay_last_pass_at,
            "decay_evictions_total": decay_evictions_total,
            "below_eviction_threshold": sum(
                1 for s in strengths if s < eviction_threshold),
        }

    @_archive_locked
    def decay_counters(self) -> Dict[str, Any]:
        """The decay policy and counters, without scanning the archive.

        ``/stats`` is scraped far more often than ``/memories/stats`` and must
        not pay a full strength scan per scrape, so the distribution stays in
        ``stats()`` and the counters live here -- read under the archive lock
        the timer thread mutates them with.
        """
        return {
            "decay_half_life_seconds": self._decay_half_life_seconds,
            "decay_passes": self._decay_passes,
            "decay_evictions_total": self._decay_evictions_total,
            "decay_last_pass_at": self._decay_last_pass_at,
            "residency_seconds": round(self.residency_seconds(), 3),
        }

    def to_dict(self) -> Dict[str, Any]:
        with self._lock:
            return {
                "memories": [m.to_dict() for m in self._memories.values()],
                "stats": {
                    "formed_total": self._formed_total,
                    "evictions_total": self._evictions_total,
                    "instance_id": self._instance_id,
                    "max_capacity": self._max_capacity,
                    # Accounting, not policy: the half-life comes from the
                    # operator on every start, so a persisted value must not
                    # pin an instance to a retention target it has outgrown.
                    "decay_evictions_total": self._decay_evictions_total,
                    "decay_passes": self._decay_passes,
                },
                "rejection_set": list(self._rejection_set),
                "handoff_id": self._handoff_id,
                "handoff_offset": self._handoff_offset,
                "pending_events": [deepcopy(e.to_dict()) for e in self._events],
            }

    @staticmethod
    def from_dict(data: Dict[str, Any], *, audit_backpressure: bool = False) -> MemoryArchive:
        stats = data.get("stats", {})
        archive = MemoryArchive(
            max_capacity=stats.get("max_capacity", _DEFAULT_MAX_CAPACITY),
            instance_id=stats.get("instance_id", ""),
            audit_backpressure=audit_backpressure,
        )
        archive._formed_total = stats.get("formed_total", 0)
        archive._evictions_total = stats.get("evictions_total", 0)
        archive._decay_evictions_total = stats.get("decay_evictions_total", 0)
        archive._decay_passes = stats.get("decay_passes", 0)
        archive._rejection_set = dict.fromkeys(data.get("rejection_set", []))
        if "handoff_id" in data:
            archive._handoff_id = str(UUID(data["handoff_id"]))
        archive._handoff_offset = data.get("handoff_offset", 0)
        if type(archive._handoff_offset) is not int or archive._handoff_offset < 0:
            raise ValueError("invalid memory handoff offset")
        for event in data.get("pending_events", []):
            if (not isinstance(event, dict) or not isinstance(event.get("timestamp"), str)
                    or not event["timestamp"] or not isinstance(event.get("details"), dict)
                    or not isinstance(event.get("event_type"), str)):
                raise ValueError("invalid saved memory event")
            archive._queue_events([MemoryEvent(UUID(event["memory_id"]), event["event_type"],
                                               event["timestamp"], deepcopy(event["details"]))])

        for entry in data.get("memories", []):
            memory = Memory.from_dict(entry)
            archive._memories[memory.memory_id] = memory
            archive._hash_index[memory.content_hash] = memory.memory_id

        return archive
