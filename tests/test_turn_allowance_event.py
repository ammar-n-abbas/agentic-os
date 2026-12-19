"""turn_allowance audit event and per-goal reliability counts in the system report."""

from __future__ import annotations

import json
from types import SimpleNamespace as NS

from agentic_os import introspect


class _Audit:
    def __init__(self):
        self.events = []

    def log(self, name, **k):
        self.events.append((name, k))


def _stub_sdk(monkeypatch):
    import sys
    import types
    sdk = types.ModuleType("claude_agent_sdk")
    for n in ("AssistantMessage", "ClaudeAgentOptions", "ResultMessage", "SystemMessage",
              "ToolUseBlock"):
        setattr(sdk, n, type(n, (), {}))
    sdk.create_sdk_mcp_server = lambda **k: None
    sdk.query = lambda **k: None
    sdk.tool = lambda *a, **k: (lambda f: f)
    monkeypatch.setitem(sys.modules, "claude_agent_sdk", sdk)
    # Record the ORIGINAL sys.modules entry and package attribute BEFORE importing. The
    # import itself fills both with the stubbed module, so an undo recorded after it
    # would "restore" the stub and leak it into later tests.
    monkeypatch.setitem(sys.modules, "agentic_os.subscription",
                        sys.modules.get("agentic_os.subscription"))
    del sys.modules["agentic_os.subscription"]  # fresh import below, against the stub
    import importlib

    import agentic_os
    # Record the package attribute BEFORE importing: the import itself sets
    # agentic_os.subscription to the stubbed module, and an undo recorded after that
    # would "restore" the stub and leak it into later tests.
    monkeypatch.setattr(agentic_os, "subscription", getattr(agentic_os, "subscription", None),
                        raising=False)
    mod = importlib.import_module("agentic_os.subscription")
    # register undo for both places the stubbed module is reachable from, so it never leaks
    monkeypatch.setitem(sys.modules, "agentic_os.subscription", mod)
    monkeypatch.setattr(agentic_os, "subscription", mod, raising=False)
    return mod


def test_subscription_logs_turn_allowance(monkeypatch):
    sub = _stub_sdk(monkeypatch)
    audit = _Audit()
    b = sub.SubscriptionBackend(1.0, audit)
    b._mcp_tools = lambda k, p: []
    b._options = lambda **kw: NS(**{"allowed_tools": [], **kw})
    b._run_session = lambda session: NS(session_id="s", num_turns=1, total_cost_usd=0.0,
                                        is_error=False, result="ok", subtype="success",
                                        errors=[])
    k = NS(limits=NS(max_turns_per_agent=25), root=".", system_prompt=lambda p: "x")
    p = NS(pid="s1", role="senior", turns=24, session_id=None, status="")
    b.run_agent(k, p, "go")
    ev = [e[1] for e in audit.events if e[0] == "turn_allowance"]
    assert ev and ev[0]["role"] == "senior" and ev[0]["max_turns"] == 25
    assert ev[0]["pid"] == "s1"


def test_api_backend_logs_turn_allowance():
    from agentic_os.llm import ApiBackend
    audit = _Audit()
    b = ApiBackend(object(), 1.0, audit)
    resp = NS(stop_reason="end_turn", content=[NS(type="text", text="hi")])
    b.call = lambda **kw: resp
    k = NS(limits=NS(max_turns_per_agent=25), audit=audit, tools_for=lambda p: [],
           system_prompt=lambda p: "x")
    p = NS(pid="m0", role="manager", turns=7, messages=[], status="")
    assert b.run_agent(k, p, "go") == "hi"
    ev = [e[1] for e in audit.events if e[0] == "turn_allowance"]
    assert ev and ev[0]["role"] == "manager" and ev[0]["max_turns"] == 25


def test_introspect_counts_reliability_events(tmp_path):
    rd = tmp_path / "g1"
    rd.mkdir()
    names = ["evidence_check", "evidence_check", "evidence_fix_turn", "budget_gate",
             "turn_allowance", "turn_allowance", "turn_allowance",
             "review_level_floor_applied", "structured_max_turns", "review_unavailable",
             "llm_call"]
    (rd / "audit.jsonl").write_text("\n".join(
        json.dumps({"event": n, "pid": "m0", "secret": "TOPSECRET"}) for n in names) + "\nnot json\n")
    g = NS(id="g1", created=1000.0, status="done", rating=None, feedback="", goal="x",
           spent_usd=1.0, verdict=None, error=None, follow_up=None)
    out = introspect.build_report([g], lambda gid: tmp_path / gid, [], now=2000.0)
    assert "evidence_check:2" in out and "turn_allowance:3" in out
    assert "evidence_fix_turn:1" in out and "budget_gate:1" in out
    assert "review_level_floor_applied:1" in out
    assert "structured_max_turns:1" in out and "review_unavailable:1" in out
    assert "llm_call" not in out and "TOPSECRET" not in out
