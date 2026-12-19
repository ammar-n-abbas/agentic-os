"""Self-upgrade: Agentic OS changing its own code, with the user's approval.

The agents build features into Agentic OS the way they build anything else:

1. **Source.** `agentic-os/` in the workspace holds an editable copy of the installed
   Agentic OS (package, tests, pyproject). It is created on first use from the
   installed package and the project files that ship with it.
2. **Proposal.** When the work is done, the manager calls `propose_upgrade`. The
   kernel, not an agent, then:
   - snapshots the proposed package into agentd's state, outside the workspace, so
     what gets installed is exactly what was tested and reviewed. Only plain files
     of known types are taken: no symlinks, nothing huge;
   - diffs it against the installed package in Python, so nothing from the
     workspace runs on the host;
   - runs the test suite on the snapshot inside the sandbox container;
   - asks the user Install / Don't install, showing the summary, the changed files,
     the test result, the full diff (as a file they can open), and a warning when
     safety-critical files change (approvals, budgets, the sandbox, this upgrader).
3. **Install.** After the goal ends, so nothing is interrupted, agentd backs up the
   installed package, swaps the new one in (and installs any new dependencies), then
   hands the restart to a watchdog started through systemd. If the new agentd
   doesn't answer within 90 s, the watchdog puts the backup back and restarts again.
   The dashboard shows the history and can roll back the last upgrade.

Only for an installed Agentic OS run by systemd (the bootable image). This module's
`watch` entry point runs as root under systemd, so it uses only the standard library.
"""

from __future__ import annotations

import difflib
import hashlib
import json
import re
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
from pathlib import Path

SOURCE_DIR = "agentic-os"  # in the workspace
DIFF_DIR = "agentic-os-upgrades"  # in the workspace, for the user to read
PACKAGE = "agentic_os"
# Files whose changes the user is warned about, and why they matter.
PROTECTED = {
    "kernel.py": "approvals, budgets, permissions and what agents can do",
    "config.py": "capabilities and limits",
    "runtime.py": "the agents' sandbox",
    "connectors.py": "connected accounts and the approval before posting",
    "selfupgrade.py": "how upgrades are approved, installed and rolled back",
    "daemon.py": "the service, its API and its access token",
    "web.py": "the agents' web browser sandbox",
    "seccomp.json": "the sandbox's system-call filter",
}
SUFFIXES = {".py", ".json", ".html", ".css", ".js", ".md", ".txt", ".toml", ".svg", ".sh",
            ".yaml", ".yml", ".cfg", ".ini", ""}
MAX_FILES = 400
MAX_TOTAL = 30 * 2**20
SKIP = {"__pycache__", ".pytest_cache", ".git", ".mypy_cache", ".ruff_cache"}
TEST_TIMEOUT = 900
KEEP_BACKUPS = 5
WAIT_DAYS = 7  # an upgrade nobody answered stays installable this long
ASKING_STALE_S = 3 * 3600  # an 'asking' entry this old lost its question (agentd restarted)


class UpgradeError(Exception):
    pass


def package_dir() -> Path:
    return Path(__file__).resolve().parent


def shipped_project() -> Path:
    """Project files installed with the wheel (tests, pyproject, README)."""
    return Path(sys.prefix) / "share" / "agentic-os"


def _ignore(_dir, names):
    return [n for n in names if n in SKIP or n.endswith((".pyc", ".pyo"))]


_SEED_LOCK = threading.Lock()


