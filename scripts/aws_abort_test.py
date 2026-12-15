"""Client aborts and resume through the real proxies (carried over from the design review).

  1. /v1/chat streaming through the ALB: close the connection after the first token; the
     llama slot must be free within a few seconds (course Break C: abandoned work is cancelled).
  2. Chat UI through CloudFront -> ALB: close after the first token; the answer keeps going for
     the resume window (STREAM_RESUME_GRACE_S, 10 s), then the slot is freed.
  3. Chat UI resume through CloudFront: drop, reconnect with ?after=N, the answer completes and
     equals what was saved.

    .venv/bin/python scripts/aws_abort_test.py          (reads results/aws-outputs.json; your AWS credentials
                                                         create and delete a throwaway Cognito user)
"""
import json
import os
import secrets
import sys
import time

import httpx

sys.path.insert(0, os.path.dirname(__file__))
from aws_smoke import Aws, STACK  # noqa: E402

LONG = "Write a detailed 1,500-word essay about the history of the printing press."


def slots_busy(h, alb):
    return sum(1 for s in h.get(alb + "/debug/slots").json() if s.get("is_processing"))


def wait_free(h, alb, timeout=60):
    t0 = time.time()
    while time.time() - t0 < timeout:
        if slots_busy(h, alb) == 0:
            return round(time.time() - t0, 1)
        time.sleep(0.5)
    return None


def main() -> int:
    aws = Aws(STACK)
    web, alb = aws.out["WebUrl"], "http://" + aws.out["PublicAlbDns"]
    h = httpx.Client(timeout=httpx.Timeout(30, read=300))
    out = {}
    assert wait_free(h, alb, 120) is not None, "slots still busy from an earlier test"

    # 1. /v1/chat through the ALB
    with h.stream("POST", alb + "/v1/chat", json={"messages": [{"role": "user", "content": LONG}],
                                                  "max_tokens": 1000, "stream": True}) as r:
        for line in r.iter_lines():
            if line.startswith("data: ") and json.loads(line[6:]).get("type") == "delta":
                break
    out["v1_abort_slot_free_s"] = wait_free(h, alb)

    # 2 + 3. chat UI through CloudFront, with a throwaway Cognito user
    user, token = aws.create_user()
    try:
        auth = {"Authorization": "Bearer " + token}
        chat = h.post(web + "/api/chats", json={}, headers=auth).json()
        with h.stream("POST", "{}/api/chats/{}/messages".format(web, chat["chat_id"]), headers=auth,
                      json={"content": LONG, "max_tokens": 1000, "client_msg_id": "abort-" + secrets.token_hex(6)}) as r:
            for line in r.iter_lines():
                if line.startswith("data: ") and json.loads(line[6:]).get("type") == "delta":
                    break
        t_close = time.time()
        time.sleep(3)
        out["ui_still_generating_after_3s"] = slots_busy(h, alb) > 0
        freed = wait_free(h, alb, 60)
        out["ui_abort_slot_free_s"] = round(time.time() - t_close, 1) if freed is not None else None

        chat2 = h.post(web + "/api/chats", json={}, headers=auth).json()
        first = []
        with h.stream("POST", "{}/api/chats/{}/messages".format(web, chat2["chat_id"]), headers=auth,
                      json={"content": "List the numbers from 1 to 80 separated by spaces.", "max_tokens": 400,
                            "client_msg_id": "resume-" + secrets.token_hex(6)}) as r:
            for line in r.iter_lines():
                if line.startswith("data: "):
                    ev = json.loads(line[6:])
                    if ev.get("type") == "delta":
                        first.append(ev["text"])
                        if len(first) == 10:
                            break
        time.sleep(2)
        with h.stream("GET", "{}/api/chats/{}/stream".format(web, chat2["chat_id"]), params={"after": len(first)},
                      headers=auth) as r:
            status = r.status_code
            evs = [json.loads(l[6:]) for l in r.iter_lines() if l.startswith("data: ")]
        rest = "".join(e["text"] for e in evs if e.get("type") == "delta")
        saved = h.get("{}/api/chats/{}".format(web, chat2["chat_id"]), headers=auth).json()["messages"][-1]
        out["ui_resume"] = {"http": status, "done": evs[-1].get("status") if evs else None,
                            "joined_equals_saved": "".join(first) + rest == saved["content"]}
        for c in (chat, chat2):
            h.delete("{}/api/chats/{}".format(web, c["chat_id"]), headers=auth)
    finally:
        aws.delete_user(user)
    print(json.dumps(out, indent=2))
    os.makedirs("results/aws", exist_ok=True)
    with open("results/aws/abort-test.json", "w") as fh:
        json.dump(out, fh, indent=2)
    ok = (out["v1_abort_slot_free_s"] is not None and out["v1_abort_slot_free_s"] < 5
          and out["ui_still_generating_after_3s"] and out["ui_abort_slot_free_s"] is not None
          and out["ui_abort_slot_free_s"] < 20 and out["ui_resume"]["joined_equals_saved"])
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
