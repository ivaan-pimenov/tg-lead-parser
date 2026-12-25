import json
import tempfile
import unittest
from pathlib import Path

from src.chat_link import extract_first_link, parse_chat_link
from src.chats_store import append_chat, is_duplicate, normalize_peer_key
from src.config import ChatsConfig


class TestParseChatLink(unittest.TestCase):
    """
    Тесты разбора t.me-ссылок: username, сообщение, топик, внутренний id и приглашения.
    """
    def test_username(self):
        """
        Ссылка https://t.me/Username разбирается как username без топика.
        """
        p = parse_chat_link("https://t.me/Fem_Vietnam")
        self.assertEqual((p.kind, p.peer_hint, p.topic_id), ("username", "@Fem_Vietnam", None))

    def test_username_message(self):
        """
        Ссылка на одно сообщение: второй сегмент — message_id.
        """
        p = parse_chat_link("https://t.me/Fem_Vietnam/123")
        self.assertEqual((p.kind, p.peer_hint, p.message_id, p.topic_id), ("username", "@Fem_Vietnam", 123, None))

    def test_username_topic(self):
        """
        Ссылка на топик: сегменты — topic_id и message_id.
        """
        p = parse_chat_link("https://t.me/Fem_Vietnam/42/123")
        self.assertEqual((p.topic_id, p.message_id), (42, 123))

    def test_internal_and_topic(self):
        """
        Ссылка t.me/c/... разбирается во внутренний id -100... и топик.
        """
        p = parse_chat_link("https://t.me/c/1234567/9/777")
        self.assertEqual((p.kind, p.peer_hint, p.topic_id, p.message_id), ("internal", "-1001234567", 9, 777))

    def test_invite(self):
        """
        Приглашения +hash и joinchat/hash дают вид invite.
        """
        self.assertEqual(parse_chat_link("https://t.me/+abcDEF123").peer_hint, "abcDEF123")
        self.assertEqual(parse_chat_link("https://t.me/joinchat/abcDEF123").peer_hint, "abcDEF123")

    def test_bare_and_extract(self):
        """
        Голый @username и извлечение первой ссылки из текста.
        """
        self.assertEqual(parse_chat_link("@muine").peer_hint, "@muine")
        self.assertEqual(
            extract_first_link("посмотри https://t.me/c/55/2/3 вот"),
            "https://t.me/c/55/2/3",
        )
        self.assertEqual(parse_chat_link("https://example.com/x").kind, "unknown")


class TestChatsStore(unittest.TestCase):
    """
    Тесты записи в chats.json: добавление, дубликаты и нормализация peer.
    """
    def test_append_and_duplicate(self):
        """
        append_chat добавляет запись, а повтор того же peer+topic отклоняется.
        """
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "chats.json"
            path.write_text(json.dumps({"chats": []}), encoding="utf-8")
            self.assertTrue(append_chat(path, name="Test", peer="@TestChat"))
            self.assertFalse(append_chat(path, name="Test", peer="@testchat"))
            # тот же чат, другой топик — отдельная запись
            self.assertTrue(append_chat(path, name="Test", peer="@TestChat", topic_id=7))
            cfg = json.loads(path.read_text(encoding="utf-8"))
            self.assertEqual(len(cfg["chats"]), 2)

    def test_normalize(self):
        """
        normalize_peer_key приводит @Name, 123 и -100123 к единому виду.
        """
        self.assertEqual(normalize_peer_key("@Fem_Vietnam"), "@fem_vietnam")
        self.assertEqual(normalize_peer_key(1234567), "-1001234567")
        self.assertEqual(normalize_peer_key("-1001234567"), "-1001234567")
        cfg = ChatsConfig.model_validate({"chats": [{"name": "X", "peer": "@muine"}]})
        self.assertTrue(is_duplicate(cfg, "@Muine", None))
        self.assertFalse(is_duplicate(cfg, "@Muine", 3))


if __name__ == "__main__":
    unittest.main()