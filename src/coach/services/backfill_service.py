"""Deterministyczny, best-effort importer historycznych raportów trainings_history/*.md."""

from __future__ import annotations

import datetime as dt
import logging
import re
from dataclasses import dataclass, field
from pathlib import Path

from coach.config import StrengthRoutinesConfig
from coach.domain.strength import StrengthSessionRecord, parse_hevy_workout
from coach.domain.telemetry import DailyMetricsRecord, LegacyReportRecord, ParseStatus
from coach.storage.repositories import CoachRepository

logger = logging.getLogger(__name__)

_RE_ISO_DATE = re.compile(r"(\d{4}-\d{2}-\d{2})")
_RE_DAY_TYPE = re.compile(r"^-\s*Typ dnia:\s*([^\n]+)", re.MULTILINE)
_RE_RUN_LINE = re.compile(
    r"^-\s*Bieg:\s*(TAK|NIE)(?:\s*\(([0-9.,]+)\s*km(?:,\s*sesje:\s*(\d+))?\))?",
    re.MULTILINE | re.IGNORECASE,
)
_RE_STRENGTH_LINE = re.compile(r"^-\s*Siłownia:\s*(TAK|NIE)", re.MULTILINE | re.IGNORECASE)
_RE_SWIM_DIST = re.compile(
    r"(?:Trening pływania|Pool Swim)[^\n]*\n-\s*Dystans:\s*([0-9.,]+)\s*(km|m)",
    re.IGNORECASE,
)
_RE_DECISION = re.compile(
    r"^[*-]?\s*\*?\*?(?:Decyzja wykonawcza|DECYZJA ADAPTACYJNA|DYREKTYWA WYKONAWCZA|"
    r"DECYZJA O KOREKCIE|STOPIEŃ GOTOWOŚCI)[^\n:]*:\*?\*?\s*(?:\n\s*)?([^\n]+)",
    re.MULTILINE | re.IGNORECASE,
)

# Biometria (parsowana wyłącznie z sekcji nagłówkowej przed oceną trenera)
_RE_HRV_LINE = re.compile(r"^-\s*HRV[^:\n]*:\s*([^\n]+)", re.MULTILINE)
_RE_RHR_LINE = re.compile(r"^-\s*RHR[^:\n]*:\s*([^\n]+)", re.MULTILINE)
_RE_SLEEP_LINE = re.compile(r"^-\s*Sen[^:\n]*:\s*([^\n]+)", re.MULTILINE)
_RE_SLEEP_STRESS = re.compile(r"^-\s*Średni stres snu:\s*([0-9.,]+)", re.MULTILINE)
_RE_BB_MORNING = re.compile(r"^-\s*Poranne Body Battery[^:\n]*:\s*(\d+)", re.MULTILINE)
_RE_BB_EVENING = re.compile(r"^-\s*Body Battery pod koniec[^\n:]*:\s*(\d+)", re.MULTILINE)
_RE_BB_LEGACY = re.compile(
    r"^-\s*Body Battery:\s*Aktualnie(?:\s+wieczorem:)?\s+(\d+)(?:/100)?\s*"
    r"\(Maksymalnie po nocy:\s*(\d+)",
    re.MULTILINE,
)
_RE_DAY_STRESS = re.compile(
    r"^-\s*(?:Całodzienny|Dzisiejszy całodzienny)\s*stres[^:\n]*:\s*(?:Średni poziom stresu:\s*)?(\d+)",
    re.MULTILINE | re.IGNORECASE,
)
_RE_STEPS = re.compile(
    r"^-\s*(?:Kroki|Dzisiejsze kroki)[^:\n]*:\s*(\d+)(?:[^\n]*aktywne[^0-9]*([0-9.,]+)\s*kcal)?",
    re.MULTILINE | re.IGNORECASE,
)
_RE_HEVY_BLOCK = re.compile(
    r"###\s*Trening siłowy[^\n]*\(raport z Telegrama\):\s*\n(.*?)(?=\n##\s+|\Z)",
    re.DOTALL | re.IGNORECASE,
)


@dataclass(slots=True)
class ParsedLegacyFile:
    report: LegacyReportRecord
    metrics: DailyMetricsRecord | None
    strength_session: StrengthSessionRecord | None


@dataclass(slots=True)
class BackfillSummary:
    total_files: int = 0
    complete_count: int = 0
    partial_count: int = 0
    failed_count: int = 0
    metrics_imported: int = 0
    strength_imported: int = 0
    warnings_by_file: dict[str, list[str]] = field(default_factory=dict)


def _to_float(raw: str | None) -> float | None:
    if not raw:
        return None
    try:
        return float(raw.replace(",", ".").strip())
    except ValueError:
        return None


def _parse_hm_seconds(text: str) -> int | None:
    m = re.search(r"(\d+)\s*h\s*(\d+)\s*m", text)
    if not m:
        return None
    return int(m.group(1)) * 3600 + int(m.group(2)) * 60


