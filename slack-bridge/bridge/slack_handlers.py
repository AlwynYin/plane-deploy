"""Slack side: slash command, shortcuts, modals, actions, events.

Every listener acks first and does its work afterwards (Slack wants an answer
within 3 seconds and retries otherwise). The exceptions are modal submissions
that must answer inline (token and channel checks, the admin re-check and the
claim of an access request), all local or under a short time limit.
"""
from __future__ import annotations

import asyncio
import dataclasses
import json
import logging
import re
import sqlite3

from slack_bolt.async_app import AsyncApp
from slack_bolt.response import BoltResponse
from slack_sdk.errors import SlackApiError

from . import blocks
from .blocks import read_value
from .identity import ROLE_MEMBER, Identity
from .mrkdwn import mrkdwn_to_html, slack_text_to_plain
from .plane_client import (
    IDENTIFIER_RE,
    IssueView,
    PlaneConflict,
    PlaneError,
    PlaneForbidden,
    PlaneNotFound,
    TTLCache,
    parse_issue_url,
)
from .access import normalize_email
from .query import FILTER_HELP, QueryError, parse_command
from .query import slack_blocks as query_slack_blocks
from .service import Bridge, NotMappedError, UserFacingError, slack_external_id
from .config import STATE_GROUPS
from .cron import CronError, parse_cron, zone
from .storage import DIGEST_MAX_ITEMS, EVENT_TOGGLES, AccessRequest, CommentRef, DigestSettings, ThreadLink

log = logging.getLogger("bridge.slack")
ASCII_NUMBER = re.compile(r"[0-9]{1,4}")

HELP = (
    "*Plane for Slack*\n"
    "• `/plane` — create a work item (or an intake item) in Plane\n"
    "• `/plane list <filters>` — list work items, only to you, e.g. "
    "`/plane list project:CLOUD state:started assignee:me label:Bug` "
    "(also `state:\"In Review\"`, `group:started`, `module:`, `parent:CLOUD-12`, `children_of:`, `priority:high`, "
    "`updated:3d`, `created_by:me`, `label_none:`, `limit:50`; other words search titles)\n"
    "• `/plane help` — show this message\n"
    "• Message shortcut *Create work item* — turn a message into a work item and optionally sync its thread\n"
    "• Message shortcut *Link work item* — link a thread to an existing work item\n"
    "• Paste a work item link to get a card with *Assign to me* and *Edit*\n"
    "• Open the app's *Home* tab to connect your Plane account and manage notifications\n"
    "• Not connected to Plane yet? Use *Request access* on the *Home* tab"
)
SEARCH_DEBOUNCE_SECONDS = 0.35
BACKGROUND_WAIT = 90.0  # how long thread sync may wait out a Plane rate limit


def _meta(view: dict) -> dict:
    try:
        return json.loads(view.get("private_metadata") or "{}")
    except ValueError:
        return {}


def refresh_target(body: dict) -> dict | None:
    """Where the card that was clicked lives, so it can be re-rendered."""
    container = body.get("container") or {}
    channel = container.get("channel_id") or (body.get("channel") or {}).get("id")
    ts = container.get("message_ts")
    if not channel or not ts:
        return None
    if container.get("is_app_unfurl") or container.get("type") == "message_attachment":
        return {"kind": "unfurl", "channel": channel, "ts": ts, "url": container.get("app_unfurl_url")}
    return {"kind": "message", "channel": channel, "ts": ts}


