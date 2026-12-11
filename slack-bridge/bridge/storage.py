"""SQLite state (stdlib sqlite3, WAL). One connection guarded by a lock; every
call is a short local query, so it is used directly from async code."""
from __future__ import annotations

import json
import secrets
import sqlite3
import threading
import time
from dataclasses import dataclass
from pathlib import Path

from cryptography.fernet import Fernet, InvalidToken

SCHEMA = """
CREATE TABLE IF NOT EXISTS seen_events (
    source   TEXT NOT NULL,              -- 'plane' (X-Plane-Delivery) | 'slack' (event_id)
    event_id TEXT NOT NULL,
    seen_at  REAL NOT NULL,
    PRIMARY KEY (source, event_id)
);
CREATE TABLE IF NOT EXISTS users (
    slack_user_id       TEXT PRIMARY KEY,
    plane_user_id       TEXT,            -- effective Plane member: personal token, else manual mapping, else email
    dm_enabled          INTEGER NOT NULL DEFAULT 0,
    token_enc           BLOB,            -- Fernet-encrypted personal Plane API token
    token_plane_user_id TEXT,
    updated_at          REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS users_plane ON users (plane_user_id);
-- Admin-managed Slack user -> Plane member, for people whose emails differ.
-- Added after the first release; CREATE IF NOT EXISTS is the whole migration,
-- so an existing bridge.db gains the table on the next start and keeps its data.
CREATE TABLE IF NOT EXISTS user_mappings (
    slack_user_id TEXT PRIMARY KEY,
    plane_user_id TEXT NOT NULL,
    created_by    TEXT,                  -- Slack user id of the admin, or 'bootstrap'
    created_at    REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS user_mappings_plane ON user_mappings (plane_user_id);
-- Self-service access requests (same migration approach: a new table).
-- One row per Slack user; submitting again replaces it under a new request_id,
-- which is what admin buttons carry so an old button cannot act on a newer request.
CREATE TABLE IF NOT EXISTS access_requests (
    slack_user_id TEXT PRIMARY KEY,
    request_id    TEXT NOT NULL,
    email         TEXT NOT NULL,         -- lower-cased email the person signs in to Plane with
    note          TEXT,
    status        TEXT NOT NULL CHECK (status IN ('pending', 'approved', 'active', 'denied', 'revoked')),
    role          INTEGER,               -- workspace role chosen at approval (15 member, 5 guest)
    project_ids   TEXT,                  -- JSON list of projects to add the person to
    invitation_id TEXT,                  -- Plane workspace invitation the bridge created, if any
    decided_by    TEXT,                  -- Slack user id of the admin who approved/denied/revoked
    plane_user_id TEXT,                  -- set when active
    admin_msgs    TEXT,                  -- JSON [[channel, ts], ...] of the DMs sent to admins
    created_at    REAL NOT NULL,
    updated_at    REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS access_requests_status ON access_requests (status);
CREATE TABLE IF NOT EXISTS thread_links (
    channel    TEXT NOT NULL,
    thread_ts  TEXT NOT NULL,
    project_id TEXT NOT NULL,
    issue_id   TEXT NOT NULL,
    sync       INTEGER NOT NULL DEFAULT 0,
    card_ts    TEXT,                     -- ts of the card the bridge posted in the thread
    created_by TEXT,
    created_at REAL NOT NULL,
    PRIMARY KEY (channel, thread_ts)
);
CREATE INDEX IF NOT EXISTS thread_links_issue ON thread_links (issue_id);
CREATE TABLE IF NOT EXISTS comment_map (
    plane_comment_id TEXT NOT NULL,
    channel          TEXT NOT NULL,
    ts               TEXT NOT NULL,
    project_id       TEXT NOT NULL,
    issue_id         TEXT NOT NULL,
    origin           TEXT NOT NULL CHECK (origin IN ('slack', 'plane')),
    via              TEXT,               -- origin=slack: 'bot' or the Slack user whose token wrote it
    created_at       REAL NOT NULL,
    PRIMARY KEY (plane_comment_id, channel, ts)
);
CREATE INDEX IF NOT EXISTS comment_map_msg ON comment_map (channel, ts);
CREATE INDEX IF NOT EXISTS comment_map_issue ON comment_map (issue_id);
CREATE TABLE IF NOT EXISTS project_channels (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    project_id TEXT NOT NULL,
    channel    TEXT NOT NULL,
    on_created INTEGER NOT NULL DEFAULT 1,
    on_state   INTEGER NOT NULL DEFAULT 1,
    on_comment INTEGER NOT NULL DEFAULT 1,
    on_done    INTEGER NOT NULL DEFAULT 1,
    created_by TEXT,
    created_at REAL NOT NULL,
    UNIQUE (project_id, channel)
);
-- Slack bug triage (triage.py). Same migration approach: new tables only.
-- Channels a Plane workspace admin turned triage on for (TRIAGE_CHANNELS adds more).
CREATE TABLE IF NOT EXISTS triage_channels (
    channel    TEXT PRIMARY KEY,
    created_by TEXT,
    created_at REAL NOT NULL
);
-- One row per reported Slack message. `ref` (team:channel:ts) is what Pockymoe
-- puts in the work item's external_id; issue_id is set once the report is linked.
CREATE TABLE IF NOT EXISTS slack_reports (
    ref        TEXT PRIMARY KEY,
    team_id    TEXT NOT NULL,
    channel    TEXT NOT NULL,
    ts         TEXT NOT NULL,
    thread_ts  TEXT,                     -- set when the report is itself a thread reply
    reporter   TEXT,                     -- Slack user id
    trigger    TEXT NOT NULL,            -- 'bug' | 'feature' | 'followup' (rev 4 rows: 'bug_tag' | 'mention')
    created_at REAL NOT NULL,
    project_id TEXT,
    issue_id   TEXT,
    linked_at  REAL,
    UNIQUE (channel, ts)
);
CREATE INDEX IF NOT EXISTS slack_reports_unlinked ON slack_reports (issue_id, created_at);
CREATE INDEX IF NOT EXISTS slack_reports_reporter ON slack_reports (reporter, created_at);
CREATE INDEX IF NOT EXISTS slack_reports_channel ON slack_reports (channel, created_at);
-- A follow-up (FEED.md revision 5) is a slack_reports row with trigger 'followup'
-- (so it shares the de-duplication, the flood limits and pruning) plus this row:
-- the report whose thread it is in, and when it got the recorded reaction.
CREATE TABLE IF NOT EXISTS slack_followups (
    ref         TEXT PRIMARY KEY,        -- slack_reports.ref of the follow-up itself
    parent_ref  TEXT NOT NULL,           -- slack_reports.ref of the report
    recorded_at REAL
);
CREATE INDEX IF NOT EXISTS slack_followups_parent ON slack_followups (parent_ref, recorded_at);
-- Nightly digest of a project -> channel mapping (schedule.py); no row = off.
CREATE TABLE IF NOT EXISTS digest_settings (
    mapping_id   INTEGER PRIMARY KEY,     -- project_channels.id
    enabled      INTEGER NOT NULL DEFAULT 0,
    cron         TEXT NOT NULL,
    tz           TEXT NOT NULL,
    state_groups TEXT NOT NULL,           -- comma-separated Plane state groups
    at_channel   INTEGER NOT NULL DEFAULT 0,
    max_items    INTEGER NOT NULL,
    last_run_at  REAL,                    -- the scheduled minute last sent (or when it was turned on)
    updated_by   TEXT,
    updated_at   REAL NOT NULL
);
-- Stale work item reminders sent: at most one per Plane member and work item per 7 days.
CREATE TABLE IF NOT EXISTS stale_reminders (
    plane_user_id TEXT NOT NULL,
    issue_id      TEXT NOT NULL,
    sent_at       REAL NOT NULL,
    PRIMARY KEY (plane_user_id, issue_id)
);
CREATE TABLE IF NOT EXISTS schedule_state (
    name  TEXT PRIMARY KEY,
    value REAL NOT NULL
);
"""

