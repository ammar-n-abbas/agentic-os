"""Rendering tests for the redesigned console (pure functions + compose(), no curses)."""
import time

from agentic_os import console as c

NOW = time.time()
G = c.GLYPHS_SAFE


def text(items):
    return [c.seg_text(i["segs"]) for i in items]


def ev(event, **kw):
    return {"event": event, "ts": NOW, **kw}


def goal(i, status="done", created=None, **kw):
    return {"id": i, "goal": kw.pop("goal", f"goal {i}"), "status": status,
            "created": created if created is not None else NOW - 100, "spent_usd": 0.5, **kw}


# -- events -> sentences -------------------------------------------------------
def test_event_sentences():
    evs = [
        ev("spawn", pid="m0", role="manager", task="Plan it"),
        ev("spawn", pid="j1", role="junior", parent="m0", task="Publish the approved post"),
        ev("syscall", pid="j1", name="run_shell", args={"command": "cat post.md"}),
        ev("shell", pid="j1", exit=0),
        ev("syscall", pid="j1", name="run_shell", args={"command": "false"}),
        ev("shell", pid="j1", exit=1),
        ev("syscall_err", pid="j1", name="read_file", error="no such file"),
        ev("message", pid="s1", to="m0", text="done"),
        ev("message", pid="s1", to="all", text="hello"),
        ev("question", pid="m0", text="Publish?"),
        ev("answer", answered=True, text="Publish"),
        ev("verdict", pid="m0", decision="approve", scores={"white": 4, "black": 5}),
        ev("memory_write", pid="m0", key="topic", pinned=False),
        ev("run_start", budget_usd=10),
        ev("run_end", status="done", spent_usd=1.5),
        ev("parallel", pid="m0", children=["j1", "j2"]),
    ]
    t = text(c.narrate(evs))
    assert "m0 (manager) asked j1 (junior) to: Publish the approved post" in t
    assert any(x.startswith("m0 (manager) started on your goal") for x in t)
    assert any("j1 ran: cat post.md" in x and "exit 0" in x for x in t)
    assert any("j1 ran: false" in x and "exit 1" in x for x in t)
    assert not any(x.startswith("j1 shell finished") for x in t)  # joined, not repeated
    assert any("read_file failed: no such file" in x for x in t)
    assert "s1 → m0: done" in t and "s1 → board: hello" in t
    assert any("asks you: Publish?" in x for x in t)
    assert "you answered: Publish" in t
    assert any(x.startswith("Council: ") and "white 4, black 5" in x for x in t)
    assert "m0 saved to memory: topic" in t
    assert any(x.startswith("Run started") for x in t)
    assert any(x.startswith("Run finished") and "$1.50" in x for x in t)
    assert any("started in parallel: j1, j2" in x for x in t)


def test_internal_events_hidden_then_debug():
    evs = [ev("turn_allowance", pid="m0", granted=25), ev("lessons_used", ids=["9ff147"]),
           ev("budget_gate", pid="m0"), ev("evidence_check", pid="m0"),
           ev("memory_recall", pid="m0", keys=["a"]), ev("llm_call", pid="m0"),
           ev("message", pid="m0", to="j1", text="hi")]
    quiet = text(c.narrate(evs))
    assert quiet == ["m0 → j1: hi"]
    loud = text(c.narrate(evs, debug=True))
    assert len(loud) > 1 and any("turn_allowance" in x for x in loud)


# -- grouping ----------------------------------------------------------------
def test_pinning_running_and_question_first():
    goals = [goal("a", "done"), goal("b", "running"), goal("c", "done", question="Q?")]
    ents = c.list_entries(goals, ["b"])
    ids = [e["g"]["id"] for e in ents if e["kind"] == "goal"]
    assert ids[:2] == ["c", "b"] and ids[2] == "a"
    assert ents[0]["kind"] == "section"
    assert c.nav_order(ents) == [2, 1, 0]


def test_continue_grouping_and_collapse():
    p = goal("p", created=NOW - 1000, goal="Parent goal")
    kids = [goal(f"k{i}", created=NOW - 900 + i, follow_up="p",
                 goal="Continue where the previous run stopped") for i in range(3)]
    ents = c.list_entries([*kids[::-1], p])
    assert [e["kind"] for e in ents] == ["section", "goal", "more"]
    assert ents[2]["n"] == 3 and "3 more runs" in ents[2]["text"]
    full = c.list_entries([*kids[::-1], p], expand=True)
    assert [e.get("depth") for e in full if e["kind"] == "goal"] == [0, 1, 1, 1]
    two = c.list_entries([kids[1], kids[0], p])
    assert [e["kind"] for e in two] == ["section", "goal", "goal", "goal"]
    assert not any("Continue where" in c.seg_text(
        c.goal_row_segs(e, 100, NOW, G, False, {}, [])) for e in two if e.get("depth"))


