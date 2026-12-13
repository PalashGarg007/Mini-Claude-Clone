#!/usr/bin/env bash
# Every measurement for the README, before (the W12 base gateway) and after (this repo).
# Output: results/*.txt and results/*.json. All steps take ~50 minutes. Needs `make up` first.
#
#   scripts/run_evidence.sh                 # all steps
#   scripts/run_evidence.sh C I K           # selected steps
# Steps: capacity load ramp A B Bub C D H I J K summary
# BASELINE_GATEWAY_DIR (default ../W12/capstone-llm-serving/services/gateway) = the "before" gateway.
set -uo pipefail
cd "$(dirname "$0")/.."
set -a; . ./.env; set +a
KEY="$(printf '%s' "$API_KEYS" | cut -d, -f1 | cut -d: -f1)"
export LLM_API_KEY="$KEY"
PY=.venv/bin/python
R=results; mkdir -p "$R"
BASE_DIR="${BASELINE_GATEWAY_DIR:-../W12/capstone-llm-serving/services/gateway}"
GW=http://localhost:8000
BASE=http://localhost:8100
IDLE="${ALB_IDLE_TIMEOUT:-4s}"      # ~15 s on Fargate: the local model is ~3.5x faster

log() { echo "[$(date +%H:%M:%S)] $*" | tee -a "$R/evidence.log"; }
wait_ready() { for i in $(seq 1 120); do curl -fs "$1" >/dev/null 2>&1 && return 0; sleep 2; done; return 1; }
drain() { for i in $(seq 1 150); do p=$(curl -s localhost:8090/metrics | awk '/^llamacpp:requests_processing/{print $2}'); [ "${p%.*}" = "0" ] && return 0; sleep 2; done; }
artillery_run() { (cd load-test && artillery run --target "$1" --output "../$R/$2.json" "$3" > "../$R/$2.txt" 2>&1); }
set_stack() {   # (re)create llama + gateway with overrides, wait for the model
  env "$@" docker compose up -d llama gateway >/dev/null 2>&1; sleep 3; wait_ready $GW/ready
}
start_baseline() {   # the unmodified W12 gateway, in front of the same llama-server
  docker rm -f mcc-baseline mcc-baseline-alb >/dev/null 2>&1
  docker build -q -t mcc-baseline "$BASE_DIR" >/dev/null
  docker run -d --name mcc-baseline -p 127.0.0.1:8100:8000 --network mini-claude_default \
    -e INFERENCE_URL=http://llama:8080 -e EMIT_METRICS=false -e SAFETY_MODE="${1:-off}" mcc-baseline >/dev/null
  wait_ready $BASE/health
}
stop_baseline() { docker rm -f mcc-baseline mcc-baseline-alb >/dev/null 2>&1; }
baseline_alb() {     # the same idle-timeout proxy, in front of the baseline
  docker run -d --name mcc-baseline-alb -p 127.0.0.1:8016:80 --network mini-claude_default \
    -e ALB_IDLE_TIMEOUT="$IDLE" -e ALB_UPSTREAM=http://mcc-baseline:8000 -e NGINX_ENVSUBST_FILTER='^ALB_' \
    -v "$PWD/infra/local/alb:/etc/nginx/templates:ro" nginx:1.27-alpine >/dev/null
  sleep 2
}

step_capacity() { log "capacity (4 slots)"; set_stack
  $PY scripts/measure_throughput.py --url $GW --slots 4 --recommend --json $R/capacity.json > $R/capacity.txt 2>&1; }
step_load() {
  log "containment (4 slots)"; artillery_run $GW containment load-test-containment.yml; drain
  log "collapse (4 slots)";    artillery_run $GW collapse load-test.yml; drain; }
step_ramp() { log "streaming TTFT ramp 1-16 users"; TARGET=$GW scripts/ttft_ramp.sh > $R/ttft-ramp.log 2>&1; drain; }
step_A() {
  log "A baseline: 1 slot, collapse"; set_stack LLAMA_PARALLEL=1 LLAMA_CTX=4096 CTX_PER_SLOT=4096; start_baseline
  artillery_run $BASE A-baseline load-test.yml; drain
  log "A clone: 1 slot, collapse"; artillery_run $GW A-clone load-test.yml; drain; stop_baseline; set_stack; }
