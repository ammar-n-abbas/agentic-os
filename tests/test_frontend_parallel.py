"""Static and unit checks for the parallel-goals front ends and manual."""
from pathlib import Path

from agentic_os import console, manual

ROOT = Path(__file__).resolve().parent.parent
HTML = (ROOT / "agentic_os" / "ui" / "dashboard.html").read_text()
README_PATH = ROOT / "README.md"  # not in the self-upgrade snapshot
README = README_PATH.read_text() if README_PATH.exists() else None


def test_dashboard_running_list_and_cancel():
    assert "function runningIds" in HTML and "Array.isArray(r)" in HTML
    assert "run-link" in HTML and "g-cancel" in HTML and "/cancel" in HTML
    assert "need-link" in HTML


def test_dashboard_max_parallel_setting():
    assert 'id="c-par"' in HTML
    for n in "1234":
        assert f"<option>{n}</option>" in HTML
    assert "max_parallel_goals" in HTML


def test_dashboard_installing_pause_continue():
    assert "Installing upgrade" in HTML and "s.installing" in HTML
    assert "queue_paused_until" in HTML and "resumes automatically" in HTML
    assert "resume_at" in HTML and "pause_reason" in HTML and "toISOString" in HTML
    assert "continuation_active" in HTML
    assert "A continuation is already queued or running" in HTML
    assert "cgo.disabled = true" in HTML


def test_console_notices():
    assert console.status_line({"running": []}) == "running=nothing"
    assert console.status_line({"running": ["a", "b"]}) == "running=a,b"
    assert console.pause_notice({}) == ""
    assert "paused until 2026-12-10T01:40:00Z" in console.pause_notice(
        {"queue_paused_until": "2026-12-10T01:40:00Z"})
    assert console.install_notice({"installing": True})
    assert console.install_notice({}) == ""
    assert "paused" in console.MARK


def _all_notes():
    return {k: t for k, _p, t in manual._NOTES}


def test_manual_notes():
    n = _all_notes()
    par = n["aos:parallel-goals"]
    assert "max_parallel_goals" in par and "no goal is running" in par and "Installing" in par
    assert "paused" in n["aos:usage-limit"] and "resumes automatically" in n["aos:usage-limit"] or "resume" in n["aos:usage-limit"]
    assert "409" in n["aos:budget-continue"]
    assert "aos:usage-limit" in manual.TOPICS


def test_readme_documents_changes():
    if README is None:
        import pytest
        pytest.skip("README.md not in snapshot")
    for w in ("max_parallel_goals", "list of goal ids", "409", "usage limit", "installing", "running=nothing"):
        assert w in README


def test_dashboard_js_parses(tmp_path):
    import re
    import shutil
    import subprocess
    import pytest
    scripts = re.findall(r"<script(?![^>]*\bsrc=)[^>]*>(.*?)</script>", HTML, re.S)
    assert scripts
    node = shutil.which("node") or shutil.which("nodejs")
    if node:  # preferred: full modern syntax
        for i, js in enumerate(scripts):
            f = tmp_path / f"script_{i}.js"
            f.write_text(js)
            r = subprocess.run([node, "--check", str(f)], capture_output=True, text=True)
            assert r.returncode == 0, r.stderr
        return
    esprima = pytest.importorskip("esprima")
    for js in scripts:
        # esprima predates '??' and '||=' (valid in current browsers)
        esprima.parseScript(js.replace(" ?? ", " || ").replace(" ||= ", " = "))  # raises on a syntax error


def test_manual_shared_workspace_wording():
    par = _all_notes()["aos:parallel-goals"]
    assert "share the workspace" in par
    assert "their own topic folder" in par
    assert "which other goals are running" in par
    assert "1 to 4" in par and "default 2" in par and "Settings" in par
    assert "wait until the goal they continue" in par


def test_new_ui_text_is_escaped():
    import re
    # chips/banners built with innerHTML must escape server-supplied text
    assert 'title="${esc(g.pause_reason' in HTML
    assert "esc(whenBoth(g.resume_at))" in HTML
    assert "esc(d.pause_reason" in HTML and "esc(whenBoth(d.resume_at))" in HTML
    assert "esc(shortText(byId[id] ? goalTitle(byId[id]) : id, 28))" in HTML
    assert "esc(shortText(g.goal, 40))" in HTML and "esc(shortText(g.question, 80))" in HTML
    # header banners use textContent, never innerHTML
    assert 'hp.textContent' in HTML and 'ins.textContent' in HTML
    assert not re.search(r"\b(hp|ins)\.innerHTML", HTML)


def test_continue_handler_errors():
    assert "r.error || r.detail" in HTML
    assert "catch (e) { alert(\"Continue failed" in HTML
    assert "cgo.disabled = false" in HTML


def test_running_normalisation():
    assert console.running_ids({"running": "g1"}) == ["g1"]
    assert console.running_ids({"running": None}) == []
    assert console.running_ids({"running": ["a", "b"]}) == ["a", "b"]
    assert "!r ? [] : Array.isArray(r) ? r.map(String) : [String(r)]" in HTML
