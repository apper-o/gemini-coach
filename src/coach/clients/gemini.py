"""Klient Google Gemini oparty na Interactions API (`client.interactions.create`)."""

from __future__ import annotations

import logging
from typing import Any, Literal

import httpx
from google import genai
from google.genai import types
from pydantic import BaseModel, ValidationError
from tenacity import (
    RetryCallState,
    retry,
    retry_if_exception,
    stop_after_attempt,
    wait_exponential_jitter,
)

from coach.domain.contracts import LLMResult
from coach.exceptions import ExternalServiceError

logger = logging.getLogger(__name__)

ThinkingLevelName = Literal["minimal", "low", "medium", "high"]
_RETRYABLE_HTTP_CODES = frozenset({408, 429, 500, 502, 503, 504})
_MAX_RETRY_AFTER_SEC = 120.0
_MAX_INVALID_OUTPUT_ATTEMPTS = 2
_RETRYABLE_ERROR_CLASS_NAMES = frozenset(
    {
        "APITimeoutError",
        "APIConnectionError",
        "TimeoutException",
        "TransportError",
    }
)
_GRAMMAR_HEAVY_KEYS = frozenset(
    {
        "minItems",
        "maxItems",
        "minLength",
        "maxLength",
        "minimum",
        "maximum",
        "exclusiveMinimum",
        "exclusiveMaximum",
        "format",
    }
)


def _simplify_json_schema(node: Any) -> Any:
    """Usuwa ograniczenia (np. minItems=28, format=date), które przepełniają gramatykę serwera; Pydantic waliduje je po odbiorze."""
    if isinstance(node, dict):
        return {
            k: _simplify_json_schema(v)
            for k, v in node.items()
            if k not in _GRAMMAR_HEAVY_KEYS
        }
    if isinstance(node, list):
        return [_simplify_json_schema(item) for item in node]
    return node


class _InvalidModelOutputError(Exception):
    """Wewnętrzny błąd sygnalizujący pustą lub niezgodną ze schematem odpowiedź modelu."""


def _get_http_status_code(exc: BaseException | None) -> int | None:
    """Wyciąga kod statusu HTTP niezależnie od typu błędu SDK (`status_code`, `code`, `response`)."""
    if exc is None:
        return None
    for attr in ("status_code", "code"):
        val = getattr(exc, attr, None)
        if isinstance(val, int):
            return val
    resp = getattr(exc, "response", None)
    status = getattr(resp, "status_code", None)
    return int(status) if isinstance(status, int) else None


def _is_retryable_gemini_error(exc: BaseException) -> bool:
    """Ponawia wyłącznie błędy przejściowe (408/429 krótkie/5xx/sieć/timeout/błąd JSON), nigdy 4xx ani limit dzienny."""
    if isinstance(exc, (_InvalidModelOutputError, TimeoutError, ConnectionError, httpx.TransportError)):
        return True
    status_code = _get_http_status_code(exc)
    if status_code == 429:
        retry_after = _extract_retry_after_sec(exc)
        is_daily_quota = (
            (retry_after is not None and retry_after > _MAX_RETRY_AFTER_SEC)
            or "per day" in str(exc).lower()
        )
        return not is_daily_quota
    if status_code is not None:
        return status_code in _RETRYABLE_HTTP_CODES
    # Interactions API (`google-genai` _gaos / httpx2) rzuca własne APITimeoutError / APIConnectionError
    # nie dziedziczące z Pythonowego TimeoutError ani httpx.TransportError (ze status_code=None).
    return any(cls.__name__ in _RETRYABLE_ERROR_CLASS_NAMES for cls in type(exc).__mro__)


def _extract_retry_after_sec(exc: BaseException | None) -> float | None:
    """Odczytuje nagłówek HTTP `Retry-After` (w sekundach), jeśli serwer Gemini go zwrócił."""
    if exc is None:
        return None
    response = getattr(exc, "response", None)
    headers = getattr(response, "headers", None)
    if not headers:
        return None
    raw = headers.get("retry-after") or headers.get("Retry-After")
    if not raw:
        return None
    try:
        seconds = float(str(raw).strip())
        return seconds if seconds > 0 else None
    except ValueError:
        return None


class _WaitWithRetryAfter:
    """Exponential backoff + jitter z respektowaniem serwerowego nagłówka `Retry-After`."""

    def __init__(self, *, initial: float, max_wait: float) -> None:
        self._exp = wait_exponential_jitter(initial=initial, max=max_wait)
        self._max_wait = max_wait

    def __call__(self, retry_state: RetryCallState) -> float:
        base_wait = float(self._exp(retry_state))
        exc = retry_state.outcome.exception() if retry_state.outcome else None
        retry_after = _extract_retry_after_sec(exc)
        if retry_after is not None:
            return min(max(base_wait, retry_after), max(self._max_wait, _MAX_RETRY_AFTER_SEC))
        return base_wait


