"""Every container's environment on AWS, built in ONE place from the deploy context.

The CDK stack passes these dicts to the task definitions, and tests/test_preflight.py starts
the real gateway with exactly the same values (Settings + build_state), so a setting that
only works locally (AUTH_MODE=local, SIM_*, a missing secret, slots that disagree with
llama) fails in `make test`, not after a 20-minute deploy.

Pure Python, no aws_cdk import: values may be CDK tokens (strings) at synth time.
"""
import json
from typing import Dict

NAMESPACE = "mcc.local"                 # Cloud Map private DNS: inference.mcc.local, gateway.mcc.local
INFERENCE_PORT = 8080
GATEWAY_PORT = 8000

# SPEC defaults; every one can be overridden with `cdk deploy -c name=value`. The first
# group keeps the course's names, so `scripts/break_scenarios.py deploy` works unchanged.
DEFAULTS: Dict[str, str] = {
    "inference_cpu": "4096",          # Fargate CPU units (4096 = 4 vCPU)
    "inference_memory": "8192",       # MiB: model 1.3 GB + KV cache + prompt cache (1 GiB)
    "inference_count": "1",
    "inference_slots": "4",           # llama-server --parallel
    "inference_ctx": "16384",         # TOTAL --ctx-size, split across slots (course default: 8192)
    "inference_threads": "4",         # = vCPU
    "gateway_cpu": "512",
    "gateway_memory": "1024",
    "gateway_count": "1",             # admission control lives in ONE process: keep 1
    "inference_read_timeout_s": "60",
    "safety_mode": "off",
    "enable_thinking": "false",
    "alb_idle_timeout_s": "300",      # Break C: -c alb_idle_timeout_s=15
    "health_grace_s": "240",
    # ours
    "inference_arch": "arm64",        # arm64 (Graviton) | amd64
    "worker_cpu": "256",
    "worker_memory": "512",
    "search": "true",                 # OpenSearch domain for chat search
    "self_signup": "true",            # Cognito self sign-up with an email code
    "v1_auth": "oauth",               # graded stack: OAuth only, "really authenticate" (2026-12-17; was oauth,open)
    "loadtest_token_hours": "24",     # Cognito M2M access-token lifetime (max 24): TA tokens last through class
    "v1_open_cidrs": "",              # optional allowlist for keyless /v1/chat
    "v1_queue_timeout_s": "60",       # Fargate is slow: let /v1 wait for a slot this long
    "gateway_min_healthy_percent": "100",   # 100/200 = no downtime; 2 gateways for ~1 min per deploy
    "gateway_env": "{}",              # JSON of extra gateway settings, e.g. '{"LIMIT_RPM":"10"}'
    "model_bucket": "",               # required for deploy: where `make seed` put the GGUF
    "model_key": "models/Qwen3.5-2B-Q4_K_M.gguf",
    "cognito_domain": "",             # prefix for the OAuth token URL; default derived from the stack
    "table_name": "",                 # recovery only: use this existing (PITR-restored) table
    "background_model": "false",      # true: a small llama-server for titles and summaries (+~$0.04/h)
    "background_model_key": "models/Qwen3.5-0.8B-Q4_K_M.gguf",
    "background_cpu": "1024",
    "background_memory": "2048",
    "background_slots": "2",
    "waf": "true",                    # per-IP rate limit on /v1/* at the ALB (~$6/month)
    "waf_limit_per_5min": "3000",     # 10 req/s sustained from one IP: a heavy live load test reaches our
                                      # admission control (429 + Retry-After) instead of the WAF; a flood does not
    "night_schedule": "",             # e.g. "05:00-13:00" (UTC): llama-server at 0 tasks in between. Off by
                                      # default so a grader testing at night never meets a sleeping model
}

# settings that must never reach a deployed task (refused by the gateway in ECS anyway)
LOCAL_ONLY = ("AUTH_MODE=local", "SIM_FIRST_TOKEN_DELAY_MS", "SIM_TOKEN_DELAY_MS", "SIM_INTERRUPT_RATE",
              "SIM_UNAVAILABLE_RATE", "DYNAMODB_ENDPOINT", "SQS_ENDPOINT", "API_KEYS", "OAUTH_CLIENTS")


def ctx_per_slot(ctx: Dict[str, str]) -> int:
    slots, total = int(ctx["inference_slots"]), int(ctx["inference_ctx"])
    if slots < 1 or total // slots < 1024:
        raise ValueError("inference_ctx / inference_slots must leave at least 1024 tokens per slot")
    return total // slots


def inference_env(ctx: Dict[str, str]) -> Dict[str, str]:
    return {
        "MODEL_PATH": "/models/model.gguf",
        "LLAMA_PORT": str(INFERENCE_PORT),
        "LLAMA_PARALLEL": ctx["inference_slots"],
        "LLAMA_CTX": ctx["inference_ctx"],
        "LLAMA_THREADS": ctx["inference_threads"],
        # host-RAM prompt cache: more conversations keep their cached start, so a returning chat
        # only prefills its new tokens (prefill is the bottleneck on AWS). Fits the 8 GB task:
        # model 1.3 GB + KV + buffers ~1.5 GB + 3 GB cache
        "LLAMA_CACHE_RAM": "3072",
        # thinking is chosen per request by the gateway (ENABLE_THINKING), not here
    }


