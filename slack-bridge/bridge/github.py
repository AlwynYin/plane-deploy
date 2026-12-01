"""GitHub pull requests -> Plane work items (POST /github/webhook).

Only built when GITHUB_WEBHOOK_SECRET is set; without it there are no tables,
no worker and the route answers 404 like any unknown path.

  GithubStore    four tables in bridge.db (CREATE IF NOT EXISTS, created only
                 when the feature is on, like the feed's tables):
                   github_prs    last known status of each pull request
                   github_refs   which work items a PR references, closing or
                                 not, and the Plane link the bridge keeps for it
                   github_items  the bridge's last automatic state change per
                                 work item (human-override rule)
                   github_changes every automatic state change of the last day
                                 (feed origin "github", Slack wording)
  parse_refs     work-item identifiers in title, head branch and body
  GithubService  signature check, queue + worker, the state rules

Fields of GitHub's `pull_request` webhook payload that are relied on:
  action; repository.full_name, repository.default_branch; pull_request.number, html_url, title, body
  (may be null), state ("open"/"closed"), draft, merged (and merged_at as a
  fallback), updated_at, head.ref, base.ref. Headers: X-GitHub-Event,
  X-GitHub-Delivery, X-Hub-Signature-256.
"""
from __future__ import annotations

import asyncio
import fnmatch
import hashlib
import hmac
import json
import logging
import re
import time
from dataclasses import dataclass

from . import blocks
from .plane_client import IssueView, PlaneError, PlaneNotFound
from .storage import Storage

log = logging.getLogger("bridge.github")

WAIT = 90.0  # background work may wait out a Plane rate limit
ORIGIN_WINDOW = 600.0  # a bot state change this soon after our own write is ours
LINK_TITLE_MAX = 255  # IssueLink.title max_length in Plane
HANDLED_ACTIONS = {
    "opened", "reopened", "edited", "ready_for_review", "converted_to_draft", "review_requested", "closed",
}
OPEN_STATUSES = ("draft", "open")
GROUP_RANK = {"backlog": 0, "unstarted": 1, "started": 2, "completed": 3, "cancelled": 3}
CLOSING_KEYWORDS = ("close", "closes", "closed", "fix", "fixes", "fixed", "resolve", "resolves", "resolved")

GITHUB_SCHEMA = """
CREATE TABLE IF NOT EXISTS github_prs (
    repo          TEXT NOT NULL,           -- lower-case owner/name
    number        INTEGER NOT NULL,
    url           TEXT NOT NULL,
    title         TEXT NOT NULL,
    status        TEXT NOT NULL CHECK (status IN ('draft', 'open', 'merged', 'closed')),
    base          TEXT,
    done_base     INTEGER NOT NULL DEFAULT 0, -- base is a done branch (as of the newest event)
    pr_updated_at TEXT,                    -- pull_request.updated_at of the newest event applied
    updated_at    REAL NOT NULL,
    PRIMARY KEY (repo, number)
);
CREATE TABLE IF NOT EXISTS github_refs (
    repo       TEXT NOT NULL,
    number     INTEGER NOT NULL,
    issue_id   TEXT NOT NULL,
    project_id TEXT NOT NULL,
    identifier TEXT NOT NULL,              -- upper-case PROJ-12
    closing    INTEGER NOT NULL,           -- 1: drives the state; 0: link only
    link_id    TEXT,                       -- the Plane work item link the bridge keeps for this PR
    link_title TEXT,
    updated_at REAL NOT NULL,
    PRIMARY KEY (repo, number, issue_id)
);
CREATE INDEX IF NOT EXISTS github_refs_issue ON github_refs (issue_id);
CREATE TABLE IF NOT EXISTS github_items (
    issue_id      TEXT PRIMARY KEY,
    project_id    TEXT NOT NULL,
    auto_state_id TEXT,                    -- state the bridge last set for GitHub
    auto_at       REAL,
    auto_reason   TEXT                     -- JSON {repo, number, url, verb}
);
-- Every state change the bridge made for GitHub, kept for a day, so the Plane
-- webhook each one causes is recognised even after a quicker second change.
CREATE TABLE IF NOT EXISTS github_changes (
    id       INTEGER PRIMARY KEY AUTOINCREMENT,
    issue_id TEXT NOT NULL,
    state_id TEXT NOT NULL,
    at       REAL NOT NULL,
    reason   TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS github_changes_issue ON github_changes (issue_id, state_id);
"""


