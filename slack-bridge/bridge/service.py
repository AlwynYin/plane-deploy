"""Shared runtime context and the operations both directions use: writing to
Plane on behalf of a Slack user, posting/refreshing cards, loop guards."""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import logging
import re
from collections import OrderedDict

from slack_sdk.errors import SlackApiError
from slack_sdk.web.async_client import AsyncWebClient

from . import blocks
from .config import Settings
from .identity import Identity, IdentityService
from .plane_client import IssueView, PlaneClient, PlaneError, PlaneForbidden, PlaneRateLimited, TTLCache
from .storage import Storage

log = logging.getLogger("bridge.service")

# external_id the bridge puts on comments mirrored from a Slack message
SLACK_MESSAGE_ID = re.compile(r"^[A-Z][A-Z0-9]+:\d+\.\d+$")
EXTERNAL_SOURCE = "slack"


SYNC_NOTE = "Thread sync is on: replies here become comments in Plane, and Plane comments appear here."
LINK_NOTE = "Linked to this thread."
NOT_MAPPED = (
    "Your Slack account is not mapped to a Plane member. Any one of these fixes it: you request access and a "
    "Plane workspace admin approves it; your Slack email matches your Plane email; a Plane workspace admin maps "
    "you from the app's Home tab; or you connect a personal account from the app's Home tab."
)


class UserFacingError(Exception):
    """An error whose message is safe and useful to show to the Slack user."""


class NotMappedError(UserFacingError):
    """The Slack user does not resolve to a Plane member (shown with a way to request access)."""

    def __init__(self) -> None:
        super().__init__(NOT_MAPPED)


def verify_plane_signature(secret: str, body: bytes, signature: str | None) -> bool:
    """X-Plane-Signature is the hex HMAC-SHA256 of the raw request body."""
    if not secret or not signature:
        return False
    expected = hmac.new(secret.encode("utf-8"), body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, signature.strip().lower())


def slack_external_id(channel: str, ts: str) -> str:
    return f"{channel}:{ts}"


def is_bridge_comment(comment: dict) -> bool:
    """True for a Plane comment the bridge itself created from a Slack message
    (recognisable from the payload alone, before our DB row exists)."""
    return comment.get("external_source") == EXTERNAL_SOURCE and bool(
        SLACK_MESSAGE_ID.match(str(comment.get("external_id") or ""))
    )


def attribution_html(identity: Identity) -> str:
    return f"<p><strong>{blocks.esc(identity.attribution)}</strong></p>"


