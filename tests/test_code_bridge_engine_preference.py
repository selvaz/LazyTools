from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from lazytools.code_bridge import _dispatch
from lazytools.code_bridge._dispatch import Dispatcher, Task, _routers
from lazytools.projects.admission import TelemetryReading, WindowReading
from lazytools.projects.task_service import TaskPrincipal


class _PlacementService:
    lease_seconds = 900

    def __init__(self) -> None:
        self.evidence: list[Any] = []

    def record_placement(self, _task_id: str, _revision: str, evidence: Any) -> None:
        self.evidence.append(evidence)


def _readings() -> dict[str, TelemetryReading]:
    now = datetime.now(UTC)

    def reading(engine: str, projected: float) -> TelemetryReading:
        return TelemetryReading(
            engine,
            "controlled quota",
            now,
            (
                WindowReading(
                    "codex/10080m" if engine == "codex" else "weekly/all models",
                    (projected - 1) / 2,
                    10080,
                    now + timedelta(hours=84),
                ),
                WindowReading(
                    "codex/300m" if engine == "codex" else "session",
                    10,
                    300,
                    now + timedelta(hours=5),
                ),
            ),
        )

    return {"codex": reading("codex", 47), "claude_code": reading("claude_code", 110)}


@pytest.mark.parametrize("requested", ["local", "cloud"])
@pytest.mark.parametrize(
    ("fallback", "expected_engine", "expected_event"),
    [
        ("wait", None, "waiting preference/A "),
        ("allow", "codex", "placed preference/A "),
    ],
)
def test_task_engine_preference_waits_when_only_preference_is_over_pace(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    requested: str,
    fallback: str,
    expected_engine: str | None,
    expected_event: str,
) -> None:
    monkeypatch.setattr(_dispatch._routing, "read_readings", _readings)
    monkeypatch.setattr(
        _dispatch,
        "_cloud_environments",
        lambda _slug, _config: ({"codex": "codex-env", "claude_code": "claude-env"}, []),
    )
    monkeypatch.setattr(_dispatch._cloud, "load_config", lambda: SimpleNamespace())
    monkeypatch.setattr(_dispatch._cloud, "repo_root", lambda repo: repo)
    monkeypatch.setattr(_dispatch._cloud, "repo_slug", lambda _repo: "org/repo")
    monkeypatch.setattr(_dispatch._dispatch_launch, "cloud_repo", lambda _roots, _task: tmp_path)
    router, cloud_placer = _routers(tmp_path / "jobs.sqlite", {"org/repo": tmp_path})
    service = _PlacementService()
    events: list[str] = []
    launcher = SimpleNamespace(launch_cloud=lambda: None, cloud_free=lambda _engine: True)
    dispatcher = Dispatcher(
        service,
        TaskPrincipal(actor="dispatcher", role="orchestrator", projects=("preference",)),
        launcher,
        "preference",
        emit=events.append,
        clock=lambda: 1_000.0,
        router=router,
        cloud_placer=cloud_placer,
    )
    task = Task(
        "preference/A",
        "r1",
        "todo",
        {"tier": "writing", "engine_preference": ["claude"], "fallback": fallback, "repo": "org/repo"},
        None,
    )

    placement = dispatcher._place(task, requested, {}, {})

    assert (placement.engine_family if placement else None) == expected_engine
    assert len(service.evidence) == (1 if expected_engine else 0)
    assert len(events) == 1 and events[0].startswith(expected_event)
    if fallback == "wait":
        assert "weekly_pace" in events[0]
        assert "claude weekly projected 110%" in events[0]
