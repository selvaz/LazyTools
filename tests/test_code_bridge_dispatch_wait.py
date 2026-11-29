from __future__ import annotations

import json
import re
import sqlite3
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


def test_ticket_for_terminal_job_does_not_wake_wait(
    wait_tools: _mcp_dispatch.DispatchTools, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(_mcp_dispatch._jobs, "list_jobs", lambda *args, **kwargs: [
        {"job_id": "finished", "task_id": "p/done", "status": "done"},
    ])
    monkeypatch.setattr(_mcp_dispatch._dispatch_launch.BridgeLauncher, "pending", lambda self: [
        {"approval_id": "stale", "job_id": "finished"},
    ])

    result = wait_tools.dispatch_wait("p", timeout_s=0)

    assert result["events"] == []


def test_landed_event_wakes_wait(wait_tools: _mcp_dispatch.DispatchTools, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(_mcp_dispatch._dispatch_launch.BridgeLauncher, "pending", lambda self: [])
    log = wait_tools._log("p")
    log.write_text('{"kind":"ready"}\n', encoding="utf-8")
    appended = False

    def append_on_first_sleep(_seconds: float) -> None:
        nonlocal appended
        if not appended:
            appended = True
            with log.open("a", encoding="utf-8") as stream:
                stream.write(
                    '{"kind":"unknown-future-kind"}\n{"kind":"landed","task_id":"p/todo"}\n'
                )

    monkeypatch.setattr(_mcp_dispatch.time, "sleep", append_on_first_sleep)
    result = wait_tools.dispatch_wait("p", timeout_s=2)

    assert result["events"] == [{"kind": "landed", "task_id": "p/todo"}]


def test_timeout_advances_cursor_past_complete_log_lines(
    wait_tools: _mcp_dispatch.DispatchTools, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(_mcp_dispatch._dispatch_launch.BridgeLauncher, "pending", lambda self: [])

    initial = wait_tools.dispatch_wait("p", timeout_s=0)
    line = '{"kind":"ready"}\n'
    wait_tools._log("p").write_text(line, encoding="utf-8")
    result = wait_tools.dispatch_wait("p", timeout_s=0, cursor=initial["cursor"])

    assert result["events"] == []
    assert result["cursor"]
    assert _mcp_dispatch._read_wait_cursor("p", result["cursor"])[0] == len(line.encode())


def test_cursor_resumes_without_duplicates_and_cli_matches_mcp(
    wait_tools: _mcp_dispatch.DispatchTools, monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    pending = [{"approval_id": "approval-1", "job_id": "job"}]
    monkeypatch.setattr(_mcp_dispatch._dispatch_launch.BridgeLauncher, "pending", lambda self: pending)
    first = wait_tools.dispatch_wait("p", timeout_s=0)
    repeated = wait_tools.dispatch_wait("p", timeout_s=0, cursor=first["cursor"])
    assert repeated["events"] == []
    pending.clear()
    log = wait_tools._log("p")
    log.write_text('{"kind":"landed","task_id":"p/todo"}\n', encoding="utf-8")

    second = wait_tools.dispatch_wait("p", timeout_s=0, cursor=first["cursor"])
    third = wait_tools.dispatch_wait("p", timeout_s=0, cursor=second["cursor"])

    assert second["events"] == [{"kind": "landed", "task_id": "p/todo"}]
    assert third["events"] == []
    assert third["cursor"] == second["cursor"]

    monkeypatch.setenv("LAZYTOOLS_PROJECTS_STORE_DB", str(Path(wait_tools.projects_db)))
    assert cli.main(["dispatch-wait", "--project", "p", "--timeout", "0", "--json"]) == 3
    assert json.loads(capsys.readouterr().out)["events"] == []


def test_snapshot_does_not_repeat_line_appended_during_read(
    wait_tools: _mcp_dispatch.DispatchTools, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(_mcp_dispatch._dispatch_launch.BridgeLauncher, "pending", lambda self: [])
    first = wait_tools.dispatch_wait("p", timeout_s=0)
    log = wait_tools._log("p")
    log.write_text('{"kind":"ready"}\n', encoding="utf-8")
    original_open = Path.open
    appended = False

    def appending_open(path: Path, *args: object, **kwargs: object):  # type: ignore[no-untyped-def]
        nonlocal appended
        if path == log and args and args[0] == "rb" and not appended:
            appended = True
            with original_open(log, "a", encoding="utf-8") as stream:
                stream.write('{"kind":"landed","task_id":"p/todo"}\n')
        return original_open(path, *args, **kwargs)

    monkeypatch.setattr(Path, "open", appending_open)
    snapshot = wait_tools.dispatch_wait("p", timeout_s=0, cursor=first["cursor"])
    landed = wait_tools.dispatch_wait("p", timeout_s=0, cursor=snapshot["cursor"])
    repeated = wait_tools.dispatch_wait("p", timeout_s=0, cursor=landed["cursor"])

    assert snapshot["events"] == []
    assert landed["events"] == [{"kind": "landed", "task_id": "p/todo"}]
    assert repeated["events"] == []


def test_half_written_line_is_read_after_completion(
    wait_tools: _mcp_dispatch.DispatchTools, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(_mcp_dispatch._dispatch_launch.BridgeLauncher, "pending", lambda self: [])
    first = wait_tools.dispatch_wait("p", timeout_s=0)
    log = wait_tools._log("p")
    log.write_text('{"kind":"landed",', encoding="utf-8")

    half = wait_tools.dispatch_wait("p", timeout_s=0, cursor=first["cursor"])
    assert _mcp_dispatch._read_wait_cursor("p", half["cursor"])[0] == 0
    with log.open("a", encoding="utf-8") as stream:
        stream.write('"task_id":"p/todo"}\n')

    complete = wait_tools.dispatch_wait("p", timeout_s=0, cursor=half["cursor"])
    assert complete["events"] == [{"kind": "landed", "task_id": "p/todo"}]


def test_all_literal_failure_events_are_actionable() -> None:
    source = Path(_dispatch.__file__).read_text(encoding="utf-8")
    emitted_failures = set(re.findall(r'_event\("([^"\n]*fail(?:ed|ure)[^"\n]*)"', source))

    assert emitted_failures <= _dispatch.ACTIONABLE_EVENT_KINDS


def test_store_busy_returns_dispatcher_events_without_losing_them(
    wait_tools: _mcp_dispatch.DispatchTools, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(_mcp_dispatch._dispatch_launch.BridgeLauncher, "pending", lambda self: [])
    initial = wait_tools.dispatch_wait("p", timeout_s=0)
    wait_tools._log("p").write_text('{"kind":"landed","task_id":"p/todo"}\n', encoding="utf-8")
    monkeypatch.setattr(
        _dispatch, "_tasks", lambda service, project: (_ for _ in ()).throw(sqlite3.OperationalError("database locked")),
    )

    result = wait_tools.dispatch_wait("p", timeout_s=0, cursor=initial["cursor"])

    assert result["events"] == [{"kind": "landed", "task_id": "p/todo"}]


def test_non_transient_store_error_is_not_hidden(
    wait_tools: _mcp_dispatch.DispatchTools, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(_dispatch, "_tasks", lambda service, project: (_ for _ in ()).throw(RuntimeError("bug")))

    with pytest.raises(RuntimeError, match="bug"):
        wait_tools.dispatch_wait("p", timeout_s=0)


@pytest.mark.parametrize("cursor", ["not-a-cursor", ""])
def test_invalid_cursor_is_rejected(
    wait_tools: _mcp_dispatch.DispatchTools, cursor: str,
) -> None:
    if not cursor:
        cursor = _mcp_dispatch._wait_cursor("other", 0, set())

    with pytest.raises(ValueError, match="invalid or belongs to another project"):
        wait_tools.dispatch_wait("p", timeout_s=0, cursor=cursor)


@pytest.mark.parametrize("offset", [-1, True])
def test_invalid_cursor_offset_is_rejected(offset: int) -> None:
    state = _mcp_dispatch._events.WatchState(
        watched=[], started_at=offset, seen_jobs={"project": "p"},
    )

    with pytest.raises(ValueError, match="invalid or belongs to another project"):
        _mcp_dispatch._read_wait_cursor("p", _mcp_dispatch._events.encode_cursor(state))
