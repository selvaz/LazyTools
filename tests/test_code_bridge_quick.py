from __future__ import annotations

from argparse import Namespace
from pathlib import Path
from subprocess import CompletedProcess

import pytest

from lazytools.code_bridge import _quick


def args(tmp_path: Path) -> Namespace:
    repo = tmp_path / "repo"
    repo.mkdir()
    return Namespace(repo_root=f"app={repo}", task="small change", check=["test"], tier="basic",
                     where="local", project=None, json=False)


@pytest.fixture
def harness(monkeypatch: pytest.MonkeyPatch):
    jobs: list[dict[str, str]] = []
    finished: list[str] = []
    monkeypatch.setattr(_quick, "_record_task", lambda *a: (object(), "quick-repo/task-1"))
    monkeypatch.setattr(_quick, "_finish_task", lambda store, task, url: finished.append(url))
    monkeypatch.setattr(_quick._installed, "installed_engines", lambda: {"codex", "claude"})

    def run(argv, **kwargs):
        if argv[:2] == ["git", "rev-parse"]:
            return CompletedProcess(argv, 0, "a" * 40 + "\n", "")
        if argv[:3] == ["gh", "pr", "create"]:
            return CompletedProcess(argv, 0, "https://example.test/pr/1\n", "")
        return CompletedProcess(argv, 0, "", "")

    monkeypatch.setattr(_quick, "_run", run)
    return jobs, finished


def install_jobs(monkeypatch: pytest.MonkeyPatch, values: list[dict[str, str]]) -> None:
    monkeypatch.setattr(_quick, "_job", lambda *a, **k: values.pop(0))


def test_happy_path_opens_pr(monkeypatch, tmp_path, harness):
    install_jobs(monkeypatch, [{"job_id": "writer", "engine": "codex"},
                               {"job_id": "review", "result": "verdict: no-blocking"}])
    monkeypatch.setattr(_quick, "_checks", lambda *a: (True, [{"command": "test", "ok": True}]))
    result = _quick.execute(args(tmp_path))
    assert result.pr_url == "https://example.test/pr/1"
    assert result.verdict == "no-blocking"
    assert harness[1] == [result.pr_url]


def test_failing_check_is_repaired_once(monkeypatch, tmp_path, harness):
    install_jobs(monkeypatch, [{"job_id": "writer", "engine": "codex"}, {"job_id": "repair"},
                               {"job_id": "review", "result": "findings: none\nverdict: no-blocking"}])
    outcomes = iter([(False, [{"command": "test", "ok": False, "output": "bad"}]),
                     (True, [{"command": "test", "ok": True, "output": ""}])])
    monkeypatch.setattr(_quick, "_checks", lambda *a: next(outcomes))
    result = _quick.execute(args(tmp_path))
    assert result.repair_job == "repair" and result.pr_url


def test_unrepaired_check_does_not_open_pr(monkeypatch, tmp_path, harness):
    install_jobs(monkeypatch, [{"job_id": "writer", "engine": "codex"}, {"job_id": "repair"}])
    monkeypatch.setattr(_quick, "_checks", lambda *a: (False, [{"command": "test", "ok": False, "output": "bad"}]))
    result = _quick.execute(args(tmp_path))
    assert result.pr_url is None
    assert "still fail" in result.error


def test_blocking_review_does_not_open_pr(monkeypatch, tmp_path, harness):
    install_jobs(monkeypatch, [{"job_id": "writer", "engine": "codex"},
                               {"job_id": "review", "result": "verdict: blocking"}])
    monkeypatch.setattr(_quick, "_checks", lambda *a: (True, []))
    result = _quick.execute(args(tmp_path))
    assert result.pr_url is None and result.verdict == "blocking"


def test_opposite_engine_unavailable_stops_before_pr(monkeypatch, tmp_path, harness):
    install_jobs(monkeypatch, [{"job_id": "writer", "engine": "codex"}])
    monkeypatch.setattr(_quick._installed, "installed_engines", lambda: {"codex"})
    monkeypatch.setattr(_quick, "_checks", lambda *a: (True, []))
    result = _quick.execute(args(tmp_path))
    assert result.pr_url is None
    assert result.error == "opposite engine unavailable: claude is required to review codex"


def test_provider_lists_quick():
    from lazytools.code_bridge._mcp import CodeBridgeTools

    tools = CodeBridgeTools().as_tools()
    assert any(tool.name == "bridge_quick" and tool.policy_grant == "edit" for tool in tools)
