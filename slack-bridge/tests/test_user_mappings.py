"""Admin-managed Slack user -> Plane member mappings."""
import json
import logging
import sqlite3

import httpx
import pytest
from cryptography.fernet import Fernet

from bridge import blocks
from bridge.config import ConfigError, load_settings
from bridge.main import create_app
from bridge.storage import Storage

from . import blockkit, slack_sim
from .test_storage_config import ENV

CH = "C0THREAD"
ROOT = "1700000100.000100"
CAROL = "U0CAROL"  # Slack email carol@work.example; Plane knows carol@users.github.example


def texts(obj) -> str:
    return json.dumps(obj, ensure_ascii=False)


def carol(h) -> dict:
    return h.plane.add_member("carol", "Carol", "Chen", "carol@users.github.example")


def last_home(h, user: str) -> dict:
    return [p["view"] for p in h.slack.of("views.publish") if p["user_id"] == user][-1]


async def open_modal(h, action: str, user: str) -> dict:
    await h.interact(slack_sim.block_action(action, user_id=user))
    await h.settle()
    return h.slack.of("views.open")[-1]["view"]


async def admin_maps(h, slack_user: str, plane_key: str, admin: str = "U0ADMIN") -> httpx.Response:
    view = await open_modal(h, "usermap_add", admin)
    resp = await h.interact(slack_sim.view_submission(
        slack_sim.filled_view(view, {"slack_user": slack_user, "plane_member": h.plane.uid(plane_key)}), user_id=admin))
    await h.settle()
    return resp


# ---- resolution ---------------------------------------------------------------

async def test_precedence_is_token_then_manual_then_email(h):
    resolve = h.ctx.identity.resolve
    by_email = await resolve("U0ALICE")
    assert (by_email.plane_user["email"], by_email.matched_by) == ("alice@example.com", "email")

    h.store.set_manual_mapping("U0ALICE", h.plane.uid("bob"), created_by="U0ADMIN")
    manual = await resolve("U0ALICE")
    assert (manual.plane_user["email"], manual.matched_by, manual.token) == ("bob@example.com", "manual", None)

    h.store.set_token("U0ALICE", "alice-key", h.plane.uid("alice"))
    token = await resolve("U0ALICE")
    assert (token.plane_user["email"], token.matched_by, token.token) == ("alice@example.com", "token", "alice-key")
    assert h.store.get_user("U0ALICE").plane_user_id == h.plane.uid("alice")

    h.store.clear_token("U0ALICE")
    assert (await resolve("U0ALICE")).matched_by == "manual"
    assert h.store.delete_manual_mapping("U0ALICE") is True
    assert (await resolve("U0ALICE")).matched_by == "email"


async def test_stale_mapping_is_ignored_and_shown_as_stale(h):
    carol(h)
    h.store.set_manual_mapping(CAROL, h.plane.uid("carol"), created_by="U0ADMIN")
    h.store.set_manual_mapping("U0BOB", h.plane.uid("carol"), created_by="U0ADMIN")
    assert (await h.ctx.identity.resolve(CAROL)).matched_by == "manual"

    h.plane.users["carol"]["is_active"] = False  # she left the workspace
    h.ctx.plane.cache.invalidate("ws_members")
    gone = await h.ctx.identity.resolve(CAROL)
    assert gone.plane_user is None and gone.matched_by is None
    assert h.store.get_user(CAROL).plane_user_id is None  # no longer a target for Plane -> Slack lookups
    fallback = await h.ctx.identity.resolve("U0BOB")  # his own email still matches
    assert (fallback.plane_user["email"], fallback.matched_by) == ("bob@example.com", "email")

    await h.event({"type": "app_home_opened", "user": "U0ADMIN", "tab": "home"})
    await h.settle()
    home = texts(last_home(h, "U0ADMIN"))
    assert f"<@{CAROL}> → :warning: _stale: no longer an active Plane workspace member_" in home
    assert h.store.get_manual_mapping(CAROL) is not None  # kept until an admin removes it


async def test_mapping_to_a_plane_bot_account_never_resolves(h):
    bot_like = h.plane.add_member("robot", "Plane", "Bot", "bot_user@plane.so")
    bot_like["is_bot"] = True
    h.store.set_manual_mapping("U0GUEST", bot_like["id"], created_by="U0ADMIN")
    assert (await h.ctx.identity.resolve("U0GUEST")).plane_user is None


