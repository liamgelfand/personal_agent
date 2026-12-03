"""FastAPI app: conversations, tasks, workspace files/git, admin, and one WebSocket for live events."""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import signal
import threading
import time
from contextlib import asynccontextmanager
from typing import Literal
from urllib.parse import urlsplit

from fastapi import FastAPI, HTTPException, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from . import gitops, launcher, lifecycle, procs, remote, terminal
from .admin import Admin, AdminError
from .bus import Bus
from .chat import ChatManager
from .checkpoints import CheckpointError, Checkpoints
from .config import PROJECT_ROOT, load_config
from .notify import Notifier
from .review import review_workspace
from .store import Store
from .tasks import TaskManager
from .terminal import Terminals, TerminalError
from .watcher import watch
from .workspace import (
    FileConflict, WorkspaceError, create_entry, delete_entry, get_workspace, list_entries, read_file, rename_entry, search, write_file,
)

# The Vite dev server proxies to us from another port on this machine.
DEV_ORIGINS = {"http://127.0.0.1:5173", "http://localhost:5173"}
LOOPBACK = {"127.0.0.1", "::1", "localhost"}
AUTH_STATUS_TIMEOUT_S = 15
# Reachable without logging in when remote access is on: the login page and the home-screen app files.
PUBLIC_PATHS = {"/login", "/api/login", "/manifest.webmanifest", "/icon.svg", "/apple-touch-icon.png",
                "/icon-192.png", "/icon-512.png"}

config = load_config()

# Billing: with billing "subscription" (the default), strip API credentials from the environment
# so the Claude Code process the SDK spawns can only use your claude.ai plan login.
API_CREDENTIAL_VARS = ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN")
if config.billing == "subscription":
    for var in API_CREDENTIAL_VARS:
        os.environ.pop(var, None)

store = Store()
notifier = Notifier(config.notifications)
bus = Bus(notifier)
admin = Admin(bus)
checkpoints = Checkpoints(store)
tasks = TaskManager(config, store, bus)
chats = ChatManager(config, store, bus, tasks, checkpoints)
reviews_running: set[str] = set()
terminals = Terminals()
# Remote access means devices may connect at any time, so the server stays up for them.
idle = (lifecycle.IdleTracker(config.idle_shutdown_minutes * 60)
        if config.idle_shutdown_minutes and not config.remote.enabled else None)


def flag_shutdown_on_signals() -> None:
    """Tell the task manager about a shutdown the moment its signal arrives.

    A console Ctrl+C also reaches the Claude child processes, which exit before uvicorn's graceful
    shutdown gets to the lifespan; flagging first keeps their tasks resumable instead of failed.
    Wraps the handlers uvicorn installed before startup, so its own shutdown still runs.
    """
    if threading.current_thread() is not threading.main_thread():
        return
    for sig in (signal.SIGINT, signal.SIGTERM, getattr(signal, "SIGBREAK", None)):
        previous = signal.getsignal(sig) if sig else None
        if not callable(previous):
            continue

        def handler(signum, frame, previous=previous):
            tasks.shutting_down = True
            previous(signum, frame)

        signal.signal(sig, handler)


@asynccontextmanager
async def lifespan(app: FastAPI):
    flag_shutdown_on_signals()
    tasks.recover()
    checkpoints.prune()
    if config.remote.enabled:
        print(f"Remote access on. Access token: {remote.token()}  (also in {remote.TOKEN_PATH})", flush=True)
    watcher = asyncio.create_task(watch(config, bus, admin))
    lifetime = asyncio.create_task(lifecycle.run(
        idle, lifecycle.KeepAwake() if config.keep_awake else None,
        working=lambda: any(_busy().values()),
        connected=lambda: bool(bus.clients or terminals.sessions),
        stop=stop_server,
    ))
    yield
    lifetime.cancel()
    watcher.cancel()
    await terminals.close_all()
    await tasks.shutdown()


app = FastAPI(title="personal-agent", lifespan=lifespan)


def same_origin(origin: str | None, host: str | None) -> bool:
    """CSRF defense: state-changing requests must come from a page this server served."""
    if not origin:
        return True  # not a browser cross-site request (curl, same-origin GET navigations)
    if origin in DEV_ORIGINS:
        return True
    return bool(host) and urlsplit(origin).netloc == host


def host_allowed(host: str | None, remote_enabled: bool) -> bool:
    """DNS-rebinding defense: a site that points its own name at 127.0.0.1 sends matching Origin and
    Host headers, so local-only mode must also insist the Host is a loopback name. With remote
    access on, every request needs the sign-in token instead."""
    if remote_enabled:
        return True
    hostname = urlsplit(f"//{host or ''}").hostname
    return hostname in LOOPBACK


