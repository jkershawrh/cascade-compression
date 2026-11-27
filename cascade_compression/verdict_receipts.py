"""Single-consumer durable evidence for processed live ledger entries."""
from contextlib import closing, contextmanager
import json
import os
from pathlib import Path
import sqlite3
from uuid import uuid4

# Retention is bounded by the consumer's own durable watermark, never by wall
# clock. The watermark is the inclusive floor of every future read, so a
# receipt whose entry was written before it can never be looked up again.
# The margin only absorbs clock skew between the ledger's write stamp and this
# consumer's floor, and bounds how much evidence is kept ahead of it.
DEFAULT_MARGIN_MS = 60 * 60 * 1000
MAX_MARGIN_MS = 30 * 24 * 60 * 60 * 1000
PRUNE_BATCH = 4096
PRUNE_MAX_ROWS = 50_000

_BY_WRITTEN = ("CREATE INDEX IF NOT EXISTS receipts_by_written "
               "ON receipts(json_extract(receipt, '$.written_ts'))")


def _bounded(name, default, ceiling):
    try:
        value = int(os.getenv(name, str(default)))
    except (TypeError, ValueError):
        return default
    return min(ceiling, max(0, value))


@contextmanager
def open_store(bridge, scope, *, write=False):
    if not bridge._state_file or bridge._verdict_mode != "strict":
        yield None
        return
    path = Path(bridge._state_file + ".verdict-receipts.sqlite3")
    expected = bridge._verdict_store_id
    created = False
    if not path.exists():
        if expected is not None:
            raise OSError("verdict receipt database missing")
        if not write:
            yield None
            return
        fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_EXCL, 0o600)
        os.close(fd)
        created = True
    mode = "rw" if write else "ro"
    with closing(sqlite3.connect(path.absolute().as_uri() + "?mode=" + mode, uri=True)) as db:
        if write:
            db.execute("PRAGMA synchronous=EXTRA")
        if write and created:
            # Retention only bounds the file if freed pages can be returned.
            # auto_vacuum is a creation-time property; existing stores keep
            # their pages and reuse them, which still stops further growth.
            db.execute("PRAGMA auto_vacuum=INCREMENTAL")
        if write and expected is None:
            with db:
                db.execute("CREATE TABLE IF NOT EXISTS identity (singleton INTEGER PRIMARY KEY CHECK(singleton=1), "
                           "scope TEXT NOT NULL, store_id TEXT NOT NULL)")
                db.execute("INSERT OR IGNORE INTO identity VALUES (1, ?, ?)", (scope, str(uuid4())))
                db.execute("CREATE TABLE IF NOT EXISTS receipts (entry_id TEXT PRIMARY KEY, receipt TEXT NOT NULL)")
        binding = db.execute("SELECT scope, store_id FROM identity WHERE singleton=1").fetchone()
        if not binding or binding[0] != scope or (expected is not None and binding[1] != expected):
            raise ValueError("verdict receipt database binding mismatch")
        db.execute("SELECT entry_id FROM receipts LIMIT 0")
        if write:
            # Pruning is bounded by written_ts, not by rowid: a backfilled
            # entry can land behind an already consumed frontier.
            try:
                db.execute(_BY_WRITTEN)
                db.commit()
            except sqlite3.Error:
                db.rollback()
            bridge._verdict_store_id = binding[1]
        yield db


def lookup(db, entry_id):
    if db is None:
        return None
    row = db.execute("SELECT receipt FROM receipts WHERE entry_id=?", (entry_id,)).fetchone()
    return json.loads(row[0]) if row else None


def append(db, records):
    with db:
        db.executemany("INSERT INTO receipts (entry_id, receipt) VALUES (?, ?)",
                       [(key, json.dumps(value, allow_nan=False)) for key, value in records.items()])


def prune(db, watermark_ms, *, margin_ms=None, max_rows=None):
    """Drop receipts for ledger entries that this consumer can never read again.

    ``watermark_ms`` is the durable crawl floor. Entries written before it are
    outside every future window, so their receipts are dead weight rather than
    evidence. The delete is batched so a store that fell behind drains over
    several polls instead of stalling one.
    """
    if db is None:
        return 0
    if isinstance(watermark_ms, str) and watermark_ms.isdecimal():
        watermark_ms = int(watermark_ms)
    if type(watermark_ms) is not int:
        return 0
    margin = (_bounded("CASCADE_VERDICT_RECEIPT_MARGIN_MS", DEFAULT_MARGIN_MS, MAX_MARGIN_MS)
              if margin_ms is None else max(0, int(margin_ms)))
    cutoff = watermark_ms - margin
    if cutoff <= 0:
        return 0
    limit = (_bounded("CASCADE_VERDICT_RECEIPT_PRUNE_MAX", PRUNE_MAX_ROWS, PRUNE_MAX_ROWS)
             if max_rows is None else max(0, int(max_rows)))
    removed = 0
    while removed < limit:
        batch = min(PRUNE_BATCH, limit - removed)
        with db:
            cursor = db.execute(
                "DELETE FROM receipts WHERE rowid IN (SELECT rowid FROM receipts "
                "WHERE json_extract(receipt, '$.written_ts') < ? LIMIT ?)",
                (cutoff, batch))
        deleted = max(0, cursor.rowcount or 0)
        removed += deleted
        if deleted < batch:
            break
    if removed and db.execute("PRAGMA auto_vacuum").fetchone()[0] == 2:
        db.execute("PRAGMA incremental_vacuum(256)")
    return removed
