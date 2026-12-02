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


def test_bridge_events_uses_configured_projects_store(project_env, monkeypatch):
    _db, log = project_env
    # The MCP configuration must win even when the process environment points elsewhere.
    configured_db = log.parent.parent / "projects.sqlite"
    monkeypatch.setenv("LAZYTOOLS_PROJECTS_STORE_DB", str(log.parent / "wrong.sqlite"))
    tools = FleetTools(projects_db=str(configured_db))
    first = tools.bridge_events(projects=["p"])
    log.write_text('{"kind":"published","task_id":"p/task"}\n', encoding="utf-8")

    assert tools.bridge_events(cursor=first["cursor"], projects=["p"])["events"] == [
        {"kind": "published", "task_id": "p/task", "source": "dispatcher"},
    ]


def test_wait_any_without_project_keeps_job_only_behavior(project_env, capsys):
    db, log = project_env
    _job(db, "job")
    log.write_text('{"kind":"published","task_id":"p/task"}\n', encoding="utf-8")

    assert cli.main(["wait-any", "job", "--timeout", "0", "--db", str(db)]) == 3
    assert capsys.readouterr().out == ""


def test_project_wait_does_not_pick_up_unrelated_new_job(project_env, monkeypatch, capsys):
    db, _log = project_env
    created = False

    def create_unrelated(_seconds: float) -> None:
        nonlocal created
        if not created:
            created = True
            _job(db, "unrelated", status="done", task_id="other/task")

    monkeypatch.setattr(cli.time, "sleep", create_unrelated)
    assert cli.main(["wait-any", "--project", "p", "--timeout", "0.01", "--db", str(db)]) == 3
    assert capsys.readouterr().out == ""


def test_all_active_project_follow_picks_up_new_job_in_other_project(project_env, monkeypatch, capsys):
    db, _log = project_env
    _job(db, "existing", task_id="p/existing")
    created = False
    now = 0.0  # simulated clock: the deadline stays open until the new job was seen

    def create_other_project_job(_seconds: float) -> None:
        nonlocal created, now
        if not created:
            created = True
            _job(db, "new-job", status="done", task_id="q/new")
        else:
            now += 60  # the job was reported on the previous pass: expire the deadline

    monkeypatch.setattr(cli.time, "sleep", create_other_project_job)
    monkeypatch.setattr(cli.time, "monotonic", lambda: now)
    assert cli.main([
        "wait-any", "--all-active", "--project", "p", "--loop", "--follow",
        "--timeout", "1", "--db", str(db),
    ]) == 3
    assert created
    assert json.loads(capsys.readouterr().out)["job_id"] == "new-job"


def test_explicit_follow_does_not_replay_existing_project_jobs(project_env, capsys):
    db, _log = project_env
    _job(db, "watched", task_id="p/watched")
    _job(db, "historical", status="done", task_id="p/historical")

    assert cli.main([
        "wait-any", "watched", "--project", "p", "--loop", "--follow",
        "--timeout", "0", "--db", str(db),
    ]) == 3
    assert capsys.readouterr().out == ""


def test_wait_any_cursor_resumes_combined_dispatch_stream(project_env, capsys):
    db, log = project_env
    assert cli.main(["wait-any", "--project", "p", "--cursor", "--timeout", "0", "--db", str(db)]) == 3
    cursor = json.loads(capsys.readouterr().out)["cursor"]
    log.write_text(
        '{"kind":"published","task_id":"p/one"}\n'
        '{"kind":"landed","task_id":"p/two"}\n',
        encoding="utf-8",
    )

    assert cli.main([
        "wait-any", "--project", "p", "--cursor", cursor, "--timeout", "0", "--db", str(db),
    ]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert [event["task_id"] for event in payload["events"]] == ["p/one", "p/two"]

    assert cli.main([
        "wait-any", "--project", "p", "--cursor", payload["cursor"], "--timeout", "0", "--db", str(db),
    ]) == 3
    assert json.loads(capsys.readouterr().out)["events"] == []


@pytest.mark.parametrize("unsupported", [
    ["missing-job"],
    ["--all-active"],
    ["--events", "approval"],
    ["--loop"],
    ["--loop", "--follow"],
])
def test_wait_any_cursor_rejects_ignored_stream_options(project_env, capsys, unsupported):
    db, _log = project_env
    assert cli.main([
        "wait-any", *unsupported, "--project", "p", "--cursor", "--timeout", "0", "--db", str(db),
    ]) == 2
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "cannot be combined with --cursor" in captured.err


def test_bridge_events_attachment_retains_partial_dispatch_record(project_env):
    _db, log = project_env
    log.write_bytes(b'{"kind":"published",')
    tools = FleetTools()
    initial = tools.bridge_events(projects=["p"])
    with log.open("ab") as stream:
        stream.write(b'"task_id":"p/task"}\n')

    assert tools.bridge_events(cursor=initial["cursor"], projects=["p"])["events"] == [
        {"kind": "published", "task_id": "p/task", "source": "dispatcher"},
    ]
