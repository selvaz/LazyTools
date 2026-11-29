"""Reading each engine's quota, and never raising while doing it.

Ported from ``lazyceo.quota``, mechanism only -- this module already had no
CEO policy in it: it reads ``lazybridge.engines.codex.usage``/
``lazybridge.engines.claude_code.usage`` (LazyBridge primitives, unchanged)
and hides provider differences behind one shape, same as before.

The cache exists because admission is consulted on every delegation while
the underlying numbers move in minutes, not milliseconds.
"""

from __future__ import annotations

import asyncio
import queue
import re
import threading
from datetime import UTC, datetime

from lazytools.projects.admission import Engine, TelemetryReading, WindowReading

CACHE_SECONDS = 60.0

CODEX_SOURCE = "codex app-server account/rateLimits/read"
CLAUDE_SOURCE = "claude code /usage report"

_cache: dict[Engine, TelemetryReading] = {}
_locks: dict[Engine, asyncio.Lock] = {}


async def _read_codex(now: datetime) -> TelemetryReading:
    try:
        from lazybridge.engines.codex.usage import fetch_codex_usage

        snapshot = await fetch_codex_usage()
    except Exception as exc:
        return TelemetryReading(engine="codex", source=CODEX_SOURCE, observed_at=now, error=f"{type(exc).__name__}: {exc}")

    windows = tuple(
        WindowReading(
            window_id=f"{window.limit_id}/{window.window_duration_minutes}m",
            used_percent=window.used_percent,
            duration_minutes=window.window_duration_minutes,
            resets_at=window.resets_at,
        )
        for window in snapshot.windows
    )
    if not windows:
        return TelemetryReading(
            engine="codex", source=CODEX_SOURCE, observed_at=now, error="the App Server answered with no usage window"
        )
    return TelemetryReading(engine="codex", source=CODEX_SOURCE, observed_at=now, windows=windows)


#: Claude's rolling session limit window.
CLAUDE_SESSION_MINUTES = 5 * 60

CLAUDE_LOGIN_FIX = "run claude then /login in a terminal"
_CLAUDE_AUTH_RE = re.compile(r"authenticate|oauth|login|expired", re.IGNORECASE)
_CLAUDE_AUTH_SCHEME_RE = re.compile(r"(?i)\b(?:bearer|basic)\s+\S+")
_CLAUDE_SECRET_RE = re.compile(
    r'''(?i)(["']?\b[A-Za-z0-9_]*(?:token|api[_-]?key|secret|password|authorization|session[_-]?id|cookie)["']?\s*[:=]\s*)("[^"]*"|'[^']*'|[^"'\s,}]+)'''
)


def _redact_report(text: str) -> str:
    text = _CLAUDE_AUTH_SCHEME_RE.sub("[redacted]", text)
    def redact(match: re.Match[str]) -> str:
        value = match.group(2)
        quote = value[0] if value[0] in "\"'" else ""
        return f"{match.group(1)}{quote}[redacted]{quote}"

    return _CLAUDE_SECRET_RE.sub(redact, text)


def _zero_usage_report(text: str) -> bool:
    """Recognise the SDK's auth-failure fallback: usage/cost rows, all zero."""
    lines = [line for line in text.splitlines() if re.search(r"usage|cost", line, re.IGNORECASE)]
    numbers = [re.findall(r"(?<![A-Za-z])\d+(?:\.\d+)?", line) for line in lines]
    return bool(lines) and all(values and all(float(value) == 0 for value in values) for values in numbers)


def _claude_auth_error(detail: str) -> str:
    safe = _redact_report(detail).replace("\n", " ").strip()[:200]
    suffix = f" ({safe})" if safe else ""
    return f"claude_auth_expired: {CLAUDE_LOGIN_FIX}{suffix}"


