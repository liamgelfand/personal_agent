"""Task workflow: the parallel-task limit, follow-ups on finished tasks, and secret scanning before a push."""

import asyncio
from pathlib import Path
from types import SimpleNamespace

import pytest

from personal_agent.bus import Bus
from personal_agent.config import Access, Config, Repo
from personal_agent.secretscan import Leak, find_leaks
from personal_agent.store import Store

FAKE_GITHUB_TOKEN = "ghp_" + "a1B2c3D4e5" * 4  # built at runtime so this file holds no token-shaped string


@pytest.fixture
def pipeline(tmp_path, monkeypatch):
    """A TaskManager whose agents are fakes: each implementer run records its prompt and session and can
    be held until released; reviews approve; the finish step does nothing."""
    from personal_agent import tasks as tasks_mod

    runs: list[dict] = []
    gates: dict[str, asyncio.Event] = {}

    async def fake_run_agent(options, prompt, store, bus, kind, ref):
        runs.append({"task": ref, "resume": options.resume, "prompt": prompt})
        yield {"type": "session", "session_id": f"session-{ref}"}
        if ref in gates:
            await gates[ref].wait()
        yield {"type": "text", "agent": "main", "text": "done"}
        yield {"type": "result", "is_error": False, "errors": None, "session_id": f"session-{ref}"}

    async def approve(ws, config, store, bus, stats=None, tiered=False):
        return {"verdict": "approve", "summary": "ok", "findings": []}

    monkeypatch.setattr(tasks_mod, "run_agent", fake_run_agent)
    monkeypatch.setattr(tasks_mod, "review_workspace", approve)
    store = Store(tmp_path / "t.db")
    config = Config(repos=[Repo(name="r", path=tmp_path, access=Access.WRITE)], max_parallel_tasks=1)
    manager = tasks_mod.TaskManager(config, store, Bus())

    async def no_finish(task_id):
        return {}

    monkeypatch.setattr(manager, "_finish", no_finish)

    def add(task_id: str, worktree: bool = True, **fields) -> None:
        wt = tmp_path / "wt" / task_id
        if worktree:
            wt.mkdir(parents=True)
        store.create_task(id=task_id, conversation_id=None, repo="r", title=task_id, spec="the spec",
                          branch=f"agent/{task_id}", base_sha="abc", worktree=str(wt))
        store.update_task(task_id, **fields)

    def start(task_id: str) -> None:
        manager.running[task_id] = asyncio.create_task(manager._pipeline(task_id))

    async def settle() -> None:
        await asyncio.gather(*manager.running.values())

    return SimpleNamespace(manager=manager, store=store, runs=runs, gates=gates, add=add, start=start, settle=settle)


async def until(condition) -> None:
    for _ in range(200):
        if condition():
            return
        await asyncio.sleep(0.01)
    raise AssertionError("condition never became true")


# the parallel-task limit

async def test_tasks_past_the_limit_wait_their_turn(pipeline):
    p = pipeline
    p.gates["first"] = asyncio.Event()
    p.add("first")
    p.add("second")
    p.start("first")
    p.start("second")
    await until(lambda: [r["task"] for r in p.runs] == ["first"])
    await asyncio.sleep(0.05)
    assert [r["task"] for r in p.runs] == ["first"]  # the second waits for the slot
    assert p.store.task("second")["status"] == "queued"
    assert any("Waiting for a free slot" in e.get("text", "") for e in p.store.events(task_id="second"))

    p.gates["first"].set()
    await p.settle()
    assert [r["task"] for r in p.runs] == ["first", "second"]
    assert p.store.task("second")["status"] == "ready"


async def test_stopping_a_queued_task_frees_nothing_it_never_held(pipeline):
    p = pipeline
    p.gates["first"] = asyncio.Event()
    p.add("first")
    p.add("second")
    p.start("first")
    p.start("second")
    await until(lambda: len(p.runs) == 1)
    assert p.manager.stop("second")
    await until(lambda: p.store.task("second")["status"] == "stopped")
    p.gates["first"].set()
    await p.settle()
    p.add("third")
    p.start("third")
    await p.settle()  # the slot is free again: the stopped waiter didn't leak or steal it
    assert p.store.task("third")["status"] == "ready"


async def test_recover_starts_tasks_that_never_left_the_queue(pipeline):
    p = pipeline
    p.add("waiting", status="queued")
    p.manager.recover()
    await p.settle()
    assert p.runs == [{"task": "waiting", "resume": None, "prompt": p.runs[0]["prompt"]}]
    assert "the spec" in p.runs[0]["prompt"] and p.store.task("waiting")["resume_attempts"] == 0


# follow-ups

async def test_follow_up_continues_the_session_and_ends_ready(pipeline):
    p = pipeline
    p.add("done", status="ready", session_id="old-session", pr_url="https://github.com/o/r/pull/1", pr_state="open")
    task = await p.manager.follow_up("done", "Also handle empty input")
    assert task["status"] == "queued" and task["follow_up"] == "Also handle empty input"
    await p.settle()

    assert p.runs[0]["resume"] == "old-session" and "Also handle empty input" in p.runs[0]["prompt"]
    task = p.store.task("done")
    assert task["status"] == "ready" and task["follow_up"] is None
    assert task["pr_url"] == "https://github.com/o/r/pull/1"  # the same PR gets the new commits
    assert {"type": "user", "text": "Also handle empty input"} in p.store.events(task_id="done")


