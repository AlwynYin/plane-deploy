"""Environment configuration. Fails fast, naming every missing variable."""
from __future__ import annotations

import os
import re
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlparse

from cryptography.fernet import Fernet

REQUIRED = (
    "PLANE_BASE_URL",
    "PLANE_WORKSPACE_SLUG",
    "PLANE_API_KEY",
    "PLANE_WEBHOOK_SECRET",
    "SLACK_BOT_TOKEN",
    "SLACK_SIGNING_SECRET",
    "ENCRYPTION_KEY",
    "DATA_DIR",
)


_SLACK_USER_ID = re.compile(r"^[UW][A-Z0-9]{2,}$")
_EMAIL = re.compile(r"^[^@\s,=]+@[^@\s,=]+\.[^@\s,=]+$")
_FEED_TOKEN = re.compile(r"^[A-Za-z0-9_\-.~]+$")
_GITHUB_REPO = re.compile(r"^[A-Za-z0-9_.\-]+/[A-Za-z0-9_.\-]+$")
STATE_RULE_OFF = "-"  # GITHUB_STATE_* value that turns a rule off
_CHANNEL_ID = re.compile(r"^[CG][A-Z0-9]{2,}$")
_UUID = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
_ASCII_INT = re.compile(r"^[0-9]{1,9}$")
_EMOJI = re.compile(r"^[a-z0-9_+\-']+$")
STATE_GROUPS = ("backlog", "unstarted", "started", "completed", "cancelled", "triage")


class ConfigError(RuntimeError):
    pass


@dataclass(frozen=True)
class Settings:
    plane_base_url: str  # public URL users click
    plane_api_url: str  # where the bridge reaches Plane (may be private)
    plane_workspace_slug: str
    plane_api_key: str
    plane_webhook_secret: str
    slack_bot_token: str
    slack_signing_secret: str
    encryption_key: str
    data_dir: Path
    port: int = 8080
    # Optional knobs.
    slack_api_url: str | None = None  # override Slack Web API base (tests only)
    cache_ttl: float = 300.0  # project/state/label/member lookups
    reconcile_interval: float = 300.0  # deleted-comment sweep; 0 disables
    log_level: str = "INFO"
    # (Slack user id, Plane member email) pairs applied as manual mappings at start-up.
    bootstrap_user_map: tuple[tuple[str, str], ...] = ()
    # How often approved access requests are checked for the person's arrival in Plane; 0 = only on demand.
    access_poll_seconds: float = 60.0
    # Bearer token for GET /pockymoe/feed (the Pockymoe plugin's event feed). None = feed off.
    pockymoe_feed_token: str | None = None
    # GitHub pull-request integration (POST /github/webhook). None = off.
    github_webhook_secret: str | None = None
    github_repos: tuple[str, ...] = ()  # lower-case owner/name; empty = any repository
    # Merge rule override: ((lower-case owner/name or "*", (glob, ...)), ...). Empty = every
    # repository's default branch (repository.default_branch of each webhook).
    github_done_branches: tuple[tuple[str, tuple[str, ...]], ...] = ()
    # Target state names per rule; "" = built-in default, "-" = rule off.
    github_state_draft: str = "In Progress"
    github_state_ready: str = "In Review"
    github_state_merged: str = ""  # "" = the project's default completed state
    # Slack bug triage (triage.py). Channels from TRIAGE_CHANNELS; admins can add more on Home.
    triage_channels: tuple[str, ...] = ()
    triage_seen_emoji: str = "eyes"
    triage_recorded_emoji: str = "memo"
    triage_link_check_seconds: float = 600.0  # fallback link-back sweep; 0 = webhooks only
    # Who may create (or set the external id of) a work item that answers a report, besides
    # the bridge's own Plane bot: lower-case Plane member ids or emails.
    triage_link_creators: tuple[str, ...] = ()
    triage_reporter_limit: int = 5  # reports per Slack user per hour; 0 = no limit
    triage_channel_limit: int = 30  # reports per channel per hour; 0 = no limit
    triage_allow_external: bool = False  # reports from users of other Slack teams (Slack Connect)
    triage_followups: bool = False  # @Plane replies in a report's thread become follow-up events
    # Stale reminders (schedule.py): off unless STALE_REMINDERS=on.
    stale_reminders: bool = False
    stale_reminder_days: int = 7
    stale_reminder_cron: str = "0 10 * * 1-5"
    stale_reminder_tz: str = "America/Toronto"
    stale_reminder_state_groups: tuple[str, ...] = ("unstarted", "started")
    # Work item queries (query_index.py, query.py, mcp_server.py): off unless QUERY_MCP=on.
    query_mcp: bool = False
    query_reconcile_seconds: float = 60.0  # deletion sweep (fields=id) round
    query_reconcile_max_requests: int = 10  # Plane requests per reconcile round
    query_refresh_seconds: float = 1800.0  # names, modules, new projects' full sync
    query_budget_per_minute: int = 20  # bot-key Plane requests the index may make per minute
    query_rate_per_minute: int = 30  # tool calls (MCP or /plane list) per person per minute
    query_comments_per_minute: int = 5  # live comment reads (plane_show) per person per minute
    query_comments_total_per_minute: int = 20  # live comment reads of everyone together

    @property
    def github_enabled(self) -> bool:
        return bool(self.github_webhook_secret)

    @property
    def plane_host(self) -> str:
        return urlparse(self.plane_base_url).netloc.lower()

    @property
    def db_path(self) -> Path:
        return self.data_dir / "bridge.db"


