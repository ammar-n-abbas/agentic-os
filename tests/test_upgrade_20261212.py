# ruff: noqa: F811
"""Upgrade 20261212: request_review floor via the syscall path, evidence rule only when
expected, resumed goals first in the queue."""
from __future__ import annotations

import pytest

from agentic_os import council as council_mod
from agentic_os.config import HATS
from agentic_os.council import Council
from tests.test_kernel import settings  # noqa: F401
from tests.test_parallel_goals import make, status, until, up
from tests.test_review_floor_extra import _count
from tests.test_review_levels import kern, proc

# ---- fix 1: request_review through the real dispatcher (syscall) -------------------


@pytest.mark.parametrize("asked", ["light", "auto", "bogus", None])
def test_syscall_request_review_floor_gives_full(settings, tmp_path, asked):
    k, _ = kern(settings, tmp_path)
    calls = _count(k)
    args = {"task": "t", "work": "w"}
    if asked is not None:
        args["review_level"] = asked
    k.syscall(proc(k, "senior", files=["agentic-os/agentic_os/x.py"]), "request_review", args)
    k.syscall(proc(k, "senior", files=["out/report.html"]), "request_review", args)
    k.external_calls.add("linkedin_post")
    k.syscall(proc(k, "senior"), "request_review", args)
    assert calls == ["full"] * 3


def test_syscall_request_review_plain_light_and_full_never_lowered(settings, tmp_path):
    k, _ = kern(settings, tmp_path)
    calls = _count(k)
    k.syscall(proc(k, "senior"), "request_review", {"task": "t", "work": "w"})
    k.syscall(proc(k, "senior"), "request_review",
              {"task": "t", "work": "w", "review_level": "light"})
    k.syscall(proc(k, "senior"), "request_review",
              {"task": "t", "work": "w", "review_level": "full"})
    k.syscall(proc(k, "senior", files=["agentic-os/a.py"]), "request_review",
              {"task": "t", "work": "w", "review_level": "full"})
    assert calls == ["light", "light", "full", "full"]


# ---- fix 2: the White hat's evidence rule only when evidence was expected -----------

class _B:
    def __init__(self):
        self.systems = {}

    def structured(self, *, pid, tier_name, system, prompt, output_format):
        self.systems[pid.split(":")[-1]] = system + prompt  # hat text now follows the dossier
        props = output_format["schema"]["properties"] if "schema" in output_format else {}
        if "decision" in props:
            return {"decision": "approve", "summary": "ok", "required_changes": []}
        return {"score": 7, "observations": [], "must_fix": []}


def _white(work):
    b = _B()
    Council(b, HATS).review("p", "task", work)
    return b.systems["white"]


def test_white_lens_has_no_evidence_rule_without_kernel_check():
    s = _white("<report>a plan, no files</report>")
    assert council_mod.EVIDENCE_RULE not in s
    assert "Evidence not expected" in s
    assert "missing or invalid evidence block" not in " ".join(h.lens for h in HATS)


def test_white_lens_keeps_evidence_rule_with_kernel_check():
    s = _white('<report>r</report>\n<kernel_check evidence_block=missing deliverable=none/>')
    assert council_mod.EVIDENCE_RULE in s and "Evidence not expected" not in s


def test_other_hats_never_get_the_evidence_rule():
    b = _B()
    Council(b, HATS).review("p", "t", "<kernel_check evidence_block=valid/>")
    assert all(council_mod.EVIDENCE_RULE not in v for c, v in b.systems.items() if c != "white")


def test_kernel_dossier_marks_expected_only_after_evidence_check(settings, tmp_path):
    k, _ = kern(settings, tmp_path)
    p = proc(k, "senior")
    assert not council_mod.evidence_expected(k.dossier(p, "a plan"))
    p.kernel_check = '<kernel_check evidence_block=valid deliverable=none/>'
    assert council_mod.evidence_expected(k.dossier(p, "report"))


# ---- fix 3: goals resumed after a usage limit start before newer queued goals -------

