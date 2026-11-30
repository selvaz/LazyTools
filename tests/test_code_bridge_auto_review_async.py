from __future__ import annotations

import json
import subprocess
from pathlib import Path
from threading import Event
from typing import Any

from lazytools.code_bridge import _cloud, _dispatch_launch, _dispatch_workspace, _gh, _installed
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


def test_review_runs_tests_in_a_disposable_copy(tmp_path: Path, monkeypatch: Any) -> None:
    source = tmp_path / "source"
    source.mkdir()
    (source / "tracked.txt").write_text("original", encoding="utf-8")
    result_path = tmp_path / "review.md"
    result_path.write_text("Tests pass.\nverdict: no-blocking\n", encoding="utf-8")
    observed_cwd: list[Path] = []

    def run(command: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        review_cwd = Path(command[command.index("--cwd") + 1])
        observed_cwd.append(review_cwd)
        (review_cwd / "tracked.txt").write_text("test side effect", encoding="utf-8")
        stdout = json.dumps({"event": "result", "status": "done", "result_path": str(result_path)})
        return subprocess.CompletedProcess(command, 0, stdout, "")

    monkeypatch.setattr(_installed, "installed_engines", lambda: {"codex", "claude"})
    monkeypatch.setattr(_dispatch_launch.subprocess, "run", run)
    monkeypatch.setattr(_cloud, "repo_slug", lambda _cwd: "o/r")
    monkeypatch.setattr(_gh, "pr_comment", lambda *_args: None)
    launcher = BridgeLauncher(None, TaskPrincipal(actor="dispatcher", role="orchestrator", projects=("p",)), "p")
    monkeypatch.setattr(launcher, "_git", lambda *_args: "commit")

    result = launcher.independent_review(source, "writer", "codex", "base", "head", "https://x/o/r/pull/1")

    assert result["verdict"] == "no-blocking"
    assert observed_cwd[0] != source
    assert not observed_cwd[0].exists()
    assert (source / "tracked.txt").read_text(encoding="utf-8") == "original"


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