def seed_source(workspace: Path) -> Path:
    """The editable source in the workspace, created from the installed copy if missing.

    Goals run in parallel and one of them may be editing this copy, so it is only ever
    created when it doesn't exist, never refreshed or overwritten. Seeding happens under
    a module lock and into a temporary folder that is moved into place, so a goal that
    starts at the same time never sees a half-made copy."""
    dst = workspace / SOURCE_DIR
    with _SEED_LOCK:
        if (dst / PACKAGE / "__init__.py").exists():
            return dst
        workspace.mkdir(parents=True, exist_ok=True)
        tmp = Path(tempfile.mkdtemp(prefix=".agentic-os-seed-", dir=workspace))
        try:
            shutil.copytree(package_dir(), tmp / PACKAGE, ignore=_ignore)
            shipped = shipped_project()
            if shipped.is_dir():
                shutil.copytree(shipped, tmp, ignore=_ignore, dirs_exist_ok=True)
            if not dst.exists():
                tmp.rename(dst)
                tmp = None
            else:  # the folder exists without a package: fill in what's missing only
                shutil.copytree(tmp, dst, dirs_exist_ok=True,
                                copy_function=lambda a, b: None if Path(b).exists()
                                else shutil.copy2(a, b))
        finally:
            if tmp is not None:
                shutil.rmtree(tmp, ignore_errors=True)
    return dst


def snapshot(src: Path, dst: Path) -> list[str]:
    """Copy the package at src into dst: plain files of known types only."""
    if not (src / "__init__.py").is_file():
        raise UpgradeError(f"{src} isn't the agentic_os package (no __init__.py)")
    files, total = [], 0
    for path in sorted(src.rglob("*")):
        rel = path.relative_to(src)
        if any(part in SKIP for part in rel.parts) or path.suffix in (".pyc", ".pyo"):
            continue
        if path.is_symlink():
            raise UpgradeError(f"{rel} is a symlink; upgrades take plain files only")
        if path.is_dir():
            continue
        if path.suffix not in SUFFIXES and path.name != "Dockerfile":
            raise UpgradeError(f"{rel}: files of type {path.suffix!r} aren't accepted")
        total += path.stat().st_size
        files.append(str(rel))
        if len(files) > MAX_FILES or total > MAX_TOTAL:
            raise UpgradeError("the package is too big for an upgrade")
        (dst / rel).parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(path, dst / rel)
    return files


def _files(root: Path) -> dict[str, Path]:
    return {str(p.relative_to(root)): p for p in root.rglob("*")
            if p.is_file() and not any(x in SKIP for x in p.relative_to(root).parts)
            and p.suffix not in (".pyc", ".pyo")}


def diff(old: Path, new: Path) -> tuple[str, list[dict]]:
    """(unified diff, one entry per changed file) between two package trees."""
    a, b = _files(old), _files(new)
    text, changes = [], []
    for rel in sorted(set(a) | set(b)):
        try:
            before = a[rel].read_text().splitlines(keepends=True) if rel in a else []
            after = b[rel].read_text().splitlines(keepends=True) if rel in b else []
        except UnicodeDecodeError:
            if rel in a and rel in b and a[rel].read_bytes() == b[rel].read_bytes():
                continue
            changes.append({"path": rel, "added": 0, "removed": 0, "status": "binary"})
            continue
        if before == after:
            continue
        lines = list(difflib.unified_diff(before, after, f"a/{rel}", f"b/{rel}"))
        text.extend(lines)
        changes.append({
            "path": rel,
            "added": sum(1 for x in lines if x.startswith("+") and not x.startswith("+++")),
            "removed": sum(1 for x in lines if x.startswith("-") and not x.startswith("---")),
            "status": "new" if rel not in a else "deleted" if rel not in b else "changed"})
    return "".join(text), changes


def dependencies(pyproject: Path) -> list[str]:
    if not pyproject.is_file():
        return []
    try:
        import tomllib
    except ModuleNotFoundError:  # Python 3.10
        return []
    return list(tomllib.loads(pyproject.read_text()).get("project", {}).get("dependencies", []))


def dep_name(spec: str) -> str:
    """PEP 503 name of a requirement: lowercase, runs of - _ . are one '-'; extras, version
    specifiers and markers are ignored. A spec with no readable name is kept whole."""
    m = re.match(r"\s*([A-Za-z0-9][A-Za-z0-9._-]*)", str(spec))
    return re.sub(r"[-_.]+", "-", (m.group(1) if m else str(spec)).lower())


