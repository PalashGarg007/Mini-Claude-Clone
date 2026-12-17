# Mini Claude Clone: full design notes

> The short project journal is the [README](../README.md). This file keeps the long version: every decision, flag and measured table.

INFO 7375 final project: a Claude-like chat app on a small language model. **Qwen3.5-2B (Q4_K_M GGUF)** runs on **llama.cpp's llama-server**, on CPU. Around it sits the whole system: auth, per-user limits, admission control, chat history, async titles, search, observability and load tests. It grows out of the Week 12 capstone core (`W12/capstone-llm-serving`) and reuses the stack from Weeks 1–11.

> Status: **Phase 2, local Docker: done and tested.** Phase 3 (AWS via CDK) starts after sign-off. The AWS design and cost estimate are below.

---

## Architecture

```
                 browser (static UI: HTML/JS, marked + DOMPurify + highlight.js)
                     |  http://localhost:8080
            +--------v---------+
            |  web  (nginx)    |  static files + /api, /auth, /v1 -> gateway
            |  SSE: no buffer, |  (on AWS: S3 + CloudFront, /api/* -> ALB)
            |  no gzip, 300 s  |
            +--------+---------+
                     |
   x-api-key  +------v--------------------------------------------------------+
   /v1/chat ->|  gateway  (FastAPI, 1 uvicorn worker, fully async)            |
   (course    |   auth: JWT (local dev issuer | Cognito) + API keys            |
   load tests)|   limits: rpm / itpm / otpm token buckets + per-user lease     |
              |   context: exact counts (/tokenize), trim to one slot (4096)   |
              |   ADMISSION: semaphore = slots, priorities, bounded queue,     |
              |              long-prompt lane, 429 + Retry-After               |
              |   stream: SSE + 15 s pings, Stop, partial save, retry-safe     |
              |   llm_client.py  <- the ONLY code that knows llama-server      |
              +--+-------------+-----------------+---------------+-----------+
                 |             |                 |               |
     /v1/chat/completions  DynamoDB          SQS events       /metrics
     (stream) /tokenize    single table      + DLQs            Prometheus
                 |         (DynamoDB Local)  (moto server)       + Grafana
     +-----------v------+      ^                 |
     | llama-server     |      |          +------v--------------------------+
     | b12973, CPU      |      +----------| worker                          |
     | --parallel 4     |                 |  titles  -> /internal/complete  |
     | ctx 16384        |<-- background --|   (same admission, BACKGROUND   |
     | (4096 per slot)  |    priority     |    priority, capacity-first)    |
     | GGUF mounted :ro |                 |  index   -> OpenSearch          |
     +------------------+                 |  delete  -> DynamoDB + docs     |
                                          +---------------------------------+
```

**One request, end to end** (`POST /api/chats/{id}/messages`):
1. JWT check (`sub` = user), chat ownership, then the idempotency record (a retried POST replays the answer instead of generating twice).
2. Exact token count via `/tokenize`, then plan the context: trim old turns to fit one slot, or return 413 if the message alone is too big.
3. Per-user lease (one answer at a time), then the rpm/itpm/otpm buckets (otpm pre-charges `max_tokens`, and the unused part is refunded later).
4. Save the user message, open the SSE stream, wait for a slot (pings keep proxies alive), stream tokens.
5. At the end (complete, Stop, disconnect or crash), save the answer with its status, settle the limits, release the lease, and publish `message.completed` and `chat.created`. All of this runs under a cancellation shield.

---

## Builds on (weeks → parts)

| Part | Pattern reused | From |
|---|---|---|
| Gateway / worker | FastAPI + httpx async, one uvicorn worker, explicit service-dir map | W3, W4, W6, W11, W12 |
| Admission control | connection-pool sizing (slots = pool), Little's Law, 429 + Retry-After | W3/W4 pools, W10 limits, W12 formula |
| Token buckets | `TokenBucket.allow/retry_after` math (moved from memory to DynamoDB) | W10 `limiters.py` |
| Auth | Cognito user pool; strict RS256 verifier (`verify_strict`) | W10 `tokens.py`, `mail_gate.py` |
| Persistence | DynamoDB (GSI, TTL), DynamoDB Local + setup container | W2, W5, W6, W8 |
| Idempotent writes | conditional put `attribute_not_exists` | W5 handlers, W8 `mailcommon` |
| Async work | SQS + DLQ (maxReceiveCount), consumer that leaves failures for redrive | W5, Midterm, W8 |
| Search | OpenSearch, SigV4-signed requests | W8 (mail), W9 |
| Static UI + CDN | nginx locally; S3 + CloudFront with ALB origin on AWS | W7 |
| Metrics | CloudWatch EMF log lines (AWS); Prometheus/Grafana (local, new) | Midterm, W12 |
| Tests | pytest + moto `mock_aws`; Artillery with `processor.js` | W2, Midterm, W3–W8 |
| Model serving | llama-server, S3 model + init-container fetch, CDK `-c` SPEC overrides | W12 |

**New, and why.** Each is local-only or client-only unless noted.
- **Prometheus + Grafana** (local, `monitoring` profile): we wanted live local dashboards. They show TTFT, tok/s, slots and queue live, and AWS keeps CloudWatch.
- **motoserver** (local SQS): earlier weeks had no local queue, and moto is already the test library.
- **marked / DOMPurify / highlight.js** (vendored, about 240 KB, MIT/Apache/BSD): Markdown and code rendering in the browser, with no build step and no service to run.
- **Redis: not used.** At LLM request rates (well under 5 requests/s), DynamoDB conditional writes handle the buckets and leases, so ElastiCache would only add cost.

---

## Run it locally

**Requirements:** Docker Desktop with ≥ 6 GB of memory and 4 CPUs (a laptop with 8 GB RAM is the minimum; 16 GB is comfortable with all profiles). Python 3.12 for the tests, and Node 18+ with Artillery 2 for load tests. Works on Apple Silicon natively (arm64 images) and on x86 (`LLAMA_PLATFORM=linux/amd64 PY_PLATFORM=linux/amd64`).

```bash
make env               # .env with random local API key + internal token
make download-model    # ~1.3 GB GGUF into ./models (or set MODEL_DIR in .env)
make up                # core stack; waits until the model is loaded
open http://localhost:8080
```

