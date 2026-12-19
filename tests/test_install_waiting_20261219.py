"""An install held back by a goal waiting for the user's answer is visible."""
from __future__ import annotations

import re
from pathlib import Path

from agentic_os import manual
from agentic_os.daemon import Daemon

ROOT = Path(__file__).resolve().parent.parent


class Pend:
    def pending(self): return {"id": "u1"}


class NoPend:
    def pending(self): return None


def _wait(d, text="Publish this post?", deadline=True):
    g = d.submit("post")
    g.status, g.question = "running", text
    d.running[g.id] = None
    if deadline:
        d._deadlines[g.id] = d.clock() + 3600
    return g


def test_null_when_nothing_runs(tmp_path):
    d = Daemon(tmp_path, selfup=Pend())
    assert d.summary()["install_waiting_on"] is None


def test_populated_while_goal_waits(tmp_path):
    d = Daemon(tmp_path, selfup=Pend())
    g = _wait(d)
    w = d.summary()["install_waiting_on"]
    assert len(w) == 1 and w[0]["goal"] == g.id
    assert w[0]["question"] == "Publish this post?" and w[0]["timeout_at"]


def test_timeout_at_is_utc_iso_string(tmp_path):
    d = Daemon(tmp_path, selfup=Pend())
    _wait(d)
    t = d.summary()["install_waiting_on"][0]["timeout_at"]
    assert re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ", t)


def test_timeout_at_is_null_without_a_recorded_deadline(tmp_path):
    d = Daemon(tmp_path, selfup=Pend())
    g = _wait(d, deadline=False)
    w = d.summary()["install_waiting_on"]
    assert w == [{"goal": g.id, "question": "Publish this post?", "timeout_at": None}]


def test_null_when_no_upgrade_pending(tmp_path):
    d = Daemon(tmp_path, selfup=NoPend())
    _wait(d)
    assert d.summary()["install_waiting_on"] is None


def test_null_when_a_goal_is_actually_working(tmp_path):
    d = Daemon(tmp_path, selfup=Pend())
    _wait(d)
    b = d.submit("busy")
    b.status = "running"
    d.running[b.id] = None
    assert d.summary()["install_waiting_on"] is None


def test_real_question_records_deadline_then_clears(tmp_path):
    import threading, time
    d = Daemon(tmp_path, selfup=Pend(), answer_timeout=5)
    g = d.submit("x")
    g.status = "running"
    d.running[g.id] = None
    t = threading.Thread(target=lambda: d._asker(g)("p", "Publish?"))
    t.start()
    for _ in range(100):
        if g.question:
            break
        time.sleep(0.02)
    w = d.summary()["install_waiting_on"]
    assert w and w[0]["goal"] == g.id and w[0]["question"] == "Publish?"
    assert w[0]["timeout_at"]
    d.answer(g.id, "Publish")
    t.join(5)
    assert d.summary()["install_waiting_on"] is None


def test_dashboard_markup():
    h = (ROOT / "agentic_os/ui/dashboard.html").read_text()
    assert "Install waiting:" in h and "is waiting for your answer" in h
    assert "install_waiting_on" in h and "installWaitHtml(installWaiting)" in h
    assert "installWaitHtml(installWaiting.filter" in h  # the goal page
    assert "Roll back the last upgrade" in h


def test_dashboard_escapes_goal_question_and_time():
    """Model-written text must go through the dashboard's esc() helper."""
    h = (ROOT / "agentic_os/ui/dashboard.html").read_text()
    fn = h[h.index("function installWaitHtml"):]
    fn = fn[:fn.index("\n}")]
    assert "${esc(w.goal)}" in fn
    assert "esc(shortText(w.question, 120))" in fn
    assert "esc(new Date(w.timeout_at).toLocaleString())" in fn
    # the only unescaped uses are `cond ? ... : ""` conditions, never output
    assert fn.count("${w.question ?") == 1 and fn.count("${w.timeout_at ?") == 1
    assert "${w.goal" not in fn


def test_docs_current():
    # README.md is not in the self-upgrade snapshot, so check it only when present.
    src = (ROOT / "agentic_os/manual.py").read_text()
    texts = [src]
    readme_path = ROOT / "README.md"
    if readme_path.exists():
        texts.append(readme_path.read_text())
    for t in texts:
        assert "30 minutes" not in t and "Install waiting" in t
        assert "approval_wait_hours" in t and "agents_decide" in t
