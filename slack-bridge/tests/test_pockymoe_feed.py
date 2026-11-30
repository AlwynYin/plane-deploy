"""GET /pockymoe/feed: the Pockymoe event feed (contract: FEED.md)."""
from __future__ import annotations

import asyncio
import dataclasses
import sqlite3
import time

import httpx
import pytest
import pytest_asyncio
from cryptography.fernet import Fernet
from starlette.requests import Request

from bridge import feed as feed_mod
from bridge import feed_store
from bridge.config import ConfigError, load_settings
from bridge.feed_store import FeedStore
from bridge.main import create_app
from bridge.plane_client import PlaneError
from bridge.storage import Storage

from .conftest import Harness
from .test_user_mappings import OLD_SCHEMA

TOKEN = "t" * 20 + "-feed-token-0123456789AB"  # 44 URL-safe characters
AUTH = {"Authorization": f"Bearer {TOKEN}"}
CH = "C0FEED"


@pytest.fixture
def feed_settings(settings):
    return dataclasses.replace(settings, pockymoe_feed_token=TOKEN)


@pytest_asyncio.fixture
async def f(feed_settings, slack, plane):
    app = create_app(feed_settings, slack_client=slack, plane_http=plane.client())
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://bridge.test") as http:
            harness = Harness(app, http, slack, plane, feed_settings)
            harness.feed = app.state.feed
            harness.feed.producer._sleep = _no_sleep
            yield harness


async def _no_sleep(_seconds):
    await asyncio.sleep(0)


async def drained(h, timeout: float = 5.0) -> None:
    deadline = time.monotonic() + timeout
    while h.feed.store.pending_count() and time.monotonic() < deadline:
        await asyncio.sleep(0.01)
    assert h.feed.store.pending_count() == 0, "feed worker did not drain"
    await asyncio.sleep(0.01)


async def get(h, after=0, wait=0, limit=50, headers=AUTH, **extra):
    params = {"after": after, "wait": wait, "limit": limit, **extra}
    return await h.http.get("/pockymoe/feed", params={k: v for k, v in params.items() if v is not None}, headers=headers)


def append(h, n: int = 1, prefix: str = "k") -> None:
    for _ in range(n):
        key = f"{prefix}-{time.monotonic_ns()}"
        new_id = h.feed.store.append(None, key, {"key": key, "type": "work_item.created", "workItem": {"id": key}})
        h.feed.hub.published(new_id)


