"""Modele treningu siłowego i czysty parser eksportów z aplikacji Hevy (bez I/O)."""

from __future__ import annotations

import datetime as dt
import re

from pydantic import BaseModel, Field

from coach.config import StrengthRoutinesConfig

DEFAULT_ROUTINE_MUSCLES: dict[str, str] = {
    "fbw_a": "GÓRA + DÓŁ",
    "fbw_b": "GÓRA + DÓŁ",
    "fbw": "GÓRA + DÓŁ",
    "upper": "GÓRA",
    "push": "GÓRA",
    "pull": "GÓRA",
    "lower": "DÓŁ",
    "legs": "DÓŁ",
    "core": "CORE / STABILIZACJA",
}

_RE_DATE_LINE = re.compile(
    r"(?:Monday|Tuesday|Wednesday|Thursday|Friday|Saturday|Sunday|"
    r"Poniedziałek|Wtorek|Środa|Czwartek|Piątek|Sobota|Niedziela|"
    r"\b(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)\b|"
    r"\d{4}-\d{2}-\d{2}|at\s+\d{1,2}:\d{2})",
    re.IGNORECASE,
)
_RE_SET_DURATION = re.compile(
    r"^[*-]?\s*Set\s+(\d+):\s*(?:([0-9.,]+)\s*kg\s*[-\u2013]\s*)?(\d+)\s*s\b",
    re.IGNORECASE,
)
_RE_SET_BODYWEIGHT = re.compile(
    r"^[*-]?\s*Set\s+(\d+):\s*(?:(\d+)\s*reps\b|(?:mc|bodyweight)\s*x\s*(\d+))",
    re.IGNORECASE,
)
_RE_SET_PLUS_WEIGHT = re.compile(
    r"^[*-]?\s*Set\s+(\d+):\s*\+([0-9.,]+)\s*(?:kg)?\s*x\s*(\d+)",
    re.IGNORECASE,
)
_RE_SET_WEIGHT = re.compile(
    r"^[*-]?\s*Set\s+(\d+):\s*([0-9.,]+)\s*(?:kg(?:/[a-ząćęłńóśźż]+)?)?\s*x\s*(\d+)",
    re.IGNORECASE,
)
_RE_PARENS = re.compile(r"\s*\([^)]*\)")


class StrengthSetRecord(BaseModel):
    exercise_name: str
    canonical_name: str | None = None
    set_number: int = Field(..., ge=1)
    weight_kg: float | None = None
    is_bodyweight: bool = False
    reps: int | None = None
    duration_sec: int | None = None


class StrengthSessionRecord(BaseModel):
    session_date: dt.date
    routine_key: str
    muscle_groups: str
    source: str = "telegram_hevy"
    source_message_id: int = 0
    total_tonnage_kg: float = 0.0
    total_sets: int = 0
    raw_text: str | None = None
    sets: list[StrengthSetRecord] = Field(default_factory=list)


def detect_routine_key(
    first_line: str, routines_cfg: StrengthRoutinesConfig | None = None
) -> str | None:
    """Rozpoznaje klucz rutyny siłowej (np. `fbw_a`, `fbw_b`) na podstawie pierwszej linii tekstu."""
    clean = first_line.strip(":.,!- #*[]()\"'").lower()
    if not clean:
        return None

    known: dict[str, str] = {k: k for k in DEFAULT_ROUTINE_MUSCLES}
    for k in list(known):
        known[k.replace("_", " ")] = k

    if routines_cfg is not None:
        for key, routine in routines_cfg.routines.items():
            k_low = key.strip().lower()
            n_low = routine.name.strip().lower()
            known[k_low] = key
            known[k_low.replace("_", " ")] = key
            known[n_low] = key
            known[n_low.replace(" ", "_")] = key

    normalized = clean.replace(" ", "_")
    if clean in known:
        return known[clean]
    if normalized in known:
        return known[normalized]
    first_word = clean.split()[0]
    return known.get(first_word)


def _match_canonical_exercise(
    ex_name: str, canonical_names: list[str]
) -> str | None:
    """Dopasowuje nazwę z eksportu Hevy do kanonicznej listy z config/strength_routines.yaml."""
    norm = ex_name.strip().lower()
    stripped = _RE_PARENS.sub("", norm).strip()
    for canon in canonical_names:
        if canon == ex_name or canon.strip().lower() == norm:
            return canon
    if stripped:
        for canon in canonical_names:
            if _RE_PARENS.sub("", canon.strip().lower()).strip() == stripped:
                return canon
    return None


