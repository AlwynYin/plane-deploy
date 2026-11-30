"""Plane client: rate-limit handling, caching, URL parsing, normalisation."""
import pytest

from bridge.plane_client import (
    PlaneClient,
    PlaneConflict,
    PlaneForbidden,
    PlaneNotFound,
    PlaneRateLimited,
    TTLCache,
    parse_issue_url,
    user_name,
)

from .fake_plane import SLUG, FakePlane


def make(plane: FakePlane, sleeps: list, **kw) -> PlaneClient:
    async def sleep(seconds):
        sleeps.append(seconds)

    return PlaneClient(api_url="http://plane.test", base_url="https://plane.example.com", workspace_slug=SLUG,
                       api_key="bot-key", http=plane.client(), sleep=sleep, **kw)


async def test_429_is_retried_after_retry_after_when_budget_allows():
    plane, sleeps = FakePlane(), []
    client = make(plane, sleeps)
    plane.rate_limited, plane.retry_after = 1, "7"
    me = await client.request("GET", "/users/me/", max_wait=30)
    assert me["email"] == "bot@example.com"
    assert sleeps == [7.5] and len(plane.requests) == 2


async def test_429_is_not_waited_out_on_interactive_paths():
    plane, sleeps = FakePlane(), []
    client = make(plane, sleeps)
    plane.rate_limited, plane.retry_after = 5, "58"
    with pytest.raises(PlaneRateLimited) as exc:
        await client.request("GET", "/users/me/")  # default budget: 2 seconds
    assert exc.value.retry_after == 58 and sleeps == [] and len(plane.requests) == 1


async def test_429_retries_are_bounded():
    plane, sleeps = FakePlane(), []
    client = make(plane, sleeps, max_retries=2)
    plane.rate_limited, plane.retry_after = 10, "1"
    with pytest.raises(PlaneRateLimited):
        await client.request("GET", "/users/me/", max_wait=1000)
    assert len(plane.requests) == 3 and len(sleeps) == 2  # first try + 2 retries, then give up
    plane.rate_limited, plane.retry_after = 10, "40"
    plane.requests.clear(); sleeps.clear()
    with pytest.raises(PlaneRateLimited):
        await client.request("GET", "/users/me/", max_wait=60)
    assert len(plane.requests) == 2 and sleeps == [40.5]  # a second 40 s wait would exceed the 60 s budget


async def test_lookups_are_cached_and_cache_can_be_invalidated():
    plane, sleeps = FakePlane(), []
    client = make(plane, sleeps)
    pid = plane.project_id
    for _ in range(3):
        await client.projects(); await client.states(pid); await client.labels(pid)
        await client.project_members(pid); await client.workspace_members()
    assert len(plane.requests) == 5
    assert (await client.project(pid))["identifier"] == "BRG" and await client.project("nope") is None
    assert (await client.project_by_identifier("brg"))["id"] == pid
    client.cache.invalidate("projects")
    await client.projects(); await client.states(pid)
    assert len(plane.requests) == 6


def test_ttl_cache_expires():
    now = [0.0]
    cache = TTLCache(10, clock=lambda: now[0])
    cache.set("a", 1); cache.set("b", 2, ttl=100)
    assert cache.get("a") == 1
    now[0] = 11
    assert cache.get("a") is None and cache.get("b") == 2
    cache.invalidate("")
    assert cache.get("b") is None


async def test_inactive_and_bot_members_are_filtered():
    plane, sleeps = FakePlane(), []
    plane.users["gone"] = {**plane.users["bob"], "id": "gone-id", "email": "gone@example.com", "is_active": False}
    plane.users["plane-bot"] = {**plane.users["bob"], "id": "pb", "email": "bot_user@plane.so", "is_bot": True}
    plane.project_member_keys |= {"gone", "plane-bot"}
    client = make(plane, sleeps)
    assert "gone-id" not in {m["id"] for m in await client.workspace_members()}
    assert {m["id"] for m in await client.project_members(plane.project_id)}.isdisjoint({"gone-id", "pb"})


async def test_errors_map_to_typed_exceptions_and_issue_view_is_normalised():
    plane, sleeps = FakePlane(), []
    client = make(plane, sleeps)
    with pytest.raises(PlaneForbidden):
        await client.me(token="wrong")
    with pytest.raises(PlaneNotFound):
        await client.get_issue_by_identifier("BRG", 99)
    issue = plane.add_issue("Hello", priority="high", assignees=[plane.uid("alice")], labels=[plane.labels[0]["id"]])
    view = await client.get_issue(plane.project_id, issue["id"])
    assert (view.identifier, view.name, view.state_name, view.state_group, view.priority) == ("BRG-1", "Hello", "Todo", "unstarted", "high")
    assert view.url == "https://plane.example.com/acme/browse/BRG-1/"
    assert view.assignee_ids == [plane.uid("alice")] and view.label_ids == [plane.labels[0]["id"]]
    unexpanded = await client.view_from(issue)  # state given as a bare id
    assert unexpanded.state_name == "Todo"
    first = await client.create_comment(plane.project_id, issue["id"], "<p>x</p>", external_id="C1:1.2")
    assert first["external_source"] == "slack"
    with pytest.raises(PlaneConflict) as exc:
        await client.create_comment(plane.project_id, issue["id"], "<p>x</p>", external_id="C1:1.2")
    assert exc.value.existing_id == first["id"]
    assert await client.list_comment_ids(plane.project_id, issue["id"]) == {first["id"]}


def test_parse_issue_url():
    kw = dict(plane_host="plane.example.com", workspace_slug="acme")
    pid, iid = "d3d62666-08d7-4378-bebe-ac866fe9785c", "1133a06e-31c4-4cc2-ac1e-e6d4e190dde3"
    assert parse_issue_url("https://plane.example.com/acme/browse/BRG-12/", **kw) == ("identifier", "BRG", "12")
    assert parse_issue_url("https://plane.example.com/acme/browse/brg-12?x=1#c", **kw) == ("identifier", "BRG", "12")
    assert parse_issue_url(f"https://plane.example.com/acme/projects/{pid}/issues/{iid}", **kw) == ("uuid", pid, iid)
    assert parse_issue_url(f"https://PLANE.example.com/acme/projects/{pid}/work-items/{iid}/", **kw) == ("uuid", pid, iid)
    for bad in (
        "https://plane.example.com/other/browse/BRG-12/",  # another workspace
        "https://evil.example.com/acme/browse/BRG-12/",  # another host
        "https://plane.example.com.evil.com/acme/browse/BRG-12/",
        "https://plane.example.com/acme/browse/BRG/",
        "https://plane.example.com/acme/projects/x/issues/y",
        f"https://plane.example.com/acme/projects/{pid}/cycles/{iid}",
        "https://plane.example.com/acme/settings/",
        "not a url",
    ):
        assert parse_issue_url(bad, **kw) is None, bad


def test_user_name_fallbacks():
    assert user_name({"first_name": "A", "last_name": "B", "display_name": "ab"}) == "A B"
    assert user_name({"first_name": "", "last_name": "", "display_name": "ab"}) == "ab"
    assert user_name({"email": "a@b.c"}) == "a@b.c" and user_name(None) == "Someone"
