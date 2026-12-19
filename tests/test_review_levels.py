# ruff: noqa: F811
"""WP-2: skip/light/full review levels, the floor, raise-only, the budget gate."""

from __future__ import annotations

import json

import pytest

from agentic_os.council import Council
from agentic_os.kernel import Process
from tests.test_kernel import FakeClient, make_kernel, settings, text, tool  # noqa: F401

APPROVE = {"decision": "approve", "summary": "ok", "required_changes": []}
REVISE = {"decision": "revise", "summary": "fix it", "required_changes": ["do x"]}
EVID = "\n\n## Evidence\nDELIVERABLE: none\nCLAIM c1: did it\nNOT VERIFIED c1: no\n"


def kern(settings, tmp_path, scripts=None, verdicts=()):
    client = FakeClient(scripts or {}, list(verdicts))
    return make_kernel(client, settings, tmp_path), client


def proc(k, role="junior", files=(), cmds=(), report="short", children=()):
    p = Process(pid="x1", role=role, parent=None, depth=1, task="t")
    p.files_written, p.shell_cmds, p.report = set(files), list(cmds), report
    p.children = list(children)
    return p


def n_council(client):
    return sum(1 for c in client.calls if c.get("output_config", {}).get("format"))


@pytest.mark.parametrize("role,files,report,final,expected", [
    ("junior", [], "short", False, "skip"),
    ("junior", [], "x" * 700, False, "light"),
    ("junior", [".scratch/a.txt"], "short", False, "light"),
    ("junior", ["out/a.txt"], "short", False, "full"),
    ("senior", [], "short", False, "full"),
    ("manager", [], "answer", True, "light"),
    ("manager", [], "answer", False, "full"),
    ("manager", ["out/a.txt"], "answer", True, "full"),
])
def test_level_table(settings, tmp_path, role, files, report, final, expected):
    k, _ = kern(settings, tmp_path)
    assert k.review_level(proc(k, role, files, report=report), final=final) == expected


def test_manager_with_children_is_full(settings, tmp_path):
    k, _ = kern(settings, tmp_path)
    assert k.review_level(proc(k, "manager", children=["s1"]), final=True) == "full"


@pytest.mark.parametrize("kw", [
    {"files": ["agentic-os/agentic_os/x.py"]},
    {"files": ["agentic_os/x.py"]},
    {"cmds": ["sed -i s/a/b/ agentic-os/foo.py"]},
    {"files": ["docs/report.md"]},
])
def test_floor_full(settings, tmp_path, kw):
    k, _ = kern(settings, tmp_path)
    assert k.review_level(proc(k, **kw)) == "full"


@pytest.mark.parametrize("name", ["linkedin_post", "propose_upgrade", "send_mail"])
def test_floor_external(settings, tmp_path, name):
    k, _ = kern(settings, tmp_path)
    k.external_calls.add(name)
    assert k.review_level(proc(k)) == "full"
    assert k.review_level(proc(k, "manager"), final=True) == "full"


def test_classifier_error_is_full(settings, tmp_path):
    k, _ = kern(settings, tmp_path)
    p = proc(k)
    p.files_written = None  # makes the classifier raise
    assert k.review_level(p) == "full"


def test_manager_level_only_raises(settings, tmp_path):
    k, _ = kern(settings, tmp_path)
    assert k.review_level(proc(k), "light") == "light"
    assert k.review_level(proc(k), "full") == "full"
    assert k.review_level(proc(k, files=["agentic-os/a.py"]), "light") == "full"
    assert k.review_level(proc(k, "senior"), "light") == "full"
    assert k.review_level(proc(k), "bogus") == "skip"


def test_light_review_off_always_full(settings, tmp_path):
    k, _ = kern(settings, tmp_path)
    k.limits.light_review = False
    assert k.review_level(proc(k)) == "full"


