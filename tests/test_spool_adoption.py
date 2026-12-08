"""Adopting a pre-spool classification journal when the work spool is enabled.

Enabling ``CASCADE_LLM_QUEUE_FILE`` on a running instance used to be fatal. The
snapshot already on disk names ``work_spool: None``, so the restore guard
refused to boot and the pod crash-looped to 503 for as long as it took someone
to roll back -- which is exactly what happened to cascade-aap on 2026-12-07.

The transition admitted here is narrow: the snapshot must have been written
without a spool, the process must now have one, and the spool must hold none of
the ids the journal claims. Everything else -- a snapshot naming a different
spool, a spool that has been removed, or a spool that already holds one of the
journal's ids -- stays fatal, because those are genuinely ambiguous.
"""

import json
import sqlite3
import time
import uuid
from datetime import datetime, timezone

import pytest

from cascade_compression.bridge import CascadeBridge
from cascade_compression.classifier import ClassificationResult
from cascade_compression.classification_completion import freeze_result
from cascade_compression.durable_queue import DurableQueue


def synthetic_result(label="routine_noise"):
    return ClassificationResult(
        label=label, backend="synthetic", authoritative_backend="synthetic",
        model_revision="synthetic",
    )


def retained_record(bridge, work_id, signal_id="sig-a"):
    """A journal record shaped exactly as ``retain`` writes it."""
    value = freeze_result(bridge, {"_work_id": work_id}, synthetic_result())
    return dict(
        result=value,
        members=[[signal_id, None]],
        context={"signal_type": "pod_restart", "signal_id": signal_id,
                 "namespace": "prod"},
        next_member=0,
        retained_at=datetime.now(timezone.utc).isoformat(),
    )


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("CASCADE_STATE_FILE", str(tmp_path / "state.json"))
    monkeypatch.setenv("CASCADE_LEDGER_URL", "")
    monkeypatch.delenv("CASCADE_LLM_QUEUE_FILE", raising=False)
    return {"tmp": tmp_path, "state": tmp_path / "state.json"}


def write_journal(env, spool=None):
    """Persist a snapshot holding one pending and one acknowledged completion.

    Returns the two ids so a test can look for them after the restore.
    """
    pending_id, ack_id = str(uuid.uuid4()), str(uuid.uuid4())
    bridge = CascadeBridge(llm_url="http://fixture.invalid")
    try:
        bridge._completion_pending[pending_id] = retained_record(bridge, pending_id)
        bridge._completion_ack = {ack_id}
        assert bridge._save_state()
        saved = json.loads(env["state"].read_bytes())
        # The snapshot must name no spool, or the test is not testing adoption.
        assert saved["classification_completion"]["work_spool"] == spool
    finally:
        bridge.close()
    return pending_id, ack_id


def seed_spool(path, *work_ids):
    """Put rows into a spool as a previous spooled process would have."""
    queue = DurableQueue(str(path), max_entries=100, max_bytes=1 << 20,
                         ttl_seconds=86400)
    queue.close()
    payloads = []
    for work_id in work_ids:
        payload = json.dumps({
            "_work_id": work_id,
            "signal_id": "sig-" + work_id,
            "_enqueued_at": datetime.now(timezone.utc).isoformat(),
            "signal_type": "pod_restart",
            "severity": "medium",
        })
        payloads.append((work_id, payload, time.time(), len(payload)))
    with sqlite3.connect(str(path)) as db:
        db.executemany(
            "INSERT OR REPLACE INTO work VALUES (?,?,?,?)", payloads)


def test_spool_adoption_resumes_snapshot_completions(env, monkeypatch):
    """A pre-spool journal is adopted, not refused, when the spool is empty."""
    pending_id, _ = write_journal(env)
    monkeypatch.setenv("CASCADE_LLM_QUEUE_FILE", str(env["tmp"] / "work.sqlite3"))

    bridge = CascadeBridge(llm_url="http://fixture.invalid")
    try:
        assert bridge._state_healthy is True
        assert bridge._classifier_recovery_error == ""
        assert bridge._spool_adopted_from_unspooled_snapshot is True
        # The retained completion is resumed from the snapshot and applies,
        # rather than being refused or left pending forever.
        assert bridge._completion_pending == {}
        assert bridge._classifier_inflight == {}
        # ... while the ack marker resolves to a no-op: its row never existed
        # in this spool, so there is nothing left to replay-protect.
        assert bridge._completion_ack == set()
        # Adoption must not manufacture interruption receipts or capacity
        # discards for work it is about to apply.
        assert bridge._classifier_terminal_receipts == []
        assert bridge._llm_dropped_target_evicted == 0
    finally:
        bridge.close()


