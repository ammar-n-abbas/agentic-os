"""Evidence block: a strict, kernel-checkable summary at the end of a report.

Grammar (the block must be the LAST section of the report):

    ## Evidence
    DELIVERABLE: <relative path>|none
    CLAIM c1: text
    RAN c1: `command` -> exit 0
    NOT VERIFIED c2: text
"""

from __future__ import annotations

import hashlib
import os
import posixpath
import re
import shlex
from dataclasses import dataclass, field
from pathlib import Path

HEADING = "## Evidence"
MAX_HASH_FILES = 500

_CLAIM = re.compile(r"^CLAIM (c\d+): (\S.*)$")
_RAN = re.compile(r"^RAN (c\d+): `(.+)` (?:->|→|=>) exit:? ?(-?\d+)$")
_NV = re.compile(r"^NOT VERIFIED (c\d+): (\S.*)$")
_DELIV = re.compile(r"^DELIVERABLE: (\S.*)$")


@dataclass
class Evidence:
    present: bool = False
    valid: bool = False
    error: str = ""
    deliverable: str | None = None  # relpath, or None for "none"
    claims: dict = field(default_factory=dict)  # id -> text
    ran: list = field(default_factory=list)  # (id, command, exit)
    not_verified: dict = field(default_factory=dict)  # id -> text


_SEG = re.compile(r"^[A-Za-z0-9._-]+$")
MAX_CLAIMS = 12
MAX_TEXT = 300


def _bad_path(p: str) -> str:
    """Relpath grammar: '/'-separated segments of [A-Za-z0-9._-]+, no '.'/'..' segment,
    not absolute, not empty, <= 200 chars. Anything else (incl. the workspace root) is bad."""
    if not isinstance(p, str) or not p.strip("/ \t"):
        return "DELIVERABLE must name a path inside the workspace, not empty or the root"
    if p.startswith(("/", "~")) or re.match(r"^[A-Za-z]:[\\/]", p) or "\\" in p:
        return f"DELIVERABLE must be a relative workspace path, got {p!r}"
    if len(p) > 200:
        return "DELIVERABLE path is longer than 200 characters"
    segs = p.rstrip("/").split("/") if p.endswith("/") else p.split("/")
    if ".." in segs:
        return f"DELIVERABLE must not contain '..': {p!r}"
    if "." in segs:
        return f"DELIVERABLE must not contain a '.' segment or be the workspace root: {p!r}"
    if not all(_SEG.match(x) for x in segs):
        return (f"DELIVERABLE {p[:80]!r} has an illegal character or empty segment "
                "(allowed: A-Z a-z 0-9 . _ - separated by '/')")
    return ""


_BULLET = re.compile(r"^(?:[-*+•]|\d+[.)])\s+")
_FENCE = re.compile(r"^(```|~~~)\w*$")
WORKSPACE_PREFIX = "/workspace/"


def _clean_line(ln: str) -> str:
    """Harmless markdown dressing around a line: bullets, **bold** labels."""
    ln = ln.strip()
    ln = _BULLET.sub("", ln)
    if ln.startswith(("**", "__")):
        ln = ln.replace("**", "").replace("__", "")
    return ln.strip()


def _clean_path(val: str) -> str:
    """`path` in backticks / **bold** / the sandbox's own /workspace/ prefix -> relpath."""
    val = val.strip().strip("`*").strip()
    val = val.removeprefix(WORKSPACE_PREFIX)
    return val