def _extract_biometrics_section(content: str) -> str:
    """Wycina samą sekcję biometrii, aby nie dopasowywać liczb z narracji trenera."""
    m = re.search(
        r"##\s*Biometria[^\n]*\n(.*?)(?=\n##\s+|\Z)",
        content,
        re.DOTALL | re.IGNORECASE,
    )
    return m.group(1) if m else ""


def _parse_biometrics(report_date: dt.date, bio_text: str, warnings: list[str]) -> DailyMetricsRecord | None:
    if not bio_text.strip():
        warnings.append("missing_section:biometria")
        return None

    hrv_val = hrv_7d = hrv_low = hrv_high = None
    hrv_status: str | None = None
    if m_hrv := _RE_HRV_LINE.search(bio_text):
        line = m_hrv.group(1)
        if m_st := re.match(r"([A-Z_]+)\s+", line):
            hrv_status = m_st.group(1)
        if m_num := re.search(r"([0-9.,]+)\s*ms", line):
            hrv_val = _to_float(m_num.group(1))
        if m_7d := re.search(r"Średnia 7-dniowa:\s*([0-9.,]+)\s*ms", line):
            hrv_7d = _to_float(m_7d.group(1))
        if m_base := re.search(r"Norma bazowa:\s*([0-9.,]+)\s*[\u2013-]\s*([0-9.,]+)\s*ms", line):
            hrv_low = _to_float(m_base.group(1))
            hrv_high = _to_float(m_base.group(2))
    if hrv_val is None:
        warnings.append("missing:hrv_last_night_ms")

    rhr_val: int | None = None
    rhr_7d: int | None = None
    if m_rhr := _RE_RHR_LINE.search(bio_text):
        line = m_rhr.group(1)
        if m_num := re.search(r"(\d+)\s*bpm", line):
            rhr_val = int(m_num.group(1))
        if m_7d := re.search(r"Średnia 7-dniowa:\s*(\d+)\s*bpm", line):
            rhr_7d = int(m_7d.group(1))
    if rhr_val is None:
        warnings.append("missing:rhr_bpm")

    sleep_score: int | None = None
    sleep_total = sleep_deep = sleep_rem = None
    if m_sleep := _RE_SLEEP_LINE.search(bio_text):
        line = m_sleep.group(1)
        if m_sc := re.match(r"(\d+)(?:/100)?", line.strip()):
            sleep_score = int(m_sc.group(1))
        if m_tot := re.search(r"Czas:\s*([^,)]+)", line):
            sleep_total = _parse_hm_seconds(m_tot.group(1))
        if m_dp := re.search(r"Głęboki:\s*([^,)]+)", line):
            sleep_deep = _parse_hm_seconds(m_dp.group(1))
        if m_rm := re.search(r"REM:\s*([^,)]+)", line):
            sleep_rem = _parse_hm_seconds(m_rm.group(1))
    if sleep_score is None:
        warnings.append("missing:sleep_score")

    sleep_stress: float | None = None
    if m_ss := _RE_SLEEP_STRESS.search(bio_text):
        sleep_stress = _to_float(m_ss.group(1))

    bb_morning: int | None = None
    bb_evening: int | None = None
    if m_bbl := _RE_BB_LEGACY.search(bio_text):
        bb_evening = int(m_bbl.group(1))
        bb_morning = int(m_bbl.group(2))
    else:
        if m_bbm := _RE_BB_MORNING.search(bio_text):
            bb_morning = int(m_bbm.group(1))
        if m_bbe := _RE_BB_EVENING.search(bio_text):
            bb_evening = int(m_bbe.group(1))
    if bb_morning is None and bb_evening is None:
        warnings.append("missing:body_battery")

    bb_drain = (
        bb_morning - bb_evening if bb_morning is not None and bb_evening is not None else None
    )

    avg_stress: int | None = None
    if m_st := _RE_DAY_STRESS.search(bio_text):
        avg_stress = int(m_st.group(1))
    else:
        warnings.append("missing:avg_stress")

    steps: int | None = None
    active_kcal: int | None = None
    if m_steps := _RE_STEPS.search(bio_text):
        steps = int(m_steps.group(1))
        if m_steps.group(2):
            kcal_f = _to_float(m_steps.group(2))
            active_kcal = round(kcal_f) if kcal_f is not None else None
    else:
        warnings.append("missing:steps")

    return DailyMetricsRecord(
        metric_date=report_date,
        data_source="legacy_md",
        hrv_last_night_ms=hrv_val,
        hrv_weekly_avg_ms=hrv_7d,
        hrv_baseline_low_ms=hrv_low,
        hrv_baseline_high_ms=hrv_high,
        hrv_status=hrv_status,
        rhr_bpm=rhr_val,
        rhr_7d_avg_bpm=rhr_7d,
        sleep_score=sleep_score,
        sleep_total_sec=sleep_total,
        sleep_deep_sec=sleep_deep,
        sleep_rem_sec=sleep_rem,
        sleep_avg_stress=sleep_stress,
        bb_morning=bb_morning,
        bb_evening=bb_evening,
        bb_drain=bb_drain,
        steps=steps,
        active_kcal=active_kcal,
        avg_stress=avg_stress,
    )


