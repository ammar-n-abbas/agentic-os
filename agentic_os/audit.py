"""Append-only audit log. Every spawn, syscall, model call and verdict lands here."""

from __future__ import annotations

import json
import threading
import time
from pathlib import Path


class AuditLog:
    def __init__(self, path: Path, echo: bool = False):
        self.path = path
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.echo = echo
        self._lock = threading.Lock()

    def log(self, event: str, **fields) -> None:
        record = {"ts": round(time.time(), 3), "event": event, **fields}
        line = json.dumps(record, default=str, sort_keys=True)
        with self._lock:
            with self.path.open("a") as f:
                f.write(line + "\n")
        if self.echo:
            print(format_event(record))


def format_event(record: dict, width: int = 160) -> str:
    """One audit record as a single readable line (CLI echo, console, logs)."""
    event = record.get("event", "?")
    pid = record.get("pid", "")
    summary = {k: v for k, v in record.items() if k not in ("pid", "event", "ts")}
    text = json.dumps(summary, default=str, ensure_ascii=False)
    return f"[{event:<12}] {pid:<10} {text[:width]}"
