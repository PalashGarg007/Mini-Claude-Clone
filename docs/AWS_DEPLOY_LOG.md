# AWS deploy and tuning log

Every AWS step of the first deploy-and-tune round, in order: the command, what it did, and a short
summary of its output. Account id and secrets are redacted (`<account>`). Times are local (Dec 2026).

Billing: the main stack costs about **$0.30–0.34/h** from the moment it is deployed until
`make aws-sleep` (llama-server to 0) or `make aws-destroy`. The model bucket stack costs cents per month.

| # | When | Step | Command | Result |
|---|---|---|---|---|
| 0 | 12-15 | Who and where | `aws sts get-caller-identity`, `aws configure get region`, `aws cloudformation describe-stacks --stack-name CDKToolkit` | IAM user in account `<account>`, region **us-east-1**; CDK bootstrap stack present (`UPDATE_COMPLETE`), so no `cdk bootstrap` needed |
| 1 | 12-15 | Model bucket (own stack, kept on destroy) | `make aws-bucket` | stack `Week12ClaudeCloneModels` created in 35 s: bucket `mini-claude-models-<account>-us-east-1` (private, SSE-S3, TLS only, versioned, old versions expire after 30 days, `Retain`) |
| 2 | 12-15 | Upload the models | `make seed`, `make seed-small` | `models/Qwen3.5-2B-Q4_K_M.gguf` 1,280.8 MB in 211 s (~6 MB/s); `models/Qwen3.5-0.8B-Q4_K_M.gguf` 532.5 MB in 42 s |
| 3 | 12-15 | Account pre-flight (read-only) | `make aws-preflight` | **8/8 pass**: credentials, CDK bootstrap, model in S3 (1.28 GB), bucket versioning on, OpenSearch service-linked role present, Fargate quota 30 vCPU (needs 9.25), Docker builds arm64, 1 budget alarm |
| 4 | 12-15 | Deploy the main stack (**billing starts**) | `make aws-deploy` | `Week12ClaudeCloneStack` created in **1,271 s (21 min)**, no failures: 4 ARM64 images built and pushed, VPC/NAT, DynamoDB (PITR), 2 SQS + DLQs, Cognito (pool, web + load-test clients, domain), OpenSearch 2.17 (slowest part), ECS services (llama, gateway, worker), ALB, CloudFront, dashboard + alarms. Outputs in `results/aws-outputs.json` (git-ignored); web UI on a `*.cloudfront.net` URL |
| 5 | 12-15 | Smoke test on AWS | `make aws-smoke` (throwaway Cognito user, deleted after) | **17/17 pass** in 21 s: CloudFront page + `/auth/config` (cognito), model ready, ALB refuses `/api` without the CloudFront secret (403) and hides `/internal` (404), `/debug/slots` = 4, `/v1/chat` keyless 200 / bad token 401 / Cognito client-credentials 200, chat stream through CloudFront (23 deltas, 1.5 s), auto title (SQS → worker → gateway), search, project file as a source, slot freed after closing the stream, deletes, both DLQs empty, EMF metrics in CloudWatch |
| 6 | 12-15 | Cold start pieces | CloudWatch logs (`model_fetcher`, `llama`) | model pulled from S3 in **2.2 s (580 MB/s)** through the S3 gateway endpoint; llama-server "model loaded" **0.9 s** after start (4 slots × 4,096 tokens, q8_0 KV) |
| 7 | 12-15 | Which CPU | one-off `aws ecs run-task` of the inference task definition, fetcher command overridden to print `/proc/cpuinfo` (exits on purpose, so llama never starts) | `CPU implementer 0x41, CPU part 0xd40` = **Arm Neoverse V1 = Graviton3** (SVE, bf16, i8mm). One sample: Fargate does not promise the generation |
| 8 | 12-15 | Capacity (keyless, like the TAs) | `make aws-capacity` | one at a time **25.5 tok/s** (8.0 s / 200 tokens, TTFT 60 ms); 4 at once **13.5 tok/s each, 51.3 aggregate** (15.6 s / request, 50% scaling); **max sustainable 0.26 req/s**. Course x86 notebook: 12.8–22.9 single, 19–33 aggregate, 0.10–0.17 req/s. TA settings: collapse **60 s / 47**, containment **240 s / 20** |
| 9 | 12-15 | Course load tests at the measured rates (defaults) | `make aws-loadtest CONTAINMENT=240:20 COLLAPSE=60:47 TAG=-v1` (keyless, like the TAs) | containment **20/20 200**, 0 × 429, p50 / p99 **8.2 / 8.4 s**; collapse **24 × 200, 23 × 429, 0 × 5xx**, p50 / p99 15.5 / 49.5 s (accepted requests wait in the 8-deep queue, the rest get a fast 429 + Retry-After). `results/aws/loadtest-v1.md` |
| 10 | 12-15 | Streaming TTFT ramp | `make aws-ttft-ramp` | 1 / 2 / 4 users: TTFT p50 0.16 / 0.21 / 0.28 s, aggregate 25 / 26 / 49 tok/s; 8 users: TTFT 9.8 s (second round of 4), 50 tok/s; 16 users: 36 × 200, 12 × 429, TTFT 19.0 s, 51 tok/s. Two users get no more aggregate throughput than one. `results/aws/ttft-ramp.md` |
| 11 | 12-15 | Client abort + resume through the real proxies | `scripts/aws_abort_test.py` | `/v1/chat` stream closed after the first token: slot free in **0.6 s** (ALB passes the disconnect). Chat UI through CloudFront: still generating at 3 s (resume window), slot free at **10.2 s**. Resume through CloudFront: completed, joined text = saved answer. `results/aws/abort-test.json` |
| 12 | 12-15 | Break C setup: ALB idle timeout 15 s | `make aws-deploy STACK_ARGS="-c alb_idle_timeout_s=15"` | update in **184 s**; ALB `idle_timeout.timeout_seconds` = 15, gateway keep-alive 25 s (rolling gateway replacement with drain) |
| 13 | 12-15 | Course Break C on the real ALB | `ALB_DNS=<alb> python scripts/break_scenarios.py run C` | 512-token answers (~20 s) **without streaming: 200 after 21.2 s and 20.5 s** (the base gateway gets a 504 at 15 s; ours sends a whitespace heartbeat every 5 s); streaming: 200, first byte 0.1 s. `HTTPCode_ELB_504_Count` = no data (0) for the window |
| 14 | 12-15 | Prefill speed (reading the prompt) | `/v1/chat` with 437 / 1,324 / 2,626-token prompts and `max_tokens: 1` (token counts from the same tokenizer) | AWS Graviton3: **85 / 83 / 76 tok/s** (TTFT 5.1 / 16.0 / 34.5 s). Same prompts on machine A (M4, 4 threads): 202 / 211 / 192 tok/s. Prefill is **2.5× slower** on AWS while decode is ~1.5× slower, so long prompts dominate TTFT. `results/aws/prefill.json` |
| 15 | 12-15 | Tuning decision (code, no AWS call) | `cdk/task_env.py` `AWS_TUNED`; cached-token refund in the gateway | AWS gateway defaults from the measurements: `LIMIT_OTPM` 8000 → **3000** (the cluster makes ~3,080 output tokens/min), `LIMIT_RPM` 20 → **10** (~15.6 answers/min in all), `LIMIT_ITPM` 40000 → **8000** (prefill ~4,800 tokens/min; tokens llama had cached are now refunded), `QUEUE_TIMEOUT_S` 20 → **40** (8th in line waits ~31 s), `KNOWLEDGE_MAX_TOKENS` 800 → **500** (~1.2 s TTFT per 100 tokens). 187/187 tests pass |
| 16 | 12-15 | Deploy the tuned version (idle timeout back to 300 s) | `make aws-deploy` | update in **449 s**; ALB idle 300 s; a signed-in user's `/api/usage` shows rpm 10 / itpm 8,000 / otpm 3,000, 5-hour window 200 messages / 60k output tokens |
| 17 | 12-15 | Smoke test after tuning | `make aws-smoke` | **17/17 pass**; the Stop check now uses a long answer: still generating at 2 s, slot free at 11.9 s (the 10 s resume window) |
| 18 | 12-15 | Course load tests after tuning | `make aws-loadtest CONTAINMENT=240:20 COLLAPSE=60:47 TAG=-v2` | same as before tuning (the tuning only touched chat-UI limits, not `/v1/chat`): containment **20/20**, p50 / p99 **8.4 / 8.5 s**; collapse **24 × 200, 23 × 429, 0 × 5xx**, p50 / p99 14.0 / 52.6 s; no `v1.error_body`. `results/aws/loadtest-v2.md` |

