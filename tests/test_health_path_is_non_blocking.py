"""The liveness path must not queue behind work it reports on.

Incident, cascade-k8s 2026-12-09: the pod was restarted twice by its liveness
probe (exit 137, booking 0) with
``Liveness probe failed: Get .../health: context deadline exceeded``.

``/health`` was doing blocking work to produce a *report*:

* ``DurableQueue.stats()`` ran ``SELECT COUNT(*), SUM(size) FROM work`` under
  ``_mutex`` -- the lock ``apply()`` holds across payload serialization and a
  ``synchronous=FULL`` commit (37 ms scan at 69.6k rows / 113.8 MB, plus
  unbounded lock wait), and read the counters table;
* ``DurableLedgerQueue.count()`` opened a new SQLite connection and scanned
  ``ledger_events`` on every probe;
* ``admission_state()`` took the memory archive's ``RLock`` through
  ``audit_capacity()``/``audit_admission_closed()``, which ``store()``,
  ``to_dict()`` and ``consolidate()`` hold while they run.

At idle, ``/health`` measured 0.72 s p50 against a 5 s probe deadline. These
tests pin the fix: the reporting reads are pure memory, never take a writer
lock, and never touch the database.
"""

import threading
from datetime import datetime, timezone

from cascade_compression.cascade.memory import MemoryArchive
from cascade_compression.durable_queue import DurableLedgerQueue, DurableQueue


def work_entry(work_id="w1", signal_id="s1"):
    return {
        "_work_id": work_id,
        "signal_id": signal_id,
        "signal_type": "pod_restart",
        "severity": "medium",
        "_enqueued_at": datetime.now(timezone.utc).isoformat(),
    }


class TestSpoolStatsArePureMemory:
    def test_stats_does_not_wait_for_the_write_mutex(self, tmp_path):
        queue = DurableQueue(str(tmp_path / "work.sqlite3"))
        try:
            assert queue.apply({"w1": work_entry()})
            observed = {}

            def probe():
                observed.update(queue.stats())

            # An ingress transaction in flight holds this mutex. A liveness
            # report must not wait for it.
            with queue._mutex:
                worker = threading.Thread(target=probe)
                worker.start()
                worker.join(5.0)
                blocked = worker.is_alive()
            assert not blocked, "stats() queued behind an ingress transaction"
            assert observed["pending_entries"] == 1
        finally:
            queue.close()

    def test_stats_executes_no_sql(self, tmp_path):
        queue = DurableQueue(str(tmp_path / "work.sqlite3"))
        try:
            assert queue.apply({"w1": work_entry()})
            real_db = queue._db
            queue._db = object()  # any attribute access now raises
            try:
                assert queue.stats()["pending_entries"] == 1
            finally:
                queue._db = real_db
        finally:
            queue.close()

    def test_stats_track_writes_exactly(self, tmp_path):
        queue = DurableQueue(str(tmp_path / "work.sqlite3"))
        try:
            assert queue.apply({"w1": work_entry("w1"), "w2": work_entry("w2")})
            live = queue.stats()
            assert live["pending_entries"] == 2
            assert live["payload_bytes"] > 0

            assert queue.apply({"w1": None})
            assert queue.stats()["pending_entries"] == 1

            assert queue.recount()["pending_entries"] == 1
            assert queue.stats()["pending_entries"] == 1
            assert queue.stats()["payload_bytes"] == queue.recount()["payload_bytes"]
        finally:
            queue.close()

    def test_stats_survive_a_rejected_batch(self, tmp_path):
        queue = DurableQueue(str(tmp_path / "work.sqlite3"),
                             max_entries=1, max_bytes=64 * 1024 * 1024)
        try:
            assert queue.apply({"w1": work_entry("w1")})
            before = queue.stats()
            # Second entry exceeds the one-entry budget: rejected, no partial
            # write, and the live counters must not drift.
            assert queue.apply({"w2": work_entry("w2")}) is False
            assert queue.stats()["pending_entries"] == before["pending_entries"]
            assert queue.recount()["pending_entries"] == before["pending_entries"]
        finally:
            queue.close()

    def test_expiry_releases_the_live_counters(self, tmp_path):
        queue = DurableQueue(str(tmp_path / "work.sqlite3"), ttl_seconds=1)
        try:
            old = datetime.now(timezone.utc).replace(year=2000).isoformat()
            assert queue.apply({"w1": work_entry("w1")})
            assert queue.apply({"w2": work_entry("w2")})
            assert queue.recount()["pending_entries"] == 2
            # Backdate one row and expire it.
            queue._db.execute(
                "UPDATE work SET born=? WHERE id=?", (0.0, "w2"))
            queue._db.commit()
            assert queue.expire() == {"w2"}
            assert queue.stats()["pending_entries"] == 1
            assert queue.stats()["payload_bytes"] == queue.recount()["payload_bytes"]
        finally:
            queue.close()


