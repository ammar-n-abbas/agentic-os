"""Offline tests: a scripted fake client stands in for the Claude API."""

from __future__ import annotations

import json
import os
from types import SimpleNamespace as NS

import pytest

from agentic_os.config import Settings
from agentic_os.kernel import Kernel


def usage():
    return NS(input_tokens=1000, output_tokens=200,
              cache_creation_input_tokens=0, cache_read_input_tokens=0)


def text(t, stop="end_turn"):
    return NS(content=[NS(type="text", text=t)], stop_reason=stop, usage=usage(), model="x")


def tool(name, **inp):
    block = NS(type="tool_use", id=f"tu_{name}_{len(inp)}", name=name, input=inp)
    return NS(content=[block], stop_reason="tool_use", usage=usage(), model="x")


class FakeClient:
    """Scripted per model; council calls are recognised by their output schema."""

    def __init__(self, scripts, verdicts):
        self.scripts = {m: list(s) for m, s in scripts.items()}
        self.verdicts = list(verdicts)
        self.calls = []
        self.beta = NS(messages=NS(create=self.create))

    def create(self, **kw):
        self.calls.append(kw)
        fmt = kw.get("output_config", {}).get("format")
        if fmt:
            props = fmt["schema"]["properties"]
            if "decision" in props:
                return text(json.dumps(self.verdicts.pop(0)))
            return text(json.dumps({"score": 7, "observations": ["ok"], "must_fix": []}))
        return self.scripts[kw["model"]].pop(0)


@pytest.fixture
def settings(tmp_path):
    s = Settings(workspace=str(tmp_path / "ws"))
    s.limits.shell_requires_approval = True
    return s


def make_kernel(client, settings, tmp_path, approve=lambda _: False):
    return Kernel(client, settings, state_dir=str(tmp_path / ".aos"), approve=approve)


def test_delegation_review_revise_then_approve(settings, tmp_path):
    client = FakeClient(
        scripts={
            "claude-opus-5-5": [
                tool("delegate", task="write hello.txt", tier="junior", review=True),
                text("Done: junior wrote hello.txt"),
            ],
            "claude-haiku-5-5": [
                tool("write_file", path="hello.txt", content="helo"),
                text("wrote hello.txt"),
                text("wrote hello.txt\n\n## Evidence\nDELIVERABLE: hello.txt\nCLAIM c1: wrote\n"),  # evidence fix turn
                tool("write_file", path="hello.txt", content="hello"),
                text("fixed typo"),
            ],
        },
        verdicts=[
            {"decision": "revise", "summary": "typo", "required_changes": ["fix spelling"]},
            {"decision": "approve", "summary": "good", "required_changes": []},
            {"decision": "approve", "summary": "final ok", "required_changes": []},  # final
        ],
    )
    k = make_kernel(client, settings, tmp_path)
    result = k.run("say hello")

    assert result["status"] == "done"
    assert (tmp_path / "ws" / "hello.txt").read_text() == "hello"
    assert result["verdict"]["decision"] == "approve"
    assert {c["hat"] for c in result["verdict"]["critiques"]} == {
        "white", "red", "black", "yellow", "green"}
    junior = next(p for p in result["processes"] if p["role"] == "junior")
    assert junior["files"] == ["hello.txt"] and junior["parent"] == "m0"
    # The junior got the council's feedback in its own conversation.
    j = k.procs[junior["pid"]]
    assert any("fix spelling" in str(m["content"]) for m in j.messages)
    # Manager and senior requests opt into server-side fallbacks; junior (Haiku) doesn't.
    for call in client.calls:
        assert ("fallbacks" in call) == (call["model"] != "claude-haiku-5-5")


