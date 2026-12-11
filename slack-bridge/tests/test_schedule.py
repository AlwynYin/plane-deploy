"""Nightly digests and stale reminders (both off by default), and the cron they run on."""
from __future__ import annotations

import dataclasses
import json
import re
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import httpx
import pytest
import pytest_asyncio

from bridge import cron
from bridge.config import ConfigError, load_settings
from bridge.main import create_app
from bridge.storage import DigestSettings

from . import slack_sim
from .conftest import Harness
from .fake_plane import iso

TORONTO = ZoneInfo("America/Toronto")
CH = "C0DIGEST"


def toronto(*args) -> datetime:
    return datetime(*args, tzinfo=TORONTO)


def tomorrow(hour: int, minute: int = 0, second: int = 0, *, days: int = 1) -> datetime:
    """Local Toronto time on a day after today (ages are counted from the real time)."""
    day = datetime.now(TORONTO) + timedelta(days=days)
    return datetime(day.year, day.month, day.day, hour, minute, second, tzinfo=TORONTO)


# ---- cron ------------------------------------------------------------------------------------

def test_cron_fields_and_errors():
    c = cron.parse_cron("*/15 9-17 * * MON-FRI")
    assert c.matches(datetime(2030, 1, 7, 9, 45)) and not c.matches(datetime(2030, 1, 6, 9, 45))  # Mon yes, Sun no
    assert not c.matches(datetime(2030, 1, 7, 9, 50))
    either = cron.parse_cron("0 0 1 * 0")  # 1st of the month OR a Sunday, as in Vixie cron
    assert either.matches(datetime(2030, 1, 1, 0, 0)) and either.matches(datetime(2030, 1, 6, 0, 0))
    assert not either.matches(datetime(2030, 1, 7, 0, 0))
    assert cron.parse_cron("0 0 * * 7").matches(datetime(2030, 1, 6))  # 7 is Sunday too
    for bad in ("", "* * * *", "60 * * * *", "* 24 * * *", "5-1 * * * *", "*/0 * * * *", "a * * * *"):
        with pytest.raises(cron.CronError):
            cron.parse_cron(bad)
    assert cron.zone("America/Toronto") is not None and cron.zone("Mars/Base") is None


def test_latest_due_follows_the_time_zone_and_daylight_saving():
    c = cron.parse_cron("0 22 * * *")
    winter = toronto(2030, 1, 10, 22, 0)
    assert winter.astimezone(timezone.utc).hour == 3  # EST, UTC-5
    summer = toronto(2030, 7, 10, 22, 0)
    assert summer.astimezone(timezone.utc).hour == 2  # EDT, UTC-4
    grace = timedelta(hours=2)
    for moment in (winter, summer):
        assert cron.latest_due(c, TORONTO, moment + timedelta(minutes=5), moment - timedelta(hours=1), grace=grace) == moment
        assert cron.latest_due(c, TORONTO, moment - timedelta(minutes=1), moment - timedelta(hours=1), grace=grace) is None
        assert cron.latest_due(c, TORONTO, moment + timedelta(minutes=5), moment, grace=grace) is None  # already sent
        assert cron.latest_due(c, TORONTO, moment + timedelta(hours=3), moment - timedelta(days=1), grace=grace) is None


def test_stale_settings(settings):
    base = {k: str(v) for k, v in {
        "PLANE_BASE_URL": settings.plane_base_url, "PLANE_WORKSPACE_SLUG": "acme", "PLANE_API_KEY": "k",
        "PLANE_WEBHOOK_SECRET": "s", "SLACK_BOT_TOKEN": "x", "SLACK_SIGNING_SECRET": "y",
        "ENCRYPTION_KEY": settings.encryption_key, "DATA_DIR": settings.data_dir}.items()}
    s = load_settings(base)
    assert (s.stale_reminders, s.stale_reminder_days, s.stale_reminder_cron, s.stale_reminder_tz) == (
        False, 7, "0 10 * * 1-5", "America/Toronto")
    assert s.triage_channels == () and (s.triage_seen_emoji, s.triage_recorded_emoji) == ("eyes", "memo")
    s = load_settings({**base, "STALE_REMINDERS": "on", "STALE_REMINDER_DAYS": "3", "TRIAGE_CHANNELS": "C0A, C0B,C0A",
                       "TRIAGE_SEEN_EMOJI": ":mag:"})
    assert (s.stale_reminders, s.stale_reminder_days, s.triage_channels, s.triage_seen_emoji) == (
        True, 3, ("C0A", "C0B"), "mag")
    for bad in ({"STALE_REMINDER_CRON": "0 25 * * *"}, {"STALE_REMINDER_TZ": "Nowhere"}, {"STALE_REMINDERS": "maybe"},
                {"TRIAGE_CHANNELS": "general"}, {"TRIAGE_RECORDED_EMOJI": "no spaces"},
                {"STALE_REMINDER_STATE_GROUPS": "done"}):
        with pytest.raises(ConfigError):
            load_settings({**base, **bad})