def test_list_window_scrolls():
    assert c.list_window(10, 9, 0, 4) == 6
    assert c.list_window(10, 0, 6, 4) == 0
    assert c.list_window(3, 2, 0, 4) == 0


# -- status / colour / glyphs -------------------------------------------------
def test_status_mapping():
    for st, style in [("done", "ok"), ("running", "run"), ("paused", "warn"), ("queued", "warn"),
                      ("failed", "err"), ("error", "err"), ("halted", "err"),
                      ("budget_exceeded", "err"), ("cancelled", "dim"), ("interrupted", "dim")]:
        assert c.status_style({"status": st})[0] == style
    assert c.status_style({"status": "done", "question": "Q"})[0] == "ask"


def test_ascii_fallback_and_utf8_choice():
    assert c.glyph_set(utf8=False) is c.GLYPHS_ASCII
    assert c.glyph_set(utf8=True, mode="ascii") is c.GLYPHS_ASCII
    assert c.glyph_set(utf8=True, mode="fancy")["child"] == "↳"
    assert all(ord(ch) < 128 for v in c.GLYPHS_ASCII.values() for ch in v)
    assert c.GLYPHS_ASCII["child"] == "+-" and c.GLYPHS_SAFE["child"] == "└"
    import os
    os.environ.pop("AOS_CONSOLE_GLYPHS", None)
    os.environ["TERM"] = "xterm"
    assert c.glyph_set(utf8=True, mode="")["child"] == "↳"
    assert c.glyph_set(utf8=True, mode="vga")["child"] == "└"


def test_rel_time():
    assert c.rel_time(NOW - 300, NOW) == "5m ago"
    assert c.rel_time(NOW - 2 * 86400, NOW) == "2d ago"


# -- token never shown ------------------------------------------------------------
URLS = ["http://192.168.1.50:7979/?token=tok_SECRET", "http://h:7979/#token=tok_SECRET",
        "http://h:7979/t/tok_SECRET", "http://user:tok_SECRET@h:7979/"]


class FakeApi:
    base = "http://127.0.0.1:7979"

    def __init__(self):
        self.posts = []

    def get(self, path):
        if path == "/api/state":
            return {"goals": [goal("a", "running", question="Q?")], "running": ["a"]}
        if path.endswith("/events") or "/events?" in path:
            return {"events": [ev("message", pid="m0", to="j1", text="hi")], "next": 1}
        return {"id": "a", "goal": "x", "status": "running", "result": "# T\n- a", "events": [],
                "question": "Q?", "questions": [{"question": "Q?", "options": ["Yes", "No"]}]}

    def post(self, path, body=None):
        self.posts.append((path, body))
        return {}


def test_safe_url_strips_token():
    for u in URLS:
        assert "SECRET" not in c.safe_url(u)
    assert c.safe_url(URLS[0]) == "http://192.168.1.50:7979"


def test_token_never_on_screen():
    for u in URLS:
        con = c.Console(FakeApi(), u)
        con.state = {"goals": [goal("a", "running", question="Q?")], "running": ["a"],
                     "backend": "subscription", "spent_usd": 3}
        for view in ("activity", "answer"):
            con.view = view
            for size in ((50, 160), (24, 80)):
                scr = "\n".join(con.compose(*size, now=NOW).text())
                assert "SECRET" not in scr and "token=" not in scr
        assert "SECRET" not in c.header_line(con.state, True, u)
        assert "SECRET" not in con.msg and "SECRET" not in "\n".join(con.pane_lines(80))
        assert "SECRET" not in c.seg_text(con.footer_rows(160))


def test_header_has_marker_not_pipe_artifact():
    h = c.seg_text(c.header_segs({"running": ["a1"], "goals": [], "spent_usd": 1,
                                   "backend": "subscription"}, True, "http://localhost:7979", 160, NOW, G))
    assert "1 running: a1" in h and "$1.00 spent" in h and "localhost:7979" in h
    assert "| " not in h.replace("│", "")


# -- markdown, wrapping, answers ---------------------------------------------------
def test_markdown():
    rows = c.render_markdown("# Title\n\n- bullet **bold**\n1. first\n`code` and [site](http://x.y)\n", 60, G)
    t = [c.seg_text(r) for r in rows]
    joined = "\n".join(t)
    assert "Title" in joined and "**" not in joined and "`" not in joined and "](" not in joined
    assert any("bullet bold" in x and x.lstrip().startswith(G["bullet"]) for x in t)
    assert any("1." in x and "first" in x for x in t)
    assert "code" in joined and "site" in joined
    styles = {s for r in rows for _, s in r}
    assert len(styles) > 1


def test_wrap_hanging_indent():
    lines = c.wrap_segs([("word " * 30, "base")], 40, first=[("> ", "bold")], rest=[("  ", "base")])
    assert len(lines) > 1
    t = [c.seg_text(x) for x in lines]
    assert t[0].startswith("> ") and all(x.startswith("  ") for x in t[1:])
    assert all(c.strw(x) <= 40 for x in t)


