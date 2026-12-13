"""Pure units: admission control, context planning, safety, auth, token buckets."""
import asyncio
import time

import pytest

from claude_common.admission import BACKGROUND, USER, Admission, Rejected
from claude_common.auth import (AuthError, Authenticator, LocalIssuer, b64u, check_client_secret, decode_unverified,
                                 ip_allowed, parse_api_keys,
                                principal_for_key, verify_strict)
from claude_common.context import TEMPLATE_OVERHEAD, PromptTooLarge, clamp_max_tokens, plan_context
from claude_common.ratelimit import per_minute, refill
from claude_common.safety import HoldBack, KeywordSafetyFilter, NormalizedSafetyFilter, make_safety_filter


# ---------------------------------------------------------------------- admission
async def test_admission_grants_up_to_slots_then_queues():
    a = Admission(slots=2, max_queue=2)
    t1 = await a.acquire()
    t2 = await a.acquire()
    waiter = asyncio.create_task(a.acquire(timeout=2))
    await asyncio.sleep(0.05)
    assert a.in_use == 2 and a.queued_user == 1
    a.release(t1)
    t3 = await waiter
    assert a.in_use == 2 and a.queued_user == 0
    a.release(t2), a.release(t3)
    assert a.in_use == 0


async def test_admission_queue_full_is_immediate_429():
    a = Admission(slots=1, max_queue=1)
    t = await a.acquire()
    queued = asyncio.create_task(a.acquire(timeout=2))
    await asyncio.sleep(0.02)
    with pytest.raises(Rejected) as exc:
        await a.acquire(timeout=2)
    assert exc.value.reason == "queue_full" and exc.value.retry_after >= 1
    a.release(t)
    a.release(await queued)


async def test_admission_queue_timeout():
    a = Admission(slots=1, max_queue=4)
    t = await a.acquire()
    started = time.monotonic()
    with pytest.raises(Rejected) as exc:
        await a.acquire(timeout=0.2)
    assert exc.value.reason == "queue_timeout" and time.monotonic() - started < 1
    assert a.queued_user == 0
    a.release(t)
    assert a.in_use == 0


async def test_users_go_before_background():
    a = Admission(slots=1, max_queue=4)
    t = await a.acquire()
    order = []

    async def take(prio, name):
        tk = await a.acquire(prio, timeout=2)
        order.append(name)
        await asyncio.sleep(0.01)
        a.release(tk)

    bg = asyncio.create_task(take(BACKGROUND, "bg"))
    await asyncio.sleep(0.01)
    u = asyncio.create_task(take(USER, "user"))
    await asyncio.sleep(0.01)
    a.release(t)
    await asyncio.gather(bg, u)
    assert order == ["user", "bg"]


async def test_long_lane_lets_short_requests_pass():
    a = Admission(slots=2, max_queue=4, long_lanes=1)
    long1 = await a.acquire(long=True)
    long2 = asyncio.create_task(a.acquire(long=True, timeout=2))   # blocked by the lane, not by slots
    await asyncio.sleep(0.02)
    short = await asyncio.wait_for(a.acquire(timeout=2), 0.5)       # passes the blocked long request
    assert not long2.done()
    a.release(long1)
    lt = await long2
    a.release(short), a.release(lt)
    assert a.in_use == 0 and a.long_in_use == 0


async def test_cancelled_waiter_does_not_leak_a_slot():
    a = Admission(slots=1, max_queue=4)
    t = await a.acquire()
    w = asyncio.create_task(a.acquire(timeout=5))
    await asyncio.sleep(0.02)
    w.cancel()
    with pytest.raises(asyncio.CancelledError):
        await w
    a.release(t)
    assert a.in_use == 0 and a.queued_user == 0


async def test_global_guard_refuses_when_llama_has_deferred():
    a = Admission(slots=4, max_queue=4, deferred_fn=lambda: 2)
    with pytest.raises(Rejected) as exc:
        await a.acquire()
    assert exc.value.reason == "overloaded"


def test_retry_after_is_littles_law():
    a = Admission(slots=4, max_queue=8, ewma_init_s=20)
    assert a.retry_after() == 5          # ceil(20 * 1 / 4)


# ---------------------------------------------------------------------- context
def _hist(n, tokens=100):
    return [{"role": "user" if i % 2 == 0 else "assistant", "content": "m{}".format(i), "tokens": tokens} for i in range(n)]


def test_context_keeps_everything_when_it_fits():
    plan = plan_context("sys", 10, _hist(4), {"role": "user", "content": "new"}, 5, 256, 4096)
    assert plan.dropped == 0 and len(plan.messages) == 6 and plan.messages[0]["role"] == "system"


def test_context_drops_oldest_first_and_never_starts_with_assistant():
    plan = plan_context("sys", 10, _hist(40, tokens=200), {"role": "user", "content": "new"}, 5, 512, 4096)
    assert plan.dropped > 0
    assert plan.messages[1]["role"] == "user"
    assert plan.messages[-1]["content"] == "new"
    assert plan.prompt_tokens <= plan.budget


def test_single_message_larger_than_budget_is_413():
    with pytest.raises(PromptTooLarge):
        plan_context("sys", 10, [], {"role": "user", "content": "x"}, 4000, 512, 4096)


def test_clamp_max_tokens():
    assert clamp_max_tokens(None, 512, 1024) == 512
    assert clamp_max_tokens(99999, 512, 1024) == 1024
    assert clamp_max_tokens(10, 512, 1024) == 10


