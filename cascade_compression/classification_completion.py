"""Bounded result retention and atomic local memory/audit completion.

Inference completion, local application, and remote ledger delivery are distinct.
A retained result resumes locally without inference. Ledger delivery is at least once.
"""
from contextlib import nullcontext
from uuid import UUID, uuid4
from copy import deepcopy
from datetime import datetime, timezone
import json
import logging

from .cascade.memory import MemoryEventBackpressure
from .classifier import CASCADE_LABELS, SUPPRESSIVE_LABELS
from .lifecycle import digest, valid_time

log = logging.getLogger(__name__)

MAX_RESULT_BYTES = 16384
TEXT_FIELDS = ('authoritative_backend', 'model_revision', 'prompt_revision',
               'tokenizer_revision', 'taxonomy_revision', 'classifier_id', 'scoring_mode')


def freeze_result(bridge, entry, result):
    value = dict(label=result.label, cache_hit=result.cache_hit,
                 provenance={k: getattr(result, k) for k in TEXT_FIELDS},
                 classifier_identity=bridge._classifier_identity(),
                 completed_at=datetime.now(timezone.utc).isoformat())
    value["provenance"]["authoritative_backend"] = result.authoritative_backend or result.backend
    value['event_id'] = digest(dict(work_id=entry['_work_id'], result=value))
    validate_result(value)
    return value


def validate_result(value):
    required = {'label', 'cache_hit', 'provenance', 'classifier_identity', 'completed_at', 'event_id'}
    if type(value) is not dict or set(value) != required:
        raise ValueError('invalid retained classification result')
    if (value['label'] not in CASCADE_LABELS or type(value['cache_hit']) is not bool
            or not valid_time(value['completed_at'])
            or type(value['provenance']) is not dict or set(value['provenance']) != set(TEXT_FIELDS)
            or any(type(v) is not str for v in value['provenance'].values())):
        raise ValueError('invalid retained classification provenance')
    for name in ('classifier_identity', 'event_id'):
        if (type(value[name]) is not str or len(value[name]) != 64
                or any(c not in '0123456789abcdef' for c in value[name])):
            raise ValueError('invalid retained classification binding')
    if len(json.dumps(value, allow_nan=False).encode()) > MAX_RESULT_BYTES:
        raise ValueError('retained classification result exceeds byte bound')


def fence(bridge, reason):
    bridge._classifier_recovery_error = reason
    bridge._durable_memory_checkpoint_healthy = False
    bridge._durable_memory_checkpoint_failures += 1
    bridge._fence_learning(reason)


def retain(bridge, entry, result):
    """Retain the decision and original targets before publishing any labels.

    Coalesced (``settle=True``): the labels this record will publish reach disk
    in the same snapshot as the record itself, and ``acknowledge`` will not
    delete the spool row until that snapshot lands. What a crash inside the
    window costs is the work, not the evidence -- the spool re-classifies it,
    which is the trade the coalescing window already makes for the two call
    sites around admission. Retention used to pay a full snapshot here *and*
    another in ``apply`` below, on the LLM worker thread, once per result: on
    cascade-k8s 2026-12-09 (image c2b45d0) that was 59 MB of JSON serialized
    twice per classification, ~2.4 s of GIL at ~0.4 results/s, which is what
    starved ``/health`` past its 5 s liveness deadline.
    """
    with bridge._lifecycle_lock:
        if bridge._classifier_recovery_error:
            return False
        work_id = entry.setdefault("_work_id", str(uuid4()))
        try:
            value = freeze_result(bridge, entry, result)
            with bridge._pending_memory_lock:
                links = entry.get("_memory_ids", bridge._pending_memory_ids)
                members = []
                for sid in entry.get("_signal_ids") or [entry["signal_id"]]:
                    target = links.get(sid)
                    members.append([sid, str(target) if target else None])
            context = {k: deepcopy(entry[k]) for k in (
                "signal_type", "signal_id", "severity", "namespace",
                "_qualification_bindings", *bridge._context_keys,
            ) if k in entry}
            record = dict(result=value, members=members, context=context)
            record["next_member"] = 0
            record["retained_at"] = datetime.now(timezone.utc).isoformat()
            bridge._completion_pending[work_id] = record
            with bridge._llm_queue_lock:
                bridge._classifier_inflight[work_id] = entry
            # The settle short-circuit in ``_save_state`` only skips a write
            # when the snapshot is already known to contain this state. The
            # journal is not part of the archive fingerprint, so advancing the
            # generation is what makes that judgement true here: without it a
            # retained record is in memory but absent from disk, and a restart
            # replays a result it could have restored.
            bridge._mark_state_dirty()
            if not bridge._save_state(settle=True):
                raise OSError("classification result checkpoint failed")
        except Exception as exc:
            fence(bridge, f"classification result retention failed: {exc}")
            return False
        resume(bridge, shed=True)
        return work_id not in bridge._completion_pending


