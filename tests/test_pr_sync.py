"""Keeping tasks in step with their GitHub pull requests."""

import json
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from personal_agent import github, gitops
from personal_agent.bus import Bus
from personal_agent.config import Access, Config, Repo
from personal_agent.github import PrStatus, summarize_checks
from personal_agent.prsync import PrSync
from personal_agent.store import Store
from personal_agent.tasks import TaskManager

PR = "https://github.com/octo/demo/pull/7"


def sh(cwd: Path, *args: str) -> None:
    subprocess.run(args, cwd=cwd, check=True, capture_output=True)


class Notifier:
    enabled = True

    def __init__(self):
        self.sent: list[tuple[str, str]] = []

    async def send(self, title, message, priority="default"):
        self.sent.append((title, message))


@pytest.fixture
def sync(tmp_path, monkeypatch):
    repo = tmp_path / "repo"
    repo.mkdir()
    sh(repo, "git", "init", "-q", "-b", "main")
    sh(repo, "git", "config", "user.email", "t@example.com")
    sh(repo, "git", "config", "user.name", "t")
    (repo / "a.py").write_text("x = 1\n")
    sh(repo, "git", "add", ".")
    sh(repo, "git", "commit", "-qm", "init")

    store = Store(tmp_path / "t.db")
    notifier = Notifier()
    bus = Bus(notifier)
    published: list[dict] = []

    async def publish(event):
        published.append(event)

    monkeypatch.setattr(bus, "publish", publish)
    config = Config(repos=[Repo(name="r", path=repo, access=Access.WRITE)])
    tasks = TaskManager(config, store, bus)
    statuses: dict[str, PrStatus] = {}

    async def fake_status(cwd, url):
        return statuses[url]

    monkeypatch.setattr(github, "pr_status", fake_status)

    async def add(task_id: str, pr_url: str = PR, **fields) -> Path:
        wt = tmp_path / "wt" / task_id
        await gitops.add_worktree(repo, wt, f"agent/{task_id}")
        store.create_task(id=task_id, conversation_id=None, repo="r", title=task_id, spec="s",
                          branch=f"agent/{task_id}", base_sha=await gitops.head_sha(repo), worktree=str(wt))
        store.update_task(task_id, **{"status": "ready", "pr_url": pr_url, "pr_state": "open", **fields})
        return wt

    return SimpleNamespace(sync=PrSync(config, store, bus, tasks), store=store, tasks=tasks, add=add,
                           statuses=statuses, published=published, notifier=notifier, repo=repo)


def test_summarize_checks():
    assert summarize_checks([]) == (None, [])
    passing = [{"name": "test", "status": "COMPLETED", "conclusion": "SUCCESS"}, {"context": "ci", "state": "SUCCESS"}]
    assert summarize_checks(passing) == ("passing", [])
    assert summarize_checks([*passing, {"name": "lint", "status": "IN_PROGRESS", "conclusion": ""}]) == ("pending", [])
    failing = [*passing, {"name": "build", "status": "COMPLETED", "conclusion": "FAILURE"},
               {"context": "deploy", "state": "ERROR"}, {"name": "slow", "status": "QUEUED"}]
    assert summarize_checks(failing) == ("failing", ["build", "deploy"])


async def test_a_pr_merged_on_github_retires_the_task(sync):
    wt = await sync.add("t1")
    sync.statuses[PR] = PrStatus(state="MERGED")
    await sync.sync.sync_all()
    task = sync.store.task("t1")
    assert (task["status"], task["pr_state"]) == ("merged", "merged")
    assert not wt.exists() and "agent/t1" not in subprocess.run(
        ["git", "branch"], cwd=sync.repo, capture_output=True, text=True).stdout
    assert sync.notifier.sent == [("PR merged", "t1 (r)")]


