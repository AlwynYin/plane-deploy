"""Local index of the workspace's work items, for queries (query.py).

Plane CE v1.5.1's public API ignores list filters, so the bridge keeps its own
copy of the work items of every project its bot is a member of, in bridge.db:

  query_items    one row per work item: the fields queries filter and print.
  query_modules  module names per project.
  query_sync     per project: identifier, full-sync cursor (resumable), and
                 when it was last reconciled.

Kept current three ways:
  * webhooks: every `issue` delivery is applied in the webhook request itself
    (`accept`, local SQLite only, no Plane request), so the index follows Plane
    within a second and never delays the Slack worker;
  * reconcile (fast loop, every QUERY_RECONCILE_SECONDS, default 60): pages
    `fields=id,updated_at` per project (Plane sends no webhook for deletions),
    at most QUERY_RECONCILE_MAX_REQUESTS (10) requests per round; a sweep that
    does not fit continues in the next round. Items that two finished sweeps
    in a row did not list are dropped (Plane pages by offset, so one sweep can
    miss an item when others are deleted meanwhile); the sweep also queues the few that changed while a webhook was
    missed for a re-read (many: a full sync of the project). A 429 pauses it
    for Retry-After instead of waiting;
  * refresh (slow loop, at start and every QUERY_REFRESH_SECONDS, default
    1800): a full sync of each new project (pages of 100, expanded; the cursor
    is stored after each page, so a restart resumes it), state and label
    names, module membership.

Both loops are background tasks; every request they make waits for a slot of
the index's own budget (QUERY_BUDGET_PER_MINUTE, default 20 of the bot key's
60 per minute), so they leave room for the interactive Slack paths.

Tables are created only when QUERY_MCP=on; CREATE IF NOT EXISTS is the whole
migration (as for the feed tables).
"""
from __future__ import annotations

import asyncio
import json
import logging
import time
from collections import deque
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Awaitable, Callable

from .feed import html_to_text
from .plane_client import PlaneError, PlaneForbidden, PlaneNotFound, PlaneRateLimited
from .storage import Storage

log = logging.getLogger("bridge.query_index")

INDEX_SCHEMA = """
CREATE TABLE IF NOT EXISTS query_items (
    id          TEXT PRIMARY KEY,
    project_id  TEXT NOT NULL,
    sequence_id INTEGER NOT NULL,
    name        TEXT NOT NULL,
    state_id    TEXT,
    state_name  TEXT,
    state_group TEXT,
    priority    TEXT,
    assignees   TEXT NOT NULL DEFAULT '[]',  -- JSON [Plane member id]
    labels      TEXT NOT NULL DEFAULT '[]',  -- JSON [{"id", "name"}]
    parent_id   TEXT,
    modules     TEXT NOT NULL DEFAULT '[]',  -- JSON [module id]
    created_by  TEXT,
    created_at  TEXT,
    updated_at  TEXT,
    updated_ts  REAL,                        -- updated_at as epoch seconds (ordering, newer-wins)
    description TEXT,                        -- plain-text excerpt, at most DESCRIPTION_MAX characters
    indexed_at  REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS query_items_project ON query_items (project_id, sequence_id);
CREATE INDEX IF NOT EXISTS query_items_parent ON query_items (parent_id);
CREATE TABLE IF NOT EXISTS query_modules (
    id         TEXT PRIMARY KEY,
    project_id TEXT NOT NULL,
    name       TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS query_sync (
    project_id    TEXT PRIMARY KEY,
    identifier    TEXT NOT NULL,
    name          TEXT NOT NULL,
    cursor        TEXT,                      -- next page of an unfinished full sync ('' = first page)
    full_done_at  REAL,                      -- last completed full sync
    reconciled_at REAL                       -- last completed reconcile sweep
);
"""

DESCRIPTION_MAX = 2000
EXPAND = "state,labels,assignees"
MAX_ID_PAGES = 200  # 20 000 work items per project
REFETCH_LIMIT = 30  # changed items re-read one by one per sweep; more -> full sync of the project
BACKGROUND_WAIT = 60.0
RATE_LIMIT_RETRIES = 3
UNKNOWN_PROJECT_RECHECK = 300.0
SKIP_MAX = 5000


