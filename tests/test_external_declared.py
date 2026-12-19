"""Outside actions are declared on the tool definitions; unknown tools count as outside."""
from __future__ import annotations

import contextlib
import time

import pytest
from test_external_resume import MSG, Kern, mk

from agentic_os import kernel, recovery
from agentic_os.connectors import LinkedIn, Secrets
from tests.test_kernel import settings  # noqa: F401  (pytest fixture, used by name)
from tests.test_review_levels import kern, proc


def test_every_kernel_syscall_has_a_declaration():
    for name in kernel.SYSCALLS:
        assert recovery.is_declared(name), f"{name} has no external declaration"
        assert recovery.DECLARED[name] is False, name  # syscalls stay inside the machine
    for name in kernel.DESKTOP_SYSCALLS:
        assert recovery.is_declared(name), name
    kernel._delegate_tool(["junior"])  # built per role, declared when built
    assert recovery.DECLARED["delegate"] is False


def test_desktop_and_browser_declarations_keep_todays_behaviour():
    assert recovery.DECLARED["desktop_screenshot"] is False
    assert recovery.DECLARED["desktop_scroll"] is False
    for n in ("desktop_click", "desktop_type", "desktop_key"):
        assert recovery.DECLARED[n] is True
    specs = [{"name": n} for n in ("browser_navigate", "browser_snapshot", "browser_click",
                                   "browser_type", "browser_evaluate", "browser_new_thing")]
    reg = {}
    for t in recovery.declare_specs(list(specs), recovery.browser_external):
        reg[t["name"]] = recovery.DECLARED[t["name"]]
    assert reg == {"browser_navigate": False, "browser_snapshot": False, "browser_click": True,
                   "browser_type": True, "browser_evaluate": True, "browser_new_thing": True}


@pytest.mark.parametrize("name,want", [
    ("send_message", False), ("read_messages", False),
    ("mcp__aos__send_message", False), ("mcp__aos__read_messages", False),
    ("linkedin_post", True), ("mcp__aos__linkedin_post", True),
    ("linkedin_profile", True), ("mcp__claude_ai_Gmail__send", True),
    ("some_new_connector_tool", True), ("mcp__aos__never_declared", True),
])
def test_declared_verdicts(name, want):
    assert recovery.is_external_action(name) is want


def test_registry_argument_and_failsafe():
    assert recovery.is_external_action("x", {"x": False}) is False
    assert recovery.is_external_action("y", {"x": False}) is True  # undeclared = outside
    assert recovery.is_external_action("send_message", {}) is True  # empty registry: undeclared


def test_declaration_overrides_the_name():
    recovery.declare("my_connector_tool", True)
    try:
        assert recovery.is_external_action("mcp__aos__my_connector_tool") is True
    finally:
        recovery.DECLARED.pop("my_connector_tool")
    assert recovery.is_external_action("my_connector_tool") is True  # unknown again


def test_every_connector_tool_is_declared_external(tmp_path):
    li = LinkedIn(Secrets(tmp_path / "s.json"), http=None)
    # build every tool the connector can offer
    li._get = lambda kind: True  # type: ignore[assignment]
    specs = li.tool_specs()
    assert {t["name"] for t in specs} == {f"linkedin_{k}" for k in li.KINDS}  # every kind
    assert all(recovery.is_external_action(t["name"]) for t in specs)
    for t in specs:
        assert recovery.DECLARED[t["name"]] is True, t["name"]
        assert "external" not in t  # the model API must not see a made-up field


@pytest.mark.parametrize("tool,resumed", [("send_message", True), ("mcp__aos__send_message", True),
                                          ("read_messages", True),
                                          ("linkedin_post", False),
                                          ("mcp__aos__linkedin_post", False),
                                          ("brand_new_connector", False)])
