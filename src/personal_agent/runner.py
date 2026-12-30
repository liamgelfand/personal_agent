"""Runs one agent query and normalizes SDK messages into UI events. Every agent run goes through here."""

from __future__ import annotations

import asyncio
import re
import time
import uuid
from collections.abc import AsyncIterator
from dataclasses import replace
from typing import Any

from claude_agent_sdk import (
    AssistantMessage,
    ClaudeAgentOptions,
    RateLimitEvent,
    ResultMessage,
    StreamEvent,
    TextBlock,
    ToolUseBlock,
    UserMessage,
    query,
)

from .bus import Bus
from .store import Store

_pending: set[asyncio.Future[Any]] = set()  # usage notices on their way out (kept from garbage collection)
# Claude Code's reply when the plan's usage limit is hit, e.g. "You've hit your session limit · resets 2pm (...)".
LIMIT_TEXT = re.compile(r"\bhit your (?:\w+ )*limit\b", re.IGNORECASE)
# The longest single message accepted from Claude Code. The SDK's default of 1 MB is too small: an image or PDF
# an agent reads arrives base64-encoded (images twice over), and one oversized message ends the whole run.
MAX_MESSAGE_BYTES = 64 * 1024 * 1024


class UsageLimitReached(RuntimeError):
    """A run ended because the plan's usage limit was reached; the message is Claude Code's own notice."""