def test_capabilities_enforced(settings, tmp_path):
    client = FakeClient(
        scripts={"claude-opus-5-5": [
            tool("write_file", path="x.txt", content="nope"),  # manager lacks fs.write
            tool("read_file", path="../../etc/passwd"),  # escapes workspace
            text("gave up"),
        ]},
        verdicts=[],
    )
    settings.review_final_answer = False
    k = make_kernel(client, settings, tmp_path)
    result = k.run("try bad things")

    assert result["status"] == "done"
    assert not (tmp_path / "ws" / "x.txt").exists()
    manager_tools = {t["name"] for t in client.calls[0]["tools"]}
    assert "write_file" not in manager_tools and "run_shell" not in manager_tools
    errors = [b for m in k.procs["m0"].messages if m["role"] == "user"
              and isinstance(m["content"], list) for b in m["content"]]
    assert "permission denied" in errors[0]["content"]
    assert "escapes the workspace" in errors[1]["content"]


def test_shell_requires_approval(settings, tmp_path):
    client = FakeClient(
        scripts={
            "claude-opus-5-5": [tool("delegate", task="run ls", tier="senior", review=False),
                                text("done")],
            "claude-sonnet-5-5": [tool("run_shell", command="echo hi", session="main"), text("denied")],
        },
        verdicts=[],
    )
    settings.review_final_answer = False
    k = make_kernel(client, settings, tmp_path, approve=lambda _: False)
    k.run("shell test")
    result_block = k.procs["s1"].messages[2]["content"][0]
    assert result_block["is_error"] and "denied" in result_block["content"]


def test_budget_stops_run(settings, tmp_path):
    settings.limits.max_cost_usd = 0.001  # one manager call costs ~$0.008
    client = FakeClient(
        scripts={"claude-opus-5-5": [tool("memory_search", query="x"), text("never")]},
        verdicts=[],
    )
    k = make_kernel(client, settings, tmp_path)
    result = k.run("expensive")
    assert result["status"] == "budget_exceeded"
    assert len(client.calls) == 1


def test_junior_cannot_delegate(settings, tmp_path):
    k = make_kernel(FakeClient({}, []), settings, tmp_path)
    m = k.spawn("manager", "g", None)
    s = k.spawn("senior", "t", m)
    j = k.spawn("junior", "t", s)
    assert "delegate" not in {t["name"] for t in k.tools_for(j)}
    senior_delegate = next(t for t in k.tools_for(s) if t["name"] == "delegate")
    assert senior_delegate["input_schema"]["properties"]["tier"]["enum"] == ["junior"]


# -- parallel delegation ------------------------------------------------------

import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
import threading
import time


class ParallelFake(FakeClient):
    """Juniors answer based on their own task, so concurrent agents don't race."""

    def __init__(self, manager_script):
        super().__init__({"claude-opus-5-5": manager_script}, [])
        self.lock = threading.Lock()
        self.active = 0
        self.peak = 0

    def create(self, **kw):
        if kw["model"] != "claude-haiku-5-5":
            with self.lock:
                self.calls.append(kw)
            return self.scripts[kw["model"]].pop(0)
        msgs = kw["messages"]
        task = msgs[0]["content"].split("Your task:\n")[-1]  # after the brief
        if len(msgs) == 1:
            with self.lock:
                self.active += 1
                self.peak = max(self.peak, self.active)
            time.sleep(0.3)  # simulated model latency
            with self.lock:
                self.active -= 1
            name = task.split()[-1]
            return tool("write_file", path=name, content=task)
        return text(f"done: {task}")


def test_delegate_parallel_runs_concurrently(settings, tmp_path):
    subtasks = [{"task": f"write {n}", "tier": "junior", "review": False}
                for n in ("a.txt", "b.txt", "c.txt")]
    client = ParallelFake([tool("delegate_parallel", subtasks=subtasks), text("all done")])
    settings.review_final_answer = False
    k = make_kernel(client, settings, tmp_path)

    start = time.monotonic()
    result = k.run("three files")
    elapsed = time.monotonic() - start

    assert result["status"] == "done"
    for n in ("a.txt", "b.txt", "c.txt"):
        assert (tmp_path / "ws" / n).read_text() == f"write {n}"
    assert client.peak == 3, "all three juniors should be working at once"
    assert elapsed < 0.8, f"took {elapsed:.2f}s; sequential would be ~0.9s"
    report = k.procs["m0"].messages[2]["content"][0]["content"]
    assert report.count("=== subtask") == 3
    assert sorted(k.procs["m0"].files_written) == ["a.txt", "b.txt", "c.txt"]


