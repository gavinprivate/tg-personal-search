from __future__ import annotations

import aiosqlite

from app.db import Database


async def _seed(db):
    # crawled
    await db.add_channel("golang", source="seed")
    await db.update_channel_meta("golang", "Go", "Golang news", 18900)
    await db.mark_crawled("golang", last_msg_id=10, added_msgs=50, backfilled=True)
    await db.add_channel("zaobaosg", source="seed")
    await db.update_channel_meta("zaobaosg", "zaobao.sg 早报", "", 46400)
    await db.mark_crawled("zaobaosg", last_msg_id=10, added_msgs=30, backfilled=True)
    await db.add_channel("ebooks", source="snowball")
    await db.update_channel_meta("ebooks", "Books", "", 237000)
    await db.mark_crawled("ebooks", last_msg_id=10, added_msgs=30, backfilled=True)
    # queued
    for u in ("python_jobs", "news_queue", "queued_one"):
        await db.add_channels([u])
    # banned + private
    await db.add_channel("noisy", source="seed")
    await db.set_channel_status("noisy", "banned")
    await db.add_channels(["hidden_chan"])
    await db.set_channel_status("hidden_chan", "private")


async def test_list_channels_page_modes(db):
    await _seed(db)
    rows, total = await db.list_channels_page("crawled")
    assert total == 3
    assert [c.username for c in rows] == ["golang", "ebooks", "zaobaosg"]  # msg_count desc, then subscribers

    rows, total = await db.list_channels_page("queued")
    assert total == 3
    assert {c.username for c in rows} == {"python_jobs", "news_queue", "queued_one"}

    rows, total = await db.list_channels_page("banned")
    assert total == 1 and rows[0].username == "noisy"

    rows, total = await db.list_channels_page("all")
    assert total == 8
    assert [c.username for c in rows][:3] == ["golang", "ebooks", "zaobaosg"]

    # unknown mode falls back to crawled
    _, total = await db.list_channels_page("weird")
    assert total == 3


async def test_list_channels_page_pagination(db):
    for i in range(25):
        u = f"chan_{i:02d}"
        await db.add_channel(u, source="seed")
        await db.mark_crawled(u, added_msgs=100 - i)
    p1, total = await db.list_channels_page("crawled", limit=10, offset=0)
    p2, _ = await db.list_channels_page("crawled", limit=10, offset=10)
    p3, _ = await db.list_channels_page("crawled", limit=10, offset=20)
    assert total == 25
    assert [len(p1), len(p2), len(p3)] == [10, 10, 5]
    names = [c.username for c in p1 + p2 + p3]
    assert len(set(names)) == 25
    assert names[0] == "chan_00" and names[-1] == "chan_24"
    empty, _ = await db.list_channels_page("crawled", limit=10, offset=30)
    assert empty == []


async def test_list_channels_page_keyword(db):
    await _seed(db)
    rows, total = await db.list_channels_page("all", keyword="go")
    assert {c.username for c in rows} == {"golang"} and total == 1
    rows, total = await db.list_channels_page("all", keyword="早报")  # matches title
    assert [c.username for c in rows] == ["zaobaosg"]
    # LIKE wildcards in keyword are literal
    _, total = await db.list_channels_page("all", keyword="%")
    assert total == 0
    _, total = await db.list_channels_page("all", keyword="python_")
    assert total == 1


async def test_auto_category_on_insert_and_meta_update(db):
    await db.add_channel("golang", source="seed")
    assert (await db.get_channel("golang")).category == "技术"
    await db.add_channels(["some_daily_news", "misc_chan"])
    assert (await db.get_channel("some_daily_news")).category == "新闻"
    assert (await db.get_channel("misc_chan")).category == "其他"
    await db.update_channel_meta("misc_chan", "Free eBooks PDF", "", 10)
    ch = await db.get_channel("misc_chan")
    assert ch.category == "资源" and ch.category_manual == 0


async def test_set_channel_category_manual_is_preserved(db):
    await db.add_channel("durov", source="seed")
    assert await db.set_channel_category("@Durov", "科技大佬", manual=True) is True
    ch = await db.get_channel("durov")
    assert ch.category == "科技大佬" and ch.category_manual == 1
    await db.update_channel_meta("durov", "Pavel Durov news", "daily news", 1)
    assert (await db.get_channel("durov")).category == "科技大佬"
    assert await db.backfill_categories(reclassify=True) == 0
    assert (await db.get_channel("durov")).category == "科技大佬"
    assert await db.set_channel_category("missing_chan", "技术") is False
    assert await db.set_channel_category("durov", "  ") is False


async def test_category_filter_and_counts(db):
    await _seed(db)
    rows, total = await db.list_channels_page("crawled", category="技术")
    assert [c.username for c in rows] == ["golang"] and total == 1
    rows, total = await db.list_channels_page("crawled", category="新闻")
    assert [c.username for c in rows] == ["zaobaosg"]
    counts = await db.list_category_counts("crawled")
    assert counts == {"技术": 1, "新闻": 1, "资源": 1}
    counts_all = await db.list_category_counts("all")
    assert sum(counts_all.values()) == 8
    await db.set_channel_category("ebooks", "读书会")
    rows, total = await db.list_channels_page("crawled", category="读书会")
    assert total == 1 and rows[0].username == "ebooks"
    assert (await db.list_category_counts("crawled"))["读书会"] == 1


async def test_migration_and_backfill_existing_db(tmp_path):
    path = tmp_path / "old.db"
    conn = await aiosqlite.connect(path)
    await conn.executescript(
        """
        CREATE TABLE channels (
            username TEXT PRIMARY KEY, title TEXT NOT NULL DEFAULT '', description TEXT NOT NULL DEFAULT '',
            subscribers INTEGER NOT NULL DEFAULT 0, source TEXT NOT NULL DEFAULT 'seed', weight REAL NOT NULL DEFAULT 1.0,
            last_msg_id INTEGER NOT NULL DEFAULT 0, last_crawled_at INTEGER, status TEXT NOT NULL DEFAULT 'active',
            fail_count INTEGER NOT NULL DEFAULT 0, priority INTEGER NOT NULL DEFAULT 0, backfilled INTEGER NOT NULL DEFAULT 0,
            msg_count INTEGER NOT NULL DEFAULT 0, created_at INTEGER NOT NULL
        );
        INSERT INTO channels(username, title, msg_count, created_at) VALUES ('golang', 'Go', 50, 1);
        INSERT INTO channels(username, title, msg_count, created_at) VALUES ('ebooks', 'Books', 30, 1);
        INSERT INTO channels(username, title, msg_count, created_at) VALUES ('durov', 'Pavel Durov', 30, 1);
        """
    )
    await conn.commit()
    await conn.close()

    db = await Database(path).connect()
    cur = await db.conn.execute("PRAGMA table_info(channels)")
    cols = {r["name"] for r in await cur.fetchall()}
    assert {"category", "category_manual"} <= cols
    assert (await db.get_channel("golang")).category == "技术"
    assert (await db.get_channel("ebooks")).category == "资源"
    assert (await db.get_channel("durov")).category == "其他"
    await db.close()

    # reconnecting is idempotent
    db = await Database(path).connect()
    assert (await db.get_channel("golang")).category == "技术"
    await db.close()
