"""A goal that used an external action is never auto-resumed. (fail-closed: unknown tools count as external)."""
from __future__ import annotations

import json
import threading
from datetime import datetime, timezone
from typing import ClassVar

import pytest

from agentic_os import recovery
from agentic_os.daemon import Daemon
from agentic_os.llm import UsageLimitHit

MSG = "You've hit your 5-hour limit · resets 1:40am (UTC)"
T0 = datetime(2026, 12, 10, 0, 0, tzinfo=timezone.utc).timestamp()
T_LATE = datetime(2026, 12, 10, 5, 0, tzinfo=timezone.utc).timestamp()


class Clock:
    t = T0

    def __call__(self):
        return self.t


class Kern:
    runs: ClassVar[list] = []
    mode = "pause"

    def __init__(self, d, g):
        self.d, self.g, self.budget, self.external_calls = d, g, None, set()

    def run(self, goal, history=""):
        Kern.runs.append(self.g.id)
        if self.d.mode == "ok":
            return {"status": "done", "answer": "ok", "spent_usd": 0.1, "verdict": None}
        self.external_calls.add("linkedin_post")  # the post happened...
        if self.d.mode == "pause":  # ...then Claude's limit hit: kernel.run returns paused
            return {"status": "paused", "answer": "[paused]", "spent_usd": 0.3,
                    "verdict": None, "pause_reason": MSG}
        if self.d.mode == "limit_exc":
            raise UsageLimitHit(MSG)
        raise RuntimeError("boom after the external call")  # generic crash

    def cancel(self):
        pass


def mk(tmp_path, mode):
    Kern.runs = []
    d = Daemon(tmp_path, backend="api", kernel_factory=Kern, learn=False, clock=Clock())
    d.mode = mode
    return d


def settle(d):
    for _ in range(300):
        if not d.running:
            return
        threading.Event().wait(0.01)
    raise AssertionError("still running")


@pytest.mark.parametrize("mode", ["pause", "limit_exc", "crash"])
def test_not_resumed_after_external_action(tmp_path, mode):
    d = mk(tmp_path, mode)
    g = d.submit("post it", budget=1.0)
    d.dispatch(); settle(d)
    gg = d.goals[g.id]
    assert gg.external_actions == ["linkedin_post"]  # recorded even when run() raised
    assert gg.status == "error", (mode, gg.status)  # never "paused"/"queued"
    if mode != "crash":
        assert "not resumed automatically" in gg.error
    Daemon_clock = d.clock
    Daemon_clock.t = T_LATE  # well past the reset
    for _ in range(3):
        d.dispatch(); settle(d)
    assert Kern.runs == [g.id] and gg.resumed == 0  # run exactly once


def test_restart_with_goal_left_running_after_external_call(tmp_path):
    d = mk(tmp_path, "ok")
    g = d.submit("post it", budget=1.0)
    # simulate the daemon being killed mid-run: goals.json says running, external recorded
    d.goals[g.id].status = "running"
    d.goals[g.id].external_actions = ["linkedin_post"]
    d._save()
    d2 = Daemon(tmp_path, backend="api", kernel_factory=Kern, learn=False, clock=d.clock)
    d2.mode = "ok"
    assert d2.goals[g.id].status == "interrupted"
    d2.clock.t = T_LATE
    for _ in range(3):
        d2.dispatch(); settle(d2)
    assert Kern.runs == [] and d2.goals[g.id].status == "interrupted"


def test_restart_loses_external_record_if_killed_before_save(tmp_path):
    """Documents a limit: external_actions is only persisted in _run_one's finally, so a
    hard kill leaves it empty. Still safe because the goal is 'interrupted', not resumed."""
    d = mk(tmp_path, "ok")
    g = d.submit("x")
    d.goals[g.id].status = "running"
    d._save()
    data = json.loads((tmp_path / "goals.json").read_text()) if (tmp_path / "goals.json").exists() else None
    d2 = Daemon(tmp_path, backend="api", kernel_factory=Kern, learn=False, clock=d.clock)
    assert d2.goals[g.id].status == "interrupted" and d2.goals[g.id].external_actions == []
    assert data is None or data[0]["external_actions"] == []


def test_give_up_reason_unit():
    assert "not resumed automatically" in recovery.give_up_reason(0, True, {"linkedin_post"})
    assert recovery.give_up_reason(0, True, ()) is None
    assert recovery.give_up_reason(3, True, ()) and recovery.give_up_reason(0, False, ())