def test_usage_limit_after_tool_parks_or_blocks(tmp_path, tool, resumed):
    class K(Kern):
        def run(self, goal, history=""):
            Kern.runs.append(self.g.id)
            if recovery.is_external_action(tool):
                self.external_calls.add(tool)
            return {"status": "paused", "answer": "[paused]", "spent_usd": 0.3,
                    "verdict": None, "pause_reason": MSG}
    d = mk(tmp_path, "ok")
    d.kernel_factory = K
    g = d.submit("x")
    d.dispatch()
    for _ in range(300):
        if not d.running:
            break
        time.sleep(0.01)
    assert (d.goals[g.id].status == "paused") is resumed


def test_name_on_internal_list_but_not_in_an_explicit_registry_is_outside():
    assert "run_shell" in recovery.INTERNAL_TOOLS  # derived from the declarations
    assert "linkedin_post" in recovery.EXTERNAL_TOOLS
    assert not recovery.INTERNAL_TOOLS & recovery.EXTERNAL_TOOLS
    assert recovery.is_external_action("run_shell", {}) is True  # not in an explicit registry
    assert recovery.is_external_action("run_shell", {"other": False}) is True
    assert recovery.is_external_action("run_shell") is False  # default registry declares it


def test_declare_refuses_to_flip_a_declaration():
    recovery.declare("send_message", False)  # same again is fine
    with pytest.raises(ValueError):
        recovery.declare("send_message", True)
    with pytest.raises(ValueError):
        recovery.declare("mcp__aos__linkedin_post", False)


def test_fresh_interpreter_sees_declarations_without_building_tools():
    import subprocess
    import sys
    from pathlib import Path
    root = Path(__file__).resolve().parents[1]
    code = ("import agentic_os.daemon\n"
            "from agentic_os import recovery as r\n"
            "assert r.is_external_action('send_message') is False\n"
            "assert r.is_external_action('read_messages') is False\n"
            "assert r.is_external_action('delegate') is False\n"
            "assert r.is_external_action('linkedin_post') is True\n"
            "print('ok')")
    import os
    env = {**os.environ, "PYTHONPATH": os.pathsep.join([str(root), os.environ.get("PYTHONPATH", "")])}
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True,
                         env=env, cwd=str(root), check=False)
    assert out.returncode == 0 and "ok" in out.stdout, out.stderr


def test_browser_and_desktop_names_judged_after_tools_are_built():
    _ = kernel.Kernel  # module loaded: declarations are made where tools are built
    internal = ["browser_navigate", "browser_navigate_back", "browser_snapshot", "browser_find",
                "browser_take_screenshot", "browser_tabs", "browser_wait_for",
                "desktop_screenshot", "desktop_scroll"]
    outside = ["browser_click", "browser_type", "browser_fill_form", "browser_press_key",
               "browser_evaluate", "browser_drag", "desktop_click", "desktop_type",
               "desktop_key", "browser_brand_new"]
    for n in internal:
        assert recovery.is_external_action(n) is False, n
        assert recovery.is_external_action("mcp__aos__" + n) is False, n
    for n in outside:
        assert recovery.is_external_action(n) is True, n
    # and the way the kernel declares a catalog it loaded from the browser container
    specs = [{"name": "browser_navigate"}, {"name": "browser_click"}, {"name": "browser_zzz"}]
    recovery.declare_specs(specs, recovery.browser_external)
    assert recovery.DECLARED["browser_zzz"] is True
    recovery.DECLARED.pop("browser_zzz")


@pytest.mark.parametrize("name", ["linkedin_post", "mcp__aos__linkedin_post"])
def test_linkedin_post_gets_the_full_review_floor(settings, tmp_path, name):  # noqa: F811
    k, _ = kern(settings, tmp_path)
    assert k.review_level(proc(k), "skip") != "full"
    with contextlib.suppress(Exception):  # the call is recorded before the permission check
        k.syscall(proc(k, "senior"), name, {})
    assert k.external_calls and k.review_level(proc(k), "skip") == "full"


