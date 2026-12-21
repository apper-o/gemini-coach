"""Testy E2E serwisów `daily` i `plan` na atrapach DB/API (100% offline)."""

from __future__ import annotations

import datetime as dt
from pathlib import Path
from typing import Any, cast
from zoneinfo import ZoneInfo

import pytest
import yaml
from pydantic import BaseModel

from coach.clients.protocols import GarminDayBundle
from coach.config import StrengthRoutinesConfig, load_all_configs
from coach.domain.contracts import (
    DailyAuditOutput,
    EveningProtocol,
    LLMResult,
    MesocyclePlanOutput,
    NextDayDecision,
    OverrideEvaluation,
    PlannedDayOutput,
    PlannedWeekSummary,
)
from coach.domain.strength import StrengthSessionRecord
from coach.domain.telemetry import ActivityRecord, DailyMetricsRecord, TelegramMessageRecord
from coach.exceptions import ExternalServiceError, PlanValidationError
from coach.services.daily_service import run_daily
from coach.services.plan_service import run_plan
from coach.storage.repositories import CoachRepository


class _InMemoryRepo:
    """Kompaktowa atrapa CoachRepository w pamięci do testowania przepływów E2E."""

    def __init__(self) -> None:
        self.metrics: dict[dt.date, dict[str, Any]] = {}
        self.activities: dict[int, dict[str, Any]] = {}
        self.messages: list[TelegramMessageRecord] = []
        self.strength_sessions: list[dict[str, Any]] = []
        self.strength_sets: dict[int, list[dict[str, Any]]] = {}
        self.sync_state: dict[str, dict[str, Any]] = {}
        self.planned_days: dict[dt.date, dict[str, Any]] = {}
        self.revisions: list[dict[str, Any]] = []
        self.audits: dict[dt.date, dict[str, Any]] = {}
        self._rev_hashes: set[tuple[int, str]] = set()

    def upsert_daily_metrics(self, record: DailyMetricsRecord) -> None:
        self.metrics[record.metric_date] = record.model_dump()

    def upsert_activity(self, activity: ActivityRecord) -> None:
        self.activities[activity.garmin_activity_id] = activity.model_dump(exclude={"laps"})

    def get_sync_state(self, key: str) -> dict[str, Any] | None:
        return self.sync_state.get(key)

    def ingest_telegram_batch(
        self,
        messages: list[TelegramMessageRecord],
        strength_sessions: list[StrengthSessionRecord],
        *,
        last_update_id: int,
    ) -> None:
        existing_ids = {m.message_id for m in self.messages}
        for m in messages:
            if m.message_id not in existing_ids:
                self.messages.append(m)
        for s in strength_sessions:
            sid = len(self.strength_sessions) + 1
            self.strength_sessions.append({"id": sid, **s.model_dump(exclude={"sets"})})
            self.strength_sets[sid] = [st.model_dump() for st in s.sets]
        self.sync_state["telegram_offset"] = {"last_update_id": last_update_id}

    def save_mesocycle_baseline(
        self,
        *,
        mesocycle_id: str,
        start_date: dt.date,
        end_date: dt.date,
        goal_summary: str,
        phase_sequence: list[str],
        model_name: str,
        rationale: str,
        days: list[dict[str, Any]],
    ) -> None:
        for idx, d in enumerate(days, 1):
            self.planned_days[d["workout_date"]] = {
                "id": idx,
                "mesocycle_id": mesocycle_id,
                "baseline_payload": dict(d["payload"]),
                "effective_payload": dict(d["payload"]),
                "latest_reason": None,
            }

    def get_planned_day(self, workout_date: dt.date) -> dict[str, Any] | None:
        return self.planned_days.get(workout_date)

    def record_plan_revision(self, **kwargs: Any) -> bool:
        key = (int(kwargs["planned_day_id"]), str(kwargs["content_hash"]))
        if key in self._rev_hashes:
            return False
        self._rev_hashes.add(key)
        self.revisions.append(kwargs)
        self.planned_days[kwargs["workout_date"]]["latest_reason"] = kwargs["reason"]
        return True

    def get_daily_audit(self, audit_date: dt.date) -> dict[str, Any] | None:
        return self.audits.get(audit_date)

    def upsert_daily_audit(self, **kwargs: Any) -> None:
        d = kwargs["audit_date"]
        prev_tg = self.audits.get(d, {}).get("telegram_sent_at")
        self.audits[d] = {
            **kwargs,
            "telegram_sent_at": dt.datetime.now(dt.UTC) if kwargs.get("mark_telegram_sent") else prev_tg,
        }

    def get_metrics_window(self, end_date: dt.date, days: int) -> list[dict[str, Any]]:
        start = end_date - dt.timedelta(days=days - 1)
        return [v for k, v in sorted(self.metrics.items()) if start <= k <= end_date]

    def get_activities_window(self, end_date: dt.date, days: int) -> list[dict[str, Any]]:
        start = end_date - dt.timedelta(days=days - 1)
        return [a for a in self.activities.values() if start <= a["activity_date"] <= end_date]

    def get_strength_sessions_window(self, end_date: dt.date, days: int) -> list[dict[str, Any]]:
        start = end_date - dt.timedelta(days=days - 1)
        return [s for s in self.strength_sessions if start <= s["session_date"] <= end_date]

    def get_strength_sets_for_session(self, session_id: int) -> list[dict[str, Any]]:
        return self.strength_sets.get(session_id, [])

    def get_telegram_notes_for_date(self, target_date: dt.date) -> list[str]:
        return [m.raw_text for m in self.messages if m.message_date == target_date and m.message_kind == "note"]

    def get_recent_telegram_notes(self, end_date: dt.date, days: int = 14) -> list[str]:
        return [f"{m.message_date.isoformat()}: {m.raw_text}" for m in self.messages if m.message_kind == "note"]

    def get_weekly_history_summary(self, end_date: dt.date, weeks: int = 6) -> list[dict[str, Any]]:
        return [
            {
                "week_start": end_date - dt.timedelta(days=6),
                "run_km": 32.0,
                "run_sessions": 4,
                "strength_sessions": 2,
                "swim_m": 0,
                "avg_hrv_ms": 58.0,
                "avg_rhr_bpm": 49.0,
            }
        ]

    def get_latest_canonical_strength_sets(self) -> dict[str, list[dict[str, Any]]]:
        return {
            "Bench Press (Barbell)": [
                {"set_number": 1, "weight_kg": 75.0, "is_bodyweight": False, "reps": 6, "duration_sec": None}
            ]
        }


