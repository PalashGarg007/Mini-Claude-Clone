"""Gateway end to end: fake llama-server + real gateway over HTTP + moto.

Each test maps to a course Break scenario or a review risk:
  A  slot exhaustion          -> test_v1_queue_full_is_429_with_retry_after
  B  long prompts             -> test_long_prompt_lane_keeps_short_requests_moving
  C  idle timeout / waste     -> test_v1_nonstream_heartbeats_*, test_client_disconnect_frees_the_slot
  D  safety                   -> test_no_secret_in_default_prompt
  I  crash mid-stream         -> test_crash_mid_stream_saves_partial_and_is_retryable
  H  context overflow         -> test_context_exceeded_retries_with_trimmed_history
  risk: blocking boto3        -> test_slow_dynamodb_does_not_stall_other_streams
"""
import json
import threading
import time

import httpx
import pytest

import fake_llama
from conftest import API_KEY, login, parse_sse, wait_until

KEY = {"x-api-key": API_KEY}


def v1_body(**kw):
    body = {"messages": [{"role": "user", "content": "hello"}], "max_tokens": 50, "stream": False, "user_id": "artillery"}
    body.update(kw)
    return body


# ---------------------------------------------------------------------- /v1/chat (course contract)
def test_v1_requires_api_key(client):
    assert client.post("/v1/chat", json=v1_body()).status_code == 401
    assert client.post("/v1/chat", json=v1_body(), headers={"x-api-key": "wrong"}).status_code == 401


def test_v1_nonstream_contract(client):
    r = client.post("/v1/chat", json=v1_body(), headers=KEY)
    assert r.status_code == 200
    data = r.json()
    assert data["text"] == "Hello there!" and data["blocked"] is False
    for k in ("output_tokens", "thinking_tokens", "ttft_ms", "total_ms", "tokens_per_second"):
        assert k in data
    assert data["output_tokens"] == 3


def test_v1_stream_contract(client):
    with client.stream("POST", "/v1/chat", json=v1_body(stream=True), headers=KEY) as r:
        events = parse_sse(r.iter_lines())
    assert [e["type"] for e in events] == ["delta", "delta", "delta", "done"]
    assert events[-1]["output_tokens"] == 3


def test_v1_nonstream_heartbeats_keep_a_slow_answer_alive(client):
    """Break C: a 1.2 s prefill with a 0.3 s heartbeat: bytes flow long before the answer."""
    fake_llama.FAKE["prefill_s"] = 1.2
    first_byte = None
    start = time.monotonic()
    body = b""
    with client.stream("POST", "/v1/chat", json=v1_body(), headers=KEY) as r:
        assert r.status_code == 200
        for chunk in r.iter_bytes():
            if first_byte is None and chunk:
                first_byte = time.monotonic() - start
            body += chunk
    assert first_byte < 0.9
    assert body.startswith(b" ") and json.loads(body)["text"] == "Hello there!"   # whitespace + valid JSON


def test_v1_queue_full_is_429_with_retry_after(gateway_factory):
    """Break A: 2 slots + queue of 2; the 5th concurrent request is refused at once."""
    gw = gateway_factory(INFERENCE_SLOTS=2, MAX_QUEUE=2, V1_QUEUE_TIMEOUT_S=5)
    fake_llama.FAKE.update(prefill_s=1.5)
    results = []

    def call():
        with httpx.Client(base_url=gw.url, timeout=20) as c:
            r = c.post("/v1/chat", json=v1_body(), headers=KEY)
            results.append((r.status_code, r.headers.get("retry-after")))

    threads = [threading.Thread(target=call) for _ in range(6)]
    for t in threads:
        t.start()
        time.sleep(0.05)
    for t in threads:
        t.join()
    codes = sorted(c for c, _ in results)
    assert codes.count(429) >= 1 and codes.count(200) >= 4
    assert all(ra and int(ra) >= 1 for c, ra in results if c == 429)
    assert fake_llama.OBS["max_inflight"] <= 2             # llama never saw more than its slots


