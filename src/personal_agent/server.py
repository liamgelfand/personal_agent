"""The FastAPI app: request checks, error handling, startup and shutdown, and the routes (see routes/)."""

from __future__ import annotations

import asyncio
import logging
import signal
import threading
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles

from . import attachments, gitops, lifecycle, remote, services
from .config import PROJECT_ROOT
from .routes import access, admin, conversations, files, git, schedules, sockets, tasks
from .security import PUBLIC_PATHS, host_allowed, same_origin, signed_in
from .watcher import watch
from .workspace import FileConflict, WorkspaceError

log = logging.getLogger(__name__)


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
            services.tasks.shutting_down = True
            previous(signum, frame)

        signal.signal(sig, handler)


def ignore_connection_resets(loop: asyncio.AbstractEventLoop) -> None:
    """Drop the traceback Windows' event loop logs whenever a browser closes a connection abruptly.

    It is harmless (the connection is gone either way) but filled the log with noise.
    """
    def handler(loop: asyncio.AbstractEventLoop, context: dict) -> None:
        if not isinstance(context.get("exception"), ConnectionResetError):
            loop.default_exception_handler(context)

    loop.set_exception_handler(handler)


@asynccontextmanager
async def lifespan(app: FastAPI):
    flag_shutdown_on_signals()
    ignore_connection_resets(asyncio.get_running_loop())
    services.tasks.recover()
    services.checkpoints.prune()
    attachments.prune(services.store)
    config = services.config
    if config.remote.enabled:
        log.warning("Remote access on. Access token: %s  (also in %s)", remote.token(), remote.TOKEN_PATH)
    watcher = asyncio.create_task(watch(config, services.bus, services.admin))
    pr_sync = asyncio.create_task(services.pr_sync.run()) if config.pr_sync_minutes else None
    updater = asyncio.create_task(services.updater.run()) if config.auto_update else None
    scheduler = asyncio.create_task(services.scheduler.run()) if config.schedules else None
    lifetime = asyncio.create_task(lifecycle.run(
        services.idle, lifecycle.KeepAwake() if config.keep_awake else None,
        working=lambda: any(services.busy().values()),
        connected=lambda: bool(services.bus.clients or services.terminals.sessions),
        stop=services.stop_server,
    ))
    yield
    lifetime.cancel()
    watcher.cancel()
    for job in (pr_sync, scheduler, updater):
        if job:
            job.cancel()
    await services.terminals.close_all()
    await services.tasks.shutdown()


app = FastAPI(title="personal-agent", lifespan=lifespan)


@app.middleware("http")
async def guard_requests(request: Request, call_next):
    remote_enabled = services.config.remote.enabled
    if not host_allowed(request.headers.get("host"), remote_enabled):
        return JSONResponse({"detail": "unexpected host"}, status_code=403)
    if request.method != "GET" and not same_origin(request.headers.get("origin"), request.headers.get("host")):
        return JSONResponse({"detail": "forbidden origin"}, status_code=403)
    if services.idle:
        services.idle.touch()
    path = request.url.path
    if path not in PUBLIC_PATHS and not signed_in(request.cookies):
        if path.startswith("/api/"):
            return JSONResponse({"detail": "sign in required"}, status_code=401)
        return RedirectResponse("/login")
    response = await call_next(request)
    if path == "/" or path.endswith(".html"):
        # The page names the current build's scripts (their file names change with every build), so the
        # app window must check it every time; otherwise it keeps showing an old UI after an update.
        response.headers["Cache-Control"] = "no-cache"
    return response


@app.exception_handler(WorkspaceError)
async def workspace_error(request: Request, exc: WorkspaceError):
    return JSONResponse({"detail": str(exc)}, status_code=400)


@app.exception_handler(FileConflict)
async def file_conflict(request: Request, exc: FileConflict):
    return JSONResponse({"detail": str(exc)}, status_code=409)


@app.exception_handler(gitops.GitError)
async def git_error(request: Request, exc: gitops.GitError):
    return JSONResponse({"detail": str(exc)}, status_code=400)


for module in (access, admin, conversations, tasks, schedules, files, git, sockets):
    app.include_router(module.router)

DIST = PROJECT_ROOT / "frontend" / "dist"
if DIST.exists():
    app.mount("/", StaticFiles(directory=DIST, html=True), name="ui")
