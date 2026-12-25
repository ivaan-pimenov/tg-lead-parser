from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


SCHEMA_SQL = """
PRAGMA journal_mode = WAL;
PRAGMA synchronous = NORMAL;
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS seen_messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    chat_peer TEXT NOT NULL,
    topic_id INTEGER,
    message_id INTEGER NOT NULL,
    matched_services TEXT NOT NULL,
    matched_markers TEXT NOT NULL,
    matched_keywords TEXT NOT NULL,
    message_text TEXT,
    message_url TEXT,
    message_date_utc TEXT,
    first_seen_at_utc TEXT NOT NULL,
    alerted_batch_id INTEGER,
    UNIQUE (chat_peer, message_id)
);

CREATE INDEX IF NOT EXISTS idx_seen_messages_batch
    ON seen_messages (alerted_batch_id);

CREATE TABLE IF NOT EXISTS alert_batches (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    window_start_utc TEXT NOT NULL,
    window_end_utc TEXT NOT NULL,
    items_count INTEGER NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending',
    error_message TEXT,
    created_at_utc TEXT NOT NULL,
    sent_at_utc TEXT
);

CREATE TABLE IF NOT EXISTS runtime_state (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL,
    updated_at_utc TEXT NOT NULL
);
"""


class Storage:
    """
    Хранилище на SQLite: уже виденные совпадения, батчи алертов и служебное состояние.
        Работает в режиме WAL, чтобы чтение и запись не блокировали друг друга.
    """
    def __init__(self, db_path: Path) -> None:
        """
        Открывает (или создаёт) базу по пути db_path и включает WAL-режим.
        """
        self.db_path = db_path
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(str(self.db_path), check_same_thread=False)
        self.conn.row_factory = sqlite3.Row

    def init_schema(self) -> None:
        """
        Создаёт таблицы, если их нет, и достраивает новые колонки в существующих базах.
        """
        with self.conn:
            self.conn.executescript(SCHEMA_SQL)
        # Миграция для уже созданных БД: добавляем колонки, которых не было
        # в старых версиях схемы (текст и ссылка нужны для повторной отправки).
        columns = {row[1] for row in self.conn.execute("PRAGMA table_info(seen_messages)")}
        for column in ("message_text", "message_url"):
            if column not in columns:
                with self.conn:
                    self.conn.execute(f"ALTER TABLE seen_messages ADD COLUMN {column} TEXT")

    def is_already_seen(self, chat_peer: str, message_id: int) -> bool:
        """
        True, если сообщение (chat_peer, message_id) уже записывалось раньше.
        """
        cur = self.conn.execute(
            "SELECT 1 FROM seen_messages WHERE chat_peer = ? AND message_id = ? LIMIT 1",
            (chat_peer, message_id),
        )
        return cur.fetchone() is not None

    def record_match(
        self,
        *,
        chat_peer: str,
        topic_id: int | None,
        message_id: int,
        services: list[str],
        markers: list[str],
        keywords: list[str],
        message_date_utc: datetime | None,
        message_text: str | None = None,
        message_url: str | None = None,
    ) -> bool:
        """
        Сохраняет найденную заявку. Возвращает True только для впервые увиденных сообщений
            (повторные записи игнорируются UNIQUE-ограничением).
        """
        now_iso = datetime.now(timezone.utc).isoformat()
        msg_iso = message_date_utc.astimezone(timezone.utc).isoformat() if message_date_utc else None
        with self.conn:
            cur = self.conn.execute(
                """
                INSERT OR IGNORE INTO seen_messages (
                    chat_peer, topic_id, message_id,
                    matched_services, matched_markers, matched_keywords,
                    message_text, message_url, message_date_utc, first_seen_at_utc
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    chat_peer,
                    topic_id,
                    message_id,
                    json.dumps(services, ensure_ascii=False),
                    json.dumps(markers, ensure_ascii=False),
                    json.dumps(keywords, ensure_ascii=False),
                    message_text,
                    message_url,
                    msg_iso,
                    now_iso,
                ),
            )
            return cur.rowcount > 0

    def get_unsent_matches(self, limit: int = 500) -> list[dict[str, Any]]:
        """
        Неотправленные совпадения (ещё без батча) по возрастанию id, с текстом и ссылкой.
        """
        cur = self.conn.execute(
            """
            SELECT chat_peer, topic_id, message_id, matched_services, matched_markers, matched_keywords, message_text, message_url, message_date_utc
            FROM seen_messages
            WHERE alerted_batch_id IS NULL
            ORDER BY id ASC
            LIMIT ?
            """,
            (limit,),
        )
        rows = []
        for r in cur.fetchall():
            rows.append(
                {
                    "chat_peer": r["chat_peer"],
                    "topic_id": r["topic_id"],
                    "message_id": r["message_id"],
                    "services": json.loads(r["matched_services"] or "[]"),
                    "markers": json.loads(r["matched_markers"] or "[]"),
                    "keywords": json.loads(r["matched_keywords"] or "[]"),
                    "message_text": r["message_text"],
                    "message_url": r["message_url"],
                    "message_date_utc": r["message_date_utc"],
                }
            )
        return rows

    def create_batch(self, window_start_utc: datetime, window_end_utc: datetime, items_count: int) -> int:
        """
        Создаёт запись о батче алертов со статусом pending и возвращает его id.
        """
        now_iso = datetime.now(timezone.utc).isoformat()
        with self.conn:
            cur = self.conn.execute(
                """
                INSERT INTO alert_batches (
                    window_start_utc, window_end_utc, items_count, status, created_at_utc
                )
                VALUES (?, ?, ?, 'pending', ?)
                """,
                (
                    window_start_utc.astimezone(timezone.utc).isoformat(),
                    window_end_utc.astimezone(timezone.utc).isoformat(),
                    items_count,
                    now_iso,
                ),
            )
            return int(cur.lastrowid)

    def mark_batch_sent(self, batch_id: int, message_keys: list[tuple[str, int]]) -> None:
        """
        Отмечает батч отправленным и привязывает к нему все его сообщения.
        """
        now_iso = datetime.now(timezone.utc).isoformat()
        with self.conn:
            self.conn.execute(
                "UPDATE alert_batches SET status = 'sent', sent_at_utc = ? WHERE id = ?",
                (now_iso, batch_id),
            )
            self.conn.executemany(
                "UPDATE seen_messages SET alerted_batch_id = ? WHERE chat_peer = ? AND message_id = ?",
                [(batch_id, peer, msg_id) for peer, msg_id in message_keys],
            )

    def mark_batch_failed(self, batch_id: int, error_message: str) -> None:
        """
        Отмечает батч неудачным и сохраняет текст ошибки (до 1000 символов).
        """
        with self.conn:
            self.conn.execute(
                "UPDATE alert_batches SET status = 'failed', error_message = ? WHERE id = ?",
                (error_message[:1000], batch_id),
            )

    def get_state(self, key: str) -> str | None:
        """
        Читает значение служебного ключа из runtime_state (None, если ключа нет).
        """
        cur = self.conn.execute(
            "SELECT value FROM runtime_state WHERE key = ? LIMIT 1",
            (key,),
        )
        row = cur.fetchone()
        return str(row["value"]) if row is not None else None

    def set_state(self, key: str, value: str) -> None:
        """
        Записывает значение служебного ключа, перезаписывая старое.
        """
        now_iso = datetime.now(timezone.utc).isoformat()
        with self.conn:
            self.conn.execute(
                """
                INSERT INTO runtime_state (key, value, updated_at_utc)
                VALUES (?, ?, ?)
                ON CONFLICT(key) DO UPDATE SET
                    value = excluded.value,
                    updated_at_utc = excluded.updated_at_utc
                """,
                (key, value, now_iso),
            )

    def close(self) -> None:
        """
        Закрывает соединение с SQLite.
        """
        self.conn.close()