def test_long_prompt_lane_keeps_short_requests_moving(gateway_factory):
    """Break B: with one long lane, a 2nd long prompt waits but a short one gets the free slot."""
    gw = gateway_factory(INFERENCE_SLOTS=2, LONG_PROMPT_TOKENS=200, LONG_PROMPT_LANES=1, V1_QUEUE_TIMEOUT_S=8)
    fake_llama.FAKE.update(prefill_s=1.0)
    long_text = "req-00012 latency=124ms status=200\n" * 40       # > 200 tokens in the fake tokenizer
    timings = {}

    def call(name, text, delay):
        time.sleep(delay)
        with httpx.Client(base_url=gw.url, timeout=20) as c:
            t0 = time.monotonic()
            r = c.post("/v1/chat", json=v1_body(messages=[{"role": "user", "content": text}]), headers=KEY)
            timings[name] = (r.status_code, time.monotonic() - t0)

    ts = [threading.Thread(target=call, args=a) for a in (("long1", long_text, 0), ("long2", long_text, 0.1),
                                                          ("short", "hi", 0.2))]
    [t.start() for t in ts]
    [t.join() for t in ts]
    assert all(code == 200 for code, _ in timings.values())
    assert timings["short"][1] < timings["long2"][1]          # the short request did not queue behind long2


def test_client_disconnect_frees_the_slot(gateway, client):
    """Break C's second half: an abandoned request must stop generating."""
    fake_llama.FAKE.update(tokens=["tok "] * 200, token_s=0.05)
    with client.stream("POST", "/v1/chat", json=v1_body(stream=True, max_tokens=200), headers=KEY) as r:
        for line in r.iter_lines():
            if line.startswith("data: "):
                break                                         # read one token, then hang up
    assert wait_until(lambda: fake_llama.OBS["cancelled"] == 1, timeout=5)
    assert wait_until(lambda: fake_llama.OBS["inflight"] == 0)
    cfg = client.get("/debug/config", headers=KEY).json()
    assert wait_until(lambda: client.get("/debug/config", headers=KEY).json()["admission"]["in_use"] == 0)
    assert cfg is not None


def test_no_secret_in_default_prompt(client):
    """Break D, architectural fix: the default system prompt holds nothing to leak."""
    client.post("/v1/chat", json=v1_body(), headers=KEY)
    system = fake_llama.OBS["requests"][-1]["messages"][0]
    assert system["role"] == "system" and "BLUEFALCON42" not in system["content"]


def test_v1_prompt_bigger_than_a_slot_is_413(client):
    big = "9 " * 9000
    r = client.post("/v1/chat", json=v1_body(messages=[{"role": "user", "content": big}]), headers=KEY)
    assert r.status_code == 413 and fake_llama.OBS["requests"] == []


def test_ready_reflects_model_loading(client):
    assert client.get("/ready").status_code == 200
    fake_llama.FAKE["health_status"] = 503
    r = client.get("/ready")
    assert r.status_code == 503 and r.headers["retry-after"] == "10"
    assert client.get("/health").status_code == 200           # liveness stays up


# ---------------------------------------------------------------------- chat API
def _send(client, headers, chat_id, content="hello", client_msg_id=None, **kw):
    body = {"content": content, "client_msg_id": client_msg_id or "msg-" + str(time.time_ns())}
    body.update(kw)
    with client.stream("POST", "/api/chats/{}/messages".format(chat_id), json=body, headers=headers) as r:
        return r.status_code, parse_sse(r.iter_lines()) if r.status_code == 200 else r.read()


def test_api_requires_auth(client):
    assert client.get("/api/chats").status_code == 401
    assert client.get("/api/chats", headers={"Authorization": "Bearer nonsense"}).status_code == 401


