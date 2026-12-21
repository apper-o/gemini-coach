"""Kontrakty wejścia/wyjścia dla Google Gemini (Structured Outputs / Pydantic)."""

from __future__ import annotations

import datetime as dt
from dataclasses import dataclass
from typing import Literal

from pydantic import BaseModel, Field, model_validator

from coach.config import PhaseName
from coach.domain.plan import WorkoutType

# ==============================================================================
# TRYB 1: DAILY — WEJŚCIE (Minimalistyczny, deterministycznie wyliczony kontekst)
# ==============================================================================


class PlannedDaySummary(BaseModel):
    workout_date: dt.date
    week_number: int
    week_phase: PhaseName
    workout_type: WorkoutType
    title: str
    target: str
    distance_km: float
    intensity_zone: str | None = None


class PlanOverrideContext(BaseModel):
    was_modified: bool = False
    original: PlannedDaySummary
    effective: PlannedDaySummary
    diff_summary: str | None = None
    user_reason: str | None = None


class RecoveryContext(BaseModel):
    hrv_ms: float | None = None
    hrv_baseline_range_ms: list[float] | None = None
    hrv_7d_delta_pct: float | None = None
    rhr_bpm: int | None = None
    rhr_delta_vs_7d_bpm: int | None = None
    sleep_score: int | None = None
    sleep_duration_min: int | None = None
    sleep_deep_min: int | None = None
    sleep_rem_min: int | None = None
    sleep_debt_7d_min: int | None = None
    bb_morning: int | None = None
    bb_evening: int | None = None
    bb_drain: int | None = None
    steps: int | None = None
    avg_stress: int | None = None
    ans_flags: list[str] = Field(default_factory=list)


class WorkRepSummary(BaseModel):
    rep_index: int
    distance_km: float
    duration_sec: float
    pace_str: str
    avg_hr: int | None = None
    max_hr: int | None = None
    cadence_spm: int | None = None
    gct_ms: float | None = None
    vr_pct: float | None = None


class ExecutedActivitySummary(BaseModel):
    sport_type: str
    name: str
    start_time: str | None = None
    distance_km: float
    duration_min: float
    avg_pace_str: str | None = None
    avg_hr: int | None = None
    max_hr: int | None = None
    pct_lthr: float | None = None
    aerobic_te: float | None = None
    anaerobic_te: float | None = None
    avg_cadence_work_spm: int | None = None
    avg_gct_work_ms: float | None = None
    avg_vr_work_pct: float | None = None
    cardiac_drift_pct: float | None = None
    gct_drift_pct: float | None = None
    weather_summary: str | None = None
    swolf: int | None = None
    work_reps: list[WorkRepSummary] = Field(default_factory=list)
    biomech_flags: list[str] = Field(default_factory=list)


class ComplianceSummary(BaseModel):
    distance_delta_km: float | None = None
    distance_compliance_pct: float | None = None
    intensity_mismatch: str | None = None
    workout_type_matched: bool


class RollingLoadContext(BaseModel):
    last_7d_run_km: float
    last_28d_weekly_avg_km: float
    acwr_ratio: float | None = None
    hard_sessions_last_72h: int
    strength_sessions_last_7d: int
    yesterday_summary: str


class DailyAuditContext(BaseModel):
    """Kompaktowy kontekst przekazywany do Gemini w trybie `daily`."""

    audit_date: dt.date
    day_of_week: str
    is_week_end: bool
    athlete_goal: str
    lthr_bpm: int
    hr_zones: dict[str, str]
    pace_zones: dict[str, str]
    plan_today: PlanOverrideContext | None = None
    plan_tomorrow: PlannedDaySummary | None = None
    plan_day_after_type: str | None = None
    recovery: RecoveryContext
    executed_activities: list[ExecutedActivitySummary] = Field(default_factory=list)
    strength_summary: str | None = None
    compliance: ComplianceSummary
    rolling_load: RollingLoadContext
    user_note: str | None = None
    evening_routine_options: list[str] = Field(default_factory=list)


# ==============================================================================
# TRYB 1: DAILY — WYJŚCIE (Gemini response_schema)
# ==============================================================================


class OverrideEvaluation(BaseModel):
    is_justified: bool
    verdict: str = Field(..., max_length=400)
    impact_on_mesocycle: str = Field(..., max_length=400)


