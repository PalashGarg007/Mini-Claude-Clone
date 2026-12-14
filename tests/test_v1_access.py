"""/v1/chat access modes, open /debug, honest status codes, and the AWS simulation.

Review items guarded here:
  * the professor's keyless curl / Artillery files   -> V1_AUTH=open
  * OAuth for load tests                             -> client-credentials token on /v1/chat
  * /debug/* curled without a key by the notebook    -> open, and no prompt text in /debug/slots
  * origin-verify must not block the TAs at the ALB  -> only /api and /auth are checked
  * 200-then-error hidden from Artillery             -> fast answers carry their real status
  * "replicate AWS locally" (poison pill)            -> SIM_* faults in the thin client
"""
import base64
import json
import time

import httpx

import fake_llama
from conftest import API_KEY, login, parse_sse

KEY = {"x-api-key": API_KEY}


def v1_body(**kw):
    body = {"messages": [{"role": "user", "content": "hello"}], "max_tokens": 50, "stream": False, "user_id": "ta"}
    body.update(kw)
    return body


def token(c, client_id="loadtest", secret="s3cret", **form):
    basic = base64.b64encode("{}:{}".format(client_id, secret).encode()).decode()
    return c.post("/oauth2/token", data={"grant_type": "client_credentials", **form},
                  headers={"Authorization": "Basic " + basic})


# ---------------------------------------------------------------------- access modes
def test_open_mode_accepts_the_course_keyless_request(gateway_factory):
    gw = gateway_factory(V1_AUTH="key,oauth,open")
    with httpx.Client(base_url=gw.url, timeout=20) as c:
        r = c.post("/v1/chat", json=v1_body())
        assert r.status_code == 200 and r.json()["text"] == "Hello there!"
        assert c.post("/v1/chat", json=v1_body(), headers=KEY).status_code == 200
        # a credential that is sent is still checked: no silent fall-back to anonymous
        assert c.post("/v1/chat", json=v1_body(), headers={"x-api-key": "wrong"}).status_code == 401


def test_open_mode_cidr_allowlist_uses_the_alb_appended_address(gateway_factory):
    gw = gateway_factory(V1_AUTH="open", V1_OPEN_CIDRS="10.0.0.0/8", TRUST_X_FORWARDED_FOR="true")
    with httpx.Client(base_url=gw.url, timeout=20) as c:
        assert c.post("/v1/chat", json=v1_body()).status_code == 403                       # 127.0.0.1
        spoofed = {"x-forwarded-for": "10.9.9.9, 8.8.8.8"}                                   # client claimed 10.x
        assert c.post("/v1/chat", json=v1_body(), headers=spoofed).status_code == 403
        ok = {"x-forwarded-for": "8.8.8.8, 10.1.2.3"}                                       # ALB appended 10.x
        assert c.post("/v1/chat", json=v1_body(), headers=ok).status_code == 200


def test_oauth_client_credentials_flow(gateway_factory):
    gw = gateway_factory(V1_AUTH="key,oauth", OAUTH_CLIENTS="loadtest:s3cret")
    with httpx.Client(base_url=gw.url, timeout=20) as c:
        r = token(c)
        assert r.status_code == 200 and r.json()["token_type"] == "Bearer" and r.json()["expires_in"] > 0
        bearer = {"Authorization": "Bearer " + r.json()["access_token"]}
        assert c.post("/v1/chat", json=v1_body(), headers=bearer).status_code == 200
        assert c.post("/v1/chat", json=v1_body()).status_code == 401                        # not open
        assert token(c, secret="wrong").status_code == 401
        assert token(c, grant_type="password").status_code == 400
        assert token(c, scope="admin").status_code == 400
        # tokens are not interchangeable between the UI and the machine client
        assert c.post("/v1/chat", json=v1_body(), headers=login(c)).status_code == 401
        assert c.get("/api/chats", headers=bearer).status_code == 401


def test_token_endpoint_hidden_when_oauth_is_off(gateway_factory):
    gw = gateway_factory(V1_AUTH="key", OAUTH_CLIENTS="loadtest:s3cret")
    with httpx.Client(base_url=gw.url, timeout=20) as c:
        assert token(c).status_code == 404


def test_debug_is_open_and_has_no_prompt_text(gateway_factory):
    gw = gateway_factory()
    with httpx.Client(base_url=gw.url, timeout=20) as c:
        slots = c.get("/debug/slots")
        assert slots.status_code == 200 and slots.json() == [{"id": 0, "n_ctx": 4096, "is_processing": False}]
        assert c.get("/debug/metrics").status_code == 200
        cfg = c.get("/debug/config").json()
        assert cfg["v1_auth"] == ["key", "oauth"] and cfg["sim"]["enabled"] is False
    gw2 = gateway_factory(DEBUG_OPEN="false")
    with httpx.Client(base_url=gw2.url, timeout=20) as c:
        assert c.get("/debug/slots").status_code == 401
        assert c.get("/debug/slots", headers=KEY).status_code == 200