# ---- digest ------------------------------------------------------------------------------------

@pytest_asyncio.fixture
async def s(settings, slack, plane):
    async for harness in _harness(settings, slack, plane):
        yield harness


async def _harness(settings, slack, plane):
    app = create_app(settings, slack_client=slack, plane_http=plane.client())
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://bridge.test") as http:
            harness = Harness(app, http, slack, plane, settings)
            harness.scheduler = app.state.scheduler
            yield harness
    assert slack.violations == []


def items(h) -> dict:
    p = h.plane
    old = datetime.now(timezone.utc) - timedelta(days=12)
    return {
        "todo": p.add_issue("Fix login", assignees=[p.uid("alice")], priority="high", created_at=iso(old.timestamp())),
        "doing": p.add_issue("Speed up export", state=p.state("In Progress")["id"], assignees=[p.uid("bob")]),
        "done": p.add_issue("Shipped thing", state=p.state("Done")["id"]),
    }


def posts(h, channel=CH) -> list[dict]:
    return [c for c in h.slack.of("chat.postMessage") if c["channel"] == channel]


async def test_everything_is_off_by_default(s):
    items(s)
    s.store.save_project_channel(s.plane.project_id, CH, {"on_created": True})
    for hour in range(24):
        await s.scheduler.tick(toronto(2030, 1, 10, hour, 0) + timedelta(minutes=1))
    assert s.slack.of("chat.postMessage") == [] and s.store.enabled_digests() == []
    assert not s.settings.stale_reminders


async def test_digest_runs_at_its_time_in_its_zone_once(s):
    items(s)
    mapping_id = s.store.save_project_channel(s.plane.project_id, CH, {"on_created": True})
    s.store.save_digest(DigestSettings(mapping_id=mapping_id, enabled=True), updated_by="U0ADMIN")
    await s.scheduler.tick(tomorrow(21, 59))
    assert posts(s) == []
    await s.scheduler.tick(tomorrow(22, 0, 30))
    await s.scheduler.tick(tomorrow(22, 1))
    [post] = posts(s)
    await s.scheduler.tick(tomorrow(22, 0, days=2))
    assert len(posts(s)) == 2

    body = json.dumps(post["blocks"], ensure_ascii=False)
    assert "BRG · Bridge Demo" in post["text"] and "2 unfinished work items" in post["text"]
    assert "Speed up export" in body and "Fix login" in body and "Shipped thing" not in body
    assert "In Progress" in body and "Todo" in body and "Alice Able" in body and "Bob Baker" in body
    assert "https://plane.example.com/acme/browse/BRG-1/" in body
    # started items first, then by priority and age; ages in days
    assert body.index("Speed up export") < body.index("Fix login")
    # ages in whole days (the digest runs tomorrow, so up to a day more than now)
    assert re.search(r"Fix login · Todo · Alice Able · 1[23]d", body) and re.search(r"Bob Baker · (today|1d)", body)
    assert "<!channel>" not in post["text"]


async def test_digest_options(s):
    items(s)
    mapping_id = s.store.save_project_channel(s.plane.project_id, CH, {})
    s.store.save_digest(DigestSettings(mapping_id=mapping_id, enabled=True, cron="30 8 * * 1", tz="UTC",
                                       state_groups=("unstarted",), at_channel=True, max_items=1), updated_by=None)
    await s.scheduler.tick(datetime(2030, 1, 8, 8, 31, tzinfo=timezone.utc))  # a Tuesday
    assert posts(s) == []
    for i in range(3):
        s.plane.add_issue(f"More {i}")
    await s.scheduler.tick(datetime(2030, 1, 14, 8, 31, tzinfo=timezone.utc))  # Monday 08:30 UTC
    [post] = posts(s)
    body = json.dumps(post["blocks"], ensure_ascii=False)
    assert post["text"].startswith("<!channel> ") and "4 unfinished" in post["text"]
    assert "Fix login" in body and "Speed up export" not in body and "…and 3 more" in body
    s.store.delete_project_channel(mapping_id)
    assert s.store.enabled_digests() == []