def spool_identity(bridge):
    if bridge._durable_queue is None:
        return None
    return bridge._durable_queue.identity


def snapshot(bridge):
    journal = {"pending": bridge._completion_pending, "acknowledge": sorted(bridge._completion_ack),
               "work_spool": spool_identity(bridge)}
    return dict(journal, sha256=digest(journal))


def _adopt_unspooled_journal(bridge, saved):
    """Accept a snapshot written before the work spool existed.

    A snapshot from a process with no spool records ``work_spool: None``. Its
    retained completions carry their whole record -- frozen result, member
    bindings, and the apply cursor -- so they resume from the snapshot itself,
    and ``acknowledge`` is already a no-op for ids the spool never held
    (``_mark_durable_locked`` ignores deletes for ids it did not persist).

    Refusing here is what turned enabling the spool into a crash loop: any
    instance holding a completion at the instant the spool is configured boots
    to 503 forever, because the journal can never acquire a spool identity it
    did not have when it was written.

    The transition is admitted only when the spool holds none of the ids the
    journal claims. Overlap is genuinely ambiguous -- the same work would be
    both spooled and snapshot-retained -- and stays fatal, as does any case
    where the snapshot names a different spool or the spool has been removed.
    """
    owned = set(saved["pending"]) | set(saved["acknowledge"])
    spooled = {entry["_work_id"] for entry in bridge._durable_staged_entries}
    if saved["work_spool"] is not None or spool_identity(bridge) is None or owned & spooled:
        raise ValueError("classification completion requires its original work spool")
    log.warning(
        "Adopting an unspooled classification journal: %d pending and %d "
        "acknowledged completion(s) resume from the snapshot; the work spool "
        "holds none of their ids",
        len(saved["pending"]), len(saved["acknowledge"]))
    bridge._spool_adopted_from_unspooled_snapshot = True


def restore(bridge, state):
    """Separate known completions from rc1's interrupted-work replay policy."""
    saved = state.get("classification_completion", {})
    if "classification_completion" in state:
        unsigned = {k: saved[k] for k in ("pending", "acknowledge", "work_spool")}
        if digest(unsigned) != saved.get("sha256"):
            raise ValueError("corrupt classification completion journal")
        if (saved["pending"] or saved["acknowledge"]) and saved["work_spool"] != spool_identity(bridge):
            _adopt_unspooled_journal(bridge, saved)
    pending = saved.get("pending", {})
    ack = set(saved.get("acknowledge", []))
    if pending.keys() & ack:
        raise ValueError("conflicting classification completion phases")
    for work_id, record in pending.items():
        value = record["result"]
        validate_result(value)
        unsigned = {k: v for k, v in value.items() if k != "event_id"}
        if (digest(dict(work_id=work_id, result=unsigned)) != value["event_id"]
                or type(record["next_member"]) is not int
                or not 0 <= record["next_member"] < len(record["members"])):
            raise ValueError("retained classification binding mismatch")
        if value["classifier_identity"] != bridge._classifier_identity():
            # The result was retained by a different build or configuration
            # (the identity binds the package implementation). It cannot be
            # trusted by this one, but that is a durable fact, not ambiguity:
            # discard the entry rather than fencing the restore. Tamper
            # evidence (the event_id digest above) stays fatal.
            log.warning(
                "Discarding retained classification %s: bound to a different "
                "classifier identity (build or configuration change)",
                work_id)
            continue
        bridge._classifier_inflight[work_id] = dict(record["context"], _work_id=work_id,
                                                    _signal_ids=[sid for sid, _ in record["members"]])
    bridge._completion_pending = {
        work_id: record for work_id, record in pending.items()
        if record["result"]["classifier_identity"] == bridge._classifier_identity()
    }
    bridge._completion_ack = ack
    # Restored markers came out of the snapshot, so they are durable by
    # construction: the next drain may delete their rows.
    bridge._acked_durable = set(ack)
    owned = pending.keys() | ack
    bridge._durable_staged_entries = [
        e for e in bridge._durable_staged_entries if e["_work_id"] not in owned
    ]
    # Keep retained dispatches accounted and do not manufacture interruption
    # receipts. For ordinary inflight SQLite replay rc1 already subtracts one
    # dispatch; uncount the additional coalesced members here.
    work = state.get("classifier_work")
    if work:
        work["outstanding"] = [e for e in work["outstanding"] if e["work_id"] not in owned]
        # A retained completion is owned by the journal, not the spool: its row
        # has just been dropped from the replay set. Leaving it in the spooled
        # map would make the lifecycle restore look for a staged entry that no
        # longer exists and book a live completion as dropped work.
        spooled = work.get("spooled")
        if spooled:
            for work_id in owned:
                spooled.pop(work_id, None)
        work["spooled_inflight"] = [
            work_id for work_id in work.get("spooled_inflight") or ()
            if work_id not in owned
        ]
        recovered = {e["_work_id"]: e for e in bridge._durable_staged_entries}
        for item in work["outstanding"]:
            entry = recovered.get(item["work_id"])
            prior = item.get("signal_ids")
            if entry is None:
                # The lifecycle restore counts one interruption per work item.
                # Account for the other original signals in a coalesced entry.
                if prior:
                    outcome = "dropped" if item["phase"] == "queued" else "failed"
                    work["accounting"][outcome] += len(prior) - 1
                continue
            members = entry.get("_signal_ids") or [entry["signal_id"]]
            if prior is not None:
                if not prior or members[:len(prior)] != prior:
                    raise ValueError("spooled classification members do not match checkpoint")
                work["accounting"]["enqueued"] += len(members) - len(prior)
            if item["phase"] == "inflight":
                work["accounting"]["dispatched"] -= len(prior or members) - 1