def _parse_float(raw: str) -> float:
    return float(raw.replace(",", ".").strip())


def parse_hevy_workout(
    workout_text: str,
    session_date: dt.date,
    routines_cfg: StrengthRoutinesConfig | None = None,
    *,
    source: str = "telegram_hevy",
    source_message_id: int = 0,
) -> StrengthSessionRecord | None:
    """Parsuje surowy eksport z aplikacji Hevy do obiektu StrengthSessionRecord."""
    lines = [line.strip() for line in workout_text.splitlines() if line.strip()]
    if not lines:
        return None

    routine_key = detect_routine_key(lines[0], routines_cfg)
    if routine_key is None:
        return None

    canonical_names: list[str] = []
    muscle_groups = DEFAULT_ROUTINE_MUSCLES.get(routine_key.lower(), "GÓRA / DÓŁ")
    if routines_cfg is not None and routine_key in routines_cfg.routines:
        routine = routines_cfg.routines[routine_key]
        canonical_names = [ex.name for ex in routine.exercises]
        muscle_groups = routine.muscle_groups

    sets: list[StrengthSetRecord] = []
    current_exercise: str | None = None

    for line in lines[1:]:
        if line.startswith(("@", "http://", "https://")) or _RE_DATE_LINE.search(line):
            continue

        if m_dur := _RE_SET_DURATION.search(line):
            if current_exercise:
                w = _parse_float(m_dur.group(2)) if m_dur.group(2) else None
                is_bw = w is None or w == 0.0
                sets.append(
                    StrengthSetRecord(
                        exercise_name=current_exercise,
                        canonical_name=_match_canonical_exercise(current_exercise, canonical_names),
                        set_number=int(m_dur.group(1)),
                        weight_kg=None if is_bw else w,
                        is_bodyweight=is_bw,
                        duration_sec=int(m_dur.group(3)),
                    )
                )
            continue

        if m_bw := _RE_SET_BODYWEIGHT.search(line):
            if current_exercise:
                reps = int(m_bw.group(2) or m_bw.group(3))
                sets.append(
                    StrengthSetRecord(
                        exercise_name=current_exercise,
                        canonical_name=_match_canonical_exercise(current_exercise, canonical_names),
                        set_number=int(m_bw.group(1)),
                        weight_kg=None,
                        is_bodyweight=True,
                        reps=reps,
                    )
                )
            continue

        if m_plus := _RE_SET_PLUS_WEIGHT.search(line):
            if current_exercise:
                sets.append(
                    StrengthSetRecord(
                        exercise_name=current_exercise,
                        canonical_name=_match_canonical_exercise(current_exercise, canonical_names),
                        set_number=int(m_plus.group(1)),
                        weight_kg=_parse_float(m_plus.group(2)),
                        is_bodyweight=True,
                        reps=int(m_plus.group(3)),
                    )
                )
            continue

        if m_w := _RE_SET_WEIGHT.search(line):
            if current_exercise:
                w = _parse_float(m_w.group(2))
                sets.append(
                    StrengthSetRecord(
                        exercise_name=current_exercise,
                        canonical_name=_match_canonical_exercise(current_exercise, canonical_names),
                        set_number=int(m_w.group(1)),
                        weight_kg=w if w > 0 else None,
                        is_bodyweight=w == 0.0,
                        reps=int(m_w.group(3)),
                    )
                )
            continue

        clean_name = re.sub(r"^[0-9]+[.)]\s*", "", line).strip("* -_")
        if clean_name and not clean_name.lower().startswith("set "):
            current_exercise = clean_name

    if not sets:
        return None

    tonnage = sum((s.weight_kg or 0.0) * (s.reps or 0) for s in sets)
    return StrengthSessionRecord(
        session_date=session_date,
        routine_key=routine_key,
        muscle_groups=muscle_groups,
        source=source,
        source_message_id=source_message_id,
        total_tonnage_kg=round(tonnage, 2),
        total_sets=len(sets),
        raw_text=workout_text.strip(),
        sets=sets,
    )
