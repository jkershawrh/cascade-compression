"""Local lifecycle controls; digests bind policy bytes, not evidence authenticity."""
import gzip
import hashlib
import json
import logging
import os
import tempfile
from pathlib import Path
from datetime import datetime, timezone

log = logging.getLogger(__name__)

REVISION = 'cascade-lifecycle-evidence-v5'


class SnapshotRefused(RuntimeError):
    """A snapshot was withheld because the journal and the spool disagreed."""


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(',', ':'),
                                     allow_nan=False).encode()).hexdigest()


def valid_time(value, ttl=None):
    try:
        instant = datetime.fromisoformat(value.replace('Z', '+00:00'))
        if instant.tzinfo is None:
            return False
        age = (datetime.now(timezone.utc) - instant).total_seconds()
        return age >= 0 and (ttl is None or ttl > 0 and age < ttl * 3600)
    except (ValueError, TypeError, AttributeError, OverflowError):
        return False


STATE_SNAPSHOT_MAGIC = b'\x1f\x8b'


def encode_snapshot(state, compression='none'):
    """Serialize a snapshot; gzip output is identifiable by its magic bytes."""
    payload = json.dumps(state, allow_nan=False).encode('utf-8')
    if compression == 'gzip':
        return gzip.compress(payload, compresslevel=1, mtime=0)
    return payload


def decode_snapshot(raw):
    """Read either a compressed snapshot or a legacy JSON snapshot."""
    if raw[:2] == STATE_SNAPSHOT_MAGIC:
        raw = gzip.decompress(raw)
    return json.loads(raw)


def read_snapshot(path):
    """Load a snapshot, keeping the plain-JSON read path byte-compatible."""
    with open(path, 'rb') as probe:
        compressed = probe.read(2) == STATE_SNAPSHOT_MAGIC
    if compressed:
        with open(path, 'rb') as stream:
            return decode_snapshot(stream.read())
    with open(path) as stream:
        return json.load(stream)


