"""Plane side: workspace webhook deliveries -> Slack.

What Plane v1.5.1 actually sends (verified against a live instance):
  * events `issue`, `issue_comment`, `project` (+ cycle/module, unused here),
    actions `created` and `updated` only. Deleting a comment or a work item
    sends NO webhook, so deletions are picked up by `reconcile_issue`.
  * one delivery per changed field: `activity.field` with raw ids in
    `old_value` / `new_value`. The web app names fields `state_id`,
    `assignee_ids`, `label_ids`; the public API names them `state`,
    `assignees`, `labels`.
  * `data` is the object as it is when the delivery is built (issue with
    expanded state/assignees/labels; comment with external_source/_id).
"""
from __future__ import annotations

import asyncio
import logging
import re
import time

from slack_sdk.errors import SlackApiError

from . import blocks
from .mrkdwn import html_to_mrkdwn, plane_mention_ids
from .plane_client import DONE_GROUPS, IssueView, PlaneError, PlaneNotFound, user_name
from .service import Bridge, is_bridge_comment

log = logging.getLogger("bridge.webhook")

WAIT = 90.0  # background work may wait out a Plane rate limit
FIELD_ALIASES = {
    "state_id": "state",
    "assignee_ids": "assignees",
    "label_ids": "labels",
    "parent_id": "parent",
    "cycle_id": "cycle",
    "module_ids": "modules",
    "type_id": "type",
    "estimate_point_id": "estimate_point",
}
# Fields that only echo another change or carry no meaning for readers.
SILENT_FIELDS = {"description", "description_json", "description_binary", "sort_order", "external_id", "external_source"}
FIELD_TITLES = {"target_date": "Due date", "start_date": "Start date", "estimate_point": "Estimate"}
# Plane re-serialises descriptions and wraps several top-level blocks in a <div>.
ATTRIBUTION = re.compile(r"^\s*(?:<div>\s*)?<p>\s*<strong>From Slack — (.+?)</strong>\s*</p>", re.S)
UUID_LIKE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-")
DESCRIPTION_LINE_EVERY = 600.0  # the editor autosaves; do not flood threads


def normalize_field(field: str | None) -> str | None:
    return FIELD_ALIASES.get(field, field) if field else None


def _as_list(value) -> list[str]:
    if value is None:
        return []
    if isinstance(value, (list, tuple, set)):
        return [str(v) for v in value]
    return [str(value)]


