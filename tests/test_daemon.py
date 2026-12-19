"""agentd: queue, worker, HTTP API, auth, cancel, crash recovery (fake kernel)."""

from __future__ import annotations

import json
import os
import threading
import time
import urllib.error
import urllib.request

import pytest

from agentic_os.audit import AuditLog
from agentic_os.console import Api, describe
from agentic_os.daemon import Daemon


class FakeKernel:
    def __init__(self, daemon, goal, block=False):
        self.audit = AuditLog(daemon.run_dir(goal.id) / "audit.jsonl")
        self.cancelled = threading.Event()
        self.block = block
        self.ask = daemon._asker(goal)
        self.daemon = daemon
        self.history = None

    def run(self, goal, history=""):
        self.history = history
        if goal.startswith("ask"):
            answer = self.ask("m0", "Which colour?", [{"question": "Which colour?",
                                                       "options": ["red", "green"]}])
            return {"status": "done", "answer": f"colour: {answer}", "spent_usd": 0.01,
                    "verdict": None}
        if goal.startswith("make"):
            site = self.daemon.workspace / "my site"
            site.mkdir(parents=True, exist_ok=True)
            (site / "index.html").write_text('<script src="app.js"></script>')
            (site / "app.js").write_text("console.log(1)")
        self.audit.log("run_start", budget_usd=1)
        self.audit.log("spawn", pid="m0", role="manager", model="m", parent=None, task=goal)
        if self.block:
            self.cancelled.wait(10)
            return {"status": "cancelled", "answer": "[stopped]", "spent_usd": 0.01,
                    "verdict": None}
        self.audit.log("run_end", status="done", spent_usd=0.05)
        return {"status": "done", "answer": f"did: {goal}", "spent_usd": 0.05,
                "verdict": {"decision": "approve"}}

    def cancel(self):
        self.cancelled.set()


@pytest.fixture
def agentd(tmp_path):
    kernels = []

    def factory(d, g):
        k = FakeKernel(d, g, block="block" in g.goal)
        kernels.append(k)
        return k

    d = Daemon(tmp_path, backend="api", kernel_factory=factory, answer_timeout=5)
    d.kernels = kernels
    d.options["max_parallel_goals"] = 1  # these tests expect goals one at a time
    server = d.serve("127.0.0.1", 0)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    threading.Thread(target=d.worker, daemon=True).start()
    base = f"http://127.0.0.1:{server.server_address[1]}"
    yield d, Api(base, d.token), base
    d._stop.set()
    server.shutdown()


def wait_for(api, gid, statuses, timeout=5):
    end = time.time() + timeout
    while time.time() < end:
        g = api.get(f"/api/goals/{gid}")
        if g["status"] in statuses:
            return g
        time.sleep(0.05)
    raise AssertionError(f"{gid} never reached {statuses}: {g['status']}")


def test_submit_runs_and_reports(agentd):
    d, api, _ = agentd
    g = api.post("/api/goals", {"goal": "say hi", "budget": 0.5})
    assert g["status"] == "queued" and g["budget"] == 0.5
    done = wait_for(api, g["id"], {"done"})
    assert done["answer"] == "did: say hi" and done["verdict"] == "approve"
    ev = api.get(f"/api/goals/{g['id']}/events?after=0")
    assert [e["event"] for e in ev["events"]] == ["run_start", "spawn", "run_end"]
    more = api.get(f"/api/goals/{g['id']}/events?after={ev['next']}")
    assert more["events"] == []                       # incremental polling
    state = api.get("/api/state")
    assert state["spent_usd"] == 0.05 and state["goals"][0]["id"] == g["id"]
    assert describe(ev["events"][1]).startswith("m0 spawned: manager")


