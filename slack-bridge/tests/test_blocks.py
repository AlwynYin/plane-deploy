"""Block Kit builders stay inside Slack's limits and carry the right ids."""
import json

from bridge import blocks
from bridge.plane_client import IssueView
from bridge.storage import ProjectChannel

from . import slack_sim


def issue(**kw) -> IssueView:
    base = dict(
        id="11111111-1111-1111-1111-111111111111", project_id="22222222-2222-2222-2222-222222222222",
        identifier="BRG-12", name="Fix <login> & logout", url="https://plane.example.com/acme/browse/BRG-12/",
        state_id="s1", state_name="In Progress", state_group="started", priority="high",
        assignees=[{"id": "u1", "first_name": "Alice", "last_name": "Able"}, {"id": "u2", "display_name": "bob"}],
        labels=[{"id": "l1", "name": "bug"}],
    )
    base.update(kw)
    return IssueView(**base)


def test_work_item_card_has_fields_link_and_buttons():
    card = blocks.work_item_card(issue(), note="Linked to this thread.")
    section = card[0]
    assert section["text"]["text"] == "*<https://plane.example.com/acme/browse/BRG-12/|BRG-12 Fix &lt;login&gt; &amp; logout>*"
    assert [f["text"] for f in section["fields"]] == [
        "*State*\nIn Progress", "*Priority*\nHigh", "*Assignees*\nAlice Able, bob", "*Labels*\nbug"]
    assert card[1] == {"type": "context", "elements": [{"type": "mrkdwn", "text": "Linked to this thread."}]}
    buttons = card[2]["elements"]
    assert [b["action_id"] for b in buttons] == ["view_in_plane", "assign_to_me", "edit_work_item"]
    assert [b["text"]["text"] for b in buttons] == ["View in Plane", "Assign to me", "Edit"]
    assert buttons[0]["url"] == "https://plane.example.com/acme/browse/BRG-12/"
    ref = "22222222-2222-2222-2222-222222222222:11111111-1111-1111-1111-111111111111"
    assert buttons[1]["value"] == ref and buttons[2]["value"] == ref


def test_card_defaults_and_intake_variant():
    bare = blocks.work_item_card(issue(assignees=[], labels=[], priority="none"))
    assert [f["text"] for f in bare[0]["fields"]][1:] == ["*Priority*\nNone", "*Assignees*\nUnassigned", "*Labels*\n—"]
    intake = blocks.work_item_card(issue(is_intake=True))
    assert [b["action_id"] for b in intake[-1]["elements"]] == ["view_in_plane"]
    assert blocks.card_text(issue()) == "BRG-12 Fix <login> & logout — In Progress"


def test_notification_variants():
    plain = blocks.notification("*A* created x", issue())
    assert [b["type"] for b in plain] == ["section", "section", "actions"]
    assert "fields" in plain[1] and [e["action_id"] for e in plain[2]["elements"]] == ["view_in_plane"]
    comment = blocks.notification("*A* commented", issue(), body="line1\nline2", reply=True)
    assert comment[1]["text"]["text"] == "> line1\n> line2"
    assert [e["action_id"] for e in comment[2]["elements"]] == ["view_in_plane", "reply_open"]


def test_text_limits_are_enforced():
    long_name = "x" * 500
    card = blocks.work_item_card(issue(name=long_name, assignees=[{"id": str(i), "display_name": "n" * 40} for i in range(30)]))
    assert len(card[0]["text"]["text"]) <= 3000
    assert all(len(f["text"]) <= 300 for f in card[0]["fields"])
    assert len(blocks.plain("y" * 200)["text"]) == 75
    assert blocks.truncate("abcdef", 4) == "abc…" and blocks.truncate("abc", 4) == "abc"
    assert blocks.option("z" * 200, "v")["text"]["text"].endswith("…")


PROJECTS = [{"id": f"0000000{i}-aaaa-bbbb-cccc-dddddddddddd", "identifier": f"P{i}", "name": f"Project {i}"} for i in range(3)]
STATES = [{"id": "s1", "name": "Todo", "group": "unstarted", "default": True},
          {"id": "s2", "name": "Triage", "group": "triage", "default": False}]
