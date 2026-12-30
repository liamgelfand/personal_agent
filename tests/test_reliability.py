"""Task pipeline reliability: where tasks branch from, reviews of committed work, and command timeouts."""

import subprocess
import sys
from pathlib import Path

import pytest

from personal_agent import gitops, procs
from personal_agent.bus import Bus
from personal_agent.config import Access, Config, Repo
from personal_agent.review import has_changes
from personal_agent.store import Store


def sh(cwd: Path, *args: str) -> str:
    return subprocess.run(args, cwd=cwd, check=True, capture_output=True, text=True).stdout


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    root.mkdir()
    sh(root, "git", "init", "-q", "-b", "main")
    sh(root, "git", "config", "user.email", "t@example.com")
    sh(root, "git", "config", "user.name", "t")
    (root / "app.py").write_text("x = 1\n")
    sh(root, "git", "add", ".")
    sh(root, "git", "commit", "-q", "-m", "init")
    return root


def with_origin(tmp_path: Path, repo: Path) -> Path:
    bare = tmp_path / "origin.git"
    sh(tmp_path, "git", "init", "-q", "--bare", "-b", "main", str(bare))
    sh(repo, "git", "remote", "add", "origin", str(bare))
    sh(repo, "git", "push", "-q", "origin", "main")
    sh(repo, "git", "symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/main")
    return bare


# where a task branches from

async def test_task_base_is_origins_default_branch_even_on_a_feature_branch(tmp_path, repo):
    with_origin(tmp_path, repo)
    sh(repo, "git", "checkout", "-q", "-b", "feature")
    (repo / "app.py").write_text("x = 2\n")
    sh(repo, "git", "commit", "-qam", "unrelated feature work")

    assert await gitops.task_base(repo) == "origin/main"


async def test_task_base_falls_back_to_local_default_then_head(repo):
    assert await gitops.task_base(repo) == "main"  # no origin
    sh(repo, "git", "branch", "-m", "main", "trunk")
    assert await gitops.task_base(repo) == "HEAD"  # no origin, and no branch named like the default


async def test_task_base_uses_the_repos_base_branch_and_never_falls_back_from_it(tmp_path, repo):
    with_origin(tmp_path, repo)
    sh(repo, "git", "push", "-q", "origin", "main:dev")
    assert await gitops.task_base(repo, "dev") == "origin/dev"
    with pytest.raises(gitops.GitError, match="base_branch 'nope'"):
        await gitops.task_base(repo, "nope")


async def test_task_branch_from_origin_does_not_track_it(tmp_path, repo):
    with_origin(tmp_path, repo)
    wt = tmp_path / "wt"
    await gitops.add_worktree(repo, wt, "agent/x", "origin/main")
    upstream = subprocess.run(["git", "-C", str(wt), "rev-parse", "--abbrev-ref", "@{upstream}"], capture_output=True)
    assert upstream.returncode != 0  # pushing the task branch must never update main


@pytest.fixture
def manager(tmp_path, repo, monkeypatch):
    from personal_agent import tasks as tasks_mod

    monkeypatch.setattr(tasks_mod, "WORKTREES_DIR", tmp_path / "worktrees")
    store = Store(tmp_path / "t.db")
    manager = tasks_mod.TaskManager(Config(repos=[Repo(name="r", path=repo, access=Access.WRITE)]), store, Bus())

    async def no_pipeline(task_id, resume=False):
        return None

    monkeypatch.setattr(manager, "_pipeline", no_pipeline)
    return manager


async def test_create_branches_from_the_default_branch(tmp_path, repo, manager):
    with_origin(tmp_path, repo)
    sh(repo, "git", "checkout", "-q", "-b", "feature")
    (repo / "app.py").write_text("x = 2\n")
    sh(repo, "git", "commit", "-qam", "unrelated feature work")

    task = await manager.create("r", "Do a thing", "spec", None)
    main_sha = sh(repo, "git", "rev-parse", "main").strip()
    assert task["base_sha"] == main_sha
    assert (Path(task["worktree"]) / "app.py").read_text() == "x = 1\n"
    assert any("from origin/main" in e.get("text", "") for e in manager.store.events(task_id=task["id"]))


