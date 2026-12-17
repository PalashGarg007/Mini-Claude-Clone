"""Revised plan B, after the first AWS measurements (2026-12-16).

  B0  prefill: a cap on the chat prompt (CHAT_PROMPT_MAX_TOKENS), shared with the summarizer
  B1  token-aware cost model in admission control + deadline admission (429 wait_too_long)
  B2  automatic brownout ladder (chat UI only)
  B3  prefill/queue split in metrics, a stalled-llama detector, request ids end to end
  B5  aws_recommend (limits + TA numbers from a measurement) and aws_measure's parsers
  (B4 is CDK: cdk/tests/test_stack.py)
"""
import asyncio
import json
import os
import shutil
import sys
import time
from types import SimpleNamespace

import httpx
import pytest

import fake_llama
from claude_common.admission import USER, Admission, Rejected
from claude_common.context import history_budget, plan_context
from claude_common.metrics import Emf
from conftest import API_KEY, login, wait_until
from test_gateway import _send

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "scripts"))
ROOT = os.path.join(os.path.dirname(__file__), "..")


# ---------------------------------------------------------------------- B0 prompt cap
def test_prompt_cap_shrinks_the_window():
    assert history_budget(4096, 512) == 3456
    assert history_budget(4096, 512, prompt_cap=2500) == 2500
    assert history_budget(4096, 512, prompt_cap=9999) == 3456                   # never above the slot
    history = [{"role": "user" if i % 2 == 0 else "assistant", "content": "m", "tokens": 200} for i in range(20)]
    full = plan_context("s", 50, history, {"role": "user", "content": "q"}, 10, 512, 4096)
    capped = plan_context("s", 50, history, {"role": "user", "content": "q"}, 10, 512, 4096, prompt_cap=1500)
    assert capped.prompt_tokens <= 1500 < full.prompt_tokens and capped.dropped > full.dropped


def test_gateway_and_usage_respect_the_cap(gateway_factory, aws):
    gw = gateway_factory(CHAT_PROMPT_MAX_TOKENS=1200)
    with httpx.Client(base_url=gw.url, timeout=20) as c:
        h = login(c, "capped")
        chat = c.post("/api/chats", json={}, headers=h).json()
        for i in range(30):
            aws["store"]._put_message(chat["chat_id"], "user" if i % 2 == 0 else "assistant", "m {}".format(i), 150)
        code, events = _send(c, h, chat["chat_id"], "next")
        meta = next(e for e in events if e["type"] == "meta")
        assert code == 200 and meta["budget"] == 1200 and meta["prompt_tokens"] <= 1200
        ctx = c.get("/api/usage", params={"chat_id": chat["chat_id"]}, headers=h).json()["context"]
        assert ctx["budget"] == 1200


# ---------------------------------------------------------------------- B1 cost model + deadline
def test_cost_model_learns_prefill_decode_and_cache():
    a = Admission(slots=4, max_queue=8)
    for _ in range(30):     # 2,000 uncached tokens read in 25 s (80 tok/s); 200 tokens in 15 s
        a.observe(prompt_tokens=2400, cached_tokens=400, prefill_s=25.0, output_tokens=200, decode_s=15.0)
    assert abs(a.prefill_tps - 80) < 2 and abs(a.decode_tps - 13.3) < 0.5 and abs(a.cache_ratio - 0.167) < 0.02
    long_prompt, short_prompt = a.estimate(3000, 512), a.estimate(100, 512)
    assert long_prompt > short_prompt + 25                                        # prefill dominates on AWS
    a.observe(prompt_tokens=10, cached_tokens=0, prefill_s=0.01, output_tokens=2, decode_s=0.01)
    assert abs(a.prefill_tps - 80) < 2                                            # tiny samples are ignored


async def test_deadline_admission_refuses_hopeless_waits():
    a = Admission(slots=1, max_queue=8)
    a.observe(2000, 0, 25.0, 200, 15.0)                                           # one sample: model is on
    holder = await a.acquire(USER, est_s=60.0, timeout=5)                         # a slot busy for ~60 s
    with pytest.raises(Rejected) as exc:
        a.check(USER, est_s=10.0, deadline_s=20.0)                                # ~60 s wait > 20 s timeout
    assert exc.value.reason == "wait_too_long" and exc.value.retry_after >= 30
    a.check(USER, est_s=10.0, deadline_s=120.0)                                   # a patient caller may wait
    assert a.retry_after() >= 50                                                  # token-aware, not 20 s/4
    a.release(holder)
    a.check(USER, est_s=10.0, deadline_s=1.0)                                     # a free slot: no wait at all


