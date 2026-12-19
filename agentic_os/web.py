"""The agents' browser: Microsoft's Playwright MCP, behind the kernel.

Pages come back as accessibility snapshots (structured text with element refs),
not screenshots, so agents read and act on the web the way they read files.

Layout:
  - One container per run (aos-web-*) from the official image
    mcr.microsoft.com/playwright/mcp. It has network but NO workspace mount, a
    read-only root filesystem, no Linux capabilities and the seccomp denylist.
  - Its main process is egress-proxy.js, and Chromium sends every request through
    it. The proxy refuses anything that isn't a public internet address (your
    machine, your LAN, cloud metadata).
  - Each agent gets its own Playwright MCP server (docker exec ... cli.js
    --isolated), so agents never share tabs, cookies or logins.
  - The kernel is the MCP client: every browser_* call is a syscall that is
    permission-checked and audited like any other.
"""

from __future__ import annotations

import asyncio
import base64
import os
import re
import subprocess
import threading
from concurrent.futures import Future
from pathlib import Path
from typing import Any

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

PKG = Path(__file__).parent
IMAGE = "mcr.microsoft.com/playwright/mcp:latest"
PROXY_JS = PKG / "web_image" / "egress-proxy.js"
SECCOMP = PKG / "seccomp.json"

# Tools agents don't get. run_code_unsafe runs Node code in the server process,
# which could open sockets that bypass the egress proxy; file_upload has no files
# to upload (no workspace in this container).
EXCLUDED = {"browser_run_code_unsafe", "browser_file_upload", "browser_install"}
SNAPSHOT_LINK = re.compile(r"^- \[Snapshot\]\([^)]*\)\s*$", re.M)
SNAPSHOT_LIMIT = 40_000  # chars; beyond this the agent is told to use browser_find

SERVER_ARGS = [
    "node", "/app/cli.js", "--headless", "--browser", "chromium", "--no-sandbox",
    "--isolated", "--proxy-server", "http://127.0.0.1:8899",
    "--block-service-workers", "--viewport-size", "1280x900",
    "--output-dir", "/tmp/mcp-out", "--timeout-navigation", "30000",
]


class WebError(RuntimeError):
    pass


