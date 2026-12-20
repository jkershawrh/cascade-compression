"""Bounded consumption of the immutable ledger's GET /api/entries offset pages."""
from datetime import datetime
import hashlib
import json
import logging
import math
import os
import ssl
import time

import httpx

from . import verdict_receipts

log = logging.getLogger(__name__)
MAX_PAGE_SIZE = 500
# One poll must be able to clear a whole seed window: at the measured ~60
# verdicts/s a 15 min window is ~54,000 rows, or 108 pages. The old budget of
# 20 pages capped consumption at 10,000 rows per poll, which could never catch
# up to arrival and could not certify inside MAX_AGE_MS.
MAX_PAGES = 128
MAX_BYTES = 2 * 1024 * 1024
MAX_SEEN = 2000
MAX_AGE_MS = 20 * 60 * 1000
LIVE = "audit.verdict"
AUDITOR = "governed-cognitive-loop"
SOURCE = "gcl-cascade-audit"


class Incomplete(ValueError):
    """A fixed, safe-to-report reason for withholding authority."""


def _limit(name, default):
    try:
        return max(1, min(default, int(os.getenv(name, str(default)))))
    except ValueError:
        return default


def _ms(value):
    if type(value) is int:
        result = value
    elif isinstance(value, str) and 0 < len(value) <= 64:
        if value.isascii() and value.isdecimal():
            result = int(value)
        else:
            dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
            if dt.tzinfo is None:
                raise ValueError("naive timestamp")
            result = int(dt.timestamp() * 1000)
    else:
        raise ValueError("invalid timestamp")
    if not 0 <= result <= int(time.time() * 1000):
        raise ValueError("timestamp out of range")
    return result


def _domain(name):
    name = name.strip().lower()
    return "kubernetes" if name == "k8s" else name


def _scope(bridge):
    identity = [bridge._ledger_url.rstrip("/"), _domain(bridge.domain), bridge._verdict_mode]
    return hashlib.sha256(json.dumps(identity).encode()).hexdigest()


def _bootstrap_floor():
    """Lower bound for a first poll with no watermark.

    A watermark of zero means "never applied a verdict", not "read the whole
    ledger". Asking for the epoch makes the gateway scan its entire history and
    the 15 s client times out, so a freshly created instance never completes
    catch-up and never opens suppression authority. Start from a bounded
    window instead; history older than the window is skipped deliberately.
    """
    hours = float(os.getenv("CASCADE_VERDICT_BOOTSTRAP_HOURS", "0") or "0")
    if not math.isfinite(hours) or hours < 0:
        raise ValueError("invalid CASCADE_VERDICT_BOOTSTRAP_HOURS")
    if hours == 0:
        return 0  # Historical behaviour: a first poll may start at the epoch.
    return int((time.time() - hours * 3600) * 1000)


def _span_ms():
    """Longest range one request may ask for.

    The ledger counts the whole requested range before it returns a page, and
    its database cancels a statement at 10 s. A catch-up that asked for
    ``watermark → now`` therefore failed on an instance that was days behind,
    never committed, and asked for a wider range on the next poll. A bounded
    span makes every request answerable, and the floor still moves only to the
    newest row actually observed, so a late-visible verdict is not skipped.
    """
    hours = float(os.getenv("CASCADE_VERDICT_MAX_SPAN_HOURS", "4") or "0")
    if not math.isfinite(hours) or hours <= 0:
        raise ValueError("invalid CASCADE_VERDICT_MAX_SPAN_HOURS")
    return int(hours * 3600 * 1000)


def _cursor(bridge):
    floor = bridge._verdict_watermark
    floor = _ms(0 if floor is None or floor == "" else floor)
    if floor == 0:
        floor = _bootstrap_floor()
    saved = bridge._verdict_cursor
    if saved is None:
        # A zero floor means "no watermark": the historical behaviour is a
        # request from the epoch to now, and only the bootstrap-hours lever
        # narrows it. Capping that at span hours would ask for a window in
        # 1970 and never move, so the cap applies to a real backlog only.
        now = int(time.time() * 1000)
        return dict(version=1, from_ts=floor,
                    to_ts=now if floor == 0 else min(now, floor + _span_ms()),
                    page_size=_limit("CASCADE_VERDICT_PAGE_SIZE", MAX_PAGE_SIZE),
                    offset=0, total=None, high_ts=floor)
    if not isinstance(saved, dict) or set(saved) != {
        "version", "from_ts", "to_ts", "page_size", "offset", "total", "high_ts"
    }:
        raise ValueError("invalid saved verdict cursor")
    if any(type(saved[k]) is not int for k in saved):
        raise ValueError("invalid saved verdict cursor numbers")
    if (saved["version"] != 1 or saved["from_ts"] != floor
            or not floor <= saved["high_ts"] <= _ms(saved["to_ts"])
            or not 1 <= saved["page_size"] <= MAX_PAGE_SIZE
            or not 0 < saved["offset"] < saved["total"]):
        raise ValueError("invalid saved verdict range or offset")
    return saved


