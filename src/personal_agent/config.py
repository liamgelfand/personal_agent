"""Loads config.yaml: the repos the agent may touch and per-role model choices."""

from __future__ import annotations

import os
from enum import StrEnum
from pathlib import Path
from typing import Any, Literal

import yaml
from pydantic import BaseModel, Field, PrivateAttr, field_validator, model_validator

from .cron import Cron

PROJECT_ROOT = Path(__file__).resolve().parents[2]
# PERSONAL_AGENT_CONFIG points at another config file (the tests use it when config.yaml is absent).
CONFIG_PATH = Path(os.environ.get("PERSONAL_AGENT_CONFIG") or PROJECT_ROOT / "config.yaml")
# PERSONAL_AGENT_DATA moves all local state (database, worktrees, logs...): an installed copy of the app
# keeps using the data it had, and a check server gets an empty folder of its own.
DATA_DIR = Path(os.environ.get("PERSONAL_AGENT_DATA") or PROJECT_ROOT / "data").resolve()
SCRATCH_DIR = DATA_DIR / "scratch"  # working directory for conversations with no repo
WORKTREES_DIR = DATA_DIR / "worktrees"  # one git worktree per agent task
DISCARDED_DIR = DATA_DIR / "discarded"  # patches of unmerged work from discarded tasks
LOGS_DIR = DATA_DIR / "logs"


class Access(StrEnum):
    # Internal: Chat mode views every root as READ. Configured repos are always WRITE.
    READ = "read"  # agents may read and run commands, never edit files
    WRITE = "write"  # agents may edit files in the repo


class Repo(BaseModel):
    name: str
    path: Path
    access: Access = Access.WRITE
    github: str | None = None  # "owner/repo", used by the GitHub integration later
    # Shell commands run in each new task worktree (after node_modules is linked); failures are logged, not fatal.
    setup: list[str] = Field(default_factory=list)
    # Commands that run the tests / type checker, told to the implementer and reviewer. Empty: detected.
    verify: list[str] = Field(default_factory=list)
    # The branch tasks start from and open their PRs into. Unset: origin's default branch.
    base_branch: str | None = None
    # Whether the app merges this repo's clean task PRs itself. Unset: auto_merge_tasks.
    auto_merge: bool | None = None

    @field_validator("path")
    @classmethod
    def _resolve(cls, value: Path) -> Path:
        path = value.expanduser().resolve()
        if not path.is_dir():
            raise ValueError(f"repo path does not exist: {path}")
        return path


class Models(BaseModel):
    # Aliases resolve to the newest model your plan can use; full IDs also work.
    orchestrator: str = "sonnet"
    implementer: str = "opus"
    reviewer: str = "opus"
    researcher: str = "sonnet"
    # The implementer of a task started as important (start_task's `important`); others use `implementer`.
    important: str = "opus"
    # The reviewer of a small task diff (see light_review_max_lines).
    light_reviewer: str = "haiku"


class Remote(BaseModel):
    # Off: the server only listens on 127.0.0.1. On: it listens on `host` and every client must
    # log in with the token in data/remote_token. Use a private network such as Tailscale.
    enabled: bool = False
    host: str = "0.0.0.0"


class Notifications(BaseModel):
    # Optional push notifications to your phone through ntfy (https://ntfy.sh). Only short status
    # messages are sent (e.g. "Approval needed"), never code. Pick a long, unguessable topic name.
    ntfy_topic: str | None = None
    ntfy_server: str = "https://ntfy.sh"


class TerminalSettings(BaseModel):
    # The integrated terminal's shell: a program (path or name on PATH), or a list of program and
    # arguments. Unset: PowerShell on Windows (pwsh if installed), else $SHELL or /bin/bash.
    shell: str | list[str] | None = None
    # Terminals are refused to devices other than this computer. True lets devices signed in through
    # remote access open them too: anyone with the access token then gets a shell on this computer.
    allow_remote: bool = False


