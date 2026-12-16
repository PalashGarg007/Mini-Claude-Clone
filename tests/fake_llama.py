"""A fake llama-server for tests: same endpoints and wire format, controllable behavior.

FAKE knobs (mutate between tests; reset() restores defaults):
  prefill_s        silence before the first token (CPU prefill)
  token_s          delay between tokens
  tokens           the answer, one list item per streamed chunk
  drop_after       close the connection abruptly after N tokens (crash / OOM kill)
  health_status    200 normally, 503 while "loading"
  overflow_once    the next request gets 400 exceed_context_size_error
  deferred         value reported as llamacpp:requests_deferred
Observed: inflight, max_inflight, completed, cancelled, requests (payloads).
"""
import asyncio
import json
import threading

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, PlainTextResponse, StreamingResponse

DEFAULTS = dict(prefill_s=0.0, token_s=0.0, tokens=["Hello", " there", "!"], drop_after=None, health_status=200,
                overflow_once=False, deferred=0, cached_tokens=0, tokens_predicted=None)
FAKE = dict(DEFAULTS)
OBS = dict(inflight=0, max_inflight=0, completed=0, cancelled=0, requests=[])
_lock = threading.Lock()


def reset():
    FAKE.clear()
    FAKE.update(DEFAULTS)
    FAKE["tokens"] = list(DEFAULTS["tokens"])
    OBS.update(inflight=0, max_inflight=0, completed=0, cancelled=0, requests=[])


app = FastAPI()


def count_tokens(text: str) -> int:
    return max(1, len(text) // 3)


@app.get("/health")
async def health():
    code = FAKE["health_status"]
    return JSONResponse({"status": "ok" if code == 200 else "loading"}, status_code=code)


@app.post("/tokenize")
async def tokenize(request: Request):
    body = await request.json()
    return {"tokens": list(range(count_tokens(body.get("content", ""))))}


@app.get("/metrics")
async def metrics():
    text = "llamacpp:requests_processing {}\nllamacpp:requests_deferred {}\n".format(OBS["inflight"], FAKE["deferred"])
    if FAKE["tokens_predicted"] is not None:          # a counter that does not move = a stalled llama
        text += "llamacpp:tokens_predicted_total {}\n".format(FAKE["tokens_predicted"])
    return PlainTextResponse(text)


@app.get("/slots")
async def slots():
    return [{"id": 0, "n_ctx": 4096, "is_processing": OBS["inflight"] > 0}]


@app.post("/v1/chat/completions")
async def completions(request: Request):
    body = await request.json()
    OBS["requests"].append(body)
    if FAKE["overflow_once"]:
        FAKE["overflow_once"] = False
        return JSONResponse({"error": {"code": 400, "type": "exceed_context_size_error", "n_prompt_tokens": 9999,
                                       "n_ctx": 4096, "message": "request exceeds the available context size"}},
                            status_code=400)
    prompt_tokens = sum(count_tokens(m.get("content", "")) for m in body["messages"])
    tokens = FAKE["tokens"][: body.get("max_tokens", 9999)]

    async def gen():
        with _lock:
            OBS["inflight"] += 1
            OBS["max_inflight"] = max(OBS["max_inflight"], OBS["inflight"])
        done = False
        try:
            await asyncio.sleep(FAKE["prefill_s"])
            for i, tok in enumerate(tokens):
                if FAKE["drop_after"] is not None and i >= FAKE["drop_after"]:
                    raise RuntimeError("simulated crash")
                chunk = {"choices": [{"index": 0, "delta": {"content": tok}, "finish_reason": None}]}
                yield "data: {}\n\n".format(json.dumps(chunk))
                await asyncio.sleep(FAKE["token_s"])
            yield "data: {}\n\n".format(json.dumps({"choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]}))
            yield "data: {}\n\n".format(json.dumps({"choices": [], "usage": {
                "prompt_tokens": prompt_tokens, "completion_tokens": len(tokens), "prompt_tokens_details": {"cached_tokens": FAKE["cached_tokens"]}},
                "timings": {"prompt_ms": 10.0, "predicted_per_second": 20.0}}))
            yield "data: [DONE]\n\n"
            done = True
        finally:
            with _lock:
                OBS["inflight"] -= 1
                OBS["completed" if done else "cancelled"] += 1

    return StreamingResponse(gen(), media_type="text/event-stream")
