"""Testy jednostkowe klienta Google Gemini (Interactions API, Structured Outputs i retry)."""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any

import pytest

from coach.clients.gemini import GeminiClient, _extract_retry_after_sec, _simplify_json_schema
from coach.domain.contracts import DailyAuditOutput, MesocyclePlanOutput
from coach.exceptions import ExternalServiceError


def _valid_daily_output_json() -> str:
    return json.dumps(
        {
            "workout_classification": "Interwał VO2max 5x800m",
            "adherence_status": "modified_justified",
            "override_evaluation": {
                "is_justified": True,
                "verdict": "Rozsądne przesunięcie akcentu po dniu wolnym.",
                "impact_on_mesocycle": "Wymaga korekty jutrzejszego Long Runu do Z1.",
            },
            "strengths": ["Stabilny GCT 205-215 ms w tempie Z5."],
            "issues": [],
            "physiological_context": "HRV powyżej bazy potwierdza dobrą gotowość.",
            "summary_and_adaptation": "Mocny bodziec VO2max pod 800m.",
            "muscular_drain": "Wysokie zmęczenie włókien szybkokurczliwych.",
            "ans_balance": "Spadek Body Battery do 34/100 po akcencie.",
            "evening_protocol": {
                "nutrition_and_hydration": "Kolacja 1.2 g/kg CHO + 500 ml elektrolitów.",
                "add_or_extend": ["Soleus Wall Stretch"],
                "skip_or_shorten": ["Rolowanie powięziowe (SMR)"],
                "sleep_hygiene": "Child's Pose 2 min + oddech 4-7-8.",
            },
            "next_day_decision": {
                "decision": "tactical_adjust",
                "directive": "9.5 km w Z1/niskim Z2 (HR < 145 bpm).",
                "motor_or_tactical_cue": "Luźna kadencja, zero przyspieszania.",
                "physiological_rationale": "Ochrona tkanek po przeniesionym akcencie Z5.",
            },
        },
        ensure_ascii=False,
    )