def test_deadline_off_keeps_the_old_behaviour():
    a = Admission(slots=1, max_queue=8, deadline=False)
    a.observe(2000, 0, 25.0, 200, 15.0)
    a.in_use = 1
    a.check(USER, est_s=10.0, deadline_s=0.1)                                     # no refusal


def test_debug_config_shows_the_learned_model(client):
    client.post("/v1/chat", json={"messages": [{"role": "user", "content": "hi"}], "max_tokens": 5},
                headers={"x-api-key": API_KEY})
    snap = client.get("/debug/config", headers={"x-api-key": API_KEY}).json()["admission"]
    for key in ("prefill_tok_s", "decode_tok_s", "cache_ratio", "expected_wait_s", "observations"):
        assert key in snap
    assert snap["observations"] >= 1


# ---------------------------------------------------------------------- B2 brownout ladder
def _st(free, queued, max_queue=8, auto=True, switch=False):
    return SimpleNamespace(switches={"brownout": switch}, s=SimpleNamespace(brownout_auto=auto),
                           admission=SimpleNamespace(free_slots=free, queued_user=queued, max_queue=max_queue))


def test_brownout_levels_follow_queue_pressure():
    from app.guards import brownout_level
    assert brownout_level(_st(free=1, queued=0)) == 0
    assert brownout_level(_st(free=0, queued=0)) == 1
    assert brownout_level(_st(free=0, queued=2)) == 2
    assert brownout_level(_st(free=0, queued=4)) == 3
    assert brownout_level(_st(free=0, queued=6)) == 4
    assert brownout_level(_st(free=0, queued=6, auto=False)) == 0
    assert brownout_level(_st(free=1, queued=0, switch=True)) == 4


def test_brownout_effects_on_a_chat_answer(client, aws, monkeypatch):
    import app.routes_chat as rc
    h = login(client, "brownie")
    p = client.post("/api/projects", json={"name": "P"}, headers=h).json()
    client.post("/api/projects/{}/files".format(p["project_id"]), headers=h,
                json={"name": "f.md", "content": "The Zorblax stew needs cardamom."})
    chat = client.post("/api/chats", json={"project_id": p["project_id"]}, headers=h).json()
    for i in range(30):
        aws["store"]._put_message(chat["chat_id"], "user" if i % 2 == 0 else "assistant", "m {}".format(i), 150)
    monkeypatch.setattr(rc, "brownout_level", lambda st: 3)
    code, events = _send(client, h, chat["chat_id"], "Zorblax stew ingredient?", max_tokens=1000)
    meta = next(e for e in events if e["type"] == "meta")
    assert code == 200 and meta["brownout"] == 3 and meta["sources"] == []        # no file passages
    assert meta["budget"] == 1500                                                 # shorter history
    assert fake_llama.OBS["requests"][-1]["max_tokens"] == 1000                   # answers not cut yet
    monkeypatch.setattr(rc, "brownout_level", lambda st: 4)
    _send(client, h, chat["chat_id"], "again", max_tokens=1000)
    assert fake_llama.OBS["requests"][-1]["max_tokens"] == 256                    # level 4: shorter answers


# ---------------------------------------------------------------------- B3 observability
def test_request_id_is_returned_and_reaches_the_events(client, aws):
    h = login(client, "traced")
    r = client.get("/ready", headers={"x-request-id": "trace-abc-123456"})
    assert r.headers["x-request-id"] == "trace-abc-123456"
    assert len(client.get("/ready", headers={"x-request-id": "bad id!"}).headers["x-request-id"]) == 26   # replaced
    chat = client.post("/api/chats", json={}, headers=h).json()
    _send(client, h, chat["chat_id"], "hello")
    msgs = aws["sqs"].receive_message(QueueUrl=aws["queue_url"], MaxNumberOfMessages=10).get("Messages", [])
    bodies = [json.loads(m["Body"]) for m in msgs]
    assert bodies and all(b.get("request_id") for b in bodies)


def test_prefill_and_prompt_tokens_go_to_emf(capsys):
    from app.core import Stats
    from app.guards import record
    st = SimpleNamespace(emf=Emf(True, "Test"))
    stats = Stats(queue_ms=2000.0, ttft_ms=27000.0, total_ms=40000.0, output_tokens=200, prompt_tokens=2400,
                  cached_tokens=400, tokens_per_second=15.0)
    record(st, "chat", stats, "ok")
    doc = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert doc["PrefillMs"] == 25000.0 and doc["PrefillTokensPerSecond"] == 80.0 and doc["PromptTokens"] == 2400


