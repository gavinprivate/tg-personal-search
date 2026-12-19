from __future__ import annotations


async def test_add_seed_and_get(db):
    assert await db.add_channel("@Durov", source="seed") is True
    assert await db.add_channel("durov", source="seed") is False
    ch = await db.get_channel("DUROV")
    assert ch is not None
    assert ch.username == "durov"
    assert ch.source == "seed"
    assert ch.status == "active"
    assert ch.weight == 1.0
    assert ch.priority >= 10


async def test_snowball_respects_max_channels(db):
    await db.add_channel("seed1", source="seed")
    added = await db.add_channels(["a_chan", "b_chan", "c_chan", "seed1"], source="snowball", max_channels=3)
    assert added == ["a_chan", "b_chan"]
    assert await db.count_channels() == 3
    assert (await db.get_channel("a_chan")).source == "snowball"


async def test_seed_reactivates_private_but_not_banned(db):
    await db.add_channels(["priv_chan", "ban_chan"])
    await db.set_channel_status("priv_chan", "private")
    await db.set_channel_status("ban_chan", "banned")
    await db.add_channel("priv_chan", source="seed")
    await db.add_channel("ban_chan", source="seed")
    assert (await db.get_channel("priv_chan")).status == "active"
    assert (await db.get_channel("ban_chan")).status == "banned"


async def test_weight_and_meta(db):
    await db.add_channel("golang", source="seed")
    assert await db.set_weight("@golang", 2.5) is True
    assert await db.set_weight("missing_chan", 2.0) is False
    await db.update_channel_meta("golang", "Go", "news", 18900)
    ch = await db.get_channel("golang")
    assert ch.weight == 2.5
    assert ch.title == "Go"
    assert ch.subscribers == 18900


async def test_mark_crawled_and_queue_order(db):
    await db.add_channel("chan_a", source="seed")
    await db.add_channels(["chan_b"])
    nxt = await db.next_channels_to_crawl(limit=5)
    assert [c.username for c in nxt][0] == "chan_a"  # seeds have priority
    assert await db.pending_count() == 2

    await db.mark_crawled("chan_a", last_msg_id=100, added_msgs=5, backfilled=True)
    await db.mark_crawled("chan_a", last_msg_id=90)  # last_msg_id never decreases
    ch = await db.get_channel("chan_a")
    assert ch.last_msg_id == 100
    assert ch.msg_count == 5
    assert ch.backfilled == 1
    assert ch.priority == 0

    nxt = await db.next_channels_to_crawl(limit=5, interval_seconds=3600)
    assert [c.username for c in nxt] == ["chan_b"]

    # requested crawl jumps the queue
    await db.request_crawl("chan_a")
    nxt = await db.next_channels_to_crawl(limit=5)
    assert nxt[0].username == "chan_a"


async def test_failures_and_status(db):
    await db.add_channel("flaky", source="seed")
    for _ in range(2):
        assert await db.record_failure("flaky", max_fail_count=3) == "active"
    assert await db.record_failure("flaky", max_fail_count=3) == "error"
    counts = await db.channel_status_counts()
    assert counts == {"error": 1}
    await db.mark_crawled("flaky")
    ch = await db.get_channel("flaky")
    assert ch.status == "active" and ch.fail_count == 0


async def test_banned_channel_not_scheduled(db):
    await db.add_channel("noisy", source="seed")
    await db.set_channel_status("noisy", "banned")
    await db.request_crawl("noisy")
    assert await db.next_channels_to_crawl(limit=5) == []


async def test_ban_rules_crud(db):
    assert await db.add_ban_rule("广告词") is True
    assert await db.add_ban_rule("广告词") is False
    assert await db.add_ban_rule("re:foo\\d+", is_regex=True) is True
    rules = await db.list_ban_rules()
    assert [(p, rx) for _, p, rx in rules] == [("广告词", False), ("re:foo\\d+", True)]
    assert await db.remove_ban_rule("广告词") is True
    assert await db.remove_ban_rule("广告词") is False
    assert len(await db.list_ban_rules()) == 1


async def test_seen_hashes(db):
    assert await db.add_hash("abc") is True
    assert await db.add_hash("abc") is False
    assert await db.hash_seen("abc") is True
    assert await db.hash_seen("zzz") is False
    assert await db.count_hashes() == 1


async def test_settings_and_sessions(db):
    assert await db.get_setting("x", "d") == "d"
    await db.set_setting("x", "1")
    await db.set_setting("x", "2")
    assert await db.get_setting("x") == "2"
    sid = await db.create_session(42, "python 教程")
    assert len(sid) <= 8
    assert await db.get_session(sid) == "python 教程"
    assert await db.get_session("nope") is None
