# Measurement 2026-12-16T2352Z

Rows for docs/AWS_DEPLOY_LOG.md (fill in the step numbers):

| | 2026-12-16T2352Z | CPU sample | `make aws-measure` | **Graviton4 (Neoverse V2)**, SVE |
| | 2026-12-16T2352Z | Capacity | `make aws-measure` | one at a time 29.2 tok/s; 4 at once 60.1 aggregate; max 0.301 req/s; TA: collapse 60 s / 55, containment 240 s / 24 |
| | 2026-12-16T2352Z | Prefill | `make aws-measure` | **94 tok/s** (4522 uncached prompt tokens in 47.93 s, llama-server's counters) |
| | 2026-12-16T2352Z | Smoke test | `make aws-measure` | 18 passed, 0 failed |
| | 2026-12-16T2352Z | containment | `make aws-measure` | 24 × 200, 0 × 429, 0 × 5xx, p50 / p99 7261 / 7557 ms |
| | 2026-12-16T2352Z | collapse | `make aws-measure` | 26 × 200, 29 × 429, 0 × 5xx, p50 / p99 211 / 43928 ms |