def test_numbered_answer_mapping_and_post():
    assert c.resolve_answer("2", ["Publish", "Don't"]) == "Don't"
    assert c.resolve_answer("9", ["a"]) == "9" and c.resolve_answer("hello", ["a"]) == "hello"
    api = FakeApi()
    con = c.Console(api)
    con.state = {"goals": [goal("a", "running", question="Q?")], "running": ["a"]}
    con.poll()
    con.answer("2")
    assert api.posts[-1] == ("/api/goals/a/answer", {"text": "No"})


def test_question_card_numbered():
    rows = c.question_card({"questions": [{"question": "Go?", "options": ["Yes", "No"]}]}, "m0", 60, 0, G)
    t = [c.seg_text(r) for r in rows]
    assert any("[1] Yes" in x for x in t) and any("[2] No" in x for x in t)


def test_keys_toggle_debug_and_fold():
    con = c.Console(FakeApi())
    con.handle_key(c.curses.KEY_F3)
    assert con.expand is True
    con.handle_key("\x15")
    assert con.buf == ""
    assert con.command("/fold") and con.expand is False


# -- old keys and commands (curses-free: handle_key / command against a recording API) ----------
class RecApi(FakeApi):
    def __init__(self, goals):
        super().__init__()
        self.goals = goals

    def get(self, path):
        if path == "/api/state":
            return {"goals": self.goals, "running": [g["id"] for g in self.goals if g["status"] == "running"]}
        if "/events" in path:
            return {"events": [], "next": 0}
        return {"id": "x", "goal": "x", "status": "done", "result": "# T\nbody", "events": []}

    def post(self, path, body=None):
        self.posts.append((path, body))
        return {"id": "new1"}


def mk(n_extra=0):
    goals = [goal("k2", created=NOW - 50, follow_up="p", goal="reply"),
             goal("k1", created=NOW - 60, follow_up="p"),
             goal("run1", "running", created=NOW - 10),
             goal("p", created=NOW - 70)]
    goals += [goal(f"o{i}", created=NOW - 1000 - i) for i in range(n_extra)]
    con = c.Console(RecApi(goals))
    con.poll()
    return con


def type_line(con, text):
    for ch in text:
        con.handle_key(ch)
    return con.handle_key("\n")


def test_updown_walks_display_order_with_children_and_scrolls():
    con = mk(30)
    order = [e["g"]["id"] for e in con.entries() if e["kind"] == "goal"]
    assert order[:4] == ["run1", "p", "k1", "k2"]  # pinned, then history, then its children
    seen = []
    con.sel = con.state["goals"].index(next(g for g in con.state["goals"] if g["id"] == "run1"))
    for _ in range(len(order) - 1):
        seen.append(con.state["goals"][con.sel]["id"])
        con.handle_key(c.curses.KEY_DOWN)
    seen.append(con.state["goals"][con.sel]["id"])
    assert seen == order
    for _ in range(5):
        con.handle_key(c.curses.KEY_UP)
    assert con.state["goals"][con.sel]["id"] == order[-6]
    ents = con.entries()
    pos = [i for i, e in enumerate(ents) if e["kind"] == "goal" and e["i"] == con.sel][0]
    top = c.list_window(len(ents), pos, 0, 10)
    assert top <= pos < top + 10 and top > 0
    for _ in range(100):
        con.handle_key(c.curses.KEY_UP)
    assert con.state["goals"][con.sel]["id"] == "run1"


def test_tab_paging_backspace_ctrl_u_enter():
    con = mk()
    con.handle_key("\t")
    assert con.view == "answer"
    con.handle_key(c.curses.KEY_NPAGE)
    con.handle_key(c.curses.KEY_PPAGE)
    con.handle_key("\t")
    assert con.view == "activity"
    con.handle_key(c.curses.KEY_PPAGE)
    assert con.scroll > 0
    con.handle_key(c.curses.KEY_NPAGE)
    assert con.scroll == 0
    for ch in "abc":
        con.handle_key(ch)
    con.handle_key(c.curses.KEY_BACKSPACE)
    assert con.buf == "ab"
    con.handle_key("\x15")
    assert con.buf == ""
    type_line(con, "do a thing")
    assert con.api.posts[-1] == ("/api/goals", {"goal": "do a thing"})
    assert con.buf == ""


