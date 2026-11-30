"""PR titles for tasks launched by the cloud dispatcher."""
from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

from lazytools.code_bridge import _dispatch_launch
from lazytools.code_bridge._dispatch_launch import BridgeLauncher
from lazytools.projects.task_service import TaskPrincipal

PRINCIPAL = TaskPrincipal(actor="code-bridge-dispatch", role="orchestrator", projects=("project",))


@pytest.mark.parametrize(
    ("task_title", "expected"),
    [
        ("Board task title", "Board task title"),
        (None, "Brief first line"),
        ("--help", "--help"),
    ],
)
def test_cloud_dispatch_passes_task_title_with_first_line_fallback(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    task_title: str | None,
    expected: str,
) -> None:
    commands: list[list[str]] = []
    monkeypatch.setattr(_dispatch_launch, "cloud_repo", lambda _roots, _task: tmp_path)
    monkeypatch.setattr(_dispatch_launch._cloud, "current_branch", lambda _repo: "main")

    def run(command: list[str], **_kwargs: object) -> SimpleNamespace:
        commands.append(command)
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(_dispatch_launch.subprocess, "run", run)
    launcher = BridgeLauncher(None, PRINCIPAL, "project", repo_roots={"org/repo": tmp_path})
    launcher.launch_cloud(
        {
            "repo": "org/repo",
            "title": task_title,
            "text": "Brief first line\nMore detail that must not become the title.",
        },
        {"engine_family": "codex", "task_id": "project/task", "attempt": 1},
        "a" * 32,
    )

    command, = commands
    assert f"--title={expected}" in command
