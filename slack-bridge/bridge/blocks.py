"""Block Kit builders: cards, notifications, modals and the Home tab.
Pure functions (no I/O) so they are easy to unit test."""
from __future__ import annotations

import json
from typing import Any

from .plane_client import PRIORITIES, IssueView, user_name
from .storage import DIGEST_MAX_ITEMS, AccessRequest, DigestSettings, ProjectChannel

PRIORITY_LABEL = {"urgent": "Urgent", "high": "High", "medium": "Medium", "low": "Low", "none": "None"}
EVENT_LABELS = {
    "on_created": "Work item created",
    "on_state": "State changed",
    "on_comment": "Comment added",
    "on_done": "Work item completed or cancelled",
}
DIGEST_GROUP_LABELS = {"backlog": "Backlog", "unstarted": "Unstarted (Todo)", "started": "Started (In Progress)"}
MAX_OPTIONS = 100  # Slack limit for static option lists
# A Home tab holds at most 100 blocks. Every list is capped so the fixed blocks
# (status, buttons, footer) always fit. Worst case for an admin: 7 fixed
# + project notifications 40+2 + user mappings 2+12+1+1 + access requests
# 2 + (6*2+1) + (6+1) + (2+1) + bug triage 2+2+1+1 = 96.
HOME_MAX_TRIAGE_SECTIONS = 2
HOME_MAX_PROJECT_ROWS = 40
HOME_MAX_TEXT_SECTIONS = 12
HOME_MAX_ACCESS_ROWS = 6  # per state (pending, approved)
SIGN_IN_BUTTON = "Continue with GitHub"  # how people sign in to this Plane


def truncate(text: str, limit: int) -> str:
    text = text or ""
    return text if len(text) <= limit else text[: max(limit - 1, 0)].rstrip() + "…"


def plain(text: str, limit: int = 75) -> dict:
    return {"type": "plain_text", "text": truncate(text, limit) or " ", "emoji": True}


def mrkdwn(text: str, limit: int = 3000) -> dict:
    return {"type": "mrkdwn", "text": truncate(text, limit) or " "}


def option(text: str, value: str) -> dict:
    return {"text": plain(text), "value": value}


def esc(text: str) -> str:
    return (text or "").replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def issue_ref(issue: IssueView) -> str:
    return f"{issue.project_id}:{issue.id}"


def issue_link(issue: IssueView) -> str:
    return f"<{issue.url}|{esc(issue.identifier)} {esc(truncate(issue.name, 150))}>"


# ---------------------------------------------------------------------------
# Cards and messages


def _fields(issue: IssueView) -> list[dict]:
    assignees = ", ".join(user_name(a) for a in issue.assignees) or "Unassigned"
    labels = ", ".join(lb.get("name", "") for lb in issue.labels) or "—"
    return [
        mrkdwn(f"*State*\n{esc(issue.state_name)}", 300),
        mrkdwn(f"*Priority*\n{PRIORITY_LABEL.get(issue.priority, issue.priority)}", 300),
        mrkdwn(f"*Assignees*\n{esc(truncate(assignees, 250))}", 300),
        mrkdwn(f"*Labels*\n{esc(truncate(labels, 250))}", 300),
    ]


def _view_button(issue: IssueView) -> dict:
    return {"type": "button", "action_id": "view_in_plane", "text": plain("View in Plane"), "url": issue.url}


def _reply_button(issue: IssueView) -> dict:
    return {"type": "button", "action_id": "reply_open", "text": plain("Reply"), "value": issue_ref(issue)}


def work_item_card(issue: IssueView, *, note: str | None = None) -> list[dict]:
    """The card used in threads and link unfurls."""
    blocks: list[dict] = [
        {"type": "section", "text": mrkdwn(f"*{issue_link(issue)}*"), "fields": _fields(issue)},
    ]
    if note:
        blocks.append({"type": "context", "elements": [mrkdwn(note, 300)]})
    buttons = [_view_button(issue)]
    if not issue.is_intake:  # pending intake items cannot be read back or edited through the public API
        buttons.append(
            {"type": "button", "action_id": "assign_to_me", "text": plain("Assign to me"), "value": issue_ref(issue)}
        )
        buttons.append(
            {"type": "button", "action_id": "edit_work_item", "text": plain("Edit"), "value": issue_ref(issue)}
        )
    # no fixed block_id: a message can carry several cards (two unfurled links)
    blocks.append({"type": "actions", "elements": buttons})
    return blocks


def card_text(issue: IssueView) -> str:
    """Notification/fallback text for a card."""
    return f"{issue.identifier} {truncate(issue.name, 150)} — {issue.state_name}"


def activity_line(text: str) -> list[dict]:
    return [{"type": "context", "elements": [mrkdwn(text, 2000)]}]


def notification(headline: str, issue: IssueView, *, body: str | None = None, reply: bool = False) -> list[dict]:
    """Channel / DM notification: headline, optional quoted body, buttons."""
    blocks: list[dict] = [{"type": "section", "text": mrkdwn(headline)}]
    if body:
        quoted = "\n".join("> " + line for line in truncate(body, 2500).split("\n"))
        blocks.append({"type": "section", "text": mrkdwn(quoted)})
    else:
        blocks.append({"type": "section", "fields": _fields(issue)})
    buttons = [_view_button(issue)]
    if reply:
        buttons.append(_reply_button(issue))
    blocks.append({"type": "actions", "block_id": "notif_actions", "elements": buttons})
    return blocks


# ---------------------------------------------------------------------------
# Modals


def _meta(data: dict) -> str:
    return json.dumps(data, separators=(",", ":"))