_DEP_RE = re.compile(r"^\s*([A-Za-z0-9][A-Za-z0-9._-]*)\s*(?:\[([^\]]*)\])?\s*([^;@]*?)\s*(?:;(.*))?$")
_VERSION_RE = re.compile(r"^\(?[\s<>=!~.,*+\w()-]*\)?$")


def parse_dep(spec: str):
    """(name, extras, marker) of a plain requirement, or None when it is a direct URL
    reference or anything that can't be parsed for sure (the caller then asks the user)."""
    m = _DEP_RE.match(str(spec))
    if not m or "@" in str(spec).split(";")[0] or not _VERSION_RE.match(m.group(3) or ""):
        return None
    extras = frozenset(re.sub(r"[-_.]+", "-", e.strip().lower())
                       for e in (m.group(2) or "").split(",") if e.strip())
    return dep_name(m.group(1)), extras, " ".join((m.group(4) or "").split())


_OPVER = r"(?:[<>=!~]=?|===)\s*[A-Za-z0-9.*+!_-]+"
_SIMPLE_NEW_RE = re.compile(rf"^([A-Za-z0-9](?:[A-Za-z0-9._-]*[A-Za-z0-9])?)(\s*{_OPVER}(?:\s*,\s*{_OPVER})*)?$")


def simple_dep_name(spec: str):
    """PEP 503 name when `spec` is exactly the plain form name[<op><version>[,<op><version>]]
    (no extras, marker, URL, parentheses or spaces); None for anything else."""
    m = _SIMPLE_NEW_RE.match(str(spec))
    return re.sub(r"[-_.]+", "-", m.group(1).lower()) if m else None


def new_dependencies(old: list[str], new: list[str]) -> list[str]:
    """The requirements in `new` that need the user's approval: everything except a plain
    'name<version-spec>' line whose normalised name is an installed dependency that is
    itself plain (no extras, no marker). Any other form, or a line that can't be read for
    sure (extras, marker, URL, parentheses, odd spacing), counts as needing approval."""
    known = set()
    for d in old:
        r = parse_dep(d)
        if r and not r[1] and not r[2] and "@" not in str(d):
            known.add(r[0])
    return [d for d in new if simple_dep_name(d) not in known or simple_dep_name(d) is None]


def dependency_tables(pyproject: Path):
    """(optional-dependencies, dynamic) of a pyproject.toml; raises when unreadable."""
    import tomllib
    proj = tomllib.loads(pyproject.read_text()).get("project", {})
    return proj.get("optional-dependencies", {}), list(proj.get("dynamic", []))


def protected_changes(changes: list[dict]) -> list[str]:
    return [f"{c['path']} ({PROTECTED[c['path']]})" for c in changes if c["path"] in PROTECTED]


def test_command(test_dir: str, deps: list[str]) -> str:
    """Run the suite in the sandbox: dependencies go to /tmp (the root is read-only)."""
    quoted = " ".join("'" + d.replace("'", "") + "'" for d in deps if "claude-agent-sdk" not in d)
    return (f"cd {test_dir} && (pip install -q --target /tmp/aos-deps {quoted} "
            ">/tmp/aos-pip.log 2>&1 || (echo 'Could not install the dependencies "
            "(does the shell have internet access?):'; tail -3 /tmp/aos-pip.log)); "
            "PYTHONPATH=/tmp/aos-deps:. python -m pytest -q -p no:cacheprovider tests "
            "2>&1 | tail -25")


def tests_passed(output: str) -> bool:
    last = [ln for ln in output.strip().splitlines() if ln.strip()][-1:] or [""]
    return " passed" in last[0] and not any(w in last[0] for w in ("failed", "error"))


