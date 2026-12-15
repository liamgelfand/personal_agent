"""Best-of-N: independent attempts at one task, judged once they have all finished."""

import asyncio
from types import SimpleNamespace

import pytest

from personal_agent import judge
from personal_agent.bus import Bus
from personal_agent.config import Access, Config, Repo
from personal_agent.store import Store


@pytest.fixture
def attempts(tmp_path, monkeypatch):
    """A TaskManager with fake agents: implementers succeed (or fail, per task), reviews approve, the
    judge's choice is scripted, and finish steps are recorded instead of pushing."""
    from personal_agent import tasks as tasks_mod

    failing: set[str] = set()
    judged: list[list[str]] = []
    finished: list[str] = []
    choice: dict[str, str] = {}

    async def fake_run_agent(options, prompt, store, bus, kind, ref):
        if ref in failing:
            yield {"type": "result", "is_error": True, "errors": ["it broke"], "session_id": "s"}
            return
        yield {"type": "text", "agent": "main", "text": "done"}
        yield {"type": "result", "is_error": False, "errors": None, "session_id": f"s-{ref}"}

    async def approve(ws, config, store, bus, stats=None, tiered=False):
        review = {"verdict": "approve", "summary": "ok", "findings": []}
        store.save_review(ws.key, review)
        return review

    async def fake_judge(config, store, bus, group_id, ready):
        judged.append([t["id"] for t in ready])
        return {"winner": choice.get("winner", ready[-1]["id"]), "summary": "It is simpler.", "ranking": []}

    monkeypatch.setattr(tasks_mod, "run_agent", fake_run_agent)
    monkeypatch.setattr(tasks_mod, "review_workspace", approve)
    monkeypatch.setattr(judge, "judge_attempts", fake_judge)
    store = Store(tmp_path / "t.db")
    manager = tasks_mod.TaskManager(Config(repos=[Repo(name="r", path=tmp_path, access=Access.WRITE)]), store, Bus())

    async def fake_finish(task_id):
        finished.append(task_id)
        return {}

    monkeypatch.setattr(manager, "_finish", fake_finish)

    def add_group(group_id: str, count: int) -> list[str]:
        ids = []
        for n in range(1, count + 1):
            task_id = f"{group_id}-{n}"
            (tmp_path / "wt" / task_id).mkdir(parents=True)
            store.create_task(id=task_id, conversation_id=None, repo="r", title="t", spec="s",
                              branch=f"agent/{task_id}", base_sha="abc", worktree=str(tmp_path / "wt" / task_id),
                              group_id=group_id, attempt=n)
            ids.append(task_id)
        return ids

    async def run(*task_ids: str) -> None:
        for task_id in task_ids:
            manager.running[task_id] = asyncio.create_task(manager._pipeline(task_id))
        await asyncio.gather(*manager.running.values())
        await asyncio.gather(*manager.judging)

    return SimpleNamespace(manager=manager, store=store, add_group=add_group, run=run, failing=failing,
                           judged=judged, finished=finished, choice=choice)


async def test_the_judge_waits_for_every_attempt_then_only_the_winner_is_finished(attempts):
    a = attempts
    first, second = a.add_group("g", 2)
    a.choice["winner"] = first
    await a.run(first)
    assert a.judged == [] and a.finished == []  # the other attempt hasn't run yet
    assert "Waiting for the other attempts" in a.store.events(task_id=first)[-1]["text"]

    await a.run(second)
    assert a.judged == [[first, second]] and a.finished == [first]
    assert (a.store.task(first)["chosen"], a.store.task(second)["chosen"]) == (1, 0)
    assert a.store.events(task_id=first)[-1]["text"] == "This attempt was chosen. It is simpler."
    assert a.store.events(task_id=second)[-1]["text"] == "Attempt 1 was chosen. It is simpler."


async def test_a_group_is_judged_once(attempts):
    a = attempts
    ids = a.add_group("g", 2)
    await a.run(*ids)
    await a.manager.judge_if_complete("g")
    assert len(a.judged) == 1 and len(a.finished) == 1


async def test_with_one_attempt_left_standing_it_wins_without_a_judge(attempts):
    a = attempts
    ok, broken = a.add_group("g", 2)
    a.failing.add(broken)
    await a.run(ok, broken)
    assert a.judged == [] and a.finished == [ok]
    assert a.store.task(ok)["chosen"] == 1 and a.store.task(broken)["status"] == "failed"


async def test_when_every_attempt_fails_nothing_is_finished(attempts):
    a = attempts
    ids = a.add_group("g", 2)
    a.failing.update(ids)
    await a.run(*ids)
    assert a.finished == [] and [a.store.task(t)["chosen"] for t in ids] == [0, 0]


async def test_a_follow_up_on_the_winner_finishes_normally(attempts):
    a = attempts
    first, second = a.add_group("g", 2)
    a.choice["winner"] = first
    await a.run(first, second)
    await a.manager.follow_up(first, "one more thing")
    await asyncio.gather(*a.manager.running.values())
    assert a.finished == [first, first] and len(a.judged) == 1


async def test_recover_judges_groups_that_finished_unjudged(attempts):
    a = attempts
    ids = a.add_group("g", 2)
    for task_id in ids:
        a.store.update_task(task_id, status="ready")
    a.manager.recover()
    await asyncio.gather(*a.manager.judging)
    assert a.judged == [ids]


async def test_attempt_count_is_limited(attempts):
    with pytest.raises(ValueError, match="between 1 and 3"):
        await attempts.manager.create_attempts("r", "t", "s", None, 4)


def test_fallback_winner_prefers_fewer_open_findings():
    tasks = [{"id": "a", "attempt": 1}, {"id": "b", "attempt": 2}, {"id": "c", "attempt": 3}]
    finding = {"severity": "blocking"}
    reviews = {"a": {"findings": [finding, finding]}, "b": {"findings": [{"severity": "nit"}]}, "c": None}
    assert judge.fallback_winner(tasks, reviews) == "b"  # nits don't count; ties go to the earlier attempt


async def test_judge_without_a_usable_verdict_falls_back(monkeypatch, tmp_path):
    async def no_verdict(options, prompt, store, bus, kind, ref):
        yield {"type": "result", "is_error": False, "structured_output": {"winner": "nonsense"}}

    monkeypatch.setattr(judge, "run_agent", no_verdict)
    store = Store(tmp_path / "t.db")
    store.save_review("r@b", {"findings": []})
    store.save_review("r@a", {"findings": [{"severity": "should_fix"}]})
    tasks = [{"id": "a", "attempt": 1, "repo": "r", "spec": "s", "base_sha": "abc", "worktree": "x"},
             {"id": "b", "attempt": 2, "repo": "r", "spec": "s", "base_sha": "abc", "worktree": "y"}]
    verdict = await judge.judge_attempts(Config(), store, Bus(), "g", tasks)
    assert verdict["winner"] == "b" and "no usable verdict" in verdict["summary"]