DIGEST_DEFAULT_CRON = "0 22 * * *"
DIGEST_DEFAULT_TZ = "America/Toronto"
DIGEST_DEFAULT_GROUPS = ("backlog", "unstarted", "started")
DIGEST_DEFAULT_MAX = 20
DIGEST_MAX_ITEMS = 50

EVENT_TOGGLES = ("on_created", "on_state", "on_comment", "on_done")


@dataclass(frozen=True)
class ThreadLink:
    channel: str
    thread_ts: str
    project_id: str
    issue_id: str
    sync: bool
    card_ts: str | None


@dataclass(frozen=True)
class CommentRef:
    plane_comment_id: str
    channel: str
    ts: str
    project_id: str
    issue_id: str
    origin: str  # 'slack' | 'plane'
    via: str | None


@dataclass(frozen=True)
class UserRow:
    slack_user_id: str
    plane_user_id: str | None
    dm_enabled: bool
    has_token: bool
    token_plane_user_id: str | None


@dataclass(frozen=True)
class ManualMapping:
    slack_user_id: str
    plane_user_id: str
    created_by: str | None


@dataclass(frozen=True)
class AccessRequest:
    slack_user_id: str
    request_id: str
    email: str
    note: str | None
    status: str  # pending | approved (waiting for first sign-in) | active | denied | revoked
    role: int | None
    project_ids: tuple[str, ...]
    invitation_id: str | None
    decided_by: str | None
    plane_user_id: str | None
    admin_msgs: tuple[tuple[str, str], ...]
    updated_at: float

    @property
    def ref(self) -> str:
        """What admin buttons carry: the Slack user and this exact request."""
        return f"{self.slack_user_id}:{self.request_id}"


@dataclass(frozen=True)
class ProjectChannel:
    id: int
    project_id: str
    channel: str
    on_created: bool
    on_state: bool
    on_comment: bool
    on_done: bool


FOLLOWUP = "followup"