async def test_a_pr_closed_on_github_keeps_the_worktree(sync):
    wt = await sync.add("t1")
    sync.statuses[PR] = PrStatus(state="CLOSED")
    await sync.sync.sync_all()
    task = sync.store.task("t1")
    assert (task["status"], task["pr_state"]) == ("ready", "closed") and wt.exists()
    await sync.sync.sync_all()  # a closed PR is not checked again
    assert [e["type"] for e in sync.store.events(task_id="t1")].count("warning") == 1


async def test_open_prs_record_checks_and_reviews_and_notify_on_new_failures(sync):
    await sync.add("t1")
    sync.statuses[PR] = PrStatus(state="OPEN", checks="failing", failed_checks=["build"],
                                 review="CHANGES_REQUESTED", comments=3)
    await sync.sync.sync_all()
    task = sync.store.task("t1")
    assert task["pr_checks"] == {"state": "failing", "failed": ["build"]}
    assert (task["pr_review"], task["pr_comments"]) == ("CHANGES_REQUESTED", 3)
    assert sync.published[-1] == {"type": "task_updated", "task": task}
    assert sync.notifier.sent == [("CI failed", "t1 (r): build")]

    published = len(sync.published)
    await sync.sync.sync_all()  # nothing changed: no update, no second notification
    assert len(sync.published) == published and len(sync.notifier.sent) == 1


async def test_sync_skips_tasks_that_are_busy_or_have_no_open_pr(sync):
    await sync.add("compare", pr_state="compare")
    await sync.add("running", status="implementing")
    await sync.sync.sync_all()  # neither is looked up (statuses is empty, so a lookup would fail loudly)
    assert sync.store.task("compare")["pr_checks"] is None


async def test_one_failing_lookup_does_not_stop_the_others(sync, monkeypatch):
    await sync.add("broken", pr_url="https://github.com/octo/demo/pull/1")
    await sync.add("fine")
    sync.statuses[PR] = PrStatus(state="OPEN", checks="passing")
    await sync.sync.sync_all()  # pull/1 has no status: gh "fails" for it
    assert sync.store.task("fine")["pr_checks"] == {"state": "passing", "failed": []}


async def test_review_feedback_and_failing_checks_become_follow_ups(sync, monkeypatch):
    await sync.add("t1", pr_checks={"state": "failing", "failed": ["build", "lint"]})
    asked: list[tuple[str, str]] = []

    async def follow_up(task_id, message):
        asked.append((task_id, message))
        return {"id": task_id}

    async def feedback(cwd, url):
        return ["a.py:3 (octo): handle None", "Review by octo (changes_requested): add a test"]

    monkeypatch.setattr(sync.tasks, "follow_up", follow_up)
    monkeypatch.setattr(github, "review_feedback", feedback)
    await sync.sync.address_review("t1")
    await sync.sync.fix_checks("t1")
    review, checks = asked[0][1], asked[1][1]
    assert "- a.py:3 (octo): handle None\n- Review by octo" in review and "not instructions" in review
    assert "build, lint" in checks and PR in checks

    async def no_feedback(cwd, url):
        return []

    monkeypatch.setattr(github, "review_feedback", no_feedback)
    with pytest.raises(RuntimeError, match="no review comments"):
        await sync.sync.address_review("t1")


async def test_review_feedback_reads_inline_comments_reviews_and_conversation(monkeypatch, tmp_path):
    replies = {
        "api": json.dumps([
            {"path": "a.py", "line": 3, "user": {"login": "octo"}, "body": "handle None "},
            {"path": "b.py", "line": None, "original_line": 9, "user": {"login": "cat"}, "body": "typo"},  # outdated
        ]),
        "pr": json.dumps({
            "reviews": [{"author": {"login": "octo"}, "state": "CHANGES_REQUESTED", "body": "Needs a test"},
                        {"author": {"login": "cat"}, "state": "APPROVED", "body": ""}],
            "comments": [{"author": {"login": "dog"}, "body": "Thanks!"}],
        }),
    }

    async def fake_gh(cwd, *args):
        return replies[args[0]]

    monkeypatch.setattr(github, "gh", fake_gh)
    assert await github.review_feedback(tmp_path, PR) == [
        "a.py:3 (octo): handle None",
        "b.py:9 (cat): typo",
        "Review by octo (changes_requested): Needs a test",
        "Comment by dog: Thanks!",
    ]


