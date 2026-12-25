"""Безопасное чтение/добавление записей в config/chats.json.

Запись делается атомарно (tmp-файл + os.replace), чтобы бот-приёмник
не повредил конфиг при обрыве. Дубликат определяется по нормализованному
peer + topic_id: один и тот же чат с другим топиком — это отдельная запись.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

from src.config import ChatsConfig, load_chats_config


def normalize_peer_key(peer: str | int) -> str:
    """@Fem_Vietnam / fem_vietnam -> '@fem_vietnam'; -100123 / 123 -> '-100123'."""
    if isinstance(peer, int):
        raw = str(peer)
        return raw if raw.startswith("-100") else f"-100{raw.lstrip('-')}"
    value = peer.strip()
    if value.startswith("@"):
        return f"@{value[1:].lower()}"
    if value.startswith("-100") and value[3:].isdigit():
        return value
    if value.lstrip("-").isdigit():
        return f"-100{value.lstrip('-')}"
    return value.lower()


def is_duplicate(cfg: ChatsConfig, peer: str | int, topic_id: int | None) -> bool:
    """
    True, если в конфиге уже есть запись с таким peer и topic_id.
    """
    key = normalize_peer_key(peer)
    return any(
        normalize_peer_key(chat.peer) == key and chat.topic_id == topic_id
        for chat in cfg.chats
    )


def append_chat(
    path: Path,
    *,
    name: str,
    peer: str | int,
    topic_id: int | None = None,
) -> bool:
    """Добавляет чат в chats.json. False, если такой peer+topic уже есть."""
    cfg = load_chats_config(path)
    if is_duplicate(cfg, peer, topic_id):
        return False

    data: dict[str, Any] = json.loads(path.read_text(encoding="utf-8"))
    chats = data.setdefault("chats", [])
    entry: dict[str, Any] = {
        "name": name.strip(),
        "peer": peer,
        "topic_id": topic_id,
        "enabled": True,
    }
    chats.append(entry)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(
        json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    os.replace(tmp, path)
    return True


def load_chats_for_display(path: Path) -> ChatsConfig:
    """
    Загружает chats.json для показа пользователю (обёртка над load_chats_config).
    """
    return load_chats_config(path)