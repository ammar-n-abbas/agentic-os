"""Self-recovery policy for goals that stop for infrastructure reasons.

Claude's usage limit: a goal is parked ("paused", shown as waiting for the quota) and
resumed automatically after the reset, at most MAX_AUTO_RESUMES times, one goal at a
time (within max_parallel_goals). Pure functions, so the daemon hooks stay tiny and the
policy is testable. Resumes reuse Continue's mechanics: same goal budget, same approval
gates; nothing here relaxes a budget, an approval or the sandbox.
"""

from __future__ import annotations

MAX_AUTO_RESUMES = 3
NO_PROGRESS_USD = 0.001  # a resumed run that spent less than this made no progress
MIN_CALL_TURNS = 10  # a model call always gets at least this many turns (see turns_for_call)

RERUN_HINT = ("Open this goal in the dashboard and click Continue (pick a budget); it "
              "keeps its work and carries on from where it stopped.")


def turns_for_call(max_turns_per_agent: int, used: int = 0) -> int:
    """Turn allowance for ONE model call of an agent: a fresh allowance equal to the
    configured max_turns_per_agent, never more than that cap and (when the cap allows)
    never less than MIN_CALL_TURNS. `used` (turns spent in earlier calls) is ignored on
    purpose: the old code handed out only what was left of a running total, so a later
    round got 1 or 6 turns and died with "Reached maximum number of turns"."""
    cap = max(int(max_turns_per_agent), 1)
    return min(cap, max(cap, MIN_CALL_TURNS))


# Fail-closed: a tool call is an "external action" (leaves the machine, can't be undone).
# Each tool declares it where it is built: kernel.py (syscalls, desktop, browser),
# connectors.py (every connector tool is external). A goal that used an external action is
# never resumed automatically, and its review is always full. A tool with NO declaration
# (unknown connector, future tool, linkedin_comment) counts as external. Browser: pure
# navigation/reading is internal; clicking, typing, submitting, script, dialogs, drag are
# external. Desktop: screenshot/scroll are internal; click/type/key/drag are external.
DECLARED: dict[str, bool] = {}


def declare(name: str, external: bool) -> None:
    """Record that tool `name` is (or is not) an action outside this machine. Declaring the
    same name the other way round raises ValueError: a tool can't be both."""
    name, external = name.removeprefix("mcp__aos__"), bool(external)
    if DECLARED.setdefault(name, external) != external:
        raise ValueError(f"tool {name!r} is already declared "
                         f"{'external' if DECLARED[name] else 'internal'}")


def load_declarations() -> dict[str, bool]:
    """Import the modules that build tools so every declaration is registered (the daemon
    needs this without having built a Kernel). Safe to call again."""
    from . import connectors, kernel  # noqa: F401
    return DECLARED


def __getattr__(name):  # INTERNAL_TOOLS / EXTERNAL_TOOLS: old names, derived from DECLARED
    if name in ("INTERNAL_TOOLS", "EXTERNAL_TOOLS"):
        want = name == "EXTERNAL_TOOLS"
        return frozenset(n for n, e in load_declarations().items() if e is want)
    raise AttributeError(name)


def declare_specs(specs, external) -> list:
    """Declare every tool spec in `specs`. `external` is a bool, or a function name -> bool.
    The spec dicts themselves are not changed (the model API rejects unknown fields)."""
    for t in specs:
        declare(t["name"], external(t["name"]) if callable(external) else external)
    return specs


def browser_external(name: str) -> bool:
    """Browser: navigation, reading and screenshots are internal; the rest acts on a page.
    Judged from the declarations made in kernel.py; an undeclared browser tool is outside."""
    return DECLARED.get(name, True)


def is_declared(name: str) -> bool:
    return name.removeprefix("mcp__aos__") in DECLARED


def is_external_action(name: str, registry: dict | None = None) -> bool:
    """True unless the tool is declared internal. A server prefix (mcp__aos__send_message)
    is ignored so the same tool is judged the same under either spelling; any other
    prefix (mcp__claude_ai_*, another server) stays external. FAIL SAFE: a tool with no
    declaration in the registry (unknown connector, future tool) counts as external."""
    name = name.removeprefix("mcp__aos__")
    if name.startswith("mcp__"):
        return True
    reg = load_declarations() if registry is None else registry
    return bool(reg.get(name, True))


def no_progress(spent_now: float, spent_at_resume: float | None) -> bool:
    """True when a resumed run hit the limit again without spending anything new."""
    return spent_at_resume is not None and spent_now - spent_at_resume < NO_PROGRESS_USD


def give_up_reason(resumed: int, enabled: bool, external=()) -> str | None:
    """Why this goal must NOT be parked again (None = it may wait for the reset)."""
    if external:
        return ("Claude's usage limit was reached after this goal used "
                f"{', '.join(sorted(set(external)))} (an action outside this machine), so it "
                "is not resumed automatically: it could repeat that action. " + RERUN_HINT)
    if not enabled:
        return ("Claude's usage limit was reached and the setting 'Resume goals "
                "automatically after a usage limit' is off. " + RERUN_HINT)
    if resumed >= MAX_AUTO_RESUMES:
        return (f"Claude's usage limit was reached again after {resumed} automatic "
                f"resumes, so Agentic OS stopped retrying. " + RERUN_HINT)
    return None


def free_slots(max_parallel: int, running: int, released: int) -> int:
    """How many parked goals may be released now: the parallel cap minus the goals that
    run or are already released and waiting to start, so they never all start at once."""
    return max(0, max_parallel - running - released)


def pick_due(parked: list, now: float, slots: int) -> list:
    """Parked goals (objects with resume_ts and created) whose reset time passed, oldest
    first, at most `slots` of them."""
    due = sorted((g for g in parked if (g.resume_ts or 0) <= now), key=lambda g: g.created)
    return due[:max(0, slots)]


def log_entry(at_iso: str, event: str, reason: str) -> dict:
    return {"at": at_iso, "event": event, "reason": reason}
