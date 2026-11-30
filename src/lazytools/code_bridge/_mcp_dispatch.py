"""Project dispatcher control for the orchestration MCP server."""
from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
import time
from collections import Counter, deque
from pathlib import Path
from typing import Any

from lazytools.code_bridge import _dispatch, _dispatch_launch, _events, _jobs, _launch, _store, cli
from lazytools.connectors.projects.tools import _resolve_store_db
from lazytools.projects.task_service import ProjectTaskService, TaskPrincipal
from lazytools.projects.task_store import TaskServiceError

_START_WAIT_SECONDS = 60.0
_STORE_ENV_VARS = ("LAZYTOOLS_PROJECTS_STORE_DB", "LAZYTOOLS_CODE_BRIDGE_DB", "LAZYTOOLS_CODE_BRIDGE_REGISTRY_DB",
                   "LAZYTOOLS_KNOWLEDGE_DB")
_EVENTS_MAX_WAIT = 300


def _transient_store_error(exc: Exception) -> bool:
    """Return whether a store read failed only because it is temporarily busy."""
    if isinstance(exc, TaskServiceError):
        return exc.code in {"busy", "unavailable"}
    return isinstance(exc, sqlite3.OperationalError) and any(
        marker in str(exc).casefold() for marker in ("busy", "locked")
    )


def _absolute(path: str) -> str:
    return str(Path(path).expanduser().resolve())


def dispatch_status(project: str, *, projects_db: str | None = None, last_n: int = 50,
                    db: str | Path | None = None, registry_db: str | Path | None = None,
                    launch_mode: str | None = None) -> dict[str, Any]:
    """Return the dispatcher status payload shared by MCP and CLI callers."""
    project = DispatchTools._project(project)
    if not isinstance(last_n, int) or isinstance(last_n, bool) or not 0 <= last_n <= 1000:
        raise ValueError("last_n must be between 0 and 1000")
    lock = _dispatch.owner_lock(project, projects_db)
    log_path = _store.results_dir() / f"dispatch-{lock.path.stem}.jsonl"
    tasks = _dispatch._tasks(ProjectTaskService(projects_db), project)
    with _store.build_store(Path(db).expanduser() if db else None) as store:
        jobs = [job for job in _jobs.list_jobs(store, all_jobs=True)
                if str(job.get("task_id") or "").startswith(project + "/")
                and job.get("status") not in _dispatch.TERMINAL]
    principal = TaskPrincipal(actor="code-bridge-dispatch", role="orchestrator", projects=(project,))
    launcher = _dispatch_launch.BridgeLauncher(
        str(db) if db else None, principal, project,
        registry_db=str(registry_db) if registry_db else None,
    )
    job_ids = {str(job["job_id"]) for job in jobs}
    tickets = [ticket for ticket in launcher.pending() if ticket.get("job_id") in job_ids]
    events: list[Any] = []
    try:
        with log_path.open(encoding="utf-8", errors="replace") as log:
            for line in deque(log, maxlen=last_n):
                try:
                    events.append(json.loads(line))
                except ValueError:
                    continue
    except FileNotFoundError:
        pass
    owner = _dispatch.live_owner(lock)
    grouped: dict[str, list[str]] = {}
    for task in tasks:
        grouped.setdefault(task.status, []).append(task.task_id)
    return {"project": project, "tasks_by_status": grouped,
            "task_counts": dict(Counter(task.status for task in tasks)),
            "running_jobs": jobs, "pending_tickets": tickets, "running": owner is not None,
            "owner": owner, "events": events, "log_path": str(log_path),
            "launch_mode": launch_mode}


def _wait_cursor(project: str, offset: int, tickets: set[str]) -> str:
    return _events.encode_cursor(_events.WatchState(
        watched=[], follow=True, started_at=offset,
        seen_jobs={"project": project}, seen_tickets={ticket: project for ticket in tickets},
    ))


def _read_wait_cursor(project: str, cursor: str) -> tuple[int, set[str]]:
    try:
        state = _events.decode_cursor(cursor)
        if (state.seen_jobs != {"project": project}
                or any(value != project for value in state.seen_tickets.values())
                or state.started_at < 0 or not state.started_at.is_integer()):
            raise ValueError
        return int(state.started_at), set(state.seen_tickets)
    except (TypeError, ValueError, _events.CursorError) as exc:
        raise ValueError("cursor is invalid or belongs to another project") from exc


