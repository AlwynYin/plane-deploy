"""Self-service access requests.

A Slack user who is not connected to a Plane member asks for access with the
email they sign in to Plane with; a Plane workspace admin approves or denies.

What Plane v1.5.1 does, checked on a live instance, and what follows from it:
  * The public API can create and delete workspace invitations (the bot must
    be a workspace admin). Plane sends no email for those and does not check
    whether the email already belongs to a member, so the bridge checks first.
  * With instance sign-up disabled, a pending invitation is what lets that
    email sign up at all. The comparison is case-sensitive and Plane
    lower-cases the address at sign-up, so invitations are created lower-case.
  * Signing in does NOT accept the invitation. The person has to accept it in
    Plane (shown after sign-in and on /invitations/); only then do they become
    a workspace member, and the invitation disappears.
  * There is no project invitation by email in the public API; someone can be
    added to a project only once they are a workspace member.
So approval creates the invitation and remembers the chosen projects, and the
rest is deferred: `check_waiting` (periodically and when the person next
touches the app) notices the new member, adds the project memberships, turns
the approved email into a manual user mapping and tells the requester.
"""
from __future__ import annotations

import asyncio
import logging
import re
import time
from typing import TYPE_CHECKING

import httpx
from slack_sdk.errors import SlackApiError

from . import blocks
from .identity import ROLE_ADMIN, ROLE_MEMBER
from .plane_client import PlaneError, PlaneForbidden, PlaneNotFound, PlaneRateLimited, user_name
from .service import UserFacingError  # service.py imports this module lazily, so there is no cycle
from .storage import AccessRequest

if TYPE_CHECKING:
    from .service import Bridge

log = logging.getLogger("bridge.access")

EMAIL_RE = re.compile(r"^[a-z0-9._%+\-]+@[a-z0-9\-]+(\.[a-z0-9\-]+)*\.[a-z]{2,}$")
ROLE_GUEST = 5
POLL_RECENT_DAYS = 14  # approved requests older than this are only checked on demand
ON_DEMAND_EVERY = 20.0  # seconds between member-list refreshes triggered by one user's activity
PLANE_WAIT = 30.0


def normalize_email(raw: str | None) -> str | None:
    """Lower-cased, trimmed email, or None if it does not look like one."""
    email = (raw or "").strip().lower()
    if email.startswith("mailto:"):
        email = email[len("mailto:") :]
    if len(email) > 254 or not EMAIL_RE.match(email):
        return None
    return email