class CoachingIssue(BaseModel):
    category: Literal["decision", "pacing", "biomechanics", "recovery", "collision"]
    title: str
    diagnosis: str
    correction: str


class EveningProtocol(BaseModel):
    nutrition_and_hydration: str
    add_or_extend: list[str] = Field(default_factory=list, max_length=3)
    skip_or_shorten: list[str] = Field(default_factory=list, max_length=3)
    sleep_hygiene: str


class NextDayDecision(BaseModel):
    decision: Literal["execute_plan", "tactical_adjust", "emergency_reduce"]
    directive: str
    motor_or_tactical_cue: str
    physiological_rationale: str


class DailyAuditOutput(BaseModel):
    """Wymuszony schemat odpowiedzi Gemini dla trybu `daily`."""

    workout_classification: str
    adherence_status: Literal[
        "on_plan",
        "modified_justified",
        "modified_unjustified",
        "partial",
        "missed",
        "unplanned_rest",
    ]
    override_evaluation: OverrideEvaluation | None = None
    strengths: list[str] = Field(default_factory=list, max_length=2)
    issues: list[CoachingIssue] = Field(default_factory=list, max_length=3)
    physiological_context: str
    summary_and_adaptation: str
    muscular_drain: str
    ans_balance: str
    evening_protocol: EveningProtocol
    next_day_decision: NextDayDecision


# ==============================================================================
# TRYB 2: PLAN (4-TYGODNIOWY MEZOCYKL) — WEJŚCIE I WYJŚCIE
# ==============================================================================


class WeeklyHistoryBlock(BaseModel):
    week_start: dt.date
    run_km: float
    run_sessions: int
    strength_sessions: int
    swim_m: int
    avg_hrv_ms: float | None = None
    avg_rhr_bpm: float | None = None


class MesocyclePlanContext(BaseModel):
    """Kompaktowy kontekst z PostgreSQL + config/*.yaml dla trybu `plan`."""

    start_date: dt.date
    end_date: dt.date
    athlete_goal: str
    secondary_goal: str | None = None
    lthr_bpm: int
    hr_zones: dict[str, str]
    pace_zones: dict[str, str]
    phase_sequence: list[PhaseName] = Field(..., min_length=4, max_length=4)
    weekday_preferences: dict[str, str | None]
    history_6w: list[WeeklyHistoryBlock]
    recent_strength_baselines: dict[str, list[str]] = Field(default_factory=dict)
    recent_notes: list[str] = Field(default_factory=list)


class PlannedWeekSummary(BaseModel):
    week: int = Field(..., ge=1, le=4)
    phase: PhaseName
    target_run_km: float = Field(..., ge=0.0)
    easy_pct: int = Field(..., ge=0, le=100)
    focus: str


class PlannedDayOutput(BaseModel):
    date: dt.date
    week: int = Field(..., ge=1, le=4)
    phase: PhaseName
    type: WorkoutType
    title: str
    target: str
    distance_km: float = Field(..., ge=0.0)
    zone: str | None = None
    notes: str | None = None


class MesocyclePlanOutput(BaseModel):
    """Wymuszony schemat odpowiedzi Gemini dla 4-tygodniowego planu."""

    rationale: str
    weeks: list[PlannedWeekSummary] = Field(..., min_length=4, max_length=4)
    days: list[PlannedDayOutput] = Field(..., min_length=28, max_length=28)

    @model_validator(mode="after")
    def validate_28_consecutive_days(self) -> MesocyclePlanOutput:
        dates = [d.date for d in self.days]
        if len(set(dates)) != 28:
            raise ValueError("Plan musi zawierać 28 unikalnych dat.")
        for idx in range(1, len(dates)):
            if (dates[idx] - dates[idx - 1]).days != 1:
                raise ValueError("Daty w planie 4-tygodniowym muszą być ciągłe dzień po dniu.")
        return self


@dataclass(slots=True)
class LLMResult[T: BaseModel]:
    """Zwalidowany wynik wywołania modelu LLM wraz z metadanymi zużycia tokenów."""

    data: T
    model: str
    prompt_tokens: int | None
    output_tokens: int | None
    raw_text: str
