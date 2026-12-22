"""Klient Garmin Connect: szyfrowane tokeny z Postgres, selektywny backoff i parsery numeryczne."""

from __future__ import annotations

import datetime as dt
import logging
import os
import tempfile
from collections.abc import Callable
from pathlib import Path
from typing import Any

from garminconnect import (
    Garmin,
    GarminConnectAuthenticationError,
    GarminConnectConnectionError,
    GarminConnectTooManyRequestsError,
)
from tenacity import (
    before_sleep_log,
    retry,
    retry_if_exception_type,
    stop_after_attempt,
    wait_exponential_jitter,
)

from coach.clients.protocols import GarminDayBundle
from coach.domain.telemetry import (
    ActivityLapRecord,
    ActivityRecord,
    DailyMetricsRecord,
    SportType,
)
from coach.exceptions import ExternalServiceError
from coach.storage.token_store import PostgresTokenStore

logger = logging.getLogger(__name__)

MIN_TRAILING_LAP_DISTANCE_M = 100.0
MIN_TRAILING_LAP_DURATION_SEC = 20.0

WEATHER_DESC_PL: dict[str, str] = {
    "Clear": "Bezchmurnie",
    "Fair": "Pogodnie",
    "Cloudy": "Pochmurno",
    "Mostly Cloudy": "Duże zachmurzenie",
    "Partly Cloudy": "Umiarkowane zachmurzenie",
    "Overcast": "Całkowite zachmurzenie",
    "Rain": "Deszcz",
    "Light Rain": "Lekki deszcz",
    "Heavy Rain": "Mocny deszcz",
    "Snow": "Śnieg",
    "Fog": "Mgła",
    "Windy": "Wietrznie",
}

_RETRYABLE_GARMIN_ERRORS = (
    GarminConnectConnectionError,
    GarminConnectTooManyRequestsError,
    ConnectionError,
    TimeoutError,
)
_PLAIN_HTTP_SSO_STRATEGIES = frozenset({"mobile+requests", "portal+requests"})


def _garmin_has_cffi() -> bool:
    try:
        import garminconnect.client as gc_client

        return bool(getattr(gc_client, "HAS_CFFI", False))
    except Exception:
        return False


def _as_float(val: Any) -> float | None:
    if isinstance(val, bool) or val is None:
        return None
    if isinstance(val, (int, float)):
        return float(val)
    return None


def _as_int(val: Any) -> int | None:
    num = _as_float(val)
    return round(num) if num is not None else None


def _classify_sport(type_key: str) -> SportType:
    key = type_key.lower()
    if "run" in key:
        return "run"
    if "swim" in key:
        return "swim"
    if any(k in key for k in ("strength", "gym", "weight", "fitness_equipment")):
        return "strength"
    if any(k in key for k in ("cycl", "bik", "elliptical", "row", "hike", "walk", "tennis", "soccer")):
        return "cross"
    return "other"


def _parse_weather(
    raw_act: dict[str, Any], weather_raw: dict[str, Any] | None
) -> tuple[float | None, float | None, float | None, int | None, str | None]:
    """Zwraca (temp_c, feels_like_c, wind_kmh, humidity_pct, condition_pl)."""
    temp_c = feels_c = wind_kmh = None
    humidity: int | None = None
    condition: str | None = None

    if isinstance(weather_raw, dict):
        # Endpoint pogodowy Garmina zwraca temperatury w stopniach Fahrenheita
        raw_t = _as_float(weather_raw.get("temp") if weather_raw.get("temp") is not None else weather_raw.get("temperature"))
        raw_f = _as_float(
            weather_raw.get("apparentTemp")
            if weather_raw.get("apparentTemp") is not None
            else weather_raw.get("apparentTemperature")
        )
        if raw_t is not None:
            temp_c = round((raw_t - 32.0) * 5.0 / 9.0, 1)
        if raw_f is not None:
            feels_c = round((raw_f - 32.0) * 5.0 / 9.0, 1)

        wind_kmh = _as_float(weather_raw.get("windSpeed"))
        humidity = _as_int(weather_raw.get("relativeHumidity"))

        w_dto = weather_raw.get("weatherTypeDTO")
        w_type = weather_raw.get("weatherType")
        raw_desc = (
            str(w_dto.get("desc", ""))
            if isinstance(w_dto, dict)
            else (str(w_type.get("weatherTypeKey", "")) if isinstance(w_type, dict) else "")
        ).strip()
        if raw_desc:
            condition = WEATHER_DESC_PL.get(raw_desc, raw_desc)

    if temp_c is None:
        min_t = _as_float(raw_act.get("minTemperature"))
        max_t = _as_float(raw_act.get("maxTemperature"))
        if min_t is not None and max_t is not None:
            temp_c = round((min_t + max_t) / 2.0, 1)
        elif min_t is not None or max_t is not None:
            temp_c = round(min_t if min_t is not None else (max_t or 0.0), 1)

    return temp_c, feels_c, wind_kmh, humidity, condition


