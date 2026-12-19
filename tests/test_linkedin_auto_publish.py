"""Opt-in 'LinkedIn: publish scheduled posts without asking me' (linkedin_auto_publish).
The LinkedIn HTTP call is a fake: nothing is ever posted for real."""

from __future__ import annotations

import json

from agentic_os.daemon import Daemon
from test_daemon import agentd  # noqa: F401 (fixture)
from test_connectors import FakeLinkedIn, connected, kernel_with
from test_kernel import text, tool


def make(tmp_path):
    return Daemon(tmp_path / "state", backend="api", kernel_factory=lambda *_: None)


def goal(d, scheduled):
    return d.submit("post", 1.0, schedule="sch1" if scheduled else None)


def run_post(tmp_path, d, g, answer="Don't publish"):
    fake = FakeLinkedIn()
    li = connected(tmp_path, fake)
    k, asked = kernel_with(tmp_path, li, [tool("linkedin_post", text="Hello auto"),
                                          text("done")], answer)
    k.auto_publish = lambda: d.auto_publish_allowed(g)
    k.run("post")
    return k, fake, asked


def test_default_is_off(tmp_path):
    d = make(tmp_path)
    assert d.options["linkedin_auto_publish"] is False
    assert d.auto_publish_allowed(goal(d, True)) is False


def test_off_and_scheduled_still_asks(tmp_path):
    d = make(tmp_path)
    k, fake, asked = run_post(tmp_path, d, goal(d, True))
    assert len(asked) == 1 and fake.posts == []


def test_on_but_not_scheduled_still_asks(tmp_path):
    d = make(tmp_path)
    d.set_options({"linkedin_auto_publish": True})
    k, fake, asked = run_post(tmp_path, d, goal(d, False))
    assert len(asked) == 1 and fake.posts == []


def test_on_and_scheduled_publishes_without_asking_and_logs(tmp_path):
    d = make(tmp_path)
    d.set_options({"linkedin_auto_publish": True})
    k, fake, asked = run_post(tmp_path, d, goal(d, True))
    assert asked == []
    assert len(fake.posts) == 1 and fake.posts[0]["commentary"] == "Hello auto"
    msg = str(k.procs["j1"].messages)
    assert "Published on LinkedIn (urn:li:share:42)" in msg and "AUTO-PUBLISHED" in msg
    events = [json.loads(x) for x in (tmp_path / ".aos" / "audit.jsonl").read_text().splitlines()]
    ev = [e for e in events if e["event"] == "linkedin_post"]
    assert len(ev) == 1 and ev[0]["auto"] is True and ev[0]["ok"] is True
    assert ev[0]["text"] == "Hello auto" and ev[0]["post_id"] == "urn:li:share:42" and ev[0]["at"]


def test_run_now_goal_counts_as_scheduled(tmp_path):
    d = make(tmp_path)
    s = d.schedules.add(dict(name="D", goal="g", time="09:00", budget=1.0))
    g = d.run_schedule_now(s.id)
    d.set_options({"linkedin_auto_publish": True})
    assert d.auto_publish_allowed(g) is True


def test_setting_must_be_exactly_true(tmp_path):
    d = make(tmp_path)
    d.options["linkedin_auto_publish"] = "yes"
    assert d.auto_publish_allowed(goal(d, True)) is False


def test_only_scheduler_paths_set_goal_schedule(tmp_path):
    import re
    from pathlib import Path
    src = Path(__file__).parent.parent / "agentic_os"
    hits = []
    for f in src.glob("*.py"):
        for n, line in enumerate(f.read_text().splitlines(), 1):
            if re.search(r"schedule=(?!schedule\)|None)", line) and "def submit" not in line:
                hits.append((f.name, line.strip()))
    assert hits == [("daemon.py", "g = self.submit(s.goal, s.budget, schedule=sid)")], hits


def test_api_goal_with_setting_on_still_asks_even_if_body_claims_schedule(agentd):
    d, api, _ = agentd
    d.set_options({"linkedin_auto_publish": True})
    g = api.post("/api/goals", {"goal": "say hi", "schedule": "fake", "budget": 0.5})
    assert d.goals[g["id"]].schedule is None
    assert d.auto_publish_allowed(d.goals[g["id"]]) is False


def test_follow_up_and_continue_goals_are_not_scheduled(tmp_path):
    d = make(tmp_path)
    d.set_options({"linkedin_auto_publish": True})
    s = d.schedules.add(dict(name="D", goal="g", time="09:00", budget=1.0))
    g = d.run_schedule_now(s.id)
    g.status = "done"
    f = d.submit("more", 1.0, follow_up=g.id)
    assert f.schedule is None and d.auto_publish_allowed(f) is False


def test_one_auto_publish_per_goal_second_post_asks(tmp_path):
    d = make(tmp_path)
    d.set_options({"linkedin_auto_publish": True})
    g = goal(d, True)
    fake = FakeLinkedIn()
    li = connected(tmp_path, fake)
    k, asked = kernel_with(tmp_path, li, [tool("linkedin_post", text="First"),
                                          tool("linkedin_post", text="Second"),
                                          text("done")], "Don't publish")
    k.auto_publish = lambda: d.auto_publish_allowed(g)
    k.run("post twice")
    assert len(asked) == 1 and "Second" in asked[0][0]["question"]
    assert [p["commentary"] for p in fake.posts] == ["First"]  # HTTP post ran once


def test_agents_have_no_tool_that_changes_settings():
    from pathlib import Path
    from agentic_os import kernel, connectors
    import re
    src = Path(kernel.__file__).parent
    for f in src.glob("*.py"):
        if f.name in ("daemon.py", "kernel.py"):
            continue
        assert "linkedin_auto_publish" not in f.read_text(), f.name
    ks = (src / "kernel.py").read_text()
    # kernel only receives a read-only callback; it never touches the settings file
    assert "set_options" not in ks and "settings.json" not in ks


