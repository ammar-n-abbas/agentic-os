"""Learning from feedback: lessons, reflection, and their use in briefs and reviews."""

from __future__ import annotations

import json
import threading
import time

from agentic_os.learning import Lessons, episode_text, reflect

from test_daemon import agentd, wait_for  # noqa: F401  (fixture)
from test_kernel import FakeClient, make_kernel, settings, text, tool  # noqa: F401


def add(kind, text_, roles, strength="inferred", topic=""):
    return {"op": "add", "id": "", "text": text_, "applies_to": roles, "kind": kind,
            "topic": topic, "strength": strength, "why": "test"}


def test_explicit_lessons_are_active_inferred_need_evidence(tmp_path):
    L = Lessons(tmp_path / "l.json")
    L.apply([add("preference", "Prefers browser apps", ["manager"], "explicit"),
             add("practice", "Run the sim headless before reporting", ["senior"])], "g1")
    pref, prac = L.all()
    assert pref["status"] == "active" and prac["status"] == "candidate"
    L.apply([{"op": "reinforce", "id": prac["id"], "text": "", "applies_to": [],
              "kind": "practice", "topic": "", "strength": "inferred", "why": "again"}], "g2")
    prac = L.all()[1]
    assert prac["status"] == "active" and prac["sources"] == ["g1", "g2"]
    # The user's own edits are never overwritten by reflection.
    L.edit(pref["id"], "edit", "Prefers browser apps with no install")
    L.apply([{"op": "retire", "id": pref["id"], "text": "", "applies_to": [], "kind":
              "preference", "topic": "", "strength": "inferred", "why": "x"}], "g3")
    assert L.all()[0]["status"] == "active"
    L.edit(prac["id"], "delete")
    assert len(L.all()) == 1


def test_lessons_reach_the_right_agents(tmp_path):
    L = Lessons(tmp_path / "l.json")
    L.apply([add("preference", "Wants short answers", ["manager", "junior"], "explicit"),
             add("avoid", "Don't sign in to LinkedIn; offer the PDF export", ["manager"],
                 "explicit", "linkedin profile"),
             add("practice", "Write tests first for parsers", ["junior"], "explicit",
                 "csv parser")], "g1")
    mgr = [x["text"] for x in L.for_agent("manager", "improve my LinkedIn profile")]
    assert mgr == ["Wants short answers", "Don't sign in to LinkedIn; offer the PDF export"]
    jr = [x["text"] for x in L.for_agent("junior", "write a haiku")]
    assert jr == ["Wants short answers"]  # the parser practice isn't related
    assert L.taste() == "- Wants short answers"


class FakeReflector:
    def __init__(self, changes):
        self.changes, self.prompts = changes, []

    def structured(self, **kw):
        self.prompts.append(kw["prompt"])
        return {"changes": self.changes}


def test_episode_carries_every_signal():
    goal = {"goal": "build a walking sim", "status": "done", "spent_usd": 0.4, "budget": 2,
            "answer": "Built it.", "verdict": "approve", "rating": -1,
            "feedback": "too slow, and I wanted 3D"}
    events = [{"event": "spawn", "pid": "s1", "role": "senior", "parent": "m0", "task": "build"},
              {"event": "question", "pid": "m0", "text": "Browser or desktop?"},
              {"event": "answer", "pid": "m0", "text": "browser", "answered": True},
              {"event": "syscall", "name": "run_shell"},
              {"event": "verdict", "pid": "s1", "decision": "revise", "summary": "no tests"}]
    t = episode_text(goal, [{"goal": "hi", "answer": "hello"}], events,
                     [{"goal": "make it 3D"}])
    for needle in ("Browser or desktop?", "User answered: browser", "revise - no tests",
                   "USER RATING: thumbs down", "too slow, and I wanted 3D",
                   "followed up with: make it 3D", "run_shell x1", "follows up on"):
        assert needle in t, needle


def test_reflection_applies_changes(tmp_path):
    L = Lessons(tmp_path / "l.json")
    fake = FakeReflector([add("preference", "Wants 3D simulations", ["manager"], "explicit")])
    changes = reflect(fake, L, "episode text", "g9")
    assert changes[0]["text"] == "Wants 3D simulations" and L.active()[0]["sources"] == ["g9"]
    assert "<current_lessons>\n(none yet)" in fake.prompts[0]


def test_brief_and_council_use_lessons(settings, tmp_path):  # noqa: F811
    L = Lessons(tmp_path / "l.json")
    L.apply([add("preference", "Wants short answers", ["manager"], "explicit")], "g1")
    settings.review_final_answer = True
    client = FakeClient({"claude-opus-5-5": [text("Short answer.")]},
                        [{"decision": "approve", "summary": "ok", "required_changes": []}])
    from agentic_os.kernel import Kernel
    k = Kernel(client, settings, state_dir=str(tmp_path / ".aos"), lessons=L)
    k.run("explain DNS")
    assert "Lessons from past work with this user" in k.procs["m0"].messages[0]["content"]
    hat_prompts = [(lambda m: m if isinstance(m, str) else "".join(b["text"] for b in m))(
                           c["messages"][0]["content"]) for c in client.calls
                   if c.get("output_config", {}).get("format")]
    assert hat_prompts and all("<user_preferences" in p and "Wants short answers" in p
                               for p in hat_prompts)


def test_rating_triggers_reflection(agentd):  # noqa: F811
    d, api, _ = agentd
    fake = FakeReflector([add("avoid", "Don't over-explain", ["manager"], "explicit")])
    d._reflect_backend = fake
    threading.Thread(target=d.reflector, daemon=True).start()
    g = api.post("/api/goals", {"goal": "explain dns"})
    wait_for(api, g["id"], {"done"})
    api.post(f"/api/goals/{g['id']}/feedback", {"rating": -1, "comment": "way too long"})
    end = time.time() + 5
    while len(fake.prompts) < 2 and time.time() < end:  # goal finished + feedback
        time.sleep(0.05)
    assert "USER COMMENT: way too long" in fake.prompts[-1]
    detail = api.get(f"/api/goals/{g['id']}")
    assert detail["rating"] == -1 and detail["learned"][0]["text"] == "Don't over-explain"
    lessons = api.get("/api/lessons")
    lid = lessons[0]["id"]
    assert api.post(f"/api/lessons/{lid}", {"op": "retire"})["status"] == "retired"
    mine = api.post("/api/lessons", {"text": "Use metric units", "applies_to": ["junior"]})
    assert mine["status"] == "active" and mine["by_user"]