def limit_notice(text: str) -> str | None:
    """Claude Code's usage-limit notice, tidied for display, if `text` is one."""
    text = text.strip()
    if len(text) > 200 or not LIMIT_TEXT.search(text):
        return None
    when = text.split("·", 1)[1].strip().rstrip(".") if "·" in text else ""
    return f"Usage limit reached. {when[:1].upper()}{when[1:]}." if when else "Usage limit reached."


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
    the ResultMessage and then raises (ResultError, or ProcessError as the CLI exits 1). The result
    already carries the details, so whatever is raised after it is dropped.
    """
    if options.max_buffer_size is None:
        options = replace(options, max_buffer_size=MAX_MESSAGE_BYTES)
    got_error_result = False
    try:
        streamed = prompt_uuid or images
        stream = _prompt_stream(prompt, prompt_uuid or str(uuid.uuid4()), images) if streamed else prompt
        async for message in query(prompt=stream, options=options):
            if isinstance(message, ResultMessage) and message.is_error:
                got_error_result = True
            yield message
    except Exception:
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


def run_cost(session_total: float | None, before: float | None) -> float | None:
    """A run's own cost. Claude Code reports the session's running total, which for a resumed
    session includes every earlier run; take off what the session had cost before this run."""
    if session_total is None or before is None or session_total < before:
        return session_total
    return session_total - before


TOKEN_KINDS = ("input_tokens", "cache_write_tokens", "cache_read_tokens", "output_tokens")
# Price of each token kind relative to plain input (store.WEIGHTED_TOKENS, in SQL).
TOKEN_WEIGHTS = {"input_tokens": 1, "cache_write_tokens": 2, "cache_read_tokens": 0.1, "output_tokens": 5}
PROGRESS_INTERVAL_S = 1.5  # live usage updates per run, at most one per this
LIMIT_ESTIMATE_DAYS = 7  # how far back the limit-per-dollar estimate looks


def run_tokens(usage: dict[str, Any] | None) -> dict[str, int] | None:
    """The tokens a run used, summed over its API calls, by kind (cache writes and reads apart)."""
    if not usage:
        return None
    return {
        "input_tokens": usage.get("input_tokens") or 0,
        "cache_write_tokens": usage.get("cache_creation_input_tokens") or 0,
        "cache_read_tokens": usage.get("cache_read_input_tokens") or 0,
        "output_tokens": usage.get("output_tokens") or 0,
    }


class LiveUsage:
    """A run's usage while it goes, from each model call's usage: an estimate until the result.

    One API response can arrive as several messages (one per content block) with the same ID;
    the last one counts. Cost comes from each model's recent dollars per weighted token.
    """

    def __init__(self, unit_costs: dict[str, float], per_dollar: float | None):
        self.unit_costs, self.per_dollar = unit_costs, per_dollar
        self.calls: dict[str, tuple[str, dict[str, int]]] = {}
        self.published = 0.0

    def add(self, message_id: str, model: str, usage: dict[str, Any]) -> None:
        if tokens := run_tokens(usage):
            self.calls[message_id] = (model, tokens)

    def snapshot(self) -> dict[str, Any]:
        tokens = dict.fromkeys(TOKEN_KINDS, 0)
        cost: float | None = 0.0
        for model, counts in self.calls.values():
            for kind in TOKEN_KINDS:
                tokens[kind] += counts[kind]
            rate = self.unit_costs.get(model)  # none yet for a model never used before: tokens only
            weighted = sum(counts[k] * w for k, w in TOKEN_WEIGHTS.items())
            cost = cost + rate * weighted if cost is not None and rate else None
        return {
            "tokens": tokens,
            "calls": len(self.calls),
            "cost_usd": cost,
            "limit_share": cost * self.per_dollar if cost is not None and self.per_dollar else None,
        }

    def due(self) -> bool:
        """At most one progress update per PROGRESS_INTERVAL_S."""
        now = time.monotonic()
        if now - self.published < PROGRESS_INTERVAL_S:
            return False
        self.published = now
        return True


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
    message reveals it, so a stopped turn still knows its session). Records cost and tokens; pushes rate limits
    to the bus. prompt_uuid, if given, becomes the prompt's transcript UUID (for rewinding); images
    (Messages API image blocks) go along with the prompt. The result reports how full the context
    window was after the last main-thread reply."""
    run_id = store.start_run(kind, ref)
    live = LiveUsage(store.unit_costs(), store.limit_per_dollar(time.time() - LIMIT_ESTIMATE_DAYS * 86400))
    result: ResultMessage | None = None
    session_id: str | None = None
    last_main: AssistantMessage | None = None
    cost: float | None = None
    tokens: dict[str, int] | None = None
    model: str | None = None
    limit_5h: float | None = None
    limit: str | None = None  # the usage-limit notice, when the run was refused for that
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
                if message.usage and message.message_id:
                    live.add(message.message_id, message.model, message.usage)
                    if live.due():
                        await bus.publish({"type": "run_progress", "run_id": run_id, "kind": kind, "ref": ref,
                                           "model": message.model, **live.snapshot()})
                for block in message.content:
                    if isinstance(block, TextBlock) and block.text.strip():
                        if message.model == "<synthetic>" and (notice := limit_notice(block.text)):
                            limit = notice
                            yield {"type": "limit", "message": notice}
                        else:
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
                    store.add_limit_readings(windows)
                    if limit_5h is None and isinstance(windows.get("five_hour"), dict):
                        limit_5h = windows["five_hour"].get("utilization")
                    await bus.publish({"type": "rate_limit", "windows": windows})
            elif isinstance(message, ResultMessage):
                result = message
                before = None
                if options.resume:
                    before = store.session_cost(options.resume)
                    if before is None:
                        before = store.legacy_session_cost(kind, ref)
                cost = run_cost(message.total_cost_usd, before)
                tokens = run_tokens(message.usage)
                model = (last_main.model if last_main else None) or next(iter(message.model_usage or {}), None)
                yield {
                    "type": "result",
                    "is_error": message.is_error,
                    "num_turns": message.num_turns,
                    "cost_usd": cost,
                    "session_cost_usd": message.total_cost_usd,
                    "tokens": tokens,
                    "model": model,
                    "duration_ms": message.duration_ms,
                    "errors": message.errors,
                    "limit": limit if message.is_error else None,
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
            cost,
            result.is_error if result else True,
            session_id=result.session_id if result else None,
            session_cost=result.total_cost_usd if result else None,
            model=model,
            limit_5h=limit_5h,
            **(tokens or {}),
        )
        # Not awaited: this runs while a stopped run unwinds too, where awaiting could be cut short.
        notice = asyncio.ensure_future(bus.publish({"type": "usage_changed", "kind": kind, "ref": ref}))
        _pending.add(notice)
        notice.add_done_callback(_pending.discard)
