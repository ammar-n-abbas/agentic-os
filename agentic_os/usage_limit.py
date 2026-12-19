"""Claude usage limits: recognise the message and work out when the limit resets.

Claude reports e.g. "You've hit your 5-hour limit · resets 1:40am (UTC)". A run that
hits it isn't failed: agentd pauses it (and the queue) until the reset time.
"""

from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

BACKOFF_MINUTES = (30, 60, 120)  # when the reset time can't be read: grows per attempt
RETRY_SECONDS = BACKOFF_MINUTES[0] * 60
RESUME_MARGIN = 120  # seconds after the reset before trying again

_LIMIT = re.compile(
    r"(you['’]?ve\s+(hit|reached)\s+(your|the)\b[^.\n]{0,60}\blimit"
    r"|usage\s+limit"
    r"|(5-hour|five-hour|weekly|session|daily|monthly)\s+limit"
    r"|out\s+of\s+(extra\s+)?usage)", re.I)
_MONTHS = ["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"]
_RESET = re.compile(
    r"resets?\s*(?:on\s+|at\s+)?"
    r"(?:(?P<mon>[A-Za-z]{3,9})\.?\s+(?P<day>\d{1,2})(?:st|nd|rd|th)?,?\s*(?:at\s+|·\s*)?)?"
    r"(?P<h>\d{1,2})(?::(?P<m>\d{2}))?\s*(?P<ap>[ap]\.?m\.?)?"
    r"(?:\s*\((?P<tz>[^)]+)\))?", re.I)


class UsageLimit(RuntimeError):
    """Raised (as a RunHalted by the backends) when Claude reports a usage limit."""


def is_usage_limit(text: str | None) -> bool:
    return bool(text) and bool(_LIMIT.search(str(text)))


def parse_reset(text: str, now: datetime) -> datetime | None:
    """The next moment (aware datetime) the message says the limit resets, or None.
    `now` must be aware. A time that already passed today means tomorrow."""
    m = _RESET.search(text or "")
    if not m:
        return None
    try:
        tz = ZoneInfo((m["tz"] or "UTC").strip())
    except Exception:  # noqa: BLE001 - unknown zone name
        tz = timezone.utc if not m["tz"] else None
    if tz is None:
        return None
    hour, minute, ap = int(m["h"]), int(m["m"] or 0), (m["ap"] or "").lower().replace(".", "")
    if ap:
        if not 1 <= hour <= 12:
            return None
        hour = hour % 12 + (12 if ap == "pm" else 0)
    elif not m["m"] and not m["mon"]:
        return None  # a bare number isn't a time
    if hour > 23 or minute > 59:
        return None
    local = now.astimezone(tz)
    if m["mon"]:
        mon = m["mon"][:3].lower()
        if mon not in _MONTHS:
            return None
        try:
            at = local.replace(month=_MONTHS.index(mon) + 1, day=int(m["day"]), hour=hour,
                               minute=minute, second=0, microsecond=0)
            if at <= local:
                at = at.replace(year=at.year + 1)
        except ValueError:
            return None
        return at.astimezone(timezone.utc)
    at = local.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if at <= local:
        at = (at.replace(tzinfo=None) + timedelta(days=1)).replace(tzinfo=tz)
    return at.astimezone(timezone.utc)


def iso(ts: float | None) -> str | None:
    if ts is None:
        return None
    return datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def resume_time(text: str, now: float, attempt: int = 0) -> tuple[float, bool]:
    """(epoch seconds to resume at, whether the reset time was read from the text).
    `attempt` = earlier resumes of this goal; an unreadable time backs off 30, 60, 120 min."""
    at = parse_reset(text, datetime.fromtimestamp(now, timezone.utc))
    if at is None:
        return now + BACKOFF_MINUTES[min(max(attempt, 0), len(BACKOFF_MINUTES) - 1)] * 60, False
    return at.timestamp() + RESUME_MARGIN, True
