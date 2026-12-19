from __future__ import annotations

from app.parser import (
    extract_tme_usernames,
    is_valid_channel_username,
    parse_channel_page,
    parse_count,
    parse_profile_page,
)
from tests.conftest import load_fixture


def test_channel_metadata_durov():
    page = parse_channel_page(load_fixture("channel_durov.html"), "durov")
    assert page.channel.username == "durov"
    assert page.channel.title == "Pavel Durov"
    assert "Founder/CEO/Owner of Telegram." in page.channel.description
    assert "\n\n" in page.channel.description  # <br/> preserved as line breaks
    assert page.channel.subscribers == 9_680_000
    assert page.is_preview


def test_messages_parsed_and_sorted():
    page = parse_channel_page(load_fixture("channel_durov.html"), "durov")
    assert len(page.messages) == 20
    ids = [m.msg_id for m in page.messages]
    assert ids == sorted(ids)
    first = page.messages[0]
    assert first.msg_id == 563
    assert first.channel == "durov"
    assert first.msg_url == "https://t.me/durov/563"
    assert first.timestamp and first.timestamp.startswith("2026-11-16")
    assert first.date_ts > 0
    assert "Patent trolls" in first.text
    assert "<br" not in first.text
    assert "https://t.me/humanbot" in first.urls


def test_before_cursor_and_older_page():
    latest = parse_channel_page(load_fixture("channel_durov.html"))
    assert latest.prev_before == 563
    older = parse_channel_page(load_fixture("channel_durov_before.html"))
    assert older.prev_before == 541
    assert max(m.msg_id for m in older.messages) < 563


def test_media_types():
    durov = parse_channel_page(load_fixture("channel_durov.html"))
    types = {m.media_type for m in durov.messages}
    assert {"video", "photo", "link", "text"} <= types

    books = parse_channel_page(load_fixture("channel_bookshelf_pdf.html"))
    files = [m for m in books.messages if m.media_type == "file"]
    assert len(files) == 20
    assert files[0].file_name.endswith(".pdf")
    assert files[0].file_size.endswith("MB")
    assert books.channel.username == "bookshelf"


def test_reply_text_not_mixed_into_message_text():
    page = parse_channel_page(load_fixture("channel_durov.html"))
    # reply preview text lives in .js-message_reply_text and must not be included
    for m in page.messages:
        if "He actually paid" in m.text:
            assert "Someone offered me" not in m.text
            break


def test_snowball_discovery_from_golang():
    page = parse_channel_page(load_fixture("channel_golang.html"))
    assert page.channel.username == "golang"
    assert "denniselite" in page.discovered
    assert "golang" not in page.discovered


def test_link_extraction_filters_reserved_and_bots():
    text = (
        "join https://t.me/durov and t.me/s/telegram plus @BotNews "
        "https://t.me/joinchat/AAAA https://t.me/+abcdef https://t.me/c/1234/55 "
        "https://t.me/share/url?url=x https://t.me/addstickers/foo https://t.me/proxy?server=x "
        "https://t.me/iv?url=x https://t.me/somebot @some_other_bot telegram.me/BotNews"
    )
    found = extract_tme_usernames(text)
    assert "durov" in found
    assert "telegram" in found
    assert "botnews" in found
    for bad in ("joinchat", "c", "share", "addstickers", "proxy", "iv", "s", "somebot", "some_other_bot"):
        assert bad not in found
    assert "somebot" in extract_tme_usernames(text, discover_bots=True)


def test_username_validation():
    assert is_valid_channel_username("durov")
    assert not is_valid_channel_username("ab")
    assert not is_valid_channel_username("1abcd")
    assert not is_valid_channel_username("boost")
    assert not is_valid_channel_username("setlanguage")


def test_parse_count():
    assert parse_count("9.68M") == 9_680_000
    assert parse_count("10.4K") == 10_400
    assert parse_count("91 630") == 91_630
    assert parse_count("1,234") == 1234


def test_profile_page_group_detection():
    html = '<div class="tgme_page_title"><span>Python</span></div><div class="tgme_page_extra">91 630 members, 3 726 online</div>'
    info = parse_profile_page(html, "python")
    assert info.kind == "group"
    assert info.subscribers == 91630


def test_link_extraction_does_not_match_other_domains_ending_in_t_me():
    text = "see https://www.jvt.me/posts/2025/01/27/go-tools and https://danp.net/posts/synctest and https://t.me/real_channel"
    found = extract_tme_usernames(text)
    assert "posts" not in found
    assert "real_channel" in found
    page = parse_channel_page(load_fixture("channel_golang.html"))
    assert "posts" not in page.discovered
