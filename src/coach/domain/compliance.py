"""Deterministyczna weryfikacja Plan vs. Wykonanie oraz fingerprinting dla idempotentności."""

from __future__ import annotations

import hashlib
import json
import re

from coach.config import ZonesConfig
from coach.domain.contracts import (
    ComplianceSummary,
    DailyAuditContext,
    ExecutedActivitySummary,
    PlanOverrideContext,
)


def _parse_zone_upper_bound(zone_str: str) -> int | None:
    nums = [int(n) for n in re.findall(r"\d+", zone_str)]
    return max(nums) if nums else None


def evaluate_compliance(
    plan_today: PlanOverrideContext | None,
    executed: list[ExecutedActivitySummary],
    *,
    had_strength: bool,
    hr_zones: ZonesConfig,
) -> ComplianceSummary:
    """Porównuje efektywny plan dnia z faktycznie zrealizowanymi aktywnościami."""
    if plan_today is None:
        return ComplianceSummary(workout_type_matched=True)

    eff = plan_today.effective
    actual_sports = {a.sport_type for a in executed}
    if had_strength:
        actual_sports.add("strength")

    if eff.workout_type == "rest":
        type_matched = len(actual_sports) == 0
    elif eff.workout_type == "double":
        type_matched = len(actual_sports) >= 2
    else:
        type_matched = eff.workout_type in actual_sports

    total_run_km = round(sum(a.distance_km for a in executed if a.sport_type == "run"), 2)
    dist_delta: float | None = None
    dist_pct: float | None = None
    if eff.distance_km > 0:
        dist_delta = round(total_run_km - eff.distance_km, 2)
        dist_pct = round((total_run_km / eff.distance_km) * 100.0, 1)

    mismatch: str | None = None
    if not type_matched:
        executed_label = "+".join(sorted(actual_sports)) if actual_sports else "rest"
        mismatch = f"Zaplanowano '{eff.workout_type}', wykonano '{executed_label}'"
    elif eff.workout_type == "run" and eff.intensity_zone:
        zone_upper = eff.intensity_zone.upper()
        run_hrs = [a.avg_hr for a in executed if a.sport_type == "run" and a.avg_hr is not None]
        if run_hrs:
            max_avg_hr = max(run_hrs)
            z2_cap = _parse_zone_upper_bound(hr_zones.z2)
            z1_cap = _parse_zone_upper_bound(hr_zones.z1)
            if zone_upper == "Z1" and z1_cap and max_avg_hr > z1_cap + 3:
                mismatch = f"Zbyt wysokie tętno na Z1 (śr. {max_avg_hr} bpm > sufit {z1_cap} bpm)"
            elif zone_upper in ("Z2", "Z1/Z2") and z2_cap and max_avg_hr > z2_cap + 3:
                mismatch = f"Wyjście poza Z2 (śr. {max_avg_hr} bpm > sufit {z2_cap} bpm)"

    return ComplianceSummary(
        distance_delta_km=dist_delta,
        distance_compliance_pct=dist_pct,
        intensity_mismatch=mismatch,
        workout_type_matched=type_matched,
    )


def compute_input_fingerprint(context: DailyAuditContext) -> str:
    """Stabilny SHA-256 kanonicznego kontekstu wejściowego (gwarancja idempotentności `daily`)."""
    canonical = json.dumps(
        context.model_dump(mode="json"),
        sort_keys=True,
        ensure_ascii=False,
        separators=(",", ":"),
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()
