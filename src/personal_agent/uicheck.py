"""Load a page in a headless browser and report whether it actually renders.

Type checks and a successful build don't show that the UI starts: a render loop or an exception
at startup leaves a blank window. This opens the page in headless Edge or Chrome (whichever is
installed), through the DevTools protocol, and collects uncaught exceptions and console errors.
CI runs it against the built UI, and the updater runs it on a new version before switching to it.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import shutil
import signal
import socket
import subprocess
import tempfile
import time
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from websockets.asyncio.client import connect

WINDOWS_BROWSERS = (
    r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
    r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
    r"C:\Program Files\Google\Chrome\Application\chrome.exe",
)
OTHER_BROWSERS = ("google-chrome", "google-chrome-stable", "chromium", "chromium-browser", "microsoft-edge")
STARTUP_TIMEOUT_S = 20


class BrowserNotFound(RuntimeError):
    pass


@dataclass
class PageCheck:
    errors: list[str] = field(default_factory=list)  # uncaught exceptions and console errors
    rendered: bool = False  # the app's root element has content
    missing: list[str] = field(default_factory=list)  # expected selectors not on the page

    @property
    def ok(self) -> bool:
        return self.rendered and not self.errors and not self.missing

    def __str__(self) -> str:
        if self.ok:
            return "the page rendered without errors"
        problems = [*self.errors, *(f"missing {s}" for s in self.missing)]
        if not self.rendered:
            problems.insert(0, "nothing rendered")
        return "; ".join(problems)


def find_browser() -> str:
    """A Chromium-based browser to drive: Edge on Windows (always installed), else Chrome or Chromium."""
    candidates = WINDOWS_BROWSERS if os.name == "nt" else ()
    for path in candidates:
        if Path(path).is_file():
            return path
    for name in OTHER_BROWSERS:
        if found := shutil.which(name):
            return found
    raise BrowserNotFound("no Edge, Chrome or Chromium found")


def _debugger_url(profile: Path, deadline: float) -> str:
    """The page's DevTools WebSocket, once the browser has written which port it took."""
    port_file = profile / "DevToolsActivePort"
    while time.monotonic() < deadline:
        if port_file.is_file() and (lines := port_file.read_text().splitlines()):
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{lines[0]}/json/list", timeout=2) as reply:
                    pages = [t for t in json.load(reply) if t.get("type") == "page"]
                if pages:
                    return pages[0]["webSocketDebuggerUrl"]
            except OSError:
                pass  # still starting
        time.sleep(0.2)
    raise TimeoutError("the browser did not start")


