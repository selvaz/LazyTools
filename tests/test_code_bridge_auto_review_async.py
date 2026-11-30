from __future__ import annotations

from pathlib import Path
from threading import Event, Thread
from typing import Any

from lazytools.code_bridge import _dispatch_launch, _dispatch_workspace, _installed
from lazytools.code_bridge._dispatch_launch import BridgeLauncher
from lazytools.projects.task_service import DispatcherOwner, TaskPrincipal
from test_code_bridge_dispatch_auto_review import ReviewLauncher, ReviewService, dispatcher, landed_task


def test_review_worker_is_collected_on_a_later_pass() -> None:
    task = landed_task(DispatcherOwner(instance_id="old", host="host", pid=1, started_at=None))
    run = dispatcher(ReviewService(), ReviewLauncher([]), task, [])
    started, release = Event(), Event()

    def review() -> dict[str, str]:
        started.set()
        release.wait(2)
        return {"status": "reviewed", "verdict": "no-blocking"}

    run._in_pass = True
    assert run._review_result("task:head", review) is None
    assert started.wait(1)
    # A running review does not hold the scheduling thread.
    assert run._review_result("task:head", review) is None
    release.set()
    future = run._review_futures["task:head"]
    assert future.result(timeout=2)["verdict"] == "no-blocking"
    assert run._review_result("task:head", review) == {
        "status": "reviewed",
        "verdict": "no-blocking",
    }


def test_blocking_repair_has_dedicated_event(monkeypatch: Any) -> None:
    monkeypatch.setattr(_dispatch_workspace, "_land", lambda *_args, **_kwargs: ("https://x/o/r/pull/1", None))
    events: list[str] = []
    task = landed_task(DispatcherOwner(instance_id="old", host="host", pid=1, started_at=None))
    run = dispatcher(
        ReviewService(),
        ReviewLauncher([{"status": "reviewed", "verdict": "blocking", "body": "must fix"}]),
        task,
        events,
    )

    run._land_settled()

    assert any(event.startswith("review-repair p/A verdict=blocking") for event in events)


def test_pending_local_review_does_not_land_twice(monkeypatch: Any) -> None:
    calls: list[str] = []

    def land(*_args: Any, **_kwargs: Any) -> tuple[str, None]:
        calls.append("land")
        if len(calls) > 1:
            raise RuntimeError("transient GitHub failure")
        return "https://x/o/r/pull/1", None

    monkeypatch.setattr(_dispatch_workspace, "_land", land)
    started, release = Event(), Event()

    def review(*_args: Any) -> dict[str, str]:
        started.set()
        release.wait(2)
        return {"status": "reviewed", "verdict": "no-blocking"}

    service = ReviewService()
    launcher = ReviewLauncher([])
    launcher.independent_review = review  # type: ignore[method-assign]
    task = landed_task(DispatcherOwner(instance_id="old", host="host", pid=1, started_at=None))
    run = dispatcher(service, launcher, task, [])
    run._in_pass = True

    run._land_settled()
    assert started.wait(1)
    run._land_settled()
    release.set()
    next(iter(run._review_futures.values())).result(timeout=2)
    run._land_settled()

    assert calls == ["land"]
    assert service.finished == 1


def test_review_cancelled_while_copying_never_starts_process(tmp_path: Path, monkeypatch: Any) -> None:
    source = tmp_path / "source"
    source.mkdir()
    started, release = Event(), Event()
    monkeypatch.setattr(_installed, "installed_engines", lambda: {"codex", "claude"})
    monkeypatch.setattr(_dispatch_launch.shutil, "copytree", lambda *_args, **_kwargs: started.set() or release.wait(2))
    launcher = BridgeLauncher(None, TaskPrincipal(actor="dispatcher", role="orchestrator", projects=("p",)), "p")
    monkeypatch.setattr(launcher, "_git", lambda *_args: "commit")
    processes: list[object] = []
    monkeypatch.setattr(_dispatch_launch.subprocess, "Popen", lambda *_args, **_kwargs: processes.append(object()))

    errors: list[Exception] = []

    def review() -> None:
        try:
            launcher.independent_review(source, "writer", "codex", "base", "head", "https://x/o/r/pull/1")
        except Exception as exc:
            errors.append(exc)

    worker = Thread(target=review)
    worker.start()
    assert started.wait(1)
    launcher.cancel_reviews()
    release.set()
    worker.join(2)

    assert not worker.is_alive()
    assert processes == []
    assert str(errors[0]) == "review cancelled during shutdown"
