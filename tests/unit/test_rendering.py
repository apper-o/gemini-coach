"""Testy jednostkowe deterministycznego renderowania HTML, Step Summary i Telegram captions."""

from __future__ import annotations

import datetime as dt
from pathlib import Path

from coach.domain.contracts import (
    CoachingIssue,
    ComplianceSummary,
    DailyAuditContext,
    DailyAuditOutput,
    EveningProtocol,
    ExecutedActivitySummary,
    MesocyclePlanOutput,
    NextDayDecision,
    OverrideEvaluation,
    PlannedDayOutput,
    PlannedDaySummary,
    PlannedWeekSummary,
    PlanOverrideContext,
    RecoveryContext,
    RollingLoadContext,
    WorkRepSummary,
)
from coach.exceptions import PlanValidationError
from coach.rendering.html_renderer import (
    render_daily_report_html,
    render_daily_step_summary_md,
    render_mesocycle_plan_html,
    render_plan_step_summary_md,
)
from coach.rendering.telegram_formatter import (
    TELEGRAM_CAPTION_LIMIT,
    format_daily_caption,
    format_plan_caption,
    format_plan_validation_alert,
)


def _sample_daily_pair() -> tuple[DailyAuditContext, DailyAuditOutput]:
    orig = PlannedDaySummary(
        workout_date=dt.date(2026, 12, 19),
        week_number=1,
        week_phase="build",
        workout_type="strength",
        title="Siłownia: FBW A",
        target="FBW A RIR 2-3",
        distance_km=2.0,
        intensity_zone="Z1",
    )
    eff = orig.model_copy(
        update={
            "workout_type": "run",
            "title": "VO2max 5x800m",
            "target": "5x800m @ 3:45/km",
            "distance_km": 6.0,
            "intensity_zone": "Z5",
        }
    )
    ctx = DailyAuditContext(
        audit_date=dt.date(2026, 12, 19),
        day_of_week="Sobota",
        is_week_end=False,
        athlete_goal="800m",
        lthr_bpm=181,
        hr_zones={"z1": "118-144", "z2": "145-161", "z3": "162-170", "z4": "171-181", "z5": ">181"},
        pace_zones={"z1": ">6:00", "z2": "5:10-6:00", "z3": "4:30-5:10", "z4": "4:05-4:30", "z5": "<4:05"},
        plan_today=PlanOverrideContext(
            was_modified=True,
            original=orig,
            effective=eff,
            diff_summary="type: 'strength' -> 'run'",
            user_reason="Przeniosłem piątkowy akcent na sobotę <świeże nogi>",
        ),
        recovery=RecoveryContext(
            hrv_ms=62.0,
            hrv_baseline_range_ms=[45.0, 56.0],
            rhr_bpm=47,
            rhr_delta_vs_7d_bpm=-2,
            sleep_score=73,
            sleep_duration_min=389,
            bb_morning=92,
            bb_evening=34,
            avg_stress=24,
            steps=13496,
        ),
        executed_activities=[
            ExecutedActivitySummary(
                sport_type="run",
                name="Warsaw Track Running",
                start_time="14:09",
                distance_km=4.42,
                duration_min=28.3,
                avg_pace_str="3:48/km",
                avg_hr=152,
                max_hr=189,
                pct_lthr=84.0,
                avg_cadence_work_spm=185,
                avg_gct_work_ms=212.0,
                avg_vr_work_pct=6.2,
                work_reps=[
                    WorkRepSummary(
                        rep_index=1,
                        distance_km=0.8,
                        duration_sec=184.0,
                        pace_str="3:50/km",
                        avg_hr=146,
                        max_hr=164,
                        cadence_spm=184,
                        gct_ms=215.5,
                        vr_pct=6.3,
                    )
                ],
            )
        ],
        compliance=ComplianceSummary(workout_type_matched=True, distance_delta_km=0.0),
        rolling_load=RollingLoadContext(
            last_7d_run_km=28.0,
            last_28d_weekly_avg_km=32.0,
            acwr_ratio=0.88,
            hard_sessions_last_72h=1,
            strength_sessions_last_7d=1,
            yesterday_summary="Rest Day",
        ),
    )
    audit = DailyAuditOutput(
        workout_classification="Interwał VO2max 5x800m",
        adherence_status="modified_justified",
        override_evaluation=OverrideEvaluation(
            is_justified=True,
            verdict="Rozsądna zamiana dnia po pełnym wypoczynku.",
            impact_on_mesocycle="Wymaga lekkiej korekty niedzielnego biegu.",
        ),
        strengths=["Bardzo dobra sztywność biegu (VR 6.2%, GCT 212 ms)."],
        issues=[
            CoachingIssue(
                category="pacing",
                title="Zbyt szybkie ostatnie powtórzenie",
                diagnosis="Rep 5 pobiegnięty w 3:35/km z HR 189.",
                correction="Trzymaj równe tempo 3:42-3:45/km.",
            )
        ],
        physiological_context="Wysoka gotowość parasympatyczna po dniu wolnym.",
        summary_and_adaptation="Mocny bodziec VO2max pod 800m.",
        muscular_drain="Wysokie zmęczenie włókien szybkokurczliwych.",
        ans_balance="Body Battery spadło do 34/100.",
        evening_protocol=EveningProtocol(
            nutrition_and_hydration="Węglowodany 1.2 g/kg + 500 ml elektrolitów.",
            add_or_extend=["Soleus Wall Stretch"],
            skip_or_shorten=["Rolowanie powięziowe (SMR)"],
            sleep_hygiene="Oddech 4-7-8 i 8h snu.",
        ),
        next_day_decision=NextDayDecision(
            decision="tactical_adjust",
            directive="9.5 km w Z1/niskim Z2 (HR < 145 bpm).",
            motor_or_tactical_cue="Luźna kadencja, zero przyspieszania.",
            physiological_rationale="Ochrona tkanek po przeniesionym akcencie Z5.",
        ),
    )
    return ctx, audit


