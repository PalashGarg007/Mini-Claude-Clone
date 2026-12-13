"""Chat search on OpenSearch (Week 8/9). Optional: SEARCH_URL empty = search off.

Index `messages`, one document per message, _id = message ULID, so an SQS
redelivery (at-least-once) overwrites instead of duplicating. Every query is
filtered by the caller's `sub` taken from the verified JWT, never from a query
parameter. On AWS the domain uses IAM auth: requests are SigV4-signed with the
task role (botocore, already a boto3 dependency).
"""
import asyncio
import json
from typing import List, Optional

import httpx

INDEX = "messages"
MAPPING = {
    "settings": {"number_of_shards": 1, "number_of_replicas": 0},
    "mappings": {"properties": {
        "sub": {"type": "keyword"}, "chat_id": {"type": "keyword"}, "role": {"type": "keyword"},
        "text": {"type": "text"}, "title": {"type": "text"}, "created": {"type": "date"},
    }},
}


class SearchClient:
    def __init__(self, base_url: str, http: httpx.AsyncClient, sigv4: bool = False, region: str = "us-east-1"):
        self.base_url = base_url.rstrip("/")
        self.http = http
        self.sigv4 = sigv4
        self.region = region

    @property
    def enabled(self) -> bool:
        return bool(self.base_url)

    async def _request(self, method: str, path: str, body: Optional[dict] = None) -> httpx.Response:
        data = json.dumps(body).encode() if body is not None else None
        headers = {"Content-Type": "application/json"}
        url = self.base_url + path
        if self.sigv4:
            headers = await asyncio.to_thread(self._sign, method, url, data, headers)
        return await self.http.request(method, url, content=data, headers=headers, timeout=10.0)

    def _sign(self, method, url, data, headers):
        import boto3
        from botocore.auth import SigV4Auth
        from botocore.awsrequest import AWSRequest
        creds = boto3.Session().get_credentials().get_frozen_credentials()
        req = AWSRequest(method=method, url=url, data=data, headers=headers)
        SigV4Auth(creds, "es", self.region).add_auth(req)
        return dict(req.headers)

    async def ensure_index(self) -> None:
        resp = await self._request("HEAD", "/" + INDEX)
        if resp.status_code == 404:
            created = await self._request("PUT", "/" + INDEX, MAPPING)
            if created.status_code not in (200, 201) and "resource_already_exists" not in created.text:
                created.raise_for_status()

    async def index_message(self, message_id: str, doc: dict) -> None:
        resp = await self._request("PUT", "/{}/_doc/{}".format(INDEX, message_id), doc)
        resp.raise_for_status()

    async def delete_chat(self, sub: str, chat_id: str) -> None:
        query = {"query": {"bool": {"filter": [{"term": {"sub": sub}}, {"term": {"chat_id": chat_id}}]}}}
        resp = await self._request("POST", "/{}/_delete_by_query?conflicts=proceed".format(INDEX), query)
        if resp.status_code != 404:
            resp.raise_for_status()

    async def search(self, sub: str, q: str, size: int = 20) -> List[dict]:
        query = {
            "size": size,
            "query": {"bool": {"filter": [{"term": {"sub": sub}}],
                               "must": [{"multi_match": {"query": q, "fields": ["text", "title^2"]}}]}},
            "highlight": {"fields": {"text": {"fragment_size": 120, "number_of_fragments": 1}}},
            "collapse": {"field": "chat_id"},
        }
        resp = await self._request("POST", "/{}/_search".format(INDEX), query)
        if resp.status_code == 404:
            return []
        resp.raise_for_status()
        out = []
        for hit in resp.json().get("hits", {}).get("hits", []):
            src = hit["_source"]
            snippet = (hit.get("highlight", {}).get("text") or [src.get("text", "")[:120]])[0]
            out.append({"chat_id": src["chat_id"], "message_id": hit["_id"], "role": src.get("role"),
                        "snippet": snippet, "score": hit.get("_score")})
        return out
