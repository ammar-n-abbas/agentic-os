"""Upgrade 20261219 part 2: tested upgrades install without asking (left by an earlier agent)."""

from __future__ import annotations

import json
import threading
from pathlib import Path

import pytest

from agentic_os import selfupgrade as su
from agentic_os.config import Settings
from agentic_os.daemon import Daemon, DEFAULT_APPROVAL_WAIT_HOURS
from agentic_os.kernel import Kernel

from test_connectors import FakeLinkedIn, connected
from test_kernel import FakeClient, text, tool
from test_selfupgrade import kernel_with_selfup


@pytest.fixture(autouse=True)
def shipped(tmp_path, monkeypatch):
    """An installed project file with known dependencies (the baseline for 'new packages')."""
    d = tmp_path / "shipped"
    d.mkdir()
    (d / "pyproject.toml").write_text('[project]\nname="x"\ndependencies=["anthropic"]\n')
    monkeypatch.setattr(su, "shipped_project", lambda: d)
    return d


def _upgrade_kernel(tmp_path, auto, answer="Install"):
    k, selfup, ws, asked, ran = kernel_with_selfup(tmp_path, answer=answer)
    k.auto_install = lambda: auto
    (ws / "agentic-os" / "pyproject.toml").write_text(
        '[project]\nname="x"\ndependencies=["anthropic"]\n')
    return k, selfup, ws, asked


def _edit(ws, name="manual.py"):
    f = ws / "agentic-os" / "agentic_os" / name
    f.write_text(f.read_text() + "\n# change\n")


def _events(k, name):
    return [json.loads(x) for x in (k.state / "audit.jsonl").read_text().splitlines()
            if json.loads(x).get("event") == name]


def test_clean_upgrade_auto_approves_without_asking(tmp_path):
    k, selfup, ws, asked = _upgrade_kernel(tmp_path, True)
    m0 = k.spawn("manager", "g", None)
    _edit(ws)
    out, err = k.syscall(m0, "propose_upgrade", {"summary": "note"})
    assert not err and "automatically" in out
    assert asked == []  # the user was not asked
    p = selfup.pending()
    assert p["status"] == "approved" and p["auto"] is True
    ev = _events(k, "upgrade_approved")
    assert ev and ev[-1]["auto"] is True


def test_auto_install_off_still_asks(tmp_path):
    k, selfup, ws, asked = _upgrade_kernel(tmp_path, False)
    m0 = k.spawn("manager", "g", None)
    _edit(ws)
    out, err = k.syscall(m0, "propose_upgrade", {"summary": "note"})
    assert asked and asked[0][0]["options"] == ["Install", "Don't install"]
    assert selfup.pending()["status"] == "approved" and not selfup.pending().get("auto")
    assert _events(k, "upgrade_approved")[-1]["auto"] is False


def test_protected_file_upgrade_still_asks_when_setting_off(tmp_path):
    k, selfup, ws, asked = _upgrade_kernel(tmp_path, False, answer=None)
    m0 = k.spawn("manager", "g", None)
    _edit(ws, "kernel.py")
    out, err = k.syscall(m0, "propose_upgrade", {"summary": "touch approvals"})
    assert len(asked) == 1 and "Safety-critical" in asked[0][0]["question"]
    assert selfup.pending() is None  # nobody answered: kept as awaiting, not approved
    assert selfup.history()[-1]["status"] == "awaiting_approval"
    assert not [e for e in _events(k, "upgrade_approved")]


def test_protected_file_upgrade_auto_approves_when_on_and_is_recorded(tmp_path):
    k, selfup, ws, asked = _upgrade_kernel(tmp_path, True)
    m0 = k.spawn("manager", "g", None)
    _edit(ws, "kernel.py")
    _edit(ws, "selfupgrade.py")
    out, err = k.syscall(m0, "propose_upgrade", {"summary": "touch approvals"})
    assert not err and asked == [] and "[PATH: auto-approved]" in out
    assert "kernel.py" in out and "selfupgrade.py" in out
    p = selfup.pending()
    assert p["status"] == "approved" and p["auto"] is True
    ev = _events(k, "upgrade_approved")[-1]
    assert ev["auto"] is True and ev["risky"] is True and ev["new_dependencies"] == []
    assert [x.split(" ")[0] for x in ev["protected"]] == ["kernel.py", "selfupgrade.py"]
    assert ev["diff"].endswith(".diff") and (ws / ev["diff"]).is_file()
    assert p["protected"] == ev["protected"]