def _select(action_id: str, placeholder: str, options: list[dict], initial: str | None) -> dict:
    element: dict[str, Any] = {
        "type": "static_select",
        "action_id": action_id,
        "placeholder": plain(placeholder),
        "options": options[:MAX_OPTIONS],
    }
    match = [o for o in element["options"] if o["value"] == initial]
    if match:
        element["initial_option"] = match[0]
    return element


def _multi(action_id: str, placeholder: str, options: list[dict], initial: list[str]) -> dict:
    element: dict[str, Any] = {
        "type": "multi_static_select",
        "action_id": action_id,
        "placeholder": plain(placeholder),
        "options": options[:MAX_OPTIONS],
    }
    chosen = [o for o in element["options"] if o["value"] in set(initial)]
    if chosen:
        element["initial_options"] = chosen
    return element


def _input(block_id: str, label: str, element: dict, *, optional: bool = False, dispatch: bool = False) -> dict:
    block: dict[str, Any] = {
        "type": "input",
        "block_id": block_id,
        "label": plain(label),
        "element": element,
        "optional": optional,
    }
    if dispatch:
        block["dispatch_action"] = True
    return block


def _text_input(initial: str, max_length: int, *, multiline: bool = False) -> dict:
    element: dict[str, Any] = {"type": "plain_text_input", "action_id": "value", "max_length": max_length}
    if multiline:
        element["multiline"] = True
    if initial:  # Slack rejects an empty initial_value
        element["initial_value"] = truncate(initial, max_length)
    return element


def _sync_checkbox(checked: bool) -> dict:
    opt = option("Sync this thread with the work item", "sync")
    element: dict[str, Any] = {"type": "checkboxes", "action_id": "value", "options": [opt]}
    if checked:
        element["initial_options"] = [opt]
    return _input("sync", "Thread", element, optional=True)


def _priority_options() -> list[dict]:
    return [option(PRIORITY_LABEL[p], p) for p in PRIORITIES]


def _field_blocks(
    suffix: str,
    *,
    states: list[dict],
    members: list[dict],
    labels: list[dict],
    state_id: str | None,
    priority: str,
    assignee_ids: list[str],
    label_ids: list[str],
) -> list[dict]:
    """State / priority / assignees / labels inputs. block_ids carry a
    per-project suffix so Slack does not keep a selection from another project."""
    blocks = []
    state_options = [option(s["name"], str(s["id"])) for s in states if s.get("group") != "triage"]
    if state_options:
        blocks.append(
            _input(f"state__{suffix}", "State", _select("value", "Select a state", state_options, state_id), optional=True)
        )
    blocks.append(
        _input(f"priority__{suffix}", "Priority", _select("value", "Select a priority", _priority_options(), priority), optional=True)
    )
    member_options = [option(user_name(m), str(m["id"])) for m in members]
    if member_options:
        blocks.append(
            _input(
                f"assignees__{suffix}",
                "Assignees",
                _multi("value", "Select assignees", member_options, assignee_ids),
                optional=True,
            )
        )
    label_options = [option(lb["name"], str(lb["id"])) for lb in labels]
    if label_options:
        blocks.append(
            _input(f"labels__{suffix}", "Labels", _multi("value", "Select labels", label_options, label_ids), optional=True)
        )
    return blocks


def create_modal(
    *,
    projects: list[dict],
    metadata: dict,
    project_id: str | None = None,
    add_as: str = "work_item",
    title: str = "",
    description: str = "",
    states: list[dict] | None = None,
    members: list[dict] | None = None,
    labels: list[dict] | None = None,
    show_sync: bool = False,
    sync_checked: bool = False,
    notice: str | None = None,
) -> dict:
    add_options = [option("Work item", "work_item"), option("Intake", "intake")]
    blocks: list[dict] = [
        _input(
            "project",
            "Project",
            _select(
                "project_select",
                "Select a project",
                [option(f"{p['identifier']} · {p['name']}", str(p["id"])) for p in projects],
                project_id,
            ),
            dispatch=True,
        ),
        _input(
            "add_as",
            "Add as",
            {
                "type": "radio_buttons",
                "action_id": "add_as_select",
                "options": add_options,
                "initial_option": add_options[1] if add_as == "intake" else add_options[0],
            },
            dispatch=True,
        ),
        _input("title", "Title", _text_input(title, 255)),
        _input("description", "Description", _text_input(description, 3000, multiline=True), optional=True),
    ]
    if notice:
        blocks.append({"type": "context", "block_id": "notice", "elements": [mrkdwn(notice, 500)]})
    if not project_id:
        blocks.append(
            {"type": "context", "elements": [mrkdwn("Choose a project to set state, priority, assignees and labels.")]}
        )
    elif add_as == "intake":
        suffix = project_id[:8]
        blocks.append(
            _input(f"priority__{suffix}i", "Priority", _select("value", "Select a priority", _priority_options(), "none"), optional=True)
        )
        blocks.append(
            {
                "type": "context",
                "elements": [mrkdwn("Intake items take a title, description and priority; state, assignees and labels are set when the item is triaged in Plane.")],
            }
        )
    else:
        default_state = next((str(s["id"]) for s in states or [] if s.get("default")), None)
        blocks.extend(
            _field_blocks(
                project_id[:8],
                states=states or [],
                members=members or [],
                labels=labels or [],
                state_id=default_state,
                priority="none",
                assignee_ids=[],
                label_ids=[],
            )
        )
    if show_sync:
        blocks.append(_sync_checkbox(sync_checked))
    return {
        "type": "modal",
        "callback_id": "create_work_item",
        "title": plain("Create work item", 24),
        "submit": plain("Create", 24),
        "close": plain("Cancel", 24),
        "private_metadata": _meta(metadata),
        "blocks": blocks,
    }


