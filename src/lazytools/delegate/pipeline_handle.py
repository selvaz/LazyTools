"""Pipeline ledger adapter used by :class:`Handle`."""

from __future__ import annotations

import json
import os
import re
import sqlite3
from pathlib import Path
from typing import Any


def workspace() -> Path:
    return Path(os.getenv("LAZYTOOLS_PIPELINE_WORKSPACE", Path.home() / ".lazytools" / "pipeline")).expanduser()


def _live_step(root: Path, repository: tuple[str, str], run_id: str, sidecar: dict[str, Any]) -> str | None:
    phase = sidecar.get("phase")
    if phase not in {"produce", "land"}:
        return None
    identifier = run_id if phase == "produce" else str(sidecar.get("pr", ""))
    state = root / phase / repository[0] / repository[1] / identifier / "state.sqlite"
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
    parts = run_id.split("/")
    if (
        len(parts) != 3
        or re.fullmatch(r"[A-Za-z0-9]+(?:-[A-Za-z0-9]+)*", parts[0]) is None
        or re.fullmatch(r"[A-Za-z0-9_.-]+", parts[1]) is None
        or re.fullmatch(r"[a-z0-9][a-z0-9-]{0,62}", parts[2]) is None
        or parts[1] in {".", ".."}
    ):
        return {"run_id": run_id, "status": "failed", "error": "pipeline handle must be owner/name/run"}
    owner, name, run = parts
    owner, name = owner.lower(), name.lower()
    status_path = root / "delegate" / owner / name / run / "status.json"
    if status_path is not None and status_path.is_file():
        try:
            sidecar = json.loads(status_path.read_text(encoding="utf-8"))
            if isinstance(sidecar, dict):
                if step := _live_step(root, (owner, name), run, sidecar):
                    sidecar["step"] = step
                return {"run_id": run_id, **sidecar}
        except (OSError, ValueError):
            pass
    produce = root / "produce" / owner / name / run / "state.sqlite"
    paths = [produce] if produce is not None else []
    if produce is not None and produce.is_file():
        from lazybridge import Store

        with Store(db=str(produce)) as store:
            outcome = store.read("outcome")
        if isinstance(outcome, dict) and isinstance(outcome.get("pr"), int):
            paths.insert(0, root / "land" / owner / name / str(outcome["pr"]) / "state.sqlite")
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