# ---- admin UI --------------------------------------------------------------------

async def test_admin_adds_and_removes_a_mapping_from_home(h):
    carol(h)
    await h.event({"type": "app_home_opened", "user": "U0ADMIN", "tab": "home"})
    await h.settle()
    home = last_home(h, "U0ADMIN")
    assert "*User mappings*" in texts(home) and "No manual user mappings yet." in texts(home)
    actions = next(b for b in home["blocks"] if b.get("block_id") == "usermap_actions")
    assert [e["action_id"] for e in actions["elements"]] == ["usermap_add"]  # nothing to remove yet

    view = await open_modal(h, "usermap_add", "U0ADMIN")
    assert view["callback_id"] == "user_mapping_save"
    user_block, member_block = view["blocks"][0], view["blocks"][1]
    assert (user_block["type"], user_block["element"]["type"]) == ("input", "users_select")
    assert member_block["element"]["type"] == "static_select"
    offered = {o["text"]["text"]: o for o in member_block["element"]["options"]}
    assert set(offered) == {"Ada Admin", "Alice Able", "Bob Baker", "Carol Chen"}  # not the bridge's own bot
    assert offered["Carol Chen"]["description"]["text"] == "carol@users.github.example"

    resp = await admin_maps(h, CAROL, "carol")
    assert resp.status_code == 200 and resp.text in ("", "{}")
    mapping = h.store.get_manual_mapping(CAROL)
    assert (mapping.plane_user_id, mapping.created_by) == (h.plane.uid("carol"), "U0ADMIN")
    home = last_home(h, "U0ADMIN")
    assert f"• <@{CAROL}> → *Carol Chen* (carol@users.github.example)" in texts(home)
    actions = next(b for b in home["blocks"] if b.get("block_id") == "usermap_actions")
    assert [e["action_id"] for e in actions["elements"]] == ["usermap_add", "usermap_remove"]

    # re-mapping replaces
    await admin_maps(h, CAROL, "bob")
    assert h.store.get_manual_mapping(CAROL).plane_user_id == h.plane.uid("bob")
    assert len(h.store.list_manual_mappings()) == 1
    await admin_maps(h, CAROL, "carol")

    remove = await open_modal(h, "usermap_remove", "U0ADMIN")
    assert remove["callback_id"] == "user_mapping_remove" and remove["blocks"][0]["element"]["type"] == "users_select"
    nothing = await h.interact(slack_sim.view_submission(slack_sim.filled_view(remove, {"slack_user": "U0BOB"}), user_id="U0ADMIN"))
    assert nothing.json()["errors"] == {"slack_user": "This Slack user has no manual mapping."}
    done = await h.interact(slack_sim.view_submission(slack_sim.filled_view(remove, {"slack_user": CAROL}), user_id="U0ADMIN"))
    await h.settle()
    assert done.text in ("", "{}") and h.store.list_manual_mappings() == []
    assert "No manual user mappings yet." in texts(last_home(h, "U0ADMIN"))
    assert (await h.ctx.identity.resolve(CAROL)).plane_user is None


async def test_mapping_modal_rejects_bad_input(h):
    carol(h)
    h.slack.add_user("U0APPBOT", "Deploy Bot", None, is_bot=True)
    view = await open_modal(h, "usermap_add", "U0ADMIN")

    async def submit(answers: dict):
        return await h.interact(slack_sim.view_submission(slack_sim.filled_view(view, answers), user_id="U0ADMIN"))

    assert (await submit({"plane_member": h.plane.uid("carol")})).json()["errors"] == {"slack_user": "Choose a Slack user."}
    bot = await submit({"slack_user": "U0APPBOT", "plane_member": h.plane.uid("carol")})
    assert "Bots and apps cannot be mapped" in bot.json()["errors"]["slack_user"]
    # a member id that is not on offer: the bridge's own bot account, or one made up
    forged = dict(slack_sim.filled_view(view, {"slack_user": CAROL}))
    for bad in (h.plane.uid("bot"), "00000000-0000-0000-0000-000000000000"):
        forged["state"]["values"]["plane_member"]["value"] = {
            "type": "static_select", "selected_option": {"text": {"type": "plain_text", "text": "x"}, "value": bad}}
        resp = await h.interact(slack_sim.view_submission(forged, user_id="U0ADMIN"))
        assert "Choose an active Plane workspace member" in resp.json()["errors"]["plane_member"]
    assert h.store.list_manual_mappings() == []


