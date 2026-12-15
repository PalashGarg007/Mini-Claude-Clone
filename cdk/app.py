#!/usr/bin/env python3
"""CDK entry point: Mini Claude Clone (Phase 3).

    cd cdk && cdk deploy -c model_bucket=<bucket>            (or `make aws-deploy`)

The stack name differs from the course's LlmServingStack, so both can live in one account;
the output names and -c keys are the course's (scripts/break_scenarios.py keeps working).
"""
import os

import aws_cdk as cdk

from stack import ClaudeCloneStack

app = cdk.App()
ClaudeCloneStack(
    app,
    "Week12ClaudeCloneStack",
    env=cdk.Environment(account=os.environ.get("CDK_DEFAULT_ACCOUNT"),
                        region=os.environ.get("CDK_DEFAULT_REGION", "us-east-1")),
    description="INFO 7375 final project: Mini Claude Clone (Qwen3.5-2B on llama.cpp, Fargate)",
)
app.synth()