def test_delegate_parallel_enforces_limit(settings, tmp_path):
    settings.limits.max_parallel = 2
    subtasks = [{"task": f"t{i}", "tier": "junior", "review": False} for i in range(3)]
    client = ParallelFake([tool("delegate_parallel", subtasks=subtasks), text("ok")])
    settings.review_final_answer = False
    k = make_kernel(client, settings, tmp_path)
    k.run("too many")
    err = k.procs["m0"].messages[2]["content"][0]
    assert err["is_error"] and "at most 2" in err["content"]
    assert len(k.procs) == 1  # nothing was spawned


# -- shell runtime container -------------------------------------------------

def _docker_ok():
    return shutil.which("docker") and subprocess.run(
        ["docker", "image", "inspect", "python:3.12-slim"], capture_output=True
    ).returncode == 0


@pytest.fixture
def docker_tmp(tmp_path):
    """A temp dir the container can mount. On macOS, Colima and other Lima-based Docker
    setups share only the home folder with their VM, not pytest's /var/folders tmp_path
    (Docker then mounts an empty root-owned dir: 'Permission denied')."""
    if sys.platform != "darwin":
        yield tmp_path
        return
    d = Path(tempfile.mkdtemp(prefix="aos-test-", dir=Path.home()))
    try:
        yield d
    finally:
        shutil.rmtree(d, ignore_errors=True)


@pytest.fixture
def shell_kernel(settings, docker_tmp):
    settings.workspace = str(docker_tmp / "ws")  # the folder the container mounts
    settings.limits.runtime_image = "python:3.12-slim"  # has bash; no build needed
    settings.limits.shell_requires_approval = None  # default: no approval in container
    settings.limits.shell_timeout_s = 5
    k = make_kernel(FakeClient({}, []), settings, docker_tmp,
                    approve=lambda _: pytest.fail("container shell should not ask"))
    yield k
    k.runtime.shutdown()


def sh(k, proc, command, session="main"):
    out, err = k.syscall(proc, "run_shell", {"command": command, "session": session})
    assert not err, out
    return out


@pytest.mark.skipif(not _docker_ok(), reason="docker or python:3.12-slim not available")
def test_shell_isolation(shell_kernel, docker_tmp):
    k = shell_kernel
    s = k.spawn("senior", "t", k.spawn("manager", "g", None))

    out = sh(k, s, "echo hi > made.txt && cat made.txt")
    assert out.startswith("exit=0") and "hi" in out
    assert (docker_tmp / "ws" / "made.txt").read_text() == "hi\n"
    assert (docker_tmp / "ws" / "made.txt").stat().st_uid == os.getuid()

    net = "python -c \"import socket; socket.create_connection(('1.1.1.1', 53), 3)\""
    assert not sh(k, s, net).startswith("exit=0")  # no network
    assert "READONLY" in sh(k, s, "touch /etc/x 2>/dev/null || echo READONLY")
    assert "NOHOST" in sh(k, s, f"ls {docker_tmp} 2>/dev/null || echo NOHOST")
    assert "EPERM" in sh(k, s, "unshare -U true 2>/dev/null || echo EPERM")  # seccomp


