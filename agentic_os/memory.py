"""Long-term memory shared by every agent and every goal.

Notes are appended to a JSONL file (newest note per key wins; forget/undo are logged events). Search ranks them by relevance (BM25 over the
key and the note, with light stemming), so a query doesn't need exact words. At
spawn the kernel puts the notes most relevant to an agent's task, and every pinned
note (standing facts such as the user's preferences), into the agent's brief, so
agents benefit from memory without having to think to search.

It is lexical, not semantic: "car" won't find "automobile". That keeps it local,
free and predictable; agents can still search with other words.
"""

from __future__ import annotations

import difflib
import json
import math
import re
import shutil
import threading
import time
from collections import Counter
from pathlib import Path

STOP = set("""a an and are as at be but by can do for from has have how i if in into is it
its me my no not of on or our so than that the their them then there these they this to
was we were what when where which who why will with you your about after all also any
just more most must only over should some such up use used using via""".split())


def stem(word: str) -> str:
    for suffix in ("ingly", "edly", "ing", "ies", "ied", "es", "ed", "ly", "s"):
        if word.endswith(suffix) and len(word) - len(suffix) >= 3:
            return word[: -len(suffix)] + ("y" if suffix in ("ies", "ied") else "")
    return word


def terms(text: str) -> list[str]:
    return [stem(w) for w in re.findall(r"[a-z0-9]+", text.lower()) if w not in STOP]


_PATH_LOCKS: dict[str, threading.RLock] = {}
_PATH_LOCKS_GUARD = threading.Lock()


def _path_lock(path: Path) -> threading.RLock:
    """One lock per memory file, so goals running in parallel (each kernel has its own
    Memory object) don't interleave read-modify-write cycles or the .bak snapshot."""
    key = str(Path(path).resolve())
    with _PATH_LOCKS_GUARD:
        return _PATH_LOCKS.setdefault(key, threading.RLock())


class MemoryProtected(Exception):
    """An agent tried to change a note only the user may change."""


class MemoryNotFound(Exception):
    """No such live (or retired) note."""


def norm_key(key: str) -> str:
    return " ".join(str(key).lower().split())


DECAY_HALF_LIFE_DAYS = 180.0
DECAY_FLOOR = 0.5


def age_factor(ts: float | None, now: float | None = None) -> float:
    """Search-score multiplier max(0.5, 0.5 ** (age_days / 180)); 1.0 without a ts."""
    if not ts:
        return 1.0
    age_days = max(0.0, ((now or time.time()) - ts) / 86400)
    return max(DECAY_FLOOR, 0.5 ** (age_days / DECAY_HALF_LIFE_DAYS))