def _parse_laps(splits_raw: dict[str, Any] | None) -> list[ActivityLapRecord]:
    if not isinstance(splits_raw, dict):
        return []
    raw_laps = list(splits_raw.get("lapDTOs") or [])

    # Odrzucenie szczątkowego ostatniego autolapu po zatrzymaniu zegarka
    while len(raw_laps) > 1 and (
        (_as_float(raw_laps[-1].get("distance")) or 0.0) < MIN_TRAILING_LAP_DISTANCE_M
        or (_as_float(raw_laps[-1].get("duration")) or 0.0) < MIN_TRAILING_LAP_DURATION_SEC
    ):
        raw_laps.pop()

    laps: list[ActivityLapRecord] = []
    for idx, lap in enumerate(raw_laps, 1):
        stride_cm = _as_float(lap.get("strideLength"))
        cad = _as_float(lap.get("averageRunCadence")) or _as_float(
            lap.get("averageRunningCadenceInStepsPerMinute")
        )
        vo = _as_float(lap.get("verticalOscillation"))
        vr = _as_float(lap.get("verticalRatio"))
        if vr is None and vo is not None and stride_cm is not None and stride_cm > 0:
            vr = round((vo / stride_cm) * 100.0, 2)

        laps.append(
            ActivityLapRecord(
                lap_index=idx,
                lap_kind="work",
                distance_m=_as_float(lap.get("distance")) or 0.0,
                duration_sec=_as_float(lap.get("duration")) or 0.0,
                avg_speed_mps=_as_float(lap.get("averageSpeed")),
                gap_speed_mps=_as_float(lap.get("avgGradeAdjustedSpeed")),
                avg_hr=_as_int(lap.get("averageHR")),
                max_hr=_as_int(lap.get("maxHR")),
                avg_cadence=cad,
                stride_len_m=round(stride_cm / 100.0, 3) if stride_cm and stride_cm > 0 else None,
                gct_ms=_as_float(lap.get("groundContactTime")),
                vo_cm=vo,
                vr_pct=vr,
                avg_power_w=_as_int(lap.get("averagePower")),
                elev_gain_m=_as_float(lap.get("elevationGain")),
                elev_loss_m=_as_float(lap.get("elevationLoss")),
            )
        )
    return laps


