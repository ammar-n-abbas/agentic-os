"""Short readable goal titles, made from the goal text without any model call."""
from __future__ import annotations

import re

MAX_WORDS = 8
CONTINUE_PREFIX = "continue where the previous run stopped"
_LIST = re.compile(r"^\s*(?:[-*+•]\s+|\d+[.)]\s+|>\s*|#{1,6}\s*)+")
_LINK = re.compile(r"!?\[([^\]]*)\]\([^)]*\)")
_SENT = re.compile(r"(?<=[.!?])\s+")


def short_title(text: str | None) -> str:
    """Up to MAX_WORDS words from the first non-empty line or first sentence."""
    line = ""
    for raw in str(text or "").splitlines():
        cand = _LINK.sub(r"\1", raw)
        cand = _LIST.sub("", cand)
        cand = re.sub(r"[`*_~]+", "", cand)
        cand = " ".join(cand.split())
        if re.search(r"\w", cand):
            line = cand
            break
    if not line:
        return "Untitled goal"
    first = _SENT.split(line, 1)[0].rstrip(".!?:;,")
    words = first.split()
    cut = len(words) > MAX_WORDS or len(first) < len(line.rstrip(".!?"))
    title = " ".join(words[:MAX_WORDS]).rstrip(",;:")
    if len(words) > MAX_WORDS:
        title += "…"
    return title or "Untitled goal"


def is_continue_text(text: str | None) -> bool:
    return str(text or "").strip().lower().startswith(CONTINUE_PREFIX)


def goal_title(goal, goals: dict) -> str:
    """Title for a goal record (needs .goal and .follow_up); `goals` maps id -> record.
    Continued goals show the root goal's title + ' (continued)'."""
    if not (goal.follow_up or is_continue_text(goal.goal)):
        return short_title(goal.goal)
    cur, seen = goal, {getattr(goal, "id", None)}
    while is_continue_text(cur.goal) or cur is goal:
        parent = goals.get(cur.follow_up) if cur.follow_up else None
        if parent is None or parent.id in seen:
            return "Continued goal"
        seen.add(parent.id)
        cur = parent
        if not is_continue_text(cur.goal):
            break
    return short_title(cur.goal) + " (continued)"
