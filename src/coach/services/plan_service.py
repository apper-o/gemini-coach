"""Orkiestracja trybu `plan`: generowanie 4-tygodniowego mezocyklu z historii PostgreSQL."""

from __future__ import annotations

import datetime as dt
import logging
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from coach.clients.protocols import LLMGateway, TelegramGateway
from coach.config import CoachConfigs
from coach.domain.contracts import (
    MesocyclePlanContext,
    MesocyclePlanOutput,
    WeeklyHistoryBlock,
)
from coach.prompts.renderer import render_plan_prompt
from coach.rendering.html_renderer import render_mesocycle_plan_html, render_plan_step_summary_md
from coach.rendering.telegram_formatter import format_plan_caption
from coach.storage.plan_files import render_plan_yaml, snapshot_hash, write_plan_file
from coach.storage.repositories import CoachRepository

logger = logging.getLogger(__name__)


@dataclass(slots=True)
class PlanRunResult:
    mesocycle_id: str
    plan_output: MesocyclePlanOutput
    plan_yaml: str
    html_report: str
    step_summary_md: str
    prompt: str
    plan_path: Path
    telegram_sent: bool


def resolve_plan_start_date(ref_date: dt.date, explicit_start: dt.date | None = None) -> dt.date:
    """Wyznacza poniedziałek startu mezocyklu (lub zwraca jawnie podaną datę)."""
    if explicit_start is not None:
        return explicit_start
    days_until_monday = (7 - ref_date.weekday()) % 7
    return ref_date + dt.timedelta(days=days_until_monday)


def _format_strength_baselines(
    latest_sets: dict[str, list[dict[str, Any]]],
) -> dict[str, list[str]]:
    formatted: dict[str, list[str]] = {}
    for ex_name, sets in latest_sets.items():
        items: list[str] = []
        for s in sets:
            if s.get("duration_sec"):
                items.append(f"S{s['set_number']}: {s['duration_sec']}s")
            else:
                w = "mc" if s.get("is_bodyweight") and not s.get("weight_kg") else f"{s.get('weight_kg', 0):.1f}kg"
                items.append(f"S{s['set_number']}: {s.get('reps', 0)}x{w}")
        formatted[ex_name] = items
    return formatted


def run_plan(
    *,
    ref_date: dt.date,
    start_date: dt.date | None,
    configs: CoachConfigs,
    plan_path: Path,
    repo: CoachRepository,
    llm: LLMGateway,
    telegram: TelegramGateway | None,
    dry_run: bool = False,
    no_notify: bool = False,
) -> PlanRunResult:
    """Generuje 4-tygodniowy mezocykl, zapisuje baseline w PostgreSQL i plik plans/current_plan.yaml."""
    resolved_start = resolve_plan_start_date(ref_date, start_date)
    resolved_end = resolved_start + dt.timedelta(days=27)
    mesocycle_id = f"{resolved_start.isoformat()}_4w"

    weekly_rows = repo.get_weekly_history_summary(ref_date, weeks=6)
    history_6w = [
        WeeklyHistoryBlock(
            week_start=row["week_start"],
            run_km=float(row.get("run_km") or 0.0),
            run_sessions=int(row.get("run_sessions") or 0),
            strength_sessions=int(row.get("strength_sessions") or 0),
            swim_m=int(row.get("swim_m") or 0),
            avg_hrv_ms=float(row["avg_hrv_ms"]) if row.get("avg_hrv_ms") is not None else None,
            avg_rhr_bpm=float(row["avg_rhr_bpm"]) if row.get("avg_rhr_bpm") is not None else None,
        )
        for row in weekly_rows
    ]
    baselines = _format_strength_baselines(repo.get_latest_canonical_strength_sets())
    recent_notes = repo.get_recent_telegram_notes(ref_date, days=14)

    g1 = configs.athlete.primary_goal
    goal_str = f"{g1.target} ({g1.date.isoformat()})" if g1.date else g1.target
    g2 = configs.athlete.secondary_goal
    sec_str = (f"{g2.target} ({g2.date.isoformat()})" if g2.date else g2.target) if g2 else None

    plan_ctx = MesocyclePlanContext(
        start_date=resolved_start,
        end_date=resolved_end,
        athlete_goal=goal_str,
        secondary_goal=sec_str,
        lthr_bpm=configs.athlete.lthr_bpm,
        hr_zones=configs.athlete.hr_zones.as_dict(),
        pace_zones=configs.athlete.pace_zones.as_dict(),
        phase_sequence=configs.preferences.mesocycle_phases,
        weekday_preferences=configs.preferences.weekday_preferences,
        history_6w=history_6w,
        recent_strength_baselines=baselines,
        recent_notes=recent_notes,
    )
    prompt = render_plan_prompt(plan_ctx)
    llm_res = llm.generate_structured(prompt, MesocyclePlanOutput)
    plan_output = llm_res.data

    plan_yaml = render_plan_yaml(plan_output, mesocycle_id=mesocycle_id, goal=goal_str)
    html_report = render_mesocycle_plan_html(mesocycle_id, goal_str, plan_output)
    step_summary_md = render_plan_step_summary_md(mesocycle_id, plan_output)

    if not dry_run:
        baseline_days = []
        for d in plan_output.days:
            payload = {
                "type": d.type,
                "title": d.title,
                "target": d.target,
                "distance_km": round(d.distance_km, 2),
                "zone": d.zone,
                "notes": d.notes,
            }
            baseline_days.append(
                {
                    "workout_date": d.date,
                    "week_number": d.week,
                    "week_phase": d.phase,
                    "type": d.type,
                    "title": d.title,
                    "target": d.target,
                    "distance_km": round(d.distance_km, 2),
                    "zone": d.zone,
                    "payload": payload,
                    "effective_hash": snapshot_hash(payload),
                }
            )
        repo.save_mesocycle_baseline(
            mesocycle_id=mesocycle_id,
            start_date=plan_output.days[0].date,
            end_date=plan_output.days[-1].date,
            goal_summary=goal_str,
            phase_sequence=[w.phase for w in plan_output.weeks],
            model_name=llm_res.model,
            rationale=plan_output.rationale,
            days=baseline_days,
        )
        write_plan_file(plan_path, plan_yaml)
        logger.info("Zapisano baseline mezocyklu %s w PostgreSQL oraz %s.", mesocycle_id, plan_path)

    telegram_sent = False
    if telegram is not None and not dry_run and not no_notify:
        caption = format_plan_caption(mesocycle_id, plan_output)
        filename = f"Plan_4Tyg_{mesocycle_id}.html"
        telegram.send_html_document(html_report.encode("utf-8"), filename, caption)
        telegram_sent = True

    return PlanRunResult(
        mesocycle_id=mesocycle_id,
        plan_output=plan_output,
        plan_yaml=plan_yaml,
        html_report=html_report,
        step_summary_md=step_summary_md,
        prompt=prompt,
        plan_path=plan_path,
        telegram_sent=telegram_sent,
    )