def parse_evidence(report: str) -> Evidence:
    report = (report or "").replace("\r\n", "\n").replace("\r", "\n")
    idx = [m.start() for m in re.finditer(r"(?m)^## Evidence[ \t]*$", report)]
    if not idx:
        return Evidence()
    ev = Evidence(present=True)
    if len(idx) > 1:
        ev.error = "more than one '## Evidence' heading"
        return ev
    lines = report[idx[0]:].splitlines()[1:]
    lines = [_clean_line(ln) for ln in lines]
    lines = [ln for ln in lines if not _FENCE.match(ln)]
    while lines and not lines[-1]:
        lines.pop()
    seen_deliv = False
    for ln in lines:
        if not ln:
            continue
        if ln.startswith("#"):
            ev.error = "the Evidence block must be the last section (found another heading)"
            return ev
        if (m := _DELIV.match(ln)):
            if seen_deliv:
                ev.error = "DELIVERABLE given twice"
                return ev
            seen_deliv = True
            val = _clean_path(m.group(1))
            if val.lower() != "none":
                if (why := _bad_path(val)):
                    ev.error = why
                    return ev
                ev.deliverable = val
        elif (m := _CLAIM.match(ln)):
            if m.group(1) in ev.claims:
                ev.error = f"duplicate claim id {m.group(1)}"
                return ev
            if len(m.group(2)) > MAX_TEXT:
                ev.error = f"claim {m.group(1)} is longer than {MAX_TEXT} characters"
                return ev
            if len(ev.claims) >= MAX_CLAIMS:
                ev.error = f"more than {MAX_CLAIMS} claims"
                return ev
            ev.claims[m.group(1)] = m.group(2)
        elif (m := _RAN.match(ln)):
            if m.group(1) not in ev.claims:
                ev.error = f"RAN refers to unknown claim id {m.group(1)}"
                return ev
            if len(m.group(2)) > MAX_TEXT or "`" in m.group(2):
                ev.error = (f"RAN {m.group(1)} command must be 1-{MAX_TEXT} chars "
                            "and contain no backtick")
                return ev
            ev.ran.append((m.group(1), m.group(2), int(m.group(3))))
        elif (m := _NV.match(ln)):
            if m.group(1) not in ev.claims:
                # An honest "not verified" about an id with no CLAIM line (the kernel's own
                # fix prompt shows exactly this shape): the line itself becomes the claim.
                if len(ev.claims) >= MAX_CLAIMS:
                    ev.error = f"more than {MAX_CLAIMS} claims"
                    return ev
                ev.claims[m.group(1)] = m.group(2)
            if m.group(1) in ev.not_verified:
                ev.error = f"NOT VERIFIED given twice for {m.group(1)}"
                return ev
            if len(m.group(2)) > MAX_TEXT:
                ev.error = f"NOT VERIFIED {m.group(1)} is longer than {MAX_TEXT} characters"
                return ev
            ev.not_verified[m.group(1)] = m.group(2)
        else:
            ev.error = (f"unparseable line in the Evidence block: {ln[:80]!r}; expected "
                        "DELIVERABLE:, CLAIM cN:, RAN cN: `cmd` -> exit N, or NOT VERIFIED cN:")
            return ev
    if not seen_deliv:
        ev.error = "missing the 'DELIVERABLE: <relpath>|none' line"
        return ev
    if not ev.claims:
        ev.error = f"the block needs 1 to {MAX_CLAIMS} CLAIM lines"
        return ev
    ran_ids = {c for c, _, _ in ev.ran}
    for cid in ev.claims:
        if cid in ran_ids and cid in ev.not_verified:
            ev.error = f"claim {cid} has both RAN and NOT VERIFIED lines; use one or the other"
            return ev
        if cid not in ran_ids and cid not in ev.not_verified:
            ev.error = f"claim {cid} needs at least one RAN line or one NOT VERIFIED line"
            return ev
    ev.valid = True
    return ev


def _file_sha(p: Path) -> str:
    h = hashlib.sha256()
    with p.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _has_symlink_component(base: Path, relpath: str) -> bool:
    cur = base
    for seg in relpath.strip("/").split("/"):
        cur = cur / seg
        if cur.is_symlink():
            return True
    return False


def sha256_path(root, relpath: str) -> str | None:
    """sha256 of a file, or of a directory's sorted 'relpath:sha256' lines.

    Symlink policy: symlinks are NEVER followed. Inside a directory they are skipped
    (neither hashed nor read); a deliverable that is, or sits under, a symlink fails
    closed (None). More than 500 files -> None, and the walk stops as soon as the cap is hit.
    """
    base = Path(root).resolve()
    if _bad_path(relpath) or _has_symlink_component(base, relpath):
        return None
    p = base / relpath.rstrip("/")
    if p.is_file():
        return _file_sha(p)
    if not p.is_dir():
        return None
    lines, n = [], 0
    for dp, dns, fns in os.walk(p, followlinks=False):
        dns[:] = sorted(d for d in dns if not (Path(dp) / d).is_symlink())
        for fn in sorted(fns):
            f = Path(dp) / fn
            if f.is_symlink() or not f.is_file():
                continue
            n += 1
            if n > MAX_HASH_FILES:
                return None
            lines.append(f"{f.relative_to(p).as_posix()}:{_file_sha(f)}")
    return hashlib.sha256("\n".join(sorted(lines)).encode()).hexdigest()


