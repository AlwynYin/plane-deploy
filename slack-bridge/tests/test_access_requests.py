"""Self-service access requests with admin approval."""
import asyncio
import json
import sqlite3

import pytest
from cryptography.fernet import Fernet

from bridge import blocks
from bridge.access import normalize_email
from bridge.storage import DigestSettings, ProjectChannel, Storage

from . import blockkit, slack_sim
from .test_user_mappings import OLD_SCHEMA

CAROL = "U0CAROL"  # not in Plane yet; her Slack email (carol@work.example) is not her GitHub email
GH_EMAIL = "carol@users.github.example"
DM = {"type": "message", "channel_id": "D0ADMINDM", "message_ts": "1700000000.000001"}


def texts(obj) -> str:
    return json.dumps(obj, ensure_ascii=False)


def buttons(message_blocks: list) -> dict:
    return {e["action_id"]: e for b in message_blocks if b["type"] == "actions" for e in b["elements"]}


def dms(h, user: str) -> list[dict]:
    return [p for p in h.slack.of("chat.postMessage") if p["channel"] == user]


def last_home(h, user: str) -> dict:
    return [p["view"] for p in h.slack.of("views.publish") if p["user_id"] == user][-1]


@pytest.fixture
async def two_admins(h):
    """Ada and Dana are Plane workspace admins who have both used the app."""
    h.plane.add_member("dana", "Dana", "Diaz", "dana@example.com", role=20)
    h.slack.add_user("U0DANA", "Dana Diaz", "dana@example.com")
    for admin in ("U0ADMIN", "U0DANA"):
        assert (await h.ctx.identity.resolve(admin)).is_admin
    return h


async def request_access(h, user: str, email: str, note: str | None = None):
    await h.interact(slack_sim.block_action("access_request_open", user_id=user))
    await h.settle()
    view = h.slack.of("views.open")[-1]["view"]
    answers = {"email": email, **({"note": note} if note else {})}
    resp = await h.interact(slack_sim.view_submission(slack_sim.filled_view(view, answers), user_id=user))
    await h.settle()
    return resp


async def open_approval(h, admin: str, ref: str) -> dict:
    await h.interact(slack_sim.block_action("access_approve", user_id=admin, value=ref, container=DM))
    await h.settle()
    return h.slack.of("views.open")[-1]["view"]


async def approve(h, admin: str, ref: str, answers: dict | None = None):
    view = await open_approval(h, admin, ref)
    assert view.get("callback_id") == "access_approve_submit", texts(view)
    resp = await h.interact(slack_sim.view_submission(slack_sim.filled_view(view, answers or {}), user_id=admin))
    await h.settle()
    return resp


def ref_of(h, user: str = CAROL) -> str:
    return h.store.get_access_request(user).ref


# ---- requester ---------------------------------------------------------------------

def test_email_normalisation():
    assert normalize_email("  Carol.Chen+Plane@Users.GitHub.Example ") == "carol.chen+plane@users.github.example"
    assert normalize_email("mailto:a@b.co") == "a@b.co"
    assert normalize_email("1234567+carol@users.noreply.github.com") == "1234567+carol@users.noreply.github.com"
    for bad in ("", None, "carol", "carol@", "@b.co", "carol@localhost", "a b@c.co", "a@b.co, c@d.co", "a@b..co",
                "<a@b.co>", "a@b.co|x", "a`@b.co", "a@" + "x" * 250 + ".co"):
        assert normalize_email(bad) is None, bad


async def test_unmapped_user_is_offered_request_access_everywhere(h):
    await h.event({"type": "app_home_opened", "user": CAROL, "tab": "home"})
    await h.command("", CAROL, "C0NOAPP")
    await h.settle()
    home = last_home(h, CAROL)
    access = next(b for b in home["blocks"] if b.get("block_id") == "access")
    assert access["accessory"]["action_id"] == "access_request_open" and access["accessory"]["text"]["text"] == "Request access"
    assert "Request access below" in texts(home)

    refusal = h.slack.of("views.open")[-1]["view"]  # the "not mapped" modal
    assert "callback_id" not in refusal and "not mapped to a Plane member" in texts(refusal)
    assert "access_request_open" in buttons(refusal["blocks"])

    # the button inside that modal swaps the modal for the request form
    opened = slack_sim.filled_view(refusal, view_id="V_NOTMAPPED")
    await h.interact(slack_sim.block_action("access_request_open", user_id=CAROL, view=opened))
    await h.settle()
    update = h.slack.of("views.update")[-1]
    assert update["view_id"] == "V_NOTMAPPED" and update["view"]["callback_id"] == "access_request_submit"
    form = texts(update["view"])
    assert "primary email of your GitHub account" in form and "GitHub organisation" not in form and "Continue with GitHub" in form

    # when no modal can be opened, the private message carries the same button
    h.slack.errors["views.open"] = "expired_trigger_id"
    await h.command("", CAROL, "C1")
    await h.settle()
    assert "access_request_open" in buttons(h.slack.of("chat.postEphemeral")[-1]["blocks"])


