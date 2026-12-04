"""Plane public REST API client (/api/v1/, X-API-Key), as shipped in v1.5.1.

Plane throttles each API key to 60 requests/minute, so lookups that rarely
change (projects, states, labels, members) are cached with a short TTL and a
429 is retried a bounded number of times, honouring Retry-After.
"""
from __future__ import annotations

import asyncio
import logging
import re
import time
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable
from urllib.parse import urlparse

import httpx

log = logging.getLogger("bridge.plane")

PRIORITIES = ("urgent", "high", "medium", "low", "none")
DONE_GROUPS = ("completed", "cancelled")
IDENTIFIER_RE = re.compile(r"^\s*([A-Za-z0-9]{1,12})[-\s](\d{1,9})\s*$")
_UUID = r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}"


class PlaneError(Exception):
    def __init__(self, status: int, detail: str):
        super().__init__(f"Plane API {status}: {detail}")
        self.status = status
        self.detail = detail


class PlaneRateLimited(PlaneError):
    def __init__(self, retry_after: float):
        super().__init__(429, f"rate limited, retry in {retry_after:.0f}s")
        self.retry_after = retry_after


class PlaneNotFound(PlaneError):
    pass


class PlaneForbidden(PlaneError):
    """401/403: bad token, or the token's user lacks access."""


class PlaneConflict(PlaneError):
    """409: an object with the same external_source/external_id exists."""

    def __init__(self, status: int, detail: str, existing_id: str | None):
        super().__init__(status, detail)
        self.existing_id = existing_id


class TTLCache:
    def __init__(self, ttl: float, clock: Callable[[], float] = time.monotonic):
        self.ttl = ttl
        self._clock = clock
        self._data: dict[str, tuple[float, Any]] = {}

    def get(self, key: str) -> Any | None:
        hit = self._data.get(key)
        if hit is None:
            return None
        if hit[0] < self._clock():
            self._data.pop(key, None)
            return None
        return hit[1]

    def set(self, key: str, value: Any, ttl: float | None = None) -> None:
        self._data[key] = (self._clock() + (self.ttl if ttl is None else ttl), value)

    def invalidate(self, prefix: str = "") -> None:
        for key in [k for k in self._data if k.startswith(prefix)]:
            self._data.pop(key, None)


def user_name(user: dict | None) -> str:
    """Human name of a Plane user dict (UserLite shape)."""
    if not user:
        return "Someone"
    full = " ".join(p for p in (user.get("first_name"), user.get("last_name")) if p).strip()
    return full or user.get("display_name") or user.get("email") or "Someone"


@dataclass
class IssueView:
    """What cards and notifications need, normalised from the three shapes
    Plane uses (GET ?expand=, webhook `data`, intake `issue_detail`)."""

    id: str
    project_id: str
    identifier: str  # e.g. BRG-12
    name: str
    url: str
    state_id: str | None = None
    state_name: str = "—"
    state_group: str = ""
    priority: str = "none"
    assignees: list[dict] = field(default_factory=list)  # UserLite dicts
    labels: list[dict] = field(default_factory=list)  # {id, name, color}
    description_html: str = ""
    is_intake: bool = False

    @property
    def assignee_ids(self) -> list[str]:
        return [str(a["id"]) for a in self.assignees]

    @property
    def label_ids(self) -> list[str]:
        return [str(lb["id"]) for lb in self.labels]


