"""Recognize login failures without publishing raw provider messages."""

from subprocess import CompletedProcess
from types import SimpleNamespace

import pytest
from lazybridge import PlanPaused, Store

from lazytools.pipeline.github_adapter import GitHub
from lazytools.pipeline.pipeline import UnknownOutcome, Workflow, operation
from lazytools.pipeline.reviewers import Reviewer
from lazytools.pipeline.writer import CodexCloud, ConfigurationError, Stop


@pytest.mark.parametrize(("code", "stderr"), [
    (4, b""),
    (1, b"gh: Bad credentials (HTTP 401)"),
    (1, b"To get started, please run: gh auth login"),
])
def test_github_cli_authentication_errors_are_resumable(tmp_path, code, stderr):
    def shell(argv, **kwargs):
        return CompletedProcess(argv, code, b"", stderr)

    with pytest.raises(ConfigurationError, match="gh auth login"):
        GitHub(tmp_path, None, "selvaz/LazyTools", shell=shell).default_branch()


def test_git_and_gate_report_github_login_failures(tmp_path):
    gate = tmp_path / "safe_merge.sh"
    gate.touch()

    def shell(argv, **kwargs):
        if argv[0] == "git":
            if "check-ref-format" in argv:
                return CompletedProcess(argv, 0, b"", b"")
            return CompletedProcess(argv, 128, b"", b"could not read Username: terminal prompts disabled")
        return CompletedProcess(argv, 2, b"", b"gh: not logged in")

    github = GitHub(tmp_path, gate, "selvaz/LazyTools", shell=shell)
    with pytest.raises(ConfigurationError, match="gh auth login"):
        github.remote_head("main")
    with pytest.raises(ConfigurationError, match="gh auth login"):
        github.gate_accepts(17, "a" * 40, 1)


@pytest.mark.parametrize(("stdout", "stderr"), [
    (b"Not logged in. Use codex login.", b""),
    (b"[PENDING] Waiting for input", b"HTTP 401: access token has expired"),
])
def test_cloud_status_reports_authentication_errors_outside_the_state_reply(tmp_path, stdout, stderr):
    def shell(argv, **kwargs):
        return CompletedProcess(argv, 1, stdout, stderr)

    cloud = CodexCloud("codex", "env", "owner/repo", SimpleNamespace(root=tmp_path), lambda: 0, shell)
    with pytest.raises(ConfigurationError, match="codex login"):
        cloud.read("status", "task_fixture")


@pytest.mark.parametrize(("status", "failed"), [
    (b"[PENDING] Handle unauthenticated requests", False),
    (b"[ERROR] Fix invalid token handling", True),
    (b"[ERROR] Not logged in. Use codex login.", True),
])
def test_cloud_task_titles_preserve_status_and_writer_deadline(tmp_path, status, failed):
    def shell(argv, **kwargs):
        assert argv[2:] == ["status", "task_fixture"]
        return CompletedProcess(argv, 1, status, b"")

    now = 100.0
    git = SimpleNamespace(root=tmp_path, published=lambda _: None)
    cloud = CodexCloud("codex", "env", "owner/repo", git, lambda: now, shell)
    base = operation("fixture", 0, "main", "a" * 40, "codex/pipeline-v1-fixture", None)
    key = "send:fixture:0"
    with Store(db=str(tmp_path / "state.sqlite")) as store:
        flow = Workflow(git, cloud, store, lambda: now, writer_deadline=10)
        store.write(key, {"state": "sent", "at": now, "base": base, "receipt": "task_fixture"})
        data = {"run": "fixture", "round": 0}
        if failed:
            with pytest.raises(Stop, match="ended in ERROR"):
                flow.poll(data)
            assert store.read(key)["state"] == "result"
        else:
            with pytest.raises(PlanPaused, match="is pending"):
                flow.poll(data)
            now += 10
            with pytest.raises(UnknownOutcome, match="writer deadline exceeded"):
                flow.poll(data)
            assert store.read(key)["state"] == "unknown"


def test_cloud_login_error_during_submit_still_requires_a_decision(tmp_path):
    calls = []

    def shell(argv, **kwargs):
        calls.append(argv[2])
        return CompletedProcess(argv, 1, b"", b"Not logged in.")

    cloud = CodexCloud("codex", "env", "owner/repo", SimpleNamespace(root=tmp_path), lambda: 0, shell)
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
