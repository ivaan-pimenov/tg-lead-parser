from __future__ import annotations

import html
import re
from dataclasses import dataclass
from datetime import datetime

from src.config import KeywordsConfig

SERVICE_LABELS_RU: dict[str, str] = {
    "manicure": "Маникюр",
    "pedicure": "Педикюр",
    "epilation": "Эпиляция",
    "lashes": "Ресницы / брови",
}


@dataclass(frozen=True)
class FilterMatch:
    """
    Результат успешного срабатывания фильтра: какие услуги, маркеры и ключевые слова нашлись.
    """
    services: list[str]
    markers: list[str]
    keywords: list[str]


@dataclass(frozen=True)
class AlertCandidate:
    """
    Сообщение-заявка для алерта: где найдено, ссылка, текст и совпадение фильтра.
    """
    chat_name: str
    chat_peer: str
    topic_id: int | None
    message_id: int
    message_url: str
    text: str
    match: FilterMatch
    message_date_utc: datetime | None = None


class LeadFilter:
    """
    Фильтр заявок: текст годится, только если есть услуга + маркер запроса и нет стоп-слова.
    """
    def __init__(self, config: KeywordsConfig) -> None:
        """Компилирует все фразы конфига (маркеры, услуги, стоп-слова) в регулярные выражения один раз."""
        self.config = config
        self._stop_patterns = [self._compile_phrase(p) for p in config.stop_words if p.strip()]
        self._marker_patterns = [
            (p, self._compile_phrase(p)) for p in config.request_markers if p.strip()
        ]
        self._service_patterns: dict[str, list[tuple[str, re.Pattern[str]]]] = {
            service: [(kw, self._compile_phrase(kw)) for kw in words if kw.strip()]
            for service, words in config.services.items()
        }

    def normalize(self, text: str) -> str:
        """
        Приводит текст к виду для сравнения: «ё»->«е», единый пробел, нижний регистр.
        """
        normalized = text
        if self.config.matching.normalize_yo:
            normalized = normalized.replace("ё", "е").replace("Ё", "Е")
        normalized = re.sub(r"\s+", " ", normalized).strip()
        if not self.config.matching.case_sensitive:
            normalized = normalized.lower()
        return normalized

    def _compile_phrase(self, phrase: str) -> re.Pattern[str]:
        """
        Компилирует фразу в регулярное выражение с границами слова, чтобы «маник» не цеплялся к «маникюру» вперемешку.
        """
        norm = self.normalize(phrase)
        escaped = re.escape(norm)
        pattern = rf"(?<!\w){escaped}(?!\w)"
        flags = 0 if self.config.matching.case_sensitive else re.IGNORECASE
        return re.compile(pattern, flags)

    def evaluate(self, raw_text: str | None) -> FilterMatch | None:
        """
        Проверяет текст: возвращает FilterMatch при совпадении, иначе None.
        """
        if not raw_text or not raw_text.strip():
            return None

        text = self.normalize(raw_text)

        if any(pat.search(text) for pat in self._stop_patterns):
            return None

        matched_services: list[str] = []
        matched_keywords: list[str] = []
        for service, patterns in self._service_patterns.items():
            service_hit = False
            for raw_kw, pat in patterns:
                if pat.search(text):
                    service_hit = True
                    if raw_kw not in matched_keywords:
                        matched_keywords.append(raw_kw)
            if service_hit:
                matched_services.append(service)

        if not matched_services:
            return None

        matched_markers = [
            raw_marker for raw_marker, pat in self._marker_patterns if pat.search(text)
        ]

        if self.config.matching.require_request_marker and not matched_markers:
            return None

        return FilterMatch(
            services=matched_services,
            markers=matched_markers,
            keywords=matched_keywords,
        )


def deduplicate_candidates(candidates: list[AlertCandidate]) -> list[AlertCandidate]:
    """Убирает дубли по (chat_peer, message_id) внутри одного прохода."""
    seen: set[tuple[str, int]] = set()
    unique: list[AlertCandidate] = []
    for item in candidates:
        key = (item.chat_peer, item.message_id)
        if key in seen:
            continue
        seen.add(key)
        unique.append(item)
    return unique


def _format_services(services: list[str]) -> str:
    """
    Переводит ключи услуг (manicure, ...) в русские подписи для алерта.
    """
    return ", ".join(SERVICE_LABELS_RU.get(s, s) for s in services)


def build_digest_messages(
    candidates: list[AlertCandidate],
    *,
    max_len: int = 3900,
) -> list[str]:
    """Склеивает совпадения за проход в одно или несколько HTML-сообщений для Bot API."""
    unique_items = deduplicate_candidates(candidates)
    if not unique_items:
        return []

    messages: list[str] = []
    header = f"<b>Найдено заявок: {len(unique_items)}</b>\n"
    current = header

    for idx, item in enumerate(unique_items, start=1):
        services_str = html.escape(_format_services(item.match.services))
        chat_name = html.escape(item.chat_name)
        topic_part = f" / топик {item.topic_id}" if item.topic_id is not None else ""

        snippet = re.sub(r"\s+", " ", item.text).strip()
        if len(snippet) > 260:
            snippet = snippet[:257].rstrip() + "..."
        snippet_html = html.escape(snippet)

        markers_str = ""
        if item.match.markers:
            markers_str = f"\n<i>Маркеры: {html.escape(', '.join(item.match.markers[:3]))}</i>"

        url_html = html.escape(item.message_url, quote=True)
        block = (
            f"\n{idx}. <b>[{services_str}]</b> {chat_name}{topic_part}"
            f"{markers_str}\n"
            f"{snippet_html}\n"
            f'<a href="{url_html}">Открыть сообщение</a>\n'
        )

        if len(current) + len(block) > max_len and current != header:
            messages.append(current.strip())
            current = f"<b>(продолжение)</b>\n{block}"
        else:
            current += block

    messages.append(current.strip())
    return messages