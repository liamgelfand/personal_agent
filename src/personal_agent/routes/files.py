"""A workspace's files: the tree, reading and saving, create/rename/delete, and text search."""

from __future__ import annotations

import asyncio

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from .. import services
from ..workspace import (
    Workspace,
    create_entry,
    delete_entry,
    get_workspace,
    list_entries,
    read_file,
    rename_entry,
    search,
    write_file,
)

router = APIRouter(prefix="/api/fs")


def workspace(repo: str, task: str | None) -> Workspace:
    return get_workspace(services.config, services.store, repo, task)


class FileWrite(BaseModel):
    content: str
    version: str | None = None  # the version the editor read; None overwrites unconditionally


class EntryCreate(BaseModel):
    path: str
    dir: bool = False


class EntryRename(BaseModel):
    path: str
    new_path: str


@router.get("/tree")
async def tree(repo: str, task: str | None = None) -> dict:
    ws = workspace(repo, task)
    files, dirs, truncated = await list_entries(ws)
    return {"root": str(ws.path), "access": ws.access.value, "files": files, "dirs": dirs, "truncated": truncated}


@router.get("/file")
def get_file(repo: str, path: str, task: str | None = None) -> dict:
    return read_file(workspace(repo, task), path)


@router.put("/file")
def put_file(repo: str, path: str, body: FileWrite, task: str | None = None) -> dict:
    return {"ok": True, "version": write_file(workspace(repo, task), path, body.content, body.version)}


async def _fs_changed(repo: str, task: str | None) -> None:
    """Tell clients now rather than after the watcher's debounce."""
    await services.bus.publish({"type": "fs_changed", "repo": repo, "task": task})


@router.post("/entry")
async def create_fs_entry(repo: str, body: EntryCreate, task: str | None = None) -> dict:
    await asyncio.to_thread(create_entry, workspace(repo, task), body.path, body.dir)
    await _fs_changed(repo, task)
    return {"ok": True}


@router.post("/rename")
async def rename_fs_entry(repo: str, body: EntryRename, task: str | None = None) -> dict:
    await asyncio.to_thread(rename_entry, workspace(repo, task), body.path, body.new_path)
    await _fs_changed(repo, task)
    return {"ok": True}


@router.delete("/entry")
async def delete_fs_entry(repo: str, path: str, task: str | None = None) -> dict:
    await asyncio.to_thread(delete_entry, workspace(repo, task), path)
    await _fs_changed(repo, task)
    return {"ok": True}


@router.get("/search")
async def search_files(repo: str, q: str, regex: bool = False, case: bool = False, task: str | None = None) -> dict:
    try:
        return await search(workspace(repo, task), q, regex, case)
    except ValueError as exc:  # bad regular expression
        raise HTTPException(400, f"invalid pattern: {exc}") from exc
