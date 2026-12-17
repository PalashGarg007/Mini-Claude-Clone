# Mini Claude Clone. `make help` lists the targets.
SHELL := /bin/bash
.DEFAULT_GOAL := help

-include .env
export

MODEL_DIR  ?= ./models
MODEL_FILE ?= Qwen3.5-2B-Q4_K_M.gguf
MODEL_REPO ?= unsloth/Qwen3.5-2B-GGUF
MODEL_SMALL_FILE ?= Qwen3.5-0.8B-Q4_K_M.gguf
MODEL_SMALL_REPO ?= unsloth/Qwen3.5-0.8B-GGUF
PY         := .venv/bin/python
KEY        := $(shell printf "%s" "$(API_KEYS)" | cut -d, -f1 | cut -d: -f1)
OAUTH_ID   := $(shell printf "%s" "$(OAUTH_CLIENTS)" | cut -d, -f1 | cut -d: -f1)
OAUTH_SEC  := $(shell printf "%s" "$(OAUTH_CLIENTS)" | cut -d, -f1 | cut -d: -f2)
# AWS simulation ("poison pill"): a CPU-capped llama-server, tuned so this laptop measures
# like the course's Fargate task. Faults are opt-in on top, e.g.
#   make up-aws-sim SIM_INTERRUPT_RATE=0.05 SIM_UNAVAILABLE_RATE=0.02
AWS_SIM    := LLAMA_CPUS=$(or $(SIM_CPUS),1.0) LLAMA_THREADS=$(or $(SIM_THREADS),1) \
              V1_QUEUE_TIMEOUT_S=$(or $(SIM_V1_QUEUE_TIMEOUT_S),60) \
              SIM_INTERRUPT_RATE=$(or $(SIM_INTERRUPT_RATE),0) SIM_UNAVAILABLE_RATE=$(or $(SIM_UNAVAILABLE_RATE),0) \
              SIM_TOKEN_DELAY_MS=$(or $(SIM_TOKEN_DELAY_MS),0) SIM_FIRST_TOKEN_DELAY_MS=$(or $(SIM_FIRST_TOKEN_DELAY_MS),0)
GATEWAY    ?= http://localhost:8000
COMPOSE    := docker compose
PROFILES   := --profile search --profile monitoring
RESULTS    := results

help:  ## list targets
	@grep -hE '^[a-zA-Z_-]+:.*?## ' $(MAKEFILE_LIST) | awk 'BEGIN{FS=":.*?## "}{printf "  \033[36m%-16s\033[0m %s\n",$$1,$$2}'

# ---------------------------------------------------------------- setup
env:  ## create .env with random local keys (once)
	@test -f .env && echo ".env exists" || $(PY) -c "import re,secrets;s=open('.env.example').read();s=re.sub(r'(?m)^API_KEYS=.*$$','API_KEYS='+secrets.token_urlsafe(24)+':local-dev',s);s=re.sub(r'(?m)^INTERNAL_TOKEN=.*$$','INTERNAL_TOKEN='+secrets.token_urlsafe(24),s);s=re.sub(r'(?m)^OAUTH_CLIENTS=.*$$','OAUTH_CLIENTS=loadtest:'+secrets.token_urlsafe(24),s);open('.env','w').write(s);print('wrote .env')"

venv:  ## python venv for tests and scripts
	python3 -m venv .venv && .venv/bin/pip install -q --upgrade pip && .venv/bin/pip install -q -r requirements-dev.txt

download-model:  ## fetch the GGUF into MODEL_DIR (skips if present)
	@mkdir -p $(MODEL_DIR)
	@if [ -f "$(MODEL_DIR)/$(MODEL_FILE)" ]; then echo "model present: $(MODEL_DIR)/$(MODEL_FILE)"; \
	else echo "downloading $(MODEL_FILE) (~1.3 GB)"; \
	  curl -fL --retry 3 -o "$(MODEL_DIR)/$(MODEL_FILE).part" "https://huggingface.co/$(MODEL_REPO)/resolve/main/$(MODEL_FILE)" && \
	  mv "$(MODEL_DIR)/$(MODEL_FILE).part" "$(MODEL_DIR)/$(MODEL_FILE)"; fi

# ---------------------------------------------------------------- run
up:  ## core stack (llama, gateway, worker, web, DynamoDB Local, SQS)
	$(COMPOSE) up -d --build
	@$(MAKE) --no-print-directory wait

up-all:  ## core + OpenSearch + Prometheus/Grafana
	SEARCH_URL=http://opensearch:9200 $(COMPOSE) $(PROFILES) up -d --build
	@$(MAKE) --no-print-directory wait
	@echo "Grafana: http://localhost:3000   Prometheus: http://localhost:9090"

