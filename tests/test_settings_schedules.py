"""Agent settings (user-level Claude settings, MCP servers) and scheduled tasks."""

from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from personal_agent.bus import Bus
from personal_agent.config import Access, AgentSettings, Config, Repo
from personal_agent.cron import Cron
from personal_agent.guards import check_tool_use
from personal_agent.scheduler import CATCH_UP, Scheduler
from personal_agent.store import Store

MONDAY_9AM = datetime(2026, 12, 7, 9, 0)  # a Monday


# cron

def test_cron_fields():
    cron = Cron.parse("*/15 9-17 * * 1-5")
    assert cron.matches(MONDAY_9AM) and cron.matches(MONDAY_9AM.replace(minute=45, hour=17))
    assert not cron.matches(MONDAY_9AM.replace(minute=10))
    assert not cron.matches(MONDAY_9AM.replace(hour=18))
    assert not cron.matches(MONDAY_9AM + timedelta(days=5))  # Saturday
    sunday = datetime(2026, 12, 6)
    assert Cron.parse("0 0 * * 0").matches(sunday) and Cron.parse("0 0 * * 7").matches(sunday)
    assert Cron.parse("0 9 1,15 * *").matches(datetime(2026, 12, 15, 9))


def test_cron_day_of_month_or_weekday_like_cron():
    cron = Cron.parse("0 9 1 * 1")  # the 1st, or any Monday
    assert cron.matches(MONDAY_9AM) and cron.matches(datetime(2026, 12, 1, 9))
    assert not cron.matches(datetime(2026, 12, 2, 9))


@pytest.mark.parametrize("bad", ["* * * *", "60 * * * *", "* 24 * * *", "5-1 * * * *", "*/0 * * * *", "x * * * *"])
def test_cron_rejects_bad_expressions(bad):
    with pytest.raises(ValueError):
        Cron.parse(bad)


def test_cron_last_and_next_due():
    cron = Cron.parse("0 9 * * 1")  # Mondays 9:00
    later = MONDAY_9AM + timedelta(days=2, hours=3, seconds=30)
    assert cron.last_due(later, timedelta(days=7)) == MONDAY_9AM
    assert cron.last_due(later, timedelta(days=1)) is None
    assert cron.next_due(later) == MONDAY_9AM + timedelta(days=7)
    assert cron.next_due(MONDAY_9AM) == MONDAY_9AM + timedelta(days=7)  # strictly after


# scheduler

@pytest.fixture
def scheduler(tmp_path):
    store = Store(tmp_path / "t.db")
    config = Config(repos=[Repo(name="r", path=tmp_path, access=Access.WRITE)], schedules=[
        {"name": "deps", "cron": "0 9 * * 1", "repo": "r", "spec": "Update dependencies"},
        {"name": "audit", "cron": "30 9 * * 1", "repo": "r", "spec": "Audit", "attempts": 2},
    ])
    started: list[tuple] = []
    failing: set[str] = set()

    class Tasks:
        async def create_attempts(self, repo, title, spec, conversation_id, attempts):
            if title in failing:
                raise RuntimeError("repo has no commits")
            started.append((title, spec, attempts))
            return [{"id": f"t{len(started)}"}]

    return SimpleNamespace(scheduler=Scheduler(config, store, Bus(), Tasks()), store=store, started=started,
                           failing=failing)


async def test_a_new_schedule_waits_for_its_next_time(scheduler):
    s = scheduler
    await s.scheduler.tick(MONDAY_9AM + timedelta(minutes=45))  # both are already due today
    assert s.started == []
    await s.scheduler.tick(MONDAY_9AM + timedelta(days=7))
    assert s.started == [("deps", "Update dependencies", 1)]


async def test_each_due_time_runs_once_and_missed_ones_catch_up_once(scheduler):
    s = scheduler
    await s.scheduler.tick(MONDAY_9AM - timedelta(days=1))  # first sight of the schedules
    await s.scheduler.tick(MONDAY_9AM)
    await s.scheduler.tick(MONDAY_9AM + timedelta(seconds=40))
    assert s.started == [("deps", "Update dependencies", 1)]
    # The server was off at 9:30; it starts at noon and catches up once.
    await s.scheduler.tick(MONDAY_9AM + timedelta(hours=3))
    await s.scheduler.tick(MONDAY_9AM + timedelta(hours=3, minutes=1))
    assert [t[0] for t in s.started] == ["deps", "audit"] and s.started[1][2] == 2


