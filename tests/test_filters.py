from __future__ import annotations

from pathlib import Path

from app.filters import (
    BanRule,
    SpamFilter,
    classify_media,
    content_hash,
    count_emoji,
    normalize_text,
    parse_rules_file,
)

ROOT = Path(__file__).resolve().parent.parent
RULES = ROOT / "config" / "default_ban_rules.txt"


def make_filter() -> SpamFilter:
    return SpamFilter.from_file(RULES)


def test_default_rules_loaded():
    rules = parse_rules_file(RULES)
    assert len(rules) > 30
    assert any(r.is_regex for r in rules)
    assert any(r.pattern == "博彩" for r in rules)


def test_blocks_gambling_and_spam():
    f = make_filter()
    for text in [
        "澳门威尼斯人 真人娱乐 首存送彩金",
        "专业博彩平台，注册即送",
        "USDT承兑 跑分车队 长期招人",
        "社工库 查档 开房记录",
        "【官方】Casino bonus 100%",
    ]:
        res = f.check(text)
        assert res.blocked, text
        assert res.reason.startswith("rule:")


def test_regex_rules():
    f = SpamFilter([BanRule(r"(注册|首充).{0,6}送.{0,4}彩金", True)])
    assert f.check("新用户注册即送888彩金").blocked
    assert not f.check("Python 注册表单教程").blocked

    f2 = SpamFilter([BanRule(r"(@[A-Za-z0-9_]{4,32}\s*){6,}", True)])
    assert f2.check("推荐 @aaaa1 @bbbb2 @cccc3 @dddd4 @eeee5 @ffff6").blocked


def test_invalid_regex_is_skipped():
    f = SpamFilter([BanRule("([unclosed", True), BanRule("spam")])
    assert len(f.rules) == 1
    assert f.check("this is spam content").blocked


def test_db_style_keyword_rule_case_insensitive_and_escaped():
    f = SpamFilter([BanRule("Free.Money")])
    assert f.check("get free.money now").blocked
    assert not f.check("get freeXmoney now").blocked  # dot is literal


def test_safe_messages_pass():
    f = make_filter()
    for text in [
        "Go 1.23 发布了，带来了新的迭代器语法和 range-over-func 支持。",
        "Python asyncio tutorial: https://docs.python.org/3/library/asyncio.html",
        "今天分享一本 PDF：《深入理解计算机系统》 📚",
        "Telegram Bot API 8.0 released with new features for mini apps",
    ]:
        res = f.check(text)
        assert not res.blocked, (text, res.reason)


def test_short_and_empty_messages_blocked():
    f = make_filter()
    assert f.check("").reason == "too_short"
    assert f.check("   ").reason == "too_short"
    assert f.check(".").reason == "too_short"
    # file with a name but no caption is kept
    assert not f.check("", has_media=True, extra="深入理解计算机系统.pdf").blocked


def test_emoji_spam_blocked():
    f = make_filter()
    assert f.check("🔥🔥🔥🔥🔥🔥🔥🔥🔥🔥🔥🔥🔥🔥💰💰💰").blocked
    assert f.check("🎉🎉🎉🎉🎉🎉🎉").blocked
    # a normal post with a couple of emoji is fine
    assert not f.check("🚀 New release of the toolkit is out today! 🎉").blocked


def test_dedup_hash_normalization():
    a = content_hash("Hello   World!  https://spam.example/abc 😀")
    b = content_hash("hello world https://other.example/xyz")
    assert a == b
    c = content_hash("完全不同的内容")
    assert a != c
    # full-width vs half-width normalized by NFKC
    assert content_hash("ＡＢＣ 测试") == content_hash("abc 测试")


def test_normalize_text():
    assert normalize_text("  Hello\u200b   WORLD ") == "hello world"
    assert count_emoji("a😀b🎉") == 2


def test_classify_media():
    assert classify_media(is_channel=True) == "channel"
    assert classify_media(has_document=True, has_video=True) == "file"
    assert classify_media(has_video=True) == "video"
    assert classify_media(has_photo=True) == "photo"
    assert classify_media(has_link_preview=True) == "link"
    assert classify_media(urls=["https://example.com/a"]) == "link"
    assert classify_media(urls=["https://example.com/book.pdf"]) == "file"
    assert classify_media() == "text"
