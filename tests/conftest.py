"""Shared fixtures.

Real HTTP everywhere it matters: the fake llama-server and the gateway run as
uvicorn servers in background threads, so streaming, client disconnects and
heartbeats behave as in production. AWS is moto's in-process mock (mock_aws),
which patches botocore for every thread (the Midterm conftest pattern).
"""
import os
import socket
import threading
import time

import boto3
import httpx
import pytest
import uvicorn
from moto import mock_aws

import fake_llama
from claude_common.local_setup import EVENTS_MAX_RECEIVE, TITLES_MAX_RECEIVE, create_queue_with_dlq
from claude_common.store import Store, create_table, make_table

TABLE = "claude-clone-test"
QUEUE = "claude-clone-test-events"
TITLE_QUEUE = "claude-clone-test-titles"
API_KEY = "test-key-123"

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _dotenv_keys():
    """Names set in .env / .env.example. make test (make.ps1 and the Makefile) loads .env into
    the environment, so without this a developer's INTERNAL_TOKEN, limits, V1_AUTH, ... would leak
    into the test gateways and override the code defaults the tests are written against."""
    keys = set()
    for name in (".env.example", ".env"):
        try:
            with open(os.path.join(ROOT, name), encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if line and not line.startswith("#") and "=" in line:
                        keys.add(line.split("=", 1)[0].strip())
        except OSError:
            pass
    return keys


DOTENV_KEYS = _dotenv_keys()


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class ServerThread:
    def __init__(self, app, port):
        self.port = port
        self.server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning",
                                                    lifespan="on", timeout_graceful_shutdown=1))
        self.thread = threading.Thread(target=self.server.run, daemon=True)

    def __enter__(self):
        self.thread.start()
        deadline = time.time() + 15
        while not self.server.started:
            if time.time() > deadline:
                raise RuntimeError("server did not start")
            time.sleep(0.02)
        return self

    def __exit__(self, *exc):
        self.server.should_exit = True
        self.thread.join(timeout=5)

    @property
    def url(self):
        return "http://127.0.0.1:{}".format(self.port)


@pytest.fixture(autouse=True)
def aws_env(monkeypatch):
    for k in DOTENV_KEYS:   # tests run against code defaults, never the developer's .env
        monkeypatch.delenv(k, raising=False)
    for k, v in {"AWS_ACCESS_KEY_ID": "test", "AWS_SECRET_ACCESS_KEY": "test", "AWS_DEFAULT_REGION": "us-east-1",
                 "AWS_REGION": "us-east-1"}.items():
        monkeypatch.setenv(k, v)
    for k in ("DYNAMODB_ENDPOINT", "SQS_ENDPOINT", "ECS_CONTAINER_METADATA_URI_V4"):
        monkeypatch.delenv(k, raising=False)


@pytest.fixture
def aws():
    with mock_aws():
        ddb = boto3.client("dynamodb", region_name="us-east-1")
        create_table(ddb, TABLE)
        sqs = boto3.client("sqs", region_name="us-east-1")
        url = create_queue_with_dlq(sqs, QUEUE, EVENTS_MAX_RECEIVE, visibility=2)
        title_url = create_queue_with_dlq(sqs, TITLE_QUEUE, TITLES_MAX_RECEIVE, visibility=2)
        yield {"ddb": ddb, "sqs": sqs, "queue_url": url, "title_queue_url": title_url,
               "dlq_url": url + "-dlq", "title_dlq_url": title_url + "-dlq",
               "store": Store(make_table(TABLE, "us-east-1"))}


@pytest.fixture
def llama():
    fake_llama.reset()
    with ServerThread(fake_llama.app, free_port()) as srv:
        yield srv
    fake_llama.reset()


@pytest.fixture
def gateway_factory(aws, llama, monkeypatch):
    """start_gateway(**env) -> running gateway; env overrides the defaults below."""
    started = []

    def start(**env):
        base = {"INFERENCE_URL": llama.url, "TABLE_NAME": TABLE, "QUEUE_URL": aws["queue_url"], "QUEUE_NAME": QUEUE,
                "TITLE_QUEUE_URL": aws["title_queue_url"], "TITLE_QUEUE_NAME": TITLE_QUEUE,
                "AUTH_MODE": "local", "API_KEYS": "{}:tester".format(API_KEY), "INFERENCE_SLOTS": "2",
                "MAX_QUEUE": "2", "QUEUE_TIMEOUT_S": "3", "V1_QUEUE_TIMEOUT_S": "2", "PING_INTERVAL_S": "0.3",
                "JSON_HEARTBEAT_S": "0.3", "METRICS_POLL_S": "0.2", "LEASE_RENEW_S": "0.5",
                "FIRST_TOKEN_TIMEOUT_S": "5", "INTER_TOKEN_TIMEOUT_S": "3", "SEARCH_URL": "",
                "LOCAL_KEY_BITS": "1024", "STREAM_RESUME_GRACE_S": "0.5"}
        base.update({k: str(v) for k, v in env.items()})
        for k, v in base.items():
            monkeypatch.setenv(k, v)
        from app.main import app  # imported lazily: settings are read in lifespan
        srv = ServerThread(app, free_port()).__enter__()
        started.append(srv)
        return srv

    yield start
    for srv in started:
        srv.__exit__(None, None, None)


@pytest.fixture
def gateway(gateway_factory):
    return gateway_factory()


@pytest.fixture
def client(gateway):
    with httpx.Client(base_url=gateway.url, timeout=20) as c:
        yield c


def login(c: httpx.Client, username: str = "alice") -> dict:
    token = c.post("/auth/dev-login", json={"username": username}).json()["token"]
    return {"Authorization": "Bearer " + token}


def parse_sse(lines):
    events = []
    for line in lines:
        if line.startswith("data: "):
            import json
            events.append(json.loads(line[6:]))
    return events


def wait_until(pred, timeout=5.0, step=0.05):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if pred():
            return True
        time.sleep(step)
    return False
