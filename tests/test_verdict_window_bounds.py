"""A catch-up must ask for a window the ledger can answer inside its timeout.

The gateway counts the whole requested range before it returns a page, and the
database cancels a statement at 10 s. A single ``watermark → now`` range
therefore returns 500 as soon as the instance is hours behind, the watermark
never advances, and the next request is wider than the one that just failed.
These tests pin the bounded request, and pin that bounding it does not license
skipping a range no row was ever observed in.
"""
import time

import pytest

from cascade_compression import verdict_catchup
from tests.test_durable_gcl_verdicts import ledger, start, verdict  # noqa: F401

SPAN = 4 * 3600 * 1000


def now_ms():
    return int(time.time() * 1000)


def test_behind_catch_up_asks_for_a_bounded_window(start, ledger, monkeypatch):
    monkeypatch.setenv("CASCADE_VERDICT_MAX_SPAN_HOURS", "4")
    b = start()
    floor = now_ms() - 33 * 3600 * 1000
    b._verdict_watermark = floor

    assert not b._poll_gcl_verdicts()
    first = ledger.calls[-1]
    assert int(first["from_ts"]) == floor
    assert int(first["to_ts"]) == floor + SPAN
    assert b.get_stats()["verdict_catchup_error"] == "stale_coverage"
    assert not b.get_stats()["verdict_catchup_complete"]


def test_empty_chunk_does_not_move_the_floor_past_a_late_visible_verdict(start, ledger, monkeypatch):
    """Bounding the window must not become a licence to skip unobserved rows."""
    monkeypatch.setenv("CASCADE_VERDICT_MAX_SPAN_HOURS", "4")
    b = start()
    ts = now_ms() - 3600000
    b._verdict_watermark = ts - 1

    ledger.rows = []
    b._poll_gcl_verdicts()
    assert b._verdict_watermark == ts - 1

    ledger.rows = [verdict("late-visible", ts)]
    assert b._poll_gcl_verdicts()
    assert b._fn_count == 1
    assert b._verdict_watermark == ts


def test_observed_rows_walk_the_floor_through_chunks_to_now(start, ledger, monkeypatch):
    monkeypatch.setenv("CASCADE_VERDICT_MAX_SPAN_HOURS", "4")
    b = start()
    floor = now_ms() - 10 * 3600 * 1000
    b._verdict_watermark = floor
    # A row near the end of each chunk is what earns the next chunk.
    ledger.rows = [verdict(f"row-{hours}", floor + hours * 3600 * 1000)
                   for hours in range(1, 11)]

    windows = []
    for _ in range(10):
        b._poll_gcl_verdicts()
        windows.append((int(ledger.calls[-1]["from_ts"]), int(ledger.calls[-1]["to_ts"])))
        if b.get_stats()["verdict_catchup_complete"]:
            break

    assert b.get_stats()["verdict_catchup_complete"]
    assert b.get_stats()["verdict_catchup_error"] == ""
    assert len(windows) >= 3
    for earlier, later in zip(windows, windows[1:]):
        assert later[0] > earlier[0]
        assert later[0] <= earlier[1]
    for window in windows[:-1]:
        assert window[1] - window[0] == SPAN


def test_a_current_window_is_not_extended_past_now(start, ledger, monkeypatch):
    monkeypatch.setenv("CASCADE_VERDICT_MAX_SPAN_HOURS", "4")
    b = start()
    floor = now_ms() - 5 * 60000
    b._verdict_watermark = floor
    ledger.rows = [verdict("negative", floor + 1000)]

    assert b._poll_gcl_verdicts()
    call = ledger.calls[-1]
    assert int(call["from_ts"]) == floor
    assert now_ms() - int(call["to_ts"]) < 60000
    assert b._verdict_watermark >= floor + 1000


def test_saved_mid_chunk_cursor_keeps_its_window(start, ledger, monkeypatch):
    monkeypatch.setenv("CASCADE_VERDICT_MAX_SPAN_HOURS", "4")
    monkeypatch.setenv("CASCADE_VERDICT_PAGE_SIZE", "1")
    monkeypatch.setenv("CASCADE_VERDICT_MAX_PAGES", "1")
    b = start()
    floor = now_ms() - 33 * 3600 * 1000
    b._verdict_watermark = floor
    ledger.rows = [verdict(k, floor + 10) for k in ("one", "two", "three")]

    assert not b._poll_gcl_verdicts()
    assert b.get_stats()["verdict_catchup_error"] == "page_limit"
    assert b._verdict_watermark == floor
    assert b._verdict_cursor["to_ts"] == floor + SPAN
    resumed = b._verdict_cursor["to_ts"]

    assert not b._poll_gcl_verdicts()
    for call in ledger.calls:
        assert int(call["from_ts"]) == floor
        assert int(call["to_ts"]) == resumed


@pytest.mark.parametrize("value", ["0", "-1", "nan", "inf"])
def test_invalid_span_is_refused(value, monkeypatch):
    monkeypatch.setenv("CASCADE_VERDICT_MAX_SPAN_HOURS", value)

    class Bridge:
        _verdict_watermark = 1
        _verdict_cursor = None

    with pytest.raises(ValueError):
        verdict_catchup._cursor(Bridge())
