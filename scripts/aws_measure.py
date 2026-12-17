"""B5: one command for the whole measurement round on a deployed stack (your AWS credentials).

    make aws-measure                   CPU sample, capacity, prefill, smoke test, both course load tests
    make aws-measure ARGS=--quick      skip the load tests and the smoke test (~2 min)
    then: make aws-recommend           suggested limits and TA numbers from this round

Writes results/aws/measure-<UTC time>/report.json + report.md (rows ready for docs/AWS_DEPLOY_LOG.md).
Measure on a QUIET stack: numbers taken under someone else's load are too low.

  cpu       a one-off task of the inference task definition whose model fetcher only prints
            /proc/cpuinfo and exits (so llama never starts); Fargate does not promise a generation
  capacity  scripts/measure_throughput.py (keyless, like the TAs)
  prefill   llama-server's own counters (prompt tokens excluding cached, prompt seconds) before
            and after three uncached prompts of ~450 / ~1,300 / ~2,600 tokens: exact tok/s
  smoke     scripts/aws_smoke.py --test-user
  loadtest  the course containment + collapse at the TA numbers computed from this capacity
"""
import argparse
import json
import math
import os
import random
import re
import subprocess
import sys
import time
from datetime import datetime, timezone

import httpx

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from aws_recommend import cpu_name  # noqa: E402
from aws_smoke import STACK, Aws  # noqa: E402
from aws_auth_env import auth_env  # noqa: E402
from llm_auth import fetch_token  # noqa: E402

PY = sys.executable
WORDS = ("latency throughput queue slot token cache prefill decode replica shard index lease bucket backoff "
         "retry gateway worker model batch thread").split()


# ---------------------------------------------------------------------- parsing (unit-tested)
def parse_prom(text: str, names) -> dict:
    out = {}
    for line in text.splitlines():
        for name in names:
            if line.startswith(name + " "):
                out[name] = float(line.split()[-1])
    return out


def parse_loadtest_md(text: str) -> dict:
    """Rows of scripts/summarize_artillery.py: run | requests | 200 | 429 | 5xx | errors | p50 / p99 | ..."""
    rows = {}
    for line in text.splitlines():
        cells = [c.strip() for c in line.strip().strip("|").split("|")]
        if len(cells) < 7 or not cells[1].isdigit():
            continue
        p50, p99 = (cells[6].split("/") + ["-"])[:2]
        kind = "containment" if cells[0].startswith("containment") else "collapse" if cells[0].startswith("collapse") else cells[0]
        rows[kind] = {"requests": int(cells[1]), "200": int(cells[2]), "429": int(cells[3]), "5xx": int(cells[4]),
                      "errors": int(cells[5]), "p50_ms": p50.strip(), "p99_ms": p99.strip()}
    return rows


def parse_smoke(text: str) -> dict:
    m = re.search(r"(\d+) passed, (\d+) failed, (\d+) skipped", text)
    return {"passed": int(m.group(1)), "failed": int(m.group(2)), "skipped": int(m.group(3))} if m else {"error": "no summary"}


def ta_numbers(max_rate: float) -> dict:
    return {"collapse": [60, max(2, math.ceil(3 * max_rate * 60))],
            "containment": [240, max(1, math.floor(max_rate / 3 * 240))]}


# ---------------------------------------------------------------------- steps (need AWS)
def cpu_sample(aws: Aws) -> dict:
    import boto3
    ecs, logs = boto3.client("ecs"), boto3.client("logs")
    cluster, service = aws.out["ClusterName"], aws.out["InferenceServiceName"]
    svc = ecs.describe_services(cluster=cluster, services=[service])["services"][0]
    script = ("echo CPUINFO-BEGIN; grep -m1 'CPU part' /proc/cpuinfo; grep -m1 'model name' /proc/cpuinfo; "
              "grep -m1 Features /proc/cpuinfo; grep -m1 flags /proc/cpuinfo | cut -c1-120; nproc; echo CPUINFO-END; exit 1")
    started = int(time.time() * 1000)
    task = ecs.run_task(cluster=cluster, taskDefinition=svc["taskDefinition"], launchType="FARGATE",
                        networkConfiguration=svc["networkConfiguration"],
                        overrides={"containerOverrides": [{"name": "model_fetcher", "command": ["sh", "-c", script]}]}
                        )["tasks"][0]["taskArn"]
    ecs.get_waiter("tasks_stopped").wait(cluster=cluster, tasks=[task], WaiterConfig={"Delay": 6, "MaxAttempts": 40})
    group = next(g["logGroupName"] for g in logs.describe_log_groups()["logGroups"]
                 if "Week12ClaudeClone" in g["logGroupName"] and "modelfetcher" in g["logGroupName"].lower())
    text = "\n".join(e["message"] for e in logs.filter_log_events(logGroupName=group, startTime=started)["events"])
    part = re.search(r"CPU part\s*:\s*(0x[0-9a-f]+)", text)
    model = re.search(r"model name\s*:\s*(.+)", text)
    nproc = re.search(r"CPUINFO.*?\n(?:.*\n)*?(\d+)\nCPUINFO-END", text)
    return {"cpu_part": part.group(1) if part else (model.group(1).strip() if model else "unknown"),
            "sve": " sve " in text + " ", "nproc": int(nproc.group(1)) if nproc else None}


