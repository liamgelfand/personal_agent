"""GitHub through the gh CLI: opening task PRs, and reading their state, checks and review feedback."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from . import gitops, procs

GH_TIMEOUT_S = 60
# The server has no terminal to answer a prompt in, so one would only hang until the timeout.
GH_ENV = {"GH_PROMPT_DISABLED": "1", **gitops.NO_PROMPT}
_PR_URL = re.compile(r"^https://github\.com/([^/]+)/([^/]+)/pull/(\d+)")

# statusCheckRollup outcomes (check runs report a conclusion, commit statuses a state).
FAILED = {"FAILURE", "ERROR", "TIMED_OUT", "CANCELLED", "ACTION_REQUIRED", "STARTUP_FAILURE"}
PENDING = {"PENDING", "EXPECTED", "QUEUED", "IN_PROGRESS", "WAITING", "REQUESTED"}


async def gh(cwd: Path, *args: str) -> str:
    """Run the GitHub CLI. It authenticates from its own login or a GH_TOKEN/GITHUB_TOKEN env var."""
    try:
        result = await procs.run("gh", *args, cwd=cwd, env=GH_ENV, timeout=GH_TIMEOUT_S)
    except FileNotFoundError:
        raise RuntimeError("gh is not installed") from None
    if result.returncode != 0:
        raise RuntimeError(result.err.strip() or f"gh {args[0]} failed")
    return result.out.strip()


async def open_pr(cwd: Path, base: str, branch: str, title: str, body: str, draft: bool = False) -> str:
    """URL of the open PR for `branch`, creating it against `base` if there is none."""
    if existing := await gh(cwd, "pr", "list", "--head", branch, "--json", "url", "--jq", ".[0].url"):
        return existing
    args = ["pr", "create", "--base", base, "--head", branch, "--title", title, "--body", body]
    out = await gh(cwd, *args, *(["--draft"] if draft else []))
    return out.splitlines()[-1]


@dataclass
class PrStatus:
    state: str  # OPEN, CLOSED or MERGED
    checks: str | None = None  # passing, failing or pending; None when the PR has no checks
    failed_checks: list[str] = field(default_factory=list)
    review: str | None = None  # APPROVED, CHANGES_REQUESTED, REVIEW_REQUIRED, or None
    comments: int = 0  # review comments, reviews with a message, and conversation comments
    head_sha: str = ""  # the commit the checks ran on
    mergeable: str = "UNKNOWN"  # MERGEABLE, CONFLICTING or UNKNOWN (GitHub still computing it)
    draft: bool = False


def summarize_checks(rollup: list[dict[str, Any]]) -> tuple[str | None, list[str]]:
    """(passing / failing / pending / None, names of failed checks) from gh's statusCheckRollup."""
    if not rollup:
        return None, []
    failed, pending = [], False
    for check in rollup:
        name = check.get("name") or check.get("context") or "check"
        outcome = (check.get("conclusion") or check.get("state") or "").upper()
        if outcome in FAILED:
            failed.append(name)
        elif outcome in PENDING or (check.get("status") or "COMPLETED").upper() != "COMPLETED":
            pending = True
    return ("failing" if failed else "pending" if pending else "passing"), failed


def _pr_ref(url: str) -> tuple[str, str, str]:
    match = _PR_URL.match(url)
    if not match:
        raise RuntimeError(f"not a GitHub pull request URL: {url}")
    return match[1], match[2], match[3]


async def pr_status(cwd: Path, url: str) -> PrStatus:
    fields = "state,statusCheckRollup,reviewDecision,reviews,comments,headRefOid,mergeable,isDraft"
    data = json.loads(await gh(cwd, "pr", "view", url, "--json", fields))
    checks, failed = summarize_checks(data.get("statusCheckRollup") or [])
    owner, repo, number = _pr_ref(url)
    inline = int(await gh(cwd, "api", f"repos/{owner}/{repo}/pulls/{number}/comments", "--jq", "length") or 0)
    reviews = [r for r in data.get("reviews") or [] if (r.get("body") or "").strip()]
    return PrStatus(
        state=data["state"], checks=checks, failed_checks=failed, review=data.get("reviewDecision") or None,
        comments=inline + len(reviews) + len(data.get("comments") or []),
        head_sha=data.get("headRefOid") or "", mergeable=data.get("mergeable") or "UNKNOWN",
        draft=bool(data.get("isDraft")),
    )


async def merge_pr(cwd: Path, url: str, sha: str, branch: str) -> None:
    """Merge a PR with a merge commit, only if its head is still `sha` (the commit the checks passed
    on), then delete its branch on GitHub. Through the API rather than `gh pr merge`, which would
    also try to delete the local branch, and that one is checked out in the task's worktree."""
    owner, repo, number = _pr_ref(url)
    await gh(cwd, "api", "-X", "PUT", f"repos/{owner}/{repo}/pulls/{number}/merge",
             "-f", "merge_method=merge", "-f", f"sha={sha}")
    try:
        await gh(cwd, "api", "-X", "DELETE", f"repos/{owner}/{repo}/git/refs/heads/{branch}")
    except RuntimeError:
        pass  # already deleted (the repo may do that on merge); the PR is merged either way


async def review_feedback(cwd: Path, url: str) -> list[str]:
    """Every piece of review feedback on a PR, one line each: inline comments with their file and line,
    review summaries, and conversation comments."""
    owner, repo, number = _pr_ref(url)
    inline = json.loads(await gh(cwd, "api", "--paginate", f"repos/{owner}/{repo}/pulls/{number}/comments"))
    data = json.loads(await gh(cwd, "pr", "view", url, "--json", "reviews,comments"))
    lines = [
        f"{c.get('path')}:{c.get('line') or c.get('original_line') or '?'} ({c['user']['login']}): {c['body'].strip()}"
        for c in inline
    ]
    lines += [f"Review by {r['author']['login']} ({r['state'].lower()}): {r['body'].strip()}"
              for r in data.get("reviews") or [] if (r.get("body") or "").strip()]
    lines += [f"Comment by {c['author']['login']}: {c['body'].strip()}" for c in data.get("comments") or []]
    return lines
