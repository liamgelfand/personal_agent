"""Agent tasks: follow, stop, merge, open a PR, discard."""

from __future__ import annotations

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from .. import gitops, services
from . import not_found

router = APIRouter(prefix="/api/tasks")


class MergeBody(BaseModel):
    message: str | None = None


class FollowUp(BaseModel):
    message: str


@router.get("")
def list_tasks(repo: str | None = None) -> list[dict]:
    return services.store.tasks(repo)


@router.get("/{task_id}")
def get_task(task_id: str) -> dict:
    task = services.store.task(task_id) or not_found("task")
    return {**task, "events": services.store.events(task_id=task_id)}


@router.post("/{task_id}/stop")
def stop_task(task_id: str) -> dict:
    return {"stopped": services.tasks.stop(task_id)}


@router.post("/{task_id}/follow-up")
async def follow_up_task(task_id: str, body: FollowUp) -> dict:
    services.store.task(task_id) or not_found("task")
    try:
        return await services.tasks.follow_up(task_id, body.message)
    except RuntimeError as exc:
        raise HTTPException(409, str(exc)) from exc


@router.post("/sync")
async def sync_pull_requests() -> dict:
    """Check every task PR on GitHub now, instead of waiting for the next round."""
    await services.pr_sync.sync_all()
    return {"ok": True}


@router.post("/{task_id}/address-review")
async def address_review(task_id: str) -> dict:
    services.store.task(task_id) or not_found("task")
    try:
        return await services.pr_sync.address_review(task_id)
    except RuntimeError as exc:
        raise HTTPException(409, str(exc)) from exc


@router.post("/{task_id}/fix-checks")
async def fix_checks(task_id: str) -> dict:
    services.store.task(task_id) or not_found("task")
    try:
        return await services.pr_sync.fix_checks(task_id)
    except RuntimeError as exc:
        raise HTTPException(409, str(exc)) from exc


@router.post("/{task_id}/merge")
async def merge_task(task_id: str, body: MergeBody) -> dict:
    services.store.task(task_id) or not_found("task")
    try:
        return {"sha": await services.tasks.merge(task_id, body.message)}
    except (RuntimeError, gitops.GitError) as exc:
        raise HTTPException(400, str(exc)) from exc


@router.post("/{task_id}/pr")
async def open_pr(task_id: str) -> dict:
    services.store.task(task_id) or not_found("task")
    try:
        return {"url": await services.tasks.open_pr(task_id)}
    except (RuntimeError, gitops.GitError) as exc:
        raise HTTPException(400, str(exc)) from exc


@router.delete("/{task_id}")
async def discard_task(task_id: str) -> dict:
    services.store.task(task_id) or not_found("task")
    saved = await services.tasks.discard(task_id)
    return {"ok": True, "saved": str(saved) if saved else None}
