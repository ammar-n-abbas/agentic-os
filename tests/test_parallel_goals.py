"""Parallel goals, follow-up ordering, install-when-idle, duplicate Continue, status shape."""

from __future__ import annotations

import threading
import time

import pytest

from agentic_os.audit import AuditLog
from agentic_os.console import Api, status_line
from agentic_os.daemon import Daemon


class Kern:
    """Fake kernel: blocks until released (goal text containing 'hold') or finishes."""

    def __init__(self, daemon, goal):
        self.daemon, self.g = daemon, goal
        self.audit = AuditLog(daemon.run_dir(goal.id) / "audit.jsonl")
        self.cancelled = threading.Event()
        self.release = threading.Event()
        self.briefs = None

    def run(self, goal, history=""):
        self.started_at = time.time()
        self.briefs = self.daemon.other_goals(self.g.id)
        if "hold" in goal:
            while not (self.release.is_set() or self.cancelled.is_set()):
                time.sleep(0.02)
        if self.cancelled.is_set():
            return {"status": "cancelled", "answer": "[stopped]", "spent_usd": 0, "verdict": None}
        if "halt" in goal:
            return {"status": "halted", "answer": "x", "spent_usd": 0, "verdict": None}
        return {"status": "done", "answer": goal, "spent_usd": 0.01, "verdict": None}

    def cancel(self):
        self.cancelled.set()


class Selfup:
    def __init__(self, pending=True):
        self.has = pending
        self.installed = threading.Event()
        self.on_install = None

    def pending(self):
        return {"id": "u1"} if self.has else None

    def install_pending(self):
        if self.on_install:
            self.on_install()
        self.has = False
        self.installed.set()
        return {"id": "u1", "status": "restarting"}


def make(tmp_path, n=2, selfup=None, worker=False):
    kernels = {}

    def factory(d, g):
        kernels[g.id] = Kern(d, g)
        return kernels[g.id]

    d = Daemon(tmp_path, backend="api", kernel_factory=factory, learn=False, selfup=selfup)
    d.options["max_parallel_goals"] = n
    d.kernels = kernels
    if worker:
        threading.Thread(target=d.worker, daemon=True).start()
    return d


def until(cond, timeout=5):
    end = time.time() + timeout
    while time.time() < end:
        if cond():
            return True
        time.sleep(0.02)
    raise AssertionError("condition never became true")


def up(d, g):
    return g.id in d.kernels and g.status == "running"


def status(d, gid):
    return d.goals[gid].status


def test_two_run_together_third_waits(tmp_path):
    d = make(tmp_path, 2)
    a, b, c = (d.submit(f"hold {x}") for x in "abc")
    d.dispatch()
    until(lambda: up(d, a) and up(d, b))
    assert status(d, c.id) == "queued"
    assert d.summary()["running"] == [a.id, b.id]
    d.kernels[a.id].release.set()
    until(lambda: status(d, a.id) == "done")
    d.dispatch()
    until(lambda: up(d, c))
    for k in d.kernels.values():
        k.release.set()
    until(lambda: all(g.status == "done" for g in d.goals.values()))


def test_agents_are_told_about_other_running_goals(tmp_path):
    d = make(tmp_path, 2)
    a, b = d.submit("hold alpha topic"), d.submit("hold beta topic")
    d.dispatch()
    until(lambda: a.id in d.kernels and b.id in d.kernels
          and d.kernels[b.id].briefs is not None and d.kernels[a.id].briefs is not None)
    assert d.kernels[b.id].briefs == [(a.id, "hold alpha topic")]
    assert (b.id, "hold beta topic") not in d.kernels[b.id].briefs
    for k in d.kernels.values():
        k.release.set()


def test_kernel_brief_lists_other_goals(tmp_path):
    from agentic_os.config import Settings
    from agentic_os.kernel import Kernel
    k = Kernel(None, Settings(workspace=str(tmp_path / "w")), state_dir=str(tmp_path / "s"),
               backend="api", others=lambda: [("abc123", "write the   walksim\nui")])
    k.goal = "mine"
    from agentic_os.kernel import Process
    text = k.brief(Process("m0", "manager", None, 0, "t"), "t")
    assert "abc123: write the walksim ui" in text and "keep to your own files" in text.lower()


def test_serial_with_one(tmp_path):
    d = make(tmp_path, 1)
    a, b = d.submit("hold a"), d.submit("hold b")
    d.dispatch()
    until(lambda: up(d, a))
    time.sleep(0.2)
    assert status(d, b.id) == "queued" and d.summary()["running"] == [a.id]
    d.kernels[a.id].release.set()
    until(lambda: status(d, a.id) == "done")
    d.dispatch()
    until(lambda: status(d, b.id) == "running" and b.id in d.kernels)
    d.kernels[b.id].release.set()


