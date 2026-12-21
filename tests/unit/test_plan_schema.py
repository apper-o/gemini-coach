"""Testy jednostkowe schematu 4-tygodniowego planu YAML oraz komendy CLI `validate-plan`."""

from __future__ import annotations

from datetime import date, timedelta
from pathlib import Path
from typing import Any

import pytest
import yaml
from typer.testing import CliRunner

from coach.cli import app
from coach.config import DAYS_PL
from coach.domain.plan import load_and_validate_plan
from coach.exceptions import PlanValidationError


def _build_valid_plan_dict(start: date = date(2026, 12, 21)) -> dict[str, Any]:
    phases = ["build", "build", "peak", "deload"]
    days = []
    for idx in range(28):
        cur = start + timedelta(days=idx)
        week_num = (idx // 7) + 1
        days.append(
            {
                "date": cur.isoformat(),
                "day": DAYS_PL[cur.weekday()],
                "week": week_num,
                "phase": phases[week_num - 1],
                "type": "rest" if cur.weekday() == 1 else "run",
                "title": "Rest Day" if cur.weekday() == 1 else "Easy Run Z2",
                "target": "Regeneracja" if cur.weekday() == 1 else "8 km @ 5:35/km",
                "distance_km": 0.0 if cur.weekday() == 1 else 8.0,
                "zone": "REST" if cur.weekday() == 1 else "Z2",
            }
        )
    return {
        "schema_version": 1,
        "mesocycle_id": f"{start.isoformat()}_4w",
        "start_date": start.isoformat(),
        "end_date": (start + timedelta(days=27)).isoformat(),
        "goal": "800m",
        "weeks": [
            {"week": i + 1, "phase": p, "target_run_km": 35.0, "focus": f"Faza {p}"}
            for i, p in enumerate(phases)
        ],
        "days": days,
    }


def test_valid_28_day_plan_with_phone_override(tmp_path: Path) -> None:
    plan_dict = _build_valid_plan_dict()
    plan_dict["days"][5]["override"] = {
        "type": "run",
        "title": "VO2max przeniesione z piątku",
        "distance_km": 6.7,
        "zone": "Z5",
        "reason": "Brak czasu w piątek, czuję pełną świeżość",
    }
    plan_path = tmp_path / "current_plan.yaml"
    plan_path.write_text(yaml.safe_dump(plan_dict, allow_unicode=True), encoding="utf-8")

    plan = load_and_validate_plan(plan_path)
    assert len(plan.days) == 28
    assert plan.days[5].override is not None
    assert plan.days[5].override.reason == "Brak czasu w piątek, czuję pełną świeżość"


def test_yaml_syntax_error_reports_line_number(tmp_path: Path) -> None:
    plan_path = tmp_path / "broken.yaml"
    plan_path.write_text("schema_version: 1\ndays:\n  - date: [niezamkniety\n", encoding="utf-8")

    with pytest.raises(PlanValidationError, match="linia"):
        load_and_validate_plan(plan_path)


def test_plan_rejects_date_gap(tmp_path: Path) -> None:
    plan_dict = _build_valid_plan_dict()
    plan_dict["days"][10]["date"] = "2027-01-20"
    plan_dict["days"][10]["day"] = DAYS_PL[date(2027, 1, 20).weekday()]
    plan_path = tmp_path / "gap.yaml"
    plan_path.write_text(yaml.safe_dump(plan_dict, allow_unicode=True), encoding="utf-8")

    with pytest.raises(PlanValidationError, match="Luka lub zła kolejność dat"):
        load_and_validate_plan(plan_path)


def test_plan_rejects_mismatched_weekday(tmp_path: Path) -> None:
    plan_dict = _build_valid_plan_dict()
    plan_dict["days"][0]["day"] = "Niedziela"
    plan_path = tmp_path / "bad_day.yaml"
    plan_path.write_text(yaml.safe_dump(plan_dict, allow_unicode=True), encoding="utf-8")

    with pytest.raises(PlanValidationError, match="oczekiwany dzień"):
        load_and_validate_plan(plan_path)


def test_plan_rejects_empty_override(tmp_path: Path) -> None:
    plan_dict = _build_valid_plan_dict()
    plan_dict["days"][0]["override"] = {"reason": "Sama przyczyna bez zmiany pola"}
    plan_path = tmp_path / "empty_override.yaml"
    plan_path.write_text(yaml.safe_dump(plan_dict, allow_unicode=True), encoding="utf-8")

    with pytest.raises(PlanValidationError, match="co najmniej jedno pole treningu"):
        load_and_validate_plan(plan_path)


def test_cli_validate_plan_success_and_failure(tmp_path: Path) -> None:
    runner = CliRunner()

    # Bez pliku planu, z flagą --allow-missing-plan -> OK (waliduje config/)
    res_cfg = runner.invoke(
        app,
        [
            "validate-plan",
            "--config-dir",
            "config",
            "--plan-file",
            str(tmp_path / "missing.yaml"),
            "--allow-missing-plan",
        ],
    )
    assert res_cfg.exit_code == 0, res_cfg.output
    assert "OK: Konfiguracja" in res_cfg.output

    # Poprawny plik planu -> OK
    valid_path = tmp_path / "current_plan.yaml"
    valid_path.write_text(
        yaml.safe_dump(_build_valid_plan_dict(), allow_unicode=True), encoding="utf-8"
    )
    res_ok = runner.invoke(
        app,
        ["validate-plan", "--config-dir", "config", "--plan-file", str(valid_path)],
    )
    assert res_ok.exit_code == 0, res_ok.output
    assert "OK: Plan" in res_ok.output

    # Uszkodzony plik planu -> exit_code 1
    bad_path = tmp_path / "bad_plan.yaml"
    bad_path.write_text("schema_version: 99\n", encoding="utf-8")
    res_err = runner.invoke(
        app,
        ["validate-plan", "--config-dir", "config", "--plan-file", str(bad_path)],
    )
    assert res_err.exit_code == 1
