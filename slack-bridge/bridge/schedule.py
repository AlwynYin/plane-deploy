"""Scheduled Slack messages: nightly digests and stale work item reminders.
Both are off by default.

Digest: per project -> channel mapping, turned on by a Plane workspace admin in
the mapping's Home tab modal (digest_settings). At each time its cron schedule
names (read in its time zone) it posts the project's unfinished work items
(identifier, title, state, assignees, age) to the mapping's channel.

Stale reminders: STALE_REMINDERS=on. At each time STALE_REMINDER_CRON names, a
work item in one of STALE_REMINDER_STATE_GROUPS that has not changed for
STALE_REMINDER_DAYS is reminded to each assignee who is mapped to a Slack user
with personal notifications (DMs) on: one DM per person listing their items, and
at most one reminder per person and work item per 7 days (stale_reminders).

The loop wakes every TICK seconds and sends what fell due since the last run,
looking back at most GRACE (a restart across a scheduled minute still sends it,
a long outage does not send stale digests). A run is recorded before it is
sent, so a crash never sends one twice.
"""
from __future__ import annotations

import asyncio
import logging
import time
from datetime import datetime, timedelta, timezone

from slack_sdk.errors import SlackApiError

from . import blocks
from .cron import CronError, latest_due, parse_cron, zone
from .plane_client import PlaneError, user_name
from .service import Bridge
from .storage import DigestSettings, ProjectChannel

log = logging.getLogger("bridge.schedule")

TICK = 30.0
GRACE = timedelta(hours=2)
WAIT = 90.0
MAX_PAGES = 10  # 1000 work items per project and run
MAX_PROJECTS = 20
REMIND_EVERY = 7 * 86400
STALE_MAX_PER_DM = 20
GROUP_ORDER = {"started": 0, "unstarted": 1, "backlog": 2, "triage": 3, "completed": 4, "cancelled": 5}
PRIORITY_ORDER = {"urgent": 0, "high": 1, "medium": 2, "low": 3, "none": 4}
DONE = ("completed", "cancelled")
STALE_KEY = "stale_reminders"


def parse_time(value) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        moment = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return moment if moment.tzinfo else moment.replace(tzinfo=timezone.utc)


