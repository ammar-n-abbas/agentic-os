"""Claude usage limit: parsing, pausing the goal and the queue, automatic resume."""

from __future__ import annotations

import threading
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from agentic_os.daemon import Daemon
from agentic_os.llm import RunHalted, UsageLimitHit
from agentic_os.usage_limit import RESUME_MARGIN, is_usage_limit, parse_reset, resume_time

MSG = "You've hit your 5-hour limit · resets 1:40am (UTC)"


def utc(*a):
    return datetime(*a, tzinfo=timezone.utc)


@pytest.mark.parametrize("text", [
    MSG, "You've hit your limit · resets 3pm (UTC)", "Claude usage limit reached",
    "You’ve hit your weekly limit · resets Dec 14, 9am (UTC)",
    "5-hour limit reached ∙ resets 3pm"])
def test_detects_usage_limit(text):
    assert is_usage_limit(text)


@pytest.mark.parametrize("text", ["", None, "turn limit reached for m0", "all good",
                                  "rate limit of the shell tool"])
def test_not_a_usage_limit(text):
    assert not is_usage_limit(text)


@pytest.mark.parametrize("text,now,want", [
    (MSG, utc(2026, 12, 10, 0, 0), utc(2026, 12, 10, 1, 40)),
    (MSG, utc(2026, 12, 10, 2, 0), utc(2026, 12, 11, 1, 40)),  # already passed: tomorrow
    ("resets 3pm (UTC)", utc(2026, 12, 10, 9, 0), utc(2026, 12, 10, 15, 0)),
    ("resets 3pm", utc(2026, 12, 10, 16, 0), utc(2026, 12, 11, 15, 0)),  # no zone = UTC
    ("resets 12am (UTC)", utc(2026, 12, 10, 9, 0), utc(2026, 12, 11, 0, 0)),
    ("resets 12:30pm (UTC)", utc(2026, 12, 10, 9, 0), utc(2026, 12, 10, 12, 30)),
    ("resets 13:40 (UTC)", utc(2026, 12, 10, 9, 0), utc(2026, 12, 10, 13, 40)),
    ("resets 1:40am (Europe/London)", utc(2026, 12, 10, 0, 0), utc(2026, 12, 10, 1, 40)),
    ("resets 3pm (America/New_York)", utc(2026, 12, 10, 0, 0), utc(2026, 12, 10, 20, 0)),
    ("resets Dec 14, 9am (UTC)", utc(2026, 12, 10, 0, 0), utc(2026, 12, 14, 9, 0)),
    ("resets on Jan 2 at 3pm (UTC)", utc(2026, 12, 10, 0, 0), utc(2027, 1, 2, 15, 0)),
])
def test_parse_reset(text, now, want):
    assert parse_reset(text, now) == want


@pytest.mark.parametrize("text", ["", "limit hit, try later", "resets soon", "resets 13",
                                  "resets 3pm (Mars/Base)", "resets 25:99"])
def test_unparseable(text):
    assert parse_reset(text, utc(2026, 12, 10)) is None


def test_resume_time_adds_margin_or_falls_back_to_15_minutes():
    now = utc(2026, 12, 10, 0, 0).timestamp()
    ts, known = resume_time(MSG, now)
    assert known and ts == utc(2026, 12, 10, 1, 40).timestamp() + RESUME_MARGIN
    ts, known = resume_time("no time here", now)
    assert not known and ts == now + 30 * 60
    assert resume_time("x", now, 1)[0] == now + 60 * 60
    assert resume_time("x", now, 2)[0] == now + 120 * 60
    assert resume_time("x", now, 9)[0] == now + 120 * 60  # capped


# -- the backend turns Claude's error into UsageLimitHit -----------------------------

