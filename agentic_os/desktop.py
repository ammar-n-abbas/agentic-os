"""Desktop control: screenshots, mouse and keyboard, via xdotool and ImageMagick.

Two modes:
  docker  A full Linux desktop (XFCE, Firefox, terminal) in a container: the
          default, and what Anthropic recommends for computer use. Watch it live
          at http://localhost:6080. The workspace is mounted at ~/workspace.
  host    YOUR real X11 desktop. Agents act as you, with your logged-in apps.
          Opt-in only. Failsafe: move the mouse to the top-left corner of the
          screen and every desktop action stops, along with the run.

Screenshots are scaled to fit Claude's image limits, and the coordinates Claude
sends back are scaled to the real screen, so Claude always works in the pixel
space of the screenshot it saw.
"""

from __future__ import annotations

import math
import os
import shutil
import subprocess
import threading
import time
from pathlib import Path

from .llm import RunHalted

IMAGE = "aos-desktop:latest"
CONTAINER = "aos-desktop"
# The desktop is one shared display (one container, one port): goals running in
# parallel take turns (see Kernel._hold_goal_desktop).
DESKTOP_GOAL_LOCK = threading.Lock()
IMAGE_DIR = Path(__file__).parent / "desktop_image"
# Fit every Claude model's image limits (standard tier), so nothing is resized.
MAX_EDGE, MAX_TOKENS = 1568, 1568
FAILSAFE_PX = 3


class DesktopError(RuntimeError):
    """A desktop action failed; reported back to the agent."""


class DesktopHalted(RunHalted):
    """The operator triggered the failsafe; stops the whole run."""


def resized_size(width: int, height: int, max_edge: int = MAX_EDGE,
                 max_tokens: int = MAX_TOKENS) -> tuple[int, int]:
    """The largest aspect-preserving size within Claude's image limits."""
    def fits(w, h):
        return (math.ceil(w / 28) * 28 <= max_edge and math.ceil(h / 28) * 28 <= max_edge
                and math.ceil(w / 28) * math.ceil(h / 28) <= max_tokens)
    if fits(width, height):
        return width, height
    if height > width:
        h, w = resized_size(height, width, max_edge, max_tokens)
        return w, h
    aspect = width / height
    lo, hi = 1, width
    while lo + 1 < hi:
        mid = (lo + hi) // 2
        if fits(mid, max(round(mid / aspect), 1)):
            lo = mid
        else:
            hi = mid
    return lo, max(round(lo / aspect), 1)


