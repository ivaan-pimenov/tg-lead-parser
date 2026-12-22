from __future__ import annotations

import asyncio
import logging

import httpx
from telethon import TelegramClient

from src.config import Settings, load_chats_config, load_keywords_config
from src.db import Storage
from src.filters import AlertCandidate, LeadFilter, build_digest_messages
from src.schedule import compute_lookback_cutoff, is_within_active_window, local_now

logger = logging.getLogger("tg_lead_parser")


async def send_bot_messages(bot_token: str, chat_id: int, texts: list[str]) -> None:
    url = f"https://api.telegram.org/bot{bot_token}/sendMessage"
    async with httpx.AsyncClient(timeout=20.0) as client:
        for text in texts:
            resp = await client.post(
                url,
                json={
                    "chat_id": chat_id,
                    "text": text,
                    "disable_web_page_preview": True,
                },
            )
            resp.raise_for_status()


async def run_once(settings: Settings, storage: Storage, lead_filter: LeadFilter) -> None:
    now = local_now(settings.timezone)
    if not is_within_active_window(
        now,
        start_hour=settings.active_start_hour,
        end_hour=settings.active_end_hour,
    ):
        logger.info("Outside active window (%s), skipping poll", now.isoformat())
        return

    cutoff = compute_lookback_cutoff(
        now,
        poll_interval_minutes=settings.poll_interval_minutes,
        buffer_minutes=settings.lookback_buffer_minutes,
    )
    chats_cfg = load_chats_config(settings.chats_config_path)

    client = TelegramClient(
        str(settings.tg_session_file),
        settings.tg_api_id,
        settings.tg_api_hash,
    )

    candidates: list[AlertCandidate] = []
    async with client:
        for chat in chats_cfg.chats:
            if not chat.enabled:
                continue
            # Следующий шаг: iter_messages с offset_date=cutoff, фильтрация по reply_to/topic_id,
            # сборка t.me ссылки и запись в candidates.
            logger.debug("Prepared chat %s (topic=%s, cutoff=%s)", chat.peer, chat.topic_id, cutoff)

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
            message_date_utc=None,
        )
        if inserted:
            fresh_candidates.append(item)

    if not fresh_candidates:
        logger.info("No new matches in window")
        return

    digests = build_digest_messages(fresh_candidates)
    batch_id = storage.create_batch(cutoff, now, len(fresh_candidates))
    try:
        await send_bot_messages(settings.alert_bot_token, settings.alert_target_user_id, digests)
        storage.mark_batch_sent(
            batch_id,
            [(c.chat_peer, c.message_id) for c in fresh_candidates],
        )
    except Exception as exc:
        storage.mark_batch_failed(batch_id, str(exc))
        raise


def main() -> None:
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