"""Formatowanie podpisów HTML (caption) i alertów Telegrama wprost z modeli Pydantic (0 regexów)."""

from __future__ import annotations

import html
from pathlib import Path

from coach.domain.contracts import (
    DailyAuditContext,
    DailyAuditOutput,
    MesocyclePlanOutput,
)
from coach.exceptions import PlanValidationError

TELEGRAM_CAPTION_LIMIT = 1000

_DECISION_LABELS: dict[str, str] = {
    "execute_plan": "✅ REALIZACJA PLANU",
    "tactical_adjust": "⚠️ KOREKTA TAKTYCZNA",
    "emergency_reduce": "🛑 REDUKCJA AWARYJNA",
}


def _truncate_html_caption(caption: str, max_length: int = TELEGRAM_CAPTION_LIMIT) -> str:
    if len(caption) <= max_length:
        return caption
    suffix = "...\n\n📎 <i>Pełny raport w załączniku HTML.</i>"
    cut = caption[: max_length - len(suffix)]
    if "<" in cut and cut.rfind("<") > cut.rfind(">"):
        cut = cut[: cut.rfind("<")]
    return cut + suffix


def format_daily_caption(context: DailyAuditContext, audit: DailyAuditOutput) -> str:
    """Buduje zwięzły podpis wiadomości Telegram dla raportu dziennego."""
    esc = html.escape
    lines = [
        f"📅 <b>AUDYT: {esc(context.day_of_week)}, {context.audit_date.isoformat()}</b>",
        "",
        f"🏃 <b>Jednostka:</b> {esc(audit.workout_classification)}",
    ]

    if context.plan_today and context.plan_today.was_modified and audit.override_evaluation:
        tag = "zasadna" if audit.override_evaluation.is_justified else "niezasadna"
        lines.append(
            f"✏️ <b>Zmiana planu ({tag}):</b> {esc(audit.override_evaluation.verdict[:160])}"
        )

    rec = context.recovery
    bio_parts = []
    if rec.hrv_ms is not None:
        bio_parts.append(f"HRV {rec.hrv_ms:.0f} ms")
    if rec.rhr_bpm is not None:
        bio_parts.append(f"RHR {rec.rhr_bpm} bpm")
    if rec.bb_morning is not None and rec.bb_evening is not None:
        bio_parts.append(f"BB {rec.bb_morning}→{rec.bb_evening}")
    if bio_parts:
        lines.append(f"🔋 <b>ANS:</b> {esc(' | '.join(bio_parts))}")

    dec_label = _DECISION_LABELS.get(audit.next_day_decision.decision, audit.next_day_decision.decision)
    lines.append(f"🧠 <b>Jutro ({dec_label}):</b> {esc(audit.next_day_decision.directive[:220])}")
    lines.append("")
    lines.append("📎 <i>Pełny raport w załączniku HTML.</i>")

    return _truncate_html_caption("\n".join(lines))


def format_plan_caption(mesocycle_id: str, plan: MesocyclePlanOutput) -> str:
    """Buduje podpis wiadomości Telegram dla nowego 4-tygodniowego planu."""
    esc = html.escape
    lines = [
        f"🗓️ <b>NOWY PLAN 4-TYGODNIOWY ({esc(mesocycle_id)})</b>",
        f"📆 {plan.days[0].date.isoformat()} - {plan.days[-1].date.isoformat()}",
        "",
    ]
    for w in plan.weeks:
        lines.append(
            f"▪️ <b>T{w.week} ({esc(w.phase.upper())}):</b> ~{w.target_run_km:.1f} km — {esc(w.focus[:70])}"
        )
    lines.extend(["", "📎 <i>Pełny 28-dniowy plan w załączniku HTML + otwarty PR na GitHubie.</i>"])
    return _truncate_html_caption("\n".join(lines))


def format_plan_validation_alert(plan_path: Path, exc: PlanValidationError) -> str:
    """Czytelny alert na Telegram wysyłany, gdy edycja YAML z telefonu zawiera błąd."""
    return (
        f"🚨 BŁĄD WALIDACJI PLANU ({plan_path.as_posix()})\n\n"
        f"Wieczorny audyt Coach Gemini został zatrzymany z powodu błędu w pliku planu:\n\n"
        f"{exc}\n\n"
        "Popraw plik w GitHub Mobile i uruchom ponownie workflow `daily`."
    )
