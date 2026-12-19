"""Front ends (console, cli, dashboard) must handle 'running' as a list of goal ids."""
import re
from pathlib import Path

import pytest

from agentic_os.console import running_ids, status_line, upgrade_notice

UI = Path(__file__).resolve().parent.parent / "agentic_os" / "ui" / "dashboard.html"


@pytest.mark.parametrize("running,ids,line", [
    (["g1", "g2"], ["g1", "g2"], "running=g1,g2"),
    (["g1"], ["g1"], "running=g1"),
    ([], [], "running=nothing"),
    ("g7", ["g7"], "running=g7"),
    (None, [], "running=nothing"),
    ("", [], "running=nothing"),
])
def test_running_normalised(running, ids, line):
    st = {"running": running}
    assert running_ids(st) == ids
    assert status_line(st) == line
    assert " " not in line


def test_missing_running_key():
    assert status_line({}) == "running=nothing"


def test_upgrade_notice():
    assert upgrade_notice({"running": ["a"]}) == ""
    n = upgrade_notice({"upgrade_pending": True, "running": ["a", "b"], "waiting_for": ["a", "b"]})
    assert "waiting for 2 running goal" in n


def test_cli_status_prints_line(monkeypatch, capsys, tmp_path):
    from agentic_os import cli, console
    (tmp_path / ".aos").mkdir()
    (tmp_path / ".aos" / "token").write_text("t")

    class FakeApi:
        def __init__(self, *a): pass
        def get(self, path): return {"running": ["g1", "g2"], "goals": []}
    monkeypatch.setattr(console, "Api", FakeApi)
    assert cli.main(["status", "--home", str(tmp_path)]) == 0
    assert capsys.readouterr().out.strip() == "running=g1,g2"


def test_console_header_lists_all_running():
    from agentic_os.console import Console
    c = Console.__new__(Console)
    c.state = {"goals": [{"id": "a", "question": None}, {"id": "b", "question": "?"},
                         {"id": "c", "question": "also?"}]}
    c.sel = 0
    assert c.waiting_question() == "b"
    c.sel = 2
    assert c.waiting_question() == "c"  # the goal you're looking at is answered first


def test_dashboard_static():
    html = UI.read_text()
    assert "max_parallel_goals" in html and 'id="c-par"' in html
    assert "parseInt(ev.target.value" in html          # sent as an int
    assert "Array.isArray(r)" in html                  # tolerates old string/null
    assert "upgrade_pending" in html and "waiting_for" in html
    assert "/api/goals/${id}/cancel" in html           # per-goal cancel
    # nothing treats state.running as one id
    assert not re.search(r"\.running\s*(===?|!==?)\s*[\w\"'g]", html)
    assert not re.search(r"textContent\s*=\s*s\.running\b", html)
    assert "How many goals run at the same time" in html