async def test_runs_missed_for_too_long_are_skipped(scheduler):
    s = scheduler
    await s.scheduler.tick(MONDAY_9AM - timedelta(days=1))
    # Off for over a week: of the due times missed, only the latest of each schedule runs, once.
    await s.scheduler.tick(MONDAY_9AM + CATCH_UP + timedelta(days=1, hours=1))
    assert [t[0] for t in s.started] == ["deps", "audit"]


async def test_one_failing_schedule_does_not_stop_the_others(scheduler):
    s = scheduler
    s.failing.add("deps")
    await s.scheduler.tick(MONDAY_9AM - timedelta(days=1))
    await s.scheduler.tick(MONDAY_9AM + timedelta(hours=1))
    assert [t[0] for t in s.started] == ["audit"]
    await s.scheduler.tick(MONDAY_9AM + timedelta(hours=2))
    assert [t[0] for t in s.started] == ["audit"]  # not retried every minute; next week it tries again


def test_schedule_status(scheduler):
    status = scheduler.scheduler.status(MONDAY_9AM + timedelta(minutes=10))
    assert [(s["name"], s["last_run"]) for s in status] == [("deps", None), ("audit", None)]
    assert status[0]["next_run"] == (MONDAY_9AM + timedelta(days=7)).timestamp()
    assert status[1]["next_run"] == (MONDAY_9AM + timedelta(minutes=30)).timestamp()


@pytest.mark.parametrize("schedules, error", [
    ([{"name": "x", "cron": "0 9 * * 1", "repo": "nope", "spec": "s"}], "unknown repo"),
    ([{"name": "x", "cron": "0 9 * *", "repo": "r", "spec": "s"}] , "5 fields"),
    ([{"name": "x", "cron": "0 9 * * 1", "repo": "r", "spec": "s"}] * 2, "two schedules"),
    ([{"name": "x", "cron": "0 9 * * 1", "repo": "r", "spec": "s", "attempts": 4}], "less than or equal"),
])
def test_bad_schedules_are_config_errors(tmp_path, schedules, error):
    with pytest.raises(ValidationError, match=error):
        Config(repos=[Repo(name="r", path=tmp_path)], schedules=schedules)


# agent settings

def test_user_settings_are_opt_in():
    assert AgentSettings().setting_sources == ["project"]
    assert AgentSettings(user_settings=True).setting_sources == ["user", "project"]
    with pytest.raises(ValidationError, match="taken"):
        AgentSettings(mcp_servers={"workspace": {"command": "x"}})


def test_outside_mcp_tools_ask_per_server_but_the_apps_own_do_not(tmp_path):
    roots = [Repo(name="r", path=tmp_path, access=Access.WRITE)]
    decision = check_tool_use("mcp__github__create_issue", {"title": "x"}, roots, tmp_path)
    assert decision.action == "ask" and decision.reason == "use the github MCP server" and not decision.always_ask
    assert check_tool_use("mcp__workspace__start_task", {"repo": "r"}, roots, tmp_path) is None


def test_agent_mode_chats_get_the_configured_mcp_servers(tmp_path):
    from personal_agent.chat import ChatManager
    from personal_agent.checkpoints import Checkpoints

    store = Store(tmp_path / "t.db")
    servers = {"db": {"command": "uvx", "args": ["db-mcp"]}}
    config = Config(workspace=tmp_path, repos=[Repo(name="r", path=tmp_path)],
                    agents={"mcp_servers": servers, "user_settings": True})
    manager = ChatManager(config, store, Bus(), None, Checkpoints(store))
    agent = manager._options(store.create_conversation(None, "agent"))
    assert agent.mcp_servers["db"] == servers["db"] and "workspace" in agent.mcp_servers
    assert "mcp__db" in agent.allowed_tools and agent.setting_sources == ["user", "project"]
    chat = manager._options(store.create_conversation(None, "chat"))
    assert "db" not in (chat.mcp_servers or {})  # Chat mode stays read-only
