"""Klient Telegram Bot API (httpx + tenacity): raporty HTML, alerty błędów oraz odbiór Hevy/NOTE."""

from __future__ import annotations

import datetime as dt
import logging
import re
from typing import Any
from zoneinfo import ZoneInfo

import httpx
from tenacity import (
    before_sleep_log,
    retry,
    retry_if_exception_type,
    stop_after_attempt,
    wait_exponential_jitter,
)

from coach.config import StrengthRoutinesConfig
from coach.domain.strength import detect_routine_key
from coach.domain.telemetry import TelegramMessageRecord
from coach.exceptions import ExternalServiceError

logger = logging.getLogger(__name__)

_RE_HTML_TAGS = re.compile(r"<[^>]+>")
_NOTE_PREFIX = "note"


class _RetryableTelegramError(Exception):
    """Tymczasowy błąd Telegram API (429 lub 5xx)."""


def _strip_note_prefix(text: str) -> str:
    """Usuwa opcjonalny nagłówek `NOTE` z pierwszej linii wiadomości."""
    lines = text.splitlines()
    for idx, line in enumerate(lines):
        stripped = line.strip()
        if not stripped:
            continue
        if stripped.strip(":.,!- #*[]()\"'").lower() == _NOTE_PREFIX:
            rest = "\n".join(lines[idx + 1 :]).strip()
            return rest or text.strip()
        break
    return text.strip()


class TelegramClient:
    """Minimalny klient Telegram Bot API z wstrzykiwanym httpx.Client do testów."""

    def __init__(
        self,
        *,
        bot_token: str,
        chat_id: str,
        http_client: httpx.Client | None = None,
        timeout_sec: float = 20.0,
    ) -> None:
        self._bot_token = bot_token.strip()
        self._chat_id = str(chat_id).strip()
        self._base_url = f"https://api.telegram.org/bot{self._bot_token}"
        self._owns_client = http_client is None
        self._client = http_client or httpx.Client(timeout=timeout_sec)

    def close(self) -> None:
        if self._owns_client:
            self._client.close()

    def _request_json(self, method: str, endpoint: str, **kwargs: Any) -> dict[str, Any]:
        url = f"{self._base_url}/{endpoint}"

        @retry(
            reraise=True,
            stop=stop_after_attempt(3),
            wait=wait_exponential_jitter(initial=1.5, max=10.0),
            retry=retry_if_exception_type((_RetryableTelegramError, httpx.TransportError)),
            before_sleep=before_sleep_log(logger, logging.WARNING),
        )
        def _send() -> dict[str, Any]:
            resp = self._client.request(method, url, **kwargs)
            if resp.status_code == 429 or resp.status_code >= 500:
                raise _RetryableTelegramError(f"Telegram HTTP {resp.status_code}: {resp.text[:200]}")
            if resp.status_code >= 400:
                raise ExternalServiceError(f"Telegram HTTP {resp.status_code}: {resp.text[:300]}")
            data: dict[str, Any] = resp.json()
            if not data.get("ok"):
                raise ExternalServiceError(f"Telegram API error ({endpoint}): {data}")
            return data

        try:
            return _send()
        except ExternalServiceError:
            raise
        except Exception as exc:
            raise ExternalServiceError(f"Błąd transportowy Telegram ({endpoint}): {exc}") from exc

    def fetch_messages(
        self,
        last_update_id: int,
        tz: ZoneInfo,
        *,
        routines_cfg: StrengthRoutinesConfig | None = None,
        max_age_hours: int = 36,
    ) -> tuple[list[TelegramMessageRecord], int]:
        """
        Pobiera nowe wiadomości z czatu (Hevy + NOTE) bez przedwczesnego zatwierdzania offsetu.
        Nowy offset zostaje zapisany dopiero atomowo w PostgreSQL.
        """
        params: dict[str, Any] = {
            "timeout": 5,
            "limit": 100,
            "allowed_updates": '["message"]',
        }
        if last_update_id > 0:
            params["offset"] = last_update_id + 1

        payload = self._request_json("GET", "getUpdates", params=params)
        updates = payload.get("result") or []

        now_utc = dt.datetime.now(dt.UTC)
        max_update_id = last_update_id
        records: list[TelegramMessageRecord] = []

        for upd in updates:
            u_id = int(upd.get("update_id", 0))
            max_update_id = max(max_update_id, u_id)

            msg = upd.get("message")
            if not isinstance(msg, dict):
                continue
            if str((msg.get("chat") or {}).get("id")) != self._chat_id:
                continue

            raw_text = (msg.get("text") or msg.get("caption") or "").strip()
            if not raw_text:
                continue

            sent_at = dt.datetime.fromtimestamp(int(msg.get("date", 0)), tz=dt.UTC)
            age_hours = (now_utc - sent_at).total_seconds() / 3600.0
            if age_hours > max_age_hours:
                logger.info("Pominięto wiadomość Telegram starszą niż %dh (%.1fh).", max_age_hours, age_hours)
                continue

            first_line = next((line.strip() for line in raw_text.splitlines() if line.strip()), "")
            is_hevy = detect_routine_key(first_line, routines_cfg) is not None
            records.append(
                TelegramMessageRecord(
                    message_id=int(msg["message_id"]),
                    update_id=u_id,
                    message_date=sent_at.astimezone(tz).date(),
                    sent_at=sent_at,
                    message_kind="hevy_workout" if is_hevy else "note",
                    raw_text=raw_text if is_hevy else _strip_note_prefix(raw_text),
                )
            )

        records.sort(key=lambda r: r.sent_at)
        return records, max_update_id

    def send_html_document(self, html_bytes: bytes, filename: str, caption: str) -> None:
        """Wysyła dokument HTML z podpisem. Przy HTTP 400 (błąd tagu HTML) ponawia czystym tekstem."""
        files = {"document": (filename, html_bytes, "text/html; charset=utf-8")}
        data = {"chat_id": self._chat_id, "caption": caption, "parse_mode": "HTML"}
        try:
            self._request_json("POST", "sendDocument", data=data, files=files)
        except ExternalServiceError as exc:
            if "HTTP 400" not in str(exc):
                raise
            logger.warning("Telegram odrzucił HTML caption (400) — ponawiam bez formatowania HTML.")
            plain_data = {
                "chat_id": self._chat_id,
                "caption": _RE_HTML_TAGS.sub("", caption),
            }
            self._request_json("POST", "sendDocument", data=plain_data, files=files)

    def send_alert(self, text: str) -> None:
        """Wysyła krótki komunikat tekstowy (np. alert błędu walidacji plans/current_plan.yaml)."""
        self._request_json(
            "POST",
            "sendMessage",
            json={"chat_id": self._chat_id, "text": text[:4000]},
        )
