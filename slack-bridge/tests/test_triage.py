"""Slack triage: detection, follow-ups, the slack.report feed event (FEED.md revision 5) and link-back."""
from __future__ import annotations

import dataclasses
import json
import time
import uuid

import httpx
import pytest
import pytest_asyncio

from bridge import triage as triage_mod
from bridge.main import create_app

from . import fake_plane, slack_sim
from .conftest import BOT_ID, BOT_USER, Harness

TOKEN = "t" * 20 + "-feed-token-0123456789AB"
AUTH = {"Authorization": f"Bearer {TOKEN}"}
BUGS = "C0BUGS"
TS = "1764800000.123456"
REF = f"T_TEST:{BUGS}:{TS}"
AT = f"<@{BOT_USER}>"


async def _harness(settings, slack, plane):
    app = create_app(settings, slack_client=slack, plane_http=plane.client())
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://bridge.test") as http:
            harness = Harness(app, http, slack, plane, settings)
            harness.triage = harness.ctx.triage
            yield harness
    assert slack.violations == []


@pytest.fixture
def triage_settings(settings):
    return dataclasses.replace(
        settings, triage_channels=(BUGS,), pockymoe_feed_token=TOKEN, triage_link_check_seconds=0,
        triage_followups=True,  # the follow-up tests; see test_followups_off_* for the default
    )


@pytest_asyncio.fixture
async def t(triage_settings, slack, plane):
    slack.add_user(BOT_USER, "Plane", None, is_bot=True)
    slack.channel_names[BUGS] = "el-agente-benchmark"
    async for harness in _harness(triage_settings, slack, plane):
        yield harness


def message(text: str, *, ts: str = TS, user: str = "U0ALICE", channel: str = BUGS, **extra) -> dict:
    return {"type": "message", "channel": channel, "user": user, "text": text, "ts": ts, "team": "T_TEST", **extra}


async def feed_events(h) -> list[dict]:
    resp = await h.http.get("/pockymoe/feed", params={"after": 0, "limit": 100}, headers=AUTH)
    assert resp.status_code == 200
    return resp.json()["events"]


async def report(h, text="Login fails [bug]", *, mention: bool = True, **kw) -> None:
    """Post a message; by default it mentions the app (`@Plane <text>`)."""
    await h.event(message(f"{AT} {text}" if mention else text, **kw))
    await h.settle()


def reactions(h, method="reactions.add") -> list[tuple[str, str, str]]:
    return [(c["channel"], c["timestamp"], c["name"]) for c in h.slack.of(method)]


# ---- detection ----------------------------------------------------------------------------

async def test_mention_and_bug_tag_is_reported_with_the_seen_reaction_and_the_exact_feed_event(t):
    await report(t, "Login *fails* on Safari [BUG] — see <https://x.example/a|the log>")
    assert reactions(t) == [(BUGS, TS, "eyes")]
    [event] = await feed_events(t)
    assert event == {
        "id": event["id"],
        "key": f"slack.report:{REF}",
        "type": "slack.report",
        "occurredAt": "2025-12-03T22:13:20Z",
        "origin": "slack",
        "enrichment": "full",
        "slack": {
            "teamId": "T_TEST",
            "channelId": BUGS,
            "channelName": "el-agente-benchmark",
            "isPrivate": False,
            "ts": TS,
            "threadTs": None,
            "permalink": f"https://acme.slack.com/archives/{BUGS}/p1764800000123456",
            "trigger": "bug",
        },
        "reporter": {
            "slackUserId": "U0ALICE",
            "name": "Alice Able",
            "planeMemberId": t.plane.uid("alice"),
            "email": "alice@example.com",
        },
        "text": "@Plane Login fails on Safari [BUG] — see the log (https://x.example/a)",
        "ref": f"slack:{REF}",
    }
    assert list(event) == ["id", "key", "type", "occurredAt", "origin", "enrichment", "slack", "reporter", "text", "ref"]
    assert t.store.get_report(REF).trigger == "bug"


async def test_mention_and_feature_tag_is_a_feature_report(t):
    await report(t, "[Feature] export to Parquet")
    [event] = await feed_events(t)
    assert event["slack"]["trigger"] == "feature" and "followup" not in event


async def test_tag_alone_or_mention_alone_is_not_a_report(t):
    await report(t, "[bug] login fails", mention=False)
    await report(t, "[feature] dark mode", mention=False, ts="1.1")
    await report(t, "the export hangs", ts="1.2")  # mention, no tag
    await t.event({**message(f"{AT} hello", ts="1.3"), "type": "app_mention"})
    await report(t, "what about this?", ts="1.5", thread_ts="1.4")  # mention in a thread that is no report
    await report(t, f"[bug] `{AT}` quoted", mention=False, ts="1.6")  # the mention is in code
    await report(t, "`[bug]` in code", ts="1.7")
    await t.settle()
    assert reactions(t) == [] and await feed_events(t) == []


async def test_mention_is_one_report_although_slack_sends_two_events(t):
    text = f"{AT} [bug] the export hangs"
    await t.event({**message(text), "type": "app_mention"})
    await t.event(message(text))
    await t.settle()
    assert reactions(t) == [(BUGS, TS, "eyes")]
    [event] = await feed_events(t)
    assert event["slack"]["trigger"] == "bug" and event["text"] == "@Plane [bug] the export hangs"


async def test_reporter_without_a_mapping_has_null_plane_fields(t):
    await report(t, "[bug] crash", user="U0GUEST")
    [event] = await feed_events(t)
    assert event["reporter"] == {"slackUserId": "U0GUEST", "name": "Gus Guest", "planeMemberId": None, "email": None}


