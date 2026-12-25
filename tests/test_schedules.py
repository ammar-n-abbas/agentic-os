"""Schedules: due-time maths, once-per-slot, catch-up, skip-if-running, persistence, API."""

from __future__ import annotations

import json
import threading
import urllib.error
import urllib.request
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

import pytest

from agentic_os.daemon import Daemon
from agentic_os import schedules as schedmod
from agentic_os.schedules import (MAX_SCHEDULES, Schedule, ScheduleStore, due_slot,
                                  latest_slot, local_timezone, next_run)


def utc(*a):
    return datetime(*a, tzinfo=timezone.utc).timestamp()


def local(tz, *a):
    return datetime(*a, tzinfo=ZoneInfo(tz)).timestamp()


def mk(**kw):
    base = dict(id="s1", name="n", goal="g", time="09:00", timezone="UTC")
    base.update(kw)
    return Schedule(**base)


# -- due-time maths -------------------------------------------------------------

def test_latest_and_next_utc():
    s = mk()
    now = utc(2026, 12, 10, 12)
    assert latest_slot(s, now) == utc(2026, 12, 10, 9)
    assert next_run(s, now) == utc(2026, 12, 11, 9)
    assert next_run(s, utc(2026, 12, 10, 8)) == utc(2026, 12, 10, 9)


def test_time_zone_offset():
    s = mk(timezone="Asia/Tokyo")  # UTC+9: 09:00 JST = 00:00 UTC
    assert latest_slot(s, utc(2026, 12, 10, 5)) == utc(2026, 12, 10, 0)
    s = mk(timezone="America/New_York")  # winter UTC-5
    assert next_run(s, utc(2026, 12, 10, 12)) == utc(2026, 12, 10, 14)


def test_dst_shift_is_followed():
    s = mk(timezone="Europe/Berlin")
    winter = latest_slot(s, utc(2026, 3, 27, 12))
    summer = latest_slot(s, utc(2026, 3, 30, 12))  # DST began 29 March
    assert winter == utc(2026, 3, 27, 8)
    assert summer == utc(2026, 3, 30, 7)
    assert summer == local("Europe/Berlin", 2026, 3, 30, 9)


def test_dst_gap_and_overlap_still_give_one_slot():
    s = mk(timezone="America/New_York", time="02:30")  # doesn't exist on 8 March 2026
    assert latest_slot(s, utc(2026, 3, 8, 12)) is not None
    s = mk(timezone="America/New_York", time="01:30")  # happens twice on 1 Nov 2026
    slots = [t for t in (latest_slot(s, utc(2026, 11, 1, h)) for h in (8, 14, 20))]
    assert len(set(slots)) == 1


def test_weekdays():
    s = mk(days=[0])  # Mondays; 2026-12-10 is a Thursday
    assert latest_slot(s, utc(2026, 12, 10, 12)) == utc(2026, 12, 7, 9)
    assert next_run(s, utc(2026, 12, 10, 12)) == utc(2026, 12, 14, 9)


def test_disabled_has_no_next_run_and_is_never_due():
    s = mk(enabled=False)
    assert next_run(s, utc(2026, 12, 10, 12)) is None
    assert due_slot(s, utc(2026, 12, 10, 12)) == (None, False)


# -- catch-up rule ----------------------------------------------------------------

def test_due_in_time_runs():
    s = mk(last_slot=utc(2026, 12, 9, 9))
    assert due_slot(s, utc(2026, 12, 10, 9, 0, 20)) == (utc(2026, 12, 10, 9), True)
    assert due_slot(s, utc(2026, 12, 10, 8, 59)) == (None, False)


def test_catch_up_rest_of_same_local_day():
    s = mk(last_slot=utc(2026, 12, 9, 9))
    assert due_slot(s, utc(2026, 12, 10, 14, 59))[1] is True
    assert due_slot(s, utc(2026, 12, 10, 23, 59))[1] is True   # 15 h late, same day: still runs
    assert due_slot(s, utc(2026, 12, 11, 0, 1)) == (utc(2026, 12, 10, 9), False)  # next day: no


def test_catch_up_needs_same_day():
    s = mk(time="22:00", last_slot=utc(2026, 12, 9, 22))
    # already the next day: skipped.
    assert due_slot(s, utc(2026, 12, 11, 1)) == (utc(2026, 12, 10, 22), False)
    assert due_slot(s, utc(2026, 12, 10, 23))[1] is True


# -- the daemon ---------------------------------------------------------------------

@pytest.fixture
def d(tmp_path):
    return Daemon(tmp_path, backend="api", kernel_factory=lambda *_: None)


def add(d, now, **kw):
    # Explicit UTC: without it the schedule takes the machine's time zone, and the
    # expected times below (built with utc()) only hold on a UTC machine.
    raw = dict(name="Daily", goal="post something", time="09:00", budget=1.5,
               timezone="UTC")
    raw.update(kw)
    return d.schedules.add(raw, now=now)


