"""Durable state of the Pockymoe event feed, in bridge.db.

Tables are created only when the feed is enabled (POCKYMOE_FEED_TOKEN set), so a
bridge without the feed keeps exactly today's schema. CREATE IF NOT EXISTS is
the whole migration, as for user_mappings and access_requests: an existing
bridge.db gains the tables on the first start with the feed on, and keeps them
(unused) if the feed is turned off again.

  feed_pending  webhook deliveries accepted but not yet enriched. Written in the
                webhook request, before the 200, so a crash or restart never
                loses an event; the feed worker drains it in order.
  feed_events   the log. AUTOINCREMENT: ids are never reused, even after
                pruning, so `head` comes from sqlite_sequence.
  feed_meta     `epoch`, created once with the log.

It shares the Storage connection and lock: every call is a short local query.
"""
from __future__ import annotations

import json
import secrets
import time
from dataclasses import dataclass

from .storage import Storage

FEED_SCHEMA = """
CREATE TABLE IF NOT EXISTS feed_events (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    key        TEXT NOT NULL UNIQUE,     -- 'plane:<X-Plane-Delivery>' (stable across replays)
    work_item  TEXT,                     -- Plane work item id
    identifier TEXT,                     -- upper-case PROJ-12, for /pockymoe/feed/latest
    created_at REAL NOT NULL,            -- when appended (retention)
    body       TEXT NOT NULL             -- event JSON without "id"
);
CREATE INDEX IF NOT EXISTS feed_events_identifier ON feed_events (identifier, id);
CREATE INDEX IF NOT EXISTS feed_events_work_item ON feed_events (work_item, id);
CREATE INDEX IF NOT EXISTS feed_events_created ON feed_events (created_at);
CREATE TABLE IF NOT EXISTS feed_pending (
    seq         INTEGER PRIMARY KEY AUTOINCREMENT,
    key         TEXT NOT NULL UNIQUE,
    payload     TEXT NOT NULL,           -- trimmed webhook body
    received_at REAL NOT NULL,
    attempts    INTEGER NOT NULL DEFAULT 0,
    last_error  TEXT
);
CREATE TABLE IF NOT EXISTS feed_meta (
    name  TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
"""

RETAIN_SECONDS = 14 * 86400
RETAIN_COUNT = 20000


@dataclass(frozen=True)
class Pending:
    seq: int
    key: str
    payload: dict
    received_at: float
    attempts: int


@dataclass(frozen=True)
class Bounds:
    head: int  # largest id ever assigned, 0 when none
    oldest: int  # smallest retained id, head + 1 when empty
    epoch: str