async def test_ignored_messages(t):
    await report(t, "just chatting", mention=False)  # no tag, no mention
    await report(t, "[bug] from a bot", ts="1.1", bot_id="B0OTHER")
    await report(t, "[bug] from us", ts="1.2", user=BOT_USER, bot_id=BOT_ID)
    await report(t, "[bug] elsewhere", ts="1.3", channel="C0OTHER")
    await report(t, "[bug] joined", ts="1.4", subtype="channel_join")
    # an edit that adds the tag more than 10 minutes after posting creates nothing
    await t.event({"type": "message", "subtype": "message_changed", "channel": BUGS, "ts": "700.0",
                   "message": {"user": "U0ALICE", "text": f"{AT} [bug] now tagged", "ts": "1.5",
                               "edited": {"user": "U0ALICE", "ts": "700.0"}},
                   "previous_message": {"user": "U0ALICE", "text": "untagged", "ts": "1.5"}})
    await t.settle()
    assert reactions(t) == [] and await feed_events(t) == []


async def test_duplicates_and_edits_create_no_second_report(t):
    await report(t)
    await t.event(message(f"{AT} Login fails [bug]"), retry=1)  # a redelivery under a new event id
    await t.event({"type": "message", "subtype": "message_changed", "channel": BUGS, "ts": "2.0",
                   "message": {"user": "U0ALICE", "text": f"{AT} Login fails badly [bug]", "ts": TS},
                   "previous_message": {"user": "U0ALICE", "text": f"{AT} Login fails [bug]", "ts": TS}})
    await t.settle()
    assert reactions(t) == [(BUGS, TS, "eyes")] and len(await feed_events(t)) == 1


async def test_thread_reply_report_and_long_text(t):
    await report(t, "[bug] " + "x" * 9000, ts="1764800100.000100", thread_ts="1764800000.000001")
    [event] = await feed_events(t)
    assert event["slack"]["threadTs"] == "1764800000.000001"
    assert len(event["text"]) == triage_mod.TEXT_MAX and event["text"].endswith("…")


async def test_without_the_feed_reports_are_still_recorded_and_seen(settings, slack, plane):
    plain = dataclasses.replace(settings, triage_channels=(BUGS,), triage_link_check_seconds=0)
    async for h in _harness(plain, slack, plane):
        await report(h)
        assert reactions(h) == [(BUGS, TS, "eyes")]
        assert h.store.get_report(REF) is not None
        assert (await h.http.get("/pockymoe/feed", params={"after": 0}, headers=AUTH)).status_code == 404


async def test_off_without_channels(h):
    await h.event(message(f"{AT} [bug] nothing configured"))
    await h.settle()
    assert reactions(h) == [] and h.store.get_report(REF) is None


async def test_custom_emoji(triage_settings, slack, plane):
    custom = dataclasses.replace(triage_settings, triage_seen_emoji="mag", triage_recorded_emoji="white_check_mark")
    async for h in _harness(custom, slack, plane):
        await report(h)
        assert reactions(h) == [(BUGS, TS, "mag")]
        issue = h.plane.add_issue("Login fails", external_source="slack", external_id=REF, created_by=h.plane.uid("bot"))
        await h.webhook(h.plane.webhook("issue", "created", h.plane.expanded(issue), actor="bot"), delivery="c1")
        await h.settle()
        assert reactions(h, "reactions.remove") == [(BUGS, TS, "mag")]
        assert reactions(h)[-1] == (BUGS, TS, "white_check_mark")


# ---- Home tab toggle ------------------------------------------------------------------------

async def _submit_channel(h, action: str, channel: str, user: str):
    """Submit the turn on/off modal. Returns (view, ack response, outcome text):
    an error is in the ack; otherwise the modal is acknowledged at once and the
    outcome replaces it (views.update)."""
    await h.interact(slack_sim.block_action(action, user_id=user))
    await h.settle()
    view = h.slack.of("views.open")[-1]["view"]
    before = len(h.slack.of("views.update"))
    resp = await h.interact(slack_sim.view_submission(slack_sim.filled_view(view, {"channel": channel}), user_id=user))
    await h.settle()
    updates = h.slack.of("views.update")[before:]
    if updates:
        assert json.loads(resp.text)["response_action"] == "update"  # acknowledged before the slow work
    return view, resp, json.dumps(updates[-1]["view"]) if updates else ""


