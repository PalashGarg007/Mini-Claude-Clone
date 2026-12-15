"""DynamoDB single-table store (Week 6 DynamoDB, Week 5 idempotent conditional writes).

  Item          PK                SK                      notes
  chat meta     USER#{sub}        CHAT#{chat_id}          title, title_source, created, updated
                                                          GSI1PK=USER#{sub}, GSI1SK=UPD#{iso}#{chat_id}
  message       CHAT#{chat_id}    MSG#{ulid}              role, content, tokens, status
  idempotency   CHAT#{chat_id}    IDEMP#{client_msg_id}   state in_flight|done, inflight_until, ttl
  rate bucket   USER#{sub}        LIMIT#{kind}            tokens, last, ver (optimistic concurrency)
  lease         USER#{sub}        LEASE#{n}               holder, expires_at
  project       USER#{sub}        PROJECT#{project_id}    name, instructions, instructions_tokens,
                                                          knowledge_files/bytes (quota), knowledge_version
  project file  PROJECT#{id}      FILE#{file_id}          name, bytes, chunks, tokens, status processing|ready
  file chunk    PROJECT#{id}      CHUNK#{file_id}#{nnnnn} text, tokens
  chat in a     (chat meta)       + project_id            GSI2PK=PROJECT#{project_id}, GSI2SK=UPD#{iso}#{chat_id}
  project

Access patterns: sidebar = 1 Query on GSI1 (newest first); open a chat = 1 Query on
its own partition; ownership = GetItem on USER#/CHAT#. ULID sort keys sort by time.
Projects list = 1 Query on USER#{sub} begins_with PROJECT#. A project's knowledge
(files + chunks) = 1 Query on its own partition PROJECT#{id}. A project's chats = 1 Query
on GSI2, a sparse index: only chats that belong to a project carry GSI2PK, so chats
outside projects cost nothing there.

boto3 is synchronous. Every public coroutine runs the call in a worker thread
(asyncio.to_thread) so one slow DynamoDB call never stalls the token streams of
every other user on the single-worker gateway (the Week 4 event-loop lesson).
"""
import asyncio
import time
from decimal import Decimal
from typing import List, Optional, Tuple

import boto3
from boto3.dynamodb.conditions import Attr, Key
from botocore.exceptions import ClientError

from .ids import now_iso, ulid
from .ratelimit import refill

IDEMPOTENCY_TTL_S = 24 * 3600
INFLIGHT_S = 120


def _conditional_failed(exc: ClientError) -> bool:
    return exc.response.get("Error", {}).get("Code") in ("ConditionalCheckFailedException", "TransactionCanceledException")


def _ddb(value):
    """Python -> DynamoDB: floats become Decimal (boto3 refuses floats), recursively."""
    if isinstance(value, float):
        return Decimal(str(round(value, 3)))
    if isinstance(value, dict):
        return {k: _ddb(v) for k, v in value.items() if v is not None}
    if isinstance(value, list):
        return [_ddb(v) for v in value]
    return value


def _plain(item):
    """DynamoDB -> Python: Decimal becomes int or float, recursively."""
    if isinstance(item, Decimal):
        return int(item) if item == int(item) else float(item)
    if isinstance(item, dict):
        return {k: _plain(v) for k, v in item.items()}
    if isinstance(item, list):
        return [_plain(v) for v in item]
    return item


def make_table(table_name: str, region: str, endpoint: str = ""):
    kwargs = {"region_name": region}
    if endpoint:
        kwargs["endpoint_url"] = endpoint
    return boto3.resource("dynamodb", **kwargs).Table(table_name)


def create_table(client, table_name: str) -> None:
    """Used by local setup and tests; CDK owns the real table."""
    client.create_table(
        TableName=table_name,
        BillingMode="PAY_PER_REQUEST",
        AttributeDefinitions=[{"AttributeName": n, "AttributeType": "S"}
                              for n in ("PK", "SK", "GSI1PK", "GSI1SK", "GSI2PK", "GSI2SK")],
        KeySchema=[{"AttributeName": "PK", "KeyType": "HASH"}, {"AttributeName": "SK", "KeyType": "RANGE"}],
        GlobalSecondaryIndexes=[_gsi("GSI1"), _gsi("GSI2")],
    )


def _gsi(name: str) -> dict:
    return {"IndexName": name,
            "KeySchema": [{"AttributeName": name + "PK", "KeyType": "HASH"}, {"AttributeName": name + "SK", "KeyType": "RANGE"}],
            "Projection": {"ProjectionType": "ALL"}}


