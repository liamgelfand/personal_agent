"""Chat controls: queued messages, compaction, a model per chat, image attachments, context size."""

import asyncio
import base64
from types import SimpleNamespace

import pytest

from personal_agent import attachments
from personal_agent.bus import Bus
from personal_agent.config import Config
from personal_agent.runner import _prompt_stream, context_tokens, context_window
from personal_agent.store import Store

PNG = b"\x89PNG\r\n\x1a\n" + b"\0" * 16


def png_upload() -> dict:
    return {"media_type": "image/png", "data": base64.b64encode(PNG).decode()}


@pytest.fixture
def chat(tmp_path, monkeypatch):
    """A ChatManager whose agent is a fake: each turn records its prompt, options and images, and waits
    while `hold` is set; compaction runs return a fixed summary."""
    from personal_agent import chat as chat_module
    from personal_agent import checkpoints as checkpoints_module
    from personal_agent.checkpoints import Checkpoints

    monkeypatch.setattr(checkpoints_module, "CHECKPOINT_DIR", tmp_path / "checkpoints")
    monkeypatch.setattr(attachments, "ATTACHMENTS_DIR", tmp_path / "attachments")
    calls: list[dict] = []
    hold = asyncio.Event()
    hold.set()

    async def fake_agent(options, prompt, store, bus, kind, ref, prompt_uuid=None, images=None):
        if kind == "title":
            return
        if kind == "compact":
            calls.append({"kind": kind, "prompt": prompt})
            yield {"type": "result", "is_error": False, "result": "- Goal: ship the parser\n- Done: tokenizer"}
            return
        calls.append({"kind": kind, "prompt": prompt, "model": options.model, "images": images})
        yield {"type": "session", "session_id": f"s{len(calls)}"}
        await hold.wait()
        yield {"type": "text", "agent": "main", "text": f"reply {len(calls)}"}
        yield {"type": "result", "is_error": False, "num_turns": 1, "cost_usd": 0.5, "errors": None,
               "session_id": f"s{len(calls)}", "context_tokens": 40_000, "context_window": 200_000,
               "tokens": {"input_tokens": 1, "cache_write_tokens": 2, "cache_read_tokens": 3, "output_tokens": 4},
               "model": "claude-sonnet-5-5", "duration_ms": 1200}

    monkeypatch.setattr(chat_module, "run_agent", fake_agent)
    store = Store(tmp_path / "t.db")
    bus = Bus()
    published: list[dict] = []

    async def publish(event):
        published.append(event)

    monkeypatch.setattr(bus, "publish", publish)
    manager = chat_module.ChatManager(Config(workspace=tmp_path), store, bus, None, Checkpoints(store))
    conv_id = store.create_conversation(None, "chat")["id"]

    async def settle():
        while manager.running:
            await asyncio.gather(*manager.running.values())
            await asyncio.sleep(0)

    return SimpleNamespace(manager=manager, store=store, calls=calls, hold=hold, published=published,
                           conv=conv_id, settle=settle)


def said(store, conv_id):
    return [e["text"] for e in store.events(conversation_id=conv_id) if e["type"] == "user"]


# queued messages

async def test_messages_sent_while_busy_run_in_order_afterwards(chat):
    c = chat
    c.hold.clear()
    assert await c.manager.submit(c.conv, "first")
    await asyncio.sleep(0)
    assert await c.manager.submit(c.conv, "second")
    assert await c.manager.submit(c.conv, "third")
    queue = [e for e in c.published if e["type"] == "chat_queue"][-1]["queue"]
    assert [q["prompt"] for q in queue] == ["second", "third"]

    c.hold.set()
    await c.settle()
    assert said(c.store, c.conv) == ["first", "second", "third"]
    assert [e for e in c.published if e["type"] == "chat_queue"][-1]["queue"] == []


async def test_stop_drops_the_queue_and_unqueue_drops_one(chat):
    c = chat
    c.hold.clear()
    await c.manager.submit(c.conv, "first")
    await asyncio.sleep(0)
    for text in ("a", "b", "c"):
        await c.manager.submit(c.conv, text)
    await c.manager.unqueue(c.conv, 1)
    assert [q.prompt for q in c.manager.queues[c.conv]] == ["a", "c"]
    await c.manager.cancel(c.conv)
    await c.settle()
    assert said(c.store, c.conv) == ["first"] and c.conv not in c.manager.queues


async def test_submit_refuses_empty_messages_and_unknown_chats(chat):
    assert not await chat.manager.submit(chat.conv, "   ")
    assert not await chat.manager.submit("nope", "hello")


# compaction

