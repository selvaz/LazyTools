"""Regression coverage for unnamed Claude job turn-limit continuation."""

from __future__ import annotations

import subprocess

from lazybridge import Agent
from lazybridge.engines.claude_code import ClaudeCodeEngine, ClaudeSdkResult
from lazybridge.engines.claude_code.sdk_client import ClaudeSdkRequestError
from lazybridge.engines.sessions import SessionRegistry

import _code_bridge_fakes as fakes
from lazytools.code_bridge import _engines, _jobs
from test_code_bridge_continuations import git


def test_unnamed_claude_job_resumes_failed_request_session(tmp_path, monkeypatch) -> None:
    """Use the real engine around a client failure carrying Claude's session id."""
    monkeypatch.setenv("LAZYBRIDGE_SESSIONS_FILE", str(tmp_path / "sessions.json"))
    real_agent = Agent
    fakes.install(monkeypatch)
    monkeypatch.setattr("lazybridge.Agent", real_agent)
    monkeypatch.setattr(_engines, "_make_claude_engine", lambda **kwargs: ClaudeCodeEngine(**kwargs))

    repo = tmp_path / "repo"
    repo.mkdir()
    git(repo, "init")
    git(repo, "config", "user.name", "Bridge Test")
    git(repo, "config", "user.email", "bridge@example.invalid")
    git(repo, "commit", "--allow-empty", "-m", "initial")

    class TurnLimitClient:
        calls = 0
        resumes: list[str | None] = []

        async def run(self, prompt, *, options, attachments=()):
            del prompt, attachments
            self.calls += 1
            self.resumes.append(options.resume)
            if self.calls == 1:
                subprocess.run(
                    ["git", "commit", "--allow-empty", "-m", "checkpoint"],
                    cwd=repo,
                    check=True,
                    capture_output=True,
                )
                raise ClaudeSdkRequestError(
                    "Reached maximum number of turns (60)", session_id="claude-failed-session",
                )
            return ClaudeSdkResult(text="finished", session_id="claude-failed-session")

    client = TurnLimitClient()
    monkeypatch.setattr(_engines, "_claude_client", lambda **_kwargs: client)

    result = _jobs.run_job(
        engine_name="claude",
        cwd=str(repo),
        root=str(tmp_path),
        task="Finish the job",
        db_path=tmp_path / "jobs.sqlite",
    )

    assert result.status == "done", result.error
    assert client.resumes == [None, "claude-failed-session"]
    registry = SessionRegistry(tmp_path / "sessions.json")
    assert registry.entries("claude") == []


def test_unnamed_claude_job_does_not_adopt_job_id_alias(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("LAZYBRIDGE_SESSIONS_FILE", str(tmp_path / "sessions.json"))
    script = fakes.install(monkeypatch)
    repo = tmp_path / "repo"
    repo.mkdir()
    registry = SessionRegistry(tmp_path / "sessions.json")
    registry.bind("claude", repo, "job-caller-id", "unrelated-session")

    result = _jobs.run_job(
        engine_name="claude",
        cwd=str(repo),
        root=str(tmp_path),
        task="Start fresh",
        job_id="caller-id",
        db_path=tmp_path / "jobs.sqlite",
    )

    assert result.status == "done", result.error
    assert script.last.kwargs["session_id"] is None
    assert script.last.kwargs["session_alias"] == "job"
    assert registry.resolve("claude", repo, "job-caller-id") == "unrelated-session"