def edit_modal(
    issue: IssueView, *, states: list[dict], members: list[dict], labels: list[dict], metadata: dict
) -> dict:
    blocks = [
        {"type": "context", "elements": [mrkdwn(f"Editing {issue_link(issue)}", 500)]},
        _input("title", "Title", _text_input(issue.name, 255)),
        *_field_blocks(
            issue.project_id[:8],
            states=states,
            members=members,
            labels=labels,
            state_id=issue.state_id,
            priority=issue.priority,
            assignee_ids=issue.assignee_ids,
            label_ids=issue.label_ids,
        ),
    ]
    return {
        "type": "modal",
        "callback_id": "edit_work_item",
        "title": plain(f"Edit {issue.identifier}", 24),
        "submit": plain("Save", 24),
        "close": plain("Cancel", 24),
        "private_metadata": _meta(metadata),
        "blocks": blocks,
    }


def link_modal(*, metadata: dict) -> dict:
    return {
        "type": "modal",
        "callback_id": "link_work_item",
        "title": plain("Link work item", 24),
        "submit": plain("Link", 24),
        "close": plain("Cancel", 24),
        "private_metadata": _meta(metadata),
        "blocks": [
            _input(
                "work_item",
                "Work item",
                {
                    "type": "external_select",
                    "action_id": "work_item_search",
                    "placeholder": plain("Search by title or identifier (e.g. PROJ-12)"),
                    "min_query_length": 2,
                },
            ),
            _sync_checkbox(False),
        ],
    }


def reply_modal(issue_label: str, *, metadata: dict) -> dict:
    return {
        "type": "modal",
        "callback_id": "reply_comment",
        "title": plain("Reply in Plane", 24),
        "submit": plain("Comment", 24),
        "close": plain("Cancel", 24),
        "private_metadata": _meta(metadata),
        "blocks": [
            {"type": "context", "elements": [mrkdwn(f"Your reply is added as a comment on {issue_label}", 500)]},
            _input(
                "comment",
                "Comment",
                {"type": "plain_text_input", "action_id": "value", "multiline": True, "max_length": 3000},
            ),
        ],
    }


def connect_modal(token_page_url: str) -> dict:
    return {
        "type": "modal",
        "callback_id": "connect_account",
        "title": plain("Connect Plane account", 24),
        "submit": plain("Connect", 24),
        "close": plain("Cancel", 24),
        "blocks": [
            {
                "type": "section",
                "text": mrkdwn(
                    f"Create a personal API token in Plane (<{token_page_url}|Profile settings → Personal access tokens>) "
                    "and paste it here. It is stored encrypted and used for the changes *you* make from Slack, "
                    "so Plane shows you as the author."
                ),
            },
            _input(
                "token",
                "Personal API token",
                {"type": "plain_text_input", "action_id": "value", "placeholder": plain("plane_api_…")},
            ),
        ],
    }


def _digest_inputs(digest: DigestSettings) -> list[dict]:
    flags = [option("Post a digest of unfinished work items", "on"), option("Notify the channel (@channel)", "at_channel")]
    chosen = [o for o in flags if (o["value"] == "on" and digest.enabled) or (o["value"] == "at_channel" and digest.at_channel)]
    flag_el: dict[str, Any] = {"type": "checkboxes", "action_id": "value", "options": flags}
    if chosen:
        flag_el["initial_options"] = chosen
    groups = [option(label, key) for key, label in DIGEST_GROUP_LABELS.items()]
    group_el: dict[str, Any] = {"type": "checkboxes", "action_id": "value", "options": groups}
    initial_groups = [o for o in groups if o["value"] in digest.state_groups]
    if initial_groups:
        group_el["initial_options"] = initial_groups
    return [
        {"type": "section", "text": mrkdwn("*Nightly digest*")},
        _input("digest", "Digest", flag_el, optional=True),
        _input("digest_cron", "Schedule (cron: minute hour day month weekday)", _text_input(digest.cron, 100)),
        _input("digest_tz", "Time zone", _text_input(digest.tz, 64)),
        _input("digest_groups", "Work items in these state groups", group_el, optional=True),
        _input("digest_max", f"At most this many items (1–{DIGEST_MAX_ITEMS})", _text_input(str(digest.max_items), 3)),
        {
            "type": "context",
            "elements": [
                mrkdwn(
                    "The digest lists the project's unfinished work items with state, assignee and age. "
                    "Default: every day at 22:00 (`0 22 * * *`) in America/Toronto. Off unless ticked."
                )
            ],
        },
    ]


def digest_summary(digest: DigestSettings | None) -> str | None:
    if digest is None or not digest.enabled:
        return None
    channel = ", with @channel" if digest.at_channel else ""
    return f"Digest: `{esc(digest.cron)}` {esc(digest.tz)}{channel}"


def mapping_modal(
    *, projects: list[dict], mapping: ProjectChannel | None = None, digest: DigestSettings | None = None
) -> dict:
    event_options = [option(label, key) for key, label in EVENT_LABELS.items()]
    initial = [o for o in event_options if mapping is None or getattr(mapping, o["value"])]
    channel: dict[str, Any] = {
        "type": "conversations_select",
        "action_id": "value",
        "placeholder": plain("Select a channel"),
        "filter": {"include": ["public", "private"], "exclude_bot_users": True},
    }
    if mapping:
        channel["initial_conversation"] = mapping.channel
    events: dict[str, Any] = {"type": "checkboxes", "action_id": "value", "options": event_options}
    if initial:
        events["initial_options"] = initial
    return {
        "type": "modal",
        "callback_id": "mapping_save",
        "title": plain("Project notifications", 24),
        "submit": plain("Save", 24),
        "close": plain("Cancel", 24),
        "private_metadata": _meta({"id": mapping.id if mapping else None}),
        "blocks": [
            _input(
                "project",
                "Project",
                _select(
                    "value",
                    "Select a project",
                    [option(f"{p['identifier']} · {p['name']}", str(p["id"])) for p in projects],
                    mapping.project_id if mapping else None,
                ),
            ),
            _input("channel", "Channel", channel),
            _input("events", "Notify on", events, optional=True),
            {
                "type": "context",
                "elements": [mrkdwn("The Plane app must be a member of the channel (`/invite @Plane`).")],
            },
            *_digest_inputs(digest or DigestSettings(mapping_id=mapping.id if mapping else 0)),
        ],
    }