async def test_create_branches_from_the_branch_asked_for(tmp_path, repo, manager):
    with_origin(tmp_path, repo)
    shas = {}
    for name in ("dev", "release"):
        sh(repo, "git", "checkout", "-q", "-b", name, "main")
        sh(repo, "git", "commit", "-q", "--allow-empty", "-m", name)
        sh(repo, "git", "push", "-q", "origin", name)
        shas[name] = sh(repo, "git", "rev-parse", name).strip()
    sh(repo, "git", "checkout", "-q", "main")
    manager.config.repos[0].base_branch = "dev"

    default = await manager.create("r", "Default", "spec", None)
    assert (default["base_branch"], default["base_sha"], default["hold_merge"]) == ("dev", shas["dev"], 0)
    for name in ("release", "origin/release"):
        for task in await manager.create_attempts("r", "Asked", "spec", None, 2, base_branch=name, hold_merge=True):
            assert (task["base_branch"], task["base_sha"], task["hold_merge"]) == ("release", shas["release"], 1)
    count = len(manager.store.tasks())
    for bad in ("nope", "--upload-pack=x"):
        with pytest.raises(gitops.GitError):
            await manager.create("r", "Bad", "spec", None, base_branch=bad)
    assert len(manager.store.tasks()) == count


async def test_create_removes_the_worktree_when_the_task_cannot_be_saved(repo, manager, monkeypatch):
    def broken(**fields):
        raise RuntimeError("database is locked")

    monkeypatch.setattr(manager.store, "create_task", broken)
    with pytest.raises(RuntimeError, match="locked"):
        await manager.create("r", "Do a thing", "spec", None)
    assert "agent/" not in sh(repo, "git", "branch", "--list")
    assert sh(repo, "git", "worktree", "list").count("\n") == 1


# reviews of committed work

async def test_committed_task_work_still_counts_as_changes(repo):
    base = await gitops.head_sha(repo)
    assert not await has_changes(repo, base)
    (repo / "app.py").write_text("x = 3\n")
    assert await has_changes(repo, base)  # uncommitted
    sh(repo, "git", "commit", "-qam", "the implementer committed")
    assert await has_changes(repo, base)  # committed since the task began
    assert not await has_changes(repo, None)  # outside a task only uncommitted changes count


# timeouts

async def test_run_kills_a_command_past_its_timeout():
    with pytest.raises(procs.CommandTimeout, match="timed out"):
        await procs.run(sys.executable, "-c", "import time; time.sleep(30)", timeout=0.5)


async def test_run_captures_output_and_adds_env():
    result = await procs.run(sys.executable, "-c", "import os; print(os.environ['PA_TEST'])", env={"PA_TEST": "yes"})
    assert result.returncode == 0 and result.out.strip() == "yes"


async def test_git_timeout_is_a_git_error(repo, monkeypatch):
    async def slow(*argv, **kwargs):
        raise procs.CommandTimeout("git push timed out after 120s")

    monkeypatch.setattr(procs, "run", slow)
    with pytest.raises(gitops.GitError, match="timed out"):
        await gitops.git(repo, "push", timeout=120)


async def test_gh_never_prompts(monkeypatch, tmp_path):
    from personal_agent import github

    seen = {}

    async def fake_run(*argv, cwd=None, env=None, timeout=None):
        seen.update(argv=argv, env=env, timeout=timeout)
        return procs.Completed(0, b"https://github.com/o/r/pull/1\n", b"")

    monkeypatch.setattr(procs, "run", fake_run)
    assert await github.gh(tmp_path, "pr", "list") == "https://github.com/o/r/pull/1"
    assert seen["env"]["GH_PROMPT_DISABLED"] == "1" and seen["env"]["GIT_TERMINAL_PROMPT"] == "0"
    assert seen["timeout"] == github.GH_TIMEOUT_S
