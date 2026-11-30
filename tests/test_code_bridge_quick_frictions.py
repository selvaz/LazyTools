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


def test_code_bridge_result_reads_recorded_quick_job(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    root = tmp_path / "code"
    root.mkdir()
    quick_clone = tmp_path / "lazytools-quick-worktrees" / "quick-1" / "repo"
    job = {"job_id": "quick-job", "cwd": str(quick_clone)}
    monkeypatch.setattr("lazytools.code_bridge._store.default_db_path", lambda: tmp_path / "jobs.sqlite")
    (tmp_path / "jobs.sqlite").touch()
    monkeypatch.setattr("lazytools.code_bridge._store.build_store", lambda path: object())
    monkeypatch.setattr("lazytools.code_bridge._store.build_job_registry", lambda store: object())
    monkeypatch.setattr("lazytools.code_bridge._jobs.find_job", lambda *args: job)
    monkeypatch.setattr("lazytools.code_bridge._mcp.authorize", lambda operation: None)
    monkeypatch.setattr("lazytools.code_bridge._mcp.record_operation", lambda *args: None)
    tools = CodeBridgeTools(str(root))
    monkeypatch.setattr(tools, "_call", lambda argv, timeout: {"job_id": argv[1], "result": "done"})

    assert tools.code_bridge_result("quick-job")["result"] == "done"


def test_writer_brief_names_check_interpreter() -> None:
    brief = _quick._writer_brief("Make the small change.")

    assert "Make the small change." in brief
    assert sys.executable in brief
    assert "interpreter" in brief.lower()
