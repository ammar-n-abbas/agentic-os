"""Offline tests for the subscription backend: SDK options, the fail-closed init
check, malformed structured output and council escalation. `query` is faked."""

from __future__ import annotations

import json
from types import SimpleNamespace as NS

import pytest



def _install_stub_sdk():
    """Minimal stand-in for claude_agent_sdk, so these security tests always run
    (the real package is 187 MB and may be absent). Only what subscription.py
    imports, shaped like the real classes."""
    import sys
    import types
    from dataclasses import dataclass, field
    from typing import Any

    @dataclass
    class SystemMessage:
        subtype: str
        data: dict

    @dataclass
    class TextBlock:
        text: str

    @dataclass
    class ToolUseBlock:
        id: str
        name: str
        input: dict

    @dataclass
    class AssistantMessage:
        content: list
        model: str

    @dataclass
    class ResultMessage:
        subtype: str
        duration_ms: int
        duration_api_ms: int
        is_error: bool
        num_turns: int
        session_id: str
        total_cost_usd: float | None = None
        result: str | None = None
        structured_output: Any = None
        errors: list | None = None

    @dataclass
    class ClaudeAgentOptions:
        allowed_tools: list = field(default_factory=list)
        disallowed_tools: list = field(default_factory=list)
        tools: Any = None
        mcp_servers: Any = field(default_factory=dict)
        strict_mcp_config: bool = False
        setting_sources: Any = None
        env: dict = field(default_factory=dict)
        permission_mode: Any = None
        system_prompt: Any = None
        model: Any = None
        effort: Any = None
        max_budget_usd: Any = None
        max_turns: Any = None
        resume: Any = None
        cwd: Any = None
        output_format: Any = None

    mod = types.ModuleType("claude_agent_sdk")
    mod.__dict__.update(
        SystemMessage=SystemMessage, TextBlock=TextBlock, ToolUseBlock=ToolUseBlock,
        AssistantMessage=AssistantMessage, ResultMessage=ResultMessage,
        ClaudeAgentOptions=ClaudeAgentOptions,
        create_sdk_mcp_server=lambda name, tools: {"type": "sdk", "name": name,
                                                   "tools": tools},
        tool=lambda name, desc, schema: (lambda fn: NS(name=name, handler=fn)),
        query=None, STUB=True)
    return mod  # installed per test by the _sdk fixture, never at import time


sdk = sub = None  # set per test by the _sdk fixture


@pytest.fixture(autouse=True)
def _sdk(monkeypatch):
    """Use the real SDK if installed, else the stub; undone after each test."""
    import importlib
    import sys

    import agentic_os
    global sdk, sub
    try:
        import claude_agent_sdk as real
        stub = real
    except ImportError:
        stub = _install_stub_sdk()
        monkeypatch.setitem(sys.modules, "claude_agent_sdk", stub)
    monkeypatch.delitem(sys.modules, "agentic_os.subscription", raising=False)
    mod = importlib.import_module("agentic_os.subscription")
    monkeypatch.setitem(sys.modules, "agentic_os.subscription", mod)
    monkeypatch.setattr(agentic_os, "subscription", mod, raising=False)
    monkeypatch.setattr(sys.modules[__name__], "sdk", stub)
    monkeypatch.setattr(sys.modules[__name__], "sub", mod)


from agentic_os.audit import AuditLog
from agentic_os.council import Council, StructuredOutputError
from agentic_os.llm import BudgetExceeded, RunHalted

LEAK = "mcp__claude_ai_Claude_Docs__delete"


def init_msg(tools, servers=("aos",)):
    """Shaped like the CLI's system/init frame (SystemInitData)."""
    return sdk.SystemMessage("init", {
        "type": "system", "subtype": "init", "session_id": "s1", "tools": list(tools),
        "mcp_servers": [{"name": n, "status": "connected"} for n in servers],
        "model": "m", "permissionMode": "dontAsk", "slash_commands": [], "skills": [],
        "plugins": []})


def result(**kw):
    base = dict(subtype="success", duration_ms=1, duration_api_ms=1, is_error=False,
                num_turns=1, session_id="s1", total_cost_usd=0.01, result="done",
                structured_output=None)
    base.update(kw)
    return sdk.ResultMessage(**base)


