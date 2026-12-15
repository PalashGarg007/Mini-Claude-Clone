#!/bin/sh
# Start llama-server with every knob taken from an environment variable, so the
# values are visible in docker-compose / the ECS task definition and in the README.
set -e

MODEL_PATH="${MODEL_PATH:-/models/model.gguf}"
LLAMA_PORT="${LLAMA_PORT:-8080}"
LLAMA_PARALLEL="${LLAMA_PARALLEL:-4}"        # decode slots = true concurrency
LLAMA_CTX="${LLAMA_CTX:-16384}"              # TOTAL context, split evenly across slots
LLAMA_THREADS="${LLAMA_THREADS:-4}"          # = physical cores you really get
LLAMA_THREADS_BATCH="${LLAMA_THREADS_BATCH:-$LLAMA_THREADS}"
LLAMA_KV_TYPE="${LLAMA_KV_TYPE:-q8_0}"       # KV cache precision (q8_0 ~ half of f16)
LLAMA_CACHE_REUSE="${LLAMA_CACHE_REUSE:-256}"   # min chunk for prefix KV reuse
LLAMA_CACHE_RAM="${LLAMA_CACHE_RAM:-1024}"   # MiB of host prompt cache (default 8192 = OOM risk)
LLAMA_N_PREDICT="${LLAMA_N_PREDICT:-1024}"   # server-side cap on generated tokens
LLAMA_BATCH="${LLAMA_BATCH:-256}"            # logical batch = max prompt tokens per server step (Break B:
LLAMA_UBATCH="${LLAMA_UBATCH:-256}"          #   one huge prefill step stalls every other slot's decoding)

echo "{\"component\":\"inference\",\"event\":\"starting\",\"model\":\"${MODEL_PATH}\",\"parallel\":${LLAMA_PARALLEL},\"ctx_total\":${LLAMA_CTX},\"ctx_per_slot\":$((LLAMA_CTX / LLAMA_PARALLEL)),\"threads\":${LLAMA_THREADS},\"kv\":\"${LLAMA_KV_TYPE}\",\"cache_ram_mib\":${LLAMA_CACHE_RAM}}"

# --no-kv-unified    : each slot owns ctx/parallel tokens (predictable per-chat budget)
# --no-context-shift : overflow is an explicit 400; the gateway owns context trimming
# --flash-attn on    : required for a quantized V cache
# --jinja + kwargs   : Qwen3.5 chat template, thinking OFF by default
/app/llama-server \
  --model "${MODEL_PATH}" \
  --host 0.0.0.0 --port "${LLAMA_PORT}" \
  --parallel "${LLAMA_PARALLEL}" \
  --ctx-size "${LLAMA_CTX}" --no-kv-unified \
  --threads "${LLAMA_THREADS}" --threads-batch "${LLAMA_THREADS_BATCH}" \
  --cont-batching \
  --flash-attn on --cache-type-k "${LLAMA_KV_TYPE}" --cache-type-v "${LLAMA_KV_TYPE}" \
  --cache-reuse "${LLAMA_CACHE_REUSE}" --cache-ram "${LLAMA_CACHE_RAM}" \
  --batch-size "${LLAMA_BATCH}" --ubatch-size "${LLAMA_UBATCH}" \
  --no-context-shift \
  --n-predict "${LLAMA_N_PREDICT}" \
  --metrics --slots \
  --jinja --chat-template-kwargs '{"enable_thinking":false}' \
  --temp 0.7 --top-p 0.8 --top-k 20 --min-p 0.0 \
  ${LLAMA_EXTRA_ARGS} &
PID=$!

# Drain on SIGTERM (ECS stopping the task during a deploy, `docker compose stop`): llama-server
# would exit at once and cut every answer in flight. Instead, wait until no slot is busy
# (at most LLAMA_DRAIN_S, below the 120 s ECS stop timeout), then stop it. During a no-downtime
# deploy the new task is already serving, so new requests go there.
DRAINING=0
drain() {
  DRAINING=1
  echo '{"component":"inference","event":"draining"}'
  i=0
  while [ "$i" -lt "${LLAMA_DRAIN_S:-100}" ]; do
    curl -fsS "http://localhost:${LLAMA_PORT}/slots" 2>/dev/null | grep -Eq '"is_processing": ?true' || break
    sleep 1
    i=$((i + 1))
  done
  echo "{\"component\":\"inference\",\"event\":\"drained\",\"waited_s\":${i}}"
  kill -TERM "$PID" 2>/dev/null
}
trap drain TERM INT

wait "$PID"; status=$?
if [ "$DRAINING" = 1 ]; then wait "$PID"; status=$?; fi
exit "$status"