# A reverse proxy on this computer (e.g. `tailscale serve`) makes remote devices connect from
# 127.0.0.1; it says so in these headers, and then the request is not treated as local.
FORWARDED_HEADERS = ("forwarded", "x-forwarded-for", "x-real-ip")


def from_this_computer(client_host: str | None, headers) -> bool:
    """Whether a request comes from this computer itself, not a device reaching it through a proxy."""
    return client_host in LOOPBACK and not any(h in headers for h in FORWARDED_HEADERS)


def signed_in(cookies: dict[str, str]) -> bool:
    return not config.remote.enabled or remote.valid(cookies.get(remote.COOKIE))


@app.middleware("http")
async def guard_requests(request: Request, call_next):
    if not host_allowed(request.headers.get("host"), config.remote.enabled):
        return JSONResponse({"detail": "unexpected host"}, status_code=403)
    if request.method != "GET" and not same_origin(request.headers.get("origin"), request.headers.get("host")):
        return JSONResponse({"detail": "forbidden origin"}, status_code=403)
    if idle:
        idle.touch()
    path = request.url.path
    if path not in PUBLIC_PATHS and not signed_in(request.cookies):
        if path.startswith("/api/"):
            return JSONResponse({"detail": "sign in required"}, status_code=401)
        return RedirectResponse("/login")
    return await call_next(request)


@app.exception_handler(WorkspaceError)
async def workspace_error(request: Request, exc: WorkspaceError):
    return JSONResponse({"detail": str(exc)}, status_code=400)


@app.exception_handler(FileConflict)
async def file_conflict(request: Request, exc: FileConflict):
    return JSONResponse({"detail": str(exc)}, status_code=409)


@app.exception_handler(gitops.GitError)
async def git_error(request: Request, exc: gitops.GitError):
    return JSONResponse({"detail": str(exc)}, status_code=400)


# sign-in (remote access)

class Login(BaseModel):
    token: str


@app.get("/login", response_class=HTMLResponse)
def login_page() -> str:
    return remote.LOGIN_PAGE


@app.post("/api/login")
def login(body: Login, request: Request) -> JSONResponse:
    if config.remote.enabled and not remote.valid(body.token):
        raise HTTPException(401, "invalid token")
    response = JSONResponse({"ok": True})
    if config.remote.enabled:
        response.set_cookie(
            remote.COOKIE, body.token, max_age=30 * 86400, httponly=True, samesite="strict",
            secure=request.url.scheme == "https",
        )
    return response


@app.get("/api/remote")
def remote_info(request: Request) -> dict:
    local = from_this_computer(request.client.host if request.client else None, request.headers)
    info = {
        "enabled": config.remote.enabled,
        "port": config.port,
        "urls": [f"http://{ip}:{config.port}" for ip in remote.addresses()] if config.remote.enabled else [],
        "ntfy": notifier.enabled,
    }
    if config.remote.enabled and local:
        info["token"] = remote.token()  # only shown on this computer
    return info


class OpenUrl(BaseModel):
    url: str


def web_url(url: str) -> bool:
    parts = urlsplit(url)
    return parts.scheme.lower() in ("http", "https") and bool(parts.netloc)


@app.post("/api/open-url")
def open_url(body: OpenUrl, request: Request) -> dict:
    """Open a link from the app in the default browser, so the app window itself never navigates away."""
    if not web_url(body.url):
        raise HTTPException(400, "only http and https links can be opened")
    if not from_this_computer(request.client.host if request.client else None, request.headers):
        raise HTTPException(403, "links open on this computer only; open it on your device instead")
    launcher.open_in_browser(body.url)
    return {"ok": True}


@app.post("/api/notify/test")
async def test_notification() -> dict:
    if not notifier.enabled:
        raise HTTPException(400, "set notifications.ntfy_topic in config.yaml first")
    await notifier.send("Personal Agent", "Test notification. Phone alerts are working.")
    return {"ok": True}


# repos, auth & usage

@app.get("/api/repos")
def list_repos() -> list[dict]:
    return [{"name": r.name, "path": str(r.path), "github": r.github} for r in config.repos]


