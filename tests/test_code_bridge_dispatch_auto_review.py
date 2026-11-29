from __future__ import annotations

from pathlib import Path
from typing import Any

from lazytools.code_bridge import _cloud_land, _dispatch_workspace
from lazytools.code_bridge._dispatch import Dispatcher, Task
from lazytools.code_bridge._mcp_dispatch import DispatchTools
from lazytools.code_bridge.cli import build_parser
from lazytools.connectors.projects import ProjectsTools
from lazytools.projects.plan_edit import _board_key
from lazytools.projects.task_service import (
    AttemptContinuation,
    DispatcherOwner,
    PlacementEvidence,
    ProjectTaskService,
    TaskPrincipal,
)
from lazytools.projects.task_store import transaction


class ReviewService:
    def __init__(self) -> None:
        self.finished = 0
        self.repairs: list[Any] = []

    def finish_dispatch_landing(self, *_args: Any, **_kwargs: Any) -> None:
        self.finished += 1

    def reopen_after_dispatch_review(self, *args: Any) -> None:
        self.repairs.append(args[-2])


class ReviewLauncher:
    def __init__(self, results: list[dict[str, str]]) -> None:
        self.results = results
        self.calls: list[tuple[str, str, str]] = []
        self.head = "h" * 40

    def _git(self, _cwd: Path, *args: str) -> str:
        return "b" * 40 if args[-1] == "dispatch-base" else self.head

    def independent_review(self, _cwd: Path, _job: str, _author: str, base: str, head: str,
                           pr_url: str) -> dict[str, str]:
        self.calls.append((base, head, pr_url))
        return self.results.pop(0)


def landed_task(owner: DispatcherOwner, *, failures: tuple[str, ...] = ()) -> Task:
    continuation = {"check_failures": failures} if failures else None
    data: dict[str, Any] = {"repo": "o/r", "max_check_retries": 2}
    if continuation:
        data["attempt_continuation"] = continuation
    dispatch = {
        "job_ref": "writer-job",
        "receipt": {"attempt": 1, "engine_family": "codex", "dispatcher_owner": owner},
        "pending_landing": {"cwd": "/tmp/work", "branch": "dispatch/task", "checks": []},
    }
    return Task("p/A", "1", "done", data, dispatch)


def dispatcher(service: ReviewService, launcher: ReviewLauncher, task: Task,
               events: list[str]) -> Dispatcher:
    principal = TaskPrincipal(actor="dispatcher", role="orchestrator", projects=("p",))
    result = Dispatcher(service, principal, launcher, "p", emit=events.append, auto_review=True, land=True,
                        task_reader=lambda _service, _project: [task])  # type: ignore[arg-type]
    # The durable task receipt is owned by the real dispatcher identity.
    task.dispatch["receipt"]["dispatcher_owner"] = result.owner  # type: ignore[index]
    return result


def test_pass_comments_and_emits_reviewed(monkeypatch: Any) -> None:
    monkeypatch.setattr(_dispatch_workspace, "_land", lambda *_args, **_kwargs: ("https://github.com/o/r/pull/7", None))
    service, events = ReviewService(), []
    launcher = ReviewLauncher([{"status": "reviewed", "verdict": "no-blocking", "body": "Looks good."}])
    task = landed_task(DispatcherOwner(instance_id="old", host="host", pid=1, started_at=None))
    run = dispatcher(service, launcher, task, events)

    run._land_settled()

    assert launcher.calls == [("b" * 40, "h" * 40, "https://github.com/o/r/pull/7")]
    assert service.finished == 1
    assert any(event.startswith("reviewed p/A verdict=no-blocking") for event in events)


def test_blocking_review_repairs_then_reviews_new_head(monkeypatch: Any) -> None:
    monkeypatch.setattr(_dispatch_workspace, "_land", lambda *_args, **_kwargs: ("https://github.com/o/r/pull/7", None))
    service, events = ReviewService(), []
    launcher = ReviewLauncher([
        {"status": "reviewed", "verdict": "blocking", "body": "src/a.py:4 can crash"},
        {"status": "reviewed", "verdict": "no-blocking", "body": "Fixed."},
    ])
    task = landed_task(DispatcherOwner(instance_id="old", host="host", pid=1, started_at=None))
    run = dispatcher(service, launcher, task, events)

    run._land_settled()
    assert len(service.repairs) == 1
    assert service.repairs[0].check_failures == ("src/a.py:4 can crash",)
    assert service.finished == 0

    launcher.head = "n" * 40
    run._land_settled()
    assert len(launcher.calls) == 2
    assert [call[1] for call in launcher.calls] == ["h" * 40, "n" * 40]
    assert service.finished == 1
    assert any(event.startswith("reviewed p/A verdict=no-blocking") for event in events)