class FeedStore:
    def __init__(self, store: Storage):
        self._store = store
        self._db = store._db
        self._lock = store._lock
        with self._lock:
            self._db.executescript(FEED_SCHEMA)
            row = self._db.execute("SELECT value FROM feed_meta WHERE name = 'epoch'").fetchone()
            if row is None:
                epoch = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()) + "-" + secrets.token_hex(2)
                self._db.execute("INSERT INTO feed_meta (name, value) VALUES ('epoch', ?)", (epoch,))
                self.epoch = epoch
            else:
                self.epoch = row[0]

    # ---- pending queue ---------------------------------------------------
    def add_pending(self, key: str, payload: dict) -> bool:
        with self._lock:
            cur = self._db.execute(
                "INSERT OR IGNORE INTO feed_pending (key, payload, received_at) VALUES (?, ?, ?)",
                (key, json.dumps(payload, separators=(",", ":")), time.time()),
            )
            return cur.rowcount == 1

    def next_pending(self) -> Pending | None:
        with self._lock:
            row = self._db.execute(
                "SELECT seq, key, payload, received_at, attempts FROM feed_pending ORDER BY seq LIMIT 1"
            ).fetchone()
        if row is None:
            return None
        try:
            payload = json.loads(row["payload"])
        except ValueError:
            payload = {}
        return Pending(row["seq"], row["key"], payload, row["received_at"], row["attempts"])

    def pending_count(self) -> int:
        with self._lock:
            return self._db.execute("SELECT COUNT(*) FROM feed_pending").fetchone()[0]

    def note_failure(self, seq: int, error: str) -> None:
        with self._lock:
            self._db.execute(
                "UPDATE feed_pending SET attempts = attempts + 1, last_error = ? WHERE seq = ?", (error[:500], seq)
            )

    def drop_pending(self, seq: int) -> None:
        with self._lock:
            self._db.execute("DELETE FROM feed_pending WHERE seq = ?", (seq,))

    # ---- log -----------------------------------------------------------------
    def append(self, seq: int | None, key: str, event: dict) -> int | None:
        """Append `event` and remove its pending row in one transaction.
        Returns the new id, or None if an event with this key already exists."""
        wi = event.get("workItem") or {}
        body = json.dumps(event, separators=(",", ":"), ensure_ascii=False)
        ident = wi.get("identifier")
        with self._lock:
            self._db.execute("BEGIN IMMEDIATE")
            try:
                cur = self._db.execute(
                    "INSERT OR IGNORE INTO feed_events (key, work_item, identifier, created_at, body) VALUES (?, ?, ?, ?, ?)",
                    (key, wi.get("id"), ident.upper() if isinstance(ident, str) else None, time.time(), body),
                )
                new_id = cur.lastrowid if cur.rowcount == 1 else None
                if seq is not None:
                    self._db.execute("DELETE FROM feed_pending WHERE seq = ?", (seq,))
                self._db.execute("COMMIT")
            except BaseException:
                self._db.execute("ROLLBACK")
                raise
        return new_id

    def _head_locked(self) -> int:
        row = self._db.execute("SELECT seq FROM sqlite_sequence WHERE name = 'feed_events'").fetchone()
        return int(row[0]) if row else 0

    def bounds(self) -> Bounds:
        with self._lock:
            head = self._head_locked()
            oldest = self._db.execute("SELECT MIN(id) FROM feed_events").fetchone()[0]
        return Bounds(head=head, oldest=int(oldest) if oldest is not None else head + 1, epoch=self.epoch)

    def page(self, after: int, limit: int) -> tuple[list[dict], bool]:
        """Up to `limit` events with id > after, ascending, and whether more exist."""
        if limit <= 0:
            return [], False
        with self._lock:
            rows = self._db.execute(
                "SELECT id, body FROM feed_events WHERE id > ? ORDER BY id LIMIT ?", (after, limit + 1)
            ).fetchall()
        events = [_event(r) for r in rows[:limit]]
        return events, len(rows) > limit

    def latest(self, identifier: str) -> dict | None:
        with self._lock:
            row = self._db.execute(
                "SELECT id, body FROM feed_events WHERE identifier = ? ORDER BY id DESC LIMIT 1",
                (identifier.strip().upper(),),
            ).fetchone()
        return _event(row) if row else None

    def latest_for_work_item(self, work_item_id: str) -> dict | None:
        with self._lock:
            row = self._db.execute(
                "SELECT id, body FROM feed_events WHERE work_item = ? ORDER BY id DESC LIMIT 1", (work_item_id,)
            ).fetchone()
        return _event(row) if row else None

    def prune(self, now: float | None = None) -> int:
        """Delete events older than RETAIN_SECONDS that are also outside the
        newest RETAIN_COUNT."""
        now = time.time() if now is None else now
        with self._lock:
            cur = self._db.execute(
                "DELETE FROM feed_events WHERE created_at < ? AND id <= "
                "(SELECT id FROM feed_events ORDER BY id DESC LIMIT 1 OFFSET ?)",
                (now - RETAIN_SECONDS, RETAIN_COUNT),
            )
            return cur.rowcount


def _event(row) -> dict:
    try:
        event = json.loads(row["body"])
    except ValueError:
        event = {}
    return {"id": int(row["id"]), **event}
