"""AWS pre-flight: start the real gateway and worker settings with EXACTLY the environment
the CDK stack gives the tasks (cdk/task_env.py), inside a simulated ECS task.

This catches, in `make test`, what would otherwise surface only after a deploy: a setting
that only works locally, a missing secret, limits that make no sense for the slot size,
or a V1_AUTH value the gateway rejects.
"""
import json

import httpx
import pytest

import task_env
from app.state import build_state
from claude_common.config import Settings

AWS_VALUES = dict(region="us-east-1", table="Week12ClaudeCloneStack-Table-ABC",
                  queue_url="https://sqs.us-east-1.amazonaws.com/111111111111/events",
                  title_queue_url="https://sqs.us-east-1.amazonaws.com/111111111111/titles",
                  user_pool_id="us-east-1_AbCdEf123", web_client_id="webclient123",
                  machine_client_id="loadtestclient456", search_endpoint="vpc-search-abc.us-east-1.es.amazonaws.com")
SECRETS = {"INTERNAL_TOKEN": "x" * 40, "ORIGIN_VERIFY_SECRET": "y" * 40}


def ecs_env(monkeypatch, env: dict):
    monkeypatch.setenv("ECS_CONTAINER_METADATA_URI_V4", "http://169.254.170.2/v4/task")
    for k in [k for k in __import__("os").environ if k.startswith(("SIM_", "LIMIT_", "V1_", "OAUTH_", "SEARCH_"))]:
        monkeypatch.delenv(k, raising=False)
    for k, v in env.items():
        monkeypatch.setenv(k, v)


def ctx(**over):
    c = dict(task_env.DEFAULTS, model_bucket="example-models")
    c.update({k: str(v) for k, v in over.items()})
    return c


@pytest.mark.parametrize("over", [{}, {"inference_slots": 1}, {"search": "false"}, {"alb_idle_timeout_s": 15},
                                  {"gateway_env": json.dumps({"LIMIT_RPM": "10", "LIMIT_OTPM": "2000",
                                                              "DEFAULT_MAX_TOKENS": "256"})}])
async def test_gateway_starts_with_the_stack_environment(monkeypatch, over):
    c = ctx(**over)
    values = dict(AWS_VALUES, search_endpoint="" if c["search"] == "false" else AWS_VALUES["search_endpoint"])
    ecs_env(monkeypatch, {**task_env.gateway_env(c, **values), **SECRETS})
    s = Settings()
    async with httpx.AsyncClient() as http:
        st = build_state(s, http)
    assert s.auth_mode == "cognito" and st.v1_methods == {"oauth", "open"}
    assert "loadtestclient456" in st.oauth_client_ids and st.auth.client_id == "webclient123"
    assert st.admission.slots == int(c["inference_slots"]) and s.ctx_per_slot * s.slots == int(c["inference_ctx"])
    assert s.trust_forwarded_for and s.emit_emf and s.search_sigv4
    assert st.search.enabled == (c["search"] == "true")


@pytest.mark.parametrize("missing", ["INTERNAL_TOKEN", "ORIGIN_VERIFY_SECRET"])
async def test_a_missing_secret_stops_the_gateway_in_ecs(monkeypatch, missing):
    secrets = {k: v for k, v in SECRETS.items() if k != missing}
    ecs_env(monkeypatch, {**task_env.gateway_env(ctx(), **AWS_VALUES), **secrets})
    monkeypatch.delenv(missing, raising=False)
    async with httpx.AsyncClient() as http:
        with pytest.raises(RuntimeError, match=missing):
            build_state(Settings(), http)


def test_worker_settings_from_the_stack(monkeypatch):
    ecs_env(monkeypatch, {**task_env.worker_env(table="t", queue_url="q", title_queue_url="tq",
                                                search_endpoint="vpc-x.es.amazonaws.com"), "INTERNAL_TOKEN": "z" * 40})
    s = Settings()
    assert s.gateway_url == "http://gateway.mcc.local:8000" and s.search_url.startswith("https://") and s.search_sigv4


def test_context_that_leaves_no_room_per_slot_is_refused():
    with pytest.raises(ValueError, match="1024 tokens per slot"):
        task_env.gateway_env(ctx(inference_slots=16, inference_ctx=8192), **AWS_VALUES)
