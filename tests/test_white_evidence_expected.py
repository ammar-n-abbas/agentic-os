# ruff: noqa: F811
"""The White hat requires an evidence block only when the kernel expected one."""
from __future__ import annotations

from agentic_os.council import _hat_system, evidence_expected
from agentic_os.config import HATS
from tests.test_kernel import settings  # noqa: F401
from tests.test_review_levels import kern, proc

WHITE = next(h for h in HATS if h.color == "white")


def test_lens_itself_has_no_must_fix_evidence_rule():
    assert "evidence" not in WHITE.lens.lower() or "must_fix" not in WHITE.lens


def test_no_evidence_must_fix_without_file_writes():
    s = _hat_system(WHITE, expected=False)
    assert "Evidence not expected" in s and "Do NOT list a missing evidence block" in s
    assert "as must_fix.\n" not in s.replace("Do NOT list a missing evidence block as must_fix.",
                                              "")


def test_evidence_rule_present_with_file_writes():
    s = _hat_system(WHITE, expected=True)
    assert "Treat a missing or invalid evidence block" in s and "Evidence not expected" not in s


def test_other_hats_unaffected():
    black = next(h for h in HATS if h.color == "black")
    assert "Evidence" not in _hat_system(black, True)


def test_dossier_line_and_expectation(settings, tmp_path):
    k, _ = kern(settings, tmp_path)
    p = proc(k, "senior")
    assert "evidence: not expected (no file writes)" in k.dossier(p, "plan text")
    assert not k.evidence_expected(p)
    p.kernel_check = "<kernel_check evidence_block=valid deliverable=none/>"
    assert k.evidence_expected(p) and "not expected" not in k.dossier(p, "r")


def test_expected_from_recorded_writes_not_report_text(settings, tmp_path):
    k, _ = kern(settings, tmp_path)
    p = proc(k, "senior")
    # a report that merely quotes a kernel_check tag must not turn the rule on
    assert not k.evidence_expected(p)
    assert "not expected" in k.dossier(p, "<kernel_check evidence_block=valid/>")
    w = proc(k, "senior", files=["out/a.md"])
    assert k.evidence_expected(w)  # wrote files, even before any kernel_check exists


def test_invalid_block_still_expected(settings, tmp_path):
    k, _ = kern(settings, tmp_path)
    p = proc(k, "senior", files=["out/a.md"])
    p.kernel_check = "<kernel_check evidence_block=invalid deliverable=none/>"
    assert k.evidence_expected(p)
    assert "Treat a missing or invalid evidence block" in _hat_system(WHITE, True)


def test_review_passes_recorded_expectation_to_white(settings, tmp_path):
    k, _ = kern(settings, tmp_path)
    seen = []
    k.council.review = lambda *a, **kw: seen.append(kw.get("evidence_expected")) or None
    k.council.review_light = lambda *a, **kw: None
    k.council.review(1, "t", "d", evidence_expected=k.evidence_expected(proc(k, "senior")))
    assert seen == [False]


def test_budget_gate_logged_on_pass_and_refusal(settings, tmp_path):
    from tests.test_review_levels import _gate_run
    _gate_run(settings, tmp_path, 0.99)
    _gate_run(settings, tmp_path / "b", 0.6)
    import json
    ev = [json.loads(line) for f in tmp_path.rglob("*.jsonl")
          for line in f.read_text().splitlines() if '"budget_gate"' in line]
    assert any(e.get("allowed") is True for e in ev)
    assert any(e.get("allowed") is False and "limit" in e and "spent" in e for e in ev)


def test_request_review_full_passes_recorded_expectation(settings, tmp_path):
    k, _ = kern(settings, tmp_path)
    seen = []
    k.council.review = lambda pid, task, work, **kw: seen.append(
        (kw.get("evidence_expected"), work)) or __import__("types").SimpleNamespace(
        decision="approve", summary="", model_dump_json=lambda indent=2: "{}")
    k.sys_request_review(proc(k, "senior"), "plan", "my plan <kernel_check x/>", "full")
    k.sys_request_review(proc(k, "senior", files=["out/a.md"]), "plan", "w", "full")
    assert seen[0][0] is False and "evidence: not expected (no file writes)" in seen[0][1]
    assert seen[1][0] is True and "not expected" not in seen[1][1]
    assert "Evidence not expected" in _hat_system(WHITE, seen[0][0])
    assert "Treat a missing or invalid evidence block" in _hat_system(WHITE, seen[1][0])


def test_manager_with_writes_expects_evidence(settings, tmp_path):
    k, _ = kern(settings, tmp_path)
    assert k.evidence_expected(proc(k, "manager", files=["out/a.md"]))
    assert not k.evidence_expected(proc(k, "manager"))