async def test_only_admins_see_or_use_user_mappings(h):
    carol(h)
    h.store.set_manual_mapping("U0GUEST", h.plane.uid("alice"), created_by="U0ADMIN")
    # rendering: members and unmapped users get no section, and no member list
    for user in ("U0BOB", CAROL):
        await h.event({"type": "app_home_opened", "user": user, "tab": "home"})
    await h.settle()
    for user in ("U0BOB", CAROL):
        home = texts(last_home(h, user))
        assert "User mappings" not in home and "usermap_" not in home and "U0GUEST" not in home

    # actions: refused with an explanation, no modal with a form
    for action in ("usermap_add", "usermap_remove"):
        refusal = await open_modal(h, action, "U0BOB")
        assert "callback_id" not in refusal and "Only Plane workspace admins can manage user mappings" in texts(refusal)
        unmapped = await open_modal(h, action, CAROL)
        assert "callback_id" not in unmapped and "not mapped to a Plane member" in texts(unmapped)

    # submits: a non-admin posting the admin's modal changes nothing
    add_view = await open_modal(h, "usermap_add", "U0ADMIN")
    remove_view = await open_modal(h, "usermap_remove", "U0ADMIN")
    filled_add = slack_sim.filled_view(add_view, {"slack_user": "U0BOB", "plane_member": h.plane.uid("admin")})
    filled_remove = slack_sim.filled_view(remove_view, {"slack_user": "U0GUEST"})
    for user in ("U0BOB", CAROL):
        denied = await h.interact(slack_sim.view_submission(filled_add, user_id=user))
        assert denied.json()["response_action"] == "errors" and "slack_user" in denied.json()["errors"]
        denied = await h.interact(slack_sim.view_submission(filled_remove, user_id=user))
        assert denied.json()["response_action"] == "errors"
    assert [(m.slack_user_id, m.plane_user_id) for m in h.store.list_manual_mappings()] == [("U0GUEST", h.plane.uid("alice"))]
    assert (await h.ctx.identity.resolve("U0BOB")).is_admin is False  # Bob did not make himself an admin

    # option loads: nothing for non-admins
    for user in ("U0BOB", CAROL):
        resp = await h.interact(slack_sim.block_suggestion("plane_member_search", user_id=user, value="a"))
        assert resp.json()["options"] == []


async def test_admin_rights_are_rechecked_at_submit_time(h):
    carol(h)
    view = await open_modal(h, "usermap_add", "U0ADMIN")  # opened while still an admin
    remove_view = await open_modal(h, "usermap_remove", "U0ADMIN")
    h.store.set_manual_mapping("U0GUEST", h.plane.uid("alice"), created_by="U0ADMIN")
    h.plane.users["admin"]["role"] = 15  # demoted in Plane in the meantime
    h.ctx.plane.cache.invalidate("ws_members")
    resp = await h.interact(slack_sim.view_submission(
        slack_sim.filled_view(view, {"slack_user": CAROL, "plane_member": h.plane.uid("carol")}), user_id="U0ADMIN"))
    assert "Only Plane workspace admins can manage user mappings" in resp.json()["errors"]["slack_user"]
    resp = await h.interact(slack_sim.view_submission(slack_sim.filled_view(remove_view, {"slack_user": "U0GUEST"}), user_id="U0ADMIN"))
    assert "Only Plane workspace admins" in resp.json()["errors"]["slack_user"]
    assert h.store.get_manual_mapping(CAROL) is None and h.store.get_manual_mapping("U0GUEST") is not None


async def test_a_mapped_admin_can_manage_mappings(h):
    """The mapping grants the Plane member's role, admin included."""
    carol(h)["role"] = 20
    h.store.set_manual_mapping(CAROL, h.plane.uid("carol"), created_by="bootstrap")
    view = await open_modal(h, "usermap_add", CAROL)
    assert view.get("callback_id") == "user_mapping_save"


# ---- workspaces with more than 100 members ---------------------------------------

