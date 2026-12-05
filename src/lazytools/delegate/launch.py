"""Launch seams that reuse the existing command implementations."""

from __future__ import annotations

import json
import subprocess
import sys
import uuid
from typing import Any

from .pipeline_handle import workspace


def launch(**o: Any) -> str:
    return _pipeline(o) if o["approach"] == "pipeline" else _job(o)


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
        "--profile",
        o["profile"],
    ]
    for key in ("engine", "model", "effort", "tier"):
        if o.get(key):
            cmd += [f"--{key}", str(o[key])]
    if o["mode"] == "strict":
        cmd.append("--strict")
    if o["where"] == "cloud":
        cmd.append("--allow-cloud")
    out = subprocess.run(cmd, check=True, text=True, capture_output=True).stdout
    row = json.loads(out.strip().splitlines()[-1])
    return str(row.get("job_id") or row["id"])


def _pipeline(o: dict[str, Any]) -> str:
    run = str(o["pr"] or f"delegate-{uuid.uuid4().hex[:12]}")
    where = o["where"]
    if where == "auto":
        from lazytools.code_bridge._cloud_place import decide

        where = decide("auto", windows=(), engine=o.get("engine")).where
    cmd = [sys.executable, "-m", "lazytools.pipeline.run"]
    if o["pr"]:
        cmd += ["land", str(o["pr"])]
    else:
        brief = workspace() / ".runs" / "briefs" / f"{run}.md"
        brief.parent.mkdir(parents=True, exist_ok=True)
        brief.write_text(o["task"], encoding="utf-8")
        cmd += ["produce", run, str(brief), "--title", o["task"].strip().splitlines()[0][:160]]
    cmd += ["--workspace", str(workspace()), "--writer", where, "--repo-root", o["repo"]]
    if o.get("engine"):
        cmd += ["--engine", o["engine"]]
    subprocess.Popen(cmd, start_new_session=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    return run