async def test_digest_is_set_on_the_mapping_modal(s):
    await s.interact(slack_sim.block_action("mapping_add", user_id="U0ADMIN"))
    await s.settle()
    view = s.slack.of("views.open")[-1]["view"]
    answers = {"project": s.plane.project_id, "channel": CH, "events": [], "digest": ["on", "at_channel"],
               "digest_cron": "0 25 * * *", "digest_tz": "Nowhere/Land"}
    bad = await s.interact(slack_sim.view_submission(slack_sim.filled_view(view, answers), user_id="U0ADMIN"))
    errors = bad.json()["errors"]
    assert set(errors) == {"digest_cron", "digest_tz"}
    answers.update(digest_cron="15 7 * * *", digest_tz="Europe/Paris", digest_max="5")
    ok = await s.interact(slack_sim.view_submission(slack_sim.filled_view(view, answers), user_id="U0ADMIN"))
    assert ok.text in ("", "{}")
    await s.settle()
    [m] = s.store.list_project_channels()
    d = s.store.get_digest(m.id)
    assert (d.enabled, d.cron, d.tz, d.state_groups, d.at_channel, d.max_items) == (
        True, "15 7 * * *", "Europe/Paris", ("backlog", "unstarted", "started"), True, 5)
    assert "Digest: `15 7 * * *` Europe/Paris, with @channel" in json.dumps(s.slack.of("views.publish")[-1]["view"])

    # a mapping saved without ticking the box keeps the digest off, with the defaults prefilled
    await s.interact(slack_sim.block_action("mapping_add", user_id="U0ADMIN"))
    await s.settle()
    view = s.slack.of("views.open")[-1]["view"]
    assert "0 22 * * *" in json.dumps(view) and "America/Toronto" in json.dumps(view)
    await s.interact(slack_sim.view_submission(
        slack_sim.filled_view(view, {"project": s.plane.project_id, "channel": "C0OTHER"}), user_id="U0ADMIN"))
    await s.settle()
    other = [m for m in s.store.list_project_channels() if m.channel == "C0OTHER"][0]
    assert not s.store.get_digest(other.id).enabled


# ---- stale reminders --------------------------------------------------------------------------

@pytest_asyncio.fixture
async def r(settings, slack, plane):
    on = dataclasses.replace(settings, stale_reminders=True, stale_reminder_cron="0 10 * * *")
    async for harness in _harness(on, slack, plane):
        yield harness


async def connect(h, *users: str, dm: bool = True) -> None:
    for user in users:
        await h.ctx.identity.resolve(user)
        h.store.set_dm_enabled(user, dm)


async def test_stale_reminders_threshold_weekly_cap_and_unmapped(r):
    p = r.plane
    p.add_member("carl", "Carl", "Nomap", "carl@example.com")  # no Slack user
    long_ago = iso((datetime.now(timezone.utc) - timedelta(days=10)).timestamp())
    stale = p.add_issue("Stale one", assignees=[p.uid("alice"), p.uid("carl"), p.uid("bob")], updated_at=long_ago)
    recent = iso((datetime.now(timezone.utc) + timedelta(days=20)).timestamp())  # stays under the threshold below
    p.add_issue("Fresh one", assignees=[p.uid("alice")], updated_at=recent)
    p.add_issue("Stale but done", state=p.state("Done")["id"], assignees=[p.uid("alice")], updated_at=long_ago)
    await connect(r, "U0ALICE")
    await connect(r, "U0BOB", dm=False)  # mapped, DMs off

    day = (datetime.now(TORONTO) + timedelta(days=1)).replace(hour=9, minute=0, second=0, microsecond=0)
    await r.scheduler.tick(day)  # first tick after turning on only starts the clock
    await r.scheduler.tick(day.replace(hour=10, minute=1))
    dms = r.slack.of("chat.postMessage")
    assert [d["channel"] for d in dms] == ["U0ALICE"]
    body = json.dumps(dms[0]["blocks"], ensure_ascii=False)
    assert "Stale one" in body and "Fresh one" not in body and "Stale but done" not in body
    assert "no changes for 7 days" in dms[0]["text"]

    # at most once per person and work item per 7 days (sent_at is recorded at the run's time)
    for offset in (1, 6):
        await r.scheduler.tick((day + timedelta(days=offset)).replace(hour=10, minute=1))
    assert len(r.slack.of("chat.postMessage")) == 1
    await r.scheduler.tick((day + timedelta(days=8)).replace(hour=10, minute=1))
    assert [d["channel"] for d in r.slack.of("chat.postMessage")] == ["U0ALICE", "U0ALICE"]
    assert r.store.reminded_since(p.uid("alice"), stale["id"], 0)
    assert not r.store.reminded_since(p.uid("carl"), stale["id"], 0)