def _check_headers(response, *, require_length=False):
    if response.status_code != 200:
        response.raise_for_status()
        raise ValueError("partial verdict response")
    if response.headers.get("content-encoding", "identity").lower() != "identity":
        raise ValueError("unsupported encoding")
    length = response.headers.get("content-length")
    if require_length or length is not None:
        if not length or not length.isascii() or not length.isdecimal() or int(length) > MAX_BYTES:
            raise ValueError("missing or oversized content length")


def _legacy_headers(response):
    # Historical GET adapters buffer JSON. Bound real HTTP reads before httpx
    # buffers them. The strict integration uses streaming even for chunked HTTP.
    _check_headers(response, require_length=True)
    if "transfer-encoding" in response.headers:
        raise ValueError("legacy reader requires a fixed-length response")


def _read(client, bridge, cursor, headers):
    params = dict(entry_type=LIVE, page_size=str(cursor["page_size"]), from_ts=cursor["from_ts"],
                  to_ts=cursor["to_ts"], include_content_raw="false")
    # The strict page validator requires an int total_count; since ledger
    # v0.3.x the count is opt-in and the response reports null without this
    # flag, which froze catch-up at "incomplete_page" on every poll
    # (verdict_checked_through stuck at 0, watermark unmoved).
    params["include_total_count"] = "true"
    if cursor["offset"]:
        params["page_token"] = str(cursor["offset"])
    url = bridge._ledger_url.rstrip("/") + "/api/entries"
    if bridge._verdict_mode == "legacy":
        response = client.get(url, params=params, headers=headers)
        response.raise_for_status()
        data = response.json()
        if isinstance(data, list):
            data = {"entries": data}
    else:
        params.update(agent_id=AUDITOR, source_id=SOURCE)
        with client.stream("GET", url, params=params, headers=headers) as response:
            _check_headers(response)
            body = bytearray()
            chunks = (response.content,) if response.is_stream_consumed else response.iter_raw()
            for chunk in chunks:
                if len(chunk) > MAX_BYTES - len(body):
                    raise ValueError("oversized verdict page")
                body.extend(chunk)
            data = json.loads(body)
    if not isinstance(data, dict) or not isinstance(data.get("entries"), list):
        raise ValueError("missing verdict page")
    if len(data["entries"]) > cursor["page_size"]:
        raise ValueError("page exceeds requested bound")
    return data


def _string(value):
    if not isinstance(value, str) or not value.strip() or len(value.encode()) > 4096:
        raise ValueError("invalid verdict identity")
    return value


def _apply(bridge, row, cursor, seen, db, pending):
    from .bridge import _BUILTIN_AGENT_NAMES

    legacy = bridge._verdict_mode == "legacy"
    if not isinstance(row, dict):
        raise ValueError("malformed verdict envelope")
    if "entry_type" in row:
        if _string(row["entry_type"]) != LIVE:
            return  # The ledger's entry_type predicate is a prefix match.
    elif not legacy:
        raise ValueError("missing entry type")
    for field, expected in (("agent_id", AUDITOR), ("source_id", SOURCE)):
        if not (legacy and field not in row) and row.get(field) != expected:
            raise ValueError("wrong auditor")
    content = row.get("content")
    if isinstance(content, str):
        content = json.loads(content)
    if not isinstance(content, dict):
        raise ValueError("missing content")
    foreign = False
    if not (legacy and "domain" not in content):
        foreign = _domain(_string(content.get("domain"))) != _domain(bridge.domain)
    key = "" if legacy and "entry_id" not in row else _string(row.get("entry_id"))
    timestamp = row.get("written_ts")
    if timestamp is None and legacy:
        timestamp = row.get("timestamp", row.get("created_at"))
    ts = _ms(timestamp)
    if not cursor["from_ts"] <= ts <= cursor["to_ts"]:
        raise ValueError("verdict outside requested window")
    kind = _string(content.get("subject_type"))
    ref = _string(content.get("decision_ref"))
    result = content.get("verdict")
    if result not in ("FAILS", "SURVIVES"):
        raise ValueError("unknown verdict")
    if foreign:
        return ts
    agent = _string(content.get("original_agent")) if not legacy or result == "FAILS" else ""
    builtin = agent in _BUILTIN_AGENT_NAMES
    if not legacy:
        position = row.get("chain_position")
        if position is not None and (type(position) is not int or not 0 < position < 2**63):
            raise ValueError("invalid chain position")
        receipt = dict(entry_id=key, entry_type=LIVE, agent_id=AUDITOR, source_id=SOURCE,
                       domain=_domain(bridge.domain), decision_ref=ref, subject_type=kind,
                       original_agent=agent, written_ts=ts, verdict=result, chain_position=position)
        for name in ("entry_hash", "correlation_id"):
            value = row.get(name)
            receipt[name] = None if value is None or value == "" else _string(value)
        if result == "SURVIVES":
            receipt["disposition"] = "observed_survives"
        else:
            receipt["disposition"] = "builtin_fails" if builtin else "applied_fails"
        previous = pending.get(key) or verdict_receipts.lookup(db, key)
        if previous is not None:
            if any(previous[k] != v for k, v in receipt.items()):
                raise ValueError("conflicting immutable verdict ID")
            return ts
    elif key and key in seen:
        return ts
    if result == "FAILS":
        if builtin:
            bridge._gcl_builtin_fails += 1
        else:
            bridge._apply_gcl_failure(kind, ref)
    if not legacy:
        receipt["consumed_at_ms"] = int(time.time() * 1000)
        pending[key] = receipt
    if key:
        seen[key] = None
        if len(seen) > MAX_SEEN:
            del seen[next(iter(seen))]
    return ts


