"""Разбор ссылок на чаты/каналы/топики Telegram.

Поддерживается:
- https://t.me/username
- https://t.me/username/<message_id>
- https://t.me/username/<topic_id>/<message_id>   (форум-топик)
- https://t.me/c/<internal_id>
- https://t.me/c/<internal_id>/<message_id>
- https://t.me/c/<internal_id>/<topic_id>/<message_id>
- https://t.me/+<invite_hash> и https://t.me/joinchat/<hash>
- tg://resolve?domain=<username>
- просто @username или username
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Literal

Kind = Literal["username", "internal", "invite", "unknown"]


@dataclass(frozen=True)
class ParsedChatLink:
    """
    Результат разбора ссылки: вид (username/internal/invite), адрес и опциональный топик/сообщение.
    """
    kind: Kind
    # Для username: "@name"; для internal: "-100<id>"; для invite: хэш приглашения.
    peer_hint: str | None
    topic_id: int | None = None
    message_id: int | None = None
    raw: str = ""


_URL_RE = re.compile(r"https?://[^\s]+|tg://[^\s]+|@[A-Za-z0-9_]{3,}")
_USERNAME_RE = re.compile(r"^[A-Za-z0-9_]{3,}$")


def extract_first_link(text: str) -> str | None:
    """Достаёт первую ссылку/@username из текста (в т.ч. из пересылки)."""
    if not text:
        return None
    match = _URL_RE.search(text)
    return match.group(0) if match else None


def _is_num(segment: str) -> bool:
    """
    True, если сегмент пути ссылки состоит только из цифр.
    """
    return segment.isdigit()


def parse_chat_link(raw: str) -> ParsedChatLink:
    """
    Разбирает t.me-ссылку, tg://resolve или @username в ParsedChatLink.
    """
    if not raw:
        return ParsedChatLink(kind="unknown", peer_hint=None, raw=raw)
    raw = raw.strip().rstrip(")>,.\"'\"")
    lowered = raw.lower()

    # tg://resolve?domain=...
    if lowered.startswith("tg://resolve"):
        match = re.search(r"[?&]domain=([A-Za-z0-9_]+)", raw)
        if match:
            return ParsedChatLink("username", f"@{match.group(1)}", raw=raw)
        return ParsedChatLink("unknown", None, raw=raw)

    # Обычный tg://... — не поддерживаем, пусть пользователь пришлёт t.me-ссылку.
    if lowered.startswith("tg://"):
        return ParsedChatLink("unknown", None, raw=raw)

    # @username или голый username
    if raw.startswith("@"):
        name = raw[1:]
        if _USERNAME_RE.match(name):
            return ParsedChatLink("username", f"@{name}", raw=raw)
        return ParsedChatLink("unknown", None, raw=raw)
    if _USERNAME_RE.match(raw) and not raw[0].isdigit():
        return ParsedChatLink("username", f"@{raw}", raw=raw)

    # t.me/... (http(s):// необязателен при распознавании хоста ниже)
    path = raw
    for prefix in ("https://t.me/", "http://t.me/", "t.me/"):
        if lowered.startswith(prefix):
            path = raw[len(prefix):]
            break
    else:
        return ParsedChatLink("unknown", None, raw=raw)

    path = path.split("?", 1)[0].split("#", 1)[0].strip("/")
    segments = [s for s in path.split("/") if s]

    if not segments:
        return ParsedChatLink("unknown", None, raw=raw)

    # Приглашения
    if segments[0] in ("+", "joinchat") or (
        segments[0].startswith("+") and len(segments[0]) > 1
    ):
        invite_hash = segments[0].lstrip("+")
        if segments[0] == "joinchat":
            invite_hash = segments[1] if len(segments) > 1 else ""
        if invite_hash:
            return ParsedChatLink("invite", invite_hash, raw=raw)
        return ParsedChatLink("unknown", None, raw=raw)
    if segments[0].startswith("+"):
        return ParsedChatLink("invite", segments[0][1:], raw=raw)

    # t.me/c/<internal_id>[/<topic_id>/<message_id> | /<message_id>]
    if segments[0] == "c":
        if len(segments) < 2 or not _is_num(segments[1]):
            return ParsedChatLink("unknown", None, raw=raw)
        peer = f"-100{segments[1]}"
        if len(segments) == 3 and _is_num(segments[2]):
            return ParsedChatLink("internal", peer, message_id=int(segments[2]), raw=raw)
        if len(segments) >= 4 and _is_num(segments[2]) and _is_num(segments[3]):
            return ParsedChatLink(
                "internal", peer, topic_id=int(segments[2]), message_id=int(segments[3]), raw=raw
            )
        return ParsedChatLink("internal", peer, raw=raw)

    # t.me/<username>[/<topic_id>/<message_id> | /<message_id>]
    username = segments[0]
    if not _USERNAME_RE.match(username):
        return ParsedChatLink("unknown", None, raw=raw)
    peer = f"@{username}"
    if len(segments) == 2 and _is_num(segments[1]):
        return ParsedChatLink("username", peer, message_id=int(segments[1]), raw=raw)
    if len(segments) >= 3 and _is_num(segments[1]) and _is_num(segments[2]):
        return ParsedChatLink(
            "username", peer, topic_id=int(segments[1]), message_id=int(segments[2]), raw=raw
        )
    return ParsedChatLink("username", peer, raw=raw)