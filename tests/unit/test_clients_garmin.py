"""Testy jednostkowe klienta Garmin Connect (100% offline, bez zapytań sieciowych)."""

from __future__ import annotations

import base64
import datetime as dt
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any, cast

import pytest
from cryptography.fernet import Fernet
from garminconnect import (
    GarminConnectAuthenticationError,
    GarminConnectConnectionError,
)

from coach.clients.garmin import GarminClient, parse_garmin_activity, parse_garmin_metrics
from coach.exceptions import ExternalServiceError
from coach.storage.database import DbConnection
from coach.storage.token_store import PostgresTokenStore


class _FakeTokenCursor:
    def __init__(self, rows: dict[str, dict[str, Any]]) -> None:
        self._rows = rows
        self._res: dict[str, Any] | None = None

    def __enter__(self) -> _FakeTokenCursor:
        return self

    def __exit__(self, *args: object) -> None:
        return None

    def execute(self, sql: str, params: tuple[Any, ...] = ()) -> None:
        norm = " ".join(sql.split()).upper()
        if norm.startswith("SELECT"):
            self._res = self._rows.get(str(params[0]))
        elif norm.startswith("INSERT INTO OAUTH_TOKENS"):
            p, enc, fp, bh = params
            self._rows[str(p)] = {
                "encrypted_payload": enc,
                "token_fingerprint": fp,
                "bootstrap_source_hash": bh,
            }

    def fetchone(self) -> dict[str, Any] | None:
        return self._res


class _FakeConn:
    def __init__(self) -> None:
        self.rows: dict[str, dict[str, Any]] = {}

    def cursor(self) -> _FakeTokenCursor:
        return _FakeTokenCursor(self.rows)

    @contextmanager
    def transaction(self) -> Iterator[None]:
        yield


class _FakeGarminInner:
    def __init__(self, refreshed_json: str) -> None:
        self._refreshed_json = refreshed_json
        self.skip_strategies: set[str] = set()

    def dump(self, token_dir: str) -> None:
        (Path(token_dir) / "garmin_tokens.json").write_text(self._refreshed_json, encoding="utf-8")


class _FakeGarminSDK:
    def __init__(
        self,
        email: str | None,
        password: str | None,
        *,
        fail_summary_once: bool = False,
        auth_error: bool = False,
    ) -> None:
        self.email = email
        self.password = password
        self.fail_summary_once = fail_summary_once
        self.auth_error = auth_error
        self.summary_calls = 0
        self.logged_in_dir: str | None = None
        self.client = _FakeGarminInner('{"di_token": "refreshed_tok"}')

    def login(self, tokenstore: str) -> None:
        if self.auth_error:
            raise GarminConnectAuthenticationError("401 Unauthorized")
        self.logged_in_dir = tokenstore

    def get_user_summary(self, date_str: str) -> dict[str, Any]:
        self.summary_calls += 1
        if self.fail_summary_once and self.summary_calls == 1:
            raise GarminConnectConnectionError("503 temporary")
        return {"restingHeartRate": 48, "lastSevenDaysAvgRestingHeartRate": 50, "totalSteps": 11200, "activeKilocalories": 740}

    def get_activities_by_date(self, start: str, end: str) -> list[dict[str, Any]]:
        return [
            {
                "activityId": 25100648024,
                "activityName": "Warsaw Track Running",
                "activityType": {"typeKey": "track_running"},
                "startTimeLocal": f"{start} 14:10:00",
                "distance": 4420.0,
                "duration": 1698.0,
                "averageSpeed": 2.603,
                "averageHR": 152,
                "maxHR": 188,
            }
        ]

    def get_sleep_data(self, date_str: str) -> dict[str, Any]:
        return {
            "dailySleepDTO": {
                "sleepTimeSeconds": 27000,
                "deepSleepSeconds": 5400,
                "remSleepSeconds": 4800,
                "avgSleepStress": 14,
                "sleepScores": {"overall": {"value": 84}},
            }
        }

    def get_hrv_data(self, date_str: str) -> dict[str, Any]:
        return {"hrvSummary": {"lastNightAvg": 61, "weeklyAvg": 57, "status": "BALANCED", "baseline": {"balancedLow": 46, "balancedUpper": 58}}}

    def get_stress_data(self, date_str: str) -> dict[str, Any]:
        return {"avgStressLevel": 25, "maxStressLevel": 68}

    def get_body_battery(self, date_str: str) -> list[dict[str, Any]]:
        return [{"bodyBatteryValuesArray": [[1, 94], [2, 55], [3, 32]]}]

    def get_activity_splits(self, activity_id: int) -> dict[str, Any]:
        return {
            "lapDTOs": [
                {"distance": 1000.0, "duration": 240.0, "averageSpeed": 4.16, "averageHR": 165, "maxHR": 175, "averageRunCadence": 182, "strideLength": 135.0, "groundContactTime": 215.0, "verticalOscillation": 8.4},
                {"distance": 40.0, "duration": 12.0},  # szczątkowy końcowy lap -> do odrzucenia
            ]
        }

    def get_activity_weather(self, activity_id: int) -> dict[str, Any]:
        return {"temp": 50.0, "apparentTemp": 46.4, "windSpeed": 8.5, "relativeHumidity": 70, "weatherTypeDTO": {"desc": "Cloudy"}}