def tree_hash(root: Path) -> str:
    """sha256 over every file of a proposal snapshot (names and bytes), proposal.json aside."""
    h = hashlib.sha256()
    for path in sorted(root.rglob("*")):
        rel = path.relative_to(root)
        if str(rel) == "proposal.json" or any(x in SKIP for x in rel.parts):
            continue
        if path.is_symlink():  # a symlink (even to a folder) is never part of a tested snapshot
            h.update(str(rel).encode() + b"\0L" + os.readlink(path).encode())
        elif path.is_file():
            h.update(str(rel).encode() + b"\0" + hashlib.sha256(path.read_bytes()).digest())
    return h.hexdigest()


class SelfUpgrade:
    """agentd's side: proposals, the pending install, history, rollback."""

    def __init__(self, state: Path, workspace: Path, *, run=subprocess.run,
                 python: str = sys.executable, service: str = "agentd", port: int = 7878):
        self.dir = state / "self"
        self.dir.mkdir(parents=True, exist_ok=True)
        self.workspace = workspace
        self.run, self.python, self.service, self.port = run, python, service, port

    # -- history --------------------------------------------------------------

    def history(self) -> list[dict]:
        path = self.dir / "history.json"
        items = json.loads(path.read_text()) if path.exists() else []
        changed = False
        for item in items:  # results the watchdog left after a restart
            result = self.dir / f"result-{item['id']}.json"
            if result.exists():
                item.update(json.loads(result.read_text()))
                result.unlink()
                changed = True
        now = time.time()
        for item in items:
            if item["status"] == "asking" and now - item.get("asked", item.get("created", 0)) \
                    > ASKING_STALE_S:
                item.update(status="awaiting_approval",
                            note="nobody answered in time; you can still install it")
                changed = True
            if item["status"] == "awaiting_approval" and now > item.get("expires", 0):
                item.update(status="expired", note=f"not installed within {WAIT_DAYS} days")
                changed = True
        if changed:
            self._save(items)
        return items

    def _save(self, items: list[dict]) -> None:
        tmp = self.dir / "history.tmp"
        tmp.write_text(json.dumps(items, indent=1))
        tmp.replace(self.dir / "history.json")

    def _record(self, entry: dict) -> None:
        items = [x for x in self.history() if x["id"] != entry["id"]]
        self._save(items + [entry])

    # -- proposal (called by the kernel) ---------------------------------------

    def prepare(self, pid: str, summary: str) -> dict:
        """Snapshot and diff the proposed source; returns the proposal."""
        src = self.workspace / SOURCE_DIR
        if not (src / PACKAGE).is_dir():
            raise UpgradeError(f"there's no source at {SOURCE_DIR}/{PACKAGE} in the workspace")
        uid = time.strftime("%Y%m%d-%H%M%S")
        pdir = self.dir / "proposals" / uid
        if pdir.exists():
            shutil.rmtree(pdir)
        files = snapshot(src / PACKAGE, pdir / PACKAGE)
        if (src / "tests").is_dir():
            snapshot_tests(src / "tests", pdir / "tests")
        if (src / "pyproject.toml").is_file():
            shutil.copyfile(src / "pyproject.toml", pdir / "pyproject.toml")
        text, changes = diff(package_dir(), pdir / PACKAGE)
        if not changes:
            shutil.rmtree(pdir)
            raise UpgradeError("the source is the same as the installed Agentic OS: "
                               "nothing to install")
        try:
            old_deps = set(dependencies(shipped_project() / "pyproject.toml"))
        except Exception:  # unparseable installed pyproject.toml: unknown
            old_deps = set()
        for done in self.history():  # packages an earlier upgrade already installed
            if done.get("status") in ("installed", "restarting"):
                old_deps |= set(done.get("dependencies") or [])
        try:
            new_deps = dependencies(pdir / "pyproject.toml")
            snapshot_ok = (pdir / "pyproject.toml").is_file()
        except Exception:  # unparseable snapshot pyproject.toml
            new_deps, snapshot_ok = [], False
        added = new_dependencies(sorted(old_deps), new_deps) if old_deps else []
        # can't tell what is new when either list is unknown: auto-install must ask
        unchecked = (bool(new_deps) and not old_deps) or not snapshot_ok or not old_deps
        try:  # optional-dependencies changes and dynamic dependencies also ask
            old_opt, _ = dependency_tables(shipped_project() / "pyproject.toml")
            new_opt, new_dyn = dependency_tables(pdir / "pyproject.toml")
            if old_opt != new_opt or "dependencies" in new_dyn or "optional-dependencies" in new_dyn:
                unchecked = True
        except Exception:  # noqa: BLE001 - unreadable: unknown, so ask
            unchecked = True
        diff_rel = f"{DIFF_DIR}/{uid}.diff"
        (self.workspace / DIFF_DIR).mkdir(parents=True, exist_ok=True)
        (self.workspace / diff_rel).write_text(text)
        proposal = {"id": uid, "by": pid, "summary": summary.strip(), "files": len(files),
                    "changes": changes, "protected": protected_changes(changes),
                    "new_dependencies": added, "dependencies": new_deps,
                    "dependencies_unchecked": unchecked,
                    "diff": diff_rel, "dir": str(pdir), "created": time.time(),
                    "status": "proposed"}
        (pdir / "proposal.json").write_text(json.dumps(proposal, indent=1))
        return proposal

    def test_dir(self, proposal: dict) -> Path:
        """A copy of the snapshot in the workspace, for the sandbox to test."""
        dst = self.workspace / f".selftest-{proposal['id']}"
        if dst.exists():
            shutil.rmtree(dst)
        shutil.copytree(proposal["dir"], dst, ignore=_ignore)
        return dst

    def approve(self, proposal: dict, tests: str, *, auto: bool = False) -> None:
        proposal = {**proposal, "status": "approved", "tests": tests[-2000:],
                    "approved": time.time()}
        if auto:  # approved by the setting auto_install_upgrades, not by a click
            proposal["auto"] = True
            proposal["note"] = "approved automatically (setting: install tested upgrades without asking)"
        (self.dir / "pending.json").write_text(json.dumps(proposal))
        self._record(proposal)

    def decline(self, proposal: dict, why: str) -> None:
        self._record({**proposal, "status": "declined", "note": why})

    # -- proposals that outlive their question ------------------------------------

    def ask_started(self, proposal: dict, tests: str) -> dict:
        """The tests passed and the user is being asked. The snapshot's hash is stored so
        a later Install can tell the files weren't touched since they were tested."""
        entry = {**proposal, "status": "asking", "tests": tests[-2000:], "tests_passed": True,
                 "sha256": tree_hash(Path(proposal["dir"])), "asked": time.time(),
                 "expires": time.time() + WAIT_DAYS * 86400}
        for old in self.history():  # a newer proposal replaces the ones still waiting
            if old["id"] != entry["id"] and old["status"] in ("awaiting_approval", "asking") \
                    and old["id"] < entry["id"]:
                self._record({**old, "status": "superseded",
                              "note": f"replaced by the newer proposal {entry['id']}"})
        self._record(entry)
        return entry

    def ask_timed_out(self, proposal: dict) -> None:
        """Nobody answered: keep the proposal so the user can still install it."""
        entry = next((x for x in self.history() if x["id"] == proposal["id"]), None)
        if entry is not None and entry["status"] == "asking":
            self._record({**entry, "status": "awaiting_approval",
                          "note": "nobody answered in time; you can still install it from "
                                  "Settings > Self-upgrade"})

    def install_waiting(self, uid: str, *, busy: bool = False) -> dict:
        """The user clicked Install on a proposal nobody answered in time. Same checks as a
        fresh approval, plus: the snapshot must be byte-for-byte what was tested."""
        if busy or self.pending() is not None:
            raise UpgradeError("another upgrade is already waiting to install or installing")
        items = self.history()
        entry = next((x for x in items if x["id"] == uid), None)
        if entry is None:
            raise UpgradeError("no such upgrade")
        if entry["status"] != "awaiting_approval":
            raise UpgradeError(f"this upgrade can't be installed any more ({entry['status']})")
        if not entry.get("tests_passed") or not entry.get("sha256"):
            raise UpgradeError("this upgrade has no passing test result")
        if any(x["id"] > uid and x["status"] not in ("declined", "failed", "expired")
               for x in items):
            self._record({**entry, "status": "superseded", "note": "a newer upgrade exists"})
            raise UpgradeError("a newer upgrade replaced this one")
        pdir = Path(entry["dir"])
        if not pdir.is_dir() or tree_hash(pdir) != entry["sha256"]:
            self._record({**entry, "status": "declined",
                          "note": "the snapshot changed since it was tested"})
            raise UpgradeError("the saved snapshot changed since it was tested; "
                               "not installing it")
        self.approve(entry, entry.get("tests", ""))
        return self.pending() or {}

    def dismiss(self, uid: str) -> dict:
        entry = next((x for x in self.history() if x["id"] == uid), None)
        if entry is None or entry["status"] != "awaiting_approval":
            raise UpgradeError("there's no waiting upgrade with that id")
        self.decline(entry, "dismissed by the user")
        return {"id": uid, "status": "declined"}

    # -- install (called by agentd when no goal is running) ---------------------

    def pending(self) -> dict | None:
        path = self.dir / "pending.json"
        return json.loads(path.read_text()) if path.exists() else None

    def install_pending(self) -> dict | None:
        proposal = self.pending()
        if proposal is None:
            return None
        (self.dir / "pending.json").unlink()
        try:
            backup = self._backup()
            target = package_dir()
            self._sudo("cp", "-r", str(Path(proposal["dir"]) / PACKAGE), f"{target}.new")
            if proposal.get("new_dependencies"):  # same for manual and automatic approval
                self._sudo(str(Path(self.python).parent / "pip"), "install", "-q",
                           *proposal["new_dependencies"])
            self._sudo("mv", str(target), f"{target}.old")
            self._sudo("mv", f"{target}.new", str(target))
            self._sudo("rm", "-rf", f"{target}.old")
        except Exception as e:  # noqa: BLE001 - report it; the old code is still in place
            self.run(["sudo", "rm", "-rf", f"{package_dir()}.new"], capture_output=True)
            entry = {**proposal, "status": "failed", "note": f"install failed: {e}"}
            self._record(entry)
            return entry
        entry = {**proposal, "status": "restarting", "backup": str(backup),
                 "installed": time.time()}
        self._record(entry)
        self._watch(entry["id"], backup, rollback_on_failure=True)
        return entry

    def rollback(self) -> dict:
        """Put back the version before the last installed upgrade."""
        done = [x for x in self.history() if x["status"] in ("installed", "restarting")
                and x.get("backup") and Path(x["backup"]).is_dir()]
        if not done:
            raise UpgradeError("there's no installed upgrade to roll back")
        last = done[-1]
        entry = {**last, "status": "rolling_back"}
        self._record(entry)
        self._watch(last["id"], Path(last["backup"]), rollback_on_failure=False,
                    restore_first=True)
        return entry

    def _backup(self) -> Path:
        backups = self.dir / "backups"
        dst = backups / time.strftime("%Y%m%d-%H%M%S") / PACKAGE
        shutil.copytree(package_dir(), dst, ignore=_ignore)
        old = sorted(p for p in backups.iterdir() if p.is_dir())
        for p in old[:-KEEP_BACKUPS]:
            shutil.rmtree(p, ignore_errors=True)
        return dst

    def _sudo(self, *argv: str) -> None:
        r = self.run(["sudo", "-n", *argv], capture_output=True, text=True)
        if r.returncode != 0:
            raise UpgradeError(f"{' '.join(argv[:2])}: {(r.stderr or r.stdout).strip()[:300]}")

    def _watch(self, uid: str, backup: Path, *, rollback_on_failure: bool,
               restore_first: bool = False) -> None:
        # A copy of this file runs the restart, so it outlives agentd and doesn't
        # depend on the code being swapped.
        script = self.dir / "watchdog.py"
        shutil.copyfile(__file__, script)
        argv = ["sudo", "-n", "systemd-run", f"--unit=aos-upgrade-{uid}-{int(time.time())}",
                "--collect", self.python, str(script), "watch",
                "--backup", str(backup), "--target", str(package_dir()),
                "--result", str(self.dir / f"result-{uid}.json"),
                "--owner", f"{os.getuid()}:{os.getgid()}",
                "--service", self.service, "--port", str(self.port)]
        if rollback_on_failure:
            argv.append("--rollback")
        if restore_first:
            argv.append("--restore-first")
        r = self.run(argv, capture_output=True, text=True)
        if r.returncode != 0:
            raise UpgradeError(f"couldn't start the restart: {(r.stderr or r.stdout).strip()[:300]}")