class AgentSettings(BaseModel):
    # Also load your user-level Claude Code settings (~/.claude: CLAUDE.md, skills, settings.json) into
    # every agent, not just each project's. Off by default: your personal hooks and permission rules
    # would then apply to the agents too.
    user_settings: bool = False
    # MCP servers chats in Agent mode can use, in Claude Code's mcpServers format, e.g.
    # {"github": {"type": "http", "url": "https://api.githubcopilot.com/mcp/"}} or
    # {"db": {"command": "uvx", "args": ["some-mcp-server"]}}. Each server's tools ask for approval
    # (Always allow works per server). Chat mode and task agents don't get them.
    mcp_servers: dict[str, dict[str, Any]] = Field(default_factory=dict)

    @field_validator("mcp_servers")
    @classmethod
    def _reserved(cls, value: dict[str, dict[str, Any]]) -> dict[str, dict[str, Any]]:
        if "workspace" in value:
            raise ValueError("the MCP server name 'workspace' is taken by the app's own tools")
        return value

    @property
    def setting_sources(self) -> list[str]:
        return ["user", "project"] if self.user_settings else ["project"]


class Schedule(BaseModel):
    """A task started on a schedule, e.g. a weekly dependency update."""

    name: str
    cron: str  # minute hour day-of-month month day-of-week, local time (see cron.py)
    repo: str
    spec: str  # what the task should do, as you would ask for it in a chat
    title: str | None = None  # defaults to the name
    attempts: int = Field(1, ge=1, le=3)

    @field_validator("cron")
    @classmethod
    def _valid_cron(cls, value: str) -> str:
        Cron.parse(value)
        return value


def is_project_dir(path: Path) -> bool:
    """A workspace child that counts as a project: a non-hidden folder."""
    return path.is_dir() and not path.name.startswith(".")


