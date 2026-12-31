"""Static configuration: model tiers, roles, capabilities, the critic council.

Everything an operator would tune lives here, so agents can't change it at runtime.
The kernel reads it; nothing in the agent-facing tool surface can write it.
"""

from __future__ import annotations

from dataclasses import dataclass, field


@dataclass(frozen=True)
class Tier:
    """A model tier: which Claude model and how hard it thinks."""

    name: str
    model: str
    effort: str  # low | medium | high | xhigh | max
    input_price: float  # USD per 1M input tokens
    output_price: float  # USD per 1M output tokens
    server_fallback: bool  # opt into server-side refusal fallbacks (Opus/Sonnet only)
    cc_model: str  # model alias for the subscription (Claude Agent SDK) backend


TIERS: dict[str, Tier] = {
    # Manager: plans, delegates, decides. Most capable model, thinks hardest.
    "manager": Tier("manager", "claude-opus-5-5", "high", 4.00, 20.00, True, "opus"),
    # Senior: does substantial work and can supervise juniors.
    "senior": Tier("senior", "claude-sonnet-5-5", "medium", 2.00, 10.00, True, "sonnet"),
    # Junior: cheap, fast, narrow tasks.
    "junior": Tier("junior", "claude-haiku-5-5", "low", 0.10, 0.50, False, "haiku"),
}


@dataclass(frozen=True)
class OpenAITier:
    """A model tier for the OpenAI backend (--backend openai)."""

    name: str
    model: str
    effort: str  # reasoning.effort: none | low | medium | high | xhigh | max (per model)
    input_price: float  # USD per 1M uncached input tokens
    cached_input_price: float  # USD per 1M cache-read input tokens
    cache_write_price: float  # USD per 1M cache-write tokens (30-minute TTL)
    output_price: float  # USD per 1M output tokens (reasoning tokens included)


# The same three roles on OpenAI models. Standard-tier prices for requests up to 272K
# input tokens (developers.openai.com/api/docs/pricing, read 2026-12-24); the backend
# applies the long-context rates above that. Check the page when changing a model.
OPENAI_TIERS: dict[str, OpenAITier] = {
    "manager": OpenAITier("manager", "gpt-6.3-astra", "high", 8.00, 0.40, 10.00, 40.00),
    "senior": OpenAITier("senior", "gpt-6.2-sol", "medium", 2.00, 0.10, 2.50, 10.00),
    "junior": OpenAITier("junior", "gpt-6-luna", "low", 0.10, 0.01, 0.125, 0.50),
}

# Capabilities ("syscall permissions") granted to each role. The kernel checks
# these on every tool call; a tool an agent lacks is never even offered to it.
CAPABILITIES: dict[str, set[str]] = {
    "manager": {"fs.read", "memory", "memory_admin", "introspect", "comms", "ask",
                "delegate", "review", "self"},
    "senior": {"fs.read", "fs.write", "shell", "memory", "memory_admin", "introspect",
               "comms", "ask", "web", "delegate",
               "review", "desktop", "connectors"},
    # Juniors get shell because it runs in a sandbox container; with --shell host,
    # every command needs approval anyway.
    "junior": {"fs.read", "fs.write", "shell", "memory", "comms", "web", "desktop",
               "connectors"},
}

# Who may delegate to whom (the org chart).
CAN_DELEGATE_TO: dict[str, list[str]] = {
    "manager": ["senior", "junior"],
    "senior": ["junior"],
    "junior": [],
}


@dataclass(frozen=True)
class Hat:
    """One critic in the Six Thinking Hats council."""

    color: str
    tier: str
    lens: str


# Five hats critique in parallel; Blue (process / meta) runs last and decides.
HATS: list[Hat] = [
    Hat("white", "junior",
        "Facts and information. What is stated vs. assumed? What data or evidence is "
        "missing? Are claims verifiable? Did the work actually do what the task asked?"),
    Hat("red", "junior",
        "Feelings and intuition. How would a user or reader react on first contact? "
        "What feels off, confusing, or untrustworthy, even if you can't fully justify it?"),
    Hat("black", "senior",
        "Caution and risk. What is wrong, fragile, insecure, or likely to fail? "
        "Edge cases, bugs, unsafe actions, unhandled errors. Be specific and concrete."),
    Hat("yellow", "junior",
        "Benefits and value. What is genuinely good here and must be kept? "
        "What is the strongest case for this work as-is?"),
    Hat("green", "junior",
        "Creativity and alternatives. What simpler, better, or different approach "
        "exists? What would you try instead? If the work stops short of the goal or "
        "declines it, did it look for and offer the realistic ways forward?"),
]
BLUE_HAT = Hat("blue", "manager",
               "Process and control. Weigh the other hats, resolve conflicts between them, "
               "and decide: approve, revise, or reject. Stopping or declining can be right, "
               "but a final answer that leaves the user stuck, without the realistic "
               "options and a recommended next step, needs revision.")


@dataclass
class Limits:
    """Per-run resource limits enforced by the kernel."""

    max_cost_usd: float = 2.00  # hard cap for the whole run
    budget_warning: float = 0.8  # at this share of the budget, agents are told to wrap up
    max_turns_per_agent: int = 25
    max_agents: int = 12
    light_review: bool = True  # skip/light/full review levels (False: always the full council)
    budget_gate_frac: float = 0.60  # past this share of budget, no NEW revise rounds (0 = off)
    evidence_check: bool = True  # kernel checks the report's '## Evidence' block (one fix turn)
    max_depth: int = 3  # manager -> senior -> junior
    max_review_rounds: int = 2  # revise cycles before the kernel gives up
    max_parallel: int = 4  # sibling agents running at once (delegate_parallel)
    shell_mode: str = "docker"  # docker: persistent sessions in a container | host
    shell_network: bool = False  # give the shell container network (--shell-net)
    # None = decide by mode: no approval in the container, approval on the host.
    shell_requires_approval: bool | None = None
    shell_timeout_s: int = 120  # per command
    runtime_image: str = "aos-runtime:latest"
    container_memory: str = "2g"
    container_cpus: str = "2"
    # Tool output going back into an agent's context (0 = no cap). Head + tail are kept,
    # error-like lines are always kept; a note says how much was cut.
    shell_output_chars: int = 12_000
    file_read_chars: int = 20_000
    # cap for failing or timed-out shell output; head, tail and every error-like line are kept
    shell_fail_chars: int = 30_000
    # Senior context guard: after this many characters of tool output in one senior
    # session (about 4 chars/token), the next tool results carry a note telling the senior
    # to stop and write a short hand-off report so work continues in a fresh session.
    # 0 = off. It only adds a note; it never drops or changes any tool output.
    senior_context_chars: int = 120_000
    review_file_char_limit: int = 40_000  # beyond this, critics are told content was cut


@dataclass
class Settings:
    workspace: str = "workspace"
    limits: Limits = field(default_factory=Limits)
    review_final_answer: bool = True
