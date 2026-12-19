"""Private SOSO-style Telegram search bot (aiogram 3).

Run as: python -m app.bot
"""
from __future__ import annotations

import asyncio
import html
import json
from urllib.parse import quote_plus
import logging
import math
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

from aiogram import BaseMiddleware, Bot, Dispatcher, F, Router
from aiogram.client.default import DefaultBotProperties
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.enums import ParseMode
from aiogram.filters import Command, CommandObject, CommandStart
from aiogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
    TelegramObject,
)

from app.config import Settings, get_settings
from app.classifier import CATEGORIES, normalize_category
from app.crawler import extract_username
from app.db import CHANNEL_LIST_FILTERS, Channel, Database
from app.search import TYPE_ICONS, MeiliClient, SearchError

log = logging.getLogger("bot")

TABS: list[tuple[str, str]] = [("all", "全部"), ("channel", "频道"), ("file", "文件"), ("video", "视频"), ("link", "链接")]
TAB_KEYS = {k for k, _ in TABS}
MAX_QUERY_LEN = 100
CHANNELS_PAGE_SIZE = 10

HELP_TEXT = """<b>🔎 个人 TG 搜索机器人</b>（仅你可用，无广告）

直接发送关键词即可搜索。

<b>管理命令</b>
/add &lt;@频道 或 t.me 链接&gt; [权重] — 添加种子频道并优先抓取，可一次多个
/add &lt;@频道&gt; &lt;分类&gt; — 添加频道并手动指定分类
/boost &lt;@频道&gt; &lt;权重&gt; — 调整频道权重（默认 1.0，越大越靠前）
/ban &lt;关键词&gt; 或 /ban re:&lt;正则&gt; — 加入广告屏蔽词
/unban &lt;关键词&gt; — 移除屏蔽词
/bans — 查看自定义屏蔽词
/ban_channel &lt;@频道&gt; — 屏蔽吵闹频道并删除其已索引消息
/unban_channel &lt;@频道&gt; — 解除频道屏蔽
/stats — 查看索引频道数、消息数、队列状态
/channels [已抓取|排队中|已拉黑|全部] [分类] [关键词] — 查看已收录与排队中的频道（可按分类筛选、翻页）
/tag &lt;@频道&gt; &lt;分类&gt; — 手动设置频道分类（技术/新闻/资源/成人/其他 或自定义名称）
/help — 显示本帮助

结果下方按钮：类型筛选 · 翻页 · 🌐 全网补搜"""


# ------------------------------------------------------------------ formatting

def esc(text: Any) -> str:
    return html.escape(str(text if text is not None else ""), quote=True)


def _clean_snippet(text: str) -> str:
    text = (text or "").replace("\n", " ")
    return re.sub(r"\s+", " ", text).strip()


def truncate(text: str, limit: int) -> str:
    text = _clean_snippet(text)
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def highlight(text: str, query: str) -> str:
    """HTML-escape text and wrap query terms in <b>."""
    escaped = esc(text)
    terms = [t for t in re.split(r"\s+", query.strip()) if t]
    if query.strip() and query.strip() not in terms:
        terms.append(query.strip())
    terms = sorted({t for t in terms if t}, key=len, reverse=True)
    if not terms:
        return escaped
    pattern = re.compile("|".join(re.escape(esc(t)) for t in terms), re.IGNORECASE)
    return pattern.sub(lambda m: f"<b>{m.group(0)}</b>", escaped)


def format_hit(hit: dict[str, Any], query: str, index: int | None = None) -> str:
    htype = hit.get("type", "text")
    icon = TYPE_ICONS.get(htype, "💬")
    url = hit.get("url") or f"https://t.me/{hit.get('channel', '')}"
    prefix = f"{index}. " if index is not None else ""
    if htype == "channel":
        title = hit.get("title") or hit.get("channel_title") or hit.get("channel", "")
        subs = hit.get("subscribers") or 0
        line = f'{prefix}{icon} <a href="{esc(url)}">{highlight(truncate(title, 60), query)}</a>'
        meta = f"@{esc(hit.get('channel', ''))}"
        if subs:
            meta += f" · {format_count(int(subs))} 订阅"
        desc = truncate(hit.get("text", ""), 70)
        out = f"{line}\n    <i>{meta}</i>"
        if desc:
            out += f"\n    {highlight(desc, query)}"
        return out

    if htype == "file" and hit.get("title"):
        main = hit["title"]
        if hit.get("file_size"):
            main = f"{main} ({hit['file_size']})"
    else:
        main = hit.get("text") or hit.get("link_title") or hit.get("title") or "(无文字)"
    channel_title = hit.get("channel_title") or hit.get("channel", "")
    date = hit.get("date") or ""
    line = f'{prefix}{icon} <a href="{esc(url)}">{highlight(truncate(main, 80), query)}</a>'
    meta = f"📢 {esc(truncate(channel_title, 30))}"
    if date:
        meta += f" · 🕒 {esc(date)}"
    return f"{line}\n    <i>{meta}</i>"


