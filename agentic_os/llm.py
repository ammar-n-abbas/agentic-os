"""Model backends: the only code that talks to Claude.

Every model call goes through a backend, so budget accounting, refusal handling
and audit logging can't be bypassed by an agent or a critic.

- ApiBackend: the Claude Messages API, billed to Console API credits.
- SubscriptionBackend (subscription.py): the Claude Agent SDK on your Claude
  Code login, counted against your Claude plan. Personal use only.
"""

from __future__ import annotations

import base64
import json
import threading
from typing import TYPE_CHECKING, Any

import anthropic

from . import recovery
from .audit import AuditLog
from .config import TIERS, Tier

if TYPE_CHECKING:
    from .kernel import Kernel, Process

FALLBACK_BETA = "server-side-fallback-2026-07-01"


class RunHalted(RuntimeError):
    """Stops the whole run (budget spent, failsafe triggered). Never shown to agents
    as a recoverable error."""


class BudgetExceeded(RunHalted):
    pass


class UsageLimitHit(RunHalted):
    """Claude reported a usage limit (e.g. "You've hit your 5-hour limit · resets
    1:40am (UTC)"). The goal is paused, not failed; agentd resumes it after the reset."""


class Refused(RuntimeError):
    pass


class Backend:
    """Shared budget accounting. Subclasses implement run_agent and structured."""

    name = "base"

    def __init__(self, max_cost_usd: float, audit: AuditLog):
        self.max_cost_usd = max_cost_usd
        self.audit = audit
        self.spent_usd = 0.0
        self._lock = threading.Lock()
        self.cancelled = threading.Event()  # set by Kernel.cancel()

    def model_for(self, role: str) -> str:
        """The model this backend runs for a role (shown in spawn logs and `aos ps`)."""
        return TIERS[role].model

    def note_role(self, pid: str, role: str) -> None:
        self.__dict__.setdefault("_roles", {})[pid] = role

    def role_of(self, pid: str, default: str | None = None) -> str | None:
        """Agent role for a pid; council calls (pid 'g:red') count as 'council'."""
        r = self.__dict__.get("_roles", {}).get(pid)
        if r:
            return r
        return "council" if ":" in str(pid) else default

    @staticmethod
    def usage_fields(usage: Any) -> dict:
        """input/output/cache token counts from an SDK dict or API object; None if absent."""
        def get(*names):
            for n in names:
                v = usage.get(n) if isinstance(usage, dict) else getattr(usage, n, None)
                if isinstance(v, (int, float)) and not isinstance(v, bool):
                    return int(v)
            return None
        try:
            return {"input_tokens": get("input_tokens"), "output_tokens": get("output_tokens"),
                    "cache_read_input_tokens": get("cache_read_input_tokens"),
                    "cache_creation_input_tokens": get("cache_creation_input_tokens")}
        except Exception:  # noqa: BLE001 - logging must never crash a run
            return dict.fromkeys(("input_tokens", "output_tokens", "cache_read_input_tokens",
                                  "cache_creation_input_tokens"))

    @staticmethod
    def token_cost_usd(tier: Any, usage: Any) -> float:
        """OUR token-based cost estimate at the tier's list prices: input + 1.25x cache
        writes (2x for 1-hour writes when the usage splits them) + 0.1x cache reads, plus
        output. 0.0 if the tier or usage is unknown."""
        if tier is None or not usage:
            return 0.0
        def num(*names):
            for n in names:
                v = usage.get(n) if isinstance(usage, dict) else getattr(usage, n, None)
                if isinstance(v, (int, float)) and not isinstance(v, bool):
                    return float(v)
            return 0.0
        write = num("cache_creation_input_tokens")
        split = usage.get("cache_creation") if isinstance(usage, dict) else getattr(usage, "cache_creation", None)
        w1h = 0.0
        if split:
            g = (lambda k: split.get(k)) if isinstance(split, dict) else (lambda k: getattr(split, k, None))
            v = g("ephemeral_1h_input_tokens")
            w1h = float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else 0.0
        w1h = min(max(w1h, 0.0), write)
        input_equiv = (num("input_tokens") + 1.25 * (write - w1h) + 2.0 * w1h
                       + 0.1 * num("cache_read_input_tokens"))
        return (input_equiv * tier.input_price + num("output_tokens") * tier.output_price) / 1e6

    def add_cost(self, usd: float) -> None:
        with self._lock:
            self.spent_usd += usd

    @property
    def remaining_usd(self) -> float:
        return max(0.0, self.max_cost_usd - self.spent_usd)

    def check_budget(self) -> None:
        if self.cancelled.is_set():
            raise RunHalted("cancelled by the operator")
        if self.spent_usd >= self.max_cost_usd:
            raise BudgetExceeded(
                f"run budget of ${self.max_cost_usd:.2f} exhausted (spent ${self.spent_usd:.4f})"
            )

    def run_agent(self, kernel: Kernel, proc: Process, message: str) -> str:
        """Give `proc` a message, run its tool loop, return its final report."""
        raise NotImplementedError

    def structured(self, *, pid: str, tier_name: str, system: str, prompt: str,
                   output_format: dict, max_tokens: int = 4000) -> dict:
        """One tool-less request whose answer is JSON matching `output_format`."""
        raise NotImplementedError


