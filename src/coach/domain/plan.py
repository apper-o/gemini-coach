"""Schemat i walidacja 4-tygodniowego planu treningowego (plans/current_plan.yaml)."""

from __future__ import annotations

import datetime as dt
from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, Field, ValidationError, model_validator

from coach.config import DAYS_PL, PhaseName
from coach.exceptions import PlanValidationError

WorkoutType = Literal["run", "strength", "swim", "cross", "rest", "double"]


class DayOverride(BaseModel):
    """Ręczna modyfikacja dnia dopisana przez użytkownika z telefonu (zachowuje oryginał obok)."""

    type: WorkoutType | None = None
    title: str | None = Field(default=None, min_length=1)
    target: str | None = Field(default=None, min_length=1)
    distance_km: float | None = Field(default=None, ge=0.0, le=100.0)
    zone: str | None = None
    notes: str | None = None
    reason: str | None = Field(default=None, min_length=1)

    @model_validator(mode="after")
    def require_any_change(self) -> DayOverride:
        changed = any(
            getattr(self, field) is not None
            for field in ("type", "title", "target", "distance_km", "zone", "notes")
        )
        if not changed:
            raise ValueError(
                "Blok `override` musi zmieniać co najmniej jedno pole treningu (np. type, title, target)."
            )
        return self


class PlanWeek(BaseModel):
    week: int = Field(..., ge=1, le=4)
    phase: PhaseName
    target_run_km: float = Field(..., ge=0.0, le=300.0)
    focus: str = Field(..., min_length=1)


class PlanDay(BaseModel):
    date: dt.date
    day: str
    week: int = Field(..., ge=1, le=4)
    phase: PhaseName
    type: WorkoutType
    title: str = Field(..., min_length=1)
    target: str = Field(..., min_length=1)
    distance_km: float = Field(default=0.0, ge=0.0, le=100.0)
    zone: str | None = None
    notes: str | None = None
    override: DayOverride | None = None

    @model_validator(mode="after")
    def validate_weekday_matches_date(self) -> PlanDay:
        expected = DAYS_PL[self.date.weekday()]
        if self.day.strip().capitalize() != expected:
            raise ValueError(
                f"Dla daty {self.date.isoformat()} oczekiwany dzień to '{expected}', otrzymano '{self.day}'."
            )
        return self


class MesocyclePlanFile(BaseModel):
    """Kontrakt pliku plans/current_plan.yaml (dokładnie 4 tygodnie / 28 ciągłych dni)."""

    schema_version: Literal[1] = 1
    mesocycle_id: str = Field(..., min_length=1)
    start_date: dt.date
    end_date: dt.date
    goal: str = Field(..., min_length=1)
    weeks: list[PlanWeek] = Field(..., min_length=4, max_length=4)
    days: list[PlanDay] = Field(..., min_length=28, max_length=28)

    @model_validator(mode="after")
    def validate_schedule_continuity(self) -> MesocyclePlanFile:
        week_numbers = [w.week for w in self.weeks]
        if week_numbers != [1, 2, 3, 4]:
            raise ValueError("Pole `weeks` musi zawierać kolejno tygodnie 1, 2, 3, 4.")

        dates = [d.date for d in self.days]
        if len(set(dates)) != 28:
            raise ValueError("Plan musi zawierać 28 unikalnych dat.")
        for idx in range(1, len(dates)):
            if (dates[idx] - dates[idx - 1]).days != 1:
                raise ValueError(
                    f"Luka lub zła kolejność dat między {dates[idx - 1]} a {dates[idx]}."
                )
        if dates[0] != self.start_date or dates[-1] != self.end_date:
            raise ValueError(
                f"Zakres dat w `days` ({dates[0]}..{dates[-1]}) nie zgadza się z "
                f"start_date/end_date ({self.start_date}..{self.end_date})."
            )
        return self


def load_and_validate_plan(path: Path) -> MesocyclePlanFile:
    """Wczytuje i waliduje plans/current_plan.yaml, zwracając czytelny błąd z numerem linii."""
    if not path.exists():
        raise PlanValidationError(f"Nie znaleziono pliku planu: {path}")

    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    except yaml.YAMLError as exc:
        mark = getattr(exc, "problem_mark", None)
        location = f" (linia {mark.line + 1}, kolumna {mark.column + 1})" if mark else ""
        problem = getattr(exc, "problem", str(exc))
        raise PlanValidationError(f"Błąd składni YAML w {path}{location}: {problem}") from exc

    if not isinstance(raw, dict):
        raise PlanValidationError(f"Plik {path} musi zawierać mapowanie YAML (słownik).")

    try:
        return MesocyclePlanFile.model_validate(raw)
    except ValidationError as exc:
        formatted = "\n".join(
            f"- {'.'.join(str(p) for p in err['loc']) or 'root'}: {err['msg']}"
            for err in exc.errors()
        )
        raise PlanValidationError(f"Błąd walidacji schematu w {path}:\n{formatted}") from exc