class WebBroker:
    def __init__(self, run_id: str, image: str = IMAGE, memory: str = "2g", cpus: str = "2",
                 call_timeout: float = 120):
        self.name = f"aos-web-{run_id}"
        self.image = image
        self.memory, self.cpus = memory, cpus
        self.call_timeout = call_timeout
        self._loop: asyncio.AbstractEventLoop | None = None
        self._inboxes: dict[str, asyncio.Queue] = {}
        self._specs: list[dict] | None = None
        self._lock = threading.Lock()
        self._started = False

    # -- container ------------------------------------------------------------

    def _start_container(self) -> None:
        if self._started:
            return
        if subprocess.run(["docker", "image", "inspect", self.image],
                          capture_output=True).returncode != 0:
            pulled = subprocess.run(["docker", "pull", "-q", self.image],
                                    capture_output=True, text=True)
            if pulled.returncode != 0:
                raise WebError(f"pulling {self.image} failed: {pulled.stderr.strip()}")
        subprocess.run(["docker", "rm", "-f", self.name], capture_output=True)
        r = subprocess.run([
            "docker", "run", "-d", "--rm", "--init", "--name", self.name,
            "--read-only", "--tmpfs", "/tmp:rw,exec,size=1g",
            "--tmpfs", "/home/node:rw,size=256m,uid=1000,gid=1000,mode=700",
            "--cap-drop", "ALL", "--security-opt", "no-new-privileges",
            "--security-opt", f"seccomp={SECCOMP}",
            "--pids-limit", "1024", "--memory", self.memory, "--cpus", self.cpus,
            "--shm-size", "1g", "-e", "HOME=/home/node",
            "-v", f"{PROXY_JS}:/aos/egress-proxy.js:ro",
            "--entrypoint", "node", self.image, "/aos/egress-proxy.js",
        ], capture_output=True, text=True)
        if r.returncode != 0:
            raise WebError(f"starting the browser container failed: {r.stderr.strip()}")
        self._started = True

    # -- event loop thread ------------------------------------------------------

    def _ensure_loop(self) -> asyncio.AbstractEventLoop:
        if self._loop is None:
            loop = asyncio.new_event_loop()
            threading.Thread(target=loop.run_forever, daemon=True,
                             name="aos-web-loop").start()
            self._loop = loop
        return self._loop

    def _run(self, coro, timeout: float):
        fut = asyncio.run_coroutine_threadsafe(coro, self._ensure_loop())
        return fut.result(timeout=timeout)

    async def _worker(self, key: str, inbox: asyncio.Queue, ready: Future) -> None:
        """Owns one MCP session for its whole life (anyio scopes must stay in one task)."""
        params = StdioServerParameters(
            command="docker", args=["exec", "-i", self.name, *SERVER_ARGS])
        try:
            with open(os.devnull, "w") as devnull:
                async with stdio_client(params, errlog=devnull) as (read, write):
                    async with ClientSession(read, write) as session:
                        await session.initialize()
                        tools = (await session.list_tools()).tools
                        ready.set_result(tools)
                        while True:
                            item = await inbox.get()
                            if item is None:
                                return
                            name, args, fut = item
                            try:
                                fut.set_result(await session.call_tool(name, args))
                            except Exception as e:  # noqa: BLE001 - reported to the agent
                                fut.set_exception(e)
        except Exception as e:  # noqa: BLE001
            if not ready.done():
                ready.set_exception(e)

    def _session(self, key: str) -> tuple[asyncio.Queue, Any]:
        with self._lock:
            self._start_container()
            if key in self._inboxes:
                return self._inboxes[key], None
            loop = self._ensure_loop()
            inbox: asyncio.Queue = asyncio.Queue()
            ready: Future = Future()
            asyncio.run_coroutine_threadsafe(self._worker(key, inbox, ready), loop)
            tools = ready.result(timeout=90)
            self._inboxes[key] = inbox
            return inbox, tools

    # -- public -------------------------------------------------------------------

    def tool_specs(self) -> list[dict]:
        """The browser tools, as kernel syscall schemas. Starts the container once."""
        if self._specs is None:
            _, tools = self._session("_catalog")
            self._specs = [
                {"name": t.name, "description": t.description or "",
                 "input_schema": {k: v for k, v in t.input_schema.items() if k != "$schema"}}
                for t in tools if t.name not in EXCLUDED
            ]
            self._close("_catalog")
        return self._specs

    def call(self, pid: str, name: str, args: dict) -> tuple[str, list[bytes], bool]:
        """Run one browser tool for agent `pid`: (text, images, is_error)."""
        if name in EXCLUDED:
            return f"{name} is not available", [], True
        text, images, is_error = self._call(pid, name, args)
        if SNAPSHOT_LINK.search(text):
            # The server saved the page snapshot to a file inside the container, which
            # agents can't open: fetch it and put it inline.
            snap, _, err = self._call(pid, "browser_snapshot", {})
            body = snap[snap.find("```"):] if "```" in snap else snap
            if len(body) > SNAPSHOT_LIMIT:
                body = (body[:SNAPSHOT_LIMIT] + f"\n[snapshot cut at {SNAPSHOT_LIMIT} of "
                        f"{len(body)} chars: use browser_find to locate elements]")
            text = SNAPSHOT_LINK.sub(lambda _: body if not err else "- (snapshot failed)", text)
        return text, images, is_error

    def _call(self, pid: str, name: str, args: dict) -> tuple[str, list[bytes], bool]:
        inbox, _ = self._session(pid)
        fut: Future = Future()
        self._loop.call_soon_threadsafe(inbox.put_nowait, (name, args, fut))
        try:
            result = fut.result(timeout=self.call_timeout)
        except TimeoutError:
            return f"the browser didn't answer within {self.call_timeout:.0f}s", [], True
        except Exception as e:  # noqa: BLE001
            return f"browser error: {e}", [], True
        texts, images = [], []
        for c in result.content:
            if c.type == "text":
                texts.append(c.text)
            elif c.type == "image":
                images.append(base64.b64decode(c.data))
        return "\n".join(texts), images, bool(result.is_error)

    def _close(self, key: str) -> None:
        inbox = self._inboxes.pop(key, None)
        if inbox is not None and self._loop is not None:
            self._loop.call_soon_threadsafe(inbox.put_nowait, None)

    def shutdown(self) -> None:
        for key in list(self._inboxes):
            self._close(key)
        if self._started:
            subprocess.run(["docker", "rm", "-f", self.name], capture_output=True)
            self._started = False
