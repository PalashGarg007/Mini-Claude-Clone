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
measured time per request.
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


@dataclass
class Ticket:
    long: bool
    priority: int
    granted_at: float
    waited_s: float


class Admission:
    def __init__(self, slots: int, max_queue: int, long_lanes: int = 1, ewma_init_s: float = 20.0,
                 deferred_fn: Optional[Callable[[], float]] = None, alpha: float = 0.2):
        self.slots = slots
        self.max_queue = max_queue
        self.long_lanes = long_lanes
        self.deferred_fn = deferred_fn or (lambda: 0)
        self.alpha = alpha
        self.ewma_s = ewma_init_s
        self.in_use = 0
        self.long_in_use = 0
        self._waiters = []          # heap of _Waiter
        self._seq = itertools.count()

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

    def retry_after(self) -> int:
        return max(1, math.ceil(self.ewma_s * (self.queued_user + 1) / max(1, self.slots)))

    # ------------------------------------------------------------------ core
    def check(self, priority: int = USER) -> None:
        """Fast, synchronous refusal BEFORE a response starts (so the client gets a real 429)."""
        if self.deferred_fn() > 0:
            raise Rejected("overloaded", self.retry_after())
        if priority == USER and self.free_slots == 0 and self.queued_user >= self.max_queue:
            raise Rejected("queue_full", self.retry_after())

    async def acquire(self, priority: int = USER, long: bool = False, timeout: float = 20.0) -> Ticket:
        self.check(priority)
        loop = asyncio.get_running_loop()
        waiter = _Waiter(priority, next(self._seq), long, loop.create_future())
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
        return Ticket(long=long, priority=priority, granted_at=time.monotonic(),
                      waited_s=time.monotonic() - start)

    def release(self, ticket: Ticket, completed: bool = True) -> None:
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