def test_slash_commands():
    con = mk()
    con.sel = 3  # goal "p" (done)
    api = con.api
    type_line(con, "/reply make it longer")
    assert api.posts[-1] == ("/api/goals", {"goal": "make it longer", "follow_up": "p"})
    con.sel = 3
    type_line(con, "/continue")
    assert api.posts[-1] == ("/api/goals/p/continue", {})
    con.sel = 3
    type_line(con, "/continue 4")
    assert api.posts[-1] == ("/api/goals/p/continue", {"budget": 4.0})
    con.sel = 3
    type_line(con, "/continue abc")
    assert "usage" in con.msg
    con.sel = 3
    type_line(con, "/good")
    assert api.posts[-1] == ("/api/goals/p/feedback", {"rating": 1, "comment": ""})
    type_line(con, "/bad too long")
    assert api.posts[-1] == ("/api/goals/p/feedback", {"rating": -1, "comment": "too long"})
    type_line(con, "/cancel")
    assert api.posts[-1][0] == "/api/goals/p/cancel"
    type_line(con, "/cancel run1")
    assert api.posts[-1][0] == "/api/goals/run1/cancel"
    type_line(con, "/help")
    assert con.show_help and "/reply" in con.msg
    type_line(con, "/nonsense")
    assert "unknown command" in con.msg


def test_login_and_quit_commands():
    con = mk()
    called = []
    con.login = lambda: called.append(1)
    assert type_line(con, "/login") is True and called == [1]
    for q in ("/quit", "/q", "/exit"):
        assert type_line(con, q) is False


# -- polish round ---------------------------------------------------------------
def _rows(con, h=50, w=160):
    return con.compose(h, w, now=NOW).text()


def test_list_rows_tree_and_no_status_prefix():
    gs = [goal("p1", goal="Create a walking simulation page", created=NOW - 4 * 86400),
          goal("c1", goal="Continue where the previous run stopped", follow_up="p1",
               created=NOW - 3 * 86400)]
    ents = c.list_entries(gs, [])
    by_id = {x["id"]: x for x in gs}
    for g in (c.GLYPHS_UTF8, c.GLYPHS_ASCII):
        rows = [c.seg_text(c.goal_row_segs(e, 76, NOW, g, False, by_id, [])) for e in ents
                if e["kind"] == "goal"]
        assert rows[0].startswith(" " + g["done"] + " p1")
        assert rows[1].startswith("   " + g["child"] + " " + g["done"] + " c1")
        assert all(len(r) == 76 for r in rows)
    q = [goal("q1", "running", question="Q?", goal="Post today's update")]
    row = c.seg_text(c.goal_row_segs(c.list_entries(q, ["q1"])[1], 76, NOW, c.GLYPHS_UTF8, False, {}, ["q1"]))
    assert "waiting for you" not in row and "Post today's update" in row


def test_list_gets_wide_share_at_160():
    con = c.Console(FakeApi())
    con.state = {"goals": [goal("a", goal="x" * 200)], "running": []}
    line = _rows(con)[4]
    assert 70 <= line.index("│") <= 78
    assert c.Console(FakeApi()).compose(24, 80, now=NOW).text()[4].index("│") <= 34


def test_running_marker_and_money_format():
    assert c.GLYPHS_UTF8["running"] == "●" and c.GLYPHS_ASCII["running"] == "*"
    h = c.seg_text(c.header_segs({"running": ["a1"], "goals": [], "spent_usd": 24.04,
                                  "backend": "subscription"}, True, "", 160, NOW, c.GLYPHS_UTF8))
    assert "● 1 running" in h and "$24.04 spent" in h
    h2 = c.seg_text(c.header_segs({"goals": [], "spent_usd": 24.0}, True, "", 160, NOW, c.GLYPHS_UTF8))
    assert "$24.00 spent" in h2


def test_detail_pad_and_blockquote_glyph():
    con = c.Console(FakeApi())
    con.state = {"goals": [goal("a", "done")], "running": []}
    con.view = "answer"
    con.poll()
    con.detail = {"id": "a", "goal": "x", "status": "done", "answer": "> quoted words", "spent_usd": 1}
    lines = _rows(con)
    assert all(l[lines[3].index("│") + 1] == " " for l in lines[3:9] if "│" in l)
    assert any("▏ quoted" in l for l in lines) and not any("││" in l for l in lines)
    assert c.seg_text(c.render_markdown("> q", 20, c.GLYPHS_ASCII)[0]).startswith("> q")


def test_question_banner_when_other_goal_selected():
    con = c.Console(FakeApi())
    con.poll()
    con.state = {"goals": [goal("q1", "running", question="Q?"), goal("d1", "done")],
                 "running": ["q1"]}
    con.sel = 1
    con.detail = {"id": "d1", "goal": "old", "status": "done", "answer": "fine", "spent_usd": 1}
    con.qdetail = {"id": "q1", "asked_by": "m0", "question": "Go?",
                   "questions": [{"question": "Go?", "options": ["Yes", "No"]}]}
    assert con.selected_waiting_question() is None and con.banner_question() == "q1"
    assert con.waiting_question() == "q1"
    t = "\n".join(con.pane_lines(100))
    assert "q1 is waiting for your answer: Go?" in t and "to it)" in t
    assert "type 1" not in t and "Enter" not in t and "[1] Yes" not in t
    assert con.prompt_text()[0] == "goal > "
    con.sel = 0
    con.detail = {"id": "q1", "goal": "q", "status": "running", "spent_usd": 1,
                  "asked_by": "m0", "question": "Go?",
                  "questions": [{"question": "Go?", "options": ["Yes", "No"]}]}
    assert "[1] Yes" in "\n".join(con.pane_lines(100))
    assert con.prompt_text()[0] == "answer q1 [1-2] > "


