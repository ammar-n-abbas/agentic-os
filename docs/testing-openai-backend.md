# Live-testing the OpenAI backend

`--backend openai` (`agentic_os/openai_backend.py`) runs Agentic OS's agents and
council on OpenAI models through the Responses API. It was written from OpenAI's
documentation and is covered by offline tests (`tests/test_openai_backend.py`),
including one round trip through the real `openai` SDK with only HTTP faked. See the
[live test results](openai-backend-test-results.md) for the recorded validation.

Total cost if everything works: about **$2.50** of OpenAI API credits.

## How the backend works (what to keep in mind while testing)

- Same design as the Claude API backend (`ApiBackend` in `llm.py`): the kernel runs the
  tool loop. The model gets only the kernel's tools, as `function` tools with
  `strict: true`; none of OpenAI's built-in tools. Each tool call goes through
  `Kernel.syscall`.
- **Stateless:** every request sets `store=false` and
  `include=["reasoning.encrypted_content"]`. Each agent process keeps its own list of
  input items (`proc.messages`): the user message, then every output item of every
  response (reasoning, function_call, message) in order, then a `function_call_output`
  per call. The whole list is sent again on each turn.
- **Council and reflector** calls use `structured()`: no tools, `text.format` with a
  `json_schema` (`strict: true` when the schema allows it).
- **Models and prices** are in `OPENAI_TIERS` in `agentic_os/config.py`: manager
  `gpt-6.3-astra` (effort high), senior `gpt-6.2-sol` (medium), junior `gpt-6-luna`
  (low). Cost is computed in `OpenAIBackend.cost_of()` from `usage`.
