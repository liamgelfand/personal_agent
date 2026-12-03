"""A workspace's git state: status, diffs, stage/unstage/discard, commit, and the reviewer."""

from __future__ import annotations

import asyncio

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from .. import gitops, services
from ..review import review_workspace
from ..workspace import content_version
from .files import workspace

router = APIRouter()


class Paths(BaseModel):
    paths: list[str]


class CommitBody(BaseModel):
    message: str


@router.get("/api/git/status")
async def git_status(repo: str, task: str | None = None) -> dict:
    ws = workspace(repo, task)
    if not await gitops.is_repo(ws.path):
        return {"branch": "", "files": [], "is_repo": False}
    return {**await gitops.status(ws.path), "is_repo": True, "access": ws.access.value}


@router.get("/api/git/diff")
async def git_diff(repo: str, path: str, staged: bool = False, task: str | None = None) -> dict:
    """Both sides of a file's diff. An unstaged diff's modified side is the file itself, so it comes with
    the file's version: the diff view saves edits to it (reverted hunks) like the editor does."""
    ws = workspace(repo, task)
    file = ws.resolve(path)
    sides = await gitops.diff_sides(ws.path, path, staged)
    editable = not staged and file.is_file()
    return {**sides, "version": content_version(file.read_bytes()) if editable else None}


GIT_ACTIONS = {"stage": gitops.stage, "unstage": gitops.unstage, "discard": gitops.discard}


@router.post("/api/git/{action}")
async def git_action(action: str, repo: str, body: Paths, task: str | None = None) -> dict:
    if action not in GIT_ACTIONS:
        raise HTTPException(404, f"unknown action {action}")
    ws = workspace(repo, task)
    ws.require_write()
    for p in body.paths:
        ws.resolve(p)
    await GIT_ACTIONS[action](ws.path, body.paths)
    return {"ok": True}


@router.post("/api/git-commit")
async def git_commit(repo: str, body: CommitBody, task: str | None = None) -> dict:
    ws = workspace(repo, task)
    ws.require_write()
    if not body.message.strip():
        raise HTTPException(400, "commit message is empty")
    return {"sha": await gitops.commit(ws.path, body.message.strip())}


@router.get("/api/review")
def get_review(repo: str, task: str | None = None) -> dict:
    ws = workspace(repo, task)
    return {"review": services.store.review(ws.key), "running": ws.key in services.reviews_running}


@router.post("/api/review")
async def start_review(repo: str, task: str | None = None) -> dict:
    ws = workspace(repo, task)
    if ws.key in services.reviews_running:
        raise HTTPException(409, "a review is already running")

    async def run() -> None:
        services.reviews_running.add(ws.key)
        try:
            await review_workspace(ws, services.config, services.store, services.bus)
        except Exception as exc:
            await services.bus.publish({"type": "review_failed", "workspace": ws.key, "message": str(exc)})
        finally:
            services.reviews_running.discard(ws.key)

    asyncio.create_task(run())
    return {"started": True}
