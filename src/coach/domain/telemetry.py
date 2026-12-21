"""Typowane modele danych telemetrycznych i archiwalnych (bez I/O)."""

from __future__ import annotations

import datetime as dt
from typing import Literal

from pydantic import BaseModel, Field

SportType = Literal["run", "strength", "swim", "cross", "other"]
LapKind = Literal["work", "rest", "warmup", "cooldown"]
DataSource = Literal["garmin_api", "legacy_md"]
ParseStatus = Literal["complete", "partial", "failed"]


class DailyMetricsRecord(BaseModel):
    """Znormalizowane dzienne metryki fizjologiczne i regeneracyjne (1 wiersz = 1 dzień)."""

    metric_date: dt.date
    data_source: DataSource = "garmin_api"
    hrv_last_night_ms: float | None = None
    hrv_weekly_avg_ms: float | None = None
    hrv_baseline_low_ms: float | None = None
    hrv_baseline_high_ms: float | None = None
    hrv_status: str | None = None
    rhr_bpm: int | None = None
    rhr_7d_avg_bpm: int | None = None
    sleep_score: int | None = None
    sleep_total_sec: int | None = None
    sleep_deep_sec: int | None = None
    sleep_rem_sec: int | None = None
    sleep_light_sec: int | None = None
    sleep_avg_stress: float | None = None
    bb_morning: int | None = None
    bb_evening: int | None = None
    bb_drain: int | None = None
    steps: int | None = None
    active_kcal: int | None = None
    avg_stress: int | None = None
    max_stress: int | None = None


class ActivityLapRecord(BaseModel):
    """Pojedynczy lap / split aktywności z Garmin Connect."""

    lap_index: int = Field(..., ge=1)
    lap_kind: LapKind = "work"
    distance_m: float = Field(default=0.0, ge=0.0)
    duration_sec: float = Field(default=0.0, ge=0.0)
    avg_speed_mps: float | None = None
    gap_speed_mps: float | None = None
    avg_hr: int | None = None
    max_hr: int | None = None
    avg_cadence: float | None = None
    stride_len_m: float | None = None
    gct_ms: float | None = None
    vo_cm: float | None = None
    vr_pct: float | None = None
    avg_power_w: int | None = None
    elev_gain_m: float | None = None
    elev_loss_m: float | None = None


class ActivityRecord(BaseModel):
    """Pojedyncza aktywność z Garmin Connect (64-bitowe garmin_activity_id)."""

    garmin_activity_id: int
    activity_date: dt.date
    start_time_local: dt.datetime | None = None
    sport_type: SportType
    garmin_type_key: str
    name: str
    distance_m: float = Field(default=0.0, ge=0.0)
    duration_sec: float = Field(default=0.0, ge=0.0)
    avg_speed_mps: float | None = None
    gap_speed_mps: float | None = None
    avg_hr: int | None = None
    max_hr: int | None = None
    avg_cadence: float | None = None
    max_cadence: float | None = None
    avg_stride_len_m: float | None = None
    avg_gct_ms: float | None = None
    avg_vo_cm: float | None = None
    avg_vr_pct: float | None = None
    avg_power_w: int | None = None
    elevation_gain_m: float | None = None
    elevation_loss_m: float | None = None
    aerobic_te: float | None = None
    anaerobic_te: float | None = None
    te_label: str | None = None
    training_load: float | None = None
    vo2max: float | None = None
    avg_swolf: int | None = None
    pool_length_m: float | None = None
    weather_temp_c: float | None = None
    weather_feels_like_c: float | None = None
    weather_wind_kmh: float | None = None
    weather_humidity_pct: int | None = None
    weather_condition: str | None = None
    laps: list[ActivityLapRecord] = Field(default_factory=list)


class TelegramMessageRecord(BaseModel):
    """Przychodząca wiadomość z Telegrama (Hevy albo ogólna notatka NOTE)."""

    message_id: int
    update_id: int
    message_date: dt.date
    sent_at: dt.datetime
    message_kind: Literal["hevy_workout", "note"]
    raw_text: str


class LegacyReportRecord(BaseModel):
    """Zapis historycznego pliku trainings_history/*.md z zachowaniem surowego Markdowna."""

    report_date: dt.date
    source_path: str
    day_type: str | None = None
    run_distance_km: float | None = None
    run_sessions: int | None = None
    had_strength: bool = False
    swim_distance_m: int | None = None
    coach_decision: str | None = None
    parse_status: ParseStatus
    parse_warnings: list[str] = Field(default_factory=list)
    raw_markdown: str
