"""Launch seams that reuse the bridge router and detached-process helper."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import uuid
from pathlib import Path
from typing import Any

from lazytools.code_bridge import _cloud, _cloud_place
from lazytools.code_bridge.cli import _spawn_detached

from .pipeline_handle import workspace


def launch(**options: Any) -> str:
    options = dict(options)
    options["where"] = _placement(options)
    if options["mode"] == "strict" and options["where"] == "cloud":
        raise ValueError("mode='strict' cannot be used with cloud placement")
    return _pipeline(options) if options["approach"] == "pipeline" else _job(options)


def _placement(options: dict[str, Any]) -> str:
    requested = options["where"]
    if requested != "auto":
        return requested
    config = _cloud.load_config()
    cwd = options["repo"] if options.get("engine") == "codex" else None
    return _cloud_place.decide_for_repo(requested, config=config, engine=options.get("engine"), cwd=cwd).where


def _job(o: dict[str, Any]) -> str:
    cmd = [
        sys.executable,
        "-m",
        "lazytools.code_bridge",
        "run",
        "--detach",
        "--json",
        "--cwd",
        o["repo"],
        "--task",
        o["task"],
        "--where",
        o["where"],
    ]
    if o["where"] == "local":
        profile = {"read-only": "read", "review": "review", "edit-and-run": "default"}[o["profile"]]
        cmd += ["--profile", profile]
    for key in ("engine", "model", "effort", "tier"):
        if o.get(key):
            cmd += [f"--{key}", str(o[key])]
    if not o.get("engine") and not o.get("tier"):
        cmd += ["--tier", "basic"]
    if o["mode"] == "strict":
        cmd += ["--strict"]
    if o["where"] == "cloud":
        cmd += ["--allow-cloud"]
    result = subprocess.run(cmd, text=True, capture_output=True)
    if result.returncode:
        detail = result.stderr.strip() or result.stdout.strip() or f"exit {result.returncode}"
        raise RuntimeError(f"code-bridge delegation failed: {detail}")
    row = json.loads(result.stdout.strip().splitlines()[-1])
    return str(row.get("job_id") or row["id"])


def _pipeline(o: dict[str, Any]) -> str:
    if o.get("pr") and not o.get("engine"):
        o["engine"] = _producing_engine(int(o["pr"]))
        if not o["engine"]:
            raise ValueError("engine is required when landing a PR that was not produced in this pipeline workspace")
    if o["where"] == "cloud" and o.get("engine") not in (None, "codex"):
        raise ValueError("cloud pipelines currently support only the Codex writer")
    run = str(o["pr"] or f"delegate-{uuid.uuid4().hex[:12]}")
    root = workspace() / ".runs" / "delegate" / run
    root.mkdir(parents=True, exist_ok=True)
    brief = root / "brief.md"
    brief.write_text(o["task"], encoding="utf-8")
    spec = root / "launch.json"
    spec.write_text(json.dumps({**o, "run": run, "brief": str(brief), "workspace": str(workspace())}), encoding="utf-8")
    (root / "status.json").write_text(json.dumps({"status": "starting"}), encoding="utf-8")
    _spawn_detached(
        [sys.executable, "-m", "lazytools.delegate.pipeline_worker", str(spec)],
        root / "worker.log",
        env=os.environ,
        cwd=Path(o["repo"]),
    )
    return run


def _producing_engine(pr: int) -> str | None:
    """Recover the author engine from the durable produce run, when available."""
    from lazybridge import Store

    for state in (workspace() / ".runs" / "produce").glob("*/state.sqlite"):
        with Store(db=str(state)) as store:
            outcome = store.read("outcome")
            if isinstance(outcome, dict) and outcome.get("pr") == pr:
                binding = store.read("binding")
                if isinstance(binding, dict) and binding.get("engine") in ("codex", "claude"):
                    return str(binding["engine"])
    return None