async def test_follow_up_starts_fresh_when_the_session_is_gone(pipeline, monkeypatch):
    from personal_agent import tasks as tasks_mod

    p = pipeline
    original = tasks_mod.run_agent

    async def lost_session(options, prompt, store, bus, kind, ref):
        if options.resume:
            p.runs.append({"task": ref, "resume": options.resume, "prompt": prompt})
            raise RuntimeError("No conversation found")
        async for event in original(options, prompt, store, bus, kind, ref):
            yield event

    monkeypatch.setattr(tasks_mod, "run_agent", lost_session)
    p.add("done", status="ready", session_id="gone")
    await p.manager.follow_up("done", "Rename the flag")
    await p.settle()
    fresh = p.runs[-1]
    assert fresh["resume"] is None and "the spec" in fresh["prompt"] and "Rename the flag" in fresh["prompt"]
    assert p.store.task("done")["status"] == "ready"


async def test_recover_resumes_a_follow_up_that_never_started(pipeline):
    p = pipeline
    p.add("done", status="queued", session_id="old-session", follow_up="Add a test")
    p.manager.recover()
    await p.settle()
    assert p.runs[0]["resume"] == "old-session" and "Add a test" in p.runs[0]["prompt"]


async def test_follow_up_refusals(pipeline):
    p = pipeline
    p.add("busy", status="implementing")
    p.add("gone", worktree=False, status="ready")
    p.add("merged", status="merged")
    p.add("ready", status="ready")
    with pytest.raises(RuntimeError, match="implementing"):
        await p.manager.follow_up("busy", "more")
    with pytest.raises(RuntimeError, match="merged"):
        await p.manager.follow_up("merged", "more")
    with pytest.raises(RuntimeError, match="no longer exists"):
        await p.manager.follow_up("gone", "more")
    with pytest.raises(RuntimeError, match="empty"):
        await p.manager.follow_up("ready", "  ")
    with pytest.raises(KeyError):
        await p.manager.follow_up("missing", "more")


# secret scanning

def test_find_leaks_reports_file_line_and_kind_of_added_lines_only():
    diff = "\n".join([
        "diff --git a/app/config.py b/app/config.py",
        "--- a/app/config.py",
        "+++ b/app/config.py",
        "@@ -3,0 +4,2 @@",
        f"+TOKEN = '{FAKE_GITHUB_TOKEN}'",
        "+-----BEGIN OPENSSH PRIVATE KEY-----",
        "@@ -10 +12 @@",
        f"-OLD = '{FAKE_GITHUB_TOKEN}'",  # removing a secret is fine
        "+REGION = 'us-east-1'",
        "diff --git a/new.env b/new.env",
        "--- /dev/null",
        "+++ b/new.env",
        "@@ -0,0 +1 @@",
        "+AWS_KEY=AKIA" + "ABCDEFGHIJKLMNOP",
    ])
    assert find_leaks(diff) == [
        Leak("app/config.py", 4, "GitHub token"),
        Leak("app/config.py", 5, "private key"),
        Leak("new.env", 1, "AWS access key"),
    ]
    assert str(find_leaks(diff)[0]) == "app/config.py:4 (GitHub token)"


@pytest.mark.parametrize("line", ["password = os.environ['PASSWORD']", "sk-short", "key = 'AKIA_not_a_key'",
                                  "see https://github.com/o/r/pull/7"])
def test_find_leaks_ignores_ordinary_code(line):
    assert find_leaks(f"+++ b/a.py\n@@ -0,0 +1 @@\n+{line}") == []


async def test_scan_covers_commits_and_staged_changes(tmp_path):
    import subprocess

    from personal_agent import gitops
    from personal_agent.secretscan import staged_leaks

    def sh(*args):
        subprocess.run(args, cwd=tmp_path, check=True, capture_output=True)

    sh("git", "init", "-q", "-b", "main")
    sh("git", "config", "user.email", "t@example.com")
    sh("git", "config", "user.name", "t")
    Path(tmp_path, "a.py").write_text("x = 1\n")
    sh("git", "add", ".")
    sh("git", "commit", "-qm", "init")
    base = await gitops.head_sha(tmp_path)
    Path(tmp_path, "committed.py").write_text(f"T = '{FAKE_GITHUB_TOKEN}'\n")
    sh("git", "add", ".")
    sh("git", "commit", "-qm", "the implementer committed it")
    Path(tmp_path, "staged.py").write_text("x = 2\nK = 'AKIA" + "ABCDEFGHIJKLMNOP'\n")
    sh("git", "add", ".")

    assert {(leak.path, leak.line) for leak in await staged_leaks(tmp_path, base)} == {
        ("committed.py", 1), ("staged.py", 2),
    }
