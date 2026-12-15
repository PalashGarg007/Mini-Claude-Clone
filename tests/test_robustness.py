"""Robustness changes A1-A5 (design review, 2026-12-15).

  A1  drain mode: on shutdown the gateway refuses NEW work (503, Retry-After) and /health
      turns 503, while streams already running finish
  A3  a search outage is retried with a growing delay as a NEW message, never burned into
      the dead-letter queue
  A4  outbox: events that must not be lost are re-published by the worker's sweeper
  A5  the send path reads only the newest window of a chat; the UI pages older messages
"""
import json
import threading
import time

import httpx

import fake_llama
from conftest import login, parse_sse, wait_until
from test_gateway import _send
from test_worker import FakeSearch, _send_chat, worker_env  # noqa: F401  (fixture)


def _mcc():
    from app.main import app
    return app.state.mcc


# ---------------------------------------------------------------------- A1 drain
def test_draining_gateway_finishes_streams_but_takes_no_new_work(client):
    h = login(client, "drain")
    chat = client.post("/api/chats", json={}, headers=h).json()
    fake_llama.FAKE.update(tokens=["tok "] * 12, token_s=0.1)
    out = {}

    def stream():
        out["code"], out["events"] = _send(client, h, chat["chat_id"], "long answer please")
    t = threading.Thread(target=stream)
    t.start()
    assert wait_until(lambda: fake_llama.OBS["inflight"] == 1, 5)
    _mcc().draining = True                                    # what SIGTERM does
    try:
        assert client.get("/health").status_code == 503
        r = client.get("/ready")
        assert r.status_code == 503 and r.headers["Retry-After"] == "2"
        r = client.post("/v1/chat", json={"messages": [{"role": "user", "content": "hi"}]}, headers={"x-api-key": "test-key-123"})
        assert r.status_code == 503 and r.headers["Retry-After"] == "2" and r.json()["retryable"] is True
        other = client.post("/api/chats", json={}, headers=h).json()        # reads/creates still work
        code, _ = _send(client, h, other["chat_id"], "new work")
        assert code == 503
        t.join(10)
        done = [e for e in out["events"] if e["type"] == "done"][0]
        assert out["code"] == 200 and done["status"] == "complete"          # the open stream finished
    finally:
        _mcc().draining = False


# ---------------------------------------------------------------------- A3 search outage
class DownSearch(FakeSearch):
    async def index_message(self, message_id, doc):
        raise httpx.ConnectError("opensearch unreachable")


async def test_search_outage_is_retried_later_not_dead_lettered(worker_env):  # noqa: F811
    w, aws, gateway = worker_env
    w.search = DownSearch()
    _send_chat(gateway, "ola")
    while await w.events_once(wait_s=1):
        pass
    attrs = aws["sqs"].get_queue_attributes(QueueUrl=aws["queue_url"], AttributeNames=["All"])["Attributes"]
    assert attrs["ApproximateNumberOfMessagesDelayed"] == "1"           # re-sent with a delay ...
    dlq = aws["sqs"].get_queue_attributes(QueueUrl=aws["dlq_url"], AttributeNames=["All"])["Attributes"]
    assert dlq["ApproximateNumberOfMessages"] == "0"                     # ... and not dead-lettered
    assert w.processed["search_retry"] == 1 and w.processed["failed"] == 0


async def test_search_down_for_hours_finally_goes_to_the_dlq(worker_env):  # noqa: F811
    from worker import SEARCH_RETRY_DELAYS
    w, aws, gateway = worker_env
    w.search = DownSearch()
    h, chat = _send_chat(gateway, "pat")
    while await w.events_once(wait_s=0):         # drain the original event (re-sent with a delay)
        pass
    aws["sqs"].purge_queue(QueueUrl=aws["queue_url"])
    ids = [m["message_id"] for m in aws["store"]._messages_page(chat["chat_id"])[0]]
    aws["sqs"].send_message(QueueUrl=aws["queue_url"], MessageBody=json.dumps({
        "type": "message.completed", "sub": "x", "chat_id": chat["chat_id"], "message_ids": ids,
        "search_attempt": len(SEARCH_RETRY_DELAYS)}))
    w.store.get_chat = _chat_exists
    await w.events_once(wait_s=1)
    assert w.processed["failed"] == 1                                   # left on the queue: SQS redrives it


async def _chat_exists(sub, chat_id):
    return {"chat_id": chat_id, "title": "t", "title_source": "auto"}


# ---------------------------------------------------------------------- A4 outbox + sweeper
async def test_handled_events_clear_their_outbox_items(worker_env):  # noqa: F811
    w, aws, gateway = worker_env
    h, chat = _send_chat(gateway, "quinn")
    assert [i["event_type"] for i in aws["store"]._stale_outbox(-60)] == ["chat.created"]
    assert await w.titles_once(wait_s=1) == 1
    assert aws["store"]._stale_outbox(-60) == []
    with httpx.Client(base_url=gateway.url) as c:
        c.delete("/api/chats/" + chat["chat_id"], headers=h)
    assert [i["event_type"] for i in aws["store"]._stale_outbox(-60)] == ["chat.deleted"]
    while await w.events_once(wait_s=1):
        pass
    assert aws["store"]._stale_outbox(-60) == []


