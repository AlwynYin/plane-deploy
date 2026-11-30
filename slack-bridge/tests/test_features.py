"""Feature flows through the real handlers (stub Slack, in-memory Plane)."""
import json

from bridge import blocks

from . import slack_sim
from .conftest import BOT_USER

CH = "C0PROJ"


def texts(view_or_blocks) -> str:
    return json.dumps(view_or_blocks, ensure_ascii=False)


def block_ids(view: dict) -> list[str]:
    return [b.get("block_id", "") for b in view["blocks"]]


async def open_create(h, user="U0ALICE", channel="C1") -> dict:
    await h.command("", user, channel)
    await h.settle()
    return h.slack.of("views.open")[-1]["view"]


# ---- 1. /plane ------------------------------------------------------------

async def test_plane_command_opens_create_modal_with_project_fields(h):
    view = await open_create(h)
    assert view["callback_id"] == "create_work_item" and view["title"]["text"] == "Create work item"
    ids = [i.split("__")[0] for i in block_ids(view)]
    # single project: preselected, so the dependent fields are already there
    for name in ("project", "add_as", "title", "description", "state", "priority", "assignees", "labels"):
        assert name in ids, name
    assert "sync" not in ids  # only the message shortcut offers thread sync
    state_block = next(b for b in view["blocks"] if b.get("block_id", "").startswith("state__"))
    assert [o["text"]["text"] for o in state_block["element"]["options"]] == ["Todo", "In Progress", "Done"]
    assert state_block["element"]["initial_option"]["text"]["text"] == "Todo"  # project default state


async def test_unmapped_user_gets_an_explanation_instead_of_the_modal(h):
    await h.command("", "U0GUEST")
    await h.settle()
    [opened] = h.slack.of("views.open")
    assert "callback_id" not in opened["view"]
    assert "not mapped to a Plane member" in texts(opened["view"])


async def test_changing_add_as_to_intake_swaps_the_dependent_fields(h):
    view = await open_create(h)
    current = slack_sim.filled_view(view, {"add_as": "intake", "title": "keep me"})
    await h.interact(slack_sim.block_action("add_as_select", user_id="U0ALICE", view=current, action_type="radio_buttons"))
    await h.settle()
    [update] = h.slack.of("views.update")
    assert update["view_id"] == current["id"]
    ids = [i.split("__")[0] for i in block_ids(update["view"])]
    assert "priority" in ids and "state" not in ids and "assignees" not in ids and "labels" not in ids
    title = next(b for b in update["view"]["blocks"] if b.get("block_id") == "title")
    assert title["element"]["initial_value"] == "keep me"


async def test_create_submit_writes_all_fields_to_plane_as_bot_with_attribution(h):
    view = await open_create(h, user="U0BOB", channel=CH)
    submitted = slack_sim.filled_view(view, {
        "title": "Printer on fire", "description": "It *burns*", "state": h.plane.state("In Progress")["id"],
        "priority": "urgent", "assignees": [h.plane.uid("alice")], "labels": [h.plane.labels[0]["id"]],
    })
    resp = await h.interact(slack_sim.view_submission(submitted, user_id="U0BOB"))
    assert resp.status_code == 200
    await h.settle()
    [issue] = h.plane.issues.values()
    assert issue["name"] == "Printer on fire" and issue["priority"] == "urgent"
    assert issue["state"] == h.plane.state("In Progress")["id"]
    assert issue["assignees"] == [h.plane.uid("alice")] and issue["labels"] == [h.plane.labels[0]["id"]]
    assert issue["description_html"] == "<div><p><strong>From Slack — Bob Baker</strong></p><p>It <strong>burns</strong></p></div>"
    assert issue["created_by"] == h.plane.uid("bot")
    [eph] = h.slack.of("chat.postEphemeral")
    assert eph["channel"] == CH and eph["user"] == "U0BOB" and "BRG-1" in texts(eph["blocks"])


async def test_create_submit_with_personal_token_is_authored_by_the_user(h):
    h.store.set_token("U0ALICE", "alice-key", h.plane.uid("alice"))
    view = await open_create(h)
    await h.interact(slack_sim.view_submission(slack_sim.filled_view(view, {"title": "Mine", "description": "d"}), user_id="U0ALICE"))
    await h.settle()
    [issue] = h.plane.issues.values()
    assert issue["created_by"] == h.plane.uid("alice") and issue["description_html"] == "<p>d</p>"


