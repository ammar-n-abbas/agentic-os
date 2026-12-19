"""Sign in to Claude from the dashboard.

`claude auth login` prints a link and then waits for a code to be pasted back. On
the bootable image there is no browser and no clipboard on the machine itself, so
agentd runs the command in a pseudo-terminal and passes both through its API: the
dashboard, opened from any other device, shows the link and takes the code.
"""

from __future__ import annotations

import os
import re
import select
import shutil
import signal
import subprocess
import threading
import time

URL = re.compile(r"https://\S+")
ANSI = re.compile(r"\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)|\x1b\[[0-9;?]*[A-Za-z]")


def claude_signed_in() -> bool:
    """Whether Claude Code (the subscription backend) has stored credentials."""
    return os.path.exists(os.path.join(os.path.expanduser("~"), ".claude", ".credentials.json"))


def claude_cli() -> str | None:
    found = shutil.which("claude")
    if found:
        return found
    try:
        import claude_agent_sdk
        bundled = os.path.join(os.path.dirname(claude_agent_sdk.__file__), "_bundled", "claude")
        return bundled if os.path.exists(bundled) else None
    except ImportError:
        return None


class ClaudeLogin:
    """One `claude auth login` at a time, driven through a pty."""

    def __init__(self, cli: str | None = None):
        self.cli = cli
        self._lock = threading.Lock()
        self._proc: subprocess.Popen | None = None
        self._fd: int | None = None
        self._out = ""
        self.state = "idle"  # idle | starting | waiting_code | checking | done | failed
        self.url: str | None = None
        self.error: str | None = None

    def status(self) -> dict:
        tail = ANSI.sub("", self._out)[-600:].strip()
        return {"state": self.state, "url": self.url, "error": self.error,
                "signed_in": claude_signed_in(), "output": tail}

    def start(self, wait: float = 15.0) -> dict:
        with self._lock:
            if self._proc and self._proc.poll() is None:
                return self.status()  # already in progress: show the same link
            cli = self.cli or claude_cli()
            if not cli:
                self.state, self.error = "failed", "the claude CLI isn't installed"
                return self.status()
            import pty
            master, slave = pty.openpty()
            # The full authorize URL, not the compact one: it works in any browser.
            env = dict(os.environ, BROWSER="/bin/false", TERM="dumb", NO_COLOR="1",
                       CLAUDE_CODE_FULL_SIGN_IN_LINK="1")
            env.pop("DISPLAY", None)
            env.pop("WAYLAND_DISPLAY", None)
            self._proc = subprocess.Popen([cli, "auth", "login"], stdin=slave, stdout=slave,
                                          stderr=slave, env=env, start_new_session=True,
                                          close_fds=True)
            os.close(slave)
            self._fd, self._out, self.url, self.error = master, "", None, None
            self.state = "starting"
            threading.Thread(target=self._read, daemon=True, name="claude-login").start()
        end = time.time() + wait
        while time.time() < end and self.state == "starting":
            time.sleep(0.1)
        return self.status()

    def _read(self) -> None:
        fd, proc = self._fd, self._proc
        while True:
            r, _, _ = select.select([fd], [], [], 0.5)
            if r:
                try:
                    chunk = os.read(fd, 4096)
                except OSError:
                    chunk = b""
                if not chunk:
                    break
                self._out += chunk.decode(errors="replace")
                if self.url is None:
                    m = URL.search(ANSI.sub("", self._out))
                    if m:
                        self.url = m.group(0)
                        self.state = "waiting_code"
            elif proc.poll() is not None:
                break
        proc.wait()
        os.close(fd)
        if claude_signed_in() and proc.returncode == 0:
            self.state = "done"
        else:
            self.state = "failed"
            self.error = self.error or (ANSI.sub("", self._out).strip().splitlines() or
                                        ["sign-in didn't finish"])[-1][:300]

    def submit_code(self, code: str, wait: float = 30.0) -> dict:
        code = code.strip()
        if not code or "\n" in code or "\r" in code:
            raise ValueError("paste the code shown after you approve")
        with self._lock:
            if not self._proc or self._proc.poll() is not None or self.state != "waiting_code":
                raise ValueError("no sign-in is waiting for a code; start one first")
            os.write(self._fd, code.encode() + b"\r")
            self.state = "checking"
        end = time.time() + wait
        while time.time() < end and self.state == "checking":
            time.sleep(0.2)
        if self.state == "checking":  # still running: it didn't take the code, try again
            self.state = "waiting_code"
            self.error = "that code wasn't accepted; check it and paste it again"
        return self.status()

    def cancel(self) -> None:
        with self._lock:
            if self._proc and self._proc.poll() is None:
                os.killpg(self._proc.pid, signal.SIGTERM)
