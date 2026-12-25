from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timedelta, timezone
from typing import Any

import httpx
from telethon import TelegramClient
from telethon.errors import (
    ChannelPrivateError,
    ChatAdminRequiredError,
    FloodWaitError,
    RPCError,
    UserBannedInChannelError,
)
from telethon.tl.types import Message, User

from src.config import ChatTarget, Settings, load_chats_config, load_keywords_config
from src.db import Storage
from src.filters import AlertCandidate, FilterMatch, LeadFilter, build_digest_messages
from src.schedule import compute_lookback_cutoff, is_within_active_window, local_now

logger = logging.getLogger("tg_lead_parser")

EMPTY_NOTIFY_KEY = "last_empty_notify_utc"


def _parse_peer(peer: str | int) -> str | int:
    """
    Преобразует peer из конфига в то, что понимает Telethon: число для id или строка для @username.
    """
    if isinstance(peer, int):
        return peer
    stripped = peer.strip()
    if stripped.startswith("-100") and stripped[1:].isdigit():
        return int(stripped)
    if stripped.isdigit():
        return int(stripped)
    return stripped.lstrip("@") if stripped.startswith("@") else stripped


def _extract_topic_id(message: Message) -> int | None:
    """Определяет ID топика (forum topic) для сообщения в супергруппе."""
    reply = getattr(message, "reply_to", None)
    if reply is None:
        return None
    if getattr(reply, "forum_topic", False):
        top_id = getattr(reply, "reply_to_top_id", None)
        if top_id is not None:
            return int(top_id)
        msg_id = getattr(reply, "reply_to_msg_id", None)
        if msg_id is not None:
            return int(msg_id)
    top_id = getattr(reply, "reply_to_top_id", None)
    return int(top_id) if top_id is not None else None


def _extract_internal_channel_id(entity: Any, fallback_peer: str | int) -> str | None:
    """Возвращает внутренний ID канала/супергруппы без префикса -100 для ссылок t.me/c/..."""
    entity_id = getattr(entity, "id", None)
    if entity_id is not None:
        return str(abs(int(entity_id)))
    if isinstance(fallback_peer, int):
        raw = str(fallback_peer)
        if raw.startswith("-100"):
            return raw[4:]
        return str(abs(fallback_peer))
    return None


def build_message_url(
    entity: Any,
    fallback_peer: str | int,
    message_id: int,
    topic_id: int | None = None,
) -> str:
    """
    Собирает человеческую ссылку на сообщение: по username или по внутреннему id.
    """
    username = getattr(entity, "username", None)
    if username:
        if topic_id is not None:
            return f"https://t.me/{username}/{topic_id}/{message_id}"
        return f"https://t.me/{username}/{message_id}"

    internal_id = _extract_internal_channel_id(entity, fallback_peer)
    if internal_id:
        if topic_id is not None:
            return f"https://t.me/c/{internal_id}/{topic_id}/{message_id}"
        return f"https://t.me/c/{internal_id}/{message_id}"

    return f"tg://openmessage?peer={fallback_peer}&message_id={message_id}"


async def _fetch_entity_with_flood_guard(
    client: TelegramClient,
    peer: str | int,
    max_retries: int = 3,
) -> Any:
    """
    get_entity с повторными попытками при FloodWait (ждёт время, указанное Telegram).
    """
    parsed = _parse_peer(peer)
    for attempt in range(1, max_retries + 1):
        try:
            return await client.get_entity(parsed)
        except FloodWaitError as exc:
            wait_seconds = int(exc.seconds) + 2
            logger.warning(
                "FloodWaitError on get_entity(%s): sleeping %ss (attempt %s/%s)",
                peer,
                wait_seconds,
                attempt,
                max_retries,
            )
            await asyncio.sleep(wait_seconds)
    raise RuntimeError(f"Failed to resolve entity for {peer} after {max_retries} retries")


