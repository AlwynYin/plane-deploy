"""POST /github/webhook: pull requests -> work item links and states."""
from __future__ import annotations

import asyncio
import dataclasses
import hashlib
import hmac
import itertools
import json
import logging
import sqlite3
import uuid

import httpx
import pytest
import pytest_asyncio
from cryptography.fernet import Fernet

from bridge.config import ConfigError, load_settings
from bridge.github import GithubStore, parse_refs, verify_signature
from bridge.main import create_app
from bridge.storage import Storage

from .conftest import Harness
from .fake_plane import SLUG
from .test_user_mappings import OLD_SCHEMA

SECRET = "gh-webhook-secret"
REPO = "the-org/api"
CH = "C0GH"
_delivery = itertools.count(1)
_clock = itertools.count(1)


# ---- fixtures ---------------------------------------------------------------------------------
def gh_settings(settings, **extra):
    return dataclasses.replace(settings, github_webhook_secret=SECRET, **extra)


@pytest_asyncio.fixture
async def make(slack, plane, settings):
    """make(**settings overrides) -> running harness with the GitHub integration on."""
    stack = []

    async def start(**extra):
        s = gh_settings(settings, **extra)
        app = create_app(s, slack_client=slack, plane_http=plane.client())
        ctx = app.router.lifespan_context(app)
        await ctx.__aenter__()
        http = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://bridge.test")
        stack.append((ctx, http))
        h = Harness(app, http, slack, plane, s)
        h.github = app.state.github
        return h

    yield start
    for ctx, http in reversed(stack):
        await http.aclose()
        await ctx.__aexit__(None, None, None)


@pytest_asyncio.fixture
async def g(make):
    return await make()


@pytest.fixture(autouse=True)
def more_states(plane):
    """Backlog / Todo / In Progress / In Review / Done / Cancelled, like a typical project."""
    plane.states[1:1] = [{"id": str(uuid.uuid4()), "name": "Backlog", "group": "backlog", "sequence": 1000,
                         "default": False}]
    plane.states.insert(4, {"id": str(uuid.uuid4()), "name": "In review", "group": "started", "sequence": 3500,
                            "default": False})  # any case matches "In Review"
    plane.states.append({"id": str(uuid.uuid4()), "name": "Cancelled", "group": "cancelled", "sequence": 9000,
                         "default": False})


def sign(raw: bytes, secret: str = SECRET) -> str:
    return "sha256=" + hmac.new(secret.encode(), raw, hashlib.sha256).hexdigest()


def pr_payload(action: str, number: int = 7, *, title: str = "Fix login", body: str | None = None,
               head: str = "feature/x", base: str = "dev", default_branch: str = "dev", draft: bool = False,
               state: str = "open", merged: bool = False, repo: str = REPO, updated_at: str | None = None) -> dict:
    """Shape of GitHub's pull_request webhook (only the fields the bridge reads, plus a few for realism)."""
    n = next(_clock)
    stamp = updated_at or f"2026-12-01T{10 + n // 3600:02d}:{n // 60 % 60:02d}:{n % 60:02d}Z"
    return {
        "action": action,
        "number": number,
        "pull_request": {
            "id": 1000 + number, "number": number, "html_url": f"https://github.com/{repo}/pull/{number}",
            "title": title, "body": body, "state": state, "draft": draft, "merged": merged,
            "merged_at": stamp if merged else None, "updated_at": stamp,
            "head": {"ref": head, "sha": "a" * 40}, "base": {"ref": base, "sha": "b" * 40},
            "user": {"login": "octocat"},
        },
        "repository": {"full_name": repo, "name": repo.split("/")[1], "default_branch": default_branch,
                       "owner": {"login": repo.split("/")[0]}},
        "sender": {"login": "octocat"},
    }


async def send(h, payload: dict | None, *, event: str = "pull_request", delivery: str | None = None,
               secret: str = SECRET, signature: str | None = None, raw: bytes | None = None) -> httpx.Response:
    raw = raw if raw is not None else json.dumps(payload).encode()
    headers = {"Content-Type": "application/json", "X-GitHub-Event": event,
               "X-GitHub-Delivery": delivery or f"d-{next(_delivery)}"}
    sig = signature if signature is not None else sign(raw, secret)
    if sig:
        headers["X-Hub-Signature-256"] = sig
    return await h.http.post("/github/webhook", content=raw, headers=headers)


async def run(h, *payloads: dict) -> None:
    for payload in payloads:
        resp = await send(h, payload)
        assert resp.status_code == 200 and resp.json() == {"ok": True}, resp.text
    await h.github.queue.join()