class WebhookProcessor:
    def __init__(self, ctx: Bridge):
        self.ctx = ctx
        self.queue: asyncio.Queue[dict] = asyncio.Queue()
        self._description_line_at: dict[str, float] = {}

    # ---- queue: deliveries are acked at once and handled in order -----
    def accept(self, payload: dict) -> None:
        self.queue.put_nowait(payload)

    async def run(self) -> None:
        while True:
            payload = await self.queue.get()
            try:
                await self.handle(payload)
            except Exception:
                log.exception("webhook handling failed (%s %s)", payload.get("event"), payload.get("action"))
            finally:
                self.queue.task_done()

    async def handle(self, payload: dict) -> None:
        event, action = payload.get("event"), payload.get("action")
        data = payload.get("data") or {}
        activity = payload.get("activity") or {}
        if event == "issue" and action == "created":
            await self.issue_created(data, activity)
        elif event == "issue" and action == "updated":
            await self.issue_updated(data, activity)
        elif event == "issue_comment" and action == "created":
            await self.comment_created(data, activity)
        elif event == "issue_comment" and action == "updated":
            await self.comment_updated(data, activity)
        elif event == "project":
            self.ctx.plane.cache.invalidate("projects")

    # ---- helpers -----------------------------------------------------
    async def _author(self, actor: dict | None, html: str | None) -> tuple[str, str]:
        """(display name, html without our attribution line). Text the bot
        wrote for a Slack user is credited to that user."""
        html = html or ""
        actor = actor or {}
        if actor.get("id") and str(actor["id"]) == await self.ctx.bot_plane_id():
            m = ATTRIBUTION.match(html)
            if m:
                return f"{blocks.esc(m.group(1))} (via Slack)", html[m.end() :]
        return blocks.esc(user_name(actor)), html

    async def _to_mrkdwn(self, html: str) -> str:
        mention_text = {uid: await self.ctx.identity.mention_text(uid) for uid in plane_mention_ids(html)}
        return html_to_mrkdwn(html, lambda uid: mention_text.get(uid, "@someone"))

    async def _post(self, channel: str, text: str, *, thread_ts: str | None = None, blocks_: list | None = None) -> str | None:
        try:
            resp = await self.ctx.slack.chat_postMessage(
                channel=channel, thread_ts=thread_ts, text=text, blocks=blocks_, unfurl_links=False, unfurl_media=False
            )
            return resp.get("ts")
        except SlackApiError as exc:
            log.warning("chat.postMessage to %s failed: %s", channel, exc.response.get("error"))
            return None

    async def _dm(self, plane_user_id: str, headline: str, issue: IssueView, *, body: str | None = None) -> None:
        """DM every Slack user mapped to this Plane member who opted in."""
        for slack_id in self.ctx.store.slack_users_for_plane_user(plane_user_id, dm_only=True):
            await self._post(
                slack_id, headline, blocks_=blocks.notification(headline, issue, body=body, reply=True)
            )

    async def _names(self, ids: list[str], pool: list[dict]) -> str:
        by_id = {str(p["id"]): p for p in pool}
        names = [(by_id[i].get("name") or user_name(by_id[i])) if i in by_id else "unknown" for i in ids]
        return ", ".join(f"*{blocks.esc(n)}*" for n in names)

    # ---- work items --------------------------------------------------
    async def issue_created(self, data: dict, activity: dict) -> None:
        ctx = self.ctx
        issue = await ctx.plane.view_from(data, max_wait=WAIT)
        ctx.remember_issue(issue)
        actor = activity.get("actor") or {}
        actor_id = str(actor.get("id") or "")
        actor_name, _ = await self._author(actor, issue.description_html)
        link = blocks.issue_link(issue)

        for mapping in ctx.store.list_project_channels(issue.project_id):
            if mapping.on_created:
                headline = f"*{actor_name}* created {link}"
                await self._post(mapping.channel, headline, blocks_=blocks.notification(headline, issue))

        notified: set[str] = set()
        for uid in issue.assignee_ids:
            if uid != actor_id:
                notified.add(uid)
                await self._dm(uid, f"*{actor_name}* assigned you {link}", issue)
        for uid in plane_mention_ids(issue.description_html):
            if uid != actor_id and uid not in notified:
                await self._dm(uid, f"*{actor_name}* mentioned you in the description of {link}", issue)
        await self._triage(data)

    async def _triage(self, data: dict, actor: str | None = None) -> None:
        """A work item created for a Slack bug report: answer in its thread (triage.py).
        `actor`: who set the external id on an update; None on creation (the creator counts)."""
        if self.ctx.triage is None:
            return
        try:
            await self.ctx.triage.on_work_item(data, actor=actor)
        except Exception:
            log.exception("bug report link-back failed for work item %s", data.get("id"))

    async def issue_updated(self, data: dict, activity: dict) -> None:
        ctx = self.ctx
        field = normalize_field(activity.get("field"))
        issue = await ctx.plane.view_from(data, max_wait=WAIT)
        ctx.remember_issue(issue)
        if field in ("external_id", "external_source"):  # set after creation for a bug report
            await self._triage(data, str((activity.get("actor") or {}).get("id") or ""))
        if field is None or field in SILENT_FIELDS:
            return
        actor = activity.get("actor") or {}
        actor_id = str(actor.get("id") or "")
        actor_name = blocks.esc(user_name(actor))
        old, new = activity.get("old_value"), activity.get("new_value")
        if ctx.github is not None:
            reason = ctx.github.caused(issue.id, field, new, actor_id, await ctx.bot_plane_id())
            if reason is not None:  # a state change the bridge made for a pull request
                actor_name = ctx.github.actor_mrkdwn(reason)
        link = blocks.issue_link(issue)
        links = ctx.store.links_for_issue(issue.id)

        line = await self.describe_change(field, old, new, issue, actor_name)
        if line:
            for thread in links:
                if thread.sync:
                    await self._post(thread.channel, line, thread_ts=thread.thread_ts, blocks_=blocks.activity_line(line))
        await ctx.refresh_thread_cards(issue)

        if field == "state":
            states = {str(s["id"]): s for s in await ctx.plane.states(issue.project_id, max_wait=WAIT)}
            new_state = states.get(str(new)) or {"name": issue.state_name, "group": issue.state_group}
            old_name = (states.get(str(old)) or {}).get("name") or "—"
            group = new_state.get("group") or ""
            for mapping in ctx.store.list_project_channels(issue.project_id):
                if group in DONE_GROUPS and mapping.on_done:
                    headline = f"*{actor_name}* {group} {link}"
                elif mapping.on_state:
                    headline = (
                        f"*{actor_name}* moved {link} from *{blocks.esc(old_name)}* to "
                        f"*{blocks.esc(new_state.get('name') or '—')}*"
                    )
                else:
                    continue
                await self._post(mapping.channel, headline, blocks_=blocks.notification(headline, issue))
        elif field == "assignees":
            for uid in sorted(set(_as_list(new)) - set(_as_list(old))):
                if uid != actor_id:
                    await self._dm(uid, f"*{actor_name}* assigned you {link}", issue)
        elif field == "description_html":
            before = set(plane_mention_ids(old if isinstance(old, str) else ""))
            for uid in plane_mention_ids(new if isinstance(new, str) else ""):
                if uid not in before and uid != actor_id:
                    await self._dm(uid, f"*{actor_name}* mentioned you in the description of {link}", issue)

    async def describe_change(self, field: str, old, new, issue: IssueView, actor_name: str) -> str | None:
        """One short mrkdwn line for a linked thread, or None to stay quiet."""
        plane = self.ctx.plane
        by = f" by {actor_name}"
        if field == "state":
            states = {str(s["id"]): s["name"] for s in await plane.states(issue.project_id, max_wait=WAIT)}
            return (
                f"State changed from *{blocks.esc(states.get(str(old), '—'))}* to "
                f"*{blocks.esc(states.get(str(new), issue.state_name))}*{by}"
            )
        if field in ("assignees", "labels"):
            before, after = _as_list(old), _as_list(new)
            if field == "assignees":
                pool = await plane.workspace_members(max_wait=WAIT)
            else:
                pool = await plane.labels(issue.project_id, max_wait=WAIT)
            added = [i for i in after if i not in before]
            removed = [i for i in before if i not in after]
            parts = []
            if added:
                parts.append("added " + await self._names(added, pool))
            if removed:
                parts.append("removed " + await self._names(removed, pool))
            if not parts:
                return None
            return f"{field.capitalize()} changed{by}: " + "; ".join(parts)
        if field == "priority":
            label = blocks.PRIORITY_LABEL
            return f"Priority changed from *{label.get(old, old)}* to *{label.get(new, new)}*{by}"
        if field == "name":
            return f"Title changed to *{blocks.esc(blocks.truncate(str(new), 200))}*{by}"
        if field == "description_html":
            now = time.monotonic()
            if now - self._description_line_at.get(issue.id, -1e9) < DESCRIPTION_LINE_EVERY:
                return None
            self._description_line_at[issue.id] = now
            return f"Description updated{by}"
        title = FIELD_TITLES.get(field, field.replace("_", " ").capitalize())
        if new in (None, "", []):
            return f"{title} cleared{by}"
        readable = isinstance(new, (str, int, float)) and not isinstance(new, bool)
        if readable and len(str(new)) <= 40 and not UUID_LIKE.match(str(new)):
            return f"{title} set to *{blocks.esc(str(new))}*{by}"
        return f"{title} changed{by}"

    # ---- comments ----------------------------------------------------
    def _is_own_comment(self, data: dict) -> bool:
        """Loop prevention: a comment the bridge created from a Slack message
        must never be posted back to Slack. Checked two ways because the
        webhook can arrive before our DB row is written."""
        if is_bridge_comment(data):
            return True
        return any(ref.origin == "slack" for ref in self.ctx.store.messages_for_comment(str(data.get("id"))))

    async def comment_created(self, data: dict, activity: dict) -> None:
        ctx = self.ctx
        if self._is_own_comment(data):
            return
        comment_id, issue_id, project_id = str(data["id"]), str(data["issue"]), str(data["project"])
        actor = activity.get("actor") or {}
        actor_id = str(actor.get("id") or "")
        if ctx.triage is not None:  # an answer to Slack follow-ups (triage.py)
            try:
                await ctx.triage.on_comment(data, actor=actor_id)
            except Exception:
                log.exception("follow-up check failed for comment %s", comment_id)
        threads = [t for t in ctx.store.links_for_issue(issue_id) if t.sync]
        mappings = [m for m in ctx.store.list_project_channels(project_id) if m.on_comment]
        mentioned = [u for u in plane_mention_ids(data.get("comment_html") or "") if u != actor_id]
        if not threads and not mappings and not mentioned:
            return
        author, html = await self._author(actor, data.get("comment_html"))
        body = await self._to_mrkdwn(html)
        await self._mirror(data, author, body, threads)

        if not mappings and not mentioned:
            return
        try:
            issue = await ctx.get_issue(project_id, issue_id, max_wait=WAIT)
        except PlaneError as exc:
            log.warning("comment notification skipped, work item unreadable: %s", exc)
            return
        link = blocks.issue_link(issue)
        for mapping in mappings:
            headline = f"*{author}* commented on {link}"
            await self._post(
                mapping.channel, headline, blocks_=blocks.notification(headline, issue, body=body, reply=True)
            )
        for uid in mentioned:
            await self._dm(uid, f"*{author}* mentioned you in a comment on {link}", issue, body=body)

    async def _mirror(self, data: dict, author: str, body: str, threads: list) -> None:
        """Post a Plane comment into linked threads it is not in yet."""
        ctx = self.ctx
        comment_id, issue_id, project_id = str(data["id"]), str(data["issue"]), str(data["project"])
        already = {(r.channel) for r in ctx.store.messages_for_comment(comment_id)}
        for thread in threads:
            if thread.channel in already:
                continue
            ts = await self._post(thread.channel, f"*{author}* commented:\n{body}", thread_ts=thread.thread_ts)
            if ts:
                ctx.store.map_comment(
                    comment_id, thread.channel, ts, project_id=project_id, issue_id=issue_id, origin="plane"
                )

    async def mirror_comment(self, data: dict, thread) -> bool:
        """Mirror one comment the webhook missed into one linked thread (the
        triage sweep). True when it is there now."""
        author_id = str(data.get("actor") or data.get("created_by") or "")
        actor = {"id": author_id, "display_name": await self.ctx.identity.plane_user_name(author_id)}
        author, html = await self._author(actor, data.get("comment_html"))
        await self._mirror(data, author, await self._to_mrkdwn(html), [thread])
        return any(
            r.channel == thread.channel and r.origin == "plane"
            for r in self.ctx.store.messages_for_comment(str(data["id"]))
        )

    async def comment_updated(self, data: dict, activity: dict) -> None:
        ctx = self.ctx
        if self._is_own_comment(data):
            return
        if normalize_field(activity.get("field")) not in (None, "comment_html"):
            return
        comment_id, issue_id, project_id = str(data["id"]), str(data["issue"]), str(data["project"])
        editor = activity.get("actor") or {}
        author_id = str(data.get("actor") or data.get("created_by") or editor.get("id") or "")
        if author_id == str(editor.get("id") or ""):
            author_dict = editor
        else:
            author_dict = {"id": author_id, "display_name": await ctx.identity.plane_user_name(author_id)}
        author, html = await self._author(author_dict, data.get("comment_html"))
        body = await self._to_mrkdwn(html)

        for ref in ctx.store.messages_for_comment(comment_id):
            if ref.origin != "plane":
                continue
            try:
                await ctx.slack.chat_update(channel=ref.channel, ts=ref.ts, text=f"*{author}* commented:\n{body}")
            except SlackApiError as exc:
                log.warning("chat.update failed for mirrored comment: %s", exc.response.get("error"))

        old = activity.get("old_value")
        before = set(plane_mention_ids(old if isinstance(old, str) else ""))
        newly = [
            u
            for u in plane_mention_ids(data.get("comment_html") or "")
            if u not in before and u != str(editor.get("id") or "")
        ]
        if newly:
            try:
                issue = await ctx.get_issue(project_id, issue_id, max_wait=WAIT)
            except PlaneError:
                return
            for uid in newly:
                await self._dm(
                    uid, f"*{author}* mentioned you in a comment on {blocks.issue_link(issue)}", issue, body=body
                )

    # ---- deletions (no webhook exists for them) ------------------------
    async def reconcile_issue(self, project_id: str, issue_id: str) -> int:
        """Remove Slack mirrors of Plane comments that no longer exist.
        Returns how many comments were found deleted."""
        ctx = self.ctx
        refs = ctx.store.comments_for_issue(issue_id)
        if not refs:
            return 0
        try:
            live = await ctx.plane.list_comment_ids(project_id, issue_id, max_wait=30.0)
        except PlaneNotFound:
            # The work item itself is gone (no webhook for that either). Leave the
            # Slack thread as it is and stop tracking its comments.
            for comment_id in {r.plane_comment_id for r in refs}:
                ctx.store.unmap_comment(comment_id)
            return 0
        gone = {r.plane_comment_id for r in refs} - live
        for ref in refs:
            if ref.plane_comment_id in gone and ref.origin == "plane":
                try:
                    await ctx.slack.chat_delete(channel=ref.channel, ts=ref.ts)
                except SlackApiError as exc:
                    log.info("chat.delete for a removed comment failed: %s", exc.response.get("error"))
        for comment_id in gone:
            # origin=slack rows: the user's own Slack message stays (a bot cannot delete it)
            ctx.store.unmap_comment(comment_id)
        return len(gone)

    async def housekeeping(self, reconcile_interval: float) -> None:
        """Periodic work: the deleted-comment sweep (when enabled) and pruning
        of old idempotency keys. Each sweep costs one Plane request per synced
        work item that has mirrored comments from the last 14 days (max 20)."""
        last_prune = 0.0
        while True:
            await asyncio.sleep(reconcile_interval if reconcile_interval > 0 else 3600.0)
            try:
                if reconcile_interval > 0:
                    for project_id, issue_id in self.ctx.store.synced_issues(time.time() - 14 * 86400, limit=20):
                        await self.reconcile_issue(project_id, issue_id)
                if time.time() - last_prune >= 3600:
                    self.ctx.store.prune_seen()
                    last_prune = time.time()
            except Exception:
                log.exception("housekeeping sweep failed")
