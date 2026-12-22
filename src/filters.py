from __future__ import annotations

import re
from dataclasses import dataclass

from src.config import KeywordsConfig

@dataclass(frozen=True)
class FilterMatch:
    services: list[str]
    markers: list[str]
    keywords: list[str]


@dataclass(frozen=True)
class AlertCandidate:
    chat_name: str
    chat_peer: str
    topic_id: int | None
    message_id: int
    message_url: str
    text: str
    match: FilterMatch


class LeadFilter:
    def __init__(self, config: KeywordsConfig) -> None:
        self.config = config
        self._stop_patterns = [self._compile_phrase(p) for p in config.stop_words if p.strip()]
        self._maker_patterns = [
            (p, self._compile_phrase(p)) for p in config.request_markers if p.strip()
            ]
        self._service_patterns: dict[str, list[tuple[str, re.Pattern[str]]]] = {
            service: [(kw, self._compile_phrase(kw)) for kw in words if kw.strip()]
            for service, words in config.services.items()
            }

    def normalize(self, text: str) -> str:
        normalized = text
        if self.config.matching.normalize_yo:
            normalized = normalized.replace("ё", "е").replace("Ё", "Е")
        if not self.config.matching.case_sensitive:
            normalized = normalized.lower()
        return normalized

    def _compile_phrase(self, phrase: str) -> re.Pattern[str]:
        norm = self.normalize(phrase)
        escaped = re.escape(norm)
        pattern = rf"(?<!\w){escaped}(?!\w)" # Границы слов для кириллицы/латиницы, чтобы "лазер" не ломал случайные совпадения
        flags = 0 if self.config.matching.case_sensitive else re.IGNORECASE
        return re.compile(pattern, flags)

    def evaluate(self, raw_text: str | None) -> FilterMatch | None:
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
            raw_marker for raw_marker, pat in self._maker_patterns if pat.search(text)
            ]
        
        if self.config.matching.require_request_marker and not matched_markers:
            return None
        
        return FilterMatch(
            services=matched_services,
            markers=matched_markers,
            keywords=matched_keywords
        )

    def build_digest_messages(
        candidates: list[AlertCandidate],
        *,
        max_len: int = 3900,
    ) -> list[str]:
        """Склеивает совпадения за один проход в одно (или несколько при переполнении) сообщение."""
        if not candidates:
            return []

        messages: list[str] = []
        header = f"Найдено заявок: {len(candidates)}\n"
        current = header

        for idx, item in enumerate(candidates, start=1):
            services_str = ", ".join(item.match.services)
            topic_part = f" / топик {item.topic_id}" if item.topic_id is not None else ""
            snippet = re.sub(r"\s+", " ", item.text).strip()
            if len(snippet) > 260:
                snippet = snippet[:257].rstrip() + "..."

            block = (
                f"\n{idx}. [{services_str}] {item.chat_name}{topic_part}\n"
                f"{snippet}\n"
                f"{item.message_url}\n"
        )

            if len(current) + len(block) > max_len and current != header:
                messages.append(current.strip())
                current = f"(продолжение)\n{block}"
            else:
                current += block

        messages.append(current.strip())
        return messages