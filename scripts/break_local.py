"""Local Break scenarios H-K (the course's A-D use scripts/break_scenarios.py).

  python3 scripts/break_local.py context    H: a long, digit-heavy chat vs one slot's context
  python3 scripts/break_local.py crash      I: llama-server killed mid-stream
  python3 scripts/break_local.py oom        J: risky vs defended memory settings under a limit
  python3 scripts/break_local.py stampede   K: cold prompt cache after a restart

Needs the stack running (make up). Uses the chat API through the gateway (dev login),
llama-server directly on :8090 for the undefended baselines, and docker for faults.
"""
import argparse
import json
import os
import statistics
import subprocess
import sys
import threading
import time
import uuid

import httpx

GW = os.environ.get("GATEWAY", "http://localhost:8000")
LLAMA = os.environ.get("LLAMA", "http://localhost:8090")
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

# pick up MODEL_DIR / MODEL_FILE etc. from .env when run directly (not via make)
if os.path.exists(os.path.join(ROOT, ".env")):
    for _line in open(os.path.join(ROOT, ".env")):
        if "=" in _line and not _line.lstrip().startswith("#"):
            _k, _v = _line.strip().split("=", 1)
            os.environ.setdefault(_k, _v)


def log_lines(n, start=0):
    return "\n".join("req-{:05d} latency={}ms status=200".format(i, 40 + (i * 7) % 300) for i in range(start, start + n))


def login(c, name):
    tok = c.post(GW + "/auth/dev-login", json={"username": name}).json()["token"]
    return {"Authorization": "Bearer " + tok}


def send(c, h, chat_id, content, max_tokens=64, on_delta=None, regenerate=False):
    """POST a message, return (status, events, ttft_s)."""
    events, start, ttft = [], time.monotonic(), None
    body = {"content": content, "client_msg_id": uuid.uuid4().hex, "max_tokens": max_tokens, "regenerate": regenerate}
    with c.stream("POST", "{}/api/chats/{}/messages".format(GW, chat_id), json=body, headers=h) as r:
        if r.status_code != 200:
            return r.status_code, [{"type": "http", "body": r.read().decode()[:200]}], None
        try:
            for line in r.iter_lines():
                if line.startswith("data: "):
                    ev = json.loads(line[6:])
                    events.append(ev)
                    if ev["type"] == "delta":
                        if ttft is None:
                            ttft = time.monotonic() - start
                        if on_delta:
                            on_delta(ev)
        except httpx.HTTPError as exc:
            events.append({"type": "transport", "error": type(exc).__name__})
    return 200, events, ttft


def compose(*args, env=None):
    return subprocess.run(["docker", "compose"] + list(args), cwd=ROOT, env=dict(os.environ, **(env or {})),
                          capture_output=True, text=True)


def wait_ready(timeout=180):
    start = time.monotonic()
    while time.monotonic() - start < timeout:
        try:
            if httpx.get(GW + "/ready", timeout=2).status_code == 200:
                return time.monotonic() - start
        except httpx.HTTPError:
            pass
        time.sleep(0.5)
    return None


# ---------------------------------------------------------------------- H
def scenario_context(turns=24, lines=40):
    """Each turn adds ~40 log lines (~800 real tokens: digits tokenize one per character)."""
    print("H. context overflow: {} turns x {} log lines, max_tokens 64, slot = 4096 tokens\n".format(turns, lines))
    print("Undefended: the full history sent straight to llama-server (no trimming)")
    history, failed_at = [], None
    with httpx.Client(timeout=300) as c:
        for t in range(turns):
            history.append({"role": "user", "content": "Batch {}:\n{}\nHow many lines?".format(t, log_lines(lines, t * lines))})
            r = c.post(LLAMA + "/v1/chat/completions", json={"messages": history, "max_tokens": 16})
            if r.status_code != 200:
                failed_at = t + 1
                print("  turn {:>2}: HTTP {} {}".format(t + 1, r.status_code, r.json().get("error", {}).get("message", "")[:90]))
                break
            history.append({"role": "assistant", "content": r.json()["choices"][0]["message"]["content"]})
            print("  turn {:>2}: ok, prompt_tokens={}".format(t + 1, r.json()["usage"]["prompt_tokens"]))
        print("\nDefended: the same conversation through the gateway (trimming to the slot budget)")
        h = login(c, "break-h")
        chat = c.post(GW + "/api/chats", json={"title": "Break H"}, headers=h).json()
        ok = 0
        for t in range(turns):
            code, evs, _ = send(c, h, chat["chat_id"], "Batch {}:\n{}\nHow many lines?".format(t, log_lines(lines, t * lines)), 16)
            meta = next((e for e in evs if e["type"] == "meta"), {})
            done = next((e for e in evs if e["type"] == "done"), {})
            ok += done.get("status") == "complete"
            print("  turn {:>2}: HTTP {} status={} prompt_tokens={} dropped={} budget={}".format(
                t + 1, code, done.get("status"), meta.get("prompt_tokens"), meta.get("dropped"), meta.get("budget")))
    print("\nResult: undefended failed at turn {}; defended completed {}/{} turns.".format(failed_at or "-", ok, turns))