class ApiBackend(Backend):
    name = "api"

    def __init__(self, client: Any, max_cost_usd: float, audit: AuditLog):
        super().__init__(max_cost_usd, audit)
        self.client = client

    @staticmethod
    def cost_of(tier: Tier, usage: Any) -> float:
        cache_write = getattr(usage, "cache_creation_input_tokens", 0) or 0
        cache_read = getattr(usage, "cache_read_input_tokens", 0) or 0
        input_equiv = usage.input_tokens + 1.25 * cache_write + 0.1 * cache_read
        return (input_equiv * tier.input_price + usage.output_tokens * tier.output_price) / 1e6

    def call(self, *, pid: str, tier_name: str, system: str, messages: list,
             tools: list | None = None, output_format: dict | None = None,
             max_tokens: int = 16000) -> Any:
        """One Messages API request on behalf of process `pid`."""
        self.check_budget()
        tier = TIERS[tier_name]

        output_config: dict = {"effort": tier.effort}
        if output_format is not None:
            output_config["format"] = output_format

        kwargs: dict = dict(
            model=tier.model,
            max_tokens=max_tokens,
            # Stable system prompt + tool list first, so the prefix caches across turns.
            system=system,
            messages=messages,
            output_config=output_config,
            cache_control={"type": "ephemeral"},
        )
        if tools:
            kwargs["tools"] = tools
        if tier.server_fallback:
            # On a policy decline, the API re-runs the request on a fallback model.
            kwargs["betas"] = [FALLBACK_BETA]
            kwargs["fallbacks"] = "default"

        try:
            response = self.client.beta.messages.create(**kwargs)
        except anthropic.RateLimitError:
            self.audit.log("llm_error", pid=pid, error="rate_limited_after_retries")
            raise
        except anthropic.APIStatusError as e:
            self.audit.log("llm_error", pid=pid, status=e.status_code, error=e.message)
            raise
        except anthropic.APIConnectionError:
            self.audit.log("llm_error", pid=pid, error="connection")
            raise

        cost = self.cost_of(tier, response.usage)
        self.add_cost(cost)
        self.audit.log(
            "llm_call", pid=pid, model=getattr(response, "model", tier.model),
            stop_reason=response.stop_reason, cost_usd=round(cost, 6),
            spent_usd=round(self.spent_usd, 6),
            role=self.role_of(pid, tier_name), **self.usage_fields(response.usage),
        )

        if response.stop_reason == "refusal":
            details = getattr(response, "stop_details", None)
            category = getattr(details, "category", None) if details else None
            raise Refused(f"model declined (category={category})")
        return response

    def run_agent(self, kernel: Kernel, proc: Process, message: str) -> str:
        proc.messages.append({"role": "user", "content": message})
        tools = kernel.tools_for(proc)
        system = kernel.system_prompt(proc)
        max_turns = recovery.turns_for_call(kernel.limits.max_turns_per_agent, proc.turns)
        kernel.audit.log("turn_allowance", pid=proc.pid, role=proc.role,
                         max_turns=max_turns, granted=max_turns, used_before=proc.turns)
        self.note_role(proc.pid, proc.role)
        used = 0  # a fresh allowance per call (revise rounds / fix turns no longer starve)

        while used < max_turns:
            used += 1
            proc.turns += 1
            try:
                response = self.call(pid=proc.pid, tier_name=proc.role, system=system,
                                     messages=proc.messages, tools=tools)
            except Refused as e:
                proc.status = "failed"
                return f"[{proc.pid} could not complete the task: {e}]"

            # Append the full content (thinking, tool_use, fallback blocks) unchanged.
            proc.messages.append({"role": "assistant", "content": response.content})

            if response.stop_reason == "pause_turn":
                continue

            tool_uses = [b for b in response.content if b.type == "tool_use"]
            if not tool_uses:
                if response.stop_reason == "max_tokens":
                    proc.messages.append({"role": "user", "content":
                        "Your reply hit the output limit. Continue from where you stopped."})
                    continue
                proc.status = "done"
                return "\n".join(b.text for b in response.content if b.type == "text")

            results = []
            for block in tool_uses:
                if response.stop_reason == "max_tokens":
                    text, is_error = ("Error: your output was cut off mid-call; "
                                      "retry in smaller pieces", True)
                else:
                    text, is_error = kernel.syscall(proc, block.name, block.input)
                result = {"type": "tool_result", "tool_use_id": block.id,
                          "content": api_content(text)}
                if is_error:
                    result["is_error"] = True
                results.append(result)
            proc.messages.append({"role": "user", "content": results})

        proc.status = "failed"
        return f"[{proc.pid} stopped: turn limit of {max_turns} reached]"

    def structured(self, *, pid: str, tier_name: str, system: str, prompt: str,
                   output_format: dict, max_tokens: int = 4000) -> dict:
        response = self.call(pid=pid, tier_name=tier_name, system=system,
                             messages=[{"role": "user", "content": prompt}],
                             output_format=output_format, max_tokens=max_tokens)
        return json.loads(next(b.text for b in response.content if b.type == "text"))


def api_content(output) -> str | list:
    """Kernel syscall output -> Messages API tool_result content."""
    images = getattr(output, "images", None)
    if not images:
        return str(output)
    blocks: list = [{"type": "text", "text": output.text}]
    for png in images:
        blocks.append({"type": "image", "source": {
            "type": "base64", "media_type": "image/png",
            "data": base64.standard_b64encode(png).decode()}})
    return blocks


def default_client() -> anthropic.Anthropic:
    # Resolves ANTHROPIC_API_KEY, ANTHROPIC_AUTH_TOKEN, or an `ant auth login` profile.
    return anthropic.Anthropic()