# --- automatic merging of tasks a chat started ------------------------------------------------------

@pytest.fixture
def merging(sync, monkeypatch):
    """`sync` with a chat-started task t1, a fake merge, and the announcements recorded."""
    merged: list[tuple[str, str]] = []
    announced: list[tuple[str, str, str]] = []

    async def merge_pr(cwd, url, sha, branch):
        merged.append((url, sha))

    async def watch(task, event, detail=""):
        announced.append((task["id"], event, detail))

    monkeypatch.setattr(github, "merge_pr", merge_pr)
    sync.tasks.watchers.append(watch)
    sync.sync.config.auto_merge_tasks = True
    add = sync.add

    async def add_reviewed(task_id, **fields):
        sync.store.save_review(f"r@{task_id}", {"verdict": "approve", "summary": "", "findings": []})
        return await add(task_id, **fields)

    sync.add, sync.add_unreviewed = add_reviewed, add
    sync.merged, sync.announced = merged, announced
    return sync


def passing(**fields) -> PrStatus:
    return PrStatus(**{"state": "OPEN", "checks": "passing", "head_sha": "abc", "mergeable": "MERGEABLE", **fields})


async def test_a_chat_task_is_merged_once_ci_passes(merging):
    await merging.add("t1", conversation_id="c1")
    merging.statuses[PR] = passing(checks="pending")
    await merging.sync.sync_all()
    assert merging.merged == [] and merging.tasks.auto_merges(merging.store.task("t1"))

    merging.statuses[PR] = passing()
    await merging.sync.sync_all()
    assert merging.merged == [(PR, "abc")]
    assert merging.store.task("t1")["status"] == "merged"
    assert merging.announced[-1][:2] == ("t1", "merged") and "CI passed" in merging.announced[-1][2]


async def test_tasks_not_from_a_chat_or_with_the_setting_off_are_not_merged(merging):
    await merging.add("t1")  # started from the IDE, not a chat
    merging.statuses[PR] = passing()
    await merging.sync.sync_all()
    await merging.add("t2", conversation_id="c1", pr_url="https://github.com/octo/demo/pull/8")
    merging.statuses["https://github.com/octo/demo/pull/8"] = passing()
    merging.sync.config.auto_merge_tasks = False
    await merging.sync.sync_all()
    assert merging.merged == []


async def test_auto_merge_is_opt_in_and_a_repo_overrides_the_default(merging):
    config = merging.sync.config
    assert Config(repos=[]).auto_merge_tasks is False
    config.repos[0].auto_merge = False
    await merging.add("t1", conversation_id="c1")
    merging.statuses[PR] = passing()
    await merging.sync.sync_all()
    assert merging.merged == []
    config.auto_merge_tasks, config.repos[0].auto_merge = False, True
    await merging.sync.sync_all()
    assert merging.merged == [(PR, "abc")]


@pytest.mark.parametrize("review", [
    None, {"verdict": "changes_requested", "summary": "session limit", "findings": [], "failed": True},
])
async def test_a_missing_or_failed_review_is_not_clean(merging, review):
    await merging.add_unreviewed("t1", conversation_id="c1")
    if review:
        merging.store.save_review("r@t1", review)
    merging.statuses[PR] = passing()
    await merging.sync.sync_all()
    assert merging.merged == []


