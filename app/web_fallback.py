"""Web fallback search: query public search engines for 'site:t.me <query>'.

Primary engine: DuckDuckGo HTML (https://html.duckduckgo.com/html/).
If DDG answers with its anti-bot challenge (HTTP 202 / "anomaly" page) or no results,
optionally fall back to Bing HTML results. Discovered t.me/<username> channels can be
fed back into the local crawler queue.
"""
from __future__ import annotations

import base64
import logging
import re
from dataclasses import dataclass, field
from urllib.parse import parse_qs, unquote, urlparse

import httpx
from bs4 import BeautifulSoup

from app.config import Settings
from app.parser import (
    extract_tme_usernames,
    is_valid_channel_username,
    normalize_tme_url,
)

log = logging.getLogger(__name__)

DDG_HTML = "https://html.duckduckgo.com/html/"
BING_HTML = "https://www.bing.com/search"

_TME_PATH_RE = re.compile(
    r"^https?://(?:www\.)?(?:t\.me|telegram\.me)/(s/)?(\+?[A-Za-z0-9_]+)(?:/(\d+))?", re.IGNORECASE
)


@dataclass
class WebResult:
    title: str
    url: str
    snippet: str = ""
    username: str = ""
    engine: str = ""


@dataclass
class WebSearchResponse:
    results: list[WebResult] = field(default_factory=list)
    discovered: list[str] = field(default_factory=list)
    engine: str = ""
    error: str = ""


def canonical_tme(url: str) -> tuple[str, str] | None:
    """Return (canonical_url, username) for a t.me link, or None if not a usable public link."""
    url = normalize_tme_url(url.strip())
    if url.startswith("//"):
        url = "https:" + url
    m = _TME_PATH_RE.match(url)
    if not m:
        return None
    name = m.group(2)
    if name.startswith("+") or name.lower() in {"c", "joinchat"}:
        return None
    if not is_valid_channel_username(name, discover_bots=True):
        return None
    path = name if not m.group(3) else f"{name}/{m.group(3)}"
    return f"https://t.me/{path}", name.lower()


def parse_ddg_html(html: str) -> list[WebResult]:
    soup = BeautifulSoup(html, "lxml")
    out: list[WebResult] = []
    for res in soup.select("div.result, div.web-result"):
        a = res.select_one("a.result__a")
        if a is None:
            continue
        classes = " ".join(res.get("class") or [])
        if "result--ad" in classes or res.select_one(".badge--ad"):
            continue
        canon = canonical_tme(str(a.get("href", "")))
        if not canon:
            continue
        snippet_node = res.select_one(".result__snippet")
        out.append(
            WebResult(
                title=a.get_text(" ", strip=True),
                url=canon[0],
                snippet=snippet_node.get_text(" ", strip=True) if snippet_node else "",
                username=canon[1],
                engine="duckduckgo",
            )
        )
    return out


def _decode_bing_redirect(href: str) -> str:
    parsed = urlparse(href)
    if "bing.com" in parsed.netloc and parsed.path.startswith("/ck/"):
        u = parse_qs(parsed.query).get("u", [""])[0]
        if u.startswith("a1"):
            payload = u[2:]
            payload += "=" * (-len(payload) % 4)
            try:
                return base64.urlsafe_b64decode(payload).decode("utf-8", "ignore")
            except Exception:  # noqa: BLE001
                return href
        return unquote(u) or href
    return href


def parse_bing_html(html: str) -> list[WebResult]:
    soup = BeautifulSoup(html, "lxml")
    out: list[WebResult] = []
    for li in soup.select("li.b_algo"):
        a = li.select_one("h2 a[href]")
        if a is None:
            continue
        href = _decode_bing_redirect(str(a["href"]))
        canon = canonical_tme(href)
        if not canon:
            cite = li.select_one("cite")
            if cite is not None:
                canon = canonical_tme("https://" + cite.get_text("", strip=True).replace(" › ", "/").lstrip("/"))
        if not canon:
            continue
        p = li.select_one(".b_caption p, p")
        out.append(
            WebResult(
                title=a.get_text(" ", strip=True),
                url=canon[0],
                snippet=p.get_text(" ", strip=True) if p else "",
                username=canon[1],
                engine="bing",
            )
        )
    return out


def is_ddg_challenge(status: int, html: str) -> bool:
    return status == 202 or "anomaly-modal" in html or "anomaly.js" in html


class WebFallback:
    def __init__(self, settings: Settings, client: httpx.AsyncClient | None = None, use_bing: bool = True):
        self.settings = settings
        self.use_bing = use_bing
        self.client = client or httpx.AsyncClient(
            headers={
                "User-Agent": settings.user_agent,
                "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
                "Accept": "text/html,application/xhtml+xml",
            },
            timeout=settings.http_timeout_seconds,
            follow_redirects=True,
        )
        self._owns = client is None

    async def close(self) -> None:
        if self._owns:
            await self.client.aclose()

    async def _ddg(self, query: str) -> tuple[list[WebResult], str]:
        try:
            resp = await self.client.post(DDG_HTML, data={"q": f"site:t.me {query}", "kl": "wt-wt"})
        except httpx.HTTPError as exc:
            return [], f"duckduckgo: {exc.__class__.__name__}"
        if is_ddg_challenge(resp.status_code, resp.text):
            return [], "duckduckgo: anti-bot challenge"
        if resp.status_code != 200:
            return [], f"duckduckgo: HTTP {resp.status_code}"
        return parse_ddg_html(resp.text), ""

    async def _bing(self, query: str) -> tuple[list[WebResult], str]:
        try:
            resp = await self.client.get(BING_HTML, params={"q": f"site:t.me {query}", "count": "20"})
        except httpx.HTTPError as exc:
            return [], f"bing: {exc.__class__.__name__}"
        if resp.status_code != 200:
            return [], f"bing: HTTP {resp.status_code}"
        return parse_bing_html(resp.text), ""

    async def search(self, query: str, limit: int = 10) -> WebSearchResponse:
        query = query.strip()
        if not query:
            return WebSearchResponse(error="empty query")
        results, err = await self._ddg(query)
        engine = "duckduckgo"
        errors = [err] if err else []
        if not results and self.use_bing:
            bing_results, err2 = await self._bing(query)
            if bing_results:
                results = bing_results
                engine = "bing"
            elif err2:
                errors.append(err2)
        seen: set[str] = set()
        uniq: list[WebResult] = []
        for r in results:
            key = r.url.lower()
            if key in seen:
                continue
            seen.add(key)
            uniq.append(r)
        discovered: list[str] = []
        for r in uniq:
            for u in extract_tme_usernames(r.url, discover_bots=False, include_mentions=False):
                if u not in discovered:
                    discovered.append(u)
        return WebSearchResponse(
            results=uniq[:limit],
            discovered=discovered,
            engine=engine if uniq else "",
            error="; ".join(errors) if not uniq else "",
        )