async def test_admins_turn_triage_on_and_off_per_channel_on_home(t):
    await t.event({"type": "app_home_opened", "user": "U0ADMIN", "tab": "home"})
    await t.settle()
    home = json.dumps(t.slack.of("views.publish")[-1]["view"])
    assert "*Bug triage*" in home and f"<#{BUGS}> _(TRIAGE_CHANNELS)_" in home and "triage_remove" not in home
    await t.event({"type": "app_home_opened", "user": "U0BOB", "tab": "home"})
    await t.settle()
    assert "Bug triage" not in json.dumps(t.slack.of("views.publish")[-1]["view"])

    view, _, done = await _submit_channel(t, "triage_add", "C0HOME", "U0ADMIN")
    assert view["callback_id"] == "triage_add_save" and "Bug triage is on in <#C0HOME>" in done
    assert t.triage.enabled("C0HOME") and t.slack.of("chat.postMessage")[-1]["channel"] == "C0HOME"
    assert "Bug triage is on" in t.slack.of("chat.postMessage")[-1]["text"]
    assert "triage_remove" in json.dumps(t.slack.of("views.publish")[-1]["view"])
    await report(t, "[bug] via home", channel="C0HOME", ts="3.0")
    assert reactions(t) == [("C0HOME", "3.0", "eyes")]

    # members cannot change it; the env channel cannot be turned off here
    await t.interact(slack_sim.block_action("triage_add", user_id="U0BOB"))
    await t.settle()
    assert "Only Plane workspace admins" in json.dumps(t.slack.of("views.open")[-1]["view"])
    await t.interact(slack_sim.view_submission(slack_sim.filled_view(view, {"channel": "C0MORE"}), user_id="U0BOB"))
    await t.settle()
    assert "Only Plane workspace admins" in json.dumps(t.slack.of("views.update")[-1]["view"])
    assert not t.triage.enabled("C0MORE")
    _, env, _ = await _submit_channel(t, "triage_remove", BUGS, "U0ADMIN")
    assert "TRIAGE_CHANNELS" in env.text and t.triage.enabled(BUGS)

    _, _, done = await _submit_channel(t, "triage_remove", "C0HOME", "U0ADMIN")
    assert "Bug triage is off" in done and not t.triage.enabled("C0HOME")
    await report(t, "[bug] now off", channel="C0HOME", ts="3.1")
    assert reactions(t) == [("C0HOME", "3.0", "eyes")]


async def test_turning_on_needs_the_app_in_the_channel(t):
    t.slack.errors["chat.postMessage"] = "not_in_channel"
    _, _, done = await _submit_channel(t, "triage_add", "C0NOAPP", "U0ADMIN")
    assert "cannot post in <#C0NOAPP>" in done and not t.triage.enabled("C0NOAPP")


# ---- link-back ----------------------------------------------------------------------------

def cards(h) -> list[dict]:
    return [c for c in h.slack.of("chat.postMessage") if c.get("thread_ts") and "blocks" in c]


async def test_work_item_for_a_report_is_posted_once_reacted_and_synced(t):
    await report(t)
    issue = t.plane.add_issue("Login fails", external_source="slack", external_id=REF, created_by=t.plane.uid("bot"))
    data = t.plane.expanded(issue)
    await t.webhook(t.plane.webhook("issue", "created", data, actor="bot"), delivery="w1")
    await t.settle()
    [card] = cards(t)
    assert card["channel"] == BUGS and card["thread_ts"] == TS and "BRG-" in card["text"]
    assert "Thread sync is on" in json.dumps(card["blocks"])
    assert reactions(t, "reactions.remove") == [(BUGS, TS, "eyes")]
    assert reactions(t) == [(BUGS, TS, "eyes"), (BUGS, TS, "memo")]
    link = t.store.get_link(BUGS, TS)
    assert (link.issue_id, link.sync, link.card_ts) == (issue["id"], True, card_ts(t, card))
    assert t.store.get_report(REF).issue_id == issue["id"]

    # once: another delivery, an external_id update and a sweep change nothing
    await t.webhook(t.plane.webhook("issue", "created", data, actor="bot"), delivery="w2")
    await t.webhook(t.plane.webhook("issue", "updated", data, actor="bot", field="external_id", old=None, new=REF),
                    delivery="w3")
    await t.settle()
    assert await t.triage.sweep() == 0
    assert len(cards(t)) == 1 and len(t.slack.of("reactions.remove")) == 1

    # a reply in the thread now becomes a Plane comment (thread sync)
    await t.event(message("more detail", ts="1764800001.000001", thread_ts=TS))
    await t.settle()
    assert [c["comment_html"] for c in t.plane.comments.values() if c["issue"] == issue["id"]]


def card_ts(h, card: dict) -> str:
    index = [args for m, args in h.slack.calls if m == "chat.postMessage"].index(card)
    return f"{1_700_000_000.0 + index + 1:.6f}"


async def test_slack_ref_prefix_and_thread_reply_reports(t):
    await report(t, "[bug] in a thread", ts="5.5", thread_ts="5.0")
    ref = f"T_TEST:{BUGS}:5.5"
    issue = t.plane.add_issue("Threaded", external_source="slack", external_id="slack:" + ref, created_by=t.plane.uid("bot"))
    await t.webhook(t.plane.webhook("issue", "created", t.plane.expanded(issue), actor="bot"), delivery="p1")
    await t.settle()
    [card] = cards(t)
    assert card["thread_ts"] == "5.0" and t.store.get_link(BUGS, "5.0").issue_id == issue["id"]
    assert reactions(t)[-1] == (BUGS, "5.5", "memo")


async def test_external_ids_that_name_no_report_are_ignored(t):
    await report(t)
    unknown = t.plane.add_issue("Other", external_source="slack", external_id=f"T_TEST:{BUGS}:999.000", created_by=t.plane.uid("bot"))
    other_source = t.plane.add_issue("Linear", external_source="linear", external_id=REF, created_by=t.plane.uid("bot"))
    for i, issue in enumerate((unknown, other_source)):
        await t.webhook(t.plane.webhook("issue", "created", t.plane.expanded(issue), actor="bot"), delivery=f"m{i}")
    await t.settle()
    assert cards(t) == [] and t.slack.of("reactions.remove") == []
    assert t.store.get_report(REF).issue_id is None and t.store.get_link(BUGS, TS) is None


