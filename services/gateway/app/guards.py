"""Pre-flight checks shared by the routes: per-principal token buckets and metrics recording."""
import time
from datetime import datetime, timezone

from fastapi import HTTPException

from claude_common import metrics as M
from claude_common.admission import Rejected
from claude_common.ratelimit import per_minute

from .core import Stats


def too_many(reason: str, retry_after: float, detail: str = "") -> HTTPException:
    M.REJECTIONS.labels(reason).inc()
    return HTTPException(status_code=429, detail={"error": "rate_limited", "reason": reason, "detail": detail,
                                                 "retry_after": int(max(1, round(retry_after)))},
                         headers={"Retry-After": str(int(max(1, round(retry_after))))})


async def check_quota(st, sub: str) -> None:
    """5-hour window (chat UI only). Checked before an answer starts; the answer is charged
    when it ends, so the last answer of a window may run a little over."""
    s = st.s
    if not s.quota_enabled:
        return
    q = await st.store.get_quota(sub, s.quota_window_h * 3600)
    over = ((s.quota_output_tokens and q["out"] >= s.quota_output_tokens) or
            (s.quota_messages and q["msgs"] >= s.quota_messages))
    if over:
        reset_at = float(q["window_start"]) + s.quota_window_h * 3600
        retry = max(1, int(reset_at - time.time()))
        M.REJECTIONS.labels("quota").inc()
        raise HTTPException(status_code=429, headers={"Retry-After": str(retry)}, detail={
            "error": "quota", "reason": "quota", "retry_after": retry,
            "reset_at": datetime.fromtimestamp(reset_at, timezone.utc).isoformat(),
            "detail": "you have used this {:g}-hour window's limit".format(s.quota_window_h)})


BROWNOUT_STEPS = ("normal", "background paused", "no file passages", "shorter history", "shorter answers")


def brownout_level(st) -> int:
    """Degrade before refusing (chat UI only; /v1/chat is never touched):
      0 a slot is free                  normal
      1 every slot busy                 background work waits (admission: users first)
      2 queue >= 25 % full              no project-file passages (less prefill)
      3 queue >= 50 % full              prompt capped at BROWNOUT_PROMPT_TOKENS (less prefill)
      4 queue >= 75 % full, or switch   answers capped at BROWNOUT_MAX_TOKENS (shorter slot hold)
    then the queue is full and admission returns 429."""
    if st.switches.get("brownout"):
        return 4
    a = st.admission
    if not st.s.brownout_auto or a.free_slots > 0:
        return 0
    frac = a.queued_user / max(1, a.max_queue)
    return 4 if frac >= 0.75 else 3 if frac >= 0.5 else 2 if frac >= 0.25 else 1


def quota_view(st, q: dict) -> dict:
    s = st.s
    reset = (datetime.fromtimestamp(float(q["window_start"]) + s.quota_window_h * 3600, timezone.utc).isoformat()
             if q["window_start"] else None)
    return {"enabled": s.quota_enabled, "window_h": s.quota_window_h, "resets_at": reset,
            "output_tokens": {"used": q["out"], "limit": s.quota_output_tokens},
            "messages": {"used": q["msgs"], "limit": s.quota_messages}}


def rejected(exc: Rejected) -> HTTPException:
    return too_many(exc.reason, exc.retry_after, "all model slots are busy")


async def take_limits(st, principal: str, prompt_tokens: int, max_tokens: int, v1: bool = False) -> None:
    """rpm (1), itpm (exact prompt tokens), otpm (pre-charge max_tokens). Raises 429."""
    if not st.s.limits_enabled:
        return
    rpm, itpm, otpm = (st.s.v1_rpm, st.s.v1_itpm, st.s.v1_otpm) if v1 else (st.s.rpm, st.s.itpm, st.s.otpm)
    taken = []
    for kind, cost, limit in (("rpm", 1, rpm), ("itpm", prompt_tokens, itpm), ("otpm", max_tokens, otpm)):
        rate, burst = per_minute(limit)
        ok, retry = await st.store.take_tokens(principal, kind, min(cost, burst), rate, burst)
        if not ok:
            for k, c, lim in taken:                         # undo what this request already took
                r, b = per_minute(lim)
                await st.store.take_tokens(principal, k, -c, r, b)
            raise too_many(kind, retry, "per-user {} limit".format(kind))
        taken.append((kind, min(cost, burst), limit))


async def refund_output(st, principal: str, max_tokens: int, used: int, v1: bool = False) -> None:
    if not st.s.limits_enabled or used >= max_tokens:
        return
    rate, burst = per_minute(st.s.v1_otpm if v1 else st.s.otpm)
    try:
        await st.store.take_tokens(principal, "otpm", -(max_tokens - used), rate, burst)
    except Exception:  # noqa: BLE001 - a lost refund only makes the limit stricter
        pass


async def refund_cached_input(st, principal: str, cached_tokens: int, v1: bool = False) -> None:
    """Input tokens llama already had in its prompt cache (the unchanged start of a chat) cost no
    prefill: give them back, so a long chat is charged for what the CPU actually read."""
    if not st.s.limits_enabled or cached_tokens <= 0:
        return
    rate, burst = per_minute(st.s.v1_itpm if v1 else st.s.itpm)
    try:
        await st.store.take_tokens(principal, "itpm", -cached_tokens, rate, burst)
    except Exception:  # noqa: BLE001 - a lost refund only makes the limit stricter
        pass


def record(st, route: str, stats: Stats, outcome: str) -> None:
    M.REQUESTS.labels(route, outcome).inc()
    if stats.queue_ms is not None:
        M.QUEUE_WAIT.labels(route).observe(stats.queue_ms / 1000)
    if stats.ttft_ms is not None:
        M.TTFT.labels(route).observe(stats.ttft_ms / 1000)
    if stats.total_ms is not None:
        M.TOTAL.labels(route).observe(stats.total_ms / 1000)
    prefill_ms = None
    if stats.ttft_ms is not None:
        prefill_ms = max(0.0, stats.ttft_ms - (stats.queue_ms or 0))
        M.PREFILL.labels(route).observe(prefill_ms / 1000)
    uncached = max(0, stats.prompt_tokens - stats.cached_tokens)
    prefill_tps = round(uncached / (prefill_ms / 1000), 1) if prefill_ms and uncached >= 64 else None
    M.OUTPUT_TOKENS.labels(route).inc(stats.output_tokens)
    M.PROMPT_TOKENS.labels(route).inc(stats.prompt_tokens)
    M.CACHED_TOKENS.labels(route).inc(stats.cached_tokens)
    if stats.tokens_per_second:
        M.TOKENS_PER_SECOND.labels(route).observe(stats.tokens_per_second)
    st.emf.emit(TTFTms=stats.ttft_ms, TotalMs=stats.total_ms, QueueWaitMs=stats.queue_ms,
                OutputTokens=stats.output_tokens, OutputTokensPerSecond=stats.tokens_per_second or None,
                CachedPromptTokens=stats.cached_tokens, PromptTokens=stats.prompt_tokens or None,
                PrefillMs=round(prefill_ms, 1) if prefill_ms is not None else None, PrefillTokensPerSecond=prefill_tps,
                UpstreamErrors=1 if outcome == "error" else None, SafetyBlocks=1 if outcome == "blocked" else None)
