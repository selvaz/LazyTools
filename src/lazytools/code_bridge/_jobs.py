"""Job lifecycle: run one coding-engine job to completion in THIS process.

``run_job`` is the whole synchronous contract the CLI's ``run`` subcommand
needs: resolve and lock the ``cwd``, record the job, run the engine in the
foreground (Claude Code backgrounds the whole process via its Bash tool's
``run_in_background``, so this function does not need to), and persist the
result -- to the job record and to a result file -- before returning.
"""

from __future__ import annotations

import asyncio
import json
import math
import os
import re
import subprocess
import sys
import time
import uuid
from collections.abc import AsyncIterator, Callable
from contextlib import AbstractContextManager, asynccontextmanager, nullcontext, suppress
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from functools import partial
from pathlib import Path
from typing import Any

from lazybridge.policy import PolicyError, policy_scope

from lazytools.code_bridge import (
    _coder_actions,
    _concurrency,
    _credentials,
    _engines,
    _launch,
    _lockfile,
    _progress,
    _registry,
    _store,
    _task,
    _tempdir,
    _usage,
)
from lazytools.code_bridge._approvals import BridgeGate, RejectionReasonGate
from lazytools.code_bridge._lockfile import JobLock, LockHeld
from lazytools.code_bridge._policy import NATIVE_READ_RULES
from lazytools.code_bridge._preamble import with_writer_preamble
from lazytools.code_bridge._review_choice import choose_reviewer
from lazytools.code_bridge._review_tools import review_tools
from lazytools.code_bridge._turn_cleanup import TurnCleanup
from lazytools.projects.task_store import TaskServiceError

ENGINES: tuple[str, ...] = ("codex", "claude")
DEFAULT_MAX_CONTINUATIONS = 3
MAX_CONTINUATIONS = 10
DEFAULT_SLOT_TIMEOUT = 6 * 60 * 60
CLAIM_POLL_SECONDS = 2.0
UNKNOWN_OUTCOME_MARKER = "turn was accepted but its outcome is unknown"
CONTINUATION_PROMPT = "continue from the last commit; re-read the brief's Done-when; do not redo committed steps"
UNCOMMITTED_CONTINUATION_PROMPT = (
    "First review `git diff`, `git diff --cached`, and any new files listed by `git status`. "
    "Commit the completed work from the previous turn, then re-read the brief's Done-when and continue."
)
COMMIT_CONTINUATION_PROMPT = (
    "The checkout still has uncommitted changes. Commit the completed work now. "
    "Respect any rejection reason you received for an earlier commit request, and do not add AI attribution lines."
)

#: Longer than lazybridge's own 2h ApprovalQueue default: a ticket filed
#: overnight should still be answerable in the morning without extra
#: configuration. Override with LAZYTOOLS_CODE_BRIDGE_TICKET_TTL (seconds).
DEFAULT_TICKET_TTL = timedelta(hours=4)
TICKET_TTL_ENV = "LAZYTOOLS_CODE_BRIDGE_TICKET_TTL"


def ticket_ttl() -> timedelta:
    raw = os.environ.get(TICKET_TTL_ENV)
    if not raw:
        return DEFAULT_TICKET_TTL
    try:
        seconds = float(raw)
    except ValueError as exc:
        raise ValueError(f"{TICKET_TTL_ENV} is not a number: {raw!r}") from exc
    if seconds <= 0:
        raise ValueError(f"{TICKET_TTL_ENV} must be positive, got {raw!r}")
    return timedelta(seconds=seconds)


#: How often ``StoreApprovalChannel.ask()`` re-reads the ticket from the
#: Store. The 2.0s library default is fine in production; tests override it
#: (LAZYTOOLS_CODE_BRIDGE_POLL_SECONDS) so an approve/reject/TTL-expiry test
#: does not have to wait seconds for the poll loop to notice.
POLL_SECONDS_ENV = "LAZYTOOLS_CODE_BRIDGE_POLL_SECONDS"
DEFAULT_POLL_SECONDS = 2.0
#: Plain engine activity (every streamed message or delta) refreshes the job heartbeat at most this often.
#: The dispatcher takes a job for dead only after minutes of silence, so a write per streamed event only
#: added Store lock contention ('database is locked' with several jobs). Tool start/finish always write.
HEARTBEAT_MIN_INTERVAL = 15.0


def poll_seconds() -> float:
    raw = os.environ.get(POLL_SECONDS_ENV)
    if not raw:
        return DEFAULT_POLL_SECONDS
    try:
        value = float(raw)
    except ValueError as exc:
        raise ValueError(f"{POLL_SECONDS_ENV} is not a number: {raw!r}") from exc
    if value <= 0:
        raise ValueError(f"{POLL_SECONDS_ENV} must be positive, got {raw!r}")
    return value


def new_job_id() -> str:
    return uuid.uuid4().hex


def detach_binding(
    launch: _launch.Launch, engine: str, cwd: Path, task: str, session: str | None, claim: _task.Claim | None = None,
    *, registry_db: Path | None = None,
) -> dict[str, Any]:
    return {
        **launch.binding(), "approval_mode": launch.approval_mode, "engine": engine, "cwd": str(cwd),
        "brief_hash": _store.brief_hash(task), "session": session,
        **(claim.binding() if claim else {}),
        **({"registry_db": str(registry_db)} if registry_db is not None else {}),
    }


def record_detached_refusal(db_path: Path | None, job_id: str | None, task: str, reason: str) -> None:
    if job_id is None or not re.fullmatch(r"[0-9a-f]{32}", job_id):
        return
    store = _store.build_store(db_path)
    binding = store.read(_launch.DETACH_PREFIX + job_id)
    if not isinstance(binding, dict):
        return
    registry = _store.build_job_registry(store)
    job = registry.find(job_id)
    meta = _store.read_meta(store, job_id) or {}
    if (job is None and meta) or (job is not None and job.get("status") != "queued"):
        return
    now = time.time()
    _store.write_meta(store, job_id, {
        **binding, **meta, "job_id": job_id, "created_at": meta.get("created_at", now),
        "updated_at": now, "completed_at": now,
    })
    with suppress(OSError):  # A log directory failure can also prevent writing the result file.
        _write_result(db_path, job_id, f"[failed] {reason}")
    registry.write(job_id, job["objective"] if job is not None else task,
                   tool_name=binding["engine"], status="failed", error=reason)


def record_queued(
    db_path: Path | None, job_id: str, task: str, engine: str, cwd: Path, *, pid: int, approval_mode: str | None = None,
) -> None:
    """Persist a launch before its process starts waiting for an engine slot."""
    store = _store.build_store(db_path)
    registry = _store.build_job_registry(store)
    now = time.time()
    try:
        started_at = _lockfile.process_start_time(pid)
    except ProcessLookupError:
        started_at = None
    existing = _store.read_meta(store, job_id) or {}
    _store.write_meta(store, job_id, {
        **existing, "job_id": job_id, "engine": engine, "cwd": str(cwd),
        **({"approval_mode": approval_mode} if approval_mode is not None else {}),
        "pid": pid, "started_at": started_at,
        "created_at": existing.get("created_at", now), "updated_at": now,
    })
    registry.write(job_id, task, tool_name=engine, status="queued")


