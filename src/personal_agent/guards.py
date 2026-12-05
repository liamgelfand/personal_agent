"""PreToolUse guard that keeps agents inside their allowed roots and gates risky commands.

Each call is allowed, denied, or sent to the user for approval. This is a guardrail,
not a sandbox: Bash in a writable root can still reach anything the OS user can.
The hard boundaries are the repo-scoped GitHub token and task worktrees.
"""

from __future__ import annotations

import re
from collections.abc import Awaitable, Callable, Collection
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

from claude_agent_sdk import HookContext, HookMatcher

from .config import DATA_DIR, LOGS_DIR, PROJECT_ROOT, SCRATCH_DIR, WORKTREES_DIR, Access, Repo

WRITE_TOOLS = {"Write", "Edit", "MultiEdit", "NotebookEdit"}
PATH_TOOLS = WRITE_TOOLS | {"Read", "Glob", "Grep"}
PATH_KEYS = ("file_path", "notebook_path", "path")

# Branch names as git push spells them: `main`, `HEAD:main`, `refs/heads/main`; not `main-fix` or `team/main`.
_DEFAULT_BRANCH = r"(?<![\w./-])(?:refs/heads/)?(?:main|master)(?![\w./-])"

BLOCKED_COMMANDS = [
    (re.compile(r"\bgit\s+push\b.*(--force\b|-f\b|--force-with-lease)"), "force push"),
    (re.compile(r"\bgit\s+push\b.*\s\+[\w./:-]"), "force push"),  # a +refspec forces that ref
    (re.compile(rf"\bgit\s+push\b.*{_DEFAULT_BRANCH}"), "push to main/master"),
    (re.compile(r"\bgit\s+reset\s+--hard\b"), "git reset --hard"),
    (re.compile(r"\bgit\s+clean\s+-\w*f"), "git clean -f"),
    (re.compile(r"\brm\s+-\w*r\w*\s+(/|~|\$HOME|[A-Za-z]:[\\/])\s*$"), "recursive delete of a root"),
    (re.compile(r"\bgh\s+repo\s+delete\b"), "deleting a GitHub repo"),
]

# Merging always needs the user, even with auto_approve (the API route skips `gh pr merge`).
MERGE_COMMANDS = [
    (re.compile(r"\bgh\s+pr\s+merge\b"), "merge a PR"),
    (re.compile(r"\bgh\s+api\b.*/pulls/\d+/merge\b"), "merge a PR"),
]

# Commands that throw away uncommitted work. Harmless in a task's own worktree; in a real checkout
# they always ask, since nothing (not even Undo, which only sees the file tools) can bring it back.
DISCARD_COMMANDS = [
    (re.compile(r"\bgit\s+checkout\b.*\s(--(\s|$)|\.(\s|$)|-f\b|--force\b)"), "discard uncommitted changes"),
    (re.compile(r"\bgit\s+switch\b.*\s(-f\b|--force\b|--discard-changes\b)"), "discard uncommitted changes"),
    (re.compile(r"\bgit\s+stash\s+(drop|clear)\b"), "delete stashed changes"),
    (re.compile(r"\bgit\s+branch\b.*\s(-D\b|--delete\s+--force\b|--force\s+--delete\b)"), "force-delete a branch"),
]
_GIT_RESTORE = re.compile(r"\bgit\s+restore\b([^;&|\n]*)")

# Allowed only after the user approves in the UI (or automatically, see ApprovalPolicy).
ASK_COMMANDS = [
    (re.compile(r"\bgit\s+push\b"), "push to a remote"),
    (re.compile(r"\bgit\s+commit\b"), "create a commit"),
    (re.compile(r"\bgh\s+(pr|issue|release)\s+(create|edit|close|comment|review)\b"), "write to GitHub"),
    (re.compile(r"\b(npm|pnpm|yarn)\s+(install|i|add|publish)\b"), "install or publish packages"),
    (re.compile(r"\b(pip|pip3)\s+install\b|\buv\s+(add|pip\s+install)\b"), "install packages"),
    (re.compile(r"\b(curl|wget)\b.*\|\s*(ba|z)?sh\b"), "run a downloaded script"),
    (re.compile(r"\bdocker\b"), "run docker"),
]

