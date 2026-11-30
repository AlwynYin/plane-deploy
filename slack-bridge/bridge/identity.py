"""Who is this Slack user in Plane?

In order of precedence:
  1. a personal Plane API token the user connected (also used for their writes),
  2. a manual mapping set by a Plane workspace admin (or BOOTSTRAP_USER_MAP),
  3. the email of an access request an admin approved, once a member has it
     (bridge.access then turns it into a manual mapping),
  4. email: Slack users.info email == Plane member email.
A mapping to someone who is no longer an active workspace member is ignored.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass

from slack_sdk.errors import SlackApiError
from slack_sdk.web.async_client import AsyncWebClient

from .mrkdwn import SlackMentions, slack_mention_ids
from .plane_client import PlaneClient, PlaneForbidden, TTLCache, user_name
from .storage import Storage

log = logging.getLogger("bridge.identity")

ROLE_ADMIN = 20
ROLE_MEMBER = 15


@dataclass
class Identity:
    slack_user_id: str
    slack_name: str
    email: str | None
    plane_user: dict | None  # workspace member dict incl. role
    matched_by: str | None  # 'token' | 'manual' | 'approved' | 'email' | None
    token: str | None  # decrypted personal token, if connected

    @property
    def plane_user_id(self) -> str | None:
        return str(self.plane_user["id"]) if self.plane_user else None

    @property
    def is_admin(self) -> bool:
        return bool(self.plane_user) and int(self.plane_user.get("role") or 0) == ROLE_ADMIN

    @property
    def attribution(self) -> str:
        """First line of anything the bot writes on this user's behalf."""
        return f"From Slack — {self.slack_name}"


