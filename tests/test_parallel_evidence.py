"""Edge cases for parallel goals: parents that ended badly or paused, install gate
races, and per-goal budgets."""

from __future__ import annotations

import time
from datetime import datetime, timezone

import pytest

from test_parallel_goals import Selfup, make, status, until, up
import test_usage_limit as ul  # noqa: E402


@pytest.mark.parametrize("parent_status", ["cancelled", "error", "failed", "halted", "budget_exceeded"])
def test_child_starts_when_parent_ended_without_finishing(tmp_path, parent_status):
    d = make(tmp_path, 2)
    p = d.submit("parent")
    p.status, p.finished = parent_status, time.time()
    c = d.submit("child")
    c.follow_up = p.id
    d.dispatch()
    until(lambda: status(d, c.id) == "done")


def test_child_of_unknown_parent_does_not_wait_forever(tmp_path):
    d = make(tmp_path, 2)
    c = d.submit("orphan")
    c.follow_up = "nosuchid"
    d.dispatch()
    until(lambda: status(d, c.id) == "done")


def test_child_starts_after_parent_is_cancelled_while_running(tmp_path):
    d = make(tmp_path, 2)
    p = d.submit("hold parent")
    c = d.submit("child")
    c.follow_up = p.id
    d.dispatch()
    until(lambda: up(d, p))
    assert status(d, c.id) == "queued"
    d.cancel(p.id)
    until(lambda: status(d, p.id) == "cancelled")
    d.dispatch()
    until(lambda: status(d, c.id) == "done")


def test_paused_parent_holds_child_but_not_unrelated_goals(tmp_path):
    d = ul.make(tmp_path, ["pause"], n=1)
    parent = d.submit("parent")
    child = d.submit("child")
    child.follow_up = parent.id
    other = d.submit("unrelated")
    d.dispatch()
    ul.settle(d)
    assert d.goals[parent.id].status == "paused"
    # the whole queue is paused until the reset: nothing new starts meanwhile
    assert d.goals[child.id].status == "queued" and d.goals[other.id].status == "queued"
    assert d.dispatch() == 0
    d.clock_.t = ul.utc(2026, 12, 10, 1, 42).timestamp()  # after the reset
    for _ in range(4):  # one goal at a time (n=1): the parent resumes, then the rest
        d.dispatch()
        ul.settle(d)
    assert all(d.goals[g.id].status == "done" for g in (parent, child, other))
    # paused is not finished: the child only started once the parent was done
    assert d.goals[child.id].started >= d.goals[parent.id].finished


def test_paused_parent_child_waits_while_unrelated_goal_runs(tmp_path):
    d = make(tmp_path, 2)
    p = d.submit("parent")
    p.status, p.resume_ts = "paused", time.time() + 3600
    c = d.submit("child")
    c.follow_up = p.id
    o = d.submit("unrelated")
    d.dispatch()
    until(lambda: status(d, o.id) == "done")
    assert status(d, c.id) == "queued"


def test_install_waits_for_every_parallel_goal(tmp_path):
    su = Selfup(pending=False)
    d = make(tmp_path, 2, selfup=su)
    a, b = d.submit("hold a"), d.submit("hold b")
    d.dispatch()
    until(lambda: up(d, a) and up(d, b))
    su.has = True
    late = d.submit("late")
    d.kernels[a.id].release.set()
    until(lambda: status(d, a.id) == "done")
    d.dispatch()
    time.sleep(0.1)
    assert not su.installed.is_set() and status(d, late.id) == "queued" and status(d, b.id) == "running"
    d.kernels[b.id].release.set()
    until(lambda: status(d, b.id) == "done")
    d.dispatch()
    assert su.installed.is_set() and status(d, late.id) == "queued"


def test_worker_loop_at_the_moment_of_install_starts_nothing(tmp_path):
    su = Selfup(pending=False)
    d = make(tmp_path, 2, selfup=su, worker=True)
    a = d.submit("hold a")
    until(lambda: up(d, a))
    su.has = True
    q = d.submit("queued behind")
    time.sleep(0.2)
    assert status(d, q.id) == "queued"
    d.kernels[a.id].release.set()  # the worker finishes a and installs in the same loop
    until(lambda: su.installed.is_set())
    time.sleep(2.3)  # several worker ticks while "restarting"
    assert status(d, q.id) == "queued" and d.installing and not d.running
    d._stop.set()


def test_budgets_are_per_goal(tmp_path, monkeypatch):
    from agentic_os import kernel as kmod
    from agentic_os.daemon import Daemon

    class Rec:
        def __init__(self, client, settings, **kw):
            self.settings, self.kw = settings, kw
    monkeypatch.setattr(kmod, "Kernel", Rec)
    d = Daemon(tmp_path, backend="api", learn=False)
    a, b = d.submit("one", budget=1.0), d.submit("two", budget=3.0)
    b.prior_spent = 0.5
    ka, kb = d._make_kernel(a), d._make_kernel(b)
    assert ka is not kb and ka.settings.limits.max_cost_usd == pytest.approx(1.0)
    assert kb.settings.limits.max_cost_usd == pytest.approx(2.5)
    assert ka.settings is not kb.settings