class QApi(FakeApi):
    token = "tok_SECRET123"

    def get(self, path):
        if path == "/api/state":
            return {"goals": [goal("q1", "running", question="Q?"), goal("d1", "done")],
                    "running": ["q1"]}
        if "/events" in path:
            return {"events": [], "next": 0}
        gid = path.split("/")[3]
        base = {"id": gid, "goal": gid, "status": "done", "spent_usd": 1}
        if gid == "q1":
            base.update(status="running", question="Go?", asked_by="m0",
                        questions=[{"question": "Go?", "options": ["Yes", "No"]}])
        return base

    def post(self, path, body=None):
        self.posts.append((path, body))
        return {"id": "newgoal"}


def test_number_key_answers_only_the_selected_goal():
    api = QApi()
    con = c.Console(api)
    con.poll()
    con.sel = 1  # d1 (done); q1 is waiting but not selected
    con.poll()
    con.handle_key("1")
    con.handle_key("\n")
    assert not any(p.endswith("/answer") for p, _ in api.posts)
    assert api.posts[-1] == ("/api/goals", {"goal": "1"})  # plain text starts a goal, as before
    api.posts.clear()
    con.sel = 0
    con.poll()
    assert con.prompt_text()[0] == "answer q1 [1-2] > "
    con.handle_key("1")
    con.handle_key("\n")
    assert api.posts[0] == ("/api/goals/q1/answer", {"text": "Yes"})


def test_reply_still_follows_up_selected_goal():
    api = QApi()
    con = c.Console(api)
    con.poll()
    con.sel = 1
    con.poll()
    con.command("/reply do more")
    assert api.posts[0] == ("/api/goals", {"goal": "do more", "follow_up": "d1"})


def test_header_lists_each_goal_once():
    state = {"goals": [goal("a41c9e", "running"), goal("7be210", "running", question="Q?"),
                       goal("d1", "done")], "running": ["a41c9e", "7be210"],
             "backend": "subscription", "spent_usd": 1}
    h = c.seg_text(c.header_segs(state, True, "http://localhost:7979", 160, NOW, G))
    assert "1 running: a41c9e" in h and "1 waiting for you: 7be210" in h
    run_part, wait_part = h.split("waiting for you")
    assert "7be210" not in run_part and "a41c9e" not in wait_part
    # only waiting goals: no 'idle', no running group
    h2 = c.seg_text(c.header_segs({"goals": [goal("w", "running", question="Q")], "running": ["w"]},
                                  True, "", 160, NOW, G))
    assert "idle" not in h2 and "running:" not in h2 and "waiting for you: w" in h2


def test_status_colours():
    def colour(st, **kw):
        return c.style_colors(c.status_style({"status": st, **kw})[0])[0]
    GREEN, RED, YELLOW, CYAN = 2, 1, 3, 6
    assert colour("done") == GREEN
    assert colour("running") == YELLOW and colour("paused") == YELLOW and colour("queued") == YELLOW
    assert colour("failed") == RED and colour("error") == RED
    assert colour("running", question="Q") == CYAN
    assert c.style_colors(c.status_style({"status": "cancelled"})[0]) == c.STYLES["dim"]
    assert c.STYLES["dim"][0] == 0 and c.STYLES["dim"][2]  # bold black = dark grey


def test_markdown_soft_breaks_and_hard_breaks():
    r = lambda t, w=60: [c.seg_text(x) for x in c.render_markdown(t, w)]
    assert r("every number was\nchecked against\nthe sources") == ["every number was checked against the sources"]
    assert r("one  \ntwo\\\nthree") == ["one", "two", "three"]
    assert r("para\n\nnext") == ["para", "", "next"]
    assert r("- a\n  b\n- c\n1. x\ny") == ["• a b", "• c", "1. x y"]
    assert r("intro\n- item\n> quote\n# H") [0:2] == ["intro", "• item"]
    assert r("text\n```\ncode\n```") == ["text", "  code"]


def test_goal_title_wraps_as_one_paragraph():
    con = c.Console(FakeApi())
    con.state = {"goals": [goal("a", "done")]}
    con.detail = {"id": "a", "goal": "Draft a post\nwith links\nto sources", "status": "done",
                  "spent_usd": 1}
    first = con.pane_lines(60)[0]
    assert first == "Draft a post with links to sources"


def test_links_render_without_double_bracket():
    t = c.seg_text(c.render_markdown("(see [GXO release](https://x))", 60)[0])
    assert t == "(see GXO release <https://x>)"
    assert "))" not in t


