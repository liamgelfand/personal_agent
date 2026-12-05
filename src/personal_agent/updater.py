"""Keeps the app on the newest main: pull, rebuild what changed, check that it renders, restart.

Every few minutes the server fetches origin/main. When it has new commits, this checkout is on main
with no local changes, and no agent work is running, it fast-forwards, reinstalls dependencies only if
their lockfiles changed, rebuilds the UI only if the frontend changed, and starts the new code on a
spare port to check that the UI renders (uicheck.py). If that passes, the server restarts into it and
open windows reload; if anything fails, the checkout and the UI go back to how they were.
"""

from __future__ import annotations

import asyncio
import logging
import shutil
import sys
from collections.abc import Callable

from . import gitops, procs, uicheck
from .admin import Admin
from .config import PROJECT_ROOT, Config

log = logging.getLogger(__name__)

FRONTEND = PROJECT_ROOT / "frontend"
STEP_TIMEOUT_S = 900  # npm ci, uv sync and the UI build may take minutes


class UpdateFailed(RuntimeError):
    pass


def _uv() -> list[str]:
    if uv := shutil.which("uv"):
        return [uv]
    return [getattr(sys, "_base_executable", None) or sys.executable, "-m", "uv"]


async def _run(*argv: str, cwd=None, what: str) -> str:
    result = await procs.run(*argv, cwd=cwd or PROJECT_ROOT, env=gitops.NO_PROMPT, timeout=STEP_TIMEOUT_S)
    if result.returncode != 0:
        tail = (result.err.strip() or result.out.strip()).splitlines()[-5:]
        raise UpdateFailed(f"{what} failed: " + " | ".join(tail))
    return result.out


class Updater:
    def __init__(self, config: Config, admin: Admin, busy: Callable[[], bool]):
        self.config, self.admin, self.busy = config, admin, busy
        self.failed: set[str] = set()  # commits that failed to update; not retried

    async def run(self) -> None:
        while True:
            try:
                await self.check()
            except Exception as exc:  # offline and the like: try again next round
                log.info("Update check failed: %s", exc)
            await asyncio.sleep(self.config.update_check_minutes * 60)

    async def check(self) -> None:
        if not self.admin.supervised:
            return  # nothing could restart into the new version
        root = PROJECT_ROOT
        if (await gitops.git(root, "branch", "--show-current")).strip() != "main":
            return  # someone is working on another branch here
        await gitops.git(root, "fetch", "--quiet", "origin", "main", env=gitops.NO_PROMPT, timeout=120)
        old = await gitops.head_sha(root)
        new = (await gitops.git(root, "rev-parse", "origin/main")).strip()
        if old == new or new in self.failed:
            return
        if (await gitops.git(root, "merge-base", old, new)).strip() != old:
            return  # main was rewritten or this checkout has commits of its own: not a fast-forward
        if (await gitops.git(root, "status", "--porcelain", "--untracked-files=no")).strip() or self.busy():
            return  # local changes, or agents working: try again next round
        await self.apply(old, new)

    async def apply(self, old: str, new: str) -> None:
        await self._status("updating", new)
        changed = set((await gitops.git(PROJECT_ROOT, "diff", "--name-only", old, new)).split())
        dist, backup = FRONTEND / "dist", FRONTEND / "dist.previous"
        swapped = False
        try:
            await _run("git", "merge", "--ff-only", "--quiet", new, what="git merge")
            if {"uv.lock", "pyproject.toml"} & changed:
                await _run(*_uv(), "sync", "--frozen", what="uv sync")
            if any(path.startswith("frontend/") for path in changed):
                npm = shutil.which("npm") or "npm"
                if "frontend/package-lock.json" in changed:
                    await _run(npm, "ci", "--no-audit", "--no-fund", cwd=FRONTEND, what="npm ci")
                await _run(npm, "run", "build", "--", "--outDir", "dist.next", "--emptyOutDir", cwd=FRONTEND,
                           what="UI build")
                shutil.rmtree(backup, ignore_errors=True)
                if dist.exists():
                    dist.rename(backup)
                (FRONTEND / "dist.next").rename(dist)
                swapped = True
            result = await uicheck.check_app(sys.executable, PROJECT_ROOT)
            if not result.ok:
                raise UpdateFailed(f"the new version did not render: {result}")
        except Exception as exc:
            await self._roll_back(old, changed, swapped)
            self.failed.add(new)
            await self._status("failed", new, str(exc))
            log.warning("Update to %s failed and was undone: %s", new[:12], exc)
            return
        shutil.rmtree(backup, ignore_errors=True)
        log.info("Updated to %s; restarting", new[:12])
        await self._status("restarting", new)
        await self.admin.restart()

    async def _roll_back(self, old: str, changed: set[str], swapped: bool) -> None:
        dist, backup = FRONTEND / "dist", FRONTEND / "dist.previous"
        await gitops.git(PROJECT_ROOT, "reset", "--quiet", "--keep", old, check=False)
        if swapped and backup.exists():
            shutil.rmtree(dist, ignore_errors=True)
            backup.rename(dist)
        if {"uv.lock", "pyproject.toml"} & changed:
            await _run(*_uv(), "sync", "--frozen", what="uv sync")
        shutil.rmtree(FRONTEND / "dist.next", ignore_errors=True)

    async def _status(self, state: str, version: str, error: str | None = None) -> None:
        self.admin.update = {"state": state, "version": version[:12], "error": error}
        await self.admin.bus.publish({"type": "admin_status", **self.admin.status()})