@app.get("/api/auth")
async def auth_status() -> dict:
    """Which account agent runs bill to, as reported by Claude Code itself."""
    status: dict = {"billing": config.billing}
    claude = shutil.which("claude")
    if not claude:
        return {**status, "error": "claude CLI not found on PATH"}
    try:
        result = await procs.run(claude, "auth", "status", timeout=AUTH_STATUS_TIMEOUT_S)
    except procs.CommandTimeout as exc:
        return {**status, "error": str(exc)}
    try:
        info = json.loads(result.stdout)
    except ValueError:
        return {**status, "error": result.out.strip()[:200]}
    keep = ("loggedIn", "authMethod", "subscriptionType", "email", "orgName")
    return {**status, **{k: info.get(k) for k in keep},
            "api_key_in_env": any(os.environ.get(v) for v in API_CREDENTIAL_VARS)}


@app.get("/api/usage")
def usage() -> dict:
    now = time.time()
    return {
        "last_5h": store.usage_since(now - 5 * 3600),
        "last_7d": store.usage_since(now - 7 * 86400),
        "windows": bus.rate_limits,
    }


# admin: apply changes to this app

def _busy() -> dict:
    return {"chats": len(chats.busy()), "tasks": len(tasks.running), "reviews": len(reviews_running),
            "builds": int(admin.building)}


async def stop_server() -> None:
    """Stop for good (the supervisor doesn't restart it). Tasks keep their status and resume next start."""
    await terminals.close_all()
    await tasks.shutdown()  # os._exit skips the lifespan, so end the pipelines here
    await admin.shutdown()


@app.get("/api/admin")
def admin_status() -> dict:
    return {**admin.status(), "busy": _busy()}


@app.post("/api/admin/rebuild")
async def admin_rebuild() -> dict:
    if admin.building:
        raise HTTPException(409, "a build is already running")
    asyncio.create_task(admin.rebuild_ui())
    return {"started": True}


@app.post("/api/admin/restart")
async def admin_restart(force: bool = False) -> dict:
    busy = _busy()
    if any(busy.values()) and not force:
        raise HTTPException(409, f"agents are running ({busy}); wait or force the restart")
    # os._exit skips the lifespan, so end the task pipelines (and their Claude processes) first;
    # otherwise a leftover implementer could keep editing the worktree its resumed task works in.
    if admin.supervised:
        await terminals.close_all()
        await tasks.shutdown()
    try:
        await admin.restart()
    except AdminError as exc:
        raise HTTPException(400, str(exc)) from exc
    return {"restarting": True}


@app.post("/api/admin/shutdown")
async def admin_shutdown(force: bool = False) -> dict:
    busy = _busy()
    if any(busy.values()) and not force:
        raise HTTPException(409, f"agents are running ({busy}); wait or force the shutdown")
    await stop_server()
    return {"stopping": True}


# conversations

Mode = Literal["agent", "chat"]


class NewConversation(BaseModel):
    mode: Mode = "agent"


class EditMessage(BaseModel):
    index: int  # which user message, counting from 0
    text: str


class ConversationPatch(BaseModel):
    title: str | None = None
    mode: Mode | None = None


@app.get("/api/conversations")
def list_conversations(q: str | None = None) -> list[dict]:
    busy = set(chats.busy())
    return [{**c, "busy": c["id"] in busy} for c in store.conversations(query=q)]


@app.post("/api/conversations")
def create_conversation(body: NewConversation) -> dict:
    # Conversations aren't linked to a repo: every chat can work across the whole workspace.
    return store.create_conversation(None, body.mode)


@app.get("/api/conversations/{conv_id}")
def get_conversation(conv_id: str) -> dict:
    conv = store.conversation(conv_id) or _not_found("conversation")
    events = store.events(conversation_id=conv_id)
    # Mark turns that were undone, so the transcript doesn't offer Undo twice after a reload.
    restored = checkpoints.restored_ids([e["id"] for e in events if e["type"] == "checkpoint"])
    for e in events:
        if e["type"] == "checkpoint":
            e["restored"] = e["id"] in restored
    return {**conv, "busy": conv_id in chats.busy(), "events": events}


@app.patch("/api/conversations/{conv_id}")
async def patch_conversation(conv_id: str, body: ConversationPatch) -> dict:
    conv = store.conversation(conv_id) or _not_found("conversation")
    fields = {}
    if body.title:
        fields |= {"title": body.title[:120], "title_locked": 1}  # automatic titles stop replacing it
    if body.mode and body.mode != conv["mode"]:
        if conv_id in chats.busy():
            raise HTTPException(409, "wait for the current turn to finish before switching modes")
        fields["mode"] = body.mode
    conv = store.update_conversation(conv_id, **fields)
    await bus.publish({"type": "conversation_updated", "conversation": conv})
    return conv