@pytest.mark.parametrize("name,want", [
    ("linkedin_post", True), ("linkedin_profile", True), ("linkedin_comment", True),
    ("send_mail", True), ("post_tweet", True), ("email_x", True), ("publish_site", True),
    ("slack_message", True), ("tweet", True), ("create_issue", True),
    ("browser_click", True), ("browser_type", True), ("browser_fill_form", True),
    ("browser_evaluate", True), ("browser_press_key", True), ("desktop_click", True),
    ("run_shell", False), ("read_file", False), ("write_file", False), ("list_dir", False),
    ("delegate", False), ("delegate_parallel", False), ("request_review", False),
    ("send_message", False), ("read_messages", False), ("memory_write", False),
    ("memory_search", False), ("ask_user", False), ("propose_upgrade", False), ("system_report", False),
    ("browser_navigate", False), ("browser_snapshot", False), ("browser_find", False),
    ("desktop_screenshot", False),
])
def test_is_external_action_fail_closed(name, want):
    assert recovery.is_external_action(name) is want


def test_every_builtin_tool_is_internal_or_deliberately_external():
    from agentic_os import kernel
    deliberate = set()  # every kernel syscall is internal; outside tools are the others
    for n in kernel.SYSCALLS:
        assert recovery.is_external_action(n) is (n in deliberate), n
    for n in kernel.DESKTOP_SYSCALLS:
        assert recovery.is_external_action(n) is (n not in ("desktop_screenshot", "desktop_scroll"))


@pytest.mark.parametrize("tool", ["slack_message", "linkedin_comment"])
def test_unknown_tool_blocks_auto_resume(tmp_path, tool):
    """The daemon reads kernel.external_calls; syscall() fills it fail-closed."""
    class K(Kern):
        def run(self, goal, history=""):
            Kern.runs.append(self.g.id)
            self.external_calls.add(tool)  # what syscall() does for an unknown tool
            return {"status": "paused", "answer": "[paused]", "spent_usd": 0.3,
                    "verdict": None, "pause_reason": MSG}
    Kern.runs = []
    d = Daemon(tmp_path, backend="api", kernel_factory=K, learn=False, clock=Clock())
    g = d.submit("do it", budget=1.0)
    d.dispatch(); settle(d)
    d.clock.t = T_LATE
    for _ in range(3):
        d.dispatch(); settle(d)
    assert Kern.runs == [g.id] and d.goals[g.id].status == "error"
    assert d.goals[g.id].external_actions == [tool]


@pytest.mark.parametrize("name,want", [
    ("mcp__aos__send_message", False), ("mcp__aos__read_messages", False),
    ("mcp__aos__linkedin_post", True), ("mcp__claude_ai_Gmail__send", True),
    ("mcp__other__send_message", True),
])
def test_server_prefix_does_not_change_the_verdict(name, want):
    assert recovery.is_external_action(name) is want


@pytest.mark.parametrize("tool,resumed", [("send_message", True), ("read_messages", True),
                                          ("mcp__aos__send_message", True),
                                          ("mcp__aos__read_messages", True),
                                          ("linkedin_post", False),
                                          ("mcp__aos__linkedin_post", False)])
def test_board_tools_do_not_block_auto_resume(tmp_path, tool, resumed):
    """send_message/read_messages only talk to other agents: a usage limit afterwards
    parks the goal; after linkedin_post it ends as an error."""
    class K(Kern):
        def run(self, goal, history=""):
            Kern.runs.append(self.g.id)
            if recovery.is_external_action(tool):  # what Kernel.syscall records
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
        import time
        time.sleep(0.01)
    assert (d.goals[g.id].status == "paused") is resumed


@pytest.mark.parametrize("name", [
    "mcp__aos__linkedin_post", "mcp__aos__browser_click", "mcp__aos__browser_type",
    "mcp__gmail__send", "mcp__aos__some_unknown_tool", "mcp__aos__mcp__aos__linkedin_post",
])
def test_prefixed_outside_tools_stay_external(name):
    assert recovery.is_external_action(name) is True


@pytest.mark.parametrize("name", ["mcp__aos__propose_upgrade", "mcp__aos__ask_user",
                                  "mcp__aos__run_shell", "propose_upgrade", "ask_user",
                                  "run_shell"])
def test_upgrade_ask_and_shell_stay_internal_as_before(name):
    assert recovery.is_external_action(name) is False


@pytest.mark.parametrize("tool", ["propose_upgrade", "ask_user", "run_shell",
                                  "mcp__aos__run_shell"])
def test_goal_that_used_these_is_auto_resumed(tmp_path, tool):
    class K(Kern):
        def run(self, goal, history=""):
            Kern.runs.append(self.g.id)
            if recovery.is_external_action(tool):
                self.external_calls.add(tool)
            return {"status": "paused", "answer": "[paused]", "spent_usd": 0.3,
                    "verdict": None, "pause_reason": MSG}
    import time
    d = mk(tmp_path, "ok")
    d.kernel_factory = K
    g = d.submit("x")
    d.dispatch()
    for _ in range(300):
        if not d.running:
            break
        time.sleep(0.01)
    assert d.goals[g.id].status == "paused"