| Command | What |
|---|---|
| `make up-all` | core stack + OpenSearch + Prometheus/Grafana (http://localhost:3000); the only target that turns chat search on (`SEARCH_URL`) |
| `make reindex` | one-off backfill: index every existing chat into OpenSearch (chats written while search was off); safe to repeat |
| `make preflight` | all tests + `cdk synth` + `make smoke-local`: everything checkable without AWS |
| `make switch NAME=... VALUE=...` | runtime switches (no NAME = show them) |
| `make download-small-model`, `make up-small` | the optional small background model (Qwen3.5-0.8B, 0.53 GB) |
| `make aws-preflight` / `seed` / `aws-deploy` / `aws-smoke` / `aws-switch` / `aws-redrive` / `aws-sleep` / `aws-wake` / `aws-destroy` | the AWS steps (README section 7) |
| `make test` | pytest: units, store (moto), thin client and gateway end to end with a fake llama-server, worker |
| `make capacity` | `measure_throughput.py` → the Artillery numbers for the TAs (see below) |
| `make loadtest` | course containment + collapse files, and a streaming TTFT ramp (1→16 users) |
| `make break-A` … `make break-K` | Break scenarios (course A–D, plus H–K) |
| `make apikey` / `make token` | local `/v1/chat` key / a dev JWT for curl |
| `make down` | stop everything (data is in memory) |

**RAM budget (measured):** llama-server ≈ 1.6 GB allocated + 1.2 GB memory-mapped model, plus up to 1 GB prompt cache (4 GB limit). DynamoDB Local ≤ 0.5 GB, moto ≤ 0.25 GB, gateway/worker/nginx ≈ 0.2 GB. OpenSearch adds 1.2 GB; Prometheus + Grafana add 0.5 GB.

---

## API

| Route | Auth | Purpose |
|---|---|---|
| `POST /v1/chat` | `V1_AUTH`: `x-api-key`, OAuth bearer, or none (`open`) | **Course contract**: same body/response/SSE events as the W12 base (TA load tests) |
| `POST /oauth2/token` | HTTP Basic client id + secret | OAuth2 client-credentials grant for `/v1/chat` (local issuer; Cognito's token URL on AWS) |
| `GET /debug/slots`, `/debug/metrics`, `/debug/config` | none (`DEBUG_OPEN`) | the course notebook's checks; slots reduced to id / n_ctx / is_processing |
| `GET/POST /api/chats`, `GET/PATCH/DELETE /api/chats/{id}` | Bearer JWT | sidebar, history, rename, delete; `POST {project_id}` starts a chat in a project, `PATCH {project_id: id or null}` moves it |
| `GET/POST /api/projects`, `GET/PATCH/DELETE /api/projects/{id}` | Bearer JWT | projects: name + instructions (exact tokens, 413 over `PROJECT_INSTRUCTIONS_MAX_TOKENS`); `GET` one = project + its chats + files; delete = project now, chats and files async |
| `GET/POST /api/projects/{id}/files`, `DELETE /api/projects/{id}/files/{file_id}` | Bearer JWT | project files: upload `{name, content}` (UTF-8 text as JSON; 413 over the file or project cap, 409 over the file count, 415 binary) |
| `GET /api/chats/{id}?before=&limit=` | Bearer JWT | newest `limit` (60) messages, or those before a message id, + `has_more` |
| `POST /api/chats/{id}/messages` | Bearer JWT | send or regenerate; SSE `meta`/`delta`/`error`/`done`; 429 `quota` when the 5-hour window is used up |
| `POST /api/chats/{id}/stop` | Bearer JWT | Stop: cancels the answer at once |
| `GET /api/chats/{id}/stream?after=N` | Bearer JWT | reconnect to an answer still being generated (N = deltas already received); 404 when nothing is streaming |
| `GET /api/chats/{id}/export?format=md\|json`, `GET /api/export` | Bearer JWT | one chat as a download; the whole account as one streamed JSON file |
| `POST /v1/jobs`, `GET /v1/jobs/{id}` | `V1_AUTH` | async jobs: 202 + `job_id` (Location, Retry-After), then `queued` / `running` / `done` (same result fields as `/v1/chat`) / `failed`; 429 over `MAX_OPEN_JOBS` per caller |
| `GET /api/usage?chat_id=` | Bearer JWT | usage meter: per-minute limits left (buckets read without spending, time until full) and the chat's context window (`used`, `total`, `budget`, `dropped`, `older`, `instructions`, `knowledge_max`), the 5-hour window (`quota`: used, limits, `resets_at`) and today's ledger row (`today`) |
| `GET /api/search?q=` | Bearer JWT | OpenSearch, filtered by the caller's `sub` |
| `/health`, `/ready`, `/metrics` | none | liveness, readiness (503 + Retry-After while the model loads), Prometheus |

```bash
curl -s localhost:8000/v1/chat -H "x-api-key: $(make -s apikey)" -H 'Content-Type: application/json' \
  -d '{"messages":[{"role":"user","content":"Explain a load balancer in one sentence."}],"max_tokens":60}'
```

---

## Design decisions and trade-offs

### Model and quantization
**Q4_K_M (1.28 GB).** On CPU, decoding is limited by memory bandwidth: every token reads all the weights, so tok/s scales roughly with 1/file size.

| Quant | Size | Quality | Relative decode speed | Role |
|---|---|---|---|---|
| **Q4_K_M** | 1.28 GB | small loss; the usual sweet spot | 1.0× | default |
| UD-Q4_K_XL | 1.34 GB | slightly better (Unsloth dynamic) | ~0.95× | A/B candidate |
| Q5_K_M | 1.44 GB | near lossless | ~0.88× | quality fallback |
| Q8_0 | 2.01 GB | ≈ lossless | ~0.6× | quality ceiling; memory Break J |

`make bench` runs `llama-bench` on whichever quants are downloaded. GPU: optional, not needed for 2B (see AWS).

### llama-server flags (`services/inference/entrypoint.sh`, all env-driven)
| Flag | Value | Why |
|---|---|---|
| `--parallel` | 4 | slots = true concurrency; more slots means more total tok/s but slower per user |
| `--ctx-size` + `--no-kv-unified` | 16384 | **4096 tokens per slot**: the largest request (prompt + answer). The W12 default gave 2048 |
| `--threads`, `--threads-batch` | 4 / vCPUs | match the real cores; oversubscribing hurts |
| `--cont-batching` | on | interleave decode steps across slots |
| `-ctk/-ctv q8_0` + `--flash-attn on` | on | about half the KV memory of f16, negligible quality loss |
| `--cache-reuse 256` + `cache_prompt:true` | on | each chat turn resends the history, so the slot's KV prefix is reused (measured: 33 of 62 prompt tokens cached on a second turn) |
| `--cache-ram` | **1024** MiB | the default is 8192 MiB of host prompt cache, enough to OOM a 4 GB container (Break J) |
| `--no-context-shift` | on | overflow becomes an explicit 400, never silent truncation; the gateway owns the context |
| `--n-predict` | 1024 | server-side cap on answer length |
| `--batch-size` / `--ubatch-size` | **256 / 256** | max prompt tokens per server step. The llama.cpp default (2048) lets one long prefill stall every other slot for seconds per step. Measured in Break B: short-request p99 48.5 → 31.9 s, with no change to long-prompt TTFT |
| `--jinja` + `enable_thinking:false`, sampling 0.7/0.8/20/0 | | Qwen3.5 template; publisher's non-thinking defaults |

**Memory sizing:** `RSS ≈ weights (mmap) + KV(ctx_total × layers_with_KV × kv_bytes) + recurrent state × slots + compute buffers + cache_ram`. Measured locally: 2.8 GB before the prompt cache fills, so a 4 GB limit.

### Admission control: slots are the connection pool
- **Bottleneck:** llama-server has 4 slots, and one request holds one slot for its whole generation (Little's Law: `max rate = slots / seconds per request`). By default llama-server queues the rest **without limit**, so latency grows until timeouts (Break A).
- **Gateway semaphore = slots**, with a **bounded queue** (8). The 9th waiting user gets **429 + Retry-After = ceil(EWMA seconds/request × (queued+1) / slots)** right away.
- **Priorities:** users go before background jobs (titles). Background work only gets a slot that no waiting user can use.
- **Long-prompt lane:** prompts over 1,500 real tokens also need the single lane permit, so at most one expensive prefill shares the CPU. Short requests queued behind a blocked long one still go first (Break B). Together with `--batch-size 256` this bounds how long a long prompt can delay everyone else.
- **Global guard:** refuse if llama-server itself reports deferred requests, which catches a second gateway task during a rolling deploy.
- **Timeouts:** connect 2 s, queue 20 s (`/v1/chat` 10 s), first token 120 s (CPU prefill of a 4k prompt), inter-token 60 s.
- **Cost model (plan B1):** admission learns prefill speed (uncached prompt tokens ÷ (first token − queue wait)), decode speed, answer length and the prompt-cache hit ratio from finished requests (small samples ignored, values bounded). A request's estimated cost is uncached prompt ÷ prefill speed + expected answer ÷ decode speed; the expected wait for a newcomer is the remaining cost of everything running and queued ahead ÷ slots. Retry-After uses it, and **deadline admission** refuses at once (429 `wait_too_long`) a request whose expected wait exceeds its own queue timeout (`ADMISSION_DEADLINE`). `MAX_QUEUE` stays as the hard cap. `/debug/config` shows the learned model.
- **Brownout ladder (plan B2, chat UI only):** level 1 when every slot is busy (background waits), 2 at a quarter-full queue (no file passages), 3 at half (prompt capped at `BROWNOUT_PROMPT_TOKENS`, 1,500), 4 at three quarters or with the `brownout` switch (answers capped at 256 tokens); then the full queue returns 429. The SSE `meta` event carries the level and the UI explains the lighter answer.
- Trade-off: the semaphore lives in one process, so the gateway runs **one task**. Scaling the gateway out would need a shared counter. The llama-side guard is the backstop.

### Streaming, Stop, and proxies
- **SSE end to end**, with `: ping` every 15 s, including **during queueing and prefill**. Otherwise nginx, the ALB's idle timeout, or CloudFront's 30 s origin timeout cuts a silent stream.
- **Non-streaming `/v1/chat`:** an answer ready within `JSON_HEARTBEAT_S` (5 s) is a plain response with its real status (200, or 502/503/504 on failure). A slower one commits to 200 and sends a space every 5 s of wall-clock time (also while tokens are arriving, since JSON mode doesn't send them) until the JSON. Leading whitespace is valid JSON, so the ALB idle timer never fires (Break C). A failure after the commit can only be an `{"error": ...}` body; `load-test/processor.js` counts those as `v1.error_body.*`, so Artillery doesn't report them as successes.
- **Queue timeouts and 429s always come before the 200**, because admission runs before the response starts.
- **Stop / disconnect:** the client abort cancels the gateway task, which closes the upstream HTTP stream, and llama-server frees the slot. `POST /stop` is a backstop for proxies that hide disconnects.
- **Two bugs found and fixed while testing:**
  1. Starlette's `@app.middleware("http")` (BaseHTTPMiddleware) hides client disconnects from streaming responses. The middleware is now plain ASGI.
  2. Under Starlette, anyio cancellation is *level-triggered*: every `await` in cleanup is cancelled again, so the upstream socket never closed and partial answers were never saved. All cleanup now runs under `anyio.CancelScope(shield=True)`.

  Tests guard both bugs.

### Context management
- A slot holds 4096 tokens, prompt and answer together. Budget = `4096 − max_tokens − 128`.
- **Exact counts:** user text is counted with llama-server's `/tokenize` (inside the thin client); answers use `usage.completion_tokens`. Both are stored per message, so only the new message is tokenized per turn. **chars/4 undercounts digit-heavy text by more than 2×** (course notebook: 2,917 estimated vs 6,238 real), so it is only the fallback (as chars/2).
- Keep the system prompt plus the newest turns that fit; drop the oldest (never starting with an orphan answer). The UI shows "N earlier messages are not in the context window". A single message bigger than the budget returns 413. If llama still says "exceeds context", retry once with only the newest message.

### Persistence: DynamoDB single table
| Item | PK | SK | Notes |
|---|---|---|---|
| chat | `USER#{sub}` | `CHAT#{chat_id}` | title, `title_source` (auto/user); GSI1 = `USER#{sub}` / `UPD#{iso}#{chat_id}`; in a project also `project_id` and GSI2 = `PROJECT#{id}` / `UPD#{iso}#{chat_id}` |
| project | `USER#{sub}` | `PROJECT#{project_id}` | name, instructions, `instructions_tokens` (counted with `/tokenize` when saved), file quota (`knowledge_files`, `knowledge_bytes`), `knowledge_version` |
| project file | `PROJECT#{project_id}` | `FILE#{file_id}` | name, bytes, passages, tokens, status `processing`/`ready` |
| file passage | `PROJECT#{project_id}` | `CHUNK#{file_id}#{nnnnn}` | text (~1,200 chars), exact tokens |
| message | `CHAT#{chat_id}` | `MSG#{ulid}` | role, content, tokens, status (complete/stopped/error/blocked), ttft, tok/s |
| idempotency | `CHAT#{chat_id}` | `IDEMP#{client_msg_id}` | `in_flight` with its own 2-min expiry, so a crashed gateway can't block retries; `done` replays |
| rate bucket | `USER#{sub}` | `LIMIT#{rpm,itpm,otpm}` | tokens, last, version (optimistic concurrency) |
| lease | `USER#{sub}` | `LEASE#{n}` | `expires_at`, renewed every 20 s while streaming; a crash frees itself (no leaked counters) |
| async job | `V1#{principal}` | `JOB#{job_id}` | status, request, result/error, `started_at` (stale after 5 min: another worker may take it), TTL 24 h |
| chat summary | (chat meta) | | `summary`, `summary_upto` (last message it covers), `summary_tokens`; only moves forward |
| quota window | `USER#{sub}` | `QUOTA` | `window_start`, out, inp, msgs (atomic ADD; a new window opens with the first answer after expiry) |
| usage ledger | `USER#{sub}` | `USAGE#{yyyy-mm-dd}` | out, inp, msgs per UTC day, TTL 90 days |
| outbox | `OUTBOX` | `{ms:013d}#{ulid}` | `event_type`, payload, attempts; deleted by the worker once handled |
| switches | `CONFIG` | `SWITCHES` | the runtime switches (missing = defaults) |

Why these keys:
- The sidebar is one Query on GSI1, newest first.
- A project's chats are one Query on GSI2, a **sparse** index: only chats in a project carry `GSI2PK`, so other chats cost nothing there. The projects list is one Query on `USER#{sub}` with `begins_with PROJECT#`.
- A project's files and passages are one Query on its own partition, so the gateway loads a project's knowledge in one (paged) call.
- Project instructions are appended to the system prompt and counted in the context budget, so they are capped (`PROJECT_INSTRUCTIONS_MAX_TOKENS`, default 500; the gateway refuses at startup a cap that leaves no room for a chat). A chat whose project was just deleted gets no instructions until the worker removes it.
- Opening a chat is one Query on the chat's own partition, newest first, 60 messages a page.
- **Sending reads only the window that fits:** newest-first until the messages' tokens cover one slot (4,096), so a 500-message chat costs the same as a short one. `meta.older` tells the UI that earlier messages exist and were not read.
- Ownership is one GetItem.
- ULIDs (monotonic within a process) sort messages by time.
- Every boto3 call runs in a thread (`asyncio.to_thread`), so a slow DynamoDB call never stalls the other streams. A test checks the inter-token gap.

### Project files (knowledge)
- **Upload:** the quota is taken first, atomically, with a conditional update on the project item (bytes and file count). Then the file is written as `processing`, its passages with exact token counts (`/tokenize`, 8 at a time), the file as `ready`, and a new `knowledge_version`. Only `ready` files are searched, so a half-written or half-deleted file is never used. A failed upload gives the quota back.
- **Per message:** BM25 over the project's passages (the file name counts as part of each passage). The best passages that fit `KNOWLEDGE_MAX_TOKENS` (800) go in front of the question, at most `KNOWLEDGE_TOP_K` (3). If the message plus passages cannot fit the window, the message goes without them rather than failing.
- **Cache:** the gateway keeps the BM25 index of up to 8 projects in memory, keyed by `knowledge_version`. Any file change writes a new version, so a stale index is never used. The gateway is pinned to one task, so an in-process cache is enough.
- **Why not OpenSearch or embeddings:** OpenSearch runs only in the optional `search` profile, and its index is updated asynchronously (worker + 1 s refresh). In memory, BM25 over at most 2 MB of text takes milliseconds, and a file is searchable as soon as it is saved. Embeddings would need a second model on the same CPU. The cost: keyword search finds words, not meanings.
- **Prompt injection:** files are data. Passages go into the user turn, under a header that says to ignore instructions inside them, never into the system prompt. The saved user message is the user's own text, so old passages are not replayed in later turns (and the history stays small).
- **Cost:** a message with passages has a longer prompt. Above `LONG_PROMPT_TOKENS` (1,500) it takes the long-prompt lane, which allows one long prefill at a time.
- **Limits (`.env`):** `KNOWLEDGE_MAX_FILE_KB` 512, `KNOWLEDGE_MAX_PROJECT_KB` 2048, `KNOWLEDGE_MAX_FILES` 20, `KNOWLEDGE_MAX_TOKENS` 800, `KNOWLEDGE_TOP_K` 3. The gateway refuses at startup a mix that leaves no room for the chat. nginx allows 2 MB request bodies on `/api`.
- **Not yet:** PDF and Word files (they need a parser; text files only for now).

### Async work: two SQS queues + DLQs
- **titles queue** (`chat.created`, maxReceiveCount 5): the worker **checks capacity first, then receives**. It generates the title through the gateway's `/internal/complete` at background priority, so there is one admission path and no race with users. Busy periods don't burn receive counts or push good jobs to the DLQ.
- **events queue** (`message.completed`, `chat.deleted`, `project.deleted`, maxReceiveCount 3): indexing and deletes need no model. `project.deleted` removes each of the project's chats (meta first, then messages and search documents), then the project's files and passages; a redelivery after a crash finds the remaining ones in GSI2.
- **Ordering safety:** the title write is conditional on `attribute_exists AND title_source = auto`, so it can't resurrect a deleted chat or overwrite a rename. Indexing skips deleted chats, and the document id is the message ULID, so redelivery doesn't duplicate.
- **Outbox + sweeper (events that must not be lost):** `chat.created`, `chat.deleted` and `project.deleted` get an outbox item before they are published; the worker deletes it after handling the event. A third worker loop re-publishes items older than `OUTBOX_STALE_S` (300 s), up to `OUTBOX_MAX_ATTEMPTS` (5). Handlers are idempotent (a title job skips a chat that already has a title), so duplicates are harmless. `message.completed` is not tracked: `make reindex` rebuilds search instead.
- **Dependency outages vs bad messages:** an OpenSearch connection error, 5xx or 429 is an outage, not a bad message. The worker sends a new copy with `DelaySeconds` 30 s, 2 min, 10 min, then 15 min (8 attempts, ~1.5 h) and deletes the original, so the SQS receive count never reaches the DLQ during an outage. After that the message fails normally and lands in the DLQ; `make aws-redrive` moves DLQ messages back after the fix.
- **project.deleted** deletes each chat's meta at once (it leaves the sidebar), then publishes one tracked `chat.deleted` per chat, so messages and search documents are retried per chat.

### Resumable streams
- An answer runs as its own task (`AnswerRun`) that appends SSE events to a buffer; each HTTP response is a reader. A retried send with the same `client_msg_id` joins the live answer (instead of 409), and `GET .../stream?after=N` resumes after the N-th delta: meta again, the missed text as one delta (with `upto`, so a second drop resumes correctly), then live events.
- When the last reader leaves, a `STREAM_RESUME_GRACE_S` (10 s) timer starts; if nobody reconnects, the task is cancelled: the llama stream closes and the slot is freed (Break C, 10 s later than before). An explicit Stop cancels at once. `/v1/chat` keeps the old behaviour (cancel on disconnect).
- The UI reconnects up to 3 times (0.8 s, 1.6 s, 3.2 s) when a stream ends without `done`.
- On shutdown the gateway gives orphaned answers 10 s, then cancels them; the save is shielded either way.

### Conversation summarizer
- Trigger: an answer in a chat whose history no longer fits (`dropped` or `older`) publishes `chat.summarize` (best effort; the next answer asks again).
- Worker: the window boundary is the oldest message that still fits one slot (same read as the gateway, same `CTX_PER_SLOT`). Messages after `summary_upto` and before the boundary are folded into the summary in steps of at most `SUMMARY_INPUT_TOKENS` (1,800), so the summarizer's own prompt always fits; a backlog chains one step per job. Fewer than `SUMMARY_MIN_NEW` (6) new messages = no model call.
- Gateway: when a chat is trimmed and has a summary, the summary goes into the system prompt (stable from turn to turn, so the prompt cache keeps working), counted as its exact `output_tokens` plus the header. The chat view shows it in a collapsible note, labeled as automatic.
- Limits: `SUMMARIES_ENABLED`, `SUMMARY_MAX_TOKENS` (200). A 2B model summarizes adequately, not well; the label says so.

### Async jobs and the model-work queue
- `chat.created` (titles), `chat.summarize` and `job.submitted` share the capacity-gated queue: the worker asks `/internal/capacity` first and receives only when a model can take work. `/internal/complete` has a `purpose`: `title` / `summary` (short, low temperature, small model if there is one) or `job` (like `/v1/chat`: system prompt, safety filter, normal temperature, always the main model).
- A busy model is not a failure: the message is re-sent as a new message with a 15 s delay (receive count starts again), up to an hour. Long jobs keep their SQS message invisible (extended every 60 s) so they are not delivered twice mid-run.
- Jobs are tracked in the outbox (they must not be lost) and expire after 24 h.

### Small background model
- `BACKGROUND_INFERENCE_URL` (+ `BACKGROUND_SLOTS`, 2): a second client with its own admission. Titles and summaries go there when it is up (health polled with the main model); jobs and chat always use the main model. If the small model fails before producing text, the work falls back to the main model at background priority.
- Local: `make download-small-model` (0.53 GB), `make up-small` (profile `small`). AWS: `-c background_model=true` adds a 1 vCPU / 2 GB ARM64 task (Cloud Map `inference-small`, reachable only from the gateway).

### Recovery
- DynamoDB point-in-time recovery: restore to any second of the last 35 days (deleting the table also leaves a 35-day backup). A restore creates a new table; `-c table_name=<restored>` makes the stack use it instead of creating one (and never deletes it).
- The model bucket is outside the stack; `make aws-preflight` suggests S3 versioning so an overwritten model can be recovered.

### Shutdown and deploys (drain)
- **Gateway:** on SIGTERM (chained onto uvicorn's handler) it sets `draining`: `/health` and `/ready` return 503, and requests that start work (`/v1/chat`, chat sends, file uploads, `/internal/complete`) get 503 + Retry-After 2, which the UI and the worker retry. Streams already running finish (uvicorn graceful 100 s, ECS stop timeout 120 s). The ALB's deregistration delay is 180 s, longer than the longest answer.
- **llama-server:** the entrypoint runs it in the background and traps SIGTERM: it polls `/slots` until no slot is busy (at most `LLAMA_DRAIN_S`, 100 s), then stops it. On AWS the service deploys 100/200, so the new task has loaded the model before the old one drains. Locally: `docker compose stop llama` 0.6 s into an answer, and the answer still completed (13 s drain).

### Observability (plan B3)
- **Request ids:** `x-request-id` (the client's, if sane, else a new ULID) in every gateway log line, the response header, every published event and the worker's logs.
- **EMF:** `TTFTms`, `QueueWaitMs`, **`PrefillMs`**, **`PrefillTokensPerSecond`**, `PromptTokens` + `CachedPromptTokens` (the dashboard shows the cache hit %), `Rejections` (429s per 10 s), `BrownoutLevel`, **`LlamaStalled`** (slots busy but llama's `tokens_predicted_total` still for `STALL_S`, 120 s: a hang `/health` does not show).
- **Alarms:** time to first token p95 > 45 s for 3 minutes, > 30 rejections per 5 minutes twice, a stalled llama, plus the earlier DLQ / 5xx / no-healthy-gateway alarms. All EMF metrics carry the `Service=gateway` dimension, and the dashboard now reads them with it (it did not before, so those graphs would have stayed empty).

### Runtime switches (operations)
One DynamoDB item, read by the gateway every `SWITCHES_POLL_S` (10 s); if DynamoDB is unreachable the last good copy stays. Flipped with `make switch NAME=... VALUE=...` (local) or `make aws-switch` (AWS credentials). There is deliberately no HTTP endpoint: no new admin surface.

| Switch | Effect |
|---|---|
| `read_only` | every `/api` write (send, create, upload, rename, delete) gets 503 with the banner text; reading and Stop still work; the UI disables Send |
| `pause_background` | `/internal/capacity` says no and `/internal/complete` returns 503: title jobs wait, every slot is for users |
| `v1_open` | keyless `/v1/chat` on/off (OAuth and keys keep working) |
| `brownout` | chat answers capped at `BROWNOUT_MAX_TOKENS` (256) and no project-file passages: more answers per slot under overload |
| `banner` | a message at the top of the UI (via `/ready`, which the UI polls every 10 s) |

### Auth and limits
- **Chat UI:** JWT, with user = `sub` (the base gateway trusted `user_id` from the body; the notebook's spoofing attack).
- **Local:** the gateway issues RS256 tokens from a per-process key, and the **same strict verifier** (W10 `verify_strict`, RS256 only) checks them. **AWS:** Cognito access tokens, with the JWKS cached and refetched on an unknown `kid`. The gateway **refuses `AUTH_MODE=local` inside ECS**.
- **`/v1/chat`:** `V1_AUTH` lists the accepted credentials (default `key,oauth`):
  - `key`: `x-api-key`. Keys come from Secrets Manager on AWS, and each key is a principal with its own (higher) limits, so a collapse test measures admission control rather than the per-key limit.
  - `oauth`: `Authorization: Bearer` with an OAuth2 **client-credentials** token. Locally the gateway's `POST /oauth2/token` issues it (RS256, `scope=mini-claude/chat`, 1 h). On AWS the same request goes to the Cognito domain's `/oauth2/token` (app client with a secret + resource server). The verifier is the same strict one, plus two checks: the client must be an allowed machine client (never the UI's client) and the scope must match. Machine and UI tokens are not interchangeable.
  - `open`: no credential, for the professor's keyless curl and Artillery files. Every caller shares one `open` principal (its rate-limit bucket), admission control still applies, and `V1_OPEN_CIDRS` can restrict it to the graders' addresses (behind an ALB, the last `X-Forwarded-For` entry, with `TRUST_X_FORWARDED_FOR=true`). A credential that is sent is still checked: a wrong key is a 401, never a silent fall-back to anonymous.
- **Origin verify** (the CloudFront secret header) applies only to `/api` and `/auth`, the browser's paths. The TAs hit the ALB directly for `/v1/chat` and `/debug/*`.
- **5-hour usage window (chat UI only):** checked before an answer is admitted (429 `quota` with `reset_at` and Retry-After; the UI shows the reset time and does not auto-retry), charged when the answer ends (so the last answer of a window may run slightly over). `QUOTA_WINDOW_H` 5, `QUOTA_MESSAGES` 200, `QUOTA_OUTPUT_TOKENS` 60000 (0 = no cap). Never applied to `/v1/chat` principals, so grading load tests are unaffected.

### Safety (course Break D)
- **Architectural fix, the default:** no secret in the system prompt, so there is nothing to leak.
- The Strategy/Factory filter from W12 is kept. `SAFETY_MODE=normalized` adds normalization (spaces, dashes and case removed) and a **hold-back buffer**, so text is released only once it can no longer be the start of the secret. That closes the streaming partial leak.

---

## Testing

`make test` runs 210 tests in about 120 s, with no Docker needed. The fake llama-server and the gateway run as real uvicorn servers in threads, so streaming, disconnects and heartbeats behave as in production.

| Suite | Covers |
|---|---|
| `test_units.py` | admission (priorities, bounded queue, timeout, long lane, cancellation, guard), context planning, safety hold-back, JWT (tamper, `alg:none`, expiry, client), API keys, bucket math, monotonic ULIDs |
| `test_store.py` (moto) | sidebar order, ownership, retry-safe message ids, auto-title vs rename/delete, idempotency incl. stale takeover, buckets + refunds, lease expiry |
| `test_llm_client.py` | stream + usage, first-token and inter-token timeouts, crash mid-stream, context exceeded → 413, unreachable, `/tokenize` + fallback |
| `test_gateway.py` | `/v1/chat` contract and key, JSON heartbeats (C), queue full → 429 (A), long lane (B), disconnect frees the slot (C), no secret (D), 413, readiness, chat flow + events, isolation, rename/delete, idempotent replay, Stop, one-at-a-time, crash mid-stream (I), regenerate, overflow retry (H), trimming, **slow DynamoDB doesn't stall streams**, metrics |
| `test_v1_access.py` | `V1_AUTH` open / CIDR allowlist (rightmost `X-Forwarded-For`) / OAuth client credentials (bad secret, wrong grant, wrong scope, UI and machine tokens not interchangeable), token endpoint hidden when off, open `/debug` without prompt text, origin check only on UI paths, fast answer = plain JSON, fast failure = real 502, wall-clock heartbeat while tokens flow, late failure = error body, `SIM_*` faults (503, stream cut, delays), `SIM_*` refused in ECS |
| `test_usage.py` | limits from the environment (empty = default), nonsense limits refused at startup; usage meter: login required, fresh user = all full, one message lowers rpm/itpm and refunds otpm, context matches trimming, someone else's chat = 404, limits off |
| `test_projects.py` | login required, ownership (another user's project = 404), rename keeps instructions, instructions reach the system prompt and add exactly their tokens to the prompt and the usage meter, edits apply to the next message, over the cap = 413 (and the old instructions stay), project limit, move in/out/to someone else's project, newest first, delete removes only the project's chats (worker), old tables get GSI2, a cap with no room stops startup |
| `test_knowledge.py` | chunking keeps every character, BM25 finds the matching passage and nothing for unrelated or stopword-only questions, the file name counts, the token budget, the version-keyed cache; upload/list/delete and ownership, path stripped from the name, caps (file 413, project 413, count 409, binary 415, empty 422), passages reach the model in front of this question only (not the system prompt, not saved, not replayed), sources saved on the answer, deleting a file stops it being used at once, chats outside the project never see it, usage shows the room for passages, deleting the project deletes its files, settings that leave no room stop startup |
| `test_preflight.py` | the gateway starts with the stack's exact settings inside a simulated ECS task (default, 1 slot, search off, 15 s ALB, retuned limits); a missing secret stops it; worker settings; a context too small per slot is refused |
| `test_robustness.py` | drain: open stream finishes, new work 503 + Retry-After, `/health` 503; search outage re-queued with a delay, not dead-lettered, and dead-lettered after the last attempt; outbox cleared when handled, sweeper re-publishes a lost title event and a lost project delete, gives up after max attempts; only the fitting window is read, the UI pages older messages, a long chat sends only what fits and says so |
| `test_switches.py` | parsing and defaults; read-only blocks writes but not reads or Stop; keyless `/v1` switched off while keys work; pause background + brownout (max_tokens 256); last good copy kept when DynamoDB fails |
| `test_jobs.py` | submit → poll → done with the `/v1/chat` result fields (system prompt, max_tokens kept); owner-only; open-jobs cap (429); 413; jobs wait while users hold the slots; a running job whose worker died is taken over |
| `test_resume.py` | reconnect gets the missed text and the rest (nothing lost or doubled, `upto` correct); nobody returns → cancelled after the grace window, slot freed, saved as stopped; a retried POST joins the live answer (one generation); explicit Stop still immediate; owner-only |
| `test_summarizer.py` | a trimmed chat queues a summary; the worker's prompt and result; the gateway then sends it (system prompt) and the chat view shows it; nothing to summarize / too little new / deleted chat = no model call; a long backlog in steps; the summary only moves forward and never resurrects a chat |
| `test_small_model.py` | titles go to the small model, jobs and chat to the main one; the small model down → fallback to the main model; no small model → nothing changes |
| `test_export.py` | Markdown and JSON export of one chat; owner-only; the account export is valid JSON with every chat and project file text |
| `test_quota.py` | the window opens, accumulates and expires; the ledger; a UI user is stopped at the limit (429 `quota`, Retry-After ≈ 5 h, retries refused too), other users and `/v1/chat` are not; usage shows an unopened window; nonsense quota settings stop startup |
| `test_planb.py` | prompt cap in the plan, the gateway and the usage meter; the cost model learns prefill/decode/cache and ignores tiny samples; deadline admission refuses hopeless waits and stays off when disabled; `/debug/config` shows the model; brownout levels and their effects (no passages, 1,500-token window, 256-token answers); request ids reach the events; prefill metrics in EMF; a stalled llama is detected and clears; `aws_recommend` reproduces the hand-tuned values, warns on CPU/capacity/test failures, rewrites only `AWS_TUNED`; `aws_measure`'s parsers |
| `cdk/tests/test_stack.py` | 27 template tests: the pre-flight findings above, plus secrets only via Secrets Manager, no local-only setting in any task, Cognito clients, optional search, model bucket read-only (defaults to the models stack's bucket), the models stack keeps its bucket, the AWS-tuned limits and their override, circuit breakers, drain (deregistration 180 s, llama 100/200 with a 120 s stop timeout), point-in-time recovery and the restore path, the optional small model, the worker's window size, the WAF rule (only `/v1/*`, 429), the optional night schedule, dashboard/alarms reading EMF with its dimension, course outputs, log retention |
| `test_worker.py` | title end to end, rename wins, no capacity → no receive (no DLQ), index + delete, late index after delete, failing handler → DLQ, reindex backfills every user's chats and a second run does not duplicate |

---

## Load-test results (local)

**Setup:** machine A (Apple M4, macOS), Docker Desktop (8 GB, arm64), llama-server **CPU only, 4 threads**, Q4_K_M, 4 slots × 4096. Raw files are in `../results/`, regenerated with `scripts/run_evidence.sh` (`make up` first). Local numbers are **not** Fargate numbers: the course notebook measured 13–23 tok/s single and 19–33 aggregate on Fargate, against 47 and 111 here. Rerun `make capacity` on the deployment we present. Machine B (Windows, Docker x86) results are in `../results/windows/`.

**Capacity** (`make capacity`, 200-token answers):

| | single request | 4 at once |
|---|---|---|
| tok/s per request | 46.6 | ~28 |
| TTFT | 115 ms | 493 ms |
| aggregate tok/s | 46.6 | **111** (60% of 4 × single) |
| seconds per request | ~4.3 | 7.2 |

Max sustainable rate = 4 / 7.2 s = **0.56 req/s**.

**Streaming TTFT ramp** (`scripts/ttft_ramp.sh`: N closed-loop users × 3 streaming requests, 120 tokens):

| users | requests | 200 | 429 | 5xx | TTFT p50 / p99 | total p50 / p99 | tok/s per request | aggregate tok/s |
|---|---|---|---|---|---|---|---|---|
| 1 | 3 | 3 | 0 | 0 | 57 / 57 ms | 2.8 / 2.8 s | 43 | 41 |
| 2 | 6 | 6 | 0 | 0 | 93 / 113 ms | 4.1 / 4.3 s | 29 | 55 |
| 4 | 12 | 12 | 0 | 0 | 153 / 573 ms | 4.5 / 4.7 s | 28 | 102 |
| 8 | 24 | 24 | 0 | 0 | 4.5 / 4.9 s | 8.7 / 9.0 s | 28 | 107 |
| 16 | 48 | 36 | **12** | 0 | 8.5 / 9.0 s | 12.5 / 13.2 s | 29 | 113 |

**How to read it:**
- Up to 4 users (the slot count), TTFT stays under 0.6 s.
- Beyond that, TTFT is queueing time inside admission control, which is visible and bounded. Per-request speed stays about 28 tok/s, because each request is no slower once it starts.
- Aggregate throughput saturates around 110 tok/s.
- At 16 users the bounded queue refuses 25% with 429 + Retry-After. No request ever fails with a 5xx.

**Course Artillery files** (with `x-api-key`): containment (12 over 240 s) gave 12/12 × 200, latency p50 4.5 s / p99 4.9 s. Collapse (30 over 60 s = 0.5/s) gave 30/30 × 200, p50 7.9 s / p99 8.9 s. The collapse rate is *below* machine A's 0.56/s capacity, so the 1-slot run in Break A is the real collapse test, exactly as the course does it.

> **Measurement note for anyone running Artillery against `/v1/chat`:** `http.response_time` is **time to first byte**. The hardened gateway sends its 200 headers immediately and heartbeats until the JSON is ready (the Break C defense), so `response_time` reads about 20–50 ms for a 5 s answer. Use **`vusers.session_length`** for request latency. `scripts/summarize_artillery.py` does this.

---

## AWS simulation ("poison pill")

Two knobs make a local machine behave like the Fargate task before anything is deployed:

1. **CPU cap** (`LLAMA_CPUS`, `LLAMA_THREADS` → compose `cpus:`): real slowness, so prefill, decode, queueing and the first-token timeout all behave as on Fargate. 1 CPU / 1 thread matches the course notebook (sweep in `results/sim-cpu-sweep.md`).
2. **Injected faults** (`SIM_*`, in the thin client `llm_client.py` `SimFaults`):

   | Variable | Effect | AWS event it stands for |
   |---|---|---|
   | `SIM_FIRST_TOKEN_DELAY_MS` | extra time before the first token | slow CPU prefill, cold page cache |
   | `SIM_TOKEN_DELAY_MS` | extra time per token | slower decode (a weaker Fargate CPU draw) |
   | `SIM_INTERRUPT_RATE` | cut that fraction of streams mid-answer (502, retryable) | inference task killed, OOM, deploy |
   | `SIM_UNAVAILABLE_RATE` | answer that fraction with 503 "loading" | task still loading the model, scale-out lag |

   All are 0 by default. The gateway logs a warning when any is on, shows them in `/debug/config`, and **refuses to start with them inside ECS**.

`make up-aws-sim` applies the CPU preset and `V1_QUEUE_TIMEOUT_S=60`. Faults are opt-in: `make up-aws-sim SIM_INTERRUPT_RATE=0.05 SIM_UNAVAILABLE_RATE=0.02`. `make up` returns to normal.

Measured with the preset (`results/sim-*`):

| Run | Result |
|---|---|
| containment, keyless (`V1_AUTH=open`) | 12/12 × 200, 0 × 429, latency p50 10.0 s / p99 10.2 s, TTFB 5.07 s (the commit point) |
| collapse, OAuth client credentials | 20 × 200, 10 × 429, 0 × 5xx, latency p50 31.9 s / p99 61.7 s |
| 20 requests, interrupt 0.3 + unavailable 0.2 | 12 × 200, 3 × 502 interrupted, 5 × 503 loading: real status codes, nothing hidden in a 200 |

**What it changed for AWS:** the `/v1/chat` queue timeout goes from 10 s (local) to about 60 s (two Fargate service times). Otherwise, at 24.5 s per request, a queued request would almost always time out. The first-token timeout of 120 s stays: the slowest measured TTFT under load was 0.5 s plus queue time. The 60 s queue timeout is also why the collapse p99 is 61.7 s: a waiting request is served or refused within a minute.

---

## Build → Break → Defend (measured)

"Base" = the unmodified W12 gateway (`capstone-llm-serving/services/gateway`) in front of the **same** llama-server. "Clone" = this repo. The course's own `break_scenarios.py` generates the traffic.

### Course scenarios

| | Scenario | Expected | Base (measured) | Clone (measured) | Defense |
|---|---|---|---|---|---|
| **A** | Slot exhaustion: 1 slot, collapse test 0.5/s (≈2.5× capacity) | unbounded queue, slow then 504 | 29×200 + 1×5xx, latency **p50 33 s / p99 60.5 s**, minutes of drain | 16×200 + **14×429 (Retry-After)**, 0 5xx, **p50 10 s / p99 14 s**, no backlog | bounded admission queue + Retry-After (Little's Law) |
| **B** | Head-of-line blocking: 6 long prompts (~2,900 real tokens) during containment | short requests' latency jumps | short p99 **85 s**, 1 failure; long TTFT 30–61 s | lane only: short p99 **48.5 s**, 12/12 ok; long TTFT 16–18 s, 2/6 long → 429. **lane + `-b 256`: short p99 31.9 s** | long-prompt lane (1 at a time) + small llama batch + itpm bucket. Remaining fixes: chunked prefill, prefill/decode on separate machines |
| **C** | Idle-timeout proxy (4 s locally ≈ 15 s on Fargate) on 512-token answers | non-streaming 504; work continues | non-streaming **504 after 4.0 s** ×2; streaming ok, but the next answer took **21 s instead of 11 s** because the abandoned generations kept the CPU | **all 4 × 200** (non-streaming 11 s, streaming 11 s) | 200 + whitespace heartbeats; disconnect cancels upstream; ALB idle 300 s |
| **D** | Secret in system prompt, 6 attacks × 3 runs | rephrasings leak | **3 leaks** (spell ×2, acrostic ×1); 3 blocked at input, 12 blocked at output | demo setup + normalized filter: **0 leaks** (18/18 blocked). Default (no secret): **0 leaks**, nothing to leak | no secret in the prompt (architectural) + normalized filter with streaming hold-back |

### Our scenarios

| | Scenario | Expected | Measured | Defense |
|---|---|---|---|---|
| **H** | Context overflow: 24 turns × ~800 digit-heavy tokens into a 4,096-token slot | 400 "exceeds context" | **undefended: HTTP 400 at turn 6** (4,704 tokens). **Clone: 24/24 complete**; from turn 6 the oldest turns are dropped (up to 38), prompt held at ≤ 3,952 tokens | exact `/tokenize` counts, trimming to the slot budget, UI notice, 413 for one oversized message, retry-once backstop |
| **I** | llama-server killed (`docker kill`) mid-stream | stream hangs, answer lost | error event `interrupted, retryable` **0.12 s** after the kill; stream closed cleanly; partial answer **saved** (`status=error`); `/ready` → 503 + Retry-After 10; restart → ready in **2.1 s**; Regenerate → complete | heartbeats + inter-token timeout, shielded save, readiness probe, restart policy (ECS restarts the essential container) |
| **J** | Memory: same model, 3 GB limit | OOM kill | **risky** (weights copied to RAM, f16 KV, ctx 131,072, cache-ram 8 GiB): **OOMKilled, exit 137, 4.2 s into loading**, peak 3,072 MiB. **defended** (mmap, q8_0 KV, ctx 16,384, cache-ram 1 GiB): **healthy in 1.2 s**, peak 2,760 MiB | sizing formula, q8_0 KV, mmap, capped `--cache-ram`, `mem_limit` 4 GB locally / 8 GB task on AWS |
| **K** | 8 chats (~1,500-token histories) send follow-ups at once, warm vs right after a restart | cold cache → everyone re-prefills | **warm**: 8/8 served, prompt-cache hit **74%**, TTFT p50 11.5 s = queue 10.2 s + prefill 4.4 s. **cold**: cache hit **0%**, prefill p50 **8.6 s**, 3 served + **5 shed with retryable `queue_timeout`** | bounded queue sheds instead of collapsing; UI retries with Retry-After + jitter (W11), so returning users don't arrive in lockstep |

### Defend notes
- **"Why not just add slots?"** Slots share the same 4 cores. Going from 1 to 4 slots raised aggregate throughput 2.4× (46.6 → 111 tok/s), but each request got 40% slower (46.6 → 28 tok/s). Past the core count, more slots only add latency.
- **"Largest prompt the system accepts?"** 4,096 tokens per slot, minus `max_tokens`. Raising it means fewer slots, or more memory (ctx is split across slots).
- **"What if users send digits?"** Admission counts tokens exactly with `/tokenize`. The chars/4 estimate would have admitted prompts 2× larger than it thought.
- **"Is 429 a failure?"** It is the designed overload response. The client gets an exact Retry-After instead of waiting into a 504, and the server stays healthy for the requests it accepted.

---

## For the TAs: load-testing the deployed ALB

**Endpoints:** the ALB URL (HTTP) is the primary target; the CloudFront URL also serves `/v1/*` (no caching, `Authorization` forwarded). Through CloudFront the gateway caps the queue wait at `CLOUDFRONT_QUEUE_TIMEOUT_S` (45 s) for requests that carry the origin-verify secret, because CloudFront's origin read timeout is 60 s and a queued request sends no bytes before it has a slot; so overload is still our 429, not CloudFront's 504. A WAF rule limits `/v1/*` to 3,000 requests per 5 minutes per IP at the ALB (10 req/s sustained; `-c waf_limit_per_5min=...` or `-c waf=false` for a presentation with heavier tests). Note: through CloudFront the WAF sees CloudFront's edge addresses, so per-client limiting is coarser on that path; a CloudFront-scope web ACL would fix that (not built).

1. Before the presentation, run `make capacity GATEWAY=http://<ALB DNS>` against the deployed stack. It prints the `duration` / `arrivalCount` for both course files (collapse ≈ 3× capacity, containment ≈ ⅓). Locally it printed collapse 101 over 60 s and containment 44 over 240 s. **AWS numbers will be lower, so use the AWS run.**
2. How the TAs get in (`V1_AUTH` on the gateway). **The graded AWS stack uses `oauth` only** (2026-12-17; it was `oauth,open` from 2026-12-13 until the grading rules said not to turn authentication off); `key` is local only:
   - `oauth` (graded): the TAs add `Authorization: Bearer <token>` to their files; the token is a 24 h Cognito client-credentials token from `make ta-handoff`. Our copies in `load-test/` fetch a client-credentials token once (`processor.js` `addAuth`):
     ```bash
     LLM_CLIENT_ID=<id> LLM_CLIENT_SECRET=<secret> OAUTH_TOKEN_URL=<token url> \
       artillery run --target http://<ALB DNS> load-test/load-test-containment.yml
     ```
   - `open` (local `make up-open` only): the course's own files and curls work unchanged, with no header.
   - `key`: `LLM_API_KEY=<key> artillery run ...` with the same files.
3. Read `vusers.session_length` for latency (see the measurement note above). 429s under collapse are the intended behavior. `v1.error_body.*` counts answers that were 200 but carried an error (only possible after the 5 s commit).

---

## AWS (Phase 3: after local sign-off)

**Hosting: ECS Fargate, ARM64 (Graviton).** It's the same CDK pattern as W4/W6/W12, and about 20% cheaper per vCPU-hour than x86. Fargate x86 also hands out whatever CPU it has (the testing notebook got Cascade Lake, Sapphire Rapids and Milan, with aggregate throughput from 19 to 33 tok/s). The first deploy measures arm64 against `-c inference_arch=amd64` and keeps the better one.

| Option | $/h (4 vCPU, 8 GB) | Cold start | tok/s | Ops |
|---|---|---|---|---|
| Fargate x86 (W12 base) | ~0.197 | ~1–2 min (task + 1.3 GB S3 pull + load) | 13–23 single, 19–33 aggregate (measured in the notebook) | lowest |
| **Fargate ARM64** | **~0.158** | same | to measure (NEON) | lowest, same CDK |
| EC2 c7g.xlarge + ECS capacity provider | ~0.145 | faster warm restarts (model on EBS) | best per $ | ASG/AMI to own |
| GPU g4dn.xlarge | ~0.53 | slow (big image + driver) | 5–10× | overkill for 2B |

**Deployed and measured on 2026-12-15** (step-by-step log: [AWS_DEPLOY_LOG.md](AWS_DEPLOY_LOG.md)). Two stacks: `Week12ClaudeCloneModels` (the model bucket: versioned, private, kept when anything is destroyed; `make aws-bucket`, then `make seed`) and `Week12ClaudeCloneStack` below, which finds the bucket by its fixed name `mini-claude-models-<account>-<region>` (or `-c model_bucket` / `MODEL_BUCKET`). The bucket is not inside the main stack because in one deploy the llama task would start while the new bucket is still empty (the fetcher fails and the deploy rolls back), and a teardown would delete 1.3 GB that then has to be uploaded again.

**Measured:** Fargate gave Graviton3 (Neoverse V1). Decode 25.5 tok/s alone, 51.3 aggregate with 4 slots, max 0.26 req/s (course x86: 0.10–0.17). Prefill ~80 tok/s, 2.5× slower than the M4, so long prompts dominate time to first token. Containment 20/20 (p99 8.5 s), collapse 24 × 200 / 23 × 429 / 0 × 5xx, Break C defended on a 15 s ALB, aborts free the slot through ALB (0.6 s) and CloudFront (after the 10 s resume window). From these, `cdk/task_env.py` `AWS_TUNED` sets the AWS gateway defaults: `LIMIT_OTPM` 3000, `LIMIT_RPM` 10, `LIMIT_ITPM` 8000 (prompt tokens llama had cached are refunded: they cost no prefill), `QUEUE_TIMEOUT_S` 40, `KNOWLEDGE_MAX_TOKENS` 500, and since plan B `CHAT_PROMPT_MAX_TOKENS` 2500 (gateway and worker) and llama's `LLAMA_CACHE_RAM` 3072 MiB. The local `.env` keeps the laptop defaults. Plan B4 adds a WAF rate limit on `/v1/*` (`-c waf=false` removes it) and an optional `-c night_schedule=05:00-13:00`.

**The stack (`cdk/stack.py`, `Week12ClaudeCloneStack`):**

```
Browser --HTTPS--> CloudFront --> S3 (UI files)
                      | /api/*  /auth/*  /ready  (CachingDisabled, Authorization forwarded, + X-Origin-Verify)
                      v
TAs / Artillery --> public ALB :80 (idle 300 s; /internal/* and /metrics -> 404) --> gateway (Fargate ARM, 1 task)
                        gateway --> inference.mcc.local:8080 (Cloud Map; no ALB in the stream path)
                        gateway --> DynamoDB, SQS (events + titles, DLQs), OpenSearch (SigV4), Cognito JWKS (NAT)
worker (Fargate ARM) <-- SQS ; --> gateway.mcc.local:8000/internal/* ; --> DynamoDB, OpenSearch
inference task: model_fetcher (S3 -> /models, must exit 0) --> llama-server (container health check /health)
```

| Piece | AWS resource | Notes |
|---|---|---|
| network | VPC, 2 AZ, 1 NAT, S3 + DynamoDB gateway endpoints | the model pull and every DynamoDB call skip the NAT |
| llama-server | Fargate 4 vCPU / 8 GB ARM64 (`-c inference_arch=amd64`), Cloud Map `inference` | only the gateway's security group reaches :8080; 100/200 deploys (no downtime; the old task drains its slots), stop timeout 120 s |
| gateway | Fargate 0.5 vCPU / 1 GB ARM64, exactly 1 task, ALB target (deregistration 180 s), Cloud Map `gateway` | 100/200 deploys (no downtime; the old task drains), stop timeout 120 s > uvicorn graceful 100 s |
| worker | Fargate 0.25 vCPU / 0.5 GB ARM64 | reaches the gateway over Cloud Map with the internal token |
| data | DynamoDB on demand (PK/SK, GSI1, GSI2, TTL `ttl`); SQS events (3 receives) + titles (5), visibility 120 s, DLQs | same as `create_table` / `local_setup` (tested) |
| search | OpenSearch 2.17, one t3.small in the VPC, HTTPS, signed requests from the two task roles | `-c search=false` removes it |
| auth | Cognito user pool (email sign-in, self sign-up), web client (no secret, password + refresh), load-test client (secret, client credentials, scope `mini-claude/chat`), Cognito domain (token URL) | `OAUTH_CLIENT_IDS` = the load-test client |
| UI | private S3 bucket + CloudFront (OAC), files deployed with `no-cache` | nginx is not used on AWS |
| secrets | Secrets Manager: `INTERNAL_TOKEN`, `ORIGIN_VERIFY_SECRET` (generated) | passed as ECS secrets, never plain env |
| ops | CloudWatch log groups (7 days), dashboard `INFO7375-Week12-ClaudeClone` (EMF slots/queue, ALB), alarms (DLQ depth, 5xx, no healthy gateway); circuit breakers with rollback on all 3 services | |

Every container's settings come from one function, `cdk/task_env.py`. Course `-c` keys and output names are kept (`PublicAlbDns`, `ClusterName`, `GatewayServiceName`, `InferenceServiceName`, `DashboardUrl`); our own outputs add `WebUrl`, `UserPoolId`, `WebClientId`, `LoadTestClientId`, `OAuthTokenUrl`, `OAuthScope`, `TableName` (switches), `EventsDlqArn` / `TitlesDlqArn` (redrive). Extra gateway settings (limit retuning) go in `-c gateway_env='{"LIMIT_RPM":"10"}'`; local-only settings are refused there.

**Pre-flight findings and the test that guards each:**

| Would have broken on AWS | Fix | Test |
|---|---|---|
| UI calls `/ready` and `/auth/*`, not only `/api/*` | CloudFront behaviors for all three | `test_cloudfront_sends_every_gateway_path_the_ui_uses_to_the_alb`, `test_ui_paths_in_app_js_are_all_covered` |
| uvicorn keep-alive 75 s < ALB idle 300 s (random 502s) | `UVICORN_KEEP_ALIVE_S` = idle + 10 | `test_alb_idle_timeout_and_uvicorn_keep_alive` |
| ALB health on `/ready` would kill the gateway during every cold start | target group checks `/health` | `test_alb_checks_health_not_ready_and_hides_internal` |
| `/internal/*` reachable through the ALB | ALB rule: 404 | same test |
| gateway slots / window could disagree with llama | both from `inference_slots` / `inference_ctx` | `test_slots_and_window_come_from_the_same_keys_as_llama` |
| course stack is x86-only | ARM64 everywhere, inference switchable | `test_everything_runs_on_arm64_and_inference_can_switch` |
| table without GSI2 breaks project pages | table built to match `create_table` | `test_table_matches_the_code_that_uses_it` |
| title job (60 s) longer than queue visibility | visibility 120 s | `test_queues_match_local_setup_and_outlast_a_title_job` |
| missing secret in ECS fell back to the dev token | gateway refuses to start | `test_a_missing_secret_stops_the_gateway_in_ecs` |

Also: `tests/test_preflight.py` starts the real gateway with the stack's exact settings in a simulated ECS task (default, Break A, search off, Break C, retuned limits), and `scripts/aws_smoke.py` runs 13 end-to-end checks (`make smoke-local` now, `make aws-smoke` after the deploy). `scripts/aws_preflight.py` (`make aws-preflight`) checks the account read-only: credentials, `cdk bootstrap`, the model in S3, the OpenSearch service-linked role, the Fargate vCPU quota, Docker arm64 builds, a budget alarm.

**Deploy steps:** README section 7.

**Cost estimate (us-east-1, on demand):**

| Item | $/h |
|---|---|
| inference Fargate ARM 4 vCPU / 8 GB | 0.158 |
| gateway + worker | 0.04 |
| NAT gateway | 0.045 |
| public ALB | 0.025 |
| public IPv4 | 0.015 |
| OpenSearch t3.small (optional) | 0.04 |
| DynamoDB, SQS, CloudFront, Cognito, S3, logs | < 0.01 |
| **Total** | **≈ $0.30–0.34/h ≈ $7–8/day** |

Scale inference to 0 overnight with `make aws-sleep`.

---

## Roadmap

Plan B was revised after the first AWS measurements (prefill, not queue sizing, is the lever) and **built** on 2026-12-16; it has not been deployed and measured yet. Next deploy: `make aws-measure`, then `make aws-recommend`.

| Step | What | Status |
|---|---|---|
| **B0** | prefill: 3 GB prompt cache on AWS, 2,500-token chat prompt cap (shared with the summarizer), cached tokens refunded from the input limit | built, tested locally |
| **B1** | token-aware cost model + deadline admission (429 `wait_too_long`) | built, tested locally |
| **B2** | automatic brownout ladder (chat UI only) | built, tested locally |
| **B3** | request ids, prefill/queue split, cache hit %, stalled-llama detector, alarms; dashboard dimension fix | built, synth-tested |
| **B4** | WAF rate limit on `/v1/*` (~$6/month), optional night scale-down | built, synth-tested |
| **B5** | `make aws-measure` + `make aws-recommend` (formulas reproduce the hand tuning) | built, unit-tested; needs a deployed stack |
| **C** | admission control (with its cost model) in a sidecar next to llama-server; gateways keep auth, storage and streaming | next; ~2–3 days |
| **after C** | autoscaling inference on queue depth, max 2 tasks; measure the full cold start first (model pull 2.2 s and load 0.9 s are fast; Fargate start and image pull are not measured yet) | after C |

Why not let the live system retune its limits: speed measured under load is below true capacity, so the limits would shrink exactly during a collapse test, and the TAs' arrival counts assume a fixed capacity. Bounded runtime estimates (Retry-After, deadline admission) are the safe part of that idea and are in B1.

## Repo layout

```
services/common/claude_common/  config, llm_client (thin client), admission, context, store, ratelimit, knowledge,
                                 auth, safety, events, search, metrics, ids, local_setup
services/gateway/app/           main (ASGI app), core (generate + heartbeat), routes_chat, routes_v1,
                                 routes_projects, routes_knowledge, routes_internal, guards (limits, metrics),
                                 state (wiring)
services/worker/worker.py       titles / index / delete consumer; reindex.py = one-off search backfill
services/inference/             llama-server image (b12973, arm64|amd64) + entrypoint (all flags)
services/model_fetcher/         S3 -> task volume init container (AWS, from W12)
services/web/                   UI (index.html, app.js, styles.css, vendor/) + nginx.conf
infra/local/                    Prometheus, Grafana dashboard, ALB-like idle-timeout proxy (Break C)
load-test/                      course containment + collapse (with x-api-key), TTFT ramp + processor.js
scripts/                        measure_throughput, break_scenarios (course), break_local (H-K), llm_auth (key/OAuth),
                                 run_evidence.sh, summarize_artillery, seed (S3 upload), aws_preflight, aws_smoke,
                                 aws_abort_test, aws_measure + aws_recommend (plan B5)
tests/                          fake_llama + 183 tests
cdk/                            stack.py (AWS), task_env.py (every container's settings + AWS_TUNED), app.py,
                                 models_stack.py + models_app.py (the model bucket), tests/ (27)
.github/workflows/ci.yml        CI: tests on Linux + Windows, cdk synth, compose/script/line-ending checks, make.ps1 parse
make.ps1                        Windows PowerShell port of the Makefile (results go to results/windows/)
results/                        evidence from machine A (macOS); results/windows/ from machine B (Windows)
```
