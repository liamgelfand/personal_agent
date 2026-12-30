"""Usage tracking: each run's own cost and tokens, plan limit readings, and the usage reports."""

import json
import sqlite3
import time

import pytest

from personal_agent.config import Config
from personal_agent.runner import run_cost, run_tokens
from personal_agent.store import Store, _split_session_costs


def test_a_resumed_run_costs_only_its_own_share():
    # Claude Code reports a session's running total, earlier runs included.
    assert run_cost(2.25, 2.20) == pytest.approx(0.05)
    assert run_cost(0.5, None) == 0.5  # a fresh session: the total is the run's own
    assert run_cost(0.3, 2.2) == 0.3  # a total below the last one: not the same running total
    assert run_cost(None, 1.0) is None


def test_tokens_keep_cache_writes_and_reads_apart():
    usage = {"input_tokens": 4, "cache_creation_input_tokens": 120_000, "cache_read_input_tokens": 5_000,
             "output_tokens": 300}
    assert run_tokens(usage) == {"input_tokens": 4, "cache_write_tokens": 120_000, "cache_read_tokens": 5_000,
                                 "output_tokens": 300}
    assert run_tokens(None) is None


def test_runs_record_usage_and_resumed_sessions_find_their_total(tmp_path):
    store = Store(tmp_path / "t.db")
    run = store.start_run("chat", "c1")
    store.finish_run(run, 3, 2.2, False, session_id="s1", session_cost=2.2, model="claude-sonnet-5-5",
                     input_tokens=2, cache_write_tokens=100, cache_read_tokens=1000, output_tokens=50, limit_5h=0.1,
                     not_a_column="ignored")
    assert store.session_cost("s1") == 2.2 and store.session_cost("other") is None
    total = store.usage_total(0)
    assert (total["runs"], total["cache_write_tokens"], total["output_tokens"]) == (1, 100, 50)
    assert store.usage_groups(0, "model")[0]["key"] == "claude-sonnet-5-5"
    with pytest.raises(ValueError):
        store.usage_groups(0, "payload; DROP TABLE runs")


def test_task_usage_adds_the_reviews_of_its_worktree(tmp_path):
    store = Store(tmp_path / "t.db")
    runs = (("task", "t1", 2.0), ("review", "repo@t1", 0.5), ("review", "repo", 9.0), ("chat", "t1", 7))
    for kind, ref, cost in runs:
        store.finish_run(store.start_run(kind, ref), 1, cost, False, model="claude-opus-5-5")
    usage = store.task_usage()
    assert set(usage) == {"t1"}
    assert (usage["t1"]["cost_usd"], usage["t1"]["runs"], usage["t1"]["reviews"]) == (2.5, 2, 1)


def test_limit_per_dollar_compares_each_windows_rise_with_what_ran_in_it(tmp_path):
    store = Store(tmp_path / "t.db")
    now = time.time()
    # A reading with every model call: the run ends only after the last one, past every pair of neighbours.
    readings = [(now - 1000 + i * 10, 0.10 + i * 0.01, 1) for i in range(21)]  # 0.10 -> 0.30 in window 1
    readings += [(now - 600, 0.05, 2), (now - 500, 0.15, 2)]  # window 2: +0.10
    store.db.executemany(
        "INSERT INTO limit_readings (ts, window, utilization, resets_at) VALUES (?, 'five_hour', ?, ?)", readings
    )
    runs = [(now - 1000, now - 770, 4.0),  # ends 30s after window 1's last reading: counted there
            (now - 700, now - 550, 1.0),  # ends in window 2
            (now - 5000, now - 4000, 50.0)]  # before any reading
    store.db.executemany("INSERT INTO runs (kind, started_at, ended_at, cost_usd) VALUES ('task', ?, ?, ?)", runs)
    assert store.limit_per_dollar(now - 3600) == pytest.approx((0.20 + 0.10) / 5.0)
    assert Store(tmp_path / "empty.db").limit_per_dollar(0) is None


def test_unit_costs_price_each_models_weighted_tokens(tmp_path):
    store = Store(tmp_path / "t.db")
    run = store.start_run("task", "t1")
    store.finish_run(run, 3, 2.0, False, model="m", input_tokens=100_000, cache_write_tokens=50_000,
                     cache_read_tokens=1_000_000, output_tokens=40_000)
    store.finish_run(store.start_run("task", "t2"), 1, 1.0, False)  # no tokens: left out
    assert store.unit_costs() == {"m": pytest.approx(2.0 / (100_000 + 100_000 + 100_000 + 200_000))}