async def _scan_chat_messages(
    client: TelegramClient,
    chat: ChatTarget,
    cutoff_utc: datetime,
    lead_filter: LeadFilter,
    max_flood_retries: int = 3,
    max_messages: int = 1500,
) -> list[AlertCandidate]:
    """
    Проходит сообщения одного чата от новых к старым до нижней границы окна и возвращает совпадения фильтра.
    """
    entity = await _fetch_entity_with_flood_guard(
        client, chat.peer, max_retries=max_flood_retries
    )
    if isinstance(entity, User):
        logger.warning("Peer %s resolved to User, skipping chat scan", chat.name)
        return []

    chat_peer_key = str(
        f"-100{entity.id}"
        if getattr(entity, "megagroup", False) or getattr(entity, "broadcast", False)
        else chat.peer
    )

    valid_topic_id: int | None = None
    if chat.topic_id is not None:
        if chat.topic_id > 0:
            valid_topic_id = chat.topic_id
        else:
            logger.warning(
                "Invalid topic_id=%s for chat '%s' (%s); scanning without reply_to",
                chat.topic_id,
                chat.name,
                chat.peer,
            )

    found: list[AlertCandidate] = []
    retries = 0

    while True:
        try:
            iter_kwargs: dict[str, Any] = {
                "limit": 200,
            }
            if valid_topic_id is not None:
                iter_kwargs["reply_to"] = valid_topic_id

            found.clear()
            fetched = 0
            async for msg in client.iter_messages(entity, **iter_kwargs):
                if not isinstance(msg, Message):
                    continue
                fetched += 1
                if fetched > max_messages:
                    logger.warning(
                        "Reached max_messages=%s on chat '%s', stopping scan",
                        max_messages,
                        chat.name,
                    )
                    break

                msg_dt = msg.date
                if msg_dt is not None:
                    if msg_dt.tzinfo is None:
                        msg_dt = msg_dt.replace(tzinfo=timezone.utc)
                    if msg_dt < cutoff_utc:
                        break

                text = msg.message or ""
                match = lead_filter.evaluate(text)
                if match is None:
                    continue

                msg_topic_id = _extract_topic_id(msg)
                effective_topic_id = msg_topic_id or valid_topic_id
                url = build_message_url(
                    entity=entity,
                    fallback_peer=chat.peer,
                    message_id=msg.id,
                    topic_id=effective_topic_id,
                )
                found.append(
                    AlertCandidate(
                        chat_name=chat.name,
                        chat_peer=chat_peer_key,
                        topic_id=effective_topic_id,
                        message_id=msg.id,
                        message_url=url,
                        text=text,
                        match=match,
                        message_date_utc=msg_dt,
                    )
                )
            logger.info(
                "Chat '%s' (%s): fetched=%s, matched=%s",
                chat.name,
                chat_peer_key,
                fetched,
                len(found),
            )
            return found

        except FloodWaitError as exc:
            retries += 1
            if retries > max_flood_retries:
                logger.error(
                    "FloodWaitError exceeded retries for chat '%s' (%s)",
                    chat.name,
                    chat.peer,
                )
                return []
            wait_seconds = int(exc.seconds) + 2
            logger.warning(
                "FloodWaitError reading '%s': sleeping %ss (retry %s/%s)",
                chat.name,
                wait_seconds,
                retries,
                max_flood_retries,
            )
            await asyncio.sleep(wait_seconds)
        except (ChannelPrivateError, ChatAdminRequiredError, UserBannedInChannelError) as exc:
            logger.warning("Access denied for '%s' (%s): %s", chat.name, chat.peer, exc)
            return []
        except RPCError as exc:
            logger.error("Telegram RPCError for '%s' (%s): %s", chat.name, chat.peer, exc)
            return []


def _build_empty_run_message(
    *,
    now_local: datetime,
    cutoff_local: datetime,
    chats_total: int,
    failed_chats: list[str],
) -> str:
    """
    Текст алерта «за проход ничего не найдено» с окном и списком недоступных чатов.
    """
    window_str = f"{cutoff_local.strftime('%H:%M')}–{now_local.strftime('%H:%M')}"
    lines = [
        "<b>Парсер отработал: новых заявок нет</b>",
        f"Время: {now_local.strftime('%Y-%m-%d %H:%M %Z')}",
        f"Окно: {window_str} | Чатов проверено: {chats_total}",
    ]
    if failed_chats:
        lines.append(f"Ошибки в чатах ({len(failed_chats)}): {', '.join(failed_chats)}")
    return "\n".join(lines)


