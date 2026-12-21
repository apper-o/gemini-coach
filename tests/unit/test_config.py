"""Testy jednostkowe ustawień środowiskowych i plików config/*.yaml."""

from __future__ import annotations

import shutil
from pathlib import Path

import pytest
from cryptography.fernet import Fernet

from coach.config import Settings, load_all_configs
from coach.exceptions import ConfigError


def test_load_real_repo_configs() -> None:
    configs = load_all_configs(Path("config"))

    assert configs.athlete.primary_goal.target == "800m"
    assert configs.athlete.lthr_bpm == 181
    assert len(configs.preferences.mesocycle_phases) == 4
    assert "fbw_a" in configs.strength_routines.routines
    assert "fbw_b" in configs.strength_routines.routines
    assert len(configs.evening_routine.option_names()) == 15


def test_settings_fail_fast_on_missing_secrets(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.delenv("TOKEN_ENCRYPTION_KEY", raising=False)
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)

    settings = Settings()

    with pytest.raises(ConfigError, match="DATABASE_URL"):
        settings.require_database_url()
    with pytest.raises(ConfigError, match="TOKEN_ENCRYPTION_KEY"):
        settings.require_token_encryption_key()
    with pytest.raises(ConfigError, match="GEMINI_API_KEY"):
        settings.require_gemini_api_key()


def test_settings_validates_database_url_and_fernet_key(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.chdir(tmp_path)

    bad_db = Settings(database_url="sqlite:///coach.db")
    with pytest.raises(ConfigError, match="postgresql://"):
        bad_db.require_database_url()

    bad_key = Settings(token_encryption_key="not-a-valid-fernet-key")
    with pytest.raises(ConfigError, match="TOKEN_ENCRYPTION_KEY"):
        bad_key.require_token_encryption_key()

    valid_key = Fernet.generate_key().decode("ascii")
    good = Settings(
        database_url="postgresql://u:p@host/db?sslmode=require",
        token_encryption_key=valid_key,
        gemini_api_key="test-key",
        timezone="Europe/Warsaw",
    )
    assert good.require_database_url().startswith("postgresql://")
    assert good.require_token_encryption_key() == valid_key.encode("ascii")
    assert good.require_gemini_api_key() == "test-key"
    assert good.tzinfo().key == "Europe/Warsaw"


def test_settings_rejects_invalid_timezone(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.chdir(tmp_path)
    settings = Settings(timezone="Mars/Olympus_Mons")
    with pytest.raises(ConfigError, match="TIMEZONE"):
        settings.tzinfo()


def test_load_configs_fails_on_missing_weekday(tmp_path: Path) -> None:
    shutil.copytree(Path("config"), tmp_path / "config")
    prefs_file = tmp_path / "config" / "training_preferences.yaml"
    prefs_file.write_text(
        """
mesocycle_phases: [build, build, peak, deload]
weekday_preferences:
  Poniedziałek: "Easy"
""",
        encoding="utf-8",
    )

    with pytest.raises(ConfigError, match="Brakuje dni tygodnia"):
        load_all_configs(tmp_path / "config")


def test_load_configs_fails_on_broken_yaml(tmp_path: Path) -> None:
    shutil.copytree(Path("config"), tmp_path / "config")
    (tmp_path / "config" / "athlete_profile.yaml").write_text(
        "primary_goal:\n  target: [unclosed\n",
        encoding="utf-8",
    )

    with pytest.raises(ConfigError, match="Błąd składni YAML"):
        load_all_configs(tmp_path / "config")
