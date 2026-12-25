"""Бот-приёмник для добавления чатов/каналов в config/chats.json.

Запускается ОТДЕЛЬНО от парсера (main.py делает один проход, а этому
боту нужен постоянный цикл опроса Bot API):

    .venv/bin/python -m src.chat_intake_bot

Как пользоваться:
1. Перешлите боту ссылку вида https://t.me/username, https://t.me/c/...,
   ссылку на топик (https://t.me/username/<topic>/<msg>) или приглашение
   https://t.me/+hash. Ссылку можно прислать обычным сообщением.
2. Бот разрешает ссылку через MTProto-сессию (тот же ALERT_BOT_TOKEN,
   тот же tg_session_file) и показывает на проверку: название, peer,
   тип, число участников, топик.
3. Только после нажатия «✅ Добавить» запись пишется в chats.json.
   Отклонить можно кнопкой «❌ Отклонить» или /cancel.

Для приглашений по хэшу бот сначала спросит, можно ли присоединиться
к чату от имени технического аккаунта (без этого сущность не разрешить).
Команды: /start, /help, /list, /pending, /cancel.
Доступ — только у ALERT_TARGET_USER_ID.
"""
from __future__ import annotations

import asyncio
import html
import json
import logging
import os
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import httpx
from telethon import TelegramClient
from telethon.errors import FloodWaitError, RPCError
from telethon.tl.types import Channel, Chat, User

from src.chat_link import ParsedChatLink, extract_first_link, parse_chat_link
from src.chats_store import append_chat, is_duplicate, load_chats_for_display
from src.config import Settings, load_chats_config

logger = logging.getLogger("tg_lead_parser.intake")

PENDING_FILE = Path("data/pending_chats.json")
GET_UPDATES_TIMEOUT = 30


@dataclass
class ChatCandidate:
    """
    Данные о чате на проверке: название, peer, тип, число участников и топик.
    """
    name: str
    peer: str | int
    topic_id: int | None = None
    entity_type: str = ""
    members_count: int | None = None
    username: str | None = None


@dataclass
class PendingEntry:
    """
    Ожидающее подтверждение добавление: исходная ссылка, кандидат или запрос на присоединение по приглашению.
    """
    source_url: str
    created_at_utc: str = field(
        default_factory=lambda: datetime.now(timezone.utc).isoformat()
    )
    needs_join: bool = False
    invite_hash: str | None = None
    candidate: ChatCandidate | None = None


# ---------------------------------------------------------------- pending I/O

def _load_pending() -> dict[str, PendingEntry]:
    """
    Читает ожидающие добавления из data/pending_chats.json (пустой словарь, если файла нет).
    """
    if not PENDING_FILE.exists():
        return {}
    try:
        data = json.loads(PENDING_FILE.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        logger.exception("Cannot read %s, starting fresh", PENDING_FILE)
        return {}
    result: dict[str, PendingEntry] = {}
    for key, raw in data.items():
        cand = raw.get("candidate")
        result[key] = PendingEntry(
            source_url=raw.get("source_url", ""),
            created_at_utc=raw.get("created_at_utc", ""),
            needs_join=bool(raw.get("needs_join", False)),
            invite_hash=raw.get("invite_hash"),
            candidate=ChatCandidate(**cand) if cand else None,
        )
    return result


def _save_pending(pending: dict[str, PendingEntry]) -> None:
    """
    Атомарно сохраняет ожидающие добавления в data/pending_chats.json.
    """
    PENDING_FILE.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        key: {
            "source_url": e.source_url,
            "created_at_utc": e.created_at_utc,
            "needs_join": e.needs_join,
            "invite_hash": e.invite_hash,
            "candidate": asdict(e.candidate) if e.candidate else None,
        }
        for key, e in pending.items()
    }
    tmp = PENDING_FILE.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, PENDING_FILE)


# ---------------------------------------------------------------- Bot API