def format_count(n: int) -> str:
    if n >= 1_000_000:
        return f"{n / 1_000_000:.1f}M"
    if n >= 1_000:
        return f"{n / 1_000:.1f}K"
    return str(n)


def total_pages(total: int, page_size: int) -> int:
    return max(1, math.ceil(total / max(1, page_size)))


def format_results(
    query: str, hits: list[dict[str, Any]], total: int, page: int, page_size: int, tab: str = "all"
) -> str:
    pages = total_pages(total, page_size)
    tab_label = dict(TABS).get(tab, "全部")
    header = f"🔎 <b>{esc(query)}</b> · 共 <b>{total}</b> 条 · 第 {page}/{pages} 页 · {tab_label}"
    if not hits:
        body = "\n\n😔 本地索引没有找到相关结果。\n可以点击下方 <b>🌐 全网补搜</b>，用搜索引擎查 site:t.me，并把发现的频道加入本地爬虫队列。"
        return header + body
    start = (page - 1) * page_size
    lines = [format_hit(h, query, start + i + 1) for i, h in enumerate(hits)]
    text = header + "\n\n" + "\n\n".join(lines)
    if total < 3:
        text += "\n\n💡 结果较少，可试试 <b>🌐 全网补搜</b>。"
    return text[:4096]


def format_web_results(query: str, results: list[Any], engine: str, added: list[str], error: str = "") -> str:
    header = f"🌐 <b>全网补搜</b> · <b>{esc(query)}</b>"
    if not results:
        msg = header + "\n\n😔 没有拿到全网结果。"
        if error:
            msg += f"\n原因：<code>{esc(error)}</code>"
        q = quote_plus("site:t.me " + query)
        msg += f'\n\n可手动打开：<a href="https://duckduckgo.com/?q={q}">DuckDuckGo</a> · '
        msg += f'<a href="https://www.google.com/search?q={q}">Google</a>'
        return msg
    lines = []
    for i, r in enumerate(results, 1):
        icon = "📢" if r.url.rstrip("/").count("/") <= 3 else "💬"
        lines.append(f'{i}. {icon} <a href="{esc(r.url)}">{highlight(truncate(r.title or r.url, 70), query)}</a>')
        if r.snippet:
            lines.append(f"    {highlight(truncate(r.snippet, 90), query)}")
    footer = f"\n\n来源：{esc(engine)}"
    if added:
        footer += f" · 已将 {len(added)} 个新频道加入本地爬虫队列"
    return (header + "\n\n" + "\n".join(lines) + footer)[:4096]


# ------------------------------------------------------------------ callback data

@dataclass(frozen=True)
class Callback:
    action: str  # p (page/tab) | w (web fallback) | n (noop)
    sid: str = ""
    page: int = 1
    tab: str = "all"


def encode_cb(action: str, sid: str = "", page: int = 1, tab: str = "all") -> str:
    if action == "n":
        data = "n"
    elif action == "w":
        data = f"w:{sid}"
    else:
        data = f"p:{sid}:{page}:{tab}"
    if len(data.encode()) > 64:
        raise ValueError("callback data too long")
    return data


def decode_cb(data: str) -> Callback | None:
    if not data:
        return None
    parts = data.split(":")
    if parts[0] == "n":
        return Callback("n")
    if parts[0] == "w" and len(parts) == 2 and parts[1]:
        return Callback("w", sid=parts[1])
    if parts[0] == "p" and len(parts) == 4:
        try:
            page = max(1, int(parts[2]))
        except ValueError:
            return None
        tab = parts[3] if parts[3] in TAB_KEYS else "all"
        return Callback("p", sid=parts[1], page=page, tab=tab)
    return None