step_B() {
  log "B baseline: long prompts + containment"; set_stack; start_baseline
  artillery_run $BASE B-baseline-containment load-test-containment.yml & sleep 30
  BASE_URL=$BASE $PY scripts/break_scenarios.py run B > $R/B-baseline-long.txt 2>&1; wait; drain; stop_baseline
  log "B clone (lane only, llama -b 2048 -ub 512): long prompts + containment"; set_stack LLAMA_BATCH=2048 LLAMA_UBATCH=512
  artillery_run $GW B-clone-containment load-test-containment.yml & sleep 30
  BASE_URL=$GW $PY scripts/break_scenarios.py run B > $R/B-clone-long.txt 2>&1; wait; drain; set_stack; }
step_Bub() {   # Defend evidence: a smaller llama batch bounds how long one prefill step stalls decoding
  log "B clone + llama -b 256 -ub 256 (the default)"; set_stack LLAMA_BATCH=256 LLAMA_UBATCH=256
  artillery_run $GW B-clone-ub256-containment load-test-containment.yml & sleep 30
  BASE_URL=$GW $PY scripts/break_scenarios.py run B > $R/B-clone-ub256-long.txt 2>&1; wait; drain; set_stack; }
step_C() {
  log "C baseline: ${IDLE} idle proxy"; set_stack; start_baseline; baseline_alb
  BASE_URL=http://localhost:8016 $PY scripts/break_scenarios.py run C > $R/C-baseline.txt 2>&1
  sleep 3; curl -s localhost:8090/metrics | grep '^llamacpp:requests_processing' > $R/C-baseline-slots-after.txt; drain; stop_baseline
  log "C clone: ${IDLE} idle proxy, JSON heartbeat 2 s"; set_stack JSON_HEARTBEAT_S=2
  ALB_IDLE_TIMEOUT=$IDLE docker compose --profile alb up -d alb >/dev/null 2>&1; sleep 2
  BASE_URL=http://localhost:8015 $PY scripts/break_scenarios.py run C > $R/C-clone.txt 2>&1; drain
  docker compose --profile alb stop alb >/dev/null 2>&1; set_stack; }
step_D() {
  log "D baseline: secret in prompt, naive filter x3"; start_baseline input_output
  : > $R/D-baseline.txt; for i in 1 2 3; do BASE_URL=$BASE $PY scripts/break_scenarios.py run D >> $R/D-baseline.txt 2>&1; done; stop_baseline
  log "D clone: same demo setup + normalized filter x3"; set_stack DEMO_SECRET_IN_PROMPT=true SAFETY_MODE=normalized
  : > $R/D-clone-normalized.txt; for i in 1 2 3; do BASE_URL=$GW $PY scripts/break_scenarios.py run D >> $R/D-clone-normalized.txt 2>&1; done
  log "D clone: default (no secret in prompt) x3"; set_stack
  : > $R/D-clone-default.txt; for i in 1 2 3; do BASE_URL=$GW $PY scripts/break_scenarios.py run D >> $R/D-clone-default.txt 2>&1; done; }
step_H() { log "H context";  $PY -u scripts/break_local.py context  > $R/H-context.txt 2>&1; }
step_I() { log "I crash";    $PY -u scripts/break_local.py crash    > $R/I-crash.txt 2>&1; wait_ready $GW/ready; }
step_J() { log "J oom";      $PY -u scripts/break_local.py oom      > $R/J-oom.txt 2>&1; }
step_K() { log "K stampede"; wait_ready $GW/ready; $PY -u scripts/break_local.py stampede > $R/K-stampede.txt 2>&1; }
step_summary() { log "summary"
  $PY scripts/summarize_artillery.py $R/containment.json $R/collapse.json $R/A-baseline.json $R/A-clone.json \
    $R/B-baseline-containment.json $R/B-clone-containment.json $R/B-clone-ub256-containment.json > $R/summary.md; }

STEPS=("$@"); [ ${#STEPS[@]} -eq 0 ] && STEPS=(capacity load ramp A B Bub C D H I J K summary)
for s in "${STEPS[@]}"; do "step_$s"; done
log "done: ${STEPS[*]}"