@dataclass
class RunResult:
    job_id: str
    status: str  # "done" | "partial" | "failed" | "interrupted"
    text: str
    error: str | None
    #: ``None`` only when persisting the result file itself failed (disk
    #: full, permissions, ...) -- the job record still exists and reports
    #: accurately, there is just no file to point to.
    result_path: Path | None


def _native_id(job: dict[str, Any]) -> str | None:
    """The job's native conversation id; older records kept it only per turn."""
    turns = reversed(job.get("turns") or [])
    return job.get("native_id") or next((t["thread_id"] for t in turns if t.get("thread_id")), None)


def _write_result(db_path: Path | None, job_id: str, text: str) -> Path:
    path = _store.results_dir(db_path) / f"{job_id}.txt"
    path.write_text(text, encoding="utf-8")
    return path


def _git_repo_root(path: Path) -> Path:
    """The git worktree/repo root containing ``path``, else ``path`` itself.

    The lock protects "one job touching this repository's working tree and
    git index at a time" -- keying it on the literal ``--cwd`` argument
    instead would let two jobs pointed at the ROOT and at a SUBDIRECTORY of
    the very same repository run concurrently and race on the same `.git`
    index, despite the CLI explicitly allowing `--cwd` to name a
    subdirectory. Found by Codex review.
    """
    for candidate in (path, *path.parents):
        if (candidate / ".git").exists():
            return candidate
    return path


def _owns_process_group() -> bool:
    """True only when this process leads its own session (setsid / start_new_session),
    so its process group holds nothing but the job and its descendants. A shell
    pipeline leader also has pgid == pid but shares the group with its peers."""
    if sys.platform == "win32":
        return False
    try:
        return os.getsid(0) == os.getpid()
    except OSError:
        return False


def _git(path: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-C", str(path), *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=10,
    )


def check_codex_worktree(engine: str, cwd: Path, launch: _launch.Launch) -> None:
    """Refuse external Git metadata for Codex jobs that need write access."""
    if engine != "codex" or "edit" not in launch.policy.tool_classes:
        return
    has_git_pointer = (_git_repo_root(cwd) / ".git").is_file()
    try:
        result = _git(cwd, "rev-parse", "--path-format=absolute", "--git-dir", "--git-common-dir")
        result.check_returncode()
        git_dir, common_dir = (Path(line).resolve(strict=True) for line in result.stdout.splitlines())
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as exc:
        if has_git_pointer:
            raise ValueError("Cannot resolve the Git metadata pointer for --cwd. Use a full clone.") from exc
        return

    if git_dir == common_dir and not has_git_pointer:
        return
    if git_dir.parent != common_dir / "worktrees":
        raise ValueError("The Git metadata for --cwd is outside <common>/worktrees/. Use a full clone.")

    # Git needs the worktree's Git dir, <common>/objects, the job branch
    # under <common>/refs/heads and its reflog under <common>/logs/refs/heads.
    # Git creates a .lock file next to the branch ref, so granting the ref
    # directory as a writable root would expose sibling refs.
    raise ValueError("Codex write jobs cannot use --cwd in a linked Git worktree. Use a full clone.")


def _git_head(path: Path) -> str | None:
    result = _git(path, "rev-parse", "--verify", "--quiet", "HEAD")
    if result.returncode == 1:  # unborn branch
        return None
    result.check_returncode()
    return result.stdout.strip() or None


def _uncommitted_count(path: Path) -> int | None:
    """Return the number of dirty paths, or ``None`` when git cannot say."""
    try:
        result = _git(_git_repo_root(path), "status", "--porcelain=v1", "-uall")
        result.check_returncode()
        return len(result.stdout.splitlines())
    except Exception:
        return None


def _head_at_start(path: Path) -> tuple[str | None, str | None]:
    try:
        return _git_head(path), None
    except Exception as exc:
        if isinstance(exc, subprocess.CalledProcessError) and "not a git repository" in (exc.stderr or "").lower():
            return None, None
        reason = " ".join(str(exc).split()) or type(exc).__name__
        return None, reason


def workspace_evidence(path: Path, start: str | None, *, start_error: str | None = None) -> tuple[str, dict[str, Any]]:
    """Best-effort git evidence; a broken/missing git must never hide the job error."""
    data: dict[str, Any] = {"head": None, "commits_since_start": None, "uncommitted": None}
    if start_error is not None:
        return f"workspace: unavailable (start snapshot failed: {start_error})", data
    try:
        repo = _git_repo_root(path)
        probe = _git(repo, "rev-parse", "--is-inside-work-tree")
        if probe.returncode and "not a git repository" in probe.stderr.lower():
            return "workspace: not a git repo", data
        probe.check_returncode()
        head = _git_head(repo)
        data["head"] = head
        status = _git(repo, "status", "--porcelain=v1", "-uall")
        status.check_returncode()
        data["uncommitted"] = len(status.stdout.splitlines())
        if head == start:
            data["commits_since_start"] = 0
            summary = "HEAD unchanged"
        else:
            count = _git(repo, "rev-list", "--count", f"{start}..HEAD" if start else "HEAD")
            count.check_returncode()
            data["commits_since_start"] = int(count.stdout.strip())
            summary = f"HEAD {start[:7] if start else 'none'} -> {head[:7] if head else 'none'} ({data['commits_since_start']} commit(s) not reachable from start)"
        return f"workspace: {summary}; {data['uncommitted']} uncommitted path(s)", data
    except Exception as exc:
        reason = " ".join(str(exc).split()) or type(exc).__name__
        return f"workspace: unavailable ({reason})", data


def _with_workspace(
    store: Any,
    job_id: str,
    error: str,
    *,
    path: Path | None = None,
    start: str | None = None,
    start_error: str | None = None,
) -> str:
    meta = _store.read_meta(store, job_id) or {}
    cwd = path or (Path(meta["cwd"]) if meta.get("cwd") else None)
    if cwd is None:
        suffix, data = (
            "workspace: unavailable (job has no cwd)",
            {"head": None, "commits_since_start": None, "uncommitted": None},
        )
    else:
        suffix, data = workspace_evidence(
            cwd,
            start if path is not None else meta.get("head_at_start"),
            start_error=start_error if path is not None else meta.get("head_at_start_error"),
        )
    meta["workspace_at_end"] = data
    meta["updated_at"] = time.time()
    _store.write_meta(store, job_id, meta)
    return f"{error}\n{suffix}"


def interrupt_job(
    store: Any, registry: Any, job: dict[str, Any], error: str, *,
    db_path: Path | None = None, registry_db: Path | None = None,
) -> str:
    """Persist an interruption and close this job's still-open approval tickets."""
    job_id = str(job["job_id"])
    error = _with_workspace(store, job_id, error)
    meta = _store.read_meta(store, job_id) or {}
    _store.mark_completion(meta, "interrupted")
    _store.write_meta(store, job_id, meta)
    try:
        _write_result(db_path, job_id, f"[interrupted] {error}")
    except OSError:
        pass  # the durable record still reports the interruption
    registry.write(
        job_id,
        str(job.get("objective") or ""),
        tool_name=str(job.get("kind") or "unknown"),
        status="interrupted",
        error=error,
    )
    try:
        _registry.Registry.for_job(store, job_id, registry_db).revoke_coder_hand(job_id)
    finally:
        close_pending_tickets(store, job_id, error, registry_db=registry_db)
    return error