# =============================================================================
# reference parsing
# =============================================================================
@dataclass(frozen=True)
class Ref:
    project: str  # upper-case project identifier
    sequence: int
    closing: bool

    @property
    def identifier(self) -> str:
        return f"{self.project}-{self.sequence}"


def _ref_pattern(projects: list[str]) -> re.Pattern | None:
    names = sorted({p.upper() for p in projects if p}, key=len, reverse=True)
    if not names:
        return None
    alternation = "|".join(re.escape(n) for n in names)
    # Word boundaries on both sides; "_" and "/" count as boundaries so that
    # branch names like feature/cloud-12_fix or cloud-12-fix-login match.
    return re.compile(rf"(?<![A-Za-z0-9])({alternation})-(\d{{1,9}})(?![A-Za-z0-9])", re.I)


def parse_refs(title: str | None, branch: str | None, body: str | None, projects: list[str]) -> dict[str, Ref]:
    """Identifier -> Ref. Title and branch references are closing; in the body
    only a reference right after one of GitHub's closing keywords is (one
    keyword per reference, as on GitHub: "Fixes CLOUD-1, fixes CLOUD-2").
    Other body mentions only link. Closing wins when an item is both."""
    pattern = _ref_pattern(projects)
    if pattern is None:
        return {}
    found: dict[str, Ref] = {}

    def add(project: str, seq: str, closing: bool) -> None:
        ref = Ref(project.upper(), int(seq), closing)
        if ref.sequence <= 0:
            return
        old = found.get(ref.identifier)
        if old is None or (closing and not old.closing):
            found[ref.identifier] = ref

    for text in (title or "", branch or ""):
        for m in pattern.finditer(text):
            add(m.group(1), m.group(2), True)
    body = body or ""
    for m in pattern.finditer(body):
        before = body[max(0, m.start() - 20): m.start()]
        add(m.group(1), m.group(2), bool(_KEYWORD_BEFORE.search(before)))
    return found


# "Fixes CLOUD-1", "fixes: CLOUD-1", "Closes:CLOUD-1"; not "hotfix CLOUD-1" or "refs CLOUD-1".
_KEYWORD_BEFORE = re.compile(rf"(?<![A-Za-z0-9])(?:{'|'.join(CLOSING_KEYWORDS)})(?::\s*|\s+)$", re.I)


def verify_signature(secret: str, body: bytes, header: str | None) -> bool:
    """X-Hub-Signature-256: "sha256=" + hex HMAC-SHA256 of the raw body."""
    if not secret or not header or not header.startswith("sha256="):
        return False
    expected = hmac.new(secret.encode("utf-8"), body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, header[len("sha256="):].strip().lower())


# =============================================================================
# storage
# =============================================================================
@dataclass(frozen=True)
class PrRow:
    repo: str
    number: int
    url: str
    title: str
    status: str
    base: str | None
    done_base: bool

    @property
    def done_merge(self) -> bool:
        return self.status == "merged" and self.done_base
    pr_updated_at: str | None


@dataclass(frozen=True)
class RefRow:
    repo: str
    number: int
    issue_id: str
    project_id: str
    identifier: str
    closing: bool
    link_id: str | None
    link_title: str | None


@dataclass(frozen=True)
class ItemRow:
    issue_id: str
    project_id: str
    auto_state_id: str | None
    auto_at: float | None
    auto_reason: dict | None


