"""Połączenie PostgreSQL (psycopg v3), retry dla cold startu Neon i runner migracji SQL."""

from __future__ import annotations

import hashlib
import logging
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import psycopg
from psycopg.rows import dict_row
from tenacity import (
    before_sleep_log,
    retry,
    retry_if_exception_type,
    stop_after_attempt,
    wait_exponential_jitter,
)

from coach.exceptions import DatabaseError

logger = logging.getLogger(__name__)

MIGRATIONS_DIR = Path(__file__).parent / "migrations"
LOCAL_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})

DbConnection = psycopg.Connection[dict[str, Any]]


def _build_connect_kwargs(database_url: str, connect_timeout: int) -> dict[str, Any]:
    """Wymusza sslmode=require dla hostów zdalnych (np. Neon) i autocommit=True pod niezależne transakcje."""
    kwargs: dict[str, Any] = {
        "connect_timeout": connect_timeout,
        "row_factory": dict_row,
        # SELECT-y (w tym pg_advisory_lock) nie otwierają wiszącej transakcji,
        # więc każdy blok `with conn.transaction():` kończy się prawdziwym COMMIT-em.
        "autocommit": True,
        "keepalives": 1,
        "keepalives_idle": 30,
        "keepalives_interval": 10,
        "keepalives_count": 5,
    }
    parsed = urlparse(database_url)
    has_sslmode = "sslmode=" in (parsed.query or "").lower()
    if not has_sslmode and (parsed.hostname or "").lower() not in LOCAL_HOSTS:
        kwargs["sslmode"] = "require"
    return kwargs


def open_connection(database_url: str, *, connect_timeout: int = 15) -> DbConnection:
    """Nawiązuje połączenie z PostgreSQL z retry dla wybudzania Neon (scale-to-zero)."""
    kwargs = _build_connect_kwargs(database_url, connect_timeout)

    @retry(
        reraise=True,
        stop=stop_after_attempt(4),
        wait=wait_exponential_jitter(initial=2.0, max=10.0),
        retry=retry_if_exception_type(psycopg.OperationalError),
        before_sleep=before_sleep_log(logger, logging.WARNING),
    )
    def _connect() -> DbConnection:
        return psycopg.connect(database_url, **kwargs)

    try:
        return _connect()
    except psycopg.Error as exc:
        raise DatabaseError(f"Nie udało się połączyć z PostgreSQL: {exc}") from exc


@contextmanager
def advisory_lock(conn: DbConnection, lock_name: str = "coach_run_lock") -> Iterator[None]:
    """Serializuje równoległe uruchomienia crona (np. z CI i lokalnie) na poziomie PostgreSQL."""
    with conn.cursor() as cur:
        cur.execute("SELECT pg_advisory_lock(hashtext(%s))", (lock_name,))
    try:
        yield
    finally:
        if not conn.closed:
            try:
                with conn.cursor() as cur:
                    cur.execute("SELECT pg_advisory_unlock(hashtext(%s))", (lock_name,))
            except psycopg.Error:
                logger.warning("Nie udało się zwolnić advisory lock '%s' (sesja zostanie zamknięta).", lock_name)


def _discover_migrations(migrations_dir: Path = MIGRATIONS_DIR) -> list[tuple[int, str, str, str]]:
    """Zwraca posortowaną listę (version, filename, sql_text, checksum_sha256)."""
    if not migrations_dir.exists():
        raise DatabaseError(f"Brak katalogu migracji: {migrations_dir}")

    items: list[tuple[int, str, str, str]] = []
    for path in sorted(migrations_dir.glob("*.sql")):
        prefix = path.stem.split("_", 1)[0]
        if not prefix.isdigit():
            raise DatabaseError(f"Nazwa pliku migracji musi zaczynać się od numeru: {path.name}")
        sql_text = path.read_text(encoding="utf-8")
        checksum = hashlib.sha256(sql_text.encode("utf-8")).hexdigest()
        items.append((int(prefix), path.name, sql_text, checksum))

    versions = [v for v, _, _, _ in items]
    if len(versions) != len(set(versions)):
        raise DatabaseError("Wykryto zduplikowane numery wersji w plikach migracji SQL.")
    return items


def run_migrations(conn: DbConnection, migrations_dir: Path = MIGRATIONS_DIR) -> list[str]:
    """Uruchamia zaległe migracje SQL w pojedynczej transakcji z blokadą pg_advisory_xact_lock."""
    migrations = _discover_migrations(migrations_dir)
    applied_now: list[str] = []

    try:
        with conn.transaction(), conn.cursor() as cur:
            cur.execute("SELECT pg_advisory_xact_lock(hashtext('coach_schema_migrations'))")
            cur.execute(
                """
                    CREATE TABLE IF NOT EXISTS schema_migrations (
                        version          INTEGER PRIMARY KEY,
                        name             TEXT NOT NULL,
                        checksum_sha256  TEXT NOT NULL,
                        applied_at       TIMESTAMPTZ NOT NULL DEFAULT NOW()
                    )
                    """
            )
            cur.execute("SELECT version, name, checksum_sha256 FROM schema_migrations")
            existing = {int(row["version"]): row for row in cur.fetchall()}

            for version, name, sql_text, checksum in migrations:
                if version in existing:
                    saved = existing[version]
                    if saved["checksum_sha256"] != checksum:
                        raise DatabaseError(
                            f"Suma kontrolna migracji {version:03d} ({name}) nie zgadza się "
                            f"z zapisaną w schema_migrations — nie edytuj zaaplikowanych migracji."
                        )
                    continue

                logger.info("Aplikowanie migracji SQL %03d: %s", version, name)
                cur.execute(sql_text)
                cur.execute(
                    """
                        INSERT INTO schema_migrations (version, name, checksum_sha256)
                        VALUES (%s, %s, %s)
                        """,
                    (version, name, checksum),
                )
                applied_now.append(name)
    except DatabaseError:
        raise
    except psycopg.Error as exc:
        raise DatabaseError(f"Błąd podczas migracji schematu PostgreSQL: {exc}") from exc

    return applied_now
