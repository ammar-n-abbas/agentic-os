# Agentic OS

A kernel for hierarchies of Claude agents. Agents are processes. They act only through
syscalls that the kernel permission-checks, logs, and charges to a budget. Work
passes through a **Six Thinking Hats critic council** before anyone accepts it.

Start with the [user guide](docs/user-guide.md) to see when to use Agentic OS and
walk through a first goal from setup to independent verification.

<p align="center"><img src="examples/walksim/media/walksim-walking.gif" alt="A 2D biped walking, trained by evolution strategy in the browser" width="640"></p>

**Demo: the agent team built [WalkSim](examples/walksim/)**, a browser app in which a 2D biped
learns to walk by evolution strategy (its own physics, a small neural policy, an OpenAI-ES
trainer, a live fitness chart, and save/load). It took three short messages from the user, 43
minutes of agent time and 13 agents. Nobody wrote any of its code by hand.
[Full build stats](examples/walksim/BUILD_STATS.md) ·
[training video](examples/walksim/media/walksim-training.mp4).

| Prompts from the user | Agent run time | Agents (Opus / Sonnet / Haiku) | Model turns | Shell commands | Council reviews | Cost (API-equivalent) |
|---|---|---|---|---|---|---|
| 3 | 43 min (77 min wall clock) | 13 (3 / 5 / 5) | 164 | 60 | 7 | $5.11 |

### How a goal flows

<p align="center"><picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/diagrams/goal-flow-dark.png">
  <img src="docs/diagrams/goal-flow-light.png" alt="How a goal flows: you give a goal to the agent team (manager, seniors, juniors); every action is a kernel syscall (permissions, budget, audit log, sandbox, memory); reports go to the Six Thinking Hats council, whose Blue hat approves or sends the work back for revision; the answer and files come back to you." width="760">
</picture></p>

### How it upgrades itself

<p align="center"><picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/diagrams/self-upgrade-dark.png">
  <img src="docs/diagrams/self-upgrade-light.png" alt="How Agentic OS upgrades itself: agents edit their own source, propose an upgrade, it is snapshotted and tested in a sandbox, auto-approved when tests pass, installed when idle with a backup, and rolled back by a watchdog if the new version does not answer within 90 seconds." width="760">
</picture></p>

<sub>Diagram sources (Mermaid): [goal-flow.mmd](docs/diagrams/goal-flow.mmd) · [self-upgrade.mmd](docs/diagrams/self-upgrade.mmd)</sub>

## How the team is organised

- **Manager** plans, delegates and answers the user; it never writes files itself.
  **Seniors** build and test; they may hand narrow pieces to **juniors**. Who may
  delegate to whom is `CAN_DELEGATE_TO` in `config.py`.
- **Evidence block.** A worker that wrote files ends its report with `## Evidence`:
  `DELIVERABLE: <relative path>|none`, `CLAIM cN:`, `RAN cN: \`cmd\` -> exit N`,
  `NOT VERIFIED cN:`. The kernel parses it, checks the deliverable exists and was written
  in this run, records its sha256 and shows the council and manager a `<kernel_check>`
  line. A bad or missing block gets ONE fix turn; it never fails or blocks the item.
  The manager relays as tested only claims that have a RAN line.
- **Review levels** (`review_level` on delegate / request_review: `auto|light|full`):
  `skip` (tiny junior report, no files), `light` (one critic, one call) and `full`
  (the six-hat council). The kernel decides from process state, never from prose; the
  manager's `review_level` can only raise it. **Floor:** work touching `agentic-os/`,
  any external action (e.g. LinkedIn), or any file outside `.scratch/` / `tmp/` always gets
  `full`. A light "revise" escalates the next round to `full`. An empty or malformed
  verdict is never an approval. `request_review` applies the same floor: the asked
  level can only raise it. The White hat's "missing evidence block is must_fix" rule is
  added only when the dossier carries the `<kernel_check>` line (files were written);
  plans and final answers get an "evidence not expected" line instead.
- **Resumed goals first.** A goal resumed after a usage-limit pause starts before newer
  queued goals when a slot frees; `max_parallel_goals` is never exceeded.
- **Audit events.** `evidence_check`, `review_level` (and `review_level_floor_applied`),
  `budget_gate` (logged whether it trips or not) and `turn_allowance` (both backends:
  each model call gets a fresh turn allowance) let a run be checked afterwards.
- **Budget gate.** Once spend passes 60% of the goal's budget no NEW revise round starts:
  the report is returned with the unresolved council points. At 80% agents are told to
  wrap up.
- **Switches** (plain `Limits` fields): `evidence_check`, `light_review` (False = full
  council everywhere, as before) and `budget_gate_frac` (0 = gate off).

## Kernel concepts

| OS concept | Here | File |
|---|---|---|
| Process | `Process`: role, parent, depth, conversation, files written | `kernel.py` |
| Syscalls | Tools; checked against `CAPABILITIES[role]` on every call | `kernel.py` |
| Org chart / scheduler | `CAN_DELEGATE_TO`, max depth, max agents, turn limits | `config.py` |
| Resource accounting | Every model call goes through a backend, which enforces a USD cap | `llm.py`, `subscription.py` |
| Filesystem | Shared `workspace/`; paths that escape it are refused | `kernel.py` |
| Memory | Long-term notes, ranked search (BM25), pinned standing facts, recalled into briefs | `memory.py` |
| IPC | Messages between running agents, and a run-wide board | `bus.py` |
| Shared context | Each agent starts from a brief: goal, chain of command, team, board, memories | `kernel.py` |
| User I/O | `ask_user`: an agent asks you mid-run; follow-ups carry the thread | `kernel.py`, `daemon.py` |
| Audit | Append-only `.aos/audit.jsonl`: spawns, syscalls, model calls, verdicts | `audit.py` |
| Review gate | `run_with_review`: council verdict, then a revise loop | `kernel.py`, `council.py` |
| Parallelism | `delegate_parallel`: up to `--parallel` siblings at once, one thread each | `kernel.py` |
| Shell | Persistent bash sessions per agent, in a container with no network | `runtime.py` |
| Web | Playwright MCP: pages as accessibility snapshots with element refs | `web.py` |
| Desktop | Last resort: screenshots, mouse and keyboard for GUI-only apps | `desktop.py` |

