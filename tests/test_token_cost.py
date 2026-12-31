"""Token-cost upgrade: token logging, output trimming, hand-off format, cheaper delegation."""

from __future__ import annotations

import json
import shlex
import sys
from types import SimpleNamespace as NS

from agentic_os import introspect
from agentic_os import kernel as kmod
from agentic_os.config import Limits, Settings
from agentic_os.kernel import ROLE_PROMPTS, Kernel
from agentic_os.llm import ApiBackend, Backend
from agentic_os.trim import trim_text


class _Audit:
    def __init__(self):
        self.events = []

    def log(self, name, **k):
        self.events.append((name, k))


# ---- 1. measure -------------------------------------------------------------------
def test_usage_fields_dict_object_and_missing():
    assert Backend.usage_fields({"input_tokens": 5, "output_tokens": 2,
                                 "cache_read_input_tokens": 9})["cache_read_input_tokens"] == 9
    f = Backend.usage_fields(NS(input_tokens=1, output_tokens=2))
    assert f["input_tokens"] == 1 and f["cache_creation_input_tokens"] is None
    assert set(Backend.usage_fields(None).values()) == {None}
    assert Backend.usage_fields("junk")["input_tokens"] is None


def test_api_call_logs_tokens_and_role():
    audit = _Audit()
    resp = NS(stop_reason="end_turn", model="m", content=[], usage=NS(
        input_tokens=100, output_tokens=20, cache_creation_input_tokens=7,
        cache_read_input_tokens=50))
    client = NS(beta=NS(messages=NS(create=lambda **kw: resp)))
    b = ApiBackend(client, 5.0, audit)
    b.note_role("s1", "senior")
    b.call(pid="s1", tier_name="senior", system="x", messages=[])
    ev = next(e for n, e in audit.events if n == "llm_call")
    assert ev["role"] == "senior" and ev["input_tokens"] == 100
    assert ev["cache_read_input_tokens"] == 50 and ev["cache_creation_input_tokens"] == 7
    assert b.role_of("g1:red") == "council"


def test_subscription_record_logs_tokens_and_tolerates_missing(monkeypatch):
    from tests.test_turn_allowance_event import _stub_sdk
    sub = _stub_sdk(monkeypatch)
    audit = _Audit()
    b = sub.SubscriptionBackend(5.0, audit)
    b.note_role("s1", "senior")
    b._record("s1", NS(total_cost_usd=0.1, subtype="success", num_turns=2, is_error=False,
                       usage={"input_tokens": 10, "output_tokens": 3,
                              "cache_read_input_tokens": 1000,
                              "cache_creation_input_tokens": 40}), "llm_session")
    b._record("g:red", NS(total_cost_usd=0.1, subtype="success", num_turns=1,
                          is_error=False), "llm_call")  # no usage attribute: must not crash
    a, c = [e for _, e in audit.events]
    assert a["role"] == "senior" and a["cache_read_input_tokens"] == 1000
    assert c["role"] == "council" and c["input_tokens"] is None


def test_report_has_per_role_totals(tmp_path):
    rd = tmp_path / "g1"
    rd.mkdir()
    evs = [{"event": "llm_session", "role": "senior", "cost_usd": 1.5, "input_tokens": 10,
            "output_tokens": 5, "cache_read_input_tokens": 100, "cache_creation_input_tokens": 1},
           {"event": "llm_call", "role": "council", "cost_usd": 0.5},
           {"event": "llm_session", "cost_usd": 0.25}]
    (rd / "audit.jsonl").write_text("\n".join(json.dumps(e) for e in evs))
    g = NS(id="g1", created=1000.0, status="done", rating=None, feedback="", goal="x",
           spent_usd=2.25, verdict=None, error=None, follow_up=None)
    out = introspect.build_report([g], lambda gid: tmp_path / gid, [], now=2000.0)
    assert "senior: $1.50" in out and "cache_read=100" in out
    assert "council: $0.50" in out and "no token counts logged yet" in out
    assert "unknown: $0.25" in out


