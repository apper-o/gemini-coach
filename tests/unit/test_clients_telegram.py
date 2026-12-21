"""Testy jednostkowe klienta Telegram na httpx.MockTransport (100% offline)."""

from __future__ import annotations

import datetime as dt
from pathlib import Path
from zoneinfo import ZoneInfo

import httpx
import pytest

from coach.clients.telegram import TelegramClient
from coach.config import load_all_configs


def test_telegram_fetch_messages_classifies_hevy_and_note_in_local_timezone() -> None:
    configs = load_all_configs(Path("config"))
    tz = ZoneInfo("Europe/Warsaw")

    # 23:30 UTC -> 00:30 kolejnego dnia w Europe/Warsaw (test poprawki strefy czasowej!)
    recent_ts = int(dt.datetime.now(dt.UTC).timestamp()) - 300
    stale_ts = int(dt.datetime.now(dt.UTC).timestamp()) - 48 * 3600

    seen_urls: list[str] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        seen_urls.append(str(request.url))
        return httpx.Response(
            200,
            json={
                "ok": True,
                "result": [
                    {
                        "update_id": 501,
                        "message": {
                            "message_id": 10,
                            "chat": {"id": 999999},  # inny czat -> ignorowany
                            "date": recent_ts,
                            "text": "Intruz",
                        },
                    },
                    {
                        "update_id": 502,
                        "message": {
                            "message_id": 11,
                            "chat": {"id": 12345},
                            "date": stale_ts,  # starsza niż 36h -> ignorowana
                            "text": "Stara notatka",
                        },
                    },
                    {
                        "update_id": 503,
                        "message": {
                            "message_id": 12,
                            "chat": {"id": 12345},
                            "date": recent_ts,
                            "text": "fbw A\nBench Press (Barbell)\nSet 1: 75 kg x 6",
                        },
                    },
                    {
                        "update_id": 504,
                        "message": {
                            "message_id": 13,
                            "chat": {"id": 12345},
                            "date": recent_ts + 60,
                            "text": "NOTE\nLekkie zmęczenie po pracy",
                        },
                    },
                ],
            },
        )

    http = httpx.Client(transport=httpx.MockTransport(_handler))
    tg = TelegramClient(bot_token="secret", chat_id="12345", http_client=http)

    messages, max_uid = tg.fetch_messages(500, tz, routines_cfg=configs.strength_routines)
    assert max_uid == 504
    assert len(seen_urls) == 1  # brak drugiego przedwczesnego wywołania ack!
    assert "offset=501" in seen_urls[0]

    assert len(messages) == 2
    assert messages[0].message_kind == "hevy_workout"
    assert messages[1].message_kind == "note"
    assert messages[1].raw_text == "Lekkie zmęczenie po pracy"
    expected_local_date = dt.datetime.fromtimestamp(recent_ts, tz=dt.UTC).astimezone(tz).date()
    assert messages[0].message_date == expected_local_date


def test_telegram_send_document_retries_503_and_falls_back_only_on_400(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("time.sleep", lambda _s: None)
    attempts = 0
    seen_parse_modes: list[bool] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        body = request.read()
        seen_parse_modes.append(b'name="parse_mode"' in body)
        if attempts == 1:
            return httpx.Response(503, text="Service Unavailable")
        if attempts == 2:
            return httpx.Response(400, text="Bad Request: can't parse entities")
        return httpx.Response(200, json={"ok": True, "result": {"message_id": 77}})

    http = httpx.Client(transport=httpx.MockTransport(_handler))
    tg = TelegramClient(bot_token="secret", chat_id="12345", http_client=http)

    tg.send_html_document(b"<html>ok</html>", "raport.html", "<b>Niepoprawny <tag")
    assert attempts == 3
    assert seen_parse_modes == [True, True, False]


def test_telegram_send_alert_posts_to_send_message() -> None:
    captured: list[str] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path.endswith("/sendMessage")
        captured.append(request.read().decode("utf-8"))
        return httpx.Response(200, json={"ok": True, "result": {"message_id": 88}})

    http = httpx.Client(transport=httpx.MockTransport(_handler))
    tg = TelegramClient(bot_token="secret", chat_id="12345", http_client=http)
    tg.send_alert("Błąd YAML w plans/current_plan.yaml (linia 42)")

    assert len(captured) == 1
    assert "linia 42" in captured[0]