@dataclass(frozen=True)
class SlackReport:
    ref: str
    team_id: str
    channel: str
    ts: str
    thread_ts: str | None
    reporter: str | None
    trigger: str
    created_at: float
    project_id: str | None
    issue_id: str | None

    @property
    def thread(self) -> str:
        """The Slack thread the report lives in (its own ts for a top-level message)."""
        return self.thread_ts or self.ts

    @property
    def is_followup(self) -> bool:
        return self.trigger == FOLLOWUP


@dataclass(frozen=True)
class DigestSettings:
    mapping_id: int
    enabled: bool = False
    cron: str = DIGEST_DEFAULT_CRON
    tz: str = DIGEST_DEFAULT_TZ
    state_groups: tuple[str, ...] = DIGEST_DEFAULT_GROUPS
    at_channel: bool = False
    max_items: int = DIGEST_DEFAULT_MAX
    last_run_at: float | None = None


class Storage:
    def __init__(self, path: Path | str, encryption_key: str):
        self._fernet = Fernet(encryption_key.encode() if isinstance(encryption_key, str) else encryption_key)
        if str(path) != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        self._db = sqlite3.connect(str(path), check_same_thread=False, isolation_level=None)
        self._db.row_factory = sqlite3.Row
        self._lock = threading.Lock()
        self._db.execute("PRAGMA journal_mode=WAL")
        self._db.execute("PRAGMA synchronous=NORMAL")
        self._db.execute("PRAGMA busy_timeout=5000")
        self._db.executescript(SCHEMA)

    def close(self) -> None:
        with self._lock:
            self._db.close()

    def _exec(self, sql: str, params: tuple = ()) -> sqlite3.Cursor:
        with self._lock:
            return self._db.execute(sql, params)

    def _all(self, sql: str, params: tuple = ()) -> list[sqlite3.Row]:
        with self._lock:
            return self._db.execute(sql, params).fetchall()

    def _one(self, sql: str, params: tuple = ()) -> sqlite3.Row | None:
        with self._lock:
            return self._db.execute(sql, params).fetchone()

    # ---- idempotency -------------------------------------------------
    def mark_seen(self, source: str, event_id: str) -> bool:
        """Record a delivery/event id. Returns False if it was already seen."""
        cur = self._exec(
            "INSERT OR IGNORE INTO seen_events (source, event_id, seen_at) VALUES (?, ?, ?)",
            (source, event_id, time.time()),
        )
        return cur.rowcount == 1

    def prune_seen(self, max_age_seconds: float = 7 * 86400) -> int:
        cur = self._exec("DELETE FROM seen_events WHERE seen_at < ?", (time.time() - max_age_seconds,))
        return cur.rowcount

    # ---- users -------------------------------------------------------
    def _touch_user(self, slack_user_id: str) -> None:
        self._exec(
            "INSERT OR IGNORE INTO users (slack_user_id, updated_at) VALUES (?, ?)",
            (slack_user_id, time.time()),
        )

    def get_user(self, slack_user_id: str) -> UserRow | None:
        row = self._one("SELECT * FROM users WHERE slack_user_id = ?", (slack_user_id,))
        return self._user(row) if row else None

    @staticmethod
    def _user(row: sqlite3.Row) -> UserRow:
        return UserRow(
            slack_user_id=row["slack_user_id"],
            plane_user_id=row["plane_user_id"],
            dm_enabled=bool(row["dm_enabled"]),
            has_token=row["token_enc"] is not None,
            token_plane_user_id=row["token_plane_user_id"],
        )

    def set_plane_user(self, slack_user_id: str, plane_user_id: str | None) -> None:
        self._touch_user(slack_user_id)
        self._exec(
            "UPDATE users SET plane_user_id = ?, updated_at = ? WHERE slack_user_id = ?",
            (plane_user_id, time.time(), slack_user_id),
        )

    def set_dm_enabled(self, slack_user_id: str, enabled: bool) -> None:
        self._touch_user(slack_user_id)
        self._exec(
            "UPDATE users SET dm_enabled = ?, updated_at = ? WHERE slack_user_id = ?",
            (1 if enabled else 0, time.time(), slack_user_id),
        )

    def set_token(self, slack_user_id: str, token: str, plane_user_id: str) -> None:
        self._touch_user(slack_user_id)
        self._exec(
            "UPDATE users SET token_enc = ?, token_plane_user_id = ?, plane_user_id = ?, updated_at = ? "
            "WHERE slack_user_id = ?",
            (self._fernet.encrypt(token.encode()), plane_user_id, plane_user_id, time.time(), slack_user_id),
        )

    def clear_token(self, slack_user_id: str) -> None:
        self._exec(
            "UPDATE users SET token_enc = NULL, token_plane_user_id = NULL, updated_at = ? WHERE slack_user_id = ?",
            (time.time(), slack_user_id),
        )

    def get_token(self, slack_user_id: str) -> str | None:
        row = self._one("SELECT token_enc FROM users WHERE slack_user_id = ?", (slack_user_id,))
        if not row or row["token_enc"] is None:
            return None
        try:
            return self._fernet.decrypt(row["token_enc"]).decode()
        except InvalidToken:
            return None  # ENCRYPTION_KEY changed; treat as not connected

    def slack_users_for_plane_user(self, plane_user_id: str, *, dm_only: bool = False) -> list[str]:
        """Slack users whose effective Plane identity is this member. Reads
        users.plane_user_id, which resolve(), set_token() and the manual
        mapping calls below all keep current."""
        sql = "SELECT slack_user_id FROM users WHERE plane_user_id = ?"
        if dm_only:
            sql += " AND dm_enabled = 1"
        return [r["slack_user_id"] for r in self._all(sql + " ORDER BY slack_user_id", (plane_user_id,))]

    # ---- manual user mappings (admin-managed) -------------------------
    def set_manual_mapping(self, slack_user_id: str, plane_user_id: str, *, created_by: str | None) -> None:
        """Map a Slack user to a Plane member. Takes effect at once for
        Plane -> Slack lookups, also for a user the bridge has never seen:
        their users row is created here. A connected personal token keeps
        precedence, so the effective identity of such a user is left alone."""
        now = time.time()
        with self._lock:
            self._db.execute("BEGIN IMMEDIATE")
            try:
                self._db.execute(
                    "INSERT INTO user_mappings (slack_user_id, plane_user_id, created_by, created_at) "
                    "VALUES (?, ?, ?, ?) ON CONFLICT (slack_user_id) DO UPDATE SET "
                    "plane_user_id = excluded.plane_user_id, created_by = excluded.created_by, "
                    "created_at = excluded.created_at",
                    (slack_user_id, plane_user_id, created_by, now),
                )
                self._db.execute(
                    "INSERT OR IGNORE INTO users (slack_user_id, updated_at) VALUES (?, ?)", (slack_user_id, now)
                )
                self._db.execute(
                    "UPDATE users SET plane_user_id = ?, updated_at = ? WHERE slack_user_id = ? AND token_enc IS NULL",
                    (plane_user_id, now, slack_user_id),
                )
                self._db.execute("COMMIT")
            except BaseException:
                self._db.execute("ROLLBACK")
                raise

    def delete_manual_mapping(self, slack_user_id: str) -> bool:
        """Remove a mapping. Returns False if there was none. The effective
        identity it provided is cleared; the next resolve() restores an email
        match if there is one."""
        with self._lock:
            self._db.execute("BEGIN IMMEDIATE")
            try:
                cur = self._db.execute("DELETE FROM user_mappings WHERE slack_user_id = ?", (slack_user_id,))
                if cur.rowcount:
                    self._db.execute(
                        "UPDATE users SET plane_user_id = NULL, updated_at = ? "
                        "WHERE slack_user_id = ? AND token_enc IS NULL",
                        (time.time(), slack_user_id),
                    )
                self._db.execute("COMMIT")
            except BaseException:
                self._db.execute("ROLLBACK")
                raise
        return cur.rowcount == 1

    @staticmethod
    def _manual(row: sqlite3.Row) -> ManualMapping:
        return ManualMapping(
            slack_user_id=row["slack_user_id"], plane_user_id=row["plane_user_id"], created_by=row["created_by"]
        )

    def get_manual_mapping(self, slack_user_id: str) -> ManualMapping | None:
        row = self._one("SELECT * FROM user_mappings WHERE slack_user_id = ?", (slack_user_id,))
        return self._manual(row) if row else None

    def list_manual_mappings(self) -> list[ManualMapping]:
        return [self._manual(r) for r in self._all("SELECT * FROM user_mappings ORDER BY created_at, slack_user_id")]

    # ---- thread links ------------------------------------------------
    def link_thread(
        self,
        channel: str,
        thread_ts: str,
        project_id: str,
        issue_id: str,
        *,
        sync: bool,
        card_ts: str | None = None,
        created_by: str | None = None,
    ) -> None:
        """One thread links to one work item; linking again re-points the thread."""
        self._exec(
            "INSERT INTO thread_links (channel, thread_ts, project_id, issue_id, sync, card_ts, created_by, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT (channel, thread_ts) DO UPDATE SET project_id = excluded.project_id, "
            "issue_id = excluded.issue_id, sync = excluded.sync, card_ts = excluded.card_ts, "
            "created_by = excluded.created_by, created_at = excluded.created_at",
            (channel, thread_ts, project_id, issue_id, 1 if sync else 0, card_ts, created_by, time.time()),
        )

    @staticmethod
    def _link(row: sqlite3.Row) -> ThreadLink:
        return ThreadLink(
            channel=row["channel"],
            thread_ts=row["thread_ts"],
            project_id=row["project_id"],
            issue_id=row["issue_id"],
            sync=bool(row["sync"]),
            card_ts=row["card_ts"],
        )

    def get_link(self, channel: str, thread_ts: str) -> ThreadLink | None:
        row = self._one("SELECT * FROM thread_links WHERE channel = ? AND thread_ts = ?", (channel, thread_ts))
        return self._link(row) if row else None

    def unlink_thread(self, channel: str, thread_ts: str) -> None:
        self._exec("DELETE FROM thread_links WHERE channel = ? AND thread_ts = ?", (channel, thread_ts))

    def link_by_card(self, channel: str, card_ts: str) -> ThreadLink | None:
        row = self._one("SELECT * FROM thread_links WHERE channel = ? AND card_ts = ?", (channel, card_ts))
        return self._link(row) if row else None

    def set_card(self, channel: str, thread_ts: str, card_ts: str | None) -> None:
        self._exec(
            "UPDATE thread_links SET card_ts = ? WHERE channel = ? AND thread_ts = ?", (card_ts, channel, thread_ts)
        )

    def links_for_issue(self, issue_id: str) -> list[ThreadLink]:
        return [self._link(r) for r in self._all("SELECT * FROM thread_links WHERE issue_id = ?", (issue_id,))]

    def synced_issues(self, since: float, limit: int) -> list[tuple[str, str]]:
        """(project_id, issue_id) of synced links that have mirrored Plane comments newer than `since`."""
        rows = self._all(
            "SELECT DISTINCT l.project_id, l.issue_id FROM thread_links l "
            "JOIN comment_map c ON c.issue_id = l.issue_id AND c.channel = l.channel "
            "WHERE l.sync = 1 AND c.origin = 'plane' AND c.created_at >= ? "
            "ORDER BY c.created_at DESC LIMIT ?",
            (since, limit),
        )
        return [(r["project_id"], r["issue_id"]) for r in rows]

    # ---- comment map (loop prevention + edit/delete sync) ------------
    def map_comment(
        self,
        plane_comment_id: str,
        channel: str,
        ts: str,
        *,
        project_id: str,
        issue_id: str,
        origin: str,
        via: str | None = None,
    ) -> None:
        self._exec(
            "INSERT OR REPLACE INTO comment_map "
            "(plane_comment_id, channel, ts, project_id, issue_id, origin, via, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (plane_comment_id, channel, ts, project_id, issue_id, origin, via, time.time()),
        )

    @staticmethod
    def _ref(row: sqlite3.Row) -> CommentRef:
        return CommentRef(
            plane_comment_id=row["plane_comment_id"],
            channel=row["channel"],
            ts=row["ts"],
            project_id=row["project_id"],
            issue_id=row["issue_id"],
            origin=row["origin"],
            via=row["via"],
        )

    def comment_for_message(self, channel: str, ts: str) -> CommentRef | None:
        row = self._one("SELECT * FROM comment_map WHERE channel = ? AND ts = ?", (channel, ts))
        return self._ref(row) if row else None

    def messages_for_comment(self, plane_comment_id: str) -> list[CommentRef]:
        return [
            self._ref(r)
            for r in self._all("SELECT * FROM comment_map WHERE plane_comment_id = ?", (plane_comment_id,))
        ]

    def comments_for_issue(self, issue_id: str) -> list[CommentRef]:
        return [self._ref(r) for r in self._all("SELECT * FROM comment_map WHERE issue_id = ?", (issue_id,))]

    def unmap_comment(self, plane_comment_id: str) -> None:
        self._exec("DELETE FROM comment_map WHERE plane_comment_id = ?", (plane_comment_id,))

    # ---- project -> channel notifications ----------------------------
    @staticmethod
    def _pc(row: sqlite3.Row) -> ProjectChannel:
        return ProjectChannel(
            id=row["id"],
            project_id=row["project_id"],
            channel=row["channel"],
            on_created=bool(row["on_created"]),
            on_state=bool(row["on_state"]),
            on_comment=bool(row["on_comment"]),
            on_done=bool(row["on_done"]),
        )

    def list_project_channels(self, project_id: str | None = None) -> list[ProjectChannel]:
        if project_id is None:
            rows = self._all("SELECT * FROM project_channels ORDER BY id")
        else:
            rows = self._all("SELECT * FROM project_channels WHERE project_id = ? ORDER BY id", (project_id,))
        return [self._pc(r) for r in rows]

    def get_project_channel(self, mapping_id: int) -> ProjectChannel | None:
        row = self._one("SELECT * FROM project_channels WHERE id = ?", (mapping_id,))
        return self._pc(row) if row else None

    def save_project_channel(
        self,
        project_id: str,
        channel: str,
        toggles: dict[str, bool],
        *,
        mapping_id: int | None = None,
        created_by: str | None = None,
    ) -> int:
        """Insert or update a mapping. Raises sqlite3.IntegrityError when the
        (project, channel) pair already exists under another id."""
        values = tuple(1 if toggles.get(k, False) else 0 for k in EVENT_TOGGLES)
        if mapping_id is not None:
            self._exec(
                "UPDATE project_channels SET project_id = ?, channel = ?, on_created = ?, on_state = ?, "
                "on_comment = ?, on_done = ? WHERE id = ?",
                (project_id, channel, *values, mapping_id),
            )
            return mapping_id
        cur = self._exec(
            "INSERT INTO project_channels (project_id, channel, on_created, on_state, on_comment, on_done, "
            "created_by, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (project_id, channel, *values, created_by, time.time()),
        )
        return int(cur.lastrowid)

    def delete_project_channel(self, mapping_id: int) -> None:
        self._exec("DELETE FROM project_channels WHERE id = ?", (mapping_id,))
        self._exec("DELETE FROM digest_settings WHERE mapping_id = ?", (mapping_id,))

    # ---- nightly digest settings (per project -> channel mapping) ------
    @staticmethod
    def _digest(row: sqlite3.Row) -> DigestSettings:
        return DigestSettings(
            mapping_id=row["mapping_id"],
            enabled=bool(row["enabled"]),
            cron=row["cron"],
            tz=row["tz"],
            state_groups=tuple(g for g in row["state_groups"].split(",") if g),
            at_channel=bool(row["at_channel"]),
            max_items=int(row["max_items"]),
            last_run_at=row["last_run_at"],
        )

    def get_digest(self, mapping_id: int) -> DigestSettings:
        """The mapping's digest settings; defaults (off) when none were saved."""
        row = self._one("SELECT * FROM digest_settings WHERE mapping_id = ?", (mapping_id,))
        return self._digest(row) if row else DigestSettings(mapping_id=mapping_id)

    def save_digest(self, digest: DigestSettings, *, updated_by: str | None) -> None:
        """Store settings. Turning a digest on (or changing its schedule) starts
        counting from now, so a time already past today is not sent at once."""
        old = self.get_digest(digest.mapping_id)
        restart = digest.enabled and (not old.enabled or old.cron != digest.cron or old.tz != digest.tz)
        last_run = time.time() if restart else old.last_run_at
        self._exec(
            "INSERT OR REPLACE INTO digest_settings (mapping_id, enabled, cron, tz, state_groups, at_channel, "
            "max_items, last_run_at, updated_by, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                digest.mapping_id, 1 if digest.enabled else 0, digest.cron, digest.tz, ",".join(digest.state_groups),
                1 if digest.at_channel else 0, digest.max_items, last_run, updated_by, time.time(),
            ),
        )

    def enabled_digests(self) -> list[DigestSettings]:
        rows = self._all(
            "SELECT d.* FROM digest_settings d JOIN project_channels p ON p.id = d.mapping_id "
            "WHERE d.enabled = 1 ORDER BY d.mapping_id"
        )
        return [self._digest(r) for r in rows]

    def digest_ran(self, mapping_id: int, scheduled_at: float, *, previous: float | None) -> bool:
        """Record a run, only if nothing changed `last_run_at` since it was read
        (compare and set). False: another run, or a settings change, came first."""
        cur = self._exec(
            "UPDATE digest_settings SET last_run_at = ? WHERE mapping_id = ? AND last_run_at IS ?",
            (scheduled_at, mapping_id, previous),
        )
        return cur.rowcount == 1

    # ---- bug triage ------------------------------------------------------
    def triage_channels(self) -> list[str]:
        return [r["channel"] for r in self._all("SELECT channel FROM triage_channels ORDER BY created_at, channel")]

    def add_triage_channel(self, channel: str, *, created_by: str | None) -> bool:
        cur = self._exec(
            "INSERT OR IGNORE INTO triage_channels (channel, created_by, created_at) VALUES (?, ?, ?)",
            (channel, created_by, time.time()),
        )
        return cur.rowcount == 1

    def remove_triage_channel(self, channel: str) -> bool:
        return self._exec("DELETE FROM triage_channels WHERE channel = ?", (channel,)).rowcount == 1

    @staticmethod
    def _report(row: sqlite3.Row) -> SlackReport:
        return SlackReport(
            ref=row["ref"], team_id=row["team_id"], channel=row["channel"], ts=row["ts"], thread_ts=row["thread_ts"],
            reporter=row["reporter"], trigger=row["trigger"], created_at=row["created_at"],
            project_id=row["project_id"], issue_id=row["issue_id"],
        )

    def add_report(
        self, *, ref: str, team_id: str, channel: str, ts: str, thread_ts: str | None, reporter: str | None, trigger: str,
        parent_ref: str | None = None,
    ) -> bool:
        """Record a report, or with `parent_ref` a follow-up in that report's
        thread. False when this message was already recorded."""
        with self._lock:
            self._db.execute("BEGIN IMMEDIATE")
            try:
                cur = self._db.execute(
                    "INSERT OR IGNORE INTO slack_reports (ref, team_id, channel, ts, thread_ts, reporter, trigger, created_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    (ref, team_id, channel, ts, thread_ts, reporter, trigger, time.time()),
                )
                added = cur.rowcount == 1
                if added and parent_ref is not None:
                    self._db.execute(
                        "INSERT OR REPLACE INTO slack_followups (ref, parent_ref, recorded_at) VALUES (?, ?, NULL)",
                        (ref, parent_ref),
                    )
                self._db.execute("COMMIT")
            except BaseException:
                self._db.execute("ROLLBACK")
                raise
        return added

    def get_report(self, ref: str) -> SlackReport | None:
        row = self._one("SELECT * FROM slack_reports WHERE ref = ?", (ref,))
        return self._report(row) if row else None

    def claim_report(self, ref: str, project_id: str, issue_id: str) -> bool:
        """Mark a report linked to a work item. True only for the first caller,
        which then replies in Slack: the single guard against a second reply."""
        cur = self._exec(
            "UPDATE slack_reports SET project_id = ?, issue_id = ?, linked_at = ? WHERE ref = ? AND issue_id IS NULL",
            (project_id, issue_id, time.time(), ref),
        )
        return cur.rowcount == 1

    def recent_reports(self, *, since: float, reporter: str | None = None, channel: str | None = None) -> int:
        """How many reports a Slack user, or a channel, made since then (rate limits)."""
        column, value = ("reporter", reporter) if reporter is not None else ("channel", channel)
        row = self._one(
            f"SELECT COUNT(*) AS n FROM slack_reports WHERE {column} = ? AND created_at >= ?", (value, since)
        )
        return int(row["n"]) if row else 0

    def prune_reports(self, max_age_seconds: float = 30 * 86400) -> int:
        """Forget reports and follow-ups (linked or not) older than this."""
        n = self._exec(
            "DELETE FROM slack_reports WHERE created_at < ?", (time.time() - max_age_seconds,)
        ).rowcount
        self._exec("DELETE FROM slack_followups WHERE ref NOT IN (SELECT ref FROM slack_reports)")
        return n

    def unlinked_reports(self, since: float, limit: int = 200) -> list[SlackReport]:
        """Reports (not follow-ups) still waiting for their work item."""
        rows = self._all(
            "SELECT * FROM slack_reports WHERE issue_id IS NULL AND trigger != ? AND created_at >= ? "
            "ORDER BY created_at LIMIT ?",
            (FOLLOWUP, since, limit),
        )
        return [self._report(r) for r in rows]

    def thread_report(self, channel: str, thread_ts: str) -> SlackReport | None:
        """The recorded report (not a follow-up) in this thread, its root or an
        earlier reply: a linked one first, then the oldest."""
        row = self._one(
            "SELECT * FROM slack_reports WHERE channel = ? AND trigger != ? AND (ts = ? OR thread_ts = ?) "
            "ORDER BY (issue_id IS NULL), created_at, ts LIMIT 1",
            (channel, FOLLOWUP, thread_ts, thread_ts),
        )
        return self._report(row) if row else None

    def followup_parent(self, ref: str) -> SlackReport | None:
        row = self._one(
            "SELECT r.* FROM slack_followups f JOIN slack_reports r ON r.ref = f.parent_ref WHERE f.ref = ?", (ref,)
        )
        return self._report(row) if row else None

    def pending_followups(
        self, *, issue_id: str | None = None, since: float | None = None, limit: int = 200
    ) -> list[tuple[SlackReport, SlackReport]]:
        """(follow-up, its report) pairs without the recorded reaction whose report
        is linked to a work item: for one work item, or all made since `since`."""
        sql = (
            "SELECT f.ref AS fref, p.ref AS pref FROM slack_followups f "
            "JOIN slack_reports r ON r.ref = f.ref JOIN slack_reports p ON p.ref = f.parent_ref "
            "WHERE f.recorded_at IS NULL AND p.issue_id IS NOT NULL"
        )
        params: list = []
        if issue_id is not None:
            sql += " AND p.issue_id = ?"
            params.append(issue_id)
        if since is not None:
            sql += " AND r.created_at >= ?"
            params.append(since)
        sql += " ORDER BY r.created_at LIMIT ?"
        params.append(limit)
        out = []
        for row in self._all(sql, tuple(params)):
            followup, parent = self.get_report(row["fref"]), self.get_report(row["pref"])
            if followup is not None and parent is not None:
                out.append((followup, parent))
        return out

    def mark_followup_recorded(self, ref: str) -> bool:
        """True only for the first caller (webhook or sweep), which then reacts."""
        return self._exec(
            "UPDATE slack_followups SET recorded_at = ? WHERE ref = ? AND recorded_at IS NULL", (time.time(), ref)
        ).rowcount == 1

    # ---- stale reminders -------------------------------------------------
    def reminded_since(self, plane_user_id: str, issue_id: str, since: float) -> bool:
        row = self._one(
            "SELECT 1 FROM stale_reminders WHERE plane_user_id = ? AND issue_id = ? AND sent_at >= ?",
            (plane_user_id, issue_id, since),
        )
        return row is not None

    def note_reminder(self, plane_user_id: str, issue_id: str, at: float | None = None) -> None:
        self._exec(
            "INSERT OR REPLACE INTO stale_reminders (plane_user_id, issue_id, sent_at) VALUES (?, ?, ?)",
            (plane_user_id, issue_id, time.time() if at is None else at),
        )

    def prune_reminders(self, max_age_seconds: float = 30 * 86400) -> int:
        return self._exec("DELETE FROM stale_reminders WHERE sent_at < ?", (time.time() - max_age_seconds,)).rowcount

    def schedule_value(self, name: str) -> float | None:
        row = self._one("SELECT value FROM schedule_state WHERE name = ?", (name,))
        return float(row["value"]) if row else None

    def set_schedule_value(self, name: str, value: float) -> None:
        self._exec("INSERT OR REPLACE INTO schedule_state (name, value) VALUES (?, ?)", (name, value))

    def swap_schedule_value(self, name: str, value: float, *, previous: float | None) -> bool:
        """Compare and set: store `value` only if the stored one is still `previous`
        (None: not stored yet). True when this caller won."""
        if previous is None:
            cur = self._exec("INSERT OR IGNORE INTO schedule_state (name, value) VALUES (?, ?)", (name, value))
        else:
            cur = self._exec("UPDATE schedule_state SET value = ? WHERE name = ? AND value = ?", (value, name, previous))
        return cur.rowcount == 1

    # ---- access requests -----------------------------------------------
    @staticmethod
    def _access(row: sqlite3.Row) -> AccessRequest:
        return AccessRequest(
            slack_user_id=row["slack_user_id"],
            request_id=row["request_id"],
            email=row["email"],
            note=row["note"],
            status=row["status"],
            role=row["role"],
            project_ids=tuple(json.loads(row["project_ids"] or "[]")),
            invitation_id=row["invitation_id"],
            decided_by=row["decided_by"],
            plane_user_id=row["plane_user_id"],
            admin_msgs=tuple((c, t) for c, t in json.loads(row["admin_msgs"] or "[]")),
            updated_at=row["updated_at"],
        )

    def submit_access_request(
        self, slack_user_id: str, email: str, note: str | None
    ) -> tuple[AccessRequest, AccessRequest | None]:
        """Create the user's request, replacing any earlier one. Returns
        (new request, the one it replaced or None)."""
        now = time.time()
        request_id = secrets.token_hex(8)
        with self._lock:
            self._db.execute("BEGIN IMMEDIATE")
            try:
                old = self._db.execute(
                    "SELECT * FROM access_requests WHERE slack_user_id = ?", (slack_user_id,)
                ).fetchone()
                self._db.execute(
                    "INSERT OR REPLACE INTO access_requests (slack_user_id, request_id, email, note, status, "
                    "created_at, updated_at) VALUES (?, ?, ?, ?, 'pending', ?, ?)",
                    (slack_user_id, request_id, email, note, now, now),
                )
                new = self._db.execute(
                    "SELECT * FROM access_requests WHERE slack_user_id = ?", (slack_user_id,)
                ).fetchone()
                self._db.execute("COMMIT")
            except BaseException:
                self._db.execute("ROLLBACK")
                raise
        return self._access(new), (self._access(old) if old else None)

    def get_access_request(self, slack_user_id: str) -> AccessRequest | None:
        row = self._one("SELECT * FROM access_requests WHERE slack_user_id = ?", (slack_user_id,))
        return self._access(row) if row else None

    def delete_access_request(self, slack_user_id: str) -> None:
        self._exec("DELETE FROM access_requests WHERE slack_user_id = ?", (slack_user_id,))

    def list_access_requests(self, *statuses: str) -> list[AccessRequest]:
        marks = ", ".join("?" for _ in statuses)
        rows = self._all(
            f"SELECT * FROM access_requests WHERE status IN ({marks}) ORDER BY updated_at DESC, slack_user_id",
            tuple(statuses),
        )
        return [self._access(r) for r in rows]

    def move_access_request(self, request: AccessRequest, to_status: str, **fields) -> bool:
        """Atomically move a request from the status the caller saw to
        `to_status`. Returns False when someone else got there first (or the
        request was replaced): the single guard against double processing."""
        allowed = {"role", "project_ids", "invitation_id", "decided_by", "plane_user_id"}
        assert set(fields) <= allowed, fields
        if "project_ids" in fields:
            fields["project_ids"] = json.dumps(list(fields["project_ids"]))
        sets = "".join(f", {name} = ?" for name in fields)
        cur = self._exec(
            f"UPDATE access_requests SET status = ?, updated_at = ?{sets} "
            "WHERE slack_user_id = ? AND request_id = ? AND status = ?",
            (to_status, time.time(), *fields.values(), request.slack_user_id, request.request_id, request.status),
        )
        return cur.rowcount == 1

    def note_access_request(self, request: AccessRequest, **fields) -> None:
        """Record bookkeeping (invitation id, admin DM locations) without a status change."""
        allowed = {"invitation_id", "admin_msgs"}
        assert set(fields) <= allowed, fields
        if "admin_msgs" in fields:
            fields["admin_msgs"] = json.dumps([list(m) for m in fields["admin_msgs"]])
        sets = ", ".join(f"{name} = ?" for name in fields)
        self._exec(
            f"UPDATE access_requests SET {sets} WHERE slack_user_id = ? AND request_id = ?",
            (*fields.values(), request.slack_user_id, request.request_id),
        )
