"""Meilisearch access layer (async, via httpx) and document builders."""
from __future__ import annotations

import asyncio
import hashlib
import logging
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

import httpx

from app.config import Settings
from app.parser import ChannelInfo, ParsedMessage

log = logging.getLogger(__name__)

TYPE_ICONS = {
    "channel": "📢",
    "group": "👥",
    "file": "📄",
    "video": "🎬",
    "photo": "🖼",
    "link": "🔗",
    "text": "💬",
}

# UI filter tab -> indexed media types
TAB_TYPES: dict[str, list[str] | None] = {
    "all": None,
    "channel": ["channel"],
    "file": ["file"],
    "video": ["video"],
    "link": ["link"],
}


class SearchError(RuntimeError):
    pass


def _fmt_date(ts: int) -> str:
    if not ts:
        return ""
    return datetime.fromtimestamp(ts, tz=UTC).strftime("%Y-%m-%d")


def channel_doc_id(username: str) -> str:
    return "ch_" + hashlib.sha1(username.lower().encode()).hexdigest()[:20]


def message_to_doc(msg: ParsedMessage, channel_title: str, weight: float, source: str = "channel") -> dict[str, Any]:
    text = msg.text or ""
    title = msg.file_name or ""
    return {
        "id": f"{msg.channel}_{msg.msg_id}",
        "type": msg.media_type,
        "channel": msg.channel,
        "channel_title": channel_title or msg.channel,
        "title": title,
        "file_size": msg.file_size,
        "text": text,
        "link_title": msg.link_title,
        "urls": msg.urls[:10],
        "url": msg.msg_url or f"https://t.me/{msg.channel}/{msg.msg_id}",
        "date_ts": msg.date_ts,
        "date": _fmt_date(msg.date_ts),
        "weight": round(float(weight), 3),
        "source": source,
        "msg_id": msg.msg_id,
    }


def channel_to_doc(info: ChannelInfo, weight: float, kind: str = "channel") -> dict[str, Any]:
    username = info.username.lower()
    return {
        "id": channel_doc_id(username),
        "type": "channel",
        "kind": kind,
        "channel": username,
        "channel_title": info.title or username,
        "title": info.title or username,
        "text": info.description or "",
        "link_title": "",
        "urls": [f"https://t.me/{username}"],
        "url": f"https://t.me/{username}",
        "subscribers": info.subscribers,
        "date_ts": int(time.time()),
        "date": "",
        "weight": round(float(weight), 3),
        "source": "profile",
        "msg_id": 0,
    }


def group_message_to_doc(
    *,
    chat_id: int,
    chat_title: str,
    chat_username: str | None,
    msg_id: int,
    text: str,
    date_ts: int,
    media_type: str,
    file_name: str = "",
    urls: list[str] | None = None,
    weight: float = 1.0,
) -> dict[str, Any]:
    internal = str(chat_id)
    if internal.startswith("-100"):
        internal = internal[4:]
    else:
        internal = internal.lstrip("-")
    if chat_username:
        url = f"https://t.me/{chat_username}/{msg_id}"
        key = chat_username.lower()
    else:
        url = f"https://t.me/c/{internal}/{msg_id}"
        key = f"c{internal}"
    return {
        "id": f"g_{key}_{msg_id}",
        "type": media_type,
        "channel": key,
        "channel_title": chat_title or key,
        "title": file_name,
        "file_size": "",
        "text": text or "",
        "link_title": "",
        "urls": (urls or [])[:10],
        "url": url,
        "date_ts": date_ts,
        "date": _fmt_date(date_ts),
        "weight": round(float(weight), 3),
        "source": "group",
        "msg_id": msg_id,
    }


@dataclass
class SearchResult:
    hits: list[dict[str, Any]]
    total: int
    query: str
    processing_ms: int = 0


MESSAGES_SETTINGS = {
    "searchableAttributes": ["title", "channel_title", "text", "link_title", "channel", "urls"],
    "filterableAttributes": ["type", "channel", "source", "date_ts"],
    "sortableAttributes": ["date_ts", "weight", "subscribers"],
    "rankingRules": ["words", "typo", "proximity", "attribute", "sort", "exactness", "weight:desc", "date_ts:desc"],
    "typoTolerance": {"minWordSizeForTypos": {"oneTypo": 5, "twoTypos": 9}},
    "pagination": {"maxTotalHits": 1000},
    "proximityPrecision": "byAttribute",
}

CHANNELS_SETTINGS = {
    "searchableAttributes": ["title", "username", "description"],
    "filterableAttributes": ["channel", "status", "source"],
    "sortableAttributes": ["weight", "subscribers"],
    "rankingRules": ["words", "typo", "proximity", "attribute", "sort", "exactness", "weight:desc", "subscribers:desc"],
}