def member_option(member: dict) -> dict:
    """Select option for a Plane member: name, with the email as description."""
    opt = option(user_name(member), str(member["id"]))
    if member.get("email"):
        opt["description"] = plain(member["email"])
    return opt


def user_mapping_modal(members: list[dict]) -> dict:
    """Admin: map a Slack user to a Plane member. Up to 100 members fit a
    static select; beyond that Slack's option limit forces a searchable
    external select (options come from the `plane_member_search` handler)."""
    if len(members) <= MAX_OPTIONS:
        member_select = _select("value", "Select a Plane member", [member_option(m) for m in members], None)
    else:
        member_select = {
            "type": "external_select",
            "action_id": "plane_member_search",
            "placeholder": plain("Type a name or email"),
            "min_query_length": 1,
        }
    return {
        "type": "modal",
        "callback_id": "user_mapping_save",
        "title": plain("Map Slack user", 24),
        "submit": plain("Save", 24),
        "close": plain("Cancel", 24),
        "blocks": [
            _input(
                "slack_user",
                "Slack user",
                {"type": "users_select", "action_id": "value", "placeholder": plain("Select a Slack user")},
            ),
            _input("plane_member", "Plane member", member_select),
            {
                "type": "context",
                "elements": [
                    mrkdwn(
                        "Use this when someone's Slack email differs from their Plane email. An existing mapping "
                        "for the Slack user is replaced. A personal token they connect themselves takes precedence."
                    )
                ],
            },
        ],
    }


def user_unmap_modal() -> dict:
    return {
        "type": "modal",
        "callback_id": "user_mapping_remove",
        "title": plain("Remove user mapping", 24),
        "submit": plain("Remove", 24),
        "close": plain("Cancel", 24),
        "blocks": [
            _input(
                "slack_user",
                "Slack user",
                {"type": "users_select", "action_id": "value", "placeholder": plain("Select a mapped Slack user")},
            ),
            {
                "type": "context",
                "elements": [mrkdwn("Only the manual mapping is removed. Email matching and personal tokens are not affected.")],
            },
        ],
    }


# ---------------------------------------------------------------------------
# Access requests


def access_state_text(request: AccessRequest | None, plane_base_url: str) -> str | None:
    """Where the requester's own request stands, or None if there is nothing to say."""
    if request is None or request.status == "active":
        return None
    email = f"`{esc(request.email)}`"
    if request.status == "pending":
        return f"Your access request for {email} is waiting for a Plane workspace admin."
    if request.status == "approved":
        return (
            f"Your access request for {email} was approved. Sign in to <{plane_base_url}/|Plane> with "
            f"*{SIGN_IN_BUTTON}* using that email, then accept the workspace invitation Plane shows you "
            f"(<{plane_base_url}/invitations/|open your invitations>). This app connects you shortly after."
        )
    if request.status == "denied":
        return f"Your last access request ({email}) was denied. You can send a new one."
    return f"Your approved access ({email}) was withdrawn before you joined. You can send a new request."


def _request_button(request: AccessRequest | None) -> dict:
    waiting = request is not None and request.status in ("pending", "approved")
    return {
        "type": "button",
        "action_id": "access_request_open",
        "text": plain("Change request" if waiting else "Request access"),
        **({} if waiting else {"style": "primary"}),
    }


def not_mapped_blocks(text: str, request: AccessRequest | None, plane_base_url: str) -> list[dict]:
    """The "you are not mapped" explanation with a way out: request access."""
    out: list[dict] = [{"type": "section", "text": mrkdwn(text)}]
    state = access_state_text(request, plane_base_url)
    if state:
        out.append({"type": "section", "text": mrkdwn(state)})
    out.append({"type": "actions", "elements": [_request_button(request)]})
    return out


def not_mapped_modal(text: str, request: AccessRequest | None, plane_base_url: str) -> dict:
    return {
        "type": "modal",
        "title": plain("Plane", 24),
        "close": plain("Close", 24),
        "blocks": not_mapped_blocks(text, request, plane_base_url),
    }


def access_request_modal(email: str = "", note: str = "") -> dict:
    email_input = _text_input(email, 254)
    email_input["placeholder"] = plain("name@example.com")
    note_input = _text_input(note, 500, multiline=True)
    note_input["placeholder"] = plain("Anything the admin should know")
    return {
        "type": "modal",
        "callback_id": "access_request_submit",
        "title": plain("Request access", 24),
        "submit": plain("Send request", 24),
        "close": plain("Cancel", 24),
        "blocks": [
            {
                "type": "section",
                "text": mrkdwn(
                    "Enter the email you use to sign in to Plane. Sign-in to this Plane is "
                    f"*{SIGN_IN_BUTTON}*, so it must be the *primary email of your GitHub account*.\n\n"
                    "A Plane workspace admin gets your request and approves or denies it. You are told here either way."
                ),
            },
            _input("email", "Plane sign-in email", email_input),
            _input("note", "Note for the admin", note_input, optional=True),
        ],
    }


