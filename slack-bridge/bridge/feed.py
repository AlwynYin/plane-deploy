"""Pockymoe event feed: GET /pockymoe/feed (contract: FEED.md).

Only active when POCKYMOE_FEED_TOKEN is set. Three parts:

  FeedHub       long-poll wake-ups. A waiter awaits an asyncio.Event that is
                replaced on every append; it holds no DB connection while it
                waits, and it also returns when the client disconnects or the
                server shuts down. At most MAX_WAITERS requests wait at once.
  FeedProducer  `accept()` runs inside the webhook request and stores the
                (trimmed) delivery in feed_pending before Plane gets its 200.
                Its own worker task enriches pending deliveries in order and
                appends them to the log. It is independent of the Slack worker,
                so a slow or failing enrichment never delays Slack.
  handler       the HTTP endpoint: auth, parameters, range checks, page.

Enrichment uses the bridge's cached Plane lookups (projects, states, labels,
members; TTL CACHE_TTL_SECONDS) and the 60 s work-item cache shared with the
Slack side. New Plane requests per event: none for work-item events while the
caches are warm; at most one get_issue for a comment event; one for a parent
change. Rate-limit waits are bounded by ENRICH_MAX_WAIT. If enrichment still
fails after ENRICH_ATTEMPTS tries, the event is appended anyway with
"enrichment": "partial": every value the webhook payload itself carries is
filled in, values that needed a lookup are null, and the failure is in
"enrichmentError". An event is never dropped for an enrichment failure.
"""
from __future__ import annotations

import asyncio
import hmac
import logging
import re
import time
from collections import OrderedDict, deque
from html.parser import HTMLParser

from fastapi import Request
from fastapi.responses import JSONResponse

from .feed_store import FeedStore
from .plane_client import PlaneClient, user_name
from .service import is_bridge_comment
from .webhook_handlers import ATTRIBUTION, SILENT_FIELDS, normalize_field

log = logging.getLogger("bridge.feed")

MAX_WAIT = 50
MAX_LIMIT = 100
DEFAULT_LIMIT = 50
MAX_WAITERS = 20
ENRICH_ATTEMPTS = 3
ENRICH_BACKOFF = (5.0, 20.0)  # seconds before attempts 2 and 3
ENRICH_MAX_WAIT = 30.0  # longest single wait for a Plane rate limit
PRUNE_EVERY = 3600.0
AUTH_FAILURES_PER_MINUTE = 30
OWN_WRITE_TTL = 300.0

TITLE_MAX = 300
TEXT_MAX = 4000
NAME_MAX = 100
VALUE_MAX = 300
LIST_FIELDS = {"labels", "assignees", "modules"}
UNRESOLVED_FIELDS = {"cycle", "modules", "type", "estimate_point"}  # ids we have no lookup for
UUID_LIKE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-", re.I)
FEED_FIELD_NAMES = {"name": "title", "description_html": "description"}
PRIORITIES = {"urgent", "high", "medium", "low", "none"}
# Large payload members the feed never needs; dropped before storing a pending delivery.
HEAVY_KEYS = ("description_binary", "description_json", "description", "comment_json", "description_stripped",
              "comment_stripped", "attachments")


# =============================================================================
# text helpers
# =============================================================================
class _Text(HTMLParser):
    BLOCK = {"p", "div", "li", "ul", "ol", "h1", "h2", "h3", "h4", "h5", "h6", "blockquote", "pre", "tr", "table"}

    def __init__(self, mention):
        super().__init__(convert_charrefs=True)
        self.out: list[str] = []
        self.mention = mention

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag == "br":
            self.out.append("\n")
        elif tag in self.BLOCK:
            self.out.append("\n")
            if tag == "li":
                self.out.append("- ")
        elif tag == "img":
            self.out.append("[image]")
        elif tag == "mention-component":
            self.out.append("@" + self.mention(a.get("entity_identifier") or ""))
        elif tag == "image-component":
            self.out.append("[image]")
        elif tag == "attachment-component":
            self.out.append(f"[file: {a.get('name') or a.get('title') or 'attachment'}]")

    def handle_endtag(self, tag):
        if tag in self.BLOCK:
            self.out.append("\n")

    def handle_data(self, data):
        self.out.append(data)


