"""Pipeline ledger adapter used by :class:`Handle`."""

from __future__ import annotations

import json
import os
import sqlite3
from pathlib import Path
from typing import Any


def workspace() -> Path:
    return Path(os.getenv("LAZYTOOLS_PIPELINE_WORKSPACE", Path.home() / ".lazytools" / "pipeline")).expanduser()


def _live_step(root: Path, run_id: str, sidecar: dict[str, Any]) -> str | None:
    phase = sidecar.get("phase")
    if phase not in {"produce", "land"}:
        return None
    identifier = run_id if phase == "produce" else str(sidecar.get("pr", ""))
    state = root / phase / identifier / "state.sqlite"
    if not state.is_file():
        return None
    from lazybridge import Store

    try:
        with Store(db=str(state)) as store:
            checkpoint = store.read(f"{phase}:v2")
    except (OSError, ValueError, sqlite3.Error):
        return None
    if isinstance(checkpoint, dict) and isinstance(checkpoint.get("next_step"), str):
        return checkpoint["next_step"]
    return None


def pipeline_status(run_id: str) -> dict[str, Any]:
    root = workspace() / ".runs"
    status_path = root / "delegate" / run_id / "status.json"
    if status_path.is_file():
        try:
            sidecar = json.loads(status_path.read_text(encoding="utf-8"))
            if isinstance(sidecar, dict):
                if step := _live_step(root, run_id, sidecar):
                    sidecar["step"] = step
                return {"run_id": run_id, **sidecar}
        except (OSError, ValueError):
            pass
    produce = root / "produce" / run_id / "state.sqlite"
    paths = [produce]
    if produce.is_file():
        from lazybridge import Store

        with Store(db=str(produce)) as store:
            outcome = store.read("outcome")
        if isinstance(outcome, dict) and isinstance(outcome.get("pr"), int):
            paths.insert(0, root / "land" / str(outcome["pr"]) / "state.sqlite")
    path = next((p for p in paths if p.is_file()), None)
    if path is None:
        value = {"run_id": run_id, "status": "starting"}
    else:
        from lazybridge import Store

        with Store(db=str(path)) as store:
            outcome = store.read("outcome")
            if isinstance(outcome, dict):
                return {"run_id": run_id, **outcome}
            terminal = store.read("terminal")
            if terminal:
                return {"run_id": run_id, "status": "blocked", "reason": terminal}
            value = {"run_id": run_id, "status": "running", "binding": store.read("binding")}
    return value
