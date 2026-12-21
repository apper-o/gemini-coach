"""Testy jednostkowe deterministycznego parsera `coach backfill` oraz parsera Hevy."""

from __future__ import annotations

import datetime as dt
from pathlib import Path

from coach.config import load_all_configs
from coach.domain.strength import parse_hevy_workout
from coach.services.backfill_service import parse_legacy_markdown_file, run_backfill


def test_backfill_dry_run_parses_all_real_historical_reports() -> None:
    configs = load_all_configs(Path("config"))
    summary = run_backfill(
        Path("trainings_history"),
        repo=None,
        routines_cfg=configs.strength_routines,
        dry_run=True,
    )

    assert summary.total_files == 94
    assert summary.failed_count == 0
    assert summary.metrics_imported == 94
    assert summary.strength_imported >= 8


def test_parse_legacy_file_preserves_raw_markdown_and_extracts_biometrics() -> None:
    configs = load_all_configs(Path("config"))
    parsed = parse_legacy_markdown_file(
        Path("trainings_history/2026/12/2026-12-19.md"),
        routines_cfg=configs.strength_routines,
    )

    assert parsed.report.report_date == dt.date(2026, 12, 19)
    assert parsed.report.day_type == "BIEG"
    assert parsed.report.run_distance_km == 6.0
    assert parsed.report.run_sessions == 1
    assert parsed.report.had_strength is False
    assert parsed.report.parse_status == "complete"
    assert "# AUDYT DZIENNY: 2026-12-19" in parsed.report.raw_markdown

    assert parsed.metrics is not None
    assert parsed.metrics.data_source == "legacy_md"
    assert parsed.metrics.hrv_last_night_ms == 62.0
    assert parsed.metrics.hrv_weekly_avg_ms == 57.0
    assert parsed.metrics.hrv_baseline_low_ms == 45.0
    assert parsed.metrics.hrv_baseline_high_ms == 56.0
    assert parsed.metrics.rhr_bpm == 47
    assert parsed.metrics.rhr_7d_avg_bpm == 49
    assert parsed.metrics.sleep_score == 73
    assert parsed.metrics.sleep_total_sec == 6 * 3600 + 29 * 60
    assert parsed.metrics.bb_morning == 92
    assert parsed.metrics.bb_evening == 34
    assert parsed.metrics.bb_drain == 58
    assert parsed.metrics.avg_stress == 24
    assert parsed.metrics.steps == 13496
    assert parsed.metrics.active_kcal == 817


def test_backfill_best_effort_continues_when_one_file_is_corrupt(tmp_path: Path) -> None:
    (tmp_path / "2026-12-01.md").write_text(
        "# AUDYT DZIENNY: 2026-12-01\n- Typ dnia: REGENERACJA\n- Bieg: NIE\n- Siłownia: NIE\n",
        encoding="utf-8",
    )
    (tmp_path / "no_date_file.md").write_text("śmieci bez daty", encoding="utf-8")

    summary = run_backfill(tmp_path, repo=None, dry_run=True)
    assert summary.total_files == 2
    assert summary.partial_count == 1
    assert summary.failed_count == 1
    assert len(summary.warnings_by_file) == 2


def test_parse_hevy_workout_maps_canonical_and_ignores_adhoc_canonical() -> None:
    configs = load_all_configs(Path("config"))
    raw = """
fbw A
Wednesday, Oct 28, 2026 at 8:13pm

Drop jump
Set 1: 6 reps
Set 2: 6 reps

Bench Press (Barbell)
Set 1: 75 kg x 6
Set 2: 75 kg x 5

Single Leg Isometric Calf Hold
Set 1: 0 kg - 30s

Random Adhoc Curl
Set 1: 12 kg x 10

@hevyapp
https://hevy.com/workout/test
"""
    session = parse_hevy_workout(raw, dt.date(2026, 10, 28), configs.strength_routines)
    assert session is not None
    assert session.routine_key == "fbw_a"
    assert session.total_sets == 6
    assert session.total_tonnage_kg == 75 * 6 + 75 * 5 + 12 * 10

    by_ex = {s.exercise_name: s for s in session.sets}
    assert by_ex["Bench Press (Barbell)"].canonical_name == "Bench Press (Barbell)"
    assert by_ex["Drop jump"].is_bodyweight is True
    assert by_ex["Single Leg Isometric Calf Hold"].duration_sec == 30
    assert by_ex["Random Adhoc Curl"].canonical_name is None


def test_parse_hevy_allows_repeated_exercise_and_set_number_in_one_session() -> None:
    """Regresja: powtórzone (exercise_name, set_number) np. rozgrzewka + blok główny."""
    configs = load_all_configs(Path("config"))
    raw = """
fbw B
Deadlift (Trap bar)
Set 1: 40 kg x 5
Set 2: 50 kg x 3

Deadlift (Trap bar)
Set 1: 70 kg x 6
Set 2: 70 kg x 6
"""
    session = parse_hevy_workout(raw, dt.date(2026, 10, 16), configs.strength_routines)
    assert session is not None
    assert session.total_sets == 4
    assert [(s.exercise_name, s.set_number, s.weight_kg) for s in session.sets] == [
        ("Deadlift (Trap bar)", 1, 40.0),
        ("Deadlift (Trap bar)", 2, 50.0),
        ("Deadlift (Trap bar)", 1, 70.0),
        ("Deadlift (Trap bar)", 2, 70.0),
    ]
