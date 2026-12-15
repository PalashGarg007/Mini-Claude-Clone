"""Project knowledge (phase 2): uploaded text files, BM25 retrieval, excerpts in the prompt.

What must hold:
  * chunking keeps every character and respects the size;
  * the ranking finds the passage that shares the question's words, and nothing for a
    question that shares none;
  * only the owner can add, list or delete files; caps are enforced (413 / 409 / 415);
  * excerpts reach the model in front of THIS question only: the saved user message and
    later turns carry the user's own text;
  * the answer records its sources; deleting a file stops it being used at once
    (the cached index is keyed by knowledge_version);
  * deleting the project deletes the files (worker).
"""
import httpx
import pytest

import fake_llama
from claude_common.knowledge import (Bm25Index, Chunk, IndexCache, KNOWLEDGE_HEADER, chunk_text, select, terms)
from conftest import login
from test_gateway import _send
from test_worker import worker_env  # noqa: F401  (fixture)

FILLER = "\n\n".join("Paragraph {} talks about weather, gardens and the history of tea in general terms.".format(i)
                     for i in range(40))
RECIPE = "The Zorblax stew needs one secret ingredient: cardamom, added at the very end."


# ---------------------------------------------------------------------- units
def test_chunking_keeps_all_text_and_respects_size():
    text = FILLER + "\n\n" + RECIPE + "\n\n" + ("word " * 700)
    chunks = chunk_text(text, size=500)
    assert all(len(c) <= 500 * 1.25 for c in chunks) and len(chunks) > 5
    squash = lambda s: "".join(s.split())  # noqa: E731
    assert squash("".join(chunks)) == squash(text)
    assert chunk_text("short note") == ["short note"]


def test_bm25_finds_the_matching_passage_and_nothing_for_unrelated_words():
    chunks = [Chunk("f", "notes.md", i, t, 50) for i, t in enumerate(chunk_text(FILLER + "\n\n" + RECIPE, 300))]
    index = Bm25Index(chunks)
    hits = index.search("What is the secret ingredient in Zorblax stew?", 3)
    assert "cardamom" in hits[0].chunk.text
    assert index.search("quantum chromodynamics", 3) == []
    assert index.search("what is the", 3) == []                  # stopwords only
    assert terms("What are the Tables and the users, class?") == ["table", "user", "class"]


def test_file_name_counts_and_select_respects_the_token_budget():
    index = Bm25Index([Chunk("a", "schema.sql", 0, "create table users", 300),
                       Chunk("b", "notes.md", 0, "nothing relevant here", 10)])
    assert index.search("schema", 2)[0].chunk.file_id == "a"
    hits = index.search("schema users", 2)
    assert select(hits, 200) == [] and len(select(hits, 400)) == 1


def test_index_cache_is_keyed_by_version_and_bounded():
    cache = IndexCache(size=2)
    idx = Bm25Index([])
    cache.put("p1", "v1", idx)
    assert cache.get("p1", "v1") is idx and cache.get("p1", "v2") is None
    cache.put("p2", "v1", idx), cache.put("p3", "v1", idx)
    assert cache.get("p1", "v1") is None                          # least recently used dropped


# ---------------------------------------------------------------------- API
def _project(c, h, name="Cooking"):
    return c.post("/api/projects", json={"name": name}, headers=h).json()


def _upload(c, h, pid, name="recipes.md", content=FILLER + "\n\n" + RECIPE):
    return c.post("/api/projects/{}/files".format(pid), json={"name": name, "content": content}, headers=h)


def test_upload_list_delete_and_ownership(client):
    h, other = login(client, "kim"), login(client, "lee")
    p = _project(client, h)
    r = _upload(client, h, p["project_id"], name="../../etc/recipes.md")
    assert r.status_code == 201, r.text
    f = r.json()
    assert f["status"] == "ready" and f["chunks"] > 1 and f["tokens"] > 0 and f["name"] == "recipes.md"
    listed = client.get("/api/projects/{}/files".format(p["project_id"]), headers=h).json()
    assert [x["file_id"] for x in listed["files"]] == [f["file_id"]] and listed["used_bytes"] == f["bytes"]
    assert client.get("/api/projects/" + p["project_id"], headers=h).json()["files"][0]["file_id"] == f["file_id"]

    assert _upload(client, other, p["project_id"]).status_code == 404
    assert client.get("/api/projects/{}/files".format(p["project_id"]), headers=other).status_code == 404
    url = "/api/projects/{}/files/{}".format(p["project_id"], f["file_id"])
    assert client.delete(url, headers=other).status_code == 404
    assert client.delete(url, headers=h).status_code == 204
    assert client.delete(url, headers=h).status_code == 404
    proj = client.get("/api/projects/" + p["project_id"], headers=h).json()
    assert proj["files"] == [] and proj["project"]["knowledge_bytes"] == 0 and proj["project"]["knowledge_files"] == 0