def _existing_member_warning(request: AccessRequest, member: dict) -> str:
    role = " (a workspace *admin*)" if int(member.get("role") or 0) == 20 else ""
    return (
        f":warning: This email already belongs to Plane member *{esc(truncate(user_name(member), 80))}*{role}. Approving "
        f"connects <@{request.slack_user_id}> to that account, so make sure it is really theirs."
    )


def _request_summary(request: AccessRequest) -> str:
    note = " ".join((request.note or "").split())
    quoted = f"\n> {esc(truncate(note, 300))}" if note else ""
    return f"Plane sign-in email: `{esc(request.email)}`{quoted}"


def _decision_buttons(request: AccessRequest) -> list[dict]:
    return [
        {
            "type": "button",
            "action_id": "access_approve",
            "text": plain("Approve…"),
            "style": "primary",
            "value": request.ref,
        },
        {
            "type": "button",
            "action_id": "access_deny",
            "text": plain("Deny"),
            "style": "danger",
            "value": request.ref,
            "confirm": {
                "title": plain("Deny this request?", 100),
                "text": mrkdwn(f"<@{request.slack_user_id}> is told that the request was denied.", 300),
                "confirm": plain("Deny", 30),
                "deny": plain("Cancel", 30),
            },
        },
    ]


def access_request_message(request: AccessRequest, member: dict | None, *, closed: str | None = None) -> list[dict]:
    """DM to an admin. `member` is the existing Plane member with the requested
    email, if any. `closed` replaces the buttons once the request is settled."""
    out: list[dict] = [
        {
            "type": "section",
            "text": mrkdwn(f"*Access request* from <@{request.slack_user_id}>\n{_request_summary(request)}"),
        }
    ]
    if closed:
        out.append({"type": "context", "elements": [mrkdwn(f"This request was {closed}", 500)]})
        return out
    hint = (
        _existing_member_warning(request, member)
        if member
        else "No Plane member has this email yet. Approving creates a workspace invitation for it."
    )
    out.append({"type": "context", "elements": [mrkdwn(hint, 500)]})
    out.append({"type": "actions", "block_id": "access_actions", "elements": _decision_buttons(request)})
    return out


def access_approve_modal(request: AccessRequest, *, projects: list[dict], member: dict | None) -> dict:
    out: list[dict] = [
        {
            "type": "section",
            "text": mrkdwn(f"Approve access for <@{request.slack_user_id}>\n{_request_summary(request)}"),
        }
    ]
    if member:
        out.append({"type": "context", "elements": [mrkdwn(_existing_member_warning(request, member), 500)]})
    else:
        roles = [option("Member", "15"), option("Guest", "5")]
        out.append(
            _input(
                "role",
                "Workspace role",
                {"type": "static_select", "action_id": "value", "options": roles, "initial_option": roles[0]},
            )
        )
    if projects:
        project_options = [option(f"{p['identifier']} · {p['name']}", str(p["id"])) for p in projects]
        out.append(
            _input("projects", "Add to projects", _multi("value", "Select projects", project_options, []), optional=True)
        )
    out.append(
        {
            "type": "context",
            "elements": [
                mrkdwn(
                    "They are connected right away and added to the chosen projects."
                    if member
                    else "Plane gets a workspace invitation for this email (Plane sends no mail for it; the person "
                    "is told in Slack). After they sign in and accept it in Plane, they are connected and added "
                    "to the chosen projects automatically."
                )
            ],
        }
    )
    return {
        "type": "modal",
        "callback_id": "access_approve_submit",
        "title": plain("Approve access", 24),
        "submit": plain("Approve", 24),
        "close": plain("Cancel", 24),
        "private_metadata": _meta({"ref": request.ref}),
        "blocks": out,
    }


def access_approved_message(request: AccessRequest, plane_base_url: str, poll_seconds: float) -> list[dict]:
    if poll_seconds <= 0:
        when = "the next time you open this app"
    elif poll_seconds <= 90:
        when = "about a minute later"
    else:
        when = f"within about {int(poll_seconds // 60) + 1} minutes"
    return [
        {
            "type": "section",
            "text": mrkdwn(
                f":white_check_mark: Your access request was approved by <@{request.decided_by}>.\n\n"
                f"*1.* Open <{plane_base_url}/|Plane> and choose *{SIGN_IN_BUTTON}*. The primary email of your "
                f"GitHub account must be `{esc(request.email)}`.\n"
                "*2.* Plane then shows an invitation to the workspace: accept it. (It is also listed at "
                f"<{plane_base_url}/invitations/|{esc(plane_base_url)}/invitations/>.)\n"
                f"*3.* That is all. This app connects your Slack account {when} and adds you to the projects the "
                "admin chose. You get a message here when that is done."
            ),
        }
    ]


def access_active_message(member: dict, added: list[str], failed: list[str]) -> list[dict]:
    out: list[dict] = [
        {
            "type": "section",
            "text": mrkdwn(
                f":tada: You are connected to Plane as *{esc(user_name(member))}*.\n"
                "You can now use `/plane`, the message shortcuts and this app's Home tab."
            ),
        }
    ]
    lines = []
    if added:
        lines.append("Projects you are in: " + ", ".join(esc(truncate(n, 60)) for n in added[:20]))
    if failed:
        lines.append("Could not add you to: " + ", ".join(esc(truncate(n, 60)) for n in failed[:20]) + " — ask an admin.")
    if lines:
        out.append({"type": "context", "elements": [mrkdwn("\n".join(lines), 2000)]})
    return out