async def test_mapped_user_has_nothing_to_request(h):
    await h.event({"type": "app_home_opened", "user": "U0BOB", "tab": "home"})
    await h.interact(slack_sim.block_action("access_request_open", user_id="U0BOB"))
    await h.settle()
    assert "access_request_open" not in texts(last_home(h, "U0BOB"))
    told = h.slack.of("views.open")[-1]["view"]
    assert "callback_id" not in told and "already connected to Plane as Bob Baker" in texts(told)


async def test_submit_validates_normalises_and_notifies_every_admin(two_admins):
    h = two_admins
    bad = await request_access(h, CAROL, "carol at github")
    assert bad.json() == {"response_action": "errors", "errors": {"email": "Enter one valid email address, like name@example.com."}}
    assert h.store.get_access_request(CAROL) is None

    ok = await request_access(h, CAROL, "  Carol@Users.GitHub.Example ", note="New on the\n*infra* team <!channel>")
    assert ok.text in ("", "{}")
    request = h.store.get_access_request(CAROL)
    assert (request.email, request.status, request.note) == (GH_EMAIL, "pending", "New on the\n*infra* team <!channel>")

    for admin in ("U0ADMIN", "U0DANA"):
        [dm] = dms(h, admin)
        body = texts(dm["blocks"])
        assert f"*Access request* from <@{CAROL}>" in body and f"`{GH_EMAIL}`" in body
        assert "New on the *infra* team &lt;!channel&gt;" in body  # one line, cannot ping the channel
        assert "No Plane member has this email yet" in body
        acts = buttons(dm["blocks"])
        assert acts["access_approve"]["value"] == acts["access_deny"]["value"] == request.ref
    [told] = dms(h, CAROL)
    assert "was sent to 2 Plane workspace admins: <@U0ADMIN>, <@U0DANA>" in told["text"]
    assert len(request.admin_msgs) == 2
    home = texts(last_home(h, CAROL))
    assert f"Your access request for `{GH_EMAIL}` is waiting for a Plane workspace admin." in home and "Change request" in home


async def test_resubmitting_replaces_the_pending_request(two_admins):
    h = two_admins
    await request_access(h, CAROL, "typo@users.github.example")
    first = h.store.get_access_request(CAROL)
    posts = len(h.slack.of("chat.postMessage"))

    await request_access(h, CAROL, "typo@users.github.example")  # the same again: nothing new is sent
    assert h.store.get_access_request(CAROL).request_id == first.request_id
    assert len(h.slack.of("chat.postMessage")) == posts + 1  # only "already waiting" to Carol
    assert "is waiting for a Plane workspace admin" in dms(h, CAROL)[-1]["text"]

    await request_access(h, CAROL, GH_EMAIL)  # corrected
    second = h.store.get_access_request(CAROL)
    assert second.request_id != first.request_id and second.email == GH_EMAIL and second.status == "pending"
    assert len(h.store.list_access_requests("pending")) == 1  # one request per Slack user
    closed = [u for u in h.slack.of("chat.update") if "replaced by a newer request" in texts(u["blocks"])]
    assert len(closed) == 2 and all("access_approve" not in texts(u["blocks"]) for u in closed)
    assert len([d for d in dms(h, "U0ADMIN") if GH_EMAIL in texts(d["blocks"])]) == 1

    # the old DM's button cannot act on the new request
    stale = await open_approval(h, "U0ADMIN", first.ref)
    assert "callback_id" not in stale and "no longer exists" in texts(stale)
    assert h.store.get_access_request(CAROL).status == "pending" and h.plane.invitations == {}


async def test_no_admin_reachable_is_said_plainly(h):
    """Nobody who resolves to a Plane admin has used the app: no DM can be sent."""
    await request_access(h, CAROL, GH_EMAIL)
    assert h.store.get_access_request(CAROL).status == "pending"
    [told] = dms(h, CAROL)
    assert "*nobody was notified*" in told["text"] and "was sent to" not in told["text"]
    assert [p for p in h.slack.of("chat.postMessage") if p["channel"] != CAROL] == []
    # it is still waiting on the admin's Home tab once one shows up
    await h.event({"type": "app_home_opened", "user": "U0ADMIN", "tab": "home"})
    await h.settle()
    home = last_home(h, "U0ADMIN")
    assert f"<@{CAROL}> · *pending approval*" in texts(home)
    assert buttons(home["blocks"])["access_approve"]["value"] == ref_of(h)