download-small-model:  ## fetch the small background model (Qwen3.5-0.8B Q4_K_M, ~0.53 GB) into MODEL_DIR
	@mkdir -p $(MODEL_DIR)
	@if [ -f "$(MODEL_DIR)/$(MODEL_SMALL_FILE)" ]; then echo "model present: $(MODEL_DIR)/$(MODEL_SMALL_FILE)"; \
	else echo "downloading $(MODEL_SMALL_FILE) (~0.53 GB)"; \
	  curl -fL --retry 3 -o "$(MODEL_DIR)/$(MODEL_SMALL_FILE).part" "https://huggingface.co/$(MODEL_SMALL_REPO)/resolve/main/$(MODEL_SMALL_FILE)" && \
	  mv "$(MODEL_DIR)/$(MODEL_SMALL_FILE).part" "$(MODEL_DIR)/$(MODEL_SMALL_FILE)"; fi

up-small:  ## core + OpenSearch + monitoring + the small background model (titles, summaries)
	@test -f "$(MODEL_DIR)/$(MODEL_SMALL_FILE)" || (echo "run make download-small-model first"; exit 1)
	SEARCH_URL=http://opensearch:9200 BACKGROUND_INFERENCE_URL=http://llama-small:8080 \
	  $(COMPOSE) $(PROFILES) --profile small up -d --build
	@$(MAKE) --no-print-directory wait

up-open:  ## core stack with /v1/chat open too: the course's keyless curl and Artillery files work as-is
	V1_AUTH=key,oauth,open $(COMPOSE) up -d --build
	@$(MAKE) --no-print-directory wait

up-aws-sim:  ## core stack slowed and made flaky like Fargate (CPU cap + SIM_* faults); `make up` undoes it
	$(AWS_SIM) $(COMPOSE) up -d --build
	@$(MAKE) --no-print-directory wait
	@curl -s $(GATEWAY)/debug/config | $(PY) -c "import sys,json;print('sim:',json.load(sys.stdin)['sim'])"

wait:
	@echo -n "waiting for the model"; for i in $$(seq 1 90); do \
	  curl -fs $(GATEWAY)/ready >/dev/null 2>&1 && { echo " ready: UI http://localhost:8080"; exit 0; }; echo -n .; sleep 2; done; \
	  echo " not ready (make logs)"; exit 1

down:  ## stop everything (data is in-memory and goes away)
	$(COMPOSE) $(PROFILES) down --remove-orphans

logs:  ## follow gateway + worker + llama logs
	$(COMPOSE) logs -f --tail=50 gateway worker llama

ps:
	$(COMPOSE) $(PROFILES) ps

reindex:  ## put chats written while search was off into OpenSearch (after `make up-all`)
	$(COMPOSE) exec -T worker python3 reindex.py

apikey:  ## print the local /v1/chat API key
	@echo $(KEY)

oauth-token:  ## print an OAuth2 client-credentials access token for /v1/chat (Authorization: Bearer)
	@LLM_CLIENT_ID=$(OAUTH_ID) LLM_CLIENT_SECRET=$(OAUTH_SEC) $(PY) scripts/llm_auth.py $(GATEWAY)

token:  ## print a dev JWT for user "dev" (for curl against /api)
	@curl -s $(GATEWAY)/auth/dev-login -H 'Content-Type: application/json' -d '{"username":"dev"}' | $(PY) -c "import sys,json;print(json.load(sys.stdin)['token'])"

# ---------------------------------------------------------------- AWS (Phase 3)
# The stack: cdk/stack.py. Every SPEC value is a -c key, e.g. `make aws-deploy STACK_ARGS="-c search=false"`.
# No make variable may start with CDK: `export` hands them to the cdk CLI, which reads CDK* env vars as options.
RUN_CDK    := cd cdk && cdk
# GATEWAY_ENV='{"LIMIT_RPM":"10"}': extra gateway settings as JSON, passed in single quotes so the
# shell keeps the JSON's double quotes (inside STACK_ARGS they would be stripped)
STACK_CTX     = $(if $(MODEL_BUCKET),-c model_bucket=$(MODEL_BUCKET),) $(if $(GATEWAY_ENV),-c 'gateway_env=$(GATEWAY_ENV)',) $(STACK_ARGS)
MODEL_KEY  ?= models/Qwen3.5-2B-Q4_K_M.gguf
MODELS_OUT := $(RESULTS)/aws-models-outputs.json
# the model bucket: MODEL_BUCKET from .env if set, else the one `make aws-bucket` created
MODEL_BUCKET_NAME = $(or $(MODEL_BUCKET),$(shell jq -r '.Week12ClaudeCloneModels.ModelBucketName // empty' $(MODELS_OUT) 2>/dev/null))
OUTPUTS    := $(RESULTS)/aws-outputs.json
STACK_OUT   = $(shell jq -r '.Week12ClaudeCloneStack.$(1)' $(OUTPUTS) 2>/dev/null)

