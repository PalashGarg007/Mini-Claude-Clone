"""Conversation summarizer: what falls out of the context window is folded into a running
summary by the worker (background priority), and the gateway sends it in place of those turns."""
import json

import httpx

import fake_llama
from claude_common.context import SUMMARY_HEADER
from conftest import login
from test_gateway import _send
from test_worker import worker_env  # noqa: F401  (fixture)


def _long_chat(c, h, store, n=40, tokens=300):
    chat = c.post("/api/chats", json={}, headers=h).json()
    for i in range(n):
        store._put_message(chat["chat_id"], "user" if i % 2 == 0 else "assistant", "fact number {}".format(i), tokens)
    return chat


async def test_trimmed_chat_gets_a_summary_the_gateway_then_uses(worker_env):  # noqa: F811
    w, aws, gateway = worker_env
    store = aws["store"]
    with httpx.Client(base_url=gateway.url, timeout=20) as c:
        h = login(c, "longtalk")
        chat = _long_chat(c, h, store)
        code, events = _send(c, h, chat["chat_id"], "and the next one?")
        meta = next(e for e in events if e["type"] == "meta")
        assert code == 200 and meta["older"] is True and meta["summary"] is False     # no summary yet
    # the answer asked for a summary on the model-work queue
    bodies = [json.loads(m["Body"]) for m in aws["sqs"].receive_message(
        QueueUrl=aws["title_queue_url"], MaxNumberOfMessages=10, VisibilityTimeout=0).get("Messages", [])]
    assert any(b["type"] == "chat.summarize" and b["chat_id"] == chat["chat_id"] for b in bodies)

    fake_llama.FAKE["tokens"] = ["The user listed", " facts 0 to 20."]
    sub = next(b["sub"] for b in bodies if b["type"] == "chat.summarize")
    assert await w.handle_summary({"sub": sub, "chat_id": chat["chat_id"]}) == "summarized"
    asked = fake_llama.OBS["requests"][-1]["messages"]
    assert "running summary" in asked[0]["content"] and "Earlier summary:\n(none yet)" in asked[1]["content"]
    assert "fact number 0" in asked[1]["content"]
    summary = store._get_summary(sub, chat["chat_id"])
    assert summary["text"] == "The user listed facts 0 to 20." and summary["tokens"] == 2

    with httpx.Client(base_url=gateway.url, timeout=20) as c:
        code, events = _send(c, h, chat["chat_id"], "what do you remember?")
        meta = next(e for e in events if e["type"] == "meta")
        assert meta["summary"] is True
        system = fake_llama.OBS["requests"][-1]["messages"][0]["content"]
        assert system.endswith(SUMMARY_HEADER + "The user listed facts 0 to 20.")
        page = c.get("/api/chats/" + chat["chat_id"], headers=h).json()
        assert page["summary"]["text"] == "The user listed facts 0 to 20."


async def test_nothing_to_summarize_or_too_little_new(worker_env):  # noqa: F811
    w, aws, gateway = worker_env
    store = aws["store"]
    with httpx.Client(base_url=gateway.url, timeout=20) as c:
        h = login(c, "shorttalk")
        short = _long_chat(c, h, store, n=4, tokens=20)                 # fits: nothing fell out
        long = _long_chat(c, h, store, n=40, tokens=300)
    w.s.summary_input_tokens = 10 ** 6                                 # the whole backlog in one step
    owner = [i for i in store.t.scan()["Items"] if i.get("SK") == "CHAT#" + short["chat_id"]][0]["PK"][5:]
    assert await w.handle_summary({"sub": owner, "chat_id": short["chat_id"]}) == "skipped"
    assert await w.handle_summary({"sub": owner, "chat_id": "gone"}) == "skipped"
    fake_llama.FAKE["tokens"] = ["S1"]
    assert await w.handle_summary({"sub": owner, "chat_id": long["chat_id"]}) == "summarized"
    calls = len(fake_llama.OBS["requests"])
    assert await w.handle_summary({"sub": owner, "chat_id": long["chat_id"]}) == "skipped"   # caught up
    assert len(fake_llama.OBS["requests"]) == calls


async def test_a_long_backlog_is_summarized_in_steps(worker_env, monkeypatch):  # noqa: F811
    w, aws, gateway = worker_env
    store = aws["store"]
    w.s.summary_input_tokens = 1000                                    # ~3 messages of 300 tokens per step
    with httpx.Client(base_url=gateway.url, timeout=20) as c:
        h = login(c, "backlog")
        chat = _long_chat(c, h, store, n=40, tokens=300)
    owner = [i for i in store.t.scan()["Items"] if i.get("SK") == "CHAT#" + chat["chat_id"]][0]["PK"][5:]
    aws["sqs"].purge_queue(QueueUrl=aws["title_queue_url"])
    fake_llama.FAKE["tokens"] = ["step"]
    assert await w.handle_summary({"sub": owner, "chat_id": chat["chat_id"]}) == "summarized"
    first = store._get_summary(owner, chat["chat_id"])["upto"]
    queued = aws["sqs"].receive_message(QueueUrl=aws["title_queue_url"], MaxNumberOfMessages=10).get("Messages", [])
    assert [json.loads(m["Body"])["type"] for m in queued] == ["chat.summarize"]   # the next step is queued
    w.s.summary_min_new = 1
    assert await w.handle_summary({"sub": owner, "chat_id": chat["chat_id"]}) == "summarized"
    assert store._get_summary(owner, chat["chat_id"])["upto"] > first                 # moved forward


def test_summary_only_moves_forward_and_never_resurrects(aws):
    store = aws["store"]
    chat = store._create_chat("u1")
    assert store._set_summary("u1", chat["chat_id"], "new", "MSG-B", 5) is True
    assert store._set_summary("u1", chat["chat_id"], "older", "MSG-A", 5) is False
    assert store._get_summary("u1", chat["chat_id"])["text"] == "new"
    store._delete_chat("u1", chat["chat_id"])
    assert store._set_summary("u1", chat["chat_id"], "late", "MSG-C", 5) is False
