from __future__ import annotations

import json
import threading
from pathlib import Path

import pytest

from lazytools.code_bridge import _dispatch, _mcp_dispatch, cli


@pytest.fixture
def wait_tools(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> _mcp_dispatch.DispatchTools:
    monkeypatch.setenv("LAZYTOOLS_CODE_BRIDGE_DB", str(tmp_path / "bridge.sqlite"))
    monkeypatch.setattr(_dispatch, "_tasks", lambda service, project: [
        _dispatch.Task(f"{project}/todo", "0", "todo", {}, None),
        _dispatch.Task(f"{project}/running", "0", "running", {}, None),
    ])
    monkeypatch.setattr(_mcp_dispatch._jobs, "list_jobs", lambda *args, **kwargs: [
        {"job_id": "job", "task_id": "p/running", "status": "running"},
    ])
    return _mcp_dispatch.DispatchTools(projects_db=str(tmp_path / "projects.db"))


def test_ticket_wakes_wait(wait_tools: _mcp_dispatch.DispatchTools, monkeypatch: pytest.MonkeyPatch) -> None:
    ticket = {"approval_id": "approval-1", "job_id": "job", "command": "git push"}
    monkeypatch.setattr(_mcp_dispatch._dispatch_launch.BridgeLauncher, "pending", lambda self: [ticket])

    result = wait_tools.dispatch_wait("p", timeout_s=1)

    assert result["events"] == [{"kind": "ticket", "ticket": ticket}]
    assert result["cursor"]
    assert result["summary"] == "running=1, todo=1"


def test_landed_event_wakes_wait(wait_tools: _mcp_dispatch.DispatchTools, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(_mcp_dispatch._dispatch_launch.BridgeLauncher, "pending", lambda self: [])
    log = wait_tools._log("p")
    log.write_text('{"kind":"ready"}\n', encoding="utf-8")
    timer = threading.Timer(
        0.05, lambda: log.open("a", encoding="utf-8").write(
            '{"kind":"unknown-future-kind"}\n{"kind":"landed","task_id":"p/todo"}\n'
        ),
    )
    timer.start()
    try:
        result = wait_tools.dispatch_wait("p", timeout_s=2)
    finally:
        timer.join()

    assert result["events"] == [{"kind": "landed", "task_id": "p/todo"}]


def test_timeout_returns_empty_with_same_cursor(
    wait_tools: _mcp_dispatch.DispatchTools, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(_mcp_dispatch._dispatch_launch.BridgeLauncher, "pending", lambda self: [])

    result = wait_tools.dispatch_wait("p", timeout_s=0, cursor="")

    assert result == {"events": [], "cursor": "", "summary": "running=1, todo=1"}


def test_cursor_resumes_without_duplicates_and_cli_matches_mcp(
    wait_tools: _mcp_dispatch.DispatchTools, monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    pending = [{"approval_id": "approval-1", "job_id": "job"}]
    monkeypatch.setattr(_mcp_dispatch._dispatch_launch.BridgeLauncher, "pending", lambda self: pending)
    first = wait_tools.dispatch_wait("p", timeout_s=0)
    pending.clear()
    log = wait_tools._log("p")
    log.write_text('{"kind":"landed","task_id":"p/todo"}\n', encoding="utf-8")

    second = wait_tools.dispatch_wait("p", timeout_s=0, cursor=first["cursor"])
    third = wait_tools.dispatch_wait("p", timeout_s=0, cursor=second["cursor"])

    assert second["events"] == [{"kind": "landed", "task_id": "p/todo"}]
    assert third["events"] == []
    assert third["cursor"] == second["cursor"]

    monkeypatch.setenv("LAZYTOOLS_PROJECTS_STORE_DB", str(Path(wait_tools.projects_db)))
    assert cli.main(["dispatch-wait", "--project", "p", "--timeout", "0", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["events"] == []