async def test_create_as_intake_uses_the_intake_endpoint(h):
    view = await open_create(h)
    current = slack_sim.filled_view(view, {"add_as": "intake"})
    await h.interact(slack_sim.block_action("add_as_select", user_id="U0ALICE", view=current, action_type="radio_buttons"))
    await h.settle()
    intake_view = dict(h.slack.of("views.update")[-1]["view"], id=current["id"])
    await h.interact(slack_sim.view_submission(
        slack_sim.filled_view(intake_view, {"title": "Triage me", "priority": "low"}), user_id="U0ALICE"))
    await h.settle()
    [(_, _, body, _)] = h.plane.calls("POST", r"/intake-issues/$")
    assert body["issue"]["name"] == "Triage me" and body["issue"]["priority"] == "low"
    assert h.plane.calls("POST", r"/work-items/$") == []
    card = texts(h.slack.of("chat.postEphemeral")[-1]["blocks"])
    assert "intake item" in card and "Triage" in card and "/intake/" in card
    assert "assign_to_me" not in card  # pending intake items cannot be edited through the API


async def test_create_submit_requires_title(h):
    view = await open_create(h)
    resp = await h.interact(slack_sim.view_submission(slack_sim.filled_view(view, {"title": "  "}), user_id="U0ALICE"))
    assert resp.json() == {"response_action": "errors", "errors": {"title": "Enter a title."}}
    assert h.plane.issues == {}


async def test_user_outside_the_project_cannot_create_through_the_bot(h):
    h.plane.project_member_keys.discard("bob")
    view = await open_create(h, user="U0BOB", channel=CH)
    assert "not a member of this project" in texts(view)
    await h.interact(slack_sim.view_submission(slack_sim.filled_view(view, {"title": "sneaky"}), user_id="U0BOB"))
    await h.settle()
    assert h.plane.issues == {}
    assert "not a member of this project" in h.slack.of("chat.postEphemeral")[-1]["text"]


async def test_item_created_by_the_bot_is_credited_to_the_slack_user(h):
    h.store.save_project_channel(h.plane.project_id, CH, {"on_created": True})
    issue = h.plane.add_issue("Made in Slack", created_by=h.plane.uid("bot"),
                              description_html="<div><p><strong>From Slack — Bob Baker</strong></p><p>body</p></div>")
    await h.webhook(h.plane.webhook("issue", "created", h.plane.expanded(issue), actor="bot"), delivery="credit-1")
    other = h.plane.add_issue("Made in Plane", description_html="<p><strong>From Slack — Mallory</strong></p>")
    await h.webhook(h.plane.webhook("issue", "created", h.plane.expanded(other), actor="alice"), delivery="credit-2")
    await h.settle()
    first, second = [p["text"] for p in h.slack.of("chat.postMessage")]
    assert first.startswith("*Bob Baker (via Slack)* created")
    assert second.startswith("*Alice Able* created")  # the line only counts when the bot wrote it


# ---- 2. shortcut: create from message --------------------------------------

async def test_message_shortcut_prefills_and_links_thread_with_sync(h):
    message = {"type": "message", "user": "U0BOB", "ts": "1700001000.000100",
               "text": "Login page is broken for <@U0ALICE>\nsee <https://example.com/x|the report> &amp; fix"}
    await h.interact(slack_sim.message_shortcut("plane_create_work_item", user_id="U0ALICE", channel=CH, message=message))
    await h.settle()
    view = h.slack.of("views.open")[-1]["view"]
    title = next(b for b in view["blocks"] if b.get("block_id") == "title")["element"]["initial_value"]
    desc = next(b for b in view["blocks"] if b.get("block_id") == "description")["element"]["initial_value"]
    assert title == "Login page is broken for @Alice Able"
    assert desc == "Login page is broken for @Alice Able\nsee the report (https://example.com/x) & fix"
    assert "sync" in block_ids(view)

    await h.interact(slack_sim.view_submission(slack_sim.filled_view(view, {"sync": ["sync"]}), user_id="U0ALICE"))
    await h.settle()
    [issue] = h.plane.issues.values()
    [card] = h.slack.of("chat.postMessage")
    assert card["channel"] == CH and card["thread_ts"] == "1700001000.000100"
    body = texts(card["blocks"])
    assert "BRG-1" in body and "Todo" in body and "Thread sync is on" in body
    for action in ("view_in_plane", "assign_to_me", "edit_work_item"):
        assert action in body
    link = h.store.get_link(CH, "1700001000.000100")
    assert link.issue_id == issue["id"] and link.sync is True and link.card_ts is not None


