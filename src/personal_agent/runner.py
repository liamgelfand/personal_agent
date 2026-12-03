"""Runs one agent query and normalizes SDK messages into UI events. Every agent run goes through here."""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from typing import Any

from claude_agent_sdk import (
    AssistantMessage,
    ClaudeAgentOptions,
    RateLimitEvent,
    ResultError,
    ResultMessage,
    StreamEvent,
    TextBlock,
    ToolUseBlock,
    UserMessage,
    query,
)

from .bus import Bus
from .store import Store

SUMMARY_KEYS = ("command", "file_path", "path", "pattern", "query", "url", "description", "title")


async def _prompt_stream(
    prompt: str, prompt_uuid: str, images: list[dict[str, Any]] | None,
) -> AsyncIterator[dict[str, Any]]:
    # The streamed form of a prompt: the transcript entry gets a UUID we know, and images can go along.
    content: str | list[dict[str, Any]] = [{"type": "text", "text": prompt}, *images] if images else prompt
    yield {
        "type": "user", "session_id": "", "uuid": prompt_uuid,
        "message": {"role": "user", "content": content}, "parent_tool_use_id": None,
    }


async def _messages(
    prompt: str, options: ClaudeAgentOptions, prompt_uuid: str | None = None,
    images: list[dict[str, Any]] | None = None,
) -> AsyncIterator[Any]:
    """SDK messages, ending quietly after an error result.

    When Claude Code ends with an error result (turn limit, usage limit, API error) the SDK yields
    the ResultMessage and then raises ResultError. The result already carries the details.
    """
    got_error_result = False
    try:
        streamed = prompt_uuid or images
        stream = _prompt_stream(prompt, prompt_uuid or str(uuid.uuid4()), images) if streamed else prompt
        async for message in query(prompt=stream, options=options):
            if isinstance(message, ResultMessage) and message.is_error:
                got_error_result = True
            yield message
    except ResultError:
        if not got_error_result:
            raise


def context_tokens(usage: dict[str, Any] | None) -> int | None:
    """How much of the context window one API call used: its whole input, cached or not."""
    if not usage:
        return None
    return sum(usage.get(k) or 0 for k in ("input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens"))


def context_window(model_usage: dict[str, Any] | None, model: str | None) -> int | None:
    """The context window of the model that answered (subagents may have used others)."""
    if not model_usage:
        return None
    entry = model_usage.get(model or "") or max(model_usage.values(), key=lambda u: u.get("contextWindow") or 0)
    return entry.get("contextWindow") or None


def summarize_tool(name: str, args: dict[str, Any]) -> str:
    for key in SUMMARY_KEYS:
        if value := args.get(key):
            return str(value)[:300]
    return ""


async def run_agent(
    options: ClaudeAgentOptions, prompt: str, store: Store, bus: Bus, kind: str, ref: str | None,
    prompt_uuid: str | None = None, images: list[dict[str, Any]] | None = None,
) -> AsyncIterator[dict[str, Any]]:
    """Yield events: delta, text, tool, result, and session (the session ID, as soon as a main-thread
    message reveals it, so a stopped turn still knows its session). Records cost; pushes rate limits
    to the bus. prompt_uuid, if given, becomes the prompt's transcript UUID (for rewinding); images
    (Messages API image blocks) go along with the prompt. The result reports how full the context
    window was after the last main-thread reply."""
    run_id = store.start_run(kind, ref)
    result: ResultMessage | None = None
    session_id: str | None = None
    last_main: AssistantMessage | None = None
    try:
        async for message in _messages(prompt, options, prompt_uuid, images):
            if (
                isinstance(message, (AssistantMessage, UserMessage)) and not message.parent_tool_use_id
                and (sid := getattr(message, "session_id", None)) and sid != session_id
            ):
                session_id = sid
                yield {"type": "session", "session_id": sid}
            if isinstance(message, StreamEvent):
                event = message.event
                delta = event.get("delta", {})
                if (
                    message.parent_tool_use_id is None
                    and event.get("type") == "content_block_delta"
                    and delta.get("type") == "text_delta"
                ):
                    yield {"type": "delta", "text": delta["text"]}
            elif isinstance(message, AssistantMessage):
                agent = "subagent" if message.parent_tool_use_id else "main"
                if agent == "main" and message.usage:
                    last_main = message
                for block in message.content:
                    if isinstance(block, TextBlock) and block.text.strip():
                        yield {"type": "text", "agent": agent, "text": block.text}
                    elif isinstance(block, ToolUseBlock):
                        yield {
                            "type": "tool",
                            "agent": agent,
                            "name": block.name,
                            "summary": summarize_tool(block.name, block.input),
                            "subagent": block.input.get("subagent_type"),
                        }
            elif isinstance(message, RateLimitEvent):
                windows = (message.rate_limit_info.raw or {}).get("unifiedWindows")
                if windows:
                    bus.rate_limits = windows
                    await bus.publish({"type": "rate_limit", "windows": windows})
            elif isinstance(message, ResultMessage):
                result = message
                yield {
                    "type": "result",
                    "is_error": message.is_error,
                    "num_turns": message.num_turns,
                    "cost_usd": message.total_cost_usd,
                    "errors": message.errors,
                    "session_id": message.session_id,
                    "structured_output": message.structured_output,
                    "result": message.result,
                    "context_tokens": context_tokens(last_main.usage) if last_main else None,
                    "context_window": context_window(message.model_usage, last_main.model if last_main else None),
                }
    finally:
        store.finish_run(
            run_id,
            result.num_turns if result else 0,
            result.total_cost_usd if result else None,
            result.is_error if result else True,
        )