class Config(BaseModel):
    # A folder holding your projects. Every non-hidden folder directly inside it becomes a repo
    # (named after the folder), and chats run there with access to all of them.
    workspace: Path | None = None
    # Extra repos, or settings (github, setup, verify) for ones the workspace already includes.
    repos: list[Repo] = Field(default_factory=list)
    models: Models = Field(default_factory=Models)
    max_turns: int = 60
    # Review rounds per task. Another fix/review round only runs while blocking or should_fix findings remain.
    max_review_rounds: int = Field(2, ge=1)
    # Task pipelines working at once; more wait as "queued" (each runs Claude sessions on your plan).
    # 0: no limit.
    max_parallel_tasks: int = Field(2, ge=0)
    # New tasks wait in the queue while the plan's 5-hour limit is at least this full (0-1), and
    # start once it resets; tasks already running carry on. 1 turns it off.
    pause_tasks_at: float = Field(0.85, gt=0, le=1)
    # Compact a chat before its next turn once its context is past this many tokens: every model
    # call of a turn reads the whole context again, so long chats cost more on every turn. 0: never.
    compact_chats_above: int = Field(100_000, ge=0)
    # A task diff of at most this many changed lines (in at most 3 files) is reviewed by
    # models.light_reviewer, and one that only changes docs (.md, .txt, ...) is not reviewed. 0: off.
    light_review_max_lines: int = Field(40, ge=0)
    # Task agents' Bash output is cut (in the middle) past this many characters: every later turn of the
    # task re-reads it. Claude Code's own default is 30000.
    bash_output_limit: int = Field(15_000, ge=1_000)
    # How often to check task PRs on GitHub (merged? CI? reviews?). 0 turns it off.
    pr_sync_minutes: float = Field(5, ge=0)
    # Update this checkout to the newest main by itself (when it is on main, clean, and idle). See updater.py.
    auto_update: bool = True
    update_check_minutes: float = Field(5, gt=0)
    port: int = 8765
    # Stop the background server after this many minutes with no app window open and no agent work
    # running; opening the app starts it again. 0 keeps it running. Ignored while remote access is on.
    idle_shutdown_minutes: float = Field(5, ge=0)
    # While agents are working, keep Windows from going to sleep on its own (closing the lid still sleeps).
    keep_awake: bool = True
    remote: Remote = Field(default_factory=Remote)
    notifications: Notifications = Field(default_factory=Notifications)
    terminal: TerminalSettings = Field(default_factory=TerminalSettings)
    agents: AgentSettings = Field(default_factory=AgentSettings)
    schedules: list[Schedule] = Field(default_factory=list)
    # true: everything that would ask for approval runs without prompting (commits, pushes, PRs, installs,
    # edits to this app's code). Some things always ask: merging a PR, editing config.yaml/.env/guards.py,
    # and discarding uncommitted work outside a task worktree. Hard blocks (force push, push to main,
    # reset --hard) still apply. Short of this, "Always allow" on an approval skips asking for one kind.
    # The chat that started a task gets an automatic message when the task finishes, fails, or its PR is
    # merged, closed or fails CI, so the agent carries on with the plan by itself.
    auto_follow_tasks: bool = True
    # Off unless you opt in, best per repo (auto_merge). With auto_follow_tasks: a task started from a chat has
    # its PR merged by the app (a merge commit) once its final review is clean and CI passes on the commit that
    # gets merged, so the chat's plan goes on by itself. Not for tasks started any other way.
    auto_merge_tasks: bool = False
    auto_approve: bool = False
    # true: no guard at all. Agents never ask and nothing is blocked (force pushes, pushes to main, merging,
    # editing this file, files outside the workspace). Chat mode stays read-only.
    unrestricted: bool = False
    # "subscription": always use your claude.ai plan login (API keys in the environment are ignored).
    # "api": allow ANTHROPIC_API_KEY to be used, billed to your Claude Platform account.
    billing: Literal["subscription", "api"] = "subscription"

    # Names of repos found in the workspace folder (as opposed to listed in config.yaml).
    _discovered: set[str] = PrivateAttr(default_factory=set)

    @field_validator("workspace")
    @classmethod
    def _resolve_workspace(cls, value: Path | None) -> Path | None:
        if value is None:
            return None
        path = value.expanduser().resolve()
        if not path.is_dir():
            raise ValueError(f"workspace path does not exist: {path}")
        return path

    @model_validator(mode="after")
    def _discover(self) -> Config:
        """Add every project folder in the workspace that repos doesn't already list."""
        self.sync_workspace()
        return self

    def sync_workspace(self) -> bool:
        """Bring auto-discovered repos in line with the workspace folder: add new project folders and
        drop ones that vanished. Repos listed in config.yaml are never removed. True if repos changed."""
        if self.workspace is None:
            return False
        children = {c.resolve() for c in self.workspace.iterdir() if is_project_dir(c)}
        before = [(r.name, r.path) for r in self.repos]
        self.repos[:] = [r for r in self.repos if r.name not in self._discovered or r.path in children]
        listed = {r.path for r in self.repos}
        names = {r.name for r in self.repos}
        self._discovered &= names
        for child in sorted(self.workspace.iterdir(), key=lambda p: p.name.lower()):
            if is_project_dir(child) and child.resolve() not in listed and child.name not in names:
                self.repos.append(Repo(name=child.name, path=child))
                names.add(child.name)
                self._discovered.add(child.name)
        return before != [(r.name, r.path) for r in self.repos]

    @model_validator(mode="after")
    def _check_schedules(self) -> Config:
        names = {r.name for r in self.repos}
        seen: set[str] = set()
        for schedule in self.schedules:
            if schedule.repo not in names:
                raise ValueError(f"schedule {schedule.name!r}: unknown repo {schedule.repo!r}")
            if schedule.name in seen:
                raise ValueError(f"two schedules are named {schedule.name!r}")
            seen.add(schedule.name)
        return self

    def merges_automatically(self, name: str) -> bool:
        """Whether the app may merge the repo's clean task PRs: its own auto_merge, else auto_merge_tasks."""
        try:
            choice = self.repo(name).auto_merge
        except KeyError:  # its folder is gone
            return False
        return self.auto_merge_tasks if choice is None else choice

    def repo(self, name: str) -> Repo:
        for repo in self.repos:
            if repo.name == name:
                return repo
        raise KeyError(f"unknown repo: {name}")


def load_config(path: Path = CONFIG_PATH) -> Config:
    if not path.exists():
        raise FileNotFoundError(
            f"{path} not found - copy config.example.yaml to config.yaml and list your repos"
        )
    return Config.model_validate(yaml.safe_load(path.read_text()) or {})
