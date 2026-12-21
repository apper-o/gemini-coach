"""Orkiestracja trybu `daily`: walidacja planu, ingestia, Context Engineering, Gemini, Telegram."""

from __future__ import annotations

import datetime as dt
import logging
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from coach.clients.protocols import GarminDayBundle, GarminGateway, LLMGateway, TelegramGateway
from coach.config import DAYS_PL, CoachConfigs
from coach.domain.analytics import (
    build_recovery_context,
    build_rolling_load_context,
    summarize_activity,
)
from coach.domain.compliance import compute_input_fingerprint, evaluate_compliance
from coach.domain.contracts import (
    DailyAuditContext,
    DailyAuditOutput,
    ExecutedActivitySummary,
)
from coach.domain.plan import MesocyclePlanFile, load_and_validate_plan
from coach.exceptions import PlanValidationError
from coach.prompts.renderer import render_daily_prompt
from coach.rendering.html_renderer import render_daily_report_html, render_daily_step_summary_md
from coach.rendering.telegram_formatter import (
    format_daily_caption,
    format_plan_validation_alert,
)
from coach.services.ingestion import ingest_garmin_days, ingest_telegram_updates
from coach.services.plan_sync import build_plan_context_for_date, sync_plan_file_to_db
from coach.storage.repositories import CoachRepository

logger = logging.getLogger(__name__)


@dataclass(slots=True)
class DailyRunResult:
    audit_date: dt.date
    skipped_unchanged: bool
    audit: DailyAuditOutput
    html_report: str
    step_summary_md: str
    prompt: str
    telegram_sent: bool
    input_fingerprint: str


def _format_strength_summary_from_db(
    repo: CoachRepository,
    today_sessions: list[dict[str, Any]],
) -> str | None:
    if not today_sessions:
        return None
    parts: list[str] = []
    for session in today_sessions:
        sets = repo.get_strength_sets_for_session(int(session["id"]))
        by_ex: dict[str, list[str]] = {}
        for s in sets:
            ex = str(s["exercise_name"])
            if s.get("duration_sec"):
                spec = f"{s['duration_sec']}s"
            else:
                w = "mc" if s.get("is_bodyweight") and not s.get("weight_kg") else f"{s.get('weight_kg', 0):.1f}kg"
                spec = f"{s.get('reps', 0)}x{w}"
            by_ex.setdefault(ex, []).append(spec)
        ex_list = "; ".join(f"{ex}: {', '.join(vals)}" for ex, vals in by_ex.items())
        routine = str(session.get("routine_key", "strength")).upper()
        tonnage = float(session.get("total_tonnage_kg") or 0.0)
        parts.append(f"{routine} ({session.get('total_sets', 0)} serii, tonaż {tonnage:.0f} kg): {ex_list}")
    return " | ".join(parts)


def _format_athlete_goal(configs: CoachConfigs, ref_date: dt.date) -> str:
    g = configs.athlete.primary_goal
    if g.date:
        delta = (g.date - ref_date).days
        return f"{g.target} (za {delta} dni, {g.date.isoformat()})"
    return g.target


def _load_or_sync_plan(
    plan_path: Path,
    repo: CoachRepository,
    telegram: TelegramGateway | None,
    *,
    dry_run: bool,
    no_notify: bool,
) -> MesocyclePlanFile | None:
    if not plan_path.exists():
        logger.warning("Brak pliku planu %s — audyt zostanie wykonany bez planu.", plan_path)
        return None
    try:
        if dry_run:
            return load_and_validate_plan(plan_path)
        plan, _ = sync_plan_file_to_db(plan_path, repo)
        return plan
    except PlanValidationError as exc:
        logger.error("Błąd walidacji pliku planu %s: %s", plan_path, exc)
        if telegram is not None and not no_notify and not dry_run:
            try:
                telegram.send_alert(format_plan_validation_alert(plan_path, exc))
            except Exception as alert_exc:
                logger.warning("Nie udało się wysłać alertu błędu planu na Telegram: %s", alert_exc)
        raise


