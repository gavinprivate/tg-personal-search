"""Polite public-channel crawler for https://t.me/s/<username> with snowball discovery.

Run as: python -m app.crawler
"""
from __future__ import annotations

import asyncio
import logging
import random
import signal
import time
from dataclasses import dataclass, field
from pathlib import Path

import httpx

from app.config import Settings, get_settings
from app.db import Channel, Database
from app.filters import BanRule, SpamFilter, content_hash, parse_rules_file
from app.parser import (
    ParsedMessage,
    ParsedPage,
    is_valid_channel_username,
    parse_channel_page,
    parse_profile_page,
)
from app.search import MeiliClient, channel_to_doc, message_to_doc

log = logging.getLogger("crawler")


@dataclass
class FetchResult:
    status: str  # ok | not_preview | not_found | error
    html: str = ""
    http_status: int = 0


@dataclass
class CrawlStats:
    fetched: int = 0
    indexed: int = 0
    filtered: int = 0
    duplicates: int = 0
    discovered: int = 0
    new_channels: list[str] = field(default_factory=list)


class PoliteFetcher:
    """HTTP fetcher with delay + jitter and exponential backoff on 429/5xx/network errors."""

    def __init__(self, settings: Settings, client: httpx.AsyncClient | None = None):
        self.settings = settings
        self.client = client or httpx.AsyncClient(
            headers={
                "User-Agent": settings.user_agent,
                "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
                "Accept": "text/html,application/xhtml+xml",
            },
            timeout=settings.http_timeout_seconds,
            follow_redirects=False,
        )
        self._owns = client is None
        self._lock = asyncio.Lock()
        self._last_request = 0.0

    async def close(self) -> None:
        if self._owns:
            await self.client.aclose()

    async def _throttle(self) -> None:
        loop = asyncio.get_running_loop()
        wait = self.settings.crawl_delay_seconds + random.uniform(0, max(self.settings.crawl_jitter_seconds, 0))
        elapsed = loop.time() - self._last_request
        if elapsed < wait:
            await asyncio.sleep(wait - elapsed)
        self._last_request = loop.time()

    async def get(self, url: str, params: dict | None = None) -> httpx.Response | None:
        backoff = 5.0
        for attempt in range(self.settings.http_max_retries + 1):
            async with self._lock:
                await self._throttle()
                try:
                    resp = await self.client.get(url, params=params)
                except httpx.HTTPError as exc:
                    log.warning("HTTP error %s for %s (attempt %d)", exc.__class__.__name__, url, attempt + 1)
                    resp = None
            if resp is not None and resp.status_code not in (429,) and resp.status_code < 500:
                return resp
            if attempt >= self.settings.http_max_retries:
                return resp
            retry_after = 0.0
            if resp is not None:
                try:
                    retry_after = float(resp.headers.get("retry-after", 0))
                except ValueError:
                    retry_after = 0.0
            sleep_for = max(backoff, retry_after) + random.uniform(0, 1.5)
            log.info("Backing off %.1fs for %s (status=%s)", sleep_for, url, resp.status_code if resp else "n/a")
            await asyncio.sleep(sleep_for)
            backoff = min(backoff * 2, 300)
        return None

    async def fetch_channel_page(self, username: str, before: int | None = None) -> FetchResult:
        params = {"before": before} if before else None
        resp = await self.get(f"https://t.me/s/{username}", params=params)
        if resp is None:
            return FetchResult("error")
        if resp.status_code in (301, 302, 303, 307, 308):
            # t.me/s/<x> redirects to t.me/<x> for groups, users, bots and unknown usernames.
            return FetchResult("not_preview", http_status=resp.status_code)
        if resp.status_code == 404:
            return FetchResult("not_found", http_status=404)
        if resp.status_code != 200:
            return FetchResult("error", http_status=resp.status_code)
        return FetchResult("ok", html=resp.text, http_status=200)

    async def fetch_profile(self, username: str) -> str:
        resp = await self.get(f"https://t.me/{username}")
        if resp is not None and resp.status_code == 200:
            return resp.text
        return ""


def load_seeds(path: Path) -> list[tuple[str, float]]:
    seeds: list[tuple[str, float]] = []
    if not path.exists():
        return seeds
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.split("#", 1)[0].strip()
        if not line:
            continue
        parts = line.split()
        uname = extract_username(parts[0])
        if not uname:
            continue
        weight = 1.0
        if len(parts) > 1:
            try:
                weight = float(parts[1])
            except ValueError:
                weight = 1.0
        seeds.append((uname, weight))
    return seeds