class Memory:
    """File format: JSONL. Note lines {key, note, by, pinned, ts}; event lines
    {op: "forget"|"restore", key, ...}. The log is append-only: a newer note with the
    same normalised key supersedes the older (which stays on disk), forget retires the
    live note, restore brings the last retired one back. Notes without a key are
    always unique. Search decays the score of unpinned, non-aos notes by
    age_factor(); pinned and aos: notes are exempt."""

    def __init__(self, path: str | Path, builtin: list[dict] | None = None):
        self.path = Path(path)
        self.builtin = list(builtin or [])  # read-only notes that ship with the code
        self._lock = _path_lock(self.path)  # shared by every Memory on this file

    # -- log -----------------------------------------------------------------

    def _lines(self) -> list[dict]:
        if not self.path.exists():
            return []
        out = []
        for line in self.path.read_text().splitlines():
            try:
                e = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(e, dict):
                out.append(e)
        return out

    def _replay(self):
        """-> (live notes in log order, retired {nkey: [notes]}, all versions {nkey: [notes]})"""
        live: dict = {}
        retired: dict[str, list[dict]] = {}
        hist: dict[str, list[dict]] = {}
        pinned_keys: set[str] = set()
        for n, e in enumerate(self._lines()):
            op = e.get("op")
            if op == "forget":
                nk = norm_key(e.get("key", ""))
                old = live.pop(nk, None)
                if old is not None:
                    retired.setdefault(nk, []).append(
                        {**old, "retired_by": e.get("by"), "reason": e.get("reason", "")})
            elif op == "restore":
                nk = norm_key(e.get("key", ""))
                if retired.get(nk) and nk not in live:
                    r = retired[nk].pop()
                    r.pop("retired_by", None)
                    r.pop("reason", None)
                    live.pop(nk, None)
                    live[nk] = r
            elif "note" in e:
                nk = norm_key(e.get("key", ""))
                if not nk:
                    live[f"\0{n}"] = e  # keyless: unique
                    continue
                prev = live.pop(nk, None)  # re-insert so log order = newest last
                was_pinned = bool(prev and prev.get("pinned")) or nk in pinned_keys
                if was_pinned and not e.get("pinned") and not e.get("unpin"):
                    e = {**e, "pinned": True}  # pin carried forward: only an explicit unpin drops it
                if e.get("pinned"):
                    pinned_keys.add(nk)
                elif e.get("unpin"):
                    pinned_keys.discard(nk)
                live[nk] = e
                hist.setdefault(nk, []).append(e)
        return list(live.values()), retired, hist

    def _append(self, rec: dict) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        if self.path.exists() and self.path.stat().st_size and not any(
                self.path.parent.glob(self.path.name + ".bak-*")):
            shutil.copy2(self.path, self.path.with_name(f"{self.path.name}.bak-{int(time.time())}"))
        with self.path.open("a") as f:
            f.write(json.dumps(rec) + "\n")

    def _live_by_key(self, key: str) -> dict | None:
        nk = norm_key(key)
        for e in self._replay()[0]:
            if norm_key(e.get("key", "")) == nk:
                return e
        return None

    def _close(self, key: str) -> str:
        live, retired, _ = self._replay()
        keys = sorted({e.get("key", "") for e in live if e.get("key")})
        close = difflib.get_close_matches(key, keys, n=5, cutoff=0.4)
        close += [k for k in keys if norm_key(key) in norm_key(k) and k not in close]
        return f"No note with key '{key}'." + (
            f" Close keys: {', '.join(repr(k) for k in close[:5])}." if close else "")

    # -- write / forget / undo ----------------------------------------------

    def write(self, key: str, note: str, by: str, pinned: bool | None = None,
              by_user: bool = False) -> None:
        """Supersede the note under `key`. Rules (checks use the normalised key):
        - 'aos:' keys are the built-in manual: read-only for everyone, even by_user.
        - A pinned key (any earlier version pinned and never explicitly unpinned)
          can only be written with by_user=True. The pin is carried forward to the
          newest version; with by_user=True, pinned=None keeps it and pinned=False
          explicitly unpins (logged as "unpin": true)."""
        with self._lock:
            if norm_key(key).startswith("aos:"):
                raise MemoryProtected(f"'{key}' is part of the built-in manual; manual keys "
                                      "('aos:') are read-only for everyone and can't be changed.")
            cur = self._live_by_key(key)
            if cur is not None and cur.get("pinned") and not by_user:
                raise MemoryProtected(
                    f"'{key}' is pinned by the user; only the user can change it (dashboard).")
            rec = {"key": key, "note": note, "by": by, "pinned": bool(pinned),
                   "ts": round(time.time())}
            if by_user and pinned is False and cur is not None and cur.get("pinned"):
                rec["unpin"] = True
            elif by_user and pinned is None and cur is not None and cur.get("pinned"):
                rec["pinned"] = True
            self._append(rec)

    def forget(self, key: str, reason: str = "", by: str = "agent", pid=None) -> dict:
        """Retire the live note under `key` (history stays; see undo_forget)."""
        with self._lock:
            if norm_key(key).startswith("aos:"):
                raise MemoryProtected(f"'{key}' is part of the built-in manual and can't be forgotten; manual keys "
                                      "('aos:') are read-only for everyone.")
            cur = self._live_by_key(key)
            if cur is None:
                raise MemoryNotFound(self._close(key))
            if cur.get("pinned") and by != "user":
                raise MemoryProtected(
                    f"'{key}' is pinned by the user; only the user can change it (dashboard).")
            self._append({"op": "forget", "key": cur["key"], "reason": reason, "by": by,
                          "pid": pid, "ts": round(time.time())})
            return {"key": cur["key"], "note": cur["note"], "pinned": bool(cur.get("pinned")),
                    "by": cur.get("by"), "retired_by": by, "reason": reason}

    def undo_forget(self, key: str) -> dict:
        with self._lock:
            nk = norm_key(key)
            live, retired, _ = self._replay()
            if any(norm_key(e.get("key", "")) == nk for e in live):
                raise MemoryNotFound(f"'{key}' is live again; nothing to restore.")
            if not retired.get(nk):
                raise MemoryNotFound(f"Nothing retired under '{key}'.")
            self._append({"op": "restore", "key": key, "ts": round(time.time())})
            r = retired[nk][-1]
            return {k: v for k, v in r.items() if k not in ("retired_by", "reason")}

    def retired(self) -> list[dict]:
        return [n for lst in self._replay()[1].values() for n in lst]

    def history(self, key: str) -> list[dict]:
        return list(self._replay()[2].get(norm_key(key), []))

    def stats(self) -> dict:
        live, retired, hist = self._replay()
        return {"live": len(live), "retired": sum(map(len, retired.values())),
                "keys": sorted({e["key"] for e in live if e.get("key")}),
                "pinned": sorted({e["key"] for e in live if e.get("pinned") and e.get("key")}),
                "superseded": sum(len(v) for v in hist.values())
                              - sum(map(len, retired.values()))
                              - len([1 for e in live if norm_key(e.get("key", "")) in hist])}

    def entries(self) -> list[dict]:
        return list(self.builtin) + self._replay()[0]

    def search(self, query: str, k: int = 8, min_terms: int = 1) -> list[dict]:
        """The k notes most relevant to `query`, best first (BM25). A note must share
        at least `min_terms` distinct terms with the query."""
        entries = self.entries()
        q = set(terms(query))
        if not entries or not q:
            return []
        docs = [terms(f"{e.get('key', '')} {e.get('key', '')} {e['note']}") for e in entries]
        n, avg = len(docs), sum(map(len, docs)) / len(docs) or 1.0
        df = Counter(t for d in docs for t in set(d))
        scored = []
        for i, (e, d) in enumerate(zip(entries, docs)):
            tf, score = Counter(d), 0.0
            shared = q & tf.keys()
            if not shared or len(shared) < min(min_terms, len(q)):
                continue
            for t in shared:
                idf = math.log(1 + (n - df[t] + 0.5) / (df[t] + 0.5))
                score += idf * tf[t] * 2.2 / (tf[t] + 1.2 * (0.25 + 0.75 * len(d) / avg))
            if not e.get("pinned") and not e.get("builtin"):
                score *= age_factor(e.get("ts"))
            scored.append((score + i * 1e-9, e))  # ties: newer first
        # the built-in manual outranks user notes that also match
        scored.sort(key=lambda s: (bool(s[1].get("builtin")), s[0]), reverse=True)
        return [e for _, e in scored[:k]]

    def pinned(self, k: int = 10) -> list[dict]:
        """Built-in pins always, then the k most recent pins agents or users made."""
        own = [e for e in self.entries() if e.get("pinned") and not e.get("builtin")]
        return [e for e in self.builtin if e.get("pinned")] + own[-k:]

    def recall(self, task: str, k: int = 5) -> list[dict]:
        """Notes for an agent's brief: every pinned note, then the unpinned notes that
        share at least two terms with its task."""
        pins = self.pinned()
        words = set(terms(task))
        # Built-in topic notes match on their topic words: plain text search would pull
        # them into unrelated tasks through common words like "write" or "script".
        manual = [e for e in self.builtin if not e.get("pinned")
                  and words & set(terms(e.get("topics", "")))]
        manual.sort(key=lambda e: -len(words & set(terms(e.get("topics", "")))))
        related = [e for e in self.search(task, k + len(pins) + len(self.builtin), min_terms=2)
                   if not e.get("pinned") and not e.get("builtin")]
        return pins + manual[:3] + related[:k]


def format_notes(entries: list[dict]) -> str:
    return "\n".join(f"- [{e.get('key', '')}] {e['note']}" for e in entries)