# ---- approve: invitation now, the rest when the person has joined -----------------------

async def test_approve_invites_and_activates_after_first_sign_in(two_admins):
    h = two_admins
    await request_access(h, CAROL, GH_EMAIL)
    view = await open_approval(h, "U0DANA", ref_of(h))
    assert [o["text"]["text"] for o in next(b for b in view["blocks"] if b.get("block_id") == "role")["element"]["options"]] == ["Member", "Guest"]
    assert next(b for b in view["blocks"] if b.get("block_id") == "role")["element"]["initial_option"]["value"] == "15"
    project_block = next(b for b in view["blocks"] if b.get("block_id") == "projects")
    assert project_block["element"]["type"] == "multi_static_select" and project_block["optional"] is True
    h.slack.calls.clear()

    resp = await h.interact(slack_sim.view_submission(
        slack_sim.filled_view(view, {"projects": [h.plane.project_id]}), user_id="U0DANA"))
    await h.settle()
    assert resp.text in ("", "{}")
    [(_, _, invite_body, key)] = h.plane.calls("POST", r"/invitations/$")
    assert invite_body == {"email": GH_EMAIL, "role": 15} and key == "bot-key"
    request = h.store.get_access_request(CAROL)
    assert (request.status, request.decided_by, request.role, request.project_ids) == ("approved", "U0DANA", 15, (h.plane.project_id,))
    assert request.invitation_id == next(iter(h.plane.invitations))

    [how] = dms(h, CAROL)  # the requester is told how to get in
    body = texts(how["blocks"])
    for needle in ("approved by <@U0DANA>", "https://plane.example.com/", "Continue with GitHub", f"`{GH_EMAIL}`",
                   "accept it", "https://plane.example.com/invitations/", "the next time you open this app"):  # (polling is off in tests)
        assert needle in body, needle
    closed = h.slack.of("chat.update")  # both admins' DMs lose their buttons
    assert len(closed) == 2 and all("approved by <@U0DANA>; waiting for their first sign-in" in texts(u["blocks"]) for u in closed)
    assert "Invited" in dms(h, "U0DANA")[-1]["text"]

    # nothing is connected yet: the Plane user does not exist
    assert (await h.ctx.identity.resolve(CAROL)).plane_user is None
    assert await h.ctx.access.check_waiting(force=True) == 0
    assert h.plane.calls("POST", r"/members/$") == []
    home = texts(last_home(h, "U0DANA"))
    assert f"<@{CAROL}> · `{GH_EMAIL}` · *approved – waiting for first sign-in* (by <@U0DANA>)" in home

    # Carol signs in to Plane with GitHub and accepts the invitation there
    member = h.plane.join("carol", "Carol", "Chen", GH_EMAIL)
    h.slack.calls.clear()
    assert await h.ctx.access.check_waiting(force=True) == 1
    [(_, _, add_body, _)] = h.plane.calls("POST", r"/members/$")
    assert add_body == {"member": member["id"], "role": 15}
    mapping = h.store.get_manual_mapping(CAROL)
    assert (mapping.plane_user_id, mapping.created_by) == (member["id"], "access:U0DANA")
    assert h.store.get_access_request(CAROL).status == "active"
    assert h.store.slack_users_for_plane_user(member["id"]) == [CAROL]
    [done] = dms(h, CAROL)
    assert "You are connected to Plane as *Carol Chen*" in texts(done["blocks"]) and "Bridge Demo" in texts(done["blocks"])
    assert await h.ctx.access.check_waiting(force=True) == 0  # nothing left; nothing is repeated
    assert len(h.plane.calls("POST", r"/members/$")) == 1 and len(dms(h, CAROL)) == 1

    # she can work from Slack now, in the project she was added to
    await h.command("", CAROL)
    await h.settle()
    create = h.slack.of("views.open")[-1]["view"]
    assert create["callback_id"] == "create_work_item" and "not a member of this project" not in texts(create)
    await h.event({"type": "app_home_opened", "user": "U0ADMIN", "tab": "home"})
    await h.settle()
    assert f"• <@{CAROL}> · `{GH_EMAIL}` · active" in texts(last_home(h, "U0ADMIN"))


async def test_activation_happens_when_the_person_next_uses_slack(two_admins):
    """No waiting for the poll: any use of the app by the requester checks at once."""
    h = two_admins
    await request_access(h, CAROL, GH_EMAIL)
    await approve(h, "U0ADMIN", ref_of(h), {"projects": [h.plane.project_id]})
    await h.command("", CAROL)
    await h.settle()
    waiting = h.slack.of("views.open")[-1]["view"]
    assert "callback_id" not in waiting and "was approved. Sign in to" in texts(waiting)  # told what is still to do

    h.plane.join("carol", "Carol", "Chen", GH_EMAIL)
    h.ctx.access._checked_at.clear()  # (the 20 s per-user throttle on these checks)
    await h.command("", CAROL)
    await h.settle()
    assert h.slack.of("views.open")[-1]["view"]["callback_id"] == "create_work_item"
    assert h.store.get_access_request(CAROL).status == "active" and "carol" in h.plane.project_member_keys