## Summary of the round

- **Working on AWS:** every path in the smoke test (17/17), course Break C defended on a real 15 s ALB, client aborts free the slot through ALB (0.6 s) and CloudFront (after the 10 s resume window), resume works through CloudFront.
- **Hardware:** Fargate 4 vCPU ARM64 gave Graviton3 (Neoverse V1). Decode 25.5 tok/s alone, 51 aggregate, max 0.26 req/s: better than the course's x86 runs (0.10–0.17 req/s).
- **Bottleneck found:** prefill is ~80 tok/s (2.5× slower than the M4), so long prompts dominate time to first token: a full 3,500-token window costs ~45 s before the first token.
- **TA numbers:** `load-test.yml` duration 60, arrivalCount 47; `load-test-containment.yml` duration 240, arrivalCount 20.
- **Tuned:** chat-UI limits now match the cluster (rpm 10, itpm 8,000 with cached-token refund, otpm 3,000), chat queue timeout 40 s, file passages 500 tokens.
- **Times:** first deploy 21 min (OpenSearch is most of it), later updates 3–8 min.

## Teardown

| # | When | Step | Command | Result |
|---|---|---|---|---|
| 19 | 12-15 | Destroy the main stack (**billing stops**) | `make aws-destroy` | `Week12ClaudeCloneStack: destroyed`. Checked afterwards: 0 ECS clusters, 0 NAT gateways, 0 elastic IPs, 0 load balancers, 0 OpenSearch domains, 0 DynamoDB tables of ours (the table's point-in-time recovery leaves a 35-day system backup) |
| 20 | 12-15 | What is left on purpose | `aws cloudformation list-stacks`, `aws ecr describe-images`, `aws logs describe-log-groups` | `Week12ClaudeCloneModels` (the model bucket, ~1.8 GB, ~$0.04/month) so the next deploy skips the upload; CDK's image repository (2.06 GB, ~$0.21/month), reused by hash so the next deploy skips most image pushes; 7 empty log groups (4 ECS groups expire their data after 7 days; 3 CDK helper Lambda groups) |

| 21 | 12-15 | Remove everything else (on request) | see below | **CDK caches (shared with other course projects, so only our items):** 6 images this project pushed today deleted from the CDK image repository (4 matched the current deploy manifest, 2 were the gateway and worker images of the first deploy, named in its log; 17 older images of other projects untouched), 9 files deleted from the CDK assets bucket (7 in our manifests, 2 = the CloudFormation templates of the first two deploys, matched by time and size). **Model bucket:** `Week12ClaudeCloneModels` stack deleted (the bucket survives it by design), then the bucket emptied (2 object versions) and deleted. **Logs:** 7 log groups deleted. **Secrets:** already removed with the main stack |
| 22 | 12-15 | What cannot be removed | `aws dynamodb delete-backup` | the table's point-in-time-recovery **system backup** is refused by AWS ("User is not allowed to delete the system backup"); it expires by itself on **2027-01-19** and holds only test chats (a few KB) |
| 23 | 12-15 | Final sweep | list stacks, buckets, CloudFront, Cognito, ECS, DynamoDB, SQS, OpenSearch, NAT, EIP, ALB, VPC, logs, secrets | **all 0**. Left untouched on purpose because they are account-wide and older than this project: the `CDKToolkit` bootstrap stack and its repositories, the budget alarm, the OpenSearch service-linked role |

**To deploy again from zero:** `make aws-bucket`, `make seed` (and `make seed-small`), `make aws-deploy`, `make aws-smoke`. The local `results/aws-models-outputs.json` still names the deleted bucket; `make aws-bucket` rewrites it.

## Round 2 (2026-12-16): full re-check after plan B

Same rules as round 1: Claude runs the commands, every step is logged here, account id and secrets redacted.
Code: `main` at `9cd5959` (PR #2 merged: plan B B0–B5, CloudFront `/v1` queue cap, WAF 3,000 / 5 min).
Before any AWS call: `make test` **206 passed**, `make cdk-synth` **36 passed**, no warnings.

| # | When | Step | Command | Result |
|---|---|---|---|---|
| 24 | 12-16 | Model bucket (from zero: round 1 removed everything) | `make aws-bucket` | `Week12ClaudeCloneModels` created in **35 s** |
| 25 | 12-16 | Upload the models | `make seed`, `make seed-small` | 2B model 1,280.8 MB in **100 s** (~13 MB/s, twice round 1); 0.8B model 532.5 MB in 45 s |
| 26 | 12-16 | Account pre-flight (read-only) | `make aws-preflight` | **8/8 pass** (credentials, bootstrap, model 1.28 GB, versioning, OpenSearch role, Fargate 30 vCPU quota vs 9.25 needed, arm64 builds, budget alarm) |
| 27 | 12-16 | Deploy the main stack (**billing starts**) | `make aws-deploy` | `Week12ClaudeCloneStack` created in **1,161 s (19 min)**, no failures (round 1: 21 min); same resources as step 4 plus the plan B pieces (WAF web ACL on the ALB, `/v1/*` CloudFront behavior, new EMF metrics on the dashboard) |
| 28 | 12-16 | Smoke test | `make aws-smoke` | **18/18 pass** in 29 s (the new check: keyless `/v1/chat` through CloudFront, 200). Stream through CloudFront 26 deltas in 1.5 s; Stop frees the slot at 11.6 s (still generating at 2 s, then the 10 s resume window); both DLQs empty; EMF metrics present incl. `CachedPromptTokens`, `LlamaStalled`, `QueueWaitMs` |
| 29 | 12-16 | WAF in place (read-only) | `aws wafv2 list-web-acls` / `get-web-acl` / `list-resources-for-web-acl` | web ACL `V1RateLimit-…`, rule `keyless-v1-per-ip`: **3,000 requests / 300 s per IP**, blocked requests get **429**; attached to **1** ALB (the public one) |
| 30 | 12-16 | Whole measurement round | `make aws-measure` (559 s: CPU 58 s, capacity 36 s, prefill 49 s, smoke 29 s, course load tests 386 s) | **CPU: Graviton4 (Neoverse V2)**, SVE: a newer generation than round 1's Graviton3, on the same task definition (Fargate does not promise one). **Capacity:** one at a time **29.2 tok/s**, 4 at once **60.1 aggregate**, max **0.301 req/s** (round 1: 25.5 / 51.3 / 0.26). **Prefill 94 tok/s** (4,522 uncached prompt tokens in 47.9 s, llama-server's counters; round 1 ~80). Smoke **18/18**. Course tests at the new TA numbers: containment 240 s / 24 → **24 × 200**, 0 × 429, 0 × 5xx, p50 / p99 7.3 / 7.6 s; collapse 60 s / 55 → **26 × 200, 29 × 429, 0 × 5xx**, p50 / p99 0.2 / 43.9 s (the 429s come back at once). `results/aws/measure-2026-12-16T2352Z/`, `results/aws/loadtest-2026-12-16T2352Z.md` |
| 31 | 12-16 | Recommended limits | `make aws-recommend` | `LIMIT_OTPM` 3000 → 3500, `LIMIT_RPM` 10 → 12, `LIMIT_ITPM` 8000 → 9000, `QUEUE_TIMEOUT_S` 40 → 35, `CHAT_PROMPT_MAX_TOKENS` 2500 → 2750, `KNOWLEDGE_MAX_TOKENS` 500 → 600; TA numbers collapse **60 s / 55**, containment **240 s / 24**. **Not applied:** these assume Graviton4, and round 1 got Graviton3 from the same task definition, so `AWS_TUNED` keeps the Graviton3 values (safe on both); the CPU sample after the next deploy decides which TA numbers to hand over |
| 32 | 12-16 | Streaming TTFT ramp (Artillery) | `make aws-ttft-ramp` (203 s) | 1 / 2 / 4 users: TTFT p50 **0.27 / 0.23 / 0.34 s**, aggregate 27 / 28 / 55 tok/s; 8 users: TTFT 8.5 s (second round of 4), 57 tok/s; 16 users: **36 × 200, 12 × 429, 0 × 5xx**, TTFT 16.2 s, 60 tok/s. `results/aws/ttft-ramp.md` |
| 33 | 12-16 | Client abort + resume through the real proxies | `scripts/aws_abort_test.py` (27 s) | `/v1/chat` closed after the first token: slot free in **0.7 s**. Chat UI through CloudFront: still generating at 3 s (resume window), slot free at **12.3 s**. Resume: 200, complete, joined text = saved answer. `results/aws/abort-test.json` |
| 34 | 12-16 | Plan B metrics in CloudWatch (last 70 min, all tests above) | `cloudwatch get-metric-statistics`, namespace `INFO7375/ClaudeClone`, `Service=gateway` | `Rejections` **41** (= 29 collapse + 12 ramp 429s), `AdmissionQueued` max **8** (the queue cap), `QueueWaitMs` max 28.9 s (under the 40 s timeout), `PrefillTokensPerSecond` avg **98.8**, `PrefillMs` max 29.6 s, `CachedPromptTokens` 6,855 (refunded from ITPM), `OutputTokens` 22,366, `LlamaStalled` max **0**, `BrownoutLevel` no data (the ladder is chat-UI only and these tests load `/v1/chat`; it is covered by `tests/test_planb.py`, not on AWS) |
| 35 | 12-16 | Destroy the main stack (**billing stops**) | `make aws-destroy` | `Week12ClaudeCloneStack: destroyed` in **1,466 s (24 min)**; deployed for about 1 h 50 min in all (~$0.60) |
| 36 | 12-16 | Remove everything else (as asked: "destroy the full stack after all the tests are completed") | CloudFormation, S3, ECR, logs | `Week12ClaudeCloneModels` stack deleted, then the model bucket emptied (2 object versions) and deleted. **CDK caches, only this deploy's items** (hashes taken from `cdk.out/Week12ClaudeCloneStack.assets.json` before the destroy): 4 of 4 images deleted from the CDK image repository (21 → 17; the 17 are other projects'), 6 of 6 asset files deleted, plus the model bucket stack's template (the only other file written today, checked to hold just the bucket and its policy). 7 log groups deleted |
| 37 | 12-16 | Final sweep | stacks, buckets, CloudFront, Cognito, ECS, DynamoDB, SQS, OpenSearch, NAT, EIP, ALB, VPC, WAF, logs, secrets, dashboards, alarms | **all 0**. Left by AWS and not deletable: one DynamoDB point-in-time-recovery **system backup per round** (round 1 expires 2027-01-19, round 2 expires **2027-01-20**; test chats only, a few KB). Untouched on purpose: `CDKToolkit`, the budget alarm, the OpenSearch service-linked role |

