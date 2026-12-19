from __future__ import annotations

from types import SimpleNamespace

from app.bot import (
    ALL_CATEGORIES,
    HELP_TEXT,
    SearchBot,
    WhitelistMiddleware,
    build_channels_keyboard,
    decode_channels_cb,
    encode_channel_state,
    encode_channels_cb,
    decode_channel_state,
    format_channels,
    parse_channels_args,
    parse_tag_args,
)
from app.config import Settings
from app.db import Channel


def _channels():
    return [
        Channel(username="golang", title="Go <Lang> & News", subscribers=18900, source="seed", msg_count=60, category="技术"),
        Channel(username="zaobaosg", title="zaobao.sg 早报", subscribers=46400, source="seed", msg_count=56, category="新闻"),
        Channel(username="mybooks", title="", source="snowball", msg_count=0, category="资源", category_manual=1),
        Channel(username="hidden", title="Hidden", source="snowball", status="private", category=""),
    ]


def test_parse_channels_args():
    assert parse_channels_args(None) == ("crawled", ALL_CATEGORIES, "")
    assert parse_channels_args("queued") == ("queued", ALL_CATEGORIES, "")
    assert parse_channels_args("待抓") == ("queued", ALL_CATEGORIES, "")
    assert parse_channels_args("拉黑") == ("banned", ALL_CATEGORIES, "")
    assert parse_channels_args("全部") == ("all", ALL_CATEGORIES, "")
    assert parse_channels_args("技术") == ("crawled", "技术", "")
    assert parse_channels_args("all #资源 go") == ("all", "资源", "go")
    assert parse_channels_args("python") == ("crawled", ALL_CATEGORIES, "python")


def test_format_channels_lines_and_escaping():
    text = format_channels(_channels(), total=4, page=1, pages=1, mode="all")
    assert "频道列表 · 全部 · 全部分类" in text
    assert "共 <b>4</b> 个 · 第 1/1 页" in text
    assert '<a href="https://t.me/golang">@golang</a> [技术] Go &lt;Lang&gt; &amp; News' in text
    assert "60 条 · 18.9K 订阅 · 种子 · 已抓取" in text
    assert "[资源]" in text and "手动分类" in text
    assert "@hidden</a> [其他]" in text and "无预览" in text
    assert "<Lang>" not in text


def test_format_channels_empty_and_keyword():
    text = format_channels([], total=0, page=1, pages=1, mode="banned", category="成人", keyword="x<y")
    assert "已拉黑 · 成人" in text
    assert "x&lt;y" in text
    assert "暂时没有频道" in text


def test_channels_callback_roundtrip_and_length():
    for cat in (ALL_CATEGORIES, "技术", "新闻", "资源", "成人", "其他", "读书会", "My Custom"):
        data = encode_channels_cb("queued", cat, 12, "Ab3_-xYz")
        assert len(data.encode()) <= 64
        assert decode_channels_cb(data) == ("queued", cat, 12, "Ab3_-xYz")
    assert decode_channels_cb(encode_channels_cb("all", "成人", 1)) == ("all", "成人", 1, "")
    assert decode_channels_cb("ch:bad:zz:0") == ("crawled", ALL_CATEGORIES, 1, "")
    assert decode_channels_cb("ch:all:t") is None
    assert decode_channels_cb("ch:all:t:x") is None
    assert decode_channels_cb("p:sid:1:all") is None
    assert decode_channel_state(encode_channel_state("go")) == "go"
    assert decode_channel_state("python 教程") is None
    assert decode_channel_state(None) is None


def test_channels_keyboard_layout():
    kb = build_channels_keyboard("crawled", "技术", page=2, pages=3, category_counts={"技术": 18, "新闻": 9, "读书会": 2})
    rows = kb.inline_keyboard
    assert [b.text for b in rows[0]] == ["· 已抓取 ·", "排队中", "已拉黑", "全部"]
    assert [b.text for b in rows[1]] == ["全部分类", "· 技术 18 ·", "新闻 9"]
    assert [b.text for b in rows[2]] == ["资源", "成人", "其他"]
    assert [b.text for b in rows[3]] == ["读书会 2"]
    assert [b.text for b in rows[4]] == ["⬅️ 上一页", "2/3", "下一页 ➡️"]
    # status tab keeps category; category button keeps mode; both reset to page 1
    assert decode_channels_cb(rows[0][1].callback_data) == ("queued", "技术", 1, "")
    assert decode_channels_cb(rows[1][2].callback_data) == ("crawled", "新闻", 1, "")
    assert decode_channels_cb(rows[3][0].callback_data) == ("crawled", "读书会", 1, "")
    assert decode_channels_cb(rows[4][0].callback_data)[2] == 1
    assert decode_channels_cb(rows[4][2].callback_data)[2] == 3
    for row in rows:
        for b in row:
            assert len(b.callback_data.encode()) <= 64


