"""Export: one chat as Markdown or JSON, the whole account as streamed JSON; only your own data."""
import json

from conftest import login
from test_gateway import _send


def test_chat_export_markdown_and_json(client):
    h = login(client, "exp")
    chat = client.post("/api/chats", json={}, headers=h).json()
    client.patch("/api/chats/" + chat["chat_id"], json={"title": "Load balancers 101"}, headers=h)
    _send(client, h, chat["chat_id"], "What is a load balancer?")
    md = client.get("/api/chats/{}/export".format(chat["chat_id"]), headers=h)
    assert md.status_code == 200 and md.headers["content-type"].startswith("text/markdown")
    assert 'filename="load-balancers-101.md"' in md.headers["content-disposition"]
    assert md.text.startswith("# Load balancers 101") and "**You**" in md.text and "What is a load balancer?" in md.text
    assert "**Assistant**" in md.text and "Hello there!" in md.text
    js = client.get("/api/chats/{}/export".format(chat["chat_id"]), params={"format": "json"}, headers=h).json()
    assert js["format_version"] == 1 and js["chat"]["title"] == "Load balancers 101"
    assert [m["role"] for m in js["messages"]] == ["user", "assistant"]
    assert client.get("/api/chats/{}/export".format(chat["chat_id"]), params={"format": "pdf"}, headers=h).status_code == 422


def test_export_is_owner_only(client):
    owner, other = login(client, "owner-x"), login(client, "other-x")
    chat = client.post("/api/chats", json={}, headers=owner).json()
    assert client.get("/api/chats/{}/export".format(chat["chat_id"]), headers=other).status_code == 404
    assert client.get("/api/export").status_code == 401
    theirs = client.get("/api/export", headers=other).json()
    assert theirs["chats"] == [] and theirs["projects"] == []


def test_account_export_has_every_chat_and_project_file(client):
    h = login(client, "whole")
    p = client.post("/api/projects", json={"name": "Notes", "instructions": "Be brief."}, headers=h).json()
    client.post("/api/projects/{}/files".format(p["project_id"]), headers=h,
                json={"name": "a.md", "content": "first paragraph\n\nsecond paragraph"})
    ids = []
    for text in ("one", "two", "three"):
        c = client.post("/api/chats", json={}, headers=h).json()
        _send(client, h, c["chat_id"], text)
        ids.append(c["chat_id"])
    r = client.get("/api/export", headers=h)
    assert r.status_code == 200 and "attachment" in r.headers["content-disposition"]
    data = json.loads(r.text)                                    # the streamed pieces form valid JSON
    assert sorted(c["chat"]["chat_id"] for c in data["chats"]) == sorted(ids)
    assert all(len(c["messages"]) == 2 for c in data["chats"])
    proj = data["projects"][0]
    assert proj["instructions"] == "Be brief." and proj["files"][0]["name"] == "a.md"
    assert "first paragraph" in proj["files"][0]["text"] and "second paragraph" in proj["files"][0]["text"]
    assert "knowledge_version" not in proj
