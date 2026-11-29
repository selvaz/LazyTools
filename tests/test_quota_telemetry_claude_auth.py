"""Claude quota degradation classification without launching the real CLI."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest

from lazytools.code_bridge import _dispatch, _doctor
from lazytools.projects import quota_telemetry
from lazytools.routing.router import RoutingDecision

NOW = datetime(2026, 11, 29, tzinfo=UTC)


def _read(monkeypatch: pytest.MonkeyPatch, result: object = None, error: Exception | None = None):
    async def fake_fetch():
        if error is not None:
            raise error
        return result

    import lazybridge.engines.claude_code.usage as usage

    monkeypatch.setattr(usage, "fetch_claude_usage", fake_fetch)
    return asyncio.run(quota_telemetry._read_claude(NOW))


def test_auth_exception_names_expiry_and_fix(monkeypatch: pytest.MonkeyPatch) -> None:
    reading = _read(monkeypatch, error=RuntimeError("OAuth session expired and could not be refreshed"))
    assert reading.error is not None
    assert reading.error.startswith("claude_auth_expired:")
    assert "run claude then /login in a terminal" in reading.error


@pytest.mark.parametrize("raw", [
    "Failed to authenticate: OAuth session expired",
    "Session usage: 0\nTotal cost: $0.00",
])
def test_auth_report_and_zero_summary_name_expiry(monkeypatch: pytest.MonkeyPatch, raw: str) -> None:
    snapshot = SimpleNamespace(session=None, weekly={}, raw_text=raw)
    reading = _read(monkeypatch, result=snapshot)
    assert reading.error is not None and reading.error.startswith("claude_auth_expired:")


def test_nonempty_unknown_report_is_parser_drift_and_redacted(monkeypatch: pytest.MonkeyPatch) -> None:
    raw = "A newly formatted usage report\ntoken=super-secret-credential"
    reading = _read(monkeypatch, result=SimpleNamespace(session=None, weekly={}, raw_text=raw))
    assert reading.error is not None and reading.error.startswith("claude_usage_unparsed:")
    assert "newly formatted" in reading.error
    assert "super-secret-credential" not in reading.error
    assert "[redacted]" in reading.error


@pytest.mark.parametrize("detail", [
    "Authorization: Bearer sk-abc123",
    'unrecognised report {"api_key": "sk-xyz"}',
    "Authorization: Basic dXNlcjpwYXNz",
])
@pytest.mark.parametrize("as_exception", [False, True])
def test_credentials_are_redacted_from_reports_and_exceptions(
    monkeypatch: pytest.MonkeyPatch, detail: str, as_exception: bool,
) -> None:
    reading = _read(monkeypatch, error=RuntimeError(detail)) if as_exception else _read(
        monkeypatch, result=SimpleNamespace(session=None, weekly={}, raw_text=detail),
    )
    assert reading.error is not None
    assert "[redacted]" in reading.error
    assert "sk-abc123" not in reading.error
    assert "sk-xyz" not in reading.error
    assert "dXNlcjpwYXNz" not in reading.error


@pytest.mark.parametrize(("raw", "expected"), [
    ("ANTHROPIC_API_KEY=sk-ant-xxx", "ANTHROPIC_API_KEY=[redacted]"),
    ("OPENAI_API_KEY: sk-1", "OPENAI_API_KEY: [redacted]"),
    ('password: "hun ter2"', 'password: "[redacted]"'),
    ("Cookie: sessionid=abc; token=zzz", "Cookie: [redacted] token=[redacted]"),
    ("sessionid=abc", "sessionid=[redacted]"),
    ("Current session: 8% used · resets tomorrow", "Current session: 8% used · resets tomorrow"),
])
def test_report_redaction(raw: str, expected: str) -> None:
    assert quota_telemetry._redact_report(raw) == expected


def test_empty_report_keeps_generic_parse_error(monkeypatch: pytest.MonkeyPatch) -> None:
    reading = _read(monkeypatch, result=SimpleNamespace(session=None, weekly={}, raw_text=""))
    assert reading.error == "no session or weekly percentage could be parsed out of the usage report"


def test_dispatch_placement_detail_names_claude_exclusion() -> None:
    decision = RoutingDecision(
        "standard", "codex", "model", "high", "only_eligible_provider", False,
        ineligible={"claude_code": "claude_auth_expired: run claude then /login in a terminal"},
    )
    assert "claude excluded: claude_auth_expired" in _dispatch._placement_detail(decision)


@pytest.mark.parametrize(("data", "severity"), [
    ({"engine_preference": ("codex",)}, "error"),
    ({}, "error"),
    ({"engine_preference": ("codex",), "review_of": "writer"}, "error"),
])
def test_doctor_auth_finding_severity_and_fix(data: dict[str, object], severity: str) -> None:
    task = SimpleNamespace(data=data)
    reading = SimpleNamespace(error="claude_auth_expired: run claude then /login in a terminal")
    finding = _doctor._claude_auth_finding([task], {"claude_code": reading})
    assert finding is not None
    assert (finding.code, finding.severity) == ("claude-auth-expired", severity)
    assert finding.fix == "run claude then /login in a terminal"


def test_doctor_auth_finding_warns_without_open_tasks() -> None:
    reading = SimpleNamespace(error="claude_auth_expired: run claude then /login in a terminal")
    finding = _doctor._claude_auth_finding([], {"claude_code": reading})
    assert finding is not None and finding.severity == "warning"