class _FakeGarmin:
    def fetch_day(self, target_date: dt.date) -> GarminDayBundle:
        return GarminDayBundle(
            metrics=DailyMetricsRecord(
                metric_date=target_date,
                hrv_last_night_ms=61.0,
                hrv_baseline_low_ms=45.0,
                hrv_baseline_high_ms=57.0,
                rhr_bpm=48,
                rhr_7d_avg_bpm=50,
                sleep_score=82,
                sleep_total_sec=27000,
                bb_morning=94,
                bb_evening=38,
                bb_drain=56,
                steps=11200,
                avg_stress=22,
            ),
            activities=[
                ActivityRecord(
                    garmin_activity_id=25100648000 + target_date.day,
                    activity_date=target_date,
                    sport_type="run",
                    garmin_type_key="running",
                    name="Warsaw Running",
                    distance_m=6000.0,
                    duration_sec=1900.0,
                    avg_hr=156,
                    max_hr=184,
                )
            ],
        )


class _FakeTelegram:
    def __init__(self, pending_messages: list[TelegramMessageRecord] | None = None) -> None:
        self.pending_messages = list(pending_messages or [])
        self.sent_docs: list[tuple[str, str]] = []
        self.sent_alerts: list[str] = []

    def fetch_messages(
        self,
        last_update_id: int,
        tz: ZoneInfo,
        *,
        routines_cfg: StrengthRoutinesConfig | None = None,
        max_age_hours: int = 36,
    ) -> tuple[list[TelegramMessageRecord], int]:
        unseen = [m for m in self.pending_messages if m.update_id > last_update_id]
        max_uid = max((m.update_id for m in unseen), default=last_update_id)
        return unseen, max_uid

    def send_html_document(self, html_bytes: bytes, filename: str, caption: str) -> None:
        self.sent_docs.append((filename, caption))

    def send_alert(self, text: str) -> None:
        self.sent_alerts.append(text)