async def test_more_than_100_members_use_a_searchable_select(h):
    for i in range(130):
        h.plane.add_member(f"m{i}", "Member", f"Number{i:03d}", f"m{i:03d}@corp.example", project=False)
    view = await open_modal(h, "usermap_add", "U0ADMIN")
    select = view["blocks"][1]["element"]
    assert (select["type"], select["action_id"]) == ("external_select", "plane_member_search")
    assert "options" not in select

    resp = await h.interact(slack_sim.block_suggestion("plane_member_search", user_id="U0ADMIN", value="number"))
    options = resp.json()["options"]
    assert len(options) == 100  # Slack's cap; the admin narrows by typing
    one = (await h.interact(slack_sim.block_suggestion("plane_member_search", user_id="U0ADMIN", value="M042@corp"))).json()["options"]
    assert [(o["text"]["text"], o["description"]["text"]) for o in one] == [("Member Number042", "m042@corp.example")]
    assert (await h.interact(slack_sim.block_suggestion("plane_member_search", user_id="U0ADMIN", value="slack bridge"))).json()["options"] == []
    assert len(h.plane.calls("GET", r"/members-lite/")) == 1  # typing does not hit Plane

    picked = slack_sim.filled_view(view, {"slack_user": CAROL, "plane_member": one[0]["value"]})
    await h.interact(slack_sim.view_submission(picked, user_id="U0ADMIN"))
    await h.settle()
    assert h.store.get_manual_mapping(CAROL).plane_user_id == h.plane.uid("m42")


def test_block_kit_lint_catches_real_violations():
    modal = blocks.user_mapping_modal([{"id": "p1", "first_name": "A", "email": "a@b.c"}])
    assert blockkit.view_problems(modal) == [] and blockkit.view_problems(blocks.user_unmap_modal()) == []
    broken = json.loads(json.dumps(modal))
    broken["title"]["text"] = "A title that is far too long for a modal"
    broken["blocks"][1]["element"]["options"] = []
    broken["blocks"].append(dict(broken["blocks"][0]))
    problems = "\n".join(blockkit.view_problems(broken))
    assert "modal.title: text is 40 chars, limit 24" in problems
    assert "needs 1..100 options, has 0" in problems and "duplicate block_id 'slack_user'" in problems
    too_many = blocks.user_mapping_modal([{"id": f"p{i}", "first_name": "A"} for i in range(100)])
    too_many["blocks"][1]["element"]["options"].append(blocks.option("x", "y"))
    assert "needs 1..100 options, has 101" in "\n".join(blockkit.view_problems(too_many))
    assert "limit 3000" in "\n".join(blockkit.message_problems([{"type": "section", "text": {"type": "mrkdwn", "text": "x" * 3001}}]))


# ---- routing through a manual mapping ----------------------------------------------

async def test_plane_to_slack_uses_a_mapping_before_the_user_ever_opens_the_app(h):
    member = carol(h)
    issue = h.plane.add_issue("Routed")
    h.store.link_thread(CH, ROOT, h.plane.project_id, issue["id"], sync=True)
    assert h.store.get_user(CAROL) is None  # the bridge has never seen Carol
    await admin_maps(h, CAROL, "carol")
    assert h.store.slack_users_for_plane_user(member["id"]) == [CAROL]  # effective immediately
    h.slack.calls.clear()

    tag = f'<mention-component entity_name="user_mention" entity_identifier="{member["id"]}"></mention-component>'
    comment = {"id": "ffffffff-0000-0000-0000-000000000001", "issue": issue["id"], "project": h.plane.project_id,
               "comment_html": f"<p>over to {tag}</p>", "external_source": None, "external_id": None, "actor": h.plane.uid("alice")}
    await h.webhook(h.plane.webhook("issue_comment", "created", comment, actor="alice"), delivery="um-1")
    issue["assignees"] = [member["id"]]
    await h.webhook(h.plane.webhook("issue", "updated", h.plane.expanded(issue), actor="alice", field="assignees",
                                    old=[], new=[member["id"]]), delivery="um-2")
    await h.settle()
    posts = h.slack.of("chat.postMessage")
    assert posts[0]["text"] == f"*Alice Able* commented:\nover to <@{CAROL}>"  # a real Slack mention
    assert [p["channel"] for p in posts if p["channel"] == CAROL] == []  # DMs stay opt-in

    # Carol opts in from her Home tab; from then on assignment and mentions reach her
    await h.event({"type": "app_home_opened", "user": CAROL, "tab": "home"})
    await h.settle()
    assert "mapped to Plane member *Carol Chen* by a mapping set by a Plane workspace admin" in texts(last_home(h, CAROL))
    await h.interact(slack_sim.block_action("toggle_dm", user_id=CAROL, value="on"))
    await h.settle()
    h.slack.calls.clear()
    await h.webhook(h.plane.webhook("issue", "updated", h.plane.expanded(issue), actor="alice", field="assignees",
                                    old=[], new=[member["id"]]), delivery="um-3")
    comment2 = dict(comment, id="ffffffff-0000-0000-0000-000000000002")
    await h.webhook(h.plane.webhook("issue_comment", "created", comment2, actor="alice"), delivery="um-4")
    await h.settle()
    dms = [p["text"] for p in h.slack.of("chat.postMessage") if p["channel"] == CAROL]
    assert len(dms) == 2 and "assigned you" in dms[0] and "mentioned you in a comment" in dms[1]

    # removing the mapping stops both at once
    remove = await open_modal(h, "usermap_remove", "U0ADMIN")
    await h.interact(slack_sim.view_submission(slack_sim.filled_view(remove, {"slack_user": CAROL}), user_id="U0ADMIN"))
    await h.settle()
    h.slack.calls.clear()
    assert h.store.slack_users_for_plane_user(member["id"]) == []
    await h.webhook(h.plane.webhook("issue", "updated", h.plane.expanded(issue), actor="alice", field="assignees",
                                    old=[], new=[member["id"]]), delivery="um-5")
    await h.settle()
    assert [p for p in h.slack.of("chat.postMessage") if p["channel"] == CAROL] == []
    assert await h.ctx.identity.mention_text(member["id"]) == "@Carol Chen"