@app.delete("/api/conversations/{conv_id}")
async def delete_conversation(conv_id: str) -> dict:
    # A stopped turn still writes its "stopped" event and checkpoint; let it, then delete everything.
    await chats.stop_and_wait(conv_id)
    checkpoints.forget(conv_id)
    store.delete_conversation(conv_id)
    await bus.publish({"type": "conversation_deleted", "id": conv_id})
    return {"ok": True}


@app.post("/api/conversations/{conv_id}/edit")
async def edit_message(conv_id: str, body: EditMessage) -> dict:
    """Replace a user message: discard it and everything after (undoing file changes), then run the new text."""
    store.conversation(conv_id) or _not_found("conversation")
    if conv_id in chats.busy():
        raise HTTPException(409, "wait for the current turn to finish before editing a message")
    if not body.text.strip():
        raise HTTPException(400, "the message is empty")
    try:
        chats.edit(conv_id, body.index, body.text)
    except (IndexError, ValueError) as exc:
        raise HTTPException(400, str(exc)) from exc
    return {"ok": True}


@app.post("/api/checkpoints/{checkpoint_id}/restore")
async def restore_checkpoint(checkpoint_id: str) -> dict:
    try:
        files = checkpoints.restore(checkpoint_id, chats.checkpoint_roots())
    except CheckpointError as exc:
        raise HTTPException(400, str(exc)) from exc
    await bus.publish({"type": "checkpoint_restored", "id": checkpoint_id, "files": files})
    return {"restored": files}


# tasks

class MergeBody(BaseModel):
    message: str | None = None


@app.get("/api/tasks")
def list_tasks(repo: str | None = None) -> list[dict]:
    return store.tasks(repo)


@app.get("/api/tasks/{task_id}")
def get_task(task_id: str) -> dict:
    task = store.task(task_id) or _not_found("task")
    return {**task, "events": store.events(task_id=task_id)}


@app.post("/api/tasks/{task_id}/stop")
def stop_task(task_id: str) -> dict:
    return {"stopped": tasks.stop(task_id)}


@app.post("/api/tasks/{task_id}/merge")
async def merge_task(task_id: str, body: MergeBody) -> dict:
    store.task(task_id) or _not_found("task")
    try:
        return {"sha": await tasks.merge(task_id, body.message)}
    except (RuntimeError, gitops.GitError) as exc:
        raise HTTPException(400, str(exc)) from exc


@app.post("/api/tasks/{task_id}/pr")
async def open_pr(task_id: str) -> dict:
    store.task(task_id) or _not_found("task")
    try:
        return {"url": await tasks.open_pr(task_id)}
    except (RuntimeError, gitops.GitError) as exc:
        raise HTTPException(400, str(exc)) from exc


@app.delete("/api/tasks/{task_id}")
async def discard_task(task_id: str) -> dict:
    store.task(task_id) or _not_found("task")
    await tasks.discard(task_id)
    return {"ok": True}


# workspace files

class FileWrite(BaseModel):
    content: str
    version: str | None = None  # the version the editor read; None overwrites unconditionally


class EntryCreate(BaseModel):
    path: str
    dir: bool = False


class EntryRename(BaseModel):
    path: str
    new_path: str


@app.get("/api/fs/tree")
async def tree(repo: str, task: str | None = None) -> dict:
    ws = get_workspace(config, store, repo, task)
    files, dirs, truncated = await list_entries(ws)
    return {"root": str(ws.path), "access": ws.access.value, "files": files, "dirs": dirs, "truncated": truncated}


@app.get("/api/fs/file")
def get_file(repo: str, path: str, task: str | None = None) -> dict:
    return read_file(get_workspace(config, store, repo, task), path)


@app.put("/api/fs/file")
def put_file(repo: str, path: str, body: FileWrite, task: str | None = None) -> dict:
    version = write_file(get_workspace(config, store, repo, task), path, body.content, body.version)
    return {"ok": True, "version": version}


async def _fs_changed(repo: str, task: str | None) -> None:
    """Tell clients now rather than after the watcher's debounce."""
    await bus.publish({"type": "fs_changed", "repo": repo, "task": task})


@app.post("/api/fs/entry")
async def create_fs_entry(repo: str, body: EntryCreate, task: str | None = None) -> dict:
    await asyncio.to_thread(create_entry, get_workspace(config, store, repo, task), body.path, body.dir)
    await _fs_changed(repo, task)
    return {"ok": True}


