"""The model bucket, as its own small stack (deployed once, before the main stack).

Why not inside Week12ClaudeCloneStack:
  * order: in one deploy the llama task starts while a new bucket is still empty, its model
    fetcher fails, the circuit breaker rolls the deploy back, and the model is never uploaded;
  * lifetime: `make aws-destroy` would delete the bucket, so every rebuild would re-upload 1.3 GB.
So: this stack creates the bucket (kept on destroy), `make seed` uploads the GGUF, then the main
stack reads it by its fixed name mini-claude-models-<account>-<region>.
"""
from aws_cdk import CfnOutput, Duration, RemovalPolicy, Stack, Tags
from aws_cdk import aws_s3 as s3
from constructs import Construct

BUCKET_PREFIX = "mini-claude-models"


def bucket_name(account: str, region: str) -> str:
    return "{}-{}-{}".format(BUCKET_PREFIX, account, region)


class ModelBucketStack(Stack):
    def __init__(self, scope: Construct, construct_id: str, **kwargs) -> None:
        super().__init__(scope, construct_id, **kwargs)
        Tags.of(self).add("class", "info7375")
        Tags.of(self).add("project", "mini-claude-clone")
        bucket = s3.Bucket(
            self, "Models", bucket_name=bucket_name(self.account, self.region),
            block_public_access=s3.BlockPublicAccess.BLOCK_ALL, encryption=s3.BucketEncryption.S3_MANAGED,
            enforce_ssl=True, versioned=True,               # an overwritten or deleted model can be restored
            lifecycle_rules=[s3.LifecycleRule(noncurrent_version_expiration=Duration.days(30),
                                              abort_incomplete_multipart_upload_after=Duration.days(2))],
            removal_policy=RemovalPolicy.RETAIN)          # survives destroying either stack
        CfnOutput(self, "ModelBucketName", value=bucket.bucket_name)
