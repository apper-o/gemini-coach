"""Czysty renderer szablonów promptów Jinja2 z katalogu src/coach/prompts/."""

from __future__ import annotations

import json
from pathlib import Path

from jinja2 import Environment, FileSystemLoader, StrictUndefined

from coach.domain.contracts import DailyAuditContext, MesocyclePlanContext

_PROMPTS_DIR = Path(__file__).parent
_ENV = Environment(
    loader=FileSystemLoader(str(_PROMPTS_DIR)),
    undefined=StrictUndefined,
    autoescape=False,
    trim_blocks=True,
    lstrip_blocks=True,
)


def _compact_json(data: dict[str, object]) -> str:
    return json.dumps(data, ensure_ascii=False, separators=(",", ":"))


def render_daily_prompt(context: DailyAuditContext) -> str:
    """Renderuje zwięzły prompt dla trybu `daily` (wyłącznie ustrukturyzowany kontekst)."""
    template = _ENV.get_template("daily_audit.j2")
    payload_json = _compact_json(context.model_dump(mode="json", exclude_none=True))
    return template.render(ctx=context, payload_json=payload_json).strip()


def render_plan_prompt(context: MesocyclePlanContext) -> str:
    """Renderuje prompt dla trybu `plan` (4-tygodniowy mezocykl)."""
    template = _ENV.get_template("mesocycle_plan.j2")
    payload_json = _compact_json(context.model_dump(mode="json", exclude_none=True))
    return template.render(ctx=context, payload_json=payload_json).strip()
