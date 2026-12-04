"""A small five-field cron (minute hour day-of-month month day-of-week) evaluated
in an IANA time zone. Enough for the digest and stale-reminder schedules; no
dependency.

Fields accept `*`, numbers, ranges `a-b`, lists `a,b`, steps `*/n` and `a-b/n`,
and English names for months (JAN-DEC) and weekdays (SUN-SAT). Day of week 0
and 7 are both Sunday. As in Vixie cron, when both day of month and day of week
are restricted (neither field starts with `*`), a day matches if either does.
Numbers are ASCII digits only.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

_MONTHS = {n: i for i, n in enumerate("JAN FEB MAR APR MAY JUN JUL AUG SEP OCT NOV DEC".split(), start=1)}
_DIGITS = re.compile(r"[0-9]{1,4}")
_DAYS = {n: i for i, n in enumerate("SUN MON TUE WED THU FRI SAT".split())}


class CronError(ValueError):
    pass


@dataclass(frozen=True)
class Cron:
    expr: str
    minutes: frozenset[int]
    hours: frozenset[int]
    days: frozenset[int]
    months: frozenset[int]
    weekdays: frozenset[int]  # 0 = Sunday
    days_any: bool
    weekdays_any: bool

    def matches(self, local: datetime) -> bool:
        if local.minute not in self.minutes or local.hour not in self.hours or local.month not in self.months:
            return False
        dom = local.day in self.days
        dow = (local.isoweekday() % 7) in self.weekdays
        if self.days_any or self.weekdays_any:
            return dom and dow
        return dom or dow


def _value(token: str, names: dict[str, int], what: str) -> int:
    token = token.strip().upper()
    if token in names:
        return names[token]
    if not _DIGITS.fullmatch(token):
        raise CronError(f"{what}: {token!r} is not a number")
    return int(token)


def _field(text: str, low: int, high: int, what: str, names: dict[str, int] | None = None) -> tuple[frozenset[int], bool]:
    names = names or {}
    out: set[int] = set()
    for part in text.split(","):
        if not part:
            raise CronError(f"{what}: empty list entry")
        base, _, step_text = part.partition("/")
        step = 1
        if step_text:
            if not _DIGITS.fullmatch(step_text) or int(step_text) < 1:
                raise CronError(f"{what}: step {step_text!r} must be a positive number")
            step = int(step_text)
        if base == "*":
            start, end = low, high
        elif "-" in base:
            a, b = base.split("-", 1)
            start, end = _value(a, names, what), _value(b, names, what)
        else:
            start = _value(base, names, what)
            end = high if step_text else start
        if not (low <= start <= high and low <= end <= high) or start > end:
            raise CronError(f"{what}: {part!r} is outside {low}-{high}")
        out.update(range(start, end + 1, step))
    return frozenset(out), text.startswith("*")  # Vixie: "*" or "*/n" leaves the field unrestricted


def parse_cron(expr: str) -> Cron:
    parts = (expr or "").split()
    if len(parts) != 5:
        raise CronError("a schedule has five fields: minute hour day-of-month month day-of-week")
    minutes, _ = _field(parts[0], 0, 59, "minute")
    hours, _ = _field(parts[1], 0, 23, "hour")
    days, days_any = _field(parts[2], 1, 31, "day of month")
    months, _ = _field(parts[3], 1, 12, "month", _MONTHS)
    weekdays, weekdays_any = _field(parts[4], 0, 7, "day of week", _DAYS)
    weekdays = frozenset(0 if d == 7 else d for d in weekdays)
    return Cron(" ".join(parts), minutes, hours, days, months, weekdays, days_any, weekdays_any)


def zone(name: str) -> ZoneInfo | None:
    try:
        return ZoneInfo((name or "").strip())
    except (ZoneInfoNotFoundError, ValueError):
        return None


def latest_due(cron: Cron, tz: ZoneInfo, now: datetime, after: datetime, *, grace: timedelta) -> datetime | None:
    """The newest scheduled minute in (after, now], looking back at most `grace`.
    None when nothing was due. Times are aware datetimes; the schedule is read
    in `tz`, so it follows daylight saving time. When clocks fall back, a local
    minute that happens twice runs once: a minute whose local wall-clock time
    equals `after`'s is not due again."""
    now = now.astimezone(timezone.utc).replace(second=0, microsecond=0)
    floor = max(after.astimezone(timezone.utc), now - grace)
    last_wall = after.astimezone(tz).replace(second=0, microsecond=0, tzinfo=None)
    t = now
    while t > floor:
        local = t.astimezone(tz)
        if cron.matches(local) and local.replace(tzinfo=None) != last_wall:
            return t
        t -= timedelta(minutes=1)
    return None

