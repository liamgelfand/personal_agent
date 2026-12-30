"""Async git helpers: status, diffs, staging, commits, worktrees, and remotes."""

from __future__ import annotations

import asyncio
import os
import re
import shutil
import stat
from pathlib import Path
from typing import Any
from urllib.parse import quote

from . import procs


class GitError(RuntimeError):
    pass


# For commands that talk to a remote in the background: fail instead of asking for credentials.
NO_PROMPT = {"GIT_TERMINAL_PROMPT": "0", "GCM_INTERACTIVE": "never"}
FETCH_TIMEOUT_S = 30
PUSH_TIMEOUT_S = 120


async def git(root: Path, *args: str, check: bool = True, env: dict[str, str] | None = None,
              timeout: float | None = None) -> str:
    try:
        result = await procs.run("git", "-C", str(root), *args, env=env, timeout=timeout)
    except procs.CommandTimeout as exc:
        raise GitError(str(exc)) from None
    if check and result.returncode != 0:
        raise GitError(result.err.strip() or f"git {' '.join(args)} failed")
    return result.out


async def is_repo(root: Path) -> bool:
    return (await git(root, "rev-parse", "--is-inside-work-tree", check=False)).strip() == "true"


async def status(root: Path) -> dict[str, Any]:
    """Branch info plus one entry per changed path, split into staged/unstaged like VS Code."""
    raw = await git(root, "status", "--porcelain=v1", "-z", "--branch", "--untracked-files=all")
    entries = raw.split("\0")
    branch = entries[0][3:] if entries and entries[0].startswith("## ") else ""
    files: list[dict[str, Any]] = []
    i = 1
    while i < len(entries):
        entry = entries[i]
        i += 1
        if len(entry) < 4:
            continue
        x, y, path = entry[0], entry[1], entry[3:]
        orig = None
        if x in "RC":
            orig = entries[i] if i < len(entries) else None  # with -z the source path follows
            i += 1
        files.append({
            "path": path,
            "orig": orig,
            "index": x,
            "worktree": y,
            "untracked": x == "?",
            "staged": x not in " ?",
            "unstaged": y != " " or x == "?",
        })
    return {"branch": branch, "files": files}


async def show(root: Path, ref_path: str) -> str | None:
    """File contents at a ref, e.g. 'HEAD:src/a.py' or ':src/a.py' (index); None if absent."""
    if not await _exists(root, ref_path):
        return None
    return await git(root, "show", ref_path)


async def _exists(root: Path, ref_path: str) -> bool:
    proc = await asyncio.create_subprocess_exec(
        "git", "-C", str(root), "cat-file", "-e", ref_path,
        stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
    )
    return await proc.wait() == 0


async def diff_sides(root: Path, path: str, staged: bool) -> dict[str, str]:
    """Original/modified text for a side-by-side diff.

    staged:   HEAD   -> index
    unstaged: index  -> working tree (index falls back to HEAD, then empty for new files)
    """
    head = await show(root, f"HEAD:{path}")
    index = await show(root, f":{path}")
    if staged:
        return {"original": head or "", "modified": index or ""}
    file = root / path
    modified = file.read_text(encoding="utf-8", errors="replace") if file.is_file() else ""
    original = index if index is not None else (head or "")
    return {"original": original, "modified": modified}


async def stage(root: Path, paths: list[str]) -> None:
    await git(root, "add", "-A", "--", *paths)


async def unstage(root: Path, paths: list[str]) -> None:
    if await _exists(root, "HEAD"):
        await git(root, "restore", "--staged", "--", *paths)
    else:
        await git(root, "rm", "--cached", "-r", "--quiet", "--", *paths)


def _remove_new_file(root: Path, rel: str) -> None:
    """Delete a file that is new in the working tree. A symlink is removed itself, never its target."""
    target = root / rel
    if root.resolve() in target.parent.resolve().parents or target.parent.resolve() == root.resolve():
        if target.is_symlink() or target.is_file():
            target.unlink()


