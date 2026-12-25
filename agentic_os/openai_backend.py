"""OpenAI backend: the kernel's agents and council on OpenAI models (--backend openai).

Same design as ApiBackend (llm.py): the kernel runs the tool loop itself, so every
tool call is still a permission-checked, budgeted, audited Kernel.syscall. The model
only ever sees the kernel's own tools as OpenAI function tools; nothing built in to
OpenAI (web search, code interpreter, shell, ...) is offered.

It uses the Responses API statelessly: store=False, and each process keeps its own
list of input items (the previous turns' output items, including encrypted reasoning
items, are replayed in order), so no conversation data is kept by OpenAI between
calls. Billed to OpenAI API credits; the key comes from OPENAI_API_KEY.
"""

from __future__ import annotations

import base64
import json
from typing import TYPE_CHECKING, Any

from . import recovery
from .audit import AuditLog
from .config import OPENAI_TIERS, OpenAITier
from .llm import Backend, Refused, RunHalted

if TYPE_CHECKING:
    from .kernel import Kernel, Process

# Above this many input tokens a request is billed at the long-context rates:
# 2x input and cache prices, 1.5x output, for the whole request.
LONG_CONTEXT_TOKENS = 272_000

CONTINUE = "Your reply hit the output limit. Continue from where you stopped."


def _get(obj: Any, name: str, default: Any = None) -> Any:
    """Field access that works on SDK objects, SimpleNamespaces and dicts."""
    if isinstance(obj, dict):
        return obj.get(name, default)
    return getattr(obj, name, default)


def _num(obj: Any, *path: str) -> int:
    for name in path:
        obj = _get(obj, name)
        if obj is None:
            return 0
    return int(obj) if isinstance(obj, (int, float)) and not isinstance(obj, bool) else 0


def as_input_item(item: Any) -> dict:
    """A response output item -> a plain dict to replay as input on the next call."""
    if isinstance(item, dict):
        return item
    dump = getattr(item, "model_dump", None)
    if dump is not None:  # an SDK (pydantic) object
        return dump(exclude_unset=True, by_alias=True, mode="json")
    return {k: v for k, v in vars(item).items() if v is not None}


def strict_ok(schema: Any) -> bool:
    """Whether a JSON schema meets OpenAI's strict-mode rules: every object lists all
    its properties as required and sets additionalProperties to false."""
    if not isinstance(schema, dict):
        return True
    if schema.get("type") == "object" or "properties" in schema:
        props = schema.get("properties", {})
        if schema.get("additionalProperties") is not False:
            return False
        if set(schema.get("required", [])) != set(props):
            return False
    subschemas: list = list((schema.get("properties") or {}).values())
    subschemas += list((schema.get("$defs") or schema.get("definitions") or {}).values())
    items = schema.get("items")
    subschemas += items if isinstance(items, list) else [items] if items else []
    for key in ("anyOf", "oneOf"):
        subschemas += schema.get(key) or []
    return all(strict_ok(s) for s in subschemas)


def function_tools(kernel_tools: list[dict]) -> list[dict]:
    """Kernel tool definitions -> Responses API function tools."""
    out = []
    for t in kernel_tools:
        params = t.get("input_schema") or {"type": "object", "properties": {}}
        out.append({"type": "function", "name": t["name"],
                    "description": t.get("description", ""),
                    "parameters": params, "strict": strict_ok(params)})
    return out


def text_format(output_format: dict) -> dict:
    """The kernel's {"type": "json_schema", "schema": ...} -> a Responses text.format."""
    schema = output_format["schema"]
    return {"type": "json_schema", "name": output_format.get("name", "aos_output"),
            "schema": schema, "strict": strict_ok(schema)}


def function_output(output: Any) -> str | list:
    """Kernel syscall output -> function_call_output.output (text, plus any screenshots)."""
    images = getattr(output, "images", None)
    if not images:
        return str(output)
    parts: list = [{"type": "input_text", "text": output.text}]
    for png in images:
        parts.append({"type": "input_image", "detail": "auto",
                      "image_url": "data:image/png;base64,"
                      + base64.standard_b64encode(png).decode()})
    return parts


def output_text(response: Any) -> str:
    """The text of every output_text part of every message item."""
    chunks = []
    for item in _get(response, "output", None) or []:
        if _get(item, "type") == "message":
            for part in _get(item, "content", None) or []:
                if _get(part, "type") == "output_text":
                    chunks.append(_get(part, "text", "") or "")
    return "\n".join(chunks)