MEMBERS = [{"id": "u1", "first_name": "Alice", "last_name": "Able"}]
LABELS = [{"id": "l1", "name": "bug"}]


def test_create_modal_before_and_after_project_choice():
    empty = blocks.create_modal(projects=PROJECTS, metadata={"src": "command", "channel": "C1"})
    assert empty["callback_id"] == "create_work_item" and len(empty["title"]["text"]) <= 24
    assert [b.get("block_id") for b in empty["blocks"] if b["type"] == "input"] == ["project", "add_as", "title", "description"]
    assert json.loads(empty["private_metadata"]) == {"src": "command", "channel": "C1"}
    project_block, add_as_block = empty["blocks"][0], empty["blocks"][1]
    assert project_block["dispatch_action"] and project_block["element"]["action_id"] == "project_select"
    assert add_as_block["dispatch_action"] and add_as_block["element"]["type"] == "radio_buttons"
    assert [o["text"]["text"] for o in add_as_block["element"]["options"]] == ["Work item", "Intake"]
    assert "initial_value" not in empty["blocks"][2]["element"]  # Slack rejects empty initial values

    pid = PROJECTS[1]["id"]
    full = blocks.create_modal(projects=PROJECTS, metadata={}, project_id=pid, title="T", description="D",
                               states=STATES, members=MEMBERS, labels=LABELS, show_sync=True, sync_checked=True)
    ids = [b.get("block_id") for b in full["blocks"] if b["type"] == "input"]
    suffix = pid[:8]
    assert ids == ["project", "add_as", "title", "description", f"state__{suffix}", f"priority__{suffix}",
                   f"assignees__{suffix}", f"labels__{suffix}", "sync"]
    state = next(b for b in full["blocks"] if b.get("block_id") == f"state__{suffix}")["element"]
    assert [o["value"] for o in state["options"]] == ["s1"]  # triage is not a state users pick
    assert state["initial_option"]["value"] == "s1"
    assert full["blocks"][0]["element"]["initial_option"]["value"] == pid
    assert full["blocks"][-1]["element"]["initial_options"][0]["value"] == "sync"
    priority = next(b for b in full["blocks"] if b.get("block_id") == f"priority__{suffix}")["element"]
    assert [o["value"] for o in priority["options"]] == ["urgent", "high", "medium", "low", "none"]

    intake = blocks.create_modal(projects=PROJECTS, metadata={}, project_id=pid, add_as="intake", notice="note")
    names = [b.get("block_id", "").split("__")[0] for b in intake["blocks"] if b["type"] == "input"]
    assert names == ["project", "add_as", "title", "description", "priority"]
    assert intake["blocks"][1]["element"]["initial_option"]["value"] == "intake"


def test_option_lists_are_capped_at_100():
    many = [{"id": f"{i:08d}-aaaa-bbbb-cccc-dddddddddddd", "identifier": f"P{i}", "name": "n"} for i in range(250)]
    modal = blocks.create_modal(projects=many, metadata={})
    assert len(modal["blocks"][0]["element"]["options"]) == 100


def test_read_value_reads_back_what_a_user_filled_in():
    pid = PROJECTS[0]["id"]
    modal = blocks.create_modal(projects=PROJECTS, metadata={}, project_id=pid, states=STATES, members=MEMBERS,
                                labels=LABELS, show_sync=True)
    filled = slack_sim.filled_view(modal, {"title": "Hello", "priority": "high", "assignees": ["u1"], "sync": ["sync"]})
    values = filled["state"]["values"]
    assert blocks.read_value(values, "project") == pid
    assert blocks.read_value(values, "add_as") == "work_item"
    assert blocks.read_value(values, "title") == "Hello"
    assert blocks.read_value(values, "description") is None
    assert blocks.read_value(values, "state") == "s1"
    assert blocks.read_value(values, "priority") == "high"
    assert blocks.read_value(values, "assignees") == ["u1"]
    assert blocks.read_value(values, "labels") == []
    assert blocks.read_value(values, "sync") == ["sync"]
    assert blocks.read_value(values, "missing") is None


