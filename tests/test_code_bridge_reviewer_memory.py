"""Reviewer continuity across independent-review rounds."""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from lazytools.code_bridge import _dispatch_launch, _reviewer_memory


def _launcher(monkeypatch: pytest.MonkeyPatch, tmp_path, *, memory: bool = True):
    launcher = _dispatch_launch.BridgeLauncher(
        None, SimpleNamespace(), "project", reviewer_memory=memory
    )
    launcher._git = lambda *args: "abc commit"  # type: ignore[method-assign]
    launcher.job = lambda job: {"session_name": "writer-session"}  # type: ignore[method-assign]
    result = tmp_path / "review.md"
    result.write_text("No issues.\nverdict: no-blocking\n", encoding="utf-8")
    commands: list[list[str]] = []

    def run(command, **kwargs):
        commands.append(command)
        terminal = {"event": "result", "status": "done", "result_path": str(result)}
        return SimpleNamespace(returncode=0, stdout=json.dumps(terminal), stderr="")

    monkeypatch.setattr(_dispatch_launch.subprocess, "run", run)
    monkeypatch.setattr(_dispatch_launch._installed, "installed_engines", lambda: {"codex", "claude"})
    monkeypatch.setattr(_dispatch_launch._cloud, "repo_slug", lambda cwd: "owner/repo")
    monkeypatch.setattr(_dispatch_launch._gh, "pr_comment", lambda *args: None)
    return launcher, commands


def test_second_review_round_resumes_same_named_session(monkeypatch, tmp_path):
    launcher, commands = _launcher(monkeypatch, tmp_path)

    for head in ("a" * 40, "b" * 40):
        result = launcher.independent_review(
            tmp_path, "writer-job", "codex", "0" * 40, head,
            "https://github.com/owner/repo/pull/530",
        )
        assert result["reviewer_session"] == "review-owner-repo-530"

    sessions = [command[command.index("--session") + 1] for command in commands]
    assert sessions == ["review-owner-repo-530", "review-owner-repo-530"]
    assert _reviewer_memory.FOLLOW_UP in commands[1][commands[1].index("--task") + 1]


def test_disabled_memory_uses_fresh_session_each_round(monkeypatch, tmp_path):
    launcher, commands = _launcher(monkeypatch, tmp_path, memory=False)

    for head in ("a" * 40, "b" * 40):
        result = launcher.independent_review(
            tmp_path, "writer-job", "codex", "0" * 40, head,
            "https://github.com/owner/repo/pull/530",
        )
        assert result["reviewer_session"] == "fresh"

    assert all("--session" not in command for command in commands)


def test_writer_session_is_never_reused(monkeypatch, tmp_path):
    launcher, _ = _launcher(monkeypatch, tmp_path)
    launcher.job = lambda job: {"session_name": "review-owner-repo-530"}  # type: ignore[method-assign]

    with pytest.raises(AssertionError, match="never be the writer session"):
        launcher.independent_review(
            tmp_path, "writer-job", "codex", "0" * 40, "a" * 40,
            "https://github.com/owner/repo/pull/530",
        )


def test_review_memory_config_defaults_true_and_can_be_disabled(tmp_path):
    missing = tmp_path / "missing.toml"
    assert _reviewer_memory.enabled(missing) is True
    config = tmp_path / "code-bridge.toml"
    config.write_text("[review]\nmemory = false\n", encoding="utf-8")
    assert _reviewer_memory.enabled(config) is False