class BotApi:
    """
    Тонкий клиент Bot API на httpx: отправка сообщений, ответы на callback-запросы и getUpdates.
    """
    def __init__(self, token: str) -> None:
        """Сохраняет базовый URL Bot API для этого токена."""
        self.base = f"https://api.telegram.org/bot{token}"

    async def _post(self, method: str, payload: dict[str, Any], *, timeout: float = 20.0) -> dict[str, Any]:
        """
        POST-запрос к одному методу Bot API с проверкой поля ok.
        """
        async with httpx.AsyncClient(timeout=timeout) as client:
            resp = await client.post(f"{self.base}/{method}", json=payload)
            resp.raise_for_status()
            data = resp.json()
        if not data.get("ok"):
            raise RuntimeError(f"{method} failed: {data.get('description')}")
        return data.get("result") or {}

    async def send_message(
        self,
        chat_id: int,
        text: str,
        *,
        reply_markup: dict[str, Any] | None = None,
    ) -> None:
        """
        Отправляет сообщение пользователю (необязательно — с inline-клавиатурой).
        """
        payload: dict[str, Any] = {
            "chat_id": chat_id,
            "text": text,
            "parse_mode": "HTML",
            "link_preview_options": {"is_disabled": True},
        }
        if reply_markup:
            payload["reply_markup"] = reply_markup
        await self._post("sendMessage", payload)

    async def answer_callback(self, callback_id: str, text: str | None = None) -> None:
        """
        Подтверждает нажатие на inline-кнопку (с необязательным всплывающим текстом).
        """
        await self._post("answerCallbackQuery", {"callback_query_id": callback_id, "text": text})

    async def get_updates(self, offset: int, timeout: int = GET_UPDATES_TIMEOUT) -> list[dict[str, Any]]:
        """
        Долгий опрос getUpdates: ждёт новые сообщения/нажатия до timeout секунд.
        """
        result = await self._post(
            "getUpdates",
            {"offset": offset, "timeout": timeout, "allowed_updates": ["message", "callback_query"]},
            timeout=timeout + 10,
        )
        return result if isinstance(result, list) else []


def _keyboard(*, rows: list[list[tuple[str, str]]]) -> dict[str, Any]:
    """
    Собирает inline-клавиатуру из строк (label, callback_data).
    """
    return {
        "inline_keyboard": [
            [{"text": label, "callback_data": action} for label, action in row] for row in rows
        ]
    }


# ---------------------------------------------------------------- разрешение сущности

async def _get_entity_with_flood_guard(client: TelegramClient, peer: str | int) -> Any:
    """
    get_entity с повторными попытками при FloodWait (до 3 попыток).
    """
    for attempt in range(1, 4):
        try:
            return await client.get_entity(peer)
        except FloodWaitError as exc:
            logger.warning("FloodWait on get_entity(%s): %ss", peer, exc.seconds)
            await asyncio.sleep(int(exc.seconds) + 2)
    raise RuntimeError(f"Не удалось разрешить {peer} после повторных попыток")


def _canonical_peer(entity: Any, fallback: str | int) -> str | int:
    """username, если есть; иначе -100<id> для групп/каналов, -<id> для обычной группы."""
    username = getattr(entity, "username", None)
    if username:
        return f"@{username}"
    entity_id = int(entity.id)
    if isinstance(entity, (Channel, Chat)):
        if getattr(entity, "megagroup", False) or getattr(entity, "broadcast", False):
            return f"-100{entity_id}"
        return -entity_id
    return fallback


def _entity_type(entity: Any) -> str:
    """
    Человекочитаемый тип сущности: канал, супергруппа или группа.
    """
    if isinstance(entity, Channel):
        if getattr(entity, "broadcast", False):
            return "канал"
        if getattr(entity, "megagroup", False):
            return "супергруппа"
        return "мегагруппа/канал"
    if isinstance(entity, Chat):
        return "группа"
    return type(entity).__name__


