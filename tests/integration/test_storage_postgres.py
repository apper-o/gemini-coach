"""Testy integracyjne PostgreSQL (migracje, idempotentne upserty, token_store, backfill, agregacje)."""

from __future__ import annotations

import base64
import datetime as dt
import os
from collections.abc import Iterator
from pathlib import Path
from typing import Any, cast
from zoneinfo import ZoneInfo

import pytest
import yaml
from cryptography.fernet import Fernet
from pydantic import BaseModel

from coach.clients.protocols import GarminDayBundle
from coach.config import StrengthRoutinesConfig, load_all_configs
from coach.domain.contracts import (
    DailyAuditOutput,
    EveningProtocol,
    LLMResult,
    MesocyclePlanOutput,
    NextDayDecision,
    PlannedDayOutput,
    PlannedWeekSummary,
)
from coach.domain.strength import parse_hevy_workout
from coach.domain.telemetry import (
    ActivityLapRecord,
    ActivityRecord,
    DailyMetricsRecord,
    TelegramMessageRecord,
)
from coach.services.backfill_service import run_backfill
from coach.services.daily_service import run_daily
from coach.services.plan_service import run_plan
from coach.storage.database import DbConnection, advisory_lock, open_connection, run_migrations
from coach.storage.repositories import CoachRepository
from coach.storage.token_store import PostgresTokenStore, sha256_hex

pytestmark = pytest.mark.integration


@pytest.fixture()
def pg_conn() -> Iterator[DbConnection]:
    db_url = os.getenv("DATABASE_URL")
    if not db_url:
        pytest.skip("Brak DATABASE_URL — pomijam testy integracyjne PostgreSQL.")
    if "neon.tech" in db_url and os.getenv("ALLOW_REMOTE_TEST_DB") != "1":
        pytest.skip("Ochrona bazy zdalnej Neon przed TRUNCATE w testach integracyjnych.")

    with open_connection(db_url) as conn:
        run_migrations(conn)
        with conn.transaction(), conn.cursor() as cur:
            cur.execute(
                """
                TRUNCATE TABLE
                    oauth_tokens,
                    daily_metrics,
                    activities,
                    telegram_messages,
                    strength_sessions,
                    mesocycles,
                    daily_audits,
                    legacy_reports,
                    sync_state
                RESTART IDENTITY CASCADE
                """
            )
        yield conn


def test_migrations_and_advisory_lock_idempotent(pg_conn: DbConnection) -> None:
    with advisory_lock(pg_conn, "test_lock"):
        applied_again = run_migrations(pg_conn)
    assert applied_again == []


def test_token_store_postgres_roundtrip(pg_conn: DbConnection) -> None:
    key = Fernet.generate_key()
    store = PostgresTokenStore(pg_conn, key)
    raw_json = '{"di_token": "tok1", "di_refresh_token": "ref1"}'
    b64 = base64.b64encode(raw_json.encode("utf-8")).decode("ascii")
    bh = sha256_hex(b64)

    assert store.save_token(raw_json, bootstrap_source_hash=bh) is True
    assert store.save_token(raw_json, bootstrap_source_hash=bh) is False

    loaded, loaded_bh = store.load_token(bootstrap_b64=b64)
    assert loaded == raw_json
    assert loaded_bh == bh


def test_token_saved_inside_advisory_lock_survives_later_error(pg_conn: DbConnection) -> None:
    db_url = os.environ["DATABASE_URL"]
    key = Fernet.generate_key()
    raw_json = '{"di_token": "persisted_despite_later_error"}'

    with (
        pytest.raises(RuntimeError, match="simulated_gemini_failure"),
        open_connection(db_url) as conn,
        advisory_lock(conn, "test_commit_lock"),
    ):
        PostgresTokenStore(conn, key).save_token(raw_json)
        raise RuntimeError("simulated_gemini_failure")

    loaded, _ = PostgresTokenStore(pg_conn, key).load_token()
    assert loaded == raw_json


