from __future__ import annotations

from typing import Any, Optional

_VALID_LEVELS = {"MINIMAL", "LOW", "MEDIUM", "HIGH", "XHIGH"}


def is_legacy_thinking_budget_model(model: str) -> bool:
    """Only Gemini 2.5 models use numeric thinking_budget; Gemini 3.5+ / 4 use thinking_level."""
    lowered = (model or "").lower()
    return "2.5" in lowered


def budget_to_thinking_level(budget: int) -> str:
    if budget <= 0:
        return "MINIMAL"
    if budget <= 512:
        return "LOW"
    if budget <= 2048:
        return "MEDIUM"
    return "HIGH"


def resolve_thinking_level(level: Optional[str] = None, budget: Optional[int] = None, default: str = "LOW") -> str:
    if level:
        normalized = level.strip().upper()
        if normalized in _VALID_LEVELS:
            return normalized
    if budget is not None:
        return budget_to_thinking_level(budget)
    return default.strip().upper() if default.strip().upper() in _VALID_LEVELS else "LOW"


def build_thinking_config(
    model: str,
    *,
    level: Optional[str] = None,
    budget: Optional[int] = None,
    default_level: str = "LOW",
) -> Any:
    """Build a google.genai.types.ThinkingConfig compatible with Gemini 3.5/4 (thinking_level) and 2.5 (thinking_budget)."""
    from google.genai import types

    if is_legacy_thinking_budget_model(model):
        if budget is not None:
            return types.ThinkingConfig(thinking_budget=int(budget))
        # Map level back to a safe 2.5 budget
        lvl = resolve_thinking_level(level=level, default=default_level)
        lvl_map = {"MINIMAL": 0, "LOW": 256, "MEDIUM": 512, "HIGH": 2048, "XHIGH": 4096}
        return types.ThinkingConfig(thinking_budget=lvl_map.get(lvl, 0))

    resolved = resolve_thinking_level(level=level, budget=budget, default=default_level)
    return types.ThinkingConfig(thinking_level=types.ThinkingLevel(resolved))
