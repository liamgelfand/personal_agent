"""Agent tasks: implementer -> reviewer -> fix loop, each task isolated in its own git worktree.

The pipeline is code-driven rather than left to the orchestrator, so every implementation
is reviewed. Once a task is ready the server commits what the implementer left, pushes the
branch and opens a PR (see TaskManager._finish); nothing is ever merged automatically.
A task interrupted by a server restart resumes on the next start (see TaskManager.recover).
"""

from __future__ import annotations

import asyncio
import fnmatch
import logging
import re
import time
import uuid
from collections import defaultdict
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

from claude_agent_sdk import ClaudeAgentOptions

from . import bootstrap, github, gitops, judge, secretscan
from .agents import NO_ATTRIBUTION, load_agent
from .bus import Bus
from .config import DISCARDED_DIR, WORKTREES_DIR, Access, Config
from .guards import ApprovalPolicy, guard_hook
from .review import has_open_findings, review_workspace
from .runner import UsageLimitReached, run_agent
from .store import Store
from .workspace import get_workspace

IMPLEMENTER_TOOLS = ["Read", "Grep", "Glob", "Edit", "Write", "MultiEdit", "Bash", "TodoWrite"]
ACTIVE = {"queued", "implementing", "reviewing", "fixing"}
UNLIMITED_SLOTS = 1_000  # max_parallel_tasks 0: no limit in practice
LIMIT_POLL_S = 60  # how often a task held for the 5-hour limit checks again
PHASES = {"implementing", "reviewing", "fixing"}
SETTLED = {"ready", "failed", "stopped"}  # finished, with the worktree kept for the user
MAX_ATTEMPTS = 3  # best-of-N: independent attempts at one task
MAX_RESUME_ATTEMPTS = 3
FIX_PROMPT = (
    "The reviewer found issues to fix. Fix every blocking and should_fix finding below, then re-verify: "
    "the relevant tests and the type check, not a full frontend build.\n\n"
)
RESUME_PROMPT = (
    "The server restarted while you were working. Continue where you left off; check `git status` "
    "and the files first, since your last tool call may not have completed."
)
FOLLOW_UP_PROMPT = (
    "The user reviewed your work on this task and asks for more. Make this change in the same worktree, "
    "then re-verify:\n\n"
)
RESTART_NOTE = (
    "\n\nThe server restarted during an earlier attempt at this, and that session could not be "
    "resumed. The worktree may already hold uncommitted work from it: inspect it first (`git status`, "
    "`git diff`) and keep what is good rather than starting over."
)


VERIFY_SECTION = re.compile(r"^\s*(?:#+\s*)?verify\b", re.IGNORECASE | re.MULTILINE)

# New files with these names are never committed and pushed by the finish step.
SECRET_FILES = (
    ".env", ".env.*", "*.pem", "*.key", "*.p12", "*.pfx", "*.keystore", "*.jks", "*.kdbx", "id_rsa*", "id_dsa*",
    "id_ecdsa*", "id_ed25519*", ".netrc", ".npmrc", ".pypirc", "credentials*", "*secret*", "*.tfstate",
)


def _secret_like(path: str) -> bool:
    name = path.rsplit("/", 1)[-1].lower()
    return any(fnmatch.fnmatchcase(name, pattern) for pattern in SECRET_FILES)


def _slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")[:40] or "task"


def _format_findings(review: dict[str, Any]) -> str:
    lines = [f"Reviewer summary: {review.get('summary', '')}"]
    for f in review.get("findings", []):
        if f["severity"] != "nit":
            lines.append(f"- [{f['severity']}] {f['file']}:{f['line']} {f['title']}: {f['detail']}")
    return "\n".join(lines)


def _duration(seconds: float, short: bool = False) -> str:
    minutes, secs = divmod(round(seconds), 60)
    if not minutes:
        return f"{secs}s"
    return f"{round(seconds / 60)}m" if short else f"{minutes}m {secs}s"


def _group_key(group_id: str) -> str:
    """Where a group's verdict is kept (in the reviews table: it is the judge's review of the attempts)."""
    return f"group:{group_id}"


class ResumeFailed(RuntimeError):
    """A resumed implementer session failed before doing any work (e.g. its session file is gone)."""