def test_new_schedule_does_not_fire_for_a_past_slot(d):
    s = add(d, utc(2026, 12, 10, 10))
    assert d.check_schedules(utc(2026, 12, 10, 10, 1)) == []
    assert d.check_schedules(utc(2026, 12, 11, 9, 0, 5))[0].schedule == s.id


def test_once_per_slot(d):
    s = add(d, utc(2026, 12, 9, 12))
    first = d.check_schedules(utc(2026, 12, 10, 9, 0, 1))
    assert len(first) == 1
    g = first[0]
    assert (g.goal, g.budget, g.schedule, g.status) == ("post something", 1.5, s.id, "queued")
    g.status = "done"
    for t in (9, 9.5, 12):  # polling again, same slot
        assert d.check_schedules(utc(2026, 12, 10, 9, 0, 1) + t * 10) == []
    assert d.schedules.items[s.id].last_run is not None


def test_restart_does_not_repeat_and_catches_up(tmp_path):
    d1 = Daemon(tmp_path, backend="api", kernel_factory=lambda *_: None)
    s = d1.schedules.add(dict(name="n", goal="g", time="09:00", timezone="UTC"), now=utc(2026, 12, 9, 12))
    assert len(d1.check_schedules(utc(2026, 12, 10, 9, 0, 5))) == 1
    d2 = Daemon(tmp_path, backend="api", kernel_factory=lambda *_: None)  # restart
    assert d2.schedules.items[s.id].last_slot == utc(2026, 12, 10, 9)
    for g in d2.goals.values():
        g.status = "done"
    assert d2.check_schedules(utc(2026, 12, 10, 9, 5)) == []

    # Down at 09:00 on the 11th, back at 11:00: runs once. Back at 16:00 the same day: still runs once; the next day's 09:00 slot is separate.
    assert len(d2.check_schedules(utc(2026, 12, 11, 11))) == 1
    d3 = Daemon(tmp_path / "other", backend="api", kernel_factory=lambda *_: None)
    d3.schedules.add(dict(name="n", goal="g", time="09:00", timezone="UTC"), now=utc(2026, 12, 9, 12))
    assert len(d3.check_schedules(utc(2026, 12, 11, 16))) == 1
    d4 = Daemon(tmp_path / "other4", backend="api", kernel_factory=lambda *_: None)
    d4.schedules.add(dict(name="n", goal="g", time="09:00", timezone="UTC"), now=utc(2026, 12, 9, 12))
    assert d4.check_schedules(utc(2026, 12, 12, 0, 30)) == []  # missed the 11th: never backfilled
    s3 = d3.schedules.all()[0]
    assert s3.last_slot == utc(2026, 12, 11, 9)  # skipped slot is marked handled
    assert d3.check_schedules(utc(2026, 12, 11, 16, 1)) == []
    for g in d3.goals.values():
        g.status = "done"
    assert len(d3.check_schedules(utc(2026, 12, 12, 9, 0, 3))) == 1


def test_skip_if_previous_run_still_active(d):
    s = add(d, utc(2026, 12, 9, 12))
    g = d.check_schedules(utc(2026, 12, 10, 9, 0, 1))[0]
    g.status = "running"
    assert d.check_schedules(utc(2026, 12, 11, 9, 0, 1)) == []  # still running: not queued
    g.status = "done"
    # finished within the window: the pending slot is now run, once
    assert len(d.check_schedules(utc(2026, 12, 11, 9, 30))) == 1
    assert d.check_schedules(utc(2026, 12, 11, 9, 31)) == []
    assert s.id in d.schedules.items


def test_run_now(d):
    s = add(d, utc(2026, 12, 10, 12))
    g = d.run_schedule_now(s.id)
    assert g.schedule == s.id and g.status == "queued"
    with pytest.raises(ValueError):
        d.run_schedule_now(s.id)  # previous run still queued
    assert d.schedules.items[s.id].last_slot == utc(2026, 12, 10, 9)  # next slot untouched
    with pytest.raises(KeyError):
        d.run_schedule_now("nope")


def test_edit_and_reenable_never_run_old_slots(d):
    s = add(d, utc(2026, 12, 9, 12))
    d.schedules.update(s.id, {"enabled": False}, now=utc(2026, 12, 10, 8))
    assert d.check_schedules(utc(2026, 12, 10, 9, 0, 1)) == []
    d.schedules.update(s.id, {"enabled": True}, now=utc(2026, 12, 10, 10))
    assert d.check_schedules(utc(2026, 12, 10, 10, 1)) == []
    d.schedules.update(s.id, {"time": "10:30"}, now=utc(2026, 12, 10, 10))
    assert len(d.check_schedules(utc(2026, 12, 10, 10, 31))) == 1


