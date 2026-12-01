"""Temporary trial module (pipeline test). Not used by anything; this pull request will be closed."""

from __future__ import annotations


def clamp(value: int, low: int, high: int) -> int:
    """Return ``value`` limited to the inclusive range ``[low, high]``."""
    if value < low:
        return low
    if value > high:
        return high
    return value