def test_api_needs_token(agentd):
    _, _, base = agentd
    with pytest.raises(urllib.error.HTTPError) as e:
        urllib.request.urlopen(base + "/api/state")
    assert e.value.code == 401
    with pytest.raises(urllib.error.HTTPError):
        Api(base, "wrong").get("/api/state")
    page = urllib.request.urlopen(base + "/").read().decode()  # the page itself is public
    assert "AGENTIC" in page and "Authorization" in page


def test_cancel_running_and_queued(agentd):
    d, api, _ = agentd
    running = api.post("/api/goals", {"goal": "block forever"})
    queued = api.post("/api/goals", {"goal": "next one"})
    wait_for(api, running["id"], {"running"})
    assert api.post(f"/api/goals/{queued['id']}/cancel")["status"] == "cancelled"
    api.post(f"/api/goals/{running['id']}/cancel")
    assert wait_for(api, running["id"], {"cancelled"})["answer"] == "[stopped]"
    time.sleep(0.3)
    assert api.get(f"/api/goals/{queued['id']}")["status"] == "cancelled"  # never ran


def test_restart_marks_running_as_interrupted(tmp_path):
    d = Daemon(tmp_path, backend="api")
    g = d.submit("long job")
    g.status = "running"
    d._save()
    d2 = Daemon(tmp_path, backend="api")
    assert d2.goals[g.id].status == "interrupted"
    assert d2.token == d.token                         # token survives restarts
    assert (tmp_path / ".aos" / "token").stat().st_mode & 0o777 == 0o600


def test_bad_requests(agentd):
    _, api, _ = agentd
    with pytest.raises(urllib.error.HTTPError) as e:
        api.post("/api/goals", {"goal": "   "})
    assert e.value.code == 400
    with pytest.raises(urllib.error.HTTPError) as e:
        api.get("/api/goals/nope")
    assert e.value.code == 404


FAKE_CLAUDE = r'''#!/usr/bin/env python3
import os, sys
print("Opening browser to sign in...\r\nIf the browser didn't open, visit:\r\n"
      "\x1b]8;;https://claude.ai/oauth/authorize?x=1\x07https://claude.ai/oauth/authorize?x=1"
      "\x1b]8;;\x07\r\nPaste code here if prompted > ", end="", flush=True)
while True:
    code = sys.stdin.readline().strip()
    if code == "good":
        d = os.path.join(os.environ["HOME"], ".claude")
        os.makedirs(d, exist_ok=True)
        open(os.path.join(d, ".credentials.json"), "w").write("{}")
        print("Login successful.", flush=True)
        sys.exit(0)
    print("Invalid code. Paste code here if prompted > ", end="", flush=True)
'''


def test_claude_login_through_api(tmp_path, monkeypatch):
    from agentic_os.login import ClaudeLogin
    monkeypatch.setenv("HOME", str(tmp_path))
    cli = tmp_path / "claude"
    cli.write_text(FAKE_CLAUDE)
    cli.chmod(0o755)
    login = ClaudeLogin(cli=str(cli))
    st = login.start()
    assert st["state"] == "waiting_code" and not st["signed_in"]
    assert st["url"] == "https://claude.ai/oauth/authorize?x=1"
    st = login.submit_code("bad", wait=1.5)
    assert st["state"] == "waiting_code" and "wasn't accepted" in st["error"]
    st = login.submit_code("good")
    assert st["state"] == "done" and st["signed_in"]


def test_agent_asks_and_user_answers(agentd):
    d, api, _ = agentd
    g = api.post("/api/goals", {"goal": "ask me"})
    end = time.time() + 5
    while not api.get(f"/api/goals/{g['id']}")["question"] and time.time() < end:
        time.sleep(0.05)
    detail = api.get(f"/api/goals/{g['id']}")
    assert detail["question"] == "Which colour?" and detail["asked_by"] == "m0"
    assert api.get("/api/state")["goals"][0]["question"] == "Which colour?"
    api.post(f"/api/goals/{g['id']}/answer", {"text": "green"})
    done = wait_for(api, g["id"], {"done"})
    assert done["answer"] == "colour: green" and done["question"] is None
    with pytest.raises(urllib.error.HTTPError) as e:  # nothing is waiting any more
        api.post(f"/api/goals/{g['id']}/answer", {"text": "blue"})
    assert e.value.code == 400


