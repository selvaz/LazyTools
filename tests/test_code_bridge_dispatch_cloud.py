"""Cloud placement in `dispatch`: a fake cloud launcher against the real task service."""
from __future__ import annotations

import sqlite3
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from lazybridge import Store

from lazytools.code_bridge import _cloud, _cloud_land, _concurrency, _dispatch, _jobs, _store
from lazytools.code_bridge._dispatch import Dispatcher
from lazytools.code_bridge._dispatch_launch import BridgeLauncher, CloudSlotUnavailable, cloud_job_id
from lazytools.connectors.projects import ProjectsTools
from lazytools.projects.plan_edit import _board_key
from lazytools.projects.task_service import ProjectTaskService, TaskPrincipal
from lazytools.routing import RoutingDecision

PROJECT = "cloudp"
PRINCIPAL = TaskPrincipal(actor="code-bridge-dispatch", role="orchestrator", projects=(PROJECT,))


def codex_placement(_task: dict[str, Any], tier: str) -> tuple[RoutingDecision, str]:
    return RoutingDecision(tier, "codex", None, None, "only_eligible_provider", True), "env-123"


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(repo), *args], text=True, capture_output=True, check=True).stdout.strip()


def _repo(path: Path) -> str:
    path.mkdir(parents=True)
    _git(path, "init", "-q", "-b", "main")
    _git(path, "config", "user.name", "Test")
    _git(path, "config", "user.email", "test@example.invalid")
    (path / "ok.py").write_text("raise SystemExit(0)\n")
    (path / "bad.py").write_text("print('assertion failed'); raise SystemExit(1)\n")
    _git(path, "add", ".")
    _git(path, "commit", "-qm", "Landed work")
    return _git(path, "rev-parse", "HEAD")


class FakeCloudLauncher:
    def __init__(self, checkout: Path, sha: str) -> None:
        self.checkout, self.sha = checkout, sha
        self.jobs: dict[str, dict[str, Any]] = {}
        self.launches: list[tuple[str, str, str]] = []
        self.free = True
        self.cancelled: list[str] = []
        self.rebase_landings: list[str] = []

    def launch(self, task: dict[str, Any], claim: dict[str, Any]) -> str:
        raise AssertionError("a cloud task must not take the local launch path")

    def job(self, job_ref: str) -> dict[str, Any] | None:
        return self.jobs.get(job_ref)

    def find(self, task_id: str, attempt: int) -> dict[str, Any] | None:
        return None

    def cloud_free(self, engine_family: str) -> bool:
        return self.free

    def launch_cloud(self, task: dict[str, Any], claim: dict[str, Any], job_id: str) -> str:
        self.launches.append((claim["task_id"], claim["engine_family"], job_id))
        self.jobs[job_id] = {"job_id": job_id, "where": "cloud", "status": "running", "land": True}
        return job_id

    def cloud_job(self, job_ref: str) -> dict[str, Any] | None:
        return self.jobs.get(job_ref)

    def latest_cloud_job(self, task_id: str, attempt: int | None = None) -> dict[str, Any] | None:
        candidates = [job for job in self.jobs.values()
                      if job.get("task_id") == task_id and job.get("cloud_handle")
                      and (job.get("status") == "running"
                           or (job.get("status") == "done" and job.get("task_attempt") == attempt))]
        return candidates[-1] if candidates else None

    def cloud_checkout(self, task_id: str, job: dict[str, Any]) -> Path:
        assert job["pushed_sha"] == self.sha
        return self.checkout

    def cancel(self, job_ref: str) -> bool:
        self.cancelled.append(job_ref)
        return True

    def land(self, job_id: str) -> None:
        self.jobs[job_id].update(status="done", landed_at=1.0, pr_url="https://github.com/org/repo/pull/7",
                                 pushed_sha=self.sha, landed_branch="cloud/abc")

    def retry_cloud_land_on_moved_base(self, job_ref: str) -> dict[str, Any]:
        self.rebase_landings.append(job_ref)
        job = self.jobs[job_ref]
        if job.get("rebase_conflict"):
            job["land_failure"] = "base moved: diff does not apply"
        else:
            self.land(job_ref)
            job.pop("land_failure", None)
        return job


