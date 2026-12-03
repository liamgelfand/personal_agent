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


# Model aliases always on offer; config.yaml's per-role models are added to them.
MODEL_ALIASES = ("opus", "sonnet", "haiku")


def model_choices() -> list[str]:
    configured = services.config.models.model_dump().values()
    return list(dict.fromkeys([*MODEL_ALIASES, *configured]))


@router.get("/api/models")
def list_models() -> dict:
    return {"default": services.config.models.orchestrator, "choices": model_choices()}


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
    images = [i for e in services.store.events(conversation_id=conv_id) for i in e.get("images") or []]
    attachments.delete(images)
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
    return FileResponse(path, media_type=attachments.MEDIA_TYPES[path.suffix[1:]])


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