def ensure_indexes(client, table_name: str) -> List[str]:
    """Add an index a newer version needs to a table created by an older one
    (DynamoDB Local keeps the table while only the gateway is rebuilt). Returns what was added."""
    have = {g["IndexName"] for g in client.describe_table(TableName=table_name)["Table"].get("GlobalSecondaryIndexes", [])}
    added = []
    for name in ("GSI1", "GSI2"):
        if name not in have:
            client.update_table(
                TableName=table_name,
                AttributeDefinitions=[{"AttributeName": name + k, "AttributeType": "S"} for k in ("PK", "SK")],
                GlobalSecondaryIndexUpdates=[{"Create": _gsi(name)}])
            added.append(name)
    return added


class Store:
    def __init__(self, table):
        self.t = table

    # ================================================================== chats
    def _create_chat(self, sub: str, title: str = "New chat", project_id: Optional[str] = None) -> dict:
        chat_id = ulid()
        ts = now_iso()
        item = {"PK": "USER#" + sub, "SK": "CHAT#" + chat_id, "chat_id": chat_id, "title": title,
                "title_source": "auto", "created": ts, "updated": ts,
                "GSI1PK": "USER#" + sub, "GSI1SK": "UPD#{}#{}".format(ts, chat_id)}
        if project_id:
            item.update(project_id=project_id, GSI2PK="PROJECT#" + project_id, GSI2SK=item["GSI1SK"])
        self.t.put_item(Item=item, ConditionExpression="attribute_not_exists(PK)")
        return _chat_view(item)

    def _list_project_chats(self, project_id: str, limit: int = 100) -> List[dict]:
        resp = self.t.query(IndexName="GSI2", KeyConditionExpression=Key("GSI2PK").eq("PROJECT#" + project_id),
                            ScanIndexForward=False, Limit=limit)
        return [_chat_view(i) for i in resp.get("Items", [])]

    def _all_project_chat_ids(self, project_id: str) -> List[str]:
        ids, kwargs = [], {"IndexName": "GSI2", "KeyConditionExpression": Key("GSI2PK").eq("PROJECT#" + project_id),
                           "ProjectionExpression": "chat_id"}
        while True:
            resp = self.t.query(**kwargs)
            ids += [i["chat_id"] for i in resp.get("Items", [])]
            if "LastEvaluatedKey" not in resp:
                return ids
            kwargs["ExclusiveStartKey"] = resp["LastEvaluatedKey"]

    def _move_chat(self, sub: str, chat_id: str, project_id: Optional[str]) -> bool:
        """Put a chat into a project (or take it out with None)."""
        try:
            if project_id:
                self.t.update_item(
                    Key={"PK": "USER#" + sub, "SK": "CHAT#" + chat_id},
                    UpdateExpression="SET project_id = :p, GSI2PK = :pk, GSI2SK = GSI1SK",
                    ConditionExpression="attribute_exists(PK)",
                    ExpressionAttributeValues={":p": project_id, ":pk": "PROJECT#" + project_id})
            else:
                self.t.update_item(
                    Key={"PK": "USER#" + sub, "SK": "CHAT#" + chat_id},
                    UpdateExpression="REMOVE project_id, GSI2PK, GSI2SK",
                    ConditionExpression="attribute_exists(PK)")
            return True
        except ClientError as exc:
            if _conditional_failed(exc):
                return False
            raise

    def _list_chats(self, sub: str, limit: int = 50, cursor: Optional[dict] = None) -> Tuple[List[dict], Optional[dict]]:
        kwargs = {"IndexName": "GSI1", "KeyConditionExpression": Key("GSI1PK").eq("USER#" + sub),
                  "ScanIndexForward": False, "Limit": limit}
        if cursor:
            kwargs["ExclusiveStartKey"] = cursor
        resp = self.t.query(**kwargs)
        return [_chat_view(i) for i in resp.get("Items", [])], resp.get("LastEvaluatedKey")

    def _get_chat(self, sub: str, chat_id: str) -> Optional[dict]:
        item = self.t.get_item(Key={"PK": "USER#" + sub, "SK": "CHAT#" + chat_id}).get("Item")
        return _chat_view(item) if item else None

    def _rename_chat(self, sub: str, chat_id: str, title: str) -> bool:
        try:
            self.t.update_item(
                Key={"PK": "USER#" + sub, "SK": "CHAT#" + chat_id},
                UpdateExpression="SET title = :t, title_source = :u",
                ConditionExpression="attribute_exists(PK)",
                ExpressionAttributeValues={":t": title[:120], ":u": "user"})
            return True
        except ClientError as exc:
            if _conditional_failed(exc):
                return False
            raise

    def _set_auto_title(self, sub: str, chat_id: str, title: str) -> bool:
        """Worker path. Never overwrites a user rename, never resurrects a deleted chat."""
        try:
            self.t.update_item(
                Key={"PK": "USER#" + sub, "SK": "CHAT#" + chat_id},
                UpdateExpression="SET title = :t",
                ConditionExpression="attribute_exists(PK) AND title_source = :auto",
                ExpressionAttributeValues={":t": title[:120], ":auto": "auto"})
            return True
        except ClientError as exc:
            if _conditional_failed(exc):
                return False
            raise

    def _touch_chat(self, sub: str, chat_id: str, last_prompt_tokens: int = 0) -> None:
        ts = now_iso()
        try:
            self.t.update_item(
                Key={"PK": "USER#" + sub, "SK": "CHAT#" + chat_id},
                # GSI2SK only matters when GSI2PK is set (a chat in a project): sparse index
                UpdateExpression="SET updated = :u, GSI1SK = :g, GSI2SK = :g, last_prompt_tokens = :p",
                ConditionExpression="attribute_exists(PK)",
                ExpressionAttributeValues={":u": ts, ":g": "UPD#{}#{}".format(ts, chat_id), ":p": last_prompt_tokens})
        except ClientError as exc:
            if not _conditional_failed(exc):   # deleted meanwhile: nothing to touch
                raise

    def _delete_chat(self, sub: str, chat_id: str) -> bool:
        """Removes the meta item only; the worker deletes messages asynchronously."""
        try:
            self.t.delete_item(Key={"PK": "USER#" + sub, "SK": "CHAT#" + chat_id},
                               ConditionExpression="attribute_exists(PK)")
            return True
        except ClientError as exc:
            if _conditional_failed(exc):
                return False
            raise

    def _scan_chats(self) -> List[Tuple[str, dict]]:
        """Every chat of every user, as (sub, chat). A full-table Scan: only for one-off
        admin jobs such as reindex.py, never on a request path."""
        out, kwargs = [], {"FilterExpression": Attr("PK").begins_with("USER#") & Attr("SK").begins_with("CHAT#")}
        while True:
            resp = self.t.scan(**kwargs)
            out += [(i["PK"][len("USER#"):], _chat_view(i)) for i in resp.get("Items", [])]
            if "LastEvaluatedKey" not in resp:
                return out
            kwargs["ExclusiveStartKey"] = resp["LastEvaluatedKey"]

    def _chat_exists(self, sub: str, chat_id: str) -> bool:
        return self._get_chat(sub, chat_id) is not None

    # ================================================================== projects
    def _create_project(self, sub: str, name: str, instructions: str = "", instructions_tokens: int = 0) -> dict:
        project_id = ulid()
        ts = now_iso()
        item = {"PK": "USER#" + sub, "SK": "PROJECT#" + project_id, "project_id": project_id, "name": name,
                "instructions": instructions, "instructions_tokens": int(instructions_tokens),
                "created": ts, "updated": ts}
        self.t.put_item(Item=item, ConditionExpression="attribute_not_exists(PK)")
        return _project_view(item)

    def _list_projects(self, sub: str) -> List[dict]:
        items, kwargs = [], {"KeyConditionExpression": Key("PK").eq("USER#" + sub) & Key("SK").begins_with("PROJECT#")}
        while True:
            resp = self.t.query(**kwargs)
            items += resp.get("Items", [])
            if "LastEvaluatedKey" not in resp:
                break
            kwargs["ExclusiveStartKey"] = resp["LastEvaluatedKey"]
        return sorted((_project_view(i) for i in items), key=lambda p: p["updated"] or "", reverse=True)

    def _get_project(self, sub: str, project_id: str) -> Optional[dict]:
        item = self.t.get_item(Key={"PK": "USER#" + sub, "SK": "PROJECT#" + project_id}).get("Item")
        return _project_view(item) if item else None

    def _update_project(self, sub: str, project_id: str, name: Optional[str] = None,
                        instructions: Optional[str] = None, instructions_tokens: Optional[int] = None) -> Optional[dict]:
        sets, values = ["updated = :u"], {":u": now_iso()}
        if name is not None:
            sets.append("#n = :n")
            values[":n"] = name
        if instructions is not None:
            sets += ["instructions = :i", "instructions_tokens = :it"]
            values.update({":i": instructions, ":it": int(instructions_tokens or 0)})
        kwargs = {"ExpressionAttributeNames": {"#n": "name"}} if name is not None else {}
        try:
            item = self.t.update_item(
                Key={"PK": "USER#" + sub, "SK": "PROJECT#" + project_id},
                UpdateExpression="SET " + ", ".join(sets), ConditionExpression="attribute_exists(PK)",
                ExpressionAttributeValues=values, ReturnValues="ALL_NEW", **kwargs)["Attributes"]
            return _project_view(item)
        except ClientError as exc:
            if _conditional_failed(exc):
                return None
            raise

    # ================================================================== project knowledge
    def _reserve_knowledge(self, sub: str, project_id: str, nbytes: int, max_bytes: int, max_files: int) -> str:
        """Take quota for one file atomically on the project item. Returns "ok", "files"
        (too many files), "bytes" (no room) or "missing" (no such project)."""
        try:
            self.t.update_item(
                Key={"PK": "USER#" + sub, "SK": "PROJECT#" + project_id},
                UpdateExpression="SET knowledge_bytes = if_not_exists(knowledge_bytes, :z) + :b, "
                                 "knowledge_files = if_not_exists(knowledge_files, :z) + :one",
                ConditionExpression="attribute_exists(PK) "
                                    "AND (attribute_not_exists(knowledge_bytes) OR knowledge_bytes <= :room) "
                                    "AND (attribute_not_exists(knowledge_files) OR knowledge_files < :maxf)",
                ExpressionAttributeValues={":z": 0, ":b": nbytes, ":one": 1, ":room": max_bytes - nbytes,
                                           ":maxf": max_files})
            return "ok"
        except ClientError as exc:
            if not _conditional_failed(exc):
                raise
        item = self.t.get_item(Key={"PK": "USER#" + sub, "SK": "PROJECT#" + project_id}).get("Item")
        if not item:
            return "missing"
        return "files" if int(item.get("knowledge_files", 0)) >= max_files else "bytes"

    def _release_knowledge(self, sub: str, project_id: str, nbytes: int) -> None:
        """Give the quota back and publish a new knowledge_version (cached indexes go stale)."""
        try:
            self.t.update_item(
                Key={"PK": "USER#" + sub, "SK": "PROJECT#" + project_id},
                UpdateExpression="SET knowledge_bytes = knowledge_bytes - :b, knowledge_files = knowledge_files - :one, "
                                 "knowledge_version = :v",
                ConditionExpression="attribute_exists(PK) AND knowledge_files > :z",
                ExpressionAttributeValues={":b": nbytes, ":one": 1, ":z": 0, ":v": ulid()})
        except ClientError as exc:
            if not _conditional_failed(exc):
                raise

    def _bump_knowledge(self, sub: str, project_id: str) -> None:
        try:
            self.t.update_item(Key={"PK": "USER#" + sub, "SK": "PROJECT#" + project_id},
                               UpdateExpression="SET knowledge_version = :v", ConditionExpression="attribute_exists(PK)",
                               ExpressionAttributeValues={":v": ulid()})
        except ClientError as exc:
            if not _conditional_failed(exc):
                raise

    def _put_file(self, project_id: str, file_id: str, name: str, nbytes: int, status: str,
                  chunks: int = 0, tokens: int = 0) -> dict:
        item = {"PK": "PROJECT#" + project_id, "SK": "FILE#" + file_id, "file_id": file_id, "name": name,
                "bytes": nbytes, "chunks": chunks, "tokens": tokens, "status": status, "created": now_iso()}
        self.t.put_item(Item=item)
        return _file_view(item)

    def _put_chunks(self, project_id: str, file_id: str, chunks: List[Tuple[str, int]]) -> None:
        with self.t.batch_writer() as batch:
            for i, (text, tokens) in enumerate(chunks):
                batch.put_item(Item={"PK": "PROJECT#" + project_id, "SK": "CHUNK#{}#{:05d}".format(file_id, i),
                                     "file_id": file_id, "index": i, "text": text, "tokens": int(tokens)})

    def _list_files(self, project_id: str) -> List[dict]:
        resp = self.t.query(KeyConditionExpression=Key("PK").eq("PROJECT#" + project_id) & Key("SK").begins_with("FILE#"))
        return [_file_view(i) for i in resp.get("Items", [])]

    def _get_file(self, project_id: str, file_id: str) -> Optional[dict]:
        item = self.t.get_item(Key={"PK": "PROJECT#" + project_id, "SK": "FILE#" + file_id}).get("Item")
        return _file_view(item) if item else None

    def _load_knowledge(self, project_id: str) -> Tuple[dict, List[dict]]:
        """Every file and chunk of a project: one (paged) Query on its partition."""
        files, chunks, kwargs = {}, [], {"KeyConditionExpression": Key("PK").eq("PROJECT#" + project_id)}
        while True:
            resp = self.t.query(**kwargs)
            for item in resp.get("Items", []):
                if item["SK"].startswith("FILE#"):
                    f = _file_view(item)
                    files[f["file_id"]] = f
                elif item["SK"].startswith("CHUNK#"):
                    chunks.append(_plain({k: item[k] for k in ("file_id", "index", "text", "tokens")}))
            if "LastEvaluatedKey" not in resp:
                return files, chunks
            kwargs["ExclusiveStartKey"] = resp["LastEvaluatedKey"]

    def _delete_file_meta(self, project_id: str, file_id: str) -> Optional[dict]:
        try:
            item = self.t.delete_item(Key={"PK": "PROJECT#" + project_id, "SK": "FILE#" + file_id},
                                      ConditionExpression="attribute_exists(PK)", ReturnValues="ALL_OLD").get("Attributes")
            return _file_view(item) if item else None
        except ClientError as exc:
            if _conditional_failed(exc):
                return None
            raise

    def _delete_file_chunks(self, project_id: str, file_id: str) -> int:
        return self._delete_prefix("PROJECT#" + project_id, "CHUNK#{}#".format(file_id))

    def _delete_partition(self, pk: str) -> int:
        return self._delete_prefix(pk, "")

    def _delete_prefix(self, pk: str, prefix: str) -> int:
        cond = Key("PK").eq(pk) & Key("SK").begins_with(prefix) if prefix else Key("PK").eq(pk)
        n, kwargs = 0, {"KeyConditionExpression": cond, "ProjectionExpression": "PK, SK"}
        with self.t.batch_writer() as batch:
            while True:
                resp = self.t.query(**kwargs)
                for item in resp.get("Items", []):
                    batch.delete_item(Key={"PK": item["PK"], "SK": item["SK"]})
                    n += 1
                if "LastEvaluatedKey" not in resp:
                    return n
                kwargs["ExclusiveStartKey"] = resp["LastEvaluatedKey"]

    def _delete_project(self, sub: str, project_id: str) -> bool:
        """Removes the project item only; the worker deletes its chats asynchronously."""
        try:
            self.t.delete_item(Key={"PK": "USER#" + sub, "SK": "PROJECT#" + project_id},
                               ConditionExpression="attribute_exists(PK)")
            return True
        except ClientError as exc:
            if _conditional_failed(exc):
                return False
            raise

    # ================================================================== messages
    def _list_messages(self, chat_id: str) -> List[dict]:
        items, kwargs = [], {"KeyConditionExpression": Key("PK").eq("CHAT#" + chat_id) & Key("SK").begins_with("MSG#")}
        while True:
            resp = self.t.query(**kwargs)
            items += resp.get("Items", [])
            if "LastEvaluatedKey" not in resp:
                break
            kwargs["ExclusiveStartKey"] = resp["LastEvaluatedKey"]
        return [_msg_view(i) for i in items]

    def _put_message(self, chat_id: str, role: str, content: str, tokens: int, status: str = "complete",
                     message_id: Optional[str] = None, extra: Optional[dict] = None) -> dict:
        message_id = message_id or ulid()
        item = {"PK": "CHAT#" + chat_id, "SK": "MSG#" + message_id, "message_id": message_id, "role": role,
                "content": content, "tokens": int(tokens), "status": status, "created": now_iso()}
        if extra:
            item.update(_ddb(extra))
        self.t.put_item(Item=item)     # same id = same item: retries overwrite, never duplicate
        return _msg_view(item)

    def _delete_message(self, chat_id: str, message_id: str) -> None:
        self.t.delete_item(Key={"PK": "CHAT#" + chat_id, "SK": "MSG#" + message_id})

    def _delete_chat_items(self, chat_id: str) -> int:
        """Delete every item in the chat partition (messages + idempotency records)."""
        n, kwargs = 0, {"KeyConditionExpression": Key("PK").eq("CHAT#" + chat_id), "ProjectionExpression": "PK, SK"}
        with self.t.batch_writer() as batch:
            while True:
                resp = self.t.query(**kwargs)
                for item in resp.get("Items", []):
                    batch.delete_item(Key={"PK": item["PK"], "SK": item["SK"]})
                    n += 1
                if "LastEvaluatedKey" not in resp:
                    break
                kwargs["ExclusiveStartKey"] = resp["LastEvaluatedKey"]
        return n

    # ================================================================== idempotency
    def _begin_idempotent(self, chat_id: str, client_msg_id: str) -> Tuple[str, Optional[dict]]:
        """Returns ("new", None), ("done", record) or ("in_flight", record).

        A record stuck in_flight (the gateway died mid-answer) expires after INFLIGHT_S,
        so a retry can take over instead of getting 409 for 24 hours."""
        now = int(time.time())
        key = {"PK": "CHAT#" + chat_id, "SK": "IDEMP#" + client_msg_id}
        try:
            self.t.put_item(
                Item={**key, "state": "in_flight", "inflight_until": now + INFLIGHT_S, "ttl": now + IDEMPOTENCY_TTL_S},
                ConditionExpression="attribute_not_exists(PK) OR (#s = :f AND inflight_until < :now)",
                ExpressionAttributeNames={"#s": "state"},
                ExpressionAttributeValues={":f": "in_flight", ":now": now})
            return "new", None
        except ClientError as exc:
            if not _conditional_failed(exc):
                raise
        record = _plain(self.t.get_item(Key=key).get("Item") or {})
        return ("done" if record.get("state") == "done" else "in_flight"), record

    def _finish_idempotent(self, chat_id: str, client_msg_id: str, result: dict) -> None:
        self.t.update_item(
            Key={"PK": "CHAT#" + chat_id, "SK": "IDEMP#" + client_msg_id},
            UpdateExpression="SET #s = :d, #r = :r REMOVE inflight_until",
            ExpressionAttributeNames={"#s": "state", "#r": "result"},
            ExpressionAttributeValues={":d": "done", ":r": _ddb(result)})

    def _abort_idempotent(self, chat_id: str, client_msg_id: str) -> None:
        """Failed before any answer: let the client retry immediately."""
        self.t.delete_item(Key={"PK": "CHAT#" + chat_id, "SK": "IDEMP#" + client_msg_id})

    # ================================================================== rate buckets
    def _take_tokens(self, principal: str, kind: str, cost: float, rate_per_s: float, burst: float,
                     now: Optional[float] = None) -> Tuple[bool, float]:
        """Token bucket (W10 TokenBucket math) persisted with optimistic concurrency.

        Returns (allowed, retry_after_seconds). A negative cost refunds (capped at burst)."""
        key = {"PK": "USER#" + principal, "SK": "LIMIT#" + kind}
        for _ in range(5):
            t = time.time() if now is None else now
            item = self.t.get_item(Key=key, ConsistentRead=True).get("Item")
            tokens = float(item["tokens"]) if item else burst
            last = float(item["last"]) if item else t
            ver = int(item["ver"]) if item else 0
            tokens = refill(tokens, last, t, rate_per_s, burst)
            if cost > 0 and tokens < cost:
                return False, max(1.0, (cost - tokens) / rate_per_s)
            tokens = min(burst, tokens - cost)
            try:
                self.t.put_item(
                    Item={**key, "tokens": Decimal(str(round(tokens, 3))), "last": Decimal(str(round(max(last, t), 3))),
                          "ver": ver + 1, "ttl": int(t) + 3600},
                    ConditionExpression="attribute_not_exists(PK) OR ver = :v",
                    ExpressionAttributeValues={":v": ver})
                return True, 0.0
            except ClientError as exc:
                if not _conditional_failed(exc):
                    raise
        return False, 1.0   # heavy contention on one principal: back off

    def _peek_tokens(self, principal: str, kind: str, rate_per_s: float, burst: float,
                     now: Optional[float] = None) -> float:
        """Tokens left in a bucket right now, refill included. Read-only (the usage meter)."""
        t = time.time() if now is None else now
        item = self.t.get_item(Key={"PK": "USER#" + principal, "SK": "LIMIT#" + kind}, ConsistentRead=True).get("Item")
        if not item:
            return burst
        return max(0.0, refill(float(item["tokens"]), float(item["last"]), t, rate_per_s, burst))

    # ================================================================== leases
    def _acquire_lease(self, principal: str, holder: str, ttl_s: int, max_concurrent: int = 1) -> bool:
        """Per-principal concurrency cap. A lease that expires (task crashed) frees itself,
        so the count can never leak the way a plain INCR/DECR counter does."""
        now = int(time.time())
        for n in range(max_concurrent):
            try:
                self.t.put_item(
                    Item={"PK": "USER#" + principal, "SK": "LEASE#{}".format(n), "holder": holder,
                          "expires_at": now + ttl_s, "ttl": now + ttl_s + 3600},
                    ConditionExpression="attribute_not_exists(PK) OR expires_at < :now OR holder = :h",
                    ExpressionAttributeValues={":now": now, ":h": holder})
                return True
            except ClientError as exc:
                if not _conditional_failed(exc):
                    raise
        return False

    def _renew_lease(self, principal: str, holder: str, ttl_s: int) -> bool:
        now = int(time.time())
        resp = self.t.query(KeyConditionExpression=Key("PK").eq("USER#" + principal) & Key("SK").begins_with("LEASE#"),
                            FilterExpression=Attr("holder").eq(holder))
        ok = False
        for item in resp.get("Items", []):
            try:
                self.t.update_item(Key={"PK": item["PK"], "SK": item["SK"]},
                                   UpdateExpression="SET expires_at = :e",
                                   ConditionExpression="holder = :h",
                                   ExpressionAttributeValues={":e": now + ttl_s, ":h": holder})
                ok = True
            except ClientError as exc:
                if not _conditional_failed(exc):
                    raise
        return ok

    def _release_lease(self, principal: str, holder: str) -> None:
        resp = self.t.query(KeyConditionExpression=Key("PK").eq("USER#" + principal) & Key("SK").begins_with("LEASE#"),
                            FilterExpression=Attr("holder").eq(holder))
        for item in resp.get("Items", []):
            try:
                self.t.delete_item(Key={"PK": item["PK"], "SK": item["SK"]},
                                   ConditionExpression="holder = :h", ExpressionAttributeValues={":h": holder})
            except ClientError as exc:
                if not _conditional_failed(exc):
                    raise

    # ================================================================== async facade
    def __getattr__(self, name: str):
        """store.create_chat(...) -> await asyncio.to_thread(store._create_chat, ...)."""
        sync = object.__getattribute__(self, "_" + name) if not name.startswith("_") else None
        if sync is None:
            raise AttributeError(name)

        async def runner(*args, **kwargs):
            return await asyncio.to_thread(sync, *args, **kwargs)
        return runner


