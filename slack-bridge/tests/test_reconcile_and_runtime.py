"""Deleted Plane comments (no webhook exists for them), the listening socket, the manifest."""
import re
import socket
from pathlib import Path

import pytest
import yaml

from bridge.__main__ import listening_socket

CH = "C0THREAD"
ROOT = "1700000100.000100"
MANIFEST = Path(__file__).resolve().parents[1] / "slack-app-manifest.yaml"
HANDLERS = (Path(__file__).resolve().parents[1] / "bridge" / "slack_handlers.py").read_text()


async def mirrored_plane_comment(h, issue, n: int) -> dict:
    comment = {"id": f"eeeeeeee-0000-0000-0000-00000000000{n}", "issue": issue["id"], "project": h.plane.project_id,
               "comment_html": f"<p>plane {n}</p>", "external_source": None, "external_id": None,
               "actor": h.plane.uid("alice"), "created_by": h.plane.uid("alice")}
    h.plane.comments[comment["id"]] = comment
    await h.webhook(h.plane.webhook("issue_comment", "created", comment, actor="alice"), delivery=f"rec-{n}")
    await h.settle()
    return comment


async def test_reconcile_removes_slack_mirror_of_deleted_plane_comment(h):
    issue = h.plane.add_issue("Reconcile")
    h.store.link_thread(CH, ROOT, h.plane.project_id, issue["id"], sync=True)
    gone = await mirrored_plane_comment(h, issue, 1)
    kept = await mirrored_plane_comment(h, issue, 2)
    await h.event({"type": "message", "channel": CH, "user": "U0BOB", "text": "from slack", "ts": "1700000200.000200", "thread_ts": ROOT})
    await h.settle()
    slack_origin = next(c for c in h.plane.comments.values() if c["external_source"] == "slack")
    assert h.store.synced_issues(since=0, limit=5) == [(h.plane.project_id, issue["id"])]

    assert await h.processor.reconcile_issue(h.plane.project_id, issue["id"]) == 0
    assert h.slack.of("chat.delete") == []  # nothing is deleted while Plane still has the comments

    [gone_ref] = h.store.messages_for_comment(gone["id"])
    del h.plane.comments[gone["id"]]
    del h.plane.comments[slack_origin["id"]]
    assert await h.processor.reconcile_issue(h.plane.project_id, issue["id"]) == 2
    [deleted] = h.slack.of("chat.delete")  # only the bot's own mirror; the user's Slack message is not ours to delete
    assert (deleted["channel"], deleted["ts"]) == (CH, gone_ref.ts)
    assert h.store.messages_for_comment(gone["id"]) == [] and h.store.comment_for_message(CH, "1700000200.000200") is None
    assert len(h.store.messages_for_comment(kept["id"])) == 1


async def test_reconcile_never_deletes_when_the_work_item_cannot_be_read(h):
    issue = h.plane.add_issue("Vanishing")
    h.store.link_thread(CH, ROOT, h.plane.project_id, issue["id"], sync=True)
    comment = await mirrored_plane_comment(h, issue, 3)
    del h.plane.issues[issue["id"]]  # Plane answers 404 for its comments now
    assert await h.processor.reconcile_issue(h.plane.project_id, issue["id"]) == 0
    assert h.slack.of("chat.delete") == []
    assert h.store.messages_for_comment(comment["id"]) == []  # no longer tracked, so it is not polled forever


async def test_reconcile_skips_issues_without_mirrors(h):
    issue = h.plane.add_issue("Quiet")
    assert await h.processor.reconcile_issue(h.plane.project_id, issue["id"]) == 0
    assert h.plane.calls("GET", r"/comments/$") == []  # no Plane request spent


def _get(family: int, host: str, port: int) -> bytes:
    with socket.socket(family, socket.SOCK_STREAM) as client:
        client.settimeout(2)
        client.connect((host, port))
        return b"ok"


def test_listening_socket_accepts_ipv4_and_ipv6():
    if not socket.has_ipv6:
        pytest.skip("no IPv6 on this host")
    probe = socket.socket()
    probe.bind(("127.0.0.1", 0))
    port = probe.getsockname()[1]
    probe.close()
    sock = listening_socket(port)
    try:
        sock.listen(2)
        assert sock.family == socket.AF_INET6
        assert _get(socket.AF_INET, "127.0.0.1", port) == b"ok"
        assert _get(socket.AF_INET6, "::1", port) == b"ok"
    finally:
        sock.close()


def test_manifest_matches_the_handlers():
    text = MANIFEST.read_text()
    manifest = yaml.safe_load(text)
    urls = [
        manifest["features"]["slash_commands"][0]["url"],
        manifest["settings"]["event_subscriptions"]["request_url"],
        manifest["settings"]["interactivity"]["request_url"],
        manifest["settings"]["interactivity"]["message_menu_options_url"],
    ]
    assert urls == ["__BASE_URL__/slack/events"] * 4
    assert manifest["features"]["unfurl_domains"] == ["__PLANE_HOST__"]
    assert manifest["features"]["app_home"]["home_tab_enabled"] is True
    assert manifest["settings"]["socket_mode_enabled"] is False and manifest["settings"]["token_rotation_enabled"] is False
    assert manifest["settings"]["interactivity"]["is_enabled"] is True

    command = manifest["features"]["slash_commands"][0]["command"]
    assert f'@app.command("{command}")' in HANDLERS
    shortcuts = manifest["features"]["shortcuts"]
    assert [(s["name"], s["type"]) for s in shortcuts] == [("Create work item", "message"), ("Link work item", "message")]
    for shortcut in shortcuts:
        assert f'@app.shortcut("{shortcut["callback_id"]}")' in HANDLERS
        assert len(shortcut["name"]) <= 24 and len(shortcut["description"]) <= 150

    handled_events = set(re.findall(r'@app\.event\("([a-z_]+)"\)', HANDLERS))
    subscribed = {e.split(".")[0] for e in manifest["settings"]["event_subscriptions"]["bot_events"]}
    assert subscribed == handled_events == {"app_home_opened", "app_mention", "link_shared", "message"}

    scopes = set(manifest["oauth_config"]["scopes"]["bot"])
    assert scopes == {"commands", "chat:write", "links:read", "links:write", "users:read", "users:read.email",
                      "channels:history", "groups:history", "reactions:write", "app_mentions:read",
                      "channels:read", "groups:read"}
    assert "user" not in manifest["oauth_config"]["scopes"]  # no user-token scopes