class GithubStore:
    def __init__(self, store: Storage):
        self._db = store._db
        self._lock = store._lock
        with self._lock:
            self._db.executescript(GITHUB_SCHEMA)

    def _all(self, sql: str, params: tuple = ()) -> list:
        with self._lock:
            return self._db.execute(sql, params).fetchall()

    def _one(self, sql: str, params: tuple = ()):
        with self._lock:
            return self._db.execute(sql, params).fetchone()

    def _exec(self, sql: str, params: tuple = ()) -> None:
        with self._lock:
            self._db.execute(sql, params)

    # ---- pull requests --------------------------------------------------
    def pr(self, repo: str, number: int) -> PrRow | None:
        row = self._one("SELECT * FROM github_prs WHERE repo = ? AND number = ?", (repo, number))
        if row is None:
            return None
        return PrRow(row["repo"], row["number"], row["url"], row["title"], row["status"], row["base"],
                     bool(row["done_base"]), row["pr_updated_at"])

    def save_pr(self, pr: PrRow) -> None:
        self._exec(
            "INSERT INTO github_prs (repo, number, url, title, status, base, done_base, pr_updated_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT (repo, number) DO UPDATE SET url = excluded.url, "
            "title = excluded.title, status = excluded.status, base = excluded.base, "
            "done_base = excluded.done_base, pr_updated_at = excluded.pr_updated_at, updated_at = excluded.updated_at",
            (pr.repo, pr.number, pr.url, pr.title, pr.status, pr.base, 1 if pr.done_base else 0, pr.pr_updated_at,
             time.time()),
        )

    # ---- references -----------------------------------------------------
    @staticmethod
    def _ref(row) -> RefRow:
        return RefRow(row["repo"], row["number"], row["issue_id"], row["project_id"], row["identifier"],
                      bool(row["closing"]), row["link_id"], row["link_title"])

    def refs(self, repo: str, number: int) -> list[RefRow]:
        rows = self._all("SELECT * FROM github_refs WHERE repo = ? AND number = ? ORDER BY identifier", (repo, number))
        return [self._ref(r) for r in rows]

    def save_ref(self, ref: RefRow) -> None:
        self._exec(
            "INSERT INTO github_refs (repo, number, issue_id, project_id, identifier, closing, link_id, link_title, "
            "updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT (repo, number, issue_id) DO UPDATE SET "
            "project_id = excluded.project_id, identifier = excluded.identifier, closing = excluded.closing, "
            "link_id = excluded.link_id, link_title = excluded.link_title, updated_at = excluded.updated_at",
            (ref.repo, ref.number, ref.issue_id, ref.project_id, ref.identifier, 1 if ref.closing else 0, ref.link_id,
             ref.link_title, time.time()),
        )

    def delete_ref(self, repo: str, number: int, issue_id: str) -> None:
        self._exec("DELETE FROM github_refs WHERE repo = ? AND number = ? AND issue_id = ?", (repo, number, issue_id))

    def closing_prs(self, issue_id: str) -> list[PrRow]:
        """Every known PR with a closing reference to this work item."""
        rows = self._all(
            "SELECT p.* FROM github_prs p JOIN github_refs r ON r.repo = p.repo AND r.number = p.number "
            "WHERE r.issue_id = ? AND r.closing = 1 ORDER BY p.repo, p.number",
            (issue_id,),
        )
        return [PrRow(r["repo"], r["number"], r["url"], r["title"], r["status"], r["base"], bool(r["done_base"]),
                      r["pr_updated_at"]) for r in rows]

    # ---- automatic state changes ----------------------------------------
    def item(self, issue_id: str) -> ItemRow | None:
        row = self._one("SELECT * FROM github_items WHERE issue_id = ?", (issue_id,))
        if row is None:
            return None
        reason = json.loads(row["auto_reason"]) if row["auto_reason"] else None
        return ItemRow(row["issue_id"], row["project_id"], row["auto_state_id"], row["auto_at"], reason)

    def set_auto(self, issue_id: str, project_id: str, state_id: str | None, reason: dict | None,
                 at: float | None) -> None:
        self._exec(
            "INSERT INTO github_items (issue_id, project_id, auto_state_id, auto_at, auto_reason) "
            "VALUES (?, ?, ?, ?, ?) ON CONFLICT (issue_id) DO UPDATE SET project_id = excluded.project_id, "
            "auto_state_id = excluded.auto_state_id, auto_at = excluded.auto_at, auto_reason = excluded.auto_reason",
            (issue_id, project_id, state_id, at, json.dumps(reason) if reason else None),
        )

    def log_change(self, issue_id: str, state_id: str, reason: dict) -> int:
        with self._lock:
            self._db.execute("DELETE FROM github_changes WHERE at < ?", (time.time() - 86400,))
            cur = self._db.execute(
                "INSERT INTO github_changes (issue_id, state_id, at, reason) VALUES (?, ?, ?, ?)",
                (issue_id, state_id, time.time(), json.dumps(reason)),
            )
            return int(cur.lastrowid)

    def drop_change(self, change_id: int) -> None:
        self._exec("DELETE FROM github_changes WHERE id = ?", (change_id,))

    def recent_change(self, issue_id: str, state_id: str, since: float) -> dict | None:
        row = self._one(
            "SELECT reason FROM github_changes WHERE issue_id = ? AND state_id = ? AND at >= ? ORDER BY id DESC LIMIT 1",
            (issue_id, state_id, since),
        )
        return json.loads(row["reason"]) if row else None

    def restore_auto(self, issue_id: str, previous: ItemRow | None) -> None:
        if previous is None:
            self._exec("DELETE FROM github_items WHERE issue_id = ?", (issue_id,))
        else:
            self.set_auto(previous.issue_id, previous.project_id, previous.auto_state_id, previous.auto_reason,
                          previous.auto_at)


