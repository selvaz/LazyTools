"""Durable storage layout for the async code bridge.

One ``lazybridge.Store`` backs job records and launch metadata. Its default
is ``~/.lazytools/code-bridge.sqlite``, overridable with
``LAZYTOOLS_CODE_BRIDGE_DB`` or the CLI's ``--db``. The old approval prefix
remains readable for in-flight jobs during migration.
"""

from __future__ import annotations

import hashlib
import os
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from . import _lockfile

JOB_PREFIX = "code-bridge:job:"
META_PREFIX = "code-bridge:meta:"
WATCH_PREFIX = "code-bridge:watch:"
APPROVAL_PREFIX = "code-bridge:approval:"

DB_ENV_VAR = "LAZYTOOLS_CODE_BRIDGE_DB"
DEFAULT_DB_PATH = Path.home() / ".lazytools" / "code-bridge.sqlite"
TERMINAL_STATUSES = {"done", "partial", "failed", "interrupted"}


def default_db_path() -> Path:
    override = os.environ.get(DB_ENV_VAR)
    return Path(override).expanduser() if override else DEFAULT_DB_PATH


def build_store(db_path: Path | None = None) -> Any:
    from lazybridge import Store

    path = db_path or default_db_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    return Store(db=str(path))


def build_job_registry(store: Any) -> Any:
    from lazybridge.ext.delegation import JobRegistry

    return JobRegistry(store, prefix=JOB_PREFIX)


def build_approval_queue(store: Any) -> Any:
    """Open the pre-migration queue for tickets from already running workers."""
    from lazybridge.ext.approval import ApprovalQueue

    return ApprovalQueue(store, prefix=APPROVAL_PREFIX)


def results_dir(db_path: Path | None = None) -> Path:
    path = (db_path or default_db_path()).parent / "results"
    path.mkdir(parents=True, exist_ok=True)
    return path


def locks_dir(db_path: Path | None = None) -> Path:
    return (db_path or default_db_path()).parent / "locks"


def write_meta(store: Any, job_id: str, meta: dict[str, Any]) -> None:
    """This bridge's own per-job fields (cwd, engine, session_name, ...).

    Kept in a SEPARATE Store prefix from ``JobRegistry.write()``'s own
    record, which only knows a fixed set of columns -- this way reusing
    ``JobRegistry`` (as the task asks) never requires widening its schema
    for fields that belong to this bridge, not to every delegation caller.
    """
    key = f"{META_PREFIX}{job_id}"
    for _ in range(20):
        raw = store.read(key)
        updated = dict(meta)
        # Callers commonly read, modify, then write metadata.  An intervention
        # can be appended between those operations, so always retain entries
        # that are present in the latest stored value but absent from the
        # caller's snapshot.
        stored = raw.get("manual_interventions", []) if isinstance(raw, dict) else []
        supplied = updated.get("manual_interventions", [])
        if stored or supplied:
            updated["manual_interventions"] = [
                *stored,
                *(item for item in supplied if item not in stored),
            ]
        if isinstance(raw, dict) and raw.get("registry_ticket_ids"):
            updated["registry_ticket_ids"] = list(dict.fromkeys([
                *raw["registry_ticket_ids"], *updated.get("registry_ticket_ids", []),
            ]))
        if store.compare_and_swap(key, raw, updated):
            return
    raise RuntimeError(f"could not write metadata for job {job_id}: concurrent updates did not settle")


def read_meta(store: Any, job_id: str) -> dict[str, Any] | None:
    raw = store.read(f"{META_PREFIX}{job_id}")
    return raw if isinstance(raw, dict) else None


def record_usage(
    store: Any,
    job_id: str,
    usage: dict[str, int],
    cost_usd: float | None = None,
    *,
    project_store: Any | None = None,
    project_id: str | None = None,
    task_id: str | None = None,
    status: str | None = None,
) -> None:
    """Persist bridge usage and, for a claimed task, its Projects cost row."""
    meta = read_meta(store, job_id) or {"job_id": job_id}
    meta["usage"] = dict(usage)
    if cost_usd is not None:
        meta["cost_usd"] = cost_usd
    write_meta(store, job_id, meta)

    if project_store is None or project_id is None or task_id is None:
        return
    key = f"ceo:codex-job:{job_id}"
    for _ in range(20):
        raw = project_store.read(key)
        if isinstance(raw, dict) and (
            raw.get("plan_id") != f"project:{project_id}" or raw.get("task_id") != task_id
        ):
            raise ValueError(f"project usage row {job_id} is owned by another task")
        now = datetime.now(UTC).isoformat()
        current = raw if isinstance(raw, dict) else {
            "job_id": job_id,
            "plan_id": f"project:{project_id}",
            "task_id": task_id,
            "created_at": now,
            "cost_unknown": True,
        }
        updated = {**current, "usage": dict(usage), "finished_at": now}
        if status is not None:
            updated["status"] = status
        if cost_usd is not None:
            updated["cost_usd"] = cost_usd
            updated.pop("cost_unknown", None)
        if project_store.compare_and_swap(key, raw, updated):
            return
    raise RuntimeError(f"could not record usage for project job {job_id}: concurrent updates did not settle")