async def test_stale_reminders_follow_their_schedule(r):
    long_ago = iso((datetime.now(timezone.utc) - timedelta(days=30)).timestamp())
    r.plane.add_issue("Old", assignees=[r.plane.uid("alice")], updated_at=long_ago)
    await connect(r, "U0ALICE")
    await r.scheduler.tick(toronto(2030, 1, 10, 8, 0))
    await r.scheduler.tick(toronto(2030, 1, 10, 9, 59))
    assert r.slack.of("chat.postMessage") == []
    await r.scheduler.tick(toronto(2030, 1, 10, 10, 0))
    assert len(r.slack.of("chat.postMessage")) == 1


def test_new_views_and_messages_pass_the_block_kit_lint():
    from bridge import blocks

    from . import blockkit

    projects = [{"id": f"{i:08d}-aaaa-bbbb-cccc-dddddddddddd", "identifier": f"P{i}", "name": "n" * 90} for i in range(150)]
    digest = DigestSettings(mapping_id=1, enabled=True, at_channel=True, state_groups=("started",))
    for view in (blocks.triage_channel_modal(turn_on=True), blocks.triage_channel_modal(turn_on=False),
                 blocks.mapping_modal(projects=projects), blocks.mapping_modal(projects=projects, digest=digest)):
        assert blockkit.view_problems(view) == []
    row = {"url": "https://plane.example.com/acme/browse/BRG-1/", "identifier": "BRG-1", "title": "t" * 300,
           "state": "s" * 100, "assignees": "a" * 300, "age_days": 400, "idle_days": 30}
    for count in (0, 1, 50):
        text, message = blocks.digest_message(project="P · n", items=[row] * count, total=count + 10, at_channel=True,
                                              plane_url="https://plane.example.com/acme/")
        assert blockkit.message_problems(message, text) == []
    for count in (1, 20):
        text, message = blocks.stale_message([row] * count, 7)
        assert blockkit.message_problems(message, text) == []


# ---- hardening ----------------------------------------------------------------------------

def test_cron_takes_ascii_digits_only_and_vixie_star_rule():
    for bad in ("٣ * * * *", "*/² * * * *", "0 ９ * * *"):
        with pytest.raises(cron.CronError):
            cron.parse_cron(bad)
    # "*/2" starts with "*": day of month counts as unrestricted, so both fields must match
    c = cron.parse_cron("0 0 */2 * 1")
    assert c.matches(datetime(2030, 1, 7))  # Monday the 7th
    assert not c.matches(datetime(2030, 1, 1))  # Tuesday the 1st: day matches, weekday does not
    assert not c.matches(datetime(2030, 1, 14))  # Monday the 14th: weekday matches, day does not


def test_a_local_time_repeated_when_clocks_fall_back_runs_once():
    c = cron.parse_cron("30 1 * * *")
    first = toronto(2030, 11, 3, 1, 30).astimezone(timezone.utc)  # 01:30 EDT (05:30 UTC)
    second = datetime(2030, 11, 3, 6, 30, tzinfo=timezone.utc)  # 01:30 again, now EST
    assert first.hour == 5 and second.astimezone(TORONTO).hour == 1
    grace = timedelta(hours=2)
    assert cron.latest_due(c, TORONTO, first + timedelta(minutes=1), first - timedelta(hours=1), grace=grace) == first
    assert cron.latest_due(c, TORONTO, second + timedelta(minutes=1), first, grace=grace) is None


def test_stale_reminder_numbers_are_ascii(settings):
    base = {k: str(v) for k, v in {
        "PLANE_BASE_URL": settings.plane_base_url, "PLANE_WORKSPACE_SLUG": "acme", "PLANE_API_KEY": "k",
        "PLANE_WEBHOOK_SECRET": "s", "SLACK_BOT_TOKEN": "x", "SLACK_SIGNING_SECRET": "y",
        "ENCRYPTION_KEY": settings.encryption_key, "DATA_DIR": settings.data_dir}.items()}
    for bad in ({"STALE_REMINDER_DAYS": "٣"}, {"STALE_REMINDER_DAYS": "0"}, {"STALE_REMINDER_CRON": "٣ 10 * * *"},
                {"TRIAGE_REPORTER_LIMIT": "-1"}, {"TRIAGE_ALLOW_EXTERNAL": "sure"}, {"TRIAGE_FOLLOWUPS": "maybe"},
                {"TRIAGE_LINK_CREATORS": "pockymoe"}):
        with pytest.raises(ConfigError):
            load_settings({**base, **bad})
    s = load_settings({**base, "TRIAGE_LINK_CREATORS": "Bot@Example.com, 0f0e0d0c-0b0a-4000-8000-000000000001",
                       "TRIAGE_REPORTER_LIMIT": "0", "TRIAGE_ALLOW_EXTERNAL": "on"})
    assert s.triage_link_creators == ("bot@example.com", "0f0e0d0c-0b0a-4000-8000-000000000001")
    assert (s.triage_reporter_limit, s.triage_channel_limit, s.triage_allow_external) == (0, 30, True)
    assert s.triage_followups is False and load_settings({**base, "TRIAGE_FOLLOWUPS": "on"}).triage_followups