def test_daily_metrics_source_priority_and_activity_bigint(pg_conn: DbConnection) -> None:
    repo = CoachRepository(pg_conn)
    d = dt.date(2026, 12, 19)

    # Garmin API nie zostaje nadpisany przez legacy_md
    repo.upsert_daily_metrics(DailyMetricsRecord(metric_date=d, data_source="garmin_api", hrv_last_night_ms=62.0, rhr_bpm=47))
    repo.upsert_daily_metrics(DailyMetricsRecord(metric_date=d, data_source="legacy_md", hrv_last_night_ms=10.0, rhr_bpm=99))
    rows = repo.get_metrics_window(d, 1)
    assert len(rows) == 1
    assert rows[0]["hrv_last_night_ms"] == 62.0
    assert rows[0]["rhr_bpm"] == 47

    # 64-bitowy garmin_activity_id (> 2^31-1) + idempotentny upsert lapów
    act = ActivityRecord(
        garmin_activity_id=25100648024,
        activity_date=d,
        sport_type="run",
        garmin_type_key="track_running",
        name="Warsaw Track Running",
        distance_m=4420.0,
        duration_sec=1698.0,
        laps=[
            ActivityLapRecord(lap_index=1, lap_kind="work", distance_m=400.0, duration_sec=93.0),
            ActivityLapRecord(lap_index=2, lap_kind="rest", distance_m=100.0, duration_sec=150.0),
        ],
    )
    repo.upsert_activity(act)
    repo.upsert_activity(act)

    acts = repo.get_activities_window(d, 7)
    assert len(acts) == 1
    assert acts[0]["garmin_activity_id"] == 25100648024
    assert len(repo.get_activity_laps(25100648024)) == 2


def test_atomic_telegram_ingestion_and_strength_history(pg_conn: DbConnection) -> None:
    repo = CoachRepository(pg_conn)
    configs = load_all_configs(Path("config"))
    d = dt.date(2026, 12, 18)

    hevy_text = "fbw A\nBench Press (Barbell)\nSet 1: 77.5 kg x 6\nSet 2: 77.5 kg x 6\n"
    session = parse_hevy_workout(hevy_text, d, configs.strength_routines, source_message_id=201)
    assert session is not None

    msgs = [
        TelegramMessageRecord(
            message_id=201,
            update_id=9001,
            message_date=d,
            sent_at=dt.datetime(2026, 12, 18, 19, 0, tzinfo=dt.UTC),
            message_kind="hevy_workout",
            raw_text=hevy_text,
        ),
        TelegramMessageRecord(
            message_id=202,
            update_id=9002,
            message_date=d,
            sent_at=dt.datetime(2026, 12, 18, 19, 5, tzinfo=dt.UTC),
            message_kind="note",
            raw_text="Lekko sztywna łydka po wczorajszym progu",
        ),
    ]
    repo.ingest_telegram_batch(msgs, [session], last_update_id=9002)
    repo.ingest_telegram_batch(msgs, [session], last_update_id=9002)

    assert repo.get_sync_state("telegram_offset") == {"last_update_id": 9002}
    assert repo.get_telegram_notes_for_date(d) == ["Lekko sztywna łydka po wczorajszym progu"]
    latest = repo.get_latest_canonical_strength_sets()
    assert len(latest["Bench Press (Barbell)"]) == 2
    assert latest["Bench Press (Barbell)"][0]["weight_kg"] == 77.5


def test_strength_sets_allows_duplicate_exercise_and_set_number_idempotently(
    pg_conn: DbConnection,
) -> None:
    """Regresja migracji 002: powtórzone (exercise_name, set_number) w jednej sesji + idempotentny upsert."""
    repo = CoachRepository(pg_conn)
    configs = load_all_configs(Path("config"))
    d = dt.date(2026, 10, 16)

    hevy_text = (
        "fbw B\n"
        "Deadlift (Trap bar)\nSet 1: 40 kg x 5\nSet 2: 50 kg x 3\n\n"
        "Deadlift (Trap bar)\nSet 1: 70 kg x 6\nSet 2: 70 kg x 6\n"
    )
    session = parse_hevy_workout(hevy_text, d, configs.strength_routines, source="legacy_md")
    assert session is not None

    sid1 = repo.upsert_strength_session(session)
    sid2 = repo.upsert_strength_session(session)
    assert sid1 == sid2

    stored = repo.get_strength_sets_for_session(sid1)
    assert len(stored) == 4
    assert [s["set_order"] for s in stored] == [1, 2, 3, 4]
    assert [(s["exercise_name"], s["set_number"], s["weight_kg"]) for s in stored] == [
        ("Deadlift (Trap bar)", 1, 40.0),
        ("Deadlift (Trap bar)", 2, 50.0),
        ("Deadlift (Trap bar)", 1, 70.0),
        ("Deadlift (Trap bar)", 2, 70.0),
    ]