async def send_bot_messages(
    bot_token: str,
    chat_id: int,
    texts: list[str],
    *,
    disable_notification: bool = False,
    max_retries: int = 4,
) -> None:
    """
    Отправляет список HTML-сообщений через Bot API, с повторами при 429 и 5xx.
    """
    url = f"https://api.telegram.org/bot{bot_token}/sendMessage"
    async with httpx.AsyncClient(timeout=20.0) as client:
        for text in texts:
            for attempt in range(1, max_retries + 1):
                resp = await client.post(
                    url,
                    json={
                        "chat_id": chat_id,
                        "text": text,
                        "parse_mode": "HTML",
                        "disable_notification": disable_notification,
                        "link_preview_options": {"is_disabled": True},
                    },
                )
                if resp.status_code == 429:
                    retry_after = 5
                    try:
                        payload = resp.json()
                        retry_after = int(
                            payload.get("parameters", {}).get("retry_after", 5)
                        )
                    except Exception:
                        pass
                    logger.warning("Bot API 429: sleeping %ss (attempt %s)", retry_after, attempt)
                    await asyncio.sleep(retry_after + 1)
                    continue

                if resp.status_code >= 500 and attempt < max_retries:
                    backoff = 2**attempt
                    logger.warning("Bot API %s: retrying in %ss", resp.status_code, backoff)
                    await asyncio.sleep(backoff)
                    continue

                resp.raise_for_status()
                break