@app.post("/api/fs/rename")
async def rename_fs_entry(repo: str, body: EntryRename, task: str | None = None) -> dict:
    await asyncio.to_thread(rename_entry, get_workspace(config, store, repo, task), body.path, body.new_path)
    await _fs_changed(repo, task)
    return {"ok": True}


@app.delete("/api/fs/entry")
async def delete_fs_entry(repo: str, path: str, task: str | None = None) -> dict:
    await asyncio.to_thread(delete_entry, get_workspace(config, store, repo, task), path)
    await _fs_changed(repo, task)
    return {"ok": True}


@app.get("/api/fs/search")
async def search_files(repo: str, q: str, regex: bool = False, case: bool = False, task: str | None = None) -> dict:
    try:
        return await search(get_workspace(config, store, repo, task), q, regex, case)
    except ValueError as exc:  # bad regular expression
        raise HTTPException(400, f"invalid pattern: {exc}") from exc


# workspace git

class Paths(BaseModel):
    paths: list[str]


class CommitBody(BaseModel):
    message: str


@app.get("/api/git/status")
async def git_status(repo: str, task: str | None = None) -> dict:
    ws = get_workspace(config, store, repo, task)
    if not await gitops.is_repo(ws.path):
        return {"branch": "", "files": [], "is_repo": False}
    return {**await gitops.status(ws.path), "is_repo": True, "access": ws.access.value}


@app.get("/api/git/diff")
async def git_diff(repo: str, path: str, staged: bool = False, task: str | None = None) -> dict:
    ws = get_workspace(config, store, repo, task)
    ws.resolve(path)
    return await gitops.diff_sides(ws.path, path, staged)


@app.post("/api/git/{action}")
async def git_action(action: str, repo: str, body: Paths, task: str | None = None) -> dict:
    ws = get_workspace(config, store, repo, task)
    ws.require_write()
    for p in body.paths:
        ws.resolve(p)
    ops = {"stage": gitops.stage, "unstage": gitops.unstage, "discard": gitops.discard}
    if action not in ops:
        raise HTTPException(404, f"unknown action {action}")
    await ops[action](ws.path, body.paths)
    return {"ok": True}


@app.post("/api/git-commit")
async def git_commit(repo: str, body: CommitBody, task: str | None = None) -> dict:
    ws = get_workspace(config, store, repo, task)
    ws.require_write()
    if not body.message.strip():
        raise HTTPException(400, "commit message is empty")
    return {"sha": await gitops.commit(ws.path, body.message.strip())}


@app.get("/api/review")
def get_review(repo: str, task: str | None = None) -> dict:
    ws = get_workspace(config, store, repo, task)
    return {"review": store.review(ws.key), "running": ws.key in reviews_running}


@app.post("/api/review")
async def start_review(repo: str, task: str | None = None) -> dict:
    ws = get_workspace(config, store, repo, task)
    if ws.key in reviews_running:
        raise HTTPException(409, "a review is already running")

    async def run() -> None:
        reviews_running.add(ws.key)
        try:
            await review_workspace(ws, config, store, bus)
        except Exception as exc:
            await bus.publish({"type": "review_failed", "workspace": ws.key, "message": str(exc)})
        finally:
            reviews_running.discard(ws.key)

    asyncio.create_task(run())
    return {"started": True}


# approval rules: kinds of calls the user chose to always allow

def approval_rules_info() -> dict:
    return {"auto_approve": config.auto_approve, "rules": store.approval_rules()}


async def remember_approval(reason: str) -> None:
    store.add_approval_rule(reason)
    bus.allow_waiting(reason)  # other agents already waiting on the same kind of call go ahead too
    await bus.publish({"type": "approval_rules", **approval_rules_info()})


@app.get("/api/approval-rules")
def list_approval_rules() -> dict:
    return approval_rules_info()


@app.delete("/api/approval-rules")
async def delete_approval_rule(reason: str) -> dict:
    store.remove_approval_rule(reason)
    info = approval_rules_info()
    await bus.publish({"type": "approval_rules", **info})
    return info


# live events