class Desktop:
    def __init__(self, mode: str, workspace: Path, width: int = 1280, height: int = 800,
                 port: int = 6080, settle_s: float = 0.7):
        if mode not in ("docker", "host"):
            raise ValueError(f"unknown desktop mode: {mode}")
        self.mode = mode
        self.workspace = workspace
        self.width, self.height = width, height
        self.port = port
        self.settle_s = settle_s
        self._screen: tuple[int, int] | None = None

    @property
    def url(self) -> str:
        if self.mode == "host":
            return "(your own screen)"
        return f"http://localhost:{self.port}/vnc.html?autoconnect=1&resize=scale"

    # -- lifecycle ------------------------------------------------------------

    def start(self) -> None:
        if self.mode == "host":
            missing = [t for t in ("xdotool", "import") if not shutil.which(t)]
            if missing:
                raise DesktopError(f"host mode needs {', '.join(missing)}: "
                                   "sudo apt install xdotool imagemagick")
            if not os.environ.get("DISPLAY"):
                raise DesktopError("host mode needs an X11 session (DISPLAY is not set)")
            return
        if self._running():
            mounts = subprocess.run(
                ["docker", "inspect", "-f", "{{range .Mounts}}{{.Source}} {{end}}", CONTAINER],
                capture_output=True, text=True).stdout.split()
            if str(self.workspace) in mounts:
                return  # already up, on this workspace
            # Running for another workspace: restart it so this run's files are mounted.
        if subprocess.run(["docker", "image", "inspect", IMAGE],
                          capture_output=True).returncode != 0:
            built = subprocess.run(["docker", "build", "-q", "-t", IMAGE, str(IMAGE_DIR)],
                                   capture_output=True, text=True)
            if built.returncode != 0:
                raise DesktopError(f"building {IMAGE} failed:\n{built.stderr[-2000:]}")
        subprocess.run(["docker", "rm", "-f", CONTAINER], capture_output=True)
        run = subprocess.run([
            "docker", "run", "-d", "--rm", "--name", CONTAINER,
            "-p", f"127.0.0.1:{self.port}:6080",  # viewer reachable from this machine only
            "--shm-size", "1g",
            "--cap-drop", "ALL", "--security-opt", "no-new-privileges",
            "--security-opt", f"seccomp={Path(__file__).parent / 'seccomp.json'}",
            "-e", f"SCREEN_WIDTH={self.width}", "-e", f"SCREEN_HEIGHT={self.height}",
            "-v", f"{self.workspace}:/home/agent/workspace",
            IMAGE,
        ], capture_output=True, text=True)
        if run.returncode != 0:
            raise DesktopError(f"starting the desktop failed: {run.stderr.strip()}")
        for _ in range(100):
            if self._exec(["xdotool", "getdisplaygeometry"], check=False)[0] == 0:
                time.sleep(2.0)  # let XFCE finish drawing the panel
                return
            time.sleep(0.2)
        raise DesktopError("the desktop container started but its display never came up")

    def stop(self) -> None:
        if self.mode == "docker":
            subprocess.run(["docker", "stop", CONTAINER], capture_output=True)

    def _running(self) -> bool:
        r = subprocess.run(["docker", "inspect", "-f", "{{.State.Running}}", CONTAINER],
                           capture_output=True, text=True)
        return r.stdout.strip() == "true"

    # -- low level ------------------------------------------------------------

    def _exec(self, argv: list[str], check: bool = True) -> tuple[int, bytes, str]:
        tool = argv[0]
        if self.mode == "docker":
            argv = ["docker", "exec", CONTAINER, *argv]
        r = subprocess.run(argv, capture_output=True, timeout=30)
        err = r.stderr.decode(errors="replace").strip()
        if check and r.returncode != 0:
            raise DesktopError(f"{tool} failed: {err}")
        return r.returncode, r.stdout, err

    def _xdotool(self, *args: str) -> None:
        self._exec(["xdotool", *args])

    def screen_size(self) -> tuple[int, int]:
        if self._screen is None:
            _, out, _ = self._exec(["xdotool", "getdisplaygeometry"])
            w, h = out.decode().split()
            self._screen = (int(w), int(h))
        return self._screen

    def shot_size(self) -> tuple[int, int]:
        return resized_size(*self.screen_size())

    def to_screen(self, x: int, y: int) -> tuple[int, int]:
        """Screenshot pixel -> real screen pixel."""
        (sw, sh), (iw, ih) = self.screen_size(), self.shot_size()
        x = min(max(int(x), 0), iw - 1)
        y = min(max(int(y), 0), ih - 1)
        return round(x * sw / iw), round(y * sh / ih)

    def check_failsafe(self) -> None:
        if self.mode != "host":
            return
        _, out, _ = self._exec(["xdotool", "getmouselocation", "--shell"])
        pos = dict(line.split("=", 1) for line in out.decode().split() if "=" in line)
        if int(pos.get("X", 99)) <= FAILSAFE_PX and int(pos.get("Y", 99)) <= FAILSAFE_PX:
            raise DesktopHalted("failsafe: the mouse is in the top-left corner; "
                                "the operator stopped desktop control")

    # -- actions ----------------------------------------------------------------

    def screenshot(self) -> bytes:
        self.check_failsafe()
        w, h = self.shot_size()
        _, png, _ = self._exec(["import", "-silent", "-window", "root",
                                "-resize", f"{w}x{h}!", "png:-"])
        return png

    def click(self, x: int, y: int, button: str, double: bool) -> None:
        self.check_failsafe()
        sx, sy = self.to_screen(x, y)
        btn = {"left": "1", "middle": "2", "right": "3"}[button]
        args = ["mousemove", str(sx), str(sy), "click"]
        if double:
            args += ["--repeat", "2", "--delay", "80"]
        self._xdotool(*args, btn)

    def type_text(self, text: str) -> None:
        self.check_failsafe()
        self._xdotool("type", "--delay", "15", "--", text)

    def key(self, keys: str) -> None:
        self.check_failsafe()
        self._xdotool("key", "--delay", "60", "--", *keys.split())

    def scroll(self, x: int, y: int, direction: str, amount: int) -> None:
        self.check_failsafe()
        sx, sy = self.to_screen(x, y)
        btn = {"up": "4", "down": "5", "left": "6", "right": "7"}[direction]
        n = str(min(max(int(amount), 1), 30))
        self._xdotool("mousemove", str(sx), str(sy), "click", "--repeat", n, btn)

    def drag(self, x1: int, y1: int, x2: int, y2: int) -> None:
        self.check_failsafe()
        a, b = self.to_screen(x1, y1), self.to_screen(x2, y2)
        self._xdotool("mousemove", str(a[0]), str(a[1]), "mousedown", "1",
                      "mousemove", str(b[0]), str(b[1]), "mouseup", "1")

    def settle(self) -> None:
        time.sleep(self.settle_s)