# ---------------------------------------------------------------------- I
def scenario_crash():
    print("I. llama-server killed mid-stream\n")
    with httpx.Client(timeout=300) as c:
        h = login(c, "break-i")
        chat = c.post(GW + "/api/chats", json={"title": "Break I"}, headers=h).json()
        got = []
        killed = {}

        def killer():
            while len(got) < 20:
                time.sleep(0.05)
            killed["t"] = time.monotonic()
            subprocess.run(["docker", "compose", "kill", "llama"], cwd=ROOT, capture_output=True)

        threading.Thread(target=killer, daemon=True).start()
        code, evs, _ = send(c, h, chat["chat_id"], "Write a long essay about the history of computing.", 600,
                            on_delta=lambda e: got.append(e["text"]))
        detect = time.monotonic() - killed.get("t", time.monotonic())
        err = next((e for e in evs if e["type"] == "error"), None)
        done = next((e for e in evs if e["type"] == "done"), {})
        print("  tokens before the kill : {}".format(len(got)))
        print("  error event            : {}".format(err))
        print("  stream closed cleanly  : {} (status={}) {:.2f}s after the kill".format(bool(done), done.get("status"), detect))
        saved = c.get("{}/api/chats/{}".format(GW, chat["chat_id"]), headers=h).json()["messages"][-1]
        print("  saved assistant message: status={} chars={}".format(saved["status"], len(saved["content"])))
        r = httpx.get(GW + "/ready")
        print("  /ready while down      : {} Retry-After={}".format(r.status_code, r.headers.get("retry-after")))
        for _ in range(50):                            # let the kill finish before restarting
            st = subprocess.run(["docker", "compose", "ps", "-a", "--format", "{{.State}}", "llama"], cwd=ROOT,
                                capture_output=True, text=True).stdout.strip()
            if st == "exited":
                break
            time.sleep(0.2)
        res = compose("start", "llama")                # what ECS does when the essential container dies
        if res.returncode != 0:
            print("  docker compose start failed: {}".format(res.stderr.strip()[:200]))
        took = wait_ready()
        print("  restart -> ready       : {:.1f}s (container start + model load)".format(took or -1))
        code, evs, _ = send(c, h, chat["chat_id"], "", 64, regenerate=True)
        done = next((e for e in evs if e["type"] == "done"), {})
        print("  Regenerate after restart: status={}".format(done.get("status")))