def _next_offset(page, cursor):
    total = page.get("total_count")
    token = page.get("next_page_token")
    end = cursor["offset"] + len(page["entries"])
    if (type(total) is not int or end > total
            or token != (str(end) if end < total else "")
            or (token and not page["entries"])
            or any(page.get(k, False) is not False for k in ("stale", "partial", "truncated"))
            or ("has_more" in page and page["has_more"] is not bool(token))):
        raise Incomplete("incomplete_page")
    return end if token else None


def _checkpoint(bridge, cursor, watermark, scope, seen):
    """Publish the cursor; return the floor a snapshot now contains, or None.

    Always strict, and called once per poll rather than once per page. A
    catch-up that is behind walks its whole page budget every cycle, and a
    snapshot per page was the largest writer on cascade-k8s (py-spy
    2026-12-09, image 9444ce9: 65.5 % of samples inside ``_save_state``, the
    dominant stack ``_poll_gcl_verdicts -> poll -> _consume_page ->
    _checkpoint``; one snapshot is 59,131,766 bytes of JSON, ~14.5 MB
    gzipped, ~2 s of GIL).

    This may not ride the coalescing window, for two reasons about what the
    cursor *means* rather than what it costs:

    * advancing it past pages whose effects are not on disk would let a
      restart skip them, and those effects are only recoverable by replay;
    * the EOF it records is the only evidence ``poll`` accepts to open
      suppression authority.
    """
    # Caller holds lifecycle lock, same ordering as all other snapshot writers.
    # Never roll back demotions; retry a failed page from the last durable cursor.
    with bridge._verdict_lock:
        old = (bridge._verdict_cursor, bridge._verdict_watermark,
               bridge._verdict_scope, bridge._verdict_seen_ids)
        bridge._verdict_cursor, bridge._verdict_watermark = cursor, watermark
        bridge._verdict_scope, bridge._verdict_seen_ids = scope, seen
    # Verdict state is not part of the archive fingerprint, so a settle write
    # would be judged redundant without this and skipped: the cursor would be
    # in memory, absent from disk, and a restart would resume from a position
    # this process had already advanced past.
    bridge._mark_state_dirty()
    try:
        if bridge._save_state() is not True:
            raise Incomplete("checkpoint_failed")
    except BaseException:
        with bridge._verdict_lock:
            (bridge._verdict_cursor, bridge._verdict_watermark,
             bridge._verdict_scope, bridge._verdict_seen_ids) = old
        raise
    # A floor may only retire receipts when a snapshot actually contains it.
    # An archive mutation that landed after the write leaves this pending, and
    # the next poll's prune then does the retiring instead.
    return None if bridge._state_save_pending() else watermark


class _Restart(Incomplete):
    """Cardinality moved under an offset walk: drop the offset, keep the floor."""

    def __init__(self, from_ts):
        super().__init__("window_changed")
        self.from_ts = from_ts


