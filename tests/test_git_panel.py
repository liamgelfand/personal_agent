"""The git panel: fetch, pull, push, branches and history of a checkout."""

import subprocess
from pathlib import Path

import pytest

from personal_agent import gitops


def sh(cwd: Path, *args: str) -> str:
    return subprocess.run(args, cwd=cwd, check=True, capture_output=True, text=True).stdout


def clone(origin: Path, path: Path) -> Path:
    sh(origin.parent, "git", "clone", "-q", str(origin), str(path))
    sh(path, "git", "config", "user.email", "t@example.com")
    sh(path, "git", "config", "user.name", "t")
    return path


def commit(repo: Path, name: str, text: str, message: str) -> None:
    (repo / name).write_text(text)
    sh(repo, "git", "add", ".")
    sh(repo, "git", "commit", "-qm", message)


@pytest.fixture
def remote(tmp_path):
    """Two clones of one bare origin: `mine` (the checkout under test) and `theirs` (someone else)."""
    origin = tmp_path / "origin.git"
    sh(tmp_path, "git", "init", "-q", "--bare", "-b", "main", str(origin))
    seed = clone(origin, tmp_path / "seed")
    sh(seed, "git", "switch", "-q", "-c", "main")
    commit(seed, "a.py", "x = 1\n", "init")
    sh(seed, "git", "push", "-q", "-u", "origin", "main")
    return clone(origin, tmp_path / "mine"), clone(origin, tmp_path / "theirs")


async def test_fetch_and_pull_bring_in_new_commits(remote):
    mine, theirs = remote
    commit(theirs, "b.py", "y = 2\n", "their change")
    sh(theirs, "git", "push", "-q")

    await gitops.fetch(mine)
    main = next(b for b in (await gitops.branches(mine))["branches"] if b["name"] == "main")
    assert (main["upstream"], main["ahead"], main["behind"]) == ("origin/main", 0, 1)
    await gitops.pull(mine)
    assert (mine / "b.py").read_text() == "y = 2\n"


async def test_pull_refuses_to_merge_diverged_branches(remote):
    mine, theirs = remote
    commit(theirs, "b.py", "theirs\n", "their change")
    sh(theirs, "git", "push", "-q")
    commit(mine, "c.py", "mine\n", "my change")
    with pytest.raises(gitops.GitError):
        await gitops.pull(mine)
    assert not (mine / "b.py").exists()  # nothing was merged


async def test_push_sets_the_upstream_of_a_new_branch(remote, tmp_path):
    mine, _ = remote
    await gitops.switch(mine, "feature", create=True)
    commit(mine, "f.py", "f\n", "feature work")
    await gitops.push(mine)
    assert "feature" in sh(tmp_path / "origin.git", "git", "branch", "--list")
    state = await gitops.branches(mine)
    assert state["current"] == "feature"
    assert next(b for b in state["branches"] if b["name"] == "feature")["upstream"] == "origin/feature"


async def test_switch_checks_branch_names_and_lets_git_protect_changes(remote):
    mine, _ = remote
    for bad in ("-rf", "a..b", "x/", "bad name", ""):
        with pytest.raises(gitops.GitError, match="not a valid branch name"):
            await gitops.switch(mine, bad, create=True)
    await gitops.switch(mine, "other", create=True)
    commit(mine, "a.py", "on other\n", "change a on other")
    (mine / "a.py").write_text("uncommitted\n")
    with pytest.raises(gitops.GitError):
        await gitops.switch(mine, "main")  # would overwrite the uncommitted edit
    assert (mine / "a.py").read_text() == "uncommitted\n"


async def test_log_and_show(remote):
    mine, _ = remote
    commit(mine, "b.py", "b\n", "Add b\n\nWith a body.")
    commits = await gitops.log(mine)
    assert [c["subject"] for c in commits] == ["Add b", "init"]
    assert commits[0]["author"] == "t" and len(commits[0]["sha"]) == 40
    text = await gitops.show_commit(mine, commits[0]["short"])
    assert "With a body." in text and "b.py" in text
    with pytest.raises(gitops.GitError, match="not a commit id"):
        await gitops.show_commit(mine, "HEAD; rm -rf /")


async def test_an_empty_repo_has_no_history(tmp_path):
    sh(tmp_path, "git", "init", "-q")
    assert await gitops.log(tmp_path) == []


def test_task_worktrees_keep_their_branch(monkeypatch, tmp_path):
    from fastapi.testclient import TestClient

    from personal_agent import server, services
    from personal_agent.config import Access, Config, Repo
    from personal_agent.store import Store

    store = Store(tmp_path / "t.db")
    (tmp_path / "wt").mkdir()
    store.create_task(id="t1", conversation_id=None, repo="r", title="t", spec="s", branch="agent/t",
                      base_sha="abc", worktree=str(tmp_path / "wt"))
    monkeypatch.setattr(services, "config", Config(repos=[Repo(name="r", path=tmp_path, access=Access.WRITE)]))
    monkeypatch.setattr(services, "store", store)
    client = TestClient(server.app, base_url="http://127.0.0.1:8765")
    for url in ("/api/git-switch?repo=r&task=t1", "/api/git-remote/pull?repo=r&task=t1"):
        reply = client.post(url, json={"branch": "main"})
        assert reply.status_code == 400 and "own branch" in reply.json()["detail"]
    assert client.post("/api/git-remote/rebase?repo=r", json={}).status_code == 404
