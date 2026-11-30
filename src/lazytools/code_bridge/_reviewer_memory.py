"""Stable reviewer sessions and follow-up instructions for review rounds."""

from __future__ import annotations

import hashlib
import re
import tomllib
from pathlib import Path

from lazytools.code_bridge import _concurrency

FOLLOW_UP = (
    "This is a re-review. First verify each finding you raised previously and mark it fixed or still open. "
    "Then review the whole current diff again for regressions and new issues."
)


def enabled(path: Path | None = None) -> bool:
    """Return the configured ``[review] memory`` value (true by default)."""
    path = path or _concurrency.config_path()
    if not path.is_file():
        return True
    data = tomllib.loads(path.read_text(encoding="utf-8"))
    table = data.get("review", {})
    if not isinstance(table, dict):
        raise ValueError(f"{path}: [review] must be a table")
    unknown = table.keys() - {"memory"}
    if unknown:
        raise ValueError(f"{path}: [review] unknown keys: {sorted(unknown)}")
    value = table.get("memory", True)
    if not isinstance(value, bool):
        raise ValueError(f"{path}: [review] memory must be true or false")
    return value


def session(repo: str, identity: str | int) -> str:
    """Build the one portable session alias used for a PR or pre-PR task."""
    parts = re.sub(r"[^a-z0-9]+", "-", f"{repo}-{identity}".casefold()).strip("-")
    alias = f"review-{parts}"
    if len(alias) <= 64:
        return alias
    digest = hashlib.sha256(alias.encode("utf-8")).hexdigest()[:12]
    return f"{alias[:51]}-{digest}"


def assert_not_writer(reviewer_session: str, writer_session: str | None) -> None:
    """Refuse accidental writer/reviewer conversation reuse."""
    if writer_session and reviewer_session == writer_session:
        raise AssertionError("reviewer session must never be the writer session")
