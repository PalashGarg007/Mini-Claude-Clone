"""The UI's usage meter: GET /api/usage (per-minute limits left + context window used)."""
import httpx

from claude_common.context import context_usage
from conftest import login
from test_gateway import _send


def test_usage_needs_a_login(client):
    assert client.get("/api/usage").status_code == 401


def test_fresh_user_has_every_limit_full(gateway_factory):
    gw = gateway_factory(LIMIT_RPM=20, LIMIT_ITPM=40000, LIMIT_OTPM=8000)
    with httpx.Client(base_url=gw.url, timeout=20) as c:
        u = c.get("/api/usage", headers=login(c, "fresh")).json()
    assert u["limits_enabled"] is True and u["context"] is None
    assert [(l["kind"], l["remaining"], l["limit"], l["full_in_s"]) for l in u["limits"]] == [
        ("rpm", 20, 20, 0.0), ("itpm", 40000, 40000, 0.0), ("otpm", 8000, 8000, 0.0)]


def test_meter_goes_down_after_a_message_and_shows_context(gateway_factory):
    # slow refills (6 messages/min, 600 input tokens/min) so a slow moment in a long run cannot refill the
    # buckets before the check
    gw = gateway_factory(LIMIT_RPM=6, LIMIT_ITPM=600, LIMIT_OTPM=8000)   # itpm refills 10 tokens/s
    with httpx.Client(base_url=gw.url, timeout=20) as c:
        h = login(c, "meter")
        chat = c.post("/api/chats", json={}, headers=h).json()
        code, _ = _send(c, h, chat["chat_id"], "hello there")
        assert code == 200
        u = c.get("/api/usage", params={"chat_id": chat["chat_id"]}, headers=h).json()
    left = {l["kind"]: l for l in u["limits"]}
    assert left["rpm"]["remaining"] == 5 and left["rpm"]["full_in_s"] > 0
    assert left["itpm"]["remaining"] < left["itpm"]["limit"]
    # output was pre-charged at max_tokens (512), then refunded down to what the answer used
    # (3 tokens); the bucket refills at 8000/60 = 133 tokens/s, so allow for a few seconds
    assert 8000 - 512 + 300 < left["otpm"]["remaining"] <= 8000
    ctx = u["context"]
    assert ctx["dropped"] == 0 and ctx["used"] == ctx["total"] and 0 < ctx["used"] < ctx["budget"]
    assert ctx["budget"] == ctx["ctx_per_slot"] - ctx["max_tokens"] - 128


def test_usage_of_someone_elses_chat_is_404(client):
    owner, other = login(client, "owner"), login(client, "other")
    chat = client.post("/api/chats", json={}, headers=owner).json()
    assert client.get("/api/usage", params={"chat_id": chat["chat_id"]}, headers=other).status_code == 404


def test_usage_with_limits_off(gateway_factory):
    gw = gateway_factory(LIMITS_ENABLED="false")
    with httpx.Client(base_url=gw.url, timeout=20) as c:
        u = c.get("/api/usage", headers=login(c)).json()
    assert u["limits_enabled"] is False and u["limits"] == []


def test_context_usage_matches_trimming():
    history = [{"role": "user" if i % 2 == 0 else "assistant", "content": "x", "tokens": 400} for i in range(20)]
    u = context_usage(system_tokens=30, history=history, max_tokens=512, ctx_per_slot=4096)
    assert u["budget"] == 4096 - 512 - 128
    assert u["total"] > u["budget"] >= u["used"] and u["dropped"] > 0
    small = context_usage(30, history[:2], 512, 4096)
    assert small["dropped"] == 0 and small["used"] == small["total"]


def test_limits_come_from_the_environment(gateway_factory):
    """The numbers in .env (LIMIT_*) reach the limiter and the meter; empty = default."""
    gw = gateway_factory(LIMIT_RPM="7", LIMIT_ITPM="", LIMIT_OTPM="3000")
    with httpx.Client(base_url=gw.url, timeout=20) as c:
        u = c.get("/api/usage", headers=login(c, "envuser")).json()
    assert {l["kind"]: l["limit"] for l in u["limits"]} == {"rpm": 7, "itpm": 40000, "otpm": 3000}


def test_nonsense_limits_stop_the_gateway_at_startup(monkeypatch):
    import pytest
    from app.state import check_limits
    from claude_common.config import Settings
    monkeypatch.setenv("LIMIT_RPM", "0")
    with pytest.raises(RuntimeError, match="LIMIT_RPM"):
        check_limits(Settings())
    monkeypatch.setenv("LIMIT_RPM", "20")
    monkeypatch.setenv("DEFAULT_MAX_TOKENS", "2000")
    with pytest.raises(RuntimeError, match="MAX_TOKENS_CAP"):
        check_limits(Settings())
    monkeypatch.setenv("DEFAULT_MAX_TOKENS", "512")
    monkeypatch.setenv("LIMIT_OTPM", "100")
    with pytest.raises(RuntimeError, match="LIMIT_OTPM"):
        check_limits(Settings())


def test_cached_prompt_tokens_are_refunded_from_the_input_limit(gateway_factory):
    """Tokens llama already had cached cost no prefill (AWS: prefill is the bottleneck, ~80 tok/s)."""
    import fake_llama
    gw = gateway_factory(LIMIT_ITPM=600)                     # 10 tokens/s refill: slow enough to measure
    with httpx.Client(base_url=gw.url, timeout=20) as c:
        h = login(c, "cache-refund")
        chat = c.post("/api/chats", json={}, headers=h).json()
        fake_llama.FAKE["cached_tokens"] = 0
        _send(c, h, chat["chat_id"], "x" * 600)
        uncached = {l["kind"]: l for l in c.get("/api/usage", headers=h).json()["limits"]}["itpm"]["remaining"]
        other = login(c, "cache-refund-2")
        chat2 = c.post("/api/chats", json={}, headers=other).json()
        fake_llama.FAKE["cached_tokens"] = 150
        _send(c, other, chat2["chat_id"], "x" * 600)
        cached = {l["kind"]: l for l in c.get("/api/usage", headers=other).json()["limits"]}["itpm"]["remaining"]
    assert cached - uncached >= 140                           # the 150 cached tokens came back