def acknowledge(bridge):
    """A committed marker makes both sides of a lost SQLite ack replay-safe.

    The delete is gated on the marker being *durable*, not merely present. A
    retained result and the labels it publishes reach disk in the same
    snapshot, so deleting the spool row on an in-memory marker would make the
    removal durable while the decision it stands for was not: a crash then
    leaves no row to replay and no snapshot to restore from, which is the one
    way a classification can disappear without being counted. A marker whose
    snapshot has not landed yet is therefore not deleted, and its row replays
    -- at worst a duplicate classification, never a silent loss.

    With no state file there is no snapshot to wait for, so an in-memory
    marker is the whole record and the row may go at once.
    """
    ready = [work_id for work_id in bridge._completion_ack
             if work_id in bridge._acked_durable
             or not getattr(bridge, "_state_file", None)]
    if not ready:
        # Nothing durably acknowledged. The coalescing window owes the
        # snapshot that carries these markers; the drain clock retries, so
        # returning False here would close the gate for a state that is
        # healthy and has an owner.
        return True
    with bridge._llm_queue_lock:
        for work_id in ready:
            bridge._mark_durable_locked({"_work_id": work_id}, delete=True)
        try:
            if not bridge._flush_durable_locked():
                return False
        except OSError:
            # SQLite may have deleted the row before the caller lost the reply.
            # Keep the checkpointed marker and retry the idempotent delete.
            return False
        bridge._completion_ack.difference_update(ready)
        bridge._acked_durable.difference_update(ready)
        return True


def resume(bridge, shed=False):
    """Commit every fully-retained result.

    shed=True bounds the wait for an unreachable destination. It is set on
    the ingest path, where a permanently un-committable record would hold
    admission closed forever, and deliberately NOT set in wait_for_llm,
    which must report incomplete evidence rather than resolve it away.
    """
    with bridge._lifecycle_lock:
        if bridge._classifier_recovery_error or not acknowledge(bridge):
            _note_drain(bridge, False, "acknowledge")
            return False
        for work_id in list(bridge._completion_pending):
            if apply(bridge, work_id):
                continue
            # The commit was just attempted and failed. Only here, and only
            # past the age bound, may the work be discarded -- so the drop
            # counter names a failure that actually happened in this pass
            # rather than one inferred from a clock reading.
            if not shed or not shed_expired(bridge, work_id):
                _note_drain(bridge, False, "apply")
                return False
        _note_drain(bridge, True)
        return True


def _note_drain(bridge, ok, reason=""):
    """Tell the gate what this attempt found, if the bridge keeps a gate.

    Readiness reads that verdict instead of attempting a drain of its own.
    """
    note = getattr(bridge, "note_completion_drain", None)
    if note is not None:
        note(ok, reason)