def refusal_text(response: Any) -> str | None:
    for item in _get(response, "output", None) or []:
        if _get(item, "type") == "message":
            for part in _get(item, "content", None) or []:
                if _get(part, "type") == "refusal":
                    return _get(part, "refusal", "") or "refused"
    return None


class OpenAIBackend(Backend):
    name = "openai"

    def __init__(self, client: Any, max_cost_usd: float, audit: AuditLog,
                 tiers: dict[str, OpenAITier] | None = None):
        super().__init__(max_cost_usd, audit)
        self.client = client
        self.tiers = tiers or OPENAI_TIERS

    def model_for(self, role: str) -> str:
        tier = self.tiers.get(role)
        return tier.model if tier else super().model_for(role)

    @staticmethod
    def cost_of(tier: OpenAITier, usage: Any) -> float:
        """USD for one response. input_tokens includes cached and cache-write tokens;
        output_tokens includes reasoning tokens."""
        total_in = _num(usage, "input_tokens")
        cached = _num(usage, "input_tokens_details", "cached_tokens")
        written = _num(usage, "input_tokens_details", "cache_write_tokens")
        written_12h = min(_num(usage, "input_tokens_details", "cache_write_tokens_details",
                               "ttl_12h_tokens"), written)
        uncached = max(total_in - cached - written, 0)
        out = _num(usage, "output_tokens")
        in_mult, out_mult = (2.0, 1.5) if total_in > LONG_CONTEXT_TOKENS else (1.0, 1.0)
        usd = (uncached * tier.input_price + cached * tier.cached_input_price
               # 12-hour cache writes cost twice the 30-minute rate
               + (written - written_12h) * tier.cache_write_price
               + written_12h * 2 * tier.cache_write_price) * in_mult
        usd += out * tier.output_price * out_mult
        return usd / 1e6

    @staticmethod
    def usage_log_fields(usage: Any) -> dict:
        """Token counts under the same audit field names the other backends use."""
        if usage is None:
            return dict.fromkeys(("input_tokens", "output_tokens", "cache_read_input_tokens",
                                  "cache_creation_input_tokens"))
        return {"input_tokens": _num(usage, "input_tokens"),
                "output_tokens": _num(usage, "output_tokens"),
                "cache_read_input_tokens": _num(usage, "input_tokens_details", "cached_tokens"),
                "cache_creation_input_tokens": _num(usage, "input_tokens_details",
                                                    "cache_write_tokens"),
                "reasoning_tokens": _num(usage, "output_tokens_details", "reasoning_tokens")}

    def call(self, *, pid: str, tier_name: str, system: str, items: list,
             tools: list | None = None, output_format: dict | None = None,
             max_output_tokens: int = 16000) -> Any:
        """One Responses API request on behalf of process `pid`."""
        import openai

        self.check_budget()
        tier = self.tiers[tier_name]
        kwargs: dict = dict(
            model=tier.model,
            instructions=system,
            input=items,
            reasoning={"effort": tier.effort},
            max_output_tokens=max_output_tokens,
            # Stateless: OpenAI keeps nothing between calls; we replay the items, and
            # encrypted reasoning items let reasoning carry over between turns.
            store=False,
            include=["reasoning.encrypted_content"],
            # The instructions + tool list are a stable prefix per process.
            prompt_cache_key=f"aos-{pid}",
        )
        if tools:
            kwargs["tools"] = tools
        if output_format is not None:
            kwargs["text"] = {"format": text_format(output_format)}

        try:
            response = self.client.responses.create(**kwargs)
        except openai.RateLimitError as e:
            code = _get(_get(e, "body") or {}, "code") or _get(e, "code")
            self.audit.log("llm_error", pid=pid, error=str(code or "rate_limited_after_retries"))
            if code == "insufficient_quota":
                raise RunHalted("OpenAI says this account is out of quota or credits. "
                                "Add credits under Billing at platform.openai.com.") from e
            raise
        except openai.APIStatusError as e:
            self.audit.log("llm_error", pid=pid, status=e.status_code, error=e.message)
            raise
        except openai.APIConnectionError:
            self.audit.log("llm_error", pid=pid, error="connection")
            raise

        usage = _get(response, "usage")
        cost = self.cost_of(tier, usage)
        self.add_cost(cost)
        incomplete = _get(_get(response, "incomplete_details"), "reason")
        self.audit.log(
            "llm_call", pid=pid, model=_get(response, "model", tier.model) or tier.model,
            stop_reason=_get(response, "status"), incomplete_reason=incomplete,
            cost_usd=round(cost, 6), spent_usd=round(self.spent_usd, 6),
            role=self.role_of(pid, tier_name), **self.usage_log_fields(usage),
        )

        if (why := refusal_text(response)) is not None:
            raise Refused(f"model declined: {why[:200]}")
        if incomplete == "content_filter":
            raise Refused("model declined (content filter)")
        if _get(response, "status") == "failed":
            err = _get(response, "error")
            raise RuntimeError(f"OpenAI response failed: {_get(err, 'message', err)}")
        return response

    def run_agent(self, kernel: Kernel, proc: Process, message: str) -> str:
        # proc.messages holds this process's Responses input items, oldest first.
        proc.messages.append({"role": "user", "content": message})
        tools = function_tools(kernel.tools_for(proc))
        system = kernel.system_prompt(proc)
        max_turns = recovery.turns_for_call(kernel.limits.max_turns_per_agent, proc.turns)
        kernel.audit.log("turn_allowance", pid=proc.pid, role=proc.role,
                         max_turns=max_turns, granted=max_turns, used_before=proc.turns)
        self.note_role(proc.pid, proc.role)
        used = 0

        while used < max_turns:
            used += 1
            proc.turns += 1
            try:
                response = self.call(pid=proc.pid, tier_name=proc.role, system=system,
                                     items=proc.messages, tools=tools)
            except Refused as e:
                proc.status = "failed"
                return f"[{proc.pid} could not complete the task: {e}]"

            output = list(_get(response, "output", None) or [])
            # Replay everything (reasoning, function_call, message), in order.
            proc.messages.extend(as_input_item(i) for i in output)
            calls = [i for i in output if _get(i, "type") == "function_call"]
            cut_off = _get(_get(response, "incomplete_details"), "reason") == "max_output_tokens"

            if not calls:
                if cut_off:
                    proc.messages.append({"role": "user", "content": CONTINUE})
                    continue
                proc.status = "done"
                return output_text(response)

            for call in calls:
                call_id = _get(call, "call_id")
                if cut_off and _get(call, "status") == "incomplete":
                    out, is_error = ("Error: your output was cut off mid-call; "
                                     "retry in smaller pieces", True)
                else:
                    try:
                        args = json.loads(_get(call, "arguments") or "{}")
                        if not isinstance(args, dict):
                            raise ValueError("arguments must be a JSON object")
                    except ValueError as e:
                        out, is_error = (f"Error: the arguments were not valid JSON ({e}); "
                                         "call the tool again with a JSON object", True)
                    else:
                        out, is_error = kernel.syscall(proc, _get(call, "name"), args)
                content = function_output(out)
                if is_error and isinstance(content, str) and not content.startswith("Error"):
                    content = "Error: " + content  # no is_error flag in the Responses API
                proc.messages.append({"type": "function_call_output", "call_id": call_id,
                                      "output": content})

        proc.status = "failed"
        return f"[{proc.pid} stopped: turn limit of {max_turns} reached]"

    def structured(self, *, pid: str, tier_name: str, system: str, prompt: str,
                   output_format: dict, max_tokens: int = 4000) -> dict:
        """One tool-less request whose answer is JSON matching `output_format`. Invalid
        or empty output raises StructuredOutputError (the council treats it as "no
        verdict", never as an approval)."""
        from .council import StructuredOutputError

        if not isinstance(prompt, str):  # content blocks (API-backend caching): join them
            prompt = "".join(_get(b, "text", "") or "" for b in prompt)
        # Reasoning tokens count against max_output_tokens: leave room for them.
        response = self.call(pid=pid, tier_name=tier_name, system=system,
                             items=[{"role": "user", "content": prompt}],
                             output_format=output_format,
                             max_output_tokens=max(max_tokens, 16000))
        text = output_text(response).strip()
        try:
            data = json.loads(text)
        except ValueError as e:
            raise StructuredOutputError(f"{pid}: reply was not valid JSON ({e})") from e
        if not isinstance(data, dict):
            raise StructuredOutputError(f"{pid}: reply was JSON but not an object")
        return data


def default_openai_client() -> Any:
    """An OpenAI client; it reads OPENAI_API_KEY (and OPENAI_BASE_URL, if set)."""
    import openai
    return openai.OpenAI()