async def _read_claude(now: datetime) -> TelemetryReading:
    try:
        from lazybridge.engines.claude_code.usage import fetch_claude_usage

        snapshot = await fetch_claude_usage()
    except Exception as exc:
        detail = f"{type(exc).__name__}: {exc}"
        error = _claude_auth_error(detail) if _CLAUDE_AUTH_RE.search(detail) else _redact_report(detail)
        return TelemetryReading(engine="claude_code", source=CLAUDE_SOURCE, observed_at=now, error=error)

    windows: list[WindowReading] = []
    # The short session window is read too, as Codex's 5-hour window already
    # is: it is the one that runs out first under a burst of delegated work,
    # and a brake that sees only the weekly figure admits that burst blind.
    session = getattr(snapshot, "session", None)
    session_used = getattr(session, "used_percent", None)
    if session_used is not None:
        windows.append(
            WindowReading(
                window_id="session",
                used_percent=float(session_used),
                duration_minutes=CLAUDE_SESSION_MINUTES,
                resets_at=getattr(session, "resets_at", None),
            )
        )
    for label, window in (getattr(snapshot, "weekly", None) or {}).items():
        used = getattr(window, "used_percent", None)
        if used is None:
            continue
        windows.append(
            WindowReading(
                window_id=f"weekly/{label}",
                used_percent=float(used),
                duration_minutes=7 * 24 * 60,
                resets_at=getattr(window, "resets_at", None),
            )
        )
    if not windows:
        raw = str(getattr(snapshot, "raw_text", "") or "")
        if _CLAUDE_AUTH_RE.search(raw) or ("%" not in raw and _zero_usage_report(raw)):
            error = _claude_auth_error(raw)
        elif raw.strip():
            excerpt = _redact_report(raw).replace("\n", " ").strip()[:200]
            error = f"claude_usage_unparsed: {excerpt}"
        else:
            error = "no session or weekly percentage could be parsed out of the usage report"
        return TelemetryReading(
            engine="claude_code", source=CLAUDE_SOURCE, observed_at=now, error=error
        )
    return TelemetryReading(engine="claude_code", source=CLAUDE_SOURCE, observed_at=now, windows=tuple(windows))


_READERS = {"codex": _read_codex, "claude_code": _read_claude}


async def read_quota(engine: Engine, *, now: datetime | None = None, cache_seconds: float = CACHE_SECONDS) -> TelemetryReading:
    """The current reading for one engine, cached briefly."""
    moment = now or datetime.now(UTC)
    cached = _cache.get(engine)
    if cached is not None and cached.age_seconds(now=moment) <= cache_seconds:
        return cached

    lock = _locks.setdefault(engine, asyncio.Lock())
    async with lock:
        cached = _cache.get(engine)
        if cached is not None and cached.age_seconds(now=moment) <= cache_seconds:
            return cached
        reading = await _READERS[engine](moment)
        _cache[engine] = reading
        return reading


def cache_quota_reading(reading: TelemetryReading) -> None:
    """Install a reading directly, bypassing the provider. For tests."""
    _cache[reading.engine] = reading


def forget_cached_quota(engine: Engine | None = None) -> None:
    """Drop the cache. For tests, and for a caller just told the numbers moved."""
    if engine is None:
        _cache.clear()
    else:
        _cache.pop(engine, None)


def read_quota_sync(engine: Engine, *, timeout: float = 60.0) -> TelemetryReading:
    """``read_quota`` for a caller with no event loop of its own.

    A cache hit is served straight from ``_cache``. A miss is fetched in a
    throwaway daemon thread running its own one-shot ``asyncio.run`` loop --
    never ``read_quota``'s own coroutine or its per-engine lock, which
    belongs to whatever long-running loop created it.
    """
    moment = datetime.now(UTC)
    cached = _cache.get(engine)
    if cached is not None and cached.age_seconds(now=moment) <= CACHE_SECONDS:
        return cached

    source = CODEX_SOURCE if engine == "codex" else CLAUDE_SOURCE
    box: queue.Queue[TelemetryReading] = queue.Queue(maxsize=1)

    def _fetch() -> None:
        try:
            reading = asyncio.run(_READERS[engine](datetime.now(UTC)))
        except Exception as exc:
            reading = TelemetryReading(engine=engine, source=source, observed_at=datetime.now(UTC), error=f"{type(exc).__name__}: {exc}")
        box.put(reading)

    threading.Thread(target=_fetch, name=f"lazytools-projects-quota-sync-{engine}", daemon=True).start()
    try:
        reading = box.get(timeout=timeout)
    except queue.Empty:
        return TelemetryReading(engine=engine, source=source, observed_at=moment, error=f"timed out after {timeout:.1f}s")
    if reading.error is None:
        cache_quota_reading(reading)
    return reading


__all__ = [
    "CACHE_SECONDS",
    "CLAUDE_SOURCE",
    "CODEX_SOURCE",
    "cache_quota_reading",
    "forget_cached_quota",
    "read_quota",
    "read_quota_sync",
]