def shed_expired(bridge, work_id):
    """Resolve one completion whose commit just failed and whose bound is past.

    apply() defers indefinitely on MemoryEventBackpressure while admission
    stays closed, so with the audit destination hung an un-committable
    record is an unbounded ingest outage whose only escape is discarding
    the work. The bound (CASCADE_COMPLETION_PENDING_MAX_AGE, default 900 s)
    keeps a transient outage able to apply its results first; it is not a
    general expiry, and a healthy destination commits far inside it.

    Resolution mirrors the capacity-eviction discard in apply() exactly --
    counted, never applied, never reported as success, durable marker
    deleted -- so the loss is visible in one place rather than inferred.
    Returns True when the record was resolved away.
    """
    record = bridge._completion_pending.get(work_id)
    if record is None or bridge._classifier_recovery_error:
        # Already resolved, or the failure was not a destination outage but
        # an uncertain application that fences the bridge. Never discard
        # across a fence: the fence is the honest state.
        return record is None
    now = datetime.now(timezone.utc)
    retained_at = record.get("retained_at")
    if not valid_time(retained_at):
        # Restored or legacy record: start its clock now rather than
        # discarding work that may have just been reloaded.
        record["retained_at"] = now.isoformat()
        return False
    age = (now - datetime.fromisoformat(retained_at)).total_seconds()
    max_age = getattr(bridge, "_completion_pending_max_age", 900.0)
    if age < max_age:
        return False
    unapplied = len(record["members"]) - record["next_member"]
    log.warning(
        "Discarding classification %s: commit failed and destination has "
        "been unavailable for %.0f s (bound %.0f s), %d member(s) never "
        "applied", work_id, age, max_age, unapplied)
    del bridge._completion_pending[work_id]
    # The record left the journal and the counts moved; the snapshot has to
    # carry both.
    bridge._mark_state_dirty()
    with bridge._llm_queue_lock:
        bridge._classifier_inflight.pop(work_id, None)
        bridge._llm_accounting_dropped += unapplied
        # These members were dispatched before their destination went away,
        # so the in-flight gauge has to release them too.
        bridge._llm_accounting_dropped_in_flight += unapplied
        bridge._llm_dropped_audit_unavailable += unapplied
        if bridge._durable_queue is not None:
            bridge._mark_durable_locked({"_work_id": work_id}, delete=True)
    if not bridge._save_state():
        # The durable marker is already deleted, so replay cannot resurrect
        # the work; only the in-memory discard is at risk, and a restored
        # record re-ages past the bound on its own.
        log.warning("Could not checkpoint shed classification %s", work_id)
    return True


