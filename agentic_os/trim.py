"""Cap long tool output before it goes back into an agent's context.

Keeps the head and the tail, plus any line in the middle that looks like an error
(Traceback, FAILED, AssertionError, ...), and says how much was cut and how to read more.
Short output is returned unchanged. Never raises.
"""

from __future__ import annotations

import re

# Lines in the cut middle that must survive: errors, tracebacks, test failures.
KEEP_RE = re.compile(
    r"(Traceback|Error\b|Exception|FAILED|FAIL\b|ERROR|AssertionError|assert |panic|fatal|"
    r"segfault|denied|not found|No such file|exit=[1-9]|^E\s|^=+ .*(failed|error))",
    re.IGNORECASE)
KEEP_CAP_FRAC = 1.0  # error lines kept from the middle: at most this many x max_chars


def trim_text(text: str, max_chars: int, *, keep_errors: bool = True,
              how_to_read_more: str = "") -> str:
    """Return text, or head + kept lines + tail when it is longer than max_chars."""
    try:
        if not isinstance(text, str) or max_chars <= 0 or len(text) <= max_chars:
            return text
        lines = text.split("\n")
        head_budget = tail_budget = max_chars // 2
        head: list[str] = []
        used = 0
        i = 0
        while i < len(lines) and used + len(lines[i]) + 1 <= head_budget:
            head.append(lines[i])
            used += len(lines[i]) + 1
            i += 1
        tail: list[str] = []
        used = 0
        j = len(lines)
        while j > i and used + len(lines[j - 1]) + 1 <= tail_budget:
            j -= 1
            tail.insert(0, lines[j])
            used += len(lines[j]) + 1
        if i == 0 and j == len(lines):  # one giant line: cut by characters
            head_s, tail_s = text[:head_budget], text[-tail_budget:]
            cut = len(text) - len(head_s) - len(tail_s)
            return (f"{head_s}\n[... {cut} chars cut from the middle of a very long line"
                    f"{'; ' + how_to_read_more if how_to_read_more else ''} ...]\n{tail_s}")
        middle = lines[i:j]
        kept: list[str] = []
        if keep_errors:
            budget = int(max_chars * KEEP_CAP_FRAC)
            for ln in middle:
                if KEEP_RE.search(ln):
                    ln = ln if len(ln) <= 600 else ln[:600] + " [...]"
                    if budget < len(ln) + 1:
                        break
                    kept.append(ln)
                    budget -= len(ln) + 1
        cut_lines = len(middle) - len(kept)
        cut_chars = sum(len(x) + 1 for x in middle) - sum(len(x) + 1 for x in kept)
        more = how_to_read_more or ("to see more, rerun with | tail -n 200 or | grep PATTERN, "
                                    "or sed -n 'A,Bp' FILE")
        note = (f"[... {cut_lines} lines / {cut_chars} chars cut from the middle; "
                f"{len(kept)} error-like lines kept below; {more} ...]"
                if kept else
                f"[... {cut_lines} lines / {cut_chars} chars cut from the middle; {more} ...]")
        return "\n".join(head + [note] + kept + tail)
    except Exception:  # noqa: BLE001 - trimming must never break a tool call
        return text