def html_to_text(html: str | None, mention=lambda _id: "someone") -> str:
    if not html:
        return ""
    parser = _Text(mention)
    try:
        parser.feed(html)
        parser.close()
    except Exception:  # malformed HTML: keep what was parsed
        pass
    text = "".join(parser.out)
    text = re.sub(r"[ \t\r\f\v ]+", " ", text)
    text = re.sub(r" *\n *", "\n", text)
    text = re.sub(r"\n{2,}(?=- )", "\n", text)  # list items: one per line, no blank lines between
    return re.sub(r"\n{3,}", "\n\n", text).strip()


def cut(value, limit: int) -> tuple[str, bool]:
    text = value if isinstance(value, str) else ("" if value is None else str(value))
    if len(text) <= limit:
        return text, False
    return text[: limit - 1].rstrip() + "…", True


def short(value, limit: int = NAME_MAX) -> str | None:
    if value is None or value == "":
        return None
    return cut(value, limit)[0]


def iso(value) -> str | None:
    """Plane timestamps ('2026-11-29T22:08:39.120420Z' or +00:00) -> RFC 3339 UTC, seconds."""
    if not isinstance(value, str) or not re.match(r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d", value):
        return None
    return value[:19] + "Z"  # Plane stores and sends UTC


def now_iso() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def _as_list(value) -> list[str]:
    if value is None or value == "":
        return []
    if isinstance(value, (list, tuple, set)):
        return [str(v) for v in value]
    return [str(value)]


# =============================================================================
# long-poll hub
# =============================================================================
class FeedHub:
    def __init__(self, head: int):
        self.head = head
        self._changed = asyncio.Event()
        self.waiters = 0
        self.closed = False

    def published(self, new_head: int) -> None:
        if new_head > self.head:
            self.head = new_head
        changed, self._changed = self._changed, asyncio.Event()
        changed.set()

    def close(self) -> None:
        """Server shutdown: release every waiter now (they answer an empty page)."""
        self.closed = True
        self._changed.set()

    async def wait(self, after: int, seconds: float, disconnected: asyncio.Future | None = None) -> str:
        """Wait until head > after. Returns 'event', 'timeout', 'closed' or 'disconnected'."""
        deadline = asyncio.get_running_loop().time() + seconds
        while self.head <= after:
            if self.closed:
                return "closed"
            remaining = deadline - asyncio.get_running_loop().time()
            if remaining <= 0:
                return "timeout"
            changed = asyncio.ensure_future(self._changed.wait())
            waits = {changed} | ({disconnected} if disconnected is not None else set())
            try:
                done, _ = await asyncio.wait(waits, timeout=remaining, return_when=asyncio.FIRST_COMPLETED)
            finally:
                changed.cancel()
            if disconnected is not None and disconnected in done:
                return "disconnected"
        return "event"


# =============================================================================
# own-write registry (origin: "slack")
# =============================================================================
class OwnWrites:
    """Recent Plane writes the bridge made for Slack users, so the feed can mark
    the webhook they cause as origin "slack" even when a personal token (not
    the bot) made them. Writes by the bot account are recognised by the actor
    alone. In memory: lost on restart, which only affects events whose webhook
    arrives across a restart."""

    def __init__(self, ttl: float = OWN_WRITE_TTL, cap: int = 2000, clock=time.monotonic):
        self.ttl, self.cap, self.clock = ttl, cap, clock
        self._items: OrderedDict[tuple, float] = OrderedDict()

    def note(self, *key) -> None:
        self._items[key] = self.clock() + self.ttl
        self._items.move_to_end(key)
        while len(self._items) > self.cap:
            self._items.popitem(last=False)

    def seen(self, *key) -> bool:
        expires = self._items.get(key)
        return expires is not None and expires >= self.clock()

    # PlaneClient write hook: (kind, project_id, issue_id, detail)
    def __call__(self, kind: str, project_id: str, issue_id: str | None, detail) -> None:
        if kind == "issue_created" and issue_id:
            self.note("issue", str(issue_id), "*created")
        elif kind == "issue_updated" and issue_id:
            for field in detail or ():
                self.note("issue", str(issue_id), normalize_field(field))
        elif kind in ("comment_created", "comment_updated") and detail:
            self.note("comment", str(detail))


# =============================================================================
# producer: webhook delivery -> enriched event
# =============================================================================
def feed_key(delivery: str) -> str:
    return delivery if delivery.startswith("sha256:") else "plane:" + delivery


def wanted(payload: dict) -> bool:
    """Which Plane deliveries become feed events (FEED.md table)."""
    event, action = payload.get("event"), payload.get("action")
    activity = payload.get("activity") or {}
    field = normalize_field(activity.get("field"))
    if event == "issue" and action == "created":
        return True
    if event == "issue" and action == "updated":
        return field is not None and (field not in SILENT_FIELDS or field == "description_html")
    if event == "issue_comment" and action == "created":
        return True
    if event == "issue_comment" and action == "updated":
        return field in (None, "comment_html")
    return False


def trim(payload: dict) -> dict:
    data = dict(payload.get("data") or {})
    for k in HEAVY_KEYS:
        data.pop(k, None)
    activity = dict(payload.get("activity") or {})
    if normalize_field(activity.get("field")) == "description_html":
        activity["old_value"] = None  # never shown; can be large
    return {"event": payload.get("event"), "action": payload.get("action"), "data": data, "activity": activity}


class FeedProducer:
    def __init__(self, ctx, store: FeedStore, hub: FeedHub, own_writes: OwnWrites, *, sleep=asyncio.sleep):
        self.ctx = ctx
        self.plane: PlaneClient = ctx.plane
        self.store = store
        self.hub = hub
        self.own = own_writes
        self._sleep = sleep
        self._wake = asyncio.Event()
        self.enrich_max_wait = ENRICH_MAX_WAIT

    # ---- in the webhook request ---------------------------------------------
    def accept(self, payload: dict, delivery: str) -> None:
        """Never raises: the Slack side must not be affected by the feed."""
        try:
            if not wanted(payload):
                return
            self.store.add_pending(feed_key(delivery), trim(payload))
            self._wake.set()
        except Exception:
            log.exception("feed: could not queue a webhook delivery")

    # ---- worker ---------------------------------------------------------------
    async def run(self) -> None:
        last_prune = 0.0
        while True:
            self._wake.clear()  # before looking: an accept() from now on wakes the wait below
            try:
                if time.monotonic() - last_prune >= PRUNE_EVERY:
                    pruned = self.store.prune()
                    if pruned:
                        log.info("feed: pruned %d old events", pruned)
                    last_prune = time.monotonic()
                worked = await self.step()
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("feed worker step failed")
                worked = False
                await self._sleep(5.0)
            if not worked:
                try:
                    await asyncio.wait_for(self._wake.wait(), timeout=PRUNE_EVERY)
                except asyncio.TimeoutError:
                    pass

    async def step(self) -> bool:
        """Handle the oldest pending delivery. False when there is none."""
        pending = self.store.next_pending()
        if pending is None:
            return False
        try:
            event = await self.enrich(pending.payload, received_at=pending.received_at)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            attempts = pending.attempts + 1
            reason = _reason(exc)
            if attempts < ENRICH_ATTEMPTS:
                self.store.note_failure(pending.seq, reason)
                log.warning("feed: enrichment failed (%s), attempt %d of %d", reason, attempts, ENRICH_ATTEMPTS)
                await self._sleep(ENRICH_BACKOFF[min(attempts, len(ENRICH_BACKOFF)) - 1])
                return True
            log.warning("feed: enrichment failed %d times (%s); emitting a partial event", attempts, reason)
            event = self.partial(pending.payload, reason, received_at=pending.received_at)
        new_id = self.store.append(pending.seq, pending.key, {"key": pending.key, **event})
        if new_id is not None:
            self.hub.published(new_id)
        return True

    # ---- enrichment ---------------------------------------------------------
    async def _members(self) -> dict[str, dict]:
        rows = await self.plane.workspace_members(max_wait=self.enrich_max_wait)
        out = {}
        for m in rows:
            mid = str(m.get("id") or m.get("member_id") or "")
            if mid:
                out[mid] = m
        return out

    @staticmethod
    def _person(user: dict | None) -> dict | None:
        if not isinstance(user, dict) or not user.get("id"):
            return None
        return {
            "id": str(user["id"]),
            "name": short(user_name(user)) or "Someone",
            "email": (str(user.get("email")).strip().lower() or None) if user.get("email") else None,
        }

    def _person_by_id(self, uid, members: dict) -> dict | None:
        if not uid:
            return None
        m = members.get(str(uid))
        if m is None:
            return {"id": str(uid), "name": None, "email": None}
        return self._person({**m, "id": str(uid)})

    async def _project(self, project_id: str) -> dict | None:
        return await self.plane.project(project_id, max_wait=self.enrich_max_wait)

    def _origin(self, payload: dict, bot_id: str | None) -> str:
        event = payload.get("event")
        data = payload.get("data") or {}
        actor = (payload.get("activity") or {}).get("actor") or {}
        actor_id = str(actor.get("id") or "")
        if _github_caused(payload, self.ctx, bot_id):
            return "github"
        if bot_id and actor_id == bot_id:
            return "slack"
        if event == "issue_comment":
            cid = str(data.get("id") or "")
            if is_bridge_comment(data) or self.own.seen("comment", cid):
                return "slack"
            if any(r.origin == "slack" for r in self.ctx.store.messages_for_comment(cid)):
                return "slack"
            return "plane"
        iid = str(data.get("id") or "")
        if payload.get("action") == "created":
            return "slack" if self.own.seen("issue", iid, "*created") else "plane"
        field = normalize_field((payload.get("activity") or {}).get("field"))
        return "slack" if self.own.seen("issue", iid, field) else "plane"

    async def enrich(self, payload: dict, *, received_at: float | None = None) -> dict:
        event, action = payload.get("event"), payload.get("action")
        data = payload.get("data") or {}
        activity = payload.get("activity") or {}
        members = await self._members()
        bot_id = await self.ctx.bot_plane_id()
        mention = lambda uid: (members.get(uid) and short(user_name(members[uid]))) or "someone"  # noqa: E731
        actor = self._person(activity.get("actor"))
        origin = self._origin(payload, bot_id)
        if event == "issue":
            issue = await self.plane.view_from(data, max_wait=self.enrich_max_wait)
            raw_project = await self._project(issue.project_id)
            work_item = self._work_item(issue, raw_project, members, mention, created_by=data.get("created_by"),
                                        created_at=data.get("created_at"), updated_at=data.get("updated_at"))
            changes = []
            if action == "updated":
                changes = [await self._change(activity, issue, members)]
            return {
                "type": "work_item.created" if action == "created" else "work_item.updated",
                "occurredAt": iso(data.get("updated_at") if action == "updated" else data.get("created_at")) or now_iso(),
                "actor": actor,
                "origin": origin,
                "enrichment": "full",
                "workItem": work_item,
                "changes": changes,
                "comment": None,
            }
        # comments
        project_id, issue_id = str(data.get("project") or ""), str(data.get("issue") or "")
        issue = await self.ctx.get_issue(project_id, issue_id, max_wait=self.enrich_max_wait)
        raw_project = await self._project(project_id)
        previous = self.store.latest_for_work_item(issue.id) or {}
        prev_wi = previous.get("workItem") or {}
        work_item = self._work_item(
            issue, raw_project, members, mention,
            created_by=(prev_wi.get("createdBy") or {}).get("id"),
            created_at=prev_wi.get("createdAt"), updated_at=None,
        )
        return {
            "type": "comment.created" if action == "created" else "comment.updated",
            "occurredAt": iso(data.get("updated_at") if action == "updated" else data.get("created_at")) or now_iso(),
            "actor": actor,
            "origin": origin,
            "enrichment": "full",
            "workItem": work_item,
            "changes": [],
            "comment": self._comment(data, activity, members, mention, bot_id, origin),
        }

    def _work_item(self, issue, raw_project, members, mention, *, created_by, created_at, updated_at) -> dict:
        description, truncated = cut(html_to_text(_strip_attribution(issue.description_html), mention), TEXT_MAX)
        seq = None
        if "-" in issue.identifier:
            tail = issue.identifier.rsplit("-", 1)[1]
            seq = int(tail) if tail.isdigit() else None
        return {
            "id": issue.id,
            "sequenceId": seq,
            "identifier": issue.identifier if raw_project else None,
            "url": issue.url if (raw_project or issue.is_intake) else None,
            "title": cut(issue.name, TITLE_MAX)[0],
            "description": description,
            "descriptionTruncated": truncated,
            "priority": issue.priority if issue.priority in PRIORITIES else "none",
            "state": {"id": issue.state_id, "name": short(issue.state_name) if issue.state_name != "—" else None,
                      "group": issue.state_group or None},
            "labels": [{"id": str(lb.get("id")), "name": short(lb.get("name"))} for lb in issue.labels],
            "assignees": [self._person(a) or {"id": str(a.get("id")), "name": None, "email": None}
                          for a in issue.assignees],
            "project": {"id": issue.project_id,
                        "identifier": (raw_project or {}).get("identifier"),
                        "name": short((raw_project or {}).get("name"))},
            "createdBy": self._person_by_id(created_by, members) if isinstance(created_by, str) else
                         (created_by if isinstance(created_by, dict) else None),
            "createdAt": iso(created_at),
            "updatedAt": iso(updated_at),
            "isIntake": bool(issue.is_intake),
        }

    def _comment(self, data, activity, members, mention, bot_id, origin) -> dict:
        editor = activity.get("actor") or {}
        author_id = str(data.get("actor") or data.get("created_by") or editor.get("id") or "")
        author = self._person(editor) if author_id == str(editor.get("id") or "") else self._person_by_id(author_id, members)
        html = data.get("comment_html") or ""
        m = ATTRIBUTION.match(html) if bot_id and author_id == bot_id else None
        if m:
            html = html[m.end():]
            author = {**(author or {"id": author_id, "email": None}), "name": short(f"{m.group(1)} (via Slack)")}
        text, truncated = cut(html_to_text(html, mention), TEXT_MAX)
        return {
            "id": str(data.get("id") or ""),
            "text": text,
            "textTruncated": truncated,
            "author": author,
            "createdAt": iso(data.get("created_at")),
            "viaSlack": origin == "slack",
        }

    async def _change(self, activity: dict, issue, members: dict) -> dict:
        raw_field = normalize_field(activity.get("field")) or ""
        field = FEED_FIELD_NAMES.get(raw_field, raw_field)
        old, new = activity.get("old_value"), activity.get("new_value")
        entry: dict = {"field": field, "old": None, "new": None}
        if field == "description":
            return entry
        if field == "state":
            states = {str(s["id"]): s for s in await self.plane.states(issue.project_id, max_wait=self.enrich_max_wait)}
            entry["old"] = short((states.get(str(old)) or {}).get("name")) if old else None
            entry["new"] = short((states.get(str(new)) or {}).get("name")) if new else None
            return entry
        if field in ("labels", "assignees"):
            before, after = _as_list(old), _as_list(new)
            if field == "labels":
                pool = {str(lb["id"]): lb for lb in await self.plane.labels(issue.project_id, max_wait=self.enrich_max_wait)}
                name = lambda i: short((pool.get(i) or {}).get("name")) or "unknown"  # noqa: E731
            else:
                name = lambda i: short(user_name(members[i])) if i in members else "unknown"  # noqa: E731
            added = [i for i in after if i not in before]
            removed = [i for i in before if i not in after]
            entry.update(
                old=[name(i) for i in before] or None,
                new=[name(i) for i in after] or None,
                added=[name(i) for i in added],
                removed=[name(i) for i in removed],
            )
            if field == "assignees":
                email = lambda i: (members.get(i) or {}).get("email")  # noqa: E731
                entry["addedEmails"] = [e.lower() for e in map(email, added) if e]
                entry["removedEmails"] = [e.lower() for e in map(email, removed) if e]
            return entry
        if field in UNRESOLVED_FIELDS:
            if field == "modules":
                entry.update(added=[], removed=[])
            return entry
        if field == "parent":
            for key, value in (("old", old), ("new", new)):
                if value:
                    try:
                        parent = await self.ctx.get_issue(issue.project_id, str(value), max_wait=self.enrich_max_wait)
                        entry[key] = parent.identifier
                    except Exception:
                        entry[key] = None
            return entry
        if field in ("start_date", "target_date"):
            entry["old"] = str(old)[:10] if old else None
            entry["new"] = str(new)[:10] if new else None
            return entry
        for key, value in (("old", old), ("new", new)):
            if isinstance(value, (str, int, float)) and not isinstance(value, bool) and value != "" \
                    and not UUID_LIKE.match(str(value)):
                entry[key] = cut(str(value), VALUE_MAX)[0]
        return entry

    # ---- fallback ---------------------------------------------------------
    def partial(self, payload: dict, reason: str, *, received_at: float | None = None) -> dict:
        """What the webhook payload alone says. Lookup values are null."""
        event, action = payload.get("event"), payload.get("action")
        data = payload.get("data") or {}
        activity = payload.get("activity") or {}
        actor = self._person(activity.get("actor"))
        occurred = iso(data.get("updated_at") if action == "updated" else data.get("created_at")) or now_iso()
        base = {
            "occurredAt": occurred,
            "actor": actor,
            "origin": ("github" if _github_caused(payload, self.ctx, getattr(self.ctx, "_bot_plane_id", None))
                       else "slack" if _bot_like(payload, self.ctx) else "plane"),
            "enrichment": "partial",
            "enrichmentError": reason[:300],
        }
        if event == "issue":
            state = data.get("state") if isinstance(data.get("state"), dict) else {}
            project_id = data["project"]["id"] if isinstance(data.get("project"), dict) else str(data.get("project") or "")
            description, truncated = cut(html_to_text(_strip_attribution(data.get("description_html") or "")), TEXT_MAX)
            wi = {
                "id": str(data.get("id") or ""), "sequenceId": data.get("sequence_id"),
                "identifier": None, "url": None,
                "title": cut(data.get("name") or "", TITLE_MAX)[0],
                "description": description, "descriptionTruncated": truncated,
                "priority": data.get("priority") if data.get("priority") in PRIORITIES else "none",
                "state": {"id": state.get("id"), "name": short(state.get("name")), "group": state.get("group")},
                "labels": [{"id": str(lb.get("id")), "name": short(lb.get("name"))}
                           for lb in data.get("labels") or [] if isinstance(lb, dict)],
                "assignees": [self._person(a) for a in data.get("assignees") or [] if isinstance(a, dict)],
                "project": {"id": project_id, "identifier": None, "name": None},
                "createdBy": {"id": str(data["created_by"]), "name": None, "email": None} if isinstance(data.get("created_by"), str) else None,
                "createdAt": iso(data.get("created_at")), "updatedAt": iso(data.get("updated_at")),
                "isIntake": (state.get("group") == "triage"),
            }
            changes = []
            if action == "updated":
                raw_field = normalize_field(activity.get("field")) or ""
                field = FEED_FIELD_NAMES.get(raw_field, raw_field)
                change = {"field": field, "old": None, "new": None}
                if field in ("title", "priority", "start_date", "target_date"):
                    for key in ("old", "new"):
                        value = activity.get(f"{key}_value")
                        change[key] = cut(str(value), VALUE_MAX)[0] if value not in (None, "") else None
                if field in LIST_FIELDS:
                    change.update(added=[], removed=[])
                changes = [change]
            return {**base, "type": "work_item.created" if action == "created" else "work_item.updated",
                    "workItem": wi, "changes": changes, "comment": None}
        text, truncated = cut(html_to_text(data.get("comment_html") or ""), TEXT_MAX)
        return {
            **base,
            "type": "comment.created" if action == "created" else "comment.updated",
            "workItem": {
                "id": str(data.get("issue") or ""), "sequenceId": None, "identifier": None, "url": None,
                "title": None, "description": None, "descriptionTruncated": False, "priority": None,
                "state": {"id": None, "name": None, "group": None}, "labels": [], "assignees": [],
                "project": {"id": str(data.get("project") or ""), "identifier": None, "name": None},
                "createdBy": None, "createdAt": None, "updatedAt": None, "isIntake": False,
            },
            "changes": [],
            "comment": {"id": str(data.get("id") or ""), "text": text, "textTruncated": truncated,
                        "author": actor, "createdAt": iso(data.get("created_at")),
                        "viaSlack": base["origin"] == "slack"},
        }


def _github_caused(payload: dict, ctx, bot_id: str | None) -> bool:
    """A work item state change the bridge made for a GitHub pull request."""
    github = getattr(ctx, "github", None)
    if github is None or payload.get("event") != "issue" or payload.get("action") != "updated":
        return False
    activity = payload.get("activity") or {}
    actor_id = str((activity.get("actor") or {}).get("id") or "")
    issue_id = str((payload.get("data") or {}).get("id") or "")
    field = normalize_field(activity.get("field"))
    return github.caused(issue_id, field, activity.get("new_value"), actor_id, bot_id) is not None


def _bot_like(payload: dict, ctx) -> bool:
    actor_id = str(((payload.get("activity") or {}).get("actor") or {}).get("id") or "")
    bot = getattr(ctx, "_bot_plane_id", None)
    return bool(bot and actor_id == bot) or (payload.get("event") == "issue_comment" and is_bridge_comment(payload.get("data") or {}))


def _strip_attribution(html: str | None) -> str:
    html = html or ""
    m = ATTRIBUTION.match(html)
    return html[m.end():] if m else html


def _reason(exc: Exception) -> str:
    text = str(exc) or exc.__class__.__name__
    return f"{exc.__class__.__name__}: {text}"[:300]


# =============================================================================
# HTTP
# =============================================================================
class AuthLimiter:
    def __init__(self, per_minute: int = AUTH_FAILURES_PER_MINUTE, clock=time.monotonic):
        self.per_minute, self.clock = per_minute, clock
        self._hits: dict[str, deque] = {}

    def blocked(self, client: str) -> bool:
        q = self._hits.get(client)
        if not q:
            return False
        while q and q[0] < self.clock() - 60:
            q.popleft()
        return len(q) >= self.per_minute

    def failed(self, client: str) -> None:
        self._hits.setdefault(client, deque()).append(self.clock())
        if len(self._hits) > 10000:
            self._hits.pop(next(iter(self._hits)))


def client_key(request: Request) -> str:
    # Railway's proxy appends the real peer to X-Forwarded-For; the rightmost entry is the one it added.
    forwarded = request.headers.get("x-forwarded-for")
    if forwarded:
        return forwarded.split(",")[-1].strip()
    return request.client.host if request.client else "?"


def _err(status: int, code: str, message: str, **extra) -> JSONResponse:
    headers = {"Cache-Control": "no-store"}
    if status == 401:
        headers["WWW-Authenticate"] = "Bearer"
    if status == 429:
        headers["Retry-After"] = str(extra.pop("retry_after", 5))
    return JSONResponse({"error": code, "message": message, **extra}, status_code=status, headers=headers)


def _int(request: Request, name: str, default: int | None) -> int:
    raw = request.query_params.get(name)
    if raw is None or raw == "":
        if default is None:
            raise ValueError(f"{name} is required")
        return default
    if not re.fullmatch(r"-?\d{1,18}", raw.strip()):
        raise ValueError(f"{name} must be an integer")
    return int(raw)


async def _watch_disconnect(request: Request) -> None:
    """Completes when the client goes away. For a GET the body is empty, so the
    next ASGI receive() only returns on disconnect: no polling."""
    while True:
        message = await request.receive()
        if message.get("type") == "http.disconnect":
            return


class FeedService:
    def __init__(self, token: str, store: FeedStore, hub: FeedHub, producer: FeedProducer):
        self._token = token.encode()
        self.store, self.hub, self.producer = store, hub, producer
        self.limiter = AuthLimiter()
        self.max_waiters = MAX_WAITERS

    def _authorized(self, request: Request) -> bool:
        header = request.headers.get("authorization") or ""
        scheme, _, presented = header.partition(" ")
        if scheme.lower() != "bearer":
            presented = ""
        # compare_digest on bytes of possibly different length still runs in constant time per input.
        return hmac.compare_digest(presented.strip().encode(), self._token)

    def _check(self, request: Request) -> JSONResponse | None:
        client = client_key(request)
        if self.limiter.blocked(client):
            return _err(429, "rate_limited", "too many failed authentication attempts", retry_after=60)
        if not self._authorized(request):
            self.limiter.failed(client)
            return _err(401, "unauthorized", "missing or invalid bearer token")
        return None

    async def feed(self, request: Request) -> JSONResponse:
        refused = self._check(request)
        if refused:
            return refused
        try:
            after = _int(request, "after", None)
            wait = max(0, min(MAX_WAIT, _int(request, "wait", 0)))
            limit = max(0, min(MAX_LIMIT, _int(request, "limit", DEFAULT_LIMIT)))
        except ValueError as exc:
            return _err(400, "bad_request", str(exc))
        if after < 0:
            return _err(400, "bad_request", "after must be >= 0")
        bounds = self.store.bounds()
        if limit > 0:
            if after < bounds.oldest - 1:
                return _err(410, "cursor_expired", "events after this cursor were pruned",
                            oldest=bounds.oldest, head=bounds.head, epoch=bounds.epoch)
            if after > bounds.head:
                return _err(409, "cursor_ahead", "cursor is beyond the newest event",
                            oldest=bounds.oldest, head=bounds.head, epoch=bounds.epoch)
            if wait > 0 and self.hub.head <= after:
                if self.hub.waiters >= self.max_waiters:
                    return _err(429, "too_many_waiters", "too many requests are waiting; retry shortly", retry_after=5)
                self.hub.waiters += 1
                watcher = asyncio.ensure_future(_watch_disconnect(request))
                try:
                    outcome = await self.hub.wait(after, wait, watcher)
                finally:
                    watcher.cancel()
                    self.hub.waiters -= 1
                if outcome == "disconnected":
                    return JSONResponse({"error": "client_disconnected"}, status_code=499)
                bounds = self.store.bounds()
        events, more = self.store.page(after, limit)
        return JSONResponse(
            {
                "events": events,
                "cursor": events[-1]["id"] if events else after,
                "head": bounds.head,
                "oldest": bounds.oldest,
                "epoch": bounds.epoch,
                "more": more,
            },
            headers={"Cache-Control": "no-store"},
        )

    async def latest(self, request: Request) -> JSONResponse:
        refused = self._check(request)
        if refused:
            return refused
        identifier = (request.query_params.get("identifier") or "").strip()
        if not re.fullmatch(r"[A-Za-z0-9]{1,12}-\d{1,9}", identifier):
            return _err(400, "bad_request", "identifier must look like PROJ-12")
        event = self.store.latest(identifier)
        if event is None:
            return _err(404, "not_found", "no retained event for this work item")
        return JSONResponse({"event": event}, headers={"Cache-Control": "no-store"})


def build(ctx, token: str) -> FeedService:
    """Create the feed (tables, hub, producer) and hook the Plane write registry."""
    store = FeedStore(ctx.store)
    hub = FeedHub(store.bounds().head)
    own = OwnWrites()
    ctx.plane.on_write = own
    producer = FeedProducer(ctx, store, hub, own)
    return FeedService(token, store, hub, producer)
