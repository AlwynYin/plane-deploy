"""FastAPI app: /slack/events (Bolt), /plane/webhook, /healthz; optional /pockymoe/feed, /github/webhook and /mcp."""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
from contextlib import asynccontextmanager

import httpx
from fastapi import FastAPI, Request, Response
from fastapi.responses import JSONResponse
from slack_bolt.adapter.fastapi.async_handler import AsyncSlackRequestHandler
from slack_bolt.async_app import AsyncApp
from slack_bolt.authorization import AuthorizeResult
from slack_sdk.http_retry.builtin_async_handlers import AsyncRateLimitErrorRetryHandler
from slack_sdk.web.async_client import AsyncWebClient

from .config import Settings, load_settings
from .feed import build as build_feed
from .github import build as build_github
from .mcp_server import McpServer
from .query import QueryService
from .query_index import QueryIndex
from .plane_client import PlaneClient, PlaneError
from .service import Bridge, verify_plane_signature
from .slack_handlers import register
from .storage import Storage
from .schedule import Scheduler
from .triage import TriageService
from .webhook_handlers import WebhookProcessor

log = logging.getLogger("bridge")
BOOTSTRAP_ATTEMPTS = 5
BOOTSTRAP_RETRY_SECONDS = 30.0


def _drop_unused_token_notice(record: logging.LogRecord) -> bool:
    return "`token` will be unused" not in record.getMessage()


