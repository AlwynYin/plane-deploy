"""Build correctly signed inbound Slack requests (events, commands,
interactivity, option loads). Used by the unit tests and by the end-to-end
script; no network involved."""
from __future__ import annotations

import hashlib
import hmac
import itertools
import json
import time
from urllib.parse import urlencode

_counter = itertools.count(1)
TEAM = "T_TEST"  # the e2e script overrides this with the fake workspace id


def sign(secret: str, body: str, timestamp: str | None = None) -> dict[str, str]:
    timestamp = timestamp or str(int(time.time()))
    digest = hmac.new(secret.encode(), f"v0:{timestamp}:{body}".encode(), hashlib.sha256).hexdigest()
    return {"X-Slack-Request-Timestamp": timestamp, "X-Slack-Signature": f"v0={digest}"}


def trigger_id() -> str:
    return f"trig.{next(_counter)}.{int(time.time() * 1000)}"


def event_request(secret: str, event: dict, *, event_id: str | None = None, retry: int | None = None):
    """(headers, body) for an Events API callback."""
    payload = {
        "token": "legacy",
        "team_id": TEAM,
        "api_app_id": "A_TEST",
        "type": "event_callback",
        "event_id": event_id or f"Ev{next(_counter):08d}",
        "event_time": int(time.time()),
        "event": event,
    }
    body = json.dumps(payload)
    headers = {"Content-Type": "application/json", **sign(secret, body)}
    if retry is not None:
        headers["X-Slack-Retry-Num"] = str(retry)
        headers["X-Slack-Retry-Reason"] = "http_timeout"
    return headers, body


def command_request(secret: str, *, command: str, text: str, user_id: str, channel_id: str):
    form = {
        "token": "legacy",
        "team_id": TEAM,
        "channel_id": channel_id,
        "user_id": user_id,
        "command": command,
        "text": text,
        "trigger_id": trigger_id(),
        "response_url": "https://hooks.slack.invalid/commands/x",
        "api_app_id": "A_TEST",
    }
    body = urlencode(form)
    return {"Content-Type": "application/x-www-form-urlencoded", **sign(secret, body)}, body


def interaction_request(secret: str, payload: dict):
    """block_actions / view_submission / shortcut / block_suggestion."""
    payload = {"token": "legacy", "team": {"id": TEAM}, "api_app_id": "A_TEST", **payload}
    if payload.get("type") != "block_suggestion":
        payload.setdefault("trigger_id", trigger_id())
    body = urlencode({"payload": json.dumps(payload)})
    return {"Content-Type": "application/x-www-form-urlencoded", **sign(secret, body)}, body


def message_shortcut(callback_id: str, *, user_id: str, channel: str, message: dict) -> dict:
    return {
        "type": "message_action",
        "callback_id": callback_id,
        "user": {"id": user_id, "team_id": TEAM},
        "channel": {"id": channel},
        "message": message,
        "message_ts": message.get("ts"),
    }


def block_action(
    action_id: str,
    *,
    user_id: str,
    value: str | None = None,
    selected_option: dict | None = None,
    view: dict | None = None,
    container: dict | None = None,
    action_type: str = "button",
    block_id: str = "b",
) -> dict:
    action: dict = {"action_id": action_id, "block_id": block_id, "type": action_type, "action_ts": str(time.time())}
    if value is not None:
        action["value"] = value
    if selected_option is not None:
        action["selected_option"] = selected_option
    payload: dict = {"type": "block_actions", "user": {"id": user_id, "team_id": TEAM}, "actions": [action]}
    if view is not None:
        payload["view"] = view
        payload["container"] = {"type": "view", "view_id": view.get("id")}
    if container is not None:
        payload["container"] = container
        if container.get("channel_id"):
            payload["channel"] = {"id": container["channel_id"]}
    return payload


def view_submission(view: dict, *, user_id: str) -> dict:
    return {"type": "view_submission", "user": {"id": user_id, "team_id": TEAM}, "view": view}


def block_suggestion(action_id: str, *, user_id: str, value: str, view: dict | None = None) -> dict:
    return {
        "type": "block_suggestion",
        "user": {"id": user_id, "team_id": TEAM},
        "action_id": action_id,
        "block_id": "work_item",
        "value": value,
        "view": view or {"id": "V0", "type": "modal"},
    }


# ---- filling in a modal the way the Slack client would --------------------


def _initial_state(element: dict) -> dict:
    kind = element.get("type")
    if kind == "plain_text_input":
        return {"type": kind, "value": element.get("initial_value")}
    if kind in ("static_select", "external_select", "radio_buttons"):
        return {"type": kind, "selected_option": element.get("initial_option")}
    if kind in ("multi_static_select", "checkboxes"):
        return {"type": kind, "selected_options": list(element.get("initial_options") or [])}
    if kind == "conversations_select":
        return {"type": kind, "selected_conversation": element.get("initial_conversation")}
    if kind == "users_select":
        return {"type": kind, "selected_user": element.get("initial_user")}
    return {"type": kind}


def filled_view(view: dict, answers: dict | None = None, *, view_id: str = "V_TEST") -> dict:
    """A view as Slack sends it back: the opened view plus `state.values`.

    `answers` maps a block name (block_id, or its prefix before "__") to a
    text, an option value, a list of option values or a conversation id.
    Unanswered inputs keep their initial values. Unknown names raise, so a
    test cannot silently "fill" a field the modal does not have."""
    answers = dict(answers or {})
    values: dict = {}
    for block in view.get("blocks", []):
        if block.get("type") != "input":
            continue
        element = block["element"]
        state = _initial_state(element)
        name = block["block_id"].split("__")[0]
        key = block["block_id"] if block["block_id"] in answers else name
        if key in answers:
            answer = answers.pop(key)
            kind = element["type"]
            if kind == "plain_text_input":
                state["value"] = answer
            elif kind in ("static_select", "radio_buttons"):
                match = [o for o in element["options"] if o["value"] == answer]
                if not match:
                    raise AssertionError(f"option {answer!r} not offered in block {block['block_id']}")
                state["selected_option"] = match[0]
            elif kind == "external_select":
                state["selected_option"] = {"text": {"type": "plain_text", "text": "x"}, "value": answer}
            elif kind in ("multi_static_select", "checkboxes"):
                chosen = [o for o in element["options"] if o["value"] in answer]
                if len(chosen) != len(answer):
                    raise AssertionError(f"options {answer!r} not all offered in block {block['block_id']}")
                state["selected_options"] = chosen
            elif kind == "conversations_select":
                state["selected_conversation"] = answer
            elif kind == "users_select":
                state["selected_user"] = answer
        values[block["block_id"]] = {element["action_id"]: state}
    if answers:
        raise AssertionError(f"modal has no input block(s) named {sorted(answers)}")
    out = dict(view)
    out.update({"id": view.get("id") or view_id, "hash": view.get("hash") or "h1", "state": {"values": values}})
    return out