@pytest.fixture
def service(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> ProjectTaskService:
    monkeypatch.delenv("LAZYTOOLS_PROJECTS_STORE_DB", raising=False)
    monkeypatch.delenv("LAZYCEO_CEO_STORE_DB", raising=False)
    # Each replacement Dispatcher represents a newly started process.
    monkeypatch.setattr(Dispatcher, "_owner_is_dead", lambda _self, _owner: True)
    path = str(tmp_path / "projects.sqlite")
    projects = ProjectsTools(store_db=path, allow_write=True)
    projects.projects_create(PROJECT, "Cloud dispatch", "Dispatch a task to a cloud agent")
    return ProjectTaskService(path, lease_seconds=600)


def admit(service: ProjectTaskService, check: str | None) -> None:
    projects = ProjectsTools(store_db=str(service.path), allow_write=True)
    fields: dict[str, Any] = {"checks": [check]} if check else {}
    tasks = [{"text": "Produce A", "task_id": "A", "tier": "basic", "repo": "org/repo",
              "requested_placement": "cloud", "acceptance_criteria": ["A exists"], **fields},
             # A local follow-up; these dispatchers have no local router, so it is never placed.
             {"text": "Produce B", "task_id": "B", "tier": "basic", "dependency_ids": ["A"],
              "acceptance_criteria": ["B exists"]}]
    args = (PROJECT, "Artifacts are visible", "2027-01-01T00:00:00Z", tasks)
    assert projects.projects_review_plan(*args)["ok"]
    assert projects.projects_promote(*args).startswith("promoted")


def board_task(service: ProjectTaskService) -> dict[str, Any]:
    with Store(db=str(service.path)) as store:
        return dict(store.read(_board_key(PROJECT))["tasks"][0])


def check(script: str) -> str:
    return f'"{sys.executable}" {script}'


def dispatcher(service: ProjectTaskService, launcher: FakeCloudLauncher, events: list[str]) -> Dispatcher:
    return Dispatcher(service, PRINCIPAL, launcher, PROJECT, emit=events.append,  # type: ignore[arg-type]
                      cloud_placer=codex_placement)


@pytest.fixture
def landed(tmp_path: Path) -> tuple[Path, str]:
    checkout = tmp_path / "landed"
    return checkout, _repo(checkout)


def launched(service: ProjectTaskService, launcher: FakeCloudLauncher, events: list[str]) -> str:
    dispatcher(service, launcher, events).pass_once()
    assert len(launcher.launches) == 1, events
    task_id, engine, job_id = launcher.launches[0]
    assert (task_id, engine) == (f"{PROJECT}/A", "codex")
    data = board_task(service)
    assert data["placement_evidence"]["cloud"]["evidence"]["environment_id"] == "env-123"
    assert data["dispatches"][-1]["state"] == "submitted" and data["dispatches"][-1]["job_ref"] == job_id
    return job_id


def test_landed_cloud_job_with_green_checks_is_accepted(service: ProjectTaskService, landed: tuple[Path, str]) -> None:
    admit(service, check("ok.py"))
    launcher, events = FakeCloudLauncher(*landed), []  # type: FakeCloudLauncher, list[str]
    job_id = launched(service, launcher, events)
    launcher.land(job_id)
    dispatcher(service, launcher, events).pass_once()
    data = board_task(service)
    assert data["status"] == "done", events
    assert data["dispatches"][-1]["completion"]["result"]["artifact_ref"] == landed[1]
    assert f"done {PROJECT}/A" in events


def test_landed_cloud_job_with_a_red_check_fails(service: ProjectTaskService, landed: tuple[Path, str]) -> None:
    admit(service, check("bad.py"))
    launcher, events = FakeCloudLauncher(*landed), []  # type: FakeCloudLauncher, list[str]
    launcher.land(launched(service, launcher, events))
    dispatcher(service, launcher, events).pass_once()
    data = board_task(service)
    assert data["status"] == "failed"
    assert "check failed" in data["error"] and "assertion failed" in data["error"]


@pytest.mark.parametrize("recorded_attempt", [1, None], ids=["recorded-attempt", "legacy-record"])
def test_retry_submits_a_new_cloud_job_after_a_finished_job_fails_checks(
    service: ProjectTaskService, landed: tuple[Path, str], tmp_path: Path, recorded_attempt: int | None,
) -> None:
    admit(service, check("bad.py"))
    launcher, events = FakeCloudLauncher(*landed), []
    db = tmp_path / "jobs.sqlite"
    launcher.latest_cloud_job = BridgeLauncher(str(db), PRINCIPAL, PROJECT).latest_cloud_job
    task_id = f"{PROJECT}/A"
    first = launched(service, launcher, events)
    launcher.land(first)
    job = {
        **launcher.jobs[first], "engine": "codex", "task_id": task_id,
        "cloud_handle": "first-provider-task", "created_at": time.time(),
    }
    if recorded_attempt is not None:
        job["task_attempt"] = recorded_attempt
    with _store.build_store(db) as store:
        _cloud._write(store, _store.build_job_registry(store), first, job, status="done")
    dispatcher(service, launcher, events).pass_once()
    failed = board_task(service)
    assert failed["status"] == "failed" and "check failed" in failed["error"]

    service.prepare_attempt(PRINCIPAL, task_id, failed["revision"], "Retry failed checks")
    dispatcher(service, launcher, events).pass_once()

    original, attempt = board_task(service)["dispatches"]
    assert original["receipt"]["attempt"] == 1
    assert original["job_ref"] == first
    assert original["state"] == "completed" and original["failure_class"] == "check"
    assert attempt["receipt"]["attempt"] == 2
    assert len(launcher.launches) == 2, events
    assert attempt["state"] == "submitted" and attempt["job_ref"] == launcher.launches[1][2] != first


def test_cloud_job_that_did_not_land_fails(service: ProjectTaskService, landed: tuple[Path, str]) -> None:
    admit(service, check("ok.py"))
    launcher, events = FakeCloudLauncher(*landed), []  # type: FakeCloudLauncher, list[str]
    job_id = launched(service, launcher, events)
    dispatcher(service, launcher, events).pass_once()
    assert board_task(service)["status"] == "claimed"  # still running: nothing to settle
    launcher.jobs[job_id].update(status="done", land_failure="base branch moved")
    dispatcher(service, launcher, events).pass_once()
    data = board_task(service)
    assert data["status"] == "failed"
    assert data["error"] == "cloud job did not land: base branch moved"


def test_moved_base_is_retried_once_and_checked(service: ProjectTaskService, landed: tuple[Path, str]) -> None:
    admit(service, check("ok.py"))
    launcher, events = FakeCloudLauncher(*landed), []  # type: FakeCloudLauncher, list[str]
    job_id = launched(service, launcher, events)
    launcher.jobs[job_id].update(
        status="done",
        land_failure="origin/main has moved from aaa to bbb; refusing to apply onto a branch the agent never saw",
    )

    dispatcher(service, launcher, events).pass_once()

    assert launcher.rebase_landings == [job_id]
    assert board_task(service)["status"] == "done"
    assert f"rebase-landed {PROJECT}/A base moved; diff applied onto the new base" in events


def test_moved_base_conflict_fails_without_repair(service: ProjectTaskService, landed: tuple[Path, str]) -> None:
    admit(service, check("bad.py"))
    launcher, events = FakeCloudLauncher(*landed), []  # type: FakeCloudLauncher, list[str]
    job_id = launched(service, launcher, events)
    launcher.jobs[job_id].update(
        status="done", rebase_conflict=True,
        land_failure="origin/main has moved from aaa to bbb; refusing to apply onto a branch the agent never saw",
    )

    dispatcher(service, launcher, events).pass_once()

    data = board_task(service)
    assert launcher.rebase_landings == [job_id]
    assert data["status"] == "failed"
    assert data["error"] == "cloud job did not land: base moved: diff does not apply"
    assert data["dispatches"][-1]["failure_class"] == "infra"
    assert len(launcher.launches) == 1
    assert f"rebase-land-failed {PROJECT}/A base moved: diff does not apply" in events


@pytest.mark.parametrize("error", [None, "patch does not apply", "push conflict"])
def test_real_moved_base_retry_persists_attempt_and_maps_apply_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, error: str | None,
) -> None:
    db = tmp_path / "jobs.sqlite"
    with _store.build_store(db) as store:
        _cloud._write(store, _store.build_job_registry(store), "job", {
            "engine": "codex", "cloud_handle": "handle", "land_error": "base has moved",
        }, status="done")
    monkeypatch.setattr(_cloud, "provider", lambda _engine: SimpleNamespace())

    def land_diff(store: Any, _registry: Any, job: dict[str, Any], **kwargs: Any) -> dict[str, Any]:
        assert kwargs["rebase_ok"] is True
        if error:
            raise _cloud.CloudError(error)
        _cloud_land._update_meta(store, job["job_id"], {"landed_at": 1.0, "pushed_sha": "new-base-sha"})
        return {"branch": "cloud/result"}

    monkeypatch.setattr(_cloud_land, "_land_diff", land_diff)
    result = BridgeLauncher(str(db), PRINCIPAL, PROJECT).retry_cloud_land_on_moved_base("job")
    with _store.build_store(db) as store:
        persisted = _jobs.find_job(store, _store.build_job_registry(store), "job")
    assert persisted is not None and persisted["dispatcher_rebase_attempted"] is True
    if error is None:
        assert result["landed_at"] == 1.0 and persisted["pushed_sha"] == "new-base-sha"
    else:
        expected = "base moved: diff does not apply" if error == "patch does not apply" else error
        assert result["land_failure"] == expected and persisted["land_error"] == expected