def _access_blocks(rows: list[tuple[AccessRequest, dict | None]]) -> list[dict]:
    """Admin section of the Home tab: pending (Approve/Deny), approved and
    waiting for the first sign-in (Revoke), and active requests."""
    out: list[dict] = [
        {"type": "divider"},
        {
            "type": "section",
            "text": mrkdwn(
                "*Access requests*\nPeople asking to be connected to Plane. "
                "Only Plane workspace admins see this section."
            ),
        },
    ]
    if not rows:
        out.append({"type": "context", "elements": [mrkdwn("No access requests.")]})
    pending = [(r, m) for r, m in rows if r.status == "pending"]
    approved = [r for r, _ in rows if r.status == "approved"]
    active = [r for r, _ in rows if r.status == "active"]

    for request, member in pending[:HOME_MAX_ACCESS_ROWS]:
        text = f"<@{request.slack_user_id}> · *pending approval*\n{_request_summary(request)}"
        if member:
            text += "\n" + _existing_member_warning(request, member)
        out.append({"type": "section", "block_id": f"access_{request.slack_user_id}", "text": mrkdwn(text)})
        out.append(
            {"type": "actions", "block_id": f"access_act_{request.slack_user_id}", "elements": _decision_buttons(request)}
        )
    if len(pending) > HOME_MAX_ACCESS_ROWS:
        more = len(pending) - HOME_MAX_ACCESS_ROWS
        out.append({"type": "context", "elements": [mrkdwn(f"…and {more} more pending; they show up as these are handled.")]})

    for request in approved[:HOME_MAX_ACCESS_ROWS]:
        out.append(
            {
                "type": "section",
                "block_id": f"access_{request.slack_user_id}",
                "text": mrkdwn(
                    f"<@{request.slack_user_id}> · `{esc(request.email)}` · *approved – waiting for first sign-in*"
                    + (f" (by <@{request.decided_by}>)" if request.decided_by else "")
                ),
                "accessory": {
                    "type": "button",
                    "action_id": "access_revoke",
                    "text": plain("Revoke"),
                    "style": "danger",
                    "value": request.ref,
                    "confirm": {
                        "title": plain("Revoke this approval?", 100),
                        "text": mrkdwn("The Plane invitation is deleted and the person is told.", 300),
                        "confirm": plain("Revoke", 30),
                        "deny": plain("Cancel", 30),
                    },
                },
            }
        )
    if len(approved) > HOME_MAX_ACCESS_ROWS:
        more = len(approved) - HOME_MAX_ACCESS_ROWS
        out.append({"type": "context", "elements": [mrkdwn(f"…and {more} more waiting for their first sign-in.")]})

    lines = [f"• <@{r.slack_user_id}> · `{esc(r.email)}` · active" for r in active]
    out.extend(_text_sections(lines, max_sections=2, block_prefix="access_active"))
    return out


def message_modal(title: str, text: str) -> dict:
    """A plain informational modal (errors that need more room than an ephemeral)."""
    return {
        "type": "modal",
        "title": plain(title, 24),
        "close": plain("Close", 24),
        "blocks": [{"type": "section", "text": mrkdwn(text)}],
    }


# ---------------------------------------------------------------------------
# Home tab