def _chat_view(item: dict) -> dict:
    i = _plain(item)
    return {"chat_id": i["chat_id"], "title": i.get("title", "New chat"), "title_source": i.get("title_source", "auto"),
            "created": i.get("created"), "updated": i.get("updated"), "last_prompt_tokens": i.get("last_prompt_tokens", 0),
            "project_id": i.get("project_id")}


def _project_view(item: dict) -> dict:
    i = _plain(item)
    return {"project_id": i["project_id"], "name": i.get("name", "Untitled project"),
            "instructions": i.get("instructions", ""), "instructions_tokens": i.get("instructions_tokens", 0),
            "knowledge_files": i.get("knowledge_files", 0), "knowledge_bytes": i.get("knowledge_bytes", 0),
            "knowledge_version": i.get("knowledge_version", ""),
            "created": i.get("created"), "updated": i.get("updated")}


def _file_view(item: dict) -> dict:
    i = _plain(item)
    return {"file_id": i["file_id"], "name": i.get("name", ""), "bytes": i.get("bytes", 0), "chunks": i.get("chunks", 0),
            "tokens": i.get("tokens", 0), "status": i.get("status", "ready"), "created": i.get("created")}


def _msg_view(item: dict) -> dict:
    i = _plain(item)
    out = {"message_id": i["message_id"], "role": i["role"], "content": i.get("content", ""),
           "tokens": i.get("tokens", 0), "status": i.get("status", "complete"), "created": i.get("created")}
    for k in ("ttft_ms", "total_ms", "tokens_per_second", "finish_reason", "sources"):
        if k in i:
            out[k] = i[k]
    return out
