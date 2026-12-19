"""How the usage-limit status 'paused' interacts with the scheduler, slots, install and Continue."""

from __future__ import annotations

import threading
from datetime import datetime, timezone

import pytest

from agentic_os.daemon import Conflict, Daemon

MSG = "You've hit your 5-hour limit · resets 1:40am (UTC)"
T0 = datetime(2026, 12, 10, 0, 0, tzinfo=timezone.utc).timestamp()
LATER = datetime(2026, 12, 10, 2, 0, tzinfo=timezone.utc).timestamp()


class Clock:
    def __init__(self, t):
        self.t = t

    def __call__(self):
        return self.t


class Kern:
    """Fake kernel: a goal whose text contains 'limit' hits the usage limit once."""
    runs: list = []

    def __init__(self, d, g):
        self.d, self.g, self.budget = d, g, None

    def run(self, goal, history=""):
        self.d.runs.append(self.g.id)
        if "halt" in goal:
            return {"status": "halted", "answer": "x", "spent_usd": 0, "verdict": None}
        if "limit" in goal and self.g.resumed == 0:
            return {"status": "paused", "answer": "[paused]", "spent_usd": 0.1,
                    "verdict": None, "pause_reason": MSG}
        return {"status": "done", "answer": "ok", "spent_usd": 0.1, "verdict": None}

    def cancel(self):
        pass


class Selfup:
    def __init__(self):
        self.has, self.installed = True, threading.Event()

    def pending(self):
        return {"id": "u1"} if self.has else None

    def install_pending(self):
        self.has = False
        self.installed.set()
        return {"id": "u1", "status": "restarting"}


def make(tmp_path, n=2, clock=None, selfup=None):
    d = Daemon(tmp_path, backend="api", kernel_factory=Kern, learn=False,
               clock=clock or Clock(T0), selfup=selfup)
    d.runs = []
    d.options["max_parallel_goals"] = n
    return d


def settle(d):
    for _ in range(500):
        if not d.running:
            return
        threading.Event().wait(0.01)
    raise AssertionError("still running")


def pause_one(d, text="limit job", **kw):
    g = d.submit(text, **kw)
    d.dispatch()
    settle(d)
    assert d.goals[g.id].status == "paused"
    return g


def test_paused_scheduled_goal_counts_as_busy(tmp_path):
    # (a) the scheduler must not start a duplicate of a schedule whose goal is paused
    d = make(tmp_path)
    s = d.schedules.add(dict(name="Daily", goal="limit job", time="09:00", budget=1.0), now=T0)
    g = d.submit("limit job", 1.0, schedule=s.id)
    d.dispatch()
    settle(d)
    assert d.goals[g.id].status == "paused"
    assert d._schedule_busy(s.id) is True
    with pytest.raises(ValueError):
        d.run_schedule_now(s.id)


def test_paused_goal_does_not_take_a_slot(tmp_path):
    # (b) with N=1 a paused goal is not 'running': once the queue pause is lifted another
    # goal can use the slot, and the resumed goal then waits for it (never exceeds N)
    d = make(tmp_path, n=1)
    a = pause_one(d)
    assert len(d.running) == 0
    d.queue_paused_until = None  # e.g. the pause was cleared by hand / elsewhere
    b = d.submit("plain b")
    d.dispatch()
    settle(d)
    assert d.goals[b.id].status == "done" and d.goals[a.id].status == "paused"
    d.clock.t = LATER  # reset passed: a is queued again and runs, once
    d.dispatch()
    settle(d)
    assert d.goals[a.id].status == "done" and d.goals[a.id].resumed == 1
    assert d.runs.count(a.id) == 2 and d.runs.count(b.id) == 1


def test_resume_does_not_exceed_limit_nor_starve(tmp_path):
    d = make(tmp_path, n=1)
    a = pause_one(d)
    b = d.submit("plain b")
    d.clock.t = LATER
    d.dispatch()  # a is oldest: takes the single slot; b waits
    assert len(d.running) <= 1
    settle(d)
    d.dispatch()
    settle(d)
    assert d.goals[a.id].status == "done" and d.goals[b.id].status == "done"


def test_install_may_proceed_with_only_a_paused_goal(tmp_path):
    # (c) a paused goal is not running: its work and resume time are saved to disk, and it
    # resumes after the restart, so an approved upgrade installs; nothing new starts after
    su = Selfup()
    su.has = False
    d = make(tmp_path, selfup=su)
    a = pause_one(d)
    su.has = True
    q = d.submit("plain q")
    d.dispatch()
    assert su.installed.is_set() and d.installing
    assert d.goals[q.id].status == "queued" and d.goals[a.id].status == "paused"
    d2 = Daemon(tmp_path, backend="api", kernel_factory=Kern, learn=False, clock=d.clock)
    assert d2.goals[a.id].status == "paused" and d2.goals[a.id].resume_at  # survives restart


def test_paused_continuation_blocks_another_continue(tmp_path):
    # (d)
    d = make(tmp_path)
    x = d.submit("halt x")
    d.dispatch()
    settle(d)
    c = d.submit("limit continuation", follow_up=x.id)
    d.dispatch()
    settle(d)
    assert d.goals[c.id].status == "paused"
    assert d.continuation_of(x.id).id == c.id
    assert d.view(d.goals[x.id])["continuation_active"] is True
    with pytest.raises(Conflict) as e:
        d.continue_goal(x.id, 1.0)
    assert "already queued or running" in str(e.value)


def test_restart_resumes_paused_once_and_starts_queued(tmp_path):
    d = make(tmp_path)
    a = pause_one(d)
    b = d.submit("plain b")
    ids = set(d.goals)
    d2 = Daemon(tmp_path, backend="api", kernel_factory=Kern, learn=False, clock=Clock(LATER))
    d2.runs = []
    d2.options["max_parallel_goals"] = 2
    assert set(d2.goals) == ids and d2.goals[a.id].status == "paused"
    d2.dispatch()
    settle(d2)
    d2.dispatch()
    settle(d2)
    assert d2.goals[a.id].status == "done" and d2.goals[b.id].status == "done"
    assert d2.goals[a.id].resumed == 1
    assert sorted(d2.runs) == sorted([a.id, b.id])  # a resumed once (new daemon), b once
    assert set(d2.goals) == ids and len(d2.goals) == 2