def home_view(
    *,
    slack_user_id: str,
    slack_email: str | None,
    plane_member: dict | None,
    matched_by: str | None,  # 'email' | 'token' | None
    has_token: bool,
    dm_enabled: bool,
    is_admin: bool,
    mappings: list[ProjectChannel],
    project_names: dict[str, str],
    plane_url: str,
    user_mappings: list[tuple[str, dict | None]] | None = None,
    access_request: AccessRequest | None = None,
    access_requests: list[tuple[AccessRequest, dict | None]] | None = None,
    plane_base_url: str = "",
    digests: dict[int, DigestSettings] | None = None,
    triage: tuple[list[str], list[str], str, str, bool] | None = None,
) -> dict:
    """`user_mappings` and `access_requests` are given for Plane workspace
    admins only. user_mappings: (Slack user id, Plane member or None when the
    mapped member is no longer active). access_requests: (request, existing
    Plane member with that email or None). `access_request` is the viewer's own.
    `triage` (admins only): (TRIAGE_CHANNELS, channels turned on here, seen
    emoji, recorded emoji[, TRIAGE_FOLLOWUPS])."""
    blocks: list[dict] = [{"type": "header", "text": plain("Plane", 150)}]

    if plane_member:
        how = {
            "token": "your personal API token",
            "manual": "a mapping set by a Plane workspace admin",
            "approved": "your approved access request",
        }.get(matched_by or "", f"email ({esc(slack_email or '')})")
        status = f"<@{slack_user_id}> is mapped to Plane member *{esc(user_name(plane_member))}* by {how}."
    elif slack_email:
        status = (
            f"No Plane workspace member has your Slack email ({esc(slack_email)}). "
            "Request access below, ask a Plane workspace admin to map you (they do it from this Home tab), "
            "or connect a personal account."
        )
    else:
        status = (
            "Your Slack profile has no email the app can read, so you are not mapped to a Plane member. "
            "Request access below, ask a Plane workspace admin to map you (they do it from this Home tab), "
            "or connect a personal account."
        )
    blocks.append({"type": "section", "block_id": "status", "text": mrkdwn(f"*Connection*\n{status}")})

    if not plane_member:
        state = access_state_text(access_request, plane_base_url)
        blocks.append(
            {
                "type": "section",
                "block_id": "access",
                "text": mrkdwn(
                    "*Access to Plane*\n"
                    + (
                        state
                        or "Not in Plane yet, or you sign in there with another email? Request access and a "
                        "Plane workspace admin approves it."
                    )
                ),
                "accessory": _request_button(access_request),
            }
        )

    if has_token:
        blocks.append(
            {
                "type": "section",
                "block_id": "account",
                "text": mrkdwn("*Personal account*\nConnected — changes you make from Slack are authored by you in Plane."),
                "accessory": {
                    "type": "button",
                    "action_id": "disconnect",
                    "text": plain("Disconnect"),
                    "style": "danger",
                    "confirm": {
                        "title": plain("Disconnect?", 100),
                        "text": mrkdwn("Your stored Plane token will be deleted."),
                        "confirm": plain("Disconnect", 30),
                        "deny": plain("Cancel", 30),
                    },
                },
            }
        )
    else:
        blocks.append(
            {
                "type": "section",
                "block_id": "account",
                "text": mrkdwn(
                    "*Personal account*\nNot connected — changes you make from Slack are written by the bridge bot "
                    "and start with “From Slack — your name”."
                ),
                "accessory": {
                    "type": "button",
                    "action_id": "connect_open",
                    "text": plain("Connect personal account"),
                    "style": "primary",
                },
            }
        )

    if plane_member:
        blocks.append(
            {
                "type": "section",
                "block_id": "dm",
                "text": mrkdwn(
                    "*Personal notifications*\n"
                    + (
                        "On — you get a DM when you are assigned a work item or @mentioned."
                        if dm_enabled
                        else "Off — turn on to get a DM when you are assigned a work item or @mentioned."
                    )
                ),
                "accessory": {
                    "type": "button",
                    "action_id": "toggle_dm",
                    "text": plain("Turn off" if dm_enabled else "Turn on"),
                    "value": "off" if dm_enabled else "on",
                },
            }
        )

    blocks.append({"type": "divider"})
    blocks.append({"type": "section", "text": mrkdwn("*Project notifications*\nPost work item activity of a Plane project to a Slack channel.")})
    if not mappings:
        blocks.append({"type": "context", "elements": [mrkdwn("No project is connected to a channel yet.")]})
    for m in mappings[:HOME_MAX_PROJECT_ROWS]:
        events = ", ".join(label for key, label in EVENT_LABELS.items() if getattr(m, key)) or "nothing (all events off)"
        summary = digest_summary((digests or {}).get(m.id))
        if summary:
            events += "\n" + summary
        section: dict[str, Any] = {
            "type": "section",
            "block_id": f"mapping_{m.id}",
            "text": mrkdwn(f"*{esc(project_names.get(m.project_id, 'Unknown project'))}* → <#{m.channel}>\n{events}"),
        }
        if is_admin:
            section["accessory"] = {
                "type": "overflow",
                "action_id": "mapping_menu",
                "options": [option("Edit", f"edit:{m.id}"), option("Remove", f"remove:{m.id}")],
            }
        blocks.append(section)
    if len(mappings) > HOME_MAX_PROJECT_ROWS:
        hidden = len(mappings) - HOME_MAX_PROJECT_ROWS
        blocks.append({"type": "context", "elements": [mrkdwn(f"…and {hidden} more that do not fit on this page.")]})
    if is_admin:
        blocks.append(
            {
                "type": "actions",
                "block_id": "mapping_actions",
                "elements": [
                    {"type": "button", "action_id": "mapping_add", "text": plain("Add project notification")}
                ],
            }
        )
    else:
        blocks.append(
            {"type": "context", "elements": [mrkdwn("Only Plane workspace admins can manage project notifications.")]}
        )
    if is_admin and user_mappings is not None:
        blocks.extend(_user_mapping_blocks(user_mappings))
    if is_admin and access_requests is not None:
        blocks.extend(_access_blocks(access_requests))
    if is_admin and triage is not None:
        blocks.extend(_triage_blocks(*triage))
    blocks.append({"type": "context", "elements": [mrkdwn(f"Plane: <{plane_url}|{esc(plane_url)}>")]})
    return {"type": "home", "blocks": blocks}


def _text_sections(lines: list[str], *, max_sections: int, block_prefix: str) -> list[dict]:
    """Pack lines into as few section blocks as fit Slack's 3000-character
    section text, at most `max_sections`; says how many lines were left out."""
    chunks: list[list[str]] = [[]]
    size = 0
    for line in lines:
        if chunks[-1] and size + len(line) + 1 > 2800:
            chunks.append([])
            size = 0
        chunks[-1].append(line)
        size += len(line) + 1
    shown = chunks[:max_sections]
    out = [
        {"type": "section", "block_id": f"{block_prefix}_{i}", "text": mrkdwn("\n".join(chunk))}
        for i, chunk in enumerate(shown)
        if chunk
    ]
    hidden = len(lines) - sum(len(c) for c in shown)
    if hidden > 0:
        out.append({"type": "context", "elements": [mrkdwn(f"…and {hidden} more that do not fit on this page.")]})
    return out


def _triage_blocks(
    env_channels: list[str], home_channels: list[str], seen: str, recorded: str, followups: bool = False
) -> list[dict]:
    followup_note = (
        f"A reply that mentions @Plane in a report's thread is a follow-up (:{recorded}: once answered on the "
        "work item). " if followups else ""
    )
    blocks: list[dict] = [
        {"type": "divider"},
        {
            "type": "section",
            "text": mrkdwn(
                "*Bug triage*\nIn these channels a message that mentions @Plane with `[bug]` or `[feature]` is a "
                f"report: the app reacts :{seen}:, Pockymoe picks the report up, and once the work item exists its card "
                f"is posted in the thread, which is then synced, and the reaction becomes :{recorded}:. "
                + followup_note +
                "Only Plane workspace admins see this section."
            ),
        },
    ]
    lines = [f"• <#{c}> _(TRIAGE_CHANNELS)_" for c in env_channels]
    lines += [f"• <#{c}>" for c in home_channels if c not in env_channels]
    if not lines:
        blocks.append({"type": "context", "elements": [mrkdwn("Bug triage is off: no channel is turned on.")]})
    blocks.extend(_text_sections(lines, max_sections=HOME_MAX_TRIAGE_SECTIONS, block_prefix="triage_list"))
    buttons = [{"type": "button", "action_id": "triage_add", "text": plain("Turn on in a channel")}]
    if home_channels:
        buttons.append({"type": "button", "action_id": "triage_remove", "text": plain("Turn off in a channel")})
    blocks.append({"type": "actions", "block_id": "triage_actions", "elements": buttons})
    return blocks