async def test_shortcut_in_channel_without_the_app_reports_and_does_not_link(h):
    message = {"type": "message", "user": "U0BOB", "ts": "1700001000.000100", "text": "hi"}
    await h.interact(slack_sim.message_shortcut("plane_create_work_item", user_id="U0ALICE", channel=CH, message=message))
    await h.settle()
    view = h.slack.of("views.open")[-1]["view"]
    h.slack.errors["chat.postMessage"] = "not_in_channel"
    await h.interact(slack_sim.view_submission(slack_sim.filled_view(view), user_id="U0ALICE"))
    await h.settle()
    assert len(h.plane.issues) == 1  # the item exists; the user is told the thread is not linked
    assert h.store.get_link(CH, "1700001000.000100") is None


# ---- 3. shortcut: link existing --------------------------------------------

async def test_link_shortcut_search_and_link(h):
    issue = h.plane.add_issue("Payment webhook retries")
    h.plane.add_issue("Unrelated")
    message = {"type": "message", "user": "U0BOB", "ts": "1700002000.000100", "text": "about payments",
               "thread_ts": "1700001999.000100"}
    await h.interact(slack_sim.message_shortcut("plane_link_work_item", user_id="U0ALICE", channel=CH, message=message))
    await h.settle()
    view = h.slack.of("views.open")[-1]["view"]
    select = next(b for b in view["blocks"] if b.get("block_id") == "work_item")["element"]
    assert select["type"] == "external_select" and select["min_query_length"] >= 2

    by_title = await h.interact(slack_sim.block_suggestion("work_item_search", user_id="U0ALICE", value="payment"))
    [opt] = by_title.json()["options"]
    assert opt["text"]["text"] == "BRG-1 Payment webhook retries"
    assert opt["value"] == f"{h.plane.project_id}:{issue['id']}"
    by_ident = await h.interact(slack_sim.block_suggestion("work_item_search", user_id="U0ALICE", value="brg-1"))
    assert [o["value"] for o in by_ident.json()["options"]] == [opt["value"]]
    assert h.plane.calls("GET", r"/work-items/BRG-1/$")  # identifier lookup, not a title search

    await h.interact(slack_sim.view_submission(slack_sim.filled_view(view, {"work_item": opt["value"]}), user_id="U0ALICE"))
    await h.settle()
    link = h.store.get_link(CH, "1700001999.000100")  # the thread root, not the reply the shortcut was used on
    assert link.issue_id == issue["id"] and link.sync is False
    [card] = h.slack.of("chat.postMessage")
    assert card["thread_ts"] == "1700001999.000100" and "Linked to this thread" in texts(card["blocks"])


async def test_search_is_debounced_and_short_queries_never_reach_plane(h):
    import asyncio
    h.plane.add_issue("Payment webhook retries")
    short = await h.interact(slack_sim.block_suggestion("work_item_search", user_id="U0ALICE", value="p"))
    assert short.json()["options"] == []
    # a burst of keystrokes: only the last query is sent to Plane
    burst = await asyncio.gather(*[
        h.interact(slack_sim.block_suggestion("work_item_search", user_id="U0ALICE", value=q))
        for q in ("pa", "pay", "paym", "payment")
    ])
    assert [len(r.json()["options"]) for r in burst] == [0, 0, 0, 1]
    assert len(h.plane.calls("GET", r"/work-items/search/")) == 1
    again = await h.interact(slack_sim.block_suggestion("work_item_search", user_id="U0ALICE", value="payment"))
    assert len(again.json()["options"]) == 1
    assert len(h.plane.calls("GET", r"/work-items/search/")) == 1  # served from the short-lived cache


