"""Subscription backend: each agent is a Claude Agent SDK session.

Runs on your Claude Code login, so usage counts against your Claude plan, not
API credits. Personal use only: Anthropic doesn't allow apps to offer claude.ai
logins to other users. To share Agentic OS, use the API backend.

The kernel stays in charge. Agents see only the kernel's syscalls, served
in-process over MCP as mcp__aos__*, and every call goes through Kernel.syscall,
which checks permissions and writes the audit log. That is enforced in layers,
because a Claude login also brings the account's claude.ai connectors (Docs,
...) and account context that the SDK doesn't switch off by itself:

1. allowed_tools is an explicit list of the mcp__aos__* tools this process may
   use (structured() calls: none), at every SDK call site.
2. tools=[] (no built-in Bash/Edit/...), setting_sources=[] (no ~/.claude
   settings, hooks or CLAUDE.md), strict_mcp_config=True (only the MCP servers
   passed here), mcp_servers={} for structured(), env
   ENABLE_CLAUDEAI_MCP_SERVERS=false, disallowed_tools=[mcp__claude_ai_*], and
   permission_mode="dontAsk" (anything not pre-approved is denied).
3. Fail closed on evidence: the session's init message lists the tools the CLI
   actually loaded. If that list holds anything outside the allow-list, the run stops
   with RunHalted and a 'tool_leak' audit record (agents only; the council/reflector
   structured() path logs the same record but raises StructuredOutputError, so review
   degrades to "unavailable" instead of halting every goal). A non-aos MCP server entry, or an
   init message/tools list that is missing or oddly shaped, is only an audit warning
   ('mcp_server_seen' / 'init_unreadable'): layers 1-2 already deny use of it, and a
   false halt would stop every goal.

What can't be checked offline: whether the account-context block (user email)
that Claude Code adds is suppressed by these settings. It is not a tool, so
layer 3 can't see it; test with a live login.
"""

from __future__ import annotations

import asyncio
import base64
import json
from typing import TYPE_CHECKING

from claude_agent_sdk import (
    AssistantMessage,
    ClaudeAgentOptions,
    ResultMessage,
    SystemMessage,
    ToolUseBlock,
    create_sdk_mcp_server,
    query,
    tool,
)

from . import recovery
from .config import TIERS
from .council import StructuredOutputError
from .llm import Backend, BudgetExceeded, RunHalted, UsageLimitHit
from .usage_limit import is_usage_limit

if TYPE_CHECKING:
    from .kernel import Kernel, Process

SERVER = "aos"
PREFIX = f"mcp__{SERVER}__"

# Passed to the CLI as an env var. The variable name is present in the bundled
# CLI (v0.2.190, message "claude.ai connectors disabled ... ENABLE_CLAUDEAI_MCP_SERVERS");
# that "false" is the value that disables them is UNCONFIRMED, hence layer 3.
LOCKDOWN_ENV = {"MCP_TOOL_TIMEOUT": "3600000", "ENABLE_CLAUDEAI_MCP_SERVERS": "false"}
# Glob support in --disallowedTools is UNCONFIRMED; the init check is the real guard.
DISALLOWED = ["mcp__claude_ai_*"]
# The CLI's synthetic tool that carries output_format JSON back. The SDK only passes
# the schema (--json-schema, subprocess_cli.py:820-829); the tool name appears in the
# bundled CLI binary next to its JSON-schema validator strings, but that the init
# `tools` list reports it is UNCONFIRMED (needs a live login). It runs nothing, so it
# is allowed in structured() only. With tools=[] no built-in is expected; if structured
# calls halt with a tool_leak on a live login, look at the audit 'tools' list FIRST and
# extend this explicitly if the extra entry is a harmless synthetic tool.
STRUCTURED_TOOL = "StructuredOutput"

# The model may need a turn for the StructuredOutput tool call plus one to fix a schema
# rejection; 3 was hit in practice ("Reached maximum number of turns (3)").
STRUCTURED_MAX_TURNS = 5

