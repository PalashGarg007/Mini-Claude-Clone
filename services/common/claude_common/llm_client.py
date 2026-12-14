"""Thin client for llama-server: the ONLY module that knows the model server exists.

  generation : POST /v1/chat/completions (OpenAI-compatible, stream=true)
  admission  : POST /tokenize            (exact input-token counts; chars/4 undercounts
                                          digit-heavy text by more than 2x, see the testing notebook)
  operations : GET /health, /metrics, /slots

Swap llama-server for vLLM or a hosted API by rewriting this file only. Errors
come back as LlmError with a `kind` the gateway maps to HTTP status codes and
to the retryable flag the UI uses.

SimFaults ("poison pill", SIM_* env, off by default): because every generation passes
through here, this is the one place to make a fast laptop behave like a slow, flaky
Fargate task: a slower first token and decode, streams cut mid-answer, and 503s as if
the task were still loading. The gateway refuses SIM_* inside ECS.
"""
import asyncio
import json
import math
import random
import re
import time
from dataclasses import dataclass, field
from typing import AsyncIterator, List, Optional, Union

import anyio
import httpx


@dataclass
class Delta:
    text: str


@dataclass
class Thinking:
    text: str


@dataclass
class Usage:
    prompt_tokens: int
    completion_tokens: int
    cached_tokens: int = 0
    prompt_ms: float = 0.0
    predicted_per_second: float = 0.0


@dataclass
class Done:
    finish_reason: Optional[str]


Event = Union[Delta, Thinking, Usage, Done]

# kind -> (HTTP status to surface, retryable?)
ERROR_KINDS = {
    "unreachable": (503, True),          # connection refused: llama-server down or restarting
    "loading": (503, True),              # llama-server answers 503 while the model loads
    "timeout_first_token": (504, True),  # queueing inside llama + prefill took too long
    "timeout_inter_token": (504, True),  # stream went silent mid-answer
    "interrupted": (502, True),          # connection dropped mid-stream (crash, OOM kill)
    "context_exceeded": (413, False),    # prompt + max_tokens does not fit ctx_per_slot
    "upstream": (502, False),            # anything else llama-server rejected
}


class LlmError(Exception):
    def __init__(self, kind: str, detail: str = "", n_prompt_tokens: Optional[int] = None):
        super().__init__("{}: {}".format(kind, detail))
        self.kind = kind
        self.detail = detail
        self.status, self.retryable = ERROR_KINDS.get(kind, (502, False))
        self.n_prompt_tokens = n_prompt_tokens


@dataclass
class SimFaults:
    first_token_delay_s: float = 0.0   # extra prefill time (Fargate CPU prefill is slower)
    token_delay_s: float = 0.0         # extra time per streamed token (slower decode)
    interrupt_rate: float = 0.0        # fraction of streams cut mid-answer (task killed, OOM)
    unavailable_rate: float = 0.0      # fraction of requests answered 503 "loading" (cold start)
    rng: random.Random = field(default_factory=random.Random, repr=False)

    @classmethod
    def from_settings(cls, s) -> "SimFaults":
        return cls(s.sim_first_token_delay_ms / 1000, s.sim_token_delay_ms / 1000,
                   s.sim_interrupt_rate, s.sim_unavailable_rate)

    @property
    def enabled(self) -> bool:
        return any((self.first_token_delay_s, self.token_delay_s, self.interrupt_rate, self.unavailable_rate))

    def public(self) -> dict:
        return {"enabled": self.enabled, "first_token_delay_ms": self.first_token_delay_s * 1000,
                "token_delay_ms": self.token_delay_s * 1000, "interrupt_rate": self.interrupt_rate,
                "unavailable_rate": self.unavailable_rate}


PROM_LINE = re.compile(r"^(llamacpp:[a-z_]+)(?:\{[^}]*\})?\s+([0-9.eE+-]+)$")


def parse_prometheus(text: str) -> dict:
    out = {}
    for line in text.splitlines():
        m = PROM_LINE.match(line.strip())
        if m:
            out[m.group(1)] = float(m.group(2))
    return out