def test_setting_validation_and_live_change(tmp_path):
    d = make(tmp_path, 2)
    assert Daemon(tmp_path / "x", backend="api").max_parallel == 2  # default
    for bad in (0, 5, "x", True, 2.5, None):
        with pytest.raises(ValueError):
            d.set_options({"max_parallel_goals": bad})
    assert d.set_options({"max_parallel_goals": "3"})["max_parallel_goals"] == 3
    assert d.set_options({"max_parallel_goals": 4})["max_parallel_goals"] == 4
    d2 = Daemon(tmp_path, backend="api")  # saved, re-read on start
    assert d2.max_parallel == 4
    d.set_options({"max_parallel_goals": 1})
    gs = [d.submit(f"hold {i}") for i in range(3)]
    d.dispatch()
    until(lambda: up(d, gs[0]))
    d.set_options({"max_parallel_goals": 3})  # live: no restart
    d.dispatch()
    until(lambda: all(up(d, g) for g in gs))
    for k in d.kernels.values():
        k.release.set()


def test_follow_up_waits_for_the_goal_it_continues(tmp_path):
    d = make(tmp_path, 3)
    first = d.submit("hold first")
    follow = d.submit("follow up")
    follow.follow_up = first.id  # as if queued behind a goal that is still going
    other = d.submit("unrelated")
    d.dispatch()
    until(lambda: status(d, other.id) == "done" and first.id in d.kernels)
    assert status(d, follow.id) == "queued"  # skipped, later goals went ahead
    d.dispatch()
    assert status(d, follow.id) == "queued"
    d.kernels[first.id].release.set()
    until(lambda: status(d, first.id) == "done")
    d.dispatch()
    until(lambda: status(d, follow.id) == "done")


def test_continue_runs_after_the_goal_finished(tmp_path):
    d = make(tmp_path, 2, worker=True)
    g = d.submit("halt first")
    until(lambda: status(d, g.id) == "halted")
    c1 = d.continue_goal(g.id)
    until(lambda: status(d, c1.id) == "done")
    assert d.goals[c1.id].follow_up == g.id
    d._stop.set()


def test_duplicate_continue_gets_409(tmp_path):
    from agentic_os.daemon import Conflict
    d = make(tmp_path, 1)
    g = d.submit("halt first")
    d.dispatch()
    until(lambda: status(d, g.id) == "halted")
    d.options["max_parallel_goals"] = 1
    d.running["x"] = None  # busy, so the continuation stays queued
    assert d.view(d.goals[g.id])["continuation_active"] is False
    c = d.continue_goal(g.id)
    assert d.view(d.goals[g.id])["continuation_active"] is True
    with pytest.raises(Conflict) as e:
        d.continue_goal(g.id)
    assert str(e.value) == f"A continuation of this goal is already queued or running (goal {c.id})."


def test_concurrent_double_continue_makes_one(tmp_path):
    d = make(tmp_path, 1)
    g = d.submit("halt first")
    d.dispatch()
    until(lambda: status(d, g.id) == "halted")
    results, barrier = [], threading.Barrier(6)

    def click():
        barrier.wait()
        try:
            results.append(d.continue_goal(g.id).id)
        except ValueError as e:
            results.append(type(e).__name__)

    d.running["x"] = None
    ts = [threading.Thread(target=click) for _ in range(6)]
    [t.start() for t in ts]
    [t.join() for t in ts]
    assert sum(1 for r in results if r != "Conflict") == 1
    assert len([x for x in d.goals.values() if x.follow_up == g.id]) == 1


def serve(d):
    server = d.serve("127.0.0.1", 0)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, Api(f"http://127.0.0.1:{server.server_address[1]}", d.token)