class MeiliClient:
    def __init__(self, settings: Settings, client: httpx.AsyncClient | None = None):
        self.settings = settings
        self.base = settings.meili_url.rstrip("/")
        self.messages_index = settings.meili_messages_index
        self.channels_index = settings.meili_channels_index
        headers = {"Content-Type": "application/json"}
        if settings.meili_master_key:
            headers["Authorization"] = f"Bearer {settings.meili_master_key}"
        self._client = client or httpx.AsyncClient(base_url=self.base, headers=headers, timeout=30.0)
        self._owns_client = client is None

    async def close(self) -> None:
        if self._owns_client:
            await self._client.aclose()

    async def _req(self, method: str, path: str, **kw: Any) -> Any:
        resp = await self._client.request(method, path, **kw)
        if resp.status_code >= 400:
            raise SearchError(f"Meilisearch {method} {path} -> {resp.status_code}: {resp.text[:300]}")
        if resp.content:
            return resp.json()
        return None

    async def health(self) -> bool:
        try:
            data = await self._req("GET", "/health")
            return bool(data and data.get("status") == "available")
        except (httpx.HTTPError, SearchError):
            return False

    async def wait_until_ready(self, timeout: float = 120.0) -> None:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if await self.health():
                return
            await asyncio.sleep(2)
        raise SearchError(f"Meilisearch at {self.base} not ready after {timeout}s")

    async def wait_task(self, task_uid: int, timeout: float = 120.0) -> dict[str, Any]:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            task = await self._req("GET", f"/tasks/{task_uid}")
            if task.get("status") in ("succeeded", "failed", "canceled"):
                if task.get("status") != "succeeded":
                    log.warning("Meilisearch task %s %s: %s", task_uid, task.get("status"), task.get("error"))
                return task
            await asyncio.sleep(0.1)
        raise SearchError(f"task {task_uid} timed out")

    async def ensure_indexes(self) -> None:
        for uid, pk, cfg in (
            (self.messages_index, "id", MESSAGES_SETTINGS),
            (self.channels_index, "id", CHANNELS_SETTINGS),
        ):
            resp = await self._client.get(f"/indexes/{uid}")
            if resp.status_code == 404:
                task = await self._req("POST", "/indexes", json={"uid": uid, "primaryKey": pk})
                await self.wait_task(task["taskUid"])
            elif resp.status_code >= 400:
                raise SearchError(f"cannot read index {uid}: {resp.status_code} {resp.text[:200]}")
            task = await self._req("PATCH", f"/indexes/{uid}/settings", json=cfg)
            await self.wait_task(task["taskUid"])

    async def add_documents(self, index: str, docs: list[dict[str, Any]], wait: bool = True) -> None:
        if not docs:
            return
        for i in range(0, len(docs), 1000):
            task = await self._req("POST", f"/indexes/{index}/documents", json=docs[i : i + 1000])
            if wait:
                await self.wait_task(task["taskUid"])

    async def index_messages(self, docs: list[dict[str, Any]]) -> None:
        await self.add_documents(self.messages_index, docs)

    async def index_channels(self, docs: list[dict[str, Any]]) -> None:
        await self.add_documents(self.channels_index, docs)

    async def delete_channel_documents(self, channel: str) -> None:
        channel = channel.lower().replace('"', "")
        task = await self._req(
            "POST", f"/indexes/{self.messages_index}/documents/delete", json={"filter": f'channel = "{channel}"'}
        )
        await self.wait_task(task["taskUid"])
        # channels index: delete by primary key (also works for docs indexed before the `channel` field existed)
        task = await self._req(
            "POST", f"/indexes/{self.channels_index}/documents/delete-batch", json=[channel_doc_id(channel)]
        )
        await self.wait_task(task["taskUid"])

    async def update_channel_weight(self, channel: str, weight: float) -> None:
        channel = channel.lower().replace('"', "")
        docs: list[dict[str, Any]] = []
        offset = 0
        while True:
            data = await self._req(
                "GET",
                f"/indexes/{self.messages_index}/documents",
                params={"filter": f'channel = "{channel}"', "fields": "id", "limit": 1000, "offset": offset},
            )
            results = data.get("results", [])
            docs.extend({"id": d["id"], "weight": round(float(weight), 3)} for d in results)
            if len(results) < 1000:
                break
            offset += 1000
        if docs:
            task = await self._req("PUT", f"/indexes/{self.messages_index}/documents", json=docs)
            await self.wait_task(task["taskUid"])
        task = await self._req(
            "PUT",
            f"/indexes/{self.channels_index}/documents",
            json=[{"id": channel_doc_id(channel), "weight": round(float(weight), 3)}],
        )
        await self.wait_task(task["taskUid"])

    async def stats(self) -> dict[str, Any]:
        try:
            return await self._req("GET", "/stats")
        except (httpx.HTTPError, SearchError):
            return {}

    async def count_documents(self, index: str) -> int:
        try:
            data = await self._req("GET", f"/indexes/{index}/stats")
            return int(data.get("numberOfDocuments", 0))
        except (httpx.HTTPError, SearchError):
            return 0

    async def search(
        self,
        query: str,
        *,
        tab: str = "all",
        limit: int = 200,
        offset: int = 0,
    ) -> SearchResult:
        body: dict[str, Any] = {
            "q": query,
            "limit": limit,
            "offset": offset,
            "attributesToCrop": ["text", "link_title"],
            "cropLength": 40,
        }
        types = TAB_TYPES.get(tab)
        if types:
            body["filter"] = "type IN [" + ", ".join(f'"{t}"' for t in types) + "]"
        data = await self._req("POST", f"/indexes/{self.messages_index}/search", json=body)
        hits = data.get("hits", [])
        total = int(data.get("estimatedTotalHits", len(hits)))
        return SearchResult(hits=hits, total=total, query=query, processing_ms=int(data.get("processingTimeMs", 0)))

