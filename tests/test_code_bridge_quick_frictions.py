from __future__ import annotations

import concurrent.futures
import sys
from pathlib import Path

import pytest

from lazytools.code_bridge import _quick
from lazytools.code_bridge._mcp import CodeBridgeTools


def test_parallel_quick_branches_are_independent(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(_quick.time, "time", lambda: 1_800_000_000.0)

    with concurrent.futures.ThreadPoolExecutor(max_workers=24) as pool:
        branches = list(pool.map(lambda _: _quick._branch_name(), range(24)))

    assert len(set(branches)) == 24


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
    brief = _quick._writer_brief("Make the small change.", [".venv/bin/python -m pytest"], tmp_path)

    assert "Make the small change." in brief
    assert str(interpreter) in brief
    assert f"substitute {sys.executable}" in brief
    assert "interpreter" in brief.lower()