class IdentityService:
    def __init__(self, slack: AsyncWebClient, plane: PlaneClient, store: Storage, profile_ttl: float = 600.0):
        self._slack = slack
        self._plane = plane
        self._store = store
        self._profiles = TTLCache(profile_ttl)

    async def slack_profile(self, slack_user_id: str) -> dict:
        """{name, email, is_bot} from users.info, cached."""
        hit = self._profiles.get(slack_user_id)
        if hit is not None:
            return hit
        profile = {"name": slack_user_id, "email": None, "is_bot": False}
        try:
            resp = await self._slack.users_info(user=slack_user_id)
            user = resp.get("user") or {}
            p = user.get("profile") or {}
            profile = {
                "name": p.get("display_name") or p.get("real_name") or user.get("real_name") or user.get("name") or slack_user_id,
                "email": (p.get("email") or "").strip().lower() or None,
                "is_bot": bool(user.get("is_bot")),
            }
        except SlackApiError as exc:
            log.warning("users.info failed for %s: %s", slack_user_id, exc.response.get("error"))
            return profile  # not cached: retry next time
        self._profiles.set(slack_user_id, profile)
        return profile

    def _match(self, slack_user_id: str, email: str | None, members: list[dict]) -> tuple[dict | None, str | None, str | None]:
        """(plane member, matched_by, usable personal token) for a Slack user,
        given the active workspace members. No I/O beyond the local DB."""
        row = self._store.get_user(slack_user_id)
        token = self._store.get_token(slack_user_id)
        if token and row and row.token_plane_user_id:
            member = next((m for m in members if str(m["id"]) == row.token_plane_user_id), None)
            if member:
                return member, "token", token
        # (a token whose owner left the workspace is not used for writes)
        manual = self._store.get_manual_mapping(slack_user_id)
        if manual:
            member = next(
                (m for m in members if str(m["id"]) == manual.plane_user_id and not m.get("is_bot")), None
            )
            if member:
                return member, "manual", None
            # stale: the mapped member is no longer active; fall through
        request = self._store.get_access_request(slack_user_id)
        if request and request.status == "approved":  # approved, and the person has now joined Plane
            member = next(
                (m for m in members if (m.get("email") or "").lower() == request.email and not m.get("is_bot")), None
            )
            if member:
                return member, "approved", None
        if email:
            member = next((m for m in members if (m.get("email") or "").lower() == email and not m.get("is_bot")), None)
            if member:
                return member, "email", None
        return None, None, None

    async def resolve(self, slack_user_id: str, *, max_wait: float = 2.0) -> Identity:
        profile = await self.slack_profile(slack_user_id)
        members = await self._plane.workspace_members(max_wait=max_wait)
        plane_user, matched_by, token = self._match(slack_user_id, profile["email"], members)

        row = self._store.get_user(slack_user_id)
        plane_id = str(plane_user["id"]) if plane_user else None
        if (row.plane_user_id if row else None) != plane_id:
            self._store.set_plane_user(slack_user_id, plane_id)
        return Identity(
            slack_user_id=slack_user_id,
            slack_name=profile["name"],
            email=profile["email"],
            plane_user=plane_user,
            matched_by=matched_by,
            token=token,
        )

    async def connect(self, slack_user_id: str, token: str) -> dict:
        """Validate a personal token with GET /users/me/ and store it encrypted.
        Returns the Plane user. Raises ValueError with a user-facing message."""
        try:
            me = await self._plane.me(token=token)
        except PlaneForbidden:
            raise ValueError("Plane rejected this token. Check that you copied the whole token.")
        members = await self._plane.workspace_members()
        if not any(str(m["id"]) == str(me["id"]) for m in members):
            raise ValueError(
                f"This token belongs to {me.get('email') or 'a user'} who is not an active member of the "
                f"“{self._plane.slug}” workspace."
            )
        self._store.set_token(slack_user_id, token, str(me["id"]))
        return me

    def disconnect(self, slack_user_id: str) -> None:
        self._store.clear_token(slack_user_id)

    async def can_write(self, identity: Identity, project_id: str, *, max_wait: float = 2.0) -> bool:
        """May this Slack user change things in the project? With a personal
        token Plane itself decides. Without one the bot writes on the user's
        behalf, so the user must be a non-guest member of the project."""
        if identity.plane_user is None:
            return False
        if identity.token:
            return True
        members = await self._plane.project_members(project_id, max_wait=max_wait)
        return any(
            str(m["id"]) == identity.plane_user_id and int(m.get("role") or 0) >= ROLE_MEMBER for m in members
        )

    async def plane_user_name(self, plane_user_id: str) -> str:
        try:
            for m in await self._plane.workspace_members(max_wait=30.0):
                if str(m["id"]) == str(plane_user_id):
                    return user_name(m)
        except Exception:  # names are cosmetic; never fail a notification over them
            log.debug("workspace member lookup failed", exc_info=True)
        return "someone"

    async def mention_text(self, plane_user_id: str) -> str:
        """Slack text for a Plane @mention: a real Slack mention when the user
        is known to the bridge, else their name."""
        slack_ids = self._store.slack_users_for_plane_user(plane_user_id)
        if slack_ids:
            return f"<@{slack_ids[0]}>"
        return "@" + await self.plane_user_name(plane_user_id)

    async def slack_mentions(self, text: str) -> SlackMentions:
        """Names (and Plane ids, resolved like resolve() does: token, manual
        mapping, email) for <@U…> in a message."""
        out: SlackMentions = {}
        ids = slack_mention_ids(text)[:10]
        if not ids:
            return out
        try:
            members = await self._plane.workspace_members(max_wait=30.0)
        except Exception:
            members = []
        for uid in ids:
            profile = await self.slack_profile(uid)
            member, _, _ = self._match(uid, profile["email"], members)
            out[uid] = (profile["name"], str(member["id"]) if member else None)
        return out

    # ---- manual mappings (admin-managed) -------------------------------
    async def mappable_members(
        self, bot_plane_id: str | None, *, fresh: bool = False, max_wait: float = 2.0
    ) -> list[dict]:
        """Active workspace members a Slack user may be mapped to: people only,
        without the bridge's own bot account. Sorted by name."""
        members = await self._plane.workspace_members(fresh=fresh, max_wait=max_wait)
        people = [m for m in members if not m.get("is_bot") and str(m["id"]) != str(bot_plane_id)]
        return sorted(people, key=lambda m: (user_name(m).lower(), (m.get("email") or "").lower()))

    async def apply_bootstrap(
        self, pairs: tuple[tuple[str, str], ...], bot_plane_id: str | None
    ) -> list[tuple[str, str, str]]:
        """Apply BOOTSTRAP_USER_MAP. Returns (slack_user_id, email, outcome) per
        pair; outcome is 'applied' or 'skipped: <why>'. Never overwrites a
        mapping that already exists."""
        if not pairs:
            return []
        by_email = {(m.get("email") or "").lower(): m for m in await self.mappable_members(bot_plane_id)}
        results = []
        for slack_user_id, email in pairs:
            if self._store.get_manual_mapping(slack_user_id):
                outcome = "skipped: this Slack user already has a manual mapping"
            elif email not in by_email:
                outcome = "skipped: no active Plane workspace member has this email"
            else:
                self._store.set_manual_mapping(slack_user_id, str(by_email[email]["id"]), created_by="bootstrap")
                outcome = "applied"
            results.append((slack_user_id, email, outcome))
        return results