def test_real_service_reopens_review_repair_and_blocks_dependants(tmp_path: Path) -> None:
    from test_projects_task_service import PROJECT, admit, task

    store_path = tmp_path / "projects.sqlite"
    path = str(store_path)
    projects = ProjectsTools(store_db=path, allow_write=True)
    projects.projects_create(PROJECT, "Review repair", "Repair before dependants run")
    admit(projects, [task("A"), task("B", dependency_ids=["A"])])
    owner = DispatcherOwner(instance_id="dispatcher", host="host", pid=1, started_at=None)
    with transaction(store_path, write=True) as store:
        board = store.read(_board_key(PROJECT))
        root = board["tasks"][0]
        root.update(status="done", completed_at=1.0, result="accepted")
        root["dispatches"] = [{
            "state": "completed",
            "receipt": {"attempt": 1, "executor": "dispatcher", "dispatcher_owner": owner},
            "pending_landing": {"cwd": "/tmp/work", "branch": "dispatch/A", "checks": []},
        }]
        store.write(_board_key(PROJECT), board)

    service = ProjectTaskService(path)
    principal = TaskPrincipal(actor="dispatcher", role="orchestrator", projects=(PROJECT,))
    service.reopen_after_dispatch_review(
        principal, f"{PROJECT}/A", 1, owner,
        AttemptContinuation(cloud_pr_url="https://github.com/o/r/pull/7"), "blocking review",
    )
    with transaction(store_path) as store:
        revision = store.read(_board_key(PROJECT))["tasks"][0]["revision"]
    service.record_placement(f"{PROJECT}/A", revision, PlacementEvidence(
        placement="local", eligible=True, reason="test", reference="test-placement",
        expires_at=9999999999, engine_family="codex",
    ))

    ready = service.next_ready(principal, PROJECT)["tasks"]
    assert [row["task_id"] for row in ready] == [f"{PROJECT}/A"]
    with transaction(store_path) as store:
        board = store.read(_board_key(PROJECT))
        assert [row["status"] for row in board["tasks"]] == ["todo", "todo"]


def test_unavailable_reviewer_leaves_pr_for_lead(monkeypatch: Any) -> None:
    monkeypatch.setattr(_dispatch_workspace, "_land", lambda *_args, **_kwargs: ("https://github.com/o/r/pull/7", None))
    service, events = ReviewService(), []
    launcher = ReviewLauncher([{"status": "unavailable", "detail": "claude quota exhausted"}])
    task = landed_task(DispatcherOwner(instance_id="old", host="host", pid=1, started_at=None))
    run = dispatcher(service, launcher, task, events)

    run._land_settled()

    assert service.finished == 1
    assert "review-unavailable p/A claude quota exhausted" in events


def test_exhausted_review_repairs_emit_review_blocked(monkeypatch: Any) -> None:
    monkeypatch.setattr(_dispatch_workspace, "_land", lambda *_args, **_kwargs: ("https://github.com/o/r/pull/7", None))
    service, events = ReviewService(), []
    launcher = ReviewLauncher([{"status": "reviewed", "verdict": "blocking", "body": "still broken"}])
    task = landed_task(DispatcherOwner(instance_id="old", host="host", pid=1, started_at=None),
                       failures=("first", "second"))
    dispatcher(service, launcher, task, events)._land_settled()

    assert not service.repairs
    assert any(event.startswith("review-blocked p/A verdict=blocking") for event in events)


def test_cloud_repair_head_is_reviewed_after_push(tmp_path: Path, monkeypatch: Any) -> None:
    from test_code_bridge_dispatch import FakeLauncher, FakeService, runner

    service, events = FakeService(), []
    service.rows["A"]["attempt_continuation"] = {
        "cloud_branch": "lazytools/task-A", "cloud_pr_url": "https://github.com/o/r/pull/7",
        "preserved_base": "b" * 40, "check_failures": ["original blocking review"],
    }
    launcher = FakeLauncher(service)
    run = runner(service, launcher, events)
    run.auto_review = True
    run.pass_once()
    launcher.finish("A")
    launcher.jobs["job-A"]["cwd"] = str(tmp_path)
    launcher._git = lambda *_args: "n" * 40  # type: ignore[attr-defined]
    launcher.independent_review = lambda *_args: {  # type: ignore[attr-defined]
        "status": "reviewed", "verdict": "no-blocking", "body": "fixed",
    }
    monkeypatch.setattr(_dispatch_workspace, "_publish", lambda _cwd: ("published", None))
    monkeypatch.setattr(_cloud_land, "_push", lambda *_args: None)

    run.pass_once()

    assert any(event.startswith("reviewed p/A verdict=no-blocking") and f"head={'n' * 40}" in event
               for event in events)


def test_mcp_dispatch_start_forwards_auto_review(tmp_path: Path, monkeypatch: Any) -> None:
    captured: list[str] = []
    owners = iter([None, {"instance_id": "new", "pid": 12}])
    monkeypatch.setattr("lazytools.code_bridge._mcp_dispatch._dispatch.live_owner", lambda _lock: next(owners))
    monkeypatch.setattr("lazytools.code_bridge._mcp_dispatch.cli._spawn_detached",
                        lambda argv, *_args, **_kwargs: captured.extend(argv) or 12)
    tools = DispatchTools(allow_write=True, projects_db=str(tmp_path / "projects.sqlite"))

    assert tools.dispatch_start("p", land=True, auto_review=True)["ok"] is True
    assert "--land" in captured and "--auto-review" in captured


def test_auto_review_cli_is_opt_in() -> None:
    parser = build_parser()
    assert parser.parse_args(["dispatch", "--project", "p"]).auto_review is False
    assert parser.parse_args(["dispatch", "--project", "p", "--land", "--auto-review"]).auto_review is True