def _describe_entity(entity: Any, parsed: ParsedChatLink, *, join_hash: str | None = None) -> ChatCandidate:
    """
    Превращает сущность Telethon + разобранную ссылку в ChatCandidate для проверки.
    """
    if isinstance(entity, User):
        raise ValueError("Ссылка ведёт на пользователя, а не на чат/канал.")
    name = getattr(entity, "title", None) or getattr(entity, "username", None) or str(entity.id)
    peer = _canonical_peer(entity, parsed.peer_hint or entity.id)
    members = getattr(entity, "participants_count", None)
    return ChatCandidate(
        name=str(name),
        peer=peer,
        topic_id=parsed.topic_id,
        entity_type=_entity_type(entity),
        members_count=int(members) if isinstance(members, int) else None,
        username=getattr(entity, "username", None),
    )


def _format_candidate(c: ChatCandidate, source_url: str) -> str:
    """
    Формирует HTML-сообщение с данными чата для кнопки «Добавить/Отклонить».
    """
    lines = [
        "<b>Проверьте перед добавлением:</b>",
        f"Название: <b>{html.escape(c.name)}</b>",
        f"Peer: <code>{html.escape(str(c.peer))}</code>",
        f"Тип: {html.escape(c.entity_type)}",
    ]
    if c.members_count is not None:
        lines.append(f"Участников: {c.members_count}")
    if c.username:
        lines.append(f"Username: @{html.escape(c.username)}")
    if c.topic_id is not None:
        lines.append(f"Топик: <code>{c.topic_id}</code>")
    lines.append(f"Источник: <code>{html.escape(source_url)}</code>")
    return "\n".join(lines)


# ---------------------------------------------------------------- основной цикл

