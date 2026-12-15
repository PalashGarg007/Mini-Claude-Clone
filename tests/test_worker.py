"""Worker against moto SQS/DynamoDB and a real gateway (fake llama-server)."""
import json
import time

import httpx
import pytest

import fake_llama
from claude_common.config import Settings
from claude_common.search import SearchClient
from conftest import login, wait_until
from worker import Worker, clean_title


class FakeSearch(SearchClient):
    def __init__(self):
        super().__init__("http://search", None)
        self.docs, self.deleted = {}, []

    async def index_message(self, message_id, doc):
        self.docs[message_id] = doc

    async def delete_chat(self, sub, chat_id):
        self.deleted.append(chat_id)
        self.docs = {k: v for k, v in self.docs.items() if v["chat_id"] != chat_id}


@pytest.fixture
async def worker_env(aws, gateway, monkeypatch):
    monkeypatch.setenv("GATEWAY_URL", gateway.url)
    async with httpx.AsyncClient() as http:
        w = Worker(Settings(), aws["store"], aws["sqs"], aws["queue_url"], aws["title_queue_url"], http, FakeSearch())
        yield w, aws, gateway


def _send_chat(gateway, username="erin", text="How do load balancers work?"):
    with httpx.Client(base_url=gateway.url, timeout=20) as c:
        h = login(c, username)
        chat = c.post("/api/chats", json={}, headers=h).json()
        with c.stream("POST", "/api/chats/{}/messages".format(chat["chat_id"]),
                      json={"content": text, "client_msg_id": "m-" + chat["chat_id"]}, headers=h) as r:
            list(r.iter_lines())
        return h, chat


def test_clean_title():
    assert clean_title('Title: "Load Balancers Explained."', "x") == "Load Balancers Explained"
    assert clean_title("", "how do load balancers distribute traffic across servers") == "how do load balancers distribute traffic"


async def test_title_job_end_to_end(worker_env):
    w, aws, gateway = worker_env
    h, chat = _send_chat(gateway)
    fake_llama.FAKE["tokens"] = ["Load", " Balancer", " Basics"]
    assert await w.titles_once(wait_s=1) == 1
    with httpx.Client(base_url=gateway.url) as c:
        assert c.get("/api/chats/" + chat["chat_id"], headers=h).json()["chat"]["title"] == "Load Balancer Basics"
    # the title went through admission at background priority, not straight to llama
    assert 'mcc_requests_total{outcome="ok",route="internal"}' in httpx.get(gateway.url + "/metrics").text


async def test_title_never_overwrites_a_rename(worker_env):
    w, aws, gateway = worker_env
    h, chat = _send_chat(gateway)
    with httpx.Client(base_url=gateway.url) as c:
        c.patch("/api/chats/" + chat["chat_id"], json={"title": "My own title"}, headers=h)
    await w.titles_once(wait_s=1)
    with httpx.Client(base_url=gateway.url) as c:
        assert c.get("/api/chats/" + chat["chat_id"], headers=h).json()["chat"]["title"] == "My own title"


async def test_no_capacity_means_no_receive_and_no_dlq(worker_env):
    """Review risk: a busy hour must not burn receive counts and push good jobs to the DLQ."""
    w, aws, gateway = worker_env
    _send_chat(gateway)

    async def busy():
        return False
    w.has_capacity = busy
    for _ in range(10):
        assert await w.titles_once(wait_s=0) == 0
    attrs = aws["sqs"].get_queue_attributes(QueueUrl=aws["title_queue_url"], AttributeNames=["All"])["Attributes"]
    assert attrs["ApproximateNumberOfMessages"] == "1"
    dlq = aws["sqs"].get_queue_attributes(QueueUrl=aws["title_dlq_url"], AttributeNames=["All"])["Attributes"]
    assert dlq["ApproximateNumberOfMessages"] == "0"


async def test_index_then_delete_removes_messages_and_docs(worker_env):
    w, aws, gateway = worker_env
    h, chat = _send_chat(gateway)
    await w.events_once(wait_s=1)
    assert {d["role"] for d in w.search.docs.values()} == {"user", "assistant"}
    assert all(d["sub"] for d in w.search.docs.values())
    with httpx.Client(base_url=gateway.url) as c:
        assert c.delete("/api/chats/" + chat["chat_id"], headers=h).status_code == 204
    await w.events_once(wait_s=1)
    assert w.search.docs == {} and aws["store"]._list_messages(chat["chat_id"]) == []


async def test_late_index_job_for_deleted_chat_indexes_nothing(worker_env):
    """W5 ordering: the delete is processed before the index job."""
    w, aws, gateway = worker_env
    h, chat = _send_chat(gateway)
    with httpx.Client(base_url=gateway.url) as c:
        c.delete("/api/chats/" + chat["chat_id"], headers=h)
    while await w.events_once(wait_s=1):
        pass
    assert w.search.docs == {}


async def test_failing_handler_ends_in_dlq(worker_env, monkeypatch):
    w, aws, gateway = worker_env
    aws["sqs"].send_message(QueueUrl=aws["queue_url"], MessageBody=json.dumps(
        {"type": "message.completed", "sub": "u", "chat_id": "c", "message_ids": ["x"]}))

    async def boom(ev):
        raise RuntimeError("index down")
    w.handle_event = boom
    for _ in range(4):                       # maxReceiveCount 3, visibility 2 s in tests
        await w.events_once(wait_s=0)
        time.sleep(2.1)
    await w.events_once(wait_s=0)
    dlq = aws["sqs"].get_queue_attributes(QueueUrl=aws["dlq_url"], AttributeNames=["All"])["Attributes"]
    assert dlq["ApproximateNumberOfMessages"] == "1"


async def test_reindex_backfills_chats_written_while_search_was_off(worker_env):
    """Messages sent while SEARCH_URL was empty are not indexed; reindex.py puts them in,
    for every user, and a second run overwrites instead of duplicating (_id = message ULID)."""
    from reindex import reindex
    w, aws, gateway = worker_env
    _, chat_a = _send_chat(gateway, "rita", "How does consistent hashing work?")
    _, chat_b = _send_chat(gateway, "sam", "What is a write-ahead log?")
    search = FakeSearch()
    search.ensure_index = _noop
    assert await reindex(aws["store"], search) == {"chats": 2, "messages": 4}
    assert await reindex(aws["store"], search) == {"chats": 2, "messages": 4}
    assert len(search.docs) == 4
    by_chat = {d["chat_id"]: d["sub"] for d in search.docs.values()}
    assert set(by_chat) == {chat_a["chat_id"], chat_b["chat_id"]} and by_chat[chat_a["chat_id"]] != by_chat[chat_b["chat_id"]]
    assert {d["text"] for d in search.docs.values() if d["role"] == "user"} == {
        "How does consistent hashing work?", "What is a write-ahead log?"}


async def _noop():
    return None
