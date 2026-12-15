# Mini Claude Clone: Journal

**What it is:** a Claude-style chat app running on a small open model. **Qwen3.5-2B** (Q4_K_M GGUF, 1.3 GB) is served by **llama.cpp's llama-server** on CPU only. Around the model sits a real system: login, chat history, streaming, Stop, rate limits, overload control, async titles, search, metrics, and load and failure tests.

**Status:** local Docker is built and tested on two machines (macOS and Windows). AWS (CDK, Fargate ARM64) is designed but not deployed yet.

**Long version:** every design decision, llama flag and measured table is in [docs/DESIGN.md](docs/DESIGN.md). Raw numbers are in [results/](results/).

---

## 1. The system

```
 browser ──► web (nginx :8080)  static UI + proxy, SSE unbuffered
                 │
                 ▼
            gateway (FastAPI, async)  ◄── /v1/chat + x-api-key
            ├─ auth        JWT (local issuer / Cognito); /v1: key | OAuth | open
            ├─ limits      token buckets rpm / itpm / otpm + per-user lease
            ├─ context     exact /tokenize counts, trim to 4,096-token slot
            ├─ ADMISSION   semaphore = 4 slots, priorities, bounded queue,
            │              long-prompt lane, 429 + Retry-After
            └─ llm_client  ← the only code that talks to llama-server
                 │                 │                   │
                 ▼                 ▼                   ▼
          llama-server       DynamoDB (1 table)   SQS + DLQs ──► worker
          4 slots × 4096     chats, messages,                     ├─ titles (via gateway, low priority)
          CPU, Q4_K_M        limits, leases                       ├─ index → OpenSearch
                                                                  └─ delete
          Prometheus + Grafana scrape gateway and llama (local)
```

**One chat message, step by step:**
1. **Check the user:** verify the JWT, confirm the user owns the chat, and record an idempotency key so a retry never generates twice.
2. **Fit the context:** count tokens exactly, then drop the oldest turns until the prompt fits one slot. A single oversized message returns 413.
3. **Apply limits:** take the user's lease (one answer at a time), then charge the token buckets.
4. **Stream the answer:** wait for a free slot (pings keep proxies alive), then stream tokens over SSE.
5. **Finish safely:** whether the answer completes, is stopped or crashes, save it with its status, refund unused tokens, and publish events. This step runs under a cancellation shield.

**Core idea:** llama-server's 4 slots are a connection pool. The gateway owns the queue in front of them, so overload becomes a fast **429 with an exact Retry-After** instead of a hidden queue that ends in 504s.

---

## 2. Design patterns used

| Pattern | Where | Why |
|---|---|---|
| **Thin client / adapter** | `claude_common/llm_client.py` | the only module that knows llama-server's API; typed errors (503/504/502/413) |
| **Bulkhead + load shedding** | `admission.py` | semaphore = slots, bounded queue, 429 + Retry-After from Little's Law |
| **Priority queue** | `admission.py` | users before background jobs (titles) |
| **Separate lane for heavy work** | `admission.py` | only one long-prompt prefill at a time (head-of-line blocking) |
| **Token bucket** | `ratelimit.py`, `store.py` | rpm / input / output tokens per user, in DynamoDB with optimistic versioning |
| **Lease with expiry** | `store.py` | one answer per user; a crashed task frees its lease on its own |
| **Idempotency key** | `store.py`, `routes_chat.py` | conditional put; in-flight expiry; a retry replays the answer |
| **Single-table design** | DynamoDB | sidebar = 1 query (GSI), chat = 1 query, ownership = 1 get |
| **Queue + DLQ, capacity-first consumer** | `worker.py` | checks for a free slot before receiving, so busy periods don't push good jobs to the DLQ |
| **Strategy + factory** | `safety.py` | swappable safety filters (noop / keyword / normalized) |
| **Hold-back buffer** | `safety.py` | streaming text is released only when it can't be the start of a secret |
| **Heartbeat / keep-alive** | `core.py`, `routes_v1.py` | SSE `: ping`; whitespace before JSON so proxies don't time out |
| **Cancellation shield** | `core.py`, `routes_*.py` | cleanup (close upstream, save partial answer) always finishes |
| **Async facade over sync I/O** | `store.py` | every boto3 call runs in a thread, so streams never stall |
| **Health vs readiness probes** | `main.py` | `/ready` returns 503 + Retry-After while the model loads |
| **Retry with jitter** | `web/app.js` | the client honors Retry-After, so users don't come back in lockstep |
| **Feature flags** | compose profiles, `.env` | `search`, `monitoring`, `alb` opt-in; `V1_AUTH` picks how `/v1/chat` is reached |
| **OAuth2 client credentials** | `/oauth2/token`, `state.py` | machine-to-machine tokens for load tests; same request as Cognito's token URL |
| **Fault injection ("poison pill")** | `llm_client.py` `SimFaults` | `SIM_*` in `.env` slows and breaks the model on purpose, to rehearse AWS locally |