@pytest.mark.parametrize("name", ["send_message", "mcp__aos__send_message", "read_messages"])
def test_board_calls_do_not_raise_the_review_floor(settings, tmp_path, name):  # noqa: F811
    k, _ = kern(settings, tmp_path)
    with contextlib.suppress(Exception):  # only the recording matters here
        k.syscall(proc(k, "senior"), name, {})
    assert k.external_calls == set()


@pytest.mark.parametrize("name", ["linkedin_unknown_xyz", "made_up_tool", "mcp__claude_ai_Gmail__send",
                                  "mcp__claude_ai_Calendar__list"])
def test_unknown_and_claude_ai_names_are_outside(name):
    assert recovery.is_external_action(name) is True


def test_every_declared_tool_name_in_the_kernel_tables_is_in_declared():
    missing = [n for n in list(kernel.SYSCALLS) + list(kernel.DESKTOP_SYSCALLS)
               if n not in recovery.DECLARED]
    assert missing == []


# --- real Kernel.syscall records the call, real Daemon decides (no stub of is_external_action)

@pytest.mark.parametrize("tool,resumed", [("send_message", True), ("mcp__aos__send_message", True),
                                          ("linkedin_post", False),
                                          ("mcp__aos__linkedin_post", False),
                                          ("linkedin_brand_new_kind", False)])
def test_real_kernel_syscall_record_drives_real_daemon_resume(tmp_path, monkeypatch, tool, resumed):
    from agentic_os.config import Settings
    from agentic_os.kernel import Kernel, Process


    class K(Kern):
        def run(self, goal, history=""):
            Kern.runs.append(self.g.id)
            s = Settings(workspace=str(tmp_path / "ws"))
            k = Kernel(None, s, state_dir=str(tmp_path / "k"), backend="api")
            monkeypatch.setattr(k, "_dispatch", lambda proc, name, args: ("ok", False))
            proc = Process(pid="x1", role="senior", parent=None, depth=1, task="t")
            k.syscall(proc, tool, {})  # the real recording code, kernel.py:643
            self.external_calls = set(k.external_calls)  # what the daemon reads at daemon.py:807
            return {"status": "paused", "answer": "[paused]", "spent_usd": 0.3,
                    "verdict": None, "pause_reason": MSG}
    d = mk(tmp_path / "d", "ok")
    d.kernel_factory = K
    g = d.submit("x")
    d.dispatch()
    for _ in range(300):
        if not d.running:
            break
        time.sleep(0.01)
    assert (d.goals[g.id].status == "paused") is resumed


def test_daemon_decision_without_any_kernel_in_fresh_interpreter():
    import os
    import subprocess
    import sys
    from pathlib import Path
    root = Path(__file__).resolve().parents[1]
    code = ("import agentic_os.daemon\n"
            "from agentic_os import recovery as r\n"
            "from agentic_os.daemon import outside_actions\n"
            "for n in ('send_message', 'linkedin_post'):\n"
            "    print(n, r.give_up_reason(0, True, outside_actions([n])) is None)\n")
    env = {**os.environ, "PYTHONPATH": os.pathsep.join([str(root), os.environ.get("PYTHONPATH", "")])}
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True,
                         env=env, cwd=str(root), check=False)
    assert out.returncode == 0, out.stderr
    assert "send_message True" in out.stdout  # resumes
    assert "linkedin_post False" in out.stdout  # does not


def test_outside_actions_never_drops_an_outside_action(tmp_path):
    from agentic_os.daemon import outside_actions
    recovery.load_declarations()
    li = LinkedIn(Secrets(tmp_path / "s.json"), http=None)
    li._get = lambda kind: True  # type: ignore[assignment]
    connector_names = [t["name"] for t in li.tool_specs()]
    outside = sorted(recovery.EXTERNAL_TOOLS) + connector_names + [
        "linkedin_post", "mcp__aos__linkedin_post", "made_up_tool_xyz",
        "mcp__claude_ai_gmail_send"]
    assert outside_actions(outside) == outside  # nothing dropped
    assert outside_actions(["send_message", "mcp__aos__send_message", "read_messages"]) == []
