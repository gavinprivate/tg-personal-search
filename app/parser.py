"""Parser for Telegram public channel web previews (https://t.me/s/<username>)."""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime
from urllib.parse import parse_qs, unquote, urlparse

from bs4 import BeautifulSoup, Tag

from app.filters import classify_media

# Usernames that are Telegram service paths, not channels.
RESERVED_USERNAMES = {
    "s", "c", "joinchat", "addstickers", "addemoji", "addtheme", "addlist", "proxy", "socks",
    "share", "iv", "boost", "bg", "setlanguage", "login", "confirmphone", "msg", "contact",
    "invoice", "giftcode", "m", "k", "a", "z", "web", "faq", "apps", "tour", "blog", "privacy",
    "terms", "dl", "auth", "wallet", "premium", "stars", "ton", "nft", "username", "telegraph",
    "addtopic", "export", "spambot", "telegram", "botfather",
}
# "telegram" and "botfather" are real accounts but noisy as snowball targets; keep telegram allowed.
RESERVED_USERNAMES -= {"telegram"}

USERNAME_RE = re.compile(r"^[a-z][a-z0-9_]{3,31}$")
TME_LINK_RE = re.compile(
    r"(?<![A-Za-z0-9_.-])(?:https?://)?(?:www\.)?(?:t\.me|telegram\.me|telegram\.dog)/(?:s/)?(@?[A-Za-z][A-Za-z0-9_]{3,31})(?![A-Za-z0-9_])",
    re.IGNORECASE,
)
AT_MENTION_RE = re.compile(r"(?<![A-Za-z0-9_@/])@([A-Za-z][A-Za-z0-9_]{3,31})\b")
URL_RE = re.compile(r"https?://[^\s<>\"']+", re.IGNORECASE)


@dataclass
class ChannelInfo:
    username: str
    title: str = ""
    description: str = ""
    subscribers: int = 0
    kind: str = "channel"  # channel | group | unknown


@dataclass
class ParsedMessage:
    channel: str
    msg_id: int
    text: str
    timestamp: str | None
    date_ts: int
    media_type: str
    urls: list[str] = field(default_factory=list)
    msg_url: str = ""
    file_name: str = ""
    file_size: str = ""
    link_title: str = ""
    forwarded_from: str = ""
    discovered: list[str] = field(default_factory=list)


@dataclass
class ParsedPage:
    channel: ChannelInfo
    messages: list[ParsedMessage]
    prev_before: int | None  # cursor for older messages (?before=)
    discovered: list[str]
    is_preview: bool = True


def _soup(html: str) -> BeautifulSoup:
    return BeautifulSoup(html, "lxml")


def _text_of(node: Tag | None) -> str:
    if node is None:
        return ""
    for br in node.find_all("br"):
        br.replace_with("\n")
    text = node.get_text("", strip=False)
    text = text.replace("\xa0", " ")
    text = re.sub(r"[ \t]+", " ", text)
    text = re.sub(r"\n\s*\n+", "\n\n", text)
    return text.strip()


def parse_count(value: str) -> int:
    """Parse '9.68M', '10.4K', '91 630', '1,234'."""
    if not value:
        return 0
    s = value.strip().replace("\xa0", "").replace(" ", "").replace(",", "")
    m = re.match(r"^([\d.]+)\s*([KMB]?)$", s, re.IGNORECASE)
    if not m:
        digits = re.sub(r"\D", "", s)
        return int(digits) if digits else 0
    num = float(m.group(1))
    mult = {"": 1, "K": 1_000, "M": 1_000_000, "B": 1_000_000_000}[m.group(2).upper()]
    return int(num * mult)


def is_valid_channel_username(username: str, discover_bots: bool = False) -> bool:
    u = username.lower().lstrip("@")
    if not USERNAME_RE.match(u):
        return False
    if u in RESERVED_USERNAMES:
        return False
    if u.startswith("+"):
        return False
    if not discover_bots and u.endswith("bot"):
        return False
    return True


def normalize_tme_url(url: str) -> str:
    """Unwrap redirect URLs and normalise telegram.me -> t.me."""
    if not url:
        return ""
    if url.startswith("//"):
        url = "https:" + url
    parsed = urlparse(url)
    host = parsed.netloc.lower()
    # DDG redirect: //duckduckgo.com/l/?uddg=<encoded>
    if "duckduckgo.com" in host and parsed.path.startswith("/l/"):
        target = parse_qs(parsed.query).get("uddg", [""])[0]
        if target:
            return normalize_tme_url(unquote(target))
    # Google redirect: /url?q=
    if "google." in host and parsed.path == "/url":
        target = parse_qs(parsed.query).get("q", [""])[0]
        if target:
            return normalize_tme_url(unquote(target))
    return url


