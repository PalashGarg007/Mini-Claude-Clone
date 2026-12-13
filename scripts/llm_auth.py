"""Credentials for /v1/chat, shared by the course scripts (Mini Claude Clone).

Picked from the environment, first match wins:
  LLM_TOKEN                          Authorization: Bearer <token>
  LLM_CLIENT_ID + LLM_CLIENT_SECRET  OAuth2 client-credentials token from OAUTH_TOKEN_URL
                                     (default <base url>/oauth2/token; on AWS the Cognito
                                     domain's /oauth2/token)
  LLM_API_KEY                        x-api-key
  none                               no header (gateway running with V1_AUTH=open)
"""
import base64
import json
import os
import urllib.parse
import urllib.request


def fetch_token(base_url: str) -> str:
    url = os.environ.get("OAUTH_TOKEN_URL") or base_url.rstrip("/") + "/oauth2/token"
    form = {"grant_type": "client_credentials"}
    if os.environ.get("OAUTH_SCOPE"):
        form["scope"] = os.environ["OAUTH_SCOPE"]
    basic = base64.b64encode("{}:{}".format(os.environ["LLM_CLIENT_ID"], os.environ["LLM_CLIENT_SECRET"]).encode())
    req = urllib.request.Request(url, data=urllib.parse.urlencode(form).encode(), method="POST", headers={
        "Authorization": "Basic " + basic.decode(), "Content-Type": "application/x-www-form-urlencoded"})
    with urllib.request.urlopen(req, timeout=15) as resp:
        return json.load(resp)["access_token"]


def auth_headers(base_url: str = "http://localhost:8000") -> dict:
    if os.environ.get("LLM_TOKEN"):
        return {"Authorization": "Bearer " + os.environ["LLM_TOKEN"]}
    if os.environ.get("LLM_CLIENT_ID") and os.environ.get("LLM_CLIENT_SECRET"):
        return {"Authorization": "Bearer " + fetch_token(base_url)}
    if os.environ.get("LLM_API_KEY"):
        return {"x-api-key": os.environ["LLM_API_KEY"]}
    return {}


if __name__ == "__main__":   # print a token: python3 scripts/llm_auth.py [base_url]
    import sys
    print(fetch_token(sys.argv[1] if len(sys.argv) > 1 else "http://localhost:8000"))