class TestLedgerCountIsCached:
    def test_count_answers_from_cache_without_opening_a_connection(
            self, tmp_path, monkeypatch):
        queue = DurableLedgerQueue(str(tmp_path / "ledger.sqlite3"), max_pending=10)
        assert queue.enqueue([{"id": 1}]) == 0
        assert queue.count() == 1

        def refuse():
            raise AssertionError("count() opened a connection in the cache window")

        monkeypatch.setattr(queue, "_connect", refuse)
        assert queue.count() == 1
        assert queue.count() == 1

    def test_writes_invalidate_the_cached_capacity(self, tmp_path):
        queue = DurableLedgerQueue(str(tmp_path / "ledger.sqlite3"), max_pending=10)
        assert queue.enqueue([{"id": 1}]) == 0
        assert queue.count() == 1
        assert queue.enqueue([{"id": 2}]) == 0
        assert queue._capacity_cache is None
        assert queue.count() == 2

    def test_the_row_and_byte_bounds_answer_from_one_scan(self, tmp_path, monkeypatch):
        """``admission_block`` is exact, so it must not need its own query."""
        queue = DurableLedgerQueue(
            str(tmp_path / "ledger.sqlite3"), max_pending=2, max_bytes=10_000)
        assert queue.admission_block() is None
        assert queue.enqueue([{"id": 1}]) == 0
        assert queue.admission_block() is None
        assert queue.enqueue([{"id": 2}]) == 0
        # The write cleared the cache; the first probe after it is the one that
        # pays for the scan, and every repeat inside the window is free.
        assert queue.count() == 2

        def refuse():
            raise AssertionError("admission_block opened a connection in the window")

        monkeypatch.setattr(queue, "_connect", refuse)
        assert queue.admission_block() == "rows"
        assert queue.count() == 2


class _ExplodingSpool:
    healthy = True

    def stats(self):
        raise RuntimeError("database is locked")


class _StubBridge:
    enabled = True
    _state_healthy = True
    _durable_memory_checkpoint_healthy = True
    _learning_fence_reason = ""
    nano_profile = "test"
    _durable_queue = _ExplodingSpool()

    def admission_state(self):
        raise RuntimeError("archive lock held")


class TestHealthEndpointSurvivesFailingReads:
    def test_reports_the_error_instead_of_answering_500(self, monkeypatch):
        from fastapi.testclient import TestClient

        from cascade_compression import service

        monkeypatch.setattr(service, "_bridge", _StubBridge())
        response = TestClient(service.app).get("/health")
        # A 500 here is read by the kubelet as a failed probe and restarts an
        # instance whose snapshot and spool are intact.
        assert response.status_code == 200
        body = response.json()
        assert body["status"] == "ok"
        assert "database is locked" in body["classification_queue"]["probe_error"]
        assert body["admission"]["blocked_by"] == ["probe_error"]


class TestArchiveHealthSnapshot:
    def test_does_not_take_the_archive_lock(self):
        archive = MemoryArchive(audit_backpressure=True)
        observed = {}

        def probe():
            observed.update(archive.health_snapshot())

        # store()/to_dict()/consolidate() hold this lock while they run.
        with archive._lock:
            worker = threading.Thread(target=probe)
            worker.start()
            worker.join(5.0)
            blocked = worker.is_alive()
        assert not blocked, "health_snapshot queued behind archive work"
        assert observed["pending"] == 0
        assert observed["admission_closed"] is False

    def test_agrees_with_the_locked_readings(self):
        archive = MemoryArchive(audit_backpressure=True)
        snapshot = archive.health_snapshot()
        locked = archive.audit_capacity()
        assert {key: snapshot[key] for key in locked} == locked
        assert snapshot["admission_closed"] == archive.audit_admission_closed()