def extract_tme_usernames(
    html_or_text: str, links: list[str] | None = None, discover_bots: bool = False, include_mentions: bool = True
) -> list[str]:
    """Extract candidate public channel usernames from text and anchor hrefs."""
    found: list[str] = []
    seen: set[str] = set()

    def add(u: str) -> None:
        u = u.lower().lstrip("@")
        if u not in seen and is_valid_channel_username(u, discover_bots):
            seen.add(u)
            found.append(u)

    sources = [html_or_text or ""]
    for link in links or []:
        sources.append(normalize_tme_url(link))
    for src in sources:
        for m in TME_LINK_RE.finditer(src):
            raw = m.group(1)
            # skip private invite links like t.me/+xxxx or t.me/joinchat/... (joinchat reserved)
            add(raw)
        if include_mentions:
            for m in AT_MENTION_RE.finditer(src):
                add(m.group(1))
    return found


def parse_channel_info(soup: BeautifulSoup, fallback_username: str = "") -> ChannelInfo:
    info = ChannelInfo(username=fallback_username.lower())
    uname_node = soup.select_one(".tgme_channel_info_header_username a") or soup.select_one(".tgme_header_title")
    if uname_node is not None:
        txt = uname_node.get_text(strip=True)
        if txt.startswith("@"):
            info.username = txt[1:].lower()
    if not info.username:
        post = soup.select_one(".tgme_widget_message[data-post]")
        if post is not None:
            info.username = str(post.get("data-post", "")).split("/")[0].lower()
    title_node = soup.select_one(".tgme_channel_info_header_title") or soup.select_one(".tgme_header_title span")
    info.title = _text_of(title_node) if title_node else ""
    desc_node = soup.select_one(".tgme_channel_info_description")
    info.description = _text_of(desc_node) if desc_node else ""
    for counter in soup.select(".tgme_channel_info_counter"):
        ctype = counter.select_one(".counter_type")
        cval = counter.select_one(".counter_value")
        if ctype and cval and ctype.get_text(strip=True).lower() in {"subscribers", "members", "subscriber"}:
            info.subscribers = parse_count(cval.get_text(strip=True))
            info.kind = "group" if "member" in ctype.get_text(strip=True).lower() else "channel"
    if not info.title:
        og = soup.select_one('meta[property="og:title"]')
        if og is not None:
            info.title = str(og.get("content", "")).strip()
    return info


def _parse_ts(dt: str | None) -> int:
    if not dt:
        return 0
    try:
        return int(datetime.fromisoformat(dt).timestamp())
    except ValueError:
        return 0


def parse_message(node: Tag, channel_username: str, discover_bots: bool = False) -> ParsedMessage | None:
    post = str(node.get("data-post", ""))
    if "/" not in post:
        return None
    uname, _, mid = post.rpartition("/")
    if not mid.isdigit():
        return None
    channel = (uname or channel_username).lower()
    msg_id = int(mid)

    text_node = node.select_one(".tgme_widget_message_text.js-message_text")
    if text_node is None:
        # some layouts omit js-message_text
        candidates = [t for t in node.select(".tgme_widget_message_text") if "js-message_reply_text" not in (t.get("class") or [])]
        text_node = candidates[0] if candidates else None
    text = _text_of(text_node)

    urls: list[str] = []
    hrefs: list[str] = []
    if text_node is not None:
        for a in text_node.find_all("a", href=True):
            href = normalize_tme_url(str(a["href"]))
            hrefs.append(href)
            if href.startswith("http") and href not in urls:
                urls.append(href)
    for u in URL_RE.findall(text):
        u = u.rstrip(").,;!?»\"'")
        if u not in urls:
            urls.append(u)

    has_document = node.select_one(".tgme_widget_message_document_wrap, .tgme_widget_message_document") is not None
    has_video = node.select_one(
        ".tgme_widget_message_video_player, .tgme_widget_message_video_wrap, .tgme_widget_message_roundvideo_player"
    ) is not None
    has_photo = node.select_one(".tgme_widget_message_photo_wrap") is not None
    has_audio = node.select_one(".tgme_widget_message_voice_player, .tgme_widget_message_audio_player") is not None
    preview = node.select_one("a.tgme_widget_message_link_preview")
    has_preview = preview is not None

    file_name = file_size = ""
    if has_document:
        file_name = _text_of(node.select_one(".tgme_widget_message_document_title"))
        file_size = _text_of(node.select_one(".tgme_widget_message_document_extra"))
    elif has_audio:
        file_name = _text_of(node.select_one(".tgme_widget_message_document_title, .tgme_widget_message_audio_title"))

    link_title = ""
    if preview is not None:
        link_title = " ".join(
            p for p in (
                _text_of(preview.select_one(".link_preview_title")),
                _text_of(preview.select_one(".link_preview_description")),
            ) if p
        )
        phref = normalize_tme_url(str(preview.get("href", "")))
        if phref.startswith("http"):
            hrefs.append(phref)
            if phref not in urls:
                urls.append(phref)

    forwarded_from = _text_of(node.select_one(".tgme_widget_message_forwarded_from_name"))

    time_node = node.select_one(".tgme_widget_message_date time[datetime]") or node.select_one("time[datetime]")
    timestamp = str(time_node.get("datetime")) if time_node is not None else None

    date_node = node.select_one("a.tgme_widget_message_date[href]")
    msg_url = normalize_tme_url(str(date_node["href"])) if date_node is not None else f"https://t.me/{channel}/{msg_id}"

    media_type = classify_media(
        has_document=has_document or has_audio,
        has_video=has_video,
        has_photo=has_photo,
        has_link_preview=has_preview,
        urls=urls,
    )

    discovered = extract_tme_usernames(text, hrefs, discover_bots=discover_bots)
    discovered = [d for d in discovered if d != channel]

    return ParsedMessage(
        channel=channel,
        msg_id=msg_id,
        text=text,
        timestamp=timestamp,
        date_ts=_parse_ts(timestamp),
        media_type=media_type,
        urls=urls,
        msg_url=msg_url,
        file_name=file_name,
        file_size=file_size,
        link_title=link_title,
        forwarded_from=forwarded_from,
        discovered=discovered,
    )