async def run_once(settings: Settings, storage: Storage, lead_filter: LeadFilter) -> None:
    """
    Один проход парсера: по всем включённым чатам, дедупликация через БД, отправка дайджеста (или «пустого» алерта).
    """
    now = local_now(settings.timezone)
    if not is_within_active_window(
        now,
        start_hour=settings.active_start_hour,
        end_hour=settings.active_end_hour,
    ):
        logger.info("Outside active window (%s), skipping poll", now.isoformat())
        return

    cutoff_local = compute_lookback_cutoff(
        now,
        poll_interval_minutes=settings.poll_interval_minutes,
        buffer_minutes=settings.lookback_buffer_minutes,
    )
    cutoff_utc = cutoff_local.astimezone(timezone.utc)
    chats_cfg = load_chats_config(settings.chats_config_path)

    client = TelegramClient(
        str(settings.tg_session_file),
        settings.tg_api_id,
        settings.tg_api_hash,
    )

    candidates: list[AlertCandidate] = []
    failed_chats: list[str] = []
    enabled_chats = [c for c in chats_cfg.chats if c.enabled]

    async with client:
        for idx, chat in enumerate(enabled_chats):
            try:
                chat_hits = await _scan_chat_messages(
                    client=client,
                    chat=chat,
                    cutoff_utc=cutoff_utc,
                    lead_filter=lead_filter,
                )
                candidates.extend(chat_hits)
            except FloodWaitError as exc:
                logger.warning(
                    "FloodWaitError on chat '%s' (peer=%s): wait %ss",
                    chat.name,
                    chat.peer,
                    exc.seconds,
                )
                failed_chats.append(chat.name)
            except (ChannelPrivateError, ChatAdminRequiredError, UserBannedInChannelError) as exc:
                logger.warning(
                    "No access to chat '%s' (peer=%s): %s",
                    chat.name,
                    chat.peer,
                    exc,
                )
                failed_chats.append(chat.name)
            except Exception:
                logger.exception(
                    "Failed to scan chat '%s' (peer=%s, topic_id=%s)",
                    chat.name,
                    chat.peer,
                    chat.topic_id,
                )
                failed_chats.append(chat.name)

            if idx < len(enabled_chats) - 1:
                await asyncio.sleep(1.5)

    if failed_chats:
        logger.warning(
            "Scan summary: %s/%s chats failed (%s)",
            len(failed_chats),
            len(enabled_chats),
            ", ".join(failed_chats),
        )

    fresh_candidates: list[AlertCandidate] = []
    for item in candidates:
        if storage.is_already_seen(item.chat_peer, item.message_id):
            continue
        inserted = storage.record_match(
            chat_peer=item.chat_peer,
            topic_id=item.topic_id,
            message_id=item.message_id,
            services=item.match.services,
            markers=item.match.markers,
            keywords=item.match.keywords,
            message_date_utc=item.message_date_utc,
            message_text=item.text,
            message_url=item.message_url,
        )
        if inserted:
            fresh_candidates.append(item)

    # Добираем неотправленные записи из прошлых упавших батчей
    unsent_rows = storage.get_unsent_matches(limit=200)
    seen_keys = {(c.chat_peer, c.message_id) for c in fresh_candidates}
    retry_candidates: list[AlertCandidate] = []
    for row in unsent_rows:
        key = (row["chat_peer"], row["message_id"])
        if key in seen_keys:
            continue
        seen_keys.add(key)
        msg_dt = None
        if row["message_date_utc"]:
            msg_dt = datetime.fromisoformat(row["message_date_utc"])
        retry_candidates.append(
            AlertCandidate(
                chat_name=row["chat_peer"],
                chat_peer=row["chat_peer"],
                topic_id=row["topic_id"],
                message_id=row["message_id"],
                # Текст и ссылка берутся из БД, чтобы повторная отправка
                # показывала исходное сообщение, а не заглушку.
                message_url=row.get("message_url") or f"tg://openmessage?peer={row['chat_peer']}&message_id={row['message_id']}",
                text=row.get("message_text") or "(повторная отправка неотправленного совпадения)",
                match=FilterMatch(
                    services=row["services"],
                    markers=row["markers"],
                    keywords=row["keywords"],
                ),
                message_date_utc=msg_dt,
            )
        )

    to_send = fresh_candidates + retry_candidates
    if not to_send:
        logger.info("No new matches in window")
        notify_empty = getattr(settings, "notify_on_empty_run", True)
        silent_empty = getattr(settings, "empty_notify_silent", True)
        interval_minutes = max(0, int(getattr(settings, "empty_notify_interval_minutes", 60)))
        empty_notify_interval = timedelta(minutes=interval_minutes)
        now_utc = now.astimezone(timezone.utc)

        should_send_empty = notify_empty
        if should_send_empty and not failed_chats and interval_minutes > 0:
            last_raw = storage.get_state(EMPTY_NOTIFY_KEY)
            if last_raw:
                try:
                    last_dt = datetime.fromisoformat(last_raw)
                    if last_dt.tzinfo is None:
                        last_dt = last_dt.replace(tzinfo=timezone.utc)
                    if now_utc - last_dt < empty_notify_interval:
                        should_send_empty = False
                        logger.info(
                            "Skipping empty-run notification (throttled, last sent at %s)",
                            last_dt.isoformat(),
                        )
                except ValueError:
                    logger.warning("Invalid %s value in runtime_state: %r", EMPTY_NOTIFY_KEY, last_raw)

        if should_send_empty:
            empty_msg = _build_empty_run_message(
                now_local=now,
                cutoff_local=cutoff_local,
                chats_total=len(enabled_chats),
                failed_chats=failed_chats,
            )
            try:
                await send_bot_messages(
                    settings.alert_bot_token,
                    settings.alert_target_user_id,
                    [empty_msg],
                    disable_notification=silent_empty,
                )
                storage.set_state(EMPTY_NOTIFY_KEY, now_utc.isoformat())
            except Exception:
                logger.exception("Failed to send empty-run notification")
        return

    digests = build_digest_messages(to_send)
    batch_id = storage.create_batch(cutoff_utc, now.astimezone(timezone.utc), len(to_send))
    try:
        await send_bot_messages(settings.alert_bot_token, settings.alert_target_user_id, digests)
        storage.mark_batch_sent(
            batch_id,
            [(c.chat_peer, c.message_id) for c in to_send],
        )
        logger.info("Sent batch #%s with %s matches", batch_id, len(to_send))
    except Exception as exc:
        storage.mark_batch_failed(batch_id, str(exc))
        raise


def main() -> None:
    """
    Точка входа: читает настройки и конфиги, запускает один проход run_once().
    """
    settings = Settings()
    logging.basicConfig(
        level=getattr(logging, settings.log_level.upper(), logging.INFO),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    keywords_cfg = load_keywords_config(settings.keywords_config_path)
    lead_filter = LeadFilter(keywords_cfg)
    storage = Storage(settings.db_path)
    storage.init_schema()
    try:
        asyncio.run(run_once(settings, storage, lead_filter))
    finally:
        storage.close()


if __name__ == "__main__":
    main()