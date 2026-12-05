"""Recognize login failures without publishing raw provider messages."""

from subprocess import CompletedProcess
from types import SimpleNamespace

import pytest
from lazybridge import Store

from lazytools.pipeline.github_adapter import GitHub
from lazytools.pipeline.pipeline import UnknownOutcome, Workflow, operation
from lazytools.pipeline.reviewers import Reviewer
from lazytools.pipeline.writer import CodexCloud, ConfigurationError


@pytest.mark.parametrize(("code", "stderr"), [
    (4, b""),
    (1, b"gh: Bad credentials (HTTP 401)"),
    (1, b"To get started, please run: gh auth login"),
])
def test_github_cli_authentication_errors_are_resumable(tmp_path, code, stderr):
    def shell(argv, **kwargs):
        return CompletedProcess(argv, code, b"", stderr)

    with pytest.raises(ConfigurationError, match="gh auth login"):
        GitHub(tmp_path, None, shell=shell).default_branch()


def test_git_and_gate_report_github_login_failures(tmp_path):
    gate = tmp_path / "safe_merge.sh"
    gate.touch()

    def shell(argv, **kwargs):
        if argv[0] == "git":
            if "check-ref-format" in argv:
                return CompletedProcess(argv, 0, b"", b"")
            return CompletedProcess(argv, 128, b"", b"could not read Username: terminal prompts disabled")
        return CompletedProcess(argv, 2, b"", b"gh: not logged in")

    github = GitHub(tmp_path, gate, shell=shell)
    with pytest.raises(ConfigurationError, match="gh auth login"):
        github.remote_head("main")
    with pytest.raises(ConfigurationError, match="gh auth login"):
        github.gate_accepts(17, "a" * 40, 1)


def test_cloud_login_error_in_status_stdout_is_resumable(tmp_path):
    def shell(argv, **kwargs):
        return CompletedProcess(argv, 1, b"[ERROR] Not logged in. Use codex login.", b"")

    cloud = CodexCloud("codex", "env", SimpleNamespace(root=tmp_path), lambda: 0, shell)
    with pytest.raises(ConfigurationError, match="codex login"):
        cloud.read("status", "task_fixture")


def test_cloud_login_error_during_submit_still_requires_a_decision(tmp_path):
    calls = []

    def shell(argv, **kwargs):
        calls.append(argv[2])
        return CompletedProcess(argv, 1, b"", b"Not logged in.")

    cloud = CodexCloud("codex", "env", SimpleNamespace(root=tmp_path), lambda: 0, shell)
    task = {"run": "fixture", "round": 0, "brief": "Change the fixture.",
            "base": operation("fixture", 0, "main", "a" * 40, "codex/pipeline-v1-fixture", None)}
    with Store(db=str(tmp_path / "state.sqlite")) as store:
        flow = Workflow(None, cloud, store)
        for _ in range(2):
            with pytest.raises(UnknownOutcome, match="codex login"):
                flow.send(task)
        assert store.read("send:fixture:0")["state"] == "unknown"
        assert store.read("terminal") is None
    assert calls == ["exec"]


@pytest.mark.parametrize("message", [
    "API Error: 401 {\"type\":\"authentication_error\"}",
    "Not logged in. Run /login.",
])
def test_claude_reviewer_authentication_errors_are_resumable(tmp_path, message):
    reviewer = Reviewer("claude", tmp_path, None, lambda: 0)
    failure = SimpleNamespace(ok=False, error=SimpleNamespace(type="ClaudeSdkRequestError", message=message))
    with pytest.raises(ConfigurationError, match=r"/login.*Claude Code") as error:
        reviewer.finish(failure, {}, "a" * 40)
    assert message not in str(error.value)