def test_live_usage_estimates_a_run_while_it_goes():
    from personal_agent.runner import LiveUsage

    live = LiveUsage({"m": 1e-6}, per_dollar=0.08)
    live.add("msg1", "m", {"input_tokens": 1000, "output_tokens": 10})
    live.add("msg1", "m", {"input_tokens": 1000, "output_tokens": 200})  # the same call again: last one counts
    live.add("msg2", "m", {"input_tokens": 0, "cache_read_input_tokens": 10_000, "output_tokens": 0})
    snap = live.snapshot()
    assert snap["tokens"] == {"input_tokens": 1000, "cache_write_tokens": 0, "cache_read_tokens": 10_000,
                              "output_tokens": 200}
    assert snap["calls"] == 2
    assert snap["cost_usd"] == pytest.approx((1000 + 1000 + 1000) * 1e-6)
    assert snap["limit_share"] == pytest.approx(snap["cost_usd"] * 0.08)
    live.add("msg3", "new-model", {"input_tokens": 5})  # no price known yet: tokens only
    assert live.snapshot()["cost_usd"] is None and live.snapshot()["limit_share"] is None
    assert live.due() and not live.due()  # throttled


def test_limit_readings_are_kept(tmp_path):
    store = Store(tmp_path / "t.db")
    store.add_limit_readings({"five_hour": {"utilization": 0.4, "resetsAt": 5}, "seven_day": {"utilization": 0.1},
                              "junk": "x"})
    rows = store.db.execute("SELECT window, utilization FROM limit_readings ORDER BY window").fetchall()
    assert [tuple(r) for r in rows] == [("five_hour", 0.4), ("seven_day", 0.1)]


def test_migration_splits_running_totals_into_each_runs_share(tmp_path):
    db = sqlite3.connect(tmp_path / "t.db")
    db.row_factory = sqlite3.Row
    Store(tmp_path / "t.db")  # create the schema
    events = [
        ("c1", {"type": "user", "text": "a", "session_id": None}, 100),
        ("c1", {"type": "result", "cost_usd": 2.0}, 110),
        ("c1", {"type": "user", "text": "b", "session_id": "s"}, 200),
        ("c1", {"type": "result", "cost_usd": 2.3}, 210),
        ("c1", {"type": "compacted", "text": "summary"}, 300),
        ("c1", {"type": "user", "text": "c", "session_id": None}, 400),
        ("c1", {"type": "result", "cost_usd": 0.4}, 410),
    ]
    for conv, payload, ts in events:
        db.execute(
            "INSERT INTO events (conversation_id, ts, payload) VALUES (?, ?, ?)", (conv, ts, json.dumps(payload))
        )
    runs = [("chat", "c1", 100, 110, 2.0), ("chat", "c1", 200, 210, 2.3), ("chat", "c1", 400, 410, 0.4),
            ("task", "t1", 1, 2, 3.9), ("task", "t1", 3, 4, 6.6), ("task", "t2", 1, 2, 0.0), ("task", "t2", 3, 4, 2.1)]
    db.executemany("INSERT INTO runs (kind, ref, started_at, ended_at, cost_usd) VALUES (?, ?, ?, ?, ?)", runs)
    _split_session_costs(db)
    results = [json.loads(r["payload"]) for r in db.execute(
        "SELECT payload FROM events WHERE json_extract(payload, '$.type') = 'result' ORDER BY id")]
    assert [round(r["cost_usd"], 2) for r in results] == [2.0, 0.3, 0.4]
    assert results[1]["session_cost_usd"] == 2.3
    costs = [round(r["cost_usd"], 2) for r in db.execute("SELECT cost_usd FROM runs ORDER BY id")]
    assert costs == [2.0, 0.3, 0.4, 3.9, 2.7, 0.0, 2.1]