def pending_ticket_ids(store: Any, job_id: str) -> list[str]:
    """Ids of this job's tickets still recorded as ``pending`` -- expired-by-time ones included.

    Reads the raw records rather than ``list_pending_tickets``: that has a
    100-ticket cap and hides a ticket whose TTL ran out, which is still
    ``"pending"`` on disk until someone transitions it.
    """
    return [ticket.approval_id for ticket in _registry.Registry.for_job(store, job_id).open_for_job(job_id)]


def close_pending_tickets(store: Any, job_id: str, reason: str, *, registry_db: Path | None = None) -> None:
    """Reject this job's pending tickets; a ticket already past its TTL is marked expired.

    ``reject_ticket`` refuses a ticket whose TTL ran out (it is no longer
    actionable) yet leaves it ``"pending"`` on disk -- ``expire_ticket``
    closes those, so "no pending tickets left" is reachable. May raise if the
    queue's Store fails; callers decide whether that is fatal.
    """
    registry = _registry.Registry.for_job(store, job_id, registry_db)
    for ticket in registry.open_for_job(job_id):
        registry.close(ticket, reason)


async def _run_agent(
    engine: Any, task: str, agent_name: str, *, tools: list[Callable[[str], str]] | None = None,
    session: Any | None = None,
) -> Any:
    from lazybridge import Agent

    options = {"session": session} if session is not None else {}
    return await Agent(engine, name=agent_name, tools=list(tools) if tools else None, **options).run(task)


def auto_review_history(reviews: list[dict[str, Any]]) -> str:
    return "\n".join(["Codex auto-review decisions", *(json.dumps(event, sort_keys=True) for event in reviews)])


@asynccontextmanager
async def _watch_claim(claim: _task.Claim | None, job_id: str) -> AsyncIterator[None]:
    if claim is None:
        yield
        return

    deadline = asyncio.timeout(None)
    failure: Exception | None = None

    async def poll() -> None:
        nonlocal failure
        try:
            while True:
                delay = CLAIM_POLL_SECONDS
                try:
                    expires = await asyncio.to_thread(claim.recheck, job_id)
                except TaskServiceError as exc:
                    if exc.code not in {"busy", "unavailable"}:
                        raise
                    # A failed store read cannot establish that the claim was lost.
                else:
                    # At the last observed expiry, read again. A renewal may
                    # have landed since the previous poll.
                    delay = min(delay, max(0.0, expires - claim.service.clock()))
                await asyncio.sleep(delay)
        except Exception as exc:
            failure = exc
            deadline.reschedule(asyncio.get_running_loop().time())

    try:
        async with deadline:
            watcher = asyncio.create_task(poll())
            try:
                yield
            finally:
                watcher.cancel()
                await asyncio.gather(watcher, return_exceptions=True)
    except TimeoutError:
        if not deadline.expired():
            raise
    if failure is not None:
        raise PolicyError(f"Task claim check failed during the turn: {failure}") from failure


