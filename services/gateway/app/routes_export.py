"""Export: users can take their data with them (Bearer JWT; only the caller's own data).

  GET /api/chats/{id}/export?format=md|json   one chat, every message, as a download
  GET /api/export                             the whole account as one JSON file: projects
                                              (instructions + file text) and every chat

The account export is STREAMED, one chat at a time (paged reads), so a large account never
has to fit in the gateway's memory. GETs are allowed in read-only maintenance.
"""
import json
import re
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.responses import StreamingResponse

from claude_common.ids import now_iso

from .state import current_user, get_state

router = APIRouter(prefix="/api")
FORMAT_VERSION = 1
MAX_CHATS = 5000


def _filename(title: str, ext: str) -> str:
    slug = re.sub(r"[^A-Za-z0-9]+", "-", title or "chat").strip("-").lower()[:60] or "chat"
    return "{}.{}".format(slug, ext)


def chat_markdown(chat: dict, messages: list) -> str:
    out = ["# {}".format(chat.get("title") or "Chat"), "",
           "_Exported from Mini Claude on {} · created {} · {} messages_".format(
               now_iso()[:10], (chat.get("created") or "")[:16].replace("T", " "), len(messages)), ""]
    for m in messages:
        who = "**You**" if m["role"] == "user" else "**Assistant**"
        tag = "" if m.get("status", "complete") == "complete" else " _({})_".format(m["status"])
        out += ["{}{} · {}".format(who, tag, (m.get("created") or "")[:16].replace("T", " ")), "", m.get("content", ""), ""]
        if m.get("sources"):
            out += ["_Sources: {}_".format(", ".join("{} (part {})".format(s["name"], s["part"]) for s in m["sources"])), ""]
    return "\n".join(out).rstrip() + "\n"


async def _own_chat(st, sub: str, chat_id: str) -> dict:
    chat = await st.store.get_chat(sub, chat_id)
    if not chat:
        raise HTTPException(status_code=404, detail="chat not found")
    return chat


@router.get("/chats/{chat_id}/export")
async def export_chat(chat_id: str, request: Request, format: str = "md", user=Depends(current_user)):
    st = get_state(request)
    if format not in ("md", "json"):
        raise HTTPException(status_code=422, detail="format must be md or json")
    chat = await _own_chat(st, user["sub"], chat_id)
    messages = await st.store.list_messages(chat_id)
    if format == "md":
        body, media = chat_markdown(chat, messages), "text/markdown; charset=utf-8"
    else:
        body = json.dumps({"format_version": FORMAT_VERSION, "exported_at": now_iso(), "chat": chat,
                           "messages": messages}, indent=2, ensure_ascii=False)
        media = "application/json"
    return Response(body, media_type=media, headers={
        "Content-Disposition": 'attachment; filename="{}"'.format(_filename(chat["title"], format)),
        "Cache-Control": "no-store"})


@router.get("/export")
async def export_account(request: Request, user=Depends(current_user)):
    st = get_state(request)
    sub = user["sub"]

    async def body():
        yield '{{"format_version": {}, "exported_at": {}, "user": {},\n "projects": ['.format(
            FORMAT_VERSION, json.dumps(now_iso()), json.dumps({"sub": sub, "username": user.get("username")}))
        for i, p in enumerate(await st.store.list_projects(sub)):
            files, chunks = await st.store.load_knowledge(p["project_id"])
            texts = {}
            for c in sorted(chunks, key=lambda c: (c["file_id"], c["index"])):
                texts.setdefault(c["file_id"], []).append(c["text"])
            p = dict(p, files=[{"name": f["name"], "bytes": f["bytes"], "text": "\n\n".join(texts.get(fid, []))}
                               for fid, f in files.items() if f.get("status") == "ready"])
            p.pop("knowledge_version", None)
            yield ("," if i else "") + "\n  " + json.dumps(p, ensure_ascii=False)
        yield '],\n "chats": ['
        cursor: Optional[dict] = None
        n = 0
        while n < MAX_CHATS:
            chats, cursor = await st.store.list_chats(sub, 100, cursor)
            for chat in chats:
                messages = await st.store.list_messages(chat["chat_id"])
                yield ("," if n else "") + "\n  " + json.dumps({"chat": chat, "messages": messages}, ensure_ascii=False)
                n += 1
            if not cursor:
                break
        yield "\n ]}\n"

    return StreamingResponse(body(), media_type="application/json", headers={
        "Content-Disposition": 'attachment; filename="mini-claude-export-{}.json"'.format(now_iso()[:10]),
        "Cache-Control": "no-store"})
