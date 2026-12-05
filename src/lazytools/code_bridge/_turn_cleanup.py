"""Own async subprocesses and callbacks on the worker's private event loop."""

from __future__ import annotations

import asyncio
import os
import signal
import sys
from contextlib import suppress
from typing import Any

from lazytools.code_bridge._probe_process import WindowsProbeJob

_WINDOWS = sys.platform == "win32"


class TurnCleanup:
    """No continuation may start while a previous turn can still run callbacks.

    Coding transports (including the Claude SDK's AnyIO asyncio backend)
    spawn through the loop's public subprocess methods. Observe only this
    worker's loop, retain the actual transports, and verify return codes.
    Never enumerate or kill unrelated machine processes.
    """

    def __init__(self, *, timeout: float = 5.0) -> None:
        self.timeout = timeout
        self.transports: list[tuple[asyncio.SubprocessTransport, WindowsProbeJob | None]] = []
        self.spawns: set[asyncio.Task] = set()
        self.error: str | None = None
        self.pending_callbacks = False
        self.originals: dict[str, Any] = {}

    async def __aenter__(self) -> TurnCleanup:
        self.loop = asyncio.get_running_loop()
        self.baseline = asyncio.all_tasks()
        for name in ("subprocess_exec", "subprocess_shell"):
            original = getattr(self.loop, name)
            self.originals[name] = original

            async def spawn(*args: Any, _original: Any = original, **kwargs: Any) -> Any:
                # Keep ownership even if the SDK cancels while asyncio is connecting pipes.
                pending = self.loop.create_task(self._spawn(_original, *args, **kwargs))
                self.spawns.add(pending)
                pending.add_done_callback(self.spawns.discard)
                return await asyncio.shield(pending)

            setattr(self.loop, name, spawn)
        return self

    async def _spawn(self, original: Any, *args: Any, **kwargs: Any) -> Any:
        job = WindowsProbeJob() if _WINDOWS else None
        if job is not None:
            kwargs["creationflags"] = kwargs.get("creationflags", 0) | 0x00000004  # CREATE_SUSPENDED
        else:
            # Keep the child group in the worker's session so cancel can find it too.
            kwargs.update(process_group=0, start_new_session=False)
        try:
            transport, protocol = await original(*args, **kwargs)
            self.transports.append((transport, job))
            if job is not None:
                job.attach_and_resume(transport.get_pid())
            return transport, protocol
        except BaseException:
            if job is not None:
                job.close()
            raise

    @staticmethod
    def _stop_tree(process: asyncio.SubprocessTransport, job: WindowsProbeJob | None) -> None:
        if job is not None:
            job.close()  # Includes descendants of an already-exited CLI.
        else:
            with suppress(ProcessLookupError):
                os.killpg(process.get_pid(), signal.SIGKILL)  # type: ignore[attr-defined,unused-ignore]
        # Also close our side of every pipe. Waiting for the transport alone
        # can wait for EOF long after its direct child has a return code.
        process.close()

    async def __aexit__(self, *exc: Any) -> None:
        deadline = self.loop.time() + self.timeout
        stopped = 0
        try:
            while True:
                for process, job in self.transports[stopped:]:
                    try:
                        self._stop_tree(process, job)
                    except OSError as error:
                        self.error = f"turn cleanup could not stop subprocess tree: {error}"
                        process.close()
                stopped = len(self.transports)
                live = [process for process, _ in self.transports if process.get_returncode() is None]
                tasks = asyncio.all_tasks() - self.baseline - {asyncio.current_task()}
                for task in tasks - self.spawns:
                    task.cancel()
                if not live and not tasks:
                    return
                if self.loop.time() >= deadline:
                    self.pending_callbacks = bool(tasks)
                    self.error = f"turn cleanup incomplete: {len(live)} live subprocess(es), {len(tasks)} callback task(s)"
                    return
                if tasks:
                    done, _pending = await asyncio.wait(tasks, timeout=min(0.05, max(0, deadline - self.loop.time())))
                    await asyncio.gather(*done, return_exceptions=True)
                else:
                    await asyncio.sleep(0.01)
        finally:
            for name, original in self.originals.items():
                setattr(self.loop, name, original)