async def test_sweep_links_a_report_whose_webhook_was_missed(t):
    await report(t)
    t.plane.add_issue("Unrelated")
    issue = t.plane.add_issue("Login fails", external_source="slack", external_id=REF, created_by=t.plane.uid("bot"))  # no webhook
    assert await t.triage.sweep() == 1
    await t.settle()
    assert len(cards(t)) == 1 and t.store.get_report(REF).issue_id == issue["id"]
    t.plane.requests.clear()
    assert await t.triage.sweep() == 0
    assert t.plane.requests == []  # nothing left to look for: no Plane request at all


async def test_thread_linked_by_hand_to_another_item_is_left_alone(t):
    await report(t)
    mine = t.plane.add_issue("Picked by hand")
    t.store.link_thread(BUGS, TS, t.plane.project_id, mine["id"], sync=False)
    issue = t.plane.add_issue("Login fails", external_source="slack", external_id=REF, created_by=t.plane.uid("bot"))
    await t.webhook(t.plane.webhook("issue", "created", t.plane.expanded(issue), actor="bot"), delivery="x1")
    await t.settle()
    assert cards(t) == [] and t.store.get_link(BUGS, TS).issue_id == mine["id"]
    assert reactions(t)[-1] == (BUGS, TS, "memo")


# ---- hardening ----------------------------------------------------------------------------

def item_for_report(h, *, by: str, external_id: str = REF, name: str = "Login fails") -> dict:
    return h.plane.add_issue(name, external_source="slack", external_id=external_id, created_by=h.plane.uid(by))


async def test_only_work_items_from_the_bot_or_listed_creators_link_back(t):
    await report(t)
    planted = item_for_report(t, by="alice")  # any Plane member can set an external id
    await t.webhook(t.plane.webhook("issue", "created", t.plane.expanded(planted), actor="alice"), delivery="h1")
    await t.settle()
    assert await t.triage.sweep() == 0
    assert cards(t) == [] and t.store.get_report(REF).issue_id is None and t.store.get_link(BUGS, TS) is None

    # an external id set later counts for the member who set it, not the creator
    await t.webhook(t.plane.webhook("issue", "updated", t.plane.expanded(planted), actor="alice", field="external_id",
                                    old=None, new=REF), delivery="h2")
    await t.settle()
    assert cards(t) == []
    await t.webhook(t.plane.webhook("issue", "updated", t.plane.expanded(planted), actor="bot", field="external_id",
                                    old=None, new=REF), delivery="h3")
    await t.settle()
    assert len(cards(t)) == 1 and t.store.get_report(REF).issue_id == planted["id"]


async def test_webhook_data_is_checked_against_the_work_item_in_plane(t):
    await report(t)
    issue = t.plane.add_issue("Not a report", created_by=t.plane.uid("bot"))  # no external id in Plane
    forged = {**t.plane.expanded(issue), "external_source": "slack", "external_id": REF}
    await t.webhook(t.plane.webhook("issue", "created", forged, actor="bot"), delivery="f1")
    await t.settle()
    assert cards(t) == [] and t.store.get_report(REF).issue_id is None


@pytest.mark.parametrize("entry", ["admin@example.com", "id"])
async def test_triage_link_creators_allows_another_plane_member(triage_settings, slack, plane, entry):
    allowed = plane.uid("admin") if entry == "id" else entry
    async for h in _harness(dataclasses.replace(triage_settings, triage_link_creators=(allowed,)), slack, plane):
        await report(h)
        issue = item_for_report(h, by="admin")
        await h.webhook(h.plane.webhook("issue", "created", h.plane.expanded(issue), actor="admin"), delivery="l1")
        await h.settle()
        assert len(cards(h)) == 1


async def test_flood_limits_per_reporter_and_per_channel(triage_settings, slack, plane):
    limited = dataclasses.replace(triage_settings, triage_reporter_limit=2, triage_channel_limit=3)
    async for h in _harness(limited, slack, plane):
        for i in range(3):
            await report(h, f"[bug] {i}", ts=f"7.{i}")
        assert [r[1] for r in reactions(h)] == ["7.0", "7.1"]  # the third is dropped silently
        assert len(await feed_events(h)) == 2 and h.store.get_report(f"T_TEST:{BUGS}:7.2") is None
        await report(h, "[bug] bob", ts="8.0", user="U0BOB")
        await report(h, "[bug] gus", ts="8.1", user="U0GUEST")  # channel full: 3 per hour
        assert [r[1] for r in reactions(h)] == ["7.0", "7.1", "8.0"] and len(await feed_events(h)) == 3
        # an hour later there is room again
        h.store._exec("UPDATE slack_reports SET created_at = created_at - 3601")
        await report(h, "[bug] later", ts="9.0")
        assert reactions(h)[-1] == (BUGS, "9.0", "eyes")


async def test_other_slack_teams_are_ignored_unless_allowed(t):
    await report(t, "[bug] from a partner", user_team="T_PARTNER", team="T_PARTNER")
    assert reactions(t) == [] and t.store.get_report(REF) is None
    await report(t, "[bug] from us", ts="2.5", user_team="T_TEST")
    assert reactions(t) == [(BUGS, "2.5", "eyes")]


async def test_external_users_when_allowed(triage_settings, slack, plane):
    allowed = dataclasses.replace(triage_settings, triage_allow_external=True)
    async for h in _harness(allowed, slack, plane):
        await report(h, "[bug] from a partner", user_team="T_PARTNER")
        assert reactions(h) == [(BUGS, TS, "eyes")]