async def test_background_poll_activates_without_anyone_touching_slack(two_admins):
    h = two_admins
    await request_access(h, CAROL, GH_EMAIL)
    await approve(h, "U0ADMIN", ref_of(h))
    poll = asyncio.create_task(h.ctx.access.poll_loop(0.02), name="access-poll")
    try:
        await asyncio.sleep(0.1)
        assert h.store.get_access_request(CAROL).status == "approved"
        member = h.plane.join("carol", "Carol", "Chen", GH_EMAIL)
        for _ in range(100):
            if h.store.get_access_request(CAROL).status == "active":
                break
            await asyncio.sleep(0.02)
    finally:
        poll.cancel()
    assert h.store.get_access_request(CAROL).status == "active"
    assert h.store.get_manual_mapping(CAROL).plane_user_id == member["id"]


async def test_guest_role_is_carried_to_the_invitation_and_the_projects(two_admins):
    h = two_admins
    await request_access(h, CAROL, GH_EMAIL)
    await approve(h, "U0ADMIN", ref_of(h), {"role": "5", "projects": [h.plane.project_id]})
    assert h.plane.calls("POST", r"/invitations/$")[0][2] == {"email": GH_EMAIL, "role": 5}
    member = h.plane.join("carol", "Carol", "Chen", GH_EMAIL)
    assert await h.ctx.access.check_waiting(force=True) == 1
    assert h.plane.calls("POST", r"/members/$")[0][2] == {"member": member["id"], "role": 5}


async def test_resolution_uses_the_approved_email_as_soon_as_the_member_exists(two_admins):
    """Order: token, manual mapping, approved email, Slack email."""
    h = two_admins
    await request_access(h, CAROL, GH_EMAIL)
    await approve(h, "U0ADMIN", ref_of(h))
    member = h.plane.join("carol", "Carol", "Chen", GH_EMAIL)
    h.ctx.plane.cache.invalidate("ws_members")
    identity = await h.ctx.identity.resolve(CAROL)  # before any activation ran
    assert (identity.plane_user["id"], identity.matched_by) == (member["id"], "approved")
    h.store.set_manual_mapping(CAROL, h.plane.uid("bob"), created_by="U0ADMIN")
    assert (await h.ctx.identity.resolve(CAROL)).matched_by == "manual"  # an admin's explicit mapping wins
    h.store.delete_manual_mapping(CAROL)
    # a merely pending request never resolves, even if the email is a member's
    await request_access(h, "U0GUEST", "alice@example.com")
    assert (await h.ctx.identity.resolve("U0GUEST")).plane_user is None


# ---- the email already belongs to a member ----------------------------------------------

async def test_existing_member_email_still_needs_approval_then_maps_at_once(two_admins):
    h = two_admins
    member = h.plane.add_member("carol", "Carol", "Chen", GH_EMAIL, project=False)
    await request_access(h, CAROL, GH_EMAIL)
    # claiming an email is not enough: nothing is mapped until an admin approves
    assert (await h.ctx.identity.resolve(CAROL)).plane_user is None
    assert h.store.get_manual_mapping(CAROL) is None
    [dm] = dms(h, "U0ADMIN")
    assert "This email already belongs to Plane member *Carol Chen*" in texts(dm["blocks"])
    assert "make sure it is really theirs" in texts(dm["blocks"])

    view = await open_approval(h, "U0ADMIN", ref_of(h))
    assert not any(b.get("block_id") == "role" for b in view["blocks"])  # the member already has a role
    assert "already belongs to Plane member" in texts(view)
    h.slack.calls.clear()
    await h.interact(slack_sim.view_submission(slack_sim.filled_view(view, {"projects": [h.plane.project_id]}), user_id="U0ADMIN"))
    await h.settle()
    assert h.plane.calls("POST", r"/invitations/$") == [] and h.plane.invitations == {}  # no invitation for a member
    assert h.store.get_access_request(CAROL).status == "active"
    assert h.store.get_manual_mapping(CAROL).plane_user_id == member["id"]
    assert "carol" in h.plane.project_member_keys
    assert "You are connected to Plane as *Carol Chen*" in texts(dms(h, CAROL)[-1]["blocks"])
    assert "now connected to Plane member Carol Chen" in dms(h, "U0ADMIN")[-1]["text"]