class GeminiClient:
    """
    Klient Google AI Studio korzystający z zalecanego Interactions API (`client.interactions.create`)
    z wymuszonym schematem JSON (`response_format`), `thinking_level` i `store=False`.
    """

    def __init__(
        self,
        *,
        api_key: str,
        default_model: str = "gemini-helium",
        thinking_level: ThinkingLevelName = "low",
        timeout_sec: float = 180.0,
        max_attempts: int = 8,
        retry_max_wait_sec: float = 45.0,
        sdk_client: Any | None = None,
    ) -> None:
        self._default_model = default_model.strip()
        self._thinking_level = thinking_level
        self._timeout_sec = timeout_sec
        self._max_attempts = max(1, max_attempts)
        self._retry_max_wait_sec = retry_max_wait_sec
        self._client = sdk_client or genai.Client(
            api_key=api_key,
            http_options=types.HttpOptions(
                timeout=round(timeout_sec * 1000),
                retry_options=types.HttpRetryOptions(attempts=1),
            ),
        )

    def generate_structured[T: BaseModel](
        self,
        prompt: str,
        response_schema: type[T],
        *,
        model: str | None = None,
    ) -> LLMResult[T]:
        target_model = (model or self._default_model).strip()
        response_format = {
            "type": "text",
            "mime_type": "application/json",
            "schema": _simplify_json_schema(response_schema.model_json_schema()),
        }
        generation_config = {"thinking_level": self._thinking_level}

        def _log_retry(state: RetryCallState) -> None:
            exc = state.outcome.exception() if state.outcome else None
            sleep_sec = state.next_action.sleep if state.next_action else 0.0
            logger.warning(
                "Gemini %s — próba %d/%d nie powiodła się (%s). Ponawiam za %.1fs...",
                target_model,
                state.attempt_number,
                self._max_attempts,
                exc,
                sleep_sec,
            )

        invalid_outputs = 0

        @retry(
            reraise=True,
            stop=stop_after_attempt(self._max_attempts),
            wait=_WaitWithRetryAfter(initial=5.0, max_wait=self._retry_max_wait_sec),
            retry=retry_if_exception(_is_retryable_gemini_error),
            before_sleep=_log_retry,
        )
        def _invoke() -> LLMResult[T]:
            nonlocal invalid_outputs
            interaction = self._client.interactions.create(
                model=target_model,
                input=prompt,
                response_format=response_format,
                generation_config=generation_config,
                store=False,
                timeout=self._timeout_sec,
            )
            raw_text = getattr(interaction, "output_text", None)
            if not isinstance(raw_text, str) or not raw_text.strip():
                msg = f"Model {target_model} zwrócił pustą odpowiedź (status={getattr(interaction, 'status', None)})."
                invalid_outputs += 1
                if invalid_outputs >= _MAX_INVALID_OUTPUT_ATTEMPTS:
                    raise ExternalServiceError(f"Wywołanie Gemini ({target_model}) nie powiodło się: {msg}")
                raise _InvalidModelOutputError(msg)
            try:
                parsed = response_schema.model_validate_json(raw_text)
            except ValidationError as exc:
                msg = f"Odpowiedź {target_model} nie spełnia schematu {response_schema.__name__}: {exc}"
                invalid_outputs += 1
                if invalid_outputs >= _MAX_INVALID_OUTPUT_ATTEMPTS:
                    raise ExternalServiceError(f"Wywołanie Gemini ({target_model}) nie powiodło się: {msg}") from exc
                raise _InvalidModelOutputError(msg) from exc

            usage = getattr(interaction, "usage", None)
            prompt_tokens = getattr(usage, "total_input_tokens", None) if usage else None
            output_tokens = getattr(usage, "total_output_tokens", None) if usage else None
            thought_tokens = getattr(usage, "total_thought_tokens", None) if usage else None
            logger.info(
                "Gemini OK (model=%s, thinking=%s, input=%s, output=%s, thought=%s)",
                target_model,
                self._thinking_level,
                prompt_tokens,
                output_tokens,
                thought_tokens,
            )
            return LLMResult(
                data=parsed,
                model=target_model,
                prompt_tokens=prompt_tokens,
                output_tokens=output_tokens,
                raw_text=raw_text,
            )

        try:
            return _invoke()
        except ExternalServiceError:
            raise
        except Exception as exc:
            raise ExternalServiceError(
                f"Wywołanie Gemini ({target_model}) nie powiodło się: {exc}"
            ) from exc
