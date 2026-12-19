"""Messages between the agents of one run, and the run's shared board.

- send(to=<pid>): a direct message, delivered to that agent's inbox.
- send(to="all"): a note on the board. Every agent of the run sees it, including
  agents spawned later (it is in their brief).

Agents don't poll: the kernel attaches whatever is new for an agent to the result
of that agent's next tool call (take()). An agent that needs to wait for someone
calls read_messages with a wait (wait()).
"""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass, field

MAX_TEXT = 4000
BOARD_IN_BRIEF = 20


@dataclass
class Message:
    sender: str
    to: str  # a pid, or "all" for the board
    text: str
    ts: float = field(default_factory=time.time)

    def render(self) -> str:
        where = "board" if self.to == "all" else "to you"
        return f"[{self.sender} → {where}] {self.text}"


class Bus:
    def __init__(self):
        self._cond = threading.Condition()
        self.inbox: dict[str, list[Message]] = {}
        self.board: list[Message] = []
        self._board_seen: dict[str, int] = {}  # pid -> how many board notes it has seen

    def send(self, sender: str, to: str, text: str) -> Message:
        msg = Message(sender, to, text[:MAX_TEXT])
        with self._cond:
            if to == "all":
                self.board.append(msg)  # take() skips the sender's own notes
            else:
                self.inbox.setdefault(to, []).append(msg)
            self._cond.notify_all()
        return msg

    def joined(self, pid: str) -> None:
        """A new agent: its brief already shows the board as it is now."""
        with self._cond:
            self._board_seen[pid] = len(self.board)

    def _new(self, pid: str) -> list[Message]:
        seen = self._board_seen.get(pid, 0)
        out = [m for m in self.board[seen:] if m.sender != pid]
        self._board_seen[pid] = len(self.board)
        out += self.inbox.pop(pid, [])
        return sorted(out, key=lambda m: m.ts)

    def take(self, pid: str) -> list[Message]:
        """Everything new for `pid` since it last looked, oldest first."""
        with self._cond:
            return self._new(pid)

    def wait(self, pid: str, timeout: float, cancelled: threading.Event | None = None
             ) -> list[Message]:
        """Like take(), but wait up to `timeout` seconds for something to arrive."""
        end = time.time() + timeout
        with self._cond:
            while True:
                msgs = self._new(pid)
                left = end - time.time()
                if msgs or left <= 0 or (cancelled is not None and cancelled.is_set()):
                    return msgs
                self._cond.wait(min(left, 1.0))

    def board_text(self) -> str:
        with self._cond:
            notes = self.board[-BOARD_IN_BRIEF:]
            skipped = len(self.board) - len(notes)
        lines = [f"[{m.sender}] {m.text}" for m in notes]
        if skipped:
            lines.insert(0, f"({skipped} earlier notes not shown)")
        return "\n".join(lines)


def render(msgs: list[Message]) -> str:
    return "\n".join(m.render() for m in msgs)
