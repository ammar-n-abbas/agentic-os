"""The agents' shell: persistent bash sessions in a locked-down container.

One container per run (aos-shell-*, from runtime_image/Dockerfile). Each agent
gets its own named sessions, which keep their working directory and variables
between commands. The workspace is mounted at /workspace. No network unless the
operator passes --shell-net, so code that agents run can't send files out.

The container runs as your uid, with a read-only root filesystem, every Linux capability
dropped, no-new-privileges, a seccomp denylist, and memory/CPU/process caps.
"""

from __future__ import annotations

import base64
import os
import queue
import subprocess
import threading
import time
import uuid
from pathlib import Path

PKG = Path(__file__).parent
RUNTIME_DIR = PKG / "runtime_image"
SECCOMP = PKG / "seccomp.json"
OUTPUT_LIMIT = 30_000
# Cap for failing / timed-out commands (head + tail + every error-like line are kept).
# The kernel sets this from Limits.shell_fail_chars.
FAIL_OUTPUT_LIMIT = 30_000


# Kill every child of the session's bash ($1), via /proc so it needs no procps.
KILL_CHILDREN = (
    'for d in /proc/[0-9]*; do '
    'pp=$(sed -n "s/^PPid:[[:space:]]*//p" "$d/status" 2>/dev/null); '
    '[ "$pp" = "$1" ] && kill -KILL "${d#/proc/}" 2>/dev/null; '
    'done; true'
)


class RuntimeError_(RuntimeError):
    """A runtime problem reported back to the agent."""


def clip(text: str, limit: int = OUTPUT_LIMIT) -> str:
    if len(text) <= limit:
        return text
    from .trim import trim_text  # keeps head, tail and error lines (not just the head)
    return trim_text(text, limit)


def ensure_image(image: str) -> None:
    if subprocess.run(["docker", "image", "inspect", image], capture_output=True).returncode == 0:
        return
    if image != "aos-runtime:latest":
        raise RuntimeError_(f"docker image {image} not found")
    built = subprocess.run(["docker", "build", "-q", "-t", image, str(RUNTIME_DIR)],
                           capture_output=True, text=True)
    if built.returncode != 0:
        raise RuntimeError_(f"building {image} failed:\n{built.stderr[-2000:]}")


class Container:
    def __init__(self, name: str, image: str, *, network: bool, workspace: Path | None,
                 memory: str = "2g", cpus: str = "2", pids: int = 512):
        self.name, self.image = name, image
        self.network, self.workspace = network, workspace
        self.memory, self.cpus, self.pids = memory, cpus, pids
        self.running = False

    def start(self) -> None:
        if self.running:
            return
        ensure_image(self.image)
        subprocess.run(["docker", "rm", "-f", self.name], capture_output=True)
        argv = ["docker", "run", "-d", "--rm", "--name", self.name]
        if not self.network:
            argv += ["--network", "none"]
        argv += [
            "--read-only", "--tmpfs", "/tmp:rw,exec,size=512m",
            "--cap-drop", "ALL", "--security-opt", "no-new-privileges",
            "--security-opt", f"seccomp={SECCOMP}",
            "--pids-limit", str(self.pids), "--memory", self.memory, "--cpus", self.cpus,
            "--shm-size", "512m",
            "--user", f"{os.getuid()}:{os.getgid()}", "-e", "HOME=/tmp",
        ]
        if self.workspace is not None:
            argv += ["-v", f"{self.workspace}:/workspace", "-w", "/workspace"]
        else:
            argv += ["-w", "/tmp"]
        argv += [self.image, "sleep", "infinity"]
        r = subprocess.run(argv, capture_output=True, text=True)
        if r.returncode != 0:
            raise RuntimeError_(f"starting {self.name} failed: {r.stderr.strip()}")
        self.running = True

    def popen(self, *argv: str) -> subprocess.Popen:
        self.start()
        return subprocess.Popen(["docker", "exec", "-i", self.name, *argv],
                                stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                stderr=subprocess.STDOUT, bufsize=0)

    def exec(self, *argv: str) -> subprocess.CompletedProcess:
        return subprocess.run(["docker", "exec", self.name, *argv], capture_output=True,
                              text=True)

    def stop(self) -> None:
        if self.running:
            subprocess.run(["docker", "rm", "-f", self.name], capture_output=True)
            self.running = False