async def test_digest_max_takes_ascii_digits_only(s):
    await s.interact(slack_sim.block_action("mapping_add", user_id="U0ADMIN"))
    await s.settle()
    view = s.slack.of("views.open")[-1]["view"]
    resp = await s.interact(slack_sim.view_submission(slack_sim.filled_view(
        view, {"project": s.plane.project_id, "channel": CH, "digest": ["on"], "digest_max": "٥"}), user_id="U0ADMIN"))
    assert set(resp.json()["errors"]) == {"digest_max"}


async def test_one_failing_digest_does_not_stop_the_others_and_runs_are_compare_and_set(s, monkeypatch):
    items(s)
    first = s.store.save_project_channel(s.plane.project_id, CH, {})
    second = s.store.save_project_channel(s.plane.project_id, "C0SECOND", {})
    for mapping_id in (first, second):
        s.store.save_digest(DigestSettings(mapping_id=mapping_id, enabled=True), updated_by=None)
    real = s.scheduler.send_digest

    async def send(mapping, digest, now):
        if mapping.id == first:
            raise RuntimeError("boom")
        return await real(mapping, digest, now)

    monkeypatch.setattr(s.scheduler, "send_digest", send)
    await s.scheduler.tick(tomorrow(22, 1))
    assert posts(s) == [] and len(posts(s, "C0SECOND")) == 1
    assert s.store.get_digest(first).last_run_at is not None  # recorded before sending: not retried

    # two runs that read the same state: only the first records, only it sends
    stale = s.store.get_digest(second)
    monkeypatch.setattr(s.scheduler, "send_digest", real)
    await s.scheduler._digest_tick(stale, tomorrow(22, 1, days=2))
    await s.scheduler._digest_tick(stale, tomorrow(22, 1, days=2))
    assert len(posts(s, "C0SECOND")) == 2
    assert s.store.swap_schedule_value("x", 1.0, previous=None) and not s.store.swap_schedule_value("x", 2.0, previous=None)
    assert s.store.swap_schedule_value("x", 2.0, previous=1.0) and not s.store.swap_schedule_value("x", 3.0, previous=1.0)


async def test_stale_reminders_skip_people_who_left_the_project(r):
    long_ago = iso((datetime.now(timezone.utc) - timedelta(days=30)).timestamp())
    r.plane.add_issue("Old", assignees=[r.plane.uid("alice"), r.plane.uid("bob")], updated_at=long_ago)
    await connect(r, "U0ALICE", "U0BOB")
    r.plane.project_member_keys.discard("bob")
    await r.scheduler.tick(toronto(2030, 1, 10, 9, 0))
    await r.scheduler.tick(toronto(2030, 1, 10, 10, 0))
    assert [d["channel"] for d in r.slack.of("chat.postMessage")] == ["U0ALICE"]


async def test_stale_reminders_spread_and_cap_their_plane_requests(r, monkeypatch):
    from bridge import schedule

    project = (await r.ctx.plane.projects())[0]
    monkeypatch.setattr(r.ctx.plane, "projects", lambda **kw: _async([project] * 3))
    pauses: list[float] = []

    async def sleep(seconds):
        pauses.append(seconds)

    r.scheduler.sleep = sleep
    await r.scheduler.send_stale_reminders(datetime.now(timezone.utc))
    assert pauses == [schedule.STALE_PROJECT_PAUSE] * 2
    monkeypatch.setattr(schedule, "STALE_MAX_PAGES", 1)
    r.plane.requests.clear()
    await r.scheduler.send_stale_reminders(datetime.now(timezone.utc))
    assert len(r.plane.calls("GET", r"/work-items/$")) == 1  # one page, then the budget is used up


async def _async(value):
    return value


async def test_paging_returns_each_work_item_once(s):
    for i in range(150):
        s.plane.add_issue(f"Item {i}")
    s.plane.page_overlap = 5  # the next page starts with 5 items already seen
    rows = await s.ctx.plane.list_issues(s.plane.project_id, max_pages=3)
    assert len(rows) == 150 and len({r["id"] for r in rows}) == 150