def extract_username(token: str) -> str | None:
    """Accept @name, name, t.me/name, https://t.me/s/name, https://t.me/name/123."""
    t = token.strip()
    if not t:
        return None
    t = t.replace("https://", "").replace("http://", "")
    for prefix in ("t.me/", "telegram.me/", "www.t.me/"):
        if t.lower().startswith(prefix):
            t = t[len(prefix):]
            break
    if t.lower().startswith("s/"):
        t = t[2:]
    t = t.lstrip("@").split("/")[0].split("?")[0]
    if t.startswith("+") or not t:
        return None
    t = t.lower()
    return t if is_valid_channel_username(t, discover_bots=True) else None


class Crawler:
    def __init__(self, settings: Settings, db: Database, meili: MeiliClient, fetcher: PoliteFetcher | None = None):
        self.settings = settings
        self.db = db
        self.meili = meili
        self.fetcher = fetcher or PoliteFetcher(settings)
        self.spam = SpamFilter(min_text_length=settings.min_text_length)
        self._rules_signature: str = ""

    async def reload_rules(self, force: bool = False) -> None:
        db_rules = await self.db.list_ban_rules()
        signature = repr(db_rules) + str(self.settings.ban_rules_path)
        if not force and signature == self._rules_signature:
            return
        rules: list[BanRule] = parse_rules_file(self.settings.ban_rules_path)
        rules += [BanRule(p, is_rx, "db") for _, p, is_rx in db_rules]
        self.spam.set_rules(rules)
        self._rules_signature = signature
        log.debug("Loaded %d ban rules", len(self.spam.rules))

    async def import_seeds(self) -> int:
        seeds = load_seeds(self.settings.seeds_path)
        added = 0
        for uname, weight in seeds:
            if await self.db.add_channel(uname, source="seed", weight=weight if weight != 1.0 else None):
                added += 1
        if seeds:
            log.info("Seeds file %s: %d entries, %d new", self.settings.seeds_path, len(seeds), added)
        return added

    # ------------------------------------------------------------------ filtering
    async def _prepare_docs(self, page: ParsedPage, channel: Channel, stats: CrawlStats, min_id: int = 0) -> list[dict]:
        docs: list[dict] = []
        for msg in page.messages:
            if msg.msg_id <= min_id:
                continue
            extra = " ".join(p for p in (msg.file_name, msg.link_title) if p)
            res = self.spam.check(msg.text, has_media=bool(msg.file_name or msg.media_type in ("video", "photo")), extra=extra)
            if res.blocked:
                stats.filtered += 1
                continue
            if self.settings.dedup_enabled:
                h = content_hash(msg.text or "", extra)
                if not await self.db.add_hash(h):
                    stats.duplicates += 1
                    continue
            docs.append(message_to_doc(msg, page.channel.title or channel.title, channel.weight))
        return docs

    # ------------------------------------------------------------------ crawl one channel
    async def crawl_channel(self, channel: Channel) -> CrawlStats:
        stats = CrawlStats()
        username = channel.username
        result = await self.fetcher.fetch_channel_page(username)
        stats.fetched += 1

        if result.status == "not_preview":
            profile_html = await self.fetcher.fetch_profile(username)
            info = parse_profile_page(profile_html, username) if profile_html else None
            if info and info.kind == "group":
                # Public groups have no /s/ preview; metadata only. Messages need the optional Telethon listener.
                await self.db.update_channel_meta(username, info.title, info.description, info.subscribers)
                await self.db.set_channel_status(username, "private")
                await self.meili.index_channels([{
                    "id": channel_to_doc(info, channel.weight)["id"],
                    "channel": username,
                    "username": username,
                    "title": info.title,
                    "description": info.description,
                    "subscribers": info.subscribers,
                    "weight": channel.weight,
                    "status": "private",
                    "source": channel.source,
                    "kind": "group",
                    "url": f"https://t.me/{username}",
                }])
                log.info("@%s is a public group (no web preview) -> metadata only", username)
            else:
                await self.db.set_channel_status(username, "private")
                log.info("@%s has no public preview (private/user/bot/unknown) -> private", username)
            return stats
        if result.status == "not_found":
            await self.db.set_channel_status(username, "private")
            return stats
        if result.status != "ok":
            status = await self.db.record_failure(username, self.settings.max_fail_count)
            log.warning("@%s fetch failed (http=%s) -> %s", username, result.http_status, status)
            return stats

        page = parse_channel_page(result.html, username, discover_bots=self.settings.discover_bots)
        if not page.is_preview:
            await self.db.set_channel_status(username, "private")
            return stats

        pages = [page]
        # bounded backfill for channels never backfilled before
        if not channel.backfilled and self.settings.backfill_pages > 1:
            before = page.prev_before
            for _ in range(self.settings.backfill_pages - 1):
                if not before:
                    break
                older = await self.fetcher.fetch_channel_page(username, before=before)
                stats.fetched += 1
                if older.status != "ok":
                    break
                opage = parse_channel_page(older.html, username, discover_bots=self.settings.discover_bots)
                if not opage.messages:
                    break
                pages.append(opage)
                before = opage.prev_before

        # incremental mode: on recrawl only consider messages newer than last_msg_id
        min_id = channel.last_msg_id if channel.backfilled else 0
        all_msgs: dict[int, ParsedMessage] = {}
        discovered: list[str] = []
        for p in pages:
            for m in p.messages:
                all_msgs[m.msg_id] = m
            for d in p.discovered:
                if d not in discovered:
                    discovered.append(d)

        merged = ParsedPage(page.channel, sorted(all_msgs.values(), key=lambda m: m.msg_id), page.prev_before, discovered)
        await self.db.update_channel_meta(username, page.channel.title, page.channel.description, page.channel.subscribers)

        docs = await self._prepare_docs(merged, channel, stats, min_id=min_id)
        if page.channel.title or page.channel.description:
            docs.append(channel_to_doc(page.channel, channel.weight))
            await self.meili.index_channels([{
                "id": channel_to_doc(page.channel, channel.weight)["id"],
                "channel": username,
                "username": username,
                "title": page.channel.title,
                "description": page.channel.description,
                "subscribers": page.channel.subscribers,
                "weight": channel.weight,
                "status": "active",
                "source": channel.source,
                "kind": "channel",
                "url": f"https://t.me/{username}",
            }])
        await self.meili.index_messages(docs)
        stats.indexed += len(docs)

        # snowball discovery
        candidates = [d for d in discovered if d != username]
        stats.discovered = len(candidates)
        stats.new_channels = await self.db.add_channels(candidates, source="snowball", max_channels=self.settings.max_channels)

        max_id = max(all_msgs) if all_msgs else None
        msg_docs = len([d for d in docs if d.get("type") != "channel"])
        await self.db.mark_crawled(username, last_msg_id=max_id, added_msgs=msg_docs, backfilled=True)
        log.info(
            "@%s: pages=%d msgs=%d indexed=%d filtered=%d dup=%d discovered=%d new=%d",
            username, len(pages), len(all_msgs), len(docs), stats.filtered, stats.duplicates,
            stats.discovered, len(stats.new_channels),
        )
        return stats

    # ------------------------------------------------------------------ main loop
    async def run_forever(self, stop: asyncio.Event) -> None:
        await self.meili.wait_until_ready()
        await self.meili.ensure_indexes()
        await self.reload_rules(force=True)
        await self.import_seeds()
        sem = asyncio.Semaphore(max(1, self.settings.crawl_concurrency))

        async def worker(ch: Channel) -> None:
            async with sem:
                try:
                    await self.crawl_channel(ch)
                except Exception:
                    log.exception("Unexpected error crawling @%s", ch.username)
                    await self.db.record_failure(ch.username, self.settings.max_fail_count)

        while not stop.is_set():
            await self.reload_rules()
            batch = await self.db.next_channels_to_crawl(
                limit=max(1, self.settings.crawl_concurrency),
                interval_seconds=self.settings.crawl_interval_minutes * 60,
                error_retry_seconds=self.settings.error_retry_hours * 3600,
            )
            # skip banned (defensive)
            batch = [c for c in batch if c.status != "banned"]
            if not batch:
                await self.db.set_setting("crawler_heartbeat", str(int(time.time())))
                try:
                    await asyncio.wait_for(stop.wait(), timeout=self.settings.crawl_tick_seconds)
                except TimeoutError:
                    pass
                continue
            await asyncio.gather(*(worker(c) for c in batch))


async def main() -> None:
    settings = get_settings()
    logging.basicConfig(level=settings.log_level, format="%(asctime)s %(levelname)s [%(name)s] %(message)s")
    settings.data_dir.mkdir(parents=True, exist_ok=True)
    db = await Database(settings.db_path).connect()
    meili = MeiliClient(settings)
    crawler = Crawler(settings, db, meili)
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop.set)
        except NotImplementedError:
            pass

    tasks = [asyncio.create_task(crawler.run_forever(stop), name="crawler")]
    listener = None
    if settings.group_listener_active:
        from app.group_listener import GroupListener

        listener = GroupListener(settings, db, meili, crawler.spam)
        tasks.append(asyncio.create_task(listener.run(stop), name="group_listener"))
    elif settings.enable_group_listener:
        log.warning("ENABLE_GROUP_LISTENER=true but TG_API_ID/TG_API_HASH missing -> listener disabled")

    log.info("Crawler started (group listener: %s)", "on" if listener else "off")
    await stop.wait()
    for t in tasks:
        t.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)
    await crawler.fetcher.close()
    await meili.close()
    await db.close()
    log.info("Crawler stopped")


if __name__ == "__main__":
    asyncio.run(main())