def test_usage_report_names_what_used_it(tmp_path, monkeypatch):
    from personal_agent import services
    from personal_agent.routes import access

    store = Store(tmp_path / "t.db")
    monkeypatch.setattr(services, "store", store)
    monkeypatch.setattr(services, "config", Config())
    monkeypatch.setattr(services.bus, "rate_limits", {"five_hour": {"utilization": 0.5, "resetsAt": 1, "status": "ok"}})
    conv = store.create_conversation(None, title="Plan the redesign")
    store.finish_run(store.start_run("chat", conv["id"]), 2, 1.5, False, output_tokens=10)
    store.finish_run(store.start_run("review", "repo"), 2, 0.5, False)
    report = access.usage()
    top = report["periods"]["5h"]["top"]
    assert [(t["label"], t["cost_usd"]) for t in top] == [("Plan the redesign", 1.5), ("Review of repo", 0.5)]
    assert report["periods"]["7d"]["total"]["runs"] == 2 and report["windows"]["five_hour"]["utilization"] == 0.5
    assert access.task_usage() == {}


def test_the_first_resume_after_tracking_began_subtracts_the_last_untracked_total(tmp_path):
    store = Store(tmp_path / "t.db")
    store.finish_run(store.start_run("chat", "c1"), 2, 2.2, False)  # before runs kept their session
    assert store.legacy_session_cost("chat", "c1") == 2.2 and store.legacy_session_cost("chat", "other") is None
    store.finish_run(store.start_run("chat", "c1"), 2, 0.8, False, session_id="s1", session_cost=3.0)
    assert store.legacy_session_cost("chat", "c1") is None  # from here on the session is known
    assert store.session_cost("s1") == 3.0


def test_migration_fixes_the_first_tracked_run_of_a_resumed_session(tmp_path):
    from personal_agent.store import _split_first_tracked_costs

    db = sqlite3.connect(tmp_path / "t.db")
    db.row_factory = sqlite3.Row
    Store(tmp_path / "t.db")
    events = [
        ({"type": "user", "text": "a", "session_id": "s"}, 100),
        ({"type": "result", "cost_usd": 0.03, "session_cost_usd": 2.2}, 110),
        ({"type": "user", "text": "b", "session_id": "s"}, 200),
        ({"type": "result", "cost_usd": 2.98, "session_cost_usd": 2.98, "tokens": {}}, 210),
        ({"type": "user", "text": "c", "session_id": "s"}, 300),
        ({"type": "result", "cost_usd": 0.05, "session_cost_usd": 3.03, "tokens": {}}, 310),
    ]
    for payload, ts in events:
        db.execute("INSERT INTO events (conversation_id, ts, payload) VALUES ('c1', ?, ?)", (ts, json.dumps(payload)))
    runs = [("chat", "c1", 200, 210, 2.98, 2.98, "s"), ("chat", "c1", 300, 310, 0.05, 3.03, "s"),
            ("task", "t1", 1, 2, 3.9, None, None), ("task", "t1", 3, 4, 6.6, 6.6, "x"),
            ("task", "t2", 1, 2, 4.2, 4.2, "y")]
    db.executemany(
        "INSERT INTO runs (kind, ref, started_at, ended_at, cost_usd, session_cost, session_id) "
        "VALUES (?, ?, ?, ?, ?, ?, ?)", runs,
    )
    _split_first_tracked_costs(db)
    results = [json.loads(r["payload"])["cost_usd"] for r in db.execute(
        "SELECT payload FROM events WHERE json_extract(payload, '$.type') = 'result' ORDER BY id")]
    assert [round(c, 2) for c in results] == [0.03, 0.78, 0.05]
    assert [round(r[0], 2) for r in db.execute("SELECT cost_usd FROM runs ORDER BY id")] == [0.78, 0.05, 3.9, 2.7, 4.2]


async def test_new_tasks_wait_while_the_five_hour_limit_is_nearly_used(tmp_path, monkeypatch):
    import asyncio

    from personal_agent import tasks as tasks_module
    from personal_agent.bus import Bus

    bus = Bus()
    manager = tasks_module.TaskManager(Config(workspace=tmp_path, max_parallel_tasks=0), Store(tmp_path / "t.db"), bus)
    emitted = []

    async def emit(task_id, event):
        emitted.append(event["text"])

    monkeypatch.setattr(manager, "_emit", emit)
    monkeypatch.setattr(tasks_module, "LIMIT_POLL_S", 0.01)
    assert manager.slots._value == tasks_module.UNLIMITED_SLOTS  # 0: no limit on tasks at once
    later = time.time() + 3600
    bus.rate_limits = {"five_hour": {"utilization": 0.9, "resetsAt": later}}
    waiting = asyncio.create_task(manager._wait_for_slot("t1"))
    await asyncio.sleep(0.05)
    assert not waiting.done() and emitted[0].startswith("Waiting for the 5-hour limit: 90% used")
    bus.rate_limits = {"five_hour": {"utilization": 0.1, "resetsAt": later}}
    await asyncio.wait_for(waiting, 1)
    bus.rate_limits = {"five_hour": {"utilization": 0.99, "resetsAt": time.time() - 1}}  # already reset
    await asyncio.wait_for(manager._wait_for_slot("t2"), 1)


