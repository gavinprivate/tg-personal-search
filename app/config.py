"""Application settings loaded from environment variables / .env (pydantic-settings)."""
from __future__ import annotations

from functools import lru_cache
from pathlib import Path
from typing import Annotated, Any

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict


def _split_ids(value: Any) -> list[int]:
    if value is None or value == "":
        return []
    if isinstance(value, (list, tuple, set)):
        return [int(v) for v in value]
    text = str(value).replace(";", ",").replace(" ", ",")
    return [int(part) for part in text.split(",") if part.strip()]


def _split_strs(value: Any) -> list[str]:
    if value is None or value == "":
        return []
    if isinstance(value, (list, tuple, set)):
        return [str(v).strip() for v in value if str(v).strip()]
    return [p.strip() for p in str(value).replace(";", ",").split(",") if p.strip()]


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    # --- Telegram Bot ---
    bot_token: str = ""
    allowed_user_ids: Annotated[list[int], NoDecode] = Field(default_factory=list)

    # --- Storage ---
    data_dir: Path = Path("./data")
    sqlite_path: Path | None = None
    config_dir: Path = Path("./config")
    seeds_file: Path | None = None
    ban_rules_file: Path | None = None

    # --- Meilisearch ---
    meili_url: str = "http://127.0.0.1:7700"
    meili_master_key: str = ""
    meili_messages_index: str = "messages"
    meili_channels_index: str = "channels"

    # --- Crawler ---
    max_channels: int = 5000
    crawl_delay_seconds: float = 3.0
    crawl_jitter_seconds: float = 2.0
    crawl_interval_minutes: int = 60
    crawl_tick_seconds: float = 5.0
    backfill_pages: int = 3
    max_fail_count: int = 5
    error_retry_hours: int = 24
    http_timeout_seconds: float = 20.0
    http_max_retries: int = 4
    discover_bots: bool = False
    crawl_concurrency: int = 1
    user_agent: str = (
        "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/128.0 Safari/537.36"
    )

    # --- Filters ---
    min_text_length: int = 2
    dedup_enabled: bool = True

    # --- Bot UI ---
    page_size: int = 8
    search_max_hits: int = 200
    web_fallback_threshold: int = 3

    # --- Web fallback ---
    web_fallback_enabled: bool = True

    # --- Optional Telethon group listener ---
    enable_group_listener: bool = False
    tg_api_id: int | None = None
    tg_api_hash: str = ""
    tg_session_name: str = "listener"
    listen_chat_ids: Annotated[list[str], NoDecode] = Field(default_factory=list)

    log_level: str = "INFO"

    @field_validator("allowed_user_ids", mode="before")
    @classmethod
    def _v_ids(cls, v: Any) -> list[int]:
        return _split_ids(v)

    @field_validator("listen_chat_ids", mode="before")
    @classmethod
    def _v_chats(cls, v: Any) -> list[str]:
        return _split_strs(v)

    @field_validator("tg_api_id", mode="before")
    @classmethod
    def _v_api_id(cls, v: Any) -> Any:
        if v is None or (isinstance(v, str) and not v.strip()):
            return None
        return v

    @property
    def db_path(self) -> Path:
        return self.sqlite_path or (self.data_dir / "tgsearch.db")

    @property
    def seeds_path(self) -> Path:
        if self.seeds_file:
            return self.seeds_file
        custom = self.config_dir / "seeds.txt"
        return custom if custom.exists() else self.config_dir / "seeds.example.txt"

    @property
    def ban_rules_path(self) -> Path:
        return self.ban_rules_file or (self.config_dir / "default_ban_rules.txt")

    @property
    def telethon_session_path(self) -> Path:
        return self.data_dir / self.tg_session_name

    @property
    def group_listener_active(self) -> bool:
        return bool(self.enable_group_listener and self.tg_api_id and self.tg_api_hash)


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()