# ---------------------------------------------------------------------- J
def scenario_oom(limit="3g"):
    print("J. memory pressure: same 2B model, two configurations, each under a {} memory limit\n".format(limit))
    model_dir = os.path.abspath(os.path.join(ROOT, os.environ.get("MODEL_DIR", "models")))
    model = os.environ.get("MODEL_FILE", "Qwen3.5-2B-Q4_K_M.gguf")
    configs = {
        "risky    (weights copied to RAM, f16 KV, ctx 131072 = 8 x 16384, cache-ram 8192)":
            {"LLAMA_CTX": "131072", "LLAMA_PARALLEL": "8", "LLAMA_KV_TYPE": "f16", "LLAMA_CACHE_RAM": "8192",
             "LLAMA_EXTRA_ARGS": "--load-mode none"},
        "defended (mmap, q8_0 KV, ctx 16384 = 4 x 4096, cache-ram 1024)":
            {"LLAMA_CTX": "16384", "LLAMA_PARALLEL": "4", "LLAMA_KV_TYPE": "q8_0", "LLAMA_CACHE_RAM": "1024"},
    }
    for label, env in configs.items():
        name = "mcc-break-j"
        subprocess.run(["docker", "rm", "-f", name], capture_output=True)
        args = ["docker", "run", "-d", "--name", name, "--memory", limit, "--memory-swap", limit,
                "-v", "{}:/models:ro".format(model_dir), "-e", "MODEL_PATH=/models/" + model, "-e", "LLAMA_THREADS=4"]
        for k, v in env.items():
            args += ["-e", "{}={}".format(k, v)]
        subprocess.run(args + ["mini-claude-llama"], capture_output=True, text=True)
        status, peak, t0 = "timeout", 0, time.monotonic()
        while time.monotonic() - t0 < 90:
            time.sleep(0.5)
            cur = subprocess.run(["docker", "exec", name, "cat", "/sys/fs/cgroup/memory.peak"],
                                 capture_output=True, text=True).stdout.strip()
            if cur.isdigit():
                peak = max(peak, int(cur))
            st = json.loads(subprocess.run(["docker", "inspect", name], capture_output=True, text=True).stdout or "[{}]")[0].get("State", {})
            if not st.get("Running", False):
                status = "EXITED code={} OOMKilled={} after {:.1f}s".format(st.get("ExitCode"), st.get("OOMKilled"),
                                                                       time.monotonic() - t0)
                break
            logs = subprocess.run(["docker", "logs", name], capture_output=True, text=True)
            if "listening on" in logs.stdout + logs.stderr:
                status = "healthy: model loaded in {:.1f}s".format(time.monotonic() - t0)
                break
        print("  {}\n     -> {} | peak cgroup memory {:.0f} MiB of {}".format(label, status, peak / 2**20, limit))
        subprocess.run(["docker", "rm", "-f", name], capture_output=True)


# ---------------------------------------------------------------------- K
def scenario_stampede(users=8):
    print("K. cold-cache stampede: {} chats with ~1,500-token histories, follow-ups warm vs right after a restart\n".format(users))
    with httpx.Client(timeout=300) as c:
        h = [login(c, "break-k-{}".format(i)) for i in range(users)]
        chats = [c.post(GW + "/api/chats", json={"title": "K{}".format(i)}, headers=h[i]).json() for i in range(users)]
        print("  building histories ...")
        threads = [threading.Thread(target=send, args=(c, h[i], chats[i]["chat_id"],
                                                        "Data {}:\n{}\nSay ok.".format(i, log_lines(75, i * 100)), 8))
                   for i in range(users)]
        [t.start() for t in threads]
        [t.join() for t in threads]

        def burst(label):
            results = [None] * users

            def one(i):
                results[i] = send(c, h[i], chats[i]["chat_id"], "Summarize the data in one sentence.", 32)
            ts = [threading.Thread(target=one, args=(i,)) for i in range(users)]
            [t.start() for t in ts]
            [t.join() for t in ts]
            ttfts = [r[2] for r in results if r and r[2] is not None]
            codes = [r[0] for r in results]
            errors = [e.get("reason") for r in results for e in r[1] if e.get("type") == "error"]
            stats = [next((e for e in r[1] if e.get("type") == "done"), {}).get("stats") or {} for r in results]
            served = [x for x in stats if x.get("ttft_ms") is not None]
            queue = [x["queue_ms"] / 1000 for x in served if x.get("queue_ms") is not None]
            prefill = [(x["ttft_ms"] - (x.get("queue_ms") or 0)) / 1000 for x in served]
            cached = sum(x.get("cached_tokens") or 0 for x in served)
            prompt = sum(x.get("prompt_tokens") or 0 for x in served) or 1
            print("  {:<22} served={} | TTFT p50={:.1f}s max={:.1f}s = queue p50 {:.1f}s + prefill p50 {:.1f}s | "
                  "prompt cache hit {:.0%} | http429={} errors={}".format(
                      label, len(served), statistics.median(ttfts) if ttfts else -1, max(ttfts) if ttfts else -1,
                      statistics.median(queue) if queue else -1, statistics.median(prefill) if prefill else -1,
                      cached / prompt, codes.count(429), dict((k, errors.count(k)) for k in set(errors))))

        burst("warm cache")
        time.sleep(3)
        compose("restart", "llama")
        print("  restarted llama-server: ready in {:.1f}s".format(wait_ready() or -1))
        burst("cold cache (restart)")


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("scenario", choices=["context", "crash", "oom", "stampede"])
    a = p.parse_args()
    {"context": scenario_context, "crash": scenario_crash, "oom": scenario_oom, "stampede": scenario_stampede}[a.scenario]()


if __name__ == "__main__":
    sys.exit(main())
