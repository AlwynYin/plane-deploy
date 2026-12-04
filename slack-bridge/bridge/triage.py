"""Slack bug triage: reports in chosen channels -> Pockymoe feed -> work item -> back to Slack.

Contract with Pockymoe: FEED.md revision 4 (`slack.report`).

1. Detection. In a triage channel (TRIAGE_CHANNELS, or turned on by a Plane
   workspace admin on the Home tab), a message from a person that contains
   `[bug]` (any case) or mentions the app is a report. The bridge records it
   once per message (channel + ts), reacts with TRIAGE_SEEN_EMOJI as the bot and,
   with the Pockymoe feed on, appends a `slack.report` event. Edits, bot
   messages and messages elsewhere are ignored.
2. Link-back. Pockymoe creates the work item with external_source "slack" and
   external_id "<team>:<channel>:<ts>" (the event's `ref` without "slack:").
   On the Plane work item webhook (created, or an external_id change) and in a
   periodic fallback sweep, a work item whose external id names a recorded,
   unlinked report gets: the work item card as a reply in the report's thread,
   the seen reaction swapped for TRIAGE_RECORDED_EMOJI, and the thread linked to
   the item with sync on (the "Link work item" path). Once per report. An
   external id that names no recorded report does nothing.
"""
from __future__ import annotations

import asyncio
import logging
import re
import time
from datetime import datetime, timezone

from slack_sdk.errors import SlackApiError

from .mrkdwn import slack_text_to_plain_stripped
from .plane_client import PlaneError
from .service import EXTERNAL_SOURCE, Bridge
from .storage import SlackReport

log = logging.getLogger("bridge.triage")

BUG_TAG = re.compile(r"\[bug\]", re.I)
TEXT_MAX = 8000
REPORT_SUBTYPES = (None, "file_share", "thread_broadcast")
LINK_WINDOW = 7 * 86400  # how long the fallback sweep looks for a work item for a report
SWEEP_MAX_PROJECTS = 20  # one Plane request per project per sweep, only while unlinked reports exist
WAIT = 90.0
REF_PREFIX = "slack:"


def report_ref(team_id: str, channel: str, ts: str) -> str:
    """The external_id Pockymoe puts on the work item (the feed's `ref` without "slack:")."""
    return f"{team_id}:{channel}:{ts}"


def ref_from_external_id(value) -> str | None:
    if not isinstance(value, str) or not value.strip():
        return None
    value = value.strip()
    return value[len(REF_PREFIX):] if value.startswith(REF_PREFIX) else value


def iso_from_ts(ts: str) -> str:
    try:
        moment = datetime.fromtimestamp(float(ts), tz=timezone.utc)
    except (TypeError, ValueError, OverflowError):
        moment = datetime.now(tz=timezone.utc)
    return moment.strftime("%Y-%m-%dT%H:%M:%SZ")