# ---- 4. field changes in linked threads ------------------------------------

async def test_field_changes_appear_in_synced_threads_with_both_field_namings(h):
    issue = h.plane.add_issue("Synced")
    h.store.link_thread(CH, "1700003000.000100", h.plane.project_id, issue["id"], sync=True, card_ts="1700003000.000200")
    todo, doing = h.plane.state("Todo")["id"], h.plane.state("In Progress")["id"]
    issue["state"] = doing
    data = h.plane.expanded(issue)
    await h.webhook(h.plane.webhook("issue", "updated", data, actor="alice", field="state_id", old=todo, new=doing), delivery="f1")
    await h.webhook(h.plane.webhook("issue", "updated", data, actor="alice", field="assignees", old=[], new=[h.plane.uid("bob")]), delivery="f2")
    await h.webhook(h.plane.webhook("issue", "updated", data, actor="alice", field="priority", old="none", new="high"), delivery="f3")
    await h.webhook(h.plane.webhook("issue", "updated", data, actor="alice", field="label_ids", old=[h.plane.labels[0]["id"]], new=[]), delivery="f4")
    await h.webhook(h.plane.webhook("issue", "updated", data, actor="alice", field="target_date", old=None, new="2026-12-24"), delivery="f5")
    await h.webhook(h.plane.webhook("issue", "updated", data, actor="alice", field="sort_order", old=1, new=2), delivery="f6")
    await h.settle()
    lines = [p["text"] for p in h.slack.of("chat.postMessage")]
    assert lines == [
        "State changed from *Todo* to *In Progress* by Alice Able",
        "Assignees changed by Alice Able: added *Bob Baker*",
        "Priority changed from *None* to *High* by Alice Able",
        "Labels changed by Alice Able: removed *bug*",
        "Due date set to *2026-12-24* by Alice Able",
    ]
    assert all(p["thread_ts"] == "1700003000.000100" for p in h.slack.of("chat.postMessage"))
    updates = h.slack.of("chat.update")  # the thread card follows the work item
    assert updates and all(u["ts"] == "1700003000.000200" and "In Progress" in texts(u["blocks"]) for u in updates)


# ---- 5. project -> channel notifications -----------------------------------

async def add_mapping(h, **toggles) -> None:
    base = {"on_created": True, "on_state": True, "on_comment": True, "on_done": True}
    base.update(toggles)
    h.store.save_project_channel(h.plane.project_id, CH, base)


async def test_channel_notifications_respect_toggles(h):
    await add_mapping(h, on_state=False)
    issue = h.plane.add_issue("Notify me")
    todo, doing, done = (h.plane.state(n)["id"] for n in ("Todo", "In Progress", "Done"))
    await h.webhook(h.plane.webhook("issue", "created", h.plane.expanded(issue), actor="alice"), delivery="n1")
    issue["state"] = doing
    await h.webhook(h.plane.webhook("issue", "updated", h.plane.expanded(issue), actor="alice", field="state", old=todo, new=doing), delivery="n2")
    issue["state"] = done
    await h.webhook(h.plane.webhook("issue", "updated", h.plane.expanded(issue), actor="alice", field="state", old=doing, new=done), delivery="n3")
    comment = {"id": "cccccccc-0000-0000-0000-000000000001", "issue": issue["id"], "project": h.plane.project_id,
               "comment_html": "<p>ping</p>", "external_source": None, "external_id": None, "actor": h.plane.uid("bob")}
    await h.webhook(h.plane.webhook("issue_comment", "created", comment, actor="bob"), delivery="n4")
    await h.settle()
    posts = h.slack.of("chat.postMessage")
    assert [p["channel"] for p in posts] == [CH, CH, CH]  # state change to In Progress was toggled off
    assert "*Alice Able* created" in posts[0]["text"]
    assert "*Alice Able* completed" in posts[1]["text"]
    assert "*Bob Baker* commented on" in posts[2]["text"]
    assert "reply_open" in texts(posts[2]["blocks"]) and "ping" in texts(posts[2]["blocks"])
    assert "reply_open" not in texts(posts[0]["blocks"])