def test_follow_up_gets_the_thread(agentd):
    d, api, _ = agentd
    a = api.post("/api/goals", {"goal": "write a poem"})
    wait_for(api, a["id"], {"done"})
    b = api.post("/api/goals", {"goal": "make it shorter", "follow_up": a["id"]})
    wait_for(api, b["id"], {"done"})
    c = api.post("/api/goals", {"goal": "now in French", "follow_up": b["id"]})
    wait_for(api, c["id"], {"done"})
    assert d.kernels[2].history == ("User: write a poem\nAgentic OS: did: write a poem\n\n"
                                    "User: make it shorter\nAgentic OS: did: make it shorter")
    thread = api.get(f"/api/goals/{c['id']}")["thread"]
    assert [t["id"] for t in thread] == [a["id"], b["id"]]
    with pytest.raises(urllib.error.HTTPError):
        api.post("/api/goals", {"goal": "x", "follow_up": "nope"})


def test_upload_lands_in_workspace(agentd):
    d, api, base = agentd
    req = urllib.request.Request(f"{base}/api/files?name=../../My%20CV.pdf", data=b"%PDF-1",
                                 method="POST", headers={"Authorization": f"Bearer {d.token}"})
    path = json.load(urllib.request.urlopen(req))["path"]
    assert path == "uploads/My_CV.pdf"
    assert (d.workspace / path).read_bytes() == b"%PDF-1"
    again = json.load(urllib.request.urlopen(urllib.request.Request(
        f"{base}/api/files?name=My%20CV.pdf", data=b"2", method="POST",
        headers={"Authorization": f"Bearer {d.token}"})))["path"]
    assert again == "uploads/My_CV-1.pdf"


def test_answer_by_clicking_options(agentd):
    d, api, _ = agentd
    g = api.post("/api/goals", {"goal": "ask again"})
    end = time.time() + 5
    while not api.get(f"/api/goals/{g['id']}")["questions"] and time.time() < end:
        time.sleep(0.05)
    assert api.get(f"/api/goals/{g['id']}")["questions"][0]["options"] == ["red", "green"]
    api.post(f"/api/goals/{g['id']}/answer", {"answers": ["red"]})
    done = wait_for(api, g["id"], {"done"})
    assert done["answer"] == "colour: red"


def test_continue_a_stopped_run(agentd):
    d, api, _ = agentd
    g = api.post("/api/goals", {"goal": "block forever"})
    wait_for(api, g["id"], {"running"})
    api.post(f"/api/goals/{g['id']}/cancel")
    wait_for(api, g["id"], {"cancelled"})
    with pytest.raises(urllib.error.HTTPError):  # a finished run can't be "continued"
        done = api.post("/api/goals", {"goal": "x"})
        wait_for(api, done["id"], {"done"})
        api.post(f"/api/goals/{done['id']}/continue", {})
    c = api.post(f"/api/goals/{g['id']}/continue", {"budget": 4})
    assert c["follow_up"] == g["id"] and c["budget"] == 4
    wait_for(api, c["id"], {"done"})
    history = d.kernels[-1].history
    assert "User: block forever" in history
    assert "stopped early because it was cancelled" in history
    assert "Progress of that run:" in history and "- m0" in history