def test_caps_and_bad_files(gateway_factory):
    gw = gateway_factory(KNOWLEDGE_MAX_FILE_KB=2, KNOWLEDGE_MAX_PROJECT_KB=3, KNOWLEDGE_MAX_FILES=2)
    with httpx.Client(base_url=gw.url, timeout=20) as c:
        h = login(c, "mia")
        pid = _project(c, h)["project_id"]
        assert _upload(c, h, pid, content="x" * 3000).status_code == 413            # one file over 2 KB
        assert _upload(c, h, pid, content="bin\x00ary").status_code == 415
        assert _upload(c, h, pid, content="   ").status_code == 422
        assert _upload(c, h, pid, "a.txt", "a" * 1800).status_code == 201
        assert _upload(c, h, pid, "b.txt", "b" * 1800).status_code == 413           # project total over 3 KB
        assert _upload(c, h, pid, "c.txt", "c" * 100).status_code == 201
        assert _upload(c, h, pid, "d.txt", "d" * 10).status_code == 409             # third file
        files = c.get("/api/projects/{}/files".format(pid), headers=h).json()
        assert sorted(f["name"] for f in files["files"]) == ["a.txt", "c.txt"] and files["used_bytes"] == 1900


def test_excerpts_reach_the_model_for_this_question_only(client):
    h = login(client, "noor")
    p = _project(client, h)
    f = _upload(client, h, p["project_id"]).json()
    chat = client.post("/api/chats", json={"project_id": p["project_id"]}, headers=h).json()

    code, events = _send(client, h, chat["chat_id"], "What is the secret ingredient in the Zorblax stew?")
    assert code == 200
    sent = fake_llama.OBS["requests"][-1]["messages"]
    asked = sent[-1]["content"]
    assert asked.startswith(KNOWLEDGE_HEADER) and "cardamom" in asked
    assert asked.endswith("What is the secret ingredient in the Zorblax stew?")
    assert "cardamom" not in sent[0]["content"]                     # never in the system prompt
    meta = next(e for e in events if e["type"] == "meta")
    assert meta["sources"] and meta["sources"][0]["name"] == "recipes.md"

    msgs = client.get("/api/chats/" + chat["chat_id"], headers=h).json()["messages"]
    assert msgs[0]["content"] == "What is the secret ingredient in the Zorblax stew?"   # saved as typed
    assert msgs[1]["sources"][0]["file_id"] == f["file_id"]

    _send(client, h, chat["chat_id"], "Thanks! Any quantum chromodynamics tips?")       # no matching words
    sent = fake_llama.OBS["requests"][-1]["messages"]
    assert not any(KNOWLEDGE_HEADER in m["content"] for m in sent)  # old excerpts are not replayed
    assert "sources" not in client.get("/api/chats/" + chat["chat_id"], headers=h).json()["messages"][-1]


def test_deleting_a_file_stops_it_being_used_and_other_chats_never_see_it(client):
    h = login(client, "omar")
    p = _project(client, h)
    f = _upload(client, h, p["project_id"]).json()
    inside = client.post("/api/chats", json={"project_id": p["project_id"]}, headers=h).json()
    outside = client.post("/api/chats", json={}, headers=h).json()
    _send(client, h, outside["chat_id"], "Zorblax stew ingredient?")
    assert "cardamom" not in fake_llama.OBS["requests"][-1]["messages"][-1]["content"]
    _send(client, h, inside["chat_id"], "Zorblax stew ingredient?")
    assert "cardamom" in fake_llama.OBS["requests"][-1]["messages"][-1]["content"]      # index now cached
    client.delete("/api/projects/{}/files/{}".format(p["project_id"], f["file_id"]), headers=h)
    _send(client, h, inside["chat_id"], "Zorblax stew ingredient again?")
    assert "cardamom" not in fake_llama.OBS["requests"][-1]["messages"][-1]["content"]


def test_usage_shows_room_for_excerpts(client):
    h = login(client, "pia")
    p = _project(client, h)
    chat = client.post("/api/chats", json={"project_id": p["project_id"]}, headers=h).json()
    ctx = lambda: client.get("/api/usage", params={"chat_id": chat["chat_id"]}, headers=h).json()["context"]  # noqa: E731
    assert ctx()["knowledge_max"] == 0
    _upload(client, h, p["project_id"])
    assert ctx()["knowledge_max"] == 800


async def test_deleting_the_project_deletes_its_files(worker_env):  # noqa: F811
    w, aws, gateway = worker_env
    with httpx.Client(base_url=gateway.url, timeout=20) as c:
        h = login(c, "quinn")
        p = _project(c, h)
        _upload(c, h, p["project_id"])
        assert c.delete("/api/projects/" + p["project_id"], headers=h).status_code == 204
    while await w.events_once(wait_s=1):
        pass
    assert aws["store"]._load_knowledge(p["project_id"]) == ({}, [])


def test_knowledge_settings_that_leave_no_room_stop_startup(monkeypatch):
    from app.state import check_limits
    from claude_common.config import Settings
    monkeypatch.setenv("KNOWLEDGE_MAX_TOKENS", "3000")
    with pytest.raises(RuntimeError, match="KNOWLEDGE_MAX_TOKENS"):
        check_limits(Settings())
    monkeypatch.setenv("KNOWLEDGE_MAX_TOKENS", "800")
    monkeypatch.setenv("KNOWLEDGE_MAX_FILE_KB", "4096")
    with pytest.raises(RuntimeError, match="KNOWLEDGE_MAX_FILE_KB"):
        check_limits(Settings())