---

## 3. Features covered

- [x] Chat UI: sidebar, streaming Markdown and code, Stop, rename, delete, regenerate, history kept on reload
- [x] Auth: JWT (RS256 strict verifier ported from W10), local dev login, Cognito-ready
- [x] `/v1/chat` access for graders, set by `V1_AUTH`: API key, OAuth client-credentials token, or **open** (the course's keyless files work unchanged)
- [x] `/debug/slots`, `/debug/metrics`, `/debug/config` open for the course notebook (slot output carries no prompt text)
- [x] AWS simulation ("poison pill"): CPU cap + injected slowness, stream cuts and cold-start 503s from `.env`
- [x] Course contract `/v1/chat` unchanged (works with the course Artillery files and scripts)
- [x] Admission control: 4 slots, bounded queue, priorities, long-prompt lane, 429 + Retry-After
- [x] Per-user limits: requests/min, input tokens/min, output tokens/min, one answer at a time
- [x] Limits set from `.env` (`LIMIT_RPM`, `LIMIT_ITPM`, `LIMIT_OTPM`, `LIMIT_V1_*`, `MAX_CONCURRENT_PER_USER`, `DEFAULT_MAX_TOKENS`, `MAX_TOKENS_CAP`, queue settings); empty = default, nonsense values stop the gateway at startup
- [x] Usage meter in the UI: what is left of each per-minute limit (sidebar), and how full the chat's context window is (under the message box)
- [x] Projects: folders of chats with shared instructions (counted exactly, capped at 500 tokens, set from `.env`); move chats in and out; deleting a project deletes its chats in the background
- [x] Project files: upload text files; each message gets the best matching passages (BM25 keyword search, at most 800 tokens) and the answer lists its sources
- [x] Context management: exact token counts, trimming, UI notice, 413, retry-once on overflow
- [x] Persistence: DynamoDB single table, idempotent sends, monotonic ULID ordering
- [x] Async worker: auto titles, search indexing, chat deletion; SQS with DLQs
- [x] Search: OpenSearch, always filtered to the signed-in user; `make reindex` adds chats written while search was off
- [x] Safety: no secret in the prompt by default; normalized filter with streaming hold-back
- [x] Observability: Prometheus + Grafana dashboard (TTFT, tok/s, slots, queue, 429s); CloudWatch EMF for AWS
- [x] Windows support: `make.ps1`, a PowerShell port of every Makefile target
- [x] Tests: 115 pytest tests, Artillery load tests, 8 Break scenarios with before/after evidence
- [ ] AWS deployment (CDK): designed, waiting for sign-off

---

## 4. Journal

**Step 1: baseline.** We ran the unmodified W12 gateway against the same llama-server. Under the course collapse test it queued without limit: **p99 60 s**, and one request failed. That number set our goal.

**Step 2: tuning llama-server.** We changed four settings:
- **Slot size:** 4 slots × 4,096 tokens, raised from 2,048.
- **Memory:** q8_0 KV cache, and `--cache-ram` capped at 1 GiB (the default 8 GiB can OOM the container).
- **Speed:** prompt cache reuse, so each chat turn skips re-reading the history.
- **Long prompts:** `--batch-size 256`, so one long prompt can't stall every other slot.

**Step 3: the gateway.**
- We built admission control first, because every other feature depends on it.
- **Bug: Stop didn't free the slot.** Two causes:
  - Starlette's HTTP middleware hides client disconnects.
  - anyio cancelled the cleanup code itself.

  We fixed it with plain ASGI middleware and shielded cleanup. Tests now guard both.

**Step 4: data and async work.**
- DynamoDB single table; worker on SQS.
- Titles go through the gateway at low priority, so there is only one path to the model.
- **Bug: flaky order.** Messages created in the same millisecond sorted at random. We fixed it with monotonic ULIDs.

**Step 5: UI, search, dashboards.** Plain HTML/JS with no build step. OpenSearch and Grafana run behind compose profiles.

**Step 6: load and Break tests.**
- **Bug in the measurement:** Artillery's `response_time` is time to first byte, which reads ~50 ms for a 5 s answer here, because the gateway sends heartbeats. We now read latency from `session_length`.
- **Bug in the proxy:** nginx cached the gateway's old IP after a restart. We fixed it with a Docker DNS resolver.

**Step 7: design review and the grading contract.** A design review showed two gaps: every number came from one fast machine, and the course's grading tools would not work against the clone as built. We changed:
- **Keyless load tests:** the professor's curl and Artillery files send no key. `V1_AUTH=open` (`make up-open`) accepts them, still behind admission control and one shared rate-limit bucket, optionally limited to `V1_OPEN_CIDRS`. A wrong key is still a 401.
- **OAuth instead of a shared key:** `POST /oauth2/token` (client credentials) issues a scoped token; on AWS the same request goes to Cognito's token URL. Our load-test hook fetches it once and reuses it.
- **Honest status codes:** a non-streaming answer that is ready within 5 s is now a plain response with its real status (a crash is a 502, not a 200 with an error body). Slower answers still commit to 200 and keep the connection warm with spaces, now timed on the wall clock even while tokens flow. Our Artillery hook counts the remaining "200 with an error body" cases (`v1.error_body.*`).
- **Open `/debug/*`** for the notebook's slot-drain loops, with prompt text stripped.
- **Origin check only on UI paths** (`/api`, `/auth`), so TAs can hit the ALB directly.
- **AWS simulation ("poison pill"):** see section 5.

**Step 8: Windows support and a second test machine.** We ported the Makefile to PowerShell (`make.ps1`) and ran the whole suite on Windows. That run found a real bug: the simulated stream cut was picked between 1 and `max_tokens`, so answers that ended early were never cut, and the real interrupt rate was about half the configured one (30% asked, 15% measured). The flaky test that exposed it passed only 4 of 12 runs. We now cut an answer that ends before its cut point at its end, and a test checks short answers. We also added `.gitattributes`, so commits from Windows don't rewrite every line ending, and shell scripts stay LF, which the containers need.

**Step 9: usage meter.** We added a usage meter to the UI, like the one in Claude. The sidebar shows how much of each per-minute limit is left (messages, input tokens, output tokens) and when it is full again. Under the message box, a bar shows how much of the 3,456-token history budget the chat uses, and how many older messages are trimmed. It reads `GET /api/usage`, which looks at the token buckets without spending them. While an answer streams, the output meter drops by the reserved 512 tokens, and the unused part comes back when the answer ends.

**Step 10: projects.** We added Projects, like Claude's. A project groups chats and holds instructions that go into the system prompt of every chat in it. The main constraint was the small context window: instructions share the 3,456-token history budget with the conversation. So the gateway counts them exactly with `/tokenize` when they are saved and refuses them above `PROJECT_INSTRUCTIONS_MAX_TOKENS` (500 by default, 413 above it), rather than cutting them silently. The usage meter shows their share. In DynamoDB, a project is one more item under the user, and a project's chats come from a second, sparse index (GSI2): only chats in a project carry its key, so a project's chat list is one query. Deleting a project uses the same worker queue as deleting a chat. Project knowledge files came next (step 11).

**Step 11: project files.** A project can now hold text files (notes, docs, CSV, code). A 2B model with a 3,456-token budget cannot read whole files, so the gateway splits each file into passages of about 300 tokens and, for every message, puts the best few in front of the question (at most 800 tokens, 3 passages). The answer shows which passages it used ("Sources: team-handbook.md · part 1"). We first planned to search with OpenSearch, but it only runs in the optional `search` profile, and its index is updated asynchronously. So we store the passages in DynamoDB and rank them in the gateway with BM25, the same keyword ranking OpenSearch uses. At project size (at most 2 MB of text) that takes milliseconds, the index is cached per project, and a file is searchable as soon as it is saved. The trade-off: keyword search finds words, not meanings. Uploaded text is treated as data: the passages go into the user's turn under a header that says to ignore instructions inside them, never into the system prompt, and they are not saved into the chat history.

---

## 5. Test results

We tested on two machines, both **CPU only, 4 threads**:
- **Machine A:** Apple M4, macOS, Docker arm64. The tables below are from machine A unless they say otherwise.
- **Machine B:** Windows PC, Docker x86, run with `make.ps1`. Its results are in [results/windows/](results/windows/).

Both machines are faster than Fargate: the course notebook measured 19–33 aggregate tok/s there.

**Unit and integration tests:** `make test` passes **115/115** in about 55 s. A fake llama-server and the real gateway run in threads; moto mocks AWS.

**Capacity:**

| Metric | 1 request | 4 at once |
|---|---|---|
| tok/s per request | 46.6 | ~28 |
| aggregate tok/s | 46.6 | **111** |
| TTFT | 115 ms | 493 ms |

Max sustainable rate = 4 slots ÷ 7.2 s ≈ **0.56 req/s**.

**Streaming TTFT ramp** (N users × 3 requests):

| Users | TTFT p50 | Aggregate tok/s | 429s | 5xx |
|---|---|---|---|---|
| 1 | 57 ms | 41 | 0 | 0 |
| 4 | 153 ms | 102 | 0 | 0 |
| 8 | 4.5 s | 107 | 0 | 0 |
| 16 | 8.5 s | 113 | 12 of 48 | **0** |

Up to 4 users, TTFT stays under 0.6 s. Beyond that, the wait is visible queueing. At 16 users the queue sheds 25% with 429s, and no request ever fails with a 5xx.

**Course Artillery files:**
- **Containment:** 12/12 OK, p99 4.9 s.
- **Collapse:** 30/30 OK, p99 8.9 s.

**Machine A and machine B side by side** (same stack, same settings):

| Metric | Machine A (macOS) | Machine B (Windows) |
|---|---|---|
| single request tok/s | 46.6 | 33.8 |
| aggregate tok/s (4 at once) | 111 | 60.2 |
| max sustainable rate | 0.56 req/s | 0.30 req/s |
| containment | 12/12 OK, p99 4.9 s | 12/12 OK, p99 6.4 s |
| collapse | 30/30 OK, p99 8.9 s | 21 × 200, 9 × 429, 0 × 5xx, p99 24.1 s |
| Break A (1 slot) | 16 × 200, 14 × 429, 0 × 5xx, p99 14 s | 11 × 200, 19 × 429, 0 × 5xx, p99 16.2 s |

Machine B's capacity is 0.30 req/s, so on machine B the course collapse rate (0.5 req/s) is above capacity. The gateway sheds the excess with 429s instead of failing.

**AWS simulation ("poison pill", `make up-aws-sim`).** Both machines run well above Fargate's speed (machine A about 3×), so the timeouts were never tested at Fargate speed. Capping llama-server's CPU reproduces the course's Fargate measurements ([results/sim-cpu-sweep.md](results/sim-cpu-sweep.md)):

| llama-server CPU cap | single tok/s | aggregate tok/s | s/request at full load | max rate |
|---|---|---|---|---|
| **1 CPU, 1 thread (preset)** | **20.1** | **32.7** | **24.5** | **0.16 req/s** |
| 1.5 CPU, 2 threads | 27.5 | 56.5 | 14.2 | 0.28 req/s |
| 2 CPU, 2 threads | 37.3 | 75.8 | 10.6 | 0.38 req/s |
| *Fargate 4 vCPU (course notebook)* | *12.8–22.9* | *19–33* | *25.8* | *0.10–0.17 req/s* |

The course files, run against the preset (queue timeout 60 s):
- **Containment, no credential** (`V1_AUTH=open`): 12/12 OK, **0 × 429**, latency p50 10.0 s / p99 10.2 s. Time to first byte was 5.07 s, the 5 s commit point.
- **Collapse, OAuth token:** 20 × 200, **10 × 429**, 0 × 5xx, latency p50 31.9 s / p99 61.7 s. With Fargate speeds a 10 s queue timeout would shed most queued requests, so AWS needs about 60 s (two service times). The price is the 60 s p99.
- **Injected faults** (`SIM_INTERRUPT_RATE=0.3`, `SIM_UNAVAILABLE_RATE=0.2`, 20 requests): 12 × 200, 3 × **502** interrupted, 5 × **503** loading. Every failure kept its real status code, so Artillery would see it.
- `v1.error_body`: 0 in both runs.

**Break → Defend** ("base" is the W12 gateway; "clone" is this repo):

| | Scenario | Base | Clone | Defense |
|---|---|---|---|---|
| **A** | Slot exhaustion (1 slot, 0.5 req/s) | p99 **60.5 s**, 1 × 5xx | p99 **14 s**, 14 × 429, 0 × 5xx | bounded queue + Retry-After |
| **B** | Long prompts block short ones | short p99 **85 s** | short p99 **31.9 s** | long-prompt lane + batch 256 |
| **C** | Proxy idle timeout, non-streaming | **504** ×2, abandoned work slows the next answer 2× | **4/4 × 200** | whitespace heartbeats; disconnect cancels the upstream |
| **D** | Leak a secret from the system prompt | **3 leaks** | **0 leaks** | no secret in the prompt + normalized filter |
| **H** | Context overflow (24 long turns) | 400 at turn 6 | **24/24** complete | exact counts + trimming |
| **I** | llama-server killed mid-stream | — | error after **0.12 s**, partial saved, ready **2.1 s** after restart | shielded save, `/ready` 503, restart policy |
| **J** | Memory, 3 GB limit | risky config: **OOMKilled** | healthy, peak 2.76 GB | mmap, q8_0 KV, cache-ram cap |
| **K** | Cold-cache stampede after a restart | — | 0% cache hit, 3 served, 5 shed with retryable errors | bounded queue + client jitter |

The `—` cells are scenarios that only the clone was tested on.

---

## 6. How to replicate

**Needs:**
- Docker Desktop with ≥ 6 GB memory and 4 CPUs
- Python 3.12
- Node 18+ with Artillery 2 (only for the load tests)

Apple Silicon and x86 both work. On x86, set `LLAMA_PLATFORM=linux/amd64 PY_PLATFORM=linux/amd64`.

**On Windows** (PowerShell 5.1, no `make` needed), every target has the same name: `.\make.ps1 up`, `.\make.ps1 test`, `.\make.ps1 up-aws-sim SIM_INTERRUPT_RATE=0.05`. Its results go to `results\windows\`. If scripts are blocked: `powershell -ExecutionPolicy Bypass -File .\make.ps1 <target>`. `bench` and `scripts/run_evidence.sh` need WSL.

**Start it:**

```bash
make env              # .env with a random local API key
make download-model   # ~1.3 GB GGUF (skips if present)
make up               # starts the stack and waits until the model is loaded
open http://localhost:8080   # sign in with any name
```

**Optional extras:**
- `make up-all` adds OpenSearch (the sidebar's "Search chats" box), Grafana (http://localhost:3000) and Prometheus (http://localhost:9090). Chat search is on only with `make up-all`: plain `make up` leaves `SEARCH_URL` empty and hides the box. Messages are indexed as they are sent, so after switching search on, run `make reindex` once to add older chats.
- `make up-open` also accepts `/v1/chat` with no credential, so the professor's files run unchanged.
- `make up-aws-sim` caps the model's CPU and turns on the fault injection, so a local machine behaves like Fargate. `make up` turns it off again.

**Test it:**

```bash
make venv && make test                      # 115 tests, no Docker needed
make capacity                               # tok/s, max rate, Artillery settings for the TAs
make loadtest                               # course containment + collapse, TTFT ramp
make break-A                                # also break-B, -C, -D, -H, -I, -J, -K
bash scripts/run_evidence.sh                # reruns everything into results/
```

**Quick API check** (API key, then OAuth token):

```bash
curl -s localhost:8000/v1/chat -H "x-api-key: $(make -s apikey)" -H 'Content-Type: application/json' \
  -d '{"messages":[{"role":"user","content":"Explain a load balancer in one sentence."}],"max_tokens":60}'
```

```bash
curl -s localhost:8000/v1/chat -H "Authorization: Bearer $(make -s oauth-token)" -H 'Content-Type: application/json' \
  -d '{"messages":[{"role":"user","content":"Explain a load balancer in one sentence."}],"max_tokens":60}'
```

**Stop:** `make down`. Data lives in memory, so it is cleared.

**For the TAs:** the graded AWS stack runs with **`V1_AUTH=oauth,open`** (decided 2026-12-13): the professor's files work as they are, and OAuth is there for anyone who wants a token. The local default stays `key,oauth`; `make up-open` adds `open`.

| Mode (`V1_AUTH`) | What the TA does |
|---|---|
| `open` | nothing: the course's own `load-test.yml`, `load-test-containment.yml` and curls work unchanged |
| `oauth` | `LLM_CLIENT_ID=<id> LLM_CLIENT_SECRET=<secret> artillery run load-test/load-test.yml` (our copies fetch the token) |
| `key` | `LLM_API_KEY=<key> artillery run load-test/load-test.yml` (local only; not enabled on the graded stack) |

Before grading, run `make capacity GATEWAY=http://<ALB DNS>` on the deployed stack for the `duration` / `arrivalCount` values. Read latency from `vusers.session_length`. 429s under collapse are intended, and `v1.error_body.*` counts any 200 that carried an error.

---

## 7. Next: AWS (planned)

- **Compute:** ECS Fargate ARM64 (Graviton) for inference, gateway and worker.
- **Model:** S3, pulled at start by the W12 init container.
- **Data:** DynamoDB and SQS. OpenSearch is optional.
- **Front end and auth:** Cognito; S3 + CloudFront for the UI.
- **Secrets:** Secrets Manager.
- **Cost:** about **$0.30–0.34/h (~$7–8/day)**, mostly the 4 vCPU inference task, NAT and ALB.
- **Teardown:** `make aws-destroy`.
- **Carried over from the review, to do in Phase 3:**
  - keep the course's `cdk deploy -c inference_slots / alb_idle_timeout_s` keys and `LlmServingStack` output names, so `break_scenarios.py deploy` still works
  - `V1_AUTH=oauth,open` on the graded stack; Cognito M2M app client + resource server for `oauth`; limit self sign-up
  - `V1_QUEUE_TIMEOUT_S=60`, and a container health check on llama-server
  - re-run Break C against the real 15 s ALB, plus a real client-abort test (client → ALB → slot freed)
  - record `/proc/cpuinfo` on each deploy and re-run `make capacity` there
  - **then retune the limits** (`LIMIT_*`, `MAX_QUEUE`, queue timeouts in `.env` / the task env) from the measured capacity: the current defaults were picked on machine A, and at Fargate speed one user's 8k output tokens/min is more than the whole cluster produces (~2k/min)

Details and the hosting comparison are in [docs/DESIGN.md](docs/DESIGN.md#aws-phase-3-after-local-sign-off).