def parse_channel_page(html: str, username: str = "", discover_bots: bool = False) -> ParsedPage:
    soup = _soup(html)
    info = parse_channel_info(soup, username)
    channel = info.username or username.lower()
    messages: list[ParsedMessage] = []
    for wrap in soup.select(".tgme_widget_message_wrap"):
        node = wrap.select_one(".tgme_widget_message[data-post]")
        if node is None:
            continue
        if node.select_one(".tgme_widget_message_service"):
            continue
        msg = parse_message(node, channel, discover_bots=discover_bots)
        if msg is not None:
            messages.append(msg)
    messages.sort(key=lambda m: m.msg_id)

    prev_before: int | None = None
    more = soup.select_one("a.tme_messages_more[data-before]")
    if more is not None and str(more.get("data-before", "")).isdigit():
        prev_before = int(str(more["data-before"]))
    elif messages:
        # fallback: link rel=prev
        prev = soup.select_one('link[rel="prev"]')
        if prev is not None:
            q = parse_qs(urlparse(str(prev.get("href", ""))).query).get("before", [""])[0]
            if q.isdigit():
                prev_before = int(q)

    discovered: list[str] = []
    seen: set[str] = set()
    for m in messages:
        for d in m.discovered:
            if d not in seen and d != channel:
                seen.add(d)
                discovered.append(d)
    if info.description:
        desc_links = [str(a["href"]) for a in desc_node_links(soup)]
        for d in extract_tme_usernames(info.description, desc_links, discover_bots=discover_bots):
            if d not in seen and d != channel:
                seen.add(d)
                discovered.append(d)

    is_preview = soup.select_one(".tgme_widget_message_wrap, .tgme_channel_history, .tgme_channel_info") is not None
    return ParsedPage(info, messages, prev_before, discovered, is_preview=is_preview)


def desc_node_links(soup: BeautifulSoup) -> list[Tag]:
    desc = soup.select_one(".tgme_channel_info_description")
    if desc is None:
        return []
    return [a for a in desc.find_all("a", href=True)]


def parse_profile_page(html: str, username: str = "") -> ChannelInfo:
    """Parse a non-preview profile page (https://t.me/<username>) — used to detect groups/users."""
    soup = _soup(html)
    info = ChannelInfo(username=username.lower(), kind="unknown")
    title = soup.select_one(".tgme_page_title")
    if title is not None:
        info.title = _text_of(title)
    desc = soup.select_one(".tgme_page_description")
    if desc is not None:
        info.description = _text_of(desc)
    extra = soup.select_one(".tgme_page_extra")
    if extra is not None:
        txt = extra.get_text(" ", strip=True).lower()
        info.subscribers = parse_count(txt.split(",")[0].replace("members", "").replace("subscribers", "").strip())
        if "member" in txt:
            info.kind = "group"
        elif "subscriber" in txt:
            info.kind = "channel"
        elif "@" in txt:
            info.kind = "user"
    return info
