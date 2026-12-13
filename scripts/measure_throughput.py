"""Measure the two numbers every spec decision depends on.

  1. Single-slot speed: one request alone. Tokens/s and time to first token.
  2. Full-load speed: SLOTS requests at once. Per-request tokens/s drops
     because all slots share the same vCPUs. Aggregate tokens/s is what the
     server can really deliver.

Then it applies Little's Law to your own numbers:
  slots_needed = arrival_rate x avg_seconds_per_request
  max_sustainable_rate = slots / avg_seconds_per_request

Usage:
  python3 scripts/measure_throughput.py --url http://$ALB_DNS --slots 4
  LLM_API_KEY=... python3 scripts/measure_throughput.py --slots 4 --recommend   # MCC

Mini Claude Clone changes (MCC): sends credentials from scripts/llm_auth.py (LLM_API_KEY,
LLM_TOKEN or LLM_CLIENT_ID/SECRET; none in open mode); --recommend prints
the Artillery phases to give the TAs (collapse ~3x capacity, containment ~1/3), and
--json writes the numbers for the README.
"""
import argparse
import asyncio
import os
import statistics
import time

import json
import math

import httpx

PROMPT = (
    "Explain in detail how TCP congestion control works, including slow start, "
    "congestion avoidance, fast retransmit and fast recovery."
)


async def one_request(client, url, max_tokens):
    body = {
        "messages": [{"role": "user", "content": PROMPT}],
        "max_tokens": max_tokens,
        "stream": False,
        "user_id": "measure",
    }
    start = time.time()
    resp = await client.post(url + "/v1/chat", json=body)
    wall = time.time() - start
    if resp.status_code != 200:
        return {"ok": False, "status": resp.status_code, "wall": wall}
    data = resp.json()
    return {
        "ok": True,
        "wall": wall,
        "tokens": data.get("output_tokens") or 0,
        "ttft_ms": data.get("ttft_ms") or 0,
        "tps": data.get("tokens_per_second") or 0,
    }


def summarize(label, results):
    ok = [r for r in results if r["ok"]]
    failed = len(results) - len(ok)
    if not ok:
        print("{}: all {} requests failed: {}".format(label, len(results), [r.get("status") for r in results]))
        return None
    walls = [r["wall"] for r in ok]
    print("{}:".format(label))
    print("  requests ok / failed      : {} / {}".format(len(ok), failed))
    print("  output tokens (median)    : {:.0f}".format(statistics.median(r["tokens"] for r in ok)))
    print("  TTFT ms (median)          : {:.0f}".format(statistics.median(r["ttft_ms"] for r in ok)))
    print("  tokens/s per request (med): {:.1f}".format(statistics.median(r["tps"] for r in ok)))
    print("  seconds per request (med) : {:.1f}".format(statistics.median(walls)))
    return ok


async def main():
    parser = argparse.ArgumentParser(description=__doc__)
    default_url = "http://" + os.environ["ALB_DNS"] if os.environ.get("ALB_DNS") else "http://localhost:8000"
    parser.add_argument("--url", default=default_url)
    parser.add_argument("--slots", type=int, required=True, help="the inference_slots value you deployed")
    parser.add_argument("--max-tokens", type=int, default=200)
    parser.add_argument("--repeats", type=int, default=3)
    parser.add_argument("--recommend", action="store_true", help="print Artillery settings for the TAs")
    parser.add_argument("--json", help="write the measured numbers to this file")
    args = parser.parse_args()

    from llm_auth import auth_headers   # MCC: x-api-key, OAuth bearer, or none (V1_AUTH=open)
    headers = auth_headers(args.url)
    async with httpx.AsyncClient(timeout=httpx.Timeout(300.0), headers=headers) as client:
        print("Target: {}  slots: {}  max_tokens: {}\n".format(args.url, args.slots, args.max_tokens))

        print("Warming up (first request may include model page-in)...")
        await one_request(client, args.url, 16)

        single = []
        for _ in range(args.repeats):
            single.append(await one_request(client, args.url, args.max_tokens))
        single_ok = summarize("Phase 1 - one request at a time", single)

        print()
        start = time.time()
        full = await asyncio.gather(
            *[one_request(client, args.url, args.max_tokens) for _ in range(args.slots)]
        )
        elapsed = time.time() - start
        full_ok = summarize("Phase 2 - {} requests at once (all slots busy)".format(args.slots), full)

    if not single_ok or not full_ok:
        return

    total_tokens = sum(r["tokens"] for r in full_ok)
    aggregate = total_tokens / elapsed
    single_tps = statistics.median(r["tps"] for r in single_ok)
    t_full = statistics.median(r["wall"] for r in full_ok)

    print("\nAggregate tokens/s at full load : {:.1f}".format(aggregate))
    print("Single-slot tokens/s            : {:.1f}".format(single_tps))
    print("Scaling efficiency              : {:.0f}% of perfect ({} slots x single)".format(
        100 * aggregate / max(single_tps * args.slots, 0.001), args.slots))

    print("\nLittle's Law with YOUR numbers (seconds per request at full load = {:.1f}s):".format(t_full))
    print("  max sustainable arrival rate with {} slots: {:.2f} requests/s".format(args.slots, args.slots / t_full))
    print("  {:>14}  {:>14}".format("arrivals/s", "slots needed"))
    for rate in (0.1, 0.25, 0.5, 1.0, 2.0, 5.0):
        print("  {:>14.2f}  {:>14.1f}".format(rate, rate * t_full))
    max_rate = args.slots / t_full
    if args.json:
        with open(args.json, "w") as fh:
            json.dump({"url": args.url, "slots": args.slots, "max_tokens": args.max_tokens,
                       "single_tps": round(single_tps, 2), "aggregate_tps": round(aggregate, 2),
                       "seconds_per_request_full": round(t_full, 2), "max_rate": round(max_rate, 4),
                       "ttft_ms_single": statistics.median(r["ttft_ms"] for r in single_ok),
                       "ttft_ms_full": statistics.median(r["ttft_ms"] for r in full_ok)}, fh, indent=2)
    if args.recommend:
        collapse = max(2, math.ceil(3 * max_rate * 60))
        containment = max(1, math.floor(max_rate / 3 * 240))
        print("\nArtillery settings for the TAs (MCC):")
        print("  load-test.yml             duration: 60   arrivalCount: {:<4} (~{:.2f}/s = 3x capacity: must collapse)".format(
            collapse, collapse / 60))
        print("  load-test-containment.yml duration: 240  arrivalCount: {:<4} (~{:.3f}/s = 1/3 capacity: must stay clean)".format(
            containment, containment / 240))
    print("\nCaveat: 'slots needed' assumes each slot keeps the full-load speed.")
    print("Adding slots on the same vCPUs makes every request slower, so the")
    print("real number is higher. Re-run with a different inference_slots to see.")


if __name__ == "__main__":
    asyncio.run(main())
