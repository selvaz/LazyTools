"""Thin routing facade over the pipeline and code-bridge stores."""

from __future__ import annotations

import math
import re
import time
from dataclasses import dataclass
from typing import Any, Literal

from lazytools.code_bridge import _jobs, _store

Approach = Literal["pipeline", "job"]
Where = Literal["local", "cloud", "auto"]
Profile = Literal["edit-and-run", "read-only", "review"]
Mode = Literal["auto", "strict"]
_TERMINAL = {"done", "partial", "failed", "interrupted"}
_HARD_DENY = re.compile(r"\b(?:force[ -]?push|merge|push)\b.*\b(?:default|main|master)\b", re.I)


@dataclass(frozen=True)
class Handle:
    """Durable reference to a delegated pipeline run or bridge job."""

    id: str
    kind: Approach

    def status(self) -> dict[str, Any]:
        if self.kind != "job":
            from .pipeline_handle import pipeline_status

            return pipeline_status(self.id)
        store = _store.build_store()
        return _jobs.find_job(store, _store.build_job_registry(store), self.id) or {
            "job_id": self.id,
            "status": "starting",
        }

    def wait(self, timeout: float | None = None) -> dict[str, Any]:
        if timeout is not None and (not math.isfinite(timeout) or timeout < 0):
            raise ValueError("timeout must be a finite non-negative number")
        deadline = None if timeout is None else time.monotonic() + timeout
        while True:
            value = self.status()
            if value.get("status") in _TERMINAL | {"blocked", "ready", "needs-decision"}:
                return value
            if deadline is not None and time.monotonic() >= deadline:
                return {**value, "timed_out": True}
            time.sleep(0.1)

    def result(self) -> dict[str, Any]:
        value = self.status()
        if value.get("status") not in _TERMINAL | {"blocked", "ready", "needs-decision"}:
            raise RuntimeError(f"delegate {self.id} is not finished")
        return value


def delegate(
    task: str,
    repo: str,
    *,
    approach: Approach = "pipeline",
    where: Where = "auto",
    profile: Profile = "edit-and-run",
    mode: Mode = "auto",
    pr: int | None = None,
    engine: str | None = None,
    model: str | None = None,
    effort: str | None = None,
    tier: str | None = None,
) -> Handle:
    """Delegate work through a pipeline or a single code-bridge job."""
    from .launch import launch

    if profile in ("read-only", "review"):
        approach = "job"
    if not task.strip() or not repo.strip():
        raise ValueError("task and repo must not be empty")
    if approach not in ("pipeline", "job") or where not in ("local", "cloud", "auto"):
        raise ValueError("invalid delegation approach or placement")
    if profile not in ("edit-and-run", "read-only", "review") or mode not in ("auto", "strict"):
        raise ValueError("invalid delegation profile or mode")
    if mode == "strict" and where == "cloud":
        raise ValueError("mode='strict' cannot be used with where='cloud'")
    if pr is not None and (type(pr) is not int or pr < 1):
        raise ValueError("pr must be a positive integer")
    if _HARD_DENY.search(task):
        raise ValueError("delegates may not merge, force-push, or push to the default branch")
    identifier = launch(
        task=task,
        repo=repo,
        approach=approach,
        where=where,
        profile=profile,
        mode=mode,
        pr=pr,
        engine=engine,
        model=model,
        effort=effort,
        tier=tier,
    )
    return Handle(identifier, approach)
