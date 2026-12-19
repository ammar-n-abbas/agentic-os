"""Item 5: a goal waiting for a user answer must not stall new goals forever."""
from __future__ import annotations

import threading
import time

from agentic_os.daemon import Daemon


class Pend:
    def pending(self): return {"id": "u1"}


def _waiting(d, n=1):
    for i in range(n):
        g = d.submit(f"w{i}")
        g.status, g.question = "running", "Publish this post?"
        d.running[g.id] = None


def test_waiting_goal_does_not_hold_new_goals_behind_pending_install(tmp_path):
    d = Daemon(tmp_path, selfup=Pend())
    d.options["max_parallel_goals"] = 3
    _waiting(d, 2)
    new = d.submit("fresh")
    assert d._next() is new


def test_max_parallel_still_caps_even_when_waiting(tmp_path):
    d = Daemon(tmp_path, selfup=Pend())
    d.options["max_parallel_goals"] = 1
    _waiting(d)
    d.submit("fresh")
    assert d._next() is None


def test_one_working_goal_among_waiting_ones_drains_for_install(tmp_path):
    d = Daemon(tmp_path, selfup=Pend())
    d.options["max_parallel_goals"] = 4
    _waiting(d)
    g = d.submit("busy")
    g.status = "running"
    d.running[g.id] = None
    d.submit("fresh")
    assert not d.all_running_waiting() and d._next() is None


def test_install_never_starts_while_a_question_is_open(tmp_path):
    done = []

    class S(Pend):
        def install_pending(self): done.append(1)
    d = Daemon(tmp_path, selfup=S())
    _waiting(d)
    d._install_upgrade()
    assert done == []


def test_restart_drops_the_waiting_question_so_install_cannot_resume_it(tmp_path):
    """Why no 'waiting goals don't count' fix: the agent session is in memory; after a
    restart the goal is 'interrupted' and the question is gone (never auto-answered)."""
    d = Daemon(tmp_path)
    _waiting(d)
    d._save()
    d2 = Daemon(tmp_path)
    g = next(iter(d2.goals.values()))
    assert g.status == "interrupted" and g.question is None


def test_wait_is_bounded_by_approval_wait_hours(tmp_path):
    d = Daemon(tmp_path, answer_timeout=0.05)
    g = d.submit("x")
    g.status = "running"
    d.running[g.id] = None
    box = []
    t = threading.Thread(target=lambda: box.append(d._asker(g)("p", "Publish?")))
    t.start()
    t.join(5)
    assert box == [None] and g.question is None  # timed out, not auto-answered
    assert d.answer_timeout == 0.05
    assert Daemon(tmp_path).answer_timeout == Daemon(tmp_path).options["approval_wait_hours"] * 3600


def test_timeout_never_auto_publishes(tmp_path):
    d = Daemon(tmp_path, answer_timeout=0.01)
    g = d.submit("x")
    ans = d._asker(g)("p", "Publish / Don't publish?")
    assert ans is None
