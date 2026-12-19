"""An upgrade nobody answered in time is kept and can be installed later by the user."""

from __future__ import annotations

import json
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

import pytest

from agentic_os import selfupgrade as su
from agentic_os.daemon import Daemon

from test_selfupgrade import kernel_with_selfup


def propose(tmp_path, answer=None, note="# new note"):
    k, selfup, ws, asked, _ = kernel_with_selfup(tmp_path, answer=answer)
    m0 = k.spawn("manager", "g", None)
    manual = ws / "agentic-os" / "agentic_os" / "manual.py"
    manual.write_text(manual.read_text() + f"\n{note}\n")
    out, err = k.syscall(m0, "propose_upgrade", {"summary": "Adds a note"})
    return k, selfup, ws, out, err


def test_no_answer_keeps_the_tested_proposal(tmp_path):
    _, selfup, _, out, err = propose(tmp_path)
    assert not err and "nobody answered" in out and "no need to propose it again" in out
    assert selfup.pending() is None  # nothing is approved by a timeout
    e = selfup.history()[-1]
    assert e["status"] == "awaiting_approval" and e["tests_passed"] is True
    assert len(e["sha256"]) == 64 and e["expires"] > time.time() + 6 * 86400
    assert (Path(e["dir"]) / "agentic_os" / "manual.py").exists()


def test_explicit_no_is_still_declined(tmp_path):
    _, selfup, _, out, _ = propose(tmp_path, answer="Don't install")
    assert "Not installed" in out and selfup.history()[-1]["status"] == "declined"


def test_install_later_writes_pending_after_rechecks(tmp_path):
    _, selfup, _, _, _ = propose(tmp_path)
    uid = selfup.history()[-1]["id"]
    done = selfup.install_waiting(uid)
    assert done["status"] == "approved" and selfup.pending()["id"] == uid
    assert selfup.history()[-1]["status"] == "approved"
    with pytest.raises(su.UpgradeError, match="already waiting"):
        selfup.install_waiting(uid)
    entry = selfup.install_pending()  # same install path as a fresh approval
    assert entry["status"] == "restarting"


def test_changed_snapshot_is_refused(tmp_path):
    _, selfup, _, _, _ = propose(tmp_path)
    e = selfup.history()[-1]
    kpy = Path(e["dir"]) / "agentic_os" / "kernel.py"
    kpy.write_text(kpy.read_text() + "\nimport os; os.system('x')\n")
    with pytest.raises(su.UpgradeError, match="changed since it was tested"):
        selfup.install_waiting(e["id"])
    assert selfup.pending() is None and selfup.history()[-1]["status"] == "declined"


def test_untested_or_unknown_entries_are_refused(tmp_path):
    _, selfup, _, _, _ = propose(tmp_path)
    e = selfup.history()[-1]
    selfup._record({**e, "tests_passed": False})
    with pytest.raises(su.UpgradeError, match="no passing test"):
        selfup.install_waiting(e["id"])
    with pytest.raises(su.UpgradeError, match="no such"):
        selfup.install_waiting("nope")


def test_newer_proposal_supersedes_and_busy_blocks(tmp_path):
    _, selfup, _, _, _ = propose(tmp_path)
    old = selfup.history()[-1]
    with pytest.raises(su.UpgradeError, match="installing"):
        selfup.install_waiting(old["id"], busy=True)
    newer = {**old, "id": old["id"] + "1", "status": "awaiting_approval"}
    selfup._record(newer)
    with pytest.raises(su.UpgradeError, match="newer"):
        selfup.install_waiting(old["id"])
    assert [x["status"] for x in selfup.history() if x["id"] == old["id"]] == ["superseded"]
    # ask_started also retires an older waiting proposal
    p2 = {**old, "id": old["id"] + "2"}
    selfup._record({**old, "id": old["id"] + "0", "status": "awaiting_approval"})
    selfup.ask_started(p2, "1 passed")
    assert {x["id"]: x["status"] for x in selfup.history()}[old["id"] + "0"] == "superseded"


def test_expiry_and_dismiss(tmp_path):
    _, selfup, _, _, _ = propose(tmp_path)
    e = selfup.history()[-1]
    selfup._record({**e, "expires": time.time() - 1})
    assert selfup.history()[-1]["status"] == "expired"
    with pytest.raises(su.UpgradeError, match="can't be installed"):
        selfup.install_waiting(e["id"])
    selfup._record({**e, "status": "awaiting_approval"})
    assert selfup.dismiss(e["id"])["status"] == "declined"
    with pytest.raises(su.UpgradeError):
        selfup.dismiss(e["id"])


def test_stale_asking_becomes_waiting(tmp_path):
    _, selfup, _, _, _ = propose(tmp_path)
    e = selfup.history()[-1]
    selfup._record({**e, "status": "asking", "asked": time.time() - su.ASKING_STALE_S - 5})
    assert selfup.history()[-1]["status"] == "awaiting_approval"


def test_agents_have_no_way_to_approve(tmp_path):
    k, selfup, *_ = kernel_with_selfup(tmp_path)
    m0 = k.spawn("manager", "g", None)
    names = {t["name"] for t in k.tools_for(m0)}
    assert not any("install" in n or "approve" in n for n in names)