@pytest.mark.parametrize("text", [
    "use the `[bug]` tag", "```\n[bug] example\n```", "&gt; [bug] quoted from someone", "> [feature] quoted",
])
async def test_tag_in_code_or_quotes_does_not_count(t, text):
    await t.ctx.ensure_bot_identity()
    assert t.triage.classify(f"{AT}\n{text}") == (True, None)


async def test_mention_in_code_or_quotes_does_not_count(t):
    await t.ctx.ensure_bot_identity()
    assert t.triage.classify(f"[bug] see `{AT}`") == (False, "bug")
    assert t.triage.classify(f"&gt; {AT} said\n[bug] here") == (False, "bug")


async def test_tags_outside_code_and_quotes_still_count(t):
    await t.ctx.ensure_bot_identity()
    assert t.triage.classify(f"&gt; earlier message\n{AT} [bug] real one, see `log`") == (True, "bug")
    assert t.triage.classify(f"```x``` then [FEATURE] {AT}") == (True, "feature")
    assert t.triage.classify(f"{AT} [feature] or [bug]?") == (True, "feature")  # the first tag wins


async def test_reports_are_forgotten_after_30_days(t):
    await report(t)
    await report(t, "[bug] two", ts="2.0")
    t.store.claim_report(REF, t.plane.project_id, "some-item")
    t.store._exec("UPDATE slack_reports SET created_at = created_at - 31 * 86400")
    await report(t, "[bug] new", ts="3.0")
    assert t.triage.prune() == 2
    assert t.store.get_report(REF) is None and t.store.get_report(f"T_TEST:{BUGS}:3.0") is not None


async def test_is_private_in_the_event(t):
    t.slack.private_channels.add(BUGS)
    await report(t)
    t.slack.errors["conversations.info"] = "missing_scope"
    t.store.add_triage_channel("G0OLDPRIV", created_by="U0ADMIN")
    t.store.add_triage_channel("C0PUBLIC", created_by="U0ADMIN")
    await report(t, "[bug] old private", channel="G0OLDPRIV", ts="4.0")
    await report(t, "[bug] public", channel="C0PUBLIC", ts="4.1")
    events = await feed_events(t)
    assert [(e["slack"]["channelName"], e["slack"]["isPrivate"]) for e in events] == [
        ("el-agente-benchmark", True), (None, True), (None, False)]


# ---- follow-ups (revision 5) -----------------------------------------------------------------

THREAD_REPLY = "1764800100.000200"
FREF = f"T_TEST:{BUGS}:{THREAD_REPLY}"


async def followup(h, text="it also fails on Firefox", *, ts=THREAD_REPLY, both_events=True, **kw) -> None:
    """A mention in the report's thread, delivered as Slack does: app_mention and message."""
    msg = message(f"{AT} {text}", ts=ts, thread_ts=kw.pop("thread_ts", TS), **kw)
    if both_events:
        await h.event({**msg, "type": "app_mention"})
    await h.event(msg)
    await h.settle()


async def link_report(h, ref=REF) -> dict:
    issue = item_for_report(h, by="bot", external_id=ref)
    await h.webhook(h.plane.webhook("issue", "created", h.plane.expanded(issue), actor="bot"), delivery="link-" + ref)
    await h.settle()
    return issue


def plane_comment(h, issue: dict, *, by: str, html="<p>Looking into it</p>", at: float | None = None, **extra) -> dict:
    comment = {
        "id": str(uuid.uuid4()), "issue": issue["id"], "project": h.plane.project_id, "comment_html": html,
        "external_source": None, "external_id": None, "actor": h.plane.uid(by), "created_by": h.plane.uid(by),
        "created_at": fake_plane.iso(time.time() if at is None else at), **extra,
    }
    h.plane.comments[comment["id"]] = comment
    return comment


async def answer(h, issue: dict, *, by: str = "bot", **kw) -> dict:
    comment = plane_comment(h, issue, by=by, **kw)
    await h.webhook(h.plane.webhook("issue_comment", "created", comment, actor=by), delivery="c-" + comment["id"])
    await h.settle()
    return comment


async def test_followup_before_the_report_is_linked(t):
    await report(t)
    await followup(t)  # no tag; Slack sends two events: one follow-up
    assert reactions(t) == [(BUGS, TS, "eyes"), (BUGS, THREAD_REPLY, "eyes")]
    _, event = await feed_events(t)
    assert event["key"] == f"slack.report:{FREF}" and event["ref"] == f"slack:{FREF}"
    assert event["slack"]["trigger"] == "followup" and event["slack"]["threadTs"] == TS
    assert event["followup"] == {"parentRef": f"slack:{REF}", "workItem": None}
    assert list(event)[-2:] == ["ref", "followup"]
    assert event["text"] == "@Plane it also fails on Firefox"
    # chatter without a mention in the report thread is nothing
    await t.event(message("thanks!", ts="1764800100.000300", thread_ts=TS))
    await t.settle()
    assert len(await feed_events(t)) == 2


async def test_followup_after_the_report_is_linked_names_the_work_item(t):
    await report(t)
    issue = await link_report(t)
    await followup(t, "[bug] and the logout button too")  # tagged: still a follow-up, one thread, one item
    _, event = [e for e in await feed_events(t) if e["type"] == "slack.report"]
    assert event["slack"]["trigger"] == "followup"
    assert event["followup"] == {"parentRef": f"slack:{REF}", "workItem": f"BRG-{issue['sequence_id']}"}
    assert t.store.get_report(FREF).trigger == "followup" and t.store.get_report(FREF).issue_id is None