async def discard(root: Path, paths: list[str]) -> None:
    """Throw away changes: restore tracked files from HEAD, delete untracked or added ones."""
    st = {f["path"]: f for f in (await status(root))["files"]}
    restore: list[str] = []
    remove: list[str] = []
    for p in paths:
        entry = st.get(p)
        if not entry:
            continue
        if entry["index"] == "R" and entry["orig"]:
            restore.append(entry["orig"])  # bring back the old name, drop the new one
            remove.append(p)
        elif entry["untracked"] or entry["index"] in "AC":
            remove.append(p)
        else:
            restore.append(p)
    for p in remove:
        # --force: git otherwise refuses when the staged copy differs from both HEAD and the file.
        await git(root, "rm", "--cached", "--force", "--quiet", "--ignore-unmatch", "--", p)
        _remove_new_file(root, p)
    if restore:
        await git(root, "restore", "--staged", "--worktree", "--source=HEAD", "--", *restore)


async def commit(root: Path, message: str) -> str:
    await git(root, "commit", "-m", message)
    return (await git(root, "rev-parse", "--short", "HEAD")).strip()


# The git panel: remotes, branches and history of a checkout.

_TRACK = re.compile(r"(ahead|behind) (\d+)")
_SHA = re.compile(r"^[0-9a-f]{4,40}$")
_BRANCH_NAME = re.compile(r"^(?!-)(?!.*\.\.)(?!.*//)[\w./-]+(?<![./])$")
LOG_LIMIT = 50


async def fetch(root: Path) -> None:
    await git(root, "fetch", "--prune", "origin", env=NO_PROMPT, timeout=PUSH_TIMEOUT_S)


async def pull(root: Path) -> str:
    """Fast-forward the current branch to its upstream; refuses (rather than merges) when they diverged."""
    return await git(root, "pull", "--ff-only", env=NO_PROMPT, timeout=PUSH_TIMEOUT_S)


async def push(root: Path) -> str:
    """Push the current branch to origin under the same name, setting it as the upstream."""
    branch = (await git(root, "branch", "--show-current")).strip()
    if not branch:
        raise GitError("not on a branch (detached HEAD), so there is nothing to push")
    return await git(root, "push", "-u", "origin", f"refs/heads/{branch}:refs/heads/{branch}",
                     env=NO_PROMPT, timeout=PUSH_TIMEOUT_S)


async def branches(root: Path) -> dict[str, Any]:
    """Local branches with their upstream and how far ahead/behind it they are, and the current one."""
    out = await git(root, "for-each-ref", "--sort=-committerdate",
                    "--format=%(refname:short)%00%(upstream:short)%00%(upstream:track)", "refs/heads")
    found = []
    for line in out.splitlines():
        name, upstream, track = (line.split("\0") + ["", ""])[:3]
        counts = {kind: int(n) for kind, n in _TRACK.findall(track)}
        found.append({"name": name, "upstream": upstream or None,
                      "ahead": counts.get("ahead", 0), "behind": counts.get("behind", 0)})
    current = (await git(root, "branch", "--show-current")).strip() or None
    return {"current": current, "branches": found}


async def switch(root: Path, branch: str, create: bool = False) -> None:
    """Check out another branch (or create it from HEAD). Git refuses if uncommitted changes would be lost."""
    if not _BRANCH_NAME.match(branch):
        raise GitError(f"not a valid branch name: {branch!r}")
    await git(root, "switch", *(["-c"] if create else []), branch)


async def log(root: Path, limit: int = LOG_LIMIT) -> list[dict[str, Any]]:
    """The newest commits on the current branch."""
    if not await has_commits(root):
        return []
    out = await git(root, "log", f"-n{limit}", "--format=%H%x00%h%x00%an%x00%at%x00%s")
    commits = []
    for line in out.splitlines():
        sha, short, author, at, subject = line.split("\0", 4)
        commits.append({"sha": sha, "short": short, "author": author, "time": int(at), "subject": subject})
    return commits


async def show_commit(root: Path, sha: str) -> str:
    """A commit's message and the files it changed (with line counts)."""
    if not _SHA.match(sha):
        raise GitError(f"not a commit id: {sha!r}")
    return await git(root, "show", "--stat", "--format=%H%n%an <%ae>%n%ad%n%n%B", "--no-color", sha)


async def staged_diff(root: Path) -> str:
    return await git(root, "diff", "--cached")