def load_settings(env: dict[str, str] | None = None) -> Settings:
    env = dict(os.environ if env is None else env)
    missing = [name for name in REQUIRED if not env.get(name, "").strip()]
    if missing:
        raise ConfigError("Missing required environment variable(s): " + ", ".join(missing))

    problems: list[str] = []
    base = env["PLANE_BASE_URL"].strip().rstrip("/")
    api = (env.get("PLANE_API_URL") or "").strip().rstrip("/") or base
    for name, value in (("PLANE_BASE_URL", base), ("PLANE_API_URL", api)):
        parsed = urlparse(value)
        if parsed.scheme not in ("http", "https") or not parsed.netloc:
            problems.append(f"{name} must be an http(s) URL")
    try:
        Fernet(env["ENCRYPTION_KEY"].strip().encode())
    except Exception:
        problems.append(
            "ENCRYPTION_KEY is not a valid Fernet key (generate one with: "
            'python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())")'
        )

    def switch(name: str) -> bool:
        raw = (env.get(name) or "").strip().lower()
        if raw not in ("", "on", "off", "true", "false", "1", "0", "yes", "no"):
            problems.append(f"{name} must be on or off")
        return raw in ("on", "true", "1", "yes")

    def count(name: str, default: int, minimum: int = 0) -> int:
        """A whole number written in ASCII digits."""
        raw = (env.get(name) or "").strip()
        if not raw:
            return default
        if not _ASCII_INT.match(raw) or int(raw) < minimum:
            problems.append(f"{name} must be a whole number of at least {minimum}")
            return default
        return int(raw)

    def number(name: str, default: float) -> float:
        raw = (env.get(name) or "").strip()
        if not raw:
            return default
        try:
            return float(raw)
        except ValueError:
            problems.append(f"{name} must be a number")
            return default

    bootstrap: list[tuple[str, str]] = []
    for entry in (env.get("BOOTSTRAP_USER_MAP") or "").split(","):
        entry = entry.strip()
        if not entry:
            continue
        slack_user_id, sep, email = (part.strip() for part in entry.partition("="))
        if not sep or not _SLACK_USER_ID.match(slack_user_id) or not _EMAIL.match(email):
            problems.append(f"BOOTSTRAP_USER_MAP entry {entry!r} is not SLACK_USER_ID=plane-email")
        elif any(slack_user_id == known for known, _ in bootstrap):
            problems.append(f"BOOTSTRAP_USER_MAP lists {slack_user_id} more than once")
        else:
            bootstrap.append((slack_user_id, email.lower()))

    port = int(number("PORT", 8080))
    cache_ttl = number("CACHE_TTL_SECONDS", 300.0)
    reconcile = number("RECONCILE_INTERVAL_SECONDS", 300.0)
    access_poll = number("ACCESS_POLL_SECONDS", 60.0)
    feed_token = (env.get("POCKYMOE_FEED_TOKEN") or "").strip() or None
    if feed_token is not None and (len(feed_token) < 32 or not _FEED_TOKEN.match(feed_token)):
        problems.append(
            "POCKYMOE_FEED_TOKEN must be at least 32 URL-safe characters (generate one with: "
            'python -c "import secrets; print(secrets.token_urlsafe(32))")'
        )
    github_secret = (env.get("GITHUB_WEBHOOK_SECRET") or "").strip() or None
    github_repos: list[str] = []
    for entry in (env.get("GITHUB_REPOS") or "").split(","):
        entry = entry.strip().lower()
        if not entry:
            continue
        if not _GITHUB_REPO.match(entry):
            problems.append(f"GITHUB_REPOS entry {entry!r} is not owner/name")
        elif entry not in github_repos:
            github_repos.append(entry)
    done_branches: list[tuple[str, tuple[str, ...]]] = []
    # Entries are separated by whitespace, patterns within an entry by ":". Neither
    # can occur in a git branch name or a GitHub repository name.
    for entry in (env.get("GITHUB_DONE_BRANCHES") or "").split():
        repo, sep, raw_patterns = entry.partition("=")
        repo = repo.strip().lower()
        patterns = tuple(p for p in raw_patterns.split(":"))
        if not sep or not (repo == "*" or _GITHUB_REPO.match(repo)) or not patterns or any(not p for p in patterns):
            problems.append(
                f"GITHUB_DONE_BRANCHES entry {entry!r} is not owner/repo=pattern[:pattern...] or *=pattern[:pattern...] "
                "(separate entries with spaces)"
            )
        elif any(repo == known for known, _ in done_branches):
            problems.append(f"GITHUB_DONE_BRANCHES lists {repo} more than once")
        else:
            done_branches.append((repo, patterns))

    def state_name(name: str, default: str) -> str:
        raw = env.get(name)
        return default if raw is None or not raw.strip() else raw.strip()

    triage_channels: list[str] = []
    for entry in (env.get("TRIAGE_CHANNELS") or "").split(","):
        entry = entry.strip()
        if not entry:
            continue
        if not _CHANNEL_ID.match(entry):
            problems.append(f"TRIAGE_CHANNELS entry {entry!r} is not a Slack channel id (C… or G…)")
        elif entry not in triage_channels:
            triage_channels.append(entry)

    def emoji(name: str, default: str) -> str:
        value = (env.get(name) or "").strip().strip(":").lower() or default
        if not _EMOJI.match(value):
            problems.append(f"{name} must be an emoji name such as {default} (no colons needed)")
            return default
        return value

    seen_emoji = emoji("TRIAGE_SEEN_EMOJI", "eyes")
    recorded_emoji = emoji("TRIAGE_RECORDED_EMOJI", "memo")
    link_check = number("TRIAGE_LINK_CHECK_SECONDS", 600.0)
    link_creators: list[str] = []
    for entry in (env.get("TRIAGE_LINK_CREATORS") or "").split(","):
        entry = entry.strip().lower()
        if not entry:
            continue
        if not (_UUID.match(entry) or _EMAIL.match(entry)):
            problems.append(f"TRIAGE_LINK_CREATORS entry {entry!r} is not a Plane member id or email")
        elif entry not in link_creators:
            link_creators.append(entry)
    reporter_limit = count("TRIAGE_REPORTER_LIMIT", 5)
    channel_limit = count("TRIAGE_CHANNEL_LIMIT", 30)
    allow_external = switch("TRIAGE_ALLOW_EXTERNAL")
    followups = switch("TRIAGE_FOLLOWUPS")

    stale_on = switch("STALE_REMINDERS")
    stale_days = count("STALE_REMINDER_DAYS", 7, minimum=1)
    stale_cron = (env.get("STALE_REMINDER_CRON") or "").strip() or "0 10 * * 1-5"
    stale_tz = (env.get("STALE_REMINDER_TZ") or "").strip() or "America/Toronto"
    from .cron import CronError, parse_cron, zone  # local import: cron has no config dependency

    try:
        parse_cron(stale_cron)
    except CronError as exc:
        problems.append(f"STALE_REMINDER_CRON: {exc}")
    if zone(stale_tz) is None:
        problems.append(f"STALE_REMINDER_TZ {stale_tz!r} is not a known time zone (for example America/Toronto)")
    stale_groups: list[str] = []
    for entry in (env.get("STALE_REMINDER_STATE_GROUPS") or "unstarted,started").split(","):
        entry = entry.strip().lower()
        if not entry:
            continue
        if entry not in STATE_GROUPS:
            problems.append(f"STALE_REMINDER_STATE_GROUPS entry {entry!r} is not one of {', '.join(STATE_GROUPS)}")
        elif entry not in stale_groups:
            stale_groups.append(entry)

    query_on = switch("QUERY_MCP")
    query_reconcile = number("QUERY_RECONCILE_SECONDS", 60.0)
    if query_reconcile < 10:
        problems.append("QUERY_RECONCILE_SECONDS must be at least 10")
    query_reconcile_max = count("QUERY_RECONCILE_MAX_REQUESTS", 10, minimum=1)
    query_refresh = number("QUERY_REFRESH_SECONDS", 1800.0)
    if query_refresh < 60:
        problems.append("QUERY_REFRESH_SECONDS must be at least 60")
    query_budget = count("QUERY_BUDGET_PER_MINUTE", 20, minimum=1)
    query_rate = count("QUERY_RATE_PER_MINUTE", 30, minimum=1)
    query_comments = count("QUERY_COMMENTS_PER_MINUTE", 5)
    query_comments_total = count("QUERY_COMMENTS_TOTAL_PER_MINUTE", 20)

    if problems:
        raise ConfigError("Invalid configuration: " + "; ".join(problems))

    return Settings(
        plane_base_url=base,
        plane_api_url=api,
        plane_workspace_slug=env["PLANE_WORKSPACE_SLUG"].strip(),
        plane_api_key=env["PLANE_API_KEY"].strip(),
        plane_webhook_secret=env["PLANE_WEBHOOK_SECRET"].strip(),
        slack_bot_token=env["SLACK_BOT_TOKEN"].strip(),
        slack_signing_secret=env["SLACK_SIGNING_SECRET"].strip(),
        encryption_key=env["ENCRYPTION_KEY"].strip(),
        data_dir=Path(env["DATA_DIR"].strip()),
        port=port,
        slack_api_url=(env.get("SLACK_API_URL") or "").strip() or None,
        cache_ttl=cache_ttl,
        reconcile_interval=reconcile,
        log_level=(env.get("LOG_LEVEL") or "INFO").strip().upper(),
        bootstrap_user_map=tuple(bootstrap),
        access_poll_seconds=access_poll,
        pockymoe_feed_token=feed_token,
        github_webhook_secret=github_secret,
        github_repos=tuple(github_repos),
        github_done_branches=tuple(done_branches),
        github_state_draft=state_name("GITHUB_STATE_DRAFT", "In Progress"),
        github_state_ready=state_name("GITHUB_STATE_READY", "In Review"),
        github_state_merged=state_name("GITHUB_STATE_MERGED", ""),
        triage_channels=tuple(triage_channels),
        triage_seen_emoji=seen_emoji,
        triage_recorded_emoji=recorded_emoji,
        triage_link_check_seconds=link_check,
        triage_link_creators=tuple(link_creators),
        triage_reporter_limit=reporter_limit,
        triage_channel_limit=channel_limit,
        triage_allow_external=allow_external,
        triage_followups=followups,
        stale_reminders=stale_on,
        stale_reminder_days=stale_days,
        stale_reminder_cron=stale_cron,
        stale_reminder_tz=stale_tz,
        stale_reminder_state_groups=tuple(stale_groups) or ("unstarted", "started"),
        query_mcp=query_on,
        query_reconcile_seconds=query_reconcile,
        query_reconcile_max_requests=query_reconcile_max,
        query_refresh_seconds=query_refresh,
        query_budget_per_minute=query_budget,
        query_rate_per_minute=query_rate,
        query_comments_per_minute=query_comments,
        query_comments_total_per_minute=query_comments_total,
    )