def register(app: AsyncApp, ctx: Bridge) -> None:
    plane = ctx.plane
    store = ctx.store
    search_cache = TTLCache(30.0)
    search_seq: dict[str, int] = {}

    # ---- plumbing ----------------------------------------------------
    @app.middleware
    async def dedupe_events(body, next):
        """Slack retries events (X-Slack-Retry-Num) it thinks were not acked;
        each event_id is handled once."""
        event_id = body.get("event_id") if isinstance(body, dict) else None
        if event_id and not store.mark_seen("slack", event_id):
            return BoltResponse(status=200, body="")
        return await next()

    @app.error
    async def on_error(error, body):
        log.exception("unhandled error in Slack listener", exc_info=error)

    async def fail(body: dict, exc: Exception, *, channel: str | None = None, modal: bool = True) -> None:
        """Tell the user what went wrong: a modal while the trigger is fresh, else privately."""
        text = ctx.explain(exc)
        user_id = (body.get("user") or {}).get("id") or body.get("user_id")
        trigger_id = body.get("trigger_id")
        view = blocks.message_modal("Plane", text)
        message_blocks = None
        if isinstance(exc, NotMappedError) and user_id:  # offer the way out: request access
            base = ctx.settings.plane_base_url
            request = store.get_access_request(user_id)
            view = blocks.not_mapped_modal(text, request, base)
            message_blocks = blocks.not_mapped_blocks(text, request, base)
        if modal and trigger_id:
            try:
                await ctx.slack.views_open(trigger_id=trigger_id, view=view)
                return
            except SlackApiError:
                pass
        if user_id:
            await ctx.tell_user(user_id, text, channel=channel, blocks_=message_blocks)

    async def mapped(user_id: str) -> Identity:
        identity = await ctx.identity.resolve(user_id)
        if identity.plane_user is None or identity.matched_by == "approved":
            # an approved access request may just have become real: finish it now
            if await ctx.access.check_waiting(only=user_id):
                identity = await ctx.identity.resolve(user_id)
        if identity.plane_user is None:
            raise NotMappedError()
        return identity

    async def project_fields(identity: Identity, project_id: str, add_as: str) -> dict:
        project = await plane.project(project_id)
        if project is None:
            return {"notice": ":warning: This project is not available to the bridge."}
        notice = None
        if not await ctx.identity.can_write(identity, project_id):
            notice = ":warning: You are not a member of this project in Plane, so you cannot create items in it."
        if add_as == "intake":
            if not project.get("intake_view"):
                notice = ":warning: Intake is not enabled for this project in Plane."
            return {"notice": notice}
        states, members, labels = await asyncio.gather(
            plane.states(project_id), plane.project_members(project_id), plane.labels(project_id)
        )
        bot_id = await ctx.bot_plane_id()
        return {
            "states": states,
            # assignable people: non-guest members, without the bridge's own bot account
            "members": [m for m in members if int(m.get("role") or 0) >= ROLE_MEMBER and str(m["id"]) != bot_id],
            "labels": labels,
            "notice": notice,
        }

    async def open_create(body: dict, *, metadata: dict, title: str = "", description: str = "", show_sync: bool = False) -> None:
        identity = await mapped(body["user"]["id"] if "user" in body else body["user_id"])
        projects = await plane.projects()
        if not projects:
            raise UserFacingError("The bridge's Plane bot is not a member of any project yet. Ask a Plane admin to add it.")
        extra: dict = {}
        project_id = None
        if len(projects) == 1:
            project_id = str(projects[0]["id"])
            extra = await project_fields(identity, project_id, "work_item")
        view = blocks.create_modal(
            projects=projects,
            metadata=metadata,
            project_id=project_id,
            title=title,
            description=description,
            show_sync=show_sync,
            **extra,
        )
        await ctx.slack.views_open(trigger_id=body["trigger_id"], view=view)

    async def link_and_announce(identity: Identity, channel: str, thread_ts: str, issue: IssueView, sync: bool) -> None:
        if await ctx.link_and_post_card(channel, thread_ts, issue, sync=sync, created_by=identity.slack_user_id):
            return
        await ctx.tell_user(
            identity.slack_user_id,
            f"{blocks.issue_link(issue)} is ready, but I could not post in that channel, so the thread is not "
            "linked. Invite the Plane app to the channel (`/invite @Plane`) and use *Link work item* on the message.",
        )

    # ---- 1. /plane ---------------------------------------------------
    @app.command("/plane")
    async def plane_command(ack, command):
        raw = (command.get("text") or "").strip()
        text = raw.lower()
        if text in ("help", "?", "usage"):
            await ack(HELP)
            return
        if text == "list" or text.startswith("list "):
            await plane_list(ack, command, raw[4:].strip())
            return
        await ack()
        try:
            await open_create(command, metadata={"src": "command", "channel": command.get("channel_id")})
        except Exception as exc:
            await fail(command, exc, channel=command.get("channel_id"))

    async def list_answer(user_id: str, query_text: str) -> tuple[str, list[dict] | None]:
        """(text, blocks) for `/plane list`: the same visibility as the MCP tools."""
        if ctx.query is None:
            return "Work item queries are not turned on for this bridge (QUERY_MCP).", None
        try:
            filters = parse_command(query_text)
        except QueryError as exc:
            return f"{blocks.esc(str(exc))}\nFilters: {FILTER_HELP}", None
        wait = ctx.query.limiter.allow(f"slack:{user_id}")
        if wait:
            return f"Too many queries; try again in {int(wait)} seconds.", None
        try:
            identity = await mapped(user_id)
            result = await ctx.query.query(identity.plane_user_id, filters)
        except QueryError as exc:
            return blocks.esc(str(exc)), None
        except Exception as exc:
            return ctx.explain(exc), None
        return query_slack_blocks(result, query_text)

    async def plane_list(ack, command: dict, query_text: str) -> None:
        user_id = command["user_id"]
        work = asyncio.ensure_future(list_answer(user_id, query_text))
        try:  # Slack wants the answer within 3 s; the index is local, the lookups are cached
            text, blocks_ = await asyncio.wait_for(asyncio.shield(work), timeout=2.2)
        except asyncio.TimeoutError:
            await ack(text="Looking that up…")
            text, blocks_ = await work
            await ctx.tell_user(user_id, text, channel=command.get("channel_id"), blocks_=blocks_)
            return
        await ack(text=text, blocks=blocks_)  # a slash command answer is visible only to its user

    # ---- 2. shortcut: create work item from a message ----------------
    @app.shortcut("plane_create_work_item")
    async def create_shortcut(ack, shortcut):
        await ack()
        try:
            message = shortcut.get("message") or {}
            channel = (shortcut.get("channel") or {}).get("id")
            raw = message.get("text") or ""
            text = slack_text_to_plain(raw, await ctx.identity.slack_mentions(raw))
            first_line = next((ln.strip() for ln in text.splitlines() if ln.strip()), "")
            await open_create(
                shortcut,
                metadata={"src": "shortcut", "channel": channel, "thread_ts": message.get("thread_ts") or message.get("ts")},
                title=blocks.truncate(first_line, 120),
                description=text,
                show_sync=True,
            )
        except Exception as exc:
            await fail(shortcut, exc)

    @app.action("project_select")
    async def create_modal_project_changed(ack, body):
        await ack()
        await rebuild_create_modal(body)

    @app.action("add_as_select")
    async def create_modal_add_as_changed(ack, body):
        await ack()
        await rebuild_create_modal(body)

    async def rebuild_create_modal(body: dict) -> None:
        view = body.get("view") or {}
        if view.get("callback_id") != "create_work_item":
            return
        values = (view.get("state") or {}).get("values") or {}
        meta = _meta(view)
        try:
            identity = await mapped(body["user"]["id"])
            projects = await plane.projects()
            project_id = read_value(values, "project")
            add_as = read_value(values, "add_as") or "work_item"
            extra = await project_fields(identity, project_id, add_as) if project_id else {}
            new_view = blocks.create_modal(
                projects=projects,
                metadata=meta,
                project_id=project_id,
                add_as=add_as,
                title=read_value(values, "title") or "",
                description=read_value(values, "description") or "",
                show_sync=meta.get("src") == "shortcut",
                sync_checked="sync" in (read_value(values, "sync") or []),
                **extra,
            )
        except Exception as exc:
            new_view = blocks.message_modal("Create work item", ctx.explain(exc))
        try:
            await ctx.slack.views_update(view_id=view["id"], hash=view.get("hash"), view=new_view)
        except SlackApiError as exc:
            log.warning("views.update failed: %s", exc.response.get("error"))

    @app.view("create_work_item")
    async def create_submit(ack, body, view):
        values = view["state"]["values"]
        meta = _meta(view)
        project_id = read_value(values, "project")
        title = (read_value(values, "title") or "").strip()
        errors = {}
        if not project_id:
            errors["project"] = "Choose a project."
        if not title:
            errors["title"] = "Enter a title."
        if errors:
            await ack(response_action="errors", errors=errors)
            return
        await ack()
        user_id = body["user"]["id"]
        channel = meta.get("channel")
        try:
            identity = await mapped(user_id)
            await ctx.require_writer(identity, project_id)
            add_as = read_value(values, "add_as") or "work_item"
            description = (read_value(values, "description") or "").strip()
            desc_html = mrkdwn_to_html(description) if description else ""
            priority = read_value(values, "priority") or "none"

            if add_as == "intake":
                async def create(token, html):
                    return await plane.create_intake(
                        project_id,
                        {"name": title, "description_html": html or "<p></p>", "priority": priority},
                        token=token,
                    )

                created = await ctx.write(identity, create, body_html=desc_html)
                issue = await plane.view_from(created["issue_detail"], is_intake=True)
            else:
                payload: dict = {"name": title, "priority": priority}
                state = read_value(values, "state")
                if state:
                    payload["state"] = state
                assignees = read_value(values, "assignees")
                if assignees:
                    payload["assignees"] = assignees
                labels = read_value(values, "labels")
                if labels:
                    payload["labels"] = labels

                async def create(token, html):
                    data = dict(payload)
                    if html:
                        data["description_html"] = html
                    return await plane.create_issue(project_id, data, token=token)

                created = await ctx.write(identity, create, body_html=desc_html)
                issue = await ctx.get_issue(project_id, str(created["id"]), fresh=True)

            if meta.get("src") == "shortcut" and channel and meta.get("thread_ts"):
                sync = "sync" in (read_value(values, "sync") or [])
                await link_and_announce(identity, channel, meta["thread_ts"], issue, sync)
            else:
                kind = "intake item" if issue.is_intake else "work item"
                await ctx.tell_user(
                    user_id,
                    f"Created {kind} {issue.identifier} {issue.name}",
                    channel=channel,
                    blocks_=[
                        {"type": "section", "text": blocks.mrkdwn(f"Created {kind}:")},
                        *blocks.work_item_card(issue),
                    ],
                )
        except Exception as exc:
            await fail(body, exc, channel=channel, modal=False)

    # ---- 3. shortcut: link a thread to an existing work item ----------
    @app.shortcut("plane_link_work_item")
    async def link_shortcut(ack, shortcut):
        await ack()
        try:
            await mapped(shortcut["user"]["id"])
            message = shortcut.get("message") or {}
            metadata = {
                "channel": (shortcut.get("channel") or {}).get("id"),
                "thread_ts": message.get("thread_ts") or message.get("ts"),
            }
            await ctx.slack.views_open(trigger_id=shortcut["trigger_id"], view=blocks.link_modal(metadata=metadata))
        except Exception as exc:
            await fail(shortcut, exc)

    async def search_work_items(identity: Identity, query: str) -> list[dict]:
        rows: list[dict] = []
        m = IDENTIFIER_RE.match(query)
        if m and "-" in query:
            try:
                issue = await plane.get_issue_by_identifier(m.group(1), int(m.group(2)), token=identity.token)
                rows.append({"text": f"{issue.identifier} {issue.name}", "project_id": issue.project_id, "id": issue.id})
            except (PlaneNotFound, PlaneForbidden):
                pass
        if not rows:
            for hit in await plane.search(query, limit=20, token=identity.token):
                rows.append(
                    {
                        "text": f"{hit['project__identifier']}-{hit['sequence_id']} {hit['name']}",
                        "project_id": str(hit["project_id"]),
                        "id": str(hit["id"]),
                    }
                )
        allowed: dict[str, bool] = {}
        out = []
        for row in rows:
            pid = row["project_id"]
            if pid not in allowed:
                # only offer items in projects both the bot and the user can work in
                allowed[pid] = (await plane.project(pid)) is not None and await ctx.identity.can_write(identity, pid)
            if allowed[pid]:
                out.append(blocks.option(row["text"], f"{pid}:{row['id']}"))
        return out

    @app.options("work_item_search")
    async def work_item_options(ack, body):
        query = (body.get("value") or "").strip()
        user_id = body["user"]["id"]
        if len(query) < 2:
            await ack(options=[])
            return
        seq = search_seq[user_id] = search_seq.get(user_id, 0) + 1
        key = f"{user_id}:{query.lower()}"
        options = search_cache.get(key)
        if options is None:
            # Debounce: Slack sends a request per pause in typing. Wait a beat and
            # answer only the newest query, so a burst costs one Plane request.
            await asyncio.sleep(SEARCH_DEBOUNCE_SECONDS)
            if search_seq.get(user_id) != seq:
                await ack(options=[])
                return
            try:
                identity = await ctx.identity.resolve(user_id)
                options = await search_work_items(identity, query) if identity.plane_user else []
                search_cache.set(key, options)
            except PlaneError as exc:
                log.warning("work item search failed: %s", exc)
                options = []
        await ack(options=options[:100])

    @app.view("link_work_item")
    async def link_submit(ack, body, view):
        values = view["state"]["values"]
        meta = _meta(view)
        ref = read_value(values, "work_item") or ""
        if ":" not in ref:
            await ack(response_action="errors", errors={"work_item": "Choose a work item."})
            return
        await ack()
        channel, thread_ts = meta.get("channel"), meta.get("thread_ts")
        try:
            project_id, issue_id = ref.split(":", 1)
            identity = await mapped(body["user"]["id"])
            await ctx.require_writer(identity, project_id)
            if not channel or not thread_ts:
                raise UserFacingError("I could not tell which thread to link. Use the shortcut on a channel message.")
            issue = await ctx.get_issue(project_id, issue_id, fresh=True)
            sync = "sync" in (read_value(values, "sync") or [])
            await link_and_announce(identity, channel, thread_ts, issue, sync)
        except Exception as exc:
            await fail(body, exc, channel=channel, modal=False)

    # ---- 4. thread sync: Slack -> Plane --------------------------------
    async def comment_html(identity: Identity, message: dict, *, as_bot: bool) -> str:
        text = message.get("text") or ""
        html = mrkdwn_to_html(text, await ctx.identity.slack_mentions(text))
        files = message.get("files") or []
        if files:
            html += f"<p><em>[{len(files)} file(s) attached in Slack]</em></p>"
        return ctx.authored_html(identity, html, as_bot=as_bot)

    async def sync_reply_created(link: ThreadLink, event: dict) -> None:
        channel, ts = event["channel"], event["ts"]
        async with ctx.lock(f"{channel}:{link.thread_ts}"):
            if store.comment_for_message(channel, ts):
                return  # already mirrored
            identity = await ctx.identity.resolve(event["user"], max_wait=BACKGROUND_WAIT)
            external_id = slack_external_id(channel, ts)
            via = "bot"
            try:
                comment = None
                if identity.token:
                    try:
                        comment = await plane.create_comment(
                            link.project_id,
                            link.issue_id,
                            await comment_html(identity, event, as_bot=False),
                            token=identity.token,
                            external_id=external_id,
                            max_wait=BACKGROUND_WAIT,
                        )
                        via = identity.slack_user_id
                    except PlaneForbidden:
                        log.info("personal token refused for %s; writing as the bot", identity.slack_user_id)
                if comment is None:
                    comment = await plane.create_comment(
                        link.project_id,
                        link.issue_id,
                        await comment_html(identity, event, as_bot=True),
                        external_id=external_id,
                        max_wait=BACKGROUND_WAIT,
                    )
                comment_id = str(comment["id"])
            except PlaneConflict as exc:  # Plane already has a comment for this Slack message
                if not exc.existing_id:
                    return
                comment_id = exc.existing_id
            store.map_comment(
                comment_id, channel, ts, project_id=link.project_id, issue_id=link.issue_id, origin="slack", via=via
            )

    async def sync_reply_changed(ref: CommentRef, message: dict, thread_key: str) -> None:
        async with ctx.lock(thread_key):
            identity = await ctx.identity.resolve(message.get("user") or "", max_wait=BACKGROUND_WAIT)
            token = store.get_token(ref.via) if ref.via and ref.via != "bot" else None
            html = await comment_html(identity, message, as_bot=ref.via == "bot")
            try:
                await plane.update_comment(
                    ref.project_id, ref.issue_id, ref.plane_comment_id, html, token=token, max_wait=BACKGROUND_WAIT
                )
            except PlaneForbidden:
                if token is None:
                    raise
                # token revoked since the comment was written: the bot (a project admin) may still edit
                await plane.update_comment(
                    ref.project_id, ref.issue_id, ref.plane_comment_id, html, max_wait=BACKGROUND_WAIT
                )
            except PlaneNotFound:
                store.unmap_comment(ref.plane_comment_id)

    async def sync_reply_deleted(ref: CommentRef, thread_key: str) -> None:
        async with ctx.lock(thread_key):
            token = store.get_token(ref.via) if ref.via and ref.via != "bot" else None
            try:
                try:
                    await plane.delete_comment(
                        ref.project_id, ref.issue_id, ref.plane_comment_id, token=token, max_wait=BACKGROUND_WAIT
                    )
                except PlaneForbidden:
                    if token is None:
                        raise
                    await plane.delete_comment(
                        ref.project_id, ref.issue_id, ref.plane_comment_id, max_wait=BACKGROUND_WAIT
                    )
            except PlaneNotFound:
                pass
            store.unmap_comment(ref.plane_comment_id)

    @app.event("message")
    async def on_message(event):
        await ctx.ensure_bot_identity()
        subtype = event.get("subtype")
        channel = event.get("channel")
        try:
            await ctx.triage.on_message(event)
        except Exception:
            log.exception("bug report detection failed in %s", channel)
        try:
            if subtype in (None, "file_share", "thread_broadcast"):
                thread_ts, ts = event.get("thread_ts"), event.get("ts")
                if not thread_ts or thread_ts == ts or not event.get("user"):
                    return
                if ctx.is_own_slack_message(event) or event.get("bot_id"):
                    return  # never mirror our own posts (or other bots') back into Plane
                link = store.get_link(channel, thread_ts)
                if link and link.sync:
                    await sync_reply_created(link, event)
            elif subtype == "message_changed":
                message = event.get("message") or {}
                previous = event.get("previous_message") or {}
                if ctx.is_own_slack_message(message) or message.get("bot_id"):
                    return
                ref = store.comment_for_message(channel, message.get("ts") or "")
                if ref is None or ref.origin != "slack":
                    return
                if message.get("text") == previous.get("text"):
                    return  # unfurl/attachment update, not an edit
                thread_ts = message.get("thread_ts") or previous.get("thread_ts") or message.get("ts")
                await sync_reply_changed(ref, message, f"{channel}:{thread_ts}")
            elif subtype == "message_deleted":
                previous = event.get("previous_message") or {}
                ts = event.get("deleted_ts") or previous.get("ts") or ""
                ref = store.comment_for_message(channel, ts)
                if ref is None or ref.origin != "slack":
                    return
                thread_ts = previous.get("thread_ts") or ts
                await sync_reply_deleted(ref, f"{channel}:{thread_ts}")
        except Exception:
            log.exception("thread sync (Slack -> Plane) failed for %s", channel)

    @app.event("app_mention")
    async def on_app_mention(event):
        """A mention of the app. In a triage channel it may be a report or a
        follow-up; the `message` event for the same message is recognised as the same one."""
        await ctx.ensure_bot_identity()
        try:
            await ctx.triage.on_message(event, mentioned=True)
        except Exception:
            log.exception("bug report detection failed in %s", event.get("channel"))

    # ---- reply modal (channel notifications, DMs) ----------------------
    @app.action("reply_open")
    async def reply_open(ack, body, action):
        await ack()
        try:
            project_id, issue_id = (action.get("value") or ":").split(":", 1)
            identity = await mapped(body["user"]["id"])
            await ctx.require_writer(identity, project_id)
            try:
                label = blocks.issue_link(await ctx.get_issue(project_id, issue_id))
            except PlaneError:
                label = "this work item"
            channel = (body.get("container") or {}).get("channel_id") or (body.get("channel") or {}).get("id")
            await ctx.slack.views_open(
                trigger_id=body["trigger_id"],
                view=blocks.reply_modal(label, metadata={"p": project_id, "i": issue_id, "c": channel}),
            )
        except Exception as exc:
            await fail(body, exc)

    @app.view("reply_comment")
    async def reply_submit(ack, body, view):
        text = (read_value(view["state"]["values"], "comment") or "").strip()
        if not text:
            await ack(response_action="errors", errors={"comment": "Write a comment."})
            return
        await ack()
        meta = _meta(view)
        user_id = body["user"]["id"]
        try:
            identity = await mapped(user_id)
            await ctx.require_writer(identity, meta["p"])
            html = mrkdwn_to_html(text, await ctx.identity.slack_mentions(text))

            async def create(token, body_html):
                # No Slack message stands behind this comment, so it carries no
                # external id: it is mirrored to linked threads like any Plane comment.
                return await plane.create_comment(meta["p"], meta["i"], body_html, token=token)

            await ctx.write(identity, create, body_html=html)
            await ctx.tell_user(user_id, "Your reply was added as a comment in Plane.", channel=meta.get("c"))
        except Exception as exc:
            await fail(body, exc, channel=meta.get("c"), modal=False)

    # ---- 7. link unfurls + card actions --------------------------------
    @app.event("link_shared")
    async def on_link_shared(event):
        unfurls: dict[str, dict] = {}
        for link in (event.get("links") or [])[:5]:
            url = link.get("url") or ""
            parsed = parse_issue_url(
                url, plane_host=ctx.settings.plane_host, workspace_slug=ctx.settings.plane_workspace_slug
            )
            if not parsed:
                continue
            try:
                if parsed[0] == "identifier":
                    issue = await plane.get_issue_by_identifier(parsed[1], int(parsed[2]))
                    ctx.remember_issue(issue)
                else:
                    issue = await ctx.get_issue(parsed[1], parsed[2])
            except PlaneError as exc:
                log.info("no unfurl for %s: %s", url, exc)
                continue
            unfurls[url] = {"blocks": blocks.work_item_card(issue)}
        if not unfurls:
            return
        try:
            if event.get("source") == "composer" and event.get("unfurl_id"):
                await ctx.slack.chat_unfurl(unfurl_id=event["unfurl_id"], source="composer", unfurls=unfurls)
            else:
                await ctx.slack.chat_unfurl(channel=event["channel"], ts=event["message_ts"], unfurls=unfurls)
        except SlackApiError as exc:
            log.warning("chat.unfurl failed: %s", exc.response.get("error"))

    @app.action("view_in_plane")
    async def view_in_plane(ack):
        await ack()  # URL button; nothing to do

    @app.action("assign_to_me")
    async def assign_to_me(ack, body, action):
        await ack()
        target = refresh_target(body)
        channel = target["channel"] if target else None
        user_id = body["user"]["id"]
        try:
            project_id, issue_id = (action.get("value") or ":").split(":", 1)
            identity = await mapped(user_id)
            await ctx.require_writer(identity, project_id)
            issue = await ctx.get_issue(project_id, issue_id, fresh=True)
            me = identity.plane_user_id
            if me in issue.assignee_ids:
                await ctx.tell_user(user_id, f"You are already assigned to {issue.identifier}.", channel=channel)
                return

            async def assign(token, _html):
                return await plane.update_issue(
                    project_id, issue_id, {"assignees": issue.assignee_ids + [me]}, token=token
                )

            await ctx.write(identity, assign)
            await ctx.refresh_card(target, await ctx.get_issue(project_id, issue_id, fresh=True))
        except Exception as exc:
            await fail(body, exc, channel=channel, modal=False)

    @app.action("edit_work_item")
    async def edit_open(ack, body, action):
        await ack()
        try:
            project_id, issue_id = (action.get("value") or ":").split(":", 1)
            identity = await mapped(body["user"]["id"])
            await ctx.require_writer(identity, project_id)
            issue, fields = await asyncio.gather(
                ctx.get_issue(project_id, issue_id, fresh=True), project_fields(identity, project_id, "work_item")
            )
            view = blocks.edit_modal(
                issue,
                states=fields.get("states") or [],
                members=fields.get("members") or [],
                labels=fields.get("labels") or [],
                metadata={"p": project_id, "i": issue_id, "r": refresh_target(body)},
            )
            await ctx.slack.views_open(trigger_id=body["trigger_id"], view=view)
        except Exception as exc:
            await fail(body, exc)

    @app.view("edit_work_item")
    async def edit_submit(ack, body, view):
        values = view["state"]["values"]
        title = (read_value(values, "title") or "").strip()
        if not title:
            await ack(response_action="errors", errors={"title": "Enter a title."})
            return
        await ack()
        meta = _meta(view)
        target = meta.get("r")
        channel = target.get("channel") if target else None
        try:
            project_id, issue_id = meta["p"], meta["i"]
            identity = await mapped(body["user"]["id"])
            await ctx.require_writer(identity, project_id)
            current = await ctx.get_issue(project_id, issue_id, fresh=True)
            payload: dict = {}
            if title != current.name:
                payload["name"] = title
            state = read_value(values, "state")
            if state and state != current.state_id:
                payload["state"] = state
            priority = read_value(values, "priority")
            if priority and priority != current.priority:
                payload["priority"] = priority
            assignees = read_value(values, "assignees")
            if assignees is not None and set(assignees) != set(current.assignee_ids):
                payload["assignees"] = assignees
            labels = read_value(values, "labels")
            if labels is not None and set(labels) != set(current.label_ids):
                payload["labels"] = labels
            if payload:  # only changed fields, so Plane reports only real changes

                async def save(token, _html):
                    return await plane.update_issue(project_id, issue_id, payload, token=token)

                await ctx.write(identity, save)
                current = await ctx.get_issue(project_id, issue_id, fresh=True)
            await ctx.refresh_card(target, current)
        except Exception as exc:
            await fail(body, exc, channel=channel, modal=False)

    # ---- 8. Home tab ---------------------------------------------------
    async def publish_home(user_id: str) -> None:
        identity = await ctx.identity.resolve(user_id)
        try:  # opening Home is a good moment to notice people who have just joined Plane
            if await ctx.access.check_waiting(only=None if identity.is_admin else user_id):
                identity = await ctx.identity.resolve(user_id)
        except PlaneError as exc:
            log.warning("access-request check skipped: %s", exc)
        row = store.get_user(user_id)
        try:
            names = {str(p["id"]): f"{p['identifier']} · {p['name']}" for p in await plane.projects()}
        except PlaneError:
            names = {}
        user_mappings = access_requests = triage = None
        if identity.is_admin:  # the admin sections are built for admins only
            triage = (
                list(ctx.settings.triage_channels),
                store.triage_channels(),
                ctx.settings.triage_seen_emoji,
                ctx.settings.triage_recorded_emoji,
                ctx.settings.triage_followups,
            )
            try:
                people = await mappable_members()
            except PlaneError:
                people = []
            members = {str(m["id"]): m for m in people}
            by_email = {(m.get("email") or "").lower(): m for m in people}
            user_mappings = [(m.slack_user_id, members.get(m.plane_user_id)) for m in store.list_manual_mappings()]
            access_requests = [
                (r, by_email.get(r.email)) for r in store.list_access_requests("pending", "approved", "active")
            ]
        mappings = store.list_project_channels()
        view = blocks.home_view(
            slack_user_id=user_id,
            slack_email=identity.email,
            plane_member=identity.plane_user,
            matched_by=identity.matched_by,
            has_token=identity.token is not None,
            dm_enabled=bool(row and row.dm_enabled),
            is_admin=identity.is_admin,
            mappings=mappings,
            digests={m.id: store.get_digest(m.id) for m in mappings},
            triage=triage,
            project_names=names,
            plane_url=f"{ctx.settings.plane_base_url}/{ctx.settings.plane_workspace_slug}/",
            user_mappings=user_mappings,
            access_request=store.get_access_request(user_id),
            access_requests=access_requests,
            plane_base_url=ctx.settings.plane_base_url,
        )
        await ctx.slack.views_publish(user_id=user_id, view=view)

    @app.event("app_home_opened")
    async def on_home_opened(event):
        if event.get("tab", "home") != "home":
            return
        try:
            await publish_home(event["user"])
        except Exception:
            log.exception("could not publish Home for %s", event.get("user"))

    @app.action("connect_open")
    async def connect_open(ack, body):
        await ack()
        try:
            url = f"{ctx.settings.plane_base_url}/settings/profile/api-tokens/"
            await ctx.slack.views_open(trigger_id=body["trigger_id"], view=blocks.connect_modal(url))
        except Exception as exc:
            await fail(body, exc)

    @app.view("connect_account")
    async def connect_submit(ack, body, view):
        token = (read_value(view["state"]["values"], "token") or "").strip()
        user_id = body["user"]["id"]
        if not token:
            await ack(response_action="errors", errors={"token": "Paste your personal API token."})
            return
        try:  # validated before the ack so a bad token is reported in the modal
            await asyncio.wait_for(ctx.identity.connect(user_id, token), timeout=2.5)
        except ValueError as exc:
            await ack(response_action="errors", errors={"token": str(exc)})
            return
        except (asyncio.TimeoutError, PlaneError):
            await ack(response_action="errors", errors={"token": "Could not reach Plane to check the token. Try again."})
            return
        await ack()
        await publish_home(user_id)

    @app.action("disconnect")
    async def disconnect(ack, body):
        await ack()
        user_id = body["user"]["id"]
        ctx.identity.disconnect(user_id)
        await publish_home(user_id)

    @app.action("toggle_dm")
    async def toggle_dm(ack, body, action):
        await ack()
        user_id = body["user"]["id"]
        try:
            await mapped(user_id)
            store.set_dm_enabled(user_id, action.get("value") == "on")
            await publish_home(user_id)
        except Exception as exc:
            await fail(body, exc)

    # ---- 5. project -> channel notification mappings (admins) ----------
    async def admin(user_id: str, what: str = "project notifications") -> Identity:
        """The acting user must resolve to a Plane workspace admin *now*; called
        on every admin action and submit, not only when a view is rendered."""
        identity = await mapped(user_id)
        if not identity.is_admin:
            raise UserFacingError(f"Only Plane workspace admins can manage {what}.")
        return identity

    async def mappable_projects() -> list[dict]:
        projects = await plane.projects()
        if not projects:
            raise UserFacingError("The bridge's Plane bot is not a member of any project yet. Add it to a project in Plane first.")
        return projects

    @app.action("mapping_add")
    async def mapping_add(ack, body):
        await ack()
        try:
            await admin(body["user"]["id"])
            await ctx.slack.views_open(
                trigger_id=body["trigger_id"], view=blocks.mapping_modal(projects=await mappable_projects())
            )
        except Exception as exc:
            await fail(body, exc)

    @app.action("mapping_menu")
    async def mapping_menu(ack, body, action):
        await ack()
        user_id = body["user"]["id"]
        try:
            await admin(user_id)
            op, _, raw_id = ((action.get("selected_option") or {}).get("value") or "").partition(":")
            mapping = store.get_project_channel(int(raw_id)) if raw_id.isdigit() else None
            if mapping is None:
                await publish_home(user_id)
                return
            if op == "edit":
                await ctx.slack.views_open(
                    trigger_id=body["trigger_id"],
                    view=blocks.mapping_modal(
                        projects=await mappable_projects(), mapping=mapping, digest=store.get_digest(mapping.id)
                    ),
                )
            elif op == "remove":
                store.delete_project_channel(mapping.id)
                await publish_home(user_id)
        except Exception as exc:
            await fail(body, exc)

    @app.view("mapping_save")
    async def mapping_save(ack, body, view):
        values = view["state"]["values"]
        user_id = body["user"]["id"]
        mapping_id = _meta(view).get("id")
        project_id = read_value(values, "project")
        channel = read_value(values, "channel")
        events = read_value(values, "events") or []
        errors = {}
        if not project_id:
            errors["project"] = "Choose a project."
        if not channel:
            errors["channel"] = "Choose a channel."
        digest, digest_errors = read_digest(values, mapping_id or 0)
        errors.update(digest_errors)
        if errors:
            await ack(response_action="errors", errors=errors)
            return
        try:  # validated before the ack so problems are reported in the modal
            await asyncio.wait_for(admin(user_id), timeout=2.0)
            project = await asyncio.wait_for(plane.project(project_id), timeout=2.0)
        except UserFacingError as exc:
            await ack(response_action="errors", errors={"project": str(exc)})
            return
        except (asyncio.TimeoutError, PlaneError):
            await ack(response_action="errors", errors={"project": "Could not reach Plane. Try again."})
            return
        if project is None:
            await ack(response_action="errors", errors={"project": "The bridge's Plane bot is not a member of this project."})
            return
        clash = [m for m in store.list_project_channels(project_id) if m.channel == channel and m.id != mapping_id]
        if clash:
            await ack(
                response_action="errors",
                errors={"channel": "This project already notifies that channel. Edit the existing entry instead."},
            )
            return
        toggles = {key: key in events for key in EVENT_TOGGLES}
        chosen = ", ".join(blocks.EVENT_LABELS[k].lower() for k in EVENT_TOGGLES if toggles[k]) or "no events"
        try:  # doubles as the check that the app can post there
            await ctx.slack.chat_postMessage(
                channel=channel,
                text=f"Plane notifications for *{blocks.esc(project['name'])}* are set up in this channel by <@{user_id}>: {chosen}.",
            )
        except SlackApiError:
            await ack(
                response_action="errors",
                errors={"channel": "The Plane app cannot post in that channel. Invite it (/invite @Plane) and save again."},
            )
            return
        try:
            saved_id = store.save_project_channel(project_id, channel, toggles, mapping_id=mapping_id, created_by=user_id)
        except sqlite3.IntegrityError:
            await ack(response_action="errors", errors={"channel": "This project already notifies that channel."})
            return
        store.save_digest(dataclasses.replace(digest, mapping_id=saved_id), updated_by=user_id)
        await ack()
        await publish_home(user_id)

    def read_digest(values: dict, mapping_id: int) -> tuple[DigestSettings, dict]:
        """Digest settings from the mapping modal, and input errors by block."""
        flags = read_value(values, "digest") or []
        errors: dict[str, str] = {}
        cron = " ".join((read_value(values, "digest_cron") or "").split())
        tz = (read_value(values, "digest_tz") or "").strip()
        groups = [g for g in read_value(values, "digest_groups") or [] if g in STATE_GROUPS]
        raw_max = (read_value(values, "digest_max") or "").strip()
        try:
            parse_cron(cron)
        except CronError as exc:
            errors["digest_cron"] = str(exc)
        if zone(tz) is None:
            errors["digest_tz"] = "Enter a time zone such as America/Toronto or UTC."
        if not ASCII_NUMBER.fullmatch(raw_max) or not 1 <= int(raw_max) <= DIGEST_MAX_ITEMS:
            errors["digest_max"] = f"Enter a number from 1 to {DIGEST_MAX_ITEMS}."
        if "on" in flags and not groups:
            errors["digest_groups"] = "Choose at least one state group."
        digest = DigestSettings(
            mapping_id=mapping_id,
            enabled="on" in flags,
            cron=cron,
            tz=tz,
            state_groups=tuple(groups),
            at_channel="at_channel" in flags,
            max_items=int(raw_max) if ASCII_NUMBER.fullmatch(raw_max) else 0,
        )
        return digest, errors

    # ---- bug triage channels (admins) ------------------------------------
    @app.action("triage_add")
    async def triage_add(ack, body):
        await ack()
        try:
            await admin(body["user"]["id"], "bug triage")
            await ctx.slack.views_open(trigger_id=body["trigger_id"], view=blocks.triage_channel_modal(turn_on=True))
        except Exception as exc:
            await fail(body, exc)

    @app.action("triage_remove")
    async def triage_remove(ack, body):
        await ack()
        try:
            await admin(body["user"]["id"], "bug triage")
            await ctx.slack.views_open(trigger_id=body["trigger_id"], view=blocks.triage_channel_modal(turn_on=False))
        except Exception as exc:
            await fail(body, exc)

    async def triage_result(body: dict, text: str) -> None:
        """Show how a triage channel change ended in its (already acknowledged) modal."""
        try:
            await ctx.slack.views_update(view_id=body["view"]["id"], view=blocks.message_modal("Bug triage", text))
        except SlackApiError as exc:
            log.warning("views.update failed: %s", exc.response.get("error"))
            await ctx.tell_user(body["user"]["id"], text)

    async def triage_working(ack) -> None:
        # Acknowledge at once: the admin check and posting in the channel can
        # take longer than Slack's 3 seconds. The outcome replaces this view.
        await ack(response_action="update", view=blocks.message_modal("Bug triage", "Working on it…"))

    @app.view("triage_add_save")
    async def triage_add_save(ack, body, view):
        user_id = body["user"]["id"]
        channel = read_value(view["state"]["values"], "channel")
        if not channel:
            await ack(response_action="errors", errors={"channel": "Choose a channel."})
            return
        if ctx.triage.enabled(channel):
            await ack(response_action="errors", errors={"channel": "Bug triage is already on in this channel."})
            return
        await triage_working(ack)
        try:
            await admin(user_id, "bug triage")
        except Exception as exc:
            await triage_result(body, ctx.explain(exc))
            return
        seen, recorded = ctx.settings.triage_seen_emoji, ctx.settings.triage_recorded_emoji
        try:  # doubles as the check that the app is in the channel (it must be, to see messages)
            await ctx.slack.chat_postMessage(
                channel=channel,
                text=(
                    f"Bug triage is on in this channel (set up by <@{user_id}>). To report, write `@Plane [bug] …` "
                    f"or `@Plane [feature] …`: I react :{seen}:, the report is triaged, and once a work item exists "
                    f"I post it in the message's thread and switch to :{recorded}:. Replies in that thread become "
                    f"comments on the work item."
                    + (
                        f" To ask about a report, reply `@Plane …` in its thread: :{seen}:, then :{recorded}: once "
                        f"it is answered on the work item." if ctx.settings.triage_followups else ""
                    )
                ),
            )
        except SlackApiError:
            await triage_result(
                body, f"The Plane app cannot post in <#{channel}>. Invite it (/invite @Plane) and try again."
            )
            return
        store.add_triage_channel(channel, created_by=user_id)
        log.info("bug triage turned on in %s by %s", channel, user_id)
        await triage_result(body, f"Bug triage is on in <#{channel}>.")
        await publish_home(user_id)

    @app.view("triage_remove_save")
    async def triage_remove_save(ack, body, view):
        user_id = body["user"]["id"]
        channel = read_value(view["state"]["values"], "channel")
        if not channel:
            await ack(response_action="errors", errors={"channel": "Choose a channel."})
            return
        if channel in ctx.settings.triage_channels:
            await ack(
                response_action="errors",
                errors={"channel": "This channel is listed in TRIAGE_CHANNELS; remove it there to turn triage off."},
            )
            return
        if channel not in store.triage_channels():
            await ack(response_action="errors", errors={"channel": "Bug triage is not on in this channel."})
            return
        await triage_working(ack)
        try:
            await admin(user_id, "bug triage")
        except Exception as exc:
            await triage_result(body, ctx.explain(exc))
            return
        store.remove_triage_channel(channel)
        log.info("bug triage turned off in %s by %s", channel, user_id)
        await triage_result(body, f"Bug triage is off in <#{channel}>.")
        await publish_home(user_id)

    # ---- manual user mappings (admins) ---------------------------------
    async def mappable_members() -> list[dict]:
        return await ctx.identity.mappable_members(await ctx.bot_plane_id())

    @app.action("usermap_add")
    async def usermap_add(ack, body):
        await ack()
        try:
            await admin(body["user"]["id"], "user mappings")
            members = await mappable_members()
            if not members:
                raise UserFacingError("Plane returned no workspace members to map to.")
            await ctx.slack.views_open(trigger_id=body["trigger_id"], view=blocks.user_mapping_modal(members))
        except Exception as exc:
            await fail(body, exc)

    @app.action("usermap_remove")
    async def usermap_remove(ack, body):
        await ack()
        try:
            await admin(body["user"]["id"], "user mappings")
            await ctx.slack.views_open(trigger_id=body["trigger_id"], view=blocks.user_unmap_modal())
        except Exception as exc:
            await fail(body, exc)

    @app.options("plane_member_search")
    async def plane_member_options(ack, body):
        """Options for the member select when the workspace has more than 100
        members. Served from the cached member list: no Plane request per keystroke."""
        query = (body.get("value") or "").strip().lower()
        try:
            await admin(body["user"]["id"], "user mappings")
            members = await mappable_members()
        except (UserFacingError, PlaneError):
            await ack(options=[])
            return
        hits = [
            m for m in members if query in blocks.user_name(m).lower() or query in (m.get("email") or "").lower()
        ]
        await ack(options=[blocks.member_option(m) for m in hits[: blocks.MAX_OPTIONS]])

    async def checked_mapping_request(user_id: str, slack_user: str | None) -> list[dict]:
        """Shared pre-ack validation for the two mapping modals: the acting user
        is an admin right now, and a Slack user was chosen. Returns the members."""
        if not slack_user:
            raise UserFacingError("Choose a Slack user.")
        await admin(user_id, "user mappings")
        return await mappable_members()

    @app.view("user_mapping_save")
    async def user_mapping_save(ack, body, view):
        values = view["state"]["values"]
        user_id = body["user"]["id"]
        slack_user = read_value(values, "slack_user")
        plane_id = read_value(values, "plane_member")

        async def validate() -> dict | None:
            members = await checked_mapping_request(user_id, slack_user)
            if (await ctx.identity.slack_profile(slack_user))["is_bot"]:
                raise UserFacingError("Bots and apps cannot be mapped to a Plane member.")
            return next((m for m in members if str(m["id"]) == str(plane_id)), None)

        try:  # validated before the ack so problems are reported in the modal
            member = await asyncio.wait_for(validate(), timeout=2.5)
        except UserFacingError as exc:
            await ack(response_action="errors", errors={"slack_user": str(exc)})
            return
        except (asyncio.TimeoutError, PlaneError):
            await ack(response_action="errors", errors={"slack_user": "Could not reach Plane. Try again."})
            return
        if member is None:
            await ack(
                response_action="errors",
                errors={"plane_member": "Choose an active Plane workspace member (not a bot)."},
            )
            return
        store.set_manual_mapping(slack_user, str(member["id"]), created_by=user_id)
        await ack()
        log.info("manual mapping set by %s: %s -> Plane member %s", user_id, slack_user, member["id"])
        await ctx.identity.resolve(slack_user)  # settle the effective identity now (a personal token still wins)
        await publish_home(user_id)

    @app.view("user_mapping_remove")
    async def user_mapping_remove(ack, body, view):
        user_id = body["user"]["id"]
        slack_user = read_value(view["state"]["values"], "slack_user")
        try:
            await asyncio.wait_for(checked_mapping_request(user_id, slack_user), timeout=2.5)
        except UserFacingError as exc:
            await ack(response_action="errors", errors={"slack_user": str(exc)})
            return
        except (asyncio.TimeoutError, PlaneError):
            await ack(response_action="errors", errors={"slack_user": "Could not reach Plane. Try again."})
            return
        if not store.delete_manual_mapping(slack_user):
            await ack(response_action="errors", errors={"slack_user": "This Slack user has no manual mapping."})
            return
        await ack()
        log.info("manual mapping removed by %s: %s", user_id, slack_user)
        request = store.get_access_request(slack_user)
        if request and request.status == "active":  # that access was this mapping; do not keep listing it as active
            store.delete_access_request(slack_user)
        await ctx.identity.resolve(slack_user)  # falls back to an email match, if there is one
        await publish_home(user_id)

    # ---- access requests: the requester ----------------------------------
    @app.action("access_request_open")
    async def access_request_open(ack, body):
        await ack()
        user_id = body["user"]["id"]
        try:
            identity = await ctx.identity.resolve(user_id)
            if identity.plane_user is not None:
                raise UserFacingError(
                    f"You are already connected to Plane as {blocks.user_name(identity.plane_user)}; "
                    "there is nothing to request."
                )
            request = store.get_access_request(user_id)
            waiting = request is not None and request.status in ("pending", "approved")
            view = blocks.access_request_modal(
                email=request.email if waiting else "", note=(request.note or "") if waiting else ""
            )
            if (body.get("view") or {}).get("type") == "modal":  # clicked inside the "not mapped" modal
                await ctx.slack.views_update(view_id=body["view"]["id"], view=view)
            else:
                await ctx.slack.views_open(trigger_id=body["trigger_id"], view=view)
        except Exception as exc:
            await fail(body, exc)

    @app.view("access_request_submit")
    async def access_request_submit(ack, body, view):
        values = view["state"]["values"]
        user_id = body["user"]["id"]
        email = normalize_email(read_value(values, "email"))
        note = (read_value(values, "note") or "").strip()[:500] or None
        if email is None:
            await ack(
                response_action="errors",
                errors={"email": "Enter one valid email address, like name@example.com."},
            )
            return
        await ack()
        try:
            identity = await ctx.identity.resolve(user_id)
            if identity.plane_user is not None:
                await ctx.tell_user(user_id, "You are already connected to Plane; no request was sent.")
                return
            request, notified, unchanged = await ctx.access.submit(user_id, email, note)
            if unchanged:
                text = blocks.access_state_text(request, ctx.settings.plane_base_url) or "Nothing changed."
            elif notified:
                who = ", ".join(f"<@{a}>" for a in notified[:20])
                text = (
                    f"Your access request for `{email}` was sent to {len(notified)} Plane workspace "
                    f"admin{'s' if len(notified) != 1 else ''}: {who}. You get a message here when it is decided."
                )
            else:
                text = (
                    f"Your access request for `{email}` is saved, but *nobody was notified*: no Slack user is "
                    "currently connected to this app as a Plane workspace admin. Ask a Plane workspace admin to "
                    "open this app's Home tab; the request is waiting for them there."
                )
            await ctx.tell_user(user_id, text)
            await publish_home(user_id)
        except Exception as exc:
            await fail(body, exc, modal=False)

    # ---- access requests: admins -----------------------------------------
    def current_request(ref: str | None, expected: str) -> AccessRequest:
        """The request an admin's button refers to, if it is still in the
        expected state; otherwise say what happened to it."""
        slack_user, _, request_id = (ref or "").partition(":")
        request = store.get_access_request(slack_user) if slack_user else None
        if request is None or request.request_id != request_id:
            raise UserFacingError("This access request no longer exists; the person sent a newer one or it was removed.")
        if request.status != expected:
            by = f" by <@{request.decided_by}>" if request.decided_by else ""
            state = {
                "pending": "is pending again",
                "approved": f"was already approved{by}",
                "active": f"was already approved{by} and is active",
                "denied": f"was already denied{by}",
                "revoked": f"was approved and then revoked{by}",
            }[request.status]
            raise UserFacingError(f"Nothing to do: this access request {state}.")
        return request

    def action_channel(body: dict) -> str | None:
        return (body.get("container") or {}).get("channel_id") or (body.get("channel") or {}).get("id")

    @app.action("access_approve")
    async def access_approve(ack, body, action):
        await ack()
        try:
            await admin(body["user"]["id"], "access requests")
            request = current_request(action.get("value"), "pending")
            member = await ctx.access.member_with_email(request.email, fresh=True)
            view = blocks.access_approve_modal(request, projects=await plane.projects(), member=member)
            await ctx.slack.views_open(trigger_id=body["trigger_id"], view=view)
        except Exception as exc:
            await fail(body, exc)

    @app.view("access_approve_submit")
    async def access_approve_submit(ack, body, view):
        values = view["state"]["values"]
        user_id = body["user"]["id"]
        try:  # checked and claimed before the ack: the admin sees at once if someone else was faster
            await asyncio.wait_for(admin(user_id, "access requests"), timeout=2.5)
            request = current_request(_meta(view).get("ref"), "pending")
            role = 5 if read_value(values, "role") == "5" else 15
            projects = [str(p) for p in read_value(values, "projects") or []]
            known = {str(p["id"]) for p in await asyncio.wait_for(plane.projects(), timeout=2.0)}
            won = store.move_access_request(
                request, "approved", decided_by=user_id, role=role, project_ids=[p for p in projects if p in known]
            )
            if not won:
                current_request(request.ref, "pending")  # raises with what happened
                raise UserFacingError("This access request was just handled by someone else.")
        except UserFacingError as exc:
            await ack(response_action="update", view=blocks.message_modal("Approve access", str(exc)))
            return
        except (asyncio.TimeoutError, PlaneError):
            await ack(response_action="update", view=blocks.message_modal("Approve access", "Could not reach Plane. Try again."))
            return
        await ack()
        try:
            outcome = await ctx.access.approve(store.get_access_request(request.slack_user_id))
            await ctx.tell_user(user_id, outcome)
        except Exception as exc:
            await ctx.tell_user(
                user_id,
                f"The approval for <@{request.slack_user_id}> could not be completed, so the request is pending "
                f"again. {ctx.explain(exc)}",
            )
        await publish_home(user_id)

    @app.action("access_deny")
    async def access_deny(ack, body, action):
        await ack()
        user_id = body["user"]["id"]
        try:
            await admin(user_id, "access requests")
            request = current_request(action.get("value"), "pending")
            if not store.move_access_request(request, "denied", decided_by=user_id):
                current_request(request.ref, "pending")
                raise UserFacingError("This access request was just handled by someone else.")
            await ctx.access.deny(store.get_access_request(request.slack_user_id))
            await publish_home(user_id)
        except Exception as exc:
            await fail(body, exc, channel=action_channel(body), modal=False)

    @app.action("access_revoke")
    async def access_revoke(ack, body, action):
        await ack()
        user_id = body["user"]["id"]
        try:
            await admin(user_id, "access requests")
            request = current_request(action.get("value"), "approved")
            member = await ctx.access.member_with_email(request.email, fresh=True)
            if member is not None:  # they joined before the click: connect them, never strand or remove a member
                await ctx.access.activate(request, member)
                await ctx.tell_user(
                    user_id,
                    f"<@{request.slack_user_id}> had already joined Plane, so the access is now active and was not "
                    "revoked. To remove someone who is already a member, do it in Plane.",
                )
            elif store.move_access_request(request, "revoked", decided_by=user_id):
                await ctx.access.revoke(store.get_access_request(request.slack_user_id))
            else:
                current_request(request.ref, "approved")
            await publish_home(user_id)
        except Exception as exc:
            await fail(body, exc, modal=False)
