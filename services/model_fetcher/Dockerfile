# Course convention is linux/amd64; docker-compose passes linux/arm64 on Apple Silicon.
ARG PY_PLATFORM=linux/amd64
FROM --platform=${PY_PLATFORM} python:3.12-slim
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY fetch.py .
CMD ["python3", "fetch.py"]
