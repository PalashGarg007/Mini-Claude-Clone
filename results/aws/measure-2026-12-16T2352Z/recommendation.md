## Recommendation (2026-12-16T2352Z)

CPU: **Graviton4 (Neoverse V2)**; max rate 0.301 req/s, aggregate 60.1 tok/s, prefill 94 tok/s

| Setting | Now | Recommended |
|---|---|---|
| `LIMIT_OTPM` | 3000 | 3500 ← |
| `LIMIT_RPM` | 10 | 12 ← |
| `LIMIT_ITPM` | 8000 | 9000 ← |
| `QUEUE_TIMEOUT_S` | 40 | 35 ← |
| `CHAT_PROMPT_MAX_TOKENS` | 2500 | 2750 ← |
| `KNOWLEDGE_MAX_TOKENS` | 500 | 600 ← |

TA settings: `load-test.yml` duration 60 arrivalCount **55**; `load-test-containment.yml` duration 240 arrivalCount **24**

Apply: `.venv/bin/python scripts/aws_recommend.py --apply` (edits `AWS_TUNED`), review, `make aws-deploy`; or one-off: `make aws-deploy GATEWAY_ENV='{"LIMIT_OTPM": "3500", "LIMIT_RPM": "12", "LIMIT_ITPM": "9000", "QUEUE_TIMEOUT_S": "35", "CHAT_PROMPT_MAX_TOKENS": "2750", "KNOWLEDGE_MAX_TOKENS": "600"}'`