def test_dashboard_host_env(monkeypatch):
    con = c.Console(FakeApi(), "http://192.168.1.50:7979/?token=tok_SECRET123")
    monkeypatch.delenv("AOS_CONSOLE_DASHBOARD_HOST", raising=False)
    assert con.display_url() == "http://192.168.1.50:7979"
    monkeypatch.setenv("AOS_CONSOLE_DASHBOARD_HOST", "localhost")
    assert con.display_url() == "http://localhost:7979"
    monkeypatch.setenv("AOS_CONSOLE_DASHBOARD_HOST", "evil/?token=x")
    assert con.display_url() == "http://192.168.1.50:7979"  # invalid value ignored


def test_token_redacted_everywhere_normal_and_debug():
    tok = "tok_SECRET123"

    class Api(QApi):
        def get(self, path):
            if path == "/api/state":
                return {"goals": [goal("q1", "running", question="Q " + tok, goal=f"use {tok}"),
                                  goal("d1", "failed", error=f"boom {tok}")],
                        "running": ["q1"], "backend": "subscription", "spent_usd": 1}
            if "/events" in path:
                return {"events": [ev("syscall", pid="j1", name="run_shell",
                                      args={"command": f"curl http://h/?token={tok}"}),
                                   ev("message", pid="m0", to="j1", text=f"the token is {tok}"),
                                   ev("memory_recall", pid="m0", keys=[tok]),
                                   ev("custom_thing", pid="m0", blob={"url": f"http://h/?token={tok}"})],
                        "next": 4}
            d = super().get(path)
            d.update(answer=f"## A\nsee {tok}", error=f"E {tok}", result=tok)
            return d

    for sel in (0, 1):
        con = c.Console(Api(), f"http://10.0.0.5:7979/?token={tok}")
        con.poll()
        con.sel = sel
        con.poll()
        con.msg = f"error: {tok}"
        con.buf = f"typed {tok}"
        for debug in (False, True):
            con.debug = debug
            for view in ("activity", "answer"):
                con.view = view
                for size in ((50, 160), (24, 80)):
                    scr = "\n".join(con.compose(*size, now=NOW).text())
                    assert tok not in scr and "SECRET" not in scr
            con.show_help = True
            assert tok not in "\n".join(con.compose(50, 160, now=NOW).text())
            con.show_help = False
    assert c.redact(f"x ?token={tok}&y=1", tok) == "x ?token=[hidden]&y=1"
    assert tok not in str(c.redact({"a": [f"z {tok}"]}, tok))


def test_files_section_only_when_goal_has_files():
    con = c.Console(FakeApi())
    t = lambda d: "\n".join(c.seg_text(r) for r in con.answer_rows(d, 80))
    assert "Files from this goal" not in t({"answer": "x"})
    assert "Files from this goal" not in t({"answer": "x", "files": []})
    assert "a/b.md" in t({"answer": "x", "files": [{"path": "a/b.md"}]})


def test_council_line_is_plain():
    con = c.Console(FakeApi())
    d = {"answer": "x", "council": {"decision": "approve", "critiques": [
        {"hat": h, "score": s} for h, s in [("white", 4), ("red", 4), ("black", 5)]]}}
    t = "\n".join(c.seg_text(r) for r in con.answer_rows(d, 100))
    assert "Council: approved \u00b7 scores 4/4/5 (white red black)" in t


def test_glyph_sets_running_child_quote_ellipsis():
    a, v, u = c.GLYPHS_ASCII, c.glyph_set(utf8=True, mode="vga"), c.glyph_set(utf8=True, mode="")
    assert c.glyph_set(utf8=False)["running"] == "*" and a["running"] == "*"
    assert (v["running"], v["child"], v["quote"], v["ell"]) == ("►", "└", ">", "...")
    assert (u["running"], u["child"], u["quote"]) == ("●", "↳", "▏")
    assert (a["child"], a["quote"], a["ell"]) == ("+-", ">", "...")
    for k in ("failed", "bad", "arrow", "queued"):
        assert all(ord(ch) < 128 for ch in v[k])


def test_parent_and_child_rows_same_gap_and_right_aligned_cost():
    gs = [goal("p1", goal="Parent text", created=NOW - 4 * 86400, spent_usd=0.62),
          goal("c1", goal="Continue where the previous run stopped", follow_up="p1",
               created=NOW - 3 * 86400, spent_usd=0.64)]
    by_id = {x["id"]: x for x in gs}
    rows = [c.seg_text(c.goal_row_segs(e, 76, NOW, c.GLYPHS_UTF8, False, by_id, []))
            for e in c.list_entries(gs, []) if e["kind"] == "goal"]
    assert "$0.62  Parent text" in rows[0] and "$0.64  continue" in rows[1]
    # child rows sit 4 columns further right (tree indent); within a row the gap is the same
    assert rows[1].index("$0.64") - rows[0].index("$0.62") == 4