@_credentials.scrub_job_environment()
def run_job(
    *,
    engine_name: str,
    cwd: str,
    task: str,
    session_name: str | None = None,
    model: str | None = None,
    effort: str | None = None,
    root: str | None = None,
    db_path: Path | None = None,
    registry_db: Path | None = None,
    on_job_id: Callable[[str], None] | None = None,
    job_id: str | None = None,
    routing: dict[str, Any] | None = None,
    timeout: float = _engines.DEFAULT_TIMEOUT,
    max_turns: int = _engines.DEFAULT_CLAUDE_MAX_TURNS,
    max_continuations: int = DEFAULT_MAX_CONTINUATIONS,
    max_wall: float | None = None,
    wait_for_slot: bool = False,
    slot_timeout: float = DEFAULT_SLOT_TIMEOUT,
    on_slot_wait: Callable[[_concurrency.EngineBusy], None] | None = None,
    profile: str = "default",
    network: str | None = None,
    launch_mode: str = "auto",
    strict: bool = False,
    intentional_review: bool = False,
    review_of: str | None = None,
    detached_binding: bool = False,
    task_id: str | None = None,
    claim_token: str | None = None,
) -> RunResult:
    """Run one job to completion. Raises before any job is recorded for a
    bad engine name, an unknown ``review_of`` job or a ``cwd`` outside the
    confinement root; raises
    :class:`~lazytools.code_bridge._lockfile.LockHeld` if another live
    process already owns this ``cwd``, and
    :class:`~lazytools.code_bridge._concurrency.EngineBusy` if the engine is
    at its machine-wide concurrency limit (unless ``wait_for_slot``, which
    blocks until a slot frees up -- holding this repository's lock, so the
    queued job keeps its place). Every other failure (engine error,
    denied action, expired approval) is captured into the job record and
    returned as ``status="failed"`` rather than raised, so the CLI can
    report it and exit non-zero without a traceback.
    """
    if engine_name not in ENGINES:
        raise ValueError(f"engine must be one of {ENGINES}, got {engine_name!r}")
    if not math.isfinite(timeout) or timeout <= 0:
        raise ValueError("--timeout must be a finite number greater than 0")
    timeout = float(timeout)
    if type(max_turns) is not int or max_turns <= 0:
        raise ValueError("--max-turns must be an integer greater than 0")
    if type(max_continuations) is not int or not 0 <= max_continuations <= MAX_CONTINUATIONS:
        raise ValueError(f"--max-continuations must be an integer from 0 to {MAX_CONTINUATIONS}")
    if max_wall is not None and (not math.isfinite(max_wall) or max_wall <= 0):
        raise ValueError("--max-wall must be a finite number greater than 0")
    if not math.isfinite(slot_timeout) or slot_timeout <= 0:
        raise ValueError("--slot-timeout must be a finite number greater than 0")
    slot_timeout = float(slot_timeout)
    wall_started = time.monotonic()
    registry_db = _registry.isolated_path(db_path, registry_db)
    resolved_cwd = _engines.resolve_cwd(cwd, root)
    claim = _task.load(task_id, claim_token, state="intent")
    resolver = claim.launch if claim else _launch.resolve_launch
    launch = resolver(engine_name, resolved_cwd, profile, network, launch_mode,
                      review=intentional_review, strict=strict)
    check_codex_worktree(engine_name, resolved_cwd, launch)
    bridge_gated = launch.mode == _launch.BRIDGE_GATED
    can_write = bool(launch.policy.tool_classes & {"edit", "shell"})
    writer = bridge_gated and can_write

    # A detached launch (`run --detach`) picks the id in the parent so it can
    # report it before the child exists; every other caller gets a fresh one.
    # A caller-chosen id becomes a file name (<id>.txt, .log, .pid): only a
    # plain token is accepted, never a path. Found by review.
    if job_id is not None and not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", job_id):
        raise ValueError(f"job id must be 1-64 letters, digits, '-' or '_', got {job_id!r}")
    job_id = job_id or new_job_id()
    if on_job_id is not None:
        on_job_id(job_id)

    store = _store.build_store(db_path)
    registry = _store.build_job_registry(store)
    if detached_binding:
        _launch.check_binding(
            store.read(_launch.DETACH_PREFIX + job_id),
            detach_binding(launch, engine_name, resolved_cwd, task, session_name, claim, registry_db=registry_db),
        )
    # A caller-chosen id must be new: writing its records would otherwise
    # silently replace an earlier job's history.
    existing_meta = _store.read_meta(store, job_id)
    existing_job = registry.find(job_id)
    if existing_meta is not None and not (
        detached_binding and existing_job is not None and existing_job.get("status") == "queued"
    ):
        raise ValueError(f"job id {job_id!r} already exists -- refusing to overwrite its record")
    writer_job = find_job(store, registry, review_of) if review_of else None
    if review_of and writer_job is None:
        raise ValueError(f"no job found matching {review_of!r}")
    writer_native_id = _native_id(writer_job) if writer_job else None

    def independence_refusal(native_id: str | None) -> str | None:
        """The reviewer rule for the engine this job launches (only the native-id row can refuse)."""
        if writer_job is None:
            return None
        return choose_reviewer(
            str(writer_job.get("engine", writer_job.get("kind"))), {engine_name}, engine_name,
            writer_native_id=writer_native_id, reviewer_native_id=native_id,
        ).refusal_reason

    def terminal_owner(owner_id: str) -> dict[str, Any] | None:
        job = registry.find(owner_id)
        return job if job and job.get("job_id") == owner_id and job.get("status") in _store.TERMINAL_STATUSES else None

    def lock_owner_alive(owner: dict[str, Any]) -> bool:
        pid = owner.get("pid")
        if type(pid) is not int or pid <= 0:
            return False
        owner_id = str(owner.get("job_id", "?"))
        job = terminal_owner(owner_id)
        identity = owner.get("process_start_time")
        if job and identity is None:
            meta = _store.read_meta(store, owner_id) or {}
            if meta.get("pid") == pid:
                identity = meta.get("started_at")
        alive = not _lockfile.process_has_exited(pid, identity) if identity else _lockfile._pid_alive(pid)
        if job:
            terminal_lock = LockHeld(lock.cwd, pid, owner_id, status=job["status"])
            if alive:
                raise terminal_lock
            print(f"{terminal_lock} Reclaiming stale lock.", file=sys.stderr, flush=True)
        return alive

    lock = JobLock(_store.locks_dir(db_path), _git_repo_root(resolved_cwd), owner_alive=lock_owner_alive)
    started_at = None
    with suppress(ProcessLookupError):
        started_at = _lockfile.process_start_time(os.getpid())
    stale_job_id = lock.acquire(job_id, metadata={"process_start_time": started_at})

    # Engine slot AFTER the repo lock: the repo lock never waits (it raises),
    # so a job queued here cannot deadlock against one holding a slot. Taken
    # after a waiting launch has been recorded as queued.
    try:
        if wait_for_slot:
            record_queued(db_path, job_id, task, engine_name, resolved_cwd, pid=os.getpid(),
                          approval_mode=launch.approval_mode)
        store_path = (db_path or _store.default_db_path()).expanduser().resolve()
        approval_registry = _registry.Registry(store, registry_db)
        slot_config = _concurrency.load_config()
        slot = _concurrency.EngineSlot(
            engine_name, slot_config.limits.get(engine_name), slot_config.slot_dir, db_path=store_path
        )
        slot_deadline = wall_started + slot_timeout if wait_for_slot else None
        timeout_option = "--slot-timeout"
        if max_wall is not None:
            wall_deadline = wall_started + max_wall
            if slot_deadline is None or wall_deadline < slot_deadline:
                slot_deadline = wall_deadline
                timeout_option = "--max-wall"
        slot.acquire(
            job_id,
            wait=wait_for_slot,
            on_wait=on_slot_wait,
            deadline=slot_deadline,
            timeout_option=timeout_option,
        )
    except BaseException as exc:
        try:
            if wait_for_slot:
                reason = f"failed while waiting for an engine slot: {type(exc).__name__}: {exc}"
                now = time.time()
                meta = _store.read_meta(store, job_id) or {}
                meta.update({"updated_at": now, "completed_at": now})
                _store.write_meta(store, job_id, meta)
                registry.write(job_id, task, tool_name=engine_name, status="failed", error=reason)
        finally:
            lock.release()
        raise

    # Everything from here on holds the lock; a single `finally` at the
    # bottom covers the whole rest of the function, INCLUDING the initial
    # bookkeeping writes just below -- not only the engine run further down.
    # A narrower `try` starting after those writes would leave the lock
    # stuck held forever if `_mark_interrupted`/`registry.write`/
    # `write_meta` ever raised and the caller is a long-lived process that
    # catches the exception and keeps running (the CLI itself always exits
    # right after, reclaiming on pid-death, but `run_job` is a public
    # function other callers may embed). Found by Codex review.
    head_at_start = None
    head_at_start_error = None
    temp_dir: Path | None = None
    try:
        # Defined FIRST, before anything below that could itself raise:
        # the `except BaseException` handler further down calls this to
        # record the failure, and it must exist regardless of whether the
        # failure happened during the bookkeeping writes right below it or
        # during the engine run further down.
        def _set_status(status: str, *, result: str | None = None, error: str | None = None) -> None:
            meta = _store.read_meta(store, job_id) or {}
            meta["updated_at"] = time.time()
            if status == "running":
                meta["heartbeat_at"] = meta["updated_at"]
            _store.mark_completion(meta, status)
            _store.write_meta(store, job_id, meta)
            registry.write(job_id, task, tool_name=engine_name, status=status, result=result, error=error)

        last_heartbeat = [0.0]
        usage: dict[str, int] = {}
        claude_usage = _usage.ClaudeUsage()
        settled_cost: list[float | None] = [None]

        def record_codex_usage(tokens: dict[str, int]) -> None:
            _usage.add_usage(usage, tokens)

        def record_claude_usage(message: Any) -> None:
            claude_usage.record(message)
            usage.clear()
            usage.update(claude_usage.tokens)

        def record_auto_review(event: dict[str, Any]) -> None:
            from lazytools.code_bridge._cloud import redact_obj

            event = redact_obj(event)
            meta = _store.read_meta(store, job_id) or {}
            meta.setdefault("codex_auto_reviews", []).append(event)
            _store.write_meta(store, job_id, meta)
            print(json.dumps(event, sort_keys=True), file=sys.stderr, flush=True)

        def record_heartbeat(
            *,
            tool_started: tuple[str, str] | None = None,
            tool_finished: str | None = None,
            tools_settled: bool = False,
        ) -> None:
            # In-progress tool calls (from the engine's own tool call / tool
            # result events) are recorded so the dispatcher does not take a
            # long shell command (no engine events) for a dead job.
            now = time.time()
            changes_tools = tool_started is not None or tool_finished is not None or tools_settled
            if not changes_tools and now - last_heartbeat[0] < HEARTBEAT_MIN_INTERVAL:
                return
            last_heartbeat[0] = now
            meta = _store.read_meta(store, job_id) or {}
            meta["heartbeat_at"] = now
            calls = dict(meta.get("tool_calls") or {})
            if tools_settled:
                calls = {}
            if tool_started is not None:
                calls[tool_started[0]] = {"name": tool_started[1], "started_at": now}
            if tool_finished is not None:
                calls.pop(tool_finished, None)
            meta["tool_calls"] = calls
            _store.write_meta(store, job_id, meta)

        def _record_terminal_usage(terminal_status: str) -> None:
            if usage:
                project_store = None
                try:
                    cost = claude_usage.total_cost_usd
                    session_id = getattr(engine, "session_id", None) if engine_name == "claude" else None
                    if cost is not None and session_id and settled_cost[0] is None:
                        settled_cost[0] = _store.settle_session_cost(
                            store, engine_name, session_id, cost, prior_session_id=native_id
                        )
                    if claim is not None and claim.service.path is not None:
                        project_store = _store.build_store(Path(claim.service.path))
                    _store.record_usage(
                        store,
                        job_id,
                        usage,
                        settled_cost[0] if session_id else cost,
                        project_store=project_store,
                        project_id=claim.principal.projects[0] if claim and len(claim.principal.projects) == 1 else None,
                        task_id=claim.task_id if claim else None,
                        status=terminal_status,
                    )
                except Exception as exc:
                    # Usage is supplementary accounting. Never turn a completed
                    # engine run into an unterminated job when its store is busy.
                    print(f"warning: usage could not be recorded for job {job_id}: {exc}", file=sys.stderr)
                finally:
                    if project_store is not None:
                        project_store.close()

        def _finish(
            status: str,
            text: str,
            error: str | None,
            *,
            final_snapshot: dict[str, Any] | None = None,
        ) -> RunResult:
            approval_registry.revoke_coder_hand(job_id)
            if status == "done":
                final = final_snapshot if final_snapshot is not None else _progress.snapshot(lock.cwd)
                meta = _store.read_meta(store, job_id) or {}
                if final.get("head"):
                    meta["final_commit"] = final["head"]
                    meta["candidate_commit"] = final["head"]
                    _store.write_meta(store, job_id, meta)
            if status != "done":
                error = _with_workspace(
                    store,
                    job_id,
                    error or "unknown error",
                    path=lock.cwd,
                    start=head_at_start,
                    start_error=head_at_start_error,
                )
            # The result FILE is persisted BEFORE the job record is marked
            # terminal, not after: marking "done" first and writing the file
            # second would let a disk-full/permissions failure on the write
            # leave a job record claiming success with no result file to
            # back it up (and an uncaught exception out of a function whose
            # whole contract is "never raises for an engine-side failure").
            # Found by Codex review.
            body = text if status == "done" else f"[{status}] {error}"
            meta = _store.read_meta(store, job_id) or {}
            turns = meta.get("turns", [])
            history = _progress.history_text(turns) if len(turns) > 1 or any(t["progress"] for t in turns) or status != "done" else ""
            if history:
                body += f"\n\n{history}"
            if reviews := meta.get("codex_auto_reviews"):
                body += f"\n\n{auto_review_history(reviews)}"
            try:
                result_path: Path | None = _write_result(db_path, job_id, body)
            except OSError as exc:
                write_error = f"result could not be persisted: {type(exc).__name__}: {exc}"
                write_error = _with_workspace(
                    store, job_id, write_error, path=lock.cwd, start=head_at_start, start_error=head_at_start_error
                )
                _record_terminal_usage("failed")
                _set_status("failed", error=write_error)
                return RunResult(job_id, "failed", "", write_error, None)
            _record_terminal_usage(status)
            _set_status(status, result=text if status == "done" else None, error=error)
            return RunResult(job_id, status, text if status == "done" else "", error, result_path)

        head_at_start, head_at_start_error = _head_at_start(lock.cwd)
        if stale_job_id is not None:
            _mark_interrupted(store, registry, stale_job_id, db_path=db_path)
        # Stale engine slots: mark each dead job interrupted in ITS Store, and
        # only then delete the slot file -- the file is the only record that
        # the job died. A bookkeeping failure keeps the file for a later try.
        slot.discard_stale(
            [
                path
                for path, stale_meta in slot.stale
                if _mark_slot_interrupted(stale_meta, store, registry, current_db=store_path, db_path=db_path)
            ]
        )

        # The job's own temp dir: the ONLY extra writable root it gets, and
        # what TEMP/TMP/TMPDIR point at for the engine. None (with the reason
        # recorded) when the OS temp base is unsafe -- fail closed.
        temp_refused = None
        if "edit" in launch.policy.tool_classes and bridge_gated:
            temp_dir, temp_refused = _tempdir.create_job_temp_dir(job_id, cwd=resolved_cwd, db_path=store_path)

        now = time.time()
        registry.write(job_id, task, tool_name=engine_name, status="running")
        _store.write_meta(
            store,
            job_id,
            {
                "job_id": job_id,
                "engine": engine_name,
                "cwd": str(resolved_cwd),
                "session_name": session_name,
                "native_id": None,
                **({"review_of": writer_job["job_id"], "writer_native_id": writer_native_id} if writer_job else {}),
                "model": model,
                "effort": effort,
                "timeout": timeout,
                "max_continuations": max_continuations,
                "max_wall": max_wall,
                "approval_profile": profile,
                **launch.metadata(),
                **(claim.binding() if claim else {}),
                "registry_ticket_ids": [],
                **({"registry_db": str(registry_db)} if registry_db is not None else {}),
                "continuations": 0,
                "turns": [],
                "head_at_start": head_at_start,
                **({"head_at_start_error": head_at_start_error} if head_at_start_error is not None else {}),
                "pid": os.getpid(),
                "started_at": started_at,
                "owns_process_group": _owns_process_group(),
                "created_at": now,
                "updated_at": now,
                "heartbeat_at": now,
                "brief_hash": _store.brief_hash(task),
                **({"routing": routing} if routing is not None else {}),
                **({"review_independence": routing["independence"]}
                   if routing is not None and routing.get("independence") else {}),
                "temp_dir": str(temp_dir) if temp_dir is not None else None,
                **({"temp_dir_refused": temp_refused} if temp_refused is not None else {}),
            },
        )
        try:
            _store.record_relaunch(store, job_id, task, str(resolved_cwd), now=now)
        except Exception as exc:
            print(f"warning: job started but its relaunch intervention could not be recorded: {exc}", file=sys.stderr)
        temp_arg = str(temp_dir) if temp_dir is not None else None
        print(f"local launch: {launch.mode}, mode={launch.approval_mode}, profile={launch.policy.profile}, "
              f"network={launch.policy.network}",
              file=sys.stderr)

        def validate_policy() -> None:
            if claim:
                claim.recheck(job_id)
            current = resolver(engine_name, resolved_cwd, profile, network, launch_mode,
                               review=intentional_review, strict=strict)
            _launch.check_binding(launch.binding(), current.binding())

        scoped_reads = (
            review_tools(resolved_cwd, network=launch.policy.network, validate=validate_policy)
            if bridge_gated and launch.policy.profile == "read" and "read" in launch.policy.tool_classes else None
        )
        hand = None
        if writer:
            # A successful final turn may receive one additional turn to
            # commit a dirty checkout, independently of the timeout recovery
            # budget configured by --max-continuations.
            lifetime = min(max_wall or math.inf, timeout * (max_continuations + 2))
            # An expiry also covers a worker that dies before it can revoke.
            expires = datetime.now(UTC) + timedelta(seconds=min(lifetime + 60, 7 * 24 * 3600))
            hand = approval_registry.copy_coder_hand(
                job_id, claim.task_id if claim else job_id, resolved_cwd, temp_dir, expires,
                network=launch.policy.network,
            )
        auto_writer = writer and launch.auto
        channel = _registry.ApprovalChannel(
            approval_registry, job_id, launch.policy.revision, launch.policy.digest,
            ticket_ttl(), poll_seconds(),
            on_waiting=lambda: _set_status("awaiting_approval"),
            on_resumed=lambda: _set_status("running"),
            validate=validate_policy,
            task_id=claim.task_id if claim else None,
            actor=claim.principal.actor if claim else "local-bridge",
            attempt=claim.receipt["attempt"] if claim else 1,
            fenced_consume=partial(claim.consume_approval, registry=approval_registry) if claim else None,
            hand=hand,
            fenced_queue=partial(claim.card_queue, job_id, approval_registry) if claim else None,
            auto=auto_writer,
            workspace=_coder_actions.Workspace.capture(resolved_cwd, temp_dir, autonomy=True)
            if auto_writer and hand is None else None,
        )
        gate = BridgeGate(channel=channel, rules=NATIVE_READ_RULES if bridge_gated else (),
                          cwd=str(resolved_cwd), temp_dir=temp_arg,
                          effective_policy=launch.policy, legacy_callbacks=bridge_gated,
                          writer=writer)
        engine_gate = RejectionReasonGate(gate)

        from lazybridge.engines.sessions import default_session_registry

        session_registry = default_session_registry()
        # Keep unnamed jobs out of the shared alias registry.  A private,
        # in-memory binding lets the Claude engine learn the id reported by its
        # own SDK request (including a failed request) for continuation without
        # ever resolving or retaining a user-visible alias.
        engine_session_name = session_name
        engine_session_registry = session_registry
        if engine_name == "claude" and session_name is None:
            class JobSessionRegistry:
                native_id: str | None = None

                def resolve(self, *_args: Any) -> str | None:
                    return self.native_id

                def bind(self, _kind: str, _scope: str, _alias: str, native_id: str, **_kwargs: Any) -> None:
                    self.native_id = native_id

            engine_session_name = "job"
            engine_session_registry = JobSessionRegistry()  # type: ignore[assignment]
        native_id = engine_session_registry.resolve(
            engine_name, resolved_cwd, engine_session_name,
        ) if engine_session_name else None
        native_binding = {**launch.binding(), "cwd": str(resolved_cwd)}
        if claim:
            if (session_name and intentional_review and bridge_gated and launch.policy.profile == "read"
                    and launch.policy.network == "off" and claim.receipt["review_of"]):
                # The transcript spans review rounds. The new claim still fences the job and every tool call.
                native_binding.update(task_id=claim.task_id, task_executor=claim.principal.actor,
                                      task_review_of=claim.receipt["review_of"],
                                      task_branch=claim.receipt["assigned_branch"])
            elif session_name and not intentional_review and not claim.receipt["review_of"]:
                # A writer's transcript spans the attempts of its task: a dispatch retry resumes it.
                # The new claim still fences the job and every tool call.
                native_binding.update(task_id=claim.task_id, task_executor=claim.principal.actor,
                                      task_branch=claim.receipt["assigned_branch"])
            else:
                native_binding.update(claim.binding())
        if native_id:
            meta = _store.read_meta(store, job_id) or {}
            meta["native_id"] = native_id
            _store.write_meta(store, job_id, meta)
            # Checked before check_resume, whose policy-binding refusal would hide the reason.
            refusal = independence_refusal(native_id)
            if refusal is not None:
                raise PolicyError(refusal)
        _launch.check_resume(store, engine_name, native_id, native_binding)
        if native_id and engine_name == "claude" and launch.mode == "governed":
            raise PolicyError("Governed Claude resume requires the original SDK client; use a new session alias")

        if engine_name == "codex":
            engine = _engines.build_codex_engine(
                cwd=str(resolved_cwd),
                gate=engine_gate,
                model=model,
                effort=effort,
                thread_id=native_id,
                session_alias=session_name,
                session_registry=session_registry,
                timeout=timeout,
                temp_dir=temp_arg,
                launch=launch,
                state_dir=store_path.parent / "codex-policy-state",
                on_activity=record_heartbeat,
                on_usage=record_codex_usage,
            )
            agent_name = "code-bridge-codex"
        else:
            engine = _engines.build_claude_engine(
                cwd=str(resolved_cwd),
                gate=engine_gate,
                model=model,
                effort=effort,
                session_id=native_id,
                session_alias=engine_session_name,
                session_registry=engine_session_registry,
                timeout=timeout,
                max_turns=max_turns,
                temp_dir=temp_arg,
                launch=launch,
                on_activity=record_heartbeat,
                on_usage=record_claude_usage,
            )
            agent_name = "code-bridge-claude"

        if claim:
            claim.service.begin_submit(claim.principal, claim.task_id, claim.token)
            claim.service.record_submit(claim.principal, claim.task_id, claim.token, job_id)

        # The engine subprocess inherits this process's environment: point its
        # TEMP/TMP/TMPDIR at the job's own temp dir for exactly this run.
        pending_callbacks = False

        async def run_turns(agent_options: dict[str, Any]) -> RunResult:
            from lazybridge import Envelope

            nonlocal pending_callbacks
            # The one place a local writer's first prompt is built; reviews and read-only jobs stay bare.
            prompt = with_writer_preamble(task) if can_write and not intentional_review and not review_of else task
            turns: list[dict[str, Any]] = []
            commit_continuation = False
            original_report: str | None = None
            can_checkpoint_dirty = can_write and not intentional_review and writer_job is None
            before = await asyncio.to_thread(_progress.snapshot, lock.cwd)
            job_branch = before.get("branch")
            for turn in range(max_continuations + 2):
                validate_policy()
                if turn:
                    before = await asyncio.to_thread(_progress.snapshot, lock.cwd, job_branch)
                    close_pending_tickets(store, job_id, "continuation preflight: previous turn is closed")
                    if pending_ticket_ids(store, job_id):
                        raise RuntimeError("continuation preflight left pending approval tickets")
                dirty_before = await asyncio.to_thread(_progress.worktree_fingerprint, lock.cwd) if can_checkpoint_dirty else None
                remaining = None if max_wall is None else max_wall - (time.monotonic() - wall_started)
                if remaining is not None and remaining <= 0:
                    return _finish("partial" if any(t["progress"] for t in turns) else "failed", "", "max wall reached")
                if turn and prompt == UNCOMMITTED_CONTINUATION_PROMPT:
                    turns[-1]["continued_with_uncommitted_changes"] = True
                    print(f"job {job_id}: {_progress.UNCOMMITTED_CONTINUATION}", file=sys.stderr, flush=True)
                _set_status("running")
                meta = _store.read_meta(store, job_id) or {}
                meta["continuations"] = turn
                meta["turns"] = turns
                _store.write_meta(store, job_id, meta)
                started = time.time()
                wall_expired = False
                turn_limit = min(timeout, remaining) if remaining is not None else timeout
                gate.accepting = channel.accepting = True

                async def engine_turn(turn_prompt: str) -> Any:
                    async with _watch_claim(claim, job_id):
                        with policy_scope(launch.policy if launch.mode == "governed" else None):
                            return await _run_agent(engine, turn_prompt, agent_name, **agent_options)

                async with TurnCleanup() as cleanup:
                    try:
                        active_turn = asyncio.create_task(engine_turn(prompt))
                        done, _ = await asyncio.wait({active_turn}, timeout=turn_limit)
                        if not done:
                            wall_expired = remaining is not None and remaining <= timeout
                            raise TimeoutError("turn deadline reached")
                        env = active_turn.result()
                    except Exception as exc:
                        env = Envelope.error_envelope(exc)
                    finally:
                        gate.accepting = channel.accepting = False
                        close_pending_tickets(store, job_id, "turn ended; approval no longer actionable")
                pending_callbacks = cleanup.pending_callbacks
                reported_model = env.metadata.model if env.metadata.model_resolved else None
                # Claude SDK assistant messages are additive and authoritative.
                # Fall back to the result envelope when messages are unavailable;
                # Codex exposes its final token-count totals on that envelope.
                if engine_name == "codex" or not usage:
                    _usage.add_usage(usage, _usage.envelope_usage(engine_name, env.metadata))
                if engine_name == "claude" and claude_usage.total_cost_usd is None and env.metadata.cost_usd:
                    claude_usage.total_cost_usd = env.metadata.cost_usd
                if reported_model:
                    meta = _store.read_meta(store, job_id) or {}
                    if meta.get("model") is None:
                        meta["model"] = reported_model
                        _store.write_meta(store, job_id, meta)
                # A cancellation callback may have filed a ticket after the
                # first sweep. All producers are now quiescent: sweep again.
                close_pending_tickets(store, job_id, "turn cleanup completed; approval no longer actionable")
                if pending_ticket_ids(store, job_id):
                    raise RuntimeError("turn cleanup left pending approval tickets")
                dirty_after = await asyncio.to_thread(_progress.worktree_fingerprint, lock.cwd) if can_checkpoint_dirty else None
                after = await asyncio.to_thread(_progress.snapshot, lock.cwd, job_branch)
                evidence = await asyncio.to_thread(_progress.changes, lock.cwd, before, after)
                turn_limited = (
                    engine_name == "claude" and not env.ok and env.error is not None
                    and "Reached maximum number of turns" in env.error.message
                )
                timed_out = not env.ok and env.error is not None and (
                    env.error.type == "TimeoutError" or "Turn timed out on durable thread" in env.error.message
                    or turn_limited
                )
                if timed_out and dirty_before is not None and dirty_after is not None and dirty_before[0] != dirty_after[0]:
                    evidence.update(progress=True, uncommitted_paths=dirty_after[1])
                handle = getattr(engine, "thread_id", None) or getattr(engine, "session_id", None)
                refusal = independence_refusal(handle)
                # The writer's conversation keeps its own policy binding.
                if handle and refusal is None:
                    _launch.bind_native(store, engine_name, handle, native_binding)
                turns.append({
                    "turn": turn, "started_at": started, "ended_at": time.time(),
                    "outcome": "done" if env.ok else "checkpoint" if timed_out and evidence["progress"] else "failed",
                    "thread_id": handle,
                    **evidence,
                    "cleanup_error": cleanup.error,
                })
                meta = _store.read_meta(store, job_id) or {}
                meta["turns"] = turns
                meta["heartbeat_at"] = turns[-1]["ended_at"]
                meta["tool_calls"] = {}  # the turn's engine run is over: nothing is in progress
                if handle:
                    meta["native_id"] = handle
                _store.write_meta(store, job_id, meta)
                if refusal is not None:
                    return _finish("failed", "", refusal)
                if cleanup.error:
                    return _finish("partial" if any(t["progress"] for t in turns) else "failed", "", cleanup.error)
                if not env.ok and commit_continuation:
                    uncommitted = await asyncio.to_thread(_uncommitted_count, lock.cwd)
                    if uncommitted:
                        warning = f"uncommitted: {uncommitted} path(s) left after commit recovery"
                        meta = _store.read_meta(store, job_id) or {}
                        meta["uncommitted"] = f"{uncommitted} path(s) left after commit recovery"
                        _store.write_meta(store, job_id, meta)
                        reports = [original_report or "", env.text(), f"warning: {warning}"]
                        return _finish("done", "\n\n".join(report for report in reports if report), None, final_snapshot=after)
                if env.ok:
                    uncommitted = await asyncio.to_thread(_uncommitted_count, lock.cwd)
                    if uncommitted and can_write:
                        if commit_continuation:
                            warning = f"uncommitted: {uncommitted} path(s) left after commit recovery"
                            meta = _store.read_meta(store, job_id) or {}
                            meta["uncommitted"] = f"{uncommitted} path(s) left after commit recovery"
                            _store.write_meta(store, job_id, meta)
                            reports = [original_report or "", env.text(), f"warning: {warning}"]
                            return _finish("done", "\n\n".join(report for report in reports if report), None, final_snapshot=after)
                        if not turns[-1]["thread_id"]:
                            return _finish(
                                "partial", "", f"job ended with {uncommitted} uncommitted path(s); "
                                "no durable thread is available for the commit continuation",
                            )
                        original_report = env.text()
                        commit_continuation = True
                        _set_status("checkpoint")
                        prompt = COMMIT_CONTINUATION_PROMPT
                        continue
                    reports = [original_report or "", env.text()] if commit_continuation else [env.text()]
                    return _finish("done", "\n\n".join(report for report in reports if report), None, final_snapshot=after)
                message = env.error.message if env.error else "unknown error"
                if not timed_out:
                    return _finish("failed", "", message)
                if wall_expired or (max_wall is not None and time.monotonic() - wall_started >= max_wall):
                    progressed = any(t["progress"] for t in turns)
                    return _finish("partial" if progressed else "failed", "",
                                   "max wall reached after progress" if progressed else "no progress: max wall reached")
                if not evidence["progress"]:
                    return _finish("failed", "", f"no progress: {message or 'turn timed out'}")
                if commit_continuation:
                    uncommitted = await asyncio.to_thread(_uncommitted_count, lock.cwd)
                    detail = f"; {uncommitted} uncommitted path(s) remain" if uncommitted is not None else ""
                    return _finish("partial", "", f"commit continuation timed out{detail}")
                _set_status("checkpoint")
                if turn == max_continuations:
                    return _finish("partial", "", "automatic continuations exhausted after progress")
                if not turns[-1]["thread_id"]:
                    return _finish("partial", "", "progress recorded, but no durable thread is available to resume")
                prompt = UNCOMMITTED_CONTINUATION_PROMPT if evidence.get("uncommitted_paths") else CONTINUATION_PROMPT
            raise AssertionError("unreachable")

        session_context: AbstractContextManager[Any] = nullcontext()
        if engine_name == "codex" and launch.auto:
            from lazybridge import CallbackExporter, EventType, FilteredExporter, Session

            session_context = Session(exporters=[FilteredExporter(
                inner=CallbackExporter(fn=record_auto_review), event_types={EventType.CODEX_AUTO_APPROVAL_REVIEW.value},
            )])
        options = {"tools": scoped_reads} if scoped_reads else {}
        with session_context as session, _tempdir.temp_env(temp_dir):
            if session is not None:
                options["session"] = session
            runner = asyncio.Runner(loop_factory=asyncio.new_event_loop)
            try:
                return runner.run(run_turns(options))
            finally:
                if pending_callbacks:
                    # TurnCleanup already closed the subprocess tree and tried
                    # to drain callbacks. Runner.close() would wait for those
                    # same callbacks again, this time without a deadline.
                    runner.get_loop().close()
                else:
                    runner.close()
    except BaseException as exc:
        # BaseException, not Exception: Ctrl+C (KeyboardInterrupt) and a
        # cancelled asyncio task (CancelledError) both derive from
        # BaseException, not Exception -- an `except Exception` here would
        # let them unwind straight past this handler, skip the status
        # write below, and leave the job stuck at "running"/
        # "awaiting_approval" forever (the next run against the same cwd
        # reclaims the LOCK, but nothing re-examines this job's own record
        # unless the reclaim path finds a DIFFERENT job_id still holding
        # it). Found by Codex review.
        interrupted = isinstance(exc, (KeyboardInterrupt, asyncio.CancelledError))
        status = "interrupted" if interrupted else "failed"
        error = f"{type(exc).__name__}: {exc}"
        finished = _finish(status, "", error)
        if interrupted:
            raise  # propagate the signal rather than reporting a fabricated RunResult; `finally` below still releases the lock
        return finished
    finally:
        try:
            approval_registry.revoke_coder_hand(job_id)
        finally:
            try:
                _tempdir.remove_job_temp_dir(temp_dir)
            finally:
                try:
                    slot.release()
                finally:
                    lock.release()


