"""The shared "ask the minimum" preamble for every writer job.

Prompt text only: nothing here changes permission or approval logic.
"""
from __future__ import annotations

WRITER_PREAMBLE = (
    "Work autonomously and ask as little as possible. Decide routine choices yourself (names, structure, "
    "test layout, which existing helper to reuse) and record each assumption in your final report. Stop for "
    "a person only for owner-only matters: credentials or secrets, production systems or data, payments or "
    "external posts, pushes to the default branch, merges, force pushes, deletes outside your checkout, or a "
    "brief that contradicts itself. When you must ask, ask once, with every question in one message and a "
    "proposed default for each."
)

#: Separates the preamble from the task text.
_SEPARATOR = "\n\n"


def with_writer_preamble(prompt: str) -> str:
    """Prepend :data:`WRITER_PREAMBLE` once; a prompt that already starts with it is unchanged."""
    if prompt.startswith(WRITER_PREAMBLE):
        return prompt
    return WRITER_PREAMBLE + _SEPARATOR + prompt


def strip_writer_preamble(prompt: str) -> str:
    """Inverse of :func:`with_writer_preamble` (for parsing stored prompts)."""
    return prompt.removeprefix(WRITER_PREAMBLE + _SEPARATOR)


__all__ = ["WRITER_PREAMBLE", "strip_writer_preamble", "with_writer_preamble"]
