"""B5: turn one measurement round into recommended settings (a person reviews and applies them).

    make aws-recommend                       latest results/aws/measure-*/report.json vs the one before
    .venv/bin/python scripts/aws_recommend.py --apply   also rewrite AWS_TUNED in cdk/task_env.py
                                                        (review with `git diff`, then `make aws-deploy`)

Why not let the live system retune itself: speed measured under load is below the true capacity,
so limits would shrink exactly while a collapse test runs, and the TAs' arrival counts assume a
fixed capacity. So: measure on a quiet stack, compute here, apply as a reviewed redeploy.

Formulas (each one reproduces the value chosen by hand after the first deploy, 2026-12-15):
  TA collapse        ceil(3 x max_rate x 60) over 60 s          (same as measure_throughput.py)
  TA containment     floor(max_rate / 3 x 240) over 240 s
  LIMIT_OTPM         cluster output per minute (aggregate tok/s x 60), down to 500, >= 1000
  LIMIT_RPM          65 % of the answers per minute the cluster finishes, 5..30
  LIMIT_ITPM         1.6 x the cluster's fresh prefill per minute (cached tokens are refunded), to 1000
  QUEUE_TIMEOUT_S    time for the last of MAX_QUEUE to reach a slot + 8 s, to 5, 20..90
  CHAT_PROMPT_MAX    the prompt one message may carry for a ~30 s first token, to 250, 1500..3456
  KNOWLEDGE_MAX      ~6 s of prefill for file passages, to 100, 300..800
"""
import argparse
import glob
import json
import math
import os
import re
import sys

CPU_PARTS = {"0xd0c": "Graviton2 (Neoverse N1)", "0xd40": "Graviton3 (Neoverse V1)", "0xd4f": "Graviton4 (Neoverse V2)"}
TUNED_KEYS = ("LIMIT_OTPM", "LIMIT_RPM", "LIMIT_ITPM", "QUEUE_TIMEOUT_S", "CHAT_PROMPT_MAX_TOKENS", "KNOWLEDGE_MAX_TOKENS")


def _clamp(x, lo, hi):
    return max(lo, min(hi, x))


def _round_to(x, step, mode="nearest"):
    f = {"nearest": round, "down": math.floor, "up": math.ceil}[mode]
    return int(f(x / step) * step)


def cpu_name(part: str) -> str:
    return CPU_PARTS.get((part or "").lower(), part or "unknown")


def recommend(m: dict, previous: dict = None, max_queue: int = 8, slots: int = 4, ctx_per_slot: int = 4096,
              default_max_tokens: int = 512) -> dict:
    cap = m["capacity"]
    rate, agg, t_full = cap["max_rate"], cap["aggregate_tps"], cap["seconds_per_request_full"]
    prefill = m["prefill_tps"]
    settings = {
        "LIMIT_OTPM": max(1000, _round_to(agg * 60, 500, "down")),
        "LIMIT_RPM": _clamp(round(rate * 60 * 0.65), 5, 30),
        "LIMIT_ITPM": max(1000, _round_to(prefill * 60 * 1.6, 1000)),
        "QUEUE_TIMEOUT_S": _clamp(_round_to(max_queue * t_full / slots + 8, 5), 20, 90),
        "CHAT_PROMPT_MAX_TOKENS": _clamp(_round_to(prefill * 30, 250), 1500, ctx_per_slot - default_max_tokens - 128),
        "KNOWLEDGE_MAX_TOKENS": _clamp(_round_to(prefill * 6, 100), 300, 800),
    }
    ta = {"collapse": {"duration": 60, "arrivalCount": max(2, math.ceil(3 * rate * 60))},
          "containment": {"duration": 240, "arrivalCount": max(1, math.floor(rate / 3 * 240))}}
    warnings = []
    lt = m.get("loadtest") or {}
    c = lt.get("containment")
    if c and (c.get("429", 0) or c.get("5xx", 0) or c.get("errors", 0)):
        warnings.append("containment was not clean ({} x 429, {} x 5xx, {} errors): capacity is lower than measured".format(
            c.get("429", 0), c.get("5xx", 0), c.get("errors", 0)))
    k = lt.get("collapse")
    if k and k.get("5xx", 0):
        warnings.append("collapse produced {} x 5xx: overload should be 429 only".format(k["5xx"]))
    if m.get("smoke") and m["smoke"].get("failed"):
        warnings.append("smoke test: {} failed checks".format(m["smoke"]["failed"]))
    if previous:
        if previous.get("cpu_part") and m.get("cpu_part") and previous["cpu_part"] != m["cpu_part"]:
            warnings.append("CPU changed: {} -> {}; re-check the TA numbers".format(
                cpu_name(previous["cpu_part"]), cpu_name(m["cpu_part"])))
        old = previous.get("capacity", {}).get("max_rate")
        if old and rate < old * 0.85:
            warnings.append("capacity dropped {:.0%} ({:.3f} -> {:.3f} req/s)".format(1 - rate / old, old, rate))
    return {"settings": {k: str(v) for k, v in settings.items()}, "ta": ta, "warnings": warnings,
            "cpu": cpu_name(m.get("cpu_part"))}