def dispatch_wait(project: str, *, timeout_s: int = _EVENTS_MAX_WAIT, cursor: str = "",
                  projects_db: str | None = None, db: str | Path | None = None,
                  registry_db: str | Path | None = None) -> dict[str, Any]:
    """Wait for a project ticket or an actionable dispatcher event."""
    project = DispatchTools._project(project)
    if (not isinstance(timeout_s, int) or isinstance(timeout_s, bool)
            or not 0 <= timeout_s <= _EVENTS_MAX_WAIT):
        raise ValueError(f"timeout_s must be an integer between 0 and {_EVENTS_MAX_WAIT}")
    if not isinstance(cursor, str):
        raise ValueError("cursor must be a string")
    lock = _dispatch.owner_lock(project, projects_db)
    log_path = _store.results_dir() / f"dispatch-{lock.path.stem}.jsonl"
    offset, seen_tickets = _read_wait_cursor(project, cursor) if cursor else (
        log_path.stat().st_size if log_path.exists() else 0, set())
    deadline = time.monotonic() + timeout_s
    delay = 0.1
    summary = "status temporarily unavailable"
    while True:
        end_offset = log_path.stat().st_size if log_path.exists() else 0
        dispatcher_events: list[dict[str, Any]] = []
        if end_offset < offset:
            offset = 0
        try:
            with log_path.open("rb") as log:
                log.seek(offset)
                chunk = log.read(max(0, end_offset - offset))
                newline = chunk.rfind(b"\n")
                complete = chunk[:newline + 1] if newline >= 0 else b""
                next_offset = offset + len(complete)
                for line in complete.splitlines():
                    try:
                        event = json.loads(line)
                    except (UnicodeDecodeError, ValueError):
                        continue
                    if isinstance(event, dict) and event.get("kind") in _dispatch.ACTIONABLE_EVENT_KINDS:
                        dispatcher_events.append(event)
                offset = next_offset
        except FileNotFoundError:
            end_offset = 0
            next_offset = 0

        try:
            tasks = _dispatch._tasks(ProjectTaskService(projects_db), project)
            with _store.build_store(Path(db).expanduser() if db else None) as store:
                project_jobs = {str(job["job_id"]) for job in _jobs.list_jobs(store, all_jobs=True)
                                if str(job.get("task_id") or "").startswith(project + "/")
                                and job.get("status") not in _dispatch.TERMINAL}
            principal = TaskPrincipal(actor="code-bridge-dispatch", role="orchestrator", projects=(project,))
            launcher = _dispatch_launch.BridgeLauncher(
                str(db) if db else None, principal, project,
                registry_db=str(registry_db) if registry_db else None,
            )
            tickets = [ticket for ticket in launcher.pending()
                       if str(ticket.get("job_id")) in project_jobs]
            ticket_ids = {str(ticket["approval_id"]) for ticket in tickets}
            new_tickets = [ticket for ticket in tickets
                           if str(ticket["approval_id"]) not in seen_tickets]
            counts = dict(Counter(task.status for task in tasks))
            summary = (", ".join(f"{status}={count}" for status, count in sorted(counts.items()))
                       or "no tasks")
        except Exception as exc:
            if not _transient_store_error(exc):
                raise
            if dispatcher_events:
                return {"events": dispatcher_events,
                        "cursor": _wait_cursor(project, offset, seen_tickets),
                        "summary": summary}
            if time.monotonic() >= deadline:
                return {"events": [], "cursor": _wait_cursor(project, offset, seen_tickets),
                        "summary": summary}
            time.sleep(min(delay, max(0.0, deadline - time.monotonic())))
            delay = min(delay * 2, 5.0)
            continue
        events = [*dispatcher_events, *({"kind": "ticket", "ticket": ticket} for ticket in new_tickets)]
        if events:
            return {"events": events, "cursor": _wait_cursor(project, offset, ticket_ids),
                    "summary": summary}
        if time.monotonic() >= deadline:
            return {"events": [], "cursor": _wait_cursor(project, offset, ticket_ids),
                    "summary": summary}
        time.sleep(min(delay, max(0.0, deadline - time.monotonic())))
        delay = min(delay * 2, 5.0)


def dispatch_stop(project: str, *, projects_db: str | None = None) -> dict[str, Any]:
    """Request graceful dispatcher shutdown for MCP or CLI callers."""
    lock = _dispatch.owner_lock(DispatchTools._project(project), projects_db)
    owner = _dispatch.live_owner(lock)
    if owner is None:
        return {"ok": True, "running": False}
    _dispatch.stop_path(lock).write_text(str(owner["instance_id"]), encoding="utf-8")
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        current = _dispatch.live_owner(lock)
        if current is None or current.get("instance_id") != owner.get("instance_id"):
            return {"ok": True, "running": False}
        time.sleep(0.1)
    return {"ok": True, "running": True, "stop_requested": True}