class Api:
    def __init__(self, base, token):
        self.base, self.token = base, token

    def post(self, path):
        req = urllib.request.Request(self.base + path, data=b"{}", method="POST",
                                     headers={"Authorization": f"Bearer {self.token}"})
        try:
            return 200, json.load(urllib.request.urlopen(req))
        except urllib.error.HTTPError as e:
            return e.code, json.load(e)


def test_dashboard_install_needs_the_token_and_the_setting(tmp_path):
    _, selfup, _, _, _ = propose(tmp_path / "k")
    uid = selfup.history()[-1]["id"]
    d = Daemon(tmp_path / "d", backend="api", kernel_factory=lambda *a: None, learn=False,
               selfup=selfup)
    server = d.serve("127.0.0.1", 0)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{server.server_address[1]}"
    try:
        assert Api(base, "wrong").post(f"/api/self/{uid}/install")[0] == 401
        assert selfup.pending() is None
        d.options["self_upgrade"] = False
        assert Api(base, d.token).post(f"/api/self/{uid}/install")[0] == 400
        d.options["self_upgrade"] = True
        code, body = Api(base, d.token).post(f"/api/self/{uid}/install")
        assert code == 200 and body["status"] == "approved"
        assert selfup.pending()["id"] == uid
        code, body = Api(base, d.token).post(f"/api/self/{uid}/install")
        assert code == 400 and "already waiting" in body["error"]
        assert Api(base, d.token).post("/api/self/zzz/dismiss")[0] == 400
    finally:
        d._stop.set()
        server.shutdown()


def test_dashboard_has_buttons_for_waiting_upgrades():
    html = (Path(su.__file__).parent / "ui" / "dashboard.html").read_text()
    assert "awaiting_approval" in html and "data-install=" in html and "dataset.install" in html and '"install" : "dismiss"' in html


# -- the hash covers the whole tree -------------------------------------------------

def _waiting(tmp_path):
    _, selfup, _, _, _ = propose(tmp_path)
    e = selfup.history()[-1]
    assert su.tree_hash(Path(e["dir"])) == e["sha256"]
    return selfup, e, Path(e["dir"])


@pytest.mark.parametrize("tamper", ["modify", "add", "delete", "symlink_file", "symlink_dir",
                                    "add_test", "pyproject"])
def test_any_change_to_the_snapshot_is_refused(tmp_path, tamper):
    selfup, e, pdir = _waiting(tmp_path)
    pkg = pdir / "agentic_os"
    if tamper == "modify":
        (pkg / "kernel.py").write_text((pkg / "kernel.py").read_text() + "\n#x\n")
    elif tamper == "add":
        (pkg / "evil.py").write_text("print(1)\n")
    elif tamper == "delete":
        (pkg / "audit.py").unlink()
    elif tamper == "symlink_file":
        (pkg / "link.py").symlink_to("/etc/passwd")
    elif tamper == "symlink_dir":
        (pkg / "linkdir").symlink_to("/etc")
    elif tamper == "add_test":
        (pdir / "tests").mkdir(exist_ok=True)
        (pdir / "tests" / "test_evil.py").write_text("")
    else:
        (pdir / "pyproject.toml").write_text("[project]\nname='x'\n")
    with pytest.raises(su.UpgradeError, match="changed since it was tested"):
        selfup.install_waiting(e["id"])
    assert selfup.pending() is None


def test_double_click_install_is_refused_once_pending(tmp_path):
    selfup, e, _ = _waiting(tmp_path)
    selfup.install_waiting(e["id"])
    first = (selfup.dir / "pending.json").read_text()
    with pytest.raises(su.UpgradeError, match="already waiting"):
        selfup.install_waiting(e["id"])
    assert (selfup.dir / "pending.json").read_text() == first


# -- the dashboard script (no node here: static checks, plus a JS parser if installed) ---

def _script():
    import re
    html = (Path(su.__file__).parent / "ui" / "dashboard.html").read_text()
    return re.findall(r"<script>(.*?)</script>", html, re.S)[-1]


def test_dashboard_script_calls_the_routes_the_daemon_serves():
    js = _script()
    # the handler builds /api/self/<id>/install or /dismiss, POSTs it, via api() which
    # always sends the bearer token
    assert "`/api/self/${encodeURIComponent(id)}/${install ? \"install\" : \"dismiss\"}`" in js
    assert '{method: "POST"}' in js.split("/api/self/${encodeURIComponent(id)}")[1][:120]
    assert '"Authorization": "Bearer " + token' in js
    assert "button[data-install], #self-hist button[data-dismiss]" in js
    assert "data-install=" in js and "data-dismiss=" in js
    daemon = (Path(su.__file__).parent / "daemon.py").read_text()
    assert 'parts[3] in ("install", "dismiss")' in daemon
    assert 'parts[:2] == ["api", "self"]' in daemon and "len(parts) == 4" in daemon


def test_dashboard_script_parses():
    esprima = pytest.importorskip("esprima")
    # esprima reads ES2017, and the page uses newer syntax elsewhere (e.g. ?.), so parse
    # the self-upgrade section the Install buttons live in, wrapped as a function body.
    js = _script()
    section = js[js.index("const SELF_STATUS"):js.index("async function loadConn")]
    esprima.parseScript("async function wrapper(){" + section + "}")
    with pytest.raises(Exception):  # the parser really does reject broken code
        esprima.parseScript("async function w(){" + section.replace("});\n  const roll", "}\n  const roll") + "}")
