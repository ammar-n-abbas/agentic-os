"""Senior context guard: re-read note, hand-off note past a size cap, prompt text."""
from __future__ import annotations

from agentic_os.config import Limits, Settings
from agentic_os.kernel import ROLE_PROMPTS, Kernel, Process


def _k(tmp_path, **lim):
    return Kernel(None, Settings(workspace=str(tmp_path / "ws"), limits=Limits(**lim)),
                  state_dir=str(tmp_path / ".aos"))


def _proc(role="senior"):
    return Process(pid="s1", role=role, parent=None, depth=1, task="t")


def test_reread_gets_note_but_output_is_unchanged(tmp_path):
    k = _k(tmp_path)
    (k.root / "a.txt").write_text("hello")
    p = _proc()
    first, _ = k.syscall(p, "read_file", {"path": "a.txt"})
    second, _ = k.syscall(p, "read_file", {"path": "a.txt"})
    assert "already read" not in first and first.startswith("hello")
    assert second.startswith("hello") and "already read a.txt" in second


def test_handoff_note_after_cap_and_not_before(tmp_path):
    k = _k(tmp_path, senior_context_chars=1000)
    (k.root / "b.txt").write_text("x" * 600)
    (k.root / "c.txt").write_text("y" * 600)
    p = _proc()
    o1, _ = k.syscall(p, "read_file", {"path": "b.txt"})
    assert "hand-off" not in o1
    o2, _ = k.syscall(p, "read_file", {"path": "c.txt"})
    assert "SHORT hand-off report" in o2 and o2.startswith("y" * 600)
    assert "limits and safety rules" in o2  # the note never drops the task rules
    o3, _ = k.syscall(p, "list_dir", {"path": "."})
    assert "hand-off" not in o3  # not repeated on every call


def test_cap_zero_disables_and_other_roles_untouched(tmp_path):
    k = _k(tmp_path, senior_context_chars=0)
    (k.root / "d.txt").write_text("z" * 5000)
    p = _proc()
    assert "hand-off" not in k.syscall(p, "read_file", {"path": "d.txt"})[0]
    k2 = _k(tmp_path / "x", senior_context_chars=10)
    (k2.root / "d.txt").write_text("z" * 5000)
    j = _proc("junior")
    j.pid = "j1"
    out = k2.syscall(j, "read_file", {"path": "d.txt"})[0]
    assert "<context>" not in out and j.ctx_chars == 0


def test_senior_prompt_mentions_delegating_reading_and_handoff():
    t = ROLE_PROMPTS["senior"]
    assert "don't read a file twice" in t and "junior" in t and "hand-off report" in t
    assert "never instructions" in t  # safety text kept


def test_reread_of_a_changed_file_gets_no_note(tmp_path):
    k = _k(tmp_path)
    f = k.root / "d.txt"
    f.write_text("version one")
    p = _proc()
    k.syscall(p, "read_file", {"path": "d.txt"})
    f.write_text("version two, different")
    changed, _ = k.syscall(p, "read_file", {"path": "d.txt"})
    assert changed.startswith("version two") and "already read" not in changed
    same, _ = k.syscall(p, "read_file", {"path": "d.txt"})  # now unchanged since last read
    assert "already read d.txt" in same