class PlaneClient:
    def __init__(
        self,
        *,
        api_url: str,
        base_url: str,
        workspace_slug: str,
        api_key: str,
        cache_ttl: float = 300.0,
        http: httpx.AsyncClient | None = None,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        max_retries: int = 2,
    ):
        self.slug = workspace_slug
        self.base_url = base_url.rstrip("/")
        self._api_key = api_key
        self._http = http or httpx.AsyncClient(base_url=api_url.rstrip("/") + "/api/v1", timeout=20.0)
        self._sleep = sleep
        self._max_retries = max_retries
        self.cache = TTLCache(cache_ttl)
        # Optional hook (kind, project_id, issue_id, detail) after each successful
        # write; the Pockymoe feed uses it to mark events the bridge caused.
        self.on_write: Callable[[str, str, str | None, Any], None] | None = None

    def _wrote(self, kind: str, project_id: str, issue_id, detail=None) -> None:
        if self.on_write is None:
            return
        try:
            self.on_write(kind, str(project_id), str(issue_id) if issue_id else None, detail)
        except Exception:  # bookkeeping must never fail a write
            log.exception("on_write hook failed")

    async def aclose(self) -> None:
        await self._http.aclose()

    # ---- transport ---------------------------------------------------
    async def request(
        self,
        method: str,
        path: str,
        *,
        token: str | None = None,
        json: Any = None,
        params: dict | None = None,
        max_wait: float = 2.0,
    ) -> Any:
        """One API call. On 429, waits Retry-After and retries, but only while
        the total wait stays within `max_wait` seconds and at most
        `max_retries` times; otherwise raises PlaneRateLimited. Interactive
        Slack paths keep the default small budget (Slack wants an answer in
        3 s); background work passes a larger one."""
        waited = 0.0
        attempt = 0
        while True:
            resp = await self._http.request(
                method, path, json=json, params=params, headers={"X-API-Key": token or self._api_key}
            )
            if resp.status_code != 429:
                return self._parse(resp)
            try:
                retry_after = float(resp.headers.get("Retry-After", "60"))
            except ValueError:
                retry_after = 60.0
            attempt += 1
            if attempt > self._max_retries or waited + retry_after > max_wait:
                raise PlaneRateLimited(retry_after)
            log.warning("Plane rate limit hit; retrying %s %s in %.0fs", method, path, retry_after)
            await self._sleep(retry_after + 0.5)
            waited += retry_after

    @staticmethod
    def _parse(resp: httpx.Response) -> Any:
        if resp.status_code == 204 or not resp.content:
            body: Any = None
        else:
            try:
                body = resp.json()
            except ValueError:
                body = resp.text
        if resp.status_code < 400:
            return body
        detail = body if isinstance(body, str) else str(body)
        detail = detail[:300]
        if resp.status_code == 404:
            raise PlaneNotFound(404, detail)
        if resp.status_code in (401, 403):
            raise PlaneForbidden(resp.status_code, detail)
        if resp.status_code == 409:
            existing = body.get("id") if isinstance(body, dict) else None
            raise PlaneConflict(409, detail, existing)
        raise PlaneError(resp.status_code, detail)

    def _ws(self, suffix: str) -> str:
        return f"/workspaces/{self.slug}/{suffix.lstrip('/')}"

    async def _paged(self, path: str, *, token: str | None = None, max_wait: float = 2.0) -> list[dict]:
        out: list[dict] = []
        cursor: str | None = None
        for _ in range(20):  # hard stop; pages hold up to 1000 rows
            params = {"per_page": 100}
            if cursor:
                params["cursor"] = cursor
            page = await self.request("GET", path, token=token, params=params, max_wait=max_wait)
            if isinstance(page, list):
                return page
            out.extend(page.get("results", []))
            if not page.get("next_page_results"):
                break
            cursor = page.get("next_cursor")
        return out

    async def _cached(self, key: str, loader: Callable[[], Awaitable[Any]]) -> Any:
        hit = self.cache.get(key)
        if hit is not None:
            return hit
        value = await loader()
        self.cache.set(key, value)
        return value

    # ---- cached lookups (bot token) ----------------------------------
    async def me(self, token: str | None = None) -> dict:
        return await self.request("GET", "/users/me/", token=token)

    async def projects(self, *, max_wait: float = 2.0) -> list[dict]:
        """Unarchived projects the bot is a member of."""

        async def load() -> list[dict]:
            rows = await self._paged(self._ws("projects/"), max_wait=max_wait)
            return [p for p in rows if p.get("is_member") and not p.get("archived_at")]

        return await self._cached("projects", load)

    async def project(self, project_id: str, *, max_wait: float = 2.0) -> dict | None:
        for p in await self.projects(max_wait=max_wait):
            if str(p["id"]) == str(project_id):
                return p
        return None

    async def project_by_identifier(self, identifier: str) -> dict | None:
        for p in await self.projects():
            if p["identifier"].lower() == identifier.lower():
                return p
        return None

    async def states(self, project_id: str, *, max_wait: float = 2.0) -> list[dict]:
        async def load() -> list[dict]:
            return await self._paged(self._ws(f"projects/{project_id}/states/"), max_wait=max_wait)

        return await self._cached(f"states:{project_id}", load)

    async def labels(self, project_id: str, *, max_wait: float = 2.0) -> list[dict]:
        async def load() -> list[dict]:
            return await self._paged(self._ws(f"projects/{project_id}/labels/"), max_wait=max_wait)

        return await self._cached(f"labels:{project_id}", load)

    async def project_members(self, project_id: str, *, max_wait: float = 2.0) -> list[dict]:
        """Active, human project members: id, names, email, display_name, role
        (20 admin, 15 member, 5 guest)."""

        async def load() -> list[dict]:
            rows = await self._paged(self._ws(f"projects/{project_id}/project-members-lite/"), max_wait=max_wait)
            return [m for m in rows if m.get("is_active") and not m.get("is_bot")]

        return await self._cached(f"members:{project_id}", load)

    async def workspace_members(self, *, max_wait: float = 2.0, fresh: bool = False) -> list[dict]:
        """Active workspace members with `role` (20 admin, 15 member, 5 guest).
        `fresh` skips the cache (to notice someone who has just joined)."""

        async def load() -> list[dict]:
            rows = await self._paged(self._ws("members-lite/"), max_wait=max_wait)
            return [m for m in rows if m.get("is_active")]

        if fresh:
            self.cache.invalidate("ws_members")
        return await self._cached("ws_members", load)

    # ---- invitations and memberships (the bot must be a workspace admin) ----
    async def create_invitation(self, email: str, role: int, *, max_wait: float = 2.0) -> dict:
        """Invite an email to the workspace. Plane sends no mail for invitations
        created through this API; the invitee accepts it in Plane after signing in."""
        return await self.request(
            "POST", self._ws("invitations/"), json={"email": email, "role": role}, max_wait=max_wait
        )

    async def delete_invitation(self, invitation_id: str, *, max_wait: float = 2.0) -> None:
        await self.request("DELETE", self._ws(f"invitations/{invitation_id}/"), max_wait=max_wait)

    async def add_project_member(self, project_id: str, member_id: str, role: int, *, max_wait: float = 2.0) -> dict:
        body = await self.request(
            "POST", self._ws(f"projects/{project_id}/members/"), json={"member": member_id, "role": role},
            max_wait=max_wait,
        )
        self.cache.invalidate(f"members:{project_id}")
        return body

    # ---- work items --------------------------------------------------
    def issue_url(self, identifier: str) -> str:
        return f"{self.base_url}/{self.slug}/browse/{identifier}/"

    def intake_url(self, project_id: str, issue_id: str) -> str:
        return f"{self.base_url}/{self.slug}/projects/{project_id}/intake/?currentTab=open&inboxIssueId={issue_id}"

    async def view_from(self, data: dict, *, is_intake: bool = False, max_wait: float = 2.0) -> IssueView:
        """Build an IssueView from an expanded issue dict."""
        project_id = data["project"]["id"] if isinstance(data.get("project"), dict) else str(data["project"])
        project = await self.project(project_id, max_wait=max_wait)
        ident = f"{project['identifier']}-{data['sequence_id']}" if project else f"#{data['sequence_id']}"
        state = data.get("state")
        if isinstance(state, str):  # not expanded
            match = [s for s in await self.states(project_id, max_wait=max_wait) if str(s["id"]) == state]
            state = match[0] if match else {"id": state, "name": "—", "group": ""}
        state = state or {}
        is_intake = is_intake or state.get("group") == "triage"
        return IssueView(
            id=str(data["id"]),
            project_id=str(project_id),
            identifier=ident,
            name=data.get("name") or "",
            url=self.intake_url(project_id, str(data["id"])) if is_intake else self.issue_url(ident),
            state_id=str(state["id"]) if state.get("id") else None,
            state_name=state.get("name") or "—",
            state_group=state.get("group") or "",
            priority=data.get("priority") or "none",
            assignees=[a for a in data.get("assignees") or [] if isinstance(a, dict)],
            labels=[lb for lb in data.get("labels") or [] if isinstance(lb, dict)],
            description_html=data.get("description_html") or "",
            is_intake=is_intake,
        )

    async def get_issue_data(self, project_id: str, issue_id: str, *, max_wait: float = 2.0) -> dict:
        """The raw work item (with created_by, external_id, external_source), expanded as get_issue."""
        return await self.request(
            "GET",
            self._ws(f"projects/{project_id}/work-items/{issue_id}/"),
            params={"expand": "state,assignees,labels"},
            max_wait=max_wait,
        )

    async def get_issue(self, project_id: str, issue_id: str, *, max_wait: float = 2.0) -> IssueView:
        data = await self.get_issue_data(project_id, issue_id, max_wait=max_wait)
        return await self.view_from(data, max_wait=max_wait)

    async def get_issue_by_identifier(
        self, identifier: str, sequence: int, *, token: str | None = None, max_wait: float = 2.0
    ) -> IssueView:
        data = await self.request(
            "GET",
            self._ws(f"work-items/{identifier.upper()}-{int(sequence)}/"),
            params={"expand": "state,assignees,labels"},
            token=token,
            max_wait=max_wait,
        )
        return await self.view_from(data, max_wait=max_wait)

    async def list_issues(
        self,
        project_id: str,
        *,
        order_by: str = "-created_at",
        expand: str | None = None,
        max_pages: int = 1,
        stop: Callable[[dict], bool] | None = None,
        max_wait: float = 2.0,
    ) -> list[dict]:
        """Work items of a project, newest first by default, at most `max_pages`
        pages of 100 (raw dicts; `expand` as in get_issue). No further page is
        read once a page holds an item for which `stop` is true. The v1.5.1 API
        has no server-side filters other than external_id/external_source, so
        callers filter what they get. Plane's orderings are not unique (many
        items share a state group), so an item that moves between pages is
        returned once: later copies of an id are dropped."""
        out: list[dict] = []
        seen: set[str] = set()
        cursor: str | None = None
        for _ in range(max(1, max_pages)):
            params: dict[str, Any] = {"per_page": 100, "order_by": order_by}
            if expand:
                params["expand"] = expand
            if cursor:
                params["cursor"] = cursor
            page = await self.request(
                "GET", self._ws(f"projects/{project_id}/work-items/"), params=params, max_wait=max_wait
            )
            if isinstance(page, list):
                return page
            rows = page.get("results", [])
            for row in rows:
                key = str(row.get("id"))
                if key not in seen:
                    seen.add(key)
                    out.append(row)
            if not page.get("next_page_results") or (stop is not None and any(stop(r) for r in rows)):
                break
            cursor = page.get("next_cursor")
        return out

    async def issues_page(
        self, project_id: str, *, cursor: str | None = None, fields: str | None = None, expand: str | None = None,
        order_by: str = "created_at", max_wait: float = 2.0,
    ) -> tuple[list[dict], str | None]:
        """One page (100) of a project's work items and the cursor of the next
        page (None at the end). `fields` narrows each row (e.g. "id,updated_at")."""
        params: dict[str, Any] = {"per_page": 100, "order_by": order_by}
        if fields:
            params["fields"] = fields
        if expand:
            params["expand"] = expand
        if cursor:
            params["cursor"] = cursor
        page = await self.request(
            "GET", self._ws(f"projects/{project_id}/work-items/"), params=params, max_wait=max_wait
        )
        if isinstance(page, list):
            return page, None
        nxt = page.get("next_cursor") if page.get("next_page_results") else None
        return list(page.get("results", [])), (nxt or None)

    async def modules(self, project_id: str, *, max_wait: float = 2.0) -> list[dict]:
        """A project's modules (not cached: the query index refreshes them per sweep)."""
        return await self._paged(self._ws(f"projects/{project_id}/modules/"), max_wait=max_wait)

    async def module_issue_ids(self, project_id: str, module_id: str, *, max_wait: float = 2.0) -> set[str]:
        rows = await self._paged(
            self._ws(f"projects/{project_id}/modules/{module_id}/module-issues/"), max_wait=max_wait
        )
        return {str(r.get("issue") or r.get("id")) for r in rows if isinstance(r, dict) and (r.get("issue") or r.get("id"))}

    async def list_comments(self, project_id: str, issue_id: str, *, max_wait: float = 2.0) -> list[dict]:
        return await self._paged(self._comments(project_id, issue_id), max_wait=max_wait)

    async def create_issue(self, project_id: str, payload: dict, *, token: str | None = None) -> dict:
        body = await self.request("POST", self._ws(f"projects/{project_id}/work-items/"), json=payload, token=token)
        self._wrote("issue_created", project_id, (body or {}).get("id") if isinstance(body, dict) else None)
        return body

    async def update_issue(
        self, project_id: str, issue_id: str, payload: dict, *, token: str | None = None, max_wait: float = 2.0,
        record: bool = True,
    ) -> dict:
        """`record=False` keeps the write out of the on_write hook (the GitHub
        integration marks its own writes; see github.py)."""
        body = await self.request(
            "PATCH", self._ws(f"projects/{project_id}/work-items/{issue_id}/"), json=payload, token=token,
            max_wait=max_wait,
        )
        if record:
            self._wrote("issue_updated", project_id, issue_id, list(payload))
        return body

    # ---- work item links (no webhook is sent for these in v1.5.1) ------
    def _links(self, project_id: str, issue_id: str, link_id: str | None = None) -> str:
        tail = f"{link_id}/" if link_id else ""
        return self._ws(f"projects/{project_id}/work-items/{issue_id}/links/{tail}")

    async def list_links(self, project_id: str, issue_id: str, *, max_wait: float = 2.0) -> list[dict]:
        return await self._paged(self._links(project_id, issue_id), max_wait=max_wait)

    async def create_link(self, project_id: str, issue_id: str, url: str, title: str, *, max_wait: float = 2.0) -> dict:
        """Plane refuses (400) a second link with the same URL on one work item."""
        return await self.request(
            "POST", self._links(project_id, issue_id), json={"url": url, "title": title}, max_wait=max_wait
        )

    async def update_link(
        self, project_id: str, issue_id: str, link_id: str, title: str, *, max_wait: float = 2.0
    ) -> dict:
        return await self.request(
            "PATCH", self._links(project_id, issue_id, link_id), json={"title": title}, max_wait=max_wait
        )

    async def delete_link(self, project_id: str, issue_id: str, link_id: str, *, max_wait: float = 2.0) -> None:
        await self.request("DELETE", self._links(project_id, issue_id, link_id), max_wait=max_wait)

    async def create_intake(self, project_id: str, issue: dict, *, token: str | None = None) -> dict:
        """Intake accepts only name, description_html and priority in v1.5.1."""
        body = await self.request(
            "POST", self._ws(f"projects/{project_id}/intake-issues/"), json={"issue": issue}, token=token
        )
        detail = body.get("issue_detail") if isinstance(body, dict) else None
        self._wrote("issue_created", project_id, (detail or {}).get("id") or (body or {}).get("issue"))
        return body

    async def search(self, query: str, *, limit: int = 20, token: str | None = None) -> list[dict]:
        """Workspace search by title / sequence number. Rows: id, name,
        sequence_id, project__identifier, project_id."""
        body = await self.request(
            "GET",
            self._ws("work-items/search/"),
            params={"search": query, "workspace_search": "true", "limit": limit},
            token=token,
        )
        return list(body.get("issues", [])) if isinstance(body, dict) else []

    # ---- comments ----------------------------------------------------
    def _comments(self, project_id: str, issue_id: str, comment_id: str | None = None) -> str:
        tail = f"{comment_id}/" if comment_id else ""
        return self._ws(f"projects/{project_id}/work-items/{issue_id}/comments/{tail}")

    async def list_comment_ids(self, project_id: str, issue_id: str, *, max_wait: float = 2.0) -> set[str]:
        rows = await self._paged(self._comments(project_id, issue_id), max_wait=max_wait)
        return {str(r["id"]) for r in rows}

    async def create_comment(
        self,
        project_id: str,
        issue_id: str,
        html: str,
        *,
        token: str | None = None,
        external_id: str | None = None,
        max_wait: float = 2.0,
    ) -> dict:
        payload: dict[str, Any] = {"comment_html": html}
        if external_id:
            payload.update(external_source="slack", external_id=external_id)
        body = await self.request(
            "POST", self._comments(project_id, issue_id), json=payload, token=token, max_wait=max_wait
        )
        self._wrote("comment_created", project_id, issue_id, (body or {}).get("id") if isinstance(body, dict) else None)
        return body

    async def update_comment(
        self, project_id: str, issue_id: str, comment_id: str, html: str, *, token: str | None = None,
        max_wait: float = 2.0,
    ) -> dict:
        body = await self.request(
            "PATCH",
            self._comments(project_id, issue_id, comment_id),
            json={"comment_html": html},
            token=token,
            max_wait=max_wait,
        )
        self._wrote("comment_updated", project_id, issue_id, comment_id)
        return body

    async def delete_comment(
        self, project_id: str, issue_id: str, comment_id: str, *, token: str | None = None, max_wait: float = 2.0
    ) -> None:
        await self.request(
            "DELETE", self._comments(project_id, issue_id, comment_id), token=token, max_wait=max_wait
        )


def parse_issue_url(url: str, *, plane_host: str, workspace_slug: str) -> tuple[str, str, str] | None:
    """Recognise work-item URLs on the Plane domain.

    Returns ("identifier", "BRG", "12") for /<slug>/browse/BRG-12/ or
    ("uuid", <project_id>, <issue_id>) for /<slug>/projects/<pid>/issues/<iid>.
    """
    try:
        parsed = urlparse(url)
    except ValueError:
        return None
    if parsed.netloc.lower() != plane_host.lower():
        return None
    parts = [p for p in parsed.path.split("/") if p]
    if len(parts) < 3 or parts[0] != workspace_slug:
        return None
    if parts[1] == "browse":
        m = IDENTIFIER_RE.match(parts[2])
        if m and "-" in parts[2]:
            return ("identifier", m.group(1).upper(), m.group(2))
        return None
    if len(parts) >= 5 and parts[1] == "projects" and parts[3] in ("issues", "work-items"):
        if re.fullmatch(_UUID, parts[2]) and re.fullmatch(_UUID, parts[4]):
            return ("uuid", parts[2].lower(), parts[4].lower())
    return None