def build_keyboard(sid: str, page: int, pages: int, tab: str) -> InlineKeyboardMarkup:
    row1 = []
    for key, label in TABS:
        text = f"· {label} ·" if key == tab else label
        row1.append(InlineKeyboardButton(text=text, callback_data=encode_cb("p", sid, 1, key)))
    prev_page = page - 1 if page > 1 else page
    next_page = page + 1 if page < pages else page
    row2 = [
        InlineKeyboardButton(text="⬅️ 上一页", callback_data=encode_cb("p", sid, prev_page, tab) if page > 1 else "n"),
        InlineKeyboardButton(text=f"{page}/{pages}", callback_data="n"),
        InlineKeyboardButton(text="下一页 ➡️", callback_data=encode_cb("p", sid, next_page, tab) if page < pages else "n"),
    ]
    row3 = [InlineKeyboardButton(text="🌐 全网补搜 (site:t.me)", callback_data=encode_cb("w", sid))]
    return InlineKeyboardMarkup(inline_keyboard=[row1, row2, row3])



# ------------------------------------------------------------------ /channels

CHANNEL_TABS: list[tuple[str, str]] = [("crawled", "已抓取"), ("queued", "排队中"), ("banned", "已拉黑"), ("all", "全部")]
CHANNEL_TAB_KEYS = {k for k, _ in CHANNEL_TABS}
CHANNEL_MODE_ALIASES: dict[str, str] = {
    "crawled": "crawled", "已抓取": "crawled", "已抓": "crawled",
    "queued": "queued", "queue": "queued", "待抓": "queued", "待抓取": "queued", "排队": "queued", "排队中": "queued",
    "banned": "banned", "ban": "banned", "拉黑": "banned", "已拉黑": "banned", "屏蔽": "banned",
    "all": "all", "全部": "all",
}
SOURCE_LABELS = {"seed": "种子", "snowball": "雪球", "web": "全网"}
STATUS_LABELS = {"active": "正常", "private": "无预览", "banned": "已拉黑", "error": "异常"}
CHANNEL_STATE_PREFIX = "channels:"
ALL_CATEGORIES = "*"  # category code/value meaning "no category filter"
CATEGORY_CODES = {ALL_CATEGORIES: ALL_CATEGORIES, "技术": "t", "新闻": "n", "资源": "r", "成人": "x", "其他": "o"}
CODE_CATEGORIES = {v: k for k, v in CATEGORY_CODES.items()}
CUSTOM_CATEGORY_PREFIX = "c"  # custom categories travel as "c<hex utf-8>"
MAX_CUSTOM_CATEGORY_BYTES = 20


def category_code(category: str) -> str:
    category = category or ALL_CATEGORIES
    if category in CATEGORY_CODES:
        return CATEGORY_CODES[category]
    raw = category.encode()
    if len(raw) > MAX_CUSTOM_CATEGORY_BYTES:
        raw = category[:8].encode()
    return CUSTOM_CATEGORY_PREFIX + raw.hex()


def category_from_code(code: str) -> str:
    if code in CODE_CATEGORIES:
        return CODE_CATEGORIES[code]
    if code.startswith(CUSTOM_CATEGORY_PREFIX) and len(code) > 1:
        try:
            return bytes.fromhex(code[1:]).decode() or ALL_CATEGORIES
        except (ValueError, UnicodeDecodeError):
            return ALL_CATEGORIES
    return ALL_CATEGORIES


def parse_channels_args(args: str | None) -> tuple[str, str, str]:
    """Parse '/channels [mode] [category] [keyword]' -> (mode, category, keyword). Defaults: crawled, all categories."""
    tokens = (args or "").split()
    mode = "crawled"
    if tokens and tokens[0].lower() in CHANNEL_MODE_ALIASES:
        mode = CHANNEL_MODE_ALIASES[tokens.pop(0).lower()]
    category = ALL_CATEGORIES
    if tokens and tokens[0].lstrip("#") in CATEGORIES:
        category = tokens.pop(0).lstrip("#")
    keyword = " ".join(tokens).strip().lstrip("@")[:MAX_QUERY_LEN]
    return mode, category, keyword


def channel_category(ch: Channel) -> str:
    return ch.category or "其他"


def format_channel_line(index: int, ch: Channel, mode: str) -> str:
    parts = [
        f'{index}. <a href="https://t.me/{esc(ch.username)}">@{esc(ch.username)}</a>',
        f"[{esc(channel_category(ch))}]",
    ]
    title = truncate(ch.title, 24)
    if title and title.lower() != ch.username.lower():
        parts.append(esc(title))
    meta = []
    if ch.msg_count:
        meta.append(f"{ch.msg_count} 条")
    if ch.subscribers:
        meta.append(f"{format_count(int(ch.subscribers))} 订阅")
    meta.append(SOURCE_LABELS.get(ch.source, esc(ch.source)))
    if mode in ("all", "banned") and ch.status != "active":
        meta.append(STATUS_LABELS.get(ch.status, esc(ch.status)))
    elif mode == "all":
        meta.append("已抓取" if ch.msg_count else "排队中")
    if ch.category_manual:
        meta.append("手动分类")
    return " ".join(parts) + "\n    <i>" + " · ".join(meta) + "</i>"


