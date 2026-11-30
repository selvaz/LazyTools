"""Normalize engine-reported usage for durable code-bridge job records."""

from __future__ import annotations

from typing import Any


def _integer(value: Any) -> int:
    return value if type(value) is int and value >= 0 else 0


def claude_message_usage(message: Any) -> tuple[dict[str, int], float | None]:
    """Return additive usage from an SDK assistant message and result cost."""
    usage = getattr(message, "usage", None)
    values = usage if isinstance(usage, dict) else {}
    tokens: dict[str, int] = {}
    if type(message).__name__ == "AssistantMessage":
        tokens = {
            "input_tokens": _integer(values.get("input_tokens")),
            "cache_creation_input_tokens": _integer(values.get("cache_creation_input_tokens")),
            "cache_read_input_tokens": _integer(values.get("cache_read_input_tokens")),
            "output_tokens": _integer(values.get("output_tokens")),
        }
    raw_cost = getattr(message, "total_cost_usd", None)
    cost = float(raw_cost) if isinstance(raw_cost, (int, float)) and not isinstance(raw_cost, bool) and raw_cost >= 0 else None
    return tokens, cost


def envelope_usage(engine: str, metadata: Any) -> dict[str, int]:
    """Read one turn's engine totals from its LazyBridge envelope metadata."""
    if engine == "claude":
        return {
            "input_tokens": _integer(getattr(metadata, "input_tokens", 0)),
            "cache_creation_input_tokens": _integer(getattr(metadata, "cache_creation_input_tokens", 0)),
            "cache_read_input_tokens": _integer(getattr(metadata, "cache_read_input_tokens", 0)),
            "output_tokens": _integer(getattr(metadata, "output_tokens", 0)),
        }
    return {
        "input_tokens": _integer(getattr(metadata, "input_tokens", 0)),
        "cached_input_tokens": _integer(getattr(metadata, "cache_read_input_tokens", 0)),
        "output_tokens": _integer(getattr(metadata, "output_tokens", 0)),
        "reasoning_tokens": _integer(getattr(metadata, "reasoning_tokens", 0)),
    }


def add_usage(total: dict[str, int], usage: dict[str, int]) -> None:
    for name, value in usage.items():
        total[name] = total.get(name, 0) + value


__all__ = ["add_usage", "claude_message_usage", "envelope_usage"]