async def has_commits(root: Path) -> bool:
    return await _exists(root, "HEAD")


async def head_sha(root: Path) -> str:
    return (await git(root, "rev-parse", "HEAD")).strip()


async def default_branch(repo: Path) -> str:
    """The branch PRs target: origin's HEAD branch.

    refs/remotes/origin/HEAD only exists in clones, so a repo that was `git init`ed and pushed asks
    origin itself. Failing that (offline, say), a pushed main or master; then 'main'.
    """
    prefix = "refs/remotes/origin/"
    ref = (await git(repo, "symbolic-ref", "--quiet", f"{prefix}HEAD", check=False)).strip()
    if ref.startswith(prefix):
        return ref.removeprefix(prefix)
    try:
        out = await git(repo, "ls-remote", "--symref", "origin", "HEAD", env=NO_PROMPT, timeout=20)
    except GitError:
        out = ""
    for line in out.splitlines():
        if line.startswith("ref: refs/heads/") and line.endswith("\tHEAD"):
            return line.removeprefix("ref: refs/heads/").removesuffix("\tHEAD")
    for name in ("main", "master"):
        if await _exists(repo, f"{prefix}{name}"):
            return name
    return "main"


async def remote_url(root: Path, remote: str = "origin") -> str | None:
    return (await git(root, "remote", "get-url", remote, check=False)).strip() or None


_GITHUB_REMOTE = re.compile(
    r"^(?:https?://(?:[^@/]+@)?github\.com/|ssh://(?:[^@/]+@)?github\.com(?::\d+)?/|[^@/:]+@github\.com:)"
    r"([^/]+)/([^/]+?)(?:\.git)?/?$"
)


def github_repo(url: str) -> tuple[str, str] | None:
    """(owner, repo) of a GitHub https or ssh remote URL; None for anything else."""
    match = _GITHUB_REMOTE.match(url.strip())
    return (match[1], match[2]) if match else None


def compare_url(owner: str, repo: str, base: str, branch: str, title: str) -> str:
    """GitHub's page for opening a PR of `branch` into `base` by hand."""
    return (
        f"https://github.com/{owner}/{repo}/compare/{quote(base)}...{quote(branch)}"
        f"?expand=1&title={quote(title, safe='')}"
    )


async def task_base(repo: Path, base_branch: str | None = None) -> str:
    """The ref a new task branches from: the branch its PR will target, as fresh as we can get it.

    origin's default branch after a fetch, so the PR holds only the task's own commits even when
    another branch is checked out; failing that (no origin, offline), the local default branch;
    failing that, whatever is checked out. With `base_branch` (asked for, or the repo's setting), that
    branch instead, and a GitError if it doesn't exist: falling back could send the work to the wrong branch.
    """
    if base_branch and not _BRANCH_NAME.match(base_branch):
        raise GitError(f"not a valid branch name: {base_branch!r}")
    base = base_branch or await default_branch(repo)
    if await remote_url(repo):
        await git(repo, "fetch", "--quiet", "origin", base, check=False, env=NO_PROMPT, timeout=FETCH_TIMEOUT_S)
        if await _exists(repo, f"refs/remotes/origin/{base}"):
            return f"origin/{base}"
    if await _exists(repo, f"refs/heads/{base}"):
        return base
    if base_branch:
        raise GitError(f"base_branch '{base_branch}' does not exist in {repo.name}; push it or check the name")
    return "HEAD"


async def add_worktree(repo: Path, path: Path, branch: str, start: str = "HEAD") -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    # --no-track: a branch started from origin/main must not push to (or pull from) main.
    await git(repo, "worktree", "add", "--no-track", "-b", branch, str(path), start)


