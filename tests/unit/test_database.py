"""Testy jednostkowe konfiguracji połączenia Neon i mechanizmu migracji (bez sieci)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import psycopg
import pytest

from coach.exceptions import DatabaseError
from coach.storage.database import _build_connect_kwargs, _discover_migrations, open_connection


def test_sslmode_applied_for_remote_neon_and_skipped_for_localhost() -> None:
    neon = _build_connect_kwargs("postgresql://u:p@ep-cool.eu-central-1.aws.neon.tech/coach", 15)
    assert neon["sslmode"] == "require"
    assert neon["connect_timeout"] == 15

    explicit = _build_connect_kwargs("postgresql://u:p@ep-cool.neon.tech/coach?sslmode=verify-full", 10)
    assert "sslmode" not in explicit

    local = _build_connect_kwargs("postgresql://coach_test:pw@localhost:5432/coach_test", 15)
    assert "sslmode" not in local


def test_open_connection_retries_on_neon_cold_start(monkeypatch: pytest.MonkeyPatch) -> None:
    attempts = 0
    fake_conn = object()

    def _fake_connect(url: str, **kwargs: Any) -> Any:
        nonlocal attempts
        attempts += 1
        if attempts < 3:
            raise psycopg.OperationalError("endpoint is starting up")
        return fake_conn

    monkeypatch.setattr(psycopg, "connect", _fake_connect)
    monkeypatch.setattr("time.sleep", lambda _s: None)

    conn = open_connection("postgresql://u:p@ep-cool.neon.tech/coach")
    assert conn is fake_conn
    assert attempts == 3


def test_discover_migrations_finds_initial_sql() -> None:
    migrations = _discover_migrations()
    assert len(migrations) >= 1
    version, name, sql, checksum = migrations[0]
    assert version == 1
    assert name == "001_initial.sql"
    assert "CREATE TABLE IF NOT EXISTS oauth_tokens" in sql
    assert len(checksum) == 64


def test_discover_migrations_rejects_bad_filename(tmp_path: Path) -> None:
    (tmp_path / "initial.sql").write_text("SELECT 1;", encoding="utf-8")
    with pytest.raises(DatabaseError, match="zaczynać się od numeru"):
        _discover_migrations(tmp_path)