class _FakeLLM:
    def __init__(self, *, fail_once: bool = False) -> None:
        self.calls: list[str] = []
        self._fail_once = fail_once

    def generate_structured[T: BaseModel](
        self,
        prompt: str,
        response_schema: type[T],
        *,
        model: str | None = None,
    ) -> LLMResult[T]:
        self.calls.append(prompt)
        if self._fail_once and len(self.calls) == 1:
            raise ExternalServiceError("503 Gemini temporary failure")

        if response_schema is MesocyclePlanOutput:
            start = dt.date(2026, 12, 21)
            phases: list[Any] = ["build", "build", "peak", "deload"]
            out: BaseModel = MesocyclePlanOutput(
                rationale="4-tygodniowy mezocykl pod 800m.",
                weeks=[
                    PlannedWeekSummary(week=i + 1, phase=p, target_run_km=35.0, easy_pct=80, focus=f"T{i + 1}")
                    for i, p in enumerate(phases)
                ],
                days=[
                    PlannedDayOutput(
                        date=start + dt.timedelta(days=i),
                        week=(i // 7) + 1,
                        phase=phases[i // 7],
                        type="strength" if i == 5 else "run",
                        title="Siłownia: FBW A" if i == 5 else "Easy Run",
                        target="FBW A" if i == 5 else "8 km Z2",
                        distance_km=2.0 if i == 5 else 8.0,
                        zone="Z1" if i == 5 else "Z2",
                    )
                    for i in range(28)
                ],
            )
        else:
            out = DailyAuditOutput(
                workout_classification="VO2max / Przeniesiona jednostka",
                adherence_status="modified_justified",
                override_evaluation=OverrideEvaluation(
                    is_justified=True,
                    verdict="Korekta zasadna przy wysokim HRV.",
                    impact_on_mesocycle="Zmniejsz jutrzejszy bieg do Z1.",
                ),
                strengths=["Równe tempo."],
                issues=[],
                physiological_context="Dobry stan ANS.",
                summary_and_adaptation="Udany trening.",
                muscular_drain="Średni drenaż.",
                ans_balance="Stabilny.",
                evening_protocol=EveningProtocol(
                    nutrition_and_hydration="Kolacja z CHO.",
                    add_or_extend=["Soleus Wall Stretch"],
                    skip_or_shorten=[],
                    sleep_hygiene="8h snu.",
                ),
                next_day_decision=NextDayDecision(
                    decision="tactical_adjust",
                    directive="8 km w Z1.",
                    motor_or_tactical_cue="Luźny krok.",
                    physiological_rationale="Ochrona tkanek.",
                ),
            )
        return LLMResult(
            data=cast(T, out),
            model="gemini-3.8-flash",
            prompt_tokens=1300,
            output_tokens=420,
            raw_text=out.model_dump_json(),
        )


def test_full_lifecycle_plan_phone_override_and_daily_idempotency(tmp_path: Path) -> None:
    configs = load_all_configs(Path("config"))
    repo = _InMemoryRepo()
    garmin = _FakeGarmin()
    llm = _FakeLLM()
    tg = _FakeTelegram()
    plan_path = tmp_path / "current_plan.yaml"
    tz = ZoneInfo("Europe/Warsaw")

    # 1. `plan` generuje 28-dniowy YAML i zapisuje baseline w DB
    plan_res = run_plan(
        ref_date=dt.date(2026, 12, 20),
        start_date=dt.date(2026, 12, 21),
        configs=configs,
        plan_path=plan_path,
        repo=cast(CoachRepository, repo),
        llm=llm,
        telegram=tg,
    )
    assert plan_path.exists()
    assert plan_res.telegram_sent is True
    assert len(repo.planned_days) == 28

    # 2. Edycja soboty 2026-12-26 z GitHub Mobile (override + reason)
    raw = yaml.safe_load(plan_path.read_text(encoding="utf-8"))
    raw["days"][5]["override"] = {
        "type": "run",
        "title": "VO2max przeniesione z piątku",
        "distance_km": 6.0,
        "zone": "Z5",
        "reason": "Brak czasu w piątek, czuję wysoką świeżość",
    }
    plan_path.write_text(yaml.safe_dump(raw, sort_keys=False, allow_unicode=True), encoding="utf-8")

    # 3. Pierwsze `daily` wykrywa rewizję, przekazuje `reason` do Gemini i wysyła raport HTML
    r1 = run_daily(
        audit_date=dt.date(2026, 12, 26),
        configs=configs,
        plan_path=plan_path,
        repo=cast(CoachRepository, repo),
        garmin=garmin,
        llm=llm,
        telegram=tg,
        tz=tz,
    )
    assert r1.skipped_unchanged is False
    assert r1.telegram_sent is True
    assert len(repo.revisions) == 1
    assert "Brak czasu w piątek, czuję wysoką świeżość" in r1.prompt
    assert len(llm.calls) == 2  # 1x plan + 1x daily

    # 4. Drugie `daily` tego samego dnia (bez zmian danych) -> 0 nowych wywołań Gemini i Telegrama!
    r2 = run_daily(
        audit_date=dt.date(2026, 12, 26),
        configs=configs,
        plan_path=plan_path,
        repo=cast(CoachRepository, repo),
        garmin=garmin,
        llm=llm,
        telegram=tg,
        tz=tz,
    )
    assert r2.skipped_unchanged is True
    assert r2.telegram_sent is False
    assert len(llm.calls) == 2
    assert len(tg.sent_docs) == 2  # nadal tylko 1 plan + 1 daily


def test_daily_sends_telegram_alert_on_broken_yaml_plan(tmp_path: Path) -> None:
    configs = load_all_configs(Path("config"))
    bad_plan = tmp_path / "current_plan.yaml"
    bad_plan.write_text("schema_version: 1\ndays:\n  - date: [zepsuty\n", encoding="utf-8")

    tg = _FakeTelegram()
    with pytest.raises(PlanValidationError, match="linia"):
        run_daily(
            audit_date=dt.date(2026, 12, 26),
            configs=configs,
            plan_path=bad_plan,
            repo=cast(CoachRepository, _InMemoryRepo()),
            garmin=_FakeGarmin(),
            llm=_FakeLLM(),
            telegram=tg,
            tz=ZoneInfo("Europe/Warsaw"),
        )

    assert len(tg.sent_alerts) == 1
    assert "linia" in tg.sent_alerts[0]


def test_daily_preserves_telegram_hevy_and_note_across_gemini_outage(tmp_path: Path) -> None:
    configs = load_all_configs(Path("config"))
    audit_date = dt.date(2026, 12, 26)
    repo = _InMemoryRepo()
    tg = _FakeTelegram(
        pending_messages=[
            TelegramMessageRecord(
                message_id=301,
                update_id=8001,
                message_date=audit_date,
                sent_at=dt.datetime(2026, 12, 26, 18, 0, tzinfo=dt.UTC),
                message_kind="hevy_workout",
                raw_text="fbw A\nBench Press (Barbell)\nSet 1: 77.5 kg x 6",
            ),
            TelegramMessageRecord(
                message_id=302,
                update_id=8002,
                message_date=audit_date,
                sent_at=dt.datetime(2026, 12, 26, 18, 5, tzinfo=dt.UTC),
                message_kind="note",
                raw_text="Dobre samopoczucie po siłowni",
            ),
        ]
    )
    llm = _FakeLLM(fail_once=True)
    missing_plan = tmp_path / "no_plan.yaml"

    # Próba 1: Gemini pada z 503, ale Telegram + Hevy zostały już atomowo utrwalone w DB!
    with pytest.raises(ExternalServiceError, match="503"):
        run_daily(
            audit_date=audit_date,
            configs=configs,
            plan_path=missing_plan,
            repo=cast(CoachRepository, repo),
            garmin=_FakeGarmin(),
            llm=llm,
            telegram=tg,
            tz=ZoneInfo("Europe/Warsaw"),
        )
    assert repo.get_sync_state("telegram_offset") == {"last_update_id": 8002}
    assert len(repo.strength_sessions) == 1

    # Próba 2: Telegram nie zwraca już starych wiadomości, ale audyt czyta je z DB!
    res = run_daily(
        audit_date=audit_date,
        configs=configs,
        plan_path=missing_plan,
        repo=cast(CoachRepository, repo),
        garmin=_FakeGarmin(),
        llm=llm,
        telegram=tg,
        tz=ZoneInfo("Europe/Warsaw"),
    )
    assert "Bench Press (Barbell)" in res.prompt
    assert "Dobre samopoczucie po siłowni" in res.prompt
    assert res.telegram_sent is True
