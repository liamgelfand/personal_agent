"""Chats: list, create, rename, switch mode, edit a message, delete, and undo a turn's file changes."""

from __future__ import annotations

from typing import Literal

from fastapi import APIRouter, HTTPException
from fastapi.responses import FileResponse
from pydantic import BaseModel

from .. import attachments, services
from ..checkpoints import CheckpointError
from . import not_found

router = APIRouter()

Mode = Literal["agent", "chat"]


class NewConversation(BaseModel):
    mode: Mode = "agent"


class EditMessage(BaseModel):
    index: int  # which user message, counting from 0
    text: str


class ConversationPatch(BaseModel):
    title: str | None = None
    mode: Mode | None = None
    model: str | None = None  # one of model_choices(); "" goes back to the configured default


# The models a chat can run on, as the Claude apps list them: the current generation first, then
# earlier ones under "More models". Whether a model works also depends on what your plan can use.
MODEL_CATALOG = (
    ("claude-fable-5-2", "Fable 5.2", "Most capable, for the hardest, longest work", "latest"),
    ("claude-opus-5-5", "Opus 5.5", "Powerful model for complex tasks", "latest"),
    ("claude-sonnet-5-5", "Sonnet 5.5", "Smart, efficient model for everyday use", "latest"),
    ("claude-haiku-5-5", "Haiku 5.5", "Fastest model for quick answers", "latest"),
    ("claude-fable-5-1", "Fable 5.1", "Previous Fable", "more"),
    ("claude-fable-5", "Fable 5", "First Fable model", "more"),
    ("claude-opus-5", "Opus 5", "Previous Opus", "more"),
    ("claude-opus-4-8", "Opus 4.8", "Earlier Opus", "more"),
    ("claude-opus-4-7", "Opus 4.7", "Earlier Opus", "more"),
    ("claude-opus-4-6", "Opus 4.6", "Earlier Opus", "more"),
    ("claude-sonnet-5", "Sonnet 5", "Previous Sonnet", "more"),
    ("claude-sonnet-4-6", "Sonnet 4.6", "Earlier Sonnet", "more"),
    ("claude-haiku-4-5", "Haiku 4.5", "Previous Haiku", "more"),
)
# Aliases follow the newest model of a family. Not listed, but chats and config.yaml may use them.
MODEL_ALIASES = (
    ("opus", "Opus (latest)", "The newest Opus", "alias"),
    ("sonnet", "Sonnet (latest)", "The newest Sonnet", "alias"),
    ("haiku", "Haiku (latest)", "The newest Haiku", "alias"),
)


def model_catalog() -> list[dict[str, str]]:
    known = [
        {"id": i, "label": label, "description": d, "group": g}
        for i, label, d, g in MODEL_CATALOG + MODEL_ALIASES
    ]
    ids = {m["id"] for m in known}
    # Models config.yaml names that aren't in the catalog (a full ID with a date, say) stay pickable.
    extra = [
        {"id": m, "label": m, "description": "From config.yaml", "group": "more"}
        for m in dict.fromkeys(services.config.models.model_dump().values()) if m not in ids
    ]
    return known + extra


def model_choices() -> list[str]:
    return [m["id"] for m in model_catalog()]


@router.get("/api/models")
def list_models() -> dict:
    return {"default": services.config.models.orchestrator, "choices": model_catalog()}


@router.get("/api/conversations")
def list_conversations(q: str | None = None) -> list[dict]:
    busy = set(services.chats.busy())
    return [{**c, "busy": c["id"] in busy} for c in services.store.conversations(query=q)]


@router.post("/api/conversations")
def create_conversation(body: NewConversation) -> dict:
    # Conversations aren't linked to a repo: every chat can work across the whole workspace.
    return services.store.create_conversation(None, body.mode)


