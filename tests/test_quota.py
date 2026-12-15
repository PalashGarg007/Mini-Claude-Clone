"""Usage ledger + 5-hour window (chat UI users only; /v1/chat is never limited by it)."""
import time

import httpx
import pytest

from conftest import API_KEY, login
from test_gateway import _send

WINDOW = 5 * 3600


def test_window_opens_accumulates_and_expires(aws):
    store, t0 = aws["store"], 1_800_000_000.0
    assert store._get_quota("u", WINDOW, t0)["window_start"] is None
    store._add_usage("u", 100, 50, 1, WINDOW, t0)
    store._add_usage("u", 30, 20, 1, WINDOW, t0 + 60)
    q = store._get_quota("u", WINDOW, t0 + 120)
    assert (q["out"], q["inp"], q["msgs"]) == (130, 70, 2) and q["window_start"] == t0
    assert store._get_quota("u", WINDOW, t0 + WINDOW + 1)["out"] == 0          # expired = empty
    store._add_usage("u", 7, 1, 1, WINDOW, t0 + WINDOW + 5)                    # opens a new window
    q = store._get_quota("u", WINDOW, t0 + WINDOW + 10)
    assert (q["out"], q["msgs"], q["window_start"]) == (7, 1, t0 + WINDOW + 5)
    days = store._usage_days("u")
    assert sum(d["output_tokens"] for d in days) == 137 and sum(d["messages"] for d in days) == 3


def test_ui_user_is_stopped_at_the_window_limit_but_v1_is_not(gateway_factory):
    gw = gateway_factory(QUOTA_MESSAGES=2, QUOTA_OUTPUT_TOKENS=0)
    with httpx.Client(base_url=gw.url, timeout=20) as c:
        h = login(c, "quota")
        chat = c.post("/api/chats", json={}, headers=h).json()
        assert _send(c, h, chat["chat_id"], "one")[0] == 200
        assert _send(c, h, chat["chat_id"], "two")[0] == 200
        with c.stream("POST", "/api/chats/{}/messages".format(chat["chat_id"]), headers=h,
                      json={"content": "three", "client_msg_id": "q-three-123"}) as r:
            r.read()
            assert r.status_code == 429
            body = r.json()["detail"]
            assert body["reason"] == "quota" and body["reset_at"]
            assert 4.9 * 3600 < int(r.headers["Retry-After"]) <= WINDOW
        assert _send(c, h, chat["chat_id"], "three", client_msg_id="q-three-123")[0] == 429   # retry: still refused
        u = c.get("/api/usage", headers=h).json()
        assert u["quota"]["messages"] == {"used": 2, "limit": 2} and u["quota"]["resets_at"]
        assert u["today"]["messages"] == 2 and u["today"]["output_tokens"] == 6
        other = login(c, "someone-else")                                   # per user
        chat2 = c.post("/api/chats", json={}, headers=other).json()
        assert _send(c, other, chat2["chat_id"], "hi")[0] == 200
        body = {"messages": [{"role": "user", "content": "hi"}], "max_tokens": 5}
        for _ in range(3):                                                  # the graded path never sees it
            assert c.post("/v1/chat", json=body, headers={"x-api-key": API_KEY}).status_code == 200


def test_usage_shows_an_unopened_window(client):
    u = client.get("/api/usage", headers=login(client, "fresh-q")).json()
    assert u["quota"]["enabled"] and u["quota"]["resets_at"] is None and u["quota"]["messages"]["used"] == 0
    assert u["today"] is None


def test_quota_settings_that_make_no_sense_stop_startup(monkeypatch):
    from app.state import check_limits
    from claude_common.config import Settings
    monkeypatch.setenv("QUOTA_OUTPUT_TOKENS", "100")
    with pytest.raises(RuntimeError, match="QUOTA_OUTPUT_TOKENS"):
        check_limits(Settings())
    monkeypatch.setenv("QUOTA_OUTPUT_TOKENS", "60000")
    monkeypatch.setenv("QUOTA_WINDOW_H", "0")
    with pytest.raises(RuntimeError, match="QUOTA_WINDOW_H"):
        check_limits(Settings())
