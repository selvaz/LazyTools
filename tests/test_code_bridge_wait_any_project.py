"""Combined job and dispatcher project event stream tests."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from lazytools.code_bridge import _dispatch, _store, cli
from lazytools.code_bridge._mcp_fleet import FleetTools


def _job(db: Path, job_id: str, status: str = "running", task_id: str = "p/task"):
    store = _store.build_store(db)
    _store.build_job_registry(store).write(job_id, "task", tool_name="codex", status=status)
    _store.write_meta(store, job_id, {
        "job_id": job_id, "task_id": task_id, "engine": "codex", "where": "local", "cwd": ".",
    })
    return store


@pytest.fixture
def project_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Path]:
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    db = tmp_path / "jobs.sqlite"
    projects_db = tmp_path / "projects.sqlite"
    monkeypatch.setenv("LAZYTOOLS_CODE_BRIDGE_DB", str(db))
    monkeypatch.setenv("LAZYTOOLS_PROJECTS_STORE_DB", str(projects_db))
    log = _store.results_dir() / f"dispatch-{_dispatch.owner_lock('p', str(projects_db)).path.stem}.jsonl"
    log.parent.mkdir(parents=True, exist_ok=True)
    return db, log


def test_dispatcher_published_wakes_wait_any_project(project_env, monkeypatch, capsys):
    db, log = project_env
    appended = False

    def publish(_seconds: float) -> None:
        nonlocal appended
        if not appended:
            appended = True
            log.write_text('{"kind":"published","task_id":"p/task"}\n', encoding="utf-8")

    monkeypatch.setattr(cli.time, "sleep", publish)
    assert cli.main(["wait-any", "--project", "p", "--timeout", "1", "--db", str(db)]) == 0
    assert json.loads(capsys.readouterr().out) == {
        "kind": "published", "task_id": "p/task", "source": "dispatcher",
    }


def test_job_approval_wakes_wait_any_project(project_env, capsys):
    db, _log = project_env
    store = _job(db, "job")
    ticket = _store.build_approval_queue(store).create_ticket(task_id="job", prompt="Approve publish?")

    assert cli.main(["wait-any", "--project", "p", "--timeout", "0", "--db", str(db)]) == 0
    event = json.loads(capsys.readouterr().out)
    assert event["source"] == "job"
    assert event["approval"]["approval_id"] == ticket.approval_id


def test_bridge_events_project_cursor_resumes_without_duplicates(project_env):
    _db, log = project_env
    tools = FleetTools()
    first = tools.bridge_events(projects=["p"])
    log.write_text('{"kind":"published","task_id":"p/task"}\n', encoding="utf-8")

    second = tools.bridge_events(cursor=first["cursor"], projects=["p"])
    third = tools.bridge_events(cursor=second["cursor"], projects=["p"])

    assert second["events"] == [{"kind": "published", "task_id": "p/task", "source": "dispatcher"}]
    assert third["events"] == []


def test_wait_any_without_project_keeps_job_only_behavior(project_env, capsys):
    db, log = project_env
    _job(db, "job")
    log.write_text('{"kind":"published","task_id":"p/task"}\n', encoding="utf-8")

    assert cli.main(["wait-any", "job", "--timeout", "0", "--db", str(db)]) == 3
    assert capsys.readouterr().out == ""

