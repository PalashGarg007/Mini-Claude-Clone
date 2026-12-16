"""Background worker: titles, search indexing, async deletes (Week 5 SQS + DLQ consumer).

Two loops in one process:
  titles loop  ASK FIRST, RECEIVE SECOND: checks the gateway's /internal/capacity and
               only then receives one chat.created job. The title is generated through
               the gateway's /internal/complete at BACKGROUND priority, i.e. through the
               same admission control as users, so it never competes for a slot a user
               is waiting for. If the gateway still says busy (429/503), the message is
               made visible again in 15 s; with capacity checked first this is rare, so
               busy hours do not push good jobs into the DLQ.
  events loop  message.completed -> index into OpenSearch; chat.deleted -> delete the chat
               partition and its documents; project.deleted -> delete each of the
               project's chats the same way, then its files and chunks. No model needed.

Ordering safety (SQS is at-least-once and unordered):
  * the title write is conditional on attribute_exists AND title_source = auto: a late
    title job can neither resurrect a deleted chat nor overwrite a user's rename;
  * indexing skips chats that no longer exist; document id = message ULID, so a
    redelivered message overwrites instead of duplicating.
A handler that raises leaves the message on the queue; after maxReceiveCount attempts SQS
moves it to the DLQ (alarmed on AWS).

Sweeper (third loop): events that must not be lost (chat.created, chat.deleted,
project.deleted) have an outbox item, deleted here once handled. Items older than
OUTBOX_STALE_S were lost on the way (SQS down when the gateway published, or a crash):
the sweeper publishes them again, up to OUTBOX_MAX_ATTEMPTS times.
"""
import asyncio
import contextlib
import json
import re
import signal
import time

import httpx

from claude_common.config import Settings
from claude_common.context import history_budget
from claude_common.events import log as _log
from claude_common.events import TITLE_EVENTS, make_sqs, resolve_queue_url
from claude_common.search import SearchClient
from claude_common.store import Store, make_table

SUMMARY_PROMPT = ("You keep a running summary of a long conversation. Merge the earlier summary (if any) with "
                  "the new part of the conversation into ONE short summary of at most {words} words. Keep facts, names, "
                  "numbers, decisions and open questions; drop small talk. Write only the summary.")
TITLE_PROMPT = ("Write a short title (3 to 6 words) for a chat that starts with the exchange below. "
                "Reply with the title only: no quotes, no punctuation at the end.")


def log(**fields):
    _log(component="worker", **fields)


def search_doc(sub: str, chat: dict, m: dict) -> dict:
    """The OpenSearch document for one message (the worker and reindex.py use the same one)."""
    return {"sub": sub, "chat_id": chat["chat_id"], "role": m["role"], "text": m["content"],
            "title": chat["title"], "created": m.get("created")}


class Busy(Exception):
    """The gateway had no capacity: retry later, not a failure."""


class SearchDown(Exception):
    """OpenSearch unreachable or overloaded (connection error, 5xx, 429): a dependency outage,
    not a bad message. Retried with a growing delay instead of burning the SQS receive count."""


BUSY_MAX_ATTEMPTS = 240          # x 15 s = an hour of a busy model, then the DLQ
SEARCH_RETRY_DELAYS = (30, 120, 600, 900, 900, 900, 900, 900)   # s, ~1.5 h in all; SQS caps a delay at 900 s


async def _search(call):
    try:
        return await call
    except httpx.TransportError as exc:
        raise SearchDown(type(exc).__name__) from exc
    except httpx.HTTPStatusError as exc:
        if exc.response.status_code >= 500 or exc.response.status_code == 429:
            raise SearchDown("HTTP {}".format(exc.response.status_code)) from exc
        raise


def clean_title(raw: str, fallback: str) -> str:
    title = (raw or "").strip().splitlines()[0] if (raw or "").strip() else ""
    title = re.sub(r"^(title\s*:\s*)", "", title, flags=re.I).strip(" \"'`*#.")
    words = title.split()
    if not words:
        words = re.sub(r"\s+", " ", fallback).strip().split()[:6] or ["New", "chat"]
    return " ".join(words[:8])[:60]


