from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from lazytools.code_bridge import _dispatch
from lazytools.code_bridge._dispatch import Dispatcher, Task, _routers
from lazytools.projects.task_service import TaskPrincipal
from lazytools.routing import RoutingDecision


class _PlacementService:
    lease_seconds = 900

    def __init__(self) -> None:
        self.evidence: list[Any] = []

    def record_placement(self, _task_id: str, _revision: str, evidence: Any) -> None:
        self.evidence.append(evidence)


@pytest.mark.parametrize(
    ("fallback", "expected_engine", "expected_event"),
    [
        ("wait", None, "waiting preference/A "),
        ("allow", "codex", "placed preference/A local codex "),
    ],
)
def test_task_engine_preference_waits_unless_fallback_is_allowed(
    monkeypatch: pytest.MonkeyPatch,
    fallback: str,
    expected_engine: str | None,
    expected_event: str,
) -> None:
    def choose(_tier: str, **kwargs: Any) -> Any:
        restricted = kwargs.get("available_engines") == frozenset({"claude_code"})
        decision = RoutingDecision(
            "writing",
            None if restricted else "codex",
            None if restricted else "gpt-test",
            None if restricted else "high",
            "no_eligible_provider" if restricted else "only_eligible_provider",
            False,
            ineligible={"claude_code": "weekly pace exceeded"},
        )
        return SimpleNamespace(decision=decision, readings={})

    monkeypatch.setattr(_dispatch._routing, "choose", choose)
    router, _cloud_placer = _routers(None, {})
    service = _PlacementService()
    events: list[str] = []
    dispatcher = Dispatcher(
        service,
        TaskPrincipal(actor="dispatcher", role="orchestrator", projects=("preference",)),
        None,
        "preference",
        emit=events.append,
        clock=lambda: 1_000.0,
        router=router,
    )
    task = Task(
        "preference/A",
        "r1",
        "todo",
        {"tier": "writing", "engine_preference": ["claude"], "fallback": fallback},
        None,
    )

    placement = dispatcher._place(task, "local", {}, {})

    assert (placement.engine_family if placement else None) == expected_engine
    assert len(service.evidence) == (1 if expected_engine else 0)
    assert len(events) == 1 and events[0].startswith(expected_event)
