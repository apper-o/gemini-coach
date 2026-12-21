"""Testy jednostkowe silnika analitycznego Context Engineering (bez I/O)."""

from __future__ import annotations

import datetime as dt
from pathlib import Path

from coach.config import load_all_configs
from coach.domain.analytics import (
    build_recovery_context,
    build_rolling_load_context,
    classify_laps,
    summarize_activity,
)
from coach.domain.telemetry import ActivityLapRecord, ActivityRecord, DailyMetricsRecord


def test_track_intervals_separate_rest_laps_and_merge_400m_pairs_into_5x800m() -> None:
    # Odtwarza przypadek z 2026-12-19: 5 x 800m rejestrowane jako pary 400m + marsz w przerwie
    laps: list[ActivityLapRecord] = []
    idx = 1
    for rep in range(5):
        for half in range(2):
            laps.append(
                ActivityLapRecord(
                    lap_index=idx,
                    distance_m=400.0,
                    duration_sec=91.0 - rep,
                    avg_speed_mps=400.0 / (91.0 - rep),
                    avg_hr=155 + half * 10 + rep * 3,
                    max_hr=165 + rep * 5,
                    avg_cadence=184.0 + half * 4,
                    gct_ms=212.0,
                    vr_pct=6.2,
                )
            )
            idx += 1
        if rep < 4:
            laps.append(
                ActivityLapRecord(
                    lap_index=idx,
                    distance_m=90.0,
                    duration_sec=155.0,
                    avg_speed_mps=90.0 / 155.0,
                    avg_hr=135,
                    max_hr=160,
                    avg_cadence=38.0,
                    gct_ms=265.0,
                    vr_pct=7.5,
                )
            )
            idx += 1

    classified = classify_laps(laps)
    assert sum(1 for lap in classified if lap.lap_kind == "work") == 10
    assert sum(1 for lap in classified if lap.lap_kind == "rest") == 4

    act = ActivityRecord(
        garmin_activity_id=25100648024,
        activity_date=dt.date(2026, 12, 19),
        sport_type="run",
        garmin_type_key="track_running",
        name="Warsaw Track Running",
        distance_m=4360.0,
        duration_sec=1520.0,
        avg_hr=150,
        max_hr=189,
        avg_cadence=116.0,  # zaniżona średnia z Garmina przez marsz w przerwach
        laps=laps,
    )
    summary = summarize_activity(act, lthr_bpm=181)

    assert len(summary.work_reps) == 5
    assert all(rep.distance_km == 0.8 for rep in summary.work_reps)
    # Średnia kadencja robocza nie jest już zaniżona do 116 spm!
    assert summary.avg_cadence_work_spm is not None
    assert 184 <= summary.avg_cadence_work_spm <= 188


def test_continuous_run_computes_cardiac_drift_and_omits_raw_work_reps() -> None:
    laps = [
        ActivityLapRecord(
            lap_index=i,
            distance_m=1000.0,
            duration_sec=345.0,
            avg_speed_mps=1000.0 / 345.0,
            avg_hr=146 if i <= 4 else 160,  # ~9.6% wzrost HR przy stałym tempie -> Cardiac Drift
            avg_cadence=171.0,
            gct_ms=262.0 if i <= 4 else 274.0,  # ~4.6% wzrost GCT -> substrate_depletion
            vo_cm=8.4,
            vr_pct=8.2,
        )
        for i in range(1, 9)
    ]
    act = ActivityRecord(
        garmin_activity_id=1001,
        activity_date=dt.date(2026, 10, 30),
        sport_type="run",
        garmin_type_key="running",
        name="Easy Run",
        distance_m=8000.0,
        duration_sec=2760.0,
        avg_hr=153,
        max_hr=164,
        laps=laps,
    )
    summary = summarize_activity(act, lthr_bpm=181)

    assert summary.work_reps == []  # brak marnowania tokenów na 8 lapów biegu ciągłego
    assert summary.cardiac_drift_pct is not None and summary.cardiac_drift_pct > 5.0
    assert summary.gct_drift_pct is not None and summary.gct_drift_pct > 3.0
    assert any(f.startswith("substrate_depletion") for f in summary.biomech_flags)


def test_recovery_context_detects_emergency_and_parasympathetic_flags() -> None:
    configs = load_all_configs(Path("config"))

    # Przypadek 1: Emergency reduction trigger (RHR +6 bpm i HRV poniżej bazy)
    sick_day = DailyMetricsRecord(
        metric_date=dt.date(2026, 12, 19),
        hrv_last_night_ms=38.0,
        hrv_baseline_low_ms=45.0,
        hrv_baseline_high_ms=57.0,
        rhr_bpm=57,
        rhr_7d_avg_bpm=51,
        sleep_total_sec=360 * 60,  # 6h -> short_sleep
        bb_morning=60,
        bb_evening=10,
        bb_drain=50,
        avg_stress=42,
        steps=3200,
    )
    rec_sick = build_recovery_context(
        sick_day,
        history_7d=[{"hrv_last_night_ms": 52.0, "rhr_bpm": 51, "sleep_total_sec": 420 * 60}],
        preferences=configs.preferences,
        is_rest_day=True,
    )
    assert any(f.startswith("emergency_reduction_trigger") for f in rec_sick.ans_flags)
    assert any(f.startswith("high_non_training_stress") for f in rec_sick.ans_flags)
    assert any(f.startswith("sedentary_stagnation") for f in rec_sick.ans_flags)
    assert any(f.startswith("short_sleep") for f in rec_sick.ans_flags)

    # Przypadek 2: Pozorne nasycenie przywspółczulne (jak 2026-12-18: HRV 67 vs baza 57, RHR -7)
    sat_day = DailyMetricsRecord(
        metric_date=dt.date(2026, 12, 18),
        hrv_last_night_ms=67.0,
        hrv_baseline_low_ms=45.0,
        hrv_baseline_high_ms=57.0,
        rhr_bpm=43,
        rhr_7d_avg_bpm=50,
    )
    rec_sat = build_recovery_context(
        sat_day, history_7d=[], preferences=configs.preferences, is_rest_day=True
    )
    assert "parasympathetic_saturation" in rec_sat.ans_flags


def test_rolling_load_computes_acwr_and_yesterday_summary() -> None:
    configs = load_all_configs(Path("config"))
    audit_date = dt.date(2026, 12, 19)
    activities_28d = [
        {"activity_date": dt.date(2026, 12, 1), "sport_type": "run", "distance_m": 20000.0, "duration_sec": 6000.0},
        {"activity_date": dt.date(2026, 12, 10), "sport_type": "run", "distance_m": 20000.0, "duration_sec": 6000.0},
        {"activity_date": dt.date(2026, 12, 18), "sport_type": "run", "name": "Threshold", "distance_m": 10000.0, "duration_sec": 2700.0, "avg_hr": 170, "aerobic_te": 3.8},
        {"activity_date": dt.date(2026, 12, 19), "sport_type": "run", "name": "Easy", "distance_m": 10000.0, "duration_sec": 3400.0, "avg_hr": 148, "aerobic_te": 2.9},
    ]
    strength_7d = [{"session_date": dt.date(2026, 12, 18), "routine_key": "fbw_b", "total_sets": 21}]

    load = build_rolling_load_context(
        audit_date, activities_28d, strength_7d, athlete=configs.athlete
    )
    assert load.last_7d_run_km == 20.0
    assert load.last_28d_weekly_avg_km == 15.0
    assert load.acwr_ratio == 1.33
    assert load.hard_sessions_last_72h == 1
    assert "Threshold" in load.yesterday_summary
    assert "FBW_B" in load.yesterday_summary
