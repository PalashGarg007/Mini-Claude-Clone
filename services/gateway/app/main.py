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
"""
import asyncio
import contextlib
import hmac
from contextlib import asynccontextmanager

import httpx
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, Response
from prometheus_client import CONTENT_TYPE_LATEST, generate_latest

from claude_common.config import Settings

from . import routes_chat, routes_internal, routes_knowledge, routes_projects, routes_v1
from .state import build_state, log

# Only the browser's paths come through CloudFront; the TAs load-test the ALB directly
# (/v1/chat, /debug/*), so the origin check must not apply to them.
ORIGIN_CHECKED = ("/api/", "/auth/")


@asynccontextmanager
async def lifespan(app: FastAPI):
    settings = Settings()
    http = httpx.AsyncClient(limits=httpx.Limits(max_connections=200, max_keepalive_connections=50))
    st = build_state(settings, http)
    app.state.mcc = st
    poller = asyncio.create_task(st.poll_metrics())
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
    poller.cancel()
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
            if secret and path.startswith(ORIGIN_CHECKED):
                presented = dict(scope.get("headers") or []).get(b"x-origin-verify", b"").decode()
                if not hmac.compare_digest(presented, secret):
                    await JSONResponse({"error": "forbidden"}, status_code=403)(scope, receive, send)
                    return
        await self.app(scope, receive, send)


app.add_middleware(OriginVerify)


@app.get("/health")
async def health():
    return {"status": "ok"}


@app.get("/ready")
async def ready(request: Request):
    st = request.app.state.mcc
    code = await st.llm.health()
    if code == 200:
        return {"status": "ready", "free_slots": st.admission.free_slots}
    return JSONResponse({"status": "loading" if code == 503 else "unreachable"}, status_code=503,
                        headers={"Retry-After": "10"})


@app.get("/metrics")
async def metrics():
    return Response(generate_latest(), media_type=CONTENT_TYPE_LATEST)


app.include_router(routes_v1.router)
app.include_router(routes_chat.router)
app.include_router(routes_projects.router)
app.include_router(routes_knowledge.router)
app.include_router(routes_internal.router)
