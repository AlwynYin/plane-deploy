"""Slack Block Kit limits, as documented at api.slack.com/reference/block-kit,
for the block and element types this app uses. `problems(...)` returns a list
of human-readable violations (empty = fine). It is a lint against the written
rules, not Slack's validator: passing here does not prove Slack accepts a view.
"""
from __future__ import annotations

INPUT_ELEMENTS = {
    "plain_text_input", "static_select", "multi_static_select", "external_select", "users_select",
    "conversations_select", "channels_select", "radio_buttons", "checkboxes",
}
SECTION_ACCESSORIES = {
    "button", "overflow", "static_select", "external_select", "users_select", "conversations_select",
    "channels_select", "radio_buttons", "checkboxes", "multi_static_select",
}
ACTIONS_ELEMENTS = SECTION_ACCESSORIES


def _text(obj, where: str, out: list[str], *, limit: int, plain_only: bool = False) -> None:
    if not isinstance(obj, dict) or obj.get("type") not in ("plain_text", "mrkdwn"):
        out.append(f"{where}: not a text object")
        return
    if plain_only and obj["type"] != "plain_text":
        out.append(f"{where}: must be plain_text")
    if "emoji" in obj and obj["type"] != "plain_text":
        out.append(f"{where}: emoji is only valid on plain_text")
    text = obj.get("text")
    if not isinstance(text, str) or len(text) < 1:
        out.append(f"{where}: text is empty")
    elif len(text) > limit:
        out.append(f"{where}: text is {len(text)} chars, limit {limit}")


def _option(opt, where: str, out: list[str], *, mrkdwn_ok: bool = False) -> None:
    _text(opt.get("text"), f"{where}.text", out, limit=75, plain_only=not mrkdwn_ok)
    value = opt.get("value")
    if not isinstance(value, str) or not value:
        out.append(f"{where}: option value missing")
    elif len(value) > 150:
        out.append(f"{where}: option value is {len(value)} chars, limit 150")
    if "description" in opt:
        _text(opt["description"], f"{where}.description", out, limit=75, plain_only=not mrkdwn_ok)


def _confirm(obj, where: str, out: list[str]) -> None:
    _text(obj.get("title"), f"{where}.title", out, limit=100, plain_only=True)
    _text(obj.get("text"), f"{where}.text", out, limit=300)
    _text(obj.get("confirm"), f"{where}.confirm", out, limit=30, plain_only=True)
    _text(obj.get("deny"), f"{where}.deny", out, limit=30, plain_only=True)


def _element(el, where: str, out: list[str], *, allowed: set[str]) -> None:
    kind = el.get("type")
    if kind not in allowed:
        out.append(f"{where}: element type {kind!r} is not allowed here")
        return
    action_id = el.get("action_id")
    if not isinstance(action_id, str) or not action_id:
        out.append(f"{where}: missing action_id")
    elif len(action_id) > 255:
        out.append(f"{where}: action_id longer than 255")
    if "placeholder" in el:
        _text(el["placeholder"], f"{where}.placeholder", out, limit=150, plain_only=True)
    if "confirm" in el:
        _confirm(el["confirm"], f"{where}.confirm", out)

    if kind == "button":
        _text(el.get("text"), f"{where}.text", out, limit=75, plain_only=True)
        if len(el.get("value", "")) > 2000:
            out.append(f"{where}: button value longer than 2000")
        if len(el.get("url", "")) > 3000:
            out.append(f"{where}: button url longer than 3000")
        if el.get("style") not in (None, "primary", "danger"):
            out.append(f"{where}: invalid button style")
    elif kind in ("static_select", "multi_static_select", "radio_buttons", "checkboxes", "overflow"):
        options = el.get("options")
        low, high = {"overflow": (1, 5), "radio_buttons": (1, 10), "checkboxes": (1, 10)}.get(kind, (1, 100))
        if not isinstance(options, list) or not (low <= len(options) <= high):
            out.append(f"{where}: {kind} needs {low}..{high} options, has {len(options or [])}")
            options = options or []
        for i, opt in enumerate(options):
            _option(opt, f"{where}.options[{i}]", out, mrkdwn_ok=kind in ("radio_buttons", "checkboxes"))
        initial = el.get("initial_options") or ([el["initial_option"]] if el.get("initial_option") else [])
        for opt in initial:
            if opt not in options:
                out.append(f"{where}: initial option {opt.get('value')!r} is not one of the options")
        if "initial_options" in el and not el["initial_options"]:
            out.append(f"{where}: initial_options must not be empty")
    elif kind == "external_select":
        if not isinstance(el.get("min_query_length", 3), int) or el.get("min_query_length", 3) < 0:
            out.append(f"{where}: bad min_query_length")
    elif kind == "plain_text_input":
        if "initial_value" in el and not el["initial_value"]:
            out.append(f"{where}: empty initial_value")
        max_length = el.get("max_length", 3000)
        if not (1 <= max_length <= 3000):
            out.append(f"{where}: max_length must be 1..3000")
        if len(el.get("initial_value", "")) > max_length:
            out.append(f"{where}: initial_value longer than max_length")


