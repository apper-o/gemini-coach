"""Przyrostowa i idempotentna ingestia danych z Garmin Connect oraz Telegrama do PostgreSQL."""

from __future__ import annotations

import datetime as dt
import logging
from zoneinfo import ZoneInfo

from coach.clients.protocols import GarminDayBundle, GarminGateway, TelegramGateway
from coach.config import StrengthRoutinesConfig
from coach.domain.analytics import classify_laps
from coach.domain.strength import StrengthSessionRecord, parse_hevy_workout
from coach.storage.repositories import CoachRepository

logger = logging.getLogger(__name__)


def _classify_bundle_laps(bundle: GarminDayBundle) -> GarminDayBundle:
    updated_acts = [
        act.model_copy(update={"laps": classify_laps(act.laps)}) if act.sport_type == "run" else act
        for act in bundle.activities
    ]
    return GarminDayBundle(metrics=bundle.metrics, activities=updated_acts)


def ingest_garmin_days(
    garmin: GarminGateway,
    repo: CoachRepository | None,
    target_date: dt.date,
    *,
    include_yesterday: bool = True,
    dry_run: bool = False,
) -> GarminDayBundle:
    """
    Pobiera telemetrię Garmin dla wczoraj (domknięcie wieczornych danych) i dziś,
    klasyfikuje lapy work/rest i idempotentnie zapisuje je w PostgreSQL.
    """
    if include_yesterday and not dry_run and repo is not None:
        yesterday = target_date - dt.timedelta(days=1)
        y_bundle = _classify_bundle_laps(garmin.fetch_day(yesterday))
        repo.upsert_daily_metrics(y_bundle.metrics)
        for act in y_bundle.activities:
            repo.upsert_activity(act)

    today_bundle = _classify_bundle_laps(garmin.fetch_day(target_date))
    if not dry_run and repo is not None:
        repo.upsert_daily_metrics(today_bundle.metrics)
        for act in today_bundle.activities:
            repo.upsert_activity(act)

    logger.info(
        "Ingestia Garmin zakończona (date=%s, activities=%d, dry_run=%s).",
        target_date.isoformat(),
        len(today_bundle.activities),
        dry_run,
    )
    return today_bundle


def ingest_telegram_updates(
    telegram: TelegramGateway,
    repo: CoachRepository,
    tz: ZoneInfo,
    routines_cfg: StrengthRoutinesConfig,
    *,
    max_age_hours: int = 36,
) -> int:
    """
    Odbiera nowe wiadomości (Hevy + NOTE) i zapisuje je wraz z offsetem w jednej transakcji SQL.
    """
    state = repo.get_sync_state("telegram_offset")
    last_update_id = int(state.get("last_update_id", 0)) if state else 0

    messages, max_update_id = telegram.fetch_messages(
        last_update_id, tz, routines_cfg=routines_cfg, max_age_hours=max_age_hours
    )
    if not messages and max_update_id <= last_update_id:
        return 0

    strength_sessions: list[StrengthSessionRecord] = []
    for msg in messages:
        if msg.message_kind == "hevy_workout":
            parsed = parse_hevy_workout(
                msg.raw_text,
                session_date=msg.message_date,
                routines_cfg=routines_cfg,
                source="telegram_hevy",
                source_message_id=msg.message_id,
            )
            if parsed is not None:
                strength_sessions.append(parsed)

    repo.ingest_telegram_batch(
        messages,
        strength_sessions,
        last_update_id=max_update_id,
    )
    logger.info(
        "Atomowy zapis Telegram OK (messages=%d, strength_sessions=%d, offset=%d).",
        len(messages),
        len(strength_sessions),
        max_update_id,
    )
    return len(messages)
