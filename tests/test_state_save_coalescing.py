"""Admission-path snapshots must be paid once per window, not per signal.

Measured on cascade-k8s 2026-12-09: one bridge snapshot is 45.4 MB of JSON /
12.2 MB gzipped (~0.5 s json + ~2.3 s gzip on the node), and the
spool-draining instance rewrote the file 10 times in 20 s. Every one of those
writes came from ``process()`` calling ``_save_state(settle=True)`` per
admitted signal, and the resulting GIL hold starved ``/health`` -- the same
mechanism that got the pod restarted by its liveness probe.

The fix: a ``settle`` write inside ``CASCADE_STATE_SAVE_MIN_INTERVAL_SECONDS``
of the last completed write is coalesced into one trailing clock write. It
still reports True (the bytes will be written), the state is already marked
dirty, and a crash inside the window replays the durable spool -- work can be
redone, never lost. Forced callers keep the strict behaviour.

These tests pin: one write per window on the admission path, strict writes
untouched, the trailing clock actually persisting the coalesced state, the
window being disableable, and a failed write not starting the window.
"""
import time

from cascade_compression.bridge import CascadeBridge


def bridge_env(monkeypatch, tmp_path, *, window="60"):
    monkeypatch.setenv("CASCADE_STATE_FILE", str(tmp_path / "state.json"))
    monkeypatch.setenv("CASCADE_LLM_QUEUE_FILE", str(tmp_path / "work.sqlite3"))
    # Keep the 300 s maintenance tick out of the write counts.
    monkeypatch.setenv("CASCADE_STATE_FLUSH_INTERVAL_SECONDS", "300")
    monkeypatch.setenv("CASCADE_STATE_SAVE_MIN_INTERVAL_SECONDS", window)
    return CascadeBridge()


def counting_writes(monkeypatch, bridge, *, result=True):
    """Replace the writer with a counter so no 45 MB file is produced."""
    calls = []

    def fake():
        calls.append(time.monotonic())
        return result

    monkeypatch.setattr(bridge, "_save_state_locked", fake)
    return calls


def wait(predicate, timeout=5.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return False


def test_admissions_inside_the_window_share_one_write(monkeypatch, tmp_path):
    bridge = bridge_env(monkeypatch, tmp_path)
    try:
        calls = counting_writes(monkeypatch, bridge)
        for _ in range(5):
            bridge._mark_state_dirty()
            assert bridge._save_state(settle=True) is True
        assert len(calls) == 1, calls
        # Deferred bytes are not on disk yet, so the covered generation must
        # not claim them: the trailing clock is what moves ``_saved_gen``.
        assert bridge._saved_gen < bridge._state_gen
        assert bridge._state_save_timer is not None
    finally:
        bridge.close()


def test_forced_writes_are_never_deferred(monkeypatch, tmp_path):
    bridge = bridge_env(monkeypatch, tmp_path)
    try:
        calls = counting_writes(monkeypatch, bridge)
        for _ in range(3):
            bridge._mark_state_dirty()
            assert bridge._save_state() is True
        assert len(calls) == 3, calls
    finally:
        bridge.close()


def test_the_trailing_clock_writes_the_coalesced_state(monkeypatch, tmp_path):
    bridge = bridge_env(monkeypatch, tmp_path, window="0.2")
    try:
        calls = counting_writes(monkeypatch, bridge)
        bridge._mark_state_dirty()
        assert bridge._save_state(settle=True) is True
        assert len(calls) == 1

        bridge._mark_state_dirty()
        assert bridge._save_state(settle=True) is True
        assert len(calls) == 1, "second admission inside the window wrote"

        assert wait(lambda: len(calls) == 2), "trailing clock never wrote"
        assert bridge._saved_gen == bridge._state_gen
        assert bridge._state_save_timer is None
    finally:
        bridge.close()


def test_zero_window_disables_coalescing(monkeypatch, tmp_path):
    bridge = bridge_env(monkeypatch, tmp_path, window="0")
    try:
        calls = counting_writes(monkeypatch, bridge)
        for _ in range(3):
            bridge._mark_state_dirty()
            assert bridge._save_state(settle=True) is True
        assert len(calls) == 3, calls
    finally:
        bridge.close()


def test_a_failed_write_does_not_start_the_window(monkeypatch, tmp_path):
    bridge = bridge_env(monkeypatch, tmp_path)
    try:
        calls = counting_writes(monkeypatch, bridge, result=False)
        bridge._mark_state_dirty()
        assert bridge._save_state(settle=True) is False
        assert len(calls) == 1

        # Same instant, next admission: the failed attempt must not have
        # started a window, so this one writes again.
        assert bridge._save_state(settle=True) is False
        assert len(calls) == 2, calls
    finally:
        bridge.close()


def test_a_failing_snapshot_is_never_deferred(monkeypatch, tmp_path):
    """The window must not put a known-broken snapshot 20 s behind the fence."""
    bridge = bridge_env(monkeypatch, tmp_path)
    try:
        calls = counting_writes(monkeypatch, bridge)
        bridge._mark_state_dirty()
        assert bridge._save_state(settle=True) is True
        assert len(calls) == 1

        # A previous attempt failed (``_save_state_locked`` counts it, does
        # not restart the window). The next admission must retry at once, so
        # the five-failure fence lands immediately instead of up to 100 s
        # later at one attempt per window.
        bridge._save_failures = 1
        bridge._mark_state_dirty()
        assert bridge._save_state(settle=True) is True
        assert len(calls) == 2, calls
        assert bridge._state_saves_deferred == 0
    finally:
        bridge.close()


def test_the_trailing_clock_retries_a_failed_write(monkeypatch, tmp_path):
    """A coalesced write that fails is retried, never just logged."""
    bridge = bridge_env(monkeypatch, tmp_path, window="0.2")
    try:
        results = iter([True, False, True, True])
        calls = []

        def fake():
            calls.append(time.monotonic())
            return next(results)

        monkeypatch.setattr(bridge, "_save_state_locked", fake)
        bridge._mark_state_dirty()
        assert bridge._save_state(settle=True) is True       # strict write
        bridge._mark_state_dirty()
        assert bridge._save_state(settle=True) is True       # coalesced
        assert len(calls) == 1

        assert wait(lambda: len(calls) == 2), "trailing clock never fired"
        # That write failed: the clock re-arms rather than dropping the bytes
        # on the floor, because an instance whose ingress stops has no other
        # caller to write them.
        assert wait(lambda: len(calls) == 3), "failed coalesced write was not retried"
        assert bridge._saved_gen == bridge._state_gen
    finally:
        bridge.close()
