"""Internal endpoints for the worker (x-internal-token), plus auth bootstrap, the local
OAuth2 token endpoint, and debug.

The worker never calls llama-server directly: it goes through /internal/complete at
BACKGROUND priority, so the same admission control decides, and a title job can never
take a slot an interactive user is waiting for (no /slots race, one semaphore).
"""
import base64
from typing import List
from urllib.parse import parse_qs

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse, PlainTextResponse
from pydantic import BaseModel, Field

from claude_common.admission import BACKGROUND, Rejected
from claude_common.auth import check_client_secret
from claude_common.context import TEMPLATE_OVERHEAD
from claude_common.llm_client import LlmError

from .core import GenRequest, Stats, generate
from .guards import record, rejected
from .state import debug_access, get_state, internal_only, log

router = APIRouter()


class InternalComplete(BaseModel):
    messages: List[dict] = Field(min_length=1)
    max_tokens: int = Field(default=16, ge=1, le=1024)
    # title / summary: short, low temperature, no system prompt. job: an async /v1 request,
    # treated like /v1/chat (system prompt, safety filter, normal temperature)
    purpose: str = Field(default="title", pattern="^(title|summary|job)$")


@router.get("/internal/capacity", dependencies=[Depends(internal_only)])
async def capacity(request: Request):
    st = get_state(request)
    a = st.admission
    paused = st.switches["pause_background"]
    main_ok = st.llama_up and a.free_slots > 0 and a.queued_user == 0 and not paused
    small_ok = bool(st.bg_llm and st.bg_up and st.bg_admission.free_slots > 0 and not paused)
    # background_ok: the worker may take a model job now. A job that needs the main model while it
    # is busy is simply put back with a delay (worker), so either model being free is enough.
    return {"free_slots": a.free_slots, "queued_user": a.queued_user, "llama_deferred": st.llama_deferred,
            "llama_up": st.llama_up, "paused": paused, "main_ok": main_ok, "small_model": st.bg_llm is not None,
            "small_ok": small_ok, "background_ok": main_ok or small_ok}


@router.post("/internal/complete", dependencies=[Depends(internal_only)])
async def internal_complete(body: InternalComplete, request: Request):
    st = get_state(request)
    if st.switches["pause_background"]:
        return JSONResponse({"error": "paused", "retryable": True}, status_code=503, headers={"Retry-After": "30"})
    job = body.purpose == "job"
    messages = ([{"role": "system", "content": st.system_prompt}] if job else []) + body.messages
    max_tokens = min(body.max_tokens, st.s.max_tokens_cap if job else 256)
    prompt_tokens = await st.llm.tokenize("\n".join(str(m.get("content", "")) for m in messages))
    gr = GenRequest(route="internal", principal="worker", messages=messages, max_tokens=max_tokens,
                    prompt_tokens=prompt_tokens + TEMPLATE_OVERHEAD * len(messages), priority=BACKGROUND,
                    queue_timeout=5.0, apply_safety=job)
    # titles and summaries go to the small model when there is one and it is up; jobs (user work)
    # always use the main model. If the small model fails before any text, fall back to the main one.
    use_small = not job and st.bg_llm is not None and st.bg_up
    stats = Stats()
    parts, blocked = [], False
    temperature, thinking = (st.s.temperature, st.s.enable_thinking) if job else (0.3, False)
    try:
        try:
            if use_small:
                async for kind, value in generate(st.bg_admission, st.bg_llm, st.safety, gr, stats,
                                                  st.s.long_prompt_tokens, temperature, thinking):
                    if kind == "delta":
                        parts.append(value)
        except LlmError as exc:
            if parts or exc.kind not in ("unreachable", "loading", "interrupted"):
                raise
            log(event="small_model_fallback", reason=exc.kind)
            st.bg_up, use_small, stats = False, False, Stats()
        if not use_small:
            async for kind, value in generate(st.admission, st.llm, st.safety, gr, stats, st.s.long_prompt_tokens,
                                              temperature, thinking):
                if kind == "delta":
                    parts.append(value)
                elif kind == "blocked":
                    blocked = True
                    break
    except Rejected as exc:
        raise rejected(exc)
    except LlmError as exc:
        stats.finish()
        record(st, "internal", stats, "error")
        return JSONResponse({"error": exc.kind, "retryable": exc.retryable}, status_code=exc.status)
    stats.finish()
    record(st, "internal", stats, "ok")
    return {"text": "".join(parts), "blocked": blocked, "model": "small" if use_small else "main", **stats.public()}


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