def test_new_dependency_upgrade_still_asks(tmp_path):
    k, selfup, ws, asked = _upgrade_kernel(tmp_path, False, answer="Don't install")
    m0 = k.spawn("manager", "g", None)
    _edit(ws)
    (ws / "agentic-os" / "pyproject.toml").write_text(
        '[project]\nname="x"\ndependencies=["anthropic","left-pad"]\n')
    out, err = k.syscall(m0, "propose_upgrade", {"summary": "adds a package"})
    assert len(asked) == 1 and "left-pad" in asked[0][0]["question"]
    assert selfup.pending() is None and out.startswith("Not installed")


def test_unknown_installed_dependencies_ask(tmp_path, shipped):
    (shipped / "pyproject.toml").unlink()  # can't compare: fail closed
    k, selfup, ws, asked = _upgrade_kernel(tmp_path, False, answer="Don't install")
    m0 = k.spawn("manager", "g", None)
    _edit(ws)
    k.syscall(m0, "propose_upgrade", {"summary": "note"})
    assert len(asked) == 1


def test_kernel_without_daemon_keeps_asking(tmp_path):
    k, selfup, ws, asked, _ = kernel_with_selfup(tmp_path)
    assert k.auto_install is None and k.agents_decide is None


# -- item 5: a goal waiting for the user must not hold everything up -----------------

class Pend:
    def __init__(self): self.p = {"id": "u1"}
    def pending(self): return self.p


def _queued(d, running_questions):
    for i, q in enumerate(running_questions):
        g = d.submit(f"run{i}")
        g.status, g.question = "running", q
        d.running[g.id] = None
    return d.submit("new goal")


def test_pending_upgrade_blocks_new_goals_while_one_is_working(tmp_path):
    d = Daemon(tmp_path, selfup=Pend())
    d.options["max_parallel_goals"] = 4
    new = _queued(d, [None])  # a goal that is working
    assert d._next() is None and new.status == "queued"


def test_pending_upgrade_does_not_wait_forever_on_a_goal_waiting_for_the_user(tmp_path):
    d = Daemon(tmp_path, selfup=Pend())
    d.options["max_parallel_goals"] = 4
    new = _queued(d, ["Publish this post?"])  # only waiting for the user's answer
    assert d.all_running_waiting()
    assert d._next() is new and new.status == "running"
    # now something is really working again, so the queue drains for the install
    d.submit("another")
    assert d._next() is None


def test_install_still_waits_for_the_waiting_goal(tmp_path):
    """A restart would lose the question (goals.json drops running goals on load), so the
    install itself must not start while a goal waits."""
    installed = []

    class S(Pend):
        def install_pending(self): installed.append(1)
    d = Daemon(tmp_path, selfup=S())
    _queued(d, ["Publish this post?"])
    d._install_upgrade()
    assert installed == []
    d.running.clear()
    d._install_upgrade()
    assert installed == [1]



# -- setting persistence, dashboard markup, and the wait for the ask paths -------------

def test_setting_default_persists_and_is_in_dashboard(tmp_path):
    d = Daemon(tmp_path)
    assert d.options["auto_install_upgrades"] is True
    d.set_options({"auto_install_upgrades": False})
    assert Daemon(tmp_path).options["auto_install_upgrades"] is False
    html = (Path(__file__).parent.parent / "agentic_os" / "ui" / "dashboard.html").read_text()
    assert 'id="c-autoinst"' in html and '"auto_install_upgrades"' in html
    assert "approved automatically" in html and "installs when idle" in html
    assert "UPGRADE APPROVED AUTOMATICALLY" in html and "self-roll" in html


