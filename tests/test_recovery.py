"""Reliability upgrade 1: usage-limit auto-resume policy, turn allowance, safety unchanged."""

from __future__ import annotations

import pytest

from agentic_os import recovery
from agentic_os.daemon import Daemon
from tests.test_usage_limit import MSG, Kern, make, settle, utc  # noqa: F401

T0 = utc(2026, 12, 10, 0, 0).timestamp()


def at(h, m=0):
    return utc(2026, 12, 10, h, m).timestamp()


def test_turns_for_call_never_starves_a_later_round():
    # a fresh allowance equal to the configured cap, whatever was used before
    for used in (0, 1, 19, 24, 500):
        assert recovery.turns_for_call(25, used) == 25  # was 1 or 6 after earlier rounds
    assert recovery.turns_for_call(40, 30) == 40
    # never more than the configured cap, even when that is below the usual minimum
    assert recovery.turns_for_call(5, 0) == 5 and recovery.turns_for_call(0, 0) == 1


def test_subscription_run_agent_passes_fresh_turns():
    pytest.importorskip("claude_agent_sdk")
    import agentic_os.subscription as sub
    seen = {}

    class Audit:
        def log(self, *a, **k):
            pass

    b = sub.SubscriptionBackend(1.0, Audit())
    from types import SimpleNamespace as NS
    b._mcp_tools = lambda k, p: []
    real = b._options
    b._options = lambda **kw: (seen.update(kw), real(**kw))[1]
    b._run_session = lambda session: NS(session_id="s", num_turns=1, total_cost_usd=0.0,
                                        is_error=False, result="ok", subtype="success",
                                        errors=[])
    k = NS(limits=NS(max_turns_per_agent=25), root=".", system_prompt=lambda p: "x")
    p = NS(pid="s1", role="senior", turns=24, session_id=None, status="")
    assert b.run_agent(k, p, "go") == "ok"
    assert seen["max_turns"] == 25  # fresh allowance = configured cap


def test_no_progress_and_give_up_reasons():
    assert recovery.no_progress(0.5, 0.5) and not recovery.no_progress(0.6, 0.5)
    assert not recovery.no_progress(0.5, None)
    assert recovery.give_up_reason(0, True) is None
    assert recovery.give_up_reason(2, True) is None
    assert "Continue" in recovery.give_up_reason(3, True)
    off = recovery.give_up_reason(0, False)
    assert "off" in off and "Continue" in off


def test_staggered_pick():
    class G:
        def __init__(self, i, created, ts):
            self.id, self.created, self.resume_ts = i, created, ts
    gs = [G("b", 2, 10), G("a", 1, 10), G("c", 3, 10), G("late", 0, 99)]
    assert [g.id for g in recovery.pick_due(gs, 50, 2)] == ["a", "b"]
    assert recovery.pick_due(gs, 50, 0) == []
    assert recovery.free_slots(2, 1, 1) == 0 and recovery.free_slots(1, 0, 0) == 1


def test_parked_goals_resume_one_at_a_time(tmp_path):
    d = make(tmp_path, ["pause", "pause", "pause"], now=T0, n=1)
    ids = []
    for t in "abc":
        ids.append(d.submit(t).id)
        d.dispatch()
        settle(d)
        d.clock_.t += 1  # the queue pause blocks the next, so lift it between goals
        d.queue_paused_until = None
    assert all(d.goals[i].status == "paused" for i in ids)
    d.clock_.t = at(5)
    import threading
    gate = threading.Event()  # the released goal stays running until we look
    d.barrier = gate
    d.dispatch()  # releases ONE (max_parallel 1) and it starts
    statuses = [d.goals[i].status for i in ids]
    gate.set()
    d.barrier = None
    settle(d)
    assert statuses.count("paused") == 2
    d.dispatch()
    settle(d)
    d.dispatch()
    settle(d)
    assert [d.goals[i].status for i in ids] == ["done"] * 3