def parse_legacy_markdown_file(
    path: Path,
    routines_cfg: StrengthRoutinesConfig | None = None,
) -> ParsedLegacyFile:
    """Deterministycznie parsuje pojedynczy raport z trainings_history/ (bez LLM)."""
    raw_markdown = path.read_text(encoding="utf-8")
    warnings: list[str] = []

    m_date = _RE_ISO_DATE.search(path.name) or _RE_ISO_DATE.search(raw_markdown[:200])
    if not m_date:
        raise ValueError(f"Nie udało się wyznaczyć daty ISO dla pliku {path}")
    report_date = dt.date.fromisoformat(m_date.group(1))

    m_day_type = _RE_DAY_TYPE.search(raw_markdown)
    day_type = m_day_type.group(1).strip() if m_day_type else None
    if day_type is None:
        warnings.append("missing:day_type")

    run_distance_km: float | None = None
    run_sessions: int | None = None
    if m_run := _RE_RUN_LINE.search(raw_markdown):
        is_run = m_run.group(1).upper() == "TAK"
        run_distance_km = _to_float(m_run.group(2)) if m_run.group(2) else (0.0 if not is_run else None)
        run_sessions = int(m_run.group(3)) if m_run.group(3) else (1 if is_run else 0)
    else:
        warnings.append("missing:run_meta")

    m_str = _RE_STRENGTH_LINE.search(raw_markdown)
    had_strength = bool(m_str and m_str.group(1).upper() == "TAK")

    swim_distance_m: int | None = None
    if m_swim := _RE_SWIM_DIST.search(raw_markdown):
        val = _to_float(m_swim.group(1))
        if val is not None:
            swim_distance_m = round(val * 1000) if m_swim.group(2).lower() == "km" else round(val)

    m_dec = _RE_DECISION.search(raw_markdown)
    coach_decision = m_dec.group(1).strip("* -")[:300] if m_dec else None

    bio_text = _extract_biometrics_section(raw_markdown)
    metrics = _parse_biometrics(report_date, bio_text, warnings)

    strength_session: StrengthSessionRecord | None = None
    if m_hevy := _RE_HEVY_BLOCK.search(raw_markdown):
        strength_session = parse_hevy_workout(
            m_hevy.group(1),
            session_date=report_date,
            routines_cfg=routines_cfg,
            source="legacy_md",
            source_message_id=0,
        )
        if had_strength and strength_session is None:
            warnings.append("unparsed:hevy_block")

    status: ParseStatus = "complete" if not warnings else "partial"
    report = LegacyReportRecord(
        report_date=report_date,
        source_path=path.as_posix(),
        day_type=day_type,
        run_distance_km=run_distance_km,
        run_sessions=run_sessions,
        had_strength=had_strength,
        swim_distance_m=swim_distance_m,
        coach_decision=coach_decision,
        parse_status=status,
        parse_warnings=warnings,
        raw_markdown=raw_markdown,
    )
    return ParsedLegacyFile(report=report, metrics=metrics, strength_session=strength_session)


def run_backfill(
    history_dir: Path,
    repo: CoachRepository | None,
    routines_cfg: StrengthRoutinesConfig | None = None,
    *,
    dry_run: bool = False,
) -> BackfillSummary:
    """
    Importuje wszystkie pliki *.md z history_dir w trybie best-effort (błąd pojedynczego pliku
    nie przerywa migracji). Zwraca podsumowanie z listą ostrzeżeń per plik.
    """
    summary = BackfillSummary()
    if not history_dir.exists():
        logger.warning("Katalog archiwum %s nie istnieje — brak plików do importu.", history_dir)
        return summary

    files = sorted(history_dir.rglob("*.md"))
    summary.total_files = len(files)

    for path in files:
        try:
            parsed = parse_legacy_markdown_file(path, routines_cfg=routines_cfg)
        except Exception as exc:
            summary.failed_count += 1
            summary.warnings_by_file[path.as_posix()] = [f"fatal:{exc}"]
            logger.warning("Błąd parsowania pliku %s: %s", path, exc)
            continue

        if parsed.report.parse_status == "complete":
            summary.complete_count += 1
        else:
            summary.partial_count += 1
            summary.warnings_by_file[path.as_posix()] = parsed.report.parse_warnings

        if not dry_run and repo is not None:
            repo.upsert_legacy_report(parsed.report)
            if parsed.metrics is not None:
                repo.upsert_daily_metrics(parsed.metrics)
                summary.metrics_imported += 1
            if parsed.strength_session is not None:
                repo.upsert_strength_session(parsed.strength_session)
                summary.strength_imported += 1
        else:
            if parsed.metrics is not None:
                summary.metrics_imported += 1
            if parsed.strength_session is not None:
                summary.strength_imported += 1

    return summary
