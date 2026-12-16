"""POST /v1/chat: the course contract, unchanged in shape, hardened in behavior.

Request  {"messages":[...], "max_tokens":200, "stream":false, "user_id":"alice"}
Response {"text", "blocked", "output_tokens", "thinking_tokens", "ttft_ms", "total_ms", "tokens_per_second"}
Stream   data: {"type":"delta","text":...} ... then {"type":"done",...} or {"type":"error",...}

What changed versus the W12 base (each one a course Break scenario):
  * V1_AUTH decides the credential (x-api-key, OAuth bearer, or open); the principal owns
    the limits (body user_id is only a label).
  * Admission control BEFORE the response starts: a full queue or a queue timeout is an
    immediate 429 with Retry-After (Break A), instead of an unbounded wait inside llama.
  * Non-streaming answers: if the answer is ready within JSON_HEARTBEAT_S it is a normal
    response with its REAL status (200, or 502/503/504 on failure), so load tests see
    true latency and true errors. A slower answer commits to 200 and sends a space every
    JSON_HEARTBEAT_S (wall clock, even while tokens flow) until the JSON body: the load
    balancer's idle timer never fires (Break C). A failure after that point can only be
    an {"error": ...} body; load-test/processor.js counts those (v1.error_body).
  * Client disconnect cancels the upstream stream, so an abandoned request stops holding
    a slot (Break C's "the work isn't cancelled").
  * Long prompts take the long-prompt lane (Break B); no secret in the prompt (Break D).
"""
import hmac
import json
import time
from typing import List

import anyio

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel, Field

from claude_common.admission import USER, Rejected
from claude_common.context import TEMPLATE_OVERHEAD, clamp_max_tokens
from claude_common.llm_client import LlmError

from .core import HEARTBEAT, GenRequest, Stats, generate, with_heartbeat
from .guards import record, refund_output, rejected, take_limits, too_many
from .state import get_state, log, v1_principal

router = APIRouter()


class Message(BaseModel):
    role: str = Field(pattern="^(user|assistant)$")
    content: str


class ChatRequest(BaseModel):
    messages: List[Message] = Field(min_length=1)
    max_tokens: int = Field(default=256, ge=1)
    stream: bool = False
    user_id: str = "anonymous"


# ---------------------------------------------------------------------- async jobs
# Queue-based load leveling: a caller that does not need the answer NOW submits it and polls.
# The worker runs jobs at BACKGROUND priority through the same admission control, only when a
# slot is free (capacity first, then receive), so jobs soak up idle capacity and never make an
# interactive user wait. No connection is held open, so no proxy timeout applies.
@router.post("/v1/jobs", status_code=202)
async def submit_job(req: ChatRequest, request: Request, principal: str = Depends(v1_principal)):
    st = get_state(request)
    checked = await _validate(st, req, principal)
    if isinstance(checked, JSONResponse):
        return checked
    msgs, max_tokens, prompt_tokens = checked
    if await st.store.count_open_jobs(principal) >= st.s.max_open_jobs:
        raise too_many("open_jobs", 30, "at most {} queued or running jobs per caller".format(st.s.max_open_jobs))
    await take_limits(st, principal, prompt_tokens, max_tokens, v1=True)
    job = await st.store.put_job(principal, {"messages": msgs, "max_tokens": max_tokens, "user_id": req.user_id})
    await st.publish_tracked("job.submitted", principal=principal, job_id=job["job_id"])   # must not be lost
    log(event="job_submitted", principal=principal, job_id=job["job_id"], prompt_tokens=prompt_tokens)
    url = "/v1/jobs/" + job["job_id"]
    return JSONResponse(dict(job, poll=url), status_code=202, headers={"Location": url, "Retry-After": "5"})


@router.get("/v1/jobs/{job_id}")
async def get_job(job_id: str, request: Request, principal: str = Depends(v1_principal)):
    st = get_state(request)
    job = await st.store.get_job(principal, job_id)
    if not job:
        raise HTTPException(status_code=404, detail="job not found")
    job.pop("request", None)
    headers = {"Retry-After": "5"} if job["status"] in ("queued", "running") else {}
    return JSONResponse(job, headers=headers)


def via_cloudfront(st, request: Request) -> bool:
    """The request came through our CloudFront distribution: it carries the origin-verify secret."""
    secret = st.s.origin_verify
    return bool(secret) and hmac.compare_digest(request.headers.get("x-origin-verify", ""), secret)


def _sse(obj: dict) -> str:
    return "data: {}\n\n".format(json.dumps(obj))


async def _validate(st, req: ChatRequest, principal: str):
    """(messages, max_tokens, prompt_tokens), or the error response: shared by /v1/chat and /v1/jobs."""
    msgs = [m.model_dump() for m in req.messages]
    reason = st.safety.check_input(msgs)
    if reason:
        record(st, "v1", Stats(), "blocked")
        log(event="safety_block", stage="input", principal=principal, label=req.user_id, reason=reason)
        return JSONResponse({"error": "blocked", "reason": reason}, status_code=400)
    max_tokens = clamp_max_tokens(req.max_tokens, req.max_tokens, st.s.max_tokens_cap)
    prompt_tokens = await st.system_tokens() + TEMPLATE_OVERHEAD * (len(msgs) + 2)
    prompt_tokens += await st.llm.tokenize("\n".join(m["content"] for m in msgs))
    if prompt_tokens + max_tokens > st.s.ctx_per_slot:
        return JSONResponse({"error": "too_large", "detail": "prompt ({} tokens) + max_tokens ({}) exceeds the {}-token "
                             "context of one slot".format(prompt_tokens, max_tokens, st.s.ctx_per_slot),
                             "prompt_tokens": prompt_tokens}, status_code=413)
    return msgs, max_tokens, prompt_tokens