@router.get("/api/conversations/{conv_id}")
def get_conversation(conv_id: str) -> dict:
    conv = services.store.conversation(conv_id) or not_found("conversation")
    events = services.store.events(conversation_id=conv_id)
    # Mark turns that were undone, so the transcript doesn't offer Undo twice after a reload.
    restored = services.checkpoints.restored_ids([e["id"] for e in events if e["type"] == "checkpoint"])
    for e in events:
        if e["type"] == "checkpoint":
            e["restored"] = e["id"] in restored
    return {**conv, "busy": conv_id in services.chats.busy(), "events": events}


@router.patch("/api/conversations/{conv_id}")
async def patch_conversation(conv_id: str, body: ConversationPatch) -> dict:
    conv = services.store.conversation(conv_id) or not_found("conversation")
    fields = {}
    if body.title:
        fields |= {"title": body.title[:120], "title_locked": 1}  # automatic titles stop replacing it
    if body.mode and body.mode != conv["mode"]:
        if conv_id in services.chats.busy():
            raise HTTPException(409, "wait for the current turn to finish before switching modes")
        fields["mode"] = body.mode
    if body.model is not None:
        if body.model and body.model not in model_choices():
            raise HTTPException(400, f"unknown model {body.model!r}")
        fields["model"] = body.model or None  # the next turn uses it; the session carries over
    conv = services.store.update_conversation(conv_id, **fields)
    await services.bus.publish({"type": "conversation_updated", "conversation": conv})
    return conv


@router.delete("/api/conversations/{conv_id}")
async def delete_conversation(conv_id: str) -> dict:
    # A stopped turn still writes its "stopped" event and checkpoint; let it, then delete everything.
    await services.chats.stop_and_wait(conv_id)
    services.checkpoints.forget(conv_id)
    attachments.delete([i for e in services.store.events(conversation_id=conv_id)
                        if e["type"] == "user" for i in attachments.ids_of(e)])
    services.store.delete_conversation(conv_id)
    await services.bus.publish({"type": "conversation_deleted", "id": conv_id})
    return {"ok": True}


@router.post("/api/conversations/{conv_id}/compact")
async def compact_conversation(conv_id: str) -> dict:
    """Summarize the chat into a fresh agent session, freeing up its context window."""
    services.store.conversation(conv_id) or not_found("conversation")
    try:
        services.chats.compact(conv_id)
    except (IndexError, ValueError) as exc:
        raise HTTPException(409, str(exc)) from exc
    return {"ok": True}


@router.get("/api/attachments/{attachment_id}")
def get_attachment(attachment_id: str) -> FileResponse:
    try:
        path = attachments.path(attachment_id)
    except attachments.AttachmentError:
        not_found("attachment")
    if not path.is_file():
        not_found("attachment")
    # Text files are served as plain text, so a file someone attached can never run as a page here.
    return FileResponse(path, media_type=attachments.MEDIA_TYPES[path.suffix[1:]],
                        headers={"X-Content-Type-Options": "nosniff"})


@router.post("/api/conversations/{conv_id}/edit")
async def edit_message(conv_id: str, body: EditMessage) -> dict:
    """Replace a user message: discard it and everything after (undoing file changes), then run the new text."""
    services.store.conversation(conv_id) or not_found("conversation")
    if conv_id in services.chats.busy():
        raise HTTPException(409, "wait for the current turn to finish before editing a message")
    if not body.text.strip():
        raise HTTPException(400, "the message is empty")
    try:
        services.chats.edit(conv_id, body.index, body.text)
    except (IndexError, ValueError) as exc:
        raise HTTPException(400, str(exc)) from exc
    return {"ok": True}


@router.post("/api/checkpoints/{checkpoint_id}/restore")
async def restore_checkpoint(checkpoint_id: str) -> dict:
    try:
        files = services.checkpoints.restore(checkpoint_id, services.chats.checkpoint_roots())
    except CheckpointError as exc:
        raise HTTPException(400, str(exc)) from exc
    await services.bus.publish({"type": "checkpoint_restored", "id": checkpoint_id, "files": files})
    return {"restored": files}