class Scheduler:
    def __init__(self, ctx: Bridge):
        self.ctx = ctx
        self.settings = ctx.settings
        self.store = ctx.store

    async def run(self) -> None:
        while True:
            await asyncio.sleep(TICK)
            try:
                await self.tick()
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("scheduler tick failed")

    async def tick(self, now: datetime | None = None) -> None:
        now = now or datetime.now(timezone.utc)
        for digest in self.store.enabled_digests():
            due = self._due(digest.cron, digest.tz, now, digest.last_run_at, f"digest {digest.mapping_id}")
            if due is None:
                continue
            if digest.last_run_at is None:  # (save_digest sets it; be safe) start counting now
                self.store.digest_ran(digest.mapping_id, now.timestamp())
                continue
            mapping = self.store.get_project_channel(digest.mapping_id)
            if mapping is None:
                continue
            self.store.digest_ran(digest.mapping_id, due.timestamp())
            try:
                await self.send_digest(mapping, digest, now)
            except (PlaneError, SlackApiError) as exc:
                log.warning("digest for mapping %s not sent: %s", mapping.id, exc)
        if self.settings.stale_reminders:
            last = self.store.schedule_value(STALE_KEY)
            if last is None:  # just turned on: count from now
                self.store.set_schedule_value(STALE_KEY, now.timestamp())
                return
            s = self.settings
            due = self._due(s.stale_reminder_cron, s.stale_reminder_tz, now, last, "stale reminders")
            if due is not None:
                self.store.set_schedule_value(STALE_KEY, due.timestamp())
                try:
                    await self.send_stale_reminders(now)
                except PlaneError as exc:
                    log.warning("stale reminders not sent: %s", exc)

    @staticmethod
    def _due(cron_text: str, tz_name: str, now: datetime, last: float | None, what: str) -> datetime | None:
        try:
            cron = parse_cron(cron_text)
        except CronError as exc:
            log.warning("%s: invalid schedule %r (%s)", what, cron_text, exc)
            return None
        tz = zone(tz_name)
        if tz is None:
            log.warning("%s: unknown time zone %r", what, tz_name)
            return None
        after = datetime.fromtimestamp(last, timezone.utc) if last is not None else now - timedelta(minutes=1)
        return latest_due(cron, tz, now, after, grace=GRACE)

    # ---- Plane reads --------------------------------------------------------
    async def unfinished(self, project_id: str, groups: tuple[str, ...]) -> list[dict]:
        """Work items in the given state groups. Plane orders by state group
        (backlog, unstarted, started, completed, cancelled, others), so paging
        stops at the first finished item."""
        out: list[dict] = []
        states = {str(s["id"]): s for s in await self.ctx.plane.states(project_id, max_wait=WAIT)}
        def group(item: dict) -> str:
            state = item.get("state")
            return ((state if isinstance(state, dict) else states.get(str(state))) or {}).get("group") or ""

        items = await self.ctx.plane.list_issues(
            project_id, order_by="state__group", expand="state,assignees", max_pages=MAX_PAGES,
            stop=lambda item: group(item) in DONE, max_wait=WAIT,
        )
        for item in items:
            state = item.get("state")
            if not isinstance(state, dict):
                state = states.get(str(state)) or {}
            item = {**item, "state": state}
            if (state.get("group") or "") in groups:
                out.append(item)
        return out

    def _row(self, project: dict, item: dict, now: datetime) -> dict:
        identifier = f"{project['identifier']}-{item.get('sequence_id')}"
        created = parse_time(item.get("created_at")) or now
        updated = parse_time(item.get("updated_at")) or created
        assignees = [a for a in item.get("assignees") or [] if isinstance(a, dict)]
        return {
            "id": str(item.get("id")),
            "identifier": identifier,
            "url": self.ctx.plane.issue_url(identifier),
            "title": item.get("name") or "",
            "state": (item.get("state") or {}).get("name") or "—",
            "group": (item.get("state") or {}).get("group") or "",
            "priority": item.get("priority") or "none",
            "assignees": ", ".join(user_name(a) for a in assignees),
            "assignee_ids": [str(a.get("id")) for a in assignees] or [str(a) for a in item.get("assignees") or [] if isinstance(a, str)],
            "age_days": max(0, (now - created).days),
            "idle_days": max(0, (now - updated).days),
            "created": created,
        }

    # ---- digest -----------------------------------------------------------------
    async def send_digest(self, mapping: ProjectChannel, digest: DigestSettings, now: datetime) -> str | None:
        project = await self.ctx.plane.project(mapping.project_id, max_wait=WAIT)
        if project is None:
            log.warning("digest for mapping %s skipped: the bot is not in the project", mapping.id)
            return None
        rows = [self._row(project, item, now) for item in await self.unfinished(mapping.project_id, digest.state_groups)]
        rows.sort(key=lambda r: (GROUP_ORDER.get(r["group"], 9), PRIORITY_ORDER.get(r["priority"], 9), r["created"]))
        text, message = blocks.digest_message(
            project=f"{project['identifier']} · {project['name']}",
            items=rows[: digest.max_items],
            total=len(rows),
            at_channel=digest.at_channel,
            plane_url=f"{self.settings.plane_base_url}/{self.settings.plane_workspace_slug}/projects/{mapping.project_id}/issues/",
        )
        resp = await self.ctx.slack.chat_postMessage(
            channel=mapping.channel, text=text, blocks=message, unfurl_links=False, unfurl_media=False
        )
        log.info("digest for %s posted to %s (%d items)", project["identifier"], mapping.channel, len(rows))
        return resp.get("ts")

    # ---- stale reminders -------------------------------------------------------
    async def send_stale_reminders(self, now: datetime) -> int:
        """Returns how many DMs were sent."""
        s = self.settings
        cutoff = now - timedelta(days=s.stale_reminder_days)
        recent = now.timestamp() - REMIND_EVERY
        per_person: dict[str, list[dict]] = {}
        for project in (await self.ctx.plane.projects(max_wait=WAIT))[:MAX_PROJECTS]:
            try:
                items = await self.unfinished(str(project["id"]), s.stale_reminder_state_groups)
            except PlaneError as exc:
                log.warning("stale reminders: project %s skipped (%s)", project.get("identifier"), exc)
                continue
            for item in items:
                row = self._row(project, item, now)
                updated = parse_time(item.get("updated_at"))
                if updated is None or updated > cutoff:
                    continue
                for uid in row["assignee_ids"]:
                    if not self.store.slack_users_for_plane_user(uid, dm_only=True):
                        continue  # not mapped to Slack, or DMs off
                    if self.store.reminded_since(uid, row["id"], recent):
                        continue
                    per_person.setdefault(uid, []).append(row)
        sent = 0
        for uid, rows in per_person.items():
            rows = sorted(rows, key=lambda r: -r["idle_days"])[:STALE_MAX_PER_DM]
            text, message = blocks.stale_message(rows, s.stale_reminder_days)
            delivered = False
            for slack_id in self.store.slack_users_for_plane_user(uid, dm_only=True):
                try:
                    await self.ctx.slack.chat_postMessage(channel=slack_id, text=text, blocks=message, unfurl_links=False)
                    delivered = True
                    sent += 1
                except SlackApiError as exc:
                    log.warning("stale reminder DM to %s failed: %s", slack_id, exc.response.get("error"))
            if delivered:
                at = now.timestamp()
                for row in rows:
                    self.store.note_reminder(uid, row["id"], at)
        if time.time() - (self.store.schedule_value("stale_prune") or 0) > 86400:
            self.store.prune_reminders()
            self.store.set_schedule_value("stale_prune", time.time())
        return sent