switch:  ## runtime switches, local: `make switch` shows them, `make switch NAME=read_only VALUE=true` sets one
	$(COMPOSE) exec -T gateway python3 -m claude_common.switches $(if $(NAME),set $(NAME) "$(VALUE)",show)

aws-switch:  ## the same on AWS (your credentials): make aws-switch NAME=banner VALUE="Back at 14:00"
	PYTHONPATH=services/common $(PY) -m claude_common.switches --table $(call STACK_OUT,TableName) $(if $(NAME),set $(NAME) "$(VALUE)",show)

cdk-synth:  ## synthesize the AWS stack (no AWS calls) and run the template tests
	$(PY) -m pytest -q cdk/tests tests/test_preflight.py
	$(RUN_CDK) synth -q -c model_bucket=$(or $(MODEL_BUCKET),example-models) $(STACK_ARGS)

preflight:  ## everything checkable before a deploy: all tests + cdk synth + local smoke test
	$(PY) -m pytest -q
	$(RUN_CDK) synth -q -c model_bucket=$(or $(MODEL_BUCKET),example-models) $(STACK_ARGS)
	$(PY) scripts/aws_smoke.py --local

smoke-local:  ## smoke test against docker compose (same checks as aws-smoke)
	$(PY) scripts/aws_smoke.py --local

aws-preflight:  ## read-only AWS account checks (credentials, bootstrap, model, quotas); uses YOUR credentials
	$(PY) scripts/aws_preflight.py --bucket "$(MODEL_BUCKET_NAME)" --key "$(MODEL_KEY)"

aws-bucket:  ## create the model bucket (its own stack, kept on destroy): mini-claude-models-<account>-<region>
	@mkdir -p $(RESULTS)
	$(RUN_CDK) --app "../$(PY) models_app.py" --output cdk.out.models deploy --require-approval never --outputs-file ../$(MODELS_OUT)

seed:  ## upload the GGUF to the model bucket (skips if the same size is already there)
	@test -n "$(MODEL_BUCKET_NAME)" || (echo "no bucket: run make aws-bucket (or set MODEL_BUCKET)"; exit 1)
	$(PY) scripts/seed.py --file $(MODEL_DIR)/$(MODEL_FILE) --bucket $(MODEL_BUCKET_NAME) --key $(MODEL_KEY)

seed-small:  ## upload the small background model too (for -c background_model=true)
	@test -n "$(MODEL_BUCKET_NAME)" || (echo "no bucket: run make aws-bucket (or set MODEL_BUCKET)"; exit 1)
	$(PY) scripts/seed.py --file $(MODEL_DIR)/$(MODEL_SMALL_FILE) --bucket $(MODEL_BUCKET_NAME) --key models/$(MODEL_SMALL_FILE)

aws-deploy:  ## cdk deploy (builds the ARM64 images; ~20-25 min the first time); outputs -> results/aws-outputs.json
	$(RUN_CDK) deploy --require-approval never $(STACK_CTX) --outputs-file ../$(OUTPUTS)

aws-smoke:  ## smoke test the deployed stack (creates and deletes a throwaway Cognito user)
	$(PY) scripts/aws_smoke.py --test-user

# Measurements against the deployed ALB. Keyless on purpose: the graded stack runs V1_AUTH=oauth,open
# and refuses the local API key, exactly like the TAs' Artillery files. Results: results/aws/.
AWS_GW      = http://$(call STACK_OUT,PublicAlbDns)
AWS_RESULTS := $(RESULTS)/aws
# the graded stack has no keyless /v1/chat: run AWS load tools with the Cognito load-test client (never echoed)
AWS_AUTH    = $(PY) scripts/aws_auth_env.py --
AWS_AUTH_UP = ../$(PY) ../scripts/aws_auth_env.py --
COLLAPSE    ?= 60:30
CONTAINMENT ?= 240:12

aws-capacity:  ## measure_throughput.py on AWS -> the TA Artillery numbers (results/aws/capacity.*)
	@mkdir -p $(AWS_RESULTS)
	$(AWS_AUTH) $(PY) scripts/measure_throughput.py --url $(AWS_GW) --slots $(or $(SLOTS),4) --recommend \
	  --json $(AWS_RESULTS)/capacity.json | tee $(AWS_RESULTS)/capacity.txt