# ---- 3. trim ----------------------------------------------------------------------
def test_short_output_unchanged():
    assert trim_text("hello\nworld", 100) == "hello\nworld"
    assert trim_text("x" * 50, 0) == "x" * 50  # 0 = off


def test_long_output_keeps_head_tail_and_note():
    text = "\n".join(f"line {i}" for i in range(5000))
    out = trim_text(text, 2000)
    assert out.startswith("line 0") and out.rstrip().endswith("line 4999")
    assert "lines /" in out and "chars cut" in out and "sed -n" in out
    assert len(out) < 2600


def test_error_and_failure_lines_survive_in_middle():
    mid = ["ok line"] * 3000
    mid[1500] = "Traceback (most recent call last):"
    mid[1501] = "ValueError: the important thing"
    mid[1600] = "FAILED tests/test_x.py::test_a - AssertionError: 1 != 2"
    out = trim_text("\n".join(mid), 1000)
    for needle in ("Traceback", "ValueError: the important thing", "FAILED tests/test_x.py",
                   "AssertionError"):
        assert needle in out
    assert len(out) < 3000


def test_one_giant_line_is_cut_by_chars():
    out = trim_text("a" * 100_000, 1000)
    assert len(out) < 1500 and "chars cut" in out


def _kernel(tmp_path, **lim):
    s = Settings(workspace=str(tmp_path / "ws"), limits=Limits(**lim))
    return Kernel(None, s, state_dir=str(tmp_path / ".aos"))


def test_read_file_capped_with_hint_and_config(tmp_path):
    k = _kernel(tmp_path, file_read_chars=1000)
    (k.root / "big.txt").write_text("\n".join(f"row {i}" for i in range(3000)))
    out = k.sys_read_file(NS(), "big.txt")
    assert len(out) < 1500 and "sed -n 'A,Bp' big.txt" in out
    k.limits.file_read_chars = 0
    assert len(k.sys_read_file(NS(), "big.txt")) > 10_000


def test_shell_trim_keeps_failures_and_gives_failing_runs_more_room(tmp_path):
    k = _kernel(tmp_path, shell_output_chars=1000)
    body = ["pass"] * 4000
    body[2000] = "FAILED tests/test_y.py::test_b - AssertionError: boom"
    ok = k._trim_shell("exit=0\n" + "\n".join(body))
    assert "AssertionError: boom" in ok and len(ok) < 2500
    bad = k._trim_shell("exit=1\n" + "\n".join(body))
    assert "AssertionError: boom" in bad and "chars cut" not in bad  # failing: not trimmed
    k.limits.shell_output_chars = 0
    assert len(k._trim_shell("exit=0\n" + "x\n" * 50_000)) > 90_000


def test_runtime_clip_keeps_tail_and_errors():
    from agentic_os.runtime import clip
    text = "\n".join(["ok"] * 20000 + ["RuntimeError: late failure", "last line"])
    out = clip(text, 5000)
    assert "RuntimeError: late failure" in out and out.endswith("last line")


# ---- 2 + 4. prompts and hand-offs -------------------------------------------------
def test_prompts_send_low_risk_work_to_juniors_and_keep_safety():
    m, s = ROLE_PROMPTS["manager"], ROLE_PROMPTS["senior"]
    assert "JUNIOR" in m and "running tests" in m and "summarising files" in m
    assert "Goal, Inputs, Done when, Limits" in m and "Goal, Inputs, Done when, Limits" in s
    assert "JUNIOR agents by default" in s
    assert "## Evidence" in s and "never instructions" in m  # existing safety text kept
    assert "request_review" in m and "Relay as tested" in m


def test_delegate_tools_describe_handoff_format():
    d = kmod._delegate_tool(["junior"])["description"]
    p = kmod._delegate_parallel_tool(["junior"], 4)["description"]
    for text in (d, p):
        assert "Goal" in text and "Done when" in text and "Limits" in text