async def test_claiming_an_admins_email_is_flagged_to_the_approver(two_admins):
    h = two_admins
    await request_access(h, "U0GUEST", "dana@example.com")
    body = texts(dms(h, "U0ADMIN")[-1]["blocks"])
    assert "already belongs to Plane member *Dana Diaz* (a workspace *admin*)" in body
    assert (await h.ctx.identity.resolve("U0GUEST")).is_admin is False


# ---- deny, revoke ------------------------------------------------------------------------

async def test_deny_tells_the_requester_and_closes_the_admin_messages(two_admins):
    h = two_admins
    await request_access(h, CAROL, GH_EMAIL)
    ref = ref_of(h)
    h.slack.calls.clear()
    await h.interact(slack_sim.block_action("access_deny", user_id="U0ADMIN", value=ref, container=DM))
    await h.settle()
    request = h.store.get_access_request(CAROL)
    assert (request.status, request.decided_by) == ("denied", "U0ADMIN") and h.plane.invitations == {}
    [told] = dms(h, CAROL)
    assert "was denied by <@U0ADMIN>" in told["text"] and "new request" in told["text"]
    assert len([u for u in h.slack.of("chat.update") if "denied by <@U0ADMIN>" in texts(u["blocks"])]) == 2
    assert "pending approval" not in texts(last_home(h, "U0ADMIN"))

    # Dana clicks Approve on her stale DM a moment later
    late = await open_approval(h, "U0DANA", ref)
    assert "callback_id" not in late and "was already denied by <@U0ADMIN>" in texts(late)
    # Carol may ask again
    await h.event({"type": "app_home_opened", "user": CAROL, "tab": "home"})
    await h.settle()
    assert "was denied. You can send a new one." in texts(last_home(h, CAROL))
    await request_access(h, CAROL, GH_EMAIL)
    assert h.store.get_access_request(CAROL).status == "pending"


async def test_revoke_before_first_sign_in_deletes_the_invitation(two_admins):
    h = two_admins
    await request_access(h, CAROL, GH_EMAIL)
    await approve(h, "U0ADMIN", ref_of(h), {"projects": [h.plane.project_id]})
    assert len(h.plane.invitations) == 1
    home = last_home(h, "U0ADMIN")
    revoke = next(b["accessory"] for b in home["blocks"] if b.get("block_id") == f"access_{CAROL}")
    assert revoke["action_id"] == "access_revoke" and "confirm" in revoke
    h.slack.calls.clear()
    await h.interact(slack_sim.block_action("access_revoke", user_id="U0DANA", value=revoke["value"]))
    await h.settle()
    assert h.plane.invitations == {} and len(h.plane.calls("DELETE", r"/invitations/")) == 1
    request = h.store.get_access_request(CAROL)
    assert (request.status, request.decided_by) == ("revoked", "U0DANA")
    assert "was withdrawn by <@U0DANA> before you joined" in dms(h, CAROL)[-1]["text"]
    assert CAROL not in texts(last_home(h, "U0DANA"))
    assert await h.ctx.access.check_waiting(force=True) == 0 and h.store.get_manual_mapping(CAROL) is None

    # a second click, or another admin's, finds nothing left to do
    await h.interact(slack_sim.block_action("access_revoke", user_id="U0ADMIN", value=revoke["value"]))
    await h.settle()
    assert len(h.plane.calls("DELETE", r"/invitations/")) == 1
    assert "was approved and then revoked by <@U0DANA>" in dms(h, "U0ADMIN")[-1]["text"]


async def test_revoke_after_the_person_joined_connects_them_and_removes_nobody(two_admins):
    h = two_admins
    await request_access(h, CAROL, GH_EMAIL)
    await approve(h, "U0ADMIN", ref_of(h))
    ref = ref_of(h)
    h.plane.join("carol", "Carol", "Chen", GH_EMAIL)
    await h.interact(slack_sim.block_action("access_revoke", user_id="U0ADMIN", value=ref))
    await h.settle()
    assert h.store.get_access_request(CAROL).status == "active"
    assert h.plane.users["carol"]["is_active"] is True and h.plane.calls("DELETE", r"") == []
    assert "had already joined Plane" in dms(h, "U0ADMIN")[-1]["text"]


async def test_changing_the_email_after_approval_withdraws_the_first_invitation(two_admins):
    h = two_admins
    await request_access(h, CAROL, "typo@users.github.example")
    await approve(h, "U0ADMIN", ref_of(h))
    assert [i["email"] for i in h.plane.invitations.values()] == ["typo@users.github.example"]
    await request_access(h, CAROL, "typo@users.github.example")  # same email again keeps the approval
    assert h.store.get_access_request(CAROL).status == "approved" and len(h.plane.invitations) == 1
    await request_access(h, CAROL, GH_EMAIL)
    assert h.plane.invitations == {}  # nobody can sign up with the mistyped address any more
    request = h.store.get_access_request(CAROL)
    assert (request.status, request.email, request.invitation_id) == ("pending", GH_EMAIL, None)


