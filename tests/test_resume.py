"""Resumable chat streams: a dropped connection no longer kills the answer.

  * reconnect within STREAM_RESUME_GRACE_S -> the missed text, then the rest, nothing lost
  * nobody comes back -> the answer is cancelled after the grace window and the slot freed
  * a retried POST (same client_msg_id) joins the live answer instead of a 409
  * an explicit Stop still cancels at once; /v1/chat (Break C) is untouched
"""
import json
import time

import httpx
import pytest

import fake_llama
from conftest import login, parse_sse, wait_until

TOKENS = ["t{} ".format(i) for i in range(40)]


@pytest.fixture
def gw(gateway_factory):
    return gateway_factory(STREAM_RESUME_GRACE_S="3")


def _start(c, h, chat_id, msg_id, read_deltas):
    """Send, read `read_deltas` deltas, then drop the connection. Returns the deltas read."""
    got = []
    with c.stream("POST", "/api/chats/{}/messages".format(chat_id), headers=h,
                  json={"content": "count", "client_msg_id": msg_id}) as r:
        for line in r.iter_lines():
            if line.startswith("data: "):
                ev = json.loads(line[6:])
                if ev["type"] == "delta":
                    got.append(ev["text"])
                    if len(got) == read_deltas:
                        break
    return got


def test_reconnect_gets_the_missed_text_and_the_rest(gw):
    fake_llama.FAKE.update(tokens=TOKENS, token_s=0.05)
    with httpx.Client(base_url=gw.url, timeout=20) as c:
        h = login(c, "resume")
        chat = c.post("/api/chats", json={}, headers=h).json()
        first = _start(c, h, chat["chat_id"], "resume-msg-0001", 5)
        time.sleep(0.4)                                        # tokens keep coming while we are away
        with c.stream("GET", "/api/chats/{}/stream".format(chat["chat_id"]), params={"after": len(first)},
                      headers=h) as r:
            assert r.status_code == 200
            events = parse_sse(r.iter_lines())
        assert events[0]["type"] == "meta" and events[1].get("resumed") is True
        assert events[1]["upto"] == len(first) + len(events[1]["text"].split())   # deltas covered so far
        rest = [e["text"] for e in events if e["type"] == "delta"]
        assert "".join(first + rest) == "".join(TOKENS)       # nothing lost, nothing twice
        assert events[-1]["type"] == "done" and events[-1]["status"] == "complete"
        saved = c.get("/api/chats/" + chat["chat_id"], headers=h).json()["messages"][-1]
        assert saved["status"] == "complete" and saved["content"] == "".join(TOKENS)
    assert fake_llama.OBS["cancelled"] == 0


def test_nobody_comes_back_so_the_slot_is_freed(gw):
    fake_llama.FAKE.update(tokens=["x "] * 400, token_s=0.05)
    with httpx.Client(base_url=gw.url, timeout=20) as c:
        h = login(c, "gone")
        chat = c.post("/api/chats", json={}, headers=h).json()
        _start(c, h, chat["chat_id"], "gone-msg-00001", 2)
        assert fake_llama.OBS["cancelled"] == 0
        time.sleep(1.0)
        assert fake_llama.OBS["inflight"] == 1                # still generating inside the grace window
        assert wait_until(lambda: fake_llama.OBS["cancelled"] == 1, 6)
        assert wait_until(lambda: fake_llama.OBS["inflight"] == 0, 3)
        assert wait_until(lambda: c.get("/api/chats/" + chat["chat_id"], headers=h).json()["messages"][-1]
                          .get("status") == "stopped", 5)
        r = c.get("/api/chats/{}/stream".format(chat["chat_id"]), headers=h)
        assert r.status_code == 404 and r.json()["detail"]["error"] == "no_active_answer"


def test_retried_post_joins_the_live_answer(gw):
    fake_llama.FAKE.update(tokens=TOKENS, token_s=0.03)
    with httpx.Client(base_url=gw.url, timeout=20) as c:
        h = login(c, "retry")
        chat = c.post("/api/chats", json={}, headers=h).json()
        _start(c, h, chat["chat_id"], "retry-msg-00001", 3)
        with c.stream("POST", "/api/chats/{}/messages".format(chat["chat_id"]), headers=h,
                      json={"content": "count", "client_msg_id": "retry-msg-00001"}) as r:
            assert r.status_code == 200                          # not 409
            events = parse_sse(r.iter_lines())
        assert "".join(e["text"] for e in events if e["type"] == "delta") == "".join(TOKENS)
        assert len(fake_llama.OBS["requests"]) == 1             # one generation, two readers


def test_explicit_stop_is_still_immediate(gw):
    fake_llama.FAKE.update(tokens=["y "] * 400, token_s=0.05)
    with httpx.Client(base_url=gw.url, timeout=20) as c:
        h = login(c, "stopper")
        chat = c.post("/api/chats", json={}, headers=h).json()
        _start(c, h, chat["chat_id"], "stop-msg-000001", 2)
        t0 = time.time()
        assert c.post("/api/chats/{}/stop".format(chat["chat_id"]), headers=h).json()["stopped"] is True
        assert wait_until(lambda: fake_llama.OBS["cancelled"] == 1, 2)
        assert time.time() - t0 < 2                              # not the 3 s grace window


def test_resume_is_owner_only(gw):
    with httpx.Client(base_url=gw.url, timeout=20) as c:
        owner, other = login(c, "own-r"), login(c, "oth-r")
        chat = c.post("/api/chats", json={}, headers=owner).json()
        assert c.get("/api/chats/{}/stream".format(chat["chat_id"]), headers=other).status_code == 404