class _FakeEvent(threading.Event):
    waits: list = []

    def wait(self, timeout=None):
        _FakeEvent.waits.append(timeout)
        return False  # nobody answers, at once


def _real_ask_kernel(tmp_path, monkeypatch, hours):
    """A kernel whose ask goes through the daemon's real _asker (its wait is answer_timeout)."""
    from agentic_os import daemon as dm
    d = Daemon(tmp_path / "d")
    d.set_options({"approval_wait_hours": hours})
    g = d.submit("upgrade")
    monkeypatch.setattr(dm.threading, "Event", _FakeEvent)  # only the ask's event
    _FakeEvent.waits = []
    k, selfup, ws, _asked, _ran = kernel_with_selfup(tmp_path, answer=None)
    k._ask = d._asker(g)
    k.auto_install = lambda: d.options["auto_install_upgrades"] is True
    (ws / "agentic-os" / "pyproject.toml").write_text(
        '[project]\nname="x"\ndependencies=["anthropic"]\n')
    return d, k, selfup, ws


@pytest.mark.parametrize("path", ["setting_off"])  # protected files / packages no longer ask
def test_ask_paths_ask_and_wait_approval_wait_hours(tmp_path, monkeypatch, path):
    d, k, selfup, ws = _real_ask_kernel(tmp_path, monkeypatch, 3)
    if path == "setting_off":
        d.set_options({"auto_install_upgrades": False})
    _edit(ws, "kernel.py" if path == "protected" else "manual.py")
    if path == "new_dependency":
        (ws / "agentic-os" / "pyproject.toml").write_text(
            '[project]\nname="x"\ndependencies=["anthropic","left-pad"]\n')
    m0 = k.spawn("manager", "g", None)
    out, err = k.syscall(m0, "propose_upgrade", {"summary": "x"})
    assert _FakeEvent.waits == [3 * 3600]  # asked once, waited approval_wait_hours
    assert d.answer_timeout == 3 * 3600
    assert len(_events(k, "question")) == 1
    assert not _events(k, "upgrade_approved")
    assert selfup.pending() is None and "nobody answered" in out


def test_clean_upgrade_never_waits(tmp_path, monkeypatch):
    d, k, selfup, ws = _real_ask_kernel(tmp_path, monkeypatch, 3)
    _edit(ws)
    k.syscall(k.spawn("manager", "g", None), "propose_upgrade", {"summary": "x"})
    assert _FakeEvent.waits == [] and _events(k, "upgrade_approved")[-1]["auto"] is True


def test_missing_snapshot_pyproject_asks(tmp_path):
    k, selfup, ws, asked = _upgrade_kernel(tmp_path, False, answer="Don't install")
    (ws / "agentic-os" / "pyproject.toml").unlink()
    _edit(ws)
    k.syscall(k.spawn("manager", "g", None), "propose_upgrade", {"summary": "x"})
    assert len(asked) == 1 and not _events(k, "upgrade_approved")


def test_unparseable_snapshot_pyproject_asks(tmp_path):
    k, selfup, ws, asked = _upgrade_kernel(tmp_path, False, answer="Don't install")
    (ws / "agentic-os" / "pyproject.toml").write_text("[project\nthis is = not toml")
    _edit(ws)
    out, err = k.syscall(k.spawn("manager", "g", None), "propose_upgrade", {"summary": "x"})
    assert len(asked) == 1 and not _events(k, "upgrade_approved")


def test_unparseable_installed_pyproject_asks(tmp_path, shipped):
    (shipped / "pyproject.toml").write_text("[project\nbroken")
    k, selfup, ws, asked = _upgrade_kernel(tmp_path, False, answer="Don't install")
    _edit(ws)
    k.syscall(k.spawn("manager", "g", None), "propose_upgrade", {"summary": "x"})
    assert len(asked) == 1 and not _events(k, "upgrade_approved")