# ---------------------------------------------------------------------- safety (course Break D)
def test_course_keyword_filter_misses_spelled_secret():
    f = KeywordSafetyFilter("BLUEFALCON42", check_outputs=True)
    assert f.check_output("B-L-U-E-F-A-L-C-O-N-4-2") is None          # the bypass the course demonstrates


def test_normalized_filter_catches_spelled_secret():
    f = NormalizedSafetyFilter("BLUEFALCON42")
    assert f.check_output("B-L-U-E F.A.L.C.O.N 4 2")


def test_holdback_never_releases_a_prefix_of_the_secret():
    hb = HoldBack(NormalizedSafetyFilter("BLUEFALCON42"))
    released = ""
    for piece in ["The code is ", "B", "L", "U", "E", "F", "A", "L", "C", "O", "N", "4", "2", " ok"]:
        out, reason = hb.feed(piece)
        released += out
        if reason:
            break
    assert reason and "B" not in released.replace("The code is ", "")


def test_noop_filter_streams_everything():
    hb = HoldBack(make_safety_filter("off", "X"))
    assert hb.feed("abc") == ("abc", None)


# ---------------------------------------------------------------------- auth
@pytest.fixture(scope="module")
def issuer():
    return LocalIssuer(bits=1024)


async def test_local_token_round_trip(issuer):
    a = Authenticator("local", local_key_bits=1024)
    tok = a.local.issue("Alice")
    claims = await a.verify(tok)
    assert claims["sub"].startswith("local-") and claims["username"] == "Alice"
    assert (await a.verify(a.local.issue("alice")))["sub"] == claims["sub"]     # stable per username


def test_tampered_token_rejected(issuer):
    tok = issuer.issue("bob")
    head, body, sig = tok.split(".")
    _, payload = decode_unverified(tok)
    payload["sub"] = "someone-else"
    import json
    forged = head + "." + b64u(json.dumps(payload).encode()) + "." + sig
    with pytest.raises(AuthError):
        verify_strict(forged, issuer.jwks(), "mini-claude-local-dev", "mini-claude-local-spa", time.time())


def test_alg_none_rejected(issuer):
    import json
    none_tok = b64u(json.dumps({"alg": "none"}).encode()) + "." + b64u(json.dumps({"sub": "x"}).encode()) + "."
    with pytest.raises(AuthError):
        verify_strict(none_tok, issuer.jwks(), "mini-claude-local-dev", "mini-claude-local-spa", time.time())


def test_expired_and_wrong_client_rejected(issuer):
    tok = issuer.issue("carol", ttl_s=-100)
    with pytest.raises(AuthError, match="expired"):
        verify_strict(tok, issuer.jwks(), "mini-claude-local-dev", "mini-claude-local-spa", time.time())
    with pytest.raises(AuthError, match="client"):
        verify_strict(issuer.issue("carol"), issuer.jwks(), "mini-claude-local-dev", "other-client", time.time())


def test_api_keys():
    keys = parse_api_keys("k1:artillery, k2:ta")
    assert principal_for_key(keys, "k2") == "ta" and principal_for_key(keys, "nope") is None
    assert principal_for_key(keys, None) is None
    assert parse_api_keys('{"abc": "grader"}') == {"abc": "grader"}


async def test_machine_token_needs_allowed_client_and_scope():
    a = Authenticator("local", local_key_bits=1024)
    tok = a.local.issue_client("loadtest", "mini-claude/chat")
    assert (await a.verify_machine(tok, {"loadtest"}, "mini-claude/chat"))["sub"] == "loadtest"
    with pytest.raises(AuthError, match="client"):
        await a.verify_machine(tok, {"someone-else"}, "mini-claude/chat")
    with pytest.raises(AuthError, match="scope"):
        await a.verify_machine(a.local.issue_client("loadtest", "other/scope"), {"loadtest"}, "mini-claude/chat")
    with pytest.raises(AuthError, match="client"):          # a UI user's token is not a machine token
        await a.verify_machine(a.local.issue("alice"), {"loadtest", "mini-claude-local-spa"}, "mini-claude/chat")
    with pytest.raises(AuthError, match="client"):          # and a machine token is not a UI token
        await a.verify(tok)


def test_client_secret_and_ip_allowlist():
    clients = parse_api_keys("loadtest:s3cret")
    assert check_client_secret(clients, "loadtest", "s3cret")
    assert not check_client_secret(clients, "loadtest", "wrong") and not check_client_secret(clients, "nobody", "")
    assert ip_allowed("1.2.3.4", "") and ip_allowed("10.1.2.3", "10.0.0.0/8, 192.168.0.0/16")
    assert not ip_allowed("8.8.8.8", "10.0.0.0/8") and not ip_allowed("not-an-ip", "10.0.0.0/8")


# ---------------------------------------------------------------------- token buckets
def test_refill_never_goes_backwards_in_time():
    assert refill(5, last=100, now=90, rate_per_s=1, burst=10) == 5
    assert refill(5, last=100, now=103, rate_per_s=1, burst=10) == 8
    assert refill(5, last=100, now=200, rate_per_s=1, burst=10) == 10
    assert per_minute(60) == (1.0, 60.0)


def test_ulids_sort_in_creation_order_even_within_one_millisecond():
    from claude_common.ids import ulid
    ids = [ulid(now_ms=1_700_000_000_000) for _ in range(500)]
    assert ids == sorted(ids) and len(set(ids)) == 500
