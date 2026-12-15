"""Projects: folders of chats with shared instructions (GET/POST/PATCH/DELETE /api/projects).

What must hold:
  * a project and its chats belong to one user (404 for anyone else, never 403: no probing);
  * the instructions reach the model as part of the system prompt, and are counted in the
    context budget and the usage meter;
  * instructions over PROJECT_INSTRUCTIONS_MAX_TOKENS are refused (413), not silently cut;
  * deleting a project deletes its chats (worker, async), and only its chats.
"""
import boto3
import httpx
import pytest

import fake_llama
from claude_common.store import ensure_indexes
from conftest import TABLE, login
from test_gateway import _send
from test_worker import worker_env  # noqa: F401  (fixture)


def _project(c, h, name="SQL tutor", instructions=""):
    r = c.post("/api/projects", json={"name": name, "instructions": instructions}, headers=h)
    assert r.status_code == 201, r.text
    return r.json()


def test_projects_need_a_login(client):
    assert client.get("/api/projects").status_code == 401


def test_create_list_rename_and_ownership(client):
    alice, bob = login(client, "alice"), login(client, "bob")
    p = _project(client, alice, instructions="Answer with SQL examples.")
    assert p["instructions_tokens"] > 0 and p["name"] == "SQL tutor"
    assert [x["project_id"] for x in client.get("/api/projects", headers=alice).json()["projects"]] == [p["project_id"]]
    assert client.get("/api/projects", headers=bob).json()["projects"] == []
    for method in ("get", "patch", "delete"):
        kw = {"json": {"name": "mine now"}} if method == "patch" else {}
        assert getattr(client, method)("/api/projects/" + p["project_id"], headers=bob, **kw).status_code == 404
    r = client.patch("/api/projects/" + p["project_id"], json={"name": "Databases"}, headers=alice)
    assert r.status_code == 200 and r.json()["name"] == "Databases"
    assert r.json()["instructions"] == "Answer with SQL examples."        # untouched by a rename
    assert client.patch("/api/projects/" + p["project_id"], json={}, headers=alice).status_code == 422


def test_instructions_reach_the_model_and_the_context_budget(client):
    h = login(client, "carol")
    p = _project(client, h, instructions="Always answer in French.")
    chat = client.post("/api/chats", json={"project_id": p["project_id"]}, headers=h).json()
    assert chat["project_id"] == p["project_id"]
    code, events = _send(client, h, chat["chat_id"], "hello")
    assert code == 200
    system = fake_llama.OBS["requests"][-1]["messages"][0]
    assert system["role"] == "system" and system["content"].endswith("Always answer in French.")
    assert system["content"].startswith("You are")                       # the base prompt is still first
    meta = next(e for e in events if e["type"] == "meta")

    plain = client.post("/api/chats", json={}, headers=h).json()
    _, plain_events = _send(client, h, plain["chat_id"], "hello")
    plain_meta = next(e for e in plain_events if e["type"] == "meta")
    assert meta["prompt_tokens"] - plain_meta["prompt_tokens"] == p["instructions_tokens"]

    ctx = client.get("/api/usage", params={"chat_id": chat["chat_id"]}, headers=h).json()["context"]
    assert ctx["instructions"] == p["instructions_tokens"]
    plain_ctx = client.get("/api/usage", params={"chat_id": plain["chat_id"]}, headers=h).json()["context"]
    assert ctx["used"] - plain_ctx["used"] == p["instructions_tokens"]

    # edited instructions apply to the next message of the same chat
    client.patch("/api/projects/" + p["project_id"], json={"instructions": "Answer in one sentence."}, headers=h)
    _send(client, h, chat["chat_id"], "again")
    assert fake_llama.OBS["requests"][-1]["messages"][0]["content"].endswith("Answer in one sentence.")


def test_instructions_over_the_cap_are_413(gateway_factory):
    gw = gateway_factory(PROJECT_INSTRUCTIONS_MAX_TOKENS=50)
    with httpx.Client(base_url=gw.url, timeout=20) as c:
        h = login(c, "dave")
        r = c.post("/api/projects", json={"name": "big", "instructions": "x" * 600}, headers=h)   # ~200 fake tokens
        assert r.status_code == 413 and r.json()["detail"]["budget"] == 50
        p = _project(c, h, instructions="short")
        r = c.patch("/api/projects/" + p["project_id"], json={"instructions": "y" * 600}, headers=h)
        assert r.status_code == 413
        assert c.get("/api/projects/" + p["project_id"], headers=h).json()["project"]["instructions"] == "short"


def test_project_limit(gateway_factory):
    gw = gateway_factory(MAX_PROJECTS=2)
    with httpx.Client(base_url=gw.url, timeout=20) as c:
        h = login(c, "erin")
        _project(c, h, "one"), _project(c, h, "two")
        assert c.post("/api/projects", json={"name": "three"}, headers=h).status_code == 409


