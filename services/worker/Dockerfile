# Build context: services/
# Course convention is linux/amd64; docker-compose passes linux/arm64 on Apple Silicon.
ARG PY_PLATFORM=linux/amd64
FROM --platform=${PY_PLATFORM} python:3.12-slim
WORKDIR /app
COPY worker/requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY common/claude_common ./claude_common
COPY worker/worker.py worker/reindex.py ./
CMD ["python3", "-u", "worker.py"]
