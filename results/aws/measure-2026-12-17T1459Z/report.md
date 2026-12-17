# Measurement 2026-12-17T1459Z

Rows for docs/AWS_DEPLOY_LOG.md (fill in the step numbers):

| | 2026-12-17T1459Z | CPU sample | `make aws-measure` | **Graviton4 (Neoverse V2)**, SVE |
| | 2026-12-17T1459Z | Capacity | `make aws-measure` | one at a time 24.8 tok/s; 4 at once 58.2 aggregate; max 0.292 req/s; TA: collapse 60 s / 53, containment 240 s / 23 |
| | 2026-12-17T1459Z | Prefill | `make aws-measure` | **91 tok/s** (4554 uncached prompt tokens in 50.08 s, llama-server's counters) |
| | 2026-12-17T1459Z | Smoke test | `make aws-measure` | 18 passed, 0 failed |
| | 2026-12-17T1459Z | containment | `make aws-measure` | 23 × 200, 0 × 429, 0 × 5xx, p50 / p99 8352 / 8521 ms |
| | 2026-12-17T1459Z | collapse | `make aws-measure` | 25 × 200, 28 × 429, 0 × 5xx, p50 / p99 228 / 44815 ms |
