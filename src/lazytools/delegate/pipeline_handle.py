"""Pipeline ledger adapter used by :class:`Handle`."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any


def workspace() -> Path:
    return Path(os.getenv("LAZYTOOLS_PIPELINE_WORKSPACE", Path.home() / ".lazytools" / "pipeline")).expanduser()


def pipeline_status(run_id: str) -> dict[str, Any]:
    root = workspace() / ".runs"
    paths = [root / "produce" / run_id / "state.sqlite", root / "land" / run_id / "state.sqlite"]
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
    status_path = root / "delegate" / run_id / "status.json"
    if status_path.is_file():
        try:
            sidecar = json.loads(status_path.read_text(encoding="utf-8"))
            if isinstance(sidecar, dict):
                return {"run_id": run_id, **sidecar}
        except (OSError, ValueError):
            pass
    return value