def parse_garmin_metrics(
    target_date: dt.date,
    *,
    sleep_raw: dict[str, Any] | None = None,
    hrv_raw: dict[str, Any] | None = None,
    stress_raw: dict[str, Any] | None = None,
    stats_raw: dict[str, Any] | None = None,
    body_battery_raw: Any = None,
) -> DailyMetricsRecord:
    """Czysta funkcja mapująca surowe odpowiedzi Garmin API na numeryczny DailyMetricsRecord."""
    hrv_summary = (hrv_raw or {}).get("hrvSummary") or {}
    hrv_base = hrv_summary.get("baseline") or {}

    sleep_dto = (sleep_raw or {}).get("dailySleepDTO") or {}
    sleep_overall = ((sleep_dto.get("sleepScores") or {}).get("overall") or {}) if isinstance(sleep_dto, dict) else {}
    sleep_total = _as_int(sleep_dto.get("sleepTimeSeconds")) if isinstance(sleep_dto, dict) else None
    sleep_deep = _as_int(sleep_dto.get("deepSleepSeconds")) if isinstance(sleep_dto, dict) else None
    sleep_rem = _as_int(sleep_dto.get("remSleepSeconds")) if isinstance(sleep_dto, dict) else None
    sleep_light = _as_int(sleep_dto.get("lightSleepSeconds")) if isinstance(sleep_dto, dict) else None
    if sleep_total is None and any(v is not None for v in (sleep_deep, sleep_rem, sleep_light)):
        sleep_total = sum(v for v in (sleep_deep, sleep_rem, sleep_light) if v is not None)

    bb_entry = (
        body_battery_raw[0]
        if isinstance(body_battery_raw, list) and body_battery_raw
        else (body_battery_raw if isinstance(body_battery_raw, dict) else {})
    )
    bb_vals = [
        int(v[1])
        for v in bb_entry.get("bodyBatteryValuesArray", [])
        if isinstance(v, list) and len(v) >= 2 and isinstance(v[1], (int, float))
    ]
    bb_morning = max(bb_vals) if bb_vals else None
    bb_evening = bb_vals[-1] if bb_vals else None
    bb_drain = bb_morning - bb_evening if bb_morning is not None and bb_evening is not None else None

    avg_stress = _as_int((stress_raw or {}).get("avgStressLevel"))
    if avg_stress is not None and avg_stress < 0:
        avg_stress = None
    max_stress = _as_int((stress_raw or {}).get("maxStressLevel"))
    if max_stress is not None and max_stress < 0:
        max_stress = None

    return DailyMetricsRecord(
        metric_date=target_date,
        data_source="garmin_api",
        hrv_last_night_ms=_as_float(hrv_summary.get("lastNightAvg")),
        hrv_weekly_avg_ms=_as_float(hrv_summary.get("weeklyAvg")),
        hrv_baseline_low_ms=_as_float(hrv_base.get("balancedLow")),
        hrv_baseline_high_ms=_as_float(hrv_base.get("balancedUpper")),
        hrv_status=str(hrv_summary["status"]) if hrv_summary.get("status") else None,
        rhr_bpm=_as_int((stats_raw or {}).get("restingHeartRate")),
        rhr_7d_avg_bpm=_as_int((stats_raw or {}).get("lastSevenDaysAvgRestingHeartRate")),
        sleep_score=_as_int(sleep_overall.get("value")),
        sleep_total_sec=sleep_total,
        sleep_deep_sec=sleep_deep,
        sleep_rem_sec=sleep_rem,
        sleep_light_sec=sleep_light,
        sleep_avg_stress=_as_float(sleep_dto.get("avgSleepStress")) if isinstance(sleep_dto, dict) else None,
        bb_morning=bb_morning,
        bb_evening=bb_evening,
        bb_drain=bb_drain,
        steps=_as_int((stats_raw or {}).get("totalSteps")),
        active_kcal=_as_int((stats_raw or {}).get("activeKilocalories")),
        avg_stress=avg_stress,
        max_stress=max_stress,
    )


def parse_garmin_activity(
    raw_act: dict[str, Any],
    target_date: dt.date,
    *,
    splits_raw: dict[str, Any] | None = None,
    weather_raw: dict[str, Any] | None = None,
) -> ActivityRecord:
    """Czysta funkcja mapująca aktywność z Garmin API na typowany ActivityRecord."""
    act_id = int(raw_act["activityId"])
    type_key = str((raw_act.get("activityType") or {}).get("typeKey") or "other")
    start_dt: dt.datetime | None = None
    raw_start = raw_act.get("startTimeLocal")
    if isinstance(raw_start, str) and raw_start:
        try:
            start_dt = dt.datetime.fromisoformat(raw_start.replace(" ", "T"))
        except ValueError:
            start_dt = None

    stride_cm = _as_float(raw_act.get("avgStrideLength"))
    temp_c, feels_c, wind_kmh, humidity, condition = _parse_weather(raw_act, weather_raw)

    return ActivityRecord(
        garmin_activity_id=act_id,
        activity_date=start_dt.date() if start_dt else target_date,
        start_time_local=start_dt,
        sport_type=_classify_sport(type_key),
        garmin_type_key=type_key,
        name=str(raw_act.get("activityName") or "Aktywność"),
        distance_m=_as_float(raw_act.get("distance")) or 0.0,
        duration_sec=_as_float(raw_act.get("duration")) or 0.0,
        avg_speed_mps=_as_float(raw_act.get("averageSpeed")),
        gap_speed_mps=_as_float(raw_act.get("avgGradeAdjustedSpeed")),
        avg_hr=_as_int(raw_act.get("averageHR")),
        max_hr=_as_int(raw_act.get("maxHR")),
        avg_cadence=_as_float(
            raw_act.get("averageRunningCadenceInStepsPerMinute") or raw_act.get("averageRunCadence")
        ),
        max_cadence=_as_float(
            raw_act.get("maxRunningCadenceInStepsPerMinute") or raw_act.get("maxRunCadence")
        ),
        avg_stride_len_m=round(stride_cm / 100.0, 3) if stride_cm and stride_cm > 0 else None,
        avg_gct_ms=_as_float(raw_act.get("avgGroundContactTime")),
        avg_vo_cm=_as_float(raw_act.get("avgVerticalOscillation")),
        avg_vr_pct=_as_float(raw_act.get("avgVerticalRatio")),
        avg_power_w=_as_int(raw_act.get("avgPower")),
        elevation_gain_m=_as_float(raw_act.get("elevationGain")),
        elevation_loss_m=_as_float(raw_act.get("elevationLoss")),
        aerobic_te=_as_float(raw_act.get("aerobicTrainingEffect")),
        anaerobic_te=_as_float(raw_act.get("anaerobicTrainingEffect")),
        te_label=str(raw_act["trainingEffectLabel"]) if raw_act.get("trainingEffectLabel") else None,
        training_load=_as_float(raw_act.get("activityTrainingLoad") or raw_act.get("trainingLoad")),
        vo2max=_as_float(raw_act.get("vO2MaxValue")),
        avg_swolf=_as_int(raw_act.get("averageSwolf")),
        pool_length_m=_as_float(raw_act.get("poolLength")),
        weather_temp_c=temp_c,
        weather_feels_like_c=feels_c,
        weather_wind_kmh=wind_kmh,
        weather_humidity_pct=humidity,
        weather_condition=condition,
        laps=_parse_laps(splits_raw),
    )