# ---- disabled ---------------------------------------------------------------------------------
async def test_feed_is_off_without_its_token(h):
    for path in ("/pockymoe/feed?after=0", "/pockymoe/feed/latest?identifier=BRG-1"):
        resp = await h.http.get(path, headers=AUTH)
        assert resp.status_code == 404 and resp.json() == {"detail": "Not Found"}
        assert resp.json() == (await h.http.get("/no-such-route")).json()
    assert h.app.state.feed is None and h.ctx.plane.on_write is None
    assert "pockymoe-feed" not in {t.get_name() for t in asyncio.all_tasks()}
    issue = h.plane.add_issue("Untouched")
    assert (await h.webhook(h.plane.webhook("issue", "created", h.plane.expanded(issue)), delivery="off-1")).json() == {"ok": True}
    await h.settle()
    tables = {r[0] for r in h.store._db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    assert not {t for t in tables if t.startswith("feed_")}, "no feed tables without the feed"


def test_feed_token_validation(settings):
    base = {k.upper(): v for k, v in {
        "plane_base_url": "https://p.example.com", "plane_workspace_slug": "acme", "plane_api_key": "k",
        "plane_webhook_secret": "s", "slack_bot_token": "xoxb", "slack_signing_secret": "s",
        "encryption_key": Fernet.generate_key().decode(), "data_dir": "/tmp/x"}.items()}
    assert load_settings(base).pockymoe_feed_token is None
    assert load_settings({**base, "POCKYMOE_FEED_TOKEN": "  "}).pockymoe_feed_token is None
    assert load_settings({**base, "POCKYMOE_FEED_TOKEN": TOKEN}).pockymoe_feed_token == TOKEN
    for bad in ("short", "x" * 40 + " y", "a" * 31, "ü" * 40):
        with pytest.raises(ConfigError, match="POCKYMOE_FEED_TOKEN") as exc:
            load_settings({**base, "POCKYMOE_FEED_TOKEN": bad})
        assert bad not in str(exc.value)


# ---- auth ---------------------------------------------------------------------------------------
async def test_auth(f):
    for headers in ({}, {"Authorization": "Bearer wrong"}, {"Authorization": f"Basic {TOKEN}"},
                    {"Authorization": f"Bearer {TOKEN}x"}, {"Authorization": TOKEN}):
        resp = await get(f, headers=headers)
        assert resp.status_code == 401, headers
        assert resp.json()["error"] == "unauthorized" and resp.headers["WWW-Authenticate"] == "Bearer"
        assert TOKEN not in resp.text
    assert (await get(f)).status_code == 200
    assert (await get(f, headers={"Authorization": f"bearer  {TOKEN} "})).status_code == 200


async def test_failed_auth_is_rate_limited_per_client(f):
    attacker = {"Authorization": "Bearer nope", "X-Forwarded-For": "1.2.3.4, 10.0.0.9"}
    for _ in range(feed_mod.AUTH_FAILURES_PER_MINUTE):
        assert (await get(f, headers=attacker)).status_code == 401
    assert (await get(f, headers=attacker)).status_code == 429
    assert (await get(f, headers={**AUTH, "X-Forwarded-For": "1.2.3.4, 10.0.0.9"})).status_code == 429
    assert (await get(f, headers={**AUTH, "X-Forwarded-For": "1.2.3.4, 10.0.0.7"})).status_code == 200


def test_constant_time_comparison_is_used(monkeypatch):
    calls = []
    real = feed_mod.hmac.compare_digest
    monkeypatch.setattr(feed_mod.hmac, "compare_digest", lambda a, b: calls.append((a, b)) or real(a, b))
    service = feed_mod.FeedService(TOKEN, None, None, None)
    scope = {"type": "http", "method": "GET", "path": "/", "headers": [(b"authorization", b"Bearer x")], "query_string": b""}
    assert service._authorized(Request(scope)) is False
    assert calls == [(b"x", TOKEN.encode())]


# ---- parameters and cursor semantics ------------------------------------------------------------
async def test_parameters(f):
    assert (await f.http.get("/pockymoe/feed", headers=AUTH)).json()["error"] == "bad_request"
    for params in ({"after": "x"}, {"after": "1.5"}, {"after": "0", "wait": "soon"}, {"after": "0", "limit": "1e3"},
                   {"after": "-1"}):
        resp = await f.http.get("/pockymoe/feed", params=params, headers=AUTH)
        assert resp.status_code == 400 and resp.json()["error"] == "bad_request", params
    append(f, 120)
    page = (await get(f, limit=1000)).json()
    assert len(page["events"]) == 100 and page["more"] is True and page["cursor"] == 100
    t0 = time.monotonic()
    assert (await get(f, after=120, wait=-5)).json()["events"] == []  # negative wait clamps to 0
    assert time.monotonic() - t0 < 1


async def test_empty_log(f):
    resp = await get(f)
    assert resp.status_code == 200 and resp.headers["Cache-Control"] == "no-store"
    body = resp.json()
    assert body["events"] == [] and body["cursor"] == 0 and body["head"] == 0 and body["oldest"] == 1
    assert body["more"] is False and isinstance(body["epoch"], str) and body["epoch"]


async def test_pages_cursor_and_more(f):
    append(f, 5)
    body = (await get(f, after=0, limit=2)).json()
    assert [e["id"] for e in body["events"]] == [1, 2] and body["cursor"] == 2 and body["more"] is True
    assert (body["head"], body["oldest"]) == (5, 1)
    body = (await get(f, after=2, limit=50)).json()
    assert [e["id"] for e in body["events"]] == [3, 4, 5] and body["more"] is False
    body = (await get(f, after=5)).json()
    assert body["events"] == [] and body["cursor"] == 5
    assert all(set(e) >= {"id", "key", "type"} for e in (await get(f)).json()["events"])


async def test_out_of_range_cursors(f):
    append(f, 3)
    resp = await get(f, after=4)
    assert resp.status_code == 409 and resp.json()["error"] == "cursor_ahead"
    assert (resp.json()["oldest"], resp.json()["head"]) == (1, 3) and resp.json()["epoch"]
    f.feed.store._db.execute("DELETE FROM feed_events WHERE id < 3")  # as pruning would
    resp = await get(f, after=0)
    assert resp.status_code == 410 and resp.json()["error"] == "cursor_expired" and resp.json()["oldest"] == 3
    assert (await get(f, after=1)).status_code == 410
    assert [e["id"] for e in (await get(f, after=2)).json()["events"]] == [3]
    probe = (await get(f, after=0, limit=0)).json()  # limit=0: a probe, no range checks
    assert probe["events"] == [] and (probe["head"], probe["oldest"]) == (3, 3)
    assert (await get(f, after=99, limit=0)).status_code == 200


# ---- retention ------------------------------------------------------------------------------------
def test_retention_keeps_both_the_last_14_days_and_the_newest_n(tmp_path, monkeypatch):
    store = Storage(tmp_path / "b.db", Fernet.generate_key().decode())
    fs = FeedStore(store)
    monkeypatch.setattr(feed_store, "RETAIN_COUNT", 3)
    for i in range(8):
        fs.append(None, f"k{i}", {"type": "x", "workItem": {}})
    old = time.time() - feed_store.RETAIN_SECONDS - 60
    store._db.execute("UPDATE feed_events SET created_at = ? WHERE id <= 6", (old,))
    assert fs.prune() == 5  # ids 1..5: old AND outside the newest 3 (6 is old but among the newest 3)
    assert [e["id"] for e in fs.page(0, 50)[0]] == [6, 7, 8]
    assert fs.prune() == 0
    store._db.execute("UPDATE feed_events SET created_at = ?", (old,))
    assert fs.prune() == 0  # the newest RETAIN_COUNT always stay
    b = fs.bounds()
    assert (b.head, b.oldest) == (8, 6)
    store._db.execute("DELETE FROM feed_events")
    b = fs.bounds()
    assert (b.head, b.oldest) == (8, 9), "head survives an empty log (AUTOINCREMENT)"
    fs.append(None, "k-new", {"type": "x", "workItem": {}})
    assert fs.bounds().head == 9, "ids are never reused"


# ---- long-poll ---------------------------------------------------------------------------------------
async def test_long_poll_wakes_on_a_new_event(f):
    append(f)
    task = asyncio.create_task(get(f, after=1, wait=20))
    await asyncio.sleep(0.2)
    assert not task.done() and f.feed.hub.waiters == 1
    t0 = time.monotonic()
    append(f)
    resp = await asyncio.wait_for(task, 2)
    assert time.monotonic() - t0 < 1
    assert [e["id"] for e in resp.json()["events"]] == [2]
    assert f.feed.hub.waiters == 0


async def test_long_poll_times_out_with_an_empty_page(f):
    t0 = time.monotonic()
    body = (await get(f, after=0, wait=1)).json()
    assert 0.9 <= time.monotonic() - t0 < 3
    assert body["events"] == [] and body["cursor"] == 0
    append(f)
    t0 = time.monotonic()
    assert len((await get(f, after=0, wait=20)).json()["events"]) == 1  # already there: no wait
    assert time.monotonic() - t0 < 1


async def test_long_poll_does_not_hold_the_database(f):
    task = asyncio.create_task(get(f, after=0, wait=20))
    await asyncio.sleep(0.2)
    assert f.feed.hub.waiters == 1
    assert f.store._lock.acquire(blocking=False), "the storage lock is free while a request waits"
    f.store._lock.release()
    append(f)
    await asyncio.wait_for(task, 2)


async def test_concurrent_waiters_all_wake_and_are_bounded(f):
    f.feed.max_waiters = 3
    tasks = [asyncio.create_task(get(f, after=0, wait=20)) for _ in range(3)]
    await asyncio.sleep(0.2)
    assert f.feed.hub.waiters == 3
    busy = await get(f, after=0, wait=20)
    assert busy.status_code == 429 and busy.json()["error"] == "too_many_waiters" and busy.headers["Retry-After"]
    assert (await get(f, after=0, wait=0)).status_code == 200, "a non-waiting request is still served"
    append(f)
    results = await asyncio.wait_for(asyncio.gather(*tasks), 2)
    assert all([e["id"] for e in r.json()["events"]] == [1] for r in results)
    assert f.feed.hub.waiters == 0


async def test_client_disconnect_releases_the_waiter(f):
    gone = asyncio.Event()

    async def receive():
        await gone.wait()
        return {"type": "http.disconnect"}

    scope = {"type": "http", "method": "GET", "path": "/pockymoe/feed", "client": ("9.9.9.9", 1),
             "headers": [(b"authorization", f"Bearer {TOKEN}".encode())], "query_string": b"after=0&wait=30"}
    task = asyncio.create_task(f.feed.feed(Request(scope, receive)))
    await asyncio.sleep(0.1)
    assert f.feed.hub.waiters == 1
    gone.set()
    resp = await asyncio.wait_for(task, 2)
    assert resp.status_code == 499 and f.feed.hub.waiters == 0


async def test_shutdown_releases_waiters_at_once(f):
    task = asyncio.create_task(get(f, after=0, wait=30))
    await asyncio.sleep(0.1)
    f.feed.hub.close()
    resp = await asyncio.wait_for(task, 2)
    assert resp.status_code == 200 and resp.json()["events"] == []
    t0 = time.monotonic()
    assert (await get(f, after=0, wait=30)).json()["events"] == []  # closing: no new waits
    assert time.monotonic() - t0 < 1


def test_exit_signal_closes_the_hub(monkeypatch):
    import uvicorn

    from bridge.__main__ import Server

    hub = feed_mod.FeedHub(0)
    app = type("App", (), {"state": type("S", (), {"feed": type("F", (), {"hub": hub})()})()})()
    monkeypatch.setattr(uvicorn.Server, "handle_exit", lambda self, sig, frame: None)
    Server(uvicorn.Config(app=lambda *a: None), app).handle_exit(15, None)
    assert hub.closed


# ---- event production ---------------------------------------------------------------------------------
def _issue(h, **extra):
    return h.plane.add_issue("Crash on save", **extra)


async def events(h) -> list[dict]:
    await drained(h)
    return (await get(h, limit=100)).json()["events"]


async def test_work_item_created_is_enriched(f):
    p = f.plane
    tag = f'<mention-component entity_name="user_mention" entity_identifier="{p.uid("bob")}"></mention-component>'
    issue = _issue(f, priority="high", labels=[p.labels[0]["id"]], assignees=[p.uid("alice")],
                   description_html=f"<p>Steps:</p><ul><li>open</li><li>save &amp; {tag}</li></ul>",
                   created_by=p.uid("admin"), created_at="2026-11-29T22:08:39.120420Z")
    await f.webhook(p.webhook("issue", "created", p.expanded(issue)), delivery="d-created")
    [ev] = await events(f)
    wi = ev["workItem"]
    assert ev["key"] == "plane:d-created" and ev["type"] == "work_item.created" and ev["origin"] == "plane"
    assert ev["enrichment"] == "full" and ev["changes"] == [] and ev["comment"] is None
    assert ev["actor"] == {"id": p.uid("admin"), "name": "Ada Admin", "email": "admin@example.com"}
    assert wi["identifier"] == "BRG-1" and wi["sequenceId"] == 1
    assert wi["url"] == "https://plane.example.com/acme/browse/BRG-1/"
    assert wi["title"] == "Crash on save" and wi["priority"] == "high"
    assert wi["description"] == "Steps:\n- open\n- save & @Bob Baker" and wi["descriptionTruncated"] is False
    assert wi["state"] == {"id": p.states[0]["id"], "name": "Todo", "group": "unstarted"}
    assert wi["labels"] == [{"id": p.labels[0]["id"], "name": "bug"}]
    assert wi["assignees"] == [{"id": p.uid("alice"), "name": "Alice Able", "email": "alice@example.com"}]
    assert wi["project"] == {"id": p.project_id, "identifier": "BRG", "name": "Bridge Demo"}
    assert wi["createdBy"] == {"id": p.uid("admin"), "name": "Ada Admin", "email": "admin@example.com"}
    assert wi["createdAt"] == "2026-11-29T22:08:39Z" and ev["occurredAt"] == "2026-11-29T22:08:39Z"
    assert wi["isIntake"] is False


async def test_updates_one_change_per_delivery_with_display_values(f):
    p = f.plane
    issue = _issue(f)
    todo, started = p.states[0]["id"], p.states[1]["id"]
    bug = p.labels[0]["id"]
    cases = [
        ("state_id", todo, started, {"field": "state", "old": "Todo", "new": "In Progress"}),
        ("state", todo, started, {"field": "state", "old": "Todo", "new": "In Progress"}),
        ("label_ids", [], [bug], {"field": "labels", "old": None, "new": ["bug"], "added": ["bug"], "removed": []}),
        ("assignees", [p.uid("alice")], [p.uid("alice"), p.uid("bob")],
         {"field": "assignees", "old": ["Alice Able"], "new": ["Alice Able", "Bob Baker"], "added": ["Bob Baker"],
          "removed": [], "addedEmails": ["bob@example.com"], "removedEmails": []}),
        ("assignee_ids", [p.uid("bob")], [], {"field": "assignees", "old": ["Bob Baker"], "new": None, "added": [],
                                               "removed": ["Bob Baker"], "addedEmails": [], "removedEmails": ["bob@example.com"]}),
        ("priority", "low", "urgent", {"field": "priority", "old": "low", "new": "urgent"}),
        ("name", "Old", "New title", {"field": "title", "old": "Old", "new": "New title"}),
        ("description_html", "<p>a</p>", "<p>b</p>", {"field": "description", "old": None, "new": None}),
        ("target_date", None, "2026-12-24", {"field": "target_date", "old": None, "new": "2026-12-24"}),
        ("cycle_id", None, "11111111-2222-3333-4444-555555555555", {"field": "cycle", "old": None, "new": None}),
    ]
    for i, (field, old, new, _) in enumerate(cases):
        await f.webhook(p.webhook("issue", "updated", p.expanded(issue), field=field, old=old, new=new), delivery=f"u{i}")
    # silent fields and field-less updates are not events
    for i, field in enumerate(["sort_order", "description_json", None]):
        await f.webhook(p.webhook("issue", "updated", p.expanded(issue), field=field, old=1, new=2), delivery=f"s{i}")
    got = await events(f)
    assert [e["type"] for e in got] == ["work_item.updated"] * len(cases)
    for ev, (_, _, _, expected) in zip(got, cases):
        assert ev["changes"] == [expected]


async def test_comment_events(f):
    p = f.plane
    issue = _issue(f)
    await f.webhook(p.webhook("issue", "created", p.expanded(issue)), delivery="c0")
    comment = {"id": "ffffffff-0000-0000-0000-000000000001", "issue": issue["id"], "project": p.project_id,
               "comment_html": "<p>please <b>look</b></p>", "external_source": None, "external_id": None,
               "actor": p.uid("alice"), "created_at": "2026-11-29T22:10:00.5Z"}
    await f.webhook(p.webhook("issue_comment", "created", comment, actor="alice"), delivery="c1")
    await f.webhook(p.webhook("issue_comment", "updated", {**comment, "comment_html": "<p>edited</p>"}, actor="alice",
                              field="comment_html", old="<p>please</p>", new="<p>edited</p>"), delivery="c2")
    await f.webhook(p.webhook("issue_comment", "updated", comment, actor="alice", field="access", old="X", new="Y"),
                    delivery="c3")  # not a text change: no event
    got = await events(f)
    assert [e["type"] for e in got] == ["work_item.created", "comment.created", "comment.updated"]
    c = got[1]
    assert c["comment"] == {"id": comment["id"], "text": "please look", "textTruncated": False,
                            "author": {"id": p.uid("alice"), "name": "Alice Able", "email": "alice@example.com"},
                            "createdAt": "2026-11-29T22:10:00Z", "viaSlack": False}
    assert c["workItem"]["identifier"] == "BRG-1" and c["workItem"]["createdBy"]["email"] == "admin@example.com"
    assert c["origin"] == "plane" and got[2]["comment"]["text"] == "edited"


async def test_events_caused_by_the_bridge_are_marked(f):
    p = f.plane
    issue = _issue(f)
    bot_comment = {"id": "ffffffff-0000-0000-0000-000000000002", "issue": issue["id"], "project": p.project_id,
                   "comment_html": "<p><strong>From Slack — Carol Chen</strong></p><p>from a thread</p>",
                   "external_source": "slack", "external_id": "C1:1700000000.000100", "actor": p.uid("bot")}
    await f.webhook(p.webhook("issue_comment", "created", bot_comment, actor="bot"), delivery="o1")
    await f.webhook(p.webhook("issue", "updated", p.expanded(issue), actor="bot", field="priority", old="none",
                              new="high"), delivery="o2")
    # a personal-token write: the actor is a person, the registry knows the bridge made it
    await f.ctx.plane.update_issue(p.project_id, issue["id"], {"state": p.states[1]["id"]}, token="alice-key")
    await f.webhook(p.webhook("issue", "updated", p.expanded(issue), actor="alice", field="state_id",
                              old=p.states[0]["id"], new=p.states[1]["id"]), delivery="o3")
    await f.webhook(p.webhook("issue", "updated", p.expanded(issue), actor="alice", field="priority", old="high",
                              new="low"), delivery="o4")  # made in Plane by Alice herself
    created = await f.ctx.plane.create_issue(p.project_id, {"name": "From Slack"}, token="alice-key")
    await f.webhook(p.webhook("issue", "created", p.expanded(p.issues[created["id"]]), actor="alice"), delivery="o5")
    got = await events(f)
    assert [e["origin"] for e in got] == ["slack", "slack", "slack", "plane", "slack"]
    assert got[0]["comment"]["viaSlack"] is True and got[0]["comment"]["text"] == "from a thread"
    assert got[0]["comment"]["author"]["name"] == "Carol Chen (via Slack)"


async def test_duplicate_delivery_is_one_event_and_delivery_ids_are_keys(f):
    p = f.plane
    payload = p.webhook("issue", "created", p.expanded(_issue(f)))
    await f.webhook(payload, delivery="dup")
    assert (await f.webhook(payload, delivery="dup")).json()["duplicate"] is True
    no_header = p.webhook("issue", "created", p.expanded(_issue(f)))
    await f.webhook(no_header)
    got = await events(f)
    assert len(got) == 2 and got[0]["key"] == "plane:dup" and got[1]["key"].startswith("sha256:")


async def test_latest(f):
    p = f.plane
    issue = _issue(f)
    await f.webhook(p.webhook("issue", "created", p.expanded(issue)), delivery="l1")
    await f.webhook(p.webhook("issue", "updated", p.expanded(issue), field="priority", old="none", new="low"), delivery="l2")
    await drained(f)
    resp = await f.http.get("/pockymoe/feed/latest", params={"identifier": "brg-1"}, headers=AUTH)
    assert resp.status_code == 200 and resp.json()["event"]["id"] == 2
    assert (await f.http.get("/pockymoe/feed/latest", params={"identifier": "BRG-9"}, headers=AUTH)).status_code == 404
    assert (await f.http.get("/pockymoe/feed/latest", params={"identifier": "x y"}, headers=AUTH)).status_code == 400
    assert (await f.http.get("/pockymoe/feed/latest", params={"identifier": "BRG-1"})).status_code == 401


# ---- enrichment failure ------------------------------------------------------------------------------------
async def test_enrichment_failure_emits_a_partial_event_and_slack_is_unaffected(f, monkeypatch):
    p = f.plane
    f.store.save_project_channel(p.project_id, CH, {"on_created": True})
    calls = {"n": 0}

    async def broken(*a, **kw):
        calls["n"] += 1
        raise PlaneError(503, "Plane is down")

    monkeypatch.setattr(f.ctx.plane, "workspace_members", broken)
    issue = _issue(f, priority="urgent", labels=[p.labels[0]["id"]], description_html="<p>it broke</p>")
    await f.webhook(p.webhook("issue", "created", p.expanded(issue)), delivery="fail-1")
    await f.webhook(p.webhook("issue", "updated", p.expanded(issue), field="priority", old="high", new="urgent"),
                    delivery="fail-2")
    await f.settle()
    assert any(c.get("channel") == CH for c in f.slack.of("chat.postMessage")), "Slack notification still sent"
    got = await events(f)
    assert calls["n"] == 2 * feed_mod.ENRICH_ATTEMPTS
    assert [e["key"] for e in got] == ["plane:fail-1", "plane:fail-2"], "order kept, nothing lost"
    ev = got[0]
    assert ev["enrichment"] == "partial" and "Plane is down" in ev["enrichmentError"]
    wi = ev["workItem"]
    assert wi["identifier"] is None and wi["url"] is None and wi["project"]["identifier"] is None
    assert wi["title"] == "Crash on save" and wi["priority"] == "urgent" and wi["description"] == "it broke"
    assert wi["labels"] == [{"id": p.labels[0]["id"], "name": "bug"}] and wi["state"]["group"] == "unstarted"
    assert got[1]["changes"] == [{"field": "priority", "old": "high", "new": "urgent"}]


async def test_a_transient_failure_is_retried_in_order(f, monkeypatch):
    p = f.plane
    real = f.ctx.plane.workspace_members
    state = {"fail": 1}

    async def flaky(*a, **kw):
        if state["fail"]:
            state["fail"] -= 1
            raise PlaneError(429, "rate limited")
        return await real(*a, **kw)

    monkeypatch.setattr(f.ctx.plane, "workspace_members", flaky)
    issue = _issue(f)
    await f.webhook(p.webhook("issue", "created", p.expanded(issue)), delivery="r1")
    await f.webhook(p.webhook("issue", "updated", p.expanded(issue), field="priority", old="none", new="low"), delivery="r2")
    got = await events(f)
    assert [e["key"] for e in got] == ["plane:r1", "plane:r2"] and all(e["enrichment"] == "full" for e in got)


async def test_unexpected_payload_never_breaks_the_webhook(f):
    resp = await f.webhook({"event": "issue", "action": "created", "data": {"id": "x"}, "workspace_slug": "acme"},
                           delivery="weird")
    assert resp.status_code == 200
    [ev] = await events(f)
    assert ev["enrichment"] == "partial" and ev["key"] == "plane:weird"


def test_rate_limit_budget_is_bounded():
    assert feed_mod.ENRICH_MAX_WAIT <= 30 and feed_mod.ENRICH_ATTEMPTS <= 3


# ---- durability and migration ----------------------------------------------------------------------------------
async def test_pending_deliveries_survive_a_restart(feed_settings, slack, plane):
    store = Storage(feed_settings.db_path, feed_settings.encryption_key)
    fs = FeedStore(store)
    issue = plane.add_issue("Queued before the crash")
    fs.add_pending("plane:before-crash", feed_mod.trim(plane.webhook("issue", "created", plane.expanded(issue))))
    epoch = fs.epoch
    store.close()
    app = create_app(feed_settings, slack_client=slack, plane_http=plane.client())
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://b") as http:
            h = Harness(app, http, slack, plane, feed_settings)
            h.feed = app.state.feed
            got = await events(h)
            assert [e["key"] for e in got] == ["plane:before-crash"]
            assert (await get(h)).json()["epoch"] == epoch, "the epoch is stable across restarts"


def test_old_database_gains_the_feed_tables_in_place(tmp_path):
    key = Fernet.generate_key().decode()
    path = tmp_path / "bridge.db"
    old = sqlite3.connect(path)
    old.execute("PRAGMA journal_mode=WAL")
    old.executescript(OLD_SCHEMA)
    old.execute("INSERT INTO thread_links VALUES ('C1', '1.1', 'p', 'i', 1, '1.2', 'U0OLD', 1.0)")
    old.execute("INSERT INTO seen_events VALUES ('plane', 'd1', 1.0)")
    old.commit()
    old.close()

    plain = Storage(path, key)  # the new release with the feed off: no feed tables
    assert plain._db.execute("SELECT COUNT(*) FROM sqlite_master WHERE name LIKE 'feed_%'").fetchone()[0] == 0
    plain.close()

    store = Storage(path, key)  # feed on
    fs = FeedStore(store)
    assert store.get_link("C1", "1.1").card_ts == "1.2" and store.mark_seen("plane", "d1") is False
    assert fs.bounds().head == 0
    fs.append(None, "k1", {"type": "x", "workItem": {"id": "w", "identifier": "BRG-1"}})
    epoch = fs.epoch
    store.close()

    again = Storage(path, key)
    fs2 = FeedStore(again)
    assert fs2.epoch == epoch and fs2.bounds().head == 1 and fs2.latest("brg-1")["id"] == 1
    again.close()