# ---- races and permissions ---------------------------------------------------------------

async def test_two_admins_approving_at_once_process_it_once(two_admins):
    h = two_admins
    await request_access(h, CAROL, GH_EMAIL)
    ref = ref_of(h)
    ada_view = await open_approval(h, "U0ADMIN", ref)
    dana_view = await open_approval(h, "U0DANA", ref)
    h.slack.calls.clear()
    real_projects = h.ctx.plane.projects

    async def slow_projects(**kw):  # both submissions have read "pending" before either claims the request
        await asyncio.sleep(0.05)
        return await real_projects(**kw)

    h.ctx.plane.projects = slow_projects
    ada, dana = await asyncio.gather(
        h.interact(slack_sim.view_submission(slack_sim.filled_view(ada_view, {"role": "15"}), user_id="U0ADMIN")),
        h.interact(slack_sim.view_submission(slack_sim.filled_view(dana_view, {"role": "5"}), user_id="U0DANA")),
    )
    await h.settle()
    answers = sorted([ada.text, dana.text], key=len)
    assert answers[0] in ("", "{}")  # one went through
    loser = json.loads(answers[1])
    assert loser["response_action"] == "update" and "was already approved by" in texts(loser["view"])
    assert blockkit.view_problems(loser["view"]) == []
    h.ctx.plane.projects = real_projects
    assert len(h.plane.calls("POST", r"/invitations/$")) == 1 and len(h.plane.invitations) == 1
    assert len([d for d in dms(h, CAROL) if "approved" in d["text"]]) == 1
    winner = h.store.get_access_request(CAROL)
    assert winner.status == "approved" and winner.role == (15 if winner.decided_by == "U0ADMIN" else 5)

    # deny after approve, and approve again, are refused too
    await h.interact(slack_sim.block_action("access_deny", user_id="U0DANA", value=ref, container=DM))
    await h.settle()
    assert h.store.get_access_request(CAROL).status == "approved"
    assert not any("denied" in d["text"] for d in dms(h, CAROL))
    assert "was already approved by" in h.slack.of("chat.postEphemeral")[-1]["text"]


def test_storage_moves_a_request_exactly_once(tmp_path):
    store = Storage(tmp_path / "bridge.db", Fernet.generate_key().decode())
    request, replaced = store.submit_access_request("U1", "a@b.co", None)
    assert replaced is None and request.status == "pending"
    assert store.move_access_request(request, "approved", decided_by="A1", role=15, project_ids=["p1", "p2"]) is True
    assert store.move_access_request(request, "approved", decided_by="A2", role=5) is False  # second admin loses
    assert store.move_access_request(request, "denied", decided_by="A2") is False
    current = store.get_access_request("U1")
    assert (current.status, current.decided_by, current.role, current.project_ids) == ("approved", "A1", 15, ("p1", "p2"))
    assert store.move_access_request(current, "active", plane_user_id="pl") is True
    assert store.move_access_request(current, "active", plane_user_id="pl") is False  # activation runs once
    newer, old = store.submit_access_request("U1", "c@d.co", "hi")
    assert old.status == "active" and newer.request_id != request.request_id and newer.role is None
    assert store.move_access_request(current, "revoked") is False  # a replaced request cannot be acted on
    assert [r.email for r in store.list_access_requests("pending", "approved", "active")] == ["c@d.co"]
    store.close()


async def test_only_admins_can_decide(two_admins):
    h = two_admins
    await request_access(h, CAROL, GH_EMAIL)
    ref = ref_of(h)
    for user in ("U0BOB", CAROL):  # a plain member, and the requester herself
        refused = await open_approval(h, user, ref)
        assert "callback_id" not in refused
        await h.interact(slack_sim.block_action("access_deny", user_id=user, value=ref, container=DM))
        await h.interact(slack_sim.block_action("access_revoke", user_id=user, value=ref))
        await h.settle()
    assert "Only Plane workspace admins can manage access requests" in texts(await open_approval(h, "U0BOB", ref))
    assert "not mapped to a Plane member" in texts(await open_approval(h, CAROL, ref))

    # posting the admin's approval modal as someone else changes nothing
    view = await open_approval(h, "U0ADMIN", ref)
    filled = slack_sim.filled_view(view, {"projects": [h.plane.project_id]})
    for user in ("U0BOB", CAROL):
        resp = await h.interact(slack_sim.view_submission(filled, user_id=user))
        assert resp.json()["response_action"] == "update" and "callback_id" not in resp.json()["view"]
    await h.settle()
    assert h.store.get_access_request(CAROL).status == "pending" and h.plane.invitations == {}
    for user in ("U0BOB", CAROL):
        await h.event({"type": "app_home_opened", "user": user, "tab": "home"})
    await h.settle()
    assert "Access requests" not in texts(last_home(h, "U0BOB")) and "access_approve" not in texts(last_home(h, CAROL))

    # ...and an admin demoted in Plane after opening the modal is refused at submit
    h.plane.users["admin"]["role"] = 15
    h.ctx.plane.cache.invalidate("ws_members")
    resp = await h.interact(slack_sim.view_submission(filled, user_id="U0ADMIN"))
    assert "Only Plane workspace admins can manage access requests" in texts(resp.json()["view"])
    assert h.store.get_access_request(CAROL).status == "pending" and h.plane.invitations == {}