@pytest.mark.skipif(not _docker_ok(), reason="docker or python:3.12-slim not available")
def test_shell_sessions_persist(shell_kernel):
    k = shell_kernel
    m = k.spawn("manager", "g", None)
    a, b = k.spawn("junior", "a", m), k.spawn("junior", "b", m)

    sh(k, a, "mkdir -p sub && cd sub && export GREETING=hello")
    out = sh(k, a, 'pwd; echo "$GREETING"')
    assert "/workspace/sub" in out and "hello" in out           # state persists
    out = sh(k, a, 'pwd; echo "[$GREETING]"', session="other")
    assert "/workspace\n" in out and "[]" in out               # separate session
    out = sh(k, b, 'echo "[$GREETING]"')
    assert "[]" in out                                         # separate agent

    out = sh(k, a, "echo 'unbalanced")
    assert "exit=2" in out or "exit=1" in out                  # syntax error, no hang
    out = sh(k, a, "cat")                                      # reads stdin: no hang
    assert out.startswith("exit=0")

    out = sh(k, a, "sleep 30")
    assert "exit=timeout" in out and "killed" in out
    assert "/workspace/sub" in sh(k, a, "pwd")                 # survived the timeout


def test_host_shell_still_needs_approval(settings, tmp_path):
    settings.limits.shell_mode = "host"
    settings.limits.shell_requires_approval = None
    k = make_kernel(FakeClient({}, []), settings, tmp_path, approve=lambda _: False)
    assert k.shell_needs_approval()
    s = k.spawn("senior", "t", k.spawn("manager", "g", None))
    out, err = k.syscall(s, "run_shell", {"command": "echo hi", "session": "main"})
    assert err and "denied" in out


# -- desktop control ----------------------------------------------------------

from agentic_os.desktop import DesktopHalted, resized_size


class FakeDesktop:
    mode = "docker"
    url = "http://localhost:6080/"

    def __init__(self, halt_on_click=False):
        self.actions = []
        self.started = 0
        self.halt_on_click = halt_on_click

    def start(self):
        self.started += 1

    def screenshot(self):
        return b"\x89PNG-fake"

    def shot_size(self):
        return (1280, 800)

    def click(self, x, y, button, double):
        if self.halt_on_click:
            raise DesktopHalted("failsafe: mouse in corner")
        self.actions.append(("click", x, y, button, double))

    def type_text(self, text):
        self.actions.append(("type", text))

    def settle(self):
        pass


def test_desktop_tools_only_for_workers(settings, tmp_path):
    k = make_kernel(FakeClient({}, []), settings, tmp_path)
    m = k.spawn("manager", "g", None)
    assert not any(t["name"].startswith("desktop_") for t in k.tools_for(m))

    kd = Kernel(FakeClient({}, []), settings, state_dir=str(tmp_path / ".aos2"),
                desktop=FakeDesktop())
    m = kd.spawn("manager", "g", None)
    s = kd.spawn("senior", "t", m)
    assert not any(t["name"].startswith("desktop_") for t in kd.tools_for(m))
    assert {"desktop_screenshot", "desktop_click", "desktop_type"} <= {
        t["name"] for t in kd.tools_for(s)}
    assert "untrusted" in kd.system_prompt(s)
    assert "delegate desktop tasks" in kd.system_prompt(m)


def test_desktop_click_returns_screenshot_to_model(settings, tmp_path):
    desk = FakeDesktop()
    client = FakeClient(
        scripts={
            "claude-opus-5-5": [tool("delegate", task="click it", tier="junior", review=False),
                                text("done")],
            "claude-haiku-5-5": [tool("desktop_click", x=10, y=20, button="left", double=False),
                                 text("clicked")],
        },
        verdicts=[],
    )
    settings.review_final_answer = False
    k = Kernel(client, settings, state_dir=str(tmp_path / ".aos"), desktop=desk)
    result = k.run("click")
    assert result["status"] == "done"
    assert desk.actions == [("click", 10, 20, "left", False)] and desk.started == 1
    blocks = k.procs["j1"].messages[2]["content"][0]["content"]
    assert blocks[0]["type"] == "text" and "OK: left click at (10, 20)" in blocks[0]["text"]
    assert blocks[1]["type"] == "image" and blocks[1]["source"]["media_type"] == "image/png"
    assert list((tmp_path / ".aos" / "screens").glob("*-j1.png"))
    assert k._desktop_owner is None  # released when the agent finished


