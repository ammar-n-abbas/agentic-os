# Your first goal with Agentic OS

Agentic OS takes a goal and runs a team of model agents to produce an answer or a
deliverable. You describe what should exist at the end and how to check it. Agentic
OS manages the work and gives you the files, the review, and a record of what ran.

This walkthrough builds a tiny word-count command, then checks the generated
program yourself. It uses the terminal, the OpenAI backend, and a Docker sandbox.

## When to use it

| If you need to… | A good starting point |
| --- | --- |
| Build a small tool, write tests, and review the result | Give Agentic OS a goal with a named deliverable and a test you can run. |
| Repeat a defined task, such as turning supplied CSV files into a checked report | Run a single goal first. Consider the daemon and a schedule once the workflow is reliable. |
| Get a quick answer or draft a paragraph | Use a chat assistant. The extra agent calls and review usually add little to a one-step task. |
| Change production data, publish something, or handle confidential inputs | Start with a draft, sample data, or a dry run. Check what the backend receives and keep the final decision with a person. |

## What happens when you submit a goal

1. The **manager** reads the goal, decides what work is needed, and can delegate to
   **seniors** or **juniors**. A simple goal may need only one agent.
2. The agents work in the **workspace**, where they can leave files for you and for
   one another. The **kernel** checks which tools each role can use and records tool
   calls and model costs in the audit log. With the default Docker shell, commands
   run in a container with the workspace mounted and shell networking disabled.
3. When a review is required, the **council** examines the work. A full review uses
   several critics and a chair. The verdict can approve, request changes, or reject
   the work. Read the verdict alongside the evidence and verify the result yourself.

The **backend** chooses the model provider and billing method. The **budget** is a
per-goal spending threshold. Calls already in progress can take spending past it,
especially when agents work in parallel.

## 1. Set up the tutorial

Start in a checkout that includes `--backend openai`. You'll need Python 3.10 or
later, a running Docker daemon, and OpenAI API credentials with access to the models
configured in the checkout.

From the repository root, create the virtual environment and build the shell image:

```bash
python3 -m venv .venv
.venv/bin/pip install -e '.[openai]'
docker build -t aos-runtime:latest agentic_os/runtime_image
./aos run --help
```

The build downloads the container's tools, including pytest. During the tutorial,
the agents' shell has no network access. Agentic OS itself still connects to the
model API, and the model calls use API credits.

Make sure `OPENAI_API_KEY` is exported in the shell running this walkthrough. You can
check without displaying its value:

```bash
test -n "$OPENAI_API_KEY" && echo set || echo missing
```

The [README's backend section](../README.md#run-it) also covers Claude API credentials
and Claude Code sign-in. The rest of the walkthrough uses `--backend openai`.

## 2. Give the manager a goal

Create a fresh tutorial directory so its workspace and logs are separate from your
other runs. Keep using the same terminal for the remaining commands.

```bash
AOS_BIN="$PWD/aos"
mkdir -p .aos
tutorial_dir=$(mktemp -d "$PWD/.aos/tutorial.XXXXXX")
cd "$tutorial_dir"
```

Submit a goal with specific filenames, behavior, and a test requirement:

```bash
"$AOS_BIN" run 'Create wordcount/wordcount.py and wordcount/test_wordcount.py in the workspace. The CLI should take one UTF-8 text file path and print the number of whitespace-separated words. Use only the Python standard library for the CLI. Add pytest cases for an empty file, mixed whitespace, and Unicode. Run the tests in the sandbox and report the command and result.' \
  --backend openai --budget 1.50 --no-web
```

The command runs in the foreground and prints activity as it happens. The run can
delegate the work, run commands, and revise files after review. `--no-web` removes
the browser tool. The terminal prints the final answer, status, and recorded spend.

## 3. Inspect the work and run the tests yourself

From the tutorial directory:

```bash
"$AOS_BIN" ps
"$AOS_BIN" log -n 60
ls -l workspace/wordcount
```

`ps` shows the last run's agents and their statuses. Use `log` to find the commands
that ran, model calls, errors, and any `verdict` events. Look for the actual test
result in addition to the agent's report. The full audit is in `.aos/audit.jsonl`
inside the tutorial directory.

Run the generated tests with networking disabled and the workspace mounted read-only:

```bash
docker run --rm --network none -e PYTHONDONTWRITEBYTECODE=1 \
  -v "$PWD/workspace:/w:ro" -w /w aos-runtime:latest \
  python -m pytest -q -p no:cacheprovider wordcount/test_wordcount.py
```

Your first goal is complete when both files exist, the independent test command
passes, and the result matches the requested behavior. The exact wording, agent
count, and cost can vary from run to run. A similar goal passed during the
[live OpenAI validation](openai-backend-test-results.md).

If the run stops early, read the terminal status and audit before spending more.
For `budget_exceeded`, check which files were saved and what remains. A new
foreground run in the same directory can use the files already in `workspace/`.
Tell it what exists and ask for the smallest remaining step. If Docker fails,
start the daemon and check `docker info` before retrying. If the API rejects the
request, check the credential, model access, and available API credits.

## Apply the same pattern to your own work

Give the agent team four things: **the input**, **the output**, **the constraints**,
and **the acceptance check**. For example:

> Read `input/orders.csv`. Save a daily totals report to `reports/orders.md`.
> Work from the supplied CSV only. Check that the daily totals add up to the sum
> of the input rows and report any rows you skipped.

Place input files inside the workspace, run one goal with a small budget, and
inspect what the agents did. For queued goals, a dashboard, or recurring work,
see [running Agentic OS as a service](../README.md#always-on-agentd-the-console-and-the-dashboard)
and [schedules](../README.md#schedules-goals-that-run-by-themselves).
