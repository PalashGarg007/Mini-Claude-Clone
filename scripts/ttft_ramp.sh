#!/usr/bin/env bash
# Streaming TTFT / latency / tok/s at increasing concurrency, one Artillery run per level.
#   TARGET=http://localhost:8000 LLM_API_KEY=... scripts/ttft_ramp.sh   (RESULTS_DIR=results/aws for AWS runs)
set -euo pipefail
cd "$(dirname "$0")/.."
TARGET="${TARGET:-http://localhost:8000}"
R="${RESULTS_DIR:-results}"
mkdir -p "$R"
files=()
for n in ${LEVELS:-1 2 4 8 16}; do
  echo "== $n concurrent users"
  (cd load-test && TARGET="$TARGET" artillery run --target "$TARGET" \
     --overrides "{\"config\":{\"phases\":[{\"duration\":1,\"arrivalCount\":$n}]}}" \
     --output "../$R/ttft-$n.json" chat-ttft.yml > "../$R/ttft-$n.txt" 2>&1)
  files+=("$R/ttft-$n.json")
  # let llama-server drain before the next level
  for i in $(seq 1 60); do
    busy=$(curl -s "$TARGET/ready" | python3 -c "import sys,json;print(json.load(sys.stdin).get('free_slots',0))" 2>/dev/null || echo 0)
    [ "$busy" = "${SLOTS:-4}" ] && break; sleep 2
  done
done
.venv/bin/python scripts/summarize_artillery.py "${files[@]}" | tee "$R/ttft-ramp.md"
