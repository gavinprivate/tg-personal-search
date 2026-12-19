"""Optional MTProto listener for groups using Telethon.

Enabled only when ENABLE_GROUP_LISTENER=true AND TG_API_ID / TG_API_HASH are set.
It only listens to NEW messages (no aggressive history dumps). On first login
Telethon asks for the phone number and the login code interactively, so run it once with:

    docker compose run --rm crawler python -m app.group_listener --login
"""
from __future__ import annotations

import asyncio
import logging
import re
from typing import Any

from app.config import Settings
from app.db import Database
from app.filters import SpamFilter, classify_media, content_hash
from app.search import MeiliClient, group_message_to_doc

log = logging.getLogger("group_listener")

URL_RE = re.compile(r"https?://[^\s<>\"']+", re.IGNORECASE)


class GroupListener:
    def __init__(self, settings: Settings, db: Database, meili: MeiliClient, spam: SpamFilter):
        self.settings = settings
        self.db = db
        self.meili = meili
        self.spam = spam
        self.client: Any = None

    def _chat_filter(self) -> list[Any] | None:
        chats: list[Any] = []
        for c in self.settings.listen_chat_ids:
            c = c.strip()
            if not c:
                continue
            if re.fullmatch(r"-?\d+", c):
                chats.append(int(c))
            else:
                chats.append(c.lstrip("@"))
        return chats or None

    async def _handle(self, event: Any) -> None:
        try:
            if not (event.is_group or event.is_channel):
                return
            msg = event.message
            chat = await event.get_chat()
            text = msg.message or ""
            file_name = ""
            has_document = has_video = has_photo = False
            if msg.file is not None:
                file_name = getattr(msg.file, "name", None) or ""
                if msg.video or msg.video_note or msg.gif:
                    has_video = True
                elif msg.photo:
                    has_photo = True
                elif msg.document or msg.audio or msg.voice:
                    has_document = True
            urls = URL_RE.findall(text)
            media_type = classify_media(
                has_document=has_document, has_video=has_video, has_photo=has_photo, urls=urls
            )
            res = self.spam.check(text, has_media=bool(file_name or has_video or has_photo), extra=file_name)
            if res.blocked:
                return
            if self.settings.dedup_enabled:
                if not await self.db.add_hash(content_hash(text, file_name)):
                    return
            chat_username = getattr(chat, "username", None)
            doc = group_message_to_doc(
                chat_id=event.chat_id,
                chat_title=getattr(chat, "title", "") or "",
                chat_username=chat_username,
                msg_id=msg.id,
                text=text,
                date_ts=int(msg.date.timestamp()) if msg.date else 0,
                media_type=media_type,
                file_name=file_name,
                urls=urls,
            )
            banned = await self.db.get_channel(doc["channel"])
            if banned is not None and banned.status == "banned":
                return
            await self.meili.index_messages([doc])
        except Exception:
            log.exception("Failed to index group message")

    async def run(self, stop: asyncio.Event) -> None:
        from telethon import TelegramClient, events

        self.client = TelegramClient(
            str(self.settings.telethon_session_path), int(self.settings.tg_api_id or 0), self.settings.tg_api_hash
        )
        await self.client.connect()
        if not await self.client.is_user_authorized():
            log.error(
                "Telethon session not authorized. Run once interactively: "
                "docker compose run --rm crawler python -m app.group_listener --login"
            )
            await self.client.disconnect()
            return
        chats = self._chat_filter()
        self.client.add_event_handler(self._handle, events.NewMessage(chats=chats, incoming=True))
        log.info("Group listener started (chats=%s)", chats or "all joined groups/channels")
        await stop.wait()
        await self.client.disconnect()


async def _login() -> None:
    from telethon import TelegramClient

    from app.config import get_settings

    settings = get_settings()
    if not (settings.tg_api_id and settings.tg_api_hash):
        raise SystemExit("请先在 .env 中配置 TG_API_ID 和 TG_API_HASH")
    settings.data_dir.mkdir(parents=True, exist_ok=True)
    client = TelegramClient(str(settings.telethon_session_path), settings.tg_api_id, settings.tg_api_hash)
    await client.start()
    me = await client.get_me()
    print(f"登录成功: {getattr(me, 'username', None) or me.id}; session 已保存到 {settings.telethon_session_path}.session")
    await client.disconnect()


if __name__ == "__main__":
    import sys

    if "--login" in sys.argv:
        asyncio.run(_login())
    else:
        print("用法: python -m app.group_listener --login   (监听由 crawler 进程按配置自动启动)")

