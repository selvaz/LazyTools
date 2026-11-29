"""Shared independent-review protocol helpers."""

from __future__ import annotations

import re

REVIEW_MARKER = "<!-- independent-review v1 -->"


def verdict(text: str) -> str:
    """Return the single protocol verdict from an independent review."""
    lines = re.findall(r"(?im)^verdict:[^\r\n]*", text)
    if len(lines) != 1 or not re.fullmatch(r"(?i)verdict:\s*(no-blocking|blocking)\s*", lines[0]):
        raise RuntimeError("independent review must provide exactly one valid verdict line")
    return lines[0].split(":", 1)[1].strip().lower()