async def test_slack_mention_of_a_mapped_user_becomes_a_plane_mention(h):
    member = carol(h)
    issue = h.plane.add_issue("Mentions")
    h.store.link_thread(CH, ROOT, h.plane.project_id, issue["id"], sync=True)
    h.store.set_manual_mapping(CAROL, member["id"], created_by="U0ADMIN")
    await h.event({"type": "message", "channel": CH, "user": "U0BOB", "ts": "1700000200.000200", "thread_ts": ROOT,
                   "text": f"<@{CAROL}> and <@U0GUEST> please check"})
    await h.settle()
    [comment] = h.plane.comments.values()
    assert f'entity_identifier="{member["id"]}"' in comment["comment_html"]
    assert "@Gus Guest" in comment["comment_html"]  # unmapped: plain text


async def test_a_mapped_user_can_work_from_slack_within_the_members_projects(h):
    member = carol(h)
    await h.command("", CAROL)
    await h.settle()
    refusal = h.slack.of("views.open")[-1]["view"]
    assert "callback_id" not in refusal
    assert "a Plane workspace admin maps you from the app's Home tab" in texts(refusal)

    await admin_maps(h, CAROL, "carol")
    await h.command("", CAROL, "C1")
    await h.settle()
    view = h.slack.of("views.open")[-1]["view"]
    assert view["callback_id"] == "create_work_item"
    await h.interact(slack_sim.view_submission(slack_sim.filled_view(view, {"title": "From Carol"}), user_id=CAROL))
    await h.settle()
    [issue] = h.plane.issues.values()
    assert issue["created_by"] == h.plane.uid("bot") and "From Slack — Carol Chen" in issue["description_html"]

    # the bot only writes where the mapped member is a project member
    h.plane.project_member_keys.discard("carol")
    h.ctx.plane.cache.invalidate("members:")
    await h.interact(slack_sim.view_submission(slack_sim.filled_view(view, {"title": "Not allowed"}), user_id=CAROL))
    await h.settle()
    assert len(h.plane.issues) == 1 and member["id"] not in [i["created_by"] for i in h.plane.issues.values()]


# ---- BOOTSTRAP_USER_MAP ---------------------------------------------------------------

def test_bootstrap_map_parsing():
    assert load_settings(ENV).bootstrap_user_map == ()
    parsed = load_settings({**ENV, "BOOTSTRAP_USER_MAP": " U0AAA111=Ada@Users.GitHub.example , W0BBB222=b@c.io,, "})
    assert parsed.bootstrap_user_map == (("U0AAA111", "ada@users.github.example"), ("W0BBB222", "b@c.io"))
    for bad, needle in (
        ("U0AAA111", "is not SLACK_USER_ID=plane-email"),
        ("ada@example.com=U0AAA111", "is not SLACK_USER_ID=plane-email"),
        ("U0AAA111=not-an-email", "is not SLACK_USER_ID=plane-email"),
        ("u0aaa111=a@b.co", "is not SLACK_USER_ID=plane-email"),
        ("U0AAA111=a@b.co,U0AAA111=c@d.co", "lists U0AAA111 more than once"),
    ):
        with pytest.raises(ConfigError) as exc:
            load_settings({**ENV, "BOOTSTRAP_USER_MAP": bad})
        assert "BOOTSTRAP_USER_MAP" in str(exc.value) and needle in str(exc.value), bad