async def test_compaction_replaces_the_session_with_a_summary(chat):
    c = chat
    await c.manager.submit(c.conv, "Write a parser")
    await c.settle()
    assert c.store.conversation(c.conv)["session_id"] == "s1"

    c.manager.compact(c.conv)
    await c.settle()
    assert "Write a parser" in c.calls[-1]["prompt"]  # the summary is written from the chat
    assert c.store.conversation(c.conv)["session_id"] is None
    assert c.store.events(conversation_id=c.conv)[-1] == {
        "type": "compacted", "text": "- Goal: ship the parser\n- Done: tokenizer", "auto": False}

    await c.manager.submit(c.conv, "Now add tests")
    await c.settle()
    prompt = c.calls[-1]["prompt"]
    assert prompt.startswith("Summary of this conversation so far:\n\n- Goal: ship the parser")
    assert "Earlier in this conversation" not in prompt and prompt.endswith("New message:\nNow add tests")


async def test_a_chat_compacts_itself_once_its_context_is_large(chat):
    c = chat
    c.manager.config.compact_chats_above = 30_000  # each fake turn ends at 40k tokens of context
    await c.manager.submit(c.conv, "Write a parser")
    await c.settle()
    await c.manager.submit(c.conv, "Now add tests")
    await c.settle()
    assert [call["kind"] for call in c.calls] == ["chat", "compact", "chat"]
    kinds = [e["type"] for e in c.store.events(conversation_id=c.conv)]
    assert kinds.index("compacted") < len(kinds) - 1 - kinds[::-1].index("user")  # summary before the new message
    assert c.calls[-1]["prompt"].startswith("Summary of this conversation so far:")
    # Right after a compaction the context is small again: the next turn goes on in its new session.
    c.manager.config.compact_chats_above = 50_000
    await c.manager.submit(c.conv, "And docs")
    await c.settle()
    assert [call["kind"] for call in c.calls][-1] == "chat" and len(c.calls) == 4


async def test_compaction_needs_an_idle_chat_with_something_in_it(chat):
    c = chat
    with pytest.raises(ValueError, match="nothing to compact"):
        c.manager.compact(c.conv)
    c.hold.clear()
    await c.manager.submit(c.conv, "first")
    await asyncio.sleep(0)
    with pytest.raises(ValueError, match="wait"):
        c.manager.compact(c.conv)
    c.hold.set()
    await c.settle()


# a model per chat

async def test_a_chat_runs_on_its_own_model(chat):
    c = chat
    await c.manager.submit(c.conv, "one")
    await c.settle()
    c.store.update_conversation(c.conv, model="opus")
    await c.manager.submit(c.conv, "two")
    await c.settle()
    assert [call["model"] for call in c.calls] == ["sonnet", "opus"]


def test_only_known_models_can_be_picked(monkeypatch, tmp_path):
    from fastapi import HTTPException

    from personal_agent import services
    from personal_agent.routes import conversations

    store = Store(tmp_path / "t.db")
    monkeypatch.setattr(services, "store", store)
    monkeypatch.setattr(services, "config", Config())
    conv = store.create_conversation(None)["id"]
    patch = lambda model: asyncio.run(  # noqa: E731
        conversations.patch_conversation(conv, conversations.ConversationPatch(model=model)))
    assert patch("haiku")["model"] == "haiku"
    assert patch("")["model"] is None  # back to the configured default
    with pytest.raises(HTTPException):
        patch("gpt-4")
    assert patch("claude-opus-5-5")["model"] == "claude-opus-5-5"
    listed = conversations.list_models()
    assert listed["default"] == "sonnet"
    latest = [m["label"] for m in listed["choices"] if m["group"] == "latest"]
    assert latest == ["Fable 5.2", "Opus 5.5", "Sonnet 5.5", "Haiku 5.5"]
    assert {"opus", "sonnet", "haiku"} <= {m["id"] for m in listed["choices"]}


def test_configured_models_outside_the_catalog_can_be_picked(monkeypatch):
    from personal_agent import services
    from personal_agent.config import Models
    from personal_agent.routes import conversations

    monkeypatch.setattr(services, "config", Config(models=Models(reviewer="claude-opus-4-5-20251101")))
    assert "claude-opus-4-5-20251101" in conversations.model_choices()


# image attachments

async def test_images_go_to_the_agent_and_stay_on_the_message(chat):
    c = chat
    ids = attachments.save([png_upload()])
    await c.manager.submit(c.conv, "What is wrong here?", ids)
    await c.settle()
    block = c.calls[0]["images"][0]
    assert block["type"] == "image" and block["source"]["media_type"] == "image/png"
    assert base64.b64decode(block["source"]["data"]) == PNG
    assert c.store.events(conversation_id=c.conv)[0]["images"] == ids