def atomic_snapshot(path, state, compression='none'):
    """Replace only after a complete owner-only write and fsync."""
    parent = os.path.dirname(os.path.abspath(path))
    fd, temporary = tempfile.mkstemp(prefix='.cascade-state-', dir=parent)
    try:
        with os.fdopen(fd, 'wb') as stream:
            stream.write(encode_snapshot(state, compression))
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
        directory = os.open(parent, os.O_RDONLY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


class LifecycleControls:
    # Context keys for multi-key contextual decomposition. Set by the bridge
    # from CASCADE_CONTEXT_KEYS. Each key produces its own context identity
    # during classification recording and its own discovery path.
    _context_keys = ('namespace',)

    def _classifier_identity(self):
        if not hasattr(self, '_lifecycle_implementation_sha256'):
            root = Path(__file__).resolve().parent
            self._lifecycle_implementation_sha256 = digest({
                str(path.relative_to(root)): hashlib.sha256(path.read_bytes()).hexdigest()
                for path in sorted(root.rglob('*.py'))})
        def backend(value):
            names = ('name', 'micro_model', 'macro_model', 'system_prompt', 'url',
                     'address', 'signal_name', 'deadline_seconds', 'identity_contract', 'prompt_revision',
                     'expected_taxonomy_revision', 'expected_model_revision',
                     'expected_tokenizer_revision', 'expected_classifier_id', 'scoring_mode')
            return {key: getattr(value, key, None) for key in names}
        return digest(dict(revision=REVISION, serializer=self._serializer_revision,
                           implementation=self._lifecycle_implementation_sha256,
                           profile=self.nano_profile, domain=self.domain,
                           human_gate=self._human_gate, context_key=self._contextual_suppressor._context_key,
                           ttl=self._activation_ttl_hours, mode=self.classifier.mode,
                           qualification_ttl=self._qualification_ttl_hours,
                           approval_ttl=self.promotion.approval_ttl_hours,
                           margin=self.classifier.hybrid_margin,
                           suppress_margin=self.classifier.hybrid_suppress_margin,
                           generative=backend(self.classifier.generative),
                           semantic=backend(self.classifier.semantic)))

    def _rule_binding(self, metrics, rule):
        return digest(dict(classifier=self._classifier_identity(), config=metrics.config,
                           name=rule.name, condition=rule.condition, signal_types=rule.signal_types,
                           classification=rule.classification))

    def _context_binding(self, identity):
        return digest(dict(classifier=self._classifier_identity(), context=identity))

    def _qualified_record(self, key, binding):
        record = self._qualification_evidence.get(key, {})
        if (record.get('binding') != binding or record.get('revision') != REVISION
                or type(record.get('noise')) is not int or record['noise'] < 0
                or type(record.get('important')) is not int or record['important'] < 0):
            return None
        first, last = record.get('first_observed_at'), record.get('last_observed_at')
        if not valid_time(first, self._qualification_ttl_hours) or not valid_time(last, self._qualification_ttl_hours):
            return None
        if datetime.fromisoformat(first.replace('Z','+00:00')) > datetime.fromisoformat(last.replace('Z','+00:00')):
            return None
        return record

    def _fence_learning(self, reason, *, state=False):
        """Withdraw only adaptive authority; deterministic bounded policy remains.

        Audit-capacity backpressure, qualification availability, and enqueue
        checkpoint problems withdraw learning without marking the state
        snapshot unhealthy: the instance keeps serving and accepting durable
        work while it recovers. Only a state-integrity failure (repeated
        snapshot write failures) passes state=True and marks the snapshot
        itself unhealthy.
        """
        self._learning_fence_reason = reason
        if state:
            self._state_healthy = False
        for kind in list(self._activated_types):
            self._deactivate_agent(kind)
        # Delete the key rather than clear the set in place: a lingering empty
        # key keeps `_activated_contexts` truthy, so a registry that has been
        # fenced still reads as "there are suppressors".
        for kind, contexts in list(self._activated_contexts.items()):
            for context in list(contexts):
                self._contextual_suppressor.remove_noise_context(kind, context)
            del self._activated_contexts[kind]
        self._context_activation_timestamps.clear()
        for metrics in self._agent_metrics.values():
            if metrics.tier in {'nano','micro','macro','pending_approval'}:
                self.promotion.demote(metrics, reason=reason)
        self._qualification_evidence.clear()
        self._llm_noise_counts.clear(); self._llm_important_counts.clear()
        self._llm_context_noise.clear(); self._llm_context_important.clear()

    def _qualification_bindings(self, signal):
        kind = signal['signal_type']
        keys = {}
        for name, metrics in list(self._agent_metrics.items()):
            rule = self._agent_rules.get(name)
            if (rule and metrics.config.get('signal_type') == kind
                    and metrics.config.get('pattern_type') in {'dominant_type','repeat_flood'}):
                keys['agent:' + name] = self._rule_binding(metrics, rule)
        context = f"{kind}:{signal.get('namespace', '')}"
        keys['context:' + context] = self._context_binding(context)
        return keys

    def _record_qualification(self, signal, is_noise):
        """Only actual successful classification results enter qualification counts.

        New/changed rules start at zero. Historical type aggregates remain useful
        telemetry but cannot confer authority on a new rule or configuration.
        """
        with self._lifecycle_lock:
            if self._state_file and not self._state_healthy:
                self._fence_learning('unhealthy qualification checkpoint')
                return False
            kind = signal['signal_type']
            # Record context counts for every configured context key.
            # Each key produces its own identity: e.g., namespace produces
            # "task_verbose:aap-general" and source produces
            # "task_verbose:source:DeployCluster". Discovery promotes pure
            # contexts per-key; each key's suppressor handles its own.
            context_identities = []
            for ctx_key in self._context_keys:
                ctx_value = signal.get(ctx_key, '')
                if ctx_value:
                    context_identities.append(f"{kind}:{ctx_value}")
            if is_noise:
                self.stats.llm_noise += 1
                self._llm_noise_counts[kind] += 1
                self._llm_important_counts.setdefault(kind, 0)
                for identity in context_identities:
                    self._increment_context_count(self._llm_context_noise, identity)
            else:
                self.stats.llm_important += 1
                self._llm_important_counts[kind] += 1
                for identity in context_identities:
                    self._increment_context_count(self._llm_context_important, identity)
            keys = self._qualification_bindings(signal)
            started = signal.get('_qualification_bindings', {})
            for key, binding in keys.items():
                if started.get(key) != binding:
                    continue
                record = self._qualified_record(key, binding)
                if record is None:
                    if key.startswith('context:'):
                        contexts = [entry for entry in self._qualification_evidence if entry.startswith('context:')]
                        if len(contexts) >= self._CONTEXT_MAP_MAX:
                            self._qualification_evidence.pop(contexts[0], None)
                    record = dict(binding=binding, revision=REVISION, noise=0, important=0,
                                  first_observed_at=datetime.now(timezone.utc).isoformat())
                    self._qualification_evidence[key] = record
                record['noise' if is_noise else 'important'] += 1
                record['last_observed_at'] = datetime.now(timezone.utc).isoformat()
            withdrawn = False
            if not is_noise and (kind in self._activated_types or self._activated_contexts.get(kind)):
                # A negative validation result immediately withdraws authority;
                # it need not wait for an asynchronous promotion interval.
                withdrawn = True
                self._deactivate_agent(kind)
                for name, metrics in self._agent_metrics.items():
                    if metrics.config.get('signal_type') == kind and metrics.tier in {'nano','micro','macro'}:
                        metrics.last_batch_fn_count = 1
                        self.promotion.demote(metrics, reason='negative classifier validation; suppression authority withdrawn')
                for ctx in list(self._activated_contexts.get(kind, set())):
                    self._contextual_suppressor.remove_noise_context(kind, ctx)
                    self._context_activation_timestamps.pop(f'{kind}:{ctx}', None)
                self._activated_contexts[kind].clear()
                self._flush_promotion_events()
            if not is_noise and self._state_file:
                # Only the completion path calls this method, and that path
                # already owns the ack gate: the spool row of a result is not
                # deleted until a snapshot contains its marker
                # (classification_completion.acknowledge).
                #
                # A withdrawn authority is a safety decision and still pays the
                # strict write, so a crash cannot restore an agent that a
                # negative result had already demoted. A count-only advance
                # carries no authority of its own; deferring it means a crash
                # inside the window replays the result together with its count,
                # which is worth one snapshot per window instead of one per
                # negative result on the LLM worker thread.
                saved = self._save_state() if withdrawn else self._save_state(settle=True)
                if not saved:
                    self._fence_learning('negative validation could not be durably checkpointed')
                    return False
            return True

    def _restored_authority_valid(self, kind, pattern):
        if pattern not in {'dominant_type', 'repeat_flood'}:
            return False
        noise = self._llm_noise_counts.get(kind)
        important = self._llm_important_counts.get(kind)
        if type(noise) is not int or noise < 200 or type(important) is not int or important != 0:
            return False
        if not valid_time(self._activation_timestamps.get(kind), self._activation_ttl_hours):
            return False
        for name, metrics in self._agent_metrics.items():
            rule = self._agent_rules.get(name)
            if (not rule or metrics.config.get('signal_type') != kind
                    or metrics.config.get('pattern_type') != pattern
                    or metrics.tier != 'nano' or metrics.deactivated):
                continue
            record = self._qualified_record('agent:' + name, self._rule_binding(metrics, rule))
            if not record or record['noise'] < 200 or record['important'] != 0:
                continue
            if self._human_gate and not (
                metrics.human_approved is True and isinstance(metrics.human_approved_by, str)
                and metrics.human_approved_by.strip() and valid_time(metrics.human_approved_at, self.promotion.approval_ttl_hours)
            ):
                continue
            return True
        return False

    def _validate_restored_tiers(self):
        """Every saved activated-tier entry must have actual restored authority.

        An orphan tier is not a pending candidate and cannot reuse its old
        qualification record to mint a new activation timestamp on discovery.
        """
        invalid_types = set()
        for name, metrics in self._agent_metrics.items():
            if metrics.tier not in {'nano','micro','macro'}:
                continue
            kind, pattern = metrics.config.get('signal_type'), metrics.config.get('pattern_type')
            if pattern in {'dominant_type','repeat_flood'}:
                rule = self._agent_rules.get(name)
                record = self._qualified_record('agent:'+name,self._rule_binding(metrics,rule)) if rule else None
                valid = (metrics.tier=='nano' and not metrics.deactivated and record
                         and record['noise']>=200 and record['important']==0
                         and self._activated_patterns.get(kind)==pattern and self._restored_authority_valid(kind,pattern))
                if not valid:
                    invalid_types.add(kind)
            elif pattern == 'contextual_noise':
                context = metrics.config.get('context_value')
                identity = f'{kind}:{context}'
                if metrics.tier!='nano' or metrics.deactivated or context not in self._activated_contexts.get(kind,set()):
                    self._qualification_evidence.pop('context:'+identity,None)
                    self._activated_contexts[kind].discard(context)
                    self._contextual_suppressor.remove_noise_context(kind,context)
                    self._context_activation_timestamps.pop(identity,None)
                    metrics.tier = 'draft'
            else:
                metrics.tier = 'draft'
                self._qualification_evidence.pop('agent:'+name,None)
        for kind in invalid_types:
            self._deactivate_agent(kind)
            self._llm_noise_counts[kind] = self._llm_important_counts[kind] = 0
            for name, metrics in self._agent_metrics.items():
                if metrics.config.get('signal_type')==kind and metrics.config.get('pattern_type') in {'dominant_type','repeat_flood'}:
                    self._qualification_evidence.pop('agent:'+name,None)
                    metrics.tier = 'draft'
                    metrics.human_approved = False
                    metrics.human_approved_by = metrics.human_approved_at = None

    def _classifier_work_snapshot(self):
        """Record open work by identity, not as a second copy of the spool.

        Every row the durable spool already owns is replayed from that spool on
        restart, so the snapshot only has to remember two things about it: its
        admission was already counted, and how many signals it carried when it
        was counted. Carrying the rows themselves made every write re-serialize
        a working set that had barely moved -- 87k rows, 26 MB, 99.9% identical
        between writes 34 s apart (2026-12-09, cascade-k8s).

        Work the spool does not own -- an admission whose spool write has not
        committed, or every row when no spool is configured -- is still carried
        whole. A restart has no other record of it, and it must close as an
        explicit terminal receipt rather than vanish.

        A *retiring* row is the exception that must not reach the disk in this
        order. Capacity drops, TTL expiry and terminal worker failures retire
        work through ``_discard_pending_memory_ids``, which stages the spool
        delete and leaves the commit to the dispatch loop. The RAM queue has
        already forgotten the entry, so ``spooled`` would omit an id whose row
        the spool still holds; restore reads that row as work the snapshot
        never saw and books it as a fresh admission -- both re-counting
        ``enqueued`` and re-dispatching work already closed as ``dropped``.
        Measured at the cascade-aap roll on 2026-12-09: 333 rows were unnamed
        and restore counted them again.

        Committing the staged deletes first makes the omission true, and it
        must happen inside this lock hold: a delete staged between the commit
        and this walk would be orphaned exactly the same way. The opposite
        order -- a name whose row is already gone -- is booked as ``dropped``
        by ``_restore_classifier_work``, the same booking TTL expiry uses, so
        the journal stays explicit on both sides of the commit. A spool that
        cannot commit withholds the snapshot instead of writing an orphan.
        """
        with self._llm_queue_lock:
            self._commit_retiring_spool_rows()
            spooled_ids = getattr(self, '_durable_persisted_ids', ())
            outstanding = []
            spooled = {}
            spooled_inflight = []
            for phase, entries in (
                ('queued', self._llm_buffer + self._llm_priority_buffer),
                ('inflight', list(self._classifier_inflight.values())),
            ):
                for entry in entries:
                    identifier = entry.get('_work_id')
                    if not identifier:
                        continue
                    signal_ids = list(
                        entry.get('_signal_ids') or [entry.get('signal_id')])
                    if identifier in spooled_ids:
                        # The spool owns replay; the count is how much of this
                        # row's admission the persisted ``enqueued`` covers.
                        spooled[identifier] = len(signal_ids)
                        if phase == 'inflight':
                            spooled_inflight.append(identifier)
                        continue
                    outstanding.append(dict(
                        work_id=identifier, signal_id=entry.get('signal_id'),
                        signal_type=entry.get('signal_type'), phase=phase,
                        signal_ids=signal_ids))
            return dict(
                accounting={name: getattr(self, '_llm_accounting_' + name)
                            for name in ('enqueued', 'dispatched', 'succeeded', 'failed', 'dropped',
                                         'dropped_in_flight')},
                accounting_started_at=self._llm_accounting_origin,
                outstanding=outstanding,
                spooled=spooled,
                spooled_inflight=spooled_inflight,
                terminal_receipts=list(self._classifier_terminal_receipts),
                terminal_receipts_evicted=self._classifier_terminal_evicted)

    def _restore_classifier_work(self, work):
        """Interrupted work is explicitly terminal, never falsely marked successful.

        Receipts name each work/observation ID and its previous phase. This is
        terminal accounting rather than automatic replay or exactly-once work.

        Work recovered from the durable classification spool is exempt: it is
        replayed at-least-once, so it must not also be terminal. Its prior
        dispatch (if it was in flight) is un-counted so per-signal accounting
        stays reconciled once it is dispatched again.

        Spool-owned work arrives as ``work_id -> signal count`` rather than as
        rows. The count is the part of that admission the persisted
        ``enqueued`` already covers; replay books only the members folded in
        after the snapshot. A row the spool no longer holds, or one shorter
        than its recorded count, is admitted work that can never be replayed:
        it closes as ``dropped`` -- the same booking TTL expiry uses -- so the
        loss is counted instead of disappearing with the row.
        """
        if not work:
            return
        with self._llm_queue_lock:
            for name in ('enqueued', 'dispatched', 'succeeded', 'failed', 'dropped',
                         'dropped_in_flight'):
                value = work.get('accounting', {}).get(name, 0)
                if type(value) is not int or value < 0:
                    raise ValueError('invalid classifier accounting snapshot')
                setattr(self, '_llm_accounting_' + name, value)
            # Snapshots written before the origin was persisted count from an
            # unknown instant. Say so instead of substituting this process's
            # start time, which is what made the restored total read as a
            # startup burst.
            origin = work.get('accounting_started_at')
            if isinstance(origin, str) and origin and not valid_time(origin):
                log.warning(
                    "Classifier accounting origin %r is not a past timestamp; "
                    "reporting it as unknown", origin)
                origin = ""
            self._llm_accounting_origin = origin if isinstance(origin, str) else ""
            self._accounting_restored_from_snapshot = True
            resolved_on_restore = 0
            self._classifier_terminal_receipts = list(work.get('terminal_receipts', []))
            self._classifier_terminal_evicted = work.get('terminal_receipts_evicted', 0)
            seen = {receipt['work_id'] for receipt in self._classifier_terminal_receipts}
            spooled = work.get('spooled') or {}
            inflight_ids = set(work.get('spooled_inflight') or ())
            replayable = {}
            if spooled:
                replayable = {
                    entry['_work_id']: len(
                        entry.get('_signal_ids') or [entry.get('signal_id', '')])
                    for entry in getattr(self, '_durable_staged_entries', ())
                }
            accounted = {}
            for identifier, count in spooled.items():
                if type(count) is not int or count < 1:
                    raise ValueError('invalid spooled classifier work count')
                # The snapshot's ``enqueued`` already covers ``count`` members
                # of this row. Replay books only what the spool holds beyond
                # that; carrying the count forward is what keeps a coalesced
                # fold from being counted twice.
                accounted[identifier] = count
                present = replayable.get(identifier)
                lost = count if present is None else max(0, count - present)
                if lost:
                    # Admitted work the spool can no longer hand back: TTL
                    # expiry, or a delete whose receipt the snapshot predates.
                    # It closes as dropped (the same booking expiry uses) so
                    # the loss is counted instead of disappearing with the row.
                    self._llm_accounting_dropped += lost
                    if identifier in inflight_ids:
                        self._llm_accounting_dropped_in_flight += lost
                    resolved_on_restore += 1
                    log.warning(
                        "Classifier spool cannot replay %d admitted signal(s) "
                        "of work %s; closed as dropped instead of vanishing",
                        lost, identifier)
                if identifier in inflight_ids and present is not None:
                    # Dispatched before the snapshot; replay dispatches the
                    # members the spool still holds again, so release those
                    # from the inherited in-flight gauge. A vanished row is
                    # released through ``dropped_in_flight`` above instead --
                    # never both, which would empty the gauge twice.
                    self._llm_accounting_dispatched = max(
                        0, self._llm_accounting_dispatched - min(count, present))
            self._durable_recovered_accounted = accounted
            for entry in work.get('outstanding', []):
                identifier = entry['work_id']
                if identifier in self._durable_recovered_ids:
                    # Legacy snapshots carry spool-owned rows whole. The spool
                    # owns replay; record that this row's signals were counted.
                    signal_ids = entry.get('signal_ids')
                    accounted[identifier] = (
                        len(signal_ids) if isinstance(signal_ids, list) else None)
                    if entry.get('phase') == 'inflight':
                        self._llm_accounting_dispatched = max(
                            0, self._llm_accounting_dispatched - 1,
                        )
                    continue
                if identifier not in seen:
                    outcome = 'dropped' if entry.get('phase') == 'queued' else 'failed'
                    self._classifier_terminal_receipts.append(dict(
                        **entry, outcome=outcome, reason='restart_interrupted',
                        prior_execution='unknown' if entry.get('phase') == 'inflight' else 'not_dispatched',
                        timestamp=datetime.now(timezone.utc).isoformat()))
                    name = '_llm_accounting_' + outcome
                    setattr(self, name, getattr(self, name) + 1)
                    seen.add(identifier)
                    resolved_on_restore += 1
            excess = max(0, len(self._classifier_terminal_receipts) - self._classifier_terminal_max)
            if excess:
                self._classifier_terminal_evicted += excess
                self._classifier_terminal_receipts = self._classifier_terminal_receipts[excess:]
            # Everything above is inherited resolution, not this process's
            # flow: freeze it as the baseline so a per-process view can be
            # reported without re-reading a lifetime total as new work.
            self._llm_accounting_baseline = {
                name: getattr(self, '_llm_accounting_' + name)
                for name in ('enqueued', 'dispatched', 'succeeded', 'failed', 'dropped',
                             'dropped_in_flight')
            }
            self._llm_accounting_restored_at = datetime.now(timezone.utc).isoformat()
            self._llm_accounting_restored_resolutions = resolved_on_restore
