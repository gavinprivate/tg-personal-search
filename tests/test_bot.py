from __future__ import annotations

from app.bot import (
    WhitelistMiddleware,
    build_keyboard,
    decode_cb,
    encode_cb,
    format_hit,
    format_results,
    format_web_results,
    highlight,
    total_pages,
)

HITS = [
    {
        "type": "channel",
        "channel": "golang",
        "title": "Go <Lang> & News",
        "text": "Go news & articles",
        "url": "https://t.me/golang",
        "subscribers": 18900,
    },
    {
        "type": "file",
        "channel": "ebooks",
        "channel_title": "Books <3",
        "title": "Learning Go.pdf",
        "file_size": "5.1 MB",
        "text": "",
        "url": "https://t.me/ebooks/12",
        "date": "2026-01-02",
    },
    {
        "type": "video",
        "channel": "durov",
        "channel_title": "Pavel Durov",
        "text": "Video about Go & Telegram <script>alert(1)</script>",
        "url": "https://t.me/durov/600",
        "date": "2026-02-03",
    },
]


def test_html_escaping_in_results():
    text = format_results("Go", HITS, total=3, page=1, page_size=8)
    assert "<script>" not in text
    assert "&lt;script&gt;" in text
    assert "<b>Go</b> &lt;Lang&gt; &amp; News" in text
    assert "Books &lt;3" in text
    assert 'href="https://t.me/golang"' in text


def test_result_icons_and_header():
    text = format_results("go", HITS, total=3, page=1, page_size=8, tab="all")
    assert "共 <b>3</b> 条" in text
    assert "第 1/1 页" in text
    assert "📢" in text and "📄" in text and "🎬" in text
    assert "Learning <b>Go</b>.pdf (5.1 MB)" in text
    assert "🕒 2026-01-02" in text
    assert "18.9K 订阅" in text


def test_query_highlight_after_escape():
    out = highlight("a <b> go GO", "go")
    assert out == "a &lt;b&gt; <b>go</b> <b>GO</b>"
    # query containing html chars cannot inject tags
    out2 = highlight("x <i> y", "<i>")
    assert "<b>&lt;i&gt;</b>" in out2


def test_empty_results_suggest_web_fallback():
    text = format_results("冷门词", [], total=0, page=1, page_size=8)
    assert "全网补搜" in text
    assert "共 <b>0</b> 条" in text


def test_pagination_math():
    assert total_pages(0, 8) == 1
    assert total_pages(8, 8) == 1
    assert total_pages(9, 8) == 2
    assert total_pages(40, 8) == 5


def test_format_hit_link_type():
    hit = {"type": "link", "channel": "x_chan", "channel_title": "X", "text": "", "link_title": "Some link", "url": "https://t.me/x_chan/1"}
    out = format_hit(hit, "link")
    assert out.startswith("🔗")
    assert "Some <b>link</b>" in out


def test_callback_roundtrip():
    data = encode_cb("p", "Ab3_-xYz", 3, "video")
    assert len(data.encode()) <= 64
    cb = decode_cb(data)
    assert cb.action == "p" and cb.sid == "Ab3_-xYz" and cb.page == 3 and cb.tab == "video"

    w = decode_cb(encode_cb("w", "Ab3_-xYz"))
    assert w.action == "w" and w.sid == "Ab3_-xYz"

    assert decode_cb("n").action == "n"
    assert decode_cb("") is None
    assert decode_cb("p:sid:x:all") is None
    assert decode_cb("zzz") is None
    # unknown tab falls back to all; page clamped to >= 1
    cb2 = decode_cb("p:sid:0:weird")
    assert cb2.tab == "all" and cb2.page == 1


def test_keyboard_layout_and_active_tab():
    kb = build_keyboard("sid12345", page=2, pages=5, tab="file")
    rows = kb.inline_keyboard
    assert len(rows) == 3
    assert [b.text for b in rows[0]] == ["全部", "频道", "· 文件 ·", "视频", "链接"]
    assert [b.text for b in rows[1]] == ["⬅️ 上一页", "2/5", "下一页 ➡️"]
    assert rows[2][0].text.startswith("🌐 全网补搜")
    assert decode_cb(rows[1][0].callback_data).page == 1
    assert decode_cb(rows[1][2].callback_data).page == 3
    assert decode_cb(rows[0][3].callback_data).tab == "video"
    assert decode_cb(rows[0][3].callback_data).page == 1
    assert decode_cb(rows[2][0].callback_data).action == "w"
    for row in rows:
        for b in row:
            assert len(b.callback_data.encode()) <= 64


def test_keyboard_edges_disable_paging():
    kb = build_keyboard("sid", page=1, pages=1, tab="all")
    rows = kb.inline_keyboard
    assert rows[1][0].callback_data == "n"
    assert rows[1][2].callback_data == "n"


def test_web_results_formatting():
    class R:
        def __init__(self, title, url, snippet=""):
            self.title, self.url, self.snippet = title, url, snippet

    out = format_web_results("go", [R("Go <chan>", "https://t.me/golang", "news & stuff")], "duckduckgo", ["golang"])
    assert "&lt;chan&gt;" in out and "<b>Go</b>" in out
    assert "news &amp; stuff" in out
    assert "已将 1 个新频道" in out
    empty = format_web_results("go", [], "", [], "duckduckgo: anti-bot challenge")
    assert "没有拿到全网结果" in empty
    assert "anti-bot challenge" in empty


async def test_whitelist_middleware():
    mw = WhitelistMiddleware([111])
    calls = []

    async def handler(event, data):
        calls.append(1)
        return "ok"

    class U:
        def __init__(self, i):
            self.id = i

    assert await mw(handler, object(), {"event_from_user": U(111)}) == "ok"
    assert await mw(handler, object(), {"event_from_user": U(222)}) is None
    assert await mw(handler, object(), {}) is None
    assert len(calls) == 1
