"""Index every existing chat message into OpenSearch (one-off backfill).

The worker indexes a message when it is sent, but only while search is on (SEARCH_URL
set). Chats written while search was off are not in the index; this puts them there.
Safe to run again: the document id is the message ULID, so a second run overwrites
instead of duplicating.

    make reindex          (runs inside the worker container, which has SEARCH_URL)
"""
import asyncio
import sys

import httpx

from claude_common.config import Settings
from claude_common.search import SearchClient
from claude_common.store import Store, make_table
from worker import log, search_doc


async def reindex(store: Store, search: SearchClient) -> dict:
    await search.ensure_index()
    chats = messages = 0
    for sub, chat in await store.scan_chats():
        for m in await store.list_messages(chat["chat_id"]):
            if m["content"]:
                await search.index_message(m["message_id"], search_doc(sub, chat, m))
                messages += 1
        chats += 1
    return {"chats": chats, "messages": messages}


async def main() -> int:
    s = Settings()
    if not s.search_url:
        print("SEARCH_URL is empty: search is off. Start the stack with `make up-all` first.", file=sys.stderr)
        return 2
    async with httpx.AsyncClient() as http:
        search = SearchClient(s.search_url, http, s.search_sigv4, s.aws_region)
        counts = await reindex(Store(make_table(s.table_name, s.aws_region, s.dynamodb_endpoint)), search)
    log(event="reindexed", **counts)
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
