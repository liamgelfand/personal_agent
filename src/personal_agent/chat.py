"""Conversations: one orchestrator turn at a time per conversation, streamed to the UI and persisted."""

from __future__ import annotations

import asyncio
import json
import re
import uuid
from contextlib import aclosing
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from claude_agent_sdk import ClaudeAgentOptions, create_sdk_mcp_server, get_session_messages, tool

from . import attachments, gitops
from .agents import (
    CHAT_MODE_PROMPT,
    CONTEXT_SCRATCH,
    CONTEXT_WORKSPACE,
    NO_ATTRIBUTION,
    ORCHESTRATOR_PROMPT,
    chat_subagents,
)
from .bus import Bus
from .checkpoints import Checkpoint, CheckpointError, Checkpoints
from .config import SCRATCH_DIR, Access, Config, Repo
from .guards import ApprovalPolicy, guard_hook
from .runner import run_agent
from .store import Store
from .tasks import ACTIVE, TaskManager

BASE_TOOLS = [
    "Read", "Grep", "Glob", "Edit", "Write", "MultiEdit", "Bash", "WebSearch", "WebFetch", "TodoWrite", "Agent", "Task",
]
TASK_TOOLS = ["mcp__workspace__start_task", "mcp__workspace__list_tasks", "mcp__workspace__follow_up_task",
              "mcp__workspace__hold_merge"]
# Chat mode: read and discuss only. No file changes, no shell, no tasks.
CHAT_TOOLS = ["Read", "Grep", "Glob", "WebSearch", "WebFetch", "Agent", "Task"]
CHAT_BLOCKED = ["Edit", "Write", "MultiEdit", "NotebookEdit", "Bash", "PowerShell", "TodoWrite", *TASK_TOOLS]
RECAP_CHARS = 12_000
COMPACT_INPUT_CHARS = 100_000  # how much of a long chat the compaction summary is written from
COMPACT_SYSTEM = "You summarize conversations so the work can continue in a fresh session without them."
COMPACT_PROMPT = """\
Summarize this conversation between a user and a coding agent so the agent can carry on without it.
Keep: the goals, decisions made and why, projects and files involved, tasks started, what is done, what
is still open, and anything the user asked to keep in mind. Drop greetings, dead ends, and detail that
can be re-read from the code. Use short bullet points, at most about 400 words.

{transcript}"""
MENTION = re.compile(r"(?<![\w@])@([\w.\-/]+[\w])")
MENTION_FILE_LIMIT = 100_000
MENTION_TOTAL_LIMIT = 300_000
DEFAULT_TITLE = "New chat"
TITLE_PROMPT = "Write a 3-6 word title for this conversation. Reply with the title only, no quotes.\n\n{text}"
TITLE_PROJECTS = (
    "\n\nThe assistant worked in these projects: {projects}. Start the title with the project name "
    "(shortened if long, e.g. 'Geospatial') and a colon; for several projects, name the main one."
)
START_TASK_SCHEMA = {
    "type": "object",
    "properties": {
        "repo": {"type": "string"},
        "title": {"type": "string"},
        "spec": {"type": "string"},
        "attempts": {"type": "integer", "minimum": 1, "maximum": 3, "default": 1},
        "important": {"type": "boolean", "default": False},
        "base_branch": {"type": "string"},
        "hold_merge": {"type": "boolean", "default": False},
    },
    "required": ["repo", "title", "spec"],
}
HOLD_MERGE_SCHEMA = {
    "type": "object",
    "properties": {"task_id": {"type": "string"}, "hold": {"type": "boolean", "default": True}},
    "required": ["task_id"],
}
# Automatic task updates (see ChatManager.on_task_event): what happened, and what the agent should do.
TASK_EVENTS = {
    "ready": "finished and is ready", "failed": "failed", "merged": "was merged",
    "closed": "had its PR closed without merging", "ci_failed": "has failing CI checks on its PR",
    "merge_failed": "could not be merged automatically",
}
TASK_UPDATE_INSTRUCTIONS = """
Carry on with the plan without waiting for me:
- Don't merge PRs yourself. Only those listed above as merged automatically merge on their own; any other \
ready PR waits for me, so give me its link and say it needs my review and merge.
- Start the next tasks whose prerequisites are now merged. A new task branches from the latest base branch, so it \
has their code. Pass the same base_branch and hold_merge as before if I asked for them. \
Start tasks that don't depend on each other together.
- A failed task, failing CI or a merge conflict: fix it with follow_up_task (for a conflict, ask it to merge \
the base branch into its branch and resolve it), unless it needs my decision.
Reply in a few short lines: what merged or finished, what you are starting now, and what is still running. \
Once the whole plan is done and nothing is running, end with a short summary of everything that was done, \
with the PR links. Ask me only about what needs my decision."""
MAX_AUTO_TURNS = 20  # automatic updates in a row before the agent waits for the user
# What a turn's result event keeps: how it ended, its cost, and how full the context window got.
RESULT_FIELDS = (
    "type", "is_error", "num_turns", "cost_usd", "session_cost_usd", "errors", "context_tokens", "context_window",
    "tokens", "model", "duration_ms",
)
# Claude Code refuses a truncating resume whose discarded range holds more than the dropped turn.
FORK_REJECTED = "Resume rejected by --resume-drops-turn:"