# `git -C dir push`, `git -c k=v commit`, `"git" push`: drop git's global options and quotes
# before matching, so the patterns above see `git push` / `git commit`.
GIT_GLOBAL_OPTIONS = re.compile(
    r"""(?<![\w./\\-])["']?git(?:\.exe)?["']?"""
    r"""((?:\s+(?:-[Cc]\s+(?:"[^"]*"|'[^']*'|\S+)|--[\w-]+(?:=\S+)?|-[A-Za-z]))*)(?=\s)"""
)

# The agent may work on its own repo, but changing what it is allowed to do always needs your
# approval, even with auto_approve. Only the live checkout is protected; copies in task worktrees
# are reviewed before they land.
PROTECTED_FILES = {
    (PROJECT_ROOT / "config.yaml").resolve(): "edit the agent's access config",
    (PROJECT_ROOT / ".env").resolve(): "edit the agent's environment file",
    (PROJECT_ROOT / "src" / "personal_agent" / "guards.py").resolve(): "edit the agent's safety guard",
}
# The rest of this app's code and agent prompts: an edit asks (it takes effect at the next restart).
SELF_SOURCE_DIRS = ((PROJECT_ROOT / "src" / "personal_agent").resolve(), (PROJECT_ROOT / "agents").resolve())
SELF_SOURCE_REASON = "edit this app's own code"
# The app's private data (remote access token, database, browser profile) is off limits, except the
# folders agents work in and the logs, which they may read.
AGENT_DATA_DIRS = (WORKTREES_DIR.resolve(), SCRATCH_DIR.resolve())
PRIVATE_DATA_IN_COMMAND = re.compile(r"remote_token|data[\\/]+(agent\.db|webview|checkpoints)", re.IGNORECASE)
SHELL_WILDCARDS = re.compile(r"[*?\[\]{}$]")
OWN_MCP_PREFIX = "mcp__workspace__"  # the app's own tools (start_task, ...): not an outside server

# In read-only roots, Bash may only run these (every segment of a pipeline/chain).
READ_ONLY_COMMANDS = {
    "ls", "cat", "head", "tail", "wc", "grep", "rg", "find", "tree", "pwd", "echo",
    "which", "file", "stat", "du", "diff", "sort", "uniq", "cut", "less", "jq",
}
READ_ONLY_GIT = {"status", "diff", "log", "show", "blame", "branch", "rev-parse", "ls-files", "grep"}
# Options that make an otherwise read-only command write a file.
WRITING_OPTIONS = {
    "sort": ("-o", "--output"),
    "tree": ("-o",),
    "find": ("-delete", "-exec", "-execdir", "-ok", "-okdir", "-fprint", "-fprint0", "-fprintf", "-fls"),
    "rg": ("--pre",),
}
GIT_BRANCH_LISTING = {"-a", "-r", "-l", "-v", "-vv", "--all", "--remotes", "--list", "--show-current",
                      "--merged", "--no-merged", "--contains", "--no-color", "--color"}
HARMLESS_REDIRECTS = re.compile(r"\d?>&\d|[12]?>\s*/dev/null")
SEGMENT_SPLIT = re.compile(r"&&|\|\||[;|&\n]")


@dataclass
class Decision:
    action: Literal["deny", "ask"]
    reason: str
    always_ask: bool = False  # asks even when auto_approve is on, and can't be remembered


@dataclass
class ApprovalPolicy:
    """Which "ask" decisions go ahead without asking: all of them with auto_approve, or the kinds
    (Decision.reason) the user chose to always allow. Never one marked always_ask.

    `unrestricted` turns the guard off: every call goes ahead, blocked and always-ask ones included.
    """

    auto_approve: bool = False
    remembered: Callable[[], Collection[str]] = field(default=lambda: ())
    unrestricted: bool = False

    def allows(self, decision: Decision) -> bool:
        if decision.action != "ask" or decision.always_ask:
            return False
        return self.auto_approve or decision.reason in self.remembered()


def normalize_command(command: str) -> str:
    return GIT_GLOBAL_OPTIONS.sub("git", command)


