from __future__ import annotations

import json
import subprocess
from pathlib import Path
from threading import Event
from typing import Any

from lazytools.code_bridge import (
    _auto_merge,
    _cloud,
    _cloud_land,
    _dispatch_launch,
    _dispatch_workspace,
    _gh,
    _installed,
)
from lazytools.code_bridge._dispatch import Dispatcher, Task
from lazytools.code_bridge._dispatch_launch import BridgeLauncher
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
from lazytools.routing.router import RoutingDecision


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
        self.calls: list[tuple[str, str, str, str]] = []
        self.head = "h" * 40

    def _git(self, _cwd: Path, *args: str) -> str:
        return "b" * 40 if args[-1] == "dispatch-base" else self.head

    def independent_review(
        self, _cwd: Path, _job: str, _author: str, base: str, head: str, pr_url: str
    ) -> dict[str, str]:
        self.calls.append((_author, base, head, pr_url))
        return self.results.pop(0)

    def review_base(self, _cwd: Path, _head: str) -> str:
        return "b" * 40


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
    data["dispatches"] = [dispatch]
    return Task("p/A", "1", "done", data, dispatch)


def dispatcher(service: ReviewService, launcher: ReviewLauncher, task: Task, events: list[str]) -> Dispatcher:
    principal = TaskPrincipal(actor="dispatcher", role="orchestrator", projects=("p",))
    result = Dispatcher(
        service,
        principal,
        launcher,
        "p",
        emit=events.append,
        auto_review=True,
        land=True,
        task_reader=lambda _service, _project: [task],
    )  # type: ignore[arg-type]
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

    assert launcher.calls == [("codex", "b" * 40, "h" * 40, "https://github.com/o/r/pull/7")]
    assert service.finished == 1
    assert any(event.startswith("reviewed p/A verdict=no-blocking") for event in events)


def test_blocking_review_repairs_then_reviews_new_head(monkeypatch: Any) -> None:
    monkeypatch.setattr(_dispatch_workspace, "_land", lambda *_args, **_kwargs: ("https://github.com/o/r/pull/7", None))
    service, events = ReviewService(), []
    launcher = ReviewLauncher(
        [
            {"status": "reviewed", "verdict": "blocking", "body": "src/a.py:4 can crash"},
            {"status": "reviewed", "verdict": "no-blocking", "body": "Fixed."},
        ]
    )
    task = landed_task(DispatcherOwner(instance_id="old", host="host", pid=1, started_at=None))
    run = dispatcher(service, launcher, task, events)

    run._land_settled()
    assert len(service.repairs) == 1
    assert service.repairs[0].check_failures == ("src/a.py:4 can crash",)
    assert service.finished == 0

    launcher.head = "n" * 40
    run._land_settled()
    assert len(launcher.calls) == 2
    assert [call[2] for call in launcher.calls] == ["h" * 40, "n" * 40]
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
        root["dispatches"] = [
            {
                "state": "completed",
                "receipt": {"attempt": 1, "executor": "dispatcher", "dispatcher_owner": owner},
                "pending_landing": {"cwd": "/tmp/work", "branch": "dispatch/A", "checks": []},
            }
        ]
        store.write(_board_key(PROJECT), board)

    service = ProjectTaskService(path)
    principal = TaskPrincipal(actor="dispatcher", role="orchestrator", projects=(PROJECT,))
    service.reopen_after_dispatch_review(
        principal,
        f"{PROJECT}/A",
        1,
        owner,
        AttemptContinuation(cloud_pr_url="https://github.com/o/r/pull/7"),
        "blocking review",
    )
    with transaction(store_path) as store:
        revision = store.read(_board_key(PROJECT))["tasks"][0]["revision"]
    service.record_placement(
        f"{PROJECT}/A",
        revision,
        PlacementEvidence(
            placement="local",
            eligible=True,
            reason="test",
            reference="test-placement",
            expires_at=9999999999,
            engine_family="codex",
        ),
    )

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


