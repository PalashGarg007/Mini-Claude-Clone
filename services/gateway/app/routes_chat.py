"""Chat API for the web UI (Bearer JWT; user = token `sub`).

  GET    /api/chats                      sidebar, newest first (GSI1)
  POST   /api/chats                      new chat {title?, project_id?}
  GET    /api/chats/{id}                 chat + messages
  PATCH  /api/chats/{id}                 rename (title_source=user: the worker never overwrites it)
                                         and/or move {project_id: id | null}
  DELETE /api/chats/{id}                 delete meta now, messages/docs async (worker)
  POST   /api/chats/{id}/messages        send (or regenerate) -> SSE stream
  POST   /api/chats/{id}/stop            Stop button backstop (cancels the in-flight stream)
  GET    /api/search?q=                  OpenSearch, filtered by the caller's sub

SSE events: meta {user_message_id, assistant_message_id, dropped, prompt_tokens}, delta {text},
error {status, reason, retryable, retry_after?}, done {message, stats}. ": ping" comments keep
proxies (nginx, ALB, CloudFront's 30 s origin timeout) from cutting a silent stream.
"""
import asyncio
import base64
import contextlib
import json
import secrets
from typing import Optional

import anyio
from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field

from claude_common import metrics as M
from claude_common.admission import USER, Rejected
from claude_common.context import PromptTooLarge, clamp_max_tokens, context_usage, plan_context, summary_block
from claude_common.ids import ulid
from claude_common.llm_client import LlmError
from claude_common.ratelimit import per_minute

from .core import HEARTBEAT, GenRequest, Stats, Stopped, generate, with_heartbeat
from .guards import (BROWNOUT_STEPS, brownout_level, check_quota, quota_view, record, refund_cached_input,
                     refund_output, rejected, take_limits, too_many)
from .routes_knowledge import retrieve
from .routes_projects import own_project, system_for
from .state import current_user, get_state, log

router = APIRouter(prefix="/api")
SSE_HEADERS = {"Cache-Control": "no-cache", "X-Accel-Buffering": "no", "Connection": "keep-alive"}


class NewChat(BaseModel):
    title: Optional[str] = Field(default=None, max_length=120)
    project_id: Optional[str] = Field(default=None, max_length=40)


class ChatPatch(BaseModel):
    title: Optional[str] = Field(default=None, min_length=1, max_length=120)
    project_id: Optional[str] = Field(default=None, max_length=40)   # null = take it out of its project


class SendBody(BaseModel):
    content: str = Field(default="", max_length=100_000)
    client_msg_id: str = Field(min_length=8, max_length=64, pattern=r"^[A-Za-z0-9_\-]+$")
    max_tokens: Optional[int] = Field(default=None, ge=1)
    regenerate: bool = False


def _sse(obj: dict) -> str:
    return "data: {}\n\n".format(json.dumps(obj, default=str))


def _cursor_out(key: Optional[dict]) -> Optional[str]:
    return base64.urlsafe_b64encode(json.dumps(key).encode()).decode() if key else None


def _cursor_in(cursor: Optional[str]) -> Optional[dict]:
    if not cursor:
        return None
    try:
        return json.loads(base64.urlsafe_b64decode(cursor.encode()))
    except ValueError:
        raise HTTPException(status_code=400, detail="bad cursor")


async def _own_chat(st, user, chat_id: str) -> dict:
    chat = await st.store.get_chat(user["sub"], chat_id)
    if not chat:
        raise HTTPException(status_code=404, detail="chat not found")
    return chat


# ---------------------------------------------------------------------- usage meter
LIMIT_LABELS = (("rpm", "Messages", "messages"), ("itpm", "Input tokens", "tokens"), ("otpm", "Output tokens", "tokens"))