def capacity(alb: str, run_dir: str, slots: int, creds: dict) -> dict:
    out = os.path.join(run_dir, "capacity.json")
    env = {k: v for k, v in os.environ.items() if k not in ("LLM_API_KEY", "LLM_TOKEN")}
    env.update(creds)                                    # the Cognito load-test client, like the TAs' token
    subprocess.run([PY, "scripts/measure_throughput.py", "--url", alb, "--slots", str(slots), "--json", out],
                   check=True, env=env, stdout=subprocess.DEVNULL)
    data = json.load(open(out))
    data["url"] = "<alb>"                              # never keep the open endpoint's address in results
    json.dump(data, open(out, "w"), indent=2)
    return data


def prefill(alb: str, creds: dict) -> dict:
    os.environ.update(creds)
    h = httpx.Client(timeout=300, headers={"Authorization": "Bearer " + fetch_token(alb)})
    names = ("llamacpp:prompt_tokens_total", "llamacpp:prompt_seconds_total")
    before = parse_prom(h.get(alb + "/debug/metrics").text, names)
    rng = random.Random(time.time())
    for n in (400, 1200, 2400):                          # random words + a nonce: nothing is cached
        text = " ".join(rng.choice(WORDS) for _ in range(n)) + " #" + str(rng.random())
        h.post(alb + "/v1/chat", json={"messages": [{"role": "user", "content": text + "\nReply with OK."}],
                                       "max_tokens": 1, "stream": False})
    after = parse_prom(h.get(alb + "/debug/metrics").text, names)
    tokens = after[names[0]] - before[names[0]]
    seconds = after[names[1]] - before[names[1]]
    return {"prompt_tokens": int(tokens), "prompt_seconds": round(seconds, 2), "tok_s": round(tokens / max(seconds, 1e-3), 1)}


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--quick", action="store_true", help="no smoke test, no load tests")
    p.add_argument("--slots", type=int, default=4)
    p.add_argument("--skip-cpu", action="store_true")
    args = p.parse_args()
    when = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H%MZ")
    run_dir = os.path.join("results", "aws", "measure-" + when)
    os.makedirs(run_dir, exist_ok=True)
    aws = Aws(STACK)
    alb = "http://" + aws.out["PublicAlbDns"]
    report = {"when": when}
    creds = auth_env(aws)                                # V1_AUTH=oauth: no keyless /v1/chat

    def step(name, fn):
        t0 = time.time()
        print("== {} ...".format(name), flush=True)
        value = fn()
        print("   done in {:.0f} s".format(time.time() - t0), flush=True)
        return value

    if not args.skip_cpu:
        report.update(step("cpu sample", lambda: cpu_sample(aws)))
    report["capacity"] = step("capacity", lambda: capacity(alb, run_dir, args.slots, creds))
    pf = step("prefill", lambda: prefill(alb, creds))
    report["prefill"], report["prefill_tps"] = pf, pf["tok_s"]
    report["ta"] = ta_numbers(report["capacity"]["max_rate"])
    if not args.quick:
        smoke = step("smoke test", lambda: subprocess.run([PY, "scripts/aws_smoke.py", "--test-user"],
                                                            capture_output=True, text=True).stdout)
        report["smoke"] = parse_smoke(smoke)
        (cd, cn), (kd, kn) = report["ta"]["containment"], report["ta"]["collapse"]
        tag = "-" + when
        step("course load tests", lambda: subprocess.run(
            ["make", "-s", "aws-loadtest", "CONTAINMENT={}:{}".format(cd, cn), "COLLAPSE={}:{}".format(kd, kn),
             "TAG=" + tag], check=True, stdout=subprocess.DEVNULL))
        report["loadtest"] = parse_loadtest_md(open(os.path.join("results", "aws", "loadtest" + tag + ".md")).read())

    json.dump(report, open(os.path.join(run_dir, "report.json"), "w"), indent=2)
    c, pf = report["capacity"], report["prefill"]
    rows = ["| | {} | CPU sample | `make aws-measure` | **{}**{} |".format(
                when, cpu_name(report.get("cpu_part")), ", SVE" if report.get("sve") else ""),
            "| | {} | Capacity | `make aws-measure` | one at a time {:.1f} tok/s; 4 at once {:.1f} aggregate; max {:.3f} req/s; "
            "TA: collapse 60 s / {}, containment 240 s / {} |".format(
                when, c["single_tps"], c["aggregate_tps"], c["max_rate"], report["ta"]["collapse"][1],
                report["ta"]["containment"][1]),
            "| | {} | Prefill | `make aws-measure` | **{:.0f} tok/s** ({} uncached prompt tokens in {} s, llama-server's counters) |".format(
                when, pf["tok_s"], pf["prompt_tokens"], pf["prompt_seconds"])]
    if "smoke" in report:
        rows.append("| | {} | Smoke test | `make aws-measure` | {} passed, {} failed |".format(
            when, report["smoke"].get("passed"), report["smoke"].get("failed")))
    for kind, r in (report.get("loadtest") or {}).items():
        rows.append("| | {} | {} | `make aws-measure` | {} × 200, {} × 429, {} × 5xx, p50 / p99 {} / {} ms |".format(
            when, kind, r["200"], r["429"], r["5xx"], r["p50_ms"], r["p99_ms"]))
    md = "# Measurement {}\n\nRows for docs/AWS_DEPLOY_LOG.md (fill in the step numbers):\n\n{}\n".format(when, "\n".join(rows))
    open(os.path.join(run_dir, "report.md"), "w").write(md)
    print(md)
    print("next: make aws-recommend")
    return 0


if __name__ == "__main__":
    sys.exit(main())