def state_of(plane, issue: dict) -> str:
    return next(s["name"] for s in plane.states if s["id"] == issue["state"])


def set_state(plane, issue: dict, name: str) -> None:
    issue["state"] = plane.state(name)["id"]


def links(plane, issue: dict) -> list[dict]:
    return [lk for lk in plane.links.values() if lk["issue"] == issue["id"]]


def patches(plane) -> list:
    return [r for r in plane.calls("PATCH", r"/work-items/[0-9a-f-]{36}/$")]


# ---- signature, routing, de-duplication -----------------------------------------------------
def test_verify_signature_unit():
    body = b'{"a":1}'
    good = sign(body)
    assert verify_signature(SECRET, body, good)
    assert verify_signature(SECRET, body, good.upper().replace("SHA256=", "sha256="))
    assert not verify_signature(SECRET, body + b" ", good)
    assert not verify_signature(SECRET, body, good[len("sha256="):])  # prefix required
    assert not verify_signature(SECRET, body, "sha1=" + good[7:])
    assert not verify_signature(SECRET, body, None)
    assert not verify_signature("", body, good)


async def test_signature_ping_and_event_filtering(g):
    item = g.plane.add_issue("Login bug")
    payload = pr_payload("opened", title=f"Fix login (BRG-{item['sequence_id']})")
    assert (await send(g, payload, signature="")).status_code == 401
    assert (await send(g, payload, secret="wrong")).status_code == 401
    raw = json.dumps(payload).encode()
    assert (await send(g, None, raw=raw, signature=sign(raw + b"x"))).status_code == 401
    ping = await send(g, {"zen": "Keep it logically awesome.", "hook_id": 1}, event="ping")
    assert ping.status_code == 200 and ping.json() == {"ok": True, "pong": True}
    assert (await send(g, {"zen": "x"}, event="ping", secret="wrong")).status_code == 401
    push = await send(g, {"ref": "refs/heads/dev", "repository": {"full_name": REPO}}, event="push")
    assert push.json() == {"ok": True, "ignored": "event"}
    assert (await send(g, None, raw=b"not json")).status_code == 400
    await g.github.queue.join()
    assert g.plane.links == {} and patches(g.plane) == []


async def test_redelivery_is_ignored(g):
    item = g.plane.add_issue("Login bug")
    payload = pr_payload("opened", title=f"Fix login BRG-{item['sequence_id']}", draft=True)
    first = await send(g, payload, delivery="same-guid")
    again = await send(g, payload, delivery="same-guid")
    assert first.json() == {"ok": True} and again.json() == {"ok": True, "duplicate": True}
    await g.github.queue.join()
    assert len(g.plane.calls("POST", r"/links/$")) == 1 and len(patches(g.plane)) == 1


async def test_repository_allow_list(make):
    h = await make(github_repos=("the-org/api",))
    item = h.plane.add_issue("Login bug")
    other = pr_payload("opened", title=f"BRG-{item['sequence_id']}", repo="someone/else", draft=True)
    assert (await send(h, other)).json() == {"ok": True, "ignored": "repository"}
    listed = pr_payload("opened", title=f"BRG-{item['sequence_id']}", repo="The-Org/API", draft=True)
    await run(h, listed)
    assert state_of(h.plane, item) == "In Progress" and len(links(h.plane, item)) == 1


async def test_feature_off_changes_nothing(h, tmp_path):
    resp = await h.http.post("/github/webhook", content=b"{}", headers={"X-GitHub-Event": "ping"})
    assert resp.status_code == 404 and resp.json() == (await h.http.post("/no-such-route")).json()
    assert h.app.state.github is None and h.ctx.github is None
    assert "github-webhooks" not in {t.get_name() for t in asyncio.all_tasks()}
    tables = h.store._db.execute("SELECT name FROM sqlite_master WHERE name LIKE 'github_%'").fetchall()
    assert tables == []
    # A Plane state change by the bot reads as before in a linked thread.
    item = h.plane.add_issue("Plain")
    h.store.link_thread(CH, "1.1", h.plane.project_id, item["id"], sync=True)
    old = item["state"]
    set_state(h.plane, item, "In Progress")
    await h.webhook(h.plane.webhook("issue", "updated", h.plane.expanded(item), actor="bot", field="state",
                                    old=old, new=item["state"]))
    await h.settle()
    lines = [c["text"] for c in h.slack.of("chat.postMessage") if c.get("thread_ts") == "1.1"]
    assert lines == ["State changed from *Todo* to *In Progress* by Slack Bridge"]


