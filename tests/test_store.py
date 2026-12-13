"""DynamoDB single table under moto: keys, ordering, conditional writes, idempotency, buckets, leases."""
import time

from claude_common import store as store_mod


def test_chat_crud_and_sidebar_order(aws):
    s = aws["store"]
    a = s._create_chat("u1", "first")
    time.sleep(0.01)
    b = s._create_chat("u1", "second")
    s._create_chat("u2", "other user")
    chats, _ = s._list_chats("u1")
    assert [c["chat_id"] for c in chats] == [b["chat_id"], a["chat_id"]]       # newest first
    time.sleep(0.01)
    s._touch_chat("u1", a["chat_id"], 42)
    chats, _ = s._list_chats("u1")
    assert chats[0]["chat_id"] == a["chat_id"]                                # activity moves it up
    assert s._get_chat("u2", a["chat_id"]) is None                            # ownership: other user can't see it
    assert s._rename_chat("u1", a["chat_id"], "renamed")
    assert s._get_chat("u1", a["chat_id"])["title_source"] == "user"
    assert s._delete_chat("u1", b["chat_id"]) and not s._delete_chat("u1", b["chat_id"])


def test_messages_sorted_and_retries_do_not_duplicate(aws):
    s = aws["store"]
    c = s._create_chat("u1")
    m1 = s._put_message(c["chat_id"], "user", "hi", 1)
    m2 = s._put_message(c["chat_id"], "assistant", "hello", 2, extra={"ttft_ms": 12.5})
    s._put_message(c["chat_id"], "assistant", "hello again", 2, message_id=m2["message_id"], extra={"ttft_ms": 12.5})   # retry, same id
    msgs = s._list_messages(c["chat_id"])
    assert [m["message_id"] for m in msgs] == [m1["message_id"], m2["message_id"]]
    assert msgs[1]["content"] == "hello again" and msgs[1]["ttft_ms"] == 12.5


def test_auto_title_never_overwrites_rename_or_resurrects_deleted_chat(aws):
    s = aws["store"]
    c = s._create_chat("u1")
    assert s._set_auto_title("u1", c["chat_id"], "Auto title")
    s._rename_chat("u1", c["chat_id"], "Mine")
    assert not s._set_auto_title("u1", c["chat_id"], "Late auto title")
    assert s._get_chat("u1", c["chat_id"])["title"] == "Mine"
    d = s._create_chat("u1")
    s._delete_chat("u1", d["chat_id"])
    assert not s._set_auto_title("u1", d["chat_id"], "ghost")              # W5 ordering: no resurrection
    assert s._get_chat("u1", d["chat_id"]) is None


def test_delete_chat_items_removes_the_partition(aws):
    s = aws["store"]
    c = s._create_chat("u1")
    for i in range(30):
        s._put_message(c["chat_id"], "user", str(i), 1)
    s._begin_idempotent(c["chat_id"], "client-msg-1")
    assert s._delete_chat_items(c["chat_id"]) == 31
    assert s._list_messages(c["chat_id"]) == []


def test_idempotency_new_inflight_done_and_stale_takeover(aws, monkeypatch):
    s = aws["store"]
    cid = s._create_chat("u1")["chat_id"]
    assert s._begin_idempotent(cid, "abc12345")[0] == "new"
    assert s._begin_idempotent(cid, "abc12345")[0] == "in_flight"
    monkeypatch.setattr(store_mod, "INFLIGHT_S", -1)                        # gateway crashed long ago
    assert s._begin_idempotent(cid, "zzz12345")[0] == "new"
    assert s._begin_idempotent(cid, "zzz12345")[0] == "new"                 # stale in_flight: retry takes over
    s._finish_idempotent(cid, "abc12345", {"message_id": "m1", "content": "answer", "ttft_ms": 1.5})
    state, rec = s._begin_idempotent(cid, "abc12345")
    assert state == "done" and rec["result"]["content"] == "answer"


def test_token_bucket_takes_refunds_and_reports_retry_after(aws):
    s = aws["store"]
    now = 1000.0
    assert s._take_tokens("u1", "otpm", 600, rate_per_s=10, burst=1000, now=now) == (True, 0.0)
    ok, retry = s._take_tokens("u1", "otpm", 600, rate_per_s=10, burst=1000, now=now)
    assert not ok and 19 <= retry <= 21                                     # need 200 more at 10/s
    assert s._take_tokens("u1", "otpm", -500, rate_per_s=10, burst=1000, now=now)[0]   # refund unused output
    assert s._take_tokens("u1", "otpm", 600, rate_per_s=10, burst=1000, now=now)[0]


def test_lease_caps_concurrency_and_expires(aws):
    s = aws["store"]
    assert s._acquire_lease("u1", "h1", ttl_s=60)
    assert not s._acquire_lease("u1", "h2", ttl_s=60)
    assert s._renew_lease("u1", "h1", ttl_s=60)
    s._release_lease("u1", "h1")
    assert s._acquire_lease("u1", "h2", ttl_s=-1)                          # holder "crashes": lease already expired
    assert s._acquire_lease("u1", "h3", ttl_s=60)                          # so the next request is not locked out


async def test_async_facade_runs_in_threads(aws):
    s = aws["store"]
    chat = await s.create_chat("u9", "async")
    assert (await s.get_chat("u9", chat["chat_id"]))["title"] == "async"