def test_channels_keyboard_edges():
    rows = build_channels_keyboard("all", ALL_CATEGORIES, page=1, pages=1).inline_keyboard
    assert len(rows) == 4
    assert rows[1][0].text == "· 全部分类 ·"
    assert rows[-1][0].callback_data == "n" and rows[-1][2].callback_data == "n"
    rows = build_channels_keyboard("all", ALL_CATEGORIES, page=1, pages=2, sid="abcd1234").inline_keyboard
    assert rows[-1][2].callback_data.endswith(":abcd1234")


def test_parse_tag_args():
    assert parse_tag_args("@golang 技术") == ("golang", "技术")
    assert parse_tag_args("https://t.me/ebooks 我的 书单") == ("ebooks", "我的 书单")
    assert parse_tag_args("") == (None, "")
    assert parse_tag_args("@golang") == ("golang", "")


def test_help_mentions_channels_and_tag():
    assert "/channels" in HELP_TEXT and "/tag" in HELP_TEXT


async def test_render_channels_with_db(db):
    for i in range(12):
        u = f"python_{i:02d}"
        await db.add_channel(u, source="seed")
        await db.mark_crawled(u, added_msgs=20 - i)
    await db.add_channel("zaobaosg", source="seed")
    await db.update_channel_meta("zaobaosg", "早报", "", 1)
    await db.mark_crawled("zaobaosg", added_msgs=5)
    await db.add_channels(["queued_python"])

    bot = SearchBot.__new__(SearchBot)
    bot.db = db
    bot.settings = Settings()

    text, kb = await bot.render_channels("crawled", 1)
    assert "已抓取 · 全部分类" in text and "共 <b>13</b> 个 · 第 1/2 页" in text
    assert text.count("<a href=") == 10
    text2, kb2 = await bot.render_channels("crawled", 2)
    assert "第 2/2 页" in text2 and text2.count("<a href=") == 3
    assert kb2.inline_keyboard[-1][2].callback_data == "n"

    text3, _ = await bot.render_channels("crawled", 1, "新闻")
    assert "已抓取 · 新闻" in text3 and "@zaobaosg" in text3 and "@python_" not in text3

    text4, kb4 = await bot.render_channels("queued", 1, keyword="python", user_id=1)
    assert "排队中" in text4 and "@queued_python" in text4 and "筛选" in text4
    sid = decode_channels_cb(kb4.inline_keyboard[0][0].callback_data)[3]
    assert sid and decode_channel_state(await db.get_session(sid)) == "python"


async def test_channels_callback_edits_in_place(db):
    await db.add_channel("golang", source="seed")
    await db.mark_crawled("golang", added_msgs=3)
    bot = SearchBot.__new__(SearchBot)
    bot.db = db
    bot.settings = Settings()

    class FakeMessage:
        def __init__(self):
            self.edits = []

        async def edit_text(self, text, reply_markup=None, disable_web_page_preview=False):
            self.edits.append(text)
            raise Exception("Bad Request: message is not modified")

    # isinstance check needs a real Message; bypass by calling logic through a stubbed type
    import app.bot as botmod

    msg = FakeMessage()
    answers = []

    async def answer(text=None, show_alert=False):
        answers.append(text)

    cb = SimpleNamespace(data=encode_channels_cb("all", "技术", 1), message=msg, from_user=SimpleNamespace(id=1))
    orig = botmod.Message
    botmod.Message = FakeMessage
    try:
        cb.answer = answer
        await bot.on_channels_callback(cb)
    finally:
        botmod.Message = orig
    assert len(msg.edits) == 1 and "[技术]" in msg.edits[0]
    assert answers == [None]


async def test_whitelist_blocks_channels_callbacks():
    mw = WhitelistMiddleware([111])

    async def handler(event, data):
        return "ok"

    assert await mw(handler, object(), {"event_from_user": SimpleNamespace(id=222)}) is None