STRUCTURED_RETRY = ("\n\nYour previous reply was empty or not valid JSON. Reply with ONLY "
                    "one JSON object matching the required schema: no prose, no code fences.")


def check_init(msg: SystemMessage, allowed: list[str], audit, pid: str,
               halt: bool = True) -> None:
    """Fail closed, but only on evidence: halt when the init message's `tools` list holds
    a tool outside `allowed` (the aos tools, plus StructuredOutput in structured()).

    NOT a halt (nobody could test this against a live login before install, and a false
    positive would stop every goal): a missing/odd-shaped init or tools list -> audit
    'init_unreadable' warning and carry on; a non-aos MCP server entry, whatever its
    status -> audit 'mcp_server_seen' warning. Those cannot be used anyway: allowed_tools
    + permission_mode=dontAsk + strict_mcp_config deny everything not pre-approved."""
    data = msg.data if isinstance(getattr(msg, "data", None), dict) else None
    servers = data.get("mcp_servers") if data is not None else None
    if isinstance(servers, list):
        other = [(srv.get("name"), srv.get("status")) if isinstance(srv, dict) else (str(srv), None)
                 for srv in servers]
        other = [f"{n} ({st})" for n, st in other if n != SERVER]
        if other:
            audit.log("mcp_server_seen", pid=pid, servers=other)
    tools = data.get("tools") if data is not None else None
    if not isinstance(tools, list):
        audit.log("init_unreadable", pid=pid, why="init message or its tools list missing "
                  "or in an unexpected shape; continuing on the allowed_tools/dontAsk lockdown")
    else:
        bad = sorted(str(t) for t in tools if t not in allowed)
        if bad:
            audit.log("tool_leak", pid=pid, tools=bad)
            if not halt:
                # structured() path (council hats, reflector): an unexpected synthetic
                # tool name must not halt every goal at review time; degrade instead.
                raise StructuredOutputError(
                    f"{pid}: unexpected tools in the init list, call discarded: "
                    + ", ".join(bad))
            raise RunHalted("Stopped: Claude exposed tools outside Agentic OS: "
                            + ", ".join(bad) + ". Nothing was run. Check the Claude login's "
                            "connectors (claude.ai settings) or update Agentic OS. If this "
                            "repeats on every goal, use Settings > Roll back the last upgrade.")


def mcp_content(output) -> list:
    """Kernel syscall output -> MCP tool result content."""
    images = getattr(output, "images", None)
    if not images:
        return [{"type": "text", "text": str(output)}]
    return [{"type": "text", "text": output.text}] + [
        {"type": "image", "data": base64.standard_b64encode(png).decode(),
         "mimeType": "image/png"} for png in images]