def test_attachments_are_validated_before_anything_is_stored(tmp_path, monkeypatch):
    monkeypatch.setattr(attachments, "ATTACHMENTS_DIR", tmp_path / "a")
    bad = [
        ([{"media_type": "image/svg+xml", "data": ""}], "unsupported"),
        ([{"media_type": "image/png", "data": "not base64!"}], "base64"),
        ([{"media_type": "image/jpeg", "data": base64.b64encode(PNG).decode()}], "not a real JPG"),
        ([png_upload()] * 6, "at most 5"),
        ([png_upload(), {"media_type": "image/gif", "data": ""}], "not a real GIF"),
    ]
    for images, error in bad:
        with pytest.raises(attachments.AttachmentError, match=error):
            attachments.save(images)
    assert not (tmp_path / "a").exists()  # a bad image in the batch stores none of them


def file_upload(name: str, data: bytes, media_type: str = "text/plain") -> dict:
    return {"name": name, "media_type": media_type, "data": base64.b64encode(data).decode()}


async def test_files_go_to_the_agent_as_documents(chat):
    c = chat
    files = attachments.save_files([
        file_upload("notes.md", b"# hi\nthere"),
        file_upload("spec.pdf", b"%PDF-1.4 fake", "application/pdf"),
    ])
    assert [f["name"] for f in files] == ["notes.md", "spec.pdf"]
    await c.manager.submit(c.conv, "Summarize these", files=files)
    await c.settle()
    text, pdf = c.calls[0]["images"]
    assert text == {"type": "document", "title": "notes.md",
                    "source": {"type": "text", "media_type": "text/plain", "data": "# hi\nthere"}}
    assert pdf["source"]["media_type"] == "application/pdf" and pdf["title"] == "spec.pdf"
    assert c.store.events(conversation_id=c.conv)[0]["files"] == files


def test_files_are_validated_before_anything_is_stored(tmp_path, monkeypatch):
    monkeypatch.setattr(attachments, "ATTACHMENTS_DIR", tmp_path / "a")
    bad = [
        ([file_upload("x.bin", b"\x00\x01binary")], "not a text file"),
        ([file_upload("x.pdf", b"hello", "application/pdf")], "not a real PDF"),
        ([file_upload("a.txt", b"ok")] * 11, "at most 10"),
        ([file_upload("a.txt", b"ok"), {"name": "b", "data": "not base64!"}], "base64"),
    ]
    for files, error in bad:
        with pytest.raises(attachments.AttachmentError, match=error):
            attachments.save_files(files)
    assert not (tmp_path / "a").exists()
    [saved] = attachments.save_files([file_upload("../../etc/passwd", b"x")])
    assert saved["name"] == "passwd" and attachments.path(saved["id"]).parent == tmp_path / "a"


def test_attachment_ids_cannot_name_other_files():
    for name in ("../agent.db", "x.png", "a" * 32 + ".exe", "A" * 32 + ".png"):
        with pytest.raises(attachments.AttachmentError):
            attachments.path(name)


def test_prune_keeps_only_images_messages_refer_to(tmp_path, monkeypatch):
    monkeypatch.setattr(attachments, "ATTACHMENTS_DIR", tmp_path / "a")
    store = Store(tmp_path / "t.db")
    kept, dropped = attachments.save([png_upload(), png_upload()])
    kept_file, dropped_file = attachments.save_files([file_upload("a.txt", b"a"), file_upload("b.txt", b"b")])
    conv = store.create_conversation(None)["id"]
    store.add_event({"type": "user", "text": "look", "images": [kept], "files": [kept_file]}, conversation_id=conv)
    attachments.prune(store)
    assert attachments.path(kept).is_file() and not attachments.path(dropped).exists()
    assert attachments.path(kept_file["id"]).is_file() and not attachments.path(dropped_file["id"]).exists()


# context size

def test_context_size_counts_every_input_token_of_the_last_call():
    usage = {"input_tokens": 12, "cache_read_input_tokens": 30_000, "cache_creation_input_tokens": 988,
             "output_tokens": 500}
    assert context_tokens(usage) == 31_000 and context_tokens(None) is None
    model_usage = {"claude-haiku": {"contextWindow": 100_000}, "claude-sonnet": {"contextWindow": 200_000}}
    assert context_window(model_usage, "claude-haiku") == 100_000
    assert context_window(model_usage, "unknown") == 200_000 and context_window(None, "x") is None