def is_link(path: Path) -> bool:
    """A symlink or, on Windows, a directory junction (which Python 3.11's is_symlink misses)."""
    try:
        st = path.lstat()
    except OSError:
        return False
    return stat.S_ISLNK(st.st_mode) or bool(getattr(st, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT)


def is_junction(path: Path) -> bool:
    """A Windows directory junction: a link that is_symlink() misses and rmtree refuses."""
    return is_link(path) and not path.is_symlink()


def package_dirs(root: Path) -> list[Path]:
    """The root and its direct subfolders that hold a package.json (not following links)."""
    subdirs = sorted(d for d in root.iterdir() if d.is_dir() and not is_link(d)) if root.is_dir() else []
    return [d for d in [root, *subdirs] if (d / "package.json").is_file()]


def dependency_dirs(repo: Path) -> list[str]:
    """node_modules folders in a checkout, at the top level or one down, each next to a package.json."""
    return [
        (d / "node_modules").relative_to(repo).as_posix() for d in package_dirs(repo)
        if (d / "node_modules").is_dir() and not is_link(d / "node_modules")
    ]


def dependency_links(worktree: Path) -> list[str]:
    """node_modules links in a worktree (see link_dependencies)."""
    dirs = [worktree, *(d for d in worktree.iterdir() if d.is_dir() and not is_link(d))] if worktree.is_dir() else []
    return [(d / "node_modules").relative_to(worktree).as_posix() for d in dirs if is_link(d / "node_modules")]


def _link_dir(link: Path, target: Path) -> None:
    if os.name == "nt":
        import _winapi  # a junction needs no admin rights or developer mode, unlike a symlink

        _winapi.CreateJunction(str(target), str(link))
    else:
        link.symlink_to(target, target_is_directory=True)


def _unlink_dir(link: Path) -> None:
    """Remove a directory link itself, never what it points to."""
    if os.name == "nt":
        os.rmdir(link)  # removes a junction or directory symlink without touching the target
    else:
        os.unlink(link)


async def link_dependencies(repo: Path, worktree: Path) -> list[str]:
    """Link the main checkout's node_modules folders into a new worktree; returns the paths linked.

    Skips folders the worktree already has and packages it lacks. A link git does not already
    ignore is added to the repo's info/exclude, so it is never committed.
    """
    linked: list[str] = []
    for rel in dependency_dirs(repo):
        link = worktree / rel
        if link.exists() or is_link(link) or not (link.parent / "package.json").is_file():
            continue
        _link_dir(link, repo / rel)
        linked.append(rel)
        if not (await git(worktree, "check-ignore", "--", rel, check=False)).strip():
            exclude = Path((await git(worktree, "rev-parse", "--git-path", "info/exclude")).strip())
            exclude = exclude if exclude.is_absolute() else worktree / exclude
            exclude.parent.mkdir(parents=True, exist_ok=True)
            lines = exclude.read_text(encoding="utf-8").splitlines() if exclude.exists() else []
            if f"/{rel}" not in lines:
                exclude.write_text("\n".join([*lines, f"/{rel}"]) + "\n", encoding="utf-8")
    return linked


def remove_dependency_links(worktree: Path) -> None:
    for rel in dependency_links(worktree):
        _unlink_dir(worktree / rel)


async def save_unmerged_work(repo: Path, worktree: Path, base: str, out: Path) -> Path | None:
    """Before a task worktree is deleted: if it holds work the repo's checkout doesn't have (changes
    not committed, or commits not merged into the checked-out branch), write the task's whole change
    since `base` to `out` as a patch (`git apply` brings it back). Returns the patch, or None."""
    if not worktree.is_dir():
        return None
    dirty = bool((await git(worktree, "status", "--porcelain", check=False)).strip())
    head = (await git(worktree, "rev-parse", "HEAD", check=False)).strip()
    in_checkout = await procs.run("git", "-C", str(repo), "merge-base", "--is-ancestor", head or "HEAD", "HEAD")
    merged = bool(head) and in_checkout.returncode == 0
    if not dirty and merged:
        return None
    await git(worktree, "add", "-A", check=False)  # untracked files too; the worktree goes anyway
    patch = await git(worktree, "diff", "--cached", "--binary", base, check=False)
    if not patch.strip():
        return None
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(patch, encoding="utf-8", newline="")
    return out


async def remove_worktree(repo: Path, path: Path, branch: str) -> None:
    # Unlink shared node_modules first, so neither git nor rmtree can reach into the main checkout's copy.
    remove_dependency_links(path)
    await git(repo, "worktree", "remove", "--force", str(path), check=False)
    if path.exists():
        shutil.rmtree(path, ignore_errors=True)
    await git(repo, "worktree", "prune", check=False)
    await git(repo, "branch", "-D", branch, check=False)