def _junior_run(settings, tmp_path, verdicts, level="light", scripts=None):
    settings.review_final_answer = False
    k, client = kern(settings, tmp_path, scripts or {
        "claude-opus-5-5": [tool("delegate", task="think", tier="junior", review=True,
                                 review_level=level), text("done")],
        "claude-haiku-5-5": [text("answer" + EVID)] * 3,
    }, verdicts)
    return k, client, k.run("go")


def test_light_one_call_full_six(settings, tmp_path):
    _k, client, _ = _junior_run(settings, tmp_path, [APPROVE], "light")
    assert n_council(client) == 1
    _k, client, _ = _junior_run(settings, tmp_path / "b", [APPROVE], "full")
    assert n_council(client) == 6


def test_skip_no_council(settings, tmp_path):
    _k, client, _ = _junior_run(settings, tmp_path, [], "auto")
    assert n_council(client) == 0


def test_light_off_restores_six(settings, tmp_path):
    settings.limits.light_review = False
    _k, client, _ = _junior_run(settings, tmp_path, [APPROVE], "auto")
    assert n_council(client) == 6


def test_empty_light_verdict_never_approves(settings, tmp_path):
    client = FakeClient({}, [{"decision": "approve", "summary": "", "required_changes": []}])
    c = Council(make_kernel(client, settings, tmp_path).backend)
    # approve with empty summary is fine; revise with nothing is not
    client.verdicts = [{"decision": "revise", "summary": "", "required_changes": []}] * 2
    v1 = c.review_light("p", "t", "w")
    v2 = c.review_light("p", "t", "w")
    assert (v1.decision, v2.decision) == ("revise", "reject")
    assert len(client.calls) == 2
    client.verdicts = [{"bogus": 1}]  # malformed
    assert c.review_light("q", "t", "w").decision != "approve"


def test_light_revise_escalates_to_full(settings, tmp_path):
    _k, client, _ = _junior_run(settings, tmp_path, [REVISE, APPROVE], "light")
    assert n_council(client) == 1 + 6


def test_final_review_light_and_switch(settings, tmp_path):
    settings.review_final_answer = True
    k, client = kern(settings, tmp_path, {"claude-opus-5-5": [text("hi" + EVID)]}, [APPROVE])
    k.run("hello")
    assert n_council(client) == 1
    settings.review_final_answer = False
    k, client = kern(settings, tmp_path / "b", {"claude-opus-5-5": [text("hi")]}, [])
    k.run("hello")
    assert n_council(client) == 0


def _gate_run(settings, tmp_path, frac):
    settings.limits.budget_gate_frac = frac
    settings.review_final_answer = False
    k, client = kern(settings, tmp_path, {
        "claude-opus-5-5": [tool("delegate", task="t", tier="junior", review=True,
                                 review_level="light"), text("done")],
        "claude-haiku-5-5": [text("answer" + EVID)] * 3,
    }, [REVISE, APPROVE])
    k.backend.spent_usd = 1.5  # 75% of the default $2 cap
    return k, client, k.run("go")


def test_budget_gate_blocks_new_round(settings, tmp_path):
    k, client, _res = _gate_run(settings, tmp_path, 0.6)
    assert n_council(client) == 1
    events = (tmp_path / ".aos").rglob("*.jsonl")
    blob = "".join(p.read_text() for p in events)
    assert "verify_skipped_budget" in blob
    j = next(p for p in k.procs.values() if p.role == "junior")
    assert "Budget gate: no further review rounds" in j.report and "do x" in j.report


def test_budget_gate_off_restores(settings, tmp_path):
    _k, client, _res = _gate_run(settings, tmp_path, 0)
    assert n_council(client) == 1 + 6


def test_budget_warning_text():
    import inspect

    from agentic_os import kernel
    src = " ".join(inspect.getsource(kernel.Kernel.syscall).replace('"', " ").split())
    assert "Past 60% of budget do not start new verification rounds" in src


def test_manual_note():
    from agentic_os.manual import MANUAL
    assert any(m["key"] == "aos:review-levels" for m in MANUAL)
    assert json  # keep import used
