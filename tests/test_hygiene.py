"""Data hygiene: search index, checkpoint cleanup, deleting a running chat, tasks whose worktree is gone."""

import asyncio
import sqlite3
from pathlib import Path

import pytest

from personal_agent.store import Store

# History search

def test_search_matches_words_in_messages_and_replies(tmp_path):
    store = Store(tmp_path / "t.db")
    a = store.create_conversation(None, title="Refactor the parser")["id"]
    b = store.create_conversation(None)["id"]
    c = store.create_conversation(None)["id"]
    store.add_event({"type": "user", "text": "Why does the websocket reconnect loop?"}, conversation_id=b)
    store.add_event({"type": "tool", "summary": "grep websocket"}, conversation_id=c)  # tool calls aren't indexed

    found = lambda q: {conv["id"] for conv in store.conversations(query=q)}  # noqa: E731
    assert found("websock") == {b}  # word prefixes match
    assert found("parser") == {a}  # titles still match
    assert found("RECONNECT loop") == {b}  # every word, any case
    assert found('"websocket" OR NEAR(') == set()  # FTS5 syntax is searched for literally, never an error
    assert found("!!!") == set()


def test_search_index_follows_edits_and_deletes(tmp_path):
    store = Store(tmp_path / "t.db")
    conv = store.create_conversation(None)["id"]
    event = store.add_event({"type": "user", "text": "first draft"}, conversation_id=conv)
    store.update_event(event, {"type": "user", "text": "second version"})
    assert not store.conversations(query="draft") and store.conversations(query="second")
    store.delete_events_from(conv, event)
    assert not store.conversations(query="second")


def test_existing_events_are_indexed_once_on_upgrade(tmp_path):
    from personal_agent.store import MIGRATIONS

    path = tmp_path / "t.db"
    store = Store(path)
    conv = store.create_conversation(None)["id"]
    store.add_event({"type": "text", "agent": "main", "text": "an older reply"}, conversation_id=conv)
    with store.db:  # as a database from before the index existed
        store.db.execute("DELETE FROM events_fts")
        store.db.execute("PRAGMA user_version = 1")
    store.db.close()

    store = Store(path)
    assert [c["id"] for c in store.conversations(query="older")] == [conv]
    assert store.db.execute("SELECT COUNT(*) FROM events_fts").fetchone()[0] == 1
    assert sqlite3.connect(path).execute("PRAGMA user_version").fetchone()[0] == len(MIGRATIONS)


def test_database_uses_wal(tmp_path):
    store = Store(tmp_path / "t.db")
    assert store.db.execute("PRAGMA journal_mode").fetchone()[0] == "wal"


# checkpoints

@pytest.fixture
def checkpoints(tmp_path, monkeypatch):
    from personal_agent import checkpoints as checkpoints_module

    monkeypatch.setattr(checkpoints_module, "CHECKPOINT_DIR", tmp_path / "checkpoints")
    store = Store(tmp_path / "t.db")
    return store, checkpoints_module.Checkpoints(store), checkpoints_module


def saved_checkpoint(module, manager, tmp_path: Path, conv_id: str) -> str:
    cp = module.Checkpoint(tmp_path)
    cp.originals[tmp_path / "a.txt"] = b"original"
    return manager.save(cp, conv_id)["id"]


def test_forget_removes_a_conversations_checkpoints(tmp_path, checkpoints):
    store, manager, module = checkpoints
    keep = store.create_conversation(None)["id"]
    drop = store.create_conversation(None)["id"]
    kept, dropped = saved_checkpoint(module, manager, tmp_path, keep), saved_checkpoint(module, manager, tmp_path, drop)

    manager.forget(drop)
    assert (module.CHECKPOINT_DIR / kept).is_dir() and not (module.CHECKPOINT_DIR / dropped).exists()
    assert [r["id"] for r in store.db.execute("SELECT id FROM checkpoints")] == [kept]


