"""Internal endpoints for the worker (x-internal-token), plus auth bootstrap and debug.

The worker never calls llama-server directly: it goes through /internal/complete at
BACKGROUND priority, so the same admission control decides, and a title job can never
take a slot an interactive user is waiting for (no /slots race, one semaphore).
"""
from typing import List

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse, PlainTextResponse
from pydantic import BaseModel, Field

from claude_common.admission import BACKGROUND, Rejected
from claude_common.context import TEMPLATE_OVERHEAD
from claude_common.llm_client import LlmError

from .core import GenRequest, Stats, generate
from .guards import record, rejected
from .state import api_key_principal, get_state, internal_only

router = APIRouter()


class InternalComplete(BaseModel):
    messages: List[dict] = Field(min_length=1)
    max_tokens: int = Field(default=16, ge=1, le=256)


@router.get("/internal/capacity", dependencies=[Depends(internal_only)])
async def capacity(request: Request):
    st = get_state(request)
    a = st.admission
    return {"free_slots": a.free_slots, "queued_user": a.queued_user, "llama_deferred": st.llama_deferred,
            "llama_up": st.llama_up, "background_ok": st.llama_up and a.free_slots > 0 and a.queued_user == 0}


@router.post("/internal/complete", dependencies=[Depends(internal_only)])
async def internal_complete(body: InternalComplete, request: Request):
    st = get_state(request)
    prompt_tokens = await st.llm.tokenize("\n".join(str(m.get("content", "")) for m in body.messages))
    gr = GenRequest(route="internal", principal="worker", messages=body.messages, max_tokens=body.max_tokens,
                    prompt_tokens=prompt_tokens + TEMPLATE_OVERHEAD * len(body.messages), priority=BACKGROUND,
                    queue_timeout=5.0, apply_safety=False)
    stats = Stats()
    parts = []
    try:
        async for kind, value in generate(st.admission, st.llm, st.safety, gr, stats, st.s.long_prompt_tokens,
                                          0.3, False):
            if kind == "delta":
                parts.append(value)
    except Rejected as exc:
        raise rejected(exc)
    except LlmError as exc:
        stats.finish()
        record(st, "internal", stats, "error")
        return JSONResponse({"error": exc.kind, "retryable": exc.retryable}, status_code=exc.status)
    stats.finish()
    record(st, "internal", stats, "ok")
    return {"text": "".join(parts), **stats.public()}


# ---------------------------------------------------------------------- auth bootstrap
class DevLogin(BaseModel):
    username: str = Field(min_length=1, max_length=40, pattern=r"^[A-Za-z0-9 _.@\-]+$")


@router.get("/auth/config")
async def auth_config(request: Request):
    st = get_state(request)
    return {"mode": st.s.auth_mode, "region": st.s.cognito_region, "user_pool_id": st.s.cognito_pool_id,
            "client_id": st.s.cognito_client_id, "search_enabled": st.search.enabled,
            "ctx_per_slot": st.s.ctx_per_slot, "default_max_tokens": st.s.default_max_tokens}


@router.post("/auth/dev-login")
async def dev_login(body: DevLogin, request: Request):
    st = get_state(request)
    if st.s.auth_mode != "local" or st.auth.local is None:
        raise HTTPException(status_code=404)
    return {"token": st.auth.local.issue(body.username), "username": body.username.strip()}


# ---------------------------------------------------------------------- debug (API key)
@router.get("/debug/slots", dependencies=[Depends(api_key_principal)])
async def debug_slots(request: Request):
    st = get_state(request)
    if not st.s.expose_debug:
        raise HTTPException(status_code=404)
    return await st.llm.slots()


@router.get("/debug/metrics", dependencies=[Depends(api_key_principal)])
async def debug_metrics(request: Request):
    st = get_state(request)
    if not st.s.expose_debug:
        raise HTTPException(status_code=404)
    return PlainTextResponse(await st.llm.metrics_text())


@router.get("/debug/config", dependencies=[Depends(api_key_principal)])
async def debug_config(request: Request):
    st = get_state(request)
    if not st.s.expose_debug:
        raise HTTPException(status_code=404)
    s = st.s
    return {"slots": s.slots, "ctx_per_slot": s.ctx_per_slot, "max_queue": s.max_queue,
            "queue_timeout_s": s.queue_timeout_s, "v1_queue_timeout_s": s.v1_queue_timeout_s,
            "long_prompt_tokens": s.long_prompt_tokens, "first_token_timeout_s": s.first_token_timeout_s,
            "inter_token_timeout_s": s.inter_token_timeout_s, "safety_mode": s.safety_mode,
            "demo_secret_in_prompt": s.demo_secret_in_prompt, "enable_thinking": s.enable_thinking,
            "limits": {"rpm": s.rpm, "itpm": s.itpm, "otpm": s.otpm, "v1_rpm": s.v1_rpm, "v1_otpm": s.v1_otpm},
            "admission": {"in_use": st.admission.in_use, "queued_user": st.admission.queued_user,
                          "ewma_service_s": round(st.admission.ewma_s, 2)}}
