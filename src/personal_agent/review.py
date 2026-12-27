"""Reviewer agent run over a workspace's uncommitted changes, returning structured findings."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from claude_agent_sdk import ClaudeAgentOptions

from . import gitops
from .agents import load_agent
from .bootstrap import dependency_link_hook, environment_section, unlink_note
from .bus import Bus
from .config import Config
from .guards import ApprovalPolicy, guard_hook
from .runner import UsageLimitReached, run_agent
from .store import Store
from .workspace import Workspace

DOC_SUFFIXES = {".md", ".mdx", ".txt", ".rst"}
LIGHT_REVIEW_MAX_FILES = 3
UNTRACKED_COUNT_BYTES = 200_000  # a bigger new file counts as large without being read


async def diff_size(root: Path, base: str) -> tuple[list[str], int]:
    """The paths changed since `base` (commits and working tree, new files included) and how many
    lines were added or removed. A binary or very large file counts as large."""
    paths: list[str] = []
    lines = 0
    for row in (await gitops.git(root, "diff", "--numstat", "--no-renames", base)).splitlines():
        added, removed, path = row.split("\t", 2)
        paths.append(path)
        lines += 10**6 if added == "-" else int(added) + int(removed)
    for f in (await gitops.status(root))["files"]:
        if f["untracked"]:
            paths.append(f["path"])
            file = root / f["path"]
            try:
                lines += (file.read_bytes().count(b"\n") + 1 if file.stat().st_size <= UNTRACKED_COUNT_BYTES
                          else 10**6)
            except OSError:
                lines += 10**6
    return paths, lines


def review_tier(paths: list[str], lines: int, max_lines: int) -> str:
    """How much review a task diff gets: "skip" (docs only), "light" (small) or "full"."""
    if not max_lines or not paths:
        return "full"
    if all(Path(p).suffix.lower() in DOC_SUFFIXES for p in paths):
        return "skip"
    if lines <= max_lines and len(paths) <= LIGHT_REVIEW_MAX_FILES:
        return "light"
    return "full"


REVIEW_SCHEMA = {
    "type": "object",
    "properties": {
        "verdict": {"type": "string", "enum": ["approve", "changes_requested"]},
        "summary": {"type": "string"},
        "findings": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "file": {"type": "string", "description": "path relative to the repo root"},
                    "line": {"type": "integer", "description": "line number in the new version of the file"},
                    "severity": {"type": "string", "enum": ["blocking", "should_fix", "nit"]},
                    "title": {"type": "string"},
                    "detail": {"type": "string", "description": "the problem and the input/state that triggers it"},
                },
                "required": ["file", "line", "severity", "title", "detail"],
                "additionalProperties": False,
            },
        },
    },
    "required": ["verdict", "summary", "findings"],
    "additionalProperties": False,
}

REVIEW_PROMPT = """\
Review the uncommitted changes in this repository (staged and unstaged, plus new untracked
files). Start with `git status` and `git diff HEAD`, then read the surrounding code and any
new files. Report each finding against the file and line in the new version of the file.
"""

TASK_REVIEW_PROMPT = """\
Review this task's changes against its base commit {base}. Run `git status` and `git diff {base}`
(the working tree against the base: commits and uncommitted changes alike), and read new untracked
files. Review the diff; read surrounding code only where a hunk needs it, not whole files. Report
each finding against the file and line in the new version of the file.
"""

READ_TOOLS = ["Read", "Grep", "Glob", "Bash"]


def has_open_findings(review: dict[str, Any]) -> bool:
    """Blocking and should_fix findings warrant another fix round; nits stay in the review."""
    return any(f["severity"] in ("blocking", "should_fix") for f in review.get("findings", []))


def _failed_review(summary: str) -> dict[str, Any]:
    """A review that gave no verdict. `failed` keeps its empty findings from passing for a clean review."""
    return {"verdict": "changes_requested", "summary": summary, "findings": [], "failed": True}


async def has_changes(root: Path, base_sha: str | None) -> bool:
    """Uncommitted changes, or (given the commit a task started from) commits made since then.

    A task's implementer may commit despite being told not to; those commits still need a review.
    """
    if (await gitops.status(root))["files"]:
        return True
    return base_sha is not None and await gitops.head_sha(root) != base_sha


async def review_workspace(
    ws: Workspace, config: Config, store: Store, bus: Bus, stats: dict[str, Any] | None = None,
    tiered: bool = False,
) -> dict[str, Any]:
    """Review the workspace's changes; `stats`, if given, receives the run's turns and cost.

    `tiered` (task pipelines): a docs-only diff is approved without a review and a small one is
    reviewed by models.light_reviewer (see review_tier)."""
    task = store.task(ws.task_id) if ws.task_id else None
    if not await has_changes(ws.path, task["base_sha"] if task else None):
        review = {"verdict": "approve", "summary": "No changes to review.", "findings": []}
        store.save_review(ws.key, review)
        return review

    scope = {"workspace": ws.key}
    model = config.models.reviewer
    if tiered and task:
        paths, lines = await diff_size(ws.path, task["base_sha"])
        tier = review_tier(paths, lines, config.light_review_max_lines)
        if tier == "skip":
            review = {"verdict": "approve", "summary": "Docs-only change: review skipped.", "findings": []}
            store.save_review(ws.key, review)
            return review
        if tier == "light":
            model = config.models.light_reviewer

    reviewer = load_agent("reviewer", model)
    system_prompt, prompt = reviewer.prompt, REVIEW_PROMPT
    policy = ApprovalPolicy(config.auto_approve, store.approval_rules, config.unrestricted)
    hooks = [guard_hook([ws.as_root()], ws.path, bus.approver(scope), policy)]
    if task:
        system_prompt += "\n\n" + environment_section(ws.repo, ws.path, "reviewer")
        prompt = TASK_REVIEW_PROMPT.format(base=task["base_sha"])

        async def unlinked(links: list[str], command: str) -> None:
            note = {"type": "text", "agent": "pipeline", "text": unlink_note(links, command)}
            store.add_event(note, task_id=ws.task_id)

        hooks.append(dependency_link_hook(ws.path, unlinked))
    options = ClaudeAgentOptions(
        cwd=ws.path,
        system_prompt=system_prompt,
        model=model,
        tools=READ_TOOLS,
        allowed_tools=READ_TOOLS,
        hooks={"PreToolUse": hooks},
        setting_sources=config.agents.setting_sources,
        output_format={"type": "json_schema", "schema": REVIEW_SCHEMA},
        max_turns=40,
        env={"BASH_MAX_OUTPUT_LENGTH": str(config.bash_output_limit)},
    )
    await bus.publish({"type": "review_started", **scope})
    review: dict[str, Any] | None = None
    async for event in run_agent(options, prompt, store, bus, "review", ws.key):
        if event["type"] == "tool":
            await bus.publish({"type": "review_progress", "name": event["name"], "summary": event["summary"], **scope})
        elif event["type"] == "result":
            if event.get("limit"):  # not a verdict on the code: don't store or act on it
                raise UsageLimitReached(event["limit"])
            if stats is not None:
                stats.update(turns=event["num_turns"], cost_usd=event["cost_usd"])
            review = event["structured_output"]
            if not isinstance(review, dict):
                review = _failed_review(event["result"] or "Review did not return structured findings.")
    if review is None:
        review = _failed_review("Review was interrupted.")
    store.save_review(ws.key, review)
    await bus.publish({"type": "review", "review": store.review(ws.key), **scope})
    return review