def snapshot_tests(src: Path, dst: Path) -> None:
    for path in sorted(src.glob("*.py")):
        if path.is_file() and not path.is_symlink():
            dst.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(path, dst / path.name)


# -- the watchdog: runs as root under systemd, standard library only ----------------

def _healthy(port: int, wait: float) -> bool:
    end, ok_since = time.time() + wait, None
    while time.time() < end:
        try:
            urllib.request.urlopen(f"http://127.0.0.1:{port}/", timeout=3).read(1)
            ok_since = ok_since or time.time()
            if time.time() - ok_since >= 10:  # stays up, not just a first breath
                return True
        except Exception:  # noqa: BLE001
            ok_since = None
        time.sleep(1)
    return False


def _swap_in(src: Path, target: Path) -> None:
    tmp, old = Path(f"{target}.restore"), Path(f"{target}.old")
    for p in (tmp, old):
        shutil.rmtree(p, ignore_errors=True)
    shutil.copytree(src, tmp)
    target.rename(old)
    tmp.rename(target)
    shutil.rmtree(old, ignore_errors=True)


def watch(args: list[str], *, restart=None, healthy=_healthy, logs=None) -> dict:
    opts = {a.lstrip("-"): v for a, v in zip(args[::1], args[1:] + [""])
            if a.startswith("--")}
    flags = set(a.lstrip("-") for a in args if a in ("--rollback", "--restore-first"))
    service, port = opts.get("service", "agentd"), int(opts.get("port", "7878"))
    backup, target = Path(opts["backup"]), Path(opts["target"])
    restart = restart or (lambda: subprocess.run(["systemctl", "restart", service]))
    logs = logs or (lambda: subprocess.run(
        ["journalctl", "-u", service, "-n", "25", "--no-pager"],
        capture_output=True, text=True).stdout)
    time.sleep(1)  # let agentd finish answering whoever triggered this
    if "restore-first" in flags:
        _swap_in(backup, target)
        restart()
        status = "rolled_back" if healthy(port, 90) else "rollback_failed"
        result = {"status": status, "note": "rolled back by the user"}
    else:
        restart()
        if healthy(port, 90):
            result = {"status": "installed", "note": "the new version is running"}
        elif "rollback" in flags:
            why = logs()
            _swap_in(backup, target)
            restart()
            ok = healthy(port, 90)
            result = {"status": "rolled_back" if ok else "rollback_failed",
                      "note": "the new version didn't start, so the previous one was put "
                              "back", "log": why[-3000:]}
        else:
            result = {"status": "failed", "note": "the new version didn't start"}
    out = Path(opts["result"])
    out.write_text(json.dumps({**result, "finished": time.time()}))
    if opts.get("owner"):
        uid, gid = (int(x) for x in opts["owner"].split(":"))
        os.chown(out, uid, gid)
    return result


if __name__ == "__main__" and sys.argv[1:2] == ["watch"]:
    watch(sys.argv[2:])