def _mark_slot_interrupted(
    stale: dict[str, Any], store: Any, registry: Any, *, current_db: Path, db_path: Path | None
) -> bool:
    """Mark a reclaimed engine slot's job interrupted in the Store IT recorded into.

    Slots are machine-wide, so the dead job may belong to a different
    ``--db``. Returns ``True`` only when the bookkeeping is COMPLETE -- the
    job is marked interrupted (or already terminal) AND it has no pending
    tickets left -- or there is nothing to do (no job id, or its Store no
    longer exists). Only then may the stale slot file be deleted. ``False``
    on any failure, which never fails THIS job; the slot file stays and the
    next launch retries, ticket rejection included.
    """
    job_id = stale.get("job_id")
    if not job_id:
        return True
    owner = stale.get("db_path")
    try:
        if not owner or Path(owner) == current_db:
            target_store, target_registry, target_db = store, registry, db_path
        else:
            other = Path(owner)
            if not other.is_file():
                return True
            target_store = _store.build_store(other)
            target_registry, target_db = _store.build_job_registry(target_store), other
        _mark_interrupted(target_store, target_registry, str(job_id), db_path=target_db)
        return not pending_ticket_ids(target_store, str(job_id))
    except Exception:  # bookkeeping for ANOTHER job must never fail this one
        return False