async def test_bootstrap_apply_outcomes(h):
    member = carol(h)
    robot = h.plane.add_member("robot", "Plane", "Bot", "bot_user@plane.so")
    robot["is_bot"] = True
    h.plane.add_member("left", "Left", "Already", "left@example.com")["is_active"] = False
    h.store.set_manual_mapping("U0BOB", h.plane.uid("alice"), created_by="U0ADMIN")
    pairs = (
        (CAROL, "carol@users.github.example"),  # applied
        ("U0BOB", "bob@example.com"),  # an admin already mapped Bob: untouched
        ("U0NOBODY", "nobody@example.com"),  # no such member
        ("U0LEFT", "left@example.com"),  # inactive member
        ("U0ROBOT", "bot_user@plane.so"),  # Plane bot user
        ("U0SELF", "bot@example.com"),  # the bridge's own bot account
    )
    results = await h.ctx.identity.apply_bootstrap(pairs, await h.ctx.bot_plane_id())
    assert [r[2] for r in results] == [
        "applied",
        "skipped: this Slack user already has a manual mapping",
        "skipped: no active Plane workspace member has this email",
        "skipped: no active Plane workspace member has this email",
        "skipped: no active Plane workspace member has this email",
        "skipped: no active Plane workspace member has this email",
    ]
    assert [(m.slack_user_id, m.plane_user_id, m.created_by) for m in h.store.list_manual_mappings()] == [
        ("U0BOB", h.plane.uid("alice"), "U0ADMIN"), (CAROL, member["id"], "bootstrap")]
    assert h.store.slack_users_for_plane_user(member["id"]) == [CAROL]  # usable without Carol opening the app
    again = await h.ctx.identity.apply_bootstrap(pairs, await h.ctx.bot_plane_id())
    assert again[0][2] == "skipped: this Slack user already has a manual mapping"  # idempotent across restarts


async def test_bootstrap_runs_at_startup_and_logs_outcomes(settings, slack, plane, caplog):
    import asyncio
    import dataclasses

    plane.add_member("carol", "Carol", "Chen", "carol@users.github.example", role=20)
    boot = dataclasses.replace(settings, bootstrap_user_map=((CAROL, "carol@users.github.example"), ("U0NOBODY", "x@y.zz")))
    app = create_app(boot, slack_client=slack, plane_http=plane.client())
    with caplog.at_level(logging.INFO, logger="bridge"):
        async with app.router.lifespan_context(app):
            for _ in range(100):
                if app.state.ctx.store.list_manual_mappings():
                    break
                await asyncio.sleep(0.01)
            ctx = app.state.ctx
            assert [(m.slack_user_id, m.created_by) for m in ctx.store.list_manual_mappings()] == [(CAROL, "bootstrap")]
            first_admin = await ctx.identity.resolve(CAROL)  # the first admin, mapped without anyone's help
            assert first_admin.is_admin and first_admin.matched_by == "manual"
    messages = [r.getMessage() for r in caplog.records]
    assert f"BOOTSTRAP_USER_MAP {CAROL}=carol@users.github.example: applied" in messages
    assert "BOOTSTRAP_USER_MAP U0NOBODY=x@y.zz: skipped: no active Plane workspace member has this email" in messages
    assert not any("bot-key" in m or "xoxb" in m for m in messages)


# ---- storage -------------------------------------------------------------------------