# ---------------------------------------------------------------------- OAuth2 (local)
def _oauth_error(code: str, status: int = 400) -> JSONResponse:
    headers = {"WWW-Authenticate": "Basic"} if status == 401 else {}
    return JSONResponse({"error": code}, status_code=status, headers=headers)


@router.post("/oauth2/token")
async def oauth_token(request: Request):
    """OAuth2 client-credentials grant (RFC 6749 4.4), the same request shape as Cognito's
    /oauth2/token, so scripts and load tests only change the token URL on AWS.

    curl -u <client_id>:<secret> -d grant_type=client_credentials localhost:8000/oauth2/token
    """
    st = get_state(request)
    if st.s.auth_mode != "local" or st.auth.local is None or "oauth" not in st.v1_methods:
        raise HTTPException(status_code=404)
    form = {k: v[0] for k, v in parse_qs((await request.body()).decode("utf-8", "replace")).items()}
    client_id, secret = form.get("client_id", ""), form.get("client_secret", "")
    basic = request.headers.get("authorization", "")
    if basic.lower().startswith("basic "):
        try:
            client_id, _, secret = base64.b64decode(basic[6:].strip()).decode().partition(":")
        except ValueError:
            return _oauth_error("invalid_client", 401)
    if form.get("grant_type") != "client_credentials":
        return _oauth_error("unsupported_grant_type")
    if not check_client_secret(st.oauth_clients, client_id, secret):
        return _oauth_error("invalid_client", 401)
    scope = form.get("scope") or st.s.oauth_scope
    if scope.split() != [st.s.oauth_scope]:
        return _oauth_error("invalid_scope")
    ttl = st.s.oauth_token_ttl_s
    return JSONResponse({"access_token": st.auth.local.issue_client(client_id, scope, ttl), "token_type": "Bearer",
                         "expires_in": ttl, "scope": scope}, headers={"Cache-Control": "no-store"})


# ---------------------------------------------------------------------- debug
SLOT_FIELDS = ("id", "n_ctx", "is_processing")


@router.get("/debug/slots", dependencies=[Depends(debug_access)])
async def debug_slots(request: Request):
    """llama-server /slots reduced to id / n_ctx / is_processing (+ tokens decoded): enough
    for the course's slot-drain loops, and no prompt text, so it is safe without a key."""
    st = get_state(request)
    out = []
    for slot in await st.llm.slots():
        item = {k: slot.get(k) for k in SLOT_FIELDS if k in slot}
        n_decoded = (slot.get("next_token") or {}).get("n_decoded") if isinstance(slot.get("next_token"), dict) else None
        if n_decoded is not None:
            item["n_decoded"] = n_decoded
        out.append(item)
    return out


@router.get("/debug/metrics", dependencies=[Depends(debug_access)])
async def debug_metrics(request: Request):
    st = get_state(request)
    return PlainTextResponse(await st.llm.metrics_text())


@router.get("/debug/config", dependencies=[Depends(debug_access)])
async def debug_config(request: Request):
    st = get_state(request)
    s = st.s
    return {"slots": s.slots, "ctx_per_slot": s.ctx_per_slot, "max_queue": s.max_queue,
            "queue_timeout_s": s.queue_timeout_s, "v1_queue_timeout_s": s.v1_queue_timeout_s,
            "long_prompt_tokens": s.long_prompt_tokens, "first_token_timeout_s": s.first_token_timeout_s,
            "inter_token_timeout_s": s.inter_token_timeout_s, "safety_mode": s.safety_mode,
            "demo_secret_in_prompt": s.demo_secret_in_prompt, "enable_thinking": s.enable_thinking,
            "v1_auth": sorted(st.v1_methods), "json_heartbeat_s": s.json_heartbeat_s,
            "sim": st.llm.sim.public(),
            "limits": {"rpm": s.rpm, "itpm": s.itpm, "otpm": s.otpm, "v1_rpm": s.v1_rpm, "v1_otpm": s.v1_otpm},
            "admission": {"in_use": st.admission.in_use, "queued_user": st.admission.queued_user,
                          "ewma_service_s": round(st.admission.ewma_s, 2)}}
