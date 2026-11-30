"""Inbound requests are authenticated before anything else happens."""
import hashlib
import hmac
import json
import time

from bridge.service import verify_plane_signature

from . import slack_sim
from .conftest import SIGNING_SECRET, WEBHOOK_SECRET


def _sig(secret: str, body: bytes) -> str:
    return hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()


def test_plane_signature_accepts_exact_body_only():
    body = b'{"event": "issue", "action": "created"}'
    good = _sig("plane_wh_abc", body)
    assert verify_plane_signature("plane_wh_abc", body, good)
    assert verify_plane_signature("plane_wh_abc", body, good.upper())  # hex case does not matter
    assert not verify_plane_signature("plane_wh_abc", body + b" ", good)  # body tampered
    assert not verify_plane_signature("plane_wh_other", body, good)  # wrong secret
    assert not verify_plane_signature("plane_wh_abc", body, good[:-1] + ("0" if good[-1] != "0" else "1"))
    assert not verify_plane_signature("plane_wh_abc", body, None)
    assert not verify_plane_signature("plane_wh_abc", body, "")
    assert not verify_plane_signature("", body, _sig("", body))  # an empty secret never verifies


def test_plane_signature_matches_how_plane_signs():
    """Plane signs json.dumps(payload) and sends the same bytes (requests json=)."""
    payload = {"event": "issue_comment", "action": "created", "data": {"comment_html": "<p>héllo</p>"}}
    raw = json.dumps(payload).encode("utf-8")
    assert verify_plane_signature("s3cret", raw, _sig("s3cret", raw))


async def test_webhook_endpoint_rejects_bad_or_missing_signature(h):
    payload = h.plane.webhook("project", "updated", {"id": "p"})
    bad = await h.webhook(payload, signature="0" * 64)
    assert bad.status_code == 401
    raw = json.dumps(payload).encode()
    missing = await h.http.post("/plane/webhook", content=raw, headers={"Content-Type": "application/json"})
    assert missing.status_code == 401
    wrong_secret = await h.webhook(payload, signature=_sig("not-the-secret", raw))
    assert wrong_secret.status_code == 401
    assert h.processor.queue.empty()
    ok = await h.webhook(payload, delivery="sig-ok")
    assert ok.status_code == 200 and ok.json() == {"ok": True}


async def test_webhook_for_another_workspace_is_ignored(h):
    payload = h.plane.webhook("project", "updated", {"id": "p"})
    payload["workspace_slug"] = "someone-else"
    resp = await h.webhook(payload, delivery="other-ws")
    assert resp.status_code == 200 and resp.json()["ignored"] == "other workspace"
    assert h.processor.queue.empty()


async def test_slack_endpoint_rejects_bad_signature(h):
    headers, body = slack_sim.command_request(SIGNING_SECRET, command="/plane", text="help", user_id="U0BOB", channel_id="C1")
    tampered = dict(headers, **{"X-Slack-Signature": "v0=" + "0" * 64})
    assert (await h.post_slack(tampered, body)).status_code == 401
    wrong = slack_sim.command_request("another-secret", command="/plane", text="help", user_id="U0BOB", channel_id="C1")
    assert (await h.post_slack(*wrong)).status_code == 401
    assert (await h.http.post("/slack/events", content=body, headers={"Content-Type": headers["Content-Type"]})).status_code == 401
    assert h.slack.calls == []  # nothing ran


async def test_slack_endpoint_rejects_replayed_old_request(h):
    stale = str(int(time.time()) - 60 * 6)
    form = "command=%2Fplane&text=help&user_id=U0BOB&channel_id=C1&team_id=T_TEST&trigger_id=t"
    headers = {"Content-Type": "application/x-www-form-urlencoded", **slack_sim.sign(SIGNING_SECRET, form, stale)}
    assert (await h.post_slack(headers, form)).status_code == 401


async def test_slack_endpoint_accepts_valid_signature(h):
    resp = await h.command("help", "U0BOB")
    assert resp.status_code == 200
    assert "/plane help" in resp.text and "Create work item" in resp.text
    assert h.slack.of("views.open") == []  # help opens no modal


def test_secrets_used_in_tests_are_distinct():
    assert SIGNING_SECRET != WEBHOOK_SECRET