def test_parse_garmin_metrics_and_activity_numeric_fields() -> None:
    d = dt.date(2026, 12, 19)
    metrics = parse_garmin_metrics(
        d,
        sleep_raw={"dailySleepDTO": {"deepSleepSeconds": 3600, "lightSleepSeconds": 18000, "remSleepSeconds": 3600, "sleepScores": {"overall": {"value": 80}}}},
        hrv_raw={"hrvSummary": {"lastNightAvg": 58, "weeklyAvg": 55, "baseline": {"balancedLow": 45, "balancedUpper": 57}}},
        stress_raw={"avgStressLevel": -1},  # brak pomiaru -> None
        stats_raw={"restingHeartRate": 49, "totalSteps": 9500},
        body_battery_raw=[{"bodyBatteryValuesArray": [[1, 90], [2, 40]]}],
    )
    assert metrics.sleep_total_sec == 25200
    assert metrics.avg_stress is None
    assert metrics.bb_drain == 50

    swim = parse_garmin_activity(
        {
            "activityId": 25100648099,
            "activityName": "Pool Swim",
            "activityType": {"typeKey": "lap_swimming"},
            "distance": 1500.0,
            "duration": 2100.0,
            "averageSwolf": 38,
            "poolLength": 25.0,
        },
        d,
    )
    assert swim.sport_type == "swim"
    assert swim.avg_swolf == 38
    assert swim.pool_length_m == 25.0

    unknown = parse_garmin_activity({"activityId": 1, "activityType": {"typeKey": "yoga"}}, d)
    assert unknown.sport_type == "other"


def test_garmin_client_uses_token_without_password_retries_and_persists_refresh(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("time.sleep", lambda _s: None)
    conn = _FakeConn()
    store = PostgresTokenStore(cast(DbConnection, conn), Fernet.generate_key())
    bootstrap_b64 = base64.b64encode(b'{"di_token": "initial_tok"}').decode("ascii")

    created_sdks: list[_FakeGarminSDK] = []

    def _factory(email: str | None, password: str | None) -> _FakeGarminSDK:
        sdk = _FakeGarminSDK(email, password, fail_summary_once=True)
        created_sdks.append(sdk)
        return sdk

    client = GarminClient(
        token_store=store,
        bootstrap_tokens_b64=bootstrap_b64,
        email="should_not_be_used@example.com",
        password="secret",
        sdk_factory=_factory,
    )
    bundle = client.fetch_day(dt.date(2026, 12, 19))

    assert len(created_sdks) == 1
    assert created_sdks[0].email is None
    assert created_sdks[0].password is None
    assert created_sdks[0].summary_calls == 2  # retry zadziałał

    assert bundle.metrics.rhr_bpm == 48
    assert bundle.metrics.bb_drain == 62
    assert len(bundle.activities) == 1
    act = bundle.activities[0]
    assert act.garmin_activity_id == 25100648024
    assert act.weather_temp_c == 10.0  # 50°F -> 10.0°C
    assert act.weather_condition == "Pochmurno"
    assert len(act.laps) == 1  # szczątkowy lap 40m odrzucony

    # Odświeżony token został zapisany zaszyfrowany w bazie
    loaded_token, _ = store.load_token(bootstrap_b64=bootstrap_b64)
    assert loaded_token == '{"di_token": "refreshed_tok"}'


def test_garmin_client_auth_failure_raises_without_silent_empty_data(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("time.sleep", lambda _s: None)
    conn = _FakeConn()
    store = PostgresTokenStore(cast(DbConnection, conn), Fernet.generate_key())
    bootstrap_b64 = base64.b64encode(b'{"di_token": "expired"}').decode("ascii")

    client = GarminClient(
        token_store=store,
        bootstrap_tokens_b64=bootstrap_b64,
        sdk_factory=lambda e, p: _FakeGarminSDK(e, p, auth_error=True),
    )

    with pytest.raises(ExternalServiceError, match="GARMIN_TOKENS_BASE64"):
        client.fetch_day(dt.date(2026, 12, 19))


def test_garmin_client_password_login_skips_plain_requests_strategies_and_saves_token() -> None:
    conn = _FakeConn()
    store = PostgresTokenStore(cast(DbConnection, conn), Fernet.generate_key())
    created_sdks: list[_FakeGarminSDK] = []

    def _factory(email: str | None, password: str | None) -> _FakeGarminSDK:
        sdk = _FakeGarminSDK(email, password)
        created_sdks.append(sdk)
        return sdk

    client = GarminClient(
        token_store=store,
        email="runner@example.com",
        password="secret",
        sdk_factory=_factory,
    )
    client.fetch_day(dt.date(2026, 12, 19))

    assert len(created_sdks) == 1
    assert created_sdks[0].client.skip_strategies == {"mobile+requests", "portal+requests"}
    saved_token, _ = store.load_token()
    assert saved_token == '{"di_token": "refreshed_tok"}'
