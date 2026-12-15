# Build context: services/ (so the shared claude_common package can be copied in).
# Course convention is linux/amd64; docker-compose passes linux/arm64 on Apple Silicon.
ARG PY_PLATFORM=linux/amd64
FROM --platform=${PY_PLATFORM} python:3.12-slim
WORKDIR /app
RUN apt-get update && apt-get install -y --no-install-recommends curl && rm -rf /var/lib/apt/lists/*
COPY gateway/requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY common/claude_common ./claude_common
COPY gateway/app ./app
EXPOSE 8000
# ONE uvicorn worker on purpose: admission control (the slot semaphore) lives in this
# process; N workers would admit N x slots (the Week 3 per-worker pool problem).
# Scale with tasks only together with the llama-side requests_deferred guard.
# Keep-alive must be LONGER than the load balancer's idle timeout (ALB: 300 s on AWS), or the
# ALB reuses a connection uvicorn already closed and the client gets a random 502. The CDK
# stack sets UVICORN_KEEP_ALIVE_S = alb_idle_timeout_s + 10. `exec` keeps SIGTERM going to uvicorn.
CMD ["sh", "-c", "exec uvicorn app.main:app --host 0.0.0.0 --port 8000 --workers 1 --timeout-keep-alive ${UVICORN_KEEP_ALIVE_S:-75} --timeout-graceful-shutdown ${UVICORN_GRACEFUL_S:-100}"]