class AccessService:
    def __init__(self, ctx: "Bridge"):
        self.ctx = ctx
        self._checked_at: dict[str, float] = {}

    # ---- lookups -------------------------------------------------------
    async def admins(self) -> list[str]:
        """Slack users who resolve to a Plane workspace admin right now."""
        ctx = self.ctx
        bot = await ctx.bot_plane_id()
        found: list[str] = []
        for member in await ctx.plane.workspace_members():
            if int(member.get("role") or 0) != ROLE_ADMIN or member.get("is_bot") or str(member["id"]) == str(bot):
                continue
            for slack_id in ctx.store.slack_users_for_plane_user(str(member["id"])):
                if slack_id not in found and (await ctx.identity.resolve(slack_id)).is_admin:
                    found.append(slack_id)
        return found

    async def member_with_email(self, email: str, *, fresh: bool = False) -> dict | None:
        """The active workspace member (a person, not the bridge's bot) with this email."""
        people = await self.ctx.identity.mappable_members(await self.ctx.bot_plane_id(), fresh=fresh)
        return next((m for m in people if (m.get("email") or "").lower() == email), None)

    # ---- Slack output --------------------------------------------------
    async def _dm(self, slack_user_id: str, text: str, blocks_: list | None = None) -> tuple[str, str] | None:
        try:
            resp = await self.ctx.slack.chat_postMessage(
                channel=slack_user_id, text=text, blocks=blocks_, unfurl_links=False, unfurl_media=False
            )
            return (resp.get("channel") or slack_user_id, resp.get("ts") or "")
        except SlackApiError as exc:
            log.warning("could not DM %s: %s", slack_user_id, exc.response.get("error"))
            return None

    async def _close_admin_messages(self, request: AccessRequest, outcome: str) -> None:
        """Replace the Approve/Deny buttons in the admins' DMs with what happened."""
        for channel, ts in request.admin_msgs:
            try:
                await self.ctx.slack.chat_update(
                    channel=channel,
                    ts=ts,
                    text=f"Access request from <@{request.slack_user_id}>: {outcome}",
                    blocks=blocks.access_request_message(request, None, closed=outcome),
                )
            except SlackApiError as exc:
                log.info("could not update an admin's access-request DM: %s", exc.response.get("error"))

    # ---- requester -----------------------------------------------------
    async def submit(self, slack_user_id: str, email: str, note: str | None) -> tuple[AccessRequest, list[str], bool]:
        """Store the request and DM every admin. Returns (request, admins
        actually notified, unchanged). `unchanged` is True for a repeat of a
        request that is already pending or approved: nothing is sent twice."""
        ctx = self.ctx
        current = ctx.store.get_access_request(slack_user_id)
        if current and current.email == email:
            same_pending = current.status == "pending" and (current.note or "") == (note or "")
            if same_pending or current.status == "approved":  # nothing new to decide; keep an approval intact
                return current, [], True
        request, replaced = ctx.store.submit_access_request(slack_user_id, email, note)
        if replaced and replaced.status == "pending":
            await self._close_admin_messages(replaced, "replaced by a newer request from the same person.")
        if replaced and replaced.status == "approved":
            await self._delete_invitation(replaced)  # e.g. the first email had a typo
            await self._close_admin_messages(replaced, "replaced by a newer request; the earlier approval was withdrawn.")

        # fresh, not cached: whether the email is already someone's is what the admin decides on
        member = await self.member_with_email(email, fresh=True)
        text = f"<@{slack_user_id}> asks for access to Plane as {email}"
        notified: list[str] = []
        messages: list[tuple[str, str]] = []
        for admin_id in await self.admins():
            sent = await self._dm(admin_id, text, blocks.access_request_message(request, member))
            if sent:
                notified.append(admin_id)
                messages.append(sent)
        ctx.store.note_access_request(request, admin_msgs=messages)
        log.info("access request %s from %s: %d admin(s) notified", request.request_id, slack_user_id, len(notified))
        return request, notified, False

    # ---- admin decisions (the caller has already claimed the request) ---
    async def approve(self, request: AccessRequest) -> str:
        """Carry out an approval the caller won with move_access_request(..,
        'approved'). Returns a line for the admin. On a Plane failure the
        request goes back to pending and the error is raised."""
        ctx = self.ctx
        try:
            member = await self.member_with_email(request.email, fresh=True)
            if member is None:
                try:
                    invitation = await ctx.plane.create_invitation(
                        request.email, request.role or ROLE_MEMBER, max_wait=PLANE_WAIT
                    )
                    ctx.store.note_access_request(request, invitation_id=str(invitation["id"]))
                except PlaneError as exc:
                    if not (exc.status == 400 and "already invited" in exc.detail.lower()):
                        raise
                    # someone invited this email in Plane already; that invitation is not ours to delete later
        except (PlaneError, httpx.HTTPError) as exc:
            ctx.store.move_access_request(request, "pending")
            if isinstance(exc, PlaneForbidden):
                raise UserFacingError(
                    "Plane refused to create the invitation. The bridge's bot account must be a workspace admin "
                    "in Plane to invite people."
                ) from exc
            raise

        who = f"<@{request.decided_by}>"
        if member is not None:
            await self._close_admin_messages(request, f"approved by {who}; the email belongs to an existing member.")
            await self.activate(request, member)
            return f"<@{request.slack_user_id}> is now connected to Plane member {user_name(member)}."
        await self._close_admin_messages(request, f"approved by {who}; waiting for their first sign-in.")
        await self._dm(
            request.slack_user_id,
            f"Your access request for {request.email} was approved.",
            blocks.access_approved_message(request, ctx.settings.plane_base_url, ctx.settings.access_poll_seconds),
        )
        return f"Invited {request.email} to Plane. <@{request.slack_user_id}> was told how to sign in."

    async def deny(self, request: AccessRequest) -> None:
        who = f"<@{request.decided_by}>"
        await self._close_admin_messages(request, f"denied by {who}.")
        await self._dm(
            request.slack_user_id,
            f"Your access request for {request.email} was denied by {who}. "
            "You can send a new request from this app's Home tab.",
        )

    async def _delete_invitation(self, request: AccessRequest) -> None:
        if not request.invitation_id:
            return
        try:
            await self.ctx.plane.delete_invitation(request.invitation_id, max_wait=PLANE_WAIT)
        except PlaneNotFound:
            pass  # accepted or deleted in Plane in the meantime
        except PlaneError as exc:
            log.warning("could not delete Plane invitation for request %s: %s", request.request_id, exc)

    async def revoke(self, request: AccessRequest) -> None:
        """Withdraw an approval the caller moved to 'revoked': delete the
        invitation and tell the requester. Never removes a Plane member."""
        await self._delete_invitation(request)
        await self._dm(
            request.slack_user_id,
            f"Your approved access to Plane ({request.email}) was withdrawn by <@{request.decided_by}> before you "
            "joined. You can send a new request from this app's Home tab.",
        )

    # ---- deferred activation -------------------------------------------
    async def activate(self, request: AccessRequest, member: dict) -> bool:
        """The approved email is now an active workspace member: add the chosen
        projects, map the Slack user, tell them. Safe to run twice; only one
        caller gets True (and sends the message)."""
        ctx = self.ctx
        member_id = str(member["id"])
        project_role = ROLE_MEMBER if int(member.get("role") or 0) >= ROLE_MEMBER else ROLE_GUEST
        added: list[str] = []
        failed: list[str] = []
        for project_id in request.project_ids:
            project = await ctx.plane.project(project_id, max_wait=PLANE_WAIT)
            if project is None:
                failed.append("a project the bridge can no longer see")
                continue
            ctx.plane.cache.invalidate(f"members:{project_id}")
            current = await ctx.plane.project_members(project_id, max_wait=PLANE_WAIT)
            if any(str(m["id"]) == member_id for m in current):
                added.append(project["name"])
                continue
            try:
                await ctx.plane.add_project_member(project_id, member_id, project_role, max_wait=PLANE_WAIT)
                added.append(project["name"])
            except PlaneRateLimited:
                raise  # stay 'approved'; the next check tries again
            except PlaneError as exc:
                log.warning("could not add %s to project %s: %s", member_id, project_id, exc)
                failed.append(project["name"])

        existing = ctx.store.get_manual_mapping(request.slack_user_id)
        if existing is None or existing.created_by == "bootstrap" or existing.created_by.startswith("access:"):
            ctx.store.set_manual_mapping(
                request.slack_user_id, member_id, created_by=f"access:{request.decided_by or 'unknown'}"
            )
        else:  # an admin mapped this Slack user by hand in the meantime: that explicit choice stands
            log.info("access request %s: keeping the manual mapping set by %s", request.request_id, existing.created_by)
        if not ctx.store.move_access_request(request, "active", plane_user_id=member_id):
            return False
        await ctx.identity.resolve(request.slack_user_id)
        log.info("access request %s active: %s -> Plane member %s", request.request_id, request.slack_user_id, member_id)
        await self._dm(
            request.slack_user_id,
            f"You are connected to Plane as {user_name(member)}.",
            blocks.access_active_message(member, added, failed),
        )
        return True

    async def check_waiting(self, only: str | None = None, *, force: bool = False) -> int:
        """Activate approved requests whose email has become a workspace
        member. Costs one Plane request (a fresh member list) when anything is
        waiting; throttled per caller unless `force`. Returns activations."""
        ctx = self.ctx
        waiting = [r for r in ctx.store.list_access_requests("approved") if only in (None, r.slack_user_id)]
        if not waiting:
            return 0
        key = only or "*"
        now = time.monotonic()
        if not force and now - self._checked_at.get(key, -1e9) < ON_DEMAND_EVERY:
            return 0
        self._checked_at[key] = now
        people = await ctx.identity.mappable_members(await ctx.bot_plane_id(), fresh=True, max_wait=PLANE_WAIT)
        by_email = {(m.get("email") or "").lower(): m for m in people}
        activated = 0
        for request in waiting:
            member = by_email.get(request.email)
            if member is not None and await self.activate(request, member):
                activated += 1
        return activated

    async def poll_loop(self, interval: float) -> None:
        """Background: look for newly joined members every `interval` seconds
        while a recently approved request is waiting."""
        while True:
            await asyncio.sleep(interval)
            try:
                cutoff = time.time() - POLL_RECENT_DAYS * 86400
                if any(r.updated_at >= cutoff for r in self.ctx.store.list_access_requests("approved")):
                    await self.check_waiting(force=True)
            except Exception:
                log.exception("access-request check failed")
