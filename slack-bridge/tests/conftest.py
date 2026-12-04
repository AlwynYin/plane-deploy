"""Fixtures: the real FastAPI app wired to an in-memory Plane and a stub Slack
client. Nothing here opens a socket."""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import time

import httpx
import pytest
import pytest_asyncio
from cryptography.fernet import Fernet
from slack_sdk.errors import SlackApiError
from slack_sdk.web.async_client import AsyncWebClient

from bridge.config import load_settings
from bridge.main import create_app

from . import blockkit, slack_sim
from .fake_plane import SLUG, FakePlane

SIGNING_SECRET = "test-signing-secret"
WEBHOOK_SECRET = "plane_wh_test"
BOT_USER = "U0BRIDGE"
BOT_ID = "B0BRIDGE"


class _Resp(dict):
    """Enough of AsyncSlackResponse for Bolt and the bridge."""

    headers: dict = {}

    @property
    def data(self):
        return self


class StubSlack(AsyncWebClient):
    """Records Web API calls instead of sending them."""

    def __init__(self):
        super().__init__(token="xoxb-test")
        self.calls: list[tuple[str, dict]] = []
        self.users: dict[str, dict] = {}
        self.errors: dict[str, str] = {}  # method -> error to raise
        self.violations: list[str] = []  # Block Kit rule violations in what the bridge sent
        self.channel_names: dict[str, str] = {}
        self.private_channels: set[str] = set()
        self._ts = 1_700_000_000.0

    def add_user(self, user_id: str, name: str, email: str | None, is_bot: bool = False) -> None:
        self.users[user_id] = {
            "id": user_id, "name": name.lower(), "real_name": name, "is_bot": is_bot,
            "profile": {"display_name": name, "real_name": name, "email": email},
        }

    def of(self, method: str) -> list[dict]:
        return [args for m, args in self.calls if m == method]

    async def api_call(self, api_method, *, http_verb="POST", files=None, data=None, params=None, json=None,
                       headers=None, auth=None):
        args = {**(params or {}), **(data or {}), **(json or {})}
        self.calls.append((api_method, args))
        self.violations += blockkit.call_problems(api_method, args)  # every view/message is linted
        if api_method in self.errors:
            raise SlackApiError(api_method, _Resp(ok=False, error=self.errors[api_method]))
        if api_method == "auth.test":
            return _Resp(ok=True, user_id=BOT_USER, bot_id=BOT_ID, team_id="T_TEST", user="plane")
        if api_method == "users.info":
            user = self.users.get(args.get("user"))
            if user is None:
                raise SlackApiError("users.info", _Resp(ok=False, error="user_not_found"))
            return _Resp(ok=True, user=user)
        if api_method in ("chat.postMessage", "chat.postEphemeral"):
            self._ts += 1
            return _Resp(ok=True, ts=f"{self._ts:.6f}", channel=args.get("channel"))
        if api_method == "conversations.info":
            channel = args.get("channel")
            return _Resp(ok=True, channel={"id": channel, "name": self.channel_names.get(channel, channel.lower()),
                                           "is_private": channel in self.private_channels})
        if api_method == "chat.getPermalink":
            ts = str(args.get("message_ts") or "").replace(".", "")
            return _Resp(ok=True, permalink=f"https://acme.slack.com/archives/{args.get('channel')}/p{ts}")
        if api_method.startswith("views."):
            return _Resp(ok=True, view={"id": "V_STUB", "hash": "h"})
        return _Resp(ok=True)


class Harness:
    def __init__(self, app, http, slack, plane, settings):
        self.app, self.http, self.slack, self.plane, self.settings = app, http, slack, plane, settings
        self.ctx = app.state.ctx
        self.store = self.ctx.store
        self.processor = app.state.processor

    async def post_slack(self, headers: dict, body: str) -> httpx.Response:
        return await self.http.post("/slack/events", content=body, headers=headers)

    async def event(self, event: dict, **kw) -> httpx.Response:
        return await self.post_slack(*slack_sim.event_request(SIGNING_SECRET, event, **kw))

    async def interact(self, payload: dict) -> httpx.Response:
        return await self.post_slack(*slack_sim.interaction_request(SIGNING_SECRET, payload))

    async def command(self, text: str, user_id: str, channel_id: str = "C1") -> httpx.Response:
        return await self.post_slack(
            *slack_sim.command_request(SIGNING_SECRET, command="/plane", text=text, user_id=user_id, channel_id=channel_id)
        )

    async def webhook(self, payload: dict, *, delivery: str | None = None, signature: str | None = None) -> httpx.Response:
        raw = json.dumps(payload).encode()
        sig = signature or hmac.new(WEBHOOK_SECRET.encode(), raw, hashlib.sha256).hexdigest()
        headers = {"Content-Type": "application/json", "X-Plane-Signature": sig, "X-Plane-Event": payload["event"]}
        if delivery:
            headers["X-Plane-Delivery"] = delivery
        return await self.http.post("/plane/webhook", content=raw, headers=headers)

    async def settle(self, rounds: int = 60) -> None:
        """Let acked-then-continued listeners and the webhook worker finish."""
        for _ in range(rounds):
            await asyncio.sleep(0.01)
            pending = [
                t for t in asyncio.all_tasks()
                if t is not asyncio.current_task() and not t.done()
                and t.get_name() not in ("plane-webhooks", "housekeeping", "access-poll", "pockymoe-feed", "github-webhooks",
                                    "triage-links", "scheduler", "query-index", "query-reconcile")
            ]
            if not pending and self.processor.queue.empty() and getattr(self.processor.queue, "_unfinished_tasks", 0) == 0:
                await asyncio.sleep(0.01)
                return
        raise AssertionError("background work did not settle")


@pytest.fixture
def plane() -> FakePlane:
    return FakePlane()


@pytest.fixture
def slack(plane) -> StubSlack:
    s = StubSlack()
    s.add_user("U0ADMIN", "Ada Admin", "admin@example.com")
    s.add_user("U0ALICE", "Alice Able", "alice@example.com")
    s.add_user("U0BOB", "Bob Baker", "bob@example.com")
    s.add_user("U0GUEST", "Gus Guest", "gus@elsewhere.example")
    s.add_user("U0CAROL", "Carol Chen", "carol@work.example")  # Plane knows her by another email
    return s


@pytest.fixture
def settings(tmp_path):
    return load_settings(
        {
            "PLANE_BASE_URL": "https://plane.example.com",
            "PLANE_API_URL": "http://plane.test",
            "PLANE_WORKSPACE_SLUG": SLUG,
            "PLANE_API_KEY": "bot-key",
            "PLANE_WEBHOOK_SECRET": WEBHOOK_SECRET,
            "SLACK_BOT_TOKEN": "xoxb-test",
            "SLACK_SIGNING_SECRET": SIGNING_SECRET,
            "ENCRYPTION_KEY": Fernet.generate_key().decode(),
            "DATA_DIR": str(tmp_path),
            "RECONCILE_INTERVAL_SECONDS": "0",
            "ACCESS_POLL_SECONDS": "0",
        }
    )


@pytest_asyncio.fixture
async def h(settings, slack, plane):
    app = create_app(settings, slack_client=slack, plane_http=plane.client())
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://bridge.test") as http:
            yield Harness(app, http, slack, plane, settings)
    assert slack.violations == [], "the bridge sent Slack something that breaks Block Kit limits"
