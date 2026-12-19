"""The Agentic OS console: a full-screen terminal UI for agentd.

On the bootable image this is what tty1 shows after boot. It also works in any
terminal (aos console). It only talks to the daemon's HTTP API.

  type a goal + Enter   give the agents a goal (or answer the question that waits for you)
  1 / 2 / 3 + Enter     pick a numbered option of a question
  Up / Down             pick a goal         PgUp / PgDn   scroll the right pane
  Tab                   switch between the activity feed and the answer
  F2 or Ctrl-D          detailed (debug) view on/off  (same as /debug)
  F3                    show / fold the older Continue runs (same as /expand)
  /login   sign in to Claude (subscription backend)    /cancel  /quit  /help

Layout (top to bottom): header bar, goal list | detail pane, key hints, message line,
input line. Everything that is drawn is first built as plain data (rows of
(text, style) segments) by pure functions, so it can be tested without a terminal;
`Console.draw` only paints those rows with curses. The access token is never drawn.
"""

from __future__ import annotations

import curses
import json
import locale
import os
import re
import socket
import subprocess
import time
import unicodedata
import urllib.error
import urllib.request
from urllib.parse import urlsplit

MARK = {"running": "[>>]", "queued": "[..]", "done": "[ok]", "failed": "[!!]",
        "error": "[!!]", "halted": "[!!]", "budget_exceeded": "[$!]",
        "cancelled": "[--]", "interrupted": "[--]", "paused": "[||]"}

CONTINUE_PREFIX = "Continue where the previous run stopped"

# -- small text helpers --------------------------------------------------------------


def strw(s: str) -> int:
    """Width of s in terminal cells (wide CJK/emoji = 2, combining marks = 0)."""
    n = 0
    for ch in s:
        if unicodedata.combining(ch):
            continue
        n += 2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1
    return n


_ELL = "…"   # set from the active glyph set (vga/ascii: "...")


def clip(s: str, n: int, ell: str | None = None) -> str:
    """s cut to at most n cells, ending in an ellipsis when something was cut."""
    ell = _ELL if ell is None else ell
    if n <= 0:
        return ""
    if strw(s) <= n:
        return s
    ell = ell if strw(ell) < n else ""
    out, w = [], 0
    for ch in s:
        cw = strw(ch)
        if w + cw > n - strw(ell):
            break
        out.append(ch)
        w += cw
    return "".join(out) + ell


def pad(s: str, n: int, right: bool = False) -> str:
    s = clip(s, n)
    gap = " " * max(0, n - strw(s))
    return gap + s if right else s + gap


def squash(v) -> str:
    return " ".join(str(v if v is not None else "").split())


def money(x) -> str:
    try:
        x = float(x or 0)
    except (TypeError, ValueError):
        x = 0.0
    if x < 10:
        return f"${x:.2f}"
    return f"${x:.0f}" if x == int(x) or x >= 100 else f"${x:.1f}"


def rel_time(ts, now: float | None = None) -> str:
    """'now', '5m ago', '3h ago', '2d ago', '3w ago', then a date."""
    if not ts:
        return ""
    now = time.time() if now is None else now
    d = max(0, now - float(ts))
    if d < 45:
        return "now"
    if d < 3600:
        return f"{max(1, round(d / 60))}m ago"
    if d < 86400:
        return f"{int(d // 3600)}h ago"
    if d < 14 * 86400:
        return f"{int(d // 86400)}d ago"
    if d < 60 * 86400:
        return f"{int(d // (7 * 86400))}w ago"
    return time.strftime("%d %b", time.localtime(float(ts)))


def hhmm(ts) -> str:
    return time.strftime("%H:%M", time.localtime(float(ts))) if ts else ""


def safe_url(url: str | None) -> str:
    """scheme://host:port of a dashboard address: no path, query, fragment or user info,
    so an access token in '?token=...' or '#token=...' can never reach the screen."""
    if not url:
        return ""
    try:
        p = urlsplit(url.strip())
    except ValueError:
        return ""
    if not p.scheme or not p.netloc:
        return ""
    return f"{p.scheme}://{p.netloc.rsplit('@', 1)[-1]}"


HIDDEN = "[hidden]"
_TOKEN_QS = re.compile(r"(?i)([?&#;]token=)[^\s&#\"'<>)]+")


def redact(value, secret: str | None = None):
    """The one gate every string passes before it is drawn: the dashboard access token
    (`secret`, when known) and any '?token=...' value become '[hidden]'. Works on a
    string, or deeply on the lists/dicts agentd sends (keys are left alone)."""
    if isinstance(value, str):
        out = _TOKEN_QS.sub(lambda m: m.group(1) + HIDDEN, value)
        if secret and len(secret) >= 6:
            out = out.replace(secret, HIDDEN)
        return out
    if isinstance(value, list):
        return [redact(v, secret) for v in value]
    if isinstance(value, dict):
        return {k: redact(v, secret) for k, v in value.items()}
    return value


# -- glyphs and styles ---------------------------------------------------------------

GLYPHS_SAFE = {   # all in the VGA / CP437 repertoire the Linux console fonts are built on
    "running": "►", "queued": "○", "paused": "≡", "done": "√", "failed": "×",
    "cancelled": "·", "ask": "?", "other": " ", "child": "└", "bullet": "•",
    "v": "│", "h": "─", "cross": "┼", "up": "┴", "ok": "√", "bad": "×", "arrow": "→",
    "ell": "…", "spin": "-\\|/", "quote": ">", "sect": "▌",
}
# AOS_CONSOLE_GLYPHS=vga (TERM=linux): CP437 glyphs the Linux console's default unicode map draws
# (drivers/tty/vt/cp437.uni): ► 0x10, • 0x07, · 0xFA; x for failed (no × U+00D7), "..." for the ellipsis.
GLYPHS_VGA = {**GLYPHS_SAFE, "running": "\u25ba", "queued": ".", "failed": "x", "bad": "x", "bullet": "\u2022",
              "arrow": "->", "ell": "...", "cancelled": "\u00b7"}
GLYPHS_UTF8 = {**GLYPHS_SAFE, "child": "↳", "running": "●", "quote": "▏"}   # the default on a UTF-8 locale
GLYPHS_FANCY = {**GLYPHS_SAFE, "quote": "▏", "running": "●", "done": "✓", "failed": "✗", "ok": "✓",
                "bad": "✗", "child": "↳", "spin": "⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏"}
GLYPHS_ASCII = {
    "running": "*", "queued": ".", "paused": "=", "done": "+", "failed": "x",
    "cancelled": "-", "ask": "?", "other": " ", "child": "+-", "bullet": "*",
    "v": "|", "h": "-", "cross": "+", "up": "+", "ok": "+", "bad": "x", "arrow": "->",
    "ell": "...", "spin": "-\\|/", "quote": ">", "sect": ">",
}


def utf8_locale() -> bool:
    try:
        return locale.getpreferredencoding().lower().replace("-", "") == "utf8"
    except Exception:  # noqa: BLE001
        return False


def glyph_set(utf8: bool | None = None, mode: str | None = None) -> dict:
    """The glyphs to draw with. Default: box-drawing and CP437 symbols in a UTF-8
    locale (the "vga" set when TERM=linux, i.e. on tty1), plain ASCII otherwise. AOS_CONSOLE_GLYPHS=ascii|vga|fancy overrides
    ('fancy' adds ✓ ✗ ↳ ● and a braille spinner, which not every console font has)."""
    import os
    mode = (mode if mode is not None else os.environ.get("AOS_CONSOLE_GLYPHS", "")).lower()
    utf8 = utf8_locale() if utf8 is None else utf8
    if not mode and os.environ.get("TERM", "") == "linux" and utf8:
        mode = "vga"   # the Linux framebuffer console (tty1): only CP437 glyphs are safe
    if mode == "ascii" or not utf8:
        return GLYPHS_ASCII
    if mode in ("vga", "safe"):
        return GLYPHS_VGA  # opt-in: only glyphs every VGA console font has (└ for child rows)
    return GLYPHS_FANCY if mode == "fancy" else GLYPHS_UTF8


# status -> (style, glyph key)
STATUS_STYLE = {
    "running": ("run", "running"), "queued": ("warn", "queued"), "paused": ("warn", "paused"),
    "done": ("ok", "done"), "failed": ("err", "failed"), "error": ("err", "failed"),
    "halted": ("err", "failed"), "budget_exceeded": ("err", "failed"),
    "cancelled": ("dim", "cancelled"), "interrupted": ("dim", "cancelled"),
}
SHORT_STATUS = {"budget_exceeded": "over budget", "interrupted": "stopped", "cancelled": "cancelled"}
STATUS_TEXT = {"budget_exceeded": "budget used up", "interrupted": "interrupted",
               "paused": "paused (usage limit)"}


def status_style(g: dict) -> tuple[str, str]:
    """(style name, glyph key) for a goal: a waiting question beats the status."""
    if g.get("question"):
        return "ask", "ask"
    return STATUS_STYLE.get(g.get("status"), ("base", "other"))