async def test_reply_button_posts_a_plane_comment(h):
    issue = h.plane.add_issue("Discuss")
    ref = f"{h.plane.project_id}:{issue['id']}"
    await h.interact(slack_sim.block_action("reply_open", user_id="U0BOB", value=ref,
                                            container={"type": "message", "channel_id": CH, "message_ts": "1.1"}))
    await h.settle()
    view = h.slack.of("views.open")[-1]["view"]
    assert view["callback_id"] == "reply_comment" and "BRG-1" in texts(view)
    await h.interact(slack_sim.view_submission(slack_sim.filled_view(view, {"comment": "on it"}), user_id="U0BOB"))
    await h.settle()
    [comment] = h.plane.comments.values()
    assert comment["issue"] == issue["id"]
    assert comment["comment_html"] == "<p><strong>From Slack — Bob Baker</strong></p><p>on it</p>"
    assert comment["external_id"] is None  # not a mirror of a Slack message


async def test_only_plane_admins_manage_mappings(h):
    await h.interact(slack_sim.block_action("mapping_add", user_id="U0BOB"))
    await h.settle()
    assert "Only Plane workspace admins" in texts(h.slack.of("views.open")[-1]["view"])

    await h.interact(slack_sim.block_action("mapping_add", user_id="U0ADMIN"))
    await h.settle()
    view = h.slack.of("views.open")[-1]["view"]
    assert view["callback_id"] == "mapping_save"
    answers = {"project": h.plane.project_id, "channel": CH, "events": ["on_created", "on_done"]}
    denied = await h.interact(slack_sim.view_submission(slack_sim.filled_view(view, answers), user_id="U0BOB"))
    assert "Only Plane workspace admins" in denied.text and h.store.list_project_channels() == []

    saved = await h.interact(slack_sim.view_submission(slack_sim.filled_view(view, answers), user_id="U0ADMIN"))
    assert saved.status_code == 200 and saved.text in ("", "{}")
    await h.settle()
    [m] = h.store.list_project_channels()
    assert (m.project_id, m.channel, m.on_created, m.on_state, m.on_comment, m.on_done) == (h.plane.project_id, CH, True, False, False, True)
    assert h.slack.of("chat.postMessage")[-1]["channel"] == CH  # confirmation doubles as the access check

    dup = await h.interact(slack_sim.view_submission(slack_sim.filled_view(view, answers), user_id="U0ADMIN"))
    assert "already notifies that channel" in dup.text

    # edit, then remove, from the Home tab overflow menu
    await h.interact(slack_sim.block_action("mapping_menu", user_id="U0ADMIN", action_type="overflow",
                                            selected_option={"value": f"edit:{m.id}"}))
    await h.settle()
    edit_view = h.slack.of("views.open")[-1]["view"]
    assert json.loads(edit_view["private_metadata"]) == {"id": m.id}
    await h.interact(slack_sim.view_submission(slack_sim.filled_view(edit_view, {"events": ["on_comment"]}), user_id="U0ADMIN"))
    await h.settle()
    [m2] = h.store.list_project_channels()
    assert (m2.id, m2.on_created, m2.on_comment, m2.on_done) == (m.id, False, True, False)
    await h.interact(slack_sim.block_action("mapping_menu", user_id="U0BOB", action_type="overflow",
                                            selected_option={"value": f"remove:{m.id}"}))
    await h.settle()
    assert len(h.store.list_project_channels()) == 1  # non-admin cannot remove
    await h.interact(slack_sim.block_action("mapping_menu", user_id="U0ADMIN", action_type="overflow",
                                            selected_option={"value": f"remove:{m.id}"}))
    await h.settle()
    assert h.store.list_project_channels() == []


async def test_mapping_to_channel_without_the_app_is_refused(h):
    await h.interact(slack_sim.block_action("mapping_add", user_id="U0ADMIN"))
    await h.settle()
    view = h.slack.of("views.open")[-1]["view"]
    h.slack.errors["chat.postMessage"] = "not_in_channel"
    resp = await h.interact(slack_sim.view_submission(
        slack_sim.filled_view(view, {"project": h.plane.project_id, "channel": CH, "events": ["on_created"]}), user_id="U0ADMIN"))
    assert "cannot post in that channel" in resp.text
    assert h.store.list_project_channels() == []