class FakeQuery:
    def __init__(self, *scripts):
        self.scripts = list(scripts)
        self.options = []
        self.prompts = []

    def __call__(self, *, prompt, options):
        self.options.append(options)
        self.prompts.append(prompt)
        msgs = self.scripts.pop(0)

        async def gen():
            for m in msgs:
                yield m
        return gen()


class FakeKernel:
    root = "."
    limits = NS(max_turns_per_agent=10)

    def tools_for(self, proc):
        return [{"name": "fs_read", "description": "d",
                 "input_schema": {"type": "object", "properties": {}}}]

    def system_prompt(self, proc):
        return "sys"

    def syscall(self, proc, name, args):
        return "ok", False


def proc():
    return NS(pid="p1", role="senior", turns=0, session_id=None, status="running")


@pytest.fixture
def backend(tmp_path):
    return sub.SubscriptionBackend(10.0, AuditLog(tmp_path / "audit.jsonl"))


def events(backend, name):
    return [json.loads(line) for line in backend.audit.path.read_text().splitlines()
            if json.loads(line)["event"] == name]


def patch(monkeypatch, fake):
    monkeypatch.setattr(sub, "query", fake)
    return fake


AOS = "mcp__aos__fs_read"


def test_run_agent_options_locked_down(backend, monkeypatch):
    fake = patch(monkeypatch, FakeQuery([init_msg([AOS]), result()]))
    assert backend.run_agent(FakeKernel(), proc(), "hi") == "done"
    o = fake.options[0]
    assert o.strict_mcp_config is True
    assert o.tools == [] and o.setting_sources == []
    assert o.env["ENABLE_CLAUDEAI_MCP_SERVERS"] == "false"
    assert o.allowed_tools == [AOS]
    assert list(o.mcp_servers) == ["aos"]
    assert any(d.startswith("mcp__claude_ai_") for d in o.disallowed_tools)
    assert o.permission_mode == "dontAsk"


def test_structured_options_locked_down(backend, monkeypatch):
    fake = patch(monkeypatch, FakeQuery(
        [init_msg(["StructuredOutput"], servers=()), result(structured_output={"a": 1})]))
    assert backend.structured(pid="p", tier_name="senior", system="s", prompt="p",
                              output_format={"type": "json_schema", "schema": {}}) == {"a": 1}
    o = fake.options[0]
    assert o.strict_mcp_config is True and o.tools == [] and o.setting_sources == []
    assert o.mcp_servers == {} and o.env["ENABLE_CLAUDEAI_MCP_SERVERS"] == "false"
    assert not [t for t in o.allowed_tools if t.startswith("mcp__")]


def test_init_leak_halts_run_agent(backend, monkeypatch):
    patch(monkeypatch, FakeQuery([init_msg([AOS, LEAK], servers=("aos", "claude.ai Docs")),
                                  result()]))
    with pytest.raises(RunHalted) as e:
        backend.run_agent(FakeKernel(), proc(), "hi")
    assert LEAK in str(e.value) and str(e.value).startswith("Stopped: Claude exposed tools")
    ev = events(backend, "tool_leak")
    assert ev[0]["tools"] == [LEAK]
    assert "Roll back the last upgrade" in str(e.value)
    assert events(backend, "mcp_server_seen")


def test_init_leak_degrades_structured(backend, monkeypatch):
    patch(monkeypatch, FakeQuery([init_msg([LEAK], servers=()), result()]))
    with pytest.raises(StructuredOutputError) as e:
        backend.structured(pid="p", tier_name="senior", system="s", prompt="p",
                           output_format={})
    assert LEAK in str(e.value)
    assert events(backend, "tool_leak")[0]["tools"] == [LEAK]
    assert not backend.halted


def test_missing_init_warns_and_continues(backend, monkeypatch):
    msg = sdk.AssistantMessage(content=[sdk.TextBlock("x")], model="m")
    patch(monkeypatch, FakeQuery([msg, result()]))
    assert backend.run_agent(FakeKernel(), proc(), "hi") == "done"
    assert events(backend, "init_unreadable")
    assert not events(backend, "tool_leak")


def test_init_without_tools_list_warns_and_continues(backend, monkeypatch):
    patch(monkeypatch, FakeQuery([sdk.SystemMessage("init", {"session_id": "s"}), result()]))
    assert backend.run_agent(FakeKernel(), proc(), "hi") == "done"
    assert events(backend, "init_unreadable")
    patch(monkeypatch, FakeQuery([sdk.SystemMessage("init", {"tools": "oops"}), result()]))
    assert backend.run_agent(FakeKernel(), proc(), "hi") == "done"