async def check_page(
    url: str, expect: tuple[str, ...] = (), interact: str = "", settle_s: float = 4.0,
    size: tuple[int, int] = (1440, 900),
) -> PageCheck:
    """Open `url`, wait for it to load and settle, run the `interact` script (JavaScript; may await), and
    report errors, whether `#root` rendered, and which `expect` selectors are missing. Raises
    BrowserNotFound when no browser is installed."""
    browser = find_browser()
    # Leftovers a browser helper is still writing (crash reports) must not fail the check.
    with tempfile.TemporaryDirectory(prefix="pa-uicheck-", ignore_cleanup_errors=True) as profile:
        args = [browser, "--headless=new", "--disable-gpu", "--no-first-run", "--no-default-browser-check",
                f"--user-data-dir={profile}", "--remote-debugging-port=0", f"--window-size={size[0]},{size[1]}"]
        if os.name != "nt":
            args.append("--no-sandbox")  # CI runners don't allow the sandbox; this only loads our own page
        process = subprocess.Popen([*args, "about:blank"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                   **NEW_PROCESS_GROUP)
        try:
            ws_url = await asyncio.to_thread(_debugger_url, Path(profile), time.monotonic() + STARTUP_TIMEOUT_S)
            return await _inspect(ws_url, url, expect, interact, settle_s)
        finally:
            kill_tree(process)


async def _inspect(ws_url: str, url: str, expect: tuple[str, ...], interact: str, settle_s: float) -> PageCheck:
    result = PageCheck()
    replies: dict[int, asyncio.Future[Any]] = {}
    loaded = asyncio.Event()
    async with connect(ws_url, max_size=None) as ws:
        async def call(method: str, params: dict[str, Any] | None = None) -> Any:
            call_id = len(replies) + 1
            replies[call_id] = asyncio.get_running_loop().create_future()
            await ws.send(json.dumps({"id": call_id, "method": method, "params": params or {}}))
            return await replies[call_id]

        async def listen() -> None:
            async for raw in ws:
                message = json.loads(raw)
                if "id" in message and message["id"] in replies:
                    replies[message["id"]].set_result(message.get("result"))
                elif message.get("method") == "Page.loadEventFired":
                    loaded.set()
                elif error := _error_text(message):
                    result.errors.append(error)

        listener = asyncio.create_task(listen())
        try:
            for method in ("Runtime.enable", "Log.enable", "Page.enable"):
                await call(method)
            await call("Page.navigate", {"url": url})
            await asyncio.wait_for(loaded.wait(), STARTUP_TIMEOUT_S)
            await asyncio.sleep(settle_s)  # let the app fetch its data and render
            if interact:
                await call("Runtime.evaluate", {"expression": f"(async () => {{ {interact} }})()",
                                                "awaitPromise": True})
            probe = (
                "JSON.stringify({rendered: (document.getElementById('root')?.children.length ?? 0) > 0, "
                f"missing: {json.dumps(list(expect))}.filter((s) => !document.querySelector(s))}})"
            )
            reply = await call("Runtime.evaluate", {"expression": probe, "returnByValue": True})
            state = json.loads(reply["result"]["value"])
            result.rendered, result.missing = state["rendered"], state["missing"]
        finally:
            listener.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await listener
    return result


# The IDE's main areas: if one is missing, the app did not render properly even without an error.
APP_LANDMARKS = (".topbar", ".sidebar", ".editor-area", ".chat-panel", ".composer")
# Visit every sidebar panel (Files, Search, Changes, Tasks), so each one renders at least once.
VISIT_PANELS = """
for (const tab of document.querySelectorAll('.side-tab')) {
  tab.click()
  await new Promise((resolve) => setTimeout(resolve, 1000))
}
"""
SERVER_START_TIMEOUT_S = 60


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


async def check_app(python: str | Path, project: Path) -> PageCheck:
    """Start the copy of the app in `project` with its `python`, on a spare port with an empty data folder
    and a throwaway config, and check that its UI renders. Nothing it does touches your real data."""
    with tempfile.TemporaryDirectory(prefix="pa-appcheck-", ignore_cleanup_errors=True) as tmp:
        root = Path(tmp)
        _demo_project(root / "workspace" / "demo")
        port = _free_port()
        config = {"workspace": str(root / "workspace"), "port": port, "idle_shutdown_minutes": 0,
                  "keep_awake": False, "pr_sync_minutes": 0}
        (root / "config.yaml").write_text(json.dumps(config))  # JSON is valid YAML
        env = {**os.environ, "PERSONAL_AGENT_CONFIG": str(root / "config.yaml"),
               "PERSONAL_AGENT_DATA": str(root / "data")}
        env.pop("PA_SUPERVISED", None)
        log = (root / "server.log").open("wb")
        server = subprocess.Popen([str(python), "-m", "personal_agent.serve"], cwd=project, env=env,
                                  stdout=log, stderr=subprocess.STDOUT, **NEW_PROCESS_GROUP)
        try:
            if not await asyncio.to_thread(_wait_for_server, port, server):
                log.close()
                tail = (root / "server.log").read_text(errors="replace").strip().splitlines()[-5:]
                return PageCheck(errors=["the server did not start: " + " | ".join(tail)])
            # With a chat to open, the chat view renders too (an empty app shows only a placeholder).
            await asyncio.to_thread(_post, f"http://127.0.0.1:{port}/api/conversations", {"mode": "agent"})
            return await check_page(f"http://127.0.0.1:{port}/", expect=APP_LANDMARKS, interact=VISIT_PANELS)
        finally:
            kill_tree(server)
            log.close()


# The server runs in its own process group, so it can be stopped with everything it started.
NEW_PROCESS_GROUP = ({"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.CREATE_NO_WINDOW}
                     if os.name == "nt" else {"start_new_session": True})


def kill_tree(process: subprocess.Popen) -> None:
    """Stop a process and its children. On Windows a venv's python.exe is a launcher that starts the real
    interpreter as a child, so killing the launcher alone would leave the server running."""
    if process.poll() is None:
        if os.name == "nt":
            subprocess.run(["taskkill", "/T", "/F", "/PID", str(process.pid)], capture_output=True,
                           creationflags=subprocess.CREATE_NO_WINDOW)
        else:
            with contextlib.suppress(OSError):
                os.killpg(process.pid, signal.SIGKILL)
    process.wait()


def _demo_project(path: Path) -> None:
    """A small git repository, so the Changes panel shows its branch, history and a pending change."""
    path.mkdir(parents=True)
    (path / "README.md").write_text("A project for the UI check.\n")
    git = ["git", "-C", str(path), "-c", "user.name=check", "-c", "user.email=check@example.com"]
    for args in (["init", "-q", "-b", "main"], ["add", "."], ["commit", "-q", "-m", "Initial commit"]):
        subprocess.run([*git, *args], check=True, capture_output=True)
    (path / "notes.md").write_text("An uncommitted file.\n")


def _post(url: str, body: dict[str, Any]) -> None:
    request = urllib.request.Request(url, data=json.dumps(body).encode(), method="POST",
                                     headers={"Content-Type": "application/json"})
    urllib.request.urlopen(request, timeout=10).close()


def _wait_for_server(port: int, server: subprocess.Popen) -> bool:
    deadline = time.monotonic() + SERVER_START_TIMEOUT_S
    while time.monotonic() < deadline and server.poll() is None:
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/admin", timeout=2):
                return True
        except OSError:
            time.sleep(0.3)
    return False


def _error_text(message: dict[str, Any]) -> str | None:
    method, params = message.get("method"), message.get("params", {})
    if method == "Runtime.exceptionThrown":
        details = params["exceptionDetails"]
        return (details.get("exception", {}).get("description") or details.get("text", "exception")).split("\n")[0]
    if method == "Runtime.consoleAPICalled" and params.get("type") == "error":
        return "console error: " + " ".join(str(a.get("value", a.get("description", ""))) for a in params["args"])
    if method == "Log.entryAdded" and params["entry"]["level"] == "error":
        if params["entry"].get("url", "").endswith("/favicon.ico"):
            return None  # the browser asks for one on its own; not the page's doing
        return params["entry"]["text"]
    return None
