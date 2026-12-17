"""Run a command with the deployed stack's /v1/chat credentials in its environment.

  python scripts/aws_auth_env.py -- artillery run ... load-test.yml

The graded stack runs V1_AUTH=oauth (no keyless access), so every AWS measuring or load-test
command needs the Cognito load-test client. This sets LLM_CLIENT_ID, LLM_CLIENT_SECRET,
OAUTH_TOKEN_URL and OAUTH_SCOPE (what scripts/llm_auth.py and load-test/processor.js read)
from the stack's outputs, then runs the command. The secret is never printed, so Make's
command echo and the logs stay clean. Uses your AWS credentials (one Cognito read).
"""
from __future__ import annotations

import os
import subprocess
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from aws_smoke import STACK, Aws  # noqa: E402


def auth_env(aws: Aws) -> dict:
    return {"LLM_CLIENT_ID": aws.out["LoadTestClientId"], "LLM_CLIENT_SECRET": aws.machine_secret(),
            "OAUTH_TOKEN_URL": aws.out["OAuthTokenUrl"], "OAUTH_SCOPE": aws.out["OAuthScope"]}


def main(argv) -> int:
    if "--" in argv:
        argv = argv[argv.index("--") + 1:]
    if not argv:
        print(__doc__)
        return 2
    env = {k: v for k, v in os.environ.items() if k not in ("LLM_API_KEY", "LLM_TOKEN")}
    env.update(auth_env(Aws(STACK)))
    return subprocess.call(argv, env=env)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