def test_question_hint_fits_80x24():
    rows = c.question_card({"questions": [{"question": "Go?", "options": ["Yes", "No"]}]}, "m0", 44, 0, c.GLYPHS_UTF8)
    assert "Type 1-2 + Enter, or your own answer" in c.seg_text(rows[-1])


# -- tty1 safety: TERM=linux picks the CP437-only set, token path shown ------------
# Source: IBM CP437 table and the Linux kernel's default cp437.uni map (drivers/tty/vt/cp437.uni).
# Python's cp437 codec maps 0x01-0x1F and 0x7F to control characters; the console font draws these glyphs.
CP437_GRAPHIC = set("\u263a\u263b\u2665\u2666\u2663\u2660\u2022\u25d8\u25cb\u25d9\u2642\u2640\u25ba\u25c4\u2195\u203c\u00b6\u00a7"
                    "\u25ac\u21a8\u2191\u2193\u2192\u2190\u221f\u2194\u25b2\u25bc\u2302\u266a\u266b\u263c")


def _cp437_ok(ch):
    if ch in CP437_GRAPHIC:
        return True
    if ord(ch) < 32 or ord(ch) == 127:
        return False
    try:
        ch.encode("cp437")
        return True
    except UnicodeEncodeError:
        return False


def test_cp437_table_is_explicit():
    assert len(CP437_GRAPHIC) == 32
    assert all(_cp437_ok(ch) for ch in "\u25ba\u2022\u00b7\u221a\u2261\u2514")
    assert not _cp437_ok("\u00d7") and not _cp437_ok("\u2026") and not _cp437_ok("\u2713")


def test_vga_glyphs_chosen():
    v = c.GLYPHS_VGA
    assert (v["running"], v["bullet"], v["cancelled"], v["failed"], v["done"], v["paused"], v["child"], v["ell"]) == \
        ("\u25ba", "\u2022", "\u00b7", "x", "\u221a", "\u2261", "\u2514", "...")


def test_term_linux_non_utf8_locale_falls_back_to_ascii(monkeypatch):
    monkeypatch.delenv("AOS_CONSOLE_GLYPHS", raising=False)
    monkeypatch.setenv("TERM", "linux")
    monkeypatch.setattr(c.locale, "getpreferredencoding", lambda *a, **k: "ANSI_X3.4-1968")
    assert c.glyph_set() is c.GLYPHS_ASCII


def test_rendered_screen_shows_token_path_not_token():
    con = c.Console(FakeApi(), None, "/home/aos/.aos/token")
    con.state = {"goals": [], "running": [], "backend": "subscription", "spent_usd": 0}
    txt = "\n".join(con.compose(50, 160, now=NOW).text())
    assert "/home/aos/.aos/token" in txt and "tok_SECRET" not in txt


def test_term_linux_picks_vga_set(monkeypatch):
    monkeypatch.delenv("AOS_CONSOLE_GLYPHS", raising=False)
    monkeypatch.setenv("TERM", "linux")
    assert c.glyph_set(utf8=True) is c.GLYPHS_VGA
    assert c.glyph_set(utf8=False) is c.GLYPHS_ASCII
    monkeypatch.setenv("AOS_CONSOLE_GLYPHS", "utf8")          # explicit override wins
    assert c.glyph_set(utf8=True) is c.GLYPHS_UTF8
    monkeypatch.delenv("AOS_CONSOLE_GLYPHS")
    monkeypatch.setenv("TERM", "xterm-256color")
    assert c.glyph_set(utf8=True) is c.GLYPHS_UTF8


def test_vga_set_is_all_cp437():
    bad = {k: v for k, v in c.GLYPHS_VGA.items() if k != "spin" and not all(_cp437_ok(ch) for ch in v)}
    assert not bad, bad
    assert all(ch in "-\\|/" for ch in c.GLYPHS_VGA["spin"])
    assert c.GLYPHS_VGA["failed"] == "x" and c.GLYPHS_VGA["ell"] == "..."


def test_everything_drawn_in_vga_mode_is_cp437(monkeypatch):
    monkeypatch.setenv("TERM", "linux")
    monkeypatch.delenv("AOS_CONSOLE_GLYPHS", raising=False)
    monkeypatch.setattr(c, "utf8_locale", lambda: True)
    shown = set()
    for status in ("running", "queued", "paused", "done", "failed", "cancelled", "budget_exceeded"):
        for size in ((50, 160), (24, 80)):
            for view, dbg, hlp in (("activity", False, False), ("activity", True, False),
                                   ("answer", False, False), ("activity", False, True)):
                con = c.Console(FakeApi())
                assert con.glyphs is c.GLYPHS_VGA
                gs = [goal("a", status, goal="x" * 300, result="# H\n- b **bold** `c`\n> q\n---\n1. n"),
                      goal("b", "done", parent="a", goal="Continue where the previous run stopped"),
                      goal("q", "running", question="Q?")]
                con.state = {"goals": gs, "running": ["q"], "backend": "subscription", "spent_usd": 3}
                con.view, con.debug, con.show_help = view, dbg, hlp
                for row in con.compose(*size, now=NOW).text():
                    shown.update(row)
    assert {"│", "─", "┼"} <= shown                      # the frame really was drawn
    bad = sorted(ch for ch in shown if not _cp437_ok(ch))
    assert not bad, bad


