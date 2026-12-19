"""Async SQLite storage (channels queue, dedup hashes, ban rules, settings, search sessions)."""
from __future__ import annotations

import hashlib
import json
import secrets
import time
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import aiosqlite

from app.classifier import classify_channel, normalize_category

SCHEMA = """
CREATE TABLE IF NOT EXISTS channels (
    username        TEXT PRIMARY KEY,
    title           TEXT NOT NULL DEFAULT '',
    description     TEXT NOT NULL DEFAULT '',
    subscribers     INTEGER NOT NULL DEFAULT 0,
    source          TEXT NOT NULL DEFAULT 'seed',
    weight          REAL NOT NULL DEFAULT 1.0,
    last_msg_id     INTEGER NOT NULL DEFAULT 0,
    last_crawled_at INTEGER,
    status          TEXT NOT NULL DEFAULT 'active',
    fail_count      INTEGER NOT NULL DEFAULT 0,
    priority        INTEGER NOT NULL DEFAULT 0,
    backfilled      INTEGER NOT NULL DEFAULT 0,
    msg_count       INTEGER NOT NULL DEFAULT 0,
    created_at      INTEGER NOT NULL,
    category        TEXT NOT NULL DEFAULT '',
    category_manual INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_channels_crawl ON channels(status, priority DESC, last_crawled_at);

CREATE TABLE IF NOT EXISTS seen_hashes (
    content_hash  TEXT PRIMARY KEY,
    first_seen_at INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS ban_rules (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    pattern    TEXT NOT NULL UNIQUE,
    is_regex   INTEGER NOT NULL DEFAULT 0,
    created_at INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS settings (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS search_sessions (
    sid        TEXT PRIMARY KEY,
    user_id    INTEGER NOT NULL,
    query      TEXT NOT NULL,
    created_at INTEGER NOT NULL
);
"""

VALID_STATUSES = {"active", "private", "banned", "error"}

# /channels filter modes -> (WHERE clause, ORDER BY clause)
CHANNEL_LIST_FILTERS: dict[str, tuple[str, str]] = {
    "crawled": ("status='active' AND msg_count > 0", "msg_count DESC, subscribers DESC, username ASC"),
    "queued": ("status='active' AND msg_count = 0", "source ASC, created_at ASC, username ASC"),
    "banned": ("status='banned'", "username ASC"),
    "all": ("1=1", "msg_count DESC, username ASC"),
}


def now_ts() -> int:
    return int(time.time())


@dataclass
class Channel:
    username: str
    title: str = ""
    description: str = ""
    subscribers: int = 0
    source: str = "seed"
    weight: float = 1.0
    last_msg_id: int = 0
    last_crawled_at: int | None = None
    status: str = "active"
    fail_count: int = 0
    priority: int = 0
    backfilled: int = 0
    msg_count: int = 0
    created_at: int = 0
    category: str = ""
    category_manual: int = 0

    @classmethod
    def from_row(cls, row: aiosqlite.Row) -> Channel:
        return cls(**{k: row[k] for k in row.keys()})