async def test_sweeper_republishes_a_lost_title_event(worker_env):  # noqa: F811
    w, aws, gateway = worker_env
    h, chat = _send_chat(gateway, "rosa")
    aws["sqs"].purge_queue(QueueUrl=aws["title_queue_url"])            # the SQS message was lost
    assert await w.titles_once(wait_s=0) == 0
    assert await w.sweep_once(now=time.time() + 10) == 0               # not stale yet
    assert await w.sweep_once(now=time.time() + 400) == 1               # stale: published again
    fake_llama.FAKE["tokens"] = ["Recovered", " Title"]
    assert await w.titles_once(wait_s=1) == 1
    with httpx.Client(base_url=gateway.url) as c:
        assert c.get("/api/chats/" + chat["chat_id"], headers=h).json()["chat"]["title"] == "Recovered Title"
    assert aws["store"]._stale_outbox(-60) == []


async def test_sweeper_gives_up_after_max_attempts(worker_env):  # noqa: F811
    w, aws, gateway = worker_env
    aws["store"]._put_outbox("chat.deleted", {"sub": "s", "chat_id": "c"}, attempts=w.s.outbox_max_attempts - 1,
                             now=time.time() - 1000)
    assert await w.sweep_once() == 0
    assert aws["store"]._stale_outbox(-60) == []


async def test_lost_project_delete_is_finished_by_the_sweeper(worker_env):  # noqa: F811
    w, aws, gateway = worker_env
    with httpx.Client(base_url=gateway.url, timeout=20) as c:
        h = login(c, "sven")
        p = c.post("/api/projects", json={"name": "P"}, headers=h).json()
        chat = c.post("/api/chats", json={"project_id": p["project_id"]}, headers=h).json()
        c.delete("/api/projects/" + p["project_id"], headers=h)
        aws["sqs"].purge_queue(QueueUrl=aws["queue_url"])                # project.deleted lost
        assert c.get("/api/chats/" + chat["chat_id"], headers=h).status_code == 200   # orphan chat
        assert await w.sweep_once(now=time.time() + 400) == 1
        while await w.events_once(wait_s=1):
            pass
        assert c.get("/api/chats/" + chat["chat_id"], headers=h).status_code == 404
    assert aws["store"]._stale_outbox(-60) == []


# ---------------------------------------------------------------------- A5 newest window only
def _seed(store, chat_id, n, tokens):
    for i in range(n):
        store._put_message(chat_id, "user" if i % 2 == 0 else "assistant", "message {}".format(i), tokens)


def test_store_reads_only_the_window_that_can_fit(aws):
    store = aws["store"]
    _seed(store, "c1", 40, 200)
    msgs, older = store._recent_messages("c1", 1000)
    assert older and 4 <= len(msgs) <= 6 and msgs[-1]["content"] == "message 39"
    assert [m["content"] for m in msgs] == sorted((m["content"] for m in msgs), key=lambda c: int(c.split()[1]))
    everything, older = store._recent_messages("c1", 10 ** 6)
    assert not older and len(everything) == 40


def test_ui_pages_older_messages(aws, client):
    h = login(client, "tara")
    chat = client.post("/api/chats", json={}, headers=h).json()
    _seed(aws["store"], chat["chat_id"], 25, 10)
    first = client.get("/api/chats/" + chat["chat_id"], params={"limit": 10}, headers=h).json()
    assert [m["content"] for m in first["messages"]] == ["message {}".format(i) for i in range(15, 25)]
    assert first["has_more"] is True
    older = client.get("/api/chats/" + chat["chat_id"], headers=h,
                       params={"limit": 10, "before": first["messages"][0]["message_id"]}).json()
    assert [m["content"] for m in older["messages"]] == ["message {}".format(i) for i in range(5, 15)]
    last = client.get("/api/chats/" + chat["chat_id"], headers=h,
                      params={"limit": 10, "before": older["messages"][0]["message_id"]}).json()
    assert len(last["messages"]) == 5 and last["has_more"] is False


def test_long_chat_sends_only_what_fits_and_says_so(aws, client):
    h = login(client, "uma")
    chat = client.post("/api/chats", json={}, headers=h).json()
    _seed(aws["store"], chat["chat_id"], 60, 300)                       # ~18k tokens of history
    code, events = _send(client, h, chat["chat_id"], "and now?")
    assert code == 200
    meta = next(e for e in events if e["type"] == "meta")
    assert meta["older"] is True and meta["prompt_tokens"] <= meta["budget"]
    sent = fake_llama.OBS["requests"][-1]["messages"]
    assert 2 < len(sent) < 20 and sent[-1]["content"] == "and now?"
    ctx = client.get("/api/usage", params={"chat_id": chat["chat_id"]}, headers=h).json()["context"]
    assert ctx["older"] is True