def _blocks(blocks, out: list[str], *, max_blocks: int, surface: str) -> bool:
    """Validate a list of blocks. Returns whether it contains an input block."""
    has_input = False
    if not isinstance(blocks, list):
        out.append(f"{surface}: blocks is not a list")
        return False
    if len(blocks) > max_blocks:
        out.append(f"{surface}: {len(blocks)} blocks, limit {max_blocks}")
    seen_ids: set[str] = set()
    for i, block in enumerate(blocks):
        kind = block.get("type")
        where = f"{surface}.blocks[{i}]({kind})"
        block_id = block.get("block_id")
        if block_id is not None:
            if not block_id or len(block_id) > 255:
                out.append(f"{where}: block_id must be 1..255 chars")
            if block_id in seen_ids:
                out.append(f"{where}: duplicate block_id {block_id!r}")
            seen_ids.add(block_id)
        if kind == "section":
            if "text" not in block and not block.get("fields"):
                out.append(f"{where}: needs text or fields")
            if "text" in block:
                _text(block["text"], f"{where}.text", out, limit=3000)
            fields = block.get("fields") or []
            if len(fields) > 10:
                out.append(f"{where}: {len(fields)} fields, limit 10")
            for j, field in enumerate(fields):
                _text(field, f"{where}.fields[{j}]", out, limit=2000)
            if "accessory" in block:
                _element(block["accessory"], f"{where}.accessory", out, allowed=SECTION_ACCESSORIES)
        elif kind == "header":
            _text(block.get("text"), f"{where}.text", out, limit=150, plain_only=True)
        elif kind == "context":
            elements = block.get("elements") or []
            if not (1 <= len(elements) <= 10):
                out.append(f"{where}: needs 1..10 elements")
            for j, el in enumerate(elements):
                _text(el, f"{where}.elements[{j}]", out, limit=3000)
        elif kind == "actions":
            elements = block.get("elements") or []
            if not (1 <= len(elements) <= 25):
                out.append(f"{where}: needs 1..25 elements")
            ids = [el.get("action_id") for el in elements]
            if len(ids) != len(set(ids)):
                out.append(f"{where}: action_ids must be unique within the block")
            for j, el in enumerate(elements):
                _element(el, f"{where}.elements[{j}]", out, allowed=ACTIONS_ELEMENTS)
        elif kind == "input":
            has_input = True
            if not block_id:
                out.append(f"{where}: input block without block_id (the app reads values by block_id)")
            _text(block.get("label"), f"{where}.label", out, limit=2000, plain_only=True)
            if "hint" in block:
                _text(block["hint"], f"{where}.hint", out, limit=2000, plain_only=True)
            _element(block.get("element") or {}, f"{where}.element", out, allowed=INPUT_ELEMENTS)
        elif kind != "divider":
            out.append(f"{where}: block type not known to this lint")
    return has_input


def view_problems(view: dict) -> list[str]:
    out: list[str] = []
    kind = view.get("type")
    if kind == "modal":
        _text(view.get("title"), "modal.title", out, limit=24, plain_only=True)
        for key in ("submit", "close"):
            if key in view:
                _text(view[key], f"modal.{key}", out, limit=24, plain_only=True)
        if len(view.get("private_metadata", "")) > 3000:
            out.append("modal.private_metadata longer than 3000")
        if len(view.get("callback_id", "")) > 255:
            out.append("modal.callback_id longer than 255")
        has_input = _blocks(view.get("blocks"), out, max_blocks=100, surface="modal")
        if has_input and "submit" not in view:
            out.append("modal has input blocks but no submit")
    elif kind == "home":
        _blocks(view.get("blocks"), out, max_blocks=100, surface="home")
    else:
        out.append(f"view type {kind!r} is not modal or home")
    return out


def message_problems(blocks: list | None, text: str | None = None) -> list[str]:
    out: list[str] = []
    if blocks is not None:
        _blocks(blocks, out, max_blocks=50, surface="message")
    if text is not None and len(text) > 40000:
        out.append("message text longer than 40000")
    if blocks is None and not text:
        out.append("message has neither text nor blocks")
    return out


def call_problems(method: str, args: dict) -> list[str]:
    """Violations in one Slack Web API call made by the bridge."""
    if method in ("views.open", "views.update", "views.publish", "views.push"):
        return [f"{method}: {p}" for p in view_problems(args.get("view") or {})]
    if method in ("chat.postMessage", "chat.postEphemeral", "chat.update"):
        return [f"{method}: {p}" for p in message_problems(args.get("blocks"), args.get("text"))]
    if method == "chat.unfurl":
        out = []
        for url, unfurl in (args.get("unfurls") or {}).items():
            out += [f"chat.unfurl[{url}]: {p}" for p in message_problems(unfurl.get("blocks"), None) if "neither" not in p]
        return out
    return []
