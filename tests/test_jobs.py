"""Async jobs (/v1/jobs): queue-based load leveling at background priority."""
import time

import httpx
import pytest

import fake_llama
from conftest import API_KEY
from test_worker import FakeSearch  # noqa: F401
from worker import Worker

KEY = {"x-api-key": API_KEY}


def body(**kw):
    b = {"messages": [{"role": "user", "content": "Summarize Little's Law."}], "max_tokens": 50}
    b.update(kw)
    return b


@pytest.fixture
async def env(aws, gateway_factory, monkeypatch):
    from claude_common.config import Settings
    gw = gateway_factory(V1_AUTH="key,open", MAX_OPEN_JOBS=2)
    monkeypatch.setenv("GATEWAY_URL", gw.url)
    async with httpx.AsyncClient() as http:
        w = Worker(Settings(), aws["store"], aws["sqs"], aws["queue_url"], aws["title_queue_url"], http, FakeSearch())
        yield w, aws, gw


async def test_submit_poll_and_complete(env):
    w, aws, gw = env
    with httpx.Client(base_url=gw.url, timeout=20) as c:
        r = c.post("/v1/jobs", json=body(), headers=KEY)
        assert r.status_code == 202 and r.headers["Location"] == "/v1/jobs/" + r.json()["job_id"]
        job_id = r.json()["job_id"]
        queued = c.get("/v1/jobs/" + job_id, headers=KEY)
        assert queued.json()["status"] == "queued" and queued.headers["Retry-After"] == "5"
        assert await w.titles_once(wait_s=1) == 1                       # the worker runs it
        done = c.get("/v1/jobs/" + job_id, headers=KEY)
        assert done.json()["status"] == "done" and "Retry-After" not in done.headers
        result = done.json()["result"]
        assert result["text"] == "Hello there!" and result["output_tokens"] == 3 and result["blocked"] is False
        assert "request" not in done.json()
    sent = fake_llama.OBS["requests"][-1]
    assert sent["messages"][0]["role"] == "system" and sent["max_tokens"] == 50     # like /v1/chat
    assert aws["store"]._stale_outbox(-60) == []                       # handled: outbox cleared


async def test_jobs_belong_to_their_caller_and_are_capped(env):
    w, aws, gw = env
    with httpx.Client(base_url=gw.url, timeout=20) as c:
        mine = c.post("/v1/jobs", json=body(), headers=KEY).json()["job_id"]
        assert c.get("/v1/jobs/" + mine).status_code == 404               # the open principal is someone else
        assert c.get("/v1/jobs/nope", headers=KEY).status_code == 404
        c.post("/v1/jobs", json=body(), headers=KEY)
        r = c.post("/v1/jobs", json=body(), headers=KEY)                  # MAX_OPEN_JOBS=2
        assert r.status_code == 429 and r.json()["detail"]["reason"] == "open_jobs"
        assert c.post("/v1/jobs", json=body(messages=[{"role": "user", "content": "9 " * 9000}]),
                      headers=KEY).status_code == 413


async def test_jobs_wait_while_users_hold_the_slots(env):
    w, aws, gw = env
    with httpx.Client(base_url=gw.url, timeout=20) as c:
        job_id = c.post("/v1/jobs", json=body(), headers=KEY).json()["job_id"]

    async def no_capacity():
        return False
    w.has_capacity = no_capacity
    assert await w.titles_once(wait_s=0) == 0                            # not even received
    with httpx.Client(base_url=gw.url, timeout=20) as c:
        assert c.get("/v1/jobs/" + job_id, headers=KEY).json()["status"] == "queued"


def test_a_running_job_whose_worker_died_can_be_taken_over(aws):
    store = aws["store"]
    job = store._put_job("p", {"messages": [], "max_tokens": 5})
    assert store._start_job("p", job["job_id"]) is True
    assert store._start_job("p", job["job_id"]) is False                 # someone has it
    store.t.update_item(Key={"PK": "V1#p", "SK": "JOB#" + job["job_id"]}, UpdateExpression="SET started_at = :t",
                        ExpressionAttributeValues={":t": int(time.time()) - 600})
    assert store._start_job("p", job["job_id"]) is True                  # stale: taken over
    store._finish_job("p", job["job_id"], "done", result={"text": "x"})
    assert store._start_job("p", job["job_id"]) is False
