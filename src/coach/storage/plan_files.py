"""Serializacja, hashowanie i deterministyczny diff dla plans/current_plan.yaml."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

import yaml

from coach.config import DAYS_PL
from coach.domain.contracts import MesocyclePlanOutput
from coach.domain.plan import PlanDay, load_and_validate_plan

PLAN_YAML_HEADER = """# ==============================================================================
# AKTYWNY PLAN 4-TYGODNIOWY (EDYCJA W GITHUB MOBILE)
# Aby zmodyfikować trening w wybranym dniu, NIE usuwaj pól bazowych.
# Dopisz pod dniem blok `override:` (wystarczą zmienione pola + `reason`):
#
#   override:
#     type: rest          # run | strength | swim | cross | rest | double
#     title: "Nowy tytuł jednostki"
#     target: "Nowe założenie"
#     distance_km: 0.0
#     zone: Z1
#     reason: "Krótkie uzasadnienie zmiany dla trenera AI"
# ==============================================================================
"""

_TRACKED_FIELDS: tuple[str, ...] = ("type", "title", "target", "distance_km", "zone", "notes")


def canonical_day_snapshot(day: PlanDay, *, apply_override: bool) -> dict[str, Any]:
    """Zwraca znormalizowany słownik pól treningowych dnia (bazowych lub po zastosowaniu override)."""
    base: dict[str, Any] = {
        "type": day.type,
        "title": day.title,
        "target": day.target,
        "distance_km": round(float(day.distance_km), 2),
        "zone": day.zone,
        "notes": day.notes,
    }
    if apply_override and day.override is not None:
        for field in _TRACKED_FIELDS:
            val = getattr(day.override, field)
            if val is not None:
                base[field] = round(float(val), 2) if field == "distance_km" else val
    return base


def snapshot_hash(snapshot: dict[str, Any], *, reason: str | None = None) -> str:
    """Deterministyczny hash SHA-256 stanu dnia + uzasadnienia (idempotentność rewizji)."""
    payload = {"snapshot": snapshot, "reason": (reason or "").strip() or None}
    raw = json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def compute_day_diff(original: dict[str, Any], modified: dict[str, Any]) -> str | None:
    """Zwraca czytelny opis różnic między oryginalnym planem a wersją zmodyfikowaną (lub None)."""
    diffs: list[str] = []
    for field in _TRACKED_FIELDS:
        old_val = original.get(field)
        new_val = modified.get(field)
        if field == "distance_km":
            old_val = round(float(old_val or 0.0), 2)
            new_val = round(float(new_val or 0.0), 2)
        if old_val != new_val:
            diffs.append(f"{field}: {old_val!r} -> {new_val!r}")
    return "; ".join(diffs) if diffs else None


def render_plan_yaml(
    plan_output: MesocyclePlanOutput,
    *,
    mesocycle_id: str,
    goal: str,
) -> str:
    """Renderuje wygenerowany przez Gemini 4-tygodniowy plan do płaskiego, czytelnego YAML."""
    payload: dict[str, Any] = {
        "schema_version": 1,
        "mesocycle_id": mesocycle_id,
        "start_date": plan_output.days[0].date.isoformat(),
        "end_date": plan_output.days[-1].date.isoformat(),
        "goal": goal,
        "weeks": [
            {
                "week": w.week,
                "phase": w.phase,
                "target_run_km": round(w.target_run_km, 1),
                "focus": w.focus,
            }
            for w in plan_output.weeks
        ],
        "days": [
            {
                "date": d.date.isoformat(),
                "day": DAYS_PL[d.date.weekday()],
                "week": d.week,
                "phase": d.phase,
                "type": d.type,
                "title": d.title,
                "target": d.target,
                "distance_km": round(d.distance_km, 2),
                **({"zone": d.zone} if d.zone else {}),
                **({"notes": d.notes} if d.notes else {}),
            }
            for d in plan_output.days
        ],
    }
    body = yaml.safe_dump(
        payload,
        sort_keys=False,
        allow_unicode=True,
        width=110,
    )
    return f"{PLAN_YAML_HEADER}\n{body}"


def write_plan_file(path: Path, yaml_text: str) -> None:
    """Zapisuje plans/current_plan.yaml i natychmiast weryfikuje go przez parser Pydantic."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(yaml_text, encoding="utf-8")
    load_and_validate_plan(path)
