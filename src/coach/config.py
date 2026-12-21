"""Walidowane ustawienia środowiskowe (pydantic-settings) oraz ładowanie plików config/*.yaml."""

from __future__ import annotations

import datetime as dt
from pathlib import Path
from typing import Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import yaml
from cryptography.fernet import Fernet
from pydantic import BaseModel, Field, ValidationError, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from coach.exceptions import ConfigError

PhaseName = Literal["base", "build", "peak", "deload", "taper", "race"]
DAYS_PL: tuple[str, ...] = (
    "Poniedziałek",
    "Wtorek",
    "Środa",
    "Czwartek",
    "Piątek",
    "Sobota",
    "Niedziela",
)


class Settings(BaseSettings):
    """Ustawienia odczytywane ze zmiennych środowiskowych / .env."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    database_url: str | None = None
    token_encryption_key: str | None = None
    timezone: str = "Europe/Warsaw"
    log_level: str = "INFO"

    garmin_tokens_base64: str | None = None
    garmin_email: str | None = None
    garmin_password: str | None = None

    gemini_api_key: str | None = None
    gemini_model: str = "gemini-helium"
    gemini_thinking_level: Literal["minimal", "low", "medium", "high"] = "low"
    gemini_max_attempts: int = 8
    gemini_retry_max_wait_sec: float = 45.0

    telegram_bot_token: str | None = None
    telegram_chat_id: str | None = None

    config_dir: Path = Path("config")
    plan_file: Path = Path("plans/current_plan.yaml")

    def tzinfo(self) -> ZoneInfo:
        try:
            return ZoneInfo(self.timezone)
        except ZoneInfoNotFoundError as exc:
            raise ConfigError(f"Nieprawidłowa strefa czasowa TIMEZONE='{self.timezone}'.") from exc

    def today_local(self) -> dt.date:
        """Zwraca bieżącą datę w strefie czasowej zawodnika (nie UTC runnera)."""
        return dt.datetime.now(self.tzinfo()).date()

    def require_database_url(self) -> str:
        url = (self.database_url or "").strip()
        if not url:
            raise ConfigError("Brak zmiennej DATABASE_URL (PostgreSQL / Neon).")
        if not url.startswith(("postgresql://", "postgres://")):
            raise ConfigError("DATABASE_URL musi zaczynać się od 'postgresql://' lub 'postgres://'.")
        return url

    def require_token_encryption_key(self) -> bytes:
        """Fail-fast: wymaga poprawnego klucza Fernet do szyfrowania tokenów Garmin w DB."""
        raw = (self.token_encryption_key or "").strip()
        if not raw:
            raise ConfigError(
                "Brak zmiennej TOKEN_ENCRYPTION_KEY (wymaganej do szyfrowania tokenów Garmin OAuth)."
            )
        key_bytes = raw.encode("ascii")
        try:
            Fernet(key_bytes)
        except Exception as exc:
            raise ConfigError(
                "Nieprawidłowy format TOKEN_ENCRYPTION_KEY (oczekiwany 32-bajtowy klucz Fernet base64)."
            ) from exc
        return key_bytes

    def require_gemini_api_key(self) -> str:
        key = (self.gemini_api_key or "").strip()
        if not key:
            raise ConfigError("Brak zmiennej GEMINI_API_KEY.")
        return key


# ==============================================================================
# MODELE PLIKÓW KONFIGURACYJNYCH (config/*.yaml)
# ==============================================================================


class GoalConfig(BaseModel):
    target: str = Field(..., min_length=1)
    date: dt.date | None = None


class LastEventConfig(BaseModel):
    type: str = Field(..., min_length=1)
    time: str = Field(..., min_length=1)
    date: dt.date | None = None


class ZonesConfig(BaseModel):
    z1: str
    z2: str
    z3: str
    z4: str
    z5: str

    def as_dict(self) -> dict[str, str]:
        return {"z1": self.z1, "z2": self.z2, "z3": self.z3, "z4": self.z4, "z5": self.z5}


class AthleteProfile(BaseModel):
    primary_goal: GoalConfig
    secondary_goal: GoalConfig | None = None
    last_event: LastEventConfig | None = None
    height_cm: int = Field(..., ge=100, le=250)
    weight_kg: float = Field(..., ge=30.0, le=200.0)
    lthr_bpm: int = Field(..., ge=100, le=230)
    hr_zones: ZonesConfig
    pace_zones: ZonesConfig
    personal_records: dict[str, str] = Field(default_factory=dict)
    additional_notes: list[str] = Field(default_factory=list)


class TrainingPreferences(BaseModel):
    mesocycle_phases: list[PhaseName] = Field(..., min_length=4, max_length=4)
    weekday_preferences: dict[str, str | None]
    sleep_target_hours: float = Field(default=7.5, ge=5.0, le=12.0)
    baseline_daily_steps: int = Field(default=10000, ge=0)

    @field_validator("weekday_preferences")
    @classmethod
    def validate_all_weekdays_present(cls, value: dict[str, str | None]) -> dict[str, str | None]:
        missing = [day for day in DAYS_PL if day not in value]
        unknown = [day for day in value if day not in DAYS_PL]
        if unknown:
            raise ValueError(f"Nieznane dni tygodnia: {', '.join(unknown)}")
        if missing:
            raise ValueError(f"Brakuje dni tygodnia: {', '.join(missing)}")
        return value


class ExerciseSpec(BaseModel):
    name: str = Field(..., min_length=1)
    target_sets: int = Field(..., ge=1, le=20)
    target_reps: str = Field(..., min_length=1)


class StrengthRoutine(BaseModel):
    name: str = Field(..., min_length=1)
    muscle_groups: str = Field(..., min_length=1)
    description: str = ""
    exercises: list[ExerciseSpec] = Field(default_factory=list)


class StrengthRoutinesConfig(BaseModel):
    routines: dict[str, StrengthRoutine]


class EveningExercise(BaseModel):
    name: str = Field(..., min_length=1)
    category: str = Field(..., min_length=1)
    duration: str = Field(..., min_length=1)


class EveningRoutineConfig(BaseModel):
    exercises: list[EveningExercise] = Field(default_factory=list)

    def option_names(self) -> list[str]:
        return [ex.name for ex in self.exercises]


class CoachConfigs(BaseModel):
    athlete: AthleteProfile
    preferences: TrainingPreferences
    strength_routines: StrengthRoutinesConfig
    evening_routine: EveningRoutineConfig


def _load_yaml_model[T: BaseModel](path: Path, model_cls: type[T]) -> T:
    if not path.exists():
        raise ConfigError(f"Brak wymaganego pliku konfiguracyjnego: {path}")
    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    except yaml.YAMLError as exc:
        raise ConfigError(f"Błąd składni YAML w {path}: {exc}") from exc

    if not isinstance(raw, dict):
        raise ConfigError(f"Plik {path} musi zawierać mapowanie YAML (słownik).")

    try:
        return model_cls.model_validate(raw)
    except ValidationError as exc:
        details = "; ".join(
            f"{'.'.join(str(p) for p in err['loc'])}: {err['msg']}" for err in exc.errors()
        )
        raise ConfigError(f"Błąd walidacji {path}: {details}") from exc


def load_all_configs(config_dir: Path) -> CoachConfigs:
    """Wczytuje i waliduje wszystkie 4 pliki konfiguracyjne z katalogu config/."""
    return CoachConfigs(
        athlete=_load_yaml_model(config_dir / "athlete_profile.yaml", AthleteProfile),
        preferences=_load_yaml_model(config_dir / "training_preferences.yaml", TrainingPreferences),
        strength_routines=_load_yaml_model(
            config_dir / "strength_routines.yaml", StrengthRoutinesConfig
        ),
        evening_routine=_load_yaml_model(config_dir / "evening_routine.yaml", EveningRoutineConfig),
    )