def test_render_daily_html_summary_and_telegram_caption() -> None:
    ctx, audit = _sample_daily_pair()

    html_doc = render_daily_report_html(ctx, audit)
    assert "<!DOCTYPE html>" in html_doc
    assert "Modyfikacja planu z telefonu" in html_doc
    assert "&lt;świeże nogi&gt;" in html_doc  # poprawny autoescape HTML
    assert "3:50/km" in html_doc

    md_summary = render_daily_step_summary_md(ctx, audit)
    assert "Korekta planu (ZASADNA)" in md_summary
    assert "tactical_adjust" in md_summary

    caption = format_daily_caption(ctx, audit)
    assert len(caption) <= TELEGRAM_CAPTION_LIMIT
    assert "Zmiana planu (zasadna)" in caption
    assert "KOREKTA TAKTYCZNA" in caption


def test_render_mesocycle_plan_html_summary_caption_and_alert() -> None:
    start = dt.date(2026, 12, 21)
    phases = ["build", "build", "peak", "deload"]
    plan = MesocyclePlanOutput(
        rationale="Spójny blok 4-tygodniowy.",
        weeks=[
            PlannedWeekSummary(week=i + 1, phase=p, target_run_km=34.0 + i, easy_pct=80, focus=f"Cel T{i + 1}")  # type: ignore[arg-type]
            for i, p in enumerate(phases)
        ],
        days=[
            PlannedDayOutput(
                date=start + dt.timedelta(days=i),
                week=(i // 7) + 1,
                phase=phases[i // 7],  # type: ignore[arg-type]
                type="run",
                title="Easy Run",
                target="8 km Z2",
                distance_km=8.0,
                zone="Z2",
            )
            for i in range(28)
        ],
    )

    html_doc = render_mesocycle_plan_html("2026-12-21_4w", "800m", plan)
    assert "PLAN 4-TYGODNIOWY: 2026-12-21_4w" in html_doc
    assert "Tydzień 4" in html_doc

    md_summary = render_plan_step_summary_md("2026-12-21_4w", plan)
    assert "| T1 | `build`" in md_summary

    caption = format_plan_caption("2026-12-21_4w", plan)
    assert len(caption) <= TELEGRAM_CAPTION_LIMIT
    assert "NOWY PLAN 4-TYGODNIOWY" in caption

    alert = format_plan_validation_alert(
        Path("plans/current_plan.yaml"),
        PlanValidationError("Błąd składni YAML (linia 12)"),
    )
    assert "linia 12" in alert
    assert "GitHub Mobile" in alert