def test_plan_revisions_and_backfill_idempotency_and_weekly_summary(pg_conn: DbConnection) -> None:
    repo = CoachRepository(pg_conn)
    configs = load_all_configs(Path("config"))

    # Dwukrotny backfill próbek historycznych -> pełna idempotentność
    sample_dir = Path("trainings_history/2026/12")
    s1 = run_backfill(sample_dir, repo=repo, routines_cfg=configs.strength_routines, dry_run=False)
    s2 = run_backfill(sample_dir, repo=repo, routines_cfg=configs.strength_routines, dry_run=False)
    assert s1.total_files == s2.total_files
    assert s1.failed_count == 0

    weeks = repo.get_weekly_history_summary(dt.date(2026, 12, 19), weeks=2)
    assert len(weeks) == 2
    assert sum(w["run_km"] for w in weeks) > 0

    # Baseline + rewizja planu (idempotentna po content_hash)
    day_date = dt.date(2026, 12, 26)
    repo.save_mesocycle_baseline(
        mesocycle_id="2026-12-21_4w",
        start_date=dt.date(2026, 12, 21),
        end_date=dt.date(2027, 1, 17),
        goal_summary="800m",
        phase_sequence=["build", "build", "peak", "deload"],
        model_name="gemini-3.8-flash",
        rationale="Test rationale",
        days=[
            {
                "workout_date": day_date,
                "week_number": 1,
                "week_phase": "build",
                "type": "strength",
                "title": "FBW A",
                "target": "FBW A",
                "distance_km": 2.0,
                "zone": "Z1",
                "payload": {"type": "strength", "title": "FBW A", "target": "FBW A", "distance_km": 2.0},
                "effective_hash": "basehash",
            }
        ],
    )
    planned = repo.get_planned_day(day_date)
    assert planned is not None
    orig = {"type": "strength", "title": "FBW A", "target": "FBW A", "distance_km": 2.0, "zone": "Z1"}
    mod = {"type": "run", "title": "VO2max", "target": "4x800m", "distance_km": 6.7, "zone": "Z5"}

    assert repo.record_plan_revision(
        planned_day_id=int(planned["id"]),
        workout_date=day_date,
        source="yaml_override",
        original_snapshot=orig,
        modified_snapshot=mod,
        diff_summary="type: strength -> run",
        reason="Przeniesienie z piątku",
        content_hash="rev1hash",
    ) is True
    assert repo.record_plan_revision(
        planned_day_id=int(planned["id"]),
        workout_date=day_date,
        source="yaml_override",
        original_snapshot=orig,
        modified_snapshot=mod,
        diff_summary="type: strength -> run",
        reason="Przeniesienie z piątku",
        content_hash="rev1hash",
    ) is False

    updated = repo.get_planned_day(day_date)
    assert updated is not None
    assert updated["baseline_type"] == "strength"
    assert updated["effective_type"] == "run"
    assert updated["is_modified"] is True
    assert updated["latest_reason"] == "Przeniesienie z piątku"