@router.get("/usage")
async def usage(request: Request, chat_id: Optional[str] = None, user=Depends(current_user)):
    """The UI's usage meter: what is left of each per-minute limit (token buckets, read
    without spending), and how full a chat's context window is. Output tokens are
    pre-charged at max_tokens while an answer streams, then the unused part comes back."""
    st = get_state(request)
    s = st.s
    limits = []
    if s.limits_enabled:
        for kind, label, unit in LIMIT_LABELS:
            limit = {"rpm": s.rpm, "itpm": s.itpm, "otpm": s.otpm}[kind]
            rate, burst = per_minute(limit)
            left = await st.store.peek_tokens(user["sub"], kind, rate, burst)
            limits.append({"kind": kind, "label": label, "unit": unit, "limit": int(limit),
                           "remaining": int(left), "full_in_s": round(max(0.0, burst - left) / rate, 1)})
    out = {"window_s": 60, "limits_enabled": s.limits_enabled, "limits": limits,
           "max_tokens_per_answer": s.default_max_tokens, "ctx_per_slot": s.ctx_per_slot, "context": None,
           "quota": quota_view(st, await st.store.get_quota(user["sub"], s.quota_window_h * 3600)),
           "today": (await st.store.usage_days(user["sub"], 1) or [None])[0]}
    if chat_id:
        chat = await _own_chat(st, user, chat_id)
        history, older = await st.store.recent_messages(chat_id, s.ctx_per_slot)
        _, system_tokens, project = await system_for(st, user["sub"], chat)
        out["context"] = context_usage(system_tokens, history, s.default_max_tokens, s.ctx_per_slot, older=older,
                                       prompt_cap=s.chat_prompt_max_tokens)
        out["context"]["instructions"] = project["instructions_tokens"] if project else 0
        # excerpts from project files vary per message; this is the most they can take
        out["context"]["knowledge_max"] = s.knowledge_max_tokens if project and project["knowledge_files"] else 0
    return out


# ---------------------------------------------------------------------- CRUD
@router.get("/chats")
async def list_chats(request: Request, limit: int = 50, cursor: Optional[str] = None, user=Depends(current_user)):
    st = get_state(request)
    chats, last = await st.store.list_chats(user["sub"], min(max(limit, 1), 100), _cursor_in(cursor))
    if last and last.get("GSI1PK") != "USER#" + user["sub"]:
        raise HTTPException(status_code=400, detail="bad cursor")
    return {"chats": chats, "next_cursor": _cursor_out(last)}


@router.post("/chats", status_code=201)
async def create_chat(body: NewChat, request: Request, user=Depends(current_user)):
    st = get_state(request)
    if body.project_id:
        await own_project(st, user["sub"], body.project_id)
    return await st.store.create_chat(user["sub"], body.title or "New chat", body.project_id or None)


@router.get("/chats/{chat_id}")
async def get_chat(chat_id: str, request: Request, before: Optional[str] = None, limit: int = 60,
                   user=Depends(current_user)):
    """The newest `limit` messages (or those before a message id) and whether earlier ones exist."""
    st = get_state(request)
    chat = await _own_chat(st, user, chat_id)
    messages, more = await st.store.messages_page(chat_id, before, min(max(limit, 1), 200))
    summary = await st.store.get_summary(user["sub"], chat_id)    # shown whenever the model may be using it
    return {"chat": chat, "messages": messages, "has_more": more, "streaming": chat_id in st.active,
            "summary": summary and {"text": summary["text"], "upto": summary["upto"]}}


@router.patch("/chats/{chat_id}")
async def update_chat(chat_id: str, body: ChatPatch, request: Request, user=Depends(current_user)):
    st = get_state(request)
    move = "project_id" in body.model_fields_set
    if body.title is None and not move:
        raise HTTPException(status_code=422, detail="nothing to change")
    await _own_chat(st, user, chat_id)
    if move and body.project_id:
        await own_project(st, user["sub"], body.project_id)
    if body.title is not None and not await st.store.rename_chat(user["sub"], chat_id, body.title.strip()):
        raise HTTPException(status_code=404, detail="chat not found")
    if move and not await st.store.move_chat(user["sub"], chat_id, body.project_id or None):
        raise HTTPException(status_code=404, detail="chat not found")
    return await st.store.get_chat(user["sub"], chat_id)


@router.delete("/chats/{chat_id}", status_code=204)
async def delete_chat(chat_id: str, request: Request, user=Depends(current_user)):
    st = get_state(request)
    if chat_id in st.active:
        st.active[chat_id].put_nowait(("stop", None))
    if not await st.store.delete_chat(user["sub"], chat_id):
        raise HTTPException(status_code=404, detail="chat not found")
    await st.publish_tracked("chat.deleted", sub=user["sub"], chat_id=chat_id)
    return Response(status_code=204)