class TaskManager:
    def __init__(self, config: Config, store: Store, bus: Bus):
        self.config, self.store, self.bus = config, store, bus
        self.running: dict[str, asyncio.Task] = {}
        # At most max_parallel_tasks pipelines work at once; the others wait as "queued".
        self.slots = asyncio.Semaphore(config.max_parallel_tasks or UNLIMITED_SLOTS)
        self.discarding: set[str] = set()
        self.stopping: set[str] = set()
        # One finish step per task at a time, e.g. the pipeline's and an "Open PR" click.
        self.finish_locks: defaultdict[str, asyncio.Lock] = defaultdict(asyncio.Lock)
        # Best-of-N: one judgement per group of attempts, and the judge runs still going.
        self.group_locks: defaultdict[str, asyncio.Lock] = defaultdict(asyncio.Lock)
        self.judging: set[asyncio.Task] = set()
        # Called as watcher(task, event, detail) when a task finishes or its PR changes (see announce).
        self.watchers: list[Callable[[dict[str, Any], str, str], Awaitable[None]]] = []
        # Set when the server begins shutting down. Agent runs then fail or end early (on a console
        # Ctrl+C the Claude children get the signal too); those endings must not become a final status.
        self.shutting_down = False

    async def shutdown(self) -> None:
        """End running pipelines without changing their status, so the next start resumes them.

        Cancelling a run makes the SDK close its Claude process (stdin EOF, then terminate, then
        kill: about 15s at worst), so wait for that rather than leave a process editing the worktree.
        """
        self.shutting_down = True
        jobs = set(self.running.values()) | self.judging
        for job in jobs:
            job.cancel()
        if jobs:
            await asyncio.wait(jobs, timeout=20)

    def recover(self) -> None:
        """Re-queue tasks that were mid-run when the server stopped; call with the event loop running.

        Implementing and fixing continue the implementer's Claude session; reviewing reruns the
        current review round. Each task gets MAX_RESUME_ATTEMPTS restarts, so a task that keeps
        crashing the server ends as failed instead of looping. Finished tasks whose worktree was
        removed outside the app are retired (marked discarded).
        """
        for task in self.store.tasks():
            if task["status"] not in ACTIVE:
                if task["status"] in SETTLED and not Path(task["worktree"]).is_dir():
                    # Removed outside the app (e.g. its PR was merged and the folder cleaned up): there is
                    # nothing left to open, merge or discard, so stop listing it.
                    self.store.update_task(task["id"], status="discarded", error="the worktree no longer exists")
                continue
            if not Path(task["worktree"]).is_dir():
                self.store.update_task(task["id"], status="stopped", error="server restarted and the worktree is gone")
            elif task["resume_attempts"] >= MAX_RESUME_ATTEMPTS:
                error = f"the server restarted {task['resume_attempts'] + 1} times during this task; gave up resuming"
                self.store.add_event({"type": "error", "message": error}, task_id=task["id"])
                self.store.update_task(task["id"], status="failed", error=error)
            elif task["status"] == "queued":  # never started: simply start it now
                self.running[task["id"]] = asyncio.create_task(self._pipeline(task["id"]))
            else:
                self.store.update_task(task["id"], resume_attempts=task["resume_attempts"] + 1)
                self.running[task["id"]] = asyncio.create_task(self._pipeline(task["id"], resume=True))
        # Attempts that all finished while the judge was interrupted (or before it ran) get judged now.
        for group_id in {t["group_id"] for t in self.store.tasks() if t["group_id"]}:
            self._judge_later(group_id)

    def auto_merges(self, task: dict[str, Any]) -> bool:
        """Whether the app merges this task's PR itself once CI passes (see PrSync): a ready task a chat
        started, with an open PR and a clean final review, unless the user asked to merge it themselves."""
        return (
            self.config.auto_follow_tasks and self.config.merges_automatically(task["repo"])
            and bool(task.get("conversation_id")) and not task.get("hold_merge")
            and task["status"] == "ready" and task["pr_state"] == "open" and judge.clean_review(self.store, task)
        )

    async def announce(self, task: dict[str, Any], event: str, detail: str = "") -> None:
        """Tell the watchers (the chat that started the task) something happened: ready, failed,
        merged, closed, ci_failed. Never lets a watcher's failure break the task pipeline."""
        for watcher in self.watchers:
            try:
                await watcher(task, event, detail)
            except Exception:
                logging.getLogger(__name__).exception("Task watcher failed")

    async def _publish_task(self, task_id: str, **fields: Any) -> dict[str, Any]:
        task = self.store.update_task(task_id, **fields)
        await self.bus.publish({"type": "task_updated", "task": task})
        if self.bus.notifier and fields.get("status") in ("ready", "failed"):
            verb = "is ready for review" if fields["status"] == "ready" else "failed"
            message = f"{task['title']} ({task['repo']})"
            if task["pr_url"]:
                message += f"\n{'Compare page' if task['pr_state'] == 'compare' else 'PR'}: {task['pr_url']}"
            await self.bus.notifier.send(f"Task {verb}", message)
        return task

    async def _emit(self, task_id: str, event: dict[str, Any]) -> None:
        self.store.add_event(event, task_id=task_id)
        await self.bus.publish({**event, "task_id": task_id})

    async def create_attempts(
        self, repo_name: str, title: str, spec: str, conversation_id: str | None, attempts: int,
        important: bool = False, base_branch: str | None = None, hold_merge: bool = False,
    ) -> list[dict[str, Any]]:
        """Best-of-N: `attempts` independent tasks for the same spec. Once all have finished, a judge
        picks one to keep and only that one gets a PR. One attempt is just a task. `base_branch` and
        `hold_merge`: see create."""
        if not 1 <= attempts <= MAX_ATTEMPTS:
            raise ValueError(f"attempts must be between 1 and {MAX_ATTEMPTS}")
        if attempts == 1:
            return [await self.create(repo_name, title, spec, conversation_id, important=important,
                                      base_branch=base_branch, hold_merge=hold_merge)]
        group_id = uuid.uuid4().hex[:8]
        return [
            await self.create(repo_name, title, spec, conversation_id, group_id=group_id, attempt=n,
                              important=important, base_branch=base_branch, hold_merge=hold_merge)
            for n in range(1, attempts + 1)
        ]

    async def create(
        self, repo_name: str, title: str, spec: str, conversation_id: str | None,
        group_id: str | None = None, attempt: int | None = None, important: bool = False,
        base_branch: str | None = None, hold_merge: bool = False,
    ) -> dict[str, Any]:
        """Start a task from `base_branch` (default: the repo's own base_branch, else its default branch);
        its PR targets the same branch. `hold_merge`: never merge its PR automatically."""
        repo = self.config.repo(repo_name)
        if repo.access is not Access.WRITE:
            raise PermissionError(f"repo '{repo_name}' is read-only")
        if not await gitops.has_commits(repo.path):
            raise RuntimeError(f"repo '{repo_name}' has no commits yet; make an initial commit before starting tasks")
        task_id = uuid.uuid4().hex[:8]
        branch = f"agent/{_slug(title)}-{task_id}"
        worktree = WORKTREES_DIR / repo.name / task_id
        asked = (base_branch or "").strip().removeprefix("origin/")
        start = await gitops.task_base(repo.path, asked or repo.base_branch)
        base = None if start == "HEAD" else start.removeprefix("origin/")
        await gitops.add_worktree(repo.path, worktree, branch, start)
        try:
            task = self.store.create_task(
                id=task_id, conversation_id=conversation_id, repo=repo.name, title=title, spec=spec,
                branch=branch, base_sha=await gitops.head_sha(worktree), worktree=str(worktree),
                group_id=group_id, attempt=attempt, model=self.config.models.important if important else None,
                base_branch=base, hold_merge=int(hold_merge),
            )
        except BaseException:
            await gitops.remove_worktree(repo.path, worktree, branch)  # without a task row nothing else would
            raise
        await self._emit(task_id, {"type": "text", "agent": "pipeline", "text": f"Branched {branch} from {start}"})
        await self.bus.publish({"type": "task_updated", "task": task})
        self.running[task_id] = asyncio.create_task(self._pipeline(task_id))
        return task

    async def set_hold_merge(self, task_id: str, hold: bool) -> dict[str, Any]:
        """Keep the task's PR from being merged automatically, or lift that again (the repo's setting then
        decides)."""
        task = self.store.task(task_id)
        if task is None:
            raise KeyError(task_id)
        if task["status"] in ("merged", "discarded"):
            raise RuntimeError(f"the task is already {task['status']}")
        return await self._publish_task(task_id, hold_merge=int(hold))

    def stop(self, task_id: str) -> bool:
        if job := self.running.get(task_id):
            self.stopping.add(task_id)
            job.cancel()
            return True
        return False

    async def follow_up(self, task_id: str, message: str) -> dict[str, Any]:
        """Ask a finished task for more: the implementer continues in the same worktree (and Claude
        session, where it can), then the review rounds and the finish step run again. An open PR
        gets the new commits."""
        task = self.store.task(task_id)
        if task is None:
            raise KeyError(task_id)
        if task_id in self.running or task["status"] not in SETTLED:
            raise RuntimeError(f"the task is {task['status']}; follow up once it is ready, failed or stopped")
        if not Path(task["worktree"]).is_dir():
            raise RuntimeError("the task's worktree no longer exists")
        if not message.strip():
            raise RuntimeError("the follow-up is empty")
        async with self.finish_locks[task_id]:  # a push or PR still in progress finishes first
            await self._emit(task_id, {"type": "user", "text": message})
            task = await self._publish_task(
                task_id, status="queued", phase=None, error=None, finish_error=None, follow_up=message,
                resume_attempts=0,
            )
            self.running[task_id] = asyncio.create_task(self._pipeline(task_id))
        return task

    async def discard(self, task_id: str) -> Path | None:
        """Delete the task's worktree and branch. Work not merged anywhere is saved as a patch first;
        returns that patch, if any."""
        # A running finish step (push, gh) completes first rather than lose its worktree halfway.
        async with self.finish_locks[task_id]:
            return await self._discard(task_id)

    async def _discard(self, task_id: str) -> Path | None:
        # Wait for a running pipeline to actually end (and its Claude Code process to exit) before
        # deleting the worktree it is working in; on Windows the folder is locked until then.
        if job := self.running.get(task_id):
            self.discarding.add(task_id)
            job.cancel()
            await asyncio.wait({job}, timeout=30)
        task = self.store.task(task_id)
        repo = self.config.repo(task["repo"])
        worktree = Path(task["worktree"])
        saved = await gitops.save_unmerged_work(
            repo.path, worktree, task["base_sha"], DISCARDED_DIR / f"{repo.name}-{task_id}.patch"
        )
        await gitops.remove_worktree(repo.path, worktree, task["branch"])
        await self._publish_task(task_id, status="discarded")
        return saved

    async def merge(self, task_id: str, message: str | None) -> str:
        """Merge the task branch into the repo's checked-out branch, then remove the worktree.

        Uncommitted task changes are committed first with `message`. A failed merge is aborted,
        leaving the main checkout exactly as it was. Waits for a running finish step (the status
        is already ready while the pipeline pushes), so that never loses its worktree halfway.
        """
        async with self.finish_locks[task_id]:
            return await self._merge(task_id, message)

    async def _merge(self, task_id: str, message: str | None) -> str:
        task = self.store.task(task_id)
        if task["status"] in ACTIVE:
            raise RuntimeError("wait for the task to finish (or stop it) before merging")
        repo = self.config.repo(task["repo"])
        worktree = Path(task["worktree"])
        if (await gitops.status(worktree))["files"]:
            if not (message and message.strip()):
                raise RuntimeError("the task has uncommitted changes; give a commit message to commit them")
            await gitops.stage(worktree, ["."])
            await gitops.commit(worktree, message.strip())
        if await gitops.head_sha(worktree) == task["base_sha"]:
            raise RuntimeError("the task branch has no changes to merge")
        try:
            await gitops.git(repo.path, "merge", "--no-ff", "-m", f"Merge task: {task['title']}", task["branch"])
        except gitops.GitError as exc:
            await gitops.git(repo.path, "merge", "--abort", check=False)
            raise RuntimeError(f"merge failed and was aborted; your checkout is unchanged. {exc}") from exc
        sha = (await gitops.git(repo.path, "rev-parse", "--short", "HEAD")).strip()
        await gitops.remove_worktree(repo.path, worktree, task["branch"])
        await self._publish_task(task_id, status="merged")
        return sha

    async def open_pr(self, task_id: str) -> str:
        """The "Open PR" button: rerun the finish step and report its failure, if any."""
        task = self.store.task(task_id)
        if task["status"] in ACTIVE | {"merged", "discarded"}:
            raise RuntimeError(f"cannot open a PR for a task that is {task['status']}")
        task = await self.finish(task_id)
        if not task["pr_url"]:
            raise RuntimeError(task["finish_error"] or "could not open a PR")
        return task["pr_url"]

    async def pr_merged(self, task_id: str, detail: str = "") -> None:
        """The task's PR was merged on GitHub: its worktree and local branch are no longer needed.
        `detail` says how, when the app merged it itself."""
        async with self.finish_locks[task_id]:
            task = self.store.task(task_id)
            if task["status"] not in SETTLED:
                return
            repo = self.config.repo(task["repo"])
            await gitops.remove_worktree(repo.path, Path(task["worktree"]), task["branch"])
            note = {"type": "finished", "agent": "pipeline", "url": task["pr_url"], "pr_state": "merged",
                    "text": f"{detail or 'The pull request was merged on GitHub'}; removed the task's worktree"}
            await self._emit(task_id, note)
            merged = await self._publish_task(task_id, status="merged", pr_state="merged")
            await self.announce(merged, "merged", detail)
            if self.bus.notifier:
                await self.bus.notifier.send("PR merged", f"{task['title']} ({task['repo']})")

    async def pr_closed(self, task_id: str) -> None:
        """The task's PR was closed without merging. The worktree stays, in case the work is wanted."""
        await self._emit(task_id, {"type": "warning", "message": "The pull request was closed without merging"})
        await self.announce(await self._publish_task(task_id, pr_state="closed"), "closed")

    async def finish(self, task_id: str) -> dict[str, Any]:
        return await self._publish_task(task_id, **await self._finish(task_id))

    async def _finish(self, task_id: str) -> dict[str, Any]:
        """Commit leftover changes, push the task branch and open a PR; returns the task fields it set.

        Runs in the server process, not through the agent guard. Never merges and never pushes to
        the default branch, and refuses to push anything that looks like a credential. Once a PR is
        open, only pushes (a follow-up's changes then update it); a compare-page fallback is retried,
        since `gh pr list` keeps that from opening a duplicate. Failures are returned as
        `finish_error`. Serialized per task, and the result is stored before the lock is released,
        so a second run sees the first one's PR.
        """
        async with self.finish_locks[task_id]:
            fields = await self._finish_locked(task_id)
            if fields:
                self.store.update_task(task_id, **fields)
            return fields

    async def _finish_locked(self, task_id: str) -> dict[str, Any]:
        task = self.store.task(task_id)
        if task["status"] in ("merged", "discarded"):  # merged or discarded while this run waited
            return {"finish_error": f"the task was {task['status']}, so no PR was opened"}
        try:
            repo = self.config.repo(task["repo"])
            if repo.access is not Access.WRITE:
                raise RuntimeError(f"repo '{repo.name}' is read-only")
            worktree, branch = Path(task["worktree"]), task["branch"]
            base = task["base_branch"] or repo.base_branch or await gitops.default_branch(repo.path)
            if branch in (base, "main", "master"):
                raise RuntimeError(f"refusing to push the default branch '{branch}'")
            if not await gitops.remote_url(worktree):
                raise RuntimeError("the repo has no 'origin' remote to push to")
            files = (await gitops.status(worktree))["files"]
            new = [f["path"] for f in files if f["untracked"] or f["index"] == "A"]
            if secrets := [p for p in new if _secret_like(p)]:
                raise RuntimeError(
                    f"new files that may hold secrets: {', '.join(secrets)}. Delete them, add them to "
                    ".gitignore or commit them yourself, then use Open PR"
                )
            if files:
                await gitops.stage(worktree, ["."])
            if leaks := await secretscan.staged_leaks(worktree, task["base_sha"]):
                if files:
                    await gitops.git(worktree, "reset", "--quiet")  # unstage again; the files stay as they are
                raise RuntimeError(
                    f"possible credentials in {', '.join(map(str, leaks))}. Remove them (and rotate any real "
                    "key), then use Open PR"
                )
            if files:
                await gitops.commit(worktree, f"{task['title']}\n\nTask {task_id}")
            if await gitops.head_sha(worktree) == task["base_sha"]:
                raise RuntimeError("the task made no changes, so there is nothing to push")
            # An explicit refspec, so the push can only ever update the task's own branch.
            await gitops.git(worktree, "push", "-u", "origin", f"refs/heads/{branch}:refs/heads/{branch}",
                             env=gitops.NO_PROMPT, timeout=gitops.PUSH_TIMEOUT_S)
        except Exception as exc:
            return await self._finish_failed(task_id, f"Could not push the branch: {exc}")
        if task["pr_url"] and task["pr_state"] == "open":
            note = {"type": "finished", "agent": "pipeline", "url": task["pr_url"], "pr_state": "open",
                    "text": "Pushed the changes to the open pull request"}
            await self._emit(task_id, note)
            return {"finish_error": None}
        review = self.store.review(f"{task['repo']}@{task_id}")
        draft = bool(review and has_open_findings(review))  # the pipeline never gets here then; Open PR does
        try:
            body = self._pr_body(task, review)
            url, state, error = await github.open_pr(worktree, base, branch, task["title"], body, draft), "open", None
        except Exception as exc:
            error = f"gh could not open the PR ({exc})"
            remote = gitops.github_repo(await gitops.remote_url(worktree) or "")
            if not remote:
                return await self._finish_failed(task_id, f"{error}; origin is not a GitHub remote")
            url, state = gitops.compare_url(*remote, base, branch, task["title"]), "compare"
            await self._emit(task_id, {"type": "warning", "message": f"{error}. Open the compare page to create it."})
        text = (f"Opened {'draft ' if draft else ''}pull request" if state == "open"
                else "Pushed the branch; open the compare page to create the PR")
        if new:
            text += f". Committed new files: {', '.join(new)}"
        await self._emit(
            task_id, {"type": "finished", "agent": "pipeline", "url": url, "pr_state": state, "text": text}
        )
        return {"pr_url": url, "pr_state": state, "finish_error": error}

    async def _finish_failed(self, task_id: str, message: str) -> dict[str, Any]:
        await self._emit(task_id, {"type": "warning", "message": message})
        return {"finish_error": message}

    @staticmethod
    def _pr_body(task: dict[str, Any], review: dict[str, Any] | None) -> str:
        if review:
            count = len(review.get("findings", []))
            summary = f"{review.get('summary', '')} ({count} finding{'' if count == 1 else 's'})"
        else:
            summary = "not run"
        parts = [task["spec"], "---", f"Review: {summary}"]
        if review and has_open_findings(review):
            open_findings = _format_findings(review).split(chr(10), 1)[1:]
            parts.append("**The final review still has open findings:**" + "".join(chr(10) + f for f in open_findings))
        if VERIFY_SECTION.search(task["spec"]):
            parts.append("How to test: follow the Verify section above.")
        return "\n\n".join(parts)

    def _implementer_options(self, ws, session_id: str | None) -> ClaudeAgentOptions:
        task = self.store.task(ws.task_id)
        model = (task and task["model"]) or self.config.models.implementer
        implementer = load_agent("implementer", model)
        prompt = implementer.prompt + "\n\n" + bootstrap.environment_section(ws.repo, ws.path, "implementer")
        return ClaudeAgentOptions(
            cwd=ws.path,
            system_prompt={"type": "preset", "preset": "claude_code", "append": prompt},
            model=model,
            allowed_tools=IMPLEMENTER_TOOLS,
            disallowed_tools=["PowerShell", "Agent", "Task", "WebSearch", "WebFetch"],
            hooks={"PreToolUse": [
                guard_hook([ws.as_root()], ws.path, self.bus.approver({"task_id": ws.task_id}),
                           ApprovalPolicy(self.config.auto_approve, self.store.approval_rules,
                                          self.config.unrestricted)),
                bootstrap.dependency_link_hook(
                    ws.path, lambda links, command: self._unlinked(ws.task_id, links, command)
                ),
            ]},
            setting_sources=self.config.agents.setting_sources,
            settings=NO_ATTRIBUTION,
            max_turns=self.config.max_turns,
            env={"BASH_MAX_OUTPUT_LENGTH": str(self.config.bash_output_limit)},
            resume=session_id,
        )

    async def _implement(self, ws, prompt: str, session_id: str | None) -> dict[str, Any]:
        """Run the implementer, saving its session id as soon as it is known so a restart can resume it.

        Returns the run's turns and cost. Raises ResumeFailed when a resumed session (`session_id` set)
        fails before any text or tool use.
        """
        worked = False
        try:
            async for event in run_agent(
                self._implementer_options(ws, session_id), prompt, self.store, self.bus, "task", ws.task_id
            ):
                if event["type"] == "session":
                    self.store.update_task(ws.task_id, session_id=event["session_id"])
                elif event["type"] in ("text", "tool"):
                    worked = True
                    await self._emit(ws.task_id, {**event, "agent": "implementer"})
                elif event["type"] == "result":
                    self.store.update_task(ws.task_id, session_id=event["session_id"])
                    if event.get("limit"):
                        raise UsageLimitReached(event["limit"])
                    if event["is_error"]:
                        raise RuntimeError("; ".join(event["errors"] or ["implementer failed"]))
                    return {"turns": event.get("num_turns"), "cost_usd": event.get("cost_usd")}
            raise RuntimeError("the implementer ended without a result")
        except Exception as exc:
            if session_id and not worked and not isinstance(exc, UsageLimitReached):
                raise ResumeFailed(str(exc)) from exc
            raise

    async def _continue_implementer(
        self, ws, session_id: str | None, prompt: str, fresh_prompt: str,
    ) -> dict[str, Any]:
        """Send `prompt` to the saved implementer session, or, if it can't be resumed, start a new
        session with `fresh_prompt` (which must stand on its own).

        Only a session that could not be resumed at all is replaced; a resumed session that fails
        later fails the task as usual.
        """
        if session_id:
            try:
                return await self._implement(ws, prompt, session_id)
            except ResumeFailed as exc:
                if self.shutting_down:
                    raise
                text = f"Could not resume session, restarted phase ({exc})"
        else:
            text = "No saved session to resume, restarted phase from the spec"
        await self._emit(ws.task_id, {"type": "resumed", "agent": "pipeline", "text": text})
        return await self._implement(ws, fresh_prompt, None)

    async def _wait_for_slot(self, task_id: str) -> None:
        if self.slots.locked():
            limit = self.config.max_parallel_tasks
            text = f"Waiting for a free slot ({limit} task{'s' if limit > 1 else ''} already running)"
            await self._emit(task_id, {"type": "text", "agent": "pipeline", "text": text})
        await self.slots.acquire()
        try:
            await self._wait_for_limit(task_id)
        except BaseException:
            self.slots.release()
            raise

    def _limit_pause(self) -> tuple[float, float] | None:
        """(utilization, resets_at) while the 5-hour limit is too full to start a task, else None."""
        window = self.bus.rate_limits.get("five_hour") if isinstance(self.bus.rate_limits, dict) else None
        if not isinstance(window, dict) or window.get("utilization") is None:
            return None
        used, resets_at = float(window["utilization"]), float(window.get("resetsAt") or 0)
        if used < self.config.pause_tasks_at or (resets_at and time.time() >= resets_at):
            return None
        return used, resets_at

    def hold_note(self) -> str:
        """Why a queued task would not start right now, for the chat agent (empty if it would), so it
        doesn't tell the user a held task is running."""
        if pause := self._limit_pause():
            used, resets_at = pause
            when = time.strftime("%H:%M", time.localtime(resets_at)) if resets_at else "the limit resets"
            return (f"It is queued, not running yet: tasks wait while the 5-hour limit is at least "
                    f"{round(self.config.pause_tasks_at * 100)}% used (now {round(used * 100)}%), so it starts "
                    f"on its own after {when}.")
        if self.slots.locked():
            return "It is queued, not running yet: it starts on its own when a running task finishes."
        return ""

    async def _wait_for_limit(self, task_id: str) -> None:
        """Hold a new task while the 5-hour limit is nearly used, so it doesn't start only to stop at
        the limit midway (and pay again to pick its work back up)."""
        if not (pause := self._limit_pause()):
            return
        used, resets_at = pause
        when = time.strftime("%H:%M", time.localtime(resets_at)) if resets_at else "it resets"
        text = f"Waiting for the 5-hour limit: {round(used * 100)}% used, starts after {when}"
        await self._emit(task_id, {"type": "text", "agent": "pipeline", "text": text})
        while self._limit_pause():
            await asyncio.sleep(LIMIT_POLL_S)

    async def _bootstrap(self, ws) -> None:
        """Prepare a new worktree: link node_modules from the main checkout, run the repo's setup.

        Nothing here fails the task; problems are logged and the implementer copes as before.
        """
        try:
            if linked := await gitops.link_dependencies(ws.repo.path, ws.path):
                text = "Linked from the main checkout: " + ", ".join(linked)
                await self._emit(ws.task_id, {"type": "text", "agent": "pipeline", "text": text})
        except (OSError, gitops.GitError) as exc:
            await self._emit(ws.task_id, {"type": "warning", "message": f"Could not link node_modules: {exc}"})
        for failure in await bootstrap.run_setup(ws.repo.setup, ws.path):
            message = f"Setup command failed (continuing): {failure}"
            await self._emit(ws.task_id, {"type": "warning", "message": message})

    async def _unlinked(self, task_id: str, links: list[str], command: str) -> None:
        await self._emit(task_id, {"type": "text", "agent": "pipeline", "text": bootstrap.unlink_note(links, command)})

    async def _record_phase(
        self, task_id: str, phase: str, round_no: int | None, started: float, stats: dict[str, Any] | None = None,
    ) -> None:
        ended = time.time()
        stats = stats or {}
        seconds = round(ended - started, 1)
        parts = [f"{phase.capitalize()}{f' {round_no}' if round_no else ''} took {_duration(seconds)}"]
        if stats.get("turns"):
            parts.append(f"{stats['turns']} turns")
        if stats.get("cost_usd") is not None:
            parts.append(f"${stats['cost_usd']:.2f} API-equivalent")
        await self._emit(task_id, {
            "type": "phase", "agent": "pipeline", "phase": phase, "round": round_no, "started_at": started,
            "ended_at": ended, "seconds": seconds, "turns": stats.get("turns"), "cost_usd": stats.get("cost_usd"),
            "text": " · ".join(parts),
        })

    def _timing_summary(self, task_id: str) -> str:
        """e.g. "bootstrap 4s, implement 9m, review 5m", from every phase event (across restarts too)."""
        phases = [e for e in self.store.events(task_id=task_id) if e["type"] == "phase"]
        return ", ".join(f"{e['phase']} {_duration(e['seconds'], short=True)}" for e in phases)

    async def _pipeline(self, task_id: str, resume: bool = False) -> None:
        task = self.store.task(task_id)
        ws = get_workspace(self.config, self.store, task["repo"], task_id)
        follow_up = task["follow_up"]
        has_slot = False
        try:
            await self._wait_for_slot(task_id)
            has_slot = True
            spec_prompt = (
                f"Task: {task['title']}\n\n{task['spec']}\n\n"
                f"You are in an isolated git worktree on branch {task['branch']}"
                + (f", started from {task['base_branch']} (the base branch its PR targets). "
                   if task["base_branch"] else ". ") +
                "Do not commit: the user reviews and commits the changes."
            )
            if follow_up:  # stands on its own, for when the earlier session can't be resumed
                spec_prompt += f"\n\nThat work is done (see the worktree). The user then asked:\n{follow_up}"
            # The phase to pick up after a restart; None once it has been resumed (or on a fresh run).
            resume_phase = None
            start_round = 0
            max_rounds = self.config.max_review_rounds
            review: dict[str, Any] = {}
            if resume:
                resume_phase = task["phase"] or (task["status"] if task["status"] in PHASES else "implementing")
                start_round = min(max(task["review_rounds"] - 1, 0), max_rounds - 1)
                await self._emit(task_id, {"type": "resumed", "agent": "pipeline", "phase": resume_phase,
                                           "text": f"Resumed after server restart ({resume_phase})"})
            # Normally done once on a fresh run; also redone if a restart cut it short (it is idempotent).
            if not any(e["type"] == "phase" and e["phase"] == "bootstrap" for e in self.store.events(task_id=task_id)):
                started = time.time()
                await self._bootstrap(ws)
                await self._record_phase(task_id, "bootstrap", None, started)
            if resume_phase in (None, "implementing"):
                await self._publish_task(task_id, status="implementing", phase="implementing")
                started = time.time()
                if resume_phase:
                    fresh = spec_prompt + RESTART_NOTE
                    stats = await self._continue_implementer(ws, task["session_id"], RESUME_PROMPT, fresh)
                elif follow_up:
                    prompt = FOLLOW_UP_PROMPT + follow_up
                    stats = await self._continue_implementer(ws, task["session_id"], prompt, spec_prompt)
                else:
                    stats = await self._implement(ws, spec_prompt, None)
                await self._record_phase(task_id, "implement", None, started, stats)
                resume_phase = None
            # Another fix + review round only follows open (blocking or should_fix) findings,
            # up to max_review_rounds reviews.
            for round_no in range(start_round, max_rounds):
                if resume_phase != "fixing":  # reviews are read-only, so a resumed one just reruns
                    await self._publish_task(task_id, status="reviewing", phase="reviewing", review_rounds=round_no + 1)
                    note = {"type": "text", "agent": "pipeline", "text": f"Review round {round_no + 1}"}
                    await self._emit(task_id, note)
                    started, stats = time.time(), {}
                    review = await review_workspace(ws, self.config, self.store, self.bus, stats=stats, tiered=True)
                    if self.shutting_down:  # an interrupted review is no verdict; rerun it on the next start
                        return
                    await self._emit(task_id, {"type": "review", "agent": "reviewer", "review": review})
                    await self._record_phase(task_id, "review", round_no + 1, started, stats)
                    if review.get("failed"):  # no verdict on the code, so nothing may be pushed on it
                        raise RuntimeError(f"the review did not finish: {review['summary']}")
                    if not has_open_findings(review):
                        break
                    if round_no == max_rounds - 1:
                        open_ = [f for f in review["findings"] if f["severity"] in ("blocking", "should_fix")]
                        await self._emit(task_id, {"type": "warning", "message": (
                            f"Review limit reached ({max_rounds} rounds) with {len(open_)} open finding(s) "
                            "still open: " + "; ".join(f"{f['file']}:{f['line']} {f['title']}" for f in open_)
                        )})
                        break
                await self._publish_task(task_id, status="fixing", phase="fixing")
                started = time.time()
                if resume_phase == "fixing":
                    findings = _format_findings(self.store.review(ws.key) or {})
                    fresh = f"{spec_prompt}\n\n{FIX_PROMPT}{findings}{RESTART_NOTE}"
                    stats = await self._continue_implementer(ws, task["session_id"], RESUME_PROMPT, fresh)
                else:
                    session_id = self.store.task(task_id)["session_id"]
                    stats = await self._implement(ws, FIX_PROMPT + _format_findings(review), session_id)
                await self._record_phase(task_id, "fix", round_no + 1, started, stats)
                resume_phase = None
            summary = self._timing_summary(task_id)
            timing = {"type": "timing", "agent": "pipeline", "text": f"Finished: {summary}", "summary": summary}
            await self._emit(task_id, timing)
            # Ready first, so a restart during the push does not rerun the review; the published
            # update then carries the PR link, for the notification.
            self.store.update_task(task_id, status="ready")
            if has_open_findings(review):
                # Unresolved findings: nothing leaves the machine until the user decides (Open PR).
                fields = {"finish_error": "the final review still has open findings, so no PR was opened; "
                                          "fix them, or use Open PR for a draft PR that lists them"}
                await self._emit(task_id, {"type": "warning", "message": fields["finish_error"]})
            elif self._awaiting_judgement(task):
                fields = {}
                text = "Done. Waiting for the other attempts; then the best one gets the PR"
                await self._emit(task_id, {"type": "text", "agent": "pipeline", "text": text})
            else:
                fields = await self._finish(task_id)
            ready = await self._publish_task(task_id, status="ready", timing=summary, follow_up=None, **fields)
            if not self._awaiting_judgement(ready):  # attempts are announced once judged
                await self.announce(ready, "ready")
        except asyncio.CancelledError:
            # Stop and discard are user actions; any other cancellation is the server shutting down,
            # which leaves the task active so the next start resumes it.
            if task_id in self.stopping:
                await self._publish_task(task_id, status="stopped")
        except Exception as exc:
            if self.shutting_down and task_id not in self.stopping:
                return  # the agent died with the server; leave the task to resume
            if isinstance(exc, UsageLimitReached):
                await self._emit(task_id, {"type": "limit", "message": str(exc)})
            else:
                await self._emit(task_id, {"type": "error", "message": f"{type(exc).__name__}: {exc}"})
            await self.announce(await self._publish_task(task_id, status="failed", error=str(exc)), "failed")
        finally:
            if has_slot:
                self.slots.release()
            self.running.pop(task_id, None)
            self.discarding.discard(task_id)
            self.stopping.discard(task_id)
            if task["group_id"] and not self.shutting_down:
                self._judge_later(task["group_id"])

    # best-of-N

    def _awaiting_judgement(self, task: dict[str, Any]) -> bool:
        return bool(task["group_id"]) and self.store.review(_group_key(task["group_id"])) is None

    def _judge_later(self, group_id: str) -> None:
        job = asyncio.create_task(self.judge_if_complete(group_id))
        self.judging.add(job)
        job.add_done_callback(self.judging.discard)

    async def judge_if_complete(self, group_id: str) -> None:
        """Once every attempt in the group has finished, pick the one to keep (once per group) and
        finish it: push and open its PR, if its review is clean."""
        async with self.group_locks[group_id]:
            attempts = self.store.group_tasks(group_id)
            if self.store.review(_group_key(group_id)) or any(
                t["status"] in ACTIVE or t["id"] in self.running for t in attempts
            ):
                return
            ready = [t for t in attempts if t["status"] == "ready"]
            if not ready:
                verdict = {"winner": None, "summary": "No attempt finished successfully.", "ranking": []}
            elif len(ready) == 1:
                verdict = {"winner": ready[0]["id"], "summary": "Only this attempt finished.", "ranking": []}
            else:
                verdict = await judge.judge_attempts(self.config, self.store, self.bus, group_id, ready)
            self.store.save_review(_group_key(group_id), verdict)
            winner = next((t for t in attempts if t["id"] == verdict["winner"]), None)
            for t in attempts:
                chosen = t["id"] == verdict["winner"]
                text = ("This attempt was chosen. " if chosen else
                        f"Attempt {winner['attempt']} was chosen. " if winner else "") + verdict["summary"]
                await self._emit(t["id"], {"type": "text", "agent": "judge", "text": text})
                await self._publish_task(t["id"], chosen=int(chosen))
            if winner and judge.clean_review(self.store, winner):
                await self.finish(winner["id"])
            if winner:
                await self.announce(self.store.task(winner["id"]), "ready", f"Chosen from {len(attempts)} attempts.")
