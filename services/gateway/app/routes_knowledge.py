"""Project knowledge: text files a project's chats can draw on (Bearer JWT; user = `sub`).

  GET    /api/projects/{id}/files               the project's files
  POST   /api/projects/{id}/files               upload {name, content} (UTF-8 text, sent as JSON)
  DELETE /api/projects/{id}/files/{file_id}     delete a file and its chunks

Upload: quota first (atomic, on the project item), then the file item as `processing`, the
chunks (exact token counts from /tokenize), the file as `ready`, and a new knowledge_version.
Only `ready` files are searched, so a half-written or half-deleted file is never used, and
the new version makes the gateway rebuild its cached index on the next message.

Per message (send_message -> retrieve): BM25 over the project's chunks, the best few that
fit KNOWLEDGE_MAX_TOKENS go in front of the question, and their sources go to the UI (SSE
`meta`) and onto the saved answer.
"""
import asyncio
import contextlib
import os
import re
from typing import List, Tuple

import anyio
from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel, Field

from claude_common.ids import ulid
from claude_common.knowledge import build_index, chunk_text, excerpts_block, select, sources

from .routes_projects import own_project
from .state import current_user, get_state, log

router = APIRouter(prefix="/api")
TOKENIZE_CONCURRENCY = 8


class NewFile(BaseModel):
    name: str = Field(min_length=1, max_length=200)
    content: str = Field(max_length=4_000_000)       # bytes are checked against the real cap below


def clean_name(name: str) -> str:
    name = re.sub(r"[\x00-\x1f\x7f]", "", os.path.basename(name.replace("\\", "/"))).strip()
    return name[:120] or "untitled.txt"


async def _count(st, chunks: List[str]) -> List[int]:
    sem = asyncio.Semaphore(TOKENIZE_CONCURRENCY)

    async def one(text):
        async with sem:
            return await st.llm.tokenize(text)
    return list(await asyncio.gather(*(one(c) for c in chunks)))


def _limits(s) -> dict:
    return {"max_file_kb": s.knowledge_max_file_kb, "max_project_kb": s.knowledge_max_project_kb,
            "max_files": s.knowledge_max_files, "max_tokens_per_message": s.knowledge_max_tokens}


@router.get("/projects/{project_id}/files")
async def list_files(project_id: str, request: Request, user=Depends(current_user)):
    st = get_state(request)
    project = await own_project(st, user["sub"], project_id)
    return {"files": await st.store.list_files(project_id), "used_bytes": project["knowledge_bytes"],
            "limits": _limits(st.s)}


@router.post("/projects/{project_id}/files", status_code=201)
async def upload_file(project_id: str, body: NewFile, request: Request, user=Depends(current_user)):
    st = get_state(request)
    s, sub = st.s, user["sub"]
    await own_project(st, sub, project_id)
    name, text = clean_name(body.name), body.content
    if "\x00" in text:
        raise HTTPException(status_code=415, detail="this looks like a binary file; upload text (txt, md, csv, code)")
    nbytes = len(text.encode("utf-8"))
    if not text.strip():
        raise HTTPException(status_code=422, detail="the file is empty")
    if nbytes > s.knowledge_max_file_kb * 1024:
        raise HTTPException(status_code=413, detail="{} is {} KB; files can be at most {} KB".format(
            name, -(-nbytes // 1024), s.knowledge_max_file_kb))
    reason = st.safety.check_input([{"role": "user", "content": text}])
    if reason:
        raise HTTPException(status_code=400, detail={"error": "blocked", "reason": reason})
    chunks = await asyncio.to_thread(chunk_text, text)

    taken = await st.store.reserve_knowledge(sub, project_id, nbytes, s.knowledge_max_project_kb * 1024,
                                             s.knowledge_max_files)
    if taken == "missing":
        raise HTTPException(status_code=404, detail="project not found")
    if taken == "files":
        raise HTTPException(status_code=409, detail="a project can hold at most {} files".format(s.knowledge_max_files))
    if taken == "bytes":
        raise HTTPException(status_code=413, detail="this project's files are limited to {} KB in total".format(
            s.knowledge_max_project_kb))

    file_id = ulid()
    try:
        await st.store.put_file(project_id, file_id, name, nbytes, "processing")
        counts = await _count(st, chunks)
        await st.store.put_chunks(project_id, file_id, list(zip(chunks, counts)))
        saved = await st.store.put_file(project_id, file_id, name, nbytes, "ready", len(chunks), sum(counts))
        await st.store.bump_knowledge(sub, project_id)
    except BaseException:
        with anyio.CancelScope(shield=True), contextlib.suppress(Exception):
            if await st.store.delete_file_meta(project_id, file_id):
                await st.store.release_knowledge(sub, project_id, nbytes)
            await st.store.delete_file_chunks(project_id, file_id)
        raise
    log(event="file_uploaded", sub=sub, project_id=project_id, file_id=file_id, bytes=nbytes,
        chunks=len(chunks), tokens=saved["tokens"])
    return saved


@router.delete("/projects/{project_id}/files/{file_id}", status_code=204)
async def delete_file(project_id: str, file_id: str, request: Request, user=Depends(current_user)):
    st = get_state(request)
    sub = user["sub"]
    await own_project(st, sub, project_id)
    meta = await st.store.delete_file_meta(project_id, file_id)       # from now on it is never searched
    if not meta:
        raise HTTPException(status_code=404, detail="file not found")
    await st.store.release_knowledge(sub, project_id, meta["bytes"])  # new version: caches rebuild
    await st.store.delete_file_chunks(project_id, file_id)
    return Response(status_code=204)


async def retrieve(st, project, query: str) -> Tuple[str, List[dict]]:
    """(excerpts block to put before the question, sources) for one message; ("", [])
    when the project has no files or nothing matches."""
    if not project or not project.get("knowledge_files") or not query.strip():
        return "", []
    pid, version = project["project_id"], project.get("knowledge_version") or "none"
    index = st.knowledge.get(pid, version)
    if index is None:
        files, chunks = await st.store.load_knowledge(pid)
        index = await asyncio.to_thread(build_index, files, chunks)
        st.knowledge.put(pid, version, index)
    hits = await asyncio.to_thread(index.search, query, st.s.knowledge_top_k * 3)
    hits = select(hits, st.s.knowledge_max_tokens)[:st.s.knowledge_top_k]
    return excerpts_block(hits), sources(hits)