def create_app(
    settings: Settings | None = None,
    *,
    slack_client: AsyncWebClient | None = None,
    plane_http: httpx.AsyncClient | None = None,
) -> FastAPI:
    """Build the service. `slack_client` / `plane_http` are injection points for tests."""
    settings = settings or load_settings()
    store = Storage(settings.db_path, settings.encryption_key)
    plane = PlaneClient(
        api_url=settings.plane_api_url,
        base_url=settings.plane_base_url,
        workspace_slug=settings.plane_workspace_slug,
        api_key=settings.plane_api_key,
        cache_ttl=settings.cache_ttl,
        http=plane_http,
    )
    if slack_client is None:
        kwargs = {}
        if settings.slack_api_url:
            kwargs["base_url"] = settings.slack_api_url.rstrip("/") + "/"
        slack_client = AsyncWebClient(token=settings.slack_bot_token, **kwargs)
        # Slack's own rate limits (HTTP 429): wait Retry-After and retry, at most twice.
        slack_client.retry_handlers.append(AsyncRateLimitErrorRetryHandler(max_retry_count=2))
    ctx = Bridge(settings, store, plane, slack_client)

    async def authorize(enterprise_id, team_id):
        # Single workspace: the bot token comes from the environment. The bot's
        # own ids (auth.test, cached) let Bolt and our handlers drop self-events.
        await ctx.ensure_bot_identity()
        if ctx.team_id and team_id and team_id != ctx.team_id:
            log.warning("ignoring request from unexpected Slack team %s", team_id)
            return None
        return AuthorizeResult(
            enterprise_id=enterprise_id,
            team_id=team_id,
            bot_token=settings.slack_bot_token,
            bot_id=ctx.bot_id,
            bot_user_id=ctx.bot_user_id,
        )

    # Bolt only verifies signatures, routes and acks; handlers call Slack through ctx.slack.
    # Bolt also picks SLACK_BOT_TOKEN up from the environment and warns that it
    # will not use it next to `authorize`; that is intended, so the notice is dropped.
    logging.getLogger("slack_bolt.AsyncApp").addFilter(_drop_unused_token_notice)
    bolt = AsyncApp(
        signing_secret=settings.slack_signing_secret,
        authorize=authorize,
        client=AsyncWebClient(base_url=slack_client.base_url),
    )
    register(bolt, ctx)
    slack_handler = AsyncSlackRequestHandler(bolt)
    processor = WebhookProcessor(ctx)
    # Pockymoe event feed: built (tables, worker, Plane write hook) only when its token is set.
    feed = build_feed(ctx, settings.pockymoe_feed_token) if settings.pockymoe_feed_token else None
    # GitHub pull requests -> work items: built (tables, worker) only when its secret is set.
    github = build_github(ctx) if settings.github_enabled else None
    ctx.github = github
    ctx.feed = feed
    # Slack bug triage: always built (admins can turn channels on from Home); inert without channels.
    ctx.triage = TriageService(ctx, mirror=processor.mirror_comment)
    scheduler = Scheduler(ctx)  # digests and stale reminders; both off until configured
    # Work item queries (index, /mcp, /plane list): built only with QUERY_MCP=on.
    index = query = mcp = None
    if settings.query_mcp:
        index = QueryIndex(
            ctx,
            reconcile_seconds=settings.query_reconcile_seconds,
            reconcile_max_requests=settings.query_reconcile_max_requests,
            refresh_seconds=settings.query_refresh_seconds,
            budget_per_minute=settings.query_budget_per_minute,
        )
        query = QueryService(
            ctx, index, rate_per_minute=settings.query_rate_per_minute,
            comments_per_minute=settings.query_comments_per_minute,
            comments_total_per_minute=settings.query_comments_total_per_minute,
        )
        mcp = McpServer(query)
    ctx.query = query

    async def apply_bootstrap_user_map() -> None:
        """BOOTSTRAP_USER_MAP -> manual mappings. Runs beside start-up so an
        unreachable Plane delays the mappings, not the service."""
        for attempt in range(1, BOOTSTRAP_ATTEMPTS + 1):
            try:
                results = await ctx.identity.apply_bootstrap(settings.bootstrap_user_map, await ctx.bot_plane_id())
            except (PlaneError, httpx.HTTPError) as exc:
                log.warning(
                    "BOOTSTRAP_USER_MAP: Plane not reachable (%s), attempt %d of %d",
                    type(exc).__name__, attempt, BOOTSTRAP_ATTEMPTS,
                )
                await asyncio.sleep(BOOTSTRAP_RETRY_SECONDS)
                continue
            for slack_user_id, email, outcome in results:
                log.info("BOOTSTRAP_USER_MAP %s=%s: %s", slack_user_id, email, outcome)
            return
        log.error("BOOTSTRAP_USER_MAP was not applied: Plane stayed unreachable")

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        tasks = [
            asyncio.create_task(processor.run(), name="plane-webhooks"),
            asyncio.create_task(processor.housekeeping(settings.reconcile_interval), name="housekeeping"),
        ]
        if settings.bootstrap_user_map:
            tasks.append(asyncio.create_task(apply_bootstrap_user_map(), name="bootstrap-user-map"))
        if settings.access_poll_seconds > 0:
            tasks.append(asyncio.create_task(ctx.access.poll_loop(settings.access_poll_seconds), name="access-poll"))
        if feed is not None:
            tasks.append(asyncio.create_task(feed.producer.run(), name="pockymoe-feed"))
        if github is not None:
            tasks.append(asyncio.create_task(github.run(), name="github-webhooks"))
        tasks.append(asyncio.create_task(scheduler.run(), name="scheduler"))
        if index is not None:
            tasks.append(asyncio.create_task(index.run(), name="query-index"))
            tasks.append(asyncio.create_task(index.run_reconcile(), name="query-reconcile"))
        tasks.append(asyncio.create_task(ctx.triage.run(settings.triage_link_check_seconds), name="triage-links"))
        log.info(
            "plane-slack-bridge up: workspace=%s plane_api=%s", settings.plane_workspace_slug, settings.plane_api_url
        )
        try:
            yield
        finally:
            if feed is not None:
                feed.hub.close()
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            await plane.aclose()
            store.close()

    api = FastAPI(title="plane-slack-bridge", lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
    api.state.ctx = ctx
    api.state.processor = processor
    api.state.bolt = bolt
    api.state.feed = feed
    api.state.github = github
    api.state.scheduler = scheduler
    api.state.query_index = index
    api.state.mcp = mcp

    @api.get("/healthz")
    async def healthz() -> dict:
        return {"ok": True}

    @api.post("/slack/events")
    async def slack_events(request: Request) -> Response:
        # Events, interactivity, slash commands and option loads all land here;
        # Bolt verifies the Slack signature before anything else runs.
        return await slack_handler.handle(request)

    @api.post("/plane/webhook")
    async def plane_webhook(request: Request) -> Response:
        raw = await request.body()
        if not verify_plane_signature(settings.plane_webhook_secret, raw, request.headers.get("X-Plane-Signature")):
            return JSONResponse({"error": "invalid signature"}, status_code=401)
        try:
            payload = json.loads(raw)
        except ValueError:
            return JSONResponse({"error": "invalid JSON"}, status_code=400)
        if not isinstance(payload, dict):
            return JSONResponse({"error": "invalid payload"}, status_code=400)
        if payload.get("workspace_slug") not in (None, settings.plane_workspace_slug):
            return JSONResponse({"ok": True, "ignored": "other workspace"})
        delivery = request.headers.get("X-Plane-Delivery") or "sha256:" + hashlib.sha256(raw).hexdigest()
        if not store.mark_seen("plane", delivery):
            return JSONResponse({"ok": True, "duplicate": True})
        if feed is not None:
            feed.producer.accept(payload, delivery)  # durable before the 200; never raises
        if index is not None:
            index.accept(payload)  # local SQLite only; never raises
        processor.accept(payload)  # ack now; the worker handles deliveries in order
        return JSONResponse({"ok": True})

    not_found = {"detail": "Not Found"}  # what any unknown path answers

    @api.post("/github/webhook")
    async def github_webhook(request: Request) -> Response:
        if github is None:
            return JSONResponse(not_found, status_code=404)
        raw = await request.body()
        if not github.verify(raw, request.headers.get("X-Hub-Signature-256")):
            return JSONResponse({"error": "invalid signature"}, status_code=401)
        event = request.headers.get("X-GitHub-Event") or ""
        if event == "ping":
            return JSONResponse({"ok": True, "pong": True})
        try:
            payload = json.loads(raw)
        except ValueError:
            return JSONResponse({"error": "invalid JSON"}, status_code=400)
        if not isinstance(payload, dict):
            return JSONResponse({"error": "invalid payload"}, status_code=400)
        if event != "pull_request":
            return JSONResponse({"ok": True, "ignored": "event"})
        if not github.repo_allowed(payload):
            return JSONResponse({"ok": True, "ignored": "repository"})
        delivery = request.headers.get("X-GitHub-Delivery") or "sha256:" + hashlib.sha256(raw).hexdigest()
        if not store.mark_seen("github", delivery):
            return JSONResponse({"ok": True, "duplicate": True})
        github.accept(event, payload)  # ack now; the worker handles deliveries in order
        return JSONResponse({"ok": True})

    @api.api_route("/mcp", methods=["GET", "POST", "DELETE"])
    async def mcp_endpoint(request: Request) -> Response:
        if mcp is None:
            return JSONResponse(not_found, status_code=404)
        return await mcp.handle(request)

    @api.get("/pockymoe/feed")
    async def pockymoe_feed(request: Request) -> Response:
        if feed is None:
            return JSONResponse(not_found, status_code=404)
        return await feed.feed(request)

    @api.get("/pockymoe/feed/latest")
    async def pockymoe_feed_latest(request: Request) -> Response:
        if feed is None:
            return JSONResponse(not_found, status_code=404)
        return await feed.latest(request)

    return api