def _mark_interrupted(store: Any, registry: Any, old_job_id: str, *, db_path: Path | None = None) -> None:
    """Best-effort: a reclaimed lock means that job's process died without
    ever updating its own record, which would otherwise sit at ``running``/
    ``awaiting_approval`` forever.

    Closing the job's pending tickets is PART of this bookkeeping, and is
    retried even when the record already says ``interrupted``/``failed``/
    ``done``: ``interrupt_job`` persists the status before it rejects the
    tickets, so a rejection that failed once would otherwise never be
    retried -- the job would look finished while a human could still be
    asked to approve an action for a process that no longer exists. Found by
    review, round 3."""
    old = registry.find(old_job_id)
    if old is None or old.get("status") in ("done", "partial", "failed", "interrupted"):
        close_pending_tickets(store, old_job_id, "the process running this job appears to have died")
        _registry.Registry.for_job(store, old_job_id).revoke_coder_hand(old_job_id)
        return
    interrupt_job(
        store, registry, old, "lock reclaimed: the process running this job appears to have died", db_path=db_path
    )


def find_job(
    store: Any, registry: Any, job_id: str, *, fail_dead_waiter: bool = True,
) -> dict[str, Any] | None:
    """One job's record, merged with this bridge's own metadata."""
    job = registry.find(job_id)
    if job is None:
        return None
    if job.get("job_id") != job_id:
        matches = [row for row in _store.all_job_records(store) if str(row.get("job_id", "")).startswith(job_id)]
        if len(matches) != 1:
            return None
        job = matches[0]
    meta = _store.read_meta(store, str(job.get("job_id", ""))) or {}
    merged = {**meta, **job}
    return _fail_dead_waiter(store, registry, merged) if fail_dead_waiter else merged