def test_edit_link_reply_connect_mapping_modals():
    edit = blocks.edit_modal(issue(state_id="s1", assignees=[{"id": "u1", "first_name": "Alice"}], labels=[{"id": "l1", "name": "bug"}]),
                             states=STATES, members=MEMBERS, labels=LABELS, metadata={"p": "x"})
    assert edit["callback_id"] == "edit_work_item" and edit["title"]["text"] == "Edit BRG-12"
    v = slack_sim.filled_view(edit)["state"]["values"]
    assert (blocks.read_value(v, "title"), blocks.read_value(v, "state"), blocks.read_value(v, "priority")) == ("Fix <login> & logout", "s1", "high")
    assert blocks.read_value(v, "assignees") == ["u1"] and blocks.read_value(v, "labels") == ["l1"]

    link = blocks.link_modal(metadata={"channel": "C1", "thread_ts": "1.2"})
    select = link["blocks"][0]["element"]
    assert (select["type"], select["action_id"], select["min_query_length"]) == ("external_select", "work_item_search", 2)
    assert link["blocks"][1]["element"]["options"][0]["text"]["text"] == "Sync this thread with the work item"

    reply = blocks.reply_modal("BRG-12", metadata={"p": "a", "i": "b"})
    assert reply["callback_id"] == "reply_comment" and reply["blocks"][1]["element"]["multiline"] is True

    connect = blocks.connect_modal("https://plane.example.com/settings/profile/api-tokens/")
    assert connect["callback_id"] == "connect_account" and "api-tokens" in json.dumps(connect)

    mapping = ProjectChannel(id=7, project_id=PROJECTS[2]["id"], channel="C9", on_created=True, on_state=False, on_comment=True, on_done=False)
    modal = blocks.mapping_modal(projects=PROJECTS, mapping=mapping)
    mv = slack_sim.filled_view(modal)["state"]["values"]
    assert json.loads(modal["private_metadata"]) == {"id": 7}
    assert blocks.read_value(mv, "project") == PROJECTS[2]["id"] and blocks.read_value(mv, "channel") == "C9"
    assert blocks.read_value(mv, "events") == ["on_created", "on_comment"]
    new = slack_sim.filled_view(blocks.mapping_modal(projects=PROJECTS))["state"]["values"]
    assert blocks.read_value(new, "events") == ["on_created", "on_state", "on_comment", "on_done"]  # all on by default
    for view in (edit, link, reply, connect, modal):
        assert len(view["title"]["text"]) <= 24 and len(view["private_metadata"]) < 3000 if "private_metadata" in view else True


def test_home_view_by_role():
    mapping = ProjectChannel(id=1, project_id="p1", channel="C1", on_created=True, on_state=True, on_comment=False, on_done=False)
    common = dict(slack_user_id="U1", slack_email="a@b.c", mappings=[mapping], project_names={"p1": "BRG · Demo"},
                  plane_url="https://plane.example.com/acme/")
    admin = blocks.home_view(plane_member={"first_name": "Ada"}, matched_by="email", has_token=False, dm_enabled=False, is_admin=True, **common)
    text = json.dumps(admin, ensure_ascii=False)
    assert admin["type"] == "home" and len(admin["blocks"]) <= 100
    for needle in ("mapped to Plane member *Ada* by email (a@b.c)", "connect_open", '"toggle_dm"', '"value": "on"',
                   "mapping_add", "mapping_menu", "edit:1", "remove:1", "*BRG · Demo* → <#C1>", "Work item created, State changed"):
        assert needle in text, needle
    member = json.dumps(blocks.home_view(plane_member={"first_name": "Bo"}, matched_by="token", has_token=True, dm_enabled=True, is_admin=False, **common), ensure_ascii=False)
    assert "by your personal API token" in member and '"disconnect"' in member and '"value": "off"' in member
    assert "mapping_add" not in member and "mapping_menu" not in member and "Only Plane workspace admins" in member
    nobody = json.dumps(blocks.home_view(plane_member=None, matched_by=None, has_token=False, dm_enabled=False, is_admin=False, **common))
    assert "No Plane workspace member has your Slack email" in nobody and "toggle_dm" not in nobody
