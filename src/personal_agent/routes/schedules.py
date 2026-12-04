"""Scheduled tasks (config.yaml's `schedules`): when each runs, and running one now."""

from __future__ import annotations

from fastapi import APIRouter, HTTPException

from .. import services
from . import not_found

router = APIRouter(prefix="/api/schedules")


@router.get("")
def list_schedules() -> list[dict]:
    return services.scheduler.status()


@router.post("/{name}/run")
async def run_schedule(name: str) -> list[dict]:
    """Start a scheduled task now, without waiting for its time."""
    schedule = next((s for s in services.config.schedules if s.name == name), None) or not_found("schedule")
    try:
        return await services.scheduler.start(schedule)
    except (RuntimeError, ValueError, KeyError) as exc:
        raise HTTPException(400, str(exc)) from exc
