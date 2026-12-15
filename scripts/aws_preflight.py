"""AWS account pre-flight: read-only checks before the first `make aws-deploy`.

Run it yourself with your own AWS credentials (it only reads; it creates nothing):

    MODEL_BUCKET=<bucket> make aws-preflight

Checks: who/where you are, CDK bootstrap, the model in S3, the OpenSearch service-linked
role (a VPC domain fails to create without it), the Fargate vCPU quota, Docker able to
build linux/arm64 images, and a budget alarm. Prints the fix for anything missing.
"""
import argparse
import json
import os
import subprocess
import sys

import boto3
from botocore.exceptions import BotoCoreError, ClientError

NEEDED_VCPU = 2 * 4 + 2 * 0.5 + 0.25   # llama and gateway both run twice during a no-downtime deploy, + worker
if os.environ.get("BACKGROUND_MODEL", "").lower() == "true":
    NEEDED_VCPU += 2 * 1                # the small background model, also twice during its deploy
EXPECTED_MODEL_BYTES = 1_200_000_000   # the Q4_K_M GGUF is ~1.28 GB

results = []


def check(name, ok, detail="", fix=""):
    results.append((name, ok, detail, fix))
    mark = {True: "PASS", False: "FAIL", None: "WARN"}[ok]
    print("  [{}] {}{}".format(mark, name, (": " + detail) if detail else ""))
    if ok is not True and fix:
        print("         fix: " + fix)


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--bucket", default=os.environ.get("MODEL_BUCKET", ""))
    p.add_argument("--key", default=os.environ.get("MODEL_KEY", "models/Qwen3.5-2B-Q4_K_M.gguf"))
    p.add_argument("--search", default=os.environ.get("SEARCH", "true"), help="true if the stack will create OpenSearch")
    args = p.parse_args()
    session = boto3.Session()
    region = session.region_name or "us-east-1"
    print("AWS pre-flight (read-only), region " + region)

    try:
        ident = session.client("sts").get_caller_identity()
        check("credentials", True, "account {} as {}".format(ident["Account"], ident["Arn"].split("/")[-1]))
    except (BotoCoreError, ClientError) as exc:
        check("credentials", False, type(exc).__name__, "configure AWS credentials (aws configure / SSO login)")
        return 1

    try:
        session.client("cloudformation", region_name=region).describe_stacks(StackName="CDKToolkit")
        check("cdk bootstrap", True, "CDKToolkit stack present")
    except ClientError:
        check("cdk bootstrap", False, "no CDKToolkit stack in " + region,
              "cd cdk && cdk bootstrap aws://{}/{}".format(ident["Account"], region))

    if not args.bucket:
        check("model in S3", False, "MODEL_BUCKET not set", "set MODEL_BUCKET in .env, then `make seed`")
    else:
        try:
            head = session.client("s3").head_object(Bucket=args.bucket, Key=args.key)
            size = head["ContentLength"]
            check("model in S3", size > EXPECTED_MODEL_BYTES, "s3://{}/{} ({:.2f} GB)".format(args.bucket, args.key, size / 1e9),
                  "re-upload with `make seed` (file looks truncated)")
        except ClientError as exc:
            check("model in S3", False, "s3://{}/{}: {}".format(args.bucket, args.key, exc.response["Error"]["Code"]),
                  "make seed MODEL_BUCKET={}".format(args.bucket))

    if args.bucket:
        try:
            v = session.client("s3").get_bucket_versioning(Bucket=args.bucket).get("Status", "off")
            check("model bucket versioning", True if v == "Enabled" else None, v,
                  "aws s3api put-bucket-versioning --bucket {} --versioning-configuration Status=Enabled "
                  "(an overwritten or deleted model can be restored)".format(args.bucket))
        except ClientError as exc:
            check("model bucket versioning", None, "cannot read: " + exc.response["Error"]["Code"])

    if args.search == "true":
        try:
            session.client("iam").get_role(RoleName="AWSServiceRoleForAmazonOpenSearchService")
            check("OpenSearch service-linked role", True)
        except ClientError as exc:
            if exc.response["Error"]["Code"] == "NoSuchEntity":
                check("OpenSearch service-linked role", False, "missing (a VPC domain cannot be created)",
                      "aws iam create-service-linked-role --aws-service-name opensearchservice.amazonaws.com")
            else:
                check("OpenSearch service-linked role", None, "cannot read IAM: " + exc.response["Error"]["Code"])

    try:
        quota = session.client("service-quotas", region_name=region).get_service_quota(
            ServiceCode="fargate", QuotaCode="L-3032A538")["Quota"]["Value"]
        check("Fargate vCPU quota", quota >= NEEDED_VCPU, "{:g} vCPU (stack needs {:g})".format(quota, NEEDED_VCPU),
              "request an increase of 'Fargate On-Demand vCPU resource count' in Service Quotas")
    except (BotoCoreError, ClientError) as exc:
        check("Fargate vCPU quota", None, "could not read it ({})".format(type(exc).__name__))

    try:
        out = subprocess.run(["docker", "buildx", "inspect", "--bootstrap"], capture_output=True, text=True, timeout=60)
        ok = out.returncode == 0 and "linux/arm64" in out.stdout
        check("docker builds linux/arm64", ok, "" if ok else (out.stderr.strip()[:120] or "arm64 not listed"),
              "start Docker Desktop (CDK builds the images during deploy)")
    except (OSError, subprocess.TimeoutExpired):
        check("docker builds linux/arm64", False, "docker not found or not responding", "start Docker Desktop")

    try:
        budgets = session.client("budgets").describe_budgets(AccountId=ident["Account"]).get("Budgets", [])
        check("budget alarm", True if budgets else None, "{} budget(s)".format(len(budgets)) if budgets else "none",
              "create a monthly cost budget with an email alert (Billing > Budgets): the stack costs ~$7-8/day")
    except (BotoCoreError, ClientError):
        check("budget alarm", None, "could not read budgets (no permission)")

    failed = [r for r in results if r[1] is False]
    print("\n{} passed, {} failed, {} warnings".format(sum(r[1] is True for r in results), len(failed),
                                                       sum(r[1] is None for r in results)))
    os.makedirs("results", exist_ok=True)
    with open("results/aws-preflight.json", "w") as fh:
        json.dump([{"check": n, "ok": ok, "detail": d} for n, ok, d, _ in results], fh, indent=2)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
