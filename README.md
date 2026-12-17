# Mini Claude Clone: Journal

**What it is:** a Claude-style chat app running on a small open model. **Qwen3.5-2B** (Q4_K_M GGUF, 1.3 GB) is served by **llama.cpp's llama-server** on CPU only. Around the model sits a real system: login, chat history, streaming, Stop, rate limits, overload control, async titles, search, metrics, and load and failure tests.

**Status:** local Docker is built and tested on two machines (macOS and Windows), each with a full before/after evidence run. AWS (CDK, Fargate ARM64) was deployed, measured and tuned on 2026-12-15, then torn down to stop billing; `make aws-deploy` brings it back.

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
- [x] Usage meter in the UI: what is left of each per-minute limit and of the 5-hour window (sidebar), and how full the chat's context window is (under the message box)
- [x] 5-hour usage window per chat-UI user (messages and output tokens, like Claude's usage limits) plus a daily usage ledger; `/v1/chat` is never limited by it
- [x] Runtime switches without a deploy: read-only maintenance, pause background jobs, keyless `/v1/chat` on/off, brownout, a UI banner (`make switch`)
- [x] Robustness: gateway and llama-server drain on shutdown (deploys don't cut answers), outbox + sweeper for events that must not be lost, search outages retried instead of dead-lettered, long chats read only the window that fits
- [x] Async jobs: `POST /v1/jobs` queues a request, `GET /v1/jobs/{id}` returns the result; run at background priority, so jobs soak up idle capacity and never make an interactive user wait
- [x] Resumable streams: a dropped connection keeps the answer generating for 10 s; the UI reconnects and continues where it stopped (an explicit Stop still cancels at once)
- [x] Conversation summarizer: when a chat no longer fits the context window, the worker folds the trimmed turns into a running summary that the model gets instead (shown in the chat, labeled as automatic)
- [x] Optional small background model (Qwen3.5-0.8B): titles and summaries never take a main-model slot; falls back to the main model if it is down (`make up-small`, `-c background_model=true`)
- [x] Export: one chat as Markdown or JSON, or the whole account (chats, projects, file text) as one JSON file
- [x] Recovery: DynamoDB point-in-time recovery (any second of the last 35 days) with a restore path (`-c table_name=<restored>`)
- [x] Prefill-aware admission (plan B): a learned cost model (prefill and decode speed, cache hit ratio) gives token-aware Retry-After and refuses at once (429 `wait_too_long`) a request that would only wait and time out; an automatic brownout ladder (no file passages → shorter history → shorter answers) before refusing anyone; a 2,500-token chat prompt cap and a 3 GB prompt cache on AWS
- [x] Operations (plan B): request ids from the gateway through SQS to the worker logs; alarms on time to first token p95, 429s and a stalled llama; a dashboard that splits the first token into queue and prefill; WAF rate limit on keyless `/v1/chat`; optional night scale-down; `make aws-measure` + `make aws-recommend`
- [x] CI (GitHub Actions): tests on Linux and Windows, `cdk synth`, compose/script/line-ending checks on every push
- [x] Projects: folders of chats with shared instructions (counted exactly, capped at 500 tokens, set from `.env`); move chats in and out; deleting a project deletes its chats in the background
- [x] Project files: upload text files; each message gets the best matching passages (BM25 keyword search, at most 800 tokens) and the answer lists its sources
- [x] Context management: exact token counts, trimming, UI notice, 413, retry-once on overflow
- [x] Persistence: DynamoDB single table, idempotent sends, monotonic ULID ordering
- [x] Async worker: auto titles, search indexing, chat deletion; SQS with DLQs
- [x] Search: OpenSearch, always filtered to the signed-in user; `make reindex` adds chats written while search was off
- [x] Safety: no secret in the prompt by default; normalized filter with streaming hold-back
- [x] Observability: Prometheus + Grafana dashboard (TTFT, tok/s, slots, queue, 429s); CloudWatch EMF for AWS
- [x] Windows support: `make.ps1`, a PowerShell port of every Makefile target
- [x] Tests: 206 pytest tests (incl. 27 CDK template tests and 9 AWS settings-parity tests), Artillery load tests, 8 Break scenarios with before/after evidence, a smoke test for local and AWS
- [x] AWS stack (CDK) written and pre-flight tested: `cdk synth` clean, template tests green
- [x] AWS deployment: deployed and measured on Fargate ARM64 (Graviton3); smoke test 17/17, course load tests and Break C on the real ALB (see [docs/AWS_DEPLOY_LOG.md](docs/AWS_DEPLOY_LOG.md))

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

**Step 12: AWS pre-flight.** Before writing a single deploy command, we went through every component and asked how it fits on AWS and what it talks to. That turned up 9 things that would have broken or cost us a day on AWS, and each one is now a test that runs on every `make test`:
- the UI also calls `/ready` and `/auth/*`, so CloudFront must send those to the gateway, not to S3 (a test reads `app.js` and fails if it starts calling a path CloudFront does not route);
- uvicorn's keep-alive (75 s) was shorter than the ALB's idle timeout (300 s), which causes random 502s; it now comes from the stack (idle + 10 s);
- the ALB checks `/health`, never `/ready` (503 while the model loads would make the ALB replace a healthy gateway in a loop);
- `/internal/*` was reachable through the public ALB, guarded only by a token; an ALB rule now returns 404;
- the gateway's slot count and per-slot window are computed from the same `-c` keys that configure llama (Break A's `-c inference_slots=1` changes both);
- every image builds for ARM64 (the course stack hard-codes x86); the DynamoDB table must equal `store.create_table` (GSI1 and GSI2); SQS visibility must outlast a 60 s title job;
- inside ECS, a missing `INTERNAL_TOKEN` used to fall back silently to the dev default; the gateway now refuses to start.

The stack (`cdk/stack.py`) has CloudFront + S3 for the UI, Cognito (web and load-test clients), a public ALB, the gateway, worker and llama-server on Fargate ARM64 (llama reached by internal DNS, no second ALB), DynamoDB, two SQS queues with DLQs, OpenSearch, Secrets Manager, a dashboard and alarms. One file (`cdk/task_env.py`) builds every container's settings; a test starts the real gateway with exactly those settings inside a simulated ECS task. `make smoke-local` runs the same 13 end-to-end checks as `make aws-smoke` will after the deploy, and passes against docker compose in both `key,oauth` and `oauth,open` mode.

**Step 13: design review for robustness.** With every finding in front of us, we asked what still breaks in ways a user would notice, and changed the design where it did:
- **Deploys no longer cut answers.** On SIGTERM the gateway stops taking new work (503 + Retry-After 2, so the UI and the worker retry on the new task) while open streams finish; the ALB keeps draining connections for 180 s. llama-server is replaced without downtime (the new task loads the model first), and its entrypoint waits for busy slots before stopping. We stopped llama locally 0.6 s into an answer: the answer still completed.
- **Events that must not be lost have an outbox.** Publishing to SQS is best effort, so a lost `chat.created` meant a chat titled "New chat" forever, and a lost `project.deleted` left a deleted project's chats in the sidebar. The gateway now writes an outbox item first; the worker deletes it once the event is handled and re-publishes any that are older than 5 minutes.
- **A search outage is retried, not dead-lettered.** Before, three failed attempts while OpenSearch was down sent good jobs to the DLQ. Now the worker re-queues them as new messages with a growing delay (30 s to 15 min, about 1.5 h in all); `make aws-redrive` moves anything left in a DLQ back once fixed.
- **Long chats stay cheap.** The send path read the whole chat each time, but only ~3,456 tokens can reach the model; it now reads newest-first until the window is full. The UI loads 60 messages and has a "Show earlier messages" button.

Then three new components:
- **Runtime switches**: one DynamoDB item the gateway reads every 10 s (read-only maintenance, pause background jobs, keyless `/v1/chat` on/off, brownout, a UI banner). There is no HTTP endpoint to flip them, so no new attack surface: whoever can write the table is the admin.
- **5-hour usage window + ledger**: like Claude's usage limits, each chat-UI user gets 200 messages and 60k output tokens per 5-hour window (from `.env`), shown in the usage meter with its reset time; a daily ledger row per user records messages and tokens. The graded `/v1/chat` path never sees it.
- **CI**: GitHub Actions runs the tests on Linux and Windows, `cdk synth`, and checks for compose, shell scripts, line endings and `make.ps1` on every push, so a change from one machine can't silently break the other.

**Step 14: more components.** Six more pieces, each aimed at a constraint we kept running into:
- **Async jobs** (`/v1/jobs`): a caller that does not need the answer right away queues it and polls. The worker runs jobs at background priority through the same admission control, only when a slot is free, so jobs fill idle capacity instead of competing with interactive users, and no connection is held open for a proxy to time out. A job whose worker dies is taken over after 5 minutes; a busy model puts the job back with a delay as a new message, so waiting never counts toward the dead-letter queue.
- **Resumable streams**: the answer now runs as its own task and the HTTP response only reads from it. If the connection drops, generation goes on for 10 s; the UI reconnects (`GET .../stream?after=N`) and gets the missed text, then the rest. If nobody comes back, the answer is cancelled and the slot freed, as before. A retried send with the same message id joins the live answer instead of a 409. `/v1/chat` is unchanged, so Break C still frees the slot at once there.
- **Conversation summarizer**: our tightest limit is the 4,096-token window, and long chats used to lose their old turns silently. Now the worker (with spare capacity only) folds what fell out of the window into a running summary, in steps that always fit its own prompt, and the gateway sends that summary in place of the lost turns. The chat shows it, labeled as written by the model.
- **Small background model**: an optional Qwen3.5-0.8B server (0.53 GB) does titles and summaries, so background work never takes a main-model slot. If it is down, the work falls back to the main model at background priority. Measured on machine A (`make up-small`): the model loads in ~6 s; one chat message cost the main model 316 tokens (the answer) and the small model 5 (the title "Write-Ahead Logging"); a 33-token summary took 0.95 s at 79 tok/s. Its summaries are usable but loose, which is why the UI labels them.
- **Export**: one chat as Markdown or JSON, or the whole account as one JSON file, streamed one chat at a time.
- **Point-in-time recovery**: the table can be restored to any second of the last 35 days, and `-c table_name=` points the stack at the restored table.

**Step 15: AWS.** We deployed the stack (21 minutes the first time, OpenSearch being most of it; updates take 3–8 minutes), with the model bucket in its own small stack so a teardown never deletes the model. The smoke test passed 17/17 on the first try. Fargate gave us Graviton3 cores, and the ARM64 choice paid off: 51 aggregate tok/s and 0.26 req/s, against 19–33 tok/s and 0.10–0.17 req/s in the course's x86 runs. The course tests behaved as designed: containment 20/20 at 8.4 s; collapse 24 served and 23 turned away with a fast 429, zero server errors; Break C defended on a real 15-second ALB (200 after 21 s instead of a 504). The surprise was prefill: Graviton3 reads prompts at ~80 tok/s, 2.5× slower than the M4, so a long prompt, not the answer, is what users wait for. We retuned from the numbers: per-user limits that no longer promise more than the cluster delivers (10 messages, 3,000 output and 8,000 input tokens per minute, with cached prompt tokens refunded because they cost no prefill), a 40 s chat queue timeout, and file passages cut to 500 tokens. The graded path measured the same after the tuning.

**Step 16: the full evidence run on machine B.** Until now machine B had only the load tests and the clone side of the Break scenarios. We ported `scripts/run_evidence.sh` to PowerShell (`scripts/run_evidence.ps1`), so machine B now produces the same 43 files as machine A, before and after, into `results/windows/`. The run also found a bug in the tests: `make test` loads `.env`, and a developer's random `INTERNAL_TOKEN` reached the test gateways, so four tests failed with 403s on any machine with a real `.env`. The test fixtures now clear every `.env` setting, so tests always run against the code defaults. Results: every defense holds on the slower machine (table in section 5), and Break H showed the one new weakness, two queue timeouts when a long turn and a background summary meet on a slow CPU.

**Step 17: plan B, revised by the measurements.** The first deploy changed our priorities: CPU variance turned out small (Graviton3, stable numbers) and the fixed 8-deep queue held up, while prefill (~80 tok/s) turned out to be what users wait for. So:
- **B0 prefill:** a 3 GB host prompt cache on AWS (more conversations keep their cached start), a 2,500-token cap on what one chat message carries (worst first token ~45 s → ~30 s; the summarizer covers what falls out, and it uses the same cap), and cached prompt tokens refunded from the input limit.
- **B1 cost model:** admission control now learns prefill speed, decode speed, answer length and the cache hit ratio from finished requests. Retry-After comes from the expected wait (a long prompt costs more than a short one), and a request whose expected wait is longer than its own queue timeout gets a 429 at once instead of waiting and failing.
- **B2 brownout:** as the queue fills, chat answers get lighter step by step (background waits → no file passages → shorter history → 256-token answers) before anyone is refused; the UI says so. `/v1/chat` is never touched.
- **B3 operations:** request ids from the gateway into SQS events and the worker logs; EMF metrics for prefill time and speed and prompt tokens (cache hit ratio); a detector for a stalled llama (slots busy, token counter still); alarms on time to first token p95, 429s and stalls. We also found the dashboard had been reading the EMF metrics without their `Service` dimension, so those graphs would have stayed empty.
- **B4:** a WAF rate limit per IP on `/v1/*` at the ALB (3,000 per 5 minutes: 10 requests/s from one laptop still reaches our admission control, so a heavy live test sees our 429s, not the WAF's) and an optional night scale-down (off by default, so a grader never meets a sleeping model). Before class we also let CloudFront serve `/v1/*`, with the queue wait capped at 45 s there so overload is our 429, never CloudFront's 60-second origin timeout.
- **B5 automation:** `make aws-measure` runs the whole round (CPU sample, capacity, prefill from llama-server's own counters, smoke test, both course tests at the computed TA numbers) and writes the log rows; `make aws-recommend` turns it into suggested limits and TA numbers, warns if the CPU generation or capacity changed, and can rewrite `AWS_TUNED` for a reviewed redeploy. Its formulas reproduce exactly what we chose by hand after the first deploy. We deliberately do not let the live system retune its own limits: speed measured under load is lower than true capacity, so limits would shrink exactly during a collapse test.

---

## 5. Test results

We tested on two machines, both **CPU only, 4 threads**:
- **Machine A:** Apple M4, macOS, Docker arm64. The tables below are from machine A unless they say otherwise.
- **Machine B:** Windows PC, Docker x86, run with `make.ps1`. Its results are in [results/windows/](results/windows/).

Both machines are faster than Fargate. The AWS results (Fargate 4 vCPU, Graviton3) are in the next table and in [docs/AWS_DEPLOY_LOG.md](docs/AWS_DEPLOY_LOG.md).

**On AWS (Fargate 4 vCPU ARM64 = Graviton3, 4 slots; keyless like the TAs):**

| Measurement | Result |
|---|---|
| decode, one request / 4 at once | **25.5 tok/s** / 13.5 tok/s each, **51.3 aggregate** (course x86 notebook: 12.8–22.9 / 19–33) |
| max sustainable rate (200-token answers) | **0.26 req/s** (course x86: 0.10–0.17) |
| prefill (reading the prompt) | **~80 tok/s**: 437 / 1,324 / 2,626 tokens take 5.1 / 16.0 / 34.5 s; 2.5× slower than the M4 (~200 tok/s), so long prompts dominate time to first token |
| containment, 20 over 240 s | **20/20**, p50 / p99 8.4 / 8.5 s |
| collapse, 47 over 60 s | **24 × 200, 23 × 429, 0 × 5xx**, p50 / p99 14.0 / 52.6 s |
| streaming TTFT at 1 / 4 / 8 / 16 users | 0.16 / 0.28 / 9.8 / 19.0 s (p50); 16 users: 12 × 429, no errors |
| Break C, ALB idle 15 s, 512-token answer, no streaming | **200 after ~21 s** (base: 504 at 15 s); 0 ELB 504s |
| client abort through ALB / CloudFront | slot free in 0.6 s / after the 10 s resume window (10.2 s) |
| cold start pieces | model from S3 in 2.2 s (580 MB/s via the S3 endpoint), llama-server loads it in 0.9 s |
| smoke test | **17/17** |

**Unit and integration tests:** `make test` passes **206/206** in about 120 s. A fake llama-server and the real gateway run in threads; moto mocks AWS.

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

**Machine A and machine B side by side** (same stack, same settings; machine B from its full evidence run on 2026-12-16, `.\scripts\run_evidence.ps1`, files in [results/windows/](results/windows/)):

| Metric | Machine A (macOS) | Machine B (Windows) |
|---|---|---|
| single request tok/s | 46.6 | 30.1 |
| aggregate tok/s (4 at once) | 111 | 53.7 |
| max sustainable rate | 0.56 req/s | 0.27 req/s |
| containment | 12/12 OK, p99 4.9 s | 12/12 OK, p99 6.7 s |
| collapse | 30/30 OK, p99 8.9 s | 21 × 200, 9 × 429, 0 × 5xx, p99 24.6 s |
| TTFT ramp, 16 users | 36 × 200, 12 × 429, 113 tok/s | 24 × 200, 24 × 429, 58 tok/s |
| Break A, base (1 slot) | 29 × 200, 1 × 5xx, p99 60.5 s | 20 × 200, **10 × 5xx**, p99 66.9 s |
| Break A, clone (1 slot) | 16 × 200, 14 × 429, 0 × 5xx, p99 14 s | 11 × 200, 19 × 429, 0 × 5xx, p99 16.2 s |
| Break B, short p99: base / lane / lane + batch 256 | 85 / 48.5 / 31.9 s | 90.2 / 38.2 / 30.0 s |
| Break C, base / clone | 504 × 2 / 4 of 4 × 200 | 504 × 2 / 4 of 4 × 200 |
| Break D leaks, base / normalized / default | 3 / 0 / 0 | 2 / 0 / 0 |
| Break H, defended turns | 24/24 | 22/24 |

Machine B has half of machine A's capacity (0.27 req/s), so the course collapse rate (0.5 req/s) is already above it. The gateway sheds the excess with 429s instead of failing, and the base gateway's failures grow from 1 to 10 server errors in Break A. Every defense holds on both machines.

The one difference is Break H. On machine B two of 24 turns timed out after 20 s in the gateway's queue. A turn there needs about 20 s just to read its 3,250-token prompt. At the first failure, a background conversation summary of the same chat, also a long prefill, was running and finished 1.5 s later. On the slower CPU, the two did not both fit in the 20 s chat queue timeout. The fix is the AWS tuning (a 40 s chat queue timeout), or keeping summaries off the main model (the small background model).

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

**On Windows** (PowerShell 5.1, no `make` needed), every target has the same name: `.\make.ps1 up`, `.\make.ps1 test`, `.\make.ps1 up-aws-sim SIM_INTERRUPT_RATE=0.05`. Its results go to `results\windows\`. If scripts are blocked: `powershell -ExecutionPolicy Bypass -File .\make.ps1 <target>`. `bench` needs WSL. The evidence run is `.\scripts\run_evidence.ps1` (same steps as `scripts/run_evidence.sh`, into `results\windows\`).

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
- `make download-small-model` (0.53 GB, once) then `make up-small`: everything above plus Qwen3.5-0.8B for titles and summaries.
- Async jobs: `curl -s localhost:8000/v1/jobs -H "x-api-key: $(make -s apikey)" -H 'Content-Type: application/json' -d '{"messages":[{"role":"user","content":"Explain backpressure."}],"max_tokens":200}'` returns a `job_id`; poll `GET /v1/jobs/<job_id>` with the same header until `status` is `done`.
- `make up-aws-sim` caps the model's CPU and turns on the fault injection, so a local machine behaves like Fargate. `make up` turns it off again.

**Test it:**

```bash
make venv && make test                      # 210 tests, no Docker needed
make capacity                               # tok/s, max rate, Artillery settings for the TAs
make loadtest                               # course containment + collapse, TTFT ramp
make break-A                                # also break-B, -C, -D, -H, -I, -J, -K
bash scripts/run_evidence.sh                # reruns everything into results/ (~50 min; `make up` first)
```

On Windows the same steps are `.\make.ps1 test`, `.\make.ps1 capacity`, `.\make.ps1 loadtest`, `.\make.ps1 break-A` and the full evidence run:

```powershell
.\scripts\run_evidence.ps1                  # every step into results\windows\ (~45 min; .\make.ps1 up first)
.\scripts\run_evidence.ps1 C I K            # only some steps
```

The evidence run needs the W12 base gateway for the "before" half (steps A–D). It looks for it at `..\W12\capstone-llm-serving\services\gateway`, then `..\..\capstone-llm-serving\services\gateway`; set `BASELINE_GATEWAY_DIR` if yours is elsewhere. Run it on the core stack (`.\make.ps1 up`, with the optional profiles stopped): it restarts llama-server and the gateway between steps with `.env` settings, so optional services only take CPU from the measurements.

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

**For the TAs:** the graded AWS stack runs with **`V1_AUTH=oauth`** (OAuth only). The course's grading rules ask teams with a security layer to make sure the TAs can authenticate, not to turn authentication off, so keyless `/v1/chat` (the earlier `oauth,open`, 2026-12-13) is off on AWS and a request without a token gets 401. The TAs get one header, `Authorization: Bearer <token>`: a Cognito client-credentials token valid 24 h (`-c loadtest_token_hours=24`), plus the client id/secret to mint another. `make ta-handoff` mints it and checks both the 401 and the authenticated class request. The local default stays `key,oauth`; `make up-open` adds `open`.

| Mode (`V1_AUTH`) | What the TA does |
|---|---|
| `open` (local `make up-open`) | nothing: the course's own `load-test.yml`, `load-test-containment.yml` and curls work unchanged |
| `oauth` (graded) | add `Authorization: Bearer <token>` to the course files (`config.defaults.headers`), or `LLM_TOKEN=<token>` / `LLM_CLIENT_ID=<id> LLM_CLIENT_SECRET=<secret>` with our copies (they fetch the token) |
| `key` | `LLM_API_KEY=<key> artillery run load-test/load-test.yml` (local only; not enabled on the graded stack) |

**Measured on the graded deploy (2026-12-17, Graviton4, OAuth only):** `load-test.yml` duration **60**, arrivalCount **54** (3× the 0.295 req/s capacity, must collapse: the failures are fast 429s); `load-test-containment.yml` duration **240**, arrivalCount **23** (⅓ capacity, all 2xx; our run: 23/23). Round 1 on Graviton3 measured 0.26 req/s (47 / 20): Fargate may hand out another CPU, so re-measure with `make ta-handoff` after any redeploy. Read latency from `vusers.session_length`. 429s under collapse are intended, and `v1.error_body.*` counts any 200 that carried an error.

**Which URL to give the TAs:** the ALB URL (`PublicAlbDns` output, plain HTTP) is what the course tests use. The CloudFront URL (`WebUrl`, HTTPS) works for `/v1/chat` too. Through CloudFront a queued request waits at most 45 s (CloudFront drops an origin after 60 s without a byte, and a queued request sends nothing until it has a slot), so it still ends as our 429 + Retry-After, never CloudFront's 504. A WAF rate limit of 3,000 requests per 5 minutes per IP sits on `/v1/*` at the ALB: 10 requests/s sustained from one laptop reaches our admission control; only a flood is stopped there. All keyless callers share one `open` rate bucket (600 requests/min); past that they get 429s too. Both URLs change with every deploy: share them after deploying, and run `make aws-smoke` ~10 minutes before presenting (it also checks `/v1/chat` through CloudFront).

---

## 7. AWS: deploy, measure, tune

Deployed and measured on 2026-12-15; every step and its output is in [docs/AWS_DEPLOY_LOG.md](docs/AWS_DEPLOY_LOG.md). The model bucket has its own small stack (`make aws-bucket`), so it survives `make aws-destroy`. Steps, in order:

| Step | Command | Who |
|---|---|---|
| 1. Everything checkable without AWS | `make preflight` (all tests + `cdk synth` + local smoke test) | anyone |
| 2. Model bucket | `make aws-bucket` (its own stack, kept on destroy), then `make seed` (and `make seed-small`) | the account owner |
| 3. Account checks (read-only) | `make aws-preflight`: credentials, `cdk bootstrap`, model in S3, OpenSearch service-linked role, Fargate vCPU quota, Docker arm64, budget alarm; prints the fix for each miss | the account owner |
| 4. Deploy | `make aws-deploy` (builds the ARM64 images; ~20–25 min the first time, OpenSearch is the slowest part) | the account owner |
| 5. Smoke test | `make aws-smoke` (creates and deletes a throwaway Cognito user) | anyone with access |
| 6. Measure | `make aws-capacity` (the TA numbers), `make aws-loadtest CONTAINMENT=240:20 COLLAPSE=60:47`, `make aws-ttft-ramp`, `scripts/aws_abort_test.py`, Break C with `STACK_ARGS="-c alb_idle_timeout_s=15"` and `ALB_DNS=... python scripts/break_scenarios.py run C`; later the same with `-c inference_arch=amd64` | team |
| 7. Retune limits | `make aws-deploy GATEWAY_ENV='{"LIMIT_OTPM":"2000","QUOTA_OUTPUT_TOKENS":"20000"}'` etc., from the measured capacity: at Fargate speed one user's 8k output tokens/min is more than the whole cluster produces (~2k/min) | team |

- **Cost:** about **$0.30–0.34/h (~$7–8/day)**; `make aws-sleep` scales llama-server to 0 overnight, `make aws-wake` brings it back (cold start ~2 min).
- **Teardown:** `make aws-destroy` (the model bucket is outside the stack and stays).
- **During operation:** `make aws-switch NAME=read_only VALUE=true` (or `banner`, `pause_background`, `v1_open`, `brownout`) takes effect within 10 s; `make aws-redrive` moves dead-lettered jobs back once their cause is fixed.
- **Recovery:** the table has point-in-time recovery. `aws dynamodb restore-table-to-point-in-time --source-table-name <TableName> --target-table-name <new> --restore-date-time <time>`, then `make aws-deploy STACK_ARGS="-c table_name=<new>"` points the stack at the restored table. `make aws-preflight` also suggests turning on versioning for the model bucket.
- **Optional small model on AWS:** `aws s3 cp models/Qwen3.5-0.8B-Q4_K_M.gguf s3://$MODEL_BUCKET/models/` once, then deploy with `STACK_ARGS="-c background_model=true"` (+1 vCPU task, ~$0.04/h; run `make aws-preflight` with `BACKGROUND_MODEL=true` for the quota).
- **Choices made for the first deploy:** OpenSearch on (`-c search=false` turns it off), self sign-up with an email code (`-c self_signup=false` = only users we create), deploys without downtime (two gateways, and two llama tasks, for a few minutes: the Fargate vCPU quota must be at least 9.25), ARM64 first.

**Roadmap after the first deploy** (details in [docs/DESIGN.md](docs/DESIGN.md#roadmap)):
1. **B (revised from the AWS numbers): built, measured on AWS on 2026-12-16** (round 2 in `docs/AWS_DEPLOY_LOG.md`: smoke 18/18, both course tests 0 × 5xx, Graviton4 0.301 req/s). B0 prefill (bigger prompt cache, a 2,500-token chat prompt cap), B1 token-aware wait estimate + deadline admission, B2 automatic brownout, B3 alarms (time to first token split into queue and prefill, cache hit, a stalled llama) and request ids, B4 WAF on keyless `/v1/chat` + optional night scale-down, B5 `make aws-measure` / `make aws-recommend`. For the graded run: final deploy, `make aws-measure`, then `make ta-handoff TEAM="..."`, which mints the TAs' 24 h token, checks that `/v1/chat` refuses a request without it (401) and answers the class request with it (200 tokens, `stream: false`), runs `measure_throughput.py` against the ALB with the token (the `Target:` line must not be localhost) and writes all six items the TAs ask for to `results/aws-handoff.md` (git-ignored, mode 600: it holds the endpoint and the credentials). The AWS load tools (`aws-capacity`, `aws-loadtest`, `aws-ttft-ramp`, `aws-measure`) send the load-test client's token through `scripts/aws_auth_env.py`, which never prints the secret.
2. **C: a stateless gateway.** Move admission control (slots, priorities, long-prompt lane, the cost model) into a sidecar next to llama-server, so two gateways in two AZs are safe.
3. **After C: autoscaling inference on queue depth.** Model pull (2.2 s) and load (0.9 s) are fast; measure the rest of the cold start (Fargate start + image pull) first. It still helps sustained load, not spikes (course Break E).

Details and the hosting comparison are in [docs/DESIGN.md](docs/DESIGN.md#aws-phase-3-after-local-sign-off).