class Bridge:
    def __init__(
        self,
        settings: Settings,
        store: Storage,
        plane: PlaneClient,
        slack: AsyncWebClient,
    ):
        self.settings = settings
        self.store = store
        self.plane = plane
        self.slack = slack
        self.identity = IdentityService(slack, plane, store)
        from .access import AccessService  # imported here: access.py needs this module's types

        self.access = AccessService(self)
        self.bot_user_id: str | None = None
        self.bot_id: str | None = None
        self.team_id: str | None = None
        self._bot_plane_id: str | None = None
        self.issue_cache = TTLCache(60.0)
        self._locks: OrderedDict[str, asyncio.Lock] = OrderedDict()
        self.github = None  # GithubService when GITHUB_WEBHOOK_SECRET is set (main.py)
        self.feed = None  # FeedService when POCKYMOE_FEED_TOKEN is set (main.py)
        self.triage = None  # TriageService (main.py)
        self.query = None  # QueryService when QUERY_MCP=on (main.py)

    # ---- bot identity / loop guards ----------------------------------
    async def ensure_bot_identity(self) -> None:
        if self.bot_user_id:
            return
        resp = await self.slack.auth_test()
        self.bot_user_id = resp.get("user_id")
        self.bot_id = resp.get("bot_id")
        self.team_id = resp.get("team_id")

    async def bot_plane_id(self) -> str | None:
        """Plane user id behind PLANE_API_KEY (cached)."""
        if self._bot_plane_id is None:
            try:
                self._bot_plane_id = str((await self.plane.me())["id"])
            except PlaneError:
                return None
        return self._bot_plane_id

    def is_own_slack_message(self, message: dict) -> bool:
        """Was this Slack message posted by the bridge itself?"""
        if message.get("subtype") == "bot_message" and not message.get("user"):
            return message.get("bot_id") == self.bot_id if self.bot_id else True
        if self.bot_user_id and message.get("user") == self.bot_user_id:
            return True
        if self.bot_id and message.get("bot_id") == self.bot_id:
            return True
        return False

    def lock(self, key: str) -> asyncio.Lock:
        """Per-key lock (e.g. one Slack thread) so create/edit/delete of the
        same message are applied in order."""
        lock = self._locks.get(key)
        if lock is None:
            lock = asyncio.Lock()
            self._locks[key] = lock
            while len(self._locks) > 2000:
                old_key, old = next(iter(self._locks.items()))
                if old.locked():
                    break
                self._locks.pop(old_key)
        else:
            self._locks.move_to_end(key)
        return lock

    # ---- Plane reads -------------------------------------------------
    async def get_issue(self, project_id: str, issue_id: str, *, fresh: bool = False, max_wait: float = 2.0) -> IssueView:
        key = f"{project_id}:{issue_id}"
        if not fresh:
            hit = self.issue_cache.get(key)
            if hit is not None:
                return hit
        issue = await self.plane.get_issue(project_id, issue_id, max_wait=max_wait)
        self.issue_cache.set(key, issue)
        return issue

    def remember_issue(self, issue: IssueView) -> None:
        self.issue_cache.set(f"{issue.project_id}:{issue.id}", issue)

    # ---- Plane writes on behalf of a Slack user ----------------------
    async def require_writer(self, identity: Identity, project_id: str) -> None:
        if identity.plane_user is None:
            raise NotMappedError()
        if not await self.identity.can_write(identity, project_id):
            raise UserFacingError("You are not a member of this project in Plane (guests cannot edit from Slack).")

    def authored_html(self, identity: Identity, html: str, *, as_bot: bool) -> str:
        """Body to store in Plane: unchanged when written with the user's own
        token, prefixed with who did it in Slack when the bot writes."""
        return attribution_html(identity) + html if as_bot else html

    async def write(self, identity: Identity, call, *, body_html: str | None = None):
        """Run `call(token, html)` with the user's token, or the bot's.

        `call` receives the token to use (None = bot) and the HTML body with
        attribution applied when needed. A revoked personal token is dropped
        and reported to the user."""
        if identity.token:
            try:
                return await call(identity.token, body_html)
            except PlaneForbidden as exc:
                if "not valid" in exc.detail.lower():
                    self.identity.disconnect(identity.slack_user_id)
                    raise UserFacingError(
                        "Your personal Plane token is no longer valid and was disconnected. "
                        "Reconnect it from the app's Home tab and try again."
                    )
                raise UserFacingError("Plane refused this change: your account lacks permission in this project.")
        html = self.authored_html(identity, body_html, as_bot=True) if body_html is not None else None
        return await call(None, html)

    # ---- Slack output ------------------------------------------------
    def card_note(self, channel: str, ts: str | None) -> str | None:
        if not ts:
            return None
        row = self.store.link_by_card(channel, ts)
        if row is None:
            return None
        return SYNC_NOTE if row.sync else LINK_NOTE

    async def post_card(
        self, channel: str, thread_ts: str | None, issue: IssueView, *, note: str | None = None
    ) -> str | None:
        """Post a work item card. Returns the message ts, or None if the app
        cannot post in the channel."""
        try:
            resp = await self.slack.chat_postMessage(
                channel=channel,
                thread_ts=thread_ts,
                text=blocks.card_text(issue),
                blocks=blocks.work_item_card(issue, note=note),
                unfurl_links=False,
                unfurl_media=False,
            )
            return resp.get("ts")
        except SlackApiError as exc:
            log.warning("could not post card in %s: %s", channel, exc.response.get("error"))
            return None

    async def link_and_post_card(
        self, channel: str, thread_ts: str, issue: IssueView, *, sync: bool, created_by: str | None
    ) -> str | None:
        """Link a Slack thread to a work item and post its card there (the
        "Link work item" path). Returns the card ts; None, with the link
        undone, when the app cannot post in the channel."""
        self.store.link_thread(channel, thread_ts, issue.project_id, issue.id, sync=sync, created_by=created_by)
        card_ts = await self.post_card(channel, thread_ts, issue, note=SYNC_NOTE if sync else LINK_NOTE)
        if card_ts:
            self.store.set_card(channel, thread_ts, card_ts)
            return card_ts
        self.store.unlink_thread(channel, thread_ts)
        return None

    async def refresh_card(self, target: dict | None, issue: IssueView) -> None:
        """Re-render a card after a change. target = {kind: 'unfurl'|'message', channel, ts, url?}."""
        if not target or not target.get("channel") or not target.get("ts"):
            return
        try:
            if target.get("kind") == "unfurl" and target.get("url"):
                await self.slack.chat_unfurl(
                    channel=target["channel"],
                    ts=target["ts"],
                    unfurls={target["url"]: {"blocks": blocks.work_item_card(issue)}},
                )
            else:
                await self.slack.chat_update(
                    channel=target["channel"],
                    ts=target["ts"],
                    text=blocks.card_text(issue),
                    blocks=blocks.work_item_card(issue, note=self.card_note(target["channel"], target["ts"])),
                )
        except SlackApiError as exc:
            log.warning("card refresh failed: %s", exc.response.get("error"))

    async def refresh_thread_cards(self, issue: IssueView, *, skip: dict | None = None) -> None:
        for link in self.store.links_for_issue(issue.id):
            if not link.card_ts:
                continue
            if skip and skip.get("channel") == link.channel and skip.get("ts") == link.card_ts:
                continue
            await self.refresh_card({"kind": "message", "channel": link.channel, "ts": link.card_ts}, issue)

    async def tell_user(self, slack_user_id: str, text: str, *, channel: str | None = None, blocks_: list | None = None) -> None:
        """Private feedback: ephemeral in the channel when possible, else a DM."""
        if channel:
            try:
                await self.slack.chat_postEphemeral(channel=channel, user=slack_user_id, text=text, blocks=blocks_)
                return
            except SlackApiError as exc:
                log.info("ephemeral failed in %s (%s); falling back to DM", channel, exc.response.get("error"))
        try:
            await self.slack.chat_postMessage(channel=slack_user_id, text=text, blocks=blocks_, unfurl_links=False)
        except SlackApiError as exc:
            log.warning("could not DM %s: %s", slack_user_id, exc.response.get("error"))

    def explain(self, exc: Exception) -> str:
        """User-facing text for an exception raised while serving a Slack action."""
        if isinstance(exc, UserFacingError):
            return str(exc)
        if isinstance(exc, PlaneRateLimited):
            return f"Plane is rate limiting the bridge right now. Try again in about {int(exc.retry_after) + 1} seconds."
        if isinstance(exc, PlaneError) and exc.status == 400:
            # Plane's own validation message (e.g. intake not enabled, invalid assignee)
            return f"Plane rejected the request: {blocks.truncate(exc.detail, 200)}"
        log.exception("unexpected error serving a Slack action", exc_info=exc)
        return "Something went wrong talking to Plane. Please try again."