@router.get("/chats/{chat_id}/stream")
async def resume_stream(chat_id: str, request: Request, after: int = 0, user=Depends(current_user)):
    """Reconnect to an answer that is still being generated (after = deltas already received)."""
    st = get_state(request)
    await _own_chat(st, user, chat_id)
    run = st.runs.get(chat_id)
    if run is None or run.done:
        raise HTTPException(status_code=404, detail={"error": "no_active_answer",
                                                     "detail": "nothing is streaming; reload the chat"})
    return StreamingResponse(_subscribe(st, run, max(0, after)), media_type="text/event-stream", headers=SSE_HEADERS)


@router.post("/chats/{chat_id}/stop")
async def stop(chat_id: str, request: Request, user=Depends(current_user)):
    st = get_state(request)
    await _own_chat(st, user, chat_id)
    control = st.active.get(chat_id)
    if control is not None:
        control.put_nowait(("stop", None))
    return {"stopped": control is not None}


@router.get("/search")
async def search(q: str, request: Request, user=Depends(current_user)):
    st = get_state(request)
    if not st.search.enabled:
        raise HTTPException(status_code=501, detail="search is disabled (start the 'search' profile)")
    if not q.strip():
        return {"results": []}
    hits = await st.search.search(user["sub"], q.strip()[:200])
    titles = {}
    for h in hits:
        if h["chat_id"] not in titles:
            chat = await st.store.get_chat(user["sub"], h["chat_id"])
            titles[h["chat_id"]] = chat["title"] if chat else None
    return {"results": [dict(h, title=titles[h["chat_id"]]) for h in hits if titles.get(h["chat_id"])]}


