"""Schedules: goals that run by themselves at a set time of day.

A schedule is a saved goal text plus a time (HH:MM), a time zone, the weekdays it runs
and a budget. agentd checks them every few seconds-to-a-minute and, when one is due,
queues a normal goal exactly as if the user had clicked Run. The goal goes through the
same budget, approval and sandbox paths (a LinkedIn post still waits for the user's
Publish click). Nothing here can raise a budget above MAX_BUDGET or skip an approval.

Exactly-once rule: every schedule remembers `last_slot`, the UTC timestamp of the last
slot (an occurrence of HH:MM on an allowed day) that was handled, whether it ran or
was skipped. A slot is due when it is newer than `last_slot`, has passed, and is at
on the same local day (so a daemon that was down at 09:00 still runs it once when it is
back at 09:30 or 17:00, but never on a later day). Earlier days are never backfilled:
stale slots are skipped, not queued late. Because last_slot is saved before the goal is queued, a restart can't run
the same slot twice.
"""

from __future__ import annotations

import json
import os
import threading
from time import time as _now
import uuid
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

MAX_SCHEDULES = 10
MAX_BUDGET = 20.0
DEFAULT_BUDGET = 2.0
MAX_NAME = 80
MAX_GOAL_CHARS = 8000
DAY_NAMES = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]  # 0 = Monday


@dataclass
class Schedule:
    id: str
    name: str
    goal: str
    time: str = "09:00"  # HH:MM, in `timezone`
    timezone: str = "UTC"  # IANA name
    days: list = field(default_factory=lambda: list(range(7)))  # 0 = Monday .. 6 = Sunday
    budget: float = DEFAULT_BUDGET
    enabled: bool = True
    last_run: float | None = None  # when a goal was last queued (epoch seconds)
    last_slot: float | None = None  # the last slot handled (queued or skipped)
    created: float = field(default_factory=_now)
    last_error: str | None = None  # why the last attempt to queue the goal failed, if it did


def local_timezone() -> str:
    """The machine's IANA time zone (TZ, /etc/timezone, /etc/localtime), else 'UTC'."""
    def ok(name: str) -> str | None:
        name = (name or "").strip().lstrip(":")
        if not name:
            return None
        try:
            ZoneInfo(name)
        except (ZoneInfoNotFoundError, ValueError, OSError):
            return None
        return name
    found = ok(os.environ.get("TZ", ""))
    if found:
        return found
    try:
        found = ok(Path("/etc/timezone").read_text())
        if found:
            return found
    except OSError:
        pass
    try:
        target = os.path.realpath("/etc/localtime")
        if "zoneinfo/" in target:
            found = ok(target.split("zoneinfo/", 1)[1])
            if found:
                return found
    except OSError:
        pass
    return "UTC"


def _tz(name: str) -> ZoneInfo:
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError, OSError) as e:
        raise ValueError(f"unknown time zone: {name!r} (use a name like Europe/Berlin)") from e


def parse_time(text: str) -> tuple[int, int]:
    try:
        hh, mm = str(text).strip().split(":")
        h, m = int(hh), int(mm)
    except ValueError as e:
        raise ValueError("time must look like 09:00") from e
    if not (0 <= h < 24 and 0 <= m < 60):
        raise ValueError("time must look like 09:00 (00:00 to 23:59)")
    return h, m


def _slot(s: Schedule, day) -> float:
    """The UTC timestamp of schedule `s` on local date `day` (DST-safe)."""
    h, m = parse_time(s.time)
    local = datetime(day.year, day.month, day.day, h, m, tzinfo=_tz(s.timezone))
    # In a spring-forward gap the wall time doesn't exist: astimezone moves it forward.
    return local.astimezone(timezone.utc).timestamp()


def slots_around(s: Schedule, now: float, back: int = 8, forward: int = 8) -> list[float]:
    """Slot timestamps (sorted) from `back` days ago to `forward` days ahead, on allowed days."""
    tz = _tz(s.timezone)
    today = datetime.fromtimestamp(now, tz).date()
    out = []
    for i in range(-back, forward + 1):
        d = today + timedelta(days=i)
        if d.weekday() in s.days:
            out.append(_slot(s, d))
    return sorted(out)


def latest_slot(s: Schedule, now: float) -> float | None:
    past = [t for t in slots_around(s, now) if t <= now]
    return past[-1] if past else None


def next_run(s: Schedule, now: float) -> float | None:
    """When this schedule next fires (None if disabled or no days)."""
    if not s.enabled or not s.days:
        return None
    later = [t for t in slots_around(s, now, back=0) if t > now]
    if s.last_slot is not None:
        later = [t for t in later if t > s.last_slot]
    return later[0] if later else None


def due_slot(s: Schedule, now: float) -> tuple[float | None, bool]:
    """(slot, runnable): the oldest unhandled slot that has passed, if any.

    runnable is False when that slot is on an earlier local day than now:
    the caller must mark it handled without running it."""
    if not s.enabled or not s.days:
        return None, False
    tz = _tz(s.timezone)
    t = latest_slot(s, now)  # older unhandled slots (daemon down for days) are stale anyway
    if t is None or (s.last_slot is not None and t <= s.last_slot):
        return None, False
    same_day = datetime.fromtimestamp(t, tz).date() == datetime.fromtimestamp(now, tz).date()
    return t, same_day