def test_token_hint_names_real_file_never_token():
    con = c.Console(FakeApi(), None, "/home/aos/.aos/token")
    assert "/home/aos/.aos/token" in con.msg
    assert "<home>" in c.Console(FakeApi()).msg


def _long_api(long):
    class Api(QApi):
        def get(self, path):
            if path == "/api/state":
                return {"goals": [goal("q1", "running", question="Q?"), goal("d1", "failed", error=long)],
                        "running": ["q1"], "backend": "subscription", "spent_usd": 1}
            if "/events" in path:
                return {"events": [ev("message", pid="m0", to="j1", text=long),
                                   ev("custom_thing", pid="m0", blob=long)], "next": 2}
            d = super().get(path)
            d.update(answer=long, error=long)
            return d
    return Api()


def test_token_never_split_across_wrap_boundary():
    tok = "tok_SECRET123"
    for pad in (0, 5, 40, 63, 64, 65, 66, 70, 71, 77, 78, 79, 150):
        long = "x" * pad + tok + "y" * 30  # one unbroken string: the wrapper must hard-split it
        for sel in (0, 1):
            con = c.Console(_long_api(long))
            con.poll()
            con.sel = sel
            con.poll()
            con.msg = "error " + long
            con.buf = long
            for debug in (False, True):
                con.debug = debug
                for view in ("activity", "answer"):
                    con.view = view
                    for size in ((24, 80), (50, 160)):
                        rows = con.compose(*size, now=NOW).text()
                        for r in rows:  # no row may hold the token or a 6+ character piece of it
                            assert tok not in r
                            assert not any(tok[i:i + 6] in r for i in range(len(tok) - 5)), r
                        assert tok not in "".join(r.rstrip() for r in rows)


# -- default header address, answer keys bound to the card on screen -----------------------


def test_default_header_is_localhost_without_token(monkeypatch):
    monkeypatch.delenv("AOS_CONSOLE_DASHBOARD_HOST", raising=False)
    con = c.Console(QApi())
    con.poll()
    first = "".join(t for t, _ in con.compose(50, 160).rows[0])
    assert "http://localhost:7979" in first
    assert "tok_SECRET123" not in first and "token=" not in first


def test_dashboard_host_override_shows_other_address(monkeypatch):
    monkeypatch.setenv("AOS_CONSOLE_DASHBOARD_HOST", "192.168.1.50")
    con = c.Console(QApi())
    con.poll()
    first = "".join(t for t, _ in con.compose(50, 160).rows[0])
    assert "http://192.168.1.50:7979" in first and "tok_SECRET123" not in first


def test_help_names_token_file():
    con = c.Console(QApi())
    con.command("/help")
    body = "\n".join("".join(t for t, _ in r) for r in con.compose(50, 160).rows)
    assert "<home>/.aos/token" in body


def _card_text(con):
    return "\n".join("".join(t for t, _ in r) for r in con.compose(50, 160).rows)


def test_card_shows_goal_id_and_key_2_goes_to_card_goal():
    api = QApi()
    con = c.Console(api)
    con.poll()
    assert "m0 asks you" in _card_text(con) and "goal q1" in _card_text(con)
    assert con.card[0] == "q1"
    con.handle_key("2")
    con.handle_key("\n")
    assert api.posts[0] == ("/api/goals/q1/answer", {"text": "No"})


def test_refresh_after_card_drawn_never_answers_a_different_goal():
    api = QApi()
    con = c.Console(api)
    con.poll()
    _card_text(con)
    assert con.card[0] == "q1"
    con.sel = 1  # the list order / selection changes after the card was drawn
    con.poll()
    con.handle_key("2")
    con.handle_key("\n")
    answers = [p for p in api.posts if p[0].endswith("/answer")]
    assert answers in ([], [("/api/goals/q1/answer", {"text": "No"})])
    assert not any(p == ("/api/goals", {"goal": "2"}) for p in api.posts)  # no stray new goal


def test_question_answered_elsewhere_sends_nothing():
    api = QApi()
    con = c.Console(api)
    con.poll()
    _card_text(con)
    api_get = api.get

    def get(path):  # somebody else answered: q1 no longer waits
        d = api_get(path)
        if path == "/api/state":
            d["goals"][0].pop("question", None)
        elif "q1" in path and "/events" not in path:
            d.pop("question", None), d.pop("questions", None)
        return d
    api.get = get
    con.poll()
    con.handle_key("2")
    con.handle_key("\n")
    assert api.posts == []
    assert "no longer waiting" in con.msg