# ---------------------------------------------------------------------- send
@router.post("/chats/{chat_id}/messages")
async def send_message(chat_id: str, body: SendBody, request: Request, user=Depends(current_user)):
    st = get_state(request)
    sub = user["sub"]
    chat = await _own_chat(st, user, chat_id)
    if not body.regenerate and not body.content.strip():
        raise HTTPException(status_code=422, detail="empty message")

    state, record_ = await st.store.begin_idempotent(chat_id, body.client_msg_id)
    if state == "done":                       # a retried POST: replay the stored answer
        return StreamingResponse(_replay(record_.get("result") or {}), media_type="text/event-stream", headers=SSE_HEADERS)
    if state == "in_flight":
        run = st.runs.get(chat_id)
        if run is not None and run.client_msg_id == body.client_msg_id:   # a retried POST: join the live answer
            return StreamingResponse(_subscribe(st, run), media_type="text/event-stream", headers=SSE_HEADERS)
        raise HTTPException(status_code=409, detail="this message is already being answered")

    holder = "{}:{}".format(chat_id, secrets.token_hex(6))
    lease = False
    try:
        await check_quota(st, sub)            # 5-hour window: refused before anything is admitted
        st.admission.check(USER)
        # only the newest window can reach the model: read that much, not the whole chat
        history, older = await st.store.recent_messages(chat_id, st.s.ctx_per_slot)
        if body.regenerate:
            while history and history[-1]["role"] == "assistant":
                await st.store.delete_message(chat_id, history.pop()["message_id"])
            if not history:
                raise HTTPException(status_code=422, detail="nothing to regenerate")
            user_msg = history.pop()
            new_tokens = int(user_msg.get("tokens") or 0) or await st.llm.tokenize(user_msg["content"])
        else:
            user_msg = {"role": "user", "content": body.content}
            new_tokens = await st.llm.tokenize(body.content)

        max_tokens = clamp_max_tokens(body.max_tokens, st.s.default_max_tokens, st.s.max_tokens_cap)
        level = brownout_level(st)               # B2: degrade before refusing, as the queue fills
        M.BROWNOUT_LEVEL.set(level)
        if level >= 4:
            max_tokens = min(max_tokens, st.s.brownout_max_tokens)
        system_prompt, system_tokens, project = await system_for(st, sub, chat)   # + project instructions
        # project files: the best excerpts go in front of the question (this turn only; the
        # saved message keeps the user's own text). If they cannot fit, send without them.
        block, used_sources = ("", []) if level >= 2 else await retrieve(st, project, user_msg["content"])
        block_tokens = await st.llm.tokenize(block) if block else 0
        prompt_cap = st.s.chat_prompt_max_tokens
        if level >= 3:
            prompt_cap = min(prompt_cap or st.s.brownout_prompt_tokens, st.s.brownout_prompt_tokens)

        def make_plan(sp, stoks):
            nonlocal used_sources
            if block:
                asked = {"role": "user", "content": block + user_msg["content"]}
                try:
                    return plan_context(sp, stoks, history, asked, new_tokens + block_tokens, max_tokens,
                                        st.s.ctx_per_slot, prompt_cap=prompt_cap)
                except PromptTooLarge:
                    used_sources = []
            return plan_context(sp, stoks, history, user_msg, new_tokens, max_tokens, st.s.ctx_per_slot,
                                prompt_cap=prompt_cap)

        plan = make_plan(system_prompt, system_tokens)
        used_summary = False
        if (plan.dropped or older) and st.s.summaries_enabled:
            # the chat no longer fits: what fell out is replaced by the worker's running summary
            summary = await st.store.get_summary(sub, chat_id)
            if summary:
                try:
                    plan = make_plan(system_prompt + summary_block(summary["text"]),
                                     system_tokens + summary["tokens"] + await st.summary_header_tokens())
                    used_summary = True
                except PromptTooLarge:
                    pass
        reason = st.safety.check_input([user_msg])
        if reason:
            raise HTTPException(status_code=400, detail={"error": "blocked", "reason": reason})
        # deadline admission: if it would only wait and then time out, refuse now (429 wait_too_long)
        st.admission.check(USER, st.admission.estimate(plan.prompt_tokens, max_tokens), st.s.queue_timeout_s)

        lease = await st.store.acquire_lease(sub, holder, st.s.lease_ttl_s, st.s.max_concurrent_per_user)
        if not lease:
            raise too_many("concurrent", 5, "one answer at a time per user")
        await take_limits(st, sub, plan.prompt_tokens, max_tokens)
    except PromptTooLarge as exc:
        await st.store.abort_idempotent(chat_id, body.client_msg_id)
        raise HTTPException(status_code=413, detail={"error": "too_large", "needed": exc.needed, "budget": exc.budget,
                                                    "detail": "this message alone is larger than the context window"})
    except Rejected as exc:
        await st.store.abort_idempotent(chat_id, body.client_msg_id)
        raise rejected(exc)
    except BaseException:
        await st.store.abort_idempotent(chat_id, body.client_msg_id)
        if lease:
            await st.store.release_lease(sub, holder)
        raise

    if not body.regenerate:
        user_msg = await st.store.put_message(chat_id, "user", body.content, new_tokens)
    M.CONTEXT_DROPPED.inc(plan.dropped)
    gr = GenRequest(route="chat", principal=sub, messages=plan.messages, max_tokens=max_tokens,
                    prompt_tokens=plan.prompt_tokens, priority=USER, queue_timeout=st.s.queue_timeout_s)
    first_exchange = not history and not older and not body.regenerate and chat.get("title_source") == "auto"
    if level >= 2:
        log(event="brownout", level=level, step=BROWNOUT_STEPS[level], chat_id=chat_id)
        st.emf.emit(BrownoutLevel=level)
    run = _start_run(st, sub, chat_id, body, gr, plan, user_msg, holder, first_exchange, used_sources, older,
                     used_summary, level)
    return StreamingResponse(_subscribe(st, run), media_type="text/event-stream", headers=SSE_HEADERS)


async def _replay(result: dict):
    yield _sse({"type": "meta", "replay": True, "assistant_message_id": result.get("message_id")})
    if result.get("content"):
        yield _sse({"type": "delta", "text": result["content"]})
    yield _sse({"type": "done", "message": result, "replay": True})


class AnswerRun:
    """One answer being generated, decoupled from the HTTP response that asked for it.

    The model runs in its own task and appends SSE events here; responses are readers
    (_subscribe). If the connection drops (a flaky network, a laptop lid), the answer keeps
    going for STREAM_RESUME_GRACE_S and the client can reconnect with GET .../stream?after=N.
    If nobody comes back in time, the task is cancelled: the slot is freed, as before (Break
    C), only a few seconds later. An explicit Stop (POST /stop) still cancels at once."""

    def __init__(self, chat_id: str, client_msg_id: str, grace_s: float):
        self.chat_id, self.client_msg_id, self.grace_s = chat_id, client_msg_id, grace_s
        self.events: list = []            # SSE strings, in order
        self.deltas: list = []            # the text of each delta event, in order
        self.delta_at: list = []          # events index -> number of deltas before it
        self.done = False
        self.changed = asyncio.Event()
        self.readers = 0
        self.task: Optional[asyncio.Task] = None
        self._grace = None

    def emit(self, event: dict) -> None:
        if event.get("type") == "delta":
            self.deltas.append(event["text"])
        self.events.append(_sse(event))
        self.delta_at.append(len(self.deltas))
        self.changed.set()

    def finish(self) -> None:
        self.done = True
        self.changed.set()

    def reader_joined(self) -> None:
        self.readers += 1
        if self._grace is not None:
            self._grace.cancel()
            self._grace = None

    def reader_left(self) -> None:
        self.readers -= 1
        if self.readers == 0 and not self.done and self.task is not None:
            self._grace = asyncio.get_running_loop().call_later(self.grace_s, self._abandon)

    def _abandon(self) -> None:
        if self.readers == 0 and not self.done and self.task is not None:
            log(event="stream_abandoned", chat_id=self.chat_id, grace_s=self.grace_s)
            self.task.cancel()