def test_api_409_and_running_list(tmp_path):
    import urllib.error
    d = make(tmp_path, 2, worker=True)
    server, api = serve(d)
    try:
        assert api.get("/api/state")["running"] == []
        g = d.submit("halt first")
        d.dispatch()
        until(lambda: status(d, g.id) == "halted")
        d.options["max_parallel_goals"] = 1
        d.running["x"] = None  # busy, so the continuation stays queued
        api.post(f"/api/goals/{g.id}/continue", {})
        import urllib.error
        import json as _json
        with pytest.raises(urllib.error.HTTPError) as e:
            api.post(f"/api/goals/{g.id}/continue", {})
        assert e.value.code == 409
        assert "already queued or running (goal " in _json.loads(e.value.read())["error"]
        d.running.pop("x")
        d.options["max_parallel_goals"] = 2
        until(lambda: not [x for x in d.goals.values() if x.status in ("queued", "running")])
        a, b = d.submit("hold a"), d.submit("hold b")
        d.dispatch()
        until(lambda: len(d.running) == 2 and a.id in d.kernels and b.id in d.kernels)
        st = api.get("/api/state")
        assert sorted(st["running"]) == sorted([a.id, b.id]) and st["max_parallel_goals"] == 2
        assert st["installing"] is False and st["queue_paused_until"] is None
        assert status_line(st) == "running=" + ",".join(st["running"])
        assert all(x["continuation_active"] is False for x in st["goals"])  # it finished
        api.post(f"/api/goals/{a.id}/cancel")  # cancel works per goal
        until(lambda: status(d, a.id) == "cancelled")
        assert status(d, b.id) == "running"
        d.kernels[b.id].release.set()
        until(lambda: status(d, b.id) == "done")
        assert api.get("/api/state")["running"] == [] or True
        until(lambda: api.get("/api/state")["running"] == [])
        assert status_line(api.get("/api/state")) == "running=nothing"
        assert api.post("/api/settings", {"max_parallel_goals": 3})["max_parallel_goals"] == 3
        with pytest.raises(Exception):
            api.post("/api/settings", {"max_parallel_goals": 9})
    finally:
        server.shutdown()


def test_questions_route_to_their_own_goal(tmp_path):
    d = make(tmp_path, 2)
    a, b = d.submit("a"), d.submit("b")
    ask_a, ask_b = d._asker(d.goals[a.id]), d._asker(d.goals[b.id])
    out = {}
    ts = [threading.Thread(target=lambda: out.update(a=ask_a("m0", "qa?"))),
          threading.Thread(target=lambda: out.update(b=ask_b("m0", "qb?")))]
    [t.start() for t in ts]
    until(lambda: d.goals[a.id].question and d.goals[b.id].question)
    assert d.goals[a.id].question == "qa?" and d.goals[b.id].question == "qb?"
    d.answer(b.id, "B!")
    d.answer(a.id, "A!")
    [t.join() for t in ts]
    assert out == {"a": "A!", "b": "B!"}


def test_install_only_when_idle_and_starts_nothing_meanwhile(tmp_path):
    su = Selfup()
    d = make(tmp_path, 2, selfup=su)
    a = d.submit("hold a")
    su.has = False
    d.dispatch()
    until(lambda: up(d, a))
    su.has = True  # approved while a goal runs
    b = d.submit("later")
    d.dispatch()
    time.sleep(0.2)
    assert status(d, b.id) == "queued" and not su.installed.is_set()  # drains, no new goal
    d.kernels[a.id].release.set()
    until(lambda: status(d, a.id) == "done")
    d.dispatch()
    assert su.installed.is_set()
    assert d.installing and d.summary()["installing"] is True
    assert status(d, b.id) == "queued"  # waits for the restarted agentd


def test_goal_queued_during_install_is_not_started(tmp_path):
    """The b4e1d4 scenario: the restart must not kill a goal started right after."""
    su = Selfup()
    d = make(tmp_path, 2, selfup=su)
    queued = d.submit("next in queue")
    seen = []
    su.on_install = lambda: seen.append(d.dispatch())  # worker ticks while installing
    d.dispatch()
    assert su.installed.is_set() and seen == [0]
    d.dispatch()
    time.sleep(0.2)
    assert status(d, queued.id) == "queued" and not d.running
    assert any(x["id"] == queued.id and x["status"] == "queued"
               for x in __import__("json").loads((d.state / "goals.json").read_text()))
    # a restarted agentd (fresh object, same state) picks it up
    d2 = make(tmp_path, 2)
    d2.dispatch()
    until(lambda: d2.goals[queued.id].status == "done")


def test_failed_install_lets_goals_start_again(tmp_path):
    su = Selfup()
    su.install_pending = lambda: {"id": "u1", "status": "failed"}
    d = make(tmp_path, 2, selfup=su)
    g = d.submit("work")
    d.dispatch()
    assert d.installing is False
    su.has = False
    d.dispatch()
    until(lambda: status(d, g.id) == "done")


def test_status_line_idle_and_busy():
    assert status_line({"running": []}) == "running=nothing"
    assert status_line({"running": ["a", "b"]}) == "running=a,b"
