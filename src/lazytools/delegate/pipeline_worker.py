"""Detached driver which wakes produce and land plans to their lead state."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any


def _write(root: Path, status: str, **fields: Any) -> None:
    target, temporary = root / "status.json", root / "status.tmp"
    temporary.write_text(json.dumps({"status": status, **fields}), encoding="utf-8")
    temporary.replace(target)


def _title(task: str, explicit: str | None) -> str:
    if explicit is not None:
        return explicit[:160]
    headings: list[str] = []
    for raw in task.splitlines():
        line = raw.strip()
        if not line:
            continue
        if line.startswith("#"):
            headings.append(line.lstrip("#").strip())
            continue
        return line.lstrip("#").strip()[:160]
    if len(headings) == 1 and headings[0].lower() not in {"goal", "context", "scope", "constraints"}:
        return headings[0][:160]
    return "Delegated pipeline task"


def _step(workspace: str, repository: str, phase: str, identifier: str) -> str:
    if not repository:
        return "prepare" if phase == "produce" else "snapshot"
    owner, name = (part.lower() for part in repository.split("/", 1))
    state = Path(workspace) / ".runs" / phase / owner / name / identifier / "state.sqlite"
    if state.is_file():
        from lazybridge import Store

        with Store(db=str(state)) as store:
            checkpoint = store.read(f"{phase}:v2")
        if isinstance(checkpoint, dict) and isinstance(checkpoint.get("next_step"), str):
            return checkpoint["next_step"]
    return "prepare" if phase == "produce" else "snapshot"


def _progress(
    root: Path, phase: str, identifier: str, event: dict[str, Any], *, workspace: str = "", repository: str = ""
) -> None:
    fields: dict[str, Any] = {"phase": phase, "step": _step(workspace, repository, phase, identifier)}
    if isinstance(event.get("pr"), int):
        fields["pr"] = event["pr"]
    _write(root, "running", **fields)


def _run(
    args: list[str], root: Path, phase: str, identifier: str, workspace: str, *,
    repository: str = "", pr: int | None = None
) -> tuple[int, dict[str, Any]]:
    event: dict[str, Any] = {}
    _progress(root, phase, identifier, {"pr": pr}, workspace=workspace, repository=repository)
    with tempfile.TemporaryFile(mode="w+", encoding="utf-8", errors="replace") as errors:
        child_environment = {**os.environ, "PYTHONUTF8": "1", "PYTHONIOENCODING": "utf-8"}
        process = subprocess.Popen(
            [sys.executable, "-B", "-m", "lazytools.pipeline.waker", *args],
            text=True,
            encoding="utf-8",
            errors="replace",
            stdout=subprocess.PIPE,
            stderr=errors,
            env=child_environment,
        )
        assert process.stdout is not None
        for line in process.stdout:
            try:
                value = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(value, dict) and value.get("status"):
                event = value
                _progress(root, phase, identifier, {**value, "pr": value.get("pr", pr)},
                          workspace=workspace, repository=repository)
        returncode = process.wait()
        errors.seek(0)
        error = errors.read().strip() or None
    status = str(event.get("status") or ("failed" if returncode else "done"))
    if status in {"waiting", "busy"}:
        event = {**event, "driver_status": status}
        status = "stopped"
    _write(
        root,
        status,
        **{k: v for k, v in event.items() if k != "status"},
        exit_code=returncode,
        error=error,
    )
    return returncode, event


def main(spec_path: str) -> int:
    spec, root = Path(spec_path), Path(spec_path).parent
    try:
        o = json.loads(spec.read_text(encoding="utf-8"))
        common = ["--workspace", o["workspace"], "--writer", o["where"], "--repo-root", o["repo"]]
        if o.get("engine"):
            common += ["--engine", o["engine"]]
        if o.get("cloud_environment"):
            common += ["--cloud-environment", o["cloud_environment"]]
        for key in ("tier",):
            if o.get(key):
                common += [f"--{key}", str(o[key])]
        if o["mode"] == "strict":
            common += ["--strict"]
        if o.get("pr"):
            return _run(
                ["land", str(o["pr"]), "--gate", o["gate"], *common],
                root,
                "land",
                str(o["pr"]),
                o["workspace"],
                repository=o["repository"],
                pr=o["pr"],
            )[0]
        title = _title(o["task"], o.get("title"))
        code, event = _run(
            ["produce", o["run"], o["brief"], "--title", title, *common],
            root, "produce", o["run"], o["workspace"], repository=o["repository"],
        )
        if code or event.get("status") != "produced":
            return code
        _write(root, "running", phase="land", pr=event["pr"])
        return _run(
            ["land", str(event["pr"]), "--gate", o["gate"], *common],
            root,
            "land",
            str(event["pr"]),
            o["workspace"],
            repository=o["repository"],
            pr=event["pr"],
        )[0]
    except Exception as exc:
        _write(root, "failed", error=f"{type(exc).__name__}: {exc}")
        return 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1]))
