"""Slack bug triage: detection, the slack.report feed event (FEED.md revision 4) and link-back."""
from __future__ import annotations

import dataclasses
import json

import httpx
import pytest
import pytest_asyncio

from bridge import triage as triage_mod
from bridge.main import create_app

from . import slack_sim
from .conftest import BOT_ID, BOT_USER, Harness

TOKEN = "t" * 20 + "-feed-token-0123456789AB"
AUTH = {"Authorization": f"Bearer {TOKEN}"}
BUGS = "C0BUGS"
TS = "1764800000.123456"
REF = f"T_TEST:{BUGS}:{TS}"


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
        settings, triage_channels=(BUGS,), pockymoe_feed_token=TOKEN, triage_link_check_seconds=0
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


async def report(h, text="Login fails [bug]", **kw) -> None:
    await h.event(message(text, **kw))
    await h.settle()


def reactions(h, method="reactions.add") -> list[tuple[str, str, str]]:
    return [(c["channel"], c["timestamp"], c["name"]) for c in h.slack.of(method)]


# ---- detection ----------------------------------------------------------------------------

async def test_bug_tag_is_reported_with_the_seen_reaction_and_the_exact_feed_event(t):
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
            "trigger": "bug_tag",
        },
        "reporter": {
            "slackUserId": "U0ALICE",
            "name": "Alice Able",
            "planeMemberId": t.plane.uid("alice"),
            "email": "alice@example.com",
        },
        "text": "Login fails on Safari [BUG] — see the log (https://x.example/a)",
        "ref": f"slack:{REF}",
    }
    assert list(event) == ["id", "key", "type", "occurredAt", "origin", "enrichment", "slack", "reporter", "text", "ref"]
    assert t.store.get_report(REF).trigger == "bug_tag"


async def test_mention_is_one_report_although_slack_sends_two_events(t):
    text = f"<@{BOT_USER}> the export hangs"
    await t.event({**message(text), "type": "app_mention"})
    await t.event(message(text))
    await t.settle()
    assert reactions(t) == [(BUGS, TS, "eyes")]
    [event] = await feed_events(t)
    assert event["slack"]["trigger"] == "mention" and event["text"] == "@Plane the export hangs"


async def test_reporter_without_a_mapping_has_null_plane_fields(t):
    await report(t, "[bug] crash", user="U0GUEST")
    [event] = await feed_events(t)
    assert event["reporter"] == {"slackUserId": "U0GUEST", "name": "Gus Guest", "planeMemberId": None, "email": None}


async def test_ignored_messages(t):
    await report(t, "just chatting")  # no tag, no mention
    await report(t, "[bug] from a bot", ts="1.1", bot_id="B0OTHER")
    await report(t, "[bug] from us", ts="1.2", user=BOT_USER, bot_id=BOT_ID)
    await report(t, "[bug] elsewhere", ts="1.3", channel="C0OTHER")
    await report(t, "[bug] joined", ts="1.4", subtype="channel_join")
    # an edit that adds the tag creates nothing
    await t.event({"type": "message", "subtype": "message_changed", "channel": BUGS, "ts": "1.6",
                   "message": {"user": "U0ALICE", "text": "[bug] now tagged", "ts": "1.5"},
                   "previous_message": {"user": "U0ALICE", "text": "untagged", "ts": "1.5"}})
    await t.settle()
    assert reactions(t) == [] and await feed_events(t) == []


async def test_duplicates_and_edits_create_no_second_report(t):
    await report(t)
    await t.event(message("Login fails [bug]"), retry=1)  # a redelivery under a new event id
    await t.event({"type": "message", "subtype": "message_changed", "channel": BUGS, "ts": "2.0",
                   "message": {"user": "U0ALICE", "text": "Login fails badly [bug]", "ts": TS},
                   "previous_message": {"user": "U0ALICE", "text": "Login fails [bug]", "ts": TS}})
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
    await h.event(message("[bug] nothing configured"))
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
    "use the `[bug]` tag", "```\n[bug] example\n```", "&gt; [bug] quoted from someone", "> [bug] quoted",
    f"see `<@{BOT_USER}>`",
])
def test_bug_tag_in_code_or_quotes_is_not_a_report(t, text):
    assert t.triage.trigger(text) is None


def test_bug_tag_outside_code_and_quotes_still_counts(t):
    assert t.triage.trigger("&gt; earlier message\n[bug] real one, see `log`") == "bug_tag"
    assert t.triage.trigger("```x``` then [BUG]") == "bug_tag"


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
