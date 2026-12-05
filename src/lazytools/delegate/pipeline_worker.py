"""Detached driver which wakes produce and land plans to their lead state."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from typing import Any


def _write(root: Path, status: str, **fields: Any) -> None:
    target, temporary = root / "status.json", root / "status.tmp"
    temporary.write_text(json.dumps({"status": status, **fields}), encoding="utf-8")
    temporary.replace(target)


def _run(args: list[str], root: Path) -> tuple[int, dict[str, Any]]:
    result = subprocess.run(
        [sys.executable, "-B", "-m", "lazytools.pipeline.waker", *args], text=True, capture_output=True
    )
    event: dict[str, Any] = {}
    for line in reversed(result.stdout.splitlines()):
        try:
            value = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(value, dict) and value.get("status"):
            event = value
            break
    status = str(event.get("status") or ("failed" if result.returncode else "done"))
    if status in {"waiting", "busy"}:
        event = {**event, "driver_status": status}
        status = "stopped"
    _write(
        root,
        status,
        **{k: v for k, v in event.items() if k != "status"},
        exit_code=result.returncode,
        error=result.stderr.strip() or None,
    )
    return result.returncode, event


def main(spec_path: str) -> int:
    spec, root = Path(spec_path), Path(spec_path).parent
    try:
        o = json.loads(spec.read_text(encoding="utf-8"))
        common = ["--workspace", o["workspace"], "--writer", o["where"], "--repo-root", o["repo"]]
        if o.get("engine"):
            common += ["--engine", o["engine"]]
        for key in ("model", "effort", "tier"):
            if o.get(key):
                common += [f"--{key}", str(o[key])]
        if o["mode"] == "strict":
            common += ["--strict"]
        if o.get("pr"):
            return _run(["land", str(o["pr"]), *common], root)[0]
        title = o["task"].strip().splitlines()[0][:160]
        code, event = _run(["produce", o["run"], o["brief"], "--title", title, *common], root)
        if code or event.get("status") != "produced":
            return code
        _write(root, "running", phase="land", pr=event["pr"])
        return _run(["land", str(event["pr"]), *common], root)[0]
    except Exception as exc:
        _write(root, "failed", error=f"{type(exc).__name__}: {exc}")
        return 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1]))