def format_channels(
    channels: list[Channel],
    total: int,
    page: int,
    pages: int,
    mode: str,
    category: str = ALL_CATEGORIES,
    keyword: str = "",
) -> str:
    label = dict(CHANNEL_TABS).get(mode, "已抓取")
    cat_label = "全部分类" if category == ALL_CATEGORIES else category
    header = f"📡 <b>频道列表 · {label} · {esc(cat_label)}</b> · 共 <b>{total}</b> 个 · 第 {page}/{pages} 页"
    if keyword:
        header += f"\n🔍 筛选：<code>{esc(keyword)}</code>"
    if not channels:
        return header + "\n\n（这里暂时没有频道）"
    start = (page - 1) * CHANNELS_PAGE_SIZE
    lines = [format_channel_line(start + i + 1, ch, mode) for i, ch in enumerate(channels)]
    return (header + "\n\n" + "\n".join(lines))[:4096]


def encode_channels_cb(mode: str, category: str, page: int, sid: str = "") -> str:
    data = f"ch:{mode}:{category_code(category)}:{page}" + (f":{sid}" if sid else "")
    if len(data.encode()) > 64:
        raise ValueError("callback data too long")
    return data


def decode_channels_cb(data: str) -> tuple[str, str, int, str] | None:
    """Decode 'ch:<mode>:<cat_code>:<page>[:<sid>]' -> (mode, category, page, sid)."""
    parts = (data or "").split(":")
    if parts[0] != "ch" or len(parts) not in (4, 5):
        return None
    mode = parts[1] if parts[1] in CHANNEL_TAB_KEYS else "crawled"
    try:
        page = max(1, int(parts[3]))
    except ValueError:
        return None
    return mode, category_from_code(parts[2]), page, parts[4] if len(parts) == 5 else ""


def encode_channel_state(keyword: str = "") -> str:
    return CHANNEL_STATE_PREFIX + json.dumps({"kw": keyword}, ensure_ascii=False)


def decode_channel_state(stored: str | None) -> str | None:
    """Return the stored keyword, or None if the session is missing/not a /channels state."""
    if stored is None or not stored.startswith(CHANNEL_STATE_PREFIX):
        return None
    try:
        obj = json.loads(stored[len(CHANNEL_STATE_PREFIX):])
    except ValueError:
        return None
    return str(obj.get("kw", ""))


def build_channels_keyboard(
    mode: str,
    category: str,
    page: int,
    pages: int,
    sid: str = "",
    category_counts: dict[str, int] | None = None,
) -> InlineKeyboardMarkup:
    def mark(text: str, active: bool) -> str:
        return f"· {text} ·" if active else text

    row_modes = [
        InlineKeyboardButton(
            text=mark(label, key == mode),
            callback_data=encode_channels_cb(key, category, 1, sid),
        )
        for key, label in CHANNEL_TABS
    ]
    counts = category_counts or {}

    def cat_btn(cat: str, label: str) -> InlineKeyboardButton:
        if cat != ALL_CATEGORIES and cat in counts:
            label = f"{label} {counts[cat]}"
        return InlineKeyboardButton(text=mark(label, cat == category), callback_data=encode_channels_cb(mode, cat, 1, sid))

    row_cats1 = [cat_btn(ALL_CATEGORIES, "全部分类"), cat_btn("技术", "技术"), cat_btn("新闻", "新闻")]
    row_cats2 = [cat_btn("资源", "资源"), cat_btn("成人", "成人"), cat_btn("其他", "其他")]
    rows = [row_modes, row_cats1, row_cats2]
    custom = [
        c for c in counts
        if c not in CATEGORIES and c != ALL_CATEGORIES and len(c.encode()) <= MAX_CUSTOM_CATEGORY_BYTES
    ]
    if (
        category not in CATEGORIES
        and category != ALL_CATEGORIES
        and category not in custom
        and len(category.encode()) <= MAX_CUSTOM_CATEGORY_BYTES
    ):
        custom.append(category)
    for i in range(0, min(len(custom), 8), 4):
        rows.append([
            InlineKeyboardButton(
                text=mark(f"{truncate(c, 8)} {counts.get(c, 0)}", c == category),
                callback_data=encode_channels_cb(mode, c, 1, sid),
            )
            for c in custom[i : i + 4]
        ])
    prev_cb = encode_channels_cb(mode, category, page - 1, sid) if page > 1 else "n"
    next_cb = encode_channels_cb(mode, category, page + 1, sid) if page < pages else "n"
    rows.append([
        InlineKeyboardButton(text="⬅️ 上一页", callback_data=prev_cb),
        InlineKeyboardButton(text=f"{page}/{pages}", callback_data="n"),
        InlineKeyboardButton(text="下一页 ➡️", callback_data=next_cb),
    ])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def parse_tag_args(args: str | None) -> tuple[str | None, str]:
    """Parse '/tag @channel <category>' -> (username, category)."""
    tokens = (args or "").split()
    if not tokens:
        return None, ""
    uname = extract_username(tokens[0])
    return uname, normalize_category(" ".join(tokens[1:]))