async def test_followup_of_a_report_that_is_itself_a_thread_reply(t):
    # the root is no report; a tagged + mentioned reply starts a report in that thread
    await report(t, "how does this work?", ts="5.0", mention=False)
    await report(t, "[feature] bulk export", ts="5.1", thread_ts="5.0")
    await followup(t, "and CSV please", ts="5.2", thread_ts="5.0")
    reply, extra = await feed_events(t)
    assert reply["slack"]["trigger"] == "feature" and reply["slack"]["threadTs"] == "5.0"
    assert extra["slack"]["trigger"] == "followup"
    assert extra["followup"]["parentRef"] == f"slack:T_TEST:{BUGS}:5.1"


async def test_work_item_naming_a_followup_links_nothing(t):
    await report(t)
    await followup(t)
    await link_report(t, ref=FREF)
    assert cards(t) == [] and t.store.get_report(FREF).issue_id is None


async def test_followups_get_the_recorded_reaction_when_the_bot_comments_on_the_work_item(t):
    await report(t)
    await followup(t)  # before the link: waits too
    issue = await link_report(t)
    await followup(t, "second", ts="1764800100.000400")
    before, removed = len(reactions(t)), len(reactions(t, "reactions.remove"))
    # not an answer: a comment by someone else, one the bridge mirrored from Slack, the bot writing for a
    # Slack user, and a bot comment on another work item
    await answer(t, issue, by="alice")
    await answer(t, issue, external_source="slack", external_id=f"{BUGS}:1764800100.000500")
    await answer(t, issue, html="<p><strong>From Slack — Alice Able</strong></p><p>hi</p>")
    await answer(t, t.plane.add_issue("Other"))
    assert len(reactions(t)) == before and len(reactions(t, "reactions.remove")) == removed

    await answer(t, issue)  # Pockymoe's answer, as the bot
    assert sorted(reactions(t)[before:]) == [(BUGS, THREAD_REPLY, "memo"), (BUGS, "1764800100.000400", "memo")]
    assert sorted(reactions(t, "reactions.remove")[removed:]) == [
        (BUGS, THREAD_REPLY, "eyes"), (BUGS, "1764800100.000400", "eyes")]
    await answer(t, issue)  # once
    assert len(reactions(t)) == before + 2

    # a later follow-up waits for the next answer
    await followup(t, "third", ts="1764800100.000600")
    assert reactions(t)[-1] == (BUGS, "1764800100.000600", "eyes")
    await answer(t, issue, by="alice")
    assert reactions(t)[-1] == (BUGS, "1764800100.000600", "eyes")
    await answer(t, issue)
    assert reactions(t)[-1] == (BUGS, "1764800100.000600", "memo")


async def test_an_answer_made_before_the_followup_does_not_count(t):
    await report(t)
    issue = await link_report(t)
    await followup(t)
    await answer(t, issue, at=time.time() - 60)  # a late webhook of an older comment
    assert reactions(t)[-1] == (BUGS, THREAD_REPLY, "eyes")


async def test_the_followup_mirrored_into_plane_is_not_its_own_answer(t):
    await report(t)
    issue = await link_report(t)
    await followup(t)
    [mirrored] = [c for c in t.plane.comments.values() if c["issue"] == issue["id"]]  # thread sync
    await t.webhook(t.plane.webhook("issue_comment", "created", mirrored, actor="bot"), delivery="mirror")
    await t.settle()
    assert reactions(t)[-1] == (BUGS, THREAD_REPLY, "eyes")


async def test_triage_link_creators_answers_count(triage_settings, slack, plane):
    async for h in _harness(dataclasses.replace(triage_settings, triage_link_creators=("admin@example.com",)),
                            slack, plane):
        await report(h)
        issue = await link_report(h)
        await followup(h)
        await answer(h, issue, by="admin")
        assert reactions(h)[-1] == (BUGS, THREAD_REPLY, "memo")


async def test_sweep_marks_followups_whose_answer_webhook_was_missed(t):
    await report(t)
    issue = await link_report(t)
    await followup(t)
    plane_comment(t, issue, by="alice")  # no webhooks
    t.plane.requests.clear()
    assert await t.triage.sweep_followups(time.time()) == 0
    assert len(t.plane.requests) == 1  # the comments of the one work item with a waiting follow-up
    plane_comment(t, issue, by="bot", at=time.time() - 3600)  # older than the follow-up
    assert await t.triage.sweep_followups(time.time()) == 0
    plane_comment(t, issue, by="bot")
    await t.triage.sweep()
    await t.settle()
    assert reactions(t)[-1] == (BUGS, THREAD_REPLY, "memo")
    t.plane.requests.clear()
    await t.triage.sweep()
    assert t.plane.requests == []  # nothing waits: no Plane request at all


async def test_followups_count_toward_the_flood_limits(triage_settings, slack, plane):
    limited = dataclasses.replace(triage_settings, triage_reporter_limit=2)
    async for h in _harness(limited, slack, plane):
        await report(h)
        await followup(h, "one", ts="6.1")
        await followup(h, "two", ts="6.2")  # third message of the hour: dropped
        assert [r[1] for r in reactions(h)] == [TS, "6.1"]
        assert h.store.get_report(f"T_TEST:{BUGS}:6.2") is None and len(await feed_events(h)) == 2


