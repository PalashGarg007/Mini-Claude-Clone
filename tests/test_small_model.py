"""Small background model: titles and summaries never take a main-model slot.

A second fake llama-server plays Qwen3.5-0.8B. Titles/summaries go there; /v1 jobs (user work)
and every chat answer stay on the main model; if the small model is down, background work falls
back to the main model at background priority.
"""
import json

import httpx
import pytest
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, PlainTextResponse, StreamingResponse

import fake_llama
from conftest import API_KEY, ServerThread, free_port

SMALL = {"requests": [], "health": 200}
small_app = FastAPI()


@small_app.get("/health")
async def health():
    return JSONResponse({"status": "ok"}, status_code=SMALL["health"])


@small_app.get("/metrics")
async def metrics():
    return PlainTextResponse("llamacpp:requests_processing 0\nllamacpp:requests_deferred 0\n")


@small_app.post("/tokenize")
async def tokenize(request: Request):
    return {"tokens": list(range(max(1, len((await request.json()).get("content", "")) // 3)))}


@small_app.post("/v1/chat/completions")
async def completions(request: Request):
    SMALL["requests"].append(await request.json())

    async def gen():
        for tok in ["Small", " Title"]:
            yield "data: {}\n\n".format(json.dumps({"choices": [{"index": 0, "delta": {"content": tok}}]}))
        yield "data: {}\n\n".format(json.dumps({"choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]}))
        yield "data: {}\n\n".format(json.dumps({"choices": [], "usage": {"prompt_tokens": 9, "completion_tokens": 2}}))
        yield "data: [DONE]\n\n"
    return StreamingResponse(gen(), media_type="text/event-stream")


@pytest.fixture
def small():
    SMALL.update(requests=[], health=200)
    with ServerThread(small_app, free_port()) as srv:
        yield srv


INTERNAL = {"x-internal-token": "dev-internal-token"}


def _complete(c, purpose):
    return c.post("/internal/complete", headers=INTERNAL,
                  json={"messages": [{"role": "user", "content": "title this"}], "max_tokens": 16, "purpose": purpose})


def test_titles_go_to_the_small_model_jobs_to_the_main_one(gateway_factory, small):
    gw = gateway_factory(BACKGROUND_INFERENCE_URL=small.url)
    with httpx.Client(base_url=gw.url, timeout=20) as c:
        from conftest import wait_until
        assert wait_until(lambda: c.get("/internal/capacity", headers=INTERNAL).json()["small_ok"], 5)
        cap = c.get("/internal/capacity", headers=INTERNAL).json()
        assert cap["small_model"] is True and cap["background_ok"] is True
        r = _complete(c, "title").json()
        assert r["model"] == "small" and r["text"] == "Small Title"
        assert len(SMALL["requests"]) == 1 and fake_llama.OBS["requests"] == []      # no main slot used
        r = _complete(c, "job").json()
        assert r["model"] == "main" and len(fake_llama.OBS["requests"]) == 1           # user work: main model
        body = {"messages": [{"role": "user", "content": "hi"}], "max_tokens": 5}
        assert c.post("/v1/chat", json=body, headers={"x-api-key": API_KEY}).status_code == 200
        assert len(SMALL["requests"]) == 1                                              # chat never goes there


def test_small_model_down_means_fallback_to_the_main_model(gateway_factory, small):
    gw = gateway_factory(BACKGROUND_INFERENCE_URL=small.url)
    with httpx.Client(base_url=gw.url, timeout=20) as c:
        from conftest import wait_until
        assert wait_until(lambda: c.get("/internal/capacity", headers=INTERNAL).json()["small_ok"], 5)
        SMALL["health"] = 503                                    # loading / crashed
        assert wait_until(lambda: not c.get("/internal/capacity", headers=INTERNAL).json()["small_ok"], 5)
        r = _complete(c, "summary").json()
        assert r["model"] == "main" and r["text"] == "Hello there!"
        assert c.get("/internal/capacity", headers=INTERNAL).json()["background_ok"] is True   # main is free


def test_without_a_small_model_nothing_changes(client):
    cap = client.get("/internal/capacity", headers=INTERNAL).json()
    assert cap["small_model"] is False and cap["small_ok"] is False
    assert _complete(client, "title").json()["model"] == "main"
