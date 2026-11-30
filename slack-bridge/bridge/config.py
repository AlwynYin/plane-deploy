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
    )