async def test_plane_refusing_the_invitation_puts_the_request_back(two_admins):
    h = two_admins
    await request_access(h, CAROL, GH_EMAIL)
    h.plane.users["bot"]["role"] = 15  # the bridge's bot is not a workspace admin: Plane answers 403
    await approve(h, "U0ADMIN", ref_of(h))
    assert h.store.get_access_request(CAROL).status == "pending" and h.plane.invitations == {}
    told = dms(h, "U0ADMIN")[-1]["text"]
    assert "could not be completed" in told and "must be a workspace admin" in told
    assert not any("approved" in d["text"] for d in dms(h, CAROL))  # the requester is not told it worked
    assert "access_approve" in texts(last_home(h, "U0ADMIN"))  # still there to retry

    h.plane.users["bot"]["role"] = 20
    await approve(h, "U0ADMIN", ref_of(h))
    assert h.store.get_access_request(CAROL).status == "approved" and len(h.plane.invitations) == 1


async def test_email_already_invited_in_plane_is_approved_without_owning_that_invitation(two_admins):
    h = two_admins
    h.plane.invitations["by-hand"] = {"id": "by-hand", "email": GH_EMAIL, "role": 15}
    await request_access(h, CAROL, GH_EMAIL)
    await approve(h, "U0ADMIN", ref_of(h))
    request = h.store.get_access_request(CAROL)
    assert request.status == "approved" and request.invitation_id is None
    await h.interact(slack_sim.block_action("access_revoke", user_id="U0ADMIN", value=request.ref))
    await h.settle()
    assert "by-hand" in h.plane.invitations  # revoking does not delete an invitation someone else made


async def test_an_admins_own_mapping_is_not_overwritten_and_removal_clears_the_active_request(two_admins):
    h = two_admins
    await request_access(h, CAROL, GH_EMAIL)
    await approve(h, "U0ADMIN", ref_of(h))
    h.store.set_manual_mapping(CAROL, h.plane.uid("bob"), created_by="U0DANA")  # Dana maps her by hand meanwhile
    h.plane.join("carol", "Carol", "Chen", GH_EMAIL)
    assert await h.ctx.access.check_waiting(force=True) == 1
    assert h.store.get_manual_mapping(CAROL).plane_user_id == h.plane.uid("bob")  # the explicit choice stands
    assert h.store.get_access_request(CAROL).status == "active"

    await h.interact(slack_sim.block_action("usermap_remove", user_id="U0ADMIN"))
    await h.settle()
    remove = h.slack.of("views.open")[-1]["view"]
    await h.interact(slack_sim.view_submission(slack_sim.filled_view(remove, {"slack_user": CAROL}), user_id="U0ADMIN"))
    await h.settle()
    assert h.store.get_manual_mapping(CAROL) is None and h.store.get_access_request(CAROL) is None
    assert (await h.ctx.identity.resolve(CAROL)).plane_user is None  # not silently re-connected by the old approval
    assert CAROL not in texts(last_home(h, "U0ADMIN"))


# ---- limits and migration ------------------------------------------------------------------