def triage_channel_modal(*, turn_on: bool) -> dict:
    return {
        "type": "modal",
        "callback_id": "triage_add_save" if turn_on else "triage_remove_save",
        "title": plain("Bug triage", 24),
        "submit": plain("Turn on" if turn_on else "Turn off", 24),
        "close": plain("Cancel", 24),
        "blocks": [
            _input(
                "channel",
                "Channel",
                {
                    "type": "conversations_select",
                    "action_id": "value",
                    "placeholder": plain("Select a channel"),
                    "filter": {"include": ["public", "private"], "exclude_bot_users": True},
                },
            ),
            {
                "type": "context",
                "elements": [
                    mrkdwn(
                        "The Plane app must be a member of the channel (`/invite @Plane`). A note is posted there."
                        if turn_on
                        else "Channels listed in TRIAGE_CHANNELS stay on until that setting is changed."
                    )
                ],
            },
        ],
    }


def digest_message(
    *, project: str, items: list[dict], total: int, at_channel: bool, plane_url: str
) -> tuple[str, list[dict]]:
    """(fallback text, blocks) of a nightly digest. `items`: dicts with url,
    identifier, title, state, assignees, age_days."""
    ping = "<!channel> " if at_channel else ""
    if not items:
        head = f"{ping}*{esc(project)}*: no unfinished work items."
        return head, [{"type": "section", "text": mrkdwn(head)}]
    head = f"{ping}*{esc(project)}*: {total} unfinished work item{'s' if total != 1 else ''}"
    lines = []
    for it in items:
        age = "today" if it["age_days"] < 1 else f"{it['age_days']}d"
        who = esc(truncate(it["assignees"], 60)) if it["assignees"] else "_unassigned_"
        lines.append(
            f"• <{it['url']}|{esc(it['identifier'])}> {esc(truncate(it['title'], 120))} · "
            f"{esc(it['state'])} · {who} · {age}"
        )
    out: list[dict] = [{"type": "section", "text": mrkdwn(head)}]
    out.extend(_text_sections(lines, max_sections=20, block_prefix="digest"))
    if total > len(items):
        out.append({"type": "context", "elements": [mrkdwn(f"…and {total - len(items)} more in <{plane_url}|Plane>.")]})
    return f"{head}.", out


def stale_message(items: list[dict], days: int) -> tuple[str, list[dict]]:
    """DM listing a person's work items without changes for `days` days."""
    head = (
        f"{'This work item has' if len(items) == 1 else f'These {len(items)} work items have'} had no changes "
        f"for {days} days or more. Still on it? An update or a state change in Plane resets the clock."
    )
    lines = [
        f"• <{it['url']}|{esc(it['identifier'])}> {esc(truncate(it['title'], 120))} · {esc(it['state'])} · "
        f"last change {it['idle_days']}d ago"
        for it in items
    ]
    blocks = [{"type": "section", "text": mrkdwn(head)}]
    blocks.extend(_text_sections(lines, max_sections=10, block_prefix="stale"))
    return head, blocks


def _user_mapping_blocks(user_mappings: list[tuple[str, dict | None]]) -> list[dict]:
    blocks: list[dict] = [
        {"type": "divider"},
        {
            "type": "section",
            "text": mrkdwn(
                "*User mappings*\nMap a Slack user to a Plane member when their emails differ. "
                "Only Plane workspace admins see this section."
            ),
        },
    ]
    if not user_mappings:
        blocks.append({"type": "context", "elements": [mrkdwn("No manual user mappings yet.")]})
    lines = []
    for slack_id, member in user_mappings:
        if member is None:
            lines.append(f"• <@{slack_id}> → :warning: _stale: no longer an active Plane workspace member_")
        else:
            email = f" ({esc(member['email'])})" if member.get("email") else ""
            lines.append(f"• <@{slack_id}> → *{esc(truncate(user_name(member), 80))}*{email}")
    blocks.extend(_text_sections(lines, max_sections=HOME_MAX_TEXT_SECTIONS, block_prefix="usermap_list"))
    buttons = [{"type": "button", "action_id": "usermap_add", "text": plain("Add user mapping")}]
    if user_mappings:
        buttons.append({"type": "button", "action_id": "usermap_remove", "text": plain("Remove user mapping")})
    blocks.append({"type": "actions", "block_id": "usermap_actions", "elements": buttons})
    return blocks


# ---------------------------------------------------------------------------
# Reading modal state


def find_block(values: dict, name: str) -> dict | None:
    """state.values entry for block `name` or its per-project variant `name__xxxx`."""
    for block_id, actions in values.items():
        if block_id == name or block_id.startswith(name + "__"):
            return next(iter(actions.values()), None)
    return None


def read_value(values: dict, name: str) -> Any:
    """Plain value of an input: text, selected value, list of selected values."""
    el = find_block(values, name)
    if not el:
        return None
    kind = el.get("type")
    if kind == "plain_text_input":
        return el.get("value")
    if kind in ("static_select", "external_select", "radio_buttons"):
        return (el.get("selected_option") or {}).get("value")
    if kind in ("multi_static_select", "checkboxes"):
        return [o["value"] for o in el.get("selected_options") or []]
    if kind == "conversations_select":
        return el.get("selected_conversation")
    if kind == "users_select":
        return el.get("selected_user")
    if kind == "channels_select":
        return el.get("selected_channel")
    return None
