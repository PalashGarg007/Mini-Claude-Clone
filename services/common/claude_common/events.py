"""Domain events on SQS (Week 5 queue + DLQ pattern), two queues:

  titles queue  chat.created        {sub, chat_id}            -> title (needs a model slot)
  events queue  message.completed   {sub, chat_id, message_ids} -> index into OpenSearch
                chat.deleted        {sub, chat_id}            -> delete messages + docs
                project.deleted     {sub, project_id}         -> delete its chats, then as chat.deleted

Why two: title jobs need llama-server and must wait for spare capacity; the worker
only receives from the titles queue when a slot is free, so busy periods never burn
receive counts and push good jobs to the DLQ. Index/delete jobs need no slot and
are never stuck behind a busy model.

Publishing never fails a user request: if SQS is down the event is logged and
dropped (titles and search are best-effort; the chat itself is already saved).
"""
import asyncio
import json
import time
from typing import Optional

import boto3

from . import reqid


def log(**fields):
    fields.setdefault("ts", round(time.time(), 3))
    rid = reqid.current()
    if rid:
        fields.setdefault("request_id", rid)
    print(json.dumps(fields, default=str), flush=True)


def make_sqs(region: str, endpoint: str = ""):
    kwargs = {"region_name": region}
    if endpoint:
        kwargs["endpoint_url"] = endpoint
    return boto3.client("sqs", **kwargs)


# model work: needs a llama slot, so the worker only receives it when there is capacity
TITLE_EVENTS = ("chat.created", "job.submitted", "chat.summarize")


class EventPublisher:
    def __init__(self, sqs, queue_url: str, title_queue_url: str = ""):
        self.sqs = sqs
        self.queue_url = queue_url
        self.title_queue_url = title_queue_url or queue_url

    def url_for(self, event_type: str) -> str:
        return self.title_queue_url if event_type in TITLE_EVENTS else self.queue_url

    def _publish(self, event_type: str, payload: dict) -> Optional[str]:
        body = json.dumps({"type": event_type, "ts": time.time(), **payload})
        return self.sqs.send_message(QueueUrl=self.url_for(event_type), MessageBody=body)["MessageId"]

    async def publish(self, event_type: str, **payload) -> None:
        if not self.url_for(event_type):
            return
        if reqid.current() and "request_id" not in payload:
            payload["request_id"] = reqid.current()      # the worker logs it: one id end to end
        try:
            await asyncio.to_thread(self._publish, event_type, payload)
        except Exception as exc:  # noqa: BLE001 - best effort, never fail the request
            log(component="events", event="publish_failed", type=event_type, error=repr(exc)[:200])


def resolve_queue_url(sqs, queue_url: str, queue_name: str) -> str:
    return queue_url or sqs.get_queue_url(QueueName=queue_name)["QueueUrl"]