def test_subscription_raises_usage_limit_not_failure():
    pytest.importorskip("claude_agent_sdk")
    from agentic_os.subscription import SubscriptionBackend

    class Audit:
        def log(self, *a, **k):
            pass

    b = SubscriptionBackend(1.0, Audit())
    assert issubclass(UsageLimitHit, RunHalted)
    with pytest.raises(UsageLimitHit):
        b._raise_if_usage_limit(SimpleNamespace(result=MSG, errors=[]))
    with pytest.raises(UsageLimitHit):
        b._raise_if_usage_limit(SimpleNamespace(result=None, errors=[MSG]))
    b._raise_if_usage_limit(SimpleNamespace(result="turn limit", errors=["boom"]))  # no raise

    def session():
        async def go():
            raise RuntimeError(MSG)
        return go()
    with pytest.raises(UsageLimitHit):
        b._run_session(session)


def test_kernel_run_reports_paused(tmp_path):
    from agentic_os.config import Settings
    from agentic_os.kernel import Kernel
    k = Kernel(None, Settings(workspace=str(tmp_path / "w")), state_dir=str(tmp_path / "s"),
               backend="api")

    def boom(*a, **kw):
        raise UsageLimitHit(MSG)
    k.run_with_review = boom
    k.spawn = lambda *a, **kw: SimpleNamespace(status="ready")
    r = k.run("do it")
    assert r["status"] == "paused" and MSG in r["pause_reason"]


# -- the daemon pauses the goal and the queue, then resumes ----------------------------

class Clock:
    def __init__(self, t):
        self.t = t

    def __call__(self):
        return self.t


class Kern:
    script: dict = {}

    def __init__(self, d, g):
        self.d, self.g, self.budget = d, g, None

    def run(self, goal, history=""):
        self.d.seen = getattr(self.d, "seen", []) + [(self.g.id, history)]
        step = self.d.plan.pop(0) if self.d.plan else "ok"
        if getattr(self.d, "barrier", None):
            self.d.barrier.wait(3)  # both goals are running before either hits the limit
        if step == "raise":
            raise RuntimeError(MSG)
        if step == "pause":
            return {"status": "paused", "answer": "[paused]", "spent_usd": 0.3,
                    "verdict": None, "pause_reason": MSG}
        if step == "pause-unknown":
            return {"status": "paused", "answer": "[paused]", "spent_usd": 0.1,
                    "verdict": None, "pause_reason": "You've hit your limit"}
        return {"status": "done", "answer": "ok", "spent_usd": 0.2, "verdict": None}

    def cancel(self):
        pass


def make(tmp_path, plan, now=utc(2026, 12, 10, 0, 0).timestamp(), n=2):
    clock = Clock(now)
    d = Daemon(tmp_path, backend="api", kernel_factory=Kern, learn=False, clock=clock)
    d.plan, d.clock_ = list(plan), clock
    d.options["max_parallel_goals"] = n
    return d


def settle(d):
    for _ in range(300):
        if not d.running:
            return
        threading.Event().wait(0.01)
    raise AssertionError("still running")


def test_pause_queue_and_auto_resume(tmp_path):
    d = make(tmp_path, ["pause"])
    a = d.submit("first", budget=1.0)
    b = d.submit("second")
    d.dispatch()
    settle(d)
    ga = d.goals[a.id]
    assert ga.status == "paused" and ga.error is None and ga.finished is None
    assert ga.resume_at == "2026-12-10T01:42:00Z"  # 1:40 + 2 minute margin
    assert "5-hour limit" in ga.pause_reason and ga.spent_usd == pytest.approx(0.3)
    st = d.summary()
    assert st["queue_paused_until"] == "2026-12-10T01:42:00Z" and "5-hour" in st["queue_pause_reason"]
    assert st["running"] == [] and d.goals[b.id].status == "queued"  # queue paused, not failed
    assert d.dispatch() == 0 and d.goals[b.id].status == "queued"
    assert [g for g in st["goals"] if g["id"] == a.id][0]["status"] == "paused"

    d.clock_.t = utc(2026, 12, 10, 1, 0).timestamp()  # not yet
    assert d.dispatch() == 0 and d.goals[a.id].status == "paused"

    d.clock_.t = utc(2026, 12, 10, 1, 43).timestamp()
    d.dispatch()
    settle(d)
    assert d.goals[a.id].status == "done" and d.goals[b.id].status == "done"
    assert d.summary()["queue_paused_until"] is None
    resumed = [h for gid, h in d.seen if gid == a.id][1]  # got the progress report
    assert "paused by Claude's usage limit" in resumed and "Progress of that run" in resumed
    assert d.goals[a.id].spent_usd == pytest.approx(0.5)  # 0.3 before + 0.2 after
    assert d.goals[a.id].resumed == 1 and d.goals[a.id].resume_at is None


