"""The TA hand-off for the graded load test, from the live deployment.

  make ta-handoff TEAM="Name One, Name Two"

1. mints the TAs' credential: a Cognito client-credentials token (24 h on the graded stack,
   V1_AUTH=oauth), and checks that /v1/chat without it is refused (401: auth is really on)
2. sends the class request exactly as the TAs will (POST /v1/chat, max_tokens 200,
   stream false, 180 s timeout) with that token and fails loudly if it does not work
3. runs measure_throughput.py with ALB_DNS set (never localhost) and the token, keeps its output
4. turns the measured max rate into the two Artillery specs (collapse 3x above it,
   containment 3x below it), the same formula as aws_measure / aws_recommend
5. writes results/aws-handoff.md (git-ignored: it holds the endpoint and the credentials);
   what it prints has the token and secret masked

Needs a deployed stack (results/aws-outputs.json) and your AWS credentials (one Cognito read).
Re-run it within 24 h of class so the token is still valid at the end.
"""
from __future__ import annotations

import argparse
import csv
import json
import os
import random
import re
import subprocess
import sys
import time

import httpx

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from aws_measure import ta_numbers  # noqa: E402
from aws_recommend import cpu_name  # noqa: E402

AUTH_ENV = ("LLM_API_KEY", "LLM_TOKEN", "LLM_CLIENT_ID", "LLM_CLIENT_SECRET")


# ---------------------------------------------------------------------- pure parts (unit-tested)
def parse_target(text: str) -> str:
    m = re.search(r"^Target:\s*(\S+)", text, re.M)
    return m.group(1) if m else ""


def check_target(text: str, alb_dns: str) -> None:
    target = parse_target(text)
    if not target or alb_dns not in target or "localhost" in target:
        raise SystemExit("measure_throughput measured {!r}, not the ALB {!r}".format(target, alb_dns))


def specs(max_rate: float) -> dict:
    ta = ta_numbers(max_rate)
    (kd, kn), (cd, cn) = ta["collapse"], ta["containment"]
    return {"collapse": {"duration": kd, "arrivalCount": kn, "rate": round(kn / kd, 3),
                         "x_capacity": round(kn / kd / max_rate, 1)},
            "containment": {"duration": cd, "arrivalCount": cn, "rate": round(cn / cd, 3),
                            "x_capacity": round(cn / cd / max_rate, 2)}}


def auth_text(auth: dict | None) -> str:
    if not auth:
        return "Not needed: `/v1/chat` accepts requests without credentials on this deploy."
    return "\n".join([
        "`/v1/chat` requires OAuth 2.0 (Cognito, client-credentials); requests without a token get **401**.",
        "   - **Header:** `Authorization`, value `Bearer {}`".format(auth["token"]),
        "   - **Valid until:** {} (24 h). In Artillery, on the `post` request: `headers: {{ Authorization: \"Bearer <token>\" }}` "
        "(next to `url` and `json`).".format(auth["expires"]),
        "   - **Backup (mint a new token):** `POST {}` with HTTP Basic `client_id:client_secret`, "
        "body `grant_type=client_credentials&scope={}`; client id `{}`, client secret `{}`".format(
            auth["token_url"], auth["scope"], auth["client_id"], auth["client_secret"]),
    ])


def mask(md: str, auth: dict | None) -> str:
    for key in ("token", "client_secret"):
        if auth and auth.get(key):
            md = md.replace(auth[key], auth[key][:6] + "...(in the file)")
    return md


def markdown(alb_dns: str, slots: int, compute: str, measure_text: str, max_rate: float,
             auth: dict | None, team: str, check: dict) -> str:
    s = specs(max_rate)
    k, c = s["collapse"], s["containment"]
    return "\n".join([
        "# Load-test hand-off",
        "",
        "1. **Public URL:** `http://{}` (the `PublicAlbDns` output). **Compute:** {}.".format(alb_dns, compute),
        "2. **Slots:** {}.".format(slots),
        "3. **`measure_throughput.py` output** from this deployment (`Target:` is the ALB, not localhost):",
        "",
        "```",
        measure_text.strip(),
        "```",
        "",
        "4. **Specs** (max sustainable rate {:.3f} req/s):".format(max_rate),
        "   - `load-test.yml` (collapse): `duration: {}`, `arrivalCount: {}` = {} req/s, **{}x** the max rate".format(
            k["duration"], k["arrivalCount"], k["rate"], k["x_capacity"]),
        "   - `load-test-containment.yml` (containment): `duration: {}`, `arrivalCount: {}` = {} req/s, "
        "**{}x** the max rate".format(c["duration"], c["arrivalCount"], c["rate"], c["x_capacity"]),
        "5. **Credentials:** {}".format(auth_text(auth)),
        "6. **Team:** {}".format(team or "(add names)"),
        "",
        "Checked just before writing this: the class request (`POST /v1/chat`, `max_tokens` 200, `stream: false`, "
        "180 s timeout{}) returned **HTTP {}** in {:.1f} s with {} output tokens{}.".format(
            ", with the token above" if auth else ", no credentials", check["status"], check["seconds"],
            check.get("output_tokens", "?"),
            "; the same request without a token got HTTP {}".format(check["keyless"]) if "keyless" in check else ""),
        "",
    ])


