"""Redelivered Plane webhooks and retried Slack events are handled once."""
CH = "C0THREAD"
ROOT = "1700000100.000100"


def plane_comment(h, issue, cid="bbbbbbbb-0000-0000-0000-000000000001") -> dict:
    return {"id": cid, "issue": issue["id"], "project": h.plane.project_id, "comment_html": "<p>once</p>",
            "external_source": None, "external_id": None, "actor": h.plane.uid("alice")}


async def test_same_plane_delivery_id_is_processed_once(h):
    issue = h.plane.add_issue()
    h.store.link_thread(CH, ROOT, h.plane.project_id, issue["id"], sync=True)
    payload = h.plane.webhook("issue_comment", "created", plane_comment(h, issue), actor="alice")
    first = await h.webhook(payload, delivery="delivery-1")
    second = await h.webhook(payload, delivery="delivery-1")
    await h.settle()
    assert first.json() == {"ok": True}
    assert second.json() == {"ok": True, "duplicate": True}
    assert len(h.slack.of("chat.postMessage")) == 1


async def test_same_comment_under_a_new_delivery_id_is_not_posted_twice(h):
    issue = h.plane.add_issue()
    h.store.link_thread(CH, ROOT, h.plane.project_id, issue["id"], sync=True)
    payload = h.plane.webhook("issue_comment", "created", plane_comment(h, issue), actor="alice")
    await h.webhook(payload, delivery="delivery-a")
    await h.webhook(payload, delivery="delivery-b")
    await h.settle()
    assert len(h.slack.of("chat.postMessage")) == 1


async def test_delivery_without_id_is_deduped_on_body(h):
    issue = h.plane.add_issue()
    h.store.link_thread(CH, ROOT, h.plane.project_id, issue["id"], sync=True)
    payload = h.plane.webhook("issue_comment", "created", plane_comment(h, issue), actor="alice")
    await h.webhook(payload)
    assert (await h.webhook(payload)).json().get("duplicate") is True


async def test_slack_retry_with_same_event_id_creates_one_comment(h):
    issue = h.plane.add_issue()
    h.store.link_thread(CH, ROOT, h.plane.project_id, issue["id"], sync=True)
    event = {"type": "message", "channel": CH, "user": "U0BOB", "text": "only once", "ts": "1700000200.000200",
             "thread_ts": ROOT}
    first = await h.event(event, event_id="Ev0001")
    retry = await h.event(event, event_id="Ev0001", retry=1)
    await h.settle()
    assert first.status_code == 200 and retry.status_code == 200
    assert len(h.plane.comments) == 1
    assert len(h.plane.calls("POST", r"/comments/$")) == 1


async def test_same_slack_message_under_new_event_id_creates_one_comment(h):
    """Belt and braces: even a re-sent message with a fresh event_id maps to
    the existing comment (DB mapping, and Plane's 409 on external_id)."""
    issue = h.plane.add_issue()
    h.store.link_thread(CH, ROOT, h.plane.project_id, issue["id"], sync=True)
    event = {"type": "message", "channel": CH, "user": "U0BOB", "text": "only once", "ts": "1700000200.000200",
             "thread_ts": ROOT}
    await h.event(event, event_id="Ev0002")
    await h.settle()
    await h.event(event, event_id="Ev0003")
    await h.settle()
    assert len(h.plane.comments) == 1
    h.store.unmap_comment(next(iter(h.plane.comments)))  # lose the mapping: Plane answers 409
    await h.event(event, event_id="Ev0004")
    await h.settle()
    assert len(h.plane.comments) == 1
    assert h.store.comment_for_message(CH, "1700000200.000200") is not None