def test_legit_init_passes_silently(backend, monkeypatch):
    patch(monkeypatch, FakeQuery([init_msg([AOS]), result()]))
    assert backend.run_agent(FakeKernel(), proc(), "hi") == "done"
    assert not events(backend, "init_unreadable") and not events(backend, "mcp_server_seen")
    assert not events(backend, "tool_leak")


def test_disabled_claude_ai_server_without_leaked_tools_is_a_warning(backend, monkeypatch):
    msg = sdk.SystemMessage("init", {
        "tools": [AOS],
        "mcp_servers": [{"name": "aos", "status": "connected"},
                        {"name": "claude.ai Claude Docs", "status": "disabled"},
                        {"name": "claude.ai Gmail", "status": "failed"}]})
    patch(monkeypatch, FakeQuery([msg, result()]))
    assert backend.run_agent(FakeKernel(), proc(), "hi") == "done"
    seen = events(backend, "mcp_server_seen")
    assert len(seen) == 1 and len(seen[0]["servers"]) == 2
    assert not events(backend, "tool_leak")


def test_structured_max_turns_is_retried_then_empty(backend, monkeypatch):
    cap = [init_msg(["StructuredOutput"], ()),
           result(subtype="error_max_turns", is_error=True, result=None,
                  errors=["Reached maximum number of turns (3)"])]
    fake = patch(monkeypatch, FakeQuery(cap, [init_msg(["StructuredOutput"], ()),
                                              result(structured_output={"ok": 1})]))
    assert backend.structured(pid="p", tier_name="senior", system="s", prompt="P",
                              output_format={}) == {"ok": 1}
    assert fake.options[0].max_turns == 5
    assert events(backend, "structured_max_turns")
    patch(monkeypatch, FakeQuery(cap, cap))
    with pytest.raises(StructuredOutputError):
        backend.structured(pid="p", tier_name="senior", system="s", prompt="P",
                           output_format={})


def test_council_survives_backend_runtime_error():
    class Boom:
        def structured(self, **kw):
            raise RuntimeError("x: error_max_turns")
    v = Council(Boom()).review("p", "t", "w")
    assert v.decision != "approve"


def test_non_halting_review_failure_keeps_the_report(tmp_path):
    from agentic_os.kernel import Kernel
    k = Kernel.__new__(Kernel)
    k.limits = NS(max_review_rounds=1)
    k.audit = AuditLog(tmp_path / "a.jsonl")

    class BadCouncil:
        def review(self, *a, **kw):
            raise ValueError("boom")
    k.council = BadCouncil()
    k.step = lambda p, m: "THE REPORT"
    k.brief = lambda p, t: "b"
    k.dossier = lambda p, r: r
    p = NS(pid="p", status="done", report="", verdict=None)
    report, verdict = k.run_with_review(p, "task", True)
    assert report == "THE REPORT"
    assert "council review unavailable" in verdict.summary and "boom" in verdict.summary
    assert verdict.decision != "approve"
    # (the bare Kernel has no procs, so the level classifier logs classifier_error first)
    evs = [json.loads(x)["event"] for x in (tmp_path / "a.jsonl").read_text().splitlines()]
    assert "review_unavailable" in evs


def test_reflect_degrades_on_max_turns():
    from agentic_os.learning import reflect

    class Boom:
        def structured(self, **kw):
            raise StructuredOutputError("none")
    lessons = NS(known=lambda: "(none)", apply=lambda c, s: c)
    assert reflect(Boom(), lessons, "ep", "g") == []


def test_budget_error_maps(backend, monkeypatch):
    patch(monkeypatch, FakeQuery([init_msg([AOS]),
                                  result(subtype="error_max_budget_usd", is_error=True)]))
    with pytest.raises(BudgetExceeded):
        backend.run_agent(FakeKernel(), proc(), "hi")


def test_structured_retries_once_then_succeeds(backend, monkeypatch):
    fake = patch(monkeypatch, FakeQuery(
        [init_msg(["StructuredOutput"], ()), result(result="", structured_output=None)],
        [init_msg(["StructuredOutput"], ()), result(result='{"ok": true}')]))
    out = backend.structured(pid="p", tier_name="senior", system="s", prompt="P",
                             output_format={})
    assert out == {"ok": True}
    assert "ONLY one JSON object" in fake.prompts[1] and "ONLY" not in fake.prompts[0]


