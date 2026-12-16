"""Mini Claude Clone gateway: the only door to the model.

  /api/*        chat UI (JWT)            routes_chat.py
  /v1/chat      course contract          routes_v1.py   (V1_AUTH: key | oauth | open)
  /oauth2/token client credentials       routes_internal.py (local issuer; Cognito on AWS)
  /debug/*      course notebook curls    routes_internal.py (open by default, no prompt text)
  /internal/*   worker (shared token)    routes_internal.py
  /health       liveness: the process is up (deliberately NOT tied to llama-server,
                so a slow model load never makes the ALB kill healthy gateways)
  /ready        readiness: llama-server is loaded; 503 + Retry-After while it is not
  /metrics      Prometheus

Drain mode: on SIGTERM (ECS stopping the task, `docker compose stop`) the gateway stops
taking NEW generations (503 + Retry-After 2, so the UI and the worker retry and land on
the new task) and reports /health 503, while answers already streaming finish. Without it,
the old and the new gateway would both admit work during a deploy, each counting 4 slots.
"""
import asyncio
import contextlib
import hmac
import re
import signal
import threading
from contextlib import asynccontextmanager

import httpx
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, Response
from prometheus_client import CONTENT_TYPE_LATEST, generate_latest

from claude_common import reqid
from claude_common.config import Settings

from . import routes_chat, routes_export, routes_internal, routes_knowledge, routes_projects, routes_v1
from .state import build_state, log

# Only the browser's paths come through CloudFront; the TAs load-test the ALB directly
# (/v1/chat, /debug/*), so the origin check must not apply to them.
ORIGIN_CHECKED = ("/api/", "/auth/")
# requests that start a new generation (or a long write): refused while draining
STARTS_WORK = re.compile(r"^/(v1/chat|internal/complete|api/chats/[^/]+/messages|api/projects/[^/]+/files)$")


def drain_on_sigterm(st) -> None:
    """Chain onto uvicorn's SIGTERM handler: mark the gateway draining, then let uvicorn
    run its normal graceful shutdown (it waits up to UVICORN_GRACEFUL_S for open streams)."""
    if threading.current_thread() is not threading.main_thread():
        return                                   # tests run the app in a thread: no signals there
    previous = signal.getsignal(signal.SIGTERM)

    def on_term(sig, frame):
        if not st.draining:
            st.draining = True
            log(event="draining", active_streams=len(st.active), admitted=st.admission.in_use)
        if callable(previous):
            previous(sig, frame)
    signal.signal(signal.SIGTERM, on_term)


@asynccontextmanager
async def lifespan(app: FastAPI):
    settings = Settings()
    http = httpx.AsyncClient(limits=httpx.Limits(max_connections=200, max_keepalive_connections=50))
    st = build_state(settings, http)
    app.state.mcc = st
    drain_on_sigterm(st)
    await st.refresh_switches()
    poller = asyncio.create_task(st.poll_metrics())
    switch_poller = asyncio.create_task(st.poll_switches())
    if st.search.enabled:
        with contextlib.suppress(Exception):
            await st.search.ensure_index()
    log(event="startup", inference_url=settings.inference_url, slots=settings.slots, ctx_per_slot=settings.ctx_per_slot,
        auth_mode=settings.auth_mode, safety_mode=settings.safety_mode, search=st.search.enabled,
        queue=bool(st.events.queue_url), api_keys=len(st.api_keys), v1_auth=sorted(st.v1_methods),
        oauth_clients=len(st.oauth_client_ids), sim=st.llm.sim.public())
    if st.llm.sim.enabled:
        log(event="WARNING_sim_faults_on", detail="SIM_* fault injection is active: local AWS simulation only")
    yield
    # answers whose reader is gone still run as tasks: give them a moment, then stop and save them
    runs = [r.task for r in list(st.runs.values()) if getattr(r, "task", None) is not None]
    if runs:
        _, pending = await asyncio.wait(runs, timeout=10)
        for task in pending:
            task.cancel()
        if pending:
            await asyncio.wait(pending, timeout=5)
    poller.cancel()
    switch_poller.cancel()
    await http.aclose()


app = FastAPI(title="Mini Claude Clone gateway", lifespan=lifespan)


class OriginVerify:
    """On AWS, CloudFront adds a secret header; UI requests (/api, /auth) that skip
    CloudFront are refused. /v1/chat, /debug, /health, /ready and /metrics are not checked.

    A plain ASGI middleware on purpose: Starlette's @app.middleware("http")
    (BaseHTTPMiddleware) wraps `receive` and hides the client's disconnect from
    StreamingResponse, so an abandoned stream would keep generating (Break C)."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http":
            mcc = getattr(scope["app"].state, "mcc", None)
            secret = mcc.s.origin_verify if mcc else ""
            path = scope.get("path", "")
            if mcc is not None and mcc.draining and scope.get("method") == "POST" and STARTS_WORK.match(path):
                await JSONResponse({"error": "draining", "detail": "this gateway is shutting down; retry",
                                    "retryable": True}, status_code=503,
                                   headers={"Retry-After": "2"})(scope, receive, send)
                return
            if (mcc is not None and mcc.switches["read_only"] and path.startswith("/api/")
                    and scope.get("method") in ("POST", "PATCH", "PUT", "DELETE") and not path.endswith("/stop")):
                await JSONResponse({"error": "read_only", "retryable": True,
                                    "detail": mcc.switches["banner"] or "read-only maintenance: chats can be read, not changed"},
                                   status_code=503, headers={"Retry-After": "60"})(scope, receive, send)
                return
            if secret and path.startswith(ORIGIN_CHECKED):
                presented = dict(scope.get("headers") or []).get(b"x-origin-verify", b"").decode()
                if not hmac.compare_digest(presented, secret):
                    await JSONResponse({"error": "forbidden"}, status_code=403)(scope, receive, send)
                    return
        await self.app(scope, receive, send)


class RequestId:
    """Pure ASGI (like OriginVerify): one id per request, in logs, events and the x-request-id header."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        incoming = dict(scope.get("headers") or []).get(b"x-request-id", b"").decode(errors="ignore")
        rid = reqid.new(incoming)
        token = reqid.set_current(rid)

        async def send_with_id(message):
            if message["type"] == "http.response.start":
                message.setdefault("headers", []).append((b"x-request-id", rid.encode()))
            await send(message)
        try:
            await self.app(scope, receive, send_with_id)
        finally:
            reqid.reset(token)


app.add_middleware(OriginVerify)
app.add_middleware(RequestId)


@app.get("/health")
async def health(request: Request):
    if request.app.state.mcc.draining:          # the load balancer stops sending new requests here
        return JSONResponse({"status": "draining"}, status_code=503)
    return {"status": "ok"}


@app.get("/ready")
async def ready(request: Request):
    st = request.app.state.mcc
    if st.draining:
        return JSONResponse({"status": "draining"}, status_code=503, headers={"Retry-After": "2"})
    notice = {"banner": st.switches["banner"], "read_only": st.switches["read_only"]}   # shown by the UI
    code = await st.llm.health()
    if code == 200:
        return {"status": "ready", "free_slots": st.admission.free_slots, **notice}
    return JSONResponse({"status": "loading" if code == 503 else "unreachable", **notice}, status_code=503,
                        headers={"Retry-After": "10"})


@app.get("/metrics")
async def metrics():
    return Response(generate_latest(), media_type=CONTENT_TYPE_LATEST)


app.include_router(routes_v1.router)
app.include_router(routes_chat.router)
app.include_router(routes_projects.router)
app.include_router(routes_knowledge.router)
app.include_router(routes_export.router)
app.include_router(routes_internal.router)