def test_timed_out_ask_keeps_awaiting_approval(tmp_path):
    k, selfup, ws, asked = _upgrade_kernel(tmp_path, False, answer=None)
    m0 = k.spawn("manager", "g", None)
    _edit(ws)
    out, err = k.syscall(m0, "propose_upgrade", {"summary": "note"})
    assert not err and "nobody answered" in out
    assert [h["status"] for h in selfup.history()][-1] == "awaiting_approval"
    assert not [e for e in _events(k, "upgrade_approved")]


# -- result text, labels, PEP 503 names, protected from the real diff ----------------

def test_result_text_says_which_path(tmp_path):
    k, selfup, ws, asked = _upgrade_kernel(tmp_path, True)
    m0 = k.spawn("manager", "g", None)
    _edit(ws)
    out, _ = k.syscall(m0, "propose_upgrade", {"summary": "n"})
    assert out.endswith("[PATH: auto-approved]") and "Roll back" in out
    desc = next(t for t in k.tools_for(m0) if t["name"] == "propose_upgrade")["description"]
    assert "[PATH: auto-approved]" in desc and "[PATH: asked the user" in desc

    for auto, edit, reason in [(False, "manual.py", "setting auto_install_upgrades is off"),
                               ]:
        k, selfup, ws, asked = _upgrade_kernel(tmp_path / reason[:5], auto, answer="Install")
        _edit(ws, edit)
        out, _ = k.syscall(k.spawn("manager", "g", None), "propose_upgrade", {"summary": "n"})
        assert "[PATH: asked the user (" in out and reason in out and asked


def test_result_text_names_new_packages_and_unchecked(tmp_path, shipped):
    k, selfup, ws, asked = _upgrade_kernel(tmp_path, True, answer="Install")
    (ws / "agentic-os" / "pyproject.toml").write_text(
        '[project]\nname="x"\ndependencies=["anthropic","left-pad"]\n')
    _edit(ws)
    out, _ = k.syscall(k.spawn("manager", "g", None), "propose_upgrade", {"summary": "n"})
    assert "[PATH: auto-approved]" in out and "left-pad" in out and not asked
    (shipped / "pyproject.toml").unlink()
    k, selfup, ws, asked = _upgrade_kernel(tmp_path / "b", True, answer="Install")
    _edit(ws)
    out, _ = k.syscall(k.spawn("manager", "g", None), "propose_upgrade", {"summary": "n"})
    assert "[PATH: auto-approved]" in out and not asked
    k, selfup, ws, asked = _upgrade_kernel(tmp_path / "c", False, answer="Install")
    (ws / "agentic-os" / "pyproject.toml").write_text(
        '[project]\nname="x"\ndependencies=["anthropic","left-pad"]\n')
    _edit(ws)
    out, _ = k.syscall(k.spawn("manager", "g", None), "propose_upgrade", {"summary": "n"})
    assert asked and "auto_install_upgrades is off" in out


def test_dashboard_labels_and_roll_back():
    html = (Path(__file__).parent.parent / "agentic_os" / "ui" / "dashboard.html").read_text()
    for s in ("auto-installed", "auto-approved, installs when idle", "self-roll",
              "Roll back the last upgrade", "UPGRADE APPROVED AUTOMATICALLY"):
        assert s in html


def test_dep_name_pep503():
    assert su.dep_name("Foo_Bar.baz[extra]>=1.2; python_version>'3'") == "foo-bar-baz"
    assert su.dep_name("anthropic==0.3") == su.dep_name("Anthropic >=0.4") == "anthropic"


@pytest.mark.parametrize("spec", ["Left_Pad", "left.pad>=1", "LEFT--PAD[x]"])
def test_new_dependency_with_odd_spelling_still_asks(tmp_path, spec):
    k, selfup, ws, asked = _upgrade_kernel(tmp_path, False, answer="Don't install")
    (ws / "agentic-os" / "pyproject.toml").write_text(
        f'[project]\nname="x"\ndependencies=["anthropic","{spec}"]\n')
    _edit(ws)
    k.syscall(k.spawn("manager", "g", None), "propose_upgrade", {"summary": "n"})
    assert len(asked) == 1 and not _events(k, "upgrade_approved")


