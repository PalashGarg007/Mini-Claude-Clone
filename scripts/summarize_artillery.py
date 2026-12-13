"""Summarize Artillery --output JSON files as a Markdown table (for the README).

  python3 scripts/summarize_artillery.py results/containment.json results/collapse.json ...

Latency comes from vusers.session_length (whole request), NOT http.response_time:
Artillery's response_time is time to first byte, and the hardened /v1/chat sends its
200 headers immediately and heartbeats until the JSON is ready (Break C defense), so
response_time would read ~20 ms for a 5 s answer. TTFB is shown separately.
"""
import json
import os
import sys


def num(summary, key):
    v = (summary or {}).get(key)
    return "{:.0f}".format(v) if isinstance(v, (int, float)) else "-"


def row(path):
    agg = json.load(open(path))["aggregate"]
    c, s = agg.get("counters", {}), agg.get("summaries", {})
    ok = c.get("http.codes.200", 0) + c.get("stream.codes.200", 0)
    r429 = c.get("http.codes.429", 0) + c.get("stream.codes.429", 0)
    c5 = sum(v for k, v in c.items() if k.startswith(("http.codes.5", "stream.codes.5")))
    errs = sum(v for k, v in c.items() if k.startswith("errors.")) + c.get("stream_errors", 0)
    reqs = c.get("http.requests", 0) or (ok + r429 + c5)
    lat = s.get("total_ms") or s.get("vusers.session_length") or {}
    ttfb = s.get("http.response_time") or {}
    ttft = s.get("ttft_ms") or {}
    tps = s.get("tokens_per_second") or {}
    span_s = max(1e-3, (agg.get("lastMetricAt", 0) - agg.get("firstMetricAt", 0)) / 1000)
    agg_tps = c.get("output_tokens", 0) / span_s if c.get("output_tokens") else None
    return "| {} | {} | {} | {} | {} | {} | {} / {} | {} | {} / {} | {} | {} |".format(
        os.path.basename(path).replace(".json", ""), reqs, ok, r429, c5, errs,
        num(lat, "median"), num(lat, "p99"), num(ttfb, "p99"), num(ttft, "median"), num(ttft, "p99"),
        num(tps, "median"), "{:.0f}".format(agg_tps) if agg_tps else "-")


def main(paths):
    print("| run | requests | 200 | 429 | 5xx | errors | latency p50 / p99 (ms) | TTFB p99 (ms) | TTFT p50 / p99 (ms) | tok/s per req p50 | aggregate tok/s |")
    print("|---|---|---|---|---|---|---|---|---|---|---|")
    for path in paths:
        if os.path.exists(path):
            print(row(path))


if __name__ == "__main__":
    main(sys.argv[1:])