def parse_ts(value: Any) -> float | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def _id(value: Any) -> str | None:
    if isinstance(value, dict):
        value = value.get("id")
    return str(value) if value else None


@dataclass(frozen=True)
class SyncState:
    project_id: str
    identifier: str
    name: str
    cursor: str | None
    full_done_at: float | None
    reconciled_at: float | None


class IndexStore:
    """The index tables. Shares the Storage connection and lock."""

    def __init__(self, store: Storage):
        self._db = store._db
        self._lock = store._lock
        with self._lock:
            self._db.executescript(INDEX_SCHEMA)

    def _all(self, sql: str, params: tuple = ()) -> list:
        with self._lock:
            return self._db.execute(sql, params).fetchall()

    def _one(self, sql: str, params: tuple = ()):
        with self._lock:
            return self._db.execute(sql, params).fetchone()

    def _exec(self, sql: str, params: tuple = ()):
        with self._lock:
            return self._db.execute(sql, params)

    # ---- items ---------------------------------------------------------
    def upsert(self, row: dict, *, keep_modules: bool = True) -> bool:
        """Insert or replace an item unless the stored copy is newer. False when skipped."""
        with self._lock:
            old = self._db.execute(
                "SELECT updated_ts, modules FROM query_items WHERE id = ?", (row["id"],)
            ).fetchone()
            if old is not None and old["updated_ts"] is not None and row["updated_ts"] is not None:
                if row["updated_ts"] < old["updated_ts"]:
                    return False
            modules = old["modules"] if (old is not None and keep_modules) else json.dumps(row.get("modules") or [])
            self._db.execute(
                "INSERT OR REPLACE INTO query_items (id, project_id, sequence_id, name, state_id, state_name, "
                "state_group, priority, assignees, labels, parent_id, modules, created_by, created_at, updated_at, "
                "updated_ts, description, indexed_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    row["id"], row["project_id"], row["sequence_id"], row["name"], row["state_id"], row["state_name"],
                    row["state_group"], row["priority"], json.dumps(row["assignees"]), json.dumps(row["labels"]),
                    row["parent_id"], modules, row["created_by"], row["created_at"], row["updated_at"],
                    row["updated_ts"], row["description"], time.time(),
                ),
            )
            return True

    def delete(self, ids) -> int:
        n = 0
        for item_id in ids:
            n += self._exec("DELETE FROM query_items WHERE id = ?", (item_id,)).rowcount
        return n

    def project_versions(self, project_id: str, *, before: float | None = None) -> dict[str, float | None]:
        """id -> updated_ts of a project's items (only rows indexed before `before`, if given)."""
        sql = "SELECT id, updated_ts FROM query_items WHERE project_id = ?"
        params: tuple = (project_id,)
        if before is not None:
            sql += " AND indexed_at < ?"
            params += (before,)
        return {r["id"]: r["updated_ts"] for r in self._all(sql, params)}

    def items(self, project_ids) -> list[dict]:
        ids = list(project_ids)
        if not ids:
            return []
        marks = ", ".join("?" for _ in ids)
        rows = self._all(f"SELECT * FROM query_items WHERE project_id IN ({marks})", tuple(ids))
        return [self._item(r) for r in rows]

    def item_by_sequence(self, project_id: str, sequence_id: int) -> dict | None:
        row = self._one(
            "SELECT * FROM query_items WHERE project_id = ? AND sequence_id = ?", (project_id, sequence_id)
        )
        return self._item(row) if row else None

    def item(self, item_id: str) -> dict | None:
        row = self._one("SELECT * FROM query_items WHERE id = ?", (item_id,))
        return self._item(row) if row else None

    @staticmethod
    def _item(row) -> dict:
        out = dict(row)
        for key in ("assignees", "labels", "modules"):
            out[key] = json.loads(out[key] or "[]")
        return out

    def rename_states(self, project_id: str, states: list[dict]) -> None:
        for s in states:
            self._exec(
                "UPDATE query_items SET state_name = ?, state_group = ? WHERE project_id = ? AND state_id = ?",
                (s.get("name") or "", s.get("group") or "", project_id, str(s["id"])),
            )

    def rename_labels(self, project_id: str, labels: list[dict]) -> None:
        names = {str(lb["id"]): lb.get("name") or "" for lb in labels}
        with self._lock:
            rows = self._db.execute(
                "SELECT id, labels FROM query_items WHERE project_id = ? AND labels != '[]'", (project_id,)
            ).fetchall()
            for r in rows:
                old = json.loads(r["labels"])
                new = [{"id": lb["id"], "name": names.get(lb["id"], lb.get("name") or "")} for lb in old]
                if new != old:
                    self._db.execute("UPDATE query_items SET labels = ? WHERE id = ?", (json.dumps(new), r["id"]))

    def change_modules(self, item_id: str, added: list[str], removed: list[str]) -> None:
        with self._lock:
            row = self._db.execute("SELECT modules FROM query_items WHERE id = ?", (item_id,)).fetchone()
            if row is None:
                return
            mods = [m for m in json.loads(row["modules"]) if m not in removed]
            mods += [m for m in added if m not in mods]
            self._db.execute("UPDATE query_items SET modules = ? WHERE id = ?", (json.dumps(mods), item_id))

    def set_modules(self, project_id: str, modules: list[dict], members: dict[str, list[str]]) -> None:
        """Replace a project's modules and every item's module membership."""
        with self._lock:
            self._db.execute("BEGIN IMMEDIATE")
            try:
                self._db.execute("DELETE FROM query_modules WHERE project_id = ?", (project_id,))
                for m in modules:
                    self._db.execute(
                        "INSERT OR REPLACE INTO query_modules (id, project_id, name) VALUES (?, ?, ?)",
                        (str(m["id"]), project_id, m.get("name") or ""),
                    )
                self._db.execute("UPDATE query_items SET modules = '[]' WHERE project_id = ?", (project_id,))
                for item_id, mods in members.items():
                    self._db.execute(
                        "UPDATE query_items SET modules = ? WHERE id = ? AND project_id = ?",
                        (json.dumps(sorted(mods)), item_id, project_id),
                    )
                self._db.execute("COMMIT")
            except BaseException:
                self._db.execute("ROLLBACK")
                raise

    def modules(self, project_ids) -> dict[str, dict]:
        ids = list(project_ids)
        if not ids:
            return {}
        marks = ", ".join("?" for _ in ids)
        return {
            r["id"]: dict(r) for r in self._all(f"SELECT * FROM query_modules WHERE project_id IN ({marks})", tuple(ids))
        }

    # ---- per-project sync state ------------------------------------------
    def sync_states(self) -> list[SyncState]:
        return [SyncState(**dict(r)) for r in self._all("SELECT * FROM query_sync ORDER BY identifier")]

    def sync_state(self, project_id: str) -> SyncState | None:
        row = self._one("SELECT * FROM query_sync WHERE project_id = ?", (project_id,))
        return SyncState(**dict(row)) if row else None

    def ensure_project(self, project_id: str, identifier: str, name: str) -> SyncState:
        """Known projects start with a full sync from the first page ('' cursor)."""
        self._exec(
            "INSERT INTO query_sync (project_id, identifier, name, cursor) VALUES (?, ?, ?, '') "
            "ON CONFLICT (project_id) DO UPDATE SET identifier = excluded.identifier, name = excluded.name",
            (project_id, identifier, name),
        )
        return self.sync_state(project_id)  # type: ignore[return-value]

    def set_cursor(self, project_id: str, cursor: str | None, *, done: bool = False) -> None:
        if done:
            self._exec(
                "UPDATE query_sync SET cursor = NULL, full_done_at = ? WHERE project_id = ?", (time.time(), project_id)
            )
        else:
            self._exec("UPDATE query_sync SET cursor = ? WHERE project_id = ?", (cursor, project_id))

    def reconciled(self, project_id: str) -> None:
        self._exec("UPDATE query_sync SET reconciled_at = ? WHERE project_id = ?", (time.time(), project_id))

    def drop_project(self, project_id: str) -> None:
        self._exec("DELETE FROM query_items WHERE project_id = ?", (project_id,))
        self._exec("DELETE FROM query_modules WHERE project_id = ?", (project_id,))
        self._exec("DELETE FROM query_sync WHERE project_id = ?", (project_id,))


