"""One job per ``cwd`` at a time -- a reclaimable file lock, Windows-safe.

Not a ``Store`` CAS: the thing this lock protects (a real subprocess running
a coding engine against a real working directory) lives in THIS process, not
in the Store, so the natural liveness check is "is the pid that wrote this
lock still alive" rather than a lease someone has to keep refreshing. A lock
file next to the lock directory, keyed by a hash of the resolved ``cwd``, is
the Windows-safe primitive LazyTools already recommends over a POSIX
``flock``.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import subprocess
import sys
import time
import uuid
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any


class LockHeld(RuntimeError):
    """Another live process already holds the lock for this ``cwd``."""

    def __init__(self, cwd: Path, pid: int, job_id: str, *, status: str | None = None) -> None:
        self.cwd = cwd
        self.pid = pid
        self.job_id = job_id
        if status:
            message = f"repository lock in {cwd} is held by terminal job {job_id} (pid {pid}, state {status})."
        else:
            message = (f"a job is already running in {cwd} (job {job_id}, pid {pid}). "
                       "Only one `run` at a time per repository.")
        super().__init__(message)


def _windows_kernel32() -> Any:
    """``kernel32`` with explicit, pointer-correct signatures, built once.

    Without declared ``argtypes``/``restype``, ctypes guesses a plain 32-bit
    ``c_int`` for ``OpenProcess``'s ``HANDLE`` return value -- on 64-bit
    Windows a handle needing the upper bits truncates, so a live owner's
    handle can come back looking like a small/garbage value and
    ``GetExitCodeProcess`` then fails on it, making ``_pid_alive`` report a
    LIVE owner as dead and let a second job reclaim its lock. ``wintypes.
    HANDLE`` is pointer-sized; declaring it here, once, fixes every call
    through this object. Found by Codex review.
    """
    import ctypes
    from ctypes import wintypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)  # type: ignore[attr-defined,unused-ignore]
    kernel32.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.GetExitCodeProcess.argtypes = (wintypes.HANDLE, wintypes.LPDWORD)
    kernel32.GetExitCodeProcess.restype = wintypes.BOOL
    kernel32.GetProcessTimes.argtypes = (wintypes.HANDLE, *(ctypes.POINTER(wintypes.FILETIME),) * 4)
    kernel32.GetProcessTimes.restype = wintypes.BOOL
    kernel32.CloseHandle.argtypes = (wintypes.HANDLE,)
    kernel32.CloseHandle.restype = wintypes.BOOL
    return kernel32


_KERNEL32 = _windows_kernel32() if os.name == "nt" else None


def _pid_alive(pid: int) -> bool:
    """Best-effort liveness check, Windows and POSIX.

    Windows has no signal-0 equivalent to ``os.kill(pid, 0)`` -- opening the
    process handle (without actually touching it) is the standard
    substitute, BUT a successful ``OpenProcess`` alone is not enough: the
    pid cannot be reused while any handle to it is still open anywhere on
    the system (e.g. a launcher/watchdog that holds one for its own
    bookkeeping), so a process object can stay opens-able well after the
    process itself has exited. ``GetExitCodeProcess`` is what actually
    distinguishes "still running" (``STILL_ACTIVE``) from "exited, handle
    just hasn't been released yet". Found by Codex review.
    """
    if pid <= 0:
        return False
    if sys.platform == "win32":
        import ctypes
        from ctypes import wintypes

        kernel32 = _KERNEL32
        assert kernel32 is not None  # built at import time, guarded by the same os.name == "nt" check
        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        STILL_ACTIVE = 259
        handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if not handle:
            return ctypes.get_last_error() != 87  # Only ERROR_INVALID_PARAMETER proves absence.
        try:
            exit_code = wintypes.DWORD(0)
            if not kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
                return True  # Unknown liveness must not cause lock reclamation.
            return exit_code.value == STILL_ACTIVE
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True  # exists, just owned by someone else
    return True


def process_start_time(pid: int) -> str | None:
    """Read the OS process identity. Raise for a gone process, return None if unknown."""
    if sys.platform == "win32":  # sys.platform lets type checkers skip Windows-only ctypes on other OSes
        import ctypes
        from ctypes import wintypes

        kernel32 = _KERNEL32
        assert kernel32 is not None
        handle = kernel32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
        if not handle:
            if ctypes.get_last_error() == 87:  # ERROR_INVALID_PARAMETER: no such PID
                raise ProcessLookupError(pid)
            return None
        try:
            exit_code = wintypes.DWORD()
            if kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)) and exit_code.value != 259:
                raise ProcessLookupError(pid)
            times = [wintypes.FILETIME() for _ in range(4)]
            if kernel32.GetProcessTimes(handle, *(ctypes.byref(value) for value in times)):
                return str((times[0].dwHighDateTime << 32) | times[0].dwLowDateTime)
            return None
        finally:
            kernel32.CloseHandle(handle)
    if not _pid_alive(pid):
        raise ProcessLookupError(pid)
    try:
        if sys.platform.startswith("linux"):
            fields = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()
            if fields[0] in ("Z", "X"):
                raise ProcessLookupError(pid)
            return fields[19]  # starttime, field 22 in /proc/<pid>/stat
        result = subprocess.run(
            ["ps", "-o", "lstart=", "-p", str(pid)], capture_output=True, text=True,
            env={**os.environ, "LC_ALL": "C"}, timeout=2, check=False,
        )
        return result.stdout.strip() or None
    except FileNotFoundError:
        if not _pid_alive(pid):
            raise ProcessLookupError(pid) from None
        return None
    except (PermissionError, subprocess.TimeoutExpired):
        return None


def process_has_exited(pid: int, started_at: str | None) -> bool:
    """Recognize both an absent process and a PID reused by a different process."""
    try:
        current = process_start_time(pid)
    except ProcessLookupError:
        return True
    return current is not None and started_at is not None and current != started_at


def _lock_key(cwd: Path) -> str:
    return hashlib.sha256(str(cwd).encode()).hexdigest()[:16]


@contextlib.contextmanager
def file_guard(path: Path, timeout: float = 30.0) -> Iterator[None]:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        if sys.platform == "win32":
            import msvcrt

            deadline = time.monotonic() + timeout
            while True:
                os.lseek(fd, 0, os.SEEK_SET)
                try:
                    msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                    break
                except OSError:
                    if time.monotonic() >= deadline:
                        raise TimeoutError(f"could not lock {path} within {timeout:g}s") from None
                    time.sleep(0.01)
            try:
                yield
            finally:
                os.lseek(fd, 0, os.SEEK_SET)
                msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
        else:
            import fcntl

            fcntl.flock(fd, fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)



@dataclass
class JobLock:
    """A reclaimable, per-``cwd`` exclusive lock."""

    lock_dir: Path
    cwd: Path
    _path: Path | None = None
    owner_alive: Callable[[dict[str, Any]], bool] | None = None
    _owner_token: str | None = None

    @property
    def path(self) -> Path:
        if self._path is None:
            self._path = self.lock_dir / f"{_lock_key(self.cwd)}.lock"
        return self._path

    def acquire(self, job_id: str, *, metadata: dict[str, Any] | None = None) -> str | None:
        """Raise :class:`LockHeld` if a live process holds this lock; else take it.

        Returns the job id of a STALE lock this call just reclaimed (so the
        caller can mark that old job record ``interrupted`` instead of
        leaving it stuck at ``running``/``awaiting_approval`` forever), or
        ``None`` for an uncontended acquire.
        """
        with file_guard(self.path.with_suffix(".guard")):
            existing: dict = {}
            with contextlib.suppress(FileNotFoundError, ValueError):
                existing = json.loads(self.path.read_text(encoding="utf-8"))
            pid = existing.get("pid")
            alive = (
                self.owner_alive(existing) if self.owner_alive and existing
                else isinstance(pid, int) and _pid_alive(pid)
            )
            if alive and isinstance(pid, int):
                raise LockHeld(self.cwd, pid, str(existing.get("job_id", "?")))

            token = uuid.uuid4().hex
            tmp = self.lock_dir / f".tmp-{os.getpid()}-{token}"
            payload = {"pid": os.getpid(), "job_id": job_id, "cwd": str(self.cwd), "started_at": time.time(),
                       **(metadata or {}), "owner_token": token}
            try:
                tmp.write_text(json.dumps(payload), encoding="utf-8")
                # Preserve compatibility with older readers: publish only a complete lock record.
                if self.path.exists():
                    tmp.replace(self.path)
                else:
                    os.link(tmp, self.path)
                self._owner_token = token
            finally:
                with contextlib.suppress(OSError):
                    tmp.unlink()
            stale_job_id = existing.get("job_id")
            return str(stale_job_id) if stale_job_id and stale_job_id != job_id else None

    def release(self) -> None:
        """Remove the lock if this acquisition still owns it."""
        if self._owner_token is None:
            return
        with file_guard(self.path.with_suffix(".guard")), contextlib.suppress(OSError, ValueError):
            current = json.loads(self.path.read_text(encoding="utf-8"))
            if current.get("pid") == os.getpid() and current.get("owner_token") == self._owner_token:
                self.path.unlink()
                self._owner_token = None


__all__ = ["JobLock", "LockHeld"]