def test_adoption_keeps_unrelated_spool_rows(env, monkeypatch):
    """Only the journal's own ids are filtered; other spooled work is replayed."""
    pending_id, _ = write_journal(env)
    other = str(uuid.uuid4())
    spool = env["tmp"] / "work.sqlite3"
    seed_spool(spool, other)
    monkeypatch.setenv("CASCADE_LLM_QUEUE_FILE", str(spool))

    bridge = CascadeBridge(llm_url="http://fixture.invalid")
    try:
        assert bridge._state_healthy is True
        assert bridge._spool_adopted_from_unspooled_snapshot is True
        # Recovered work re-enters the RAM queue; it is not dropped by the
        # journal's id filter.
        assert {e["_work_id"] for e in bridge._llm_buffer} == {other}
    finally:
        bridge.close()


def assert_refused(bridge):
    """A refused journal must fence the instance, not raise out of startup.

    ``_restore_state`` swallows the error so the process stays up and reports
    the truth through /health -- the deployed behaviour on 2026-12-07 was a
    503 rather than a crash loop.
    """
    try:
        assert bridge._state_healthy is False
        assert bridge._classifier_recovery_error == "classification state restore failed"
        assert bridge._spool_adopted_from_unspooled_snapshot is False
    finally:
        bridge.close()


def test_adoption_refused_when_spool_holds_a_journal_id(env, monkeypatch):
    """Overlap is ambiguous: the same work would be spooled and retained."""
    pending_id, _ = write_journal(env)
    spool = env["tmp"] / "work.sqlite3"
    seed_spool(spool, pending_id)
    monkeypatch.setenv("CASCADE_LLM_QUEUE_FILE", str(spool))

    assert_refused(CascadeBridge(llm_url="http://fixture.invalid"))


def test_adoption_refused_when_snapshot_names_another_spool(env, monkeypatch):
    """Two real, different spool identities stay fatal."""
    first = env["tmp"] / "first.sqlite3"
    monkeypatch.setenv("CASCADE_LLM_QUEUE_FILE", str(first))
    bridge = CascadeBridge(llm_url="http://fixture.invalid")
    try:
        work_id = str(uuid.uuid4())
        bridge._completion_pending[work_id] = retained_record(bridge, work_id)
        assert bridge._save_state()
    finally:
        bridge.close()

    monkeypatch.setenv("CASCADE_LLM_QUEUE_FILE", str(env["tmp"] / "second.sqlite3"))
    assert_refused(CascadeBridge(llm_url="http://fixture.invalid"))


def test_adoption_refused_when_spool_was_removed(env, monkeypatch):
    """A spooled journal cannot be replayed after the spool disappears."""
    monkeypatch.setenv("CASCADE_LLM_QUEUE_FILE", str(env["tmp"] / "gone.sqlite3"))
    bridge = CascadeBridge(llm_url="http://fixture.invalid")
    try:
        work_id = str(uuid.uuid4())
        bridge._completion_pending[work_id] = retained_record(bridge, work_id)
        assert bridge._save_state()
    finally:
        bridge.close()

    monkeypatch.delenv("CASCADE_LLM_QUEUE_FILE")
    assert_refused(CascadeBridge(llm_url="http://fixture.invalid"))


def test_unspooled_journal_still_restores_without_a_spool(env):
    """The pre-existing path is unchanged: no spool, no adoption flag."""
    write_journal(env)

    bridge = CascadeBridge(llm_url="http://fixture.invalid")
    try:
        assert bridge._state_healthy is True
        assert bridge._classifier_recovery_error == ""
        # No spool was introduced, so nothing was adopted. The retained
        # completion resumes and applies exactly as it always has.
        assert bridge._spool_adopted_from_unspooled_snapshot is False
        assert bridge._completion_pending == {}
        assert bridge._completion_ack == set()
        assert bridge._classifier_terminal_receipts == []
    finally:
        bridge.close()