class Worker:
    def __init__(self, s: Settings, store: Store, sqs, events_url: str, titles_url: str,
                 http: httpx.AsyncClient, search: SearchClient):
        self.s = s
        self.store = store
        self.sqs = sqs
        self.events_url = events_url
        self.titles_url = titles_url
        self.http = http
        self.search = search
        self.stopping = False
        self.processed = {"titles": 0, "indexed": 0, "deleted": 0, "busy": 0, "failed": 0, "republished": 0}

    # ------------------------------------------------------------------ gateway calls
    async def has_capacity(self) -> bool:
        try:
            r = await self.http.get(self.s.gateway_url + "/internal/capacity",
                                    headers={"x-internal-token": self.s.internal_token}, timeout=3.0)
            return r.status_code == 200 and r.json().get("background_ok", False)
        except httpx.HTTPError:
            return False

    async def complete(self, messages, max_tokens, purpose: str = "title") -> str:
        return (await self.complete_full(messages, max_tokens, purpose)).get("text", "")

    async def complete_full(self, messages, max_tokens, purpose: str = "title") -> dict:
        r = await self.http.post(self.s.gateway_url + "/internal/complete",
                                 json={"messages": messages, "max_tokens": max_tokens, "purpose": purpose},
                                 headers={"x-internal-token": self.s.internal_token}, timeout=300.0)
        if r.status_code in (429, 503):
            raise Busy()
        if r.status_code >= 400 and purpose == "job" and not r.json().get("retryable", True):
            return {"error": r.json(), "status": r.status_code}
        r.raise_for_status()
        return r.json()

    # ------------------------------------------------------------------ handlers
    async def handle_title(self, ev: dict) -> str:
        sub, chat_id = ev["sub"], ev["chat_id"]
        chat = await self.store.get_chat(sub, chat_id)
        if not chat or chat["title_source"] != "auto" or chat["title"] != "New chat":
            return "skipped"
        msgs, _ = await self.store.messages_page(chat_id, limit=4, oldest_first=True)   # the first exchange
        first_user = next((m["content"] for m in msgs if m["role"] == "user"), "")
        first_answer = next((m["content"] for m in msgs if m["role"] == "assistant"), "")
        if not first_user:
            return "skipped"
        prompt = [{"role": "system", "content": TITLE_PROMPT},
                  {"role": "user", "content": "User: {}\n\nAssistant: {}".format(first_user[:600], first_answer[:400])}]
        title = clean_title(await self.complete(prompt, self.s.title_max_tokens), first_user)
        ok = await self.store.set_auto_title(sub, chat_id, title)
        self.processed["titles"] += 1
        return "titled" if ok else "skipped"

    async def handle_job(self, ev: dict) -> str:
        """An async /v1/jobs request: run it like /v1/chat at background priority, store the result."""
        principal, job_id = ev["principal"], ev["job_id"]
        job = await self.store.get_job(principal, job_id)
        if not job or job["status"] in ("done", "failed"):
            return "skipped"                         # expired (TTL), or a duplicate delivery
        if not await self.store.start_job(principal, job_id):
            return "skipped"                         # another worker is on it
        req = job["request"]
        try:
            out = await self.complete_full(req["messages"], req["max_tokens"], purpose="job")
        except Busy:
            await self.store.finish_job(principal, job_id, "queued")      # back in line, retried by SQS
            raise
        if "error" in out:
            await self.store.finish_job(principal, job_id, "failed", error=out["error"])
            return "failed_job"
        result = {k: out.get(k) for k in ("text", "blocked", "output_tokens", "thinking_tokens", "ttft_ms",
                                          "total_ms", "tokens_per_second")}
        await self.store.finish_job(principal, job_id, "done", result=result)
        self.processed["jobs"] = self.processed.get("jobs", 0) + 1
        return "done"

    async def handle_model_work(self, ev: dict) -> str:
        kind = ev.get("type")
        if kind == "job.submitted":
            return await self.handle_job(ev)
        if kind == "chat.summarize":
            return await self.handle_summary(ev)
        return await self.handle_title(ev)

    async def handle_summary(self, ev: dict) -> str:
        """Fold the messages that fell out of the context window into the chat's running summary.

        Window boundary = the oldest message that still fits one slot (same read as the gateway).
        Unsummarized = after summary_upto and before that boundary. Done in steps of at most
        SUMMARY_INPUT_TOKENS, so the summarizer's own prompt always fits; a long backlog chains."""
        s, sub, chat_id = self.s, ev["sub"], ev["chat_id"]
        if not s.summaries_enabled or not await self.store.get_chat(sub, chat_id):
            return "skipped"
        # same window as the gateway (incl. CHAT_PROMPT_MAX_TOKENS), less ~270 for the system prompt
        window, older = await self.store.recent_messages(
            chat_id, history_budget(s.ctx_per_slot, s.default_max_tokens, s.chat_prompt_max_tokens) - 270)
        if not older or not window:
            return "skipped"                                   # everything still fits
        prev = await self.store.get_summary(sub, chat_id)
        pending = await self.store.messages_between(chat_id, prev and prev["upto"], window[0]["message_id"])
        if len(pending) < s.summary_min_new:
            return "skipped"                                   # not worth a model call yet
        take, used = [], 0
        for m in pending:
            cost = min(int(m.get("tokens") or 0), 300) + 8
            if take and used + cost > s.summary_input_tokens:
                break
            take.append(m)
            used += cost
        lines = ["{}: {}".format("User" if m["role"] == "user" else "Assistant",
                                 m["content"] if len(m["content"]) <= 1200 else m["content"][:1200] + " [...]")
                 for m in take]
        prompt = [{"role": "system", "content": SUMMARY_PROMPT.format(words=int(s.summary_max_tokens * 0.7))},
                  {"role": "user", "content": "Earlier summary:\n{}\n\nNew part of the conversation:\n{}".format(
                      prev["text"] if prev else "(none yet)", "\n\n".join(lines))}]
        out = await self.complete_full(prompt, s.summary_max_tokens, purpose="summary")
        text = (out.get("text") or "").strip()
        if not text:
            return "skipped"
        ok = await self.store.set_summary(sub, chat_id, text, take[-1]["message_id"], int(out.get("output_tokens") or 0))
        self.processed["summaries"] = self.processed.get("summaries", 0) + 1
        if ok and len(take) < len(pending):                   # backlog left: one more step later
            await asyncio.to_thread(self.sqs.send_message, QueueUrl=self.titles_url,
                                    MessageBody=json.dumps({"type": "chat.summarize", "sub": sub, "chat_id": chat_id}))
        return "summarized" if ok else "skipped"

    async def handle_event(self, ev: dict) -> str:
        kind = ev.get("type")
        if kind == "message.completed":
            if not self.search.enabled:
                return "skipped"
            chat = await self.store.get_chat(ev["sub"], ev["chat_id"])
            if not chat:
                return "skipped"                      # deleted meanwhile: never index ghosts
            wanted = set(ev.get("message_ids") or [])
            recent, _ = await self.store.messages_page(ev["chat_id"], limit=20)      # the new ones are the newest
            for m in recent:
                if m["message_id"] in wanted and m["content"]:
                    await _search(self.search.index_message(m["message_id"], search_doc(ev["sub"], chat, m)))
                    self.processed["indexed"] += 1
            return "indexed"
        if kind == "chat.deleted":
            if await self.store.get_chat(ev["sub"], ev["chat_id"]):
                return "skipped"                      # re-created with the same id: impossible with ULIDs, but safe
            await self._purge_chat(ev["sub"], ev["chat_id"])
            return "deleted"
        if kind == "project.deleted":
            if await self.store.get_project(ev["sub"], ev["project_id"]):
                return "skipped"
            # meta first (the chat leaves the sidebar at once), then one tracked chat.deleted per
            # chat for its messages and search documents, so a search outage retries per chat.
            # A redelivery after a crash finds the remaining chats in GSI2 and goes on.
            for chat_id in await self.store.all_project_chat_ids(ev["project_id"]):
                await self.store.delete_chat(ev["sub"], chat_id)
                await self.publish_tracked("chat.deleted", sub=ev["sub"], chat_id=chat_id)
            self.processed["deleted"] += await self.store.delete_partition("PROJECT#" + ev["project_id"])  # files
            return "deleted"
        if kind in TITLE_EVENTS:                      # misrouted: handle anyway
            return await self.handle_model_work(ev)
        return "ignored"

    async def _purge_chat(self, sub: str, chat_id: str) -> None:
        n = await self.store.delete_chat_items(chat_id)        # idempotent: a retry repeats it harmlessly
        if self.search.enabled:
            await _search(self.search.delete_chat(sub, chat_id))
        self.processed["deleted"] += n

    # ------------------------------------------------------------------ SQS plumbing
    async def _receive(self, url: str, wait_s: int, max_n: int):
        resp = await asyncio.to_thread(self.sqs.receive_message, QueueUrl=url, MaxNumberOfMessages=max_n,
                                       WaitTimeSeconds=wait_s, AttributeNames=["ApproximateReceiveCount"])
        return resp.get("Messages", [])

    async def _delete(self, url: str, msg: dict) -> None:
        await asyncio.to_thread(self.sqs.delete_message, QueueUrl=url, ReceiptHandle=msg["ReceiptHandle"])

    async def _retry_later(self, url: str, msg: dict, seconds: int) -> None:
        await asyncio.to_thread(self.sqs.change_message_visibility, QueueUrl=url,
                                ReceiptHandle=msg["ReceiptHandle"], VisibilityTimeout=seconds)

    async def _keep_invisible(self, url: str, msg: dict, every_s: float = 60, extend_s: int = 120):
        while True:
            await asyncio.sleep(every_s)
            with contextlib.suppress(Exception):
                await self._retry_later(url, msg, extend_s)

    async def process(self, url: str, msg: dict, handler) -> str:
        ev = json.loads(msg["Body"])
        keeper = asyncio.create_task(self._keep_invisible(url, msg))   # a long job is not redelivered mid-run
        try:
            outcome = await handler(ev)
            if ev.get("outbox"):
                await self.store.delete_outbox(ev["outbox"])      # handled: no need to re-publish
            await self._delete(url, msg)
        except Busy:
            # the model was busy: a NEW copy with a delay, so waiting never counts toward the DLQ
            # (jobs may need the main model while only the small one is free)
            self.processed["busy"] += 1
            busy = int(ev.get("busy_attempt", 0))
            if busy >= BUSY_MAX_ATTEMPTS:
                self.processed["failed"] += 1
                outcome = "failed"
                log(event="busy_giving_up", type=ev.get("type"), attempts=busy)
            else:
                await asyncio.to_thread(self.sqs.send_message, QueueUrl=url,
                                        MessageBody=json.dumps(dict(ev, busy_attempt=busy + 1)), DelaySeconds=15)
                await self._delete(url, msg)
                outcome = "busy"
        except SearchDown as exc:
            attempt = int(ev.get("search_attempt", 0))
            if attempt >= len(SEARCH_RETRY_DELAYS):        # down for hours: let SQS move it to the DLQ
                self.processed["failed"] += 1
                outcome = "failed"
                log(event="search_down_giving_up", type=ev.get("type"), chat_id=ev.get("chat_id"), error=str(exc))
            else:
                # a NEW message with a delay (the receive count starts again), then drop this one
                again = dict(ev, search_attempt=attempt + 1)
                await asyncio.to_thread(self.sqs.send_message, QueueUrl=url, MessageBody=json.dumps(again),
                                        DelaySeconds=SEARCH_RETRY_DELAYS[attempt])
                await self._delete(url, msg)
                self.processed["search_retry"] = self.processed.get("search_retry", 0) + 1
                outcome = "search_retry"
                log(event="search_down_retry", type=ev.get("type"), chat_id=ev.get("chat_id"), error=str(exc),
                    attempt=attempt + 1, delay_s=SEARCH_RETRY_DELAYS[attempt])
        except Exception as exc:  # noqa: BLE001 - left on the queue; SQS redrives to the DLQ
            self.processed["failed"] += 1
            outcome = "failed"
            log(event="handler_failed", type=ev.get("type"), chat_id=ev.get("chat_id"), error=repr(exc)[:300],
                receive_count=msg.get("Attributes", {}).get("ApproximateReceiveCount"))
        finally:
            keeper.cancel()
        log(event="processed", type=ev.get("type"), chat_id=ev.get("chat_id"), outcome=outcome,
            request_id=ev.get("request_id"))
        return outcome

    async def titles_once(self, wait_s: int = 5) -> int:
        if not await self.has_capacity():
            return 0
        msgs = await self._receive(self.titles_url, wait_s, 1)
        for m in msgs:
            await self.process(self.titles_url, m, self.handle_model_work)
        return len(msgs)

    async def events_once(self, wait_s: int = 10) -> int:
        msgs = await self._receive(self.events_url, wait_s, 10)
        for m in msgs:
            await self.process(self.events_url, m, self.handle_event)
        return len(msgs)

    async def publish_tracked(self, event_type: str, **payload) -> None:
        payload["outbox"] = await self.store.put_outbox(event_type, payload)
        url = self.titles_url if event_type in TITLE_EVENTS else self.events_url
        body = json.dumps({"type": event_type, "ts": time.time(), **payload})
        await asyncio.to_thread(self.sqs.send_message, QueueUrl=url, MessageBody=body)

    async def sweep_once(self, now: float = None) -> int:
        """Re-publish events whose outbox item is older than OUTBOX_STALE_S (lost on the way)."""
        n = 0
        for item in await self.store.stale_outbox(self.s.outbox_stale_s, now):
            if item["attempts"] + 1 >= self.s.outbox_max_attempts:
                await self.store.delete_outbox(item["sk"])
                log(event="outbox_gave_up", type=item["event_type"], attempts=item["attempts"] + 1, **item["payload"])
                continue
            payload = {k: v for k, v in item["payload"].items() if k != "outbox"}
            payload["outbox"] = await self.store.put_outbox(item["event_type"], payload, item["attempts"] + 1, now)
            url = self.titles_url if item["event_type"] in TITLE_EVENTS else self.events_url
            body = json.dumps({"type": item["event_type"], "ts": time.time(), **payload})
            await asyncio.to_thread(self.sqs.send_message, QueueUrl=url, MessageBody=body)
            await self.store.delete_outbox(item["sk"])
            self.processed["republished"] += 1
            log(event="outbox_republished", type=item["event_type"], attempt=item["attempts"] + 1)
            n += 1
        return n

    async def sweep_loop(self):
        while not self.stopping:
            try:
                await self.sweep_once()
            except Exception as exc:  # noqa: BLE001
                log(event="sweep_error", error=repr(exc)[:200])
            await asyncio.sleep(self.s.sweep_interval_s)

    async def titles_loop(self):
        while not self.stopping:
            try:
                if not await self.titles_once():
                    await asyncio.sleep(2)
            except Exception as exc:  # noqa: BLE001 - keep the loop alive
                log(event="titles_loop_error", error=repr(exc)[:200])
                await asyncio.sleep(5)

    async def events_loop(self):
        while not self.stopping:
            try:
                await self.events_once()
            except Exception as exc:  # noqa: BLE001
                log(event="events_loop_error", error=repr(exc)[:200])
                await asyncio.sleep(5)


async def main():
    s = Settings()
    sqs = make_sqs(s.aws_region, s.sqs_endpoint)
    events_url = resolve_queue_url(sqs, s.queue_url, s.queue_name)
    titles_url = resolve_queue_url(sqs, s.title_queue_url, s.title_queue_name)
    async with httpx.AsyncClient() as http:
        search = SearchClient(s.search_url, http, s.search_sigv4, s.aws_region)
        if search.enabled:
            for _ in range(30):
                try:
                    await search.ensure_index()
                    break
                except httpx.HTTPError:
                    await asyncio.sleep(2)
        w = Worker(s, Store(make_table(s.table_name, s.aws_region, s.dynamodb_endpoint)), sqs, events_url,
                   titles_url, http, search)
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGTERM, signal.SIGINT):
            loop.add_signal_handler(sig, lambda: setattr(w, "stopping", True))
        log(event="startup", gateway=s.gateway_url, search=search.enabled, events=events_url, titles=titles_url)
        await asyncio.gather(w.titles_loop(), w.events_loop(), w.sweep_loop())


if __name__ == "__main__":
    asyncio.run(main())
