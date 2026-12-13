# Mini Claude Clone. `make help` lists the targets.
SHELL := /bin/bash
.DEFAULT_GOAL := help

-include .env
export

MODEL_DIR  ?= ./models
MODEL_FILE ?= Qwen3.5-2B-Q4_K_M.gguf
MODEL_REPO ?= unsloth/Qwen3.5-2B-GGUF
PY         := .venv/bin/python
KEY        := $(shell printf "%s" "$(API_KEYS)" | cut -d, -f1 | cut -d: -f1)
GATEWAY    ?= http://localhost:8000
COMPOSE    := docker compose
PROFILES   := --profile search --profile monitoring
RESULTS    := results

help:  ## list targets
	@grep -E '^[a-zA-Z_-]+:.*?## ' $(MAKEFILE_LIST) | awk 'BEGIN{FS=":.*?## "}{printf "  \033[36m%-16s\033[0m %s\n",$$1,$$2}'

# ---------------------------------------------------------------- setup
env:  ## create .env with random local keys (once)
	@test -f .env && echo ".env exists" || $(PY) -c "import re,secrets;s=open('.env.example').read();s=re.sub(r'(?m)^API_KEYS=.*$$','API_KEYS='+secrets.token_urlsafe(24)+':local-dev',s);s=re.sub(r'(?m)^INTERNAL_TOKEN=.*$$','INTERNAL_TOKEN='+secrets.token_urlsafe(24),s);open('.env','w').write(s);print('wrote .env')"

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

apikey:  ## print the local /v1/chat API key
	@echo $(KEY)

token:  ## print a dev JWT for user "dev" (for curl against /api)
	@curl -s $(GATEWAY)/auth/dev-login -H 'Content-Type: application/json' -d '{"username":"dev"}' | $(PY) -c "import sys,json;print(json.load(sys.stdin)['token'])"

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

.PHONY: help env venv download-model up up-all wait down logs ps apikey token test capacity loadtest bench \
        break-A break-B break-C break-D break-H break-I break-J break-K
