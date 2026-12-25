"""Тесты хранилища SQLite: дедупликация и повторная отправка неотправленных.

Ключевой сценарий шага 4: после записи совпадения в get_unsent_matches()
должны вернуться исходный текст и ссылка, а не заглушка.
"""
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

from src.db import Storage


class TestStorage(unittest.TestCase):
    """
    Тесты хранилища: запись/дубли, неотправленные с текстом и ссылкой, служебное состояние.
    """
    def setUp(self):
        """
        Перед каждым тестом создаёт временную БД и инициализирует схему.
        """
        self._tmp = tempfile.TemporaryDirectory()
        self.storage = Storage(Path(self._tmp.name) / "test.sqlite3")
        self.storage.init_schema()

    def tearDown(self):
        """
        Закрывает БД и удаляет временную папку.
        """
        self.storage.close()
        self._tmp.cleanup()

    def _record(self, message_id=10, text="Ищу мастера по маникюру", url="https://t.me/c/1/10"):
        """
        Вспомогательная запись одной заявки в тестовую БД.
        """
        return self.storage.record_match(
            chat_peer="-1001",
            topic_id=None,
            message_id=message_id,
            services=["manicure"],
            markers=["ищу"],
            keywords=["маникюр"],
            message_date_utc=datetime(2026, 12, 24, tzinfo=timezone.utc),
            message_text=text,
            message_url=url,
        )

    def test_record_and_seen(self):
        """
        Запись заявки и проверка, что дубль не создаётся.
        """
        self.assertTrue(self._record())
        self.assertFalse(self._record())  # дубль по (chat_peer, message_id)
        self.assertTrue(self.storage.is_already_seen("-1001", 10))

    def test_unsent_keeps_text_and_url(self):
        """
        Неотправленное совпадение возвращает исходный текст и ссылку.
        """
        self._record()
        rows = self.storage.get_unsent_matches()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["message_text"], "Ищу мастера по маникюру")
        self.assertEqual(rows[0]["message_url"], "https://t.me/c/1/10")

    def test_sent_rows_are_not_unsent(self):
        """
        После mark_batch_sent запись пропадает из неотправленных.
        """
        self._record()
        batch_id = self.storage.create_batch(
            datetime(2026, 12, 24, tzinfo=timezone.utc),
            datetime(2026, 12, 24, tzinfo=timezone.utc),
            1,
        )
        self.storage.mark_batch_sent(batch_id, [("-1001", 10)])
        self.assertEqual(self.storage.get_unsent_matches(), [])

    def test_state_roundtrip(self):
        """
        get_state/set_state: перезапись значения видна при чтении.
        """
        self.storage.set_state("k", "v1")
        self.assertEqual(self.storage.get_state("k"), "v1")
        self.storage.set_state("k", "v2")
        self.assertEqual(self.storage.get_state("k"), "v2")


if __name__ == "__main__":
    unittest.main()