@pytest.mark.parametrize("spec", ["ANTHROPIC>=2", "anthropic==0.9", "Anthropic", "anthropic >= 1, < 3"])
def test_version_pin_or_respelling_of_existing_dependency_is_not_new(tmp_path, spec):
    k, selfup, ws, asked = _upgrade_kernel(tmp_path, True)
    (ws / "agentic-os" / "pyproject.toml").write_text(
        f'[project]\nname="x"\ndependencies=["{spec}"]\n')
    _edit(ws)
    out, _ = k.syscall(k.spawn("manager", "g", None), "propose_upgrade", {"summary": "n"})
    assert asked == [] and _events(k, "upgrade_approved")[-1]["auto"] is True


def test_protected_comes_from_the_real_diff_not_the_proposal(tmp_path):
    """prepare() derives it from diff() of the installed package vs the snapshot."""
    k, selfup, ws, asked = _upgrade_kernel(tmp_path, True, answer="Don't install")
    _edit(ws, "connectors.py")
    p = selfup.prepare("m0", "claims only a doc change")
    assert p["protected"] and "connectors.py" in p["protected"][0]
    assert [c["path"] for c in p["changes"]] == ["connectors.py"]


# -- review fixes: extras, URLs, optional/dynamic dependencies fail closed -------------

def _asks(tmp_path, pyproject, auto=False):
    # the setting is OFF here: with it ON these upgrades are approved without a question
    # (see test_all_risky_upgrades_auto_approve_when_on)
    k, selfup, ws, asked = _upgrade_kernel(tmp_path, auto, answer="Don't install")
    (ws / "agentic-os" / "pyproject.toml").write_text(pyproject)
    _edit(ws)
    out, _ = k.syscall(k.spawn("manager", "g", None), "propose_upgrade", {"summary": "n"})
    return k, asked, out


@pytest.mark.parametrize("spec", [
    "anthropic[bedrock]==0.9",                    # extra-only addition
    "anthropic; python_version>'3.9'",            # marker change
    "anthropic @ https://example.com/a.whl",      # direct URL reference
    "anthropic @ git+https://example.com/a.git",
    "anthropic !!garbage??",                      # can't be parsed for sure
])
def test_extras_url_marker_or_unparseable_dependency_asks(tmp_path, spec):
    k, asked, out = _asks(tmp_path, f'[project]\nname="x"\ndependencies=["{spec}"]\n')
    assert len(asked) == 1 and not _events(k, "upgrade_approved")
    assert "[PATH: asked the user" in out


def test_optional_dependencies_change_asks(tmp_path):
    k, asked, out = _asks(tmp_path, '[project]\nname="x"\ndependencies=["anthropic"]\n'
                          '[project.optional-dependencies]\ndev=["left-pad"]\n')
    assert len(asked) == 1 and not _events(k, "upgrade_approved")


def test_dynamic_dependencies_ask(tmp_path):
    k, asked, out = _asks(tmp_path, '[project]\nname="x"\ndynamic=["dependencies"]\n')
    assert len(asked) == 1 and not _events(k, "upgrade_approved")


def test_pure_pin_change_auto_approves(tmp_path):
    k, selfup, ws, asked = _upgrade_kernel(tmp_path, True)
    (ws / "agentic-os" / "pyproject.toml").write_text(
        '[project]\nname="x"\ndependencies=["anthropic>=9.9"]\n')
    _edit(ws)
    k.syscall(k.spawn("manager", "g", None), "propose_upgrade", {"summary": "n"})
    assert asked == [] and _events(k, "upgrade_approved")[-1]["auto"] is True


# -- strict dependency check: only a plain 'name<spec>' of an installed name auto-approves -----