@app.websocket("/api/ws")
async def events(ws: WebSocket) -> None:
    """Client sends {type: chat|stop|approve, ...}; server pushes every event to every client."""
    # Browsers don't apply CORS to WebSockets, so any open tab could otherwise drive the agent.
    host = ws.headers.get("host")
    if (not host_allowed(host, config.remote.enabled) or not same_origin(ws.headers.get("origin") or "missing", host)
            or not signed_in(ws.cookies)):
        await ws.close(code=1008)
        return
    await ws.accept()
    await ws.send_json({"type": "hello", **admin.status()})
    await bus.connect(ws)
    try:
        while True:
            try:
                msg = await ws.receive_json()
                kind = msg.get("type")
                if kind == "chat":
                    if not chats.start(msg["conversation_id"], str(msg["prompt"])):
                        await ws.send_json({"type": "error", "conversation_id": msg["conversation_id"],
                                            "message": "conversation is busy, missing, or the message is empty"})
                elif kind == "stop":
                    chats.stop(msg["conversation_id"])
                elif kind == "approve":
                    allow = bool(msg["allow"])
                    if allow and msg.get("remember") and (reason := bus.rememberable_reason(msg["id"])):
                        await remember_approval(reason)
                    bus.resolve(msg["id"], allow)
            except (KeyError, TypeError, AttributeError, ValueError):
                # A malformed message is answered, not fatal to the connection.
                await ws.send_json({"type": "error", "message": "malformed message"})
    except WebSocketDisconnect:
        pass
    finally:
        bus.clients.discard(ws)


def terminal_client_allowed(client_host: str | None, headers) -> bool:
    """A terminal is a shell on this computer, so by default only this computer gets one. Remote devices
    (already signed in, see signed_in) only with remote access on and terminal.allow_remote set."""
    if from_this_computer(client_host, headers):
        return True
    return config.remote.enabled and config.terminal.allow_remote


@app.websocket("/api/terminal/ws")
async def terminal_ws(ws: WebSocket) -> None:
    """A shell in ?repo= (with ?task=, its worktree; no repo: the scratch dir), keyed by the client's ?id=.

    Binary frames carry terminal bytes both ways (UTF-8 text input from the client); the client also
    sends {type: resize, cols, rows} and {type: binary, data} (raw input bytes as latin-1) as text,
    and the server sends {type: exit, code} or {type: error, message} before closing.
    """
    host = ws.headers.get("host")
    # The same checks as /api/ws: any web page could otherwise open a shell on this computer.
    if (not host_allowed(host, config.remote.enabled) or not same_origin(ws.headers.get("origin") or "missing", host)
            or not signed_in(ws.cookies)):
        await ws.close(code=1008)
        return
    await ws.accept()
    params = ws.query_params
    key = params.get("id", "")[:64]
    try:
        if not terminal_client_allowed(ws.client.host if ws.client else None, ws.headers):
            raise TerminalError("terminals open on this computer only (see terminal.allow_remote in config.yaml)")
        if not key:
            raise TerminalError("missing terminal id")
        cwd = terminal.resolve_cwd(config, store, params.get("repo") or None, params.get("task") or None)
        session = await terminals.open(key, terminal.shell_command(config.terminal.shell), cwd,
                                       int(params.get("cols", 80)), int(params.get("rows", 24)))
    except (TerminalError, WorkspaceError, ValueError) as exc:
        await ws.send_json({"type": "error", "message": str(exc)})
        await ws.close(code=1008)
        return

    async def forward_output() -> None:
        try:
            while (data := await session.read()) is not None:
                await ws.send_bytes(data)
            await ws.send_json({"type": "exit", "code": session.exit_code()})
            await ws.close()
        except (WebSocketDisconnect, RuntimeError, OSError):
            pass  # the browser went away first; the receive loop below cleans up

    output = asyncio.create_task(forward_output())
    try:
        while True:
            msg = await ws.receive()
            if msg["type"] == "websocket.disconnect":
                break
            if msg.get("bytes"):
                session.write(msg["bytes"])
            elif msg.get("text"):
                try:
                    control = json.loads(msg["text"])
                    if control.get("type") == "resize":
                        session.resize(int(control["cols"]), int(control["rows"]))
                    elif control.get("type") == "binary":  # raw bytes, one per character (xterm.js onBinary)
                        session.write(str(control["data"]).encode("latin-1"), binary=True)
                except (KeyError, TypeError, AttributeError, ValueError):
                    pass  # a malformed control message is ignored, not fatal
    except (WebSocketDisconnect, RuntimeError):  # RuntimeError: receive() after the socket closed
        pass
    finally:
        output.cancel()
        await terminals.close(key, session)


def _not_found(what: str):
    raise HTTPException(404, f"{what} not found")


DIST = PROJECT_ROOT / "frontend" / "dist"
if DIST.exists():
    app.mount("/", StaticFiles(directory=DIST, html=True), name="ui")