def apply(bridge, work_id):
    """Commit the event-reserved prefix, its cursor, and the final ack marker."""
    archive = bridge.memory_archive
    record = bridge._completion_pending[work_id]
    value = record["result"]
    members = record["members"]
    start = cursor = record["next_member"]
    # Per-member destination check. A member whose linked memory was
    # capacity-evicted can never apply, but sibling members are independent
    # observations and are not implicated in that loss.
    #
    # This used to discard the whole record. On 2026-12-08 that path consumed
    # every completion cascade-aap produced: the archive turns over roughly
    # every 248 s while a record waits tens of hours, so by the time a
    # classification arrives its target is normally long gone, and one dead
    # member destroyed the surviving members with it. The dead members are
    # still resolved as dropped work -- counted, never applied, never
    # reported as success -- and the survivors proceed to apply.
    #
    # Mid-flight eviction inside the application loop below keeps the
    # stricter deferral (the audit buffer may drain and resume).
    if archive is not None:
        dead = [m for m in members[cursor:]
                if m[1] and archive.get(UUID(m[1])) is None]
        if dead:
            log.warning(
                "Discarding %d of %d unapplied classification member(s) from "
                "%s: linked memory evicted before application (capacity)",
                len(dead), len(members) - cursor, work_id)
            dead_ids = {id(m) for m in dead}
            members = [m for m in members if id(m) not in dead_ids]
            record["members"] = members
            with bridge._pending_memory_lock:
                for sid, target in dead:
                    if str(bridge._pending_memory_ids.get(sid)) == target:
                        bridge._pending_memory_ids.pop(sid, None)
            with bridge._llm_queue_lock:
                bridge._llm_accounting_dropped += len(dead)
                # Dispatched members: release them from the in-flight gauge.
                bridge._llm_accounting_dropped_in_flight += len(dead)
                bridge._llm_dropped_target_evicted += len(dead)
                # Same loss as the pre-dispatch purge, different outlet: these
                # members were answered before their target was evicted. The
                # severity comes from the context `retain()` writes; a record
                # retained before that context carried it reads "unknown".
                bridge._note_target_eviction(
                    len(dead), record.get("context", {}).get("severity"),
                    "postdispatch")
    original = {}
    prior_fence = bridge._learning_fence_reason
    noise = value["label"] in SUPPRESSIVE_LABELS
    provenance = dict(value["provenance"], classifier_identity=value["classifier_identity"],
                      completed_at=value["completed_at"], cache_hit=value["cache_hit"])
    with bridge._llm_queue_lock, archive._lock if archive is not None else nullcontext():
        if archive is not None:
            old_size, old_bytes = len(archive._events), archive._event_bytes
        finished = False
        try:
            while cursor < len(members):
                sid, target = members[cursor]
                if target:
                    mid = UUID(target)
                    memory = archive.get(mid)
                    if memory is None:
                        raise ValueError("linked memory was evicted or is missing")
                    if mid not in original:
                        original[mid] = (memory, memory.classification, memory.last_modified_at,
                                         deepcopy(memory.evidence))
                    try:
                        archive.update_classification(
                            mid, value["label"], work_id=work_id, signal_id=sid,
                            event_id=digest([value["event_id"], cursor, sid, target]),
                            timestamp=value["completed_at"], provenance=provenance,
                        )
                    except MemoryEventBackpressure:
                        break
                cursor += 1

            if cursor == len(members):
                with bridge._llm_queue_lock:
                    inflight = bridge._classifier_inflight.pop(work_id)
                    bridge._llm_accounting_succeeded += len(members)
                del bridge._completion_pending[work_id]
                if bridge._durable_queue is not None:
                    bridge._completion_ack.add(work_id)
                finished = True
                # The journal and ack set left memory; only a snapshot can
                # record that, so the short-circuit must not skip it.
                bridge._mark_state_dirty()
                # `members` is the record's applied set at completion: the
                # prefix applied by earlier passes plus this pass's survivors
                # (dead members were pruned before the loop). An empty set
                # means nothing was ever applied, and qualification counts
                # must not be incremented for work that never landed -- that
                # would confer authority on zero observations.
                if members and not (value["cache_hit"] and noise):
                    # A negative qualification may checkpoint immediately. All
                    # memory, audit, and accounting fields are already staged.
                    if bridge._record_qualification(record["context"], noise) is False:
                        # The qualification count is unavailable (learning
                        # fenced or the snapshot is unhealthy). The
                        # classification itself is complete and staged; a
                        # skipped count must not fence the bridge.
                        log.warning(
                            "qualification checkpoint skipped for %s: "
                            "learning fenced or snapshot unhealthy", work_id)
            else:
                record["next_member"] = cursor
                if not noise:
                    bridge._fence_learning("negative classification awaiting audit capacity")
                if cursor == start and bridge._learning_fence_reason == prior_fence:
                    # The deferral changed nothing: no member advanced and the
                    # learning fence already carried this reason, so the
                    # snapshot would be byte-identical. Making a refused
                    # signal pay a full checkpoint is also the first place to
                    # look for cascade-k8s's 127 s per rejection on
                    # 2026-11-21, before attributing that latency to the
                    # ledger -- this path runs on every refusal and the
                    # ledger is contacted on none of them.
                    return False
                # The cursor advanced, which only the snapshot can express.
                bridge._mark_state_dirty()
            # Coalesced (settle=True) for the same reason as retain(): the ack
            # marker this record adds is not deleted from the spool until a
            # snapshot containing it lands, so riding the window can only cost
            # a replay, never a silent loss. Every member resolved here -- the
            # survivors applied to the archive, the dead ones counted as
            # dropped -- is in the same snapshot as the marker.
            if not bridge._save_state(settle=True):
                raise OSError("classification application checkpoint failed")
        except Exception as exc:
            for memory, label, modified, evidence in original.values():
                memory.classification, memory.last_modified_at, memory.evidence = label, modified, evidence
            if archive is not None:
                del archive._events[old_size:]
                archive._event_bytes = old_bytes
            if finished:
                bridge._completion_pending[work_id] = record
                bridge._completion_ack.discard(work_id)
                with bridge._llm_queue_lock:
                    bridge._classifier_inflight[work_id] = inflight
                    bridge._llm_accounting_succeeded -= len(members)
            record["next_member"] = start
            # replace/fsync may have committed before reporting failure.
            # No subsequent snapshot may overwrite that durable decision.
            fence(bridge, f"classification application uncertain: {exc}")
            return False
    with bridge._pending_memory_lock:
        for sid, target in members[start:cursor]:
            if str(bridge._pending_memory_ids.get(sid)) == target:
                bridge._pending_memory_ids.pop(sid, None)
    if finished:
        acknowledge(bridge)
    return finished
