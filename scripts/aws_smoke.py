"""Smoke test for a deployed stack (or, with --local, for docker compose).

    make aws-smoke                 after `make aws-deploy` (reads the stack outputs; your AWS credentials)
    make smoke-local               same checks against http://localhost:8080 / :8000

Every check walks a real path through the system:
  front door   web page, /auth/config, /ready through CloudFront; ALB refuses /api without
               the CloudFront secret (403) and hides /internal (404)
  /v1/chat     keyless when V1_AUTH has open; a bad token is 401; a client-credentials
               token from Cognito (or the local /oauth2/token) works
  chat UI      sign in, stream an answer (pings/deltas/done), auto title (SQS -> worker ->
               /internal/complete), search finds it, project + file -> answer with sources,
               Stop frees the llama slot, deletes
  AWS only     DLQs empty, EMF metrics arriving in CloudWatch
On AWS, --test-user creates a throwaway Cognito user for the UI checks and deletes it at the end.
"""
import argparse
import base64
import json
import os
import secrets
import sys
import time

import httpx

STACK = "Week12ClaudeCloneStack"
results = []


def check(name, ok, detail=""):
    results.append({"check": name, "ok": ok, "detail": detail})
    print("  [{}] {}{}".format({True: "PASS", False: "FAIL", None: "SKIP"}[ok], name, (": " + detail) if detail else ""),
          flush=True)
    return ok


def sse(resp):
    events, pings = [], 0
    for line in resp.iter_lines():
        if line.startswith(":"):
            pings += 1
        elif line.startswith("data: "):
            events.append(json.loads(line[6:]))
    return events, pings