# ---- 6. personal DMs --------------------------------------------------------

async def test_dm_on_assignment_and_mention_only_when_opted_in(h):
    for user in ("U0ALICE", "U0BOB"):
        await h.event({"type": "app_home_opened", "user": user, "tab": "home"})
    await h.settle()
    await h.interact(slack_sim.block_action("toggle_dm", user_id="U0BOB", value="on"))
    await h.settle()
    assert h.store.get_user("U0BOB").dm_enabled and not h.store.get_user("U0ALICE").dm_enabled
    h.slack.calls.clear()

    issue = h.plane.add_issue("Assign", assignees=[h.plane.uid("bob"), h.plane.uid("alice")])
    await h.webhook(h.plane.webhook("issue", "created", h.plane.expanded(issue), actor="admin"), delivery="dm1")
    mention = f'<p>cc <mention-component entity_name="user_mention" entity_identifier="{h.plane.uid("bob")}"></mention-component></p>'
    comment = {"id": "dddddddd-0000-0000-0000-000000000001", "issue": issue["id"], "project": h.plane.project_id,
               "comment_html": mention, "external_source": None, "external_id": None, "actor": h.plane.uid("alice")}
    await h.webhook(h.plane.webhook("issue_comment", "created", comment, actor="alice"), delivery="dm2")
    # Bob assigning himself must not DM Bob
    await h.webhook(h.plane.webhook("issue", "updated", h.plane.expanded(issue), actor="bob", field="assignee_ids",
                                    old=[], new=[h.plane.uid("bob")]), delivery="dm3")
    await h.settle()
    dms = h.slack.of("chat.postMessage")
    assert [d["channel"] for d in dms] == ["U0BOB", "U0BOB"]  # Alice did not opt in
    assert "*Ada Admin* assigned you" in dms[0]["text"]
    assert "*Alice Able* mentioned you in a comment" in dms[1]["text"]
    for dm in dms:
        body = texts(dm["blocks"])
        assert "view_in_plane" in body and "reply_open" in body
    assert "<@U0BOB>" in texts(dms[1]["blocks"])  # Plane mention rendered as a Slack mention


async def test_dm_on_new_description_mention(h):
    await h.event({"type": "app_home_opened", "user": "U0BOB", "tab": "home"})
    await h.settle()
    h.store.set_dm_enabled("U0BOB", True)
    h.slack.calls.clear()
    issue = h.plane.add_issue("Desc")
    tag = f'<mention-component entity_name="user_mention" entity_identifier="{h.plane.uid("bob")}"></mention-component>'
    await h.webhook(h.plane.webhook("issue", "updated", h.plane.expanded(issue), actor="alice", field="description_html",
                                    old="<p>a</p>", new=f"<p>a {tag}</p>"), delivery="dd1")
    await h.webhook(h.plane.webhook("issue", "updated", h.plane.expanded(issue), actor="alice", field="description_html",
                                    old=f"<p>a {tag}</p>", new=f"<p>ab {tag}</p>"), delivery="dd2")
    await h.settle()
    dms = h.slack.of("chat.postMessage")
    assert len(dms) == 1 and "mentioned you in the description" in dms[0]["text"]  # not again for an old mention


# ---- 7. unfurl --------------------------------------------------------------

async def test_link_shared_unfurls_work_item_urls_only(h):
    issue = h.plane.add_issue("Unfurl me", priority="high", assignees=[h.plane.uid("alice")])
    good = "https://plane.example.com/acme/browse/BRG-1/"
    by_uuid = f"https://plane.example.com/acme/projects/{h.plane.project_id}/issues/{issue['id']}"
    await h.event({"type": "link_shared", "channel": CH, "message_ts": "1700004000.000100", "user": "U0BOB",
                   "links": [{"url": good, "domain": "plane.example.com"},
                             {"url": by_uuid, "domain": "plane.example.com"},
                             {"url": "https://plane.example.com/other/browse/BRG-1/", "domain": "plane.example.com"},
                             {"url": "https://plane.example.com/acme/settings/", "domain": "plane.example.com"},
                             {"url": "https://evil.example.com/acme/browse/BRG-1/", "domain": "evil.example.com"}]})
    await h.settle()
    [unfurl] = h.slack.of("chat.unfurl")
    assert unfurl["channel"] == CH and unfurl["ts"] == "1700004000.000100"
    assert set(unfurl["unfurls"]) == {good, by_uuid}
    card = texts(unfurl["unfurls"][good]["blocks"])
    for expected in ("BRG-1", "Unfurl me", "Todo", "High", "Alice Able", "view_in_plane", "assign_to_me", "edit_work_item"):
        assert expected in card, expected