# -- persistence and validation ---------------------------------------------------------

def test_persistence_round_trip(tmp_path):
    p = tmp_path / "schedules.json"
    st = ScheduleStore(p)
    s = st.add(dict(name="A", goal="do", time="7:05", timezone="Europe/Berlin",
                    days=[0, 2, 4], budget=3, enabled=True), now=utc(2026, 12, 10, 12))
    assert not list(tmp_path.glob("*.tmp"))
    again = ScheduleStore(p)
    assert again.items[s.id] == s
    assert s.time == "07:05" and s.days == [0, 2, 4] and s.budget == 3.0


def test_broken_file_is_kept_aside(tmp_path):
    p = tmp_path / "schedules.json"
    p.write_text("{not json")
    assert ScheduleStore(p).all() == []
    assert (tmp_path / "schedules.broken").exists()


@pytest.mark.parametrize("raw", [
    {"name": "x" * 81, "goal": "g"}, {"name": "n", "goal": "g" * 8001},
    {"name": "", "goal": "g"}, {"name": "n", "goal": " "},
    {"name": "n", "goal": "g", "time": "25:00"}, {"name": "n", "goal": "g", "time": "9am"},
    {"name": "n", "goal": "g", "timezone": "Mars/Base"},
    {"name": "n", "goal": "g", "days": []}, {"name": "n", "goal": "g", "days": [7]},
    {"name": "n", "goal": "g", "budget": 0}, {"name": "n", "goal": "g", "budget": 21},
    {"name": "n", "goal": "g", "budget": "lots"}, {"name": "n", "goal": "g", "enabled": "yes"},
])
def test_validation(tmp_path, raw):
    with pytest.raises(ValueError):
        ScheduleStore(tmp_path / "s.json").add(raw)


def test_max_schedules(tmp_path):
    st = ScheduleStore(tmp_path / "s.json")
    for i in range(MAX_SCHEDULES):
        st.add(dict(name=f"n{i}", goal="g"))
    with pytest.raises(ValueError):
        st.add(dict(name="x", goal="g"))


# -- API ----------------------------------------------------------------------------------

@pytest.fixture
def web(tmp_path):
    d = Daemon(tmp_path, backend="api", kernel_factory=lambda *_: None)
    server = d.serve("127.0.0.1", 0)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{server.server_address[1]}"

    def call(method, path, body=None, token=True, origin=None):
        req = urllib.request.Request(
            base + path, method=method,
            data=json.dumps(body).encode() if body is not None else (b"{}" if method == "POST" else None),
            headers={**({"Authorization": f"Bearer {d.token if token is True else token}"}
                        if token else {}), **({"Origin": origin} if origin else {})})
        try:
            with urllib.request.urlopen(req) as r:
                return r.status, json.loads(r.read())
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read())

    yield d, call
    server.shutdown()


def test_api_requires_token(web):
    _, call = web
    assert call("GET", "/api/schedules", token=False)[0] == 401
    assert call("POST", "/api/schedules", {"name": "n", "goal": "g"}, token=False)[0] == 401


def test_api_lifecycle(web):
    d, call = web
    code, s = call("POST", "/api/schedules", {"name": "Daily", "goal": "post it",
                                              "time": "09:00", "timezone": "Europe/Berlin"})
    assert code == 201 and s["next_run"] and s["budget"] == 2.0 and s["days"] == list(range(7))
    code, lst = call("GET", "/api/schedules")
    assert [x["id"] for x in lst["schedules"]] == [s["id"]] and lst["max_budget"] == 20
    code, s2 = call("POST", f"/api/schedules/{s['id']}", {"enabled": False, "budget": 2})
    assert code == 200 and s2["enabled"] is False and s2["next_run"] is None and s2["budget"] == 2
    code, g = call("POST", f"/api/schedules/{s['id']}/run")
    assert code == 201 and g["schedule"] == s["id"] and g["goal"] == "post it" and g["budget"] == 2
    assert call("POST", f"/api/schedules/{s['id']}/run")[0] == 400  # still queued
    assert call("GET", "/api/state")[1]["goals"][0]["schedule"] == s["id"]
    assert call("POST", f"/api/schedules/{s['id']}/delete")[0] == 200
    assert call("GET", "/api/schedules")[1]["schedules"] == []
    assert call("POST", f"/api/schedules/{s['id']}", {})[0] == 404


def test_api_rejects_bad_input(web):
    _, call = web
    assert call("POST", "/api/schedules", {"name": "n", "goal": "g", "timezone": "Nope/Zone"})[0] == 400
    assert call("POST", "/api/schedules", {"name": "n", "goal": "g", "budget": 99})[0] == 400
    assert call("GET", "/api/schedules")[1]["schedules"] == []