def test_resume_cap_is_three_then_clear_error(tmp_path):
    d = make(tmp_path, ["pause"] * 5, now=T0)
    a = d.submit("x", budget=5.0)
    t = T0
    for _ in range(3):
        d.dispatch()
        settle(d)
        assert d.goals[a.id].status == "paused"
        t += 24 * 3600
        d.clock_.t = t
    d.dispatch()
    settle(d)
    g = d.goals[a.id]
    assert g.resumed == 3 and g.status == "error" and g.finished
    assert "Continue" in g.error and "3 automatic resumes" in g.error
    assert [e["event"] for e in g.resume_log].count("resumed") == 3
    assert d.view(g)["continuation_active"] is False
    d.continue_goal(a.id)  # the documented way out works


def test_setting_off_ends_in_clear_error_and_never_silent(tmp_path):
    d = make(tmp_path, ["pause"], now=T0)
    assert d.options["auto_resume_after_usage_limit"] is True
    d.set_options({"auto_resume_after_usage_limit": False})
    a = d.submit("x")
    d.dispatch()
    settle(d)
    g = d.goals[a.id]
    assert g.status == "error" and "off" in g.error and "Continue" in g.error
    assert d.summary()["queue_paused_until"]  # window still blocks new goals


def test_no_progress_is_logged_and_counts(tmp_path):
    class Zero(Kern):
        def run(self, goal, history=""):
            return {"status": "paused", "answer": "", "spent_usd": 0.0, "verdict": None,
                    "pause_reason": MSG}
    d = make(tmp_path, [], now=T0)
    d.kernel_factory = lambda dd, g: Zero(dd, g)
    a = d.submit("x")
    d.dispatch()
    settle(d)
    d.clock_.t = at(5)
    d.dispatch()
    settle(d)
    g = d.goals[a.id]
    assert g.resumed == 1 and g.status == "paused"
    assert "no new progress" in g.resume_log[-1]["reason"]


def test_resume_is_logged_with_reason(tmp_path):
    d = make(tmp_path, ["pause"], now=T0)
    a = d.submit("x")
    d.dispatch()
    settle(d)
    d.clock_.t = at(5)
    d.dispatch()
    settle(d)
    log = d.view(d.goals[a.id])["resume_log"]
    assert [e["event"] for e in log] == ["limit_hit", "resumed"]
    assert "usage limit" in log[1]["reason"] and "same budget" in log[1]["reason"]


def test_safety_unchanged_resumed_goal_still_budget_limited(tmp_path):
    d = make(tmp_path, ["pause", "ok"], now=T0)
    a = d.submit("x", budget=1.0)
    d.dispatch()
    settle(d)
    d.clock_.t = at(5)
    seen = {}
    real = d._make_kernel
    d._make_kernel = lambda g: (seen.update(left=max(g.budget - g.prior_spent, 0.01)), real(g))[1]
    d.dispatch()
    settle(d)
    assert seen["left"] == pytest.approx(0.7) and d.goals[a.id].budget == 1.0


def test_safety_unchanged_over_budget_resumed_goal_ends_budget_exceeded(tmp_path):
    class Over(Kern):
        def run(self, goal, history=""):
            return {"status": "budget_exceeded", "answer": "[run stopped]",
                    "spent_usd": 0.9, "verdict": None}
    d = make(tmp_path, ["pause"], now=T0)
    a = d.submit("x", budget=1.0)
    d.dispatch()
    settle(d)
    d.kernel_factory = lambda dd, g: Over(dd, g)
    d.clock_.t = at(5)
    d.dispatch()
    settle(d)
    assert d.goals[a.id].status == "budget_exceeded"


def test_safety_unchanged_approval_gate_still_denies_when_resumed(tmp_path):
    # agentd builds kernels with approve=lambda _: False; resuming goes through the
    # same _make_kernel, so nothing is auto-approved.
    import inspect
    from agentic_os.daemon import Daemon
    src = inspect.getsource(Daemon._make_kernel)
    assert "approve=lambda _: False" in src
    assert "recovery" not in src


# -- external actions are never repeated by an automatic resume --------------------------

