"""Testy jednostkowe konfiguracji połączenia Neon i mechanizmu migracji (bez sieci)."""

from __future__ import annotations

from pathlib import Path
from typing import Any, cast

import psycopg
import pytest

from coach.exceptions import DatabaseError
from coach.storage.database import (
    DbConnection,
    _build_connect_kwargs,
    _discover_migrations,
    open_connection,
)
from coach.storage.repositories import CoachRepository


def test_sslmode_applied_for_remote_neon_and_skipped_for_localhost() -> None:
    neon = _build_connect_kwargs("postgresql://u:p@ep-cool.eu-central-1.aws.neon.tech/coach", 15)
    assert neon["sslmode"] == "require"
    assert neon["connect_timeout"] == 15
    assert neon["autocommit"] is True
    assert neon["keepalives"] == 1

    explicit = _build_connect_kwargs("postgresql://u:p@ep-cool.neon.tech/coach?sslmode=verify-full", 10)
    assert "sslmode" not in explicit
    assert explicit["autocommit"] is True

    local = _build_connect_kwargs("postgresql://coach_test:pw@localhost:5432/coach_test", 15)
    assert "sslmode" not in local
    assert local["autocommit"] is True


def test_repository_reconnects_when_idle_neon_connection_drops() -> None:
    class _DeadCursor:
        def __enter__(self) -> _DeadCursor:
            return self

        def __exit__(self, *args: object) -> None:
            return None

        def execute(self, sql: str) -> None:
            raise psycopg.InternalError('received 2 results from command \'SAVEPOINT "_pg3_1"\'')

    class _FakeConn:
        def __init__(self, *, dead: bool) -> None:
            self.closed = False
            self._dead = dead

        def cursor(self) -> Any:
            if self._dead:
                return _DeadCursor()

            class _LiveCursor:
                def __enter__(self) -> _LiveCursor:
                    return self

                def __exit__(self, *args: object) -> None:
                    return None

                def execute(self, sql: str) -> None:
                    return None

            return _LiveCursor()

        def close(self) -> None:
            self.closed = True

    dead_conn = _FakeConn(dead=True)
    fresh_conn = _FakeConn(dead=False)
    reconnect_calls = 0

    def _reconnect() -> DbConnection:
        nonlocal reconnect_calls
        reconnect_calls += 1
        return cast(DbConnection, fresh_conn)

    repo = CoachRepository(cast(DbConnection, dead_conn), reconnect=_reconnect)
    repo.ensure_connection()

    assert reconnect_calls == 1
    assert dead_conn.closed is True
    assert fresh_conn.closed is False

    # Drugie wywołanie używa już żywego połączenia bez ponownego reconnectu
    repo.ensure_connection()
    assert reconnect_calls == 1

    repo.close()
    assert fresh_conn.closed is True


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