def test_first_local_review_head_failure_is_unavailable(monkeypatch: Any) -> None:
    monkeypatch.setattr(
        _dispatch_workspace, "_land", lambda *_args, **_kwargs: ("https://github.com/o/r/pull/7", None)
    )
    service, events = ReviewService(), []
    launcher = ReviewLauncher([])
    launcher._git = lambda *_args: (_ for _ in ()).throw(RuntimeError("head lookup failed"))  # type: ignore[method-assign]
    task = landed_task(DispatcherOwner(instance_id="old", host="host", pid=1, started_at=None))

    dispatcher(service, launcher, task, events)._land_settled()

    assert service.finished == 1
    assert "review-unavailable p/A head lookup failed" in events


def test_later_review_base_failure_discards_pending_future(monkeypatch: Any) -> None:
    monkeypatch.setattr(
        _dispatch_workspace, "_land", lambda *_args, **_kwargs: ("https://github.com/o/r/pull/7", None)
    )
    service, events = ReviewService(), []
    launcher = ReviewLauncher([])
    started, release = Event(), Event()

    def review(*_args: Any) -> dict[str, str]:
        started.set()
        release.wait(2)
        return {"status": "reviewed", "verdict": "no-blocking"}

    launcher.independent_review = review  # type: ignore[method-assign]
    task = landed_task(DispatcherOwner(instance_id="old", host="host", pid=1, started_at=None))
    run = dispatcher(service, launcher, task, events)
    run._in_pass = True

    run._land_settled()
    assert started.wait(1)
    launcher.review_base = lambda *_args: (_ for _ in ()).throw(RuntimeError("fetch failed"))  # type: ignore[method-assign]
    run._land_settled()
    release.set()

    assert not run._review_futures
    assert service.finished == 1
    assert "review-unavailable p/A fetch failed" in events


def test_exhausted_review_repairs_emit_review_blocked(monkeypatch: Any) -> None:
    monkeypatch.setattr(_dispatch_workspace, "_land", lambda *_args, **_kwargs: ("https://github.com/o/r/pull/7", None))
    service, events = ReviewService(), []
    launcher = ReviewLauncher([{"status": "reviewed", "verdict": "blocking", "body": "still broken"}])
    task = landed_task(
        DispatcherOwner(instance_id="old", host="host", pid=1, started_at=None), failures=("first", "second")
    )
    dispatcher(service, launcher, task, events)._land_settled()

    assert not service.repairs
    assert any(event.startswith("review-blocked p/A verdict=blocking") for event in events)


def test_cloud_repair_head_is_reviewed_after_push(tmp_path: Path, monkeypatch: Any) -> None:
    from test_code_bridge_dispatch import FakeLauncher, FakeService, runner

    service, events = FakeService(), []
    service.rows["A"]["max_check_retries"] = 2
    service.rows["A"]["attempt_continuation"] = {
        "cloud_branch": "lazytools/task-A",
        "cloud_pr_url": "https://github.com/o/r/pull/7",
        "preserved_base": "b" * 40,
        "check_failures": ["original blocking review"],
        "engine": "codex",
        "original_author": "codex",
        "fresh": True,
    }
    launcher = FakeLauncher(service)
    run = runner(service, launcher, events)
    run.auto_review = True
    run.pass_once()
    launcher.finish("A")
    launcher.jobs["job-A"]["cwd"] = str(tmp_path)
    launcher._git = lambda *_args: "n" * 40  # type: ignore[attr-defined]
    review_calls: list[tuple[Any, ...]] = []
    launcher.independent_review = lambda *args: (  # type: ignore[attr-defined]
        review_calls.append(args) or {"status": "reviewed", "verdict": "no-blocking", "body": "fixed"}
    )
    monkeypatch.setattr(_dispatch_workspace, "_publish", lambda _cwd: ("published", None))
    monkeypatch.setattr(_cloud_land, "_push", lambda *_args: None)

    run.pass_once()
    future = next(iter(run._review_futures.values()))
    future.result(timeout=2)
    run.pass_once()

    assert any(event.startswith("reviewed p/A verdict=no-blocking") and f"head={'n' * 40}" in event for event in events)
    assert review_calls[0][2] == "codex"