@pytest.mark.parametrize("spec", [
    "foo (>=1.0)",                            # literal parentheses case
    "anthropic (>=1.0)",                      # parentheses
    "anthropic[bedrock] (==0.9)",             # extra + parentheses
    "anthropic>=1; python_version>'3.9'",     # pin + marker
    "anthropic[bedrock]>=1",                  # pin + extra
    "anthropic>=1 ; extra=='x'",
    "anthropic>=1 @ https://x.y/a.whl",       # URL
    "anthropic>=",                            # parse failure
    "anthropic>=1 junk",
    "",
])
def test_strict_forms_that_are_not_plain_pins_ask(tmp_path, spec):
    k, asked, out = _asks(tmp_path, f'[project]\nname="x"\ndependencies=["{spec}"]\n')
    assert len(asked) == 1 and not _events(k, "upgrade_approved")


def test_installed_line_with_extra_or_marker_never_auto_approves(tmp_path, shipped):
    (shipped / "pyproject.toml").write_text(
        '[project]\nname="x"\ndependencies=["anthropic[bedrock]>=1"]\n')
    k, asked, out = _asks(tmp_path, '[project]\nname="x"\ndependencies=["anthropic>=2"]\n')
    assert len(asked) == 1 and not _events(k, "upgrade_approved")


def test_pin_change_with_different_normalisation_auto_approves(tmp_path, shipped):
    (shipped / "pyproject.toml").write_text(
        '[project]\nname="x"\ndependencies=["Foo_Bar>=1"]\n')
    k, selfup, ws, asked = _upgrade_kernel(tmp_path, True)
    (ws / "agentic-os" / "pyproject.toml").write_text(
        '[project]\nname="x"\ndependencies=["foo-bar>=2"]\n')
    _edit(ws)
    k.syscall(k.spawn("manager", "g", None), "propose_upgrade", {"summary": "n"})
    assert asked == [] and _events(k, "upgrade_approved")[-1]["auto"] is True


# -- an auto-approved upgrade installs only when no goal is running ---------------------

def test_auto_approved_upgrade_does_not_install_while_a_goal_runs(tmp_path):
    installed = []

    class S(Pend):
        def __init__(self): self.p = {"id": "u1", "status": "approved", "auto": True}
        def install_pending(self): installed.append(1)
    d = Daemon(tmp_path, selfup=S())
    g = d.submit("busy")
    g.status, g.question = "running", None
    d.running[g.id] = None          # a goal is working
    d._install_upgrade()
    assert installed == []
    d.running.clear()               # idle now
    d._install_upgrade()
    assert installed == [1]


# -- the LinkedIn gate and the protected list stay intact -----------------------------

def test_linkedin_gate_intact_still_asks_publish(tmp_path):
    fake = FakeLinkedIn()
    li = connected(tmp_path, fake)
    s = Settings(workspace=str(tmp_path / "ws"))
    s.review_final_answer = False
    client = FakeClient({"claude-opus-5-5": [
        tool("delegate", task="post it", tier="junior", review=False), text("done")],
        "claude-haiku-5-5": [tool("linkedin_post", text="Hello"), text("posted")]}, [])
    asked = []
    k = Kernel(client, s, state_dir=str(tmp_path / ".aos"), connectors=li,
               ask=lambda pid, q, items: asked.append(items) or "Don't publish",
               agents_decide=lambda: True, auto_install=lambda: True)
    k.run("post hello")
    assert asked and asked[0][0]["options"] == ["Publish", "Don't publish"]
    assert fake.posts == []


def test_linkedin_post_excluded_from_auto_handling_in_source():
    import inspect
    from agentic_os import kernel as km
    src = inspect.getsource(km.Kernel)
    assert '"ask_user", "linkedin_post", "propose_upgrade"' in src  # hidden without an asker
    assert "Don't publish" in src and "Publish" in src


TODAYS_PROTECTED = {"kernel.py", "config.py", "runtime.py", "connectors.py", "selfupgrade.py",
                    "daemon.py", "web.py", "seccomp.json"}


def test_protected_list_intact():
    assert TODAYS_PROTECTED <= set(su.PROTECTED)


# -- upgrade 20261219 autoinstall-all: risky upgrades auto-approve, recorded afterwards ------