### Summary of round 2

- **Everything works after plan B:** smoke 18/18 (twice), course containment 24/24 and collapse 26 × 200 + 29 fast 429 with **0 × 5xx**, TTFT ramp 0 × 5xx up to 16 users, aborts free the slot (0.7 s ALB, 12.3 s through CloudFront's resume window), resume works, WAF attached at 3,000 / 5 min.
- **Hardware changed under the same task definition:** Graviton4 this time (round 1 Graviton3): +15% single, +17% aggregate, max 0.301 vs 0.26 req/s, prefill 94–99 vs ~80 tok/s. Fargate does not promise a generation, so the TA numbers must come from the CPU sample of the deploy the TAs will test: **Graviton3 → 60 s / 47 and 240 s / 20; Graviton4 → 60 s / 55 and 240 s / 24.**
- **Limits:** `AWS_TUNED` left at the Graviton3 values (safe on both); `make aws-recommend --apply` is the one-step change if a Graviton4 deploy is kept.
- **Not exercised on AWS:** the brownout ladder (chat-UI load only; covered by unit tests) and the CloudFront `/v1` 45 s cap (the TA tests hit the ALB directly).
- **Times:** deploy 19 min, measure 9 min, destroy 24 min.

## Round 3 (2026-12-17): the graded deploy

Changes before deploying, from the course's grading rules ("students need to make sure Pranav can authenticate if they have security layer: Not turn authentication off, really authenticate"):
- **`/v1/chat` is OAuth only on AWS** (`v1_auth` `oauth,open` → `oauth`): a request without a token gets 401. The TAs get `Authorization: Bearer <token>` (Cognito client credentials, scope `mini-claude/chat`), now valid **24 h** (`-c loadtest_token_hours=24`, was 1 h), plus the client id/secret to mint another.
- The AWS load tools send that token: `scripts/aws_auth_env.py` wraps `aws-capacity`, `aws-loadtest`, `aws-ttft-ramp`; `aws_measure.py` uses it for capacity and prefill. The secret is never printed.
- `make ta-handoff TEAM=...` writes the six items the TAs asked for to `results/aws-handoff.md` (git-ignored, mode 600). `make submission-zip` builds the Canvas zip (250 files, 3.3 MB; nothing git ignores, so no `.env`, keys, models or AWS outputs).
- Smoke test: new check that the token also works through CloudFront.
- Before any AWS call: `make test` **210 passed**, `make cdk-synth` **36 passed**. The hand-off was run end to end against the local stack first (class request 200, `Target:` not localhost).

| # | When | Step | Command | Result |
|---|---|---|---|---|
| 38 | 12-17 | Model bucket | `make aws-bucket` | `Week12ClaudeCloneModels` created in **35 s** |
| 39 | 12-17 | Upload the models | `make seed`, `make seed-small` | 2B model in **126 s**, 0.8B model in 64 s |
| 40 | 12-17 | Account pre-flight (read-only) | `make aws-preflight` | **8/8 pass** |
| 41 | 12-17 | Deploy the graded stack (**billing starts; stays up for class**) | `make aws-deploy` (defaults: `v1_auth=oauth`, `loadtest_token_hours=24`) | `Week12ClaudeCloneStack` created in **1,235 s (21 min)**, no failures |
| 42 | 12-17 | Smoke test | `make aws-smoke` | **18/18 pass** in 30 s: `/v1/chat` **without a token 401**, bad token 401, client-credentials token 200, **token through CloudFront 200**; stream through CloudFront 35 deltas in 2.0 s; title, search, project file, Stop (slot free 11.6 s), deletes, DLQs empty, EMF metrics |
| 43 | 12-17 | Whole measurement round, with the load-test token | `make aws-measure` (570 s) | **Graviton4 (Neoverse V2)** again; one at a time **24.8 tok/s**, 4 at once **58.2 aggregate**, max **0.292 req/s**; prefill **91 tok/s**; smoke 18/18; containment 240 s / 23 → **23 × 200**, 0 × 429, 0 × 5xx, p50 / p99 8.4 / 8.5 s; collapse 60 s / 53 → **25 × 200, 28 × 429, 0 × 5xx**, p50 / p99 0.2 / 44.8 s. No 401s: Artillery authenticated through `aws_auth_env.py`. `results/aws/measure-2026-12-17T1459Z/`, `results/aws/loadtest-2026-12-17T1459Z.md` |
| 44 | 12-17 | TA hand-off | `make ta-handoff TEAM="Palash Garg, Justyce Goode"` | minted a 24 h token (valid until **2026-12-18 15:09 UTC**); class request **with the token 200** in 8.5 s (200 tokens), **without it 401** (a few minutes after the collapse test: the TAs' drain check); `measure_throughput.py` with `ALB_DNS` set, `Target:` = the ALB: 24.9 tok/s single, 59.0 aggregate, **0.295 req/s**; specs **collapse 60 s / 54** (0.90 req/s, 3.0×), **containment 240 s / 23** (0.096 req/s, 0.32×). Written to `results/aws-handoff.md` (git-ignored, mode 600) |
| 45 | 12-17 | TA simulation | the course `load-test.yml` without our processor, one `Authorization: Bearer <token from the hand-off>` header added, 3 arrivals | **3/3 × 200**, 0 failed: a TA with only the header gets in |
| 46 | 12-17 | Hand-off re-run (by the user) | `make ta-handoff TEAM="Palash Garg, Justyce Goode"` | new 24 h token valid until **2026-12-18 15:16 UTC**; with token 200 in 8.4 s, without 401; 25.1 tok/s single, 59.1 aggregate, 0.297 req/s; specs unchanged (60 s / 54, 240 s / 23) |

### Summary of round 3 (the graded deploy, left running)

- **Hand to the TAs (Canvas `capstone-presentation-teams`):** `load-test.yml` **duration 60, arrivalCount 54** (collapse: failures are fast 429s); `load-test-containment.yml` **duration 240, arrivalCount 23** (all 2xx); the repo zip from `make submission-zip`. URL, slots, the `measure_throughput.py` output and the credentials are in `results/aws-handoff.md`.
- **Auth is really on:** no token → 401; the TAs' token (24 h) or the client id/secret → 200, through the ALB and CloudFront.
- **The token expires 2026-12-18 15:16 UTC** (re-minted in step 46). Re-run `make ta-handoff TEAM=...` on the morning of class for a fresh 24 h token (older tokens keep working until they expire), or the TAs mint one with the client id/secret.
- **Billing:** ~$0.32/h from step 41 until `make aws-destroy`.