def test_pending_cloud_repair_review_does_not_rerun_checks(tmp_path: Path, monkeypatch: Any) -> None:
    from test_code_bridge_dispatch import FakeLauncher, FakeService, runner

    service = FakeService()
    service.rows["A"].update(
        checks=["pytest"],
        attempt_continuation={
            "cloud_branch": "lazytools/task-A",
            "cloud_pr_url": "https://github.com/o/r/pull/7",
            "check_failures": ["original blocking review"],
            "engine": "codex",
            "original_author": "codex",
            "fresh": True,
        },
    )
    launcher = FakeLauncher(service)
    run = runner(service, launcher, [])
    run.auto_review = True
    run.pass_once()
    launcher.finish("A")
    launcher.jobs["job-A"]["cwd"] = str(tmp_path)
    launcher._git = lambda *_args: "n" * 40  # type: ignore[attr-defined]
    started, release = Event(), Event()

    def review(*_args: Any) -> dict[str, str]:
        started.set()
        release.wait(2)
        return {"status": "reviewed", "verdict": "no-blocking"}

    launcher.independent_review = review  # type: ignore[attr-defined]
    monkeypatch.setattr(_dispatch_workspace, "_publish", lambda _cwd: ("published", None))
    monkeypatch.setattr(_cloud_land, "_push", lambda *_args: None)
    checks: list[str] = []
    monkeypatch.setattr(run, "_run_checks", lambda *_args: (checks.append("run") or (None, None, ())))

    run.pass_once()
    assert started.wait(1)
    run.pass_once()
    release.set()
    next(iter(run._review_futures.values())).result(timeout=2)
    run.pass_once()

    assert checks == ["run"]


def test_later_cloud_repair_review_base_failure_discards_pending_future(
    tmp_path: Path, monkeypatch: Any,
) -> None:
    from test_code_bridge_dispatch import FakeLauncher, FakeService, runner

    service, events = FakeService(), []
    service.rows["A"]["attempt_continuation"] = {
        "cloud_branch": "lazytools/task-A",
        "cloud_pr_url": "https://github.com/o/r/pull/7",
        "check_failures": ["original blocking review"],
        "engine": "codex",
        "original_author": "codex",
        "fresh": True,
    }
    launcher = FakeLauncher(service)
    run = runner(service, launcher, events)
    run.auto_review = True
    run.pass_once()
    launcher.finish("A")
    launcher.jobs["job-A"]["cwd"] = str(tmp_path)
    launcher._git = lambda *_args: "n" * 40  # type: ignore[attr-defined]
    started, release = Event(), Event()

    def review(*_args: Any) -> dict[str, str]:
        started.set()
        release.wait(2)
        return {"status": "reviewed", "verdict": "no-blocking"}

    launcher.independent_review = review  # type: ignore[attr-defined]
    monkeypatch.setattr(_dispatch_workspace, "_publish", lambda _cwd: ("published", None))
    monkeypatch.setattr(_cloud_land, "_push", lambda *_args: None)

    run.pass_once()
    assert started.wait(1)
    launcher.review_base = lambda *_args: (_ for _ in ()).throw(RuntimeError("fetch failed"))
    run.pass_once()
    release.set()

    assert not run._review_futures
    assert "review-unavailable p/A fetch failed" in events


