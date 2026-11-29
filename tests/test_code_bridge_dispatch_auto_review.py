from __future__ import annotations

from pathlib import Path
from typing import Any

from lazytools.code_bridge import _dispatch_workspace
from lazytools.code_bridge._dispatch import Dispatcher, Task
from lazytools.code_bridge.cli import build_parser
from lazytools.projects.task_service import DispatcherOwner, TaskPrincipal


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

    def _git(self, _cwd: Path, *args: str) -> str:
        return "b" * 40 if args[-1] == "dispatch-base" else "h" * 40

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

    run._land_settled()
    assert len(launcher.calls) == 2
    assert service.finished == 1
    assert any(event.startswith("reviewed p/A verdict=no-blocking") for event in events)


def test_unavailable_reviewer_leaves_pr_for_lead(monkeypatch: Any) -> None:
    monkeypatch.setattr(_dispatch_workspace, "_land", lambda *_args, **_kwargs: ("https://github.com/o/r/pull/7", None))
    service, events = ReviewService(), []
    launcher = ReviewLauncher([{"status": "unavailable", "detail": "claude quota exhausted"}])
    task = landed_task(DispatcherOwner(instance_id="old", host="host", pid=1, started_at=None))
    run = dispatcher(service, launcher, task, events)

    run._land_settled()

    assert service.finished == 1
    assert "review-unavailable p/A claude quota exhausted" in events


def test_auto_review_cli_is_opt_in() -> None:
    parser = build_parser()
    assert parser.parse_args(["dispatch", "--project", "p"]).auto_review is False
    assert parser.parse_args(["dispatch", "--project", "p", "--land", "--auto-review"]).auto_review is True