@dataclass
class Rewind:
    """An edited message: its turn and everything after were removed; the new text runs next."""
    index: int                          # which user message (0-based) was edited
    fork: dict[str, str] | None = None  # resume options for the old session, or None to recap instead
    warnings: list[str] = field(default_factory=list)


@dataclass
class Queued:
    """A message sent while the chat was busy; it runs when the current turn ends."""
    prompt: str
    images: list[str] = field(default_factory=list)  # attachment ids
    files: list[dict[str, str]] = field(default_factory=list)  # PDFs and text files: [{id, name}]
    # Automatic task updates (task id, event, detail), sent by the app rather than typed. Updates that
    # arrive while the chat is busy share one message, written when it runs so it has the latest state.
    updates: list[tuple[str, str, str]] = field(default_factory=list)


def _fresh_context(events: list[dict[str, Any]], limit: int = RECAP_CHARS) -> str:
    """What a new agent session needs to know of the chat so far: the latest compaction summary and
    the messages since, or else a recap of the messages."""
    last = max((i for i, e in enumerate(events) if e["type"] == "compacted"), default=None)
    if last is None:
        return f"Earlier in this conversation:\n\n{_recap(events, limit)}"
    context = f"Summary of this conversation so far:\n\n{events[last]['text']}"
    if since := _recap(events[last + 1:], limit):
        context += f"\n\nMessages since:\n\n{since}"
    return context


def _recap(events: list[dict[str, Any]], limit: int = RECAP_CHARS) -> str:
    """Plain-text transcript used when a conversation starts a fresh agent session (e.g. after a repo change)."""
    lines = []
    for e in events:
        if e["type"] == "user":
            names = [f["name"] for f in e.get("files") or []]
            attached = f" [attached: {', '.join(names)}]" if names else ""
            lines.append(f"User: {e['text']}{attached}")
        elif e["type"] == "text" and e.get("agent") == "main":
            lines.append(f"Assistant: {e['text']}")
    return "\n\n".join(lines)[-limit:]


def _is_prompt(message: Any) -> bool:
    """Whether a transcript message starts a turn: a user message that isn't only tool results."""
    if message.type != "user":
        return False
    content = (message.message or {}).get("content")
    return not (isinstance(content, list) and content
                and all(isinstance(b, dict) and b.get("type") == "tool_result" for b in content))


def touched_projects(events: list[dict[str, Any]], repos: list[Repo]) -> list[str]:
    """Projects the agent's tool calls named (a path in them, or the project folder in a command),
    in order of first use. Only used to title the chat; it never limits what the chat can do."""
    found: list[str] = []
    for e in events:
        if e["type"] != "tool" or not e.get("summary"):
            continue
        text = e["summary"].replace("\\", "/").lower()
        for repo in repos:
            if repo.name in found:
                continue
            path = repo.path.as_posix().lower()
            name = re.escape(repo.name.lower())
            if path in text or re.search(rf"(^|[\s\"'=:/]){name}(/|$|[\s\"'])", text):
                found.append(repo.name)
    return found


def attach_mentions(prompt: str, root: Path | None) -> str:
    """Append the contents of @path mentions that resolve to files inside the repo."""
    if root is None:
        return prompt
    blocks, total, seen = [], 0, set()
    for rel in MENTION.findall(prompt):
        path = (root / rel).resolve()
        if rel in seen or (root not in path.parents) or not path.is_file():
            continue
        seen.add(rel)
        try:
            data = path.read_bytes()
        except OSError:
            continue  # locked or unreadable: the agent can still try the Read tool
        if b"\0" in data[:8000]:
            continue  # binary
        if len(data) > MENTION_FILE_LIMIT or total + len(data) > MENTION_TOTAL_LIMIT:
            blocks.append(f'<file path="{rel}" omitted="too large; read it with the Read tool if needed" />')
            continue
        total += len(data)
        blocks.append(f'<file path="{rel}">\n{data.decode("utf-8", errors="replace")}\n</file>')
    if not blocks:
        return prompt
    return prompt + "\n\nFiles the user mentioned:\n" + "\n".join(blocks)