def test_expired_cloud_repair_review_applies_blocking_verdict(tmp_path: Path, monkeypatch: Any) -> None:
    from test_code_bridge_dispatch import FakeLauncher, FakeService, runner

    service, events = FakeService(), []
    service.rows["A"].update(
        max_check_retries=2,
        attempt_continuation={
            "cloud_branch": "lazytools/task-A",
            "cloud_pr_url": "https://github.com/o/r/pull/7",
            "check_failures": ["original blocking review"],
            "engine": "codex",
            "original_author": "codex",
            "fresh": True,
        },
    )
    launcher = FakeLauncher(service)
    run = runner(service, launcher, events)
    run.auto_review = True
    run.pass_once()
    launcher.finish("A")
    launcher.jobs["job-A"]["cwd"] = str(tmp_path)
    launcher._git = lambda *_args: "n" * 40  # type: ignore[attr-defined]

    def review(*_args: Any) -> dict[str, str]:
        service.claims["A"]["receipt"]["lease_expires_at"] = 0
        return {"status": "reviewed", "verdict": "blocking", "body": "still unsafe"}

    launcher.independent_review = review  # type: ignore[attr-defined]
    monkeypatch.setattr(_dispatch_workspace, "_publish", lambda _cwd: ("published", None))
    monkeypatch.setattr(_cloud_land, "_push", lambda *_args: None)

    run.pass_once()
    next(iter(run._review_futures.values())).result(timeout=2)
    run.pass_once()

    assert any(event.startswith("review-blocked p/A verdict=blocking lease-expired") for event in events)
    assert not any(event.startswith("review-repair p/A") for event in events)
    assert service.rows["A"]["status"] == "failed"
    assert service.evidence[-1].failure_reason.startswith("still unsafe")


def test_review_repair_is_pinned_to_sole_author() -> None:
    task = landed_task(DispatcherOwner(instance_id="old", host="host", pid=1, started_at=None))
    task.data["attempt_continuation"] = {
        "engine": "codex",
        "cloud_pr_url": "https://github.com/o/r/pull/7",
        "fresh": True,
        "repair_checkout": "/tmp/work",
    }
    run = dispatcher(ReviewService(), ReviewLauncher([]), task, [])

    assert run._required_engine(task) == "codex"


def test_review_repair_pin_waits_instead_of_rerouting() -> None:
    task = landed_task(DispatcherOwner(instance_id="old", host="host", pid=1, started_at=None))
    task.data["attempt_continuation"] = {
        "engine": "codex", "cloud_pr_url": "https://github.com/o/r/pull/7",
        "repair_checkout": "/tmp/work", "fresh": True,
    }
    events: list[str] = []
    run = dispatcher(ReviewService(), ReviewLauncher([]), task, events)
    run.router = lambda tier, *_args: RoutingDecision(
        tier, "claude_code", None, None, "only_eligible_provider", False,
    )

    assert run._place(task, run._requested(task), {}, {}) is None
    assert any(event.startswith("waiting p/A ") for event in events)


def test_mixed_authorship_does_not_post_independent_review(monkeypatch: Any) -> None:
    monkeypatch.setattr(_dispatch_workspace, "_land", lambda *_args, **_kwargs: ("https://github.com/o/r/pull/7", None))
    service, events = ReviewService(), []
    launcher = ReviewLauncher([])
    task = landed_task(DispatcherOwner(instance_id="old", host="host", pid=1, started_at=None))
    task.data["dispatches"].insert(0, {"receipt": {"engine_family": "claude_code"}})
    task.data["attempt_continuation"] = {"check_failures": ["blocking"]}

    dispatcher(service, launcher, task, events)._land_settled()

    assert launcher.calls == []
    assert "review-unavailable p/A mixed authorship" in events
    assert service.finished == 1


def test_mcp_dispatch_start_forwards_auto_review(tmp_path: Path, monkeypatch: Any) -> None:
    captured: list[str] = []
    owners = iter([None, {"instance_id": "new", "pid": 12}])
    monkeypatch.setattr("lazytools.code_bridge._mcp_dispatch._dispatch.live_owner", lambda _lock: next(owners))
    monkeypatch.setattr(
        "lazytools.code_bridge._mcp_dispatch.cli._spawn_detached",
        lambda argv, *_args, **_kwargs: captured.extend(argv) or 12,
    )
    tools = DispatchTools(allow_write=True, projects_db=str(tmp_path / "projects.sqlite"))

    assert tools.dispatch_start("p", land=True, auto_review=True)["ok"] is True
    assert "--land" in captured and "--auto-review" in captured