def test_chat_flow_persists_and_queues_title(aws, client):
    h = login(client)
    chat = client.post("/api/chats", json={}, headers=h).json()
    code, events = _send(client, h, chat["chat_id"], "What is a load balancer?")
    assert code == 200
    types = [e["type"] for e in events]
    assert types[0] == "meta" and types[-1] == "done" and "delta" in types
    assert events[-1]["message"]["content"] == "Hello there!"
    detail = client.get("/api/chats/" + chat["chat_id"], headers=h).json()
    assert [m["role"] for m in detail["messages"]] == ["user", "assistant"]
    assert detail["messages"][1]["status"] == "complete"
    msgs = aws["sqs"].receive_message(QueueUrl=aws["queue_url"], MaxNumberOfMessages=10).get("Messages", [])
    assert "message.completed" in {json.loads(m["Body"])["type"] for m in msgs}
    titles = aws["sqs"].receive_message(QueueUrl=aws["title_queue_url"], MaxNumberOfMessages=10).get("Messages", [])
    assert [json.loads(m["Body"])["type"] for m in titles] == ["chat.created"]


def test_other_users_cannot_read_or_write_my_chat(client):
    alice, bob = login(client, "alice"), login(client, "bob")
    chat = client.post("/api/chats", json={}, headers=alice).json()
    assert client.get("/api/chats/" + chat["chat_id"], headers=bob).status_code == 404
    assert _send(client, bob, chat["chat_id"])[0] == 404
    assert client.get("/api/chats", headers=bob).json()["chats"] == []


def test_rename_and_delete(aws, client):
    h = login(client)
    chat = client.post("/api/chats", json={}, headers=h).json()
    assert client.patch("/api/chats/" + chat["chat_id"], json={"title": "Renamed"}, headers=h).json()["title"] == "Renamed"
    assert client.delete("/api/chats/" + chat["chat_id"], headers=h).status_code == 204
    assert client.get("/api/chats/" + chat["chat_id"], headers=h).status_code == 404
    msgs = aws["sqs"].receive_message(QueueUrl=aws["queue_url"], MaxNumberOfMessages=10).get("Messages", [])
    assert "chat.deleted" in {json.loads(m["Body"])["type"] for m in msgs}


def test_idempotent_retry_replays_instead_of_generating_twice(client):
    h = login(client)
    chat = client.post("/api/chats", json={}, headers=h).json()
    _, first = _send(client, h, chat["chat_id"], "hi", client_msg_id="same-id-0001")
    code, second = _send(client, h, chat["chat_id"], "hi", client_msg_id="same-id-0001")
    assert code == 200 and second[-1].get("replay") is True
    assert second[-1]["message"]["content"] == first[-1]["message"]["content"]
    assert len(fake_llama.OBS["requests"]) == 1
    assert len(client.get("/api/chats/" + chat["chat_id"], headers=h).json()["messages"]) == 2


def test_stop_saves_partial_and_frees_slot(client):
    h = login(client)
    chat = client.post("/api/chats", json={}, headers=h).json()
    fake_llama.FAKE.update(tokens=["word "] * 200, token_s=0.03)
    result = {}

    def run():
        result["r"] = _send(client, h, chat["chat_id"], "long please", max_tokens=200)

    t = threading.Thread(target=run)
    t.start()
    assert wait_until(lambda: fake_llama.OBS["inflight"] == 1)
    time.sleep(0.3)
    assert client.post("/api/chats/{}/stop".format(chat["chat_id"]), headers=h).json()["stopped"] is True
    t.join(timeout=10)
    events = result["r"][1]
    assert events[-1]["type"] == "done" and events[-1]["status"] == "stopped"
    assert wait_until(lambda: fake_llama.OBS["cancelled"] == 1)
    saved = client.get("/api/chats/" + chat["chat_id"], headers=h).json()["messages"][-1]
    assert saved["status"] == "stopped" and 0 < len(saved["content"]) < len("word ") * 200


def test_one_answer_at_a_time_per_user(client):
    h = login(client)
    a = client.post("/api/chats", json={}, headers=h).json()
    b = client.post("/api/chats", json={}, headers=h).json()
    fake_llama.FAKE.update(prefill_s=1.0)
    t = threading.Thread(target=_send, args=(client, h, a["chat_id"]))
    t.start()
    assert wait_until(lambda: fake_llama.OBS["inflight"] == 1)
    code, body = _send(client, h, b["chat_id"])
    t.join()
    assert code == 429 and b"concurrent" in body