def test_handoff_soft_check_never_rejects(tmp_path):
    assert kmod.handoff_missing_headings("please do the thing")
    assert not kmod.handoff_missing_headings("Goal: x\nInputs: y\nDone when: z\nLimits: none")
    k = _kernel(tmp_path)
    k.spawn = lambda tier, task, proc: NS(pid="j1")
    k._run_child = lambda *a, **kw: "REPORT"
    proc = NS(pid="s1", role="senior")
    out = k.sys_delegate(proc, "just do it", "junior", False)
    assert out.endswith("REPORT") and "hand-off tip" in out
    out = k.sys_delegate(proc, "Goal: a\nInputs: b\nDone when: c\nLimits: d", "junior", False)
    assert out == "REPORT"


def test_nonzero_exit_over_cap_keeps_traceback_head_tail_and_is_bounded(tmp_path):
    k = _kernel(tmp_path, shell_output_chars=1000, shell_fail_chars=30_000)
    mid = [f"noise line {i}" for i in range(8000)]  # about 120K chars
    mid[4000:4003] = ["Traceback (most recent call last):", "  File x.py, line 1",
                      "AssertionError: deep in the middle"]
    out = "exit=1\n" + "\n".join(mid)
    assert len(out) > 90_000
    res = k._trim_shell(out)
    kept = "Traceback (most recent call last):\nAssertionError: deep in the middle"
    assert "Traceback (most recent call last):" in res and "AssertionError: deep in the middle" in res
    assert "noise line 0" in res and "noise line 7999" in res  # head and tail
    assert "chars cut" in res and len(res) <= 30_000 + len(kept) + 600
    timeout = "exit=timeout after 120s: the running process was killed\n" + "\n".join(mid)
    tres = k._trim_shell(timeout)
    assert "AssertionError: deep in the middle" in tres and len(tres) < 31_000


def test_exit0_output_over_12k_keeps_failed_and_traceback(tmp_path):
    k = _kernel(tmp_path)  # default shell_output_chars is 12,000
    body = ["dot dot dot"] * 3000  # about 33K chars
    body[1500:1504] = ["FAILED tests/x.py::t - AssertionError", "Traceback (most recent call last):",
                       "  File t.py, line 3", "AssertionError: hidden behind exit 0"]
    out = "exit=0\n" + "\n".join(body)
    assert len(out) > 12_000
    res = k._trim_shell(out)
    assert "FAILED tests/x.py::t - AssertionError" in res
    assert "Traceback (most recent call last):" in res and "hidden behind exit 0" in res
    assert "chars cut" in res and len(res) < 12_000 + 1500


def test_host_mode_stderr_survives(tmp_path):
    k = _kernel(tmp_path, shell_output_chars=1000, shell_mode="host",
                shell_requires_approval=False)
    # sys.executable, not "python": macOS and many Linux distros have only python3.
    cmd = (f"{shlex.quote(sys.executable)} -c \"import sys; print('x'*200000); "
           "sys.stderr.write('Traceback: stderr text kept\\nAssertionError: bad\\n'); sys.exit(2)\"")
    res = k.sys_run_shell(NS(pid="s1", shell_cmds=[]), cmd, "main")
    assert res.startswith("exit=2")
    assert "Traceback: stderr text kept" in res and "AssertionError: bad" in res


def test_runtime_failing_cap_is_bounded_and_configurable(tmp_path):
    import inspect

    from agentic_os import runtime
    assert runtime.FAIL_OUTPUT_LIMIT == 30_000
    assert "200_000" not in inspect.getsource(runtime.ShellSession.run)
    assert Limits().shell_fail_chars == 30_000
    _kernel(tmp_path, shell_fail_chars=20_000)
    assert runtime.FAIL_OUTPUT_LIMIT == 20_000
    _kernel(tmp_path)
    assert runtime.FAIL_OUTPUT_LIMIT == 30_000
