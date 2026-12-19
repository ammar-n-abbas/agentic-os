"""Self-upgrade: agents change Agentic OS's own code, with the user's approval."""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from agentic_os import selfupgrade as su
from agentic_os.config import Settings
from agentic_os.kernel import Kernel

from test_kernel import FakeClient


def make_pkg(root: Path, files: dict[str, str]) -> Path:
    for rel, text in files.items():
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text(text)
    return root


def test_snapshot_takes_plain_files_only(tmp_path):
    src = make_pkg(tmp_path / "src", {"__init__.py": "", "ui/page.html": "<p>",
                                      "__pycache__/x.pyc": "junk"})
    assert su.snapshot(src, tmp_path / "a") == ["__init__.py", "ui/page.html"]
    os.symlink("/etc/passwd", src / "leak.py")
    with pytest.raises(su.UpgradeError, match="symlink"):
        su.snapshot(src, tmp_path / "b")
    (src / "leak.py").unlink()
    (src / "tool.so").write_bytes(b"\x7fELF")
    with pytest.raises(su.UpgradeError, match="aren't accepted"):
        su.snapshot(src, tmp_path / "c")
    with pytest.raises(su.UpgradeError, match="no __init__"):
        su.snapshot(tmp_path / "a" / "ui", tmp_path / "d")


def test_diff_and_safety_flags(tmp_path):
    old = make_pkg(tmp_path / "old", {"__init__.py": "", "kernel.py": "a\nb\n", "gone.py": "x\n"})
    new = make_pkg(tmp_path / "new", {"__init__.py": "", "kernel.py": "a\nc\nd\n", "fresh.py": "y\n"})
    text, changes = su.diff(old, new)
    by = {c["path"]: c for c in changes}
    assert by["kernel.py"] == {"path": "kernel.py", "added": 2, "removed": 1, "status": "changed"}
    assert by["gone.py"]["status"] == "deleted" and by["fresh.py"]["status"] == "new"
    assert "+c" in text and "__init__.py" not in by
    assert su.protected_changes(changes) == [
        "kernel.py (approvals, budgets, permissions and what agents can do)"]
    assert su.tests_passed("....\n50 passed, 2 skipped in 10.4s\n")
    assert not su.tests_passed("F...\n1 failed, 49 passed in 9s\n")
    assert not su.tests_passed("Could not install the dependencies")


class FakeRun:
    def __init__(self):
        self.calls = []

    def __call__(self, argv, **kw):
        self.calls.append(argv)
        return type("R", (), {"returncode": 0, "stdout": "", "stderr": ""})()


def kernel_with_selfup(tmp_path, answer="Install", test_output="52 passed in 3.1s"):
    ws = tmp_path / "ws"
    selfup = su.SelfUpgrade(tmp_path / "state", ws, run=FakeRun(), python="/venv/bin/python")
    su.seed_source(ws)
    asked = []
    k = Kernel(FakeClient({}, []), Settings(workspace=str(ws)), state_dir=str(tmp_path / ".aos"),
               ask=lambda pid, q, items: asked.append(items) or answer, selfup=selfup)
    ran = []
    k._selftest = lambda cmd, timeout: ran.append(cmd) or test_output
    return k, selfup, ws, asked, ran


def test_propose_test_approve(tmp_path):
    k, selfup, ws, asked, ran = kernel_with_selfup(tmp_path)
    m0 = k.spawn("manager", "add a feature", None)
    assert "propose_upgrade" in {t["name"] for t in k.tools_for(m0)}
    assert "propose_upgrade" not in {t["name"] for t in k.tools_for(k.spawn("senior", "t", m0))}
    # Nothing changed yet: nothing to install.
    out, err = k.syscall(m0, "propose_upgrade", {"summary": "nothing"})
    assert err and "nothing to install" in out
    # The agents change the source in the workspace.
    manual = ws / "agentic-os" / "agentic_os" / "manual.py"
    manual.write_text(manual.read_text() + "\n# new note\n")
    out, err = k.syscall(m0, "propose_upgrade", {"summary": "Adds a note"})
    assert not err and out.startswith("Approved")
    # The suite ran in the sandbox on a copy of the snapshot, which is gone again.
    assert "pytest" in ran[0] and "/workspace/.selftest-" in ran[0]
    assert not list(ws.glob(".selftest-*"))
    q = asked[0][0]
    assert q["options"] == ["Install", "Don't install"]
    assert "Adds a note" in q["question"] and "manual.py (changed, +2 -0)" in q["question"]
    assert "Tests: 52 passed" in q["question"] and "Safety-critical" not in q["question"]
    pending = selfup.pending()
    assert pending["status"] == "approved"
    assert (ws / pending["diff"]).read_text().count("+# new note") == 1
    # The snapshot is outside the workspace, so later edits there don't change it.
    manual.write_text("tampered")
    assert "tampered" not in (Path(pending["dir"]) / "agentic_os" / "manual.py").read_text()


