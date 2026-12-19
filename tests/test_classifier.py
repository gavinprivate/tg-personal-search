from __future__ import annotations

from app.classifier import CATEGORIES, classify_channel, normalize_category


def test_categories_are_the_five_defaults():
    assert CATEGORIES == ["技术", "新闻", "资源", "成人", "其他"]


def test_classify_tech():
    assert classify_channel("golang", "Go", "Golang Engineer") == "技术"
    assert classify_channel("githubtrending", "GitHub Trends", "") == "技术"
    assert classify_channel("ai_machinelearning_big_data", "Machinelearning", "") == "技术"
    assert classify_channel("sspai", "少数派sspai", "") == "技术"
    assert classify_channel("linuxfoundation", "Linux Foundation", "") == "技术"


def test_classify_news():
    assert classify_channel("zaobaosg", "zaobao.sg 早报", "") == "新闻"
    assert classify_channel("telegram", "Telegram News", "") == "新闻"
    assert classify_channel("geopolitics_prime", "Geopolitics Prime", "Read the news they hide") == "新闻"


def test_classify_resources():
    assert classify_channel("ebooks", "Books", "") == "资源"
    assert classify_channel("freecourse", "Udemy Free Course", "") == "资源"
    assert classify_channel("coursedb", "CourseDB Updates", "free online course updates") == "资源"
    assert classify_channel("pan", "网盘资源分享", "") == "资源"


def test_classify_adult_takes_priority_over_resources():
    assert classify_channel("x", "福利姬合集", "") == "成人"
    assert classify_channel("hotstuff", "Hot 18+", "") == "成人"
    assert classify_channel("abc", "", "free porn videos download") == "成人"
    assert classify_channel("nsfw_channel") == "成人"


def test_short_latin_keywords_need_token_boundaries():
    # "ai" must not match inside "daily", "av" must not match inside "java"
    assert classify_channel("daily", "Daily", "") == "新闻"
    assert classify_channel("java", "Java", "") == "技术"
    assert classify_channel("available_stuff", "Available", "") == "其他"


def test_fallback_other_and_mentions_ignored():
    assert classify_channel("durov", "Pavel Durov", "Founder of Telegram") == "其他"
    # descriptions listing other channels should not drive the category
    assert classify_channel("randomchan", "Random", "contact @pythonl @github @ai_news_tech") == "其他"
    assert classify_channel("", "", "") == "其他"


def test_normalize_category():
    assert normalize_category("  技术  ") == "技术"
    assert normalize_category("我的   分类") == "我的 分类"
    assert len(normalize_category("x" * 40)) == 16