def _norm(base: Path, cwd: str, tok: str) -> str | None:
    """Workspace-relative normal form of a path token, or None if outside the workspace."""
    if not tok or "$" in tok or "*" in tok:
        return None
    if tok.startswith("/"):
        full = posixpath.normpath(tok)
        b = base.as_posix().rstrip("/")
        if full == b or not full.startswith(b + "/"):
            return None
        return full[len(b) + 1:]
    full = posixpath.normpath(posixpath.join(cwd, tok))
    if full == "." or full.startswith(".."):
        return None
    return full


_SEP = {";", "&&", "||", "|", "&", "|&"}


_HEREDOC = re.compile(r"(?<!<)<<(?!<)-?\s*(['\"]?)([A-Za-z_][\w]*)\1")


def _strip_heredoc_bodies(cmd: str) -> str:
    """Drop heredoc bodies (they are data, often with apostrophes that break the lexer and
    made a file written with `cat > f <<'EOF'` look unwritten). Keeps the command lines."""
    out, delim = [], None
    for ln in cmd.split("\n"):
        if delim is not None:
            if ln.strip() == delim:
                delim = None
            continue
        out.append(ln)
        if (m := _HEREDOC.search(ln)):
            delim = m.group(2)
    return "\n".join(out)


def shell_written_paths(base: Path, cmd: str) -> set[str]:
    """Paths a shell command writes: redirect targets, `tee` args, cp/mv destination.

    A leading `cd <dir> &&` (or `;`) changes the directory for later segments; other
    constructs (subshells, $VARS, globs, eval, heredoc bodies) are not understood and count
    as no write (fail closed). Reading commands never count.
    """
    cmd = _strip_heredoc_bodies(cmd).replace("\n", " ; ")
    try:
        lex = shlex.shlex(cmd, posix=True, punctuation_chars=True)
        lex.whitespace_split = True
        toks = list(lex)
    except ValueError:
        return set()
    segs, cur = [], []
    for t in toks:
        if t in _SEP:
            segs.append(cur)
            cur = []
        else:
            cur.append(t)
    segs.append(cur)
    out: set[str] = set()
    cwd = "."
    for seg in segs:
        args, targets, i = [], [], 0
        while i < len(seg):
            t = seg[i]
            if re.fullmatch(r"\d*>>?|>\||&>>?", t) or t in {">", ">>"}:
                if i + 1 < len(seg):
                    targets.append(seg[i + 1])
                i += 2
                continue
            if t in {"<", "<<", "<<<"} or t.endswith(("<", "<<")):
                i += 2
                continue
            args.append(t)
            i += 1
        while args and re.match(r"^[A-Za-z_]\w*=", args[0]):
            args.pop(0)
        if args and args[0] == "cd" and len(args) == 2:
            nxt = _norm(base, cwd, args[1])
            cwd = nxt if nxt is not None else cwd
            continue
        if args:
            name = posixpath.basename(args[0])
            opts_end = [a for a in args[1:] if not a.startswith("-")]
            if name == "tee":
                targets += opts_end
            elif name in ("cp", "mv") and len(opts_end) >= 2:
                targets.append(opts_end[-1])
        for t in targets:
            n = _norm(base, cwd, t)
            if n:
                out.add(n)
    return out


def deliverable_ok(root, relpath: str, files_written, shell_cmds) -> tuple[bool, str]:
    base = Path(root).resolve()
    if (why := _bad_path(relpath)):
        return False, why
    rel = posixpath.normpath(relpath.rstrip("/"))
    if rel == "." or rel.startswith(".."):
        return False, "deliverable is not a path inside the workspace"
    p = (base / rel).resolve()
    if p == base or base not in p.parents:
        return False, "deliverable escapes the workspace"
    if not p.exists():
        return False, f"deliverable {relpath!r} does not exist"

    def hit(w: str) -> bool:
        return w == rel or w.startswith(rel + "/")

    written = {posixpath.normpath(str(w).rstrip("/")).removeprefix("./") for w in files_written}
    if any(hit(w) for w in written):
        return True, "recorded write"
    for c in shell_cmds:
        if any(hit(w) for w in shell_written_paths(base, c)):
            return True, "written by a shell command"
    return False, f"deliverable {relpath!r} exists but this agent never wrote it"
