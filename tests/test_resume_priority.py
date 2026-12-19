"""Goals resumed after a usage limit start before newer queued goals, within max_parallel."""

from __future__ import annotations

import pytest

from tests.test_usage_limit import make, utc

T0 = utc(2026, 12, 10, 0, 0).timestamp()
LATE = utc(2026, 12, 10, 5, 0).timestamp()


def _setup(tmp_path, n, running, newer):
    d = make(tmp_path, [], now=T0, n=n)
    a = d.submit("old paused goal")
    a.status, a.resume_ts, a.resume_at = "paused", T0 + 10, "x"
    d.clock_.t = LATE
    for i in range(running):
        d.running[f"fake{i}"] = None
    ids = [d.submit(f"newer {i}").id for i in range(newer)]
    for i in ids:
        d.goals[i].created = LATE  # newer than the parked goal
    a.created = T0
    return d, a, ids


@pytest.mark.parametrize("n", [1, 2])
def test_resumed_goal_starts_before_newer_queued(tmp_path, n):
    d, a, newer = _setup(tmp_path, n, n - 1, 3)  # one slot is free
    g = d._next()
    assert g is a and a.status == "running" and a.resumed == 1
    assert len(d.running) == n
    assert d._next() is None  # never above max_parallel_goals
    assert all(d.goals[i].status == "queued" for i in newer)


def test_no_free_slot_nothing_released(tmp_path):
    d, a, newer = _setup(tmp_path, 2, 2, 2)
    assert d._next() is None and a.status == "paused"


def test_queue_pause_still_blocks_and_paused_takes_no_slot(tmp_path):
    d, a, newer = _setup(tmp_path, 1, 0, 1)
    d.queue_paused_until = LATE + 100
    assert d._next() is None and a.status == "paused"
    d.queue_paused_until = None
    assert d._next() is a


def test_nothing_released_or_started_while_install_waits(tmp_path):
    d, a, newer = _setup(tmp_path, 2, 0, 1)
    d.installing, d._installing_since = True, LATE
    assert d._next() is None and a.status == "paused"
    d.installing = False
    d.selfup = type("S", (), {"pending": lambda self: {"x": 1}})()
    assert d._next() is None and a.status == "paused"
    assert d.goals[newer[0]].status == "queued"


def test_resumed_continuation_still_waits_for_its_parent(tmp_path):
    d, a, newer = _setup(tmp_path, 2, 0, 1)
    parent = d.submit("parent")
    parent.status = "running"
    a.follow_up = parent.id
    g = d._next()
    assert g is not a and g is not None and a.status == "queued"  # a waits; others may start


def test_three_parked_plus_newer_queued_one_slot(tmp_path):
    """max_parallel 1, three due parked goals and one newer queued goal: exactly one parked
    goal is released and held running, two stay 'paused', the newer goal has not started."""
    import threading

    from tests.test_recovery import at, settle
    d = make(tmp_path, ["pause", "pause", "pause", "ok"], now=T0, n=1)
    ids = []
    for t in "abc":
        ids.append(d.submit(t).id)
        d.dispatch()
        settle(d)
        d.clock_.t += 1
        d.queue_paused_until = None
    d.clock_.t = at(5)
    newer = d.submit("newer queued goal")
    newer.created = d.clock_.t + 1
    gate = threading.Event()
    d.barrier = gate
    d.dispatch()
    try:
        st = [d.goals[i].status for i in ids]
        assert st.count("paused") == 2 and st.count("running") == 1
        resumed = [i for i in ids if any(e["event"] == "resumed" for e in d.goals[i].resume_log)]
        assert len(resumed) == 1 and d.goals[resumed[0]].status == "running"
        assert d.goals[newer.id].status == "queued"
    finally:
        gate.set()
        d.barrier = None
        settle(d)