# =============================================================================
# service
# =============================================================================
@dataclass(frozen=True)
class PullRequest:
    repo: str  # lower-case owner/name, as stored
    repo_display: str  # as GitHub spells it
    number: int
    url: str
    title: str
    body: str
    head: str
    base: str
    status: str  # draft | open | merged | closed
    updated_at: str | None
    default_branch: str | None = None  # repository.default_branch at the time of this event

    @classmethod
    def from_payload(cls, payload: dict) -> "PullRequest":
        pr = payload["pull_request"]
        full_name = str(payload["repository"]["full_name"])
        merged = bool(pr.get("merged")) or bool(pr.get("merged_at"))
        if merged:
            status = "merged"
        elif pr.get("state") == "closed":
            status = "closed"
        elif pr.get("draft"):
            status = "draft"
        else:
            status = "open"
        return cls(
            repo=full_name.lower(),
            repo_display=full_name,
            number=int(pr["number"]),
            url=str(pr["html_url"]),
            title=str(pr.get("title") or ""),
            body=str(pr.get("body") or ""),
            head=str((pr.get("head") or {}).get("ref") or ""),
            base=str((pr.get("base") or {}).get("ref") or ""),
            status=status,
            updated_at=str(pr["updated_at"]) if pr.get("updated_at") else None,
            default_branch=str(payload["repository"].get("default_branch") or "") or None,
        )

    def link_title(self) -> str:
        head = f"PR #{self.number} · "
        tail = f" · {self.status}"
        room = LINK_TITLE_MAX - len(head) - len(tail)
        title = self.title if len(self.title) <= room else self.title[: room - 1].rstrip() + "…"
        return head + title + tail


