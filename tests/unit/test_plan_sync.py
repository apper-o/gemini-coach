"""Testy jednostkowe synchronizacji 4-tygodniowego planu (diff/override) i szablonów promptów."""

from __future__ import annotations

import datetime as dt
from pathlib import Path
from typing import Any, cast

import yaml

from coach.config import load_all_configs
from coach.domain.contracts import (
    ComplianceSummary,
    DailyAuditContext,
    MesocyclePlanContext,
    MesocyclePlanOutput,
    PlannedDayOutput,
    PlannedWeekSummary,
    RecoveryContext,
    RollingLoadContext,
    WeeklyHistoryBlock,
)
from coach.domain.plan import load_and_validate_plan
from coach.prompts.renderer import render_daily_prompt, render_plan_prompt
from coach.services.plan_sync import build_plan_context_for_date, sync_plan_file_to_db
from coach.storage.plan_files import canonical_day_snapshot, render_plan_yaml, write_plan_file
from coach.storage.repositories import CoachRepository


def _build_plan_output(start: dt.date = dt.date(2026, 12, 21)) -> MesocyclePlanOutput:
    phases: list[Any] = ["build", "build", "peak", "deload"]
    days = []
    for i in range(28):
        cur = start + dt.timedelta(days=i)
        w = (i // 7) + 1
        is_sat = cur.weekday() == 5
        days.append(
            PlannedDayOutput(
                date=cur,
                week=w,
                phase=phases[w - 1],
                type="strength" if is_sat else "run",
                title="Siłownia: FBW A" if is_sat else "Easy Run Z2",
                target="FBW A RIR 2-3" if is_sat else "8 km Z2 @ 5:35/km",
                distance_km=2.0 if is_sat else 8.0,
                zone="Z1" if is_sat else "Z2",
            )
        )
    return MesocyclePlanOutput(
        rationale="Spójny 4-tygodniowy mezocykl pod 800m.",
        weeks=[
            PlannedWeekSummary(week=i + 1, phase=p, target_run_km=36.0, easy_pct=80, focus=f"Tydzień {i + 1}")
            for i, p in enumerate(phases)
        ],
        days=days,
    )


class _FakePlanRepo:
    """Minimalna atrapa CoachRepository w pamięci do testów diff/rewizji bez bazy danych."""

    def __init__(self, plan_path: Path) -> None:
        plan = load_and_validate_plan(plan_path)
        self.planned_days: dict[dt.date, dict[str, Any]] = {}
        self.revisions: list[dict[str, Any]] = []
        self._seen_hashes: set[tuple[int, str]] = set()
        for idx, d in enumerate(plan.days, 1):
            snap = canonical_day_snapshot(d, apply_override=False)
            self.planned_days[d.date] = {
                "id": idx,
                "baseline_payload": snap,
                "latest_reason": None,
            }

    def get_planned_day(self, workout_date: dt.date) -> dict[str, Any] | None:
        return self.planned_days.get(workout_date)

    def record_plan_revision(self, **kwargs: Any) -> bool:
        key = (int(kwargs["planned_day_id"]), str(kwargs["content_hash"]))
        if key in self._seen_hashes:
            return False
        self._seen_hashes.add(key)
        self.revisions.append(kwargs)
        self.planned_days[kwargs["workout_date"]]["latest_reason"] = kwargs["reason"]
        return True


def test_plan_yaml_render_roundtrip_and_phone_override_sync_idempotency(tmp_path: Path) -> None:
    plan_output = _build_plan_output()
    plan_path = tmp_path / "current_plan.yaml"
    yaml_text = render_plan_yaml(plan_output, mesocycle_id="2026-12-21_4w", goal="800m")
    write_plan_file(plan_path, yaml_text)

    fake_repo = _FakePlanRepo(plan_path)

    # 1. Bez zmian -> 0 rewizji
    _, r0 = sync_plan_file_to_db(plan_path, cast(CoachRepository, fake_repo))
    assert r0.new_revisions_recorded == 0
    assert r0.modified_dates == []

    # 2. Użytkownik edytuje sobotę 2026-12-26 przez blok override + edytuje bezpośrednio niedzielę 2026-12-27
    raw = yaml.safe_load(plan_path.read_text(encoding="utf-8"))
    raw["days"][5]["override"] = {
        "type": "run",
        "title": "VO2max 5x800m",
        "target": "5x800m @ 3:45/km",
        "distance_km": 6.0,
        "zone": "Z5",
        "reason": "Przeniosłem piątkowe VO2max na sobotę",
    }
    raw["days"][6]["distance_km"] = 10.5  # przypadkowa edycja bez override -> defense-in-depth!
    plan_path.write_text(yaml.safe_dump(raw, sort_keys=False, allow_unicode=True), encoding="utf-8")

    plan, r1 = sync_plan_file_to_db(plan_path, cast(CoachRepository, fake_repo))
    assert r1.new_revisions_recorded == 2
    assert len(fake_repo.revisions) == 2
    assert fake_repo.revisions[0]["source"] == "yaml_override"
    assert fake_repo.revisions[0]["reason"] == "Przeniosłem piątkowe VO2max na sobotę"
    assert fake_repo.revisions[1]["source"] == "yaml_direct_edit"

    # 3. Ponowny sync bez nowych zmian -> idempotentny (0 nowych rewizji!)
    _, r2 = sync_plan_file_to_db(plan_path, cast(CoachRepository, fake_repo))
    assert r2.new_revisions_recorded == 0
    assert len(fake_repo.revisions) == 2

    # 4. Kontekst dla soboty przekazuje oryginał, nową wersję, diff oraz reason
    today_ctx, tomorrow_ctx, day_after = build_plan_context_for_date(
        plan, dt.date(2026, 12, 26), cast(CoachRepository, fake_repo)
    )
    assert today_ctx is not None
    assert today_ctx.was_modified is True
    assert today_ctx.original.workout_type == "strength"
    assert today_ctx.effective.workout_type == "run"
    assert today_ctx.user_reason == "Przeniosłem piątkowe VO2max na sobotę"
    assert tomorrow_ctx is not None and tomorrow_ctx.distance_km == 10.5
    assert day_after is not None


def test_prompt_templates_are_compact_and_contain_structured_context() -> None:
    configs = load_all_configs(Path("config"))
    daily_ctx = DailyAuditContext(
        audit_date=dt.date(2026, 12, 20),
        day_of_week="Niedziela",
        is_week_end=True,
        athlete_goal="800m",
        lthr_bpm=181,
        hr_zones=configs.athlete.hr_zones.as_dict(),
        pace_zones=configs.athlete.pace_zones.as_dict(),
        recovery=RecoveryContext(hrv_ms=62.0, rhr_bpm=47, ans_flags=["parasympathetic_saturation"]),
        compliance=ComplianceSummary(workout_type_matched=True),
        rolling_load=RollingLoadContext(
            last_7d_run_km=28.0,
            last_28d_weekly_avg_km=32.0,
            acwr_ratio=0.88,
            hard_sessions_last_72h=1,
            strength_sessions_last_7d=1,
            yesterday_summary="VO2max 6.0 km",
        ),
        evening_routine_options=configs.evening_routine.option_names(),
    )
    daily_prompt = render_daily_prompt(daily_ctx)
    assert "ZAMKNIĘCIE TYGODNIA" in daily_prompt
    assert "parasympathetic_saturation" in daily_prompt
    # Szacunkowy rozmiar < ~1200 tokenów (ok. 4 znaki/token -> < 4800 znaków)
    assert len(daily_prompt) < 4800

    plan_ctx = MesocyclePlanContext(
        start_date=dt.date(2026, 12, 21),
        end_date=dt.date(2027, 1, 17),
        athlete_goal="800m",
        lthr_bpm=181,
        hr_zones=configs.athlete.hr_zones.as_dict(),
        pace_zones=configs.athlete.pace_zones.as_dict(),
        phase_sequence=configs.preferences.mesocycle_phases,
        weekday_preferences=configs.preferences.weekday_preferences,
        history_6w=[
            WeeklyHistoryBlock(
                week_start=dt.date(2026, 12, 14),
                run_km=26.7,
                run_sessions=4,
                strength_sessions=1,
                swim_m=0,
                avg_hrv_ms=58.0,
                avg_rhr_bpm=49.0,
            )
        ],
    )
    plan_prompt = render_plan_prompt(plan_ctx)
    assert "4-tygodniowy mezocykl" in plan_prompt
    assert "2026-12-21" in plan_prompt
