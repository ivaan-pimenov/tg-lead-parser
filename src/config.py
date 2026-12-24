from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field
from pydantic_settings import BaseSettings, SettingsConfigDict  

class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    tg_api_id: int
    tg_api_hash: str
    tg_session_file: Path = Path("data/telethon_tech.session")

    alert_bot_token: str
    alert_target_user_id: int

    timezone: str = "Asia/Ho_Chi_Minh"
    poll_interval_minutes: int = 15
    lookback_buffer_minutes: int = 5
    active_start_hour: int = 7  
    active_end_hour: int = 2

    chats_config_path: Path = Path("config/chats.json")
    keywords_config_path: Path = Path("config/keywords.json")   
    db_path: Path = Path("data/parser.sqlite3")
    log_level: str = "INFO"

    notify_on_empty_run: bool = True
    empty_notify_silent: bool = True
    empty_notify_interval_minutes: int = 60


class ChatTarget(BaseModel):
    name: str
    peer: str | int
    topic_id: int | None = None
    enabled: bool = True


class ChatsConfig(BaseModel):
    chats: list[ChatTarget] = Field(default_factory=list)


class MatchingConfig(BaseModel):
    require_request_marker: bool = True
    case_sensitive: bool = False
    normalize_yo: bool = True


class KeywordsConfig(BaseModel):
    request_markers: list[str] = Field(default_factory=list)
    services: dict[str, list[str]] = Field(default_factory=dict)
    stop_words: list[str] = Field(default_factory=list)
    matching: MatchingConfig = Field(default_factory=MatchingConfig)


def _load_json(path: Path) -> dict[str, Any]:
    with path.open("r", encoding="utf-8") as f:
        return json.load(f)

def load_chats_config(path: Path) -> ChatsConfig:
    return ChatsConfig.model_validate(_load_json(path))

def load_keywords_config(path: Path) -> KeywordsConfig:
    return KeywordsConfig.model_validate(_load_json(path))