def test_admin_home_with_everything_full_stays_within_slack_limits(tmp_path):
    store = Storage(tmp_path / "bridge.db", Fernet.generate_key().decode())
    rows = []
    for i in range(60):
        request, _ = store.submit_access_request(f"U{i:09d}", f"person{i}@users.github.example", "note " * 90)
        member = {"id": f"p{i}", "first_name": "Existing", "last_name": "Member", "role": 20} if i % 2 else None
        if i >= 20:
            store.move_access_request(request, "approved", decided_by="U0ADMIN", role=15)
            request = store.get_access_request(request.slack_user_id)
        if i >= 40:
            store.move_access_request(request, "active", plane_user_id=f"p{i}")
            request = store.get_access_request(request.slack_user_id)
        rows.append((request, member))
    members = [{"id": f"p{i}", "first_name": "First" * 4, "last_name": f"Last{i}", "email": f"person{i}@a-long-domain.example"} for i in range(700)]
    home = blocks.home_view(
        slack_user_id="U1", slack_email="a@b.c", plane_member={"first_name": "Ada"}, matched_by="manual", has_token=False,
        dm_enabled=False, is_admin=True, project_names={}, plane_url="https://plane.example.com/acme/",
        mappings=[ProjectChannel(id=i, project_id=f"p{i}", channel=f"C{i}", on_created=True, on_state=True, on_comment=True, on_done=True) for i in range(120)],
        user_mappings=[(f"U{i:09d}", None if i % 50 == 0 else members[i]) for i in range(700)],
        access_requests=rows, plane_base_url="https://plane.example.com",
        digests={i: DigestSettings(mapping_id=i, enabled=True, cron="0 22 * * " + "1," * 40 + "2", at_channel=True) for i in range(120)},
        triage=([f"C{i:010d}" for i in range(300)], [f"G{i:010d}" for i in range(300)], "eyes", "memo"))
    assert blockkit.view_problems(home) == []
    assert len(home["blocks"]) <= 100
    body = texts(home)
    for needle in ("…and 80 more that do not fit on this page.", "…and 14 more pending", "…and 14 more waiting for their first sign-in",
                   "mapping_add", "usermap_add", "usermap_remove", "access_approve", "access_deny", "access_revoke", "· active",
                   "triage_add", "triage_remove", "Digest: `0 22"):
        assert needle in body, needle
    assert body.count("pending approval") == 6 and body.count("waiting for first sign-in*") == 6
    assert home["blocks"][-1]["elements"][0]["text"].startswith("Plane: ")
    store.close()


def test_new_views_and_messages_pass_the_block_kit_lint(tmp_path):
    store = Storage(tmp_path / "bridge.db", Fernet.generate_key().decode())
    request, _ = store.submit_access_request("U0123456789", "x" * 180 + "@users.github.example", "n" * 500)
    member = {"id": "p", "first_name": "N" * 200, "role": 20}
    projects = [{"id": f"{i:08d}-aaaa-bbbb-cccc-dddddddddddd", "identifier": f"P{i}", "name": "n" * 90} for i in range(150)]
    base = "https://plane.example.com"
    for view in (
        blocks.access_request_modal(), blocks.access_request_modal("a@b.co", "n" * 500),
        blocks.access_approve_modal(request, projects=projects, member=None),
        blocks.access_approve_modal(request, projects=[], member=member),
        blocks.not_mapped_modal("t" * 500, request, base), blocks.not_mapped_modal("t", None, base),
    ):
        assert blockkit.view_problems(view) == []
    assert len(blocks.access_approve_modal(request, projects=projects, member=None)["blocks"][2]["element"]["options"]) == 100
    store.move_access_request(request, "approved", decided_by="U0ADMIN", role=15)
    approved = store.get_access_request("U0123456789")
    for message in (
        blocks.access_request_message(request, None), blocks.access_request_message(request, member),
        blocks.access_request_message(request, None, closed="approved by <@U0ADMIN>; waiting for their first sign-in."),
        blocks.access_approved_message(approved, base, 60), blocks.access_approved_message(approved, base, 0),
        blocks.access_active_message(member, ["p" * 80] * 30, ["q" * 80] * 30),
        blocks.not_mapped_blocks("t", approved, base),
    ):
        assert blockkit.message_problems(message, "x") == []
    store.close()


def test_database_from_earlier_releases_gains_access_requests(tmp_path):
    key = Fernet.generate_key().decode()
    path = tmp_path / "bridge.db"
    old = sqlite3.connect(path)
    old.executescript(OLD_SCHEMA)  # the first release...
    old.executescript("CREATE TABLE user_mappings (slack_user_id TEXT PRIMARY KEY, plane_user_id TEXT NOT NULL, created_by TEXT, created_at REAL NOT NULL);")
    old.execute("INSERT INTO user_mappings VALUES ('U0OLD', 'plane-old', 'U0ADMIN', 1.0)")  # ...plus the mappings release
    old.execute("INSERT INTO users (slack_user_id, plane_user_id, updated_at) VALUES ('U0OLD', 'plane-old', 1.0)")
    old.commit()
    old.close()
    store = Storage(path, key)
    assert store.get_manual_mapping("U0OLD").plane_user_id == "plane-old" and store.list_access_requests("pending") == []
    request, _ = store.submit_access_request("U0NEW", "new@b.co", None)
    store.note_access_request(request, admin_msgs=[("D1", "1.1")], invitation_id="inv")
    store.close()
    again = Storage(path, key)
    kept = again.get_access_request("U0NEW")
    assert (kept.email, kept.admin_msgs, kept.invitation_id) == ("new@b.co", (("D1", "1.1"),), "inv")
    again.close()