async def _subscribe(st, run: AnswerRun, after: Optional[int] = None):
    """Read a run from the start, or (after=N) resume after the N-th delta: meta again, the
    missed text as one delta, then live events. ': ping' while nothing new arrives."""
    run.reader_joined()
    try:
        i = 0
        if after is not None and run.events:
            yield run.events[0]                                   # meta
            i = len(run.events)
            upto = run.delta_at[i - 1]
            missed = "".join(run.deltas[after:upto])
            if missed:   # upto: deltas covered so far, so a second drop can resume from the right place
                yield _sse({"type": "delta", "text": missed, "resumed": True, "upto": upto})
        while True:
            if i < len(run.events):
                yield run.events[i]
                i += 1
                continue
            if run.done:
                return
            run.changed.clear()
            try:
                await asyncio.wait_for(run.changed.wait(), timeout=st.s.ping_interval_s)
            except asyncio.TimeoutError:
                yield ": ping\n\n"
    finally:
        run.reader_left()


def _start_run(st, sub, chat_id, body, gr: GenRequest, plan, user_msg, holder, first_exchange,
               used_sources=None, older=False, used_summary=False, brownout=0) -> AnswerRun:
    run = AnswerRun(chat_id, body.client_msg_id, st.s.stream_resume_grace_s)
    control: asyncio.Queue = asyncio.Queue()
    st.active[chat_id] = control
    st.runs[chat_id] = run
    run.task = asyncio.create_task(_produce(st, run, control, sub, chat_id, body, gr, plan, user_msg, holder,
                                            first_exchange, used_sources, older, used_summary, brownout))
    return run


async def _produce(st, run: AnswerRun, control, sub, chat_id, body, gr: GenRequest, plan, user_msg, holder,
                   first_exchange, used_sources, older, used_summary=False, brownout=0):
    trimmed = bool(plan.dropped or older)
    assistant_id = ulid()
    stats = Stats()
    parts, status, error = [], "complete", None

    async def renew():
        while True:
            await asyncio.sleep(st.s.lease_renew_s)
            with contextlib.suppress(Exception):
                await st.store.renew_lease(sub, holder, st.s.lease_ttl_s)

    renewer = asyncio.create_task(renew())
    run.emit({"type": "meta", "user_message_id": user_msg.get("message_id"), "assistant_message_id": assistant_id,
              "dropped": plan.dropped, "older": older, "prompt_tokens": plan.prompt_tokens, "budget": plan.budget,
              "sources": used_sources or [], "summary": used_summary, "brownout": brownout})
    try:
        for attempt in (1, 2):   # attempt 2 only if llama says the context is exceeded before any text
            try:
                agen = generate(st.admission, st.llm, st.safety, gr, stats, st.s.long_prompt_tokens,
                                st.s.temperature, st.s.enable_thinking)
                async for ev in with_heartbeat(agen, st.s.ping_interval_s, control):
                    if ev is HEARTBEAT:
                        continue                         # readers send their own pings
                    kind, value = ev
                    if kind == "delta":
                        parts.append(value)
                        run.emit({"type": "delta", "text": value})
                    elif kind == "blocked":
                        status = "blocked"
                        run.emit({"type": "error", "status": 400, "reason": "blocked", "retryable": False})
                        break
                break
            except LlmError as exc:
                if exc.kind == "context_exceeded" and attempt == 1 and not parts and len(gr.messages) > 2:
                    gr.messages = [gr.messages[0]] + gr.messages[-1:]    # keep system + newest message only
                    log(event="context_retry", chat_id=chat_id, n_prompt_tokens=exc.n_prompt_tokens)
                    continue
                raise
    except Rejected as exc:
        status, error = "error", {"status": 429, "reason": exc.reason, "retryable": True, "retry_after": exc.retry_after}
        M.REJECTIONS.labels(exc.reason).inc()
    except LlmError as exc:
        status, error = "error", {"status": exc.status, "reason": exc.kind, "retryable": exc.retryable,
                                  "detail": exc.detail[:200]}
    except Stopped:
        status = "stopped"
    except BaseException:                       # abandoned (no reader came back) or shutdown
        status = "stopped"
        with anyio.CancelScope(shield=True):    # anyio cancellation is level-triggered: shield the save
            await _finalize(st, sub, chat_id, body, gr, stats, assistant_id, parts, status, holder,
                            renewer, first_exchange, user_msg, used_sources, trimmed)
            run.emit({"type": "done", "status": status, "message": None, "stats": stats.public()})
            run.finish()
        raise
    with anyio.CancelScope(shield=True):
        message = await _finalize(st, sub, chat_id, body, gr, stats, assistant_id, parts, status, holder,
                                  renewer, first_exchange, user_msg, used_sources, trimmed)
    if error:
        run.emit(dict(type="error", **error))
    run.emit({"type": "done", "status": status, "message": message, "stats": stats.public()})
    run.finish()