def test_stalled_llama_is_detected(gateway_factory):
    gw = gateway_factory(STALL_S="0.5")
    fake_llama.FAKE.update(tokens=["x "] * 200, token_s=0.05, tokens_predicted=1234)   # counter never moves
    with httpx.Client(base_url=gw.url, timeout=20) as c:
        def stream():
            with c.stream("POST", "/v1/chat", json={"messages": [{"role": "user", "content": "go"}],
                                                    "max_tokens": 200, "stream": True},
                          headers={"x-api-key": API_KEY}) as r:
                for _ in r.iter_lines():
                    pass
        import threading
        t = threading.Thread(target=stream)
        t.start()
        assert wait_until(lambda: c.get("/debug/config", headers={"x-api-key": API_KEY}).json()["llama_stalled"], 6)
        t.join(20)
        assert wait_until(lambda: not c.get("/debug/config", headers={"x-api-key": API_KEY}).json()["llama_stalled"], 6)


# ---------------------------------------------------------------------- B5 recommend + measure parsers
FIRST_ROUND = {"when": "2026-12-15", "cpu_part": "0xd40", "prefill_tps": 80,
               "capacity": {"single_tps": 25.51, "aggregate_tps": 51.3, "seconds_per_request_full": 15.59,
                            "max_rate": 0.2565}}


def test_recommend_reproduces_the_hand_tuned_values():
    from aws_recommend import recommend
    rec = recommend(FIRST_ROUND)
    assert rec["settings"] == {"LIMIT_OTPM": "3000", "LIMIT_RPM": "10", "LIMIT_ITPM": "8000", "QUEUE_TIMEOUT_S": "40",
                               "CHAT_PROMPT_MAX_TOKENS": "2500", "KNOWLEDGE_MAX_TOKENS": "500"}
    assert rec["ta"] == {"collapse": {"duration": 60, "arrivalCount": 47},
                         "containment": {"duration": 240, "arrivalCount": 20}}
    assert rec["cpu"].startswith("Graviton3") and rec["warnings"] == []
    sys.path.insert(0, os.path.join(ROOT, "cdk"))
    import task_env
    assert {k: task_env.AWS_TUNED[k] for k in rec["settings"]} == rec["settings"]     # what is deployed today


def test_recommend_warns_about_hardware_and_failures():
    from aws_recommend import recommend
    slower = dict(FIRST_ROUND, cpu_part="0xd0c", capacity=dict(FIRST_ROUND["capacity"], max_rate=0.18),
                  loadtest={"containment": {"429": 2, "5xx": 0, "errors": 0}, "collapse": {"5xx": 3}},
                  smoke={"failed": 1})
    rec = recommend(slower, previous=FIRST_ROUND)
    text = " ".join(rec["warnings"])
    assert "Graviton3 (Neoverse V1) -> Graviton2" in text and "capacity dropped" in text
    assert "containment was not clean" in text and "collapse produced 3 x 5xx" in text and "smoke test" in text
    assert int(rec["settings"]["LIMIT_RPM"]) < 10                                      # slower cluster, lower limit


def test_apply_rewrites_only_the_values(tmp_path):
    from aws_recommend import apply_tuned
    copy = tmp_path / "task_env.py"
    shutil.copy(os.path.join(ROOT, "cdk", "task_env.py"), copy)
    before = copy.read_text()
    changed = apply_tuned(str(copy), {"LIMIT_RPM": "7", "LIMIT_OTPM": "3000"})
    after = copy.read_text()
    assert changed == [("LIMIT_RPM", "10", "7")]
    assert '"LIMIT_RPM": "7",' in after and after.count("\n") == before.count("\n")


def test_measure_parsers():
    from aws_measure import parse_loadtest_md, parse_prom, parse_smoke, ta_numbers
    md = open(os.path.join(ROOT, "results", "aws", "loadtest-v2.md")).read()
    rows = parse_loadtest_md(md)
    assert rows["containment"]["200"] == 20 and rows["collapse"]["429"] == 23 and rows["collapse"]["5xx"] == 0
    assert parse_prom("llamacpp:prompt_tokens_total 6277\nllamacpp:prompt_seconds_total 32.5\n",
                      ("llamacpp:prompt_tokens_total", "llamacpp:prompt_seconds_total")) == {
        "llamacpp:prompt_tokens_total": 6277.0, "llamacpp:prompt_seconds_total": 32.5}
    assert parse_smoke("...\n17 passed, 0 failed, 0 skipped\n") == {"passed": 17, "failed": 0, "skipped": 0}
    assert ta_numbers(0.2565) == {"collapse": [60, 47], "containment": [240, 20]}