class _FakeStatusError(Exception):
    def __init__(self, status_code: int, message: str = "err", headers: dict[str, str] | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.response = SimpleNamespace(status_code=status_code, headers=headers or {})


class _FakeInteractions:
    def __init__(self, responses: list[Any]) -> None:
        self._responses = responses
        self.calls = 0
        self.last_kwargs: dict[str, Any] = {}

    def create(self, **kwargs: Any) -> Any:
        self.calls += 1
        self.last_kwargs = kwargs
        item = self._responses[min(self.calls - 1, len(self._responses) - 1)]
        if isinstance(item, BaseException):
            raise item
        return item


def _ok_interaction(text: str, inp: int = 1200, out: int = 450, thought: int = 80) -> SimpleNamespace:
    return SimpleNamespace(
        status="completed",
        output_text=text,
        usage=SimpleNamespace(
            total_input_tokens=inp,
            total_output_tokens=out,
            total_thought_tokens=thought,
        ),
    )


def test_gemini_interactions_structured_output_success_and_token_metadata() -> None:
    fake_interactions = _FakeInteractions([_ok_interaction(_valid_daily_output_json())])
    client = GeminiClient(
        api_key="dummy",
        default_model="gemini-helium",
        thinking_level="low",
        sdk_client=SimpleNamespace(interactions=fake_interactions),
    )

    res = client.generate_structured("prompt", DailyAuditOutput)
    assert res.model == "gemini-helium"
    assert res.data.adherence_status == "modified_justified"
    assert res.data.next_day_decision.decision == "tactical_adjust"
    assert res.prompt_tokens == 1200
    assert res.output_tokens == 450
    assert fake_interactions.calls == 1
    assert fake_interactions.last_kwargs["store"] is False
    assert fake_interactions.last_kwargs["generation_config"] == {"thinking_level": "low"}
    assert fake_interactions.last_kwargs["response_format"]["mime_type"] == "application/json"
    assert fake_interactions.last_kwargs["timeout"] == 180.0


def test_gemini_retries_sdk_timeout_and_connection_errors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("time.sleep", lambda _s: None)

    class APITimeoutError(Exception):
        status_code = None

    class APIConnectionError(Exception):
        status_code = None

    fake_interactions = _FakeInteractions(
        [
            APITimeoutError("Request timed out. This is a client-side timeout."),
            APIConnectionError("Connection error."),
            _ok_interaction(_valid_daily_output_json()),
        ]
    )
    client = GeminiClient(
        api_key="dummy",
        sdk_client=SimpleNamespace(interactions=fake_interactions),
    )

    res = client.generate_structured("prompt", DailyAuditOutput)
    assert res.data.workout_classification == "Interwał VO2max 5x800m"
    assert fake_interactions.calls == 3


def test_gemini_retries_transient_503_and_invalid_json_then_succeeds(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("time.sleep", lambda _s: None)
    fake_interactions = _FakeInteractions(
        [
            _FakeStatusError(503, "UNAVAILABLE"),
            _ok_interaction("{not-valid-json"),
            _ok_interaction(_valid_daily_output_json()),
        ]
    )
    client = GeminiClient(
        api_key="dummy",
        sdk_client=SimpleNamespace(interactions=fake_interactions),
    )

    res = client.generate_structured("prompt", DailyAuditOutput)
    assert res.data.workout_classification == "Interwał VO2max 5x800m"
    assert fake_interactions.calls == 3


def test_gemini_does_not_retry_permanent_400_401_403_404(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("time.sleep", lambda _s: None)
    for code in (400, 401, 403, 404):
        fake_interactions = _FakeInteractions([_FakeStatusError(code, "permanent")])
        client = GeminiClient(
            api_key="dummy",
            max_attempts=4,
            sdk_client=SimpleNamespace(interactions=fake_interactions),
        )
        with pytest.raises(ExternalServiceError):
            client.generate_structured("prompt", DailyAuditOutput)
        assert fake_interactions.calls == 1


def test_extract_retry_after_header_from_error() -> None:
    err = _FakeStatusError(503, "high demand", headers={"Retry-After": "18"})
    assert _extract_retry_after_sec(err) == 18.0
    assert _extract_retry_after_sec(_FakeStatusError(503)) is None


def test_gemini_fails_fast_on_daily_quota_429_instead_of_sleeping_hours(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    slept: list[float] = []
    monkeypatch.setattr("time.sleep", slept.append)
    daily_limit_err = _FakeStatusError(
        429,
        "Rate limit exceeded (limit: 20 requests per day on Free Tier).",
        headers={"Retry-After": "35663"},
    )
    fake_interactions = _FakeInteractions([daily_limit_err])
    client = GeminiClient(
        api_key="dummy",
        max_attempts=8,
        sdk_client=SimpleNamespace(interactions=fake_interactions),
    )

    with pytest.raises(ExternalServiceError, match="20 requests per day"):
        client.generate_structured("prompt", DailyAuditOutput)
    assert fake_interactions.calls == 1
    assert slept == []


def test_gemini_limits_invalid_schema_retries_to_preserve_quota(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("time.sleep", lambda _s: None)
    fake_interactions = _FakeInteractions([_ok_interaction("{}")])
    client = GeminiClient(
        api_key="dummy",
        max_attempts=8,
        sdk_client=SimpleNamespace(interactions=fake_interactions),
    )

    with pytest.raises(ExternalServiceError, match="nie spełnia schematu"):
        client.generate_structured("prompt", DailyAuditOutput)
    assert fake_interactions.calls == 2


def test_simplify_json_schema_strips_grammar_heavy_bounds() -> None:
    simplified = _simplify_json_schema(MesocyclePlanOutput.model_json_schema())
    serialized = json.dumps(simplified)
    for forbidden in ("minItems", "maxItems", "minimum", "maximum", '"format"'):
        assert forbidden not in serialized
    assert "properties" in simplified


def test_daily_audit_output_accepts_flexible_list_and_text_lengths() -> None:
    payload = json.loads(_valid_daily_output_json())
    payload["strengths"] = ["Punkt 1", "Punkt 2", "Punkt 3"]
    payload["issues"] = [
        {
            "category": "pacing",
            "title": f"Issue {i}",
            "diagnosis": "Opis",
            "correction": "Korekta",
        }
        for i in range(4)
    ]
    payload["override_evaluation"]["verdict"] = "A" * 500
    payload["override_evaluation"]["impact_on_mesocycle"] = "B" * 500
    payload["evening_protocol"]["add_or_extend"] = ["Ex 1", "Ex 2", "Ex 3", "Ex 4"]
    payload["evening_protocol"]["skip_or_shorten"] = ["Skip 1", "Skip 2", "Skip 3", "Skip 4"]

    parsed = DailyAuditOutput.model_validate(payload)
    assert len(parsed.strengths) == 3
    assert len(parsed.issues) == 4
    assert len(parsed.evening_protocol.add_or_extend) == 4