def test_failed_tests_or_no_go_install_nothing(tmp_path):
    k, selfup, ws, asked, _ = kernel_with_selfup(tmp_path, test_output="1 failed, 51 passed")
    m0 = k.spawn("manager", "g", None)
    kpy = ws / "agentic-os" / "agentic_os" / "kernel.py"
    kpy.write_text(kpy.read_text() + "\n# change\n")
    out, err = k.syscall(m0, "propose_upgrade", {"summary": "x"})
    assert "didn't pass" in out and asked == [] and selfup.pending() is None

    k, selfup, ws, asked, _ = kernel_with_selfup(tmp_path / "b", answer="Don't install")
    m0 = k.spawn("manager", "g", None)
    kpy = ws / "agentic-os" / "agentic_os" / "kernel.py"
    kpy.write_text(kpy.read_text() + "\n# change\n")
    out, _ = k.syscall(m0, "propose_upgrade", {"summary": "x"})
    assert "Not installed" in out and selfup.pending() is None
    assert "Safety-critical code changes:** kernel.py" in asked[0][0]["question"]
    assert selfup.history()[-1]["status"] == "declined"


def test_install_swaps_and_hands_restart_to_watchdog(tmp_path):
    k, selfup, ws, _, _ = kernel_with_selfup(tmp_path)
    m0 = k.spawn("manager", "g", None)
    manual = ws / "agentic-os" / "agentic_os" / "manual.py"
    manual.write_text(manual.read_text() + "\n# x\n")
    k.syscall(m0, "propose_upgrade", {"summary": "x"})
    entry = selfup.install_pending()
    assert entry["status"] == "restarting" and selfup.pending() is None
    cmds = [" ".join(c) for c in selfup.run.calls]
    target = str(su.package_dir())
    assert cmds[0].startswith("sudo -n cp -r ") and cmds[0].endswith(f"{target}.new")
    assert cmds[1] == f"sudo -n mv {target} {target}.old"
    assert cmds[2] == f"sudo -n mv {target}.new {target}"
    assert "systemd-run" in cmds[-1] and "--rollback" in cmds[-1]
    # The backup is a full copy of the installed package, and the watchdog is a copy.
    assert (Path(entry["backup"]) / "kernel.py").is_file()
    assert (selfup.dir / "watchdog.py").is_file()


def test_watchdog_rolls_back_when_the_new_version_does_not_start(tmp_path):
    target = make_pkg(tmp_path / "site" / "agentic_os", {"__init__.py": "new"})
    backup = make_pkg(tmp_path / "backup" / "agentic_os", {"__init__.py": "old"})
    result = tmp_path / "result.json"
    args = ["--backup", str(backup), "--target", str(target), "--result", str(result),
            "--rollback"]
    restarts = []
    health = iter([False, True])
    r = su.watch(args, restart=lambda: restarts.append(1), healthy=lambda p, w: next(health),
                 logs=lambda: "Traceback: boom")
    assert r["status"] == "rolled_back" and len(restarts) == 2
    assert (target / "__init__.py").read_text() == "old"
    assert json.loads(result.read_text())["log"] == "Traceback: boom"
    # A healthy start keeps the new version.
    (target / "__init__.py").write_text("new")
    r = su.watch(args, restart=lambda: None, healthy=lambda p, w: True)
    assert r["status"] == "installed" and (target / "__init__.py").read_text() == "new"


def test_history_picks_up_watchdog_results(tmp_path):
    selfup = su.SelfUpgrade(tmp_path / "state", tmp_path / "ws", run=FakeRun())
    selfup._record({"id": "u1", "status": "restarting", "summary": "s"})
    (selfup.dir / "result-u1.json").write_text(json.dumps({"status": "installed"}))
    assert selfup.history()[0]["status"] == "installed"
    assert not (selfup.dir / "result-u1.json").exists()
