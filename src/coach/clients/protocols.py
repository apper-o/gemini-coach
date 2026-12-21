"""Minimalne interfejsy Protocol ułatwiające typowanie i testowanie z mockami."""

from __future__ import annotations

import datetime as dt
from dataclasses import dataclass
from typing import Protocol
from zoneinfo import ZoneInfo

from pydantic import BaseModel

from coach.config import StrengthRoutinesConfig
from coach.domain.contracts import LLMResult
from coach.domain.telemetry import ActivityRecord, DailyMetricsRecord, TelegramMessageRecord


@dataclass(slots=True)
class GarminDayBundle:
    """Znormalizowany komplet danych z Garmin Connect dla pojedynczej doby."""

    metrics: DailyMetricsRecord
    activities: list[ActivityRecord]


class GarminGateway(Protocol):
    def fetch_day(self, target_date: dt.date) -> GarminDayBundle: ...


class LLMGateway(Protocol):
    def generate_structured[T: BaseModel](
        self,
        prompt: str,
        response_schema: type[T],
        *,
        model: str | None = None,
    ) -> LLMResult[T]: ...


class TelegramGateway(Protocol):
    def fetch_messages(
        self,
        last_update_id: int,
        tz: ZoneInfo,
        *,
        routines_cfg: StrengthRoutinesConfig | None = None,
        max_age_hours: int = 36,
    ) -> tuple[list[TelegramMessageRecord], int]: ...

    def send_html_document(self, html_bytes: bytes, filename: str, caption: str) -> None: ...

    def send_alert(self, text: str) -> None: ...