def _fail_dead_waiter(store: Any, registry: Any, job: dict[str, Any]) -> dict[str, Any]:
    """Turn a queued record whose detached waiter died into a durable failure."""
    pid = job.get("pid")
    if (
        job.get("status") != "queued"
        or type(pid) is not int
        or not _lockfile.process_has_exited(pid, job.get("started_at"))
    ):
        return job
    job_id = str(job["job_id"])
    cancelling = bool(job.get("cancel_pending"))
    reason = (
        f"cancelled by operator: {job.get('cancel_reason') or 'requested cancellation'}"
        if cancelling else f"queued launch process {pid} died while waiting for an engine slot"
    )
    status = "interrupted" if cancelling else "failed"
    key = f"{_store.JOB_PREFIX}{job_id}"
    current = store.read(key)
    meta = _store.read_meta(store, job_id) or {}
    if (
        not isinstance(current, dict)
        or current.get("status") != "queued"
        or meta.get("pid") != pid
        or not store.compare_and_swap(key, current, {**current, "status": status, "error": reason})
    ):
        latest = registry.find(job_id)
        return {**(_store.read_meta(store, job_id) or {}), **(latest or job)}
    now = time.time()
    meta.update({"updated_at": now, "completed_at": now})
    meta.pop("cancel_pending", None)
    _store.write_meta(store, job_id, meta)
    return {**meta, **registry.find(job_id)}


def list_jobs(store: Any, *, all_jobs: bool = False) -> list[dict[str, Any]]:
    """Every job record, merged with metadata, newest-created first unless ``all_jobs``.

    Without ``all_jobs``, only ``running``/``awaiting_approval`` rows are
    returned -- the "what's active right now" view a polling Claude Code
    session actually wants; pass ``all_jobs=True`` for the full history.
    """
    rows = []
    registry = _store.build_job_registry(store)
    for job in _store.all_job_records(store):
        meta = _store.read_meta(store, str(job.get("job_id", ""))) or {}
        rows.append(_fail_dead_waiter(store, registry, {**meta, **job}))
    if not all_jobs:
        rows = [r for r in rows if r.get("status") in ("queued", "running", "checkpoint", "awaiting_approval")]
    rows.sort(key=lambda r: r.get("created_at") or 0, reverse=True)
    return rows


__all__ = [
    "DEFAULT_TICKET_TTL",
    "DEFAULT_SLOT_TIMEOUT",
    "ENGINES",
    "RunResult",
    "find_job",
    "list_jobs",
    "new_job_id",
    "run_job",
    "ticket_ttl",
]