def clean(raw: dict, base: Schedule | None = None) -> dict:
    """Validate user input into Schedule fields (only those present in `raw`)."""
    out: dict = {}
    if "name" in raw:
        name = str(raw["name"]).strip()
        if not name:
            raise ValueError("a schedule needs a name")
        if len(name) > MAX_NAME:
            raise ValueError(f"the name is over {MAX_NAME} characters")
        out["name"] = name
    if "goal" in raw:
        goal = str(raw["goal"]).strip()
        if not goal:
            raise ValueError("a schedule needs a goal text")
        if len(goal) > MAX_GOAL_CHARS:
            raise ValueError(f"the goal text is over {MAX_GOAL_CHARS} characters")
        out["goal"] = goal
    if "time" in raw:
        h, m = parse_time(raw["time"])
        out["time"] = f"{h:02d}:{m:02d}"
    if "timezone" in raw:
        name = str(raw["timezone"] or "UTC").strip() or "UTC"
        _tz(name)
        out["timezone"] = name
    if "days" in raw:
        days = raw["days"]
        if not isinstance(days, list) or not days:
            raise ValueError("pick at least one weekday")
        try:
            nums = sorted({int(d) for d in days})
        except (TypeError, ValueError) as e:
            raise ValueError("days must be numbers 0 (Monday) to 6 (Sunday)") from e
        if any(d < 0 or d > 6 for d in nums):
            raise ValueError("days must be numbers 0 (Monday) to 6 (Sunday)")
        out["days"] = nums
    if "budget" in raw:
        try:
            b = float(raw["budget"])
        except (TypeError, ValueError) as e:
            raise ValueError("budget must be a number") from e
        if not (0.1 <= b <= MAX_BUDGET):
            raise ValueError(f"budget must be between $0.10 and ${MAX_BUDGET:g}")
        out["budget"] = round(b, 2)
    if "enabled" in raw:
        if not isinstance(raw["enabled"], bool):
            raise ValueError("enabled must be true or false")
        out["enabled"] = raw["enabled"]
    return out


class ScheduleStore:
    """schedules.json under the daemon's state dir, written atomically."""

    def __init__(self, path: Path):
        self.path = Path(path)
        self.lock = threading.RLock()
        self.items: dict[str, Schedule] = {}
        if self.path.exists():
            try:
                for raw in json.loads(self.path.read_text()):
                    known = {k: v for k, v in raw.items() if k in Schedule.__dataclass_fields__}
                    s = Schedule(**known)
                    self.items[s.id] = s
            except (ValueError, TypeError, KeyError):
                # A damaged file must not stop the daemon; keep it aside for the user.
                self.path.replace(self.path.with_suffix(".broken"))
                self.items = {}

    def save(self) -> None:
        with self.lock:
            tmp = self.path.with_suffix(".tmp")
            tmp.write_text(json.dumps([asdict(s) for s in self.items.values()], indent=1))
            os.replace(tmp, self.path)

    def all(self) -> list[Schedule]:
        with self.lock:
            return sorted(self.items.values(), key=lambda s: s.created)

    def add(self, raw: dict, now: float | None = None) -> Schedule:
        now = _now() if now is None else now
        with self.lock:
            if len(self.items) >= MAX_SCHEDULES:
                raise ValueError(f"at most {MAX_SCHEDULES} schedules; delete one first")
            for req in ("name", "goal"):
                if not str(raw.get(req, "")).strip():
                    raise ValueError(f"a schedule needs a {req if req == 'name' else 'goal text'}")
            raw = dict(raw)
            if not str(raw.get("timezone") or "").strip():
                raw["timezone"] = local_timezone()  # always stored explicitly
            fields = clean(raw)
            s = Schedule(id=uuid.uuid4().hex[:6], created=now, **fields)
            s.last_slot = latest_slot(s, now)  # don't fire for a slot that already passed
            self.items[s.id] = s
            self.save()
            return s

    def update(self, sid: str, raw: dict, now: float | None = None) -> Schedule:
        now = _now() if now is None else now
        with self.lock:
            s = self.items.get(sid)
            if s is None:
                raise KeyError(sid)
            fields = clean(raw)
            was_enabled = s.enabled
            retimed = any(k in fields and fields[k] != getattr(s, k)
                          for k in ("time", "timezone", "days"))
            for k, v in fields.items():
                setattr(s, k, v)
            if retimed or (s.enabled and not was_enabled):
                s.last_slot = latest_slot(s, now)  # an edit or re-enable never runs an old slot
            self.save()
            return s

    def delete(self, sid: str) -> None:
        with self.lock:
            if sid not in self.items:
                raise KeyError(sid)
            del self.items[sid]
            self.save()

    def view(self, s: Schedule, now: float | None = None) -> dict:
        now = _now() if now is None else now
        d = asdict(s)
        d["next_run"] = next_run(s, now)
        return d