async def test_assign_to_me_and_edit_refresh_the_unfurl(h):
    issue = h.plane.add_issue("Card", assignees=[h.plane.uid("alice")])
    ref = f"{h.plane.project_id}:{issue['id']}"
    url = "https://plane.example.com/acme/browse/BRG-1/"
    container = {"type": "message_attachment", "channel_id": CH, "message_ts": "1700005000.000100",
                 "is_app_unfurl": True, "app_unfurl_url": url}
    await h.interact(slack_sim.block_action("assign_to_me", user_id="U0BOB", value=ref, container=container))
    await h.settle()
    assert h.plane.issues[issue["id"]]["assignees"] == [h.plane.uid("alice"), h.plane.uid("bob")]  # added, not replaced
    [unfurl] = h.slack.of("chat.unfurl")
    assert unfurl["ts"] == "1700005000.000100" and "Bob Baker" in texts(unfurl["unfurls"][url])

    await h.interact(slack_sim.block_action("edit_work_item", user_id="U0BOB", value=ref, container=container))
    await h.settle()
    view = h.slack.of("views.open")[-1]["view"]
    assert view["callback_id"] == "edit_work_item" and view["title"]["text"] == "Edit BRG-1"
    patches_before = len(h.plane.calls("PATCH", r"/work-items/"))
    await h.interact(slack_sim.view_submission(slack_sim.filled_view(view, {
        "title": "Card v2", "state": h.plane.state("Done")["id"], "priority": "low",
        "assignees": [h.plane.uid("bob")], "labels": [h.plane.labels[0]["id"]]}), user_id="U0BOB"))
    await h.settle()
    saved = h.plane.issues[issue["id"]]
    assert (saved["name"], saved["priority"], saved["state"]) == ("Card v2", "low", h.plane.state("Done")["id"])
    assert saved["assignees"] == [h.plane.uid("bob")] and saved["labels"] == [h.plane.labels[0]["id"]]
    assert len(h.plane.calls("PATCH", r"/work-items/")) == patches_before + 1
    refreshed = texts(h.slack.of("chat.unfurl")[-1]["unfurls"][url])
    assert "Card v2" in refreshed and "Done" in refreshed and "Low" in refreshed

    # saving without changes sends nothing to Plane
    await h.interact(slack_sim.block_action("edit_work_item", user_id="U0BOB", value=ref, container=container))
    await h.settle()
    unchanged = h.slack.of("views.open")[-1]["view"]
    await h.interact(slack_sim.view_submission(slack_sim.filled_view(unchanged), user_id="U0BOB"))
    await h.settle()
    assert len(h.plane.calls("PATCH", r"/work-items/")) == patches_before + 1


# ---- 8. Home tab ------------------------------------------------------------

