"""Fan-out of server events to every connected browser, plus pending approval requests."""

from __future__ import annotations

import asyncio
import contextlib
import uuid
from typing import Any

from fastapi import WebSocket

from .guards import Approver, Decision, approval_detail
from .notify import Notifier

APPROVAL_TIMEOUT_S = 600
SEND_TIMEOUT_S = 5  # a client that takes longer to accept an event is dropped


class Bus:
    def __init__(self, notifier: Notifier | None = None) -> None:
        self.notifier = notifier
        self.clients: set[WebSocket] = set()
        self.pending: dict[str, tuple[asyncio.Future[bool], dict[str, Any]]] = {}
        self.rate_limits: dict[str, Any] = {}

    async def publish(self, event: dict[str, Any]) -> None:
        """Send `event` to every connected client at once, so a slow one (a phone on a bad network)
        never holds up the others, or the agent that published it."""
        await asyncio.gather(*(self._send(ws, event) for ws in list(self.clients)))

    async def _send(self, ws: WebSocket, event: dict[str, Any]) -> None:
        try:
            await asyncio.wait_for(ws.send_json(event), SEND_TIMEOUT_S)
        except Exception:
            # Stalled or gone. Close it, so a client that is still there reconnects and resyncs
            # rather than silently missing events from now on.
            self.clients.discard(ws)
            with contextlib.suppress(Exception):
                await asyncio.wait_for(ws.close(code=1011), SEND_TIMEOUT_S)

    async def connect(self, ws: WebSocket) -> None:
        self.clients.add(ws)
        if self.rate_limits:
            await ws.send_json({"type": "rate_limit", "windows": self.rate_limits})
        for _, request in self.pending.values():
            await ws.send_json(request)

    def approver(self, scope: dict[str, Any]) -> Approver:
        """The guard's way to ask the user about a tool call made in `scope` (a chat, task or review)."""

        async def approve(tool: str, args: dict[str, Any], decision: Decision) -> bool:
            return await self.request_approval(
                scope, tool, approval_detail(tool, args), decision.reason, rememberable=not decision.always_ask,
            )

        return approve

    async def request_approval(
        self, scope: dict[str, Any], tool: str, summary: str, reason: str, rememberable: bool = False,
    ) -> bool:
        """Ask the user to approve a tool call; deny if nobody answers in time.

        `rememberable`: the user may answer "always allow" for this kind of call (`reason`).
        """
        request_id = uuid.uuid4().hex
        request = {
            "type": "approval_request", "id": request_id, "tool": tool,
            "summary": summary, "reason": reason, "rememberable": rememberable, **scope,
        }
        future: asyncio.Future[bool] = asyncio.get_running_loop().create_future()
        self.pending[request_id] = (future, request)
        await self.publish(request)
        if self.notifier:
            await self.notifier.send("Approval needed", f"The agent wants to {reason}.", priority="high")
        try:
            return await asyncio.wait_for(future, APPROVAL_TIMEOUT_S)
        except TimeoutError:
            return False
        finally:
            self.pending.pop(request_id, None)
            await self.publish({"type": "approval_resolved", "id": request_id})

    def resolve(self, request_id: str, allow: bool) -> None:
        if entry := self.pending.get(request_id):
            future, _ = entry
            if not future.done():
                future.set_result(allow)

    def rememberable_reason(self, request_id: str) -> str | None:
        """The kind of call a pending request is about, if the user may always allow that kind."""
        entry = self.pending.get(request_id)
        return entry[1]["reason"] if entry and entry[1].get("rememberable") else None

    def allow_waiting(self, reason: str) -> None:
        """Allow every pending request of a kind the user just chose to always allow."""
        for request_id, (_, request) in list(self.pending.items()):
            if request.get("rememberable") and request["reason"] == reason:
                self.resolve(request_id, True)