def test_move_chats_in_and_out(client):
    h, other = login(client, "frank"), login(client, "grace")
    p = _project(client, h)
    theirs = _project(client, other, "not yours")
    a = client.post("/api/chats", json={"project_id": p["project_id"]}, headers=h).json()
    b = client.post("/api/chats", json={}, headers=h).json()
    assert client.post("/api/chats", json={"project_id": theirs["project_id"]}, headers=h).status_code == 404

    r = client.patch("/api/chats/" + b["chat_id"], json={"project_id": p["project_id"]}, headers=h)
    assert r.status_code == 200 and r.json()["project_id"] == p["project_id"]
    listed = client.get("/api/projects/" + p["project_id"], headers=h).json()["chats"]
    assert {c["chat_id"] for c in listed} == {a["chat_id"], b["chat_id"]}

    r = client.patch("/api/chats/" + a["chat_id"], json={"project_id": None}, headers=h)
    assert r.status_code == 200 and r.json()["project_id"] is None
    assert [c["chat_id"] for c in client.get("/api/projects/" + p["project_id"], headers=h).json()["chats"]] == [b["chat_id"]]
    assert client.patch("/api/chats/" + a["chat_id"], json={"project_id": theirs["project_id"]}, headers=h).status_code == 404
    # rename still works with the same endpoint, and does not move the chat
    r = client.patch("/api/chats/" + b["chat_id"], json={"title": "Joins"}, headers=h)
    assert r.json()["title"] == "Joins" and r.json()["project_id"] == p["project_id"]
    # every chat still shows in the main sidebar
    assert {a["chat_id"], b["chat_id"]} <= {c["chat_id"] for c in client.get("/api/chats", headers=h).json()["chats"]}


def test_project_chats_are_newest_first(client):
    h = login(client, "heidi")
    p = _project(client, h)
    old = client.post("/api/chats", json={"project_id": p["project_id"]}, headers=h).json()
    new = client.post("/api/chats", json={"project_id": p["project_id"]}, headers=h).json()
    _send(client, h, old["chat_id"], "bump")        # a new message moves the chat to the top
    ids = [c["chat_id"] for c in client.get("/api/projects/" + p["project_id"], headers=h).json()["chats"]]
    assert ids == [old["chat_id"], new["chat_id"]]


async def test_deleting_a_project_deletes_its_chats_only(worker_env):  # noqa: F811
    w, aws, gateway = worker_env
    with httpx.Client(base_url=gateway.url, timeout=20) as c:
        h = login(c, "ivan")
        p = _project(c, h)
        inside = c.post("/api/chats", json={"project_id": p["project_id"]}, headers=h).json()
        outside = c.post("/api/chats", json={}, headers=h).json()
        _send(c, h, inside["chat_id"], "in the project")
        _send(c, h, outside["chat_id"], "not in it")
        assert c.delete("/api/projects/" + p["project_id"], headers=h).status_code == 204
        assert c.get("/api/projects/" + p["project_id"], headers=h).status_code == 404
        assert c.delete("/api/projects/" + p["project_id"], headers=h).status_code == 404
    while await w.events_once(wait_s=1):
        pass
    with httpx.Client(base_url=gateway.url, timeout=20) as c:
        assert c.get("/api/chats/" + inside["chat_id"], headers=h).status_code == 404
        assert c.get("/api/chats/" + outside["chat_id"], headers=h).status_code == 200
    assert aws["store"]._list_messages(inside["chat_id"]) == []
    assert len(aws["store"]._list_messages(outside["chat_id"])) == 2
    assert inside["chat_id"] in w.search.deleted and outside["chat_id"] not in w.search.deleted


def test_old_tables_get_the_new_index(aws):
    """DynamoDB Local keeps the table while only the gateway is rebuilt: setup adds GSI2."""
    ddb = boto3.client("dynamodb", region_name="us-east-1")
    ddb.create_table(
        TableName="old-table", BillingMode="PAY_PER_REQUEST",
        AttributeDefinitions=[{"AttributeName": n, "AttributeType": "S"} for n in ("PK", "SK", "GSI1PK", "GSI1SK")],
        KeySchema=[{"AttributeName": "PK", "KeyType": "HASH"}, {"AttributeName": "SK", "KeyType": "RANGE"}],
        GlobalSecondaryIndexes=[{"IndexName": "GSI1", "Projection": {"ProjectionType": "ALL"}, "KeySchema": [
            {"AttributeName": "GSI1PK", "KeyType": "HASH"}, {"AttributeName": "GSI1SK", "KeyType": "RANGE"}]}])
    assert ensure_indexes(ddb, "old-table") == ["GSI2"]
    assert ensure_indexes(ddb, "old-table") == []
    assert ensure_indexes(ddb, TABLE) == []


def test_instruction_cap_that_leaves_no_room_stops_startup(monkeypatch):
    from app.state import check_limits
    from claude_common.config import Settings
    monkeypatch.setenv("PROJECT_INSTRUCTIONS_MAX_TOKENS", "3500")
    with pytest.raises(RuntimeError, match="PROJECT_INSTRUCTIONS_MAX_TOKENS"):
        check_limits(Settings())