# Style name -> (foreground, background, bold). -1 = the terminal default.
STYLES = {
    "base": (-1, -1, False), "bold": (7, -1, True), "title": (7, -1, True),
    "dim": (0, -1, True), "ok": (2, -1, False), "run": (3, -1, True),
    "warn": (3, -1, False), "err": (1, -1, True), "ask": (6, -1, True),
    "code": (5, -1, True),
    "head": (7, 4, True), "head_ok": (2, 4, True), "head_run": (3, 4, True),
    "head_warn": (0, 3, False), "head_err": (7, 1, True), "head_dim": (6, 4, False),
    "head_ask": (0, 6, False),
    "card": (0, 6, False), "key": (0, 7, False), "foot": (7, -1, False),
    "tab_on": (0, 7, False), "tab_off": (7, -1, False), "sel": (7, 4, True),
}
# Without colours (has_colors() False): bold / reverse only.
STYLE_FALLBACK = {
    "bold": "bold", "title": "bold", "dim": "dim", "run": "bold", "err": "bold",
    "ask": "bold", "code": "bold", "head": "reverse", "head_ok": "reverse",
    "head_run": "reverse", "head_warn": "reverse", "head_err": "reverse",
    "head_dim": "reverse", "head_ask": "reverse", "card": "reverse", "key": "reverse",
    "tab_on": "reverse", "sel": "reverse",
}


def sel_style(name: str) -> str:
    return name if name.startswith("sel") else "sel:" + name


def style_colors(name: str) -> tuple[int, int, bool]:
    """(fg, bg, bold) for a style name; 'sel:x' is x on the selection background."""
    if name.startswith("sel:"):
        fg, _, bold = STYLES.get(name[4:], STYLES["base"])
        if fg in (-1, 0, 4):
            fg = 7
        return fg, 4, bold
    return STYLES.get(name, STYLES["base"])


# -- segments ------------------------------------------------------------------------
# A row of the screen is a list of (text, style) segments.

def seg_width(segs) -> int:
    return sum(strw(t) for t, _ in segs)


def seg_text(segs) -> str:
    return "".join(t for t, _ in segs)


def fit_segs(segs, width: int, fill: str = "base"):
    """Clip a row to `width` cells and pad it with spaces (in style `fill`)."""
    out, used = [], 0
    for text, style in segs:
        room = width - used
        if room <= 0:
            break
        if strw(text) > room:
            text = clip(text, room, None if room > 1 else "")
        out.append((text, style))
        used += strw(text)
    if used < width:
        out.append((" " * (width - used), fill))
    return out


def merge_segs(segs):
    out = []
    for t, s in segs:
        if not t:
            continue
        if out and out[-1][1] == s:
            out[-1] = (out[-1][0] + t, s)
        else:
            out.append((t, s))
    return out


def wrap_segs(segs, width: int, first=(), rest=()) -> list[list]:
    """Word-wrap styled text to `width` cells. `first`/`rest` are the prefix segments
    of the first line and of the following lines (a hanging indent)."""
    width = max(8, width)
    lines: list[list] = []
    cur = list(first)
    used = seg_width(cur)
    start_len = len(cur)
    pending_space = False
    rest = list(rest)

    def newline():
        nonlocal cur, used, pending_space, start_len
        lines.append(merge_segs(cur))
        cur = list(rest)
        used = seg_width(cur)
        start_len = len(cur)
        pending_space = False

    for text, style in segs:
        for tok in re.findall(r"\s+|\S+", text):
            if tok.isspace():
                pending_space = len(cur) > start_len or used > 0 and len(cur) > 0
                continue
            while True:
                gap = 1 if (pending_space and len(cur) > start_len) else 0
                if used + gap + strw(tok) <= width:
                    if gap:
                        cur.append((" ", style))
                    cur.append((tok, style))
                    used += gap + strw(tok)
                    pending_space = False
                    break
                if len(cur) > start_len:  # no room: next line
                    newline()
                    continue
                room = width - used  # a single word wider than the line: hard split
                piece = clip(tok, max(1, room), "")
                cur.append((piece, style))
                newline()
                tok = tok[len(piece):]
                if not tok:
                    break
    if len(cur) > start_len or not lines:
        lines.append(merge_segs(cur))
    return lines


# -- markdown ------------------------------------------------------------------------

_INLINE = re.compile(
    r"(\*\*|__)(?P<b>.+?)\1"
    r"|`(?P<c>[^`\n]+)`"
    r"|\[(?P<lt>[^\]\n]+)\]\((?P<lu>[^)\s]+)\)"
    r"|(?<![\w*])\*(?!\s)(?P<i>[^*\n]+?)(?<!\s)\*(?![\w*])")


def inline_segs(text: str, base: str = "base") -> list:
    """Inline markdown -> segments: **bold**, `code`, [text](url) as 'text <url>',
    *italic* (the console has no italics, so the markers are just dropped)."""
    out, pos = [], 0
    for m in _INLINE.finditer(text):
        if m.start() > pos:
            out.append((text[pos:m.start()], base))
        if m.group("b") is not None:
            out.append((m.group("b"), "bold" if base == "base" else base))
        elif m.group("c") is not None:
            out.append((m.group("c"), "code"))
        elif m.group("lt") is not None:
            out.append((m.group("lt"), "bold" if base == "base" else base))
            out.append((f" <{m.group('lu')}>", "dim"))
        else:
            out.append((m.group("i"), base))
        pos = m.end()
    if pos < len(text):
        out.append((text[pos:], base))
    return out


_BLOCK_START = re.compile(r"^\s*(#{1,6}\s|[-*+\u2022]\s|\d+[.)]\s|>|```|~~~|\|)")
_HR = re.compile(r"^([-*_])(\s*\1){2,}$")


def _hard_break(raw: str) -> bool:
    return raw.endswith("  ") or raw.rstrip().endswith("\\")


def _joins(lines: list[str], i: int) -> bool:
    """Does lines[i] continue the paragraph/list item above it (a soft line break)?"""
    ln = lines[i]
    st = ln.strip()
    if not st or _BLOCK_START.match(ln) or _HR.match(st):
        return False
    return not (st.startswith("|") or (i + 1 < len(lines) and st.startswith("|")))


def _gather(lines: list[str], i: int, first: str) -> tuple[str, int]:
    """Join `first` (lines[i]) with its soft-wrapped continuation lines; a hard break
    (two trailing spaces or a backslash) ends the line. Returns (text, next index)."""
    text, raw = first, lines[i]
    i += 1
    while not _hard_break(raw) and i < len(lines) and _joins(lines, i):
        raw = lines[i]
        text += " " + raw.strip()
        i += 1
    return text.rstrip("\\").rstrip() if _hard_break(raw) and text.endswith("\\") else text, i


_TABLE_SEP = re.compile(r"^\s*\|?\s*:?-{2,}:?\s*(\|\s*:?-{2,}:?\s*)*\|?\s*$")


def _table_cells(line: str) -> list[str]:
    line = line.strip()
    if line.startswith("|"):
        line = line[1:]
    if line.endswith("|"):
        line = line[:-1]
    return [c.strip() for c in line.split("|")]


def _render_table(rows: list[list[str]], width: int, g: dict) -> list[list]:
    ncol = max(len(r) for r in rows)
    rows = [r + [""] * (ncol - len(r)) for r in rows]
    plain = [[seg_text(inline_segs(c)) for c in r] for r in rows]
    widths = [max(strw(r[i]) for r in plain) for i in range(ncol)]
    sep_w = 3
    while sum(widths) + sep_w * (ncol - 1) > width and max(widths) > 6:
        widths[widths.index(max(widths))] -= 1
    out = []
    for ri, r in enumerate(plain):
        segs = []
        for i, cell in enumerate(r):
            if i:
                segs.append((f" {g['v']} ", "dim"))
            segs.append((pad(cell, widths[i]), "bold" if ri == 0 else "base"))
        out.append(merge_segs(segs))
        if ri == 0:
            out.append([(g["h"] * (sum(widths) + sep_w * (ncol - 1)), "dim")])
    return out


