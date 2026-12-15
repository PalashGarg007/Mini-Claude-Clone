#!/usr/bin/env python3
"""CDK app for the model bucket only: `make aws-bucket` (a separate app, so the main app keeps
one stack and the course's `cdk deploy -c ...` in scripts/break_scenarios.py stays unchanged)."""
import os

import aws_cdk as cdk

from models_stack import ModelBucketStack

app = cdk.App()
ModelBucketStack(app, "Week12ClaudeCloneModels",
                 env=cdk.Environment(account=os.environ.get("CDK_DEFAULT_ACCOUNT"),
                                     region=os.environ.get("CDK_DEFAULT_REGION", "us-east-1")),
                 description="INFO 7375 Mini Claude Clone: model bucket (kept when the main stack is destroyed)")
app.synth()