def test_claude_moved_base_does_not_land_or_pass_checks(
    service: ProjectTaskService, landed: tuple[Path, str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    admit(service, check("ok.py"))
    launcher, events = FakeCloudLauncher(*landed), []  # type: FakeCloudLauncher, list[str]
    job_id = launched(service, launcher, events)
    reason = "origin/main has moved from aaa to bbb; refusing to land"
    launcher.jobs[job_id].update(status="done", land_failure=reason)
    db = tmp_path / "jobs.sqlite"
    with _store.build_store(db) as store:
        _cloud._write(store, _store.build_job_registry(store), job_id, {
            "engine": "claude", "cloud_handle": "handle", "land_error": reason,
        }, status="done")
    monkeypatch.setattr(_cloud, "provider", lambda _engine: SimpleNamespace(apply_job=lambda: None))
    launcher.retry_cloud_land_on_moved_base = BridgeLauncher(str(db), PRINCIPAL, PROJECT).retry_cloud_land_on_moved_base

    dispatcher(service, launcher, events).pass_once()

    assert board_task(service)["status"] == "failed"
    assert board_task(service)["error"] == f"cloud job did not land: {reason}"
    assert not any(event.startswith("rebase-landed") for event in events)


def test_failed_cloud_job_fails_with_its_error(service: ProjectTaskService, landed: tuple[Path, str]) -> None:
    admit(service, None)
    launcher, events = FakeCloudLauncher(*landed), []  # type: FakeCloudLauncher, list[str]
    job_id = launched(service, launcher, events)
    launcher.jobs[job_id].update(status="failed", error="cloud task error: tests broke")
    dispatcher(service, launcher, events).pass_once()
    assert board_task(service)["error"] == "cloud job failed: cloud task error: tests broke"


def test_restart_while_a_cloud_job_runs_settles_on_the_next_pass(
    service: ProjectTaskService, landed: tuple[Path, str],
) -> None:
    admit(service, check("ok.py"))
    launcher, events = FakeCloudLauncher(*landed), []  # type: FakeCloudLauncher, list[str]
    job_id = launched(service, launcher, events)
    launcher.land(job_id)
    restarted = dispatcher(service, launcher, events)  # a new process: no in-memory state
    restarted.pass_once()
    assert board_task(service)["status"] == "done"
    assert len(launcher.launches) == 1


def test_retry_adopts_and_collects_a_finished_provider_job(
    service: ProjectTaskService, landed: tuple[Path, str],
) -> None:
    admit(service, None)
    launcher, events = FakeCloudLauncher(*landed), []  # type: FakeCloudLauncher, list[str]
    launcher.jobs["existing"] = {
        "job_id": "existing", "task_id": f"{PROJECT}/A", "where": "cloud",
        "status": "done", "cloud_handle": "provider-task", "land": True, "task_attempt": 1,
        "landed_at": 1.0, "pr_url": "https://github.com/org/repo/pull/7",
        "pushed_sha": landed[1], "landed_branch": "cloud/existing",
    }

    restarted = dispatcher(service, launcher, events)
    restarted.pass_once()
    restarted.pass_once()

    assert launcher.launches == []
    assert board_task(service)["status"] == "done"
    assert f"reconciled {PROJECT}/A adopted existing cloud task" in events


def test_confirmed_interruption_cannot_be_adopted_after_a_poll_error(tmp_path: Path) -> None:
    db = tmp_path / "jobs.sqlite"
    with _store.build_store(db) as store:
        registry = _store.build_job_registry(store)
        _cloud._write(store, registry, "existing", {
            "engine": "codex", "task_id": f"{PROJECT}/A", "cloud_handle": "provider-task",
            "last_poll_error": "HTTP 503 Service Unavailable", "created_at": time.time(),
        }, status="running")
        assert _cloud.mark_interrupted(store, registry, "existing", "cloud stop requested by operator")
        job = _jobs.find_job(store, registry, "existing")
        assert job["status"] == "interrupted"
        assert job["last_poll_error"] == "HTTP 503 Service Unavailable"

    launcher = BridgeLauncher(str(db), PRINCIPAL, PROJECT)
    assert launcher.latest_cloud_job(f"{PROJECT}/A") is None


@pytest.mark.parametrize("status", ["failed", "interrupted"])
def test_resync_of_legacy_poll_failure_excludes_provider_terminal_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, status: str,
) -> None:
    db = tmp_path / "jobs.sqlite"
    with _store.build_store(db) as store:
        _cloud._write(store, _store.build_job_registry(store), "existing", {
            "engine": "codex", "task_id": f"{PROJECT}/A", "cloud_handle": "provider-task",
            "last_poll_error": "HTTP 503 Service Unavailable", "created_at": time.time(),
        }, status="failed")
    monkeypatch.setattr(_cloud.CodexCloud, "status", lambda _self, _handle: _cloud.CloudStatus(status, status, "", ""))

    launcher = BridgeLauncher(str(db), PRINCIPAL, PROJECT)
    existing = launcher.latest_cloud_job(f"{PROJECT}/A")
    job = launcher.job("existing")
    assert job["status"] == status
    assert job["last_poll_error"] is None
    assert existing is None



def test_error_only_legacy_poll_failure_is_resynchronized(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    db = tmp_path / "jobs.sqlite"
    with _store.build_store(db) as store:
        _cloud._write(store, _store.build_job_registry(store), "existing", {
            "engine": "codex", "task_id": f"{PROJECT}/A", "cloud_handle": "provider-task",
            "created_at": time.time(),
        }, status="failed", error="cloud task Error: Error: get_task_details failed: HTTP 429 Too Many Requests")
    monkeypatch.setattr(_cloud.CodexCloud, "status",
                        lambda _self, _handle: _cloud.CloudStatus("running", "running", "", ""))

    job = BridgeLauncher(str(db), PRINCIPAL, PROJECT).latest_cloud_job(f"{PROJECT}/A")
    assert job is not None and job["job_id"] == "existing" and job["status"] == "running"



@pytest.mark.parametrize("status", ["failed", "interrupted"])
def test_resync_checks_older_handles_after_terminal_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, status: str,
) -> None:
    db = tmp_path / "jobs.sqlite"
    now = time.time()
    with _store.build_store(db) as store:
        registry = _store.build_job_registry(store)
        _cloud._write(store, registry, "older", {
            "engine": "codex", "task_id": f"{PROJECT}/A", "cloud_handle": "older-task", "created_at": now - 1,
        }, status="running")
        _cloud._write(store, registry, "newer", {
            "engine": "codex", "task_id": f"{PROJECT}/A", "cloud_handle": "newer-task", "created_at": now,
            "last_poll_error": "HTTP 503 Service Unavailable",
        }, status="failed")
    monkeypatch.setattr(_cloud.CodexCloud, "status",
                        lambda _self, _handle: _cloud.CloudStatus(status, status, "", ""))

    launcher = BridgeLauncher(str(db), PRINCIPAL, PROJECT)
    job = launcher.latest_cloud_job(f"{PROJECT}/A")
    assert launcher.job("newer")["status"] == status
    assert job is not None and job["job_id"] == "older"


@pytest.mark.parametrize("stale", [False, True])
def test_cloud_adoption_expires_from_the_last_successful_poll(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stale: bool,
) -> None:
    db = tmp_path / "jobs.sqlite"
    now = time.time()
    last_success = now - (3 * 86400 if stale else 10)
    clock = last_success
    monkeypatch.setattr(_cloud, "time", SimpleNamespace(time=lambda: clock))

    def status(_provider: Any, _handle: str) -> _cloud.CloudStatus:
        if clock == last_success:
            return _cloud.CloudStatus("running", "running", "", "")
        raise _cloud.CloudError("HTTP 503 Service Unavailable")

    monkeypatch.setattr(_cloud.CodexCloud, "status", status)
    with _store.build_store(db) as store:
        registry = _store.build_job_registry(store)
        _cloud._write(store, registry, "existing", {
            "engine": "codex", "task_id": f"{PROJECT}/A", "task_attempt": 1,
            "cloud_handle": "provider-task", "submitted_at": now - 4 * 86400,
        }, status="running")
        job = _cloud.refresh(store, registry, _jobs.find_job(store, registry, "existing"))
        clock = now
        job = _cloud.refresh(store, registry, job)
        assert job["last_polled_at"] == now and job["last_poll_error"]

    existing = BridgeLauncher(str(db), PRINCIPAL, PROJECT).latest_cloud_job(f"{PROJECT}/A", 2)
    if stale:
        assert existing is None
    else:
        assert existing is not None and existing["job_id"] == "existing"
    assert job["last_successful_poll_at"] == last_success


@pytest.mark.parametrize("poll_fails", [False, True], ids=["provider-running", "provider-unreachable"])
def test_dispatch_refreshes_stale_cloud_job_before_submitting(
    service: ProjectTaskService, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, poll_fails: bool,
) -> None:
    admit(service, None)
    db = tmp_path / "jobs.sqlite"
    now = time.time()
    last_poll = now - 3 * 3600
    monkeypatch.setattr(_cloud, "time", SimpleNamespace(time=lambda: now))
    with _store.build_store(db) as store:
        _cloud._write(store, _store.build_job_registry(store), "existing", {
            "engine": "codex", "task_id": f"{PROJECT}/A", "cloud_handle": "provider-task",
            "submitted_at": last_poll - 60, "last_polled_at": last_poll,
        }, status="running")

    def status(_provider: Any, handle: str) -> _cloud.CloudStatus:
        assert handle == "provider-task"
        if poll_fails:
            raise _cloud.CloudError("HTTP 503 Service Unavailable")
        return _cloud.CloudStatus("running", "running", "", "")

    def submit(_task: dict[str, Any], _claim: dict[str, Any], job_id: str) -> str:
        submissions.append(job_id)
        return job_id

    submissions: list[str] = []
    launcher = BridgeLauncher(str(db), PRINCIPAL, PROJECT)
    monkeypatch.setattr(_cloud.CodexCloud, "status", status)
    monkeypatch.setattr(launcher, "cloud_free", lambda _engine: True)
    monkeypatch.setattr(launcher, "launch_cloud", submit)
    Dispatcher(service, PRINCIPAL, launcher, PROJECT, cloud_placer=codex_placement).pass_once()

    attempt = board_task(service)["dispatches"][-1]
    assert attempt["state"] == "submitted"
    if poll_fails:
        assert attempt["job_ref"] != "existing"
        assert submissions == [attempt["job_ref"]]
    else:
        assert attempt["job_ref"] == "existing"
        assert submissions == []
    job = launcher.job("existing")
    assert job is not None and job["last_polled_at"] == now
    assert job["last_successful_poll_at"] == (last_poll if poll_fails else now)


def test_restart_between_submit_and_its_acknowledgement_adopts_the_job(
    service: ProjectTaskService, landed: tuple[Path, str],
) -> None:
    admit(service, None)
    launcher, events = FakeCloudLauncher(*landed), []  # type: FakeCloudLauncher, list[str]
    first = dispatcher(service, launcher, events)
    first._place(_dispatch._tasks(service, PROJECT)[0], "cloud", {}, {})
    summary = service.next_ready(PRINCIPAL, PROJECT)["tasks"][0]
    claim = service.claim(PRINCIPAL, summary["task_id"], summary["revision"], "dispatch:A:1")["claim"]
    service.begin_submit(PRINCIPAL, summary["task_id"], claim["claim_token"])
    job_id = cloud_job_id(claim["claim_token"])
    launcher.launch_cloud(summary, claim, job_id)  # the dispatcher died before record_submit
    launcher.land(job_id)
    dispatcher(service, launcher, events).pass_once()
    data = board_task(service)
    assert data["status"] == "done", events
    assert data["dispatches"][-1]["job_ref"] == job_id


def test_a_submit_deferred_by_a_busy_store_survives_a_restart(
    service: ProjectTaskService, landed: tuple[Path, str], monkeypatch: pytest.MonkeyPatch,
) -> None:
    admit(service, None)
    launcher, events = FakeCloudLauncher(*landed), []  # type: FakeCloudLauncher, list[str]
    begin_submit = service.begin_submit

    def begin_while_locked(*args: Any, **kwargs: Any) -> None:
        lock = sqlite3.connect(str(service.path))
        try:
            lock.execute("BEGIN IMMEDIATE")
            with monkeypatch.context() as patch:
                patch.setenv("LAZYBRIDGE_STORE_BUSY_TIMEOUT", "0.01")
                begin_submit(*args, **kwargs)
        finally:
            lock.close()

    monkeypatch.setattr(service, "begin_submit", begin_while_locked)
    first = dispatcher(service, launcher, events)
    first.pass_once()
    first.pass_once()  # still busy on the next tick: deferred again, the claim is kept
    assert events.count(f"deferred {PROJECT}/A The projects store is busy") == 2, events
    assert board_task(service)["dispatches"][-1]["state"] == "intent"
    assert not launcher.launches

    monkeypatch.setattr(service, "begin_submit", begin_submit)  # the store is free again
    restarted = dispatcher(service, launcher, events)  # a new process: no in-memory state
    restarted.pass_once()
    restarted.pass_once()
    data = board_task(service)
    assert len(launcher.launches) == 1, events
    assert [row["state"] for row in data["dispatches"]] == ["absent", "submitted"]
    assert data["dispatches"][-1]["state"] == "submitted"
    assert data["dispatches"][-1]["job_ref"] == launcher.launches[0][2]


def test_another_executors_unsubmitted_cloud_claim_is_left_alone(
    service: ProjectTaskService, landed: tuple[Path, str],
) -> None:
    admit(service, None)
    launcher, events = FakeCloudLauncher(*landed), []  # type: FakeCloudLauncher, list[str]
    dispatch = dispatcher(service, launcher, events)
    dispatch._place(_dispatch._tasks(service, PROJECT)[0], "cloud", {}, {})
    summary = service.next_ready(PRINCIPAL, PROJECT)["tasks"][0]
    other = PRINCIPAL.model_copy(update={"actor": "other-worker"})
    service.claim(other, summary["task_id"], summary["revision"], "other:A:1")
    dispatch.pass_once()
    data = board_task(service)
    assert data["status"] == "claimed" and data["owner"] == "other-worker", events
    assert data["dispatches"][-1]["state"] == "intent"
    assert not launcher.launches


def test_intent_with_a_job_reference_is_not_resubmitted(
    service: ProjectTaskService, landed: tuple[Path, str],
) -> None:
    admit(service, None)
    launcher, events = FakeCloudLauncher(*landed), []  # type: FakeCloudLauncher, list[str]
    dispatch = dispatcher(service, launcher, events)
    dispatch._place(_dispatch._tasks(service, PROJECT)[0], "cloud", {}, {})
    summary = service.next_ready(PRINCIPAL, PROJECT)["tasks"][0]
    service.claim(PRINCIPAL, summary["task_id"], summary["revision"], "dispatch:A:1")
    task = _dispatch._tasks(service, PROJECT)[0]
    assert task.dispatch is not None
    task.dispatch["job_ref"] = "known-job"
    dispatch._settle_cloud(task)
    assert not launcher.launches
    assert board_task(service)["dispatches"][-1]["state"] == "intent"
    assert not [line for line in events if line.startswith("failed")]


def test_restart_after_lease_expiry_settles_recorded_accepted_evidence(
    service: ProjectTaskService, landed: tuple[Path, str], monkeypatch: pytest.MonkeyPatch,
) -> None:
    admit(service, check("ok.py"))
    launcher, events = FakeCloudLauncher(*landed), []  # type: FakeCloudLauncher, list[str]
    launcher.land(launched(service, launcher, events))

    def die(*_args: Any, **_kwargs: Any) -> None:
        raise KeyboardInterrupt("dispatcher stopped after recording evidence")

    with monkeypatch.context() as patch:
        patch.setattr(service, "complete", die)
        with pytest.raises(KeyboardInterrupt):
            dispatcher(service, launcher, events).pass_once()
    data = board_task(service)
    assert data["status"] == "claimed"
    assert [record["state"] for record in data["dispatches"][-1]["evidence"].values()] == ["accepted"]

    later = time.time() + 3600  # the dispatcher comes back after the lease has expired
    service.clock = lambda: later
    restarted = Dispatcher(service, PRINCIPAL, launcher, PROJECT, emit=events.append,  # type: ignore[arg-type]
                           cloud_placer=codex_placement, clock=lambda: later)
    restarted.pass_once()
    data = board_task(service)
    assert data["status"] == "done", events
    assert data["dispatches"][-1]["completion"]["result"]["state"] == "accepted"
    assert len(launcher.launches) == 1


def test_cloud_task_is_routed_while_local_slots_are_full(
    service: ProjectTaskService, landed: tuple[Path, str], monkeypatch: pytest.MonkeyPatch,
) -> None:
    def choose(tier: str, *, respect_slots: bool = True, **_kwargs: Any) -> Any:
        # Every engine is at its machine-wide local limit: only a slot-blind pick finds one.
        decision = (RoutingDecision(tier, None, None, None, "wait_for_slot", False)
                    if respect_slots else codex_placement({}, tier)[0])
        return SimpleNamespace(decision=decision)

    monkeypatch.setattr(_dispatch._routing, "choose", choose)
    monkeypatch.setattr(_dispatch._cloud, "load_config", _dispatch._cloud.CloudConfig)
    monkeypatch.setattr(_dispatch._cloud, "repo_root", lambda repo: repo)
    monkeypatch.setattr(_dispatch._cloud, "repo_slug", lambda _root: "org/repo")
    monkeypatch.setattr(_dispatch._cloud, "provider",
                        lambda _engine: SimpleNamespace(env_for=lambda *_args: "env-123"))
    router, cloud_placer = _dispatch._routers(None, {"org/repo": landed[0]})
    assert router("basic", {}, (), "wait").provider is None  # local placement honours the full slots
    admit(service, None)
    launcher, events = FakeCloudLauncher(*landed), []  # type: FakeCloudLauncher, list[str]
    Dispatcher(service, PRINCIPAL, launcher, PROJECT, emit=events.append, router=router,  # type: ignore[arg-type]
               capacity=lambda _engine: 1, cloud_placer=cloud_placer).pass_once()
    assert [(task_id, engine) for task_id, engine, _job in launcher.launches] == [(f"{PROJECT}/A", "codex")], events
    assert board_task(service)["placement_evidence"]["cloud"]["evidence"]["environment_id"] == "env-123"


@pytest.mark.parametrize(("routine", "expected_env"), [(None, "claude.ai-default"), ("work", "routine:work")])
def test_claude_cloud_placement_uses_default_environment_or_configured_routine(
    service: ProjectTaskService, landed: tuple[Path, str], monkeypatch: pytest.MonkeyPatch,
    routine: str | None, expected_env: str,
) -> None:
    calls: list[str | None] = []

    def env_for(_slug: str, _config: _cloud.CloudConfig, selected: str | None = None) -> str:
        calls.append(selected)
        return "claude.ai-default" if selected is None else f"routine:{selected}"

    monkeypatch.setattr(_dispatch._routing, "choose", lambda *_args, **_kwargs: SimpleNamespace(
        decision=RoutingDecision("basic", "claude_code", None, None, "only_eligible_provider", True), readings={}))
    monkeypatch.setattr(_dispatch._cloud, "load_config", lambda: _cloud.CloudConfig(default_routine=routine))
    monkeypatch.setattr(_dispatch._cloud, "repo_root", lambda repo: repo)
    monkeypatch.setattr(_dispatch._cloud, "repo_slug", lambda _root: "org/repo")
    def provider(engine: str) -> SimpleNamespace:
        if engine == "claude":
            return SimpleNamespace(env_for=env_for)
        return SimpleNamespace(env_for=lambda *_args: "codex-env")

    monkeypatch.setattr(_dispatch._cloud, "provider", provider)
    _router, cloud_placer = _dispatch._routers(None, {"org/repo": landed[0]})
    admit(service, None)
    launcher, events = FakeCloudLauncher(*landed), []  # type: FakeCloudLauncher, list[str]
    Dispatcher(service, PRINCIPAL, launcher, PROJECT, emit=events.append,  # type: ignore[arg-type]
               cloud_placer=cloud_placer).pass_once()
    assert calls == [routine]
    assert [(task_id, engine) for task_id, engine, _job in launcher.launches] == [
        (f"{PROJECT}/A", "claude_code")
    ], events
    evidence = board_task(service)["placement_evidence"]["cloud"]["evidence"]
    assert evidence["environment_id"] == expected_env


def test_full_cloud_slots_leave_the_task_unclaimed(service: ProjectTaskService, landed: tuple[Path, str]) -> None:
    admit(service, None)
    launcher, events = FakeCloudLauncher(*landed), []  # type: FakeCloudLauncher, list[str]
    launcher.free = False
    dispatcher(service, launcher, events).pass_once()
    assert not launcher.launches
    assert board_task(service)["status"] == "todo"
    assert f"waiting {PROJECT}/A cloud concurrency limit reached" in events


def test_dispatch_adopts_and_polls_the_job_occupying_the_only_cloud_slot(
    service: ProjectTaskService, landed: tuple[Path, str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from lazytools.code_bridge.cli import build_parser

    admit(service, None)
    repo, sha = landed
    _git(repo, "remote", "add", "origin", "https://github.com/org/repo.git")
    config = tmp_path / "code-bridge.toml"
    config.write_text(
        f'[concurrency]\nslot_dir = "{(tmp_path / "slots").as_posix()}"\n'
        '[cloud]\nconcurrency = 1\n[cloud.codex.envs]\n"org/repo" = "env-123"\n',
        encoding="utf-8",
    )
    monkeypatch.setenv(_concurrency.CONFIG_ENV, str(config))
    monkeypatch.setattr(_dispatch, "_resolve_store_db", lambda _path: service.path)
    db = tmp_path / "jobs.sqlite"
    with _store.build_store(db) as store:
        _cloud._write(store, _store.build_job_registry(store), "existing", {
            "engine": "codex", "task_id": f"{PROJECT}/A", "cloud_handle": "provider-task",
            "repo": "org/repo", "env_id": "env-123", "land": True, "created_at": time.time(),
        }, status="running")

    def choose(tier: str, **kwargs: Any) -> Any:
        busy = kwargs.get("occupied_slots", {})
        if "available_engines" not in kwargs:
            decision = RoutingDecision(tier, None, None, None, "no_eligible_provider", False)
        elif "codex" in busy:
            decision = RoutingDecision(tier, None, None, None, "wait_for_slot", False, busy=busy)
        else:
            decision = codex_placement({}, tier)[0]
        return SimpleNamespace(decision=decision, readings={})

    def unexpected_submit(*_args: Any) -> str:
        pytest.fail("The dispatcher submitted a duplicate cloud job")

    def status(_provider: Any, handle: str) -> _cloud.CloudStatus:
        polls.append(handle)
        return _cloud.CloudStatus("done", "completed", "", "")

    def land_job(store: Any, registry: Any, job: dict[str, Any], **_kwargs: Any) -> dict[str, str]:
        pr_url = "https://github.com/org/repo/pull/7"
        _cloud._write(store, registry, job["job_id"], {
            **job, "landed_at": 1.0, "pr_url": pr_url, "pushed_sha": sha,
        }, status="done")
        return {"pr_url": pr_url}

    polls: list[str] = []
    monkeypatch.setattr(_dispatch._routing, "choose", choose)
    monkeypatch.setattr(BridgeLauncher, "launch_cloud", unexpected_submit)
    monkeypatch.setattr(_cloud.CodexCloud, "status", status)
    monkeypatch.setattr(_dispatch._cloud_land, "land_job", land_job)
    launcher = BridgeLauncher(str(db), PRINCIPAL, PROJECT)

    args = build_parser().parse_args(
        ["dispatch", "--project", PROJECT, "--once", "--db", str(db), "--repo-root", f"org/repo={repo}"],
    )
    assert not launcher.cloud_free("codex")

    def unexpected_capacity_check(_launcher: BridgeLauncher, _engine: str) -> bool:
        pytest.fail("Adopting a reusable cloud job should skip submission capacity checks")

    with monkeypatch.context() as adoption:
        adoption.setattr(BridgeLauncher, "cloud_free", unexpected_capacity_check)
        assert _dispatch._dispatch_main(args) == 0
    assert board_task(service)["status"] == "claimed"
    assert board_task(service)["dispatches"][-1]["job_ref"] == "existing"

    assert _dispatch._dispatch_main(args) == 0
    assert polls == ["provider-task"]
    assert board_task(service)["status"] == "done"
    assert launcher.cloud_free("codex")


@pytest.mark.parametrize(("cloud_limit", "provider_limit", "expected"), [(20, 20, 3), (20, 1, 1), (2, 20, 2)])
def test_dispatch_fills_local_and_cloud_slots(
    service: ProjectTaskService, landed: tuple[Path, str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    cloud_limit: int, provider_limit: int, expected: int,
) -> None:
    from lazytools.code_bridge.cli import build_parser

    repo, sha = landed
    slug = "org/repo"
    _git(repo, "remote", "add", "origin", f"https://github.com/{slug}.git")
    config_path = tmp_path / "code-bridge.toml"
    config_path.write_text(
        f'[concurrency]\ncodex = 2\n[cloud]\nconcurrency = {cloud_limit}\n'
        f'[cloud.codex]\nconcurrency = {provider_limit}\n[cloud.codex.envs]\n"{slug}" = "env-123"\n',
        encoding="utf-8",
    )
    monkeypatch.setenv(_concurrency.CONFIG_ENV, str(config_path))
    monkeypatch.setattr(_dispatch, "_resolve_store_db", lambda _path: service.path)
    monkeypatch.setattr(_concurrency, "live_holders", lambda *_args: [])

    launcher = FakeCloudLauncher(repo, sha)
    local: list[str] = []

    def launch(task: dict[str, Any], claim: dict[str, Any]) -> str:
        local.append(claim["task_id"])
        return f"local-{claim['task_id']}"

    launcher.launch = launch  # type: ignore[method-assign]
    limits = BridgeLauncher(str(tmp_path / "jobs.sqlite"), PRINCIPAL, PROJECT)
    launcher.cloud_free = limits.cloud_free  # type: ignore[method-assign]
    monkeypatch.setattr(_dispatch._dispatch_launch, "BridgeLauncher", lambda *_args, **_kwargs: launcher)
    monkeypatch.setattr(_dispatch._cloud, "active_jobs", lambda _store: [
        {**job, "engine": "codex"} for job in launcher.jobs.values()
    ])

    def choose(tier: str, **kwargs: Any) -> Any:
        busy = kwargs.get("occupied_slots", {})
        pick = codex_placement({}, tier)[0] if "codex" not in busy else RoutingDecision(
            tier, None, None, None, "wait_for_slot", False, busy=busy,
        )
        return SimpleNamespace(decision=pick, readings={})

    monkeypatch.setattr(_dispatch._routing, "choose", choose)
    tasks = [{"text": f"Produce {name}", "task_id": name, "repo": slug, "acceptance_criteria": ["File exists"]}
             for name in "ABCDE"]
    tasks[2]["requested_placement"] = "auto"
    tasks.append({"text": "Use data on this machine", "task_id": "L", "repo": slug,
                  "requested_placement": "local", "acceptance_criteria": ["File exists"]})
    projects = ProjectsTools(store_db=str(service.path), allow_write=True)
    plan = (PROJECT, "Files exist", "2027-01-01T00:00:00Z", tasks)
    assert projects.projects_review_plan(*plan)["ok"]
    assert projects.projects_promote(*plan).startswith("promoted")

    args = build_parser().parse_args(["dispatch", "--project", PROJECT, "--once", "--repo-root", f"{slug}={repo}"])
    assert args.parallel is None
    assert _dispatch.dispatch(args) == 0
    assert local == [f"{PROJECT}/A", f"{PROJECT}/B"]
    assert [task_id for task_id, _, _ in launcher.launches] == [f"{PROJECT}/{name}" for name in "CDE"[:expected]]
    rows = {task.task_id.rsplit("/", 1)[1]: task for task in _dispatch._tasks(service, PROJECT)}
    assert rows["A"].dispatch["receipt"]["requested_placement"] == "auto"
    assert rows["L"].status == "todo" and rows["L"].dispatch is None


def test_auto_waits_for_a_cloud_environment_and_then_runs_locally(
    service: ProjectTaskService, landed: tuple[Path, str],
) -> None:
    projects = ProjectsTools(store_db=str(service.path), allow_write=True)
    plan = (PROJECT, "File exists", "2027-01-01T00:00:00Z",
            [{"text": "Produce A", "task_id": "A", "repo": "org/repo", "acceptance_criteria": ["File exists"]},
             {"text": "Use A", "task_id": "B", "dependency_ids": ["A"], "acceptance_criteria": ["B exists"]}])
    assert projects.projects_review_plan(*plan)["ok"]
    assert projects.projects_promote(*plan).startswith("promoted")
    launcher, events = FakeCloudLauncher(*landed), []
    launcher.launch = lambda _task, _claim: "local-job"  # type: ignore[method-assign]
    busy = True

    def route(tier: str, *_args: Any) -> RoutingDecision:
        if busy:
            return RoutingDecision(tier, None, None, None, "wait_for_slot", False)
        return codex_placement({}, tier)[0]

    def no_environment(_task: dict[str, Any], _tier: str) -> tuple[RoutingDecision, str]:
        raise _dispatch.NoCloudEnvironment("org/repo has no mapping")

    dispatch = Dispatcher(service, PRINCIPAL, launcher, PROJECT, emit=events.append, router=route,
                          cloud_placer=no_environment)
    dispatch.pass_once()
    dispatch.pass_once()
    assert events.count(f"waiting {PROJECT}/A no cloud environment: org/repo has no mapping") == 1
    assert board_task(service)["status"] == "todo"
    busy = False
    dispatch.pass_once()
    assert board_task(service)["dispatches"][-1]["receipt"]["effective_placement"] == "local"
    assert not launcher.launches


def test_slot_taken_between_claim_and_submit_leaves_the_task_runnable(
    service: ProjectTaskService, landed: tuple[Path, str],
) -> None:
    admit(service, None)
    launcher, events = FakeCloudLauncher(*landed), []
    launch = launcher.launch_cloud

    def slot_taken(*_args: Any) -> str:
        raise CloudSlotUnavailable("cloud concurrency limit reached")

    launcher.launch_cloud = slot_taken  # type: ignore[method-assign]
    dispatch = dispatcher(service, launcher, events)
    dispatch.pass_once()
    assert board_task(service)["status"] == "todo"
    assert board_task(service)["dispatches"][-1]["state"] == "absent"
    assert f"waiting {PROJECT}/A cloud concurrency limit reached" in events
    launcher.launch_cloud = launch  # type: ignore[method-assign]
    dispatch.pass_once()
    assert len(launcher.launches) == 1
    assert board_task(service)["dispatches"][-1]["state"] == "submitted"


def test_cloud_launch_failure_without_a_job_fails_the_task(
    service: ProjectTaskService, landed: tuple[Path, str],
) -> None:
    admit(service, None)
    launcher, events = FakeCloudLauncher(*landed), []  # type: FakeCloudLauncher, list[str]

    def refuse(*_args: Any) -> str:
        raise RuntimeError("error: branch 'main' does not exist on the 'origin' remote")

    launcher.launch_cloud = refuse  # type: ignore[method-assign]
    dispatcher(service, launcher, events).pass_once()
    data = board_task(service)
    assert data["status"] == "failed"
    assert "does not exist on the 'origin' remote" in data["error"]


def test_bridge_launcher_reuses_the_cloud_run_path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    source = tmp_path / "source"
    _repo(source)
    launcher = BridgeLauncher("jobs.sqlite", PRINCIPAL, PROJECT, repo_roots={"org/repo": source})
    seen: list[list[str]] = []

    def fake_run(argv: list[str], **kwargs: Any) -> Any:
        if argv[0] == "git":
            answer = {"get-url": "https://github.com/org/repo.git\n", "--show-toplevel": f"{source}\n"}
            return subprocess.CompletedProcess(argv, 0, answer.get(argv[-1], answer.get(argv[-2], "main\n")), "")
        seen.append(argv)
        return subprocess.CompletedProcess(argv, 0, "abc\n", "")

    monkeypatch.setattr(subprocess, "run", fake_run)
    job_id = cloud_job_id("token")
    claim = {"task_id": f"{PROJECT}/A", "engine_family": "claude_code", "claim_token": "token"}
    assert launcher.launch_cloud({"text": "Do A", "repo": "org/repo", "tier": "basic"}, claim, job_id) == job_id
    argv = seen[0]
    assert argv[1:5] == ["-m", "lazytools.code_bridge", "run", "--where"]
    for flag, value in (("--where", "cloud"), ("--engine", "claude"), ("--branch", "main"),
                        ("--task-id", f"{PROJECT}/A"), ("--job-id", job_id), ("--cwd", str(source)),
                        ("--db", "jobs.sqlite")):
        assert argv[argv.index(flag) + 1] == value
    assert {"--allow-cloud", "--open-pr", "--land"} <= set(argv)


def test_cloud_checkout_clones_the_landed_branch_at_the_pushed_commit(tmp_path: Path) -> None:
    origin = tmp_path / "origin"
    _repo(origin)
    source = tmp_path / "source"
    _git(tmp_path, "clone", "-q", str(origin), str(source))
    _git(origin, "checkout", "-qb", "cloud/abc")
    (origin / "work.txt").write_text("cloud work\n")
    _git(origin, "add", "work.txt")
    _git(origin, "commit", "-qm", "Cloud work")
    sha = _git(origin, "rev-parse", "HEAD")
    launcher = BridgeLauncher(None, PRINCIPAL, PROJECT, worktree_root=tmp_path / "trees")
    checkout = launcher.cloud_checkout(f"{PROJECT}/A", {"repo_root": str(source), "landed_branch": "cloud/abc",
                                                        "pushed_sha": sha})
    assert _git(checkout, "rev-parse", "HEAD") == sha
    assert (checkout / "work.txt").read_text() == "cloud work\n"


def _other_repo(path: Path) -> Path:
    _repo(path)
    _git(path, "remote", "add", "origin", "https://github.com/org/other.git")
    return path


@pytest.mark.parametrize("mapped", [True, False])
def test_cloud_placement_refuses_a_repository_other_than_the_tasks(
    service: ProjectTaskService, tmp_path: Path, landed: tuple[Path, str], monkeypatch: pytest.MonkeyPatch,
    mapped: bool,
) -> None:
    monkeypatch.setattr(_dispatch._routing, "choose", lambda *_args, **_kwargs: SimpleNamespace(
        decision=SimpleNamespace(provider="codex"), readings={}))
    monkeypatch.setattr(_dispatch._cloud, "load_config", _dispatch._cloud.CloudConfig)
    monkeypatch.setattr(_dispatch._cloud, "provider",
                        lambda _engine: SimpleNamespace(env_for=lambda *_args: "env-123"))
    # Mapped to a checkout of org/other, or not mapped while the dispatcher runs inside org/other.
    other = _other_repo(tmp_path / "other")
    monkeypatch.chdir(other)
    _router, cloud_placer = _dispatch._routers(None, {"org/repo": other} if mapped else {})
    admit(service, None)
    launcher, events = FakeCloudLauncher(*landed), []  # type: FakeCloudLauncher, list[str]
    first = Dispatcher(service, PRINCIPAL, launcher, PROJECT, emit=events.append,  # type: ignore[arg-type]
                       cloud_placer=cloud_placer)
    first.pass_once()
    first.pass_once()
    assert not launcher.launches
    data = board_task(service)
    assert "cloud" not in data.get("placement_evidence", {})
    refused = [line for line in events if line.startswith(f"failed {PROJECT}/A cloud placement refused")]
    assert len(refused) == 1, events
    assert ("org/other" if mapped else "no --repo-root mapping") in refused[0]
    assert first.run(once=False) == 0  # nothing left to wait for


def test_cloud_launch_with_a_mismatched_repository_fails_and_submits_nothing(
    service: ProjectTaskService, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    other = _other_repo(tmp_path / "other")

    class Launcher(BridgeLauncher):
        def cloud_free(self, engine_family: str) -> bool:
            return True

        def job(self, job_ref: str) -> dict[str, Any] | None:
            return None

    bridge_calls: list[list[str]] = []
    real_run = subprocess.run

    def run(argv: list[str], *args: Any, **kwargs: Any) -> Any:
        if argv[0] != "git":
            bridge_calls.append(argv)
        return real_run(argv, *args, **kwargs)

    monkeypatch.setattr(subprocess, "run", run)
    admit(service, None)
    events: list[str] = []
    # Placement evidence recorded earlier (by a placer without the check); the launch checks again.
    Dispatcher(service, PRINCIPAL, Launcher(None, PRINCIPAL, PROJECT, repo_roots={"org/repo": other}), PROJECT,
               emit=events.append, cloud_placer=codex_placement).pass_once()
    data = board_task(service)
    assert data["status"] == "failed", events
    assert "Cloud repository differs from the task claim" in data["error"] and "org/other" in data["error"]
    assert not data["dispatches"][-1].get("job_ref")
    assert bridge_calls == []


def test_cloud_acceptance_checkout_never_shares_or_deletes_a_local_checkout(tmp_path: Path) -> None:
    origin = tmp_path / "origin"
    _repo(origin)
    source = tmp_path / "source"
    _git(tmp_path, "clone", "-q", str(origin), str(source))
    sha = _git(origin, "rev-parse", "HEAD")
    launcher = BridgeLauncher(None, PRINCIPAL, PROJECT, repo_roots={"org/repo": source},
                              worktree_root=tmp_path / "trees")
    local = launcher._checkout({"task_id": f"{PROJECT}/A-cloud", "repo": "org/repo"})
    (local / "wip.txt").write_text("uncommitted local work\n")
    job = {"repo_root": str(source), "landed_branch": "main", "pushed_sha": sha, "task_attempt": 1}
    first = launcher.cloud_checkout(f"{PROJECT}/A", job)
    second = launcher.cloud_checkout(f"{PROJECT}/A", job)
    assert len({local, first, second}) == 3
    assert first.parent == second.parent == tmp_path / "trees" / PROJECT / ".cloud-accept"
    launcher.remove_cloud_checkout(first)
    launcher.remove_cloud_checkout(second)
    launcher.remove_cloud_checkout(local)  # not a path this launcher allocated: left alone
    assert not first.exists() and not second.exists()
    assert (local / ".git").is_dir() and (local / "wip.txt").read_text() == "uncommitted local work\n"


def test_cloud_run_accepts_a_task_id_label_but_not_a_claim_token(monkeypatch: pytest.MonkeyPatch) -> None:
    from lazytools.code_bridge import cli

    def place(args: Any) -> None:
        args.where = "cloud"

    seen: list[str] = []
    monkeypatch.setattr(cli, "_configure_run_root", lambda _args: None)
    monkeypatch.setattr(cli, "_resolve_placement", place)
    monkeypatch.setattr(cli, "_cmd_run_cloud", lambda args: seen.append(args.task_id) or 0)
    base = ["run", "--where", "cloud", "--allow-cloud", "--engine", "codex", "--cwd", ".", "--task", "x",
            "--task-id", "p/A"]
    assert cli._cmd_run(cli.build_parser().parse_args(base)) == 0
    assert seen == ["p/A"]
    assert cli._cmd_run(cli.build_parser().parse_args([*base, "--claim-token", "t"])) == 2