class GithubService:
    def __init__(self, ctx, store: GithubStore):
        self.ctx = ctx
        self.plane = ctx.plane
        self.settings = ctx.settings
        self.store = store
        self.queue: asyncio.Queue[tuple[str, dict]] = asyncio.Queue()
        self._warned: set[tuple[str, str]] = set()

    # ---- HTTP side (inside the request) ----------------------------------
    def verify(self, body: bytes, header: str | None) -> bool:
        return verify_signature(self.settings.github_webhook_secret or "", body, header)

    def repo_allowed(self, payload: dict) -> bool:
        repo = str(((payload.get("repository") or {}).get("full_name")) or "").lower()
        if not repo:
            return False
        return not self.settings.github_repos or repo in self.settings.github_repos

    def accept(self, event: str, payload: dict) -> None:
        self.queue.put_nowait((event, payload))

    async def run(self) -> None:
        while True:
            event, payload = await self.queue.get()
            try:
                if event == "pull_request":
                    await self.pull_request(payload)
            except Exception:
                log.exception("GitHub %s %s handling failed", event, payload.get("action"))
            finally:
                self.queue.task_done()

    # ---- origin marking (feed and Slack) ---------------------------------
    def caused(self, issue_id: str, field: str | None, new_value, actor_id: str | None,
               bot_id: str | None) -> dict | None:
        """The reason the bridge recorded, when this Plane state change is the
        one it just made for GitHub; else None."""
        if field != "state" or not bot_id or not actor_id or str(actor_id) != str(bot_id) or not new_value:
            return None
        return self.store.recent_change(str(issue_id), str(new_value), time.time() - ORIGIN_WINDOW)

    @staticmethod
    def actor_mrkdwn(reason: dict) -> str:
        """Slack text for who changed the state: GitHub (<pr|owner/name#12> merged)."""
        label = f"{reason.get('repo') or 'PR'}#{reason.get('number')}"
        url = reason.get("url")
        pr = f"<{url}|{blocks.esc(label)}>" if url else blocks.esc(label)
        verb = blocks.esc(reason.get("verb") or "")
        return f"GitHub ({pr} {verb})".replace(" )", ")")

    # ---- pull_request ----------------------------------------------------
    async def pull_request(self, payload: dict) -> None:
        action = payload.get("action")
        if action not in HANDLED_ACTIONS:
            return
        pr = PullRequest.from_payload(payload)
        previous = self.store.pr(pr.repo, pr.number)
        if previous and previous.pr_updated_at and pr.updated_at and pr.updated_at < previous.pr_updated_at:
            log.info("GitHub %s#%d: ignoring an older %s event", pr.repo, pr.number, action)
            return

        projects = [p["identifier"] for p in await self.plane.projects(max_wait=WAIT)]
        wanted = parse_refs(pr.title, pr.head, pr.body, projects)
        old_refs = {r.issue_id: r for r in self.store.refs(pr.repo, pr.number)}

        resolved: dict[str, tuple[Ref, IssueView]] = {}
        unresolved: set[str] = set()  # identifiers Plane could not answer for (not a 404)
        for ident, ref in wanted.items():
            try:
                issue = await self.plane.get_issue_by_identifier(ref.project, ref.sequence, max_wait=WAIT)
            except PlaneNotFound:
                log.debug("GitHub %s#%d mentions %s, which does not exist", pr.repo, pr.number, ident)
                continue
            except PlaneError as exc:
                log.warning("GitHub %s#%d: could not look up %s (%s)", pr.repo, pr.number, ident, exc)
                unresolved.add(ident)
                continue
            if issue.id not in resolved:
                resolved[issue.id] = (ref, issue)

        done_base = self.done_branch(pr)
        if previous and previous.done_merge and pr.status == "merged":
            done_base = True  # a merge that counted keeps counting (e.g. a later edit after a default-branch change)
        self.store.save_pr(PrRow(pr.repo, pr.number, pr.url, pr.title, pr.status, pr.base, done_base,
                                 pr.updated_at or (previous.pr_updated_at if previous else None)))

        # References that are gone from the PR: drop our link, never touch the state.
        for issue_id, old in old_refs.items():
            if issue_id in resolved or old.identifier in unresolved:
                continue
            await self._remove_link(old)
            self.store.delete_ref(pr.repo, pr.number, issue_id)
            log.info("GitHub %s#%d no longer references %s; link removed", pr.repo, pr.number, old.identifier)

        title = pr.link_title()
        for issue_id, (ref, issue) in resolved.items():
            old = old_refs.get(issue_id)
            link_id = await self._ensure_link(issue, pr.url, title, old)
            self.store.save_ref(RefRow(pr.repo, pr.number, issue_id, issue.project_id, issue.identifier, ref.closing,
                                       link_id, title if link_id else None))
            if not ref.closing:
                continue
            newly_closing = old is None or not old.closing
            rule, verb = self._rule(action, pr, newly_closing, payload)
            if rule == "merged" and not done_base:
                log.info("GitHub: %s#%d merged into %s, which is not a done branch; %s keeps its state",
                         pr.repo, pr.number, pr.base, issue.identifier)
                continue
            if rule is None:
                continue
            reason = {"repo": pr.repo_display, "number": pr.number, "url": pr.url, "verb": verb}
            try:
                await self._apply(issue, rule, reason, pr)
            except PlaneError as exc:
                log.warning("GitHub %s#%d: state change for %s failed (%s)", pr.repo, pr.number, issue.identifier, exc)

    def done_branch(self, pr: "PullRequest") -> bool:
        """Is the PR's base a branch whose merges complete work items? The
        repository's own GITHUB_DONE_BRANCHES entry, else the "*" entry, else
        repository.default_branch of this very webhook."""
        overrides = dict(self.settings.github_done_branches)
        patterns = overrides.get(pr.repo) or overrides.get("*")
        if patterns is not None:
            return any(fnmatch.fnmatchcase(pr.base, pattern) for pattern in patterns)
        return bool(pr.default_branch) and pr.base == pr.default_branch

    @staticmethod
    def _rule(action: str, pr: PullRequest, newly_closing: bool, payload: dict) -> tuple[str | None, str]:
        """(rule, verb for Slack). Rules: draft, ready, merged, settle (closed:
        complete only if an earlier PR already merged)."""
        status = pr.status
        if action == "closed":
            return ("merged", "merged") if status == "merged" else ("settle", "closed")
        if action == "edited":
            if not newly_closing:
                return None, ""
            return {
                "draft": ("draft", "edited"),
                "open": ("ready", "edited"),
                "merged": ("merged", "merged"),
                "closed": ("settle", "edited"),
            }[status]
        if status not in OPEN_STATUSES:
            return None, ""
        if action == "converted_to_draft":
            return "draft", "converted to draft"
        if action == "ready_for_review":
            return "ready", "ready for review"
        if action == "review_requested":
            return ("draft", "review requested") if status == "draft" else ("ready", "review requested")
        verb = "reopened" if action == "reopened" else "opened"
        return ("draft", f"{verb} as draft") if status == "draft" else ("ready", verb)

    # ---- links -----------------------------------------------------------
    async def _ensure_link(self, issue: IssueView, url: str, title: str, old: RefRow | None) -> str | None:
        """Exactly one link per (work item, PR URL), kept titled. Returns its id."""
        plane = self.plane
        if old and old.link_id:
            if old.link_title == title:
                return old.link_id
            try:
                await plane.update_link(issue.project_id, issue.id, old.link_id, title, max_wait=WAIT)
                return old.link_id
            except PlaneNotFound:
                pass  # someone deleted it in Plane: the PR still references the item, so it comes back
        try:
            existing = next((lk for lk in await plane.list_links(issue.project_id, issue.id, max_wait=WAIT)
                             if lk.get("url") == url), None)
            if existing is None:
                try:
                    existing = await plane.create_link(issue.project_id, issue.id, url, title, max_wait=WAIT)
                except PlaneError as exc:
                    if exc.status != 400:
                        raise
                    # "URL already exists for this Issue": created meanwhile; adopt it.
                    existing = next((lk for lk in await plane.list_links(issue.project_id, issue.id, max_wait=WAIT)
                                     if lk.get("url") == url), None)
                    if existing is None:
                        raise
            elif existing.get("title") != title:
                await plane.update_link(issue.project_id, issue.id, str(existing["id"]), title, max_wait=WAIT)
            return str(existing["id"])
        except PlaneError as exc:
            log.warning("GitHub: could not link %s to %s (%s)", url, issue.identifier, exc)
            return old.link_id if old else None

    async def _remove_link(self, ref: RefRow) -> None:
        if not ref.link_id:
            return
        try:
            await self.plane.delete_link(ref.project_id, ref.issue_id, ref.link_id, max_wait=WAIT)
        except PlaneNotFound:
            pass
        except PlaneError as exc:
            log.warning("GitHub: could not remove the link on %s (%s)", ref.identifier, exc)

    # ---- states ----------------------------------------------------------
    def _warn_once(self, project_id: str, rule: str, message: str) -> None:
        if (project_id, rule) not in self._warned:
            self._warned.add((project_id, rule))
            log.warning(message)

    @staticmethod
    def _by_name(states: list[dict], name: str) -> dict | None:
        wanted = name.casefold()
        return next((s for s in states if str(s.get("name") or "").casefold() == wanted), None)

    def target_state(self, rule: str, states: list[dict], project_id: str) -> dict | None:
        s = self.settings
        if rule == "draft":
            if s.github_state_draft == "-":
                return None
            hit = self._by_name(states, s.github_state_draft)
            if hit is None:
                self._warn_once(project_id, rule, f"GitHub: project {project_id} has no state named "
                                                  f"{s.github_state_draft!r}; draft PRs do not move its work items")
            return hit
        if rule == "ready":
            if s.github_state_ready == "-":
                return None
            return self._by_name(states, s.github_state_ready) or self.target_state("draft", states, project_id)
        if rule == "merged":
            if s.github_state_merged == "-":
                return None
            if s.github_state_merged:
                hit = self._by_name(states, s.github_state_merged)
            else:
                done = sorted((st for st in states if st.get("group") == "completed"),
                              key=lambda st: (not st.get("default"), float(st.get("sequence") or 0)))
                hit = done[0] if done else None
            if hit is None:
                self._warn_once(project_id, rule, f"GitHub: project {project_id} has no "
                                                  f"{s.github_state_merged or 'completed'!r} state; merges do not "
                                                  "move its work items")
            return hit
        return None

    def _rank(self, state: dict | None, states: list[dict], project_id: str) -> float:
        if not state:
            return -1.0
        rank = float(GROUP_RANK.get(state.get("group") or "", -1))
        review = self._by_name(states, self.settings.github_state_ready) if self.settings.github_state_ready != "-" else None
        if review is not None and review.get("group") == "started" and str(review["id"]) == str(state.get("id")):
            rank += 0.5  # In Review comes after the other started states
        return rank

    async def _apply(self, issue: IssueView, rule: str, reason: dict, pr: PullRequest) -> None:
        ident = issue.identifier
        if issue.state_group in ("completed", "cancelled"):
            return  # never reopen or move a finished item
        if issue.is_intake or issue.state_group == "triage":
            return  # pending intake items are not ours to move
        if rule in ("merged", "settle"):
            # Only PRs into a done branch count: a stacked PR into a feature branch
            # neither completes the item nor holds it back.
            closing = [p for p in self.store.closing_prs(issue.id) if p.done_base]
            if any(p.status in OPEN_STATUSES for p in closing):
                log.info("GitHub: %s stays; another pull request referencing it is still open", ident)
                return
            if not any(p.done_merge for p in closing):
                return
            if rule == "settle":
                reason = {**reason, "verb": "closed; work merged earlier"}
            rule = "merged"
        states = await self.plane.states(issue.project_id, max_wait=WAIT)
        target = self.target_state(rule, states, issue.project_id)
        if target is None:
            return
        current = next((s for s in states if str(s["id"]) == str(issue.state_id)), None) or {
            "id": issue.state_id, "group": issue.state_group}
        item = self.store.item(issue.id)
        if rule != "merged" and item and item.auto_state_id and item.auto_state_id != str(issue.state_id):
            log.info("GitHub: %s was moved by someone after the last automatic change; left alone", ident)
            return
        if self._rank(target, states, issue.project_id) <= self._rank(current, states, issue.project_id):
            return  # forward only
        # Recorded before the PATCH: Plane's webhook for it may arrive before the call returns.
        self.store.set_auto(issue.id, issue.project_id, str(target["id"]), reason, time.time())
        change_id = self.store.log_change(issue.id, str(target["id"]), reason)
        try:
            await self.plane.update_issue(issue.project_id, issue.id, {"state": str(target["id"])},
                                          max_wait=WAIT, record=False)
        except PlaneError:  # refused: nothing changed in Plane
            self.store.restore_auto(issue.id, item)
            self.store.drop_change(change_id)
            raise
        log.info("GitHub: %s -> %s (%s#%d %s)", ident, target.get("name"), pr.repo, pr.number, reason.get("verb"))


def build(ctx) -> GithubService:
    return GithubService(ctx, GithubStore(ctx.store))