class _LineReader:
    """Reads a pipe on a thread so the caller can wait with a deadline."""

    def __init__(self, stream):
        self.q: queue.Queue = queue.Queue()
        threading.Thread(target=self._pump, args=(stream,), daemon=True).start()

    def _pump(self, stream):
        for raw in iter(stream.readline, b""):
            self.q.put(raw.decode(errors="replace"))
        self.q.put(None)  # EOF

    def get(self, deadline: float) -> str | None:
        """A line, None at EOF; raises queue.Empty at the deadline."""
        return self.q.get(timeout=max(0.01, deadline - time.monotonic()))


class ShellSession:
    """A bash process in the shell container. State persists between commands."""

    def __init__(self, container: Container):
        self.container = container
        self.proc: subprocess.Popen | None = None
        self.bash_pid: str | None = None

    def _open(self) -> None:
        self.proc = self.container.popen("bash", "--noprofile", "--norc")
        self.reader = _LineReader(self.proc.stdout)
        code, out, _ = self._send("echo $$", 15)
        self.bash_pid = out.strip()

    def _send(self, command: str, timeout: float) -> tuple[int | None, str, bool]:
        assert self.proc and self.proc.stdin
        marker = f"__AOS_DONE_{uuid.uuid4().hex}__"
        b64 = base64.b64encode(command.encode()).decode()
        # eval: syntax errors come back as an exit code instead of hanging the shell;
        # stdin from /dev/null: commands can't swallow the marker line.
        self.proc.stdin.write(
            f'{{ eval "$(printf %s {b64} | base64 -d)"; }} < /dev/null 2>&1\n'
            f'echo "{marker} $?"\n'.encode())
        self.proc.stdin.flush()
        lines: list[str] = []
        deadline = time.monotonic() + timeout
        while True:
            try:
                line = self.reader.get(deadline)
            except queue.Empty:
                return None, "".join(lines), True
            if line is None:
                return None, "".join(lines) + "\n[the shell exited]", False
            if line.startswith(marker):
                return int(line.split()[-1]), "".join(lines), False
            lines.append(line)

    def run(self, command: str, timeout: float) -> str:
        note = ""
        if self.proc is None or self.proc.poll() is not None:
            if self.proc is not None:
                note = "[the previous session had ended; this is a fresh shell]\n"
            self._open()
        code, out, timed_out = self._send(command, timeout)
        if timed_out:
            # Kill what the command started; the shell itself (and its state) survives.
            self.container.exec("sh", "-c", KILL_CHILDREN, "kill-children",
                                self.bash_pid or "0")
            try:
                code2, rest, _ = self._send_tail(5)
                out += rest
            except queue.Empty:
                self.close()
                note += "[the shell was unresponsive and has been restarted]\n"
            return (f"{note}exit=timeout after {timeout:.0f}s: the running process was killed "
                    f"(later commands on the same line still ran)\n{clip(out, FAIL_OUTPUT_LIMIT)}")
        if code is None:
            self.close()
        # A failing command gets a bigger cap, and error-like lines are always kept.
        return f"{note}exit={code}\n{clip(out, OUTPUT_LIMIT if code == 0 else FAIL_OUTPUT_LIMIT)}"

    def _send_tail(self, timeout: float) -> tuple[int | None, str, bool]:
        """After a kill: read the rest of the output up to the pending marker."""
        lines = []
        deadline = time.monotonic() + timeout
        while True:
            line = self.reader.get(deadline)
            if line is None or line.startswith("__AOS_DONE_"):
                return None, "".join(lines), False
            lines.append(line)

    def close(self) -> None:
        if self.proc and self.proc.poll() is None:
            self.proc.kill()
        self.proc = None


class Runtime:
    """Owns the run's shell container and its sessions."""

    def __init__(self, workspace: Path, image: str, run_id: str, *, shell_network: bool,
                 memory: str = "2g", cpus: str = "2"):
        self.shell_box = Container(f"aos-shell-{run_id}", image, network=shell_network,
                                   workspace=workspace, memory=memory, cpus=cpus)
        self.sessions: dict[tuple[str, str], ShellSession] = {}
        self._lock = threading.Lock()

    def shell(self, pid: str, session: str, command: str, timeout: float) -> str:
        with self._lock:
            key = (pid, session or "main")
            if key not in self.sessions:
                self.sessions[key] = ShellSession(self.shell_box)
            sess = self.sessions[key]
        return sess.run(command, timeout)

    def shutdown(self) -> None:
        for s in self.sessions.values():
            s.close()
        self.shell_box.stop()
