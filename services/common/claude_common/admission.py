"""Admission control: the single gate in front of llama-server's decode slots.

  slots          one permit per llama-server slot (--parallel); a request holds it for
                 its whole generation, like a DB connection from a pool (Week 3/4).
  priorities     0 = interactive users, 1 = background (titles). A background job only
                 gets a slot no eligible user is waiting for, so it never delays users.
  bounded queue  at most `max_queue` users wait; the next one gets 429 + Retry-After at
                 once instead of joining llama-server's unbounded internal queue (Break A).
  long lane      prompts over LONG_PROMPT_TOKENS also need one of `long_lanes` permits, so
                 at most that many expensive prefills share the CPU (Break B, head-of-line
                 blocking). Short requests queued behind a blocked long one still go first.
  global guard   if llama-server itself reports deferred requests, something else is
                 admitting work (a second gateway task mid-deploy): refuse instead of piling on.

Retry-After = ceil(ewma_service_seconds * (queued + 1) / slots): Little's Law with the
measured time per request, until the cost model below has data.

Cost model (token-aware, learned from finished requests): prefill speed (uncached prompt
tokens / (time to first token - queue wait)), decode speed, typical answer length and the
prompt-cache hit ratio. A request's estimated cost is uncached prompt / prefill speed +
expected answer / decode speed; the expected wait for a newcomer is the remaining cost of
everything running and queued ahead, divided by the slots. On AWS prefill (~80 tok/s) and not
the answer is what users wait for, so a per-request average hides the long prompts.

Deadline admission: a user request whose expected wait is longer than its own queue timeout
is refused at once (429 wait_too_long) instead of waiting and failing later; MAX_QUEUE stays
as a hard cap. Estimates are bounded (floors, caps), so a bad sample cannot lock users out.
"""
import asyncio
import heapq
import itertools
import math
import time
from dataclasses import dataclass, field
from typing import Callable, Optional

USER = 0
BACKGROUND = 1


class Rejected(Exception):
    def __init__(self, reason: str, retry_after: int):
        super().__init__(reason)
        self.reason = reason
        self.retry_after = retry_after


@dataclass(order=True)
class _Waiter:
    priority: int
    seq: int
    long: bool = field(compare=False)
    future: asyncio.Future = field(compare=False)
    est: float = field(default=0.0, compare=False)


@dataclass
class Ticket:
    long: bool
    priority: int
    granted_at: float
    waited_s: float
    est: float = 0.0