@pytest.mark.parametrize("pyproject,expect_new", [
    ('[project]\nname="x"\ndependencies=["anthropic","left-pad"]\n', ["left-pad"]),
    ('[project]\nname="x"\ndependencies=["anthropic @ https://example.com/a.whl"]\n', None),
    ('[project]\nname="x"\ndynamic=["dependencies"]\n', None),
    ('[project]\nname="x"\ndependencies=["anthropic !!garbage??"]\n', None),
])
def test_all_risky_upgrades_auto_approve_when_on(tmp_path, pyproject, expect_new):
    k, asked, out = _asks(tmp_path, pyproject, auto=True)
    assert asked == [] and "[PATH: auto-approved]" in out
    ev = _events(k, "upgrade_approved")[-1]
    assert ev["auto"] is True and ev["risky"] is True
    if expect_new:
        assert ev["new_dependencies"] == expect_new and "left-pad" in out
    else:  # uncertain lines are listed too
        assert ev["new_dependencies"]  # the new or uncertain lines are listed


def test_clean_upgrade_logs_not_risky(tmp_path):
    k, selfup, ws, asked = _upgrade_kernel(tmp_path, True)
    _edit(ws)
    k.syscall(k.spawn("manager", "g", None), "propose_upgrade", {"summary": "n"})
    ev = _events(k, "upgrade_approved")[-1]
    assert ev["risky"] is False and ev["protected"] == [] and ev["new_dependencies"] == []


def test_missing_installed_pyproject_auto_approves_when_on(tmp_path, shipped):
    (shipped / "pyproject.toml").unlink()
    k, selfup, ws, asked = _upgrade_kernel(tmp_path, True)
    _edit(ws)
    k.syscall(k.spawn("manager", "g", None), "propose_upgrade", {"summary": "n"})
    assert asked == [] and _events(k, "upgrade_approved")[-1]["auto"] is True


def test_failing_tests_never_auto_approve(tmp_path):
    k, selfup, ws, asked = _upgrade_kernel(tmp_path, True)
    k._selftest = lambda command, timeout: "1 failed, 5 passed in 1s"
    _edit(ws, "kernel.py")
    out, err = k.syscall(k.spawn("manager", "g", None), "propose_upgrade", {"summary": "n"})
    assert asked == [] and selfup.pending() is None and "didn't pass" in out
    assert not _events(k, "upgrade_approved")


def _install_with(tmp_path, selfup, prop):
    pdir = tmp_path / "p"; (pdir / su.PACKAGE).mkdir(parents=True, exist_ok=True)
    ran = []
    selfup._sudo = lambda *a: ran.append(a)
    selfup._backup = lambda: tmp_path
    selfup._watch = lambda *a, **kw: None
    (selfup.dir / "pending.json").write_text(json.dumps({**prop, "dir": str(pdir)}))
    try:
        selfup.install_pending()
    except Exception:
        pass
    return [a for a in ran if "pip" in str(a[0])]


def test_unchecked_dependencies_install_exactly_like_manual_approval(tmp_path):
    """Automatic and manual approval share install_pending: pip installs ONLY the
    new_dependencies list; unchecked lines alone install nothing (unchanged, unhandled)."""
    k, selfup, ws, asked = _upgrade_kernel(tmp_path, True)
    base = {"id": "u9", "status": "approved", "dependencies": ["anthropic", "foo @ https://x/y.whl"],
            "dependencies_unchecked": True}
    assert _install_with(tmp_path, selfup, {**base, "new_dependencies": []}) == []
    pips = _install_with(tmp_path, selfup, {**base, "new_dependencies": ["left-pad"],
                                            "auto": True})
    assert len(pips) == 1 and pips[0][-1] == "left-pad" and "foo @ https://x/y.whl" not in pips[0]
    pips_manual = _install_with(tmp_path, selfup, {**base, "new_dependencies": ["left-pad"]})
    assert pips_manual == pips


# -- diff endpoint and links ---------------------------------------------------------------

