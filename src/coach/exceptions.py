"""Wyjątki aplikacji, wszystkie dziedziczą po CoachError."""

from __future__ import annotations


class CoachError(Exception):
    """Bazowy wyjątek aplikacji."""


class ConfigError(CoachError):
    """Brak wymaganej konfiguracji, sekretu lub błędny plik config/*.yaml."""


class PlanValidationError(CoachError):
    """Błąd składni YAML lub schematu Pydantic w plans/current_plan.yaml."""


class DatabaseError(CoachError):
    """Błąd połączenia, migracji lub zapisu w PostgreSQL."""


class ExternalServiceError(CoachError):
    """Błąd komunikacji z zewnętrznym API (Garmin, Gemini, Telegram)."""
