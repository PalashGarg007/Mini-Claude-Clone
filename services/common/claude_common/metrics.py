"""Metrics, two sinks:

  Prometheus (local, scraped from GET /metrics; Grafana dashboard provisioned)
  CloudWatch Embedded Metric Format (AWS; JSON log lines, no SDK calls), kept from
  the W12 base so the existing dashboard idea carries over.
"""
import json
import time

from prometheus_client import Counter, Gauge, Histogram

TTFT_BUCKETS = (0.1, 0.25, 0.5, 1, 2, 4, 8, 15, 30, 60, 120)
TOTAL_BUCKETS = (0.5, 1, 2, 4, 8, 15, 30, 45, 60, 90, 120, 180, 300)

REQUESTS = Counter("mcc_requests_total", "Generation requests by route and outcome", ["route", "outcome"])
TTFT = Histogram("mcc_ttft_seconds", "Time to first token (queue + prefill)", ["route"], buckets=TTFT_BUCKETS)
QUEUE_WAIT = Histogram("mcc_queue_wait_seconds", "Time waiting for a slot in admission control", ["route"], buckets=TTFT_BUCKETS)
TOTAL = Histogram("mcc_request_seconds", "Total generation time", ["route"], buckets=TOTAL_BUCKETS)
OUTPUT_TOKENS = Counter("mcc_output_tokens_total", "Generated tokens", ["route"])
PROMPT_TOKENS = Counter("mcc_prompt_tokens_total", "Prompt tokens sent to the model", ["route"])
CACHED_TOKENS = Counter("mcc_cached_prompt_tokens_total", "Prompt tokens served from llama-server's KV cache", ["route"])
TOKENS_PER_SECOND = Histogram("mcc_tokens_per_second", "Per-request decode speed", ["route"],
                              buckets=(1, 2, 4, 6, 8, 10, 15, 20, 30, 40, 60, 100))
REJECTIONS = Counter("mcc_rejections_total", "Requests refused before generation", ["reason"])
ADMISSION_IN_USE = Gauge("mcc_admission_slots_in_use", "Slots held by admitted requests")
ADMISSION_QUEUED = Gauge("mcc_admission_queued", "Requests waiting for a slot", ["priority"])
LLAMA_PROCESSING = Gauge("mcc_llama_requests_processing", "llama-server requests_processing (slots busy)")
LLAMA_DEFERRED = Gauge("mcc_llama_requests_deferred", "llama-server requests_deferred (its own queue)")
LLAMA_UP = Gauge("mcc_llama_up", "1 if llama-server /health is 200")
LLAMA_STALLED = Gauge("mcc_llama_stalled", "1 if slots are busy but llama-server produced no tokens for STALL_S")
PREFILL = Histogram("mcc_prefill_seconds", "Time from slot granted to first token (prompt reading)", ["route"],
                    buckets=TTFT_BUCKETS)
BROWNOUT_LEVEL = Gauge("mcc_brownout_level", "Brownout step of the last chat request (0 normal .. 4 shortest answers)")
CONTEXT_DROPPED = Counter("mcc_context_dropped_messages_total", "Old messages trimmed to fit the context window")

UNITS = {"TTFTms": "Milliseconds", "TotalMs": "Milliseconds", "QueueWaitMs": "Milliseconds",
         "OutputTokens": "Count", "OutputTokensPerSecond": "Count/Second", "SlotsBusy": "Count",
         "RequestsQueued": "Count", "AdmissionQueued": "Count", "Rejections": "Count",
         "UpstreamErrors": "Count", "SafetyBlocks": "Count", "CachedPromptTokens": "Count",
         "PromptTokens": "Count", "PrefillMs": "Milliseconds", "PrefillTokensPerSecond": "Count/Second",
         "BrownoutLevel": "None", "LlamaStalled": "Count"}


class Emf:
    def __init__(self, enabled: bool, namespace: str, service: str = "gateway"):
        self.enabled = enabled
        self.namespace = namespace
        self.service = service

    def emit(self, **values):
        values = {k: v for k, v in values.items() if v is not None}
        if not self.enabled or not values:
            return
        doc = {"_aws": {"Timestamp": int(time.time() * 1000), "CloudWatchMetrics": [{
            "Namespace": self.namespace, "Dimensions": [["Service"]],
            "Metrics": [{"Name": k, "Unit": UNITS.get(k, "None")} for k in values]}]},
            "Service": self.service}
        doc.update(values)
        print(json.dumps(doc), flush=True)
