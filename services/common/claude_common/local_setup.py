"""One-shot local setup (docker compose service `setup`): create the DynamoDB table
in DynamoDB Local and the SQS queue + DLQ in the moto server. Idempotent.
On AWS, CDK creates the same resources (same names, same redrive policy)."""
import json
import sys
import time

import boto3
from botocore.exceptions import ClientError, EndpointConnectionError

from .config import Settings
from .store import create_table, ensure_indexes

EVENTS_MAX_RECEIVE = 3   # index/delete: 3 real failures -> DLQ (Week 5 default)
TITLES_MAX_RECEIVE = 5   # titles may be retried when the gateway is momentarily busy
MAX_RECEIVE = TITLES_MAX_RECEIVE


def create_queue_with_dlq(sqs, name: str, max_receive: int, visibility: int = 60, wait=lambda f: f()) -> str:
    dlq_url = wait(lambda: sqs.create_queue(QueueName=name + "-dlq",
                                            Attributes={"MessageRetentionPeriod": "1209600"})["QueueUrl"])
    dlq_arn = sqs.get_queue_attributes(QueueUrl=dlq_url, AttributeNames=["QueueArn"])["Attributes"]["QueueArn"]
    return sqs.create_queue(QueueName=name, Attributes={
        "VisibilityTimeout": str(visibility),
        "RedrivePolicy": json.dumps({"deadLetterTargetArn": dlq_arn, "maxReceiveCount": str(max_receive)}),
    })["QueueUrl"]


def wait_for(fn, what, tries=60):
    for _ in range(tries):
        try:
            return fn()
        except (EndpointConnectionError, ConnectionError, ClientError) as exc:
            if isinstance(exc, ClientError) and exc.response["Error"]["Code"] not in ("ServiceUnavailable", "InternalFailure"):
                raise
            time.sleep(1)
    raise SystemExit("{} not reachable".format(what))


def main() -> int:
    s = Settings()
    ddb = boto3.client("dynamodb", region_name=s.aws_region, endpoint_url=s.dynamodb_endpoint or None)
    tables = wait_for(lambda: ddb.list_tables()["TableNames"], "DynamoDB")
    if s.table_name not in tables:
        create_table(ddb, s.table_name)
        try:
            ddb.update_time_to_live(TableName=s.table_name, TimeToLiveSpecification={"Enabled": True, "AttributeName": "ttl"})
        except ClientError:
            pass  # DynamoDB Local may not support TTL; harmless locally
        print(json.dumps({"component": "setup", "event": "table_created", "table": s.table_name}), flush=True)
    else:
        added = ensure_indexes(ddb, s.table_name)
        if added:
            print(json.dumps({"component": "setup", "event": "indexes_added", "indexes": added}), flush=True)

    sqs = boto3.client("sqs", region_name=s.aws_region, endpoint_url=s.sqs_endpoint or None)
    for name, max_receive in ((s.queue_name, EVENTS_MAX_RECEIVE), (s.title_queue_name, TITLES_MAX_RECEIVE)):
        create_queue_with_dlq(sqs, name, max_receive, wait=lambda f: wait_for(f, "SQS"))
    print(json.dumps({"component": "setup", "event": "ready", "queues": [s.queue_name, s.title_queue_name]}), flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
