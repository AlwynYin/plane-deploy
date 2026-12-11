"""In-memory stand-in for the parts of Plane's /api/v1/ the bridge calls,
served through httpx.MockTransport (no sockets). Shapes follow what the real
v1.5.1 API returned on the trial instance."""
from __future__ import annotations

import json
import re
import time
import uuid

import httpx

SLUG = "acme"
U = r"([0-9a-f-]{36})"


def _page(rows: list) -> dict:
    return {"results": rows, "next_page_results": False, "next_cursor": "", "total_results": len(rows)}


def iso(ts: float) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(ts)) + f".{int(ts % 1 * 1e6):06d}Z"


GROUP_ORDER = ["backlog", "unstarted", "started", "completed", "cancelled"]


class FakePlane:
    def __init__(self):
        self.requests: list[tuple[str, str, dict | None, str]] = []
        self.rate_limited = 0  # answer this many requests with 429 first
        self.retry_after = "7"
        self.page_overlap = 0  # repeat this many items at the start of the next page (a reordering Plane)
        self.project_id = str(uuid.uuid4())
        self.users = {
            "bot": self._user("Slack", "Bridge", "bot@example.com", 20),
            "admin": self._user("Ada", "Admin", "admin@example.com", 20),
            "alice": self._user("Alice", "Able", "alice@example.com", 15),
            "bob": self._user("Bob", "Baker", "bob@example.com", 15),
        }
        self.tokens = {"bot-key": "bot", "alice-key": "alice"}
        self.project = {
            "id": self.project_id, "identifier": "BRG", "name": "Bridge Demo",
            "is_member": True, "archived_at": None, "intake_view": True,
        }
        self.project_member_keys = {"bot", "admin", "alice", "bob"}
        self.states = [
            {"id": str(uuid.uuid4()), "name": "Todo", "group": "unstarted", "color": "#aaa", "default": True},
            {"id": str(uuid.uuid4()), "name": "In Progress", "group": "started", "color": "#bbb", "default": False},
            {"id": str(uuid.uuid4()), "name": "Done", "group": "completed", "color": "#ccc", "default": False},
        ]
        self.labels = [{"id": str(uuid.uuid4()), "name": "bug", "color": "#f00"}]
        self.issues: dict[str, dict] = {}
        self.comments: dict[str, dict] = {}
        self.links: dict[str, dict] = {}  # work item links
        self.invitations: dict[str, dict] = {}
        self.modules: dict[str, dict] = {}  # id -> {id, name, project, issues: set}
        self.extra_projects: dict[str, dict] = {}  # id -> {"project": ..., "members": set of user keys}
        self.seq = 0

    @staticmethod
    def _user(first: str, last: str, email: str, role: int) -> dict:
        return {
            "id": str(uuid.uuid4()), "first_name": first, "last_name": last, "email": email,
            "display_name": first.lower(), "role": role, "is_active": True, "is_bot": False, "avatar_url": None,
        }

    def add_member(self, key: str, first: str, last: str, email: str, role: int = 15, *, project: bool = True) -> dict:
        self.users[key] = self._user(first, last, email, role)
        if project:
            self.project_member_keys.add(key)
        return self.users[key]

    def join(self, key: str, first: str, last: str, email: str) -> dict:
        """The invited person signs in to Plane and accepts the invitation:
        they become a workspace member with the invited role, and (as in the
        real thing) the invitation is gone. Fails without an invitation."""
        invite = next(i for i in self.invitations.values() if i["email"] == email)
        del self.invitations[invite["id"]]
        return self.add_member(key, first, last, email, role=invite["role"], project=False)

    def add_project(self, identifier: str, name: str, members: set[str]) -> str:
        """A further project (shares the main project's states and labels)."""
        pid = str(uuid.uuid4())
        self.extra_projects[pid] = {
            "project": {"id": pid, "identifier": identifier, "name": name, "is_member": True, "archived_at": None,
                        "intake_view": False},
            "members": set(members),
        }
        return pid

    def add_module(self, name: str, issue_ids: list[str], project: str | None = None) -> dict:
        module = {"id": str(uuid.uuid4()), "name": name, "project": project or self.project_id, "issues": set(issue_ids)}
        self.modules[module["id"]] = module
        return module

    def uid(self, key: str) -> str:
        return self.users[key]["id"]

    def state(self, name: str) -> dict:
        return next(s for s in self.states if s["name"] == name)

    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self.handle)

    def client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(transport=self.transport(), base_url="http://plane.test/api/v1")

    def calls(self, method: str, pattern: str) -> list[tuple[str, str, dict | None, str]]:
        return [r for r in self.requests if r[0] == method and re.search(pattern, r[1])]

    # ---- helpers used by tests ---------------------------------------
    def add_issue(self, name: str = "Existing item", **extra) -> dict:
        self.seq += 1
        issue = {
            "id": str(uuid.uuid4()), "name": name, "sequence_id": self.seq, "project": self.project_id,
            "state": self.states[0]["id"], "priority": "none", "assignees": [], "labels": [],
            "description_html": "", "created_by": self.uid("admin"),
            "external_id": None, "external_source": None,
            "created_at": iso(time.time()), "updated_at": iso(time.time()),
        }
        issue.update(extra)
        self.issues[issue["id"]] = issue
        return issue

    def expanded(self, issue: dict) -> dict:
        out = dict(issue)
        out["state"] = next(s for s in self.states if s["id"] == issue["state"])
        users = {u["id"]: u for u in self.users.values()}
        out["assignees"] = [users[a] for a in issue["assignees"]]
        out["labels"] = [lb for lb in self.labels if lb["id"] in issue["labels"]]
        return out

    def webhook(self, event: str, action: str, data: dict, *, actor: str = "admin", field=None, old=None, new=None) -> dict:
        return {
            "event": event, "action": action, "webhook_id": "wh", "workspace_id": "ws", "workspace_slug": SLUG,
            "data": data,
            "activity": {"field": field, "old_value": old, "new_value": new, "actor": self.users[actor],
                         "old_identifier": None, "new_identifier": None},
        }

    def _list_issues(self, request: httpx.Request, project_id: str | None = None) -> httpx.Response:
        """GET work-items/: the external_id lookup, or a page of work items in
        the requested order (offset cursor, as Plane's paginator)."""
        params = request.url.params
        if params.get("external_id") and params.get("external_source"):
            hit = [i for i in self.issues.values()
                   if (i.get("external_id"), i.get("external_source")) == (params["external_id"], params["external_source"])]
            if not hit:
                return httpx.Response(404, json={"error": "The requested resource does not exist."})
            return httpx.Response(200, json=hit[0])
        order = params.get("order_by", "-created_at")
        project_id = project_id or self.project_id
        rows = [i for i in self.issues.values() if i["project"] == project_id]
        if order.lstrip("-") == "state__group":
            group = {s["id"]: s["group"] for s in self.states}
            rank = lambda i: GROUP_ORDER.index(group[i["state"]]) if group[i["state"]] in GROUP_ORDER else 5  # noqa: E731
            rows.sort(key=lambda i: (rank(i), i["sequence_id"]), reverse=order.startswith("-"))
        else:
            field = order.lstrip("-")
            rows.sort(key=lambda i: (i.get(field) or "", i["sequence_id"]), reverse=order.startswith("-"))
        per_page = int(params.get("per_page", 100))
        offset = int(params.get("cursor") or 0)
        chunk = rows[offset: offset + per_page]
        expand = params.get("expand") or ""
        results = [self.expanded(i) if "state" in expand else dict(i) for i in chunk]
        if params.get("fields"):
            keep = params["fields"].split(",")
            results = [{k: r.get(k) for k in keep} for r in results]
        more = offset + per_page < len(rows)
        return httpx.Response(200, json={"results": results, "next_page_results": more,
                                         "next_cursor": str(offset + per_page - self.page_overlap) if more else "",
                                         "total_results": len(rows)})

    def _modules(self, project_id: str, module_id: str | None) -> httpx.Response:
        if module_id is None:
            rows = [{"id": m["id"], "name": m["name"], "project": m["project"]}
                    for m in self.modules.values() if m["project"] == project_id]
            return httpx.Response(200, json=_page(rows))
        module = self.modules.get(module_id)
        if module is None:
            return httpx.Response(404, json={"error": "The requested resource does not exist."})
        return httpx.Response(200, json=_page([dict(self.issues[i]) for i in sorted(module["issues"]) if i in self.issues]))

    def _extra(self, request: httpx.Request, method: str, project_id: str, rest: str, actor_key: str) -> httpx.Response:
        extra = self.extra_projects[project_id]
        if actor_key not in extra["members"]:
            return httpx.Response(403, json={"detail": "You do not have permission to perform this action."})
        if rest == "states/":
            return httpx.Response(200, json=_page(self.states))
        if rest == "labels/":
            return httpx.Response(200, json=_page(self.labels))
        if rest == "project-members-lite/":
            return httpx.Response(200, json=_page([self.users[k] for k in sorted(extra["members"])]))
        if rest == "work-items/" and method == "GET":
            return self._list_issues(request, project_id)
        if rest.startswith("modules/"):
            m = re.fullmatch(rf"modules/(?:{U}/module-issues/)?", rest)
            return self._modules(project_id, m.group(1) if m else None)
        m = re.fullmatch(rf"work-items/{U}/", rest)
        if m and m.group(1) in self.issues:
            return httpx.Response(200, json=self.expanded(self.issues[m.group(1)]))
        m = re.fullmatch(rf"work-items/{U}/comments/", rest)
        if m and method == "GET":
            return httpx.Response(200, json=_page([c for c in self.comments.values() if c["issue"] == m.group(1)]))
        return httpx.Response(404, json={"error": "The requested resource does not exist."})

    # ---- HTTP --------------------------------------------------------
    def handle(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path.removeprefix("/api/v1")
        body = json.loads(request.content) if request.content else None
        key = request.headers.get("X-API-Key", "")
        self.requests.append((request.method, path, body, key))
        if self.rate_limited > 0:
            self.rate_limited -= 1
            return httpx.Response(429, headers={"Retry-After": self.retry_after},
                                  json={"error_code": 5900, "error_message": "RATE_LIMIT_EXCEEDED"})
        actor_key = self.tokens.get(key)
        if actor_key is None:
            return httpx.Response(403, json={"detail": "Given API token is not valid"})
        actor = self.users[actor_key]
        method = request.method
        ws = f"/workspaces/{SLUG}"
        pid = self.project_id

        if path == "/users/me/":
            return httpx.Response(200, json=actor)
        if path == f"{ws}/members-lite/":
            return httpx.Response(200, json=_page(list(self.users.values())))
        if path == f"{ws}/projects/":
            return httpx.Response(200, json=_page([self.project] + [x["project"] for x in self.extra_projects.values()]))
        if path == f"{ws}/invitations/" and method == "POST":
            if actor["role"] != 20:  # only workspace admins may invite
                return httpx.Response(403, json={"detail": "You do not have permission to perform this action."})
            if any(i["email"] == body["email"] for i in self.invitations.values()):
                return httpx.Response(400, json={"non_field_errors": ["Email already invited"]})
            invite = {"id": str(uuid.uuid4()), "email": body["email"], "role": body.get("role", 5), "accepted": False,
                      "responded_at": None}
            self.invitations[invite["id"]] = invite  # (the real API happily invites existing members too)
            return httpx.Response(201, json=invite)
        m = re.fullmatch(rf"{ws}/invitations/{U}/", path)
        if m and method == "DELETE":
            if self.invitations.pop(m.group(1), None) is None:
                return httpx.Response(404, json={"error": "The required object does not exist."})
            return httpx.Response(204)
        if path == f"{ws}/projects/{pid}/members/" and method == "POST":
            target = next((k for k, u in self.users.items() if u["id"] == body["member"] and u["is_active"]), None)
            if target is None:
                return httpx.Response(400, json={"member": ["Member not found in workspace"]})
            if self.users[target]["role"] == 5 and body["role"] > 5:
                return httpx.Response(400, json={"non_field_errors": ["You cannot assign a role higher than the member's workspace role"]})
            if target in self.project_member_keys:
                return httpx.Response(400, json={"error": "The payload is not valid"})
            self.project_member_keys.add(target)
            return httpx.Response(201, json={"id": str(uuid.uuid4()), "member": body["member"], "role": body["role"]})
        m = re.fullmatch(rf"{ws}/projects/{U}/(.*)", path)
        if m and m.group(1) in self.extra_projects:
            return self._extra(request, method, m.group(1), m.group(2), actor_key)
        m = re.fullmatch(rf"{ws}/projects/{U}/modules/(?:{U}/module-issues/)?", path)
        if m and method == "GET" and (m.group(1) == pid or m.group(1) in self.extra_projects):
            return self._modules(m.group(1), m.group(2))
        if path == f"{ws}/projects/{pid}/states/":
            return httpx.Response(200, json=_page(self.states))
        if path == f"{ws}/projects/{pid}/labels/":
            return httpx.Response(200, json=_page(self.labels))
        if path == f"{ws}/projects/{pid}/project-members-lite/":
            return httpx.Response(200, json=_page([self.users[k] for k in sorted(self.project_member_keys)]))
        if path == f"{ws}/work-items/search/":
            q = request.url.params.get("search", "").lower()
            hits = [
                {"id": i["id"], "name": i["name"], "sequence_id": i["sequence_id"],
                 "project__identifier": "BRG", "project_id": pid, "workspace__slug": SLUG}
                for i in self.issues.values() if q in i["name"].lower()
            ]
            return httpx.Response(200, json={"issues": hits})
        m = re.fullmatch(rf"{ws}/work-items/([A-Z]+)-(\d+)/", path)
        if m:
            hit = [i for i in self.issues.values() if i["sequence_id"] == int(m.group(2)) and m.group(1) == "BRG"]
            if not hit:
                return httpx.Response(404, json={"error": "The requested resource does not exist."})
            return httpx.Response(200, json=self.expanded(hit[0]))
        if actor_key not in self.project_member_keys and f"/projects/{pid}/" in path:
            return httpx.Response(403, json={"detail": "You do not have permission to perform this action."})
        if path == f"{ws}/projects/{pid}/intake-issues/" and method == "POST":
            issue = self.add_issue(body["issue"]["name"], description_html=body["issue"].get("description_html", ""),
                                   priority=body["issue"].get("priority", "none"), created_by=actor["id"])
            detail = self.expanded(issue)
            detail["state"] = {"id": str(uuid.uuid4()), "name": "Triage", "group": "triage", "color": "#000"}
            return httpx.Response(201, json={"id": str(uuid.uuid4()), "issue": issue["id"], "issue_detail": detail})
        if path == f"{ws}/projects/{pid}/work-items/" and method == "GET":
            return self._list_issues(request)
        if path == f"{ws}/projects/{pid}/work-items/" and method == "POST":
            fields = {k: v for k, v in body.items() if k != "name"}
            html = fields.get("description_html") or ""
            if html.count("</p>") + html.count("</ul>") + html.count("</ol>") > 1 and not html.startswith("<div>"):
                # like the real API, which re-serialises multi-block descriptions inside a <div>
                fields["description_html"] = f"<div>{html}</div>"
            issue = self.add_issue(body["name"], created_by=actor["id"], **fields)
            return httpx.Response(201, json=issue)
        m = re.fullmatch(rf"{ws}/projects/{pid}/work-items/{U}/", path)
        if m:
            issue = self.issues.get(m.group(1))
            if issue is None:
                return httpx.Response(404, json={"error": "The requested resource does not exist."})
            if method == "PATCH":
                issue.update(body)
                return httpx.Response(200, json=issue)
            return httpx.Response(200, json=self.expanded(issue))
        m = re.fullmatch(rf"{ws}/projects/{pid}/work-items/{U}/comments/", path)
        if m:
            if m.group(1) not in self.issues:
                return httpx.Response(404, json={"error": "The requested resource does not exist."})
            if method == "GET":
                return httpx.Response(200, json=_page([c for c in self.comments.values() if c["issue"] == m.group(1)]))
            ext = (body.get("external_source"), body.get("external_id"))
            if all(ext):
                dup = [c for c in self.comments.values() if (c["external_source"], c["external_id"]) == ext]
                if dup:
                    return httpx.Response(409, json={"error": "exists", "id": dup[0]["id"]})
            comment = {
                "id": str(uuid.uuid4()), "issue": m.group(1), "project": pid, "comment_html": body["comment_html"],
                "external_source": body.get("external_source"), "external_id": body.get("external_id"),
                "actor": actor["id"], "created_by": actor["id"], "created_at": iso(time.time()),
            }
            self.comments[comment["id"]] = comment
            return httpx.Response(201, json=comment)
        m = re.fullmatch(rf"{ws}/projects/{pid}/work-items/{U}/links/", path)
        if m:
            if m.group(1) not in self.issues:
                return httpx.Response(404, json={"error": "The requested resource does not exist."})
            if method == "GET":
                return httpx.Response(200, json=_page([lk for lk in self.links.values() if lk["issue"] == m.group(1)]))
            if any(lk["issue"] == m.group(1) and lk["url"] == body["url"] for lk in self.links.values()):
                return httpx.Response(400, json={"error": "URL already exists for this Issue"})
            link = {"id": str(uuid.uuid4()), "issue": m.group(1), "project": pid, "url": body["url"],
                    "title": body.get("title"), "metadata": {}, "created_by": actor["id"]}
            self.links[link["id"]] = link
            return httpx.Response(201, json=link)
        m = re.fullmatch(rf"{ws}/projects/{pid}/work-items/{U}/links/{U}/", path)
        if m:
            link = self.links.get(m.group(2))
            if link is None or link["issue"] != m.group(1):
                return httpx.Response(404, json={"error": "The requested resource does not exist."})
            if method == "DELETE":
                del self.links[m.group(2)]
                return httpx.Response(204)
            if method == "PATCH":
                link.update(body)
            return httpx.Response(200, json=link)
        m = re.fullmatch(rf"{ws}/projects/{pid}/work-items/{U}/comments/{U}/", path)
        if m:
            comment = self.comments.get(m.group(2))
            if comment is None:
                return httpx.Response(404, json={"error": "The requested resource does not exist."})
            if method == "DELETE":
                del self.comments[m.group(2)]
                return httpx.Response(204)
            comment.update(body)
            return httpx.Response(200, json=comment)
        return httpx.Response(404, json={"error": f"fake plane: no route {method} {path}"})
