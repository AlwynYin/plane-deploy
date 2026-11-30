"""Comment sync must never echo: Slack -> Plane -> Slack or Plane -> Slack -> Plane."""
from .conftest import BOT_ID, BOT_USER

CH = "C0THREAD"
ROOT = "1700000100.000100"


def reply(ts: str, text: str, user: str = "U0BOB", **extra) -> dict:
    return {"type": "message", "channel": CH, "user": user, "text": text, "ts": ts, "thread_ts": ROOT,
            "channel_type": "channel", **extra}


async def linked(h, sync=True) -> dict:
    issue = h.plane.add_issue("Synced item")
    h.store.link_thread(CH, ROOT, h.plane.project_id, issue["id"], sync=sync)
    return issue


async def test_slack_reply_becomes_tagged_plane_comment(h):
    issue = await linked(h)
    await h.event(reply("1700000200.000200", "hello *there*"))
    await h.settle()
    [comment] = h.plane.comments.values()
    assert comment["issue"] == issue["id"]
    assert comment["external_source"] == "slack"
    assert comment["external_id"] == f"{CH}:1700000200.000200"
    # Bob has no personal token: written by the bot, saying who it was in Slack
    assert comment["comment_html"].startswith("<p><strong>From Slack — Bob Baker</strong></p>")
    assert "<strong>there</strong>" in comment["comment_html"]
    ref = h.store.comment_for_message(CH, "1700000200.000200")
    assert ref.plane_comment_id == comment["id"] and ref.origin == "slack" and ref.via == "bot"


async def test_webhook_for_bridge_created_comment_is_not_posted_back(h):
    await linked(h)
    await h.event(reply("1700000200.000200", "from slack"))
    await h.settle()
    [comment] = h.plane.comments.values()
    before = len(h.slack.of("chat.postMessage"))
    resp = await h.webhook(h.plane.webhook("issue_comment", "created", comment, actor="bot"), delivery="d-1")
    assert resp.status_code == 200
    await h.settle()
    assert len(h.slack.of("chat.postMessage")) == before


async def test_webhook_wins_race_before_mapping_is_stored(h):
    """Plane can deliver the webhook before the bridge has written its DB row;
    the external_source/external_id in the payload alone must stop the echo."""
    issue = await linked(h)
    comment = {"id": "11111111-2222-3333-4444-555555555555", "issue": issue["id"], "project": h.plane.project_id,
               "comment_html": "<p>x</p>", "external_source": "slack", "external_id": f"{CH}:1700000300.000300",
               "actor": h.plane.uid("bot"), "created_by": h.plane.uid("bot")}
    assert h.store.messages_for_comment(comment["id"]) == []
    await h.webhook(h.plane.webhook("issue_comment", "created", comment, actor="bot"), delivery="d-2")
    await h.settle()
    assert h.slack.of("chat.postMessage") == []


async def test_mapping_alone_stops_echo_when_payload_has_no_external_id(h):
    issue = await linked(h)
    h.store.map_comment("c-known", CH, "1700000400.000400", project_id=h.plane.project_id, issue_id=issue["id"],
                        origin="slack", via="bot")
    comment = {"id": "c-known", "issue": issue["id"], "project": h.plane.project_id, "comment_html": "<p>x</p>",
               "external_source": None, "external_id": None, "actor": h.plane.uid("bot")}
    await h.webhook(h.plane.webhook("issue_comment", "updated", comment, actor="bot", field="comment_html",
                                    old="<p>w</p>", new="<p>x</p>"), delivery="d-3")
    await h.settle()
    assert h.slack.of("chat.postMessage") == [] and h.slack.of("chat.update") == []


async def test_plane_comment_is_mirrored_once_and_its_echo_is_ignored(h):
    issue = await linked(h)
    comment = {"id": "aaaaaaaa-0000-0000-0000-000000000001", "issue": issue["id"], "project": h.plane.project_id,
               "comment_html": "<p>written in <strong>Plane</strong></p>", "external_source": None,
               "external_id": None, "actor": h.plane.uid("alice"), "created_by": h.plane.uid("alice")}
    await h.webhook(h.plane.webhook("issue_comment", "created", comment, actor="alice"), delivery="d-4")
    await h.settle()
    [post] = h.slack.of("chat.postMessage")
    assert post["channel"] == CH and post["thread_ts"] == ROOT
    assert post["text"] == "*Alice Able* commented:\nwritten in *Plane*"
    [ref] = h.store.messages_for_comment(comment["id"])
    assert ref.origin == "plane"

    # Slack now delivers the bot's own message as an event: it must not become a Plane comment.
    await h.event({"type": "message", "channel": CH, "user": BOT_USER, "bot_id": BOT_ID, "text": post["text"],
                   "ts": ref.ts, "thread_ts": ROOT})
    await h.event({"type": "message", "subtype": "bot_message", "channel": CH, "bot_id": BOT_ID,
                   "text": post["text"], "ts": ref.ts, "thread_ts": ROOT})
    await h.settle()
    assert h.plane.comments == {}
    assert h.plane.calls("POST", r"/comments/$") == []