def test_end_to_end_plan_override_and_daily_idempotency_on_postgres(
    pg_conn: DbConnection, tmp_path: Path
) -> None:
    repo = CoachRepository(pg_conn)
    configs = load_all_configs(Path("config"))
    plan_path = tmp_path / "current_plan.yaml"

    class _StubGarmin:
        def fetch_day(self, target_date: dt.date) -> GarminDayBundle:
            return GarminDayBundle(
                metrics=DailyMetricsRecord(metric_date=target_date, hrv_last_night_ms=60.0, rhr_bpm=48),
                activities=[
                    ActivityRecord(
                        garmin_activity_id=25100649000 + target_date.day,
                        activity_date=target_date,
                        sport_type="run",
                        garmin_type_key="running",
                        name="Warsaw Running",
                        distance_m=6000.0,
                        duration_sec=1800.0,
                        avg_hr=155,
                    )
                ],
            )

    class _StubTelegram:
        def __init__(self) -> None:
            self.sent = 0

        def fetch_messages(
            self,
            last_update_id: int,
            tz: ZoneInfo,
            *,
            routines_cfg: StrengthRoutinesConfig | None = None,
            max_age_hours: int = 36,
        ) -> tuple[list[TelegramMessageRecord], int]:
            return [], last_update_id

        def send_html_document(self, html_bytes: bytes, filename: str, caption: str) -> None:
            self.sent += 1

        def send_alert(self, text: str) -> None:
            return None

    class _StubLLM:
        def __init__(self) -> None:
            self.calls = 0

        def generate_structured[T: BaseModel](
            self, prompt: str, response_schema: type[T], *, model: str | None = None
        ) -> LLMResult[T]:
            self.calls += 1
            if response_schema is MesocyclePlanOutput:
                start = dt.date(2026, 12, 21)
                phases: list[Any] = ["build", "build", "peak", "deload"]
                out: BaseModel = MesocyclePlanOutput(
                    rationale="Mezocykl testowy",
                    weeks=[
                        PlannedWeekSummary(week=i + 1, phase=p, target_run_km=35.0, easy_pct=80, focus="Focus")
                        for i, p in enumerate(phases)
                    ],
                    days=[
                        PlannedDayOutput(
                            date=start + dt.timedelta(days=i),
                            week=(i // 7) + 1,
                            phase=phases[i // 7],
                            type="run",
                            title="Easy Run",
                            target="8 km Z2",
                            distance_km=8.0,
                            zone="Z2",
                        )
                        for i in range(28)
                    ],
                )
            else:
                out = DailyAuditOutput(
                    workout_classification="Easy Run",
                    adherence_status="on_plan",
                    strengths=["Stabilne HR."],
                    issues=[],
                    physiological_context="OK",
                    summary_and_adaptation="OK",
                    muscular_drain="Niski",
                    ans_balance="Stabilny",
                    evening_protocol=EveningProtocol(
                        nutrition_and_hydration="Woda",
                        sleep_hygiene="8h",
                    ),
                    next_day_decision=NextDayDecision(
                        decision="execute_plan",
                        directive="Zgodnie z planem",
                        motor_or_tactical_cue="Luźny krok",
                        physiological_rationale="Pełna gotowość",
                    ),
                )
            return LLMResult(data=cast(T, out), model="test", prompt_tokens=100, output_tokens=50, raw_text="{}")

    llm = _StubLLM()
    tg = _StubTelegram()
    run_plan(
        ref_date=dt.date(2026, 12, 20),
        start_date=dt.date(2026, 12, 21),
        configs=configs,
        plan_path=plan_path,
        repo=repo,
        llm=llm,
        telegram=tg,
    )

    raw = yaml.safe_load(plan_path.read_text(encoding="utf-8"))
    raw["days"][2]["override"] = {"type": "rest", "distance_km": 0.0, "reason": "Test zmęczenia"}
    plan_path.write_text(yaml.safe_dump(raw, sort_keys=False, allow_unicode=True), encoding="utf-8")

    r1 = run_daily(
        audit_date=dt.date(2026, 12, 23),
        configs=configs,
        plan_path=plan_path,
        repo=repo,
        garmin=_StubGarmin(),
        llm=llm,
        telegram=tg,
        tz=ZoneInfo("Europe/Warsaw"),
    )
    r2 = run_daily(
        audit_date=dt.date(2026, 12, 23),
        configs=configs,
        plan_path=plan_path,
        repo=repo,
        garmin=_StubGarmin(),
        llm=llm,
        telegram=tg,
        tz=ZoneInfo("Europe/Warsaw"),
    )
    assert r1.skipped_unchanged is False
    assert r2.skipped_unchanged is True
    assert llm.calls == 2  # 1x plan + 1x daily (drugie daily pominięte)
    assert tg.sent == 2