def test_origin_verify_guards_only_the_ui_paths(gateway_factory):
    gw = gateway_factory(ORIGIN_VERIFY_SECRET="cf-secret")
    with httpx.Client(base_url=gw.url, timeout=20) as c:
        assert c.post("/v1/chat", json=v1_body(), headers=KEY).status_code == 200            # TAs hit the ALB
        assert c.get("/debug/config").status_code == 200
        assert c.get("/api/chats").status_code == 403                                       # skipped CloudFront
        assert c.post("/auth/dev-login", json={"username": "x"}).status_code == 403
        ok = c.post("/auth/dev-login", json={"username": "x"}, headers={"x-origin-verify": "cf-secret"})
        assert ok.status_code == 200


# ---------------------------------------------------------------------- honest status codes
def test_fast_answer_is_a_plain_json_response(client):
    r = client.post("/v1/chat", json=v1_body(), headers=KEY)
    assert r.status_code == 200 and not r.text.startswith(" ") and r.headers.get("content-length")


def test_fast_failure_keeps_its_real_status(client):
    """Inside the grace window a crash is a 502, not a 200 with an error body."""
    fake_llama.FAKE["drop_after"] = 1
    r = client.post("/v1/chat", json=v1_body(), headers=KEY)
    assert r.status_code == 502 and r.json()["kind"] == "interrupted" and r.json()["retryable"] is True


def test_heartbeat_runs_on_wall_clock_while_tokens_flow(client):
    """Tokens are not sent in JSON mode, so they must not reset the heartbeat timer."""
    fake_llama.FAKE.update(tokens=["t "] * 30, token_s=0.05)              # 1.5 s of steady tokens
    with client.stream("POST", "/v1/chat", json=v1_body(), headers=KEY) as r:
        body = r.read()
    assert r.status_code == 200
    assert len(body) - len(body.lstrip(b" ")) >= 3                       # >= 3 spaces at 0.3 s
    assert json.loads(body)["output_tokens"] == 30


def test_late_failure_is_an_error_body(client):
    fake_llama.FAKE.update(tokens=["t "] * 30, token_s=0.05, drop_after=20)
    with client.stream("POST", "/v1/chat", json=v1_body(), headers=KEY) as r:
        body = r.read()
    assert r.status_code == 200 and json.loads(body)["error"] == "upstream"


# ---------------------------------------------------------------------- AWS simulation (poison pill)
def test_sim_unavailable_is_a_503(gateway_factory):
    gw = gateway_factory(SIM_UNAVAILABLE_RATE="1")
    with httpx.Client(base_url=gw.url, timeout=20) as c:
        r = c.post("/v1/chat", json=v1_body(), headers=KEY)
        assert r.status_code == 503 and r.json()["kind"] == "loading"
        assert c.get("/debug/config").json()["sim"]["enabled"] is True


def test_sim_interrupt_cuts_the_stream_and_is_retryable(gateway_factory):
    gw = gateway_factory(SIM_INTERRUPT_RATE="1")
    fake_llama.FAKE["tokens"] = ["t "] * 60   # >= max_tokens (50), so the stream is always long enough to cut
    with httpx.Client(base_url=gw.url, timeout=20) as c:
        with c.stream("POST", "/v1/chat", json=v1_body(stream=True), headers=KEY) as r:
            events = parse_sse(r.iter_lines())
    errors = [e for e in events if e["type"] == "error"]
    assert errors and errors[0]["kind"] == "interrupted" and errors[0]["retryable"] is True
    assert sum(e["type"] == "delta" for e in events) < 50                   # cut before the last token


def test_sim_interrupt_rate_holds_for_short_answers(gateway_factory):
    """Real answers often stop long before max_tokens. With SIM_INTERRUPT_RATE=1 every one
    must still be cut (the windows-branch bug: a cut point past the answer's end never fired,
    so the real rate was far below the configured one)."""
    gw = gateway_factory(SIM_INTERRUPT_RATE="1")
    fake_llama.FAKE["tokens"] = ["Hi", "!"]                                  # 2 tokens, max_tokens 50
    with httpx.Client(base_url=gw.url, timeout=20) as c:
        codes = [c.post("/v1/chat", json=v1_body(), headers=KEY).status_code for _ in range(10)]
    assert codes == [502] * 10


def test_sim_delays_slow_the_answer(gateway_factory):
    gw = gateway_factory(SIM_FIRST_TOKEN_DELAY_MS="300", SIM_TOKEN_DELAY_MS="100")
    with httpx.Client(base_url=gw.url, timeout=20) as c:
        t0 = time.monotonic()
        data = c.post("/v1/chat", json=v1_body(), headers=KEY).json()
    assert data["ttft_ms"] >= 350 and time.monotonic() - t0 >= 0.6          # 300 + 3 x 100 ms


def test_sim_is_refused_inside_ecs(monkeypatch):
    import httpx as _h
    import pytest
    from app.state import build_state
    from claude_common.config import Settings
    monkeypatch.setenv("ECS_CONTAINER_METADATA_URI_V4", "http://169.254.170.2/v4/x")
    monkeypatch.setenv("AUTH_MODE", "cognito")
    monkeypatch.setenv("SIM_TOKEN_DELAY_MS", "50")
    with pytest.raises(RuntimeError, match="SIM_"):
        build_state(Settings(), _h.AsyncClient())
