"""Тесты фильтра заявок (LeadFilter) и сборки дайджестов.

Фильтр срабатывает, только если в тексте есть и услуга, и маркер запроса
(«ищу», «кто делает» и т.п.). Стоп-слова («прайс», «ищу модель»)
отсекают рекламные посты мастеров и вакансии.
"""
import unittest

from src.config import KeywordsConfig, MatchingConfig, load_keywords_config
from src.filters import LeadFilter, build_digest_messages, deduplicate_candidates
from src.filters import AlertCandidate, FilterMatch


def make_filter(**overrides):
    """
    Собирает LeadFilter из небольшого тестового конфига, переопределяемого через **overrides.
    """
    params = {
        "request_markers": ["ищу", "кто делает", "подскажите"],
        "services": {
            "manicure": ["маникюр", "ногти"],
            "epilation": ["эпиляция", "шугаринг", "воск"],
        },
        "stop_words": ["прайс", "ищу модель"],
        "matching": MatchingConfig(require_request_marker=True, normalize_yo=True),
    }
    params.update(overrides)  # переданные ключи заменяют значения по умолчанию
    return LeadFilter(KeywordsConfig(**params))


class TestLeadFilter(unittest.TestCase):
    """
    Тесты фильтра: услуга+маркер, стоп-слова, нормализация «ё» и реальный keywords.json.
    """
    def test_hit_service_and_marker(self):
        """
        Услуга + маркер запроса дают совпадение.
        """
        match = make_filter().evaluate("Ищу мастера, подскажите, кто делает маникюр?")
        self.assertIsNotNone(match)
        self.assertEqual(match.services, ["manicure"])
        self.assertIn("подскажите", match.markers)

    def test_service_without_marker_is_ignored(self):
        """
        Одна услуга без маркера запроса не считается заявкой.
        """
        self.assertIsNone(make_filter().evaluate("Маникюр отличный, все довольны!"))

    def test_marker_without_service_is_ignored(self):
        """
        Маркер без услуги не считается заявкой.
        """
        self.assertIsNone(make_filter().evaluate("Ищу хорошего парикмахера"))

    def test_stop_word_wins_over_hit(self):
        """
        Стоп-слово (прайс) отменяет совпадение.
        """
        self.assertIsNone(make_filter().evaluate("Ищу мастера, прайс маникюра в лс"))

    def test_yo_is_normalized(self):
        """
        «ё» в ключевом слове и в тексте нормализуется в «е».
        """
        # «ё» в ключевом слове и в тексте считается за «е»: оба нормализуются.
        filt = make_filter(services={"epilation": ["эпиляциё"]}, stop_words=[])
        self.assertIsNotNone(filt.evaluate("Ищу Эпиляцие срочно"))

    def test_empty_and_none(self):
        """
        Пустой текст и None не дают совпадения.
        """
        filt = make_filter()
        self.assertIsNone(filt.evaluate(""))
        self.assertIsNone(filt.evaluate(None))

    def test_real_config_rejects_removed_words(self):
        """
        Удалённые «сахар» и «классика» не дают заявку в реальном конфиге.
        """
        # «сахар» и «классика» удалены из keywords.json: одни они не дают заявку.
        filt = LeadFilter(load_keywords_config(__import__("pathlib").Path("config/keywords.json")))
        self.assertIsNone(filt.evaluate("Ищу, подскажите, кто делает сахар"))
        self.assertIsNone(filt.evaluate("Ищу, подскажите, кто делает классика"))
        self.assertIsNotNone(filt.evaluate("Ищу мастера, кто делает маникюр"))


class TestDigestHelpers(unittest.TestCase):
    """
    Тесты дедупликации кандидатов и сборки HTML-дайджестов.
    """
    def _candidate(self, message_id=1, text="Ищу маникюр"):
        """
        Фабрика тестового кандидата-заявки для тестов дайджестов.
        """
        return AlertCandidate(
            chat_name="Тест",
            chat_peer="-1001",
            topic_id=None,
            message_id=message_id,
            message_url=f"https://t.me/c/1/{message_id}",
            text=text,
            match=FilterMatch(services=["manicure"], markers=["ищу"], keywords=["маникюр"]),
        )

    def test_deduplicate_by_chat_and_message(self):
        """
        Дубли по (chat_peer, message_id) убираются.
        """
        items = [self._candidate(1), self._candidate(1), self._candidate(2)]
        self.assertEqual(len(deduplicate_candidates(items)), 2)

    def test_digest_escapes_html_and_keeps_url(self):
        """
        Дайджест экранирует HTML и сохраняет ссылку.
        """
        messages = build_digest_messages([self._candidate(5, text="Ищу <маникюр> & гель")])
        self.assertEqual(len(messages), 1)
        self.assertIn("&lt;маникюр&gt;", messages[0])
        self.assertIn("https://t.me/c/1/5", messages[0])

    def test_digest_empty(self):
        """
        Пустой список кандидатов даёт пустой список сообщений.
        """
        self.assertEqual(build_digest_messages([]), [])


if __name__ == "__main__":
    unittest.main()