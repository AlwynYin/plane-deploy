"""Slack triage: reports in chosen channels -> Pockymoe feed -> work item -> back to Slack.

Contract with Pockymoe: FEED.md revision 5 (`slack.report`).

1. Detection. In a triage channel (TRIAGE_CHANNELS, or turned on by a Plane
   workspace admin on the Home tab), a message from a person that mentions the
   app AND carries `[bug]` or `[feature]` (any case; tag and mention outside
   code and quotes) is a report (trigger `bug`/`feature`). A thread reply that
   mentions the app in a thread whose root or an earlier reply is a recorded
   report is a follow-up of that report (trigger `followup`, tag or not) with
   TRIAGE_FOLLOWUPS on; with it off (the default) such a reply is nothing. A tag
   alone, or a mention alone outside a report thread, is nothing. The bridge
   records each message once (channel + ts), reacts with TRIAGE_SEEN_EMOJI as
   the bot and, with the Pockymoe feed on, appends a `slack.report` event.
   An edit within EDIT_WINDOW (10 minutes) of posting counts as well (the
   mention or tag added a moment later). Later edits, bot messages, messages elsewhere and (unless TRIAGE_ALLOW_EXTERNAL)
   people from other Slack teams are ignored. Past TRIAGE_REPORTER_LIMIT per
   person or TRIAGE_CHANNEL_LIMIT per channel in an hour (reports and
   follow-ups together), messages are dropped (logged only). Reports and
   follow-ups are forgotten after 30 days.
2. Link-back. Pockymoe creates the work item with external_source "slack" and
   external_id "<team>:<channel>:<ts>" (the event's `ref` without "slack:").
   On the Plane work item webhook (created, or an external_id change) and in a
   periodic fallback sweep, a work item whose external id names a recorded,
   unlinked report, and that a trusted member created (the bridge's own Plane
   bot or TRIAGE_LINK_CREATORS; for an external_id change, the member who made
   it), gets: the work item card as a reply in the report's thread,
   the seen reaction swapped for TRIAGE_RECORDED_EMOJI, and the thread linked to
   the item with sync on (the "Link work item" path). Once per report. An
   external id that names no recorded report, or a work item from anyone else,
   does nothing: otherwise any Plane member could make the bridge post a card
   into, and sync comments with, a thread they cannot see.
3. Follow-up answers. Pockymoe answers a follow-up with a comment on the
   report's work item. When a trusted member (as in 2) adds a comment to a work
   item after follow-ups of its report were recorded, every such pending
   follow-up gets the recorded reaction instead of the seen one (comment
   webhook; the sweep also checks the comments of a few work items with pending
   follow-ups). Comments the bridge mirrored from Slack do not count.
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
from .service import EXTERNAL_SOURCE, Bridge, is_bridge_comment
from .storage import FOLLOWUP, SlackReport

log = logging.getLogger("bridge.triage")

TAG = re.compile(r"\[(bug|feature)\]", re.I)
# Text that only shows or cites something: code blocks, code spans, quoted lines.
# `>>>` quotes the rest of the message; `>` one line.
NOT_SPOKEN = re.compile(r"```.*?```|`[^`\n]*`|^(?:>>>|&gt;&gt;&gt;).*|^(?:>|&gt;)[^\n]*", re.S | re.M)
HOUR = 3600
REPORT_RETENTION = 30 * 86400
TEXT_MAX = 8000
REPORT_SUBTYPES = (None, "file_share", "thread_broadcast")
LINK_WINDOW = 7 * 86400  # how long the fallback sweep looks for a work item for a report
SWEEP_MAX_PROJECTS = 20  # one Plane request per project per sweep, only while unlinked reports exist
SWEEP_MAX_FOLLOWUP_ITEMS = 10  # one Plane request per work item per sweep, only while follow-ups wait
ANSWER_TOLERANCE = 10.0  # seconds of clock difference between Plane and the bridge
# The attribution line the bridge puts on a comment it writes as the bot for a Slack user.
ATTRIBUTION = re.compile(r"^\s*(?:<div>\s*)?<p>\s*<strong>From Slack — ", re.S)
WAIT = 90.0
EDIT_WINDOW = 600.0  # seconds after posting in which an edit may still make a message a report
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


def parse_time(value) -> float | None:
    """Plane's ISO timestamps (`2026-12-03T10:00:00.123456Z`, `+00:00`) as epoch seconds."""
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        moment = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.timestamp()