def test_resumed_budget_is_what_is_left(tmp_path):
    from agentic_os.config import Settings  # noqa: F401
    d = make(tmp_path, [])
    g = d.submit("x", budget=1.0)
    d.goals[g.id].prior_spent = 0.7
    d.goals[g.id].resumed = 1
    seen = {}
    real = d._make_kernel

    def spy(goal):
        seen["budget"] = max(goal.budget - goal.prior_spent, 0.01)
        return real(goal)
    d._make_kernel = spy
    d.dispatch()
    settle(d)
    assert seen["budget"] == pytest.approx(0.3)


def test_exception_with_usage_limit_text_pauses_not_fails(tmp_path):
    d = make(tmp_path, ["raise"])
    a = d.submit("first")
    d.dispatch()
    settle(d)
    assert d.goals[a.id].status == "paused" and d.goals[a.id].error is None


def test_unparseable_reset_backs_off_30_then_60_minutes(tmp_path):
    t0 = utc(2026, 12, 10, 0, 0).timestamp()
    d = make(tmp_path, ["pause-unknown", "pause-unknown"], now=t0)
    a = d.submit("first")
    d.dispatch()
    settle(d)
    assert d.goals[a.id].resume_at == "2026-12-10T00:30:00Z"
    assert "30 minutes" in d.goals[a.id].pause_reason
    d.clock_.t = t0 + 29 * 60
    assert d.dispatch() == 0
    d.clock_.t = t0 + 30 * 60 + 1
    d.dispatch()
    settle(d)  # hits the limit again: the wait grows to 60 minutes
    assert d.goals[a.id].status == "paused" and d.goals[a.id].resume_at == "2026-12-10T01:30:01Z"
    d.clock_.t = t0 + 92 * 60
    d.dispatch()
    settle(d)
    assert d.goals[a.id].status == "done"


def test_second_running_goal_that_hits_the_limit_is_paused_too(tmp_path):
    d = make(tmp_path, ["pause", "pause"])
    d.barrier = threading.Barrier(2)
    a, b = d.submit("a"), d.submit("b")
    d.dispatch()
    settle(d)
    assert d.goals[a.id].status == d.goals[b.id].status == "paused"
    assert d.goals[a.id].error is None and d.goals[b.id].error is None


def test_pause_survives_restart(tmp_path):
    d = make(tmp_path, ["pause"])
    a = d.submit("first")
    d.dispatch()
    settle(d)
    d2 = Daemon(tmp_path, backend="api", kernel_factory=Kern, learn=False, clock=d.clock_)
    d2.plan, d2.clock_ = [], d.clock_
    assert d2.goals[a.id].status == "paused" and d2.goals[a.id].resume_at
    assert d2.summary()["queue_paused_until"] == "2026-12-10T01:42:00Z"
    b = d2.submit("second")
    assert d2.dispatch() == 0 and d2.goals[b.id].status == "queued"
    d2.clock_.t = utc(2026, 12, 10, 2, 0).timestamp()
    d2.dispatch()
    settle(d2)
    assert d2.goals[a.id].status == "done" and d2.goals[b.id].status == "done"


def test_cancel_a_paused_goal(tmp_path):
    d = make(tmp_path, ["pause"])
    a = d.submit("first")
    d.dispatch()
    settle(d)
    assert d.cancel(a.id).status == "cancelled"
    d.clock_.t = utc(2026, 12, 10, 3, 0).timestamp()
    d.dispatch()
    settle(d)
    assert d.goals[a.id].status == "cancelled"