def test_structured_empty_twice_raises_and_logs(backend, monkeypatch):
    bad = [init_msg(["StructuredOutput"], ()), result(result="not json")]
    patch(monkeypatch, FakeQuery(bad, bad))
    with pytest.raises(StructuredOutputError):
        backend.structured(pid="p", tier_name="senior", system="s", prompt="P",
                           output_format={})
    assert len(events(backend, "structured_empty")) == 1


# -- council: an empty verdict is never an approval ---------------------------

class ScriptedBackend:
    """structured() answers per pid suffix; 'blue' answers come from a list."""

    def __init__(self, blue, hats_ok=True):
        self.blue = list(blue)
        self.hats_ok = hats_ok

    def structured(self, *, pid, **kw):
        if pid.endswith(":blue"):
            r = self.blue.pop(0)
            if isinstance(r, Exception):
                raise r
            return r
        if not self.hats_ok:
            raise StructuredOutputError("empty")
        return {"score": 8, "observations": [], "must_fix": []}


def test_council_empty_verdict_revise_then_reject():
    boom = StructuredOutputError("empty")
    council = Council(ScriptedBackend([boom, {}]))
    v1 = council.review("p1", "t", "w")
    assert v1.decision == "revise" and v1.required_changes
    v2 = council.review("p1", "t", "w")
    assert v2.decision == "reject" and "could not produce a verdict" in v2.summary
    # another process starts fresh
    assert Council(ScriptedBackend([boom])).review("p2", "t", "w").decision == "revise"


def test_council_all_hats_silent_is_not_approve():
    v = Council(ScriptedBackend([], hats_ok=False)).review("p1", "t", "w")
    assert v.decision == "revise"


def test_council_good_verdict_unchanged_and_halt_propagates():
    ok = {"decision": "approve", "summary": "fine", "required_changes": []}
    assert Council(ScriptedBackend([ok])).review("p", "t", "w").decision == "approve"
    with pytest.raises(RunHalted):
        Council(ScriptedBackend([RunHalted("stop")])).review("p", "t", "w")


def test_council_two_reviews_do_not_share_the_count():
    boom = StructuredOutputError("empty")
    council = Council(ScriptedBackend([boom, boom, boom, boom]))
    a1 = council.review("pA", "task A", "w")
    b1 = council.review("pB", "task B", "w")
    assert a1.decision == "revise" and b1.decision == "revise"
    assert council.review("pA", "task A", "w").decision == "reject"
    assert council.review("pB", "task B", "w").decision == "reject"


def test_council_same_pid_new_task_and_after_success_start_fresh():
    boom = StructuredOutputError("empty")
    ok = {"decision": "approve", "summary": "fine", "required_changes": []}
    council = Council(ScriptedBackend([boom, ok, boom, boom]))
    assert council.review("p", "t1", "w").decision == "revise"
    assert council.review("p", "t1", "w").decision == "approve"   # success ends the review
    assert council.review("p", "t1", "w").decision == "revise"    # so this is a new one
    assert council.review("p", "t2", "w").decision == "revise"    # other task: own count


def test_council_explicit_review_id_and_attempt():
    boom = StructuredOutputError("empty")
    council = Council(ScriptedBackend([boom] * 4))
    assert council.review("p", "t", "w", review_id="r1").decision == "revise"
    assert council.review("p", "t", "w", review_id="r2").decision == "revise"
    assert council.review("p", "t", "w", review_id="r1").decision == "reject"
    assert council.review("p", "t", "w", empty_attempt=2).decision == "reject"


def test_structured_init_allows_only_structured_output(backend, monkeypatch):
    # init shaped like the CLI's frame for an output_format session with tools=[]
    ok = init_msg(["StructuredOutput"], servers=())
    patch(monkeypatch, FakeQuery([ok, result(structured_output={"a": 1})]))
    assert backend.structured(pid="p", tier_name="senior", system="s", prompt="p",
                              output_format={}) == {"a": 1}
    bad = init_msg(["StructuredOutput", LEAK], servers=())
    patch(monkeypatch, FakeQuery([bad, result(structured_output={"a": 1})]))
    with pytest.raises(StructuredOutputError) as e:
        backend.structured(pid="p", tier_name="senior", system="s", prompt="p",
                           output_format={})
    assert LEAK in str(e.value) and "StructuredOutput" not in str(e.value)