def current_tuned(path: str) -> dict:
    sys.path.insert(0, os.path.dirname(path))
    import task_env  # noqa: E402
    return dict(task_env.AWS_TUNED)


def apply_tuned(path: str, settings: dict) -> list:
    """Rewrite the values in AWS_TUNED (keys and comments stay); returns what changed."""
    src = open(path).read()
    start = src.index("AWS_TUNED: Dict[str, str] = {")      # only inside the AWS_TUNED block (the same
    end = src.index("\n}", start)                           # keys appear as examples in comments elsewhere)
    block = src[start:end]
    changed = []
    for key, value in settings.items():
        pattern = re.compile(r'("{}":\s*")([^"]*)(")'.format(re.escape(key)))
        match = pattern.search(block)
        if match and match.group(2) != value:
            changed.append((key, match.group(2), value))
            block = pattern.sub(lambda mo: mo.group(1) + value + mo.group(3), block, count=1)
    with open(path, "w") as fh:
        fh.write(src[:start] + block + src[end:])
    return changed


def markdown(rec: dict, current: dict, m: dict) -> str:
    lines = ["## Recommendation ({})".format(m.get("when", "")), "",
             "CPU: **{}**; max rate {:.3f} req/s, aggregate {:.1f} tok/s, prefill {:.0f} tok/s".format(
                 rec["cpu"], m["capacity"]["max_rate"], m["capacity"]["aggregate_tps"], m["prefill_tps"]), "",
             "| Setting | Now | Recommended |", "|---|---|---|"]
    for k in TUNED_KEYS:
        now, new = current.get(k, "-"), rec["settings"][k]
        lines.append("| `{}` | {} | {}{} |".format(k, now, new, "" if now == new else " ←"))
    lines += ["", "TA settings: `load-test.yml` duration {} arrivalCount **{}**; `load-test-containment.yml` duration {} "
              "arrivalCount **{}**".format(rec["ta"]["collapse"]["duration"], rec["ta"]["collapse"]["arrivalCount"],
                                           rec["ta"]["containment"]["duration"], rec["ta"]["containment"]["arrivalCount"])]
    if rec["warnings"]:
        lines += ["", "**Warnings:**"] + ["- " + w for w in rec["warnings"]]
    diff = {k: v for k, v in rec["settings"].items() if current.get(k) != v}
    lines += ["", "Apply: `.venv/bin/python scripts/aws_recommend.py --apply` (edits `AWS_TUNED`), review, `make aws-deploy`"
              + ("; or one-off: `make aws-deploy GATEWAY_ENV='{}'`".format(json.dumps(diff)) if diff else " (nothing to change)")]
    return "\n".join(lines)


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--measure", help="report.json of a measurement round (default: the latest)")
    p.add_argument("--apply", action="store_true", help="rewrite AWS_TUNED in cdk/task_env.py")
    args = p.parse_args()
    reports = sorted(glob.glob("results/aws/measure-*/report.json"))
    path = args.measure or (reports[-1] if reports else None)
    if not path:
        print("no measurement yet: run make aws-measure on a deployed stack")
        return 1
    m = json.load(open(path))
    earlier = [r for r in reports if r < path]
    prev = json.load(open(earlier[-1])) if earlier else None
    tuned_path = os.path.join("cdk", "task_env.py")
    rec = recommend(m, prev)
    text = markdown(rec, current_tuned(tuned_path), m)
    print(text)
    with open(os.path.join(os.path.dirname(path), "recommendation.md"), "w") as fh:
        fh.write(text + "\n")
    if args.apply:
        for key, old, new in apply_tuned(tuned_path, rec["settings"]):
            print("AWS_TUNED {}: {} -> {}".format(key, old, new))
    return 0


if __name__ == "__main__":
    sys.exit(main())