def run_daily(
    *,
    audit_date: dt.date,
    configs: CoachConfigs,
    plan_path: Path,
    repo: CoachRepository,
    garmin: GarminGateway,
    llm: LLMGateway,
    telegram: TelegramGateway | None,
    tz: ZoneInfo,
    dry_run: bool = False,
    no_notify: bool = False,
    force: bool = False,
) -> DailyRunResult:
    """Wykonuje kompletny, idempotentny cykl wieczornego audytu `daily`."""
    # 1. Walidacja i synchronizacja planu (z alertem na Telegram przy błędzie z telefonu)
    plan = _load_or_sync_plan(
        plan_path, repo, telegram, dry_run=dry_run, no_notify=no_notify
    )

    # 2. Atomowy odbiór Telegrama (Hevy + NOTE) przed Garmin/Gemini -> brak utraty wiadomości
    if telegram is not None and not dry_run:
        ingest_telegram_updates(telegram, repo, tz, configs.strength_routines)

    # 3. Przyrostowa ingestia danych z Garmin Connect (wczoraj + dziś)
    today_bundle: GarminDayBundle = ingest_garmin_days(
        garmin, repo, audit_date, include_yesterday=True, dry_run=dry_run
    )

    # 4. Deterministyczny preprocessing (Context Engineering)
    metrics_7d = repo.get_metrics_window(audit_date, days=7)
    activities_28d = repo.get_activities_window(audit_date, days=28)
    strength_7d = repo.get_strength_sessions_window(audit_date, days=7)
    today_strength_rows = [s for s in strength_7d if s.get("session_date") == audit_date]
    today_notes = repo.get_telegram_notes_for_date(audit_date)

    executed: list[ExecutedActivitySummary] = [
        summarize_activity(act, lthr_bpm=configs.athlete.lthr_bpm)
        for act in today_bundle.activities
    ]
    had_strength = len(today_strength_rows) > 0
    is_rest_day = len(executed) == 0 and not had_strength

    plan_today, plan_tomorrow, day_after_type = (
        build_plan_context_for_date(plan, audit_date, repo=repo)
        if plan is not None
        else (None, None, None)
    )

    recovery = build_recovery_context(
        today_bundle.metrics,
        metrics_7d,
        preferences=configs.preferences,
        is_rest_day=is_rest_day,
    )
    rolling_load = build_rolling_load_context(
        audit_date,
        activities_28d,
        strength_7d,
        athlete=configs.athlete,
    )
    compliance = evaluate_compliance(
        plan_today,
        executed,
        had_strength=had_strength,
        hr_zones=configs.athlete.hr_zones,
    )
    user_note = "\n".join(today_notes).strip() or None
    strength_summary = _format_strength_summary_from_db(repo, today_strength_rows)

    context = DailyAuditContext(
        audit_date=audit_date,
        day_of_week=DAYS_PL[audit_date.weekday()],
        is_week_end=audit_date.weekday() == 6,
        athlete_goal=_format_athlete_goal(configs, audit_date),
        lthr_bpm=configs.athlete.lthr_bpm,
        hr_zones=configs.athlete.hr_zones.as_dict(),
        pace_zones=configs.athlete.pace_zones.as_dict(),
        plan_today=plan_today,
        plan_tomorrow=plan_tomorrow,
        plan_day_after_type=day_after_type,
        recovery=recovery,
        executed_activities=executed,
        strength_summary=strength_summary,
        compliance=compliance,
        rolling_load=rolling_load,
        user_note=user_note,
        evening_routine_options=configs.evening_routine.option_names(),
    )
    fingerprint = compute_input_fingerprint(context)
    prompt = render_daily_prompt(context)

    # 5. Bramka idempotentności: brak ponownego wywołania Gemini i brak duplikatu Telegrama
    existing = repo.get_daily_audit(audit_date) if not dry_run else None
    if (
        existing is not None
        and not force
        and existing["input_fingerprint"] == fingerprint
        and (existing.get("telegram_sent_at") is not None or no_notify)
    ):
        logger.info(
            "Audyt dla %s jest już aktualny (ten sam input_fingerprint) — pomijam Gemini i Telegram.",
            audit_date.isoformat(),
        )
        cached_audit = DailyAuditOutput.model_validate(existing["audit_payload"])
        return DailyRunResult(
            audit_date=audit_date,
            skipped_unchanged=True,
            audit=cached_audit,
            html_report=render_daily_report_html(context, cached_audit),
            step_summary_md=render_daily_step_summary_md(context, cached_audit),
            prompt=prompt,
            telegram_sent=False,
            input_fingerprint=fingerprint,
        )

    # 6. Wywołanie Gemini Structured Output
    llm_res = llm.generate_structured(prompt, DailyAuditOutput)
    audit = llm_res.data
    html_report = render_daily_report_html(context, audit)
    step_summary_md = render_daily_step_summary_md(context, audit)

    override_justified = (
        audit.override_evaluation.is_justified
        if audit.override_evaluation is not None
        else None
    )
    mesocycle_id = plan.mesocycle_id if plan is not None else None

    # 7. Zapis audytu do PostgreSQL przed wysyłką na Telegram (aby nie stracić wyniku LLM)
    if not dry_run:
        repo.upsert_daily_audit(
            audit_date=audit_date,
            mesocycle_id=mesocycle_id,
            input_fingerprint=fingerprint,
            model_name=llm_res.model,
            prompt_tokens=llm_res.prompt_tokens,
            output_tokens=llm_res.output_tokens,
            adherence_status=audit.adherence_status,
            override_justified=override_justified,
            readiness_decision=audit.next_day_decision.decision,
            tomorrow_directive=audit.next_day_decision.directive,
            user_note=user_note,
            audit_payload=audit.model_dump(mode="json"),
            mark_telegram_sent=False,
        )

    telegram_sent = False
    if telegram is not None and not dry_run and not no_notify:
        caption = format_daily_caption(context, audit)
        filename = f"Raport_Coach_{audit_date.isoformat()}.html"
        telegram.send_html_document(html_report.encode("utf-8"), filename, caption)
        telegram_sent = True
        repo.upsert_daily_audit(
            audit_date=audit_date,
            mesocycle_id=mesocycle_id,
            input_fingerprint=fingerprint,
            model_name=llm_res.model,
            prompt_tokens=llm_res.prompt_tokens,
            output_tokens=llm_res.output_tokens,
            adherence_status=audit.adherence_status,
            override_justified=override_justified,
            readiness_decision=audit.next_day_decision.decision,
            tomorrow_directive=audit.next_day_decision.directive,
            user_note=user_note,
            audit_payload=audit.model_dump(mode="json"),
            mark_telegram_sent=True,
        )

    return DailyRunResult(
        audit_date=audit_date,
        skipped_unchanged=False,
        audit=audit,
        html_report=html_report,
        step_summary_md=step_summary_md,
        prompt=prompt,
        telegram_sent=telegram_sent,
        input_fingerprint=fingerprint,
    )