def test_files_browse_and_serve_sandboxed(agentd):
    d, api, base = agentd
    old = d.workspace / "old.txt"
    d.workspace.mkdir(parents=True, exist_ok=True)
    old.write_text("before")
    os.utime(old, (1, 1))
    (d.state / "secret").write_text("nope")
    g = api.post("/api/goals", {"goal": "make a site"})
    done = wait_for(api, g["id"], {"done"})
    # the goal lists what it made, not what was there before
    assert [f["path"] for f in done["files"]] == ["my site/app.js", "my site/index.html"]
    key = done["files_key"]
    assert key != d.token

    listing = api.get("/api/workspace?path=my%20site")
    assert [e["name"] for e in listing["entries"]] == ["app.js", "index.html"]
    assert api.get("/api/workspace")["entries"][0] == {**api.get("/api/workspace")["entries"][0],
                                                      "name": "my site", "dir": True}

    r = urllib.request.urlopen(f"{base}/files/{key}/my%20site/index.html")
    assert r.read() == b'<script src="app.js"></script>'
    assert r.headers["Content-Type"].startswith("text/html")
    assert r.headers["Content-Security-Policy"].startswith("sandbox allow-scripts")
    r = urllib.request.urlopen(f"{base}/files/{key}/my%20site/app.js")
    assert "javascript" in r.headers["Content-Type"]
    # a folder redirects to its slash form, then serves index.html
    r = urllib.request.urlopen(f"{base}/files/{key}/my%20site")
    assert r.url.endswith("/my%20site/") and r.read().startswith(b"<script")

    for bad in [f"/files/{d.token}/old.txt", f"/files/{key}/../.aos/secret",
                f"/files/{key}/%2e%2e/.aos/secret", "/files/wrong/old.txt"]:
        with pytest.raises(urllib.error.HTTPError) as e:
            urllib.request.urlopen(base + bad)
        assert e.value.code == 404, bad
    with pytest.raises(urllib.error.HTTPError) as e:
        api.get("/api/workspace?path=../.aos")
    assert e.value.code == 400
    # the files key can't use the API
    with pytest.raises(urllib.error.HTTPError) as e:
        urllib.request.urlopen(f"{base}/api/state?token={key}")
    assert e.value.code == 401


def test_dashboard_ids_are_unique():
    # Two elements with one id broke the Run button once (the Files panel and the
    # file picker were both "files"). The script looks elements up by id.
    import collections
    import re
    from agentic_os.daemon import UI_DIR
    html = (UI_DIR / "dashboard.html").read_text()
    static = html.split("<script>")[0]
    ids = collections.Counter(re.findall(r'\bid="([^"]+)"', static))
    assert [k for k, n in ids.items() if n > 1] == []


def test_shell_network_setting(agentd, tmp_path):
    d, api, _ = agentd
    assert api.get("/api/settings")["shell_network"] is False
    assert api.post("/api/settings", {"shell_network": True})["shell_network"] is True
    assert api.get("/api/state")["settings"]["shell_network"] is True
    with pytest.raises(urllib.error.HTTPError) as e:
        api.post("/api/settings", {"root": True})
    assert e.value.code == 400
    # It survives a restart, and the next goal's kernel gets it.
    again = Daemon(d.home, backend="api", kernel_factory=lambda *_: None)
    assert again.options["shell_network"] is True
    seen = {}
    import agentic_os.daemon as dm
    real = dm.Settings
    class Spy(real):
        def __init__(self, *a, **k):
            super().__init__(*a, **k)
            seen["s"] = self
    dm.Settings = Spy
    try:
        again.kernel_factory = None
        again.make_client = lambda: None
        g = again.submit("x")
        try:
            again._make_kernel(g)
        except Exception:
            pass
    finally:
        dm.Settings = real
    assert seen["s"].limits.shell_network is True


def test_linkedin_auto_publish_setting_api(agentd, tmp_path):
    d, api, _ = agentd
    assert api.get("/api/settings")["linkedin_auto_publish"] is False  # default off
    assert api.post("/api/settings", {"linkedin_auto_publish": True})["linkedin_auto_publish"] is True
    assert api.get("/api/state")["settings"]["linkedin_auto_publish"] is True
    # It persists: a new daemon on the same state dir loads it.
    assert Daemon(tmp_path, backend="api").options["linkedin_auto_publish"] is True
