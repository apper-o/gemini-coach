"""Synchronizacja ręcznych edycji z plans/current_plan.yaml do PostgreSQL (`plan_revisions`)."""

from __future__ import annotations

import datetime as dt
import logging
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from coach.domain.contracts import PlannedDaySummary, PlanOverrideContext
from coach.domain.plan import MesocyclePlanFile, PlanDay, load_and_validate_plan
from coach.storage.plan_files import canonical_day_snapshot, compute_day_diff, snapshot_hash
from coach.storage.repositories import CoachRepository

logger = logging.getLogger(__name__)


@dataclass(slots=True)
class PlanSyncResult:
    mesocycle_id: str
    days_checked: int = 0
    new_revisions_recorded: int = 0
    modified_dates: list[dt.date] = field(default_factory=list)


def sync_plan_file_to_db(
    plan_path: Path,
    repo: CoachRepository,
) -> tuple[MesocyclePlanFile, PlanSyncResult]:
    """
    Waliduje plans/current_plan.yaml i wykrywa wszystkie modyfikacje (jawne `override:` oraz
    przypadkowe edycje pól bazowych) względem niezmiennego baseline'u w `planned_days`.
    """
    plan = load_and_validate_plan(plan_path)
    result = PlanSyncResult(mesocycle_id=plan.mesocycle_id, days_checked=len(plan.days))

    for day in plan.days:
        db_row = repo.get_planned_day(day.date)
        if db_row is None:
            continue

        baseline_snapshot: dict[str, Any] = dict(db_row["baseline_payload"])
        effective_snapshot = canonical_day_snapshot(day, apply_override=True)
        diff_summary = compute_day_diff(baseline_snapshot, effective_snapshot)

        if diff_summary is None:
            continue

        reason = day.override.reason if day.override is not None else None
        source = "yaml_override" if day.override is not None else "yaml_direct_edit"
        content_hash = snapshot_hash(effective_snapshot, reason=reason)

        result.modified_dates.append(day.date)
        inserted = repo.record_plan_revision(
            planned_day_id=int(db_row["id"]),
            workout_date=day.date,
            source=source,
            original_snapshot=baseline_snapshot,
            modified_snapshot=effective_snapshot,
            diff_summary=diff_summary,
            reason=reason,
            content_hash=content_hash,
        )
        if inserted:
            result.new_revisions_recorded += 1
            logger.info(
                "Zarejestrowano nową rewizję planu dla %s (%s): %s",
                day.date.isoformat(),
                source,
                diff_summary,
            )

    return plan, result


def _day_summary_from_snapshot(day: PlanDay, snap: dict[str, Any]) -> PlannedDaySummary:
    return PlannedDaySummary(
        workout_date=day.date,
        week_number=day.week,
        week_phase=day.phase,
        workout_type=snap["type"],
        title=str(snap["title"]),
        target=str(snap["target"]),
        distance_km=round(float(snap.get("distance_km") or 0.0), 2),
        intensity_zone=snap.get("zone"),
    )


def build_plan_context_for_date(
    plan: MesocyclePlanFile,
    target_date: dt.date,
    repo: CoachRepository | None = None,
) -> tuple[PlanOverrideContext | None, PlannedDaySummary | None, str | None]:
    """
    Zwraca (plan_today, plan_tomorrow, plan_day_after_type) dla zadanej daty ISO.
    Oryginał brany jest z niezmiennego baseline'u w PostgreSQL (gdy istnieje) lub z pól bazowych YAML.
    """
    by_date = {d.date: d for d in plan.days}
    today_day = by_date.get(target_date)
    tomorrow_day = by_date.get(target_date + dt.timedelta(days=1))
    day_after = by_date.get(target_date + dt.timedelta(days=2))

    plan_today: PlanOverrideContext | None = None
    if today_day is not None:
        db_row = repo.get_planned_day(target_date) if repo is not None else None
        original_snap = (
            dict(db_row["baseline_payload"])
            if db_row is not None and isinstance(db_row.get("baseline_payload"), dict)
            else canonical_day_snapshot(today_day, apply_override=False)
        )
        effective_snap = canonical_day_snapshot(today_day, apply_override=True)
        diff_summary = compute_day_diff(original_snap, effective_snap)
        reason = today_day.override.reason if today_day.override is not None else None
        if reason is None and db_row is not None:
            reason = db_row.get("latest_reason")

        plan_today = PlanOverrideContext(
            was_modified=diff_summary is not None,
            original=_day_summary_from_snapshot(today_day, original_snap),
            effective=_day_summary_from_snapshot(today_day, effective_snap),
            diff_summary=diff_summary,
            user_reason=reason,
        )

    plan_tomorrow: PlannedDaySummary | None = None
    if tomorrow_day is not None:
        eff_tomorrow = canonical_day_snapshot(tomorrow_day, apply_override=True)
        plan_tomorrow = _day_summary_from_snapshot(tomorrow_day, eff_tomorrow)

    day_after_type: str | None = None
    if day_after is not None:
        eff_after = canonical_day_snapshot(day_after, apply_override=True)
        day_after_type = f"{eff_after['type']}: {eff_after['title']}"

    return plan_today, plan_tomorrow, day_after_type
