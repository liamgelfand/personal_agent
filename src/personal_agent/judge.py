"""Best-of-N: compare independent attempts at the same task and pick the one to keep.

Each attempt is a normal task in its own worktree (same spec, same base commit). Once they have all
finished, a read-only judge agent compares their diffs and review results; the winner goes on to the
finish step (push and PR), and the others wait for the user to discard them.
"""

from __future__ import annotations

from typing import Any

from claude_agent_sdk import ClaudeAgentOptions

from .bus import Bus
from .config import WORKTREES_DIR, Access, Config, Repo
from .guards import ApprovalPolicy, guard_hook
from .review import has_open_findings
from .runner import run_agent
from .store import Store

JUDGE_TOOLS = ["Read", "Grep", "Glob", "Bash"]

JUDGE_SCHEMA = {
    "type": "object",
    "properties": {
        "winner": {"type": "string", "description": "task id of the attempt to keep"},
        "summary": {"type": "string", "description": "why it won, in two or three sentences"},
        "ranking": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "task_id": {"type": "string"},
                    "notes": {"type": "string", "description": "its main strengths and weaknesses"},
                },
                "required": ["task_id", "notes"],
                "additionalProperties": False,
            },
        },
    },
    "required": ["winner", "summary", "ranking"],
    "additionalProperties": False,
}

JUDGE_SYSTEM = """\
You compare independent attempts at the same coding task and pick the one to keep. You never edit
files. Judge, in this order: correctness (does it do what the spec asks, without bugs or regressions),
tests that prove it, then simplicity and fit with the existing code. A smaller change wins a tie.
Read each attempt's diff, and the surrounding code only where a hunk needs it. Do not rerun test
suites; the review results below already cover them."""

JUDGE_PROMPT = """\
The task:

{spec}

The attempts (each worktree started from commit {base}):

{attempts}

For each, run `git -C <worktree> diff {base}` and `git -C <worktree> status --short` (read new
untracked files directly). Then pick the winner by task id and rank them all."""


def _describe(task: dict[str, Any], review: dict[str, Any] | None) -> str:
    if review is None:
        verdict = "not reviewed"
    else:
        count = sum(f["severity"] != "nit" for f in review.get("findings", []))
        verdict = f"{review.get('summary', '')} ({count} open finding{'' if count == 1 else 's'})"
    return f"- Task {task['id']} (attempt {task['attempt']}): worktree {task['worktree']}\n  Review: {verdict}"


def fallback_winner(attempts: list[dict[str, Any]], reviews: dict[str, dict[str, Any] | None]) -> str:
    """Without a usable verdict: the attempt whose review left the fewest open findings (earliest on ties)."""
    def open_findings(task: dict[str, Any]) -> int:
        review = reviews.get(task["id"]) or {}
        return sum(f["severity"] != "nit" for f in review.get("findings", []))

    return min(attempts, key=lambda t: (open_findings(t), t["attempt"]))["id"]


async def judge_attempts(
    config: Config, store: Store, bus: Bus, group_id: str, attempts: list[dict[str, Any]],
) -> dict[str, Any]:
    """The judge's verdict on finished attempts: {winner, summary, ranking}. Always names a winner."""
    reviews = {t["id"]: store.review(f"{t['repo']}@{t['id']}") for t in attempts}
    first = attempts[0]
    folder = (WORKTREES_DIR / first["repo"]).resolve()
    # Read-only over the repo's task worktrees: the judge only looks.
    roots = [Repo.model_construct(name=f"{first['repo']} attempts", path=folder, access=Access.READ)]
    options = ClaudeAgentOptions(
        cwd=folder,
        system_prompt=JUDGE_SYSTEM,
        model=config.models.reviewer,
        tools=JUDGE_TOOLS,
        allowed_tools=JUDGE_TOOLS,
        hooks={"PreToolUse": [guard_hook(roots, folder, bus.approver({"task_id": first["id"]}), ApprovalPolicy())]},
        setting_sources=config.agents.setting_sources,
        output_format={"type": "json_schema", "schema": JUDGE_SCHEMA},
        max_turns=40,
    )
    prompt = JUDGE_PROMPT.format(
        spec=first["spec"], base=first["base_sha"],
        attempts="\n".join(_describe(t, reviews[t["id"]]) for t in attempts),
    )
    verdict: dict[str, Any] | None = None
    async for event in run_agent(options, prompt, store, bus, "judge", group_id):
        if event["type"] == "result" and isinstance(event["structured_output"], dict):
            verdict = event["structured_output"]
    ids = {t["id"] for t in attempts}
    if not verdict or verdict.get("winner") not in ids:
        winner = fallback_winner(attempts, reviews)
        return {"winner": winner, "summary": "The judge gave no usable verdict, so the attempt with the fewest "
                                             "open review findings was kept.", "ranking": []}
    return verdict


def clean_review(store: Store, task: dict[str, Any]) -> bool:
    """Whether the task's last review finished and left nothing blocking or should-fix (so it may get a PR).
    No review, or one that failed, is not clean."""
    review = store.review(f"{task['repo']}@{task['id']}")
    return bool(review) and not review.get("failed") and not has_open_findings(review)
