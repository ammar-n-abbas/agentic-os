"""Upgrade 20261219 part 1: approval_wait_hours and agents_decide."""

from __future__ import annotations

import json
import threading
from pathlib import Path

import pytest

from agentic_os import selfupgrade as su
from agentic_os.config import Settings
from agentic_os.daemon import Daemon, DEFAULT_APPROVAL_WAIT_HOURS
from agentic_os.kernel import Kernel

from test_connectors import FakeLinkedIn, connected
from test_kernel import FakeClient, settings, text, tool  # noqa: F401
from test_selfupgrade import kernel_with_selfup


@pytest.fixture(autouse=True)
def shipped(tmp_path, monkeypatch):
    """An installed project file with known dependencies (the baseline for 'new packages')."""
    d = tmp_path / "shipped"
    d.mkdir()
    (d / "pyproject.toml").write_text('[project]\nname="x"\ndependencies=["anthropic"]\n')
    monkeypatch.setattr(su, "shipped_project", lambda: d)
    return d


def _events(k, name):
    return [json.loads(x) for x in (k.state / "audit.jsonl").read_text().splitlines()
            if json.loads(x).get("event") == name]


# -- ask_user ----------------------------------------------------------------------

def _ask_kernel(tmp_path, decide):
    s = Settings(workspace=str(tmp_path / "ws"))
    s.review_final_answer = False
    client = FakeClient({"claude-opus-5-5": [
        tool("ask_user", questions=[{"question": "Tone?", "options": ["Formal", "Casual"]}]),
        text("done")]}, [])
    asked = []
    k = Kernel(client, s, state_dir=str(tmp_path / ".aos"),
               ask=lambda pid, q, items: asked.append(items) or "Casual",
               agents_decide=(lambda: decide) if decide is not None else None)
    return k, asked


def test_ask_user_auto_decides_when_on(tmp_path):
    k, asked = _ask_kernel(tmp_path, True)
    p = k.spawn("manager", "g", None)
    out, err = k.syscall(p, "ask_user", {"questions": [{"question": "Tone?",
                                                         "options": ["Formal", "Casual"]}]})
    assert not err and asked == []
    for word in ("best judgement", "safest", "Assumptions", "password"):
        assert word in out
    ev = _events(k, "ask_user_auto_decided")
    assert ev and "Tone?" in ev[0]["text"]
    assert not _events(k, "question")


@pytest.mark.parametrize("decide", [False, None])
def test_ask_user_asks_when_off(tmp_path, decide):
    k, asked = _ask_kernel(tmp_path, decide)
    p = k.spawn("manager", "g", None)
    out, err = k.syscall(p, "ask_user", {"questions": [{"question": "Tone?",
                                                         "options": ["Formal", "Casual"]}]})
    assert asked and "The user answered:\nCasual" in out
    assert not _events(k, "ask_user_auto_decided")


def test_linkedin_post_still_asks_with_agents_decide_on(tmp_path):
    fake = FakeLinkedIn()
    li = connected(tmp_path, fake)
    s = Settings(workspace=str(tmp_path / "ws"))
    s.review_final_answer = False
    client = FakeClient({"claude-opus-5-5": [
        tool("delegate", task="post it", tier="junior", review=False), text("done")],
        "claude-haiku-5-5": [tool("linkedin_post", text="Hello network"), text("posted")]}, [])
    asked = []
    k = Kernel(client, s, state_dir=str(tmp_path / ".aos"), connectors=li,
               ask=lambda pid, q, items: asked.append(items) or "Don't publish",
               agents_decide=lambda: True)
    k.run("post hello")
    assert asked and asked[0][0]["options"] == ["Publish", "Don't publish"]
    assert fake.posts == []


def test_upgrade_install_approval_still_asks_and_waits_with_agents_decide_on(
        tmp_path, monkeypatch):
    """agents_decide only affects ask_user: an upgrade that needs the user (it touches a
    safety-critical file) still goes to the user and waits approval_wait_hours."""
    d = Daemon(tmp_path / "d")
    d.set_options({"approval_wait_hours": 3, "agents_decide": True})
    g = d.submit("x")
    waited = []
    monkeypatch.setattr(threading.Event, "wait", lambda self, t=None: waited.append(t) or False)
    k, selfup, ws, asked, _ran = kernel_with_selfup(tmp_path / "k")
    k._ask = d._asker(g)          # the daemon's real asker (the wait comes from the setting)
    k.agents_decide = lambda: d.options["agents_decide"]
    (ws / "agentic-os" / "pyproject.toml").write_text(
        '[project]\nname="x"\ndependencies=["anthropic"]\n')
    f = ws / "agentic-os" / "agentic_os" / "kernel.py"      # protected file
    f.write_text(f.read_text() + "\n# change\n")
    m0 = k.spawn("manager", "g", None)
    k.syscall(m0, "propose_upgrade", {"summary": "touch approvals"})
    assert waited == [3 * 3600]                  # it went to the user and waited 3 hours
    assert selfup.pending() is None              # unanswered: not approved
    assert not _events(k, "upgrade_approved")
    assert not _events(k, "ask_user_auto_decided")