class Admission:
    def __init__(self, slots: int, max_queue: int, long_lanes: int = 1, ewma_init_s: float = 20.0,
                 deferred_fn: Optional[Callable[[], float]] = None, alpha: float = 0.2, deadline: bool = True):
        self.slots = slots
        self.max_queue = max_queue
        self.long_lanes = long_lanes
        self.deferred_fn = deferred_fn or (lambda: 0)
        self.alpha = alpha
        self.ewma_s = ewma_init_s
        self.deadline = deadline
        self.in_use = 0
        self.long_in_use = 0
        self._waiters = []          # heap of _Waiter
        self._seq = itertools.count()
        self._running = {}          # id(ticket) -> (estimated cost s, granted_at)
        # learned cost model (starting guesses are deliberately pessimistic-ish)
        self.prefill_tps = 150.0
        self.decode_tps = 15.0
        self.out_tokens = 200.0
        self.cache_ratio = 0.0
        self.observations = 0

    # ------------------------------------------------------------------ stats
    @property
    def queued_user(self) -> int:
        return sum(1 for w in self._waiters if w.priority == USER and not w.future.done())

    @property
    def queued_background(self) -> int:
        return sum(1 for w in self._waiters if w.priority == BACKGROUND and not w.future.done())

    @property
    def free_slots(self) -> int:
        return max(0, self.slots - self.in_use)

    # ------------------------------------------------------------------ cost model
    def estimate(self, prompt_tokens: int, max_tokens: int) -> float:
        """Seconds one request is expected to hold a slot."""
        uncached = max(0, prompt_tokens) * (1 - self.cache_ratio)
        out = min(max_tokens, self.out_tokens) if max_tokens else self.out_tokens
        return uncached / max(self.prefill_tps, 5.0) + out / max(self.decode_tps, 0.5)

    def observe(self, prompt_tokens: int, cached_tokens: int, prefill_s: float, output_tokens: int,
                decode_s: float) -> None:
        """Learn from a finished request (ignores samples too small to mean anything)."""
        a = self.alpha
        uncached = max(0, prompt_tokens - cached_tokens)
        if uncached >= 64 and prefill_s > 0.05:
            self.prefill_tps = (1 - a) * self.prefill_tps + a * min(uncached / prefill_s, 5000.0)
        if output_tokens >= 8 and decode_s > 0.05:
            self.decode_tps = (1 - a) * self.decode_tps + a * min(output_tokens / decode_s, 500.0)
        if output_tokens > 0:
            self.out_tokens = (1 - a) * self.out_tokens + a * output_tokens
        if prompt_tokens > 0:
            self.cache_ratio = (1 - a) * self.cache_ratio + a * min(1.0, cached_tokens / prompt_tokens)
        self.observations += 1

    def expected_wait(self, priority: int = USER) -> float:
        """Seconds a newcomer of this priority would wait for a slot."""
        ahead = [w for w in self._waiters if not w.future.done() and w.priority <= priority]
        if self.in_use < self.slots and not ahead:
            return 0.0
        now = time.monotonic()
        running = sum(max(0.0, est - (now - t0)) for est, t0 in self._running.values())
        if not self._running and self.in_use:             # tickets without estimates: fall back
            running = self.ewma_s * self.in_use / 2
        queued = sum(w.est or self.ewma_s for w in ahead)
        return (running + queued) / max(1, self.slots)

    def retry_after(self) -> int:
        if self.observations and self._running:
            return max(1, math.ceil(self.expected_wait()))
        return max(1, math.ceil(self.ewma_s * (self.queued_user + 1) / max(1, self.slots)))

    def snapshot(self) -> dict:
        return {"in_use": self.in_use, "queued_user": self.queued_user, "ewma_service_s": round(self.ewma_s, 2),
                "prefill_tok_s": round(self.prefill_tps, 1), "decode_tok_s": round(self.decode_tps, 1),
                "answer_tokens": round(self.out_tokens), "cache_ratio": round(self.cache_ratio, 2),
                "expected_wait_s": round(self.expected_wait(), 1), "observations": self.observations}

    # ------------------------------------------------------------------ core
    def check(self, priority: int = USER, est_s: float = 0.0, deadline_s: Optional[float] = None) -> None:
        """Fast, synchronous refusal BEFORE a response starts (so the client gets a real 429)."""
        if self.deferred_fn() > 0:
            raise Rejected("overloaded", self.retry_after())
        if priority == USER and self.free_slots == 0 and self.queued_user >= self.max_queue:
            raise Rejected("queue_full", self.retry_after())
        if self.deadline and priority == USER and deadline_s and self.observations:
            wait = self.expected_wait(priority)
            if wait > deadline_s:            # it would wait, then time out anyway: say so now
                raise Rejected("wait_too_long", max(1, math.ceil(wait - deadline_s)))

    async def acquire(self, priority: int = USER, long: bool = False, timeout: float = 20.0,
                      est_s: float = 0.0) -> Ticket:
        self.check(priority, est_s, timeout)
        loop = asyncio.get_running_loop()
        waiter = _Waiter(priority, next(self._seq), long, loop.create_future(), est_s)
        heapq.heappush(self._waiters, waiter)
        start = time.monotonic()
        self._dispatch()
        try:
            await asyncio.wait_for(asyncio.shield(waiter.future), timeout=timeout)
        except asyncio.TimeoutError:
            self._abandon(waiter)
            raise Rejected("queue_timeout", self.retry_after())
        except asyncio.CancelledError:
            self._abandon(waiter)
            raise
        ticket = Ticket(long=long, priority=priority, granted_at=time.monotonic(),
                        waited_s=time.monotonic() - start, est=est_s)
        if est_s:
            self._running[id(ticket)] = (est_s, ticket.granted_at)
        return ticket

    def release(self, ticket: Ticket, completed: bool = True) -> None:
        self._running.pop(id(ticket), None)
        self.in_use -= 1
        if ticket.long:
            self.long_in_use -= 1
        if completed:
            service = time.monotonic() - ticket.granted_at
            self.ewma_s = (1 - self.alpha) * self.ewma_s + self.alpha * service
        self._dispatch()

    # ------------------------------------------------------------------ internals
    def _abandon(self, waiter: _Waiter) -> None:
        if waiter.future.done() and not waiter.future.cancelled():
            # granted at the same instant we gave up: hand the permit back
            self.release(Ticket(waiter.long, waiter.priority, time.monotonic(), 0.0), completed=False)
        else:
            waiter.future.cancel()
        self._waiters = [w for w in self._waiters if w is not waiter]
        heapq.heapify(self._waiters)

    def _dispatch(self) -> None:
        """Grant permits in (priority, arrival) order to every waiter that is eligible now."""
        if self.in_use >= self.slots:
            return
        remaining = []
        while self._waiters and self.in_use < self.slots:
            w = heapq.heappop(self._waiters)
            if w.future.done():
                continue
            if w.long and self.long_in_use >= self.long_lanes:
                remaining.append(w)          # blocked by the long lane; let others pass
                continue
            self.in_use += 1
            if w.long:
                self.long_in_use += 1
            w.future.set_result(True)
        for w in remaining:
            heapq.heappush(self._waiters, w)