def test_desktop_lock_one_agent_at_a_time(settings, tmp_path):
    k = Kernel(FakeClient({}, []), settings, state_dir=str(tmp_path / ".aos"),
               desktop=FakeDesktop())
    m = k.spawn("manager", "g", None)
    a, b = k.spawn("junior", "a", m), k.spawn("junior", "b", m)
    out, err = k.syscall(a, "desktop_screenshot", {})
    assert not err
    out, err = k.syscall(b, "desktop_type", {"text": "hi"})
    assert err and "in use by j1" in out
    k._release_desktop(a)
    out, err = k.syscall(b, "desktop_type", {"text": "hi"})
    assert not err


def test_desktop_failsafe_halts_run(settings, tmp_path):
    client = FakeClient(
        scripts={
            "claude-opus-5-5": [tool("delegate", task="click", tier="junior", review=False)],
            "claude-haiku-5-5": [tool("desktop_click", x=1, y=1, button="left", double=False)],
        },
        verdicts=[],
    )
    k = Kernel(client, settings, state_dir=str(tmp_path / ".aos"),
               desktop=FakeDesktop(halt_on_click=True))
    result = k.run("x")
    assert result["status"] == "halted" and "failsafe" in result["answer"]


def test_screenshot_sizes_fit_image_limits():
    assert resized_size(1280, 800) == (1280, 800)
    w, h = resized_size(1920, 1080)
    assert (w, h) == (1456, 819)


# -- browser (Playwright MCP) --------------------------------------------------

class FakeWeb:
    def __init__(self):
        self.calls = []

    def tool_specs(self):
        return [{"name": "browser_navigate", "description": "Navigate to a URL",
                 "input_schema": {"type": "object", "properties": {"url": {"type": "string"}},
                                  "required": ["url"]}}]

    def call(self, pid, name, args):
        self.calls.append((pid, name, args))
        return f"- Page URL: {args['url']}\n- link \"Docs\" [ref=e3]", [], False

    def shutdown(self):
        self.calls.append("shutdown")


def test_browser_tools_routed_through_kernel(settings, tmp_path):
    web = FakeWeb()
    client = FakeClient(
        scripts={
            "claude-opus-5-5": [tool("delegate", task="look it up", tier="junior",
                                     review=False), text("done")],
            "claude-haiku-5-5": [tool("browser_navigate", url="https://example.org"),
                                 text("read it")],
        },
        verdicts=[],
    )
    settings.review_final_answer = False
    k = Kernel(client, settings, state_dir=str(tmp_path / ".aos"), web=web)
    result = k.run("browse")

    assert result["status"] == "done"
    assert web.calls[0] == ("j1", "browser_navigate", {"url": "https://example.org"})
    assert web.calls[-1] == "shutdown"
    tool_result = k.procs["j1"].messages[2]["content"][0]
    assert "[ref=e3]" in tool_result["content"]
    manager_tools = {t["name"] for t in client.calls[0]["tools"]}
    assert "browser_navigate" not in manager_tools          # managers delegate the web
    junior_call = next(c for c in client.calls if c["model"] == "claude-haiku-5-5")
    assert "browser_navigate" in {t["name"] for t in junior_call["tools"]}
    assert "accessibility snapshot" in junior_call["system"]
    assert "delegate anything that needs the web" in client.calls[0]["system"]


def test_workspace_path_forms(settings, tmp_path):
    k = make_kernel(FakeClient({}, []), settings, tmp_path)
    j = k.spawn("junior", "t", k.spawn("senior", "t", k.spawn("manager", "g", None)))
    for path in ("a.txt", "/workspace/a.txt", str(tmp_path / "ws" / "a.txt")):
        out, err = k.syscall(j, "write_file", {"path": path, "content": path})
        assert not err and "a.txt" in out, out
    out, err = k.syscall(j, "write_file", {"path": "/etc/passwd", "content": "x"})
    assert err and "escapes" in out
    out, err = k.syscall(j, "read_file", {"path": "/workspace/../etc/passwd"})
    assert err and "escapes" in out


