"""Command line.

  aos run "goal"          one goal, in the foreground (this terminal)
  aos daemon              agentd: the always-on service (queue + API + dashboard)
  aos console             full-screen console for a running agentd
  aos submit "goal"       queue a goal on agentd       aos goals   list them
  aos status              running=nothing, or running=<id>,<id>
  aos log / ps / desktop  inspect the last foreground run, manage the desktop
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from pathlib import Path

from .config import Settings


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="aos", description="Agentic OS")
    sub = ap.add_subparsers(dest="cmd", required=True)

    run = sub.add_parser("run", help="give the manager agent a goal")
    run.add_argument("goal")
    run.add_argument("--workspace", default="workspace")
    run.add_argument("--budget", type=float, default=2.00, help="max USD for this run")
    run.add_argument("--shell", choices=["docker", "host"], default="docker",
                     help="docker: persistent shell sessions in a container, no network unless --shell-net (default). "
                          "host: your real shell, every command needs approval")
    run.add_argument("--shell-net", action="store_true",
                     help="give the shell container network access (e.g. for pip install)")
    run.add_argument("--no-web", action="store_true",
                     help="don't give agents the browser")
    run.add_argument("--approve-shell", action="store_true",
                     help="ask before every shell command, even in the sandbox")
    run.add_argument("--auto-approve-shell", action="store_true",
                     help="never ask, even with --shell host (not recommended)")
    run.add_argument("--desktop", choices=["off", "docker", "host"], default="off",
                     help="give agents a computer to control. docker: a sandboxed Linux "
                          "desktop you watch at http://localhost:6080. host: YOUR real "
                          "desktop (failsafe: mouse to the top-left corner)")
    run.add_argument("--parallel", type=int, default=4,
                     help="max sibling agents at once (1 disables delegate_parallel)")
    run.add_argument("--no-final-review", action="store_true")
    run.add_argument("--backend", choices=["api", "subscription", "openai"], default="api",
                     help="api: Console API credits. subscription: your Claude plan via "
                          "the Claude Agent SDK (personal use only). openai: OpenAI API "
                          "credits (OPENAI_API_KEY)")
    run.add_argument("-q", "--quiet", action="store_true", help="don't stream the audit log")

    log = sub.add_parser("log", help="show the audit log")
    log.add_argument("-n", type=int, default=40)

    sub.add_parser("ps", help="show the process table from the last run")

    home_help = "Agentic OS home: holds workspace/ and .aos/ (default: $AOS_HOME or .)"
    dmn = sub.add_parser("daemon", help="run agentd, the always-on service")
    dmn.add_argument("--home", default=os.environ.get("AOS_HOME", "."), help=home_help)
    dmn.add_argument("--host", default="127.0.0.1",
                     help="address to serve on (0.0.0.0 = reachable from the LAN)")
    dmn.add_argument("--port", type=int, default=7878)
    dmn.add_argument("--backend", choices=["api", "subscription", "openai"],
                     default="subscription")
    dmn.add_argument("--budget", type=float, default=2.00, help="default USD cap per goal")
    dmn.add_argument("--desktop", choices=["off", "docker"], default="off")
    dmn.add_argument("--no-web", action="store_true")
    dmn.add_argument("--shell-net", action="store_true",
                     help="give the agents' shell container network access by default "
                          "(the dashboard setting overrides it)")

    con = sub.add_parser("console", help="full-screen console for agentd")
    con.add_argument("--home", default=os.environ.get("AOS_HOME", "."), help=home_help)
    con.add_argument("--url", default="http://127.0.0.1:7878")
    con.add_argument("--show-dashboard", action="store_true",
                     help="show the dashboard's LAN address (with token) in the header")

    smt = sub.add_parser("submit", help="queue a goal on agentd")
    smt.add_argument("goal")
    smt.add_argument("--budget", type=float)
    smt.add_argument("--wait", action="store_true", help="wait and print the answer")
    smt.add_argument("--home", default=os.environ.get("AOS_HOME", "."), help=home_help)
    smt.add_argument("--url", default="http://127.0.0.1:7878")

    gls = sub.add_parser("goals", help="list goals on agentd")
    gls.add_argument("--home", default=os.environ.get("AOS_HOME", "."), help=home_help)
    gls.add_argument("--url", default="http://127.0.0.1:7878")

    sts = sub.add_parser("status", help="one line: running=nothing or running=<id>,<id>")
    sts.add_argument("--home", default=os.environ.get("AOS_HOME", "."), help=home_help)
    sts.add_argument("--url", default="http://127.0.0.1:7878")

    desk = sub.add_parser("desktop", help="start or stop the sandboxed desktop")
    desk.add_argument("action", choices=["start", "stop", "url"])
    desk.add_argument("--workspace", default="workspace")

    args = ap.parse_args(argv)
    state = Path(".aos")

    if args.cmd == "daemon":
        from .daemon import Daemon
        from .llm import default_client
        d = Daemon(Path(args.home), backend=args.backend, budget=args.budget,
                   desktop=None if args.desktop == "off" else args.desktop,
                   web=not args.no_web, make_client=default_client,
                   shell_network=args.shell_net)
        d.run_forever(args.host, args.port)
        return 0

    if args.cmd in ("console", "submit", "goals", "status"):
        token_file = Path(args.home) / ".aos" / "token"
        if not token_file.exists():
            print(f"no agentd token at {token_file}; start the daemon first "
                  "(aos daemon), or pass --home", file=sys.stderr)
            return 2
        token = token_file.read_text().strip()
        from .console import Api, local_ip, run_console
        api = Api(args.url, token)
        if args.cmd == "console":
            dash = None
            if args.show_dashboard:
                port = args.url.rsplit(":", 1)[-1].strip("/")
                dash = f"http://{local_ip()}:{port}/?token={token}"
            run_console(args.url, token, dash, str(token_file))
            return 0
        if args.cmd == "status":
            from .console import status_line
            print(status_line(api.get("/api/state")))
            return 0
        if args.cmd == "goals":
            for g in api.get("/api/state")["goals"]:
                print(f"{g['id']}  {g['status']:<15} ${g['spent_usd']:<7.2f} {g['goal'][:70]}")
            return 0
        g = api.post("/api/goals", {"goal": args.goal, "budget": args.budget})
        print(f"queued {g['id']}")
        if args.wait:
            while (d := api.get(f"/api/goals/{g['id']}"))["status"] in ("queued", "running"):
                time.sleep(2)
            print(f"{d['status']}  ${d['spent_usd']}\n\n{d.get('answer') or d.get('error')}")
        return 0

    if args.cmd == "log":
        path = state / "audit.jsonl"
        lines = path.read_text().splitlines()[-args.n:] if path.exists() else []
        print("\n".join(lines) or "(no audit log yet)")
        return 0

    if args.cmd == "ps":
        path = state / "last_run.json"
        if not path.exists():
            print("(no runs yet)")
            return 0
        data = json.loads(path.read_text())
        print(f"{'PID':<6}{'ROLE':<9}{'MODEL':<20}{'PARENT':<8}{'STATUS':<9}{'TURNS':<6}FILES")
        for p in data["processes"]:
            print(f"{p['pid']:<6}{p['role']:<9}{p['model']:<20}{str(p['parent']):<8}"
                  f"{p['status']:<9}{p['turns']:<6}{', '.join(p['files'])}")
        print(f"\nstatus={data['status']}  backend={data.get('backend', 'api')}  "
              f"spent=${data['spent_usd']}")
        return 0

    if args.cmd == "desktop":
        from .desktop import Desktop
        d = Desktop("docker", Path(args.workspace).resolve())
        if args.action == "stop":
            d.stop()
            print("desktop stopped")
        else:
            if args.action == "start":
                Path(args.workspace).mkdir(parents=True, exist_ok=True)
                d.start()
            print(f"watch the desktop: {d.url}")
        return 0

    from .kernel import Kernel
    from .llm import default_client

    settings = Settings(workspace=args.workspace, review_final_answer=not args.no_final_review)
    settings.limits.max_cost_usd = args.budget
    settings.limits.shell_mode = args.shell
    settings.limits.shell_network = args.shell_net
    settings.limits.max_parallel = args.parallel
    if args.approve_shell:
        settings.limits.shell_requires_approval = True
    elif args.auto_approve_shell:
        settings.limits.shell_requires_approval = False

    import anthropic

    desktop = None if args.desktop == "off" else args.desktop
    if desktop == "host":
        from .desktop import Desktop, DesktopError
        try:
            Desktop("host", Path(args.workspace).resolve()).start()  # checks xdotool, DISPLAY
        except DesktopError as e:
            print(f"Can't use the host desktop: {e}", file=sys.stderr)
            return 2
        if not _confirm_host_desktop():
            print("cancelled", file=sys.stderr)
            return 2
    if desktop == "docker":
        print("Desktop: the agents' screen appears at "
              "http://localhost:6080/vnc.html?autoconnect=1&resize=scale once one starts "
              "using it.")

    client = default_client() if args.backend == "api" else None
    oai = None  # the openai module, for its exception types
    if args.backend == "openai":
        client, oai, err = _openai_client()
        if err:
            print(err, file=sys.stderr)
            return 2
    kernel = Kernel(client, settings, echo=not args.quiet, backend=args.backend,
                    desktop=desktop, web=not args.no_web,
                    ask=_ask_in_terminal if sys.stdin.isatty() else None,
                    connectors=_connectors())
    try:
        result = kernel.run(args.goal)
    except (anthropic.AuthenticationError, TypeError) as e:
        if isinstance(e, TypeError) and "authentication" not in str(e):
            raise
        print("No Claude API credentials found. Run `ant auth login`, "
              "or set ANTHROPIC_API_KEY.", file=sys.stderr)
        return 2
    except anthropic.APIStatusError as e:
        if "credit balance" in str(e.message).lower():
            print("Your Console organization has no API credits. Add some under "
                  "Billing at https://platform.claude.com, then run again.", file=sys.stderr)
        else:
            print(f"Claude API error {e.status_code}: {e.message}", file=sys.stderr)
        print(f"(spent before the error: ${kernel.backend.spent_usd:.4f}; see `aos log`)",
              file=sys.stderr)
        return 3
    except anthropic.APIConnectionError:
        print("Couldn't reach the Claude API. Check your network connection.", file=sys.stderr)
        return 3
    except Exception as e:
        if oai is not None and isinstance(e, oai.AuthenticationError):
            print("OpenAI rejected the API key. Check OPENAI_API_KEY.", file=sys.stderr)
            return 2
        if oai is not None and isinstance(e, oai.APIStatusError):
            print(f"OpenAI API error {e.status_code}: {e.message}\n"
                  f"(spent before the error: ${kernel.backend.spent_usd:.4f}; see `aos log`)",
                  file=sys.stderr)
            return 3
        if oai is not None and isinstance(e, oai.APIConnectionError):
            print("Couldn't reach the OpenAI API. Check your network connection.",
                  file=sys.stderr)
            return 3
        if args.backend != "subscription" or not type(e).__module__.startswith("claude_agent_sdk"):
            raise
        print(f"Claude Agent SDK error ({type(e).__name__}): {e}\n"
              "Check that Claude Code is signed in to your Claude plan (run `claude` "
              "then /login).", file=sys.stderr)
        return 3

    print("\n" + "=" * 72)
    print(result["answer"])
    if result["verdict"]:
        v = result["verdict"]
        scores = ", ".join(f"{c['hat']}={c['score']}" for c in v["critiques"])
        print(f"\nCouncil: {v['decision'].upper()} ({scores})\n{v['summary']}")
    cost = "estimated, API-equivalent" if result["backend"] == "subscription" else "API"
    print(f"\nstatus={result['status']}  spent=${result['spent_usd']} ({cost})  "
          f"agents={len(result['processes'])}   (details: aos ps / aos log)")
    return 0 if result["status"] == "done" else 1


def _confirm_host_desktop() -> bool:
    print(
        "\n*** HOST DESKTOP MODE ***\n"
        "Agents will see your screen and move YOUR mouse and keyboard, signed in as you,\n"
        "with every app and account you have open. Things on screen (web pages, emails)\n"
        "can try to trick them. Close anything sensitive first, and don't touch the mouse\n"
        "or keyboard while they work.\n\n"
        "FAILSAFE: move the mouse to the top-left corner of the screen to stop the run.\n",
        file=sys.stderr)
    if not sys.stdin.isatty():
        print("Host desktop mode needs an interactive terminal to confirm.", file=sys.stderr)
        return False
    return input("Type 'yes' to continue: ").strip().lower() == "yes"


def _ask_in_terminal(pid: str, question: str, questions: list | None = None) -> str | None:
    print(f"\n[{pid} asks] {question}", flush=True)
    try:
        answer = input("Your answer (Enter to let it decide): ").strip()
    except EOFError:
        return None
    return answer or None


def _openai_client():
    """(client, openai module, None), or (None, None, message) when it can't be made."""
    try:
        import openai
    except ImportError:
        return None, None, ("--backend openai needs the openai package: "
                            "pip install 'agentic-os[openai]'")
    from .openai_backend import default_openai_client
    try:
        return default_openai_client(), openai, None
    except openai.OpenAIError:
        return None, None, "No OpenAI API key found. Set OPENAI_API_KEY, then run again."


def _connectors():
    """LinkedIn, if it was connected (from the dashboard) in this folder's .aos/."""
    from pathlib import Path

    from .connectors import LinkedIn, Secrets
    path = Path(".aos") / "connections.json"
    return LinkedIn(Secrets(path)) if path.exists() else None


if __name__ == "__main__":
    sys.exit(main())
