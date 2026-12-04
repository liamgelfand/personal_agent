"""Applying changes to this app from the browser: rebuild the UI, restart or stop the server."""

from __future__ import annotations

import asyncio

from fastapi import APIRouter, HTTPException

from .. import services
from ..admin import AdminError

router = APIRouter(prefix="/api/admin")


@router.get("")
def admin_status() -> dict:
    return {**services.admin.status(), "busy": services.busy()}


@router.post("/rebuild")
async def admin_rebuild() -> dict:
    if services.admin.building:
        raise HTTPException(409, "a build is already running")
    asyncio.create_task(services.admin.rebuild_ui())
    return {"started": True}


def _refuse_while_busy(action: str, force: bool) -> None:
    busy = services.busy()
    if any(busy.values()) and not force:
        raise HTTPException(409, f"agents are running ({busy}); wait or force the {action}")


@router.post("/restart")
async def admin_restart(force: bool = False) -> dict:
    _refuse_while_busy("restart", force)
    # os._exit skips the lifespan, so end the task pipelines (and their Claude processes) first;
    # otherwise a leftover implementer could keep editing the worktree its resumed task works in.
    if services.admin.supervised:
        await services.terminals.close_all()
        await services.tasks.shutdown()
    try:
        await services.admin.restart()
    except AdminError as exc:
        raise HTTPException(400, str(exc)) from exc
    return {"restarting": True}


@router.post("/shutdown")
async def admin_shutdown(force: bool = False) -> dict:
    _refuse_while_busy("shutdown", force)
    await services.stop_server()
    return {"stopping": True}