# -- shared context: memory, briefs, messages, board ---------------------------

def test_memory_ranks_and_recalls(tmp_path):
    from agentic_os.memory import Memory
    m = Memory(tmp_path / "mem.jsonl")
    m.write("deploy", "The staging server deploys with make deploy-staging", "j1")
    m.write("prefs", "The user prefers Python and short answers", "m0", pinned=True)
    m.write("tests", "Run the tests with pytest -q before reporting", "s1")
    m.write("csv", "CSV files in data/ use semicolons as separators", "j2")
    # Ranked, stemmed, no exact-phrase requirement.
    assert m.search("how do we deploy to staging")[0]["key"] == "deploy"
    assert m.search("testing")[0]["key"] == "tests"
    # Recall: pinned notes always, plus notes clearly related to the task.
    keys = [e["key"] for e in m.recall("Parse the CSV files in data/ and plot them")]
    assert keys == ["prefs", "csv"]
    assert [e["key"] for e in m.recall("Write a haiku")] == ["prefs"]


def test_brief_gives_goal_team_board_and_memory(settings, tmp_path):
    k = make_kernel(FakeClient({}, []), settings, tmp_path)
    k.memory.write("csv", "CSV files in data/ use semicolons", "x")
    k.goal = "Analyse the sales CSV files and write a report"
    m0 = k.spawn("manager", k.goal, None)
    m0.status = "running"
    k.bus.send("m0", "all", "Plan: s1 parses the CSV files, then j writes the report")
    s1 = k.spawn("senior", "Parse the CSV files in data/", m0)
    b = k.brief(s1, s1.task)
    assert "Overall goal (from the user):\nAnalyse the sales CSV" in b
    assert "Chain of command: m0 → s1" in b
    assert "- m0: manager, running" in b and "- s1 (you): senior, assigned by m0" in b
    assert "[m0] Plan: s1 parses" in b
    assert "CSV files in data/ use semicolons" in b
    assert b.endswith("Your task:\nParse the CSV files in data/")
    # The root manager's brief has no team section, just memory.
    assert "Team" not in k.brief(m0, m0.task)


def test_messages_ride_along_on_tool_results(settings, tmp_path):
    k = make_kernel(FakeClient({}, []), settings, tmp_path)
    m0 = k.spawn("manager", "goal", None)
    j1, j2 = k.spawn("junior", "api", m0), k.spawn("junior", "client", m0)
    for p in (m0, j1, j2):
        p.status = "running"
    out, err = k.syscall(j1, "send_message", {"to": "j2", "text": "API is GET /items"})
    assert not err and out == "sent to j2"
    out, err = k.syscall(j2, "list_dir", {"path": "."})
    assert "<messages>\n[j1 → to you] API is GET /items\n</messages>" in out
    out, _ = k.syscall(j2, "list_dir", {"path": "."})
    assert "<messages>" not in out  # delivered once
    # Board notes reach everyone but the sender.
    k.syscall(j2, "send_message", {"to": "all", "text": "client uses requests"})
    assert "[j2 → board] client uses requests" in k.syscall(j1, "list_dir", {"path": "."})[0]
    assert "<messages>" not in k.syscall(j2, "list_dir", {"path": "."})[0]
    # Ancestors are waiting for the report; unknown ids are refused.
    out, err = k.syscall(j1, "send_message", {"to": "m0", "text": "hi"})
    assert err and "put this in your report" in out
    out, err = k.syscall(j1, "send_message", {"to": "j9", "text": "hi"})
    assert err and "no agent" in out


