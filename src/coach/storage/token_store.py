"""Szyfrowany (Fernet) magazyn tokenów OAuth Garmin w tabeli oauth_tokens (PostgreSQL)."""

from __future__ import annotations

import base64
import hashlib
import logging

from cryptography.fernet import Fernet, InvalidToken

from coach.exceptions import ConfigError, DatabaseError
from coach.storage.database import DbConnection

logger = logging.getLogger(__name__)


def sha256_hex(data: str | bytes) -> str:
    raw = data.encode("utf-8") if isinstance(data, str) else data
    return hashlib.sha256(raw).hexdigest()


def decode_bootstrap_base64(tokens_b64: str) -> str:
    """Dekoduje sekret GARMIN_TOKENS_BASE64 do jawnego JSON-a tokena."""
    cleaned = tokens_b64.strip()
    try:
        return base64.b64decode(cleaned).decode("utf-8")
    except Exception as exc:
        raise ConfigError(f"Nie udało się zdekodować GARMIN_TOKENS_BASE64: {exc}") from exc


class PostgresTokenStore:
    """Przechowuje odświeżane tokeny OAuth w PostgreSQL, szyfrując je kluczem Fernet (fail-fast)."""

    def __init__(self, conn: DbConnection, fernet_key: bytes) -> None:
        try:
            self._fernet = Fernet(fernet_key)
        except Exception as exc:
            raise ConfigError("Nieprawidłowy klucz Fernet dla PostgresTokenStore.") from exc
        self._conn = conn

    def encrypt(self, plaintext_json: str) -> bytes:
        return self._fernet.encrypt(plaintext_json.encode("utf-8"))

    def decrypt(self, ciphertext: bytes) -> str:
        try:
            return self._fernet.decrypt(ciphertext).decode("utf-8")
        except InvalidToken as exc:
            raise ConfigError(
                "Nie udało się odszyfrować tokena z bazy — sprawdź zgodność TOKEN_ENCRYPTION_KEY."
            ) from exc

    def load_token(
        self,
        *,
        provider: str = "garmin",
        bootstrap_b64: str | None = None,
    ) -> tuple[str | None, str | None]:
        """
        Zwraca (plaintext_json, bootstrap_source_hash).
        Jeśli sekret GARMIN_TOKENS_BASE64 został ręcznie zrotowany (inny hash niż w DB),
        ma pierwszeństwo przed starszym rekordem w bazie.
        """
        bootstrap_clean = (bootstrap_b64 or "").strip() or None
        bootstrap_hash = sha256_hex(bootstrap_clean) if bootstrap_clean else None

        with self._conn.cursor() as cur:
            cur.execute(
                """
                SELECT encrypted_payload, token_fingerprint, bootstrap_source_hash
                FROM oauth_tokens
                WHERE provider = %s
                """,
                (provider,),
            )
            row = cur.fetchone()

        # Świeży sekret bootstrapowy (pierwsze uruchomienie lub ręczna rotacja) wygrywa z DB
        if bootstrap_clean and (row is None or row["bootstrap_source_hash"] != bootstrap_hash):
            logger.info("Używam tokena OAuth '%s' z sekretu bootstrap (nowy lub zrotowany).", provider)
            return decode_bootstrap_base64(bootstrap_clean), bootstrap_hash

        if row is None:
            return None, bootstrap_hash

        try:
            plaintext = self.decrypt(bytes(row["encrypted_payload"]))
            return plaintext, row["bootstrap_source_hash"]
        except ConfigError:
            if bootstrap_clean:
                logger.warning(
                    "Klucz TOKEN_ENCRYPTION_KEY nie pasuje do rekordu w DB — "
                    "fallback na sekret GARMIN_TOKENS_BASE64 i ponowne zaszyfrowanie."
                )
                return decode_bootstrap_base64(bootstrap_clean), bootstrap_hash
            raise

    def save_token(
        self,
        plaintext_json: str,
        *,
        provider: str = "garmin",
        bootstrap_source_hash: str | None = None,
    ) -> bool:
        """Zapisuje zaszyfrowany token w oauth_tokens, jeśli uległ zmianie. Zwraca True po zapisie."""
        fingerprint = sha256_hex(plaintext_json)
        encrypted = self.encrypt(plaintext_json)

        try:
            with self._conn.transaction(), self._conn.cursor() as cur:
                cur.execute(
                    """
                        SELECT token_fingerprint, bootstrap_source_hash
                        FROM oauth_tokens
                        WHERE provider = %s
                        """,
                    (provider,),
                )
                existing = cur.fetchone()
                if (
                    existing is not None
                    and existing["token_fingerprint"] == fingerprint
                    and existing["bootstrap_source_hash"] == bootstrap_source_hash
                ):
                    return False

                cur.execute(
                    """
                        INSERT INTO oauth_tokens (
                            provider, encrypted_payload, token_fingerprint,
                            bootstrap_source_hash, updated_at
                        )
                        VALUES (%s, %s, %s, %s, NOW())
                        ON CONFLICT (provider) DO UPDATE SET
                            encrypted_payload = EXCLUDED.encrypted_payload,
                            token_fingerprint = EXCLUDED.token_fingerprint,
                            bootstrap_source_hash = EXCLUDED.bootstrap_source_hash,
                            updated_at = NOW()
                        """,
                    (provider, encrypted, fingerprint, bootstrap_source_hash),
                )
        except Exception as exc:
            raise DatabaseError(f"Błąd zapisu tokena OAuth '{provider}': {exc}") from exc

        logger.info("Zapisano zaktualizowany, zaszyfrowany token OAuth '%s' w PostgreSQL.", provider)
        return True