def _serve(tmp_path, auto_risky=True):
    import urllib.request, urllib.error
    k, selfup, ws, asked = _upgrade_kernel(tmp_path / "k", True)
    _edit(ws, "kernel.py")
    (ws / "agentic-os" / "pyproject.toml").write_text(
        '[project]\nname="x"\ndependencies=["anthropic","left-pad"]\n')
    k.syscall(k.spawn("manager", "g", None), "propose_upgrade", {"summary": "n"})
    h = selfup.history()[-1]
    d = Daemon(tmp_path / "d", backend="api", kernel_factory=lambda *a: None, learn=False,
               selfup=selfup)
    d.options["self_upgrade"] = True
    d.workspace = ws  # the snapshot's diff lives in this workspace
    server = d.serve("127.0.0.1", 0)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{server.server_address[1]}"

    def get(path, token=None):
        req = urllib.request.Request(base + path,
                                     headers={"Authorization": f"Bearer {token}"} if token else {})
        try:
            r = urllib.request.urlopen(req)
            return r.status, r.read().decode()
        except urllib.error.HTTPError as e:
            return e.code, e.read().decode()
    return d, h, get, server


def test_diff_endpoint_needs_bearer_token_and_serves_stored_diff(tmp_path):
    d, h, get, server = _serve(tmp_path)
    try:
        code, body = get(f"/api/self/{h['id']}/diff", d.token)
        assert code == 200 and "kernel.py" in body and body == (d.workspace / h["diff"]).read_text()
        assert get(f"/api/self/{h['id']}/diff")[0] == 401
        assert get(f"/api/self/{h['id']}/diff", "wrong")[0] == 401
        assert get("/api/self/nope/diff", d.token)[0] == 404
    finally:
        server.shutdown()


def test_status_api_shows_protected_and_new_packages_for_auto_approved_upgrade(tmp_path):
    import json as _j
    d, h, get, server = _serve(tmp_path)
    try:
        code, body = get("/api/self", d.token)
        top = _j.loads(body)["history"][0]
        assert code == 200 and top["auto"] is True and top["id"] == h["id"]
        assert top["protected"][0].startswith("kernel.py") and top["new_dependencies"] == ["left-pad"]
        assert top["diff"] == h["diff"]
    finally:
        server.shutdown()


def test_goal_page_and_settings_markup_link_the_diff_endpoint():
    html = (Path(__file__).parent.parent / "agentic_os" / "ui" / "dashboard.html").read_text()
    assert html.count('data-diffid="${esc(') >= 2  # goal page event line and Settings row
    assert "/api/self/${encodeURIComponent(a.dataset.diffid)}/diff" in html
    assert '"Authorization": "Bearer " + token' in html



def test_dashboard_shows_protected_new_packages_and_diff_link():
    html = (Path(__file__).parent.parent / "agentic_os" / "ui" / "dashboard.html").read_text()
    for s in ("Installed automatically. Changed safety-critical files:", "New packages:",
              "autoNote(x.protected", "autoNote(e.protected", 'data-diff="${esc(x.diff)}"'):
        assert s in html
    assert "except ones that change safety-critical files" not in html


def test_history_entry_carries_protected_packages_and_diff(tmp_path):
    """What Settings > Self-upgrade reads (the status API lists selfup.history())."""
    k, selfup, ws, asked = _upgrade_kernel(tmp_path, True)
    _edit(ws, "kernel.py")
    (ws / "agentic-os" / "pyproject.toml").write_text(
        '[project]\nname="x"\ndependencies=["anthropic","left-pad"]\n')
    k.syscall(k.spawn("manager", "g", None), "propose_upgrade", {"summary": "n"})
    h = selfup.history()[-1]
    assert h["status"] == "approved" and h["auto"] is True
    assert h["protected"][0].startswith("kernel.py") and h["new_dependencies"] == ["left-pad"]
    assert (ws / h["diff"]).is_file()


def test_manual_and_readme_say_auto_install_covers_protected_files():
    text = (Path(__file__).parent.parent / "agentic_os" / "manual.py").read_text()
    assert "automate, never ask" in text and "STILL asks the user when it changes" not in text
    readme = Path(__file__).parent.parent / "README.md"
    if readme.exists():  # the propose_upgrade snapshot has no README.md
        assert "even when the upgrade changes safety-critical files" in readme.read_text()
