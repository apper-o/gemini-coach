"""Deterministyczne renderowanie raportów HTML (Dark Mode) i GitHub Step Summary (Markdown)."""

from __future__ import annotations

from pathlib import Path

from jinja2 import Environment, FileSystemLoader, StrictUndefined

from coach.config import DAYS_PL
from coach.domain.contracts import (
    DailyAuditContext,
    DailyAuditOutput,
    MesocyclePlanOutput,
)

_TEMPLATES_DIR = Path(__file__).parent / "templates"
_ENV = Environment(
    loader=FileSystemLoader(str(_TEMPLATES_DIR)),
    undefined=StrictUndefined,
    autoescape=True,
    trim_blocks=True,
    lstrip_blocks=True,
)


def render_daily_report_html(context: DailyAuditContext, audit: DailyAuditOutput) -> str:
    template = _ENV.get_template("daily_report.html.j2")
    return template.render(ctx=context, audit=audit)


def render_mesocycle_plan_html(
    mesocycle_id: str, goal: str, plan: MesocyclePlanOutput
) -> str:
    template = _ENV.get_template("mesocycle_plan.html.j2")
    return template.render(mesocycle_id=mesocycle_id, goal=goal, plan=plan, days_pl=DAYS_PL)


def render_daily_step_summary_md(context: DailyAuditContext, audit: DailyAuditOutput) -> str:
    """Zwięzłe podsumowanie Markdown dla $GITHUB_STEP_SUMMARY (bez zapisu plików do Gita)."""
    lines = [
        f"## Audyt Dzienny: {context.day_of_week}, {context.audit_date.isoformat()}",
        f"- **Klasyfikacja:** {audit.workout_classification} (`{audit.adherence_status}`)",
        f"- **Biometria:** HRV `{context.recovery.hrv_ms or '-'} ms` | RHR `{context.recovery.rhr_bpm or '-'} bpm` | "
        f"Sen `{context.recovery.sleep_score or '-'}/100` | BB `{context.recovery.bb_morning or '-'} -> {context.recovery.bb_evening or '-'}`",
    ]
    if context.plan_today and context.plan_today.was_modified and audit.override_evaluation:
        verdict_tag = "ZASADNA" if audit.override_evaluation.is_justified else "NIEZASADNA"
        lines.append(
            f"- **Korekta planu ({verdict_tag}):** {audit.override_evaluation.verdict}"
        )
    lines.extend(
        [
            f"- **Podsumowanie:** {audit.summary_and_adaptation}",
            f"- **Decyzja na jutro (`{audit.next_day_decision.decision}`):** {audit.next_day_decision.directive}",
        ]
    )
    return "\n".join(lines) + "\n"


def render_plan_step_summary_md(mesocycle_id: str, plan: MesocyclePlanOutput) -> str:
    lines = [
        f"## Nowy Plan 4-tygodniowy: `{mesocycle_id}`",
        f"Zakres: **{plan.days[0].date.isoformat()}** - **{plan.days[-1].date.isoformat()}**",
        "",
        plan.rationale,
        "",
        "| Tydzień | Faza | Kilometraż | % Z1/Z2 | Priorytet |",
        "| :--- | :--- | :---: | :---: | :--- |",
    ]
    for w in plan.weeks:
        lines.append(f"| T{w.week} | `{w.phase}` | {w.target_run_km:.1f} km | {w.easy_pct}% | {w.focus} |")
    return "\n".join(lines) + "\n"