def test_migration_adds_tables_to_an_existing_database(tmp_path):
    key = Fernet.generate_key().decode()
    path = tmp_path / "bridge.db"
    old = sqlite3.connect(path)
    old.executescript(OLD_SCHEMA)
    old.execute("INSERT INTO thread_links VALUES ('C1', '1.1', 'p', 'i', 1, '1.2', 'U0OLD', 1.0)")
    old.commit()
    old.close()
    plain = Storage(path, key)  # feature off: schema unchanged
    assert plain._db.execute("SELECT COUNT(*) FROM sqlite_master WHERE name LIKE 'github_%'").fetchone()[0] == 0
    plain.close()
    store = Storage(path, key)
    gs = GithubStore(store)
    GithubStore(store)  # idempotent
    names = {r[0] for r in store._db.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    assert {"github_prs", "github_refs", "github_items", "github_changes"} <= names
    assert store.get_link("C1", "1.1").card_ts == "1.2"
    assert gs.refs("x/y", 1) == []
    store.close()


def test_config(settings):
    base = {
        "PLANE_BASE_URL": "https://plane.example.com", "PLANE_WORKSPACE_SLUG": SLUG, "PLANE_API_KEY": "k",
        "PLANE_WEBHOOK_SECRET": "s", "SLACK_BOT_TOKEN": "xoxb", "SLACK_SIGNING_SECRET": "s",
        "ENCRYPTION_KEY": Fernet.generate_key().decode(), "DATA_DIR": "/tmp/x",
    }
    off = load_settings(base)
    assert not off.github_enabled and off.github_done_branches == () and off.github_repos == ()
    on = load_settings({**base, "GITHUB_WEBHOOK_SECRET": " sec ", "GITHUB_REPOS": "The-Org/API, the-org/agent-a",
                        "GITHUB_DONE_BRANCHES": "the-org/infra=dev  the-org/agent-a=main:release/*\n*=main",
                        "GITHUB_STATE_READY": "-"})
    assert on.github_enabled and on.github_webhook_secret == "sec"
    assert on.github_repos == ("the-org/api", "the-org/agent-a")
    assert on.github_done_branches == (("the-org/infra", ("dev",)), ("the-org/agent-a", ("main", "release/*")),
                                       ("*", ("main",)))
    assert on.github_state_draft == "In Progress" and on.github_state_ready == "-" and on.github_state_merged == ""
    for bad, needle in (
        ({"GITHUB_REPOS": "not-a-repo"}, "GITHUB_REPOS entry"),
        ({"GITHUB_DONE_BRANCHES": "dev"}, "GITHUB_DONE_BRANCHES entry 'dev'"),
        ({"GITHUB_DONE_BRANCHES": "the-org/infra="}, "GITHUB_DONE_BRANCHES entry"),
        ({"GITHUB_DONE_BRANCHES": "the-org/infra=dev::main"}, "GITHUB_DONE_BRANCHES entry"),
        ({"GITHUB_DONE_BRANCHES": "infra=dev"}, "GITHUB_DONE_BRANCHES entry"),
        ({"GITHUB_DONE_BRANCHES": "*=dev *=main"}, "more than once"),
    ):
        with pytest.raises(ConfigError, match=needle):
            load_settings({**base, "GITHUB_WEBHOOK_SECRET": "x", **bad})


# ---- reference parsing ----------------------------------------------------------------------
P = ["CLOUD", "BRG", "OPS2"]


def refs(title="", branch="", body=""):
    return {k: v.closing for k, v in parse_refs(title, branch, body, P).items()}


def test_refs_title_and_branch_are_closing():
    assert refs("feat(api): login (CLOUD-428) (#527)") == {"CLOUD-428": True}
    assert refs(branch="cloud-123-fix-login") == {"CLOUD-123": True}
    assert refs(branch="feature/Cloud-9_fix") == {"CLOUD-9": True}
    assert refs("[brg-3] and ops2-4: both") == {"BRG-3": True, "OPS2-4": True}


def test_refs_boundaries_case_and_unknown_projects():
    assert refs("xCLOUD-1 CLOUD-2x CLOUD-3a CLOUD1 CLOUD-") == {}
    assert refs("ELA-428 NOPE-1 cloudy-1 MYCLOUD-2") == {}  # projects not in the workspace
    assert refs("CLOUD-0") == {}
    assert refs("CLOUD-12345") == {"CLOUD-12345": True}
    assert refs("cLoUd-5.") == {"CLOUD-5": True}


def test_refs_body_keywords():
    body = ("Fixes CLOUD-1\ncloses: CLOUD-2, and RESOLVED CLOUD-3.\nfix:CLOUD-4\n"
            "Refs CLOUD-5; part of CLOUD-6; related to CLOUD-7; see CLOUD-8\n"
            "hotfix CLOUD-9 prefix-fixes CLOUD-10 Closes\nCLOUD-11")
    assert refs(body=body) == {
        "CLOUD-1": True, "CLOUD-2": True, "CLOUD-3": True, "CLOUD-4": True,
        "CLOUD-5": False, "CLOUD-6": False, "CLOUD-7": False, "CLOUD-8": False, "CLOUD-9": False,
        "CLOUD-10": True,  # "-" is a word boundary: "prefix-fixes" ends in the keyword "fixes"
        "CLOUD-11": True,  # a line break after the keyword is whitespace, as on GitHub
    }
    # One keyword per reference, like GitHub: the second item only links.
    assert refs(body="Fixes CLOUD-1, CLOUD-2") == {"CLOUD-1": True, "CLOUD-2": False}
    # Title or branch beats a plain body mention.
    assert refs("CLOUD-1", body="see CLOUD-1") == {"CLOUD-1": True}
    assert parse_refs("CLOUD-1", None, None, []) == {}


# ---- links ----------------------------------------------------------------------------------
async def test_link_exactly_one_and_kept_current(g):
    item = g.plane.add_issue("Login bug")
    ident = f"BRG-{item['sequence_id']}"
    await run(g, pr_payload("opened", title=f"Fix login ({ident})", draft=True))
    [link] = links(g.plane, item)
    assert link["url"] == f"https://github.com/{REPO}/pull/7" and link["title"] == "PR #7 · Fix login (" + ident + ") · draft"

    # Same event again under a new delivery id (a re-run): nothing new, not even a PATCH.
    before = len(g.plane.requests)
    await run(g, pr_payload("opened", title=f"Fix login ({ident})", draft=True))
    writes = [r for r in g.plane.requests[before:] if r[0] != "GET"]
    assert writes == [] and len(links(g.plane, item)) == 1

    await run(g, pr_payload("ready_for_review", title=f"Fix login ({ident})"))
    assert [lk["title"] for lk in links(g.plane, item)] == [f"PR #7 · Fix login ({ident}) · open"]
    await run(g, pr_payload("edited", title=f"Fix the login ({ident})"))
    assert [lk["title"] for lk in links(g.plane, item)] == [f"PR #7 · Fix the login ({ident}) · open"]
    await run(g, pr_payload("closed", title=f"Fix the login ({ident})", state="closed"))
    assert [lk["title"] for lk in links(g.plane, item)] == [f"PR #7 · Fix the login ({ident}) · closed"]
    await run(g, pr_payload("reopened", title=f"Fix the login ({ident})"))
    await run(g, pr_payload("closed", title=f"Fix the login ({ident})", state="closed", merged=True))
    assert [lk["title"] for lk in links(g.plane, item)] == [f"PR #7 · Fix the login ({ident}) · merged"]


async def test_link_adopted_when_it_already_exists_and_recreated_when_deleted(g):
    item = g.plane.add_issue("Login bug")
    ident = f"BRG-{item['sequence_id']}"
    url = f"https://github.com/{REPO}/pull/7"
    pre = str(uuid.uuid4())
    g.plane.links[pre] = {"id": pre, "issue": item["id"], "url": url, "title": "by hand"}
    await run(g, pr_payload("opened", title=ident, draft=True))
    assert [lk["title"] for lk in links(g.plane, item)] == [f"PR #7 · {ident} · draft"]
    assert g.plane.calls("POST", r"/links/$") == []

    g.plane.links.clear()  # someone deletes it in Plane
    await run(g, pr_payload("ready_for_review", title=ident))
    assert [lk["title"] for lk in links(g.plane, item)] == [f"PR #7 · {ident} · open"]


async def test_long_title_is_cut_to_plane_limit(g):
    item = g.plane.add_issue("x")
    await run(g, pr_payload("opened", title=f"BRG-{item['sequence_id']} " + "y" * 400, draft=True))
    [link] = links(g.plane, item)
    assert len(link["title"]) == 255 and link["title"].endswith("… · draft")


async def test_unknown_items_are_ignored_quietly(g, caplog):
    caplog.set_level(logging.WARNING)
    await run(g, pr_payload("opened", title="Fix BRG-999 and CLOUD-1", draft=True))
    assert g.plane.links == {} and patches(g.plane) == []
    assert [r for r in caplog.records if r.name == "bridge.github"] == []


async def test_body_mentions_link_without_moving(g):
    closing, mention = g.plane.add_issue("A"), g.plane.add_issue("B")
    body = f"Fixes BRG-{closing['sequence_id']}\n\nRelated to BRG-{mention['sequence_id']}"
    await run(g, pr_payload("opened", title="Refactor", body=body))
    assert state_of(g.plane, closing) == "In review" and state_of(g.plane, mention) == "Todo"
    assert len(links(g.plane, closing)) == 1 and len(links(g.plane, mention)) == 1


async def test_edit_removes_and_adds_references(g):
    a, b = g.plane.add_issue("A"), g.plane.add_issue("B")
    ra, rb = f"BRG-{a['sequence_id']}", f"BRG-{b['sequence_id']}"
    await run(g, pr_payload("opened", title=f"Work on {ra}", draft=True))
    assert state_of(g.plane, a) == "In Progress"
    # Typo fixed: the reference moves from A to B.
    await run(g, pr_payload("edited", title=f"Work on {rb}", draft=True))
    assert links(g.plane, a) == [] and len(links(g.plane, b)) == 1
    assert state_of(g.plane, a) == "In Progress"  # never moved back
    assert state_of(g.plane, b) == "In Progress"  # newly referenced: current status applies
    # A removed reference no longer drives the state.
    await run(g, pr_payload("closed", title=f"Work on {rb}", state="closed", merged=True))
    assert state_of(g.plane, a) == "In Progress" and state_of(g.plane, b) == "Done"
    # Demoted from closing to mention: link stays, state untouched by later events.
    c = g.plane.add_issue("C")
    rc = f"BRG-{c['sequence_id']}"
    await run(g, pr_payload("opened", 8, title=f"Do {rc}", draft=True))
    await run(g, pr_payload("edited", 8, title="Do it", body=f"refs {rc}", draft=True))
    await run(g, pr_payload("ready_for_review", 8, title="Do it", body=f"refs {rc}"))
    assert state_of(g.plane, c) == "In Progress" and len(links(g.plane, c)) == 1


async def test_older_event_is_not_applied_after_a_newer_one(g):
    item = g.plane.add_issue("x")
    ident = f"BRG-{item['sequence_id']}"
    await run(g, pr_payload("closed", title=ident, state="closed", merged=True, updated_at="2026-12-01T12:00:00Z"))
    await run(g, pr_payload("opened", title=ident, draft=True, updated_at="2026-12-01T11:00:00Z"))
    assert [lk["title"] for lk in links(g.plane, item)] == [f"PR #7 · {ident} · merged"]


# ---- state rules ----------------------------------------------------------------------------
async def test_draft_ready_merged(g):
    item = g.plane.add_issue("x")
    set_state(g.plane, item, "Backlog")
    ident = f"BRG-{item['sequence_id']}"
    await run(g, pr_payload("opened", title=ident, draft=True))
    assert state_of(g.plane, item) == "In Progress"
    await run(g, pr_payload("ready_for_review", title=ident))
    assert state_of(g.plane, item) == "In review"
    await run(g, pr_payload("closed", title=ident, state="closed", merged=True))
    assert state_of(g.plane, item) == "Done"
    assert len(patches(g.plane)) == 3


async def test_non_draft_open_and_review_requested(g):
    a, b = g.plane.add_issue("a"), g.plane.add_issue("b")
    await run(g, pr_payload("opened", title=f"BRG-{a['sequence_id']}"))
    assert state_of(g.plane, a) == "In review"
    await run(g, pr_payload("opened", 8, title=f"BRG-{b['sequence_id']}", draft=True))
    await run(g, pr_payload("review_requested", 8, title=f"BRG-{b['sequence_id']}", draft=True))
    assert state_of(g.plane, b) == "In Progress"  # still a draft
    await run(g, pr_payload("review_requested", 8, title=f"BRG-{b['sequence_id']}"))
    assert state_of(g.plane, b) == "In review"


async def test_ready_falls_back_to_in_progress_without_in_review(g):
    g.plane.states[:] = [s for s in g.plane.states if s["name"] != "In review"]
    item = g.plane.add_issue("x")
    await run(g, pr_payload("opened", title=f"BRG-{item['sequence_id']}"))
    assert state_of(g.plane, item) == "In Progress"


async def test_closed_without_merge_changes_nothing(g):
    item = g.plane.add_issue("x")
    ident = f"BRG-{item['sequence_id']}"
    await run(g, pr_payload("opened", title=ident, draft=True))
    await run(g, pr_payload("closed", title=ident, state="closed"))
    assert state_of(g.plane, item) == "In Progress" and len(patches(g.plane)) == 1


async def test_forward_only_and_finished_items(g):
    review, done, cancelled = g.plane.add_issue("r"), g.plane.add_issue("d"), g.plane.add_issue("c")
    set_state(g.plane, review, "In review")
    set_state(g.plane, done, "Done")
    set_state(g.plane, cancelled, "Cancelled")
    title = " ".join(f"BRG-{i['sequence_id']}" for i in (review, done, cancelled))
    await run(g, pr_payload("opened", title=title, draft=True), pr_payload("converted_to_draft", title=title, draft=True))
    assert patches(g.plane) == []  # In review is ahead of In Progress
    await run(g, pr_payload("closed", title=title, state="closed", merged=True))
    assert (state_of(g.plane, review), state_of(g.plane, done), state_of(g.plane, cancelled)) == (
        "Done", "Done", "Cancelled")
    assert len(patches(g.plane)) == 1


async def test_a_human_move_wins_until_the_merge(g):
    item = g.plane.add_issue("x")
    ident = f"BRG-{item['sequence_id']}"
    await run(g, pr_payload("opened", title=ident, draft=True))
    assert state_of(g.plane, item) == "In Progress"
    set_state(g.plane, item, "Todo")  # someone moves it back in Plane
    await run(g, pr_payload("ready_for_review", title=ident))
    await run(g, pr_payload("review_requested", title=ident))
    assert state_of(g.plane, item) == "Todo"
    await run(g, pr_payload("closed", title=ident, state="closed", merged=True))
    assert state_of(g.plane, item) == "Done"


async def test_a_human_move_to_the_same_state_as_ours_is_not_an_override(g):
    item = g.plane.add_issue("x")
    ident = f"BRG-{item['sequence_id']}"
    await run(g, pr_payload("opened", title=ident, draft=True))
    await run(g, pr_payload("ready_for_review", title=ident))
    assert state_of(g.plane, item) == "In review"


async def test_several_prs_complete_only_with_the_last_merge(g):
    item = g.plane.add_issue("x")
    ident = f"BRG-{item['sequence_id']}"
    await run(g, pr_payload("opened", 1, title=f"part 1 {ident}"), pr_payload("opened", 2, title=f"part 2 {ident}"))
    await run(g, pr_payload("closed", 1, title=f"part 1 {ident}", state="closed", merged=True))
    assert state_of(g.plane, item) == "In review"
    await run(g, pr_payload("closed", 2, title=f"part 2 {ident}", state="closed", merged=True))
    assert state_of(g.plane, item) == "Done"
    assert len(links(g.plane, item)) == 2


async def test_abandoning_the_last_open_pr_settles_an_earlier_merge(g):
    item = g.plane.add_issue("x")
    ident = f"BRG-{item['sequence_id']}"
    await run(g, pr_payload("opened", 1, title=ident), pr_payload("opened", 2, title=ident))
    await run(g, pr_payload("closed", 1, title=ident, state="closed", merged=True))
    assert state_of(g.plane, item) == "In review"
    await run(g, pr_payload("closed", 2, title=ident, state="closed"))
    assert state_of(g.plane, item) == "Done"


async def test_missing_state_logs_once_and_skips(g, caplog):
    caplog.set_level(logging.WARNING, logger="bridge.github")
    g.plane.states[:] = [s for s in g.plane.states if s["name"] not in ("In Progress", "In review")]
    a, b = g.plane.add_issue("a"), g.plane.add_issue("b")
    await run(g, pr_payload("opened", 1, title=f"BRG-{a['sequence_id']}", draft=True),
              pr_payload("opened", 2, title=f"BRG-{b['sequence_id']}"))
    assert patches(g.plane) == []
    assert len([r for r in caplog.records if "no state named 'In Progress'" in r.getMessage()]) == 1
    assert len(links(g.plane, a)) == 1  # links still work
    g.plane.states[:] = [s for s in g.plane.states if s["group"] != "completed"]
    g.ctx.plane.cache.invalidate()
    await run(g, pr_payload("closed", 1, title=f"BRG-{a['sequence_id']}", state="closed", merged=True))
    assert patches(g.plane) == []


async def test_rules_can_be_renamed_or_turned_off(make):
    h = await make(github_state_draft="-", github_state_merged="In review")
    item = h.plane.add_issue("x")
    ident = f"BRG-{item['sequence_id']}"
    await run(h, pr_payload("opened", title=ident, draft=True))
    assert state_of(h.plane, item) == "Todo"
    await run(h, pr_payload("closed", title=ident, state="closed", merged=True))
    assert state_of(h.plane, item) == "In review"


# ---- the merge rule: which base branch counts as done ---------------------------------------
async def test_done_branch_defaults_to_the_repository_default_branch(g):
    infra, agent = g.plane.add_issue("infra"), g.plane.add_issue("agent")
    ri, ra = f"BRG-{infra['sequence_id']}", f"BRG-{agent['sequence_id']}"
    await run(g, pr_payload("closed", 1, title=ri, state="closed", merged=True, base="dev", default_branch="dev",
                            repo="the-org/infra"))
    await run(g, pr_payload("closed", 2, title=ra, state="closed", merged=True, base="dev", default_branch="main",
                            repo="the-org/agent-a"))
    assert state_of(g.plane, infra) == "Done" and state_of(g.plane, agent) == "Todo"
    await run(g, pr_payload("closed", 3, title=ra, state="closed", merged=True, base="main", default_branch="main",
                            repo="the-org/agent-a"))
    assert state_of(g.plane, agent) == "Done"


async def test_done_branch_per_repository_override_and_fallback(make):
    h = await make(github_done_branches=(("the-org/infra", ("dev", "hotfix/*")), ("*", ("release/*",))))
    items = {k: h.plane.add_issue(k) for k in ("hotfix", "infra-main", "other-main", "other-release", "infra-dev")}
    cases = [
        ("hotfix", "the-org/infra", "hotfix/db", "main"),  # listed pattern
        ("infra-main", "the-org/infra", "main", "main"),  # the default branch does not count once overridden
        ("other-main", "the-org/agent-a", "main", "main"),  # "*" applies, not the default branch
        ("other-release", "the-org/agent-a", "release/1.2", "main"),
        ("infra-dev", "The-Org/Infra", "dev", "main"),  # repository names are case-insensitive
    ]
    for n, (key, repo, base, default) in enumerate(cases, 1):
        await run(h, pr_payload("closed", n, title=f"BRG-{items[key]['sequence_id']}", state="closed", merged=True,
                                base=base, default_branch=default, repo=repo))
    got = {k: state_of(h.plane, v) for k, v in items.items()}
    assert got == {"hotfix": "Done", "infra-main": "Todo", "other-main": "Todo", "other-release": "Done",
                   "infra-dev": "Done"}


async def test_override_without_fallback_uses_the_default_branch_elsewhere(make):
    h = await make(github_done_branches=(("the-org/infra", ("dev",)),))
    item = h.plane.add_issue("x")
    await run(h, pr_payload("closed", 1, title=f"BRG-{item['sequence_id']}", state="closed", merged=True,
                            base="main", default_branch="main", repo="the-org/agent-a"))
    assert state_of(h.plane, item) == "Done"


async def test_stacked_pr_into_a_feature_branch(g):
    item = g.plane.add_issue("x")
    ident = f"BRG-{item['sequence_id']}"
    # The stacked PR (into feature/base) and the PR that carries it into dev.
    await run(g, pr_payload("opened", 1, title=f"step 1 {ident}", base="feature/base"),
              pr_payload("opened", 2, title=f"feature {ident}", base="dev"))
    await run(g, pr_payload("closed", 1, title=f"step 1 {ident}", base="feature/base", state="closed", merged=True))
    assert state_of(g.plane, item) == "In review"  # state alone ...
    titles = sorted(lk["title"] for lk in links(g.plane, item))
    assert titles == [f"PR #1 · step 1 {ident} · merged", f"PR #2 · feature {ident} · open"]  # ... link says merged
    await run(g, pr_payload("closed", 2, title=f"feature {ident}", base="dev", state="closed", merged=True))
    assert state_of(g.plane, item) == "Done"


async def test_an_open_pr_into_a_feature_branch_does_not_hold_completion(g):
    item = g.plane.add_issue("x")
    ident = f"BRG-{item['sequence_id']}"
    await run(g, pr_payload("opened", 1, title=ident, base="feature/base"), pr_payload("opened", 2, title=ident))
    await run(g, pr_payload("closed", 2, title=ident, state="closed", merged=True))
    assert state_of(g.plane, item) == "Done"


async def test_only_a_feature_branch_pr_never_completes(g):
    item = g.plane.add_issue("x")
    ident = f"BRG-{item['sequence_id']}"
    await run(g, pr_payload("opened", 1, title=ident, base="feature/base", draft=True))
    assert state_of(g.plane, item) == "In Progress"  # draft/ready rules ignore the base
    await run(g, pr_payload("closed", 1, title=ident, base="feature/base", state="closed", merged=True))
    assert state_of(g.plane, item) == "In Progress"


async def test_default_branch_is_read_from_each_event(g):
    item = g.plane.add_issue("x")
    ident = f"BRG-{item['sequence_id']}"
    # Opened while the default branch was main, so the PR into dev did not count ...
    await run(g, pr_payload("opened", 1, title=ident, base="dev", default_branch="main"))
    other = g.plane.add_issue("y")
    await run(g, pr_payload("opened", 2, title=f"{ident} BRG-{other['sequence_id']}", base="main",
                            default_branch="main"))
    # ... then the repository's default branch became dev: the merge event says so.
    await run(g, pr_payload("closed", 1, title=ident, base="dev", default_branch="dev", state="closed", merged=True))
    # PR 2 (into main) was recorded as a done-branch PR when last seen, so it still holds the item.
    assert state_of(g.plane, item) == "In review"
    await run(g, pr_payload("edited", 2, title=f"{ident} BRG-{other['sequence_id']}", base="main",
                            default_branch="dev"))
    await run(g, pr_payload("closed", 2, title=f"{ident} BRG-{other['sequence_id']}", base="main",
                            default_branch="dev", state="closed"))
    assert state_of(g.plane, item) == "Done"  # the earlier merge into dev settles it
    assert state_of(g.plane, other) == "In review"


# ---- origin in Slack and the feed -----------------------------------------------------------
async def _plane_state_webhook(h, item: dict, old: str, actor: str) -> None:
    await h.webhook(h.plane.webhook("issue", "updated", h.plane.expanded(item), actor=actor, field="state",
                                    old=old, new=item["state"]), delivery=str(uuid.uuid4()))


async def test_slack_thread_names_github_once(g):
    item = g.plane.add_issue("x")
    ident = f"BRG-{item['sequence_id']}"
    g.store.link_thread(CH, "9.1", g.plane.project_id, item["id"], sync=True)
    old = item["state"]
    await run(g, pr_payload("opened", title=ident, draft=True))
    mid = item["state"]
    await run(g, pr_payload("ready_for_review", title=ident))
    # Plane's webhooks for both changes arrive after the second change was made.
    await _plane_state_webhook(g, {**item, "state": mid}, old, "bot")
    await _plane_state_webhook(g, item, mid, "bot")
    await g.settle()
    lines = [c["text"] for c in g.slack.of("chat.postMessage") if c.get("thread_ts") == "9.1"]
    pr = f"<https://github.com/{REPO}/pull/7|{REPO}#7>"
    assert lines == [
        f"State changed from *Todo* to *In Progress* by GitHub ({pr} opened as draft)",
        f"State changed from *In Progress* to *In review* by GitHub ({pr} ready for review)",
    ]
    # The bridge itself posted nothing else, and a human change reads as before.
    review = item["state"]
    set_state(g.plane, item, "Todo")
    await _plane_state_webhook(g, item, review, "alice")
    await g.settle()
    lines = [c["text"] for c in g.slack.of("chat.postMessage") if c.get("thread_ts") == "9.1"]
    assert lines[-1] == "State changed from *In review* to *Todo* by Alice Able" and len(lines) == 3


async def test_project_channel_line_names_github(g):
    item = g.plane.add_issue("x")
    g.store.save_project_channel(g.plane.project_id, "C0NOTE", {"on_state": True, "on_done": True})
    old = item["state"]
    await run(g, pr_payload("closed", title=f"BRG-{item['sequence_id']}", state="closed", merged=True))
    await _plane_state_webhook(g, item, old, "bot")
    await g.settle()
    [post] = [c for c in g.slack.of("chat.postMessage") if c.get("channel") == "C0NOTE"]
    assert post["text"].startswith(f"*GitHub (<https://github.com/{REPO}/pull/7|{REPO}#7> merged)* completed")


async def test_feed_marks_github_origin(make):
    from .test_pockymoe_feed import TOKEN, _no_sleep, drained

    h = await make(pockymoe_feed_token=TOKEN)
    h.feed = h.app.state.feed
    h.feed.producer._sleep = _no_sleep
    item = h.plane.add_issue("x")
    old = item["state"]
    await run(h, pr_payload("opened", title=f"BRG-{item['sequence_id']}", draft=True))
    await _plane_state_webhook(h, item, old, "bot")  # ours, via GitHub
    mid = item["state"]
    set_state(h.plane, item, "Done")
    await _plane_state_webhook(h, item, mid, "bot")  # the bot, but not for GitHub (a Slack user)
    await _plane_state_webhook(h, item, item["state"], "alice")  # a person in Plane
    await drained(h)
    await h.settle()
    events = (await h.http.get("/pockymoe/feed", params={"after": 0, "limit": 10},
                               headers={"Authorization": f"Bearer {TOKEN}"})).json()["events"]
    assert [(e["origin"], e["changes"][0]["new"]) for e in events] == [
        ("github", "In Progress"), ("slack", "Done"), ("plane", "Done")]
    assert all(e["comment"] is None for e in events)
