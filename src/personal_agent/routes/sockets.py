"""The two WebSockets: live events (and chat/stop/approve messages), and integrated terminals."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Mapping

from fastapi import APIRouter, WebSocket, WebSocketDisconnect

from .. import attachments, services, terminal
from ..security import from_this_computer, socket_allowed
from ..terminal import TerminalError
from ..workspace import WorkspaceError
from .access import remember_approval

router = APIRouter()


@router.websocket("/api/ws")
async def events(ws: WebSocket) -> None:
    """Client sends {type: chat|stop|approve, ...}; server pushes every event to every client."""
    if not socket_allowed(ws):
        await ws.close(code=1008)
        return
    await ws.accept()
    await ws.send_json({"type": "hello", **services.admin.status()})
    await services.bus.connect(ws)
    try:
        while True:
            try:
                await _handle(ws, await ws.receive_json())
            except (KeyError, TypeError, AttributeError, ValueError):
                # A malformed message is answered, not fatal to the connection.
                await ws.send_json({"type": "error", "message": "malformed message"})
    except WebSocketDisconnect:
        pass
    finally:
        services.bus.clients.discard(ws)


async def _handle(ws: WebSocket, msg: dict) -> None:
    kind = msg.get("type")
    if kind == "chat":
        conv_id = msg["conversation_id"]
        try:
            images = attachments.save(list(msg.get("images") or []))
            try:
                files = attachments.save_files(list(msg.get("files") or []))
            except attachments.AttachmentError:
                attachments.delete(images)
                raise
        except attachments.AttachmentError as exc:
            await ws.send_json({"type": "error", "conversation_id": conv_id, "message": str(exc)})
            return
        if not await services.chats.submit(conv_id, str(msg["prompt"]), images, files):
            attachments.delete(images + [f["id"] for f in files])
            await ws.send_json({"type": "error", "conversation_id": conv_id,
                                "message": "the conversation is missing or the message is empty"})
    elif kind == "stop":
        await services.chats.cancel(msg["conversation_id"])
    elif kind == "unqueue":
        await services.chats.unqueue(msg["conversation_id"], int(msg["index"]))
    elif kind == "approve":
        allow = bool(msg["allow"])
        if allow and msg.get("remember") and (reason := services.bus.rememberable_reason(msg["id"])):
            await remember_approval(reason)
        services.bus.resolve(msg["id"], allow)


def terminal_client_allowed(client_host: str | None, headers: Mapping[str, str]) -> bool:
    """A terminal is a shell on this computer, so by default only this computer gets one. Remote devices
    (already signed in, see signed_in) only with remote access on and terminal.allow_remote set."""
    if from_this_computer(client_host, headers):
        return True
    return services.config.remote.enabled and services.config.terminal.allow_remote


@router.websocket("/api/terminal/ws")
async def terminal_ws(ws: WebSocket) -> None:
    """A shell in ?repo= (with ?task=, its worktree; no repo: the scratch dir), keyed by the client's ?id=.

    Binary frames carry terminal bytes both ways (UTF-8 text input from the client); the client also
    sends {type: resize, cols, rows} and {type: binary, data} (raw input bytes as latin-1) as text,
    and the server sends {type: exit, code} or {type: error, message} before closing.
    """
    # The same checks as /api/ws: any web page could otherwise open a shell on this computer.
    if not socket_allowed(ws):
        await ws.close(code=1008)
        return
    await ws.accept()
    params = ws.query_params
    key = params.get("id", "")[:64]
    try:
        if not terminal_client_allowed(ws.client.host if ws.client else None, ws.headers):
            raise TerminalError("terminals open on this computer only (see terminal.allow_remote in config.yaml)")
        if not key:
            raise TerminalError("missing terminal id")
        config = services.config
        cwd = terminal.resolve_cwd(config, services.store, params.get("repo") or None, params.get("task") or None)
        session = await services.terminals.open(key, terminal.shell_command(config.terminal.shell), cwd,
                                                int(params.get("cols", 80)), int(params.get("rows", 24)))
    except (TerminalError, WorkspaceError, ValueError) as exc:
        await ws.send_json({"type": "error", "message": str(exc)})
        await ws.close(code=1008)
        return

    async def forward_output() -> None:
        try:
            while (data := await session.read()) is not None:
                await ws.send_bytes(data)
            await ws.send_json({"type": "exit", "code": session.exit_code()})
            await ws.close()
        except (WebSocketDisconnect, RuntimeError, OSError):
            pass  # the browser went away first; the receive loop below cleans up

    output = asyncio.create_task(forward_output())
    try:
        while True:
            msg = await ws.receive()
            if msg["type"] == "websocket.disconnect":
                break
            if msg.get("bytes"):
                session.write(msg["bytes"])
            elif msg.get("text"):
                _terminal_control(session, msg["text"])
    except (WebSocketDisconnect, RuntimeError):  # RuntimeError: receive() after the socket closed
        pass
    finally:
        output.cancel()
        await services.terminals.close(key, session)


def _terminal_control(session: terminal.Session, text: str) -> None:
    try:
        control = json.loads(text)
        if control.get("type") == "resize":
            session.resize(int(control["cols"]), int(control["rows"]))
        elif control.get("type") == "binary":  # raw bytes, one per character (xterm.js onBinary)
            session.write(str(control["data"]).encode("latin-1"), binary=True)
    except (KeyError, TypeError, AttributeError, ValueError):
        pass  # a malformed control message is ignored, not fatal
