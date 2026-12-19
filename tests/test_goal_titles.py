"""Short goal titles: pure helper, continue chains, and the API fields."""
from __future__ import annotations

import json
import urllib.request

from agentic_os.daemon import Daemon, Goal
from agentic_os.titles import goal_title, short_title

CONT = ("Continue where the previous run stopped. Don't redo work that's already done: "
        "check the workspace.")


def test_plain_sentence():
    assert short_title("Write a haiku about autumn.") == "Write a haiku about autumn"


def test_first_sentence_only():
    assert short_title("Fix the login bug. Then add tests for it.") == "Fix the login bug"


def test_very_long_text_is_cut_with_ellipsis():
    t = short_title("one two three four five six seven eight nine ten eleven")
    assert t == "one two three four five six seven eight…"


def test_multiline_numbered_markdown():
    text = "\n\n  1. Research the **top five** robot vacuums\n2. Compare prices\n3. Write a report"
    assert short_title(text) == "Research the top five robot vacuums"


def test_heading_bold_code_link():
    assert short_title("## **Build** `dashboard` for [the docs](http://x.y/z)") == \
        "Build dashboard for the docs"
    assert short_title("> - _Summarise_ this") == "Summarise this"


def test_empty():
    for t in ("", "   \n\t ", None, "***", "# "):
        assert short_title(t) == "Untitled goal"


def mk(i, text, follow=None):
    return Goal(id=i, goal=text, budget=1, follow_up=follow)


def test_continued_known_parent_and_chain():
    a = mk("a", "Plan the Lisbon trip itinerary")
    b = mk("b", CONT, "a")
    c = mk("c", CONT, "b")
    goals = {"a": a, "b": b, "c": c}
    assert goal_title(a, goals) == "Plan the Lisbon trip itinerary"
    assert goal_title(b, goals) == "Plan the Lisbon trip itinerary (continued)"
    assert goal_title(c, goals) == "Plan the Lisbon trip itinerary (continued)"


def test_followup_reply_uses_root_title():
    a = mk("a", "Plan the trip")
    b = mk("b", "Make it cheaper", "a")
    assert goal_title(b, {"a": a, "b": b}) == "Plan the trip (continued)"


def test_unknown_parent_and_cycle():
    assert goal_title(mk("b", CONT, "zz"), {}) == "Continued goal"
    assert goal_title(mk("b", CONT), {}) == "Continued goal"
    x, y = mk("x", CONT, "y"), mk("y", CONT, "x")
    assert goal_title(x, {"x": x, "y": y}) == "Continued goal"


def test_api_json_carries_title(tmp_path):
    d = Daemon(tmp_path, backend="api", kernel_factory=lambda *_: None)
    d.goals["a"] = mk("a", "# Plan the Lisbon trip\nwith details")
    d.goals["b"] = mk("b", CONT, "a")
    d.goals["a"].status = d.goals["b"].status = "done"
    server = d.serve("127.0.0.1", 0)
    import threading
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{server.server_address[1]}"

    def get(path):
        req = urllib.request.Request(base + path,
                                     headers={"Authorization": f"Bearer {d.token}"})
        return json.load(urllib.request.urlopen(req))

    try:
        listing = {g["id"]: g for g in get("/api/state")["goals"]}
        assert listing["a"]["title"] == "Plan the Lisbon trip"
        assert listing["b"]["title"] == "Plan the Lisbon trip (continued)"
        assert get("/api/goals/b")["title"] == "Plan the Lisbon trip (continued)"
    finally:
        server.shutdown()
