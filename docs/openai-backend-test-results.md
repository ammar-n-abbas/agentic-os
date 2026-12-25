# OpenAI backend live test results

December 24, 2026. Fedora Linux 45, Python 3.15.3, `openai` 3.76.1, Docker 29.10.2.
Installed `.[dev]` in `.venv`, pulled `python:3.12-slim`, and built
`aos-runtime:latest` from the checked-in Dockerfile. All 15 targeted OpenAI tests
passed. The full offline suite passed with 829 passed and 1 skipped.

The costs below are sums of the per-call amounts in the local audit log, rounded
to six decimals per call. All three live runs exited with status `done` and had no
`llm_error` events. The runs used `https://api.openai.com/v1`.

1. **One agent, no tools — pass, $0.023552.**
   ```bash
   ./aos run "Reply with one sentence: what is 2 + 2?" --backend openai --budget 0.25 --no-web --no-final-review --quiet
   ```
   One completed `gpt-6.3-astra` response returned `2 + 2 = 4`.
2. **Tool calls and replay — pass, $0.068500.**
   ```bash
   ./aos run "List the files in the workspace, then write hello.txt containing 'hi' and read it back to confirm." --backend openai --budget 0.25 --no-web --no-final-review --quiet
   ```
   The completed run made 16 model calls. Later manager and junior calls reported
   cached input tokens. `workspace/hello/hello.txt` contained exactly `hi`.
   The guide originally expected `workspace/hello.txt` and now accepts a topic
   folder, which the kernel asks agents to use.
3. **Delegation, council and structured output — pass, $0.206050.**
   ```bash
   ./aos run "Write a small Python CLI, wordcount.py, that prints the number of words in a text file, with pytest tests. Keep it short." --backend openai --budget 1.50 --no-web --quiet
   docker run --rm --network none -v "$PWD/workspace:/w" -w /w aos-runtime:latest python -m pytest -q
   ```
   Astra delegated to two Luna juniors. The council used Sol as well and issued an
   `approve` verdict after revisions. The independent Docker run passed all three
   generated CLI tests.
4. **Billing comparison — pending.** Tests 1–3 totaled **$0.298102** in the local
   audit. The OpenAI Usage dashboard total was unavailable for comparison.
5. **Desktop screenshots — skipped.** This optional test was outside the setup request.
