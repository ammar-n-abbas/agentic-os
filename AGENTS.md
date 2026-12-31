# AGENTS.md

Instructions for coding agents (Codex CLI and others) working in this repository.

This is **Agentic OS**: a kernel that runs hierarchies of LLM agents (manager → seniors →
juniors) whose every action is a permission-checked, budgeted, audited syscall, with a
"Six Thinking Hats" review council. `README.md` is the full reference.

## Current task: live-test the OpenAI backend

The `openai-backend` branch adds `--backend openai` (`agentic_os/openai_backend.py`).
It passes its offline tests, but it has **never been run against the real OpenAI API**.
Your job is to run it live, find where it differs from the real API, and fix it.

Follow **[docs/testing-openai-backend.md](docs/testing-openai-backend.md)** step by step.

## Rules

- **Never print, log, echo or commit `OPENAI_API_KEY`** or any other secret. Don't run
  `env`, `printenv` or `set` with no arguments. To check that the key is set, use
  `test -n "$OPENAI_API_KEY" && echo set || echo missing`.
- **Every live run costs real money.** Use the budgets given in the test guide. Never
  raise a budget above $2 without asking the user.
- Work on the `openai-backend` branch. Commit fixes there in small, separate commits.
  Don't push to `upstream`, and don't open pull requests unless the user asks.
- Don't change the kernel's safety checks (`kernel.py` permissions, `config.py`
  capabilities, the council's review floor) to make a test pass. If one is in the way,
  stop and report.

## Commands

```bash
python3 -m venv .venv && .venv/bin/pip install -e '.[dev]'   # dev includes openai
./aos run "<goal>" --backend openai --budget 0.25 --no-web   # always use ./aos, not python -m
./aos ps                                                     # process table of the last run
./aos log -n 80                                              # audit trail (.aos/audit.jsonl)
.venv/bin/python -m pytest -q                                # full test suite (offline)
```

Run tests with the venv's Python. The test suite needs no API key and no network.