# ---------------------------------------------------------------------- load-test risks (pre-class check)
def test_v1_through_cloudfront_gets_our_429_before_cloudfronts_504(gateway_factory):
    """CloudFront drops an origin after 60 s of silence; a /v1 request that came through it (it carries
    the origin-verify secret) waits at most CLOUDFRONT_QUEUE_TIMEOUT_S, so it ends as our 429."""
    import threading
    gw = gateway_factory(INFERENCE_SLOTS=1, MAX_QUEUE=4, V1_QUEUE_TIMEOUT_S=3, CLOUDFRONT_QUEUE_TIMEOUT_S=0.6,
                         ORIGIN_VERIFY_SECRET="cf-secret-123", ADMISSION_DEADLINE="false")
    fake_llama.FAKE.update(tokens=["x "] * 200, token_s=0.05)                     # the one slot stays busy ~10 s
    body = {"messages": [{"role": "user", "content": "hi"}], "max_tokens": 5}
    with httpx.Client(base_url=gw.url, timeout=30) as c:
        hog = threading.Thread(target=lambda: c.post("/v1/chat", json=dict(body, max_tokens=200), headers={"x-api-key": API_KEY}))
        hog.start()
        assert wait_until(lambda: fake_llama.OBS["inflight"] == 1, 5)
        t0 = time.time()
        r = c.post("/v1/chat", json=body, headers={"x-api-key": API_KEY, "x-origin-verify": "cf-secret-123"})
        via_cf = time.time() - t0
        t0 = time.time()
        r2 = c.post("/v1/chat", json=body, headers={"x-api-key": API_KEY})
        direct = time.time() - t0
        assert r.status_code == 429 and r2.status_code == 429
        assert via_cf < 2.0 <= direct                                              # 0.6 s cap vs the 3 s timeout
        r3 = c.post("/v1/chat", json=body, headers={"x-api-key": API_KEY, "x-origin-verify": "wrong"})
        assert r3.status_code == 429                                               # a wrong secret is just "direct"
        hog.join(30)


# ---------------------------------------------------------------------- TA hand-off (scripts/ta_handoff.py)
def test_ta_handoff_refuses_a_localhost_measurement():
    from ta_handoff import check_target, parse_target
    text = "Target: http://localhost:8000  slots: 4  max_tokens: 200\n\nWarming up..."
    assert parse_target(text) == "http://localhost:8000"
    with pytest.raises(SystemExit):
        check_target(text, "my-alb.us-east-1.elb.amazonaws.com")
    check_target("Target: http://my-alb.us-east-1.elb.amazonaws.com  slots: 4", "my-alb.us-east-1.elb.amazonaws.com")


def test_ta_handoff_specs_collapse_above_and_containment_below_capacity():
    from ta_handoff import specs
    for rate in (0.26, 0.301, 0.155):
        s = specs(rate)
        assert s["collapse"]["rate"] > 2.5 * rate                 # clearly collapses
        assert s["containment"]["rate"] < rate / 2.5               # well below
    s = specs(0.301)
    assert (s["collapse"]["duration"], s["collapse"]["arrivalCount"]) == (60, 55)
    assert (s["containment"]["duration"], s["containment"]["arrivalCount"]) == (240, 24)


def test_ta_handoff_markdown_has_all_six_items():
    from ta_handoff import markdown
    md = markdown("my-alb.elb.amazonaws.com", 4, "CPU, no GPU", "Target: http://my-alb.elb.amazonaws.com\n...",
                  0.26, auth=None, team="A, B", check={"status": 200, "seconds": 8.1, "output_tokens": 200})
    for needle in ("1. **Public URL:** `http://my-alb.elb.amazonaws.com`", "2. **Slots:** 4", "Target: http://my-alb",
                   "`arrivalCount: 47`", "`arrivalCount: 20`", "5. **Credentials:** Not needed", "6. **Team:** A, B",
                   "HTTP 200"):
        assert needle in md


def test_ta_handoff_oauth_credentials_in_the_file_masked_on_screen():
    from ta_handoff import markdown, mask
    auth = {"token": "eyJTOKENVALUE123", "expires": "2026-12-18 20:00 UTC", "hours": 24, "scope": "mini-claude/chat",
            "token_url": "https://x.auth.us-east-1.amazoncognito.com/oauth2/token", "client_id": "cid123",
            "client_secret": "SECRETVALUE456"}
    md = markdown("alb", 4, "CPU", "Target: http://alb", 0.3, auth=auth, team="A",
                  check={"status": 200, "seconds": 7.0, "output_tokens": 200, "keyless": 401})
    assert "`Authorization`, value `Bearer eyJTOKENVALUE123`" in md and "SECRETVALUE456" in md
    assert "2026-12-18 20:00 UTC" in md and "without a token got HTTP 401" in md and "with the token above" in md
    shown = mask(md, auth)
    assert "eyJTOKENVALUE123" not in shown and "SECRETVALUE456" not in shown and "cid123" in shown
