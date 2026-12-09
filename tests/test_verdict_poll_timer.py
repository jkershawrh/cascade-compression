"""Catch-up must be able to outrun arrival, and to run without a request.

The 2026-12-09 measurement on the deployed instance: the ledger emitted about
60 verdicts/s while catch-up consumed one page budget (20 pages x 500 rows)
per 300 s promotion cycle, i.e. about 33 rows/s. Every cycle fell further
behind, and a backlog wider than about 11 min could not certify inside the
20 min freshness gate however long it ran. These tests pin the two levers that
remove the coupling: a page budget that can clear a seed window in one poll,
and a poll clock of its own.
"""
import time

import pytest

from cascade_compression.bridge import CascadeBridge
from tests.test_durable_gcl_verdicts import ledger, start, verdict  # noqa: F401


def now_ms():
    return int(time.time() * 1000)


def test_default_page_budget_clears_more_than_the_old_window(start, ledger, monkeypatch):
    """A 15 min seed window is ~108 pages at 500 rows; 20 pages could not hold it."""
    monkeypatch.setenv("CASCADE_VERDICT_PAGE_SIZE", "1")
    b = start()
    ts = now_ms() - 60000
    b._verdict_watermark = ts - 1
    # 64 rows at one row per page is past the old 20-page budget but well
    # inside the raised one, so a single poll must finish the walk.
    ledger.rows = [verdict(f"row-{n}", ts) for n in range(64)]

    assert b._poll_gcl_verdicts()
    assert b._fn_count == 64
    assert b.get_stats()["verdict_catchup_complete"]
    assert b.get_stats()["verdict_catchup_error"] == ""


def test_timer_polls_without_a_request_or_promotion_cycle(start, ledger, monkeypatch):
    monkeypatch.setenv("CASCADE_VERDICT_POLL_INTERVAL_SECONDS", "1")
    b = start()
    b._verdict_watermark = now_ms() - 5000
    ledger.rows = [verdict("negative", b._verdict_watermark + 1)]

    assert b.start_verdict_poll_timer()
    deadline = time.time() + 8
    while time.time() < deadline and not ledger.calls:
        time.sleep(0.05)

    assert ledger.calls, "the timer never polled"
    assert b._fn_count == 1


def test_timer_is_started_once(start, monkeypatch):
    monkeypatch.setenv("CASCADE_VERDICT_POLL_INTERVAL_SECONDS", "1")
    b = start()
    assert b.start_verdict_poll_timer()
    assert b.start_verdict_poll_timer() is False


def test_close_stops_the_timer_without_waiting_out_the_interval(start, ledger, monkeypatch):
    monkeypatch.setenv("CASCADE_VERDICT_POLL_INTERVAL_SECONDS", "10")
    b = start()
    assert b.start_verdict_poll_timer()
    b.close()

    time.sleep(1.2)
    assert ledger.calls == []


def test_timer_is_a_no_op_without_a_ledger(tmp_path, monkeypatch):
    monkeypatch.setenv("CASCADE_STATE_FILE", str(tmp_path / "state.json"))
    b = CascadeBridge(domain="kubernetes", ledger_token="", ledger_url="")
    try:
        assert b.start_verdict_poll_timer() is False
    finally:
        b.close()
