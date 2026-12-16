"""The one generation path every route shares: admission -> llama stream -> safety -> stats.

    generate()        acquires (or receives) an admission ticket, streams from the thin
                      client, applies the safety hold-back, fills `stats`, and ALWAYS
                      releases the ticket (even when the client disconnects).
    with_heartbeat()  runs a generator in a task and yields HEARTBEAT whenever nothing
                      arrived for `interval` seconds, so proxies never see a silent
                      connection: during queueing, during a long CPU prefill, and during
                      generation. SSE sends ": ping"; non-streaming JSON sends a space
                      (leading whitespace is valid JSON). Stops early on a STOP message.
"""
import asyncio
import contextlib

import anyio
import time
from dataclasses import dataclass, field
from typing import List, Optional

from claude_common.admission import USER, Admission, Ticket
from claude_common.llm_client import Delta, Done, LlmClient, Thinking, Usage
from claude_common.safety import HoldBack, SafetyFilter

HEARTBEAT = object()


class Stopped(Exception):
    """The user pressed Stop (POST /api/chats/{id}/stop)."""


@dataclass
class GenRequest:
    route: str                      # chat | v1 | internal
    principal: str
    messages: List[dict]
    max_tokens: int
    prompt_tokens: int              # exact (/tokenize) or pessimistic estimate
    priority: int = USER
    queue_timeout: float = 20.0
    apply_safety: bool = True


@dataclass
class Stats:
    start: float = field(default_factory=time.monotonic)
    queue_ms: Optional[float] = None
    ttft_ms: Optional[float] = None
    total_ms: Optional[float] = None
    output_tokens: int = 0
    prompt_tokens: int = 0
    cached_tokens: int = 0
    thinking_tokens: int = 0
    tokens_per_second: float = 0.0
    finish_reason: Optional[str] = None
    chunks: int = 0

    def finish(self) -> None:
        self.total_ms = round((time.monotonic() - self.start) * 1000, 1)
        if not self.output_tokens:
            self.output_tokens = self.chunks
        gen_s = max((self.total_ms - (self.ttft_ms or 0)) / 1000, 0.001)
        self.tokens_per_second = round(self.output_tokens / gen_s, 2) if self.output_tokens else 0.0

    def public(self) -> dict:
        return {"output_tokens": self.output_tokens, "thinking_tokens": self.thinking_tokens,
                "ttft_ms": round(self.ttft_ms, 1) if self.ttft_ms is not None else None,
                "total_ms": self.total_ms, "tokens_per_second": self.tokens_per_second,
                "queue_ms": self.queue_ms, "prompt_tokens": self.prompt_tokens, "cached_tokens": self.cached_tokens}


async def generate(admission: Admission, llm: LlmClient, safety: SafetyFilter, gr: GenRequest, stats: Stats,
                   long_threshold: int, temperature: float, enable_thinking: bool, ticket: Optional[Ticket] = None):
    """Async generator of ("delta", text) and ("blocked", reason). Raises Rejected / LlmError."""
    if ticket is None:
        ticket = await admission.acquire(gr.priority, long=gr.prompt_tokens >= long_threshold, timeout=gr.queue_timeout,
                                         est_s=admission.estimate(gr.prompt_tokens, gr.max_tokens))
    stats.queue_ms = round(ticket.waited_s * 1000, 1)
    hold = HoldBack(safety) if gr.apply_safety else None
    completed = False
    try:
        async for ev in llm.stream_chat(gr.messages, gr.max_tokens, temperature, enable_thinking):
            if isinstance(ev, Delta):
                stats.chunks += 1
                if stats.ttft_ms is None:
                    stats.ttft_ms = (time.monotonic() - stats.start) * 1000
                if hold is None:
                    yield ("delta", ev.text)
                    continue
                out, reason = hold.feed(ev.text)
                if reason:
                    yield ("blocked", reason)
                    return
                if out:
                    yield ("delta", out)
            elif isinstance(ev, Thinking):
                stats.thinking_tokens += 1
                if stats.ttft_ms is None:
                    stats.ttft_ms = (time.monotonic() - stats.start) * 1000
            elif isinstance(ev, Usage):
                stats.prompt_tokens = ev.prompt_tokens
                stats.output_tokens = ev.completion_tokens
                stats.cached_tokens = ev.cached_tokens
            elif isinstance(ev, Done):
                stats.finish_reason = ev.finish_reason
        if hold is not None:
            out, reason = hold.flush()
            if reason:
                yield ("blocked", reason)
                return
            if out:
                yield ("delta", out)
        completed = True
    finally:
        if completed and stats.ttft_ms is not None:     # teach the cost model what this request cost
            total_s = (time.monotonic() - stats.start)
            prefill_s = max(0.0, stats.ttft_ms / 1000 - (stats.queue_ms or 0) / 1000)
            admission.observe(stats.prompt_tokens, stats.cached_tokens, prefill_s, stats.output_tokens,
                              max(0.0, total_s - stats.ttft_ms / 1000))
        admission.release(ticket, completed=completed)


async def with_heartbeat(agen, interval: float, control: Optional[asyncio.Queue] = None):
    """Yield items from `agen`, or HEARTBEAT after `interval` idle seconds.

    The producer runs in its own task; leaving this generator for ANY reason
    (client disconnect, Stop, error) cancels that task, which closes the upstream
    HTTP stream, which makes llama-server free the slot."""
    queue = control or asyncio.Queue()

    async def pump():
        try:
            async for item in agen:
                await queue.put(("item", item))
            await queue.put(("end", None))
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - re-raised in the consumer
            await queue.put(("exc", exc))

    task = asyncio.create_task(pump())
    try:
        while True:
            try:
                kind, value = await asyncio.wait_for(queue.get(), timeout=interval)
            except asyncio.TimeoutError:
                yield HEARTBEAT
                continue
            if kind == "item":
                yield value
            elif kind == "end":
                return
            elif kind == "stop":
                raise Stopped()
            else:
                raise value
    finally:
        task.cancel()
        # Shielded so the producer's cleanup (closing the llama stream, releasing the
        # admission ticket) completes even though our own task is being cancelled.
        with anyio.CancelScope(shield=True):
            with contextlib.suppress(BaseException):
                await task
            with contextlib.suppress(BaseException):
                await agen.aclose()