async def test_edit_of_mirrored_plane_comment_does_not_patch_plane(h):
    issue = await linked(h)
    comment = {"id": "aaaaaaaa-0000-0000-0000-000000000002", "issue": issue["id"], "project": h.plane.project_id,
               "comment_html": "<p>v1</p>", "external_source": None, "external_id": None,
               "actor": h.plane.uid("alice")}
    await h.webhook(h.plane.webhook("issue_comment", "created", comment, actor="alice"), delivery="d-5")
    await h.settle()
    [ref] = h.store.messages_for_comment(comment["id"])
    comment["comment_html"] = "<p>v2</p>"
    await h.webhook(h.plane.webhook("issue_comment", "updated", comment, actor="alice", field="comment_html",
                                    old="<p>v1</p>", new="<p>v2</p>"), delivery="d-6")
    await h.settle()
    [update] = h.slack.of("chat.update")
    assert update["ts"] == ref.ts and update["text"].endswith("v2")
    # Slack reports the bot's edit as message_changed; nothing may flow back to Plane.
    await h.event({"type": "message", "subtype": "message_changed", "channel": CH,
                   "message": {"user": BOT_USER, "bot_id": BOT_ID, "ts": ref.ts, "text": update["text"], "thread_ts": ROOT},
                   "previous_message": {"user": BOT_USER, "bot_id": BOT_ID, "ts": ref.ts, "text": "old", "thread_ts": ROOT}})
    await h.settle()
    assert h.plane.calls("PATCH", r"/comments/") == []


async def test_slack_edit_and_delete_follow_the_mapping(h):
    await linked(h)
    ts = "1700000500.000500"
    await h.event(reply(ts, "first"))
    await h.settle()
    [comment] = list(h.plane.comments.values())
    await h.event({"type": "message", "subtype": "message_changed", "channel": CH,
                   "message": {"user": "U0BOB", "ts": ts, "text": "second", "thread_ts": ROOT},
                   "previous_message": {"user": "U0BOB", "ts": ts, "text": "first", "thread_ts": ROOT}})
    await h.settle()
    assert "second" in h.plane.comments[comment["id"]]["comment_html"]
    assert h.plane.comments[comment["id"]]["comment_html"].startswith("<p><strong>From Slack — Bob Baker</strong></p>")
    # an unfurl-only change (same text) is not an edit
    patches = len(h.plane.calls("PATCH", r"/comments/"))
    await h.event({"type": "message", "subtype": "message_changed", "channel": CH,
                   "message": {"user": "U0BOB", "ts": ts, "text": "second", "thread_ts": ROOT, "attachments": [{}]},
                   "previous_message": {"user": "U0BOB", "ts": ts, "text": "second", "thread_ts": ROOT}})
    await h.settle()
    assert len(h.plane.calls("PATCH", r"/comments/")) == patches
    await h.event({"type": "message", "subtype": "message_deleted", "channel": CH, "deleted_ts": ts,
                   "previous_message": {"user": "U0BOB", "ts": ts, "text": "second", "thread_ts": ROOT}})
    await h.settle()
    assert h.plane.comments == {}
    assert h.store.comment_for_message(CH, ts) is None


async def test_no_sync_without_link_or_when_sync_is_off(h):
    await linked(h, sync=False)
    await h.event(reply("1700000600.000600", "linked but not synced"))
    await h.event({"type": "message", "channel": "C0OTHER", "user": "U0BOB", "text": "elsewhere",
                   "ts": "1700000700.000700", "thread_ts": "1700000650.000650"})
    await h.event({"type": "message", "channel": CH, "user": "U0BOB", "text": "top-level", "ts": "1700000800.000800"})
    await h.settle()
    assert h.plane.comments == {}


async def test_personal_token_writes_as_the_user_without_attribution(h):
    await linked(h)
    h.store.set_token("U0ALICE", "alice-key", h.plane.uid("alice"))
    await h.event(reply("1700000900.000900", "as myself", user="U0ALICE"))
    await h.settle()
    [comment] = h.plane.comments.values()
    assert comment["actor"] == h.plane.uid("alice")
    assert comment["comment_html"] == "<p>as myself</p>"
    assert h.store.comment_for_message(CH, "1700000900.000900").via == "U0ALICE"


# ---- the guards themselves (independent of Bolt's own self-event filter) ----

async def test_is_own_slack_message_recognises_every_shape_of_our_posts(h):
    await h.ctx.ensure_bot_identity()
    own = h.ctx.is_own_slack_message
    assert own({"user": BOT_USER, "text": "x"})
    assert own({"user": BOT_USER, "bot_id": BOT_ID, "text": "x"})
    assert own({"subtype": "bot_message", "bot_id": BOT_ID, "text": "x"})
    assert own({"user": "U0SOMEONE", "bot_id": BOT_ID})  # posted with our bot id under any user
    assert not own({"user": "U0BOB", "text": "x"})
    assert not own({"subtype": "bot_message", "bot_id": "B0OTHERAPP", "text": "x"})
    assert not own({"user": "U0BOB", "bot_id": "B0OTHERAPP"})


def test_is_bridge_comment_reads_the_external_markers():
    from bridge.service import is_bridge_comment, slack_external_id

    assert slack_external_id("C123", "1700000000.000100") == "C123:1700000000.000100"
    assert is_bridge_comment({"external_source": "slack", "external_id": "C123:1700000000.000100"})
    assert is_bridge_comment({"external_source": "slack", "external_id": "G0PRIVATE:1.2"})
    assert not is_bridge_comment({"external_source": "github", "external_id": "C123:1700000000.000100"})
    assert not is_bridge_comment({"external_source": "slack", "external_id": None})
    assert not is_bridge_comment({"external_source": "slack", "external_id": "something-else"})
    assert not is_bridge_comment({"external_source": None, "external_id": None})
    assert not is_bridge_comment({})


async def test_other_bots_replies_are_not_mirrored(h):
    await linked(h)
    await h.event(reply("1700001100.000100", "automated noise", user="U0CIBOT", bot_id="B0OTHERAPP"))
    await h.settle()
    assert h.plane.comments == {}