class Budget:
    """At most `per_minute` calls in any 60 s window; `take` waits for a slot."""

    def __init__(self, per_minute: int, clock: Callable[[], float] = time.monotonic,
                 sleep: Callable[[float], Awaitable[None]] = asyncio.sleep):
        self.per_minute = per_minute
        self._clock, self._sleep = clock, sleep
        self._used: deque[float] = deque()

    async def take(self) -> None:
        while True:
            now = self._clock()
            while self._used and self._used[0] <= now - 60:
                self._used.popleft()
            if len(self._used) < self.per_minute:
                self._used.append(now)
                return
            await self._sleep(max(0.05, self._used[0] + 60 - now))


class QueryIndex:
    def __init__(self, ctx, *, reconcile_seconds: float, reconcile_max_requests: int, refresh_seconds: float,
                 budget_per_minute: int):
        self.ctx = ctx
        self.plane = ctx.plane
        self.store = IndexStore(ctx.store)
        self.reconcile_seconds = reconcile_seconds
        self.reconcile_max_requests = reconcile_max_requests
        self.refresh_seconds = refresh_seconds
        self.budget = Budget(budget_per_minute)
        self._sweeps: dict[str, dict] = {}  # project id -> unfinished id sweep {cursor, live, started}
        self._refetch: list[tuple[str, str, float | None]] = []  # changed items still to re-read
        self._backoff_until = 0.0
        self._unknown_at = -1e9
        self._wake = asyncio.Event()
        # listed ids that are not indexable (intake): id -> (project id, updated_ts); pruned per sweep
        self._skip: dict[str, tuple[str, float | None]] = {}
        # per project: ids the last finished sweep did not list (deleted only when the next one agrees)
        self._missing: dict[str, set[str]] = {}
        self._denied: dict[str, float] = {}  # project id -> monotonic time until which it is left out
        self.cycle_lock = asyncio.Lock()

    # ---- Plane calls within the budget -----------------------------------
    async def _call(self, fn, *args, **kwargs):
        for attempt in range(RATE_LIMIT_RETRIES + 1):
            await self.budget.take()
            try:
                return await fn(*args, max_wait=BACKGROUND_WAIT, **kwargs)
            except PlaneRateLimited as exc:
                if attempt == RATE_LIMIT_RETRIES:
                    raise
                await asyncio.sleep(exc.retry_after + 1)

    # ---- rows from Plane's shapes --------------------------------------
    def row_from(self, data: dict, *, project_id: str | None = None) -> dict | None:
        """An index row from a work item (list/get with expand, or webhook data).
        None for items the index does not keep (intake, archived, deleted, drafts)."""
        pid = project_id or _id(data.get("project")) or _id(data.get("project_id"))
        if not pid or not data.get("id") or data.get("sequence_id") is None:
            return None
        if data.get("archived_at") or data.get("deleted_at") or data.get("is_draft"):
            return None
        state = data.get("state")
        if isinstance(state, dict):
            state_id, state_name, state_group = _id(state), state.get("name") or "", state.get("group") or ""
        else:
            state_id = _id(state)
            known = next((s for s in self.plane.cache.get(f"states:{pid}") or [] if str(s["id"]) == state_id), None)
            stored = self.store.item(str(data["id"]))
            if known:
                state_name, state_group = known.get("name") or "", known.get("group") or ""
            elif stored and stored["state_id"] == state_id:
                state_name, state_group = stored["state_name"], stored["state_group"]
            else:
                state_name, state_group = "", ""
        if state_group == "triage":
            return None
        label_pool = {str(lb["id"]): lb for lb in self.plane.cache.get(f"labels:{pid}") or []}
        labels = []
        for lb in data.get("labels") or []:
            lid = _id(lb)
            if lid:
                name = lb.get("name") if isinstance(lb, dict) else (label_pool.get(lid) or {}).get("name")
                labels.append({"id": lid, "name": name or ""})
        description, _ = _cut(html_to_text(data.get("description_html") or ""), DESCRIPTION_MAX)
        return {
            "id": str(data["id"]),
            "project_id": str(pid),
            "sequence_id": int(data["sequence_id"]),
            "name": str(data.get("name") or ""),
            "state_id": state_id,
            "state_name": state_name,
            "state_group": state_group,
            "priority": data.get("priority") or "none",
            "assignees": [a for a in (_id(x) for x in data.get("assignees") or []) if a],
            "labels": labels,
            "parent_id": _id(data.get("parent")),
            "created_by": _id(data.get("created_by")),
            "created_at": data.get("created_at"),
            "updated_at": data.get("updated_at"),
            "updated_ts": parse_ts(data.get("updated_at")),
            "description": description,
        }

    # ---- webhooks ----------------------------------------------------------
    def accept(self, payload: dict) -> None:
        """Apply a Plane webhook delivery. Local only; never raises."""
        try:
            self._accept(payload)
        except Exception:
            log.exception("query index: webhook not applied")

    def _accept(self, payload: dict) -> None:
        event = payload.get("event")
        if event == "project":
            self.plane.cache.invalidate("projects")
            self._wake.set()
            return
        if event != "issue" or payload.get("action") not in ("created", "updated"):
            return
        data = payload.get("data") or {}
        pid = _id(data.get("project")) or _id(data.get("project_id"))
        if not pid or self.store.sync_state(pid) is None:
            # A project the index does not know (new, or one the bot is not in): look at the
            # project list again, at most every few minutes, in the refresh loop.
            if time.monotonic() - self._unknown_at > UNKNOWN_PROJECT_RECHECK:
                self._unknown_at = time.monotonic()
                self.plane.cache.invalidate("projects")
                self._wake.set()
            return
        row = self.row_from(data, project_id=pid)
        if row is None:
            if data.get("id"):
                self.store.delete([str(data["id"])])
            return
        self.store.upsert(row)
        activity = payload.get("activity") or {}
        if activity.get("field") in ("modules", "module_ids"):
            added = [str(activity["new_identifier"])] if activity.get("new_identifier") else []
            removed = [str(activity["old_identifier"])] if activity.get("old_identifier") else []
            self.store.change_modules(row["id"], added, removed)

    # ---- sweeps --------------------------------------------------------------
    async def run(self) -> None:
        """The slow loop: new projects' full sync, names, modules (QUERY_REFRESH_SECONDS)."""
        while True:
            try:
                await self.refresh()
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("query index refresh failed")
            self._wake.clear()
            try:
                await asyncio.wait_for(self._wake.wait(), timeout=self.refresh_seconds)
                await asyncio.sleep(5)  # let a burst of project events settle
            except asyncio.TimeoutError:
                pass

    async def run_reconcile(self) -> None:
        """The fast loop: the deletion sweep (QUERY_RECONCILE_SECONDS)."""
        while True:
            await asyncio.sleep(self.reconcile_seconds)
            try:
                await self.reconcile_step()
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("query index reconcile failed")

    async def refresh(self) -> None:
        """Every project the bot is in: full sync when new (resumable), state and
        label names, module membership. Projects refreshed longest ago go first."""
        async with self.cycle_lock:
            projects = await self._call(self.plane.projects)
            now = time.monotonic()
            self._denied = {pid: t for pid, t in self._denied.items() if t > now}
            # projects the bot could not read lately are left out until their pause ends
            live = {str(p["id"]): p for p in projects if str(p["id"]) not in self._denied}
            for state in self.store.sync_states():
                if state.project_id not in live:
                    self.store.drop_project(state.project_id)
                    self._sweeps.pop(state.project_id, None)
            for pid, p in live.items():
                self.store.ensure_project(pid, p.get("identifier") or "?", p.get("name") or "")
            for state in sorted(self.store.sync_states(), key=lambda s: s.reconciled_at or 0.0):
                try:
                    await self.refresh_project(state.project_id)
                except (PlaneNotFound, PlaneForbidden):
                    log.info("query index: project %s cannot be read; left out for now", state.identifier)
                    self.forget_project(state.project_id, wake=False)
                except PlaneError as exc:
                    log.warning("query index: refresh of %s stopped: %s", state.identifier, exc)

    async def refresh_project(self, project_id: str) -> None:
        state = self.store.sync_state(project_id)
        if state is None:
            return
        states = await self._call(self.plane.states, project_id)
        labels = await self._call(self.plane.labels, project_id)
        self.store.rename_states(project_id, states)
        self.store.rename_labels(project_id, labels)
        if state.cursor is not None:
            await self.full_sync(project_id, state.cursor)
        await self.refresh_modules(project_id)
        self.store.reconciled(project_id)

    async def full_sync(self, project_id: str, cursor: str | None) -> None:
        """Pages of expanded work items; the cursor is saved after each page."""
        while True:
            rows, nxt = await self._call(self.plane.issues_page, project_id, cursor=cursor or None, expand=EXPAND)
            for data in rows:
                row = self.row_from(data, project_id=project_id)
                if row is None:
                    self._note_skip(project_id, str(data.get("id")), parse_ts(data.get("updated_at")))
                    self.store.delete([str(data.get("id"))])
                else:
                    self.store.upsert(row)
            if not nxt:
                self.store.set_cursor(project_id, None, done=True)
                return
            self.store.set_cursor(project_id, nxt)
            cursor = nxt

    async def reconcile_step(self) -> int:
        """One reconcile round of at most `reconcile_max_requests` Plane requests:
        re-read items found changed, then continue each project's `fields=id,updated_at`
        sweep where it stopped. A finished sweep drops the items Plane no longer
        lists. Stops at the first 429 (the next round resumes). Returns requests made."""
        if time.monotonic() < self._backoff_until:
            return 0
        budget = self.reconcile_max_requests
        used = 0
        try:
            while self._refetch and used < budget:
                project_id, item_id, ts = self._refetch.pop(0)
                used += 1
                await self._refetch_item(project_id, item_id, ts)
            states = [s for s in self.store.sync_states() if s.cursor is None]  # full sync done
            for state in sorted(states, key=lambda s: s.project_id not in self._sweeps):  # unfinished sweeps first
                if used >= budget:
                    break
                sweep = self._sweeps.get(state.project_id)
                if sweep is None:
                    sweep = self._sweeps[state.project_id] = {"cursor": None, "live": {}, "started": time.time()}
                while used < budget:
                    used += 1
                    rows, nxt = await self._read(
                        self.plane.issues_page, state.project_id, cursor=sweep["cursor"], fields="id,updated_at"
                    )
                    for r in rows:
                        if r.get("id"):
                            sweep["live"][str(r["id"])] = parse_ts(r.get("updated_at"))
                    sweep["cursor"] = nxt
                    if len(sweep["live"]) > MAX_ID_PAGES * 100:
                        # Too big to check: no deletions from an incomplete list.
                        del self._sweeps[state.project_id]
                        log.warning("query index: %s lists over %d items; deletions not checked",
                                    state.identifier, MAX_ID_PAGES * 100)
                        break
                    if not nxt:
                        del self._sweeps[state.project_id]
                        self._finish_sweep(state.project_id, sweep)
                        break
        except PlaneRateLimited as exc:
            self._backoff_until = time.monotonic() + exc.retry_after
            log.info("query index: reconcile paused for %.0fs (Plane rate limit)", exc.retry_after)
        except PlaneError as exc:
            log.warning("query index: reconcile round stopped: %s", exc)
        return used

    def _finish_sweep(self, project_id: str, sweep: dict) -> None:
        live: dict[str, float | None] = sweep["live"]
        indexed = self.store.project_versions(project_id, before=sweep["started"])
        # Rows written after the sweep began are kept. Plane pages by offset, so an item can
        # slip between pages when others are deleted meanwhile: only an item that two sweeps
        # in a row did not list is dropped (a deletion shows within about two rounds).
        missing = {i for i in indexed if i not in live}
        gone = missing & self._missing.get(project_id, set())
        if gone:
            self.store.delete(gone)
        self._missing[project_id] = missing - gone
        for item_id in [i for i, (pid, _ts) in self._skip.items() if pid == project_id and i not in live]:
            del self._skip[item_id]
        current = self.store.project_versions(project_id)
        changed = []
        for item_id, ts in live.items():
            if item_id in self._skip and self._skip[item_id][1] == ts:
                continue
            if item_id not in current:
                changed.append((project_id, item_id, ts))
            elif ts is not None and (current[item_id] is None or ts > current[item_id] + 0.0005):
                changed.append((project_id, item_id, ts))
        if len(changed) > REFETCH_LIMIT:
            log.info("query index: %d changed items in %s; full sync", len(changed), project_id)
            self.store.set_cursor(project_id, "")
            self._wake.set()
            return
        queued = {(p, i) for p, i, _ in self._refetch}
        self._refetch.extend(c for c in changed if (c[0], c[1]) not in queued)

    async def _refetch_item(self, project_id: str, item_id: str, ts: float | None) -> None:
        try:
            data = await self._read(self.plane.get_issue_data, project_id, item_id)
        except PlaneNotFound:
            self.store.delete([item_id])
            return
        row = self.row_from(data, project_id=project_id)
        if row is None:
            self._note_skip(project_id, item_id, ts)
            self.store.delete([item_id])
        else:
            self.store.upsert(row)

    def _note_skip(self, project_id: str, item_id: str, ts: float | None) -> None:
        self._skip[item_id] = (project_id, ts)
        while len(self._skip) > SKIP_MAX:
            self._skip.pop(next(iter(self._skip)))

    def forget_project(self, project_id: str, *, wake: bool = True) -> None:
        """A project the bot can no longer read: drop it now and leave it out of the
        index for one refresh interval (so a project that keeps answering 403 is not
        re-read over and over); the refresh re-reads the project list."""
        self._denied[project_id] = time.monotonic() + self.refresh_seconds
        self.store.drop_project(project_id)
        self._sweeps.pop(project_id, None)
        self._missing.pop(project_id, None)
        self.plane.cache.invalidate("projects")
        self.plane.cache.invalidate(f"members:{project_id}")
        if wake:
            self._wake.set()

    async def _read(self, fn, *args, **kwargs):
        """A reconcile request: within the shared index budget, never waiting out a 429."""
        await self.budget.take()
        return await fn(*args, max_wait=0.0, **kwargs)

    async def refresh_modules(self, project_id: str) -> None:
        try:
            modules = await self._call(self.plane.modules, project_id)
        except PlaneNotFound:
            modules = []
        modules = [m for m in modules if m.get("id") and not m.get("archived_at")]
        members: dict[str, list[str]] = {}
        for m in modules:
            for item_id in await self._call(self.plane.module_issue_ids, project_id, str(m["id"])):
                members.setdefault(item_id, []).append(str(m["id"]))
        self.store.set_modules(project_id, modules, members)

    def incomplete(self, project_ids) -> bool:
        """True while a first full sync of one of these projects is unfinished."""
        wanted = set(project_ids)
        return any(s.full_done_at is None for s in self.store.sync_states() if s.project_id in wanted)


def _cut(text: str, limit: int) -> tuple[str, bool]:
    if len(text) <= limit:
        return text, False
    return text[: limit - 1].rstrip() + "…", True
