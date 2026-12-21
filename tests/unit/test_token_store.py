"""Testy jednostkowe szyfrowanego magazynu tokenów Garmin OAuth (bez bazy danych)."""

from __future__ import annotations

import base64
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any, cast

import pytest
from cryptography.fernet import Fernet

from coach.exceptions import ConfigError
from coach.storage.database import DbConnection
from coach.storage.token_store import PostgresTokenStore, sha256_hex


class _FakeTokenCursor:
    def __init__(self, rows: dict[str, dict[str, Any]]) -> None:
        self._rows = rows
        self._result: dict[str, Any] | None = None

    def __enter__(self) -> _FakeTokenCursor:
        return self

    def __exit__(self, *args: object) -> None:
        return None

    def execute(self, sql: str, params: tuple[Any, ...] = ()) -> None:
        sql_norm = " ".join(sql.split()).upper()
        if sql_norm.startswith("SELECT"):
            provider = str(params[0])
            self._result = self._rows.get(provider)
        elif sql_norm.startswith("INSERT INTO OAUTH_TOKENS"):
            provider, enc, fp, bh = params
            self._rows[str(provider)] = {
                "encrypted_payload": enc,
                "token_fingerprint": fp,
                "bootstrap_source_hash": bh,
            }

    def fetchone(self) -> dict[str, Any] | None:
        return self._result


class _FakeTokenConn:
    def __init__(self) -> None:
        self.rows: dict[str, dict[str, Any]] = {}

    def cursor(self) -> _FakeTokenCursor:
        return _FakeTokenCursor(self.rows)

    @contextmanager
    def transaction(self) -> Iterator[None]:
        yield


def test_token_store_encrypt_save_load_roundtrip() -> None:
    key = Fernet.generate_key()
    conn = _FakeTokenConn()
    store = PostgresTokenStore(cast(DbConnection, conn), key)

    plaintext = '{"di_token": "abc", "di_refresh_token": "xyz"}'
    bootstrap_b64 = base64.b64encode(plaintext.encode("utf-8")).decode("ascii")
    bootstrap_hash = sha256_hex(bootstrap_b64)

    # 1. Pusta baza -> wczytuje z bootstrap_b64
    loaded, bh = store.load_token(bootstrap_b64=bootstrap_b64)
    assert loaded == plaintext
    assert bh == bootstrap_hash

    # 2. Zapis do bazy szyfruje payload (nie ma jawnego tekstu w DB)
    changed = store.save_token(plaintext, bootstrap_source_hash=bootstrap_hash)
    assert changed is True
    stored_bytes = conn.rows["garmin"]["encrypted_payload"]
    assert isinstance(stored_bytes, bytes)
    assert b"di_refresh_token" not in stored_bytes

    # 3. Ponowny zapis tego samego tokena -> idempotentny (False)
    assert store.save_token(plaintext, bootstrap_source_hash=bootstrap_hash) is False

    # 4. Odświeżony token w DB wygrywa z niezmienionym sekretem bootstrap
    refreshed = '{"di_token": "new_access", "di_refresh_token": "new_refresh"}'
    assert store.save_token(refreshed, bootstrap_source_hash=bootstrap_hash) is True
    loaded_after_refresh, _ = store.load_token(bootstrap_b64=bootstrap_b64)
    assert loaded_after_refresh == refreshed

    # 5. Ręczna rotacja sekretu GARMIN_TOKENS_BASE64 -> nowy sekret wygrywa z DB
    rotated_json = '{"di_token": "rotated", "di_refresh_token": "rotated_ref"}'
    rotated_b64 = base64.b64encode(rotated_json.encode("utf-8")).decode("ascii")
    loaded_rotated, new_bh = store.load_token(bootstrap_b64=rotated_b64)
    assert loaded_rotated == rotated_json
    assert new_bh == sha256_hex(rotated_b64)


def test_token_store_key_mismatch_fails_without_bootstrap_and_recovers_with_bootstrap() -> None:
    key1 = Fernet.generate_key()
    key2 = Fernet.generate_key()
    conn = _FakeTokenConn()

    store1 = PostgresTokenStore(cast(DbConnection, conn), key1)
    token_json = '{"di_token": "secret"}'
    b64 = base64.b64encode(token_json.encode("utf-8")).decode("ascii")
    bh = sha256_hex(b64)
    store1.save_token(token_json, bootstrap_source_hash=bh)

    store2 = PostgresTokenStore(cast(DbConnection, conn), key2)
    with pytest.raises(ConfigError, match="TOKEN_ENCRYPTION_KEY"):
        store2.load_token(bootstrap_b64=None)

    recovered, _ = store2.load_token(bootstrap_b64=b64)
    assert recovered == token_json


def test_token_store_fail_fast_on_bad_key() -> None:
    conn = _FakeTokenConn()
    with pytest.raises(ConfigError, match="Fernet"):
        PostgresTokenStore(cast(DbConnection, conn), b"invalid")
