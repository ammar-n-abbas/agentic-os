"""agentd: Agentic OS as an always-on service.

Holds a persistent queue of goals and runs them up to max_parallel_goals at a time through the kernel.
Every goal gets its own run folder (.aos/runs/<id>/: audit log, result,
screenshots), while the workspace and long-term memory are shared, so later goals
build on earlier ones. A small HTTP API serves the console, the web dashboard and
the CLI.

The API needs a token on every request (header "Authorization: Bearer <token>" or
?token=). It is generated on first start and kept in .aos/token, readable only by
you. The daemon listens on 127.0.0.1 unless told otherwise (--host 0.0.0.0 on the
bootable image, so the dashboard can be opened from another device on the LAN).

The daemon has no terminal, so it can't ask for approval: shell commands always run
in the sandbox container, and host-desktop mode isn't available.

Conversations: agents can ask the user a question mid-run (the goal shows it until
someone answers through the API, or the wait times out), and a goal can be a
follow-up to an earlier one, in which case its agents get the thread so far.
Files uploaded through the API land in the workspace, under uploads/.

Files: the dashboard can browse the workspace (read-only) and open what agents made.
A file is served at /files/<files key>/<path>. The files key is derived from the
token but can only read the workspace, so a page the agents wrote never sees the real
token. Pages are served with a CSP sandbox, which gives them their own opaque
origin: their scripts run, but they can't read the dashboard's storage or call the
API as you.

Learning: after each goal, and when the user rates one, a reflection pass turns the
episode into lessons (learning.py) that later agents and the council use.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import mimetypes
import os
import queue
import re
import secrets
import threading
import time
import uuid
from dataclasses import asdict, dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, unquote, urlparse

from . import recovery
from .config import Settings
from .connectors import ConnectorError, LinkedIn, Secrets
from .learning import Lessons, episode_text, reflect
from .login import ClaudeLogin, claude_signed_in
from .titles import goal_title
from .schedules import ScheduleStore, due_slot
from .usage_limit import is_usage_limit, iso, resume_time

UI_DIR = Path(__file__).parent / "ui"
MAX_UPLOAD = 25 * 1024 * 1024
MAX_SERVE = 100 * 1024 * 1024
SKIP_DIRS = {".git", "node_modules", "__pycache__", ".venv", "venv", ".cache", ".mypy_cache"}
MAX_GOAL_FILES = 60
MAX_WALK = 5000
# Served as plain text so the browser shows them instead of downloading them.
TEXT_EXTS = {".md", ".txt", ".log", ".py", ".sh", ".csv", ".tsv", ".yaml", ".yml", ".toml",
             ".ini", ".cfg", ".ts", ".tsx", ".jsx", ".c", ".h", ".cpp", ".rs", ".go", ".java",
             ".rb", ".sql", ".diff", ".patch", ".jsonl", ".env.example"}
SANDBOX_CSP = ("sandbox allow-scripts allow-forms allow-modals allow-popups "
               "allow-downloads allow-pointer-lock")
THREAD_TURNS = 6  # earlier turns a follow-up's agents see
THREAD_ANSWER_CHARS = 3000
MAX_PARALLEL_RANGE = (1, 4)
APPROVAL_WAIT_RANGE = (0.5, 168.0)  # hours a question to the user waits
DEFAULT_APPROVAL_WAIT_HOURS = 24.0
DEFAULT_PARALLEL = 2
ACTIVE = {"queued", "running", "paused"}  # not finished yet
INSTALL_GRACE = 600  # seconds before an install that never restarted agentd is given up
TERMINAL = {"done", "failed", "halted", "cancelled", "budget_exceeded", "interrupted", "error"}
STOPPED = {"halted", "cancelled", "budget_exceeded", "interrupted", "error"}  # ended early
WHY_STOPPED = {"budget_exceeded": "its budget ran out", "cancelled": "it was cancelled",
               "interrupted": "agentd stopped while it ran", "halted": "it was halted",
               "error": "it hit an error"}


@dataclass
class Goal:
    id: str
    goal: str
    budget: float
    status: str = "queued"  # queued | running | <a TERMINAL status>
    created: float = field(default_factory=time.time)
    started: float | None = None
    finished: float | None = None
    spent_usd: float = 0.0
    answer: str | None = None
    verdict: str | None = None  # the council's decision on the final answer
    error: str | None = None
    follow_up: str | None = None  # the goal this one continues
    question: str | None = None  # an agent is waiting for the user's answer to this
    asked_by: str | None = None
    questions: list | None = None  # the same, structured: [{"question", "options"}]
    rating: int | None = None  # the user's thumbs: 1 up, -1 down
    feedback: str | None = None  # the user's comment on the result
    schedule: str | None = None  # id of the schedule that queued this goal, if any
    auto_published: str | None = None  # set once the goal's ONE auto-publish is used (saved)
    # Usage limit: status "paused" until resume_at (ISO UTC; None = retrying every 15 min).
    resume_at: str | None = None
    resume_ts: float | None = None
    pause_reason: str | None = None
    resumed: int = 0  # how many times a usage-limit pause was resumed
    prior_spent: float = 0.0  # spent before the last pause; the budget is for the whole goal
    resume_spent: float | None = None  # spent_usd when the last automatic resume began
    external_actions: list = field(default_factory=list)  # external tools its runs used
    resume_log: list = field(default_factory=list)  # usage-limit pauses/resumes, with reasons


class Conflict(ValueError):
    """The request clashes with the current state (HTTP 409)."""


def outside_actions(saved) -> list:
    """Saved tool names that really leave the machine. Loads the declarations first (a
    no-op when loaded), so the verdict does not depend on a Kernel having been built."""
    recovery.load_declarations()
    return [x for x in (saved or []) if recovery.is_external_action(x)]


class Daemon:
    def __init__(self, home: Path, *, backend: str = "subscription", budget: float = 2.0,
                 desktop: str | None = None, web: bool = True, make_client=None,
                 kernel_factory=None, answer_timeout: float | None = None,
                 learn: bool = True, reflect_backend=None, shell_network: bool = False,
                 self_upgrade: bool | None = None, selfup=None, clock=time.time):
        self.home = home.resolve()
        self.state = self.home / ".aos"
        self.state.mkdir(parents=True, exist_ok=True)
        self.workspace = self.home / "workspace"
        self.backend = backend
        self.default_budget = budget
        self.desktop = desktop if desktop in (None, "docker") else None
        self.web = web
        self.make_client = make_client
        self.kernel_factory = kernel_factory  # tests inject a fake
        # How long a question to the user waits. None = the setting approval_wait_hours
        # (read live); a number is an override for tests.
        self._answer_timeout_override = answer_timeout
        self._pending: dict[str, tuple[threading.Event, dict]] = {}  # goal id -> answer
        self._deadlines: dict[str, float] = {}  # goal id -> when its open question times out
        self.token = self._load_token()
        self.login = ClaudeLogin()
        self.linkedin = LinkedIn(Secrets(self.state / "connections.json"))
        self.lessons = Lessons(self.state / "lessons.json")
        self.schedules = ScheduleStore(self.state / "schedules.json")
        self.learn = learn
        self._reflect_backend = reflect_backend  # tests inject a fake
        self._reflections: queue.Queue = queue.Queue()
        self._lock = threading.RLock()
        self.clock = clock  # tests inject a fake clock
        self._wake = threading.Event()
        self._stop = threading.Event()
        self.running: dict[str, Any] = {}  # goal id -> its kernel (None while it starts)
        self._cancel_early: set[str] = set()
        self.installing = False  # an approved upgrade is being installed: start nothing
        self._installing_since = 0.0
        self.queue_paused_until: float | None = None  # a Claude usage limit, until then
        self.queue_pause_reason: str | None = None
        self._load_queue_state()
        self.goals: dict[str, Goal] = self._load_goals()
        # Settings the user changes from the dashboard; they apply from the next goal.
        self._settings_path = self.state / "settings.json"
        # Self-upgrade needs an installed Agentic OS that systemd restarts (the image).
        if self_upgrade is None:
            self_upgrade = bool(os.environ.get("INVOCATION_ID")) and "site-packages" in __file__
        self.options = {"shell_network": shell_network, "self_upgrade": self_upgrade,
                        "max_parallel_goals": DEFAULT_PARALLEL,
                        "auto_resume_after_usage_limit": True,
                        # Opt-in: scheduled goals' linkedin_post skips the Publish click.
                        "linkedin_auto_publish": False,
                        # How long any question that still goes to the user waits (hours).
                        "approval_wait_hours": DEFAULT_APPROVAL_WAIT_HOURS,
                        # A tested upgrade installs without asking (unless it touches safety-
                        # critical files or adds PyPI packages).
                        "auto_install_upgrades": True,
                        # ask_user answers itself: agents decide and list assumptions.
                        "agents_decide": True}
        self.selfup = selfup  # tests inject one
        if self.selfup is None and self_upgrade:
            from .selfupgrade import SelfUpgrade
            self.selfup = SelfUpgrade(self.state, self.workspace)
        if self._settings_path.exists():
            saved = json.loads(self._settings_path.read_text())
            for k, v in saved.items():
                if k in self.options:
                    try:
                        self.options[k] = self._clean_option(k, v)
                    except ValueError:
                        pass  # a bad saved value keeps the default

    @staticmethod
    def _clean_option(key: str, value):
        if key == "max_parallel_goals":
            lo, hi = MAX_PARALLEL_RANGE
            if isinstance(value, bool) or not isinstance(value, (int, float, str)):
                raise ValueError(f"max_parallel_goals must be a whole number from {lo} to {hi}")
            try:
                n = int(str(value).strip()) if not isinstance(value, float) else int(value)
                if isinstance(value, float) and value != n:
                    raise ValueError
            except ValueError:
                raise ValueError(
                    f"max_parallel_goals must be a whole number from {lo} to {hi}") from None
            if not lo <= n <= hi:
                raise ValueError(f"max_parallel_goals must be from {lo} to {hi}")
            return n
        if key == "approval_wait_hours":
            lo, hi = APPROVAL_WAIT_RANGE
            if isinstance(value, bool) or not isinstance(value, (int, float, str)):
                raise ValueError(f"approval_wait_hours must be a number from {lo} to {hi}")
            try:
                h = float(str(value).strip()) if isinstance(value, str) else float(value)
            except ValueError:
                raise ValueError(f"approval_wait_hours must be a number from {lo} to {hi}") from None
            if h != h:  # NaN
                raise ValueError(f"approval_wait_hours must be a number from {lo} to {hi}")
            return min(max(h, lo), hi)  # clamp: below lo -> lo, above hi -> hi
        return bool(value)

    @property
    def answer_timeout(self) -> float:
        """Seconds a question to the user waits (the setting approval_wait_hours)."""
        if self._answer_timeout_override is not None:
            return self._answer_timeout_override
        return float(self.options.get("approval_wait_hours",
                                      DEFAULT_APPROVAL_WAIT_HOURS)) * 3600

    def install_waiting_on(self) -> list | None:
        """None normally. When an approved upgrade is pending and the only thing holding
        the install back is running goals that wait for a user answer: one entry per
        such goal: {goal, question, timeout_at}."""
        if self.selfup is None or self.installing or self.selfup.pending() is None:
            return None
        with self._lock:
            if not self.all_running_waiting():
                return None
            return [{"goal": i, "question": (self.goals[i].question or "")[:200],
                     "timeout_at": iso(self._deadlines.get(i))}
                    for i in sorted(self.running)] or None

    def all_running_waiting(self) -> bool:
        """True when goals are running and every one only waits for a user answer."""
        with self._lock:
            return bool(self.running) and all(
                i in self.goals and self.goals[i].question for i in self.running)

    def auto_publish_allowed(self, g: Goal) -> bool:
        """True only for a goal queued by a schedule (incl. Run now) while the opt-in
        setting linkedin_auto_publish is on."""
        return (bool(g.schedule) and not g.auto_published
                and self.options.get("linkedin_auto_publish") is True)

    def mark_auto_published(self, g: Goal, what: str) -> None:
        """Record (in goals.json) that this goal used its one auto-publish: 'attempted'
        before the call, then the post URN. Survives resumes and daemon restarts."""
        with self._lock:
            g.auto_published = what
            self._save()
    @property
    def max_parallel(self) -> int:
        return int(self.options.get("max_parallel_goals", DEFAULT_PARALLEL))

    @property
    def current(self) -> tuple[str, Any] | None:  # the first running goal (older callers)
        with self._lock:
            return next(iter(self.running.items()), None)

    def set_options(self, changes: dict) -> dict:
        unknown = set(changes) - set(self.options)
        if unknown:
            raise ValueError(f"unknown settings: {', '.join(sorted(unknown))}")
        if changes.get("self_upgrade") and self.selfup is None:
            raise ValueError("self-upgrade needs the installed Agentic OS (the bootable "
                             "image), where systemd can restart it")
        clean = {k: self._clean_option(k, v) for k, v in changes.items()}
        with self._lock:
            self.options.update(clean)
            tmp = self._settings_path.with_suffix(".tmp")
            tmp.write_text(json.dumps(self.options))
            tmp.replace(self._settings_path)
        return dict(self.options)

    # -- persistence ------------------------------------------------------------

    def _load_token(self) -> str:
        path = self.state / "token"
        if not path.exists():
            path.write_text(secrets.token_urlsafe(24))
            path.chmod(0o600)
        return path.read_text().strip()

    def _load_queue_state(self) -> None:
        path = self.state / "queue.json"
        try:
            data = json.loads(path.read_text()) if path.exists() else {}
        except ValueError:
            data = {}
        self.queue_paused_until = data.get("paused_until")
        self.queue_pause_reason = data.get("reason")

    def _save_queue_state(self) -> None:
        path = self.state / "queue.json"
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps({"paused_until": self.queue_paused_until,
                                   "reason": self.queue_pause_reason}))
        tmp.replace(path)

    def _load_goals(self) -> dict[str, Goal]:
        path = self.state / "goals.json"
        if not path.exists():
            return {}
        goals = {g["id"]: Goal(**g) for g in json.loads(path.read_text())}
        for g in goals.values():  # whatever was running when we stopped didn't finish
            if g.status == "running":
                g.status, g.error = "interrupted", "the daemon stopped while this ran"
            g.question = g.asked_by = g.questions = None
        return goals

    def _save(self) -> None:
        path = self.state / "goals.json"
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps([asdict(g) for g in self.goals.values()], indent=1))
        tmp.replace(path)

    # -- queue ------------------------------------------------------------------

    def submit(self, goal: str, budget: float | None = None,
               follow_up: str | None = None, schedule: str | None = None) -> Goal:
        goal = goal.strip()
        if not goal:
            raise ValueError("empty goal")
        if follow_up is not None:
            prev = self.goals.get(follow_up)
            if prev is None:
                raise ValueError(f"no goal {follow_up}")
            if prev.status not in TERMINAL:
                raise ValueError(f"{follow_up} hasn't finished yet; reply when it has")
        g = Goal(id=uuid.uuid4().hex[:6], goal=goal,
                 budget=float(budget or self.default_budget), follow_up=follow_up,
                 schedule=schedule)
        with self._lock:
            self.goals[g.id] = g
            self._save()
        self._wake.set()
        return g

    def cancel(self, gid: str) -> Goal:
        with self._lock:
            g = self.goals[gid]
            if g.status in ("queued", "paused"):
                g.status, g.finished = "cancelled", time.time()
                g.resume_at = g.resume_ts = None
                self._save()
            elif g.status == "running" and gid in self.running:
                kernel = self.running[gid]
                if kernel is None:  # still starting: cancel it as soon as it exists
                    self._cancel_early.add(gid)
                else:
                    kernel.cancel()  # the worker records the final status
                if gid in self._pending:  # stop waiting for an answer
                    self._pending[gid][0].set()
        return g

    def continuation_of(self, gid: str) -> Goal | None:
        """A queued, running or paused goal that continues (follows up) goal gid."""
        with self._lock:
            return next((x for x in sorted(self.goals.values(), key=lambda x: x.created)
                         if x.follow_up == gid and x.status in ACTIVE), None)

    def view(self, g: Goal) -> dict:
        """A goal as the API shows it."""
        out = asdict(g)
        out["continuation_active"] = self.continuation_of(g.id) is not None
        out["title"] = goal_title(g, self.goals)
        return out

    # -- conversation -------------------------------------------------------------

    def thread(self, g: Goal) -> list[Goal]:
        """The earlier goals this one follows up on, oldest first."""
        out, seen, cur = [], {g.id}, g.follow_up
        while cur and cur in self.goals and cur not in seen and len(out) < THREAD_TURNS:
            seen.add(cur)
            out.append(self.goals[cur])
            cur = self.goals[cur].follow_up
        return out[::-1]

    def history(self, g: Goal) -> str:
        turns = []
        for t in self.thread(g):
            if t.status in STOPPED:  # no real answer: say what the run got done instead
                turns.append(f"User: {t.goal}\nAgentic OS: (the run stopped early because "
                             f"{WHY_STOPPED.get(t.status, t.status)})\n{self.progress(t.id)}")
                continue
            answer = (t.answer or f"(no answer: {t.status})").strip()
            if len(answer) > THREAD_ANSWER_CHARS:
                answer = answer[:THREAD_ANSWER_CHARS] + " [...]"
            turns.append(f"User: {t.goal}\nAgentic OS: {answer}")
        return "\n\n".join(turns)

    def progress(self, gid: str, limit: int = 7000) -> str:
        """What a run got done, from its process table and audit log: for continuing
        a run that stopped early."""
        result = self.run_dir(gid) / "last_run.json"
        procs = json.loads(result.read_text()).get("processes", []) if result.exists() else []
        events, _ = self.events(gid, 0, limit=10000)
        lines = ["Progress of that run:"]
        tasks = {e["pid"]: e.get("task", "") for e in events if e.get("event") == "spawn"}
        for p in procs or [{"pid": pid, "task": t} for pid, t in tasks.items()]:
            head = f"- {p['pid']} ({p.get('role', '?')}, {p.get('status', '?')})"
            if p.get("parent"):
                head += f", task from {p['parent']}: {' '.join(str(p.get('task', '')).split())[:300]}"
            lines.append(head)
            if p.get("files"):
                lines.append(f"  files written: {', '.join(p['files'])}")
            if p.get("report"):
                lines.append(f"  its last report: {' '.join(p['report'].split())[:900]}")
            v = p.get("verdict")
            if v and v.get("decision") != "approve":
                changes = "; ".join(v.get("required_changes") or [])
                lines.append(f"  council: {v['decision']}: {v.get('summary', '')[:300]}"
                             + (f" Required changes: {changes[:600]}" if changes else ""))
        if not procs:
            written = sorted({(e.get("args") or {}).get("path") for e in events
                              if e.get("event") == "syscall" and e.get("name") == "write_file"}
                             - {None})
            if written:
                lines.append(f"Files written: {', '.join(written)}")
        cmds = [(e.get("pid"), (e.get("args") or {}).get("command", "")) for e in events
                if e.get("event") == "syscall" and e.get("name") == "run_shell"]
        if cmds:
            lines.append("Last commands: " + " | ".join(
                f"{pid}: {' '.join(c.split())[:120]}" for pid, c in cmds[-6:]))
        text = "\n".join(lines)
        return text if len(text) <= limit else text[:limit] + " [...]"

    def continue_goal(self, gid: str, budget: float | None = None) -> Goal:
        """Pick up a run that stopped early, as a follow-up that knows its progress."""
        with self._lock:  # check and queue as one step: a double click can't pass twice
            g = self.goals[gid]
            if g.status not in STOPPED:
                raise ValueError("only a run that stopped early can be continued; reply instead")
            active = self.continuation_of(gid)
            if active is not None:
                raise Conflict("A continuation of this goal is already queued or running "
                               f"(goal {active.id}).")
            return self.submit(
                "Continue where the previous run stopped. Don't redo work that's already "
                "done: check the workspace and the progress above, finish what's left "
                "(including any changes the council asked for), then give the complete "
                "answer to the original request.", budget, follow_up=gid)

    def _asker(self, g: Goal):
        """ask(pid, question) for g's kernel: wait for the user's answer via the API."""
        def ask(pid: str, question: str, questions: list | None = None) -> str | None:
            event, box = threading.Event(), {}
            with self._lock:
                g.question, g.asked_by, g.questions = question, pid, questions
                self._pending[g.id] = (event, box)
                self._deadlines[g.id] = self.clock() + self.answer_timeout
                self._save()
            event.wait(self.answer_timeout)
            with self._lock:
                g.question = g.asked_by = g.questions = None
                self._pending.pop(g.id, None)
                self._deadlines.pop(g.id, None)
                self._save()
            return box.get("answer")
        return ask

    def answer(self, gid: str, text: str = "", answers: list | None = None) -> Goal:
        """Answer the waiting question: free text, or one answer per structured
        question (the option clicked or what the user typed)."""
        g = self.goals.get(gid)
        if answers and g is not None and g.questions:
            if len(g.questions) == 1:
                text = str(answers[0])
            else:
                text = "\n".join(f"{q['question']}\n→ {str(a).strip() or '(no answer)'}"
                                 for q, a in zip(g.questions, answers))
        text = text.strip()
        if not text:
            raise ValueError("empty answer")
        with self._lock:
            if gid not in self._pending:
                raise ValueError("no agent is waiting for an answer on this goal")
            event, box = self._pending[gid]
            box["answer"] = text
            event.set()
            return self.goals[gid]

    # -- learning -----------------------------------------------------------------

    def rate(self, gid: str, rating: int | None, comment: str = "") -> Goal:
        with self._lock:
            g = self.goals[gid]
            if g.status not in TERMINAL:
                raise ValueError("rate a goal once it has finished")
            if rating not in (1, -1, 0, None):
                raise ValueError("rating is 1 (good) or -1 (bad)")
            g.rating = rating or None
            g.feedback = comment.strip()[:2000] or None
            self._save()
        self._reflections.put((gid, "your feedback"))
        return g

    def _new_reflect_backend(self):
        if self._reflect_backend is not None:
            return self._reflect_backend
        from .audit import AuditLog
        audit = AuditLog(self.state / "learning.jsonl")
        if self.backend == "subscription":
            from .subscription import SubscriptionBackend
            return SubscriptionBackend(0.15, audit)
        if self.backend == "openai":
            from .openai_backend import OpenAIBackend, default_openai_client
            return OpenAIBackend(default_openai_client(), 0.15, audit)
        from .llm import ApiBackend
        return ApiBackend(self.make_client() if self.make_client else None, 0.15, audit)

    def reflect_on(self, gid: str, trigger: str) -> list[dict]:
        """One reflection pass over a goal; records what was learned in its run folder."""
        g = self.goals[gid]
        events, _ = self.events(gid, 0, limit=5000)
        followups = [asdict(x) for x in self.goals.values() if x.follow_up == gid]
        text = episode_text(asdict(g), [asdict(t) for t in self.thread(g)], events, followups)
        changes = reflect(self._new_reflect_backend(), self.lessons, text, gid)
        path = self.run_dir(gid) / "learned.json"
        log = json.loads(path.read_text()) if path.exists() else []
        log.append({"at": round(time.time()), "trigger": trigger, "changes": changes})
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(log, indent=1))
        return changes

    def reflector(self) -> None:
        """Background thread: reflect on goals, one at a time, without holding up the
        goal queue."""
        while not self._stop.is_set():
            try:
                gid, trigger = self._reflections.get(timeout=2)
            except queue.Empty:
                continue
            try:
                self.reflect_on(gid, trigger)
            except Exception as e:  # noqa: BLE001 - learning must never break agentd
                print(f"agentd: reflection on {gid} failed: {type(e).__name__}: {e}",
                      flush=True)

    def upload(self, name: str, data: bytes) -> str:
        """Save a file the user gave into the workspace; returns its workspace path."""
        base = re.sub(r"[^A-Za-z0-9._-]+", "_", Path(name).name).strip("._") or "file"
        folder = self.workspace / "uploads"
        folder.mkdir(parents=True, exist_ok=True)
        path, n = folder / base, 1
        while path.exists():
            stem, dot, ext = base.partition(".")
            path, n = folder / f"{stem}-{n}{dot}{ext}", n + 1
        path.write_bytes(data)
        return str(path.relative_to(self.workspace))

    def run_dir(self, gid: str) -> Path:
        return self.state / "runs" / gid

    def events(self, gid: str, after: int = 0, limit: int = 500) -> tuple[list[dict], int]:
        path = self.run_dir(gid) / "audit.jsonl"
        if not path.exists():
            return [], after
        lines = path.read_text().splitlines()
        new = lines[after:after + limit]
        return [json.loads(l) for l in new], after + len(new)

    # -- workspace files ------------------------------------------------------------

    @property
    def files_key(self) -> str:
        """A read-only key for /files/: derived from the token, but not the token."""
        return hmac.new(self.token.encode(), b"aos-files", hashlib.sha256).hexdigest()[:32]

    def workspace_path(self, rel: str) -> Path:
        """The workspace path for rel; ValueError if it would leave the workspace."""
        root = self.workspace.resolve()
        path = (root / rel.lstrip("/")).resolve()
        if path != root and root not in path.parents:
            raise ValueError("that path is outside the workspace")
        return path

    def list_dir(self, rel: str = "") -> dict:
        path = self.workspace_path(rel)
        if not path.is_dir():
            raise FileNotFoundError(rel)
        root = self.workspace.resolve()
        entries = []
        for child in path.iterdir():
            try:
                st = child.stat()
            except OSError:
                continue
            entries.append({"name": child.name, "path": str(child.relative_to(root)),
                            "dir": child.is_dir(), "size": st.st_size, "mtime": st.st_mtime})
        entries.sort(key=lambda e: (not e["dir"], e["name"].lower()))
        here = "" if path == root else str(path.relative_to(root))
        return {"path": here, "key": self.files_key, "entries": entries}

    def goal_files(self, g: Goal) -> list[dict]:
        """Workspace files made or changed while this goal (or its thread) ran."""
        windows = [(t.started, t.finished or time.time())
                   for t in [*self.thread(g), g] if t.started]
        root = self.workspace.resolve()
        if not windows or not root.is_dir():
            return []
        found, seen = [], 0
        for dirpath, dirnames, filenames in os.walk(root):
            dirnames[:] = [d for d in dirnames if d not in SKIP_DIRS]
            for name in filenames:
                seen += 1
                if seen > MAX_WALK:
                    break
                path = Path(dirpath) / name
                try:
                    st = path.stat()
                except OSError:
                    continue
                if any(a - 1 <= st.st_mtime <= b + 1 for a, b in windows):
                    found.append({"path": str(path.relative_to(root)), "size": st.st_size,
                                  "mtime": st.st_mtime})
        found.sort(key=lambda f: f["path"])
        return found[:MAX_GOAL_FILES]

    def detail(self, gid: str) -> dict:
        g = self.goals[gid]
        out = self.view(g)
        result = self.run_dir(gid) / "last_run.json"
        if result.exists():
            data = json.loads(result.read_text())
            out["processes"] = data.get("processes", [])
            out["council"] = data.get("verdict")
        out["thread"] = [{k: getattr(t, k) for k in ("id", "goal", "answer", "status")}
                         for t in self.thread(g)]
        learned = self.run_dir(gid) / "learned.json"
        out["learned"] = [c for entry in (json.loads(learned.read_text())
                                          if learned.exists() else [])
                          for c in entry["changes"]]
        out["files"] = self.goal_files(g)
        out["files_key"] = self.files_key
        return out

    # -- schedules ----------------------------------------------------------------

    def _schedule_busy(self, sid: str) -> bool:
        return any(g.schedule == sid and g.status in ACTIVE
                   for g in self.goals.values())

    def _fire(self, sid: str, now: float) -> Goal:
        s = self.schedules.items[sid]
        try:
            g = self.submit(s.goal, s.budget, schedule=sid)
        except Exception as e:  # noqa: BLE001 - recorded so the dashboard can show it
            s.last_error = f"{time.strftime('%Y-%m-%d %H:%M')}: {type(e).__name__}: {e}"[:300]
            self.schedules.save()
            print(f"agentd: schedule {sid} could not queue its goal: {s.last_error}", flush=True)
            raise
        s.last_run = now
        s.last_error = None
        self.schedules.save()
        return g

    def run_schedule_now(self, sid: str) -> Goal:
        """The 'Run now' button: queue the goal once, without touching the next slot."""
        with self.schedules.lock:
            if sid not in self.schedules.items:
                raise KeyError(sid)
            if self._schedule_busy(sid):
                raise ValueError("the previous run of this schedule hasn't finished")
            return self._fire(sid, time.time())

    def check_schedules(self, now: float | None = None) -> list[Goal]:
        """Queue every schedule that is due. Safe to call often and after a restart:
        the slot is marked handled (and saved) before its goal is queued."""
        now = time.time() if now is None else now
        queued = []
        with self.schedules.lock:
            for s in self.schedules.all():
                slot, runnable = due_slot(s, now)
                if slot is None:
                    continue
                if runnable and self._schedule_busy(s.id):
                    continue  # try again until the catch-up window ends
                s.last_slot = slot
                self.schedules.save()
                if runnable:
                    try:
                        queued.append(self._fire(s.id, now))
                    except Exception:  # noqa: BLE001 - already logged and saved in _fire
                        continue  # the slot stays handled: no retry storm, next slot runs
        return queued

    def scheduler(self, interval: float = 30) -> None:
        while not self._stop.is_set():
            try:
                self.check_schedules()
            except Exception as e:  # noqa: BLE001 - a bad schedule must not kill the loop
                print(f"agentd: scheduler error: {type(e).__name__}: {e}", flush=True)
            self._stop.wait(interval)

    # -- worker -------------------------------------------------------------------

    def _eligible(self, g: Goal) -> bool:
        """A follow-up (or Continue) waits until the goal it continues has finished."""
        prev = self.goals.get(g.follow_up) if g.follow_up else None
        return prev is None or prev.status not in ACTIVE

    def _next(self) -> Goal | None:
        """Claim the oldest queued goal that may start now, or None. Starts nothing
        while an upgrade installs or waits for the goals to finish, while the queue is
        paused by a usage limit, or when max_parallel_goals are already running."""
        with self._lock:
            now = self.clock()
            if self.installing and now - self._installing_since > INSTALL_GRACE:
                self.installing = False  # the restart never came: carry on
            if self.installing or len(self.running) >= self.max_parallel:
                return None
            if self.queue_paused_until is not None and now < self.queue_paused_until:
                return None
            if self.selfup is not None and self.selfup.pending() is not None \
                    and not self.all_running_waiting():
                # let the running goals drain, then install. A goal that only waits for
                # the user's answer (e.g. a LinkedIn Publish, up to approval_wait_hours)
                # doesn't hold the queue; it can't be restarted mid-question, so the
                # install itself still waits for it.
                return None
            # a due parked goal is released BEFORE newer queued goals can take the slot
            self._resume_due(lift_pause=False)
            queued = sorted((g for g in self.goals.values()
                             if g.status == "queued" and self._eligible(g)),
                            key=lambda x: (not x.resumed, x.created))
            # goals resumed after a usage limit go first (they already did work and must
            # not be starved by newer goals); the max_parallel check above still caps all
            if not queued:
                return None
            g = queued[0]
            g.status, g.started = "running", time.time()
            self.running[g.id] = None
            self._save()
            return g

    def _resume_due(self, lift_pause: bool = True) -> None:
        """After a usage limit: when the reset time has passed, queue the paused goals
        again (they keep their work) and lift the queue pause. _next() calls it too
        (lift_pause=False) so a due goal is queued before newer goals can take the slot."""
        with self._lock:
            now, changed = self.clock(), False
            parked = [g for g in self.goals.values() if g.status == "paused"]
            slots = recovery.free_slots(self.max_parallel, len(self.running), sum(
                1 for g in self.goals.values() if g.status == "queued" and g.resumed))
            for g in recovery.pick_due(parked, now, slots):  # staggered, not all at once
                g.status, g.resume_at, g.resume_ts = "queued", None, None
                g.resumed += 1
                g.resume_spent = g.spent_usd
                g.resume_log.append(recovery.log_entry(
                    iso(now), "resumed", f"automatic resume {g.resumed} of "
                    f"{recovery.MAX_AUTO_RESUMES} after the Claude usage limit; same budget"))
                changed = True
            if lift_pause and self.queue_paused_until is not None \
                    and now >= self.queue_paused_until:
                self.queue_paused_until = self.queue_pause_reason = None
                changed = True
                self._save_queue_state()
            if changed:
                self._save()

    def _pause(self, g: Goal, text: str, spent: float | None = None) -> bool:
        """Claude reported a usage limit: park this goal and the queue until the reset.
        False when the goal must not wait again (disabled / resume cap): it ends in an
        error that says how to re-run it."""
        ts, known = resume_time(text, self.clock(), g.resumed)
        reason = " ".join((text or "usage limit").split())[:240]
        with self._lock:
            if spent is not None:
                g.spent_usd = g.prior_spent + spent
            stalled = recovery.no_progress(g.spent_usd, g.resume_spent)
            g.resume_spent = None
            wait = max(0, round((ts - self.clock()) / 60))
            g.pause_reason = reason if known else (
                f"{reason} (reset time unknown: retrying in {wait} minutes)")
            note = ("no new progress since the last resume; " if stalled else "") + g.pause_reason
            recovery.load_declarations()  # no-op when loaded: no Kernel needed first
            outside = outside_actions(g.external_actions)
            stop = recovery.give_up_reason(
                g.resumed, bool(self.options.get("auto_resume_after_usage_limit", True)),
                outside)
            g.resume_log.append(recovery.log_entry(iso(self.clock()), "limit_hit", note))
            if stop:
                g.status, g.finished = "error", time.time()
                g.error = f"{stop} (Claude said: {reason})"
                g.resume_at = g.resume_ts = None
            else:
                g.status, g.finished = "paused", None
                g.resume_ts, g.resume_at = ts, iso(ts)
            g.prior_spent = g.spent_usd
            self.queue_paused_until = max(self.queue_paused_until or 0, ts)
            self.queue_pause_reason = g.pause_reason
            self._save_queue_state()
            return not stop

    def _make_kernel(self, g: Goal):
        if self.kernel_factory:
            return self.kernel_factory(self, g)
        from .kernel import Kernel
        settings = Settings(workspace=str(self.workspace))
        settings.limits.shell_network = self.options["shell_network"]
        settings.limits.max_cost_usd = max(g.budget - g.prior_spent, 0.01)
        settings.limits.shell_mode = "docker"  # nobody is at a terminal to approve
        client = self.make_client() if (self.backend == "api" and self.make_client) else None
        return Kernel(client, settings, state_dir=str(self.run_dir(g.id)),
                      approve=lambda _: False, backend=self.backend,
                      desktop=self.desktop, web=self.web,
                      memory_path=self.state / "memory.jsonl", ask=self._asker(g),
                      connectors=self.linkedin, lessons=self.lessons,
                      selfup=self._selfup_for_goal(), introspect=self.report,
                      others=lambda: self.other_goals(g.id),
                      agents_decide=lambda: self.options.get("agents_decide") is True,
                      auto_install=lambda: self.options.get("auto_install_upgrades") is True,
                      approval_wait_hours=lambda: self.answer_timeout / 3600,
                      auto_publish=lambda: self.auto_publish_allowed(g),
                      auto_publish_mark=lambda what: self.mark_auto_published(g, what))

    def report(self, days: int = 14, limit: int = 20) -> str:
        """Read-only self-report for the system_report syscall (see introspect.py)."""
        from .introspect import build_report
        with self._lock:
            goals = list(self.goals.values())
        return build_report(goals, self.run_dir, self.lessons.active(), days, limit)

    def _selfup_for_goal(self):
        if not (self.selfup and self.options.get("self_upgrade")):
            return None
        from .selfupgrade import seed_source
        seed_source(self.workspace)  # the editable copy agents improve
        return self.selfup

    def other_goals(self, gid: str) -> list[tuple[str, str]]:
        """(id, goal text) of the other goals running now, for each run's briefs."""
        with self._lock:
            return [(i, self.goals[i].goal) for i in self.running
                    if i != gid and i in self.goals]

    def _run_history(self, g: Goal) -> str:
        text = self.history(g)
        if g.resumed:  # picking up its own work after a usage-limit pause
            note = ("This goal was paused by Claude's usage limit and is resuming. Its "
                    "earlier work is in the workspace; don't redo it.\n" + self.progress(g.id))
            text = f"{text}\n\n{note}" if text else note
        return text

    def _run_one(self, g: Goal) -> None:
        paused = False
        kernel = None
        try:
            kernel = self._make_kernel(g)
            with self._lock:
                self.running[g.id] = kernel
                early = g.id in self._cancel_early
                self._cancel_early.discard(g.id)
            if early:
                kernel.cancel()
            try:
                result = kernel.run(g.goal, history=self._run_history(g))
            finally:  # remember external actions (posts, sends) even if the run raised
                g.external_actions = sorted(set(g.external_actions)
                                            | set(getattr(kernel, "external_calls", ())))
            if result["status"] == "paused":
                paused = self._pause(g, result.get("pause_reason") or result.get("answer") or "",
                                     result.get("spent_usd", 0.0))
            else:
                g.status = result["status"]
                g.answer = result["answer"]
                g.spent_usd = g.prior_spent + result["spent_usd"]
                g.verdict = (result.get("verdict") or {}).get("decision")
        except Exception as e:  # noqa: BLE001 - one bad goal must not kill the daemon
            if is_usage_limit(str(e)):
                paused = self._pause(g, str(e))
            else:
                g.status, g.error = "error", f"{type(e).__name__}: {e}"
        finally:
            with self._lock:
                if not paused:
                    g.finished = time.time()
                self.running.pop(g.id, None)
                self._cancel_early.discard(g.id)
                self._save()
            self._wake.set()
            if self.learn and g.status not in ("error", "paused"):
                self._reflections.put((g.id, "goal finished"))

    def dispatch(self) -> int:
        """Start every goal that may start now; install an approved upgrade when
        nothing is running. Returns how many goals were started."""
        self._resume_due()
        started = 0
        while (g := self._next()) is not None:
            threading.Thread(target=self._run_one, args=(g,), daemon=True,
                             name=f"agentd-goal-{g.id}").start()
            started += 1
        self._install_upgrade()
        return started

    def worker(self) -> None:
        while not self._stop.is_set():
            self._wake.clear()
            try:
                self.dispatch()
            except Exception as e:  # noqa: BLE001 - the dispatcher must keep going
                print(f"agentd: dispatch error: {type(e).__name__}: {e}", flush=True)
            self._wake.wait(timeout=2)

    def _install_upgrade(self) -> None:
        """Install an upgrade the user approved, but only when no goal is running. Once
        it begins nothing new starts (the restart would kill it): queued goals wait in
        the saved queue for the restarted agentd."""
        with self._lock:
            if (self.selfup is None or self.installing or self.running
                    or self.selfup.pending() is None):
                return
            self.installing, self._installing_since = True, self.clock()
        try:
            entry = self.selfup.install_pending()  # restarts agentd; queued goals survive it
        except Exception as e:  # noqa: BLE001
            print(f"agentd: install failed: {type(e).__name__}: {e}", flush=True)
            entry = None
        if entry is None or entry.get("status") == "failed":
            with self._lock:
                self.installing = False

    def schedule_views(self) -> dict:
        from .schedules import DEFAULT_BUDGET, MAX_BUDGET, MAX_SCHEDULES, local_timezone
        return {"default_timezone": local_timezone(), "default_budget": DEFAULT_BUDGET,
                "schedules": [self.schedules.view(s) for s in self.schedules.all()],
                "max_schedules": MAX_SCHEDULES, "max_budget": MAX_BUDGET,
                "busy": [s.id for s in self.schedules.all() if self._schedule_busy(s.id)]}

    def _upgrades_waiting(self) -> list[dict]:
        try:
            items = self.selfup.history() if self.selfup else []
            return [{"id": str(x.get("id", "")),
                     "summary": str(x.get("summary", "")).strip().split("\n")[0][:160],
                     "status": "awaiting_approval"}
                    for x in items if x.get("status") == "awaiting_approval"]
        except Exception:
            return []

    def summary(self) -> dict:
        pending = self.selfup.pending() if self.selfup else None
        with self._lock:
            goals = sorted(self.goals.values(), key=lambda g: g.created, reverse=True)
            running = sorted(self.running, key=lambda i: self.goals[i].started or 0)
            until = self.queue_paused_until
            paused = until is not None and until > self.clock()
            return {
                "backend": self.backend,
                "claude_signed_in": claude_signed_in(),
                "desktop": self.desktop,
                "web": self.web,
                "settings": dict(self.options),
                "max_parallel_goals": self.max_parallel,
                "running": running,
                "installing": self.installing,
                "upgrade_pending": pending is not None and not self.installing,
                "waiting_for": running if pending is not None else [],
                "install_waiting_on": self.install_waiting_on(),
                # read-only: upgrades kept for the user's Install click (id, short summary, status)
                "upgrades_waiting": self._upgrades_waiting(),
                "queue_paused_until": iso(until) if paused else None,
                "queue_pause_reason": self.queue_pause_reason if paused else None,
                "spent_usd": round(sum(g.spent_usd for g in goals), 4),
                "goals": [{**{k: getattr(g, k) for k in
                           ("id", "goal", "status", "spent_usd", "created", "started",
                            "finished", "verdict", "follow_up", "question", "schedule",
                            "resume_at", "pause_reason")},
                           "continuation_active": self.continuation_of(g.id) is not None,
                           "title": goal_title(g, self.goals)}
                          for g in goals],
            }

    # -- serve --------------------------------------------------------------------

    def serve(self, host: str = "127.0.0.1", port: int = 7878) -> ThreadingHTTPServer:
        daemon = self

        class Handler(BaseHTTPRequestHandler):
            server_version = "agentd"

            def log_message(self, *args):  # keep the service log quiet
                pass

            def _send(self, code: int, body: Any, ctype: str = "application/json"):
                data = body if isinstance(body, bytes) else json.dumps(body).encode()
                self.send_response(code)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(data)))
                self.send_header("Cache-Control", "no-store")
                self.send_header("X-Content-Type-Options", "nosniff")
                self.end_headers()
                self.wfile.write(data)

            def _json(self) -> dict:
                n = int(self.headers.get("Content-Length", 0))
                body = json.loads(self.rfile.read(n) or b"{}")
                if not isinstance(body, dict):
                    raise ValueError("expected a JSON object")
                return body

            def _authed(self, query: dict) -> bool:
                header = self.headers.get("Authorization", "")
                given = header.removeprefix("Bearer ").strip() or query.get("token", [""])[0]
                return secrets.compare_digest(given, daemon.token)

            def _route(self, method: str):
                url = urlparse(self.path)
                query = parse_qs(url.query)
                parts = [p for p in url.path.split("/") if p]
                if method == "GET" and parts in ([], ["dashboard"]):
                    # The page itself is public; it holds no data and asks for the token.
                    return self._send(200, (UI_DIR / "dashboard.html").read_bytes(),
                                      "text/html; charset=utf-8")
                if method == "GET" and len(parts) >= 2 and parts[0] == "files":
                    return self._serve_file(url.path, parts[1], [unquote(p) for p in parts[2:]])
                if not parts or parts[0] != "api":
                    return self._send(404, {"error": "not found"})
                if not self._authed(query):
                    return self._send(401, {"error": "missing or wrong token"})
                try:
                    if method == "GET" and parts == ["api", "state"]:
                        return self._send(200, daemon.summary())
                    if parts == ["api", "login"]:
                        # Sign in to Claude: start shows the link, then post the code.
                        if method == "GET":
                            return self._send(200, daemon.login.status())
                        return self._send(200, daemon.login.start())
                    if method == "POST" and parts == ["api", "login", "code"]:
                        code = str(self._json().get("code", ""))
                        return self._send(200, daemon.login.submit_code(code))
                    if method == "POST" and parts == ["api", "goals"]:
                        body = self._json()
                        g = daemon.submit(str(body.get("goal", "")), body.get("budget"),
                                          body.get("follow_up") or None)
                        return self._send(201, daemon.view(g))
                    if parts == ["api", "settings"]:
                        if method == "GET":
                            return self._send(200, dict(daemon.options))
                        return self._send(200, daemon.set_options(self._json()))
                    if parts == ["api", "schedules"]:
                        if method == "GET":
                            return self._send(200, daemon.schedule_views())
                        return self._send(201, daemon.schedules.view(
                            daemon.schedules.add(self._json())))
                    if len(parts) >= 3 and parts[:2] == ["api", "schedules"]:
                        sid = parts[2]
                        if sid not in daemon.schedules.items:
                            return self._send(404, {"error": "no such schedule"})
                        if method == "POST" and len(parts) == 3:
                            return self._send(200, daemon.schedules.view(
                                daemon.schedules.update(sid, self._json())))
                        if method == "POST" and parts[3:] == ["delete"]:
                            daemon.schedules.delete(sid)
                            return self._send(200, {"deleted": sid})
                        if method == "POST" and parts[3:] == ["run"]:
                            return self._send(201, daemon.view(daemon.run_schedule_now(sid)))
                    if parts == ["api", "self"] and method == "GET":
                        su = daemon.selfup
                        return self._send(200, {
                            "available": su is not None,
                            "enabled": bool(daemon.options.get("self_upgrade")),
                            "history": list(reversed(su.history()))[:20] if su else [],
                            "pending": su.pending() if su else None})
                    if (method == "GET" and len(parts) == 4 and parts[:2] == ["api", "self"]
                            and parts[3] == "diff"):
                        # The stored diff of one upgrade (bearer-token checked above).
                        entry = next((x for x in (daemon.selfup.history() if daemon.selfup
                                                  else []) if x.get("id") == parts[2]), None)
                        rel = (entry or {}).get("diff") or ""
                        path = (daemon.workspace / rel).resolve()
                        if (not entry or not rel or not path.is_file()
                                or daemon.workspace.resolve() not in path.parents):
                            return self._send(404, {"error": "no stored diff for that upgrade"})
                        return self._send(200, path.read_bytes(), "text/plain; charset=utf-8")
                    if (method == "POST" and len(parts) == 4 and parts[:2] == ["api", "self"]
                            and parts[3] in ("install", "dismiss")):
                        # The user's click on an upgrade nobody answered in time (the
                        # same bearer-token check as every other action above).
                        if daemon.selfup is None or not daemon.options.get("self_upgrade"):
                            raise ValueError("self-upgrade isn't available here")
                        from .selfupgrade import UpgradeError
                        try:
                            if parts[3] == "dismiss":
                                return self._send(200, daemon.selfup.dismiss(parts[2]))
                            with daemon._lock:
                                busy = daemon.installing
                                done = daemon.selfup.install_waiting(parts[2], busy=busy)
                            daemon._wake.set()
                            return self._send(200, {"status": "approved", "id": done.get("id")})
                        except UpgradeError as e:
                            raise ValueError(str(e)) from e
                    if parts == ["api", "self", "rollback"] and method == "POST":
                        if daemon.selfup is None:
                            raise ValueError("self-upgrade isn't available here")
                        if daemon.running or daemon.installing:
                            raise ValueError("wait until the running goals finish")
                        from .selfupgrade import UpgradeError
                        try:
                            return self._send(200, daemon.selfup.rollback())
                        except UpgradeError as e:
                            raise ValueError(str(e)) from e
                    if parts == ["api", "lessons"]:
                        if method == "GET":
                            order = {"active": 0, "candidate": 1, "retired": 2}
                            return self._send(200, sorted(
                                daemon.lessons.all(),
                                key=lambda x: (order.get(x["status"], 3), -x["updated"])))
                        body = self._json()
                        return self._send(201, daemon.lessons.add_by_user(
                            str(body.get("text", "")), list(body.get("applies_to") or []),
                            str(body.get("kind", "preference"))))
                    if method == "POST" and len(parts) == 3 and parts[1] == "lessons":
                        body = self._json()
                        try:
                            lesson = daemon.lessons.edit(parts[2], str(body.get("op", "")),
                                                         str(body.get("text", "")))
                        except KeyError:
                            return self._send(404, {"error": "no such lesson"})
                        return self._send(200, lesson or {"deleted": parts[2]})
                    if parts == ["api", "connections"] and method == "GET":
                        return self._send(200, {"linkedin": daemon.linkedin.status()})
                    if method == "POST" and parts[:3] == ["api", "connections", "linkedin"]:
                        body = self._json()
                        kind = str(body.get("kind", ""))
                        if kind not in LinkedIn.KINDS:
                            raise ValueError(f"kind must be one of {LinkedIn.KINDS}")
                        if parts[3:] == ["remove"]:
                            daemon.linkedin.disconnect(kind)
                            return self._send(200, {"linkedin": daemon.linkedin.status()})
                        try:
                            daemon.linkedin.connect(kind, str(body.get("token", "")))
                        except ConnectorError as e:
                            return self._send(400, {"error": str(e)})
                        return self._send(200, {"linkedin": daemon.linkedin.status()})
                    if method == "GET" and parts == ["api", "workspace"]:
                        try:
                            return self._send(200, daemon.list_dir(query.get("path", [""])[0]))
                        except FileNotFoundError:
                            return self._send(404, {"error": "no such folder"})
                    if method == "POST" and parts == ["api", "files"]:
                        n = int(self.headers.get("Content-Length", 0))
                        if n > MAX_UPLOAD:
                            return self._send(413, {"error": "file is over 25 MB"})
                        name = query.get("name", ["file"])[0]
                        return self._send(201, {"path": daemon.upload(name, self.rfile.read(n))})
                    if len(parts) >= 3 and parts[1] == "goals" and parts[2] in daemon.goals:
                        gid = parts[2]
                        if method == "GET" and len(parts) == 3:
                            return self._send(200, daemon.detail(gid))
                        if method == "GET" and parts[3:] == ["events"]:
                            after = int(query.get("after", ["0"])[0])
                            events, nxt = daemon.events(gid, after)
                            return self._send(200, {"events": events, "next": nxt})
                        if method == "POST" and parts[3:] == ["cancel"]:
                            return self._send(200, daemon.view(daemon.cancel(gid)))
                        if method == "POST" and parts[3:] == ["continue"]:
                            budget = self._json().get("budget")
                            return self._send(201, daemon.view(daemon.continue_goal(
                                gid, float(budget) if budget else None)))
                        if method == "POST" and parts[3:] == ["feedback"]:
                            body = self._json()
                            rating = body.get("rating")
                            return self._send(200, daemon.view(daemon.rate(
                                gid, int(rating) if rating is not None else None,
                                str(body.get("comment", "")))))
                        if method == "POST" and parts[3:] == ["answer"]:
                            body = self._json()
                            answers = body.get("answers")
                            return self._send(200, daemon.view(daemon.answer(
                                gid, str(body.get("text", "")),
                                answers if isinstance(answers, list) else None)))
                    return self._send(404, {"error": "not found"})
                except Conflict as e:
                    return self._send(409, {"error": str(e)})
                except (ValueError, json.JSONDecodeError) as e:
                    return self._send(400, {"error": str(e)})

            def _serve_file(self, raw: str, key: str, rel: list[str]):
                """A workspace file, for the browser; pages run sandboxed (see top)."""
                if not secrets.compare_digest(key, daemon.files_key):
                    return self._send(404, {"error": "not found"})
                try:
                    path = daemon.workspace_path("/".join(rel))
                except ValueError:
                    return self._send(404, {"error": "not found"})
                if path.is_dir():
                    if not raw.endswith("/"):  # so the page's relative links resolve
                        self.send_response(301)
                        self.send_header("Location", raw + "/")
                        self.send_header("Content-Length", "0")
                        self.end_headers()
                        return
                    path = path / "index.html"
                if not path.is_file():
                    return self._send(404, {"error": "not found"})
                if path.stat().st_size > MAX_SERVE:
                    return self._send(413, {"error": "file is over 100 MB"})
                ext = path.suffix.lower()
                if ext in TEXT_EXTS or path.name.lower() in ("readme", "makefile", "dockerfile"):
                    ctype = "text/plain; charset=utf-8"
                else:
                    ctype = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
                    if ctype.startswith("text/") or ctype in ("application/javascript",
                                                              "application/json"):
                        ctype += "; charset=utf-8"
                data = path.read_bytes()
                self.send_response(200)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(data)))
                self.send_header("Cache-Control", "no-store")
                self.send_header("X-Content-Type-Options", "nosniff")
                self.send_header("Content-Security-Policy", SANDBOX_CSP)
                self.send_header("Referrer-Policy", "no-referrer")
                self.end_headers()
                self.wfile.write(data)

            def do_GET(self):
                self._route("GET")

            def do_POST(self):
                self._route("POST")

        server = ThreadingHTTPServer((host, port), Handler)
        server.daemon_threads = True
        return server

    def run_forever(self, host: str, port: int) -> None:
        server = self.serve(host, port)
        threading.Thread(target=self.worker, daemon=True, name="agentd-worker").start()
        threading.Thread(target=self.reflector, daemon=True, name="agentd-reflect").start()
        threading.Thread(target=self.scheduler, daemon=True, name="agentd-schedules").start()
        print(f"agentd: listening on http://{host}:{port}/  backend={self.backend}  "
              f"workspace={self.workspace}", flush=True)
        try:
            server.serve_forever()
        finally:
            self._stop.set()
            with self._lock:
                kernels = list(self.running.values())
            for kernel in kernels:
                if kernel is not None:
                    kernel.cancel()