def settle_session_cost(
    store: Any,
    engine: str,
    session_id: str,
    cumulative_usd: float,
    *,
    prior_session_id: str | None = None,
) -> float | None:
    """Return this job's known increment and advance a session's cumulative cost."""
    key = f"code-bridge:session-cost:{engine}:{session_id}"
    for _ in range(20):
        raw = store.read(key)
        previous_raw = raw
        if not isinstance(previous_raw, dict) and prior_session_id is not None:
            previous_raw = store.read(f"code-bridge:session-cost:{engine}:{prior_session_id}")
        # A resumed session first seen by this version has an unknowable
        # pre-job baseline. Anchor it at the observed cumulative total rather
        # than charging the current job for the session's lifetime spend.
        baseline_known = isinstance(previous_raw, dict) or prior_session_id is None
        previous = previous_raw.get("total_cost_usd", cumulative_usd) if isinstance(previous_raw, dict) else (
            cumulative_usd if prior_session_id is not None else 0.0
        )
        previous = float(previous) if isinstance(previous, (int, float)) else 0.0
        updated = {"total_cost_usd": max(previous, cumulative_usd)}
        if store.compare_and_swap(key, raw, updated):
            return max(cumulative_usd - previous, 0.0) if baseline_known else None
    raise RuntimeError(f"could not settle cumulative cost for {engine} session {session_id}")

def publish_detached_pid(store: Any, job_id: str, pid: int, *, owner_pid: int) -> None:
    """Hand off the queued launch unless the worker already updated it."""
    key = f"{META_PREFIX}{job_id}"
    try:
        started_at = _lockfile.process_start_time(pid)
    except ProcessLookupError:
        started_at = None
    for _ in range(20):
        meta = read_meta(store, job_id)
        if meta is None or meta.get("pid") != owner_pid or meta.get("completed_at") is not None:
            return
        if store.compare_and_swap(key, meta, {**meta, "pid": pid, "started_at": started_at}):
            return
    raise RuntimeError(f"could not publish detached PID for job {job_id}: concurrent updates did not settle")


def mark_completion(meta: dict[str, Any], status: str, *, now: float | None = None) -> None:
    """Set the immutable terminal timestamp on the first terminal transition."""
    if status in TERMINAL_STATUSES:
        meta.setdefault("completed_at", time.time() if now is None else now)


def record_intervention(store: Any, job_id: str, kind: str, reason: str | None = None) -> None:
    """Append one operator intervention without losing concurrent metadata writes."""
    key = f"{META_PREFIX}{job_id}"
    for _ in range(20):
        raw = store.read(key)
        current = raw if isinstance(raw, dict) else {"job_id": job_id}
        updated = dict(current)
        interventions = list(updated.get("manual_interventions") or [])
        intervention = {"kind": kind, "at": time.time()}
        if reason:
            intervention["reason"] = reason
        interventions.append(intervention)
        updated["manual_interventions"] = interventions
        if store.compare_and_swap(key, raw, updated):
            return
    raise RuntimeError(f"could not record intervention for job {job_id}: concurrent updates did not settle")


def brief_hash(brief: str) -> str:
    return hashlib.sha256(brief.encode("utf-8")).hexdigest()


def record_relaunch(store: Any, job_id: str, brief: str, repo: str, *, now: float | None = None) -> str | None:
    """Mark the newest matching recent failed job as the source of a relaunch."""
    now = time.time() if now is None else now
    digest = brief_hash(brief)
    candidates = []
    for record in all_job_records(store):
        old_id = str(record.get("job_id") or "")
        if not old_id or old_id == job_id or record.get("status") not in {"failed", "interrupted"}:
            continue
        meta = read_meta(store, old_id) or {}
        completed = meta.get("completed_at") or meta.get("updated_at")
        old_repo = meta.get("repo") or meta.get("repo_root") or meta.get("cwd")
        old_digest = meta.get("brief_hash") or brief_hash(str(record.get("objective") or meta.get("objective") or ""))
        if isinstance(completed, (int, float)) and now - 86400 <= completed <= now and old_repo == repo and old_digest == digest:
            candidates.append((completed, old_id))
    if not candidates:
        return None
    original = max(candidates)[1]
    record_intervention(store, original, "relaunch")
    return original


def all_job_records(store: Any) -> list[dict[str, Any]]:
    return [raw for _key, raw in store.items(prefix=JOB_PREFIX) if isinstance(raw, dict)]


__all__ = [
    "APPROVAL_PREFIX",
    "DB_ENV_VAR",
    "DEFAULT_DB_PATH",
    "JOB_PREFIX",
    "META_PREFIX",
    "WATCH_PREFIX",
    "all_job_records",
    "build_approval_queue",
    "build_job_registry",
    "build_store",
    "brief_hash",
    "default_db_path",
    "locks_dir",
    "mark_completion",
    "read_meta",
    "record_relaunch",
    "record_usage",
    "settle_session_cost",
    "record_intervention",
    "results_dir",
    "write_meta",
]
