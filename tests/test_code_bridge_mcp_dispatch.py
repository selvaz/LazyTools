from __future__ import annotations

import argparse
import json
import os
import socket
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from lazytools.code_bridge import _dispatch, _mcp_dispatch, cli
from lazytools.mcp_server.providers import PROVIDER_FACTORIES
from lazytools.mcp_server.server import _scoped_tools, expand_tools


def test_status_uses_board_jobs_tickets_and_log(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LAZYTOOLS_CODE_BRIDGE_DB", str(tmp_path / "bridge.sqlite"))
    monkeypatch.setattr(_dispatch, "_tasks", lambda service, project: [
        _dispatch.Task(f"{project}/a", "0", "todo", {}, None),
        _dispatch.Task(f"{project}/b", "0", "running", {}, None),
    ])
    monkeypatch.setattr(_mcp_dispatch._jobs, "list_jobs", lambda *a, **k: [
        {"job_id": "one", "task_id": "p/b", "status": "running"},
        {"job_id": "two", "task_id": "other/b", "status": "running"},
    ])
    monkeypatch.setattr(_mcp_dispatch._dispatch_launch.BridgeLauncher, "pending", lambda self: [
        {"job_id": "one", "approval_id": "ticket"}, {"job_id": "two", "approval_id": "other"},
    ])
    tools = _mcp_dispatch.DispatchTools(projects_db=str(tmp_path / "projects.db"))
    tools._log("p").write_text('{"kind":"ready"}\n{"kind":"launched"}\n', encoding="utf-8")
    status = tools.dispatch_status("p", last_n=1)
    assert status["tasks_by_status"] == {"todo": ["p/a"], "running": ["p/b"]}
    assert status["task_counts"] == {"todo": 1, "running": 1}
    assert [j["job_id"] for j in status["running_jobs"]] == ["one"]
    assert [t["approval_id"] for t in status["pending_tickets"]] == ["ticket"]
    assert status["events"] == [{"kind": "launched"}]
    assert not status["running"]
    assert status["launch_mode"] is None
    tools.launch_mode = "legacy"
    assert tools.dispatch_status("p")["launch_mode"] == "legacy"


def test_dispatch_status_cli_json_equals_mcp_payload(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    projects_db = tmp_path / "projects.db"
    bridge_db = tmp_path / "bridge.sqlite"
    monkeypatch.setenv("LAZYTOOLS_PROJECTS_STORE_DB", str(projects_db))
    monkeypatch.setenv("LAZYTOOLS_CODE_BRIDGE_DB", str(bridge_db))
    monkeypatch.setattr(_dispatch, "_tasks", lambda service, project: [
        _dispatch.Task(f"{project}/a", "0", "todo", {}, None),
    ])
    monkeypatch.setattr(_mcp_dispatch._jobs, "list_jobs", lambda *a, **k: [])
    monkeypatch.setattr(_mcp_dispatch._dispatch_launch.BridgeLauncher, "pending", lambda self: [])
    tools = _mcp_dispatch.DispatchTools(projects_db=str(projects_db))
    tools._log("p").write_text('{"kind":"ready"}\n', encoding="utf-8")

    expected = tools.dispatch_status("p", last_n=1)
    assert cli.main(["dispatch-status", "--project", "p", "--last", "1",
                     "--db", str(bridge_db), "--json"]) == 0
    assert json.loads(capsys.readouterr().out) == expected


def test_dispatch_stop_cli_writes_stop_file_and_mcp_status_reports_stopped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    projects_db = tmp_path / "projects.db"
    monkeypatch.setenv("LAZYTOOLS_PROJECTS_STORE_DB", str(projects_db))
    tools = _mcp_dispatch.DispatchTools(projects_db=str(projects_db))
    owner = {"pid": 123, "instance_id": "owner"}
    owners = iter([owner, None, None])
    monkeypatch.setattr(_dispatch, "live_owner", lambda lock: next(owners))
    tools._lock("p").lock_dir.mkdir(parents=True, exist_ok=True)

    assert cli.main(["dispatch-stop", "--project", "p"]) == 0
    assert json.loads(capsys.readouterr().out) == {"ok": True, "running": False}
    assert _dispatch.stop_path(tools._lock("p")).read_text(encoding="utf-8") == "owner"
    monkeypatch.setattr(_dispatch, "_tasks", lambda service, project: [])
    monkeypatch.setattr(_mcp_dispatch._jobs, "list_jobs", lambda *a, **k: [])
    monkeypatch.setattr(_mcp_dispatch._dispatch_launch.BridgeLauncher, "pending", lambda self: [])
    assert tools.dispatch_status("p")["running"] is False


def test_launch_mode_validation_and_provider(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="launch_mode"):
        _mcp_dispatch.DispatchTools(launch_mode="invalid")
    tools = PROVIDER_FACTORIES["dispatch"](
        True, data_source={"projects_store_db": str(tmp_path / "projects.db"),
                           "dispatch_launch_mode": "legacy"},
    )
    assert tools.launch_mode == "legacy"


@pytest.mark.parametrize("has_error, expected_ok", [(True, False), (False, True)])
def test_doctor_returns_findings(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, has_error: bool, expected_ok: bool,
) -> None:
    tools = _mcp_dispatch.DispatchTools(projects_db=str(tmp_path / "projects.db"))
    findings = [{"severity": "error", "code": "example"}] if has_error else []
    monkeypatch.setattr(_mcp_dispatch.subprocess, "run", lambda *a, **k: subprocess.CompletedProcess(
        a[0], 1 if has_error else 0, json.dumps({"findings": findings}), ""))
    assert tools.dispatch_doctor("p") == {"ok": expected_ok, "findings": findings}


def test_doctor_passes_registry_and_roots_to_child(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("LAZYTOOLS_CODE_BRIDGE_REGISTRY_DB", "registry.sqlite")
    tools = _mcp_dispatch.DispatchTools(projects_db="projects.db")
    expected_env = dict(os.environ)
    expected_env["LAZYTOOLS_PROJECTS_STORE_DB"] = str(tmp_path / "projects.db")
    for name in _mcp_dispatch._STORE_ENV_VARS:
        if expected_env.get(name) and expected_env[name] != ":memory:":
            expected_env[name] = str(Path(expected_env[name]).expanduser().resolve())
    calls = []

    def run(argv: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        calls.append((argv, kwargs))
        return subprocess.CompletedProcess(argv, 0, '{"findings": []}', "")

    monkeypatch.setattr(_mcp_dispatch.subprocess, "run", run)
    assert tools.dispatch_doctor("p", {"owner/repo": "checkout"}, land=True) == {"ok": True, "findings": []}
    assert calls == [([sys.executable, "-m", "lazytools.code_bridge", "doctor", "--project", "p", "--json",
                       "--repo-root", f"owner/repo={tmp_path / 'checkout'}", "--land"],
                      {"env": expected_env, "cwd": None, "capture_output": True, "text": True, "encoding": "utf-8",
                       "errors": "replace", "stdin": subprocess.DEVNULL, "check": False})]


def test_doctor_passes_cwd_and_worktree_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    checkout = tmp_path / "checkout"
    checkout.mkdir()
    tools = _mcp_dispatch.DispatchTools(projects_db="projects.db")
    calls = []

    def run(argv: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        calls.append((argv, kwargs))
        return subprocess.CompletedProcess(argv, 0, '{"findings": []}', "")

    monkeypatch.setattr(_mcp_dispatch.subprocess, "run", run)
    assert tools.dispatch_doctor("p", cwd="checkout", worktree_root="worktrees")["ok"]
    assert calls[0][0][-2:] == ["--worktree-root", str(tmp_path / "worktrees")]
    assert calls[0][1]["cwd"] == checkout
    assert _mcp_dispatch.cli.build_parser().parse_args(calls[0][0][3:]).worktree_root == str(tmp_path / "worktrees")
    with pytest.raises(ValueError, match="cwd must be an existing directory"):
        tools.dispatch_doctor("p", cwd="missing")


def test_doctor_does_not_modify_server_environment(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    tools = _mcp_dispatch.DispatchTools(projects_db=str(tmp_path / "projects.db"))
    before = dict(os.environ)

    def run(argv: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        assert dict(os.environ) == before
        monkeypatch.setenv("CONCURRENT_CHANGE", "preserved")
        return subprocess.CompletedProcess(argv, 0, '{"findings": []}', "")

    monkeypatch.setattr(_mcp_dispatch.subprocess, "run", run)
    tools.dispatch_doctor("p")
    assert dict(os.environ) == {**before, "CONCURRENT_CHANGE": "preserved"}


def test_doctor_reports_child_failure(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    tools = _mcp_dispatch.DispatchTools(projects_db=str(tmp_path / "projects.db"))
    monkeypatch.setattr(_mcp_dispatch.subprocess, "run", lambda *a, **k: subprocess.CompletedProcess(
        a[0], 2, "", "startup failed"))
    with pytest.raises(RuntimeError, match="startup failed"):
        tools.dispatch_doctor("p")


def test_start_passes_configured_launch_mode(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    tools = _mcp_dispatch.DispatchTools(allow_write=True, projects_db=str(tmp_path / "projects.db"),
                                        launch_mode="legacy")
    calls = []
    monkeypatch.setattr(_mcp_dispatch.cli, "_spawn_detached", lambda argv, path, **kw: calls.append(argv) or 123)
    owners = iter([None, {"pid": 123}])
    monkeypatch.setattr(_dispatch, "live_owner", lambda lock: next(owners))
    assert tools.dispatch_start("p")["ok"]
    assert calls[0][-2:] == ["--launch-mode", "legacy"]


def test_write_gate_and_live_owner(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LAZYTOOLS_CODE_BRIDGE_DB", str(tmp_path / "bridge.sqlite"))
    tools = _mcp_dispatch.DispatchTools(projects_db=str(tmp_path / "projects.db"))
    assert set(expand_tools([tools], read_only=True)) == {"dispatch_status", "dispatch_wait", "dispatch_doctor"}
    assert not _scoped_tools(expand_tools([_mcp_dispatch.DispatchTools(allow_write=True)], read_only=False))
    with pytest.raises(PermissionError):
        tools.dispatch_start("p")
    lock = tools._lock("p")
    lock.acquire("owner", metadata={"host": socket.gethostname().casefold(),
                                    "started_at": _dispatch._lockfile.process_start_time(os.getpid()),
                                    "instance_id": "owner"})
    try:
        assert not _mcp_dispatch.DispatchTools(allow_write=True, projects_db=tools.projects_db).dispatch_start("p")["ok"]
    finally:
        lock.release()


def test_cloud_recovery_tools_are_unsafe(monkeypatch: pytest.MonkeyPatch) -> None:
    tools = _mcp_dispatch.DispatchTools()
    assert "bridge_cloud_sync" not in expand_tools([tools], read_only=False)
    assert "bridge_resync" not in expand_tools([tools], read_only=False)
    with pytest.raises(PermissionError, match="allow-unsafe"):
        tools.bridge_cloud_sync()
    with pytest.raises(PermissionError, match="allow-unsafe"):
        tools.bridge_resync("job", "provider returned HTTP 429")

    unsafe = _mcp_dispatch.DispatchTools(allow_write=True)
    assert "bridge_cloud_sync" not in expand_tools([unsafe], read_only=True)
    assert "bridge_resync" not in expand_tools([unsafe], read_only=True)


def test_cloud_sync_reports_each_job_outcome(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(_mcp_dispatch.cli, "sync_cloud_jobs", lambda db: [
        {"job_id": "finished", "action": "landed", "detail": "https://example.invalid/pr/1"},
        {"job_id": "running", "action": "waiting", "detail": "provider task is pending"},
    ])

    assert _mcp_dispatch.DispatchTools(allow_write=True).bridge_cloud_sync() == {
        "jobs": [
            {"job_id": "finished", "outcome": "landed", "detail": "https://example.invalid/pr/1"},
            {"job_id": "running", "outcome": "waiting", "detail": "provider task is pending"},
        ],
        "ok": True,
    }


def test_resync_reports_recovered_job_and_reason(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = []

    def resync(db: Path | None, job_id: str, reason: str) -> dict[str, str]:
        calls.append((db, job_id, reason))
        return {"job_id": job_id, "status": "done", "cloud_status": "ready"}

    monkeypatch.setattr(_mcp_dispatch.cli, "resync_job", resync)
    result = _mcp_dispatch.DispatchTools(allow_write=True).bridge_resync("failed", "provider returned HTTP 429")
    assert result == {"job_id": "failed", "outcome": "done", "detail": "ready"}
    assert calls == [(None, "failed", "provider returned HTTP 429")]


@pytest.mark.parametrize("reviewer_memory", [True, False])
def test_start_detaches_and_stop_requests_owner(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, reviewer_memory: bool,
) -> None:
    monkeypatch.setenv("LAZYTOOLS_CODE_BRIDGE_DB", str(tmp_path / "bridge.sqlite"))
    tools = _mcp_dispatch.DispatchTools(allow_write=True, projects_db=str(tmp_path / "projects.db"))
    calls = []
    monkeypatch.setattr(_mcp_dispatch.cli, "_spawn_detached", lambda argv, path, **kw: calls.append((argv, path, kw)) or 123)
    owners = iter([None, {"pid": 456, "instance_id": "abc"}])
    monkeypatch.setattr(_dispatch, "live_owner", lambda lock: next(owners))
    result = tools.dispatch_start("p", {"repo": "checkout"}, "worktrees", True,
                                  reviewer_memory=reviewer_memory)
    assert result["ok"]
    assert result["pid"] == 456
    assert result["launcher_pid"] == 123
    assert result["owner"] == {"pid": 456, "instance_id": "abc"}
    assert calls[0][2]["cwd"] is None
    assert calls[0][0][3:] == ["dispatch", "--project", "p", "--supervise", "--json", "--repo-root",
                              f"repo={Path('checkout').resolve()}", "--worktree-root", str(Path("worktrees").resolve()),
                              "--land"] + ([] if reviewer_memory else ["--no-reviewer-memory"])
    owner = {"pid": 456, "instance_id": "abc"}
    owners = iter([owner, None])
    monkeypatch.setattr(_dispatch, "live_owner", lambda lock: next(owners))
    tools._lock("p").lock_dir.mkdir(parents=True, exist_ok=True)
    assert tools.dispatch_stop("p")["running"] is False
    assert _dispatch.stop_path(tools._lock("p")).read_text() == "abc"


def test_start_resolves_cwd(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LAZYTOOLS_CODE_BRIDGE_DB", str(tmp_path / "bridge.sqlite"))
    monkeypatch.chdir(tmp_path)
    tools = _mcp_dispatch.DispatchTools(allow_write=True, projects_db=str(tmp_path / "projects.db"))
    calls = []
    monkeypatch.setattr(_mcp_dispatch.cli, "_spawn_detached", lambda argv, path, **kw: calls.append(kw) or 123)
    owners = iter([None, {"pid": 123, "instance_id": "abc"}])
    monkeypatch.setattr(_dispatch, "live_owner", lambda lock: next(owners))
    assert tools.dispatch_start("p", cwd=".")["ok"]
    assert calls[0]["cwd"] == tmp_path.resolve()


def test_start_rejects_missing_cwd(tmp_path: Path) -> None:
    tools = _mcp_dispatch.DispatchTools(allow_write=True, projects_db=str(tmp_path / "projects.db"))
    with pytest.raises(ValueError, match="cwd must be an existing directory"):
        tools.dispatch_start("p", cwd=str(tmp_path / "missing"))


def test_reused_pid_owner_is_reclaimed(tmp_path: Path) -> None:
    lock = _dispatch.owner_lock("p", str(tmp_path / "projects.db"))
    lock.lock_dir.mkdir(parents=True)
    lock.path.write_text(json.dumps({"pid": os.getpid(), "job_id": "old", "instance_id": "old",
                                    "host": socket.gethostname().casefold(), "started_at": "reused"}))
    assert _dispatch.live_owner(lock) is None
    assert lock.acquire("new", metadata={"host": socket.gethostname().casefold(),
                                         "started_at": _dispatch._lockfile.process_start_time(os.getpid()),
                                         "instance_id": "new"}) == "old"
    try:
        assert _dispatch.live_owner(lock)["instance_id"] == "new"
    finally:
        lock.release()


def test_start_reports_early_child_exit(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LAZYTOOLS_CODE_BRIDGE_DB", str(tmp_path / "bridge.sqlite"))
    tools = _mcp_dispatch.DispatchTools(allow_write=True, projects_db=str(tmp_path / "projects.db"))
    def spawn(argv: list[str], path: Path, **kwargs: object) -> int:
        path.write_text("startup failed\n", encoding="utf-8")
        return 123
    monkeypatch.setattr(_mcp_dispatch.cli, "_spawn_detached", spawn)
    monkeypatch.setattr(_dispatch._lockfile, "_pid_alive", lambda pid: False)
    result = tools.dispatch_start("p")
    assert result["ok"] is False
    assert result["pid"] == 123
    assert result["error"] == "dispatcher exited before acquiring ownership"
    assert "startup failed" in result["log_tail"]


def test_start_waits_for_owner_while_process_alive(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    tools = _mcp_dispatch.DispatchTools(allow_write=True, projects_db=str(tmp_path / "projects.db"))
    monkeypatch.setattr(_mcp_dispatch.cli, "_spawn_detached", lambda *a, **k: 123)
    owners = iter([None, None, {"pid": 456}])
    monkeypatch.setattr(_dispatch, "live_owner", lambda lock: next(owners))
    monkeypatch.setattr(_dispatch._lockfile, "_pid_alive", lambda pid: True)
    monkeypatch.setattr(_mcp_dispatch.time, "sleep", lambda seconds: None)
    result = tools.dispatch_start("p")
    assert result["ok"] is True
    assert result["pid"] == 456
    assert result["launcher_pid"] == 123


def test_start_reports_still_starting_at_deadline(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    tools = _mcp_dispatch.DispatchTools(allow_write=True, projects_db=str(tmp_path / "projects.db"))
    monkeypatch.setattr(_mcp_dispatch.cli, "_spawn_detached", lambda *a, **k: 123)
    monkeypatch.setattr(_dispatch, "live_owner", lambda lock: None)
    monkeypatch.setattr(_dispatch._lockfile, "_pid_alive", lambda pid: True)
    times = iter([0.0, 60.0])
    monkeypatch.setattr(_mcp_dispatch.time, "monotonic", lambda: next(times))
    result = tools.dispatch_start("p")
    assert result == {"ok": True, "status": "starting", "pid": 123, "launcher_pid": 123,
                      "log_path": str(tools._log("p"))}


def test_supervise_restarts_once(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = []
    class FakeDispatcher:
        def __init__(self, *args: object, **kwargs: object) -> None:
            self.sleep = lambda seconds: calls.append(seconds)
        def run(self, **kwargs: object) -> int:
            calls.append("run")
            if calls.count("run") == 1:
                raise RuntimeError("crash")
            return 0
        def _event(self, *args: object) -> None:
            calls.append(args)
    monkeypatch.setattr(_dispatch, "Dispatcher", FakeDispatcher)
    monkeypatch.setattr(_dispatch, "_routers", lambda *a, latest_cloud_job: (None, None))
    monkeypatch.setattr(_dispatch._concurrency, "load_config", lambda: SimpleNamespace(limits={}))
    args = argparse.Namespace(project="p", dry_run=False, repo_root=[], worktree_root=None, db=None,
                              parallel=None, once=False, supervise=True)
    assert _dispatch._dispatch_main(args) == 0
    assert calls[0] == ("started", "p", "launch_mode=auto")
    assert calls[1] == "run" and calls[2][0] == "restart" and calls[3:] == [5.0, "run"]


@pytest.mark.parametrize("explicit", [False, True])
def test_dispatch_knowledge_store_env_default(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, explicit: bool) -> None:
    env_path = tmp_path / "env.sqlite"
    explicit_path = tmp_path / "explicit.sqlite"
    monkeypatch.setenv("LAZYTOOLS_KNOWLEDGE_DB", str(env_path))
    stores = []
    class Store:
        def close(self) -> None:
            pass
    monkeypatch.setattr(_dispatch._store, "build_store", lambda path: stores.append(path) or Store())
    events = []
    class FakeDispatcher:
        def __init__(self, *args: object, **kwargs: object) -> None:
            assert isinstance(kwargs["knowledge_store"], Store)
        def _event(self, *args: object) -> None:
            events.append(args)
        def run(self, **kwargs: object) -> int:
            return 0
    monkeypatch.setattr(_dispatch, "Dispatcher", FakeDispatcher)
    monkeypatch.setattr(_dispatch, "_routers", lambda *a, latest_cloud_job: (None, None))
    monkeypatch.setattr(_dispatch._concurrency, "load_config", lambda: SimpleNamespace(limits={}))
    args = argparse.Namespace(project="p", dry_run=False, repo_root=[], worktree_root=None, db=None,
                              parallel=None, once=False, supervise=False,
                              knowledge_db=explicit_path if explicit else None)
    assert _dispatch._dispatch_main(args) == 0
    assert stores == [explicit_path if explicit else env_path]
    assert events == [("started", "p", "launch_mode=auto")]


def test_start_passes_absolute_store_paths_to_another_cwd(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.chdir(tmp_path)
    for name in ("LAZYTOOLS_CODE_BRIDGE_DB", "LAZYTOOLS_CODE_BRIDGE_REGISTRY_DB", "LAZYTOOLS_KNOWLEDGE_DB"):
        monkeypatch.setenv(name, f"{name.lower()}.sqlite")
    checkout = tmp_path / "checkout"
    checkout.mkdir()
    tools = _mcp_dispatch.DispatchTools(allow_write=True, projects_db="projects.sqlite")
    assert tools.projects_db == str(tmp_path / "projects.sqlite")
    calls = []
    monkeypatch.setattr(_mcp_dispatch.cli, "_spawn_detached", lambda argv, path, **kw: calls.append(kw) or 123)
    owners = iter([None, {"pid": 456, "instance_id": "abc"}])
    monkeypatch.setattr(_dispatch, "live_owner", lambda lock: next(owners))
    assert tools.dispatch_start("p", cwd=str(checkout))["ok"]
    env = calls[0]["env"]
    assert env["LAZYTOOLS_PROJECTS_STORE_DB"] == str(tmp_path / "projects.sqlite")
    for name in ("LAZYTOOLS_CODE_BRIDGE_DB", "LAZYTOOLS_CODE_BRIDGE_REGISTRY_DB", "LAZYTOOLS_KNOWLEDGE_DB"):
        assert env[name] == str(tmp_path / f"{name.lower()}.sqlite")