def test_read_messages_waits_for_a_sibling(settings, tmp_path):
    k = make_kernel(FakeClient({}, []), settings, tmp_path)
    m0 = k.spawn("manager", "goal", None)
    j1, j2 = k.spawn("junior", "a", m0), k.spawn("junior", "b", m0)
    for p in (m0, j1, j2):
        p.status = "running"
    threading.Timer(0.3, lambda: k.syscall(j1, "send_message",
                                           {"to": "j2", "text": "schema ready"})).start()
    t = time.monotonic()
    out, err = k.syscall(j2, "read_messages", {"wait_seconds": 5})
    assert not err and "[j1 → to you] schema ready" in out and "Team now:" in out
    assert time.monotonic() - t < 3


def test_ask_user_only_when_someone_can_answer(settings, tmp_path):
    settings.review_final_answer = False
    asked = []
    client = FakeClient({"claude-opus-5-5": [tool("ask_user", questions=[{"question": "Tone?",
                                                     "options": ["Formal", "Casual"]}]),
                                             text("Wrote it casually.")]}, [])
    k = Kernel(client, settings, state_dir=str(tmp_path / ".aos"),
               ask=lambda pid, q, items: asked.append((pid, q, items)) or "casual")
    result = k.run("write a note", history="User: hi\nAgentic OS: hello")
    assert result["status"] == "done" and asked == [
        ("m0", "Tone?\n   a. Formal\n   b. Casual",
         [{"question": "Tone?", "options": ["Formal", "Casual"]}])]
    m0 = k.procs["m0"]
    assert m0.messages[2]["content"][0]["content"] == "The user answered:\ncasual"
    assert "Conversation so far" in m0.messages[0]["content"]
    no_ask = make_kernel(FakeClient({}, []), settings, tmp_path)
    p = no_ask.spawn("manager", "x", None)
    assert "ask_user" not in {t["name"] for t in no_ask.tools_for(p)}


def test_agents_are_told_to_wrap_up_near_the_budget(settings, tmp_path):
    settings.review_final_answer = False
    settings.limits.budget_warning = 0.0  # warn from the first tool call
    client = FakeClient({"claude-opus-5-5": [tool("memory_search", query="a"),
                                             tool("memory_search", query="b"),
                                             text("Partial: did a, b is next.")]}, [])
    k = make_kernel(client, settings, tmp_path)
    result = k.run("do a and b")
    m0 = k.procs["m0"]
    results = [m["content"][0]["content"] for m in m0.messages
               if m["role"] == "user" and isinstance(m["content"], list)]
    assert "<budget>" in results[0] and "Wrap up now" in results[0]
    assert "<budget>" not in results[1]  # once per agent
    assert result["processes"][0]["report"] == "Partial: did a, b is next."


def test_built_in_manual_in_memory(settings, tmp_path):
    # Agents can't see the dashboard: the manual tells them what the system offers.
    k = make_kernel(FakeClient({}, []), settings, tmp_path)
    for i in range(15):  # the user's own pins don't push the manual out
        k.memory.write(f"pref{i}", f"preference {i}", "m0", pinned=True)
    m0 = k.spawn("manager", "post on my linkedin about my robotics paper", None)
    b = k.brief(m0, m0.task)
    assert "[aos:overview] You run inside Agentic OS" in b
    assert "[aos:connections-linkedin]" in b and "Token Generator" in b
    assert "[aos:files-from-user]" not in b
    b = k.brief(m0, "here is my CV, review it")
    assert "[aos:files-from-user]" in b and "[aos:connections-linkedin]" not in b
    # Unrelated tasks get only the overview, not topic notes pulled in by common words.
    b = k.brief(m0, "Write a Python script that prints the first 20 primes")
    assert "[aos:overview]" in b and b.count("[aos:") == 1
    # Agents can look topics up, but can't overwrite the manual.
    out, err = k.syscall(m0, "memory_search", {"query": "aos continue budget"})
    assert not err and "[aos:budget-continue]" in out
    out, err = k.syscall(m0, "memory_write", {"key": "aos:overview", "note": "x"})
    assert err and "built-in manual" in out
