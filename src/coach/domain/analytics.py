"""Deterministyczny silnik analityczny (Context Engineering, bez I/O)."""

from __future__ import annotations

import datetime as dt
from statistics import mean, median
from typing import Any

from coach.config import AthleteProfile, TrainingPreferences
from coach.domain.contracts import (
    ExecutedActivitySummary,
    RecoveryContext,
    RollingLoadContext,
    WorkRepSummary,
)
from coach.domain.telemetry import ActivityLapRecord, ActivityRecord, DailyMetricsRecord

REST_LAP_MAX_SPEED_MPS = 2.0        # wolniej niż ~8:20/km
REST_LAP_SPEED_RATIO = 0.60         # < 60% tempa roboczego
REST_LAP_MAX_CADENCE_SPM = 140.0


def speed_to_pace_str(speed_mps: float | None) -> str | None:
    """Konwertuje prędkość (m/s) na zwięzłe tempo M:SS/km."""
    if speed_mps is None or speed_mps <= 0:
        return None
    sec_per_km = round(1000.0 / speed_mps)
    return f"{sec_per_km // 60}:{sec_per_km % 60:02d}/km"


def classify_laps(laps: list[ActivityLapRecord]) -> list[ActivityLapRecord]:
    """
    Klasyfikuje lapy aktywności biegowej na `work` vs `rest`, aby przerwy w marszu/truchcie
    nie zaniżały średniej kadencji i tempa na akcentach interwałowych.
    """
    if len(laps) < 2:
        return list(laps)

    speeds = sorted(
        (lap.avg_speed_mps for lap in laps if lap.avg_speed_mps and lap.avg_speed_mps > 0),
        reverse=True,
    )
    if not speeds:
        return list(laps)

    # Mediana górnej połowy lapów przybliża prędkość roboczą bez zaburzenia przez przerwy
    top_half = speeds[: max(1, (len(speeds) + 1) // 2)]
    ref_work_speed = median(top_half)

    classified: list[ActivityLapRecord] = []
    for lap in laps:
        speed = lap.avg_speed_mps or 0.0
        is_very_slow = speed > 0 and speed < REST_LAP_MAX_SPEED_MPS
        is_rel_slow = ref_work_speed > 2.5 and speed > 0 and speed < ref_work_speed * REST_LAP_SPEED_RATIO
        is_low_cad = lap.avg_cadence is not None and lap.avg_cadence < REST_LAP_MAX_CADENCE_SPM
        is_short_pause = lap.distance_m <= 250.0 and lap.duration_sec >= 45.0 and speed < 2.6

        kind = "rest" if (is_very_slow or is_rel_slow or is_low_cad or is_short_pause) else "work"
        classified.append(lap.model_copy(update={"lap_kind": kind}))
    return classified


def _aggregate_work_reps(classified_laps: list[ActivityLapRecord]) -> list[WorkRepSummary]:
    """
    Dla sesji z wykrytymi przerwami łączy sąsiednie lapy robocze w pojedyncze powtórzenia
    (np. dwa autolapy 400 m -> 1 powtórzenie 0.80 km). Dla biegów ciągłych zwraca pustą listę.
    """
    has_rest = any(lap.lap_kind == "rest" for lap in classified_laps)
    if not has_rest:
        return []

    groups: list[list[ActivityLapRecord]] = []
    current: list[ActivityLapRecord] = []
    for lap in classified_laps:
        if lap.lap_kind == "work":
            current.append(lap)
        elif current:
            groups.append(current)
            current = []
    if current:
        groups.append(current)

    reps: list[WorkRepSummary] = []
    for idx, grp in enumerate(groups, 1):
        dist_m = sum(lap.distance_m for lap in grp)
        dur_s = sum(lap.duration_sec for lap in grp)
        if dist_m <= 0 or dur_s <= 0:
            continue
        speed = dist_m / dur_s
        hrs = [lap.avg_hr for lap in grp if lap.avg_hr is not None]
        max_hrs = [lap.max_hr for lap in grp if lap.max_hr is not None]
        cads = [lap.avg_cadence for lap in grp if lap.avg_cadence is not None]
        gcts = [lap.gct_ms for lap in grp if lap.gct_ms is not None]
        vrs = [lap.vr_pct for lap in grp if lap.vr_pct is not None]

        reps.append(
            WorkRepSummary(
                rep_index=idx,
                distance_km=round(dist_m / 1000.0, 2),
                duration_sec=round(dur_s, 1),
                pace_str=speed_to_pace_str(speed) or "-",
                avg_hr=round(mean(hrs)) if hrs else None,
                max_hr=max(max_hrs) if max_hrs else None,
                cadence_spm=round(mean(cads)) if cads else None,
                gct_ms=round(mean(gcts), 1) if gcts else None,
                vr_pct=round(mean(vrs), 2) if vrs else None,
            )
        )
    return reps


def _weighted_avg(values: list[tuple[float, float]]) -> float | None:
    total_w = sum(w for _, w in values if w > 0)
    if total_w <= 0:
        return None
    return sum(v * w for v, w in values if w > 0) / total_w


def _compute_half_drifts(
    work_laps: list[ActivityLapRecord],
) -> tuple[float | None, float | None, float | None]:
    """
    Zwraca (cardiac_drift_pct, gct_drift_pct, cadence_drift_spm) między 1. a 2. połową biegu ciągłego.
    Dodatni cardiac_drift_pct oznacza spadek efektywności (wyższe HR przy tej samej prędkości).
    """
    if len(work_laps) < 4:
        return None, None, None

    mid = len(work_laps) // 2
    first, second = work_laps[:mid], work_laps[mid:]

    def _ef(segment: list[ActivityLapRecord]) -> float | None:
        spd = _weighted_avg(
            [(lap.avg_speed_mps, lap.duration_sec) for lap in segment if lap.avg_speed_mps]
        )
        hr = _weighted_avg(
            [(float(lap.avg_hr), lap.duration_sec) for lap in segment if lap.avg_hr]
        )
        return (spd / hr) if (spd and hr and hr > 0) else None

    ef1, ef2 = _ef(first), _ef(second)
    cardiac_drift = round(((ef1 - ef2) / ef1) * 100.0, 1) if (ef1 and ef2 and ef1 > 0) else None

    gct1 = _weighted_avg([(lap.gct_ms, lap.duration_sec) for lap in first if lap.gct_ms])
    gct2 = _weighted_avg([(lap.gct_ms, lap.duration_sec) for lap in second if lap.gct_ms])
    gct_drift = round(((gct2 - gct1) / gct1) * 100.0, 1) if (gct1 and gct2 and gct1 > 0) else None

    cad1 = _weighted_avg([(lap.avg_cadence, lap.duration_sec) for lap in first if lap.avg_cadence])
    cad2 = _weighted_avg([(lap.avg_cadence, lap.duration_sec) for lap in second if lap.avg_cadence])
    cad_drift = round(cad2 - cad1, 1) if (cad1 is not None and cad2 is not None) else None

    return cardiac_drift, gct_drift, cad_drift


def _format_weather_compact(act: ActivityRecord) -> str | None:
    parts: list[str] = []
    if act.weather_temp_c is not None:
        parts.append(f"{act.weather_temp_c:.1f}°C")
    if act.weather_wind_kmh is not None:
        parts.append(f"wiatr {act.weather_wind_kmh:.0f} km/h")
    if act.weather_humidity_pct is not None:
        parts.append(f"wilg. {act.weather_humidity_pct}%")
    if act.weather_condition:
        parts.append(act.weather_condition)
    return ", ".join(parts) if parts else None


def _detect_run_flags(
    *,
    pct_lthr: float | None,
    avg_cadence: float | None,
    avg_gct: float | None,
    avg_vo: float | None,
    avg_vr: float | None,
    cardiac_drift_pct: float | None,
    gct_drift_pct: float | None,
    cadence_drift_spm: float | None,
    work_reps: list[WorkRepSummary],
    lthr_bpm: int,
) -> list[str]:
    """Deterministycznie wykrywa sygnały biomechaniczne i bioenergetyczne w Pythonie."""
    flags: list[str] = []

    if cardiac_drift_pct is not None and cardiac_drift_pct > 5.0:
        if gct_drift_pct is not None and gct_drift_pct >= 3.0:
            flags.append(f"substrate_depletion(Pa:HR={cardiac_drift_pct:+.1f}%,GCT={gct_drift_pct:+.1f}%)")
        else:
            flags.append(f"cardiac_drift(Pa:HR={cardiac_drift_pct:+.1f}%)")

    if gct_drift_pct is not None and gct_drift_pct > 3.0 and (avg_vr is not None and avg_vr > 8.5):
        flags.append(f"spring_failure(GCT={gct_drift_pct:+.1f}%,VR={avg_vr:.1f}%)")

    if (
        cadence_drift_spm is not None
        and cadence_drift_spm <= -4.0
        and gct_drift_pct is not None
        and gct_drift_pct >= 5.0
    ):
        flags.append(f"neuromuscular_fatigue(cad={cadence_drift_spm:+.0f}spm,GCT={gct_drift_pct:+.1f}%)")

    if avg_cadence is not None and avg_gct is not None:
        is_fast = pct_lthr is not None and pct_lthr >= 90.0
        if (is_fast and avg_cadence < 175 and avg_gct > 230) or (
            not is_fast and avg_cadence < 165 and avg_gct > 270
        ):
            flags.append(f"overstriding(cad={round(avg_cadence)}spm,GCT={avg_gct:.0f}ms)")

    if (avg_vo is not None and avg_vo > 9.5) or (avg_vr is not None and avg_vr > 8.5):
        flags.append(f"high_vertical_oscillation(VO={avg_vo or 0:.1f}cm,VR={avg_vr or 0:.1f}%)")

    if work_reps and len(work_reps) >= 3:
        rep_paces_sec = [
            (r.duration_sec / r.distance_km) for r in work_reps if r.distance_km > 0
        ]
        if len(rep_paces_sec) >= 3:
            avg_pace_s = mean(rep_paces_sec)
            if (avg_pace_s - rep_paces_sec[0]) > 4.0 and (max(rep_paces_sec[1:]) - rep_paces_sec[0]) >= 5.0:
                flags.append("interval_fast_start")
        over_lthr = sum(1 for r in work_reps if r.avg_hr is not None and r.avg_hr > lthr_bpm)
        if over_lthr / len(work_reps) >= 0.2 and (pct_lthr is None or pct_lthr < 98.0):
            flags.append(f"reps_above_lthr({over_lthr}/{len(work_reps)})")

    return flags


def summarize_activity(act: ActivityRecord, *, lthr_bpm: int) -> ExecutedActivitySummary:
    """Przetwarza ActivityRecord w kompaktowe ExecutedActivitySummary dla kontekstu LLM."""
    classified_laps = classify_laps(act.laps) if act.sport_type == "run" else act.laps
    work_laps = [lap for lap in classified_laps if lap.lap_kind == "work"]
    work_reps = _aggregate_work_reps(classified_laps) if act.sport_type == "run" else []

    # Dla interwałów bierzemy biomechanikę wyłącznie z lapów roboczych (pomijamy marsz w przerwach!)
    work_cad = (
        _weighted_avg([(lap.avg_cadence, lap.duration_sec) for lap in work_laps if lap.avg_cadence])
        if work_laps
        else act.avg_cadence
    )
    work_gct = (
        _weighted_avg([(lap.gct_ms, lap.duration_sec) for lap in work_laps if lap.gct_ms])
        if work_laps
        else act.avg_gct_ms
    )
    work_vo = (
        _weighted_avg([(lap.vo_cm, lap.duration_sec) for lap in work_laps if lap.vo_cm])
        if work_laps
        else act.avg_vo_cm
    )
    work_vr = (
        _weighted_avg([(lap.vr_pct, lap.duration_sec) for lap in work_laps if lap.vr_pct])
        if work_laps
        else act.avg_vr_pct
    )

    cardiac_drift = gct_drift = cad_drift = None
    if act.sport_type == "run" and not work_reps:
        cardiac_drift, gct_drift, cad_drift = _compute_half_drifts(work_laps)

    pct_lthr = round((act.avg_hr / lthr_bpm) * 100.0, 1) if (act.avg_hr and lthr_bpm > 0) else None

    flags = (
        _detect_run_flags(
            pct_lthr=pct_lthr,
            avg_cadence=work_cad,
            avg_gct=work_gct,
            avg_vo=work_vo,
            avg_vr=work_vr,
            cardiac_drift_pct=cardiac_drift,
            gct_drift_pct=gct_drift,
            cadence_drift_spm=cad_drift,
            work_reps=work_reps,
            lthr_bpm=lthr_bpm,
        )
        if act.sport_type == "run"
        else []
    )

    avg_speed = (
        act.avg_speed_mps
        if act.avg_speed_mps
        else (act.distance_m / act.duration_sec if act.distance_m > 0 and act.duration_sec > 0 else None)
    )

    return ExecutedActivitySummary(
        sport_type=act.sport_type,
        name=act.name,
        start_time=act.start_time_local.strftime("%H:%M") if act.start_time_local else None,
        distance_km=round(act.distance_m / 1000.0, 2),
        duration_min=round(act.duration_sec / 60.0, 1),
        avg_pace_str=speed_to_pace_str(avg_speed) if act.sport_type == "run" else None,
        avg_hr=act.avg_hr,
        max_hr=act.max_hr,
        pct_lthr=pct_lthr,
        aerobic_te=round(act.aerobic_te, 1) if act.aerobic_te is not None else None,
        anaerobic_te=round(act.anaerobic_te, 1) if act.anaerobic_te is not None else None,
        avg_cadence_work_spm=round(work_cad) if work_cad is not None else None,
        avg_gct_work_ms=round(work_gct, 1) if work_gct is not None else None,
        avg_vr_work_pct=round(work_vr, 2) if work_vr is not None else None,
        cardiac_drift_pct=cardiac_drift,
        gct_drift_pct=gct_drift,
        weather_summary=_format_weather_compact(act),
        swolf=act.avg_swolf,
        work_reps=work_reps,
        biomech_flags=flags,
    )


def build_recovery_context(
    today: DailyMetricsRecord | None,
    history_7d: list[dict[str, Any]],
    *,
    preferences: TrainingPreferences,
    is_rest_day: bool,
) -> RecoveryContext:
    """Buduje kontekst regeneracji wraz z trendami 7d i deterministycznymi flagami ANS."""
    if today is None:
        return RecoveryContext(ans_flags=["missing_today_biometrics"])

    hrv_vals = [float(r["hrv_last_night_ms"]) for r in history_7d if r.get("hrv_last_night_ms") is not None]
    rhr_vals = [int(r["rhr_bpm"]) for r in history_7d if r.get("rhr_bpm") is not None]
    sleep_mins = [
        round(int(r["sleep_total_sec"]) / 60)
        for r in history_7d
        if r.get("sleep_total_sec") is not None and int(r["sleep_total_sec"]) > 0
    ]

    hrv_7d_avg = today.hrv_weekly_avg_ms or (mean(hrv_vals) if hrv_vals else None)
    hrv_delta_pct = (
        round(((today.hrv_last_night_ms - hrv_7d_avg) / hrv_7d_avg) * 100.0, 1)
        if (today.hrv_last_night_ms is not None and hrv_7d_avg and hrv_7d_avg > 0)
        else None
    )

    rhr_7d_avg = today.rhr_7d_avg_bpm or (round(mean(rhr_vals)) if rhr_vals else None)
    rhr_delta = (
        today.rhr_bpm - rhr_7d_avg
        if (today.rhr_bpm is not None and rhr_7d_avg is not None)
        else None
    )

    target_sleep_min = round(preferences.sleep_target_hours * 60)
    sleep_debt_7d = (
        sum(max(0, target_sleep_min - m) for m in sleep_mins) if sleep_mins else None
    )

    sleep_dur_min = round(today.sleep_total_sec / 60) if today.sleep_total_sec else None
    deep_min = round(today.sleep_deep_sec / 60) if today.sleep_deep_sec else None
    rem_min = round(today.sleep_rem_sec / 60) if today.sleep_rem_sec else None
    baseline_range = (
        [today.hrv_baseline_low_ms, today.hrv_baseline_high_ms]
        if (today.hrv_baseline_low_ms is not None and today.hrv_baseline_high_ms is not None)
        else None
    )

    flags: list[str] = []
    if (
        rhr_delta is not None
        and rhr_delta >= 5
        and today.hrv_last_night_ms is not None
        and today.hrv_baseline_low_ms is not None
        and today.hrv_last_night_ms < today.hrv_baseline_low_ms
    ):
        flags.append(f"emergency_reduction_trigger(RHR+{rhr_delta}bpm,HRV<baseline)")

    if (
        today.hrv_last_night_ms is not None
        and today.hrv_baseline_high_ms is not None
        and today.hrv_last_night_ms > today.hrv_baseline_high_ms + 3.0
        and rhr_delta is not None
        and rhr_delta <= -4
    ):
        flags.append("parasympathetic_saturation")

    if is_rest_day and today.avg_stress is not None and today.avg_stress > 35 and (today.bb_drain or 0) > 45:
        flags.append(f"high_non_training_stress(stress={today.avg_stress},bb_drain={today.bb_drain})")

    if is_rest_day and today.steps is not None and today.steps < 4000:
        flags.append(f"sedentary_stagnation(steps={today.steps})")

    if sleep_dur_min is not None and sleep_dur_min < 390:
        flags.append(f"short_sleep({sleep_dur_min}min)")

    return RecoveryContext(
        hrv_ms=today.hrv_last_night_ms,
        hrv_baseline_range_ms=baseline_range,
        hrv_7d_delta_pct=hrv_delta_pct,
        rhr_bpm=today.rhr_bpm,
        rhr_delta_vs_7d_bpm=rhr_delta,
        sleep_score=today.sleep_score,
        sleep_duration_min=sleep_dur_min,
        sleep_deep_min=deep_min,
        sleep_rem_min=rem_min,
        sleep_debt_7d_min=sleep_debt_7d,
        bb_morning=today.bb_morning,
        bb_evening=today.bb_evening,
        bb_drain=today.bb_drain,
        steps=today.steps,
        avg_stress=today.avg_stress,
        ans_flags=flags,
    )


def build_rolling_load_context(
    audit_date: dt.date,
    activities_28d: list[dict[str, Any]],
    strength_7d: list[dict[str, Any]],
    *,
    athlete: AthleteProfile,
) -> RollingLoadContext:
    """Oblicza obciążenie kroczące 7d/28d, ACWR, ciężkie dni w 72h i zwięzły opis wczoraj."""
    cutoff_7d = audit_date - dt.timedelta(days=6)
    cutoff_72h = audit_date - dt.timedelta(days=2)
    yesterday = audit_date - dt.timedelta(days=1)

    run_28d_km = sum(
        float(a.get("distance_m") or 0.0) / 1000.0
        for a in activities_28d
        if a.get("sport_type") == "run"
    )
    run_7d_km = sum(
        float(a.get("distance_m") or 0.0) / 1000.0
        for a in activities_28d
        if a.get("sport_type") == "run" and a.get("activity_date") is not None and a["activity_date"] >= cutoff_7d
    )
    weekly_avg_28d = run_28d_km / 4.0
    acwr = round(run_7d_km / weekly_avg_28d, 2) if weekly_avg_28d > 0.5 else None

    hard_days: set[dt.date] = set()
    for a in activities_28d:
        a_date = a.get("activity_date")
        if a_date is None or a_date < cutoff_72h or a_date >= audit_date:
            continue
        aero = float(a.get("aerobic_te") or 0.0)
        anaero = float(a.get("anaerobic_te") or 0.0)
        avg_hr = a.get("avg_hr")
        if aero >= 3.5 or anaero >= 2.0 or (avg_hr is not None and int(avg_hr) >= round(athlete.lthr_bpm * 0.92)):
            hard_days.add(a_date)

    y_parts: list[str] = []
    for a in activities_28d:
        if a.get("activity_date") == yesterday:
            km = float(a.get("distance_m") or 0.0) / 1000.0
            mins = float(a.get("duration_sec") or 0.0) / 60.0
            hr = f", HR {a['avg_hr']}" if a.get("avg_hr") else ""
            y_parts.append(f"{a.get('name', 'Aktywność')} ({km:.1f} km / {mins:.0f} min{hr})")
    for s in strength_7d:
        if s.get("session_date") == yesterday:
            y_parts.append(f"Siłownia {str(s.get('routine_key', '')).upper()} ({s.get('total_sets', 0)} serii)")

    return RollingLoadContext(
        last_7d_run_km=round(run_7d_km, 1),
        last_28d_weekly_avg_km=round(weekly_avg_28d, 1),
        acwr_ratio=acwr,
        hard_sessions_last_72h=len(hard_days),
        strength_sessions_last_7d=len(strength_7d),
        yesterday_summary=" + ".join(y_parts) if y_parts else "Dzień wolny / brak aktywności",
    )