class DispatchTools:
    _is_lazy_tool_provider = True

    def __init__(self, *, allow_write: bool = False, projects_db: str | None = None,
                 launch_mode: str | None = None) -> None:
        if launch_mode is not None and launch_mode not in _launch.MODES:
            raise ValueError(f"launch_mode must be one of {_launch.MODES}")
        self.allow_write = allow_write
        resolved = _resolve_store_db(projects_db)
        # Absolute, so the dispatcher (possibly in another cwd) opens this store and computes the same owner lock.
        self.projects_db = _absolute(resolved) if resolved and resolved != ":memory:" else resolved
        self.launch_mode = launch_mode

    @staticmethod
    def _project(project: str) -> str:
        if not isinstance(project, str) or not project.strip() or project.startswith("-") or "\n" in project:
            raise ValueError("project must be a nonempty project identifier")
        return project

    def _lock(self, project: str) -> Any:
        return _dispatch.owner_lock(self._project(project), self.projects_db)

    def _log(self, project: str) -> Path:
        return _store.results_dir() / f"dispatch-{self._lock(project).path.stem}.jsonl"

    @staticmethod
    def _repo_root_args(repo_roots: dict[str, str] | None) -> list[str]:
        mappings = []
        for slug, path in (repo_roots or {}).items():
            if not slug or not path or "=" in slug:
                raise ValueError("repo_roots must map repository slugs to paths")
            mappings.append(f"{slug}={_absolute(path)}")
        return mappings

    def _dispatch_env(self) -> dict[str, str]:
        env = dict(os.environ)
        if self.projects_db:
            env["LAZYTOOLS_PROJECTS_STORE_DB"] = self.projects_db
        for name in _STORE_ENV_VARS:
            if env.get(name) and env[name] != ":memory:":
                env[name] = _absolute(env[name])
        return env

    def dispatch_status(self, project: str, last_n: int = 50) -> dict[str, Any]:
        """Read the project board, running jobs, tickets, owner and recent dispatcher events."""
        return dispatch_status(project, projects_db=self.projects_db, last_n=last_n,
                               launch_mode=self.launch_mode)

    def dispatch_wait(self, project: str, timeout_s: int = _EVENTS_MAX_WAIT,
                      cursor: str = "") -> dict[str, Any]:
        """Block until a project ticket or actionable dispatcher event arrives."""
        return dispatch_wait(project, timeout_s=timeout_s, cursor=cursor,
                             projects_db=self.projects_db)

    def dispatch_doctor(self, project: str, repo_roots: dict[str, str] | None = None,
                        land: bool = False, cwd: str | None = None,
                        worktree_root: str | None = None) -> dict[str, Any]:
        """Check dispatch prerequisites; cwd is the checkout for tasks without a repo."""
        project = self._project(project)
        resolved_cwd = Path(cwd).resolve() if cwd is not None else None
        if resolved_cwd is not None and not resolved_cwd.is_dir():
            raise ValueError("cwd must be an existing directory")
        argv = [sys.executable, "-m", "lazytools.code_bridge", "doctor", "--project", project, "--json"]
        for mapping in self._repo_root_args(repo_roots):
            argv.extend(["--repo-root", mapping])
        if land:
            argv.append("--land")
        if worktree_root:
            argv.extend(["--worktree-root", _absolute(worktree_root)])
        proc = subprocess.run(argv, env=self._dispatch_env(), cwd=resolved_cwd, capture_output=True, text=True,
                              encoding="utf-8", errors="replace", stdin=subprocess.DEVNULL, check=False)
        if proc.returncode not in (0, 1):
            raise RuntimeError(f"doctor exited {proc.returncode}: {(proc.stderr or proc.stdout).strip()}")
        try:
            findings = json.loads(proc.stdout)["findings"]
        except (ValueError, KeyError, TypeError) as exc:
            raise RuntimeError(f"doctor returned invalid JSON: {(proc.stderr or proc.stdout).strip()}") from exc
        return {"ok": not any(finding["severity"] == "error" for finding in findings), "findings": findings}

    def dispatch_start(self, project: str, repo_roots: dict[str, str] | None = None,
                       worktree_root: str | None = None, land: bool = False,
                       cwd: str | None = None, auto_review: bool = False,
                       auto_merge: bool = False, reviewer_memory: bool = True) -> dict[str, Any]:
        """Start a detached dispatcher; confirm startup with dispatch_status's running field.

        cwd is the checkout for tasks without a repo. reviewer_memory resumes one reviewer session per PR by default.
        """
        if not self.allow_write:
            raise PermissionError("dispatch_start requires --allow-unsafe")
        if not self.projects_db:
            raise ValueError("dispatch_start requires a file-backed projects store")
        project = self._project(project)
        resolved_cwd = Path(cwd).resolve() if cwd is not None else None
        if resolved_cwd is not None and not resolved_cwd.is_dir():
            raise ValueError("cwd must be an existing directory")
        if owner := _dispatch.live_owner(self._lock(project)):
            return {"ok": False, "error": "dispatcher already running", "owner": owner}
        argv = [sys.executable, "-m", "lazytools.code_bridge", "dispatch", "--project", project, "--supervise", "--json"]
        if self.launch_mode is not None:
            argv.extend(["--launch-mode", self.launch_mode])
        for mapping in self._repo_root_args(repo_roots):
            argv.extend(["--repo-root", mapping])
        if worktree_root:
            argv.extend(["--worktree-root", _absolute(worktree_root)])
        if land:
            argv.append("--land")
        if auto_review:
            argv.append("--auto-review")
        if auto_merge:
            argv.append("--auto-merge")
        if not reviewer_memory:
            argv.append("--no-reviewer-memory")
        # The child may run in another directory (cwd): pass every path as this server resolves it.
        env = self._dispatch_env()
        log = self._log(project)
        offset = log.stat().st_size if log.exists() else 0
        pid = cli._spawn_detached(argv, log, env=env, cwd=resolved_cwd)
        deadline = time.monotonic() + _START_WAIT_SECONDS
        lock = self._lock(project)
        while True:
            owner = _dispatch.live_owner(lock)
            if owner:
                return {"ok": True, "pid": owner["pid"], "launcher_pid": pid,
                        "log_path": str(log), "owner": owner}
            if not _dispatch._lockfile._pid_alive(pid):
                break
            if time.monotonic() >= deadline:
                return {"ok": True, "status": "starting", "pid": pid,
                        "launcher_pid": pid, "log_path": str(log)}
            time.sleep(0.1)
        tail = ""
        try:
            with log.open("rb") as stream:
                stream.seek(max(offset, log.stat().st_size - 4000))
                tail = stream.read(4000).decode("utf-8", errors="replace")
        except OSError:
            pass
        return {"ok": False, "pid": pid, "log_path": str(log),
                "error": "dispatcher exited before acquiring ownership", "log_tail": tail}

    def dispatch_stop(self, project: str) -> dict[str, Any]:
        """Request graceful shutdown and wait briefly for the owner to exit."""
        if not self.allow_write:
            raise PermissionError("dispatch_stop requires --allow-unsafe")
        return dispatch_stop(project, projects_db=self.projects_db)

    def bridge_cloud_sync(self) -> dict[str, Any]:
        """Poll live cloud jobs and land finished jobs that requested landing."""
        if not self.allow_write:
            raise PermissionError("bridge_cloud_sync requires --allow-unsafe")
        rows = cli.sync_cloud_jobs(None)
        jobs = [{"job_id": str(row["job_id"]), "outcome": str(row["action"]),
                 "detail": str(row["detail"])} for row in rows]
        return {"jobs": jobs, "ok": not any(job["outcome"].endswith("-failed") for job in jobs)}

    def bridge_resync(self, job_id: str, reason: str) -> dict[str, Any]:
        """Recover a cloud job that was failed by a provider polling error."""
        if not self.allow_write:
            raise PermissionError("bridge_resync requires --allow-unsafe")
        job = cli.resync_job(None, job_id, reason)
        detail = str(job.get("error") or job.get("cloud_status") or job.get("result") or "")
        return {"job_id": str(job["job_id"]), "outcome": str(job["status"]), "detail": detail}

    def as_tools(self) -> list[Any]:
        from lazybridge import Tool

        methods: list[Any] = [self.dispatch_status, self.dispatch_wait, self.dispatch_doctor]
        if self.allow_write:
            methods.extend([self.dispatch_start, self.dispatch_stop, self.bridge_cloud_sync, self.bridge_resync])
        return [Tool.wrap(method, name=method.__name__) for method in methods]