def test_is_external_action():
    assert recovery.is_external_action("linkedin_post")
    assert recovery.is_external_action("send_email")
    assert recovery.is_external_action("linkedin_profile")  # linkedin_* is always external
    assert recovery.is_external_action("slack_message")  # fail-closed: unknown = external
    assert not recovery.is_external_action("write_file")


def test_goal_that_posted_is_not_auto_resumed(tmp_path):
    class Posted(Kern):
        external_calls = {"linkedin_post"}
    d = make(tmp_path, ["pause"], now=T0)
    d.kernel_factory = lambda dd, g: (lambda k: k)(Posted(dd, g))
    a = d.submit("post it", budget=2.0)
    d.dispatch()
    settle(d)
    g = d.goals[a.id]
    assert g.status == "error" and g.external_actions == ["linkedin_post"]
    assert "Continue" in g.error and "linkedin_post" in g.error
    d.clock_.t = at(5)
    d.dispatch()
    settle(d)
    assert g.status == "error" and g.resumed == 0  # never re-queued by itself
    d.continue_goal(a.id)  # the user's explicit Continue is the way on


def test_goal_without_external_action_still_resumes(tmp_path):
    d = make(tmp_path, ["pause"], now=T0)
    a = d.submit("x")
    d.dispatch()
    settle(d)
    assert d.goals[a.id].status == "paused" and d.goals[a.id].external_actions == []


def test_resume_counter_and_spend_survive_restart_without_double_resume(tmp_path):
    d = make(tmp_path, ["pause", "pause"], now=T0)
    a = d.submit("x", budget=5.0)
    d.dispatch()
    settle(d)
    d.clock_.t = at(5)
    d.dispatch()
    settle(d)
    g = d.goals[a.id]
    assert g.status == "paused" and g.resumed == 1
    d2 = Daemon(tmp_path, backend="api", kernel_factory=Kern, learn=False, clock=d.clock_)
    d2.plan, d2.clock_, d2.options["max_parallel_goals"] = [], d.clock_, 2
    g2 = d2.goals[a.id]
    assert g2.status == "paused" and g2.resumed == 1  # not interrupted, cap not reset
    assert g2.prior_spent == pytest.approx(0.6) and g2.resume_ts
    d2.clock_.t = T0 + 30 * 3600  # past the next reset (Dec 11 01:42)
    d2.dispatch()
    settle(d2)
    assert g2.status == "done" and g2.resumed == 2 and len(d2.seen) == 1  # ran once
    d2.dispatch()
    settle(d2)
    assert len(d2.seen) == 1 and g2.resumed == 2


def test_resume_spending_counts_against_the_same_goal_budget(tmp_path):
    d = make(tmp_path, ["pause", "ok"], now=T0)
    a = d.submit("x", budget=1.0)
    d.dispatch()
    settle(d)
    d.clock_.t = at(5)
    d.dispatch()
    settle(d)
    g = d.goals[a.id]
    assert g.budget == 1.0 and g.spent_usd == pytest.approx(0.5)  # 0.3 before + 0.2 after
    assert g.resume_spent is None or g.resume_spent == pytest.approx(0.3)


def test_three_parked_one_slot_releases_exactly_one(tmp_path):
    """Code-level proof of the slot cap: 3 due parked goals, max_parallel 1, so exactly one
    is released ('resumed') and the other two stay 'paused' while it runs."""
    import threading
    d = make(tmp_path, ["pause", "pause", "pause"], now=T0, n=1)
    ids = []
    for t in "abc":
        ids.append(d.submit(t).id)
        d.dispatch()
        settle(d)
        d.clock_.t += 1
        d.queue_paused_until = None
    d.clock_.t = at(5)
    gate = threading.Event()
    d.barrier = gate
    d.dispatch()
    try:
        st = [d.goals[i].status for i in ids]
        events = [[e["event"] for e in d.goals[i].resume_log].count("resumed") for i in ids]
        assert st.count("paused") == 2 and st.count("running") == 1
        assert sum(events) == 1
    finally:
        gate.set()
        d.barrier = None
        settle(d)
