"""Proste logowanie strukturalne (JSON w CI, czytelny tekst lokalnie)."""

from __future__ import annotations

import json
import logging
import os
import sys
from datetime import UTC, datetime


class _JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, object] = {
            "ts": datetime.now(UTC).isoformat(timespec="seconds"),
            "level": record.levelname,
            "logger": record.name,
            "msg": record.getMessage(),
        }
        if record.exc_info:
            payload["exc"] = self.formatException(record.exc_info)
        return json.dumps(payload, ensure_ascii=False)


def configure_logging(level: str = "INFO", json_format: bool | None = None) -> None:
    """Konfiguruje root logger. Wywoływane jawnie na starcie CLI, nie przy imporcie."""
    use_json = (
        json_format
        if json_format is not None
        else os.getenv("GITHUB_ACTIONS", "").lower() == "true"
        or os.getenv("LOG_FORMAT", "").lower() == "json"
    )

    handler = logging.StreamHandler(sys.stderr)
    if use_json:
        handler.setFormatter(_JsonFormatter())
    else:
        handler.setFormatter(
            logging.Formatter("%(asctime)s %(levelname)-8s %(name)s: %(message)s", "%H:%M:%S")
        )

    numeric_level = getattr(logging, level.upper(), logging.INFO)
    root = logging.getLogger()
    root.handlers.clear()
    root.setLevel(numeric_level)
    root.addHandler(handler)
    # Wycisza nadmiarowe logi INFO z klientów httpx/httpx2 (ogranicza szum i ryzyko logowania URL)
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpx2").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)
