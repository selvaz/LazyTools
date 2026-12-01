"""Identity and settings for dispatcher reviewer memory."""

from __future__ import annotations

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


def pr_number(repo: str, url: str) -> int:
    """Identify a GitHub PR in the repository the dispatcher is reviewing."""
    match = re.fullmatch(r"https://github\.com/([\w.-]+/[\w.-]+)/pull/([1-9][0-9]*)/?", url, re.ASCII | re.I)
    if not match or match[1].casefold() != repo.casefold():
        raise ValueError(f"PR URL {url!r} does not identify a pull request in {repo}")
    return int(match[2])