# Tuned from the first AWS measurements (2026-12-15, Fargate 4 vCPU Graviton3, 4 slots; see
# docs/AWS_DEPLOY_LOG.md): decode 25.5 tok/s alone, 51 tok/s aggregate (~3,080 output tokens/min,
# ~15.6 answers/min of 200 tokens), prefill only ~80 tok/s (~4,800 fresh input tokens/min).
# A limit should not promise one user more than the whole cluster can do. `-c gateway_env=` wins.
AWS_TUNED: Dict[str, str] = {
    "LIMIT_OTPM": "3000",             # was 8000: more than the cluster produces per minute
    "LIMIT_RPM": "10",                # was 20: the cluster finishes ~15.6 answers per minute
    "LIMIT_ITPM": "8000",             # was 40000: prefill capacity ~4,800 tokens/min; cached tokens are refunded
    "QUEUE_TIMEOUT_S": "40",          # was 20: the 8th in the queue waits ~31 s at full load
    "KNOWLEDGE_MAX_TOKENS": "500",    # was 800: each 100 passage tokens add ~1.2 s to the first token
    "CHAT_PROMPT_MAX_TOKENS": "2500", # was the whole slot (3,456): worst-case first token ~45 s -> ~30 s
}


def small_inference_env(ctx: Dict[str, str]) -> Dict[str, str]:
    """The small background model: short jobs (titles <= 16 tokens, summaries <= 256)."""
    return {"MODEL_PATH": "/models/model.gguf", "LLAMA_PORT": str(INFERENCE_PORT),
            "LLAMA_PARALLEL": ctx["background_slots"], "LLAMA_CTX": str(4096 * int(ctx["background_slots"])),
            "LLAMA_THREADS": "1", "LLAMA_CACHE_RAM": "256", "LLAMA_N_PREDICT": "256"}


def gateway_env(ctx: Dict[str, str], *, region: str, table: str, queue_url: str, title_queue_url: str,
                user_pool_id: str, web_client_id: str, machine_client_id: str, search_endpoint: str) -> Dict[str, str]:
    env = {
        "INFERENCE_URL": "http://inference.{}:{}".format(NAMESPACE, INFERENCE_PORT),
        # slots and the per-slot window come from the SAME keys that configure llama-server
        "INFERENCE_SLOTS": ctx["inference_slots"],
        "CTX_PER_SLOT": str(ctx_per_slot(ctx)),
        "INTER_TOKEN_TIMEOUT_S": ctx["inference_read_timeout_s"],
        "ENABLE_THINKING": ctx["enable_thinking"],
        "SAFETY_MODE": ctx["safety_mode"],
        "AUTH_MODE": "cognito",
        "COGNITO_REGION": region,
        "COGNITO_USER_POOL_ID": user_pool_id,
        "COGNITO_CLIENT_ID": web_client_id,
        "V1_AUTH": ctx["v1_auth"],
        "V1_OPEN_CIDRS": ctx["v1_open_cidrs"],
        "OAUTH_CLIENT_IDS": machine_client_id,
        "TRUST_X_FORWARDED_FOR": "true",          # behind the ALB: the last X-Forwarded-For hop is the client
        "V1_QUEUE_TIMEOUT_S": ctx["v1_queue_timeout_s"],
        "TABLE_NAME": table,
        "QUEUE_URL": queue_url,
        "TITLE_QUEUE_URL": title_queue_url,
        "SEARCH_URL": "https://" + search_endpoint if search_endpoint else "",
        "SEARCH_SIGV4": "true",
        "EMIT_EMF": "true",
        "DEBUG_OPEN": "true",                     # the course notebook's /debug checks
        # longer than the ALB idle timeout (else: random 502s), shorter than the ECS stop timeout
        "UVICORN_KEEP_ALIVE_S": str(int(ctx["alb_idle_timeout_s"]) + 10),
        "UVICORN_GRACEFUL_S": "100",
        **AWS_TUNED,
    }
    if ctx.get("background_model") == "true":
        env["BACKGROUND_INFERENCE_URL"] = "http://inference-small.{}:{}".format(NAMESPACE, INFERENCE_PORT)
        env["BACKGROUND_SLOTS"] = ctx["background_slots"]
    extra = json.loads(ctx.get("gateway_env") or "{}")
    bad = [k for k in extra if any(k == x.split("=")[0] for x in LOCAL_ONLY)]
    if bad:
        raise ValueError("gateway_env may not set local-only settings: " + ", ".join(bad))
    env.update({str(k): str(v) for k, v in extra.items()})
    return env


def worker_env(*, table: str, queue_url: str, title_queue_url: str, search_endpoint: str,
               ctx: Dict[str, str] = None) -> Dict[str, str]:
    env = {
        "GATEWAY_URL": "http://gateway.{}:{}".format(NAMESPACE, GATEWAY_PORT),
        "TABLE_NAME": table,
        "QUEUE_URL": queue_url,
        "TITLE_QUEUE_URL": title_queue_url,
        "SEARCH_URL": "https://" + search_endpoint if search_endpoint else "",
        "SEARCH_SIGV4": "true",
    }
    if ctx:   # the summarizer finds the same window boundary as the gateway
        env["CTX_PER_SLOT"] = str(ctx_per_slot(ctx))
        env["CHAT_PROMPT_MAX_TOKENS"] = AWS_TUNED["CHAT_PROMPT_MAX_TOKENS"]
        extra = json.loads(ctx.get("gateway_env") or "{}")
        for key in ("DEFAULT_MAX_TOKENS", "SUMMARIES_ENABLED", "SUMMARY_MAX_TOKENS", "CHAT_PROMPT_MAX_TOKENS"):
            if key in extra:
                env[key] = str(extra[key])
    return env


# names of the values that come from Secrets Manager (never plain environment variables)
GATEWAY_SECRETS = ("INTERNAL_TOKEN", "ORIGIN_VERIFY_SECRET")
WORKER_SECRETS = ("INTERNAL_TOKEN",)