def _consume_page(bridge, page, cursor, scope, seen, db, pending):
    """Apply one page; return ``(next_cursor, high_ts)``, None cursor at EOF.

    Nothing is made durable here. The page's effects and receipts belong to
    the poll, and ``_commit`` writes them in one ordered pair, so a poll costs
    a fixed number of snapshots instead of two per page.

    ``seen`` and ``pending`` are carried across pages by the caller. The
    receipt store dedupes durably, but an ID repeated *within* one poll has not
    reached it yet, so both halves have to outlive the page.
    """
    high_ts = cursor["high_ts"]
    failed_ids = set()
    for row in page["entries"]:
        try:
            processed = _apply(bridge, row, cursor, seen, db, pending)
            if processed is not None:
                high_ts = max(high_ts, processed)
        except Exception:
            # Continue with independent negatives. A reused ID on the same
            # malformed page must never mask the failed effect on retry.
            key = row.get("entry_id") if isinstance(row, dict) else None
            failed_ids.add(key if isinstance(key, str) else None)

    if bridge._verdict_mode == "strict" and not bridge._state_file:
        # The effects above are real; there is simply no snapshot that could
        # make them durable. Refuse the acknowledgment rather than publish a
        # receipt nothing backs (see ``_commit``).
        raise Incomplete("state_required")
    for key in failed_ids:
        pending.pop(key, None)
        seen.pop(key, None)
    if failed_ids:
        raise Incomplete("unprocessed_verdict")
    offset = _next_offset(page, cursor)
    if cursor["total"] is not None and page["total_count"] != cursor["total"]:
        # Offset pages have no cross-request snapshot. Changed cardinality
        # invalidates the offset, never the original inclusive floor.
        raise _Restart(cursor["from_ts"])
    if offset is None:
        return None, high_ts
    return (dict(cursor, offset=offset, total=page["total_count"],
                 high_ts=high_ts), high_ts)


def _commit(bridge, cursor, watermark, scope, seen, db, pending):
    """Make one poll's effects and receipts durable, then advance the cursor.

    Ordering is the safety property, not an implementation detail. A receipt
    is the externally readable record that an entry's effect was applied, so
    the snapshot containing that effect must land while the durable cursor
    still points at the pages that produced it. A crash between the two writes
    therefore replays those pages, and the replay re-derives the same receipt:
    ``_apply`` accepts the identical receipt as an idempotent duplicate instead
    of a conflict. Publishing first and saving after would leave a readable
    receipt whose withdrawal a crash -- or a ledger window ageing out before
    the replay -- could still take back.

    Two writes per poll in the worst case, one per poll when a page published
    no receipt (a foreign-domain or legacy page).
    """
    if pending:
        if not bridge._state_file:
            # Nothing can be made durable, so nothing may be published: a
            # receipt is a claim that its withdrawal is on disk.
            raise Incomplete("state_required")
        if bridge._save_state() is not True:
            raise Incomplete("checkpoint_failed")
        verdict_receipts.append(db, pending)
        pending.clear()
    # Always published, even when neither the cursor nor the watermark moved:
    # ``seen`` is the only dedupe record in legacy mode, so an aborted poll
    # still has to record the IDs whose effects it just made durable.
    _prune(db, _checkpoint(bridge, cursor, watermark, scope, seen))


def _prune(db, floor):
    """Retire receipts behind a floor a snapshot actually contains.

    A receipt is the only surviving record that an entry's effect was applied,
    so it may only be retired behind a watermark that is on disk. Pruning to a
    coalesced (not yet written) watermark would delete receipts that a replay
    from the older durable cursor still needs to reproduce. ``_checkpoint``
    returns None in exactly that case, and the next page, EOF or poll prunes.
    """
    if db is None or floor is None:
        return
    try:
        removed = verdict_receipts.prune(db, floor)
    except Exception:
        log.debug("Verdict receipt retention skipped", exc_info=True)
        return
    if removed:
        log.debug("Pruned %d verdict receipt(s) behind watermark %s",
                  removed, floor)