aws-loadtest:  ## course containment + collapse on AWS: CONTAINMENT=duration:arrivals COLLAPSE=duration:arrivals
	@mkdir -p $(AWS_RESULTS)
	cd load-test && $(AWS_AUTH_UP) artillery run --target $(AWS_GW) --output ../$(AWS_RESULTS)/containment$(TAG).json \
	  --overrides '{"config":{"phases":[{"name":"containment","duration":$(word 1,$(subst :, ,$(CONTAINMENT))),"arrivalCount":$(word 2,$(subst :, ,$(CONTAINMENT)))}]}}' \
	  load-test-containment.yml | tee ../$(AWS_RESULTS)/containment$(TAG).txt
	@sleep 30
	cd load-test && $(AWS_AUTH_UP) artillery run --target $(AWS_GW) --output ../$(AWS_RESULTS)/collapse$(TAG).json \
	  --overrides '{"config":{"phases":[{"name":"collapse","duration":$(word 1,$(subst :, ,$(COLLAPSE))),"arrivalCount":$(word 2,$(subst :, ,$(COLLAPSE)))}]}}' \
	  load-test.yml | tee ../$(AWS_RESULTS)/collapse$(TAG).txt
	$(PY) scripts/summarize_artillery.py $(AWS_RESULTS)/containment$(TAG).json $(AWS_RESULTS)/collapse$(TAG).json | tee $(AWS_RESULTS)/loadtest$(TAG).md

aws-ttft-ramp:  ## streaming TTFT at 1/2/4/8/16 users on AWS (results/aws/ttft-*)
	TARGET=$(AWS_GW) RESULTS_DIR=$(AWS_RESULTS) $(AWS_AUTH) scripts/ttft_ramp.sh

aws-measure:  ## the whole measurement round on a quiet deployed stack (ARGS=--quick skips smoke + load tests)
	$(PY) scripts/aws_measure.py $(ARGS)

aws-recommend:  ## suggested limits + TA numbers from the latest aws-measure (ARGS=--apply edits AWS_TUNED)
	$(PY) scripts/aws_recommend.py $(ARGS)

submission-zip:  ## the repo for Canvas: tracked + new files, nothing git ignores (.env, keys, models, AWS outputs) -> results/submission.zip
	@rm -f $(RESULTS)/submission.zip
	git ls-files -co --exclude-standard -z | xargs -0 zip -q $(RESULTS)/submission.zip
	@unzip -l $(RESULTS)/submission.zip | tail -1; ! unzip -l $(RESULTS)/submission.zip | grep -E '(^|/)\.env$$|\.pem$$|\.gguf$$|aws-outputs|aws-handoff' || (echo "secret-looking file in the zip"; exit 1)

ta-handoff:  ## the graded load-test hand-off from the live deploy: make ta-handoff TEAM="Name One, Name Two" -> results/aws-handoff.md (git-ignored)
	$(PY) scripts/ta_handoff.py --slots $(or $(SLOTS),4) --team "$(TEAM)"

aws-logs:  ## the last 10 minutes of the gateway / llama / worker logs from CloudWatch (SERVICE=gateway|llama|worker)
	@grp=$$(aws logs describe-log-groups --query "logGroups[?contains(logGroupName,'Week12ClaudeCloneStack')].logGroupName" --output text | tr '\t' '\n' | grep -i "$(or $(SERVICE),gateway)" | head -1); \
	aws logs tail "$$grp" --since 10m --format short | tail -$(or $(LINES),40)

aws-sleep:  ## scale llama-server to 0 overnight (the biggest cost; ALB and NAT still bill)
	aws ecs update-service --cluster $(call STACK_OUT,ClusterName) --service $(call STACK_OUT,InferenceServiceName) --desired-count 0 --query service.desiredCount

aws-wake:  ## scale llama-server back to 1 (cold start ~2 min)
	aws ecs update-service --cluster $(call STACK_OUT,ClusterName) --service $(call STACK_OUT,InferenceServiceName) --desired-count 1 --query service.desiredCount

aws-redrive:  ## after fixing the cause: move dead-lettered jobs back to their queues (SQS message move)
	aws sqs start-message-move-task --source-arn $(call STACK_OUT,EventsDlqArn) --query TaskHandle
	aws sqs start-message-move-task --source-arn $(call STACK_OUT,TitlesDlqArn) --query TaskHandle