async def test_followups_from_other_teams_are_ignored_and_pruned_with_reports(t):
    await report(t)
    await followup(t, "partner here", ts="6.5", user_team="T_PARTNER", team="T_PARTNER")
    assert t.store.get_report(f"T_TEST:{BUGS}:6.5") is None
    await followup(t)
    t.store._exec("UPDATE slack_reports SET created_at = created_at - 31 * 86400")
    assert t.triage.prune() == 2
    assert t.store._one("SELECT COUNT(*) AS n FROM slack_followups")["n"] == 0
    # with the report forgotten, a mention in its thread is nothing
    await followup(t, "still there?", ts="6.6")
    assert t.store.get_report(f"T_TEST:{BUGS}:6.6") is None


# ---- review follow-ups ----------------------------------------------------------------------

async def test_followup_answer_counts_only_when_its_thread_is_synced_with_the_parents_item(t):
    await report(t)
    mine = t.plane.add_issue("Picked by hand")
    t.store.link_thread(BUGS, TS, t.plane.project_id, mine["id"], sync=True)  # theirs wins over the report's item
    issue = await link_report(t)
    await followup(t)
    await answer(t, issue)
    assert reactions(t)[-1] == (BUGS, THREAD_REPLY, "eyes")  # the answer would not show in the thread
    t.store.link_thread(BUGS, TS, t.plane.project_id, issue["id"], sync=False)
    await answer(t, issue)
    assert reactions(t)[-1] == (BUGS, THREAD_REPLY, "eyes")  # linked, but sync off
    t.store.link_thread(BUGS, TS, t.plane.project_id, issue["id"], sync=True)
    await answer(t, issue)
    assert reactions(t)[-1] == (BUGS, THREAD_REPLY, "memo")


async def test_an_answer_a_few_seconds_early_still_counts(t):
    await report(t)
    issue = await link_report(t)
    await followup(t)
    await answer(t, issue, at=time.time() - 5)  # Plane's clock a little behind
    assert reactions(t)[-1] == (BUGS, THREAD_REPLY, "memo")


async def test_sweep_mirrors_a_missed_answer_into_the_thread_before_marking(t):
    await report(t)
    issue = await link_report(t)
    await followup(t)
    t.slack.errors["chat.postMessage"] = "channel_not_found"
    comment = plane_comment(t, issue, by="bot", html="<p>Fixed in 1.2</p>")  # its webhook was missed
    assert await t.triage.sweep_followups(time.time()) == 0  # cannot show it in the thread: not answered
    del t.slack.errors["chat.postMessage"]
    assert await t.triage.sweep_followups(time.time()) == 1
    post = [c for c in t.slack.of("chat.postMessage") if "Fixed in 1.2" in c.get("text", "")][-1]  # after the failed try
    assert post["channel"] == BUGS and post["thread_ts"] == TS
    assert [r.origin for r in t.store.messages_for_comment(comment["id"])] == ["plane"]
    assert reactions(t)[-1] == (BUGS, THREAD_REPLY, "memo")


async def test_a_followup_goes_to_the_linked_report_of_its_thread(t):
    await report(t, "[bug] first", ts="5.1", thread_ts="5.0")
    t.store.add_report(ref=f"T_TEST:{BUGS}:5.2", team_id="T_TEST", channel=BUGS, ts="5.2", thread_ts="5.0",
                       reporter="U0BOB", trigger="bug")  # a second report in the thread (a race)
    t.store.claim_report(f"T_TEST:{BUGS}:5.2", t.plane.project_id, "item")
    await followup(t, ts="5.3", thread_ts="5.0")
    event = (await feed_events(t))[-1]
    assert event["followup"]["parentRef"] == f"slack:T_TEST:{BUGS}:5.2"


async def test_the_followup_sweep_takes_turns_between_work_items(t):
    items = []
    for i in range(triage_mod.SWEEP_MAX_FOLLOWUP_ITEMS + 2):
        issue = t.plane.add_issue(f"Item {i}")
        ref, fref = f"T_TEST:{BUGS}:{i}.0", f"T_TEST:{BUGS}:{i}.1"
        t.store.add_report(ref=ref, team_id="T_TEST", channel=BUGS, ts=f"{i}.0", thread_ts=None, reporter="U0ALICE",
                           trigger="bug")
        t.store.claim_report(ref, t.plane.project_id, issue["id"])
        t.store.link_thread(BUGS, f"{i}.0", t.plane.project_id, issue["id"], sync=True)
        t.store.add_report(ref=fref, team_id="T_TEST", channel=BUGS, ts=f"{i}.1", thread_ts=f"{i}.0",
                           reporter="U0ALICE", trigger="followup", parent_ref=ref)
        items.append(issue["id"])
    read: set[str] = set()
    for _ in range(2):  # never answered: the first ten must not keep the last two out
        t.plane.requests.clear()
        await t.triage.sweep_followups(time.time())
        got = {i for i in items if any(i in r[1] for r in t.plane.requests)}
        assert len(got) == triage_mod.SWEEP_MAX_FOLLOWUP_ITEMS
        read |= got
    assert read == set(items)


async def test_mentions_need_the_bot_id_and_block_quotes_and_edits_do_not_count(t):
    await t.ctx.ensure_bot_identity()
    assert t.triage.classify(f"{AT} hello\n>>> [bug] quoted\nand more") == (True, None)
    assert t.triage.classify(f"[bug] see\n&gt;&gt;&gt; {AT} said so") == (False, "bug")
    t.ctx.bot_user_id = None
    assert t.triage.classify(f"{AT} [bug] x") == (False, "bug")  # unknown bot: no mention counts
    await report(t)  # on a message the bridge resolves its identity first
    assert reactions(t) == [(BUGS, TS, "eyes")]
    await report(t, "[bug] edited", ts="2.0", edited={"user": "U0ALICE", "ts": "700.0"})
    assert len(reactions(t)) == 1  # edited more than 10 minutes after posting