# ------------------------------------------------------------------ middleware

class WhitelistMiddleware(BaseMiddleware):
    """Silently ignore every user not in ALLOWED_USER_IDS."""

    def __init__(self, allowed: list[int]):
        self.allowed = set(allowed)

    async def __call__(
        self,
        handler: Callable[[TelegramObject, dict[str, Any]], Awaitable[Any]],
        event: TelegramObject,
        data: dict[str, Any],
    ) -> Any:
        user = data.get("event_from_user")
        if user is None or user.id not in self.allowed:
            if user is not None:
                log.info("Ignored message from non-whitelisted user %s", user.id)
            return None
        return await handler(event, data)


# ------------------------------------------------------------------ app

class SearchBot:
    def __init__(self, settings: Settings):
        self.settings = settings
        self.db = Database(settings.db_path)
        self.meili = MeiliClient(settings)
        self.web = None
        self.router = Router()
        self._register()

    async def setup(self) -> None:
        await self.db.connect()
        await self.meili.wait_until_ready()
        await self.meili.ensure_indexes()
        if self.settings.web_fallback_enabled:
            from app.web_fallback import WebFallback

            self.web = WebFallback(self.settings)

    async def close(self) -> None:
        if self.web is not None:
            await self.web.close()
        await self.meili.close()
        await self.db.close()

    # -------------------------------------------------- search rendering
    async def render(self, user_id: int, query: str, sid: str | None, page: int, tab: str) -> tuple[str, InlineKeyboardMarkup]:
        if sid is None:
            sid = await self.db.create_session(user_id, query)
        limit = self.settings.search_max_hits
        res = await self.meili.search(query, tab=tab, limit=limit)
        page_size = self.settings.page_size
        pages = total_pages(len(res.hits), page_size)
        page = min(max(1, page), pages)
        hits = res.hits[(page - 1) * page_size : page * page_size]
        text = format_results(query, hits, len(res.hits) if res.total <= limit else res.total, page, page_size, tab)
        return text, build_keyboard(sid, page, pages, tab)

    async def do_web_fallback(self, query: str) -> str:
        if self.web is None:
            return "🌐 全网补搜已在配置中关闭（WEB_FALLBACK_ENABLED=false）。"
        resp = await self.web.search(query, limit=10)
        added: list[str] = []
        if resp.discovered:
            added = await self.db.add_channels(resp.discovered, source="web", max_channels=self.settings.max_channels)
        return format_web_results(query, resp.results, resp.engine, added, resp.error)

    async def render_channels(
        self,
        mode: str,
        page: int,
        category: str = ALL_CATEGORIES,
        keyword: str = "",
        sid: str | None = None,
        user_id: int = 0,
    ) -> tuple[str, InlineKeyboardMarkup]:
        if mode not in CHANNEL_LIST_FILTERS:
            mode = "crawled"
        category = category or ALL_CATEGORIES
        if keyword and sid is None:
            sid = await self.db.create_session(user_id, encode_channel_state(keyword))
        cat_filter = None if category == ALL_CATEGORIES else category
        counts = await self.db.list_category_counts(mode, keyword=keyword)
        total = sum(counts.values()) if cat_filter is None else counts.get(cat_filter, 0)
        pages = total_pages(total, CHANNELS_PAGE_SIZE)
        page = min(max(1, page), pages)
        channels, total = await self.db.list_channels_page(
            mode,
            limit=CHANNELS_PAGE_SIZE,
            offset=(page - 1) * CHANNELS_PAGE_SIZE,
            keyword=keyword,
            category=cat_filter,
        )
        text = format_channels(channels, total, page, pages, mode, category, keyword)
        return text, build_channels_keyboard(mode, category, page, pages, sid or "", counts)

    # -------------------------------------------------- handlers
    def _register(self) -> None:
        r = self.router

        @r.message(CommandStart())
        @r.message(Command("help"))
        async def cmd_help(message: Message) -> None:
            await message.answer(HELP_TEXT, disable_web_page_preview=True)

        @r.message(Command("add"))
        async def cmd_add(message: Message, command: CommandObject) -> None:
            args = (command.args or "").split()
            if not args:
                await message.answer("用法：<code>/add @channel [权重]</code>，可一次添加多个频道")
                return
            weight: float | None = None
            category = ""
            try:
                weight = float(args[-1])
                args = args[:-1]
            except ValueError:
                # '/add @channel <分类>': a trailing non-channel token is treated as a manual category
                if len(args) >= 2 and extract_username(args[-1]) is None:
                    category = normalize_category(args[-1].lstrip("#"))
                    args = args[:-1]
            if not args:
                await message.answer("请提供频道用户名或链接。")
                return
            lines = []
            for token in args:
                uname = extract_username(token)
                if not uname:
                    lines.append(f"❌ 无法识别：{esc(token)}")
                    continue
                is_new = await self.db.add_channel(uname, source="seed", weight=weight)
                ch = await self.db.get_channel(uname)
                if ch and ch.status == "banned":
                    lines.append(f"🚫 @{esc(uname)} 已被屏蔽，先用 /unban_channel 解除")
                    continue
                await self.db.request_crawl(uname)
                w = f"，权重 {weight}" if weight is not None else ""
                if category:
                    await self.db.set_channel_category(uname, category, manual=True)
                    w += f"，分类 [{esc(category)}]"
                lines.append(f"{'✅ 已添加' if is_new else '🔄 已存在，已重新排队'} @{esc(uname)}{w}")
            lines.append("\n⏳ 爬虫会优先抓取这些频道（通常几十秒内）。")
            await message.answer("\n".join(lines))

        @r.message(Command("boost"))
        async def cmd_boost(message: Message, command: CommandObject) -> None:
            args = (command.args or "").split()
            if len(args) != 2:
                await message.answer("用法：<code>/boost @channel 2.0</code>")
                return
            uname = extract_username(args[0])
            try:
                weight = float(args[1])
            except ValueError:
                weight = -1
            if not uname or weight < 0:
                await message.answer("参数不正确。用法：<code>/boost @channel 2.0</code>（权重 ≥ 0）")
                return
            if not await self.db.set_weight(uname, weight):
                await message.answer(f"频道 @{esc(uname)} 不在库中，先用 /add 添加。")
                return
            try:
                await self.meili.update_channel_weight(uname, weight)
            except (SearchError, Exception) as exc:  # noqa: BLE001
                log.warning("weight update in meili failed: %s", exc)
            await message.answer(f"⚖️ @{esc(uname)} 权重已设为 <b>{weight}</b>")

        @r.message(Command("ban"))
        async def cmd_ban(message: Message, command: CommandObject) -> None:
            pattern = (command.args or "").strip()
            if not pattern:
                await message.answer("用法：<code>/ban 关键词</code> 或 <code>/ban re:正则</code>")
                return
            is_regex = pattern.lower().startswith("re:")
            if is_regex:
                pattern = pattern[3:].strip()
                try:
                    re.compile(pattern)
                except re.error as exc:
                    await message.answer(f"正则无效：{esc(exc)}")
                    return
            ok = await self.db.add_ban_rule(pattern, is_regex)
            await message.answer(
                f"{'🚫 已添加屏蔽' if ok else 'ℹ️ 已存在'}：<code>{esc(pattern)}</code>{'（正则）' if is_regex else ''}\n"
                "爬虫会在下一轮自动加载；已入库的历史消息不会自动删除。"
            )

        @r.message(Command("unban"))
        async def cmd_unban(message: Message, command: CommandObject) -> None:
            pattern = (command.args or "").strip()
            if pattern.lower().startswith("re:"):
                pattern = pattern[3:].strip()
            if not pattern:
                await message.answer("用法：<code>/unban 关键词</code>")
                return
            ok = await self.db.remove_ban_rule(pattern)
            await message.answer(f"{'✅ 已移除' if ok else 'ℹ️ 未找到'}：<code>{esc(pattern)}</code>")

        @r.message(Command("bans"))
        async def cmd_bans(message: Message) -> None:
            rules = await self.db.list_ban_rules()
            if not rules:
                await message.answer("暂无自定义屏蔽词。默认规则见 config/default_ban_rules.txt")
                return
            lines = [f"{i}. <code>{esc(p)}</code>{'（正则）' if rx else ''}" for i, (_, p, rx) in enumerate(rules, 1)]
            await message.answer("<b>自定义屏蔽词</b>\n" + "\n".join(lines))

        @r.message(Command("ban_channel"))
        async def cmd_ban_channel(message: Message, command: CommandObject) -> None:
            uname = extract_username((command.args or "").strip().split(" ")[0]) if command.args else None
            if not uname:
                await message.answer("用法：<code>/ban_channel @channel</code>")
                return
            if await self.db.get_channel(uname) is None:
                await self.db.add_channel(uname, source="seed")
            await self.db.set_channel_status(uname, "banned")
            try:
                await self.meili.delete_channel_documents(uname)
            except Exception as exc:  # noqa: BLE001
                log.warning("delete channel docs failed: %s", exc)
            await message.answer(f"🚫 已屏蔽 @{esc(uname)}，并删除其已索引内容。")

        @r.message(Command("unban_channel"))
        async def cmd_unban_channel(message: Message, command: CommandObject) -> None:
            uname = extract_username((command.args or "").strip().split(" ")[0]) if command.args else None
            if not uname:
                await message.answer("用法：<code>/unban_channel @channel</code>")
                return
            ch = await self.db.get_channel(uname)
            if ch is None or ch.status != "banned":
                await message.answer(f"@{esc(uname)} 未被屏蔽。")
                return
            await self.db.set_channel_status(uname, "active")
            await self.db.request_crawl(uname)
            await message.answer(f"✅ 已解除屏蔽 @{esc(uname)}，将重新抓取。")

        @r.message(Command("stats"))
        async def cmd_stats(message: Message) -> None:
            statuses = await self.db.channel_status_counts()
            sources = await self.db.channel_source_counts()
            pending = await self.db.pending_count()
            msgs = await self.meili.count_documents(self.settings.meili_messages_index)
            chans = await self.meili.count_documents(self.settings.meili_channels_index)
            hashes = await self.db.count_hashes()
            bans = len(await self.db.list_ban_rules())
            status_s = "，".join(f"{k}: {v}" for k, v in sorted(statuses.items())) or "无"
            source_s = "，".join(f"{k}: {v}" for k, v in sorted(sources.items())) or "无"
            await message.answer(
                "<b>📊 索引统计</b>\n"
                f"频道库：{sum(statuses.values())}（{esc(status_s)}）\n"
                f"来源：{esc(source_s)}\n"
                f"待抓取队列：{pending}\n"
                f"Meilisearch 文档：{msgs}（其中频道资料 {chans}）\n"
                f"去重指纹：{hashes}\n"
                f"自定义屏蔽词：{bans}\n"
                f"群监听：{'开启' if self.settings.group_listener_active else '关闭'}"
            )

        @r.message(Command("tag"))
        async def cmd_tag(message: Message, command: CommandObject) -> None:
            usage = (
                "用法：<code>/tag @channel 分类</code>\n分类可为 "
                + " / ".join(CATEGORIES)
                + "，也可以是自定义名称；用 <code>/tag @channel auto</code> 恢复自动分类"
            )
            uname, category = parse_tag_args(command.args)
            if not uname or not category:
                await message.answer(usage)
                return
            ch = await self.db.get_channel(uname)
            if ch is None:
                await self.db.add_channel(uname, source="seed")
                await self.db.request_crawl(uname)
            if category.lower() in ("auto", "自动"):
                await self.db.set_channel_category(uname, ch.category if ch and ch.category else "其他", manual=False)
                new_cat = await self.db.auto_classify_channel(uname)
                await message.answer(f"🏷️ @{esc(uname)} 已恢复自动分类：[{esc(new_cat or '其他')}]")
                return
            await self.db.set_channel_category(uname, category, manual=True)
            added = "（原本不在库中，已加入抓取队列）" if ch is None else ""
            await message.answer(f"🏷️ @{esc(uname)} 分类已设为 [{esc(category)}]{added}")

        @r.message(Command("channels"))
        async def cmd_channels(message: Message, command: CommandObject) -> None:
            mode, category, keyword = parse_channels_args(command.args)
            text, kb = await self.render_channels(mode, 1, category, keyword, user_id=message.from_user.id)
            await message.answer(text, reply_markup=kb, disable_web_page_preview=True)

        @r.message(F.text & ~F.text.startswith("/"))
        async def on_text(message: Message) -> None:
            query = (message.text or "").strip()[:MAX_QUERY_LEN]
            if not query:
                return
            try:
                text, kb = await self.render(message.from_user.id, query, None, 1, "all")
            except SearchError as exc:
                log.error("search failed: %s", exc)
                await message.answer("⚠️ 搜索服务暂时不可用，请稍后再试。")
                return
            await message.answer(text, reply_markup=kb, disable_web_page_preview=True)

        @r.callback_query(F.data)
        async def on_callback(cb: CallbackQuery) -> None:
            if (cb.data or "").startswith("ch:"):
                await self.on_channels_callback(cb)
                return
            parsed = decode_cb(cb.data or "")
            if parsed is None or parsed.action == "n":
                await cb.answer()
                return
            query = await self.db.get_session(parsed.sid)
            if query is None:
                await cb.answer("搜索已过期，请重新发送关键词", show_alert=True)
                return
            if not isinstance(cb.message, Message):
                await cb.answer()
                return
            try:
                if parsed.action == "w":
                    await cb.answer("正在全网补搜…")
                    text = await self.do_web_fallback(query)
                    sid = parsed.sid
                    kb = InlineKeyboardMarkup(inline_keyboard=[[
                        InlineKeyboardButton(text="⬅️ 返回本地结果", callback_data=encode_cb("p", sid, 1, "all"))
                    ]])
                    await cb.message.answer(text, reply_markup=kb, disable_web_page_preview=True)
                    return
                text, kb = await self.render(cb.from_user.id, query, parsed.sid, parsed.page, parsed.tab)
                try:
                    await cb.message.edit_text(text, reply_markup=kb, disable_web_page_preview=True)
                except Exception as exc:
                    if "message is not modified" not in str(exc):
                        raise
                await self._safe_answer(cb)
            except SearchError as exc:
                log.error("callback search failed: %s", exc)
                await self._safe_answer(cb, "搜索服务暂时不可用", show_alert=True)

    async def _safe_answer(self, cb: CallbackQuery, text: str | None = None, show_alert: bool = False) -> None:
        try:
            await cb.answer(text, show_alert=show_alert)
        except Exception as exc:  # noqa: BLE001
            msg = str(exc).lower()
            if "query is too old" in msg or "query id is invalid" in msg:
                log.debug("Ignored expired callback query: %s", exc)
                return
            raise

    async def on_channels_callback(self, cb: CallbackQuery) -> None:
        parsed = decode_channels_cb(cb.data or "")
        if parsed is None:
            await self._safe_answer(cb)
            return
        mode, category, page, sid = parsed
        if not isinstance(cb.message, Message):
            await self._safe_answer(cb)
            return
        keyword = ""
        if sid:
            stored = decode_channel_state(await self.db.get_session(sid))
            if stored is None:
                await self._safe_answer(cb, "列表已过期，请重新发送 /channels", show_alert=True)
                return
            keyword = stored
        text, kb = await self.render_channels(
            mode, page, category, keyword, sid=sid or None, user_id=cb.from_user.id
        )
        try:
            await cb.message.edit_text(text, reply_markup=kb, disable_web_page_preview=True)
        except Exception as exc:  # noqa: BLE001
            if "message is not modified" not in str(exc):
                raise
        await self._safe_answer(cb)


async def main() -> None:
    settings = get_settings()
    logging.basicConfig(level=settings.log_level, format="%(asctime)s %(levelname)s [%(name)s] %(message)s")
    if not settings.bot_token:
        raise SystemExit("BOT_TOKEN 未配置，请编辑 .env")
    if not settings.allowed_user_ids:
        log.warning("ALLOWED_USER_IDS 为空：机器人不会响应任何人")
    app = SearchBot(settings)
    await app.setup()
    session = AiohttpSession(timeout=25)
    bot = Bot(settings.bot_token, session=session, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
    dp = Dispatcher()
    wl = WhitelistMiddleware(settings.allowed_user_ids)
    dp.message.middleware(wl)
    dp.callback_query.middleware(wl)
    dp.include_router(app.router)
    try:
        await bot.delete_webhook(drop_pending_updates=True)
        log.info("Bot started; whitelist=%s", settings.allowed_user_ids)
        await dp.start_polling(bot, polling_timeout=15, allowed_updates=["message", "callback_query"])
    finally:
        await app.close()
        await bot.session.close()


if __name__ == "__main__":
    asyncio.run(main())

