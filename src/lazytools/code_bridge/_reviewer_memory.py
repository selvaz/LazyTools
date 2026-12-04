"""Identity and settings for dispatcher reviewer memory."""

from __future__ import annotations

import re
import secrets
import time
import tomllib
from pathlib import Path

from lazytools.code_bridge import _concurrency

FOLLOW_UP = (
    "This is a re-review. First verify each finding you raised previously and mark it fixed or still open. "
    "Then review the whole current diff again for regressions and new issues."
)

AUTH_PREFIX = "code-bridge:pr-review-authorization:"
AUTH_TTL_SECONDS = 60 * 60


def authorize(store: object, review_pr: str, writer_job: str, head: str) -> str:
    """Issue a short-lived, single-use dispatcher capability for one review."""
    token = secrets.token_urlsafe(32)
    store.write(AUTH_PREFIX + token, {  # type: ignore[attr-defined]
        "review_pr": review_pr,
        "writer_job": writer_job,
        "head": head,
        "expires_at": time.time() + AUTH_TTL_SECONDS,
    })
    return token


def consume_authorization(
    store: object, token: str | None, review_pr: str, writer_job: str, head: str | None,
) -> None:
    """Consume and verify evidence that the dispatcher authorized this exact review."""
    key = AUTH_PREFIX + (token or "")
    evidence = store.read(key) if token else None  # type: ignore[attr-defined]
    expected = {"review_pr": review_pr, "writer_job": writer_job, "head": head}
    if not isinstance(evidence, dict):
        raise ValueError("Dispatcher reviewer memory requires valid authorization for this PR, writer, and head")
    valid = (
        evidence.get("consumed") is not True
        and all(evidence.get(name) == value for name, value in expected.items())
        and isinstance(evidence.get("expires_at"), (int, float))
        and evidence["expires_at"] >= time.time()
    )
    consumed = {**evidence, "consumed": True}
    if not valid or not store.compare_and_swap(key, evidence, consumed):  # type: ignore[attr-defined]
        raise ValueError("Dispatcher reviewer memory requires valid authorization for this PR, writer, and head")


def revoke_authorization(store: object, token: str) -> None:
    """Remove an unused or consumed dispatcher capability."""
    store.delete(AUTH_PREFIX + token)  # type: ignore[attr-defined]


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