class GarminClient:
    """Produkcyjny klient Garmin Connect z tokenami szyfrowanymi w PostgreSQL."""

    def __init__(
        self,
        *,
        token_store: PostgresTokenStore | None = None,
        bootstrap_tokens_b64: str | None = None,
        email: str | None = None,
        password: str | None = None,
        sdk_factory: Callable[[str | None, str | None], Any] = Garmin,
    ) -> None:
        self._token_store = token_store
        self._bootstrap_b64 = bootstrap_tokens_b64
        self._email = email
        self._password = password
        self._sdk_factory = sdk_factory

    def _call_with_retry[T](self, func: Callable[..., T], *args: Any, **kwargs: Any) -> T:
        @retry(
            reraise=True,
            stop=stop_after_attempt(3),
            wait=wait_exponential_jitter(initial=2.0, max=12.0),
            retry=retry_if_exception_type(_RETRYABLE_GARMIN_ERRORS),
            before_sleep=before_sleep_log(logger, logging.WARNING),
        )
        def _run() -> T:
            return func(*args, **kwargs)

        return _run()

    def _optional_call(self, label: str, func: Callable[..., Any], *args: Any) -> Any:
        """Dla metryk opcjonalnych (np. pogoda na bieżni): ponawia błędy sieci, ale nie tłumi 401/429."""
        try:
            return self._call_with_retry(func, *args)
        except (GarminConnectAuthenticationError, GarminConnectTooManyRequestsError) as exc:
            raise ExternalServiceError(f"Garmin API błąd krytyczny ({label}): {exc}") from exc
        except Exception as exc:
            logger.warning("Garmin API opcjonalny endpoint '%s' niedostępny: %s", label, exc)
            return None

    def _login(self, token_dir: Path) -> tuple[Any, str | None]:
        token_json: str | None = None
        bootstrap_hash: str | None = None

        if self._token_store is not None:
            token_json, bootstrap_hash = self._token_store.load_token(
                provider="garmin", bootstrap_b64=self._bootstrap_b64
            )

        token_file = token_dir / "garmin_tokens.json"
        if token_json:
            token_file.write_text(token_json, encoding="utf-8")
            os.chmod(token_file, 0o600)
            # Celowo bez hasła: zapobiega cichemu fallbackowi do SSO i HTTP 429 w CI
            sdk = self._sdk_factory(None, None)
            try:
                self._call_with_retry(sdk.login, str(token_dir))
                return sdk, bootstrap_hash
            except (GarminConnectAuthenticationError, GarminConnectTooManyRequestsError) as exc:
                raise ExternalServiceError(
                    "Logowanie tokenem Garmin OAuth nie powiodło się — wygeneruj świeży token "
                    "lokalnie i zaktualizuj sekret GARMIN_TOKENS_BASE64."
                ) from exc
            except Exception as exc:
                raise ExternalServiceError(f"Błąd połączenia z Garmin Connect: {exc}") from exc

        if not (self._email and self._password):
            raise ExternalServiceError(
                "Brak tokena Garmin OAuth w bazie/sekrecie oraz brak GARMIN_EMAIL/GARMIN_PASSWORD."
            )

        sdk = self._sdk_factory(self._email, self._password)
        # Pomija strategie plain-HTTP (często blokowane 429 przez Cloudflare), gdy dostępne jest curl_cffi
        client_obj = getattr(sdk, "client", None)
        if (
            client_obj is not None
            and hasattr(client_obj, "skip_strategies")
            and _garmin_has_cffi()
        ):
            client_obj.skip_strategies = set(_PLAIN_HTTP_SSO_STRATEGIES)
        try:
            self._call_with_retry(sdk.login, str(token_dir))
        except Exception as exc:
            raise ExternalServiceError(f"Błąd logowania hasłem do Garmin Connect: {exc}") from exc
        return sdk, bootstrap_hash

    def _persist_refreshed_token(
        self, sdk: Any, token_dir: Path, bootstrap_hash: str | None
    ) -> None:
        if self._token_store is None:
            return
        client_obj = getattr(sdk, "client", None)
        if client_obj is not None and hasattr(client_obj, "dump"):
            try:
                client_obj.dump(str(token_dir))
            except Exception as exc:
                logger.warning("Nie udało się zrzucić odświeżonego tokena Garmina: %s", exc)
        token_file = token_dir / "garmin_tokens.json"
        if token_file.exists():
            refreshed_json = token_file.read_text(encoding="utf-8")
            self._token_store.save_token(
                refreshed_json, provider="garmin", bootstrap_source_hash=bootstrap_hash
            )

    def fetch_day(self, target_date: dt.date) -> GarminDayBundle:
        """Pobiera kompletną biometrię i aktywności dla podanej daty, aktualizując tokeny w DB."""
        date_str = target_date.isoformat()

        with tempfile.TemporaryDirectory(prefix="garmin_tokens_") as tmp:
            token_dir = Path(tmp)
            os.chmod(token_dir, 0o700)

            sdk, bootstrap_hash = self._login(token_dir)
            try:
                # Podstawowe endpointy muszą odpowiedzieć poprawnie (brak cichego zapisu pustych danych)
                try:
                    stats_raw = self._call_with_retry(sdk.get_user_summary, date_str)
                    acts_raw = self._call_with_retry(sdk.get_activities_by_date, date_str, date_str) or []
                except Exception as exc:
                    raise ExternalServiceError(
                        f"Garmin API błąd pobierania danych podstawowych dla {date_str}: {exc}"
                    ) from exc

                sleep_raw = self._optional_call("sleep", sdk.get_sleep_data, date_str)
                hrv_raw = self._optional_call("hrv", sdk.get_hrv_data, date_str)
                stress_raw = self._optional_call("stress", sdk.get_stress_data, date_str)
                bb_raw = self._optional_call("body_battery", sdk.get_body_battery, date_str)

                metrics = parse_garmin_metrics(
                    target_date,
                    sleep_raw=sleep_raw,
                    hrv_raw=hrv_raw,
                    stress_raw=stress_raw,
                    stats_raw=stats_raw,
                    body_battery_raw=bb_raw,
                )

                activities: list[ActivityRecord] = []
                for raw_act in acts_raw:
                    act_id = raw_act.get("activityId")
                    splits_raw = (
                        self._optional_call(f"splits:{act_id}", sdk.get_activity_splits, act_id)
                        if act_id
                        else None
                    )
                    weather_raw = (
                        self._optional_call(f"weather:{act_id}", sdk.get_activity_weather, act_id)
                        if act_id
                        else None
                    )
                    activities.append(
                        parse_garmin_activity(
                            raw_act,
                            target_date,
                            splits_raw=splits_raw,
                            weather_raw=weather_raw,
                        )
                    )

                return GarminDayBundle(metrics=metrics, activities=activities)
            finally:
                self._persist_refreshed_token(sdk, token_dir, bootstrap_hash)