def test_prune_drops_orphaned_checkpoints_and_folders(tmp_path, checkpoints):
    store, manager, module = checkpoints
    live = store.create_conversation(None)["id"]
    gone = store.create_conversation(None)["id"]
    kept = saved_checkpoint(module, manager, tmp_path, live)
    orphan = saved_checkpoint(module, manager, tmp_path, gone)
    store.delete_conversation(gone)  # as before deleting a chat also deleted its checkpoints
    (module.CHECKPOINT_DIR / "stray").mkdir()

    manager.prune()
    assert sorted(p.name for p in module.CHECKPOINT_DIR.iterdir()) == [kept]
    assert orphan not in {r["id"] for r in store.db.execute("SELECT id FROM checkpoints")}


# deleting a chat while it runs

async def test_deleting_a_running_chat_leaves_no_rows_behind(tmp_path, monkeypatch, checkpoints):
    from personal_agent import chat as chat_module
    from personal_agent import services
    from personal_agent.bus import Bus
    from personal_agent.config import Config
    from personal_agent.routes import conversations

    store, manager, _ = checkpoints
    started = asyncio.Event()

    async def hanging_agent(options, prompt, store, bus, kind, ref, prompt_uuid=None, images=None):
        started.set()
        yield {"type": "session", "session_id": "s1"}
        await asyncio.Event().wait()

    monkeypatch.setattr(chat_module, "run_agent", hanging_agent)
    chats = chat_module.ChatManager(Config(workspace=tmp_path), store, Bus(), None, manager)
    monkeypatch.setattr(services, "store", store)
    monkeypatch.setattr(services, "chats", chats)
    monkeypatch.setattr(services, "checkpoints", manager)
    conv = store.create_conversation(None)["id"]
    assert chats.start(conv, "hello")
    await started.wait()

    await conversations.delete_conversation(conv)
    assert store.conversation(conv) is None and conv not in chats.running
    assert store.db.execute("SELECT COUNT(*) FROM events WHERE conversation_id = ?", (conv,)).fetchone()[0] == 0


# tasks whose worktree was removed outside the app

async def test_recover_retires_finished_tasks_without_a_worktree(tmp_path):
    from personal_agent.bus import Bus
    from personal_agent.config import Access, Config, Repo
    from personal_agent.tasks import TaskManager

    store = Store(tmp_path / "t.db")
    manager = TaskManager(Config(repos=[Repo(name="r", path=tmp_path, access=Access.WRITE)]), store, Bus())
    (tmp_path / "wt-kept").mkdir()
    for task_id, status, worktree in (("ghost", "ready", "wt-gone"), ("failed", "failed", "wt-gone"),
                                      ("kept", "ready", "wt-kept"), ("merged", "merged", "wt-gone")):
        store.create_task(id=task_id, conversation_id=None, repo="r", title=task_id, spec="s",
                          branch=f"agent/{task_id}", base_sha="abc", worktree=str(tmp_path / worktree))
        store.update_task(task_id, status=status)

    manager.recover()
    assert {t: store.task(t)["status"] for t in ("ghost", "failed", "kept", "merged")} == {
        "ghost": "discarded", "failed": "discarded", "kept": "ready", "merged": "merged",
    }
    assert store.task("ghost")["error"] == "the worktree no longer exists"
    assert {t["id"] for t in store.tasks()} == {"kept", "merged"}  # discarded tasks are not listed


# event fan-out

async def test_a_stalled_client_does_not_hold_up_the_others(monkeypatch):
    import time

    from personal_agent import bus as bus_module

    class Client:
        def __init__(self, delay: float):
            self.delay, self.got, self.closed = delay, [], False

        async def send_json(self, event):
            await asyncio.sleep(self.delay)
            self.got.append(event)

        async def close(self, code=1000):
            self.closed = True

    monkeypatch.setattr(bus_module, "SEND_TIMEOUT_S", 0.2)
    bus = bus_module.Bus()
    fast, stalled = Client(0), Client(60)
    bus.clients = {fast, stalled}

    started = time.monotonic()
    await bus.publish({"type": "x"})
    assert time.monotonic() - started < 2
    assert fast.got == [{"type": "x"}] and fast in bus.clients
    assert stalled not in bus.clients and stalled.closed  # closed, so it reconnects and resyncs
