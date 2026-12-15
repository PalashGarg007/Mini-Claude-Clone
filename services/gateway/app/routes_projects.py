"""Projects: folders of chats that share custom instructions (Bearer JWT; user = token `sub`).

  GET    /api/projects                   the caller's projects, last edited first
  POST   /api/projects                   new project {name, instructions?}
  GET    /api/projects/{id}              project + its chats (GSI2, newest first)
  PATCH  /api/projects/{id}              rename and/or new instructions
  DELETE /api/projects/{id}              delete the project now, its chats and files async (worker)
  (files: routes_knowledge.py)

Instructions go into the system prompt of every chat in the project, so they share the
4,096-token slot with the conversation. They are counted exactly (/tokenize) when saved,
capped at PROJECT_INSTRUCTIONS_MAX_TOKENS (413 above it), and run through the same input
safety filter as chat messages. A chat starts in a project with POST /api/chats
{project_id}, or moves with PATCH /api/chats/{id} {project_id}.
"""
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel, Field

from claude_common.context import project_block

from .state import current_user, get_state, log

router = APIRouter(prefix="/api")

MAX_INSTRUCTION_CHARS = 8000


class NewProject(BaseModel):
    name: str = Field(min_length=1, max_length=80)
    instructions: str = Field(default="", max_length=MAX_INSTRUCTION_CHARS)


class ProjectPatch(BaseModel):
    name: Optional[str] = Field(default=None, min_length=1, max_length=80)
    instructions: Optional[str] = Field(default=None, max_length=MAX_INSTRUCTION_CHARS)


async def own_project(st, sub: str, project_id: str) -> dict:
    project = await st.store.get_project(sub, project_id)
    if not project:
        raise HTTPException(status_code=404, detail="project not found")
    return project


async def count_instructions(st, instructions: str) -> int:
    """Exact token cost of what the instructions add to the system prompt; 413 over the cap,
    400 if the input safety filter blocks them (they are user text, like a message)."""
    block = project_block(instructions)
    if not block:
        return 0
    reason = st.safety.check_input([{"role": "user", "content": instructions}])
    if reason:
        raise HTTPException(status_code=400, detail={"error": "blocked", "reason": reason})
    tokens = await st.llm.tokenize(block)
    cap = st.s.project_instructions_max_tokens
    if tokens > cap:
        raise HTTPException(status_code=413, detail={
            "error": "too_large", "needed": tokens, "budget": cap,
            "detail": "project instructions are {} tokens; the limit is {} (they share the context window "
                      "with every chat in the project)".format(tokens, cap)})
    return tokens


async def system_for(st, sub: str, chat: dict):
    """(system prompt, its tokens, project or None) for a chat. A chat whose project was
    just deleted (the worker has not removed it yet) simply gets no instructions."""
    prompt, tokens = st.system_prompt, await st.system_tokens()
    project = await st.store.get_project(sub, chat["project_id"]) if chat.get("project_id") else None
    if project and project["instructions_tokens"]:
        prompt += project_block(project["instructions"])
        tokens += project["instructions_tokens"]
    return prompt, tokens, project


@router.get("/projects")
async def list_projects(request: Request, user=Depends(current_user)):
    st = get_state(request)
    return {"projects": await st.store.list_projects(user["sub"]),
            "instructions_max_tokens": st.s.project_instructions_max_tokens}


@router.post("/projects", status_code=201)
async def create_project(body: NewProject, request: Request, user=Depends(current_user)):
    st = get_state(request)
    if len(await st.store.list_projects(user["sub"])) >= st.s.max_projects:
        raise HTTPException(status_code=409, detail="project limit reached ({})".format(st.s.max_projects))
    instructions = body.instructions.strip()
    tokens = await count_instructions(st, instructions)
    return await st.store.create_project(user["sub"], body.name.strip(), instructions, tokens)


@router.get("/projects/{project_id}")
async def get_project(project_id: str, request: Request, user=Depends(current_user)):
    st = get_state(request)
    project = await own_project(st, user["sub"], project_id)
    return {"project": project, "chats": await st.store.list_project_chats(project_id),
            "files": await st.store.list_files(project_id),
            "instructions_max_tokens": st.s.project_instructions_max_tokens,
            "knowledge_limits": {"max_file_kb": st.s.knowledge_max_file_kb, "max_project_kb": st.s.knowledge_max_project_kb,
                                 "max_files": st.s.knowledge_max_files,
                                 "max_tokens_per_message": st.s.knowledge_max_tokens}}


@router.patch("/projects/{project_id}")
async def update_project(project_id: str, body: ProjectPatch, request: Request, user=Depends(current_user)):
    st = get_state(request)
    if body.name is None and body.instructions is None:
        raise HTTPException(status_code=422, detail="nothing to change")
    await own_project(st, user["sub"], project_id)
    instructions = tokens = None
    if body.instructions is not None:
        instructions = body.instructions.strip()
        tokens = await count_instructions(st, instructions)
    project = await st.store.update_project(user["sub"], project_id, body.name.strip() if body.name else None,
                                            instructions, tokens)
    if not project:
        raise HTTPException(status_code=404, detail="project not found")
    return project


@router.delete("/projects/{project_id}", status_code=204)
async def delete_project(project_id: str, request: Request, user=Depends(current_user)):
    st = get_state(request)
    sub = user["sub"]
    # stop this user's answers that are streaming in the project's chats (so no late write
    # lands in a chat the worker is deleting); st.active holds at most a few streams
    for chat_id in list(st.active):
        chat = await st.store.get_chat(sub, chat_id)
        if chat and chat.get("project_id") == project_id and chat_id in st.active:
            st.active[chat_id].put_nowait(("stop", None))
    if not await st.store.delete_project(sub, project_id):
        raise HTTPException(status_code=404, detail="project not found")
    await st.publish_tracked("project.deleted", sub=sub, project_id=project_id)
    log(event="project_deleted", sub=sub, project_id=project_id)
    return Response(status_code=204)
