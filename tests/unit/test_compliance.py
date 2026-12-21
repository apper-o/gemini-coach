"""Testy jednostkowe weryfikacji Plan vs. Wykonanie i deterministycznego fingerprintu."""

from __future__ import annotations

import datetime as dt
from pathlib import Path

from coach.config import load_all_configs
from coach.domain.compliance import compute_input_fingerprint, evaluate_compliance
from coach.domain.contracts import (
    DailyAuditContext,
    ExecutedActivitySummary,
    PlannedDaySummary,
    PlanOverrideContext,
    RecoveryContext,
    RollingLoadContext,
)


def _make_plan_ctx(
    workout_type: str = "run",
    distance_km: float = 8.0,
    zone: str | None = "Z2",
) -> PlanOverrideContext:
    summary = PlannedDaySummary(
        workout_date=dt.date(2026, 12, 19),
        week_number=1,
        week_phase="build",
        workout_type=workout_type,  # type: ignore[arg-type]
        title="Easy Run",
        target="8 km Z2",
        distance_km=distance_km,
        intensity_zone=zone,
    )
    return PlanOverrideContext(was_modified=False, original=summary, effective=summary)


def test_compliance_detects_hr_zone_overshoot_and_type_mismatch() -> None:
    configs = load_all_configs(Path("config"))

    # Zbyt szybki bieg w Z2 (śr. HR 170 > sufit Z2 161)
    fast_easy = [
        ExecutedActivitySummary(
            sport_type="run",
            name="Easy Run",
            distance_km=8.2,
            duration_min=42.0,
            avg_hr=170,
        )
    ]
    c_hr = evaluate_compliance(
        _make_plan_ctx("run", 8.0, "Z2"),
        fast_easy,
        had_strength=False,
        hr_zones=configs.athlete.hr_zones,
    )
    assert c_hr.workout_type_matched is True
    assert c_hr.distance_delta_km == 0.2
    assert c_hr.distance_compliance_pct == 102.5
    assert c_hr.intensity_mismatch is not None
    assert "Z2" in c_hr.intensity_mismatch

    # Zaplanowano siłownię, wykonano bieg
    c_type = evaluate_compliance(
        _make_plan_ctx("strength", 0.0, "Z1"),
        fast_easy,
        had_strength=False,
        hr_zones=configs.athlete.hr_zones,
    )
    assert c_type.workout_type_matched is False
    assert c_type.intensity_mismatch is not None
    assert "strength" in c_type.intensity_mismatch


def test_input_fingerprint_is_deterministic_and_sensitive_to_changes() -> None:
    configs = load_all_configs(Path("config"))
    plan_ctx = _make_plan_ctx("run", 8.0, "Z2")
    ctx = DailyAuditContext(
        audit_date=dt.date(2026, 12, 19),
        day_of_week="Sobota",
        is_week_end=False,
        athlete_goal="800m",
        lthr_bpm=181,
        hr_zones=configs.athlete.hr_zones.as_dict(),
        pace_zones=configs.athlete.pace_zones.as_dict(),
        plan_today=plan_ctx,
        recovery=RecoveryContext(hrv_ms=62.0, rhr_bpm=47),
        executed_activities=[],
        compliance=evaluate_compliance(plan_ctx, [], had_strength=False, hr_zones=configs.athlete.hr_zones),
        rolling_load=RollingLoadContext(
            last_7d_run_km=25.0,
            last_28d_weekly_avg_km=30.0,
            hard_sessions_last_72h=1,
            strength_sessions_last_7d=1,
            yesterday_summary="Rest",
        ),
    )

    fp1 = compute_input_fingerprint(ctx)
    fp2 = compute_input_fingerprint(ctx.model_copy(deep=True))
    assert fp1 == fp2
    assert len(fp1) == 64

    ctx_changed = ctx.model_copy(update={"user_note": "Boli łydka"})
    assert compute_input_fingerprint(ctx_changed) != fp1