class Database:
    def __init__(self, path: str | Path):
        self.path = str(path)
        self._conn: aiosqlite.Connection | None = None

    @property
    def conn(self) -> aiosqlite.Connection:
        if self._conn is None:
            raise RuntimeError("Database is not connected; call connect() first")
        return self._conn

    async def connect(self) -> Database:
        if self.path != ":memory:":
            Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        self._conn = await aiosqlite.connect(self.path, timeout=30)
        self._conn.row_factory = aiosqlite.Row
        await self._conn.execute("PRAGMA journal_mode=WAL")
        await self._conn.execute("PRAGMA busy_timeout=30000")
        await self._conn.execute("PRAGMA synchronous=NORMAL")
        await self._conn.executescript(SCHEMA)
        await self._conn.commit()
        await self._migrate()
        await self.backfill_categories()
        return self

    async def _migrate(self) -> None:
        """Add columns introduced after the initial schema to existing databases."""
        cur = await self.conn.execute("PRAGMA table_info(channels)")
        cols = {r["name"] for r in await cur.fetchall()}
        if "category" not in cols:
            await self.conn.execute("ALTER TABLE channels ADD COLUMN category TEXT NOT NULL DEFAULT ''")
        if "category_manual" not in cols:
            await self.conn.execute("ALTER TABLE channels ADD COLUMN category_manual INTEGER NOT NULL DEFAULT 0")
        await self.conn.execute("CREATE INDEX IF NOT EXISTS idx_channels_category ON channels(category)")
        await self.conn.commit()

    async def backfill_categories(self, reclassify: bool = False) -> int:
        """Auto-classify channels without a category (or all non-manual ones if reclassify). Returns updated count."""
        sql = "SELECT username, title, description FROM channels WHERE category_manual=0"
        if not reclassify:
            sql += " AND category=''"
        cur = await self.conn.execute(sql)
        rows = await cur.fetchall()
        updates = [(classify_channel(r["username"], r["title"], r["description"]), r["username"]) for r in rows]
        if updates:
            await self.conn.executemany(
                "UPDATE channels SET category=? WHERE username=? AND category_manual=0", updates
            )
            await self.conn.commit()
        return len(updates)

    async def close(self) -> None:
        if self._conn is not None:
            await self._conn.close()
            self._conn = None

    async def __aenter__(self) -> Database:
        return await self.connect()

    async def __aexit__(self, *exc: object) -> None:
        await self.close()

    # ------------------------------------------------------------------ channels
    async def add_channel(
        self,
        username: str,
        source: str = "seed",
        weight: float | None = None,
        priority: int | None = None,
    ) -> bool:
        """Insert a channel if unknown. Returns True if it was newly inserted.

        If the channel exists and a weight is given (e.g. via /add x 2), update weight.
        Banned channels are never re-activated by discovery.
        """
        username = username.lower().lstrip("@")
        if priority is None:
            priority = 10 if source == "seed" else 0
        cur = await self.conn.execute("SELECT username, status FROM channels WHERE username=?", (username,))
        row = await cur.fetchone()
        if row is not None:
            if weight is not None:
                await self.conn.execute("UPDATE channels SET weight=? WHERE username=?", (weight, username))
                await self.conn.commit()
            if source == "seed" and row["status"] != "banned":
                await self.conn.execute(
                    "UPDATE channels SET source='seed', priority=MAX(priority, 10), "
                    "status=CASE WHEN status IN ('private','error') THEN 'active' ELSE status END, "
                    "fail_count=0, last_crawled_at=NULL WHERE username=?",
                    (username,),
                )
                await self.conn.commit()
            return False
        await self.conn.execute(
            "INSERT INTO channels(username, source, weight, priority, created_at, category) VALUES (?,?,?,?,?,?)",
            (username, source, 1.0 if weight is None else weight, priority, now_ts(), classify_channel(username)),
        )
        await self.conn.commit()
        return True

    async def add_channels(self, usernames: Iterable[str], source: str = "snowball", max_channels: int | None = None) -> list[str]:
        """Bulk insert discovered channels, respecting MAX_CHANNELS. Returns newly added usernames."""
        added: list[str] = []
        total = await self.count_channels()
        for u in usernames:
            u = u.lower().lstrip("@")
            if max_channels is not None and total >= max_channels:
                break
            cur = await self.conn.execute("SELECT 1 FROM channels WHERE username=?", (u,))
            if await cur.fetchone():
                continue
            await self.conn.execute(
                "INSERT INTO channels(username, source, created_at, category) VALUES (?,?,?,?)",
                (u, source, now_ts(), classify_channel(u)),
            )
            added.append(u)
            total += 1
        await self.conn.commit()
        return added

    async def get_channel(self, username: str) -> Channel | None:
        cur = await self.conn.execute("SELECT * FROM channels WHERE username=?", (username.lower().lstrip("@"),))
        row = await cur.fetchone()
        return Channel.from_row(row) if row else None

    async def update_channel_meta(
        self, username: str, title: str, description: str, subscribers: int
    ) -> None:
        await self.conn.execute(
            "UPDATE channels SET title=?, description=?, subscribers=? WHERE username=?",
            (title, description, subscribers, username.lower()),
        )
        await self.conn.commit()
        await self.auto_classify_channel(username)

    async def set_channel_category(self, username: str, category: str, manual: bool = True) -> bool:
        """Set a channel category. manual=True (e.g. /tag) protects it from auto-classification."""
        category = normalize_category(category)
        if not category:
            return False
        cur = await self.conn.execute(
            "UPDATE channels SET category=?, category_manual=? WHERE username=?",
            (category, 1 if manual else 0, username.lower().lstrip("@")),
        )
        await self.conn.commit()
        return cur.rowcount > 0

    async def auto_classify_channel(self, username: str) -> str | None:
        """Recompute category from username/title/description unless manually tagged. Returns category."""
        ch = await self.get_channel(username)
        if ch is None:
            return None
        if ch.category_manual:
            return ch.category
        category = classify_channel(ch.username, ch.title, ch.description)
        if category != ch.category:
            await self.conn.execute(
                "UPDATE channels SET category=? WHERE username=? AND category_manual=0", (category, ch.username)
            )
            await self.conn.commit()
        return category

    async def mark_crawled(
        self, username: str, last_msg_id: int | None = None, added_msgs: int = 0, backfilled: bool | None = None
    ) -> None:
        sets = ["last_crawled_at=?", "status='active'", "fail_count=0", "priority=0", "msg_count=msg_count+?"]
        params: list[Any] = [now_ts(), added_msgs]
        if last_msg_id is not None:
            sets.append("last_msg_id=MAX(last_msg_id, ?)")
            params.append(last_msg_id)
        if backfilled is not None:
            sets.append("backfilled=?")
            params.append(1 if backfilled else 0)
        params.append(username.lower())
        await self.conn.execute(f"UPDATE channels SET {', '.join(sets)} WHERE username=?", params)
        await self.conn.commit()

    async def set_channel_status(self, username: str, status: str) -> None:
        if status not in VALID_STATUSES:
            raise ValueError(f"invalid status: {status}")
        await self.conn.execute(
            "UPDATE channels SET status=?, last_crawled_at=? WHERE username=?",
            (status, now_ts(), username.lower().lstrip("@")),
        )
        await self.conn.commit()

    async def record_failure(self, username: str, max_fail_count: int = 5) -> str:
        """Increment fail_count; mark 'error' after max_fail_count. Returns new status."""
        username = username.lower()
        await self.conn.execute(
            "UPDATE channels SET fail_count=fail_count+1, last_crawled_at=? WHERE username=?", (now_ts(), username)
        )
        await self.conn.execute(
            "UPDATE channels SET status='error' WHERE username=? AND fail_count>=? AND status='active'",
            (username, max_fail_count),
        )
        await self.conn.commit()
        ch = await self.get_channel(username)
        return ch.status if ch else "error"

    async def set_weight(self, username: str, weight: float) -> bool:
        cur = await self.conn.execute(
            "UPDATE channels SET weight=? WHERE username=?", (weight, username.lower().lstrip("@"))
        )
        await self.conn.commit()
        return cur.rowcount > 0

    async def request_crawl(self, username: str, priority: int = 100) -> None:
        await self.conn.execute(
            "UPDATE channels SET priority=?, last_crawled_at=NULL WHERE username=? AND status!='banned'",
            (priority, username.lower().lstrip("@")),
        )
        await self.conn.commit()

    async def next_channels_to_crawl(
        self, limit: int = 1, interval_seconds: int = 3600, error_retry_seconds: int = 86400
    ) -> list[Channel]:
        now = now_ts()
        cur = await self.conn.execute(
            """
            SELECT * FROM channels
            WHERE (status='active' AND (last_crawled_at IS NULL OR priority > 0 OR last_crawled_at <= ?))
               OR (status='error' AND last_crawled_at <= ?)
            ORDER BY priority DESC, (last_crawled_at IS NOT NULL), last_crawled_at ASC, created_at ASC
            LIMIT ?
            """,
            (now - interval_seconds, now - error_retry_seconds, limit),
        )
        return [Channel.from_row(r) for r in await cur.fetchall()]

    async def count_channels(self, status: str | None = None) -> int:
        if status:
            cur = await self.conn.execute("SELECT COUNT(*) FROM channels WHERE status=?", (status,))
        else:
            cur = await self.conn.execute("SELECT COUNT(*) FROM channels")
        row = await cur.fetchone()
        return int(row[0]) if row else 0

    async def channel_status_counts(self) -> dict[str, int]:
        cur = await self.conn.execute("SELECT status, COUNT(*) AS n FROM channels GROUP BY status")
        return {r["status"]: int(r["n"]) for r in await cur.fetchall()}

    async def channel_source_counts(self) -> dict[str, int]:
        cur = await self.conn.execute("SELECT source, COUNT(*) AS n FROM channels GROUP BY source")
        return {r["source"]: int(r["n"]) for r in await cur.fetchall()}

    async def pending_count(self) -> int:
        cur = await self.conn.execute(
            "SELECT COUNT(*) FROM channels WHERE status='active' AND (last_crawled_at IS NULL OR priority>0)"
        )
        row = await cur.fetchone()
        return int(row[0]) if row else 0

    async def list_channels(self, limit: int = 50) -> list[Channel]:
        cur = await self.conn.execute("SELECT * FROM channels ORDER BY weight DESC, subscribers DESC LIMIT ?", (limit,))
        return [Channel.from_row(r) for r in await cur.fetchall()]

    async def list_channels_page(
        self,
        filter_mode: str = "crawled",
        limit: int = 10,
        offset: int = 0,
        keyword: str = "",
        category: str | None = None,
    ) -> tuple[list[Channel], int]:
        """Paginated channel listing for /channels. Returns (channels, total_matching).

        filter_mode: crawled | queued | banned | all. Optional keyword matches username or title;
        optional category restricts to channels.category (empty category counts as 其他).
        """
        if filter_mode not in CHANNEL_LIST_FILTERS:
            filter_mode = "crawled"
        _, order = CHANNEL_LIST_FILTERS[filter_mode]
        where, params = self._mode_where(filter_mode, keyword)
        if category:
            where, params = self._apply_category(where, params, category)
        cur = await self.conn.execute(f"SELECT COUNT(*) FROM channels WHERE {where}", params)
        row = await cur.fetchone()
        total = int(row[0]) if row else 0
        cur = await self.conn.execute(
            f"SELECT * FROM channels WHERE {where} ORDER BY {order} LIMIT ? OFFSET ?",
            [*params, max(1, limit), max(0, offset)],
        )
        return [Channel.from_row(r) for r in await cur.fetchall()], total

    @staticmethod
    def _apply_category(where: str, params: list[Any], category: str) -> tuple[str, list[Any]]:
        if category == "其他":
            return f"({where}) AND category IN ('', ?)", [*params, category]
        return f"({where}) AND category=?", [*params, category]

    def _mode_where(self, filter_mode: str, keyword: str = "") -> tuple[str, list[Any]]:
        if filter_mode not in CHANNEL_LIST_FILTERS:
            filter_mode = "crawled"
        where, _ = CHANNEL_LIST_FILTERS[filter_mode]
        params: list[Any] = []
        keyword = (keyword or "").strip().lower().lstrip("@")
        if keyword:
            like = "%" + keyword.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
            where = f"({where}) AND (username LIKE ? ESCAPE '\\' OR LOWER(title) LIKE ? ESCAPE '\\')"
            params += [like, like]
        return where, params

    async def list_category_counts(self, filter_mode: str = "crawled", keyword: str = "") -> dict[str, int]:
        """Channel counts per category within a /channels filter mode."""
        where, params = self._mode_where(filter_mode, keyword)
        cur = await self.conn.execute(
            f"SELECT CASE WHEN category='' THEN '其他' ELSE category END AS cat, COUNT(*) AS n "
            f"FROM channels WHERE {where} GROUP BY cat ORDER BY n DESC, cat ASC",
            params,
        )
        return {r["cat"]: int(r["n"]) for r in await cur.fetchall()}

    async def all_weights(self) -> dict[str, float]:
        cur = await self.conn.execute("SELECT username, weight FROM channels")
        return {r["username"]: float(r["weight"]) for r in await cur.fetchall()}

    # ------------------------------------------------------------------ dedup hashes
    async def hash_seen(self, content_hash: str) -> bool:
        cur = await self.conn.execute("SELECT 1 FROM seen_hashes WHERE content_hash=?", (content_hash,))
        return await cur.fetchone() is not None

    async def add_hash(self, content_hash: str) -> bool:
        """Store hash. Returns True if it was new, False if already present."""
        cur = await self.conn.execute(
            "INSERT OR IGNORE INTO seen_hashes(content_hash, first_seen_at) VALUES (?,?)", (content_hash, now_ts())
        )
        await self.conn.commit()
        return cur.rowcount > 0

    async def count_hashes(self) -> int:
        cur = await self.conn.execute("SELECT COUNT(*) FROM seen_hashes")
        row = await cur.fetchone()
        return int(row[0]) if row else 0

    # ------------------------------------------------------------------ ban rules
    async def add_ban_rule(self, pattern: str, is_regex: bool = False) -> bool:
        pattern = pattern.strip()
        if not pattern:
            return False
        cur = await self.conn.execute(
            "INSERT OR IGNORE INTO ban_rules(pattern, is_regex, created_at) VALUES (?,?,?)",
            (pattern, 1 if is_regex else 0, now_ts()),
        )
        await self.conn.commit()
        return cur.rowcount > 0

    async def remove_ban_rule(self, pattern: str) -> bool:
        cur = await self.conn.execute("DELETE FROM ban_rules WHERE pattern=?", (pattern.strip(),))
        await self.conn.commit()
        return cur.rowcount > 0

    async def list_ban_rules(self) -> list[tuple[int, str, bool]]:
        cur = await self.conn.execute("SELECT id, pattern, is_regex FROM ban_rules ORDER BY id")
        return [(int(r["id"]), r["pattern"], bool(r["is_regex"])) for r in await cur.fetchall()]

    # ------------------------------------------------------------------ settings
    async def get_setting(self, key: str, default: str | None = None) -> str | None:
        cur = await self.conn.execute("SELECT value FROM settings WHERE key=?", (key,))
        row = await cur.fetchone()
        return row["value"] if row else default

    async def set_setting(self, key: str, value: str) -> None:
        await self.conn.execute(
            "INSERT INTO settings(key, value) VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (key, value),
        )
        await self.conn.commit()

    # ------------------------------------------------------------------ search sessions (callback data is limited to 64 bytes)
    async def create_session(self, user_id: int, query: str) -> str:
        sid = secrets.token_urlsafe(6)[:8]
        await self.conn.execute(
            "INSERT OR REPLACE INTO search_sessions(sid, user_id, query, created_at) VALUES (?,?,?,?)",
            (sid, user_id, query, now_ts()),
        )
        # keep table small
        await self.conn.execute("DELETE FROM search_sessions WHERE created_at < ?", (now_ts() - 7 * 86400,))
        await self.conn.commit()
        return sid

    async def get_session(self, sid: str) -> str | None:
        cur = await self.conn.execute("SELECT query FROM search_sessions WHERE sid=?", (sid,))
        row = await cur.fetchone()
        return row["query"] if row else None


def fingerprint(obj: Any) -> str:
    return hashlib.sha256(json.dumps(obj, sort_keys=True, ensure_ascii=False).encode()).hexdigest()