- **Each `llm_call` audit event** records `model`, `stop_reason` (the response status),
  `incomplete_reason`, `cost_usd`, `spent_usd`, `input_tokens`, `output_tokens`,
  `cache_read_input_tokens` (OpenAI's cached tokens), `cache_creation_input_tokens`,
  `reasoning_tokens` and `role`. API errors are logged as `llm_error`.

## Things the docs left unclear (check these first)

These were not fully confirmed from OpenAI's documentation. Each one is a likely place
for a live failure:

1. **Replaying output items as input with `store=false`.** `as_input_item()` turns SDK
   objects into dicts with `model_dump(exclude_unset=True, by_alias=True, mode="json")`.
   The API might reject a field that is valid in output but not in input, or an item
   `id` that refers to an unstored response. If so, the error will be a 400 on the
   *second* call of an agent. Fix it in `as_input_item()` (for example drop `id`, or
   `status`, from replayed items) and add a test.
2. **Strict function schemas.** Every kernel tool is sent with `strict: true`
   (`test_kernel_tool_schemas_are_strict_compatible` checks the local rules). A
   rejected schema gives a 400 on the *first* call naming the tool.
3. **`reasoning.effort` values per model.** The models page lists `low`/`medium`/
   `high`/`xhigh`/`max` for Astra and Sol, and `none` through `max` for Luna. If one is
   rejected, change the tier's `effort` in `config.py`.
4. **`prompt_cache_key`** is set to `aos-<pid>`. If it's rejected, remove it in
   `OpenAIBackend.call()`.
5. **Whether `input_tokens` includes cached and cache-write tokens.** `cost_of()`
   assumes it does. Compare the run's total `cost_usd` with the usage shown on the
   OpenAI dashboard (Usage page) for the same time window. Expect small differences;
   a factor of 2 or more means the formula is wrong.
6. **Screenshots in `function_call_output`** (`input_image` with a PNG data URL). Only
   used by the desktop tools (`--desktop docker`). Optional test 5 covers it.

## Setup

1. **Clone and switch to the branch:**
   ```bash
   git clone git@github.com:yzukerman/agentic-os.git && cd agentic-os
   git switch openai-backend
   ```
2. **Python 3.10 or later, with the dev extra** (it includes `openai`):
   ```bash
   python3 -m venv .venv && .venv/bin/pip install -e '.[dev]'
   ```
3. **Docker**, running, for the agents' shell sandbox. Check with
   `docker run --rm hello-world`. The first run builds the `aos-runtime:latest` image
   from `agentic_os/runtime_image/Dockerfile`. If Docker isn't available, tests 1 and 2
   still work (agents can write files but their shell commands will fail), so say so in
   the results. Behind a TLS-intercepting proxy, the image build's `pip install` fails
   with a certificate error: see the proxy section below and report it to the user.
4. **The API key**, set by the user in the shell that runs the agent. Check it without
   printing it:
   ```bash
   test -n "$OPENAI_API_KEY" && echo set || echo missing
   ```
   If it's missing, stop and ask the user to set it. Never ask them to paste it into
   the chat.
5. **The coding agent needs network and Docker access** to run live tests: the `aos`
   process calls `api.openai.com` and starts containers. If your sandbox blocks either,
   ask the user to allow it for these commands.
6. **Offline tests first.** All must pass before any live run:
   ```bash
   .venv/bin/python -m pytest -q tests/test_openai_backend.py   # 15 tests
   .venv/bin/python -m pytest -q                                # full suite
   ```

### If HTTPS fails with `certificate verify failed`

This only happens on a network that intercepts TLS (a corporate proxy such as Netskope
or Zscaler). The `openai` SDK (3.x, via `httpx2`/`httpcore2`) trusts the operating
system's certificate store on macOS and Windows, so a proxy certificate installed there
by IT already works. On Linux it uses the system bundle. `SSL_CERT_FILE` replaces both,
so a bundle set there must also contain the normal public roots. On Linux, for example
(ask the user for the proxy's root certificate as a PEM file):
```bash
cat /etc/ssl/certs/ca-certificates.crt /path/to/proxy-root.pem > ca-bundle.pem
export SSL_CERT_FILE="$PWD/ca-bundle.pem"
```
Don't commit the bundle or the certificate.

Quick check that TLS to OpenAI works (no key is sent; a 401 means TLS is fine):
```bash
.venv/bin/python -c "import httpx2; print(httpx2.get('https://api.openai.com/v1/models').status_code)"
```

The agents' shell container is a separate matter: it only needs extra certificates
if agents get network access (`--shell-net`), which these tests don't use.

## Summarising a run

After each live run, summarise its model calls with this (it reads only the last run in
`.aos/audit.jsonl`, which is appended to across runs):

```bash
.venv/bin/python - <<'EOF'
import json
rows = [json.loads(l) for l in open(".aos/audit.jsonl")]
start = max(i for i, r in enumerate(rows) if r.get("event") == "run_start")
for r in rows[start:]:
    e = r.get("event")
    if e == "llm_call":
        print(f"{r.get('pid', ''):10} {r.get('model', ''):15} {str(r.get('stop_reason')):10} "
              f"in={r.get('input_tokens')} cached={r.get('cache_read_input_tokens')} "
              f"out={r.get('output_tokens')} reasoning={r.get('reasoning_tokens')} "
              f"${r.get('cost_usd')}")
    elif e in ("llm_error", "verdict", "run_end", "evidence_check", "tool_leak"):
        print(f"[{e}] " + json.dumps({k: v for k, v in r.items() if k not in ("ts", "event")})[:300])
EOF
```

## Test plan

Run the tests in order. Stop at the first failure, fix it (with a regression test in
`tests/test_openai_backend.py`), rerun the offline suite, then rerun the failed live
test. Record every run in the results file (see the end).

### Test 1: one agent, no tools needed ($0.25)

```bash
./aos run "Reply with one sentence: what is 2 + 2?" --backend openai --budget 0.25 \
    --no-web --no-final-review
```
**Pass if:** exit code 0, status `done`, the answer says 4; the summary shows `m0` on
`gpt-6.3-astra` with `stop_reason` `completed` and a non-zero `cost_usd`; no
`llm_error`. This checks the basic request, the key, the model ID, `reasoning.effort`
and `prompt_cache_key` (unclear points 3 and 4).

### Test 2: tool calls and replay ($0.25)

```bash
./aos run "List the files in the workspace, then write hello.txt containing 'hi' and \
read it back to confirm." --backend openai --budget 0.25 --no-web --no-final-review
```
**Pass if:** `hello.txt` in the workspace contains `hi`. The agent may create it in a
topic folder, such as `workspace/hello/hello.txt`. The summary shows several `llm_call`s
for the same agent with no `llm_error` between them; the second and later calls show
`cached` > 0 (prompt caching works). This checks strict function schemas and replaying
reasoning and function-call items (unclear points 1 and 2). A 400 on the second call
points to `as_input_item()`.

### Test 3: delegation, the council and structured output ($1.50)

```bash
./aos run "Write a small Python CLI, wordcount.py, that prints the number of words in \
a text file, with pytest tests. Keep it short." --backend openai --budget 1.50 --no-web
```
**Pass if:** `./aos ps` shows the manager on `gpt-6.3-astra` and at least one senior
(`gpt-6.2-sol`) or junior (`gpt-6-luna`); `verdict` events appear with a `decision` of
`approve`, `revise` or `reject` (not "council review unavailable"); the files exist
in `workspace/` and their tests pass when run in the sandbox:
```bash
docker run --rm --network none -v "$PWD/workspace:/w" -w /w aos-runtime:latest python -m pytest -q
```
Status `budget_exceeded` is acceptable if the work and at least one verdict exist: the
council is expensive on small goals with every backend. This checks `structured()`,
`text.format` and strict JSON schemas (unclear point 2 for the council formats).

### Test 4: cost check (no new run)

Compare the sum of `cost_usd` over tests 1-3 with the OpenAI dashboard's usage for the
same period (unclear point 5). Report both numbers.

### Test 5 (optional): screenshots ($0.50)

Only if the user wants it and Docker works. It starts a sandboxed Linux desktop:
```bash
./aos run "Take a screenshot of the desktop and describe what you see in one sentence." \
    --backend openai --budget 0.50 --desktop docker --no-final-review
```
**Pass if:** the answer describes a desktop, and there's no `llm_error`. This checks
`input_image` in `function_call_output` (unclear point 6). Stop the desktop afterwards
with `./aos desktop stop`.

## Results

Write the results to `docs/openai-backend-test-results.md` and commit it together with
any fixes:

- date, machine OS, Python and `openai` versions (`.venv/bin/pip show openai`);
- for each test: the command, pass or fail, the run's total cost, and for failures the
  exact error and what you changed;
- the test 4 comparison;
- anything else that surprised you.

Don't include the API key, account or organisation IDs, or the contents of the user's
files in the results.