def test_shell_approval_still_asks_with_agents_decide_on(settings, tmp_path):
    """Operator approvals (host shell; desktop/browser tools keep theirs) are untouched."""
    settings.limits.shell_mode = "host"
    settings.limits.shell_requires_approval = None
    seen = []
    k = Kernel(FakeClient({}, []), settings, state_dir=str(tmp_path / ".aos"),
               approve=lambda m: seen.append(m) or False, agents_decide=lambda: True)
    s = k.spawn("senior", "t", k.spawn("manager", "g", None))
    out, err = k.syscall(s, "run_shell", {"command": "echo hi", "session": "main"})
    assert seen and err and "denied" in out


def _stub_mcp(monkeypatch):
    """web.py imports the mcp package, which isn't installed everywhere; a stub is enough."""
    import sys
    import types
    if "mcp" in sys.modules:
        return
    m = types.ModuleType("mcp")
    m.ClientSession = m.StdioServerParameters = object
    c = types.ModuleType("mcp.client")
    st = types.ModuleType("mcp.client.stdio")
    st.stdio_client = lambda *a, **k: None
    m.client, c.stdio = c, st
    for n, mod in (("mcp", m), ("mcp.client", c), ("mcp.client.stdio", st)):
        monkeypatch.setitem(sys.modules, n, mod)
    monkeypatch.delitem(sys.modules, "agentic_os.web", raising=False)


# -- settings and timeout ------------------------------------------------------------

def test_defaults_and_persistence(tmp_path):
    d = Daemon(tmp_path)
    o = d.options
    assert o["approval_wait_hours"] == DEFAULT_APPROVAL_WAIT_HOURS == 24
    assert o["agents_decide"] is True
    assert d.answer_timeout == 24 * 3600
    d.set_options({"approval_wait_hours": 2.5, "agents_decide": False})
    d2 = Daemon(tmp_path)
    assert d2.options["approval_wait_hours"] == 2.5
    assert d2.options["agents_decide"] is False
    assert d2.answer_timeout == 2.5 * 3600


@pytest.mark.parametrize("low,want", [(0.4, 0.5), (0, 0.5), (-1, 0.5), (169, 168), (500, 168)])
def test_wait_hours_clamps(tmp_path, low, want):
    d = Daemon(tmp_path)
    assert d.set_options({"approval_wait_hours": low})["approval_wait_hours"] == want
    assert d.options["approval_wait_hours"] == want
    assert d.answer_timeout == want * 3600


@pytest.mark.parametrize("bad", ["x", True, None, float("nan"), [1]])
def test_wait_hours_rejects_bad_types(tmp_path, bad):
    d = Daemon(tmp_path)
    with pytest.raises(ValueError):
        d.set_options({"approval_wait_hours": bad})
    assert d.options["approval_wait_hours"] == 24


@pytest.mark.parametrize("ok", [0.5, 168, "12", 1])
def test_wait_hours_accepted(tmp_path, ok):
    d = Daemon(tmp_path)
    assert d.set_options({"approval_wait_hours": ok})["approval_wait_hours"] == float(ok)


def test_bad_saved_wait_hours_is_clamped(tmp_path):
    (tmp_path / ".aos").mkdir()
    (tmp_path / ".aos" / "settings.json").write_text('{"approval_wait_hours": 9999}')
    assert Daemon(tmp_path).options["approval_wait_hours"] == 168


def test_question_waits_approval_wait_hours(tmp_path, monkeypatch):
    d = Daemon(tmp_path)
    d.set_options({"approval_wait_hours": 0.5})
    g = d.submit("x")
    waited = []
    monkeypatch.setattr(threading.Event, "wait", lambda self, t=None: waited.append(t) or False)
    assert d._asker(g)("m0", "Publish?") is None
    assert waited == [1800.0]
    d.set_options({"approval_wait_hours": 100})
    d._asker(g)("m0", "Publish?")
    assert waited[-1] == 100 * 3600


def test_kernel_gets_live_settings(tmp_path, monkeypatch):
    _stub_mcp(monkeypatch)
    d = Daemon(tmp_path, backend="api", make_client=lambda: FakeClient({}, []))
    d.set_options({"agents_decide": False})
    k = d._make_kernel(d.submit("x"))
    assert k.agents_decide() is False
    assert k.approval_wait_hours() == 24
    d.set_options({"agents_decide": True, "approval_wait_hours": 5})
    assert k.agents_decide() is True and k.approval_wait_hours() == 5


def test_settings_round_trip_and_panel_markup(tmp_path):
    """The dashboard saves with POST of {key: value} -> Daemon.set_options; both settings
    round-trip, bad values are refused, and the Settings panel has both controls."""
    d = Daemon(tmp_path)
    out = d.set_options({"approval_wait_hours": "36", "agents_decide": False})
    assert out["approval_wait_hours"] == 36.0 and out["agents_decide"] is False
    assert Daemon(tmp_path).options["approval_wait_hours"] == 36.0
    assert d.set_options({"approval_wait_hours": 0.1})["approval_wait_hours"] == 0.5
    assert d.set_options({"approval_wait_hours": 500})["approval_wait_hours"] == 168
    html = (Path(__file__).parent.parent / "agentic_os" / "ui" / "dashboard.html").read_text()
    assert 'id="c-wait"' in html and 'min="0.5"' in html and 'max="168"' in html
    assert 'id="c-decide"' in html and "approval_wait_hours" in html
    assert '"agents_decide"' in html