def _read_only_violation(command: str) -> str | None:
    """Why `command` might write, or None if every part of it is a known read-only command."""
    command = HARMLESS_REDIRECTS.sub("", normalize_command(command))
    if any(token in command for token in (">", "`", "$(", "<(")):
        return "repo is read-only: no redirection, process or command substitution"
    for segment in SEGMENT_SPLIT.split(command):
        words = [w.strip("\"'") for w in segment.split()]
        if not words:
            continue
        name = words[0]
        if name == "git":
            sub = words[1] if len(words) > 1 else ""
            if sub not in READ_ONLY_GIT:
                return f"repo is read-only: 'git {sub}' not allowed"
            if any(w.startswith("--output") for w in words):
                return "repo is read-only: git --output writes a file"
            if sub == "branch" and any(w.startswith("-") and w not in GIT_BRANCH_LISTING for w in words[2:]):
                return "repo is read-only: only listing branches is allowed"
            if sub == "branch" and any(not w.startswith("-") for w in words[2:]):
                return "repo is read-only: creating branches is not allowed"
        elif name not in READ_ONLY_COMMANDS:
            return f"repo is read-only: '{name}' not allowed"
        elif any(w == opt or w.startswith(opt + "=") for w in words for opt in WRITING_OPTIONS.get(name, ())):
            return f"repo is read-only: '{name}' with an option that writes files"
    return None


def _discard_label(command: str) -> str | None:
    """What `command` would throw away, or None if it keeps uncommitted work."""
    for pattern, label in DISCARD_COMMANDS:
        if pattern.search(command):
            return label
    for args in _GIT_RESTORE.findall(command):
        words = args.split()
        unstages = any(w in ("--staged", "-S") for w in words)
        touches_files = any(w in ("--worktree", "-W") for w in words)
        only_unstages = unstages and not touches_files
        if not only_unstages:
            return "discard uncommitted changes"
    return None


def _within(path: Path, folders: Collection[Path]) -> bool:
    return any(path == folder or folder in path.parents for folder in folders)


def _owning_root(path: Path, roots: list[Repo]) -> Repo | None:
    for root in roots:
        if path == root.path or root.path in path.parents:
            return root
    return None


def _glob_base(pattern: str, base: Path) -> Path:
    """The fixed directory a glob pattern starts from (everything before the first wildcard)."""
    parts = []
    for part in Path(pattern).parts:
        if any(ch in part for ch in "*?[{"):
            break
        parts.append(part)
    prefix = Path(*parts) if parts else Path(".")
    return (prefix if prefix.is_absolute() else base / prefix).resolve()


def _is_private_data(tool_name: str, path: Path) -> bool:
    if not _within(path, (DATA_DIR.resolve(),)) or _within(path, AGENT_DATA_DIRS):
        return False
    return tool_name in WRITE_TOOLS or not _within(path, (LOGS_DIR.resolve(),))


def _check_path(tool_name: str, path: Path, roots: list[Repo]) -> Decision | None:
    if _is_private_data(tool_name, path):
        return Decision("deny", f"{path} is this app's private data")
    root = _owning_root(path, roots)
    if root is None:
        return Decision("deny", f"{path} is outside the delegated repos")
    if tool_name in WRITE_TOOLS:
        if root.access is not Access.WRITE:
            return Decision("deny", f"repo '{root.name}' is read-only")
        if path in PROTECTED_FILES:
            return Decision("ask", PROTECTED_FILES[path], always_ask=True)
        if _within(path, SELF_SOURCE_DIRS):
            return Decision("ask", SELF_SOURCE_REASON)
    return None


def _check_command(raw_command: str, roots: list[Repo], cwd: Path) -> Decision | None:
    command = normalize_command(raw_command)
    for pattern, label in BLOCKED_COMMANDS:
        if pattern.search(command):
            return Decision("deny", f"blocked: {label}")
    if PRIVATE_DATA_IN_COMMAND.search(command):
        return Decision("deny", "blocked: reads or changes this app's private data")
    root = _owning_root(cwd.resolve(), roots)
    writes = _read_only_violation(raw_command)
    if writes and (root is None or root.access is not Access.WRITE):
        return Decision("deny", writes)
    targets_self = cwd.resolve() == PROJECT_ROOT.resolve() or PROJECT_ROOT.name in command
    names_protected = any(p.name in command for p in PROTECTED_FILES)
    # Wildcards or variables could name a protected file without spelling it out.
    if writes and targets_self and (names_protected or SHELL_WILDCARDS.search(command)):
        return Decision("ask", "run a command that may modify the agent's own config or guard", always_ask=True)
    for pattern, label in MERGE_COMMANDS:
        if pattern.search(command):
            return Decision("ask", label, always_ask=True)
    if (label := _discard_label(command)) and not _within(cwd.resolve(), (WORKTREES_DIR.resolve(),)):
        return Decision("ask", label, always_ask=True)
    for pattern, label in ASK_COMMANDS:
        if pattern.search(command):
            return Decision("ask", label)
    return None


