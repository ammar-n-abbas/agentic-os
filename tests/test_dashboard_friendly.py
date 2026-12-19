from pathlib import Path

HTML = (Path(__file__).resolve().parent.parent / "agentic_os" / "ui" / "dashboard.html").read_text()


def test_needs_you_section_and_badge():
    assert 'id="needs-you"' in HTML and "Needs you (" in HTML
    assert 'id="need-badge"' in HTML
    assert "isNeeding" in HTML


def test_search_and_filter_controls():
    assert 'id="g-search"' in HTML and 'id="g-filter"' in HTML
    for v in ("all", "needs", "running", "done", "failed"):
        assert f'<option value="{v}"' in HTML
    for b in ("Today", "This week", "Older"):
        assert f'"{b}"' in HTML


def test_document_title_updates_and_resets():
    assert '`(${nNeed}) Agentic OS`' in HTML and ': "Agentic OS"' in HTML


def test_uses_title_field_with_fallback():
    assert "g.title" in HTML and "function goalTitle" in HTML
    assert 'split("\\n")' in HTML  # first-line fallback


def test_plain_words_and_contrast_fixes():
    assert "backend <b" not in HTML and "Claude: <b" in HTML
    assert "::placeholder" in HTML and "#ff6b63" in HTML
    assert "header { flex-wrap: wrap" in HTML
    assert "#f85149" not in HTML.split("</style>")[0]


# ---- part 2: goal page, new-goal box, settings ---------------------------------

def test_answer_before_prompt_in_render_order():
    i_ans = HTML.index('class="dsec dans"')
    i_prompt = HTML.index('class="dsec dprompt"')
    i_rest = HTML.index('class="dsec drest"')
    assert i_ans < i_prompt < i_rest
    assert "#detail.asking #d-talk { order: 1; }" in HTML  # a pending question goes first
    assert "goalTitle(d)" in HTML  # heading uses the short title


def test_show_full_goal_toggle_keeps_formatting():
    assert "Show full goal" in HTML and "Show less" in HTML and 'id="gtoggle"' in HTML
    assert ".gprompt { white-space: pre-wrap" in HTML
    assert "esc(gl)" in HTML  # escaped, never raw HTML


def test_new_goal_box_budget_help_attach_and_shortcut():
    assert "Spending cap for this goal, in API-equivalent dollars. The goal stops when it reaches it." in HTML
    assert 'id="attach-btn"' in HTML and "Attach files" in HTML
    assert 'id="files" type="file" multiple' in HTML  # same input, same upload path
    assert '"drop"' in HTML and "DataTransfer" in HTML
    assert "Ctrl+Enter to run" in HTML
    assert 'e.key === "Enter" && (e.metaKey || e.ctrlKey)' in HTML
    assert "runGoal()" in HTML
    assert "/api/files?name=" in HTML


def test_settings_groups_and_collapsible_steps():
    for h in ("Connections", "Approvals and autonomy", "Budget and parallel goals", "Self-upgrade"):
        assert f'class="sgroup"' in HTML and f">{h}</h3>" in HTML
    assert 'id="steps-profile"' in HTML and 'id="steps-post"' in HTML
    assert "stp.open = !st.connected" in HTML
    for i in ("c-par", "c-wait", "c-decide", "c-liauto", "c-autoresume", "c-self-on",
              "c-autoinst", "c-net-on", "t-profile", "t-post"):
        assert f'id="{i}"' in HTML


def test_waiting_upgrades_count_as_needs_you():
    assert "lastUpgrades = Array.isArray(s.upgrades_waiting)" in HTML
    assert "lastGoals.filter(isNeeding).length + lastUpgrades.length" in HTML
    assert "/api/self/install" not in HTML


def test_api_self_only_fetched_where_it_was_before():
    import re
    assert "refreshUpgrades" not in HTML
    assert len(re.findall(r'api\("/api/self"', HTML)) == 1  # loadConn only
    assert HTML.index('api("/api/self")') > HTML.index("async function loadConn")


def test_state_lists_waiting_upgrades_read_only(tmp_path):
    from agentic_os.daemon import Daemon

    class Stub:
        def history(self):
            return [{"id": "a", "status": "awaiting_approval", "summary": "Fix X\nmore", "diff": "D", "token": "T"},
                    {"id": "b", "status": "installed", "summary": "old"}]

        def pending(self):
            return None
    d = Daemon(tmp_path / "d", backend="api", kernel_factory=lambda *a: None, learn=False, selfup=Stub())
    assert d.summary()["upgrades_waiting"] == [{"id": "a", "summary": "Fix X", "status": "awaiting_approval"}]
    d2 = Daemon(tmp_path / "d2", backend="api", kernel_factory=lambda *a: None, learn=False)
    assert d2.summary()["upgrades_waiting"] == []


def test_ctrl_and_cmd_enter_call_the_run_function():
    assert "document.getElementById(\"new\").onsubmit = runGoal;" in HTML  # Run button
    line = [l for l in HTML.splitlines() if "e.ctrlKey || e.metaKey" in l][0]
    assert "e.key === \"Enter\"" in line and "!e.isComposing" in line and "runGoal()" in line
    assert "async function runGoal(ev)" in HTML


def test_setup_steps_open_state_follows_connection():
    assert '<details class="steps" id="steps-profile" open>' in HTML
    assert '<details class="steps" id="steps-post" open>' in HTML
    assert "stp.open = !st.connected" in HTML


def test_single_self_contained_file_and_readme_optional():
    import re
    assert not re.search(r'<script[^>]+src=', HTML) and not re.search(r'<link[^>]+href=', HTML)
    assert "@import" not in HTML and "cdn" not in HTML.lower()
    readme = Path(__file__).resolve().parent.parent / "README.md"
    if readme.exists():  # the upgrade snapshot has no README.md
        assert "The dashboard at a glance" in readme.read_text()


def test_upgrade_list_fails_safe_and_api_self_only_in_loadconn():
    """Missing, null, string or malformed upgrades_waiting = zero extra waiting upgrades."""
    import re, shutil, subprocess
    line = next(l for l in HTML.splitlines() if l.strip().startswith("lastUpgrades = Array.isArray"))
    # whole-field guard: absent / null / string / object -> []
    assert "Array.isArray(s.upgrades_waiting) ? " in line and line.rstrip().endswith(": [];")
    # per-entry guard: null, non-object and id-less entries are skipped
    assert "x.id" in line and "typeof x" in line and ".filter(" in line and "Array.isArray(s.upgrades_waiting)" in line
    # /api/self is fetched only inside the body of loadConn
    start = HTML.index("async function loadConn")
    end = HTML.index("\n}\n", start)
    body = HTML[start:end]
    assert 'api("/api/self")' in body
    assert HTML.count('api("/api/self")') == 1
    assert len(re.findall(r"/api/self[\"'`](?!/)", HTML)) == 1
    node = shutil.which("node")
    if not node:
        return
    js = ("const run = s => { let lastUpgrades; " + line.strip() + " return lastUpgrades.length; };"
          "const cases = [{}, {upgrades_waiting: null}, {upgrades_waiting: 'x'}, {upgrades_waiting: {a: 1}},"
          "{upgrades_waiting: [null, 5, 'a', {}, {summary: 'no id'}]},"
          "{upgrades_waiting: [{id: 'u1', summary: 's', status: 'awaiting_approval'}]}];"
          "console.log(JSON.stringify(cases.map(run)));")
    out = subprocess.run([node, "-e", js], capture_output=True, text=True, timeout=30)
    assert out.returncode == 0, out.stderr
    assert out.stdout.strip() == "[0,0,0,0,0,1]"