aws-destroy:  ## delete the whole stack (the model bucket is outside it and stays)
	$(RUN_CDK) destroy --force $(STACK_CTX)

# ---------------------------------------------------------------- test + measure
test:  ## unit + integration tests (fake llama, moto) and CDK template tests
	$(PY) -m pytest -q

capacity:  ## measure_throughput.py -> TA Artillery settings (run against the target you will present)
	@mkdir -p $(RESULTS)
	LLM_API_KEY=$(KEY) $(PY) scripts/measure_throughput.py --url $(GATEWAY) --slots $(or $(LLAMA_PARALLEL),4) \
	  --recommend --json $(RESULTS)/capacity.json | tee $(RESULTS)/capacity.txt

loadtest:  ## Artillery: containment, collapse, streaming TTFT ramp (results/)
	@mkdir -p $(RESULTS)
	cd load-test && LLM_API_KEY=$(KEY) artillery run --target $(GATEWAY) --output ../$(RESULTS)/containment.json load-test-containment.yml
	@sleep 20
	cd load-test && LLM_API_KEY=$(KEY) artillery run --target $(GATEWAY) --output ../$(RESULTS)/collapse.json load-test.yml
	@sleep 30
	LLM_API_KEY=$(KEY) TARGET=$(GATEWAY) scripts/ttft_ramp.sh
	$(PY) scripts/summarize_artillery.py $(RESULTS)/containment.json $(RESULTS)/collapse.json

bench:  ## llama-bench (pp512/tg128) for the quants present in MODEL_DIR, CPU only, 4 threads
	@for q in Q4_K_M Q5_K_M Q8_0; do f="$(MODEL_DIR)/Qwen3.5-2B-$$q.gguf"; \
	  if [ -f "$$f" ]; then llama-bench -m "$$f" -t 4 -ngl 0 -p 512 -n 128 -r 2 -o md; else echo "skip $$q (not downloaded)"; fi; done

# ---------------------------------------------------------------- break scenarios (local)
break-A:  ## course A, slot exhaustion: collapse test against 1 slot
	LLAMA_PARALLEL=1 LLAMA_CTX=4096 $(COMPOSE) up -d llama gateway && $(MAKE) --no-print-directory wait
	cd load-test && LLM_API_KEY=$(KEY) artillery run --target $(GATEWAY) --output ../$(RESULTS)/break-A.json load-test.yml
	$(PY) scripts/summarize_artillery.py $(RESULTS)/break-A.json
	$(COMPOSE) up -d llama gateway

break-B:  ## course B, long prompts while short requests run (needs 2 terminals; this one fires the long prompts)
	LLM_API_KEY=$(KEY) BASE_URL=$(GATEWAY) $(PY) scripts/break_scenarios.py run B

break-C:  ## course C, idle timeout: through an ALB-like proxy (4 s idle locally ~ 15 s on Fargate)
	JSON_HEARTBEAT_S=2 $(COMPOSE) up -d gateway && $(MAKE) --no-print-directory wait
	$(COMPOSE) --profile alb up -d alb
	LLM_API_KEY=$(KEY) BASE_URL=http://localhost:8015 $(PY) scripts/break_scenarios.py run C
	$(COMPOSE) up -d gateway

break-D:  ## course D, safety bypass, with the course's secret-in-prompt setup
	DEMO_SECRET_IN_PROMPT=true SAFETY_MODE=$(or $(MODE),input_output) $(COMPOSE) up -d gateway && $(MAKE) --no-print-directory wait
	LLM_API_KEY=$(KEY) BASE_URL=$(GATEWAY) $(PY) scripts/break_scenarios.py run D
	$(COMPOSE) up -d gateway

break-H:  ## context overflow: a long digit-heavy conversation
	$(PY) scripts/break_local.py context

break-I:  ## llama-server killed mid-stream
	$(PY) scripts/break_local.py crash

break-J:  ## memory pressure: Q8_0-sized settings under a tight memory limit
	$(PY) scripts/break_local.py oom

break-K:  ## cold-cache stampede after a llama restart
	$(PY) scripts/break_local.py stampede

.PHONY: help env venv download-model up up-all up-open up-aws-sim wait down logs ps reindex switch aws-switch download-small-model up-small cdk-synth preflight smoke-local aws-preflight aws-bucket seed seed-small aws-deploy aws-smoke aws-capacity aws-loadtest aws-ttft-ramp aws-measure aws-recommend ta-handoff submission-zip aws-logs aws-sleep aws-wake aws-redrive aws-destroy apikey token oauth-token \
        test capacity loadtest bench \
        break-A break-B break-C break-D break-H break-I break-J break-K