def test_the_chat_hears_when_a_task_is_held_for_the_limit(tmp_path):
    from personal_agent import tasks as tasks_module
    from personal_agent.bus import Bus

    bus = Bus()
    manager = tasks_module.TaskManager(Config(workspace=tmp_path, pause_tasks_at=0.7), Store(tmp_path / "t.db"), bus)
    assert manager.hold_note() == ""
    bus.rate_limits = {"five_hour": {"utilization": 0.79, "resetsAt": time.time() + 3600}}
    note = manager.hold_note()
    assert "not running yet" in note and "70%" in note and "79%" in note


async def test_a_run_publishes_its_usage_as_it_goes(tmp_path, monkeypatch):
    from claude_agent_sdk import AssistantMessage, ClaudeAgentOptions, ResultMessage, TextBlock

    from personal_agent import runner
    from personal_agent.bus import Bus

    async def fake_messages(prompt, options, prompt_uuid=None, images=None):
        for i in range(3):
            yield AssistantMessage([TextBlock(f"step {i}")], "m", usage={"input_tokens": 100, "output_tokens": 10},
                                   message_id=f"msg{i}", session_id="s")
        yield ResultMessage("success", 1, 1, False, 3, "s", total_cost_usd=0.01, usage={"input_tokens": 300})

    monkeypatch.setattr(runner, "_messages", fake_messages)
    monkeypatch.setattr(runner, "PROGRESS_INTERVAL_S", 0)
    bus = Bus()
    published = []

    async def publish(event):
        published.append(event)

    monkeypatch.setattr(bus, "publish", publish)
    store = Store(tmp_path / "t.db")
    events = [e async for e in runner.run_agent(ClaudeAgentOptions(), "go", store, bus, "task", "t1")]
    progress = [e for e in published if e["type"] == "run_progress"]
    assert [p["calls"] for p in progress] == [1, 2, 3]
    assert progress[-1]["ref"] == "t1" and progress[-1]["kind"] == "task" and progress[-1]["model"] == "m"
    assert progress[-1]["tokens"]["input_tokens"] == 300 and progress[-1]["cost_usd"] is None  # no price for "m" yet
    assert events[-1]["type"] == "result"


async def test_runs_accept_messages_over_the_sdks_1_mb_default(monkeypatch):
    from claude_agent_sdk import ClaudeAgentOptions

    from personal_agent import runner

    seen = []

    async def fake_query(prompt, options):
        seen.append(options)
        return
        yield

    monkeypatch.setattr(runner, "query", fake_query)
    # A PDF or screenshot an agent reads comes back as one message, easily over 1 MB.
    for options in (ClaudeAgentOptions(model="m"), ClaudeAgentOptions(max_buffer_size=5)):
        assert [m async for m in runner._messages("go", options)] == []
    assert seen[0].max_buffer_size == runner.MAX_MESSAGE_BYTES and seen[0].model == "m"
    assert seen[1].max_buffer_size == 5  # an explicit limit is kept


def test_the_last_limits_survive_a_restart_until_their_window_resets(tmp_path):
    store = Store(tmp_path / "t.db")
    later = time.time() + 3600
    store.add_limit_readings({"five_hour": {"utilization": 0.5, "resetsAt": later}})
    store.add_limit_readings({"five_hour": {"utilization": 0.97, "resetsAt": later},
                              "seven_day": {"utilization": 0.2, "resetsAt": time.time() - 1}})  # already reset
    assert store.latest_limits() == {"five_hour": {"utilization": 0.97, "resetsAt": later}}
    # The task queue reads them like a live reading: a restarted server still holds new tasks.
    from personal_agent import tasks as tasks_module
    from personal_agent.bus import Bus

    bus = Bus()
    bus.rate_limits = store.latest_limits()
    manager = tasks_module.TaskManager(Config(workspace=tmp_path), store, bus)
    assert manager._limit_pause() == (0.97, later)