async def test_a_prompt_with_images_is_sent_as_content_blocks():
    image = {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": "x"}}
    message = [m async for m in _prompt_stream("hi", "u1", [image])][0]["message"]
    assert message["content"] == [{"type": "text", "text": "hi"}, image]
    plain = [m async for m in _prompt_stream("hi", "u1", None)][0]["message"]
    assert plain["content"] == "hi"


async def test_turn_results_keep_the_context_size(chat):
    await chat.manager.submit(chat.conv, "hello")
    await chat.settle()
    result = [e for e in chat.store.events(conversation_id=chat.conv) if e["type"] == "result"][0]
    assert (result["context_tokens"], result["context_window"], result["cost_usd"]) == (40_000, 200_000, 0.5)
    assert result["tokens"]["output_tokens"] == 4 and result["model"] == "claude-sonnet-5-5"


# --- automatic task updates ---------------------------------------------------------------------

def add_task(store, conv_id, task_id, **fields):
    store.create_task(id=task_id, conversation_id=conv_id, repo="r", title=f"Title {task_id}", spec="s",
                      branch=f"agent/{task_id}", base_sha="0" * 40, worktree=f"/wt/{task_id}")
    return store.update_task(task_id, **fields) if fields else store.task(task_id)


def follow(chat, auto_merges=lambda task: False):
    chat.manager.tasks = SimpleNamespace(auto_merges=auto_merges)
    return chat.manager.on_task_event


async def test_a_task_update_runs_a_turn_marked_automatic(chat):
    on_event = follow(chat)
    add_task(chat.store, chat.conv, "t2", status="implementing")
    task = add_task(chat.store, chat.conv, "t1", status="merged", pr_url="https://github.com/o/r/pull/1")
    await on_event(task, "merged", "Merged automatically: the final review was clean and CI passed")
    await chat.settle()
    prompt = chat.calls[0]["prompt"]
    assert prompt.startswith("[Automatic update]\n- Task t1 \"Title t1\" (r) was merged.")
    assert "PR: https://github.com/o/r/pull/1" in prompt and "Merged automatically" in prompt
    assert 'Still running from this chat: t2 "Title t2" (implementing)' in prompt
    assert "what you are starting now" in prompt
    user = next(e for e in chat.store.events(conversation_id=chat.conv) if e["type"] == "user")
    assert user["auto"] is True


async def test_updates_that_arrive_during_a_turn_share_one_message(chat):
    on_event = follow(chat)
    chat.hold.clear()
    await chat.manager.submit(chat.conv, "build the plan")
    await asyncio.sleep(0)
    for task_id in ("t1", "t2"):
        await on_event(add_task(chat.store, chat.conv, task_id, status="failed", error="boom"), "failed")
    assert len(chat.manager.queues[chat.conv]) == 1
    assert chat.published[-1]["queue"][0]["prompt"] == "Automatic update (2)"
    chat.hold.set()
    await chat.settle()
    assert len(chat.calls) == 2
    second = chat.calls[1]["prompt"]
    assert '- Task t1 "Title t1" (r) failed.\n  Error: boom' in second and '- Task t2 "Title t2" (r) failed.' in second


async def test_a_task_the_app_merges_itself_gets_a_line_not_a_turn(chat):
    on_event = follow(chat, auto_merges=lambda task: True)
    await on_event(add_task(chat.store, chat.conv, "t1", status="ready"), "ready")
    await chat.settle()
    assert chat.calls == []
    line = chat.store.events(conversation_id=chat.conv)[-1]
    assert line["agent"] == "pipeline" and "merges automatically once CI passes" in line["text"]


async def test_automatic_turns_stop_after_a_streak_until_the_user_writes(chat, monkeypatch):
    from personal_agent import chat as chat_module

    monkeypatch.setattr(chat_module, "MAX_AUTO_TURNS", 2)
    on_event = follow(chat)
    task = add_task(chat.store, chat.conv, "t1", status="failed")
    for _ in range(3):
        await on_event(task, "failed")
        await chat.settle()
    assert len(chat.calls) == 2
    assert "waits for you" in chat.store.events(conversation_id=chat.conv)[-1]["message"]
    await chat.manager.submit(chat.conv, "keep going")
    await chat.settle()
    await on_event(task, "failed")
    await chat.settle()
    assert len(chat.calls) == 4


async def test_task_updates_can_be_turned_off_and_skip_tasks_from_elsewhere(chat):
    on_event = follow(chat)
    await on_event(add_task(chat.store, None, "t0", status="ready"), "ready")
    chat.manager.config.auto_follow_tasks = False
    await on_event(add_task(chat.store, chat.conv, "t1", status="ready"), "ready")
    await chat.settle()
    assert chat.calls == []