Tiers, capabilities, hats and limits are all in `config.py`. Agents can't change
them, so this part of the trust boundary stays under the operator's control.

## Install

```bash
git clone https://github.com/ammar-n-abbas/agentic-os && cd agentic-os
python3 -m venv .venv && .venv/bin/pip install -e '.[dev]'
```

You also need Docker for the agents' shell sandbox and browser, and either a Claude Code
login (`claude`, then `/login`) or an API key. See below.

## Run it

There are two Claude backends, and an OpenAI one (below). All use the same kernel, permissions, council and audit log.

| | `--backend api` (default) | `--backend subscription` |
|---|---|---|
| Talks to Claude via | Messages API (`anthropic` SDK) | Claude Agent SDK, one session per agent |
| Billed to | Console API credits | Your Claude plan (Pro/Max/...) |
| Sign-in | `ant auth login` or `ANTHROPIC_API_KEY` | Your Claude Code login (`claude`, then `/login`) |
| Cost figures | Measured per call | API-equivalent estimates from the SDK |
| Who may use it | Anyone you share it with | **You only.** Anthropic doesn't allow apps to offer claude.ai logins to others |

```bash
# On your Claude plan:
./aos run "Write a CSV-to-JSON CLI with tests" --backend subscription --budget 1.00

# On API credits:
ant auth login        # or: export ANTHROPIC_API_KEY=...
./aos run "Write a CSV-to-JSON CLI with tests" --budget 1.00

./aos ps              # the process table from the last run
./aos log -n 50       # the audit trail
```

### On OpenAI models (`--backend openai`)

```bash
.venv/bin/pip install -e '.[openai]'
export OPENAI_API_KEY=...
./aos run "Write a CSV-to-JSON CLI with tests" --backend openai --budget 1.00
```

