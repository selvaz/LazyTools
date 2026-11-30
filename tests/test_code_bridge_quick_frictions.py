from __future__ import annotations

import concurrent.futures
import json
import subprocess
import sys
import threading
from argparse import Namespace
from pathlib import Path

import pytest

from lazytools.code_bridge import _quick
from lazytools.code_bridge._mcp import CodeBridgeTools


def test_parallel_quick_branches_are_independent(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(_quick.time, "time", lambda: 1_800_000_000.0)

    with concurrent.futures.ThreadPoolExecutor(max_workers=24) as pool:
        branches = list(pool.map(lambda _: _quick._branch_name(), range(24)))

    assert len(set(branches)) == 24


def test_parallel_quick_runs_from_clean_checkout_reach_review(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    """Exercise the whole pre-publication path, not just its helper functions."""
    remote = tmp_path / "remote.git"
    source = tmp_path / "source"
    subprocess.run(["git", "init", "--bare", str(remote)], check=True, capture_output=True)
    subprocess.run(["git", "clone", str(remote), str(source)], check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "Quick Test"], cwd=source, check=True)
    subprocess.run(["git", "config", "user.email", "quick@example.test"], cwd=source, check=True)
    (source / "README.md").write_text("clean\n", encoding="utf-8")
    subprocess.run(["git", "add", "README.md"], cwd=source, check=True)
    subprocess.run(["git", "commit", "-m", "initial"], cwd=source, check=True, capture_output=True)
    subprocess.run(["git", "push", "origin", "HEAD"], cwd=source, check=True, capture_output=True)

    counter = iter(range(100))
    lock = threading.Lock()
    reviewed: list[Path] = []

    def job(task: str, clone: Path, *args: object, review_of: str | None = None, **kwargs: object):
        with lock:
            number = next(counter)
        if review_of:
            reviewed.append(clone)
            return {"job_id": f"review-{number}", "engine": "claude", "result": "verdict: no-blocking"}
        subprocess.run(["git", "config", "user.name", "Quick Test"], cwd=clone, check=True)
        subprocess.run(["git", "config", "user.email", "quick@example.test"], cwd=clone, check=True)
        (clone / f"change-{number}.txt").write_text(task, encoding="utf-8")
        subprocess.run(["git", "add", "."], cwd=clone, check=True)
        subprocess.run(["git", "commit", "-m", f"change {number}"], cwd=clone, check=True, capture_output=True)
        return {"job_id": f"writer-{number}", "engine": "codex", "result": "done"}

    real_run = _quick._run

    def run(argv: list[str], **kwargs: object):
        if argv[:3] == ["gh", "pr", "create"]:
            return subprocess.CompletedProcess(argv, 0, "https://example.test/pr/1\n", "")
        if argv[:3] == ["gh", "pr", "comment"]:
            return subprocess.CompletedProcess(argv, 0, "", "")
        return real_run(argv, **kwargs)

    monkeypatch.setattr(_quick.time, "time", lambda: 1_800_000_000.0)
    monkeypatch.setattr(_quick, "_job", job)
    monkeypatch.setattr(_quick, "_run", run)
    monkeypatch.setattr(_quick, "_record_task", lambda *args: (object(), "quick-repo/task"))
    monkeypatch.setattr(_quick, "_finish_task", lambda *args: None)
    monkeypatch.setattr(_quick, "_mark_quick_job", lambda *args: None)
    monkeypatch.setattr(_quick, "_checks", lambda *args: (True, []))
    monkeypatch.setattr(_quick._installed, "installed_engines", lambda: {"codex", "claude"})
    args = Namespace(repo_root=f"repo={source}", task="change", check=[], tier="basic",
                     where="local", project=None)

    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
        summaries = list(pool.map(lambda _: _quick.execute(args), range(2)))

    assert len(reviewed) == 2
    assert all(summary.pr_url for summary in summaries)
    assert not subprocess.run(
        ["git", "status", "--porcelain"], cwd=source, check=True, text=True, capture_output=True,
    ).stdout


def test_parallel_quick_starts_preserve_every_board_task(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    monkeypatch.setenv("LAZYTOOLS_PROJECTS_STORE_DB", str(tmp_path / "projects.sqlite"))

    with concurrent.futures.ThreadPoolExecutor(max_workers=12) as pool:
        records = list(pool.map(
            lambda number: _quick._record_task("quick-repo", "repo", f"task {number}", ["test"], "local"),
            range(12),
        ))

    store = records[0][0]
    board = store.read(_quick._board_key("quick-repo"))
    assert len(board["tasks"]) == 12
    assert len({task["task_id"] for task in board["tasks"]}) == 12

    with concurrent.futures.ThreadPoolExecutor(max_workers=12) as pool:
        list(pool.map(lambda record: _quick._finish_task(record[0], record[1], record[1]), records))
    finished = store.read(_quick._board_key("quick-repo"))["tasks"]
    assert all(task["status"] == "done" for task in finished)


def test_code_bridge_result_reads_recorded_quick_job(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    root = tmp_path / "code"
    root.mkdir()
    quick_clone = tmp_path / "lazytools-quick-worktrees" / "quick-1" / "repo"
    job = {"job_id": "quick-job", "cwd": str(quick_clone), "quick_source": str(root / "repo"), "result": "done"}
    monkeypatch.setattr("lazytools.code_bridge._store.default_db_path", lambda: tmp_path / "jobs.sqlite")
    (tmp_path / "jobs.sqlite").touch()
    monkeypatch.setattr("lazytools.code_bridge._store.build_store", lambda path: object())
    monkeypatch.setattr("lazytools.code_bridge._store.build_job_registry", lambda store: object())
    monkeypatch.setattr("lazytools.code_bridge._jobs.find_job", lambda *args: job)
    monkeypatch.setattr("lazytools.code_bridge._mcp.authorize", lambda operation: None)
    monkeypatch.setattr("lazytools.code_bridge._mcp.record_operation", lambda *args: None)
    tools = CodeBridgeTools(str(root))
    monkeypatch.setattr(tools, "_call", lambda argv, timeout: pytest.fail("quick result must be store-only"))

    assert tools.code_bridge_result("quick-job")["result"] == "done"


@pytest.mark.parametrize("status", ["failed", "partial", "interrupted"])
def test_code_bridge_result_reports_failed_recorded_quick_job(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, status: str,
) -> None:
    root = tmp_path / "code"
    root.mkdir()
    quick_clone = tmp_path / "lazytools-quick-worktrees" / "quick-1" / "repo"
    job = {
        "job_id": "quick-job",
        "cwd": str(quick_clone),
        "quick_source": str(root / "repo"),
        "status": status,
    }
    monkeypatch.setattr("lazytools.code_bridge._store.default_db_path", lambda: tmp_path / "jobs.sqlite")
    (tmp_path / "jobs.sqlite").touch()
    monkeypatch.setattr("lazytools.code_bridge._store.build_store", lambda path: object())
    monkeypatch.setattr("lazytools.code_bridge._store.build_job_registry", lambda store: object())
    monkeypatch.setattr("lazytools.code_bridge._jobs.find_job", lambda *args: job)
    monkeypatch.setattr("lazytools.code_bridge._mcp.authorize", lambda operation: None)
    monkeypatch.setattr("lazytools.code_bridge._mcp.record_operation", lambda *args: None)
    tools = CodeBridgeTools(str(root))
    monkeypatch.setattr(tools, "_call", lambda argv, timeout: pytest.fail("quick result must be store-only"))

    result = tools.code_bridge_result("quick-job")

    assert result["ok"] is False
    assert result["exit_code"] == 1


def test_failed_quick_job_is_bound_to_source_before_error(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    records = [
        {"job_id": "failed-writer", "engine": "codex"},
        {"event": "result", "job_id": "failed-writer", "error": "writer failed"},
    ]
    completed = subprocess.CompletedProcess(
        [], 1, "\n".join(json.dumps(record) for record in records), "",
    )
    marked: list[tuple[str, Path]] = []
    monkeypatch.setattr(_quick, "_run", lambda *args, **kwargs: completed)
    monkeypatch.setattr(_quick, "_mark_quick_job", lambda job_id, source: marked.append((job_id, source)))

    source = tmp_path / "source"
    with pytest.raises(RuntimeError, match="writer failed"):
        _quick._job("change", tmp_path / "clone", "basic", "local", source=source)

    assert marked == [("failed-writer", source)]


def test_code_bridge_result_rejects_unverified_out_of_root_job(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    root = tmp_path / "code"
    root.mkdir()
    job = {"job_id": "other-job", "cwd": str(tmp_path / "other")}
    monkeypatch.setattr("lazytools.code_bridge._store.default_db_path", lambda: tmp_path / "jobs.sqlite")
    (tmp_path / "jobs.sqlite").touch()
    monkeypatch.setattr("lazytools.code_bridge._store.build_store", lambda path: object())
    monkeypatch.setattr("lazytools.code_bridge._store.build_job_registry", lambda store: object())
    monkeypatch.setattr("lazytools.code_bridge._jobs.find_job", lambda *args: job)
    monkeypatch.setattr("lazytools.code_bridge._mcp.authorize", lambda operation: None)

    with pytest.raises(Exception, match="outside the code root"):
        CodeBridgeTools(str(root)).code_bridge_result("other-job")


def test_writer_brief_names_explicit_check_interpreter(tmp_path: Path) -> None:
    interpreter = tmp_path / ".venv" / "bin" / "python"
    interpreter.parent.mkdir(parents=True)
    interpreter.symlink_to(sys.executable)
    brief = _quick._writer_brief("Make the small change.", [".venv/bin/python -m pytest"], tmp_path)

    assert "Make the small change." in brief
    assert str(interpreter) in brief
    assert f"-> `{Path(sys.executable).resolve()}`" not in brief
    assert f"substitute {sys.executable}" in brief
    assert "interpreter" in brief.lower()