def render_markdown(text: str, width: int, g: dict | None = None) -> list[list]:
    """Markdown -> wrapped rows of segments for the terminal: headings in bold, bullets
    as •, numbered lists kept, **bold**/`code` without their markers, links as
    'text <url>', tables aligned, code blocks indented, quotes with a bar."""
    g = g or GLYPHS_SAFE
    width = max(20, width)
    out: list[list] = []
    lines = str(text or "").replace("\r\n", "\n").split("\n")
    i, in_code = 0, False
    while i < len(lines):
        line = lines[i].rstrip()
        stripped = line.strip()
        if stripped.startswith("```") or stripped.startswith("~~~"):
            in_code = not in_code
            i += 1
            continue
        if in_code:
            out += wrap_segs([(line.replace("\t", "    "), "code")], width,
                             first=[("  ", "base")], rest=[("  ", "base")])
            i += 1
            continue
        if not stripped:
            if out and out[-1]:
                out.append([])
            i += 1
            continue
        if stripped.startswith("|") and i + 1 < len(lines) and _TABLE_SEP.match(lines[i + 1]):
            block = [_table_cells(stripped)]
            i += 2
            while i < len(lines) and lines[i].strip().startswith("|"):
                block.append(_table_cells(lines[i]))
                i += 1
            out += _render_table(block, width, g)
            continue
        m = re.match(r"^(#{1,6})\s+(.*?)\s*#*\s*$", stripped)
        if m:
            level = len(m.group(1))
            if out and out[-1]:
                out.append([])
            out += wrap_segs(inline_segs(m.group(2), "title" if level <= 2 else "bold"), width)
            if level == 1:
                out.append([(g["h"] * min(width, 40), "dim")])
            i += 1
            continue
        if re.match(r"^([-*_])(\s*\1){2,}$", stripped):
            out.append([(g["h"] * min(width, 40), "dim")])
            i += 1
            continue
        m = re.match(r"^(\s*)([-*+•])\s+(.*)$", line)
        if m:
            depth = min(4, len(m.group(1).replace("\t", "  ")) // 2)
            lead = " " * (2 * depth)
            body, i = _gather(lines, i, m.group(3).strip())
            out += wrap_segs(inline_segs(body), width,
                             first=[(lead + g["bullet"] + " ", "dim")],
                             rest=[(lead + "  ", "base")])
            continue
        m = re.match(r"^(\s*)(\d+)[.)]\s+(.*)$", line)
        if m:
            depth = min(4, len(m.group(1).replace("\t", "  ")) // 2)
            lead = " " * (2 * depth)
            num = f"{m.group(2)}. "
            body, i = _gather(lines, i, m.group(3).strip())
            out += wrap_segs(inline_segs(body), width,
                             first=[(lead + num, "dim")], rest=[(lead + " " * len(num), "base")])
            continue
        if stripped.startswith(">"):
            body = stripped.lstrip(">").strip()
            out += wrap_segs(inline_segs(body, "dim"), width,
                             first=[(g["quote"] + " ", "dim")], rest=[(g["quote"] + " ", "dim")])
            i += 1
            continue
        body, i = _gather(lines, i, stripped)
        out += wrap_segs(inline_segs(body), width)
    while out and not out[-1]:
        out.pop()
    return out


# -- events in plain language ---------------------------------------------------------

# Bookkeeping: never shown in the normal view (the debug view shows them dimmed).
HIDDEN_EVENTS = frozenset({
    "turn_allowance", "lessons_used", "budget_gate", "evidence_check", "evidence_fix_turn",
    "review_level", "review_level_floor_applied", "llm_session", "llm_call", "llm_tool_use",
    "memory_recall", "system_report", "classifier_error", "structured_empty",
    "structured_max_turns", "mcp_server_seen", "init_unreadable", "tool_leak",
    "verify_skipped_budget", "screenshot", "desktop_start",
})
# Tool calls that another event already says in words (spawn, message, question ...).
QUIET_SYSCALLS = frozenset({
    "delegate", "delegate_parallel", "send_message", "read_messages", "ask_user",
    "memory_write", "memory_forget", "memory_restore", "system_report",
})

DECISION_WORD = {"approve": ("approved", "ok"), "revise": ("asks for changes", "warn"),
                 "reject": ("rejected", "err")}
RUN_END_STYLE = {"done": "ok", "cancelled": "dim", "interrupted": "dim", "paused": "warn"}


def role_names(events) -> dict:
    return {e.get("pid"): e.get("role") for e in events if e.get("event") == "spawn"}


def narrate(events: list[dict], debug: bool = False, g: dict | None = None) -> list[dict]:
    """Audit events -> activity items in plain language:
    {"ts", "segs": [(text, style)], "sub": [[segs], ...]}. A run_shell call is joined
    with the shell event that followed it ('j1 ran: ls  √ exit 0'). Bookkeeping events
    are left out, or (debug) kept as dim raw lines."""
    g = g or GLYPHS_SAFE
    roles = role_names(events)
    ok_g, bad_g, arrow, g_ell = g["ok"], g["bad"], g["arrow"], g["ell"]
    items: list[dict] = []
    used: set[int] = set()

    def lab(pid, with_role=False):
        pid = pid or "?"
        r = roles.get(pid)
        return f"{pid} ({r})" if with_role and r else str(pid)

    def add(e, segs, sub=None):
        items.append({"ts": e.get("ts"), "segs": segs, "sub": sub or []})

    def result_for(i, pid):
        """The shell event that answers the run_shell call at index i."""
        for j in range(i + 1, len(events)):
            f = events[j]
            if f.get("pid") == pid and f.get("event") in ("syscall", "syscall_err"):
                return None, None
            if f.get("pid") == pid and f.get("event") == "shell" and j not in used:
                return j, f
        return None, None

    for i, e in enumerate(events):
        if i in used:
            continue
        ev, pid = e.get("event"), e.get("pid", "")
        a = e.get("args") or {}
        if ev == "spawn":
            what = squash(e.get("task"))
            parent = e.get("parent")
            if parent:
                head = f"{lab(parent, True)} asked {lab(pid, True)} to: "
            else:
                head = f"{lab(pid, True)} started on your goal: "
            add(e, [(head, "bold"), (clip(what, 600), "base")])
        elif ev == "syscall":
            name = e.get("name") or "?"
            if name in QUIET_SYSCALLS:
                continue
            if name == "run_shell":
                cmd = clip(squash(a.get("command")), 360)
                j, res = result_for(i, pid)
                segs = [(f"{pid} ran: ", "bold"), (cmd, "base")]
                if res is not None:
                    used.add(j)
                    code = str(res.get("exit"))
                    good = code == "0"
                    segs += [("  ", "base"),
                             (f"{ok_g if good else bad_g} exit {code}", "ok" if good else "err")]
                else:
                    segs += [("  " + g_ell, "dim")]
                add(e, segs)
                continue
            arg = next((a[k] for k in ("url", "path", "query", "text", "task", "key", "command")
                        if a.get(k)), "")
            verbs = {"read_file": "read", "write_file": "wrote", "list_dir": "listed",
                     "memory_search": "searched memory for:", "web_search": "searched the web for:",
                     "request_review": "asked the council to review: ",
                     "propose_upgrade": "proposed an upgrade to Agentic OS",
                     "linkedin_post": "is publishing a LinkedIn post",
                     "desktop_screenshot": "took a screenshot of the desktop",
                     "desktop_click": "clicked on the desktop", "desktop_type": "typed on the desktop",
                     "desktop_key": "pressed a key on the desktop",
                     "desktop_scroll": "scrolled on the desktop",
                     "desktop_drag": "dragged on the desktop"}
            if name == "request_review":
                arg = a.get("task") or a.get("work") or ""
            verb = verbs.get(name, f"used {name}:" if arg else f"used {name}")
            add(e, [(f"{pid} {verb} ", "bold"), (clip(squash(arg), 200), "base")])
        elif ev == "syscall_err":
            add(e, [(f"{pid} {bad_g} {e.get('name')} failed: ", "err"),
                    (clip(squash(e.get("error")), 300), "base")])
        elif ev == "shell":
            code = str(e.get("exit"))
            good = code == "0"
            add(e, [(f"{pid} shell finished  ", "base"),
                    (f"{ok_g if good else bad_g} exit {code}", "ok" if good else "err")])
        elif ev == "shell_denied":
            add(e, [(f"{pid} {bad_g} command not allowed: ", "err"),
                    (clip(squash(e.get("command")), 200), "base")])
        elif ev == "parallel":
            add(e, [(f"{pid} started in parallel: ", "bold"),
                    (", ".join(e.get("children") or []), "base")])
        elif ev == "verdict":
            word, style = DECISION_WORD.get(e.get("decision"), (str(e.get("decision")), "warn"))
            scores = e.get("scores") or {}
            rnd = f" (round {e['round']})" if e.get("round") else ""
            segs = [("Council: ", "bold"), (word, style), (f" on {pid}'s work{rnd}", "base")]
            if scores:
                segs.append((" (" + ", ".join(f"{h} {v}" for h, v in scores.items()) + ")", "dim"))
            sub = []
            if squash(e.get("summary")):
                sub.append([(squash(e.get("summary")), "base")])
            for c in e.get("required_changes") or []:
                sub.append([(g["bullet"] + " ", "warn"), (squash(c), "base")])
            add(e, segs, sub)
        elif ev == "review_unavailable":
            add(e, [("Council review unavailable: ", "warn"), (squash(e.get("why")), "base")])
        elif ev == "run_start":
            add(e, [("Run started", "bold"), (f" · budget {money(e.get('budget_usd'))}", "dim")])
        elif ev == "run_end":
            st = str(e.get("status"))
            add(e, [("Run finished: ", "bold"), (STATUS_TEXT.get(st, st), RUN_END_STYLE.get(st, "err")),
                    (f" · spent {money(e.get('spent_usd'))}", "dim")])
        elif ev == "message":
            to = "board" if e.get("to") == "all" else e.get("to")
            add(e, [(f"{pid} {arrow} {to}: ", "bold"), (squash(e.get("text")), "base")])
        elif ev == "question":
            add(e, [(f"{lab(pid, True)} asks you: ", "ask"), (squash(e.get("text")), "base")])
        elif ev == "answer":
            if e.get("answered"):
                add(e, [("you answered: ", "ask"), (squash(e.get("text")), "base")])
            else:
                add(e, [("no answer in time; the agent decides", "dim")])
        elif ev == "memory_write":
            add(e, [(f"{pid} saved to memory: ", "bold"),
                    (f"{e.get('key')}{' (pinned)' if e.get('pinned') else ''}", "base")])
        elif ev == "memory_forget":
            add(e, [(f"{pid} retired a memory note: ", "bold"), (str(e.get("key")), "base")])
        elif ev == "memory_restore":
            add(e, [(f"{pid} restored a memory note: ", "bold"), (str(e.get("key")), "base")])
        elif ev == "cancel":
            add(e, [("Cancel requested", "warn")])
        elif ev == "usage_limit":
            add(e, [("Claude usage limit reached; the goal waits and resumes by itself", "warn")])
        elif ev == "llm_error":
            add(e, [(f"{pid} {bad_g} model error: ", "err"),
                    (squash(e.get("error")) or str(e.get("status")), "base")])
        elif ev == "upgrade_proposed":
            files = e.get("files") or []
            add(e, [(f"{pid} proposed upgrade {e.get('id')}", "bold"),
                    (f" ({len(files)} file{'s' if len(files) != 1 else ''})", "dim")])
        elif ev == "upgrade_tested":
            add(e, [("Upgrade tests: ", "bold"),
                    ("passed", "ok") if e.get("passed") else ("FAILED", "err")])
        elif ev == "upgrade_approved":
            if e.get("auto"):
                add(e, [("Upgrade approved AUTOMATICALLY (tests passed; no safety-critical "
                         "files, no new packages); it installs when no goal is running. "
                         "Roll back: dashboard Settings > Self-upgrade", "ok")])
            else:
                add(e, [("You approved the upgrade; it installs when the goal ends", "ok")])
        elif ev == "ask_user_auto_decided":
            add(e, [(f"{pid} asked a question; auto-decided (the agent chose; see its "
                     "Assumptions): ", "dim"), (squash(e.get("text"))[:300], "base")])
        elif ev == "linkedin_post":
            if e.get("ok") is False:
                add(e, [(f"{pid} {bad_g} LinkedIn post failed: ", "err"),
                        (squash(e.get("error")), "base")])
            else:
                add(e, [(f"{pid} published on LinkedIn", "ok"),
                        (" (auto)" if e.get("auto") else "", "dim")])
        elif ev == "desktop_wait":
            add(e, [("waiting: another goal is using the desktop", "dim")])
        elif ev == "llm_tool_use":
            continue
        elif ev in HIDDEN_EVENTS:
            if debug:
                raw = describe(e)
                if raw:
                    add(e, [(raw, "dim")])
        else:  # an event this console doesn't know
            name = str(ev)
            if any(w in name for w in ("err", "fail", "denied")):
                why = e.get("error") or e.get("why") or e.get("reason") or ""
                add(e, [(f"{pid} {name.replace('_', ' ')}: ".lstrip(), "warn"),
                        (clip(squash(why), 300), "base")])
            elif debug:
                raw = describe(e)
                if raw:
                    add(e, [(raw, "dim")])
    return items


def layout_activity(items: list[dict], width: int) -> list[list]:
    """Activity items -> wrapped rows: a HH:MM column (shown when the minute changes),
    then the sentence with a hanging indent."""
    tw = 6
    body = max(20, width - tw)
    rows, last = [], None
    for it in items:
        stamp = hhmm(it.get("ts"))
        show = stamp if stamp != last else ""
        last = stamp or last
        first_prefix = [((show or "").ljust(tw), "dim")]
        lines = wrap_segs(it["segs"], body, first=[("", "base")], rest=[("  ", "base")])
        for k, ln in enumerate(lines):
            rows.append((first_prefix if k == 0 else [(" " * tw, "base")]) + ln)
        for sub in it.get("sub") or []:
            for ln in wrap_segs(sub, body - 2, first=[("    ", "base")], rest=[("      ", "base")]):
                rows.append([(" " * tw, "base")] + ln)
    return rows


# -- the goal list --------------------------------------------------------------------


def is_continue(g: dict) -> bool:
    return str(g.get("goal", "")).startswith(CONTINUE_PREFIX)


def goal_title(g: dict, by_id: dict) -> str:
    """The goal's own text; for a Continue run, the text of the goal it continues."""
    text = squash(g.get("goal"))
    if not is_continue(g):
        return text
    cur, seen = g, {g.get("id")}
    while cur and is_continue(cur) and cur.get("follow_up") in by_id \
            and cur.get("follow_up") not in seen:
        seen.add(cur["follow_up"])
        cur = by_id[cur["follow_up"]]
    return "continue: " + squash(cur.get("goal")) if cur is not g else "continue"


def is_active(g: dict, running: list[str]) -> bool:
    return bool(g.get("question")) or g.get("status") == "running" or g.get("id") in running


def list_entries(goals: list[dict], running: list[str] | None = None,
                 expand: bool = False, keep_last: int = 2) -> list[dict]:
    """The goal list in display order. Entries:
      {"kind": "section", "text"} | {"kind": "goal", "i", "g", "depth", "pinned"}
      | {"kind": "more", "text", "n"}   ('i' is the index in the API's goal list)
    Running goals and goals waiting for an answer come first (pinned). The rest are
    grouped: a goal, then the follow-ups/Continue runs that belong to it, indented;
    when a goal has many, only the newest `keep_last` show and the rest fold into one
    line (expand=True shows all)."""
    running = running or []
    idx = {g["id"]: i for i, g in enumerate(goals) if "id" in g}
    pinned = [g for g in goals if is_active(g, running)]
    pin_ids = {g["id"] for g in pinned}
    out: list[dict] = []
    if pinned:
        out.append({"kind": "section", "text": "NEEDS YOU / RUNNING"})
        pinned.sort(key=lambda g: (not g.get("question"), -(g.get("created") or 0)))
        for g in pinned:
            out.append({"kind": "goal", "i": idx[g["id"]], "g": g, "depth": 0, "pinned": True})
    rest = [g for g in goals if g.get("id") not in pin_ids]
    rest_ids = {g["id"] for g in rest}
    children: dict[str, list[dict]] = {}
    roots: list[dict] = []
    for g in rest:
        p = g.get("follow_up")
        if p and p in rest_ids and p != g["id"]:
            children.setdefault(p, []).append(g)
        else:
            roots.append(g)

    def descendants(root):
        flat, seen, stack = [], {root["id"]}, [root["id"]]
        while stack:
            for c in children.get(stack.pop(), []):
                if c["id"] not in seen:
                    seen.add(c["id"])
                    flat.append(c)
                    stack.append(c["id"])
        return sorted(flat, key=lambda c: c.get("created") or 0)

    groups = []
    for r in roots:
        kids = descendants(r)
        newest = max([r.get("created") or 0] + [k.get("created") or 0 for k in kids])
        groups.append((newest, r, kids))
    groups.sort(key=lambda t: -t[0])
    if groups:
        out.append({"kind": "section", "text": "HISTORY"})
    for _, r, kids in groups:
        out.append({"kind": "goal", "i": idx[r["id"]], "g": r, "depth": 0, "pinned": False})
        shown = kids
        if not expand and len(kids) > keep_last:
            shown = []
            tally: dict[str, int] = {}
            for k in kids:
                tally[k.get("status", "?")] = tally.get(k.get("status", "?"), 0) + 1
            parts = ", ".join(f"{n} {SHORT_STATUS.get(s, s)}" for s, n in tally.items())
            cost = sum(k.get("spent_usd") or 0 for k in kids)
            out.append({"kind": "more", "n": len(kids), "cost": cost,
                        "text": f"{len(kids)} more runs: {parts}"})
        for k in shown:
            out.append({"kind": "goal", "i": idx[k["id"]], "g": k, "depth": 1, "pinned": False})
    return out


def nav_order(entries: list[dict]) -> list[int]:
    """API goal indexes in the order Up/Down walks them."""
    return [e["i"] for e in entries if e["kind"] == "goal"]


def list_window(n: int, sel: int, top: int, rows: int) -> int:
    """New first visible entry so the selected one is on screen."""
    if rows <= 0 or n <= rows:
        return 0
    top = max(0, min(top, n - rows))
    if sel < top:
        top = sel
    elif sel >= top + rows:
        top = sel - rows + 1
    return max(0, min(top, n - rows))


def goal_row_segs(entry: dict, width: int, now: float, g: dict, selected: bool,
                  by_id: dict, running: list[str]) -> list:
    """One goal-list line: icon, short id, 'when', cost, then the goal text."""
    if entry["kind"] == "section":
        label = f" {entry['text']} "
        return fit_segs([(g["sect"] + label, "bold" if entry["text"] != "HISTORY" else "dim")], width)
    if entry["kind"] == "more":
        txt = f"{entry['text']}  {money(entry['cost'])}"
        lead = "   " + g["child"] + " "
        room = width - strw(lead) - 1
        if room < 40:  # too narrow for the tally: keep the count, drop the detail
            txt = f"{entry['n']} more runs"
        return fit_segs([(lead + clip(txt, room), "dim")], width)
    gl = entry["g"]
    style, key = status_style(gl)
    icon = g[key]
    gid = str(gl.get("id", ""))[:6]
    when = rel_time(gl.get("created"), now)
    cost = money(gl.get("spent_usd"))
    child = entry["depth"] > 0
    if entry["pinned"]:
        title = goal_title(gl, by_id)
    elif child:
        title = "continue" if is_continue(gl) else "reply: " + squash(gl.get("goal"))
    else:
        title = squash(gl.get("goal"))
    if gl.get("status") == "paused":
        title += f" (resumes {gl['resume_at']})" if gl.get("resume_at") else " (usage limit, retrying)"
    text_style = {"run": "run", "ask": "ask", "dim": "dim"}.get(style, "base")
    cols = [(("   " + g["child"] + " " if child else " ") + icon + " ", style)]
    wid = width
    parts = []
    if wid >= 30:
        parts.append((f"{gid} ", "dim"))
    if wid >= 40:
        parts.append((pad(when, 7, True) + " ", "dim"))
    if wid >= 48:
        parts.append((pad(cost, 6, True) + "  ", "base" if gl.get("spent_usd") else "dim"))
    segs = cols + parts
    left = wid - seg_width(segs)
    segs.append((clip(title, left), text_style))
    segs = fit_segs(segs, width)
    if selected:
        segs = [(t, sel_style(s)) for t, s in segs]
    return segs


# -- header / notices (public helpers kept for the CLI and the tests) --------------------


def running_ids(state: dict) -> list[str]:
    """Ids of the running goals, whatever agentd sent: a list (parallel goals), a single
    id string or null (older agentd)."""
    r = (state or {}).get("running")
    if not r:
        return []
    if isinstance(r, str):
        return [r]
    return [str(x) for x in r]


def status_line(state: dict) -> str:
    """'running=nothing' when idle, else 'running=<id>,<id>' (no spaces)."""
    ids = running_ids(state)
    return "running=" + (",".join(ids) if ids else "nothing")


def pause_notice(state: dict) -> str:
    """Header text while the queue waits for a Claude usage limit to reset."""
    until = (state or {}).get("queue_paused_until")
    if not until:
        return ""
    return f"Claude usage limit: queue paused until {until} UTC, resumes automatically"


def install_notice(state: dict) -> str:
    if not (state or {}).get("installing"):
        return ""
    return "Installing upgrade: new goals wait for restart"


def upgrade_notice(state: dict) -> str:
    if not (state or {}).get("upgrade_pending"):
        return ""
    n = len(state.get("waiting_for") or running_ids(state))
    return f"Upgrade waiting for {n} running goal(s) to finish; new goals wait"


def header_line(state: dict, signed_in: bool = True, dashboard_url: str | None = None) -> str:
    """The console's top line as plain text: every running goal, notices, spend.
    The dashboard address is shown without its access token."""
    s = state or {}
    head = (f" AGENTIC OS | backend {s.get('backend', '?')} | "
            f"running {', '.join(running_ids(s)) or 'idle'} | spent ${s.get('spent_usd', 0):.2f}")
    for note in (upgrade_notice(s), install_notice(s), pause_notice(s)):
        if note:
            head += " | " + note
    if s.get("backend") == "subscription":
        head += " | Claude: signed in" if signed_in else " | Claude: NOT signed in, type /login"
    if dashboard_url and safe_url(dashboard_url):
        head += f" | dashboard {safe_url(dashboard_url)}"
    return head


def goal_row(g: dict, running: list[str] | None = None) -> str:
    """One goal as a plain text line (the old list format; paused goals show when they
    resume). The screen itself is drawn by goal_row_segs."""
    mark = MARK.get(g.get("status"), "[  ]")
    extra = ""
    if g.get("status") == "paused":
        extra = f" (resumes {g['resume_at']})" if g.get("resume_at") else " (usage limit, retrying)"
    elif g.get("id") in (running or []):
        extra = " (running)"
    return f"{mark}{'?' if g.get('question') else ' '}{g.get('goal', '')}{extra}"


def header_segs(state: dict, signed_in: bool, url: str, width: int, now: float,
                g: dict) -> list:
    """The header bar: product name, Claude status, running goals with a spinner, how
    many questions wait for you, total spent, and the dashboard address (no token)."""
    s = state or {}
    run = running_ids(s)
    goals = s.get("goals", [])
    waiting = [str(x.get("id")) for x in goals if x.get("question")]
    run = [r for r in run if r not in waiting]  # a goal is listed once: waiting beats running
    spin = g["spin"][int(now * 4) % len(g["spin"])]
    segs = [(" AGENTIC OS ", "head")]
    sep = (" " + g["v"] + " ", "head_dim")
    if s.get("backend") == "subscription":
        segs += [sep, ("Claude " + g["ok"] + " signed in", "head_ok")] if signed_in else \
            [sep, (" Claude NOT signed in: type /login ", "head_err")]
    else:
        segs += [sep, (f"backend {s.get('backend', '?')}", "head")]
    segs.append(sep)
    if run:
        mark = g["running"] + (spin if len(g["spin"]) > 4 else "")
        segs.append((f"{mark} {len(run)} running: {', '.join(run)}", "head_run"))
    elif not waiting:
        segs.append(("idle", "head_dim"))
    if waiting:
        if run:
            segs.append(sep)
        shown = ", ".join(w[:6] for w in waiting[:3]) + (f" +{len(waiting) - 3}" if len(waiting) > 3 else "")
        segs.append((f" ? {len(waiting)} waiting for you: {shown} ", "head_ask"))
    segs += [sep, (f"${float(s.get('spent_usd') or 0):.2f} spent", "head")]
    if url:
        right = url + " "
        used = seg_width(segs)
        if used + 3 + strw(right) <= width:
            segs.append((" " * (width - used - strw(right)), "head"))
            segs.append((right, "head_dim"))
    return fit_segs(segs, width, "head")


def notice_rows(state: dict, width: int) -> list:
    """Coloured notice bars under the header: usage-limit pause, upgrade waiting/installing."""
    rows = []
    for note, style in ((pause_notice(state), "head_warn"), (install_notice(state), "head_warn"),
                        (upgrade_notice(state), "head_warn")):
        if note:
            rows.append(fit_segs([(" ! " + note + " ", style)], width, style))
    return rows


# -- the API and event description ---------------------------------------------------------


class Api:
    def __init__(self, base: str, token: str):
        self.base, self.token = base.rstrip("/"), token

    def _req(self, method: str, path: str, body: dict | None = None):
        req = urllib.request.Request(
            self.base + path, method=method,
            data=json.dumps(body).encode() if body is not None else None,
            headers={"Authorization": f"Bearer {self.token}",
                     "Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=5) as r:
            return json.loads(r.read())

    def get(self, path: str):
        return self._req("GET", path)

    def post(self, path: str, body: dict | None = None):
        return self._req("POST", path, body or {})


def describe(e: dict) -> str | None:
    """One audit event as a raw one-line description (the detailed/debug view; the
    normal view uses narrate()). None = not worth showing."""
    pid, ev = e.get("pid", ""), e.get("event")

    def short(v, n=110):
        return " ".join(str(v or "").split())[:n]

    def full(v):
        return " ".join(str(v or "").split())

    if ev == "spawn":
        return f"{pid} spawned: {e.get('role')} ({e.get('model')}) <- {e.get('parent') or 'you'}: {short(e.get('task'))}"
    if ev == "syscall":
        a = e.get("args") or {}
        arg = next((a[k] for k in ("command", "url", "path", "task", "query", "text", "key")
                    if a.get(k)), "")
        return f"{pid} -> {e.get('name')} {short(arg)}"
    if ev == "syscall_err":
        return f"{pid} x {e.get('name')}: {short(e.get('error'))}"
    if ev == "shell":
        return f"{pid}    exit {e.get('exit')}"
    if ev == "parallel":
        return f"{pid} parallel: {', '.join(e.get('children') or [])}"
    if ev == "verdict":  # in full: the council's reasoning is the point
        scores = " ".join(f"{h}={v}" for h, v in (e.get("scores") or {}).items())
        out = (f"COUNCIL on {pid} (round {e.get('round', 1)}): "
               f"{str(e.get('decision', '')).upper()} {scores}\n{full(e.get('summary'))}")
        for c in e.get("required_changes") or []:
            out += f"\n  - {full(c)}"
        return out
    if ev in ("llm_session", "llm_call"):
        return f"{pid}    ${e.get('cost_usd', 0):.4f}  (total ${e.get('spent_usd', 0):.4f})"
    if ev == "run_start":
        return f"run started, budget ${e.get('budget_usd')}"
    if ev == "run_end":
        return f"run ended: {e.get('status')}  ${e.get('spent_usd')}"
    if ev == "message":
        return f"{pid} -> {'board' if e.get('to') == 'all' else e.get('to')}: {full(e.get('text'))}"
    if ev == "question":
        return f"{pid} ASKS YOU: {full(e.get('text'))}"
    if ev == "answer":
        return (f"you answered: {full(e.get('text'))}" if e.get("answered")
                else "no answer in time; the agent decides")
    if ev == "memory_recall":
        return f"{pid}    recalled: {', '.join(k or '' for k in e.get('keys') or [])}"
    if ev == "memory_write":
        return f"{pid}    saved to memory: {e.get('key')}{' (pinned)' if e.get('pinned') else ''}"
    if ev in ("llm_tool_use",):
        return None
    return f"{pid} {ev} {short(json.dumps({k: v for k, v in e.items() if k not in ('ts', 'event', 'pid')}))}"


from .login import claude_cli, claude_signed_in  # noqa: E402  (re-exported)


def local_ip() -> str:
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("192.0.2.1", 9))  # no packet is sent; picks the outbound interface
            return s.getsockname()[0]
    except OSError:
        return "127.0.0.1"


# -- questions ------------------------------------------------------------------------------


def question_items(d: dict) -> list[dict]:
    """The question(s) an agent waits on, as [{"question", "options"}], from a goal's
    detail (structured `questions`, else the plain `question` text)."""
    items = []
    for q in d.get("questions") or []:
        if isinstance(q, dict) and str(q.get("question", "")).strip():
            opts = [str(o) for o in (q.get("options") or []) if str(o).strip()]
            items.append({"question": str(q["question"]), "options": opts})
    if not items and d.get("question"):
        items.append({"question": str(d["question"]), "options": []})
    return items


def resolve_answer(text: str, options: list[str]) -> str:
    """'2' picks the second option; anything else is the user's own words."""
    t = text.strip()
    if options and t.isdigit() and 1 <= int(t) <= len(options):
        return options[int(t) - 1]
    return text


def question_card(d: dict, asker: str, width: int, step: int = 0, g: dict | None = None,
                  gid: str | None = None) -> list:
    """The highlighted card for a waiting question: asker, text, numbered options."""
    g = g or GLYPHS_SAFE
    items = question_items(d)
    if not items:
        return []
    item = items[min(step, len(items) - 1)]
    head = f" ? {asker} asks you" + (f" \u00b7 goal {gid[:6]}" if gid and g is not GLYPHS_ASCII else
                                    f" - goal {gid[:6]}" if gid else "") + (f"  (question {step + 1} of {len(items)})" if len(items) > 1 else "")
    rows = [fit_segs([(head, "card")], width, "card")]
    for ln in wrap_segs([(item["question"], "card")], width - 2, first=[(" ", "card")], rest=[(" ", "card")]):
        rows.append(fit_segs(ln, width, "card"))
    for n, opt in enumerate(item["options"], 1):
        for k, ln in enumerate(wrap_segs([(opt, "card")], width - 8,
                                         first=[(f"  [{n}] ", "card")], rest=[("      ", "card")])):
            rows.append(fit_segs(ln, width, "card"))
    hint = (f" Type 1-{len(item['options'])} + Enter, or your own answer"
            if item["options"] else " Type your answer below and press Enter.")
    rows.append(fit_segs([(hint, "card")], width, "card"))
    return rows


# -- the console -----------------------------------------------------------------------------


class Frame:
    """One screen: `rows` (one list of segments per line, each exactly `width` wide)
    and the cursor position."""

    def __init__(self, rows, cursor, width):
        self.rows, self.cursor, self.width = rows, cursor, width

    def text(self) -> list[str]:
        return [seg_text(r) for r in self.rows]


HELP_LINES = [
    ("Type a goal and press Enter", "the agents plan it, do it, and the council reviews it"),
    ("A question card appears", "with that goal selected, type 1, 2 ... + Enter to pick an option, or your own answer"),
    ("Up / Down", "pick a goal (running goals and questions are at the top)"),
    ("Tab", "switch between the activity feed and the finished answer"),
    ("PgUp / PgDn, End", "scroll the right pane; End follows the live feed again"),
    ("F2, Ctrl-D or /debug", "detailed view: every internal event, as raw lines"),
    ("F3 or /fold", "show or fold the older Continue runs under a goal"),
    ("/reply TEXT", "follow up on the selected finished goal"),
    ("/continue [$]", "continue a run that stopped early, optionally with a new budget"),
    ("/good, /bad [why]", "rate the selected goal: the agents learn from it"),
    ("/cancel [id]", "stop the selected goal, or the goal with that id"),
    ("/login", "sign in to Claude (subscription backend)"),
    ("/quit, /q, /exit", "leave the console (agentd keeps running)"),
    ("Dashboard link", ("the header shows the address only. The access token is in "
                        "<home>/.aos/token (--home or $AOS_HOME, the folder agentd runs in): "
                        "`cat <home>/.aos/token`, then open http://HOST:PORT/?token=<it>")),
]


class Console:
    def __init__(self, api: Api, dashboard_url: str | None = None, token_file: str | None = None):
        self.api = api
        self.dashboard_url = dashboard_url
        self.state: dict = {"goals": []}
        self.sel = 0  # index into state["goals"] (the API's order, newest first)
        self.view = "activity"
        self.scroll = 0
        self.buf = ""
        self.token_file = token_file or "<home>/.aos/token"
        self.msg = ("Type a goal and press Enter.  /help for keys.  "
                    f"Dashboard token file: {self.token_file} (/help).")
        self.events: dict[str, list[dict]] = {}
        self.cursor: dict[str, int] = {}
        self.detail: dict = {}
        self.qdetail: dict = {}
        self.last_poll = 0.0
        self.signed_in = claude_signed_in()
        self.scr = None
        self.debug = False
        self.expand = False
        self.show_help = False
        self.list_top = 0
        self.q_answers: dict[str, list[str]] = {}
        self.glyphs = glyph_set()
        global _ELL
        _ELL = self.glyphs["ell"]
        self._attr_cache: dict = {}
        self._narr_cache: tuple | None = None
        self._first = True
        self.card: tuple | None = None  # (goal id, question items, step) of the card on screen

    # -- data -------------------------------------------------------------------

    def goal_id(self) -> str | None:
        goals = self.state.get("goals", [])
        return goals[self.sel]["id"] if goals and self.sel < len(goals) else None

    def selected_waiting_question(self) -> str | None:
        """The id of the SELECTED goal, if its agent is waiting for the user's answer.
        Number keys, typed answers and the 'answer <id>' prompt only ever go to this
        goal: with another goal selected, typing starts a new goal or command."""
        goals = self.state.get("goals", [])
        sel = self.goal_id()
        if sel and any(g["id"] == sel and g.get("question") for g in goals):
            return sel
        return None

    def waiting_question(self) -> str | None:
        """The id of ANY goal waiting for the user: the selected one first, else the
        first other. Only for the banner/header; answers use selected_waiting_question()."""
        return self.selected_waiting_question() or self.banner_question()

    def banner_question(self) -> str | None:
        """A goal (other than the selected one) that waits for an answer: it only gets
        a one-line banner, never the input line."""
        sel = self.goal_id()
        return next((g["id"] for g in self.state.get("goals", [])
                     if g.get("question") and g["id"] != sel), None)

    def entries(self) -> list[dict]:
        s = self.state
        return list_entries(s.get("goals", []), running_ids(s), getattr(self, "expand", False))

    def _get(self, path: str):
        """GET from agentd; everything it says is redacted before the console keeps it."""
        return redact(self.api.get(path), getattr(self.api, "token", ""))

    def poll(self) -> None:
        try:
            self.state = self._get("/api/state")
            # agentd knows, including sign-ins made from the dashboard.
            self.signed_in = self.state.get("claude_signed_in", self.signed_in)
            if self.msg.startswith("can't reach agentd"):
                self.msg = "Connected to agentd. Type a goal and press Enter."
            self.sel = min(self.sel, max(0, len(self.state["goals"]) - 1))
            if getattr(self, "_first", False):  # start on the top row: a question, else a running goal
                self._first = False
                order = nav_order(self.entries())
                if order:
                    self.sel = order[0]
            gid = self.goal_id()
            if gid:
                self.detail = self._get(f"/api/goals/{gid}")
                data = self._get(f"/api/goals/{gid}/events?after={self.cursor.get(gid, 0)}")
                self.events.setdefault(gid, []).extend(data["events"])
                self.cursor[gid] = data["next"]
            wq = self.banner_question()  # a question on another goal still needs its banner
            if wq and wq != gid:
                self.qdetail = self._get(f"/api/goals/{wq}")
            else:
                self.qdetail = {}
        except (urllib.error.URLError, OSError, ValueError) as e:
            self.msg = f"can't reach agentd at {self.api.base}: {e}"
        self.last_poll = time.time()

    def question_detail(self) -> dict:
        """The detail of the goal the input line answers (it may not be the selected one)."""
        wq = self.selected_waiting_question()
        for d in (self.detail, self.qdetail):
            if wq and d.get("id") == wq:
                return d
        g = next((x for x in self.state.get("goals", []) if x.get("id") == wq), None)
        return g or {}

    def command(self, text: str) -> bool:
        """Handle the input line. Returns False to quit."""
        if text in ("/quit", "/q", "/exit"):
            return False
        self.show_help = False
        if text == "/help":
            self.show_help = True
            self.msg = ("Enter: goal/answer | /reply TEXT | /continue [$] | /good, /bad [why]"
                        " | Up/Down | Tab | F2 /debug | /login | /cancel [id] | /quit")
        elif text == "/debug":
            self.toggle_debug()
        elif text in ("/expand", "/fold"):
            self.expand = not self.expand
            self.msg = "all Continue runs shown" if self.expand else "older Continue runs folded"
        elif text == "/login":
            self.login()
        elif text == "/cancel" or text.startswith("/cancel "):
            # /cancel = the selected goal; /cancel <id> = any goal (several can run at once)
            gid = text[8:].strip() or self.goal_id()
            if gid:
                self.api.post(f"/api/goals/{gid}/cancel")
                self.msg = f"cancel requested for {gid}"
        elif text.split() and text.split()[0] in ("/good", "/bad"):
            gid = self.goal_id()
            comment = text.split(maxsplit=1)[1] if len(text.split()) > 1 else ""
            try:
                self.api.post(f"/api/goals/{gid}/feedback",
                              {"rating": 1 if text.startswith("/good") else -1,
                               "comment": comment})
                self.msg = "thanks: the agents will learn from this"
            except urllib.error.HTTPError as e:
                self.msg = json.loads(e.read() or b"{}").get("error", str(e))
        elif text.startswith("/continue"):
            gid, arg = self.goal_id(), text[len("/continue"):].strip()
            try:
                body = {"budget": float(arg)} if arg else {}
                g = self.api.post(f"/api/goals/{gid}/continue", body)
                self.msg = f"continuing as {g['id']}"
                self.sel, self.view, self.scroll = 0, "activity", 0
            except ValueError:
                self.msg = "usage: /continue [budget in $]"
            except urllib.error.HTTPError as e:
                self.msg = json.loads(e.read() or b"{}").get("error", str(e))
        elif text.startswith("/reply"):
            gid, body = self.goal_id(), text[len("/reply"):].strip()
            if not gid or not body:
                self.msg = "pick a finished goal, then: /reply what you want next"
            else:
                try:
                    g = self.api.post("/api/goals", {"goal": body, "follow_up": gid})
                except urllib.error.HTTPError as e:
                    self.msg = json.loads(e.read() or b"{}").get("error", str(e))
                else:
                    self.msg = f"follow-up queued as {g['id']}"
                    self.sel, self.view, self.scroll = 0, "activity", 0
        elif text.startswith("/"):
            self.msg = f"unknown command {text}; /help"
        elif text.strip() and self.card:
            self.answer_card(text)
        elif text.strip() and self.selected_waiting_question():
            self.answer(text)
        elif text.strip():
            g = self.api.post("/api/goals", {"goal": text})
            self.msg = f"queued {g['id']}"
            self.sel, self.view, self.scroll = 0, "activity", 0
        self.poll()
        return True

    def answer_card(self, text: str) -> None:
        """Answer exactly the card that was last drawn (goal, question, step). If that
        goal no longer waits on that question, nothing is sent."""
        gid, items, step = self.card
        cur = next((x for x in self.state.get("goals", []) if x.get("id") == gid), None)
        same = bool(cur and cur.get("question"))
        for d in (self.detail, self.qdetail):
            if same and d.get("id") == gid and question_items(d) != items:
                same = False
        if not same or len(self.q_answers.get(gid, [])) != step:
            self.card = None
            self.msg = f"that question ({gid[:6]}) is no longer waiting: nothing was sent"
            return
        self.answer(text, gid, items)
        self.card = None

    def answer(self, text: str, gid: str | None = None, items: list | None = None) -> None:
        """Answer the waiting question: '2' picks option 2, anything else is free text.
        Several questions at once are answered one after the other."""
        gid = gid or self.selected_waiting_question()
        items = items if items is not None else question_items(self.question_detail())
        if len(items) <= 1:
            opts = items[0]["options"] if items else []
            self.api.post(f"/api/goals/{gid}/answer", {"text": resolve_answer(text, opts)})
            self.msg = f"answer sent to {gid}"
            return
        got = self.q_answers.setdefault(gid, [])
        got.append(resolve_answer(text, items[len(got)]["options"]))
        if len(got) < len(items):
            self.msg = f"answer saved; now question {len(got) + 1} of {len(items)}"
            return
        self.api.post(f"/api/goals/{gid}/answer", {"answers": got})
        self.q_answers.pop(gid, None)
        self.msg = f"answers sent to {gid}"

    def toggle_debug(self) -> None:
        self.debug = not self.debug
        self.scroll = 0
        self.msg = ("detailed view: every internal event is shown (F2 or /debug to switch back)"
                    if self.debug else "plain view: internal events are hidden (F2 or /debug for details)")

    def login(self) -> None:
        """Hand the terminal to `claude auth login`, then come back."""
        cli = claude_cli()
        if not cli:
            self.msg = "the claude CLI isn't installed"
            return
        curses.def_prog_mode()
        curses.endwin()
        print("\nSigning in to Claude. Follow the instructions: open the link on any "
              "device, approve, and paste the code here if asked.\n"
              "Can't copy the link from this screen? Press Ctrl-C, open the dashboard "
              "on another device and click 'Sign in to Claude' there instead.\n", flush=True)
        subprocess.call([cli, "auth", "login"])
        input("\nPress Enter to return to the console...")
        curses.reset_prog_mode()
        if self.scr is not None:
            self.scr.refresh()
        self.signed_in = claude_signed_in()
        self.msg = "signed in to Claude" if self.signed_in else "not signed in"

    # -- building the screen (pure: no curses) --------------------------------------

    def display_url(self) -> str:
        """scheme://host:port, never the token. $AOS_CONSOLE_DASHBOARD_HOST (e.g.
        'localhost') replaces the host; without it the address is as given."""
        url = safe_url(self.dashboard_url) or safe_url(self.api.base)
        host = os.environ.get("AOS_CONSOLE_DASHBOARD_HOST", "").strip()
        if host and not re.fullmatch(r"[A-Za-z0-9.\-]{1,253}", host):
            host = ""  # not a plain host name: ignored (it could carry a path or a token)
        if host and url:
            p = urlsplit(url)
            port = f":{p.port}" if p.port else ""
            return f"{p.scheme}://{host}{port}"
        return url.replace("//127.0.0.1", "//localhost")

    def activity_rows(self, gid: str, width: int) -> list[list]:
        evs = self.events.get(gid, [])
        key = (gid, len(evs), self.debug, width, id(self.glyphs))
        cached = getattr(self, "_narr_cache", None)
        if cached and cached[0] == key:
            return cached[1]
        rows = layout_activity(narrate(evs, self.debug, self.glyphs), width)
        self._narr_cache = (key, rows)
        return rows

    def answer_rows(self, d: dict, width: int) -> list[list]:
        g = self.glyphs
        rows: list[list] = []
        if d.get("error"):
            rows += wrap_segs([("ERROR: " + str(d["error"]), "err")], width)
            rows.append([])
        body = d.get("answer")
        if body:
            rows += render_markdown(body, width, g)
        else:
            rows.append([("(no answer yet)", "dim")])
        council = d.get("council")
        if council:
            word, style = DECISION_WORD.get(council.get("decision"), (str(council.get("decision")), "warn"))
            crit = council.get("critiques", [])
            hats = (" scores " + "/".join(str(c.get("score")) for c in crit) + " ("
                    + " ".join(str(c.get("hat")) for c in crit) + ")") if crit else ""
            rows += [[], [(g["h"] * min(width, 40), "dim")]]
            segs = [("Council: ", "bold"), (word, style)]
            if hats:
                segs.append((" \u00b7" + hats, "dim"))
            rows += wrap_segs(segs, width)
            if council.get("summary"):
                rows += wrap_segs([(squash(council["summary"]), "base")], width)
            for c in council.get("required_changes") or []:
                rows += wrap_segs([(squash(c), "base")], width, first=[(g["bullet"] + " ", "warn")],
                                  rest=[("  ", "base")])
        files = d.get("files") or []
        if files:
            rows += [[], [("Files from this goal", "bold")]]
            for f in files[:10]:
                rows.append([("  " + clip(str(f.get("path")), width - 2), "base")])
            if len(files) > 10:
                rows.append([(f"  {g['ell']} and {len(files) - 10} more (dashboard: Files)", "dim")])
        return rows

    def meta_rows(self, d: dict, width: int, now: float) -> list[list]:
        g = self.glyphs
        style, key = status_style(d)
        st = d.get("status", "?")
        parts = [(f"{g[key]} {STATUS_TEXT.get(st, st)}", style)]
        if d.get("question"):
            parts[0] = (f"{g['ask']} waiting for your answer", "ask")
        dim = lambda t: (" · " + t, "dim")  # noqa: E731
        budget = d.get("budget")
        parts.append(dim(f"{money(d.get('spent_usd'))}" + (f" of {money(budget)}" if budget else "")))
        if d.get("created"):
            parts.append(dim(f"created {rel_time(d['created'], now)}"))
        if d.get("finished") and d.get("started"):
            parts.append(dim(f"took {duration(d['finished'] - d['started'])}"))
        elif d.get("started") and st == "running":
            parts.append(dim(f"running for {duration(now - d['started'])}"))
        if d.get("follow_up"):
            parts.append(dim(f"continues {str(d['follow_up'])[:6]}"))
        if d.get("verdict"):
            parts.append(dim(f"council: {d['verdict']}"))
        if d.get("rating"):
            parts.append(dim("rated " + ("good" if d["rating"] > 0 else "bad")))
        if st == "paused":
            parts.append(dim(f"resumes {d['resume_at']}" if d.get("resume_at") else "retrying every 15 min"))
        return wrap_segs(parts, width)

    def detail_parts(self, width: int, now: float) -> tuple[list[list], list[list]]:
        """(fixed top rows, scrolling body rows) of the right pane."""
        d, gid = self.detail, self.goal_id()
        g = self.glyphs
        top: list[list] = []
        self.card = None  # set again below if a question card is drawn
        wq = self.selected_waiting_question()
        qd = self.question_detail() if wq else {}
        bq = self.banner_question()
        if self.show_help:
            body = [[("Keys and commands", "title")], []]
            for k, v in HELP_LINES:
                body += wrap_segs([(v, "base")], width, first=[(f"{k}: ", "bold")], rest=[("    ", "base")])
            body += [[], [("(any command or Esc closes this)", "dim")]]
            return [], body
        if not gid or not d or d.get("id") != gid:
            body = [[("No goal selected.", "bold")], [],
                    [("Type a goal below and press Enter.", "base")],
                    [("The agents plan it, do it, and the council reviews it.", "dim")]]
            return [], body
        for ln in wrap_segs([(squash(d.get("goal")), "title")], width)[:4]:
            top.append(ln)
        top += self.meta_rows(d, width, now)
        if wq and qd.get("question"):
            step = len(self.q_answers.get(wq, []))
            top += question_card(qd, qd.get("asked_by") or "an agent", width, step, g, wq)
            # the keys 1-3 / typed answers go to exactly the card that is on screen
            self.card = (wq, question_items(qd), step)
        elif bq:
            bd = self.qdetail if self.qdetail.get("id") == bq else \
                next((x for x in self.state.get("goals", []) if x.get("id") == bq), {})
            its = question_items(bd)
            q = squash(its[0]["question"]) if its else squash(bd.get("question"))
            ud = "Up/Down" if g is GLYPHS_ASCII else "↑↓"
            for ln in wrap_segs([(f"{g['ask']} {bq[:6]} is waiting for your answer: {q}  ({ud} to it)",
                                  "ask")], width)[:3]:
                top.append(ln)
            top.append([])
        top.append([(g["h"] * width, "dim")])
        if self.view == "answer":
            body = self.answer_rows(d, width)
        else:
            body = self.activity_rows(gid, width)
            if not body:
                body = [[("No activity yet.", "dim")]]
        return top, body

    def pane_lines(self, width: int) -> list[str]:
        """The right pane as plain text lines (kept for callers/tests that want text)."""
        top, body = self.detail_parts(width, time.time())
        return [seg_text(r) for r in top + body]

    def footer_rows(self, width: int) -> list:
        g = self.glyphs
        hints = [("Enter", "send"), ("↑↓" if g is not GLYPHS_ASCII else "Up/Dn", "goal"),
                 ("Tab", "answer/activity"), ("PgUp/Dn", "scroll"), ("F2", "debug"),
                 ("F3", "fold"), ("/help", ""), ("/quit", "")]
        segs: list = []
        for k, label in hints:
            part = [(f" {k} ", "key")] + ([(f" {label} ", "foot")] if label else [(" ", "foot")])
            if seg_width(segs) + seg_width(part) > width:
                break
            segs += part
        return fit_segs(segs, width, "foot")

    def prompt_text(self) -> tuple[str, str]:
        wq = self.selected_waiting_question()
        if wq:
            items = question_items(self.question_detail())
            step = len(self.q_answers.get(wq, []))
            opts = items[min(step, len(items) - 1)]["options"] if items else []
            hint = f" [1-{len(opts)}]" if opts else ""
            return f"answer {wq[:6]}{hint} > ", "ask"
        return "goal > ", "ok"

    def compose(self, h: int, w: int, now: float | None = None) -> Frame:
        """Build the whole screen as rows of (text, style) segments."""
        now = time.time() if now is None else now
        g = self.glyphs
        if h < 10 or w < 60:
            msg = "Make the terminal bigger (60x10 at least)."
            return Frame([fit_segs([(msg, "base")], w)] + [fit_segs([], w)] * (h - 1), (0, 0), w)
        rows: list[list] = [header_segs(self.state, self.signed_in, self.display_url(), w, now, g)]
        rows += notice_rows(self.state, w)
        body_top = len(rows)
        body_h = h - body_top - 3  # title row, rule row and content rows
        left_w = max(28, min(int(w * (0.47 if w >= 120 else 0.4)), w - 40))
        right_w = w - left_w - 1
        content_h = max(1, body_h - 2)

        entries = self.entries()
        by_id = {x["id"]: x for x in self.state.get("goals", []) if "id" in x}
        run = running_ids(self.state)
        order = nav_order(entries)
        sel_pos = next((n for n, e in enumerate(entries) if e["kind"] == "goal" and e["i"] == self.sel), 0)
        self.list_top = list_window(len(entries), sel_pos, self.list_top, content_h)
        shown = entries[self.list_top:self.list_top + content_h]
        ngoals = len(order)
        more_up = self.list_top > 0
        more_down = self.list_top + content_h < len(entries)
        ltitle = f" GOALS ({ngoals})" + (" ▲" if more_up and g is not GLYPHS_ASCII else "") + \
                 (" ▼" if more_down and g is not GLYPHS_ASCII else "")

        top, body = self.detail_parts(right_w - 2, now)
        top = top[:max(0, content_h - 3)]
        room = max(1, content_h - len(top))
        if self.view == "activity":
            maxs = max(0, len(body) - room)
            self.scroll = max(0, min(self.scroll, maxs))
            end = len(body) - self.scroll
            vis = body[max(0, end - room):end]
        else:
            maxs = max(0, len(body) - room)
            self.scroll = max(0, min(self.scroll, maxs))
            vis = body[self.scroll:self.scroll + room]
        tabs = [(" Activity ", "tab_on" if self.view == "activity" else "tab_off"),
                (" Answer ", "tab_on" if self.view == "answer" else "tab_off")]
        right_title = [(" ", "base")] + tabs + [("  Tab switches", "dim")]
        if self.debug:
            right_title.append(("   DETAILED VIEW (F2)", "warn"))
        if self.scroll:
            right_title.append((f"   scrolled {self.scroll} lines" +
                                (" (End follows)" if self.view == "activity" else ""), "dim"))
        sep = (g["v"], "dim")
        rows.append(fit_segs([(ltitle, "bold")], left_w) + [sep] + fit_segs(right_title, right_w))
        rows.append([(g["h"] * left_w, "dim"), (g["cross"], "dim"), (g["h"] * right_w, "dim")])
        right_rows = top + vis
        for y in range(content_h):
            if y < len(shown):
                e = shown[y]
                selected = e["kind"] == "goal" and e["i"] == self.sel
                left = goal_row_segs(e, left_w, now, g, selected, by_id, run)
            else:
                left = fit_segs([], left_w)
            right = fit_segs([(" ", "base")] + right_rows[y], right_w) if y < len(right_rows) else fit_segs([], right_w)
            rows.append(left + [sep] + right)
        rows.append(self.footer_rows(w))
        secret = getattr(self.api, "token", "") or ""
        rows.append(fit_segs([(" " + redact(self.msg, secret), "dim")], w))  # before any clipping
        prompt, pstyle = self.prompt_text()
        visible = redact(self.buf, secret)[-max(1, w - strw(prompt) - 3):]
        rows.append(fit_segs([(prompt, pstyle), (visible, "bold")], w))
        cursor = (len(rows) - 1, min(w - 1, strw(prompt) + strw(visible)))
        rows = [self._scrub(r) for r in rows]
        return Frame(rows, cursor, w)

    def _scrub(self, row):
        """Last line of defence: the access token never reaches the screen."""
        secret = getattr(self.api, "token", "") or ""
        out = [(redact(t, secret), s) for t, s in row]
        if out != list(row):  # keep the row exactly as wide as it was
            lack = seg_width(row) - seg_width(out)
            if lack > 0 and out:
                out.append((" " * lack, out[-1][1]))
        return out

    # -- painting ------------------------------------------------------------------

    def _init_colors(self) -> None:
        self._colors = False
        try:
            curses.start_color()
            self._colors = curses.has_colors()
            try:
                curses.use_default_colors()
                self._default = True
            except curses.error:
                self._default = False
        except curses.error:
            self._colors = False
        self._pairs: dict = {}

    def attr(self, style: str) -> int:
        if style in self._attr_cache:
            return self._attr_cache[style]
        a = curses.A_NORMAL
        if not getattr(self, "_colors", False):
            base = style[4:] if style.startswith("sel:") else style
            if style.startswith("sel"):
                a = curses.A_REVERSE
            else:
                kind = STYLE_FALLBACK.get(base)
                a = {"bold": curses.A_BOLD, "reverse": curses.A_REVERSE,
                     "dim": curses.A_DIM, None: curses.A_NORMAL}[kind]
        else:
            fg, bg, bold = style_colors(style)
            if not self._default:
                fg = 7 if fg == -1 else fg
                bg = 0 if bg == -1 else bg
            key = (fg, bg)
            if key not in self._pairs:
                n = len(self._pairs) + 1
                try:
                    curses.init_pair(n, fg, bg)
                    self._pairs[key] = n
                except curses.error:
                    self._pairs[key] = 0
            a = curses.color_pair(self._pairs[key]) | (curses.A_BOLD if bold else 0)
        self._attr_cache[style] = a
        return a

    def draw(self, scr) -> None:
        scr.erase()
        h, w = scr.getmaxyx()
        frame = self.compose(h, w)
        for y, row in enumerate(frame.rows[:h]):
            x = 0
            for text, style in row:
                try:
                    scr.addstr(y, x, text, self.attr(style))
                except curses.error:  # the bottom-right cell always "fails" after drawing
                    pass
                x += strw(text)
        try:
            scr.move(*frame.cursor)
        except curses.error:
            pass

    def move_selection(self, step: int) -> None:
        order = nav_order(self.entries())
        if not order:
            return
        pos = order.index(self.sel) if self.sel in order else 0
        self.sel = order[max(0, min(len(order) - 1, pos + step))]
        self.scroll = 0
        self.poll()

    def page(self) -> int:
        try:
            return max(5, (self.scr.getmaxyx()[0] if self.scr else 50) - 12)
        except Exception:  # noqa: BLE001
            return 15

    def handle_key(self, key) -> bool:
        """One keypress. Returns False to quit."""
        if key in ("\n", "\r", curses.KEY_ENTER):
            text, self.buf = self.buf.strip(), ""
            try:
                if not self.command(text):
                    return False
            except (urllib.error.URLError, OSError) as e:
                self.msg = f"agentd error: {e}"
        elif key in (curses.KEY_BACKSPACE, "\x7f", "\b"):
            self.buf = self.buf[:-1]
        elif key == curses.KEY_UP:
            self.move_selection(-1)
        elif key == curses.KEY_DOWN:
            self.move_selection(1)
        elif key == "\t":
            self.view = "answer" if self.view == "activity" else "activity"
            self.scroll = 0
        elif key == curses.KEY_PPAGE:
            self.scroll = self.scroll + self.page() if self.view == "activity" \
                else max(0, self.scroll - self.page())
        elif key == curses.KEY_NPAGE:
            self.scroll = max(0, self.scroll - self.page()) if self.view == "activity" \
                else self.scroll + self.page()
        elif key in (curses.KEY_END, "\x1b"):
            if key == "\x1b":
                self.show_help = False
            if self.view == "activity":
                self.scroll = 0
        elif key == curses.KEY_HOME and self.view == "answer":
            self.scroll = 0
        elif key in (curses.KEY_F2, "\x04"):  # F2 or Ctrl-D: detailed view
            self.toggle_debug()
        elif key == curses.KEY_F3:
            self.expand = not self.expand
        elif key == "\x15":  # Ctrl-U clears the line
            self.buf = ""
        elif isinstance(key, str) and key.isprintable():
            self.buf += key
        return True

    def loop(self, scr) -> None:
        self.scr = scr
        self._init_colors()
        curses.curs_set(1)
        scr.timeout(400)
        self.poll()
        while True:
            if time.time() - self.last_poll > 1.0:
                self.poll()
            self.draw(scr)
            try:
                key = scr.get_wch()
            except curses.error:
                continue
            if key == curses.KEY_RESIZE:
                continue
            if not self.handle_key(key):
                return


def duration(sec: float) -> str:
    sec = max(0, int(sec))
    if sec < 90:
        return f"{sec}s"
    if sec < 5400:
        return f"{round(sec / 60)}m"
    if sec < 172800:
        return f"{sec / 3600:.1f}h"
    return f"{sec // 86400}d"


def run_console(base: str, token: str, dashboard_url: str | None = None,
                token_file: str | None = None) -> None:
    locale.setlocale(locale.LC_ALL, "")
    curses.wrapper(Console(Api(base, token), dashboard_url, token_file).loop)