async def test_an_edit_soon_after_posting_that_adds_the_mention_is_a_report(t):
    posted = "1764800000.000100"
    await report(t, "[bug] archive limit too low", mention=False, ts=posted)  # no mention yet: nothing
    assert reactions(t) == []
    # Slack sends message_changed and, for the added mention, an app_mention carrying `edited`
    await t.event({"type": "message", "subtype": "message_changed", "channel": BUGS, "ts": "1764800050.000200",
                   "message": {"user": "U0ALICE", "team": "T_TEST", "text": f"[bug] archive limit too low {AT}",
                               "ts": posted, "edited": {"user": "U0ALICE", "ts": "1764800050.000000"}},
                   "previous_message": {"user": "U0ALICE", "text": "[bug] archive limit too low", "ts": posted}})
    await t.event({**message(f"[bug] archive limit too low {AT}", ts=posted,
                             edited={"user": "U0ALICE", "ts": "1764800050.000000"}), "type": "app_mention"})
    await t.settle()
    assert reactions(t) == [(BUGS, posted, "eyes")]
    [event] = await feed_events(t)
    assert event["slack"]["trigger"] == "bug" and event["slack"]["ts"] == posted


async def test_an_edit_soon_after_posting_that_adds_the_tag_is_a_report(t):
    posted = "1764800000.000100"
    await report(t, "the export hangs", ts=posted)  # mention, no tag: nothing
    await t.event({"type": "message", "subtype": "message_changed", "channel": BUGS, "ts": "1764800300.000200",
                   "message": {"user": "U0ALICE", "team": "T_TEST", "text": f"{AT} [feature] export to Parquet",
                               "ts": posted},
                   "previous_message": {"user": "U0ALICE", "text": f"{AT} the export hangs", "ts": posted}})
    await t.settle()
    assert reactions(t) == [(BUGS, posted, "eyes")]
    [event] = await feed_events(t)
    assert event["slack"]["trigger"] == "feature"


async def test_unfurls_and_edits_of_other_peoples_or_bot_messages_are_no_report(t):
    posted = "1764800000.000100"
    same = {"user": "U0ALICE", "text": f"{AT} [bug] x", "ts": posted}
    await t.event({"type": "message", "subtype": "message_changed", "channel": BUGS, "ts": "1764800010.0",
                   "message": same, "previous_message": same})  # unfurl: text unchanged
    await t.event({"type": "message", "subtype": "message_changed", "channel": BUGS, "ts": "1764800010.0",
                   "message": {**same, "ts": "1764800000.000200", "bot_id": "B0OTHER"},
                   "previous_message": {"user": "U0ALICE", "text": "x", "ts": "1764800000.000200"}})
    await t.event({"type": "message", "subtype": "message_changed", "channel": "C0OTHER", "ts": "1764800010.0",
                   "message": {**same, "ts": "1764800000.000300"},
                   "previous_message": {"user": "U0ALICE", "text": "x", "ts": "1764800000.000300"}})
    # an edit whose author's team is unknown (maybe another team in a Slack Connect channel)
    await t.event({"type": "message", "subtype": "message_changed", "channel": BUGS, "ts": "1764800010.0",
                   "message": {"user": "U0ALICE", "text": f"{AT} [bug] y", "ts": "1764800000.000400"},
                   "previous_message": {"user": "U0ALICE", "text": "y", "ts": "1764800000.000400"}})
    await t.settle()
    assert reactions(t) == [] and await feed_events(t) == []


# ---- TRIAGE_FOLLOWUPS off (the default) -------------------------------------------------------

@pytest_asyncio.fixture
async def off(triage_settings, slack, plane):
    slack.add_user(BOT_USER, "Plane", None, is_bot=True)
    async for harness in _harness(dataclasses.replace(triage_settings, triage_followups=False), slack, plane):
        yield harness


def test_followups_are_off_by_default(settings):
    assert settings.triage_followups is False


async def test_followups_off_mentions_in_a_report_thread_are_ordinary_replies(off):
    await report(off)
    issue = await link_report(off)
    await followup(off)  # mention, no tag
    await followup(off, "[bug] and logout too", ts="1764800100.000400")  # tagged: one thread, one work item
    assert reactions(off) == [(BUGS, TS, "eyes"), (BUGS, TS, "memo")]
    assert [e["slack"]["trigger"] for e in await feed_events(off) if e["type"] == "slack.report"] == ["bug"]
    assert off.store.get_report(FREF) is None
    assert off.store._one("SELECT COUNT(*) AS n FROM slack_followups")["n"] == 0
    # they still sync into the work item as replies
    texts = [c["comment_html"] for c in off.plane.comments.values() if c["issue"] == issue["id"]]
    assert len(texts) == 2 and any("Firefox" in x for x in texts)


async def test_followups_off_before_the_link_and_new_reports_elsewhere_still_work(off):
    await report(off)
    await followup(off, "[feature] also this")  # unlinked report thread: still ignored
    await report(off, "[feature] bulk export", ts="5.1", thread_ts="5.0")  # a thread without a report
    events = [e for e in await feed_events(off) if e["type"] == "slack.report"]
    assert [e["slack"]["trigger"] for e in events] == ["bug", "feature"] and "followup" not in events[1]
    assert reactions(off) == [(BUGS, TS, "eyes"), (BUGS, "5.1", "eyes")]