def check_tool_use(
    tool_name: str, tool_input: dict[str, Any], roots: list[Repo], cwd: Path
) -> Decision | None:
    """Return a deny/ask decision, or None if the call is allowed outright."""
    if tool_name == "PowerShell":
        return Decision("deny", "use Bash; PowerShell bypasses the command guard")
    if tool_name.startswith("mcp__") and not tool_name.startswith(OWN_MCP_PREFIX):
        # A configured MCP server can reach anything (a database, GitHub, the web); its calls ask, and
        # "Always allow" trusts that one server.
        return Decision("ask", f"use the {tool_name.split('__')[1]} MCP server")
    if tool_name in PATH_TOOLS:
        raw = next((tool_input[k] for k in PATH_KEYS if tool_input.get(k)), None)
        base = cwd
        if raw is not None:
            path = Path(raw)
            base = (path if path.is_absolute() else cwd / path).resolve()
            if decision := _check_path(tool_name, base, roots):
                return decision
        # Glob's pattern can itself be absolute or climb out with '..'.
        if tool_name == "Glob" and tool_input.get("pattern"):
            return _check_path(tool_name, _glob_base(tool_input["pattern"], base), roots)
    elif tool_name == "Bash":
        return _check_command(tool_input.get("command", ""), roots, cwd)
    return None


APPROVAL_DETAIL_LIMIT = 20_000


def approval_detail(tool_name: str, args: dict[str, Any]) -> str:
    """Everything the user needs to judge a call: the full command, or the path plus the new content."""
    if tool_name == "Bash":
        text = args.get("command", "")
    elif tool_name == "Write":
        text = f"{args.get('file_path', '')}\n\n{args.get('content', '')}"
    elif tool_name == "Edit":
        text = (f"{args.get('file_path', '')}\n\n--- replace\n{args.get('old_string', '')}"
                f"\n\n--- with\n{args.get('new_string', '')}")
    elif tool_name == "MultiEdit":
        edits = "\n\n".join(f"--- replace\n{e.get('old_string', '')}\n\n--- with\n{e.get('new_string', '')}"
                            for e in args.get("edits", []))
        text = f"{args.get('file_path', '')}\n\n{edits}"
    else:
        text = "\n".join(f"{k}: {v}" for k, v in args.items())
    if len(text) > APPROVAL_DETAIL_LIMIT:
        text = text[:APPROVAL_DETAIL_LIMIT] + f"\n\n[... {len(text) - APPROVAL_DETAIL_LIMIT} more characters]"
    return text


# Asks the user about a tool call (see Bus.approver); True if they allow it.
Approver = Callable[[str, dict[str, Any], Decision], Awaitable[bool]]


def _decision(kind: str, reason: str) -> dict[str, Any]:
    return {
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": kind,
            "permissionDecisionReason": reason,
        }
    }


def guard_hook(roots: list[Repo], cwd: Path, approve: Approver, policy: ApprovalPolicy | None = None) -> HookMatcher:
    policy = policy or ApprovalPolicy()

    async def hook(input_data: dict[str, Any], tool_use_id: str | None, context: HookContext):
        if policy.unrestricted:
            return {}
        tool, args = input_data["tool_name"], input_data["tool_input"]
        decision = check_tool_use(tool, args, roots, cwd)
        if decision is None:
            return {}
        if decision.action == "ask":
            if policy.allows(decision):
                return _decision("allow", f"pre-approved: {decision.reason}")
            if await approve(tool, args, decision):
                return _decision("allow", f"user approved: {decision.reason}")
            return _decision("deny", f"user declined: {decision.reason}")
        return _decision("deny", decision.reason)

    # Long timeout: approval waits on a human.
    return HookMatcher(matcher=None, hooks=[hook], timeout=900)