class IntakeBot:
    """
    Бот-приёмник: принимает ссылки, показывает их на проверку и пишет в chats.json только по кнопке.
    """
    def __init__(self, settings: Settings) -> None:
        """Собирает Bot API и MTProto-клиент из настроек (та же сессия, что у парсера)."""
        self.settings = settings
        self.api = BotApi(settings.alert_bot_token)
        self.client = TelegramClient(
            str(settings.tg_session_file), settings.tg_api_id, settings.tg_api_hash
        )
        self.pending = _load_pending()

    def _authorized(self, user_id: int | None) -> bool:
        """
        True, только если отправитель — разрешённый пользователь ALERT_TARGET_USER_ID.
        """
        return user_id == self.settings.alert_target_user_id

    def _store_pending(self, chat_id: int, entry: PendingEntry) -> None:
        """
        Сохраняет ожидающее добавление для этого chat_id и пишет его на диск.
        """
        self.pending[str(chat_id)] = entry
        _save_pending(self.pending)

    def _drop_pending(self, chat_id: int) -> None:
        """
        Удаляет ожидающее добавление для chat_id (после одобрения, отказа или /cancel).
        """
        if str(chat_id) in self.pending:
            del self.pending[str(chat_id)]
            _save_pending(self.pending)

    # ----- команды и сообщения -----

    async def _handle_command(self, chat_id: int, text: str) -> None:
        """
        Обрабатывает команды /start, /help, /list, /pending и /cancel.
        """
        cmd = text.split()[0].lower().split("@")[0]
        if cmd in ("/start", "/help"):
            await self.api.send_message(
                chat_id,
                "<b>Добавление чатов</b>\n\n"
                "Перешлите сюда ссылку на чат или канал "
                "(например, <code>https://t.me/username</code>, "
                "<code>https://t.me/c/...</code> или ссылка на топик).\n"
                "Я покажу данные на проверку, и добавлю в <code>chats.json</code> "
                "только после нажатия «✅ Добавить».",
            )
        elif cmd == "/cancel":
            self._drop_pending(chat_id)
            await self.api.send_message(chat_id, "Текущее ожидание отменено.")
        elif cmd == "/pending":
            entry = self.pending.get(str(chat_id))
            if entry and entry.candidate:
                await self.api.send_message(chat_id, _format_candidate(entry.candidate, entry.source_url))
            elif entry and entry.needs_join:
                await self.api.send_message(chat_id, "Ожидает: подтверждение присоединения по приглашению.")
            else:
                await self.api.send_message(chat_id, "Нет ожидающих добавлений.")
        elif cmd == "/list":
            cfg = load_chats_for_display(self.settings.chats_config_path)
            if not cfg.chats:
                await self.api.send_message(chat_id, "В chats.json пока нет чатов.")
                return
            lines = ["<b>Чаты в chats.json:</b>"]
            for chat in cfg.chats:
                topic = f", топик {chat.topic_id}" if chat.topic_id is not None else ""
                status = "" if chat.enabled else " (отключён)"
                lines.append(f"• {html.escape(chat.name)} — <code>{html.escape(str(chat.peer))}</code>{topic}{status}")
            await self.api.send_message(chat_id, "\n".join(lines))

    async def _handle_link(self, chat_id: int, text: str) -> None:
        """
        Разбирает присланную ссылку, разрешает сущность и показывает её на подтверждение.
        """
        raw = extract_first_link(text)
        if not raw:
            await self.api.send_message(
                chat_id,
                "Не нашёл ссылки. Пришлите, например, https://t.me/username "
                "или https://t.me/c/123456789",
            )
            return
        parsed = parse_chat_link(raw)
        if parsed.kind == "unknown":
            await self.api.send_message(chat_id, f"Не понял ссылку: <code>{html.escape(raw)}</code>")
            return

        if parsed.kind == "invite":
            assert parsed.peer_hint
            self._store_pending(
                chat_id,
                PendingEntry(source_url=raw, needs_join=True, invite_hash=parsed.peer_hint),
            )
            await self.api.send_message(
                chat_id,
                "Это приглашение по хэшу — без присоединения чат не разрешится.\n"
                "Присоединиться к нему от имени технического аккаунта?",
                reply_markup=_keyboard(rows=[[("✅ Присоединиться", "chat_join"), ("❌ Отмена", "chat_cancel")]]),
            )
            return

        try:
            entity = await _get_entity_with_flood_guard(self.client, parsed.peer_hint)  # type: ignore[arg-type]
            candidate = _describe_entity(entity, parsed)
        except Exception as exc:
            logger.exception("Resolve failed for %s", raw)
            await self.api.send_message(
                chat_id,
                f"Не удалось разрешить <code>{html.escape(raw)}</code>:\n{html.escape(str(exc))}",
            )
            return

        if is_duplicate(load_chats_config(self.settings.chats_config_path), candidate.peer, candidate.topic_id):
            await self.api.send_message(chat_id, "Такой чат (с таким топиком) уже есть в chats.json.")
            return

        self._store_pending(chat_id, PendingEntry(source_url=raw, candidate=candidate))
        await self.api.send_message(
            chat_id,
            _format_candidate(candidate, raw),
            reply_markup=_keyboard(rows=[[("✅ Добавить", "chat_add"), ("❌ Отклонить", "chat_reject")]]),
        )

    async def _handle_callback(self, cb: dict[str, Any]) -> None:
        """
        Обрабатывает нажатия inline-кнопок: добавление, отказ, присоединение по приглашению.
        """
        cb_id = cb.get("id", "")
        user = cb.get("from") or {}
        chat = ((cb.get("message") or {}).get("chat") or {})
        chat_id = chat.get("id")
        action = cb.get("data", "")
        if not self._authorized(user.get("id")) or not isinstance(chat_id, int):
            await self.api.answer_callback(cb_id, "Нет доступа.")
            return
        try:
            if action == "chat_add":
                entry = self.pending.get(str(chat_id))
                if not entry or not entry.candidate:
                    await self.api.answer_callback(cb_id, "Нет ожидающего добавления.")
                    return
                c = entry.candidate
                added = append_chat(
                    self.settings.chats_config_path,
                    name=c.name,
                    peer=c.peer,
                    topic_id=c.topic_id,
                )
                self._drop_pending(chat_id)
                await self.api.answer_callback(cb_id, "Добавлено." if added else "Уже есть.")
                await self.api.send_message(
                    chat_id,
                    "✅ Добавлено в chats.json:\n"
                    f"<b>{html.escape(c.name)}</b> — <code>{html.escape(str(c.peer))}</code>"
                    + (f", топик {c.topic_id}" if c.topic_id is not None else ""),
                )
            elif action in ("chat_reject", "chat_cancel"):
                self._drop_pending(chat_id)
                await self.api.answer_callback(cb_id, "Отклонено.")
                await self.api.send_message(chat_id, "❌ Добавление отменено.")
            elif action == "chat_join":
                entry = self.pending.get(str(chat_id))
                if not entry or not entry.invite_hash:
                    await self.api.answer_callback(cb_id, "Нет ожидающего приглашения.")
                    return
                try:
                    entity = await self.client.import_chat_invite_link(entry.invite_hash)
                except Exception as exc:
                    logger.exception("Invite join failed")
                    self._drop_pending(chat_id)
                    await self.api.answer_callback(cb_id, "Не удалось присоединиться.")
                    await self.api.send_message(chat_id, f"Ошибка присоединения: {html.escape(str(exc))}")
                    return
                # topic_id из приглашения не берём — если нужен топик, пользователь
                # пришлёт отдельную ссылку на топик.
                parsed = ParsedChatLink("internal", None, raw=entry.source_url)
                candidate = _describe_entity(entity, parsed)
                if is_duplicate(load_chats_config(self.settings.chats_config_path), candidate.peer, candidate.topic_id):
                    self._drop_pending(chat_id)
                    await self.api.answer_callback(cb_id, "Уже есть.")
                    await self.api.send_message(chat_id, "Такой чат уже есть в chats.json.")
                    return
                self._store_pending(chat_id, PendingEntry(source_url=entry.source_url, candidate=candidate))
                await self.api.answer_callback(cb_id, "Присоединился, проверьте данные.")
                await self.api.send_message(
                    chat_id,
                    _format_candidate(candidate, entry.source_url),
                    reply_markup=_keyboard(rows=[[("✅ Добавить", "chat_add"), ("❌ Отклонить", "chat_reject")]]),
                )
            else:
                await self.api.answer_callback(cb_id)
        except Exception:
            logger.exception("Callback %s failed", action)
            await self.api.answer_callback(cb_id, "Ошибка, см. логи бота.")

    # ----- цикл -----

    async def run(self) -> None:
        """
        Главный цикл: держит MTProto-сессию и опрашивает getUpdates, пока процесс жив.
        """
        async with self.client:
            offset = 0
            logger.info("Chat intake bot started (target user=%s)", self.settings.alert_target_user_id)
            while True:
                try:
                    updates = await self.api.get_updates(offset)
                except Exception:
                    logger.exception("getUpdates failed, retrying in 5s")
                    await asyncio.sleep(5)
                    continue
                for update in updates:
                    offset = int(update.get("update_id", offset - 1)) + 1
                    try:
                        if "callback_query" in update:
                            await self._handle_callback(update["callback_query"])
                        elif "message" in update:
                            msg = update["message"]
                            if not self._authorized((msg.get("from") or {}).get("id")):
                                continue
                            text = msg.get("text") or msg.get("caption") or ""
                            if text.startswith("/"):
                                await self._handle_command(int(msg["chat"]["id"]), text)
                            elif text:
                                await self._handle_link(int(msg["chat"]["id"]), text)
                    except FloodWaitError as exc:
                        logger.warning("FloodWait: sleeping %ss", exc.seconds)
                        await asyncio.sleep(int(exc.seconds) + 2)
                    except RPCError:
                        logger.exception("RPC error while handling update")
                    except Exception:
                        logger.exception("Failed to handle update %s", update.get("update_id"))


def main() -> None:
    """
    Точка входа бота: настройки, логирование, запуск цикла IntakeBot.run().
    """
    settings = Settings()
    logging.basicConfig(
        level=getattr(logging, settings.log_level.upper(), logging.INFO),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    asyncio.run(IntakeBot(settings).run())


if __name__ == "__main__":
    main()