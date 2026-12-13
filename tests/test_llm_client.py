"""Thin client against the fake llama-server over real HTTP."""
import httpx
import pytest

import fake_llama
from claude_common.llm_client import Delta, Done, LlmClient, LlmError, Usage


async def _collect(client, **kw):
    events = []
    async for ev in client.stream_chat([{"role": "user", "content": "hi"}], max_tokens=50, **kw):
        events.append(ev)
    return events


async def test_stream_yields_deltas_usage_done(llama):
    async with httpx.AsyncClient() as http:
        events = await _collect(LlmClient(llama.url, http))
    assert "".join(e.text for e in events if isinstance(e, Delta)) == "Hello there!"
    usage = [e for e in events if isinstance(e, Usage)][0]
    assert usage.completion_tokens == 3 and isinstance(events[-1], Done) and events[-1].finish_reason == "stop"
    assert fake_llama.OBS["requests"][0]["cache_prompt"] is True
    assert fake_llama.OBS["requests"][0]["chat_template_kwargs"] == {"enable_thinking": False}


async def test_first_token_timeout(llama):
    fake_llama.FAKE["prefill_s"] = 2
    async with httpx.AsyncClient() as http:
        with pytest.raises(LlmError) as exc:
            await _collect(LlmClient(llama.url, http, first_token_timeout_s=0.3))
    assert exc.value.kind == "timeout_first_token" and exc.value.status == 504 and exc.value.retryable


async def test_inter_token_timeout(llama):
    fake_llama.FAKE.update(token_s=1.5, tokens=["a", "b", "c"])
    async with httpx.AsyncClient() as http:
        with pytest.raises(LlmError) as exc:
            await _collect(LlmClient(llama.url, http, inter_token_timeout_s=0.3))
    assert exc.value.kind == "timeout_inter_token"


async def test_crash_mid_stream_is_interrupted_and_retryable(llama):
    fake_llama.FAKE.update(drop_after=2, tokens=["a", "b", "c", "d"])
    async with httpx.AsyncClient() as http:
        got = []
        with pytest.raises(LlmError) as exc:
            async for ev in LlmClient(llama.url, http).stream_chat([{"role": "user", "content": "x"}], 50):
                if isinstance(ev, Delta):
                    got.append(ev.text)
    assert got == ["a", "b"] and exc.value.kind == "interrupted" and exc.value.retryable


async def test_context_exceeded_maps_to_413(llama):
    fake_llama.FAKE["overflow_once"] = True
    async with httpx.AsyncClient() as http:
        with pytest.raises(LlmError) as exc:
            await _collect(LlmClient(llama.url, http))
    assert exc.value.kind == "context_exceeded" and exc.value.status == 413 and exc.value.n_prompt_tokens == 9999


async def test_unreachable_and_loading():
    async with httpx.AsyncClient() as http:
        with pytest.raises(LlmError) as exc:
            await _collect(LlmClient("http://127.0.0.1:9", http))
        assert exc.value.kind == "unreachable" and exc.value.retryable
        assert await LlmClient("http://127.0.0.1:9", http).health() == 0


async def test_tokenize_exact_and_fallback(llama):
    async with httpx.AsyncClient() as http:
        assert await LlmClient(llama.url, http).tokenize("x" * 30) == 10
        assert await LlmClient("http://127.0.0.1:9", http).tokenize("1234567890") == 5     # pessimistic chars/2