async def _finalize(st, sub, chat_id, body, gr, stats, assistant_id, parts, status, holder, renewer,
                    first_exchange, user_msg, used_sources=None, trimmed=False) -> Optional[dict]:
    """Runs exactly once per send, shielded from cancellation: save what was generated,
    settle the limits, release the lease, emit events."""
    st.active.pop(chat_id, None)
    st.runs.pop(chat_id, None)
    renewer.cancel()
    stats.finish()
    text = "".join(parts)
    message = None
    try:
        if text or status == "complete":
            message = await st.store.put_message(
                chat_id, "assistant", text, stats.output_tokens, status=status, message_id=assistant_id,
                extra={"ttft_ms": stats.ttft_ms, "total_ms": stats.total_ms, "tokens_per_second": stats.tokens_per_second,
                       "finish_reason": stats.finish_reason, "sources": used_sources or None})
        await st.store.touch_chat(sub, chat_id, stats.prompt_tokens)
        result = message or {"message_id": None, "content": "", "status": status}
        if status in ("complete", "stopped", "blocked") or text:
            await st.store.finish_idempotent(chat_id, body.client_msg_id, result)
        else:
            await st.store.abort_idempotent(chat_id, body.client_msg_id)   # nothing generated: allow a retry
        await refund_output(st, sub, gr.max_tokens, stats.output_tokens)
        await refund_cached_input(st, sub, min(stats.cached_tokens, gr.prompt_tokens))
        if st.s.quota_enabled and (stats.output_tokens or text):
            await st.store.add_usage(sub, stats.output_tokens, stats.prompt_tokens, 1, st.s.quota_window_h * 3600)
        ids = [i for i in (user_msg.get("message_id"), message and message["message_id"]) if i]
        if ids:
            await st.events.publish("message.completed", sub=sub, chat_id=chat_id, message_ids=ids)
        if first_exchange and message:
            await st.publish_tracked("chat.created", sub=sub, chat_id=chat_id)
        if trimmed and message and st.s.summaries_enabled:      # best effort: the next answer asks again
            await st.events.publish("chat.summarize", sub=sub, chat_id=chat_id)
    except Exception as exc:  # noqa: BLE001
        log(event="finalize_failed", chat_id=chat_id, error=repr(exc)[:300])
    finally:
        with contextlib.suppress(Exception):
            await st.store.release_lease(sub, holder)
    outcome = {"complete": "ok", "stopped": "cancelled"}.get(status, status)
    record(st, "chat", stats, outcome)
    log(event="request_complete", route="chat", outcome=outcome, sub=sub, chat_id=chat_id, dropped=0,
        prompt_tokens=stats.prompt_tokens, cached_tokens=stats.cached_tokens, output_tokens=stats.output_tokens,
        queue_ms=stats.queue_ms, ttft_ms=stats.ttft_ms, total_ms=stats.total_ms, tokens_per_second=stats.tokens_per_second)
    return message