@pytest.mark.parametrize("n", [1, 2])
def test_resumed_goal_starts_before_newer_queued(tmp_path, n):
    d = make(tmp_path, n)
    holders = [d.submit(f"hold h{i}") for i in range(n)]
    d.dispatch()
    until(lambda: all(up(d, h) for h in holders))
    resumed = d.submit("hold resumed")
    newer = [d.submit("hold new1"), d.submit("hold new2")]
    resumed.created = newer[1].created + 10  # created last, so oldest-first would lose
    resumed.resumed = 1
    d.dispatch()
    assert status(d, resumed.id) == "queued"
    d.kernels[holders[0].id].release.set()
    until(lambda: status(d, holders[0].id) == "done")
    d.dispatch()
    until(lambda: status(d, resumed.id) == "running")
    assert all(status(d, g.id) == "queued" for g in newer)
    assert len(d.running) <= n
    d.dispatch()
    assert len(d.running) <= n
    for g in holders + [resumed]:
        k = d.kernels.get(g.id)
        if k:
            k.release.set()


def test_parked_goal_released_then_first_when_slot_frees(tmp_path):
    d = make(tmp_path, 1)
    a = d.submit("hold a")
    d.dispatch()
    until(lambda: up(d, a))
    parked = d.submit("hold parked")
    newer = d.submit("hold newer")
    parked.status, parked.resume_ts, parked.resume_at = "paused", 0.0, None
    parked.created = newer.created + 10
    d.dispatch()  # no free slot: stays parked, takes none
    assert status(d, parked.id) == "paused" and len(d.running) == 1
    d.kernels[a.id].release.set()
    until(lambda: status(d, a.id) == "done")
    d.dispatch()
    until(lambda: status(d, parked.id) == "running")
    assert status(d, newer.id) == "queued" and len(d.running) == 1
    until(lambda: parked.id in d.kernels)
    d.kernels[parked.id].release.set()


def test_without_resumed_goals_order_is_unchanged(tmp_path):
    d = make(tmp_path, 1)
    a = d.submit("hold a")
    d.dispatch()
    until(lambda: up(d, a))
    b, c = d.submit("hold b"), d.submit("hold c")
    d.kernels[a.id].release.set()
    until(lambda: status(d, a.id) == "done")
    d.dispatch()
    until(lambda: status(d, b.id) == "running")
    assert status(d, c.id) == "queued"
    until(lambda: b.id in d.kernels)
    d.kernels[b.id].release.set()


# ---- audit events the last upgrade could not be verified by ---------------------------

def _events(k, name):
    import json
    path = k.audit.path if hasattr(k.audit, "path") else None
    if path is None:
        return []
    return [e for e in map(json.loads, open(path)) if e.get("event") == name
            or e.get("kind") == name]


def test_floor_applied_logged_when_auto_is_raised(settings, tmp_path):
    k, _ = kern(settings, tmp_path)
    logged = []
    k.audit.log = lambda name, **kw: logged.append((name, kw))
    assert k.review_level(proc(k, "senior", files=["out/a.txt"]), "auto") == "full"
    assert any(n == "review_level_floor_applied" and kw["asked"] == "auto"
               for n, kw in logged)


def test_api_backend_grants_fresh_turn_allowance_per_call():
    from types import SimpleNamespace as NS

    from agentic_os.kernel import Process
    from agentic_os.llm import ApiBackend
    b = ApiBackend.__new__(ApiBackend)
    seen = []

    class R:
        stop_reason, content = "end_turn", [NS(type="text", text="done")]
    b.call = lambda **kw: R
    log = []
    k = NS(limits=NS(max_turns_per_agent=5), tools_for=lambda p: [],
           system_prompt=lambda p: "s", audit=NS(log=lambda n, **kw: log.append((n, kw))))
    p = Process(pid="x1", role="senior", parent=None, depth=1, task="t")
    p.turns = 40  # used up in earlier calls: the old code returned "turn limit" at once
    assert b.run_agent(k, p, "go") == "done" and p.status == "done" and p.turns == 41
    assert log[0][0] == "turn_allowance" and log[0][1]["granted"] == 5
    seen.append(1)


def test_budget_gate_event_logged_when_it_does_not_trip(settings, tmp_path):
    from tests.test_review_levels import _gate_run
    _gate_run(settings, tmp_path, 0.99)  # spent 75% < 99%: gate passes, event still written
    blob = "".join(p.read_text() for p in (tmp_path / ".aos").rglob("*.jsonl"))
    assert '"budget_gate"' in blob and '"tripped": false' in blob