# ---------------------------------------------------------------------- live parts
def mint_token(creds: dict) -> dict:
    r = httpx.post(creds["OAUTH_TOKEN_URL"], auth=(creds["LLM_CLIENT_ID"], creds["LLM_CLIENT_SECRET"]),
                   data={"grant_type": "client_credentials", "scope": creds["OAUTH_SCOPE"]}, timeout=15)
    r.raise_for_status()
    data = r.json()
    expires = time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime(time.time() + int(data.get("expires_in", 3600))))
    return {"token": data["access_token"], "expires": expires, "hours": int(data.get("expires_in", 3600)) // 3600,
            "token_url": creds["OAUTH_TOKEN_URL"], "scope": creds["OAUTH_SCOPE"],
            "client_id": creds["LLM_CLIENT_ID"], "client_secret": creds["LLM_CLIENT_SECRET"]}


def class_request(base: str, token: str | None = None) -> dict:
    prompts = [r["prompt"] for r in csv.DictReader(open(os.path.join(ROOT, "load-test", "prompts.csv")))]
    body = {"messages": [{"role": "user", "content": random.choice(prompts)}], "max_tokens": 200, "stream": False}
    headers = {"Authorization": "Bearer " + token} if token else {}
    t0 = time.time()
    r = httpx.post(base + "/v1/chat", json=body, headers=headers, timeout=180)
    out = {"status": r.status_code, "seconds": time.time() - t0}
    try:
        data = json.loads(r.text)                  # leading heartbeat whitespace is valid JSON
    except ValueError:
        data = {}
    if r.status_code != 200 or "error" in data or not data.get("text"):
        hint = " (token refused)" if r.status_code == 401 else ""
        raise SystemExit("class request failed: HTTP {}{} {}".format(r.status_code, hint, r.text[:300]))
    out["output_tokens"] = data.get("output_tokens")
    return out


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--team", default=os.environ.get("TEAM", ""))
    p.add_argument("--slots", type=int, default=4, help="the inference_slots value deployed")
    p.add_argument("--outputs", default=os.path.join(ROOT, "results", "aws-outputs.json"))
    p.add_argument("--out", default=os.path.join(ROOT, "results", "aws-handoff.md"))
    p.add_argument("--open", action="store_true", help="the deploy has keyless /v1/chat (V1_AUTH with open)")
    args = p.parse_args()

    alb = json.load(open(args.outputs))["Week12ClaudeCloneStack"]["PublicAlbDns"]
    base = "http://" + alb
    env = {k: v for k, v in os.environ.items() if k not in AUTH_ENV}   # measure exactly as a keyless TA would
    env["ALB_DNS"] = alb

    auth = None
    if not args.open:
        sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
        from aws_auth_env import auth_env
        from aws_smoke import STACK, Aws
        print("== token (Cognito client credentials) ...", flush=True)
        auth = mint_token(auth_env(Aws(STACK)))
        print("   valid until", auth["expires"])
        if auth["hours"] < 12:
            print("   WARNING: the token lasts {} h; deploy with -c loadtest_token_hours=24".format(auth["hours"]))
        env["LLM_TOKEN"] = auth["token"]

    print("== class request ...", flush=True)
    check = class_request(base, auth["token"] if auth else None)
    print("   HTTP {} in {:.1f} s".format(check["status"], check["seconds"]))
    if auth:
        keyless = httpx.post(base + "/v1/chat", json={"messages": [{"role": "user", "content": "hi"}], "max_tokens": 1,
                                                       "stream": False}, timeout=30).status_code
        check["keyless"] = keyless
        print("   without a token: HTTP", keyless)
        if keyless != 401:
            raise SystemExit("/v1/chat answered without a token (HTTP {}): auth is not on".format(keyless))

    print("== measure_throughput.py (ALB_DNS set) ...", flush=True)
    raw = os.path.join(ROOT, "results", "aws-handoff-capacity.json")
    text = subprocess.run([sys.executable, os.path.join(ROOT, "scripts", "measure_throughput.py"),
                           "--slots", str(args.slots), "--recommend", "--json", raw],
                          env=env, capture_output=True, text=True, check=True).stdout
    check_target(text, alb)
    max_rate = json.load(open(raw))["max_rate"]

    compute = "CPU, no GPU: AWS Fargate, 4 vCPU / 8 GB, ARM64 (Graviton)"
    aws_dir = os.path.join(ROOT, "results", "aws")
    reports = sorted(d for d in os.listdir(aws_dir) if d.startswith("measure-"))
    latest = os.path.join(aws_dir, reports[-1], "report.json") if reports else ""
    if latest and os.path.getmtime(latest) > os.path.getmtime(args.outputs):   # only a sample of THIS deploy
        rep = json.load(open(latest))
        if rep.get("cpu_part"):
            compute += "; CPU sample {}: {}".format(rep["when"], cpu_name(rep["cpu_part"]))

    md = markdown(alb, args.slots, compute, text, max_rate, auth=auth, team=args.team, check=check)
    open(args.out, "w").write(md)
    os.chmod(args.out, 0o600)
    print(mask(md, auth))
    print("written to", os.path.relpath(args.out, ROOT), "(git-ignored, mode 600: it holds the credentials)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