def test_dashboard_feed_line_escapes_everything():
    from pathlib import Path
    h = (Path(__file__).parent.parent / "agentic_os/ui/dashboard.html").read_text()
    line = [l for l in h.splitlines() if 'case "linkedin_post"' in l][0]
    for field in ("e.at", "e.post_id", "e.error"):
        assert f"esc({field})" in line
    assert "short(e.text" in line  # short() applies esc()


def test_resumed_goal_cannot_auto_publish_again(tmp_path):
    d = make(tmp_path)
    d.set_options({"linkedin_auto_publish": True})
    g = goal(d, True)
    fake = FakeLinkedIn()
    li = connected(tmp_path, fake)
    mark = lambda w: d.mark_auto_published(g, w)  # noqa: E731
    k1, asked1 = kernel_with(tmp_path, li, [tool("linkedin_post", text="First"), text("ok")],
                             "Don't publish")
    k1.auto_publish, k1.auto_publish_mark = (lambda: d.auto_publish_allowed(g)), mark
    k1.run("post")
    assert asked1 == [] and g.auto_published == "urn:li:share:42"
    # saved to goals.json, so a restarted daemon still knows
    d2 = Daemon(tmp_path / "state", backend="api", kernel_factory=lambda *_: None)
    assert d2.goals[g.id].auto_published == "urn:li:share:42"
    assert d2.options["linkedin_auto_publish"] is True
    # resume: a brand-new kernel for the same goal posts again -> must ask
    k2, asked2 = kernel_with(tmp_path / "r", li, [tool("linkedin_post", text="Again"), text("ok")],
                             "Don't publish")
    k2.auto_publish, k2.auto_publish_mark = (lambda: d2.auto_publish_allowed(d2.goals[g.id])), mark
    k2.run("post again")
    assert len(asked2) == 1 and "Again" in asked2[0][0]["question"]
    assert [p["commentary"] for p in fake.posts] == ["First"]


def test_audit_log_keeps_the_full_post_text(tmp_path):
    d = make(tmp_path)
    d.set_options({"linkedin_auto_publish": True})
    g = goal(d, True)
    long_text = ("Story line. " * 200).strip()  # ~2400 chars, well over 600
    fake = FakeLinkedIn()
    li = connected(tmp_path, fake)
    k, asked = kernel_with(tmp_path, li, [tool("linkedin_post", text=long_text), text("ok")],
                           "Don't publish")
    k.auto_publish = lambda: d.auto_publish_allowed(g)
    k.run("post long")
    assert asked == [] and fake.posts[0]["commentary"] == long_text
    events = [json.loads(x) for x in (tmp_path / ".aos" / "audit.jsonl").read_text().splitlines()]
    ev = [e for e in events if e["event"] == "linkedin_post"]
    assert len(ev) == 1 and len(long_text) > 600 and ev[0]["text"] == long_text


def test_failed_auto_publish_retry_falls_back_to_asking(tmp_path):
    d = make(tmp_path)
    d.set_options({"linkedin_auto_publish": True})
    g = goal(d, True)
    fake = FakeLinkedIn()
    fake.not_ready = 1000  # LinkedIn keeps refusing the first post
    li = connected(tmp_path, fake)
    marks = []
    k, asked = kernel_with(tmp_path, li, [tool("linkedin_post", text="First"),
                                          tool("linkedin_post", text="Retry"),
                                          text("done")], "Don't publish")
    k.auto_publish = lambda: d.auto_publish_allowed(g)
    k.auto_publish_mark = lambda w: (marks.append(w), d.mark_auto_published(g, w))
    k.run("post, fail, retry")
    assert marks == ["attempted"]  # the one auto-publish was spent on the failed try
    assert fake.posts == []
    assert len(asked) == 1 and "Retry" in asked[0][0]["question"]
    assert d.auto_publish_allowed(g) is False  # also after a resume: 'attempted' blocks it


def test_continue_of_scheduled_goal_does_not_inherit_auto_publish(tmp_path):
    d = make(tmp_path)
    d.set_options({"linkedin_auto_publish": True})
    s = d.schedules.add(dict(name="D", goal="g", time="09:00", budget=1.0))
    g = d.run_schedule_now(s.id)
    assert d.auto_publish_allowed(g) is True
    g.status = "halted"
    from agentic_os.daemon import STOPPED
    assert g.status in STOPPED
    c = d.continue_goal(g.id)
    assert c.follow_up == g.id and c.schedule is None
    assert d.auto_publish_allowed(c) is False


def test_child_agent_of_unscheduled_goal_asks_even_with_setting_on(tmp_path):
    # kernel_with makes the post from a delegated junior (a child of the manager)
    d = make(tmp_path)
    d.set_options({"linkedin_auto_publish": True})
    g = goal(d, False)
    k, fake, asked = run_post(tmp_path, d, g)
    assert k.procs["j1"].parent is not None
    assert len(asked) == 1 and fake.posts == []


def test_terminal_run_has_no_auto_publish(tmp_path):
    from pathlib import Path
    cli = (Path(__file__).parent.parent / "agentic_os/cli.py").read_text()
    assert "auto_publish" not in cli and "schedule" not in cli


def test_resume_requeues_the_same_goal_record_not_a_new_one():
    from pathlib import Path
    src = (Path(__file__).parent.parent / "agentic_os/daemon.py").read_text()
    body = src.split("def _resume_due", 1)[1].split("\n    def ", 1)[0]
    assert 'g.status, g.resume_at, g.resume_ts = "queued", None, None' in body
    assert "submit(" not in body  # no new goal, so `auto_published` carries over