def test_auto_review_cli_is_opt_in() -> None:
    parser = build_parser()
    assert parser.parse_args(["dispatch", "--project", "p"]).auto_review is False
    assert parser.parse_args(["dispatch", "--project", "p", "--land", "--auto-review"]).auto_review is True


def test_independent_review_runs_opposite_engine_and_posts_result_file(
    tmp_path: Path,
    monkeypatch: Any,
) -> None:
    result_path = tmp_path / "review.md"
    result_path.write_text("A blocking problem.\n\nverdict: blocking\n", encoding="utf-8")
    commands: list[list[str]] = []
    comments: list[tuple[str, int, str]] = []

    def run(command: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        commands.append(command)
        stdout = (
            json.dumps({"event": "progress"})
            + "\n"
            + json.dumps(
                {
                    "event": "result",
                    "status": "done",
                    "result_path": str(result_path),
                }
            )
            + "\n"
        )
        return subprocess.CompletedProcess(command, 0, stdout, "")

    monkeypatch.setattr(_installed, "installed_engines", lambda: {"codex", "claude"})
    monkeypatch.setattr(_dispatch_launch.subprocess, "run", run)
    monkeypatch.setattr(_cloud, "repo_slug", lambda _cwd: "o/r")
    monkeypatch.setattr(_gh, "pr_comment", lambda repo, number, body: comments.append((repo, number, body)))
    launcher = BridgeLauncher(None, TaskPrincipal(actor="dispatcher", role="orchestrator", projects=("p",)), "p")
    git_calls: list[tuple[Any, ...]] = []

    def git(*args: str) -> str:
        git_calls.append(args)
        return "abc Fix bug"

    monkeypatch.setattr(launcher, "_git", git)

    review = launcher.independent_review(
        tmp_path,
        "writer-job",
        "codex",
        "base",
        "head",
        "https://github.com/o/r/pull/42",
    )

    command = commands[0]
    assert command[command.index("--engine") + 1] == "claude"
    assert command[command.index("--review-of") + 1] == "writer-job"
    assert command[command.index("--profile") + 1] == "review"
    assert "git diff base...head" in command[command.index("--task") + 1]
    assert git_calls == [(tmp_path, "log", "--format=%H %s", "base...head", "--right-only")]
    assert review == {"status": "reviewed", "reviewer": "claude", "verdict": "blocking", "body": "A blocking problem."}
    assert comments[0][:2] == ("o/r", 42)
    assert "author: codex" in comments[0][2]
    assert "reviewer: claude" in comments[0][2]


def test_independent_review_reports_unavailable_reviewer(monkeypatch: Any, tmp_path: Path) -> None:
    monkeypatch.setattr(_installed, "installed_engines", lambda: {"codex"})
    launcher = BridgeLauncher(None, TaskPrincipal(actor="dispatcher", role="orchestrator", projects=("p",)), "p")

    assert launcher.independent_review(
        tmp_path,
        "writer-job",
        "codex",
        "base",
        "head",
        "https://github.com/o/r/pull/42",
    ) == {"status": "unavailable", "reviewer": "claude", "detail": "opposite engine unavailable: claude"}


def test_independent_review_timeout_is_unavailable(monkeypatch: Any, tmp_path: Path) -> None:
    monkeypatch.setattr(_installed, "installed_engines", lambda: {"codex", "claude"})
    monkeypatch.setattr(
        _dispatch_launch.subprocess,
        "run",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(subprocess.TimeoutExpired("review", 2700)),
    )
    launcher = BridgeLauncher(None, TaskPrincipal(actor="dispatcher", role="orchestrator", projects=("p",)), "p")
    monkeypatch.setattr(launcher, "_git", lambda *_args: "")

    assert launcher.independent_review(
        tmp_path, "writer-job", "codex", "base", "head", "https://github.com/o/r/pull/42"
    )["detail"] == "review timed out"


def cloud_review_dispatch(
    tmp_path: Path,
    review: dict[str, str],
    *,
    failures: tuple[str, ...] = (),
) -> tuple[Any, Any, Task, list[str], list[Path], list[Path]]:
    from test_code_bridge_dispatch import FakeLauncher, FakeService, runner

    service, events = FakeService(), []
    service.rows["A"]["max_check_retries"] = 2
    if failures:
        service.rows["A"]["attempt_continuation"] = {
            "check_failures": list(failures),
            "escalation_tier": "advanced",
        }
    service.rows["A"]["status"] = "claimed"
    receipt = {
        "task_id": "p/A",
        "claim_token": "token-A",
        "attempt": 1,
        "executor": "dispatcher",
        "engine_family": "codex",
        "effective_placement": "cloud",
        "lease_expires_at": 9999999999,
    }
    dispatch = {"state": "submitted", "job_ref": "job-A", "receipt": receipt}
    service.claims["A"] = dispatch
    launcher = FakeLauncher(service)
    launcher.jobs["job-A"] = {
        "job_id": "job-A",
        "status": "done",
        "landed_at": 1,
        "pr_url": "https://github.com/o/r/pull/7",
        "pushed_sha": "h" * 40,
        "base_commit": "b" * 40,
        "landed_branch": "lazytools/task-A",
    }
    prepared: list[Path] = []
    removed: list[Path] = []
    launcher.cloud_job = lambda _job: launcher.jobs["job-A"]  # type: ignore[attr-defined]
    launcher.cloud_checkout = lambda *_args: tmp_path  # type: ignore[attr-defined]
    launcher.independent_review = lambda *_args: review  # type: ignore[attr-defined]
    launcher.prepare_cloud_repair = lambda cwd, *_args: prepared.append(cwd)  # type: ignore[attr-defined]
    launcher.remove_cloud_checkout = lambda cwd: removed.append(cwd)  # type: ignore[attr-defined]
    run = runner(service, launcher, events)
    run.auto_review = True
    task = Task("p/A", "rev", "claimed", service.rows["A"], dispatch)
    return run, service, task, events, prepared, removed


def test_first_cloud_review_passes_and_removes_checkout(tmp_path: Path) -> None:
    run, service, task, events, prepared, removed = cloud_review_dispatch(
        tmp_path,
        {"status": "reviewed", "verdict": "no-blocking", "body": "good"},
    )

    assert run._settle_cloud(task) is True
    assert service.rows["A"]["status"] == "done"
    assert any(event.startswith("reviewed p/A verdict=no-blocking") for event in events)
    assert prepared == []
    assert removed == [tmp_path]


def test_later_cloud_review_base_failure_discards_pending_future(tmp_path: Path) -> None:
    run, service, task, events, _prepared, _removed = cloud_review_dispatch(
        tmp_path,
        {"status": "reviewed", "verdict": "no-blocking"},
    )
    started, release = Event(), Event()

    def review(*_args: Any) -> dict[str, str]:
        started.set()
        release.wait(2)
        return {"status": "reviewed", "verdict": "no-blocking"}

    run.launcher.independent_review = review
    run._in_pass = True

    assert run._settle_cloud(task) is False
    assert started.wait(1)
    run.launcher.review_base = lambda *_args: (_ for _ in ()).throw(RuntimeError("fetch failed"))
    assert run._settle_cloud(task) is True
    release.set()

    assert not run._review_futures
    assert service.rows["A"]["status"] == "done"
    assert "review-unavailable p/A fetch failed" in events


def test_recorded_cloud_checks_preserve_flaky_checks(tmp_path: Path, monkeypatch: Any) -> None:
    run, _service, task, _events, _prepared, _removed = cloud_review_dispatch(
        tmp_path,
        {"status": "reviewed", "verdict": "no-blocking", "body": "good"},
    )
    task.data["checks"] = ["pytest"]
    reference = "cloud-job:job-A:done:checks"
    task.dispatch["evidence"] = {  # type: ignore[index]
        reference: {
            "reference": reference,
            "job_ref": "job-A",
            "executor": "dispatcher",
            "engine_family": "codex",
            "state": "accepted",
            "outcome": "success",
            "flaky_checks": ["tests/test_api.py::test_retry"],
        }
    }
    monkeypatch.setattr(
        run, "_run_checks", lambda *_args: (_ for _ in ()).throw(AssertionError("checks reran"))
    )
    original = run._conclude
    observed: list[tuple[str, ...]] = []

    def conclude(*args: Any, **kwargs: Any) -> Any:
        observed.append(kwargs["flaky_checks"])
        return original(*args, **kwargs)

    monkeypatch.setattr(run, "_conclude", conclude)

    assert run._settle_cloud(task) is True
    assert observed == [("tests/test_api.py::test_retry",)]


def test_expired_cloud_review_does_not_auto_merge(tmp_path: Path, monkeypatch: Any) -> None:
    run, service, task, _events, _prepared, _removed = cloud_review_dispatch(
        tmp_path,
        {"status": "reviewed", "verdict": "no-blocking", "body": "good"},
    )
    run.auto_merge = True
    calls: list[object] = []
    monkeypatch.setattr(_auto_merge, "attempt", lambda *_args, **_kwargs: calls.append(object()))

    original = run.launcher.independent_review

    def expire_then_review(*args: Any) -> dict[str, str]:
        task.dispatch["receipt"]["lease_expires_at"] = 0  # type: ignore[index]
        return original(*args)

    run.launcher.independent_review = expire_then_review

    assert run._settle_cloud(task) is True
    assert service.rows["A"]["status"] == "failed"
    assert calls == []


def test_first_cloud_review_block_queues_repair_and_keeps_checkout(tmp_path: Path) -> None:
    run, service, task, _events, prepared, removed = cloud_review_dispatch(
        tmp_path,
        {"status": "reviewed", "verdict": "blocking", "body": "fix this"},
    )

    assert run._settle_cloud(task) is True
    assert service.rows["A"]["status"] == "todo"
    continuation = service.rows["A"]["attempt_continuation"]
    assert continuation["repair_checkout"] == str(tmp_path)
    assert continuation["preserved_base"] is None
    assert continuation["original_author"] is None
    assert continuation["engine"] == "codex"
    assert prepared == [tmp_path]
    assert removed == []


def test_relanded_cloud_job_reviews_only_change_from_moved_base(tmp_path: Path) -> None:
    run, service, task, _events, _prepared, _removed = cloud_review_dispatch(
        tmp_path,
        {"status": "reviewed", "verdict": "blocking", "body": "fix this"},
    )
    moved_base = "n" * 40
    run.launcher.review_base = lambda *_args: moved_base
    review_ranges: list[tuple[str, str]] = []

    def review(_cwd: Path, _job: str, _author: str, base: str, head: str, _url: str) -> dict[str, str]:
        review_ranges.append((base, head))
        return {"status": "reviewed", "verdict": "blocking", "body": "fix this"}

    run.launcher.independent_review = review

    assert run._settle_cloud(task) is True
    assert review_ranges == [(moved_base, "h" * 40)]
    assert service.rows["A"]["attempt_continuation"]["preserved_base"] is None


def test_first_cloud_review_exhausted_blocks_and_removes_checkout(tmp_path: Path) -> None:
    run, service, task, events, prepared, removed = cloud_review_dispatch(
        tmp_path,
        {"status": "reviewed", "verdict": "blocking", "body": "still broken"},
        failures=("one", "two"),
    )

    assert run._settle_cloud(task) is True
    assert service.rows["A"]["status"] == "done"
    assert any(event.startswith("review-blocked p/A verdict=blocking") for event in events)
    assert prepared == []
    assert removed == [tmp_path]