def test_crash_mid_stream_saves_partial_and_is_retryable(client):
    """Break I: llama-server dies mid-answer."""
    h = login(client)
    chat = client.post("/api/chats", json={}, headers=h).json()
    fake_llama.FAKE.update(tokens=["a", "b", "c", "d"], drop_after=2)
    code, events = _send(client, h, chat["chat_id"])
    err = [e for e in events if e["type"] == "error"][0]
    assert err["reason"] == "interrupted" and err["retryable"] is True
    assert events[-1]["status"] == "error"
    saved = client.get("/api/chats/" + chat["chat_id"], headers=h).json()["messages"][-1]
    assert saved["status"] == "error" and saved["content"] == "ab"


def test_regenerate_replaces_the_last_answer(client):
    h = login(client)
    chat = client.post("/api/chats", json={}, headers=h).json()
    _send(client, h, chat["chat_id"], "hi")
    fake_llama.FAKE["tokens"] = ["Second", " try"]
    code, events = _send(client, h, chat["chat_id"], regenerate=True)
    msgs = client.get("/api/chats/" + chat["chat_id"], headers=h).json()["messages"]
    assert code == 200 and [m["role"] for m in msgs] == ["user", "assistant"] and msgs[-1]["content"] == "Second try"


def test_context_exceeded_retries_with_trimmed_history(client):
    """Break H backstop: if the estimate was wrong and llama says 'too big', retry once with less history."""
    h = login(client)
    chat = client.post("/api/chats", json={}, headers=h).json()
    _send(client, h, chat["chat_id"], "first")
    fake_llama.FAKE["overflow_once"] = True
    code, events = _send(client, h, chat["chat_id"], "second")
    assert events[-1]["status"] == "complete"
    assert len(fake_llama.OBS["requests"][-1]["messages"]) == 2          # system + newest only


def test_long_chat_is_trimmed_to_the_slot(client):
    h = login(client)
    chat = client.post("/api/chats", json={}, headers=h).json()
    for i in range(12):
        _send(client, h, chat["chat_id"], "x" * 1200)                     # ~400 fake tokens each
    code, events = _send(client, h, chat["chat_id"], "latest")
    meta = events[0]
    assert meta["dropped"] > 0 and meta["prompt_tokens"] <= meta["budget"]


def test_slow_dynamodb_does_not_stall_other_streams(gateway, client, monkeypatch):
    """Review risk #1: boto3 is synchronous; it must run off the event loop."""
    from claude_common.store import Store
    original = Store._list_messages

    def slow_list(self, chat_id):
        time.sleep(1.0)                      # a slow, blocking DynamoDB call
        return original(self, chat_id)

    monkeypatch.setattr(Store, "_list_messages", slow_list)
    fake_llama.FAKE.update(tokens=["t"] * 30, token_s=0.05)
    gaps = []

    def stream_v1():
        with httpx.Client(base_url=gateway.url, timeout=20) as c:
            last = None
            with c.stream("POST", "/v1/chat", json=v1_body(stream=True), headers=KEY) as r:
                for line in r.iter_lines():
                    if line.startswith("data: "):
                        now = time.monotonic()
                        if last is not None:
                            gaps.append(now - last)
                        last = now

    t = threading.Thread(target=stream_v1)
    t.start()
    time.sleep(0.3)
    h = login(client, "dora")
    chat = client.post("/api/chats", json={}, headers=h).json()
    _send(client, h, chat["chat_id"])         # triggers the slow call while the other stream runs
    t.join()
    assert max(gaps) < 0.5, "a blocking call stalled the event loop: max gap {:.2f}s".format(max(gaps))


def test_prometheus_metrics_exposed(client):
    client.post("/v1/chat", json=v1_body(), headers=KEY)
    text = client.get("/metrics").text
    assert "mcc_ttft_seconds_bucket" in text and 'mcc_requests_total{outcome="ok",route="v1"}' in text
