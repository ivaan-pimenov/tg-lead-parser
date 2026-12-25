from __future__ import annotations

from datetime import datetime, timedelta
from zoneinfo import ZoneInfo


def is_within_active_window(
    now_local: datetime,
    *,
    start_hour: int = 7,
    end_hour: int = 2,
) -> bool:
    """Окно [07:00, 02:00) с переходом через полночь: 02:00..06:59 — пауза."""
    hour = now_local.hour
    if start_hour < end_hour:
        return start_hour <= hour < end_hour
    return hour >= start_hour or hour < end_hour


def compute_lookback_cutoff(
    now_local: datetime,
    *,
    poll_interval_minutes: int = 15,
    buffer_minutes: int = 5,
) -> datetime:
    """
    Считает нижнюю границу окна выборки: сейчас минус интервал опроса и буфер.
    """
    return now_local - timedelta(minutes=poll_interval_minutes + buffer_minutes)


def local_now(timezone_name: str) -> datetime:
    """
    Текущее время в указанной часовой зоне (например, Asia/Ho_Chi_Minh).
    """
    return datetime.now(ZoneInfo(timezone_name))