def cut(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


class TriageService:
    def __init__(self, ctx: Bridge):
        self.ctx = ctx
        self.settings = ctx.settings
        self.store = ctx.store
        self._channel_names: dict[str, str | None] = {}

    # ---- configuration ---------------------------------------------------
    def channels(self) -> list[str]:
        """Every channel with detection on: TRIAGE_CHANNELS first, then Home tab ones."""
        out = list(self.settings.triage_channels)
        out += [c for c in self.store.triage_channels() if c not in out]
        return out

    def enabled(self, channel: str | None) -> bool:
        return bool(channel) and channel in self.channels()

    def trigger(self, text: str, *, mentioned: bool = False) -> str | None:
        if BUG_TAG.search(text or ""):
            return "bug_tag"
        bot = self.ctx.bot_user_id
        if mentioned or (bot and re.search(rf"<@{re.escape(bot)}(?:\|[^>]*)?>", text or "")):
            return "mention"
        return None

    # ---- 1. detection ------------------------------------------------------
    async def on_message(self, event: dict, *, mentioned: bool = False) -> SlackReport | None:
        """A `message` or `app_mention` event. Returns the new report, if any."""
        ctx = self.ctx
        channel, ts, user = event.get("channel"), event.get("ts"), event.get("user")
        if event.get("subtype") not in REPORT_SUBTYPES or not channel or not ts or not user:
            return None  # edits, deletions, joins, …: nothing new
        if event.get("bot_id") or ctx.is_own_slack_message(event):
            return None
        if not self.enabled(channel):
            return None
        trigger = self.trigger(event.get("text") or "", mentioned=mentioned)
        if trigger is None:
            return None
        team = ctx.team_id or event.get("team") or ""
        ref = report_ref(team, channel, ts)
        thread_ts = event.get("thread_ts")
        thread_ts = thread_ts if thread_ts and thread_ts != ts else None
        if not self.store.add_report(
            ref=ref, team_id=team, channel=channel, ts=ts, thread_ts=thread_ts, reporter=user, trigger=trigger
        ):
            return None  # this message is already a report (the other event of a mention, a retry)
        report = self.store.get_report(ref)
        await self.react(channel, ts, self.settings.triage_seen_emoji)
        log.info("bug report %s recorded (%s)", ref, trigger)
        if ctx.feed is not None:
            try:
                await self.publish(report, event)
            except Exception:
                log.exception("could not append the slack.report event for %s", ref)
        return report

    async def react(self, channel: str, ts: str, name: str) -> None:
        try:
            await self.ctx.slack.reactions_add(channel=channel, timestamp=ts, name=name)
        except SlackApiError as exc:
            if exc.response.get("error") != "already_reacted":
                log.warning("reactions.add %s failed: %s", name, exc.response.get("error"))

    async def unreact(self, channel: str, ts: str, name: str) -> None:
        try:
            await self.ctx.slack.reactions_remove(channel=channel, timestamp=ts, name=name)
        except SlackApiError as exc:
            if exc.response.get("error") != "no_reaction":
                log.warning("reactions.remove %s failed: %s", name, exc.response.get("error"))

    async def channel_name(self, channel: str) -> str | None:
        if channel not in self._channel_names:
            try:
                resp = await self.ctx.slack.conversations_info(channel=channel)
                self._channel_names[channel] = (resp.get("channel") or {}).get("name") or None
            except SlackApiError as exc:
                log.info("conversations.info %s failed: %s", channel, exc.response.get("error"))
                return None  # not cached: the scope may be added later
        return self._channel_names[channel]

    async def permalink(self, channel: str, ts: str) -> str | None:
        try:
            resp = await self.ctx.slack.chat_getPermalink(channel=channel, message_ts=ts)
            return resp.get("permalink") or None
        except SlackApiError as exc:
            log.info("chat.getPermalink failed: %s", exc.response.get("error"))
            return None

    async def event_for(self, report: SlackReport, message: dict) -> dict:
        """The feed event (FEED.md revision 4), without its id."""
        ctx = self.ctx
        raw = message.get("text") or ""
        text = slack_text_to_plain_stripped(raw, await ctx.identity.slack_mentions(raw))
        files = [f.get("name") or f.get("title") or "file" for f in message.get("files") or [] if isinstance(f, dict)]
        if files:
            text = "\n".join([text, *(f"[file: {name}]" for name in files)]).strip()
        profile = await ctx.identity.slack_profile(report.reporter) if report.reporter else None
        member = None
        if report.reporter:
            try:  # a mapping is optional: without Plane the event still goes out
                member = (await ctx.identity.resolve(report.reporter, max_wait=WAIT)).plane_user
            except Exception as exc:
                log.warning("report %s: reporter not resolved (%s)", report.ref, exc)
        key = "slack.report:" + report.ref
        return {
            "key": key,
            "type": "slack.report",
            "occurredAt": iso_from_ts(report.ts),
            "origin": "slack",
            "enrichment": "full",
            "slack": {
                "teamId": report.team_id,
                "channelId": report.channel,
                "channelName": await self.channel_name(report.channel),
                "ts": report.ts,
                "threadTs": report.thread_ts,
                "permalink": await self.permalink(report.channel, report.ts),
                "trigger": report.trigger,
            },
            "reporter": {
                "slackUserId": report.reporter,
                "name": cut(profile["name"], 100) if profile else None,
                "planeMemberId": str(member["id"]) if member else None,
                "email": ((member.get("email") or "").strip().lower() or None) if member else None,
            },
            "text": cut(text, TEXT_MAX),
            "ref": REF_PREFIX + report.ref,
        }

    async def publish(self, report: SlackReport, message: dict) -> int | None:
        feed = self.ctx.feed
        event = await self.event_for(report, message)
        new_id = feed.store.append(None, event["key"], event)
        if new_id is not None:
            feed.hub.published(new_id)
        return new_id

    # ---- 2. link-back --------------------------------------------------------
    async def on_work_item(self, data: dict) -> bool:
        """A Plane work item webhook `data`. True when it linked a report."""
        if str(data.get("external_source") or "") != EXTERNAL_SOURCE:
            return False
        ref = ref_from_external_id(data.get("external_id"))
        report = self.store.get_report(ref) if ref else None
        if report is None or report.issue_id:
            return False  # not a report this bridge recorded, or already linked
        project = data.get("project")
        project_id = str(project["id"] if isinstance(project, dict) else project or "")
        return await self.link(report, project_id, str(data.get("id") or ""))

    async def link(self, report: SlackReport, project_id: str, issue_id: str) -> bool:
        ctx = self.ctx
        if not project_id or not issue_id:
            return False
        try:
            issue = await ctx.get_issue(project_id, issue_id, fresh=True, max_wait=WAIT)
        except PlaneError as exc:
            log.warning("report %s: work item %s unreadable (%s); will retry", report.ref, issue_id, exc)
            return False
        if not self.store.claim_report(report.ref, project_id, issue_id):
            return False  # someone else (webhook or sweep) got there first
        thread = report.thread
        existing = self.store.get_link(report.channel, thread)
        if existing is None:
            card = await ctx.link_and_post_card(report.channel, thread, issue, sync=True, created_by=None)
            if card is None:
                log.warning("report %s: could not post in %s; thread not linked", report.ref, report.channel)
        elif existing.issue_id != issue.id:
            # Someone linked this thread by hand to another item: theirs wins.
            log.info("report %s: thread already linked to another work item; left as it is", report.ref)
        await self.unreact(report.channel, report.ts, self.settings.triage_seen_emoji)
        await self.react(report.channel, report.ts, self.settings.triage_recorded_emoji)
        log.info("report %s linked to %s", report.ref, issue.identifier)
        return True

    async def sweep(self, now: float | None = None) -> int:
        """Fallback for a missed webhook: look for work items naming unlinked
        reports from the last LINK_WINDOW. One request (the newest 100 work
        items) per project, and none at all when every recent report is linked."""
        now = time.time() if now is None else now
        reports = {r.ref: r for r in self.store.unlinked_reports(now - LINK_WINDOW)}
        if not reports:
            return 0
        linked = 0
        for project in (await self.ctx.plane.projects(max_wait=WAIT))[:SWEEP_MAX_PROJECTS]:
            pid = str(project["id"])
            try:
                items = await self.ctx.plane.list_issues(pid, order_by="-created_at", max_wait=WAIT)
            except PlaneError as exc:
                log.warning("triage sweep: project %s skipped (%s)", project.get("identifier"), exc)
                continue
            for item in items:
                if str(item.get("external_source") or "") != EXTERNAL_SOURCE:
                    continue
                report = reports.get(ref_from_external_id(item.get("external_id")) or "")
                if report is not None and await self.link(report, pid, str(item.get("id"))):
                    reports.pop(report.ref, None)
                    linked += 1
            if not reports:
                break
        return linked

    async def run(self, interval: float) -> None:
        while True:
            await asyncio.sleep(interval)
            try:
                await self.sweep()
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("triage link sweep failed")