def test_api_rejects_wrong_token_and_cross_site_without_token(web):
    d, call = web
    # Every mutating schedule endpoint sits behind the same bearer-token gate as /api/goals.
    # The token travels in a header (never a cookie), so a cross-site page can't supply it;
    # a request carrying a foreign Origin but no token is therefore rejected too.
    for path in ("/api/schedules", "/api/schedules/abc", "/api/schedules/abc/run",
                 "/api/schedules/abc/delete", "/api/goals"):
        assert call("POST", path, {"name": "n", "goal": "g"}, token=False)[0] == 401
        assert call("POST", path, {"name": "n", "goal": "g"}, token="wrong")[0] == 401
        assert call("POST", path, {"name": "n", "goal": "g"}, token=False,
                    origin="https://evil.example")[0] == 401
    assert call("GET", "/api/schedules")[1]["schedules"] == []


# -- time zone / budget defaults ----------------------------------------------------------

def test_local_timezone_from_env_and_fallback(monkeypatch, tmp_path):
    monkeypatch.setenv("TZ", "Europe/Dublin")
    assert local_timezone() == "Europe/Dublin"
    monkeypatch.setenv("TZ", "Not/AZone")
    monkeypatch.setattr(schedmod.os.path, "realpath", lambda p: "/nowhere")
    monkeypatch.setattr(schedmod.Path, "read_text", lambda self, *a, **k: (_ for _ in ()).throw(OSError()))
    assert local_timezone() == "UTC"


def test_default_timezone_and_budget_are_stored_explicitly(tmp_path, monkeypatch):
    monkeypatch.setenv("TZ", "Asia/Tokyo")
    st = ScheduleStore(tmp_path / "s.json")
    s = st.add(dict(name="n", goal="g"))
    assert (s.timezone, s.budget) == ("Asia/Tokyo", 2.0)
    assert json.loads((tmp_path / "s.json").read_text())[0]["timezone"] == "Asia/Tokyo"
    assert st.add(dict(name="m", goal="g", timezone="UTC")).timezone == "UTC"


def test_views_expose_defaults(d):
    v = d.schedule_views()
    assert v["default_timezone"] and v["default_budget"] == 2.0


# -- robustness ---------------------------------------------------------------------------

def test_submit_failure_is_recorded_and_slot_not_retried(d, monkeypatch):
    s = add(d, utc(2026, 12, 9, 12))

    def boom(*a, **k):
        raise RuntimeError("disk full")
    monkeypatch.setattr(d, "submit", boom)
    assert d.check_schedules(utc(2026, 12, 10, 9, 0, 1)) == []   # no exception escapes
    assert "disk full" in d.schedules.items[s.id].last_error
    assert d.schedules.items[s.id].last_run is None
    assert ScheduleStore(d.schedules.path).items[s.id].last_error  # persisted
    monkeypatch.undo()
    assert d.check_schedules(utc(2026, 12, 10, 9, 0, 30)) == []   # same slot: not retried
    g = d.check_schedules(utc(2026, 12, 11, 9, 0, 1))             # next day works, error clears
    assert len(g) == 1 and d.schedules.items[s.id].last_error is None


def test_scheduler_loop_survives_exceptions(d, monkeypatch):
    calls = []

    def flaky(now=None):
        calls.append(1)
        if len(calls) == 1:
            raise RuntimeError("tick failed")
        return []
    monkeypatch.setattr(d, "check_schedules", flaky)
    th = threading.Thread(target=d.scheduler, args=(0.01,), daemon=True)
    th.start()
    for _ in range(200):
        if len(calls) >= 3:
            break
        threading.Event().wait(0.01)
    d._stop.set()
    th.join(2)
    assert len(calls) >= 3 and not th.is_alive() and th.daemon


def test_scheduled_goal_uses_normal_submit(d, monkeypatch):
    seen = []
    real = d.submit
    monkeypatch.setattr(d, "submit", lambda *a, **k: (seen.append((a, k)), real(*a, **k))[1])
    s = add(d, utc(2026, 12, 9, 12))
    d.check_schedules(utc(2026, 12, 10, 9, 0, 1))
    assert seen == [(("post something", 1.5), {"schedule": s.id})]


def test_multi_day_downtime_fires_once_total(tmp_path):
    d = Daemon(tmp_path, backend="api", kernel_factory=lambda *_: None)
    d.schedules.add(dict(name="n", goal="g", time="09:00", timezone="UTC"), now=utc(2026, 12, 5, 12))
    first = d.check_schedules(utc(2026, 12, 10, 10))  # daemon was down 5 days, back at 10:00 same day as a slot
    assert len(first) == 1
    for g in d.goals.values():
        g.status = "done"
    assert d.check_schedules(utc(2026, 12, 10, 10, 1)) == []
    assert d.check_schedules(utc(2026, 12, 10, 20)) == []
