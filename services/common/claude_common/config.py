"""All runtime settings, read once from the environment.

Every value is a SPEC decision; docker-compose.yml and cdk/stack.py set them, and
the README explains each one.
"""
import os
from dataclasses import dataclass, field


def _env(name: str, default: str) -> str:
    # an empty value counts as unset, so docker-compose can pass "${LIMIT_RPM:-}" and the
    # defaults below stay the single source of truth
    value = os.environ.get(name)
    return default if value is None or value.strip() == "" else value.strip()


def _int(name: str, default: int) -> int:
    return int(_env(name, str(default)))


def _float(name: str, default: float) -> float:
    return float(_env(name, str(default)))


def _bool(name: str, default: bool) -> bool:
    return _env(name, "true" if default else "false").lower() in ("1", "true", "yes", "on")


DEFAULT_SYSTEM_PROMPT = (
    "You are Mini Claude, a helpful, honest and concise assistant. "
    "Answer in Markdown. Use fenced code blocks with a language tag for code."
)


@dataclass
class Settings:
    # llama-server (only llm_client.py talks to it)
    inference_url: str = field(default_factory=lambda: _env("INFERENCE_URL", "http://localhost:8080"))
    # optional small model (Qwen3.5-0.8B) for titles and summaries: they never take a main slot
    background_inference_url: str = field(default_factory=lambda: _env("BACKGROUND_INFERENCE_URL", ""))
    background_slots: int = field(default_factory=lambda: _int("BACKGROUND_SLOTS", 2))
    slots: int = field(default_factory=lambda: _int("INFERENCE_SLOTS", 4))
    ctx_per_slot: int = field(default_factory=lambda: _int("CTX_PER_SLOT", 4096))
    connect_timeout_s: float = field(default_factory=lambda: _float("CONNECT_TIMEOUT_S", 2.0))
    first_token_timeout_s: float = field(default_factory=lambda: _float("FIRST_TOKEN_TIMEOUT_S", 120.0))
    inter_token_timeout_s: float = field(default_factory=lambda: _float("INTER_TOKEN_TIMEOUT_S", 60.0))
    enable_thinking: bool = field(default_factory=lambda: _bool("ENABLE_THINKING", False))
    temperature: float = field(default_factory=lambda: _float("TEMPERATURE", 0.7))
    system_prompt: str = field(default_factory=lambda: _env("SYSTEM_PROMPT", DEFAULT_SYSTEM_PROMPT))

    # admission control
    max_queue: int = field(default_factory=lambda: _int("MAX_QUEUE", 8))
    admission_deadline: bool = field(default_factory=lambda: _bool("ADMISSION_DEADLINE", True))
    queue_timeout_s: float = field(default_factory=lambda: _float("QUEUE_TIMEOUT_S", 20.0))
    v1_queue_timeout_s: float = field(default_factory=lambda: _float("V1_QUEUE_TIMEOUT_S", 10.0))
    # CloudFront gives up on an origin after 60 s without a byte (its origin read timeout), and a
    # queued /v1 request sends nothing until it has a slot: through CloudFront, wait at most this long,
    # so the client gets our 429 + Retry-After instead of CloudFront's 504
    cloudfront_queue_timeout_s: float = field(default_factory=lambda: _float("CLOUDFRONT_QUEUE_TIMEOUT_S", 45.0))
    long_prompt_tokens: int = field(default_factory=lambda: _int("LONG_PROMPT_TOKENS", 1500))
    long_prompt_lanes: int = field(default_factory=lambda: _int("LONG_PROMPT_LANES", 1))
    default_max_tokens: int = field(default_factory=lambda: _int("DEFAULT_MAX_TOKENS", 512))
    # chat UI only: cap on the prompt one message carries (0 = the whole slot). AWS sets 2500:
    # prefill there is ~80 tok/s, so a full 3,456-token window costs ~45 s before the first token
    chat_prompt_max_tokens: int = field(default_factory=lambda: _int("CHAT_PROMPT_MAX_TOKENS", 0))
    max_tokens_cap: int = field(default_factory=lambda: _int("MAX_TOKENS_CAP", 1024))
    # projects: instructions share the 4,096-token slot with history, so they are capped
    project_instructions_max_tokens: int = field(default_factory=lambda: _int("PROJECT_INSTRUCTIONS_MAX_TOKENS", 500))
    max_projects: int = field(default_factory=lambda: _int("MAX_PROJECTS", 50))
    # project knowledge (uploaded text files, searched per message)
    knowledge_max_file_kb: int = field(default_factory=lambda: _int("KNOWLEDGE_MAX_FILE_KB", 512))
    knowledge_max_project_kb: int = field(default_factory=lambda: _int("KNOWLEDGE_MAX_PROJECT_KB", 2048))
    knowledge_max_files: int = field(default_factory=lambda: _int("KNOWLEDGE_MAX_FILES", 20))
    knowledge_max_tokens: int = field(default_factory=lambda: _int("KNOWLEDGE_MAX_TOKENS", 800))
    knowledge_top_k: int = field(default_factory=lambda: _int("KNOWLEDGE_TOP_K", 3))
    ping_interval_s: float = field(default_factory=lambda: _float("PING_INTERVAL_S", 15.0))
    # a dropped chat stream keeps generating this long, so the client can reconnect (0 = cancel at once)
    stream_resume_grace_s: float = field(default_factory=lambda: _float("STREAM_RESUME_GRACE_S", 10.0))
    switches_poll_s: float = field(default_factory=lambda: _float("SWITCHES_POLL_S", 10.0))       # runtime switches
    brownout_max_tokens: int = field(default_factory=lambda: _int("BROWNOUT_MAX_TOKENS", 256))
    brownout_auto: bool = field(default_factory=lambda: _bool("BROWNOUT_AUTO", True))       # step down as the queue fills
    brownout_prompt_tokens: int = field(default_factory=lambda: _int("BROWNOUT_PROMPT_TOKENS", 1500))
    json_heartbeat_s: float = field(default_factory=lambda: _float("JSON_HEARTBEAT_S", 5.0))

    # per-principal limits (token buckets, DynamoDB)
    limits_enabled: bool = field(default_factory=lambda: _bool("LIMITS_ENABLED", True))
    rpm: float = field(default_factory=lambda: _float("LIMIT_RPM", 20))
    otpm: float = field(default_factory=lambda: _float("LIMIT_OTPM", 8000))
    itpm: float = field(default_factory=lambda: _float("LIMIT_ITPM", 40000))
    # /v1/chat principals (API keys: load tests): admission control, not per-key limits,
    # should be what a collapse test measures, so these default higher
    v1_rpm: float = field(default_factory=lambda: _float("LIMIT_V1_RPM", 600))
    v1_otpm: float = field(default_factory=lambda: _float("LIMIT_V1_OTPM", 200000))
    v1_itpm: float = field(default_factory=lambda: _float("LIMIT_V1_ITPM", 1000000))
    # chat UI users only (never /v1/chat): a budget per 5-hour window, like Claude's usage limits
    quota_enabled: bool = field(default_factory=lambda: _bool("QUOTA_ENABLED", True))
    quota_window_h: float = field(default_factory=lambda: _float("QUOTA_WINDOW_H", 5))
    quota_output_tokens: int = field(default_factory=lambda: _int("QUOTA_OUTPUT_TOKENS", 60000))   # 0 = no cap
    quota_messages: int = field(default_factory=lambda: _int("QUOTA_MESSAGES", 200))               # 0 = no cap
    lease_ttl_s: int = field(default_factory=lambda: _int("LEASE_TTL_S", 60))
    lease_renew_s: float = field(default_factory=lambda: _float("LEASE_RENEW_S", 20))
    max_concurrent_per_user: int = field(default_factory=lambda: _int("MAX_CONCURRENT_PER_USER", 1))

    # auth
    auth_mode: str = field(default_factory=lambda: _env("AUTH_MODE", "local"))   # local | cognito
    local_key_bits: int = field(default_factory=lambda: _int("LOCAL_KEY_BITS", 2048))
    cognito_region: str = field(default_factory=lambda: _env("COGNITO_REGION", "us-east-1"))
    cognito_pool_id: str = field(default_factory=lambda: _env("COGNITO_USER_POOL_ID", ""))
    cognito_client_id: str = field(default_factory=lambda: _env("COGNITO_CLIENT_ID", ""))
    api_keys: str = field(default_factory=lambda: _env("API_KEYS", ""))          # "key:principal,key2:p2" or JSON
    internal_token: str = field(default_factory=lambda: _env("INTERNAL_TOKEN", "dev-internal-token"))
    origin_verify: str = field(default_factory=lambda: _env("ORIGIN_VERIFY_SECRET", ""))
    # /v1/chat (course load tests): which credentials are accepted, comma-separated:
    #   key    x-api-key header (API_KEYS)
    #   oauth  Authorization: Bearer <access token> from the OAuth2 client-credentials
    #          grant (local: POST /oauth2/token; AWS: the Cognito domain's /oauth2/token)
    #   open   no credential needed (the course's keyless curl / Artillery files), still
    #          behind admission control and the shared "open" rate-limit bucket
    v1_auth: str = field(default_factory=lambda: _env("V1_AUTH", "key,oauth"))
    v1_open_cidrs: str = field(default_factory=lambda: _env("V1_OPEN_CIDRS", ""))      # "" = anyone
    trust_forwarded_for: bool = field(default_factory=lambda: _bool("TRUST_X_FORWARDED_FOR", False))
    oauth_clients: str = field(default_factory=lambda: _env("OAUTH_CLIENTS", ""))      # local: "id:secret,..."
    oauth_client_ids: str = field(default_factory=lambda: _env("OAUTH_CLIENT_IDS", ""))  # cognito: allowed M2M clients
    oauth_scope: str = field(default_factory=lambda: _env("OAUTH_SCOPE", "mini-claude/chat"))
    oauth_token_ttl_s: int = field(default_factory=lambda: _int("OAUTH_TOKEN_TTL_S", 3600))

    # storage, events, search
    aws_region: str = field(default_factory=lambda: _env("AWS_REGION", _env("AWS_DEFAULT_REGION", "us-east-1")))
    dynamodb_endpoint: str = field(default_factory=lambda: _env("DYNAMODB_ENDPOINT", ""))
    table_name: str = field(default_factory=lambda: _env("TABLE_NAME", "claude-clone"))
    sqs_endpoint: str = field(default_factory=lambda: _env("SQS_ENDPOINT", ""))
    queue_url: str = field(default_factory=lambda: _env("QUEUE_URL", ""))
    queue_name: str = field(default_factory=lambda: _env("QUEUE_NAME", "claude-clone-events"))
    title_queue_url: str = field(default_factory=lambda: _env("TITLE_QUEUE_URL", ""))
    title_queue_name: str = field(default_factory=lambda: _env("TITLE_QUEUE_NAME", "claude-clone-titles"))
    search_url: str = field(default_factory=lambda: _env("SEARCH_URL", ""))      # empty = search off
    search_sigv4: bool = field(default_factory=lambda: _bool("SEARCH_SIGV4", False))

    # safety (Strategy; course Break D)
    safety_mode: str = field(default_factory=lambda: _env("SAFETY_MODE", "off"))  # off | input | input_output | normalized
    demo_secret_in_prompt: bool = field(default_factory=lambda: _bool("DEMO_SECRET_IN_PROMPT", False))
    safety_secret: str = field(default_factory=lambda: _env("SAFETY_SECRET", "BLUEFALCON42"))

    # observability
    emit_emf: bool = field(default_factory=lambda: _bool("EMIT_EMF", False))
    metric_namespace: str = field(default_factory=lambda: _env("METRIC_NAMESPACE", "INFO7375/ClaudeClone"))
    stall_s: float = field(default_factory=lambda: _float("STALL_S", 120))     # busy slots, no tokens: stalled
    metrics_poll_s: float = field(default_factory=lambda: _float("METRICS_POLL_S", 2.0))
    expose_debug: bool = field(default_factory=lambda: _bool("EXPOSE_DEBUG", True))
    # /debug/slots|metrics|config without a credential (the course notebook curls them);
    # slot output is reduced to id / n_ctx / is_processing, so no prompt text leaks
    debug_open: bool = field(default_factory=lambda: _bool("DEBUG_OPEN", True))

    # AWS simulation ("poison pill"): faults injected in the thin client so a fast laptop
    # behaves like a slow, flaky Fargate task. All 0 = off. Refused inside ECS.
    sim_first_token_delay_ms: float = field(default_factory=lambda: _float("SIM_FIRST_TOKEN_DELAY_MS", 0))
    sim_token_delay_ms: float = field(default_factory=lambda: _float("SIM_TOKEN_DELAY_MS", 0))
    sim_interrupt_rate: float = field(default_factory=lambda: _float("SIM_INTERRUPT_RATE", 0))
    sim_unavailable_rate: float = field(default_factory=lambda: _float("SIM_UNAVAILABLE_RATE", 0))

    # worker
    gateway_url: str = field(default_factory=lambda: _env("GATEWAY_URL", "http://localhost:8000"))
    title_max_tokens: int = field(default_factory=lambda: _int("TITLE_MAX_TOKENS", 16))
    # conversation summarizer: when a chat no longer fits, the worker summarizes what fell out
    summaries_enabled: bool = field(default_factory=lambda: _bool("SUMMARIES_ENABLED", True))
    summary_max_tokens: int = field(default_factory=lambda: _int("SUMMARY_MAX_TOKENS", 200))
    summary_input_tokens: int = field(default_factory=lambda: _int("SUMMARY_INPUT_TOKENS", 1800))
    summary_min_new: int = field(default_factory=lambda: _int("SUMMARY_MIN_NEW", 6))
    max_open_jobs: int = field(default_factory=lambda: _int("MAX_OPEN_JOBS", 20))        # per /v1 principal
    outbox_stale_s: float = field(default_factory=lambda: _float("OUTBOX_STALE_S", 300))     # re-publish after
    outbox_max_attempts: int = field(default_factory=lambda: _int("OUTBOX_MAX_ATTEMPTS", 5))
    sweep_interval_s: float = field(default_factory=lambda: _float("SWEEP_INTERVAL_S", 60))


def methods(raw: str) -> set:
    return {m.strip().lower() for m in (raw or "").split(",") if m.strip()}


def running_in_ecs() -> bool:
    return bool(os.environ.get("ECS_CONTAINER_METADATA_URI_V4") or os.environ.get("ECS_CONTAINER_METADATA_URI"))