def estimate_tokens(text: str) -> int:
    """Pessimistic fallback when /tokenize is unavailable: ~2 chars/token covers digits and code."""
    return max(1, math.ceil(len(text) / 2))


class LlmClient:
    def __init__(self, base_url: str, http: httpx.AsyncClient, connect_timeout_s: float = 2.0,
                 first_token_timeout_s: float = 120.0, inter_token_timeout_s: float = 60.0,
                 sim: Optional[SimFaults] = None):
        self.sim = sim or SimFaults()
        self.base_url = base_url.rstrip("/")
        self.http = http
        self.connect_timeout_s = connect_timeout_s
        self.first_token_timeout_s = first_token_timeout_s
        self.inter_token_timeout_s = inter_token_timeout_s

    # ------------------------------------------------------------------ generation
    async def stream_chat(self, messages: List[dict], max_tokens: int, temperature: float = 0.7,
                          enable_thinking: bool = False, first_token_timeout_s: Optional[float] = None
                          ) -> AsyncIterator[Event]:
        payload = {
            "messages": messages,
            "max_tokens": max_tokens,
            "stream": True,
            "stream_options": {"include_usage": True},
            "temperature": temperature,
            "cache_prompt": True,   # reuse the slot's KV for the shared prefix (chat history)
            "chat_template_kwargs": {"enable_thinking": enable_thinking},
        }
        first_deadline = first_token_timeout_s or self.first_token_timeout_s
        # Read timeouts are enforced per line below (first token vs inter-token), so the
        # httpx read timeout is only a generous outer bound.
        timeout = httpx.Timeout(connect=self.connect_timeout_s, read=max(first_deadline, self.inter_token_timeout_s) + 5,
                                write=10.0, pool=5.0)
        started = time.monotonic()
        got_token = False
        finish_reason = None
        resp = None
        sim = self.sim
        if sim.unavailable_rate and sim.rng.random() < sim.unavailable_rate:
            raise LlmError("loading", "simulated: task still loading (SIM_UNAVAILABLE_RATE)")
        # cut after 1..max_tokens-1 tokens, so the cut lands before the last token (fix from
        # the windows branch); answers that end early are cut at their end (below), so the
        # real interrupt rate equals SIM_INTERRUPT_RATE whatever the answer length
        cut_after = (sim.rng.randint(1, max(1, max_tokens - 1)) if sim.interrupt_rate
                     and sim.rng.random() < sim.interrupt_rate else None)
        sent = 0
        try:
            request = self.http.build_request("POST", self.base_url + "/v1/chat/completions", json=payload,
                                              timeout=timeout)
            resp = await self.http.send(request, stream=True)
            if resp.status_code != 200:
                raise await self._error_from_response(resp)
            lines = resp.aiter_lines()
            while True:
                if got_token:
                    wait = self.inter_token_timeout_s
                    kind = "timeout_inter_token"
                else:
                    wait = max(0.001, first_deadline - (time.monotonic() - started))
                    kind = "timeout_first_token"
                try:
                    line = await asyncio.wait_for(lines.__anext__(), timeout=wait)
                except StopAsyncIteration:
                    break
                except asyncio.TimeoutError:
                    raise LlmError(kind, "no data for {:.0f}s".format(wait))
                if not line.startswith("data: "):
                    continue
                data = line[6:].strip()
                if data == "[DONE]":
                    break
                try:
                    obj = json.loads(data)
                except json.JSONDecodeError:
                    continue
                if "error" in obj:
                    raise LlmError("upstream", str(obj["error"])[:300])
                usage = obj.get("usage")
                if usage:
                    timings = obj.get("timings") or {}
                    yield Usage(
                        prompt_tokens=int(usage.get("prompt_tokens") or 0),
                        completion_tokens=int(usage.get("completion_tokens") or 0),
                        cached_tokens=int((usage.get("prompt_tokens_details") or {}).get("cached_tokens") or 0),
                        prompt_ms=float(timings.get("prompt_ms") or 0.0),
                        predicted_per_second=float(timings.get("predicted_per_second") or 0.0),
                    )
                for choice in obj.get("choices") or []:
                    delta = choice.get("delta") or {}
                    if (delta.get("reasoning_content") or delta.get("content")) and sim.enabled:
                        if cut_after is not None and sent >= cut_after:
                            raise LlmError("interrupted", "simulated: stream cut (SIM_INTERRUPT_RATE)")
                        delay = sim.token_delay_s + (sim.first_token_delay_s if sent == 0 else 0.0)
                        if delay:
                            await asyncio.sleep(delay)
                        sent += 1
                    if delta.get("reasoning_content"):
                        got_token = True
                        yield Thinking(delta["reasoning_content"])
                    if delta.get("content"):
                        got_token = True
                        yield Delta(delta["content"])
                    if choice.get("finish_reason"):
                        finish_reason = choice["finish_reason"]
            if cut_after is not None:
                # the answer ended before the chosen cut point: drop the connection at the
                # end instead, like a task killed just before it finished
                raise LlmError("interrupted", "simulated: stream cut at the end (SIM_INTERRUPT_RATE)")
        except httpx.ConnectError as exc:
            raise LlmError("unreachable", type(exc).__name__)
        except httpx.ConnectTimeout as exc:
            raise LlmError("unreachable", type(exc).__name__)
        except (httpx.RemoteProtocolError, httpx.ReadError) as exc:
            raise LlmError("interrupted", type(exc).__name__)
        except httpx.TimeoutException as exc:
            raise LlmError("timeout_inter_token" if got_token else "timeout_first_token", type(exc).__name__)
        finally:
            if resp is not None:
                # Closing the upstream stream is what makes llama-server free the slot.
                # Shielded: under Starlette/anyio, cancellation is level-triggered, so an
                # unshielded await here would be cancelled before the socket closes.
                with anyio.CancelScope(shield=True):
                    await resp.aclose()
        yield Done(finish_reason)

    async def complete(self, messages: List[dict], max_tokens: int, temperature: float = 0.3) -> str:
        """Non-streaming convenience built on stream_chat (used for titles)."""
        parts = []
        async for ev in self.stream_chat(messages, max_tokens, temperature):
            if isinstance(ev, Delta):
                parts.append(ev.text)
        return "".join(parts)

    @staticmethod
    async def _error_from_response(resp: httpx.Response) -> LlmError:
        body = (await resp.aread()).decode("utf-8", errors="replace")
        try:
            err = json.loads(body).get("error") or {}
        except (ValueError, AttributeError):
            err = {}
        if resp.status_code == 503:
            return LlmError("loading", body[:200])
        if err.get("type") == "exceed_context_size_error":
            return LlmError("context_exceeded", err.get("message", ""), err.get("n_prompt_tokens"))
        return LlmError("upstream", "HTTP {}: {}".format(resp.status_code, body[:300]))

    # ------------------------------------------------------------------ admission
    async def tokenize(self, text: str) -> int:
        """Exact token count from the model's own tokenizer, or a pessimistic estimate."""
        try:
            resp = await self.http.post(self.base_url + "/tokenize",
                                        json={"content": text, "add_special": False}, timeout=5.0)
            if resp.status_code == 200:
                return len(resp.json()["tokens"])
        except (httpx.HTTPError, ValueError, KeyError):
            pass
        return estimate_tokens(text)

    # ------------------------------------------------------------------ operations
    async def health(self) -> int:
        try:
            return (await self.http.get(self.base_url + "/health", timeout=3.0)).status_code
        except httpx.HTTPError:
            return 0

    async def metrics(self) -> dict:
        resp = await self.http.get(self.base_url + "/metrics", timeout=3.0)
        resp.raise_for_status()
        return parse_prometheus(resp.text)

    async def metrics_text(self) -> str:
        return (await self.http.get(self.base_url + "/metrics", timeout=5.0)).text

    async def slots(self) -> list:
        resp = await self.http.get(self.base_url + "/slots", timeout=5.0)
        resp.raise_for_status()
        return resp.json()