The same three roles run on OpenAI models (`OPENAI_TIERS` in `config.py`): the manager
on `gpt-6.3-astra`, seniors on `gpt-6.2-sol`, juniors on `gpt-6-luna`. It works like
`--backend api`: the kernel runs the tool loop itself, so every tool call is still a
permission-checked, budgeted, audited syscall, and the model is offered only the kernel's
own tools as function tools (none of OpenAI's built-in tools). Requests use the Responses
API statelessly (`store=false`): each agent's conversation, including encrypted reasoning
items, is kept by the kernel and replayed. Costs are computed from the token counts at
the prices in `OPENAI_TIERS`; check them against OpenAI's pricing page when changing a
model. Billed to OpenAI API credits. `aos daemon --backend openai` works the same way.
Code: `openai_backend.py`.

In subscription mode, Claude Code's built-in tools are switched off (`tools=[]`), your
`~/.claude` settings and CLAUDE.md files aren't loaded (`setting_sources=[]`), and anything
not pre-approved is denied (`dontAsk`). Agents only see the kernel's syscalls, which run
in-process over MCP, so the kernel's permission checks still apply. A revise round
resumes the same Agent SDK session, so the worker keeps its context.

The lockdown is strict, because your Claude login can carry account-level extras (claude.ai
connectors such as a docs or email server) that would otherwise reach the agents without
passing through the kernel's checks, approvals or audit log:

- only the kernel's own tools (`mcp__aos__*`) are allowed, for agents and for the council's
  and reflector's one-shot calls alike;
- the MCP configuration is strict (`strict_mcp_config`), so servers from the login aren't
  loaded, and claude.ai connectors are switched off;
- it **fails closed on evidence**: the first message of every session lists the tools the CLI
  really loaded, and if that list holds anything other than the kernel's tools, the run is
  halted and a `tool_leak` event is written to the audit log. (For the council and the reflector the same finding is logged but only makes that review "unavailable" / the lessons empty, never halts a goal, since it couldn't be tested against a live login.) A non-kernel MCP server entry
  (whatever its status) or an init message that can't be read is only a warning
  (`mcp_server_seen` / `init_unreadable`), because it can't be used anyway
  and a false alarm would stop every goal. If goals halt with `tool_leak` every time, use
  Settings > Roll back the last upgrade.
- a council or reflector call that runs out of turns is retried once, then treated as "no
  verdict" (never an approval); a council failure never discards a worker's report, which
  comes back with "council review unavailable: ...".

### Agent interfaces: text, not pixels

Agents get interfaces built for agents. Everything comes back as text they can read
directly, so there are no screenshots to interpret or pixels to click.

**Shell (`run_shell`).** Each agent has named bash sessions (`main`, or any other name)
in a per-run container (`aos-shell-*`, built from `agentic_os/runtime_image/Dockerfile`:
Python 3.12, pytest, ruff, git, curl, jq, ripgrep).

- **State persists:** `cd`, exported variables and activated environments carry over
  between calls, like a real terminal.
- **Safe input handling:** each command gets its stdin from `/dev/null` and runs
  through `eval`, so a command that waits for input or has a syntax error returns
  instead of hanging.
- **Timeouts:** a command that runs too long has its process killed, and the session
  keeps its state.
- **Container:**
  - the workspace is mounted at `/workspace`,
  - **no network** unless you turn it on: `--shell-net` for `aos run` and
    `aos daemon`, or, on agentd, the dashboard's **Connections → Agents' internet
    access** switch (saved in `.aos/settings.json`; it applies from the next goal).
    With it on, agents can `pip install` and `git clone`. The risk is that a page
    which tricks an agent could get it to send workspace files out. Tokens and the
    Claude sign-in are outside the container either way,
  - read-only system with a writable `/tmp`,
  - no Linux capabilities and `no-new-privileges`,
  - a seccomp denylist (`agentic_os/seccomp.json`),
  - 2 GB of memory, 2 CPUs, 512 processes,
  - runs as your uid.
- **Approval:** commands run without asking (pass `--approve-shell` to approve each
  one). With `--shell host` they run in your real shell, one-shot, and each needs your
  `y/N`.

**Browser (`browser_*`).** Built on Microsoft's [Playwright MCP](https://playwright.dev/mcp/introduction),
the standard agent browser. `browser_navigate` returns an **accessibility snapshot**:
the page as a tree of elements with refs (`link "Learn more" [ref=e13]`). Agents act
by ref (`browser_click`, `browser_type`, `browser_fill_form`, `browser_find`, ...) and
get a fresh snapshot back. The kernel is the MCP client, so every browser call is a
permission-checked, audited syscall.

- **Per-agent browsers:** each agent gets its own isolated browser (`--isolated`), so
  tabs, cookies and logins are never shared.
- **Container (`aos-web-*`, from `mcr.microsoft.com/playwright/mcp`):**
  - **no workspace mount**,
  - read-only system, no capabilities, seccomp denylist.
- **Egress proxy:** every browser request goes through
  `agentic_os/web_image/egress-proxy.js`, which refuses anything that isn't a public
  internet address: your machine, your LAN, and cloud metadata. Playwright MCP's own
  origin filters are documented as not being a security boundary, which is why the
  proxy exists.
- **Disabled tools:** `browser_run_code_unsafe` (it could bypass the proxy) and
  `browser_file_upload` are not offered.
- **Turning it off:** pass `--no-web`.

### Parallel agents

The manager and seniors have a `delegate_parallel` tool for independent subtasks.
It runs up to `--parallel` (default 4) agents at once, each with its own files.
Every child can still go through the council. The kernel serializes spawning,
shared memory writes and approval prompts. The budget is checked before each call,
so a parallel batch can overshoot `--budget` by roughly one call per agent.

The run stops when it reaches `--budget` (default $2).

### Computer control (`--desktop`): last resort, for GUI-only apps

```bash
./aos run "Open Firefox, find X, and save a summary to ~/workspace/x.md" \
    --backend subscription --desktop docker
# watch live: http://localhost:6080/vnc.html?autoconnect=1&resize=scale
./aos desktop start | stop | url
```

Seniors and juniors get desktop syscalls: `desktop_screenshot`, `desktop_click`,
`desktop_type`, `desktop_key`, `desktop_scroll` and `desktop_drag`.

- **Actions:** every action returns a fresh screenshot, which is also saved to
  `.aos/screens/` for the audit trail.
- **Coordinates:** screenshots are scaled to fit Claude's image limits, and click
  coordinates are mapped back to the real screen.
- **One agent at a time:** an agent holds the desktop lock until it reports back.
- **Prompt-injection rules:** the system prompt tells agents that everything on
  screen is untrusted data. They must not enter passwords or payment details, and
  must not buy, send, post or delete unless the task says so.

**`--desktop docker` (recommended).** A full Linux desktop (XFCE, Firefox, terminal,
file manager), with the workspace mounted at `~/workspace`. The container:

- runs as an unprivileged user with every Linux capability dropped and
  `no-new-privileges` set,
- uses the seccomp profile (`agentic_os/seccomp.json`) that blocks mount, ptrace,
  namespaces, BPF, kernel modules and so on,
- publishes the viewer on `127.0.0.1` only,
- **has network access** so the browser works, and keeps running between runs until
  you stop it.

You can take over the mouse in the viewer at any time.

**`--desktop host`.** Your real X11 desktop: agents act as you, in every app and
account you have open. Anthropic recommends a VM or container for computer use, so
treat this as opt-in.

- **Setup:** it needs `sudo apt install xdotool`.
- **Confirmation:** you type `yes` before each run.
- **Failsafe:** move your mouse to the top-left corner of the screen. The next desktop
  action stops the whole run.
- **No per-action approval:** a `y/N` prompt in a terminal would take keyboard focus,
  and the agent's next keystrokes would land in that terminal.

Use `./aos` instead of `.venv/bin/aos`. The launcher clears `PYTHONPATH`, so packages
from another Python on the machine (for example a ROS install) can't break the venv.

## How agents share context

Agents never share one big conversation: each has its own, kept small and focused.
Context moves through explicit channels:

1. **The brief.** Every agent's first message starts with a `<brief>`:
   - the user's overall goal, and the conversation so far for follow-ups;
   - its chain of command (`m0 → s1 → j3`) and the team with each agent's task and
     status;
   - the run's board;
   - long-term memories recalled for its task.
2. **Task down, report up.** The parent writes the task; the child's final reply is
   its report.
3. **Messages and the board** (`send_message`, `read_messages`). `to="all"` posts on
   the board, which every agent sees, including ones started later. `to="j2"` messages
   one running agent, such as a sibling working in parallel. New messages ride along
   on the receiver's next tool result, so nobody has to poll. `read_messages` can wait
   up to 120 s for a sibling.
4. **The shared workspace**, for real material such as files.
5. **Long-term memory** (`memory_write`, `memory_search`, `memory_forget`,
   `memory_restore`). It outlives goals.
   - Writing a note under an existing key **supersedes** the old note (the old version
     is kept in history). Notes can't pile up as four contradictory copies.
   - `memory_forget(key, reason)` (manager and seniors) retires a stale or wrong note.
     It is reversible with `memory_restore(key)`, audit-logged, and agents are told to
     tell the user what they retired. Built-in `aos:` notes and pinned notes can't be forgotten or
     overwritten by agents; only the user can change those.
   - Search is ranked (BM25, stemmed), so exact words aren't needed. It is lexical,
     not semantic. Unpinned notes lose rank with age (half-life 180 days, floor 50%);
     pinned and built-in notes are exempt.
   - Notes saved with `pinned=true` (standing facts, like your preferences) are in
     every brief.
   - Other notes are recalled when they share terms with the agent's task.
   - **The built-in manual** (`agentic_os/manual.py`) is part of memory too. Agents
     can't see the dashboard or read this code, so without it they don't know the
     system's own features. (They once wrote their own LinkedIn client and asked for
     the app's client secret in a terminal, because nobody had told them about
     Connections.)
     - An overview note is always in the brief.
     - Topic notes (attaching files, finding results, testing web pages, questions,
       budgets and Continue, learning, LinkedIn, secrets, what agents can't do) come
       in when the task's words match the note's topic words. Agents can also look
       them up: `memory_search("aos files")`.
     - The notes ship with the code, so they always describe the installed version.
       Keys starting with `aos:` are reserved, so agents can't overwrite them.
     - When you add a feature the user drives from the dashboard or console, add a
       note there.
6. **Self-reflection** (`system_report`, manager and seniors, read-only). Agents can't
   see `.aos`, so without this they can only guess how the system has been doing. The
   daemon hands the kernel a callback (`introspect.py`) that builds a report by
   *selecting* allow-listed fields: recent goals with status, cost, rating, feedback,
   council verdict and hat scores, errors and follow-up links, plus aggregates (counts,
   average cost, hat-score averages, a tool-error histogram of tool *names*) and the
   active lessons. It never opens `connections.json`, the token or `settings.json`, and
   never includes raw answers or tool arguments. Every free-text field is redacted
   (tokens, API keys, emails, passwords), clipped and wrapped in `<untrusted>` tags,
   because it is data and not instructions. Under `aos run` there is no daemon, so the
   tool says it is unavailable. Every call is audit-logged.
7. **The council** sees a dossier: the report plus the full text of the files written.

## Talking with the agents

- **They can ask you.** Managers and seniors have `ask_user` for choices only you can
  make: up to 4 questions at once.
  - The dashboard shows clickable options, with the agent's recommendation first, and
    a box to type your own answer. The goal is marked "needs you".
  - In the console, type the answer.
  - **By default they don't ask.** The setting `agents_decide` (Settings, on by
    default) makes `ask_user` return at once: the agent picks the safest reasonable
    option and lists every assumption in an "Assumptions" section of its final report.
    If it truly needs something only you have (a password, token, payment, login), it
    stops that part and says exactly what it needs. Each such question is logged
    (`ask_user_auto_decided`). A LinkedIn Publish and desktop or other approvals are not affected: they still ask.
    (Upgrades no longer ask when `auto_install_upgrades` is on, see Self-upgrade.)
  - With `agents_decide` off, or for anything that still asks, the wait is the setting
    `approval_wait_hours` (default 24, 0.5 to 168). After that the agent goes ahead and
    says what it assumed.
  - With `aos run` in a terminal, the question appears there.
- **They advise, not just execute.** When a goal can't be done as asked, the manager
  is told to find the realistic ways forward, recommend one, and let you choose. The
  council's green and blue hats send back a final answer that leaves you stuck.
- **You can reply.** Under a finished goal's answer, the dashboard has a Reply box
  (`/reply TEXT` in the console). The reply runs as a follow-up goal whose agents get
  the conversation so far. It's a thread: reply to the reply.
- **Continue a run that stopped early.** This covers a run that ran out of budget,
  was cancelled, or was interrupted.
  - Click **Continue** on it, with a new budget (`/continue [$]` in the console).
  - The new run gets a progress report: each agent's task, last report and files,
    what the council asked for, and the last commands. It picks up from there instead
    of starting over.
  - At 80% of the budget, agents are told to wrap up and report, so a run ends with
    a usable partial answer rather than being cut off (`Limits.budget_warning`).
- **Give them files.** Attach files to a goal in the dashboard. They land in
  `workspace/uploads/`, and the goal names them.
- **See what they made.** Each goal lists **Files from this goal**: the workspace
  files made or changed while it (or its thread) ran. **Files** in the header browses
  the whole workspace. **Open** shows a file in a new tab: web pages run there, and a
  folder opens as a site.
  - Pages are served at `/files/<files key>/<path>`. The files key is derived from the
    token but can only read the workspace, so a page never sees the real token.
  - Pages run under a CSP sandbox, which gives them their own origin: their scripts
    work, but they can't read the dashboard's storage or call the API as you.

## Learning from feedback

Agents improve from experience without retraining any model (`learning.py`).

1. **Signals.** These are recorded already:
   - your 👍 / 👎 and comment on a result (`/good` or `/bad [why]` in the console);
   - your answers to their questions;
   - follow-ups that correct an answer;
   - cancellations;
   - declined posts;
   - council verdicts, tool errors and cost.
2. **Reflection.** After each goal, and again when you rate it, a reviewer (Sonnet, on
   its own $0.15 budget, in the background) reads the episode. It adds, confirms,
   updates or retires **lessons**: preferences, practices that work, and things to
   avoid. Each lesson says which roles it's for.
3. **Use.**
   - Active lessons go into agents' briefs: every preference, plus the practices
     related to the task.
   - Your preferences also go to the council, so the hats judge by your taste.
4. **Control.**
   - A lesson you stated or rated is active at once. One the reviewer only inferred
     waits for a second episode.
   - The dashboard's **Learned** page lists every lesson with its evidence. You can
     edit, activate, retire, delete or add lessons, and your own are never changed by
     the reviewer.
   - Lessons can't loosen safety: approvals, budgets and the sandbox don't read them.

Stored in `.aos/lessons.json`. Per goal: `.aos/runs/<id>/learned.json`.

## Connections: LinkedIn

The dashboard's **Connections** panel takes access tokens you create in LinkedIn's
own [Token Generator](https://www.linkedin.com/developers/tools/oauth/token-generator).
- Tokens stay in `.aos/connections.json` (mode 600). Agents get tools, never the
  token, and it isn't written to logs.
- **`linkedin_profile`** reads your own profile through the Member Data Portability
  API.
  - LinkedIn offers this only to members whose profile location is in the EU/EEA or
    Switzerland.
  - Scope: `r_dma_portability_self_serve`.
- **`linkedin_post`** publishes a post through the Posts API: text, plus optional
  images from the workspace.
  - Images can be JPG, PNG or GIF, each with alt text. One image makes an image post;
    2 to 20 make a multi-image post.
  - Each image is uploaded through the Images API (`initializeUpload`, then a `PUT`).
    The post is retried a few times while LinkedIn processes the images.
  - Scopes: `openid profile w_member_social`.
  - The kernel shows you the exact text and the images (as thumbnails in the
    dashboard), and posts only if you click **Publish**. Nothing is uploaded before
    you click it.
  - Only exception (opt-in, off by default): Settings, **LinkedIn: publish scheduled
    posts without asking me** (`linkedin_auto_publish`). When on, a post from a goal a
    schedule started (also **Run now**) goes out with no click; the goal page and audit
    log record it (`linkedin_post` with `auto: true`, text, time, URN or error).
- **Editing your profile isn't possible.** LinkedIn's Profile Edit API is for
  approved partners only, so agents draft and you paste.

Code: `connectors.py`.

## Reliability notes (upgrade 20261212)

- **Review floor on `request_review`.** An agent asking the council directly gets the
  same kernel floor as `run_with_review`: work on agentic-os, external actions or
  user-facing files always gets the full council. An agent may raise the level, never
  lower it; unsure means full. Each raise logs `review_level_floor_applied`.
- **Evidence only when files were written.** The White hat treats a missing `## Evidence`
  block as must_fix only when the kernel recorded file writes (the dossier has the
  `kernel_check` line). Plans and answers without writes say `evidence: not expected`.
- **Evidence parsing is tolerant.** `evidence.py` accepts flattened or re-shaped blocks
  and no longer misreads heredoc bodies with apostrophes or `<<<` here-strings as written
  paths. `system_report` shows, per goal, up to 3 `evidence_fix_turn` reasons (120 chars,
  redacted, in `<untrusted>` tags) so a first-try rejection can be diagnosed.
- **Resume priority.** After a Claude usage limit, parked goals are released ahead of
  newer queued goals, still within `max_parallel_goals` and only as many as there are
  free slots.
- **Board tools are not outside actions.** `send_message` and `read_messages` don't stop
  auto-resume (a `mcp__aos__` prefix on a tool name is ignored when judging it); unknown
  tools, `linkedin_*`, connectors and browser/desktop clicks or typing still do. The list of
  internal tools (`recovery.INTERNAL_TOOLS`) is unchanged by this upgrade apart from that prefix handling.
- **Audit events.** `turn_allowance` (pid, role, max_turns), `budget_gate` (pass and
  refusal) and per-goal event counts in `system_report`.

## Self-upgrade: Agentic OS builds its own features

Ask the agents for something Agentic OS can't do yet, such as a new connection, a
dashboard view, or a change to how agents work. They build it into the system itself,
and you approve each upgrade before it's installed. This works on the bootable image,
where agentd is an installed package that systemd restarts. Code: `selfupgrade.py`.

1. **The source.** `agentic-os/` in the workspace is an editable copy of the
   installed Agentic OS: the package, `tests/` and `pyproject.toml`. The tests and
   project files ship inside the wheel, under `<venv>/share/agentic-os`. The built-in
   manual (`aos:self-upgrade`) tells the agents how to work on it and test it.
2. **The proposal.** The manager calls `propose_upgrade(summary)`. The kernel, not an
   agent, then:
   - snapshots the package into agentd's state, outside the workspace. It takes plain
     files of known types only: no symlinks, nothing huge;
   - diffs the snapshot against the installed package, in Python, so nothing from the
     workspace runs on the host;
   - runs the full test suite on the snapshot inside the sandbox. This needs **Agents'
     internet access** for the dependencies. If the suite fails, the agents get the
     failures and you aren't asked.
   - asks you **Install / Don't install**, showing the summary, the changed files, the
     test result and the full diff (`agentic-os-upgrades/<id>.diff` in Files). It warns
     you when safety-critical files change (`kernel.py`, `config.py`, `runtime.py`,
     `connectors.py`, `daemon.py`, `web.py`, `selfupgrade.py`) or when new packages
     would be installed.
3. **The install.** When the goal ends, agentd backs up the installed package
   (keeping the last 5 backups), swaps the new one in, and hands the restart to a
   watchdog run by `systemd-run`. The watchdog is a copy of the previous version's
   `selfupgrade.py`, so it doesn't depend on the new code. If the new agentd doesn't
   stay up for 10 seconds within 90, the watchdog puts the backup back, restarts
   again, and records the log.
4. **Your controls.** The dashboard's **Settings** panel turns self-upgrade on or
   off, lists the upgrades with their diffs, and has **Roll back the last upgrade**.

**You don't have to approve most upgrades.** The setting `auto_install_upgrades` (Settings >
Self-upgrade, on by default): once the tests pass on the snapshot, the upgrade is approved
without a question (audit event `upgrade_approved` with `auto: true`; the goal page and
Settings > Self-upgrade say "approved automatically"). It installs when no goal is running,
with the same backup and watchdog rollback, and **Roll back the last upgrade** works as ever.
This holds **even when the upgrade changes safety-critical files** (`proposal["protected"]`,
including approval code) or adds new PyPI packages or a dependency line that can't be read with
certainty: you decided to automate and not be asked. Instead the audit event records
`protected` (the changed protected files), `new_dependencies` and `diff`, and the goal page and
Settings > Self-upgrade say e.g. "Installed automatically. Changed safety-critical files:
kernel.py, selfupgrade.py. New packages: none." with a link to the diff. Safeguards that stay:
the full suite must pass, the backup, the watchdog rollback, the 7-day history and the Roll back
button. With `auto_install_upgrades` **off** it asks Install / Don't install as before.
A goal that is only waiting
for your answer (e.g. a LinkedIn Publish, up to `approval_wait_hours`) doesn't hold new
goals back, but an approved upgrade installs only after it ends, because a restart would
lose its question. While that holds an install back, the status field `install_waiting_on`
(`[{goal, question, timeout_at}]`, otherwise `null`) is set and the goal page and
Settings > Self-upgrade show **Install waiting: goal X is waiting for your answer**; the install
proceeds when you answer, the question times out, or you cancel that goal. Public LinkedIn posts always ask (`linkedin_post`; the opt-in
`linkedin_auto_publish` is unchanged).

**If you aren't there to answer.** The question waits `approval_wait_hours` (default 24). An upgrade that passed its
tests and wasn't answered is kept (status *awaiting approval*, 7 days) with the SHA-256 of its
snapshot. In **Settings > Self-upgrade** it has **Install** and **Don't install** buttons;
no new goal is needed. Install needs the same dashboard token as every other action, and is
refused if the snapshot changed since it was tested, a newer upgrade replaced it, another
upgrade is waiting or installing, or it expired. Then it installs as above (when no goal is
running, with backup and rollback). Agents can't click it. API: `POST /api/self/<id>/install`
and `/dismiss`. (The terminal console doesn't list waiting upgrades yet.)

Your approval is the safety gate. An upgrade could change anything, including the
approval code itself, which is why safety-critical changes are flagged. The source of
truth then lives in the VM. To bring its changes back to this repository, download
`agentic-os/` from Files, or use the `agentic-os` Claude skill's `fetch`.

## Schedules: goals that run by themselves

The dashboard's **Schedules** button (top bar) lists recurring goals. Add one with a
name, goal text, time of day, time zone (IANA name, default: the machine's zone from `TZ`, `/etc/timezone` or
`/etc/localtime`, else UTC; always stored explicitly), weekdays and budget
(default $2.00, at most $20, at least $0.10); at most 10 schedules. There is no total
daily spending cap: the worst case is 10 x $20 a day. Each schedule has **Run now**, **Disable/Enable**,
**Edit** and **Delete**, and shows its next run time. agentd checks them every 30 s and
queues a normal goal (marked `schedule` in the goal list) exactly as if you had clicked
Run, so budgets, approvals and the sandbox apply unchanged: a scheduled LinkedIn post still
waits for your Publish click, unless you turn on the opt-in Settings switch **LinkedIn: publish scheduled posts without asking me** (off by default). With it on, `linkedin_post` from a goal that a schedule queued (including **Run now**) publishes at once and is logged on the goal page as auto-published; goals you start yourself still ask. Only the first post of each scheduled goal is auto-published, remembered across resumes and restarts; later ones ask. The time is the schedule's own slot; you choose it.

- Each slot runs once. A slot is remembered (`last_slot`) before its goal is queued, so a
  restart can't repeat it. If agentd was down at the time, the goal runs once when it is back,
  as long as it is still the same local day; earlier days are never made up.
- If queueing fails after the slot was marked, the error is stored in `last_error` and shown
  on the schedule; that slot is not retried.
- A schedule doesn't queue a new goal while its previous run is queued or running.
- Times are computed in the schedule's time zone with `zoneinfo`, so daylight saving
  shifts are followed.
- State is in `.aos/schedules.json` (atomic writes). API: `GET/POST /api/schedules`,
  `POST /api/schedules/<id>` (edit), `/delete`, `/run`, with the same bearer token as the
  other endpoints (the token is sent in a header, never as a cookie, so cross-site requests
  can't carry it; like the existing endpoints there is no Origin check). Code: `agentic_os/schedules.py`, `Daemon.check_schedules`.

## Always on: agentd, the console and the dashboard

### The dashboard at a glance

- **Needs you:** a yellow "N need you" badge in the top bar (and "(N) Agentic OS" in the browser tab) and a pinned "Needs you (N)" section at the top of the goal list: goals with a waiting question or a LinkedIn Publish / upgrade Install approval, and upgrades waiting for Install in Settings.
- **Goal list:** one line per goal with a short title (made from the goal text, no model call; "Continue..." goals show the original title plus "(continued)"), a search box, a filter, and Today / This week / Older groups.
- **Goal page:** the question or the answer comes first; the goal text follows with its original line breaks, collapsed to a few lines ("Show full goal").
- **New goal box:** bigger; **Attach files** or drag files onto it; **Ctrl+Enter** runs; **Budget $** is the spending cap for that goal in API-equivalent dollars.
- **Settings:** grouped as Connections / Approvals and autonomy / Budget and parallel goals / Self-upgrade; setup steps fold away once a service is connected.


`aos run` handles one goal in the foreground. To run Agentic OS as a service:

```bash
./aos daemon --backend subscription          # agentd: goal queue + API + dashboard
./aos console                                # full-screen console (another terminal)
./aos submit "goal" --wait                   # or queue from scripts
./aos goals
```

- **agentd** (`daemon.py`) keeps a goal queue in `.aos/goals.json` and runs up to
  `max_parallel_goals` goals at the same time (see "Parallel goals" below).
  - Each goal gets its own folder (`.aos/runs/<id>/`: audit log, result, screenshots).
  - The workspace and long-term memory are shared, so later goals build on earlier
    ones.
  - A goal that was running when the daemon stopped is marked `interrupted`.
  - Shell commands always run in the container, since nobody is at a terminal to
    approve them.
- **API:** every call needs the token from `.aos/token` (created on first start,
  readable only by you).
- **Console** (`console.py`, pure stdlib curses; 16 colours, ASCII fallback when the
  locale isn't UTF-8 or `AOS_CONSOLE_GLYPHS=ascii`):
  - Layout: a header bar (Claude status, running goals with a marker, questions waiting,
    total spent, usage-limit pause / upgrade notices, dashboard `host:port` **without the
    token**), the goal list on the left, the detail pane on the right, a footer of key hints,
    a message line and the input line.
  - Goal list: one line per goal (status icon, short id, relative time, cost, text).
    Running goals and goals waiting for your answer are pinned at the top. Continue and
    follow-up runs sit under their goal as indented child rows and fold into one
    `N more runs: ...` row when there are more than two.
  - On the real screen (`TERM=linux`, tty1, UTF-8 locale) the console picks the `vga` glyph set by itself, because the Linux console font only has CP437 characters; `AOS_CONSOLE_GLYPHS=utf8` forces the fuller set (`●` `↳` `…`), `ascii` the plainest. With `aos console` the message line names the real token file (`<--home>/.aos/token`); the token itself is never drawn.
  - Child rows use `↳` on a UTF-8 locale, `└` with `AOS_CONSOLE_GLYPHS=vga` (only printable CP437 glyphs, running `►`, bullets `•`, cancelled `·`, failed `x` (CP437 glyphs of the Linux console's default map, no `×`); glyphs
    every VGA console font has), and `+-` in the ASCII fallback (non-UTF-8 locale or
    `AOS_CONSOLE_GLYPHS=ascii`). `AOS_CONSOLE_GLYPHS=fancy` also adds ✓ ✗ and a spinner. Running goals are marked `●` (`*` in ASCII, `►` with `vga`). `TERM=linux` with a non-UTF-8 locale falls back to plain ASCII; the list gives about 47% of the width at 160 columns, child rows are indented under the parent, and the status is shown by icon and colour only (no "running"/"waiting" text prefix).
  - Colours: green done, yellow running/paused/queued, red failed/halted/over budget, cyan
    questions, dim cancelled/stopped. The selected row is reverse video.
  - Detail: the activity in plain language ("m0 (manager) asked j1 (junior) to: ...",
    "j1 ran: ... exit 0", "Council: approved ..."); bookkeeping events are hidden.
    A question shows as a cyan card when its goal is selected (type its number and Enter, or type your own answer). Typed answers and number keys only ever go to the SELECTED goal: with any other goal selected the question is a single cyan banner line (`↑↓` to it), the prompt stays `goal >` and typing starts a new goal as usual. The header lists each goal once (`► 1 running: a41c9e │ ? 1 waiting for you: 7be210`). Links in answers show as `text <url>`; a single newline inside a paragraph is a space, a blank line or two trailing spaces/backslash is a line break. Every string drawn goes through one redaction function (`redact`), so the token (and any `?token=` value) shows as `[hidden]` even in the F2 debug view.
    Tab shows the finished answer with markdown rendered.
  - Keys: type a goal + Enter; Up/Down pick a goal; Tab activity/answer; PgUp/PgDn scroll;
    **F2** or `/debug` detailed (debug) view; **F3** or `/fold` expand/fold Continue runs;
    Ctrl-U clears the line; `/reply TEXT`, `/continue [$]`, `/good`, `/bad [why]`,
    `/cancel [id]`, `/login`, `/help`, `/quit` (`/q`, `/exit`).
  - The header shows `http://localhost:7979` (the console runs on the VM's own screen); `aos console --show-dashboard` shows the LAN address instead, and `AOS_CONSOLE_DASHBOARD_HOST=<host or IP>` shows another address. The token is never part of it and is in `<home>/.aos/token`. The question card is titled `? m0 asks you · goal 7be210`; the number keys and typed answers go to exactly the goal and question of the card on screen, and nothing is sent (with a short notice) if that question is no longer waiting.
  - Dashboard link: the screen never shows the access token, and `aos console
    --show-dashboard` does not print it either (the console strips it before drawing). Open
    `http://HOST:PORT/?token=<contents of .aos/token>` (the token file is `<home>/.aos/token`, where `<home>` is the daemon's `--home` or `$AOS_HOME`; `cat` it). There is no `aos dashboard` command.
- **Dashboard** (`ui/dashboard.html`): open `http://127.0.0.1:7878/?token=...`. It
  shows the goal list, a live agent tree, activity, the answer, and the council verdict
  with each hat's score. It's a single file with no external assets.

### Parallel goals, upgrades, duplicate continues, usage limit

- **Parallel goals.** The setting `max_parallel_goals` (1 to 4, default 2; dashboard
  Settings, "Goals at the same time") is how many goals run at once. Extra goals wait in
  the queue. A follow-up goal (`follow_up` set) and Continue wait until the goal they
  continue has finished, so a conversation stays in order. Running goals share the
  workspace; each run's agents are told which other goals are running (their goal text)
  and keep to their own files and folders. Each goal has its own budget, so total spend
  can reach N budgets. The dashboard header and goal list show every running goal, a
  question from any running goal shows in the header, and Cancel works per goal. The
  console header lists all running goals.
- **Limitation: shared workspace.** Parallel goals share one workspace. There is no
  file-level isolation or locking; keeping goals apart relies only on the prompt (agents
  are told about the other running goals and asked to keep to their own topic folder).
  Set `max_parallel_goals` to 1 for goals that touch the same files. Budgets, approvals
  and the sandbox still apply to each goal separately.
- **API shape.** `GET /api/state` returns `running` as a **list of goal ids** (`[]` when
  idle; it used to be one id or null), plus `max_parallel_goals`, `queue_paused_until`,
  `queue_pause_reason` and `installing`. Goal records gain `resume_at`, `pause_reason`
  (status `paused`) and `continuation_active`. The text status line (helper and
  `aos status`) is `running=nothing` when idle, else `running=<id1>,<id2>`.
- **Install only when idle.** An approved self-upgrade installs only when no goal is
  running. Once the install begins (`installing` is true), no new goals start; queued
  goals wait for the restarted agentd. The header shows "Installing upgrade".
- **No duplicate continues.** Continue on a goal whose continuation is already queued or
  running answers HTTP 409 (`A continuation of this goal is already queued or running
  (goal <id>).`), and the dashboard button is disabled.
- **Usage limit.** When Claude reports a usage limit, the goal becomes `paused` (with
  `resume_at`), and the queue pauses until the reset time plus a 2 minute margin (if the
  time can't be parsed: 30, then 60, then 120 minutes). Paused goals resume one at a
  time (within `max_parallel_goals`) with the same budget and the same approval gates.
  Each goal resumes automatically at most 3 times (`agentic_os/recovery.py`); after that,
  or with the setting `auto_resume_after_usage_limit` off, it ends as an error telling
  the user to click Continue. Each pause/resume is listed on the goal (`resume_log`).
  Whether a tool is an action outside the machine is declared on the tool itself
  (`recovery.declare`): kernel syscalls such as `send_message` and `read_messages` are
  internal and never stop auto-resume; connector tools (`linkedin_*`) are always outside,
  browser/desktop clicks and typing are outside, and an unknown or undeclared tool counts
  as outside (fail safe), so that goal is not resumed automatically.
- **Turns.** Every model call of an agent gets a fresh turn allowance (at least 10), so a
  revise round or continuation no longer dies with "Reached maximum number of turns (1)".

## Bootable Agentic OS

`image/` builds a disk image that boots straight into Agentic OS: no desktop, no
terminal app.

```
UEFI ─▶ GRUB ─▶ Linux kernel ─▶ systemd ─┬─ agentd.service    (0.0.0.0:7878, token-protected)
                                         ├─ aos-prepare       (first boot: fetch shell/browser images)
                                         ├─ docker            (the agents' containers)
                                         └─ tty1: autologin ─▶ aos console
```

```bash
image/build.sh            # -> build/agentic-os.img (Docker only, no sudo)
image/vm.sh start         # boot it in QEMU/KVM; dashboard http://127.0.0.1:7979
image/vm.sh shot boot     # screenshot of the VM screen -> build/boot.png
image/vm.sh stop          # (reset = also discard the VM's changes)
```

- **Contents:** Debian 12, the Linux kernel, systemd, Docker, and Agentic OS in
  `/opt/agentic-os/venv`, with the bundled `claude` CLI on the PATH.
- **User:** a single user, `agent` (uid 1000). It is logged in automatically on tty1,
  where the console starts. Alt+F2 gives an ordinary login. There are no passwords;
  `agent` has sudo, because the person at the console administers the machine.
- **First boot:**
  1. Wait for the console.
  2. Type `/login` to sign in to Claude.
  3. Give it a goal.

  The header shows the dashboard's LAN address with its token, so you can also drive it
  from a phone or laptop on the same network.
- **Real hardware:** write `build/agentic-os.img` to a USB stick of 16 GB or more
  (`sudo dd if=build/agentic-os.img of=/dev/sdX bs=4M conv=fsync status=progress`),
  boot with UEFI, and turn Secure Boot off (GRUB isn't signed).
- **v1 limits:**
  - wired network (DHCP) only, no Wi-Fi yet;
  - the root partition is a fixed 9 GiB rather than growing to fill the disk;
  - the image is x86_64 only.

## Tests

```bash
env -u PYTHONPATH .venv/bin/python -m pytest -q tests   # 813 tests
```

The tests use a scripted fake client, so they make no API calls and cost nothing.
The shell tests run real Docker containers. They check that:

- the network is blocked, the system is read-only, host paths are invisible, namespaces
  are blocked, and files get your uid;
- sessions keep their state and stay separate per agent and per session name;
- syntax errors and stdin readers don't hang, and timeouts kill the process but keep
  the session.

They skip when Docker isn't available. The browser was checked live: example.com
browsing worked, and the Docker host, 192.168.x, 10.x and 169.254.169.254 were all
refused by the proxy.

## Roadmap

Done: the Docker sandbox and parallel siblings.

Done: computer control (the sandboxed desktop and host mode).

Done: interfaces built for agents (persistent shell sessions and the Playwright MCP
browser with an egress proxy).

Done: agentd, the console, the dashboard and a bootable image.

Done: shared context (briefs, a message bus and board, ranked memory with recall),
questions to the user, follow-up threads and file uploads.

Done: a first self-upgrade from a self-audit: the subscription lockdown (kernel-only
tools, strict MCP config, fail-closed init check, and one bounded retry when the council
or reflector gets malformed JSON, then a clear error instead of an empty verdict), memory supersede-by-key with
`memory_forget`/`memory_restore`, the read-only `system_report`, and sharper agent
prompts (verify before relaying, untrusted data, topic folders, budget in the brief).

0. **Bootable image, v2.** Add Wi-Fi setup in the console, grow the root partition on
   first boot, and add an installer.

1. **The official computer-use toolset on the API backend.** Use
   `computer_toolset_20260801` (zoom, batched actions) when `--backend api`.
2. **Hand the browser to the user for sign-ins.** The agent pauses and the user
   signs in to a site in the sandboxed browser over noVNC. The agent continues in that
   session and never sees the password.
3. **Self-extension ("built by the agents").** Agents propose new tools in `tools/`.
   A tool loads only after the council approves it and its tests pass in the sandbox.
4. **Better memory.** Supersede, forget/restore and age decay are done. Still to do: semantic (embedding)
   search, a dashboard Memory panel (not built: edits happen through agents' memory tools) to edit and unpin notes, and a curator
   agent that merges and prunes notes.
   **Workspace file index.** Record which goal created which file, and propose tidying
   stray files (never auto-delete).
5. **Measure the learning.** Turn 👍 goals into a regression set. Re-run a sample when
   lessons change, and keep only changes that improve council scores and cost.

## License

MIT, see [LICENSE](LICENSE).