class ChatManager:
    def __init__(self, config: Config, store: Store, bus: Bus, tasks: TaskManager, checkpoints: Checkpoints):
        self.config, self.store, self.bus, self.tasks = config, store, bus, tasks
        self.checkpoints = checkpoints
        self.running: dict[str, asyncio.Task] = {}
        self.queues: dict[str, list[Queued]] = {}  # messages waiting for the current turn to end
        SCRATCH_DIR.mkdir(parents=True, exist_ok=True)

    def busy(self) -> list[str]:
        return list(self.running)

    def start(
        self, conv_id: str, prompt: str, images: list[str] | None = None, files: list[dict[str, str]] | None = None,
        auto: bool = False,
    ) -> bool:
        if not prompt.strip() or conv_id in self.running or not self.store.conversation(conv_id):
            return False
        self.running[conv_id] = asyncio.create_task(
            self._turn(conv_id, prompt, images=images or [], files=files or [], auto=auto)
        )
        return True

    async def submit(
        self, conv_id: str, prompt: str, images: list[str] | None = None, files: list[dict[str, str]] | None = None,
    ) -> bool:
        """Run a message now, or, while the chat is busy, queue it to run when the turn ends."""
        if not prompt.strip() or not self.store.conversation(conv_id):
            return False
        if conv_id not in self.running:
            return self.start(conv_id, prompt, images, files)
        self.queues.setdefault(conv_id, []).append(Queued(prompt, images or [], files or []))
        await self.publish_queue(conv_id)
        return True

    async def publish_queue(self, conv_id: str) -> None:
        queue = [
            {"prompt": q.prompt or f"Automatic update ({len(q.updates)})",
             "images": len(q.images), "files": len(q.files)}
            for q in self.queues.get(conv_id, [])
        ]
        await self.bus.publish({"type": "chat_queue", "conversation_id": conv_id, "queue": queue})

    async def unqueue(self, conv_id: str, index: int) -> None:
        queue = self.queues.get(conv_id, [])
        if 0 <= index < len(queue):
            queue.pop(index)
            await self.publish_queue(conv_id)

    async def cancel(self, conv_id: str) -> None:
        """The Stop button: stop the running turn and drop the messages queued behind it."""
        if self.queues.pop(conv_id, None):
            await self.publish_queue(conv_id)
        self.stop(conv_id)

    def _start_next(self, conv_id: str) -> None:
        if (queue := self.queues.get(conv_id)) and conv_id not in self.running:
            queued = queue.pop(0)
            if not queue:
                del self.queues[conv_id]
            asyncio.create_task(self.publish_queue(conv_id))
            if queued.updates:
                self.start(conv_id, self._task_updates(conv_id, queued.updates), auto=True)
            else:
                self.start(conv_id, queued.prompt, queued.images, queued.files)

    async def on_task_event(self, task: dict[str, Any], event: str, detail: str = "") -> None:
        """A TaskManager watcher. A task this chat started finished or its PR changed: hand that to the
        agent as a message, so it carries the plan on (start the next tasks, fix failures) without waiting
        for the user. A ready task the app will merge itself only gets a line in the chat, not a turn."""
        conv_id = task.get("conversation_id")
        if not self.config.auto_follow_tasks or not conv_id or not self.store.conversation(conv_id):
            return
        if event == "ready" and self.tasks.auto_merges(task):
            text = f"Task \"{task['title']}\" is ready. Its PR merges automatically once CI passes."
            await self._emit(conv_id, {"type": "text", "agent": "pipeline", "text": text})
            return
        users = [e for e in self.store.events(conversation_id=conv_id) if e["type"] == "user"]
        streak = len(users) - next((i + 1 for i in range(len(users) - 1, -1, -1) if not users[i].get("auto")), 0)
        if streak >= MAX_AUTO_TURNS:
            await self._emit(conv_id, {"type": "warning", "message": (
                f"Task \"{task['title']}\" {TASK_EVENTS[event]}, but the agent has acted on its own "
                f"{MAX_AUTO_TURNS} times in a row, so it waits for you before going on.")})
            return
        update = (task["id"], event, detail)
        if conv_id not in self.running:
            self.start(conv_id, self._task_updates(conv_id, [update]), auto=True)
            return
        queue = self.queues.setdefault(conv_id, [])
        if queue and queue[-1].updates:
            queue[-1].updates.append(update)
        else:
            queue.append(Queued("", updates=[update]))
        await self.publish_queue(conv_id)

    def _task_updates(self, conv_id: str, updates: list[tuple[str, str, str]]) -> str:
        """The automatic message: what happened to which tasks, what else this chat has in flight, and
        what the agent should do next."""
        lines = ["[Automatic update]"]
        for task_id, event, detail in updates:
            task = self.store.task(task_id)
            lines.append(f"- Task {task_id} \"{task['title']}\" ({task['repo']}) {TASK_EVENTS[event]}.")
            if task.get("pr_url"):
                into = f" (into {task['base_branch']})" if task["base_branch"] else ""
                lines.append(f"  PR: {task['pr_url']}{into}")
            if review := self.store.review(f"{task['repo']}@{task_id}"):
                open_findings = sum(f["severity"] != "nit" for f in review.get("findings", []))
                lines.append(f"  Final review: {review.get('summary', '')} ({open_findings} open findings)")
            for label, key in (("Error", "error"), ("Note", "finish_error")):
                if task.get(key):
                    lines.append(f"  {label}: {task[key]}")
            if detail:
                lines.append(f"  {detail}")
        mine = [t for t in self.store.tasks() if t["conversation_id"] == conv_id]
        running = [f'{t["id"]} "{t["title"]}" ({t["status"]})' for t in mine if t["status"] in ACTIVE]
        waiting = [f'{t["id"]} "{t["title"]}"' for t in mine if self.tasks.auto_merges(t)]
        lines.append("Still running from this chat: " + ("; ".join(running) or "none"))
        if waiting:
            lines.append("Waiting for CI, then merged automatically: " + "; ".join(waiting))
        lines.append(TASK_UPDATE_INSTRUCTIONS)
        return "\n".join(lines)

    def compact(self, conv_id: str) -> None:
        """Replace the chat's agent session with a summary of it, to free up the context window.

        The next message starts a new session that gets the summary (and any messages after it)
        instead of the whole history. The transcript in the IDE stays as it was.
        """
        if conv_id in self.running:
            raise ValueError("wait for the current turn to finish before compacting")
        if not self.store.conversation(conv_id):
            raise IndexError("no such conversation")
        events = self.store.events(conversation_id=conv_id)
        if not any(e["type"] in ("user", "text") for e in events):
            raise ValueError("there is nothing to compact yet")
        self.running[conv_id] = asyncio.create_task(self._compact(conv_id, events))

    async def _summarize(self, conv_id: str, events: list[dict[str, Any]], auto: bool = False) -> bool:
        """Write a summary of the chat and drop its session: the next turn starts a new session from it."""
        options = ClaudeAgentOptions(
            model=self.config.models.orchestrator, system_prompt=COMPACT_SYSTEM,
            tools=[], max_turns=1, setting_sources=[],
        )
        prompt = COMPACT_PROMPT.format(transcript=_fresh_context(events, COMPACT_INPUT_CHARS))
        summary = None
        async for event in run_agent(options, prompt, self.store, self.bus, "compact", conv_id):
            if event["type"] == "result" and not event["is_error"]:
                summary = (event["result"] or "").strip() or None
        if not summary:
            await self._emit(conv_id, {"type": "error", "message": "Could not summarize the conversation."})
            return False
        self.store.update_conversation(conv_id, session_id=None)
        await self._emit(conv_id, {"type": "compacted", "text": summary, "auto": auto})
        return True

    def _needs_compaction(self, conv: dict[str, Any], events: list[dict[str, Any]]) -> bool:
        """Whether the chat's context has grown past compact_chats_above since it last started fresh.

        Every model call of a turn reads the whole context again, so a long chat makes every later
        turn cost more; past the threshold, a summary is cheaper than carrying the history.
        """
        limit = self.config.compact_chats_above
        if not limit or not conv["session_id"]:
            return False
        for e in reversed(events):
            if e["type"] == "compacted":
                return False
            if e["type"] == "result" and e.get("context_tokens"):
                return e["context_tokens"] > limit
        return False

    async def _compact(self, conv_id: str, events: list[dict[str, Any]]) -> None:
        try:
            await self.bus.publish({"type": "chat_status", "conversation_id": conv_id, "busy": True})
            await self._summarize(conv_id, events)
        except asyncio.CancelledError:
            await self._emit(conv_id, {"type": "stopped"})
        except Exception as exc:
            await self._emit(conv_id, {"type": "error", "message": f"{type(exc).__name__}: {exc}"})
        finally:
            self.running.pop(conv_id, None)
            await self.bus.publish({"type": "chat_status", "conversation_id": conv_id, "busy": False})
        self._start_next(conv_id)

    def stop(self, conv_id: str) -> bool:
        if job := self.running.get(conv_id):
            job.cancel()
            return True
        return False

    async def stop_and_wait(self, conv_id: str) -> None:
        """Stop a running turn and wait until it has finished writing its last events and checkpoint."""
        self.queues.pop(conv_id, None)
        if job := self.running.get(conv_id):
            job.cancel()
            await asyncio.wait({job})

    def checkpoint_roots(self) -> list[Path]:
        """Where undoing a turn may write: the workspace, every delegated repo, and the scratch folder."""
        workspace = [self.config.workspace] if self.config.workspace else []
        return workspace + [r.path for r in self.config.repos] + [SCRATCH_DIR.resolve()]

    def edit(self, conv_id: str, index: int, text: str) -> None:
        """Rewind to just before the index-th user message, then send text in its place.

        Removes that message and everything after it, undoes the file changes of the removed turns,
        and resumes the Claude session from before the message (forking it), or recaps if it can't.
        Synchronous up to starting the new turn, so no other turn can start in between.
        """
        if not text.strip() or conv_id in self.running:
            raise ValueError("conversation is busy or the message is empty")
        conv = self.store.conversation(conv_id)
        if not conv:
            raise IndexError("no such conversation")
        rows = self.store.event_rows(conv_id)
        users = [(row_id, e) for row_id, e in rows if e["type"] == "user"]
        if not 0 <= index < len(users):
            raise IndexError("no such message")
        row_id, edited = users[index]
        # Everything that can fail comes before the first file is touched, so a refused edit
        # leaves files, checkpoints and history as they were.
        fork = self._fork_point(edited, self._cwd())
        dropped = [e for i, e in rows if i >= row_id]
        warnings = self._undo([e["id"] for e in dropped if e["type"] == "checkpoint"])
        self.store.delete_events_from(conv_id, row_id)
        # The old session still holds the discarded turns: never resume it plainly again.
        self.store.update_conversation(conv_id, session_id=None)
        self.running[conv_id] = asyncio.create_task(self._turn(conv_id, text, Rewind(index, fork, warnings)))

    def _undo(self, checkpoint_ids: list[str]) -> list[str]:
        """Restore the files of discarded turns (checkpoint_ids is oldest first).

        Newest first, so a file several turns edited ends at its original from the oldest of them.
        """
        warnings = []
        restored = self.checkpoints.restored_ids(checkpoint_ids)
        for checkpoint_id in reversed(checkpoint_ids):
            if checkpoint_id in restored:
                continue  # already undone by hand
            try:
                self.checkpoints.restore(checkpoint_id, self.checkpoint_roots())
            except (CheckpointError, OSError) as exc:
                warnings.append(f"Could not undo all file changes of the discarded turns: {exc}")
        return warnings

    def _fork_point(self, edited: dict[str, Any], cwd: Path) -> dict[str, str] | None:
        """Resume options that branch the edited message's session from just before that message.

        Read from the transcript rather than from what we saw live: it also holds what a stopped turn
        wrote after we stopped listening, turns an earlier edit discarded from our history, and the
        UUIDs a forked session gave its copied history.
        """
        session_id, prompt_uuid = edited.get("session_id"), edited.get("prompt_uuid")
        if not session_id or not prompt_uuid:
            return None  # the message never reached a session, or predates rewind support
        try:
            messages = get_session_messages(session_id, directory=str(cwd))
        except Exception:
            messages = []
        uuids = [m.uuid for m in messages]
        if prompt_uuid not in uuids:
            return None  # transcript gone, or from before chats moved to the workspace folder
        i = uuids.index(prompt_uuid)
        if i == 0:
            return None  # the message started its session: nothing earlier to keep
        fork = {"resume": session_id, "resume_session_at": uuids[i - 1]}
        # The CLI's guard only accepts a discarded range of one turn. When the session holds later
        # turns (ours, or ones an earlier edit already dropped), they go too, so truncate unguarded.
        if not any(_is_prompt(m) for m in messages[i + 1:]):
            fork["resume_drops_turn"] = prompt_uuid
        return fork

    async def _emit(self, conv_id: str, event: dict[str, Any], persist: bool = True) -> int | None:
        event_id = self.store.add_event(event, conversation_id=conv_id) if persist else None
        await self.bus.publish({**event, "conversation_id": conv_id})
        return event_id

    def _workspace_server(self, conv_id: str):
        @tool(
            "start_task",
            "Start an implementation task in one project: the implementer agent works in an isolated git "
            "worktree, then the reviewer checks it and the implementer fixes blocking findings. Returns "
            "immediately; the task runs in the background and the user reviews the diff in the IDE. "
            "`repo` is the project's name (its folder name). `attempts` (1-3, default 1) runs that many "
            "independent attempts; a judge then keeps the best one. `important: true` runs the implementer on the "
            "strongest model, which uses several times more of the plan: only for work that is hard or high-stakes "
            "(security, data migrations, tricky concurrency, core architecture) or that the user calls important. "
            "`base_branch` is the branch the task starts from and its PR targets: pass it whenever the user names "
            "one, and leave it out otherwise (the project's own base branch is used). `hold_merge: true` keeps the "
            "PR from ever being merged automatically: pass it whenever the user says not to (auto-)merge.",
            START_TASK_SCHEMA,
        )
        async def start_task(args: dict[str, Any]) -> dict[str, Any]:
            try:
                self.config.repo(args["repo"])
            except KeyError:
                names = ", ".join(r.name for r in self.config.repos)
                return {"content": [{"type": "text", "text": f"Unknown repo '{args['repo']}'. Projects: {names}"}],
                        "is_error": True}
            try:
                tasks = await self.tasks.create_attempts(
                    args["repo"], args["title"], args["spec"], conv_id, int(args.get("attempts") or 1),
                    important=bool(args.get("important")), base_branch=args.get("base_branch") or None,
                    hold_merge=bool(args.get("hold_merge")),
                )
            except gitops.GitError as exc:  # e.g. the base branch doesn't exist
                return {"content": [{"type": "text", "text": f"Could not start the task: {exc}"}], "is_error": True}
            for task in tasks:
                await self._emit(conv_id, {"type": "task_link", "task_id": task["id"], "title": task["title"]})
            started = ", ".join(f"{t['id']} on branch {t['branch']}" for t in tasks)
            if base := tasks[0].get("base_branch"):
                started += f", from {base} (the PR targets it too)"
            if tasks[0].get("hold_merge"):
                started += "; its PR will not be merged automatically"
            return {"content": [{"type": "text", "text": f"Started {started}. {self.tasks.hold_note()}".rstrip()}]}

        @tool("list_tasks", "List agent tasks with their status. `repo` limits it to one project; empty lists all.",
              {"repo": str})
        async def list_tasks(args: dict[str, Any]) -> dict[str, Any]:
            hold = self.tasks.hold_note()
            rows = [f"{t['id']} [{t['status']}] {t['repo']}: {t['title']} ({t['branch']}"
                    + (f" from {t['base_branch']}" if t["base_branch"] else "") + ")"
                    + (" [merge on hold]" if t["hold_merge"] else "")
                    + (f" - {hold}" if hold and t["status"] == "queued" else "")
                    for t in self.store.tasks(args.get("repo") or None)]
            return {"content": [{"type": "text", "text": "\n".join(rows) or "No tasks."}]}

        @tool(
            "follow_up_task",
            "Ask a finished task (ready, failed or stopped) for more changes: the implementer continues in "
            "the task's worktree, then the reviewer checks it again and its PR is updated. Returns immediately.",
            {"task_id": str, "message": str},
        )
        async def follow_up_task(args: dict[str, Any]) -> dict[str, Any]:
            try:
                task = await self.tasks.follow_up(args["task_id"], args["message"])
            except KeyError:
                return {"content": [{"type": "text", "text": f"No task {args['task_id']}."}], "is_error": True}
            except RuntimeError as exc:
                return {"content": [{"type": "text", "text": str(exc)}], "is_error": True}
            await self._emit(conv_id, {"type": "task_link", "task_id": task["id"], "title": task["title"]})
            text = f"Task {task['id']} has the follow-up. {self.tasks.hold_note()}".rstrip()
            return {"content": [{"type": "text", "text": text}]}

        @tool(
            "hold_merge",
            "Keep a task that was already started from having its PR merged automatically: for when the user says not "
            "to (auto-)merge it. `hold: false` lifts that again, only when the user asks; the project's setting then "
            "decides.",
            HOLD_MERGE_SCHEMA,
        )
        async def hold_merge(args: dict[str, Any]) -> dict[str, Any]:
            hold = bool(args.get("hold", True))
            try:
                task = await self.tasks.set_hold_merge(args["task_id"], hold)
            except KeyError:
                return {"content": [{"type": "text", "text": f"No task {args['task_id']}."}], "is_error": True}
            except RuntimeError as exc:
                return {"content": [{"type": "text", "text": str(exc)}], "is_error": True}
            text = (f"The PR of task {task['id']} will not be merged automatically." if hold
                    else f"The hold on task {task['id']} is lifted; the project's auto-merge setting applies.")
            return {"content": [{"type": "text", "text": text}]}

        return create_sdk_mcp_server("workspace", tools=[start_task, list_tasks, follow_up_task, hold_merge])

    def _cwd(self) -> Path:
        """Every conversation runs in the workspace folder (or the scratch folder without one)."""
        return self.config.workspace or SCRATCH_DIR

    def _options(
        self, conv: dict[str, Any], checkpoint: Checkpoint | None = None, fork: dict[str, str] | None = None
    ) -> ClaudeAgentOptions:
        conv_id = conv["id"]
        cwd = self._cwd()
        names = ", ".join(r.name for r in self.config.repos) or "none"
        if self.config.workspace:
            context = CONTEXT_WORKSPACE.format(root=cwd, repos=names)
            roots = [Repo(name="workspace", path=cwd, access=Access.WRITE), *self.config.repos]
        else:
            context = CONTEXT_SCRATCH.format(repos=names)
            roots = [*self.config.repos, Repo(name="scratch", path=SCRATCH_DIR, access=Access.WRITE)]

        approve = self.bus.approver({"conversation_id": conv_id})
        policy = ApprovalPolicy(self.config.auto_approve, self.store.approval_rules, self.config.unrestricted)

        common = dict(
            cwd=cwd,
            add_dirs=[r.path for r in self.config.repos if r.path != cwd and cwd not in r.path.parents],
            setting_sources=self.config.agents.setting_sources,
            settings=NO_ATTRIBUTION,
            model=conv.get("model") or self.config.models.orchestrator,
            max_turns=self.config.max_turns,
            include_partial_messages=True,
            resume=conv["session_id"],
        )
        if fork:
            common |= dict(fork, fork_session=True)
        if conv["mode"] == "chat":
            # Belt and braces: the tool list excludes writers, and the guard sees every root as read-only.
            read_only_roots = [Repo(name=r.name, path=r.path, access=Access.READ) for r in roots]
            return ClaudeAgentOptions(
                **common,
                system_prompt={"type": "preset", "preset": "claude_code",
                               "append": f"{CHAT_MODE_PROMPT}\n{context}"},
                agents={"researcher": chat_subagents(self.config.models)["researcher"]},
                tools=CHAT_TOOLS,
                allowed_tools=CHAT_TOOLS,
                disallowed_tools=CHAT_BLOCKED,
                hooks={"PreToolUse": [guard_hook(read_only_roots, cwd, approve, policy)]},
            )

        can_start_tasks = bool(self.config.repos)
        # The user's MCP servers from config.yaml; every call to one asks first (see guards.check_tool_use).
        extra_servers = self.config.agents.mcp_servers
        own_servers = {"workspace": self._workspace_server(conv_id)} if can_start_tasks else {}
        hooks = {"PreToolUse": [guard_hook(roots, cwd, approve, policy)]}
        if checkpoint:
            for event, matchers in checkpoint.hooks().items():
                hooks.setdefault(event, []).extend(matchers)
        return ClaudeAgentOptions(
            **common,
            system_prompt={"type": "preset", "preset": "claude_code", "append": f"{ORCHESTRATOR_PROMPT}\n{context}"},
            agents=chat_subagents(self.config.models),
            allowed_tools=BASE_TOOLS + (TASK_TOOLS if can_start_tasks else []) + [f"mcp__{n}" for n in extra_servers],
            disallowed_tools=["PowerShell"],
            mcp_servers={**extra_servers, **own_servers},
            hooks=hooks,
        )

    async def _turn(
        self, conv_id: str, prompt: str, rewind: Rewind | None = None, images: list[str] | None = None,
        files: list[dict[str, str]] | None = None, auto: bool = False,
    ) -> None:
        # Everything runs inside the try, so a failure or Stop at any point still clears "busy".
        history: list[dict[str, Any]] = []
        checkpoint: Checkpoint | None = None
        # The user event also records where the prompt sits in a Claude session, so it can be edited
        # later: the session it went to and its transcript UUID. A fork's new session ID arrives later.
        user: dict[str, Any] = {}
        user_id: int | None = None
        try:
            conv = self.store.conversation(conv_id)
            history = self.store.events(conversation_id=conv_id)
            fork = rewind.fork if rewind else None
            if not rewind and self._needs_compaction(conv, history):
                await self.bus.publish({"type": "chat_status", "conversation_id": conv_id, "busy": True})
                if await self._summarize(conv_id, history, auto=True):
                    conv = self.store.conversation(conv_id)
                    history = self.store.events(conversation_id=conv_id)
            if rewind:
                await self.bus.publish(
                    {"type": "conversation_rewound", "conversation_id": conv_id, "index": rewind.index}
                )
            user = {"type": "user", "text": prompt, "session_id": conv["session_id"], "prompt_uuid": str(uuid.uuid4())}
            if images:
                user["images"] = images
            if files:
                user["files"] = files
            if auto:
                user["auto"] = True
            user_id = await self._emit(conv_id, user)
            for warning in rewind.warnings if rewind else []:
                await self._emit(conv_id, {"type": "warning", "message": warning})
            await self.bus.publish({"type": "chat_status", "conversation_id": conv_id, "busy": True})
            if conv["title"] == DEFAULT_TITLE:
                first_line = prompt.strip().splitlines()[0][:60]
                conv = self.store.update_conversation(conv_id, title=first_line or DEFAULT_TITLE)
                await self.bus.publish({"type": "conversation_updated", "conversation": conv})

            # Mentions are workspace-relative (@project/path); without a workspace they can't resolve.
            mentioned = attach_mentions(prompt, self.config.workspace)
            # Agent mode records the original of every file it edits, so the turn can be undone.
            checkpoint = Checkpoint(self._cwd()) if conv["mode"] == "agent" else None
            while True:
                agent_prompt = mentioned
                if not fork and not conv["session_id"] and history:
                    agent_prompt = f"{_fresh_context(history)}\n\n---\n\nNew message:\n{agent_prompt}"
                blocks = [attachments.content_block(f["id"], f["name"]) for f in files or []]
                blocks += [attachments.content_block(i) for i in images or []]
                options = self._options(conv, checkpoint, fork)
                if not await self._run(conv_id, options, agent_prompt, user, fork, blocks):
                    break
                # The CLI refused the fork before running anything. That is deterministic, so instead of
                # retrying, start a fresh session with a recap of the kept messages.
                fork = None
                user["session_id"] = None
                await self._emit(conv_id, {
                    "type": "warning",
                    "message": "Could not rewind the agent session, so this continues in a new one "
                               "with a recap of the earlier messages.",
                })
        except asyncio.CancelledError:
            await self._emit(conv_id, {"type": "stopped"})
        except Exception as exc:  # surface CLI/auth failures in the UI instead of a dead turn
            await self._emit(conv_id, {"type": "error", "message": f"{type(exc).__name__}: {exc}"})
        finally:
            if user_id is not None:
                self.store.update_event(user_id, user)
            if checkpoint and (saved := self.checkpoints.save(checkpoint, conv_id)):
                await self._emit(conv_id, {"type": "checkpoint", **saved})
            self.running.pop(conv_id, None)
            await self.bus.publish({"type": "chat_status", "conversation_id": conv_id, "busy": False})
        self._retitle(conv_id, first_turn=not history)
        self._start_next(conv_id)

    def _retitle(self, conv_id: str, first_turn: bool) -> None:
        """Title the chat after its first turn, and again whenever it starts working in another
        project, so the title names the projects it touched. A title the user set is never replaced."""
        conv = self.store.conversation(conv_id)
        if not conv:
            return
        events = self.store.events(conversation_id=conv_id)
        projects = touched_projects(events, self.config.repos)
        task_repos = [t["repo"] for t in reversed(self.store.tasks()) if t["conversation_id"] == conv_id]
        projects += [r for r in dict.fromkeys(task_repos) if r not in projects]
        known = json.loads(conv.get("projects") or "[]")
        if projects != known:
            self.store.update_conversation(conv_id, projects=json.dumps(projects))
        if conv["title_locked"] or not (first_turn or set(projects) - set(known)):
            return
        first = next((e["text"] for e in events if e["type"] == "user"), "")
        asyncio.create_task(self._generate_title(conv_id, first, projects))

    async def _run(
        self, conv_id: str, options: ClaudeAgentOptions, prompt: str, user: dict[str, Any],
        fork: dict[str, str] | None, images: list[dict[str, Any]],
    ) -> bool:
        """Run a turn's agent query. Returns True if the CLI refused the fork (then nothing ran)."""
        events = run_agent(options, prompt, self.store, self.bus, "chat", conv_id, user["prompt_uuid"], images)
        try:
            async with aclosing(events):
                async for event in events:
                    if event["type"] == "delta":
                        await self._emit(conv_id, event, persist=False)
                    elif event["type"] == "session":
                        # Saved right away, so a turn stopped before its result still continues its session.
                        user["session_id"] = event["session_id"]
                        self.store.update_conversation(conv_id, session_id=event["session_id"])
                    elif event["type"] in ("text", "tool"):
                        await self._emit(conv_id, event)
                    elif event["type"] == "result":
                        if fork and event["is_error"] and FORK_REJECTED in f"{event['errors']} {event.get('result')}":
                            return True
                        user["session_id"] = event["session_id"]
                        self.store.update_conversation(conv_id, session_id=event["session_id"])
                        await self._emit(conv_id, {k: event.get(k) for k in RESULT_FIELDS})
        except Exception as exc:
            if fork and FORK_REJECTED in str(exc):
                return True
            raise
        return False

    async def _generate_title(self, conv_id: str, prompt: str, projects: list[str] | None = None) -> None:
        options = ClaudeAgentOptions(
            model="haiku", system_prompt="You write concise conversation titles.",
            tools=[], max_turns=1, setting_sources=[],
        )
        text = TITLE_PROMPT.format(text=prompt[:2000])
        if projects:
            text += TITLE_PROJECTS.format(projects=", ".join(projects))
        try:
            async for event in run_agent(options, text, self.store, self.bus, "title", conv_id):
                if event["type"] == "result" and event["result"] and not event["is_error"]:
                    title = event["result"].strip().splitlines()[0].strip("\"'*#_` ")[:80]
                    if (self.store.conversation(conv_id) or {}).get("title_locked"):
                        return  # renamed by the user while the title was being written
                    conv = self.store.update_conversation(conv_id, title=title)
                    await self.bus.publish({"type": "conversation_updated", "conversation": conv})
        except Exception:
            pass  # the first-line title already set is a fine fallback