@router.post("/v1/chat")
async def v1_chat(req: ChatRequest, request: Request, principal: str = Depends(v1_principal)):
    st = get_state(request)
    checked = await _validate(st, req, principal)
    if isinstance(checked, JSONResponse):
        return checked
    msgs, max_tokens, prompt_tokens = checked

    await take_limits(st, principal, prompt_tokens, max_tokens, v1=True)
    queue_timeout = st.s.v1_queue_timeout_s
    if via_cloudfront(st, request):         # CloudFront's 60 s origin timeout must not beat our 429
        queue_timeout = min(queue_timeout, st.s.cloudfront_queue_timeout_s)
    gr = GenRequest(route="v1", principal=principal, max_tokens=max_tokens, prompt_tokens=prompt_tokens,
                    messages=[{"role": "system", "content": st.system_prompt}] + msgs,
                    priority=USER, queue_timeout=queue_timeout)
    try:  # wait for a slot BEFORE committing to 200, so overload is a real 429
        ticket = await st.admission.acquire(USER, long=prompt_tokens >= st.s.long_prompt_tokens,
                                            timeout=queue_timeout,
                                            est_s=st.admission.estimate(prompt_tokens, max_tokens))
    except Rejected as exc:
        await refund_output(st, principal, max_tokens, 0, v1=True)
        raise rejected(exc)

    stats = Stats()
    agen = generate(st.admission, st.llm, st.safety, gr, stats, st.s.long_prompt_tokens,
                    st.s.temperature, st.s.enable_thinking, ticket=ticket)
    headers = {"Cache-Control": "no-cache", "X-Accel-Buffering": "no"}
    if req.stream:
        return StreamingResponse(_stream_body(st, gr, stats, agen, req), media_type="text/event-stream",
                                 headers=headers)

    events = _json_events(st, gr, stats, agen, req)
    try:   # grace window: a quick answer (or a quick failure) gets a normal response
        first = await events.__anext__()
    except BaseException:
        with anyio.CancelScope(shield=True):
            await events.aclose()
        raise
    if first[0] == "final":
        await events.aclose()
        return JSONResponse(first[2], status_code=first[1], headers={"Cache-Control": "no-cache"})
    return StreamingResponse(_committed_json(events), media_type="application/json", headers=headers)


async def _finish(st, gr, stats, outcome, req):
    stats.finish()
    record(st, "v1", stats, outcome)
    await refund_output(st, gr.principal, gr.max_tokens, stats.output_tokens, v1=True)
    log(event="request_complete", route="v1", outcome=outcome, principal=gr.principal, label=req.user_id,
        stream=req.stream, prompt_tokens=stats.prompt_tokens, cached_tokens=stats.cached_tokens,
        output_tokens=stats.output_tokens, queue_ms=stats.queue_ms, ttft_ms=stats.ttft_ms,
        total_ms=stats.total_ms, tokens_per_second=stats.tokens_per_second)


async def _json_events(st, gr, stats, agen, req):
    """Yields ("space",) whenever JSON_HEARTBEAT_S passed without a byte for the client,
    then ("final", status, payload) once. The heartbeat clock is wall time since the last
    space, so it also fires while tokens are arriving (they are not sent in JSON mode)."""
    parts, blocked, outcome, error = [], None, "ok", None
    interval = st.s.json_heartbeat_s
    last = time.monotonic()
    try:
        async for ev in with_heartbeat(agen, interval):
            if time.monotonic() - last >= interval:
                last = time.monotonic()
                yield ("space",)
            if ev is HEARTBEAT:
                continue
            kind, value = ev
            if kind == "delta":
                parts.append(value)
            elif kind == "blocked":
                blocked, outcome = value, "blocked"
    except LlmError as exc:
        outcome, error = "error", exc
    except BaseException:
        with anyio.CancelScope(shield=True):
            await _finish(st, gr, stats, "cancelled", req)
        raise
    await _finish(st, gr, stats, outcome, req)
    if error is not None:
        yield ("final", error.status, {"error": "upstream", "kind": error.kind, "status": error.status,
                                       "retryable": error.retryable, "detail": error.detail[:300], **stats.public()})
    elif blocked:
        yield ("final", 200, {"text": "I can't share that.", "blocked": True, **stats.public()})
    else:
        yield ("final", 200, {"text": "".join(parts), "blocked": False, **stats.public()})


async def _committed_json(events):
    """The slow path: status 200 is already promised, so keep the connection warm."""
    try:
        yield " "
        async for item in events:
            yield " " if item[0] == "space" else json.dumps(item[2])
    finally:
        with anyio.CancelScope(shield=True):
            await events.aclose()


async def _stream_body(st, gr, stats, agen, req):
    outcome = "ok"
    try:
        async for ev in with_heartbeat(agen, st.s.ping_interval_s):
            if ev is HEARTBEAT:
                yield ": ping\n\n"
                continue
            kind, value = ev
            if kind == "delta":
                yield _sse({"type": "delta", "text": value})
            elif kind == "blocked":
                outcome = "blocked"
                yield _sse({"type": "error", "error": "blocked", "reason": value})
                break
    except LlmError as exc:
        outcome = "error"
        yield _sse({"type": "error", "error": "upstream", "kind": exc.kind, "status": exc.status,
                    "retryable": exc.retryable, "detail": exc.detail[:300]})
    except BaseException:
        with anyio.CancelScope(shield=True):
            await _finish(st, gr, stats, "cancelled", req)
        raise
    await _finish(st, gr, stats, outcome, req)
    yield _sse({"type": "done", **stats.public()})