async def test_home_tab_shows_status_and_connect_flow(h):
    await h.event({"type": "app_home_opened", "user": "U0ALICE", "tab": "home"})
    await h.settle()
    home = h.slack.of("views.publish")[-1]
    assert home["user_id"] == "U0ALICE" and home["view"]["type"] == "home"
    body = texts(home["view"])
    assert "mapped to Plane member *Alice Able* by email" in body and "connect_open" in body
    assert "Only Plane workspace admins" in body and "mapping_add" not in body

    await h.interact(slack_sim.block_action("connect_open", user_id="U0ALICE"))
    await h.settle()
    view = h.slack.of("views.open")[-1]["view"]
    bad = await h.interact(slack_sim.view_submission(slack_sim.filled_view(view, {"token": "nope"}), user_id="U0ALICE"))
    assert "Plane rejected this token" in bad.json()["errors"]["token"]
    assert h.store.get_token("U0ALICE") is None
    ok = await h.interact(slack_sim.view_submission(slack_sim.filled_view(view, {"token": "alice-key"}), user_id="U0ALICE"))
    assert ok.text in ("", "{}")
    await h.settle()
    assert h.plane.calls("GET", r"^/users/me/$")[-1][3] == "alice-key"  # validated with the pasted token
    assert h.store.get_token("U0ALICE") == "alice-key"
    body = texts(h.slack.of("views.publish")[-1]["view"])
    assert "by your personal API token" in body and '"disconnect"' in body

    await h.interact(slack_sim.block_action("disconnect", user_id="U0ALICE"))
    await h.settle()
    assert h.store.get_token("U0ALICE") is None
    assert "connect_open" in texts(h.slack.of("views.publish")[-1]["view"])


async def test_home_tab_for_admin_and_unmapped_user(h):
    h.store.save_project_channel(h.plane.project_id, CH, {"on_created": True, "on_comment": True})
    await h.event({"type": "app_home_opened", "user": "U0ADMIN", "tab": "home"})
    await h.event({"type": "app_home_opened", "user": "U0GUEST", "tab": "home"})
    await h.event({"type": "app_home_opened", "user": "U0BOB", "tab": "messages"})
    await h.settle()
    published = {p["user_id"]: texts(p["view"]) for p in h.slack.of("views.publish")}
    assert set(published) == {"U0ADMIN", "U0GUEST"}  # the Messages tab does not republish Home
    assert "mapping_add" in published["U0ADMIN"] and "mapping_menu" in published["U0ADMIN"]
    assert "BRG · Bridge Demo" in published["U0ADMIN"] and f"<#{CH}>" in published["U0ADMIN"]
    assert "No Plane workspace member has your Slack email" in published["U0GUEST"]
    assert "toggle_dm" not in published["U0GUEST"] and "mapping_add" not in published["U0GUEST"]


def test_bot_user_constant_is_not_a_test_user():
    assert BOT_USER not in ("U0ADMIN", "U0ALICE", "U0BOB", "U0GUEST")
    assert blocks.MAX_OPTIONS == 100


async def test_plane_rate_limit_is_reported_to_the_user_not_swallowed(h):
    view = await open_create(h)  # lookups are cached from here on
    h.plane.rate_limited, h.plane.retry_after = 50, "58"
    await h.interact(slack_sim.view_submission(slack_sim.filled_view(view, {"title": "During a 429"}), user_id="U0ALICE"))
    await h.settle()
    assert h.plane.issues == {}
    assert len(h.plane.calls("POST", r"/work-items/$")) == 1  # no retry storm on an interactive path
    assert "rate limiting" in h.slack.of("chat.postEphemeral")[-1]["text"] and "59 seconds" in h.slack.of("chat.postEphemeral")[-1]["text"]


async def test_plane_validation_error_is_shown(h):
    view = await open_create(h)
    current = slack_sim.filled_view(view, {"add_as": "intake"})
    await h.interact(slack_sim.block_action("add_as_select", user_id="U0ALICE", view=current, action_type="radio_buttons"))
    await h.settle()
    intake_view = dict(h.slack.of("views.update")[-1]["view"], id=current["id"])
    original = h.plane.handle

    def refuse_intake(request):
        if request.url.path.endswith("/intake-issues/"):
            import httpx
            return httpx.Response(400, json={"error": "Intake is not enabled for this project enable it through the project's api"})
        return original(request)

    h.ctx.plane._http = __import__("httpx").AsyncClient(transport=__import__("httpx").MockTransport(refuse_intake), base_url="http://plane.test/api/v1")
    await h.interact(slack_sim.view_submission(slack_sim.filled_view(intake_view, {"title": "x"}), user_id="U0ALICE"))
    await h.settle()
    assert "Plane rejected the request" in h.slack.of("chat.postEphemeral")[-1]["text"]
    assert "Intake is not enabled" in h.slack.of("chat.postEphemeral")[-1]["text"]