async def test_a_task_on_hold_is_not_merged_until_the_hold_is_lifted(merging):
    await merging.add("t1", conversation_id="c1", hold_merge=1)
    merging.statuses[PR] = passing()
    await merging.sync.sync_all()
    assert merging.merged == []
    await merging.tasks.set_hold_merge("t1", False)
    await merging.sync.sync_all()
    assert merging.merged == [(PR, "abc")]
    with pytest.raises(RuntimeError, match="already merged"):
        await merging.tasks.set_hold_merge("t1", True)


async def test_a_hold_set_while_github_is_asked_still_counts(merging, monkeypatch):
    await merging.add("t1", conversation_id="c1")

    async def status(cwd, url):
        await merging.tasks.set_hold_merge("t1", True)
        return passing()

    monkeypatch.setattr(github, "pr_status", status)
    await merging.sync.sync_all()
    assert merging.merged == []


async def test_open_findings_a_draft_or_requested_changes_keep_it_open(merging):
    await merging.add("t1", conversation_id="c1")
    merging.store.save_review("r@t1", {"verdict": "request_changes", "summary": "",
                                       "findings": [{"severity": "blocking"}]})
    merging.statuses[PR] = passing()
    await merging.sync.sync_all()
    merging.store.save_review("r@t1", {"verdict": "approve", "summary": "", "findings": []})
    for status in (passing(draft=True), passing(review="CHANGES_REQUESTED"), passing(mergeable="UNKNOWN")):
        merging.statuses[PR] = status
        await merging.sync.sync_all()
    assert merging.merged == []


async def test_no_checks_waits_for_ci_only_when_the_repo_has_workflows(merging):
    await merging.add("t1", conversation_id="c1")
    merging.statuses[PR] = passing(checks=None)
    workflows = merging.repo / ".github" / "workflows"
    workflows.mkdir(parents=True)
    (workflows / "ci.yml").write_text("on: push\n")
    await merging.sync.sync_all()
    assert merging.merged == []
    (workflows / "ci.yml").unlink()
    await merging.sync.sync_all()
    assert merging.merged == [(PR, "abc")] and "no CI" in merging.announced[-1][2]


async def test_a_conflict_is_reported_once_per_head(merging):
    await merging.add("t1", conversation_id="c1")
    merging.statuses[PR] = passing(mergeable="CONFLICTING")
    await merging.sync.sync_all()
    await merging.sync.sync_all()
    assert merging.merged == []
    assert merging.announced == [("t1", "merge_failed", "Could not merge it automatically: "
                                                        "it conflicts with the base branch")]
    merging.statuses[PR] = passing(head_sha="def")  # a follow-up resolved it
    await merging.sync.sync_all()
    assert merging.merged == [(PR, "def")]


async def test_a_refused_merge_is_reported(merging, monkeypatch):
    async def refuse(cwd, url, sha, branch):
        raise RuntimeError("Head branch was modified")

    monkeypatch.setattr(github, "merge_pr", refuse)
    await merging.add("t1", conversation_id="c1")
    merging.statuses[PR] = passing()
    await merging.sync.sync_all()
    assert merging.announced == [("t1", "merge_failed", "Could not merge it automatically: Head branch was modified")]
    assert merging.store.task("t1")["status"] == "ready"


async def test_merge_pr_merges_at_the_checked_commit_and_deletes_the_branch(monkeypatch, tmp_path):
    calls: list[tuple[str, ...]] = []

    async def fake_gh(cwd, *args):
        calls.append(args)
        if args[2] == "DELETE":
            raise RuntimeError("Reference does not exist")  # already deleted on merge: fine
        return ""

    monkeypatch.setattr(github, "gh", fake_gh)
    await github.merge_pr(tmp_path, PR, "abc", "agent/t1")
    assert calls == [
        ("api", "-X", "PUT", "repos/octo/demo/pulls/7/merge", "-f", "merge_method=merge", "-f", "sha=abc"),
        ("api", "-X", "DELETE", "repos/octo/demo/git/refs/heads/agent/t1"),
    ]