def poll(fn, timeout, step=2.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        value = fn()
        if value:
            return value
        time.sleep(step)
    return None


class Aws:
    def __init__(self, stack):
        import boto3
        self.boto3 = boto3
        cfn = boto3.client("cloudformation")
        self.out = {o["OutputKey"]: o["OutputValue"] for o in cfn.describe_stacks(StackName=stack)["Stacks"][0]["Outputs"]}
        self.resources = cfn.describe_stack_resources(StackName=stack)["StackResources"]

    def machine_secret(self):
        c = self.boto3.client("cognito-idp").describe_user_pool_client(
            UserPoolId=self.out["UserPoolId"], ClientId=self.out["LoadTestClientId"])
        return c["UserPoolClient"]["ClientSecret"]

    def create_user(self):
        idp = self.boto3.client("cognito-idp")
        email, password = "smoke-{}@example.com".format(secrets.token_hex(4)), "Sm0ke-" + secrets.token_urlsafe(12)
        idp.admin_create_user(UserPoolId=self.out["UserPoolId"], Username=email, MessageAction="SUPPRESS",
                              UserAttributes=[{"Name": "email", "Value": email}, {"Name": "email_verified", "Value": "true"}])
        idp.admin_set_user_password(UserPoolId=self.out["UserPoolId"], Username=email, Password=password, Permanent=True)
        tok = idp.initiate_auth(ClientId=self.out["WebClientId"], AuthFlow="USER_PASSWORD_AUTH",
                                AuthParameters={"USERNAME": email, "PASSWORD": password})
        return email, tok["AuthenticationResult"]["AccessToken"]

    def delete_user(self, email):
        self.boto3.client("cognito-idp").admin_delete_user(UserPoolId=self.out["UserPoolId"], Username=email)

    def dlq_depths(self):
        sqs = self.boto3.client("sqs")
        out = {}
        for r in self.resources:
            if r["ResourceType"] == "AWS::SQS::Queue" and "Dlq" in r["LogicalResourceId"]:
                attrs = sqs.get_queue_attributes(QueueUrl=r["PhysicalResourceId"],
                                                 AttributeNames=["ApproximateNumberOfMessages"])["Attributes"]
                out[r["LogicalResourceId"]] = int(attrs["ApproximateNumberOfMessages"])
        return out

    def emf_metrics(self):
        cw = self.boto3.client("cloudwatch")
        return sorted({m["MetricName"] for m in cw.list_metrics(Namespace="INFO7375/ClaudeClone").get("Metrics", [])})


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--local", action="store_true", help="docker compose instead of AWS")
    p.add_argument("--stack", default=STACK)
    p.add_argument("--web", default="http://localhost:8080")
    p.add_argument("--alb", default="http://localhost:8000")
    p.add_argument("--test-user", action="store_true", help="AWS: create (and delete) a Cognito user for the UI checks")
    p.add_argument("--ready-timeout", type=float, default=600, help="seconds to wait for the model (cold start)")
    args = p.parse_args()

    aws = None if args.local else Aws(args.stack)
    web = args.web if args.local else aws.out["WebUrl"]
    alb = args.alb if args.local else "http://" + aws.out["PublicAlbDns"]
    print("smoke test: web {}  alb {}".format(web, alb), flush=True)
    h = httpx.Client(timeout=httpx.Timeout(30.0, read=180.0))
    word = "smoke" + secrets.token_hex(3)

    # ------------------------------------------------------------ front door
    r = h.get(web + "/")
    check("web page", r.status_code == 200 and "Mini Claude" in r.text, "HTTP {}".format(r.status_code))
    cfg = h.get(web + "/auth/config").json()
    check("auth config through the front door", cfg.get("mode") == ("local" if args.local else "cognito"), cfg.get("mode"))
    t0 = time.time()
    ready = poll(lambda: h.get(web + "/ready").status_code == 200, args.ready_timeout, 5)
    check("model ready", bool(ready), "after {:.0f} s".format(time.time() - t0))
    dbg = h.get(alb + "/debug/config").json()
    raw = dbg.get("v1_auth", [])
    v1 = set(raw if isinstance(raw, list) else str(raw).split(","))
    if not args.local:
        check("ALB refuses /api without the CloudFront secret", h.get(alb + "/api/chats").status_code == 403)
        check("ALB hides /internal", h.get(alb + "/internal/capacity").status_code == 404)
    slots = h.get(alb + "/debug/slots").json()
    check("debug slots (course notebook)", isinstance(slots, list) and len(slots) >= 1, "{} slots".format(len(slots)))

    # ------------------------------------------------------------ /v1/chat
    body = {"messages": [{"role": "user", "content": "Say OK."}], "max_tokens": 8, "stream": False}
    r = h.post(alb + "/v1/chat", json=body)
    if "open" in v1:
        check("/v1/chat keyless (open)", r.status_code == 200 and r.json().get("output_tokens", 0) > 0, "HTTP {}".format(r.status_code))
    else:
        check("/v1/chat keyless refused (no open)", r.status_code == 401, "HTTP {}".format(r.status_code))
    if not args.local and "open" in v1:       # the TAs may be handed the CloudFront URL instead of the ALB's
        r = h.post(web + "/v1/chat", json=body)
        check("/v1/chat keyless through CloudFront", r.status_code == 200, "HTTP {}".format(r.status_code))
    r = h.post(alb + "/v1/chat", json=body, headers={"Authorization": "Bearer not-a-token"})
    check("/v1/chat bad token is 401", r.status_code == 401, "HTTP {}".format(r.status_code))
    if "oauth" in v1:
        if args.local:
            cid, csec = (os.environ.get("OAUTH_CLIENTS", "").split(",")[0] + ":").split(":")[:2]
            token_url, scope = alb + "/oauth2/token", "mini-claude/chat"
        else:
            cid, csec = aws.out["LoadTestClientId"], aws.machine_secret()
            token_url, scope = aws.out["OAuthTokenUrl"], aws.out["OAuthScope"]
        if cid and csec:
            basic = base64.b64encode("{}:{}".format(cid, csec).encode()).decode()
            tr = h.post(token_url, data={"grant_type": "client_credentials", "scope": scope},
                        headers={"Authorization": "Basic " + basic})
            ok = tr.status_code == 200
            if ok:
                r = h.post(alb + "/v1/chat", json=body, headers={"Authorization": "Bearer " + tr.json()["access_token"]})
                ok = r.status_code == 200
            check("/v1/chat with a client-credentials token", ok, "token HTTP {}, chat HTTP {}".format(
                tr.status_code, r.status_code if tr.status_code == 200 else "-"))
            if ok and not args.local:          # CloudFront must forward Authorization on /v1/* too
                r = h.post(web + "/v1/chat", json=body, headers={"Authorization": "Bearer " + tr.json()["access_token"]})
                check("/v1/chat with the token through CloudFront", r.status_code == 200, "HTTP {}".format(r.status_code))
        else:
            check("/v1/chat with a client-credentials token", None, "no OAUTH_CLIENTS in the environment")

    # ------------------------------------------------------------ chat UI (signed in)
    user = None
    if args.local:
        token = h.post(web + "/auth/dev-login", json={"username": word}).json()["token"]
    elif args.test_user:
        user, token = aws.create_user()
    else:
        token = None
        check("chat UI checks", None, "pass --test-user to run them on AWS")
    try:
        if token:
            ui_checks(h, web, alb, {"Authorization": "Bearer " + token}, word, cfg)
    finally:
        if user:
            aws.delete_user(user)

    # ------------------------------------------------------------ AWS plumbing
    if aws:
        depths = aws.dlq_depths()
        check("dead-letter queues empty", bool(depths) and not any(depths.values()), json.dumps(depths))
        names = poll(aws.emf_metrics, 180, 15) or []
        check("EMF metrics in CloudWatch", "SlotsBusy" in names, ", ".join(names[:6]) or "none yet")

    failed = [r for r in results if r["ok"] is False]
    print("\n{} passed, {} failed, {} skipped".format(sum(r["ok"] is True for r in results), len(failed),
                                                      sum(r["ok"] is None for r in results)))
    os.makedirs("results", exist_ok=True)
    with open("results/{}-smoke.json".format("local" if args.local else "aws"), "w") as fh:
        json.dump(results, fh, indent=2)
    return 1 if failed else 0


def ui_checks(h, web, alb, auth, word, cfg):
    api = web + "/api"
    chat = h.post(api + "/chats", json={}, headers=auth).json()
    t0 = time.time()
    with h.stream("POST", "{}/chats/{}/messages".format(api, chat["chat_id"]), headers=auth,
                  json={"content": "Reply with one short sentence about the code word {}.".format(word),
                        "client_msg_id": "smoke-" + secrets.token_hex(6)}) as r:
        events, pings = sse(r)
    done = next((e for e in events if e["type"] == "done"), {})
    deltas = sum(e["type"] == "delta" for e in events)
    check("stream an answer through the front door", done.get("status") == "complete" and deltas > 0,
          "{} deltas, {} pings, {:.1f} s".format(deltas, pings, time.time() - t0))

    titled = poll(lambda: h.get("{}/chats/{}".format(api, chat["chat_id"]), headers=auth).json()["chat"]["title"] != "New chat", 120, 3)
    check("auto title (SQS -> worker -> gateway)", bool(titled))
    if cfg.get("search_enabled"):
        found = poll(lambda: any(x["chat_id"] == chat["chat_id"] for x in
                                 h.get(api + "/search", params={"q": word}, headers=auth).json().get("results", [])), 60, 3)
        check("search finds the new chat", bool(found))
    else:
        check("search finds the new chat", None, "search is off")

    project = h.post(api + "/projects", json={"name": "Smoke " + word, "instructions": "Answer in one sentence."}, headers=auth).json()
    fact = "The {} reactor is cooled by liquid sodium at 550 degrees.".format(word)
    up = h.post("{}/projects/{}/files".format(api, project["project_id"]), headers=auth,
                json={"name": "facts.md", "content": fact})
    pchat = h.post(api + "/chats", json={"project_id": project["project_id"]}, headers=auth).json()
    with h.stream("POST", "{}/chats/{}/messages".format(api, pchat["chat_id"]), headers=auth,
                  json={"content": "How is the {} reactor cooled?".format(word), "client_msg_id": "smoke-" + secrets.token_hex(6)}) as r:
        events, _ = sse(r)
    meta = next((e for e in events if e["type"] == "meta"), {})
    check("project file used as a source", up.status_code == 201 and any(s["name"] == "facts.md" for s in meta.get("sources", [])),
          "upload HTTP {}".format(up.status_code))

    # Stop: close the stream after the first token; llama must free the slot (client abort through the proxies)
    stop_chat = h.post(api + "/chats", json={}, headers=auth).json()
    with h.stream("POST", "{}/chats/{}/messages".format(api, stop_chat["chat_id"]), headers=auth,
                  json={"content": "Write a detailed 1,500-word essay about the history of the printing press.",
                        "max_tokens": 900,
                        "client_msg_id": "smoke-" + secrets.token_hex(6)}) as r:
        for line in r.iter_lines():
            if line.startswith("data: ") and json.loads(line[6:])["type"] == "delta":
                break
    t0 = time.time()
    time.sleep(2)
    going = any(s.get("is_processing") for s in h.get(alb + "/debug/slots").json())
    freed = poll(lambda: not any(s.get("is_processing") for s in h.get(alb + "/debug/slots").json()), 40, 1)
    # the chat UI keeps an abandoned answer for the resume window (10 s), then frees the slot
    check("closing the stream frees the llama slot (after the resume window)", bool(freed) and going,
          "{:.1f} s; still generating at 2 s: {}".format(time.time() - t0, going))

    codes = [h.delete("{}/projects/{}".format(api, project["project_id"]), headers=auth).status_code,
             h.delete("{}/chats/{}".format(api, chat["chat_id"]), headers=auth).status_code,
             h.delete("{}/chats/{}".format(api, stop_chat["chat_id"]), headers=auth).status_code]
    gone = poll(lambda: h.get("{}/chats/{}".format(api, pchat["chat_id"]), headers=auth).status_code == 404, 60, 3)
    check("deletes (project chats removed by the worker)", codes == [204, 204, 204] and bool(gone), str(codes))


if __name__ == "__main__":
    sys.exit(main())