class SubscriptionBackend(Backend):
    name = "subscription"

    def __init__(self, max_cost_usd: float, audit):
        super().__init__(max_cost_usd, audit)
        self.halted: RunHalted | None = None

    # -- helpers ------------------------------------------------------------

    def _options(self, *, tier_name: str, system: str, **extra) -> ClaudeAgentOptions:
        tier = TIERS[tier_name]
        return ClaudeAgentOptions(
            model=tier.cc_model,
            effort=tier.effort,
            system_prompt=system,
            tools=[],  # no built-in Claude Code tools (Bash, Edit, Read, ...)
            setting_sources=[],  # don't load ~/.claude settings, hooks or CLAUDE.md
            permission_mode="dontAsk",  # anything not pre-approved is denied
            max_budget_usd=max(self.remaining_usd, 0.01),
            # delegate / delegate_parallel block until the subordinates finish.
            env=dict(LOCKDOWN_ENV),
            strict_mcp_config=True,  # only the MCP servers passed in mcp_servers
            disallowed_tools=list(DISALLOWED),
            **extra,
        )

    def _record(self, pid: str, result: ResultMessage, kind: str,
                tier_name: str | None = None) -> None:
        # Two figures are logged: sdk_cost_usd (the Claude Code SDK's total_cost_usd, which
        # uses its own price table and prices cache writes/thinking itself) and
        # token_cost_usd (our estimate from the token counts at config.TIERS list prices).
        # The BUDGET uses the HIGHER of the two (cost_usd), so it is never lower than before.
        sdk_cost = result.total_cost_usd or 0.0
        usage = getattr(result, "usage", None)
        role = self.role_of(pid)
        tier = TIERS.get(tier_name or role or "")
        token_cost = self.token_cost_usd(tier, usage)
        cost = max(sdk_cost, token_cost)
        self.add_cost(cost)
        mu = getattr(result, "model_usage", None)
        self.audit.log(kind, pid=pid, subtype=result.subtype, turns=result.num_turns,
                       cost_usd=round(cost, 6), sdk_cost_usd=round(sdk_cost, 6),
                       token_cost_usd=round(token_cost, 6), budget_figure="max(sdk,token)",
                       model_usage=mu if isinstance(mu, dict) else None,
                       spent_usd=round(self.spent_usd, 6),
                       is_error=result.is_error, role=self.role_of(pid),
                       **self.usage_fields(getattr(result, "usage", None)))

    def _run_session(self, session):
        """Run one SDK session; a usage-limit error becomes UsageLimitHit."""
        try:
            return asyncio.run(session())
        except RunHalted:
            raise
        except Exception as e:
            if is_usage_limit(str(e)):
                self.audit.log("usage_limit", error=str(e)[:300])
                raise UsageLimitHit(str(e)) from e
            raise

    def _raise_if_usage_limit(self, result) -> None:
        text = " ".join([str(result.result or ""), *map(str, result.errors or [])])
        if is_usage_limit(text):
            self.audit.log("usage_limit", error=text[:300])
            raise UsageLimitHit(text.strip()[:300])

    def _mcp_tools(self, kernel: Kernel, proc: Process) -> list:
        tools = []
        for spec in kernel.tools_for(proc):
            tools.append(tool(spec["name"], spec["description"], spec["input_schema"])(
                self._handler(kernel, proc, spec["name"])))
        return tools

    def _handler(self, kernel: Kernel, proc: Process, name: str):
        async def handle(args: dict) -> dict:
            try:
                # Off the event loop: delegate/review start sessions of their own.
                text, is_error = await asyncio.to_thread(kernel.syscall, proc, name, args)
            except RunHalted as e:
                self.halted = e
                text, is_error = f"Error: {e}. Stop now and report what you have.", True
            out: dict = {"content": mcp_content(text)}
            if is_error:
                out["is_error"] = True
            return out
        return handle

    # -- Backend interface ----------------------------------------------------

    def run_agent(self, kernel: Kernel, proc: Process, message: str) -> str:
        self.check_budget()
        self.note_role(proc.pid, proc.role)
        # Each call gets a fresh allowance: handing out only what was left of a running
        # total gave later revise rounds / continuations 1 or 6 turns and they died.
        remaining_turns = recovery.turns_for_call(kernel.limits.max_turns_per_agent, proc.turns)
        self.audit.log("turn_allowance", pid=proc.pid, role=proc.role,
                       max_turns=remaining_turns, granted=remaining_turns, used_before=proc.turns)

        tools = self._mcp_tools(kernel, proc)
        options = self._options(
            tier_name=proc.role,
            system=kernel.system_prompt(proc),
            mcp_servers={SERVER: create_sdk_mcp_server(name=SERVER, tools=tools)},
            allowed_tools=[f"{PREFIX}{t.name}" for t in tools],
            cwd=str(kernel.root),
            max_turns=remaining_turns,
            resume=proc.session_id,  # revise rounds continue the same conversation
        )

        allowed = options.allowed_tools

        async def session() -> ResultMessage | None:
            final = None
            seen_init = False
            async for msg in query(prompt=message, options=options):
                if isinstance(msg, SystemMessage) and msg.subtype == "init":
                    check_init(msg, allowed, self.audit, proc.pid)
                    seen_init = True
                elif isinstance(msg, AssistantMessage):
                    if not seen_init:  # no init frame: warn (audit) and carry on
                        check_init(SystemMessage("init", {}), allowed, self.audit, proc.pid)
                        seen_init = True
                    for block in msg.content:
                        if isinstance(block, ToolUseBlock):
                            self.audit.log("llm_tool_use", pid=proc.pid, model=msg.model,
                                           name=block.name.removeprefix(f"mcp__{SERVER}__"))
                elif isinstance(msg, ResultMessage):
                    final = msg
            return final

        result = self._run_session(session)
        if self.halted:
            raise self.halted
        if result is None:
            proc.status = "failed"
            return f"[{proc.pid} stopped: the session ended without a result]"

        proc.session_id = result.session_id
        proc.turns += result.num_turns
        self._record(proc.pid, result, "llm_session")

        if result.is_error:
            self._raise_if_usage_limit(result)
            proc.status = "failed"
            detail = "; ".join(result.errors or []) or result.subtype
            if result.subtype == "error_max_budget_usd":
                raise BudgetExceeded(f"run budget of ${self.max_cost_usd:.2f} exhausted")
            return f"[{proc.pid} stopped: {detail}]"
        proc.status = "done"
        return result.result or ""

    def _structured_once(self, pid: str, prompt: str, options: ClaudeAgentOptions):
        allowed = options.allowed_tools

        async def session() -> ResultMessage | None:
            final = None
            seen_init = False
            async for msg in query(prompt=prompt, options=options):
                if isinstance(msg, SystemMessage) and msg.subtype == "init":
                    check_init(msg, allowed, self.audit, pid, halt=False)
                    seen_init = True
                elif isinstance(msg, AssistantMessage) and not seen_init:
                    check_init(SystemMessage("init", {}), allowed, self.audit, pid, halt=False)
                    seen_init = True
                elif isinstance(msg, ResultMessage):
                    final = msg
            return final

        result = self._run_session(session)
        if result is None:
            raise RuntimeError(f"{pid}: session ended without a result")
        self._record(pid, result, "llm_call", tier_name=getattr(self, "_tier_hint", {}).get(pid))
        if result.is_error:
            self._raise_if_usage_limit(result)
            if result.subtype == "error_max_budget_usd":
                raise BudgetExceeded(f"run budget of ${self.max_cost_usd:.2f} exhausted")
            if result.subtype == "error_max_turns" or any(
                    "maximum number of turns" in str(e).lower() for e in result.errors or []):
                # Same as an empty answer: structured() retries, then raises
                # StructuredOutputError, which the council turns into "no verdict".
                self.audit.log("structured_max_turns", pid=pid, turns=result.num_turns)
                return None
            raise RuntimeError(f"{pid}: {result.subtype} {result.errors}")
        if isinstance(result.structured_output, dict) and result.structured_output:
            return result.structured_output
        try:
            data = json.loads(result.result or "")
        except ValueError:
            return None
        return data if isinstance(data, dict) and data else None

    def structured(self, *, pid: str, tier_name: str, system: str, prompt: str,
                   output_format: dict, max_tokens: int = 4000) -> dict:
        """JSON answer with no tools. Empty/invalid output is retried once with a
        stricter prompt, then raises StructuredOutputError (never returns {})."""
        self.__dict__.setdefault("_tier_hint", {})[pid] = tier_name
        for attempt in (1, 2):
            self.check_budget()
            options = self._options(tier_name=tier_name, system=system,
                                    output_format=output_format, max_turns=STRUCTURED_MAX_TURNS,
                                    mcp_servers={}, allowed_tools=[STRUCTURED_TOOL])
            data = self._structured_once(pid, prompt + (STRUCTURED_RETRY if attempt == 2 else ""),
                                         options)
            if data is not None:
                return data
        self.audit.log("structured_empty", pid=pid, tier=tier_name)
        raise StructuredOutputError(f"{pid}: the model returned no usable JSON after a retry")