OLD_SCHEMA = """
CREATE TABLE seen_events (source TEXT NOT NULL, event_id TEXT NOT NULL, seen_at REAL NOT NULL, PRIMARY KEY (source, event_id));
CREATE TABLE users (slack_user_id TEXT PRIMARY KEY, plane_user_id TEXT, dm_enabled INTEGER NOT NULL DEFAULT 0,
    token_enc BLOB, token_plane_user_id TEXT, updated_at REAL NOT NULL);
CREATE INDEX users_plane ON users (plane_user_id);
CREATE TABLE thread_links (channel TEXT NOT NULL, thread_ts TEXT NOT NULL, project_id TEXT NOT NULL, issue_id TEXT NOT NULL,
    sync INTEGER NOT NULL DEFAULT 0, card_ts TEXT, created_by TEXT, created_at REAL NOT NULL, PRIMARY KEY (channel, thread_ts));
CREATE INDEX thread_links_issue ON thread_links (issue_id);
CREATE TABLE comment_map (plane_comment_id TEXT NOT NULL, channel TEXT NOT NULL, ts TEXT NOT NULL, project_id TEXT NOT NULL,
    issue_id TEXT NOT NULL, origin TEXT NOT NULL CHECK (origin IN ('slack', 'plane')), via TEXT, created_at REAL NOT NULL,
    PRIMARY KEY (plane_comment_id, channel, ts));
CREATE INDEX comment_map_msg ON comment_map (channel, ts);
CREATE INDEX comment_map_issue ON comment_map (issue_id);
CREATE TABLE project_channels (id INTEGER PRIMARY KEY AUTOINCREMENT, project_id TEXT NOT NULL, channel TEXT NOT NULL,
    on_created INTEGER NOT NULL DEFAULT 1, on_state INTEGER NOT NULL DEFAULT 1, on_comment INTEGER NOT NULL DEFAULT 1,
    on_done INTEGER NOT NULL DEFAULT 1, created_by TEXT, created_at REAL NOT NULL, UNIQUE (project_id, channel));
"""


def test_database_from_the_first_release_is_migrated_in_place(tmp_path):
    """Production already has a bridge.db on a volume, created before user_mappings existed."""
    key = Fernet.generate_key().decode()
    path = tmp_path / "bridge.db"
    old = sqlite3.connect(path)
    old.execute("PRAGMA journal_mode=WAL")
    old.executescript(OLD_SCHEMA)
    old.execute("INSERT INTO users VALUES ('U0OLD', 'plane-old', 1, ?, 'plane-old', 1.0)", (Fernet(key.encode()).encrypt(b"plane_api_old"),))
    old.execute("INSERT INTO thread_links VALUES ('C1', '1.1', 'p', 'i', 1, '1.2', 'U0OLD', 1.0)")
    old.execute("INSERT INTO comment_map VALUES ('c1', 'C1', '1.3', 'p', 'i', 'plane', NULL, 1.0)")
    old.execute("INSERT INTO project_channels (project_id, channel, created_at) VALUES ('p', 'C9', 1.0)")
    old.execute("INSERT INTO seen_events VALUES ('plane', 'd1', 1.0)")
    old.commit()
    assert old.execute("SELECT name FROM sqlite_master WHERE name = 'user_mappings'").fetchone() is None
    old.close()

    store = Storage(path, key)  # what the new release does at start-up
    assert store.get_token("U0OLD") == "plane_api_old" and store.get_user("U0OLD").dm_enabled is True
    assert store.get_link("C1", "1.1").card_ts == "1.2" and store.comment_for_message("C1", "1.3").origin == "plane"
    assert [m.channel for m in store.list_project_channels()] == ["C9"] and store.mark_seen("plane", "d1") is False
    assert store.slack_users_for_plane_user("plane-old", dm_only=True) == ["U0OLD"]
    assert store.list_manual_mappings() == []
    store.set_manual_mapping("U0NEW", "plane-new", created_by="U0OLD")
    store.set_manual_mapping("U0OLD", "plane-other", created_by="bootstrap")
    assert store.get_user("U0OLD").plane_user_id == "plane-old"  # a connected token keeps precedence
    assert store.slack_users_for_plane_user("plane-new") == ["U0NEW"] and store.get_user("U0NEW").dm_enabled is False
    store.close()

    reopened = Storage(path, key)  # second start: nothing to do, nothing lost
    assert [m.slack_user_id for m in reopened.list_manual_mappings()] == ["U0NEW", "U0OLD"]
    assert reopened.delete_manual_mapping("U0NEW") is True and reopened.delete_manual_mapping("U0NEW") is False
    assert reopened.slack_users_for_plane_user("plane-new") == []
    assert reopened.delete_manual_mapping("U0OLD") is True
    assert reopened.get_user("U0OLD").plane_user_id == "plane-old"  # token identity untouched by the removal
    reopened.close()