def within_edit_window(event: dict) -> bool:
    """An edited message (`edited.ts`, else now) at most EDIT_WINDOW after it was posted."""
    edited = event.get("edited") or {}
    try:
        posted = float(event.get("ts"))
        at = float(edited.get("ts") or time.time())
    except (TypeError, ValueError):
        return False
    return at - posted <= EDIT_WINDOW


def cut(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


class TriageService:
    def __init__(self, ctx: Bridge, *, mirror=None):
        """`mirror(comment, thread) -> bool`: put a Plane comment the webhook
        missed into a linked thread (WebhookProcessor.mirror_comment)."""
        self.ctx = ctx
        self.mirror = mirror
        self._followup_turn = 0  # where the next follow-up sweep starts (rotation)
        self.settings = ctx.settings
        self.store = ctx.store
        self._channel_info: dict[str, tuple[str | None, bool]] = {}

    # ---- configuration ---------------------------------------------------
    def channels(self) -> list[str]:
        """Every channel with detection on: TRIAGE_CHANNELS first, then Home tab ones."""
        out = list(self.settings.triage_channels)
        out += [c for c in self.store.triage_channels() if c not in out]
        return out

    def enabled(self, channel: str | None) -> bool:
        return bool(channel) and channel in self.channels()

    def classify(self, text: str) -> tuple[bool, str | None]:
        """(mentions the app, first tag: "bug" | "feature" | None), both outside code and
        quotes. Without the bot's user id no mention can be checked, so none counts."""
        spoken = NOT_SPOKEN.sub(" ", text or "")
        tag = TAG.search(spoken)
        bot = self.ctx.bot_user_id
        mention = bool(bot) and bool(re.search(rf"<@{re.escape(bot)}(?:\|[^>]*)?>", spoken))
        return mention, (tag.group(1).lower() if tag else None)

    # ---- 1. detection ------------------------------------------------------
    async def on_message(self, event: dict, *, mentioned: bool = False) -> SlackReport | None:
        """A `message` or `app_mention` event. Returns the new report or follow-up, if any.
        `mentioned` is informational: the text itself must mention the app outside code."""
        ctx = self.ctx
        from_edit = event.get("subtype") == "message_changed"
        if from_edit:
            event = self.edited_message(event)
            if event is None:
                return None
        channel, ts, user = event.get("channel"), event.get("ts"), event.get("user")
        if event.get("subtype") not in REPORT_SUBTYPES or not channel or not ts or not user:
            return None  # deletions, joins, …: nothing new
        if event.get("edited") and not within_edit_window(event):
            return None  # edited long after posting: never a new report
        if event.get("bot_id") or ctx.is_own_slack_message(event):
            return None
        if not self.enabled(channel):
            return None
        if not ctx.bot_user_id:
            try:
                await ctx.ensure_bot_identity()
            except SlackApiError as exc:  # then no mention counts (classify)
                log.warning("bot identity unknown (%s): mentions not checked", exc.response.get("error"))
        mention, tag = self.classify(event.get("text") or "")
        if not mention:
            return None  # a tag alone is no report, nor is chatter in a report thread
        thread_ts = event.get("thread_ts")
        thread_ts = thread_ts if thread_ts and thread_ts != ts else None
        parent = self.store.thread_report(channel, thread_ts) if thread_ts else None
        if parent is not None and not self.settings.triage_followups:
            return None  # one thread, one work item; the reply syncs as any other (TRIAGE_FOLLOWUPS off)
        trigger = FOLLOWUP if parent is not None else tag
        if trigger is None:
            return None  # a mention without a tag outside a report thread
        user_team = event.get("user_team") or event.get("team") or event.get("source_team")
        if from_edit and ctx.team_id and not user_team and not self.settings.triage_allow_external:
            return None  # an edited message whose author's team is unknown: maybe another team's
        if ctx.team_id and user_team and user_team != ctx.team_id and not self.settings.triage_allow_external:
            log.info("report in %s from %s of another Slack team (%s) ignored", channel, user, user_team)
            return None
        team = ctx.team_id or event.get("team") or ""
        ref = report_ref(team, channel, ts)
        # No await from here to add_report: the check and the insert are one step.
        if self.store.get_report(ref) is not None:
            return None  # this message is already recorded (the other event of a mention, a retry)
        if self.over_limit(user, channel):
            return None
        if not self.store.add_report(
            ref=ref, team_id=team, channel=channel, ts=ts, thread_ts=thread_ts, reporter=user, trigger=trigger,
            parent_ref=parent.ref if parent is not None else None,
        ):
            return None  # this message is already recorded (the other event of a mention, a retry)
        report = self.store.get_report(ref)
        await self.react(channel, ts, self.settings.triage_seen_emoji)
        if parent is not None:
            log.info("follow-up %s of report %s recorded", ref, parent.ref)
        else:
            log.info("report %s recorded (%s)", ref, trigger)
        if ctx.feed is not None:
            try:
                await self.publish(report, event)
            except Exception:
                log.exception("could not append the slack.report event for %s", ref)
        return report

    @staticmethod
    def edited_message(event: dict) -> dict | None:
        """The message of a `message_changed` event whose text changed, as a message event
        (the edit time is the event's ts when Slack gives none); None for unfurls and the like."""
        message = event.get("message") or {}
        previous = event.get("previous_message") or {}
        if not message or message.get("text") == previous.get("text"):
            return None
        edited = message.get("edited") or {"ts": event.get("ts")}
        return {**message, "channel": event.get("channel"), "edited": edited}

    def over_limit(self, user: str, channel: str) -> bool:
        """Flood guard: too many reports from this person, or in this channel,
        in the last hour. Excess reports are dropped without a reaction or event."""
        since = time.time() - HOUR
        s = self.settings
        if s.triage_reporter_limit and self.store.recent_reports(since=since, reporter=user) >= s.triage_reporter_limit:
            log.warning("report from %s in %s dropped: over %d per hour per person", user, channel, s.triage_reporter_limit)
            return True
        if s.triage_channel_limit and self.store.recent_reports(since=since, channel=channel) >= s.triage_channel_limit:
            log.warning("report from %s in %s dropped: over %d per hour per channel", user, channel, s.triage_channel_limit)
            return True
        return False

    def prune(self) -> int:
        return self.store.prune_reports(REPORT_RETENTION)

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

    async def channel_info(self, channel: str) -> tuple[str | None, bool]:
        """(name, is private). Without the read scopes: (None, a guess from the id:
        G… ids are private channels from before 2021)."""
        if channel not in self._channel_info:
            try:
                resp = await self.ctx.slack.conversations_info(channel=channel)
                info = resp.get("channel") or {}
                self._channel_info[channel] = (info.get("name") or None, bool(info.get("is_private")))
            except SlackApiError as exc:
                log.info("conversations.info %s failed: %s", channel, exc.response.get("error"))
                return None, channel.startswith("G")  # not cached: the scope may be added later
        return self._channel_info[channel]

    async def permalink(self, channel: str, ts: str) -> str | None:
        try:
            resp = await self.ctx.slack.chat_getPermalink(channel=channel, message_ts=ts)
            return resp.get("permalink") or None
        except SlackApiError as exc:
            log.info("chat.getPermalink failed: %s", exc.response.get("error"))
            return None

    async def followup_of(self, report: SlackReport) -> dict | None:
        """The event's `followup` object for a follow-up, else None."""
        if not report.is_followup:
            return None
        parent = self.store.followup_parent(report.ref)
        if parent is None:
            return None
        work_item = None
        if parent.issue_id and parent.project_id:
            try:
                work_item = (await self.ctx.get_issue(parent.project_id, parent.issue_id, max_wait=WAIT)).identifier
            except PlaneError as exc:
                log.warning("follow-up %s: work item %s unreadable (%s)", report.ref, parent.issue_id, exc)
        return {"parentRef": REF_PREFIX + parent.ref, "workItem": work_item}

    async def event_for(self, report: SlackReport, message: dict) -> dict:
        """The feed event (FEED.md revision 5), without its id."""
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
        channel_name, private = await self.channel_info(report.channel)
        followup = await self.followup_of(report)
        event = {
            "key": key,
            "type": "slack.report",
            "occurredAt": iso_from_ts(report.ts),
            "origin": "slack",
            "enrichment": "full",
            "slack": {
                "teamId": report.team_id,
                "channelId": report.channel,
                "channelName": channel_name,
                "isPrivate": private,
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
        if report.is_followup:
            event["followup"] = followup or {"parentRef": None, "workItem": None}
        return event

    async def publish(self, report: SlackReport, message: dict) -> int | None:
        feed = self.ctx.feed
        event = await self.event_for(report, message)
        new_id = feed.store.append(None, event["key"], event)
        if new_id is not None:
            feed.hub.published(new_id)
        return new_id

    # ---- 2. link-back --------------------------------------------------------
    async def on_work_item(self, data: dict, *, actor: str | None = None) -> bool:
        """A Plane work item webhook `data`; `actor` is who changed the external
        id (an update), None for a new work item (its creator counts). True when
        it linked a report."""
        if str(data.get("external_source") or "") != EXTERNAL_SOURCE:
            return False
        ref = ref_from_external_id(data.get("external_id"))
        report = self.store.get_report(ref) if ref else None
        if report is None or report.issue_id or report.is_followup:
            return False  # not a report this bridge recorded, already linked, or a follow-up
        project = data.get("project")
        project_id = str(project["id"] if isinstance(project, dict) else project or "")
        return await self.link(report, project_id, str(data.get("id") or ""), actor=actor)

    async def trusted(self, member_id: str | None) -> bool:
        """The bridge's Plane bot, or a member TRIAGE_LINK_CREATORS names (id or email)."""
        if not member_id:
            return False
        member_id = member_id.lower()
        if member_id == (await self.ctx.bot_plane_id() or "").lower():
            return True
        allowed = self.settings.triage_link_creators
        if member_id in allowed:
            return True
        emails = {a for a in allowed if "@" in a}
        if emails:
            for m in await self.ctx.plane.workspace_members(max_wait=WAIT):
                if str(m.get("id")).lower() == member_id and (m.get("email") or "").strip().lower() in emails:
                    return True
        return False

    async def link(self, report: SlackReport, project_id: str, issue_id: str, *, actor: str | None = None) -> bool:
        """Answer the report with this work item, after checking the item as
        Plane has it now: it still names the report, and its creator (or
        `actor`, who set its external id) is trusted."""
        ctx = self.ctx
        if not project_id or not issue_id or report.is_followup:
            return False
        try:
            data = await ctx.plane.get_issue_data(project_id, issue_id, max_wait=WAIT)
        except PlaneError as exc:
            log.warning("report %s: work item %s unreadable (%s); will retry", report.ref, issue_id, exc)
            return False
        if (
            str(data.get("external_source") or "") != EXTERNAL_SOURCE
            or ref_from_external_id(data.get("external_id")) != report.ref
        ):
            log.info("report %s: work item %s no longer names it; ignored", report.ref, issue_id)
            return False
        creator = data.get("created_by")
        who = actor if actor is not None else str((creator.get("id") if isinstance(creator, dict) else creator) or "")
        if not await self.trusted(who):
            log.warning(
                "report %s: work item %s was made by %s, who is not the bridge's bot or in TRIAGE_LINK_CREATORS; ignored",
                report.ref, issue_id, who or "nobody",
            )
            return False
        try:
            issue = await ctx.plane.view_from(data, max_wait=WAIT)
        except PlaneError as exc:
            log.warning("report %s: work item %s unreadable (%s); will retry", report.ref, issue_id, exc)
            return False
        ctx.remember_issue(issue)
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
        """Fallback for missed webhooks: link reports (sweep_links) and mark
        answered follow-ups (sweep_followups). Returns how many reports it linked."""
        now = time.time() if now is None else now
        linked = await self.sweep_links(now)
        try:
            await self.sweep_followups(now)
        except PlaneError as exc:
            log.warning("triage follow-up sweep failed: %s", exc)
        return linked

    async def sweep_links(self, now: float) -> int:
        """Look for work items naming unlinked reports from the last LINK_WINDOW.
        One request (the newest 100 work items) per project, and none at all
        when every recent report is linked."""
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

    async def sweep_followups(self, now: float) -> int:
        """Read the comments of at most SWEEP_MAX_FOLLOWUP_ITEMS work items that
        have follow-ups from the last LINK_WINDOW still waiting for an answer
        (none at all when nothing waits). Items take turns, so a few that never
        get an answer do not keep newer ones out. Returns how many it marked."""
        waiting: dict[str, str] = {}
        for _, parent in self.store.pending_followups(since=now - LINK_WINDOW):
            waiting.setdefault(parent.issue_id, parent.project_id or "")
        order = list(waiting.items())
        if len(order) > SWEEP_MAX_FOLLOWUP_ITEMS:
            start = self._followup_turn % len(order)
            order = (order[start:] + order[:start])[:SWEEP_MAX_FOLLOWUP_ITEMS]
            self._followup_turn = start + SWEEP_MAX_FOLLOWUP_ITEMS
        marked = 0
        for issue_id, project_id in order:
            try:
                comments = await self.ctx.plane.list_comments(project_id, issue_id, max_wait=WAIT)
            except PlaneError as exc:
                log.warning("triage sweep: comments of %s unreadable (%s)", issue_id, exc)
                continue
            for comment in sorted(comments, key=lambda c: parse_time(c.get("created_at")) or 0.0):
                at = parse_time(comment.get("created_at"))
                if at is not None:
                    marked += await self.on_comment(comment, at=at, swept=True)
        return marked

    # ---- 3. follow-up answers --------------------------------------------------
    async def mirrored(self, comment: dict, link) -> bool:
        """Is this comment in the linked thread (put there now if the webhook was missed)?"""
        refs = self.store.messages_for_comment(str(comment.get("id") or ""))
        if any(r.channel == link.channel and r.origin == "plane" for r in refs):
            return True
        if self.mirror is None or not comment.get("id") or not comment.get("issue") or not comment.get("project"):
            return False
        try:
            return bool(await self.mirror(comment, link))
        except Exception:
            log.exception("could not mirror comment %s into %s", comment.get("id"), link.channel)
            return False

    async def on_comment(
        self, data: dict, *, actor: str | None = None, at: float | None = None, swept: bool = False
    ) -> int:
        """A comment on a work item (Plane webhook `data`, or one the sweep read).
        `actor`: the webhook's actor, used when the comment does not name its
        author; `at`: when it was made (default: its created_at, else now).
        Marks the pending follow-ups of that item made before it (give or take
        ANSWER_TOLERANCE), when a trusted member wrote it and the follow-up's
        thread is linked, with sync on, to that item, so the answer shows there.
        `swept`: the webhook was missed, so the comment must be (or now be put)
        in that thread too. Returns how many it marked."""
        issue_id = str(data.get("issue") or data.get("issue_id") or "")
        pending = self.store.pending_followups(issue_id=issue_id) if issue_id else []
        if not pending:
            return 0  # the common case: no Plane lookup at all
        if is_bridge_comment(data) or any(
            r.origin == "slack" for r in self.store.messages_for_comment(str(data.get("id") or ""))
        ):
            return 0  # mirrored from a Slack message (maybe the follow-up itself)
        author = str(data.get("actor") or data.get("created_by") or actor or "")
        if not await self.trusted(author):
            return 0
        if author.lower() == (await self.ctx.bot_plane_id() or "").lower() and ATTRIBUTION.match(
            str(data.get("comment_html") or "")
        ):
            return 0  # the bot writing for a Slack user (reply modal), not an answer
        if at is None:
            at = parse_time(data.get("created_at")) or time.time()
        marked = 0
        for followup, parent in pending:
            if followup.created_at > at + ANSWER_TOLERANCE:
                continue
            link = self.store.get_link(followup.channel, followup.thread)
            if link is None or not link.sync or link.issue_id != parent.issue_id:
                continue  # the answer would not show in the follow-up's thread
            if swept and not await self.mirrored(data, link):
                continue
            if not self.store.mark_followup_recorded(followup.ref):
                continue
            await self.unreact(followup.channel, followup.ts, self.settings.triage_seen_emoji)
            await self.react(followup.channel, followup.ts, self.settings.triage_recorded_emoji)
            log.info("follow-up %s answered on work item %s", followup.ref, issue_id)
            marked += 1
        return marked

    async def run(self, interval: float) -> None:
        """The fallback sweep every `interval` seconds (0: none) and, hourly, pruning."""
        last_prune = 0.0
        while True:
            await asyncio.sleep(interval if interval > 0 else HOUR)
            try:
                if time.time() - last_prune >= HOUR:
                    self.prune()
                    last_prune = time.time()
                if interval > 0:
                    await self.sweep()
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("triage link sweep or pruning failed")