def poll(bridge):
    """One bounded poll. Only a fresh, durably checkpointed strict EOF opens authority."""
    bridge._verdict_poll_running = True
    bridge._verdict_catchup_complete = False
    bridge._verdict_catchup_error = ""
    try:
        strict = bridge._verdict_mode == "strict"
        scope = _scope(bridge)
        if (bridge._verdict_scope is not None and bridge._verdict_scope != scope
                or bridge._verdict_cursor is not None and bridge._verdict_scope is None):
            raise Incomplete("scope_mismatch")
        if strict and not bridge._ledger_token:
            raise Incomplete("authentication_required")
        if bridge._ledger_token and not bridge._ledger_url.startswith("https://"):
            raise Incomplete("https_required")
        cursor = _cursor(bridge)
        # The floor this poll started from. An exhaustively walked window that
        # observes no new verdict cannot advance the floor by observation, and
        # pinning it there would freeze catch-up on any quiet window: the walk
        # proved nothing unconsumed exists below the window's end.
        start_floor = cursor["high_ts"]
        headers = {"Accept-Encoding": "identity"}
        if bridge._ledger_token:
            headers["Authorization"] = "Bearer " + bridge._ledger_token
        hooks = {} if strict else {"response": [_legacy_headers]}
        tls = ssl.create_default_context(cafile=os.getenv("SSL_CERT_FILE") or None)
        with httpx.Client(timeout=15, event_hooks=hooks, trust_env=False, verify=tls) as client, \
                verdict_receipts.open_store(bridge, scope, write=True) as db:
            # Pre-upgrade IDs were stamped before their effects. Only trust IDs
            # saved by this consumer under its own ledger/domain/mode binding.
            seen = dict(bridge._verdict_seen_ids) if bridge._verdict_scope else {}
            pending = {}
            for _ in range(_limit("CASCADE_VERDICT_MAX_PAGES", MAX_PAGES)):
                if bridge._closed:
                    raise Incomplete("closed")
                page = _read(client, bridge, cursor, headers)
                with bridge._lifecycle_lock:
                    if bridge._closed:
                        raise Incomplete("closed")
                    checked_through = cursor["to_ts"]
                    try:
                        cursor, high_ts = _consume_page(
                            bridge, page, cursor, scope, seen, db, pending)
                    except _Restart as restart:
                        # Changed cardinality invalidates the offset, never the
                        # original inclusive floor. The rows already applied in
                        # this poll still have to land.
                        _commit(bridge, None, restart.from_ts,
                                scope, seen, db, pending)
                        raise
                    except Exception:
                        # A refused or malformed page has rows whose effects
                        # were applied. Commit them under a cursor that keeps
                        # the refused page replayable. The working cursor is
                        # that cursor whenever it has advanced past offset 0:
                        # resuming at the failed page. Committing the last
                        # *committed* cursor instead reset the walk to the
                        # window start on every refusal — and a page whose
                        # total_count once exceeded the ledger's count budget
                        # (a dense window's count measured 1.9 s median
                        # against a 2 s budget, null on 9 of 30 requests)
                        # therefore pinned the watermark forever: every poll
                        # restarted from offset 0 and hit the same flake.
                        # Offset 0 itself stays on the last committed cursor
                        # because a saved offset-0 cursor is rejected on
                        # reload.
                        resume = (cursor if cursor and cursor["offset"] > 0
                                  else bridge._verdict_cursor)
                        _commit(bridge, resume, bridge._verdict_watermark,
                                scope, seen, db, pending)
                        raise
                    if cursor is None:
                        # The only evidence that opens suppression authority.
                        # The floor is the newest row actually observed, never
                        # the end of the requested window: a verdict written
                        # with an older timestamp can become visible after this
                        # read, and moving past it would skip it.
                        #
                        # One exception, without which the rule deadlocks: a
                        # *stale* window that was walked to its end and
                        # observed no new verdict pins the floor to itself
                        # forever, because the next poll rebuilds the identical
                        # window. The walk already proved nothing unconsumed
                        # exists below checked_through, so the floor advances
                        # to it. Verdicts written later with older timestamps
                        # inside the skipped range are dropped, exactly as the
                        # legacy path documents: the audit judges continuously
                        # and demotion signals target current behavior. A
                        # fresh window keeps the conservative observed-row
                        # floor unchanged.
                        if (high_ts <= start_floor
                                and int(time.time() * 1000) - checked_through
                                > MAX_AGE_MS):
                            high_ts = checked_through
                        _commit(bridge, None, high_ts, scope, seen, db, pending)
                        if not strict:
                            raise Incomplete("legacy_negative_only")
                        if not 0 <= int(time.time() * 1000) - checked_through <= MAX_AGE_MS:
                            raise Incomplete("stale_coverage")
                        bridge._verdict_checked_through = checked_through
                        bridge._verdict_catchup_complete = True
                        return True
            # Page budget spent. One commit for the whole walk, which is what
            # keeps a permanently-behind catch-up from paying a snapshot per
            # page every cycle.
            _commit(bridge, cursor, cursor["from_ts"], scope, seen, db, pending)
        bridge._verdict_catchup_error = "page_limit"
    except Exception as exc:
        # Never export transport exception text (it can contain tokens/URLs).
        bridge._verdict_catchup_error = str(exc) if isinstance(exc, Incomplete) else type(exc).__name__
        log.debug("Incomplete verdict catch-up (%s)", bridge._verdict_catchup_error)
    finally:
        bridge._verdict_poll_running = False
    return False
