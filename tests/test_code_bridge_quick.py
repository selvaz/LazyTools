from __future__ import annotations

import json
import sys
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
def harness(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    tmp_result_dir = tmp_path
    jobs: list[dict[str, str]] = []
    calls = []
    finished: list[str] = []
    monkeypatch.setattr(_quick, "_record_task", lambda *a: (object(), "quick-repo/task-1"))
    monkeypatch.setattr(_quick, "_finish_task", lambda store, task, url: finished.append(url))
    monkeypatch.setattr(_quick._installed, "installed_engines", lambda: {"codex", "claude"})
    promotions = []
    monkeypatch.setattr(_quick, "_promote_review_session", lambda *values: promotions.append(values))

    heads = iter(["b" * 40, "a" * 40, "a" * 40])
    def run(argv, **kwargs):
        calls.append(argv)
        if argv[:4] == [sys.executable, "-m", "lazytools.code_bridge", "run"]:
            job = jobs.pop(0)
            path = tmp_result_dir / (job["job_id"] + ".txt")
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(job.get("result", "done"), encoding="utf-8")
            records = [{**job, "job_id": job["job_id"], "short_id": job["job_id"][:8], "where": "local",
                        "engine": job.get("engine", "claude"), "cwd": str(path.parent)},
                       {"event": "result", "job_id": job["job_id"], "status": "done",
                        "result_path": str(path), "error": None}]
            return CompletedProcess(argv, 0, "\n".join(map(json.dumps, records)), "")
        if argv[:2] == ["git", "rev-parse"]:
            return CompletedProcess(argv, 0, next(heads) + "\n", "")
        if argv[:2] == ["git", "log"]:
            return CompletedProcess(argv, 0, f"{'a' * 40} repair\n{'c' * 40} writer\n", "")
        if argv[:3] == ["gh", "pr", "create"]:
            return CompletedProcess(argv, 0, "https://example.test/pr/1\n", "")
        return CompletedProcess(argv, 0, "", "")

    monkeypatch.setattr(_quick, "_run", run)
    monkeypatch.setattr(_quick, "_test_jobs", jobs, raising=False)
    return jobs, finished, calls, promotions


def install_jobs(monkeypatch: pytest.MonkeyPatch, values: list[dict[str, str]]) -> None:
    _quick._test_jobs.extend(values)


def test_happy_path_opens_pr(monkeypatch, tmp_path, harness):
    install_jobs(monkeypatch, [{"job_id": "writer", "engine": "codex"},
                               {"job_id": "review", "result": "verdict: no-blocking"}])
    monkeypatch.setattr(_quick, "_checks", lambda *a: (True, [{"command": "test", "ok": True}]))
    result = _quick.execute(args(tmp_path))
    assert result.pr_url == "https://example.test/pr/1"
    assert result.verdict == "no-blocking"
    assert harness[1] == [result.pr_url]
    push = next(call for call in harness[2] if call[:2] == ["git", "push"])
    comment = next(call for call in harness[2] if call[:3] == ["gh", "pr", "comment"])
    assert push[-1].startswith("a" * 40 + ":refs/heads/")
    assert "head: " + "a" * 40 in comment[-1]
    assert "base: " + "b" * 40 in comment[-1]
    assert "reviewer_session: review-app-1" in comment[-1]
    assert comment[-1].count("verdict:") == 1
    assert "safe_merge.sh" in result.merge_gate and "--ack" in result.merge_gate
    run_calls = [call for call in harness[2] if call[:4] == [sys.executable, "-m", "lazytools.code_bridge", "run"]]
    assert len(run_calls) == 2
    assert all("--wait-for-slot" in call for call in run_calls)
    assert harness[3] and harness[3][0][-1] == "review-app-1"


def test_quick_rejects_reviewer_alias_matching_writer(monkeypatch, tmp_path, harness):
    alias = _quick._reviewer_memory.session("app", "quick-repo/task-1")
    install_jobs(monkeypatch, [{"job_id": "writer", "engine": "codex", "session_name": alias}])
    monkeypatch.setattr(_quick, "_checks", lambda *a: (True, []))
    with pytest.raises(AssertionError, match="writer session"):
        _quick.execute(args(tmp_path))


def test_failing_check_is_repaired_once(monkeypatch, tmp_path, harness):
    install_jobs(monkeypatch, [{"job_id": "writer", "engine": "codex"}, {"job_id": "repair"},
                               {"job_id": "review", "result": "findings: none\nverdict: no-blocking"}])
    outcomes = iter([(False, [{"command": "test", "ok": False, "output": "bad"}]),
                     (True, [{"command": "test", "ok": True, "output": ""}])])
    monkeypatch.setattr(_quick, "_checks", lambda *a: next(outcomes))
    result = _quick.execute(args(tmp_path))
    assert result.repair_job == "repair" and result.pr_url
    review_call = next(call for call in harness[2] if "--review-of" in call)
    prompt = review_call[review_call.index("--task") + 1]
    assert f"git diff {'b' * 40}..{'a' * 40}" in prompt
    assert f"base {'b' * 40}" in prompt and f"head {'a' * 40}" in prompt
    assert f"{'c' * 40} writer" in prompt and f"{'a' * 40} repair" in prompt
    assert ["git", "log", "--format=%H %s", f"{'b' * 40}..{'a' * 40}"] in harness[2]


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


def test_job_parses_real_cli_record_sequence(monkeypatch, tmp_path, capsys):
    import _code_bridge_fakes as fakes
    from lazytools.code_bridge.cli import main

    monkeypatch.setenv("LAZYBRIDGE_SESSIONS_FILE", str(tmp_path / "sessions.json"))
    monkeypatch.setenv("LAZYTOOLS_CODE_BRIDGE_POLL_SECONDS", "0.05")
    script = fakes.install(monkeypatch)
    script.text = "verdict: no-blocking"
    repo = tmp_path / "repo"
    repo.mkdir()
    code = main(["run", "--engine", "codex", "--cwd", str(repo), "--task", "review",
                 "--root", str(tmp_path), "--db", str(tmp_path / "store.sqlite"), "--json"])
    captured = capsys.readouterr()
    assert code == 0
    calls = []
    def run(argv, **kwargs):
        calls.append(argv)
        return CompletedProcess(argv, code, captured.out, captured.err)
    monkeypatch.setattr(_quick, "_run", run)
    job = _quick._job("review", repo, "basic", "local", review_of="writer", engine="codex")
    assert job["engine"] == "codex" and "verdict: no-blocking" in job["result"]
    assert "--review-of" in calls[0] and "--engine" not in calls[0]


def test_job_failure_prioritizes_terminal_error_and_filters_warnings(monkeypatch, tmp_path):
    records = [{"job_id": "job123", "engine": "codex"},
               {"event": "result", "job_id": "job123", "error": "Codex App Server exited with 0xC0000409"}]
    stderr = "brief-check: warn brief\ncode bridge: no per-job temp dir available\nlocal launch: starting\ndetail"
    monkeypatch.setattr(_quick, "_run", lambda *a, **kw: CompletedProcess([], 1, "\n".join(map(json.dumps, records)), stderr))
    with pytest.raises(RuntimeError) as exc:
        _quick._job("task", tmp_path, "basic", "local")
    message = str(exc.value)
    assert message.startswith("Codex App Server exited with 0xC0000409")
    assert "job123" in message and "detail" in message
    assert "brief-check" not in message and "local launch:" not in message and "no per-job temp dir" not in message


def test_job_failure_looks_up_result_when_terminal_error_missing(monkeypatch, tmp_path):
    calls = []
    def run(argv, **kwargs):
        calls.append(argv)
        if "run" in argv:
            return CompletedProcess(argv, 1, json.dumps({"job_id": "job123", "engine": "codex"}), "local launch: starting")
        return CompletedProcess(argv, 1, json.dumps({"error": "engine crashed"}), "")
    monkeypatch.setattr(_quick, "_run", run)
    with pytest.raises(RuntimeError) as exc:
        _quick._job("task", tmp_path, "basic", "local")
    assert str(exc.value) == "engine crashed\njob job123"
    assert calls[1][-3:] == ["result", "job123", "--json"]


@pytest.mark.parametrize("text", ["verdict: blocking\nverdict: no-blocking", "verdict: blocking\nverdict: blocking", " verdict: blocking", "verdict: unknown"])
def test_verdict_rejects_invalid_or_duplicate(text):
    with pytest.raises(RuntimeError):
        _quick._verdict(text)


def test_checks_use_argv_and_redact(monkeypatch, tmp_path):
    calls = []
    def run(argv, **kwargs):
        calls.append((argv, kwargs))
        return CompletedProcess(argv, 0, "token=secret", "")
    monkeypatch.setattr(_quick.subprocess, "run", run)
    monkeypatch.setattr(_quick._cloud, "redact", lambda text: text.replace("secret", "[redacted]"))
    ok, results = _quick._checks(['tool "two words"'], tmp_path)
    assert ok and calls[0][0] == ["tool", "two words"] and calls[0][1]["shell"] is False
    assert "secret" not in results[0]["output"]


def test_ready_head_requires_commit_and_clean_tree(monkeypatch, tmp_path):
    monkeypatch.setattr(_quick, "_run", lambda argv, **kw: CompletedProcess(argv, 0, "base\n", ""))
    with pytest.raises(RuntimeError, match="commit beyond"):
        _quick._ready_head(tmp_path, "base")
    def dirty(argv, **kw):
        return CompletedProcess(argv, 0, "dirty.txt\n" if argv[1] == "status" else "head\n", "")
    monkeypatch.setattr(_quick, "_run", dirty)
    with pytest.raises(RuntimeError, match="clean"):
        _quick._ready_head(tmp_path, "base")
