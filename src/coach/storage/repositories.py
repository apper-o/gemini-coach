"""Czyste zapytania SQL (psycopg v3) — idempotentny zapis i agregacje okien 7d/28d/42d."""

from __future__ import annotations

import contextlib
import datetime as dt
import logging
from collections.abc import Callable
from typing import Any

import psycopg
from psycopg.types.json import Jsonb

from coach.domain.strength import StrengthSessionRecord
from coach.domain.telemetry import (
    ActivityRecord,
    DailyMetricsRecord,
    LegacyReportRecord,
    TelegramMessageRecord,
)
from coach.storage.database import DbConnection

logger = logging.getLogger(__name__)


class CoachRepository:
    """Płaski dostęp do tabel PostgreSQL bez ciężkiego ORM."""

    def __init__(
        self,
        conn: DbConnection,
        *,
        reconnect: Callable[[], DbConnection] | None = None,
    ) -> None:
        self._conn = conn
        self._reconnect = reconnect
        self._reconnected_conn: DbConnection | None = None

    def ensure_connection(self) -> None:
        """Wznawia zerwaną sesję PostgreSQL (np. po długim wywołaniu Gemini i uśpieniu Neon)."""
        if self._reconnect is None:
            return
        try:
            if not self._conn.closed:
                with self._conn.cursor() as cur:
                    cur.execute("SELECT 1")
                return
        except psycopg.Error as exc:
            logger.warning("Połączenie PostgreSQL przerwane (%s) — wznawiam przed zapisem.", exc)
        else:
            logger.warning("Połączenie PostgreSQL zamknięte — wznawiam przed zapisem.")

        with contextlib.suppress(Exception):
            self._conn.close()
        new_conn = self._reconnect()
        self._conn = new_conn
        self._reconnected_conn = new_conn

    def close(self) -> None:
        """Zamyka ewentualne połączenie wznowione wewnętrznie przez repozytorium."""
        if self._reconnected_conn is not None:
            with contextlib.suppress(Exception):
                self._reconnected_conn.close()
            self._reconnected_conn = None

    # ------------------------------------------------------------------
    # TELEMETRIA GARMIN (IDEMPOTENTNE UPSERTY)
    # ------------------------------------------------------------------

    def upsert_daily_metrics(self, record: DailyMetricsRecord) -> None:
        """Zapisuje metryki dnia. Dane z `garmin_api` nigdy nie są nadpisywane przez `legacy_md`."""
        with self._conn.transaction(), self._conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO daily_metrics (
                    metric_date, data_source,
                    hrv_last_night_ms, hrv_weekly_avg_ms, hrv_baseline_low_ms,
                    hrv_baseline_high_ms, hrv_status,
                    rhr_bpm, rhr_7d_avg_bpm,
                    sleep_score, sleep_total_sec, sleep_deep_sec,
                    sleep_rem_sec, sleep_light_sec, sleep_avg_stress,
                    bb_morning, bb_evening, bb_drain,
                    steps, active_kcal, avg_stress, max_stress, synced_at
                )
                VALUES (
                    %(metric_date)s, %(data_source)s,
                    %(hrv_last_night_ms)s, %(hrv_weekly_avg_ms)s, %(hrv_baseline_low_ms)s,
                    %(hrv_baseline_high_ms)s, %(hrv_status)s,
                    %(rhr_bpm)s, %(rhr_7d_avg_bpm)s,
                    %(sleep_score)s, %(sleep_total_sec)s, %(sleep_deep_sec)s,
                    %(sleep_rem_sec)s, %(sleep_light_sec)s, %(sleep_avg_stress)s,
                    %(bb_morning)s, %(bb_evening)s, %(bb_drain)s,
                    %(steps)s, %(active_kcal)s, %(avg_stress)s, %(max_stress)s, NOW()
                )
                ON CONFLICT (metric_date) DO UPDATE SET
                    data_source = EXCLUDED.data_source,
                    hrv_last_night_ms = COALESCE(EXCLUDED.hrv_last_night_ms, daily_metrics.hrv_last_night_ms),
                    hrv_weekly_avg_ms = COALESCE(EXCLUDED.hrv_weekly_avg_ms, daily_metrics.hrv_weekly_avg_ms),
                    hrv_baseline_low_ms = COALESCE(EXCLUDED.hrv_baseline_low_ms, daily_metrics.hrv_baseline_low_ms),
                    hrv_baseline_high_ms = COALESCE(EXCLUDED.hrv_baseline_high_ms, daily_metrics.hrv_baseline_high_ms),
                    hrv_status = COALESCE(EXCLUDED.hrv_status, daily_metrics.hrv_status),
                    rhr_bpm = COALESCE(EXCLUDED.rhr_bpm, daily_metrics.rhr_bpm),
                    rhr_7d_avg_bpm = COALESCE(EXCLUDED.rhr_7d_avg_bpm, daily_metrics.rhr_7d_avg_bpm),
                    sleep_score = COALESCE(EXCLUDED.sleep_score, daily_metrics.sleep_score),
                    sleep_total_sec = COALESCE(EXCLUDED.sleep_total_sec, daily_metrics.sleep_total_sec),
                    sleep_deep_sec = COALESCE(EXCLUDED.sleep_deep_sec, daily_metrics.sleep_deep_sec),
                    sleep_rem_sec = COALESCE(EXCLUDED.sleep_rem_sec, daily_metrics.sleep_rem_sec),
                    sleep_light_sec = COALESCE(EXCLUDED.sleep_light_sec, daily_metrics.sleep_light_sec),
                    sleep_avg_stress = COALESCE(EXCLUDED.sleep_avg_stress, daily_metrics.sleep_avg_stress),
                    bb_morning = COALESCE(EXCLUDED.bb_morning, daily_metrics.bb_morning),
                    bb_evening = COALESCE(EXCLUDED.bb_evening, daily_metrics.bb_evening),
                    bb_drain = COALESCE(EXCLUDED.bb_drain, daily_metrics.bb_drain),
                    steps = COALESCE(EXCLUDED.steps, daily_metrics.steps),
                    active_kcal = COALESCE(EXCLUDED.active_kcal, daily_metrics.active_kcal),
                    avg_stress = COALESCE(EXCLUDED.avg_stress, daily_metrics.avg_stress),
                    max_stress = COALESCE(EXCLUDED.max_stress, daily_metrics.max_stress),
                    synced_at = NOW()
                WHERE daily_metrics.data_source != 'garmin_api'
                   OR EXCLUDED.data_source = 'garmin_api'
                """,
                record.model_dump(),
            )

    def upsert_activity(self, activity: ActivityRecord) -> None:
        """Idempotentnie zapisuje aktywność i jej lapy w jednej transakcji."""
        params = activity.model_dump(exclude={"laps"})
        with self._conn.transaction(), self._conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO activities (
                    garmin_activity_id, activity_date, start_time_local,
                    sport_type, garmin_type_key, name,
                    distance_m, duration_sec, avg_speed_mps, gap_speed_mps,
                    avg_hr, max_hr, avg_cadence, max_cadence,
                    avg_stride_len_m, avg_gct_ms, avg_vo_cm, avg_vr_pct,
                    avg_power_w, elevation_gain_m, elevation_loss_m,
                    aerobic_te, anaerobic_te, te_label,
                    training_load, vo2max, avg_swolf, pool_length_m,
                    weather_temp_c, weather_feels_like_c, weather_wind_kmh,
                    weather_humidity_pct, weather_condition, synced_at
                )
                VALUES (
                    %(garmin_activity_id)s, %(activity_date)s, %(start_time_local)s,
                    %(sport_type)s, %(garmin_type_key)s, %(name)s,
                    %(distance_m)s, %(duration_sec)s, %(avg_speed_mps)s, %(gap_speed_mps)s,
                    %(avg_hr)s, %(max_hr)s, %(avg_cadence)s, %(max_cadence)s,
                    %(avg_stride_len_m)s, %(avg_gct_ms)s, %(avg_vo_cm)s, %(avg_vr_pct)s,
                    %(avg_power_w)s, %(elevation_gain_m)s, %(elevation_loss_m)s,
                    %(aerobic_te)s, %(anaerobic_te)s, %(te_label)s,
                    %(training_load)s, %(vo2max)s, %(avg_swolf)s, %(pool_length_m)s,
                    %(weather_temp_c)s, %(weather_feels_like_c)s, %(weather_wind_kmh)s,
                    %(weather_humidity_pct)s, %(weather_condition)s, NOW()
                )
                ON CONFLICT (garmin_activity_id) DO UPDATE SET
                    activity_date = EXCLUDED.activity_date,
                    start_time_local = EXCLUDED.start_time_local,
                    sport_type = EXCLUDED.sport_type,
                    garmin_type_key = EXCLUDED.garmin_type_key,
                    name = EXCLUDED.name,
                    distance_m = EXCLUDED.distance_m,
                    duration_sec = EXCLUDED.duration_sec,
                    avg_speed_mps = EXCLUDED.avg_speed_mps,
                    gap_speed_mps = EXCLUDED.gap_speed_mps,
                    avg_hr = EXCLUDED.avg_hr,
                    max_hr = EXCLUDED.max_hr,
                    avg_cadence = EXCLUDED.avg_cadence,
                    max_cadence = EXCLUDED.max_cadence,
                    avg_stride_len_m = EXCLUDED.avg_stride_len_m,
                    avg_gct_ms = EXCLUDED.avg_gct_ms,
                    avg_vo_cm = EXCLUDED.avg_vo_cm,
                    avg_vr_pct = EXCLUDED.avg_vr_pct,
                    avg_power_w = EXCLUDED.avg_power_w,
                    elevation_gain_m = EXCLUDED.elevation_gain_m,
                    elevation_loss_m = EXCLUDED.elevation_loss_m,
                    aerobic_te = EXCLUDED.aerobic_te,
                    anaerobic_te = EXCLUDED.anaerobic_te,
                    te_label = EXCLUDED.te_label,
                    training_load = EXCLUDED.training_load,
                    vo2max = EXCLUDED.vo2max,
                    avg_swolf = EXCLUDED.avg_swolf,
                    pool_length_m = EXCLUDED.pool_length_m,
                    weather_temp_c = EXCLUDED.weather_temp_c,
                    weather_feels_like_c = EXCLUDED.weather_feels_like_c,
                    weather_wind_kmh = EXCLUDED.weather_wind_kmh,
                    weather_humidity_pct = EXCLUDED.weather_humidity_pct,
                    weather_condition = EXCLUDED.weather_condition,
                    synced_at = NOW()
                """,
                params,
            )

            if activity.laps:
                cur.execute(
                    "DELETE FROM activity_laps WHERE garmin_activity_id = %s",
                    (activity.garmin_activity_id,),
                )
                for lap in activity.laps:
                    lap_params = {
                        "garmin_activity_id": activity.garmin_activity_id,
                        **lap.model_dump(),
                    }
                    cur.execute(
                        """
                        INSERT INTO activity_laps (
                            garmin_activity_id, lap_index, lap_kind,
                            distance_m, duration_sec, avg_speed_mps, gap_speed_mps,
                            avg_hr, max_hr, avg_cadence, stride_len_m,
                            gct_ms, vo_cm, vr_pct, avg_power_w,
                            elev_gain_m, elev_loss_m
                        )
                        VALUES (
                            %(garmin_activity_id)s, %(lap_index)s, %(lap_kind)s,
                            %(distance_m)s, %(duration_sec)s, %(avg_speed_mps)s, %(gap_speed_mps)s,
                            %(avg_hr)s, %(max_hr)s, %(avg_cadence)s, %(stride_len_m)s,
                            %(gct_ms)s, %(vo_cm)s, %(vr_pct)s, %(avg_power_w)s,
                            %(elev_gain_m)s, %(elev_loss_m)s
                        )
                        """,
                        lap_params,
                    )

    # ------------------------------------------------------------------
    # TELEGRAM + TRENING SIŁOWY (ATOMOWY ZAPIS Z OFFSETEM)
    # ------------------------------------------------------------------

    def _upsert_strength_session_cur(
        self, cur: Any, session: StrengthSessionRecord
    ) -> int:
        cur.execute(
            """
            INSERT INTO strength_sessions (
                session_date, routine_key, muscle_groups, source,
                source_message_id, total_tonnage_kg, total_sets, raw_text
            )
            VALUES (
                %(session_date)s, %(routine_key)s, %(muscle_groups)s, %(source)s,
                %(source_message_id)s, %(total_tonnage_kg)s, %(total_sets)s, %(raw_text)s
            )
            ON CONFLICT (session_date, routine_key, source_message_id) DO UPDATE SET
                muscle_groups = EXCLUDED.muscle_groups,
                total_tonnage_kg = EXCLUDED.total_tonnage_kg,
                total_sets = EXCLUDED.total_sets,
                raw_text = EXCLUDED.raw_text
            RETURNING id
            """,
            session.model_dump(exclude={"sets"}),
        )
        row = cur.fetchone()
        session_id = int(row["id"])

        cur.execute("DELETE FROM strength_sets WHERE session_id = %s", (session_id,))
        for set_order, s in enumerate(session.sets, 1):
            cur.execute(
                """
                INSERT INTO strength_sets (
                    session_id, exercise_name, canonical_name, set_number,
                    set_order, weight_kg, is_bodyweight, reps, duration_sec
                )
                VALUES (
                    %(session_id)s, %(exercise_name)s, %(canonical_name)s, %(set_number)s,
                    %(set_order)s, %(weight_kg)s, %(is_bodyweight)s, %(reps)s, %(duration_sec)s
                )
                """,
                {"session_id": session_id, "set_order": set_order, **s.model_dump()},
            )
        return session_id

    def upsert_strength_session(self, session: StrengthSessionRecord) -> int:
        """Zapisuje pojedynczą sesję siłową (np. z backfill) wraz z seriami."""
        with self._conn.transaction(), self._conn.cursor() as cur:
            return self._upsert_strength_session_cur(cur, session)

    def ingest_telegram_batch(
        self,
        messages: list[TelegramMessageRecord],
        strength_sessions: list[StrengthSessionRecord],
        *,
        last_update_id: int,
    ) -> None:
        """
        Atomowo zapisuje odebrane wiadomości (Hevy + NOTE), sesje siłowe oraz offset Telegrama.
        Chroni przed utratą danych, gdyby kolejny krok (Garmin/Gemini) zakończył się błędem.
        """
        with self._conn.transaction(), self._conn.cursor() as cur:
            for msg in messages:
                cur.execute(
                    """
                    INSERT INTO telegram_messages (
                        message_id, update_id, message_date, sent_at, message_kind, raw_text
                    )
                    VALUES (
                        %(message_id)s, %(update_id)s, %(message_date)s,
                        %(sent_at)s, %(message_kind)s, %(raw_text)s
                    )
                    ON CONFLICT (message_id) DO NOTHING
                    """,
                    msg.model_dump(),
                )

            for session in strength_sessions:
                self._upsert_strength_session_cur(cur, session)

            cur.execute(
                """
                INSERT INTO sync_state (key, value, updated_at)
                VALUES ('telegram_offset', %s, NOW())
                ON CONFLICT (key) DO UPDATE SET
                    value = EXCLUDED.value,
                    updated_at = NOW()
                """,
                (Jsonb({"last_update_id": last_update_id}),),
            )

    def get_sync_state(self, key: str) -> dict[str, Any] | None:
        with self._conn.cursor() as cur:
            cur.execute("SELECT value FROM sync_state WHERE key = %s", (key,))
            row = cur.fetchone()
            return dict(row["value"]) if row and isinstance(row["value"], dict) else None

    def set_sync_state(self, key: str, value: dict[str, Any]) -> None:
        with self._conn.transaction(), self._conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO sync_state (key, value, updated_at)
                VALUES (%s, %s, NOW())
                ON CONFLICT (key) DO UPDATE SET
                    value = EXCLUDED.value,
                    updated_at = NOW()
                """,
                (key, Jsonb(value)),
            )

    # ------------------------------------------------------------------
    # BACKFILL ARCHIWUM LEGACY (.md)
    # ------------------------------------------------------------------

    def upsert_legacy_report(self, report: LegacyReportRecord) -> None:
        """Bezstratny, idempotentny zapis historycznego raportu .md z ostrzeżeniami parsera."""
        with self._conn.transaction(), self._conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO legacy_reports (
                    report_date, source_path, day_type, run_distance_km, run_sessions,
                    had_strength, swim_distance_m, coach_decision,
                    parse_status, parse_warnings, raw_markdown, imported_at
                )
                VALUES (
                    %(report_date)s, %(source_path)s, %(day_type)s, %(run_distance_km)s,
                    %(run_sessions)s, %(had_strength)s, %(swim_distance_m)s, %(coach_decision)s,
                    %(parse_status)s, %(parse_warnings)s, %(raw_markdown)s, NOW()
                )
                ON CONFLICT (report_date) DO UPDATE SET
                    source_path = EXCLUDED.source_path,
                    day_type = EXCLUDED.day_type,
                    run_distance_km = EXCLUDED.run_distance_km,
                    run_sessions = EXCLUDED.run_sessions,
                    had_strength = EXCLUDED.had_strength,
                    swim_distance_m = EXCLUDED.swim_distance_m,
                    coach_decision = EXCLUDED.coach_decision,
                    parse_status = EXCLUDED.parse_status,
                    parse_warnings = EXCLUDED.parse_warnings,
                    raw_markdown = EXCLUDED.raw_markdown,
                    imported_at = NOW()
                """,
                {
                    **report.model_dump(exclude={"parse_warnings"}),
                    "parse_warnings": Jsonb(report.parse_warnings),
                },
            )

    # ------------------------------------------------------------------
    # PLANY 4-TYGODNIOWE, REWIZJE I AUDYTY DZIENNE
    # ------------------------------------------------------------------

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
        """Zapisuje nowy mezocykl i jego niemodyfikowalny baseline (poprzedni oznacza jako archived)."""
        self.ensure_connection()
        with self._conn.transaction(), self._conn.cursor() as cur:
            cur.execute(
                "UPDATE mesocycles SET status = 'archived' WHERE status = 'active' AND id != %s",
                (mesocycle_id,),
            )
            cur.execute(
                """
                INSERT INTO mesocycles (
                    id, start_date, end_date, goal_summary,
                    phase_sequence, status, model_name, rationale
                )
                VALUES (%s, %s, %s, %s, %s, 'active', %s, %s)
                ON CONFLICT (id) DO UPDATE SET
                    status = 'active',
                    goal_summary = EXCLUDED.goal_summary,
                    phase_sequence = EXCLUDED.phase_sequence,
                    model_name = EXCLUDED.model_name,
                    rationale = EXCLUDED.rationale
                """,
                (
                    mesocycle_id,
                    start_date,
                    end_date,
                    goal_summary,
                    Jsonb(phase_sequence),
                    model_name,
                    rationale,
                ),
            )
            for day in days:
                cur.execute(
                    """
                    INSERT INTO planned_days (
                        mesocycle_id, workout_date, week_number, week_phase,
                        baseline_type, baseline_title, baseline_target,
                        baseline_distance_km, baseline_intensity_zone, baseline_payload,
                        effective_type, effective_title, effective_target,
                        effective_distance_km, effective_intensity_zone, effective_payload,
                        is_modified, latest_reason, effective_hash, updated_at
                    )
                    VALUES (
                        %(mesocycle_id)s, %(workout_date)s, %(week_number)s, %(week_phase)s,
                        %(type)s, %(title)s, %(target)s,
                        %(distance_km)s, %(zone)s, %(payload)s,
                        %(type)s, %(title)s, %(target)s,
                        %(distance_km)s, %(zone)s, %(payload)s,
                        FALSE, NULL, %(effective_hash)s, NOW()
                    )
                    ON CONFLICT (workout_date) DO UPDATE SET
                        mesocycle_id = EXCLUDED.mesocycle_id,
                        week_number = EXCLUDED.week_number,
                        week_phase = EXCLUDED.week_phase,
                        baseline_type = EXCLUDED.baseline_type,
                        baseline_title = EXCLUDED.baseline_title,
                        baseline_target = EXCLUDED.baseline_target,
                        baseline_distance_km = EXCLUDED.baseline_distance_km,
                        baseline_intensity_zone = EXCLUDED.baseline_intensity_zone,
                        baseline_payload = EXCLUDED.baseline_payload,
                        effective_type = EXCLUDED.effective_type,
                        effective_title = EXCLUDED.effective_title,
                        effective_target = EXCLUDED.effective_target,
                        effective_distance_km = EXCLUDED.effective_distance_km,
                        effective_intensity_zone = EXCLUDED.effective_intensity_zone,
                        effective_payload = EXCLUDED.effective_payload,
                        is_modified = FALSE,
                        latest_reason = NULL,
                        effective_hash = EXCLUDED.effective_hash,
                        updated_at = NOW()
                    """,
                    {
                        "mesocycle_id": mesocycle_id,
                        "workout_date": day["workout_date"],
                        "week_number": day["week_number"],
                        "week_phase": day["week_phase"],
                        "type": day["type"],
                        "title": day["title"],
                        "target": day["target"],
                        "distance_km": day["distance_km"],
                        "zone": day.get("zone"),
                        "payload": Jsonb(day["payload"]),
                        "effective_hash": day["effective_hash"],
                    },
                )

    def get_planned_day(self, workout_date: dt.date) -> dict[str, Any] | None:
        with self._conn.cursor() as cur:
            cur.execute("SELECT * FROM planned_days WHERE workout_date = %s", (workout_date,))
            return cur.fetchone()

    def record_plan_revision(
        self,
        *,
        planned_day_id: int,
        workout_date: dt.date,
        source: str,
        original_snapshot: dict[str, Any],
        modified_snapshot: dict[str, Any],
        diff_summary: str,
        reason: str | None,
        content_hash: str,
    ) -> bool:
        """
        Dopisuje niemodyfikowalny wpis rewizji i aktualizuje pola `effective_*` w `planned_days`.
        Idempotentne po `(planned_day_id, content_hash)` — zwraca True tylko dla nowej rewizji.
        """
        with self._conn.transaction(), self._conn.cursor() as cur:
            cur.execute(
                """
                SELECT COALESCE(MAX(revision_no), 0) AS max_rev
                FROM plan_revisions
                WHERE planned_day_id = %s
                """,
                (planned_day_id,),
            )
            max_rev = int((cur.fetchone() or {"max_rev": 0})["max_rev"])

            cur.execute(
                """
                INSERT INTO plan_revisions (
                    planned_day_id, workout_date, revision_no, source,
                    original_snapshot, modified_snapshot, diff_summary,
                    reason, content_hash
                )
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
                ON CONFLICT (planned_day_id, content_hash) DO NOTHING
                RETURNING id
                """,
                (
                    planned_day_id,
                    workout_date,
                    max_rev + 1,
                    source,
                    Jsonb(original_snapshot),
                    Jsonb(modified_snapshot),
                    diff_summary,
                    reason,
                    content_hash,
                ),
            )
            inserted = cur.fetchone() is not None

            cur.execute(
                """
                UPDATE planned_days SET
                    effective_type = %(type)s,
                    effective_title = %(title)s,
                    effective_target = %(target)s,
                    effective_distance_km = %(distance_km)s,
                    effective_intensity_zone = %(zone)s,
                    effective_payload = %(payload)s,
                    is_modified = TRUE,
                    latest_reason = %(reason)s,
                    effective_hash = %(content_hash)s,
                    updated_at = NOW()
                WHERE id = %(planned_day_id)s
                """,
                {
                    "planned_day_id": planned_day_id,
                    "type": modified_snapshot["type"],
                    "title": modified_snapshot["title"],
                    "target": modified_snapshot["target"],
                    "distance_km": modified_snapshot["distance_km"],
                    "zone": modified_snapshot.get("zone"),
                    "payload": Jsonb(modified_snapshot),
                    "reason": reason,
                    "content_hash": content_hash,
                },
            )
            return inserted

    def get_daily_audit(self, audit_date: dt.date) -> dict[str, Any] | None:
        with self._conn.cursor() as cur:
            cur.execute("SELECT * FROM daily_audits WHERE audit_date = %s", (audit_date,))
            return cur.fetchone()

    def upsert_daily_audit(
        self,
        *,
        audit_date: dt.date,
        mesocycle_id: str | None,
        input_fingerprint: str,
        model_name: str,
        prompt_tokens: int | None,
        output_tokens: int | None,
        adherence_status: str,
        override_justified: bool | None,
        readiness_decision: str,
        tomorrow_directive: str,
        user_note: str | None,
        audit_payload: dict[str, Any],
        mark_telegram_sent: bool = False,
    ) -> None:
        self.ensure_connection()
        with self._conn.transaction(), self._conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO daily_audits (
                    audit_date, mesocycle_id, input_fingerprint, model_name,
                    prompt_tokens, output_tokens, adherence_status, override_justified,
                    readiness_decision, tomorrow_directive, user_note, audit_payload,
                    telegram_sent_at, updated_at
                )
                VALUES (
                    %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s,
                    CASE WHEN %s THEN NOW() ELSE NULL END, NOW()
                )
                ON CONFLICT (audit_date) DO UPDATE SET
                    mesocycle_id = EXCLUDED.mesocycle_id,
                    input_fingerprint = EXCLUDED.input_fingerprint,
                    model_name = EXCLUDED.model_name,
                    prompt_tokens = EXCLUDED.prompt_tokens,
                    output_tokens = EXCLUDED.output_tokens,
                    adherence_status = EXCLUDED.adherence_status,
                    override_justified = EXCLUDED.override_justified,
                    readiness_decision = EXCLUDED.readiness_decision,
                    tomorrow_directive = EXCLUDED.tomorrow_directive,
                    user_note = EXCLUDED.user_note,
                    audit_payload = EXCLUDED.audit_payload,
                    telegram_sent_at = COALESCE(EXCLUDED.telegram_sent_at, daily_audits.telegram_sent_at),
                    updated_at = NOW()
                """,
                (
                    audit_date,
                    mesocycle_id,
                    input_fingerprint,
                    model_name,
                    prompt_tokens,
                    output_tokens,
                    adherence_status,
                    override_justified,
                    readiness_decision,
                    tomorrow_directive,
                    user_note,
                    Jsonb(audit_payload),
                    mark_telegram_sent,
                ),
            )

    # ------------------------------------------------------------------
    # ODCZYTY OKIEN HISTORYCZNYCH (7d / 28d / 42d)
    # ------------------------------------------------------------------

    def get_metrics_window(self, end_date: dt.date, days: int) -> list[dict[str, Any]]:
        start_date = end_date - dt.timedelta(days=days - 1)
        with self._conn.cursor() as cur:
            cur.execute(
                """
                SELECT * FROM daily_metrics
                WHERE metric_date BETWEEN %s AND %s
                ORDER BY metric_date ASC
                """,
                (start_date, end_date),
            )
            return list(cur.fetchall())

    def get_activities_window(self, end_date: dt.date, days: int) -> list[dict[str, Any]]:
        start_date = end_date - dt.timedelta(days=days - 1)
        with self._conn.cursor() as cur:
            cur.execute(
                """
                SELECT * FROM activities
                WHERE activity_date BETWEEN %s AND %s
                ORDER BY activity_date ASC, start_time_local ASC NULLS LAST
                """,
                (start_date, end_date),
            )
            return list(cur.fetchall())

    def get_activity_laps(self, garmin_activity_id: int) -> list[dict[str, Any]]:
        with self._conn.cursor() as cur:
            cur.execute(
                """
                SELECT * FROM activity_laps
                WHERE garmin_activity_id = %s
                ORDER BY lap_index ASC
                """,
                (garmin_activity_id,),
            )
            return list(cur.fetchall())

    def get_telegram_notes_for_date(self, target_date: dt.date) -> list[str]:
        with self._conn.cursor() as cur:
            cur.execute(
                """
                SELECT raw_text FROM telegram_messages
                WHERE message_date = %s AND message_kind = 'note'
                ORDER BY sent_at ASC
                """,
                (target_date,),
            )
            return [str(row["raw_text"]) for row in cur.fetchall()]

    def get_recent_telegram_notes(self, end_date: dt.date, days: int = 14) -> list[str]:
        start_date = end_date - dt.timedelta(days=days - 1)
        with self._conn.cursor() as cur:
            cur.execute(
                """
                SELECT message_date, raw_text FROM telegram_messages
                WHERE message_date BETWEEN %s AND %s AND message_kind = 'note'
                ORDER BY sent_at ASC
                """,
                (start_date, end_date),
            )
            return [f"{row['message_date'].isoformat()}: {row['raw_text']}" for row in cur.fetchall()]

    def get_strength_sets_for_session(self, session_id: int) -> list[dict[str, Any]]:
        with self._conn.cursor() as cur:
            cur.execute(
                """
                SELECT exercise_name, canonical_name, set_number, set_order, weight_kg, is_bodyweight, reps, duration_sec
                FROM strength_sets
                WHERE session_id = %s
                ORDER BY set_order ASC, id ASC
                """,
                (session_id,),
            )
            return [dict(row) for row in cur.fetchall()]

    def get_strength_sessions_window(self, end_date: dt.date, days: int) -> list[dict[str, Any]]:
        start_date = end_date - dt.timedelta(days=days - 1)
        with self._conn.cursor() as cur:
            cur.execute(
                """
                SELECT * FROM strength_sessions
                WHERE session_date BETWEEN %s AND %s
                ORDER BY session_date ASC, id ASC
                """,
                (start_date, end_date),
            )
            return list(cur.fetchall())

    def get_latest_canonical_strength_sets(self) -> dict[str, list[dict[str, Any]]]:
        """Zwraca ostatnie wykonane serie dla każdego kanonicznego ćwiczenia (do trybu `plan`)."""
        with self._conn.cursor() as cur:
            cur.execute(
                """
                WITH latest_session_per_exercise AS (
                    SELECT DISTINCT ON (st.canonical_name)
                        st.canonical_name,
                        st.session_id
                    FROM strength_sets st
                    JOIN strength_sessions ss ON ss.id = st.session_id
                    WHERE st.canonical_name IS NOT NULL
                    ORDER BY st.canonical_name, ss.session_date DESC, st.session_id DESC
                )
                SELECT
                    st.canonical_name,
                    st.set_number,
                    st.weight_kg,
                    st.is_bodyweight,
                    st.reps,
                    st.duration_sec
                FROM strength_sets st
                JOIN latest_session_per_exercise ls
                  ON ls.canonical_name = st.canonical_name
                 AND ls.session_id = st.session_id
                ORDER BY st.canonical_name ASC, st.set_order ASC, st.set_number ASC, st.id ASC
                """
            )
            grouped: dict[str, list[dict[str, Any]]] = {}
            for row in cur.fetchall():
                name = str(row["canonical_name"])
                grouped.setdefault(name, []).append(dict(row))
            return grouped

    def get_weekly_history_summary(self, end_date: dt.date, weeks: int = 6) -> list[dict[str, Any]]:
        """
        Agreguje ostatnie N tygodni (kilometraż, sesje, HRV, RHR), łącząc natywne `activities`
        z historycznym `legacy_reports` tam, gdzie dany dzień nie był jeszcze pobierany z Garmin API.
        """
        start_date = end_date - dt.timedelta(days=weeks * 7 - 1)
        with self._conn.cursor() as cur:
            cur.execute(
                """
                WITH days AS (
                    SELECT generate_series(%s::date, %s::date, interval '1 day')::date AS d
                ),
                live_run AS (
                    SELECT
                        activity_date AS d,
                        SUM(distance_m) / 1000.0 AS run_km,
                        COUNT(*) AS run_sessions
                    FROM activities
                    WHERE sport_type = 'run' AND activity_date BETWEEN %s AND %s
                    GROUP BY activity_date
                ),
                live_swim AS (
                    SELECT
                        activity_date AS d,
                        SUM(distance_m)::int AS swim_m
                    FROM activities
                    WHERE sport_type = 'swim' AND activity_date BETWEEN %s AND %s
                    GROUP BY activity_date
                ),
                str_days AS (
                    SELECT session_date AS d, COUNT(*) AS str_sessions
                    FROM strength_sessions
                    WHERE session_date BETWEEN %s AND %s
                    GROUP BY session_date
                ),
                daily_combined AS (
                    SELECT
                        days.d,
                        ((days.d - %s::date) / 7) AS week_idx,
                        COALESCE(lr.run_km, leg.run_distance_km, 0.0) AS run_km,
                        COALESCE(lr.run_sessions, leg.run_sessions, 0) AS run_sessions,
                        COALESCE(ls.swim_m, leg.swim_distance_m, 0) AS swim_m,
                        CASE
                            WHEN COALESCE(sd.str_sessions, 0) > 0 THEN sd.str_sessions
                            WHEN COALESCE(leg.had_strength, FALSE) THEN 1
                            ELSE 0
                        END AS strength_sessions,
                        dm.hrv_last_night_ms,
                        dm.rhr_bpm
                    FROM days
                    LEFT JOIN live_run lr ON lr.d = days.d
                    LEFT JOIN live_swim ls ON ls.d = days.d
                    LEFT JOIN str_days sd ON sd.d = days.d
                    LEFT JOIN legacy_reports leg ON leg.report_date = days.d
                    LEFT JOIN daily_metrics dm ON dm.metric_date = days.d
                )
                SELECT
                    MIN(d) AS week_start,
                    ROUND(SUM(run_km)::numeric, 2)::double precision AS run_km,
                    SUM(run_sessions)::int AS run_sessions,
                    SUM(strength_sessions)::int AS strength_sessions,
                    SUM(swim_m)::int AS swim_m,
                    ROUND(AVG(hrv_last_night_ms)::numeric, 1)::double precision AS avg_hrv_ms,
                    ROUND(AVG(rhr_bpm)::numeric, 1)::double precision AS avg_rhr_bpm
                FROM daily_combined
                GROUP BY week_idx
                ORDER BY week_idx ASC
                """,
                (
                    start_date,
                    end_date,
                    start_date,
                    end_date,
                    start_date,
                    end_date,
                    start_date,
                    end_date,
                    start_date,
                ),
            )
            return [dict(row) for row in cur.fetchall()]
